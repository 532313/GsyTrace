import argparse
import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

from gsytrace.sync.original_receiver import cache_paths, matches_manifest


SESSION_FIELDS = ("version", "boot_id", "state", "started_us", "ended_us")
SEGMENT_FIELDS = ("track", "seq", "file", "start_us", "end_us", "bytes", "sha256")


def require(condition, message):
    if not condition:
        raise SystemExit(f"FAIL {message}")


def compare_manifest(db_path, device, evidence):
    session = json.loads((evidence / "session.json").read_text())
    sid = session["session_id"]
    key = (device, sid)
    expected_session = tuple(session[field] for field in SESSION_FIELDS)
    expected_segments = sorted(
        tuple(row[field] for field in SEGMENT_FIELDS)
        for row in map(json.loads, (evidence / "segments.jsonl").read_text().splitlines())
    )
    require(session["state"] == "complete", "SD session is not complete")
    uri = db_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        sessions = db.execute(
            """SELECT version, boot_id, state, started_us, ended_us
               FROM sessions WHERE device_id = ? AND session_id = ?""", key
        ).fetchall()
        segments = db.execute(
            """SELECT track, seq, file, start_us, end_us, bytes, sha256
               FROM segments WHERE device_id = ? AND session_id = ?
               ORDER BY track, seq""", key
        ).fetchall()
        jobs = db.execute(
            """SELECT track, seq, status FROM original_jobs
               WHERE device_id = ? AND session_id = ?""", key
        ).fetchall()
    require(sessions == [expected_session], "SQLite session differs from SD")
    require(segments == expected_segments, "SQLite segments differ from SD")
    print(f"PASS manifest sid={sid} session_rows=1 segment_rows={len(segments)}")
    return sid, {(row[0], row[1]): row for row in segments}, set(jobs)


def verify_originals(cache, device, sid, segments, jobs):
    for track in ("audio", "video"):
        require((track, 0) in segments, f"{track} 0 missing from manifest")
        require((track, 0, "ready") in jobs, f"{track} 0 job is not ready")
        final, partial = cache_paths(cache, (device, sid, track, 0))
        _, _, name, _, _, size, sha = segments[(track, 0)]
        require(final.name == name and final.is_file(), f"missing original {name}")
        require(not partial.exists(), f"stale partial {partial}")
        require(matches_manifest(final, size, sha), f"size or SHA-256 mismatch {name}")
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(final), "-f", "null", "-"],
            check=True,
        )
        print(f"PASS {name} bytes={size} sha256={sha} decode=ok")


def verify_log(log, device, sid, segment_count, resume_offset):
    lines = log.read_text().splitlines()
    job = f"device_id={device} id={sid}:video:0"
    requests = [
        (index, line) for index, line in enumerate(lines)
        if line.startswith(f"ORIGINAL_REQUEST {job} ")
    ]
    require(len(requests) == 2, "expected exactly two video transfer attempts")
    (first, first_line), (second, second_line) = requests
    require(f"{job} offset=0 " in first_line, "initial video offset is not zero")
    require(f"{job} offset={resume_offset} " in second_line, "resume offset differs from the injected drop")
    require(
        f"ORIGINAL_INJECT_DROP {job} offset={resume_offset} partial_bytes={resume_offset} final_exists=false"
        in lines[first + 1:second], "missing interrupted partial before the resume"
    )
    require(any(line.startswith(f"ORIGINAL_READY {job} ") for line in lines[second + 1:]),
            "missing ready event after resume")
    manifest = f"MANIFEST_COMMITTED device_id={device} session_id={sid} segments={segment_count}"
    commits = [line for line in lines if line.startswith(manifest + " ")]
    require(commits == [manifest + " result=stored", manifest + " result=already_present"],
            "expected one stored manifest and one identical duplicate")
    print(f"PASS resume 0 -> {resume_offset} -> ready; manifest stored -> already_present")


def main():
    parser = argparse.ArgumentParser()
    for field in ("db", "cache", "hub-log", "sd-copy"):
        parser.add_argument("--" + field, type=Path, required=True)
    parser.add_argument("--device", default="rv1106-01")
    parser.add_argument("--resume-offset", type=int, default=131072,
                        help="offset recorded after the injected drop")
    args = parser.parse_args()
    if args.resume_offset <= 0:
        parser.error("--resume-offset must be positive")

    sid, segments, jobs = compare_manifest(args.db, args.device, args.sd_copy)
    verify_originals(args.cache, args.device, sid, segments, jobs)
    verify_log(args.hub_log, args.device, sid, len(segments), args.resume_offset)
    print(f"PASS manifest and original transfer sid={sid}")


if __name__ == "__main__":
    main()
