"""Exercise the real model on black frames and the public Ultralytics bus test image."""
import argparse
import json
import math
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory


def test_clip(executable, model, directory, name, inputs, video_filter, size):
    clip = directory / (name + '.mp4')
    subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', *inputs,
                    '-vf', video_filter, '-t', '1', '-r', '25', '-pix_fmt', 'yuv420p',
                    '-threads', '2', '-c:v', 'libx264', str(clip)], check=True)
    result = subprocess.run([executable, '--model', model, '--video', clip, '--fps', '8'],
                            check=True, stdout=subprocess.PIPE, text=True)
    frames = list(map(json.loads, result.stdout.splitlines()))
    assert [f['t_ms'] for f in frames] == [0, 160, 280, 400, 520, 640, 760, 880]
    for frame in frames:
        assert (frame['width'], frame['height']) == size
        for person in frame['people']:
            assert 0.25 <= person['score'] <= 1
            assert len(person['keypoints']) == 17
            for point in person['keypoints']:
                assert len(point) == 3
                assert all(math.isfinite(v) and 0 <= v <= 1 for v in point)
    return frames


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pose', type=Path, required=True)
    parser.add_argument('--model', type=Path, required=True)
    parser.add_argument('--bus', type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        directory = Path(tmp)
        def run(name, inputs, video_filter, size):
            return test_clip(args.pose.resolve(), args.model, directory, name, inputs, video_filter, size)
        blank = run('empty', ['-f', 'lavfi', '-i', 'color=black:s=540x720:r=25'],
                    'null', (540, 720))
        assert all(not f['people'] for f in blank)
        people = run('bus', ['-loop', '1', '-i', str(args.bus)],
                     'scale=540:720', (540, 720))
        assert all(len(f['people']) >= 2 for f in people)
        # Left person's hips lie near the left fifth in the ORIGINAL portrait image.
        # This catches normalization in the square padded input instead.
        assert any(0.10 < p['keypoints'][11][0] < 0.23 and 0.50 < p['keypoints'][11][1] < 0.70
                   and p['keypoints'][11][2] > 0.7 for p in people[0]['people'])
        print('PASS original PTS, original aspect ratio, 17 bounded keypoints, multiple people, empty clip')


if __name__ == '__main__':
    main()
