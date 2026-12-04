"""Shared temporal fall criteria for files and the continuous camera."""
import math
from dataclasses import dataclass


STANCE_MS = 250
MAX_DESCENT_MS = 1100
CONFIRM_MS = 400
CONFIRM_FRAMES = 3


@dataclass
class Body:
    hip_x: float
    hip_y: float
    shoulder_x: float
    shoulder_y: float
    standing: bool
    floor_y: float

    @property
    def torso_length(self):
        return math.hypot(self.hip_x - self.shoulder_x, self.hip_y - self.shoulder_y)

    @property
    def height(self):
        return self.floor_y - self.shoulder_y


def weak_duplicate(primary, other, aspect):
    """Ignore a weaker proposal only when its reliable head and shoulders agree."""
    if other['score'] >= .45 or primary['score'] - other['score'] < .18:
        return False
    a, b = primary['keypoints'], other['keypoints']

    def agrees(index):
        x, y, score = a[index]
        u, v, other_score = b[index]
        return min(score, other_score) >= .45 and math.hypot((x-u)*aspect, y-v) <= .035

    return agrees(5) and agrees(6) and sum(agrees(i) for i in range(5)) >= 3


def subject(people, aspect=1):
    """Reject a second plausible person; the runner also emits weak proposals."""
    plausible = []
    for person in people:
        points = person['keypoints']
        if (not math.isfinite(person['score']) or len(points) != 17
                or any(len(p) != 3 or not all(math.isfinite(v) for v in p) for p in points)):
            raise ValueError('invalid pose output')
        has_torso = (max(points[i][2] for i in (5, 6)) >= .45
                     and max(points[i][2] for i in (11, 12)) >= .45)
        if person['score'] >= .50 or has_torso:
            plausible.append(person)
    if len(people) == 1:
        return people[0]  # a brief low-confidence observation may be followed by recovery
    if plausible:
        strongest = max(plausible, key=lambda person: person['score'])
        if strongest['score'] >= .50 and all(
                person is strongest or weak_duplicate(strongest, person, aspect) for person in plausible):
            return strongest
    return None


def body(frame, person):
    points = person['keypoints']
    if person['score'] < .50 or any(points[i][2] < .45 for i in (5, 6, 11, 12)):
        return None
    # Work in units of frame height, so the angle is independent of the aspect ratio.
    def pair(left, right):
        return ((points[left][0] + points[right][0]) * .5 * frame['width'] / frame['height'],
                (points[left][1] + points[right][1]) * .5)
    sx, sy = pair(5, 6)
    hx, hy = pair(11, 12)
    kx, ky = pair(13, 14)
    ax, ay = pair(15, 16)
    torso = math.hypot(sx - hx, sy - hy)
    if torso < .025:
        return None
    legs_visible = all(points[i][2] >= .4 for i in (13, 14, 15, 16))
    standing = (legs_visible and hy - sy > 1.5 * abs(hx - sx)
                and ky - hy > .32 * torso and ay - ky > .32 * torso
                and abs(kx - hx) < (ky - hy) and abs(ax - kx) < (ay - ky))
    return Body(hx, hy, sx, sy, standing, ay)


def collapse_shape(item, upright):
    """Use both ends of the torso and allow rotation or foreshortening in the image."""
    height = upright.height
    shoulder_drop = (item.shoulder_y - upright.shoulder_y) / height
    hip_drop = (item.hip_y - upright.hip_y) / height
    center = ((item.shoulder_y + item.hip_y) / 2 - upright.shoulder_y) / height
    dx, dy = abs(item.hip_x - item.shoulder_x), abs(item.hip_y - item.shoulder_y)
    if (shoulder_drop >= .34 and hip_drop >= .20 and center >= .61
            and dx >= max(.12 * height, .93 * dy)):
        return 'rapid_drop_and_body_rotation'
    if (shoulder_drop >= .49 and hip_drop >= .27 and center >= .65
            and item.torso_length <= .75 * upright.torso_length):
        return 'rapid_drop_and_torso_foreshortening'
    return None


class FallSequence:
    """Confirm a rapid change from stable standing across several near-ground observations."""
    def __init__(self):
        self.last_t = None
        self.frames = self.usable = self.non_single = self.standing_frames = 0
        self.confirmed = self.confirmation_reason = None
        self.ever_low = self.lost_track = self.interrupted_low = False
        self.reset_track()

    def reset_track(self):
        self.previous = self.reference = self.standing_since = self.low_since = None
        self.low_frames = 0
        self.weak = False
        self.recovery_until = None

    def observe_standing(self, t, item):
        if not item.standing:
            self.standing_since = None
            return
        if self.standing_since is not None:
            anchor = self.standing_since[1]
            # An apparent upright silhouette can move down as it gets shorter.
            # During that motion keep the earlier stable reference for comparison.
            if (abs(item.shoulder_y - anchor.shoulder_y) > .08 * anchor.height
                    or abs(item.hip_y - anchor.hip_y) > .07 * anchor.height):
                self.standing_since = None
        if self.standing_since is None:
            self.standing_since = (t, item)
        if t - self.standing_since[0] >= STANCE_MS:
            self.reference = (t, item)
            self.standing_frames += 1
            self.standing_since = (t - STANCE_MS, item)

    def observe(self, frame, offset=0):
        if frame['width'] <= 0 or frame['height'] <= 0 or not math.isfinite(frame['t_ms']) or frame['t_ms'] < 0:
            raise ValueError('invalid source dimensions or timestamp')
        t = int(frame['t_ms']) + offset
        if self.last_t is not None and t <= self.last_t:
            raise ValueError('non-monotonic pose frames')
        if self.last_t is not None and t - self.last_t > 550:
            self.lost_track |= self.reference is not None
            self.reset_track()
        self.last_t = t
        self.frames += 1
        person = subject(frame['people'], frame['width'] / frame['height'])
        item = body(frame, person) if person is not None else None
        if item is None:
            if (person is not None and self.reference is not None and self.previous is not None
                    and t - self.previous[0] <= 350):
                self.weak = True
                self.interrupted_low |= self.low_since is not None
                self.standing_since = None
                return
            self.lost_track |= self.reference is not None
            self.non_single += int(person is None)
            self.reset_track()
            return
        self.usable += 1
        if self.reference is not None and self.previous is not None:
            previous_t, previous = self.previous
            height = self.reference[1].floor_y - self.reference[1].shoulder_y
            dt = (t - previous_t) / 1000
            travel = math.hypot(item.hip_x - previous.hip_x, item.hip_y - previous.hip_y)
            if self.weak:
                # Check both ends of the torso against the last reliable observation.
                # The missing interval contributes zero time to the required low hold.
                shoulder_travel = math.hypot(item.shoulder_x - previous.shoulder_x,
                                             item.shoulder_y - previous.shoulder_y)
                continuous = dt <= .35 and max(travel, shoulder_travel) <= height * (.08 + 1.5 * dt)
                if continuous:
                    if self.low_since is not None:
                        self.low_since = t
                        self.low_frames = 0
                    self.recovery_until = t + 250
            else:
                continuous = travel <= height * (.36 + 1.6 * dt)
            if not continuous:
                self.lost_track = True
                self.reset_track()
        self.weak = False
        self.previous = (t, item)
        if self.reference is not None:
            stood_at, upright = self.reference
            if self.low_since is not None or t - stood_at <= MAX_DESCENT_MS:
                reason = collapse_shape(item, upright)
                if reason is not None:
                    self.standing_since = None
                    if self.low_since is None:
                        self.low_since = t
                        self.ever_low = True
                    self.low_frames += 1
                    if (self.confirmed is None and self.low_frames >= CONFIRM_FRAMES
                            and t - self.low_since >= CONFIRM_MS):
                        self.confirmed, self.confirmation_reason = t, reason
                    return
        self.low_since = None
        self.low_frames = 0
        self.observe_standing(t, item)

    def result(self):
        if self.confirmed is not None:
            decision, reason = 'fall', self.confirmation_reason
        elif self.usable == 0 or self.non_single > self.frames / 2:
            decision, reason = 'unknown', 'insufficient_single_person_keypoints'
        elif self.standing_frames == 0:
            decision, reason = 'unknown', 'no_standing_reference'
        elif (self.lost_track or self.weak or self.interrupted_low
              or (self.recovery_until is not None and self.last_t < self.recovery_until)):
            decision, reason = 'unknown', 'interrupted_single_person_track'
        elif self.ever_low:
            decision, reason = 'clear', 'low_posture_not_sustained'
        else:
            decision, reason = 'clear', 'no_qualifying_rapid_drop'
        return dict(decision=decision, reason=reason, at_ms=self.confirmed,
                    frames=self.frames, usable=self.usable)
