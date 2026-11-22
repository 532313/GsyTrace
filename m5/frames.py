"""Extract and independently reselect the displayed frame at an M4 source time."""
import argparse
import hashlib
import json
import subprocess
import sys
from bisect import bisect_right
from contextlib import closing
from fractions import Fraction
from pathlib import Path

from caption import FRAME_PROMPT, LOCK, sha256

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "m4"))
from sources import connect_readonly, video_sources

DEVICE = "rv1106-01"
TRIALS = Path(__file__).with_name("trials.json")


def locate(root, case):
    sid, audio_seq = case["sid"], case["audio_seq"]
    with closing(connect_readonly(root / "review.sqlite3")) as db:
        note = db.execute("""SELECT a.boot_id, a.started_us, a.mode, n.revision, n.observation
            FROM attempts a JOIN notes n USING(session_id)
            WHERE a.device_id=? AND a.session_id=? AND n.seq=?""",
                          (DEVICE, sid, audio_seq)).fetchone()
        links = db.execute("""SELECT video_seq, sha256 FROM evidence
            WHERE session_id=? AND audio_seq=?""", (sid, audio_seq)).fetchall()
    if not note or note["revision"] < 1:
        raise ValueError(f"{sid}: missing confirmed M4 note")
    if case["trial"] == 3 and (note["mode"] != "spoken_only" or note["observation"] != ""):
        raise ValueError("expected third M4 note with empty observation")
    target = note["started_us"] + case["target_us"]
    hub = root / "hub.sqlite3"
    with closing(connect_readonly(hub)) as db:
        audio = db.execute("""SELECT start_us, end_us FROM segments WHERE device_id=?
            AND session_id=? AND track='audio' AND seq=?""", (DEVICE, sid, audio_seq)).fetchone()
    if not audio or not audio["start_us"] <= target < audio["end_us"]:
        raise ValueError("target outside the selected WAV")
    videos = video_sources(hub, root / "cache", DEVICE, sid)
    matches = [v for v in videos if v.start_us <= target < v.end_us]
    if len(matches) != 1:
        raise ValueError(f"{sid}: target lies in a gap or overlapping video segments")
    video = matches[0]
    if (video.boot_id != note["boot_id"] or video.started_us != note["started_us"]
            or (video.seq, video.sha256) not in {(row[0], row[1]) for row in links}):
        raise ValueError("M3 original and M4 source link disagree")
    return video, target, audio


def select_frame(video, target):
    cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_frames",
           "-show_streams", "-show_entries", "stream=time_base,duration_ts:frame=best_effort_timestamp",
           "-of", "json", video.path]
    info = json.loads(subprocess.check_output(cmd))
    stream, = info["streams"]
    ticks = [int(frame["best_effort_timestamp"]) for frame in info["frames"]]
    unit_us = Fraction(stream["time_base"]) * 1_000_000
    end_tick = int(stream["duration_ts"])
    if (not ticks or ticks[0] != 0 or any(b <= a for a, b in zip(ticks, ticks[1:]))
            or end_tick <= ticks[-1]
            or abs(end_tick * unit_us - (video.end_us - video.start_us)) > unit_us):
        raise ValueError(f"{video.file}: unexpected PTS timeline")
    elapsed = target - video.start_us
    index = bisect_right(ticks, Fraction(elapsed) / unit_us) - 1
    next_tick = ticks[index + 1] if index + 1 < len(ticks) else end_tick
    if index < 0 or not ticks[index] * unit_us <= elapsed < next_tick * unit_us:
        raise ValueError("no displayed frame for this target")
    return index, ticks[index], next_tick, stream["time_base"]


def decode_png(path, field, value):
    # The first pass selects the decoded ordinal n. Verification selects the PTS.
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-copyts", "-i", path,
           "-map", "0:v:0", "-vf", f"select=eq({field}\\,{value})", "-vsync", "0",
           "-frames:v", "1", "-threads", "1", "-c:v", "png", "-f", "image2pipe", "pipe:1"]
    image = subprocess.check_output(cmd)
    if not image.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("decoder did not return a PNG")
    return image


def process(action, root, out, case):
    video, target, audio = locate(root, case)
    index, pts, next_pts, time_base = select_frame(video, target)
    unit_us = Fraction(time_base) * 1_000_000
    actual = video.start_us + round(pts * unit_us)
    if not audio["start_us"] <= actual < audio["end_us"]:
        raise ValueError("displayed frame starts outside the selected audio interval")
    field, value = ("n", index) if action == "extract" else ("pts", pts)
    image = decode_png(video.path, field, value)
    record = {**case, "device": DEVICE, "boot_id": video.boot_id, "video": video.file,
              "video_sha256": video.sha256, "session_start_us": video.started_us,
              "segment_start_us": video.start_us, "segment_end_us": video.end_us,
              "audio_start_us": audio["start_us"], "audio_end_us": audio["end_us"],
              "frame_index": index, "pts": pts, "next_pts": next_pts, "time_base": time_base,
              "source_us": actual, "session_offset_us": actual - video.started_us,
              "target_minus_frame_us": target - actual,
              "frame_sha256": hashlib.sha256(image).hexdigest()}
    folder = out / f"trial-{case['trial']}"
    if action == "extract":
        folder.mkdir(parents=True, exist_ok=False)
        (folder / "frame.png").write_bytes(image)
        (folder / "source.json").write_text(json.dumps(record, indent=2) + "\n")
    else:
        saved = json.loads((folder / "source.json").read_text())
        caption = json.loads((folder / "caption.json").read_text())
        if (saved != record or sha256(folder / "frame.png") != record["frame_sha256"]
                or caption["source"] != record or caption["frame_sha256"] != record["frame_sha256"]
                or caption["lock_sha256"] != sha256(LOCK) or caption["kind"] != "model_caption"
                or caption["prompt"] != FRAME_PROMPT or not caption["text"].strip()):
            raise ValueError(f"{folder}: reproduction or caption binding failed")
    print(f"{action} OK trial={case['trial']} {video.file} n={index} pts={pts} "
          f"session={record['session_offset_us']}us delta={target - actual}us", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["extract", "verify"])
    parser.add_argument("--m4", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    cases = json.loads(TRIALS.read_text())
    if [c["trial"] for c in cases] != [1, 2, 3] or len({c["sid"] for c in cases}) != 3:
        raise ValueError("expected three distinct M4 sessions")
    for case in cases:
        process(args.action, args.m4, args.out, case)


if __name__ == "__main__":
    main()
