"""Zero-dependency Windows WASAPI Loopback audio capture with Opus (fMP4) and Int16 PCM modes."""

from __future__ import annotations

import array
import asyncio
import ctypes
import logging
import math
import struct
import subprocess
import threading
import time
import uuid
from typing import Awaitable, Callable

from config import AudioConfig
from mp4_parser import parse_moof_mdat, read_mp4_box
from paths import get_ffmpeg_exe

log = logging.getLogger("pureview.audio")

OnAudioMetaCallback = Callable[[dict], Awaitable[None]]
OnAudioPacketCallback = Callable[[bytes, int, bool], Awaitable[None]]  # (payload, ts_ms, is_opus)


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, s: str) -> "_GUID":
        b = uuid.UUID(s).bytes_le
        d1, d2, d3 = struct.unpack("<IHH", b[:8])
        return cls(d1, d2, d3, (ctypes.c_ubyte * 8)(*b[8:]))


_CLSID_MMDeviceEnumerator = _GUID.from_str("BCDE0395-E52F-467C-8E3D-C4579291692E")
_IID_IMMDeviceEnumerator = _GUID.from_str("A95664D2-9614-4F35-A746-DE8DB63617E6")
_IID_IAudioClient = _GUID.from_str("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2")
_IID_IAudioCaptureClient = _GUID.from_str("C8ADBD64-E71E-48a0-A4DE-185C395CD317")

_CLSCTX_ALL = 23
_AUDCLNT_SHAREMODE_SHARED = 0
_AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
_AUDCLNT_BUFFERFLAGS_SILENT = 0x2


def _com_vtable(ptr: ctypes.c_void_p):
    return ctypes.cast(ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))


def _com_release(ptr: ctypes.c_void_p) -> None:
    if ptr and ptr.value:
        try:
            vt = _com_vtable(ptr)
            fn = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vt[2])
            fn(ptr)
        except Exception:
            pass


def _float32_to_stereo_f32_and_s16(raw: bytes, channels: int, bits: int, is_float: bool) -> tuple[bytes, bytes]:
    """Convert raw WASAPI samples into (stereo_f32le, stereo_s16le)."""
    if channels <= 0:
        return b"", b""

    if is_float and bits == 32:
        floats = array.array("f")
        floats.frombytes(raw)
        n_frames = len(floats) // channels
        if channels == 2:
            f32_stereo = raw[: n_frames * 8]
            s16 = array.array(
                "h",
                (max(-32768, min(32767, int(v * 32767.0))) for v in floats[: n_frames * 2]),
            )
            return f32_stereo, s16.tobytes()
        elif channels == 1:
            out_f = array.array("f")
            out_s = array.array("h")
            for v in floats:
                out_f.append(v)
                out_f.append(v)
                sv = max(-32768, min(32767, int(v * 32767.0)))
                out_s.append(sv)
                out_s.append(sv)
            return out_f.tobytes(), out_s.tobytes()
        else:
            # Multi-channel (5.1/7.1): take Front-Left + Front-Right (indices 0, 1)
            out_f = array.array("f")
            out_s = array.array("h")
            for i in range(0, n_frames * channels, channels):
                l, r = floats[i], floats[i + 1]
                out_f.append(l)
                out_f.append(r)
                out_s.append(max(-32768, min(32767, int(l * 32767.0))))
                out_s.append(max(-32768, min(32767, int(r * 32767.0))))
            return out_f.tobytes(), out_s.tobytes()

    if bits == 16:
        s16_in = array.array("h")
        s16_in.frombytes(raw)
        n_frames = len(s16_in) // channels
        if channels == 2:
            out_f = array.array("f", (v / 32768.0 for v in s16_in[: n_frames * 2]))
            return out_f.tobytes(), raw[: n_frames * 4]
        out_f = array.array("f")
        out_s = array.array("h")
        for i in range(0, n_frames * channels, channels):
            l = s16_in[i]
            r = s16_in[i + 1] if channels > 1 else l
            out_s.append(l)
            out_s.append(r)
            out_f.append(l / 32768.0)
            out_f.append(r / 32768.0)
        return out_f.tobytes(), out_s.tobytes()

    return b"", b""


class AudioStreamer:
    """Captures Windows system loopback audio and streams Opus (160kbps) or Int16 PCM."""

    def __init__(
        self,
        config: AudioConfig,
        on_meta: OnAudioMetaCallback,
        on_packet: OnAudioPacketCallback,
        synthetic_test: bool = False,
    ) -> None:
        self.config = config.sanitize()
        self.on_meta = on_meta
        self.on_packet = on_packet
        self.synthetic_test = synthetic_test

        self._ffmpeg = get_ffmpeg_exe()
        self._stop_evt = threading.Event()
        self._capture_thread: threading.Thread | None = None
        self._opus_proc: asyncio.subprocess.Process | None = None
        self._opus_reader_task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._running = False
        self.sample_rate = 48000
        self.channels = 2
        self.meta: dict = {
            "enabled": self.config.enabled,
            "codec": self.config.codec,
            "sample_rate": 48000,
            "channels": 2,
            "bitrate_kbps": self.config.bitrate_kbps,
        }

    @property
    def is_running(self) -> bool:
        return self._running

    async def start(self) -> None:
        if self._running or not self.config.enabled:
            return
        self._loop = asyncio.get_running_loop()
        self._stop_evt.clear()
        self._running = True

        # WASAPI initialization can block. Keep control and video traffic flowing.
        if not self.synthetic_test:
            probed = await asyncio.to_thread(self._probe_mix_format)
            if self._stop_evt.is_set():
                return
            if probed:
                self.sample_rate = probed[0]
        else:
            self.sample_rate = 48000

        self.meta = {
            "enabled": True,
            "codec": self.config.codec,
            "sample_rate": 48000 if self.config.codec == "opus" else self.sample_rate,
            "channels": 2,
            "bitrate_kbps": self.config.bitrate_kbps,
        }
        await self.on_meta(self.meta)

        if self.config.codec == "opus":
            await self._start_opus_encoder()

        target = self._synthetic_loop if self.synthetic_test else self._wasapi_loop
        self._capture_thread = threading.Thread(target=target, name="wasapi-loopback", daemon=True)
        self._capture_thread.start()

    async def stop(self) -> None:
        self._running = False
        self._stop_evt.set()
        if self._capture_thread and self._capture_thread.is_alive():
            await asyncio.to_thread(self._capture_thread.join, timeout=1.5)
        self._capture_thread = None

        if self._opus_proc is not None:
            proc = self._opus_proc
            self._opus_proc = None
            try:
                if proc.stdin and not proc.stdin.is_closing():
                    proc.stdin.close()
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
            except Exception:
                pass

        if self._opus_reader_task:
            self._opus_reader_task.cancel()
            try:
                await self._opus_reader_task
            except asyncio.CancelledError:
                pass
            self._opus_reader_task = None

    async def restart(self, new_config: AudioConfig | None = None) -> None:
        if new_config is not None:
            self.config = new_config.sanitize()
        was_running = self._running
        await self.stop()
        if was_running and self.config.enabled:
            await self.start()
        elif not self.config.enabled:
            self.meta = {"enabled": False, "codec": self.config.codec, "sample_rate": 48000, "channels": 2}
            await self.on_meta(self.meta)

    def _probe_mix_format(self) -> tuple[int, int, int, bool] | None:
        ole32 = ctypes.windll.ole32
        com_result = ole32.CoInitializeEx(None, 0)
        enum_ptr = ctypes.c_void_p()
        dev_ptr = ctypes.c_void_p()
        ac_ptr = ctypes.c_void_p()
        wfx_ptr = ctypes.c_void_p()
        try:
            hr = ole32.CoCreateInstance(
                ctypes.byref(_CLSID_MMDeviceEnumerator),
                None,
                _CLSCTX_ALL,
                ctypes.byref(_IID_IMMDeviceEnumerator),
                ctypes.byref(enum_ptr),
            )
            if hr != 0 or not enum_ptr.value:
                return None
            ev = _com_vtable(enum_ptr)
            get_ep = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(ev[4])
            if get_ep(enum_ptr, 0, 0, ctypes.byref(dev_ptr)) != 0 or not dev_ptr.value:
                return None
            dv = _com_vtable(dev_ptr)
            act = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(dv[3])
            if act(dev_ptr, ctypes.byref(_IID_IAudioClient), _CLSCTX_ALL, None, ctypes.byref(ac_ptr)) != 0 or not ac_ptr.value:
                return None
            acv = _com_vtable(ac_ptr)
            get_fmt = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(acv[8])
            if get_fmt(ac_ptr, ctypes.byref(wfx_ptr)) != 0 or not wfx_ptr.value:
                return None
            tag, ch, rate, _avg, _align, bits = struct.unpack("<HHIIHH", ctypes.string_at(wfx_ptr.value, 16))
            is_float = tag == 3 or (tag == 0xFFFE and bits == 32)
            return int(rate), int(ch), int(bits), is_float
        except Exception:
            return None
        finally:
            if wfx_ptr.value:
                ole32.CoTaskMemFree(wfx_ptr)
            _com_release(ac_ptr)
            _com_release(dev_ptr)
            _com_release(enum_ptr)
            if com_result in (0, 1):  # Balance S_OK and S_FALSE on the pool worker.
                ole32.CoUninitialize()

    async def _start_opus_encoder(self) -> None:
        cmd = [
            self._ffmpeg,
            "-hide_banner",
            "-loglevel", "error",
            "-fflags", "+nobuffer+flush_packets",
            "-f", "f32le",
            "-ar", str(self.sample_rate),
            "-ac", "2",
            "-i", "pipe:0",
            "-ar", "48000",
            "-ac", "2",
            "-c:a", "libopus",
            "-b:a", f"{self.config.bitrate_kbps}k",
            "-frame_duration", "20",
            "-application", "lowdelay",
            "-flush_packets", "1",
            "-f", "mp4",
            "-movflags", "+empty_moov+default_base_moof+frag_every_frame+skip_trailer",
            "pipe:1",
        ]
        self._opus_proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._opus_reader_task = asyncio.create_task(self._read_opus_loop(), name="audio-opus-reader")

    async def _read_opus_loop(self) -> None:
        proc = self._opus_proc
        if proc is None or proc.stdout is None:
            return
        pending_moof: bytes | None = None
        try:
            while self._running:
                box = await read_mp4_box(proc.stdout)
                if box is None:
                    break
                btype, raw = box
                if btype == b"moof":
                    pending_moof = raw
                elif btype == b"mdat" and pending_moof is not None:
                    sample = parse_moof_mdat(pending_moof, raw, 48000)
                    pending_moof = None
                    if sample.sample_data:
                        ts_ms = int(time.time() * 1000) & 0xFFFFFFFF
                        await self.on_packet(sample.sample_data, ts_ms, True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("Opus reader stopped: %s", exc)

    def _feed_audio(self, f32_stereo: bytes, s16_stereo: bytes) -> None:
        loop = self._loop
        if loop is None or loop.is_closed() or not self._running:
            return
        if self.config.codec == "opus":
            proc = self._opus_proc
            if proc is not None and proc.stdin is not None and not proc.stdin.is_closing():
                def _write() -> None:
                    if proc.stdin and not proc.stdin.is_closing():
                        try:
                            proc.stdin.write(f32_stereo)
                        except Exception:
                            pass
                loop.call_soon_threadsafe(_write)
        else:
            ts_ms = int(time.time() * 1000) & 0xFFFFFFFF
            asyncio.run_coroutine_threadsafe(self.on_packet(s16_stereo, ts_ms, False), loop)

    def _synthetic_loop(self) -> None:
        """Generates a clean 440Hz low-volume sine wave for automated tests."""
        rate = 48000
        chunk_frames = 960  # 20ms
        phase = 0.0
        step = 2.0 * math.pi * 440.0 / rate
        while not self._stop_evt.is_set():
            f32 = array.array("f")
            s16 = array.array("h")
            for _ in range(chunk_frames):
                v = 0.15 * math.sin(phase)
                phase += step
                f32.append(v)
                f32.append(v)
                sv = int(v * 32767)
                s16.append(sv)
                s16.append(sv)
            self._feed_audio(f32.tobytes(), s16.tobytes())
            self._stop_evt.wait(0.02)

    def _wasapi_loop(self) -> None:
        ole32 = ctypes.windll.ole32
        ole32.CoInitializeEx(None, 0)

        while not self._stop_evt.is_set():
            enum_ptr = ctypes.c_void_p()
            dev_ptr = ctypes.c_void_p()
            ac_ptr = ctypes.c_void_p()
            cap_ptr = ctypes.c_void_p()
            wfx_ptr = ctypes.c_void_p()
            started = False
            try:
                hr = ole32.CoCreateInstance(
                    ctypes.byref(_CLSID_MMDeviceEnumerator),
                    None,
                    _CLSCTX_ALL,
                    ctypes.byref(_IID_IMMDeviceEnumerator),
                    ctypes.byref(enum_ptr),
                )
                if hr != 0 or not enum_ptr.value:
                    self._stop_evt.wait(1.0)
                    continue

                ev = _com_vtable(enum_ptr)
                get_ep = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(ev[4])
                if get_ep(enum_ptr, 0, 0, ctypes.byref(dev_ptr)) != 0 or not dev_ptr.value:
                    self._stop_evt.wait(1.0)
                    continue

                dv = _com_vtable(dev_ptr)
                act = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(dv[3])
                if act(dev_ptr, ctypes.byref(_IID_IAudioClient), _CLSCTX_ALL, None, ctypes.byref(ac_ptr)) != 0 or not ac_ptr.value:
                    self._stop_evt.wait(1.0)
                    continue

                acv = _com_vtable(ac_ptr)
                get_fmt = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(acv[8])
                if get_fmt(ac_ptr, ctypes.byref(wfx_ptr)) != 0 or not wfx_ptr.value:
                    self._stop_evt.wait(1.0)
                    continue

                tag, ch, rate, _avg, block_align, bits = struct.unpack("<HHIIHH", ctypes.string_at(wfx_ptr.value, 16))
                is_float = tag == 3 or (tag == 0xFFFE and bits == 32)
                log.info("WASAPI loopback ready: %dHz %dch %dbit float=%s", rate, ch, bits, is_float)

                # IAudioClient::Initialize (index 3): 40ms buffer (400_000 * 100ns)
                init_fn = ctypes.WINFUNCTYPE(
                    ctypes.c_long,
                    ctypes.c_void_p,
                    ctypes.c_int,
                    ctypes.c_uint32,
                    ctypes.c_int64,
                    ctypes.c_int64,
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                )(acv[3])
                hr = init_fn(ac_ptr, _AUDCLNT_SHAREMODE_SHARED, _AUDCLNT_STREAMFLAGS_LOOPBACK, 400_000, 0, wfx_ptr, None)
                if hr != 0:
                    log.warning("WASAPI Initialize failed: 0x%x", hr & 0xFFFFFFFF)
                    self._stop_evt.wait(1.5)
                    continue

                # IAudioClient::GetService (index 14)
                get_svc = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))(acv[14])
                if get_svc(ac_ptr, ctypes.byref(_IID_IAudioCaptureClient), ctypes.byref(cap_ptr)) != 0 or not cap_ptr.value:
                    self._stop_evt.wait(1.0)
                    continue

                # IAudioClient::Start (index 10)
                start_fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(acv[10])
                stop_fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(acv[11])
                if start_fn(ac_ptr) != 0:
                    self._stop_evt.wait(1.0)
                    continue
                started = True

                capv = _com_vtable(cap_ptr)
                get_buf = ctypes.WINFUNCTYPE(
                    ctypes.c_long,
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_void_p),
                    ctypes.POINTER(ctypes.c_uint32),
                    ctypes.POINTER(ctypes.c_uint32),
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                )(capv[3])
                rel_buf = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_uint32)(capv[4])
                next_pkt = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32))(capv[5])

                pkt_len = ctypes.c_uint32(0)
                data_ptr = ctypes.c_void_p()
                num_frames = ctypes.c_uint32(0)
                flags = ctypes.c_uint32(0)
                silence_20ms_f32 = b"\x00" * (int(rate * 0.02) * 8)
                silence_20ms_s16 = b"\x00" * (int(rate * 0.02) * 4)
                flushed_tail = True
                last_audio_time = 0.0

                while not self._stop_evt.is_set():
                    hr_p = next_pkt(cap_ptr, ctypes.byref(pkt_len))
                    if hr_p != 0:
                        # Device invalidated (e.g. headphones plugged/unplugged) -> re-open!
                        log.info("WASAPI device changed (0x%x), reconnecting...", hr_p & 0xFFFFFFFF)
                        break

                    if pkt_len.value == 0:
                        # Flush tail once after audio stops so Opus emits the last 20ms immediately
                        if not flushed_tail and (time.perf_counter() - last_audio_time) > 0.03:
                            self._feed_audio(silence_20ms_f32, silence_20ms_s16)
                            flushed_tail = True
                        time.sleep(0.004)
                        continue

                    while pkt_len.value > 0 and not self._stop_evt.is_set():
                        hr_b = get_buf(cap_ptr, ctypes.byref(data_ptr), ctypes.byref(num_frames), ctypes.byref(flags), None, None)
                        if hr_b != 0:
                            break
                        nf = num_frames.value
                        try:
                            if nf > 0:
                                if flags.value & _AUDCLNT_BUFFERFLAGS_SILENT:
                                    # Silent packet: skip sending over network when already flushed
                                    if not flushed_tail:
                                        self._feed_audio(b"\x00" * (nf * 8), b"\x00" * (nf * 4))
                                        flushed_tail = True
                                elif data_ptr.value:
                                    raw = ctypes.string_at(data_ptr.value, nf * block_align)
                                    f32_s, s16_s = _float32_to_stereo_f32_and_s16(raw, ch, bits, is_float)
                                    if f32_s:
                                        self._feed_audio(f32_s, s16_s)
                                        flushed_tail = False
                                        last_audio_time = time.perf_counter()
                        finally:
                            rel_buf(cap_ptr, nf)
                        if next_pkt(cap_ptr, ctypes.byref(pkt_len)) != 0:
                            break
            except Exception as exc:
                log.warning("WASAPI loopback error: %s", exc)
                self._stop_evt.wait(1.0)
            finally:
                if started and ac_ptr.value:
                    try:
                        acv = _com_vtable(ac_ptr)
                        ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(acv[11])(ac_ptr)
                    except Exception:
                        pass
                if wfx_ptr.value:
                    ole32.CoTaskMemFree(wfx_ptr)
                _com_release(cap_ptr)
                _com_release(ac_ptr)
                _com_release(dev_ptr)
                _com_release(enum_ptr)
