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

from care_events import CareError
from care_sequence import FallSequence

MAX_JPEG = 512 * 1024
MAX_AGE_MS = 1500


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
    def __init__(self, store, infer, timeout=20, *, monotonic=time.monotonic):
        self.store, self.infer, self.timeout = store, infer, timeout
        self.monotonic = monotonic
        self.condition = threading.Condition()
        self.anchor = self.stream = self.latest = None
        self.retired = deque(maxlen=16)
        self.last_us = 0
        self.last_ok = None
        self.closed = False
        self.stats = dict(accepted=0, processed=0, dropped=0, failures=0,
                          last_frame_us=None, last_stream_id=None, last_source=None, last_captured_ms=None, last_received_ms=None, last_inferred_ms=None,
                          last_event=None)
        self.thread = threading.Thread(target=self.run, name='care-pose', daemon=True)
        self.thread.start()

    @classmethod
    def from_environment(cls, store):
        return cls(store, PosePipe(os.environ['GSY_CARE_POSE'], os.environ['GSY_CARE_MODEL']))

    def note_clock(self, boot, us):
        with self.condition:
            if self.anchor is not None:
                old_boot, old_us = self.anchor[:2]
                if old_boot == boot and us <= old_us:
                    return
                if old_boot != boot:
                    self.stream = self.latest = self.last_ok = None
                    self.retired.clear()
                    self.last_us = 0
            self.anchor = (boot, us, self.monotonic())

    def offer(self, boot, stream, us, jpeg, source=None):
        with self.condition:
            now = self.monotonic()
            if self.anchor is None or boot != self.anchor[0] or now - self.anchor[2] > 15:
                raise CareError(409, '等待采集板校时。')
            age_ms = (now - self.anchor[2]) * 1000 - (us - self.anchor[1]) / 1000
            if not -250 <= age_ms <= MAX_AGE_MS or us // 1000 <= self.last_us // 1000 or stream in self.retired:
                raise CareError(409, '画面已过期或重复。')
            if self.stream is not None and self.stream != stream:
                self.retired.append(self.stream)
                self.last_ok = None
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

    def status(self):
        with self.condition:
            return dict(self.stats, stream_id=self.stream, monitor_online=self.online())

    def run(self):
        sequence = FallSequence()
        identity = None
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
                        if identity != current:
                            sequence = FallSequence()
                            identity = current
                        result['t_ms'] = frame.us // 1000
                        sequence.observe(result)
                        inferred = int(self.store.clock() * 1000)
                        self.last_ok = now
                        self.stats.update(processed=self.stats['processed'] + 1, last_frame_us=frame.us,
                                          last_captured_ms=frame.captured_ms, last_stream_id=frame.stream,
                                          last_source=frame.source, last_received_ms=frame.received_ms,
                                          last_inferred_ms=inferred)
                        if sequence.confirmed is not None:
                            event = self.store.create('fall', self.timeout, only_if_idle=True,
                                event_key=f'live:{frame.boot}:{frame.stream}:{frame.us}')
                            if event is not None:
                                record = dict(id=event['id'], boot_id=frame.boot, stream_id=frame.stream,
                                    frame_us=frame.us, source=frame.source, low_since_us=sequence.low_since * 1000,
                                    last_upright_us=sequence.reference[0] * 1000, captured_ms=frame.captured_ms,
                                    received_ms=frame.received_ms, inferred_ms=inferred,
                                    created_ms=event['created_ms'], deadline_ms=event['deadline_ms'])
                                self.stats['last_event'] = record
                                print('CARE_LIVE_EVENT', json.dumps(record), flush=True)
                            # Fresh standing evidence is required for the next fall.
                            sequence = FallSequence()
                except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error) as error:
                    self.infer.close()
                    identity = None
                    with self.condition:
                        self.stats['failures'] += 1
                        self.last_ok = None
                    print('CARE_POSE_ERROR', str(error), flush=True)
        finally:
            self.infer.close()

    def close(self):
        with self.condition:
            self.closed = True
            self.latest = None
            self.condition.notify()
        self.thread.join()
