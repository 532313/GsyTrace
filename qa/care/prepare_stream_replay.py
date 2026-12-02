"""Prepare 8 Hz timestamped JPEGs for care-stream --replay."""
import argparse
import json
import subprocess
from decimal import Decimal
from pathlib import Path


def prepare(video, dest, width=640, height=360):
    if width < 1 or height < 1:
        raise ValueError("expected positive frame dimensions")
    dest.mkdir(parents=True, exist_ok=True)
    if any(dest.iterdir()):
        raise ValueError(f"expected an empty directory: {dest}")
    output = subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_frames",
        "-show_entries", "frame=best_effort_timestamp_time", "-of", "json", str(video),
    ])
    frames = json.loads(output)["frames"]
    origin = Decimal(frames[0]["best_effort_timestamp_time"])
    selected = []
    next_us = 0
    for i, frame in enumerate(frames):
        pts = int((Decimal(frame["best_effort_timestamp_time"]) - origin) * 1_000_000)
        if pts < next_us:
            continue
        selected.append((i, pts))
        next_us = (pts // 125_000 + 1) * 125_000
    select = "+".join(f"eq(n\\,{i})" for i, _ in selected)
    vf = f"select={select},scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(video), "-vf", vf, "-fps_mode", "vfr",
                    "-q:v", "3", "-start_number", "0", str(dest / "%05d.jpg")], check=True)
    if len(list(dest.glob("*.jpg"))) != len(selected):
        raise ValueError("number of JPEGs does not match selected timestamps")
    (dest / "frames.tsv").write_text("".join(f"{pts}\t{k:05d}.jpg\n" for k, (_, pts) in enumerate(selected)))
    return len(selected)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path)
    parser.add_argument("dest", type=Path)
    parser.add_argument("--size", nargs=2, type=int, default=(640, 360), metavar=("W", "H"))
    args = parser.parse_args()
    print(f"Prepared {prepare(args.video, args.dest, *args.size)} frames")
