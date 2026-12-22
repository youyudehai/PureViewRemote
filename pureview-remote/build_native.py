"""Build Win64 capture helpers with MSVC and verify each binary on WARP."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent
PREREQUISITE = (
    "构建原生视频组件需要 Visual Studio 2022 或 Build Tools 的“使用 C++ 的桌面开发”"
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


def _compile(work: Path, source: Path, flags: tuple[str, ...]) -> None:
    compiler = shutil.which("cl.exe")
    if compiler and os.environ.get("VSCMD_ARG_TGT_ARCH", "x64").lower() in ("x64", "amd64"):
        subprocess.run([compiler, str(source), *flags], cwd=work, check=True)
        return

    # Keep vcvars and cl in the same shell. The batch file is ASCII even when
    # the checkout path contains non-ASCII characters or shell metacharacters.
    env = dict(os.environ, PV_VCVARS=str(_vcvars64()), PV_SOURCE=str(source))
    (work / "compile.cmd").write_text(
        '@echo off\ncall "%PV_VCVARS%" || exit /b 1\ncd /d "%~dp0" || exit /b 1\n'
        f'cl.exe "%PV_SOURCE%" {" ".join(flags)}\nexit /b %ERRORLEVEL%\n',
        encoding="ascii",
    )
    subprocess.run(["cmd.exe", "/d", "/v:off", "/c", "compile.cmd"], cwd=work, env=env, check=True)


def build_helper(source: Path, extra_lib: str, output_dir: Path) -> Path:
    """Publish only a freshly compiled helper that passed its WARP self-test."""
    if sys.platform != "win32":
        raise RuntimeError(PREREQUISITE)
    if not source.is_file():
        raise FileNotFoundError(source)
    exe = source.with_suffix(".exe").name
    flags = (
        "/nologo", "/std:c++17", "/O2", "/MT", "/EHsc", "/utf-8",
        "/DNOMINMAX", "/DUNICODE", "/D_UNICODE", f"/Fe:{exe}",
        "d3d11.lib", "dxgi.lib", "d3dcompiler.lib", "user32.lib", extra_lib,
        "/link", "/MACHINE:X64",
    )
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / exe
    with TemporaryDirectory(dir=output_dir) as tmp:
        work = Path(tmp)
        _compile(work, source, flags)
        binary = work / exe
        subprocess.run([str(binary), "--self-test"], cwd=work, check=True, timeout=60)
        binary.replace(target)
    return target
