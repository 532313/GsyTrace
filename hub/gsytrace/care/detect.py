"""Analyse completed recordings locally and publish fresh possible falls."""
import argparse
import hashlib
import json
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

from gsytrace.care.events import CareStore
from gsytrace.care.stream import pose_paths
from gsytrace.playback.server import DEVICE, original
from gsytrace.sync.sources import connect_readonly, manifest


def poses(cfg, path):
    result = subprocess.run([cfg.pose.resolve(), '--model', cfg.model, '--video', path, '--fps', str(cfg.fps)],
                            check=True, stdout=subprocess.PIPE, timeout=180, encoding='utf-8')
    frames = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    if not frames:
        raise ValueError('pose runner returned no sampled frames')
    return frames


def analyse_frames(frames, detector_factory=None):
    if detector_factory is None:
        from gsytrace.care.edgefall_detector import EdgeFallDetector
        detector_factory = EdgeFallDetector
    detector = detector_factory()
    count = usable = 0
    first = None
    for frame in frames:
        observation = detector.observe(frame)
        count += 1
        usable += observation.has_person
        if first is None and observation.falls:
            first = observation.falls[0]
    if first is not None:
        return dict(decision='fall', reason='edgefallkit', at_ms=first.observed_at_ms,
                    frames=count, usable=usable, track_id=first.track_id)
    return dict(decision='clear' if usable else 'unknown',
                reason='no_confirmed_fall' if usable else 'no_reliable_person',
                at_ms=None, frames=count, usable=usable)


def session_frames(cfg, sid, fetch, infer):
    session, video = manifest(cfg.db, DEVICE, sid, 'video')
    previous_end = None
    for row in sorted(video, key=lambda r: r['start_us']):
        if previous_end is not None and row['start_us'] < previous_end:
            raise ValueError('video segments overlap')
        offset = (row['start_us'] - session['started_us']) // 1000
        path = fetch(cfg, sid, row, 'video')
        for frame in infer(cfg, path):
            # The final container frame can reach the next segment's boundary after rounding.
            if frame['t_ms'] * 1000 < row['end_us'] - row['start_us']:
                yield dict(frame, t_ms=frame['t_ms'] + offset)
        previous_end = row['end_us']


def analyse_session(cfg, sid, fetch=original, infer=poses, *, detector_factory=None):
    return analyse_frames(session_frames(cfg, sid, fetch, infer), detector_factory)


class LiveWorker:
    def __init__(self, cfg, clock=time.time):
        self.cfg, self.clock = cfg, clock
        self.store = CareStore(cfg.care_db, clock)
        self.conn = sqlite3.connect(cfg.care_db, timeout=5)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS care_detection_cursor (
                device_id TEXT PRIMARY KEY, last_row INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS care_detection_jobs (
                sid TEXT PRIMARY KEY, boot TEXT NOT NULL, start_us INTEGER NOT NULL,
                seen_ms INTEGER NOT NULL, next_ms INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL DEFAULT 'queued', result TEXT
            );
        """)
        # Establish the first-install baseline before any saved recording can be queued.
        self.discover()

    def discover(self):
        with self.conn, closing(connect_readonly(self.cfg.db)) as source:
            self.conn.execute('BEGIN IMMEDIATE')
            cursor = self.conn.execute('SELECT last_row FROM care_detection_cursor WHERE device_id=?',
                                       (DEVICE,)).fetchone()
            if cursor is None:
                last = source.execute('SELECT COALESCE(MAX(rowid),0) FROM sessions WHERE device_id=?',
                                      (DEVICE,)).fetchone()[0]
                self.conn.execute('INSERT INTO care_detection_cursor VALUES (?,?)', (DEVICE, last))
                return
            rows = source.execute("""SELECT rowid, session_id, boot_id, started_us FROM sessions
                                  WHERE rowid>? AND device_id=? AND version=1 AND state='complete'
                                  ORDER BY rowid LIMIT 128""", (cursor[0], DEVICE)).fetchall()
            now = int(self.clock() * 1000)
            self.conn.executemany("""INSERT OR IGNORE INTO care_detection_jobs
                                  (sid,boot,start_us,seen_ms,next_ms) VALUES (?,?,?,?,?)""",
                                  [(r[1], r[2], r[3], now, now) for r in rows])
            if rows:
                self.conn.execute('UPDATE care_detection_cursor SET last_row=? WHERE device_id=?',
                                  (rows[-1][0], DEVICE))

    def age_ms(self, job, source_time_us):
        anchor = self.conn.execute("""SELECT boot_id,mono_us,seen_ms FROM care_board_clock
                                      WHERE device_id=?""", (DEVICE,)).fetchone()
        now = int(self.clock() * 1000)
        if (not anchor or anchor['boot_id'] != job['boot']
                or not 0 <= now - anchor['seen_ms'] <= 15_000):
            raise ValueError('current authenticated capture-board clock unavailable')
        captured_ms = anchor['seen_ms'] + (source_time_us - anchor['mono_us']) // 1000
        age = now - captured_ms
        if age < -3000:
            raise ValueError('capture timestamp exceeds board clock')
        return age

    def tick(self, analyse=analyse_session):
        self.discover()
        now = int(self.clock() * 1000)
        job = self.conn.execute("""SELECT * FROM care_detection_jobs WHERE state='queued' AND next_ms<=?
                                   ORDER BY attempts,seen_ms,rowid LIMIT 1""", (now,)).fetchone()
        if job is None:
            return False
        ttl = self.cfg.max_age * 1000
        try:
            if now - job['seen_ms'] > ttl:
                result = dict(decision='unknown', reason='expired_before_analysis')
            else:
                with closing(connect_readonly(self.cfg.db)) as source:
                    ended_us = source.execute('SELECT ended_us FROM sessions WHERE device_id=? AND session_id=?',
                                              (DEVICE, job['sid'])).fetchone()
                if not ended_us:
                    raise ValueError('source manifest unavailable')
                if self.age_ms(job, ended_us[0]) > ttl:
                    result = dict(decision='unknown', reason='expired_capture')
                else:
                    result = analyse(self.cfg, job['sid'])
                if result['decision'] == 'fall':
                    event_us = job['start_us'] + result['at_ms'] * 1000
                    age = self.age_ms(job, event_us)
                    if age > ttl:
                        result.update(decision='unknown', reason='expired_capture', age_ms=age)
                    else:
                        result['event_id'] = self.store.create('fall', self.cfg.timeout,
                            event_key=f"session:{DEVICE}:{job['sid']}")['id']
            state, next_ms = 'done', now
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError) as error:
            result = dict(decision='unknown', reason=str(error))
            state, next_ms = 'queued', now + min(30, 2 ** min(5, job['attempts'] + 1)) * 1000
        with self.conn:
            self.conn.execute("""UPDATE care_detection_jobs SET state=?,next_ms=?,attempts=attempts+1,result=?
                                 WHERE sid=? AND state='queued'""", (state, next_ms, json.dumps(result), job['sid']))
        print(json.dumps(dict(session_id=job['sid'], status=state, **result)), flush=True)
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--live', action='store_true')
    mode.add_argument('--video', type=Path, help='preview a local video, without publishing by default')
    pose, model = pose_paths()
    parser.add_argument('--pose', default=pose, type=Path)
    parser.add_argument('--model', default=model, type=Path)
    parser.add_argument('--fps', type=int, default=15, choices=range(4, 16), metavar='4..15')
    parser.add_argument('--db', type=Path, help='synchronization manifest database')
    parser.add_argument('--cache', type=Path, help='original video cache')
    parser.add_argument('--care-db', type=Path, help='shared care SQLite database')
    parser.add_argument('--emit', action='store_true', help='publish a fall found in --video')
    parser.add_argument('--timeout', type=int, default=20, help='resident confirmation window in seconds')
    parser.add_argument('--max-age', type=int, default=120, help='maximum live event age in seconds')
    cfg = parser.parse_args()
    if not 1 <= cfg.timeout <= 3600 or not 1 <= cfg.max_age <= 3600:
        parser.error('timeout and max-age must be 1..3600 seconds')
    if cfg.emit and (cfg.live or not cfg.care_db):
        parser.error('--emit requires --video and --care-db')
    if cfg.live:
        if not all((cfg.db, cfg.care_db, cfg.cache)):
            parser.error('--live requires --db, --cache and --care-db')
        if cfg.db.resolve() == cfg.care_db.resolve():
            parser.error('use separate manifest and care databases')
        worker = LiveWorker(cfg)
        try:
            while True:
                if not worker.tick():
                    time.sleep(1)
        finally:
            worker.conn.close()
    else:
        result = analyse_frames(poses(cfg, cfg.video))
        if cfg.emit and result['decision'] == 'fall':
            digest = hashlib.sha256()
            with cfg.video.open('rb') as video:
                for chunk in iter(lambda: video.read(1024 * 1024), b''):
                    digest.update(chunk)
            result['event_id'] = CareStore(cfg.care_db).create('fall', cfg.timeout,
                event_key='manual:' + digest.hexdigest())['id']
        print(json.dumps(result), flush=True)


if __name__ == '__main__':
    main()
