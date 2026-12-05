import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gsytrace.care.events import CareStore
from gsytrace.care.monitor import CareMonitor
from gsytrace.care.presence import Evidence, PresenceWindow


class ObservableStore(CareStore):
    def __init__(self, *args):
        super().__init__(*args)
        self.reported = threading.Event()
        self.cleared = threading.Event()

    def create_absence(self, event_key):
        event = super().create_absence(event_key)
        self.reported.set()
        return event

    def clear_absence(self):
        super().clear_absence()
        self.cleared.set()


class ObservableMonitor(CareMonitor):
    def __init__(self, *args, **kwargs):
        self.absence_evaluated = threading.Event()
        super().__init__(*args, **kwargs)

    def evaluate_absence(self, task):
        try:
            super().evaluate_absence(task)
        finally:
            self.absence_evaluated.set()


class CareMonitorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = 0
        local = timezone(timedelta(hours=8))
        self.wall = datetime(2026, 12, 4, 10, tzinfo=local).timestamp()
        self.store = ObservableStore(Path(directory.name) / 'care.db', lambda: self.wall + self.now)

    def start(self, generate):
        self.monitor = ObservableMonitor(self.store, generate,
                                         presence=PresenceWindow(duration_s=2), clock=lambda: self.now)
        self.addCleanup(self.monitor.close)

    def see(self, evidence, timestamp, stream='stream', *, count_absence=True):
        self.now = timestamp
        self.monitor.observe('boot', stream, evidence, self.now, self.wall + self.now,
                             count_absence=count_absence)

    def absence_threshold(self):
        for stamp in (0, 1, 2):
            self.see(Evidence.EMPTY, stamp)

    def block_model(self):
        entered = threading.Event()
        release = threading.Event()

        def generate(_system, _observation):
            entered.set()
            if not release.wait(3):
                raise RuntimeError('test failed to release the fake provider')
            return '1'

        return generate, entered, release

    def test_late_absence_is_discarded_after_presence_unknown_or_stream_switch(self):
        for reason in ('present', 'unknown', 'other_stream', 'offline', 'reset'):
            with self.subTest(reason=reason):
                generate, entered, release = self.block_model()
                self.start(generate)
                self.addCleanup(release.set)
                self.absence_threshold()
                self.assertTrue(entered.wait(2))
                stream = 'other' if reason == 'other_stream' else 'stream'
                if reason == 'present':
                    self.see(Evidence.PRESENT, 3, stream=stream)
                elif reason == 'unknown':
                    self.see(Evidence.UNKNOWN, 3, stream=stream)
                elif reason == 'reset':
                    self.monitor.reset()
                elif reason == 'other_stream':
                    self.see(Evidence.EMPTY, 3, stream=stream)
                else:
                    self.now = 7
                release.set()
                self.assertTrue(self.monitor.absence_evaluated.wait(2))
                self.monitor.close()
                self.assertFalse(self.store.absence_open())
                self.assertEqual(self.store.family(), [])

    def test_production_presence_clears_episode_replay_does_not(self):
        first = self.store.create_absence('absence:already-open')
        self.store.reported.clear()
        self.start(lambda _system, _observation: '1')
        self.see(Evidence.PRESENT, 0, count_absence=False)
        self.assertFalse(self.store.cleared.wait(.05))
        self.assertTrue(self.store.absence_open())
        self.see(Evidence.PRESENT, 1, stream='camera')
        self.assertTrue(self.store.cleared.wait(2))
        self.assertFalse(self.store.absence_open())
        for stamp in (2, 3, 4):
            self.see(Evidence.EMPTY, stamp, stream='camera')
        self.assertTrue(self.store.reported.wait(2))
        self.assertEqual(len(self.store.family()), 2)
        self.assertIn(first['id'], {event['id'] for event in self.store.family()})
