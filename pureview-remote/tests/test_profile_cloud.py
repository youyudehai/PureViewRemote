"""In-memory personal app folder. No OAuth, Windows DPAPI or network required."""
import base64
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from PIL import Image
import requests

from cloud_errors import UserSyncError
from cloud_sync import LocalProfile, SyncService
import profile_cloud as cloud
from profile_cloud import ProfileCloud, ProfileConflict, ProfileRecord


OWNER = {"user": {"id": "signed-in-user"}}
OTHER = {"user": {"id": "another-user"}}
ONE, TWO = '"{file},1"', '"{file},2"'
NAME = "pureview-profile-v1.json"
PATH = cloud.graph._ITEMS + "app!1:/" + NAME
BODY = '{"v":1,"nickname":"客厅","avatar":""}'.encode()


def image(edge=192, kind="JPEG", **options):
    out = BytesIO()
    Image.new("RGB", (edge, edge), "red").save(out, kind, **options)
    return out.getvalue()


def response(data, status=200, **headers):
    reply = requests.Response()
    reply.status_code = status
    reply.headers.update(headers)
    reply._content = data if isinstance(data, bytes) else json.dumps(data).encode()
    reply._content_consumed = True
    return reply


class ProfileFormatTests(unittest.TestCase):
    def test_cross_platform_json(self):
        data = image()
        record = ProfileRecord("客厅 👋", data, ONE)
        body = cloud._encode(record)
        self.assertEqual(json.loads(body), {"v": 1, "nickname": record.nickname,
                                            "avatar": base64.b64encode(data).decode("ascii")})
        self.assertEqual(cloud._decode(body, ONE), record)
        self.assertEqual(cloud._encode(ProfileRecord("客厅")), BODY)

    def test_strict_shape_bound_and_canonical_name(self):
        for data in (BODY.replace(b'"v":1', b'"v":true'), BODY.replace(b'"v":1', b'"v":1,"v":1'),
                     BODY.replace(b'"v":1', b'"v":2'), BODY.replace(b'"v":1', b'"v":1,"secret":1'),
                     b"{}", b"\xff", BODY + b" " * 65536,
                     BODY.replace(b'"avatar":""', b'"avatar":"aGk= "')):
            with self.assertRaises(UserSyncError):
                cloud._decode(data, ONE)
        for name in ["", "\u202eA", "用户\n", " 名 ", "字" * 21]:
            with self.assertRaises(UserSyncError):
                cloud._encode(ProfileRecord(name))

    def test_rejects_unconverted_or_private_photos(self):
        exif = Image.Exif()
        exif[270] = "private"
        for bad in [image(191), image(kind="PNG"), image(exif=exif), image()[:-2],
                    b"a" * 45001, b"not JPEG", None]:
            with self.assertRaises(UserSyncError):
                cloud._encode(ProfileRecord("客厅", bad))


class CloudTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "profile.bin"
        self.enterContext(patch("cloud_sync._dpapi", side_effect=lambda value, protect: value[::-1]))
        self.service = SyncService("12345678", LocalProfile(path))
        self.data = dict(writer="a" * 32, mode="account_graph", account="test", identity="owner",
                         records={}, sources=[], location="app-id", cache="cache", checked=0)
        self.service.local.write(self.data)
        self.service.load()
        self.store = Mock(_token=lambda: "fake")
        self.open_store = self.enterContext(patch.object(SyncService, "_open", return_value=(self.store, None)))
        self.http = self.enterContext(patch.object(requests.Session, "request", autospec=True,
                                                   side_effect=self.simulate))
        self.folder = {"id": "app!1", "folder": {}, "shared": {"owner": OWNER, "scope": "users"}}
        self.meta = dict(id="app!2", name=NAME, parentReference={"id": "app!1"}, file={},
                         eTag=ONE, createdBy=OWNER, lastModifiedBy=OWNER, shared={"scope": "users"})
        self.body = BODY
        self.put = []
        self.reply = {"id": "app!2"}
        self.downloads = 0
        self.cloud = ProfileCloud(self.service)

    def simulate(self, session, method, url, **kw):
        self.assertFalse(session.trust_env)
        self.assertFalse(kw["allow_redirects"])
        self.assertEqual(kw["headers"]["Authorization"], "Bearer fake")
        target = url.split("?")[0]
        if method == "PUT":
            self.put.append((url, kw["headers"], kw["data"]))
            self.body = kw["data"]
            self.meta["eTag"] = TWO
            return response(self.reply, 201)
        self.assertEqual(method, "GET")
        if target == cloud.graph._DRIVE + "/special/approot":
            return response(self.folder)
        if target == PATH:
            return response(dict(self.meta, size=len(self.body))) if self.body else response({}, 404)
        if target == cloud.graph._ITEMS + "app!2/content":
            self.downloads += 1
            return response(self.body)
        self.fail("unexpected Graph request")

    def test_new_login_and_missing_profile_do_not_upload_or_probe(self):
        self.body = None
        self.folder.pop("shared")
        with patch.object(LocalProfile, "read", side_effect=AssertionError):
            instance = ProfileCloud(self.service)
        self.open_store.assert_not_called()
        self.assertIsNone(instance.profile())
        self.assertFalse(self.put)
        self.assertEqual(self.http.call_count, 2)

    def test_create_in_app_folder_only_and_read_back_a_sparse_receipt(self):
        self.body = None
        result = self.cloud.publish_profile(ProfileRecord("客厅"), None)
        self.assertEqual(self.put[0][0], PATH + ":/content?@microsoft.graph.conflictBehavior=fail")
        self.assertEqual(self.put[0][1]["If-None-Match"], "*")
        self.assertEqual(self.put[0][2], BODY)
        self.assertEqual(result, ProfileRecord("客厅", b"", TWO))
        self.assertEqual(len(self.put), 1)
        self.assertEqual(self.downloads, 1)

    def test_cached_reads_and_update_are_conditional(self):
        record = self.cloud.profile()
        self.assertEqual(record, ProfileRecord("客厅", b"", ONE))
        self.assertEqual(self.cloud.profile(), record)
        self.assertEqual(self.downloads, 1)
        edited = ProfileRecord("办公", image())
        saved = self.cloud.publish_profile(edited, ONE)
        self.assertEqual(saved, ProfileRecord("办公", edited.avatar, TWO))
        self.assertEqual(self.put[0][0], cloud.graph._ITEMS + "app!2/content")
        self.assertEqual(self.put[0][1]["If-Match"], ONE)
        self.assertEqual(self.downloads, 2)
        self.assertEqual(self.open_store.call_count, 1)

    def test_no_overwrite_of_unknown_or_concurrently_changed_data(self):
        for body, tag in ((BODY, None), (None, ONE), (BODY, TWO), (b'{"v":2}', ONE)):
            self.body = body
            with self.assertRaises(UserSyncError):
                self.cloud.publish_profile(ProfileRecord("客厅"), tag)
        self.assertFalse(self.put)

    def test_shortcuts_foreign_actors_and_wrong_item_types_rejected_before_download(self):
        original = self.meta.copy()
        for fields in (dict(shared={"owner": OTHER}), dict(createdBy=OTHER), dict(lastModifiedBy=OTHER),
                       dict(remoteItem={}), dict(deleted={}), dict(folder={}), dict(name="another-file"),
                       dict(parentReference={"id": "elsewhere"}), dict(eTag="*"), dict(id="../profile")):
            self.meta = dict(original, **fields)
            with self.subTest(fields=fields), self.assertRaises(UserSyncError):
                self.cloud.publish_profile(ProfileRecord("客厅"), ONE)
        self.folder["remoteItem"] = {}
        with self.assertRaises(UserSyncError):
            self.cloud.profile()
        self.assertFalse(self.put)
        self.assertEqual(self.downloads, 0)

    def test_unchanged_version_cannot_hide_ownership_or_item_replacement(self):
        self.cloud.profile()
        self.meta.update(lastModifiedBy=OTHER)
        with self.assertRaises(UserSyncError):
            self.cloud.profile()
        self.meta.update(lastModifiedBy=OWNER, id="app!3")
        with self.assertRaises(ProfileConflict):
            self.cloud.publish_profile(ProfileRecord("客厅"), ONE)
        self.assertFalse(self.put)

    def test_omitted_authors_checked_by_item_id_without_relaxing_version(self):
        def sparse(*args, **kwargs):
            target = args[2].split("?")[0]
            if target == PATH:
                return response(dict(self.meta, createdBy=None, size=len(BODY)))
            if target == cloud.graph._ITEMS + "app!2":
                return response(dict(self.meta, size=len(BODY)))
            return self.simulate(*args, **kwargs)
        self.http.side_effect = sparse
        self.assertEqual(self.cloud.profile().nickname, "客厅")
        self.meta.update(createdBy=OTHER)
        with self.assertRaises(UserSyncError):
            self.cloud.profile()
        self.assertEqual(self.downloads, 1)

    def test_generic_shared_without_owner_uses_independent_account_proof(self):
        self.folder["shared"] = {"scope": "users"}
        with patch.object(cloud.privacy, "_probe", return_value="signed-in-user") as proof:
            self.assertEqual(self.cloud.profile().nickname, "客厅")
            self.cloud.profile()
            proof.assert_called_once()
            self.meta.update(lastModifiedBy=OTHER)
            with self.assertRaises(UserSyncError):
                self.cloud.publish_profile(ProfileRecord("办公"), ONE)
        self.assertFalse(self.put)

    def test_cdn_download_cannot_bypass_a_concurrent_change(self):
        def changed(*args, **kwargs):
            url = args[2]
            if url.endswith("/content"):
                return response(b"", 302, Location="https://my.microsoftpersonalcontent.com/fixture")
            if url.startswith("https://my.microsoftpersonalcontent.com/"):
                self.assertNotIn("Authorization", kwargs["headers"])
                self.meta["eTag"] = TWO
                return response(BODY)
            return self.simulate(*args, **kwargs)
        self.http.side_effect = changed
        with self.assertRaises(ProfileConflict):
            self.cloud.publish_profile(ProfileRecord("办公"), ONE)
        self.assertFalse(self.put)

    def test_no_account_carryover_during_save(self):
        self.cloud.profile()
        def switch(*args, **kwargs):
            reply = self.simulate(*args, **kwargs)
            if args[2].startswith(PATH):
                self.service.local.write(dict(self.data, identity="new-login"))
            return reply
        self.http.side_effect = switch
        with self.assertRaises(UserSyncError):
            self.cloud.publish_profile(ProfileRecord("客厅"), ONE)
        with self.assertRaises(UserSyncError):
            self.cloud.profile()
        self.assertFalse(self.put)

    def test_no_key_or_folder_login_access(self):
        for mode in ("shared", "folder", "account_folder", "graph"):
            self.service._data["mode"] = mode
            with self.assertRaises(UserSyncError):
                ProfileCloud(self.service).profile()
        self.http.assert_not_called()

    def test_conflicting_or_partial_response_never_causes_another_put(self):
        self.reply["parentReference"] = {"id": "other"}
        with self.assertRaises(UserSyncError):
            self.cloud.publish_profile(ProfileRecord("办公"), ONE)
        self.assertEqual(len(self.put), 1)

    def test_write_conflict_and_rate_limit_are_safe_to_show(self):
        def reject(*args, **kwargs):
            if args[1] == "PUT":
                return response(b"private", 412)
            return self.simulate(*args, **kwargs)
        self.http.side_effect = reject
        with self.assertRaises(ProfileConflict):
            self.cloud.publish_profile(ProfileRecord("办公"), ONE)
        self.http.side_effect = [response(b"private", 429, **{"Retry-After": "35"})]
        with self.assertRaises(UserSyncError) as error:
            self.cloud.profile()
        self.assertNotIn("private", str(error.exception))
        self.assertEqual(error.exception.retry_after, 35)
