"""Explicit sender scope routing and health; synthetic data/requests only."""
import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import monitor_health
from monitor.classifier import Classifier
from monitor.http_client import ApiError
from monitor.model_filter import SUPPORT_SKIP_REASON
from monitor.sender_filter import SENDER_SKIP_REASON
from monitor.service import Monitor
from monitor.store import Store, now
from tests.test_support_model_pipeline import FakeGmail, negative_model, support_mail


ALLOWED = ['sender-4@example.test', 'sender-3@example.test']


def mail(identifier='power', sender='sender-4@example.test'):
    return support_mail(identifier, sender=sender, subject='Urgent power issue',
                        body='Google TPU infrastructure has an unplanned power outage. '
                        'All capacity optimized workloads may be shed within 5-30 minutes.')


class SenderScopePipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'state.sqlite3'
        self.store = Store(self.path)
        self.gmail = FakeGmail(mail())
        self.monitor = Monitor(Path(self.temp.name), self.store, self.gmail)
        self.monitor.model.update(enabled=True, api_key='synthetic')
        self.monitor.config.update(sender_filter_enabled=True, allowed_senders=list(ALLOWED))

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def run_worker_once(self):
        with patch.object(self.monitor.stop_event, 'wait', side_effect=lambda *_: self.monitor.stop_event.set()):
            self.monitor._model_loop()

    def test_other_sender_power_mail_is_cached_without_alert_model_or_customer_queue(self):
        self.gmail.mail = mail(sender='other@example.test')
        with patch('monitor.service.ModelClassifier') as model:
            self.monitor.ingest('power')
            self.run_worker_once()
        model.assert_not_called()
        audit = self.store.mail_detail('power')
        self.assertTrue(audit['monitor_eligible'])
        self.assertFalse(audit['recognition_eligible'])
        self.assertEqual(audit['scope_skip_reason'], SENDER_SKIP_REASON)
        self.assertEqual(audit['model_skip_reason'], SENDER_SKIP_REASON)
        self.assertEqual(audit['model_status'], 'skipped')
        self.assertIn('unplanned power outage', audit['body'])
        self.assertEqual(self.store.mail_counts()['total'], 1)
        self.assertEqual(self.store.mail_counts()['recognition_eligible'], 0)
        self.assertEqual(self.store.mail_counts()['scope_filtered'], 1)
        self.assertEqual(self.store.events(), [])
        self.assertEqual(self.store.outbox_counts(), {})

    def test_both_allowed_senders_generate_automatic_p0_and_retained_fields(self):
        for index, sender in enumerate(('Synthetic TAM <sender-4@example.test>', 'Synthetic Forwarder <sender-3@example.test>')):
            self.gmail.mail = mail(str(index), sender)
            self.monitor.ingest(str(index))
            audit = self.store.mail_detail(str(index))
            self.assertTrue(audit['recognition_eligible'])
            self.assertEqual(audit['event']['priority'], 'P0')
            self.assertEqual(audit['model_status'], 'pending')
        self.assertEqual(self.store.outbox_counts(), {'pending': 2})
        self.assertEqual(self.store.mail_counts()['recognition_eligible'], 2)
        self.assertEqual(self.store.mail_counts()['scope_filtered'], 0)

    def test_display_name_cannot_impersonate_an_allowed_sender(self):
        self.gmail.mail = mail(sender='"sender-4@example.test" <other@example.test>')
        self.monitor.ingest('power')
        self.assertEqual(self.store.events(), [])
        self.assertEqual(self.store.model_counts(), {'skipped': 1})

    def test_excluded_failure_is_audited_and_becomes_healthy_without_fake_success(self):
        failure = support_mail('old-failure', sender='Support <sender-7@example.test>', subject='Web Form Submission')
        self.store.record(failure, None, True)
        with self.store.db:
            self.store.db.execute("UPDATE model_jobs SET status='failed',attempts=3,error='network_error' WHERE id='old-failure'")
        self.monitor.model_error = 'network_error'
        self.monitor.last_check = now()
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)['status'], 'error')
        with patch('monitor.service.ModelClassifier') as model:
            self.monitor.recheck_sender_scope()
        model.assert_not_called()
        audit = self.store.mail_detail('old-failure')
        self.assertEqual((audit['model_status'], audit['model_attempts'], audit['model_error']), ('skipped', 3, 'network_error'))
        self.assertIsNone(audit['model_result'])
        self.assertEqual(self.store.model_counts(), {'skipped': 1})
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)['status'], 'healthy')
        self.store.retry_models()
        self.assertIsNone(self.store.model_job())

    def test_allowed_sender_actual_model_failure_stays_red(self):
        self.gmail.mail = mail()
        self.monitor.ingest('power')
        self.monitor.last_check = now()
        with patch('monitor.service.ModelClassifier') as model:
            model.return_value.classify.side_effect = ApiError(0, 'network_error')
            self.run_worker_once()
        model.return_value.classify.assert_called_once()
        self.monitor.recheck_sender_scope()
        self.assertEqual(self.store.model_counts(), {'pending': 1})
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)['status'], 'error')
        self.assertEqual(self.store.model_health()['retrying'], 1)

    def test_expanding_scope_restores_unprocessed_only_and_keeps_failed_history(self):
        self.gmail.mail = mail('new-filtered', 'other@example.test')
        self.monitor.ingest('new-filtered')
        failed = support_mail('old-failure', sender='other@example.test', subject='Web Form Submission')
        self.store.record(failed, None, True)
        with self.store.db:
            self.store.db.execute("UPDATE model_jobs SET status='failed',attempts=3,error='network_error' WHERE id='old-failure'")
        self.monitor.recheck_sender_scope()
        self.monitor.save_settings({'allowed_senders': ALLOWED + ['other@example.test']})
        self.assertEqual(self.store.mail_detail('new-filtered')['model_status'], 'pending')
        self.assertEqual(self.store.mail_detail('new-filtered')['event']['priority'], 'P0')
        audit = self.store.mail_detail('old-failure')
        self.assertEqual((audit['model_status'], audit['model_attempts'], audit['model_error']), ('failed', 3, 'network_error'))
        self.assertFalse(audit['scope_skip_reason'])

    def test_completed_model_results_and_sent_receipts_survive_scope_changes(self):
        complete = mail('done', 'other@example.test')
        self.store.record(complete, Classifier().classify(complete), True)
        self.store.model_finish(self.store.model_job(), negative_model())
        event = self.store.outbox_job()
        self.store.outbox_finish(event['key'], {'accepted': True})
        before_job = dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='done'").fetchone())
        before_result = self.store.mail_detail('done')['model_result']
        before_outbox = [dict(row) for row in self.store.db.execute('SELECT * FROM outbox')]
        self.monitor.recheck_sender_scope()
        self.monitor.config['sender_filter_enabled'] = False
        self.monitor.recheck_sender_scope()
        self.assertEqual(dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='done'").fetchone()), before_job)
        self.assertEqual(self.store.mail_detail('done')['model_result'], before_result)
        self.assertEqual([dict(row) for row in self.store.db.execute('SELECT * FROM outbox')], before_outbox)

    def test_old_unsent_alert_and_cache_rule_upgrades_do_not_bypass_scope(self):
        outside = mail(sender='other@example.test')
        self.store.record(outside, Classifier().classify(outside), True)
        self.monitor.recheck_sender_scope()
        self.monitor.recheck_cached_rules()
        self.assertEqual(self.store.model_counts(), {'skipped': 1})
        self.assertEqual(self.store.outbox_counts(), {'cancelled': 1})
        self.assertIsNone(self.store.outbox_job())
        self.assertEqual(self.store.outbox_route(['synthetic-channel']), 0)
        self.assertEqual(len(self.store.events()), 1)  # Historical event remains.

    def test_worker_skips_legacy_outside_job_before_api_even_with_old_rule_event(self):
        outside = mail(sender='other@example.test')
        self.store.record(outside, Classifier().classify(outside), True)
        with patch('monitor.service.ModelClassifier') as model:
            self.run_worker_once()
        model.assert_not_called()
        self.assertEqual(self.store.model_counts(), {'skipped': 1})
        self.assertEqual(self.store.outbox_counts(), {'cancelled': 1})
        self.assertFalse(self.store.mail_detail('power')['recognition_eligible'])

    def test_scope_saved_during_api_prevents_late_result_or_failure_from_reactivating(self):
        for fails in (False, True):
            with self.subTest(fails=fails):
                identifier = 'late-' + str(fails)
                incoming = support_mail(identifier, sender='sender-4@example.test', subject='Fleet interruption', body='Workers may become unavailable.')
                self.monitor.config.update(sender_filter_enabled=False, allowed_senders=list(ALLOWED))
                self.store.record(incoming, None, True)
                self.monitor.stop_event.clear()
                def finish(*_):
                    self.monitor.save_settings({'sender_filter_enabled': True, 'allowed_senders': ['sender-3@example.test']})
                    if fails:
                        raise ApiError(0, 'network_error')
                    return {**negative_model(), 'is_notice': True, 'priority': 'P0'}
                with patch('monitor.service.ModelClassifier') as model:
                    model.return_value.classify.side_effect = finish
                    self.run_worker_once()
                audit = self.store.mail_detail(identifier)
                self.assertEqual(audit['model_status'], 'skipped')
                self.assertIsNone(audit['model_result'])
                self.assertIsNone(audit['event'])
                self.assertEqual(self.store.model_health()['failed'], 0)

    def test_allowlisted_support_model_job_survives_scope_change_without_cost_skip(self):
        self.gmail.mail = support_mail('support', sender='sender-4@example.test')
        self.monitor.ingest('support')
        before = dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='support'").fetchone())
        self.monitor.config['allowed_senders'] = ['sender-3@example.test']
        self.monitor.recheck_sender_scope()
        self.monitor.config['sender_filter_enabled'] = False
        self.monitor.recheck_sender_scope()
        restored = dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='support'").fetchone())
        for field in ('id', 'status', 'priority', 'attempts', 'created_at', 'next_at', 'error'):
            self.assertEqual(restored[field], before[field])
        self.assertEqual(self.store.model_counts(), {'pending': 1})

    def test_duplicate_from_headers_do_not_pass_the_allowlist(self):
        content = (b'From: sender-4@example.test\r\nFrom: other@example.test\r\n'
                   b'Subject: Urgent power issue\r\nContent-Type: text/plain\r\n\r\nGoogle TPU power outage.')
        payload = {'id': 'duplicate-from', 'raw': base64.urlsafe_b64encode(content).decode(),
                   'internalDate': '1790900000000', 'labelIds': ['INBOX']}
        with patch.object(self.gmail, 'message', return_value=payload):
            self.monitor.ingest('duplicate-from')
        self.assertEqual(self.store.model_counts(), {'skipped': 1})
        self.assertEqual(self.store.events(), [])

    def test_expanding_scope_restores_only_never_submitted_cancelled_notices(self):
        outside = mail(sender='other@example.test')
        self.store.record(outside, Classifier().classify(outside), False)
        self.monitor.recheck_sender_scope()
        self.assertIsNone(self.store.outbox_job())
        self.monitor.save_settings({'allowed_senders': ALLOWED + ['other@example.test']})
        self.assertEqual(self.store.outbox_counts(), {'pending': 1})
        self.assertIsNotNone(self.store.outbox_job())

    def test_support_job_retired_after_worker_snapshot_never_makes_a_model_request(self):
        incoming = support_mail('support', sender='sender-4@example.test')
        self.store.record(incoming, None, True)
        original_lookup = self.store.model_message
        def snapshot_then_retire(job):
            message = original_lookup(job)
            self.store.skip_model_job(job, SUPPORT_SKIP_REASON)
            return message
        with patch('monitor.service.ModelClassifier') as model, \
             patch.object(self.store, 'model_message', side_effect=snapshot_then_retire):
            self.run_worker_once()
        model.assert_not_called()
        self.assertEqual(self.store.model_counts(), {'skipped': 1})

    def test_restart_and_label_refresh_keep_sender_filter_without_body_or_model_reread(self):
        self.gmail.mail = mail(sender='other@example.test')
        self.monitor.ingest('power')
        self.monitor.save_settings({'sender_filter_enabled': True, 'allowed_senders': ALLOWED})
        self.store.db.close()
        self.store = Store(self.path)
        self.monitor = Monitor(Path(self.temp.name), self.store, self.gmail)
        self.monitor.recheck_sender_scope()
        self.monitor.ingest('power', refresh_labels=True)
        self.assertEqual(self.gmail.body_reads, 1)
        self.assertEqual(self.store.model_counts(), {'skipped': 1})
        self.assertFalse(self.store.mail_detail('power')['recognition_eligible'])


if __name__ == '__main__':
    unittest.main()
