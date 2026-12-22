"""Run the portable checks in the original Windows suite without starting services."""
import unittest
from tests import desktop_imports

with desktop_imports():
    from tests import windows_integration


class ExistingChecks(unittest.TestCase):
    test_config_and_auth = staticmethod(windows_integration.test_config_and_auth)
    test_tls_cert = staticmethod(windows_integration.test_tls_cert)
    test_web_assets = staticmethod(windows_integration.test_web_assets_integrity)
    test_udp_fec = staticmethod(windows_integration.test_udp_proto_fec_and_annexb)
