"""100% Native Non-Browser 2K/4K Hardware-Accelerated Remote Viewer (SDL2 Direct3D11 + PyAV + Native UDP)."""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import re
import socket
import struct
import threading
import time
import tkinter as tk
import zlib
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from statistics import median, quantiles

import access_keys
import quality_preferences as quality
import session_path
from decode_worker import DecodeJob, DecodeQueue
from direct_quality import DirectQuality
from playback_health import POOR, STALL, PlaybackHealth
from viewer_path import ViewerPath
from viewer_stats import ViewerStats
from paths import DATA_DIR, RESOURCE_DIR

_sdl2_bundled = RESOURCE_DIR / "bin" / "sdl2"
if _sdl2_bundled.is_dir():
    os.environ["PYSDL2_DLL_PATH"] = str(_sdl2_bundled)

import av
import sdl2
from PIL import Image, ImageDraw, ImageFont
from sdl2.surface import SDL_YUV_CONVERSION_BT709

from monitors import enable_dpi_awareness
from route_channel import RouteReader
from settings_bridge import MAX_DROP_FILES, SettingsSession
from stream_size import RESOLUTION_MODES, stream_size
from viewer_files import FileDrops, FilesButton
from udp_proto import (
    C_AUTH,
    C_CTRL,
    C_DISCONNECT,
    C_KEY_SCAN,
    C_MOUSE_ABS,
    C_MOUSE_BTN,
    C_MOUSE_REL,
    C_MOUSE_WHEEL,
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

_HDR_MODES = ("off", "sdr", "software")
_HDR_BANNER_SIZE = (550, 64)
_HDR_ACTIONS = {"enable": (282, 12, 434, 52), "dismiss": (444, 12, 538, 52)}


def _hdr_banner_texture(renderer):
    """Draw once per viewer. The local overlay never opens a modal window."""
    width, height = _HDR_BANNER_SIZE
    image = Image.new("RGBA", (width, height))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, width - 1, height - 1), 12, "#101a30", "#587cb2")
    try:
        face = "C:/Windows/Fonts/msyh.ttc"
        font, small = ImageFont.truetype(face, 16), ImageFont.truetype(face, 13)
    except OSError:
        font, small = ImageFont.load_default(16), ImageFont.load_default(13)
    draw.text((16, 21), "检测到被控端开启 HDR", "#ffffff", font=font, anchor="lm")
    draw.text((16, 43), "若画面发白，可仅在本次连接中转换。", "#cbd5e1", font=small, anchor="lm")
    for key, box in _HDR_ACTIONS.items():
        text, fill = ("开启 HDR → SDR", "#4f46e5") if key == "enable" else ("暂不开启", "#283956")
        draw.rounded_rectangle(box, 8, fill)
        draw.text(((box[0] + box[2]) // 2, 32), text, "#ffffff", font=font, anchor="mm")
    texture = sdl2.SDL_CreateTexture(renderer, sdl2.SDL_PIXELFORMAT_ARGB8888,
                                     sdl2.SDL_TEXTUREACCESS_STATIC, width, height)
    if texture:
        sdl2.SDL_SetTextureBlendMode(texture, sdl2.SDL_BLENDMODE_BLEND)
        sdl2.SDL_UpdateTexture(texture, None, ctypes.c_char_p(image.tobytes("raw", "BGRA")), width * 4)
    return texture


def _hdr_rect(width, height):
    bw, bh = _HDR_BANNER_SIZE
    scale = max(0, min(1, (width - 16) / bw, (height - 20) / bh))
    w, h = round(bw * scale), round(bh * scale)
    return sdl2.SDL_Rect((width - w) // 2, 10, w, h)


def _hdr_hit(rect, x, y):
    if rect and rect.w and rect.h:
        u = (x - rect.x) * _HDR_BANNER_SIZE[0] / rect.w
        v = (y - rect.y) * _HDR_BANNER_SIZE[1] / rect.h
        for action, (left, top, right, bottom) in _HDR_ACTIONS.items():
            if left <= u <= right and top <= v <= bottom:
                return action
    return None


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
    frame: av.VideoFrame  # Keep the plane buffers alive until SDL uploads them.
    codec_label: str = "H.264"
    received_at: float = 0.0
    decoded_at: float = 0.0

    def yuv_mode(self, default: int) -> int:
        # A mapped stream is limited-range SDR. Use the decoded matrix tag
        # (AVCOL_SPC_BT709=1), never the requested mode or the frame size.
        if (self.pix_kind in ("nv12", "iyuv") and self.frame.colorspace == 1
                and self.frame.color_range != 2 and self.frame.format.name != "yuvj420p"):
            return SDL_YUV_CONVERSION_BT709
        return default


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
    draw.text((cx, cy - 86), "PureView Remote · 远程桌面", fill=(241, 245, 249, 255), font=f_title, anchor="mm")
    draw.text((cx, cy - 22), status_text or "正在连接目标电脑...", fill=(56, 189, 248, 255), font=f_sub, anchor="mm")
    if link_label:
        target = f"目标设备：{link_label}"
        if draw.textlength(target, font=f_hint) > 700:
            target = target[:30] + "…" + target[-10:]
        draw.text((cx, cy + 28), target, fill=(148, 163, 184, 255), font=f_hint, anchor="mm")
    draw.text((cx, cy + 92), "快捷键：F8 实时调画质(免重连)   |   F11 全屏   |   Ctrl+Shift+L 锁FPS鼠标", fill=(100, 116, 139, 255), font=f_hint, anchor="mm")
    return img.tobytes("raw", "BGRA")


def _auth_packet(fields: dict) -> bytes:
    return MAGIC + bytes([C_AUTH]) + json.dumps(fields, ensure_ascii=False).encode("utf-8")


def _display_size(window) -> tuple[int, int]:
    """Read physical pixels of the viewer's display on the SDL thread."""
    index = sdl2.SDL_GetWindowDisplayIndex(window)
    mode = sdl2.SDL_DisplayMode()
    if (index >= 0 and sdl2.SDL_GetCurrentDisplayMode(index, ctypes.byref(mode)) == 0
            and mode.w > 0 and mode.h > 0):
        return mode.w, mode.h
    return 0, 0


class NativeRemoteViewer(ViewerPath):
    """Zero-browser Direct3D11 YUV hardware renderer + PyAV zero-buffer decoder + Native UDP client."""

    def __init__(
        self,
        host: str,
        udp_port: int,
        pin: str,
        client_name: str = "",
        link_label: str = "",
        is_relay: bool = False,
        *,
        device_id: str = "",
        password: str | None = None,
        controller_key: access_keys.Ed25519PrivateKey | None = None,
        account_key: access_keys.Ed25519PrivateKey | None = None,
        account_trust: dict[str, str] | None = None,
        account_resume: bool = False,
        resolution_mode: str = "remote",
        resolution_override: bool = False,
    ) -> None:
        self.host = host
        self.udp_port = int(udp_port)
        self._password_mode = password is not None
        self._account_mode = account_key is not None
        access_keys.validate_account_options(self._account_mode, account_trust, account_resume)
        if self._account_mode and (self.host != "127.0.0.1" or not re.fullmatch("[A-Z0-9]{4,32}", device_id)
                                   or pin or self._password_mode or controller_key is not None):
            raise ValueError("同账号连接的目标或凭据无效。")
        self.pin = "" if self._password_mode else str(pin)
        self._password = password
        self._expected_device_id = device_id
        self._controller_key = controller_key if self.pin else None
        self._account_key = account_key
        self._account_trust = dict(account_trust) if account_trust is not None else None
        self._account_resume = account_resume
        self._resume_rejected = False
        self.client_name = client_name or socket.gethostname()
        self.link_label = link_label
        self._link_target = link_label.partition("·")[0] or self.host
        self.is_relay = bool(is_relay)
        self._read_route: Callable[[], str] | None = None
        self._session_pipe = None
        self._init_path()
        self._auth_sent = False
        self._route = "relay" if self.is_relay else ("direct" if link_label.endswith("·P2P直连") else "")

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
        self._profile_path = quality.for_device(DATA_DIR, device_id)
        self._choice = quality.load(self._profile_path)
        self._size_override = resolution_override or resolution_mode == "controller"
        if self._size_override and resolution_mode in RESOLUTION_MODES:
            self._choice = self._choice.with_size(resolution_mode)
        self.resolution_mode = self._choice.mode
        self._profile_gen = None
        self._await_profile = self._profile_path is not None
        self._profile_retry = False
        self._metadata_supported = False
        self._metadata_due: tuple[float, ...] = ()
        self._video_revision = -1
        self._office_pending = False
        self._fixed_quality = False
        self._profile_write = None
        self._controller_size = (0, 0)
        self.video_config: dict = {"codec": "h264", "width": 0, "height": 0, "fps": 60, "bitrate_mbps": 15, "chroma": "420", "preset": "ull", "monitor_index": 0, "draw_mouse": False}
        self.audio_enabled = self._choice.local.get("audio", True)
        self._hwaccel_dev = _detect_preferred_hwaccel()
        self._wake_event_type: int = 0

        # Hardware cursor sync state (eliminates double cursor & ghosting!)
        self._cursor_lock = threading.Lock()
        self._pending_cursor_body: bytes | None = None

        # Reliable control resend tracker
        self._ctrl_lock = threading.RLock()
        self._req_seq = 0
        self._pending_ctrl: dict[int, tuple[bytes, float, int]] = {}
        self._hot_bitrate = False
        self._direct_generation = None
        self._direct: DirectQuality | None = None
        self._wheel_time = float("-inf")
        self._direct_check = 0.0
        self._last_direct_ping = 0
        self._auto_video_rid = 0
        self._manual_rate_rid = 0
        self._requested_rate = 0
        self._requested_rate_until = 0.0
        # Original value followed by our temporary steps, e.g. (40, 10, 5).
        self._relay_overrides: dict[str, tuple[object, ...]] = {}
        self._restore_until = 0.0

        # Only the UDP receiver owns reassembly and requests repairs.
        self._reassembler = FrameReassembler()
        self._next_key_request = 0.0
        self._initial_key_deadline = 0.0
        self._decode_queue = DecodeQueue(self._frame_lock)
        # Only the video worker may create, call or release these codecs.
        self._vdec: av.CodecContext | None = None
        self._bgra_converter = None
        self._vdec_codec_id: int = -1
        self._vdec_gen: int = -1
        self._waiting_key = True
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
        self._reset_relay_recovery()
        self._hdr_status = ""
        self._hdr_detail = "等待被控端报告实际转换状态"
        self._hdr_seen: set[int] = set()
        self._hdr_prompt: int | None = None
        self._hdr_pending_until = 0.0
        self._hdr_display = ""
        self._hdr_restore_supported = False
        self._hdr_restore_target = None
        self._hdr_eligible = False
        self._settings_notice = ""

        # Audio state (SDL2 native low-latency playback)
        self._audio_dev: int = 0
        self._adec: av.CodecContext | None = None
        self._aresampler = av.AudioResampler(format="s16", layout="stereo", rate=48000)

        # Telemetry
        self.video_w = 1920
        self.video_h = 1080
        self.codec_label = "H.264"
        self.rtt_ms = 0
        # A rolling diagnostics window, separate from the live RTT and relay guard.
        self._rtt_samples: deque[tuple[float, float]] = deque(maxlen=128)
        self._decode_samples: deque[tuple[float, float]] = deque(maxlen=1600)
        self.server_fps = 0.0
        self.cur_mbps = 0.0
        self.render_fps = 0
        self._last_video_present = 0.0
        self._presented_frames = 0
        self._viewer_stats = ViewerStats()
        self._playback = PlaybackHealth()
        self._playback_visible = True
        self._playback_since = self._next_playback_report = 0.0
        self._bytes_recv_win = 0
        self._last_stat_ts = time.perf_counter()

        # Viewer UI state
        self.fullscreen = self._choice.local.get("fullscreen", False)
        self.pointer_locked = False
        self._restore_lock = self._choice.local.get("locked", False)
        self.mouse_sens = 1.0
        self._files_port = 0
        self._files_lan = False
        self._files_options = None
        self._files_panel = None
        self._settings_open = False
        self._settings: SettingsSession | None = None
        self._pending_clipboard_text: str | None = None
        self._last_move_ts = 0.0
        self._pending_move: tuple[float, float] | None = None

    # ---------------- UDP Send Helpers ----------------
    def _launcher_requested_stop(self) -> bool:
        if self._session_pipe is None:
            return False
        try:
            while self._session_pipe.poll():
                data = self._session_pipe.recv_bytes(8)
                if data == b"X":
                    return True
                if data[:1] in (b"M", b"E", b"B", b"V"):
                    self._path_queue.put(data)
            return False
        except (EOFError, OSError):
            return True  # The launcher exited.

    def _send(self, payload: bytes) -> None:
        try:
            self.sock.sendto(payload, self.target)
        except OSError:
            pass

    def send_ctrl_reliable(self, obj: dict) -> int:
        if obj.get("type") == "set_video":
            # An encoder restart is expected, including after an HDR switch.
            self._reset_playback()
        with self._ctrl_lock:
            self._req_seq += 1
            rid = self._req_seq
            pkt = MAGIC + bytes([C_CTRL]) + struct.pack(">I", rid) + json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._pending_ctrl[rid] = (pkt, time.monotonic(), 0)
        self._send(pkt)
        return rid

    def _send_mouse_abs(self, nx: float, ny: float) -> None:
        x = max(0, min(65535, int(round(nx * 65535.0))))
        y = max(0, min(65535, int(round(ny * 65535.0))))
        self._send(MAGIC + bytes([C_MOUSE_ABS]) + struct.pack(">HH", x, y))

    def _flush_mouse_move(self, *, force: bool = False) -> None:
        """Keep the last absolute position even when motion stops inside the 5 ms interval."""
        if self._pending_move is None:
            return
        if not self.authenticated or self.pointer_locked:
            self._pending_move = None
            return
        now = time.perf_counter()
        if force or now - self._last_move_ts >= 0.005:
            self._send_mouse_abs(*self._pending_move)
            self._pending_move = None
            self._last_move_ts = now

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
            self._wheel_time = time.monotonic()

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
        # Prefer GPU decode with software fallback for unsupported formats.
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
        self._bgra_converter = None
        with self._frame_lock:
            self._decode_samples.clear()
        self._vdec_codec_id = codec_id
        self._vdec_gen = stream_gen
        self._waiting_key = True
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

    def _cancel_auto_video(self) -> None:
        # Caller holds _ctrl_lock. Do not discard unrelated ACKs (e.g. HDR).
        self._pending_ctrl.pop(self._auto_video_rid, None)
        self._auto_video_rid = 0

    def _send_relay_cap(self, *, size: dict | None = None, **limits) -> None:
        with self._ctrl_lock:
            if self._user_manual_config:
                return
            self._cancel_auto_video()
            for key, value in limits.items():
                if key not in self.video_config or self.video_config[key] == value:
                    continue
                current = self.video_config[key]
                history = self._relay_overrides.get(key, ())
                if current not in history:
                    history = (current,)
                self._relay_overrides[key] = (*history, value)
            # Size is a session preference. A return to direct routing should
            # restore only the temporary bandwidth limits.
            self._auto_video_rid = self.send_ctrl_reliable(
                {"type": "set_video", "persist": False, **(size or {}), **limits}
            )

    def _poll_route(self, now: float) -> None:
        """Read the launcher's verified route without reconnecting or touching auth."""
        if self._read_route is None:
            return
        try:
            if isinstance(self._read_route, RouteReader):
                route, relay = self._read_route.snapshot()
            else:
                route, relay = self._read_route(), ""
        except (OSError, ValueError, BufferError):
            self._read_route = None
            route, relay = "", ""
        self._confirmed_relay = route == "relay"
        # A failed bandwidth probe belongs to that relay only. Keep the live
        # stream, in-flight trial and cooldown through a handoff. An unknown
        # label or a brief loss of route telemetry is not a new path.
        if route == "relay" and relay and self._route == "relay":
            if self._quality_relay and relay != self._quality_relay:
                self._relay_ceiling = 120
            self._quality_relay = relay
        path = {"direct": "P2P直连", "relay": "中继"}.get(route, "路径待确认")
        if route == "relay" and relay:
            path += f"（{relay}）"
        label = f"{self._link_target}·{path}"
        if label != self.link_label:
            self.link_label = label
            self._reset_playback()
            self._relay_clean_since = 0.0
        if route in ("direct", "relay") and route != self._route:
            self._route = route
            self.is_relay = route == "relay"
            self._rtt_baseline_ms = self._high_rtt_streak = 0
            with self._frame_lock:
                self._rtt_samples.clear()
            self._congestion_notice = ""
            self._last_congestion_step_ts = now
            self._reset_relay_recovery()
            self._quality_relay = relay if self.is_relay else ""
            self._startup_downshift_stage = 0
            self._relay_capped_once = False
            with self._ctrl_lock:
                self._cancel_auto_video()
                if self._await_profile:
                    return
                if self.authenticated and self.is_relay:
                    self._authed_ts = now
                    self._relay_capped_once = True
                    self._limit_relay_startup(10, 60)
                elif self._relay_overrides:
                    # The route change may precede the host's config_updated.
                    self._restore_until = now + 4.0

        if self._office_pending and self._direct_available() and self._profile_gen is not None:
            # A relay may be the first path. Combine restoration and the
            # Office preset in one transaction on the first direct path.
            with self._ctrl_lock:
                if self._office_pending and self._office_available():
                    self._restore_profile()
                    return
        if self.is_relay or not self._relay_overrides or (self._profile_gen is not None and route != "direct"):
            return
        with self._ctrl_lock:
            if self._user_manual_config:
                self._relay_overrides.clear()
                return
            restore = {}
            for key, history in self._relay_overrides.items():
                current = self.video_config.get(key)
                if current != history[0] and current in history[1:]:
                    # A further change is in flight. Wait for its confirmation
                    # before sending one restore, even if other keys already match.
                    if current != history[-1] and now < self._restore_until:
                        return
                    restore[key] = history[0]
            if not restore and now < self._restore_until:
                return
            self._relay_overrides.clear()
            if restore:
                # Guard returning preferences just like the initial restore.
                # Legacy relay tuning can also contain session-only GOP fields.
                if self._profile_gen is not None and restore.keys() <= quality.FIELDS:
                    restore["restore_gen"] = self._profile_gen
                self._auto_video_rid = self.send_ctrl_reliable({"type": "set_video", "persist": False, **restore})

    def _remember(self, choice: quality.Choice) -> None:
        if not self._profile_path or not self.authenticated:
            return
        try:
            self._profile_write = quality.save(self._profile_path, choice)
            self._choice = choice
        except (ValueError, TypeError, RuntimeError):
            self._settings_notice = " [设备偏好未保存]"

    def _remember_local(self, **changes) -> None:
        # UI controls and the receiver's verified route callbacks share a single
        # ordered snapshot. Never copy automatic rate changes into this file.
        if not self.authenticated or self._profile_path is None:
            return
        with self._ctrl_lock:
            local = {**self._choice.local, **changes}
            if local != self._choice.local:
                self._remember(replace(self._choice, local=local))

    def _set_audio(self, enabled: bool) -> None:
        if self.audio_enabled == enabled:
            return
        self.audio_enabled = enabled
        self._remember_local(audio=enabled)
        self.send_ctrl_reliable({"type": "set_client_audio", "enabled": enabled})
        if not enabled and self._audio_dev:
            sdl2.SDL_ClearQueuedAudio(self._audio_dev)

    def _set_locked(self, locked: bool, *, remember: bool = False) -> None:
        self._pending_move = None
        if sdl2.SDL_SetRelativeMouseMode(sdl2.SDL_TRUE if locked else sdl2.SDL_FALSE) == 0:
            self.pointer_locked = locked
            if remember:
                self._remember_local(locked=locked)

    def _window_size(self) -> tuple[int, int]:
        if "window" not in self._choice.local:
            return 1440, 860
        w, h = self._choice.local["window"]
        bounds = sdl2.SDL_Rect()
        if sdl2.SDL_GetDisplayUsableBounds(0, ctypes.byref(bounds)) == 0 and bounds.w and bounds.h:
            w, h = min(w, max(120, bounds.w - 16)), min(h, max(120, bounds.h - 48))
        return w, h

    def _saved_hdr(self, index: int) -> str | None:
        if (not self._hdr_restore_supported or not self._hdr_eligible
                or index != self.video_config.get("monitor_index")
                or not 0 <= index < len(self.monitors)
                or quality.display_key(self.monitors[index]) != self._hdr_display
                or self._hdr_pending_until):
            return None
        return self._choice.local.get("hdr", {}).get(self._hdr_display)

    def _restore_profile(self) -> None:
        """Called under _ctrl_lock. Only one startup edit, even after a new IDR or generation."""
        self._await_profile = False
        self._office_pending = False
        if self._size_override:
            self._remember(self._choice)
            self._size_override = False
        vc = self.video_config
        office = self._choice.automatic and self._office_available()
        desired = self._choice.desired(vc, self.monitors, self._controller_size, office)
        index = desired.get("monitor_index", vc["monitor_index"])
        if index != vc["monitor_index"] and self._choice.local.get("hdr"):
            # Wait for the new monitor's own metadata before considering HDR.
            self._hdr_restore_target = index
        elif (hdr := self._saved_hdr(index)) in ("sdr", "software"):
            desired["hdr_mode"] = hdr
            self._hdr_prompt = None
        self._fixed_quality = not self._choice.automatic
        self._cancel_auto_video()
        self._relay_overrides.clear()
        if not self._direct_available():
            self._office_pending = self._choice.automatic and self._choice.mode == "remote"
            self._relay_capped_once = self.is_relay
            for key, limit in (("bitrate_mbps", 10), ("fps", 60), ("chroma", "420")):
                preferred = desired.get(key, vc[key])
                cap = limit if key == "chroma" else min(limit, preferred)
                if cap != preferred:
                    self._relay_overrides[key] = (preferred, cap)
                desired[key] = cap
        changed = {k: v for k, v in desired.items() if vc.get(k) != v}
        if "width" in changed or "height" in changed:
            changed.update(width=desired["width"], height=desired["height"])
        if changed:
            self._auto_video_rid = self.send_ctrl_reliable(
                dict(type="set_video", persist=False, restore_gen=self._profile_gen, **changed))

    def _startup_profile(self, now: float) -> None:
        # AUTH_OK and VIDEO_CONFIG may arrive in either order. The first
        # frame and input need not wait for the capability announcement.
        if not self._await_profile or not self.authenticated:
            return
        with self._ctrl_lock:
            if not self._await_profile:
                return
            if self._profile_gen is not None and self._profile_gen == self._reassembler.stream_gen:
                if self.is_relay or self._direct_available() or now - self._authed_ts >= 1:
                    self._restore_profile()
            elif self._direct_generation is not None or (self._ever_decoded and now - self._authed_ts >= 2):
                self._await_profile = False
                self._apply_startup_video()
            elif (not self._profile_retry and self._reassembler.stream_gen is not None
                  and now - self._authed_ts >= .45):
                # The first metadata datagram may be lost or arrive before
                # authentication. Never request another keyframe for this.
                self._profile_retry = True
                self.send_ctrl_reliable({"type": "get_video_config"})

    def _apply_startup_video(self) -> None:
        """Apply the size and any relay cap together to avoid restarting twice."""
        vc = self.video_config
        w, h = stream_size(self.resolution_mode, self.monitors, vc["monitor_index"], self._controller_size)
        size = {} if (vc["width"], vc["height"]) == (w, h) else {"width": w, "height": h}
        if self.is_relay and not self._relay_capped_once and not self._user_manual_config:
            self._relay_capped_once = True
            self._limit_relay_startup(10, 60, size=size)
        elif size:
            self.send_ctrl_reliable({"type": "set_video", "persist": False, **size})

    def _limit_relay_startup(self, bitrate: int, fps: int, *, size: dict | None = None) -> None:
        """Cap bandwidth without raising a low bitrate/FPS."""
        vc = self.video_config
        current = int(vc["bitrate_mbps"])
        if current <= bitrate and vc["chroma"] == "420" and int(vc["fps"]) <= fps:
            if size:
                self.send_ctrl_reliable({"type": "set_video", "persist": False, **size})
            return
        if not size and self._hot_bitrate and vc["chroma"] == "420" and int(vc["fps"]) <= fps:
            # Changing GOP structure would forfeit an in-place rate update.
            self._send_relay_cap(bitrate_mbps=bitrate)
            return
        self._send_relay_cap(size=size, bitrate_mbps=min(current, bitrate), fps=min(int(vc["fps"]), fps),
                             chroma="420", gop_seconds=1)

    def _reset_relay_recovery(self) -> None:
        self._quality_relay = ""
        self._last_emergency = 0.0
        self._relay_load = deque(maxlen=5)
        self._relay_clean_since = 0.0
        self._relay_last_stat = 0.0
        self._relay_last_drops = self._reassembler.incomplete_drops
        self._relay_next_raise = 0.0
        self._relay_ceiling = 120
        self._relay_trial_rate = 0
        self._relay_trial_format = {}
        self._relay_trial_until = 0.0
        self._repair_burst = deque(maxlen=3)
        self._pressure_stamp = 0.0
        self._pressure_drops = self._reassembler.incomplete_drops
        self._pressure_local = self._decode_queue.dropped
        self._pressure_repair = None
        self._pressure_streak = 0

    def _record_repair(self, fid: int, now: float) -> None:
        """Avoid another encoder restart while repeated repairs mask packet loss."""
        if self._direct is not None:
            self._direct.repair(fid)
        if self._measuring_playback():
            self._playback.repaired(fid)
        if not self.is_relay or self._user_manual_config:
            return
        history = self._repair_burst
        if history and history[-1][0] == fid:
            return  # Retries of the same missing frame are one incident.
        history.append((fid, now))
        if len(history) == 3 and now - history[0][1] <= 2.0:
            self._relay_clean_since = 0.0
            self._relay_next_raise = max(self._relay_next_raise, now + 12.0)

    def _reset_playback(self) -> None:
        self._playback_since = time.perf_counter()
        self._playback.reset()

    def _measuring_playback(self) -> bool:
        # A manual picture profile does not opt out of automatic routing.
        return (self.authenticated and self.is_relay and self._relay_available and not self._no_alternate
                and self._session_pipe is not None and self._playback_visible
                and not self._relay_selected and not self._relay_pending)

    def _report_playback(self, now: float) -> None:
        """Only RX writes to the launcher pipe. Do not send diagnostics over UDP."""
        if now < self._next_playback_report:
            return
        self._next_playback_report = now + 1.0
        if not self._measuring_playback() or now < self._hdr_pending_until:
            return
        # All frame and PONG timestamps are perf_counter, independent of
        # the monotonic clock used for control and quality timers on Windows.
        stamp = time.perf_counter()
        since = self._playback_since
        rtt_start, decode_start = max(since, stamp - 5), max(since, stamp - 2)
        rtts = [(ts, ms) for ts, ms in self._rtt_samples if ts >= rtt_start]
        with self._frame_lock:
            decoded = self._decode_samples[-1][0] if self._decode_samples else 0.0
            recent = [ms for ts, ms in self._decode_samples if ts >= decode_start]
        fps = self.video_config.get("fps")
        report = self._playback.sample(
            stamp, fps=fps if type(fps) in (float, int) else 0,
            server_fps=self.server_fps if rtts and stamp - rtts[-1][0] <= 2 else 0.0,
            last_decoded=decoded if decoded >= since else 0.0,
            decode_ms=median(recent) if recent else 0.0,
            drops=self._reassembler.incomplete_drops, rtts=rtts, visible=self._playback_visible,
        )
        if not report or since != self._playback_since or not self._measuring_playback():
            return
        if report[1] & (STALL | POOR):
            # Wait for a fresh healthy window before restarting the encoder
            # for a bitrate increase. The emergency congestion guard stays live.
            self._relay_clean_since = 0.0
        try:
            self._session_pipe.send_bytes(report)
        except (ValueError, OSError):
            self._relay_available = False

    def _recover_relay_quality(self, now: float) -> None:
        """Probe gradually after uninterrupted delivery, with a slower restart path."""
        if not self._relay_overrides:
            return
        if (self._relay_pending or not self._playback_visible or self._waiting_key or now < self._hdr_pending_until
                or (self._reassembler.waiting_keyframe and self._reassembler.get_keyframe_progress() is None)
                or now - self._last_decoded_ts > 0.35 or self._high_rtt_streak):
            self._relay_clean_since = 0.0
            return

        # The receiver checks every 10 ms. Count each independent throughput
        # and presentation window only once, even if the renderer stops updating.
        stamp = self._last_stat_ts
        if stamp == self._relay_last_stat:
            return
        interval = stamp - self._relay_last_stat
        self._relay_last_stat = stamp
        drops = self._reassembler.incomplete_drops
        lost = drops != self._relay_last_drops
        self._relay_last_drops = drops
        vc = self.video_config
        current = int(vc["bitrate_mbps"])
        # Only recover our own confirmed limits. An ACK alone doesn't confirm
        # the encoder change. Never override another viewer's new settings.
        limits = self._relay_overrides.copy()
        requested = int(vc["fps"])
        source = min(requested, self.server_fps) if self.server_fps > 0 else requested
        if (lost or not 0.5 <= interval <= 1.5 or current <= 0 or self.cur_mbps < current * 0.6
                or source < requested * 0.35 or self.render_fps < source * 0.75
                or any(vc.get(key) != history[-1] for key, history in limits.items())):
            self._relay_clean_since = 0.0
            return
        if not self._relay_clean_since:
            self._relay_clean_since = stamp
            self._relay_load.clear()
        # Variable-rate desktop content often dips for a single interval.
        # Require sustained use, without treating a keyframe spike as spare
        # capacity or demanding that a 30 FPS source render at 60 FPS.
        self._relay_load.append(min(1.0, self.cur_mbps / current))
        if (now < self._relay_next_raise or len(self._relay_load) < self._relay_load.maxlen
                or sum(self._relay_load) < 0.8 * len(self._relay_load)):
            return

        original = int(limits.get("bitrate_mbps", (current,))[0])
        target = min(original, self._relay_ceiling, current + max(1, min(4, current // 5)))
        change = {}
        if target > current:
            change["bitrate_mbps"] = target
        if target == original:
            for key in ("fps", "chroma", "gop_seconds"):
                if key in limits and limits[key][0] != vc[key]:
                    change[key] = limits[key][0]
        # After a first-frame rescue, restore the per-frame budget before
        # doubling FPS. Jumping from 7M/30 to 8M/60 loses 43% per frame.
        elif target >= 12 and "fps" in limits:
            fps = min(45 if target < 15 else 60, int(limits["fps"][0]))
            if fps > vc["fps"]:
                change["fps"] = fps
        if not change:
            return
        # Only the active encoder can attest to live rate control. A codec
        # switch or format restore must still use the full stability window.
        live = self._hot_bitrate and change.keys() == {"bitrate_mbps"}
        window = 4 if live else 12
        if stamp - self._relay_clean_since < window:
            return

        # PONGs and title-bar telemetry use perf_counter; never subtract their
        # timestamps from monotonic() on Windows. No extra network probes.
        pongs = [(ts, ms) for ts, ms in self._rtt_samples if ts >= stamp - window]
        self._relay_clean_since = 0.0
        if (len(pongs) < 2 * window or pongs[-1][0] - pongs[0][0] < window - 1
                or not 0 <= time.perf_counter() - pongs[-1][0] <= 0.9
                or any(b[0] - a[0] > 1.0 for a, b in zip(pongs, pongs[1:]))):
            return
        rtts = [ms for _, ms in pongs]
        if (min(rtts) <= 0 or max(rtts) > 140 or max(rtts) - min(rtts) > 30
                or (self._rtt_baseline_ms and max(rtts) > self._rtt_baseline_ms + 60)):
            return

        # Avoid stacking probes while the preceding change is still on trial.
        self._relay_next_raise = now + (6.0 if live else 30.0)
        self._relay_trial_rate = current
        self._relay_trial_format = {k: vc[k] for k in change if k != "bitrate_mbps"}
        self._relay_trial_until = now + (6.0 if live else 15.0)
        log.info("Healthy relay: trying %d -> %d Mbps", current, target)
        self._send_relay_cap(**change)

    def _relay_trial_failed(self) -> bool:
        """Roll back an increase before queues reach the emergency threshold."""
        rates = self._relay_overrides.get("bitrate_mbps")
        if not rates or rates[-1] != self.video_config["bitrate_mbps"] or rates[-1] <= self._relay_trial_rate:
            return False
        if self._reassembler.incomplete_drops - self._relay_last_drops >= 3:
            return True
        if self.rtt_ms < 180 or len(self._rtt_samples) < 4:
            return False
        recent = list(self._rtt_samples)[-4:]
        return (0.8 <= recent[-1][0] - recent[0][0] <= 2.0
                and 0 <= time.perf_counter() - recent[-1][0] <= 0.9
                and all(ms >= 180 for _, ms in recent))

    def _relay_video_pressure(self, now: float) -> bool:
        """Tiny PONGs can be fast even as the path loses large video frames.

        Use independent display windows, including single-relay connections
        without route diagnostics. Never use missing frames alone as loss.
        """
        stamp = self._last_stat_ts
        if stamp == self._pressure_stamp:
            return False
        previous, self._pressure_stamp = self._pressure_stamp, stamp
        drops = self._reassembler.incomplete_drops
        repair = self._repair_burst[-1] if self._repair_burst else None
        missing = (drops > self._pressure_drops or
                   (repair is not None and repair != self._pressure_repair and 0 <= now - repair[1] <= 1.5))
        self._pressure_drops, self._pressure_repair = drops, repair
        with self._frame_lock:
            local = self._decode_queue.dropped
        if local != self._pressure_local:
            self._pressure_local = local
            self._relay_clean_since = 0.0
            self._pressure_streak = 0
            return False
        interval = stamp - previous
        expected = min(self.server_fps, int(self.video_config["fps"]))
        # Neither a quiet source nor delayed or repeated measurement windows
        # justify trading detail for bandwidth. Require fresh host feedback.
        if (not missing or expected < 5 or self._relay_pending
                or not self._playback_visible or now < self._hdr_pending_until
                or not 0.5 <= interval <= 1.5 or self.render_fps >= expected * 0.75
                or not self._rtt_samples or self._rtt_samples[-1][0] <= previous
                or not 0 <= time.perf_counter() - self._rtt_samples[-1][0] <= 0.9
                or any(self.video_config.get(k) != h[-1] for k, h in self._relay_overrides.copy().items())):
            self._pressure_streak = 0
            return False
        # Local overload can reduce presented FPS without reducing received
        # FPS. Ignore it even when a few packets also happened to need repair.
        with self._frame_lock:
            costs = [ms for ts, ms in self._decode_samples if previous < ts <= stamp]
        if len(costs) >= expected * interval * 0.80 or (costs and median(costs) > 1000 / expected):
            self._pressure_streak = 0
            return False
        self._relay_clean_since = 0.0
        self._pressure_streak += 1
        return self._pressure_streak >= (2 if self._hot_bitrate else 3)

    def _direct_available(self) -> bool:
        return (self.authenticated and not self.is_relay
                and self.link_label.endswith(("·P2P直连", "·局域网直连"))
                and self._direct_generation is not None
                and self._direct_generation == self._reassembler.stream_gen)

    def _office_available(self) -> bool:
        if not self._direct_available() or not self._hot_bitrate:
            return False
        if self.video_w * self.video_h >= 3200 * 1800:
            return True
        idx, monitors = self.video_config.get("monitor_index"), self.monitors
        if type(idx) is not int or not 0 <= idx < len(monitors) or not isinstance(monitors[idx], dict):
            return False
        w, h = monitors[idx].get("width"), monitors[idx].get("height")
        return type(w) is int and type(h) is int and w * h >= 3200 * 1800

    def _check_direct_quality(self, now: float) -> None:
        # RX owns the sampler. A route handoff, generation change or manual
        # edit must never transfer a temporary rate into the user's profile.
        if now < self._direct_check:
            return
        self._direct_check = now + .04
        base = self.video_config.get("bitrate_mbps")
        fps = self.video_config.get("fps")
        if not (self._direct_available() and self._hot_bitrate and self._ever_decoded
                and not self._fixed_quality and not self._await_profile
                and self._playback_visible and not self._user_manual_config and not self._relay_overrides
                and type(fps) is int and 15 <= fps <= 144
                and self.video_w * self.video_h >= 3200 * 1800 and type(base) is int and 15 <= base <= 50):
            self._direct = None
            return
        wire = self._reassembler
        office = all(self.video_config.get(k) == value for k, value in quality.OFFICE.items())
        if self._direct is None or self._direct.base != base or self._direct.office != office:
            self._direct = DirectQuality(base, now, wire.incomplete_drops, wire.fec_recoveries, office=office)
        presented = time.perf_counter() - self._last_video_present
        # Normal periodic IDRs also set waiting_keyframe during assembly.
        # Only a reference gap with no IDR in flight indicates a broken GOP.
        missing = wire.waiting_keyframe and wire.get_keyframe_progress() is None
        # Dragging the window can pause SDL presentation while the network
        # and decoder remain healthy. Pause increases without cutting the rate.
        stalled = presented > .25 and now - self._last_decoded_ts > .20
        rate = self._direct.sample(
            now, wheel=self._wheel_time, drops=wire.incomplete_drops, repaired=wire.fec_recoveries,
            smooth=min(self.render_fps, self.server_fps) >= fps * .82 and presented < .12,
            stalled=stalled or missing or self._decode_queue.needs_keyframe)
        if rate is not None:
            with self._ctrl_lock:
                if self._user_manual_config:
                    return
                # Each fresh sample supersedes the previous one. An old
                # request retried after a path change would renew a bad rate.
                rid = self.send_ctrl_reliable({"type": "direct_quality", "base": base, "mbps": rate,
                                               "stream_gen": wire.stream_gen})
                self._pending_ctrl.pop(rid, None)

    def _check_relay_quality(self, now: float) -> None:
        if not self.is_relay or self._user_manual_config:
            return
        if not self._ever_decoded:
            if self._authed_ts > 0:
                if not self._startup_downshift_stage and now - self._authed_ts >= 4.2:
                    self._startup_downshift_stage = 1
                    self._limit_relay_startup(5, 30)
            return
        stalled = self._last_decoded_ts > 0 and now - self._last_decoded_ts >= 3.0
        if now >= self._relay_trial_until:
            self._relay_trial_rate = 0
        # A stale RTT during a disconnect must not trigger another downshift
        # every five seconds while there is no feedback from the host.
        emergency = self._high_rtt_streak >= 3 or (
            stalled and self.rtt_ms >= 260 and self._rtt_samples
            and 0 <= time.perf_counter() - self._rtt_samples[-1][0] <= 1.5
        )
        pressure = self._relay_video_pressure(now)
        rollback = not emergency and self._relay_trial_rate and self._relay_trial_failed()
        if not emergency and not pressure and not rollback:
            self._recover_relay_quality(now)
            return
        if now - self._last_congestion_step_ts < (2.0 if pressure and self._hot_bitrate else 5.0):
            return

        vc = self.video_config
        current = int(vc["bitrate_mbps"])
        fps = int(vc["fps"])
        if emergency:
            estimated = int(self.cur_mbps * 0.85) if self.cur_mbps >= 1.5 else current // 2
            target = max(2, min(current - 2, estimated))
            # A quiet desktop is not a capacity estimate. With frames still
            # flowing, limit the first step. Persistent queues, extreme RTT
            # or an actual stall still use the full emergency cut.
            if (0 < self.rtt_ms < 900 and self._last_decoded_ts > 0
                    and 0 <= now - self._last_decoded_ts <= 0.5
                    and (not self._last_emergency or now - self._last_emergency > 10)):
                floor = self._relay_trial_rate or current - max(1, current // 5)
                target = max(target, min(current - 1, floor))
            self._last_emergency = now
        elif self._relay_trial_rate and current > self._relay_trial_rate:
            target = self._relay_trial_rate
        else:
            # Retain resolution, frame rate and chroma for early video loss.
            target = max(2, current - max(1, current // 5))
        # Reduce bandwidth first. Keep animation smooth unless even a low rate
        # is congested, or the decoder is already stalled.
        target_fps = min(30, fps) if emergency and target <= 5 and (stalled or current <= 5) else fps
        self._relay_clean_since = 0.0
        self._relay_next_raise = now + 30.0
        restore = {}
        if self._relay_trial_rate:
            # A failed joint probe must not leave the extra frames competing
            # for fewer bits. Restore only our own confirmed format changes.
            limits = self._relay_overrides.copy()
            restore = {k: old for k, old in self._relay_trial_format.items()
                       if k in limits and vc.get(k) == limits[k][-1]}
            target_fps = min(target_fps, restore.pop("fps", fps))
            # Do not keep trying a rate that failed on this relay route.
            self._relay_ceiling = min(self._relay_ceiling, self._relay_trial_rate, max(2, current - 1))
            self._relay_trial_rate = 0
        self._pressure_streak = 0
        rate_only = not emergency or (self._hot_bitrate and fps == target_fps and vc["chroma"] == "420")
        if not restore and target == current and target_fps == fps and (rate_only or vc["chroma"] == "420"):
            if self.rtt_ms >= 1000:
                self._congestion_notice = " [中继拥堵]"
            return
        self._last_congestion_step_ts = now
        self._high_rtt_streak = 0
        self._congestion_notice = f" [防拥堵→{target}M]"
        log.info("Relay congestion: RTT=%dms -> %dM %dfps", self.rtt_ms, target, target_fps)
        if not rate_only:
            restore["chroma"] = "420"
        if not rate_only or target_fps != fps:
            restore["fps"] = target_fps
        self._send_relay_cap(bitrate_mbps=target, **restore)

    # ---------------- UDP receive and video decode threads ----------------
    def _rx_loop(self) -> None:
        if self._decode_queue.closed:
            self._decode_queue = DecodeQueue(self._frame_lock)
        worker = threading.Thread(target=self._decode_loop, name="video-decode", daemon=True)
        worker.start()
        try:
            self._receive_packets()
        finally:
            self._decode_queue.close(drain=not self._stop_evt.is_set())
            # The SDL thread uses a bounded join on RX. Never close a codec
            # from another thread, even if a GPU driver is slow to return.
            worker.join()

    def _accept_generation(self, generation: int, now: float) -> None:
        if generation == self._decode_queue.generation:
            return
        self._direct = None
        self._direct_generation = None
        self._profile_gen = None
        if self._metadata_supported:
            # A new generation may first appear in the video packets. Its
            # one-shot S_VIDEO_CONFIG can be lost independently of the IDR.
            self._hot_bitrate = False
            self._metadata_due = (now + .30, now + 1.)
        with self._frame_lock:
            self._decode_queue.advance_locked(generation)
            self._latest_frame = None
            self._frame_dirty = False
        self._initial_key_deadline = now + 0.5
        self._reset_playback()

    def _poll_metadata(self, now: float) -> None:
        if not self._metadata_due or now < self._metadata_due[0]:
            return
        # An ACK only confirms receipt of the request, not delivery of its
        # response. Use at most two distinct requests, with no control retries.
        self._metadata_due = tuple(t for t in self._metadata_due if t > now)
        rid = self.send_ctrl_reliable({"type": "get_video_config"})
        with self._ctrl_lock:
            self._pending_ctrl.pop(rid, None)

    def _fresh_video_settings(self, message: dict) -> bool:
        # A hot edit can overtake both the first frame and its metadata.
        # Don't advance the decoder here, but reject a previous generation.
        generation = message.get("stream_gen")
        current = self._reassembler.stream_gen
        if generation is not None and (type(generation) is not int or not 0 <= generation <= 255
                                       or current is not None and ((generation - current) & 255) >= 128):
            return False
        revision = message.get("video_revision", -1)
        if (type(revision) is not int or revision < self._video_revision
                or not isinstance(message.get("video_config"), dict)):
            return False
        self._video_revision = revision
        return True

    def _poll_keyframe(self, now: float) -> None:
        wire = self._reassembler
        if self._decode_queue.needs_keyframe:
            wire.waiting_keyframe = True
        elif not wire.waiting_keyframe or now < self._initial_key_deadline:
            return
        # Do not interrupt chunk repair or restart an intact key in flight.
        if (not self.authenticated or wire.stream_gen is None or now < self._next_key_request
                or wire.get_keyframe_progress() is not None):
            return
        self._next_key_request = now + 0.5
        rid = self.send_ctrl_reliable({"type": "request_keyframe"})
        # Retry only here, while the reference is still missing. A delayed
        # ACK must never cause a burst of requests after recovery.
        with self._ctrl_lock:
            self._pending_ctrl.pop(rid, None)

    def _receive_packets(self) -> None:
        # Resolve once on the network thread and only accept packets from that endpoint.
        original_target = self.target
        try:
            self.target = (socket.gethostbyname(self.host), self.udp_port)
        except OSError:
            self.auth_error = "无法解析目标电脑地址。"
            return
        next_auth_send = time.monotonic()
        next_route_check = 0.0
        next_video_check = next_ctrl_check = 0.0
        auth_deadline = next_auth_send + 45.0
        approval_pending = False
        last_ping_send = 0.0
        auth = {"client_name": self.client_name, "audio": self.audio_enabled, "single_cursor": True}
        if self._relay_options and self._session_pipe is not None and self.host == "127.0.0.1":
            auth["path_v"] = 1
        if self._files_port:
            auth["files_v"] = 1
            auth["files_resume"] = True
        file_options = None
        requires_proof = self._password_mode or self._account_mode
        if self._account_mode:
            auth.update(proof_mode="account", public_key=access_keys.public_key_hex(self._account_key))
            if self._account_trust is not None:
                # The controller signs the new device key with its one-use
                # credential. Keep the same request fields on every retry.
                auth.update(self._account_trust)
        elif self._password_mode:
            auth["proof_mode"] = "password"
        else:
            auth["pin"] = self.pin
            if self._controller_key is not None:
                auth.update(proof_mode="device", public_key=access_keys.public_key_hex(self._controller_key))
        auth_pkt = _auth_packet(auth)
        signed_challenge = None

        while not self._stop_evt.is_set():
            now = time.monotonic()
            if self._read_route is not None and now >= next_route_check:
                self._poll_route(now)
                next_route_check = now + 0.25

            if not self.authenticated:
                if now >= auth_deadline:
                    self.auth_error = "等待远端确认超时，请重新连接。" if approval_pending else "连接超时，请检查网络和远端服务。"
                    return
                if now >= next_auth_send:
                    self._auth_sent = True
                    self._send(auth_pkt)
                    next_auth_send = now + (2.0 if approval_pending else 0.45)

            # A large keyframe can have hundreds of packets. Bound timer checks
            # and splash updates independently of the packet rate, without sleeping.
            if self.authenticated and now >= next_video_check:
                next_video_check = now + 0.010
                self._path_tick(now)
                if self._await_profile:
                    self._startup_profile(now)
                elif self._metadata_due:
                    self._poll_metadata(now)
                interval = self._direct.ping_interval(now, self._wheel_time) if self._direct else .35
                if (now - last_ping_send) >= interval:
                    ts_us = int(time.perf_counter() * 1_000_000) & 0xFFFFFFFFFFFFFFFF
                    self._send(MAGIC + bytes([C_PING]) + struct.pack(">Q", ts_us))
                    last_ping_send = now

                miss = self._reassembler.get_missing_chunks()
                if miss is not None:
                    self._record_repair(miss[0], now)
                    self._send(pack_chunk_nack(*miss))
                self._poll_keyframe(now)
                if not self._ever_decoded:
                    prog = self._reassembler.get_keyframe_progress()
                    if prog is not None:
                        _fid, got_c, tot_c = prog
                        prefix = "已自动降低码率 · " if self._startup_downshift_stage > 0 else ""
                        self.auth_status = f"{prefix}正在接收首帧关键帧 ({got_c}/{tot_c} 分片)..."

                self._report_playback(now)
                self._check_direct_quality(now)
                self._check_relay_quality(now)

            # Resend unacknowledged reliable control commands
            if self._pending_ctrl and now >= next_ctrl_check:
                next_ctrl_check = now + 0.010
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
            if data[2] in (session_path.CHALLENGE, session_path.ACK):
                self._path_reply(data, _addr, now)
                continue
            if _addr != self.target and (_addr != original_target or self.target[1] != self.udp_port):
                continue

            self._bytes_recv_win += len(data)
            ptype = data[2]

            if (requires_proof and not self.authenticated
                    and ptype not in (S_AUTH_PENDING, S_AUTH_OK, S_AUTH_FAIL)):
                continue
            if ptype in (S_VIDEO_CHUNK, S_VIDEO_FEC):
                self._path_last_live = now
                frame = self._reassembler.feed(data)
                generation = self._reassembler.stream_gen
                if generation is not None and generation != self._decode_queue.generation:
                    self._accept_generation(generation, now)
                while frame is not None:
                    if self._direct is not None and not frame.is_keyframe:
                        self._direct.picture(len(frame.data))
                    self._decode_queue.put(frame, time.perf_counter())
                    if frame.is_keyframe:
                        self._initial_key_deadline = 0.0
                    frame = self._reassembler.pop_ready()
                continue

            # The reassembler consumes whole datagrams. Slice only non-video payloads.
            body = data[3:]
            if ptype == S_AUDIO_PKT:
                self._handle_audio_packet(body)
            elif ptype == S_CURSOR_SHAPE and body:
                with self._cursor_lock:
                    self._pending_cursor_body = body
                self._push_wake_event()
            elif ptype == S_PONG and len(body) >= 12:
                self._path_last_live = now
                sent_us, fps_x10, _mbps = struct.unpack_from(">QHH", body, 0)
                received_at = time.perf_counter()
                cur_us = int(received_at * 1_000_000) & 0xFFFFFFFFFFFFFFFF
                rtt = max(0, int((cur_us - sent_us) / 1000))
                if rtt < 15000:
                    if (self._direct is not None and self._last_direct_ping < sent_us <= cur_us
                            and 2 <= _mbps <= 120):
                        self._last_direct_ping = sent_us
                        self._direct.pong(time.monotonic(), rtt, _mbps)
                    self.rtt_ms = rtt
                    if cur_us >= sent_us:
                        with self._frame_lock:
                            self._rtt_samples.append((received_at, (cur_us - sent_us) / 1000))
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
                    gen = int(meta.get("stream_gen", 0))
                    if not 0 <= gen <= 255 or not self._reassembler.accept_generation(gen):
                        continue
                    self._accept_generation(gen, now)
                    self._direct_generation = gen if meta.get("direct_quality") is True else None
                    self._profile_gen = gen if meta.get("quality_restore") is True else None
                    self._metadata_supported = self._profile_gen is not None
                    self._metadata_due = ()
                    # A later hot edit can arrive before this metadata. Keep
                    # its settings, but still learn this generation's runtime.
                    if meta.get("video_config") and self._fresh_video_settings(meta):
                        self.video_config.update(meta["video_config"])
                        self._hdr_pending_until = 0.0
                    runtime = meta.get("runtime") or {}
                    self._hot_bitrate = runtime.get("hot_bitrate") is True
                    self._hdr_restore_supported = meta.get("hdr_restore") is True
                    self._update_hdr_runtime(runtime)
                    if self._await_profile:
                        self._startup_profile(now)
                except Exception:
                    pass
            elif ptype == S_AUTH_OK:
                if requires_proof and signed_challenge is None:
                    self.auth_error = "对方未完成身份验证，请确认双方都已升级。"
                    return
                try:
                    st = json.loads(body.decode("utf-8"))
                except (ValueError, RecursionError):
                    continue
                if (not isinstance(st, dict) or not isinstance(st.get("monitors", []), list)
                        or not isinstance(st.get("video_config", {}), dict) or self._stop_evt.is_set()):
                    continue
                if self.authenticated:
                    continue
                self.monitors = st.get("monitors") or self.monitors
                if self._profile_gen is None and st.get("video_config"):
                    self.video_config.update(st["video_config"])
                if self._profile_gen is None:
                    self._hot_bitrate = st.get("hot_bitrate") is True
                self._authed_ts = now
                if type(st.get("files_v")) is int and st["files_v"] in (1, 2) and file_options is not None:
                    self._files_options = file_options
                    self._files_options["v"] = st["files_v"]
                    if signed_challenge:
                        self._files_options["device"] = signed_challenge[0]
                self.authenticated = True
                if signed_challenge and auth.get("path_v"):
                    self._enable_path(st.get("path_key"))
                if self._session_pipe is not None:
                    try:
                        # Only the first accepted AUTH_OK can authorize saving a login.
                        enrolled = self._account_trust is not None and st.get("account_trust") is True
                        self._session_pipe.send_bytes(b"T" if enrolled else b"A")
                    except OSError:
                        pass
                if self._await_profile:
                    self._startup_profile(now)
                else:
                    self._apply_startup_video()
                if not self._ever_decoded:
                    self.auth_status = "已授权，正在接收首帧..."
            elif ptype == S_AUTH_PENDING and not self.authenticated:
                try:
                    msg = json.loads(body)
                    if not isinstance(msg, dict):
                        continue
                except (ValueError, RecursionError):
                    continue
                mode = auth.get("proof_mode")
                if msg.get("type") == "auth_challenge":
                    device_id, nonce = msg.get("device_id"), msg.get("nonce")
                    if (not mode or msg.get("proof_mode") != mode
                            or not isinstance(device_id, str) or not re.fullmatch("[A-Z0-9]{4,32}", device_id)
                            or (self._expected_device_id and self._expected_device_id != device_id)
                            or not isinstance(nonce, str) or not re.fullmatch("[0-9a-f]{64}", nonce)
                            or (signed_challenge is not None and signed_challenge != (device_id, nonce))):
                        self.auth_error = "身份验证请求无效或目标设备码不匹配。"
                        return
                    if signed_challenge is None:
                        try:
                            if mode == "account":
                                key, self._account_key = self._account_key, None
                            elif mode == "password":
                                key = access_keys.password_key(self._password, device_id)
                            else:
                                key = self._controller_key
                            signature = access_keys.sign_challenge(key, mode, device_id, nonce)
                        except (ValueError, TypeError):
                            self.auth_error = "无法完成身份验证，请检查连接凭据。"
                            return
                        if self._files_port and msg.get("files_pin"):
                            from file_channel import proof_bytes
                            try:
                                pin = msg["files_pin"]
                                proof = key.sign(proof_bytes(nonce, pin)).hex()
                                file_options = dict(host=self.host, port=self._files_port, token=nonce,
                                                    proof=proof, pin=pin, lan=self._files_lan)
                            except ValueError:
                                pass  # File support is optional. Keep the video session independent.
                        self._password = None
                        del key
                        signed_challenge = (device_id, nonce)
                        auth_pkt = _auth_packet(dict(auth, nonce=nonce, signature=signature))
                    # Both UDP retries and duplicate challenges replay the same proof.
                    self._send(auth_pkt)
                    # A busy CPU can take longer than the retry interval to
                    # prepare the response. Start the timer at actual send.
                    next_auth_send = time.monotonic() + (2.0 if approval_pending else 0.45)
                    continue
                if requires_proof and signed_challenge is None:
                    self.auth_error = "对方未提供身份验证，请确认双方都已升级。"
                    return
                if not approval_pending:
                    # Allow the host's 35-second prompt once, even if UDP replies are duplicated.
                    approval_pending = True
                    auth_deadline = now + 40.0
                    next_auth_send = now + 2.0
                self.auth_status = msg.get("message") or "等待远端电脑弹窗点击允许..."
            elif ptype == S_AUTH_FAIL:
                try:
                    msg = json.loads(body.decode("utf-8"))
                    # Return a stale credential to the launcher without an SDL
                    # popup. Rate limits, overload and mid-session revocations
                    # must never be interpreted as a request to sign in again.
                    if (self._account_resume and not self.authenticated and self._session_pipe is not None
                            and msg.get("code") == "invalid_credentials"):
                        self._session_pipe.send_bytes(b"N")
                        self._resume_rejected = True
                        return
                    self.auth_error = msg.get("reason") or "授权验证失败"
                except Exception:
                    self.auth_error = "授权验证失败"
                return
            elif ptype == S_CTRL_JSON:
                try:
                    msg = json.loads(body.decode("utf-8"))
                    if msg.get("type") == "config_updated" and msg.get("video_config"):
                        if not self._fresh_video_settings(msg):
                            continue
                        # The transient restart notification can report False
                        # before NVENC is ready. The stream metadata supersedes
                        # it, including for v2.6.1 hosts without revisions.
                        if "hot_bitrate" in msg and self._profile_gen is None:
                            self._hot_bitrate = msg["hot_bitrate"] is True
                        if any(self.video_config.get(k) != value for k, value in msg["video_config"].items()):
                            self._reset_playback()
                        self.video_config.update(msg["video_config"])
                        self._hdr_pending_until = 0.0
                        self._settings_notice = ""
                    elif msg.get("type") == "notice" and msg.get("level") == "warn":
                        self._settings_notice = " [设置未保存，请检查参数和文件权限]"
                    elif msg.get("type") == "clipboard":
                        self._pending_clipboard_text = str(msg.get("text", ""))
                except Exception:
                    pass

    def _decode_loop(self) -> None:
        try:
            while not self._stop_evt.is_set():
                job = self._decode_queue.take(time.perf_counter)
                if job is None or self._stop_evt.is_set():
                    break
                try:
                    self._decode_assembled_frame(job.frame, job)
                except Exception as exc:
                    log.warning("Video decode or conversion failed (%s): %s", self.codec_label, exc)
                    self._waiting_key = True
                    self._decode_queue.failed(job)
                    self._vdec = self._bgra_converter = None
        finally:
            self._vdec = self._bgra_converter = None

    def _decode_assembled_frame(self, frame, job: DecodeJob | None = None) -> None:
        self._ensure_video_decoder(frame.codec_id, frame.stream_gen)
        if self._waiting_key and not frame.is_keyframe:
            raise ValueError("new decoder requires a keyframe")
        if frame.is_keyframe:
            self._waiting_key = False
        decode_start = time.perf_counter()
        decoded_list = self._vdec.decode(av.Packet(frame.data))

        if not decoded_list:
            return
        decoded_at = time.perf_counter()
        # Always render ONLY the newest decoded frame (zero queue buildup!)
        vf = decoded_list[-1]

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
            if self._bgra_converter is None:
                self._bgra_converter = av.video.reformatter.VideoReformatter()
            rgb = self._bgra_converter.reformat(vf, format="bgra")
            slot = DecodedFrameSlot(
                width=rgb.width,
                height=rgb.height,
                pix_kind="bgra",
                frame=rgb,
                codec_label=self.codec_label + " 4:4:4",
            )

        slot.received_at = job.received_at if job else decode_start
        slot.decoded_at = time.perf_counter() if job else decoded_at
        with self._frame_lock:
            if self._stop_evt.is_set() or (job and not self._decode_queue.current_locked(job)):
                return
            self._ever_decoded = True
            self._last_decoded_ts = time.monotonic()
            self.video_w, self.video_h = slot.width, slot.height
            self._decode_samples.append((decoded_at, (decoded_at - decode_start) * 1000))
            wake = not self._frame_dirty
            self._latest_frame = slot
            self._frame_dirty = True
        if wake and not self._stop_evt.is_set():
            self._push_wake_event()

    # ---------------- Seamless In-Session Settings Dialog (F8, ZERO Reconnect!) ----------------
    def _frame_gap_text(self, now: float) -> str:
        """Report local presentation gaps separately from network and input latency."""
        if not self.authenticated:
            return ""
        presented = self._last_video_present
        waiting = self._waiting_key or self._reassembler.waiting_keyframe
        if not presented:
            return "等待首个关键帧" if waiting else "等待首帧"
        if now <= presented + 0.4:
            return ""
        gap = f"画面已 {now - presented:.1f} 秒未更新"
        return gap + " · 等待关键帧" if waiting else gap

    def _latency_text(self, now: float) -> str:
        """Compute diagnostics outside the receive path."""
        with self._frame_lock:
            rtt_samples = list(self._rtt_samples)
            decode_samples = list(self._decode_samples)
        recent = [(ts, ms) for ts, ms in rtt_samples if ts >= now - 10]
        costs = [ms for ts, ms in decode_samples if ts >= now - 10]
        decode = f"{median(costs):.1f} ms" if costs else "—"
        fresh = bool(recent and now - recent[-1][0] <= 2)
        live = f"{recent[-1][1]:.1f} ms" if fresh else "等待回复"
        summary = f"近 10 秒 · 当前 RTT {live}"
        spread = "—"
        tip = "RTT 是往返耗时，完整的操作延迟还包括采集、编码和显示。"
        if len(recent) >= 5:
            values = [ms for _, ms in recent]
            deciles = quantiles(values, n=10, method="inclusive")
            low, jitter = deciles[0], deciles[-1] - deciles[0]
            summary += f" · 中位 {median(values):.1f} ms · 基础 P10 {low:.1f} ms"
            spread = f"{jitter:.1f} ms"
            if (self.is_relay and fresh and len(recent) >= 12 and recent[-1][0] - recent[0][0] >= 4
                    and low >= 60 and jitter <= 15):
                tip = "中继延迟稳定偏高。建议检查 P2P 直连或试用附近的可信中继节点。"
        gap = self._frame_gap_text(now)
        if gap:
            if self._last_video_present:
                gap += "（本机显示间隔）"
            tip = f"{gap}\n{tip}"
        return f"{summary}\n波动 P90−P10 {spread} · 本机解码中位 {decode}\n{tip}"

    def _update_hdr_runtime(self, runtime: dict) -> None:
        """Use actual capture metadata, never infer conversion from the requested mode."""
        monitor = (runtime.get("monitor") or {}).get("index", self.video_config.get("monitor_index", 0))
        self._hdr_display = quality.display_key(runtime.get("monitor"))
        self._hdr_eligible = (bool(self._hdr_display) and runtime.get("hdr_detected") is True
                              and not runtime.get("hdr_fallback") and self.video_config.get("hdr_mode") == "off")
        mode = self.video_config.get("hdr_mode")
        path = {"hdr_gpu": "GPU", "hdr_software": "CPU"}.get(runtime.get("backend"))
        detected = runtime.get("hdr_detected")
        white = runtime.get("hdr_white_nits")
        source = "未提供 HDR 检测结果" if detected is None else "未检测到 HDR"
        if detected is True:
            source = "检测到 HDR"
            if isinstance(white, (float, int)) and 0 < white < 10000:
                source += f" · SDR 参考白 {white:.0f} 尼特"
        if path:
            label = path
            actual = f"{path} 正在将 HDR 转为 SDR"
            # Both pipelines report hdr_gpu to legacy viewers. Only trust
            # capabilities confirmed together for this stream generation.
            if path == "GPU":
                if runtime.get("native_nvenc") is True and runtime.get("hot_bitrate") is True:
                    label += " · 原生 NVENC 动态调码率"
                    actual += "\n原生 NVENC 编码 · 支持动态调码率"
                elif runtime.get("native_nvenc") is False:
                    label += " · FFmpeg"
                    actual += "\nFFmpeg 编码 · 调整码率可能短暂停帧"
            self._hdr_status = f" [HDR→SDR {label}]"
        elif runtime.get("hdr_fallback"):
            self._hdr_status = " [HDR 转换失败，已回退]"
            actual = "转换失败，已恢复普通画面"
        else:
            self._hdr_status = " [检测到 HDR · 未转换]" if detected is True else ""
            actual = "未转换"
        self._hdr_detail = f"{source} · {actual}"
        if self._choice.local.get("hdr", {}).get(self._hdr_display) == "off":
            self._hdr_seen.add(monitor)
            self._hdr_prompt = None
        if self._hdr_restore_target == monitor and self._profile_gen is not None and self.authenticated:
            self._hdr_restore_target = None
            hdr = self._saved_hdr(monitor)
            if hdr in ("sdr", "software"):
                self.send_ctrl_reliable(dict(type="set_video", persist=False,
                                             restore_gen=self._profile_gen, hdr_mode=hdr))
                self._hdr_seen.add(monitor)
                self._hdr_prompt = None

        # A fresh init is sent on bitrate/resolution changes too. A prompt
        # already open stays open, while a dismissed prompt stays dismissed.
        if path or runtime.get("hdr_fallback") or mode in ("sdr", "software"):
            self._hdr_seen.add(monitor)
            self._hdr_prompt = None
        elif detected is not True or mode != "off":
            self._hdr_prompt = None
        elif self._hdr_prompt != monitor:
            self._hdr_prompt = None if monitor in self._hdr_seen else monitor
            self._hdr_seen.add(monitor)

    def _toggle_hdr(self, *, compatibility: bool = False) -> None:
        # Keep the host change temporary and remember only the explicit choice
        # for this device and display. Do not save unrelated live limits.
        mode = self.video_config.get("hdr_mode")
        if mode not in _HDR_MODES or time.monotonic() < self._hdr_pending_until:
            return
        self._hdr_seen.add(self.video_config.get("monitor_index", 0))
        self._hdr_prompt = None
        if compatibility:
            target = "sdr" if mode == "software" else "software"
        else:
            target = "sdr" if mode == "off" else "off"
        self._hdr_pending_until = time.monotonic() + 4.0
        self._hdr_restore_target = None
        index = self.video_config.get("monitor_index", 0)
        if (self._hdr_display and 0 <= index < len(self.monitors)
                and self._hdr_display == quality.display_key(self.monitors[index])):
            saved = dict(self._choice.local.get("hdr", {}))
            saved.pop(self._hdr_display, None)
            saved[self._hdr_display] = target
            if len(saved) > 8:
                saved.pop(next(iter(saved)))
            self._remember_local(hdr=saved)
        self.send_ctrl_reliable({"type": "set_video", "hdr_mode": target, "persist": False})

    def _apply_video_choice(self, payload: dict, original: dict, *, preset: bool = False) -> None:
        # Never turn an automatic relay cap into a saved default on an unrelated change.
        if not preset:
            payload = {k: v for k, v in payload.items() if k == "type" or original.get(k) != v}
            if len(payload) == 1:
                return
        if self._profile_path is not None:
            payload["persist"] = False
        if "width" in payload or "height" in payload or "monitor_index" in payload:
            # Keep display choices local to this session, even for quick presets.
            payload.setdefault("width", original.get("width", 0))
            payload.setdefault("height", original.get("height", 0))
            payload["persist"] = False
            if payload.keys() <= {"type", "width", "height", "monitor_index", "persist"}:
                # Display-only edits should not disable adaptive bandwidth.
                self.send_ctrl_reliable(payload)
                return
        with self._ctrl_lock:
            self._user_manual_config = True
            self._cancel_auto_video()
            self._relay_overrides.clear()
            self._high_rtt_streak = 0
            self._last_congestion_step_ts = time.monotonic()
            if "bitrate_mbps" in payload:
                # Supersede only a pure rate retry, never a preset, display
                # change, HDR request or another unrelated reliable control.
                self._pending_ctrl.pop(self._manual_rate_rid, None)
                self._manual_rate_rid = 0
                self._requested_rate = payload["bitrate_mbps"]
                self._requested_rate_until = self._last_congestion_step_ts + 3.5
            rid = self.send_ctrl_reliable(payload)
            if "bitrate_mbps" in payload and payload.keys() <= {"type", "bitrate_mbps", "persist"}:
                self._manual_rate_rid = rid

    def _save_edits(self, video: dict, original: dict, mode: str, preset: bool) -> None:
        edited = {k: v for k, v in video.items() if k in quality.FIELDS and (preset or original.get(k) != v)}
        if not edited and mode == self.resolution_mode:
            return  # Only audio changed, or the form was simply opened and closed.
        self._await_profile = self._office_pending = False
        self._cancel_auto_video()
        # F8 shows the session profile, including temporary relay limits.
        # Only replace fields which were actually edited by this person.
        values = {k: original.get(k, self.video_config[k]) for k in quality.FIELDS}
        for key, history in self._relay_overrides.items():
            if key in values:
                values[key] = history[0]
        values.update(edited)
        if values["codec"] == "av1":
            values["chroma"] = "420"
        if mode == "controller":
            values["width"] = values["height"] = 0
        self._remember(quality.Choice(mode, values, self._choice.local))

    def _settings_initial(self):
        # Explicit allowlist. Never pass a login, connection handle or the
        # remote host's full configuration to the settings child.
        keys = ("codec", "width", "height", "fps", "bitrate_mbps", "chroma", "monitor_index", "draw_mouse")
        vc = {key: self.video_config[key] for key in keys}
        if time.monotonic() < self._requested_rate_until:
            vc["bitrate_mbps"] = self._requested_rate
        monitors = [{k: m[k] for k in ("name", "width", "height") if k in m}
                    if isinstance(m, dict) else {} for m in self.monitors[:64]]
        return dict(video=vc, monitors=monitors, controller_size=self._controller_size,
                    mode=self.resolution_mode, audio=self.audio_enabled)

    def _settings_status(self):
        # Read only published counters and text. No SDL, Tk or network calls.
        direct = self._direct
        saved = self._profile_write
        hint = ""
        if self._profile_path and self._profile_gen is not None:
            hint = "画质按设备记忆"
            if saved is not None and saved.done() and not saved.result():
                hint = "本机未能保存画质偏好"
        return dict(summary=asdict(self._viewer_stats.summary), hot_bitrate=self._hot_bitrate,
                    quality_hint=hint,
                    office_available=self._office_available(),
                    office_active=bool(direct and direct.office and not self._user_manual_config
                                       and not self._fixed_quality),
                    office_rate=direct.confirmed if direct is not None and not self._user_manual_config else 0,
                    latency=self._latency_text(time.perf_counter()),
                    hdr_mode=self.video_config.get("hdr_mode"), hdr_detail=self._hdr_detail,
                    hdr_pending=time.monotonic() < self._hdr_pending_until,
                    relay_available=self._relay_available, relay_pending=self._relay_pending,
                    relay_options=self._relay_options, relay_selected=self._relay_selected,
                    relay_status=self._relay_status, no_alternate=self._no_alternate)

    def _settings_command(self, message, original):
        """Translate only recognized local controls, on the SDL thread."""
        op = message.get("op")
        if op == "files":
            self._open_files()
        elif op == "relay":
            if tuple(message["options"]) == self._relay_options:
                self._choose_relay(message["index"])
        elif op == "hdr":
            self._toggle_hdr(compatibility=message["cpu"] is True)
        elif op == "office":
            # The preference stays on this controller. The host only changes
            # the current stream. Keep HDR and relay safety independent.
            with self._ctrl_lock:
                if not self._office_available():
                    return
                self._await_profile = self._office_pending = self._fixed_quality = False
                self._remember(quality.Choice(values={"monitor_index": self.video_config["monitor_index"]},
                                              local=self._choice.local))
                self._cancel_auto_video()
                self._pending_ctrl.pop(self._manual_rate_rid, None)
                self._requested_rate_until = 0
                self._user_manual_config = False
                self._relay_overrides.clear()
                self.resolution_mode = "remote"
                self.send_ctrl_reliable(dict(type="set_video", persist=False, width=0, height=0, **quality.OFFICE))
        elif op == "apply":
            video = message["video"]
            mode = message["mode"]
            if (mode not in RESOLUTION_MODES or type(message["audio"]) is not bool
                    or type(message["preset"]) is not bool or not isinstance(video, dict)
                    or video.get("type") != "set_video" or not video.keys() <= {"type", *original}
                    or any(type(v) is not type(original[k]) for k, v in video.items() if k != "type")):
                raise ValueError("Invalid video choice")
            with self._ctrl_lock:
                if self._profile_path and self.authenticated:
                    self._save_edits(video, original, mode, message["preset"])
                self.resolution_mode = mode
                self._apply_video_choice(video, original, preset=message["preset"])
            self._set_audio(message["audio"])
        elif op == "desktop":
            self.send_ctrl_reliable({"type": "combo", "codes": ["MetaLeft", "KeyD"]})
        elif op == "tasks":
            self.send_ctrl_reliable({"type": "combo", "codes": ["ControlLeft", "ShiftLeft", "Escape"]})
        elif op == "lock":
            self.send_ctrl_reliable({"type": "action", "action": "lock"})
        elif op == "copy" and isinstance(message.get("text"), str):
            self.send_ctrl_reliable({"type": "clipboard_set", "text": message["text"]})
        elif op == "paste":
            self.send_ctrl_reliable({"type": "clipboard_get"})

    def _files_status(self):
        """Private pacing telemetry. Never count a redraw as a video frame."""
        with self._frame_lock:
            sample = self._rtt_samples[-1] if self._rtt_samples else None
            drops = self._reassembler.incomplete_drops + self._decode_queue.dropped
        last = self._last_video_present
        visible = self._playback_visible
        now = time.perf_counter()
        age = max(0, round((now - sample[0]) * 1000)) if sample else -1
        fresh = 0 <= age <= 2000
        return dict(op="status", sampled_at=now, rtt_ms=max(1, round(sample[1])) if fresh else 0,
                    rtt_age_ms=age, base_rtt_ms=self._rtt_baseline_ms,
                    fps=round(self.render_fps), frames=self._presented_frames,
                    stall_ms=max(0, round((now - last) * 1000)) if visible and last else 0,
                    server_fps=round(self.server_fps) if fresh else 0,
                    video_mbps=self.cur_mbps, drops=drops, relay=self.is_relay, visible=visible)

    def _open_files(self, paths=()):
        if not self.authenticated:
            return
        try:
            panel = self._files_panel
            if panel is None or not panel.worker.is_alive():
                panel = SettingsSession(self._files_options or {}, self._files_status, files=True)
                panel.start()
                self._files_panel = panel
                if not paths:
                    return
            if not panel.notify_files(paths if self._files_options else ()):
                self._settings_notice = " [文件列表过长或窗口忙，请分批重试]"
        except (OSError, RuntimeError):
            self._settings_notice = " [文件收发窗口未能打开]"

    def _open_settings_popup(self) -> None:
        if self._settings_open:
            return
        # Win32's SDL event pump can dispatch messages to *any* window on
        # this thread, including Tk timers outside the Python Tcl entrypoint.
        # Keep all Tk windows and callbacks out of the live renderer.
        try:
            session = SettingsSession(self._settings_initial(), self._settings_status)
            session.start()
            self._settings = session
            self._settings_open = True
            self._settings_notice = ""
        except Exception as exc:
            log.warning("Could not open F8 (%s)", type(exc).__name__)
            self._settings_notice = " [设置未打开，请按 F8 重试]"

    def _pump_settings(self) -> None:
        session = self._settings
        if session is None:
            return
        try:
            if session.pump(self._settings_command):
                return
            if session.failed:
                self._settings_notice = " [设置窗口异常关闭，按 F8 重试]"
        except Exception as exc:
            log.warning("Invalid F8 command (%s)", type(exc).__name__)
            self._settings_notice = " [设置未应用，请按 F8 重试]"
            session.cancel()
        self._settings = None
        self._settings_open = False

    def _close_settings(self) -> None:
        session, self._settings = self._settings, None
        self._settings_open = False
        if session is not None:
            session.close()

    def _run_settings_tk(self) -> None:
        """Standalone form diagnostics only, without a running SDL loop."""
        from viewer_settings import build_settings
        initial = self._settings_initial()

        def submit(message):
            self._settings_command(message, initial["video"])
            return self._settings_status()

        win = tk.Tk()
        try:
            build_settings(win, initial, self._settings_status, submit)
            win.mainloop()
        finally:
            if win.tk.call("info", "commands", "."):
                win.destroy()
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
        remote_cursor = sys_cursors[0]
        hand_cursor = False
        remote_cursor_hidden = False
        mouse_inside = True
        cursor_shown_state = True

        window = None
        renderer = None
        rx_thread = None
        texture = None
        hdr_texture = None
        hdr_rect = hdr_shown = hdr_press = None
        over_hdr = False
        files_button = FilesButton()
        drops = FileDrops()
        hwnd = None
        tex_w, tex_h, tex_kind = 0, 0, ""
        default_yuv = current_yuv = sdl2.SDL_GetYUVConversionMode()

        try:
            if isinstance(self._read_route, RouteReader):
                self._poll_route(time.monotonic())
            init_title = f"PureView Remote | 正在连接 {self.link_label or self.host} ...  [F8设置] [F11全屏] [Ctrl+Shift+L锁鼠标]"
            flags = sdl2.SDL_WINDOW_SHOWN | sdl2.SDL_WINDOW_RESIZABLE | sdl2.SDL_WINDOW_ALLOW_HIGHDPI
            maximized = self._choice.local.get("maximized", False)
            if maximized:
                flags |= sdl2.SDL_WINDOW_MAXIMIZED
            initial_size = self._window_size()
            window_size = None
            window = sdl2.SDL_CreateWindow(
                init_title.encode("utf-8"),
                sdl2.SDL_WINDOWPOS_CENTERED,
                sdl2.SDL_WINDOWPOS_CENTERED,
                *initial_size,
                flags,
            )
            if not window:
                raise RuntimeError("SDL_CreateWindow failed")
            if self.fullscreen and sdl2.SDL_SetWindowFullscreen(window, sdl2.SDL_WINDOW_FULLSCREEN_DESKTOP):
                self.fullscreen = False

            # Apply Windows 11 dark titlebar to native SDL2 window
            wm_info = sdl2.SDL_SysWMinfo()
            sdl2.SDL_VERSION(wm_info.version)
            if sdl2.SDL_GetWindowWMInfo(window, ctypes.byref(wm_info)):
                hwnd = int(wm_info.info.win.window)
                _apply_dark_titlebar_hwnd(hwnd)
                files_button.update_dpi(hwnd)

            for kind in (sdl2.SDL_DROPBEGIN, sdl2.SDL_DROPFILE, sdl2.SDL_DROPCOMPLETE):
                sdl2.SDL_EventState(kind, sdl2.SDL_ENABLE)

            renderer = sdl2.SDL_CreateRenderer(window, -1, sdl2.SDL_RENDERER_ACCELERATED)
            if not renderer:
                renderer = sdl2.SDL_CreateRenderer(window, -1, sdl2.SDL_RENDERER_SOFTWARE)

            self._init_audio()

            if self._launcher_requested_stop():
                return 0
            self._controller_size = _display_size(window)
            rx_thread = threading.Thread(target=self._rx_loop, name="udp-rx", daemon=True)
            rx_thread.start()

            ev = sdl2.SDL_Event()
            local_keys: set[int] = set()
            dst_rect = sdl2.SDL_Rect(0, 0, *initial_size)
            last_title_ts = 0.0
            last_title_state = None
            next_launcher_check = 0.0
            last_present_ts = 0.0
            has_video = False
            report_first_frame = self._account_mode and self._session_pipe is not None
            last_splash_status = None
            needs_redraw = True
            running = True

            while running and not self._resume_rejected:
                if self._settings_open:
                    self._pump_settings()
                # Never take the mouse on a login screen or while F8 owns focus.
                if (self._restore_lock and self.authenticated and has_video and not self._settings_open
                        and sdl2.SDL_GetWindowFlags(window) & sdl2.SDL_WINDOW_INPUT_FOCUS):
                    self._restore_lock = False
                    self._set_locked(True)
                    cursor_shown_state = None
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
                            remote_cursor = sys_cursors[sid]
                            if not hand_cursor:
                                sdl2.SDL_SetCursor(remote_cursor)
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
                                        remote_cursor = new_cur
                                        if not hand_cursor:
                                            sdl2.SDL_SetCursor(remote_cursor)
                                        if custom_cursor is not None:
                                            sdl2.SDL_FreeCursor(custom_cursor)
                                        custom_cursor = new_cur
                        except Exception:
                            pass

                # Enforce single cursor: hide local OS cursor automatically if host bakes cursor into video (draw_mouse=True)
                if not self.pointer_locked:
                    remote_draws_mouse = bool(self.video_config.get("draw_mouse", False))
                    over_control = over_hdr or files_button.hover or files_button.press is not None
                    if over_control != hand_cursor:
                        hand_cursor = over_control
                        cursor = sys_cursors[sdl2.SDL_SYSTEM_CURSOR_HAND] if over_control else remote_cursor
                        if cursor:
                            sdl2.SDL_SetCursor(cursor)
                    if self._settings_open or over_control or not mouse_inside or not has_video:
                        want_show = True
                    elif remote_draws_mouse:
                        want_show = False
                    else:
                        want_show = not remote_cursor_hidden
                    if want_show != cursor_shown_state:
                        sdl2.SDL_ShowCursor(sdl2.SDL_ENABLE if want_show else sdl2.SDL_DISABLE)
                        cursor_shown_state = want_show

                if self.auth_error:
                    sdl2.SDL_ShowSimpleMessageBox(sdl2.SDL_MESSAGEBOX_ERROR, "PureView 远控连接失败".encode(),
                                                  self.auth_error.encode("utf-8", "replace"), window)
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

                # Fetch at the top so every continue consumes an event. Bound a burst
                # of mouse/keyboard input so the latest frame still gets presented.
                for index in range(128):
                    if index == 0:
                        wait_ms = 1 if self._pending_move is not None else 4
                        if not sdl2.SDL_WaitEventTimeout(ctypes.byref(ev), wait_ms):
                            break
                    elif not sdl2.SDL_PollEvent(ctypes.byref(ev)):
                        break
                    etype = ev.type
                    if etype == sdl2.SDL_QUIT:
                        self._pending_move = None
                        running = False
                        break
                    elif etype in (sdl2.SDL_DROPBEGIN, sdl2.SDL_DROPFILE,
                                   sdl2.SDL_DROPTEXT, sdl2.SDL_DROPCOMPLETE):
                        try:
                            paths = drops.receive(ev, self.authenticated)
                            if paths:
                                self._open_files(paths)
                        except ValueError:
                            self._settings_notice = f" [请拖入本机文件，每次最多 {MAX_DROP_FILES} 个]"
                    elif etype == sdl2.SDL_WINDOWEVENT:
                        needs_redraw = True
                        if not self.fullscreen and self.authenticated:
                            if ev.window.event == sdl2.SDL_WINDOWEVENT_MAXIMIZED:
                                maximized = True
                            elif ev.window.event == sdl2.SDL_WINDOWEVENT_RESTORED:
                                maximized = bool(sdl2.SDL_GetWindowFlags(window) & sdl2.SDL_WINDOW_MAXIMIZED)
                            elif (ev.window.event == sdl2.SDL_WINDOWEVENT_RESIZED
                                  and not sdl2.SDL_GetWindowFlags(window) & sdl2.SDL_WINDOW_MAXIMIZED
                                  and min(ev.window.data1, ev.window.data2) >= 120):
                                window_size = [ev.window.data1, ev.window.data2]
                        if ev.window.event in (sdl2.SDL_WINDOWEVENT_SIZE_CHANGED, sdl2.SDL_WINDOWEVENT_MOVED):
                            files_button.update_dpi(hwnd)
                        if ev.window.event in (sdl2.SDL_WINDOWEVENT_MINIMIZED, sdl2.SDL_WINDOWEVENT_HIDDEN,
                                               sdl2.SDL_WINDOWEVENT_RESTORED, sdl2.SDL_WINDOWEVENT_SHOWN):
                            self._playback_visible = ev.window.event in (
                                sdl2.SDL_WINDOWEVENT_RESTORED, sdl2.SDL_WINDOWEVENT_SHOWN)
                            self._viewer_stats.reset()
                            self.render_fps = 0
                            self._last_video_present = 0.0
                            self._reset_playback()
                        elif ev.window.event == sdl2.SDL_WINDOWEVENT_ENTER:
                            mouse_inside = True
                        elif ev.window.event == sdl2.SDL_WINDOWEVENT_LEAVE:
                            mouse_inside = False
                            files_button.hover = over_hdr = False
                            self._pending_move = None
                        elif ev.window.event == sdl2.SDL_WINDOWEVENT_FOCUS_LOST:
                            self._pending_move = None
                            hdr_press = None
                            files_button.reset()
                            over_hdr = False
                            local_keys.clear()  # key-up may go to the settings dialog
                            if self.authenticated:
                                self.send_ctrl_reliable({"type": "release_all"})
                    elif etype == sdl2.SDL_KEYDOWN:
                        sc = int(ev.key.keysym.scancode)
                        mod = int(ev.key.keysym.mod)
                        ctrl_shift = bool(mod & sdl2.KMOD_CTRL) and bool(mod & sdl2.KMOD_SHIFT)
                        if sc in local_keys:
                            continue
                        if ctrl_shift and sc == sdl2.SDL_SCANCODE_F:
                            local_keys.add(sc)
                            self._pending_move = None
                            self._open_files()
                            continue
                        if sc == sdl2.SDL_SCANCODE_F8 or (ctrl_shift and sc == sdl2.SDL_SCANCODE_S):
                            local_keys.add(sc)
                            self._pending_move = None
                            self._controller_size = _display_size(window)
                            if self.pointer_locked:
                                self._set_locked(False)
                                self._restore_lock = True
                                cursor_shown_state = None
                            self._open_settings_popup()
                            continue
                        if sc == sdl2.SDL_SCANCODE_F11 or (bool(mod & sdl2.KMOD_ALT) and sc == sdl2.SDL_SCANCODE_RETURN):
                            local_keys.add(sc)
                            target = 0 if self.fullscreen else sdl2.SDL_WINDOW_FULLSCREEN_DESKTOP
                            if sdl2.SDL_SetWindowFullscreen(window, target) == 0:
                                self.fullscreen = not self.fullscreen
                                self._remember_local(fullscreen=self.fullscreen)
                            continue
                        if ctrl_shift and sc == sdl2.SDL_SCANCODE_L:
                            local_keys.add(sc)
                            self._pending_move = None
                            self._restore_lock = False
                            self._set_locked(not self.pointer_locked, remember=True)
                            files_button.hover = over_hdr = False
                            needs_redraw = True
                            cursor_shown_state = None
                            continue
                        if ctrl_shift and sc == sdl2.SDL_SCANCODE_M:
                            local_keys.add(sc)
                            self._set_audio(not self.audio_enabled)
                            continue
                        if self.authenticated and (ev.key.repeat == 0 or sc not in (224, 225, 226, 227, 228, 229, 230, 231)):
                            self._flush_mouse_move(force=True)
                            self._send_key_sdl(sc, True)
                    elif etype == sdl2.SDL_KEYUP:
                        sc_up = int(ev.key.keysym.scancode)
                        if sc_up in local_keys:
                            local_keys.discard(sc_up)
                            continue
                        if self.authenticated:
                            self._flush_mouse_move(force=True)
                            self._send_key_sdl(sc_up, False)
                    elif etype == sdl2.SDL_MOUSEMOTION:
                        if not self.authenticated:
                            continue
                        was_hover = files_button.hover
                        local = not self.pointer_locked and files_button.motion(ev.motion.x, ev.motion.y, ev.motion.state)
                        if was_hover != files_button.hover or files_button.press is not None:
                            needs_redraw = True
                        over_hdr = bool(not self.pointer_locked and _hdr_hit(hdr_rect, ev.motion.x, ev.motion.y))
                        if local or hdr_press or (over_hdr and not ev.motion.state):
                            self._pending_move = None
                            continue
                        if self.pointer_locked:
                            self._send_mouse_rel(int(ev.motion.xrel), int(ev.motion.yrel))
                        else:
                            self._pending_move = ((ev.motion.x - wrx) / wrw, (ev.motion.y - wry) / wrh)
                    elif etype in (sdl2.SDL_MOUSEBUTTONDOWN, sdl2.SDL_MOUSEBUTTONUP):
                        # A button event already carries the more recent position.
                        self._pending_move = None
                        if not self.authenticated:
                            continue
                        down = etype == sdl2.SDL_MOUSEBUTTONDOWN
                        if ev.button.button == sdl2.SDL_BUTTON_LEFT:
                            if (not self.pointer_locked or files_button.press is not None) and files_button.left(
                                    ev.button.x, ev.button.y, down, self._open_files):
                                needs_redraw = True
                                continue
                            hit = None if self.pointer_locked else _hdr_hit(hdr_rect, ev.button.x, ev.button.y)
                            if down and hit:
                                hdr_press = (hdr_shown, hit)
                                continue
                            if not down and hdr_press:
                                # Consume only the matching local release. A remote
                                # drag ending over a button must still reach the host.
                                if (hit and hdr_press == (self._hdr_prompt, hit)
                                        and self.video_config.get("hdr_mode") == "off"):
                                    self._hdr_prompt = None
                                    if hit == "enable":
                                        self._toggle_hdr()
                                    needs_redraw = True
                                hdr_press = None
                                continue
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
                        if not self.pointer_locked and (files_button.hover or files_button.press is not None):
                            continue
                        if self.authenticated:
                            self._flush_mouse_move(force=True)
                            # SDL wheel y > 0 is scroll up; our server expects positive dy = scroll down
                            self._send_mouse_wheel(int(ev.wheel.x) * 120, -int(ev.wheel.y) * 120)

                self._flush_mouse_move()

                # Upload latest decoded frame directly to GPU Direct3D11 texture (ZERO CPU plane copy!)
                slot = None
                uploaded = False
                with self._frame_lock:
                    last_pong = self._rtt_samples[-1] if self._rtt_samples else None
                    if self._frame_dirty and self._latest_frame is not None:
                        slot = self._latest_frame
                        self._frame_dirty = False

                if slot is not None:
                    has_video = True
                    mode = slot.yuv_mode(default_yuv)
                    if (texture is None or slot.width != tex_w or slot.height != tex_h
                            or slot.pix_kind != tex_kind or mode != current_yuv):
                        if texture is not None:
                            sdl2.SDL_DestroyTexture(texture)
                        if mode != current_yuv:
                            # SDL's setting is global. Keep it active through
                            # texture upload, RenderCopy and all subsequent redraws.
                            sdl2.SDL_SetYUVConversionMode(mode)
                            current_yuv = mode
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
                            uploaded = sdl2.SDL_UpdateNVTexture(
                                texture, None,
                                ctypes.cast(vf.planes[0].buffer_ptr, ctypes.POINTER(ctypes.c_ubyte)), vf.planes[0].line_size,
                                ctypes.cast(vf.planes[1].buffer_ptr, ctypes.POINTER(ctypes.c_ubyte)), vf.planes[1].line_size,
                            ) == 0
                        elif slot.pix_kind == "iyuv":
                            uploaded = sdl2.SDL_UpdateYUVTexture(
                                texture, None,
                                ctypes.cast(vf.planes[0].buffer_ptr, ctypes.POINTER(ctypes.c_ubyte)), vf.planes[0].line_size,
                                ctypes.cast(vf.planes[1].buffer_ptr, ctypes.POINTER(ctypes.c_ubyte)), vf.planes[1].line_size,
                                ctypes.cast(vf.planes[2].buffer_ptr, ctypes.POINTER(ctypes.c_ubyte)), vf.planes[2].line_size,
                            ) == 0
                        else:
                            uploaded = sdl2.SDL_UpdateTexture(
                                texture, None,
                                ctypes.c_void_p(vf.planes[0].buffer_ptr), vf.planes[0].line_size,
                            ) == 0
                    needs_redraw = True
                elif not has_video and (self.auth_status, self.link_label) != last_splash_status:
                    # Render clean waiting/authorizing status splash before first video frame arrives
                    last_splash_status = (self.auth_status, self.link_label)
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
                    copied = (texture is not None
                              and sdl2.SDL_RenderCopy(renderer, texture, None, ctypes.byref(dst_rect)) == 0)
                    # The small prompt is local to this viewer. It never takes
                    # keyboard focus or unlocks a game mouse to ask for consent.
                    hdr_shown = self._hdr_prompt
                    hdr_rect = None
                    if (hdr_shown is not None and has_video and self.authenticated
                            and not self.pointer_locked and self.video_config.get("hdr_mode") == "off"):
                        if hdr_texture is None:
                            hdr_texture = _hdr_banner_texture(renderer)
                        if hdr_texture:
                            box = _hdr_rect(out_w.value, out_h.value)
                            if sdl2.SDL_RenderCopy(renderer, hdr_texture, None, ctypes.byref(box)) == 0:
                                # SDL input uses logical window coordinates on HiDPI displays.
                                sx = win_w.value / max(1, out_w.value)
                                sy = win_h.value / max(1, out_h.value)
                                hdr_rect = sdl2.SDL_Rect(round(box.x * sx), round(box.y * sy),
                                                         round(box.w * sx), round(box.h * sy))
                    if hdr_rect is None:
                        over_hdr = False
                    if self.authenticated and has_video and not self.pointer_locked:
                        files_button.render(renderer, win_w.value, win_h.value,
                                            out_w.value, out_h.value, hdr_rect)
                    sdl2.SDL_RenderPresent(renderer)
                    # The splash and periodic redraws of the same texture do not
                    # indicate progress, even when the decoder keeps receiving data.
                    if uploaded and copied and self._playback_visible:
                        self._last_video_present = time.perf_counter()
                        self._presented_frames += 1
                        if report_first_frame and self.authenticated:
                            report_first_frame = False
                            try:
                                # Windows QPC is shared across processes. Include
                                # presentation time, not the launcher's next poll.
                                stamp = round(self._last_video_present * 1000)
                                self._session_pipe.send_bytes(b"F" + stamp.to_bytes(6, "big"))
                            except (OSError, OverflowError):
                                pass
                        self._viewer_stats.presented(self._last_video_present, slot.received_at, slot.decoded_at)
                        if self._measuring_playback():
                            self._playback.presented(self._last_video_present)
                    needs_redraw = False
                    last_present_ts = now_p

                # Refresh live title bar telemetry every 0.8s
                now_t = time.perf_counter()
                if self._session_pipe is not None and now_t >= next_launcher_check:
                    next_launcher_check = now_t + 0.1
                    if self._launcher_requested_stop():
                        break
                refresh_stats = now_t - last_title_ts >= 0.8
                if refresh_stats:
                    dt = now_t - self._last_stat_ts
                    if dt >= 0.8:
                        self.render_fps = self._viewer_stats.sample(now_t, dt).fps
                        self.cur_mbps = round((self._bytes_recv_win * 8) / (dt * 1_000_000), 1)
                        self._bytes_recv_win = 0
                        self._last_stat_ts = now_t
                    last_title_ts = now_t
                # Show the onset and end of a stall without waiting for the next FPS sample.
                gap = self._frame_gap_text(now_t)
                stale = last_pong is None or now_t - last_pong[0] > 2
                title_state = (self.link_label, self.authenticated, stale, bool(gap), self._hdr_status)
                if refresh_stats or title_state != last_title_state:
                    last_title_state = title_state
                    mode_tag = f" · {self.link_label}" if self.link_label else ""
                    if self.authenticated:
                        lock_tag = " [🎮鼠标已锁定] [Ctrl+Shift+F 文件传输]" if self.pointer_locked else ""
                        mute_tag = "" if self.audio_enabled else " [🔇静音]"
                        live = "等待回复" if stale else f"{int(last_pong[1])}ms"
                        gap_tag = f" · {gap}" if gap else ""
                        size_label = ("适配控制端" if self.resolution_mode == "controller" else
                                      "自定义" if self.video_config.get("width") else "被控端原画")
                        title = (
                            f"PureView {size_label}{mode_tag} | {self.video_w}×{self.video_h} · {self.render_fps} FPS · "
                            f"网络 RTT {live}{gap_tag}{self._hdr_status}{self._viewer_stats.summary.title_suffix()} · "
                            f"{self.cur_mbps} Mbps · {self.codec_label}{self._settings_notice}{self._congestion_notice}"
                            f"{lock_tag}{mute_tag} | [F8设置] [F11全屏] [Ctrl+Shift+L锁鼠标]"
                        )
                    else:
                        title = f"PureView{mode_tag} | {self.auth_status}"
                    sdl2.SDL_SetWindowTitle(window, title.encode("utf-8"))

            return 0
        finally:
            self._stop_evt.set()
            if window and self.authenticated:
                # Save at close, not hundreds of writes while dragging a border.
                changes = {"window": window_size} if window_size else {}
                if maximized != self._choice.local.get("maximized", False):
                    changes["maximized"] = maximized
                if changes:
                    self._remember_local(**changes)
            if self._files_panel:
                self._files_panel.cancel()
            self._files_options = None
            self._close_settings()
            if self.authenticated or self._auth_sent:
                # Also cancel a pending host-side approval when the viewer closes.
                self._send(MAGIC + bytes([C_DISCONNECT]))
            try:
                self.sock.close()
            except Exception:
                pass
            if rx_thread is not None and rx_thread.is_alive():
                rx_thread.join(timeout=0.15)
            if self._audio_dev:
                sdl2.SDL_CloseAudioDevice(self._audio_dev)
            if custom_cursor is not None:
                sdl2.SDL_FreeCursor(custom_cursor)
            for sc_cur in sys_cursors:
                if sc_cur:
                    sdl2.SDL_FreeCursor(sc_cur)
            if hdr_texture:
                sdl2.SDL_DestroyTexture(hdr_texture)
            files_button.close()
            if texture is not None:
                sdl2.SDL_DestroyTexture(texture)
            if renderer is not None:
                sdl2.SDL_DestroyRenderer(renderer)
            if window is not None:
                sdl2.SDL_DestroyWindow(window)
            if current_yuv != default_yuv:
                sdl2.SDL_SetYUVConversionMode(default_yuv)
            sdl2.SDL_Quit()
            if timer_raised:
                try:
                    ctypes.windll.winmm.timeEndPeriod(1)
                except Exception:
                    pass


def _read_viewer_auth(handle: int, *, account_options: dict | None = None
                      ) -> tuple[str | access_keys.Ed25519PrivateKey, bool, str]:
    """Read one bounded message from the launcher's anonymous pipe, including in --windowed."""
    if os.name == "nt":
        import msvcrt
        handle = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    with os.fdopen(handle, "rb") as reader:
        data = reader.read(2049)
    if len(data) > 2048:
        raise ValueError("连接凭据过长")
    return _decode_auth(json.loads(data), account_options)


def _decode_auth(auth, account_options):
    if isinstance(auth, dict) and "account_seed" in auth:
        options = {k: auth[k] for k in ("account_trust", "account_resume") if k in auth}
        if (set(auth) - options.keys() != {"account_seed", "device_id"}
                or not isinstance(auth["device_id"], str) or not re.fullmatch("[A-Z0-9]{4,32}", auth["device_id"])
                or not isinstance(auth["account_seed"], str) or not re.fullmatch("[0-9a-f]{64}", auth["account_seed"])
                or "account_trust" in options and options["account_trust"] is None
                or "account_resume" in options and options["account_resume"] is not True
                or options and account_options is None):
            raise ValueError("无效的同账号连接凭据")
        if options:
            access_keys.validate_account_options(True, **options)
            account_options.update(options)
        # Keep the seed out of all PIN/password handling, including DPAPI.
        key = access_keys.Ed25519PrivateKey.from_private_bytes(bytes.fromhex(auth["account_seed"]))
        return key, False, auth["device_id"]
    if (not isinstance(auth, dict) or set(auth) != {"auth_code", "password_mode", "device_id"}
            or not isinstance(auth.get("auth_code"), str)
            or not isinstance(auth.get("password_mode"), bool)
            or not isinstance(auth.get("device_id"), str)
            or (auth["password_mode"] and not auth["auth_code"])):
        raise ValueError("无效的连接凭据")
    return auth["auth_code"], auth["password_mode"], auth["device_id"]


def _open_session_pipe(handle: int):
    # Only bounded byte messages. Never use Connection.recv() / pickle.
    if os.name == "nt":
        from multiprocessing.connection import PipeConnection
        os.set_handle_inheritable(handle, False)
        return PipeConnection(handle)
    from multiprocessing.connection import Connection
    os.set_inheritable(handle, False)
    return Connection(handle)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.FileHandler(DATA_DIR / "viewer.log", encoding="utf-8")],
    )
    if argv is None:
        import sys
        argv = sys.argv[1:]
    if len(argv) == 2 and argv[0] == "--standby":
        try:
            with _open_session_pipe(int(argv[1])) as pipe:
                # Imports are complete. No SDL window, decoder, UDP socket or
                # account key exists until the launcher has a live route.
                pipe.send_bytes(b"R")
                if not pipe.poll(24):
                    return 0
                data = pipe.recv_bytes(4096)
                if data == b"X":
                    return 0
                message = json.loads(data)
                del data
                if (not isinstance(message, dict)
                        or set(message) != {"args", "device_id", "account_seed", "account_resume"}
                        or message["account_resume"] is not True):
                    return 2
                args = message.pop("args")
                if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                    return 2
                return _run_viewer(args, pipe, message)
        except (OSError, EOFError, ValueError, OverflowError, RecursionError):
            return 2
    return _run_viewer(argv)


def _run_viewer(argv, prepared=None, resume=None):
    parser = argparse.ArgumentParser(description="PureView Native Direct3D11 Remote Viewer", allow_abbrev=False)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--files-port", type=int, default=0)
    parser.add_argument("--files-lan", action="store_true")
    credentials = parser.add_mutually_exclusive_group(required=prepared is None)
    credentials.add_argument("--pin")
    credentials.add_argument("--auth-pipe", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--name", default="")
    parser.add_argument("--label", default="")
    parser.add_argument("--relay", action="store_true")
    parser.add_argument("--resolution-mode", choices=RESOLUTION_MODES, default="remote")
    parser.add_argument("--resolution-override", action="store_true")
    parser.add_argument("--relay-option", action="append", default=[], help=argparse.SUPPRESS)
    parser.add_argument("--relay-enabled", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--no-alternate", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--route-channel", default="", help=argparse.SUPPRESS)
    parser.add_argument("--session-pipe", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    code, password_mode, device_id = args.pin, False, ""
    account_options = {}
    if prepared is not None:
        if (args.auth_pipe is not None or args.pin is not None or args.session_pipe is not None
                or args.host != "127.0.0.1" or not 1 <= args.port <= 65535):
            return 2
        code, password_mode, device_id = _decode_auth(resume, account_options)
        resume.clear()
    elif args.auth_pipe is not None:
        try:
            code, password_mode, device_id = _read_viewer_auth(args.auth_pipe, account_options=account_options)
        except (ValueError, OSError, OverflowError, RecursionError):
            log.error("无法读取连接凭据。")
            return 2
    account_key = None
    has_session = args.session_pipe is not None or prepared is not None
    if isinstance(code, access_keys.Ed25519PrivateKey):
        if args.host != "127.0.0.1" or not has_session:
            log.error("同账号连接需要通过内置组网。")
            return 2
        account_key, code = code, ""
    viewer = NativeRemoteViewer(
        host=args.host,
        udp_port=args.port,
        pin="" if password_mode else code,
        password=code if password_mode else None,
        device_id=device_id,
        controller_key=access_keys.load_controller_key() if code and not password_mode else None,
        account_key=account_key,
        **account_options,
        client_name=args.name,
        link_label=args.label,
        is_relay=args.relay,
        resolution_mode=args.resolution_mode,
        resolution_override=args.resolution_override,
    )
    del code, account_key
    if has_session and 0 < args.files_port <= 65535:
        viewer._files_port = args.files_port
        viewer._files_lan = args.files_lan
    if args.route_channel:
        from route_channel import open_reader
        viewer._read_route = open_reader(args.route_channel)
        if args.host == "127.0.0.1" and has_session:
            viewer._relay_options = tuple(args.relay_option[:32])
            if 0 < args.relay_enabled < (1 << 32):
                viewer._relay_enabled = args.relay_enabled
            viewer._no_alternate = args.no_alternate
    if prepared is not None:
        viewer._session_pipe = prepared
    elif args.session_pipe is not None:
        with _open_session_pipe(args.session_pipe) as pipe:
            viewer._session_pipe = pipe
            return viewer.run()
    return viewer.run()


if __name__ == "__main__":
    raise SystemExit(main())
