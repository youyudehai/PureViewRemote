"""Build and test the Win64 HDR helper for a source checkout."""
from pathlib import Path

from build_native import ROOT, build_helper


def build_hdr(output_dir: Path = ROOT / "build") -> Path:
    return build_helper(ROOT / "hdr_capture.cpp", "gdi32.lib", output_dir)


if __name__ == "__main__":
    print(f"[SUCCESS] HDR helper built and tested: {build_hdr()}")
