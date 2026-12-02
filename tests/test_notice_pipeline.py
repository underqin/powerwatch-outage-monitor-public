"""Synthetic regressions for bounded P0 extraction and one customer notice per mail.

No test reads OAuth credentials, calls a model, or sends a real notification.
"""

import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from monitor.notifications import dispatch_one
from monitor.power_notice import empty_power_details
from monitor.service import Monitor
from monitor.store import Store, now, MODEL_EXTRACTION_WAIT_SECONDS
from tests.legacy_records import seed_legacy_notice


def mail(message_id="m1"):
    return {"id": message_id, "thread_id": "thread1", "subject": "Curtailment request",
            "sender": "Synthetic TAM <tam@example.com>", "received_at": now(),
            "body": "We are actively responding to a curtailment request. Capacity optimized workloads may be shed. Expected resolution unknown.",
            "labels": ["INBOX"], "demo": False}


def details(**overrides):
    return {**empty_power_details(), "event_type": "unplanned_curtailment",
            "certainty": "possible", "scope_text": "capacity optimized workloads",
            "scope_extent": "potentially_all", **overrides}


def rule(power=None):
    return {"priority": "P0", "category": "突发停电", "reason": "Synthetic imminent curtailment",
            "needs_review": True, "status": "new", "sender_match": False,
            "matched_keywords": {"curtailment": ["curtailment request"]},
            "power_details": details() if power is None else power}


def model(power=None, *, reason="Synthetic model confirmation"):
    return {"is_notice": True, "priority": "P0", "category": "突发停电",
            "reason": reason, "needs_review": False, "resolved": False,
            "power_details": details() if power is None else power}


class RecordingAdapter:
    def __init__(self, during_send=None):
        self.sent = []
        self.during_send = during_send

    def send(self, payload, *, idempotency_key):
        self.sent.append((idempotency_key, copy.deepcopy(payload)))
        if self.during_send:
            self.during_send()
        return {"transport": "webhook", "http_status": 202,
                "delivered_at": now(), "customer_acknowledged": False}


class DisconnectedGmail:
    connected = False

    def __getattr__(self, name):
        raise AssertionError(f"Cached rule calibration must not access Gmail: {name}")


class NoticePipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "state.sqlite3"
        self.store = Store(self.path)

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def rows(self):
        return [dict(row) for row in self.store.db.execute("SELECT * FROM outbox ORDER BY revision,key")]

    def start_rule_notice(self, power=None):
        self.store.record(mail(), rule(power=power), model_enabled=True)
        job = self.store.model_job()
        # These tests exercise delivery after an initial model attempt failed.
        self.store.model_failure(job, 'Synthetic initial extraction failure')
        return dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='m1'").fetchone())

    def enriched(self):
        return details(zones=["us-central2-b"], start_window_minutes={"min": 5, "max": 30},
                       evidence={"zones": "zone us-central2-b", "start_window_minutes": "within next 5-30 minutes"})

    def finish_cached_negative(self, message):
        self.store.record(message, None, model_enabled=True)
        job = self.store.model_job()
        self.store.model_finish(job, {"is_notice": False, "priority": None, "category": "非相关",
                                     "reason": "Synthetic old negative decision", "needs_review": False,
                                     "resolved": False, "power_details": empty_power_details()})

    def local_rule_recheck(self):
        with patch("monitor.service.ModelClassifier", side_effect=AssertionError("No new model call")):
            monitor = Monitor(Path(self.temp.name), self.store, DisconnectedGmail())
            monitor.model["enabled"] = True
            return monitor.recheck_cached_rules()

    def test_cached_negative_upgrades_locally_once_and_preserves_completed_model_on_restart(self):
        self.finish_cached_negative(mail())
        old_job = dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='m1'").fetchone())
        self.assertEqual(self.store.events(), [])
        self.store.db.close()
        self.store = Store(self.path, alert_priorities=("P0",))

        self.assertEqual(self.local_rule_recheck(), 1)
        event = self.store.events()[0]
        self.assertEqual(event["priority"], "P0")
        self.assertTrue(event["needs_review"])
        self.assertIn("旧模型结论不同", event["reason"])
        self.assertEqual(self.store.outbox_counts(), {"pending": 1})
        self.assertEqual(dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='m1'").fetchone()), old_job)
        self.assertIsNone(self.store.model_job())
        signature = self.store.get("cached_rules_signature")
        self.assertTrue(signature)

        self.store.db.close()
        self.store = Store(self.path, alert_priorities=("P0",))
        self.assertEqual(self.local_rule_recheck(), 0)
        self.assertEqual(self.store.get("cached_rules_signature"), signature)
        self.assertEqual(self.store.outbox_counts(), {"pending": 1})
        self.assertEqual(self.store.model_counts(), {"done": 1})
        self.assertIsNone(self.store.model_job())

    def test_historical_out_of_scope_records_cannot_become_new_p0_notifications(self):
        seed_legacy_notice(self.store, mail(), 'P1', model_status='done')
        event_before = dict(self.store.db.execute("SELECT * FROM events WHERE id='m1'").fetchone())
        queue_before = self.rows()
        old_job = dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='m1'").fetchone())
        self.store.db.close()
        self.store = Store(self.path)
        self.assertEqual(self.local_rule_recheck(), 0)
        self.assertEqual(self.store.events(), [])
        self.assertEqual(self.store.outbox_counts(), {})
        self.assertEqual(dict(self.store.db.execute("SELECT * FROM events WHERE id='m1'").fetchone()), event_before)
        self.assertEqual(self.rows(), queue_before)
        self.assertEqual(dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='m1'").fetchone()), old_job)
        self.assertIsNone(self.store.model_job())

    def test_existing_p0_details_enrich_same_unsent_notice_without_model_replay(self):
        message = mail()
        message["body"] = ("We are actively responding to a curtailment request. It is possible all capacity "
                           "optimized workloads in us-central2-b will be shed within the next 5-30 minutes.")
        self.store.record(message, rule(power=empty_power_details()), model_enabled=True)
        self.store.model_finish(self.store.model_job(), model(empty_power_details()))
        with self.store.db:
            self.store.db.execute("UPDATE events SET power_details='{}' WHERE id='m1'")
        self.store.update_status("m1", "acknowledged")
        original = self.rows()[0]
        old_job = dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='m1'").fetchone())
        self.assertEqual(self.local_rule_recheck(), 1)
        event = self.store.events()[0]
        self.assertEqual(event['power_details']['zones'], ['us-central2-b'])
        self.assertEqual(event['power_details']['start_window_minutes'], {'min':5,'max':30})
        self.assertEqual(event['status'], 'acknowledged')
        updated = self.rows()[0]
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(updated['key'], original['key'])
        self.assertNotEqual(updated['payload'], original['payload'])
        self.assertEqual(dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='m1'").fetchone()), old_job)
        self.assertIsNone(self.store.model_job())
        self.assertEqual(self.local_rule_recheck(), 0)

    def test_local_p0_detail_calibration_preserves_known_facts_when_new_rules_return_unknown(self):
        known = self.enriched()
        known.update(end_time="2026-10-04T18:30:00+00:00", resolution_known=True,
                     duration_minutes=42, affected_racks=3, affected_instances=23)
        self.store.record(mail(), rule(power=known), model_enabled=True)
        self.store.model_finish(self.store.model_job(), model(known))
        previous = self.rows()
        old_job = dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='m1'").fetchone())

        self.local_rule_recheck()
        power = self.store.events()[0]["power_details"]
        for field in ("zones", "start_window_minutes", "scope_extent", "end_time", "resolution_known",
                      "duration_minutes", "affected_racks", "affected_instances"):
            self.assertEqual(power[field], known[field], field)
        self.assertEqual(len(self.rows()), len(previous))
        self.assertEqual(dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='m1'").fetchone()), old_job)
        self.assertIsNone(self.store.model_job())

    def test_local_rule_upgrade_preserves_human_exclusion_and_cancelled_notifications(self):
        job = self.start_rule_notice()
        self.store.model_finish(job, model())
        self.store.update_status("m1", "excluded", "Human rejected this synthetic notice")
        previous = self.rows()
        excluded_reason = self.store.events(excluded=True)[0]["reason"]

        self.assertEqual(self.local_rule_recheck(), 0)
        self.assertEqual(self.store.events(), [])
        self.assertEqual(self.store.events(excluded=True)[0]["reason"], excluded_reason)
        self.assertEqual(self.rows(), previous)
        self.assertEqual(self.store.outbox_counts(), {"cancelled": 1})
        self.assertEqual(self.store.model_counts(), {"done": 1})
        self.assertIsNone(self.store.model_job())

    def test_deleted_or_ineligible_cached_snapshot_cannot_be_revived_by_local_rule_upgrade(self):
        deleted, trashed = mail("deleted"), mail("trashed")
        self.finish_cached_negative(deleted)
        self.finish_cached_negative(trashed)
        self.store.mark_mail_deleted("deleted")
        self.store.update_mail_labels("trashed", ["TRASH"])

        for old_inbox_snapshot in (deleted, trashed):
            self.assertFalse(self.store.record(old_inbox_snapshot, rule(), refresh_rule_result=True))
        self.assertEqual(self.local_rule_recheck(), 0)
        self.assertFalse(self.store.mail_detail("deleted")["present"])
        trashed_after = self.store.mail_detail("trashed")
        self.assertEqual(trashed_after["labels"], ["TRASH"])
        self.assertFalse(trashed_after["monitor_eligible"])
        self.assertEqual(self.store.events(), [])
        self.assertEqual(self.store.outbox_counts(), {})
        self.assertEqual(self.store.model_counts(), {"done": 2})
        self.assertIsNone(self.store.model_job())

    def test_rule_p0_waits_at_most_30_seconds_for_initial_model_extraction(self):
        with patch('monitor.store.time.time', return_value=1000):
            self.store.record(mail(), rule(), model_enabled=True)
        self.assertEqual(MODEL_EXTRACTION_WAIT_SECONDS, 30)
        self.assertEqual(self.rows()[0]['next_at'], 0)
        adapter = RecordingAdapter()
        with patch('monitor.store.time.time', return_value=1029.9):
            self.assertFalse(dispatch_one(self.store, adapter))
        self.assertEqual(adapter.sent, [])
        with patch('monitor.store.time.time', return_value=1030):
            self.assertTrue(dispatch_one(self.store, adapter))
        self.assertEqual(self.store.model_counts(), {'pending': 1})
        self.assertEqual(adapter.sent[0][1]['power_details']['zones'], [])

    def test_first_model_failure_releases_source_fallback_without_waiting_for_retry(self):
        self.store.record(mail(), rule(), model_enabled=True)
        job = self.store.model_job()
        self.assertIsNone(self.store.outbox_job())
        self.store.model_failure(job, 'Synthetic model timeout')
        adapter = RecordingAdapter()
        self.assertTrue(dispatch_one(self.store, adapter))
        self.assertEqual(self.store.model_counts(), {'pending': 1})
        self.assertEqual(adapter.sent[0][0], 'm1:P0')
        self.assertEqual(self.store.outbox_counts(), {'delivered': 1})

    def test_disabling_model_releases_an_unsent_initial_notice(self):
        self.store.record(mail(), rule(), model_enabled=True)
        self.assertIsNone(self.store.outbox_job())
        self.store.model_wait_enabled = False
        self.assertTrue(dispatch_one(self.store, RecordingAdapter()))

    def test_frozen_delivery_retry_does_not_wait_for_a_pending_model_job(self):
        self.store.record(mail(), rule(), model_enabled=True)
        self.store.model_wait_enabled = False
        job = self.store.outbox_job()
        self.store.outbox_failure(job, 'Synthetic transport failure')
        self.store.model_wait_enabled = True
        due = self.rows()[0]['next_at']
        with patch('monitor.store.time.time', return_value=due + 1):
            self.assertTrue(dispatch_one(self.store, RecordingAdapter()))

    def test_model_completion_releases_initial_notice_immediately(self):
        self.store.record(mail(), rule(), model_enabled=True)
        self.assertIsNone(self.store.outbox_job())
        self.store.model_finish(self.store.model_job(), model(self.enriched()))
        adapter=RecordingAdapter()
        self.assertTrue(dispatch_one(self.store, adapter))
        self.assertEqual(adapter.sent[0][1]['power_details']['zones'], ['us-central2-b'])
        self.assertEqual(len(self.rows()),1)

    def test_model_details_enrich_pending_notice_without_an_extra_version(self):
        job=self.start_rule_notice()
        initial=self.rows()[0]
        self.store.model_finish(job, model(self.enriched()))
        updated=self.rows()[0]
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(updated['key'], initial['key'])
        self.assertEqual(updated['revision'], 1)
        self.assertEqual(updated['kind'], 'initial')
        payload=json.loads(updated['payload'])
        self.assertEqual(payload['power_details']['zones'], ['us-central2-b'])
        self.assertNotIn('补充通知', payload['customer_notice']['message'])
        self.assertEqual(self.store.model_counts(), {'done':1})

    def test_model_details_after_delivery_only_update_local_audit(self):
        job=self.start_rule_notice()
        self.store.outbox_finish('m1:P0')
        original=self.rows()[0]['payload']
        self.store.model_finish(job, model(self.enriched()))
        self.assertEqual(len(self.rows()),1)
        self.assertEqual(self.rows()[0]['payload'],original)
        self.assertEqual(self.store.events()[0]['power_details']['zones'], ['us-central2-b'])
        self.assertEqual(self.store.outbox_counts(), {'delivered':1})

    def test_model_update_during_send_keeps_first_snapshot_and_never_resends(self):
        job=self.start_rule_notice()
        adapter=RecordingAdapter(lambda:self.store.model_finish(job, model(self.enriched())))
        self.assertTrue(dispatch_one(self.store, adapter))
        self.assertEqual(len(self.rows()),1)
        row=self.rows()[0]
        self.assertEqual(row['status'],'delivered')
        self.assertEqual(json.loads(row['payload'])['power_details']['zones'], [])
        self.assertEqual(self.store.events()[0]['power_details']['zones'], ['us-central2-b'])
        self.assertFalse(dispatch_one(self.store, adapter))
        self.assertFalse(json.loads(row['receipt'])['customer_acknowledged'])

    def test_semantic_replay_or_reason_evidence_only_change_does_not_add_updates_or_model_jobs(self):
        job = self.start_rule_notice()
        self.store.model_finish(job, model(reason="Same known facts, different wording"))
        self.assertEqual(len(self.rows()), 1)
        self.store.model_finish(job, model(details(evidence={"certainty": "possible, quoted differently"}),
                                         reason="Another explanation of the same facts"))
        self.store.record(mail(), rule(), model_enabled=True)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.store.model_counts(), {"done": 1})
        self.assertIsNone(self.store.model_job())

    def test_optional_exclusion_cancels_unsent_notice_and_model_cannot_revive_it(self):
        job = self.start_rule_notice()
        self.store.model_finish(job, model(self.enriched()))
        self.store.update_status("m1", "excluded", "Synthetic human exclusion")
        self.assertEqual(self.store.outbox_counts(), {"cancelled": 1})
        self.store.model_finish(job, model(self.enriched()))
        self.assertEqual(self.store.events(), [])
        self.assertEqual(self.store.outbox_counts(), {"cancelled": 1})
        self.assertIsNone(self.store.outbox_job())

    def test_optional_restore_requeues_unsent_notice_without_reviving_cancelled_history(self):
        job = self.start_rule_notice()
        self.store.model_finish(job, model(self.enriched()))
        previous_keys = {row["key"] for row in self.rows()}
        self.store.update_status("m1", "excluded", "Synthetic human exclusion")
        self.store.update_status("m1", "new")
        self.assertEqual(self.store.outbox_counts(), {"cancelled": 1, "pending": 1})
        old = [row for row in self.rows() if row["key"] in previous_keys]
        self.assertTrue(all(row["status"] == "cancelled" for row in old))
        self.assertNotIn(next(row["key"] for row in self.rows() if row["status"]=="pending"), previous_keys)
        self.store.update_status("m1", "new")
        self.assertEqual(self.store.outbox_counts(), {"cancelled": 1, "pending": 1})

    def test_http_acceptance_receipt_is_not_customer_ack_and_cancelled_send_cannot_revive(self):
        self.start_rule_notice()
        adapter = RecordingAdapter(lambda: self.store.update_status("m1", "excluded", "Excluded during transport"))
        self.assertTrue(dispatch_one(self.store, adapter))
        row = self.rows()[0]
        self.assertEqual(row["status"], "cancelled")
        receipt = json.loads(row["receipt"])
        self.assertEqual(receipt["http_status"], 202)
        self.assertFalse(receipt["customer_acknowledged"])
        self.assertIsNotNone(row["sent_at"])

    def test_disabled_customer_channel_keeps_notice_pending(self):
        self.start_rule_notice()
        self.assertFalse(dispatch_one(self.store, None))
        self.assertEqual(self.store.outbox_counts(), {"pending": 1})
        self.assertIsNone(self.rows()[0]["sent_at"])

    def test_unsupported_priorities_are_rejected_without_events_or_customer_jobs(self):
        for priority in ('P1', 'P2'):
            with self.subTest(priority=priority):
                self.assertFalse(self.store.record(mail(priority), {**rule(), 'priority': priority}, model_enabled=True))
                job = self.store.model_job()
                self.assertEqual(job['priority'], 'unclassified')
                self.store.model_finish(job, {**model(), 'priority': priority})
        self.assertEqual(self.store.events(), [])
        self.assertEqual(self.store.outbox_counts(), {})
        self.assertEqual(self.store.model_counts(), {'done': 2})
        self.assertEqual(self.store.mail_counts()['total'], 2)
        self.store.record(mail('P0'), rule())
        self.assertEqual(self.store.events()[0]['id'], 'P0')

    def test_production_scope_does_not_dispatch_historical_queued_records(self):
        seed_legacy_notice(self.store, mail('legacy-planned'), 'P1')
        seed_legacy_notice(self.store, mail('legacy-maintenance'), 'P2')
        legacy_before = self.rows()
        self.store.record(mail('P0'), rule())
        self.store.db.close()
        self.store = Store(self.path)
        adapter = RecordingAdapter()
        self.assertTrue(dispatch_one(self.store, adapter))
        self.assertEqual(adapter.sent[0][1]['priority'], 'P0')
        self.assertFalse(dispatch_one(self.store, adapter))
        after = [row for row in self.rows() if row['event_id'].startswith('legacy-')]
        self.assertEqual(after, legacy_before)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM outbox WHERE status='pending'").fetchone()[0], 2)

    def test_only_p0_is_visible_while_historical_retry_evidence_stays_unchanged(self):
        seed_legacy_notice(self.store, mail('legacy-planned'), 'P1')
        with self.store.db:
            self.store.db.execute("UPDATE outbox SET attempts=1,error='Synthetic historical failure',next_at=9999999999 WHERE event_id='legacy-planned'")
        legacy_before = dict(self.store.db.execute("SELECT * FROM outbox WHERE event_id='legacy-planned'").fetchone())
        self.store.db.close()
        self.store = Store(self.path)
        self.assertTrue(self.store.record(mail('P0'), rule()))
        self.assertEqual({event['id']: event['priority'] for event in self.store.events()}, {'P0': 'P0'})
        self.assertEqual(self.store.counts(), {'scanned': 2, 'active': {'P0': 1}})
        self.assertEqual(self.store.outbox_counts(), {'pending': 1})
        health = self.store.outbox_health()
        self.assertEqual((health['pending'], health['retrying'], health['last_error']), (1, 0, ''))
        adapter = RecordingAdapter()
        self.assertTrue(dispatch_one(self.store, adapter))
        self.assertEqual(adapter.sent[0][1]['priority'], 'P0')
        self.assertFalse(dispatch_one(self.store, adapter))
        self.assertEqual(self.store.outbox_counts(), {'delivered': 1})
        legacy_after = dict(self.store.db.execute("SELECT * FROM outbox WHERE event_id='legacy-planned'").fetchone())
        self.assertEqual(legacy_after, legacy_before)

    def test_configuration_only_accepts_the_current_p0_scope(self):
        for option in ('alert_priorities', 'notification_priorities'):
            for invalid in ((), ('P1',), ('P2',), ('P0', 'P1'), ('P0', 'P2')):
                with self.subTest(option=option, invalid=invalid), self.assertRaises(ValueError):
                    Store(Path(self.temp.name) / 'invalid.sqlite3', **{option: invalid})

    def test_current_operations_preserve_historical_events_and_processing_queue_rows(self):
        source = mail('legacy-out-of-scope')
        seed_legacy_notice(self.store, source, 'P1')
        with self.store.db:
            self.store.db.execute("UPDATE outbox SET status='processing' WHERE event_id='legacy-out-of-scope'")
        old_event = dict(self.store.db.execute("SELECT * FROM events WHERE id='legacy-out-of-scope'").fetchone())
        old_queue = self.rows()
        self.store.outbox_recover()
        self.store.outbox_cancel_channel('legacy')
        self.store.set_sender_scope(source, 'Synthetic sender filter')
        self.store.set_sender_scope(source, '')
        with self.assertRaises(ValueError):
            self.store.update_status(source['id'], 'new')
        self.assertFalse(self.store.record(source, rule(), refresh_rule_result=True))
        self.assertEqual(dict(self.store.db.execute("SELECT * FROM events WHERE id='legacy-out-of-scope'").fetchone()), old_event)
        self.assertEqual(self.rows(), old_queue)

    def test_legacy_schema_migrates_without_requeueing_done_model_or_automatic_delivery(self):
        self.store.db.close()
        legacy_path = Path(self.temp.name) / "legacy.sqlite3"
        db = sqlite3.connect(legacy_path)
        db.executescript("""
            CREATE TABLE seen(id TEXT PRIMARY KEY,scanned_at TEXT NOT NULL);
            CREATE TABLE events(id TEXT PRIMARY KEY,thread_id TEXT,subject TEXT,sender TEXT,
                received_at TEXT,detected_at TEXT,body TEXT,priority TEXT,category TEXT,reason TEXT,
                needs_review INTEGER,sender_match INTEGER,status TEXT,matched_keywords TEXT,demo INTEGER DEFAULT 0);
            CREATE TABLE model_jobs(id TEXT PRIMARY KEY,message TEXT NOT NULL,priority TEXT NOT NULL,
                attempts INTEGER DEFAULT 0,next_at REAL DEFAULT 0,status TEXT DEFAULT 'pending',error TEXT DEFAULT '');
            CREATE TABLE outbox(key TEXT PRIMARY KEY,event_id TEXT NOT NULL,payload TEXT NOT NULL,
                status TEXT DEFAULT 'pending',attempts INTEGER DEFAULT 0,next_at REAL DEFAULT 0,
                error TEXT DEFAULT '',created_at TEXT NOT NULL);
        """)
        msg = mail()
        payload = {"id": "m1", "subject": msg["subject"], "sender": msg["sender"],
                   "received_at": msg["received_at"], "detected_at": now(), "priority": "P0",
                   "category": "突发停电", "reason": "Legacy source facts", "needs_review": True,
                   "status": "new", "source": "gmail"}
        db.execute("INSERT INTO seen VALUES (?,?)", ("m1", now()))
        db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            "m1", "thread1", msg["subject"], msg["sender"], msg["received_at"], now(), msg["body"],
            "P0", "突发停电", "Legacy source facts", 1, 0, "new", "{}", 0))
        db.execute("INSERT INTO model_jobs(id,message,priority,status) VALUES ('m1','{}','P0','done')")
        db.execute("INSERT INTO outbox(key,event_id,payload,status,created_at) VALUES (?,?,?,?,?)",
                   ("m1:P0", "m1", json.dumps(payload), "delivered", now()))
        db.commit()
        db.close()
        self.store = Store(legacy_path)
        self.assertIsInstance(self.store.events()[0]["power_details"], dict)
        self.assertEqual(self.store.model_counts(), {"done": 1})
        self.assertEqual(self.store.outbox_counts(), {"delivered": 1})
        self.store.record(msg, rule(), model_enabled=True)
        self.assertIsNone(self.store.model_job())
        self.assertEqual(len(self.rows()), 1)
        self.store.record(mail("new"), rule(), model_enabled=True)
        self.store.model_finish(self.store.model_job(), model(self.enriched()))
        self.assertEqual(len(self.store.events()), 2)
        self.assertEqual(self.store.model_counts(), {"done": 2})


if __name__ == "__main__":
    unittest.main()
