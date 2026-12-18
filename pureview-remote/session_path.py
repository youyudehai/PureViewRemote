"""Prove continuity of an existing authorized session across two local mesh ports.

The path key exists only in the authenticated viewer and its host-side client
record. Nothing here creates a client or grants access to a new session.
"""
from __future__ import annotations

import hmac
import secrets
import struct

from udp_proto import MAGIC

PROBE, COMMIT, CHALLENGE, ACK = 0x19, 0x1A, 0x95, 0x96
_HEADER = struct.Struct(">2sBQ16s")
_DOMAIN = b"PureView/active-path/v1\x00"


def _packet(key, kind, serial, challenge):
    header = _HEADER.pack(MAGIC, kind, serial, challenge)
    return header + hmac.digest(key, _DOMAIN + header, "sha256")


def _verify(key, data):
    if len(data) != _HEADER.size + 32:
        return None
    magic, kind, serial, challenge = _HEADER.unpack_from(data)
    if (magic == MAGIC and serial and
            hmac.compare_digest(data, _packet(key, kind, serial, challenge))):
        return kind, serial, challenge
    return None


class Transfer:
    """Viewer side. Retransmit the same phase until its authenticated answer."""
    def __init__(self, key: bytes, serial: int):
        self.key = key
        self.serial = serial
        self.challenge = None

    def packet(self):
        if self.challenge is None:
            return _packet(self.key, PROBE, self.serial, bytes(16))
        return _packet(self.key, COMMIT, self.serial, self.challenge)

    def receive(self, data: bytes) -> bool:
        reply = _verify(self.key, data)
        if not reply or reply[1] != self.serial:
            return False
        if reply[0] == CHALLENGE and self.challenge is None:
            self.challenge = reply[2]
        return reply[0] == ACK and self.challenge == reply[2]


class SessionPath:
    """Host side. One outstanding challenge bound to one source and a short deadline."""
    def __init__(self, access_state: bytes):
        self.key = secrets.token_bytes(32)
        self.access_state = access_state
        self.serial = 0
        self.address = self.challenge = None
        self.expires = 0.0
        self.committed = False

    def handle(self, data, source, now):
        request = _verify(self.key, data)
        if not request:
            return None
        kind, serial, challenge = request
        if kind == PROBE and serial > self.serial and challenge == bytes(16):
            self.serial = serial
            self.address = source
            self.challenge = secrets.token_bytes(16)
            self.expires = now + 4.0
            self.committed = False
        if self.address != source or serial != self.serial or now >= self.expires:
            return None
        if kind == PROBE and not self.committed:
            return _packet(self.key, CHALLENGE, serial, self.challenge), False
        if kind == COMMIT and hmac.compare_digest(challenge, self.challenge):
            first = not self.committed
            self.committed = True
            return _packet(self.key, ACK, serial, self.challenge), first
        return None
