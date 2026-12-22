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
NAME = "pvs2-12345678.pvaccess"
PATH = DRIVE + "items/" + FOLDER + ":/" + NAME
FILE = DRIVE + "items/A!2"
DOWNLOAD = "https://my.microsoftpersonalcontent.com/test?sig=fake-never-show"
ONE, TWO, THREE = '"{fixture},1"', '"{fixture},2"', '"{fixture},3"'
USER = {"user": {"id": "owner"}}
APP = {"application": {"id": "app"}}
APP_ID = "08c3bdae-68b4-44b9-a106-c2001ddb7acb"
SHARED = {"scope": "users", "owner": USER}
EPOCH = "1" * 32
OPEN = f"open|{EPOCH}"
ASK = f"ask|{EPOCH}|" + "2" * 64
OK = f"ok|{EPOCH}|" + "2" * 64 + "|" + "3" * 64 + "|" + "4" * 24 + "|" + "Y" * 24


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


def sparse(text=ASK, **changes):
    """A projected 201 response can omit either the parent or the version."""
    return reply(dict({"id": "A!2", "name": NAME, "size": len(text), "file": {}}, **changes), 201)


class MailboxTests(unittest.TestCase):
    def setUp(self):
        self.request = self.enterContext(patch.object(requests.Session, "request", autospec=True))
        self.token = Mock(return_value=TOKEN)
        self.box = Mailbox(self.token, "12345678", FOLDER)
        self.box._owner = "owner"  # Already verified for the transport-only tests.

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

    def test_inventory_root_keeps_folder_and_identity_checks_without_a_second_get(self):
        root = {"id": FOLDER, "folder": {}, "shared": SHARED}
        self.box.verify_root(root)
        for changed in ({"id": "another"}, {"file": {}}, {"remoteItem": {}}, {"deleted": {}},
                        {"folder": None}, {"shared": {"owner": {"user": {"id": "someone-else"}}}}):
            with self.subTest(changed=changed), self.assertRaises(UserSyncError):
                self.box.verify_root(dict(root, **changed))
        self.request.assert_not_called()

    def verify(self, **overrides):
        root = dict({"id": FOLDER, "folder": {}, "shared": SHARED, "createdBy": APP}, **overrides)
        self.request.side_effect = [reply(root)]
        self.box.verify_root()
        self.check(-1, "GET", DRIVE + "special/approot")

    def test_root_checked_against_live_approot_not_the_creator(self):
        self.verify()
        self.assertEqual(self.request.call_count, 1)
        for bad in ({"id": "other"}, {"folder": None}, {"file": {}},
                    {"remoteItem": {}}, {"deleted": {}}, {"shared": False},
                    {"shared": {"owner": {"user": {"id": "other"}}}}):
            with self.subTest(bad=bad), self.assertRaises(UserSyncError):
                self.verify(**bad)

    def test_sharing_link_neither_blocks_nor_proves_a_connection(self):
        for scope in ("users", "anonymous", "organization", "future", None):
            self.request.reset_mock()
            self.verify(shared={"owner": USER, "scope": scope})
            self.request.side_effect = [info(ASK, shared=dict(SHARED, scope=scope)), reply(ASK.encode())]
            self.assertEqual(self.box.read(), (ASK, ONE))
            self.assertEqual(self.request.call_count, 3)
            self.check(1, "GET", PATH)
            self.assertEqual(self.check(2, "GET", FILE + "/content")["headers"]["If-Match"], ONE)

    def test_matching_file_actors_must_also_match_login(self):
        for value in ("other", "OWNER", "Guest", "0", "unknown", "Anonymous", "system",
                      "", "00000000-0000-0000-0000-000000000000", [], True):
            guest = {"user": {"id": value, "displayName": "owner"}}
            for fields in (dict(createdBy=guest, lastModifiedBy=guest),
                           dict(lastModifiedBy=guest), dict(shared={"owner": guest})):
                with self.subTest(value=value, fields=fields):
                    self.request.reset_mock()
                    self.request.side_effect = [info(ASK, **fields)]
                    with self.assertRaisesRegex(UserSyncError, "AC-AUTH"):
                        self.box.read()
                    self.assertEqual(self.request.call_count, 1)

    def test_only_hexadecimal_account_ids_ignore_case(self):
        for value in ("A123B456789AB12E", APP_ID):
            self.box = Mailbox(self.token, "12345678", FOLDER)
            self.verify(shared={"owner": {"user": {"id": value}}})
            person = {"user": {"id": value.swapcase()}}
            self.request.side_effect = [info(createdBy=person, lastModifiedBy=person), reply(OPEN.encode())]
            self.assertEqual(self.box.read(), (OPEN, ONE))

    @staticmethod
    def probe(**changes):
        return dict({"id": "A!3", "name": "pvcheck-" + "1"*32 + ".tmp", "eTag": THREE,
                     "file": {}, "size": 32, "parentReference": {"id": FOLDER},
                     "createdBy": USER, "lastModifiedBy": USER}, **changes)

    @patch("account_privacy.secrets.token_hex", return_value="1"*32)
    def test_private_root_proves_identity_with_unique_create_and_exact_cleanup(self, random):
        for sparse_receipt in (False, True):
            self.box = Mailbox(self.token, "12345678", FOLDER)
            self.request.reset_mock()
            root = {"id": FOLDER, "folder": {}, "createdBy": APP, "lastModifiedBy": APP}
            receipt = [reply({"id": "A!3"}, 201), reply(self.probe())] if sparse_receipt else [reply(self.probe(), 201)]
            self.request.side_effect = [reply(root), *receipt, reply(status=204), reply(root), info(), reply(OPEN.encode())]
            self.box.verify_root()
            self.assertEqual(self.box._owner, "owner")
            create = self.check(1, "PUT", DRIVE + "items/" + FOLDER + ":/" + self.probe()["name"] + ":/content")
            self.assertIn("conflictBehavior=fail", self.request.call_args_list[1].args[2])
            self.assertEqual(create["headers"]["If-None-Match"], "*")
            self.assertEqual(create["data"], b"1" * 32)
            if sparse_receipt:
                self.check(2, "GET", DRIVE + "items/A!3")
            self.assertEqual(self.check(-1, "DELETE", DRIVE + "items/A!3")["headers"]["If-Match"], THREE)
            self.box.verify_root()
            self.assertEqual(self.box.read(), (OPEN, ONE))
            self.assertEqual(sum(c.args[1] == "PUT" for c in self.request.call_args_list), 1)

    @patch("account_privacy.secrets.token_hex", return_value="1"*32)
    def test_invalid_probe_never_confers_identity_or_deletes_other_data(self, random):
        root = reply({"id": FOLDER, "folder": {}, "shared": {}})
        other = {"user": {"id": "other"}}
        for script in ([reply(self.probe())], [reply(status=412)], [reply(status=302, Location=DOWNLOAD)],
                       [reply(self.probe(id=FOLDER), 201)], [reply(self.probe(remoteItem={}), 201)],
                       [reply(self.probe(name=NAME), 201)], [reply(self.probe(size=34), 201)],
                       [reply(self.probe(parentReference={"id": "another"}), 201)],
                       [reply(self.probe(lastModifiedBy=other), 201)],
                       [reply({"id": "A!3", "createdBy": other}, 201), reply(self.probe())],
                       [reply({"id": "A!3", "eTag": ONE}, 201), reply(self.probe())],
                       [reply({"id": "A!3"}, 201), reply(self.probe(createdBy=APP))]):
            self.box = Mailbox(self.token, "12345678", FOLDER)
            self.request.reset_mock()
            self.request.side_effect = [root, *script]
            with self.assertRaises(UserSyncError) as error:
                self.box.verify_root()
            self.assertIsNone(self.box._owner)
            self.assertNotIn(TOKEN, str(error.exception))
            self.assertNotIn("fake-never-show", str(error.exception))
            self.assertNotIn("DELETE", [call.args[1] for call in self.request.call_args_list])

    def test_fresh_mailbox_must_verify_live_user_before_read_or_create(self):
        box = Mailbox(self.token, "12345678", FOLDER)
        for action in (box.read, lambda: box.write(OPEN, "")):
            with self.assertRaisesRegex(UserSyncError, "AC-AUTH"):
                action()
        self.request.assert_not_called()

    def test_sparse_creator_may_only_be_completed_from_exact_version(self):
        self.request.side_effect = [info(createdBy=APP), info(), reply(OPEN.encode())]
        self.assertEqual(self.box.read(), (OPEN, ONE))
        self.check(1, "GET", FILE)
        for changed in (info(eTag=TWO), info(id="other"), info(size=1)):
            self.request.side_effect = [info(createdBy=APP), changed]
            with self.assertRaises(UserSyncError):
                self.box.read()

    def test_grant_version_rechecked_after_download(self):
        for changed in (info(OK, eTag=TWO), info(OK, id="other"), info(OK, lastModifiedBy=APP),
                        info(OK, lastModifiedBy={"user": {"id": "someone"}})):
            self.request.side_effect = [info(OK), reply(OK.encode()), changed, changed]
            with self.assertRaises(UserSyncError):
                self.box.read()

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

    def test_inline_download_skips_redirect_without_sending_graph_credentials(self):
        direct = {"@microsoft.graph.downloadUrl": DOWNLOAD}
        self.request.side_effect = [info(ASK, eTag=TWO, **direct), reply(ASK.encode())]
        self.assertEqual(self.box.read(ONE), (ASK, TWO))
        self.assertEqual(self.request.call_count, 2)
        self.assertIn("@microsoft.graph.downloadUrl", self.request.call_args_list[0].args[2])
        self.assertEqual(self.check(0, "GET", PATH)["headers"]["If-None-Match"], ONE)
        self.check(1, "GET", DOWNLOAD.split("?")[0])
        self.assertNotIn(DOWNLOAD, repr(vars(self.box)))

    def test_inline_grant_still_rechecks_authors_and_version_after_download(self):
        for after in (info(OK, eTag=THREE), info(OK, eTag=TWO, lastModifiedBy={"user": {"id": "other"}})):
            self.request.reset_mock()
            self.request.side_effect = [info(OK, eTag=TWO, **{"@microsoft.graph.downloadUrl": DOWNLOAD}),
                                        reply(OK.encode()), after]
            with self.assertRaises(UserSyncError):
                self.box.read(ONE)
            self.check(2, "GET", PATH)
            self.assertFalse(self.box.file_id)

    def test_unsupported_projection_retries_once_and_preserves_poll_validator(self):
        self.request.side_effect = [reply(status=400), reply(status=304), reply(status=304)]
        self.assertIsNone(self.box.read(ONE))
        self.assertIsNone(self.box.read(ONE))
        for i in range(3):
            self.assertEqual(self.check(i, "GET", PATH)["headers"]["If-None-Match"], ONE)
            self.assertEqual("@microsoft.graph.downloadUrl" in self.request.call_args_list[i].args[2], i == 0)

    def test_unusable_inline_url_falls_back_to_graph_conditional_content(self):
        for url, intermediate in (("https://untrusted.example.com/data", []), (DOWNLOAD, [reply(status=403)])):
            self.request.reset_mock()
            self.request.side_effect = [info(ASK, **{"@microsoft.graph.downloadUrl": url}),
                                        *intermediate, reply(ASK.encode())]
            self.assertEqual(self.box.read(), (ASK, ONE))
            self.assertEqual(self.request.call_count, 2 + len(intermediate))
            self.assertEqual(self.check(-1, "GET", FILE + "/content")["headers"]["If-Match"], ONE)

    def test_inline_url_does_not_redirect_or_bypass_throttling(self):
        for status in (302, 429):
            self.request.reset_mock()
            self.request.side_effect = [info(ASK, **{"@microsoft.graph.downloadUrl": DOWNLOAD}),
                                        reply(status=status, Location=DOWNLOAD, **{"Retry-After": "61"})]
            with self.assertRaises(UserSyncError) as caught:
                self.box.read()
            self.assertEqual(self.request.call_count, 2)
            self.assertNotIn("fake-never-show", str(caught.exception))
            if status == 429:
                self.assertEqual(caught.exception.retry_after, 61)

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
        self.assertEqual(self.request.call_count, 5)
        self.check(3, "GET", PATH)
        self.assertEqual(self.check(4, "DELETE", FILE)["headers"]["If-Match"], TWO)

    def test_sparse_creation_readback_matches_the_new_file_and_exact_content(self):
        self.request.side_effect = [sparse(OPEN), info(), reply(status=302, Location=DOWNLOAD), reply(OPEN.encode())]
        self.assertEqual(self.box.write(OPEN, ""), ONE)
        self.assertEqual(self.box.file_id, "A!2")
        self.assertEqual(self.request.call_count, 4)
        self.assertEqual(self.check(0, "PUT", PATH + ":/content")["headers"]["If-None-Match"], "*")
        self.assertEqual(self.check(1, "GET", PATH)["headers"]["Cache-Control"], "no-cache")
        self.assertEqual(self.check(2, "GET", FILE + "/content")["headers"]["If-Match"], ONE)
        self.check(3, "GET", DOWNLOAD.split("?")[0])

    def test_sparse_201_checks_the_original_path_without_repeating_a_put(self):
        for text in (ASK, OK):
            for partial in ({}, {"eTag": TWO}, {"parentReference": {"id": FOLDER}},
                            {"eTag": TWO, "parentReference": {"driveType": "personal"}}):
                with self.subTest(text=text, partial=partial):
                    before = OPEN if text == ASK else ASK
                    self.request.reset_mock()
                    self.request.side_effect = [info(before), sparse(text, **partial),
                                                info(text, eTag=TWO), reply(text.encode()), info(text, eTag=TWO)]
                    self.assertEqual(self.box.write(text, ONE), TWO)
                    self.assertEqual(self.request.call_count, 4 + int(text == OK))
                    self.check(0, "GET", PATH)
                    write = self.check(1, "PUT", FILE + "/content")
                    self.assertEqual(write["headers"]["If-Match"], ONE)
                    self.assertEqual(write["data"], text.encode())
                    headers = self.check(2, "GET", PATH)["headers"]
                    self.assertEqual(headers["Cache-Control"], "no-cache")
                    self.assertNotIn("If-None-Match", headers)
                    self.assertEqual(self.check(3, "GET", FILE + "/content")["headers"]["If-Match"], TWO)

    def test_matching_fast_reply_keeps_its_own_version_for_one_read(self):
        for partial in ({}, {"eTag": TWO}):
            with self.subTest(partial=partial):
                self.request.reset_mock()
                self.request.side_effect = [info(), sparse(**partial), info(OK, eTag=THREE),
                                            reply(OK.encode()), info(OK, eTag=THREE), reply(status=304)]
                cursor = self.box.write(ASK, ONE)
                self.assertTrue(cursor)
                self.assertNotIn(cursor, (ONE, THREE))
                self.assertEqual(self.request.call_count, 5)
                self.assertEqual(self.check(1, "PUT", FILE + "/content")["data"], ASK.encode())
                self.assertEqual(self.check(3, "GET", FILE + "/content")["headers"]["If-Match"], THREE)
                self.assertEqual(self.box.read(cursor), (OK, THREE))
                self.assertEqual(self.request.call_count, 5)
                self.assertIsNone(self.box.read(THREE))
                self.assertEqual(self.check(5, "GET", PATH)["headers"]["If-None-Match"], THREE)

    def test_sparse_receipt_cannot_override_conflicting_fields(self):
        for bad in ({"id": "different"}, {"id": FOLDER}, {"name": "other"},
                    {"parentReference": {"id": "elsewhere"}}, {"eTag": "*"}, {"eTag": ONE},
                    {"size": len(ASK) + 1}, {"size": float(len(ASK))}, {"file": []}, {"folder": {}},
                    {"remoteItem": {}}, {"deleted": {}}):
            with self.subTest(bad=bad):
                self.request.reset_mock()
                self.request.side_effect = [info(), sparse(**bad)]
                with self.assertRaises(UserSyncError):
                    self.box.write(ASK, ONE)
                self.assertEqual(self.request.call_count, 2)
                self.check(1, "PUT", FILE + "/content")

    def test_sparse_readback_rejects_replacement_stale_version_or_other_content(self):
        for responses in (
            [sparse(), reply(status=404)],
            [sparse(), reply(status=302, Location=DOWNLOAD)],
            [sparse(), info(ASK, id="replaced", eTag=TWO)],
            [sparse(), info(ASK, parentReference={"id": "elsewhere"}, eTag=TWO)],
            [sparse(), info(ASK, shared=False, eTag=TWO)],
            [sparse(), info(ASK, eTag=ONE)],
            [sparse(eTag=TWO), info(ASK, eTag=THREE), reply(ASK.encode())],
            [sparse(), info(ASK, eTag=TWO), reply(ASK[:-1].encode())],
            [sparse(), info(ASK, eTag=TWO), reply((ASK[:-1] + "a").encode())],
            [sparse(), info(OK, eTag=THREE), reply(OK.replace(EPOCH, "9" * 32).encode()), info(OK, eTag=THREE)],
            [sparse(), info(OK, eTag=THREE), reply(OK.replace("2" * 64, "a" * 64).encode()), info(OK, eTag=THREE)],
            [sparse(eTag=TWO), info(OK, eTag=TWO), reply(OK.encode()), info(OK, eTag=TWO)],
        ):
            with self.subTest(responses=responses):
                self.request.reset_mock()
                self.request.side_effect = [info(), *responses]
                with self.assertRaises(UserSyncError):
                    self.box.write(ASK, ONE)
                self.assertEqual(self.request.call_count, len(responses) + 1)
                self.assertEqual(sum(call.args[1] == "PUT" for call in self.request.call_args_list), 1)

    def test_invalid_items_stale_versions_and_conflicts_stop_before_writes(self):
        for bad in ({"eTag": TWO}, {"id": FOLDER}, {"id": "../x"}, {"eTag": "*"}, {"file": None},
                    {"eTag": None, "cTag": ONE}, {"folder": {}}, {"shared": []}, {"remoteItem": {}},
                    {"deleted": {}}, {"parentReference": {"id": "other"}}, {"parentReference": None},
                    {"name": NAME.upper()}, {"lastModifiedBy": {"user": {"id": "other"}}}):
            for fn in (lambda: self.box.write(OK, ONE), lambda: self.box.delete(ONE)):
                with self.subTest(bad=bad):
                    self.request.reset_mock()
                    self.request.side_effect = [info(**bad), reply(status=403)]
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
                    self.request.side_effect = [info(text, **bad), info(text, **bad)]
                    with self.assertRaisesRegex(UserSyncError, "同一微软用户"):
                        self.box.read()
                self.request.side_effect = [info(ASK, **bad), info(ASK, **bad)]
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
        for result in (info(size=1025), info(size=0), info(eTag=TWO, size=1), info(eTag=TWO, id="new"), info()):
            self.request.side_effect = [info(), result]
            with self.assertRaises(UserSyncError):
                self.box.write(OPEN, ONE)
        self.request.reset_mock()
        self.request.side_effect = [info(), info(shared=False, eTag=TWO)]
        with self.assertRaises(UserSyncError):
            self.box.write(OPEN, ONE)
        self.assertEqual(self.request.call_count, 2)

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
