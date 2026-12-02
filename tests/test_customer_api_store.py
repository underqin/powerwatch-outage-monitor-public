"""Isolated pull-feed regressions: no private data, model calls, or bot traffic."""

import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from monitor.store import Store, MODEL_EXTRACTION_WAIT_SECONDS
from tests.test_notice_pipeline import mail, rule, model, details
from tests.legacy_records import seed_legacy_notice


def project(event):
    facts = event['power_details']
    return {'id': 'pw_' + event['id'], 'priority': 'P0',
            'start_time': facts.get('start_time'), 'zones': list(facts.get('zones', []))}


class CustomerApiStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'state.sqlite3'
        self.store = Store(self.path)

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def add(self, identifier='m1', power=None, models=False, **message_options):
        self.store.record({**mail(identifier), **message_options}, rule(power), model_enabled=models)

    def publish(self):
        return self.store.publish_customer_alerts(project)

    def snapshot_tables(self):
        return {name: [dict(row) for row in self.store.db.execute('SELECT * FROM ' + name + ' ORDER BY 1')]
                for name in ('outbox', 'model_jobs', 'mails', 'events', 'seen')}

    def test_only_present_eligible_in_scope_real_p0_is_published(self):
        self.add('good')
        seed_legacy_notice(self.store, mail('planned'), 'P1')
        seed_legacy_notice(self.store, mail('maintenance'), 'P2')
        self.add('demo', demo=True)
        self.add('removed')
        self.store.mark_mail_deleted('removed')
        self.add('draft')
        self.store.update_mail_labels('draft', ['DRAFT'])
        self.add('outside')
        self.add('excluded')
        self.store.update_status('excluded', 'excluded')
        self.add('legacy')
        with self.store.db:
            self.store.db.execute("UPDATE mails SET scope_skip_reason='sender-filter' WHERE id='outside'")
            self.store.db.execute("DELETE FROM mails WHERE id='legacy'")
        self.assertEqual(self.publish(), 1)
        self.assertEqual([entry['payload']['id'] for entry in self.store.customer_alerts()['items']], ['pw_good'])

    def test_empty_feed_has_persistent_epoch_and_zero_watermark(self):
        first = self.store.customer_alert_stream()
        self.assertEqual(first['high_water'], 0)
        self.assertEqual(len(first['epoch']), 32)
        self.assertEqual(self.store.customer_alerts(), {**first, 'items': [], 'next_sequence': 0, 'has_more': False})
        self.store.db.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.customer_alert_stream(), first)

    def test_publish_is_idempotent_and_leaves_push_model_and_mail_records_untouched(self):
        self.add(models=True)
        with self.store.db:
            self.store.db.execute("UPDATE model_jobs SET status='done' WHERE id='m1'")
        before = self.snapshot_tables()
        self.assertEqual(self.publish(), 1)
        self.assertEqual(self.publish(), 0)
        self.assertEqual(self.snapshot_tables(), before)
        self.assertEqual(self.store.customer_alert_stream()['high_water'], 1)

    def test_pending_initial_model_attempt_blocks_for_at_most_30_seconds(self):
        with patch('monitor.store.time.time', return_value=1000):
            self.add(models=True)
            self.assertEqual(self.publish(), 0)
        self.assertEqual(MODEL_EXTRACTION_WAIT_SECONDS, 30)
        with patch('monitor.store.time.time', return_value=1029.9):
            self.assertEqual(self.publish(), 0)
        with patch('monitor.store.time.time', return_value=1030):
            self.assertEqual(self.publish(), 1)
        self.assertEqual(self.store.model_job_status('m1'), 'pending')

    def test_first_model_failure_releases_publication_without_waiting_for_30_seconds(self):
        with patch('monitor.store.time.time', return_value=1000):
            self.add(models=True)
            self.assertEqual(self.publish(), 0)
            self.store.model_failure(self.store.model_job(), 'Synthetic initial model timeout')
            self.assertEqual(self.publish(), 1)

    def test_disabled_model_releases_publication_with_cached_source_facts(self):
        self.add(models=True)
        self.assertEqual(self.publish(), 0)
        self.store.model_wait_enabled = False
        self.assertEqual(self.publish(), 1)

    def test_done_and_failed_extraction_publish_immediately_without_waiting(self):
        for status in ('done', 'failed'):
            with self.subTest(status=status), patch('monitor.store.time.time', return_value=1000):
                self.add(status, models=True)
                with self.store.db:
                    self.store.db.execute('UPDATE model_jobs SET status=? WHERE id=?', (status, status))
                self.assertEqual(self.publish(), 1)
        self.assertEqual(self.store.customer_alert_stream()['high_water'], 2)

    def test_completed_model_fields_are_available_before_snapshot_freezes(self):
        self.add(models=True)
        self.assertEqual(self.publish(), 0)
        self.store.model_finish(self.store.model_job(), model(details(zones=['us-west8-a'])))
        self.assertEqual(self.publish(), 1)
        self.assertEqual(self.store.customer_alert('pw_m1')['payload']['zones'], ['us-west8-a'])

    def test_late_model_only_p0_gets_new_sequence_after_polling_watermark(self):
        self.store.record({**mail('older'), 'received_at': '2020-01-01T00:00:00+00:00'}, None, model_enabled=True)
        self.add('newer')
        self.assertEqual(self.publish(), 1)
        baseline = self.store.customer_alert_stream()['high_water']
        self.store.model_finish(self.store.model_job(), model())
        self.assertEqual(self.publish(), 1)
        page = self.store.customer_alerts(baseline)
        self.assertEqual([entry['payload']['id'] for entry in page['items']], ['pw_older'])
        self.assertGreater(page['next_sequence'], baseline)

    def test_snapshot_stays_immutable_after_model_updates_and_restart(self):
        self.add(models=True)
        job = self.store.model_job()
        self.store.model_failure(job, 'Synthetic initial model timeout')
        self.assertEqual(self.publish(), 1)
        original = self.store.customer_alert('pw_m1')
        self.store.model_finish(job, model(details(zones=['us-west8-a'])))
        self.assertEqual(self.publish(), 0)
        self.assertEqual(self.store.customer_alert('pw_m1'), original)
        stream = self.store.customer_alert_stream()
        self.store.db.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.customer_alert('pw_m1'), original)
        self.assertEqual(self.store.customer_alert_stream(), stream)
        self.assertEqual(self.publish(), 0)

    def test_returned_and_projected_dict_mutation_cannot_change_stored_payload(self):
        self.add()
        projected = project({**dict(self.store.db.execute('SELECT * FROM events').fetchone()), 'power_details': {}})
        self.store.publish_customer_alerts(lambda event: projected)
        projected['zones'].append('do-not-save')
        first = self.store.customer_alert('pw_m1')
        first['payload']['zones'].append('client-change')
        self.assertEqual(self.store.customer_alert('pw_m1')['payload']['zones'], [])

    def test_hidden_records_advance_page_cursor_and_do_not_block_next_visible_event(self):
        for identifier in ('a', 'b', 'c'):
            self.add(identifier)
        self.assertEqual(self.publish(), 3)
        self.store.update_status('a', 'excluded')
        self.store.mark_mail_deleted('b')
        page = self.store.customer_alerts(limit=2)
        self.assertEqual(page['items'], [])
        self.assertEqual(page['next_sequence'], 2)
        self.assertTrue(page['has_more'])
        next_page = self.store.customer_alerts(page['next_sequence'], 2)
        self.assertEqual([entry['payload']['id'] for entry in next_page['items']], ['pw_c'])
        self.assertFalse(next_page['has_more'])
        self.assertIsNone(self.store.customer_alert('pw_a'))
        self.assertIsNone(self.store.customer_alert('pw_b'))

    def test_source_scope_change_hides_existing_snapshot_without_deleting_or_duplicate_publish(self):
        self.add()
        self.publish()
        first = self.store.customer_alert('pw_m1')
        with self.store.db:
            self.store.db.execute("UPDATE mails SET scope_skip_reason='outside' WHERE id='m1'")
        self.assertIsNone(self.store.customer_alert('pw_m1'))
        self.assertEqual(self.store.customer_alerts()['items'], [])
        with self.store.db:
            self.store.db.execute("UPDATE mails SET scope_skip_reason='' WHERE id='m1'")
        self.assertEqual(self.publish(), 0)
        self.assertEqual(self.store.customer_alert('pw_m1'), first)

    def test_deleted_event_row_does_not_leak_or_stall_its_previous_snapshot(self):
        self.add()
        self.publish()
        with self.store.db:
            self.store.db.execute("DELETE FROM events WHERE id='m1'")
        self.assertIsNone(self.store.customer_alert('pw_m1'))
        page = self.store.customer_alerts()
        self.assertEqual(page['items'], [])
        self.assertEqual(page['next_sequence'], 1)
        self.assertFalse(page['has_more'])

    def test_baseline_reads_do_not_consume_or_acknowledge_other_clients(self):
        self.add('a')
        self.add('b')
        self.publish()
        before = self.snapshot_tables()
        client_a = self.store.customer_alerts(limit=1)
        client_b = self.store.customer_alerts(limit=1)
        self.assertEqual(client_a, client_b)
        self.assertEqual(self.store.customer_alerts(client_a['next_sequence'])['items'][0]['payload']['id'], 'pw_b')
        self.assertEqual(self.snapshot_tables(), before)

    def test_future_invalid_cursor_and_invalid_limits_fail_explicitly(self):
        for sequence in (-1, True, 1.2, '1', 1):
            with self.subTest(sequence=sequence), self.assertRaises(ValueError):
                self.store.customer_alerts(sequence)
        for limit in (0, 101, True, 1.2, '1'):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                self.store.customer_alerts(limit=limit)
        for identifier in (None, False, '', 'x' * 129):
            self.assertIsNone(self.store.customer_alert(identifier))

    def test_bounded_publication_and_page_limits_keep_cursor_monotonic(self):
        for index in range(5):
            self.add(str(index))
        self.assertEqual(self.store.publish_customer_alerts(project, batch_size=2), 2)
        self.assertEqual(self.store.publish_customer_alerts(project, batch_size=2), 2)
        self.assertEqual(self.store.publish_customer_alerts(project, batch_size=2), 1)
        self.assertEqual(self.store.publish_customer_alerts(project, batch_size=2), 0)
        first = self.store.customer_alerts(limit=2)
        second = self.store.customer_alerts(first['next_sequence'], limit=2)
        third = self.store.customer_alerts(second['next_sequence'], limit=2)
        self.assertEqual([len(page['items']) for page in (first, second, third)], [2, 2, 1])
        self.assertEqual([page['next_sequence'] for page in (first, second, third)], [2, 4, 5])
        self.assertFalse(third['has_more'])
        for batch in (0, 501, True, '2'):
            with self.subTest(batch=batch), self.assertRaises(ValueError):
                self.store.publish_customer_alerts(project, batch_size=batch)

    def test_projector_failure_rolls_back_entire_batch_and_preserves_original_records(self):
        self.add('a')
        self.add('b')
        before = self.snapshot_tables()

        def failure(event):
            if event['id'] == 'b':
                raise ValueError('synthetic projection failure')
            return project(event)

        with self.assertRaises(ValueError):
            self.store.publish_customer_alerts(failure)
        self.assertEqual(self.store.customer_alert_stream()['high_water'], 0)
        self.assertEqual(self.snapshot_tables(), before)
        self.assertEqual(self.publish(), 2)
        self.assertEqual(self.store.customer_alerts()['items'][0]['sequence'], 1)

    def test_invalid_projector_ids_and_non_json_numbers_do_not_create_partial_snapshot(self):
        self.add()
        for invalid in (None, [], {}, {'id': ''}, {'id': 1}, {'id': 'x' * 129}, {'id': 'pw_m1', 'unsafe': float('nan')}):
            with self.subTest(payload=invalid), self.assertRaises((ValueError, TypeError)):
                self.store.publish_customer_alerts(lambda event: copy.deepcopy(invalid))
            self.assertEqual(self.store.customer_alert_stream()['high_water'], 0)

    def test_concurrent_publication_of_same_event_creates_exactly_one_snapshot(self):
        self.add()
        barrier = threading.Barrier(4)
        published, errors = [], []

        def publisher():
            try:
                barrier.wait()
                published.append(self.publish())
            except Exception as error:
                errors.append(error)

        workers = [threading.Thread(target=publisher) for _ in range(4)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(published), [0, 0, 0, 1])
        self.assertEqual(self.store.customer_alert_stream()['high_water'], 1)
        self.assertEqual(len(self.store.customer_alerts()['items']), 1)


if __name__ == '__main__':
    unittest.main()
