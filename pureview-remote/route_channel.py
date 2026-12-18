"""Notify the native viewer of a route switch without disturbing its UDP session."""
from __future__ import annotations

import mmap
import os
import re
import secrets
from typing import Callable


class RouteChannel:
    """One byte per Windows session. Contains no endpoint or login data."""

    def __init__(self) -> None:
        self.name = ""
        self._mapping = None
        if os.name == "nt":
            name = "PureViewRoute-" + secrets.token_hex(16)
            try:
                self._mapping = mmap.mmap(-1, 1, tagname=name)
                self.name = name
            except OSError:
                pass  # The original --relay argument still works.

    def publish(self, mode: str) -> None:
        if self._mapping is not None:
            self._mapping[0] = {"direct": 1, "relay": 2}.get(mode, 0)

    def close(self) -> None:
        if self._mapping is not None:
            self._mapping.close()
            self._mapping = None
        self.name = ""


def open_reader(name: str) -> Callable[[], str]:
    if os.name == "nt" and re.fullmatch(r"PureViewRoute-[a-f0-9]{32}", name):
        try:
            mapping = mmap.mmap(-1, 1, tagname=name, access=mmap.ACCESS_READ)
            return lambda: {1: "direct", 2: "relay"}.get(mapping[0], "")
        except OSError:
            pass
    return lambda: ""
