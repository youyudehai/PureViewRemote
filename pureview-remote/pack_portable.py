"""Package only a freshly built, dual-role Windows EXE and usage instructions."""

from __future__ import annotations

import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

from build_exe import DIST_DIR, build_single_exe
from version_info import PRODUCT_NAME, VERSION

ZIP_NAME = "PureView-Remote-双端便携包.zip"
USAGE = f"""{PRODUCT_NAME} v{VERSION} · Windows 64 位

1. 在需要更新的电脑上解压并打开 PureViewRemote.exe。便携包不含配对信息，
   替换 EXE 会沿用本机配置。仅在可信局域网或加密的 EasyTier 通道内使用。
2. 控制端输入设备码和授权码。被控端核对请求后选「允许本次连接」，或先断开其他连接，
   选「允许并长期授权」。该设备再用有效授权码登录可免确认。可在「长期授权」逐台撤销。
3. 无人值守请先断开所有远程连接，在被控端本机点「设置连接密码」并保存。
   控制端选「连接密码」登录。更改密码会重置授权码、二维码和长期授权。
   v1.2、v1.3 主动开启的随机码直连保持有效，直到关闭或改用密码。
4. 主窗口点 × 进入托盘，双击图标恢复，右键可暂停服务或退出。重启电脑后需重新打开程序。
5. HDR 默认只检测并提示。画面发白时点「开启 HDR → SDR」，按 F8 查看实际转换状态。
6. 两端默认扩展 IPv4 / IPv6 直连尝试，可在「节点设置」关闭。受限时保留中继。
   两端可添加相同的可信中继。同跳数中继优先低延迟，上海试用节点不保证带宽。
7. 仅在私人电脑上使用「记住密码」。成功后，点最近连接的「连接」即可重连。
   密码由当前 Windows 用户的 DPAPI 加密。点垃圾桶可移除记录和凭据。
8. 关闭远程画面会断开连接。右上角可切换明暗模式，F8 设置面板跟随本机主题。
9. 点击「节点设置 → 节点测速」查看各入口的 RTT 和心跳丢包率。实际出站中继见远控标题栏。
10. 跨网时按 F8 → 连接线路，选择中继后点「切换线路」。默认自动选择，本次会话可随时切回。
    上海电信为试用公共节点，需先在被控端启用。两端均需 v1.5.2 或以上版本。
11. 要自动避开卡顿中继，请在两端保存两个不同的中继节点，再连接并保持 F8 自动模式。
    控制端根据实际画面、补传、心跳丢包率和延迟评估备用节点。切换瞬间可能短暂停帧。
12. 「我的设备 → 账号同步」使用同一私人 OneDrive 自动同步设备码和名称，无需密钥。
    列表依赖账号和目录权限保护，请勿共享。旧版加密列表可在原电脑确认「转为账号同步」。
13. 「密钥同步」使用双方可读写的共享文件夹或同步目录，无需微软账号。首台创建密钥，
    其他电脑用同一密钥加入。两种同步方式都不授予远控权限，无人值守请预先设置连接密码。
14. 主页可直接连接同步的其他电脑。默认「被控端原画」，可选择「适配控制端」或用 F8
    临时切换串流尺寸。不会切换 Windows 显示模式，多人同时观看会共用画质。
15. 安卓控制端请从 GitHub Releases 下载最新版 APK，在电脑端点「扫码」。
    手机流量选择「手机流量 · 内置组网」，扫码后输入连接密码或授权码。
16. Windows 和安卓独立更新。点主窗口顶部「检查更新 → 下载并重启」。
    空闲时校验通过后自动替换 EXE 并重启 PureView，保留设置。远控或传文件时会等待，
    请在结束会话后点「更新待确认 → 确认重启」。

从源码重新构建时，请准备带 Tcl/Tk 的 Windows Python 3.12 x64 和 MSVC x64、Windows SDK，
运行 python -m pip install -r requirements-build.txt，再运行 python pack_portable.py。
"""


def build_portable_zip(output_path: Path | None = None) -> Path:
    """Keep private per-machine data and previous build artifacts out of the ZIP."""
    exe = build_single_exe()
    out = output_path or (DIST_DIR / ZIP_NAME)
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent) as tmp:
        archive = Path(tmp) / ZIP_NAME
        # PyInstaller already compresses the executable.
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.write(exe, "PureView-Remote/PureViewRemote.exe")
            zf.writestr("PureView-Remote/使用说明.txt", USAGE.encode("utf-8-sig"))
        archive.replace(out)
    print(f"已生成双端便携包 {out} ({out.stat().st_size / 1024**2:.1f} MiB)")
    return out


if __name__ == "__main__":
    build_portable_zip()
