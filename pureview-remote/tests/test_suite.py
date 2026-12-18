"""Comprehensive automated verification suite for PureView Remote."""

from __future__ import annotations

import asyncio
import json
import ssl
import struct
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import websockets  # noqa: E402

from config import AppConfig, AudioConfig, EasyTierConfig, VideoConfig  # noqa: E402
from easytier_mgr import EasyTierManager, find_easytier_binaries  # noqa: E402
from input_win import DOM_CODE_TO_SCAN, WindowsInputController  # noqa: E402
from pairing import derive_easytier_credentials, format_device_id, make_connect_token, parse_connect_token  # noqa: E402
from monitors import detect_gpu_info, list_monitors  # noqa: E402
from mp4_parser import parse_init_segment, parse_moof_mdat  # noqa: E402
from network_info import generate_qr_matrix, get_network_info, qr_to_ascii, qr_to_svg  # noqa: E402
from server import PKT_AUDIO_OPUS, PKT_AUDIO_PCM, PKT_VIDEO_MSE, PKT_VIDEO_WEBCODECS, PureViewServer  # noqa: E402
from tls_cert import create_ssl_context, ensure_tls_cert  # noqa: E402


def test_config_and_auth() -> None:
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "config.json"
        cfg = AppConfig.load(p)
        assert len(cfg.device_id) == 8 and cfg.device_id.isdigit()
        assert len(cfg.pin) == 6 and cfg.pin.isdigit()
        tok = cfg.make_pair_token()
        assert cfg.verify_pin_or_token(pin=cfg.pin)
        assert cfg.verify_pin_or_token(token=tok)
        assert not cfg.verify_pin_or_token(pin="000000" if cfg.pin != "000000" else "111111")

        # Token & deterministic EasyTier credential derivation
        ct = make_connect_token(cfg.device_id, cfg.pin)
        parsed = parse_connect_token(ct)
        assert parsed == (cfg.device_id, cfg.pin)
        assert parse_connect_token(f"{format_device_id(cfg.device_id)}-{cfg.pin}") == (cfg.device_id, cfg.pin)
        n1, s1 = derive_easytier_credentials(cfg.device_id, cfg.pin)
        n2, s2 = derive_easytier_credentials(format_device_id(cfg.device_id), cfg.pin)
        assert (n1, s1) == (n2, s2) == (cfg.easytier.network_name, cfg.easytier.network_secret)
        # Changing auth code rotates mesh secret immediately
        _, s3 = derive_easytier_credentials(cfg.device_id, "other99")
        assert s3 != s1

        # Verify deprecated dead / slow / throttled peers, legacy 10.126.127.1 service_ip, and no_tun+kcp auto-migrate cleanly
        old_et = EasyTierConfig(
            peers=["tcp://easytier.weiai.org.cn:11010", "tcp://183.230.36.171:11010", "tcp://et-cn-02.kivotos.online:11010"],
            service_ip="10.126.127.1",
            no_tun=True,
            enable_kcp=True,
        ).sanitize()
        assert old_et.peers == ["udp://183.230.36.171:11010", "tcp://183.230.36.171:11010"]
        assert not old_et.enable_kcp
        assert old_et.service_ip == "10.126.126.1" and old_et.target_ip == "10.126.126.1"

        cfg.video.bitrate_mbps = 500
        cfg.video.sanitize()
        assert cfg.video.bitrate_mbps == 120
    print("[PASS] config_and_auth")


def test_qr_and_network() -> None:
    net = get_network_info(easytier_ip="10.126.127.1", easytier_running=True)
    assert net.hostname
    assert "10.126.127.1" in net.all_ips()
    urls = net.build_urls(8443, True, "abcdef123456")
    assert urls["local"][0]["url"] == "https://127.0.0.1:8443/"
    assert urls["remote"][0]["url"] == "https://10.126.127.1:8443/"

    # Test EasyTier config & manager status
    et_cfg = EasyTierConfig()
    assert et_cfg.ensure_secrets()
    et_cfg.sanitize()
    assert et_cfg.ipv4 == "10.126.126.1"
    assert et_cfg.target_ip == "10.126.126.1"
    mgr = EasyTierManager(et_cfg)
    st = mgr.get_status()
    assert st.network_name == et_cfg.network_name
    from network_info import is_virtual_or_proxy_ip
    assert is_virtual_or_proxy_ip("198.18.0.1") and is_virtual_or_proxy_ip("100.66.158.122") and not is_virtual_or_proxy_ip("192.168.81.9")
    core, _ = find_easytier_binaries()
    if core:
        cmd = mgr.build_command(core)
        assert "--network-name" in cmd and "--no-tun" in cmd and "--use-smoltcp" in cmd and "-n" not in cmd
        assert "--stun-servers" in cmd and "stun.chat.bilibili.com:3478" in cmd

    # Test QR generation across short and long URLs (v2..v6)
    for sample in ("https://10.126.127.1:8443/?pair=0123456789abcdef01234567", "https://192.168.1.5:8443/?pair=deadbeefcafe1234567890ab"):
        mat = generate_qr_matrix(sample)
        n = len(mat)
        assert n >= 25 and (n - 17) % 4 == 0
        svg = qr_to_svg(sample)
        assert svg.startswith("<svg") and svg.endswith("</svg>")
        art = qr_to_ascii(sample)
        assert len(art.splitlines()) > 10
    print("[PASS] qr_and_network")


def test_tls_cert() -> None:
    with tempfile.TemporaryDirectory() as td:
        cert, key = ensure_tls_cert(ips=["192.168.1.10", "100.64.1.2"], dns_names=["pc.tail.ts.net"], certs_dir=Path(td))
        assert cert.exists() and key.exists()
        ctx = create_ssl_context(ips=["192.168.1.10", "100.64.1.2"], dns_names=["pc.tail.ts.net"], certs_dir=Path(td))
        assert isinstance(ctx, ssl.SSLContext)
    print("[PASS] tls_cert")


def test_monitors_and_gpu() -> None:
    mons = list_monitors()
    assert len(mons) >= 1
    assert mons[0].width >= 640 and mons[0].height >= 480
    gpu = detect_gpu_info()
    assert gpu["ffmpeg_path"]
    print(f"[PASS] monitors_and_gpu ({mons[0].name} | {gpu['gpu_name']} | nvenc={gpu['nvenc']})")


def test_web_assets_integrity() -> None:
    import re
    web = ROOT / "web"
    html = (web / "index.html").read_text(encoding="utf-8")
    js = (web / "app.js").read_text(encoding="utf-8")
    worklet = (web / "audio-worklet.js").read_text(encoding="utf-8")
    css = (web / "styles.css").read_text(encoding="utf-8")
    manifest = json.loads((web / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["name"]
    ids_html = set(re.findall(r'id="([^"]+)"', html))
    ids_js = set(re.findall(r'\$\("([^"]+)"\)', js))
    missing = ids_js - ids_html
    assert not missing, f"JS references missing HTML IDs: {missing}"
    assert "registerProcessor" in worklet and len(css) > 1000
    print(f"[PASS] web_assets_integrity (matched {len(ids_js)} DOM IDs)")


def test_udp_proto_fec_and_annexb() -> None:
    """Verify Annex-B conversion, interleaved XOR FEC, protected keyframe slot, and selective Chunk NACK."""
    import random
    from udp_proto import (
        CODEC_H264,
        FEC_GROUP_SIZE,
        MAX_CHUNK_PAYLOAD,
        S_VIDEO_CHUNK,
        S_VIDEO_FEC,
        FrameReassembler,
        avcc_to_annexb_headers,
        mp4_sample_to_annexb,
        pack_chunk_nack,
        pack_video_chunks,
        unpack_chunk_nack,
    )

    # Synthetic avcC: 1 SPS (0x67, 0x42, 0x00) + 1 PPS (0x68, 0xCE)
    avcc = bytes([1, 0x42, 0x00, 0x1F, 0xFF, 0xE1, 0x00, 0x03, 0x67, 0x42, 0x00, 0x01, 0x00, 0x02, 0x68, 0xCE])
    hdrs, nlen_sz = avcc_to_annexb_headers(avcc)
    assert nlen_sz == 4
    assert hdrs == b"\x00\x00\x00\x01\x67\x42\x00\x00\x00\x00\x01\x68\xCE"
    sample = struct.pack(">I", 4) + b"\x65\x88\x84\x21"
    annexb = mp4_sample_to_annexb(sample, nlen_sz, header_prefix=hdrs)
    assert annexb.startswith(hdrs + b"\x00\x00\x00\x01\x65")

    # 25-chunk payload with non-multiple tail length
    payload = bytes((i * 37 + 11) & 0xFF for i in range(24 * MAX_CHUNK_PAYLOAD + 517))
    pkts = pack_video_chunks(payload, frame_id=42, is_keyframe=True, codec_id=CODEC_H264, stream_gen=1, capture_ts_ms=9999, enable_fec=True)
    # Verify interleaved FEC: first FEC packet must appear immediately after block 0 (at index FEC_GROUP_SIZE)
    assert pkts[FEC_GROUP_SIZE][2] == S_VIDEO_FEC, "FEC must be interleaved after each block"
    data_pkts = [p for p in pkts if p[2] == S_VIDEO_CHUNK]
    fec_pkts = [p for p in pkts if p[2] == S_VIDEO_FEC]
    assert len(data_pkts) == 25 and len(fec_pkts) == 4

    # 1) Drop 1 packet from group 0 (idx 3), 1 from group 1 (idx 11), and the final short tail chunk (idx 24)
    dropped_indices = {3, 11, 24}
    rx_stream = [p for i, p in enumerate(data_pkts) if i not in dropped_indices] + fec_pkts
    rng = random.Random(12345)
    rng.shuffle(rx_stream)

    reasm = FrameReassembler()
    assembled = None
    for dgram in rx_stream:
        out = reasm.feed(dgram)
        if out is not None:
            assembled = out
            break
    assert assembled is not None, "FEC failed to reconstruct frame with 3 dropped packets"
    assert assembled.frame_id == 42 and assembled.is_keyframe
    assert assembled.data == payload, "Reconstructed payload mismatch!"
    assert reasm.fec_recoveries >= 3 and reasm.incomplete_drops == 0

    # 2) Protected keyframe slot + selective Chunk NACK: drop 3 adjacent chunks (too many for FEC) AND interleave 5 delta frames
    reasm2 = FrameReassembler()
    reasm2.waiting_keyframe = True
    kf_pkts = pack_video_chunks(payload, frame_id=100, is_keyframe=True, codec_id=CODEC_H264, stream_gen=1, capture_ts_ms=1000, enable_fec=True)
    kf_data = [p for p in kf_pkts if p[2] == S_VIDEO_CHUNK]
    heavy_drops = {2, 3, 4}
    for i, p in enumerate(kf_data):
        if i not in heavy_drops:
            assert reasm2.feed(p) is None
    # Feed 5 subsequent delta frames — must NEVER evict in-progress keyframe 100!
    for dfid in range(101, 106):
        for dp in pack_video_chunks(b"delta" * 600, frame_id=dfid, is_keyframe=False, codec_id=CODEC_H264, stream_gen=1, capture_ts_ms=1050, enable_fec=False):
            assert reasm2.feed(dp) is None
    miss = reasm2.get_missing_keyframe_chunks(min_idle_s=0.0)
    assert miss == (100, [2, 3, 4]), f"Unexpected missing keyframe chunks: {miss}"
    nack_pkt = pack_chunk_nack(miss[0], miss[1])
    assert unpack_chunk_nack(nack_pkt[3:]) == (100, [2, 3, 4])
    # Retransmit just the 3 missing chunks -> completes 100% bit-identically!
    recovered_kf = None
    for idx in miss[1]:
        out = reasm2.feed(kf_data[idx])
        if out is not None:
            recovered_kf = out
    assert recovered_kf is not None and recovered_kf.frame_id == 100 and recovered_kf.data == payload
    print(f"[PASS] udp_proto_fec_and_annexb (interleaved FEC={reasm.fec_recoveries} + protected keyframe Chunk-NACK OK)")


def test_input_mapping() -> None:
    from cursor_win import WindowsCursorTracker

    ctrl = WindowsInputController(dry_run=True)
    for code in ("KeyW", "KeyA", "KeyS", "KeyD", "Space", "Escape", "ControlLeft", "AltLeft", "MetaLeft", "ArrowUp", "F12"):
        assert code in DOM_CODE_TO_SCAN
        assert ctrl.key_event(code, True)
    ctrl.move_abs(0.5, 0.5)
    ctrl.move_rel(12, -8)
    ctrl.mouse_button(0, True)
    ctrl.mouse_wheel(0, 120)
    ctrl.release_all()
    assert not ctrl._pressed_codes and not ctrl._pressed_buttons

    tracker = WindowsCursorTracker()
    cur = tracker.poll(force=True)
    assert cur is not None and len(cur.body) >= 1 and cur.body[0] in (0, 1, 2)
    print(f"[PASS] input_mapping_and_cursor (cursor kind={cur.body[0]} len={len(cur.body)}B)")


async def test_nvenc_all_codecs_and_mp4_parser() -> None:
    """Verify H.264, H.264 4:4:4, HEVC (hvc1), and AV1 produce valid WebCodecs init + frames."""
    from encoder import VideoEncoderPipeline

    for codec, chroma in (("h264", "420"), ("h264", "444"), ("hevc", "420"), ("av1", "420")):
        got_init = None
        frames = []
        done = asyncio.Event()

        async def on_init(info, meta):
            nonlocal got_init
            got_init = (info, meta)

        async def on_frame(sample, ts_ms):
            frames.append(sample)
            if len(frames) >= 4:
                done.set()

        vc = VideoConfig(
            codec=codec,
            width=1280,
            height=720,
            fps=30,
            bitrate_mbps=12,
            chroma=chroma,
            capture_backend="testsrc",
            gop_seconds=1,
        )
        pipe = VideoEncoderPipeline(vc, on_init=on_init, on_frame=on_frame)
        await pipe.start()
        try:
            await asyncio.wait_for(done.wait(), timeout=8.0)
        finally:
            await pipe.stop()

        assert got_init is not None, f"{codec} ({chroma}) missing init"
        info, _meta = got_init
        assert info.width == 1280 and info.height == 720
        assert len(info.description) > 4
        assert len(frames) >= 4
        assert frames[0].is_keyframe, f"{codec} frame 0 must be keyframe"
        assert any(not f.is_keyframe for f in frames[1:]), f"{codec} should have delta frames"
        print(f"  [OK] {codec} ({chroma}) -> codec={info.codec} desc={len(info.description)}B key={len(frames[0].sample_data)}B")
    print("[PASS] nvenc_all_codecs_and_mp4_parser")


async def test_live_https_and_wss_end_to_end() -> None:
    """Start real single-port HTTPS + WSS server, test HTTP static + QR + Auth + Video + Opus Audio + Input + Hot Codec Switch."""
    with tempfile.TemporaryDirectory() as td:
        cfg = AppConfig(
            host="127.0.0.1",
            port=0,
            use_tls=True,
            pin="TestOnlyCode246810",
            unattended_enabled=True,
            require_approval=False,
            token_secret="a" * 64,
            video=VideoConfig(
                codec="h264",
                width=1280,
                height=720,
                fps=30,
                bitrate_mbps=10,
                capture_backend="testsrc",
                gop_seconds=1,
            ),
            audio=AudioConfig(enabled=True, codec="opus", bitrate_kbps=128),
        )
        server = PureViewServer(
            cfg,
            dry_run_input=True,
            synthetic_audio=True,
            config_path=Path(td) / "config.json",
            manage_easytier=False,
        )
        port = await server.start()

        client_ssl = ssl.create_default_context()
        client_ssl.check_hostname = False
        client_ssl.verify_mode = ssl.CERT_NONE

        try:
            # 1. Test HTTPS static pages & health & QR endpoints on same port (bypass any OS proxy for loopback)
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPSHandler(context=client_ssl),
            )

            def _fetch(path: str) -> tuple[int, str, bytes]:
                with opener.open(f"https://127.0.0.1:{port}{path}", timeout=5) as resp:
                    return resp.status, resp.headers.get("Content-Type", ""), resp.read()

            status, ctype, body = await asyncio.to_thread(_fetch, "/")
            assert status == 200 and "text/html" in ctype and b"PureView Remote" in body

            status, ctype, body = await asyncio.to_thread(_fetch, "/app.js")
            assert status == 200 and "javascript" in ctype and b"VideoDecoder" in body

            status, ctype, body = await asyncio.to_thread(_fetch, "/api/health")
            assert status == 200 and json.loads(body)["ok"] is True

            tok = cfg.make_pair_token()
            status, ctype, body = await asyncio.to_thread(_fetch, f"/api/qr?token={tok}&url=https://127.0.0.1:{port}/")
            assert status == 200 and "svg" in ctype and body.startswith(b"<svg")

            # 2. Reject invalid PIN
            async with websockets.connect(f"wss://127.0.0.1:{port}/ws", ssl=client_ssl, proxy=None) as bad_ws:
                await bad_ws.send(json.dumps({"type": "auth", "pin": "999999"}))
                reply = json.loads(await asyncio.wait_for(bad_ws.recv(), timeout=5))
                assert reply["type"] == "auth_fail"

            # 3. Full authenticated session: receive video_init, keyframes, Opus audio, dual /ws/ctrl + Frame-ACK, hot switch to HEVC
            async with websockets.connect(f"wss://127.0.0.1:{port}/ws", ssl=client_ssl, proxy=None, max_size=8 * 1024 * 1024) as ws:
                await ws.send(json.dumps({"type": "auth", "pin": cfg.pin, "mode": "webcodecs", "audio": True}))
                auth_ok = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                assert auth_ok["type"] == "auth_ok"
                assert auth_ok["monitors"]
                sid = auth_ok["session_id"]

                # Connect dedicated low-latency control/input/ACK WebSocket (/ws/ctrl)
                async with websockets.connect(f"wss://127.0.0.1:{port}/ws/ctrl?sid={sid}", ssl=client_ssl, proxy=None) as ctrl_ws:
                    got_video_init = None
                    video_frames = 0
                    audio_frames = 0
                    got_pong = False
                    last_seq = 0

                    # Send binary mouse move + button + wheel + ping over dedicated /ws/ctrl
                    await ctrl_ws.send(struct.pack(">BHH", 0x10, 32768, 32768))
                    await ctrl_ws.send(struct.pack(">Bhh", 0x11, 10, -5))
                    await ctrl_ws.send(struct.pack(">BBB", 0x12, 0, 1))
                    await ctrl_ws.send(struct.pack(">BBB", 0x12, 0, 0))
                    await ctrl_ws.send(struct.pack(">Bhh", 0x13, 0, 120))
                    await ctrl_ws.send(json.dumps({"type": "key", "code": "KeyW", "down": True}))
                    await ctrl_ws.send(json.dumps({"type": "key", "code": "KeyW", "down": False}))
                    await ctrl_ws.send(json.dumps({"type": "ping", "t": 12345, "rtt": 25}))
                    pong_msg = json.loads(await asyncio.wait_for(ctrl_ws.recv(), timeout=4.0))
                    assert pong_msg["type"] == "pong" and pong_msg["t"] == 12345
                    got_pong = True

                    deadline = asyncio.get_running_loop().time() + 8.0
                    while asyncio.get_running_loop().time() < deadline:
                        msg = await asyncio.wait_for(ws.recv(), timeout=4.0)
                        if isinstance(msg, str):
                            j = json.loads(msg)
                            if j["type"] == "video_init":
                                got_video_init = j["stream"]
                        else:
                            if msg[0] == PKT_VIDEO_WEBCODECS:
                                assert len(msg) > 18
                                seq = struct.unpack_from(">I", msg, 2)[0]
                                assert seq > last_seq
                                last_seq = seq
                                await ctrl_ws.send(struct.pack(">BI", 0x14, seq))  # Frame-ACK
                                video_frames += 1
                            elif msg[0] == PKT_AUDIO_OPUS:
                                audio_frames += 1
                        if got_video_init and video_frames >= 3 and audio_frames >= 2 and got_pong:
                            break

                    assert got_video_init is not None, "Missing video_init"
                    assert got_video_init["codec"].startswith("avc1.")
                    assert video_frames >= 3, f"Expected >=3 video frames, got {video_frames}"
                    assert audio_frames >= 2, f"Expected >=2 Opus audio frames, got {audio_frames}"
                    assert got_pong, "Missing pong reply"

                    # 4. Hot-switch codec live from H.264 -> HEVC
                    await ctrl_ws.send(json.dumps({"type": "set_video", "codec": "hevc", "width": 1280, "height": 720, "fps": 30, "bitrate_mbps": 12, "capture_backend": "testsrc"}))
                    hevc_init = None
                    hevc_frames = 0
                    deadline = asyncio.get_running_loop().time() + 8.0
                    while asyncio.get_running_loop().time() < deadline:
                        msg = await asyncio.wait_for(ws.recv(), timeout=4.0)
                        if isinstance(msg, str):
                            j = json.loads(msg)
                            if j["type"] == "video_init" and j["stream"]["codec"].startswith("hvc1."):
                                hevc_init = j["stream"]
                        elif hevc_init and msg[0] == PKT_VIDEO_WEBCODECS:
                            seq = struct.unpack_from(">I", msg, 2)[0]
                            await ctrl_ws.send(struct.pack(">BI", 0x14, seq))
                            hevc_frames += 1
                            if hevc_frames >= 2:
                                break
                    assert hevc_init is not None and hevc_frames >= 2, "Live hot-switch to HEVC failed"
                    print(f"  [OK] Dual-WS + Frame-ACK: H.264 ({video_frames}f) + Opus ({audio_frames}f) -> Hot-switched to {hevc_init['codec']} ({hevc_frames}f)")

            # 4b. Test QR pairing token auth + MSE fallback mode + PCM audio fallback
            async with websockets.connect(f"wss://127.0.0.1:{port}/ws", ssl=client_ssl, proxy=None, max_size=8 * 1024 * 1024) as ws2:
                await ws2.send(json.dumps({"type": "auth", "token": tok, "mode": "mse", "audio": True}))
                auth2 = json.loads(await asyncio.wait_for(ws2.recv(), timeout=5))
                assert auth2["type"] == "auth_ok"
                await ws2.send(json.dumps({"type": "set_audio", "enabled": True, "codec": "pcm"}))
                mse_frames = 0
                pcm_frames = 0
                deadline = asyncio.get_running_loop().time() + 6.0
                while asyncio.get_running_loop().time() < deadline:
                    msg = await asyncio.wait_for(ws2.recv(), timeout=4.0)
                    if isinstance(msg, (bytes, bytearray)):
                        if msg[0] == PKT_VIDEO_MSE:
                            mse_frames += 1
                        elif msg[0] == PKT_AUDIO_PCM:
                            pcm_frames += 1
                    if mse_frames >= 2 and pcm_frames >= 2:
                        break
                assert mse_frames >= 2 and pcm_frames >= 2, f"MSE/PCM fallback failed: mse={mse_frames}, pcm={pcm_frames}"
                print(f"  [OK] QR Pair Auth + MSE ({mse_frames}f) + PCM Audio ({pcm_frames}f)")

            # 5. Verify pipelines auto-pause after last client disconnects
            await asyncio.sleep(0.4)
            assert not server.video.is_running
            assert not server.audio.is_running
        finally:
            await server.stop()
    print("[PASS] live_https_and_wss_end_to_end")


async def test_easytier_zero_admin_tunnel_e2e() -> None:
    """Real Host->Client zero-admin EasyTier tunnel streaming HTTPS + WSS + NVENC video & Opus audio."""
    import socket
    import subprocess

    core, _ = find_easytier_binaries()
    assert core is not None, "easytier-core.exe must be installed"
    lan_ip = socket.gethostbyname(socket.gethostname())

    with tempfile.TemporaryDirectory() as td:
        cfg = AppConfig(
            host="127.0.0.1",
            port=0,
            use_tls=True,
            pin="TestOnlyCode135790",
            unattended_enabled=True,
            require_approval=False,
            token_secret="b" * 64,
            video=VideoConfig(
                codec="h264",
                width=1280,
                height=720,
                fps=30,
                bitrate_mbps=10,
                capture_backend="testsrc",
                gop_seconds=1,
            ),
            audio=AudioConfig(enabled=True, codec="opus", bitrate_kbps=128),
        )
        server = PureViewServer(
            cfg,
            dry_run_input=True,
            synthetic_audio=True,
            config_path=Path(td) / "config.json",
            manage_easytier=False,
        )
        srv_port = await server.start()
        fwd_port = 18543

        host_et = subprocess.Popen(
            [
                str(core), "--ipv4", "10.126.126.1/24", "--no-tun", "--use-smoltcp",
                "--bind-device", "false",
                "--network-name", "pv-e2e-stream", "--network-secret", "pv-secret-e2e",
                "-l", "tcp://127.0.0.1:19110", "-l", "udp://127.0.0.1:19110",
                "--rpc-portal", "127.0.0.1:15911", "--disable-ipv6",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cli_et = subprocess.Popen(
            [
                str(core), "-d", "--no-tun", "--use-smoltcp", "--no-listener",
                "--bind-device", "false",
                "--network-name", "pv-e2e-stream", "--network-secret", "pv-secret-e2e",
                "-p", "udp://127.0.0.1:19110", "--rpc-portal", "127.0.0.1:15912",
                "--port-forward", f"tcp://127.0.0.1:{fwd_port}/10.126.126.1:{srv_port}",
                "--disable-ipv6",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        client_ssl = ssl.create_default_context()
        client_ssl.check_hostname = False
        client_ssl.verify_mode = ssl.CERT_NONE
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=client_ssl),
        )
        try:
            # Wait for EasyTier P2P tunnel to pass /api/health
            ready = False
            for _ in range(20):
                await asyncio.sleep(0.4)
                try:
                    ok = await asyncio.to_thread(
                        lambda: opener.open(f"https://127.0.0.1:{fwd_port}/api/health", timeout=1.5).status == 200
                    )
                    if ok:
                        ready = True
                        break
                except Exception:
                    pass
            assert ready, "EasyTier tunnel did not reach /api/health"

            # Stream live NVENC H.264 + Opus audio through the EasyTier tunnel using pair_token
            tok = cfg.make_pair_token()
            async with websockets.connect(f"wss://127.0.0.1:{fwd_port}/ws", ssl=client_ssl, proxy=None, max_size=8 * 1024 * 1024) as ws:
                await ws.send(json.dumps({"type": "auth", "token": tok, "mode": "webcodecs", "audio": True}))
                auth = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                assert auth["type"] == "auth_ok"
                vf, af = 0, 0
                deadline = asyncio.get_running_loop().time() + 8.0
                while asyncio.get_running_loop().time() < deadline:
                    msg = await asyncio.wait_for(ws.recv(), timeout=4.0)
                    if isinstance(msg, (bytes, bytearray)):
                        if msg[0] == PKT_VIDEO_WEBCODECS:
                            vf += 1
                        elif msg[0] == PKT_AUDIO_OPUS:
                            af += 1
                    if vf >= 3 and af >= 2:
                        break
                assert vf >= 3 and af >= 2, f"Expected video+audio over EasyTier tunnel, got vf={vf}, af={af}"
                print(f"  [OK] Real EasyTier Zero-Admin Tunnel: {vf} NVENC video frames + {af} Opus audio frames")

            # Also verify interactive approval mode (Allow & Deny)
            approval_decision = {"allow": False}
            async def _approval_cb(client_name: str, remote_ip: str) -> bool:
                return approval_decision["allow"]

            server.config.require_approval = True
            server.approval_callback = _approval_cb

            # 1) Denied by host -> receives auth_pending then auth_fail
            async with websockets.connect(f"wss://127.0.0.1:{fwd_port}/ws", ssl=client_ssl, proxy=None) as ws_deny:
                await ws_deny.send(json.dumps({"type": "auth", "pin": cfg.pin, "client_name": "OfficePC"}))
                m1 = json.loads(await asyncio.wait_for(ws_deny.recv(), timeout=5))
                m2 = json.loads(await asyncio.wait_for(ws_deny.recv(), timeout=5))
                assert m1["type"] == "auth_pending" and m2["type"] == "auth_fail"

            # 2) Approved by host -> receives auth_pending then auth_ok
            approval_decision["allow"] = True
            async with websockets.connect(f"wss://127.0.0.1:{fwd_port}/ws", ssl=client_ssl, proxy=None) as ws_ok:
                await ws_ok.send(json.dumps({"type": "auth", "pin": cfg.pin, "client_name": "OfficePC"}))
                m1 = json.loads(await asyncio.wait_for(ws_ok.recv(), timeout=5))
                m2 = json.loads(await asyncio.wait_for(ws_ok.recv(), timeout=5))
                assert m1["type"] == "auth_pending" and m2["type"] == "auth_ok"
            print("  [OK] Interactive Host Approval (Deny & Allow) verified over EasyTier tunnel")
        finally:
            host_et.terminate()
            cli_et.terminate()
            try:
                host_et.wait(timeout=2)
            except Exception:
                host_et.kill()
            try:
                cli_et.wait(timeout=2)
            except Exception:
                cli_et.kill()
            await server.stop()
    print("[PASS] easytier_zero_admin_tunnel_e2e")


async def test_native_udp_easytier_pyav_hotswap_e2e() -> None:
    """Real Host->Client EasyTier Native UDP (10.126.126.1) -> PyAV H.264 decode + Opus + Zero-Reconnect HEVC hot-swap."""
    import socket
    import subprocess
    import time
    import av
    from client_tunnel import _probe_udp_hello
    from udp_proto import (
        C_AUTH,
        C_CTRL,
        C_DISCONNECT,
        C_PING,
        CODEC_H264,
        CODEC_HEVC,
        MAGIC,
        S_AUDIO_PKT,
        S_AUTH_OK,
        S_CTRL_ACK,
        S_PONG,
        S_VIDEO_CHUNK,
        S_VIDEO_CONFIG,
        S_VIDEO_FEC,
        FrameReassembler,
        codec_id_to_pyav,
        disable_udp_connreset,
    )

    core, _ = find_easytier_binaries()
    assert core is not None, "easytier-core.exe must be installed"

    with tempfile.TemporaryDirectory() as td:
        cfg = AppConfig(
            host="127.0.0.1",
            port=21843,
            use_tls=True,
            pin="TestOnlyCode778899",
            unattended_enabled=True,
            require_approval=False,
            token_secret="c" * 64,
            video=VideoConfig(
                codec="h264",
                width=1280,
                height=720,
                fps=60,
                bitrate_mbps=15,
                capture_backend="testsrc",
                gop_seconds=1,
            ),
            audio=AudioConfig(enabled=True, codec="opus", bitrate_kbps=128),
        )
        server = PureViewServer(
            cfg,
            dry_run_input=True,
            synthetic_audio=True,
            config_path=Path(td) / "config.json",
            manage_easytier=False,
        )
        await server.start()
        srv_udp = server.udp.port
        fwd_udp = 21944

        host_et = subprocess.Popen(
            [
                str(core), "--ipv4", "10.126.126.1/24", "--no-tun", "--use-smoltcp",
                "--bind-device", "false",
                "--network-name", "pv-e2e-udp", "--network-secret", "pv-secret-udp",
                "-l", "udp://127.0.0.1:21910", "--rpc-portal", "127.0.0.1:21911",
                "--disable-ipv6",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cli_et = subprocess.Popen(
            [
                str(core), "-d", "--no-tun", "--use-smoltcp", "--no-listener",
                "--bind-device", "false",
                "--network-name", "pv-e2e-udp", "--network-secret", "pv-secret-udp",
                "-p", "udp://127.0.0.1:21910", "--rpc-portal", "127.0.0.1:21912",
                "--port-forward", f"udp://127.0.0.1:{fwd_udp}/10.126.126.1:{srv_udp}",
                "--disable-ipv6",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        disable_udp_connreset(sock)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(0.15)

        try:
            # 1. Wait for EasyTier bidirectional UDP HELLO
            hello_ok = False
            for _ in range(25):
                if await asyncio.to_thread(_probe_udp_hello, "127.0.0.1", fwd_udp, 0.5):
                    hello_ok = True
                    break
                await asyncio.sleep(0.2)
            assert hello_ok, "EasyTier native UDP C_HELLO -> S_HELLO_OK failed"

            # 2. Authenticate + receive H.264 frames + Opus audio + RTT ping -> hot-switch to HEVC zero-reconnect!
            def _run_udp_client():
                target = ("127.0.0.1", fwd_udp)
                auth_pkt = MAGIC + bytes([C_AUTH]) + json.dumps({"pin": cfg.pin, "client_name": "NativeTest", "audio": True}).encode("utf-8")
                reasm = FrameReassembler()
                vdec = None
                vdec_key = None
                waiting_key = True
                adec = av.CodecContext.create("opus", "r")
                authed = False
                pong_rtt_ms = -1
                h264_decoded = 0
                hevc_decoded = 0
                opus_decoded = 0
                ctrl_acked = False
                switched = False
                e2e_latencies = []

                last_auth = 0.0
                last_ctrl = 0.0
                ctrl_pkt = MAGIC + bytes([C_CTRL]) + struct.pack(">I", 1) + json.dumps({
                    "type": "set_video", "codec": "hevc", "width": 1280, "height": 720,
                    "fps": 60, "bitrate_mbps": 15, "capture_backend": "testsrc",
                }).encode("utf-8")

                t_end = time.monotonic() + 12.0
                while time.monotonic() < t_end:
                    now = time.monotonic()
                    if not authed and (now - last_auth) >= 0.3:
                        sock.sendto(auth_pkt, target)
                        last_auth = now
                    if authed and h264_decoded >= 10 and not switched:
                        switched = True
                        sock.sendto(ctrl_pkt, target)
                        last_ctrl = now
                    elif switched and not ctrl_acked and (now - last_ctrl) >= 0.25:
                        sock.sendto(ctrl_pkt, target)
                        last_ctrl = now

                    try:
                        data, _ = sock.recvfrom(65535)
                    except (socket.timeout, ConnectionResetError):
                        continue
                    if len(data) < 3 or data[:2] != MAGIC:
                        continue
                    pt = data[2]
                    body = data[3:]
                    if pt == S_AUTH_OK:
                        authed = True
                        ts_us = int(time.perf_counter() * 1_000_000) & 0xFFFFFFFFFFFFFFFF
                        sock.sendto(MAGIC + bytes([C_PING]) + struct.pack(">Q", ts_us), target)
                    elif pt == S_PONG and len(body) >= 12:
                        sent_us = struct.unpack_from(">Q", body, 0)[0]
                        cur_us = int(time.perf_counter() * 1_000_000) & 0xFFFFFFFFFFFFFFFF
                        pong_rtt_ms = max(0, int((cur_us - sent_us) / 1000))
                    elif pt == S_CTRL_ACK and len(body) >= 4:
                        if struct.unpack_from(">I", body, 0)[0] == 1:
                            ctrl_acked = True
                    elif pt == S_AUDIO_PKT and len(body) > 5 and body[0] == 1:
                        try:
                            for _af in adec.decode(av.Packet(body[5:])):
                                opus_decoded += 1
                        except Exception:
                            pass
                    elif pt in (S_VIDEO_CHUNK, S_VIDEO_FEC):
                        frame = reasm.feed(data)
                        if frame is not None:
                            key = (frame.codec_id, frame.stream_gen)
                            if vdec_key != key:
                                vdec = av.CodecContext.create(codec_id_to_pyav(frame.codec_id), "r")
                                vdec.flags |= av.codec.context.Flags.low_delay
                                vdec_key = key
                                waiting_key = True
                                reasm.waiting_keyframe = True
                            if waiting_key and not frame.is_keyframe:
                                continue
                            if frame.is_keyframe:
                                waiting_key = False
                                reasm.waiting_keyframe = False
                            for vf in vdec.decode(av.Packet(frame.data)):
                                assert vf.width == 1280 and vf.height == 720
                                # Same-machine test. The encoder tags frames with wall time
                                # after muxing. Subtract modulo 2**32 across wraparound.
                                lat = (int(time.time() * 1000) - frame.capture_ts_ms) & 0xFFFFFFFF
                                if 0 <= lat < 5000:
                                    e2e_latencies.append(lat)
                                if frame.codec_id == CODEC_H264:
                                    h264_decoded += 1
                                elif frame.codec_id == CODEC_HEVC:
                                    hevc_decoded += 1
                    if authed and pong_rtt_ms >= 0 and ctrl_acked and h264_decoded >= 10 and hevc_decoded >= 5 and opus_decoded >= 3:
                        break
                sock.sendto(MAGIC + bytes([C_DISCONNECT]), target)
                return authed, pong_rtt_ms, ctrl_acked, h264_decoded, hevc_decoded, opus_decoded, e2e_latencies, reasm.incomplete_drops, reasm.fec_recoveries

            authed, rtt_ms, acked, n_h264, n_hevc, n_opus, lats, drops, fecs = await asyncio.to_thread(_run_udp_client)
            assert authed, "UDP auth failed"
            assert rtt_ms >= 0, "Missing UDP S_PONG"
            assert acked, "Missing reliable C_CTRL S_CTRL_ACK"
            assert n_h264 >= 10, f"Expected >=10 decoded H.264 frames, got {n_h264}"
            assert n_hevc >= 5, f"Expected >=5 hot-switched HEVC frames (zero reconnect!), got {n_hevc}"
            assert n_opus >= 3, f"Expected >=3 decoded Opus frames, got {n_opus}"
            assert lats, "No valid post-mux to decode samples"
            avg_lat = sum(lats) / len(lats)
            assert avg_lat < 120.0, f"Latency too high: {avg_lat:.1f} ms"
            await asyncio.sleep(0.4)
            assert not server.video.is_running, "Pipelines should auto-pause after C_DISCONNECT"
            print(
                f"  [OK] Native UDP over EasyTier 10.126.126.1: RTT={rtt_ms}ms | post-mux to decode avg={avg_lat:.1f}ms | "
                f"H.264({n_h264}f) -> Zero-Reconnect HEVC({n_hevc}f) + Opus({n_opus}f) | drops={drops} fec={fecs}"
            )
        finally:
            sock.close()
            host_et.terminate()
            cli_et.terminate()
            try:
                host_et.wait(timeout=2)
            except Exception:
                host_et.kill()
            try:
                cli_et.wait(timeout=2)
            except Exception:
                cli_et.kill()
            await server.stop()
    print("[PASS] native_udp_easytier_pyav_hotswap_e2e")


async def _run_async() -> None:
    await test_nvenc_all_codecs_and_mp4_parser()
    await test_live_https_and_wss_end_to_end()
    await test_easytier_zero_admin_tunnel_e2e()
    await test_native_udp_easytier_pyav_hotswap_e2e()


def main() -> None:
    test_config_and_auth()
    test_qr_and_network()
    test_tls_cert()
    test_monitors_and_gpu()
    test_web_assets_integrity()
    test_udp_proto_fec_and_annexb()
    test_input_mapping()
    asyncio.run(_run_async())
    print("\nALL TESTS PASSED SUCCESSFULLY!")


if __name__ == "__main__":
    main()
