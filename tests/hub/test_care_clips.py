"""Real HTTP coverage for event-only video publication and playback."""
import http.client
import json
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from uuid import uuid4

from gsytrace.care.clips import CareClips, MAX_UPLOAD
from gsytrace.care.events import CareStore
from gsytrace.care.http import CareAPI
from gsytrace.playback.server import HubServer
from test_care_events import QuietHandler


class CareClipTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.now = 500.0
        self.boot, self.stream = str(uuid4()), str(uuid4())
        self.anchor = 25_000_000
        self.store = CareStore(self.root / 'care.db', lambda: self.now)
        self.board = 'board_test_token_0001'
        self.family = 'family_test_token_001'
        self.scope = {'X-Gsy-Boot-Id': self.boot, 'X-Gsy-Stream-Id': self.stream}
        self.server = HubServer(('127.0.0.1', 0), QuietHandler)
        self.server.care = CareAPI(self.store, self.board, self.family)
        self.server.care.clips = CareClips(self.store, self.root / 'clips')
        self.server.playback = None
        thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .02})
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def exchange(self, path, token=None, *, body=None, headers=None):
        headers = dict(headers or {})
        if token is not None:
            headers['Authorization'] = 'Bearer ' + token
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=6)
        try:
            connection.request('GET' if body is None else 'POST', path, body, headers)
            reply = connection.getresponse()
            data = reply.read()
            if reply.getheader('Content-Type', '').startswith('application/json'):
                data = json.loads(data)
            return reply.status, reply.headers, data
        finally:
            connection.close()

    def request(self, path, token=None, **kwargs):
        status, _, data = self.exchange(path, token, **kwargs)
        return status, data

    def fall(self):
        return self.store.create('fall', 20, capture=(self.boot, self.stream, self.anchor))

    def upload_headers(self, **changes):
        return dict(self.scope, **{
            'Content-Type': 'video/x-msvideo',
            'X-Gsy-Clip-Complete': '0',
            'X-Gsy-Clip-Start-Us': str(self.anchor - 125000),
            'X-Gsy-Clip-End-Us': str(self.anchor + 250000),
        }) | changes

    def jobs(self, token, headers=None):
        return self.request('/api/care/clips', token, headers=self.scope if headers is None else headers)

    def test_family_clip_can_stream_and_seek_with_authorized_byte_ranges(self):
        event_id = self.fall()['id']
        self.store.action(event_id, 'help')
        path = '/api/care/clip/' + event_id
        _, page_headers, _ = self.exchange('/care')
        self.assertIn("media-src 'self' blob:", page_headers['Content-Security-Policy'])
        media = bytes(range(256)) * 600
        self.server.care.clips.path(event_id).write_bytes(media)
        self.store.clip_ready(event_id, (self.boot, self.stream), complete=True,
                              start_us=self.anchor-10_000_000, end_us=self.anchor+10_000_000,
                              digest='a' * 64)
        for header, start, end in [
            ('bytes=0-1', 0, 2),
            ('bytes=1024-70000', 1024, 70001),
            ('bytes=130000-', 130000, len(media)),
            ('bytes=-128', len(media)-128, len(media)),
            ('bytes=-999999', 0, len(media)),
            ('bytes=153599-999999', len(media)-1, len(media)),
        ]:
            with self.subTest(header=header):
                status, h, data = self.exchange(path, self.family, headers={'Range': header})
                self.assertEqual((status, data), (206, media[start:end]))
                self.assertEqual(h['Content-Range'], f'bytes {start}-{end-1}/{len(media)}')
                self.assertEqual(int(h['Content-Length']), end-start)
                self.assertEqual(h['Content-Type'], 'video/mp4')
                self.assertEqual(h['Accept-Ranges'], 'bytes')
                self.assertEqual(h['Cache-Control'], 'no-store')
        for header in ('bytes=153600-', 'bytes=10-2', 'bytes=-0'):
            with self.subTest(header=header):
                status, h, data = self.exchange(path, self.family, headers={'Range': header})
                self.assertEqual((status, data), (416, b''))
                self.assertEqual(h['Content-Range'], f'bytes */{len(media)}')
        for headers in ({}, {'Range': 'bytes=0-1,3-4'}, {'Range': 'other=1-3'},
                        {'Range': 'bytes=0-1', 'If-Range': '"old"'}):
            with self.subTest(headers=headers):
                status, h, data = self.exchange(path, self.family, headers=headers)
                self.assertEqual((status, data), (200, media))
                self.assertIsNone(h['Content-Range'])
                self.assertEqual(h['Accept-Ranges'], 'bytes')
                self.assertEqual(h['Cache-Control'], 'no-store')
        for token in (None, self.board):
            status, h, _ = self.exchange(path, token, headers={'Range': 'bytes=999999-'})
            self.assertEqual(status, 401)
            self.assertIsNone(h['Content-Range'])

    def test_pending_and_cancelled_falls_never_dispatch_or_accept_upload(self):
        event = self.fall()
        path = '/api/care/clip/' + event['id']
        self.assertEqual(self.jobs(self.board), (200, {'jobs': []}))
        self.assertEqual(self.request(path, self.board, body=b'invalid',
                                      headers=self.upload_headers())[0], 404)
        self.store.action(event['id'], 'cancel')
        self.now += 21
        self.assertEqual(self.jobs(self.board), (200, {'jobs': []}))
        self.assertEqual(self.request(path, self.family)[0], 404)
        self.assertEqual(self.request(path, self.board, body=b'invalid',
                                      headers=self.upload_headers())[0], 404)
        self.assertEqual(list((self.root/'clips').iterdir()), [])

    def test_acknowledged_clip_still_queues_only_for_its_owner(self):
        event = self.fall()
        self.now += 20
        # Persisted by releases that requested a family receipt.
        with sqlite3.connect(self.store.db) as db:
            db.execute("UPDATE care_events SET state='acknowledged' WHERE id=?", (event['id'],))
        self.assertEqual(self.jobs(self.family)[0], 401)
        self.assertEqual(self.jobs(self.board, {})[0], 400)
        wrong_stream = dict(self.scope, **{'X-Gsy-Stream-Id': str(uuid4())})
        self.assertEqual(self.jobs(self.board, wrong_stream), (200, {'jobs': []}))
        self.assertEqual(self.jobs(self.board), (200, {'jobs': [dict(id=event['id'],
            boot_id=self.boot, stream_id=self.stream, frame_us=self.anchor)]}))
        path = '/api/care/clip/' + event['id']
        self.assertEqual(self.request(path, self.board, body=b'invalid',
                                      headers=self.upload_headers(**wrong_stream))[0], 404)
        self.assertEqual(self.request(path, self.board)[0], 401)
        self.assertEqual(self.request(path, self.family, body=b'invalid',
                                      headers=self.upload_headers())[0], 401)

    def test_media_rejects_invalid_range_content_and_size(self):
        event = self.fall()
        self.now += 20
        path = '/api/care/clip/' + event['id']
        for headers, status in (
            (self.upload_headers(**{'Content-Type': 'text/plain'}), 415),
            (self.upload_headers(**{'X-Gsy-Clip-Complete': '1'}), 422),
            (self.upload_headers(**{'X-Gsy-Clip-Start-Us': '12'}), 422),
            (self.upload_headers(**{'Content-Length': str(MAX_UPLOAD + 1)}), 413),
            (self.upload_headers(), 422),
        ):
            with self.subTest(headers=headers):
                self.assertEqual(self.request(path, self.board, body=b'invalid format', headers=headers)[0], status)
        self.assertEqual(list((self.root/'clips').iterdir()), [])

    def test_unavailable_status_does_not_create_a_file(self):
        event = self.fall()
        path = '/api/care/clip-status/' + event['id']
        headers = dict(self.scope, **{'Content-Type': 'application/json'})
        self.now += 20
        self.assertEqual(self.request(path, self.family, body=b'{"status":"unavailable"}', headers=headers)[0], 401)
        self.assertEqual(self.request(path, self.board, body=b'{"status":"ready"}', headers=headers)[0], 400)
        for _ in range(2):
            self.assertEqual(self.request(path, self.board, body=b'{"status":"unavailable"}',
                                          headers=headers), (200, {'ok': True}))
        self.assertEqual(self.jobs(self.board), (200, {'jobs': []}))
        self.assertEqual(self.store.family()[0]['clip'], {'status': 'unavailable'})
        self.assertEqual(list((self.root/'clips').iterdir()), [])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg is required')
    def test_fall_audio_survives_authorized_playback(self):
        fixture = self.root / 'with-microphone.avi'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=640x360:r=8',
                        '-f', 'lavfi', '-i', 'sine=frequency=700:sample_rate=16000',
                        '-t', '0.5', '-c:v', 'mjpeg', '-threads', '1', '-c:a', 'pcm_s16le',
                        str(fixture)], check=True, timeout=10)
        event = self.fall()
        self.now += 20
        path = '/api/care/clip/' + event['id']
        self.assertEqual(self.request(path, self.board, body=fixture.read_bytes(),
                                      headers=self.upload_headers())[0], 201)
        status, media = self.request(path, self.family)
        self.assertEqual(status, 200)
        output = self.root / 'download.mp4'
        output.write_bytes(media)
        streams = json.loads(subprocess.check_output([
            'ffprobe', '-v', 'error', '-show_entries', 'stream=codec_name,sample_rate,channels',
            '-of', 'json', str(output)], timeout=5))['streams']
        self.assertEqual(streams, [dict(codec_name='h264'),
                                   dict(codec_name='aac', channels=1, sample_rate='16000')])
        pcm = subprocess.check_output(['ffmpeg', '-v', 'error', '-i', str(output),
                                       '-map', '0:a:0', '-f', 's16le', '-'], timeout=5)
        self.assertGreater(len(pcm), 0)
        self.assertTrue(any(pcm))

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg is required')
    def test_received_avi_has_authenticated_playback_and_idempotent_retries(self):
        fixture = self.root / 'input.avi'
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=640x360:r=8',
                        '-frames:v', '4', '-c:v', 'mjpeg', '-threads', '1', str(fixture)],
                       check=True, timeout=10)
        before = self.fall()
        self.now += 20
        path = '/api/care/clip/' + before['id']
        data = fixture.read_bytes()
        status_path = '/api/care/clip-status/' + before['id']
        headers = dict(self.scope, **{'Content-Type': 'application/json'})
        self.assertEqual(self.request(status_path, self.board, body=b'{"status":"unavailable"}', headers=headers)[0], 200)
        for status in (201, 200):
            self.assertEqual(self.request(path, self.board, body=data, headers=self.upload_headers())[0], status)
        self.assertEqual(self.request(path, self.board, body=data+b'changed', headers=self.upload_headers())[0], 409)
        # A stale retry reporting unavailability cannot downgrade a published clip.
        self.assertEqual(self.request(status_path, self.board, body=b'{"status":"unavailable"}', headers=headers)[0], 200)
        self.assertEqual(self.jobs(self.board), (200, {'jobs': []}))
        self.assertEqual(self.store.family()[0]['clip'], {'status': 'ready', 'complete': False})
        self.assertEqual(self.request(path)[0], 401)
        status, video = self.request(path, self.family)
        self.assertEqual(status, 200)
        self.assertEqual(video[4:8], b'ftyp')
        output = self.root / 'download.mp4'
        output.write_bytes(video)
        probe = subprocess.check_output(['ffprobe', '-v', 'error',
            '-show_entries', 'stream=codec_name', '-of', 'csv=p=0', str(output)], timeout=5)
        self.assertEqual(probe.strip(), b'h264')
        files = list((self.root/'clips').iterdir())
        self.assertEqual([file.name for file in files], [before['id'] + '.mp4'])
