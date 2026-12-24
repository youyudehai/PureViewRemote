"""Exercise the updater's real Windows handle handoff with disposable files on CI."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from unittest.mock import patch

from PyInstaller.archive.readers import CArchiveReader

import app_upgrade
from version_info import VERSION


def main():
    source = Path(__file__).resolve().parents[1] / "dist" / "PureViewRemote.exe"
    archive = CArchiveReader(str(source))
    entry, = (k for k in archive.toc if k.replace("\\", "/") == "bin/update/pv_apply.exe")
    helper = archive.extract(entry)
    with tempfile.TemporaryDirectory(prefix="PureView Update ") as tmp:
        root = Path(tmp).resolve()
        target = root / "便携 PureView (1).exe"
        stage = root / ".pv-update-0123456789abcdef01234567"
        stage.mkdir()
        shutil.copyfile(source, stage / "package.bin")
        app_upgrade._check_product(stage / "package.bin", "v" + VERSION)
        (stage / "package.bin").rename(target)
        (stage / "pv_apply.exe").write_bytes(helper)
        # A tiny stand-in for the next version only signals startup and exits.
        (stage / "package.bin").write_bytes(helper)
        env = dict(os.environ, APPDATA=tmp)
        config = root / "PureViewRemote" / "user-settings.txt"
        config.parent.mkdir()
        config.write_bytes(b"keep")
        with subprocess.Popen([str(target), "--self-test"], cwd=root, env=env) as current:
            # Pass a real handle to this temporary copy instead of the test runner.
            with patch.object(app_upgrade.os, "getpid", return_value=current.pid):
                updater = app_upgrade._handoff(stage, hashlib.sha256(helper).hexdigest())
            assert current.wait(timeout=55) == 0
            assert updater.wait(timeout=25) == 0
        assert (stage / "started").is_file()
        assert not (stage / "previous.exe").exists()
        assert target.read_bytes() == helper
        assert config.read_bytes() == b"keep"
        print("Verified packaged version, updater handle, replacement, restart and user data")


if __name__ == "__main__":
    main()
