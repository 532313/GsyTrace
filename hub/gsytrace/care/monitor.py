"""Track camera absence and confirm completed episodes with the local language model."""
import sqlite3
import subprocess
import threading
import time
from uuid import uuid4

from gsytrace.care.presence import Evidence, PresenceWindow
from gsytrace.care.semantics import verify_empty


ABSENCE_ANNOTATION = (
    "摄像头画面持续可判读。在计入的看护时段内，画面中一直没有检测到人，已经达到规定的累计时长。"
)


class CareMonitor:
    """Own one pending absence query. The provider must bound each call."""

    def __init__(self, store, generate, *, presence=None, clock=time.monotonic):
        self.store = store
        self.generate = generate
        self.presence = presence if presence is not None else PresenceWindow()
        self.clock = clock
        self.condition = threading.Condition()
        self.identity = None
        self.absence_epoch = 0
        self.last_observation = None
        self.reported_absence = store.absence_open()
        self.attempted_absence = False
        self.next_absence_attempt = 0
        self.pending_clear = False
        self.pending_absence = None
        self.closed = False
        self.warmup = getattr(generate, 'warmup', None)
        self.ready = self.warmup is None
        self.thread = threading.Thread(target=self.run, name='care-semantics', daemon=True)
        self.thread.start()

    def invalidate_absence(self):
        self.absence_epoch += 1
        self.attempted_absence = False
        self.next_absence_attempt = 0
        self.pending_absence = None

    def change_stream(self, identity):
        self.identity = identity
        self.presence.reset()
        self.invalidate_absence()

    def reset(self):
        """Invalidate in-flight evidence after an explicit stream or monitor reset."""
        with self.condition:
            self.change_stream(None)

    def online(self):
        with self.condition:
            return self.ready and not self.closed

    def observe(self, boot_id, stream_id, evidence, monotonic_s, wall_s, *, count_absence=True):
        identity = (boot_id, stream_id)
        with self.condition:
            if self.closed:
                return
            if self.identity != identity:
                self.change_stream(identity)
            if not count_absence:
                evidence = Evidence.UNKNOWN
            self.last_observation = self.clock()
            ready = self.presence.observe(evidence, monotonic_s, wall_s)
            if not ready:
                self.invalidate_absence()
                if evidence is Evidence.PRESENT and self.reported_absence:
                    self.pending_clear = True
            elif (not self.reported_absence and not self.attempted_absence
                  and self.last_observation >= self.next_absence_attempt):
                self.attempted_absence = True
                self.pending_absence = self.absence_epoch, f'absence:{uuid4()}'
            self.condition.notify()

    def next_task(self):
        with self.condition:
            available = self.condition.wait_for(lambda: self.closed or self.pending_clear
                                                or self.pending_absence is not None,
                                                timeout=None if self.ready else 5)
            if self.closed:
                return None
            if not available:
                return 'warmup', None
            if self.pending_clear:
                self.pending_clear = False
                return 'clear', None
            task, self.pending_absence = self.pending_absence, None
            return 'absence', task

    def evaluate_absence(self, task):
        epoch, event_key = task
        if not self.confirm_empty():
            return
        with self.condition:
            if (self.closed or epoch != self.absence_epoch
                    or self.clock() - self.last_observation > self.presence.max_gap_s):
                return
            # Claim the result before I/O so a concurrent presence observation schedules clearing it.
            self.reported_absence = True
        try:
            self.store.create_absence(event_key)
        except sqlite3.Error:
            with self.condition:
                self.reported_absence = False
            raise

    def confirm_empty(self):
        try:
            confirmed = verify_empty(ABSENCE_ANNOTATION, self.generate)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            with self.condition:
                self.ready = self.warmup is None
            raise
        with self.condition:
            self.ready = True
        return confirmed

    def warm_model(self):
        if self.warmup is None:
            return
        try:
            self.warmup()
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            print('CARE_SEMANTIC_ERROR warmup', type(error).__name__, flush=True)
        else:
            with self.condition:
                self.ready = True

    def run(self):
        self.warm_model()
        while True:
            item = self.next_task()
            if item is None:
                return
            kind, task = item
            try:
                if kind == 'absence':
                    try:
                        self.evaluate_absence(task)
                    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError):
                        # Retry transient outages only if the next observation still belongs to this episode.
                        with self.condition:
                            if task[0] == self.absence_epoch and not self.reported_absence:
                                self.attempted_absence = False
                                self.next_absence_attempt = self.clock() + 5
                        raise
                elif kind == 'warmup':
                    self.warm_model()
                else:
                    self.store.clear_absence()
                    with self.condition:
                        self.reported_absence = False
            except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
                print('CARE_SEMANTIC_ERROR', kind, type(error).__name__, flush=True)

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
        self.thread.join()
        close = getattr(self.generate, 'close', None)
        if close is not None:
            close()
