"""Count only monitored hours supported by a continuous sequence of observations."""
from datetime import datetime, timedelta, timezone
from enum import Enum


class Evidence(Enum):
    PRESENT = 'present'
    EMPTY = 'empty'
    UNKNOWN = 'unknown'


class PresenceWindow:
    def __init__(self, *, duration_s=5 * 3600, max_gap_s=3, tz=timezone(timedelta(hours=8))):
        self.duration_s = duration_s
        self.max_gap_s = max_gap_s
        self.tz = tz
        self.elapsed_s = 0
        self.previous = None

    def reset(self):
        self.elapsed_s = 0
        self.previous = None

    def monitored_time(self, wall_s):
        local = datetime.fromtimestamp(wall_s, tz=self.tz)
        day_s = (local.hour * 60 + local.minute) * 60 + local.second + local.microsecond / 1e6
        # Use elapsed open hours since an arbitrary day, excluding all nights.
        return local.toordinal() * (14 * 3600) + min(14 * 3600, max(0, day_s - 8 * 3600))

    def observe(self, evidence, monotonic_s, wall_s):
        if evidence is not Evidence.EMPTY:
            self.reset()
            return False
        previous = self.previous
        self.previous = (monotonic_s, wall_s)
        if previous is None:
            return False
        elapsed_s = monotonic_s - previous[0]
        wall_elapsed_s = wall_s - previous[1]
        if (not 0 < elapsed_s <= self.max_gap_s or not 0 < wall_elapsed_s <= self.max_gap_s):
            self.elapsed_s = 0
            return False
        open_s = self.monitored_time(wall_s) - self.monitored_time(previous[1])
        self.elapsed_s += elapsed_s * min(1, max(0, open_s / wall_elapsed_s))
        return self.elapsed_s >= self.duration_s
