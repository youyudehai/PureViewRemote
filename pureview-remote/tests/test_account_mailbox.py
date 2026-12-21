"""In-memory OneDrive request/response fixtures. No account or network required."""
from datetime import datetime, timezone
import json
import unittest
from unittest.mock import Mock, patch

import requests

from account_mailbox import Mailbox
from cloud_errors import UserSyncError


TOKEN = "fake-token-never-show"
DRIVE = "https://graph.microsoft.com/v1.0/me/drive/"
FOLDER = "A!1"
NAME = "pvs1-12345678.pvaccess"
PATH = DRIVE + "items/" + FOLDER + ":/" + NAME
FILE = DRIVE + "items/A!2"
DOWNLOAD = "https://my.microsoftpersonalcontent.com/test?sig=fake-never-show"
ONE, TWO = '"{fixture},1"', '"{fixture},2"'
USER = {"user": {"id": "owner"}}
APP = {"application": {"id": "app"}}
EPOCH = "1" * 32
OPEN = f"open|{EPOCH}"
ASK = f"ask|{EPOCH}|" + "2" * 64
OK = f"ok|{EPOCH}|" + "2" * 64 + "|" + "3" * 64 + "|" + "4" * 24 + "|public_fixture-X"


def reply(body=b"", status=200, **headers):
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers)
    response._content = body if isinstance(body, bytes) else json.dumps(body).encode()
    response._content_consumed = True
    return response


def info(text=OPEN, **changes):
    return reply(dict({"id": "A!2", "name": NAME, "eTag": ONE, "file": {}, "size": len(text),
                       "parentReference": {"id": FOLDER}, "createdBy": USER,
                       "lastModifiedDateTime": datetime.now(timezone.utc).isoformat(), "lastModifiedBy": USER},
                      **changes))


class MailboxTests(unittest.TestCase):
    def setUp(self):
        self.request = self.enterContext(patch.object(requests.Session, "request", autospec=True))
        self.token = Mock(return_value=TOKEN)
        self.box = Mailbox(self.token, "12345678", FOLDER)

    def check(self, index, verb, url):
        call = self.request.call_args_list[index]
        session, method, target = call.args
        self.assertFalse(session.trust_env)
        self.assertEqual((method, target.split("?")[0]), (verb, url))
        self.assertTrue(call.kwargs["stream"])
        self.assertFalse(call.kwargs["allow_redirects"])
        self.assertTrue(all(0 < timeout <= 15 for timeout in call.kwargs["timeout"]))
        headers = call.kwargs["headers"]
        if url.startswith(DRIVE):
            self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
        else:
            self.assertEqual(headers, {"Accept-Encoding": "identity"})
            self.assertIsNone(call.kwargs.get("data"))
        return call.kwargs

    def test_root_checked_against_live_approot_with_application_only_creator(self):
        root = {"id": FOLDER, "folder": {}, "createdBy": APP, "lastModifiedBy": USER}
        self.request.side_effect = [reply(root)]
        self.box.verify_root()
        self.check(0, "GET", DRIVE + "special/approot")
        for bad in ({"id": "other"}, {"folder": None}, {"file": {}}, {"shared": {}},
                    {"remoteItem": {}}, {"deleted": {}}):
            with self.subTest(bad=bad):
                self.request.side_effect = [reply(dict(root, **bad))]
                with self.assertRaises(UserSyncError):
                    self.box.verify_root()

    def test_local_invalid_inputs_never_start_oauth_or_graph(self):
        for did, folder in (("did1", FOLDER), ("abc/def", FOLDER), ("A"*33, FOLDER), ("PV1234", FOLDER),
                            ("ABCD", "../x"), ("1234", ""), ("1234", "a?x")):
            with self.assertRaises(UserSyncError):
                Mailbox(self.token, did, folder)
        for bad in (None, "X" * 1025, "bad\n", "a b", "🌙", "=", "a/foo", ""):
            with self.assertRaises(UserSyncError):
                self.box.write(bad, "")
        for bad in ("*", None, ONE + ", " + TWO, "abc", '""', 'W/"tag"', '"header\r\nxxx"'):
            for fn in (self.box.read, self.box.delete, lambda tag: self.box.write(OPEN, tag)):
                with self.assertRaises(UserSyncError):
                    fn(bad)
        with self.assertRaises(UserSyncError):
            self.box.delete("")
        with self.assertRaises(UserSyncError):
            self.box.write(OK, "")
        self.request.assert_not_called()
        self.token.assert_not_called()

    def test_poll_missing_unchanged_or_changed(self):
        self.request.side_effect = [reply(status=404), reply(status=304), info(), info(ASK, eTag=TWO),
                                    reply(status=302, Location=DOWNLOAD), reply(ASK.encode())]
        self.assertEqual(self.box.read(), ("", ""))
        self.assertIsNone(self.box.read(ONE))
        self.assertIsNone(self.box.read(ONE))
        self.assertEqual(self.box.read(ONE), (ASK, TWO))
        for i in range(4):
            headers = self.check(i, "GET", PATH)["headers"]
            query = self.request.call_args_list[i].args[2].split("?")[1]
            for key in ("createdBy", "lastModifiedBy", "parentReference", "shared", "deleted", "remoteItem"):
                self.assertIn(key, query)
            self.assertEqual(headers.get("If-None-Match"), ONE if i else None)
        self.assertEqual(self.check(4, "GET", FILE + "/content")["headers"]["If-Match"], TWO)
        self.check(5, "GET", DOWNLOAD.split("?")[0])

    def test_rejects_replacement_and_stale_requests_after_pc_has_been_offline(self):
        self.box.file_id = "A!2"
        for item in (info(ASK, id="replaced"), info(ASK, lastModifiedDateTime=None),
                     info(ASK, lastModifiedDateTime="2020-01-01T00:00:00Z")):
            self.request.side_effect = [item]
            with self.assertRaises(UserSyncError):
                self.box.write(OK, ONE)
            self.assertEqual(self.request.call_args.args[1], "GET")

    def test_conditional_create_replace_and_disable(self):
        self.request.side_effect = [info(), info(ASK), info(OK, eTag=TWO), info(OK, eTag=TWO), reply(status=204)]
        self.assertEqual(self.box.write(OPEN, ""), ONE)
        first = self.check(0, "PUT", PATH + ":/content")
        self.assertIn("conflictBehavior=fail", self.request.call_args_list[0].args[2])
        self.assertEqual(first["data"], OPEN.encode())
        self.assertEqual(first["headers"]["If-None-Match"], "*")
        self.assertEqual(self.box.write(OK, ONE), TWO)
        self.check(1, "GET", PATH)
        update = self.check(2, "PUT", FILE + "/content")
        self.assertEqual(update["headers"]["If-Match"], ONE)
        self.assertEqual(update["data"], OK.encode())
        self.box.delete(TWO)
        self.check(3, "GET", PATH)
        self.assertEqual(self.check(4, "DELETE", FILE)["headers"]["If-Match"], TWO)

    def test_invalid_items_stale_versions_and_conflicts_stop_before_writes(self):
        for bad in ({"eTag": TWO}, {"id": FOLDER}, {"id": "../x"}, {"eTag": "*"}, {"file": None},
                    {"eTag": None, "cTag": ONE}, {"folder": {}}, {"shared": {}}, {"remoteItem": {}},
                    {"deleted": {}}, {"parentReference": {"id": "other"}}, {"parentReference": None},
                    {"name": NAME.upper()}, {"lastModifiedBy": {"user": {"id": "other"}}}):
            for fn in (lambda: self.box.write(OK, ONE), lambda: self.box.delete(ONE)):
                with self.subTest(bad=bad):
                    self.request.reset_mock()
                    self.request.side_effect = [info(**bad)]
                    with self.assertRaises(UserSyncError):
                        fn()
                    self.assertEqual(self.request.call_count, 1)
        self.request.side_effect = [reply(status=409), info(), reply(status=412), info(), reply(status=412)]
        for fn in (lambda: self.box.write(OPEN, ""), lambda: self.box.write(OK, ONE), lambda: self.box.delete(ONE)):
            with self.assertRaises(UserSyncError) as conflict:
                fn()
            self.assertTrue(conflict.exception.retryable)

    def test_asks_and_grants_require_user_id_on_both_file_identities(self):
        for bad in ({"createdBy": APP}, {"lastModifiedBy": APP}, {"createdBy": None},
                    {"lastModifiedBy": {"user": {}}}):
            with self.subTest(bad=bad):
                for text in (ASK, OK):
                    self.request.side_effect = [info(text, **bad), reply(text.encode())]
                    with self.assertRaisesRegex(UserSyncError, "同一微软用户"):
                        self.box.read()
                self.request.side_effect = [info(ASK, **bad)]
                with self.assertRaisesRegex(UserSyncError, "同一微软用户"):
                    self.box.write(OK, ONE)

    def test_bounded_content_and_response_validation(self):
        text = "a_-." * 256
        self.request.side_effect = [info(text), reply(text.encode()), info(text)]
        self.assertEqual(self.box.read(), (text, ONE))
        self.assertEqual(self.box.write(text, ""), ONE)
        for bad in (b"", b"xx", b"xxxx", b"x\nx", b"\xffxx"):
            self.request.side_effect = [info(size=3), reply(bad)]
            with self.assertRaises(UserSyncError):
                self.box.read()
        for result in (info(size=1025), info(size=0), info(eTag=TWO, size=1), info(eTag=TWO, id="new"),
                       info(shared={}), info()):
            self.request.side_effect = [info(), result]
            with self.assertRaises(UserSyncError):
                self.box.write(OPEN, ONE)

    def test_no_redirected_mutations_or_leaked_urls(self):
        hop = reply(status=302, Location=DOWNLOAD)
        for method, script in (
            (self.box.read, [hop]), (self.box.read, [info(), hop, hop]),
            (self.box.read, [info(), reply(status=302, Location="https://bad.test/?sig=fake-never-show")]),
            (self.box.read, [requests.Timeout(DOWNLOAD)]), (self.box.read, [reply({"error": TOKEN}, 403)]),
            (lambda: self.box.write(OPEN, ""), [hop]), (lambda: self.box.write(OK, ONE), [info(), hop]),
            (lambda: self.box.delete(ONE), [info(), hop]),
        ):
            self.request.reset_mock()
            self.request.side_effect = script
            with self.assertRaises(UserSyncError) as caught:
                method()
            self.assertEqual(self.request.call_count, len(script))
            self.assertNotIn(TOKEN, str(caught.exception))
            self.assertNotIn("fake-never-show", str(caught.exception))
        self.token.side_effect = ValueError(TOKEN)
        with self.assertRaises(UserSyncError) as error:
            self.box.read()
        self.assertNotIn(TOKEN, str(error.exception))
