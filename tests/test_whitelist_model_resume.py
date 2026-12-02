"""Narrow cost-filter recovery using only temporary stores and synthetic mail."""
import json
import tempfile
import unittest
from pathlib import Path

from monitor.model_filter import SUPPORT_SKIP_REASON
from monitor.sender_filter import SENDER_SKIP_REASON
from monitor.store import Store, now


def mail(identifier='support-case'):
    return {'id': identifier, 'thread_id': 'thread-' + identifier,
            'subject': 'Google Cloud Support 76000001: Case update',
            'sender': 'Synthetic TAM <sender-4@example.test>', 'received_at': now(),
            'body': 'Hello, please confirm that this support case can be closed.',
            'labels': ['INBOX'], 'demo': False}


def p0_result():
    return {'priority': 'P0', 'category': '突发停电', 'reason': 'Synthetic power event',
            'needs_review': False, 'sender_match': True, 'status': 'new',
            'matched_keywords': {'power': ['synthetic power event']}}


def negative_model():
    return {'is_notice': False, 'priority': None, 'category': '非相关',
            'reason': 'Synthetic ordinary support case', 'needs_review': False, 'resolved': False}


class WhitelistModelResumeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'state.sqlite3'
        self.store = Store(self.path, notification_priorities=('P0',))

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def skipped(self, identifier='support-case'):
        message = mail(identifier)
        self.store.record(message, None, model_enabled=True, model_skip_reason=SUPPORT_SKIP_REASON)
        return message

    def rows(self, table):
        return [dict(row) for row in self.store.db.execute('SELECT * FROM ' + table + ' ORDER BY 1')]

    def snapshot(self):
        return {table: self.rows(table) for table in ('model_jobs', 'mails', 'events', 'outbox', 'seen')}

    def resume(self, identifier='support-case', reason=SUPPORT_SKIP_REASON):
        return self.store.restore_cost_filtered_model(identifier, reason)

    def assert_no_transition(self, identifier='support-case', reason=SUPPORT_SKIP_REASON):
        before = self.snapshot()
        self.assertFalse(self.resume(identifier, reason))
        self.assertEqual(self.snapshot(), before)

    def test_resumes_same_id_once_from_current_cache_without_event_or_notification(self):
        message = self.skipped()
        message.update(subject='Updated cached subject', body='The latest cached body. ' + 'x' * 17000)
        self.store.cache_mail(message)
        before = self.snapshot()
        self.assertTrue(self.resume())
        self.assertEqual(self.store.model_counts(), {'pending': 1})
        job = self.store.model_job()
        restored = json.loads(job['message'])
        for name in ('id', 'thread_id', 'subject', 'sender', 'received_at', 'body', 'labels'):
            self.assertEqual(restored[name], message[name], name)
        self.assertFalse(self.resume())
        self.assertEqual(self.store.events(), [])
        self.assertEqual(self.store.outbox_counts(), {})
        self.assertEqual(self.rows('seen'), before['seen'])
        self.assertEqual(self.store.mail_detail(message['id'])['model_skip_reason'], '')
        self.assertTrue(self.store.has_model_record(message['id']))

    def test_pending_resume_survives_restart_and_repeated_scans_do_not_duplicate(self):
        message = self.skipped()
        self.assertTrue(self.resume())
        original = self.snapshot()
        self.store.db.close()
        self.store = Store(self.path, notification_priorities=('P0',))
        self.assertFalse(self.resume())
        self.store.record(message, None, model_enabled=True)
        self.assertEqual(self.rows('model_jobs'), original['model_jobs'])
        self.assertEqual(self.rows('seen'), original['seen'])
        self.assertEqual(self.store.model_job()['id'], message['id'])

    def test_restored_model_can_complete_negative_without_automatic_p0_or_replay(self):
        message = self.skipped()
        self.assertTrue(self.resume())
        self.store.model_finish(self.store.model_job(), negative_model())
        self.assertEqual(self.store.model_counts(), {'done': 1})
        self.assertEqual(self.store.events(), [])
        self.assertEqual(self.store.outbox_counts(), {})
        before = self.snapshot()
        self.assertFalse(self.resume())
        self.assertEqual(self.snapshot(), before)
        self.store.db.close()
        self.store = Store(self.path, notification_priorities=('P0',))
        self.assertFalse(self.resume())
        self.store.record(message, None, model_enabled=True)
        self.assertEqual(self.rows('model_jobs'), before['model_jobs'])

    def test_restored_model_can_complete_p0_and_enqueue_the_original_mail_id(self):
        message = self.skipped()
        self.assertTrue(self.resume())
        result = {**negative_model(), 'is_notice': True, 'priority': 'P0', 'category': '突发停电'}
        self.store.model_finish(self.store.model_job(), result)
        self.assertEqual(self.store.model_counts(), {'done': 1})
        self.assertEqual(self.store.events()[0]['id'], message['id'])
        self.assertEqual(self.store.events()[0]['priority'], 'P0')
        self.assertEqual(self.store.outbox_counts(), {'pending': 1})
        self.assertFalse(self.resume())
        self.assertEqual(self.store.outbox_counts(), {'pending': 1})

    def test_done_failed_and_pending_jobs_are_never_reset(self):
        for status in ('done', 'failed', 'pending'):
            with self.subTest(status=status):
                self.skipped(status)
                with self.store.db:
                    self.store.db.execute("UPDATE model_jobs SET status=?,attempts=4,next_at=9999999999,error='synthetic failure' WHERE id=?",
                                          (status, status))
                self.assert_no_transition(status)

    def test_any_saved_model_result_is_not_reprocessed(self):
        for index, value in enumerate((json.dumps(negative_model()), '{}', 'null')):
            identifier = 'saved-result-' + str(index)
            self.skipped(identifier)
            with self.store.db:
                self.store.db.execute('UPDATE mails SET model_result=? WHERE id=?', (value, identifier))
            self.assert_no_transition(identifier)

    def test_deleted_unmonitored_sender_filtered_and_human_excluded_are_not_resumed(self):
        for state in ('deleted', 'unmonitored', 'sender-filtered', 'sender-job', 'excluded'):
            with self.subTest(state=state):
                message = self.skipped(state)
                if state == 'deleted':
                    self.store.mark_mail_deleted(state)
                elif state == 'unmonitored':
                    self.store.cache_mail(message, monitor_eligible=False)
                elif state == 'sender-filtered':
                    self.store.set_sender_scope(message, SENDER_SKIP_REASON)
                elif state == 'sender-job':
                    with self.store.db:
                        self.store.db.execute("UPDATE model_jobs SET skip_kind='sender' WHERE id=?", (state,))
                elif state == 'excluded':
                    self.store.record(message, p0_result(), refresh_rule_result=True)
                    self.store.update_status(state, 'excluded', 'Synthetic human rejection')
                self.assert_no_transition(state)

    def test_stale_eligible_flag_does_not_resume_draft_trash_or_outgoing_mail(self):
        for index, labels in enumerate((['DRAFT'], ['TRASH'], ['SENT'])):
            identifier = 'stale-labels-' + str(index)
            self.skipped(identifier)
            with self.store.db:
                self.store.db.execute('UPDATE mails SET labels=?,monitor_eligible=1 WHERE id=?',
                                      (json.dumps(labels), identifier))
            self.assert_no_transition(identifier)

    def test_invalid_cached_labels_missing_mail_and_wrong_reason_do_not_mutate(self):
        for index, labels in enumerate(('invalid JSON', '{}', '[1]', 'null')):
            identifier = 'bad-labels-' + str(index)
            self.skipped(identifier)
            with self.store.db:
                self.store.db.execute('UPDATE mails SET labels=? WHERE id=?', (labels, identifier))
            self.assert_no_transition(identifier)
        self.skipped('missing-cache')
        with self.store.db:
            self.store.db.execute("DELETE FROM mails WHERE id='missing-cache'")
        self.assert_no_transition('missing-cache')
        self.skipped('wrong-reason')
        self.assert_no_transition('wrong-reason', 'Another unrelated skip reason')
        self.assert_no_transition('wrong-reason', '')
        self.assert_no_transition('wrong-reason', None)
        self.assert_no_transition('nonexistent')

    def test_retry_metadata_cached_facts_receipts_and_outbox_remain_unchanged(self):
        message = self.skipped()
        self.store.record(message, p0_result(), refresh_rule_result=True)
        notification = self.store.outbox_job()
        self.store.outbox_finish(notification['key'], {'synthetic_receipt': 'accepted'})
        with self.store.db:
            self.store.db.execute("""UPDATE model_jobs SET attempts=4,next_at=9999999999,
                error='synthetic earlier failure',created_at=1234,source_priority=7,
                skipped_from_status='failed' WHERE id=?""", (message['id'],))
        before = self.snapshot()
        self.assertTrue(self.resume())
        after = self.snapshot()
        for name in ('id', 'priority', 'attempts', 'next_at', 'error', 'created_at', 'source_priority'):
            self.assertEqual(after['model_jobs'][0][name], before['model_jobs'][0][name], name)
        self.assertEqual(after['model_jobs'][0]['status'], 'pending')
        self.assertEqual(after['model_jobs'][0]['skip_kind'], '')
        self.assertEqual(after['model_jobs'][0]['skipped_from_status'], '')
        for table in ('events', 'outbox', 'seen'):
            self.assertEqual(after[table], before[table], table)
        for name, value in before['mails'][0].items():
            if name != 'model_skip_reason':
                self.assertEqual(after['mails'][0][name], value, name)
        self.assertIsNone(self.store.model_job())  # Retain its prior retry deadline.


if __name__ == '__main__':
    unittest.main()
