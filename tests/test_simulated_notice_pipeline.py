"""Synthetic Gmail-to-customer simulation tests; no credentials or real network."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from monitor.classifier import Classifier
from monitor.customer_notice import build_customer_notice
from monitor.llm import ModelClassifier
from monitor.notifications import dispatch_one
from monitor.power_notice import empty_power_details
from monitor.service import Monitor
from monitor.store import Store, now
from tests.test_notice_pipeline import DisconnectedGmail, RecordingAdapter


FIXTURE = json.loads((Path(__file__).parent / 'fixtures' / 'simulated_outage.json').read_text())


def simulated_mail():
    return {**FIXTURE, 'id': 'synthetic-simulation', 'thread_id': 'synthetic-thread',
            'received_at': now(), 'labels': ['INBOX'], 'demo': False}


def old_negative():
    return {'is_notice': False, 'priority': None, 'category': '非相关',
            'reason': 'The email is explicitly a simulated test notification only.',
            'needs_review': False, 'resolved': False, 'power_details': empty_power_details()}


class SimulatedNoticePipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'state.sqlite3', notification_priorities=('P0',))
        self.mail = simulated_mail()

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def assert_complete_notice(self, notice):
        self.assertEqual(notice['title'], 'TPU机房非计划性断电预警')
        facts = notice['power_details']
        expected = {'start_time': '2026-10-04T22:05:00+09:00',
                    'end_time': '2026-10-04T23:05:00+09:00', 'duration_minutes': 60,
                    'affected_cells': 1, 'affected_racks': 4, 'affected_instances': 32}
        for key, value in expected.items():
            self.assertEqual(facts[key], value, key)
        self.assertEqual(facts['zones'], ['asia-northeast1-b'])
        self.assertEqual(facts['cells'], [])
        self.assertEqual(facts['start_window_minutes'], {'min': 5, 'max': 30})
        for key in ('end_time_estimated', 'duration_estimated',
                    'affected_racks_estimated', 'affected_instances_estimated'):
            self.assertTrue(facts[key], key)
        for text in ('2026年10月4日 09:05 PM', '2026年10月4日 10:05 PM', '预计1小时',
                     'asia-northeast1-b', '1 个 TPU cell'):
            self.assertIn(text, notice['message'])
        for text in ('事件状态', '人工', '补充通知', '尚未提供', '影响数量', '机柜', '实例'):
            self.assertNotIn(text, notice['message'].replace('**影响范围：** 尚未提供', ''))

    def local_recheck(self):
        with patch('monitor.service.ModelClassifier', side_effect=AssertionError('No repeated model API')):
            monitor = Monitor(Path(self.temp.name), self.store, DisconnectedGmail())
            monitor.model['enabled'] = True
            return monitor.recheck_cached_rules()

    def test_fresh_simulated_mail_matches_p0_without_human_gate(self):
        result = Classifier().classify(self.mail)
        self.assertEqual(result['priority'], 'P0')
        self.assertFalse(result['needs_review'])
        self.assertEqual(result['status'], 'new')
        self.assertTrue(result['matched_keywords']['simulation'])
        self.assert_complete_notice(build_customer_notice({**self.mail, **result}))

    def test_old_model_simulation_exclusion_cannot_veto_new_test_path(self):
        response = {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(old_negative())}}]}
        with patch('monitor.llm.request_json', return_value=response) as request:
            result = ModelClassifier({'model': 'synthetic-model', 'base_url': 'https://example.test/v1',
                                      'api_key': 'synthetic-key'}).classify(self.mail)
        self.assertEqual(request.call_count, 2)
        self.assertTrue(result['is_notice'])
        self.assertEqual(result['priority'], 'P0')
        self.assertFalse(result['needs_review'])
        self.assertFalse(result['resolved'])
        self.assert_complete_notice(build_customer_notice({**self.mail, **result}))

    def test_test_marker_does_not_make_nonpower_product_email_a_notice(self):
        mail = {**self.mail, 'subject': '[TEST] Google Cloud API Enablement',
                'body': 'Enable APIs and review project settings to maintain continuous access.'}
        self.assertIsNone(Classifier().classify(mail))
        response = {'choices': [{'message': {'content': json.dumps(old_negative())}}]}
        with patch('monitor.llm.request_json', return_value=response):
            result = ModelClassifier({'model': 'synthetic', 'base_url': 'https://example.test/v1',
                                      'api_key': 'synthetic-key'}).classify(mail)
        self.assertFalse(result['is_notice'])

    def test_test_marker_and_planning_words_do_not_remove_power_notice(self):
        mail = {**self.mail, 'subject': '[TEST] Scheduled TPU power event',
                'body': 'This is a test notification. A scheduled power outage will affect TPU racks next week.'}
        self.assertEqual(Classifier().classify(mail)['priority'], 'P0')
        response = {'choices': [{'message': {'content': json.dumps(old_negative())}}]}
        with patch('monitor.llm.request_json', return_value=response):
            result = ModelClassifier({'model': 'synthetic', 'base_url': 'https://example.test/v1',
                                      'api_key': 'synthetic-key'}).classify(mail)
        self.assertTrue(result['is_notice'])
        self.assertEqual(result['priority'], 'P0')

    def test_non_outage_connectivity_checks_and_teaching_quotes_create_no_outbox(self):
        cases = [
            ('[TEST] Google Cloud API connectivity test', 'No power outage. No TPU resources affected.'),
            ('[TEST] Google Cloud notifier check',
             'Please review this tutorial and the sample quoted below: Google TPU power outage. '
             'We are only verifying API connectivity, not simulating an outage alert.'),
            ('[TEST] Tutorial: Google Cloud power issue', self.mail['body']),
        ]
        for index, (subject, body) in enumerate(cases):
            with self.subTest(subject=subject):
                mail = {**self.mail, 'id': 'synthetic-non-notice-' + str(index), 'subject': subject, 'body': body}
                rule = Classifier().classify(mail)
                self.assertIsNone(rule)
                response = {'choices': [{'message': {'content': json.dumps(old_negative())}}]}
                with patch('monitor.llm.request_json', return_value=response):
                    result = ModelClassifier({'model': 'synthetic', 'base_url': 'https://example.test/v1',
                                              'api_key': 'synthetic-key'}).classify(mail)
                self.assertFalse(result['is_notice'])
                self.store.record(mail, rule, model_enabled=True)
                self.store.model_finish(self.store.model_job(), result)
        self.assertEqual(self.store.events(), [])
        self.assertEqual(self.store.outbox_counts(), {})

    def test_cached_negative_recheck_pushes_each_channel_once_without_reusing_model(self):
        self.store.record(self.mail, None, model_enabled=True)
        self.store.model_finish(self.store.model_job(), old_negative())
        old_job = dict(self.store.db.execute('SELECT * FROM model_jobs').fetchone())
        cached_result = self.store.db.execute('SELECT model_result FROM mails').fetchone()[0]
        self.assertEqual(self.local_recheck(), 1)
        event = self.store.events()[0]
        self.assertEqual(event['priority'], 'P0')
        self.assertFalse(event['needs_review'])
        self.assert_complete_notice(event['customer_notice'])
        audit = self.store.mail_detail(self.mail['id'])
        self.assertEqual(audit['decision'], 'notice')
        self.assertIn('历史模型结论', audit['model_reason'])
        self.assertFalse(audit['model_result']['is_notice'])
        self.store.outbox_route(['synthetic-dingtalk', 'synthetic-feishu'])
        adapters = [RecordingAdapter(), RecordingAdapter()]
        for channel, adapter in zip(('synthetic-dingtalk', 'synthetic-feishu'), adapters):
            self.assertTrue(dispatch_one(self.store, adapter, channel_id=channel))
            self.assert_complete_notice(adapter.sent[0][1]['customer_notice'])
            self.assertFalse(dispatch_one(self.store, adapter, channel_id=channel))
        self.assertEqual(self.local_recheck(), 0)
        self.store.outbox_route(['synthetic-dingtalk', 'synthetic-feishu'])
        for channel, adapter in zip(('synthetic-dingtalk', 'synthetic-feishu'), adapters):
            self.assertFalse(dispatch_one(self.store, adapter, channel_id=channel))
            self.assertEqual(len(adapter.sent), 1)
        self.assertEqual(dict(self.store.db.execute('SELECT * FROM model_jobs').fetchone()), old_job)
        self.assertEqual(self.store.db.execute('SELECT model_result FROM mails').fetchone()[0], cached_result)
        self.assertIsNone(self.store.model_job())

    def test_recheck_does_not_replay_an_already_delivered_simulated_notice(self):
        self.store.record(self.mail, Classifier().classify(self.mail), model_enabled=True)
        self.store.model_finish(self.store.model_job(), old_negative())
        self.assertEqual(self.local_recheck(), 1)
        self.store.outbox_route(['synthetic-customer'])
        adapter = RecordingAdapter()
        dispatch_one(self.store, adapter, channel_id='synthetic-customer')
        delivered = [dict(row) for row in self.store.db.execute('SELECT * FROM outbox ORDER BY key')]
        # Force a new cache calibration as happens after a later rule update.
        self.store.set('cached_rules_signature', 'previous-rule-version')
        self.local_recheck()
        self.assertEqual([dict(row) for row in self.store.db.execute('SELECT * FROM outbox ORDER BY key')], delivered)
        self.assertFalse(dispatch_one(self.store, adapter, channel_id='synthetic-customer'))
        self.assertEqual(len(adapter.sent), 1)


if __name__ == '__main__':
    unittest.main()
