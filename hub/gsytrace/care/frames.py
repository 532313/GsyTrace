"""RV1106 capture time, stream continuity and the single waiting JPEG."""
from collections import deque
from dataclasses import dataclass
from typing import Optional

from gsytrace.care.events import CareError

MAX_JPEG = 512 * 1024
MAX_AGE_MS = 1500
HEARTBEAT_TIMEOUT_S = 15
CLOCK_WINDOW_S = 60


@dataclass(frozen=True)
class Frame:
    boot: str
    stream: str
    us: int
    jpeg: bytes
    source: Optional[str]
    captured_ms: int
    received_ms: int
    received_at: float
    generation: int


class FrameInbox:
    """Called only under ContinuousCare's condition. Never waits for a consumer."""

    def __init__(self):
        self.anchor = self.stream = self.source = self.latest = None
        self.retired = deque(maxlen=16)
        self.retired_boots = deque(maxlen=8)
        self.clock_samples = deque(maxlen=32)
        self.last_us = self.generation = 0
        self.stats = dict(accepted=0, dropped=0, rejected_anchor=0,
                          rejected_future=0, rejected_stale=0, rejected_order=0)

    def discard(self):
        if self.latest is not None:
            self.stats['dropped'] += 1
            self.latest = None

    def _newer(self, boot, us, seen):
        if boot in self.retired_boots:
            return False
        if self.anchor is None:
            return True
        old_boot, old_us, old_seen = self.anchor
        # An older HTTP request can finish reading its body after a new boot.
        return seen >= old_seen and (boot != old_boot or us > old_us)

    def _continuous(self, boot, now):
        return (self.anchor is not None and self.anchor[0] == boot
                and now - self.anchor[2] <= HEARTBEAT_TIMEOUT_S)

    def note_clock(self, boot, us, now):
        """Return True when a new boot or heartbeat gap invalidates prior observations."""
        if not self._newer(boot, us, now):
            return False
        reset = self.anchor is not None and not self._continuous(boot, now)
        if reset:
            self.clock_samples.clear()
            self.discard()
            self.generation += 1
            if self.anchor[0] != boot:
                self.retired_boots.append(self.anchor[0])
                self.stream = self.source = None
                self.retired.clear()
                self.last_us = 0
        self.anchor = (boot, us, now)
        self.clock_samples.append((now, round(now * 1_000_000) - us))
        return reset

    def _check_age(self, age_ms):
        if age_ms < -250 or age_ms > MAX_AGE_MS:
            self.stats['rejected_future' if age_ms < -250 else 'rejected_stale'] += 1
            raise CareError(409, 'The frame timestamp is out of range.')

    def offer(self, boot, stream, us, jpeg, source, now, received_ms, clock=None):
        # Stage the clock until the entire frame passes validation. A rejected
        # request must never retire the active boot or corrupt its time offset.
        sample = clock is not None and self._newer(boot, *clock)
        if not sample and not self._continuous(boot, now):
            self.stats['rejected_anchor'] += 1
            raise CareError(409, 'Waiting for the camera board clock to sync.')
        if self.anchor is not None and boot == self.anchor[0] and (
                us // 1000 <= self.last_us // 1000 or stream in self.retired):
            self.stats['rejected_order'] += 1
            raise CareError(409, 'The frame is stale or duplicated.')

        # Arrival minus sender time includes one-way delay. Prefer the smallest
        # recent offset so one slow heartbeat cannot move newer images forward.
        offsets = []
        if sample:
            sent, arrival = clock
            self._check_age((sent - us) / 1000 + (now - arrival) * 1000)
            offsets.append(round(arrival * 1_000_000) - sent)
        if self._continuous(boot, clock[1] if sample else now):
            offsets.extend(offset for seen, offset in self.clock_samples if now - seen <= CLOCK_WINDOW_S)
        age_ms = (round(now * 1_000_000) - us - min(offsets)) / 1000
        self._check_age(age_ms)

        reset = sample and self.note_clock(boot, *clock)
        if self.stream is not None and (self.stream != stream or self.source != source):
            self.generation += 1
            reset = True
            if self.stream != stream:
                self.retired.append(self.stream)
        self.last_us, self.stream, self.source = us, stream, source
        self.discard()
        self.latest = Frame(boot, stream, us, jpeg, source, received_ms - round(age_ms),
                            received_ms, now, self.generation)
        self.stats['accepted'] += 1
        return reset

    def current(self, frame, now):
        age_ms = frame.received_ms - frame.captured_ms + (now - frame.received_at) * 1000
        return (self.generation == frame.generation and self._continuous(frame.boot, now)
                and age_ms <= MAX_AGE_MS)
