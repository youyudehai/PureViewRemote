"""Automatic routing policy with synthetic one-second viewer and mesh observations."""
import unittest

from node_metrics import NodeMetric
from playback_health import LOCAL, LOSS, POOR, REPORT, STALL, UNKNOWN_RTT
from route_advisor import Reason, RouteAdvisor


LINKS = {1: NodeMetric(5, 0), 2: NodeMetric(22, 0)}


def report(flags=0, *, rtt=8, gap=17, smooth=100, repairs=0):
    return REPORT.pack(b"Q", flags, rtt, gap, smooth, repairs)


CLEAN = report()
STALLING = report(STALL | POOR, gap=560, smooth=46)
STUTTER = [CLEAN, STALLING, CLEAN, CLEAN, STALLING, CLEAN]
REPAIRS = report(POOR | LOSS, gap=90, smooth=43, repairs=3)


class RouteAdvisorTests(unittest.TestCase):
    def setUp(self):
        self.advisor = RouteAdvisor()

    def window(self, samples, *, links=LINKS, base=1, pinned=0, start=0):
        """Exercise only the public worker interface, including slower CLI polling."""
        for offset, packet in enumerate(samples):
            if offset % 3 == 0:
                self.advisor.observe(start + offset, base, links, pinned)
            self.advisor.report(packet, start + offset + 1)
        return self.advisor.decide(start + len(samples))

    def trial(self):
        plan = self.window(STUTTER)
        self.assertEqual((plan.source, plan.target, plan.reason), (1, 2, Reason.STUTTER))
        self.advisor.committed(plan, 7)

    def test_good_playback_does_not_chase_a_lower_first_hop_ping(self):
        links = {1: NodeMetric(58, 0), 2: NodeMetric(4, 0)}
        self.assertIsNone(self.window([report(rtt=70)] * 12, links=links))

    def test_low_rtt_with_repeated_stalls_favors_a_cleaner_moderately_slower_node(self):
        # No missing-packet reports: a TCP relay may hide its internal retransmits.
        links = {1: NodeMetric(4, 0), 2: NodeMetric(5, 0.9), 3: NodeMetric(21, 0),
                 4: NodeMetric(32, 0), 5: NodeMetric(2, 3)}
        plan = self.window(STUTTER, links=links)
        self.assertEqual((plan.source, plan.target, plan.reason), (1, 3, Reason.STUTTER))

    def test_loss_and_low_presentation_rate_can_trigger_without_a_long_freeze(self):
        plan = self.window([REPAIRS, CLEAN] * 3)
        self.assertEqual((plan.target, plan.reason), (2, Reason.LOSS))
        # A stable 30 Hz renderer on a faster source alone is not network loss.
        self.advisor = RouteAdvisor()
        under_target = [report(POOR, smooth=50, gap=34)] * 6
        self.assertIsNone(self.window(under_target))
        links = {1: NodeMetric(4, 4.5), 2: NodeMetric(25, 0.1)}
        plan = self.window(under_target, links=links, start=6)
        self.assertEqual((plan.target, plan.reason), (2, Reason.LOSS))

    def test_high_end_to_end_delay_needs_realistic_entry_improvement(self):
        slow = [report(rtt=180)] * 6
        self.assertIsNone(self.window(slow, links={1: NodeMetric(50, 0), 2: NodeMetric(43, 0)}))
        links = {1: NodeMetric(50, 0), 2: NodeMetric(17, 0)}
        self.assertEqual(self.window(slow, start=6, links=links).reason, Reason.DELAY)
        self.advisor = RouteAdvisor()
        self.assertIsNone(self.window([report(rtt=UNKNOWN_RTT)] * 6, links=links))

    def test_no_switch_for_one_pause_old_stalls_local_bottleneck_or_sparse_reports(self):
        for packets in (
            [CLEAN] * 5 + [STALLING],
            [STALLING] * 2 + [CLEAN] * 4,
            [STALLING] * 4 + [report(LOCAL | STALL), STALLING],
            [STALLING] * 5 + [b"Q", b"X" + STALLING[1:], report(128), report(smooth=101)],
        ):
            with self.subTest(samples=packets):
                self.advisor = RouteAdvisor()
                self.assertIsNone(self.window(packets))
        self.advisor = RouteAdvisor()
        self.assertIsNone(self.window([STALLING] * 5))
        for _ in range(10):
            self.advisor.report(STALLING, 5.1)
        self.assertIsNone(self.advisor.decide(5.1))
        self.advisor.observe(8, 1, LINKS, 0)
        self.advisor.report(STALLING, 8)
        self.assertIsNone(self.advisor.decide(8))

    def test_unverified_route_or_unmeasured_unsafe_alternatives_do_not_trigger(self):
        for base, metrics in (
            (None, LINKS), (1, {2: LINKS[2]}), (1, {1: LINKS[1]}),
            (1, {1: LINKS[1], 2: NodeMetric(110, 0), 3: NodeMetric(7, 15)}),
        ):
            with self.subTest(base=base, links=metrics):
                self.advisor = RouteAdvisor()
                self.assertIsNone(self.window(STUTTER, base=base, links=metrics))

    def test_link_requires_two_recent_snapshots_and_cannot_inherit_another_paths_samples(self):
        self.advisor.observe(0, 1, {1: LINKS[1]}, 0)
        for second, packet in enumerate(STUTTER, 1):
            self.advisor.report(packet, second)
        self.advisor.observe(6, 1, LINKS, 0)
        self.assertIsNone(self.advisor.decide(6))
        self.advisor.observe(7, 2, LINKS, 0)
        self.assertIsNone(self.advisor.decide(7))
        # Recent media cannot make a stale CLI snapshot trustworthy.
        for second, packet in enumerate(STUTTER, 8):
            self.advisor.report(packet, second)
        self.assertIsNone(self.advisor.decide(13))

    def test_p2p_is_preserved_and_returns_only_after_two_confirmations(self):
        self.assertIsNone(self.window([STALLING] * 9, base=0))
        self.advisor.observe(10, 0, LINKS, 0)
        self.assertIsNone(self.advisor.decide(10))
        self.advisor = RouteAdvisor()
        self.trial()
        self.advisor.observe(8, 0, LINKS, 2)
        self.assertIsNone(self.advisor.decide(8))
        self.advisor.observe(10, 0, LINKS, 2)
        plan = self.advisor.decide(10)
        self.assertEqual((plan.source, plan.target, plan.reason), (2, 0, Reason.DIRECT))

    def test_unchanged_bad_trial_rolls_back_only_if_old_route_is_usable(self):
        self.trial()
        restore = self.window(STUTTER, start=8, pinned=2)
        self.assertEqual((restore.source, restore.target, restore.reason), (2, 1, Reason.RESTORE))
        self.advisor.committed(restore, 15)
        self.assertIsNone(self.window(STUTTER, start=16))
        self.advisor = RouteAdvisor()
        self.trial()
        self.assertIsNone(self.window(STUTTER, start=8, pinned=2, links={2: LINKS[2]}))

    def test_immediate_route_refresh_on_return_to_original_mesh_keeps_live_trial(self):
        # The original mesh already provides node 1, so no new process is needed.
        plan = self.window(STUTTER, pinned=2)
        self.assertEqual((plan.source, plan.target), (2, 1))
        self.advisor.observe(6, 1, LINKS, 2)
        self.advisor.committed(plan, 6.2)
        # The launcher refreshes the title immediately, <1 s after the last
        # snapshot. This cannot count as a fresh heartbeat or cancel the trial.
        restore = self.window(STUTTER, start=6.3)
        self.assertIsNotNone(restore)
        self.assertEqual((restore.source, restore.target, restore.reason), (1, 2, Reason.RESTORE))

    def test_delay_only_trial_rolls_back_when_real_rtt_is_worse_even_below_180ms(self):
        links = {1: NodeMetric(50, 0), 2: NodeMetric(17, 0)}
        plan = self.window([report(rtt=140)] * 6, links=links)
        self.assertEqual(plan.reason, Reason.DELAY)
        self.advisor.committed(plan, 7)
        restore = self.window([report(rtt=170)] * 6, links=links, pinned=2, start=8)
        self.assertIsNotNone(restore)
        self.assertEqual((restore.source, restore.target, restore.reason), (2, 1, Reason.RESTORE))

    def test_improved_trial_keeps_new_node_and_cooldown_prevents_ping_pong(self):
        self.trial()
        links = LINKS | {3: NodeMetric(28, 0)}
        self.assertIsNone(self.window([report(rtt=40)] * 6, start=8, links=links, pinned=2))
        self.assertIsNone(self.window(STUTTER, start=14, links=links, pinned=2))
        # Keep observations fresh throughout cooldown. After it expires the
        # recently abandoned node remains excluded even if its RTT is lowest.
        self.assertIsNone(self.window([CLEAN] * 12, start=20, links=links, pinned=2))
        plan = self.window(STUTTER, start=32, links=links, pinned=2)
        self.assertEqual((plan.source, plan.target, plan.reason), (2, 3, Reason.STUTTER))

    def test_materially_shorter_pauses_still_count_as_improvement(self):
        self.trial()
        shorter = report(STALL, rtt=35, gap=260, smooth=75)
        self.assertIsNone(self.window([CLEAN, shorter, CLEAN] * 2, start=8, pinned=2))

    def test_a_single_recovered_heartbeat_snapshot_does_not_hide_previous_loss(self):
        self.advisor.observe(0, 1, {1: LINKS[1], 2: NodeMetric(22, 12)}, 0)
        for second, packet in enumerate(STUTTER, 1):
            self.advisor.report(packet, second)
            if second == 3:
                self.advisor.observe(second, 1, LINKS, 0)
        self.assertIsNone(self.advisor.decide(6))
        self.advisor.observe(6, 1, LINKS, 0)
        self.assertEqual(self.advisor.decide(6).target, 2)

    def test_failed_attempt_is_backed_off_and_another_node_can_be_tried(self):
        links = LINKS | {3: NodeMetric(25, 0)}
        plan = self.window(STUTTER, links=links)
        self.assertEqual(plan.target, 2)
        self.advisor.failed(plan, 6)
        self.assertIsNone(self.window(STUTTER, links=links, start=6))
        plan = self.window(STUTTER, links=links, start=12)
        self.assertEqual((plan.source, plan.target), (1, 3))
