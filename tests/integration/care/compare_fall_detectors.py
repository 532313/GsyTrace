"""Compare the legacy and EdgeFallKit decisions using labeled pose traces.

Pass a JSON manifest with a `cases` array. Each case needs a unique
`name`, a `label` of "fall" or "activity", and `pose_trace` (worker JSONL),
`video`, or `jpeg_index` (path to the timestamped frames.tsv from replay).
The last two formats require --pose and --model. An optional
`baseline_pose_trace` supplies a separately recorded frontend result.
`onset_ms` comes from an independent annotation when available.
Relative paths are interpreted from the manifest directory.
"""
import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stdout
from pathlib import Path
from statistics import median
from uuid import uuid4

from gsytrace.care.edgefall_detector import EdgeFallDetector
from gsytrace.care.events import CareStore
from gsytrace.care.sequence import FallSequence
from gsytrace.care.stream import ContinuousCare, PosePipe


ORIGIN_US = 60_000_000
WALL_ORIGIN = 1_700_000_000


def parse_frames(content, *, boxes_required):
    frames = [json.loads(line) for line in content.splitlines() if line.strip()]
    if not frames:
        raise ValueError('empty pose trace')
    stamps = [round(frame['t_ms'] * 1000) for frame in frames]
    if stamps[0] < 0 or any(b // 1000 <= a // 1000 for a, b in zip(stamps, stamps[1:])):
        raise ValueError('expected nonnegative, strictly increasing millisecond frame times')
    if boxes_required and any('bbox' not in person for frame in frames for person in frame['people']):
        raise ValueError('EdgeFallKit replay requires the native detector bounding boxes')
    return [dict(frame, t_ms=stamp // 1000) for frame, stamp in zip(frames, stamps)], stamps


def read_case(directory, case, args, *, allow_old=False):
    if 'pose_trace' in case:
        content = (directory / case['pose_trace']).read_bytes()
    elif 'video' in case and args.pose and args.model:
        content = subprocess.check_output([
            args.pose, '--model', args.model, '--video', directory / case['video'],
            '--fps', str(args.fps),
        ])
    elif 'jpeg_index' in case and args.pose and args.model:
        index = directory / case['jpeg_index']
        pose = PosePipe(str(args.pose), str(args.model))
        results = []
        try:
            for line in index.read_text().splitlines():
                stamp, name = line.split('\t')
                result = pose((index.parent / name).read_bytes())
                results.append(json.dumps(dict(result, t_ms=int(stamp) / 1000)))
        finally:
            pose.close()
        content = '\n'.join(results).encode()
    else:
        raise ValueError('provide pose_trace or input media with --pose and --model')
    frames, stamps = parse_frames(content, boxes_required=not allow_old)
    return frames, stamps, hashlib.sha256(content).hexdigest()


def compare(frames, baseline_frames, onset_ms):
    sequence = FallSequence()
    old_times = []
    for frame in baseline_frames:
        sequence.observe(frame)
        if sequence.confirmed is not None:
            old_times.append(sequence.confirmed)
            sequence = FallSequence()
    old = {'event_times_ms': old_times, 'submitted_frames': len(baseline_frames)}

    detector = EdgeFallDetector()
    new_times = []
    processing_ms = []
    for frame in frames:
        started = time.perf_counter_ns()
        observed = detector.observe(frame)
        processing_ms.append((time.perf_counter_ns() - started) / 1_000_000)
        new_times.extend(candidate.observed_at_ms for candidate in observed.falls)
    new = {'event_times_ms': new_times, 'submitted_frames': len(frames),
           'detector_cpu_ms_p50': round(median(processing_ms), 3)}
    if onset_ms is not None:
        for result in (old, new):
            first_valid = next((t for t in result['event_times_ms'] if t >= onset_ms - 500), None)
            result['from_onset_ms'] = first_valid - onset_ms if first_valid is not None else None
            result['early_events'] = sum(t < onset_ms - 500 for t in result['event_times_ms'])
    return old, new


class ReplayPose:
    """Feed precomputed pose observations through the real live service."""
    def __init__(self, frames):
        self.frames = frames

    def __call__(self, payload):
        return self.frames[int.from_bytes(payload, 'big')].copy()

    def close(self):
        pass


class ReplayClock:
    us = ORIGIN_US

    def monotonic(self):
        return self.us / 1_000_000

    def wall(self):
        return WALL_ORIGIN + self.monotonic()


def require_processed(live, expected, capture_us):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        status = live.status()
        if status['failures'] or status['dropped']:
            raise RuntimeError('Hub lost a frame during isolated pose replay')
        if status['processed'] == expected and status['last_frame_us'] == capture_us:
            return status
        time.sleep(.001)
    raise TimeoutError(f'Hub did not process capture at {capture_us} us')


def verify_care(frames, stamps, new_times, *, cancel):
    clock = ReplayClock()
    boot, stream = str(uuid4()), str(uuid4())
    with tempfile.TemporaryDirectory(prefix='gsytrace-edgefall-replay-') as tmp:
        store = CareStore(Path(tmp) / 'care.db', clock=clock.wall)
        live = ContinuousCare(store, ReplayPose(frames), monotonic=clock.monotonic)
        try:
            heartbeat = clock.us
            live.note_clock(boot, heartbeat)
            for index, stamp in enumerate(stamps):
                clock.us = ORIGIN_US + stamp
                if clock.us - heartbeat >= 5_000_000:
                    heartbeat = clock.us
                    live.note_clock(boot, heartbeat)
                live.offer(boot, stream, clock.us, index.to_bytes(4, 'big'), source='camera')
                status = require_processed(live, index + 1, clock.us)
                if status['last_event'] is not None:
                    break
        finally:
            live.close()

        event = store.board()
        if not new_times:
            if event is not None or store.family():
                raise RuntimeError('a noncandidate produced a Hub event')
            return {'event': False, 'processed': status['processed']}

        capture_us = ORIGIN_US + next(stamp for stamp in stamps if stamp // 1000 == new_times[0])
        if (event is None or event['source'] != 'fall' or status['last_event'] is None or
                status['last_event']['frame_us'] != capture_us):
            raise RuntimeError('the Hub did not preserve the fall event and source timestamp')
        window_ms = event['deadline_ms'] - event['created_ms']
        if window_ms != 20_000 or event['state'] != 'pending' or store.clip_jobs(boot, stream):
            raise RuntimeError('the confirmed fall did not preserve the resident confirmation window')
        if cancel:
            event = store.action(event['id'], 'cancel')
            if event['state'] != 'cancelled' or store.clip_jobs(boot, stream) or store.family():
                raise RuntimeError('cancellation exposed an alert or clip request')
        else:
            clock.us += 20_000_000
            family = store.family()
            jobs = store.clip_jobs(boot, stream)
            if (len(family) != 1 or family[0]['id'] != event['id'] or family[0]['state'] != 'notified'
                    or len(jobs) != 1 or jobs[0]['frame_us'] != capture_us):
                raise RuntimeError('the missed response did not expose the matching clip request and alert')
            event = store.action(event['id'], 'ack')
            if store.board()['state'] != 'acknowledged':
                raise RuntimeError('care acknowledgement did not reach the resident')
        return {'event': True, 'processed': status['processed'], 'capture_us': capture_us,
                'confirmation_window_ms': window_ms, 'verified_final_state': event['state']}


def load_manifest(path):
    manifest = json.loads(path.read_text())
    cases = manifest['cases']
    if not cases:
        raise ValueError('manifest contains no cases')
    names = set()
    for case in cases:
        name, label, onset = case['name'], case['label'], case.get('onset_ms')
        if not isinstance(name, str) or not name or name in names:
            raise ValueError('case names must be nonempty and unique')
        if label not in ('fall', 'activity'):
            raise ValueError('expected case label "fall" or "activity"')
        if onset is not None and (label != 'fall' or type(onset) not in (int, float) or not onset >= 0):
            raise ValueError('onset_ms must be a nonnegative fall onset')
        names.add(name)
    return cases


def score(totals, result, expected_fall, onset_ms):
    times = result['event_times_ms']
    if not expected_fall:
        totals['fp' if times else 'tn'] += 1
        return
    detected = any(time_ms >= onset_ms - 500 for time_ms in times) if onset_ms is not None else bool(times)
    totals['tp' if detected else 'fn'] += 1
    totals['early_alert_clips'] += int(bool(result.get('early_events')))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--pose', type=Path)
    parser.add_argument('--model', type=Path)
    parser.add_argument('--fps', type=int, default=15)
    parser.add_argument('--verify-care', action='store_true', help='also replay into an isolated Hub database')
    parser.add_argument('--require-match', action='store_true', help='fail if a case violates its label')
    args = parser.parse_args()
    if args.pose is not None:
        args.pose = args.pose.resolve()
    if args.model is not None:
        args.model = args.model.resolve()
    directory = args.manifest.resolve().parent
    cases = []
    totals = {name: dict.fromkeys(('tp', 'fn', 'tn', 'fp', 'early_alert_clips'), 0)
              for name in ('legacy', 'edgefall')}
    try:
        manifest = load_manifest(args.manifest)
        for case in manifest:
            frames, stamps, candidate_sha = read_case(directory, case, args)
            baseline_frames, baseline_sha = frames, candidate_sha
            if 'baseline_pose_trace' in case:
                baseline_frames, _, baseline_sha = read_case(directory, {
                    'pose_trace': case['baseline_pose_trace'],
                }, args, allow_old=True)
            onset_ms = case.get('onset_ms')
            old, new = compare(frames, baseline_frames, onset_ms)
            for label, result in (('legacy', old), ('edgefall', new)):
                score(totals[label], result, case['label'] == 'fall', onset_ms)
            item = {'name': case['name'], 'label': case['label'], 'onset_ms': onset_ms,
                    'same_pose_input': baseline_sha == candidate_sha, 'legacy_pose_sha256': baseline_sha,
                    'edgefall_pose_sha256': candidate_sha, 'legacy': old, 'edgefall': new}
            if args.verify_care:
                with redirect_stdout(sys.stderr):
                    item['care_ack'] = verify_care(frames, stamps, new['event_times_ms'], cancel=False)
                    if item['care_ack']['event']:
                        item['care_cancel'] = verify_care(frames, stamps, new['event_times_ms'], cancel=True)
            cases.append(item)
    except (KeyError, OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        parser.exit(2, f'replay failed: {error}\n')
    print(json.dumps({'cases': cases, 'summary': totals}, indent=2))
    summary = totals['edgefall']
    return int(args.require_match and bool(summary['fn'] or summary['fp'] or summary['early_alert_clips']))


if __name__ == '__main__':
    raise SystemExit(main())
