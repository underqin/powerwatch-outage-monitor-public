import base64
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from app import create_server
from monitor.classifier import Classifier
from monitor.config import MAILBOX, validate_config
from monitor.gmail import Gmail, SCOPE
from monitor.http_client import ApiError
from monitor.llm import ModelClassifier
from monitor.mail import parse_gmail
from monitor.notifications import dispatch_one
from monitor.service import Monitor
from monitor.store import Store, now
from tests.legacy_records import seed_legacy_notice


def message(id="m1", subject="Google Cloud TPU power outage", body="Power lost unexpectedly.", sender="TAM <sender-2@example.test>"):
    return {"id": id, "thread_id": "thread1", "subject": subject, "sender": sender,
            "body": body, "received_at": now(), "labels": ["INBOX"], "demo": False}


def raw_mail(msg):
    mail = EmailMessage()
    mail["Subject"], mail["From"] = msg["subject"], msg["sender"]
    mail.set_content(msg["body"])
    return {"id": msg["id"], "threadId": msg["thread_id"], "internalDate": "1790900000000", "labelIds": msg["labels"],
            "raw": base64.urlsafe_b64encode(mail.as_bytes()).decode().rstrip("=")}


def model_result(notice=True, priority="P0", category="突发停电", reason="邮件明确通知 TPU 电力中断", resolved=False):
    return {"is_notice": notice, "priority": priority, "category": category,
            "reason": reason, "needs_review": False, "resolved": resolved}


class ClassifierTests(unittest.TestCase):
    def setUp(self):
        self.classifier = Classifier()

    def test_priorities_and_non_notice(self):
        cases = [
            ("Google Cloud TPU scheduled maintenance", "Hardware update next week", None),
            ("TPU 计划性限电通知", "提前五天通知", "P0"),
            ("Google TPU emergency power curtailment", "Flooding, shutdown in 20 minutes", "P0"),
            ("TPU unplanned power outage", "Emergency shutdown", "P0"),
            ("GCP power interruption", "", "P0"),
            ("谷歌机房断电通知", "台风导致供电中断，请立即保存训练进度", "P0"),
            ("Google data center power outage", "Unplanned shutdown", "P0"),
            ("[Action Required] Migrate API", "Prevent application downtime for Google Cloud API", None),
            ("[Correction] [Action Required] Review project settings and enable APIs by Jan 1, 2027",
             "Hello Google Cloud customer. Data Cloud agents billing starts Jan 1. To maintain continuous access, enable the Data Analytics API with Gemini. Active billing avoids service interruptions.", None),
            ("Google Cloud scheduled maintenance for Apigee", "Software gateway update", None),
            ("[Action Required] Enable API", "Google data center emergency power outage. TPU will be shut down in 20 minutes.", "P0"),
            ("Home power outage", "My apartment lost electricity", None),
        ]
        for subject, body, priority in cases:
            with self.subTest(subject=subject):
                result = self.classifier.classify(message(subject=subject, body=body))
                self.assertEqual(result["priority"] if result else None, priority)

    def test_forwarder_and_negation_need_review(self):
        result = self.classifier.classify(message(subject="请立即处理", body="供电故障，20分钟后关闭电源"), ["sender-2@example.test"])
        self.assertEqual(result["priority"], "P0")
        self.assertTrue(result["sender_match"])
        result = self.classifier.classify(message(body="TPU will not lose power. No power outage is expected."))
        self.assertTrue(result["needs_review"])

    def test_recovery_does_not_create_active_outage(self):
        result = self.classifier.classify(message(subject="Resolved: TPU power outage", body="Previous emergency shutdown"))
        self.assertEqual(result["status"], "resolved")
        result = self.classifier.classify(message(subject="TPU power outage not yet resolved"))
        self.assertEqual(result["status"], "new")

    def test_brandless_forwarded_joined_workloads_in_is_automatic_p0(self):
        result = self.classifier.classify(message(subject="Capacity update", sender="unknown@example.com",
            body=("We are actively responding to a curtailment request; It is possible all of your capacity "
                  "optimized workloadsin <zone(s), cell(s)> will be shed within the next 5-30 minutes."
                  "We cannot identify at this time how much capacity will be shed or an expected resolution time.")))
        self.assertEqual(result["priority"], "P0")
        self.assertFalse(result["sender_match"])
        self.assertFalse(result["needs_review"])
        self.assertTrue(result["matched_keywords"]["capacity_shedding"])
        self.assertEqual(result["power_details"]["scope_extent"], "potentially_all")
        self.assertEqual(result["power_details"]["start_window_minutes"], {"min": 5, "max": 30})
        self.assertEqual(result["power_details"]["zones"], [])

    def test_capacity_template_joined_preposition_does_not_accept_other_word_suffixes(self):
        pattern = self.classifier.rules["capacity_shedding"]
        self.assertIsNotNone(pattern.search("capacity optimized workloadsin us-central2-b will be shed"))
        self.assertIsNone(pattern.search("capacity optimized workloadsinfrastructure will be shed"))


class MimeTests(unittest.TestCase):
    def test_html_and_attached_forwarded_mail(self):
        inner = EmailMessage()
        inner["Subject"] = "TPU 停电"
        inner.set_content("Google Cloud TPU 突发停电，请立即保存任务。")
        outer = EmailMessage()
        outer["Subject"] = "Fwd: Google 通知"
        outer.set_content("<html><style>ignore</style><p>请看转发邮件</p><script>evil()</script></html>", subtype="html")
        outer.add_attachment(inner)
        data = raw_mail(message())
        data["raw"] = base64.urlsafe_b64encode(outer.as_bytes()).decode()
        parsed = parse_gmail(data)
        self.assertIn("突发停电", parsed["body"])
        self.assertNotIn("evil()", parsed["body"])
        self.assertNotIn("ignore", parsed["body"])

    def test_alternatives_are_not_duplicated(self):
        mail = EmailMessage()
        mail.set_content("TPU power outage")
        mail.add_alternative("<p>TPU power outage</p>", subtype="html")
        data = raw_mail(message())
        data["raw"] = base64.urlsafe_b64encode(mail.as_bytes()).decode()
        self.assertEqual(parse_gmail(data)["body"].count("power outage"), 1)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "state.sqlite3"
        self.store = Store(self.path)
        self.classifier = Classifier()

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def test_dedup_cursor_and_queue_survive_restart(self):
        msg = message()
        result = self.classifier.classify(msg)
        self.store.record(msg, result, True)
        self.store.record(msg, result, True)
        self.store.set("history_id", "100")
        self.store.db.close()
        self.store = Store(self.path)
        self.assertEqual(len(self.store.events()), 1)
        self.assertEqual(self.store.model_counts(), {"pending": 1})
        self.assertEqual(self.store.outbox_counts(), {"pending": 1})
        self.assertEqual(self.store.get("history_id"), "100")

    def test_model_catches_no_keyword_notice(self):
        msg = message(subject="Please save your progress", body="The accelerator fleet will be de-energized shortly.")
        self.store.record(msg, None, True)
        self.store.model_finish(self.store.model_job(), model_result())
        self.assertEqual(self.store.events()[0]["priority"], "P0")
        self.assertEqual(self.store.model_counts(), {"done": 1})
        self.assertEqual(self.store.outbox_counts(), {"pending": 1})

    def test_model_cannot_silently_suppress_rule_alert(self):
        msg = message()
        self.store.record(msg, self.classifier.classify(msg), True)
        self.store.update_status(msg["id"], "acknowledged")
        self.store.model_finish(self.store.model_job(), model_result(False, None, "非相关", "认为这是历史引用"))
        event = self.store.events()[0]
        self.assertEqual(event["priority"], "P0")
        self.assertEqual(event["status"], "acknowledged")
        self.assertTrue(event["needs_review"])

    def test_failures_are_retained_and_retryable(self):
        self.store.record(message(), None, True)
        job = self.store.model_job()
        for attempt in range(3):
            job["attempts"] = attempt
            self.store.model_failure(job, "rate limit")
        self.assertEqual(self.store.model_counts(), {"failed": 1})
        self.assertEqual(self.store.failed_models()[0]["message"]["id"], "m1")
        self.store.retry_models()
        self.assertEqual(self.store.model_counts(), {"failed": 1})
        retried = self.store.model_job()
        self.assertEqual((retried['attempts'], retried['error']), (3, 'rate limit'))
        self.store.model_finish(retried, model_result(False, None, "非相关", "普通公告"))
        self.assertEqual(self.store.model_counts(), {"done": 1})

    def test_model_recovery_cannot_silently_close_rule_alert(self):
        msg = message()
        self.store.record(msg, self.classifier.classify(msg), True)
        self.store.model_finish(self.store.model_job(), model_result(resolved=True))
        self.assertEqual(self.store.events()[0]["status"], "new")
        self.assertTrue(self.store.events()[0]["needs_review"])

    def test_model_p0_cannot_upgrade_historical_out_of_scope_notice(self):
        msg = message(subject='TPU scheduled power outage', body='Planned window')
        seed_legacy_notice(self.store, msg, 'P1', model_status='pending')
        before = dict(self.store.db.execute("SELECT * FROM events WHERE id='m1'").fetchone())
        queues = [dict(row) for row in self.store.db.execute('SELECT * FROM outbox')]
        self.store.model_finish(self.store.model_job(), model_result())
        self.assertEqual(self.store.events(), [])
        self.assertEqual(dict(self.store.db.execute("SELECT * FROM events WHERE id='m1'").fetchone()), before)
        self.assertEqual([dict(row) for row in self.store.db.execute('SELECT * FROM outbox')], queues)

    def test_outbox_delivery_and_retry(self):
        msg = message()
        self.store.record(msg, self.classifier.classify(msg))
        class Adapter:
            def __init__(self): self.keys = []
            def send(self, payload, *, idempotency_key):
                self.keys.append(idempotency_key)
                self.priority = payload["priority"]
        adapter = Adapter()
        self.assertTrue(dispatch_one(self.store, adapter))
        self.assertFalse(dispatch_one(self.store, adapter))
        self.assertEqual(adapter.keys, ["m1:P0"])
        self.assertEqual(self.store.outbox_counts(), {"delivered": 1})
        msg = message(id="m2")
        self.store.record(msg, self.classifier.classify(msg))
        class Broken:
            def send(self, *args, **kwargs): raise RuntimeError("contains-secret")
        dispatch_one(self.store, Broken())
        self.assertEqual(self.store.outbox_counts()["pending"], 1)
        row = self.store.db.execute("SELECT * FROM outbox WHERE event_id='m2'").fetchone()
        self.assertEqual(row["attempts"], 1)
        self.assertNotIn("secret", row["error"])

    def test_demo_excluded_from_counts_and_outbox(self):
        msg = message(id="demo-P0")
        msg["demo"] = True
        self.store.record(msg, self.classifier.classify(msg))
        self.assertEqual(self.store.counts(), {"scanned": 0, "active": {}})
        self.assertEqual(self.store.outbox_counts(), {})
        self.store.clear_demo()
        self.assertFalse(self.store.has_seen("demo-P0"))

    def test_human_exclusion_cancels_pending_and_survives_model_replay(self):
        msg = message()
        self.store.record(msg, self.classifier.classify(msg), True)
        self.store.update_status(msg["id"], "excluded", "用户确认这是 API 配置通知")
        self.assertEqual(self.store.events(), [])
        self.assertEqual(self.store.events(excluded=True)[0]["status"], "excluded")
        self.assertEqual(self.store.counts()["active"], {})
        self.assertEqual(self.store.outbox_counts(), {"cancelled": 1})
        self.assertFalse(self.store.outbox_job())
        self.store.model_finish(self.store.model_job(), model_result())
        self.assertEqual(self.store.events(), [])
        self.assertEqual(self.store.model_counts(), {"done": 1})
        self.store.update_status(msg["id"], "new")
        self.assertEqual(self.store.events()[0]["status"], "new")
        # Restoring creates one new immutable version; old cancellation is audited.
        self.assertEqual(self.store.outbox_counts(), {"cancelled": 1, "pending": 1})

    def test_exclusion_does_not_erase_delivery_history(self):
        msg = message()
        self.store.record(msg, self.classifier.classify(msg))
        self.store.outbox_finish(self.store.outbox_job()["key"])
        self.store.update_status(msg["id"], "excluded")
        self.assertEqual(self.store.outbox_counts(), {"delivered": 1})


class FakeGmail:
    connected = True
    def __init__(self):
        self.profile_id = "100"
        self.messages = {"m1": raw_mail(message())}
        self.calls, self.history_pages = [], [{"historyId": "101", "history": []}]
        self.message_calls = []
        self.label_calls = []
        self.list_pages = None
        self.failure = None
    def profile(self): return {"emailAddress": MAILBOX, "historyId": self.profile_id}
    def message(self, id):
        self.message_calls.append(id)
        if self.failure: raise self.failure
        return self.messages[id]
    def message_labels(self, id):
        self.label_calls.append(id)
        if self.failure: raise self.failure
        return {"id": id, "labelIds": self.messages[id]["labelIds"]}
    def get(self, path, **params):
        self.calls.append((path, params))
        if path == "/messages":
            if self.list_pages is not None:
                result = self.list_pages.pop(0)
                if isinstance(result, Exception): raise result
                return result
            return {"messages": [{"id": id} for id in self.messages]}
        result = self.history_pages.pop(0)
        if isinstance(result, Exception): raise result
        return result


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "test.sqlite3")
        self.gmail = FakeGmail()
        self.monitor = Monitor(Path(self.temp.name), self.store, self.gmail)
        self.store.set("full_sync_complete", "1")
        self.store.set("inventory_checked_at", now())
    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def test_full_sync_uses_pre_scan_baseline(self):
        self.monitor.sync()
        self.assertEqual(self.store.get("history_id"), "100")
        self.assertEqual(len(self.store.events()), 1)
        self.assertEqual(self.gmail.calls[0][0], "/messages")

    def test_history_pagination_and_dedup(self):
        self.store.set("history_id", "99")
        added = {"messagesAdded": [{"message": {"id": "m1"}}]}
        self.gmail.history_pages = [{"history": [added], "historyId": "101", "nextPageToken": "next"}, {"history": [added], "historyId": "102"}]
        self.monitor.sync()
        self.assertEqual(self.store.get("history_id"), "102")
        self.assertEqual(len(self.store.events()), 1)
        self.assertEqual(self.gmail.calls[1][1]["pageToken"], "next")

    def test_failure_does_not_advance_cursor(self):
        self.store.set("history_id", "99")
        self.gmail.history_pages = [{"historyId": "105", "history": [{"messagesAdded": [{"message": {"id": "m1"}}]}]}]
        self.gmail.failure = ApiError(503)
        with self.assertRaises(ApiError): self.monitor.sync()
        self.assertEqual(self.store.get("history_id"), "99")
        self.assertFalse(self.store.has_seen("m1"))

    def test_expired_cursor_recovers_long_downtime(self):
        old = datetime.now(timezone.utc) - timedelta(days=30)
        self.store.set("last_success", old.isoformat())
        self.store.set("history_id", "1")
        self.gmail.history_pages = [ApiError(404)]
        self.monitor.sync()
        self.assertNotIn("q", self.gmail.calls[-1][1])
        self.assertEqual(self.gmail.calls[-1][1]["includeSpamTrash"], "true")
        self.assertEqual(self.store.get("history_id"), "100")

    def test_opt_in_recent_sync_recovers_since_last_success(self):
        old = datetime.now(timezone.utc) - timedelta(days=30)
        self.monitor.config["sync_all_mail"] = False
        self.store.set("last_success", old.isoformat())
        self.monitor.sync(full=True)
        query = self.gmail.calls[-1][1]["q"]
        cutoff = int(query.split()[0].split(":")[1])
        self.assertLessEqual(cutoff, int(old.timestamp()))

    def test_unmatched_mail_still_enters_model_queue(self):
        self.monitor.model["enabled"] = True
        self.gmail.messages["m1"] = raw_mail(message(subject="Important update", body="Save your progress immediately"))
        self.monitor.sync()
        self.assertEqual(self.store.events(), [])
        self.assertEqual(self.store.model_counts(), {"pending": 1})

    def test_repeat_scans_skip_pending_done_and_failed_model_jobs(self):
        self.monitor.model["enabled"] = True
        for status in ("pending", "done", "failed"):
            with self.subTest(status=status):
                msg = message(id=status, subject="Ordinary update", body="No infrastructure impact")
                self.gmail.messages[status] = raw_mail(msg)
                self.monitor.ingest(status)
                job = dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id=?", (status,)).fetchone())
                if status == "done":
                    self.store.model_finish(job, model_result(False, None, "非相关", "普通公告"))
                elif status == "failed":
                    job["attempts"] = 2
                    self.store.model_failure(job, "rate limit")
                self.monitor.ingest(status)
                self.monitor.ingest(status)
                self.assertEqual(self.gmail.message_calls.count(status), 1)
                row = self.store.db.execute("SELECT status,attempts,message FROM model_jobs WHERE id=?", (status,)).fetchone()
                self.assertEqual(row["status"], status)
                if status == "done":
                    self.assertEqual(row["message"], "{}")
                if status == "failed":
                    self.assertEqual(row["attempts"], 3)

    def test_completed_negative_mail_not_requeued_after_restart_or_full_scan(self):
        self.monitor.model["enabled"] = True
        self.monitor.sync(full=True)
        self.store.model_finish(self.store.model_job(), model_result(False, None, "非相关", "普通公告"))
        self.store.db.close()
        self.store = Store(Path(self.temp.name) / "test.sqlite3")
        self.monitor = Monitor(Path(self.temp.name), self.store, self.gmail)
        self.monitor.model["enabled"] = True
        self.monitor.sync(full=True)
        self.monitor.sync(full=True)
        self.assertEqual(self.gmail.message_calls, ["m1"])
        self.assertEqual(self.store.model_counts(), {"done": 1})
        self.assertIsNone(self.store.model_job())

    def test_rule_only_scan_backfills_model_once_and_retry_keeps_failure_evidence(self):
        self.monitor.ingest("m1")
        self.assertEqual(self.store.model_counts(), {})
        self.monitor.model["enabled"] = True
        self.monitor.sync(full=True)
        self.monitor.sync(full=True)
        self.assertEqual(self.gmail.message_calls, ["m1"])
        self.assertEqual(self.store.model_counts(), {"pending": 1})
        job = self.store.model_job()
        job["attempts"] = 2
        self.store.model_failure(job, "rate limit")
        self.monitor.sync(full=True)
        self.assertEqual(self.store.model_counts(), {"failed": 1})
        self.store.retry_models()
        self.monitor.sync(full=True)
        self.assertEqual(self.gmail.message_calls, ["m1"])
        self.assertEqual(self.store.model_counts(), {"failed": 1})
        self.assertEqual(self.store.model_job()["attempts"], 3)
        self.assertEqual(self.store.model_job()["error"], "rate limit")

    def test_all_history_pages_and_all_folders_cached_without_alerting_outgoing_mail(self):
        self.monitor.model["enabled"] = True
        folders = {"inbox": ["INBOX"], "archive": [], "spam": ["SPAM"],
                   "sent": ["SENT"], "draft": ["DRAFT"], "trash": ["TRASH"],
                   "self": ["SENT", "INBOX"]}
        self.gmail.messages = {key: raw_mail(dict(message(id=key), labels=labels)) for key, labels in folders.items()}
        self.gmail.list_pages = [{"messages": [{"id": key} for key in list(folders)[:3]], "nextPageToken": "next"},
                                 {"messages": [{"id": key} for key in list(folders)[3:]]}]
        self.monitor.sync(full=True)
        self.assertEqual(self.store.mail_counts()["total"], 7)
        self.assertEqual(self.store.mail_counts()["monitor_eligible"], 4)
        self.assertEqual({event["id"] for event in self.store.events()}, {"inbox", "archive", "spam", "self"})
        self.assertEqual(self.store.model_counts(), {"pending": 4})
        self.assertTrue(next(e for e in self.store.events() if e["id"] == "spam")["needs_review"])
        self.assertNotIn("q", self.gmail.calls[0][1])
        self.assertEqual(self.gmail.calls[1][1]["pageToken"], "next")
        self.assertEqual(self.store.get("full_sync_complete"), "1")
        self.assertEqual(self.store.get("inventory_count"), "7")

    def test_old_completed_mail_missing_cache_is_backfilled_without_model_requeue(self):
        self.store.db.execute("INSERT INTO seen VALUES ('m1',?)", (now(),))
        self.store.db.execute("INSERT INTO model_jobs(id,message,priority,status) VALUES ('m1','{}','P3','done')")
        self.store.db.commit()
        self.monitor.model["enabled"] = True
        self.store.set("full_sync_complete", "0")
        self.monitor.sync()
        self.assertIn("Power lost", self.store.mail_detail("m1")["body"])
        self.assertEqual(self.store.model_counts(), {"done": 1})
        self.assertIsNone(self.store.model_job())
        self.assertEqual(self.gmail.message_calls, ["m1"])

    def test_trash_restore_classifies_once_and_later_label_changes_do_not_call_model(self):
        self.monitor.model["enabled"] = True
        self.gmail.messages["m1"]["labelIds"] = ["TRASH"]
        self.monitor.sync(full=True)
        self.assertEqual(self.store.model_counts(), {})
        self.gmail.messages["m1"]["labelIds"] = ["INBOX", "UNREAD"]
        self.gmail.history_pages = [{"historyId": "102", "history": [{"labelsRemoved": [{"message": {"id": "m1"}, "labelIds": ["TRASH"]}]}]}]
        self.monitor.sync()
        self.assertEqual(self.store.model_counts(), {"pending": 1})
        self.assertEqual(self.store.mail_counts()["inbox"], 1)
        self.store.model_finish(self.store.model_job(), model_result())
        self.gmail.messages["m1"]["labelIds"] = []
        self.gmail.history_pages = [{"historyId": "103", "history": [{"labelsRemoved": [{"message": {"id": "m1"}, "labelIds": ["INBOX"]}]}]}]
        self.monitor.sync()
        self.assertEqual(self.store.mail_counts()["archived"], 1)
        self.assertEqual(self.store.model_counts(), {"done": 1})
        self.assertEqual(self.gmail.message_calls, ["m1"])

    def test_permanent_delete_updates_inventory_and_retains_classification_audit(self):
        self.monitor.ingest("m1")
        self.store.set("history_id", "99")
        self.gmail.history_pages = [{"historyId": "103", "history": [{"messagesDeleted": [{"message": {"id": "m1"}}]}]}]
        self.monitor.sync()
        self.assertEqual(self.store.mail_counts()["total"], 0)
        self.assertEqual(self.store.mail_counts()["deleted"], 1)
        self.assertEqual(self.store.get("history_id"), "103")
        self.assertTrue(self.store.has_seen("m1"))

    def test_full_listing_failure_never_reconciles_partial_inventory_or_advances_cursor(self):
        self.monitor.ingest("m1")
        self.store.set("history_id", "99")
        self.gmail.list_pages = [{"messages": [], "nextPageToken": "next"}, ApiError(503)]
        with self.assertRaises(ApiError): self.monitor.sync(full=True)
        self.assertEqual(self.store.get("history_id"), "99")
        self.assertEqual(self.store.get("full_sync_complete"), "0")
        self.assertEqual(self.store.mail_counts()["total"], 1)

    def test_history_second_page_failure_replays_without_model_duplicates(self):
        self.monitor.model["enabled"] = True
        self.store.set("history_id", "99")
        added = {"messagesAdded": [{"message": {"id": "m1"}}]}
        self.gmail.history_pages = [{"history": [added], "nextPageToken": "next", "historyId": "101"}, ApiError(503)]
        with self.assertRaises(ApiError): self.monitor.sync()
        self.assertEqual(self.store.get("history_id"), "99")
        self.gmail.history_pages = [{"history": [added], "historyId": "103"}]
        self.monitor.sync()
        self.assertEqual(self.store.get("history_id"), "103")
        self.assertEqual(self.store.model_counts(), {"pending": 1})
        self.assertEqual(self.gmail.message_calls, ["m1"])

    def test_arrival_during_full_scan_in_same_thread_is_caught_by_next_history(self):
        self.monitor.sync(full=True)
        self.gmail.messages["m2"] = raw_mail(message(id="m2"))
        self.gmail.history_pages = [{"historyId": "104", "history": [{"messagesAdded": [{"message": {"id": "m2"}}]}]}]
        self.monitor.sync()
        self.assertEqual({row["id"] for row in self.store.mails_page()["items"]}, {"m1", "m2"})
        self.assertEqual(self.store.get("history_id"), "104")

    def test_deleted_between_listing_and_fetch_does_not_create_model_job(self):
        self.monitor.model["enabled"] = True
        self.gmail.failure = ApiError(404)
        self.monitor.sync(full=True)
        self.assertEqual(self.store.mail_counts()["total"], 0)
        self.assertEqual(self.store.model_counts(), {})
        self.assertEqual(self.store.get("history_id"), "100")

    def test_stop_during_full_scan_keeps_cursor_and_completion_incomplete(self):
        self.store.set("history_id", "99")
        self.monitor.stop_event.set()
        with self.assertRaises(ValueError): self.monitor.sync(full=True)
        self.assertEqual(self.store.get("history_id"), "99")
        self.assertEqual(self.store.get("full_sync_complete"), "0")


class OAuthTests(unittest.TestCase):
    mailbox = "monitor@example.test"

    def setUp(self):
        mailbox_config = patch("monitor.gmail.MAILBOX", self.mailbox)
        mailbox_config.start()
        self.addCleanup(mailbox_config.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.gmail = Gmail(Path(self.temp.name), "http://127.0.0.1:8765/")
        self.gmail.import_credentials({"installed": {"client_id": "test.apps.googleusercontent.com", "client_secret": "dummy"}})
    def tearDown(self): self.temp.cleanup()

    def test_pkce_scope_and_state(self):
        params = parse_qs(urlsplit(self.gmail.auth_url()).query)
        self.assertEqual(params["scope"], [SCOPE])
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertEqual(params["login_hint"], [self.mailbox])
        with self.assertRaises(ValueError): self.gmail.complete_auth("wrong-state", "code")
        self.assertFalse(self.gmail.connected)

    def test_auth_requires_configured_mailbox(self):
        with patch("monitor.gmail.MAILBOX", ""), self.assertRaisesRegex(ValueError, "POWERWATCH_MAILBOX"):
            self.gmail.auth_url()
        self.assertIsNone(self.gmail.pending)

    def test_web_credentials_and_exact_redirect(self):
        value = {"web": {"client_id": "web-test.apps.googleusercontent.com", "client_secret": "dummy",
                         "redirect_uris": ["http://127.0.0.1:8765/"]}}
        self.gmail.import_credentials(value)
        params = parse_qs(urlsplit(self.gmail.auth_url()).query)
        self.assertEqual(params["client_id"], [value["web"]["client_id"]])
        self.assertEqual(params["redirect_uri"], ["http://127.0.0.1:8765/"])
        self.assertEqual(params["scope"], [SCOPE])
        for invalid in [
            {"web": {**value["web"], "redirect_uris": ["http://localhost:8765/"]}},
            {"web": {**value["web"], "client_secret": ""}},
            {**value, "installed": value["web"]},
        ]:
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError): self.gmail.import_credentials(invalid)
        self.assertEqual(self.gmail.credentials()["client_id"], value["web"]["client_id"])

    def test_wrong_account_rejected_and_state_consumed(self):
        state = parse_qs(urlsplit(self.gmail.auth_url()).query)["state"][0]
        token = {"scope": SCOPE, "refresh_token": "fake", "access_token": "fake"}
        with patch("monitor.gmail.request_json", side_effect=[token, {"emailAddress": "other@example.com"}]):
            with self.assertRaises(ValueError): self.gmail.complete_auth(state, "code")
        self.assertFalse(self.gmail.connected)
        self.assertFalse((Path(self.temp.name) / "token.json").exists())
        with self.assertRaises(ValueError): self.gmail.complete_auth(state, "code")

    def test_refresh_revocation_disconnects(self):
        self.gmail.token = {"refresh_token": "fake", "email": MAILBOX, "expires_at": 0}
        with patch("monitor.gmail.request_json", side_effect=ApiError(400, "invalid_grant")):
            with self.assertRaises(ValueError): self.gmail.access_token()
        self.assertFalse(self.gmail.connected)


class ModelTests(unittest.TestCase):
    def test_model_contract_rejects_non_p0_levels_and_categories(self):
        classifier = ModelClassifier({"base_url":"https://example.com/v1", "api_key":"fake", "model":"test"})
        for priority, category in (("P1", "计划性限电"), ("P2", "常规维护"),
                                   ("P1", "突发停电"), ("P2", "疑似停电"),
                                   ("P0", "计划性限电"), ("P0", "常规维护")):
            with self.subTest(priority=priority, category=category):
                response = {"choices":[{"finish_reason":"stop", "message":{"content":
                    json.dumps(model_result(priority=priority, category=category))}}]}
                with patch("monitor.llm.request_json", return_value=response):
                    with self.assertRaises(ValueError):
                        classifier.classify(message())

    def test_contract_payload_and_invalid_response(self):
        classifier = ModelClassifier({"base_url":"https://example.com/v1", "api_key":"fake", "model":"test"})
        response = {"choices":[{"finish_reason":"stop", "message":{"content":json.dumps(model_result())}}]}
        with patch("monitor.llm.request_json", return_value=response) as request:
            result = classifier.classify(message(body="x" * 30000))
            self.assertEqual(result["priority"], "P0")
            data = json.loads(request.call_args.kwargs["payload"]["messages"][1]["content"])
            self.assertEqual(len(data["body"]), 30000)
            self.assertEqual(request.call_args.args[0], "https://example.com/v1/chat/completions")
        response["choices"][0]["message"]["content"] = '{"is_notice":"true"}'
        with patch("monitor.llm.request_json", return_value=response):
            with self.assertRaises(ValueError): classifier.classify(message())

    def test_gemini_compatibility_and_key_not_in_url(self):
        classifier = ModelClassifier({"base_url":"https://generativelanguage.googleapis.com/v1beta/openai", "api_key":"gemini-test-key", "model":"gemini-3.8-flash"})
        response = {"choices":[{"finish_reason":"stop", "message":{"content":json.dumps(model_result(False, None, "非相关", "API 配置通知，无供电影响"))}}]}
        with patch("monitor.llm.request_json", return_value=response) as request:
            self.assertFalse(classifier.classify(message())["is_notice"])
            self.assertNotIn("gemini-test-key", request.call_args.args[0])
            self.assertEqual(request.call_args.kwargs["headers"]["Authorization"], "Bearer gemini-test-key")
            self.assertEqual(request.call_args.kwargs["payload"]["reasoning_effort"], "low")


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.server = create_server(Path(self.temp.name), 0, start_workers=False)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.server.monitor.store.db.close()
        self.temp.cleanup()
    def read_state(self):
        with self.opener.open(self.url + "/api/state") as r: return json.load(r)
    def post(self, route, value, origin=None, token=None):
        headers={"Content-Type":"application/json", "Origin":origin or self.url}
        if token: headers["X-CSRF-Token"] = token
        req=urllib.request.Request(self.url+route,data=json.dumps(value).encode(),headers=headers)
        with self.opener.open(req) as r: return json.load(r)

    def test_origin_and_csrf_required(self):
        state = self.read_state()
        with self.assertRaises(urllib.error.HTTPError) as error: self.post("/api/demo", {})
        self.assertEqual(error.exception.code, 403)
        with self.assertRaises(urllib.error.HTTPError): self.post("/api/demo", {}, "https://evil.example", state["csrf_token"])
        self.post("/api/demo", {}, token=state["csrf_token"])
        self.assertEqual(len(self.read_state()["events"]), 3)
        self.assertEqual(self.read_state()["alert_priorities"], ["P0"])
        self.assertEqual(self.read_state()["notification_priorities"], ["P0"])

    def test_dns_rebinding_and_secrets_hidden(self):
        req = urllib.request.Request(self.url + "/api/state", headers={"Host":"evil.example"})
        with self.assertRaises(urllib.error.HTTPError) as error: self.opener.open(req)
        self.assertEqual(error.exception.code, 403)
        state = self.read_state()
        self.post("/api/settings", {"poll_seconds":30,"lookback_days":7,"trusted_senders":[],"model":{"api_key":"secret-api-key"}}, token=state["csrf_token"])
        self.assertNotIn("secret-api-key", json.dumps(self.read_state()))
        self.assertEqual((Path(self.temp.name) / "model.json").stat().st_mode & 0o777, 0o600)

    def test_rule_test_is_not_an_alert(self):
        state = self.read_state()
        result = self.post("/api/classify-test", {"subject":"TPU planned power curtailment", "body":"5 days notice"}, token=state["csrf_token"])
        self.assertEqual(result["rule"]["priority"], "P0")
        self.assertEqual(self.read_state()["events"], [])

    def test_mail_api_pages_ordinary_messages_and_serves_safe_detail(self):
        store = self.server.monitor.store
        for index in range(3):
            msg = message(id=f"mail-{index}", subject=f"Ordinary {index}", body="<script>alert('unsafe')</script>")
            store.record(msg, None, True)
            store.model_finish(store.model_job(), model_result(False, None, "非相关", "没有供电影响"))
        with urllib.request.urlopen(self.url + "/api/mails?page_size=2") as response:
            page = json.load(response)
        self.assertEqual((page["total"], page["pages"], len(page["items"])), (3, 2, 2))
        self.assertNotIn("body", page["items"][0])
        self.assertEqual(page["items"][0]["decision_label"], "非电力通知")
        with urllib.request.urlopen(self.url + "/api/mails/mail-1") as response:
            detail = json.load(response)
        self.assertIn("<script>", detail["body"])
        self.assertEqual(detail["model_result"]["reason"], "没有供电影响")
        self.assertEqual(self.read_state()["events"], [])
        self.assertEqual(self.read_state()["mail_counts"]["total"], 3)

    def test_invalid_mail_filter_and_missing_detail_return_json_errors(self):
        for path, code in (("/api/mails?folder=invalid", 400), ("/api/mails?page=not-a-number", 400), ("/api/mails/missing", 404)):
            with self.subTest(path=path):
                try:
                    urllib.request.urlopen(self.url + path)
                except urllib.error.HTTPError as error:
                    self.assertEqual(error.code, code)
                    self.assertIn("application/json", error.headers["Content-Type"])
                    self.assertIn("error", json.load(error))
                    error.close()
                else:
                    self.fail("应返回错误状态")


if __name__ == "__main__":
    unittest.main()
