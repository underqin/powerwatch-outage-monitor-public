"""Regression tests for durable Gmail discovery and independent background workers.

The fake only serves synthetic messages. Tests never read OAuth/model credentials or
make a network request; events make blocked listing/body requests deterministic.
"""

import base64
import tempfile
import threading
import time
import unittest
from collections import deque
from email.message import EmailMessage
from pathlib import Path

from monitor.config import MAILBOX
from monitor.http_client import ApiError
from monitor.service import Monitor
from monitor.store import Store, now


def synthetic_mail(message_id, labels=None):
    return {
        "id": message_id,
        "thread_id": "same-thread",
        "subject": "Google Cloud TPU emergency power outage",
        "sender": "Synthetic TAM <tam@example.com>",
        "body": "Google data center power was lost. TPU will shut down shortly.",
        "received_at": now(),
        "labels": ["INBOX"] if labels is None else labels,
        "demo": False,
    }


def raw_synthetic(message):
    mail = EmailMessage()
    mail["Subject"], mail["From"] = message["subject"], message["sender"]
    mail.set_content(message["body"])
    return {
        "id": message["id"], "threadId": message["thread_id"],
        "internalDate": "1790900000000", "labelIds": message["labels"],
        "raw": base64.urlsafe_b64encode(mail.as_bytes()).decode().rstrip("="),
    }


class IndependentFakeGmail:
    connected = True

    def __init__(self):
        self.lock = threading.RLock()
        self.messages = {}
        self.history_id = "100"
        self.history_records = []
        self.history_pages = deque()
        self.list_pages = deque()
        self.calls, self.body_calls, self.label_calls = [], [], []
        self.list_entered, self.list_release = threading.Event(), threading.Event()
        self.body_entered, self.body_release = threading.Event(), threading.Event()
        self.block_listing = False
        self.block_body_id = None
        self.body_errors = {}

    def add(self, message_id, *, history=False, labels=None):
        with self.lock:
            self.messages[message_id] = raw_synthetic(synthetic_mail(message_id, labels))
            if history:
                self.history_id = str(int(self.history_id) + 1)
                self.history_records.append({
                    "id": self.history_id,
                    "messagesAdded": [{"message": {"id": message_id, "threadId": "same-thread"}}],
                })

    def profile(self):
        with self.lock:
            return {"emailAddress": MAILBOX, "historyId": self.history_id,
                    "messagesTotal": len(self.messages), "threadsTotal": int(bool(self.messages))}

    def get(self, path, **params):
        with self.lock:
            self.calls.append((path, dict(params)))
        if path == "/messages":
            if self.block_listing:
                self.list_entered.set()
                if not self.list_release.wait(5):
                    raise ApiError(0, "test_listing_timeout")
            with self.lock:
                if self.list_pages:
                    result = self.list_pages.popleft()
                else:
                    result = {"messages": [{"id": message_id} for message_id in self.messages]}
        else:
            assert path == "/history", path
            with self.lock:
                if self.history_pages:
                    result = self.history_pages.popleft()
                else:
                    start = int(params["startHistoryId"])
                    result = {"historyId": self.history_id,
                              "history": [record for record in self.history_records if int(record["id"]) > start]}
        if isinstance(result, Exception):
            raise result
        return result

    def message(self, message_id):
        with self.lock:
            self.body_calls.append(message_id)
        if message_id == self.block_body_id:
            self.body_entered.set()
            if not self.body_release.wait(5):
                raise ApiError(0, "test_body_timeout")
        with self.lock:
            if message_id in self.body_errors:
                raise self.body_errors[message_id]
            if message_id not in self.messages:
                raise ApiError(404)
            return dict(self.messages[message_id])

    def message_labels(self, message_id):
        with self.lock:
            self.label_calls.append(message_id)
            if message_id not in self.messages:
                raise ApiError(404)
            return {"id": message_id, "labelIds": list(self.messages[message_id]["labelIds"])}


class LiveMonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.path = self.directory / "state.sqlite3"
        self.store = Store(self.path)
        self.gmail = IndependentFakeGmail()
        self.monitor = Monitor(self.directory, self.store, self.gmail)
        self.store.set("history_id", "100")
        self.store.set("full_sync_complete", "1")
        self.store.set("inventory_checked_at", now())
        self.running = False
        self.extra_threads = []

    def tearDown(self):
        self.gmail.list_release.set()
        self.gmail.body_release.set()
        self.monitor.stop_event.set()
        self.monitor.wake.set()
        if self.running:
            self.monitor.stop()
        for thread in self.extra_threads:
            thread.join(2)
        self.store.db.close()
        self.temp.cleanup()

    def eventually(self, predicate, *, timeout=2, message="condition did not become true"):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            threading.Event().wait(0.01)
        self.assertTrue(predicate(), message)

    def start_fast_workers(self):
        # Assign directly: production settings validation still enforces >=10 seconds.
        self.monitor.config["poll_seconds"] = 0.02
        self.running = True
        self.monitor.start()

    def processor_thread(self):
        def process():
            while not self.monitor.stop_event.is_set():
                if not self.monitor.process_gmail_one():
                    self.monitor.stop_event.wait(0.01)
        thread = threading.Thread(target=process, daemon=True)
        self.extra_threads.append(thread)
        thread.start()
        return thread

    def test_live_discovery_pages_enqueue_before_fetching_bodies(self):
        self.gmail.add("m1")
        self.gmail.add("m2")
        self.gmail.history_pages.extend([
            {"historyId": "101", "nextPageToken": "next", "history": [
                {"messagesAdded": [{"message": {"id": "m1"}}]}]},
            {"historyId": "102", "history": [
                {"messagesAdded": [{"message": {"id": "m2"}}]}]},
        ])
        self.monitor.live_sync()
        self.assertEqual(self.store.get("history_id"), "102")
        self.assertEqual(self.store.gmail_counts().get("pending", 0), 2)
        self.assertEqual(self.gmail.body_calls, [])
        self.assertEqual(self.gmail.calls[1][1]["pageToken"], "next")
        self.assertTrue(self.monitor.process_gmail_one())
        self.assertTrue(self.monitor.process_gmail_one())
        self.assertEqual(self.store.mail_counts()["total"], 2)
        self.assertFalse(self.monitor.process_gmail_one())

    def test_failed_second_history_page_keeps_cursor_and_replay_is_deduplicated(self):
        self.gmail.add("m1")
        self.gmail.add("m2")
        added = {"messagesAdded": [{"message": {"id": "m1"}}]}
        self.gmail.history_pages.extend([
            {"historyId": "101", "nextPageToken": "next", "history": [added]}, ApiError(503),
        ])
        with self.assertRaises(ApiError):
            self.monitor.live_sync()
        self.assertEqual(self.store.get("history_id"), "100")
        self.assertEqual(self.gmail.body_calls, [])
        self.gmail.history_pages.append({"historyId": "102", "history": [added,
            {"messagesAdded": [{"message": {"id": "m2"}}]}]})
        self.monitor.live_sync()
        self.assertEqual(self.store.get("history_id"), "102")
        self.assertEqual(self.store.gmail_counts().get("pending", 0), 2)
        self.monitor.process_gmail_one()
        self.monitor.process_gmail_one()
        self.assertCountEqual(self.gmail.body_calls, ["m1", "m2"])

    def test_one_body_failure_does_not_block_another_new_message(self):
        self.gmail.add("broken")
        self.gmail.add("fresh")
        self.gmail.body_errors["broken"] = ApiError(503)
        self.store.gmail_enqueue("broken")
        self.monitor.process_gmail_one()
        self.assertFalse(self.store.has_seen("broken"))
        health = self.store.gmail_health()
        self.assertEqual(health["retrying"], 1)
        self.assertEqual(health["live_retrying"], 1)
        self.assertEqual(health["live_pending"], 1)
        self.store.gmail_enqueue("fresh", priority=0)
        self.monitor.process_gmail_one()
        self.assertTrue(self.store.has_seen("fresh"))
        self.assertEqual(self.store.mail_detail("fresh")["event"]["priority"], "P0")
        self.assertFalse(self.store.has_seen("broken"))
        self.assertEqual(self.store.gmail_health()["live_retrying"], 1)

    def test_labels_refresh_does_not_repeat_completed_model_classification(self):
        self.gmail.add("m1")
        msg = synthetic_mail("m1")
        self.store.record(msg, None, True)
        self.store.model_finish(self.store.model_job(), {
            "is_notice": False, "priority": None, "category": "非相关", "reason": "synthetic negative",
            "needs_review": False, "resolved": False,
        })
        self.monitor.model["enabled"] = True
        self.gmail.messages["m1"]["labelIds"] = []
        self.store.gmail_enqueue("m1", refresh_labels=True)
        self.monitor.process_gmail_one()
        self.assertEqual(self.store.mail_counts()["archived"], 1)
        self.assertEqual(self.store.model_counts(), {"done": 1})
        self.assertIsNone(self.store.model_job())
        self.assertEqual(self.gmail.body_calls, [])
        self.assertEqual(self.gmail.label_calls, ["m1"])

    def test_started_live_poll_continues_while_history_listing_is_blocked(self):
        self.store.set("full_sync_complete", "0")
        self.gmail.block_listing = True
        self.start_fast_workers()
        self.assertTrue(self.gmail.list_entered.wait(2), "backfill worker did not start")
        self.gmail.add("fresh", history=True)
        self.eventually(lambda: self.store.get("history_id") == "101",
                        message="live history polling waited for the blocked full listing")
        self.eventually(lambda: self.store.has_seen("fresh"),
                        message="new-mail processing waited for the blocked full listing")
        self.assertFalse(self.gmail.list_release.is_set())
        self.assertEqual(self.store.get("full_sync_complete"), "0")

    def test_started_live_poll_continues_while_body_fetch_is_blocked(self):
        self.gmail.add("slow")
        self.gmail.block_body_id = "slow"
        self.store.gmail_enqueue("slow", priority=10)
        self.start_fast_workers()
        self.assertTrue(self.gmail.body_entered.wait(2), "body worker did not claim the slow email")
        self.gmail.add("fresh", history=True)
        self.eventually(lambda: self.store.get("history_id") == "101",
                        message="live polling waited for a blocked message body")
        self.assertFalse(self.gmail.body_release.is_set())
        self.gmail.body_release.set()
        self.eventually(lambda: self.store.has_seen("fresh"))

    def test_full_coverage_waits_for_enumerated_bodies_to_finish(self):
        self.gmail.add("slow")
        self.gmail.block_body_id = "slow"
        self.processor_thread()
        failures = []

        def backfill():
            try:
                self.monitor.backfill_sync()
            except Exception as error:
                failures.append(error)

        thread = threading.Thread(target=backfill, daemon=True)
        self.extra_threads.append(thread)
        thread.start()
        self.assertTrue(self.gmail.body_entered.wait(2))
        self.assertEqual(self.store.get("full_sync_complete"), "0",
                         "enumeration alone incorrectly declared full body coverage")
        self.assertTrue(thread.is_alive())
        self.gmail.body_release.set()
        thread.join(2)
        self.assertFalse(thread.is_alive(), "backfill did not finish after its body task completed")
        self.assertEqual(failures, [])
        self.assertEqual(self.store.get("full_sync_complete"), "1")
        self.assertTrue(self.store.has_seen("slow"))

    def test_backfill_does_not_revive_a_message_deleted_after_listing(self):
        self.store.cache_mail(synthetic_mail("ghost"))
        self.gmail.add("current")
        self.gmail.list_pages.append({"messages": [{"id": "ghost"}, {"id": "current"}]})
        self.processor_thread()
        self.monitor.backfill_sync()
        self.assertEqual(self.store.get("full_sync_complete"), "1")
        self.assertEqual(self.store.mail_counts()["total"], 1)
        self.assertFalse(self.store.mail_detail("ghost")["present"])
        self.assertEqual(self.store.mails_page()["items"][0]["id"], "current")

    def test_final_catchup_second_page_failure_keeps_full_coverage_incomplete(self):
        self.store.set("history_id", "99")
        self.gmail.add("current")
        self.gmail.history_pages.extend([
            {"historyId": "101", "nextPageToken": "next", "history": []}, ApiError(503),
        ])
        self.processor_thread()
        with self.assertRaises(ApiError):
            self.monitor.backfill_sync()
        self.assertTrue(self.store.has_seen("current"), "body work should have completed before catch-up")
        self.assertEqual(self.store.get("history_id"), "99")
        self.assertEqual(self.store.get("full_sync_complete"), "0")
        self.assertIsNone(self.monitor.last_check)
        history_calls = [params for route, params in self.gmail.calls if route == "/history"]
        self.assertEqual(history_calls[-1]["pageToken"], "next")

    def test_live_arrival_absent_from_full_listing_survives_generation_reconciliation(self):
        self.gmail.add("older")
        self.gmail.block_listing = True
        self.gmail.list_pages.append({"messages": [{"id": "older"}]})
        self.processor_thread()
        failures = []

        def backfill():
            try:
                self.monitor.backfill_sync()
            except Exception as error:
                failures.append(error)

        thread = threading.Thread(target=backfill, daemon=True)
        self.extra_threads.append(thread)
        thread.start()
        self.assertTrue(self.gmail.list_entered.wait(2))
        self.gmail.add("fresh", history=True)
        self.monitor.live_sync()
        self.eventually(lambda: self.store.has_seen("fresh"))
        self.assertFalse(self.gmail.list_release.is_set())
        self.gmail.list_release.set()
        thread.join(2)
        self.assertFalse(thread.is_alive(), "full generation did not finish")
        self.assertEqual(failures, [])
        self.assertEqual(self.store.get("history_id"), "101")
        self.assertEqual(self.store.get("full_sync_complete"), "1")
        self.assertEqual({item["id"] for item in self.store.mails_page()["items"]}, {"older", "fresh"})
        self.assertTrue(self.store.mail_detail("fresh")["present"])
        self.assertEqual(self.gmail.body_calls.count("fresh"), 1)


class DurableGmailQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "state.sqlite3"
        self.store = Store(self.path)

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def test_live_jobs_take_priority_over_historical_body_jobs(self):
        self.store.gmail_enqueue("old", priority=10)
        self.store.gmail_enqueue("live", priority=0)
        job = self.store.gmail_claim()
        self.assertEqual(job["id"], "live")
        self.store.gmail_finish(job)
        job = self.store.gmail_claim()
        self.assertEqual(job["id"], "old")
        self.store.gmail_finish(job)
        self.assertIsNone(self.store.gmail_claim())

    def test_finish_of_older_claim_does_not_discard_a_concurrent_labels_update(self):
        self.store.gmail_enqueue("m1")
        older = self.store.gmail_claim()
        self.store.gmail_enqueue("m1", refresh_labels=True)
        self.store.gmail_finish(older)
        newer = self.store.gmail_claim()
        self.assertIsNotNone(newer, "older claim completion lost a newer labels change")
        self.assertEqual(newer["id"], "m1")
        self.assertTrue(newer["refresh_labels"])
        self.store.gmail_finish(newer)
        self.assertIsNone(self.store.gmail_claim())

    def test_permanent_delete_wins_over_a_body_response_already_in_flight(self):
        msg = synthetic_mail("m1")
        self.store.cache_mail(msg)
        self.store.gmail_enqueue("m1", refresh_labels=True)
        task = self.store.gmail_claim()
        self.store.mark_mail_deleted("m1")
        # A response started before deletion finishes after the history deletion.
        self.store.cache_mail(msg)
        self.store.gmail_finish(task)
        self.assertFalse(self.store.mail_detail("m1")["present"])
        self.assertEqual(self.store.mail_counts()["total"], 0)

    def test_permanent_delete_resolves_pending_failed_and_late_failure_without_erasing_audit(self):
        classifier = Monitor(Path(self.temp.name), self.store, IndependentFakeGmail()).classifier
        for message_id in ("failed", "processing", "pending"):
            message = synthetic_mail(message_id)
            self.store.record(message, classifier.classify(message), model_enabled=True)
            job = dict(self.store.db.execute("SELECT * FROM model_jobs WHERE id=?", (message_id,)).fetchone())
            self.store.model_finish(job, {
                "is_notice": True, "priority": "P0", "category": "突发停电", "reason": "synthetic confirmed outage",
                "needs_review": False, "resolved": False,
            })
        expected_events = self.store.events()
        expected_models = self.store.model_counts()
        expected_outbox = self.store.outbox_counts()

        self.store.gmail_enqueue("failed", refresh_labels=True)
        for attempt in range(3):
            job = self.store.gmail_claim()
            self.assertEqual(job["id"], "failed")
            self.store.gmail_failure(job, "synthetic API failure")
            if attempt < 2:
                with self.store.lock, self.store.db:
                    self.store.db.execute("UPDATE gmail_tasks SET next_at=0 WHERE id='failed'")
        self.store.gmail_enqueue("processing", refresh_labels=True)
        in_flight = self.store.gmail_claim()
        self.assertEqual(in_flight["id"], "processing")
        self.store.gmail_enqueue("pending", refresh_labels=True)
        before = self.store.gmail_health()
        self.assertEqual((before["failed"], before["processing"], before["pending"]), (1, 1, 1))

        for message_id in ("failed", "processing", "pending"):
            self.store.mark_mail_deleted(message_id)
        # The still-running response may fail after the official deletion arrived.
        self.store.gmail_failure(in_flight, "late network error")
        health = self.store.gmail_health()
        self.assertEqual((health["failed"], health["processing"], health["pending"], health["retrying"]), (0, 0, 0, 0))
        self.assertEqual(health["worker_error"], "")
        self.assertIsNone(self.store.gmail_claim())
        self.assertEqual(self.store.mails_page()["total"], 0)
        self.assertEqual(self.store.mail_counts()["deleted"], 3)
        self.assertEqual(self.store.events(), expected_events)
        self.assertEqual(self.store.model_counts(), expected_models)
        self.assertEqual(self.store.outbox_counts(), expected_outbox)
        self.assertTrue(all(self.store.has_seen(message_id) for message_id in ("failed", "processing", "pending")))

    def test_pending_and_claimed_jobs_recover_after_process_restart(self):
        self.store.gmail_enqueue("claimed")
        first = self.store.gmail_claim()
        self.assertEqual(first["id"], "claimed")
        self.store.gmail_enqueue("pending")
        self.store.db.close()
        self.store = Store(self.path)
        self.store.recover_gmail_tasks()
        self.assertEqual(self.store.gmail_counts().get("pending", 0), 2)
        self.assertEqual(self.store.gmail_counts().get("processing", 0), 0)
        recovered = []
        while (job := self.store.gmail_claim()) is not None:
            recovered.append(job["id"])
            self.store.gmail_finish(job)
        self.assertCountEqual(recovered, ["claimed", "pending"])


if __name__ == "__main__":
    unittest.main()
