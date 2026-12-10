"""Optional care routes on the existing LAN playback service."""
import hmac
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from uuid import UUID

from gsytrace.care.events import CareError, CareStore
from gsytrace.care.page import CARE_PAGE

BOARD = '/api/care/board'
FAMILY = '/api/care/family'
FRAME = '/api/care/frame'
STREAM = '/api/care/stream'
CLIPS = '/api/care/clips'
CLIP = '/api/care/clip/'
CLIP_STATUS = '/api/care/clip-status/'


def one_header(handler, key, pattern):
    values = handler.headers.get_all(key, [])
    if len(values) != 1 or not re.fullmatch(pattern, values[0]):
        raise CareError(400, 'Invalid request header.')
    return values[0]


def uuid_header(handler, key):
    value = one_header(handler, key, r'[0-9a-f-]{36}')
    if str(UUID(value)) != value:
        raise CareError(400, 'Invalid camera board ID.')
    return value


def clip_length(handler):
    if handler.headers.get_all('Transfer-Encoding'):
        raise CareError(400, 'Invalid transfer encoding for the recording.')
    return int(one_header(handler, 'Content-Length', r'[0-9]{1,9}'))


class CareAPI:
    def __init__(self, store, board_token, family_token):
        if any(not re.fullmatch(r'[A-Za-z0-9_-]{16,128}', value) for value in (board_token, family_token)):
            raise ValueError("GSY_CARE_BOARD_TOKEN and GSY_CARE_FAMILY_TOKEN require 16..128 URL-safe characters")
        if hmac.compare_digest(board_token, family_token):
            raise ValueError("board and family must have different care tokens")
        self.store = store
        self.tokens = {BOARD: board_token, FAMILY: family_token, FRAME: board_token, STREAM: board_token}
        self.live = self.clips = None

    @classmethod
    def from_environment(cls):
        db = os.environ.get('GSY_CARE_DB')
        if not db:
            return None
        if not Path(db).is_absolute():
            raise ValueError("GSY_CARE_DB must be an absolute path")
        api = cls(CareStore(db), os.environ.get('GSY_CARE_BOARD_TOKEN', ''),
                  os.environ.get('GSY_CARE_FAMILY_TOKEN', ''))
        if os.environ.get('GSY_CARE_CONTINUOUS') == '1':
            from gsytrace.care.clips import CareClips
            from gsytrace.care.stream import ContinuousCare
            api.clips = CareClips(api.store, Path(db).parent / 'care-clips')
            api.live = ContinuousCare.from_environment(api.store)
        return api

    def receive_frame(self, handler):
        if handler.command != 'POST':
            raise CareError(405, 'Request method not allowed.')
        if handler.headers.get_content_type() != 'image/jpeg':
            raise CareError(415, 'A JPEG frame is required.')
        def header(key, pattern):
            values = handler.headers.get_all(key, [])
            if len(values) != 1 or not re.fullmatch(pattern, values[0]):
                raise CareError(400, 'Invalid frame header.')
            return values[0]
        boot = header('X-Gsy-Boot-Id', r'[0-9a-f-]{36}')
        stream = header('X-Gsy-Stream-Id', r'[0-9a-f-]{36}')
        stamp = int(header('X-Gsy-Frame-Us', r'[0-9]{1,18}'))
        source = header('X-Gsy-Source', r'camera|replay') if 'X-Gsy-Source' in handler.headers else None
        if stamp <= 0 or str(UUID(boot)) != boot or str(UUID(stream)) != stream:
            raise CareError(400, 'Invalid frame ID.')
        if handler.headers.get_all('Transfer-Encoding'):
            raise CareError(400, 'Invalid transfer encoding for the frame.')
        size = int(header('Content-Length', r'[0-9]{1,7}'))
        from gsytrace.care.stream import MAX_JPEG
        if not 4 <= size <= MAX_JPEG:
            raise CareError(413, 'Invalid frame size.')
        handler.connection.settimeout(2)
        try:
            jpeg = handler.rfile.read(size)
        except TimeoutError:
            raise CareError(408, 'Frame transfer did not finish.')
        if len(jpeg) != size or not jpeg.startswith(bytes.fromhex('ffd8')):
            raise CareError(400, 'Invalid frame.')
        self.live.offer(boot, stream, stamp, jpeg, source)
        # Only a fully consumed, authenticated frame can keep the socket alive.
        # Restore the default for the next parse, so early rejections close it.
        protocol = handler.protocol_version
        connection = handler.headers.get('Connection', '').lower().split(',')
        if handler.request_version == 'HTTP/1.1' and 'close' not in [v.strip() for v in connection]:
            handler.protocol_version = 'HTTP/1.1'
            handler.close_connection = False
        try:
            handler.respond_json(202, {'accepted': True})
        finally:
            handler.protocol_version = protocol

    def serve_clips(self, handler, path):
        if path.startswith(CLIP) and handler.command == 'GET':
            event_id = path.removeprefix(CLIP)
            if str(UUID(event_id)) != event_id:
                raise CareError(404, 'No recording is available for this event.')
            with self.clips.playback(event_id) as video:
                handler.respond_file(video, 'video/mp4')
            return

        scope = uuid_header(handler, 'X-Gsy-Boot-Id'), uuid_header(handler, 'X-Gsy-Stream-Id')
        if path == CLIPS and handler.command == 'GET':
            handler.respond_json(200, {'jobs': self.store.clip_jobs(*scope)})
            return
        if handler.command != 'POST' or path == CLIPS:
            raise CareError(405, 'Request method not allowed.')

        event_id = path.rsplit('/', 1)[-1]
        prefix = CLIP if path.startswith(CLIP) else CLIP_STATUS
        if str(UUID(event_id)) != event_id or path != prefix + event_id:
            raise CareError(404, 'No recording is available for this event.')
        content_type = handler.headers.get_content_type()
        length = clip_length(handler)
        if prefix == CLIP:
            if content_type != 'video/x-msvideo':
                raise CareError(415, 'An AVI event recording is required.')
            complete = one_header(handler, 'X-Gsy-Clip-Complete', '[01]') == '1'
            start_us = int(one_header(handler, 'X-Gsy-Clip-Start-Us', r'[0-9]{1,18}'))
            end_us = int(one_header(handler, 'X-Gsy-Clip-End-Us', r'[0-9]{1,18}'))
            status = self.clips.upload(handler, event_id, scope, complete=complete,
                                       start_us=start_us, end_us=end_us, length=length)
        else:
            if content_type != 'application/json':
                raise CareError(415, 'Use JSON for this request.')
            if not 0 < length <= 64:
                raise CareError(400, 'Invalid request length.')
            body = bytearray()
            deadline = time.monotonic() + 3
            while len(body) < length:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CareError(408, 'The recording status transfer did not finish.')
                handler.connection.settimeout(remaining)
                try:
                    block = handler.rfile.read1(length - len(body))
                except TimeoutError:
                    raise CareError(408, 'The recording status transfer did not finish.')
                if not block:
                    raise CareError(400, 'The recording status transfer did not finish.')
                body.extend(block)
            if json.loads(body) != {'status': 'unavailable'}:
                raise CareError(400, 'Invalid recording status.')
            self.store.clip_unavailable(event_id, scope)
            status = 200
        handler.respond_json(status, {'ok': True})

    def serve(self, handler):
        path = handler.path
        media_path = self.clips is not None and (
            path == CLIPS or path.startswith((CLIP, CLIP_STATUS)))
        if (not media_path and path not in (BOARD, FAMILY, '/care')
                and (self.live is None or path not in (FRAME, STREAM))):
            return False
        host = handler.web_host()
        origins = handler.headers.get_all('Origin', [])
        if not host or (origins and origins != [f'http://{host}']):
            handler.respond_json(403, {'error': 'Open the page using the correct Hub address.'})
            return True
        if path == '/care':
            if handler.command == 'GET':
                handler.respond(200, CARE_PAGE.encode(), 'text/html; charset=utf-8')
            else:
                handler.respond_json(405, {'error': 'Request method not allowed.'})
            return True
        credentials = handler.headers.get_all('Authorization', [])
        role = path
        if media_path:
            role = FAMILY if path.startswith(CLIP) and handler.command == 'GET' else BOARD
        expected = ('Bearer ' + self.tokens[role]).encode('ascii')
        if len(credentials) != 1 or not hmac.compare_digest(credentials[0].encode('latin-1'), expected):
            handler.respond_json(401, {'error': 'Invalid pairing code.'})
            return True
        try:
            if media_path:
                self.serve_clips(handler, path)
                return True
            if path == FRAME:
                self.receive_frame(handler)
                return True
            if path == STREAM:
                if handler.command != 'GET':
                    raise CareError(405, 'Request method not allowed.')
                handler.respond_json(200, self.live.status())
                return True
            if path == FAMILY and handler.command != 'GET':
                raise CareError(405, 'Family alerts are read-only.')
            if handler.command == 'GET':
                if path == BOARD:
                    sample = None
                    clock = handler.headers.get_all('X-Gsy-Clock', [])
                    if clock:
                        if len(clock) != 1:
                            raise CareError(400, 'Invalid clock data.')
                        boot, mono = clock[0].split()
                        if str(UUID(boot)) != boot or not re.fullmatch(r'[0-9]{1,18}', mono):
                            raise CareError(400, 'Invalid clock data.')
                        sample = (boot, int(mono))
                    result = {'event': self.store.board(sample)}
                    if self.live is not None:
                        if sample:
                            self.live.note_clock(*sample)
                        event = result['event']
                        if (event and event['state'] == 'cancelled' and
                                self.store.clock() * 1000 - event['updated_ms'] > 120000):
                            result['event'] = None
                        result.update(self.live.board_status())
                else:
                    result = {'events': self.store.family()}
            else:
                if handler.headers.get_content_type() != 'application/json':
                    raise CareError(415, 'Use JSON for this request.')
                lengths = handler.headers.get_all('Content-Length', [])
                if len(lengths) != 1 or not lengths[0].isdigit() or not 0 < int(lengths[0]) <= 512:
                    raise CareError(400, 'Invalid request length.')
                data = json.loads(handler.rfile.read(int(lengths[0])))
                if not isinstance(data, dict) or set(data) != {'id', 'action'} or not isinstance(data['id'], str):
                    raise CareError(400, 'Invalid request.')
                if str(UUID(data['id'])) != data['id']:
                    raise CareError(400, 'Invalid alert ID.')
                if data['action'] not in ('cancel', 'help'):
                    raise CareError(403, 'This action is not allowed.')
                result = {'event': self.store.action(data['id'], data['action'])}
            handler.respond_json(200, result)
        except CareError as error:
            handler.respond_json(error.status, {'error': str(error)})
        except (ValueError, UnicodeError):
            handler.respond_json(400, {'error': 'Invalid request.'})
        except sqlite3.Error as error:
            print("CARE_DB_ERROR", str(error), flush=True)
            handler.respond_json(503, {'error': 'The alert is temporarily unavailable.'})
        except OSError as error:
            if not media_path:
                raise
            print("CARE_CLIP_IO_ERROR", type(error).__name__, flush=True)
            handler.respond_json(503, {'error': 'The recording is temporarily unavailable.'})
        return True
