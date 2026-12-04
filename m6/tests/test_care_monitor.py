import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from care_events import CareStore
from care_monitor import ABSENCE_ANNOTATION, CareMonitor, FallCandidate
from care_presence import Evidence, PresenceWindow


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
        self.confirmed = []
        self.confirmed_a_fall = threading.Event()

    def start(self, generate):
        def record(candidate):
            self.confirmed.append(candidate)
            self.confirmed_a_fall.set()
        self.monitor = ObservableMonitor(self.store, generate, record,
                                   presence=PresenceWindow(duration_s=2), clock=lambda: self.now)
        self.addCleanup(self.monitor.close)

    def see(self, evidence, timestamp, fall=None, stream='stream', *, count_absence=True):
        self.now = timestamp
        self.monitor.observe('boot', stream, evidence, self.now, self.wall + self.now,
                             fall=fall, count_absence=count_absence)

    def absence_threshold(self):
        for stamp in (0, 1, 2):
            self.see(Evidence.EMPTY, stamp)

    def block_model(self, blocked_annotation, label='1'):
        entered = threading.Event()
        release = threading.Event()
        returned = []

        def generate(_system, observation):
            annotations = (ABSENCE_ANNOTATION, blocked_annotation, 'old-pending', 'latest', 'new-fall')
            annotation = next(text for text in annotations if text in observation)
            if annotation == blocked_annotation:
                entered.set()
                if not release.wait(3):
                    raise RuntimeError('test failed to release the fake provider')
            returned.append(annotation)
            return label

        return generate, entered, release, returned

    def test_fall_slot_runs_before_absence_and_keeps_the_newest_candidate(self):
        generate, entered, release, observed = self.block_model('first-fall')
        self.start(generate)
        self.addCleanup(release.set)
        first = FallCandidate('boot', 'stream', 1000, 'first-fall')
        old_pending = FallCandidate('boot', 'stream', 3000, 'old-pending')
        latest = FallCandidate('boot', 'stream', 4000, 'latest', captured_ms=9000)
        self.see(Evidence.PRESENT, -1, first)
        self.assertTrue(entered.wait(2))

        # Observation continues while an earlier semantic request is blocked.
        self.absence_threshold()
        self.see(Evidence.EMPTY, 2.1, old_pending)
        self.see(Evidence.EMPTY, 2.2, latest)
        release.set()
        self.assertTrue(self.store.reported.wait(2))
        self.assertEqual(observed, ['first-fall', 'latest', ABSENCE_ANNOTATION])
        self.assertEqual(self.confirmed, [first, latest])

    def test_invalid_fall_semantics_cannot_create_an_event(self):
        wrong = FallCandidate('boot', 'stream', 1000, '人走过，没有跌倒。')
        accepted = FallCandidate('boot', 'stream', 2000, '向下跌倒并持续低位。')
        asked = threading.Event()

        def generate(_system, observation):
            if '没有跌倒' in observation:
                asked.set()
                return '0'
            return '1'

        self.start(generate)
        self.see(Evidence.PRESENT, 0, wrong)
        self.assertTrue(asked.wait(2))
        self.see(Evidence.PRESENT, 1, accepted)
        self.assertTrue(self.confirmed_a_fall.wait(2))
        self.assertEqual(self.confirmed, [accepted])

    def test_late_absence_is_discarded_after_presence_unknown_or_stream_switch(self):
        for reason in ('present', 'unknown', 'other_stream', 'offline', 'reset'):
            with self.subTest(reason=reason):
                generate, entered, release, _ = self.block_model(ABSENCE_ANNOTATION)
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

    def test_late_fall_from_an_old_stream_is_discarded(self):
        generate, entered, release, _ = self.block_model('old-fall')
        self.start(generate)
        self.addCleanup(release.set)
        first = FallCandidate('boot', 'stream', 1000, 'old-fall')
        second = FallCandidate('boot', 'replacement', 2000, 'new-fall')
        self.see(Evidence.PRESENT, 0, first)
        self.assertTrue(entered.wait(2))
        self.see(Evidence.PRESENT, 1, second, 'replacement')
        release.set()
        self.assertTrue(self.confirmed_a_fall.wait(2))
        self.assertEqual(self.confirmed, [second])

    def test_production_presence_clears_episode_replay_does_not(self):
        first = self.store.create_absence('absence:already-open')
        self.store.reported.clear()
        self.start(lambda _system, _observation: '1')
        replay = FallCandidate('boot', 'stream', 1000, '检测到快速下降。', source='replay')
        self.see(Evidence.PRESENT, 0, replay, count_absence=False)
        self.assertTrue(self.confirmed_a_fall.wait(2))
        self.assertTrue(self.store.absence_open())
        self.see(Evidence.PRESENT, 1, stream='camera')
        self.assertTrue(self.store.cleared.wait(2))
        self.assertFalse(self.store.absence_open())
        for stamp in (2, 3, 4):
            self.see(Evidence.EMPTY, stamp, stream='camera')
        self.assertTrue(self.store.reported.wait(2))
        self.assertEqual(len(self.store.family()), 2)
        self.assertIn(first['id'], {event['id'] for event in self.store.family()})
