"""Allowed TAM content-based classification, using only synthetic I/O."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from monitor.http_client import ApiError
from monitor.model_filter import SUPPORT_SKIP_REASON
from monitor.notifications import dispatch_one
from monitor.power_notice import empty_power_details
from monitor.service import Monitor
from monitor.store import Store
from tests.test_notice_pipeline import RecordingAdapter
from tests.test_support_model_pipeline import FakeGmail, negative_model, support_mail


ALLOWED = ['sender-4@example.test', 'sender-3@example.test']


class WhitelistDualDetectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.store = Store(self.directory / 'state.sqlite3', notification_priorities=('P0',))
        self.gmail = FakeGmail(support_mail())
        self.monitor = Monitor(self.directory, self.store, self.gmail)
        self.monitor.config.update(sender_filter_enabled=True, allowed_senders=list(ALLOWED))
        self.monitor.model.update(enabled=True, api_key='synthetic-never-used')

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def ingest(self, identifier, sender, subject, body):
        self.gmail.mail = support_mail(identifier, sender=sender, subject=subject, body=body)
        self.monitor.ingest(identifier)

    def model_once(self, result=None, error=None):
        self.monitor.stop_event.clear()
        with patch('monitor.service.ModelClassifier') as model, \
                patch.object(self.monitor.stop_event, 'wait', side_effect=lambda *_: self.monitor.stop_event.set()):
            if error:
                model.return_value.classify.side_effect = error
            else:
                model.return_value.classify.return_value = result or negative_model()
            self.monitor._model_loop()
            return model.return_value.classify.call_count

    def dispatch(self):
        self.store.outbox_route(['local-fake'])
        with self.store.db:
            self.store.db.execute('UPDATE outbox SET next_at=0')
        adapter = RecordingAdapter()
        while dispatch_one(self.store, adapter, channel_id='local-fake'):
            pass
        return adapter.sent

    def test_both_senders_power_variants_survive_model_negative_and_notify_once(self):
        cases = [
            ('Power issue', 'We are actively responding to a curtailment request. Capacity optimized workloads may be shed within the next 5-30 minutes.'),
            ('Fleet update', 'TPU racks have lost facility power. Workloads are being shut down.'),
            ('Checkpoint immediately', 'All TPU racks lost facility electricity. Facility engineers are working on utility circuits. Save checkpoints immediately.'),
            ('TPU infrastructure advisory', 'A failure in the electrical supply is taking multiple TPU racks offline.'),
            ('机房更新', '机柜全部掉电，训练会停，恢复时间未知。'),
            ('TPU power outage', 'Google TPU power outage. This is not related to scheduled maintenance.'),
            ('TPU power failure', 'The TPU facility suffered a power failure. Engineers have planned a recovery operation for later tonight.'),
            ('TPU power outage update', 'TPU racks have lost power. A planned software release has been postponed.'),
        ]
        for sender in ALLOWED:
            for index, (subject, body) in enumerate(cases):
                identifier = sender + '-' + str(index)
                with self.subTest(sender=sender, subject=subject):
                    self.ingest(identifier, sender, subject, body)
                    audit = self.store.mail_detail(identifier)
                    self.assertEqual(audit['event']['priority'], 'P0')
                    self.assertEqual(audit['model_status'], 'pending')
        self.assertEqual(self.model_once(), len(cases) * 2)
        self.assertTrue(all(event['priority'] == 'P0' for event in self.store.events()))
        delivered = self.dispatch()
        self.assertEqual(len(delivered), len(cases) * 2)
        self.assertEqual(len({key for key, _ in delivered}), len(delivered))
        self.assertEqual(self.dispatch(), [])

    def test_whitelist_support_title_still_calls_model_ordinary_mail_has_no_alert(self):
        for index, sender in enumerate(ALLOWED):
            identifier = 'ordinary-' + str(index)
            self.ingest(identifier, sender, 'Google Cloud Support - 12345678',
                        'Hello, your quota increase was approved. Regards, Google Cloud Support.')
            self.assertEqual(self.store.mail_detail(identifier)['model_status'], 'pending')
        self.assertEqual(self.model_once(), 2)
        self.assertEqual(self.store.events(), [])
        self.assertEqual(self.store.outbox_counts(), {})
        for index, sender in enumerate(ALLOWED):
            self.ingest('ordinary-' + str(index), sender, 'Google Cloud Support - 12345678',
                        'Hello, your quota increase was approved. Regards, Google Cloud Support.')
        self.assertEqual(self.model_once(), 0)

    def test_opaque_power_support_wording_is_never_cost_skipped(self):
        for index, sender in enumerate(ALLOWED):
            self.ingest('feed-' + str(index), sender, 'Google Cloud Support 76000001: incident update',
                        'The feed serving all accelerator cabinets tripped. All workloads will be taken offline shortly due to a supply deficit.')
            self.assertEqual(self.store.mail_detail('feed-' + str(index))['model_status'], 'pending')
        positive = {**negative_model(), 'is_notice': True, 'priority': 'P0',
                    'category': '突发停电', 'reason': 'Synthetic power event',
                    'power_details': empty_power_details()}
        self.assertEqual(self.model_once(positive), 2)
        self.assertEqual(len(self.dispatch()), 2)

    def test_old_cost_skip_restores_once_only_for_current_allowed_incoming(self):
        for index, sender in enumerate([*ALLOWED, 'other@example.test']):
            message = support_mail('old-support-' + str(index), sender=sender)
            self.store.record(message, None, True, model_skip_reason=SUPPORT_SKIP_REASON)
        self.monitor.recheck_sender_scope()
        self.monitor.recheck_model_filters()
        self.assertEqual(self.store.model_counts(), {'pending': 2, 'skipped': 1})
        self.assertEqual(self.model_once(), 2)
        self.monitor.recheck_model_filters()
        self.assertEqual(self.store.model_counts(), {'done': 2, 'skipped': 1})
        self.assertEqual(self.model_once(), 0)
        self.assertEqual(self.store.events(), [])

    def test_rule_p0_delivers_during_api_failure_then_retry_never_resends(self):
        self.ingest('api-failure', ALLOWED[0], 'Facility update',
                    'TPU racks have lost facility power. Workloads are being shut down.')
        self.assertEqual(self.model_once(error=ApiError(503, 'synthetic_unavailable')), 1)
        self.assertEqual(self.store.model_health()['retrying'], 1)
        self.assertEqual(len(self.dispatch()), 1)
        with self.store.db:
            self.store.db.execute('UPDATE model_jobs SET next_at=0')
        self.assertEqual(self.model_once(), 1)
        self.assertEqual(self.store.model_counts(), {'done': 1})
        self.assertEqual(self.dispatch(), [])

    def test_model_only_positive_creates_alert_and_unknown_negative_is_not_forced(self):
        self.ingest('semantic', ALLOWED[0], 'Heads up',
                    'Take the affected cells offline immediately. Please checkpoint all training jobs.')
        self.assertIsNone(self.store.mail_detail('semantic')['event'])
        self.assertEqual(self.model_once({**negative_model(), 'is_notice': True, 'priority': 'P0',
                                         'category': '突发停电', 'reason': 'Synthetic semantic risk'}), 1)
        self.assertEqual(len(self.dispatch()), 1)
        self.ingest('ordinary', ALLOWED[1], 'Hello', 'Please confirm the next meeting time.')
        self.assertEqual(self.model_once(), 1)
        self.assertIsNone(self.store.mail_detail('ordinary')['event'])
        self.assertEqual(self.dispatch(), [])

    def test_partial_recovery_remains_active_in_rule_and_model(self):
        self.ingest('partial', ALLOWED[0], 'TPU power outage update',
                    'Power has been restored to 2 racks, but 42 TPU racks remain without power. Recovery is being investigated.')
        self.assertEqual(self.store.mail_detail('partial')['event']['status'], 'new')
        with patch('monitor.llm.request_json', return_value={'choices': [{'finish_reason': 'stop',
                    'message': {'content': json.dumps({**negative_model(), 'is_notice': True,
                        'priority': 'P0', 'category': '突发停电', 'reason': 'Synthetic incorrect recovery', 'resolved': True})}}]}):
            from monitor.llm import ModelClassifier
            result = ModelClassifier(self.monitor.model).classify(self.gmail.mail)
        self.assertFalse(result['resolved'])

    def test_cross_zone_partial_restoration_keeps_p0_new_and_notifies(self):
        self.ingest('cross-zone-partial', ALLOWED[0], 'Urgent TPU power issue update',
                    'Power has been restored to asia-northeast1-b. TPU racks in asia-northeast1-c are still offline due to the unplanned power outage.')
        self.assertEqual(self.store.mail_detail('cross-zone-partial')['event']['status'], 'new')
        self.assertEqual(len(self.dispatch()), 1)

    def test_explicit_power_risk_is_p0_and_spoofed_sender_stays_filtered(self):
        self.ingest('planned', ALLOWED[0], 'Scheduled TPU power outage',
                    'The scheduled power interruption for TPU racks will take place next week.')
        self.assertEqual(self.store.mail_detail('planned')['event']['priority'], 'P0')
        self.assertEqual(self.model_once(), 1)
        self.assertEqual(len(self.dispatch()), 1)
        self.ingest('spoof', '"sender-4@example.test" <other@example.test>', 'Power issue',
                    'Google TPU racks are experiencing an unplanned power outage.')
        self.assertFalse(self.store.mail_detail('spoof')['recognition_eligible'])
        self.assertEqual(self.model_once(), 0)
        self.assertEqual(self.dispatch(), [])

    def test_allowlisted_procurement_supply_is_not_physical_power_loss(self):
        self.ingest('procurement', ALLOWED[0], 'TPU hardware procurement update',
                    'We lost supply of replacement TPU boards because the vendor discontinued this component. Existing capacity and facility power are unaffected.')
        self.assertIsNone(self.store.mail_detail('procurement')['event'])
        self.assertEqual(self.model_once(), 1)
        self.assertEqual(self.dispatch(), [])


if __name__ == '__main__':
    unittest.main()
