import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from monitor.config import DEFAULTS, load_config, private_json, validate_config
from monitor.http_client import ApiError
from monitor.service import Monitor
from monitor.store import Store, now
from test_live_monitor import IndependentFakeGmail, synthetic_mail


class PolicyFakeGmail(IndependentFakeGmail):
    def __init__(self):
        super().__init__()
        self.profile_error = None
        self.block_labels_id = None
        self.labels_entered, self.labels_release = threading.Event(), threading.Event()

    def profile(self):
        if self.profile_error:
            raise self.profile_error
        return super().profile()

    def message_labels(self, message_id):
        if message_id == self.block_labels_id:
            self.labels_entered.set()
            if not self.labels_release.wait(3):
                raise ApiError(0, "synthetic_label_timeout")
        return super().message_labels(message_id)


class SyncPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.path = self.directory / "state.sqlite3"
        self.store = Store(self.path)
        self.gmail = PolicyFakeGmail()
        self.monitor = Monitor(self.directory, self.store, self.gmail)
        self.store.set("history_id", "100")
        self.store.set("full_sync_complete", "1")
        self.store.set("inventory_checked_at", now())
        self.threads = []

    def tearDown(self):
        self.gmail.labels_release.set()
        self.monitor.stop_event.set()
        self.monitor.wake.set()
        self.monitor.backfill_wake.set()
        for thread in self.threads:
            thread.join(3)
        self.store.db.close()
        self.temp.cleanup()

    def processor(self):
        def run():
            while not self.monitor.stop_event.is_set():
                if not self.monitor.process_gmail_one():
                    self.monitor.stop_event.wait(0.01)
        thread = threading.Thread(target=run, daemon=True)
        self.threads.append(thread)
        thread.start()

    def run_scheduler(self, callback, *, cycles=4, after_wait=None):
        calls = 0

        def wait(_seconds):
            nonlocal calls
            calls += 1
            if after_wait:
                after_wait(calls)
            if calls >= cycles:
                self.monitor.stop_event.set()

        with patch.object(self.monitor, "backfill_sync", side_effect=callback) as full, \
                patch.object(self.monitor.backfill_wake, "wait", side_effect=wait):
            self.monitor._backfill_loop()
        return full.call_count

    def test_full_period_defaults_off_and_only_accepts_integer_hours(self):
        self.assertEqual(DEFAULTS["poll_seconds"], 30)
        self.assertEqual(DEFAULTS["full_reconcile_hours"], 0)
        for hours in (0, 24, 168):
            self.assertEqual(validate_config({"full_reconcile_hours": hours})["full_reconcile_hours"], hours)
        for hours in (-1, 169, True, 24.0, "24"):
            with self.subTest(hours=hours), self.assertRaises(ValueError):
                validate_config({"full_reconcile_hours": hours})
        private_json(self.directory / "settings.json", {"poll_seconds": 30, "sync_all_mail": True})
        self.assertEqual(load_config(self.directory)["full_reconcile_hours"], 0)

    def test_full_reconciliation_is_only_due_after_configured_hours_and_survives_restart(self):
        self.monitor.config["full_reconcile_hours"] = 24
        private_json(self.directory / "settings.json", self.monitor.config)
        self.store.set("inventory_checked_at", (datetime.now(timezone.utc) - timedelta(hours=23)).isoformat())
        self.assertFalse(self.monitor._full_reconcile_due())
        next_check = self.monitor.coverage()["next_full_check_at"]
        self.store.db.close()
        self.store = Store(self.path)
        self.monitor = Monitor(self.directory, self.store, self.gmail)
        self.assertEqual(self.monitor.coverage()["next_full_check_at"], next_check)
        self.store.set("inventory_checked_at", (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat())
        self.assertTrue(self.monitor._full_reconcile_due())
        self.monitor.config["full_reconcile_hours"] = 0
        self.assertFalse(self.monitor._full_reconcile_due())
        self.assertIsNone(self.monitor.coverage()["next_full_check_at"])
        self.assertEqual(self.monitor.coverage()["sync_mode"], "incremental")

    def test_incremental_rounds_only_read_new_mail_and_preserve_completed_model_dedup(self):
        old = dict(synthetic_mail("old"), subject="Ordinary update", body="No infrastructure event")
        self.gmail.add("old")
        self.store.record(old, None, True)
        self.store.model_finish(self.store.model_job(), {"is_notice": False, "priority": None,
            "category": "非相关", "reason": "Synthetic ordinary email", "needs_review": False, "resolved": False})
        self.monitor.model["enabled"] = True
        for _ in range(5):
            self.monitor.live_sync()
            self.assertFalse(self.monitor.process_gmail_one())
        self.gmail.add("fresh", history=True)
        self.monitor.live_sync()
        self.assertTrue(self.monitor.process_gmail_one())
        for _ in range(5):
            self.monitor.live_sync()
            self.assertFalse(self.monitor.process_gmail_one())
        self.assertTrue(all(path == "/history" for path, _ in self.gmail.calls))
        self.assertEqual(self.gmail.body_calls, ["fresh"])
        self.assertEqual(self.gmail.label_calls, [])
        self.assertEqual(self.store.model_counts(), {"done": 1, "pending": 1})
        self.assertEqual(self.store.mail_counts()["total"], 2)

    def test_zero_period_still_initializes_recovers_expired_cursor_and_allows_manual_full(self):
        self.monitor.config["full_reconcile_hours"] = 0
        self.store.set("history_id", "")
        self.monitor.sync()
        self.assertEqual([path for path, _ in self.gmail.calls], ["/messages"])
        self.gmail.calls.clear()
        self.monitor.sync()
        self.assertEqual([path for path, _ in self.gmail.calls], ["/history"])
        self.gmail.calls.clear()
        self.gmail.history_pages.append(ApiError(404))
        self.assertFalse(self.monitor.live_sync())
        self.assertEqual(self.store.get("history_gap"), "1")
        self.assertTrue(self.monitor.force_full)
        self.monitor.force_full = False
        self.monitor.request_sync(full=True)
        self.assertTrue(self.monitor.force_full)
        self.assertTrue(self.monitor.backfill_wake.is_set())

    def test_scheduler_does_not_repeat_completed_full_scan_on_30_second_wake(self):
        self.monitor.config["full_reconcile_hours"] = 24
        self.store.set("inventory_checked_at", (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat())

        def complete():
            self.store.set("inventory_checked_at", now())
            self.store.set("full_sync_complete", "1")

        self.assertEqual(self.run_scheduler(complete), 1)

    def test_zero_period_recovers_incomplete_once_but_never_periodically_reconciles(self):
        self.monitor.config["full_reconcile_hours"] = 0
        self.store.set("full_sync_complete", "0")
        self.store.set("inventory_checked_at", (datetime.now(timezone.utc) - timedelta(days=365)).isoformat())

        def complete():
            self.store.set("full_sync_complete", "1")

        self.assertEqual(self.run_scheduler(complete), 1)

    def test_failed_full_retry_backoff_is_independent_of_normal_period(self):
        self.monitor.config["full_reconcile_hours"] = 0
        self.store.set("full_sync_complete", "0")
        self.assertEqual(self.run_scheduler(lambda: (_ for _ in ()).throw(ApiError(503))), 1)
        self.assertIn("503", self.monitor.backfill_error)

    def test_saving_settings_preserves_cursor_full_state_and_existing_unposted_period(self):
        self.monitor.config["full_reconcile_hours"] = 0
        self.monitor.save_settings({"poll_seconds": 45})
        self.assertEqual(self.store.get("history_id"), "100")
        self.assertEqual(self.store.get("full_sync_complete"), "1")
        self.assertEqual(self.monitor.config["full_reconcile_hours"], 0)
        self.assertEqual(load_config(self.directory)["full_reconcile_hours"], 0)
        self.assertFalse(self.monitor.force_full)

    def test_profile_failure_is_persisted_and_does_not_corrupt_completed_generation(self):
        generation = self.store.begin_gmail_generation("100", 0)
        self.store.gmail_generation_listed(generation)
        self.store.finish_gmail_generation(generation)
        self.gmail.profile_error = ApiError(503)
        with self.assertRaises(ApiError):
            self.monitor.backfill_sync()
        self.assertEqual(self.store.gmail_generation_state(generation)["status"], "complete")
        self.assertIn("503", self.store.get("last_backfill_error"))
        self.store.db.close()
        self.store = Store(self.path)
        self.monitor = Monitor(self.directory, self.store, self.gmail)
        self.assertIn("503", self.monitor.backfill_error)
        self.assertFalse(self.monitor.backfilling)
        self.assertEqual(self.store.get("full_sync_complete"), "0")

    def test_completed_inventory_retry_reads_only_two_failed_ids_and_keeps_error_until_success(self):
        generation = self.store.begin_gmail_generation("100", 78)
        for index in range(78):
            message_id = "m" + str(index)
            self.gmail.add(message_id)
            self.store.record(synthetic_mail(message_id), None)
            self.store.gmail_enqueue(message_id, refresh_labels=True, priority=10, generation=generation)
        self.store.gmail_generation_listed(generation)
        while (task := self.store.gmail_claim()) is not None:
            self.store.gmail_finish(task)
        with self.store.lock, self.store.db:
            self.store.db.execute("UPDATE gmail_tasks SET status='failed',attempts=3,error='synthetic network failure' WHERE id IN ('m76','m77')")
        self.store.gmail_generation_failure(generation, "Two synthetic failed reads")
        self.store.set("last_backfill_error", "Two synthetic failed reads")
        self.store.db.close()
        self.store = Store(self.path)
        self.monitor = Monitor(self.directory, self.store, self.gmail)
        self.gmail.block_labels_id = "m77"
        self.processor()
        # Ensure automatic retries are in flight before the inventory waiter.
        self.assertTrue(self.gmail.labels_entered.wait(2))
        errors = []

        def backfill():
            try:
                self.monitor.backfill_sync()
            except Exception as error:
                errors.append(error)

        thread = threading.Thread(target=backfill, daemon=True)
        self.threads.append(thread)
        thread.start()
        self.assertTrue(self.gmail.labels_entered.wait(2))
        self.assertEqual(self.monitor.backfill_error, "Two synthetic failed reads")
        self.assertEqual(self.store.get("last_backfill_error"), "Two synthetic failed reads")
        self.assertEqual(self.store.get("full_sync_complete"), "0")
        self.gmail.labels_release.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertCountEqual(self.gmail.label_calls, ["m76", "m77"])
        self.assertEqual(self.gmail.body_calls, [])
        self.assertNotIn("/messages", [path for path, _ in self.gmail.calls])
        self.assertEqual(self.store.get("backfill_generation"), generation)
        self.assertEqual(self.store.get("full_sync_complete"), "1")
        self.assertEqual(self.monitor.backfill_error, "")
        self.assertEqual(self.store.get("last_backfill_error"), "")
        self.assertEqual(self.store.model_counts(), {})

    def test_history_gap_starts_new_inventory_instead_of_resuming_old_failed_generation(self):
        generation = self.store.begin_gmail_generation("10", 0)
        self.store.gmail_generation_listed(generation)
        self.store.gmail_generation_failure(generation, "Old gap")
        self.store.set("history_gap", "1")
        self.monitor.backfill_sync()
        self.assertNotEqual(self.store.get("backfill_generation"), generation)
        self.assertIn("/messages", [path for path, _ in self.gmail.calls])
        self.assertEqual(self.store.get("full_sync_complete"), "1")
        self.assertEqual(self.store.get("history_gap"), "0")

    def test_history_gap_after_generation_started_blocks_old_completion_and_only_fresh_can_clear(self):
        old_generation = self.store.begin_gmail_generation("10", 0)
        self.store.gmail_generation_listed(old_generation)
        self.gmail.history_pages.append(ApiError(404))
        self.assertFalse(self.monitor.live_sync())
        self.assertEqual(self.store.get("history_gap"), "1")
        self.assertGreaterEqual(float(self.store.get("history_gap_detected_at")),
                                self.store.gmail_generation_state(old_generation)["started_at"])
        with self.assertRaisesRegex(ValueError, "增量游标过期"):
            self.store.finish_gmail_generation(old_generation)
        self.assertEqual(self.store.get("full_sync_complete"), "0")
        self.assertEqual(self.store.get("history_gap"), "1")
        self.assertNotEqual(self.store.gmail_generation_state(old_generation)["status"], "complete")
        self.monitor.backfill_sync()
        self.assertNotEqual(self.store.get("backfill_generation"), old_generation)
        self.assertEqual(self.store.get("full_sync_complete"), "1")
        self.assertEqual(self.store.get("history_gap"), "0")

    def test_successful_recent_scan_remains_limited_and_has_no_error_after_restart(self):
        self.monitor.config["sync_all_mail"] = False
        private_json(self.directory / "settings.json", self.monitor.config)
        self.monitor.backfill_sync()
        generation = self.store.get("backfill_generation")
        state = self.store.gmail_generation_state(generation)
        self.assertEqual(state["status"], "recent_complete")
        self.assertEqual(state["error"], "")
        self.assertEqual(self.store.get("recent_scan_complete"), "1")
        self.assertEqual(self.store.get("full_sync_complete"), "0")
        self.store.db.close()
        self.store = Store(self.path)
        self.monitor = Monitor(self.directory, self.store, self.gmail)
        self.assertEqual(self.monitor.backfill_error, "")
        self.assertEqual(self.store.get("last_backfill_error"), "")
        self.assertEqual(self.monitor.coverage()["scope"], "recent")
        self.assertFalse(self.monitor.coverage()["full_sync_complete"])
        self.assertIsNone(self.monitor.coverage()["next_full_check_at"])
        self.assertEqual(self.run_scheduler(lambda: self.fail("successful recent scan was repeated")), 0)


if __name__ == "__main__":
    unittest.main()
