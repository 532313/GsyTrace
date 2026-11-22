"""Recheck the M6 acceptance excerpt against its original MP4, WAV and framebuffer evidence."""
import argparse
import bisect
import hashlib
import json
import re
import struct
import subprocess
import wave
from fractions import Fraction
from pathlib import Path

import numpy as np
from scipy import signal


def check(condition, message):
    if not condition:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def media(*args):
    return subprocess.check_output(args)


def independent_frames(video, src, labels):
    probe = json.loads(media("ffprobe", "-v", "error", "-select_streams", "v:0",
                             "-show_frames", "-show_streams", "-show_entries",
                             "stream=time_base:frame=best_effort_timestamp", "-of", "json", str(video)))
    unit = Fraction(probe["streams"][0]["time_base"]) * 1_000_000
    origin = src["segment_start_us"] - src["session_start_us"]
    stamps = [origin + round(int(f["best_effort_timestamp"]) * unit) for f in probe["frames"]]
    # Decode all source frames; select by timeline only after the decoder finishes.
    help_text = media("ffmpeg", "-hide_banner", "-h", "full")
    timing = ("-fps_mode", "passthrough") if b"-fps_mode" in help_text else ("-vsync", "0")
    raw = media("ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(video),
                "-map", "0:v:0", "-vf", "scale=160:90:flags=bilinear+bitexact", *timing,
                "-threads", "1", "-pix_fmt", "rgb565le", "-f", "rawvideo", "-")
    rgb_size = 160 * 90 * 2
    check(len(raw) == rgb_size * len(stamps), "decoded frame count")
    for slot, frame in enumerate(labels["frames"]):
        target = labels["start_us"] + slot * 100000
        n = bisect.bisect_right(stamps, target) - 1
        check(n >= 0 and frame["slot"] == slot and stamps[n] == frame["source_us"], f"PTS slot {slot}")
        check(digest(raw[n*rgb_size:(n+1)*rgb_size]) == frame["rgb_sha256"], f"source RGB slot {slot}")
    print(f"MP4 independently decoded: {len(labels['frames'])} source times and RGB hashes matched")


def original_audio(path, src, labels):
    with wave.open(str(path), "rb") as w:
        rate = w.getframerate()
        check((rate, w.getnchannels(), w.getsampwidth()) == (16000, 1, 2), "original WAV format")
        delta = src["session_start_us"] + labels["start_us"] - src["audio_start_us"]
        w.setpos(round(Fraction(delta * rate, 1_000_000)))
        pcm = w.readframes(len(labels["frames"]) * 1600)
    check(len(pcm) == len(labels["frames"])*3200 and digest(pcm) == labels["pcm_sha256"], "WAV slice")
    print(f"WAV matched: {len(pcm)//2} samples, sha256={digest(pcm)}")
    return pcm


def check_packet(path, labels, pcm):
    data = path.read_bytes()
    header = struct.unpack_from("<4sIIIIIQ", data)
    count = len(labels["frames"])
    check(header == (b"GSY6", 160, 90, 16000, count, 10, labels["start_us"]), "packet header")
    check(len(data) == 32 + count * 32008 == labels["bytes"], "packet length")
    for i, frame in enumerate(labels["frames"]):
        pos = 32 + i*32008
        check(struct.unpack_from("<Q", data, pos)[0] == frame["source_us"], f"packet PTS {i}")
        check(digest(data[pos+8:pos+28808]) == frame["rgb_sha256"], f"packet RGB {i}")
        check(data[pos+28808:pos+32008] == pcm[3200*i:3200*(i+1)], f"packet PCM {i}")
    print("Hub packet: all timestamps, RGB frames and original PCM bytes matched")


def screen(folder, labels, mode):
    log = (folder/"play.log").read_text()
    frames = labels["frames"]
    check("ERROR" not in log, f"{mode} player error")
    for s, pts in re.findall(r"^FRAME (\d+) \d+ (\d+) ", log, re.M):
        check(frames[int(s)]["source_us"] == int(pts), "RV1106 source PTS")
    firsts = re.findall(r"^FIRST slot=(\d+) wait_ms=([\d.]+) source_us=(\d+)", log, re.M)
    check(firsts and int(firsts[0][0]) == 0, f"{mode} initial display")
    seeks = [x for x in firsts if int(x[0]) > 0]
    check(seeks, f"{mode} needs a nonzero seek")
    for name, row in [("first", firsts[0]), ("seek", seeks[-1])]:
        i, _, pts = row
        frame = frames[int(i)]
        check(int(pts) == frame["source_us"] and digest((folder/(name+".rgb")).read_bytes()) == frame["rgb_sha256"],
              f"{mode} {name} framebuffer mismatch")
    complete = re.search(r"^END base=0 shown=(\d+) expected=(\d+) fb_fps=([\d.]+) max_av_ms=([\d.]+) samples=(\d+)", log, re.M)
    check(complete and tuple(map(int, complete.group(1,2,5))) ==
          (len(frames), len(frames), len(frames)*1600), f"{mode} incomplete first play")
    print(f"{mode}: {len(frames)} frames, first={firsts[0][1]} ms, {complete[3]} fps, max_av={complete[4]} ms")
    for slot, ms, pts in seeks:
        print(f"  seek slot={slot}, source={int(pts)/1e6:.6f} s, first={ms} ms")


def acoustic(path, pcm):
    with wave.open(str(path), "rb") as w:
        check((w.getframerate(), w.getsampwidth()) == (16000, 2), "mic format")
        mic = np.frombuffer(w.readframes(w.getnframes()), "<i2").reshape(-1, w.getnchannels())
    sos = signal.butter(4, [300, 3500], btype="bandpass", fs=16000, output="sos")
    x = signal.sosfiltfilt(sos, np.frombuffer(pcm, "<i2"))
    y = signal.sosfiltfilt(sos, mic, axis=0)
    channel = int(np.argmax(np.sum(y*y, axis=0)))
    m = y[:, channel]
    energy = np.r_[0., np.cumsum(m*m)]
    print(f"Mic: 300-3500 Hz, channel {channel+1}, absolute normalized correlation")
    lags = []
    for a, b in [(0.7,7.7),(0.7,2.7),(2.7,4.7),(4.7,6.7)]:
        cut = x[round(a*16000):round(b*16000)]
        check(len(cut) == round((b-a)*16000) and len(m) >= len(cut), "acoustic window length")
        corr = signal.correlate(m, cut, mode="valid", method="fft")
        power = np.maximum(1e-12, (cut @ cut) * (energy[len(cut):] - energy[:-len(cut)]))
        score = np.abs(corr / np.sqrt(power))
        idx = int(np.argmax(score))
        lag = idx / 16.0 - a * 1000
        p99 = np.quantile(score, 0.99)
        print(f"  source {a:.1f}..{b:.1f}s: offset {lag:.3f} ms, peak {score[idx]:.4f}, p99 {p99:.4f}")
        check(score[idx] >= 0.10 and score[idx] >= 3 * max(1e-6, p99), "ambiguous acoustic match")
        lags.append(lag)
    check(max(lags)-min(lags) < 5, "inconsistent acoustic offsets")
    print("Acoustic windows agree; offset is relative to the recording file origins.")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("evidence", type=Path)
    p.add_argument("originals", type=Path, help="directory containing this session's original segments")
    args = p.parse_args()
    d = args.evidence
    src = json.loads((d/"source.json").read_text())
    labels = json.loads((d/"clip.json").read_text())
    check((src["sid"], src["boot_id"]) == (labels["sid"], labels["boot_id"]), "session identity")
    video = args.originals/src["video"]
    audio = args.originals/f"audio-{src['audio_seq']:06d}.wav"
    check(digest(video.read_bytes()) == src["video_sha256"], "original MP4 digest")
    cold = (d/"cold-originals.log").read_text()
    for track, seq, path in [("video", int(video.stem.split("-")[-1]), video), ("audio", src["audio_seq"], audio)]:
        key = f'{src["sid"]}:{track}:{seq}'
        for verb in ("ORIGINAL_REQUEST", "ORIGINAL_READY"):
            rows = [r for r in cold.splitlines() if r.startswith(verb+" ") and f"id={key} " in r]
            check(rows, f"missing {verb} {key}")
            if verb == "ORIGINAL_READY":
                check(any(f"sha256={digest(path.read_bytes())}" in r for r in rows), "M3 READY digest")
    independent_frames(video, src, labels)
    pcm = original_audio(audio, src, labels)
    if (d/"reference.bin").exists():
        check_packet(d/"reference.bin", labels, pcm)
    for mode in ("warm", "cold", "touch"):
        screen(d/mode, labels, mode)
    if (d/"warm/mic.wav").exists():
        acoustic(d/"warm/mic.wav", pcm)
    else:
        print("Mic comparison skipped: warm/mic.wav not supplied")


if __name__ == "__main__":
    main()
