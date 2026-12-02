"""Analyse completed M2 video sessions locally and publish fresh possible falls."""
import argparse
import hashlib
import json
import math
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from care_events import CareStore
from hub import DEVICE, original

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE / 'm4'))
sys.path.insert(0, str(SOURCE / 'm3'))
from sources import connect_readonly, manifest


@dataclass
class Body:
    hip_x: float
    hip_y: float
    shoulder_x: float
    shoulder_y: float
    standing: bool
    floor_y: float


def subject(people):
    """Reject a second plausible person; the runner also emits weak proposals."""
    plausible = []
    for person in people:
        points = person['keypoints']
        if (not math.isfinite(person['score']) or len(points) != 17
                or any(len(p) != 3 or not all(math.isfinite(v) for v in p) for p in points)):
            raise ValueError('invalid pose output')
        has_torso = (max(points[i][2] for i in (5, 6)) >= .45
                     and max(points[i][2] for i in (11, 12)) >= .45)
        if person['score'] >= .50 or has_torso:
            plausible.append(person)
    if len(people) == 1:
        return people[0]  # a brief low-confidence observation may be followed by recovery
    if len(plausible) == 1 and plausible[0]['score'] >= .50:
        return plausible[0]
    return None


def body(frame, person):
    points = person['keypoints']
    if person['score'] < .50 or any(points[i][2] < .45 for i in (5, 6, 11, 12)):
        return None
    # Work in units of frame height, so the angle is independent of the aspect ratio.
    def pair(left, right):
        return ((points[left][0] + points[right][0]) * .5 * frame['width'] / frame['height'],
                (points[left][1] + points[right][1]) * .5)
    sx, sy = pair(5, 6)
    hx, hy = pair(11, 12)
    kx, ky = pair(13, 14)
    ax, ay = pair(15, 16)
    torso = math.hypot(sx - hx, sy - hy)
    if torso < .025:
        return None
    legs_visible = all(points[i][2] >= .4 for i in (13, 14, 15, 16))
    standing = (legs_visible and hy - sy > 1.5 * abs(hx - sx)
                and ky - hy > .32 * torso and ay - ky > .32 * torso
                and abs(kx - hx) < (ky - hy) and abs(ax - kx) < (ay - ky))
    return Body(hx, hy, sx, sy, standing, ay)


class FallSequence:
    """Require an observed standing subject, a quick drop and sustained low torso."""
    def __init__(self):
        self.last_t = None
        self.frames = self.usable = self.non_single = self.standing_frames = 0
        self.confirmed = None
        self.ever_low = self.lost_track = self.interrupted_low = False
        self.reset_track()

    def reset_track(self):
        self.previous = self.reference = self.standing_since = self.low_since = None
        self.weak = False
        self.recovery_until = None

    def observe(self, frame, offset=0):
        if frame['width'] <= 0 or frame['height'] <= 0 or not math.isfinite(frame['t_ms']) or frame['t_ms'] < 0:
            raise ValueError('invalid source dimensions or timestamp')
        t = int(frame['t_ms']) + offset
        if self.last_t is not None and t <= self.last_t:
            raise ValueError('non-monotonic pose frames')
        if self.last_t is not None and t - self.last_t > 550:
            self.lost_track |= self.reference is not None
            self.reset_track()
        self.last_t = t
        self.frames += 1
        person = subject(frame['people'])
        item = body(frame, person) if person is not None else None
        if item is None:
            if (person is not None and self.reference is not None and self.previous is not None
                    and t - self.previous[0] <= 350):
                self.weak = True
                self.interrupted_low |= self.low_since is not None
                self.standing_since = None
                return
            self.lost_track |= self.reference is not None
            self.non_single += int(person is None)
            self.reset_track()
            return
        self.usable += 1
        if self.reference is not None and self.previous is not None:
            previous_t, previous = self.previous
            height = self.reference[1].floor_y - self.reference[1].shoulder_y
            dt = (t - previous_t) / 1000
            travel = math.hypot(item.hip_x - previous.hip_x, item.hip_y - previous.hip_y)
            if self.weak:
                # Check both ends of the torso against the last reliable observation.
                # The missing interval contributes zero time to the required low hold.
                shoulder_travel = math.hypot(item.shoulder_x - previous.shoulder_x,
                                             item.shoulder_y - previous.shoulder_y)
                continuous = dt <= .35 and max(travel, shoulder_travel) <= height * (.08 + 1.5 * dt)
                if continuous:
                    if self.low_since is not None:
                        self.low_since = t
                    self.recovery_until = t + 250
            else:
                continuous = travel <= height * (.36 + 1.6 * dt)
            if not continuous:
                self.lost_track = True
                self.reset_track()
        self.weak = False
        self.previous = (t, item)
        if item.standing:
            if self.standing_since is None:
                self.standing_since = t
            if t - self.standing_since >= 250:
                self.reference = (t, item)
                self.standing_frames += 1
            self.low_since = None
            return
        self.standing_since = None
        if self.reference is None:
            return
        stood_at, upright = self.reference
        height = upright.floor_y - upright.shoulder_y
        horizontal = abs(item.hip_x - item.shoulder_x) > 1.35 * abs(item.hip_y - item.shoulder_y)
        low = (horizontal and item.hip_y - upright.hip_y > .24 * height
               and item.hip_y >= upright.floor_y - .25 * height)
        if not low:
            self.low_since = None
        elif self.low_since is None and t - stood_at <= 1500:
            self.low_since = t
            self.ever_low = True
        elif self.low_since is not None and t - self.low_since >= 1250 and self.confirmed is None:
            self.confirmed = t

    def result(self):
        if self.confirmed is not None:
            decision, reason = 'fall', 'rapid_hip_drop_and_sustained_low_torso'
        elif self.usable == 0 or self.non_single > self.frames / 2:
            decision, reason = 'unknown', 'insufficient_single_person_keypoints'
        elif self.standing_frames == 0:
            decision, reason = 'unknown', 'no_standing_reference'
        elif (self.lost_track or self.weak or self.interrupted_low
              or (self.recovery_until is not None and self.last_t < self.recovery_until)):
            decision, reason = 'unknown', 'interrupted_single_person_track'
        elif self.ever_low:
            decision, reason = 'clear', 'low_posture_not_sustained'
        else:
            decision, reason = 'clear', 'no_qualifying_rapid_drop'
        return dict(decision=decision, reason=reason, at_ms=self.confirmed,
                    frames=self.frames, usable=self.usable)


def poses(cfg, path):
    result = subprocess.run([cfg.pose, '--model', cfg.model, '--video', path, '--fps', str(cfg.fps)],
                            check=True, stdout=subprocess.PIPE, timeout=180, encoding='utf-8')
    frames = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    if not frames:
        raise ValueError('pose runner returned no sampled frames')
    return frames


def analyse_session(cfg, sid, fetch=original, infer=poses):
    session, video = manifest(cfg.db, DEVICE, sid, 'video')
    sequence = FallSequence()
    previous_end = None
    for row in sorted(video, key=lambda r: r['start_us']):
        if previous_end is not None:
            if row['start_us'] < previous_end:
                raise ValueError('video segments overlap')
            if row['start_us'] - previous_end > 550_000:
                sequence.lost_track |= sequence.reference is not None
                sequence.reset_track()
        offset = (row['start_us'] - session['started_us']) // 1000
        path = fetch(cfg, sid, row, 'video')
        for frame in infer(cfg, path):
            # The final container frame can reach the next segment's boundary after rounding.
            if frame['t_ms'] * 1000 < row['end_us'] - row['start_us']:
                sequence.observe(frame, offset)
        previous_end = row['end_us']
    return sequence.result()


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
    parser.add_argument('--pose', required=True, type=Path)
    parser.add_argument('--model', required=True, type=Path)
    parser.add_argument('--fps', type=int, default=8, choices=range(4, 16), metavar='4..15')
    parser.add_argument('--db', type=Path, help='M3 manifest database')
    parser.add_argument('--cache', type=Path, help='M3 original video cache')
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
            parser.error('use separate M3 and care databases')
        cfg.m3 = SOURCE / 'm3'
        worker = LiveWorker(cfg)
        try:
            while True:
                if not worker.tick():
                    time.sleep(1)
        finally:
            worker.conn.close()
    else:
        sequence = FallSequence()
        for frame in poses(cfg, cfg.video):
            sequence.observe(frame)
        result = sequence.result()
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
