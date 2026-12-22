"""Build the Win64 NVENC helper without requiring an NVIDIA SDK or GPU."""
import hashlib
from pathlib import Path

from build_native import ROOT, build_helper

# FFmpeg/nv-codec-headers n12.1.14.0, see nvcodec/LICENSE.txt. Allow a CRLF checkout.
HEADER_HASH = "dbdaa8bcbc2b9325bd24bc68b36170a8432411518040e8d4c8421608cf217425"


def build_nvenc(output_dir: Path = ROOT / "build") -> Path:
    """WARP exercises the production color shader, without opening a display or a driver session."""
    header = (ROOT / "nvcodec" / "nvEncodeAPI.h").read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(header).hexdigest() != HEADER_HASH:
        raise RuntimeError("Unexpected nvEncodeAPI.h. Check the pinned header in nvcodec/LICENSE.txt.")
    return build_helper(ROOT / "nv_encode.cpp", "winmm.lib", output_dir)


if __name__ == "__main__":
    print(f"[SUCCESS] NVENC helper built and tested: {build_nvenc()}")
