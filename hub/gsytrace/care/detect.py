"""Run the care detector on a local sample video."""
import argparse
import hashlib
import json
import subprocess
from pathlib import Path

from gsytrace.care.events import CareStore
from gsytrace.care.stream import pose_paths


def poses(cfg, path):
    result = subprocess.run([cfg.pose.resolve(), '--model', cfg.model, '--video', path, '--fps', str(cfg.fps)],
                            check=True, stdout=subprocess.PIPE, timeout=180, encoding='utf-8')
    frames = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    if not frames:
        raise ValueError('pose runner returned no sampled frames')
    return frames


def analyse_frames(frames, detector_factory=None):
    if detector_factory is None:
        from gsytrace.care.edgefall_detector import EdgeFallDetector
        detector_factory = EdgeFallDetector
    detector = detector_factory()
    count = usable = 0
    first = None
    for frame in frames:
        observation = detector.observe(frame)
        count += 1
        usable += observation.has_person
        if first is None and observation.falls:
            first = observation.falls[0]
    if first is not None:
        return dict(decision='fall', reason='edgefallkit', at_ms=first.observed_at_ms,
                    frames=count, usable=usable, track_id=first.track_id)
    return dict(decision='clear' if usable else 'unknown',
                reason='no_confirmed_fall' if usable else 'no_reliable_person',
                at_ms=None, frames=count, usable=usable)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--video', type=Path, required=True, help='local video to analyse')
    pose, model = pose_paths()
    parser.add_argument('--pose', default=pose, type=Path)
    parser.add_argument('--model', default=model, type=Path)
    parser.add_argument('--fps', type=int, default=8, choices=range(4, 16), metavar='4..15')
    parser.add_argument('--care-db', type=Path, help='care SQLite database for an explicit test alert')
    parser.add_argument('--emit', action='store_true', help='publish a fall found in the sample')
    parser.add_argument('--timeout', type=int, default=20, help='resident confirmation window in seconds')
    cfg = parser.parse_args()
    if not 1 <= cfg.timeout <= 3600:
        parser.error('timeout must be 1..3600 seconds')
    if cfg.emit and not cfg.care_db:
        parser.error('--emit requires --care-db')

    result = analyse_frames(poses(cfg, cfg.video))
    if cfg.emit and result['decision'] == 'fall':
        digest = hashlib.sha256()
        with cfg.video.open('rb') as video:
            for chunk in iter(lambda: video.read(1024 * 1024), b''):
                digest.update(chunk)
        result['event_id'] = CareStore(cfg.care_db).create(
            'fall', cfg.timeout, event_key='manual:' + digest.hexdigest())['id']
    print(json.dumps(result), flush=True)


if __name__ == '__main__':
    main()
