"""Run the portable checks in the original Windows suite without starting services."""
import os
import sys
import unittest
from unittest.mock import Mock, patch

with patch.dict(sys.modules, {"input_win": Mock()} if os.name != "nt" else {}):
    from tests import test_suite


class ExistingChecks(unittest.TestCase):
    test_config_and_auth = staticmethod(test_suite.test_config_and_auth)
    test_tls_cert = staticmethod(test_suite.test_tls_cert)
    test_web_assets = staticmethod(test_suite.test_web_assets_integrity)
    test_udp_fec = staticmethod(test_suite.test_udp_proto_fec_and_annexb)
