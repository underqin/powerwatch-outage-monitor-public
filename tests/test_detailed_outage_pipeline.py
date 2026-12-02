"""Synthetic extraction-to-delivery regressions; no Gmail, model or bot network."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from monitor.classifier import Classifier
from monitor.power_notice import empty_power_details
from monitor.service import Monitor
from monitor.store import Store, now
from monitor.notifications import dispatch_one
from tests.test_notice_pipeline import DisconnectedGmail, RecordingAdapter, model


FIXTURE = json.loads((Path(__file__).parent / 'fixtures' / 'detailed_outage.json').read_text())


class DetailedOutagePipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'state.sqlite3'
        self.store = Store(self.path, notification_priorities=('P0',))
        self.mail = {**FIXTURE, 'id': 'synthetic-detailed-outage', 'thread_id': 'synthetic-thread',
                     'received_at': now(), 'labels': ['INBOX']}

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def assert_complete_notice(self, notice):
        facts = notice['power_details']
        self.assertEqual(facts['occurrence'], 'occurred')
        self.assertEqual(facts['start_time'], '2026-08-18T19:24:00+02:00')
        self.assertEqual(facts['end_time'], '2026-08-18T22:24:00+02:00')
        self.assertEqual(facts['duration_minutes'], 180)
        self.assertEqual(facts['affected_cells'], 6)
        self.assertEqual(facts['cells'], [])
        self.assertEqual(facts['affected_racks'], 24)
        self.assertEqual(facts['affected_instances'], 192)
        for field in ('end_time_estimated', 'duration_estimated', 'affected_racks_estimated', 'affected_instances_estimated'):
            self.assertTrue(facts[field])
        for text in ('2026年8月19日 01:24 AM', '**预计结束时间：** 2026年8月19日 04:24 AM',
                     '预计3小时', '6 个 TPU cell'):
            self.assertIn(text, notice['message'])
        for text in ('尚未提供', '人工', '补充通知', '已恢复', '事件状态', '影响数量', '机柜', '实例'):
            self.assertNotIn(text, notice['message'].replace('**影响范围：** 尚未提供', ''))

    def test_rule_alone_delivers_all_literal_facts_once(self):
        self.store.record(self.mail, Classifier().classify(self.mail))
        self.store.outbox_route(['synthetic-customer'])
        adapter = RecordingAdapter()
        self.assertTrue(dispatch_one(self.store, adapter, channel_id='synthetic-customer'))
        self.assert_complete_notice(adapter.sent[0][1]['customer_notice'])
        self.assertFalse(dispatch_one(self.store, adapter, channel_id='synthetic-customer'))
        self.assertEqual(self.store.outbox_counts(), {'delivered': 1})

    def test_cached_bad_extraction_is_corrected_without_model_replay_or_resending(self):
        original = Classifier().classify(self.mail)
        original['power_details'] = {**empty_power_details(), 'event_type': 'power_outage',
                                     'certainty': 'possible', 'cells': ['6'],
                                     'zones': ['europe-west3-b'], 'evidence': {'cells': 'Affected TPU cells: 6'}}
        self.store.record(self.mail, original, model_enabled=True)
        self.store.model_finish(self.store.model_job(), model(copy.deepcopy(original['power_details'])))
        self.store.outbox_route(['synthetic-customer'])
        adapter = RecordingAdapter()
        dispatch_one(self.store, adapter, channel_id='synthetic-customer')
        delivered = [dict(row) for row in self.store.db.execute('SELECT * FROM outbox ORDER BY key')]
        job = dict(self.store.db.execute('SELECT * FROM model_jobs').fetchone())

        with patch('monitor.service.ModelClassifier', side_effect=AssertionError('Cached mail must not call model again')):
            monitor = Monitor(Path(self.temp.name), self.store, DisconnectedGmail())
            monitor.model['enabled'] = True
            self.assertEqual(monitor.recheck_cached_rules(), 1)
            self.assertEqual(monitor.recheck_cached_rules(), 0)
        self.assert_complete_notice(self.store.events()[0]['customer_notice'])
        self.assertEqual([dict(row) for row in self.store.db.execute('SELECT * FROM outbox ORDER BY key')], delivered)
        self.assertEqual(dict(self.store.db.execute('SELECT * FROM model_jobs').fetchone()), job)
        self.assertEqual(self.store.model_counts(), {'done': 1})
        self.assertFalse(dispatch_one(self.store, adapter, channel_id='synthetic-customer'))

    def test_model_omitted_values_cannot_strip_known_estimate_flags(self):
        self.store.record(self.mail, Classifier().classify(self.mail), model_enabled=True)
        self.store.outbox_route(['synthetic-customer'])
        self.store.model_finish(self.store.model_job(), model(empty_power_details()))
        adapter = RecordingAdapter()
        self.assertTrue(dispatch_one(self.store, adapter, channel_id='synthetic-customer'))
        self.assert_complete_notice(adapter.sent[0][1]['customer_notice'])

    def test_model_merge_corrects_legacy_numeric_cell_id(self):
        original = Classifier().classify(self.mail)
        corrected = copy.deepcopy(original['power_details'])
        original['power_details'] = {**empty_power_details(), 'cells': ['6'], 'certainty': 'possible',
                                     'event_type': 'power_outage', 'evidence': {'cells': 'Affected TPU cells: 6'}}
        self.store.record(self.mail, original, model_enabled=True)
        self.store.model_finish(self.store.model_job(), model(corrected))
        self.assert_complete_notice(self.store.events()[0]['customer_notice'])


if __name__ == '__main__':
    unittest.main()
