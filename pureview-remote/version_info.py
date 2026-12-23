"""Shared product identity for the app, portable package and Windows resources."""

PRODUCT_NAME = "PureView Remote"
VERSION = "2.8.6"
# Public identifier for the desktop and Android OAuth clients. No app secret.
MICROSOFT_CLIENT_ID = "ab64d775-7820-4051-ab0b-bf7dfb721a63"

# The Windows fixed version always contains four unsigned 16-bit components.
_PARTS = tuple(map(int, VERSION.split(".")))
if not 2 <= len(_PARTS) <= 4 or any(not 0 <= part <= 65535 for part in _PARTS):
    raise ValueError("Invalid Windows product version")
FILE_VERSION = _PARTS + (0,) * (4 - len(_PARTS))
