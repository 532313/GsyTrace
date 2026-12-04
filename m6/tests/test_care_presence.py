from datetime import datetime, timezone, timedelta
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from care_presence import Evidence, PresenceWindow


TZ = timezone(timedelta(hours=8))


def stamp(day, hour, minute=0):
    return int(datetime(2026, 12, day, hour, minute, tzinfo=TZ).timestamp())


class PresenceWindowTests(unittest.TestCase):
    def test_five_hours_may_cross_a_paused_night(self):
        clock = PresenceWindow(max_gap_s=60)
        start = stamp(4, 20)
        end = stamp(5, 11)
        for wall in range(start, end, 60):
            self.assertFalse(clock.observe(Evidence.EMPTY, wall-start, wall))
        self.assertTrue(clock.observe(Evidence.EMPTY, end-start, end))
        self.assertEqual(clock.elapsed_s, 5 * 3600)

    def test_presence_and_invalid_evidence_each_end_active_count(self):
        start = stamp(4, 12)
        for evidence in (Evidence.PRESENT, Evidence.UNKNOWN):
            with self.subTest(evidence=evidence):
                clock = PresenceWindow(duration_s=2)
                self.assertFalse(clock.observe(Evidence.EMPTY, 0, start))
                self.assertFalse(clock.observe(Evidence.EMPTY, 1, start + 1))
                self.assertFalse(clock.observe(evidence, 2, start + 2))
                self.assertEqual(clock.elapsed_s, 0)
                self.assertFalse(clock.observe(Evidence.EMPTY, 3, start + 3))
                self.assertFalse(clock.observe(Evidence.EMPTY, 4, start + 4))
                self.assertTrue(clock.observe(Evidence.EMPTY, 5, start + 5))

    def test_missing_frames_and_wall_clock_jump_restart_counting(self):
        start = stamp(4, 12)
        clock = PresenceWindow(duration_s=2)
        for elapsed, wall in ((0, 0), (1, 1), (5, 5), (6, 6), (7, 200)):
            self.assertFalse(clock.observe(Evidence.EMPTY, elapsed, start + wall))
        self.assertEqual(clock.elapsed_s, 0)

    def test_opening_boundary_counts_only_open_seconds(self):
        start = stamp(4, 8) - 1
        clock = PresenceWindow(duration_s=2)
        self.assertFalse(clock.observe(Evidence.EMPTY, 0, start))
        self.assertFalse(clock.observe(Evidence.EMPTY, 2, start + 2))
        self.assertTrue(clock.observe(Evidence.EMPTY, 3, start + 3))
