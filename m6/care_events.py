"""Persistent state for the single-home care demonstration."""
import argparse
import json
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4


class CareError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class CareStore:
    def __init__(self, db, clock=time.time):
        self.db = Path(db)
        self.clock = clock
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS care_events (
                    id TEXT PRIMARY KEY, event_key TEXT UNIQUE,
                    source TEXT NOT NULL CHECK(source IN ('test','fall')),
                    state TEXT NOT NULL CHECK(state IN ('pending','notified','cancelled','acknowledged')),
                    created_ms INTEGER NOT NULL, deadline_ms INTEGER NOT NULL,
                    updated_ms INTEGER NOT NULL
                )""")
            conn.execute("CREATE INDEX IF NOT EXISTS care_deadlines ON care_events(state, deadline_ms)")
            conn.execute("""CREATE TABLE IF NOT EXISTS care_board_clock (
                         device_id TEXT PRIMARY KEY, boot_id TEXT NOT NULL,
                         mono_us INTEGER NOT NULL, seen_ms INTEGER NOT NULL)""")
            conn.commit()

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.db, timeout=5)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            now = int(self.clock() * 1000)
            conn.execute("""UPDATE care_events SET state='notified', updated_ms=deadline_ms
                            WHERE state='pending' AND deadline_ms<=?""", (now,))
            yield conn, now

    @staticmethod
    def present(row, now):
        if row is None:
            return None
        fields = ('id', 'source', 'state', 'created_ms', 'deadline_ms', 'updated_ms')
        event = {name: row[name] for name in fields}
        event['remaining_s'] = max(0, (row['deadline_ms'] - now + 999) // 1000) if row['state'] == 'pending' else 0
        return event

    def create(self, source, timeout_s, event_key=None, *, only_if_idle=False):
        if source not in ('test', 'fall') or type(timeout_s) is not int or not 1 <= timeout_s <= 3600:
            raise ValueError("expected test/fall and a confirmation window of 1..3600 seconds")
        if event_key is not None and (not isinstance(event_key, str) or not 1 <= len(event_key) <= 256):
            raise ValueError("invalid care event key")
        with self.transaction() as (conn, now):
            if event_key:
                row = conn.execute("SELECT * FROM care_events WHERE event_key=?", (event_key,)).fetchone()
                if row:
                    if row['source'] != source:
                        raise ValueError("event key already used by another source")
                    return self.present(row, now)
            if only_if_idle and conn.execute(
                    "SELECT 1 FROM care_events WHERE state IN ('pending','notified') LIMIT 1").fetchone():
                return None
            event_id = str(uuid4())
            conn.execute("""INSERT INTO care_events (id,event_key,source,state,created_ms,deadline_ms,updated_ms)
                            VALUES (?,?,?,'pending',?,?,?)""",
                         (event_id, event_key, source, now, now + timeout_s * 1000, now))
            return self.present(self.find(conn, event_id), now)

    @staticmethod
    def find(conn, event_id):
        row = conn.execute("SELECT * FROM care_events WHERE id=?", (event_id,)).fetchone()
        if row is None:
            raise CareError(404, "找不到这条事件。")
        return row

    def board(self, clock_sample=None):
        with self.transaction() as (conn, now):
            if clock_sample:
                boot, monotonic_us = clock_sample
                conn.execute("""INSERT INTO care_board_clock VALUES ('rv1106-01', ?, ?, ?)
                            ON CONFLICT(device_id) DO UPDATE SET boot_id=excluded.boot_id,
                            mono_us=excluded.mono_us, seen_ms=excluded.seen_ms
                            WHERE boot_id<>excluded.boot_id OR mono_us<excluded.mono_us""",
                             (boot, monotonic_us, now))
            row = conn.execute("""SELECT * FROM care_events
                   ORDER BY CASE state WHEN 'pending' THEN 0 WHEN 'notified' THEN 1 ELSE 2 END,
                            CASE WHEN state IN ('pending','notified') THEN created_ms END ASC,
                            updated_ms DESC, rowid DESC LIMIT 1""").fetchone()
            return self.present(row, now)

    def family(self):
        with self.transaction() as (conn, now):
            # Outstanding alerts precede receipts; older unanswered events remain actionable.
            pending = conn.execute("""SELECT * FROM care_events WHERE state='notified'
                                      ORDER BY created_ms, rowid""")
            recent = conn.execute("""SELECT * FROM care_events WHERE state='acknowledged'
                                     ORDER BY updated_ms DESC, rowid DESC LIMIT 10""")
            return [self.present(row, now) for rows in (pending, recent) for row in rows]

    def action(self, event_id, action):
        transitions = {'cancel': ('pending', 'cancelled'), 'help': ('pending', 'notified'),
                       'ack': ('notified', 'acknowledged')}
        expected, target = transitions[action]
        # Commit overdue transitions even if this action conflicts with the deadline.
        with self.transaction() as (conn, now):
            row = self.find(conn, event_id)
            if row['state'] == expected:
                conn.execute("UPDATE care_events SET state=?, updated_ms=? WHERE id=?",
                             (target, now, event_id))
                row = self.find(conn, event_id)
            if row['state'] == target or (action == 'help' and row['state'] == 'acknowledged'):
                return self.present(row, now)
        raise CareError(409, "事件状态已更新，请刷新。")

    def expire(self):
        with self.transaction():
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
