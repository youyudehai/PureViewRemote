"""In-memory packet loss and reordering with the real host and receiver, no sockets."""

import struct
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mp4_parser import MediaSample
from udp_proto import (
    CODEC_AV1, C_NACK, FEC_GROUP_SIZE, MAGIC, MAX_CHUNK_PAYLOAD, REPAIR_WINDOW, S_VIDEO_CHUNK, S_VIDEO_FEC,
    FrameReassembler, pack_chunk_nack, pack_video_chunks, unpack_chunk_nack,
)
from udp_server import PureViewUdpServer, UdpClient


ADDR = ("192.0.2.1", 1000)


class RepairTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = 20.0
        clock = SimpleNamespace(monotonic=lambda: self.clock)
        self.enterContext(patch("udp_proto.time", clock))
        self.enterContext(patch("udp_server.time", clock))
        self.rx = FrameReassembler()
        self.host = PureViewUdpServer(SimpleNamespace(video=SimpleNamespace(config=SimpleNamespace(fps=60))))
        self.host._codec_id = CODEC_AV1  # pass synthetic data through unmodified
        self.host._pacer = Mock()
        self.host._transport = Mock()
        self.host.clients[ADDR] = UdpClient(ADDR, "test")
        self.decoded = []

    async def packets(self, key=False, size=7000):
        payload = bytes([(self.host._frame_id + 1) & 255]) * size
        self.host._pacer.enqueue.reset_mock()
        await self.host.on_video_frame(MediaSample(key, 0, payload, b""), 100)
        self.host._pacer.enqueue.assert_called_once()
        return self.host._pacer.enqueue.call_args.args[1]

    def feed(self, packets):
        for packet in packets:
            frame = self.rx.feed(packet)
            while frame is not None:
                self.decoded.append(frame.frame_id)
                self.assertEqual(frame.data, bytes([frame.frame_id & 255]) * len(frame.data))
                frame = self.rx.pop_ready()

    def repair(self):
        self.clock += 0.016
        miss = self.rx.get_missing_chunks()
        self.assertIsNotNone(miss)
        nack = pack_chunk_nack(*miss)
        self.host.on_datagram(nack, ADDR)
        self.host.on_datagram(nack, ADDR)
        self.host._pacer.enqueue_retransmit.assert_called_once()
        self.assertIsNone(self.rx.get_missing_chunks())
        addr, packets = self.host._pacer.enqueue_retransmit.call_args.args
        self.assertEqual(addr, ADDR)
        self.assertTrue(all(p[2] == S_VIDEO_CHUNK for p in packets))
        self.feed(packets)
        return miss

    def test_single_chunk_tail_overlaps_previous_parity_group(self):
        payload = b"".join(bytes([i + 1]) * MAX_CHUNK_PAYLOAD for i in range(FEC_GROUP_SIZE)) + b"tail"
        packets = pack_video_chunks(payload, 1, True, CODEC_AV1, 0, 100)
        self.assertEqual([p[2] for p in packets],
                         [S_VIDEO_CHUNK] * FEC_GROUP_SIZE + [S_VIDEO_FEC, S_VIDEO_CHUNK, S_VIDEO_FEC])
        # Drop the last full chunk and the short tail. Restoring the latter
        # needs the full chunk recovered by the first parity packet.
        for packet in packets[:FEC_GROUP_SIZE - 1]:
            self.assertIsNone(self.rx.feed(packet))
        self.assertIsNone(self.rx.feed(packets[FEC_GROUP_SIZE]))
        self.assertEqual(self.rx.feed(packets[-1]).data, payload)
        self.assertEqual(self.rx.fec_recoveries, 2)

    async def test_active_key_recovery_releases_all_dependent_frames_in_order(self):
        self.feed(await self.packets(True))
        key = await self.packets(True)
        self.feed(key[2:])  # two losses in one parity group, beyond FEC
        self.feed(await self.packets(size=12))  # one-packet fast path must not bypass key
        self.feed(await self.packets())
        self.assertTrue(self.rx.waiting_keyframe)
        self.assertEqual(self.decoded, [1])
        self.assertEqual(self.repair(), (2, [0, 1]))
        self.assertEqual(self.decoded, [1, 2, 3, 4])
        self.assertFalse(self.rx.waiting_keyframe)
        self.assertEqual(self.rx.incomplete_drops, 0)
        self.assertIsNone(self.rx.get_keyframe_progress())

    async def test_dependent_frame_repairs_need_no_new_idr(self):
        self.feed(await self.packets(True))
        delta = await self.packets()
        self.feed(delta[2:])
        self.feed(await self.packets())
        self.assertIsNone(self.rx.get_missing_chunks())  # reordering grace
        self.assertEqual(self.repair(), (2, [0, 1]))
        self.assertEqual(self.decoded, [1, 2, 3])
        self.feed(delta)
        self.assertEqual(self.decoded, [1, 2, 3])

    async def test_adjacent_losses_overlap_repairs_at_45ms_rtt(self):
        # Two consecutive 60 fps deltas lose two packets each in the same
        # parity group. Serial retries would miss the second 100 ms deadline.
        self.feed(await self.packets(True))
        frames = {10: (await self.packets(size=102400))[2:],
                  27: (await self.packets(size=102400))[2:],
                  44: await self.packets(size=102400)}
        start = self.clock
        requests, responses, sent = {}, {}, []
        for ms in range(130):
            self.clock = start + ms / 1000
            if ms in frames:
                self.feed(frames[ms])
            if ms in requests:
                resend = self.host._pacer.enqueue_retransmit
                resend.reset_mock()
                self.host.on_datagram(requests[ms], ADDR)
                resend.assert_called_once()
                responses[ms + 23] = resend.call_args.args[1]
            if ms in responses:
                self.feed(responses[ms])
            # Two receive-loop polls per retry interval, with 1 ms jitter.
            if ms >= 20 and (ms - 20) % 21 in (0, 10):
                miss = self.rx.get_missing_chunks()
                if miss is not None:
                    self.assertEqual(miss[1], [0, 1])
                    requests[ms + 22] = pack_chunk_nack(*miss)
                    sent.append((ms, miss[0]))
            if ms < 65:
                self.assertEqual(self.decoded, [1])
            if ms == 96:
                self.assertEqual(self.decoded, [1, 2, 3, 4])
        self.assertEqual([fid for _, fid in sent[:2]], [2, 3])
        self.assertTrue(all(b[0] - a[0] >= 20 for a, b in zip(sent, sent[1:])))
        self.assertEqual(self.decoded, [1, 2, 3, 4])
        self.assertEqual(self.rx.incomplete_drops, 0)

    async def test_adjacent_repairs_at_wrap_keep_per_frame_retry_limits(self):
        self.host._frame_id = 0xFFFFFFFD
        self.feed(await self.packets(True))
        first = await self.packets()
        self.feed(first[2:])
        self.clock += .012
        self.assertEqual(self.rx.get_missing_chunks(), (0xFFFFFFFF, [0, 1]))
        self.clock += .010
        second = await self.packets()
        self.feed(second[2:])
        self.clock += .011
        self.assertEqual(self.rx.get_missing_chunks(), (0, [0, 1]))
        self.clock += .021
        self.assertEqual(self.rx.get_missing_chunks(), (0xFFFFFFFF, [0, 1]))
        self.feed(first[:2])
        for _ in range(2):
            self.clock += .021
            self.assertEqual(self.rx.get_missing_chunks(), (0, [0, 1]))
        self.clock += .021
        self.assertIsNone(self.rx.get_missing_chunks())
        self.feed(second[:2])
        self.assertEqual(self.decoded, [0xFFFFFFFE, 0xFFFFFFFF, 0])

    async def test_no_speculative_repair_during_reordering_or_across_new_key(self):
        self.feed(await self.packets(True))
        self.feed((await self.packets())[2:])
        self.clock += .012
        self.assertEqual(self.rx.get_missing_chunks(), (2, [0, 1]))
        self.clock += .018
        self.feed((await self.packets())[2:])  # still inside reordering grace
        self.clock += .003
        self.assertEqual(self.rx.get_missing_chunks(), (2, [0, 1]))
        key = await self.packets(True)
        self.feed(key[2:])
        self.clock += .021
        self.assertEqual(self.rx.get_missing_chunks(), (4, [0, 1]))
        self.feed(key[:2])
        self.clock += .021
        self.assertIsNone(self.rx.get_missing_chunks())
        self.assertEqual(self.decoded, [1, 4])
        self.assertEqual(self.rx.incomplete_drops, 0)

    async def test_whole_missing_delta_and_out_of_order_packet(self):
        self.feed(await self.packets(True))
        await self.packets(size=500)  # completely absent, including FEC
        self.feed(await self.packets(size=400))
        self.assertEqual(self.repair()[0], 2)
        earlier = await self.packets()
        self.feed(await self.packets())
        self.feed(earlier[::-1])
        self.assertEqual(self.decoded, [1, 2, 3, 4, 5])
        self.assertEqual(self.rx.incomplete_drops, 0)

    async def test_new_key_supersedes_partial_delta_and_old_key_including_at_wrap(self):
        self.host._frame_id = 0xFFFFFFFC
        self.feed(await self.packets(True))
        delta = await self.packets()
        old = await self.packets(True)
        new = await self.packets(True)
        self.feed(delta[:1] + old[:1] + new[:1] + old[1:] + delta[1:] + new[1:])
        self.feed(await self.packets())
        self.assertEqual(self.decoded, [0xFFFFFFFD, 0, 1])
        self.assertFalse(self.rx.waiting_keyframe)
        self.assertIsNone(self.rx.get_missing_chunks())

    async def test_stale_legacy_nack_does_not_mute_playback_or_open_join_guard(self):
        nack = MAGIC + bytes([C_NACK]) + struct.pack(">I", 1)
        self.host.on_datagram(nack, ADDR)
        await self.host.on_video_frame(MediaSample(False, 0, b"pending", b""), 100)
        self.host._pacer.enqueue.assert_not_called()
        self.feed(await self.packets(True))
        self.host.on_datagram(nack, ADDR)
        self.feed(await self.packets())
        self.assertEqual(self.decoded, [1, 2])

    async def test_unrepaired_gap_is_bounded_and_next_key_resumes_immediately(self):
        self.feed(await self.packets(True))
        delta = await self.packets()
        self.feed(delta[2:])
        for _ in range(3):
            self.clock += 0.022
            self.assertEqual(self.rx.get_missing_chunks(), (2, [0, 1]))
        self.clock += 0.022
        self.assertIsNone(self.rx.get_missing_chunks())
        self.clock += 0.020
        self.assertIsNone(self.rx.get_missing_chunks())
        self.assertTrue(self.rx.waiting_keyframe)
        self.feed(delta + await self.packets())
        self.feed(await self.packets(True))
        self.assertEqual(self.decoded, [1, 4])
        self.assertEqual(self.rx.incomplete_drops, 1)

    async def test_no_replay_to_new_login_even_if_address_reused(self):
        self.feed(await self.packets(True))
        self.host.clients[ADDR] = UdpClient(ADDR, "second viewer")
        self.host.on_datagram(pack_chunk_nack(1, [0]), ADDR)
        self.host._pacer.enqueue_retransmit.assert_not_called()

    async def test_late_repair_cannot_revive_an_expired_frame_between_polls(self):
        key = await self.packets(True)
        self.feed(key[:1])
        self.clock += 0.4
        self.feed(key[1:] + key)
        self.feed(await self.packets(True))
        delta = await self.packets()
        self.feed(delta[:1])
        self.clock += 0.2
        self.feed(delta[1:])
        self.assertEqual(self.decoded, [2])
        self.assertTrue(self.rx.waiting_keyframe)

    async def test_bounded_reordering_window_never_releases_broken_reference_chain(self):
        self.feed(await self.packets(True))
        await self.packets()
        for _ in range(REPAIR_WINDOW + 1):
            self.feed(await self.packets(size=1))
        self.assertEqual(self.decoded, [1])
        self.assertTrue(self.rx.waiting_keyframe)
        self.assertFalse(self.rx._frames)
        self.feed(await self.packets(True, size=1))
        self.assertEqual(self.decoded, [1, REPAIR_WINDOW + 4])

    async def test_key_survives_bounded_cache_rollover_and_deltas_expire(self):
        await self.packets(True)
        for _ in range(REPAIR_WINDOW + 2):
            await self.packets()
        self.assertEqual(len(self.host._repair_cache), REPAIR_WINDOW + 1)
        self.host.on_datagram(pack_chunk_nack(2, [0]), ADDR)
        self.clock += 0.160
        self.host.on_datagram(pack_chunk_nack(self.host._frame_id, [0]), ADDR)
        self.host._pacer.enqueue_retransmit.assert_not_called()
        self.host.on_datagram(pack_chunk_nack(1, [0, 0]), ADDR)
        self.host._pacer.enqueue_retransmit.assert_called_once()
        self.assertEqual(len(self.host._pacer.enqueue_retransmit.call_args.args[1]), 1)
        self.host.clear_video_queue()
        self.assertFalse(self.host._repair_cache)

    async def test_new_stream_cannot_receive_delayed_repair_from_previous_stream(self):
        old = await self.packets(True)
        self.feed(old[1:2])
        fresh = pack_video_chunks(b"\x02" * 4000, 2, True, CODEC_AV1, 1, 100)
        self.feed(fresh[:1] + old + fresh[1:])
        self.assertEqual(self.decoded, [2])
        self.assertIsNone(self.rx.get_missing_chunks())

    def test_malformed_or_oversized_nacks_rejected(self):
        self.assertIsNone(unpack_chunk_nack(struct.pack(">IH", 10, 49) + bytes(98)))
        self.assertIsNone(unpack_chunk_nack(struct.pack(">IH", 10, 2) + bytes(2)))
        self.assertIsNone(unpack_chunk_nack(struct.pack(">IH", 10, 1) + bytes(4)))
