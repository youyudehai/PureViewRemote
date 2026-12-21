"""Presence is advisory. These tests use temporary local data and a fake Graph."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import Mock, patch

from cloud_errors import UserSyncError
from cloud_sync import LocalProfile, Snapshot, SyncService
import device_presence as p


HERE, OTHER = "12345678", "87654321"
NAME, PEER = p._name(HERE), p._name(OTHER)
NOW = 1_700_000_000
ONLINE = b"PV1|1|1700000000"
OFFLINE = b"PV1|00|1700000000"


class FormatTests(unittest.TestCase):
    def test_protocol_and_aging(self):
        self.assertEqual(NAME, "pvonline1-12345678.pvstatus")
        with patch.object(p.time, "time", return_value=NOW):
            self.assertEqual((p._encode(True), p._encode(False)), (ONLINE, OFFLINE))
        self.assertEqual((len(ONLINE), len(OFFLINE)), (16, 17))
        for payload in (b"PV1|0|1700000000", ONLINE + b"\n", b"", b"PV1|1|0000000000"):
            self.assertIsNone(p._decode(payload))
        for stamp, result in [(NOW-60, "online"), (NOW-61, "unknown"), (NOW+150, "online"), (NOW+151, "offline")]:
            self.assertEqual(p._status(p._decode(ONLINE), stamp), result)
        self.assertEqual(p._status(p._decode(OFFLINE), NOW), "offline")
        self.assertEqual(p._status(None, NOW), "unknown")
        for did in ("x/12345678", "PV12345678", "1234 5678", "", "abc", "账号"):
            with self.assertRaises(ValueError):
                p._name(did)

    def test_never_start_for_keyed_modes_or_a_cached_address_book_only(self):
        worker = p.Presence()
        for mode in ("", "shared", "graph", "folder", "account_graph", "account_folder"):
            service = SyncService(HERE)
            service.state = Snapshot(mode, items={HERE: "本机"})
            self.assertFalse(worker.update(service, True))
            self.assertIsNone(worker._worker)
            self.assertEqual(worker.status(HERE), "unknown")


def entry(**kw):
    return dict(dict(id="file!1", name=NAME, file={}, eTag='"old"', size=16,
                     parentReference={"id": "root!1"}, lastModifiedDateTime="2023-11-14T22:13:20Z"), **kw)


class GraphTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(p.time, "time", return_value=NOW))
        self.backend = p._Graph(Mock(_token=lambda: "fake"), HERE)
        self.fetch = self.enterContext(patch.object(p.graph, "_fetch", side_effect=self.reply))
        self.files = [entry(), entry(id="file!2", name=PEER, size=17), entry(name="unrelated")]
        self.meta = entry()
        self.existing = ONLINE
        self.receipt = entry(eTag='"updated"', size=17)
        self.page = {}
        self.writes = []
        self.read_back = OFFLINE

    def reply(self, session, token, url, *, data=None, match=None, content=False):
        self.assertFalse(session.trust_env)
        self.assertEqual(token, "fake")
        if data is not None:
            self.writes.append((url, data, match))
            value = self.receipt
        elif "/special/approot?" in url:
            value = {"id": "root!1", "folder": {}}
        elif "/children?" in url:
            value = dict(value=self.files, **self.page)
        else:
            self.assertTrue(url.startswith(p.graph._ITEMS + "file!1"))
            if content:
                return self.read_back if self.writes else self.existing
            value = entry(eTag='"updated"', size=17) if self.writes else self.meta
        return json.dumps(value).encode()

    def scan(self):
        return self.backend.scan({NAME: HERE, PEER: OTHER})

    def test_only_known_devices_from_metadata_only_own_file_conditionally_updated(self):
        self.assertEqual(self.scan(), {HERE: (True, NOW), OTHER: (False, NOW)})
        self.assertFalse(self.backend.put(PEER, True, lambda: True))
        self.assertEqual(self.fetch.call_count, 2)
        self.assertTrue(self.backend.put(NAME, False, lambda: True))
        self.assertEqual(self.writes, [(p.graph._ITEMS + "file!1/content", OFFLINE, '"old"')])
        self.assertEqual(self.backend.files[NAME].tag, '"updated"')

    def test_create_and_recover_partial_receipt_once(self):
        self.files = []
        self.receipt = {"id": "file!1"}
        self.assertEqual(self.scan(), {})
        self.assertTrue(self.backend.put(NAME, False, lambda: True))
        self.assertEqual(len(self.writes), 1)
        self.assertIn(f"root!1:/{NAME}:/content?@microsoft.graph.conflictBehavior=fail", self.writes[0][0])
        self.assertEqual(self.fetch.call_count, 5)

    def test_contradictory_or_unverified_receipt_does_not_trigger_a_second_put(self):
        self.files = []
        self.scan()
        for receipt in (entry(id=None), entry(size=17, parentReference={"id": "other"}),
                        {"id": "file!1", "name": PEER}, {"id": "file!1"}):
            with self.subTest(receipt=receipt):
                self.writes.clear()
                self.receipt = receipt
                self.read_back = ONLINE
                with self.assertRaises(UserSyncError):
                    self.backend.put(NAME, False, lambda: True)
                self.assertEqual(len(self.writes), 1)

    def test_wrong_folder_kind_name_size_or_timestamp_never_overwritten(self):
        for invalid in (entry(parentReference={"id": "other"}), entry(file=None), entry(folder={}),
                        entry(remoteItem={}), entry(size=18), entry(eTag="*"), entry(name=NAME.upper()),
                        entry(lastModifiedDateTime="2023-01-01")):
            with self.subTest(item=invalid):
                self.backend = p._Graph(Mock(_token=lambda: "fake"), HERE)
                self.files = [invalid]
                self.assertEqual(self.scan(), {})
                self.assertFalse(self.backend.put(NAME, False, lambda: True))
        self.assertFalse(self.writes)

    def test_invalid_body_changed_file_or_stopped_request_prevents_writes(self):
        self.scan()
        self.existing = b"x" * 16
        self.assertFalse(self.backend.put(NAME, False, lambda: True))
        self.existing = ONLINE
        self.meta = entry(eTag='"new"')
        self.assertFalse(self.backend.put(NAME, False, lambda: True))
        self.meta = entry()
        self.assertFalse(self.backend.put(NAME, False, lambda: False))
        self.assertFalse(self.writes)

    def test_untrusted_pagination_or_duplicate_fails_before_any_write(self):
        self.page = {"@odata.nextLink": "https://example.org/me/drive/items/root!1/children?more"}
        with self.assertRaises(UserSyncError):
            self.scan()
        self.assertEqual(self.fetch.call_count, 2)
        self.page = {}
        self.files.append(entry())
        with self.assertRaises(UserSyncError):
            self.scan()
        self.assertFalse(self.writes)


class FolderWorkerTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("cloud_sync._dpapi", side_effect=lambda data, protect: data[::-1]))
        self.enterContext(patch("onedrive_folder.discover_roots", return_value=[root]))
        self.service = SyncService(HERE, LocalProfile(root / "state" / "one"))
        other = SyncService(OTHER, LocalProfile(root / "state" / "two"))
        self.service.setup_account("account_folder", str(root), "家")
        other.setup_account("account_folder", str(root), "公司")
        self.service.refresh()
        self.folder = root / "PureView Remote - Account"
        self.own, self.remote = self.folder / NAME, self.folder / PEER
        self.worker = p.Presence()
        self.addCleanup(self.shutdown)

    def shutdown(self):
        worker = self.worker._worker
        self.worker.update()
        if worker:
            worker.join(3)
            self.assertFalse(worker.is_alive())

    def wait_for(self, predicate):
        end = time.monotonic() + 3
        while time.monotonic() < end:
            if predicate():
                return
            time.sleep(.01)
        self.fail("worker did not settle")

    def test_heartbeat_stop_resume_and_sign_out_keep_other_files_intact(self):
        self.remote.write_bytes(p._encode(True))
        (self.folder / "pvs2-12345678.pvaccess").write_bytes(b"unrelated")
        originals = {f: f.read_bytes() for f in self.folder.iterdir()}
        self.worker.update(self.service, True)
        self.wait_for(lambda: self.worker.status(OTHER) == "online")
        self.assertEqual(self.own.stat().st_size, 16)
        self.assertEqual(self.worker.status(HERE), "online")
        self.worker.host_changed(False)
        self.wait_for(lambda: self.own.stat().st_size == 17)
        self.assertEqual(self.worker.status(HERE), "offline")
        self.worker.host_changed(True)
        self.wait_for(lambda: self.own.stat().st_size == 16)
        self.shutdown()
        self.assertEqual(self.worker.status(OTHER), "unknown")
        self.assertEqual(self.own.stat().st_size, 17)
        self.assertEqual({f: f.read_bytes() for f in self.folder.iterdir() if f != self.own}, originals)

    def test_no_write_to_bad_or_replaced_data(self):
        self.own.write_bytes(b"not a heartbeat!")
        backend = p._Folder(self.service._open(self.service._data)[0], HERE, self.service._data["sources"])
        backend.scan({NAME: HERE})
        self.assertFalse(backend.put(NAME, True, lambda: True))
        self.assertEqual(self.own.read_bytes(), b"not a heartbeat!")
        self.own.write_bytes(OFFLINE)
        backend.scan({NAME: HERE})
        self.own.write_bytes(b"changed")
        with self.assertRaises(UserSyncError):
            backend.put(NAME, True, lambda: True)
        self.assertEqual(self.own.read_bytes(), b"changed")

    def test_no_cross_account_write_to_a_reused_folder_path(self):
        sources = self.service._data["sources"]
        backend = p._Folder(self.service._open(self.service._data)[0], HERE, sources)
        backend.scan({NAME: HERE, PEER: OTHER})
        self.assertFalse(backend.put(PEER, True, lambda: True))
        (self.folder / sources[0]).rename(self.folder / "moved")
        with self.assertRaises(FileNotFoundError):
            backend.put(NAME, True, lambda: True)
        self.assertFalse(self.own.exists())

    def test_app_login_reuses_private_worker_store_and_checks_persisted_identity(self):
        profile = self.service.local
        data = dict(profile.read(), mode="account_graph", location="app", identity="owner", cache="cache")
        profile.write(data)
        self.service.load()
        store = Mock(_token=lambda: "fake")
        with patch.object(SyncService, "_open", return_value=(store, None)) as open_store, \
                patch.object(p._Graph, "scan", return_value={OTHER: (True, int(time.time()))}) as scan, \
                patch.object(p._Graph, "put", side_effect=lambda name, running, current: current()) as write:
            self.worker.update(self.service, True)
            self.wait_for(lambda: self.worker.status(OTHER) == "online")
            self.worker.update(self.service, True, refresh=True)
            self.wait_for(lambda: scan.call_count == 2)
            open_store.assert_called_once()
            self.assertEqual(write.call_count, 1)
            profile.write(dict(data, identity="other"))
            self.worker.update(self.service, True, refresh=True)
            self.wait_for(lambda: self.worker.status(OTHER) == "unknown")
            self.assertEqual(scan.call_count, 2)
            self.shutdown()
            self.assertEqual([call.args[:2] for call in write.call_args_list], [(NAME, True), (NAME, False)])
        self.assertIsNone(self.service._store)

    def test_discard_result_after_logout_while_reading(self):
        entered, leave = Event(), Event()
        def pause(names):
            entered.set()
            leave.wait(3)
            return {OTHER: (True, int(time.time()))}
        with patch.object(p._Folder, "scan", side_effect=pause):
            self.worker.update(self.service, True)
            self.assertTrue(entered.wait(3))
            self.worker.update()
            leave.set()
            self.shutdown()
        self.assertFalse(self.own.exists())
        self.assertEqual(self.worker.status(OTHER), "unknown")

    def test_manual_refresh_ages_cache_and_honors_backoff_without_blocking(self):
        self.remote.write_bytes(p._encode(True))
        self.worker.update(self.service, False)
        self.wait_for(lambda: self.worker.status(OTHER) == "online")
        self.worker._read_at -= 151
        self.assertEqual(self.worker.status(OTHER), "offline")
        self.remote.write_bytes(p._encode(False))
        self.worker.update(self.service, False, refresh=True)
        self.wait_for(lambda: self.worker._markers.get(OTHER, (None,))[0] is False)
        with patch.object(p._Folder, "scan", side_effect=UserSyncError("busy", retry_after=15)) as scan:
            self.worker.update(self.service, False, refresh=True)
            self.wait_for(lambda: self.worker.status(OTHER) == "unknown")
            self.assertGreater(self.worker._retry_at, time.monotonic() + 10)
            self.worker.update(self.service, True, refresh=True)
            self.shutdown()
            scan.assert_called_once()
        self.assertFalse(self.own.exists())
