"""Long-lived recovery regressions using temporary databases and fake I/O only."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import monitor_health
from monitor.classifier import Classifier
from monitor.http_client import ApiError
from monitor.notifications import dispatch_one
from monitor.sender_filter import SENDER_SKIP_REASON
from monitor.service import Monitor
from monitor.store import Store, now
from tests.test_live_monitor import IndependentFakeGmail
from tests.test_support_model_pipeline import negative_model, support_mail


class Adapter:
    def __init__(self, fail=False):
        self.fail, self.sent = fail, []

    def send(self, payload, *, idempotency_key):
        self.sent.append((idempotency_key, payload))
        if self.fail:
            raise ApiError(503, 'synthetic_unavailable')
        return {'http_status': 200, 'provider_accepted': True, 'customer_acknowledged': False}


class DurableRetryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.path = self.directory / 'state.sqlite3'
        self.store = Store(self.path, notification_priorities=('P0',))
        self.gmail = IndependentFakeGmail()
        self.monitor = Monitor(self.directory, self.store, self.gmail)
        self.monitor.last_check = now()

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def due(self, table, identifier):
        row = self.store.db.execute(f'SELECT next_at,created_at FROM {table} WHERE id=?', (identifier,)).fetchone()
        return max(row['next_at'], row['created_at']) + 1

    def run_model_once(self):
        self.monitor.stop_event.clear()
        with patch.object(self.monitor.stop_event, 'wait', side_effect=lambda *_: self.monitor.stop_event.set()):
            self.monitor._model_loop()

    def test_live_p0_recovers_after_three_body_failures_without_new_history_or_full_scan(self):
        self.store.set('history_id', '100')
        self.store.set('full_sync_complete', '1')
        self.gmail.add('live-p0', history=True)
        self.monitor.live_sync()
        self.gmail.body_errors['live-p0'] = ApiError(503, 'synthetic_unavailable')
        for _ in range(3):
            with patch('monitor.store.time.time', return_value=self.due('gmail_tasks', 'live-p0')):
                self.assertTrue(self.monitor.process_gmail_one())
        self.assertEqual(self.store.gmail_health()['live_failed'], 1)
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)['status'], 'error')
        self.assertEqual(self.store.events(), [])
        del self.gmail.body_errors['live-p0']
        self.monitor.live_sync()  # The discovery cursor has already acknowledged this ID.
        self.assertEqual(self.store.get('history_id'), '101')
        self.assertFalse(self.monitor.process_gmail_one())  # Retrying is still rate limited.
        with patch('monitor.store.time.time', return_value=self.due('gmail_tasks', 'live-p0')):
            self.assertTrue(self.monitor.process_gmail_one())
        self.assertEqual(self.store.events()[0]['priority'], 'P0')
        self.assertEqual(self.store.outbox_counts(), {'pending': 1})
        self.assertEqual(self.store.gmail_health()['worker_error'], '')
        self.assertEqual(self.monitor.config['full_reconcile_hours'], 0)
        self.assertFalse(any(route == '/messages' for route, _ in self.gmail.calls))

    def test_failed_body_error_and_attempts_stay_visible_during_retry_until_success(self):
        self.gmail.add('retrying')
        self.store.gmail_enqueue('retrying')
        with self.store.db:
            self.store.db.execute("UPDATE gmail_tasks SET status='failed',attempts=3,error='synthetic HTTP 503',next_at=0")
        task = self.store.gmail_claim()
        self.assertEqual(task['attempts'], 3)
        self.assertEqual(task['error'], 'synthetic HTTP 503')
        self.assertEqual(self.store.gmail_health()['live_retrying'], 1)
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)['status'], 'error')
        self.monitor.ingest(task['id'])
        self.store.gmail_finish(task)
        self.assertEqual(self.store.gmail_health()['retrying'], 0)
        self.assertEqual(self.store.gmail_health()['worker_error'], '')

    def test_new_live_body_precedes_due_failed_body_without_resetting_old_failure(self):
        self.store.gmail_enqueue('old', priority=0)
        with self.store.db:
            self.store.db.execute("UPDATE gmail_tasks SET status='failed',attempts=8,error='synthetic failure',next_at=0 WHERE id='old'")
        self.store.gmail_enqueue('fresh', priority=0)
        fresh = self.store.gmail_claim()
        self.assertEqual(fresh['id'], 'fresh')
        self.store.gmail_finish(fresh)
        old = self.store.gmail_claim()
        self.assertEqual((old['id'], old['attempts'], old['error']), ('old', 8, 'synthetic failure'))

    def test_failed_body_survives_restart_and_large_attempt_counter_has_bounded_delay(self):
        self.store.gmail_enqueue('old')
        with self.store.db:
            self.store.db.execute("UPDATE gmail_tasks SET status='failed',attempts=100000,error='synthetic failure',next_at=1234")
        self.store.db.close()
        self.store = Store(self.path, notification_priorities=('P0',))
        with patch('monitor.store.time.time', return_value=1233):
            self.assertIsNone(self.store.gmail_claim())
        with patch('monitor.store.time.time', return_value=1235):
            job = self.store.gmail_claim()
            self.store.gmail_failure(job, 'synthetic failure')
        row = dict(self.store.db.execute('SELECT * FROM gmail_tasks').fetchone())
        self.assertEqual((row['status'], row['attempts'], row['next_at']), ('failed', 100001, 1535))

    def test_duplicate_history_and_inventory_enqueue_preserve_failed_retry_deadline(self):
        self.store.gmail_enqueue('old', priority=10)
        with self.store.db:
            self.store.db.execute("UPDATE gmail_tasks SET status='failed',attempts=8,error='synthetic failure',next_at=9999999999 WHERE id='old'")
        original = dict(self.store.db.execute("SELECT * FROM gmail_tasks WHERE id='old'").fetchone())
        self.store.gmail_enqueue('old', refresh_labels=True, priority=0)
        self.store.gmail_enqueue('old', refresh_labels=True, priority=10)
        updated = dict(self.store.db.execute("SELECT * FROM gmail_tasks WHERE id='old'").fetchone())
        for key in ('status', 'attempts', 'error', 'next_at', 'created_at'):
            self.assertEqual(updated[key], original[key], key)
        self.assertEqual(updated['priority'], 0)
        self.assertTrue(updated['refresh_labels'])
        self.assertIsNone(self.store.gmail_claim())

    def test_model_only_p0_recovers_automatically_after_three_api_failures(self):
        incoming = support_mail('semantic-p0', sender='oncall@example.test', subject='Checkpoint immediately',
                                body='The accelerator fleet will be de-energized shortly.')
        self.assertIsNone(Classifier().classify(incoming))
        self.monitor.config.update(sender_filter_enabled=True, allowed_senders=['oncall@example.test'])
        self.monitor.model.update(enabled=True, api_key='synthetic')
        self.store.record(incoming, None, model_enabled=True)
        with patch('monitor.service.ModelClassifier') as model:
            model.return_value.classify.side_effect = ApiError(503, 'synthetic_unavailable')
            for _ in range(3):
                with patch('monitor.store.time.time', return_value=self.due('model_jobs', 'semantic-p0')):
                    self.run_model_once()
            self.assertEqual(model.return_value.classify.call_count, 3)
        audit = self.store.mail_detail('semantic-p0')
        self.assertEqual((audit['model_status'], audit['model_attempts']), ('failed', 3))
        self.assertTrue(audit['model_error'])
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)['status'], 'error')
        self.assertIsNone(self.store.model_job())
        result = {**negative_model(), 'is_notice': True, 'priority': 'P0', 'category': '突发停电'}
        with patch('monitor.service.ModelClassifier') as model:
            model.return_value.classify.return_value = result
            with patch('monitor.store.time.time', return_value=self.due('model_jobs', 'semantic-p0')):
                self.run_model_once()
        self.assertEqual(self.store.model_counts(), {'done': 1})
        self.assertEqual(self.store.model_health()['worker_error'], '')
        self.assertEqual(self.store.events()[0]['priority'], 'P0')
        self.assertEqual(self.store.outbox_counts(), {'pending': 1})
        self.assertEqual(self.store.mail_detail('semantic-p0')['model_attempts'], 3)

    def test_new_live_model_precedes_due_failed_p0_model_and_historical_new_mail(self):
        old = support_mail('old', subject='Power issue', body='Google TPU power loss')
        self.store.record(old, Classifier().classify(old), True, model_source_priority=0)
        with self.store.db:
            self.store.db.execute("UPDATE model_jobs SET status='failed',attempts=4,error='synthetic failure',next_at=0 WHERE id='old'")
        for identifier, source in [('history', 10), ('fresh', 0)]:
            self.store.record(support_mail(identifier), None, True, model_source_priority=source)
        selected = self.store.model_job()
        self.assertEqual(selected['id'], 'fresh')
        self.store.model_finish(selected, negative_model())
        self.assertEqual(self.store.model_job()['id'], 'old')
        self.assertEqual(self.store.mail_detail('old')['model_attempts'], 4)

    def test_model_retries_never_resume_done_skipped_or_currently_filtered_jobs(self):
        for identifier in ('done', 'skipped', 'outside'):
            self.store.record(support_mail(identifier), None, True)
        done = dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='done'").fetchone())
        self.store.model_finish(done, negative_model())
        skipped = dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='skipped'").fetchone())
        self.store.skip_model_job(skipped, 'synthetic support filter')
        self.store.set_sender_scope(support_mail('outside'), SENDER_SKIP_REASON)
        self.assertIsNone(self.store.model_job())
        self.assertEqual(self.store.model_counts(), {'done': 1, 'skipped': 2})

    def test_failed_model_very_large_attempt_counter_has_bounded_delay(self):
        self.store.record(support_mail('old'), None, True)
        with self.store.db:
            self.store.db.execute("UPDATE model_jobs SET status='failed',attempts=100000,error='synthetic failure',next_at=0")
        with patch('monitor.store.time.time', return_value=2000):
            job = self.store.model_job()
            self.store.model_failure(job, 'synthetic failure')
        row = dict(self.store.db.execute('SELECT * FROM model_jobs').fetchone())
        self.assertEqual((row['status'], row['attempts'], row['next_at']), ('failed', 100001, 2300))

    def test_manual_model_retry_stays_red_until_worker_really_succeeds(self):
        incoming = support_mail('retry-now', subject='Checkpoint immediately', body='The accelerator fleet will be de-energized shortly.')
        self.store.record(incoming, None, True)
        self.monitor.model.update(enabled=True, api_key='synthetic')
        with self.store.db:
            self.store.db.execute("UPDATE model_jobs SET status='failed',attempts=3,error='synthetic HTTP 503',next_at=9999999999")
        self.store.retry_models()
        row = dict(self.store.db.execute('SELECT * FROM model_jobs').fetchone())
        self.assertEqual((row['status'], row['attempts'], row['error'], row['next_at']), ('failed', 3, 'synthetic HTTP 503', 0))
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)['status'], 'error')
        with patch('monitor.service.ModelClassifier') as model:
            model.return_value.classify.return_value = negative_model()
            self.run_model_once()
        model.return_value.classify.assert_called_once()
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)['status'], 'healthy')
        self.assertEqual(self.store.mail_detail('retry-now')['model_attempts'], 3)

    def test_model_finish_uses_cached_tail_facts_and_body_after_16k_queue_limit(self):
        tail = '\nGoogle TPU facility has an unplanned power outage.\nStart time: 2026-10-06 22:05 JST\nAffected racks: 4\nAffected instances: 32\n'
        incoming = support_mail('tail', subject='Fleet interruption', body='Synthetic support update.\n' + 'x' * 17000 + tail)
        self.store.record(incoming, None, True)
        job = self.store.model_job()
        self.assertIn('Affected racks', json.loads(job['message'])['body'])
        self.store.model_finish(job, {**negative_model(), 'is_notice': True, 'priority': 'P0', 'category': '突发停电'})
        event = self.store.events()[0]
        self.assertEqual(event['body'], incoming['body'])
        self.assertEqual(event['power_details']['affected_racks'], 4)
        self.assertEqual(event['power_details']['affected_instances'], 32)
        self.assertEqual(event['power_details']['start_time'], '2026-10-06T22:05:00+09:00')

    def queue_outbox(self):
        incoming = support_mail('power', sender='other@example.test', subject='Power issue', body='Google TPU power loss')
        self.store.record(incoming, Classifier().classify(incoming))
        self.store.outbox_route(['customer'])
        return incoming

    def filter_sender(self):
        self.monitor.save_settings({'sender_filter_enabled': True, 'allowed_senders': ['oncall@example.test']})

    def allow_sender(self):
        self.monitor.save_settings({'allowed_senders': ['oncall@example.test', 'other@example.test']})

    def test_temporary_scope_resumes_failed_delivery_same_payload_key_and_failure_history(self):
        self.queue_outbox()
        dispatch_one(self.store, Adapter(fail=True), channel_id='customer')
        original = dict(self.store.db.execute("SELECT * FROM outbox WHERE channel_id='customer'").fetchone())
        self.filter_sender()
        filtered = dict(self.store.db.execute("SELECT * FROM outbox WHERE channel_id='customer'").fetchone())
        self.assertEqual(filtered['scope_cancel_reason'], SENDER_SKIP_REASON)
        self.assertEqual(filtered['error'], original['error'])
        self.assertEqual(filtered['status'], 'cancelled')
        self.allow_sender()
        restored = dict(self.store.db.execute("SELECT * FROM outbox WHERE channel_id='customer'").fetchone())
        self.assertEqual(restored['status'], 'pending')
        for key in ('key', 'payload', 'attempts', 'error', 'frozen', 'next_at', 'created_at'):
            self.assertEqual(restored[key], original[key], key)
        self.assertEqual(restored['scope_cancel_reason'], '')
        adapter = Adapter()
        with patch('monitor.store.time.time', return_value=restored['next_at'] + 1):
            dispatch_one(self.store, adapter, channel_id='customer')
        self.assertEqual(adapter.sent[0], (original['key'], json.loads(original['payload'])))
        self.assertEqual(self.store.outbox_counts(), {'delivered': 1})

    def test_receipts_and_deleted_channels_never_resume_on_scope_expansion(self):
        self.queue_outbox()
        dispatch_one(self.store, Adapter(), channel_id='customer')
        original = dict(self.store.db.execute("SELECT * FROM outbox WHERE channel_id='customer'").fetchone())
        self.filter_sender()
        self.allow_sender()
        self.assertEqual(dict(self.store.db.execute("SELECT * FROM outbox WHERE channel_id='customer'").fetchone()), original)
        self.store.record(support_mail('unsent', sender='other@example.test', subject='Power issue', body='Google TPU power loss'),
                          Classifier().classify(support_mail('unsent', subject='Power issue', body='Google TPU power loss')))
        self.store.outbox_route(['customer'])
        self.filter_sender()
        self.assertEqual(self.store.outbox_cancel_channel('customer'), 1)
        self.allow_sender()
        row = dict(self.store.db.execute("SELECT * FROM outbox WHERE event_id='unsent' AND channel_id='customer'").fetchone())
        self.assertEqual(row['status'], 'cancelled')
        self.assertEqual(row['scope_cancel_reason'], '')
        self.assertIsNone(self.store.outbox_job('customer'))

    def test_human_exclusion_wins_over_temporary_sender_scope_restore(self):
        self.queue_outbox()
        self.filter_sender()
        self.store.update_status('power', 'excluded', 'Synthetic human rejection')
        self.allow_sender()
        row = dict(self.store.db.execute("SELECT * FROM outbox WHERE channel_id='customer'").fetchone())
        self.assertEqual(row['status'], 'cancelled')
        self.assertEqual(row['scope_cancel_reason'], '')
        self.assertEqual(row['error'], '人工排除误报')
        adapter = Adapter()
        self.assertFalse(dispatch_one(self.store, adapter, channel_id='customer'))
        self.assertEqual(adapter.sent, [])
        self.assertEqual(self.store.events(), [])

    def test_legacy_scope_marker_cannot_restore_or_claim_an_excluded_event(self):
        self.queue_outbox()
        self.filter_sender()
        # Reproduce an excluded event left with a scope marker by older code.
        with self.store.db:
            self.store.db.execute("UPDATE events SET status='excluded' WHERE id='power'")
        self.allow_sender()
        self.assertEqual(self.store.outbox_counts('customer'), {'cancelled': 1})
        with self.store.db:
            self.store.db.execute("UPDATE outbox SET status='pending' WHERE channel_id='customer'")
        self.assertIsNone(self.store.outbox_job('customer'))

    def test_legacy_excluded_source_cannot_fan_out_to_new_channels(self):
        incoming = support_mail('excluded-source', sender='other@example.test',
                                subject='Power issue', body='Google TPU power loss')
        self.store.record(incoming, Classifier().classify(incoming))
        with self.store.db:
            self.store.db.execute("UPDATE events SET status='excluded' WHERE id='excluded-source'")
        self.assertEqual(self.store.outbox_route(['customer']), 0)
        self.assertIsNone(self.store.outbox_job('customer'))


if __name__ == '__main__':
    unittest.main()
