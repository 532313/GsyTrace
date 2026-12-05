"""Adapt the pinned EdgeFallKit temporal detector to GsyTrace camera frames."""

import hashlib
import math
from collections import deque
from copy import copy
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Optional

from gsytrace.care.edgefall.fall_core import (
    Detection,
    FallConfig,
    FallDetector,
    IoUTracker,
    LocationCooldown,
    TemporalMLP,
    make_observation,
)
from gsytrace.care.sequence import CONFIRM_FRAMES, CONFIRM_MS

MODEL = Path(__file__).with_name("edgefall") / "temporal-rk3576.npz"
MODEL_SHA256 = "dadcb916135e7dec284fe51a49432573e5451ba9c921325df119fbd2e33ebd82"
MODEL_SIDE = 640
MIN_SCORE = 0.35
VISIBLE_SCORE = 0.50
DWELL_KEYPOINT_SCORE = 0.45
MAX_DWELL_GAP_MS = 550


@dataclass(frozen=True)
class EdgeFallCandidate:
    track_id: int
    observed_at_ms: int
    low_since_ms: int
    last_upright_ms: Optional[int]


@dataclass(frozen=True)
class EdgeFallObservation:
    tracking: bool = False
    has_person: bool = False
    standing: bool = False
    low: bool = False
    verifying: bool = False
    falls: tuple[EdgeFallCandidate, ...] = ()
    tracks: tuple[dict, ...] = ()


@dataclass
class TrackState:
    detector: FallDetector
    temporal: TemporalMLP
    low_since_ms: Optional[int] = None
    low_frames: int = 0
    last_low_ms: Optional[int] = None
    last_upright_ms: Optional[int] = None

    def observe_low(self, stamp, low):
        if not low:
            self.low_since_ms = self.last_low_ms = None
            self.low_frames = 0
            return False
        if self.last_low_ms is None or stamp - self.last_low_ms > MAX_DWELL_GAP_MS:
            self.low_since_ms = stamp
            self.low_frames = 0
        self.low_frames += 1
        self.last_low_ms = stamp
        return self.low_frames >= CONFIRM_FRAMES and stamp - self.low_since_ms >= CONFIRM_MS


def _detections(frame, width, height):
    """Convert original-image coordinates back to the pose model's letterbox."""
    ratio = MODEL_SIDE / max(width, height)
    scaled_width = min(MODEL_SIDE, max(1, int(width * ratio)))
    scaled_height = min(MODEL_SIDE, max(1, int(height * ratio)))
    left = (MODEL_SIDE - scaled_width) // 2
    top = (MODEL_SIDE - scaled_height) // 2
    people = []
    for person in frame["people"]:
        score, box, points = person["score"], person["bbox"], person["keypoints"]
        if (not 0 <= score <= 1 or len(box) != 4 or not all(0 <= v <= 1 for v in box)
                or len(points) != 17
                or any(len(p) != 3 or not all(0 <= v <= 1 for v in p) for p in points)):
            raise ValueError("invalid EdgeFallKit pose output")
        x1, y1, x2, y2 = box
        if score < MIN_SCORE or x1 >= x2 or y1 >= y2:
            continue
        people.append(Detection(
            [left + x1 * scaled_width, top + y1 * scaled_height,
             left + x2 * scaled_width, top + y2 * scaled_height],
            score,
            [[left + x * scaled_width, top + y * scaled_height, conf] for x, y, conf in points],
        ))
    return people


def _credible_low(obs, det, config):
    # These are visual lying cues, using independent real observations for dwell.
    if not (obs.valid and obs.torso_angle >= config.torso_angle and obs.aspect >= config.aspect):
        return False
    return all(max(det.keypoints[left][2], det.keypoints[right][2]) >= DWELL_KEYPOINT_SCORE
               for left, right in ((5, 6), (11, 12)))


class EdgeFallDetector:
    """One stream's tracker and detector states, sharing a single model load."""

    def __init__(self, model=MODEL):
        data = Path(model).read_bytes()
        if hashlib.sha256(data).hexdigest() != MODEL_SHA256:
            raise ValueError("EdgeFallKit temporal model SHA-256 mismatch")
        self.temporal = TemporalMLP(BytesIO(data))
        self.config = FallConfig()
        self.reset()

    def reset(self):
        self.tracker = IoUTracker(max_lost_sec=self.config.occlusion_grace)
        self.cooldown = LocationCooldown(10.0)
        self.states = {}
        self.last_ms = None
        self.dimensions = None

    def _new_track(self):
        temporal = copy(self.temporal)
        temporal.frames = deque()
        temporal.reset()
        return TrackState(FallDetector(self.config), temporal)

    def observe(self, frame):
        width, height = frame["width"], frame["height"]
        stamp = frame["t_ms"]
        if not (math.isfinite(width) and math.isfinite(height) and width > 0 and height > 0
                and math.isfinite(stamp) and stamp >= 0):
            raise ValueError("invalid source dimensions or timestamp")
        if self.last_ms is not None and stamp <= self.last_ms:
            raise ValueError("non-monotonic pose frames")
        detections = _detections(frame, width, height)
        if self.dimensions is not None and self.dimensions != (width, height):
            self.reset()
        self.dimensions = (width, height)
        self.last_ms = stamp
        now = stamp / 1000
        tracks = self.tracker.update(detections, now)
        for track_id in self.tracker.expired_ids:
            self.states.pop(track_id, None)
        visible_ids = {track.track_id for track in tracks if track.detection is not None}
        standing = low = verifying = False
        falls, details = [], []
        for track in tracks:
            track_id, det = track.track_id, track.detection
            state = self.states.get(track_id)
            if state is None:
                state = self.states[track_id] = self._new_track()
            obs = make_observation(det, now, MODEL_SIDE, MODEL_SIDE)
            credible_low = _credible_low(obs, det, self.config)
            dwell = state.observe_low(stamp, credible_low)
            pose = state.temporal.pose_frame(det, obs, MODEL_SIDE, MODEL_SIDE)
            positive, probability = state.temporal.update(pose, now)
            obs.temporal_available = True
            obs.temporal_probability = probability
            obs.temporal_positive = positive and dwell
            result = state.detector.update(obs)
            upright = obs.valid and result["features"]["upright_posture"]
            if upright:
                state.last_upright_ms = stamp
            duplicate = result["fall_event"] and self.cooldown.hit(track_id, track.box, now, visible_ids)
            if result["fall_event"] and not duplicate:
                self.cooldown.remember(track_id, track.box, now)
                falls.append(EdgeFallCandidate(track_id, stamp, state.low_since_ms, state.last_upright_ms))
            standing |= upright
            low |= credible_low
            verifying |= result["state"] == "suspected"
            details.append({"track_id": track_id, "visible": det is not None, "dwell_ready": dwell,
                            "model_positive": positive, "duplicate": duplicate, **result})
        return EdgeFallObservation(
            tracking=bool(tracks), has_person=any(det.score >= VISIBLE_SCORE for det in detections),
            standing=standing, low=low, verifying=verifying, falls=tuple(falls), tracks=tuple(details),
        )
