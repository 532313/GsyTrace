import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("device_id")
    parser.add_argument("session_id")
    args = parser.parse_args()

    key = (args.device_id, args.session_id)
    uri = args.db.resolve().as_uri() + "?mode=ro"

    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("BEGIN")
            sessions = db.execute(
                """SELECT version, boot_id, state, started_us, ended_us
                   FROM sessions WHERE device_id = ? AND session_id = ?""",
                key,
            ).fetchall()
            segments = db.execute(
                """SELECT track, seq, file, bytes, sha256
                   FROM segments WHERE device_id = ? AND session_id = ?
                   ORDER BY track, seq""",
                key,
            ).fetchall()
    except sqlite3.Error as error:
        print(f"DB_QUERY_ERROR {error}", file=sys.stderr)
        return 2

    print(f"device_id={args.device_id} session_id={args.session_id}")
    print(f"session_rows={len(sessions)} segment_rows={len(segments)}")
    for version, boot_id, state, started_us, ended_us in sessions:
        print(f"version={version} boot_id={boot_id} state={state} "
              f"started_us={started_us} ended_us={ended_us}")
    for track, seq, file, size, sha256 in segments:
        print(f"{track} seq={seq} file={file} bytes={size} sha256={sha256}")
    return 0 if sessions else 1


if __name__ == "__main__":
    raise SystemExit(main())
