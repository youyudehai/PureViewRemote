"""Build and test the Win64 HDR helper with MSVC and the Windows SDK.

Run python build_hdr.py for a source checkout. Only the build machine needs
Visual Studio or Build Tools with the C++ desktop workload.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "hdr_capture.cpp"
EXE = "hdr_capture.exe"
FLAGS = (
    "/nologo", "/std:c++17", "/O2", "/MT", "/EHsc", "/utf-8",
    "/DNOMINMAX", "/DUNICODE", "/D_UNICODE", f"/Fe:{EXE}",
    "d3d11.lib", "dxgi.lib", "d3dcompiler.lib", "user32.lib", "gdi32.lib",
    "/link", "/MACHINE:X64",
)
PREREQUISITE = (
    "构建 HDR 组件需要 Visual Studio 2022 或 Build Tools 的“使用 C++ 的桌面开发”"
    "工作负载（MSVC x64 和 Windows SDK）。也可以在 x64 开发人员命令提示符中构建。"
)


def _vcvars64() -> Path:
    base = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
    vswhere = base / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    if not vswhere.is_file():
        raise RuntimeError(PREREQUISITE)
    install = subprocess.check_output(
        [str(vswhere), "-latest", "-products", "*", "-requires",
         "Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "-property", "installationPath", "-utf8"],
        encoding="utf-8-sig",
    ).strip()
    vcvars = Path(install) / "VC" / "Auxiliary" / "Build" / "vcvars64.bat"
    if not install or not vcvars.is_file():
        raise RuntimeError(PREREQUISITE)
    return vcvars


def _compile(work: Path) -> None:
    compiler = shutil.which("cl.exe")
    if compiler and os.environ.get("VSCMD_ARG_TGT_ARCH", "x64").lower() in ("x64", "amd64"):
        subprocess.run([compiler, str(SOURCE), *FLAGS], cwd=work, check=True)
        return

    # Keep vcvars and cl in the same shell. The batch file is ASCII even when
    # the checkout path contains non-ASCII characters or shell metacharacters.
    env = dict(os.environ, HDR_VCVARS=str(_vcvars64()), HDR_SOURCE=str(SOURCE))
    (work / "compile.cmd").write_text(
        '@echo off\ncall "%HDR_VCVARS%" || exit /b 1\ncd /d "%~dp0" || exit /b 1\n'
        f'cl.exe "%HDR_SOURCE%" {" ".join(FLAGS)}\nexit /b %ERRORLEVEL%\n',
        encoding="ascii",
    )
    subprocess.run(["cmd.exe", "/d", "/v:off", "/c", "compile.cmd"], cwd=work, env=env, check=True)


def build_hdr(output_dir: Path = ROOT / "build") -> Path:
    """Publish only a freshly compiled helper that passed its WARP self-test."""
    if sys.platform != "win32":
        raise RuntimeError(PREREQUISITE)
    if not SOURCE.is_file():
        raise FileNotFoundError(SOURCE)
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / EXE
    with TemporaryDirectory(dir=output_dir) as tmp:
        work = Path(tmp)
        _compile(work)
        binary = work / EXE
        subprocess.run([str(binary), "--self-test"], cwd=work, check=True, timeout=60)
        binary.replace(target)
    return target


if __name__ == "__main__":
    print(f"[SUCCESS] HDR helper built and tested: {build_hdr()}")
