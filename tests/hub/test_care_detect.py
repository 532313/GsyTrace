"""Controlled keypoint and sync integration tests, without private footage or NPU."""
import copy
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from gsytrace.care.detect import DEVICE, LiveWorker, analyse_session, main
from gsytrace.care.events import CareStore
from gsytrace.care.sequence import FallSequence
from gsytrace.sync.store import init_db, store_manifest


UP = (.5, .26, .5, .48, .5, .68, .5, .90)
DOWN = (.33, .83, .5, .82, .62, .84, .72, .85)
SIT = (.5, .42, .5, .65, .60, .69, .60, .89)
BEND = (.37, .62, .5, .51, .51, .69, .51, .89)


def frame(t, joints):
    points = [[.5, .35, .95] for _ in range(17)]
    for i, left in enumerate((5, 11, 13, 15)):
        x, y = joints[2*i:2*i+2]
        for j, dx in ((left, -.012), (left+1, .012)):
            points[j] = [x + dx, y, .95]
    return dict(t_ms=t, width=1280, height=720, people=[dict(score=.92, keypoints=points)])


def movement(target, duration=500, hold=1800):
    frames = []
    for t in range(0, 750 + duration + hold, 125):
        v = min(1, max(0, (t-750)/duration))
        frames.append(frame(t, tuple(a + v * (b-a) for a,b in zip(UP, target))))
    return frames


def decision(frames):
    sequence = FallSequence()
    for item in frames:
        sequence.observe(item)
    return sequence.result()


class SequenceTests(unittest.TestCase):
    def test_fall_requires_descent_and_several_reliable_observations(self):
        result = decision(movement(DOWN))
        self.assertEqual(result['decision'], 'fall')
        self.assertGreater(result['at_ms'], 1250)
        self.assertLess(result['at_ms'], 1750)
        self.assertEqual(decision(movement(DOWN, hold=125))['reason'], 'low_posture_not_sustained')

    def test_daily_movements(self):
        for position, duration in [(SIT, 500), (BEND, 500), (UP, 500), (DOWN, 5000)]:
            with self.subTest(position=position):
                self.assertEqual(decision(movement(position, duration))['decision'], 'clear')

    def test_occlusion_seated_start_and_multiple_people(self):
        frames = movement(DOWN)
        frames[7]['people'] = []
        self.assertEqual(decision(frames)['decision'], 'unknown')
        frames = movement(DOWN)
        for item in frames:
            item['people'].append(copy.deepcopy(item['people'][0]))
        self.assertEqual(decision(frames)['decision'], 'unknown')
        frames = [frame(t, DOWN) for t in range(0, 3125, 125)]
        self.assertEqual(decision(frames)['reason'], 'no_standing_reference')

    def test_gap_and_subject_jump_do_not_join_poses(self):
        frames = movement(DOWN)
        for item in frames[7:]:
            item['t_ms'] += 1000
        self.assertEqual(decision(frames)['decision'], 'unknown')
        frames = movement(DOWN)
        for item in frames[7:]:
            for point in item['people'][0]['keypoints']:
                point[0] += .44
        self.assertEqual(decision(frames)['decision'], 'unknown')


    def test_weak_single_observation_requires_verified_continuity(self):
        frames = movement(SIT)
        frames[8]['people'][0]['score'] = .38
        self.assertEqual(decision(frames)['decision'], 'clear')
        self.assertEqual(decision(frames[:10])['decision'], 'unknown')
        with_jump = copy.deepcopy(frames)
        for sample in with_jump[9:]:
            for point in sample['people'][0]['keypoints']:
                point[0] += .5
        self.assertEqual(decision(with_jump)['decision'], 'unknown')
        for sample in frames[9:12]:
            sample['people'][0]['score'] = .38
        self.assertEqual(decision(frames)['decision'], 'unknown')

    def test_weak_interval_does_not_count_toward_ground_hold(self):
        frames = movement(DOWN, hold=3500)
        frames[10]['people'][0]['keypoints'][5][2] = .21  # 1250 ms; before confirmation
        recovery_ms = frames[11]['t_ms']
        self.assertEqual(decision(frames[:14])['decision'], 'unknown')
        result = decision(frames)
        self.assertEqual(result['decision'], 'fall')
        self.assertGreaterEqual(result['at_ms'], recovery_ms + 400)

    def test_only_unsupported_noise_can_be_discarded_as_a_second_candidate(self):
        frames = movement(DOWN)
        extra = copy.deepcopy(frames[10]['people'][0])
        extra['score'] = .31
        for point in extra['keypoints']:
            point[2] = .10
        frames[10]['people'].append(extra)
        self.assertEqual(decision(frames)['decision'], 'fall')
        extra['score'] = .65
        self.assertEqual(decision(frames)['decision'], 'unknown')
        extra['score'] = .31
        extra['keypoints'][5][2] = extra['keypoints'][11][2] = .70
        self.assertEqual(decision(frames)['decision'], 'unknown')
        frames[10]['people'] = []
        self.assertEqual(decision(frames)['decision'], 'unknown')


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.cfg = SimpleNamespace(db=base/'m3.db', care_db=base/'care.db', timeout=10, max_age=120)
        self.boot = str(uuid4())
        self.now = 1000
        init_db(self.cfg.db)
        with sqlite3.connect(self.cfg.db) as db:
            db.execute("CREATE TABLE original_jobs(device_id,session_id,track,seq,status,error)")
        self.historical = self.record(500000)
        self.worker = LiveWorker(self.cfg, lambda:self.now)
        self.addCleanup(self.worker.conn.close)
        self.anchor()

    def anchor(self, mono=12_000_000, boot=None):
        with self.worker.conn:
            self.worker.conn.execute("INSERT OR REPLACE INTO care_board_clock VALUES (?,?,?,?)",
                                     (DEVICE,boot or self.boot,mono,self.now*1000))

    def record(self, start=8_000_000, boot=None):
        sid = str(uuid4())
        session = {'version':1, 'state':'complete', 'session_id':sid, 'boot_id':boot or self.boot,
                   'started_us':start, 'ended_us':start+3_250_000}
        rows = [dict(track='video', seq=i, file=f'video-{i:06}.mp4', start_us=start+a,
                     end_us=start+b, bytes=100, sha256='0'*64)
                for i,(a,b) in enumerate(((0,1_750_000),(1_750_000,3_250_000)))]
        store_manifest(self.cfg.db, DEVICE, session, rows)
        return sid

    def tick(self, analyse):
        with redirect_stdout(io.StringIO()):
            return self.worker.tick(analyse)

    def test_mock_transfer_preserves_video_pts_across_segments(self):
        sid = self.record()
        seen = []
        all_frames = movement(DOWN)
        def fetch(cfg, actual_sid, row, track):
            self.assertEqual((sid, 'video'), (actual_sid, track))
            seen.append(row['seq'])
            return row['seq']
        def infer(cfg, seq):
            return [dict(item, t_ms=item['t_ms'] - seq * 1750) for item in all_frames
                    if (item['t_ms'] >= 1750) == bool(seq)]
        def observe(item):
            stamp = item['t_ms']
            falls = (SimpleNamespace(observed_at_ms=stamp, track_id=1),) if stamp == 1875 else ()
            return SimpleNamespace(has_person=True, falls=falls)
        def analyse(cfg, sid):
            return analyse_session(cfg, sid, fetch, infer,
                                   detector_factory=lambda: SimpleNamespace(observe=observe))
        self.assertTrue(self.tick(analyse))
        self.assertEqual(seen, [0,1])
        event = self.worker.store.board()
        self.assertEqual((event['source'], event['state']), ('fall','pending'))
        self.assertFalse(self.tick(None))
        with self.worker.conn:
            self.worker.conn.execute("UPDATE care_detection_jobs SET state='queued'")
        self.tick(analyse)
        self.assertEqual(self.worker.store.board()['id'], event['id'])
        self.assertEqual(self.worker.conn.execute('SELECT count(*) FROM care_events').fetchone()[0], 1)
        self.assertFalse(self.worker.conn.execute('SELECT 1 FROM care_detection_jobs WHERE sid=?',
                                                  (self.historical,)).fetchone())

    def test_late_backfill_and_failed_retry_are_separate(self):
        first, second = self.record(), self.record()
        attempts = []
        def run(cfg,s):
            attempts.append(s)
            if s == first:
                raise OSError('simulated original offline')
            return dict(decision='clear', reason='no_qualifying_rapid_drop', at_ms=None)
        self.tick(run)
        self.tick(run)
        self.assertEqual(attempts, [first, second])
        self.now += 3
        self.tick(run)
        self.assertEqual(attempts, [first, second, first])
        self.now += 180
        self.anchor(192_000_000)
        self.record(8_000_000)
        self.tick(run)
        self.tick(run)
        self.assertEqual(len(attempts), 3)
        self.assertIsNone(self.worker.store.board())

    def test_wrong_boot_or_expired_anchor_defers_alert(self):
        sid = self.record()
        self.anchor(boot=str(uuid4()))
        self.tick(lambda *_: self.fail('must not analyse unknown boot'))
        self.assertIsNone(self.worker.store.board())
        self.now += 3
        self.anchor()
        def during_analysis(*_):
            self.now += 20
            return dict(decision='fall', reason='test', at_ms=2400)
        self.tick(during_analysis)
        self.assertEqual(self.worker.conn.execute('SELECT state FROM care_detection_jobs WHERE sid=?',
                                                  (sid,)).fetchone()[0], 'queued')
        self.assertIsNone(self.worker.store.board())

    def test_file_cli_is_preview_only_and_explicit_emit_is_idempotent(self):
        base = Path(self.tmp.name)
        clip = base/'sample.mp4'
        clip.write_bytes(b'synthetic test input')
        executable = base/'pose'
        executable.write_text('#!/bin/sh\ncat "$2"\n')
        executable.chmod(0o700)
        fixture = base/'frames.jsonl'
        fixture.write_text('\n'.join(json.dumps(i) for i in movement(DOWN)))
        preview_db = base/'preview.db'
        command = ['gsytrace.care.detect','--video',str(clip),'--pose',str(executable),
                   '--model',str(fixture),'--care-db',str(preview_db)]
        def run(*extra):
            output = io.StringIO()
            with patch.object(sys, 'argv', [*command, *extra]), redirect_stdout(output), \
                 patch('gsytrace.care.detect.analyse_frames', return_value={'decision': 'fall', 'at_ms': 1875}):
                main()
            return json.loads(output.getvalue())
        result = run()
        self.assertEqual(result['decision'],'fall')
        self.assertFalse(preview_db.exists())
        first = run('--emit')
        second = run('--emit')
        self.assertEqual(first['event_id'],second['event_id'])
        self.assertEqual(CareStore(preview_db).board()['id'],first['event_id'])
