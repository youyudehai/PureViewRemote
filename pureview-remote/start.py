"""PureView Remote (原画远控) — Entry point & interactive console dashboard with EasyTier P2P."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import secrets
import signal
import sys

from config import AppConfig
from easytier_mgr import download_easytier
from monitors import detect_gpu_info, enable_dpi_awareness, list_monitors
from network_info import qr_to_ascii
from server import PureViewServer


def _enable_windows_ansi() -> None:
    if os.name == "nt":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            handle = k32.GetStdHandle(-11)
            mode = ctypes.c_ulong()
            if k32.GetConsoleMode(handle, ctypes.byref(mode)):
                k32.SetConsoleMode(handle, mode.value | 0x0004)
        except Exception:
            pass


_console_prompt = asyncio.Lock()


async def _approve_in_console(client_name: str, remote_ip: str, public_key: str = "") -> bool:
    """Poll the Windows console without blocking streaming or leaving a stale input thread."""
    if os.name != "nt" or not sys.stdin or not sys.stdin.isatty() or _console_prompt.locked():
        return False
    import msvcrt

    async with _console_prompt:
        while msvcrt.kbhit():
            msvcrt.getwch()
        print(f"设备 {client_name!r}（{remote_ip}）请求控制本机。按 Y 允许，其他键拒绝。", flush=True)
        try:
            while not msvcrt.kbhit():
                await asyncio.sleep(0.05)
            return msvcrt.getwch() in ("y", "Y")
        finally:
            print("本次授权确认结束。", flush=True)


def _print_banner(server: PureViewServer) -> None:
    cfg = server.config
    net = server.net_info
    et = server.easytier.get_status()
    gpu = detect_gpu_info()
    monitors = list_monitors()
    pair_token = cfg.make_pair_token()
    urls = net.build_urls(cfg.port, cfg.use_tls, pair_token)

    nv = gpu.get("nvenc", {})
    codecs = [k.upper() for k, ok in nv.items() if ok]
    codec_txt = " / ".join(codecs) if codecs else "CPU x264"

    print("\n" + "=" * 68)
    print("   PureView Remote · 原画远控服务端已启动 (EasyTier P2P 外网直连)")
    print("=" * 68)
    print(f"  显卡加速 : {gpu.get('gpu_name')}  (硬编支持: {codec_txt})")
    for m in monitors:
        print(f"  屏幕设备 : {m.name}")
    print(f"  默认画质 : 原生分辨率 · {cfg.video.fps} FPS · {cfg.video.bitrate_mbps} Mbps · {cfg.video.codec.upper()} ({cfg.video.chroma})")
    print(f"  传输加密 : {'HTTPS + WSS (TLS)' if cfg.use_tls else 'HTTP + WS (纯内网调试)'}")
    print("-" * 68)
    mode = ("密码无人值守" if cfg.password_active else
            "随机码无人值守" if cfg.unattended_active else "新设备需在本机按 Y 确认")
    print(f"  访问方式  {mode}，长期授权设备 {len(cfg.trusted_devices)} 台")
    print(f"  本机设备码 {cfg.device_id}    连接码 (PIN) {cfg.pin}")
    print("-" * 68)

    # EasyTier P2P section
    print("  [跨外网直连 · EasyTier 开源 P2P 组网（免注册 / 免管理员）]")
    if et.running:
        mode_lbl = "免管理员无网卡模式" if cfg.easytier.no_tun else "虚拟网卡模式"
        print(f"    状态     : ✅ 运行中（{mode_lbl} · KCP 游戏加速 · 服务 IP: {et.ipv4}）")
        print(f"    外网网址 : {urls['remote'][0]['url']}")
    else:
        print(f"    状态     : ⚠️ {et.note}")
        if urls["remote"]:
            print(f"    固定网址 : {urls['remote'][0]['url']}  (EasyTier 就绪后生效)")
    print(f"    网络名称 : {cfg.easytier.network_name}")
    print(f"    网络密钥 : {cfg.easytier.network_secret}")
    print(f"    公共节点 : {', '.join(cfg.easytier.peers)}")
    print("    • 另一台 Windows 电脑打开 PureViewRemote.exe，输入本机设备码和授权码。")
    print("    • 手机 / Mac：安装 EasyTier App 填入以上 3 项，打开后浏览器访问外网网址即可。")

    print("-" * 68)
    if urls["lan"]:
        print("  [同局域网 / Wi-Fi 直连]")
        for item in urls["lan"]:
            print(f"    • {item['label']}: {item['url']}")
    print(f"  [本机自测] {urls['local'][0]['url']}")
    print("-" * 68)

    if et.running and urls["remote"]:
        qr_target = urls["remote"][0]
    elif urls["lan"]:
        qr_target = urls["lan"][0]
    else:
        qr_target = urls["local"][0]

    try:
        print(f"  手机扫码配对 ({qr_target['label']}):")
        print(qr_to_ascii(qr_target["pair_url"]))
    except Exception:
        pass

    print("-" * 68)
    print("  首次打开 HTTPS 网页时，浏览器会提示自签名证书，点击「高级 -> 继续前往」即可。")
    print("  按 Ctrl+C 停止服务（会自动同步关闭内嵌 EasyTier）。")
    print("=" * 68 + "\n")


async def _run_server(args: argparse.Namespace) -> None:
    enable_dpi_awareness()
    cfg = AppConfig.load()

    if args.download_easytier:
        download_easytier(progress_cb=print)

    if args.port is not None:
        cfg.port = args.port
    if args.http:
        cfg.use_tls = False
    elif args.https:
        cfg.use_tls = True
    if args.reset_pin or args.pin:
        # Changing the host identity requires a new local opt-in from the GUI.
        cfg.require_approval = True
        cfg.unattended_enabled = False
        cfg.password_public_key = ""
        cfg.trusted_devices = []
        cfg.token_secret = secrets.token_hex(32)
    if args.reset_pin:
        cfg.pin = f"{secrets.randbelow(900000) + 100000}"
    elif args.pin:
        cfg.pin = args.pin.strip()
    if args.fps:
        cfg.video.fps = args.fps
    if args.bitrate:
        cfg.video.bitrate_mbps = args.bitrate
    if args.codec:
        cfg.video.codec = args.codec
    if args.no_easytier:
        cfg.easytier.enabled = False
    if args.et_name:
        cfg.easytier.network_name = args.et_name.strip()
    if args.et_secret:
        cfg.easytier.network_secret = args.et_secret.strip()
    if args.et_peer:
        cfg.easytier.peers = [p.strip() for p in args.et_peer if p.strip()]
    cfg.save()

    server = PureViewServer(
        cfg, manage_easytier=not args.no_easytier, approval_callback=_approve_in_console,
    )
    await server.start()
    _print_banner(server)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        print("\n正在关闭 PureView Remote 服务端与 EasyTier...")
        await server.stop()
        print("已安全退出。")


def main() -> None:
    _enable_windows_ansi()
    parser = argparse.ArgumentParser(description="PureView Remote — 个人专属 2K/4K 高清原画远程控制工具 (EasyTier P2P)")
    parser.add_argument("--port", type=int, default=None, help="服务端口（默认 8443）")
    parser.add_argument("--http", action="store_true", help="使用明文 HTTP/WS（仅限内网调试）")
    parser.add_argument("--https", action="store_true", help="强制开启 HTTPS/WSS（默认已开启）")
    parser.add_argument("--pin", type=str, default=None, help="自定义连接码 (PIN)")
    parser.add_argument("--reset-pin", action="store_true", help="重新随机生成 6 位连接码")
    parser.add_argument("--codec", choices=["h264", "hevc", "av1"], default=None, help="默认编码格式")
    parser.add_argument("--fps", type=int, default=None, help="默认帧率 (30/60/90/120)")
    parser.add_argument("--bitrate", type=int, default=None, help="默认码率 Mbps (4..100)")
    parser.add_argument("--no-easytier", action="store_true", help="本次不启动 EasyTier（仅局域网模式）")
    parser.add_argument("--download-easytier", action="store_true", help="启动前先从官方下载最新 EasyTier 核心")
    parser.add_argument("--et-name", type=str, default=None, help="自定义 EasyTier 网络名称")
    parser.add_argument("--et-secret", type=str, default=None, help="自定义 EasyTier 网络密钥")
    parser.add_argument("--et-peer", action="append", default=None, help="自定义 EasyTier 公共/私有节点（可多次指定）")
    parser.add_argument("--debug", action="store_true", help="打印详细调试日志")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if not args.debug:
        logging.getLogger("websockets").setLevel(logging.WARNING)

    try:
        asyncio.run(_run_server(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
