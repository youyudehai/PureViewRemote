"""Exercise Android's WSS-bound video datagrams without opening any sockets."""
import hmac
import pickle
import struct
import unittest
from unittest.mock import Mock, patch

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from mobile_video import MobileVideo
from udp_proto import (CODEC_AV1, CODEC_H264, CODEC_HEVC, FrameReassembler,
                       S_VIDEO_CHUNK, S_VIDEO_FEC, VIDEO_CHUNK_HDR)

PHONE = ("192.0.2.1", 1234)
OTHER = ("192.0.2.1", 1235)
IDR = b"\0\0\0\1\x65" + bytes(range(256)) * 16
DELTA = b"\0\0\1\x41delta"
NONCE = bytes(range(16))


def sign(secret, body):
    return body + hmac.digest(secret, body, "sha256")


def corrupt(data):
    return data[:-1] + bytes([data[-1] ^ 1])


class MobileTests(unittest.TestCase):
    def setUp(self):
        self.pacer = Mock()
        self.video = MobileVideo(self.pacer)
        self.addCleanup(self.video.close)
        offer = self.video.offer
        self.key = bytes.fromhex(offer["key"])
        self.proof = bytes.fromhex(offer["proof"])
        self.sid = bytes.fromhex(offer["id"])

    def probe(self, nonce=NONCE):
        return sign(self.proof, b"PV\x30" + self.sid + nonce)

    def challenge(self, now=1., nonce=NONCE):
        reply = self.video.handle(self.probe(nonce), PHONE, now)
        self.assertIsNotNone(reply)
        self.assertEqual(len(reply), 75)
        self.assertEqual(reply[:27], b"PV\xb0" + self.sid + nonce)
        self.assertEqual(reply, sign(self.proof, reply[:43]))
        return sign(self.proof, b"PV\x31" + reply[3:43])

    def connect(self):
        self.assertIsNone(self.video.handle(self.challenge(), PHONE, 1.1))
        self.assertTrue(self.video.ready)
        self.video.start(object())

    def send(self, data=IDR, key=True, codec=CODEC_H264, gen=1):
        return self.video.send(data, key, codec, gen, 0x100000007, 0x100000009, 60)

    def test_offer_is_unique_ephemeral_and_not_serializable(self):
        with self.assertRaises(TypeError):
            pickle.dumps(self.video)
        self.assertEqual(self.video.offer["type"], "mobile_offer")
        self.assertEqual(self.video.id, self.sid)
        self.assertEqual((len(self.sid), len(self.key), len(self.proof)), (8, 32, 32))
        self.assertNotEqual(self.key, self.proof)
        other = MobileVideo(Mock())
        self.addCleanup(other.close)
        for field in ("key", "proof", "id"):
            self.assertNotEqual(self.video.offer[field], other.offer[field])
            self.assertNotIn(self.video.offer[field], repr(self.video))
        self.assertIsNone(other.handle(self.probe(), PHONE, 0.))
        self.video.close()
        with self.assertRaises(RuntimeError):
            _ = self.video.offer

    def test_repairs_only_missing_original_ciphertext_on_confirmed_path(self):
        self.connect()
        with patch("mobile_video.time.monotonic", return_value=1) as clock:
            self.assertTrue(self.send(IDR * 4))
            self.assertEqual(self.video.last_id, 1)
            expected = [p for p in self.pacer.enqueue.call_args.args[1] if p[2] == S_VIDEO_CHUNK]
            for fid, parts in ((True, [0]), (1.0, [1]), (1, [True]), (2, [0]), (1, [1, 1]),
                               (1, [0.0]), (1, [-1]), (1, [len(expected)]), (1, "1"),
                               (1, [None]), (1, list(range(13))), (1, [])):
                self.video.repair(fid, parts, 1)
            self.video.repair(1, [0], 2)  # wrong stream
            self.pacer.enqueue_retransmit.assert_not_called()
            self.video.repair(1, [0, 8], 1)
            self.video.repair(1, [2], 1)  # rate limited
            self.pacer.enqueue_retransmit.assert_called_once_with(PHONE, [expected[0], expected[8]])
            clock.return_value = 1.1
            self.video.repair(1, [1], 1)
            clock.return_value = 1.2
            self.video.repair(1, [2], 1)  # at most twice per frame
            self.assertEqual(self.pacer.enqueue_retransmit.call_count, 2)
            self.assertTrue(self.send(DELTA, False))
            self.video.repair(2, [], 1)
            self.pacer.enqueue_retransmit.assert_called_with(PHONE, self.pacer.enqueue.call_args.args[1])
            clock.return_value = 1.4
            self.video.repair(2, [], 1)  # stale
            self.assertEqual(self.pacer.enqueue_retransmit.call_count, 3)
            self.assertEqual(self.video.last_id, 2)

    def test_repair_window_never_crosses_gop_generation_or_close(self):
        self.connect()
        with patch("mobile_video.time.monotonic", return_value=1):
            self.send()
            for _ in range(12):
                self.send(DELTA, False)
            self.assertLessEqual(len(self.video._cache), 12)
            self.video.repair(1, [0], 1)
            self.send()
            self.video.repair(13, [], 1)
            self.assertFalse(self.send(DELTA, False, gen=2))
            self.video.repair(14, [0], 2)
            self.send(gen=2)
            self.video.close()
            self.video.repair(15, [0], 2)
            self.assertEqual(self.video._stored, 0)
            self.pacer.enqueue_retransmit.assert_not_called()

    def test_no_response_to_unauthenticated_or_malformed_probes(self):
        valid = self.probe()
        for packet in (b"", valid[:-1], valid + b"!", corrupt(valid),
                       sign(self.proof, b"XX" + valid[2:27]),
                       sign(self.proof, b"PV\x32" + valid[3:27]),
                       sign(self.key, valid[:27]),
                       sign(self.proof, b"PV\x30" + corrupt(self.sid) + NONCE)):
            self.assertIsNone(self.video.handle(packet, PHONE, 1.))
        self.assertFalse(self.video.ready)
        self.challenge()  # Invalid probes cannot consume the challenge budget.

    def test_confirmation_binds_both_nonces_and_address_forever(self):
        self.video.start(object())
        self.assertFalse(self.send())
        confirm = self.challenge()
        self.assertFalse(self.send())
        for packet, addr in ((confirm, OTHER), (corrupt(confirm), PHONE),
                             (sign(self.proof, corrupt(confirm[:43])), PHONE),
                             (sign(self.proof, confirm[:11] + corrupt(NONCE) + confirm[27:43]), PHONE),
                             (sign(self.proof, b"PV\xb0" + confirm[3:43]), PHONE)):
            self.assertIsNone(self.video.handle(packet, addr, 1.1))
            self.assertFalse(self.video.ready)
        self.pacer.enqueue.assert_not_called()
        self.video.handle(confirm, PHONE, 1.2)
        self.assertTrue(self.video.ready)
        self.assertIsNone(self.video.handle(self.probe(corrupt(NONCE)), OTHER, 2.))
        self.assertIsNone(self.video.handle(confirm, OTHER, 2.))
        self.assertTrue(self.send())
        self.assertEqual(self.pacer.enqueue.call_args.args[0], [PHONE])

    def test_handshake_rate_expiry_and_replay_limits(self):
        confirm = self.challenge()
        self.assertIsNone(self.video.handle(self.probe(corrupt(NONCE)), OTHER, 1.01))
        self.assertIsNone(self.video.handle(self.probe(), OTHER, 1.3))
        self.assertIsNone(self.video.handle(confirm, PHONE, 3.))
        self.assertFalse(self.video.ready)
        self.assertIsNone(self.video.handle(self.probe(), PHONE, 3.1))
        retry = self.challenge(10.5, corrupt(NONCE))
        self.assertNotEqual(confirm[27:43], retry[27:43])
        self.assertIsNone(self.video.handle(retry, PHONE, 11.1))
        self.assertFalse(self.video.ready)
        self.assertIsNone(self.video.handle(self.probe(bytes(16)), PHONE, 12.))

    def test_start_close_and_delayed_confirm(self):
        confirm = self.challenge()
        self.challenge(1.3, corrupt(NONCE))
        self.video.handle(confirm, PHONE, 1.4)
        self.assertTrue(self.video.ready)
        self.assertFalse(self.send())
        sock = object()
        self.video.start(sock)
        self.video.start(sock)
        self.pacer.start.assert_called_once_with(sock)
        self.assertTrue(self.send())
        self.video.close()
        self.video.close()
        self.video.start(sock)
        self.video.handle(confirm, PHONE, 1.5)
        self.assertFalse(self.video.ready)
        self.assertFalse(self.send())
        self.pacer.start.assert_called_once()
        self.pacer.stop.assert_called_once()
        self.pacer.enqueue.assert_called_once()

    def test_fec_then_android_decryption_and_authenticated_header(self):
        self.connect()
        self.assertTrue(self.send(codec=CODEC_HEVC, gen=255))
        addr, packets, key, fps = self.pacer.enqueue.call_args.args
        self.assertEqual((addr, key, fps), ([PHONE], True, 60))
        self.assertTrue(any(packet[2] == S_VIDEO_FEC for packet in packets))
        self.assertTrue(all(len(packet) <= 1200 for packet in packets))
        self.assertNotIn(IDR[:128], b"".join(packets))
        # Lose the first data packet. Parity must repair the ciphertext/tag.
        self.assertEqual(packets[0][2], S_VIDEO_CHUNK)
        reassembler = FrameReassembler()
        frames = [frame for p in packets[1:] if (frame := reassembler.feed(p))]
        self.assertEqual(len(frames), 1)
        encrypted = frames[0].data
        aad = struct.pack(">BBII", 3, 255, 1, 7)
        iv = bytes(11) + b"\1"
        cipher = AESGCM(self.key)
        self.assertEqual(cipher.decrypt(iv, encrypted, aad),
                         struct.pack(">BBIIQ", 1, 1, 1, 7, 0x100000009) + IDR)
        for offset in (0, 1, 2, 6):
            changed = bytearray(aad)
            changed[offset] ^= 1
            with self.assertRaises(InvalidTag):
                cipher.decrypt(iv, encrypted, bytes(changed))
        with self.assertRaises(InvalidTag):
            cipher.decrypt(iv, corrupt(encrypted), aad)

    def test_generation_waits_for_idr_and_never_resets_nonce(self):
        self.connect()
        self.assertFalse(self.send(DELTA, False, gen=255))
        self.assertTrue(self.send(gen=255))
        self.assertTrue(self.send(DELTA, False, gen=255))
        packet = self.pacer.enqueue.call_args.args[1][0]
        encrypted = packet[VIDEO_CHUNK_HDR.size:]
        plain = AESGCM(self.key).decrypt(bytes(11) + b"\2", encrypted,
                                        struct.pack(">BBII", 0, 255, 2, 7))
        self.assertEqual(plain, struct.pack(">BBIIQ", 1, 0, 2, 7, 0x100000009) + DELTA)
        self.assertFalse(self.send(DELTA, False, gen=0))
        self.pacer.clear_pending.assert_called_once()
        self.assertTrue(self.send(gen=0))
        self.assertFalse(self.send(DELTA, False, CODEC_HEVC, 0))
        self.assertTrue(self.send(codec=CODEC_HEVC, gen=0))
        headers = [VIDEO_CHUNK_HDR.unpack_from(call.args[1][0])
                   for call in self.pacer.enqueue.call_args_list]
        self.assertEqual([h[2:5] for h in headers],
                         [(1, 255, 1), (0, 255, 2), (1, 0, 3), (3, 0, 4)])

    def test_drop_invalid_payload_and_stop_at_counter_limit(self):
        self.connect()
        for invalid in (b"", b"\0\0\1", b"\0\0\0\1", b"mp4"):
            self.assertFalse(self.send(invalid))
        self.assertFalse(self.send(codec=CODEC_AV1))
        self.pacer.enqueue.assert_not_called()
        self.video._fid = 0xFFFFFFFE
        self.assertTrue(self.send())
        self.assertFalse(self.send())
        self.assertFalse(self.video.ready)
        self.pacer.enqueue.assert_called_once()
        self.pacer.stop.assert_called_once()

    def test_failed_packetization_cannot_reuse_a_nonce(self):
        self.connect()
        with patch("mobile_video.pack_video_chunks", return_value=[]):
            self.assertFalse(self.send())
        self.assertFalse(self.send(DELTA, False))
        self.assertTrue(self.send())
        self.pacer.enqueue.assert_called_once()
        self.assertEqual(VIDEO_CHUNK_HDR.unpack_from(self.pacer.enqueue.call_args.args[1][0])[4], 2)
