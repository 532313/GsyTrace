"""Run with python3 -B -m unittest discover -s m6/tests"""
import concurrent.futures
import http.client
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from care_events import CareError, CareStore
from care_http import CareAPI
from hub import ClipHandler, HubServer


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / 'care.db'
        self.now = 500.0
        self.store = CareStore(self.db, lambda: self.now)

    def test_cancel_is_final_and_hidden_from_family(self):
        event = self.store.create('test', 5)
        self.assertEqual(self.store.board()['remaining_s'], 5)
        self.assertEqual(self.store.family(), [])
        self.store.action(event['id'], 'cancel')
        self.assertEqual(self.store.action(event['id'], 'cancel')['state'], 'cancelled')
        self.now += 30
        self.assertEqual(self.store.family(), [])
        self.assertEqual(self.store.board()['state'], 'cancelled')

    def test_restart_deadline_and_receipt(self):
        event = self.store.create('test', 5)
        self.now += 5
        store = CareStore(self.db, lambda: self.now)
        with self.assertRaises(CareError) as late:
            store.action(event['id'], 'cancel')
        self.assertEqual(late.exception.status, 409)
        self.assertEqual(store.family()[0]['state'], 'notified')
        self.now += 3
        store.action(event['id'], 'ack')
        self.now += 4
        self.assertEqual(store.action(event['id'], 'ack')['updated_ms'], 508000)
        self.assertEqual(self.store.board()['state'], 'acknowledged')
        self.assertEqual(self.store.board()['remaining_s'], 0)

    def test_help_and_concurrent_repeat_detection(self):
        def create(_):
            return self.store.create('fall', 10, event_key='camera/session/clip1')['id']
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            ids = set(pool.map(create, range(12)))
        self.assertEqual(len(ids), 1)
        event_id = ids.pop()
        self.assertEqual(self.store.action(event_id, 'help')['state'], 'notified')
        self.store.action(event_id, 'ack')
        self.assertEqual(self.store.action(event_id, 'help')['state'], 'acknowledged')
        self.assertEqual(create(0), event_id)
        self.assertEqual(len(self.store.family()), 1)

    def test_two_events_keep_separate_receipts(self):
        first = self.store.create('test', 10)
        self.store.action(first['id'], 'help')
        second = self.store.create('test', 10)
        self.assertEqual(self.store.board()['id'], second['id'])
        self.store.action(first['id'], 'ack')
        self.assertEqual(self.store.board()['id'], second['id'])


class QuietHandler(ClipHandler):
    def log_message(self, *args):
        pass


class HTTPTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.now = 400.0
        self.store = CareStore(Path(tmp.name) / 'care.db', lambda: self.now)
        self.board = 'board_test_token_0001'
        self.family = 'family_test_token_001'
        self.server = HubServer(('127.0.0.1', 0), QuietHandler)
        self.server.playback = None
        self.server.care = CareAPI(self.store, self.board, self.family)
        self.worker = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .02})
        self.worker.start()
        self.addCleanup(self.shutdown)

    def shutdown(self):
        self.server.shutdown()
        self.worker.join()
        self.server.server_close()

    def request(self, path, token=None, data=None, headers=None):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        values = {} if token is None else {'Authorization': 'Bearer ' + token}
        if data is not None:
            values['Content-Type'] = 'application/json'
        values.update(headers or {})
        conn.request('GET' if data is None else 'POST', path,
                     None if data is None else json.dumps(data), values)
        try:
            reply = conn.getresponse()
            payload = reply.read()
            if reply.getheader('Content-Type', '').startswith('application/json'):
                payload = json.loads(payload)
            return reply.status, payload
        finally:
            conn.close()

    def test_only_board_can_anchor_capture_time(self):
        path = '/api/care/board'
        boot = '07136f96-5397-40ee-bfac-910f6602ed9c'
        header = {'X-Gsy-Clock': boot + ' 123456'}
        self.assertEqual(self.request(path, self.family, headers=header)[0], 401)
        self.assertEqual(self.request(path, self.board, headers={'X-Gsy-Clock': 'bad'})[0], 400)
        self.assertEqual(self.request(path, self.board, headers=header)[0], 200)
        self.now += 5
        self.request(path, self.board, headers={'X-Gsy-Clock': boot + ' 1'})
        with sqlite3.connect(self.store.db) as db:
            self.assertEqual(db.execute('SELECT boot_id,mono_us,seen_ms FROM care_board_clock').fetchone(),
                             (boot, 123456, 400000))

    def test_roles_and_http_flow(self):
        bp, fp = '/api/care/board', '/api/care/family'
        event = self.store.create('test', 10)
        self.assertEqual(self.request(bp, self.family)[0], 401)
        self.assertEqual(self.request(fp)[0], 401)
        self.assertEqual(self.request(fp, self.family), (200, {'events': []}))
        self.assertEqual(self.request(bp, self.board)[1]['event']['source'], 'test')
        self.assertEqual(self.request(fp, self.family, {'id':event['id'],'action':'cancel'})[0], 403)
        self.assertEqual(self.request(bp, self.board, {'id':event['id'],'action':'ack'})[0], 403)
        self.assertEqual(self.request(fp, self.family, {'id':event['id'],'action':'ack'})[0], 409)
        self.now += 11
        self.assertEqual(self.request(fp, self.family)[1]['events'][0]['state'], 'notified')
        action = {'id':event['id'],'action':'ack'}
        self.assertEqual(self.request(fp, self.family, action, {'Origin':'http://another.test'})[0], 403)
        self.assertEqual(self.request(fp, self.family, action)[1]['event']['state'], 'acknowledged')
        self.assertEqual(self.request(bp, self.board)[1]['event']['state'], 'acknowledged')

    def test_public_view_contains_no_event_or_token(self):
        event = self.store.create('test', 5)
        status, html = self.request('/care')
        self.assertEqual(status, 200)
        for value in (event['id'], self.board, self.family):
            self.assertNotIn(value.encode(), html)
        self.assertEqual(self.request('/care', headers={'Host':'example.org'})[0], 403)

    def test_service_ticks_without_a_client_and_routes_are_opt_in(self):
        self.store.create('test', 5)
        self.now += 6
        self.server.next_care_tick = 0
        self.server.service_actions()
        with sqlite3.connect(self.store.db) as conn:
            self.assertEqual(conn.execute('SELECT state FROM care_events').fetchone()[0], 'notified')
        self.server.care = None
        self.assertEqual(self.request('/care')[0], 404)
