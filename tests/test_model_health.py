import base64
import json
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

from monitor.classifier import Classifier
from monitor.service import Monitor
from monitor.store import Store, now


def ordinary_mail(message_id="m1"):
    return {"id": message_id, "thread_id": "thread-" + message_id, "subject": "Synthetic API update",
            "sender": "synthetic@example.com", "received_at": now(), "body": "Synthetic configuration message",
            "labels": ["INBOX"], "demo": False}


class ModelHealthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "state.sqlite3"
        self.store = Store(self.path)

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def test_pending_model_retry_error_and_age_survive_restart(self):
        self.store.record(ordinary_mail(), None, True)
        created = time.time() - 600
        with self.store.lock, self.store.db:
            self.store.db.execute("UPDATE model_jobs SET created_at=? WHERE id='m1'", (created,))
        self.store.model_failure(self.store.model_job(), "synthetic model rate limit")
        self.assertEqual(self.store.model_counts(), {"pending": 1})
        self.store.db.close()
        self.store = Store(self.path)
        health = self.store.model_health()
        self.assertEqual((health["pending"], health["retrying"], health["failed"]), (1, 1, 0))
        self.assertEqual(health["worker_error"], "synthetic model rate limit")
        self.assertGreaterEqual(health["oldest_pending_age_seconds"], 600)
        # Repeated scans preserve the first model enqueue time and pending retry.
        self.store.record(ordinary_mail(), None, True)
        self.assertEqual(self.store.db.execute("SELECT created_at FROM model_jobs WHERE id='m1'").fetchone()[0], created)
        self.assertEqual(self.store.model_health()["retrying"], 1)

    def test_live_unknown_mail_precedes_historical_high_priority_model_jobs(self):
        classifier = Classifier()
        for message_id, subject, body in (
            ("historical-p0", "Google TPU emergency power outage", "Unexpected power loss at the Google data center."),
            ("historical-planned", "Google TPU planned power curtailment", "Scheduled power curtailment in five days."),
        ):
            message = dict(ordinary_mail(message_id), subject=subject, body=body)
            self.store.record(message, classifier.classify(message), True, model_source_priority=10)
        live = dict(ordinary_mail("live-unknown"), subject="Please save progress", body="The accelerator fleet will be de-energized shortly.")
        self.assertIsNone(classifier.classify(live))
        self.store.record(live, None, True, model_source_priority=0)
        job = self.store.model_job()
        self.assertEqual((job["id"], job["priority"], job["source_priority"]), ("live-unknown", "unclassified", 0))
        self.store.model_finish(job, {"is_notice": True, "priority": "P0", "category": "突发停电",
                                     "reason": "Synthetic de-energizing notice", "needs_review": False, "resolved": False})
        self.assertEqual(self.store.model_job()["id"], "historical-p0")

    def test_repeated_scans_preserve_original_pending_source_and_dedup(self):
        self.store.record(ordinary_mail("live"), None, True, model_source_priority=0)
        self.store.record(ordinary_mail("history"), None, True, model_source_priority=10)
        original = {row["id"]: dict(row) for row in self.store.db.execute("SELECT * FROM model_jobs")}
        self.store.record(ordinary_mail("live"), None, True, model_source_priority=10)
        self.store.record(ordinary_mail("history"), None, True, model_source_priority=0)
        self.store.db.close()
        self.store = Store(self.path)
        after = {row["id"]: dict(row) for row in self.store.db.execute("SELECT * FROM model_jobs")}
        self.assertEqual(after, original)
        self.assertEqual(self.store.model_counts(), {"pending": 2})
        self.assertEqual(self.store.model_job()["id"], "live")

    def test_gmail_worker_forwards_task_source_into_model_queue(self):
        class FakeGmail:
            connected = True

            def message(self, message_id):
                message = ordinary_mail(message_id)
                mime = EmailMessage()
                mime["Subject"], mime["From"] = message["subject"], message["sender"]
                mime.set_content(message["body"])
                return {"id": message_id, "threadId": message["thread_id"], "internalDate": "1790900000000",
                        "labelIds": message["labels"], "raw": base64.urlsafe_b64encode(mime.as_bytes()).decode()}

        monitor = Monitor(Path(self.temp.name), self.store, FakeGmail())
        monitor.model["enabled"] = True
        self.store.gmail_enqueue("history", priority=10)
        self.store.gmail_enqueue("live", priority=0)
        self.assertTrue(monitor.process_gmail_one())
        self.assertTrue(monitor.process_gmail_one())
        sources = {row["id"]: row["source_priority"] for row in self.store.db.execute("SELECT id,source_priority FROM model_jobs")}
        self.assertEqual(sources, {"history": 10, "live": 0})
        self.assertEqual(self.store.model_job()["id"], "live")

    def test_explicit_failed_retry_keeps_original_enqueue_age_and_error_until_success(self):
        self.store.record(ordinary_mail(), None, True)
        created = self.store.model_job()["created_at"]
        with self.store.lock, self.store.db:
            self.store.db.execute("UPDATE model_jobs SET created_at=? WHERE id='m1'", (created - 300,))
        job = dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id='m1'").fetchone())
        for attempt in range(3):
            job["attempts"] = attempt
            self.store.model_failure(job, "synthetic unavailable")
        self.assertEqual(self.store.model_health()["failed"], 1)
        self.assertEqual(self.store.model_health()["pending"], 0)
        self.store.retry_models()
        health = self.store.model_health()
        self.assertEqual((health["pending"], health["retrying"], health["failed"]), (0, 0, 1))
        self.assertEqual(health["worker_error"], "synthetic unavailable")
        job = self.store.model_job()
        self.assertEqual(job["created_at"], created - 300)
        self.assertEqual(job["attempts"], 3)
        self.store.model_finish(job, {"is_notice": False, "priority": None, "category": "非相关",
                                     "reason": "Synthetic successful classification", "needs_review": False, "resolved": False})
        self.assertEqual(self.store.model_health()["worker_error"], "")
        self.assertEqual(self.store.model_counts(), {"done": 1})

    def test_done_job_does_not_contribute_retry_error_or_old_age(self):
        self.store.record(ordinary_mail(), None, True)
        job = self.store.model_job()
        self.store.model_failure(job, "synthetic error")
        self.store.model_finish(job, {"is_notice": False, "priority": None, "category": "非相关",
                                     "reason": "Synthetic API-only notice", "needs_review": False, "resolved": False})
        self.assertEqual(self.store.model_counts(), {"done": 1})
        self.assertEqual(self.store.model_health(), {"pending": 0, "retrying": 0, "failed": 0,
                                                   "oldest_pending_age_seconds": 0, "worker_error": ""})

    def test_legacy_schema_migrates_unfinished_scan_time_and_preserves_done_dedup(self):
        self.store.db.close()
        self.path.unlink()
        old_scan = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE seen (id TEXT PRIMARY KEY,scanned_at TEXT NOT NULL);
                CREATE TABLE model_jobs (id TEXT PRIMARY KEY,message TEXT NOT NULL,priority TEXT NOT NULL,
                    attempts INTEGER DEFAULT 0,next_at REAL DEFAULT 0,status TEXT DEFAULT 'pending',error TEXT DEFAULT '');
            """)
            db.execute("INSERT INTO seen VALUES ('old-pending',?)", (old_scan,))
            db.execute("INSERT INTO model_jobs VALUES (?,?,?,?,?,?,?)", (
                "old-pending", json.dumps(ordinary_mail("old-pending")), "P3", 1, 0, "pending", "synthetic persisted failure"))
            db.execute("INSERT INTO model_jobs VALUES (?,?,?,?,?,?,?)", (
                "unknown-time", json.dumps(ordinary_mail("unknown-time")), "P3", 0, 0, "pending", ""))
            db.execute("INSERT INTO seen VALUES ('old-done',?)", (old_scan,))
            db.execute("INSERT INTO model_jobs VALUES ('old-done','{}','P3',0,0,'done','')")
        db.close()
        before = time.time()
        self.store = Store(self.path)
        rows = {row["id"]: dict(row) for row in self.store.db.execute("SELECT * FROM model_jobs")}
        self.assertAlmostEqual(rows["old-pending"]["created_at"], datetime.fromisoformat(old_scan).timestamp())
        self.assertGreaterEqual(rows["unknown-time"]["created_at"], before)
        self.assertTrue(self.store.has_seen("old-done"))
        self.assertTrue(self.store.has_model_record("old-done"))
        self.assertEqual(self.store.model_counts(), {"done": 1, "pending": 2})
        health = self.store.model_health()
        self.assertEqual(health["retrying"], 1)
        self.assertEqual(health["worker_error"], "synthetic persisted failure")
        self.assertGreaterEqual(health["oldest_pending_age_seconds"], 600)
        self.assertEqual(rows["old-pending"]["source_priority"], 10)
        self.assertEqual(rows["old-done"]["source_priority"], 10)
        self.store.record(ordinary_mail("old-done"), None, True, model_source_priority=0)
        self.assertEqual(self.store.model_counts(), {"done": 1, "pending": 2})
        done = self.store.db.execute("SELECT * FROM model_jobs WHERE id='old-done'").fetchone()
        self.assertEqual((done["status"], done["message"], done["source_priority"]), ("done", "{}", 10))


if __name__ == "__main__":
    unittest.main()
