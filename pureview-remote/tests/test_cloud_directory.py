"""Offline integrity, schema and convergence checks for the device directory."""

import itertools
import json
import unittest
from unittest.mock import patch

import cloud_directory as directory
from cloud_errors import UserSyncError


A, B, C = ("a" * 32, "b" * 32, "c" * 32)
HOME, OFFICE = "12345678", "98765432"


def filename(writer):
    return f"pv1-{writer}.pvault"


def account_name(writer):
    return f"pva1-{writer}.pvlist"


class AccountDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.home = directory.change({}, HOME, "家里的电脑")
        self.file = directory.account_seal(A, self.home)

    def test_plain_metadata_only_and_no_key_handling(self):
        with (patch.object(directory, "new_key", side_effect=AssertionError),
              patch.object(directory, "_cipher", side_effect=AssertionError),
              patch.object(directory, "clean_key", side_effect=AssertionError)):
            blob = directory.account_seal(A, self.home)
            self.assertEqual(json.loads(blob.decode("utf-8")), {
                "schema": "PureViewRemote/account-directory", "version": 1,
                "writer": A, "records": {HOME: {"seq": 1, "label": "家里的电脑"}},
            })
            self.assertEqual(directory.account_merge({account_name(A): blob}), self.home)
            self.assertEqual(directory.account_merge({}), {})

    def test_merge_prefers_deletions_then_writer_then_later_edits(self):
        edits = {A: None, B: "书房", C: "客厅"}
        files = {account_name(w): directory.account_seal(w, directory.change(self.home, HOME, label))
                 for w, label in edits.items()}
        for order in itertools.permutations(files):
            merged = directory.account_merge({name: files[name] for name in order})
            self.assertEqual(merged, {HOME: {"seq": 2, "label": None}})
        del files[account_name(A)]
        self.assertEqual(directory.devices(directory.account_merge(files)), {HOME: "客厅"})
        later = directory.change(merged, HOME, "办公室")
        files[account_name(A)] = directory.account_seal(A, later)
        self.assertEqual(directory.account_merge(files), later)

    def test_reject_mixed_namespaces_and_wrong_writer(self):
        key = directory.new_key()
        encrypted = directory.seal(key, B, self.home)
        both = {account_name(A): self.file, filename(B): encrypted}
        with self.assertRaises(UserSyncError):
            directory.merge(key, both)
        with self.assertRaises(UserSyncError):
            directory.merge(key, {filename(A): self.file})
        for files in (both, {account_name(B): self.file}, {account_name(B): encrypted},
                      {filename(A): self.file}, {account_name(A).upper(): self.file},
                      {account_name(A): self.file, account_name(B): None}):
            with self.assertRaises(UserSyncError):
                directory.account_merge(files)

    def test_reject_extra_fields_bad_values_and_duplicate_keys(self):
        doc = json.loads(self.file)
        bad_rows = [
            {HOME: {"seq": True, "label": "电脑"}},
            {HOME: {"seq": 2**63, "label": None}},
            {HOME: {"seq": 1, "label": "A\u202eB"}},
            {HOME: {"seq": 1, "label": " 电脑"}},
            {"PV-12345678-111111": self.home[HOME]},
            [], None,
        ]
        secret = "must-not-sync"
        for field in ("key", "cache", "password", "auth_code", "protected_credential", "private_key", "token"):
            bad_rows.append({HOME: {**self.home[HOME], field: secret}})
        invalid = [dict(doc, records=rows) for rows in bad_rows]
        for rows in bad_rows:
            with self.assertRaises(UserSyncError):
                directory.account_seal(A, rows)
        invalid.extend([{}, {**doc, "password": secret}, dict(doc, version=True), dict(doc, version=1.0),
                        dict(doc, version=2), dict(doc, schema="unexpected"), dict(doc, writer=B)])
        malformed = [json.dumps(obj).encode() for obj in invalid]
        malformed += [b"\xff", b"[]", self.file[:-1], b"[" * 2000 + b"]" * 2000,
                      self.file.replace(b'"writer":', b'"writer":"must-not-sync","writer":'),
                      self.file.replace(b'"seq":', b'"seq":8,"seq":'),
                      self.file.replace(b'"label":', b'"label":"must-not-sync","label":')]
        for blob in malformed:
            with self.assertRaises(UserSyncError) as error:
                directory.account_merge({account_name(A): blob})
            self.assertNotIn(secret, str(error.exception))

    def test_writer_file_and_byte_limits(self):
        for writer in (None, A.upper(), A + "0", "../" + A, "z" * 32):
            with self.assertRaises(UserSyncError):
                directory.account_seal(writer, self.home)
        huge = {f"{i:08d}": {"seq": i + 1, "label": "家" * 32} for i in range(600)}
        with self.assertRaises(UserSyncError):
            directory.account_seal(A, huge)
        at_limit = self.file.ljust(65536)
        self.assertEqual(directory.account_merge({account_name(A): at_limit}), self.home)
        with self.assertRaises(UserSyncError):
            directory.account_merge({account_name(A): at_limit + b" "})
        files = {account_name(w): directory.account_seal(w, self.home)
                 for w in (f"{n:032x}" for n in range(64))}
        self.assertEqual(directory.account_merge(files), self.home)
        files[account_name(A)] = self.file
        with self.assertRaises(UserSyncError):
            directory.account_merge(files)


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        self.key = directory.new_key()
        self.home = directory.change({}, HOME, "  家里的电脑  ")

    def test_copyable_key_and_strict_alphabet(self):
        key = self.key
        self.assertRegex(key, r"^[A-Z2-7]{4}(?:-[A-Z2-7]{4}){7}$")
        self.assertNotEqual(directory.new_key(), key)
        self.assertEqual(directory.clean_key(key.replace("-", "")), key)
        self.assertEqual(directory.clean_key(key.lower().replace("-", " \n")), key)
        for bad in ("", "A" * 31, "A" * 33, "A" * 31 + "0", "Ａ" * 32, None, b"A" * 32):
            with self.subTest(bad=bad), self.assertRaises(UserSyncError):
                directory.clean_key(bad)

    def test_round_trip_fresh_nonce_and_no_plaintext(self):
        first = directory.seal(self.key, A, self.home)
        second = directory.seal(self.key, A, self.home)
        self.assertNotEqual(first, second)
        for value in (self.key, HOME, "家里的电脑"):
            self.assertNotIn(value.encode(), first)
        recovered = directory.merge(self.key.lower(), {filename(A): first})
        self.assertEqual(recovered, self.home)
        self.assertEqual(directory.devices(recovered), {HOME: "家里的电脑"})
        self.assertEqual(directory.merge(self.key, {}), {})

    def test_bad_key_tamper_rename_or_truncation_aborts_entire_read(self):
        first = directory.seal(self.key, A, self.home)
        other = directory.seal(self.key, B, self.home)
        invalid = (directory.seal(directory.new_key(), B, self.home), first, other[:-1],
                   other[:-1] + bytes([other[-1] ^ 1]), other[:10], b"x" * 65537, None)
        for blob in invalid:
            with self.assertRaises(UserSyncError) as error:
                directory.merge(self.key, {filename(A): first, filename(B): blob})
            self.assertFalse(error.exception.retryable)
            for secret in (self.key, HOME, "家里的电脑"):
                self.assertNotIn(secret, str(error.exception))

    def test_counter_advances_from_all_devices_and_preserves_input(self):
        next_view = directory.change(self.home, OFFICE, "办公室")
        removed = directory.change(next_view, HOME, None)
        self.assertEqual(removed[HOME], {"seq": 3, "label": None})
        self.assertEqual(directory.devices(removed), {OFFICE: "办公室"})
        self.assertEqual(next_view[HOME], {"seq": 1, "label": "家里的电脑"})
        next_view[HOME]["label"] = "重命名"
        self.assertEqual(self.home, {HOME: {"seq": 1, "label": "家里的电脑"}})

    def test_concurrent_edits_converge_then_explicit_readd_wins(self):
        # All replicas saw a previous value and edited it independently.
        states = {A: directory.change(self.home, HOME, None),
                  B: directory.change(self.home, HOME, "书房"),
                  C: directory.change(self.home, HOME, "客厅")}
        states[B] = directory.change(states[B], OFFICE, "办公室")
        files = {filename(w): directory.seal(self.key, w, rows) for w, rows in states.items()}
        for order in itertools.permutations(files):
            merged = directory.merge(self.key, {name: files[name] for name in order})
            self.assertEqual(directory.devices(merged), {OFFICE: "办公室"})
            self.assertEqual(merged[HOME], states[A][HOME])
        # With no deletion, the larger writer ID wins ties.
        renamed = directory.merge(self.key, {filename(w): files[filename(w)] for w in (C, B)})
        self.assertEqual(renamed[HOME]["label"], "客厅")
        readded = directory.change(merged, HOME, "家用电脑")
        files[filename(C)] = directory.seal(self.key, C, {HOME: readded[HOME]})
        self.assertEqual(directory.merge(self.key, files), readded)

    def test_reject_pairing_tokens_and_invalid_labels(self):
        for did in ("", None, "123", "１２３４", "1234 5678", "abcd", "PV-12345678-123456",
                    "12345678:123456", "A" * 33, 12345678):
            with self.subTest(did=did), self.assertRaises(UserSyncError):
                directory.change(self.home, did, "电脑")
        for label in ("", "   ", "家" * 33, "家\n里", "家\u202e里", "\x00", 1234, {}):
            with self.subTest(label=label), self.assertRaises(UserSyncError):
                directory.change(self.home, HOME, label)
        self.assertEqual(directory.change({}, HOME, "家" * 32)[HOME]["label"], "家" * 32)

    def test_no_extra_fields_or_ambiguous_counters(self):
        invalid = [None, [], {HOME: None}, {HOME: {}}, {HOME: {"seq": 1, "label": "  家  "}}]
        for field in ("password", "auth_code", "protected_credential", "private_key", "token"):
            invalid.append({HOME: {**self.home[HOME], field: "must-not-sync"}})
        for seq in (True, 0, -1, 1.0, 2**63, None, "1"):
            invalid.append({HOME: {"seq": seq, "label": "家"}})
        for records in invalid:
            with self.subTest(records=records), self.assertRaises(UserSyncError):
                directory.seal(self.key, A, records)

    def test_invalid_authenticated_documents_are_rejected(self):
        for encoded in ("", "[]", "null", '{"12345678":{"seq":1,"seq":2,"label":"家"}}',
                        '{"12345678":{"seq":1,"label":"家","auth_code":"123456"}}',
                        '{"12345678":{"seq":false,"label":null}}', "[" * 2000 + "]" * 2000):
            # Simulate a malformed payload from an otherwise authorized peer.
            with patch.object(directory.json, "dumps", return_value=encoded):
                blob = directory.seal(self.key, A, self.home)
            with self.assertRaises(UserSyncError):
                directory.merge(self.key, {filename(A): blob})

    def test_writer_and_size_limits(self):
        for bad in (A.upper(), A[1:], A + "\n", "../" + A, "z" * 32, None):
            with self.assertRaises(UserSyncError):
                directory.seal(self.key, bad, self.home)
            with self.assertRaises(UserSyncError):
                directory.merge(self.key, {filename(bad): b"x" * 48})
        huge = {f"{n:08d}": {"seq": n + 1, "label": "家" * 32} for n in range(600)}
        with self.assertRaises(UserSyncError):
            directory.seal(self.key, A, huge)
        files = {filename(w): directory.seal(self.key, w, self.home)
                 for w in (f"{n:032x}" for n in range(64))}
        self.assertEqual(directory.merge(self.key, files), self.home)
        files[filename(A)] = directory.seal(self.key, A, self.home)
        with self.assertRaises(UserSyncError):
            directory.merge(self.key, files)
