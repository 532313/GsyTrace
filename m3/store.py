import sqlite3
from contextlib import closing

SCHEMA = """
BEGIN;

CREATE TABLE IF NOT EXISTS sessions (
    device_id   TEXT    NOT NULL,
    session_id  TEXT    NOT NULL,
    version     INTEGER NOT NULL,
    boot_id     TEXT    NOT NULL,
    state       TEXT    NOT NULL,
    started_us  INTEGER NOT NULL,
    ended_us    INTEGER NOT NULL,
    PRIMARY KEY (device_id, session_id)
);

CREATE TABLE IF NOT EXISTS segments (
    device_id   TEXT    NOT NULL,
    session_id  TEXT    NOT NULL,
    track       TEXT    NOT NULL,
    seq         INTEGER NOT NULL,
    file        TEXT    NOT NULL,
    start_us    INTEGER NOT NULL,
    end_us      INTEGER NOT NULL,
    bytes       INTEGER NOT NULL,
    sha256      TEXT    NOT NULL,
    PRIMARY KEY (device_id, session_id, track, seq),
    FOREIGN KEY (device_id, session_id)
        REFERENCES sessions (device_id, session_id)
);

COMMIT;
"""


class ManifestConflict(Exception):
    pass


def init_db(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.executescript(SCHEMA)


def store_manifest(path, device_id, session, segments):
    key = (device_id, session["session_id"])
    metadata = (
        session["version"], session["boot_id"], session["state"],
        session["started_us"], session["ended_us"],
    )
    rows = sorted(
        (
            part["track"], part["seq"], part["file"], part["start_us"],
            part["end_us"], part["bytes"], part["sha256"],
        )
        for part in segments
    )

    with closing(sqlite3.connect(path, timeout=2.0, isolation_level=None)) as db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")
        try:
            existing = db.execute(
                """SELECT version, boot_id, state, started_us, ended_us
                   FROM sessions WHERE device_id = ? AND session_id = ?""",
                key,
            ).fetchone()

            if existing is None:
                db.execute(
                    """INSERT INTO sessions
                       (device_id, session_id, version, boot_id, state, started_us, ended_us)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    key + metadata,
                )
                db.executemany(
                    """INSERT INTO segments
                       (device_id, session_id, track, seq, file, start_us, end_us, bytes, sha256)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (key + row for row in rows),
                )
                result = "stored"
            else:
                stored_rows = db.execute(
                    """SELECT track, seq, file, start_us, end_us, bytes, sha256
                       FROM segments WHERE device_id = ? AND session_id = ?
                       ORDER BY track, seq""",
                    key,
                ).fetchall()
                if existing != metadata or stored_rows != rows:
                    raise ManifestConflict("same session key has different content")
                result = "already_present"

            db.commit()
        except Exception:
            db.rollback()
            raise

    return result
