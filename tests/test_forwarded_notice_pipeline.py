"""Source planning, model extraction and delivery agree; synthetic I/O only."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from monitor.classifier import Classifier
from monitor.customer_api import project_alert
from monitor.llm import ModelClassifier
from monitor.notifications import build_customer_notice, dispatch_one
from monitor.power_notice import empty_power_details, extract_power_details
from monitor.service import Monitor
from monitor.store import Store, _merge_power_details
from tests.test_forwarded_planned_classification import message as source_message
from tests.test_notice_pipeline import DisconnectedGmail, RecordingAdapter, rule


def message(identifier='forwarded-planned'):
    return {**source_message(), 'id': identifier, 'thread_id': identifier,
            'received_at': '2026-10-13T07:57:37+00:00', 'labels': ['INBOX'], 'demo': False}


def negative():
    return {'is_notice': False, 'priority': None, 'category': '非相关',
            'reason': '原文为计划性电力维护', 'needs_review': False, 'resolved': False,
            'power_details': empty_power_details()}


class ForwardedNoticePipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'state.sqlite3'
        self.store = Store(self.path)

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def test_forwarded_power_mail_is_p0_despite_planning_wording(self):
        sample = message()
        result = Classifier().classify(sample)
        self.assertEqual(result['priority'], 'P0')
        self.store.record(sample, result, model_enabled=True)
        self.assertEqual(len(self.store.events()), 1)
        adapter = RecordingAdapter()
        self.assertFalse(dispatch_one(self.store, adapter))
        facts = result['power_details']
        result_model = {**negative(), 'is_notice': True, 'priority': 'P0',
                        'category': '疑似停电', 'reason': '断电相关输入统一P0', 'power_details': facts}
        self.store.model_finish(self.store.model_job(), result_model)
        self.assertTrue(dispatch_one(self.store, adapter))
        self.assertIn('预计4小时', adapter.sent[0][1]['customer_notice']['message'])
        self.assertFalse(dispatch_one(self.store, adapter))

    def test_cache_refresh_corrects_fields_without_replaying_done_models_or_receipts(self):
        sample = message()
        self.store.record(sample, rule())
        adapter = RecordingAdapter()
        self.assertTrue(dispatch_one(self.store, adapter))
        before = [dict(row) for row in self.store.db.execute('SELECT * FROM outbox ORDER BY key')]
        self.store.record(sample, None, model_enabled=True)
        self.store.model_finish(self.store.model_job(), negative())
        job_before = dict(self.store.db.execute('SELECT * FROM model_jobs').fetchone())
        monitor = Monitor(Path(self.temp.name), self.store, DisconnectedGmail())
        with patch('monitor.service.ModelClassifier', side_effect=AssertionError('No model replay')):
            monitor.recheck_cached_rules()
            monitor.recheck_cached_rules()
        self.assertEqual(self.store.events()[0]['power_details']['duration_minutes'], 240)
        self.assertEqual([dict(row) for row in self.store.db.execute('SELECT * FROM outbox ORDER BY key')], before)
        self.assertEqual(dict(self.store.db.execute('SELECT * FROM model_jobs').fetchone()), job_before)
        self.assertFalse(dispatch_one(self.store, adapter))
        self.assertEqual(len(adapter.sent), 1)

    def test_model_classifies_and_extracts_the_complete_forwarded_power_mail(self):
        sample = message()
        facts = extract_power_details(sample)
        reply = {**negative(), 'is_notice': True, 'priority': 'P0', 'category': '疑似停电',
                 'reason': '机房电力风险通知，提取原文事实', 'power_details': facts}
        with patch('monitor.llm.request_json', return_value={
                'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(reply)}}]}) as call:
            actual = ModelClassifier({'model': 'synthetic', 'base_url': 'https://example.test/v1',
                                      'api_key': 'synthetic'}).classify(sample)
        self.assertTrue(actual['is_notice'])
        self.assertEqual(actual['power_details']['duration_minutes'], 240)
        request = call.call_args.kwargs['payload']
        self.assertEqual(json.loads(request['messages'][1]['content'])['body'], sample['body'])
        self.assertIn('不要另做计划性分类', request['messages'][0]['content'])

    def test_unplanned_same_format_is_extracted_and_sent_without_assuming_timezone(self):
        sample = message('unplanned-format')
        sample['body'] = sample['body'].replace('计划性电力维护', '非计划性断电').replace('维护', '停电')
        result = Classifier().classify(sample)
        self.assertEqual(result['priority'], 'P0')
        facts = result['power_details']
        self.assertIsNone(facts['start_time'])
        self.assertIsNone(facts['end_time'])
        self.assertEqual(facts['start_time_text'], '2026-08-22 09:00')
        self.assertEqual(facts['end_time_text'], '2026-08-22 13:00')
        self.assertEqual(facts['duration_minutes'], 240)
        self.assertTrue(facts['duration_estimated'])
        self.assertEqual(facts['zones'], ['us-west8-a'])
        self.store.record(sample, result)
        adapter = RecordingAdapter()
        self.assertTrue(dispatch_one(self.store, adapter))
        notice = adapter.sent[0][1]['customer_notice']
        self.assertIn('2026年8月22日 09:00 AM', notice['message'])
        self.assertIn('2026年8月22日 01:00 PM', notice['message'])
        self.assertIn('预计4小时', notice['message'])
        self.assertNotIn('尚未提供', notice['message'].replace('**影响范围：** 尚未提供', ''))
        public = project_alert(self.store.events()[0])
        self.assertIsNone(public['start_time'])
        self.assertIn('2026年8月22日 09:00 AM', public['message_markdown'])
        self.assertNotIn('北京时间', public['message_markdown'])
        self.assertFalse(dispatch_one(self.store, adapter))

    def test_customer_template_rejects_other_levels(self):
        for priority in ('P1', 'P2', 'P3', 'unknown'):
            with self.subTest(priority=priority), self.assertRaises(ValueError):
                build_customer_notice({'priority': priority})

    def test_wall_clock_merge_keeps_estimate_and_removes_stale_assumed_timezone(self):
        facts = extract_power_details(message())
        previous = {**empty_power_details(), 'start_time': '2026-08-22T09:00:00+08:00',
                    'end_time': '2026-08-22T13:00:00+08:00', 'evidence': {'start_time': 'old'}}
        before = copy.deepcopy(previous)
        merged = _merge_power_details(previous, facts)
        self.assertEqual(previous, before)
        self.assertIsNone(merged['start_time'])
        self.assertIsNone(merged['end_time'])
        self.assertTrue(merged['end_time_estimated'])
        self.assertEqual(merged['end_time_text'], '2026-08-22 13:00')
        self.assertNotIn('start_time', merged['evidence'])

    def test_explicit_unknown_restoration_clears_old_end_representations(self):
        previous = {**empty_power_details(), 'end_time': '2026-08-22T13:00:00+08:00',
                    'end_time_text': '2026-08-22 13:00', 'end_time_estimated': True,
                    'resolution_known': True, 'evidence': {'end_time': 'old', 'end_time_text': 'old'}}
        sample = message()
        sample['body'] = 'TPU power outage. 恢复时间：未知。'
        merged = _merge_power_details(previous, extract_power_details(sample))
        self.assertIsNone(merged['end_time'])
        self.assertIsNone(merged['end_time_text'])
        self.assertFalse(merged['end_time_estimated'])
        self.assertFalse(merged['resolution_known'])

    def test_startup_refreshes_cached_facts_before_first_customer_snapshot(self):
        sample = message()
        self.store.record(sample, rule())
        self.assertIsNone(self.store.events()[0]['power_details']['duration_minutes'])
        monitor = Monitor(Path(self.temp.name), self.store, DisconnectedGmail())
        with patch('monitor.service.threading.Thread'):
            monitor.start()
        self.assertEqual(self.store.publish_customer_alerts(project_alert), 1)
        snapshot = self.store.customer_alerts()['items'][0]['payload']
        self.assertEqual(snapshot['duration_minutes'], 240)
        self.assertIn('2026年8月22日 01:00 PM', snapshot['message_markdown'])


if __name__ == '__main__':
    unittest.main()
