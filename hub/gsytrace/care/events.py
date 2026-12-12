"""Persistent state for the single-home care demonstration."""
import argparse
import json
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import UUID, uuid4


def database_busy(error):
    # sqlite_errorname was added in Python 3.11.
    name = getattr(error, 'sqlite_errorname', '')
    return (name.startswith(('SQLITE_BUSY', 'SQLITE_LOCKED')) or
            str(error) in ('database is locked', 'database table is locked', 'database is busy'))


class CareError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class CareStore:
    event_schema = """
        CREATE TABLE IF NOT EXISTS care_events (
            id TEXT PRIMARY KEY, event_key TEXT UNIQUE,
            source TEXT NOT NULL CHECK(source IN ('test','fall','absence')),
            state TEXT NOT NULL CHECK(state IN ('pending','notified','cancelled','acknowledged')),
            created_ms INTEGER NOT NULL, deadline_ms INTEGER NOT NULL,
            updated_ms INTEGER NOT NULL
        )"""

    def __init__(self, db, clock=time.time):
        self.db = Path(db)
        self.clock = clock
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            schema = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='care_events'").fetchone()
            if schema and "'absence'" not in schema[0]:
                # SQLite cannot extend an existing CHECK in place. Keep rowid for receipt ordering.
                conn.execute("ALTER TABLE care_events RENAME TO care_events_legacy")
                conn.execute(self.event_schema)
                fields = "rowid,id,event_key,source,state,created_ms,deadline_ms,updated_ms"
                conn.execute(f"INSERT INTO care_events ({fields}) SELECT {fields} FROM care_events_legacy")
                conn.execute("DROP TABLE care_events_legacy")
            else:
                conn.execute(self.event_schema)
            conn.execute("CREATE INDEX IF NOT EXISTS care_deadlines ON care_events(state, deadline_ms)")
            # board() reads this index backwards, including SQLite's implicit rowid
            # tie-breaker. Its first row is the oldest pending or newest past event.
            conn.execute("""CREATE INDEX IF NOT EXISTS care_board_order ON care_events(
                         CASE state WHEN 'pending' THEN 0 ELSE 1 END DESC,
                         CASE WHEN state='pending' THEN created_ms END DESC, created_ms)
                         WHERE source IN ('test','fall')""")
            conn.execute("""CREATE TABLE IF NOT EXISTS care_absence_episode (
                         id INTEGER PRIMARY KEY CHECK(id=1), event_id TEXT NOT NULL)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS care_clips (
                         id TEXT PRIMARY KEY, boot_id TEXT NOT NULL, stream_id TEXT NOT NULL,
                         frame_us INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'queued'
                         CHECK(status IN ('queued','ready','unavailable')),
                         complete INTEGER, start_us INTEGER, end_us INTEGER, digest TEXT)""")
            conn.execute("CREATE INDEX IF NOT EXISTS care_clip_stream ON care_clips(boot_id,stream_id,status)")

    @contextmanager
    def transaction(self, *, timeout=5):
        with closing(sqlite3.connect(self.db, timeout=timeout)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            now = int(self.clock() * 1000)
            conn.execute("""UPDATE care_events SET state='notified', updated_ms=deadline_ms
                            WHERE state='pending' AND deadline_ms<=?""", (now,))
            yield conn, now

    @contextmanager
    def snapshot(self, *, timeout=5):
        """Read deadlines and results in one snapshot, writing only if an alert is due."""
        with closing(sqlite3.connect(self.db, timeout=timeout)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            first = conn.execute("""SELECT deadline_ms FROM care_events WHERE state='pending'
                                    ORDER BY deadline_ms LIMIT 1""").fetchone()
            now = int(self.clock() * 1000)
            if first is None or first[0] > now:
                yield conn, now
                return
        # Drop the read lock before competing with other writers. transaction()
        # checks deadlines again under the write lock, including concurrent actions.
        with self.transaction(timeout=timeout) as current:
            yield current

    @staticmethod
    def present(row, now):
        if row is None:
            return None
        fields = ('id', 'source', 'state', 'created_ms', 'deadline_ms', 'updated_ms')
        event = {name: row[name] for name in fields}
        event['remaining_s'] = max(0, (row['deadline_ms'] - now + 999) // 1000) if row['state'] == 'pending' else 0
        if 'clip_status' in row.keys() and row['clip_status'] is not None:
            event['clip'] = {'status': row['clip_status']}
            if row['clip_status'] == 'ready':
                event['clip']['complete'] = bool(row['clip_complete'])
        return event

    @staticmethod
    def validate_event_key(event_key):
        if not isinstance(event_key, str) or not 1 <= len(event_key) <= 256:
            raise ValueError("invalid care event key")

    @staticmethod
    def existing_event(conn, event_key, source):
        if event_key is None:
            return None
        row = conn.execute("SELECT * FROM care_events WHERE event_key=?", (event_key,)).fetchone()
        if row and row['source'] != source:
            raise ValueError("event key already used by another source")
        return row

    def insert_event(self, conn, now, source, event_key, state, deadline):
        event_id = str(uuid4())
        conn.execute("""INSERT INTO care_events (id,event_key,source,state,created_ms,deadline_ms,updated_ms)
                        VALUES (?,?,?,?,?,?,?)""", (event_id, event_key, source, state, now, deadline, now))
        return self.present(self.find(conn, event_id), now)

    def create(self, source, timeout_s, event_key=None, *, only_if_idle=False, capture=None,
               lock_timeout=5, check_deadline=None):
        if source not in ('test', 'fall') or type(timeout_s) is not int or not 1 <= timeout_s <= 3600:
            raise ValueError("expected test/fall and a confirmation window of 1..3600 seconds")
        if event_key is not None:
            self.validate_event_key(event_key)
        if capture is not None:
            boot_id, stream_id, frame_us = capture
            if (source != 'fall' or any(not isinstance(key, str) or str(UUID(key)) != key
                                       for key in (boot_id, stream_id))
                    or type(frame_us) is not int or not 0 < frame_us < 10**18):
                raise ValueError("invalid fall capture identity")
        with self.transaction(timeout=lock_timeout) as (conn, now):
            row = self.existing_event(conn, event_key, source)
            if row:
                return self.present(row, now)
            if only_if_idle and conn.execute(
                    """SELECT 1 FROM care_events WHERE source IN ('test','fall')
                       AND state='pending' LIMIT 1""").fetchone():
                return None
            # The caller may have waited for a write lock across a system suspend.
            if check_deadline is not None:
                check_deadline()
            event = self.insert_event(conn, now, source, event_key, 'pending', now + timeout_s * 1000)
            if capture is not None:
                conn.execute("INSERT INTO care_clips (id,boot_id,stream_id,frame_us) VALUES (?,?,?,?)",
                             (event['id'], boot_id, stream_id, frame_us))
            return event

    def create_absence(self, event_key):
        self.validate_event_key(event_key)
        with self.transaction() as (conn, now):
            row = self.existing_event(conn, event_key, 'absence')
            if row:
                return self.present(row, now)
            episode = conn.execute("SELECT event_id FROM care_absence_episode WHERE id=1").fetchone()
            if episode:
                return self.present(self.find(conn, episode['event_id']), now)
            event = self.insert_event(conn, now, 'absence', event_key, 'notified', now)
            conn.execute("INSERT INTO care_absence_episode (id,event_id) VALUES (1,?)", (event['id'],))
            return event

    def absence_open(self):
        with closing(sqlite3.connect(self.db, timeout=5)) as conn:
            return conn.execute("SELECT 1 FROM care_absence_episode WHERE id=1").fetchone() is not None

    def clear_absence(self):
        with self.transaction() as (conn, _):
            conn.execute("DELETE FROM care_absence_episode WHERE id=1")

    @staticmethod
    def find(conn, event_id):
        row = conn.execute("SELECT * FROM care_events WHERE id=?", (event_id,)).fetchone()
        if row is None:
            raise CareError(404, "The alert could not be found.")
        return row

    def board(self):
        with self.snapshot() as (conn, now):
            row = conn.execute("""SELECT * FROM care_events WHERE source IN ('test','fall')
                   ORDER BY CASE state WHEN 'pending' THEN 0 ELSE 1 END,
                            CASE WHEN state='pending' THEN created_ms END ASC,
                            created_ms DESC, rowid DESC LIMIT 1""").fetchone()
            if row and row['state'] in ('pending', 'cancelled'):
                return self.present(row, now)
            return None

    def family(self):
        with self.snapshot() as (conn, now):
            columns = """SELECT care_events.*, care_clips.status AS clip_status,
                         care_clips.complete AS clip_complete FROM care_events
                         LEFT JOIN care_clips USING(id)"""
            rows = conn.execute(columns + """ WHERE state IN ('notified','acknowledged')
                                     ORDER BY created_ms DESC, care_events.rowid DESC""").fetchall()
        return [self.present(row, now) for row in rows]

    @staticmethod
    def find_clip(conn, event_id, scope=None):
        clip = conn.execute("""SELECT care_clips.* FROM care_clips JOIN care_events USING(id)
                               WHERE id=? AND state IN ('notified','acknowledged')""", (event_id,)).fetchone()
        if clip is None or (scope is not None and (clip['boot_id'], clip['stream_id']) != scope):
            raise CareError(404, "No recording is available for this event.")
        return clip

    def clip(self, event_id, scope=None):
        with self.snapshot() as (conn, _):
            return dict(self.find_clip(conn, event_id, scope))

    def clip_jobs(self, boot_id, stream_id):
        with self.snapshot() as (conn, _):
            rows = conn.execute("""SELECT care_clips.id,boot_id,stream_id,frame_us
                                   FROM care_clips JOIN care_events USING(id)
                                   WHERE boot_id=? AND stream_id=? AND status='queued'
                                   AND state IN ('notified','acknowledged')
                                   ORDER BY care_events.created_ms LIMIT 20""", (boot_id, stream_id))
            return [dict(row) for row in rows]

    def clip_unavailable(self, event_id, scope):
        with self.transaction() as (conn, _):
            clip = self.find_clip(conn, event_id, scope)
            if clip['status'] != 'ready':
                conn.execute("UPDATE care_clips SET status='unavailable' WHERE id=?", (event_id,))

    def clip_ready(self, event_id, scope, *, complete, start_us, end_us, digest):
        with self.transaction() as (conn, _):
            self.find_clip(conn, event_id, scope)
            conn.execute("""UPDATE care_clips SET status='ready',complete=?,start_us=?,end_us=?,digest=?
                            WHERE id=?""", (complete, start_us, end_us, digest, event_id))

    def action(self, event_id, action):
        transitions = {'cancel': ('pending', 'cancelled'), 'help': ('pending', 'notified')}
        if action not in transitions:
            raise CareError(403, 'This action is not allowed.')
        expected, target = transitions[action]
        # Commit overdue transitions even if this action conflicts with the deadline.
        with self.transaction() as (conn, now):
            row = self.find(conn, event_id)
            if row['source'] == 'absence':
                raise CareError(403, "This action is not allowed.")
            if row['state'] == expected:
                conn.execute("UPDATE care_events SET state=?, updated_ms=? WHERE id=?",
                             (target, now, event_id))
                row = self.find(conn, event_id)
            if row['state'] == target or (action == 'help' and row['state'] == 'acknowledged'):
                return self.present(row, now)
        raise CareError(409, "The alert state changed. Refresh and try again.")

    def expire(self, *, timeout=5):
        with self.snapshot(timeout=timeout):
            pass


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Inject a labelled local test event")
    parser.add_argument('--db', type=Path, required=True)
    commands = parser.add_subparsers(dest='command', required=True)
    inject = commands.add_parser('test')
    inject.add_argument('--timeout', type=int, default=20, metavar='SECONDS')
    args = parser.parse_args()
    try:
        print(json.dumps(CareStore(args.db).create('test', args.timeout), ensure_ascii=False))
    except (ValueError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")
