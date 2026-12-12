"""Run with python3 tests/integration/care/test_care_client.py (cc, libcurl, json-c)."""
import ctypes
import json
import os
import shlex
import subprocess
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4


class PanelActionTest(unittest.TestCase):
    def check_action(self, action, *, changed=False, lost_reply=False):
        old, new = str(uuid4()), str(uuid4())
        requests, taps = [], []

        class Hub(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                requests.append('GET')
                if len(requests) == 2:
                    # Click while the production worker is waiting for this poll.
                    taps.append(client.care_client_submit(old.encode(), action == 'help'))
                    if not changed:
                        self.send_error(503)
                        return
                self.reply(new if changed and len(requests) > 1 else old, 'pending')

            def do_POST(self):
                requests.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                if not lost_reply:
                    self.reply(old, 'cancelled' if action == 'cancel' else 'notified')

            def reply(self, event_id, state):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({'event': {'id': event_id, 'state': state,
                                                       'remaining_s': 15}}).encode())

        with tempfile.TemporaryDirectory() as tmp, HTTPServer(('127.0.0.1', 0), Hub) as server:
            lib = Path(tmp) / 'care_client.so'
            source = Path(__file__).resolve().parents[3] / 'edge/ui/care_client.c'
            subprocess.run([os.environ.get('CC', 'cc'), '-fPIC', '-shared', str(source),
                            *shlex.split(os.getenv('CPPFLAGS', '')), *shlex.split(os.getenv('LDFLAGS', '')),
                            '-lcurl', '-ljson-c', '-pthread', '-o', str(lib)], check=True)
            client = ctypes.CDLL(str(lib))
            client.care_client_submit.argtypes = (ctypes.c_char_p, ctypes.c_bool)
            client.care_client_submit.restype = ctypes.c_bool
            client.care_client_stop.restype = None
            token = Path(tmp) / 'token'
            token.write_text('test-camera-token')
            expected = ['GET', 'GET', 'GET' if changed else {'id': old, 'action': action}]
            if lost_reply:
                expected.append('GET')
            server.timeout = 3
            with patch.dict(os.environ, GSY_CARE_HUB_URL=f'http://127.0.0.1:{server.server_port}',
                            GSY_CARE_BOARD_TOKEN_FILE=str(token)):
                self.assertEqual(client.care_client_start(), 0)
                try:
                    for _ in expected:
                        server.handle_request()
                    self.assertEqual(taps, [True])
                    self.assertEqual(requests, expected)
                finally:
                    client.care_client_stop()

    def test_failed_poll_keeps_cancel(self):
        self.check_action('cancel')

    def test_failed_poll_keeps_help_and_lost_post_reply_triggers_read(self):
        self.check_action('help', lost_reply=True)

    def test_replaced_event_discards_the_old_action(self):
        self.check_action('cancel', changed=True)


if __name__ == '__main__':
    unittest.main()
