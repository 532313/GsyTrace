"""Serve one bounded M2 excerpt. The M3 Hub remains the owner of original transfers."""
import argparse
import bisect
import hashlib
import json
import sqlite3
import struct
import subprocess
import sys
import time
import wave
from contextlib import closing
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

WIDTH, HEIGHT, FPS, RATE = 160, 90, 10, 16000
STEP = 1_000_000 // FPS
PIXELS = WIDTH * HEIGHT * 2
SAMPLES = RATE // FPS
DEVICE = "rv1106-01"


def original(cfg, row, track):
    from original_receiver import cache_paths, matches_manifest
    key = (DEVICE, cfg.sid, track, row["seq"])
    path, _ = cache_paths(cfg.cache, key)
    if matches_manifest(path, row["bytes"], row["sha256"]):
        print("HIT", row["file"], flush=True)
        return path
    command = [sys.executable, cfg.m3 / "original_receiver.py", "--db", cfg.db,
               "--cache", cfg.cache, "request", *key[:3], str(key[3])]
    subprocess.run(command, check=True, timeout=15)
    deadline = time.monotonic() + 65
    with closing(sqlite3.connect(cfg.db)) as conn:
        while time.monotonic() < deadline:
            job = conn.execute("SELECT status,error FROM original_jobs WHERE "
                               "device_id=? AND session_id=? AND track=? AND seq=?", key).fetchone()
            if job and job[0] == "error":
                raise ValueError(f"{path.name}: {job[1]}")
            if job and job[0] == "ready" and matches_manifest(path, row["bytes"], row["sha256"]):
                print("FETCHED", row["file"], flush=True)
                return path
            time.sleep(0.15)
    raise TimeoutError(f"{path.name}: M3 sender did not deliver within 65 s")


def segments(cfg, track, begin, end):
    from sources import manifest
    _, rows = manifest(cfg.db, DEVICE, cfg.sid, track)
    selected = [r for r in rows if r["start_us"] < end and r["end_us"] > begin]
    cursor = begin
    for r in selected:
        if max(begin, r["start_us"]) != cursor:
            raise ValueError(f"{track} gap or overlap near {cursor}")
        cursor = min(end, r["end_us"])
    if cursor != end:
        raise ValueError(f"{track} does not cover requested interval")
    return [(r, original(cfg, r, track)) for r in selected]


def video_slots(cfg, begin, end):
    slots = {}
    for r, path in segments(cfg, "video", begin, end):
        info = json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_frames", "-show_streams",
            "-show_entries", "stream=time_base:frame=best_effort_timestamp", "-of", "json", path]))
        unit = Fraction(info["streams"][0]["time_base"]) * 1_000_000
        pts = [int(x["best_effort_timestamp"]) for x in info["frames"]]
        if not pts or pts[0] != 0 or any(a >= b for a, b in zip(pts, pts[1:])):
            raise ValueError(f"invalid PTS in {path.name}")
        times = list(range(begin, end, STEP))
        picks = {}
        for i, t in enumerate(times):
            if r["start_us"] <= t < r["end_us"]:
                n = bisect.bisect_right(pts, Fraction(t-r["start_us"]) / unit) - 1
                picks.setdefault(n, []).append(i)
        if not picks:
            continue
        select = "+".join(f"eq(n\\,{n})" for n in picks)
        raw = subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", path,
            "-map", "0:v:0", "-vf", f"select={select},scale={WIDTH}:{HEIGHT}:flags=bilinear",
            "-vsync", "0", "-threads", "1", "-pix_fmt", "rgb565le", "-f", "rawvideo", "-"])
        if len(raw) != len(picks) * PIXELS:
            raise ValueError("short RGB565 decode")
        for j, (n, indices) in enumerate(picks.items()):
            picture = raw[j*PIXELS:(j+1)*PIXELS]
            for i in indices:
                slots[i] = (r["start_us"] + round(pts[n]*unit), picture)
    return slots


def audio_bytes(cfg, begin, end):
    from sources import check_wav
    result = bytearray()
    for r, path in segments(cfg, "audio", begin, end):
        check_wav(path, r["end_us"] - r["start_us"])
        with wave.open(str(path), "rb") as w:
            first = round(Fraction((max(begin, r["start_us"])-r["start_us"])*RATE, 1_000_000))
            # Cumulative counts anchor each slice to the same output clock.
            upto = round(Fraction((min(end, r["end_us"])-begin)*RATE, 1_000_000))
            w.setpos(first)
            result.extend(w.readframes(upto-len(result)//2))
    if len(result) != (end-begin)*RATE*2//1_000_000:
        raise ValueError("short original PCM")
    return result


def build(cfg):
    from sources import manifest
    session, _ = manifest(cfg.db, DEVICE, cfg.sid, "video")
    origin = session["started_us"]
    offset = cfg.start_ms * 1000
    begin, end = origin + offset, origin + offset + cfg.seconds * 1_000_000
    pictures = video_slots(cfg, begin, end)
    pcm = audio_bytes(cfg, begin, end)
    count = cfg.seconds * FPS
    result = bytearray(struct.pack("<4sIIIIIQ", b"GSY6", WIDTH, HEIGHT, RATE, count, FPS, offset))
    labels = []
    for i in range(count):
        source, rgb = pictures[i]
        result.extend(struct.pack("<Q", source-origin))
        result.extend(rgb)
        result.extend(pcm[2*SAMPLES*i:2*SAMPLES*(i+1)])
        labels.append({"slot": i, "source_us": source-origin, "rgb_sha256": hashlib.sha256(rgb).hexdigest()})
    trace = {"sid": cfg.sid, "boot_id": session["boot_id"], "start_us": offset, "frames": labels,
             "pcm_sha256": hashlib.sha256(pcm).hexdigest(), "bytes": len(result)}
    cfg.audit.write_text(json.dumps(trace, indent=2)+"\n")
    return bytes(result)


class ClipHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/clip":
            self.send_error(404)
            return
        try:
            payload = build(self.server.cfg)
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as e:
            print("CLIP_ERROR", str(e), flush=True)
            self.send_error(503, "playback source unavailable")
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        print("SENT",len(payload), flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for name in ("db", "cache", "m3", "m4", "audit"):
        p.add_argument("--"+name, type=Path, required=True)
    p.add_argument("--sid", required=True)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=18778)
    p.add_argument("--start-ms", type=int, default=22000)
    p.add_argument("--seconds", type=int, default=8)
    cfg = p.parse_args()
    if not 1 <= cfg.seconds <= 30 or cfg.start_ms < 0:
        p.error("expected 1..30 seconds and nonnegative start-ms")
    sys.path[:0] = [str(cfg.m3.resolve()), str(cfg.m4.resolve())]
    with HTTPServer((cfg.host, cfg.port), ClipHandler) as server:
        server.cfg = cfg
        print("LISTEN", server.server_address, cfg.sid, flush=True)
        server.serve_forever()
