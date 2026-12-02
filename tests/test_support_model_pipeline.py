"""Local support-case routing regressions; no credentials or real API calls."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from monitor.classifier import Classifier
from monitor.model_filter import SUPPORT_SKIP_REASON
from monitor.service import Monitor
from monitor.store import Store, now
from tests.test_monitor import raw_mail


def support_mail(message_id='support-1', **overrides):
    return {'id': message_id, 'thread_id': 'thread-' + message_id,
            'subject': 'Google Cloud Support 76000001: Your GCP customer has a critical problem',
            'sender': "'Google Cloud Support' via Synthetic support <support@example.test>",
            'received_at': now(), 'body': 'Hello, please confirm abusive activity has been contained. '
            'This support case will close automatically. Regards, Google Cloud Support.',
            'labels': ['INBOX'], 'demo': False, **overrides}


def negative_model():
    return {'is_notice': False, 'priority': None, 'category': '非相关',
            'reason': 'Synthetic historical model result', 'needs_review': False, 'resolved': False}


class FakeGmail:
    connected = True

    def __init__(self, mail):
        self.mail, self.body_reads = mail, 0

    def message(self, message_id):
        self.body_reads += 1
        return raw_mail(self.mail)

    def message_labels(self, message_id):
        return {'labelIds': ['INBOX', 'UNREAD']}


class SupportModelPipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'state.sqlite3'
        self.store = Store(self.path)
        self.gmail = FakeGmail(support_mail())
        self.monitor = Monitor(Path(self.temp.name), self.store, self.gmail)
        self.monitor.model['enabled'] = True

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def test_new_support_case_is_cached_and_skipped_without_model_or_alert(self):
        with patch('monitor.service.ModelClassifier') as model:
            self.assertTrue(self.monitor.ingest('support-1'))
            model.assert_not_called()
        audit = self.store.mail_detail('support-1')
        self.assertTrue(audit['monitor_eligible'])
        self.assertTrue(audit['present'])
        self.assertIn('abusive activity', audit['body'])
        self.assertEqual(audit['model_status'], 'skipped')
        self.assertEqual(audit['model_skip_reason'], SUPPORT_SKIP_REASON)
        self.assertIsNone(audit['model_result'])
        self.assertEqual(audit['decision'], 'non_notice')
        self.assertEqual(self.store.model_counts(), {'skipped': 1})
        self.assertIsNone(self.store.model_job())
        self.assertEqual(self.store.events(), [])
        self.assertEqual(self.store.outbox_counts(), {})

    def test_skipped_id_survives_restart_labels_full_sync_and_failed_retry_button(self):
        self.monitor.ingest('support-1')
        original = dict(self.store.db.execute('SELECT * FROM model_jobs').fetchone())
        self.store.db.close()
        self.store = Store(self.path)
        self.monitor = Monitor(Path(self.temp.name), self.store, self.gmail)
        self.monitor.model['enabled'] = True
        self.monitor.ingest('support-1')
        self.monitor.ingest('support-1', refresh_labels=True, model_source_priority=10)
        self.store.retry_models()
        self.assertTrue(self.store.has_model_record('support-1'))
        self.assertEqual(self.gmail.body_reads, 1)
        self.assertEqual(dict(self.store.db.execute('SELECT * FROM model_jobs').fetchone()), original)
        self.assertIsNone(self.store.model_job())

    def test_existing_pending_failed_cases_skip_but_completed_results_are_immutable(self):
        for identifier in ('pending-case', 'failed-case', 'done-case'):
            self.store.record(support_mail(identifier), None, model_enabled=True)
        completed = dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='done-case'").fetchone())
        self.store.model_finish(completed, negative_model())
        done = dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='done-case'").fetchone())
        done_mail = dict(self.store.db.execute("SELECT * FROM mails WHERE id='done-case'").fetchone())
        with self.store.db:
            self.store.db.execute("UPDATE model_jobs SET status='failed',attempts=3,error='Synthetic API error' WHERE id='failed-case'")
        with patch('monitor.service.ModelClassifier') as model:
            self.assertEqual(self.monitor.recheck_model_filters(), 2)
            self.assertEqual(self.monitor.recheck_model_filters(), 0)
            model.assert_not_called()
        self.assertEqual(self.store.model_counts(), {'done': 1, 'skipped': 2})
        self.assertEqual(dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='done-case'").fetchone()), done)
        self.assertEqual(dict(self.store.db.execute("SELECT * FROM mails WHERE id='done-case'").fetchone()), done_mail)
        failed = self.store.mail_detail('failed-case')
        self.assertEqual(failed['model_attempts'], 3)
        self.assertEqual(failed['model_error'], 'Synthetic API error')
        self.assertEqual(self.store.model_health()['failed'], 0)
        self.store.retry_models()
        self.assertEqual(self.store.model_counts(), {'done': 1, 'skipped': 2})

    def test_worker_checks_backlog_before_any_model_request(self):
        self.store.record(support_mail(), None, model_enabled=True)
        with patch('monitor.service.ModelClassifier') as model, \
             patch.object(self.monitor.stop_event, 'wait', side_effect=lambda *_: self.monitor.stop_event.set()):
            self.monitor._model_loop()
        model.assert_not_called()
        self.assertEqual(self.store.model_counts(), {'skipped': 1})

    def test_support_case_with_power_issue_keeps_rule_model_and_customer_notice_paths(self):
        risky = support_mail('power-case', body='Google TPU infrastructure has an unplanned power outage. '
                             'We are actively responding to a curtailment request. Workloads may be shed.')
        self.gmail.mail = risky
        self.monitor.ingest('power-case')
        self.assertEqual(self.store.model_counts(), {'pending': 1})
        self.assertEqual(self.store.events()[0]['priority'], 'P0')
        self.assertEqual(self.store.mail_detail('power-case')['model_skip_reason'], '')
        self.assertEqual(self.monitor.recheck_model_filters(), 0)
        self.assertEqual(self.store.outbox_counts(), {'pending': 1})

    def test_risk_in_full_cache_after_api_payload_limit_is_never_skipped(self):
        risky = support_mail('long-power-case', body='Google Cloud Support case details. ' + 'x' * 17000 +
                             '\nFacility electricity was interrupted; all TPU racks lost supply.')
        self.store.record(risky, None, model_enabled=True)
        self.assertIn('electricity', json.loads(self.store.model_job()['message'])['body'])
        self.assertEqual(self.monitor.recheck_model_filters(), 0)
        self.assertEqual(self.store.model_counts(), {'pending': 1})

    def test_tail_risk_keeps_full_cache_through_the_actual_model_request(self):
        risk = 'Grid failure at the Google TPU facility: all capacity-optimized workloads will be dropped in 20 minutes.'
        risky = support_mail('tail-risk', body='Routine support update.\n' + 'x' * 17000 + '\n' + risk)
        self.assertIsNone(Classifier().classify(risky))
        self.store.record(risky, None, model_enabled=True)
        response = {'choices': [{'message': {'content': json.dumps(negative_model())}}]}
        with patch('monitor.llm.request_json', return_value=response) as request, \
             patch.object(self.monitor.stop_event, 'wait', side_effect=lambda *_: self.monitor.stop_event.set()):
            self.monitor._model_loop()
        request.assert_called_once()
        sent = json.loads(request.call_args.kwargs['payload']['messages'][1]['content'])
        self.assertIn(risk, sent['body'])
        self.assertEqual(sent['body'], risky['body'])

    def test_unknown_mail_keeps_model_discovery_and_only_a_new_case_reply_is_re_evaluated(self):
        self.monitor.ingest('support-1')
        self.gmail.mail = support_mail('new-reply', subject='Re: Google Cloud Support 76000001: update',
                                     body='The accelerator fleet will be de-energized shortly.')
        self.monitor.ingest('new-reply')
        self.assertEqual(self.store.model_job()['id'], 'new-reply')
        self.assertEqual(self.store.model_counts(), {'pending': 1, 'skipped': 1})
        ordinary = support_mail('unknown', subject='Please save progress', sender='unknown@example.test',
                                body='The backend fleet might be unavailable soon.')
        self.gmail.mail = ordinary
        self.monitor.ingest('unknown')
        self.assertEqual(self.store.model_counts(), {'pending': 2, 'skipped': 1})

    def test_pending_real_event_never_gets_retired_by_a_support_filter(self):
        mail = support_mail()
        result = Classifier().classify({**mail, 'body': 'Google TPU power outage'})
        self.store.record(mail, result, model_enabled=True)
        original = dict(self.store.db.execute('SELECT * FROM model_jobs').fetchone())
        self.assertEqual(self.monitor.recheck_model_filters(), 0)
        self.assertEqual(dict(self.store.db.execute('SELECT * FROM model_jobs').fetchone()), original)

    def test_bad_legacy_job_does_not_stop_filtering_the_remaining_backlog(self):
        self.store.record(support_mail('valid-case'), None, model_enabled=True)
        with self.store.db:
            self.store.db.execute("INSERT INTO model_jobs (id,message,priority,status,created_at) VALUES ('bad-legacy','{}','P3','pending',1)")
            for index, content in enumerate(('[]', 'null', '"invalid object"')):
                self.store.db.execute("INSERT INTO model_jobs (id,message,priority,status,created_at) VALUES (?,?,'P3','pending',1)",
                    ('bad-object-' + str(index), content))
        self.assertEqual(self.monitor.recheck_model_filters(), 1)
        self.assertEqual(self.store.model_counts(), {'pending': 4, 'skipped': 1})

    def test_invalid_legacy_failed_payload_stays_visible_without_breaking_audit(self):
        with self.store.db:
            for index, payload in enumerate(('[]', 'null', 'not json')):
                self.store.db.execute("INSERT INTO model_jobs (id,message,priority,status,error,created_at) VALUES (?,?,'P3','failed','Synthetic invalid queue',1)",
                    ('bad-failed-' + str(index), payload))
        before = [dict(row) for row in self.store.db.execute('SELECT * FROM model_jobs ORDER BY id')]
        self.assertEqual(self.monitor.recheck_model_filters(), 0)
        for job in self.store.failed_models():
            self.assertEqual(job['message']['subject'], '历史模型任务正文格式无效')
            self.assertEqual(job['error'], 'Synthetic invalid queue')
        self.assertEqual(self.store.model_health()['failed'], 3)
        self.assertEqual([dict(row) for row in self.store.db.execute('SELECT * FROM model_jobs ORDER BY id')], before)


if __name__ == '__main__':
    unittest.main()
