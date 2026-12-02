"""Current-notice evidence regressions; synthetic data and mocked model only."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from monitor.classifier import Classifier, current_notice_resolved
from monitor.customer_notice import build_customer_notice
from monitor.llm import ModelClassifier
from monitor.notifications import dispatch_one
from monitor.power_notice import current_notice_body, normalize_power_details
from monitor.store import Store, now
from tests.test_notice_pipeline import RecordingAdapter


DETAILED = json.loads((Path(__file__).parent / 'fixtures' / 'detailed_outage.json').read_text())
OLD = """Outage Start Time: 2026-07-07 18:12 CEST
Expected Restoration Time: 2026-07-07 21:12 CEST
Affected racks: 4
Affected TPU instances: 32
Power has been fully restored.
We cannot identify an expected resolution time.
"""


def message(body=None):
    return {**copy.deepcopy(DETAILED), 'id': 'synthetic-current-boundary',
            'thread_id': 'synthetic-current-thread', 'received_at': now(),
            'labels': ['INBOX'], 'demo': False,
            'body': DETAILED['body'] if body is None else body}


def response(details=None):
    result = {'is_notice': True, 'priority': 'P0', 'category': '突发停电',
              'reason': 'Synthetic current physical power event',
              'needs_review': False, 'resolved': False, 'power_details': details}
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(result)}}]}


class NoticeSourceBoundaryTests(unittest.TestCase):
    def assert_current_facts(self, details):
        for key, expected in {'start_time': '2026-08-18T19:24:00+02:00',
                              'end_time': '2026-08-18T22:24:00+02:00',
                              'affected_cells': 6, 'affected_racks': 24,
                              'affected_instances': 192, 'duration_minutes': 180}.items():
            self.assertEqual(details[key], expected, key)

    def test_complete_current_notice_wins_over_old_reference_and_email_quotes(self):
        for marker in ('----- Forwarded old incident below -----', 'Previous incident for reference:',
                       'On Tue, Jul 7, 2026, TAM wrote:', '---------- Forwarded message ----------',
                       '-----Original Message-----', '旧事故参考：', '在2026年7月7日 TAM 写道：'):
            with self.subTest(marker=marker):
                source = message(DETAILED['body'] + '\n' + marker + '\n' + OLD)
                original = copy.deepcopy(source)
                result = Classifier().classify(source)
                self.assertEqual(result['priority'], 'P0')
                self.assertEqual(result['status'], 'new')
                self.assertFalse(current_notice_resolved(source))
                self.assert_current_facts(result['power_details'])
                self.assertNotIn('2026-07-07', current_notice_body(source))
                self.assertEqual(source, original)

    def test_tam_introduction_and_forwarded_original_notice_stay_complete(self):
        for introduction in ('Please review the original Google notification below.',
                             'Forwarding the urgent power issue notification below.',
                             'Google has a power issue; see the original notice below.'):
            for marker in ('---------- Forwarded message ----------', 'On Tue, Aug 18, 2026, Google wrote:'):
                with self.subTest(introduction=introduction, marker=marker):
                    body = introduction + '\n' + marker + '\n' + DETAILED['body']
                    source = message(body)
                    self.assertEqual(current_notice_body(source), body)
                    self.assert_current_facts(Classifier().classify(source)['power_details'])

    def test_intro_original_notice_then_old_reference_keeps_original_not_old_tail(self):
        body = ('Please review the original notice below.\n---------- Forwarded message ----------\n'
                + DETAILED['body'] + '\nPrevious incident for reference:\n' + OLD)
        source = message(body)
        selected = current_notice_body(source)
        self.assertIn(DETAILED['body'], selected)
        self.assertNotIn('2026-07-07', selected)
        self.assert_current_facts(Classifier().classify(source)['power_details'])

    def test_tam_current_summary_with_two_facts_keeps_full_same_incident_original(self):
        summaries = (
            'Google TPU urgent power issue.\nPower outage start time: 2026-08-18 19:24 CEST\nEstimated duration: 3 hours',
            'Google TPU power issue.\nOutage Start Time: 2026-08-18 19:24 CEST\n'
            'Expected Restoration Time: 2026-08-18 22:24 CEST\nPlease see the full notice below.',
            'Hi team, forwarding the latest Google TPU power issue notice. '
            'Workloads may be shed within the next 5-30 minutes. Full current notice is forwarded below.',
        )
        for summary in summaries:
            for marker in ('---------- Forwarded message ----------', '-----Original Message-----',
                           'On Tue, Aug 18, 2026, Google wrote:'):
                with self.subTest(summary=summary, marker=marker):
                    body = summary + '\n' + marker + '\n' + DETAILED['body']
                    source = message(body)
                    self.assertEqual(current_notice_body(source), body)
                    self.assert_current_facts(Classifier().classify(source)['power_details'])

    def test_generic_forward_with_summary_but_unknown_chronology_keeps_original(self):
        body = ('Latest Google TPU power issue. Start time: 19:24 CEST\nEstimated duration: 3 hours\n'
                '---------- Forwarded message ----------\n' + DETAILED['body'])
        self.assertEqual(current_notice_body(message(body)), body)
        self.assert_current_facts(Classifier().classify(message(body))['power_details'])

    def test_latest_restore_update_does_not_import_older_date_or_quantities(self):
        source = message('Latest update: Expected Restoration Time: 2026-08-18 23:24 CEST\n'
                         'On Tue, Jul 7, 2026, TAM wrote:\n' + OLD)
        result = Classifier().classify(source)
        facts = result['power_details']
        self.assertEqual(result['status'], 'new')
        self.assertEqual(facts['end_time'], '2026-08-18T23:24:00+02:00')
        self.assertIsNone(facts['start_time'])
        self.assertIsNone(facts['affected_racks'])
        claimed = {'affected_racks': 4, 'evidence': {'affected_racks': 'Affected racks: 4'}}
        self.assertIsNone(normalize_power_details(claimed, source, result)['affected_racks'])

    def test_current_unknown_restore_stays_unknown_instead_of_old_restore_estimate(self):
        source = message('Latest power issue update: Expected restoration time is unknown.\n'
                         'On Tue, Jul 7, 2026, TAM wrote:\n' + OLD)
        facts = Classifier().classify(source)['power_details']
        self.assertIsNone(facts['end_time'])
        self.assertFalse(facts['resolution_known'])

    def test_model_input_and_evidence_share_current_boundary(self):
        source = message(DETAILED['body'] + '\nPrevious incident for reference:\n' + OLD)
        claimed = {'affected_racks': 4, 'end_time': '2026-07-07T21:12:00+02:00',
                   'evidence': {'affected_racks': 'Affected racks: 4',
                                'end_time': 'Expected Restoration Time: 2026-07-07 21:12 CEST'}}
        with patch('monitor.llm.request_json', return_value=response(claimed)) as request:
            result = ModelClassifier({'model': 'synthetic', 'base_url': 'https://example.test/v1',
                                      'api_key': 'synthetic-key'}).classify(source)
        sent = json.loads(request.call_args.kwargs['payload']['messages'][1]['content'])
        self.assertNotIn('2026-07-07', sent['body'])
        self.assert_current_facts(result['power_details'])
        self.assertFalse(result['resolved'])

    def test_unknown_chronology_without_current_facts_is_preserved(self):
        body = 'Please see below.\nOn Tue, Jul 7, 2026, TAM wrote:\n' + DETAILED['body']
        self.assertEqual(current_notice_body(message(body)), body)

    def test_correct_current_facts_reach_customer_once_while_raw_audit_keeps_old_quote(self):
        source = message(DETAILED['body'] + '\nPrevious incident for reference:\n' + OLD)
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'synthetic.sqlite3', notification_priorities=('P0',))
            try:
                store.record(source, Classifier().classify(source))
                store.outbox_route(['synthetic-channel'])
                adapter = RecordingAdapter()
                self.assertTrue(dispatch_one(store, adapter, channel_id='synthetic-channel'))
                self.assertFalse(dispatch_one(store, adapter, channel_id='synthetic-channel'))
                notice = adapter.sent[0][1]['customer_notice']
                self.assert_current_facts(notice['power_details'])
                self.assertIn('2026年8月19日 04:24 AM', notice['message'])
                self.assertNotIn('2026-07-07', notice['message'])
                self.assertIn(OLD, store.mail_detail(source['id'])['body'])
            finally:
                store.db.close()


class ChineseAffectedQuantityTests(unittest.TestCase):
    def source(self, quantities):
        return message('谷歌 TPU 机房突发断电。\n' + quantities + '\n'
                       '停电开始时间：2026-08-18 19:24 CEST\n'
                       '预计恢复时间：2026-08-18 22:24 CEST\n'
                       '预计持续：3小时\nZone: europe-west3-b')

    def test_chinese_labeled_counts_and_fullwidth_colons_are_kept(self):
        source = self.source('受影响机柜：42\n受影响实例：336\n受影响 TPU cell：6')
        facts = Classifier().classify(source)['power_details']
        self.assertEqual((facts['affected_racks'], facts['affected_instances'], facts['affected_cells']), (42, 336, 6))
        notice = build_customer_notice({**source, 'priority': 'P0', 'power_details': facts})
        self.assertEqual(notice['power_details']['affected_racks'], 42)
        self.assertEqual(notice['power_details']['affected_instances'], 336)
        self.assertNotIn('机柜', notice['message'])
        self.assertNotIn('实例', notice['message'])
        self.assertIn('6 个 TPU cell', notice['message'])

    def test_estimated_tpu_chinese_labels_preserve_estimates_and_thousands(self):
        source = self.source('受影响的 TPU 机柜数量：约42个\n受影响 TPU VM 实例数：预计1,336台\n'
                             '受影響 TPU 單元數量：約6個')
        facts = Classifier().classify(source)['power_details']
        for key, expected in (('affected_racks', 42), ('affected_instances', 1336), ('affected_cells', 6)):
            self.assertEqual(facts[key], expected)
            self.assertTrue(facts[key + '_estimated'])

    def test_model_literal_chinese_evidence_does_not_get_dropped(self):
        source = self.source('受影响机柜：42\n受影响实例：336\n受影响 TPU cell：6')
        claimed = {'affected_racks': 42, 'affected_instances': 336, 'affected_cells': 6,
                   'evidence': {'affected_racks': '受影响机柜：42', 'affected_instances': '受影响实例：336',
                                'affected_cells': '受影响 TPU cell：6'}}
        with patch('monitor.llm.request_json', return_value=response(claimed)):
            result = ModelClassifier({'model': 'synthetic', 'base_url': 'https://example.test/v1',
                                      'api_key': 'synthetic-key'}).classify(source)
        facts = result['power_details']
        self.assertEqual((facts['affected_racks'], facts['affected_instances'], facts['affected_cells']), (42, 336, 6))

    def test_negative_chinese_quantities_do_not_turn_into_affected_counts(self):
        source = self.source('未受影响机柜：42\n不受影响实例：336\n未受影響 TPU 單元：6')
        facts = Classifier().classify(source)['power_details']
        for key in ('affected_racks', 'affected_instances', 'affected_cells'):
            self.assertIsNone(facts[key])


if __name__ == '__main__':
    unittest.main()
