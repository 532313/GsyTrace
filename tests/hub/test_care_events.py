"""Run with PYTHONPATH=hub python3 -B -m unittest discover -s tests/hub"""
import concurrent.futures
import http.client
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

from gsytrace.care.events import CareError, CareStore
from gsytrace.care.http import CareAPI
from gsytrace.playback.server import ClipHandler, HubServer


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / 'care.db'
        self.now = 500.0
        self.store = CareStore(self.db, lambda: self.now)

    def test_polls_read_committed_data_while_another_writer_holds_a_reservation(self):
        scope = str(uuid4()), str(uuid4())
        clip_id = self.store.create('fall', 20, capture=(*scope, 1000000))['id']
        self.store.action(clip_id, 'help')
        pending = self.store.create('test', 20)
        with sqlite3.connect(self.db) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE care_events SET state='cancelled' WHERE id=?", (pending['id'],))
            self.assertEqual(self.store.board(), pending)
            self.assertEqual([item['id'] for item in self.store.family()], [clip_id])
            self.assertEqual(self.store.clip(clip_id, scope)['status'], 'queued')
            self.assertEqual([job['id'] for job in self.store.clip_jobs(*scope)], [clip_id])
            with self.assertRaises(sqlite3.OperationalError):
                self.store.create('fall', 20, lock_timeout=0)
        self.assertEqual(self.store.board()['state'], 'cancelled')

    def test_each_poll_applies_deadlines_before_returning_even_without_timer(self):
        for poll in ('board', 'family', 'clip', 'clip_jobs'):
            with self.subTest(poll=poll):
                scope = str(uuid4()), str(uuid4())
                event = self.store.create('fall', 20, capture=(*scope, 1000000))
                self.now += 20
                if poll == 'board':
                    self.assertIsNone(self.store.board())
                elif poll == 'family':
                    self.assertEqual(self.store.family()[0]['id'], event['id'])
                elif poll == 'clip':
                    self.assertEqual(self.store.clip(event['id'], scope)['status'], 'queued')
                else:
                    self.assertEqual(self.store.clip_jobs(*scope)[0]['id'], event['id'])
                with sqlite3.connect(self.db) as db:
                    row = db.execute("SELECT state,updated_ms FROM care_events WHERE id=?", (event['id'],))
                    self.assertEqual(row.fetchone(), ('notified', event['deadline_ms']))

    def test_board_priority_and_receipt_order_with_equal_timestamps(self):
        first = self.store.create('test', 20)
        second = self.store.create('fall', 20)
        self.now += 1
        third = self.store.create('test', 20)
        self.assertEqual(self.store.board()['id'], second['id'])
        self.store.action(second['id'], 'cancel')
        self.assertEqual(self.store.board()['id'], first['id'])
        self.store.action(first['id'], 'help')
        self.assertEqual(self.store.board()['id'], third['id'])
        self.store.action(third['id'], 'cancel')
        self.assertEqual(self.store.board()['id'], third['id'])
        with self.store.transaction() as (db, now):
            self.store.insert_event(db, now, 'fall', None, 'acknowledged', now)
        self.assertIsNone(self.store.board())

    def test_accept_loop_defers_a_locked_deadline_to_the_next_tick(self):
        self.store.create('test', 5)
        self.now += 6
        with HubServer(('127.0.0.1', 0), QuietHandler, bind_and_activate=False) as server:
            server.care = Mock(store=self.store)
            with concurrent.futures.ThreadPoolExecutor(1) as pool, sqlite3.connect(self.db) as writer:
                writer.execute("BEGIN IMMEDIATE")
                pool.submit(server.service_actions).result(timeout=1)
                self.assertEqual(writer.execute("SELECT state FROM care_events").fetchone(), ('pending',))
            server.next_care_tick = 0
            server.service_actions()
            with sqlite3.connect(self.db) as db:
                self.assertEqual(db.execute("SELECT state FROM care_events").fetchone(), ('notified',))

    def test_cancel_is_final_and_hidden_from_family(self):
        event = self.store.create('test', 5)
        self.assertEqual(self.store.board()['remaining_s'], 5)
        self.assertEqual(self.store.family(), [])
        self.store.action(event['id'], 'cancel')
        self.assertEqual(self.store.action(event['id'], 'cancel')['state'], 'cancelled')
        self.now += 30
        self.assertEqual(self.store.family(), [])
        self.assertEqual(self.store.board()['state'], 'cancelled')

    def test_timeout_releases_next_fall_after_restart(self):
        first = self.store.create('fall', 20, only_if_idle=True)
        self.now += 20
        store = CareStore(self.db, lambda: self.now)
        with self.assertRaises(CareError) as late:
            store.action(first['id'], 'cancel')
        self.assertEqual(late.exception.status, 409)
        self.assertEqual(store.family()[0]['id'], first['id'])
        self.assertIsNone(store.board())
        self.assertIsNotNone(store.create('fall', 20, only_if_idle=True))

    def test_help_and_concurrent_repeat_detection(self):
        def create(_):
            return self.store.create('fall', 10, event_key='camera/session/clip1')['id']
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            ids = set(pool.map(create, range(12)))
        self.assertEqual(len(ids), 1)
        event_id = ids.pop()
        self.assertEqual(self.store.action(event_id, 'help')['state'], 'notified')
        self.assertEqual(self.store.action(event_id, 'help')['state'], 'notified')
        self.assertEqual(create(0), event_id)
        self.assertEqual(len(self.store.family()), 1)

    def test_help_releases_next_event_while_first_is_in_family_history(self):
        first = self.store.create('test', 10)
        self.store.action(first['id'], 'help')
        second = self.store.create('test', 10, only_if_idle=True)
        self.assertEqual(self.store.board()['id'], second['id'])
        self.assertEqual(self.store.family()[0]['id'], first['id'])
        self.assertEqual(self.store.board()['id'], second['id'])

    def test_absence_episode_only_reports_once_until_presence_clears_it(self):
        self.assertFalse(self.store.absence_open())

        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            events = list(pool.map(self.store.create_absence, [f'absence:{n}' for n in range(12)]))
        first = events[0]
        self.assertEqual({event['id'] for event in events}, {first['id']})
        self.assertEqual(first['state'], 'notified')
        self.assertEqual(first['deadline_ms'], first['created_ms'])
        self.assertEqual(self.store.family(), [first])
        self.assertIsNone(self.store.board())

        restarted = CareStore(self.db, lambda: self.now)
        self.assertTrue(restarted.absence_open())
        self.assertIsNone(restarted.board())
        self.assertEqual(restarted.create_absence('absence:after-ack')['id'], first['id'])
        restarted.clear_absence()
        self.assertFalse(restarted.absence_open())
        with sqlite3.connect(self.db) as conn:
            first_key, = conn.execute("SELECT event_key FROM care_events WHERE id=?", (first['id'],)).fetchone()
        self.assertEqual(restarted.create_absence(first_key)['id'], first['id'])
        self.assertFalse(restarted.absence_open())
        second = restarted.create_absence('absence:next-episode')
        self.assertNotEqual(second['id'], first['id'])
        self.assertTrue(restarted.absence_open())
        self.assertEqual([event['id'] for event in restarted.family()], [second['id'], first['id']])

    def test_absence_does_not_block_fall_or_cover_its_receipt(self):
        warning = self.store.create_absence('absence:here')
        fall = self.store.create('fall', 20, only_if_idle=True)
        self.assertEqual(self.store.board()['id'], fall['id'])
        self.assertIsNone(self.store.create('fall', 20, only_if_idle=True))
        self.store.action(fall['id'], 'help')
        self.assertIsNone(self.store.board())
        with self.assertRaises(CareError) as ignored:
            self.store.action(warning['id'], 'help')
        self.assertEqual(ignored.exception.status, 403)
        self.assertIsNotNone(self.store.create('fall', 20, only_if_idle=True))

    def test_migrates_the_old_schema_and_keeps_existing_event_state(self):
        legacy = self.db.with_name('legacy.db')
        with sqlite3.connect(legacy) as conn:
            conn.execute("""CREATE TABLE care_events (
                id TEXT PRIMARY KEY, event_key TEXT UNIQUE,
                source TEXT NOT NULL CHECK(source IN ('test','fall')),
                state TEXT NOT NULL CHECK(state IN ('pending','notified','cancelled','acknowledged')),
                created_ms INTEGER NOT NULL, deadline_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL
            )""")
            conn.execute("CREATE INDEX care_deadlines ON care_events(state, deadline_ms)")
            conn.execute("""INSERT INTO care_events
                VALUES ('old','fall:old','fall','pending',495000,515000,495000)""")
            conn.execute("""CREATE TABLE care_board_clock (
                device_id TEXT PRIMARY KEY, boot_id TEXT NOT NULL,
                mono_us INTEGER NOT NULL, seen_ms INTEGER NOT NULL
            )""")
            conn.execute("INSERT INTO care_board_clock VALUES ('rv1106-01','boot',123,495000)")

        store = CareStore(legacy, lambda: self.now)
        self.assertEqual(store.board(), dict(id='old', source='fall', state='pending',
            created_ms=495000, deadline_ms=515000, updated_ms=495000, remaining_s=15))
        self.assertEqual(store.create('fall', 20, 'fall:old')['id'], 'old')
        warning = store.create_absence('absence:first')
        self.assertEqual(store.family(), [warning])
        with sqlite3.connect(legacy) as conn:
            self.assertEqual(conn.execute("SELECT boot_id,mono_us FROM care_board_clock").fetchone(), ('boot', 123))
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone(), ('ok',))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='care_deadlines'").fetchone(), (1,))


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
        live = Mock()
        live.board_status.return_value = {}
        self.server.care.live = live
        self.assertEqual(self.request(path, self.family, headers=header)[0], 401)
        self.assertEqual(self.request(path, self.board, headers={'X-Gsy-Clock': 'bad'})[0], 400)
        live.note_clock.assert_not_called()
        self.assertEqual(self.request(path, self.board, headers=header)[0], 200)
        live.note_clock.assert_called_once_with(boot, 123456)

    def test_roles_and_http_flow(self):
        bp, fp = '/api/care/board', '/api/care/family'
        event = self.store.create('test', 10)
        self.assertEqual(self.request(bp, self.family)[0], 401)
        self.assertEqual(self.request(fp)[0], 401)
        self.assertEqual(self.request(fp, self.family), (200, {'events': []}))
        self.assertEqual(self.request(bp, self.board)[1]['event']['source'], 'test')
        self.assertEqual(self.request(fp, self.family, {'id':event['id'],'action':'cancel'})[0], 405)
        self.assertEqual(self.request(bp, self.board, {'id':event['id'],'action':'ack'})[0], 403)
        self.assertEqual(self.request(fp, self.family, {'id':event['id'],'action':'ack'})[0], 405)
        self.now += 11
        self.assertEqual(self.request(fp, self.family)[1]['events'][0]['state'], 'notified')
        action = {'id':event['id'],'action':'ack'}
        self.assertEqual(self.request(fp, self.family, action, {'Origin':'http://another.test'})[0], 403)
        self.assertEqual(self.request(fp, self.family, action)[0], 405)
        self.assertIsNone(self.request(bp, self.board)[1]['event'])

    def test_absence_uses_family_api_without_appearing_on_board(self):
        bp, fp = '/api/care/board', '/api/care/family'
        event = self.store.create_absence('absence:api')
        self.assertIsNone(self.request(bp, self.board)[1]['event'])
        self.assertEqual(self.request(fp, self.family), (200, {'events': [event]}))
        self.assertEqual(self.request(bp, self.board, {'id': event['id'], 'action': 'help'})[0], 403)
        status, body = self.request(fp, self.family, {'id': event['id'], 'action': 'ack'})
        self.assertEqual(status, 405)
        self.assertIsNone(self.request(bp, self.board)[1]['event'])

    def test_public_view_contains_no_event_or_token(self):
        event = self.store.create('test', 5)
        status, html = self.request('/care')
        self.assertEqual(status, 200)
        for value in (event['id'], self.board, self.family):
            self.assertNotIn(value.encode(), html)
        self.assertEqual(self.request('/care', headers={'Host':'example.org'})[0], 403)

    def test_health_and_care_only_routes(self):
        self.assertEqual(self.request('/healthz'), (200, {'ok': True}))
        self.assertEqual(self.request('/healthz', headers={'Host': 'example.org'})[0], 403)
        for path in ('/api/sessions', '/clip'):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 404)
        self.assertEqual(self.request('/api/selection', data={})[0], 404)

    def test_service_ticks_without_a_client_and_routes_are_opt_in(self):
        self.store.create('test', 5)
        self.now += 6
        self.server.next_care_tick = 0
        self.server.service_actions()
        with sqlite3.connect(self.store.db) as conn:
            self.assertEqual(conn.execute('SELECT state FROM care_events').fetchone()[0], 'notified')
        self.server.care = None
        self.assertEqual(self.request('/care')[0], 404)
