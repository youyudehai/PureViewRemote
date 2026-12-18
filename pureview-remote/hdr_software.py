"""Optional FFmpeg-only scRGB to SDR conversion for systems without the GPU mapper."""

from __future__ import annotations

import math


def software_hdr_args(
    source: str, width: int, height: int, use_444: bool, white_nits: float,
) -> list[str]:
    """Map a software RGBAF16 source to limited-range BT.709 before encoding.

    FFmpeg 9's ordinary packed-half to planar-float conversion clips scRGB
    above 1.0. A rawvideo loopback with the RGBA64LE FourCC (RBA@) preserves
    the bits so lutrgb can index a table with the original half-float words.
    The null muxer writes no bytes to the subsequent MP4 output.
    """
    if not math.isfinite(white_nits) or not 40 <= white_nits <= 10000:
        white_nits = 203.0

    # Decode positive IEEE binary16 (including subnormals). Map negative
    # samples and nonfinite values to black. scRGB 1.0 represents 80 nits.
    linear = (
        "if(gte(val,31744),0,if(lt(val,1024),val/16777216,"
        "(1+mod(val,1024)/1024)*pow(2,floor(val/1024)-15)))"
    )
    # FFmpeg evaluates this once per LUT entry. The CPU path uses the GPU
    # shoulder and BT.709 transfer per channel, without a per-pixel peak pass.
    expression = (
        f"st(0,{linear}*{80.0 / white_nits:.12g});"
        "st(1,max(ld(0)-0.60,0));"
        "st(2,min(ld(0),0.60)+ld(1)/(1+ld(1)/0.40));"
        "65535*if(lt(ld(2),0.018),4.5*ld(2),1.099*pow(ld(2),0.45)-0.099)"
    )
    lut = ":".join(f"{channel}='{expression}'" for channel in "rgb")
    pixel_format = "yuv444p" if use_444 else "yuv420p"
    # fast_bilinear may subsample the input even for full-chroma output.
    scaler = "bilinear" if use_444 else "fast_bilinear"
    mapping = (
        f"[dec:0]format=rgba64le,lutrgb={lut}:a=65535,"
        "setparams=color_trc=bt709:color_primaries=bt709:colorspace=gbr:range=full,"
        f"scale={width}:{height}:flags={scaler}:out_color_matrix=bt709:out_range=tv,"
        f"format={pixel_format},setsar=1[sdr]"
    )
    return [
        "-filter_complex", f"{source}[scrgb]", "-map", "[scrgb]",
        "-c:v", "rawvideo", "-threads:v", "1", "-pix_fmt", "+rgbaf16le",
        "-tag:v", "RBA@", "-f", "null", "-",
        "-dec", "0:0", "-filter_complex", mapping, "-map", "[sdr]",
    ]
