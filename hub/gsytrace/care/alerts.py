"""Serialize fall publication independently of camera and pose processing."""
import json
import sqlite3
import threading
import time

from gsytrace.care.events import database_busy

# The original trigger must still fit in the RV1106 history when the
# 20-second confirmation window expires. Never build a backlog of prompts.
MAX_CANDIDATE_AGE_S = 8
LOCK_TIMEOUT_S = .2


class FallWriter:
    """One home, one outstanding prompt. Only scalar event metadata crosses threads."""

    def __init__(self, store, timeout, monotonic):
        self.store, self.timeout, self.monotonic = store, timeout, monotonic
        self.condition = threading.Condition()
        self.pending = None
        self.closed = False
        self.stats = dict(last_event=None, event_retries=0, event_failures=0, event_suppressed=0)
        self.thread = threading.Thread(target=self.run, name='care-fall', daemon=True)
        self.thread.start()

    def submit(self, frame, fall, inferred_ms):
        with self.condition:
            if self.pending is not None:
                self.stats['event_suppressed'] += 1
                return
            upright = fall.last_upright_ms
            record = dict(boot_id=frame.boot, stream_id=frame.stream,
                          frame_us=frame.us, source=frame.source,
                          low_since_us=fall.low_since_ms * 1000,
                          last_upright_us=None if upright is None else upright * 1000,
                          captured_ms=frame.captured_ms, received_ms=frame.received_ms,
                          inferred_ms=inferred_ms, evidence_reason='edgefallkit')
            transit = max(0, frame.received_ms - frame.captured_ms) / 1000
            self.pending = record, frame.received_at - transit + MAX_CANDIDATE_AGE_S
            self.condition.notify()

    def status(self):
        with self.condition:
            return dict(self.stats, event_writing=self.pending is not None)

    def _save(self, record, deadline):
        boot, stream, us = record['boot_id'], record['stream_id'], record['frame_us']
        capture = (boot, stream, us) if record['source'] == 'camera' else None
        key = f'live:{boot}:{stream}:{us}'
        # Keep a real-time bound even when replay uses a frozen camera clock.
        stop = time.monotonic() + MAX_CANDIDATE_AGE_S

        def check_deadline():
            remaining = min(deadline - self.monotonic(), stop - time.monotonic())
            if remaining <= 0:
                raise TimeoutError('fall publication expired')
            return remaining

        while True:
            remaining = check_deadline()
            try:
                return self.store.create('fall', self.timeout, only_if_idle=True, capture=capture,
                                         event_key=key, lock_timeout=min(LOCK_TIMEOUT_S, remaining),
                                         check_deadline=check_deadline)
            except sqlite3.OperationalError as error:
                if not database_busy(error):
                    raise
                with self.condition:
                    if self.closed:
                        raise
                    self.stats['event_retries'] += 1
                    if self.condition.wait_for(lambda: self.closed, timeout=min(.05, remaining)):
                        raise

    def run(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.closed or self.pending is not None)
                if self.pending is None:
                    return
                record, deadline = self.pending
            try:
                event = self._save(record, deadline)
            except (sqlite3.Error, OSError, ValueError) as error:
                with self.condition:
                    self.stats['event_failures'] += 1
                    self.pending = None
                print('CARE_EVENT_ERROR', record['frame_us'], str(error), flush=True)
                continue
            with self.condition:
                if event is None:
                    self.stats['event_suppressed'] += 1
                else:
                    record.update(id=event['id'], created_ms=event['created_ms'],
                                  deadline_ms=event['deadline_ms'])
                    self.stats['last_event'] = record
                self.pending = None
            if event is not None:
                print('CARE_LIVE_EVENT', json.dumps(record), flush=True)

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify()
        self.thread.join()
