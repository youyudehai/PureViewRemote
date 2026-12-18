"""Package only a freshly built, dual-role Windows EXE and usage instructions."""

from __future__ import annotations

import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

from build_exe import DIST_DIR, build_single_exe

ZIP_NAME = "PureView-Remote-双端便携包.zip"
USAGE = """PureView Remote · Windows 64 位

1. 在两台受信任的电脑上分别解压，打开 PureViewRemote.exe。
2. 两端默认都会启动被控服务。仅用于控制对方的电脑可以点击左侧的「暂停服务」。
3. 默认连接需被控电脑本机确认。通过私密渠道传递设备码与授权码，
   在控制端右侧输入后连接。请勿公开发布授权码、令牌或设置文件。
4. 主窗口点 × 进入托盘，双击图标恢复，右键可暂停服务或退出。
5. 请在能现场操作被控电脑时升级。需无人值守时，断开远程连接后在被控端本机勾选
   「无人值守」并确认，用新生成的 16 位授权码重新配对。仅在可信网络或 EasyTier 内使用。
6. 便携包不含配对信息。程序会使用每台电脑各自的本地配置。

若远程画面发白，按 F8 点击「开启 HDR → SDR」。默认关闭，最后一个观看端断开后重置。

从源码重新构建时，请准备带 Tcl/Tk 的 64 位 Windows Python 和 MSVC x64、Windows SDK，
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
