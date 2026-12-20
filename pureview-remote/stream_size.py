"""Choose video encoder dimensions independently of the Windows desktop."""

RESOLUTION_MODES = ("remote", "controller")
NATIVE = (0, 0)  # The encoder resolves this to the selected source monitor.


def stream_size(mode: str, monitors: list[dict], monitor_index: int,
                controller_size: tuple[int, int]) -> tuple[int, int]:
    """Fit within the controller's physical pixels without stretching or upscaling."""
    if (mode != "controller" or type(monitor_index) is not int
            or not monitors or not 0 <= monitor_index < len(monitors)):
        return NATIVE
    source = monitors[monitor_index]
    if not isinstance(source, dict):
        return NATIVE
    w, h = source.get("width"), source.get("height")
    cw, ch = controller_size
    if any(type(n) is not int or n <= 0 for n in (w, h, cw, ch)):
        return NATIVE
    if w <= cw and h <= ch:
        return NATIVE

    # Respect VideoConfig and YUV 4:2:0 limits. Round the short edge to the
    # nearest even pixel, so non-16:9 displays retain their aspect ratio.
    cw, ch = min(cw, 7680) & ~1, min(ch, 4320) & ~1
    if cw * h <= ch * w:
        ch = 2 * ((cw * h + w) // (2 * w))
    else:
        cw = 2 * ((ch * w + h) // (2 * h))
    if cw < 320 or ch < 240:
        return NATIVE
    return cw, ch
