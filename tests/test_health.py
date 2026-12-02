import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app import monitor_health


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.fresh = datetime.now(timezone.utc).isoformat()
        self.old = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        self.monitor = SimpleNamespace(last_success=self.old, last_check=self.fresh,
            last_live_error="", last_error="", backfill_error="", last_progress_at=self.fresh,
            config={"poll_seconds": 30}, syncing=False, backfilling=False)
        self.gmail = SimpleNamespace(connected=True)
        self.queue = {}
        self.store = SimpleNamespace(gmail_health=lambda: self.queue)

    def test_actual_live_check_can_be_healthy_while_historical_completion_is_old(self):
        result = monitor_health(self.monitor, self.gmail, self.store)
        self.assertEqual(result["status"], "healthy")
        self.assertEqual(result["last_success"], self.fresh)

    def test_active_backfill_cannot_hide_stale_live_check(self):
        self.monitor.last_check = self.old
        self.monitor.backfilling = True
        self.monitor.syncing = True
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)["status"], "stale")

    def test_no_successful_live_check_is_not_reported_as_healthy(self):
        self.monitor.last_check = None
        self.monitor.backfilling = True
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)["status"], "connecting")

    def test_live_api_failure_and_body_retry_are_visible(self):
        self.monitor.last_live_error = "Gmail API 503"
        result = monitor_health(self.monitor, self.gmail, self.store)
        self.assertEqual(result["status"], "error")
        self.assertIn("503", result["last_error"])
        self.monitor.last_live_error = ""
        self.queue["retrying"] = 1
        result = monitor_health(self.monitor, self.gmail, self.store)
        self.assertEqual(result["status"], "error")
        self.assertIn("正在重试", result["last_error"])

    def test_live_body_backlog_is_error_even_with_fresh_poll(self):
        self.queue["oldest_live_pending_age_seconds"] = 120
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)["status"], "error")

    def test_unfinished_backfill_failure_is_visible(self):
        self.monitor.backfill_error = "分页请求失败"
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)["status"], "error")

    def test_disconnect_is_not_masked_by_cached_results(self):
        self.gmail.connected = False
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)["status"], "disconnected")

    def test_model_failure_is_not_hidden_by_healthy_gmail_poll(self):
        self.monitor.model_error = "Model API timeout"
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)["status"], "error")
        self.monitor.model_error = ""
        self.store.model_counts = lambda: {"failed": 1}
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)["status"], "error")

    def test_durable_model_retry_is_visible_after_process_restart(self):
        self.monitor.model_error = ""
        self.store.model_counts = lambda: {"pending": 1}
        self.store.model_health = lambda: {"pending": 1, "retrying": 1, "worker_error": "network_error"}
        result = monitor_health(self.monitor, self.gmail, self.store)
        self.assertEqual(result["status"], "error")
        self.assertIn("模型识别异常，正在重试", result["last_error"])

    def test_model_request_stall_is_not_hidden_by_fresh_live_check(self):
        self.store.model_health = lambda: {"pending": 1}
        self.monitor.model_inflight_started_at = self.old
        result = monitor_health(self.monitor, self.gmail, self.store)
        self.assertEqual(result["status"], "error")
        self.assertIn("模型请求处理已超时", result["last_error"])

    def test_stopped_model_worker_is_visible_with_pending_mail(self):
        self.store.model_health = lambda: {"pending": 1}
        self.monitor.last_model_activity_at = self.old
        result = monitor_health(self.monitor, self.gmail, self.store)
        self.assertEqual(result["status"], "error")
        self.assertIn("识别线程已停止响应", result["last_error"])

    def test_large_historical_model_backlog_with_worker_progress_is_processing(self):
        self.store.model_health = lambda: {"pending": 500, "oldest_pending_age_seconds": 7200}
        self.monitor.last_model_activity_at = self.fresh
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)["status"], "syncing")

    def test_normal_model_call_within_timeout_is_processing(self):
        self.store.model_health = lambda: {"pending": 1}
        self.monitor.model_inflight_started_at = (datetime.now(timezone.utc) - timedelta(seconds=45)).isoformat()
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)["status"], "syncing")

    def test_recent_body_and_model_work_shows_processing_without_hiding_staleness(self):
        self.queue["pending"] = 1
        self.store.model_health = lambda: {"pending": 1, "oldest_pending_age_seconds": 2}
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)["status"], "syncing")
        self.monitor.last_check = self.old
        self.assertEqual(monitor_health(self.monitor, self.gmail, self.store)["status"], "stale")


if __name__ == "__main__":
    unittest.main()
