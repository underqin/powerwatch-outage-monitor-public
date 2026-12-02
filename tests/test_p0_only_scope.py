"""Production P0-only scope, keeping old records without sending real I/O."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler

from app import create_server
from monitor.classifier import Classifier
from monitor.store import Store, now
from tests.legacy_records import seed_legacy_notice


def message(identifier, subject='TPU unplanned power outage'):
    return {'id': identifier, 'thread_id': identifier, 'subject': subject,
            'sender': 'sender-4@example.test', 'received_at': now(),
            'body': 'A facility power outage has shut down TPU racks.',
            'labels': ['INBOX'], 'demo': False}


class P0ProductionScopeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        legacy = Store(self.directory / 'monitor.sqlite3')
        original = Classifier().classify(message('seed'))
        legacy.record(message('old-P0'), original)
        seed_legacy_notice(legacy, message('old-P1'), 'P1')
        seed_legacy_notice(legacy, message('old-P2'), 'P2')
        self.before_legacy = [tuple(row) for row in legacy.db.execute('SELECT * FROM events ORDER BY id')]
        legacy.db.close()
        self.server = create_server(self.directory, 0, start_workers=False)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = 'http://127.0.0.1:' + str(self.server.server_port)
        self.opener = build_opener(ProxyHandler({}))

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(timeout=3)
        self.server.server_close()
        self.server.monitor.store.db.close()
        self.temp.cleanup()

    def state(self):
        with self.opener.open(self.base + '/api/state') as response:
            return json.load(response)

    def post(self, path, body):
        request = Request(self.base + path, data=json.dumps(body).encode(),
                          headers={'Content-Type': 'application/json', 'Origin': self.base,
                                   'X-CSRF-Token': self.state()['csrf_token']})
        with self.opener.open(request) as response:
            return json.load(response)

    def test_production_api_hides_legacy_lower_priority_without_rewriting_records(self):
        state = self.state()
        self.assertEqual(state['alert_priorities'], ['P0'])
        self.assertEqual(state['notification_priorities'], ['P0'])
        self.assertEqual([event['id'] for event in state['events']], ['old-P0'])
        self.assertEqual(state['counts']['active'], {'P0': 1})
        after = [tuple(row) for row in self.server.monitor.store.db.execute('SELECT * FROM events ORDER BY id')]
        self.assertEqual(after, self.before_legacy)

    def test_all_explicit_power_risks_are_p0_ordinary_maintenance_is_non_notice(self):
        for subject, body, expected in (
            ('Scheduled TPU power outage', 'Scheduled window next week.', 'P0'),
            ('Google Cloud TPU maintenance', 'Routine hardware replacement next week.', None),
            ('TPU power issue', 'Restoration time is unknown.', 'P0'),
        ):
            with self.subTest(subject=subject):
                result = self.post('/api/classify-test', {'subject': subject, 'body': body})
                self.assertEqual(result['rule']['priority'] if result['rule'] else None, expected)
        self.assertEqual(len(self.state()['events']), 1)  # Test endpoint never creates events.

    def test_all_demo_events_are_p0_and_never_create_customer_jobs(self):
        before = [tuple(row) for row in self.server.monitor.store.db.execute('SELECT * FROM outbox ORDER BY key')]
        self.post('/api/demo', {})
        demos = [event for event in self.state()['events'] if event['demo']]
        self.assertEqual(len(demos), 3)
        self.assertEqual({event['priority'] for event in demos}, {'P0'})
        after = [tuple(row) for row in self.server.monitor.store.db.execute('SELECT * FROM outbox ORDER BY key')]
        self.assertEqual(after, before)


if __name__ == '__main__':
    unittest.main()
