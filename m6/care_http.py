"""Optional care routes on the existing LAN playback service."""
import hmac
import json
import os
import re
import sqlite3
from pathlib import Path
from uuid import UUID

from care_events import CareError, CareStore
from care_page import CARE_PAGE

BOARD = '/api/care/board'
FAMILY = '/api/care/family'
FRAME = '/api/care/frame'
STREAM = '/api/care/stream'


class CareAPI:
    def __init__(self, store, board_token, family_token):
        if any(not re.fullmatch(r'[A-Za-z0-9_-]{16,128}', value) for value in (board_token, family_token)):
            raise ValueError("GSY_CARE_BOARD_TOKEN and GSY_CARE_FAMILY_TOKEN require 16..128 URL-safe characters")
        if hmac.compare_digest(board_token, family_token):
            raise ValueError("board and family must have different care tokens")
        self.store = store
        self.tokens = {BOARD: board_token, FAMILY: family_token, FRAME: board_token, STREAM: board_token}
        self.live = None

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
            from care_stream import ContinuousCare
            api.live = ContinuousCare.from_environment(api.store)
        return api

    def receive_frame(self, handler):
        if handler.command != 'POST':
            raise CareError(405, '方法无效。')
        if handler.headers.get_content_type() != 'image/jpeg':
            raise CareError(415, '需要 JPEG 画面。')
        def header(key, pattern):
            values = handler.headers.get_all(key, [])
            if len(values) != 1 or not re.fullmatch(pattern, values[0]):
                raise CareError(400, '采集帧头无效。')
            return values[0]
        boot = header('X-Gsy-Boot-Id', r'[0-9a-f-]{36}')
        stream = header('X-Gsy-Stream-Id', r'[0-9a-f-]{36}')
        stamp = int(header('X-Gsy-Frame-Us', r'[0-9]{1,18}'))
        source = header('X-Gsy-Source', r'camera|replay') if 'X-Gsy-Source' in handler.headers else None
        if stamp <= 0 or str(UUID(boot)) != boot or str(UUID(stream)) != stream:
            raise CareError(400, '采集帧标识无效。')
        if handler.headers.get_all('Transfer-Encoding'):
            raise CareError(400, '帧传输编码无效。')
        size = int(header('Content-Length', r'[0-9]{1,7}'))
        from care_stream import MAX_JPEG
        if not 4 <= size <= MAX_JPEG:
            raise CareError(413, '画面大小无效。')
        handler.connection.settimeout(2)
        try:
            jpeg = handler.rfile.read(size)
        except TimeoutError:
            raise CareError(408, '画面未传输完成。')
        if len(jpeg) != size or not jpeg.startswith(bytes.fromhex('ffd8')):
            raise CareError(400, '画面无效。')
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

    def serve(self, handler):
        path = handler.path
        if path not in (BOARD, FAMILY, '/care') and (self.live is None or path not in (FRAME, STREAM)):
            return False
        host = handler.web_host()
        origins = handler.headers.get_all('Origin', [])
        if not host or (origins and origins != [f'http://{host}']):
            handler.respond_json(403, {'error': '请选择正确的 Hub 地址。'})
            return True
        if path == '/care':
            if handler.command == 'GET':
                handler.respond(200, CARE_PAGE.encode(), 'text/html; charset=utf-8')
            else:
                handler.respond_json(405, {'error': '方法无效。'})
            return True
        credentials = handler.headers.get_all('Authorization', [])
        expected = ('Bearer ' + self.tokens[path]).encode('ascii')
        if len(credentials) != 1 or not hmac.compare_digest(credentials[0].encode('latin-1'), expected):
            handler.respond_json(401, {'error': '配对码无效。'})
            return True
        try:
            if path == FRAME:
                self.receive_frame(handler)
                return True
            if path == STREAM:
                if handler.command != 'GET':
                    raise CareError(405, '方法无效。')
                handler.respond_json(200, self.live.status())
                return True
            if handler.command == 'GET':
                if path == BOARD:
                    sample = None
                    clock = handler.headers.get_all('X-Gsy-Clock', [])
                    if clock:
                        if len(clock) != 1:
                            raise CareError(400, '时钟信息无效。')
                        boot, mono = clock[0].split()
                        if str(UUID(boot)) != boot or not re.fullmatch(r'[0-9]{1,18}', mono):
                            raise CareError(400, '时钟信息无效。')
                        sample = (boot, int(mono))
                    result = {'event': self.store.board(sample)}
                    if self.live is not None:
                        if sample:
                            self.live.note_clock(*sample)
                        event = result['event']
                        if (event and event['state'] in ('cancelled', 'acknowledged') and
                                self.store.clock() * 1000 - event['updated_ms'] > 120000):
                            result['event'] = None
                        result['monitor_online'] = self.live.online()
                else:
                    result = {'events': self.store.family()}
            else:
                if handler.headers.get_content_type() != 'application/json':
                    raise CareError(415, '请求须使用 JSON。')
                lengths = handler.headers.get_all('Content-Length', [])
                if len(lengths) != 1 or not lengths[0].isdigit() or not 0 < int(lengths[0]) <= 512:
                    raise CareError(400, '请求长度无效。')
                data = json.loads(handler.rfile.read(int(lengths[0])))
                if not isinstance(data, dict) or set(data) != {'id', 'action'} or not isinstance(data['id'], str):
                    raise CareError(400, '请求参数无效。')
                if str(UUID(data['id'])) != data['id']:
                    raise CareError(400, '事件编号无效。')
                allowed = ('cancel','help') if path == BOARD else ('ack',)
                if data['action'] not in allowed:
                    raise CareError(403, '无权执行此操作。')
                result = {'event': self.store.action(data['id'], data['action'])}
            handler.respond_json(200, result)
        except CareError as error:
            handler.respond_json(error.status, {'error': str(error)})
        except (ValueError, UnicodeError):
            handler.respond_json(400, {'error': '请求参数无效。'})
        except sqlite3.Error as error:
            print("CARE_DB_ERROR", str(error), flush=True)
            handler.respond_json(503, {'error': '事件暂时不可用。'})
        return True
