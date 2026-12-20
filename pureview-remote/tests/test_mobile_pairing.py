"""Offline Windows pairing URLs, QR geometry and the actual Tk switching controls."""

import base64
import os
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from config import AppConfig, DEFAULT_EASYTIER_PEERS
from mobile_pairing import pairing_links, pairing_security_code, qr_image
from network_info import generate_qr_matrix
from tests import destroy_tk_root


def fixture():
    cfg = AppConfig(device_id="abcd1234", port=9443)
    cfg.ensure_secrets()
    cfg.cert_spki_pin = base64.b64encode(b"\xfb\xff" * 16).decode()
    state = {
        "network": {"lan_ips": ["192.168.1.7", "172.31.2.5"], "easytier_running": True},
        "pair_token": cfg.make_pair_token(),
    }
    return cfg, state


class MobilePairingTests(unittest.TestCase):
    def test_security_code_matches_first_eight_bytes_of_spki_digest(self):
        for pin, expected in (
            ("AasjzUXvZ4kICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=", "01AB 23CD 45EF 6789"),
            ("AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=", "0001 0203 0405 0607"),
            ("+//7//v/+//7//v/+//7//v/+//7//v/+//7//v/+/8=", "FBFF FBFF FBFF FBFF"),
        ):
            self.assertEqual(pairing_security_code(pin), expected)

    def test_security_code_rejects_invalid_or_noncanonical_fingerprints(self):
        canonical = base64.b64encode(b"\xfb\xff" * 16).decode()
        for pin in (None, 1, canonical.encode(), "", "!" * 44, "A" * 44, "A" * 42 + "B=",
                    canonical.replace("+", "-"), canonical.replace("/", "_"),
                    canonical[:-1], canonical + "=", canonical[:-1] + "\n",
                    base64.b64encode(bytes(31)).decode()):
            with self.subTest(pin=pin):
                self.assertEqual(pairing_security_code(pin), "")

    def test_browser_query_and_android_fragment_match_actual_digest(self):
        cfg, state = fixture()
        links = pairing_links(cfg, state)
        pin = base64.urlsafe_b64encode(b"\xfb\xff" * 16).decode().rstrip("=")
        fragment = f"#pvpin={pin}&did=ABCD1234"
        self.assertEqual(links.lan[0], f"https://192.168.1.7:9443/?pair={state['pair_token']}{fragment}")
        self.assertTrue(cfg.verify_pin_or_token(token=parse_qs(urlsplit(links.lan[0]).query)["pair"][0]))
        self.assertEqual(links.mesh, "https://10.126.126.1:9443/" + fragment + "&mesh=1")
        self.assertNotIn(state["pair_token"], repr(links))
        self.assertNotIn(cfg.easytier.network_secret, links.mesh)

    def test_invalid_tls_identity_or_port_generates_no_link(self):
        for field, value in (
            ("use_tls", False), ("cert_spki_pin", ""), ("cert_spki_pin", "!" * 44),
            ("cert_spki_pin", "A" * 44), ("cert_spki_pin", "A" * 42 + "B="),
            ("device_id", "1234&other"), ("device_id", "x" * 33), ("port", 0), ("port", 65536),
        ):
            with self.subTest(field=field, value=value):
                cfg, state = fixture()
                setattr(cfg, field, value)
                links = pairing_links(cfg, state)
                self.assertFalse(links.lan or links.mesh)
                self.assertTrue(links.lan_error and links.mesh_error)

    def test_lan_filters_interfaces_and_never_falls_back_to_localhost(self):
        cfg, state = fixture()
        excluded = ["127.0.0.1", "::1", "169.254.0.1", "172.32.0.1", "198.18.0.1", "100.64.0.1",
                    "10.126.126.1", "10.0.0.1@host", "8.8.8.8", "192.168.01.1"]
        state["network"]["lan_ips"] = excluded
        self.assertFalse(pairing_links(cfg, state).lan)
        state["network"]["lan_ips"] += ["10.1.1.1", "10.1.1.1", "172.16.0.2"]
        links = pairing_links(cfg, state)
        self.assertEqual([urlsplit(url).hostname for url in links.lan], ["10.1.1.1", "172.16.0.2"])
        state["pair_token"] = "x" * 24
        links = pairing_links(cfg, state)
        self.assertFalse(links.lan)
        self.assertTrue(links.mesh)

    def test_mesh_requires_running_default_network_and_supported_bootstrap(self):
        cfg, state = fixture()
        et = cfg.easytier
        for field, value in (("enabled", False), ("peers", ["udp://example.org:11010"]),
                             ("service_ip", "10.55.1.1")):
            with self.subTest(field=field), patch.object(et, field, value):
                links = pairing_links(cfg, state)
                self.assertFalse(links.mesh)
                self.assertTrue(links.mesh_error and links.lan)
        et.peers = ["tcp://example.org:11010", DEFAULT_EASYTIER_PEERS[0]]
        self.assertTrue(pairing_links(cfg, state).mesh)
        state["network"]["easytier_running"] = False
        self.assertFalse(pairing_links(cfg, state).mesh)

    def test_long_id_alignment_and_quiet_zone(self):
        cfg, state = fixture()
        cfg.device_id = "A" * 32
        matrix = generate_qr_matrix(pairing_links(cfg, state).lan[0])
        self.assertEqual(len(matrix), 45)  # Version 7 has alignment patterns on the timing lines.
        for r, c in ((6, 22), (22, 6)):
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    self.assertEqual(matrix[r + dy][c + dx], max(abs(dx), abs(dy)) != 1)
        for pixels in (245, 368):
            module = pixels // (len(matrix) + 8)
            image = qr_image(matrix, pixels)
            bounds = image.point(lambda pixel: 255 - pixel).getbbox()
            self.assertGreaterEqual(min(bounds[0], bounds[1], pixels - bounds[2], pixels - bounds[3]), 4 * module)


@unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "Requires Windows Tk or Xvfb")
class MobileDialogTests(unittest.TestCase):
    def setUp(self):
        if os.name != "nt":
            self.enterContext(patch.dict(sys.modules, {"input_win": Mock()}))
        import gui_app
        self.module = gui_app
        g = self.gui = gui_app.PureViewGUI.__new__(gui_app.PureViewGUI)
        g.root = gui_app.tk.Tk()
        self.addCleanup(destroy_tk_root, g.root)
        g.root.report_callback_exception = Mock()
        g.config, self.state = fixture()
        g._copy_to_clipboard = Mock()
        g._theme = "light"
        g._px = lambda pixels: round(pixels * 1.5)

    def tearDown(self):
        self.gui.root.report_callback_exception.assert_not_called()

    def widgets(self, parent):
        for child in parent.winfo_children():
            yield child
            yield from self.widgets(child)

    def visible_labels(self):
        return {w.cget("text"): w for w in self.widgets(self.gui.root)
                if isinstance(w, self.module.tk.Label) and w.winfo_ismapped()}

    def press(self, text):
        action = next(w for w in self.widgets(self.gui.root) if isinstance(w, self.module.Action)
                      and w._text.startswith(text))
        action.invoke()
        self.gui.root.update()

    def test_mesh_comparison_is_visible_only_on_mesh_and_exposes_no_credentials(self):
        g = self.gui
        g.config.pin = "783429"
        g._show_qr_dialog(self.state)
        g.root.update()
        self.assertNotIn("安全码", self.visible_labels())
        self.press("手机流量")
        labels = self.visible_labels()
        for text in ("设备码", "ABCD1234", "端口", "9443", "安全码", "FBFF FBFF FBFF FBFF"):
            self.assertIn(text, labels)
            self.assertGreaterEqual(labels[text].winfo_width(), labels[text].winfo_reqwidth())
        visible = "\n".join(labels)
        self.assertIn("取消连接", visible)
        for secret in (g.config.pin, self.state["pair_token"], g.config.easytier.network_secret):
            self.assertNotIn(secret, visible)
        self.press("局域网")
        self.assertNotIn("安全码", self.visible_labels())

    def test_mesh_only_dialog_uses_current_fingerprint_on_reopen(self):
        g = self.gui
        self.state["network"]["lan_ips"] = []
        for digest in (bytes(range(32)), bytes(reversed(range(32)))):
            g.config.cert_spki_pin = base64.b64encode(digest).decode()
            g._show_qr_dialog(self.state)
            g.root.update()
            self.assertIn(digest[:8].hex(" ", 2).upper(), self.visible_labels())
            g.root.children["mobile_pairing"].destroy()

    def test_switching_updates_copied_link_and_qr_together(self):
        g = self.gui
        links = pairing_links(g.config, self.state)
        with patch.object(self.module, "generate_qr_matrix", wraps=generate_qr_matrix) as encode:
            g._show_qr_dialog(self.state)
            g.root.update()
            for action, url in (("", links.lan[0]), ("切换地址", links.lan[1]),
                                ("手机流量", links.mesh), ("局域网", links.lan[1])):
                if action:
                    self.press(action)
                self.press("复制配对链接")
                self.assertEqual(encode.call_args.args[0], url)
                self.assertEqual(g._copy_to_clipboard.call_args.args[0], url)
        g._copy_to_clipboard.reset_mock()
        with patch.object(self.module.messagebox, "askyesno", side_effect=[False, True]):
            self.press("复制外置")
            g._copy_to_clipboard.assert_not_called()
            self.press("复制外置")
            self.assertIn(g.config.easytier.network_secret, g._copy_to_clipboard.call_args.args[0])

    def test_switching_to_unavailable_mesh_cannot_copy_old_lan_token(self):
        g = self.gui
        self.state["network"]["easytier_running"] = False
        g._show_qr_dialog(self.state)
        self.press("手机流量")
        self.assertNotIn("安全码", self.visible_labels())
        self.press("复制配对链接")
        g._copy_to_clipboard.assert_not_called()
