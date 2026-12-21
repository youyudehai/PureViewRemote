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
ONE, TWO, THREE = '"{fixture},1"', '"{fixture},2"', '"{fixture},3"'
USER = {"user": {"id": "owner"}}
APP = {"application": {"id": "app"}}
APP_ID = "08c3bdae-68b4-44b9-a106-c2001ddb7acb"
SHARED = {"scope": "users", "owner": USER}
OWNER = {"roles": ["owner"], "grantedToV2": USER}
APPLICATION = {"roles": ["write"], "grantedTo": {"application": {"id": APP_ID}}}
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
        self.assertEqual(self.request.call_count, 1)
        self.check(0, "GET", DRIVE + "special/approot")
        for bad in ({"id": "other"}, {"folder": None}, {"file": {}}, {"shared": {}},
                    {"remoteItem": {}}, {"deleted": {}}):
            with self.subTest(bad=bad):
                self.request.reset_mock()
                self.request.side_effect = [reply(dict(root, **bad)), reply(status=403)]
                with self.assertRaises(UserSyncError):
                    self.box.verify_root()
                self.assertEqual(self.request.call_count, 2 if "shared" in bad else 1)
                if "shared" in bad:
                    self.check(1, "GET", DRIVE + "items/" + FOLDER + "/permissions")

    def test_shared_facet_can_mean_only_the_owner_and_this_application(self):
        self.assertEqual(self.box.app_id, "")
        self.box.app_id = APP_ID
        for facet, values in (({}, []), ({}, [APPLICATION]), (SHARED, [OWNER]),
                              (SHARED, [OWNER, APPLICATION])):
            with self.subTest(facet=facet, values=values):
                root = {"id": FOLDER, "folder": {}, "shared": facet, "createdBy": APP}
                acl = {"value": values, "@odata.count": len(values)}
                self.request.reset_mock()
                self.request.side_effect = [reply(root), reply(acl), info(ASK, shared=facet), reply(acl),
                                            reply(ASK.encode())]
                self.box.verify_root()
                self.assertEqual(self.box.read(), (ASK, ONE))
                self.assertEqual(self.request.call_count, 5)
                self.check(0, "GET", DRIVE + "special/approot")
                acl_headers = self.check(1, "GET", DRIVE + "items/" + FOLDER + "/permissions")["headers"]
                self.assertEqual(acl_headers["Cache-Control"], "no-cache")
                self.check(2, "GET", PATH)
                self.check(3, "GET", FILE + "/permissions")
                self.assertEqual(self.check(4, "GET", FILE + "/content")["headers"]["If-Match"], ONE)

    def test_permissions_must_be_complete_and_exclude_outside_grants(self):
        self.box.app_id = APP_ID
        outsider = {"user": {"id": "someone-else"}}
        denied = [
            {}, {"value": None}, {"value": {}}, {"value": [], "@odata.nextLink": DOWNLOAD},
            {"value": [OWNER], "@odata.count": 2}, {"value": [OWNER], "@odata.count": True},
            {"value": [], "oversized": "x" * 32768},
        ]
        for permission in (
            None, {}, {"roles": ["read"]}, dict(OWNER, roles=[]), dict(OWNER, roles=["admin"]),
            dict(OWNER, link={"scope": "anonymous"}), dict(OWNER, invitation={}),
            dict(OWNER, grantedToV2=outsider), dict(OWNER, grantedTo=outsider),
            dict(OWNER, grantedToIdentitiesV2=[USER, outsider]), dict(OWNER, grantedToIdentities=[{}]),
            dict(OWNER, grantedToV2={"group": {"id": "owner"}}),
            dict(OWNER, grantedToV2={**USER, "group": {"id": "other"}}),
            dict(APPLICATION, grantedTo={"application": {"id": "08c3bdae-68b4-44b9-a106-c2001ddb7acc"}}),
        ):
            denied.append({"value": [OWNER, permission]})
        for response in [*(reply(body) for body in denied), reply({"error": TOKEN}, 403),
                         reply(status=302, Location=DOWNLOAD), requests.Timeout(DOWNLOAD)]:
            with self.subTest(response=response):
                self.request.reset_mock()
                self.request.side_effect = [info(shared=SHARED), response]
                with self.assertRaises(UserSyncError) as caught:
                    self.box.read()
                self.assertEqual(self.request.call_count, 2)
                self.check(1, "GET", FILE + "/permissions")
                self.assertNotIn(TOKEN, str(caught.exception))
                self.assertNotIn("fake-never-show", str(caught.exception))

    def test_private_grants_require_an_explicit_owner_or_a_valid_configured_app_id(self):
        for facet in (True, [], {"scope": "anonymous"}, {"scope": "organization"},
                      {"owner": {"user": {"id": ""}}}, {"owner": {"group": {"id": "owner"}}}):
            with self.subTest(facet=facet):
                self.request.reset_mock()
                self.request.side_effect = [info(shared=facet)]
                with self.assertRaises(UserSyncError):
                    self.box.read()
                self.assertEqual(self.request.call_count, 1)
        for facet, grant, app_id in (({}, OWNER, APP_ID), (SHARED, APPLICATION, ""),
                                      (SHARED, dict(APPLICATION, grantedTo=APP), "app")):
            with self.subTest(facet=facet, app_id=app_id):
                self.box.app_id = app_id
                self.request.reset_mock()
                self.request.side_effect = [info(shared=facet), reply({"value": [grant]})]
                with self.assertRaises(UserSyncError):
                    self.box.read()
                self.assertEqual(self.request.call_count, 2)
                self.check(1, "GET", FILE + "/permissions")

    def test_scope_hints_still_require_full_permissions_and_preserve_opaque_ids(self):
        for hint in ("", "  ", None, "Users", "futureValue"):
            for owner in ("A123B456789AB12E", APP_ID):
                person = {"user": {"id": owner}}
                facet = {"scope": hint, "owner": person}
                own = {"roles": ["owner"], "grantedToV2": {"user": {"id": owner.swapcase()}}}
                self.request.reset_mock()
                self.request.side_effect = [info(shared=facet), reply({"value": [own]}), reply(OPEN.encode())]
                self.assertEqual(self.box.read(), (OPEN, ONE))
                self.check(1, "GET", FILE + "/permissions")
                self.request.side_effect = [info(shared=facet), reply({"value": [own, OWNER]})]
                with self.assertRaisesRegex(UserSyncError, "授权文件允许其他账号访问.*AC-SHARE"):
                    self.box.read()
            self.request.side_effect = [info(shared={"scope": hint}), reply(status=403)]
            with self.assertRaisesRegex(UserSyncError, "授权文件.*AC-ACL"):
                self.box.read()
        self.request.side_effect = [info(shared=dict(SHARED, owner={"user": {"id": "OWNER"}})),
                                    reply({"value": [OWNER]})]
        with self.assertRaisesRegex(UserSyncError, "其他账号.*AC-SHARE"):
            self.box.read()

    def test_help_identifies_offending_item_and_reason_without_secrets(self):
        for scope in (" ANONYMOUS", "Organization\n", [], 123):
            self.request.reset_mock()
            self.request.side_effect = [reply({"id": FOLDER, "folder": {}, "shared": {"scope": scope}})]
            code = "AC-SHARE" if isinstance(scope, str) else "AC-ACL"
            with self.assertRaisesRegex(UserSyncError, f"应用目录.*{code}"):
                self.box.verify_root()
            self.assertEqual(self.request.call_count, 1)
        self.box.app_id = APP_ID
        for grant, reason in (({"link": {"webUrl": DOWNLOAD}}, "共享链接"),
                              ({"invitation": {"email": TOKEN}}, "共享邀请"),
                              ({"roles": ["read"], "grantedTo": APP}, "其他应用"),
                              ({"roles": ["read"], "grantedTo": {"group": {"id": TOKEN}}}, "其他访问者")):
            self.request.side_effect = [reply({"id": FOLDER, "folder": {}, "shared": SHARED}),
                                        reply({"value": [grant]})]
            with self.assertRaisesRegex(UserSyncError, f"应用目录.*{reason}.*AC-SHARE") as error:
                self.box.verify_root()
            self.assertNotIn(TOKEN, str(error.exception))
            self.assertNotIn("fake-never-show", str(error.exception))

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
                                                info(text, eTag=TWO), reply(text.encode())]
                    self.assertEqual(self.box.write(text, ONE), TWO)
                    self.assertEqual(self.request.call_count, 4)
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
                                            reply(OK.encode()), reply(status=304)]
                cursor = self.box.write(ASK, ONE)
                self.assertTrue(cursor)
                self.assertNotIn(cursor, (ONE, THREE))
                self.assertEqual(self.request.call_count, 4)
                self.assertEqual(self.check(1, "PUT", FILE + "/content")["data"], ASK.encode())
                self.assertEqual(self.check(3, "GET", FILE + "/content")["headers"]["If-Match"], THREE)
                self.assertEqual(self.box.read(cursor), (OK, THREE))
                self.assertEqual(self.request.call_count, 4)
                self.assertIsNone(self.box.read(THREE))
                self.assertEqual(self.check(4, "GET", PATH)["headers"]["If-None-Match"], THREE)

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
            [sparse(), info(ASK, shared={}, eTag=TWO), reply(status=403)],
            [sparse(), info(ASK, eTag=ONE)],
            [sparse(eTag=TWO), info(ASK, eTag=THREE), reply(ASK.encode())],
            [sparse(), info(ASK, eTag=TWO), reply(ASK[:-1].encode())],
            [sparse(), info(ASK, eTag=TWO), reply((ASK[:-1] + "a").encode())],
            [sparse(), info(OK, eTag=THREE), reply(OK.replace(EPOCH, "9" * 32).encode())],
            [sparse(), info(OK, eTag=THREE), reply(OK.replace("2" * 64, "a" * 64).encode())],
            [sparse(eTag=TWO), info(OK, eTag=TWO), reply(OK.encode())],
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
                    {"eTag": None, "cTag": ONE}, {"folder": {}}, {"shared": {}}, {"remoteItem": {}},
                    {"deleted": {}}, {"parentReference": {"id": "other"}}, {"parentReference": None},
                    {"name": NAME.upper()}, {"lastModifiedBy": {"user": {"id": "other"}}}):
            for fn in (lambda: self.box.write(OK, ONE), lambda: self.box.delete(ONE)):
                with self.subTest(bad=bad):
                    self.request.reset_mock()
                    self.request.side_effect = [info(**bad), reply(status=403)]
                    with self.assertRaises(UserSyncError):
                        fn()
                    self.assertEqual(self.request.call_count, 2 if "shared" in bad else 1)
                    if "shared" in bad:
                        self.check(1, "GET", FILE + "/permissions")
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
        for result in (info(size=1025), info(size=0), info(eTag=TWO, size=1), info(eTag=TWO, id="new"), info()):
            self.request.side_effect = [info(), result]
            with self.assertRaises(UserSyncError):
                self.box.write(OPEN, ONE)
        self.request.reset_mock()
        self.request.side_effect = [info(), info(shared={}, eTag=TWO), reply(status=403)]
        with self.assertRaises(UserSyncError):
            self.box.write(OPEN, ONE)
        self.assertEqual(self.request.call_count, 3)
        self.check(2, "GET", FILE + "/permissions")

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
