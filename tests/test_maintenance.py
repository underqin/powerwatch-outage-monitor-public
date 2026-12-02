import base64
import copy
import json
import tempfile
import unittest
from pathlib import Path
from monitor.maintenance import GoogleREST, MaintenanceStore, parse_event, pull_once
from monitor.http_client import ApiError

FIX = Path(__file__).parent / 'fixtures/maintenance'

class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = MaintenanceStore(Path(self.temp.name) / 'maintenance.sqlite3')
        self.event = json.loads((FIX / 'scheduled.json').read_text())

    def test_parse_preserves_unknown_time(self):
        self.event['jsonPayload'].pop('maintenanceScheduledEndTime')
        self.assertIsNone(parse_event(self.event)['scheduled_end'])

    def test_unsupported_resource_quarantined(self):
        self.event['jsonPayload']['resource']['resourceName'] = '//compute.googleapis.com/projects/a/zones/b/instances/x'
        self.store.ingest(self.event)
        self.store.process(None)
        self.assertEqual(self.store.records()[0]['status'], 'quarantined')

    def test_duplicate_restart_and_reschedule(self):
        self.store.ingest(self.event)
        self.store.ingest(copy.deepcopy(self.event))
        store = MaintenanceStore(self.store.path)
        self.assertEqual(len(store.records()), 1)
        self.event['jsonPayload']['maintenanceScheduledStartTime'] = '2026-10-30T08:00:00Z'
        store.ingest(self.event)
        self.assertEqual(len(store.records()), 2)

    def test_permission_retry_is_not_empty_success(self):
        class Denied:
            def resolve(self, event): raise ApiError(403)
        self.store.ingest(self.event)
        self.store.process(Denied(), now=100)
        row = self.store.records()[0]
        self.assertEqual((row['status'],row['error'],row['result']), ('retry','permission_denied',None))
        class Success:
            def resolve(self, event): return []
        self.store.process(Success(), now=130)
        self.assertEqual(self.store.records()[0]['status'], 'resolved')
        self.assertEqual(self.store.records()[0]['result'], [])

    def test_terminal_states_do_not_query(self):
        for state in ['STARTED','CANCELLED','SUCCEEDED']:
            self.event['jsonPayload']['state'] = state
            self.store.ingest(self.event)
        self.store.process(None)
        self.assertTrue(all(r['status'] == 'recorded' for r in self.store.records()))

    def test_pagination_and_pending_filter(self):
        responses = [{'items': [], 'nextPageToken': 'page2'}, {'items':[{'name':'b'}]},
                     {'items': [], 'nextPageToken':'sub2'}, json.loads((FIX/'subblocks.json').read_text())]
        class API(GoogleREST):
            def call(self, url, payload=None):
                urls.append(url)
                return responses.pop(0)
        urls=[]
        result=API(None).resolve(parse_event(self.event))
        self.assertEqual(len(result),1)
        self.assertEqual(result[0]['id'],'1234567890123456789')
        self.assertIn('pageToken=page2',urls[1])
        self.assertIn('/reservationBlocks/b/reservationSubBlocks', urls[2])
        self.assertIn('pageToken=sub2',urls[3])

    def test_ack_follows_commit_and_redelivery_dedups(self):
        store=self.store
        encoded=base64.b64encode(json.dumps(self.event).encode()).decode()
        class API:
            def call(self,url,payload):
                if url.endswith(':pull'):
                    return {'receivedMessages':[{'ackId':'ack','message':{'data':encoded}}]}
                self_seen.append(len(MaintenanceStore(store.path).records()))
        self_seen=[]
        pull_once(API(),'projects/p/subscriptions/s',store)
        pull_once(API(),'projects/p/subscriptions/s',store)
        self.assertEqual(self_seen,[1,1])

    def test_ack_failure_retains_inbox(self):
        encoded=base64.b64encode(json.dumps(self.event).encode()).decode()
        class API:
            def call(self,url,payload):
                if url.endswith(':pull'):
                    return {'receivedMessages':[{'ackId':'ack','message':{'data':encoded}}]}
                raise ApiError(503)
        with self.assertRaises(ApiError): pull_once(API(),'projects/p/subscriptions/s',self.store)
        self.assertEqual(len(self.store.records()),1)


class IsolationTests(unittest.TestCase):
    setUp = MaintenanceTests.setUp
    def test_demo_does_not_process_live_messages(self):
        self.store.ingest(self.event, source='pubsub')
        self.store.ingest(self.event, source='demo')
        class Resolver:
            def resolve(self, event): return []
        self.store.process(Resolver(), source='demo')
        states = {r['source']: r['status'] for r in self.store.records()}
        self.assertEqual(states, {'pubsub': 'pending', 'demo': 'resolved'})

    def test_invalid_base64_is_saved_before_ack(self):
        class API:
            def call(self, url, payload):
                if url.endswith(':pull'):
                    return {'receivedMessages': [{'ackId': 'x', 'message': {'data': '!invalid', 'messageId': 'm'}}]}
        pull_once(API(), 'projects/p/subscriptions/s', self.store)
        self.store.process(None)
        self.assertEqual(self.store.records()[0]['status'], 'quarantined')
        with self.store.connect() as db:
            self.assertIn('!invalid', db.execute('SELECT raw FROM maintenance_inbox').fetchone()[0])

class CloudTestBoundaryTests(unittest.TestCase):
    setUp = MaintenanceTests.setUp
    def test_custom_log_rejected_in_normal_consumer(self):
        self.event['logName'] = 'projects/p/logs/pw-maintenance-test-abc'
        with self.assertRaises(ValueError): parse_event(self.event)
        self.store.ingest(self.event, source='cloud-test')
        with self.assertRaises(ValueError): self.store.process(None, source='pubsub', test_log_id='pw-maintenance-test-abc')
        self.event['jsonPayload']['state'] = 'STARTED'
        self.assertEqual(parse_event(self.event, test_log_id='pw-maintenance-test-abc')['state'], 'STARTED')

if __name__ == '__main__': unittest.main()
