"""Customer polling API contract tests, using only disposable synthetic data."""
import http.client
import json
import re
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

from app import start_customer_api
from monitor.config import ROOT, private_json
from monitor.customer_api import (
    CONFIG_FILE, CustomerApiError, create_customer_api_server, decode_cursor,
    encode_cursor, init_settings, load_settings, rotate_token,
    validate_settings,
)
from monitor.store import Store
from tests.test_notice_pipeline import details, mail, model, rule


def outage():
    return details(event_type="power_outage", occurrence="occurred", certainty="confirmed",
                   start_time="2026-10-04T18:12:00+02:00",
                   end_time="2026-10-04T21:12:00+02:00", end_time_estimated=True,
                   duration_minutes=180, duration_estimated=True,
                   regions=["europe-west4"], zones=["europe-west4-a"],
                   cells=["cell-a"], affected_cells=6, affected_racks=42,
                   affected_instances=336, scope_text="", scope_extent="partial")


class CustomerApiConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_missing_config_is_disabled_and_private_initialization_never_overwrites(self):
        self.assertFalse(load_settings(self.directory)["enabled"])
        path = init_settings(self.directory, enabled=True)
        first = load_settings(self.directory)
        self.assertTrue(first["enabled"])
        self.assertEqual(first["bind"], "127.0.0.1")
        self.assertGreaterEqual(len(first["token"]), 32)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        with self.assertRaises(ValueError):
            init_settings(self.directory)
        self.assertEqual(load_settings(self.directory), first)

    def test_token_rotation_preserves_every_other_setting(self):
        init_settings(self.directory, enabled=True, allowed_hosts=["LOCALHOST"])
        old = load_settings(self.directory)
        rotate_token(self.directory)
        new = load_settings(self.directory)
        self.assertNotEqual(new.pop("token"), old.pop("token"))
        self.assertEqual(new, old)
        self.assertEqual(stat.S_IMODE((self.directory / CONFIG_FILE).stat().st_mode), 0o600)

    def test_validation_rejects_unsafe_or_mistyped_config(self):
        valid = {"enabled": True, "token": "a" * 43}
        for update in ({"enabled": 1}, {"bind": "example.com"}, {"port": True},
                       {"port": 0}, {"allowed_hosts": ["*"]}, {"allowed_hosts": []},
                       {"allowed_hosts": ["localhost:8766"]}, {"token": "short"},
                       {"token": ""}, {"token": "a" * 32 + "\n"}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                validate_settings({**valid, **update})
        path = self.directory / CONFIG_FILE
        path.write_text('{"token":"synthetic-secret"', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "配置无效") as error:
            load_settings(self.directory)
        self.assertNotIn("synthetic-secret", str(error.exception))

    def test_cursor_rejects_malformed_future_or_wrong_stream_values(self):
        stream = {"epoch": "epoch", "high_water": 7}
        self.assertEqual(decode_cursor(None, stream), 0)
        self.assertEqual(decode_cursor(encode_cursor("epoch", 7), stream), 7)
        for value in ("", "pc1.a", "pc1.W10", "pc1.bm90LWpzb24", "pc1.????"):
            with self.subTest(value=value), self.assertRaises(CustomerApiError) as error:
                decode_cursor(value, stream)
            self.assertEqual(error.exception.status, 400)
        for value in (encode_cursor("other", 0), encode_cursor("epoch", 8)):
            with self.assertRaises(CustomerApiError) as error:
                decode_cursor(value, stream)
            self.assertEqual(error.exception.status, 409)


class CustomerApiHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        init_settings(self.directory, enabled=True)
        self.token = load_settings(self.directory)["token"]
        self.store = Store(self.directory / "state.sqlite3")
        self.server = create_customer_api_server(self.store, self.directory, port=0,
            health_provider=lambda: {"status": "healthy", "last_success": "2026-10-04T23:00:00+08:00",
                                     "last_error": "synthetic-private-mail-error"})
        self.worker = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.01), daemon=True)
        self.worker.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(2)
        self.store.db.close()
        self.temp.cleanup()

    def request(self, path="/v1/alerts", *, token=True, headers=None, method="GET"):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        request_headers = {"Authorization": "Bearer " + self.token} if token is True else {}
        if isinstance(token, str):
            request_headers["Authorization"] = "Bearer " + token
        request_headers.update(headers or {})
        try:
            connection.request(method, path, headers=request_headers)
            response = connection.getresponse()
            body = response.read()
            return response.status, dict(response.getheaders()), json.loads(body) if body else None
        finally:
            connection.close()

    def add(self, identifier="m1", power=None, models=False):
        message = {**mail(identifier), "received_at": "2026-10-04T19:00:00+08:00",
                   "sender": "Synthetic private sender <private@example.com>",
                   "subject": "synthetic-private-subject", "body": "synthetic-private-body"}
        self.store.record(message, rule(power=details() if power is None else power), model_enabled=models)

    def source_tables(self):
        return {name: [dict(row) for row in self.store.db.execute("SELECT * FROM " + name + " ORDER BY 1")]
                for name in ("events", "mails", "seen", "model_jobs", "outbox")}

    def test_unauthenticated_queries_cannot_publish_or_read_alerts(self):
        self.add()
        for path in ("/v1/status", "/v1/alerts", "/v1/openapi.json"):
            for token in (False, "wrong"):
                with self.subTest(path=path, token=token):
                    status, headers, body = self.request(path, token=token)
                    self.assertEqual(status, 401)
                    self.assertEqual(body["error"]["code"], "unauthorized")
                    self.assertIn("Bearer", headers["WWW-Authenticate"])
                    self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(self.store.customer_alert_stream()["high_water"], 0)

    def test_host_auth_duplicate_headers_and_unsupported_methods(self):
        self.assertEqual(self.request(headers={"Host": "attacker.example"})[0], 403)
        for header, value, expected in (("Authorization", "Bearer " + self.token, 401),
                                        ("Host", "localhost", 403)):
            connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
            try:
                connection.putrequest("GET", "/v1/status")
                connection.putheader("Authorization", "Bearer " + self.token)
                connection.putheader(header, value)
                connection.endheaders()
                response = connection.getresponse()
                self.assertEqual(response.status, expected)
                response.read()
            finally:
                connection.close()
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"):
            with self.subTest(method=method):
                status, headers, _ = self.request(method=method)
                self.assertEqual(status, 405)
                self.assertEqual(headers["Allow"], "GET")

    def test_no_admin_routes_or_query_token_authentication(self):
        for path in ("/", "/api/state", "/api/settings", "/oauth/callback", "/static/app.js"):
            self.assertEqual(self.request(path)[0], 404)
        self.assertEqual(self.request("/v1/alerts?token=" + self.token, token=False)[0], 401)
        self.assertEqual(self.request("/v1/alerts?token=" + self.token)[0], 400)

    def test_invalid_queries_fail_without_silently_advancing_cursor(self):
        for query in ("limit=0", "limit=101", "limit=-1", "limit=1&limit=2", "limit=",
                      "cursor=", "x=1", "limit=1.5", "limit", "cursor=pc1.a"):
            with self.subTest(query=query):
                self.assertEqual(self.request("/v1/alerts?" + query)[0], 400)
        for route in ("/v1/status", "/v1/openapi.json"):
            self.assertEqual(self.request(route + "?x=1")[0], 400)
        epoch = self.store.customer_alert_stream()["epoch"]
        for cursor in (encode_cursor(epoch, 99), encode_cursor("other", 0)):
            self.assertEqual(self.request("/v1/alerts?" + urlencode({"cursor": cursor}))[0], 409)

    def test_complete_outage_fields_match_openapi_without_source_or_rack_data(self):
        self.add(power=outage())
        status, _, feed = self.request()
        self.assertEqual(status, 200)
        alert = feed["items"][0]
        spec = json.loads((ROOT / "docs/customer-api.openapi.json").read_text())
        schema = spec["components"]["schemas"]["Alert"]
        self.assertEqual(set(alert), set(schema["properties"]))
        self.assertEqual(set(schema["required"]), set(alert))
        self.assertEqual(alert["start_time"], "2026-10-04T16:12:00Z")
        self.assertEqual(alert["end_time"], "2026-10-04T19:12:00Z")
        self.assertEqual(alert["duration_minutes"], 180)
        self.assertEqual(alert["received_at"], "2026-10-04T11:00:00Z")
        self.assertEqual(alert["zones"], ["europe-west4-a"])
        self.assertEqual(alert["cells"], ["cell-a"])
        self.assertEqual(alert["affected_cells"], 6)
        self.assertTrue(alert["end_time_estimated"])
        self.assertTrue(re.fullmatch(r"pwa_[0-9a-f]{32}", alert["id"]))
        self.assertEqual(alert["title"], "TPU机房非计划性断电预警")
        text = json.dumps(alert, ensure_ascii=False)
        for private in ("synthetic-private", "private@example.com", "affected_racks", "affected_instances",
                        "影响数量", "机柜", "实例", "默认", "zone_source", "default_zone"):
            self.assertNotIn(private, text)
        self.assertEqual(self.request("/v1/alerts/" + alert["id"])[2], alert)
        self.assertEqual(self.request("/v1/alerts/pwa_" + "0" * 32)[0], 404)

    def test_missing_fields_stay_null_and_customer_zone_is_returned_directly(self):
        self.add(power=details(start_window_minutes={"min": 5, "max": 30}))
        alert = self.request()[2]["items"][0]
        self.assertEqual(alert["zones"], ["us-west8-a"])
        self.assertEqual(alert["regions"], [])
        self.assertIsNone(alert["start_time"])
        self.assertIsNone(alert["end_time"])
        self.assertIsNone(alert["duration_minutes"])
        self.assertEqual(alert["start_window_minutes"], {"min": 5, "max": 30})
        self.assertIn("5–30", alert["message_markdown"])
        self.assertIn("us-west8-a", alert["message_markdown"])
        self.assertNotIn("默认", alert["message_markdown"])
        self.assertNotIn("事件状态", alert["message_markdown"])

    def test_invalid_extreme_time_cannot_block_other_p0_alerts(self):
        self.add("extreme", power=details(start_time="9999-12-31T23:00:00-12:00",
                                         end_time="0001-01-01T00:00:00+14:00"))
        self.add("normal", power=outage())
        status, _, feed = self.request()
        self.assertEqual(status, 200)
        self.assertEqual(len(feed["items"]), 2)
        self.assertEqual(sum(alert["start_time"] is None for alert in feed["items"]), 1)
        self.assertEqual(self.request()[2], feed)

    def test_status_baseline_then_incremental_poll_does_not_skip_late_model_only_alert(self):
        self.add("existing")
        status = self.request("/v1/status")[2]
        self.assertEqual(status["status"], "healthy")
        self.assertEqual(status["last_success"], "2026-10-04T15:00:00Z")
        self.assertNotIn("synthetic-private", json.dumps(status))
        cursor = status["latest_cursor"]
        self.assertEqual(self.request("/v1/alerts?" + urlencode({"cursor": cursor}))[2]["items"], [])
        self.store.record({**mail("late"), "received_at": "2020-01-01T00:00:00Z"}, None, model_enabled=True)
        self.store.model_finish(self.store.model_job(), model(outage()))
        page = self.request("/v1/alerts?" + urlencode({"cursor": cursor}))[2]
        self.assertEqual(len(page["items"]), 1)
        self.assertEqual(page["items"][0]["received_at"], "2020-01-01T00:00:00Z")
        self.assertNotEqual(page["next_cursor"], cursor)
        self.assertEqual(self.request("/v1/alerts?" + urlencode({"cursor": page["next_cursor"]}))[2]["items"], [])

    def test_same_cursor_retry_has_stable_id_and_empty_hidden_pages_can_advance(self):
        for identifier in ("a", "b", "c"):
            self.add(identifier)
        first = self.request("/v1/alerts?limit=1")[2]
        self.assertEqual(self.request("/v1/alerts?limit=1")[2], first)
        self.store.update_status("a", "excluded")
        self.store.mark_mail_deleted("b")
        hidden = self.request("/v1/alerts?limit=2")[2]
        self.assertEqual(hidden["items"], [])
        self.assertTrue(hidden["has_more"])
        final = self.request("/v1/alerts?" + urlencode({"cursor": hidden["next_cursor"]}))[2]
        self.assertEqual(len(final["items"]), 1)
        self.assertFalse(final["has_more"])
        self.assertEqual(self.request("/v1/alerts/" + first["items"][0]["id"])[0], 404)

    def test_feed_read_preserves_all_source_queues_and_never_opens_external_connections(self):
        self.add(power=outage())
        before = self.source_tables()
        with patch("urllib.request.urlopen", side_effect=AssertionError("No external call")):
            first = self.request()[2]
            self.request("/v1/status")
            self.request("/v1/alerts/" + first["items"][0]["id"])
            self.request()
        self.assertEqual(self.source_tables(), before)
        self.assertEqual(self.store.customer_alert_stream()["high_water"], 1)

    def test_model_can_enrich_first_customer_snapshot_within_30_seconds(self):
        self.store.model_wait_enabled = True
        with patch('monitor.store.time.time', return_value=1000):
            self.add(models=True)
            job = self.store.model_job()
            self.assertEqual(self.request()[2]['items'], [])
        with patch('monitor.store.time.time', return_value=1029.9):
            self.assertEqual(self.request()[2]['items'], [])
            self.store.model_finish(job, model(outage()))
            first = self.request()[2]
        self.assertEqual(len(first['items']), 1)
        self.assertEqual(self.request()[2], first)
        cursor = first['next_cursor']
        self.assertEqual(self.request('/v1/alerts?' + urlencode({'cursor': cursor}))[2]['items'], [])

    def test_hot_token_rotation_keeps_cursor_and_rejects_old_token(self):
        self.add()
        first = self.request()[2]
        old_token = self.token
        rotate_token(self.directory)
        self.token = load_settings(self.directory)["token"]
        self.assertEqual(self.request(token=old_token)[0], 401)
        self.assertEqual(self.request()[2], first)
        self.assertEqual(self.request("/v1/alerts?" + urlencode({"cursor": first["next_cursor"]}))[2]["items"], [])

    def test_disabled_or_invalid_runtime_config_returns_unavailable_safely(self):
        config = load_settings(self.directory)
        private_json(self.directory / CONFIG_FILE, {**config, "enabled": False})
        self.assertEqual(self.request()[0], 503)
        (self.directory / CONFIG_FILE).write_text("synthetic-private-secret", encoding="utf-8")
        status, _, body = self.request()
        self.assertEqual(status, 503)
        self.assertEqual(body["error"]["code"], "configuration_error")
        self.assertNotIn("synthetic-private", json.dumps(body))

    def test_openapi_is_authenticated_and_matches_served_paths(self):
        status, _, spec = self.request("/v1/openapi.json")
        self.assertEqual(status, 200)
        self.assertEqual(set(spec["paths"]), {"/v1/status", "/v1/alerts", "/v1/alerts/{id}", "/v1/openapi.json"})
        self.assertTrue(spec["openapi"].startswith("3.1."))
        self.assertIn("security", spec)
        self.assertNotIn(self.token, json.dumps(spec))


class CustomerApiAppIntegrationTests(unittest.TestCase):
    def test_companion_uses_same_store_and_actual_health_provider(self):
        store = object()
        monitor = SimpleNamespace(store=store, gmail=object())
        server = SimpleNamespace(monitor=monitor, customer_api_server=None, customer_api_error="")
        fake_api = SimpleNamespace(serve_forever=lambda: None)
        with patch("app.load_customer_api_settings", return_value={"enabled": True, "port": 8766}), \
             patch("app.create_customer_api_server", return_value=fake_api) as create, \
             patch("app.monitor_health", return_value={"status": "error", "last_success": None}) as health:
            worker = start_customer_api(server, "synthetic-directory")
            worker.join(2)
            self.assertIs(server.customer_api_server, fake_api)
            self.assertIs(create.call_args.args[0], store)
            self.assertEqual(create.call_args.kwargs["health_provider"]()["status"], "error")
            health.assert_called_once_with(monitor, monitor.gmail, store)

    def test_api_configuration_or_port_failure_cannot_stop_gmail_monitor(self):
        server = SimpleNamespace(monitor=SimpleNamespace(store=object()), customer_api_server=None,
                                 customer_api_error="")
        for error in (OSError("synthetic bind error"), ValueError("synthetic config secret")):
            with patch("app.load_customer_api_settings", return_value={"enabled": True, "port": 8766}), \
                 patch("app.create_customer_api_server", side_effect=error):
                self.assertIsNone(start_customer_api(server, "synthetic-directory"))
                self.assertIn("未启动", server.customer_api_error)
                self.assertNotIn("synthetic", server.customer_api_error)
                self.assertIsNone(server.customer_api_server)

    def test_default_disabled_config_does_not_open_customer_listener(self):
        server = SimpleNamespace(customer_api_error="")
        with patch("app.load_customer_api_settings", return_value={"enabled": False, "port": 8766}), \
             patch("app.create_customer_api_server") as create:
            self.assertIsNone(start_customer_api(server, "synthetic-directory"))
            create.assert_not_called()


if __name__ == "__main__":
    unittest.main()
