"""Build the Win64 SDR capture/encoding helper. No NVIDIA SDK or GPU needed to build."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from build_hdr import _vcvars64

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "nv_encode.cpp"
EXE = "nv_encode.exe"
# FFmpeg/nv-codec-headers n12.1.14.0, see nvcodec/LICENSE.txt. Allow a CRLF checkout.
HEADER_HASH = "dbdaa8bcbc2b9325bd24bc68b36170a8432411518040e8d4c8421608cf217425"
FLAGS = (
    "/nologo", "/std:c++17", "/O2", "/MT", "/EHsc", "/utf-8",
    "/DNOMINMAX", "/DUNICODE", "/D_UNICODE", f"/Fe:{EXE}",
    "d3d11.lib", "dxgi.lib", "d3dcompiler.lib", "user32.lib", "winmm.lib",
    "/link", "/MACHINE:X64",
)


def _compile(work: Path) -> None:
    compiler = shutil.which("cl.exe")
    if compiler and os.environ.get("VSCMD_ARG_TGT_ARCH", "x64").lower() in ("x64", "amd64"):
        subprocess.run([compiler, str(SOURCE), *FLAGS], cwd=work, check=True)
        return
    env = dict(os.environ, PV_VCVARS=str(_vcvars64()), PV_SOURCE=str(SOURCE))
    (work / "compile.cmd").write_text(
        '@echo off\ncall "%PV_VCVARS%" || exit /b 1\ncd /d "%~dp0" || exit /b 1\n'
        f'cl.exe "%PV_SOURCE%" {" ".join(FLAGS)}\nexit /b %ERRORLEVEL%\n',
        encoding="ascii",
    )
    subprocess.run(["cmd.exe", "/d", "/v:off", "/c", "compile.cmd"], cwd=work, env=env, check=True)


def build_nvenc(output_dir: Path = ROOT / "build") -> Path:
    """WARP exercises the production color shader, without opening a display or a driver session."""
    header = (ROOT / "nvcodec" / "nvEncodeAPI.h").read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(header).hexdigest() != HEADER_HASH:
        raise RuntimeError("Unexpected nvEncodeAPI.h. Check the pinned header in nvcodec/LICENSE.txt.")
    if sys.platform != "win32":
        raise RuntimeError("Windows x64, Visual Studio 2022 C++ Build Tools and Windows SDK required.")
    output_dir = output_dir.resolve()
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
    print(f"[SUCCESS] NVENC helper built and tested: {build_nvenc()}")
