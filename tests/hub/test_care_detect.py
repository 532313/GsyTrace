"""Controlled keypoint and sync integration tests, without private footage or NPU."""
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
from gsytrace.sync.store import init_db, store_manifest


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
        all_frames = [{'t_ms': stamp} for stamp in (0, 1625, 1750, 1875)]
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
            return dict(decision='clear', reason='no_confirmed_fall', at_ms=None)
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
        fixture.write_text('{"t_ms": 1875, "width": 640, "height": 360, "people": []}\n')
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
