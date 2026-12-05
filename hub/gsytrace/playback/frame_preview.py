"""Preview one original video frame and caption those same PNG bytes."""
import base64
import hashlib
import os
import re
import subprocess
import tempfile
import threading
from collections import OrderedDict
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4


class FrameRequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Preview:
    png: bytes
    frame: dict


class FramePreview:
    def __init__(self, cfg, device, original, parse_session_id):
        self.cfg = cfg
        self.device = device
        self.original = original
        self.parse_session_id = parse_session_id
        self.previews = OrderedDict()
        self.cache_lock = threading.Lock()
        self.decode_lock = threading.Lock()
        self.infer_lock = threading.Lock()
        self.runtime = None

    def preview(self, request):
        from gsytrace.playback.frames import decode_png, select_frame
        from gsytrace.sync.sources import manifest

        try:
            sid = self.parse_session_id(request["session_id"])
            time_ms = request["time_ms"]
        except (KeyError, TypeError, ValueError) as error:
            raise FrameRequestError(400, "Choose a recording and a valid preview time.") from error
        if type(time_ms) is not int or time_ms < 0:
            raise FrameRequestError(400, "Choose a valid preview time.")
        try:
            session, rows = manifest(self.cfg.db, self.device, sid, "video")
        except ValueError as error:
            raise FrameRequestError(400, "The manifest for this recording is unavailable.") from error
        target_us = session["started_us"] + time_ms * 1000
        matches = [row for row in rows if row["start_us"] <= target_us < row["end_us"]]
        if len(matches) != 1:
            raise FrameRequestError(400, "No frame is available at this time. Select a different time.")
        row = matches[0]
        if not self.decode_lock.acquire(blocking=False):
            raise FrameRequestError(409, "The Hub is loading another frame. Try again shortly.")
        try:
            path = self.original(self.cfg, sid, row, "video")
            video = SimpleNamespace(path=path, file=row["file"], start_us=row["start_us"],
                                    end_us=row["end_us"])
            index, pts, _, time_base = select_frame(video, target_us)
            png = decode_png(path, "n", index)
        finally:
            self.decode_lock.release()
        segment_us = round(pts * Fraction(time_base) * 1_000_000)
        frame = {"session_id": sid, "requested_ms": time_ms,
                 "source_us": row["start_us"] - session["started_us"] + segment_us,
                 "segment_file": row["file"], "segment_us": segment_us,
                 "frame_index": index, "pts": pts, "time_base": time_base,
                 "frame_sha256": hashlib.sha256(png).hexdigest()}
        frame_id = uuid4().hex
        with self.cache_lock:
            self.previews[frame_id] = Preview(png, frame)
            if len(self.previews) > 8:
                self.previews.popitem(last=False)
        print("FRAME_PREVIEW", sid, time_ms, frame["source_us"], frame["frame_sha256"], flush=True)
        return {"frame_id": frame_id, "frame": frame,
                "image_base64": base64.b64encode(png).decode("ascii")}

    def infer(self, request):
        from gsytrace.models.caption import FRAME_PROMPT, checked_runtime, infer

        frame_id = request.get("frame_id")
        if not isinstance(frame_id, str) or re.fullmatch(r"[0-9a-f]{32}", frame_id) is None:
            raise FrameRequestError(400, "Preview a frame before generating its caption.")
        with self.cache_lock:
            preview = self.previews.get(frame_id)
        if preview is None:
            raise FrameRequestError(410, "This preview expired. Preview the frame again.")
        assets = os.environ.get("GSYTRACE_CAPTION_ASSETS")
        if not assets:
            raise FrameRequestError(503, "The RK3576 model is not configured.")
        if not self.infer_lock.acquire(blocking=False):
            raise FrameRequestError(409, "The RK3576 is captioning another frame. Try again shortly.")
        try:
            if self.runtime is None:
                self.runtime = checked_runtime(asset_dir=Path(assets))
            with tempfile.TemporaryDirectory(prefix="gsytrace-frame-") as workdir:
                folder = Path(workdir)
                (folder / "frame.png").write_bytes(preview.png)
                try:
                    result = infer(*self.runtime, folder, FRAME_PROMPT, preview.frame)
                except (OSError, ValueError, subprocess.SubprocessError):
                    log = folder / "worker.log"
                    if log.is_file():
                        print("FRAME_WORKER_ERROR", log.read_text(errors="replace")[-3000:], flush=True)
                    raise
            if result["frame_sha256"] != preview.frame["frame_sha256"]:
                raise ValueError("preview and inference frame hashes disagree")
            print("FRAME_INFERRED", preview.frame["session_id"], preview.frame["source_us"],
                  result["frame_sha256"], result["elapsed_s"], flush=True)
            return {"frame": preview.frame, "caption": result["text"],
                    "elapsed_ms": round(result["elapsed_s"] * 1000)}
        finally:
            self.infer_lock.release()
