"""Share the current route and verified public relay label with the native viewer."""
from __future__ import annotations

import mmap
import os
import re
import secrets

from link_route import _endpoint
from node_metrics import relay_name


_LABEL_BYTES = 96
_SLOT_SIZE = 1 + _LABEL_BYTES
_SIZE = 1 + 2 * _SLOT_SIZE


def _safe_label(label: str) -> str:
    """Only a canonical endpoint and optional built-in caption may reach the title."""
    if not isinstance(label, str) or not label or len(label) > _LABEL_BYTES:
        return ""
    prefix, space, endpoint = label.rpartition(" ")
    if not endpoint or _endpoint("tcp://" + endpoint) != endpoint:
        return ""
    if space and (not prefix or prefix != relay_name(endpoint)):
        return ""
    return label if len(label.encode("utf-8")) <= _LABEL_BYTES else ""


def _offset(version: int) -> int:
    return 1 + (version & 1) * _SLOT_SIZE


class RouteChannel:
    """Single writer. Fill the inactive slot before publishing its one-byte version."""

    def __init__(self) -> None:
        self.name = ""
        self._mapping = None
        if os.name == "nt":
            name = "PureViewRoute-" + secrets.token_hex(16)
            try:
                self._mapping = mmap.mmap(-1, _SIZE, tagname=name)
                self.name = name
            except OSError:
                pass  # The original --relay argument still works.

    def publish(self, mode: str, relay_label: str = "") -> None:
        if self._mapping is None:
            return
        code = {"direct": 1, "relay": 2}.get(mode, 0)
        label = _safe_label(relay_label).encode("utf-8") if code == 2 else b""
        version = (self._mapping[0] + 1) & 0xff
        start = _offset(version)
        self._mapping[start:start + _SLOT_SIZE] = bytes([code]) + label.ljust(_LABEL_BYTES, b"\0")
        self._mapping[0] = version

    def close(self) -> None:
        if self._mapping is not None:
            self._mapping.close()
            self._mapping = None
        self.name = ""


class RouteReader:
    def __init__(self, mapping: mmap.mmap | None = None) -> None:
        self._mapping = mapping

    def snapshot(self) -> tuple[str, str]:
        mapping = self._mapping
        if mapping is None:
            return "", ""
        for _ in range(3):
            version = mapping[0]
            start = _offset(version)
            data = mapping[start:start + _SLOT_SIZE]
            if version != mapping[0]:
                continue  # The writer changed slots during the read.
            if len(data) != _SLOT_SIZE or data[0] not in (1, 2):
                return "", ""
            if data[0] == 1:
                return "direct", ""
            try:
                return "relay", _safe_label(data[1:].rstrip(b"\0").decode("utf-8"))
            except UnicodeDecodeError:
                return "relay", ""
        return "", ""

    def __call__(self) -> str:
        return self.snapshot()[0]


def open_reader(name: str) -> RouteReader:
    if os.name == "nt" and re.fullmatch(r"PureViewRoute-[a-f0-9]{32}", name):
        try:
            return RouteReader(mmap.mmap(-1, _SIZE, tagname=name, access=mmap.ACCESS_READ))
        except OSError:
            pass
    return RouteReader()
