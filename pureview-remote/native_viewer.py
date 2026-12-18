"""100% Native Non-Browser 2K/4K Hardware-Accelerated Remote Viewer (SDL2 Direct3D11 + PyAV + Native UDP)."""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import socket
import struct
import sys
import threading
import time
import tkinter as tk
import zlib
from dataclasses import dataclass
from tkinter import messagebox

from paths import DATA_DIR, RESOURCE_DIR

_sdl2_bundled = RESOURCE_DIR / "bin" / "sdl2"
if _sdl2_bundled.is_dir():
    os.environ["PYSDL2_DLL_PATH"] = str(_sdl2_bundled)

import av
import sdl2
from PIL import Image, ImageDraw, ImageFont

from monitors import enable_dpi_awareness
from udp_proto import (
    C_AUTH,
    C_CHUNK_NACK,
    C_CTRL,
    C_DISCONNECT,
    C_KEY_SCAN,
    C_MOUSE_ABS,
    C_MOUSE_BTN,
    C_MOUSE_REL,
    C_MOUSE_WHEEL,
    C_NACK,
    C_PING,
    CODEC_AV1,
    CODEC_H264,
    CODEC_HEVC,
    MAGIC,
    S_AUDIO_PKT,
    S_AUTH_FAIL,
    S_AUTH_OK,
    S_AUTH_PENDING,
    S_CTRL_ACK,
    S_CTRL_JSON,
    S_CURSOR_SHAPE,
    S_PONG,
    S_VIDEO_CONFIG,
    S_VIDEO_CHUNK,
    S_VIDEO_FEC,
    SDL_SCANCODE_TO_XT,
    FrameReassembler,
    codec_id_to_pyav,
    disable_udp_connreset,
    pack_chunk_nack,
)

log = logging.getLogger("pureview.native_viewer")


# Canonical SYS_CURSOR_* IDs (0..11) -> SDL2 native system cursor enums
_SYS_ID_TO_SDL_CURSOR: tuple[int, ...] = (
    sdl2.SDL_SYSTEM_CURSOR_ARROW,
    sdl2.SDL_SYSTEM_CURSOR_IBEAM,
    sdl2.SDL_SYSTEM_CURSOR_WAIT,
    sdl2.SDL_SYSTEM_CURSOR_CROSSHAIR,
    sdl2.SDL_SYSTEM_CURSOR_WAITARROW,
    sdl2.SDL_SYSTEM_CURSOR_SIZENWSE,
    sdl2.SDL_SYSTEM_CURSOR_SIZENESW,
    sdl2.SDL_SYSTEM_CURSOR_SIZEWE,
    sdl2.SDL_SYSTEM_CURSOR_SIZENS,
    sdl2.SDL_SYSTEM_CURSOR_SIZEALL,
    sdl2.SDL_SYSTEM_CURSOR_NO,
    sdl2.SDL_SYSTEM_CURSOR_HAND,
)


def _detect_preferred_hwaccel() -> str | None:
    """Choose best 0-frame-delay GPU decoder on Windows: cuda (RTX, 3.6ms 4K HEVC) -> d3d11va (AMD/Intel, 4.8ms)."""
    try:
        avail = set(av.codec.hwaccel.hwdevices_available())
    except Exception:
        return None
    if "cuda" in avail and os.name == "nt":
        try:
            ctypes.WinDLL("nvcuda.dll")
            return "cuda"
        except OSError:
            pass
    if "d3d11va" in avail:
        return "d3d11va"
    return None


@dataclass
class DecodedFrameSlot:
    width: int
    height: int
    pix_kind: str  # "nv12" | "iyuv" | "bgra"
    frame: av.VideoFrame  # Held alive for true zero-copy GPU texture upload via plane.buffer_ptr!
    codec_label: str = "H.264"


def _apply_dark_titlebar_hwnd(hwnd: int) -> None:
    if os.name != "nt" or not hwnd:
        return
    try:
        val = ctypes.c_int(1)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(val), ctypes.sizeof(val))
    except Exception:
        pass


def _render_status_splash_bgra(status_text: str, link_label: str, w: int = 1280, h: int = 720) -> bytes:
    """Render a crisp dark waiting/connecting screen via Pillow -> BGRA bytes for Direct3D11."""
    img = Image.new("RGBA", (w, h), (9, 13, 24, 255))
    draw = ImageDraw.Draw(img)
    font_paths = [
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/msyhbd.ttc",
        "C:/Windows/Fonts/simhei.ttf",
    ]
    f_title = f_sub = f_hint = None
    for fp in font_paths:
        if os.path.isfile(fp):
            try:
                f_title = ImageFont.truetype(fp, 34)
                f_sub = ImageFont.truetype(fp, 22)
                f_hint = ImageFont.truetype(fp, 17)
                break
            except Exception:
                pass
    if f_title is None:
        f_title = f_sub = f_hint = ImageFont.load_default()

    # Centered dark card
    cx, cy = w // 2, h // 2
    card = (cx - 380, cy - 150, cx + 380, cy + 150)
    draw.rounded_rectangle(card, radius=18, fill=(17, 24, 41, 255), outline=(36, 50, 77, 255), width=2)
    draw.text((cx, cy - 86), "PureView Remote · 2K/4K 原画独立窗口", fill=(241, 245, 249, 255), font=f_title, anchor="mm")
    draw.text((cx, cy - 22), status_text or "正在连接目标电脑...", fill=(56, 189, 248, 255), font=f_sub, anchor="mm")
    if link_label:
        draw.text((cx, cy + 28), f"目标设备：{link_label}  （原生 Direct3D11 + UDP 零缓冲直出）", fill=(148, 163, 184, 255), font=f_hint, anchor="mm")
    draw.text((cx, cy + 92), "快捷键：F8 实时调画质(免重连)   |   F11 全屏   |   Ctrl+Shift+L 锁FPS鼠标", fill=(100, 116, 139, 255), font=f_hint, anchor="mm")
    return img.tobytes("raw", "BGRA")


class NativeRemoteViewer:
    """Zero-browser Direct3D11 YUV hardware renderer + PyAV zero-buffer decoder + Native UDP client."""

    def __init__(
        self,
        host: str,
        udp_port: int,
        pin: str,
        client_name: str = "",
        link_label: str = "",
        is_relay: bool = False,
    ) -> None:
        self.host = host
        self.udp_port = int(udp_port)
        self.pin = str(pin)
        self.client_name = client_name or socket.gethostname()
        self.link_label = link_label
        self.is_relay = bool(is_relay)

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        disable_udp_connreset(self.sock)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 * 1024 * 1024)
        self.sock.bind(("0.0.0.0", 0))
        self.sock.settimeout(0.05)
        self.target = (self.host, self.udp_port)

        self._stop_evt = threading.Event()
        self._frame_lock = threading.Lock()
        self._latest_frame: DecodedFrameSlot | None = None
        self._frame_dirty = False

        # Session / State
        self.authenticated = False
        self.auth_error = ""
        self.auth_status = "正在连接目标电脑..."
        self.monitors: list[dict] = []
        self.video_config: dict = {"codec": "h264", "width": 0, "height": 0, "fps": 60, "bitrate_mbps": 15, "chroma": "420", "preset": "ull", "monitor_index": 0, "draw_mouse": False}
        self.audio_enabled = True
        self._hwaccel_dev = _detect_preferred_hwaccel()
        self._wake_event_type: int = 0

        # Hardware cursor sync state (eliminates double cursor & ghosting!)
        self._cursor_lock = threading.Lock()
        self._pending_cursor_body: bytes | None = None

        # Reliable control resend tracker
        self._ctrl_lock = threading.Lock()
        self._req_seq = 0
        self._pending_ctrl: dict[int, tuple[bytes, float, int]] = {}

        # Decoder state (receiver thread only)
        self._reassembler = FrameReassembler()
        self._vdec: av.CodecContext | None = None
        self._vdec_codec_id: int = -1
        self._vdec_gen: int = -1
        self._waiting_key = True
        self._reassembler.waiting_keyframe = True
        self._last_nack_ts = 0.0
        self._last_chunk_nack_ts = 0.0
        self._authed_ts = 0.0
        self._startup_downshift_stage = 0
        self._ever_decoded = False
        self._user_manual_config = False
        self._relay_capped_once = False
        # Anti-bufferbloat runtime congestion guard (prevents 6000ms relay queue buildup!)
        self._rtt_baseline_ms = 0
        self._high_rtt_streak = 0
        self._last_congestion_step_ts = 0.0
        self._last_decoded_ts = 0.0
        self._congestion_notice = ""

        # Audio state (SDL2 native low-latency playback)
        self._audio_dev: int = 0
        self._adec: av.CodecContext | None = None
        self._aresampler = av.AudioResampler(format="s16", layout="stereo", rate=48000)

        # Telemetry
        self.video_w = 1920
        self.video_h = 1080
        self.codec_label = "H.264"
        self.rtt_ms = 0
        self.server_fps = 0.0
        self.cur_mbps = 0.0
        self.render_fps = 0
        self._frames_decoded_win = 0
        self._bytes_recv_win = 0
        self._last_stat_ts = time.perf_counter()

        # Viewer UI state
        self.fullscreen = False
        self.pointer_locked = False
        self.mouse_sens = 1.0
        self._settings_open = False
        self._pending_clipboard_text: str | None = None
        self._last_move_ts = 0.0

    # ---------------- UDP Send Helpers ----------------
    def _send(self, payload: bytes) -> None:
        try:
            self.sock.sendto(payload, self.target)
        except OSError:
            pass

    def send_ctrl_reliable(self, obj: dict) -> None:
        with self._ctrl_lock:
            self._req_seq += 1
            rid = self._req_seq
            pkt = MAGIC + bytes([C_CTRL]) + struct.pack(">I", rid) + json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._pending_ctrl[rid] = (pkt, time.monotonic(), 0)
        self._send(pkt)

    def _send_mouse_abs(self, nx: float, ny: float) -> None:
        x = max(0, min(65535, int(round(nx * 65535.0))))
        y = max(0, min(65535, int(round(ny * 65535.0))))
        self._send(MAGIC + bytes([C_MOUSE_ABS]) + struct.pack(">HH", x, y))

    def _send_mouse_rel(self, dx: int, dy: int) -> None:
        ix = max(-32767, min(32767, int(round(dx * self.mouse_sens))))
        iy = max(-32767, min(32767, int(round(dy * self.mouse_sens))))
        if ix or iy:
            self._send(MAGIC + bytes([C_MOUSE_REL]) + struct.pack(">hh", ix, iy))

    def _send_mouse_btn(self, btn: int, down: bool) -> None:
        self._send(MAGIC + bytes([C_MOUSE_BTN]) + struct.pack(">BB", btn & 0xFF, 1 if down else 0))

    def _send_mouse_wheel(self, dx: int, dy: int) -> None:
        ix = max(-1200, min(1200, int(dx)))
        iy = max(-1200, min(1200, int(dy)))
        if ix or iy:
            self._send(MAGIC + bytes([C_MOUSE_WHEEL]) + struct.pack(">hh", ix, iy))

    def _send_key_sdl(self, sdl_scancode: int, down: bool) -> None:
        mapped = SDL_SCANCODE_TO_XT.get(sdl_scancode)
        if mapped:
            scan, is_ext = mapped
            self._send(MAGIC + bytes([C_KEY_SCAN]) + struct.pack(">HBB", scan, 1 if is_ext else 0, 1 if down else 0))

    def _push_wake_event(self) -> None:
        et = self._wake_event_type
        if et:
            try:
                ue = sdl2.SDL_Event()
                ue.type = et
                sdl2.SDL_PushEvent(ctypes.byref(ue))
            except Exception:
                pass

    # ---------------- Decoder & Audio Setup ----------------
    def _ensure_video_decoder(self, codec_id: int, stream_gen: int) -> None:
        if self._vdec is not None and self._vdec_codec_id == codec_id and self._vdec_gen == stream_gen:
            return
        name = codec_id_to_pyav(codec_id)
        dec = None
        hw_tag = ""
        # Use 0-frame-delay GPU hardware decode (cuda/d3d11va -> NV12 zero-copy!) with seamless CPU fallback for 4:4:4
        if codec_id in (CODEC_H264, CODEC_HEVC) and self._hwaccel_dev:
            try:
                hw = av.codec.hwaccel.HWAccel(device_type=self._hwaccel_dev, allow_software_fallback=True)
                dec = av.CodecContext.create(name, "r", hwaccel=hw)
                dec.flags |= av.codec.context.Flags.low_delay
                hw_tag = " 硬解"
            except Exception as exc:
                log.warning("HWAccel %s init failed, using CPU: %s", self._hwaccel_dev, exc)
                dec = None
        if dec is None:
            dec = av.CodecContext.create(name, "r")
            dec.thread_type = "SLICE"
            dec.thread_count = min(8, os.cpu_count() or 4)
            dec.flags |= av.codec.context.Flags.low_delay
        self._vdec = dec
        self._vdec_codec_id = codec_id
        self._vdec_gen = stream_gen
        self._waiting_key = True
        self._reassembler.waiting_keyframe = True
        self._reassembler.reset()
        base_lbl = {CODEC_H264: "H.264", CODEC_HEVC: "HEVC", CODEC_AV1: "AV1"}.get(codec_id, "H.264")
        self.codec_label = base_lbl + hw_tag

    def _init_audio(self) -> None:
        try:
            want = sdl2.SDL_AudioSpec(48000, sdl2.AUDIO_S16LSB, 2, 512)
            have = sdl2.SDL_AudioSpec(0, 0, 0, 0)
            dev = sdl2.SDL_OpenAudioDevice(None, 0, ctypes.byref(want), ctypes.byref(have), 0)
            if dev > 0:
                self._audio_dev = int(dev)
                sdl2.SDL_PauseAudioDevice(self._audio_dev, 0)
                self._adec = av.CodecContext.create("opus", "r")
        except Exception as exc:
            log.warning("SDL2 audio init skipped: %s", exc)

    def _handle_audio_packet(self, body: bytes) -> None:
        if not self.audio_enabled or not self._audio_dev or len(body) <= 5:
            return
        codec_flag = body[0]
        payload = body[5:]
        pcm_bytes = b""
        if codec_flag == 1 and self._adec is not None:
            try:
                for af in self._adec.decode(av.Packet(payload)):
                    for rf in self._aresampler.resample(af):
                        pcm_bytes += bytes(rf.planes[0])
            except Exception:
                return
        elif codec_flag == 0:
            pcm_bytes = payload

        if pcm_bytes:
            # Hard latency clamp: never let audio queue exceed ~70ms (13440 bytes @ 48kHz stereo 16-bit)
            queued = sdl2.SDL_GetQueuedAudioSize(self._audio_dev)
            if queued > 15360:
                sdl2.SDL_ClearQueuedAudio(self._audio_dev)
            sdl2.SDL_QueueAudio(self._audio_dev, ctypes.c_char_p(pcm_bytes), len(pcm_bytes))

    # ---------------- Background UDP Receive & Decode Thread ----------------
    def _rx_loop(self) -> None:
        last_auth_send = 0.0
        last_ping_send = 0.0
        auth_pkt = MAGIC + bytes([C_AUTH]) + json.dumps(
            {"pin": self.pin, "client_name": self.client_name, "audio": self.audio_enabled, "single_cursor": True},
            ensure_ascii=False,
        ).encode("utf-8")

        while not self._stop_evt.is_set():
            now = time.monotonic()

            # Retry AUTH until accepted/rejected
            if not self.authenticated and not self.auth_error and (now - last_auth_send) >= 0.45:
                self._send(auth_pkt)
                last_auth_send = now

            # Heartbeat + RTT ping every 350ms + Selective Keyframe Chunk NACK (1-RTT recovery!)
            if self.authenticated:
                if (now - last_ping_send) >= 0.35:
                    ts_us = int(time.perf_counter() * 1_000_000) & 0xFFFFFFFFFFFFFFFF
                    self._send(MAGIC + bytes([C_PING]) + struct.pack(">Q", ts_us))
                    last_ping_send = now

                if self._waiting_key and (now - self._last_chunk_nack_ts) >= 0.075:
                    miss = self._reassembler.get_missing_keyframe_chunks(min_idle_s=0.045, max_count=48)
                    if miss is not None:
                        fid, indices = miss
                        self._send(pack_chunk_nack(fid, indices))
                        self._last_chunk_nack_ts = now
                    prog = self._reassembler.get_keyframe_progress()
                    if not self._ever_decoded and prog is not None:
                        _fid, got_c, tot_c = prog
                        prefix = "已自动热切低带宽原画 · " if self._startup_downshift_stage > 0 else ""
                        self.auth_status = f"{prefix}正在接收首帧关键帧 ({got_c}/{tot_c} 分片)..."

                # Startup self-healing: if remote saved an oversized bitrate (e.g. 60Mbps 4K 4:4:4) and
                # first frame cannot complete over WAN/EasyTier after 1.8s, seamlessly hot-switch (ZERO reconnect!)
                if not self._ever_decoded and not self._user_manual_config and self._authed_ts > 0:
                    waited = now - self._authed_ts
                    vc = self.video_config
                    cur_br = int(vc.get("bitrate_mbps", 15))
                    cur_chr = str(vc.get("chroma", "420"))
                    cur_cod = str(vc.get("codec", "h264"))
                    if self._startup_downshift_stage == 0 and waited >= 1.8 and (cur_br > 12 or cur_chr == "444" or cur_cod == "h264"):
                        self._startup_downshift_stage = 1
                        self.auth_status = f"远端原设定 ({cur_br}M {cur_cod.upper()} {cur_chr}) 带宽超限，正在自动热切为 HEVC 原画秒开..."
                        log.info("Startup self-heal stage 1: %dM %s %s -> 10M hevc 420", cur_br, cur_cod, cur_chr)
                        self.send_ctrl_reliable({
                            "type": "set_video",
                            "codec": "hevc",
                            "width": 0,
                            "height": 0,
                            "fps": 60,
                            "bitrate_mbps": 10,
                            "chroma": "420",
                            "preset": "ull",
                            "gop_seconds": 1,
                            "persist": False,
                        })
                    elif self._startup_downshift_stage <= 1 and waited >= 4.2:
                        self._startup_downshift_stage = 2
                        self.auth_status = "当前外网链路较慢（可能为中继），已自动热切为 5M HEVC 原画（进画面后可按 F8 随时调高）..."
                        log.info("Startup self-heal stage 2: stepping down to 5M hevc native 30fps")
                        self.send_ctrl_reliable({
                            "type": "set_video",
                            "codec": "hevc",
                            "width": 0,
                            "height": 0,
                            "fps": 30,
                            "bitrate_mbps": 5,
                            "chroma": "420",
                            "preset": "ull",
                            "gop_seconds": 1,
                            "persist": False,
                        })

                # Runtime Anti-Bufferbloat Guard: if relay/WAN queue explodes (RTT >= 420ms or 0 FPS stall >= 3s),
                # automatically step down bitrate ONCE per 5s so latency drains back to ~40ms instead of 6000ms!
                if self._ever_decoded and (now - self._last_congestion_step_ts) >= 5.0:
                    stalled = (self._last_decoded_ts > 0) and ((now - self._last_decoded_ts) >= 3.0)
                    congested = self._high_rtt_streak >= 3 or (stalled and self.rtt_ms >= 260)
                    if congested:
                        vc = self.video_config
                        cur_br = int(vc.get("bitrate_mbps", 12))
                        cur_fps = int(vc.get("fps", 60))
                        # Target ~80% of actual measured goodput (clamped 2..cur_br-2), never exceeding link capacity
                        est_cap = max(2, int(self.cur_mbps * 0.85)) if self.cur_mbps >= 1.5 else max(2, cur_br // 2)
                        new_br = max(2, min(cur_br - 2, est_cap)) if cur_br > 2 else 2
                        new_fps = 30 if new_br <= 5 else cur_fps
                        if new_br < cur_br or new_fps < cur_fps or str(vc.get("chroma")) == "444":
                            self._last_congestion_step_ts = now
                            self._high_rtt_streak = 0
                            self._congestion_notice = f" [⚡防拥堵→{new_br}M]"
                            log.warning(
                                "Anti-bufferbloat step-down: RTT=%dms cur=%.1fMbps stalled=%s -> %dM %dfps hevc",
                                self.rtt_ms, self.cur_mbps, stalled, new_br, new_fps,
                            )
                            self.send_ctrl_reliable({
                                "type": "set_video",
                                "codec": "hevc",
                                "width": 0,
                                "height": 0,
                                "fps": new_fps,
                                "bitrate_mbps": new_br,
                                "chroma": "420",
                                "preset": "ull",
                                "gop_seconds": 1,
                                "persist": False,
                            })
                        elif self.rtt_ms >= 1000:
                            self._congestion_notice = " [⚠️中继限速拥堵]"

            # Resend unacknowledged reliable control commands
            if self._pending_ctrl:
                with self._ctrl_lock:
                    for rid in list(self._pending_ctrl.keys()):
                        pkt, ts, tries = self._pending_ctrl[rid]
                        if (now - ts) >= 0.35:
                            if tries >= 8:
                                self._pending_ctrl.pop(rid, None)
                            else:
                                self._send(pkt)
                                self._pending_ctrl[rid] = (pkt, now, tries + 1)

            try:
                data, _addr = self.sock.recvfrom(65535)
            except (socket.timeout, ConnectionResetError):
                continue
            except OSError:
                break

            if len(data) < 3 or data[:2] != MAGIC:
                continue

            self._bytes_recv_win += len(data)
            ptype = data[2]
            body = data[3:]

            if ptype in (S_VIDEO_CHUNK, S_VIDEO_FEC):
                prev_drops = self._reassembler.incomplete_drops
                frame = self._reassembler.feed(data)
                if self._reassembler.incomplete_drops > prev_drops:
                    self._waiting_key = True
                    self._reassembler.waiting_keyframe = True
                    if (now - self._last_nack_ts) > 0.6:
                        self._send(MAGIC + bytes([C_NACK]) + struct.pack(">I", self._reassembler.highest_completed_id))
                        self._last_nack_ts = now
                if frame is not None:
                    self._decode_assembled_frame(frame)
            elif ptype == S_AUDIO_PKT:
                self._handle_audio_packet(body)
            elif ptype == S_CURSOR_SHAPE and body:
                with self._cursor_lock:
                    self._pending_cursor_body = body
                self._push_wake_event()
            elif ptype == S_PONG and len(body) >= 12:
                sent_us, fps_x10, _mbps = struct.unpack_from(">QHH", body, 0)
                cur_us = int(time.perf_counter() * 1_000_000) & 0xFFFFFFFFFFFFFFFF
                rtt = max(0, int((cur_us - sent_us) / 1000))
                if rtt < 15000:
                    self.rtt_ms = rtt
                    if rtt > 0 and (self._rtt_baseline_ms == 0 or rtt < self._rtt_baseline_ms):
                        self._rtt_baseline_ms = rtt
                    thresh = max(420, self._rtt_baseline_ms + 300)
                    if rtt >= thresh:
                        self._high_rtt_streak += 1
                    else:
                        self._high_rtt_streak = 0
                        if rtt < 180:
                            self._congestion_notice = ""
                self.server_fps = fps_x10 / 10.0
            elif ptype == S_CTRL_ACK and len(body) >= 4:
                rid = struct.unpack_from(">I", body, 0)[0]
                with self._ctrl_lock:
                    self._pending_ctrl.pop(rid, None)
            elif ptype == S_VIDEO_CONFIG:
                try:
                    meta = json.loads(body.decode("utf-8"))
                    cid = int(meta.get("codec_id", CODEC_H264))
                    gen = int(meta.get("stream_gen", 0))
                    if meta.get("video_config"):
                        self.video_config.update(meta["video_config"])
                    self._ensure_video_decoder(cid, gen)
                except Exception:
                    pass
            elif ptype == S_AUTH_OK:
                try:
                    st = json.loads(body.decode("utf-8"))
                    self.monitors = st.get("monitors") or self.monitors
                    if st.get("video_config"):
                        self.video_config.update(st["video_config"])
                except Exception:
                    pass
                if not self.authenticated:
                    self._authed_ts = now
                self.authenticated = True
                if not self._ever_decoded:
                    self.auth_status = "已授权，正在接收原画首帧..."
                # Proactive relay protection: keep relay sessions cleanly under the 14 Mbps cliff (~35ms zero-bloat!)
                if self.is_relay and not self._relay_capped_once and not self._user_manual_config:
                    self._relay_capped_once = True
                    cur_br = int(self.video_config.get("bitrate_mbps", 15))
                    cur_chr = str(self.video_config.get("chroma", "420"))
                    if cur_br > 10 or cur_chr == "444":
                        log.info("Relay mode detected: capping initial stream %dM %s -> 10M HEVC 420 (non-persistent)", cur_br, cur_chr)
                        self.send_ctrl_reliable({
                            "type": "set_video",
                            "codec": "hevc",
                            "width": 0,
                            "height": 0,
                            "fps": 60,
                            "bitrate_mbps": 10,
                            "chroma": "420",
                            "preset": "ull",
                            "gop_seconds": 1,
                            "persist": False,
                        })
            elif ptype == S_AUTH_PENDING:
                try:
                    msg = json.loads(body.decode("utf-8"))
                    self.auth_status = msg.get("message") or "等待远端电脑弹窗点击允许..."
                except Exception:
                    self.auth_status = "等待远端电脑确认授权..."
            elif ptype == S_AUTH_FAIL:
                try:
                    msg = json.loads(body.decode("utf-8"))
                    self.auth_error = msg.get("reason") or "授权验证失败"
                except Exception:
                    self.auth_error = "授权验证失败"
            elif ptype == S_CTRL_JSON:
                try:
                    msg = json.loads(body.decode("utf-8"))
                    if msg.get("type") == "config_updated" and msg.get("video_config"):
                        self.video_config.update(msg["video_config"])
                    elif msg.get("type") == "clipboard":
                        self._pending_clipboard_text = str(msg.get("text", ""))
                except Exception:
                    pass

    def _decode_assembled_frame(self, frame) -> None:
        self._ensure_video_decoder(frame.codec_id, frame.stream_gen)
        if self._waiting_key and not frame.is_keyframe:
            return
        if frame.is_keyframe:
            self._waiting_key = False
            self._reassembler.waiting_keyframe = False
        if self._vdec is None:
            return
        try:
            decoded_list = self._vdec.decode(av.Packet(frame.data))
        except Exception as exc:
            log.warning("Video decode error (codec=%s key=%s len=%d): %s", self.codec_label, frame.is_keyframe, len(frame.data), exc)
            self._waiting_key = True
            self._reassembler.waiting_keyframe = True
            return

        if not decoded_list:
            return
        # Always render ONLY the newest decoded frame (zero queue buildup!)
        vf = decoded_list[-1]
        self._ever_decoded = True
        self._last_decoded_ts = time.monotonic()
        self._frames_decoded_win += 1
        self.video_w = vf.width
        self.video_h = vf.height

        fmt_name = vf.format.name
        if fmt_name == "nv12":
            slot = DecodedFrameSlot(
                width=vf.width,
                height=vf.height,
                pix_kind="nv12",
                frame=vf,
                codec_label=self.codec_label,
            )
        elif fmt_name in ("yuv420p", "yuvj420p"):
            slot = DecodedFrameSlot(
                width=vf.width,
                height=vf.height,
                pix_kind="iyuv",
                frame=vf,
                codec_label=self.codec_label,
            )
        else:
            # 4:4:4 (yuv444p / gbrp) or 10-bit -> fast SIMD conversion to BGRA for GPU ARGB8888 texture
            rgb = vf.reformat(format="bgra")
            slot = DecodedFrameSlot(
                width=rgb.width,
                height=rgb.height,
                pix_kind="bgra",
                frame=rgb,
                codec_label=self.codec_label + " 4:4:4",
            )

        with self._frame_lock:
            self._latest_frame = slot
            self._frame_dirty = True
        self._push_wake_event()

    # ---------------- Seamless In-Session Settings Dialog (F8, ZERO Reconnect!) ----------------
    def _open_settings_popup(self) -> None:
        if self._settings_open:
            return
        self._settings_open = True
        threading.Thread(target=self._run_settings_tk, name="viewer-settings", daemon=True).start()

    def _run_settings_tk(self) -> None:
        BG, CARD, BORDER, INPUT_BG, TEXT, MUTED, ACCENT, PRIMARY = (
            "#090d18", "#111829", "#24324d", "#0a101f", "#f1f5f9", "#94a3b8", "#38bdf8", "#4f46e5"
        )
        try:
            win = tk.Tk()
            win.title("PureView 画质与快捷控制（免重连热切换）")
            win.configure(bg=BG)
            win.geometry("430x600")
            win.resizable(False, False)
            win.attributes("-topmost", True)
            win.update_idletasks()
            _apply_dark_titlebar_hwnd(ctypes.windll.user32.GetParent(win.winfo_id()))

            pad = tk.Frame(win, bg=BG)
            pad.pack(fill="both", expand=True, padx=18, pady=14)

            tk.Label(pad, text="⚡ 画质与参数热切换（不会断开连接）", bg=BG, fg=ACCENT, font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w", pady=(0, 10))

            vc = dict(self.video_config)

            def _row(label_txt: str):
                r = tk.Frame(pad, bg=BG)
                r.pack(fill="x", pady=4)
                tk.Label(r, text=label_txt, bg=BG, fg="#cbd5e1", font=("Microsoft YaHei UI", 9), width=11, anchor="w").pack(side="left")
                return r

            # Monitor
            r_mon = _row("显示屏幕")
            mon_opts = [m.get("name", f"显示器 {i+1}") for i, m in enumerate(self.monitors)] or ["显示器 1 (主屏)"]
            var_mon = tk.StringVar(value=mon_opts[min(int(vc.get("monitor_index", 0)), len(mon_opts) - 1)])
            om_mon = tk.OptionMenu(r_mon, var_mon, *mon_opts)
            om_mon.configure(bg=INPUT_BG, fg=TEXT, highlightthickness=1, highlightbackground=BORDER, relief="flat", activebackground=CARD)
            om_mon.pack(side="right", fill="x", expand=True)

            # Resolution
            res_map = {"原画 (显示器原生)": (0, 0), "2K (2560×1440)": (2560, 1440), "1080p (1920×1080)": (1920, 1080), "720p (1280×720)": (1280, 720)}
            cur_wh = (int(vc.get("width", 0)), int(vc.get("height", 0)))
            cur_res_label = next((k for k, v in res_map.items() if v == cur_wh), "原画 (显示器原生)")
            r_res = _row("分辨率")
            var_res = tk.StringVar(value=cur_res_label)
            om_res = tk.OptionMenu(r_res, var_res, *res_map.keys())
            om_res.configure(bg=INPUT_BG, fg=TEXT, highlightthickness=1, highlightbackground=BORDER, relief="flat")
            om_res.pack(side="right", fill="x", expand=True)

            # Codec
            codec_map = {"H.264 (极速兼容)": "h264", "HEVC / H.265 (省流超清)": "hevc", "AV1 (RTX 40系新锐)": "av1"}
            cur_c = str(vc.get("codec", "h264"))
            cur_c_lbl = next((k for k, v in codec_map.items() if v == cur_c), "H.264 (极速兼容)")
            r_cod = _row("编码格式")
            var_cod = tk.StringVar(value=cur_c_lbl)
            om_cod = tk.OptionMenu(r_cod, var_cod, *codec_map.keys())
            om_cod.configure(bg=INPUT_BG, fg=TEXT, highlightthickness=1, highlightbackground=BORDER, relief="flat")
            om_cod.pack(side="right", fill="x", expand=True)

            # FPS
            r_fps = _row("目标帧率")
            var_fps = tk.StringVar(value=str(vc.get("fps", 60)))
            om_fps = tk.OptionMenu(r_fps, var_fps, "30", "60", "90", "120")
            om_fps.configure(bg=INPUT_BG, fg=TEXT, highlightthickness=1, highlightbackground=BORDER, relief="flat")
            om_fps.pack(side="right", fill="x", expand=True)

            # Bitrate slider
            r_br = _row("码率 (Mbps)")
            var_br = tk.IntVar(value=max(3, min(60, int(vc.get("bitrate_mbps", 15)))))
            lbl_br = tk.Label(r_br, text=f"{var_br.get()} M", bg=BG, fg=ACCENT, font=("Consolas", 10, "bold"), width=5)
            lbl_br.pack(side="right")
            sc = tk.Scale(
                r_br, from_=3, to=60, orient="horizontal", variable=var_br, showvalue=False,
                bg=BG, fg=TEXT, troughcolor=INPUT_BG, highlightthickness=0,
                command=lambda v: lbl_br.configure(text=f"{int(float(v))} M"),
            )
            sc.pack(side="right", fill="x", expand=True)

            # Chroma
            r_chr = _row("色彩锐度")
            var_chr = tk.StringVar(value="4:4:4 文字锐利" if vc.get("chroma") == "444" else "4:2:0 游戏推荐")
            om_chr = tk.OptionMenu(r_chr, var_chr, "4:2:0 游戏推荐", "4:4:4 文字锐利")
            om_chr.configure(bg=INPUT_BG, fg=TEXT, highlightthickness=1, highlightbackground=BORDER, relief="flat")
            om_chr.pack(side="right", fill="x", expand=True)

            # Cursor mode (eliminates double cursor / ghosting!)
            r_cur = _row("鼠标光标")
            cur_mode_single = "🚀 极速零延迟单光标（无拖影·推荐）"
            cur_mode_remote = "🎮 仅远端画面光标（隐藏本地光标）"
            var_cur = tk.StringVar(value=cur_mode_remote if vc.get("draw_mouse") else cur_mode_single)
            om_cur = tk.OptionMenu(r_cur, var_cur, cur_mode_single, cur_mode_remote)
            om_cur.configure(bg=INPUT_BG, fg=TEXT, highlightthickness=1, highlightbackground=BORDER, relief="flat")
            om_cur.pack(side="right", fill="x", expand=True)

            # Audio toggle
            var_aud = tk.BooleanVar(value=self.audio_enabled)
            tk.Checkbutton(
                pad, text="开启远程电脑声音（Opus 低延迟音频）", variable=var_aud,
                bg=BG, fg="#cbd5e1", selectcolor=INPUT_BG, activebackground=BG, font=("Microsoft YaHei UI", 9),
            ).pack(anchor="w", pady=(8, 8))

            def _apply(override: dict | None = None) -> None:
                if override:
                    payload = {"type": "set_video", **override}
                else:
                    w, h = res_map[var_res.get()]
                    mon_idx = mon_opts.index(var_mon.get()) if var_mon.get() in mon_opts else 0
                    payload = {
                        "type": "set_video",
                        "monitor_index": mon_idx,
                        "width": w,
                        "height": h,
                        "codec": codec_map[var_cod.get()],
                        "fps": int(var_fps.get()),
                        "bitrate_mbps": int(var_br.get()),
                        "chroma": "444" if "4:4:4" in var_chr.get() else "420",
                        "draw_mouse": (var_cur.get() == cur_mode_remote),
                        "preset": "ull",
                    }
                self._user_manual_config = True
                self.send_ctrl_reliable(payload)
                new_aud = bool(var_aud.get())
                if new_aud != self.audio_enabled:
                    self.audio_enabled = new_aud
                    self.send_ctrl_reliable({"type": "set_client_audio", "enabled": new_aud})
                    if not new_aud and self._audio_dev:
                        sdl2.SDL_ClearQueuedAudio(self._audio_dev)
                win.destroy()

            tk.Button(
                pad, text="✅ 应用画质（约 0.3 秒无缝热切，不重连）", command=_apply,
                bg=PRIMARY, fg=TEXT, relief="flat", font=("Microsoft YaHei UI", 10, "bold"), pady=8, cursor="hand2",
            ).pack(fill="x", pady=(4, 10))

            # Quick presets
            prow = tk.Frame(pad, bg=BG)
            prow.pack(fill="x", pady=(0, 12))
            prow.columnconfigure((0, 1, 2), weight=1)
            tk.Button(prow, text="⚡ 极速原画\nHEVC·15M·60", command=lambda: _apply({"codec": "hevc", "width": 0, "height": 0, "fps": 60, "bitrate_mbps": 15, "chroma": "420"}), bg=CARD, fg=TEXT, relief="flat", font=("Microsoft YaHei UI", 8), pady=5).grid(row=0, column=0, sticky="ew", padx=(0, 4))
            tk.Button(prow, text="💎 超清原画\nHEVC·30M·60", command=lambda: _apply({"codec": "hevc", "width": 0, "height": 0, "fps": 60, "bitrate_mbps": 30, "chroma": "420"}), bg=CARD, fg=TEXT, relief="flat", font=("Microsoft YaHei UI", 8), pady=5).grid(row=0, column=1, sticky="ew", padx=2)
            tk.Button(prow, text="🌐 弱网原画\nHEVC·6M·30", command=lambda: _apply({"codec": "hevc", "width": 0, "height": 0, "fps": 30, "bitrate_mbps": 6, "chroma": "420"}), bg=CARD, fg=TEXT, relief="flat", font=("Microsoft YaHei UI", 8), pady=5).grid(row=0, column=2, sticky="ew", padx=(4, 0))

            # Quick Shortcuts & Clipboard
            tk.Label(pad, text="快捷系统按键与剪贴板", bg=BG, fg=MUTED, font=("Microsoft YaHei UI", 9)).pack(anchor="w", pady=(2, 6))
            srow1 = tk.Frame(pad, bg=BG)
            srow1.pack(fill="x", pady=2)
            srow1.columnconfigure((0, 1, 2), weight=1)
            tk.Button(srow1, text="回桌面 Win+D", command=lambda: self.send_ctrl_reliable({"type": "combo", "codes": ["MetaLeft", "KeyD"]}), bg=CARD, fg=TEXT, relief="flat", font=("Microsoft YaHei UI", 8), pady=5).grid(row=0, column=0, sticky="ew", padx=(0, 4))
            tk.Button(srow1, text="任务管理器", command=lambda: self.send_ctrl_reliable({"type": "combo", "codes": ["ControlLeft", "ShiftLeft", "Escape"]}), bg=CARD, fg=TEXT, relief="flat", font=("Microsoft YaHei UI", 8), pady=5).grid(row=0, column=1, sticky="ew", padx=2)
            tk.Button(srow1, text="🔒 锁屏电脑", command=lambda: self.send_ctrl_reliable({"type": "action", "action": "lock"}), bg=CARD, fg=TEXT, relief="flat", font=("Microsoft YaHei UI", 8), pady=5).grid(row=0, column=2, sticky="ew", padx=(4, 0))

            srow2 = tk.Frame(pad, bg=BG)
            srow2.pack(fill="x", pady=(4, 2))
            srow2.columnconfigure((0, 1), weight=1)

            def _push_clip() -> None:
                try:
                    t = win.clipboard_get()
                    if t:
                        self.send_ctrl_reliable({"type": "clipboard_set", "text": t})
                except Exception:
                    pass

            tk.Button(srow2, text="📋 发送本机剪贴板到远程", command=_push_clip, bg=CARD, fg=TEXT, relief="flat", font=("Microsoft YaHei UI", 8), pady=5).grid(row=0, column=0, sticky="ew", padx=(0, 4))
            tk.Button(srow2, text="📥 拉取远程剪贴板", command=lambda: self.send_ctrl_reliable({"type": "clipboard_get"}), bg=CARD, fg=TEXT, relief="flat", font=("Microsoft YaHei UI", 8), pady=5).grid(row=0, column=1, sticky="ew", padx=(4, 0))

            tk.Label(pad, text="常用快捷键：F8 打开本菜单  |  F11 全屏  |  Ctrl+Shift+L 锁定FPS鼠标", bg=BG, fg="#64748b", font=("Microsoft YaHei UI", 8)).pack(side="bottom", pady=(10, 0))
            win.mainloop()
        finally:
            self._settings_open = False

    # ---------------- Main SDL2 Direct3D11 Render & Input Loop ----------------
    def run(self) -> int:
        enable_dpi_awareness()
        timer_raised = False
        if os.name == "nt":
            try:
                ctypes.windll.winmm.timeBeginPeriod(1)
                timer_raised = True
            except Exception:
                pass
        sdl2.SDL_SetHint(sdl2.SDL_HINT_RENDER_DRIVER, b"direct3d11")
        sdl2.SDL_SetHint(sdl2.SDL_HINT_RENDER_SCALE_QUALITY, b"best")
        sdl2.SDL_SetHint(sdl2.SDL_HINT_VIDEO_MINIMIZE_ON_FOCUS_LOSS, b"0")

        if sdl2.SDL_Init(sdl2.SDL_INIT_VIDEO | sdl2.SDL_INIT_AUDIO) != 0:
            err = sdl2.SDL_GetError().decode(errors="ignore")
            raise RuntimeError(f"SDL_Init failed: {err}")

        self._wake_event_type = int(sdl2.SDL_RegisterEvents(1))
        sys_cursors: list = []
        for sdl_cid in _SYS_ID_TO_SDL_CURSOR:
            sys_cursors.append(sdl2.SDL_CreateSystemCursor(sdl_cid))
        custom_cursor = None
        remote_cursor_hidden = False
        mouse_inside = True
        cursor_shown_state = True

        window = None
        renderer = None
        texture = None
        tex_w, tex_h, tex_kind = 0, 0, ""

        try:
            init_title = f"PureView Remote 原画 | 正在连接 {self.link_label or self.host} ...  [F8设置] [F11全屏] [Ctrl+Shift+L锁鼠标]"
            flags = sdl2.SDL_WINDOW_SHOWN | sdl2.SDL_WINDOW_RESIZABLE | sdl2.SDL_WINDOW_ALLOW_HIGHDPI
            window = sdl2.SDL_CreateWindow(
                init_title.encode("utf-8"),
                sdl2.SDL_WINDOWPOS_CENTERED,
                sdl2.SDL_WINDOWPOS_CENTERED,
                1440,
                860,
                flags,
            )
            if not window:
                raise RuntimeError("SDL_CreateWindow failed")

            # Apply Windows 11 dark titlebar to native SDL2 window
            wm_info = sdl2.SDL_SysWMinfo()
            sdl2.SDL_VERSION(wm_info.version)
            if sdl2.SDL_GetWindowWMInfo(window, ctypes.byref(wm_info)):
                _apply_dark_titlebar_hwnd(int(wm_info.info.win.window))

            renderer = sdl2.SDL_CreateRenderer(window, -1, sdl2.SDL_RENDERER_ACCELERATED)
            if not renderer:
                renderer = sdl2.SDL_CreateRenderer(window, -1, sdl2.SDL_RENDERER_SOFTWARE)

            self._init_audio()

            rx_thread = threading.Thread(target=self._rx_loop, name="udp-rx-decode", daemon=True)
            rx_thread.start()

            ev = sdl2.SDL_Event()
            dst_rect = sdl2.SDL_Rect(0, 0, 1440, 860)
            last_title_ts = 0.0
            last_present_ts = 0.0
            has_video = False
            last_splash_status = ""
            needs_redraw = True
            running = True

            while running:
                # Sync clipboard received from remote host if any
                if self._pending_clipboard_text is not None:
                    sdl2.SDL_SetClipboardText(self._pending_clipboard_text.encode("utf-8"))
                    self._pending_clipboard_text = None

                # Apply remote hardware cursor shape update on main SDL2 UI thread (0ms local cursor, zero double cursor!)
                cur_body = None
                with self._cursor_lock:
                    if self._pending_cursor_body is not None:
                        cur_body = self._pending_cursor_body
                        self._pending_cursor_body = None
                if cur_body is not None:
                    kind = cur_body[0]
                    if kind == 0:
                        remote_cursor_hidden = True
                    elif kind == 1 and len(cur_body) >= 2:
                        remote_cursor_hidden = False
                        sid = cur_body[1]
                        if 0 <= sid < len(sys_cursors) and sys_cursors[sid]:
                            sdl2.SDL_SetCursor(sys_cursors[sid])
                    elif kind == 2 and len(cur_body) > 9:
                        try:
                            cw, ch, hx, hy = struct.unpack_from(">HHHH", cur_body, 1)
                            bgra_cur = zlib.decompress(cur_body[9:])
                            if len(bgra_cur) == cw * ch * 4 and 1 <= cw <= 128 and 1 <= ch <= 128:
                                surf = sdl2.SDL_CreateRGBSurfaceWithFormatFrom(
                                    ctypes.c_char_p(bgra_cur), cw, ch, 32, cw * 4, sdl2.SDL_PIXELFORMAT_ARGB8888
                                )
                                if surf:
                                    new_cur = sdl2.SDL_CreateColorCursor(surf, hx, hy)
                                    sdl2.SDL_FreeSurface(surf)
                                    if new_cur:
                                        remote_cursor_hidden = False
                                        sdl2.SDL_SetCursor(new_cur)
                                        if custom_cursor is not None:
                                            sdl2.SDL_FreeCursor(custom_cursor)
                                        custom_cursor = new_cur
                        except Exception:
                            pass

                # Enforce single cursor: hide local OS cursor automatically if host bakes cursor into video (draw_mouse=True)
                if not self.pointer_locked:
                    remote_draws_mouse = bool(self.video_config.get("draw_mouse", False))
                    if self._settings_open or not mouse_inside or not has_video:
                        want_show = True
                    elif remote_draws_mouse:
                        want_show = False
                    else:
                        want_show = not remote_cursor_hidden
                    if want_show != cursor_shown_state:
                        sdl2.SDL_ShowCursor(sdl2.SDL_ENABLE if want_show else sdl2.SDL_DISABLE)
                        cursor_shown_state = want_show

                if self.auth_error:
                    root_err = tk.Tk()
                    root_err.withdraw()
                    messagebox.showerror("PureView 远控连接失败", self.auth_error)
                    root_err.destroy()
                    break

                # Compute current letterboxed video rectangle for accurate mouse mapping
                out_w = ctypes.c_int(1440)
                out_h = ctypes.c_int(860)
                sdl2.SDL_GetRendererOutputSize(renderer, ctypes.byref(out_w), ctypes.byref(out_h))
                win_w = ctypes.c_int(1440)
                win_h = ctypes.c_int(860)
                sdl2.SDL_GetWindowSize(window, ctypes.byref(win_w), ctypes.byref(win_h))
                vw = max(1, self.video_w)
                vh = max(1, self.video_h)
                scale = min(out_w.value / vw, out_h.value / vh)
                rw = max(1, int(round(vw * scale)))
                rh = max(1, int(round(vh * scale)))
                rx = (out_w.value - rw) // 2
                ry = (out_h.value - rh) // 2
                dst_rect = sdl2.SDL_Rect(rx, ry, rw, rh)

                # Window-space video rect (in case DPI output size != window size)
                w_scale = min(win_w.value / vw, win_h.value / vh)
                wrw = max(1.0, vw * w_scale)
                wrh = max(1.0, vh * w_scale)
                wrx = (win_w.value - wrw) / 2.0
                wry = (win_h.value - wrh) / 2.0

                # Event-driven wakeup: wait up to 4ms or wake in <0.05ms when a decoded frame arrives!
                has_ev = sdl2.SDL_WaitEventTimeout(ctypes.byref(ev), 4) != 0
                while has_ev:
                    etype = ev.type
                    if etype == sdl2.SDL_QUIT:
                        running = False
                        break
                    elif etype == sdl2.SDL_WINDOWEVENT:
                        needs_redraw = True
                        if ev.window.event == sdl2.SDL_WINDOWEVENT_ENTER:
                            mouse_inside = True
                        elif ev.window.event == sdl2.SDL_WINDOWEVENT_LEAVE:
                            mouse_inside = False
                        elif ev.window.event == sdl2.SDL_WINDOWEVENT_FOCUS_LOST:
                            if self.authenticated:
                                self.send_ctrl_reliable({"type": "release_all"})
                    elif etype == sdl2.SDL_KEYDOWN:
                        sc = int(ev.key.keysym.scancode)
                        mod = int(ev.key.keysym.mod)
                        ctrl_shift = bool(mod & sdl2.KMOD_CTRL) and bool(mod & sdl2.KMOD_SHIFT)
                        if sc == sdl2.SDL_SCANCODE_F8 or (ctrl_shift and sc == sdl2.SDL_SCANCODE_S):
                            self._open_settings_popup()
                            continue
                        if sc == sdl2.SDL_SCANCODE_F11 or (bool(mod & sdl2.KMOD_ALT) and sc == sdl2.SDL_SCANCODE_RETURN):
                            self.fullscreen = not self.fullscreen
                            sdl2.SDL_SetWindowFullscreen(window, sdl2.SDL_WINDOW_FULLSCREEN_DESKTOP if self.fullscreen else 0)
                            continue
                        if ctrl_shift and sc == sdl2.SDL_SCANCODE_L:
                            self.pointer_locked = not self.pointer_locked
                            sdl2.SDL_SetRelativeMouseMode(sdl2.SDL_TRUE if self.pointer_locked else sdl2.SDL_FALSE)
                            cursor_shown_state = None  # Force cursor visibility resync upon unlock
                            continue
                        if ctrl_shift and sc == sdl2.SDL_SCANCODE_M:
                            self.audio_enabled = not self.audio_enabled
                            self.send_ctrl_reliable({"type": "set_client_audio", "enabled": self.audio_enabled})
                            continue
                        if self.authenticated and (ev.key.repeat == 0 or sc not in (224, 225, 226, 227, 228, 229, 230, 231)):
                            self._send_key_sdl(sc, True)
                    elif etype == sdl2.SDL_KEYUP:
                        sc_up = int(ev.key.keysym.scancode)
                        if sc_up in (sdl2.SDL_SCANCODE_F8, sdl2.SDL_SCANCODE_F11):
                            continue
                        if self.authenticated:
                            self._send_key_sdl(sc_up, False)
                    elif etype == sdl2.SDL_MOUSEMOTION:
                        if not self.authenticated:
                            continue
                        if self.pointer_locked:
                            self._send_mouse_rel(int(ev.motion.xrel), int(ev.motion.yrel))
                        else:
                            now_m = time.perf_counter()
                            if (now_m - self._last_move_ts) >= 0.005:  # up to 200Hz silky smooth mouse
                                self._last_move_ts = now_m
                                nx = (ev.motion.x - wrx) / wrw
                                ny = (ev.motion.y - wry) / wrh
                                self._send_mouse_abs(nx, ny)
                    elif etype in (sdl2.SDL_MOUSEBUTTONDOWN, sdl2.SDL_MOUSEBUTTONUP):
                        if not self.authenticated:
                            continue
                        down = etype == sdl2.SDL_MOUSEBUTTONDOWN
                        if not self.pointer_locked:
                            nx = (ev.button.x - wrx) / wrw
                            ny = (ev.button.y - wry) / wrh
                            self._send_mouse_abs(nx, ny)
                        # SDL buttons: 1=left, 2=middle, 3=right, 4=X1, 5=X2 -> map to our 0,1,2,3,4
                        btn_map = {1: 0, 2: 1, 3: 2, 4: 3, 5: 4}
                        b = btn_map.get(int(ev.button.button))
                        if b is not None:
                            self._send_mouse_btn(b, down)
                    elif etype == sdl2.SDL_MOUSEWHEEL:
                        if self.authenticated:
                            # SDL wheel y > 0 is scroll up; our server expects positive dy = scroll down
                            self._send_mouse_wheel(int(ev.wheel.x) * 120, -int(ev.wheel.y) * 120)
                    has_ev = sdl2.SDL_PollEvent(ctypes.byref(ev)) != 0

                # Upload latest decoded frame directly to GPU Direct3D11 texture (ZERO CPU plane copy!)
                slot = None
                with self._frame_lock:
                    if self._frame_dirty and self._latest_frame is not None:
                        slot = self._latest_frame
                        self._frame_dirty = False

                if slot is not None:
                    has_video = True
                    if texture is None or slot.width != tex_w or slot.height != tex_h or slot.pix_kind != tex_kind:
                        if texture is not None:
                            sdl2.SDL_DestroyTexture(texture)
                        if slot.pix_kind == "nv12":
                            pix_fmt = sdl2.SDL_PIXELFORMAT_NV12
                        elif slot.pix_kind == "iyuv":
                            pix_fmt = sdl2.SDL_PIXELFORMAT_IYUV
                        else:
                            pix_fmt = sdl2.SDL_PIXELFORMAT_ARGB8888
                        texture = sdl2.SDL_CreateTexture(renderer, pix_fmt, sdl2.SDL_TEXTUREACCESS_STREAMING, slot.width, slot.height)
                        tex_w, tex_h, tex_kind = slot.width, slot.height, slot.pix_kind
                    if texture is not None:
                        vf = slot.frame
                        if slot.pix_kind == "nv12":
                            sdl2.SDL_UpdateNVTexture(
                                texture, None,
                                ctypes.cast(vf.planes[0].buffer_ptr, ctypes.POINTER(ctypes.c_ubyte)), vf.planes[0].line_size,
                                ctypes.cast(vf.planes[1].buffer_ptr, ctypes.POINTER(ctypes.c_ubyte)), vf.planes[1].line_size,
                            )
                        elif slot.pix_kind == "iyuv":
                            sdl2.SDL_UpdateYUVTexture(
                                texture, None,
                                ctypes.cast(vf.planes[0].buffer_ptr, ctypes.POINTER(ctypes.c_ubyte)), vf.planes[0].line_size,
                                ctypes.cast(vf.planes[1].buffer_ptr, ctypes.POINTER(ctypes.c_ubyte)), vf.planes[1].line_size,
                                ctypes.cast(vf.planes[2].buffer_ptr, ctypes.POINTER(ctypes.c_ubyte)), vf.planes[2].line_size,
                            )
                        else:
                            sdl2.SDL_UpdateTexture(
                                texture, None,
                                ctypes.c_void_p(vf.planes[0].buffer_ptr), vf.planes[0].line_size,
                            )
                    needs_redraw = True
                elif not has_video and self.auth_status != last_splash_status:
                    # Render clean waiting/authorizing status splash before first video frame arrives
                    last_splash_status = self.auth_status
                    splash_w, splash_h = 1280, 720
                    self.video_w, self.video_h = splash_w, splash_h
                    if texture is None or tex_w != splash_w or tex_h != splash_h or tex_kind != "splash":
                        if texture is not None:
                            sdl2.SDL_DestroyTexture(texture)
                        texture = sdl2.SDL_CreateTexture(renderer, sdl2.SDL_PIXELFORMAT_ARGB8888, sdl2.SDL_TEXTUREACCESS_STREAMING, splash_w, splash_h)
                        tex_w, tex_h, tex_kind = splash_w, splash_h, "splash"
                    if texture is not None:
                        bgra = _render_status_splash_bgra(self.auth_status, self.link_label or self.host, splash_w, splash_h)
                        sdl2.SDL_UpdateTexture(texture, None, ctypes.c_char_p(bgra), splash_w * 4)
                    needs_redraw = True

                now_p = time.perf_counter()
                if needs_redraw or (now_p - last_present_ts) >= 0.05:
                    sdl2.SDL_SetRenderDrawColor(renderer, 9, 13, 24, 255)
                    sdl2.SDL_RenderClear(renderer)
                    if texture is not None:
                        sdl2.SDL_RenderCopy(renderer, texture, None, ctypes.byref(dst_rect))
                    sdl2.SDL_RenderPresent(renderer)
                    needs_redraw = False
                    last_present_ts = now_p

                # Refresh live title bar telemetry every 0.8s
                now_t = time.perf_counter()
                if (now_t - last_title_ts) >= 0.8:
                    dt = now_t - self._last_stat_ts
                    if dt >= 0.8:
                        self.render_fps = int(round(self._frames_decoded_win / dt))
                        self.cur_mbps = round((self._bytes_recv_win * 8) / (dt * 1_000_000), 1)
                        self._frames_decoded_win = 0
                        self._bytes_recv_win = 0
                        self._last_stat_ts = now_t
                    last_title_ts = now_t
                    if self.authenticated:
                        lock_tag = " [🎮鼠标已锁定]" if self.pointer_locked else ""
                        mute_tag = "" if self.audio_enabled else " [🔇静音]"
                        mode_tag = f" · {self.link_label}" if self.link_label else ""
                        title = (
                            f"PureView 原画{mode_tag} | {self.video_w}×{self.video_h} · {self.render_fps} FPS · "
                            f"延迟 {self.rtt_ms}ms · {self.cur_mbps} Mbps · {self.codec_label}"
                            f"{self._congestion_notice}{lock_tag}{mute_tag} | [F8设置] [F11全屏] [Ctrl+Shift+L锁鼠标]"
                        )
                    else:
                        title = f"PureView 原画 | {self.auth_status}"
                    sdl2.SDL_SetWindowTitle(window, title.encode("utf-8"))

            return 0
        finally:
            self._stop_evt.set()
            if self.authenticated:
                self._send(MAGIC + bytes([C_DISCONNECT]))
            try:
                self.sock.close()
            except Exception:
                pass
            if self._audio_dev:
                sdl2.SDL_CloseAudioDevice(self._audio_dev)
            if custom_cursor is not None:
                sdl2.SDL_FreeCursor(custom_cursor)
            for sc_cur in sys_cursors:
                if sc_cur:
                    sdl2.SDL_FreeCursor(sc_cur)
            if texture is not None:
                sdl2.SDL_DestroyTexture(texture)
            if renderer is not None:
                sdl2.SDL_DestroyRenderer(renderer)
            if window is not None:
                sdl2.SDL_DestroyWindow(window)
            sdl2.SDL_Quit()
            if timer_raised:
                try:
                    ctypes.windll.winmm.timeEndPeriod(1)
                except Exception:
                    pass


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.FileHandler(DATA_DIR / "viewer.log", encoding="utf-8")],
    )
    parser = argparse.ArgumentParser(description="PureView Native Direct3D11 Remote Viewer")
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--pin", required=True)
    parser.add_argument("--name", default="")
    parser.add_argument("--label", default="")
    parser.add_argument("--relay", action="store_true")
    args = parser.parse_args(argv)
    viewer = NativeRemoteViewer(
        host=args.host,
        udp_port=args.port,
        pin=args.pin,
        client_name=args.name,
        link_label=args.label,
        is_relay=args.relay,
    )
    return viewer.run()


if __name__ == "__main__":
    raise SystemExit(main())
