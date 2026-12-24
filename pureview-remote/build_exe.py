"""Build the standalone Windows GUI from this checkout and local dependencies."""

from __future__ import annotations

import shutil
import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

from build_hdr import build_hdr
from build_native import build_helper
from build_nvenc import build_nvenc
from version_info import FILE_VERSION, PRODUCT_NAME, VERSION

ROOT = Path(__file__).resolve().parent
BUILD_DIR = ROOT / "build"
DIST_DIR = ROOT / "dist"
EXE_NAME = "PureViewRemote"
WEB_FILES = ("index.html", "app.js", "auth.js", "audio-worklet.js", "styles.css", "manifest.json", "icon.ico", "icon.svg")
ET_BINARIES = ("easytier-core.exe", "easytier-cli.exe", "wintun.dll")


def _write_version_file(stage: Path) -> Path:
    """Write PyInstaller's Windows VERSIONINFO input inside this build's temporary directory."""
    path = stage / "exe-version.txt"
    file_version = ".".join(map(str, FILE_VERSION))
    # Windows uses the project name for the display identity. No legal entity
    # or rights holder is asserted. 0409/04B0 is English with Unicode strings.
    path.write_text(f"""VSVersionInfo(
    ffi=FixedFileInfo(filevers={FILE_VERSION!r}, prodvers={FILE_VERSION!r}),
    kids=[
        StringFileInfo([StringTable('040904B0', [
            StringStruct('CompanyName', {PRODUCT_NAME!r}),
            StringStruct('FileDescription', {PRODUCT_NAME!r}),
            StringStruct('FileVersion', {file_version!r}),
            StringStruct('InternalName', {EXE_NAME!r}),
            StringStruct('OriginalFilename', {EXE_NAME + '.exe'!r}),
            StringStruct('ProductName', {PRODUCT_NAME!r}),
            StringStruct('ProductVersion', {VERSION!r}),
        ])]),
        VarFileInfo([VarStruct('Translation', [0x0409, 1200])]),
    ],
)
""", encoding="utf-8")
    return path


def _build_command(stage: Path, sdl2_dll: Path) -> list[str]:
    """Use an explicit asset list. Private config, keys and extra web files stay local."""
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed", "--noupx",
        "--name", EXE_NAME,
        "--version-file", str(_write_version_file(stage)),
        "--icon", str(ROOT / "web" / "icon.ico"),
        "--distpath", str(stage),
        "--workpath", str(stage / "pyinstaller"),
        "--specpath", str(stage),
        # The pinned hooks collect PyAV DLLs and websockets lazy imports.
        "--hidden-import", "PIL._tkinter_finder",
        "--exclude-module", "sdl2.test",
        "--exclude-module", "pytest",
        # These two libraries' native files are staged explicitly below.
        "--exclude-module", "imageio_ffmpeg",
        "--exclude-module", "sdl2dll",
    ]

    def add(path: Path, dest: str, *, binary: bool = False) -> None:
        if not path.is_file():
            raise FileNotFoundError(f"Missing build input: {path}")
        cmd.extend(["--add-binary" if binary else "--add-data", f"{path}:{dest}"])

    for name in WEB_FILES:
        add(ROOT / "web" / name, "web")
    et_dir = ROOT / "bin" / "easytier"
    add(et_dir / "version.txt", "bin/easytier")
    for name in ET_BINARIES:
        add(et_dir / name, "bin/easytier", binary=True)
    if (et_dir / "Packet.dll").is_file():
        add(et_dir / "Packet.dll", "bin/easytier", binary=True)
    add(stage / "ffmpeg.exe", "bin/ffmpeg", binary=True)
    add(stage / "hdr_capture.exe", "bin/hdr", binary=True)
    add(stage / "nv_encode.exe", "bin/nvenc", binary=True)
    add(stage / "pv_apply.exe", "bin/update", binary=True)
    add(ROOT / "nvcodec" / "LICENSE.txt", "bin/nvenc")
    add(sdl2_dll, "bin/sdl2", binary=True)
    cmd.append(str(ROOT / "gui_app.py"))
    return cmd


def _check_requested_privileges(path: Path) -> None:
    """Reject a build that requests elevation or access to higher-integrity UI."""
    import xml.etree.ElementTree as ET
    import pefile

    with pefile.PE(str(path), fast_load=True) as pe:
        pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_RESOURCE"]])
        manifests = [lang.data.struct for kind in pe.DIRECTORY_ENTRY_RESOURCE.entries
                     if kind.id == pefile.RESOURCE_TYPE["RT_MANIFEST"]
                     for resource in kind.directory.entries if resource.id == 1
                     for lang in resource.directory.entries]
        if not manifests:
            raise RuntimeError("Missing Windows execution manifest")
        for entry in manifests:
            root = ET.fromstring(pe.get_data(entry.OffsetToData, entry.Size).rstrip(b"\0"))
            levels = root.findall(".//{*}requestedExecutionLevel")
            if (len(levels) != 1 or levels[0].get("level") != "asInvoker"
                    or levels[0].get("uiAccess") != "false"):
                raise RuntimeError("PureView Remote must run asInvoker with uiAccess=false")
    print("[SUCCESS] Windows execution level verified: asInvoker, uiAccess=false")


def build_single_exe() -> Path:
    if sys.platform != "win32" or sys.maxsize <= 2**32:
        raise RuntimeError("请在 64 位 Windows 中使用 64 位 Python 构建 EXE。")
    required = ("PyInstaller", "tkinter", "PIL", "requests", "msal", "jwt", "certifi", "av", "websockets", "sdl2", "sdl2dll", "imageio_ffmpeg")
    missing = [name for name in required if find_spec(name) is None]
    if missing:
        raise RuntimeError(
            f"缺少模块 {', '.join(missing)}。请安装带 Tcl/Tk 的 Python，"
            "并在项目目录运行 python -m pip install -r requirements-build.txt"
        )

    import imageio_ffmpeg
    import sdl2dll

    ffmpeg_src = Path(imageio_ffmpeg.get_ffmpeg_exe())
    if not ffmpeg_src.is_file():
        raise FileNotFoundError(f"FFmpeg binary not found: {ffmpeg_src}")
    sdl2_dll = Path(sdl2dll.get_dllpath()) / "SDL2.dll"

    # Never reuse last build's FFmpeg, .spec, or EXE, even after a failed build.
    BUILD_DIR.mkdir(exist_ok=True)
    DIST_DIR.mkdir(exist_ok=True)
    exe_path = DIST_DIR / f"{EXE_NAME}.exe"
    with TemporaryDirectory(dir=BUILD_DIR) as tmp:
        stage = Path(tmp)
        build_hdr(stage)
        build_nvenc(stage)
        build_helper(ROOT / "pv_apply.cpp", "bcrypt.lib", stage)
        print("[SUCCESS] Updater verified digest rejection, replacement, restart and rollback")
        shutil.copyfile(ffmpeg_src, stage / "ffmpeg.exe")
        subprocess.run(_build_command(stage, sdl2_dll), cwd=ROOT, check=True)
        _check_requested_privileges(stage / exe_path.name)
        from app_upgrade import _check_product
        _check_product(stage / exe_path.name, "v" + VERSION)
        (stage / exe_path.name).replace(exe_path)

    size_mb = exe_path.stat().st_size / (1024 * 1024)
    print(f"[SUCCESS] Single-file EXE built: {exe_path} ({size_mb:.1f} MiB)")
    return exe_path


if __name__ == "__main__":
    build_single_exe()
