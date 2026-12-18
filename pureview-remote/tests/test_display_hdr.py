"""Offline DisplayConfig tests and a read-only Windows ABI smoke test."""

import ctypes as ct
import os
import unittest
from unittest.mock import Mock, patch

import display_hdr as hdr


class DisplayHdrTests(unittest.TestCase):
    def setUp(self):
        self.mode = 2
        self.legacy_flags = 3
        self.white_level = 2500
        self.api = Mock()
        self.api.GetDisplayConfigBufferSizes.side_effect = self.sizes
        self.api.QueryDisplayConfig.side_effect = self.paths
        self.api.DisplayConfigGetDeviceInfo.side_effect = self.read
        self.enterContext(patch.object(hdr, "_user32", return_value=self.api))

    def sizes(self, flags, n, m):
        self.assertEqual(flags, 2)
        ct.cast(n, ct.POINTER(ct.c_uint32))[0] = 2
        ct.cast(m, ct.POINTER(ct.c_uint32))[0] = 4
        return 0

    def paths(self, flags, n, paths, m, modes, topology):
        self.assertEqual(flags, 2)
        self.assertIsNone(topology)
        self.assertEqual(len(modes), 4)
        for i, path in enumerate(paths):
            path.source.adapter = hdr._Luid(12, -1)
            path.source.id = i
            path.target.adapter = hdr._Luid(23, -2)
            path.target.id = 10 + i
            path.target.available = True
        return 0

    def read(self, ptr):
        header = ct.cast(ptr, ct.POINTER(hdr._Header)).contents
        kind = header.type
        self.assertEqual(header.size, {1: 84, 9: 32, 11: 24, 15: 36}[kind])
        adapter = (header.adapter.low, header.adapter.high)
        if kind == 1:
            self.assertEqual(adapter, (12, -1))
            packet = ct.cast(ptr, ct.POINTER(hdr._SourceName)).contents
            name = rf"\\.\DISPLAY{header.id + 1}".encode("utf-16-le")
            ct.memmove(packet.name, name, len(name))
            return 0
        self.assertEqual(adapter, (23, -2))
        self.assertEqual(header.id, 11, "read color only for the selected output")
        if kind == 15:
            if self.mode is None:
                return 87  # Older OS rejects INFO_2.
            packet = ct.cast(ptr, ct.POINTER(hdr._Color2)).contents
            packet.flags = 0x33  # Supported and selected does not imply active.
            packet.active_mode = self.mode
        elif kind == 9:
            if self.legacy_flags is None:
                return 50
            ct.cast(ptr, ct.POINTER(hdr._Color)).contents.flags = self.legacy_flags
        elif kind == 11:
            if self.white_level is None:
                return 50
            ct.cast(ptr, ct.POINTER(hdr._WhiteLevel)).contents.level = self.white_level
        return 0

    def test_white_level_on_selected_display(self):
        self.assertEqual(hdr.get_hdr_info(r"\\.\display2"), hdr.HdrInfo(True, 200.0))
        self.white_level = 1000
        self.assertEqual(hdr.get_hdr_info("DISPLAY2"), hdr.HdrInfo(True, 80.0))
        self.assertEqual(hdr.get_hdr_info("DISPLAY3"), hdr.HdrInfo())

    def test_wide_color_or_sdr_is_not_hdr(self):
        for self.mode in (0, 1):
            self.assertFalse(hdr.get_hdr_info("DISPLAY2").enabled)

    def test_legacy_fallback(self):
        self.mode = None
        self.assertEqual(hdr.get_hdr_info("DISPLAY2"), hdr.HdrInfo(True, 200.0))
        for self.legacy_flags in (None, 1, 7, 11):
            self.assertFalse(hdr.get_hdr_info("DISPLAY2").enabled)

    def test_missing_or_invalid_white_level_preserves_hdr(self):
        for self.white_level in (None, 0, 0xFFFFFFFF):
            self.assertEqual(hdr.get_hdr_info("DISPLAY2"), hdr.HdrInfo(True, 203.0))

    def test_display_change_retries_are_bounded(self):
        self.api.QueryDisplayConfig.side_effect = [122, 122, 122]
        self.assertEqual(hdr.get_hdr_info("DISPLAY2"), hdr.HdrInfo())
        self.assertEqual(self.api.QueryDisplayConfig.call_count, 3)
        self.api.GetDisplayConfigBufferSizes.side_effect = None
        self.api.GetDisplayConfigBufferSizes.return_value = 5  # access denied
        self.assertEqual(hdr.get_hdr_info("DISPLAY2"), hdr.HdrInfo())
        self.api.DisplayConfigGetDeviceInfo.assert_not_called()


class DisplayConfigAbiTests(unittest.TestCase):
    def test_sdk_layout(self):
        self.assertEqual(ct.sizeof(hdr._Mode), 64)
        self.assertEqual(ct.sizeof(hdr._Path), 72)
        self.assertEqual(hdr._Path.target.offset, 20)
        self.assertEqual(ct.sizeof(hdr._Header), 20)
        self.assertEqual(hdr._Color2.active_mode.offset, 32)

    @unittest.skipUnless(os.name == "nt", "Windows DisplayConfig API")
    def test_native_read_only_probe(self):
        # Hosted runners may lack an interactive desktop or an HDR-capable WDDM driver.
        api = hdr._user32()
        paths = hdr._active_paths(api)
        for path in paths:
            packet = hdr._SourceName()
            if not hdr._read(api, path.source, 1, packet):
                continue
            name = ct.wstring_at(ct.addressof(packet.name), 32).split("\0", 1)[0]
            self.assertTrue(name)
            info = hdr.get_hdr_info(name)
            self.assertIsInstance(info.enabled, bool)
            self.assertGreater(info.sdr_white_nits, 0)
        self.assertEqual(hdr.get_hdr_info("MISSING_DISPLAY"), hdr.HdrInfo())
