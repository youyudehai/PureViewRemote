"""Microsoft Graph app-folder tests with only mocked Requests responses."""
import json
import unittest
from unittest.mock import Mock, patch

import requests
from urllib3 import HTTPHeaderDict

from cloud_errors import UserSyncError
from onedrive_graph import GraphStore


DRIVE = "https://graph.microsoft.com/v1.0/me/drive"
CHILDREN = DRIVE + "/items/A1!100/children"
NAME = "pv1-" + "a" * 32 + ".pvault"
ACCOUNT = "pva1-" + "a" * 32 + ".pvlist"
TOKEN = "synthetic-token"
CDN = "https://b0mpua-by3301.files.1drv.com/test?sig=mock-signature"


def record(**fields):
    return dict({"id": "A1!101", "name": NAME, "size": 3, "file": {}, "parentReference": {"id": "A1!100"},
                 "eTag": '"A1!101.1"', "cTag": '"c:A1!101,1"'}, **fields)


def response(body=b"", status=200, headers=None):
    reply = requests.Response()
    reply.status_code = status
    reply.headers.update(headers or {})
    reply._content = body if isinstance(body, bytes) else json.dumps(body).encode()
    reply._content_consumed = True
    return reply


def root():
    return response({"id": "A1!100", "folder": {}})


def page(*records, more=None):
    return response({"value": records, "@odata.nextLink": more})


class GraphStoreTests(unittest.TestCase):
    def setUp(self):
        self.request = self.enterContext(patch.object(requests.Session, "request", autospec=True))
        self.store = GraphStore(lambda: TOKEN)

    def call(self, index):
        session, method, url = self.request.call_args_list[index].args
        options = self.request.call_args_list[index].kwargs
        self.assertFalse(session.trust_env)
        self.assertFalse(options["allow_redirects"])
        self.assertTrue(options["stream"])
        self.assertTrue(all(0 < t <= 15 for t in options["timeout"]))
        if url.startswith(DRIVE + "/"):
            self.assertEqual(options["headers"]["Authorization"], "Bearer " + TOKEN)
        else:
            self.assertNotIn("Authorization", options["headers"])
        return method, url, options

    def test_account_cache_requires_fresh_matching_inventory_and_borrowed_pool_survives(self):
        item = record(name=ACCOUNT)
        source = GraphStore(lambda: TOKEN, account=True)
        self.request.side_effect = [root(), page(item), response(b"abc")]
        source.read_all()
        store = GraphStore(lambda: TOKEN, account=True)
        store.copy_account_cache(source)
        self.assertIsNot(store._cache, source._cache)
        self.request.reset_mock()
        current = {"id": "A1!100", "folder": {}, "shared": {"scope": "users"}}
        self.request.side_effect = [response(current), page(item)]
        checked = []
        with requests.Session() as pool, patch.object(pool, "close") as close:
            self.assertEqual(store.read_all(pool=pool, on_root=checked.append), {ACCOUNT: b"abc"})
            self.assertTrue(all(c.args[0] is pool for c in self.request.call_args_list))
            close.assert_not_called()
        self.assertEqual(checked, [current])
        self.assertEqual(self.request.call_count, 2)
        self.assertIn("remoteItem,shared", self.call(0)[1])
        for field, value in (("id", "A1!102"), ("eTag", '"changed"'), ("cTag", '"rev"')):
            with self.subTest(field=field):
                store.copy_account_cache(source)
                self.request.side_effect = [root(), page(dict(item, **{field: value})), response(b"xyz")]
                self.assertEqual(store.read_all(on_root=checked.append), {ACCOUNT: b"xyz"})
        self.assertEqual(source._cache[ACCOUNT][1], b"abc")

    def test_no_root_on_failed_or_substituted_inventory(self):
        store = GraphStore(lambda: TOKEN, account=True)
        roots = []
        for steps in ([root(), response(status=429)],
                      [response({"id": "A1!100", "folder": {}, "remoteItem": {}})],
                      [response({"id": "A1!100", "folder": {}, "deleted": {}})]):
            self.request.side_effect = steps
            with self.assertRaises(UserSyncError):
                store.read_all(on_root=roots.append)
        self.assertEqual(roots, [])

    def test_independent_account_and_vault_inventories(self):
        account = GraphStore(lambda: TOKEN, account=True)
        for store, selected, ignored in ((account, ACCOUNT, NAME), (self.store, NAME, ACCOUNT)):
            with self.subTest(selected=selected):
                self.request.reset_mock()
                self.request.side_effect = [
                    root(), page(record(name=ignored, size=65537), record(name=ignored.upper()),
                                 record(name=selected, id="A1!102")), response(b"abc")]
                self.assertEqual(store.read_all(), {selected: b"abc"})
                self.assertEqual(self.call(2)[:2], ("GET", DRIVE + "/items/A1!102/content"))
                with self.assertRaises(UserSyncError):
                    store.put(ignored, b"xyz")
                self.assertEqual(self.request.call_count, 3)

    def test_account_create_and_update_do_not_touch_vault(self):
        store = GraphStore(lambda: TOKEN, account=True)
        item = record(name=ACCOUNT, id="A1!102")
        self.request.side_effect = [root(), page(record()), response(item, 201),
                                    response(item), response(dict(item, eTag='"new"'))]
        store.put(ACCOUNT, b"abc")
        method, url, opts = self.call(2)
        self.assertEqual((method, url), ("PUT", DRIVE + "/items/A1!100:/" + ACCOUNT +
                                       ":/content?@microsoft.graph.conflictBehavior=fail"))
        self.assertEqual(opts["headers"]["If-None-Match"], "*")
        store.put(ACCOUNT, b"xyz")
        method, url, opts = self.call(4)
        self.assertEqual((method, url), ("PUT", DRIVE + "/items/A1!102/content"))
        self.assertEqual(opts["headers"]["If-Match"], item["eTag"])

    def test_account_filename_validation_conflicts_and_limits(self):
        store = GraphStore(lambda: TOKEN, account=True)
        for name in (ACCOUNT.upper(), ACCOUNT.replace(".pvlist", " (1).pvlist"),
                     "pva1-wrong.pvlist", "../" + ACCOUNT, ACCOUNT + "\n"):
            with self.subTest(name=name):
                self.request.side_effect = [root(), page(record(name=name))]
                with self.assertRaisesRegex(UserSyncError, "冲突"):
                    store.read_all()
                with self.assertRaises(UserSyncError):
                    store.put(name, b"abc")
        self.request.side_effect = [root(), page(*(record(name=f"pva1-{n:032x}.pvlist", id=f"ID!{n}")
                                                  for n in range(65)))]
        with self.assertRaisesRegex(UserSyncError, "64 个"):
            store.read_all()
        self.request.side_effect = [root(), page(record(name=ACCOUNT, size=65537))]
        with self.assertRaisesRegex(UserSyncError, "64 KiB"):
            store.read_all()

    def test_private_folder_pagination_cdn_and_ciphertext_cache(self):
        item = record()
        next_url = CHILDREN.replace("!", "%21") + "?$skiptoken=mock"
        metadata_only = record(eTag='"A1!101.2"')
        content_edit = record(eTag='"A1!101.3"', cTag='"c:A1!101,2"')
        self.request.side_effect = [
            root(), page({"name": "notes.txt"}, {"deleted": {}}, more=next_url),
            page(item), response(status=302, headers={"Location": CDN}), response(b"abc"),
            root(), page(metadata_only), root(), page(content_edit), response(b"def"),
            root(), page(), root(), page(content_edit), response(b"ghi"),
        ]
        snapshot = self.store.read_all()
        self.assertEqual(snapshot, {NAME: b"abc"})
        snapshot.clear()
        self.assertEqual(self.call(0)[1].split("?")[0], DRIVE + "/special/approot")
        self.assertEqual(self.call(1)[1].split("?")[0], CHILDREN)
        self.assertEqual(self.call(2)[1], next_url)
        self.assertEqual(self.call(3)[1], DRIVE + "/items/A1!101/content")
        self.assertEqual(self.call(4)[:2], ("GET", CDN))
        self.assertEqual(self.store.read_all(), {NAME: b"abc"})
        self.assertEqual(self.request.call_count, 7)
        self.assertEqual(self.store.read_all(), {NAME: b"def"})
        self.assertEqual(self.store.read_all(), {})
        self.assertEqual(self.store.read_all(), {NAME: b"ghi"})

    def test_create_and_update_have_different_preconditions_and_skip_unchanged(self):
        self.request.side_effect = [root(), page(), response(record(), 201),
                                    root(), page(record(eTag='"A1!101.2"')),
                                    response(record(eTag='"A1!101.2"')),
                                    response(record(eTag='"A1!101.3"', cTag='"c:A1!101,2"'))]
        self.store.put(NAME, b"abc")
        method, url, opts = self.call(2)
        self.assertEqual(method, "PUT")
        self.assertEqual(url, DRIVE + "/items/A1!100:/" + NAME + ":/content?@microsoft.graph.conflictBehavior=fail")
        self.assertEqual(opts["headers"]["If-None-Match"], "*")
        self.assertEqual(opts["data"], b"abc")
        self.assertEqual(self.store.read_all(), {NAME: b"abc"})
        self.store.put(NAME, b"abc")
        self.assertEqual(self.request.call_count, 5)
        self.store.put(NAME, b"def")
        method, url, opts = self.call(6)
        self.assertEqual((method, url), ("PUT", DRIVE + "/items/A1!101/content"))
        self.assertEqual(opts["headers"]["If-Match"], '"A1!101.2"')
        self.assertEqual(opts["data"], b"def")

    def test_refuse_to_overwrite_unread_file_or_racing_edit(self):
        self.request.side_effect = [root(), page(record()), response(b"abc")]
        with self.assertRaises(UserSyncError) as error:
            self.store.put(NAME, b"xyz")
        self.assertTrue(error.exception.retryable)
        self.assertEqual(self.request.call_count, 3)
        self.request.side_effect = [root(), page(record()), response(b"abc"), response(record()), response(status=412),
                                    root(), page(), response(status=409)]
        for _ in range(2):
            self.store.read_all()
            with self.assertRaises(UserSyncError) as error:
                self.store.put(NAME, b"xyz")
            self.assertTrue(error.exception.retryable)

    def test_same_item_id_moved_renamed_or_edited_before_write(self):
        self.request.side_effect = [root(), page(record()), response(b"abc")]
        self.store.read_all()
        for changes in ({"parentReference": {"id": "Elsewhere"}}, {"name": "other.txt"}, {"eTag": '"new"'}):
            self.request.side_effect = [response(record(**changes))]
            with self.assertRaises(UserSyncError) as error:
                self.store.put(NAME, b"xyz")
            self.assertTrue(error.exception.retryable)
        self.assertTrue(all(c.args[1] == "GET" for c in self.request.call_args_list))

    def test_refuse_conflict_copies_duplicate_aliases_and_bad_file_facets(self):
        for changes in (
            {"name": NAME.upper()}, {"name": NAME.replace(".pvault", "-PC.pvault")},
            {"name": NAME.replace(".pvault", " (1).pvault")}, {"name": "pv1-wrong.pvault"},
            {"id": "../outside"}, {"id": "foreign/other"}, {"size": -1},
            {"size": True}, {"size": 65537}, {"remoteItem": {}}, {"folder": {}},
            {"file": None}, {"eTag": "*"}, {"eTag": "x\r\nAuthorization: injected"},
        ):
            with self.subTest(changes=changes):
                self.request.side_effect = [root(), page(record(**changes))]
                with self.assertRaises(UserSyncError):
                    self.store.read_all()
        for second in (record(id="other"), record(name="pv1-" + "b"*32 + ".pvault")):
            self.request.side_effect = [root(), page(record(), second)]
            with self.assertRaisesRegex(UserSyncError, "冲突"):
                self.store.read_all()

    def test_no_invalid_or_oversized_outbound_data(self):
        for name, data in (("../" + NAME, b"ok"), (NAME + "\n", b"ok"), (NAME, "plaintext"),
                           (NAME, b""), (NAME, bytes(65537))):
            with self.assertRaises(UserSyncError):
                self.store.put(name, data)
        self.request.assert_not_called()

    def test_count_limit_checked_before_any_download_and_before_new_write(self):
        items = [record(name=f"pv1-{n:032x}.pvault", id=f"ID!{n}") for n in range(65)]
        self.request.side_effect = [root(), page(*items)]
        with self.assertRaisesRegex(UserSyncError, "64 个"):
            self.store.read_all()
        self.assertEqual(self.request.call_count, 2)
        self.request.side_effect = [root(), page(*items[:64]), *(response(b"abc") for _ in range(64))]
        self.assertEqual(len(self.store.read_all()), 64)
        with self.assertRaisesRegex(UserSyncError, "64 个"):
            self.store.put(NAME, b"xyz")

    def test_size_limits_are_checked_on_stream_and_length_must_match(self):
        self.request.side_effect = [root(), page(record(size=65536)), response(bytes(65536)),
                                    root(), page(record()), response(bytes(65537)),
                                    root(), page(record()), response(b"x")]
        self.assertEqual(len(self.store.read_all()[NAME]), 65536)
        with self.assertRaisesRegex(UserSyncError, "64 KiB"):
            self.store.read_all()
        with self.assertRaises(UserSyncError) as error:
            self.store.read_all()
        self.assertTrue(error.exception.retryable)

    def test_personal_and_legacy_download_urls_strip_authorization_and_preserve_signed_query(self):
        for host in ("my.microsoftpersonalcontent.com", "onedrive.live.com", "storage.live.com",
                     "files.live.com", "b.files.1drv.com", "a.files.live.com", "b.storage.live.com",
                     "c.onedrive.live.com", "d.sharepoint.com", "MY.MICROSOFTPERSONALCONTENT.COM:443",
                     "b.files.1drv.com:443"):
            with self.subTest(host=host):
                url = f"https://{host}/personal/demo/_layouts/15/download.aspx?UniqueId={{test}}&sig=a%2Bb%3D"
                reply = response(status=302, headers={"Location": url})
                reply.raw = Mock(headers=HTTPHeaderDict({"location": url}))
                self.request.reset_mock()
                self.request.side_effect = [root(), page(record(name=ACCOUNT)), reply, response(b"abc")]
                self.assertEqual(GraphStore(lambda: TOKEN, account=True).read_all(), {ACCOUNT: b"abc"})
                self.assertEqual(self.request.call_count, 4)
                self.assertEqual(self.call(2)[:2], ("GET", DRIVE + "/items/A1!101/content"))
                method, target, options = self.call(3)
                self.assertEqual((method, target, options["data"]), ("GET", url, None))
                self.assertEqual(options["headers"], {"Accept-Encoding": "identity"})

    def test_cdn_url_and_listing_continuation_are_strictly_restricted(self):
        for url in ("http://b.files.1drv.com/data", "https://files.1drv.com.evil.test/",
                    "https://foo@b.files.1drv.com/data", "https://b.files.1drv.com:444/",
                    "https://1drv.com/", "https://sharepoint.com/", "https://other.microsoftpersonalcontent.com/",
                    "https://my.microsoftpersonalcontent.com.bad.test/", "https://x.my.microsoftpersonalcontent.com/",
                    "https://a.files.live.com:/", "https://storage.live.com:0443/",
                    "https://files.live.com:443@abc.files.live.com/", "https://.files.1drv.com/",
                    "https://x..files.1drv.com/", "https://-b.1drv.com/", "https://x-.1drv.com/",
                    "https://%61.files.1drv.com/", "https://tést.1drv.com/", "https://" + "a"*64 + ".1drv.com/",
                    CDN + " ", CDN + "#", CDN + "#secret", CDN + "%", CDN + "\n", CDN + "a" * 16384,
                    "https://127.0.0.1/", "//bad.test", "https://[wrong", "https://bad.test\\@x.1drv.com/"):
            with self.subTest(url=url):
                self.request.reset_mock()
                self.request.side_effect = [root(), page(record()), response(status=302, headers={"Location": url})]
                with self.assertRaisesRegex(UserSyncError, "OD-D") as err:
                    self.store.read_all()
                self.assertNotIn("mock-signature", str(err.exception))
                self.assertEqual(self.request.call_count, 3)
        for url in (CDN, DRIVE + "/items/Other/children?$skip=1", DRIVE + "/root",
                    CHILDREN + "?$skip=1#secret", CHILDREN + "?$skip=1\n", CHILDREN + "?$skip=1\\"):
            self.request.side_effect = [root(), page(more=url)]
            with self.assertRaisesRegex(UserSyncError, "OD-P"):
                self.store.read_all()
        next_url = CHILDREN + "?$skiptoken=loop"
        self.request.side_effect = [root(), page(more=next_url), page(more=next_url)]
        with self.assertRaisesRegex(UserSyncError, "OD-P"):
            self.store.read_all()

    def test_missing_or_multiple_locations_are_never_followed(self):
        duplicate = response(status=302, headers={"Location": CDN})
        headers = HTTPHeaderDict({"Location": CDN})
        headers.add("location", CDN)
        duplicate.raw = Mock(headers=headers)
        for bad in (response(status=302), duplicate):
            self.request.reset_mock()
            self.request.side_effect = [root(), page(record()), bad]
            with self.assertRaisesRegex(UserSyncError, "OD-D"):
                self.store.read_all()
            self.assertEqual(self.request.call_count, 3)

    def test_metadata_and_non_302_download_redirects_rejected(self):
        for prefix, status in (([], 302), ([root()], 302), ([root(), page(record())], 307)):
            self.request.reset_mock()
            self.request.side_effect = prefix + [response(status=status, headers={"Location": CDN})]
            with self.assertRaisesRegex(UserSyncError, "OD-G"):
                self.store.read_all()
            self.assertEqual(self.request.call_count, len(prefix) + 1)

    def test_no_redirect_chain_or_write_redirect(self):
        hop = response(status=302, headers={"Location": CDN})
        self.request.side_effect = [root(), page(record()), hop, hop, root(), page(), hop]
        with self.assertRaisesRegex(UserSyncError, "OD-R"):
            self.store.read_all()
        with self.assertRaisesRegex(UserSyncError, "OD-G"):
            self.store.put(NAME, b"abc")
        self.assertEqual(self.request.call_count, 7)

    def test_rate_limits_date_and_seconds_are_returned_without_retry_loops(self):
        for status, value, expected in ((429, "17", 17), (429, "bad", 60),
                                        (503, "Thu, 01 Jan 1970 00:00:15 GMT", 10)):
            self.request.side_effect = [response(status=status, headers={"Retry-After": value})]
            with patch("onedrive_graph.time.time", return_value=5), self.assertRaises(UserSyncError) as error:
                self.store.read_all()
            self.assertTrue(error.exception.retryable)
            self.assertEqual(error.exception.retry_after, expected)
        self.assertEqual(self.request.call_count, 3)

    def test_error_messages_never_contain_provider_secrets(self):
        for failure in (requests.Timeout(CDN), response({"error": TOKEN}, 401),
                        response({"error": TOKEN}, 403), response({"error": TOKEN}, 507),
                        response(b"malformed"), response(bytes(512 * 1024 + 1))):
            self.request.side_effect = [failure]
            with self.assertRaises(UserSyncError) as error:
                self.store.read_all()
            self.assertNotIn(TOKEN, str(error.exception))
            self.assertNotIn("mock-signature", str(error.exception))
        with self.assertRaises(UserSyncError) as error:
            GraphStore(Mock(side_effect=ValueError(TOKEN))).read_all()
        self.assertNotIn(TOKEN, str(error.exception))
