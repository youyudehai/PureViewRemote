"""Build a single standalone PureViewRemote.exe containing GUI, FFmpeg NVENC, EasyTier v2.6.4, and Web UI."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import imageio_ffmpeg

ROOT = Path(__file__).resolve().parent
BUILD_DIR = ROOT / "build"
STAGE_DIR = BUILD_DIR / "stage"
DIST_DIR = ROOT / "dist"


def build_single_exe() -> Path:
    ffmpeg_src = Path(imageio_ffmpeg.get_ffmpeg_exe())
    if not ffmpeg_src.is_file():
        raise FileNotFoundError(f"FFmpeg binary not found: {ffmpeg_src}")

    et_dir = ROOT / "bin" / "easytier"
    for req_file in ("easytier-core.exe", "easytier-cli.exe", "wintun.dll"):
        if not (et_dir / req_file).is_file():
            raise FileNotFoundError(f"EasyTier binary missing: {et_dir / req_file}")

    # Stage ffmpeg as `ffmpeg.exe` so paths.get_ffmpeg_exe() finds _MEIPASS/bin/ffmpeg/ffmpeg.exe directly
    ffmpeg_stage_dir = STAGE_DIR / "ffmpeg"
    ffmpeg_stage_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg_dst = ffmpeg_stage_dir / "ffmpeg.exe"
    if not ffmpeg_dst.is_file() or ffmpeg_dst.stat().st_size != ffmpeg_src.stat().st_size:
        shutil.copy2(ffmpeg_src, ffmpeg_dst)

    # Locate SDL2.dll from pysdl2-dll to bundle cleanly into bin/sdl2
    import sdl2dll
    sdl2_dll = Path(sdl2dll.get_dllpath()) / "SDL2.dll"
    if not sdl2_dll.is_file():
        raise FileNotFoundError(f"SDL2.dll not found at {sdl2_dll}")

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name", "PureViewRemote",
        "--icon", str(ROOT / "web" / "icon.ico"),
        "--distpath", str(DIST_DIR),
        "--workpath", str(BUILD_DIR / "pyinstaller"),
        "--specpath", str(BUILD_DIR),
        # Bundled web UI assets
        "--add-data", f"{ROOT / 'web'};web",
        # Bundled EasyTier v2.6.4 core
        "--add-binary", f"{et_dir / 'easytier-core.exe'};bin/easytier",
        "--add-binary", f"{et_dir / 'easytier-cli.exe'};bin/easytier",
        "--add-binary", f"{et_dir / 'wintun.dll'};bin/easytier",
        "--add-data", f"{et_dir / 'version.txt'};bin/easytier",
        # Bundled FFmpeg NVENC binary (only once!) + SDL2 native GPU renderer DLL
        "--add-binary", f"{ffmpeg_dst};bin/ffmpeg",
        "--add-binary", f"{sdl2_dll};bin/sdl2",
        # Native viewer + PyAV + websockets + Pillow Tkinter
        "--collect-all", "av",
        "--collect-submodules", "sdl2",
        "--collect-submodules", "websockets",
        "--hidden-import", "native_viewer",
        "--hidden-import", "PIL._tkinter_finder",
        # Exclude unrelated heavy packages (zero cryptography / _rust.pyd dependency!)
        "--exclude-module", "cryptography",
        "--exclude-module", "imageio_ffmpeg",
        "--exclude-module", "sdl2dll",
        "--exclude-module", "google",
        "--exclude-module", "pydantic",
        "--exclude-module", "pydantic_core",
        "--exclude-module", "httpx2",
        "--exclude-module", "httpcore2",
        "--exclude-module", "anyio",
        "--exclude-module", "pytest",
        str(ROOT / "gui_app.py"),
    ]

    packet_dll = et_dir / "Packet.dll"
    if packet_dll.is_file():
        cmd.insert(-1, "--add-binary")
        cmd.insert(-1, f"{packet_dll};bin/easytier")

    print("Running PyInstaller to build single-file PureViewRemote.exe...")
    subprocess.run(cmd, cwd=str(ROOT), check=True)

    exe_path = DIST_DIR / "PureViewRemote.exe"
    if not exe_path.is_file():
        raise RuntimeError("Build finished but PureViewRemote.exe was not found!")
    size_mb = exe_path.stat().st_size / (1024 * 1024)
    print(f"\n[SUCCESS] Single-file EXE built: {exe_path} ({size_mb:.1f} MB)")
    return exe_path


if __name__ == "__main__":
    build_single_exe()
