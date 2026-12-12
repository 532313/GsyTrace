"""Coordinate frame admission, single-owner pose tracking and two alert paths."""
import json
import os
import threading
import time
from pathlib import Path

from gsytrace.care.alerts import FallWriter
from gsytrace.care.events import CareError
from gsytrace.care.frames import FrameInbox, HEARTBEAT_TIMEOUT_S
from gsytrace.care.monitor import CareMonitor
from gsytrace.care.pose import PosePipe, pose_paths
from gsytrace.care.presence import Evidence


def presence_evidence(result):
    people = result['people']
    if any(person['score'] >= .50 for person in people):
        return Evidence.PRESENT
    if people or result.get('usable_scene') is not True:
        return Evidence.UNKNOWN
    return Evidence.EMPTY


def pose_monitor_status(observation, evidence):
    if evidence is Evidence.PRESENT:
        if observation.low:
            return 'low'
        if observation.verifying:
            return 'verifying'
        if observation.standing:
            return 'standing'
    return evidence.value


def elapsed_time():
    # On the Linux Hub this also advances across suspend, so late frames expire.
    if hasattr(time, 'CLOCK_BOOTTIME'):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return time.monotonic()


class ContinuousCare:
    def __init__(self, store, infer, timeout=20, *, monotonic=elapsed_time, generate=None,
                 presence=None, detector_factory=None):
        self.store, self.infer = store, infer
        if detector_factory is None:
            from gsytrace.care.edgefall_detector import EdgeFallDetector
            detector_factory = EdgeFallDetector
        detector = detector_factory()
        self.monotonic = monotonic
        self.condition = threading.Condition()
        self.inbox = FrameInbox()
        self.last_ok = self.observed_status = None
        self.closed = False
        self.stats = dict(processed=0, failures=0, last_frame_us=None, last_stream_id=None,
                          last_source=None, last_captured_ms=None, last_received_ms=None,
                          last_inferred_ms=None, fall_candidates=0, last_fall_candidate=None)
        self.monitor = (CareMonitor(store, generate, presence=presence, clock=monotonic)
                        if generate is not None else None)
        self.writer = FallWriter(store, timeout, monotonic)
        self.thread = threading.Thread(target=self.run, args=(detector,), name='care-pose', daemon=True)
        self.thread.start()

    @classmethod
    def from_environment(cls, store):
        generate = None
        if os.environ.get('GSY_CARE_SEMANTICS') == '1':
            from gsytrace.care.qwen import QwenPipe
            generate = QwenPipe.from_environment()
        executable, model = pose_paths()
        if not os.access(executable, os.X_OK) or not Path(model).is_file():
            raise ValueError('install the EdgeFallKit RK3576 pose runtime before enabling continuous care')
        return cls(store, PosePipe(executable, model), generate=generate)

    def _reset_observation(self):
        self.last_ok = self.observed_status = None
        if self.monitor is not None:
            self.monitor.reset()

    def note_clock(self, boot, us):
        with self.condition:
            if self.inbox.note_clock(boot, us, self.monotonic()):
                self._reset_observation()

    def offer(self, boot, stream, us, jpeg, source=None, *, clock=None):
        with self.condition:
            if self.closed:
                raise CareError(503, 'The camera service is stopping.')
            if self.inbox.offer(boot, stream, us, jpeg, source, self.monotonic(),
                                int(self.store.clock() * 1000), clock):
                self._reset_observation()
            self.condition.notify()

    def online(self):
        with self.condition:
            return self.last_ok is not None and self.monotonic() - self.last_ok < 3

    def board_status(self):
        with self.condition:
            result = {'monitor_online': self.online()}
            if result['monitor_online'] and self.observed_status is not None:
                result['monitor_status'] = self.observed_status
            return result

    def status(self):
        with self.condition:
            return dict(self.stats, **self.inbox.stats, **self.writer.status(),
                        stream_id=self.inbox.stream, **self.board_status(),
                        semantic_online=self.monitor.online() if self.monitor is not None else None)

    def _publish(self, frame, observation, evidence, now):
        """Commit only current results. Both downstream workers accept metadata without I/O."""
        wall = self.store.clock()
        inferred = int(wall * 1000)
        self.observed_status = (pose_monitor_status(observation, evidence)
                                if frame.source == 'camera' else None)
        self.last_ok = now
        self.stats.update(processed=self.stats['processed'] + 1, last_frame_us=frame.us,
                          last_captured_ms=frame.captured_ms, last_stream_id=frame.stream,
                          last_source=frame.source, last_received_ms=frame.received_ms,
                          last_inferred_ms=inferred)
        if self.monitor is not None:
            self.monitor.observe(frame.boot, frame.stream, evidence, frame.us / 1e6, wall,
                                 count_absence=frame.source == 'camera')
        if observation.falls:
            # All tracks on one image share the same household alert and clip key.
            self.stats['fall_candidates'] += len(observation.falls)
            fall = observation.falls[0]
            self.stats['last_fall_candidate'] = dict(frame_us=frame.us, source=frame.source,
                                                     reason='edgefallkit', track_id=fall.track_id)
            self.writer.submit(frame, fall, inferred)
            return self.stats['last_fall_candidate']

    def run(self, detector):
        generation = previous_arrival = None
        try:
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: self.inbox.latest is not None or self.closed)
                    if self.closed:
                        return
                    frame, self.inbox.latest = self.inbox.latest, None
                    if not self.inbox.current(frame, self.monotonic()):
                        self.inbox.stats['dropped'] += 1
                        generation = None
                        continue
                try:
                    # Only this thread touches the mutable tracker. Neither the NPU
                    # round trip nor the temporal model holds the admission lock.
                    if (generation != frame.generation or
                            frame.received_at - previous_arrival > HEARTBEAT_TIMEOUT_S):
                        detector.reset()
                    result = self.infer(frame.jpeg)
                    result['t_ms'] = frame.us // 1000
                    observation = detector.observe(result)
                    evidence = presence_evidence(result) if frame.source == 'camera' else Evidence.UNKNOWN
                except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
                    self.infer.close()
                    generation = None
                    with self.condition:
                        self.stats['failures'] += 1
                        self._reset_observation()
                    print('CARE_POSE_ERROR', str(error), flush=True)
                    continue
                with self.condition:
                    now = self.monotonic()
                    if self.closed or not self.inbox.current(frame, now):
                        self.inbox.stats['dropped'] += 1
                        generation = None
                        continue
                    generation, previous_arrival = frame.generation, frame.received_at
                    candidate = self._publish(frame, observation, evidence, now)
                if candidate:
                    print('CARE_FALL_CANDIDATE', json.dumps(candidate), flush=True)
        finally:
            self.infer.close()

    def close(self):
        with self.condition:
            self.closed = True
            self.inbox.discard()
            self.condition.notify()
        self.thread.join()
        self.writer.close()
        if self.monitor is not None:
            self.monitor.close()
