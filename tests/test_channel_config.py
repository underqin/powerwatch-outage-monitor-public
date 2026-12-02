import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

from app import create_server
from monitor.channel_config import (
    DEFAULTS, adapter_from_config, channel_test_payload, load_notification_config,
    merge_notification_config, public_notification_settings, save_notification_config,
    load_notification_channels, upsert_notification_channel, save_notification_channels,
)
from monitor.classifier import Classifier
from monitor.notifications import NotificationDeliveryError
from monitor.service import Monitor
from monitor.store import Store, now


def config(**changes):
    return {**DEFAULTS, "url": "https://hooks.example.test:8443/private/path?access_token=url-secret",
            "bearer_token": "bearer-secret", "hmac_secret": "hmac-secret", "signing_secret": "sign-secret", **changes}


def add_p0(store, identifier="real-mail"):
    message = {"id": identifier, "thread_id": identifier, "subject": "Google Cloud TPU power issue",
               "body": "Unexpected power outage. TPU workloads will be shed.", "sender": "sender-2@example.test",
               "received_at": now(), "labels": ["INBOX"], "demo": False}
    store.record(message, Classifier().classify(message))


class FakeGmail:
    connected = False

    def __getattr__(self, name):
        raise AssertionError("Channel configuration must not read Gmail")


class FakeAdapter:
    def __init__(self, channel="webhook"):
        self.config = {"channel": channel}
        self.sent = []

    def send(self, payload, *, idempotency_key):
        self.sent.append((payload, idempotency_key))
        return {"transport": self.config["channel"], "http_status": 204,
                "customer_acknowledged": False, "hidden_token": "never-return-this"}


class BlockingAdapter(FakeAdapter):
    def __init__(self):
        super().__init__()
        self.started, self.release = threading.Event(), threading.Event()

    def send(self, payload, *, idempotency_key):
        self.started.set()
        if not self.release.wait(2):
            raise RuntimeError("test sender was not released")
        return super().send(payload, idempotency_key=idempotency_key)


class ChannelConfigTests(unittest.TestCase):
    def test_public_settings_mask_entire_path_query_and_credentials(self):
        public = public_notification_settings(config(enabled=True))
        self.assertEqual(public["url_hint"], "https://hooks.example.test:8443/…")
        self.assertTrue(public["has_url"])
        self.assertTrue(public["has_bearer_token"])
        self.assertTrue(public["has_hmac_secret"])
        self.assertTrue(public["has_signing_secret"])
        self.assertEqual(set(public), {"enabled", "channel", "timeout_seconds", "has_url", "url_hint",
                                       "has_bearer_token", "has_hmac_secret", "has_signing_secret",
                                       "mention_mode", "has_mention_mobiles", "has_mention_user_ids",
                                       "mention_mobile_count", "mention_user_id_count",
                                       "mention_mobiles_hint", "mention_user_ids_hint",
                                       "mention_mobile_targets", "mention_user_id_targets"})
        for private in ("url-secret", "private/path", "bearer-secret", "hmac-secret", "sign-secret"):
            self.assertNotIn(private, json.dumps(public))
        self.assertEqual(public_notification_settings(config(url="https://[::1]:9443/token"))["url_hint"], "https://[::1]:9443/…")

    def test_blank_values_preserve_and_explicit_clear_removes(self):
        previous = config()
        preserved = merge_notification_config(previous, {"channel": "webhook", "url": "  ", "bearer_token": "",
                                                          "hmac_secret": "", "signing_secret": ""})
        self.assertEqual(preserved, previous)
        cleared = merge_notification_config(previous, {"clear_url": True, "clear_bearer_token": True,
                                                        "clear_hmac_secret": True, "clear_signing_secret": True})
        for field in ("url", "bearer_token", "hmac_secret", "signing_secret"):
            self.assertEqual(cleared[field], "")
        self.assertEqual(previous, config())

    def test_channel_switch_never_reuses_old_url_or_secret(self):
        switched = merge_notification_config(config(), {"channel": "feishu"})
        self.assertEqual(switched["channel"], "feishu")
        for field in ("url", "bearer_token", "hmac_secret", "signing_secret"):
            self.assertEqual(switched[field], "")
        new = merge_notification_config(config(), {"channel": "dingtalk", "url": "https://oapi.example.test/robot?token=new"})
        self.assertIn("token=new", new["url"])
        self.assertEqual(new["signing_secret"], "")

    def test_enabled_empty_url_rejected_without_reflecting_bad_input(self):
        cases = [({"enabled": True, "clear_url": True}, "启用客户通知"),
                 ({"enabled": True, "channel": "feishu"}, "启用客户通知"),
                 ({"url": "http://example.test/SECRET"}, "HTTPS"),
                 ({"url": "https://user:SECRET@example.test/path"}, "HTTPS"),
                 ({"signing_secret": "SECRET\nVALUE"}, "格式无效"),
                 ({"clear_url": "yes"}, "布尔值"),
                 ({"timeout_seconds": 0}, "1–60"),
                 ({"timeout_seconds": float("nan")}, "1–60")]
        for incoming, expected in cases:
            with self.subTest(field=list(incoming)):
                with self.assertRaises(ValueError) as caught:
                    merge_notification_config(config(), incoming)
                self.assertIn(expected, str(caught.exception))
                self.assertNotIn("SECRET", str(caught.exception))

    def test_atomic_owner_only_file_and_legacy_fallback_precedence(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            legacy = directory / "webhook.json"
            legacy.write_text(json.dumps(config()), encoding="utf-8")
            self.assertEqual(load_notification_config(directory), config())
            save_notification_config(directory, config(channel="feishu"))
            self.assertEqual(load_notification_config(directory)["channel"], "feishu")
            self.assertEqual((directory / "notifications.json").stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(directory.glob(".notifications-*.tmp")), [])
            (directory / "notifications.json").write_text('{"url":"PRIVATE-INVALID"', encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                load_notification_config(directory)
            self.assertNotIn("PRIVATE-INVALID", str(caught.exception))

    def test_enabled_adapter_and_disabled_test_adapter(self):
        self.assertIsNone(adapter_from_config(config()))
        for channel in ("webhook", "dingtalk", "feishu"):
            adapter = adapter_from_config(config(channel=channel), allow_disabled=True)
            self.assertEqual(adapter.config["channel"], channel)
            self.assertTrue(adapter.config["enabled"])
        self.assertIsNone(adapter_from_config(dict(DEFAULTS), allow_disabled=True))

    def test_fixed_test_notice_has_no_priority_or_email(self):
        payload = channel_test_payload()
        notice = payload["customer_notice"]
        self.assertIsNone(notice["priority"])
        self.assertEqual(notice["source"], "test")
        self.assertEqual(notice["event_id"], "notification-test")
        self.assertEqual(notice["status"], "test")
        self.assertIn("渠道测试", notice["message"])
        self.assertIn("不是实际断电通知", notice["message"])
        self.assertIsNone(notice["evidence"]["sender"])


class ChannelMonitorTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.store = Store(self.directory / "monitor.sqlite3", alert_priorities=("P0",))
        self.monitor = Monitor(self.directory, self.store, FakeGmail())

    def tearDown(self):
        self.store.db.close()
        self.temporary.cleanup()

    def save_channel(self, name="客户通知", channel="webhook", enabled=True):
        adapter = FakeAdapter(channel)
        with patch("monitor.service.adapter_from_config", return_value=adapter if enabled else None):
            result = self.monitor.save_notification_settings(config(name=name, note="客户 A", channel=channel, enabled=enabled))
        return result["id"], adapter

    def queue_snapshot(self):
        with self.store.lock:
            return [dict(row) for row in self.store.db.execute("SELECT * FROM outbox ORDER BY key")]

    def test_new_channel_does_not_send_existing_backlog(self):
        add_p0(self.store, 'old')
        identifier, adapter = self.save_channel()
        self.monitor._dispatch_notification_once()
        self.assertEqual(adapter.sent, [])
        add_p0(self.store, 'new')
        self.monitor._dispatch_notification_once()
        self.assertEqual(len(adapter.sent), 1)

    def test_reenable_drops_old_retry_and_paused_mail_but_keeps_new_mail(self):
        identifier, adapter = self.save_channel()
        add_p0(self.store, 'failed-before-disable')
        self.monitor._route_notification_jobs()
        job = self.store.outbox_job(identifier)
        self.store.outbox_failure(job, 'synthetic failure')
        self.monitor.save_notification_settings({'id': identifier, 'enabled': False})
        add_p0(self.store, 'arrived-while-paused')
        with patch('monitor.service.adapter_from_config', return_value=adapter):
            self.monitor.save_notification_settings({'id': identifier, 'enabled': True})
        self.monitor._dispatch_notification_once()
        self.assertEqual(adapter.sent, [])
        add_p0(self.store, 'after-reenable')
        self.monitor._dispatch_notification_once()
        self.assertEqual(len(adapter.sent), 1)
        self.assertEqual(self.store.db.execute('SELECT status FROM outbox WHERE key=?', (job['key'],)).fetchone()[0], 'cancelled')

    def test_delayed_old_mail_and_restart_boundary(self):
        identifier, adapter = self.save_channel()
        add_p0(self.store, 'late-history')
        self.store.db.execute("UPDATE events SET received_at='2026-01-01T00:00:00+00:00' WHERE id='late-history'")
        self.store.db.commit()
        self.monitor._dispatch_notification_once()
        self.assertEqual(adapter.sent, [])
        add_p0(self.store, 'new-before-restart')
        self.store.activate_notification_channel(identifier)  # Startup must retain boundary.
        self.monitor._dispatch_notification_once()
        self.assertEqual(len(adapter.sent), 1)

    def test_multiple_channels_each_get_own_delivery_and_receipt(self):
        routes = [self.save_channel("客户 " + channel, channel) for channel in ("webhook", "dingtalk", "feishu")]
        add_p0(self.store)
        self.assertTrue(self.monitor._dispatch_notification_once())
        self.assertEqual(len({identifier for identifier, _ in routes}), 3)
        self.assertEqual(self.monitor.notification_status()["enabled_count"], 3)
        for identifier, adapter in routes:
            self.assertEqual(len(adapter.sent), 1)
            self.assertEqual(self.store.outbox_counts(channel_id=identifier)["delivered"], 1)
        public = self.monitor.notification_settings()
        self.assertEqual(len(public["channels"]), 3)
        self.assertEqual(public["state"], public["status"])
        self.assertTrue(all(channel["queue"]["delivered"] == 1 for channel in public["channels"]))
        stored = json.loads((self.directory / "notifications.json").read_text())
        self.assertEqual(stored["version"], 2)
        self.assertEqual(len(stored["channels"]), 3)

    def test_disable_one_preserves_failure_attempts_without_stopping_other(self):
        failed_id, failed = self.save_channel("故障渠道")
        healthy_id, healthy = self.save_channel("正常渠道")
        add_p0(self.store)
        self.monitor._route_notification_jobs()
        job = self.store.outbox_job(channel_id=failed_id)
        self.store.outbox_failure(job, "渠道推送未获成功响应，将自动重试")
        with self.store.lock:
            before = dict(self.store.db.execute("SELECT * FROM outbox WHERE key=?", (job['key'],)).fetchone())
        self.monitor.save_notification_settings({"id": failed_id, "enabled": False})
        self.assertNotIn(failed_id, self.monitor.notification_adapters)
        self.assertFalse(self.monitor._dispatch_notification_once(failed_id))
        self.assertTrue(self.monitor._dispatch_notification_once(healthy_id))
        with self.store.lock:
            after = dict(self.store.db.execute("SELECT * FROM outbox WHERE key=?", (job['key'],)).fetchone())
        self.assertEqual(after, before)
        self.assertEqual(failed.sent, [])
        self.assertEqual(len(healthy.sent), 1)
        self.assertEqual(self.monitor._notification_channel_status(failed_id)["status"], "error")

    def test_saving_failure_preserves_all_adapters_and_file(self):
        identifier, adapter = self.save_channel()
        before = (self.directory / "notifications.json").read_bytes()
        with patch("monitor.service.save_notification_channels", side_effect=ValueError("配置保存失败")):
            with self.assertRaises(ValueError):
                self.monitor.save_notification_settings({"id": identifier, "enabled": False})
        self.assertIs(self.monitor.notification_adapters[identifier], adapter)
        self.assertEqual((self.directory / "notifications.json").read_bytes(), before)

    def test_member_append_and_precise_removal_are_saved_without_sending(self):
        adapter = FakeAdapter('dingtalk')
        with patch('monitor.service.adapter_from_config', return_value=adapter):
            created = self.monitor.save_notification_settings(config(name='值班提醒', channel='dingtalk',
                enabled=True, mention_mode='members', mention_mobiles=['13900000001', '13911111101']))
            public = created['channels'][0]
            first_id = public['mention_mobile_targets'][0]['id']
            appended = self.monitor.save_notification_settings({'id': created['id'],
                'mention_mobiles': ['13900000003'], 'remove_mention_target_ids': [first_id]})
        saved = load_notification_channels(self.directory)[0]
        self.assertEqual(saved['mention_mobiles'], ['13911111101', '13900000003'])
        self.assertEqual(appended['channels'][0]['mention_mobile_count'], 2)
        self.assertEqual(adapter.sent, [])
        self.assertEqual(self.store.outbox_counts(), {})
        self.assertNotIn('13900000003', json.dumps(appended))
        before = (self.directory / 'notifications.json').read_bytes()
        with self.assertRaises(ValueError) as caught:
            self.monitor.save_notification_settings({'id': created['id'],
                'mention_mobiles': ['13900000004'], 'remove_mention_target_ids': [first_id]})
        self.assertIn('刷新', str(caught.exception))
        self.assertEqual((self.directory / 'notifications.json').read_bytes(), before)
        self.assertIs(self.monitor.notification_adapters[created['id']], adapter)

    def test_hot_disable_waits_only_for_its_inflight_receipt(self):
        first_id, _ = self.save_channel("slow")
        second_id, second = self.save_channel("fast")
        first = BlockingAdapter()
        self.monitor.notification_adapters[first_id] = first
        add_p0(self.store)
        self.monitor._route_notification_jobs()
        sender = threading.Thread(target=self.monitor._dispatch_notification_once, args=(first_id,))
        sender.start()
        self.assertTrue(first.started.wait(1))
        disabled = threading.Event()
        saver = threading.Thread(target=lambda: (self.monitor.save_notification_settings({"id": first_id, "enabled": False}), disabled.set()))
        saver.start()
        try:
            self.assertFalse(disabled.wait(0.05))
            add_p0(self.store, 'arrived-while-saving-slow')
            self.monitor._route_notification_jobs()
            self.assertTrue(self.monitor._dispatch_notification_once(second_id))
            self.assertEqual(len(second.sent), 1)
            self.assertTrue(self.monitor._dispatch_notification_once(second_id))
            self.assertEqual(len(second.sent), 2)
        finally:
            first.release.set()
        sender.join(2)
        saver.join(2)
        self.assertTrue(disabled.is_set())
        self.assertNotIn(first_id, self.monitor.notification_adapters)
        self.assertEqual(self.store.outbox_counts(channel_id=first_id)["delivered"], 1)

    def test_independent_workers_allow_other_channel_to_deliver_during_slow_request(self):
        slow_id, _ = self.save_channel("slow")
        fast_id, fast = self.save_channel("fast")
        slow = BlockingAdapter()
        self.monitor.notification_adapters[slow_id] = slow
        add_p0(self.store)
        self.monitor._route_notification_jobs()
        self.monitor._ensure_notification_workers()
        try:
            self.assertTrue(slow.started.wait(1))
            for _ in range(100):
                if fast.sent:
                    break
                threading.Event().wait(0.01)
            self.assertEqual(len(fast.sent), 1)
            self.assertEqual(self.store.outbox_counts(channel_id=fast_id)["delivered"], 1)
        finally:
            slow.release.set()
            self.monitor.stop()

    def test_manual_test_specific_disabled_channel_never_touches_queue(self):
        identifier, _ = self.save_channel("测试客户", enabled=False)
        add_p0(self.store)
        before = self.queue_snapshot()
        adapter = FakeAdapter()
        with patch("monitor.service.adapter_from_config", return_value=adapter) as factory, \
             patch("monitor.service.ModelClassifier", side_effect=AssertionError("No model call")):
            receipt = self.monitor.test_notification_channel(identifier)
        self.assertTrue(factory.call_args.kwargs["allow_disabled"])
        self.assertFalse(factory.call_args.args[0]["enabled"])
        self.assertEqual(self.queue_snapshot(), before)
        self.assertEqual(self.store.model_counts(), {})
        self.assertFalse(self.monitor.notification_adapters)
        self.assertEqual(receipt, {"transport": "webhook", "http_status": 204, "customer_acknowledged": False})
        self.assertNotIn("real-mail", json.dumps(adapter.sent[0][0]))

    def test_manual_test_failure_safe_and_does_not_change_live_health(self):
        identifier, _ = self.save_channel(enabled=False)
        adapter = FakeAdapter()
        adapter.send = MagicMock(side_effect=RuntimeError("PRIVATE-TOKEN-AND-URL"))
        before = self.monitor.notification_status()
        with patch("monitor.service.adapter_from_config", return_value=adapter):
            with self.assertRaises(NotificationDeliveryError) as caught:
                self.monitor.test_notification_channel(identifier)
        self.assertNotIn("PRIVATE-TOKEN", str(caught.exception))
        self.assertEqual(self.monitor.notification_status(), before)

    def test_delete_only_cancels_its_pending_channel_not_another(self):
        first_id, _ = self.save_channel("deleted")
        second_id, second = self.save_channel("kept")
        add_p0(self.store)
        self.monitor._route_notification_jobs()
        self.monitor.delete_notification_channel({"id": first_id})
        self.assertEqual(self.store.outbox_counts(channel_id=first_id)["cancelled"], 1)
        self.assertEqual(self.store.outbox_counts(channel_id=second_id)["pending"], 1)
        self.assertTrue(self.monitor._dispatch_notification_once(second_id))
        self.assertEqual(len(second.sent), 1)
        self.assertEqual([channel['id'] for channel in self.monitor.notification_settings()['channels']], [second_id])
        self.assertEqual([channel['id'] for channel in load_notification_channels(self.directory)], [second_id])

    def test_invalid_startup_configuration_remains_repairable(self):
        (self.directory / "notifications.json").write_text('{"url":"PRIVATE-BROKEN"', encoding="utf-8")
        monitor = Monitor(self.directory, self.store, FakeGmail())
        self.assertEqual(monitor.notification_settings()["status"]["status"], "error")
        self.assertEqual(monitor.notification_settings()["channels"], [])
        self.assertNotIn("PRIVATE-BROKEN", json.dumps(monitor.notification_settings()))
        monitor.save_notification_settings({"enabled": False, "channel": "feishu", "name": "修复配置"})
        self.assertEqual(monitor.notification_status()["status"], "unconfigured")
        self.assertEqual(load_notification_channels(self.directory)[0]["channel"], "feishu")

    def test_single_legacy_keeps_stable_id_and_all_credentials_when_other_channel_added(self):
        legacy = config(enabled=True, channel='dingtalk')
        (self.directory / "notifications.json").write_text(json.dumps(legacy))
        with patch('monitor.service.adapter_from_config', return_value=FakeAdapter('dingtalk')):
            monitor = Monitor(self.directory, self.store, FakeGmail())
        self.assertEqual(monitor.notification_channels[0]['id'], 'legacy')
        for field in ('url', 'bearer_token', 'hmac_secret', 'signing_secret', 'enabled'):
            self.assertEqual(monitor.notification_channels[0][field], legacy[field])
        monitor.save_notification_settings({'name':'新客户', 'channel':'feishu', 'enabled':False})
        migrated = load_notification_channels(self.directory)
        self.assertEqual(len(migrated), 2)
        self.assertEqual(migrated[0]['id'], 'legacy')
        self.assertEqual(migrated[0]['signing_secret'], 'sign-secret')
        self.assertTrue(migrated[0]['enabled'])


class ChannelCollectionTests(unittest.TestCase):
    def test_upsert_names_notes_ids_and_secret_retention(self):
        channels, first = upsert_notification_channel([], config(name='客户 A', note='机房告警', channel='dingtalk'))
        channels, second = upsert_notification_channel(channels, config(name='客户 B', note='', channel='feishu'))
        channels, edited = upsert_notification_channel(channels, {'id':first['id'], 'name':'客户 A 新名称', 'note':'更新备注', 'url':''})
        self.assertEqual(len(channels), 2)
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(edited['url'], first['url'])
        self.assertEqual(edited['name'], '客户 A 新名称')
        self.assertEqual(channels[1], second)
        channels, switched = upsert_notification_channel(channels, {'id':first['id'], 'channel':'webhook'})
        self.assertEqual(switched['signing_secret'], '')
        self.assertEqual(switched['url'], '')
        for incoming in ({'name':''}, {'name':'x'*81}, {'note':'x'*501}, {'id':'not-existing'}):
            with self.assertRaises(ValueError):
                upsert_notification_channel(channels, incoming)

    def test_legacy_fallback_and_new_empty_collection_prevents_fallback(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / 'webhook.json').write_text(json.dumps(config(enabled=True)))
            channels = load_notification_channels(directory)
            self.assertEqual(channels[0]['id'], 'legacy')
            self.assertTrue(channels[0]['enabled'])
            save_notification_channels(directory, [])
            self.assertEqual(load_notification_channels(directory), [])
            self.assertEqual((directory / 'notifications.json').stat().st_mode & 0o777, 0o600)

    def test_invalid_duplicate_ids_and_secret_inputs_do_not_leak(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            single = {**config(), 'id':'duplicate', 'name':'客户', 'note':''}
            (directory / 'notifications.json').write_text(json.dumps({'channels':[single,single]}))
            with self.assertRaises(ValueError) as caught:
                load_notification_channels(directory)
            self.assertNotIn('sign-secret', str(caught.exception))


class ChannelApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.server = create_server(self.directory, 0, start_workers=False)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.csrf = self.get("/api/state")["csrf_token"]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        self.server.monitor.store.db.close()
        self.temporary.cleanup()

    def get(self, path, headers=None):
        with self.opener.open(urllib.request.Request(self.url + path, headers=headers or {})) as response:
            return json.load(response)

    def post(self, path, value, *, origin=None, csrf=None):
        headers = {"Content-Type": "application/json", "Origin": origin or self.url,
                   "X-CSRF-Token": self.csrf if csrf is None else csrf}
        request = urllib.request.Request(self.url + path, data=json.dumps(value).encode(), headers=headers)
        with self.opener.open(request) as response:
            return json.load(response)

    def test_create_edit_delete_roundtrip_masks_secrets_and_never_sends_on_save(self):
        adapter = FakeAdapter()
        with patch("monitor.service.adapter_from_config", return_value=adapter):
            result = self.post("/api/notifications/settings", config(enabled=True, name='客户 A', note='测试备注'))
        self.assertTrue(result["ok"])
        self.assertEqual(result['channels'][0]['id'], result['id'])
        self.assertTrue(result["channels"][0]["has_url"])
        self.assertEqual(result["status"]["status"], "ready")
        self.assertEqual(adapter.sent, [])
        public = self.get("/api/notifications/settings")
        self.assertEqual(public["channels"], result["channels"])
        for private in ("url-secret", "private/path", "bearer-secret", "hmac-secret", "sign-secret"):
            self.assertNotIn(private, json.dumps(public))
        self.assertEqual((self.directory / "notifications.json").stat().st_mode & 0o777, 0o600)
        edited = self.post('/api/notifications/settings', {'id':result['id'], 'name':'客户 A 修改', 'enabled':False})
        self.assertEqual(len(edited['channels']), 1)
        self.assertEqual(edited['channels'][0]['name'], '客户 A 修改')
        deleted = self.post('/api/notifications/delete', {'id':result['id']})
        self.assertEqual(deleted['channels'], [])

    def test_settings_delete_and_test_require_origin_csrf_and_host(self):
        for path in ("/api/notifications/settings", "/api/notifications/delete", "/api/notifications/test"):
            for kwargs in ({"origin": "https://evil.test"}, {"csrf": ""}):
                with self.subTest(path=path, policy=list(kwargs)):
                    with self.assertRaises(urllib.error.HTTPError) as caught:
                        self.post(path, {}, **kwargs)
                    self.assertEqual(caught.exception.code, 403)
                    caught.exception.close()
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.get("/api/notifications/settings", {"Host": "evil.test"})
        self.assertEqual(caught.exception.code, 403)
        caught.exception.close()

    def test_unconfigured_test_and_enable_missing_url_are_400(self):
        for path, value in (("/api/notifications/test", {}),
                            ("/api/notifications/delete", {'id':'missing'}),
                            ("/api/notifications/settings", {"enabled": True})):
            with self.subTest(path=path):
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    self.post(path, value)
                self.assertEqual(caught.exception.code, 400)
                self.assertIn("error", json.load(caught.exception))
                caught.exception.close()
        self.assertFalse((self.directory / "notifications.json").exists())

    def test_disabled_channel_test_is_specific_synthetic_and_safe_receipt(self):
        saved = self.post("/api/notifications/settings", config(name='测试渠道'))
        adapter = FakeAdapter()
        with patch("monitor.service.adapter_from_config", return_value=adapter):
            response = self.post("/api/notifications/test", {'id':saved['id'], "subject": "SHOULD-NOT-BE-FORWARDED"})
        self.assertTrue(response["ok"])
        self.assertNotIn("hidden_token", response["receipt"])
        payload = adapter.sent[0][0]
        self.assertIsNone(payload["customer_notice"]["priority"])
        self.assertIn("不是实际断电通知", payload["customer_notice"]["markdown_message"])
        self.assertNotIn("SHOULD-NOT-BE-FORWARDED", json.dumps(payload))
        self.assertEqual(self.server.monitor.store.outbox_counts(), {})
        self.assertEqual(self.server.monitor.store.model_counts(), {})

    def test_robot_provider_rejection_502_does_not_reset_actual_queue(self):
        saved = self.post("/api/notifications/settings", config(channel="dingtalk", name='测试钉钉'))
        add_p0(self.server.monitor.store)
        response = MagicMock()
        response.status = 200
        response.read.return_value = b'{"errcode":310000,"errmsg":"PRIVATE-RESPONSE-TOKEN"}'
        response.__enter__.return_value = response
        opener = MagicMock()
        opener.open.return_value = response
        with patch("monitor.notifications.urllib.request.build_opener", return_value=opener):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.post("/api/notifications/test", {'id':saved['id']})
        self.assertEqual(caught.exception.code, 502)
        body = json.load(caught.exception)
        caught.exception.close()
        self.assertEqual(body["error_code"], "provider_rejected")
        self.assertNotIn("PRIVATE-RESPONSE", json.dumps(body))
        self.assertEqual(self.server.monitor.notification_status()["status"], "unconfigured")


if __name__ == "__main__":
    unittest.main()
