"""Store a board's authorized fall clip and prepare browser-compatible playback."""
import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from uuid import UUID

from gsytrace.care.events import CareError


WINDOW_US = 10_000_000
FRAME_TOLERANCE_US = 250_000
MAX_UPLOAD = 16 * 1024 * 1024
MAX_PLAYBACK = 24 * 1024 * 1024


class CareClips:
    def __init__(self, store, root):
        self.store = store
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.upload_lock = threading.Lock()

    def path(self, event_id):
        if str(UUID(event_id)) != event_id:
            raise CareError(404, 'No recording is available for this event.')
        return self.root / f'{event_id}.mp4'

    @staticmethod
    def receive(handler, path, length):
        if not 12 <= length <= MAX_UPLOAD:
            raise CareError(413, 'The recording exceeds the size limit.')
        digest = hashlib.sha256()
        deadline = time.monotonic() + 50
        with path.open('wb') as output:
            remaining = length
            while remaining:
                duration = deadline - time.monotonic()
                if duration <= 0:
                    raise CareError(408, 'The recording transfer did not finish.')
                handler.connection.settimeout(min(5, duration))
                try:
                    block = handler.rfile.read1(min(remaining, 64 * 1024))
                except TimeoutError:
                    raise CareError(408, 'The recording transfer did not finish.')
                if not block:
                    raise CareError(400, 'The recording transfer did not finish.')
                output.write(block)
                digest.update(block)
                remaining -= len(block)
        return digest.hexdigest()

    @staticmethod
    def convert(source, destination, span_us):
        with source.open('rb') as incoming:
            magic = incoming.read(12)
        if magic[:4] != b'RIFF' or magic[8:] != b'AVI ':
            raise CareError(422, 'The recording is not a valid AVI file.')
        try:
            probe = subprocess.run([
                'ffprobe', '-v', 'error', '-f', 'avi', '-protocol_whitelist', 'file',
                '-show_entries', 'stream=codec_name,codec_type,width,height,r_frame_rate,sample_rate,channels:format=duration',
                '-of', 'json', str(source),
            ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=6)
            info = json.loads(probe.stdout)
            streams = info['streams']
            duration = float(info['format']['duration'])
            audio_ok = len(streams) == 2 and streams[1] == dict(
                codec_name='pcm_s16le', codec_type='audio', sample_rate='16000',
                channels=1, r_frame_rate='0/0')
            if ((len(streams) != 1 and not audio_ok) or not 0 < duration <= 20.5
                    or abs(duration - span_us / 1_000_000) > .375
                    or streams[0] != dict(codec_name='mjpeg', codec_type='video',
                                          width=640, height=360, r_frame_rate='8/1')):
                raise CareError(422, 'The recording format or duration does not match the camera board settings.')
            subprocess.run([
                'ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-f', 'avi',
                '-protocol_whitelist', 'file', '-threads', '1', '-i', str(source),
                '-map', '0:v:0', '-map', '0:a:0?', '-c:a', 'aac', '-b:a', '48k', '-c:v', 'libx264', '-threads', '2', '-preset', 'ultrafast',
                '-pix_fmt', 'yuv420p', '-fps_mode', 'passthrough', '-movflags', '+faststart',
                '-fs', str(MAX_PLAYBACK), '-f', 'mp4', str(destination),
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=15)
        except (subprocess.CalledProcessError, KeyError, ValueError, TypeError) as error:
            raise CareError(422, 'Could not decode the recording.') from error
        except (OSError, subprocess.TimeoutExpired) as error:
            raise CareError(503, 'Recording conversion is temporarily unavailable.') from error
        size = destination.stat().st_size
        if not 0 < size < MAX_PLAYBACK:
            raise CareError(422, 'The playback file exceeds the size limit.')
        with destination.open('rb') as video:
            os.fsync(video.fileno())

    def upload(self, handler, event_id, scope, *, complete, start_us, end_us, length):
        clip = self.store.clip(event_id, scope)
        anchor = clip['frame_us']
        first, last = max(1, anchor - WINDOW_US), anchor + WINDOW_US
        if (not first <= start_us <= end_us <= last
                or (complete and (anchor <= WINDOW_US or start_us - first > FRAME_TOLERANCE_US
                                 or last - end_us > FRAME_TOLERANCE_US))):
            raise CareError(422, 'The recording time range does not match the event.')
        if not self.upload_lock.acquire(blocking=False):
            raise CareError(503, 'Another recording is being processed. Try again shortly.')
        try:
            with tempfile.TemporaryDirectory(prefix='incoming-', dir=self.root) as directory:
                source = Path(directory) / 'source.avi'
                destination = Path(directory) / 'playback.mp4'
                digest = self.receive(handler, source, length)
                clip = self.store.clip(event_id, scope)
                target = self.path(event_id)
                if clip['status'] == 'ready':
                    supplied = (complete, start_us, end_us, digest)
                    saved = (clip['complete'], clip['start_us'], clip['end_us'], clip['digest'])
                    if supplied != saved:
                        raise CareError(409, 'This event already has a different recording.')
                    if target.is_file():
                        return 200
                self.convert(source, destination, end_us - start_us)
                os.replace(destination, target)
                fs = os.open(self.root, os.O_RDONLY)
                try:
                    os.fsync(fs)
                finally:
                    os.close(fs)
                self.store.clip_ready(event_id, scope, complete=complete, start_us=start_us,
                                      end_us=end_us, digest=digest)
                return 201
        finally:
            self.upload_lock.release()

    def playback(self, event_id):
        if self.store.clip(event_id)['status'] != 'ready':
            raise CareError(404, 'The recording is not ready to play.')
        try:
            return self.path(event_id).open('rb')
        except FileNotFoundError as error:
            raise CareError(404, 'The recording is temporarily unavailable.') from error
