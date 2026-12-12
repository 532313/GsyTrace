"""Regressions for the authenticated camera path, gap handling and bounded buffering."""
from collections import deque
from contextlib import closing
from http.client import HTTPConnection
import json
import sqlite3
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from gsytrace.care.events import CareError, CareStore
from gsytrace.care.edgefall.fall_core import TemporalMLP
from gsytrace.care.edgefall_detector import EdgeFallCandidate, EdgeFallObservation
from gsytrace.care.http import CareAPI
from gsytrace.care.presence import Evidence, PresenceWindow
from gsytrace.care.stream import ContinuousCare, presence_evidence
from gsytrace.playback.server import HubServer
from test_care_events import QuietHandler
from test_edgefall_detector import frame as pose_frame, person


def frame(lying=False):
    return pose_frame(0, person(lying=lying))


def movement():
    return [frame() for _ in range(9)] + [frame(True) for _ in range(6)]


class FakePose:
    def __init__(self):
        self.samples = deque()
        self.entered, self.release = threading.Event(), threading.Event()
        self.release.set()

    def __call__(self, jpeg):
        self.entered.set()
        self.release.wait(2)
        return self.samples.popleft() if self.samples else frame()

    def close(self):
        self.release.set()


class StreamTests(unittest.TestCase):
    def setUp(self):
        prediction = patch.object(TemporalMLP, 'update', return_value=(True, .95))
        prediction.start()
        self.addCleanup(prediction.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.t = 10.
        self.store = CareStore(Path(directory.name) / 'care.db', lambda: self.t + 1000)
        self.pose = FakePose()
        self.live = ContinuousCare(self.store, self.pose, monotonic=lambda: self.t)
        self.addCleanup(self.live.close)
        self.boot, self.stream = str(uuid4()), str(uuid4())
        self.live.note_clock(self.boot, int(self.t * 1000000))

    def offer(self, delta=.125, stream=None, source=None):
        self.t += delta
        now_us = int(self.t * 1000000)
        self.live.note_clock(self.boot, now_us)
        self.live.offer(self.boot, stream or self.stream, now_us, b'jpeg', source)
        return now_us

    def wait_frame(self, timestamp):
        deadline = time.monotonic() + 2
        while self.live.status()['last_frame_us'] != timestamp:
            if time.monotonic() > deadline:
                self.fail('pose worker did not consume the frame')
            time.sleep(.002)

    def wait_status(self, predicate):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            status = self.live.status()
            if predicate(status):
                return status
            time.sleep(.002)
        self.fail(f'expected stream state did not arrive: {self.live.status()}')

    def push(self, samples, source=None):
        for sample in samples:
            self.pose.samples.append(sample.copy())
            self.wait_frame(self.offer(source=source))
        self.wait_status(lambda s: not s['event_writing'])

    def test_presence_is_independent_of_single_person_fall_tracking(self):
        self.assertIs(presence_evidence({'people': [{'score': .8}, {'score': .85}]}), Evidence.PRESENT)
        self.assertIs(presence_evidence({'people': [{'score': .25}], 'usable_scene': True}), Evidence.UNKNOWN)
        self.assertIs(presence_evidence({'people': [], 'usable_scene': False}), Evidence.UNKNOWN)
        self.assertIs(presence_evidence({'people': [], 'usable_scene': True}), Evidence.EMPTY)

    def test_board_observation_uses_current_camera_frames_only(self):
        valid_empty = dict(width=640, height=360, people=[], usable_scene=True)
        invalid_scene = dict(valid_empty, usable_scene=False)
        self.assertEqual(self.live.board_status(), {'monitor_online': False})
        self.push([valid_empty], source='replay')
        self.assertEqual(self.live.board_status(), {'monitor_online': True})
        self.push([valid_empty], source='camera')
        self.assertEqual(self.live.board_status()['monitor_status'], 'empty')
        self.push([invalid_scene], source='camera')
        self.assertEqual(self.live.board_status()['monitor_status'], 'unknown')
        self.push([frame()] * 4, source='camera')
        self.assertEqual(self.live.board_status()['monitor_status'], 'standing')
        self.t += 3
        self.assertEqual(self.live.board_status(), {'monitor_online': False})

    def test_low_status_requires_recent_standing_and_reliable_pose(self):
        self.push([frame(True)] * 13, source='camera')
        self.assertEqual(self.live.board_status()['monitor_status'], 'low')
        self.assertIsNone(self.store.board())
        samples = movement()
        self.push(samples[:10], source='camera')
        self.assertEqual(self.live.board_status()['monitor_status'], 'low')
        self.assertIsNone(self.store.board())
        weak = frame(True)
        weak['people'][0]['keypoints'][5][2] = .21
        weak['people'][0]['keypoints'][6][2] = .21
        self.push([weak], source='camera')
        self.assertEqual(self.live.board_status()['monitor_status'], 'verifying')
        self.t += .6
        self.push([frame(True)], source='camera')
        self.assertEqual(self.live.board_status()['monitor_status'], 'low')
        self.assertIsNone(self.store.board())

    def test_busy_absence_semantics_does_not_delay_fall_or_lose_clip_anchor(self):
        entered = threading.Event()
        release = threading.Event()
        def classify(*_):
            entered.set()
            release.wait(3)
            return '0'

        self.live.close()
        self.live = ContinuousCare(self.store, self.pose, monotonic=lambda: self.t,
                                   presence=PresenceWindow(duration_s=.25), generate=classify)
        self.addCleanup(self.live.close)
        self.addCleanup(release.set)
        self.live.note_clock(self.boot, int(self.t * 1000000))
        empty = dict(width=640, height=360, people=[], usable_scene=True)
        self.push([empty] * 5, source='camera')
        self.assertTrue(entered.wait(2))
        self.push(movement(), source='camera')
        event = self.store.board()
        self.assertEqual(event['state'], 'pending')
        with self.store.transaction() as (db, _):
            clip = db.execute('SELECT boot_id, stream_id, frame_us FROM care_clips WHERE id=?',
                              (event['id'],)).fetchone()
        self.assertEqual(tuple(clip), (self.boot, self.stream, self.live.status()['last_event']['frame_us']))
        release.set()

    def test_pose_failure_clears_board_observation(self):
        self.push([frame()], source='camera')
        self.assertEqual(self.live.board_status()['monitor_status'], 'standing')
        self.pose.samples.append({})
        self.offer(source='camera')
        deadline = time.monotonic() + 2
        while self.live.status()['failures'] == 0 and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertEqual(self.live.status()['failures'], 1)
        self.assertEqual(self.live.board_status(), {'monitor_online': False})

    def test_empty_camera_frames_through_worker_create_an_absence_once(self):
        self.live.close()
        self.live = ContinuousCare(self.store, self.pose, monotonic=lambda: self.t,
                                   presence=PresenceWindow(duration_s=.25), generate=lambda *_: '1')
        self.addCleanup(self.live.close)
        self.live.note_clock(self.boot, int(self.t * 1000000))
        empty = {'people': [], 'usable_scene': True, 'width': 640, 'height': 360}
        for _ in range(4):
            self.pose.samples.append(empty.copy())
            self.wait_frame(self.offer(source='replay'))
        self.assertFalse(self.store.absence_open())
        for _ in range(5):
            self.pose.samples.append(empty.copy())
            self.wait_frame(self.offer(source='camera'))
        deadline = time.monotonic() + 2
        while not self.store.absence_open() and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertTrue(self.store.absence_open())
        self.assertEqual([event['source'] for event in self.store.family()], ['absence'])
        self.assertIsNone(self.store.board())

    def test_alert_is_immediate_once_and_rearms_after_recovery(self):
        self.push(movement())
        first = self.live.status()['last_event']
        self.assertEqual(self.store.board()['state'], 'pending')
        self.assertEqual(first['stream_id'], self.stream)
        self.assertEqual(first['deadline_ms'] - first['created_ms'], 20_000)
        self.assertGreaterEqual(first['frame_us'] - first['low_since_us'], 400_000)
        self.assertLessEqual(first['frame_us'] - first['low_since_us'], 500_000)
        self.assertEqual(self.live.status()['fall_candidates'], 1)
        self.store.action(first['id'], 'cancel')
        self.push([frame(True) for _ in range(24)])
        self.assertEqual(self.live.status()['last_event']['id'], first['id'])
        self.push([frame() for _ in range(20)] + movement())
        self.assertNotEqual(self.live.status()['last_event']['id'], first['id'])

    def test_no_splice_across_source_or_missing_interval(self):
        samples = movement()
        self.push(samples[:10])
        self.assertIsNone(self.store.board())
        old = self.stream
        self.stream = str(uuid4())
        self.push(samples[10:])
        self.assertIsNone(self.store.board())
        with self.assertRaises(CareError):
            self.offer(stream=old)
        self.push(samples[:10])
        self.t += 1.5
        self.push(samples[10:])
        self.assertIsNone(self.store.board())

    def test_anchor_and_latest_only(self):
        with self.assertRaises(CareError):
            self.live.offer(str(uuid4()), self.stream, 10000000, b'x')
        with self.assertRaises(CareError):
            self.live.offer(self.boot, self.stream, 1, b'x')
        self.pose.release.clear()
        self.offer()
        self.assertTrue(self.pose.entered.wait(2))
        for _ in range(6):
            timestamp = self.offer()
        self.pose.release.set()
        self.wait_frame(timestamp)
        stats = self.live.status()
        self.assertEqual(stats['processed'], 2)
        self.assertEqual(stats['dropped'], 5)
        with self.assertRaises(CareError):
            self.live.offer(self.boot, self.stream, timestamp, b'x')
        self.assertTrue(self.live.online())
        self.t += 3.5
        self.assertFalse(self.live.online())

    def test_delayed_anchor_does_not_reject_an_on_time_frame(self):
        # Boot at 10s already has a prompt anchor. A later GET takes 500 ms
        # while a JPEG captured afterwards arrives in only 40 ms.
        self.t = 15.5
        self.live.note_clock(self.boot, 15_000_000)
        self.t = 15.60
        self.live.offer(self.boot, self.stream, 15_560_000, b'x')
        self.wait_frame(15_560_000)
        stats = self.live.status()
        self.assertEqual(stats['last_received_ms'] - stats['last_captured_ms'], 40)
        for stamp in (15_560_000, 15_853_000):
            with self.assertRaises(CareError):
                self.live.offer(self.boot, self.stream, stamp, b'x')
        self.t = 20
        with self.assertRaises(CareError):
            self.live.offer(self.boot, self.stream, 18_400_000, b'x')
        stats = self.live.status()
        self.assertEqual([stats['rejected_' + case] for case in ('future', 'stale', 'order')], [1, 1, 1])

    def test_offset_window_expires_and_boot_changes_discard_old_data(self):
        # After the 60-second window the initial offset (0) no longer wins.
        # The small sustained offset models drift between the two clocks.
        for t in range(15, 78, 5):
            self.t = float(t)
            self.live.note_clock(self.boot, t * 1_000_000 - 60_000)
        self.live.offer(self.boot, self.stream, 74_900_000, b'x')
        self.wait_frame(74_900_000)
        stats = self.live.status()
        self.assertEqual(stats['last_received_ms'] - stats['last_captured_ms'], 40)
        self.t += 17
        with self.assertRaises(CareError):
            self.live.offer(self.boot, self.stream, 91_900_000, b'x')
        # An RV-only sleep changes the offset discontinuously. The missing
        # heartbeat expires the old mapping, even when the boot UUID survives.
        self.live.note_clock(self.boot, 75_400_000)
        self.live.offer(self.boot, self.stream, 75_400_000, b'x')
        self.wait_frame(75_400_000)
        self.assertEqual(self.live.status()['last_captured_ms'], self.live.status()['last_received_ms'])
        new_boot = str(uuid4())
        self.live.note_clock(new_boot, 125_000)
        self.live.note_clock(self.boot, 75_600_000)
        with self.assertRaises(CareError):
            self.live.offer(self.boot, self.stream, 75_600_000, b'x')
        self.live.offer(new_boot, str(uuid4()), 125_000, b'x')
        self.wait_frame(125_000)

    def test_host_and_board_sleep_do_not_splice_short_source_interval(self):
        samples = movement()
        self.push(samples[:10])
        self.assertIsNone(self.store.board())
        old_time = self.t
        self.t += 17
        for ix, sample in enumerate(samples[10:], start=1):
            self.t += .125
            stamp = int((old_time + ix * .125) * 1_000_000)
            self.live.note_clock(self.boot, stamp)
            self.pose.samples.append(sample.copy())
            self.live.offer(self.boot, self.stream, stamp, b'x')
            self.wait_frame(stamp)
        self.assertIsNone(self.store.board())

    def use_detector(self, detector):
        self.live.close()
        self.live = ContinuousCare(self.store, self.pose, monotonic=lambda: self.t,
                                   detector_factory=lambda: detector)
        self.addCleanup(self.live.close)
        self.live.note_clock(self.boot, int(self.t * 1e6))

    @staticmethod
    def candidate():
        return EdgeFallObservation(falls=(EdgeFallCandidate(1, 10125, 9600, 9300),))

    def test_writer_lock_does_not_stop_inference_or_duplicate_the_event(self):
        detector = Mock()
        detector.observe.return_value = self.candidate()
        self.use_detector(detector)
        with closing(sqlite3.connect(self.store.db)) as blocker:
            blocker.execute('BEGIN IMMEDIATE')
            first = self.offer(source='camera')
            self.wait_status(lambda s: s['event_retries'] > 0)
            self.wait_frame(self.offer(source='camera'))
            self.assertIsNone(self.store.board())
            status = self.live.status()
            self.assertTrue(status['event_writing'])
            self.assertEqual(status['event_suppressed'], 1)
            self.assertEqual(status['processed'], 2)
            self.assertTrue(status['monitor_online'])
            blocker.rollback()
        status = self.wait_status(lambda s: not s['event_writing'])
        self.assertEqual(status['event_failures'], 0)
        self.assertEqual(status['failures'], 0)
        self.assertEqual(status['last_event']['frame_us'], first)
        event = self.store.board()
        self.assertEqual(event['id'], status['last_event']['id'])
        self.assertEqual(event['deadline_ms'] - event['created_ms'], 20000)
        self.store.action(event['id'], 'help')
        self.assertEqual(len(self.store.family()), 1)
        self.assertEqual([job['frame_us'] for job in self.store.clip_jobs(self.boot, self.stream)], [first])

    def test_stalled_writer_expires_without_restarting_pose_or_sending_late_alert(self):
        detector = Mock()
        detector.observe.return_value = self.candidate()
        self.use_detector(detector)
        with patch.object(self.pose, 'close') as close, closing(sqlite3.connect(self.store.db)) as blocker:
            blocker.execute('BEGIN IMMEDIATE')
            self.wait_frame(self.offer(source='camera'))
            self.wait_status(lambda s: s['event_retries'] > 0)
            self.t += 9
            status = self.wait_status(lambda s: not s['event_writing'])
            self.assertEqual(status['event_failures'], 1)
            self.assertEqual(status['failures'], 0)
            close.assert_not_called()
        self.assertIsNone(self.store.board())
        self.wait_frame(self.offer(source='camera'))
        self.wait_status(lambda s: s['last_event'] is not None)
        self.assertIsNotNone(self.store.board())

    def test_storage_error_does_not_reset_pose_or_camera_status(self):
        detector = Mock()
        detector.observe.return_value = self.candidate()
        self.use_detector(detector)
        with patch.object(self.pose, 'close') as close, patch.object(
                self.store, 'create', side_effect=sqlite3.OperationalError('disk I/O error')):
            self.wait_frame(self.offer(source='camera'))
            status = self.wait_status(lambda s: s['event_failures'] == 1)
            self.assertTrue(status['monitor_online'])
            self.assertEqual((status['event_retries'], status['failures']), (0, 0))
            close.assert_not_called()

    def test_switch_during_temporal_model_discards_old_fall_without_blocking_receive(self):
        entered, release = threading.Event(), threading.Event()
        detector = Mock()

        def observe(result):
            if not entered.is_set():
                entered.set()
                release.wait(3)
                return self.candidate()
            return EdgeFallObservation()

        detector.observe.side_effect = observe
        self.use_detector(detector)
        self.addCleanup(release.set)
        self.offer(source='camera')
        self.assertTrue(entered.wait(2))
        # Same boot and stream, but a replay interrupted the camera. Even
        # if it was superseded before inference, the old result must expire.
        self.offer(source='replay')
        stamp = self.offer(source='camera')
        self.assertFalse(self.live.online())
        release.set()
        self.wait_frame(stamp)
        status = self.live.status()
        self.assertEqual((status['processed'], status['dropped']), (1, 2))
        self.assertEqual(status['fall_candidates'], 0)
        self.assertEqual(detector.reset.call_count, 2)
        self.assertIsNone(self.store.board())

    def test_camera_clock_survives_without_panel_and_cannot_relabel_a_stale_frame(self):
        self.t += 20
        # Camera transport supplies its own send time. Only that clock, never
        # the JPEG timestamp, can refresh a stale anchor.
        for ix in range(160):
            self.t += .125
            now = int(self.t * 1e6)
            clock = (now, self.t) if ix % 40 == 0 else None
            self.live.offer(self.boot, self.stream, now - 10_000, b'jpeg', 'camera', clock=clock)
        self.wait_frame(now - 10_000)
        self.assertEqual(self.live.status()['accepted'], 160)
        self.t += 5
        now = int(self.t * 1e6)
        with self.assertRaises(CareError):
            self.live.offer(self.boot, self.stream, now - 2_000_000, b'jpeg', 'camera', clock=(now, self.t))
        self.assertEqual(self.live.status()['rejected_stale'], 1)

    def test_rejected_clock_cannot_retire_active_boot_or_corrupt_future_frames(self):
        previous_boot = str(uuid4())
        self.t = 11.
        for boot, sample in [(previous_boot, (11_000_000, 9.9)),
                             (previous_boot, (14_000_000, self.t)),
                             (self.boot, (999_000_000, self.t))]:
            with self.assertRaises(CareError):
                self.live.offer(boot, self.stream, 11_000_000, b'jpeg', 'camera', clock=sample)
        self.live.offer(self.boot, self.stream, 11_000_000, b'jpeg', 'camera')
        self.wait_frame(11_000_000)

    def test_late_inference_cannot_outlive_its_heartbeat(self):
        self.pose.release.clear()
        self.addCleanup(self.pose.release.set)
        self.t += 14.9
        self.live.offer(self.boot, self.stream, 24_900_000, b'jpeg', 'camera')
        self.assertTrue(self.pose.entered.wait(2))
        self.t += .2
        self.pose.release.set()
        status = self.wait_status(lambda s: s['dropped'] == 1)
        self.assertEqual(status['processed'], 0)
        self.assertFalse(status['monitor_online'])

    def test_suspend_during_write_lock_rechecks_deadline_before_insert(self):
        detector = Mock()
        detector.observe.return_value = self.candidate()
        self.use_detector(detector)
        original = self.store.create
        def suspend(*args, **kwargs):
            self.t += 9
            return original(*args, **kwargs)
        with patch.object(self.store, 'create', side_effect=suspend):
            self.offer(source='camera')
            self.wait_status(lambda s: s['event_failures'] == 1)
        self.assertIsNone(self.store.board())
        self.assertEqual(self.store.family(), [])

    def test_frame_http_auth_and_receipt_expiry(self):
        server = HubServer(('127.0.0.1', 0), QuietHandler)
        board, family = '1234567890abcdefa', '1234567890abcdefb'
        api = CareAPI(self.store, board, family)
        api.live = self.live
        server.care = api
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        def request(method, path, token, headers=None, payload=None):
            with closing(HTTPConnection(*server.server_address, timeout=2)) as conn:
                conn.request(method, path, body=payload, headers={'Authorization':'Bearer ' + token, **(headers or {})})
                res = conn.getresponse()
                return res.status, json.loads(res.read())
        h = {'Content-Type':'image/jpeg', 'X-Gsy-Boot-Id':self.boot, 'X-Gsy-Stream-Id':self.stream,
             'X-Gsy-Frame-Us':'10000001', 'X-Gsy-Source':'camera'}
        jpeg = bytes.fromhex('ffd8ffd9')
        for token, headers, status in ((family, h, 401), (board, dict(h, Origin='https://elsewhere'), 403),
                                       (board, dict(h, **{'X-Gsy-Frame-Us':'invalid'}), 400), (board,h,202)):
            self.assertEqual(request('POST','/api/care/frame',token,headers,jpeg)[0], status)
        self.wait_frame(10000001)
        # Authenticated JPEG uploads share one TCP connection. An early rejection
        # must close it so unconsumed body bytes cannot become the next request.
        with closing(HTTPConnection(*server.server_address, timeout=2)) as conn:
            for index in range(2):
                headers = dict(h, Authorization='Bearer ' + board)
                headers['X-Gsy-Frame-Us'] = str(10002000 + index * 1000)
                conn.request('POST', '/api/care/frame', body=jpeg, headers=headers)
                current = conn.sock
                if index == 0:
                    first = current
                self.assertIs(first, current)
                reply = conn.getresponse()
                self.assertEqual((reply.version, reply.status), (11, 202))
                reply.read()
                self.assertIs(conn.sock, first)
            headers['Authorization'] = 'Bearer ' + family
            conn.request('POST', '/api/care/frame', body=jpeg, headers=headers)
            reject = conn.getresponse()
            self.assertEqual(reject.status, 401)
            reject.read()
            self.assertIsNone(conn.sock)
        self.assertEqual(request('GET','/api/care/stream',family)[0], 401)
        self.assertEqual(request('GET','/api/care/board',board),
                         (200, {'event': None, 'monitor_online': True, 'monitor_status': 'standing'}))
        self.assertEqual(request('GET','/api/care/family',family), (200, {'events': []}))
        event = self.store.create('test', 20)
        self.store.action(event['id'], 'cancel')
        self.assertEqual(request('GET','/api/care/board',board)[1]['event']['id'], event['id'])
        self.t += 121
        self.assertEqual(request('GET','/api/care/board',board),
                         (200, {'event': None, 'monitor_online': False}))
        self.assertEqual(self.store.board()['state'], 'cancelled')
        # A camera-only cold start must work without a GET from the display.
        boot = str(uuid4())
        headers = dict(h, **{'X-Gsy-Boot-Id':boot, 'X-Gsy-Clock':boot + ' 10000100'})
        for extra in ({'X-Gsy-Source':'replay'}, {'X-Gsy-Clock':self.boot + ' 10000100'}):
            self.assertEqual(request('POST', '/api/care/frame', board, {**headers, **extra}, jpeg)[0], 400)
        self.assertEqual(request('POST', '/api/care/frame', family, headers, jpeg)[0], 401)
        no_clock = {k:v for k,v in headers.items() if k != 'X-Gsy-Clock'}
        self.assertEqual(request('POST', '/api/care/frame', board, no_clock, jpeg)[0], 409)
        self.assertEqual(request('POST', '/api/care/frame', board, headers, jpeg)[0], 202)
        self.wait_frame(10000001)
