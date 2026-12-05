"""Run one local pose worker, dropping superseded JPEGs before inference."""
import json
import os
import socket
import sqlite3
import struct
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from gsytrace.care.events import CareError
from gsytrace.care.monitor import CareMonitor, FallCandidate
from gsytrace.care.presence import Evidence

MAX_JPEG = 512 * 1024
MAX_AGE_MS = 1500
HEARTBEAT_TIMEOUT_S = 15
CLOCK_WINDOW_S = 60
MAX_CANDIDATE_AGE_S = 8
POSE_RUNTIME = Path('/opt/gsytrace/edgefall-pose-runtime')


def pose_paths():
    return (os.environ.get('GSY_EDGEFALL_POSE', str(POSE_RUNTIME / 'gsy-pose')),
            os.environ.get('GSY_EDGEFALL_MODEL', str(POSE_RUNTIME / 'model.rknn')))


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


class PosePipe:
    def __init__(self, executable, model):
        self.command = [executable, '--model', model, '--jpeg-stream']
        self.proc = self.sock = self.reader = None

    def __call__(self, jpeg):
        if self.proc is None:
            parent, child = socket.socketpair()
            self.sock = parent
            self.sock.settimeout(3)
            with child:
                self.proc = subprocess.Popen(self.command, stdin=child, stdout=child)
            self.reader = parent.makefile('rb')
        self.sock.sendall(struct.pack('!I', len(jpeg)) + jpeg)
        line = self.reader.readline(256 * 1024)
        if not line.endswith(b'\n'):
            raise ValueError('incomplete pose result')
        return json.loads(line)

    def close(self):
        if self.reader:
            self.reader.close()
        if self.sock:
            self.sock.close()
        if self.proc:
            self.proc.kill()
            self.proc.wait()
        self.proc = self.sock = self.reader = None


@dataclass
class Frame:
    boot: str
    stream: str
    us: int
    jpeg: bytes
    source: str
    captured_ms: int
    received_ms: int
    received_at: float


class ContinuousCare:
    def __init__(self, store, infer, timeout=20, *, monotonic=elapsed_time, generate=None,
                 presence=None, detector_factory=None):
        self.store, self.infer, self.timeout = store, infer, timeout
        if detector_factory is None:
            from gsytrace.care.edgefall_detector import EdgeFallDetector
            detector_factory = EdgeFallDetector
        detector = detector_factory()
        self.monotonic = monotonic
        self.condition = threading.Condition()
        self.anchor = self.stream = self.latest = None
        self.retired = deque(maxlen=16)
        self.retired_boots = deque(maxlen=8)
        self.clock_samples = deque(maxlen=16)
        self.last_us = 0
        self.last_ok = self.observed_status = None
        self.closed = False
        self.stats = dict(accepted=0, processed=0, dropped=0, failures=0,
                          rejected_anchor=0, rejected_future=0, rejected_stale=0, rejected_order=0,
                          last_frame_us=None, last_stream_id=None, last_source=None, last_captured_ms=None, last_received_ms=None, last_inferred_ms=None,
                          fall_candidates=0, last_fall_candidate=None, last_event=None)
        self.monitor = (CareMonitor(store, generate, self.confirm_fall, presence=presence, clock=monotonic)
                        if generate is not None else None)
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

    def note_clock(self, boot, us):
        with self.condition:
            if boot in self.retired_boots:
                return
            now = self.monotonic()
            if self.anchor is not None:
                old_boot, old_us, seen = self.anchor
                if old_boot == boot and us <= old_us:
                    return
                if old_boot != boot or now - seen > HEARTBEAT_TIMEOUT_S:
                    self.clock_samples.clear()
                    self.observed_status = None
                    if self.monitor is not None:
                        self.monitor.reset()
                if old_boot != boot:
                    self.retired_boots.append(old_boot)
                    self.stream = self.latest = self.last_ok = None
                    self.retired.clear()
                    self.last_us = 0
            self.anchor = (boot, us, now)
            # Arrival minus sender time contains both clock offset and one-way
            # network delay. A delayed GET must not move newer captures forward.
            self.clock_samples.append((now, round(now * 1_000_000) - us))

    def offer(self, boot, stream, us, jpeg, source=None):
        with self.condition:
            now = self.monotonic()
            if self.anchor is None or boot != self.anchor[0] or now - self.anchor[2] > HEARTBEAT_TIMEOUT_S:
                self.stats['rejected_anchor'] += 1
                raise CareError(409, '等待采集板校时。')
            # A finite window lets the two oscillators drift independently.
            offset = min(offset for seen, offset in self.clock_samples if now - seen <= CLOCK_WINDOW_S)
            age_ms = (round(now * 1_000_000) - us - offset) / 1000
            if age_ms < -250 or age_ms > MAX_AGE_MS:
                self.stats['rejected_future' if age_ms < -250 else 'rejected_stale'] += 1
                raise CareError(409, '画面时间超出有效范围。')
            if us // 1000 <= self.last_us // 1000 or stream in self.retired:
                self.stats['rejected_order'] += 1
                raise CareError(409, '画面已过期或重复。')
            if self.stream is not None and self.stream != stream:
                self.retired.append(self.stream)
                self.last_ok = self.observed_status = None
                if self.monitor is not None:
                    self.monitor.reset()
            self.last_us, self.stream = us, stream
            if self.latest is not None:
                self.stats['dropped'] += 1
            received = int(self.store.clock() * 1000)
            self.latest = Frame(boot, stream, us, jpeg, source, received - round(age_ms), received, now)
            self.stats['accepted'] += 1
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
            return dict(self.stats, stream_id=self.stream, **self.board_status(),
                        semantic_online=self.monitor.online() if self.monitor is not None else None)

    def confirm_fall(self, candidate):
        with self.condition:
            if (self.closed or self.anchor is None or
                    (self.anchor[0], self.stream) != (candidate.boot_id, candidate.stream_id)
                    or self.monotonic() - candidate.received_at > MAX_CANDIDATE_AGE_S):
                return
            capture = None
            if candidate.source == 'camera':
                capture = (candidate.boot_id, candidate.stream_id, candidate.frame_us)
            event = self.store.create('fall', self.timeout, only_if_idle=True, capture=capture,
                event_key=f'live:{candidate.boot_id}:{candidate.stream_id}:{candidate.frame_us}')
            if event is None:
                return
            record = dict(id=event['id'], boot_id=candidate.boot_id, stream_id=candidate.stream_id,
                          frame_us=candidate.frame_us, source=candidate.source, low_since_us=candidate.low_since_us,
                          last_upright_us=candidate.last_upright_us, captured_ms=candidate.captured_ms,
                          received_ms=candidate.received_ms, inferred_ms=candidate.inferred_ms,
                          evidence_reason=candidate.evidence_reason,
                          created_ms=event['created_ms'], deadline_ms=event['deadline_ms'])
            self.stats['last_event'] = record
            print('CARE_LIVE_EVENT', json.dumps(record), flush=True)

    def run(self, detector):
        identity = previous_arrival = previous_source = None
        try:
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: self.latest is not None or self.closed)
                    if self.closed:
                        return
                    frame, self.latest = self.latest, None
                try:
                    result = self.infer(frame.jpeg)
                    with self.condition:
                        now = self.monotonic()
                        age_ms = frame.received_ms - frame.captured_ms + (now - frame.received_at) * 1000
                        current = (frame.boot, frame.stream)
                        if (self.anchor is None or (self.anchor[0], self.stream) != current
                                or age_ms > MAX_AGE_MS):
                            self.stats['dropped'] += 1
                            identity = None
                            continue
                        if (identity != current or previous_arrival is None or previous_source != frame.source or
                                frame.received_at - previous_arrival > HEARTBEAT_TIMEOUT_S):
                            detector.reset()
                            identity = current
                        previous_arrival = frame.received_at
                        previous_source = frame.source
                        result['t_ms'] = frame.us // 1000
                        observation = detector.observe(result)
                        evidence = presence_evidence(result) if frame.source == 'camera' else Evidence.UNKNOWN
                        self.observed_status = (pose_monitor_status(observation, evidence)
                                                if frame.source == 'camera' else None)
                        inferred = int(self.store.clock() * 1000)
                        self.last_ok = now
                        self.stats.update(processed=self.stats['processed'] + 1, last_frame_us=frame.us,
                                          last_captured_ms=frame.captured_ms, last_stream_id=frame.stream,
                                          last_source=frame.source, last_received_ms=frame.received_ms,
                                          last_inferred_ms=inferred)
                        for fall in observation.falls:
                            upright_us = None if fall.last_upright_ms is None else fall.last_upright_ms * 1000
                            candidate = FallCandidate(frame.boot, frame.stream, frame.us, '',
                                captured_ms=frame.captured_ms, received_ms=frame.received_ms, inferred_ms=inferred,
                                low_since_us=fall.low_since_ms * 1000, last_upright_us=upright_us,
                                source=frame.source, received_at=frame.received_at,
                                evidence_reason='edgefallkit')
                            self.stats['fall_candidates'] += 1
                            motion = dict(frame_us=frame.us, source=frame.source, reason='edgefallkit',
                                          track_id=fall.track_id)
                            self.stats['last_fall_candidate'] = motion
                            print('CARE_FALL_CANDIDATE', json.dumps(motion), flush=True)
                            self.confirm_fall(candidate)
                        if self.monitor is not None:
                            self.monitor.observe(*current, evidence, frame.us / 1e6, self.store.clock(),
                                                 count_absence=frame.source == 'camera')
                except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error) as error:
                    self.infer.close()
                    identity = None
                    with self.condition:
                        self.stats['failures'] += 1
                        self.last_ok = self.observed_status = None
                        if self.monitor is not None:
                            self.monitor.reset()
                    print('CARE_POSE_ERROR', str(error), flush=True)
        finally:
            self.infer.close()

    def close(self):
        with self.condition:
            self.closed = True
            self.latest = None
            self.condition.notify()
        self.thread.join()
        if self.monitor is not None:
            self.monitor.close()
