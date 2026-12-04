"""Verify a retained session, its selected playback excerpt, and cached originals."""
import argparse
import hashlib
import json
import sqlite3
import struct
import time
import urllib.request
from contextlib import closing
from pathlib import Path
from uuid import UUID


def read_manifest(state, device, session_id):
    key = (device, session_id)
    uri = (state / "hub.db").resolve().as_uri() + "?mode=ro"
    deadline = time.monotonic() + 90
    with closing(sqlite3.connect(uri, uri=True)) as db:
        while True:
            session = db.execute(
                """SELECT device_id, session_id, boot_id, state, started_us, ended_us
                   FROM sessions WHERE device_id = ? AND session_id = ?""", key
            ).fetchone()
            if session and session[3] == "complete":
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(session_id)
            time.sleep(1)
        rows = db.execute(
            """SELECT track, seq, file, start_us, end_us, bytes, sha256
               FROM segments WHERE device_id = ? AND session_id = ? ORDER BY track, seq""", key
        ).fetchall()
        if not rows or db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("manifest or database")
    digest = hashlib.sha256(json.dumps([session, rows], separators=(",", ":")).encode()).hexdigest()
    print("manifest", len(rows), digest, flush=True)
    return rows


def check_clip(host, port, start_ms, seconds):
    with urllib.request.urlopen(f"http://{host}:{port}/clip", timeout=150) as response:
        blob = response.read()
    fps = 10
    width, height, rate = 160, 90, 16000
    frames = seconds * fps
    header = struct.Struct("<4sIIIIIQ")
    expected = (b"GSY6", width, height, rate, frames, fps, start_ms * 1000)
    frame_bytes = 8 + width * height * 2 + (rate // fps) * 2
    if len(blob) != header.size + frames * frame_bytes or header.unpack_from(blob) != expected:
        raise ValueError("clip does not match the expected selection")
    print("clip", len(blob), hashlib.sha256(blob).hexdigest())


def check_originals(state, device, session_id, rows, sequence):
    files = {row[0]: row for row in rows if row[1] == sequence}
    for track in ("audio", "video"):
        if track not in files:
            raise ValueError(f"missing {track} sequence {sequence}")
        _, _, name, _, _, length, expected = files[track]
        path = state / "cache" / device / session_id / name
        if path.stat().st_size != length or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError(name)
        print("original", name, length, expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18878)
    parser.add_argument("--device", default="rv1106-01")
    parser.add_argument("--session", type=UUID, required=True)
    parser.add_argument("--sequence", type=int, required=True)
    parser.add_argument("--start-ms", type=int, required=True)
    parser.add_argument("--seconds", type=int, required=True)
    args = parser.parse_args()
    if args.sequence < 0 or args.start_ms < 0 or not 1 <= args.seconds <= 30:
        parser.error("expected a non-negative sequence/start and 1–30 seconds")
    root = Path("/opt/gsytrace/current").resolve()
    state = Path("/var/lib/gsytrace")
    if root.name != args.version:
        raise ValueError(root)
    print("active", root, (root / "RELEASE").read_text().strip(), flush=True)
    session_id = str(args.session)
    rows = read_manifest(state, args.device, session_id)
    check_clip(args.host, args.port, args.start_ms, args.seconds)
    check_originals(state, args.device, session_id, rows, args.sequence)


if __name__ == "__main__":
    main()
