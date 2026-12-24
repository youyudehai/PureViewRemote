"""Package the tested EXE for the current Windows user using Inno Setup 6.3+."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from version_info import FILE_VERSION, VERSION

ROOT = Path(__file__).resolve().parent
EXE = ROOT / "dist" / "PureViewRemote.exe"
SETUP = ROOT / "dist" / "PureViewRemote-Setup.exe"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\PureViewRemote_is1"


def _compiler() -> Path:
    for env in ("ProgramFiles(x86)", "ProgramFiles"):
        if root := os.environ.get(env):
            path = Path(root) / "Inno Setup 6" / "ISCC.exe"
            if path.is_file():
                return path
    if compiler := shutil.which("ISCC.exe"):
        return Path(compiler)
    raise FileNotFoundError("Install Inno Setup 6.3 or later to build the Windows installer.")


def _compile_command(compiler: Path, output: Path) -> list[str]:
    return [str(compiler), "/Q", f"/DReleaseVersion={VERSION}",
            "/DFixedVersion=" + ".".join(map(str, FILE_VERSION)),
            f"/O{output}", str(ROOT / "installer.iss")]


def _verify_version(path: Path) -> None:
    import pefile

    with pefile.PE(str(path), fast_load=True) as pe:
        pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_RESOURCE"]])
        info = pe.VS_FIXEDFILEINFO[0]
        for hi, lo in ((info.FileVersionMS, info.FileVersionLS), (info.ProductVersionMS, info.ProductVersionLS)):
            if (hi >> 16, hi & 65535, lo >> 16, lo & 65535) != FILE_VERSION:
                raise ValueError(f"{path.name} does not match {VERSION}")


def _registration():
    import winreg

    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY)
    except FileNotFoundError:
        return None
    with key:
        return (Path(winreg.QueryValueEx(key, "InstallLocation")[0]),
                winreg.QueryValueEx(key, "DisplayVersion")[0])


def _digest(path: Path) -> bytes:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def _smoke_test(setup: Path, target: Path) -> None:
    # Only run on the disposable Windows CI runner. Don't overwrite a real
    # installation or create Start Menu / Desktop entries during the test.
    if target.exists() or _registration() is not None:
        raise RuntimeError("Installer test requires a clean runner")
    silent = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]
    uninstall = target / "unins000.exe"
    installed = target / EXE.name
    marker = target / "keep-user-file.txt"
    try:
        subprocess.run([str(setup), *silent, "/SP-", "/NOICONS", "/MERGETASKS=!desktopicon",
                        f"/DIR={target}"], cwd=setup.parent, check=True, timeout=90)
        if _registration() != (target, VERSION) or not uninstall.is_file():
            raise RuntimeError("Unexpected per-user uninstall registration")
        if _digest(installed) != _digest(EXE):
            raise RuntimeError("Setup payload does not match the tested EXE")
        marker.write_text("keep", encoding="ascii")
    finally:
        if uninstall.is_file():
            subprocess.run([str(uninstall), *silent], cwd=setup.parent, check=True, timeout=90)
    deadline = time.monotonic() + 15
    while (installed.exists() or uninstall.exists() or _registration() is not None) and time.monotonic() < deadline:
        time.sleep(0.2)
    if installed.exists() or uninstall.exists() or _registration() is not None or marker.read_bytes() != b"keep":
        raise RuntimeError("Uninstall did not remove only the installed files and registration")
    print("[SUCCESS] Verified per-user install, EXE digest, registration, uninstall and user-file retention")


def build_installer() -> Path:
    if sys.platform != "win32" or sys.maxsize <= 2**32:
        raise RuntimeError("Build on Windows using 64-bit Python")
    _verify_version(EXE)
    with TemporaryDirectory(prefix="PureView setup ", dir=SETUP.parent) as tmp:
        stage = Path(tmp)
        subprocess.run(_compile_command(_compiler(), stage), cwd=ROOT, check=True, timeout=180)
        setup = stage / SETUP.name
        _verify_version(setup)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            _smoke_test(setup, stage / "Test Install")
        setup.replace(SETUP)
    print(f"[SUCCESS] Windows installer built: {SETUP}")
    return SETUP


if __name__ == "__main__":
    build_installer()
