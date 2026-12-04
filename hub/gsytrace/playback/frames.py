"""Select and decode a frame at an original recording timestamp."""
import json
import subprocess
from bisect import bisect_right
from fractions import Fraction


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
