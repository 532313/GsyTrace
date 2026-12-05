import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gsytrace.care.edgefall.fall_core import TemporalMLP
from gsytrace.care.edgefall_detector import EdgeFallCandidate, EdgeFallDetector


def person(lying=False, offset=0.0, confidence=0.9):
    if lying:
        box = [.35, .57, .79, .82]
        shoulder = [.48, .68]
        hip = [.62, .72]
    else:
        box = [.38, .22, .59, .82]
        shoulder = [.47, .37]
        hip = [.48, .52]
    points = [[0.5 + offset, 0.3, confidence] for _ in range(17)]
    for slot, midpoint in ((5, shoulder), (6, shoulder), (11, hip), (12, hip)):
        points[slot] = [midpoint[0] + offset, midpoint[1], confidence]
    for index in (0, 2):
        box[index] += offset
    return {"bbox": box, "keypoints": points, "score": 0.9}


def frame(stamp, *people):
    return {"t_ms": stamp, "width": 640, "height": 360, "people": list(people)}


class TestEdgeFallDetector(unittest.TestCase):
    def setUp(self):
        self.detector = EdgeFallDetector()

    def arm(self):
        self.detector.observe(frame(0, person()))
        self.assertTrue(self.detector.observe(frame(125, person())).standing)

    @patch.object(TemporalMLP, "update", return_value=(True, 0.95))
    def test_short_hold_requires_real_frames_and_emits_once(self, _):
        self.arm()
        first = self.detector.observe(frame(250, person(lying=True)))
        self.assertTrue(first.verifying)
        self.assertTrue(first.low)
        self.assertFalse(first.falls)
        # Two real observations are still insufficient even when 400 ms apart.
        self.assertFalse(self.detector.observe(frame(650, person(lying=True))).falls)
        result = self.detector.observe(frame(750, person(lying=True)))
        self.assertEqual(result.falls, (EdgeFallCandidate(1, 750, 250, 125),))
        self.assertEqual(result.tracks[0]["state"], "fallen")
        self.assertFalse(self.detector.observe(frame(875, person(lying=True))).falls)

    @patch.object(TemporalMLP, "update", return_value=(True, 0.95))
    def test_fast_recovery_has_no_event(self, _):
        self.arm()
        for stamp in (250, 375, 500, 625):
            self.assertFalse(self.detector.observe(frame(stamp, person(lying=True))).falls)
        result = self.detector.observe(frame(650, person()))
        self.assertFalse(result.falls)
        self.assertTrue(result.standing)
        self.assertEqual(result.tracks[0]["state"], "normal")

    @patch.object(TemporalMLP, "update", return_value=(False, 0.10))
    def test_lying_dwell_is_not_enough_without_the_temporal_vote(self, _):
        self.arm()
        for stamp in (250, 375, 500, 625, 750):
            result = self.detector.observe(frame(stamp, person(lying=True)))
            self.assertFalse(result.falls)
        self.assertTrue(result.tracks[0]["dwell_ready"])
        self.assertTrue(result.verifying)

    @patch.object(TemporalMLP, "update", return_value=(True, 0.95))
    def test_occlusion_preserves_identity_but_restarts_dwell(self, _):
        self.arm()
        self.detector.observe(frame(250, person(lying=True)))
        self.detector.observe(frame(400, person(lying=True)))
        missing = self.detector.observe(frame(525))
        self.assertTrue(missing.tracking)
        self.assertFalse(missing.has_person)
        self.assertFalse(missing.falls)
        for stamp in (650, 800, 1000):
            self.assertFalse(self.detector.observe(frame(stamp, person(lying=True))).falls)
        result = self.detector.observe(frame(1050, person(lying=True)))
        self.assertEqual(result.falls, (EdgeFallCandidate(1, 1050, 650, 125),))

    @patch.object(TemporalMLP, "update", return_value=(True, 0.95))
    def test_gap_or_uncertain_joints_cannot_count_toward_dwell(self, _):
        self.arm()
        self.detector.observe(frame(250, person(lying=True)))
        self.detector.observe(frame(375, person(lying=True)))
        self.assertFalse(self.detector.observe(frame(975, person(lying=True))).falls)
        uncertain = self.detector.observe(frame(1100, person(lying=True, confidence=0.4)))
        self.assertFalse(uncertain.low)
        self.assertFalse(uncertain.falls)

    @patch.object(TemporalMLP, "update", return_value=(True, 0.95))
    def test_location_deduplicates_reacquired_same_person(self, _):
        self.arm()
        for stamp in (250, 450):
            self.detector.observe(frame(stamp, person(lying=True)))
        self.assertTrue(self.detector.observe(frame(650, person(lying=True))).falls)
        result = self.detector.observe(frame(1500, person()))
        self.assertEqual(result.tracks[0]["track_id"], 2)
        for stamp in (1600, 1800, 2000):
            result = self.detector.observe(frame(stamp, person(lying=True)))
            self.assertFalse(result.falls)
        self.assertTrue(result.tracks[0]["duplicate"])

    @patch.object(TemporalMLP, "update", return_value=(True, 0.95))
    def test_track_verdicts_are_independent(self, _):
        self.detector.observe(frame(0, person(), person(offset=-0.3)))
        for stamp in (125, 325, 525):
            result = self.detector.observe(frame(stamp, person(lying=True), person(offset=-0.3)))
        self.assertEqual([candidate.track_id for candidate in result.falls], [1])
        self.assertEqual([item["state"] for item in result.tracks], ["fallen", "normal"])

    def test_verified_model_can_run_and_tracks_have_separate_histories(self):
        result = self.detector.observe(frame(0, person(), person(offset=-0.3)))
        self.assertFalse(result.falls)
        self.assertEqual(len(self.detector.states), 2)
        first, second = [state.temporal for state in self.detector.states.values()]
        self.assertIs(first.w1, second.w1)
        self.assertIsNot(first.frames, second.frames)
        self.assertEqual(len(first.frames), 1)
        self.assertEqual(len(second.frames), 1)
        self.assertTrue(0 <= first.probability < first.threshold)
        self.assertTrue(0 <= second.probability < second.threshold)
        template = self.detector.temporal
        self.detector.reset()
        self.assertIs(self.detector.temporal, template)
        self.assertFalse(self.detector.states)

    def test_rejects_changed_model_file(self):
        with tempfile.TemporaryDirectory() as folder:
            model = Path(folder) / "temporal-rk3576.npz"
            model.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                EdgeFallDetector(model)
