"""Serve recording excerpts and frames from the original transfer service."""
import argparse
import bisect
import hashlib
import json
import os
import re
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave
from contextlib import closing
from dataclasses import asdict, dataclass
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import UUID

from gsytrace.playback.frame_preview import FramePreview, FrameRequestError
from gsytrace.playback.page import PLAYBACK_PAGE

WIDTH, HEIGHT, FPS, RATE = 160, 90, 10, 16000
STEP = 1_000_000 // FPS
PIXELS = WIDTH * HEIGHT * 2
SAMPLES = RATE // FPS
DEVICE = "rv1106-01"
STEP_MS = STEP // 1000


def parse_session_id(sid):
    if not isinstance(sid, str) or str(UUID(sid)) != sid:
        raise ValueError("Select a valid recording.")
    return sid


@dataclass(frozen=True)
class Selection:
    session_id: str
    start_ms: int
    end_ms: int

    @classmethod
    def parse(cls, value):
        try:
            sid, begin, end = (value[name] for name in ("session_id", "start_ms", "end_ms"))
            parse_session_id(sid)
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("Select a valid recording.") from error
        if (type(begin) is not int or type(end) is not int or begin < 0
                or not 1000 <= end - begin <= 30_000 or (end - begin) % STEP_MS):
            raise ValueError("Select a clip between 1 and 30 seconds long.")
        return cls(sid, begin, end)


def write_json(path, value):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=f".{path.name}.", delete=False) as stream:
        staged = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)


def available_sessions(db, session_id=None):
    from gsytrace.sync.sources import connect_readonly
    with closing(connect_readonly(db)) as conn:
        rows = conn.execute(
            """SELECT s.session_id, s.started_us, s.ended_us,
                      MIN(CASE WHEN t.track='video' THEN t.start_us END),
                      MIN(CASE WHEN t.track='audio' THEN t.start_us END),
                      MAX(CASE WHEN t.track='video' THEN t.end_us END),
                      MAX(CASE WHEN t.track='audio' THEN t.end_us END)
                 FROM sessions s JOIN segments t USING (device_id, session_id)
                WHERE s.device_id=? AND s.state='complete' AND s.version=1
                  AND (? IS NULL OR s.session_id=?)
                GROUP BY s.rowid ORDER BY s.rowid DESC""", (DEVICE, session_id, session_id)
        ).fetchall()
    sessions = []
    for sid, origin, end, video_begin, audio_begin, video_end, audio_end in rows:
        if None in (video_begin, audio_begin, video_end, audio_end):
            continue
        first_us = max(video_begin, audio_begin, origin) - origin
        last_us = min(video_end, audio_end, end) - origin
        begin_ms = ((first_us + STEP - 1) // STEP) * STEP_MS
        end_ms = (last_us // STEP) * STEP_MS
        if end_ms - begin_ms >= 1000:
            sessions.append(dict(session_id=sid, duration_ms=(end-origin)//1000,
                                 start_ms=begin_ms, end_ms=end_ms))
    return sessions


def original(cfg, sid, row, track):
    from gsytrace.sync.original_receiver import cache_paths, matches_manifest
    key = (DEVICE, sid, track, row["seq"])
    path, _ = cache_paths(cfg.cache, key)
    if matches_manifest(path, row["bytes"], row["sha256"]):
        print("HIT", row["file"], flush=True)
        return path
    command = [sys.executable, "-B", "-m", "gsytrace.sync.original_receiver", "--db", cfg.db,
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
    raise TimeoutError(f"{path.name}: capture board did not deliver the original within 65 s")


def matching_segments(rows, track, begin, end):
    selected = [r for r in rows if r["start_us"] < end and r["end_us"] > begin]
    cursor = begin
    for r in selected:
        if max(begin, r["start_us"]) != cursor:
            raise ValueError(f"{track} gap or overlap near {cursor}")
        cursor = min(end, r["end_us"])
    if cursor != end:
        raise ValueError(f"{track} does not cover requested interval")
    return selected


def segments(cfg, sid, track, begin, end):
    from gsytrace.sync.sources import manifest
    _, rows = manifest(cfg.db, DEVICE, sid, track)
    return [(r, original(cfg, sid, r, track)) for r in matching_segments(rows, track, begin, end)]


def video_slots(cfg, sid, begin, end):
    slots = {}
    for r, path in segments(cfg, sid, "video", begin, end):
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


def audio_bytes(cfg, sid, begin, end):
    from gsytrace.sync.sources import check_wav
    result = bytearray()
    for r, path in segments(cfg, sid, "audio", begin, end):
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


def build(cfg, choice):
    from gsytrace.sync.sources import manifest
    sid = choice.session_id
    session, _ = manifest(cfg.db, DEVICE, sid, "video")
    origin = session["started_us"]
    offset = choice.start_ms * 1000
    begin, end = origin + offset, origin + choice.end_ms * 1000
    pictures = video_slots(cfg, sid, begin, end)
    pcm = audio_bytes(cfg, sid, begin, end)
    count = (end - begin) // STEP
    if len(pictures) != count:
        raise ValueError("video frames do not cover the selected interval")
    result = bytearray(struct.pack("<4sIIIIIQ", b"GSY6", WIDTH, HEIGHT, RATE, count, FPS, offset))
    labels = []
    for i in range(count):
        source, rgb = pictures[i]
        result.extend(struct.pack("<Q", source-origin))
        result.extend(rgb)
        result.extend(pcm[2*SAMPLES*i:2*SAMPLES*(i+1)])
        labels.append({"slot": i, "source_us": source-origin, "rgb_sha256": hashlib.sha256(rgb).hexdigest()})
    trace = {"sid": sid, "boot_id": session["boot_id"], "start_us": offset, "frames": labels,
             "pcm_sha256": hashlib.sha256(pcm).hexdigest(), "bytes": len(result)}
    return bytes(result), trace


class Playback:
    def __init__(self, cfg):
        self.cfg = cfg
        self.state = cfg.audit.with_name("playback-selection.json")
        self.choice_lock = threading.Lock()
        self.clip_lock = threading.Lock()
        self.frames = FramePreview(cfg, DEVICE, original, parse_session_id)
        self.cached = None
        self.choice = Selection(cfg.sid, cfg.start_ms, cfg.start_ms + cfg.seconds * 1000)
        try:
            self.choice = Selection.parse(json.loads(self.state.read_text(encoding="utf-8")))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            print("SELECTION_LOAD_ERROR", error, flush=True)

    def selected(self):
        with self.choice_lock:
            return self.choice

    def select(self, choice):
        from gsytrace.sync.sources import manifest
        if choice.start_ms % STEP_MS:
            raise ValueError("Set the start and end in 0.1-second increments.")
        try:
            matches = available_sessions(self.cfg.db, choice.session_id)
            if not matches or not matches[0]["start_ms"] <= choice.start_ms < choice.end_ms <= matches[0]["end_ms"]:
                raise ValueError("selection outside the common media coverage")
            session, video = manifest(self.cfg.db, DEVICE, choice.session_id, "video")
            _, audio = manifest(self.cfg.db, DEVICE, choice.session_id, "audio")
            origin = session["started_us"]
            begin, end = origin + choice.start_ms * 1000, origin + choice.end_ms * 1000
            matching_segments(video, "video", begin, end)
            matching_segments(audio, "audio", begin, end)
        except ValueError as error:
            raise ValueError("There is a gap in the video or audio. Adjust the start and end times.") from error
        with self.choice_lock:
            write_json(self.state, asdict(choice))
            self.choice = choice
        print("SELECTED", choice.session_id, choice.start_ms, choice.end_ms, flush=True)

    def clip(self, choice):
        with self.clip_lock:
            if self.cached is None or self.cached[0] != choice:
                payload, trace = build(self.cfg, choice)
                self.cached = (choice, payload, trace)
            _, payload, trace = self.cached
            write_json(self.cfg.audit, trace)
            return payload


class HubServer(ThreadingHTTPServer):
    care = None
    next_care_tick = 0

    def service_actions(self):
        super().service_actions()
        now = time.monotonic()
        if self.care is not None and now >= self.next_care_tick:
            self.next_care_tick = now + 1
            try:
                self.care.store.expire()
            except sqlite3.Error as error:
                print("CARE_TIMER_ERROR", str(error), flush=True)


def single_byte_range(header, size):
    """Return [start, stop), or None to serve the full file for unsupported ranges."""
    match = re.fullmatch(r'bytes=([0-9]*)-([0-9]*)', header.strip(), re.IGNORECASE)
    if not match or not any(match.groups()):
        return None
    first, last = match.groups()
    if first:
        start = int(first)
        stop = min(int(last) + 1, size) if last else size
    else:
        start = max(0, size - int(last))
        stop = size
    if start >= stop:
        raise ValueError("Unsatisfiable byte range")
    return start, stop


class ClipHandler(BaseHTTPRequestHandler):
    disable_nagle_algorithm = True

    def log_request(self, code='-', size='-'):
        # Continuous frames and telemetry are counted, without high-rate journal writes.
        if self.path in ('/api/care/frame', '/api/care/stream', '/api/care/clips') and code in (200, 202):
            return
        super().log_request(code, size)

    def response_headers(self, status, content_type, length, extra_headers=()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                         "connect-src 'self'; img-src data:; media-src 'self' blob:; frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'none'")
        for key, value in extra_headers:
            self.send_header(key, value)
        self.end_headers()

    def respond(self, status, payload, content_type):
        self.response_headers(status, content_type, len(payload))
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def respond_file(self, stream, content_type):
        size = os.fstat(stream.fileno()).st_size
        headers = [('Accept-Ranges', 'bytes')]
        requested = self.headers.get_all('Range', [])
        selected = None
        # With no ETag or Last-Modified validator, If-Range requires a full response.
        if len(requested) == 1 and 'If-Range' not in self.headers:
            try:
                selected = single_byte_range(requested[0], size)
            except ValueError:
                headers.append(('Content-Range', f'bytes */{size}'))
                self.response_headers(416, content_type, 0, headers)
                return
        start, stop = selected if selected is not None else (0, size)
        if selected is not None:
            headers.append(('Content-Range', f'bytes {start}-{stop - 1}/{size}'))
        stream.seek(start)
        remaining = stop - start
        # Bound each write; a slow reader can keep making progress beyond 20 seconds.
        self.connection.settimeout(20)
        try:
            self.response_headers(206 if selected is not None else 200, content_type, remaining, headers)
            while remaining:
                block = stream.read(min(remaining, 64 * 1024))
                if not block:
                    return
                self.wfile.write(block)
                remaining -= len(block)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

    def respond_json(self, status, value):
        self.respond(status, json.dumps(value, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def web_host(self):
        host = self.headers.get_all("Host", [])
        address, port = self.connection.getsockname()[:2]
        allowed = {f"{address}:{port}"}
        if address == "127.0.0.1":
            allowed.add(f"localhost:{port}")
        if port == 80:
            allowed.update(name.removesuffix(":80") for name in tuple(allowed))
        return host[0] if len(host) == 1 and host[0] in allowed else None

    def do_GET(self):
        if self.server.care is not None and self.server.care.serve(self):
            return
        playback = self.server.playback
        if self.path == "/clip":
            choice = playback.selected()
            try:
                payload = playback.clip(choice)
            except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
                print("CLIP_ERROR", str(error), flush=True)
                self.respond_json(503, {"error": "The clip is temporarily unavailable."})
                return
            self.respond(200, payload, "application/octet-stream")
            print("SENT", len(payload), choice.session_id, choice.start_ms, choice.end_ms, flush=True)
        elif self.path in ("/", "/api/sessions"):
            if not self.web_host():
                self.respond_json(403, {"error": "Open the page using the Hub address."})
                return
            if self.path == "/":
                self.respond(200, PLAYBACK_PAGE.encode(), "text/html; charset=utf-8")
                return
            try:
                sessions = available_sessions(playback.cfg.db)
                self.respond_json(200, {"sessions": sessions, "selected": asdict(playback.selected())})
            except (OSError, sqlite3.Error) as error:
                print("SESSIONS_ERROR", error, flush=True)
                self.respond_json(503, {"error": "Could not load recordings. Try again later."})
        else:
            self.send_error(404)

    def do_POST(self):
        if self.server.care is not None and self.server.care.serve(self):
            return
        if self.path not in ("/api/selection", "/api/frame/preview", "/api/frame/infer"):
            self.send_error(404)
            return
        host = self.web_host()
        if not host or self.headers.get_all("Origin", []) != [f"http://{host}"]:
            self.respond_json(403, {"error": "Make the request from the Hub page."})
            return
        if self.headers.get_content_type() != "application/json":
            self.respond_json(415, {"error": "Use JSON for this request."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 2048:
                raise ValueError
            request = json.loads(self.rfile.read(length))
            if not isinstance(request, dict):
                raise ValueError
        except ValueError:
            self.respond_json(400, {"error": "Invalid request."})
            return
        playback = self.server.playback
        if self.path == "/api/selection":
            try:
                choice = Selection.parse(request)
                playback.select(choice)
            except ValueError as error:
                self.respond_json(400, {"error": str(error)})
                return
            except (OSError, sqlite3.Error) as error:
                print("SELECTION_ERROR", error, flush=True)
                self.respond_json(503, {"error": "Could not save the clip. Try again later."})
                return
            self.respond_json(200, {"selected": asdict(choice)})
            return
        preview = self.path == "/api/frame/preview"
        try:
            result = playback.frames.preview(request) if preview else playback.frames.infer(request)
        except FrameRequestError as error:
            self.respond_json(error.status, {"error": str(error)})
            return
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
            print("FRAME_ERROR", self.path, str(error), flush=True)
            message = "Could not load a frame from the recording. Try again later." if preview else "RK3576 inference failed. Try again later."
            self.respond_json(503, {"error": message})
            return
        self.respond_json(200, result)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for name in ("db", "cache", "audit"):
        p.add_argument("--"+name, type=Path, required=True)
    p.add_argument("--sid", required=True)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=18778)
    p.add_argument("--start-ms", type=int, default=22000)
    p.add_argument("--seconds", type=int, default=8)
    cfg = p.parse_args()
    if not 1 <= cfg.seconds <= 30 or cfg.start_ms < 0:
        p.error("expected 1..30 seconds and nonnegative start-ms")
    with HubServer((cfg.host, cfg.port), ClipHandler) as server:
        if os.environ.get("GSY_CARE_DB"):
            from gsytrace.care.http import CareAPI
            server.care = CareAPI.from_environment()
        server.playback = Playback(cfg)
        print("LISTEN", server.server_address, cfg.sid, flush=True)
        try:
            server.serve_forever()
        finally:
            if server.care is not None and server.care.live is not None:
                server.care.live.close()
