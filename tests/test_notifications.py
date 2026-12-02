import base64
import hashlib
import hmac
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import MagicMock, patch

from monitor.notifications import (
    SCHEMA_VERSION, DingTalkNotificationAdapter, FeishuNotificationAdapter, NotificationDeliveryError, WebhookNotificationAdapter,
    build_customer_notice, create_notification_adapter, create_notification_adapters, dispatch_one,
    normalize_power_details, validate_webhook_config,
)


def event(**updates):
    value = {"id": "gmail-m1", "priority": "P0", "subject": "Google power issue",
             "status": "new", "source": "gmail", "sender": "TAM <tam@example.test>",
             "received_at": "2026-10-04T10:00:00+08:00", "detected_at": "2026-10-04T02:00:05+00:00",
             "reason": "可能发生计划外限电，具体影响待核实", "needs_review": True}
    value.update(updates)
    return value


def config(**updates):
    value = {"enabled": True, "url": "https://receiver.example.test/webhook", "timeout_seconds": 8,
             "bearer_token": "test-bearer", "hmac_secret": "test-secret"}
    value.update(updates)
    return value


class NoticeTests(unittest.TestCase):
    def test_missing_details_are_unknown_not_derived_from_arrival_or_priority(self):
        notice = build_customer_notice(event())
        self.assertEqual(notice["schema_version"], SCHEMA_VERSION)
        self.assertEqual(notice["priority"], "P0")
        self.assertEqual(notice["planning"], "unknown")
        details = notice["power_details"]
        for field in ("start_time", "end_time", "start_window_minutes", "duration_minutes", "affected_racks", "affected_instances"):
            self.assertIsNone(details[field])
        self.assertEqual(details["zones"], [])
        self.assertIn("**预计结束时间：** 尚未提供，等待后续更新", notice["message"])
        self.assertNotIn("影响数量", notice["message"])
        self.assertIn("**影响区域：** us-west8-a", notice["message"])
        self.assertFalse(notice["delivery"]["customer_acknowledged"])

    def test_relative_window_is_not_outage_duration(self):
        details = {"event_type": "unplanned_curtailment", "certainty": "possible",
                   "start_window_minutes": {"min": 5, "max": 30},
                   "scope_text": "all capacity optimized workloads", "scope_extent": "potentially_all"}
        notice = build_customer_notice(event(), details)
        self.assertEqual(notice["planning"], "unplanned")
        self.assertEqual(notice["power_details"]["start_window_minutes"], {"min": 5, "max": 30})
        self.assertIsNone(notice["power_details"]["duration_minutes"])
        self.assertIsNone(notice["power_details"]["start_time"])
        self.assertNotIn("事件状态", notice["message"])
        self.assertEqual(notice["power_details"]["certainty"], "possible")
        self.assertIn("5–30 分钟内可能开始", notice["message"])
        self.assertIn("可能影响相关范围内的全部容量优化型工作负载", notice["message"])
        self.assertIn("以 Google 原通知时间为准", notice["message"])
        self.assertNotIn("已经断电", notice["message"])

    def test_explicit_start_end_duration_location_counts_preserved(self):
        details = {"event_type": "unplanned_curtailment", "certainty": "confirmed",
                   "start_time": "2026-10-10T03:00:00Z", "end_time": "2026-10-10T04:00:00+00:00",
                   "duration_minutes": 60, "zones": ["us-central2-b"], "cells": ["cell-c4"],
                   "affected_racks": 2, "affected_instances": 8, "resolution_known": True,
                   "scope_text": "customer reservation A", "scope_extent": "partial", "evidence": {"zone": "us-central2-b"}}
        notice = build_customer_notice(event(power_details=details, needs_review=False))
        self.assertEqual(notice["planning"], "unplanned")
        self.assertEqual(notice["power_details"]["affected_instances"], 8)
        self.assertIn("**维护总时长：** 1小时", notice["message"])
        self.assertIn("**影响区域：** us-central2-b", notice["message"])
        self.assertIn("- cell：cell-c4", notice["message"])
        self.assertIn("2026年10月10日 11:00 AM（北京时间）", notice["message"])
        self.assertIn("2026年10月10日 12:00 PM（北京时间）", notice["message"])
        self.assertEqual(notice["power_details"]["start_time"], "2026-10-10T03:00:00Z")
        self.assertNotIn("恢复安排：未知", notice["message"])

    def test_malformed_model_fields_and_placeholder_locations_not_fabricated(self):
        details = {"start_time": "2026-10-10T03:00:00", "end_time": "tomorrow",
                   "start_window_minutes": {"min": 30, "max": 5}, "duration_minutes": "20",
                   "zones": ["<zone>", "ZONE", "[zone]", "us-central2-b", "us-central2-b"],
                   "cells": ["cell", "[cell]", "cell-A"], "affected_racks": True, "affected_instances": -3,
                   "certainty": ["confirmed"], "event_type": ["power_outage"], "scope_extent": ["all"]}
        normalized = normalize_power_details(details)
        for field in ("start_time", "end_time", "start_window_minutes", "duration_minutes", "affected_racks", "affected_instances"):
            self.assertIsNone(normalized[field])
        self.assertEqual(normalized["zones"], ["us-central2-b"])
        self.assertEqual(normalized["cells"], ["cell-A"])
        self.assertEqual(normalized["certainty"], "unknown")
        self.assertEqual(normalized["event_type"], "unknown")

    def test_model_supplement_does_not_modify_original_event(self):
        original = event(power_details={"zones": ["us-central2-b"]})
        before = json.dumps(original, sort_keys=True)
        build_customer_notice(original)
        self.assertEqual(json.dumps(original, sort_keys=True), before)


    def test_minimal_title_only_p0_never_claims_actual_outage(self):
        notice = build_customer_notice(event(subject="Power issue", reason="仅主题提示供电风险，待核实"))
        self.assertEqual(notice["information_completeness"], "minimal")
        self.assertNotIn("事件状态", notice["message"])
        self.assertEqual(notice["power_details"]["occurrence"], "unknown")
        self.assertIn("**维护开始时间：** 尚未提供", notice["message"])
        self.assertIn("**影响区域：** us-west8-a", notice["message"])
        self.assertNotIn("已停电", notice["message"])
        self.assertNotIn("affected_instances", notice["missing_fields"])

    def test_time_only_notice_renders_known_time_without_location_placeholder_list(self):
        notice = build_customer_notice(event(), {"start_time": "2026-10-04T10:30:00+08:00", "duration_minutes": 20})
        self.assertEqual(notice["information_completeness"], "partial")
        self.assertIn("**维护开始时间：** 2026年10月4日 10:30 AM（北京时间）", notice["message"])
        self.assertIn("**维护总时长：** 20分钟", notice["message"])
        self.assertIn("**预计结束时间：** 尚未提供，等待后续更新", notice["message"])
        self.assertNotIn("结束时间 ", notice["message"])
        self.assertNotIn("zones 未知", notice["message"])

    def test_legacy_rack_count_only_notice_keeps_facts_without_customer_counts(self):
        notice = build_customer_notice(event(), {"affected_racks": 3})
        self.assertEqual(notice["information_completeness"], "minimal")
        self.assertNotIn("机柜", notice["message"])
        self.assertEqual(notice["power_details"]["affected_racks"], 3)
        self.assertNotIn("affected_racks", notice["missing_fields"])
        self.assertNotIn("affected_instances", notice["missing_fields"])

    def test_partial_location_only_shows_supplied_location(self):
        notice = build_customer_notice(event(), {"zones": ["us-central2-b"], "scope_extent": "potentially_all"})
        self.assertEqual(notice["information_completeness"], "partial")
        self.assertIn("**影响区域：** us-central2-b", notice["message"])
        self.assertNotIn("cell：未知", notice["message"])
        self.assertIn("可能影响全部相关资源", notice["message"])
        self.assertIn("cells", notice["missing_fields"])

    def test_rack_instance_counts_are_not_required_for_customer_completeness(self):
        details = {"event_type": "unplanned_curtailment", "certainty": "confirmed", "start_time": "2026-10-04T10:00:00+08:00",
                   "end_time": "2026-10-04T10:30:00+08:00", "duration_minutes": 30, "zones": ["us-central2-b"],
                   "cells": ["cell-A"], "affected_racks": 2, "affected_instances": 4,
                   "scope_text": "reservation A", "scope_extent": "partial", "resolution_known": True}
        notice = build_customer_notice(event(), details)
        self.assertEqual(notice["information_completeness"], "complete")
        self.assertEqual(notice["missing_fields"], [])
        self.assertNotIn("影响数量", notice["message"])
        details.pop("affected_instances")
        partial = build_customer_notice(event(), details)
        self.assertEqual(partial["information_completeness"], "complete")
        self.assertEqual(partial["missing_fields"], [])


class WebhookTests(unittest.TestCase):
    def response(self, status=204):
        response = MagicMock()
        response.status = status
        response.__enter__.return_value = response
        return response

    def test_https_post_json_idempotency_bearer_hmac_timeout_and_204_receipt(self):
        opener = MagicMock()
        response = self.response()
        opener.open.return_value = response
        adapter = WebhookNotificationAdapter(config())
        with patch("monitor.notifications.urllib.request.build_opener", return_value=opener) as factory, patch("monitor.notifications.time.time", return_value=1800000000):
            receipt = adapter.send(event(), idempotency_key="gmail-m1:P0:v1")
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 8)
        self.assertEqual(request.get_header("Idempotency-key"), "gmail-m1:P0:v1")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-bearer")
        payload = json.loads(request.data)
        self.assertEqual(payload["schema_version"], SCHEMA_VERSION)
        expected = hmac.new(b"test-secret", b"1800000000." + request.data, hashlib.sha256).hexdigest()
        self.assertEqual(request.get_header("X-powerwatch-signature"), "sha256=" + expected)
        self.assertEqual(request.get_header("X-powerwatch-timestamp"), "1800000000")
        self.assertIsNone(factory.call_args.args[0].redirect_request(None, None, 302, "Found", {}, "https://other.example.test"))
        response.read.assert_not_called()
        self.assertEqual(receipt["http_status"], 204)
        self.assertFalse(receipt["customer_acknowledged"])
        self.assertNotIn("test-bearer", json.dumps(receipt))

    def test_already_normalized_payload_keeps_wire_schema(self):
        notice = build_customer_notice(event())
        opener = MagicMock()
        opener.open.return_value = self.response(202)
        with patch("monitor.notifications.urllib.request.build_opener", return_value=opener):
            receipt = WebhookNotificationAdapter(config(bearer_token="", hmac_secret="")).send(notice, idempotency_key="same-key")
        request = opener.open.call_args.args[0]
        self.assertEqual(json.loads(request.data), notice)
        self.assertIsNone(request.get_header("Authorization"))
        self.assertIsNone(request.get_header("X-powerwatch-signature"))
        self.assertEqual(receipt["http_status"], 202)

    def test_outbox_wrapper_sends_only_owned_customer_notice(self):
        notice = build_customer_notice(event())
        notice["notification"] = {"kind": "update", "revision": 2, "idempotency_key": "same-key"}
        wrapped = {**event(), "body": "private unrelated mail content", "customer_notice": notice}
        opener = MagicMock()
        opener.open.return_value = self.response(200)
        with patch("monitor.notifications.urllib.request.build_opener", return_value=opener):
            WebhookNotificationAdapter(config()).send(wrapped, idempotency_key="same-key")
        request = opener.open.call_args.args[0]
        self.assertEqual(json.loads(request.data), notice)
        self.assertNotIn(b"private unrelated", request.data)

    def test_http_failure_and_redirect_are_sanitized_and_response_closed(self):
        for status in (302, 307, 401, 429, 500):
            with self.subTest(status=status):
                body = io.BytesIO(b'{"error":"secret-test-bearer"}')
                error = urllib.error.HTTPError("https://private.example.test/token-secret", status, "secret-test-bearer", {}, body)
                opener = MagicMock()
                opener.open.side_effect = error
                with patch("monitor.notifications.urllib.request.build_opener", return_value=opener), self.assertRaises(NotificationDeliveryError) as caught:
                    WebhookNotificationAdapter(config()).send(event(), idempotency_key="same-key")
                text = str(caught.exception)
                self.assertIn(str(status), text)
                self.assertNotIn("secret", text)
                self.assertNotIn("private", text)
                self.assertTrue(body.closed)
                self.assertEqual(caught.exception.code, "redirect_rejected" if status < 400 else "http_error")

    def test_network_failure_is_sanitized(self):
        opener = MagicMock()
        opener.open.side_effect = urllib.error.URLError("https://private.example.test/test-secret")
        with patch("monitor.notifications.urllib.request.build_opener", return_value=opener), self.assertRaises(NotificationDeliveryError) as caught:
            WebhookNotificationAdapter(config()).send(event(), idempotency_key="same-key")
        self.assertEqual(caught.exception.code, "network_error")
        self.assertNotIn("secret", str(caught.exception))

    def test_unexpected_transport_failure_is_sanitized(self):
        opener = MagicMock()
        opener.open.side_effect = RuntimeError("private-token")
        with patch("monitor.notifications.urllib.request.build_opener", return_value=opener), self.assertRaises(NotificationDeliveryError) as caught:
            WebhookNotificationAdapter(config()).send(event(), idempotency_key="same-key")
        self.assertNotIn("private-token", str(caught.exception))

    def test_invalid_config_not_echoing_url_or_credential(self):
        for updates in ({"url": "http://example.test/private-token"}, {"url": "https://name:private-token@example.test"},
                        {"url": "https://example.test/#private-token"}, {"bearer_token": "private-token\nInjected"},
                        {"timeout_seconds": float("nan")}, {"enabled": "yes"}):
            with self.subTest(updates=updates), self.assertRaises(ValueError) as caught:
                validate_webhook_config(config(**updates))
            self.assertNotIn("private-token", str(caught.exception))

    def test_invalid_idempotency_header_rejected_before_network(self):
        with patch("monitor.notifications.urllib.request.build_opener") as opener, self.assertRaises(NotificationDeliveryError):
            WebhookNotificationAdapter(config()).send(event(), idempotency_key="bad\r\nAuthorization: secret")
        opener.assert_not_called()

    def test_adapter_factory_disabled_or_no_url_does_not_send(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(create_notification_adapter(directory))
            path = Path(directory) / "webhook.json"
            for value in ({}, {"enabled": False, "url": ""}, {"enabled": True, "url": ""}):
                path.write_text(json.dumps(value))
                self.assertIsNone(create_notification_adapter(directory))
            path.write_text(json.dumps(config()))
            self.assertIsInstance(create_notification_adapter(directory), WebhookNotificationAdapter)

    def test_malformed_private_config_reports_safe_diagnostic(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "webhook.json").write_text('{"secret-private-token"')
            with self.assertRaises(ValueError) as caught:
                create_notification_adapter(directory)
            self.assertNotIn("secret-private-token", str(caught.exception))


class BotTests(unittest.TestCase):
    def response(self, value, status=200):
        response = MagicMock()
        response.status = status
        response.__enter__.return_value = response
        response.read.return_value = json.dumps(value).encode() if not isinstance(value, bytes) else value
        return response

    def send(self, adapter, response):
        opener = MagicMock()
        opener.open.return_value = response
        with patch("monitor.notifications.urllib.request.build_opener", return_value=opener), patch("monitor.notifications.time.time", return_value=1800000000):
            receipt = adapter.send({"customer_notice": build_customer_notice(event(), {"start_window_minutes": {"min": 5, "max": 30}})}, idempotency_key="same-key")
        return receipt, opener.open.call_args.args[0]

    def test_dingtalk_real_markdown_and_signature_in_query(self):
        adapter = DingTalkNotificationAdapter(config(channel="dingtalk", url="https://receiver.example.test/bot?access_token=test-token", signing_secret="SECtest", hmac_secret=""))
        receipt, request = self.send(adapter, self.response({"errcode": 0, "errmsg": "ok"}))
        body = json.loads(request.data)
        self.assertEqual(body["msgtype"], "markdown")
        self.assertEqual(body["markdown"]["title"], "TPU机房非计划性断电预警")
        self.assertTrue(body["markdown"]["text"].startswith("### TPU机房非计划性断电预警"))
        self.assertIn("5–30 分钟", body["markdown"]["text"])
        self.assertNotIn("影响数量", body["markdown"]["text"])
        self.assertIn("**影响区域：** us-west8-a", body["markdown"]["text"])
        query = parse_qs(urlsplit(request.full_url).query)
        expected = base64.b64encode(hmac.new(b"SECtest", b"1800000000000\nSECtest", hashlib.sha256).digest()).decode()
        self.assertEqual(query["sign"], [expected])
        self.assertEqual(query["timestamp"], ["1800000000000"])
        self.assertEqual(query["access_token"], ["test-token"])
        self.assertEqual(receipt["transport"], "dingtalk")
        self.assertTrue(receipt["provider_accepted"])
        self.assertFalse(receipt["customer_acknowledged"])
        self.assertEqual(request.get_header("Idempotency-key"), "same-key")

    def test_feishu_interactive_markdown_card_and_distinct_signature_in_body(self):
        adapter = FeishuNotificationAdapter(config(channel="feishu", signing_secret="test-secret", hmac_secret=""))
        receipt, request = self.send(adapter, self.response({"code": 0, "msg": "success"}))
        body = json.loads(request.data)
        self.assertEqual(body["msg_type"], "interactive")
        self.assertEqual(body["card"]["header"]["title"]["content"], "TPU机房非计划性断电预警")
        self.assertEqual(body["card"]["elements"][0]["text"]["tag"], "lark_md")
        self.assertIn("**预计结束时间：** 尚未提供，等待后续更新", body["card"]["elements"][0]["text"]["content"])
        expected = base64.b64encode(hmac.new(b"1800000000\ntest-secret", b"", hashlib.sha256).digest()).decode()
        self.assertEqual(body["timestamp"], "1800000000")
        self.assertEqual(body["sign"], expected)
        self.assertEqual(receipt["transport"], "feishu")
        self.assertTrue(receipt["provider_accepted"])
        self.assertFalse(receipt["customer_acknowledged"])
        self.assertNotIn("sign", parse_qs(urlsplit(request.full_url).query))

    def test_bot_http_200_business_errors_raise_sanitized_error(self):
        for adapter_class, channel, value in [(DingTalkNotificationAdapter,"dingtalk",{"errcode":310000,"errmsg":"private-token"}),
                                             (FeishuNotificationAdapter,"feishu",{"code":19021,"msg":"private-token"})]:
            with self.subTest(channel=channel), self.assertRaises(NotificationDeliveryError) as caught:
                self.send(adapter_class(config(channel=channel)),self.response(value))
            self.assertEqual(caught.exception.status, 200)
            self.assertEqual(caught.exception.code, "provider_rejected")
            self.assertNotIn("private-token", str(caught.exception))

    def test_bot_invalid_or_missing_success_json_is_failure(self):
        for adapter_class, channel in [(DingTalkNotificationAdapter,"dingtalk"),(FeishuNotificationAdapter,"feishu")]:
            for body in (b"", b"not-json", {}, {"success":True}, {"code":False,"errcode":False}):
                with self.subTest(channel=channel,body=body), self.assertRaises(NotificationDeliveryError):
                    self.send(adapter_class(config(channel=channel)),self.response(body))

    def test_feishu_legacy_success_supported_but_modern_error_takes_precedence(self):
        adapter = FeishuNotificationAdapter(config(channel="feishu", signing_secret=""))
        receipt, request = self.send(adapter,self.response({"StatusCode":0,"StatusMessage":"success"}))
        self.assertTrue(receipt["provider_accepted"])
        self.assertNotIn("sign",json.loads(request.data))
        with self.assertRaises(NotificationDeliveryError):
            self.send(adapter,self.response({"StatusCode":0,"code":19021}))

    def test_dingtalk_without_signing_secret_leaves_url_unsigned(self):
        receipt, request = self.send(DingTalkNotificationAdapter(config(channel="dingtalk",signing_secret="")),self.response({"errcode":0}))
        self.assertEqual(request.full_url,"https://receiver.example.test/webhook")
        self.assertTrue(receipt["provider_accepted"])

    def test_new_channel_file_wins_and_disabled_does_not_fall_back(self):
        with tempfile.TemporaryDirectory() as directory:
            legacy=Path(directory)/"webhook.json"; new=Path(directory)/"notifications.json"
            legacy.write_text(json.dumps(config()))
            for channel,adapter_class in [("webhook",WebhookNotificationAdapter),("dingtalk",DingTalkNotificationAdapter),("feishu",FeishuNotificationAdapter)]:
                new.write_text(json.dumps(config(channel=channel)))
                self.assertIsInstance(create_notification_adapter(directory),adapter_class)
            new.write_text(json.dumps({"enabled":False,"channel":"feishu","url":""}))
            self.assertIsNone(create_notification_adapter(directory))

    def test_collection_factory_keeps_all_enabled_channels_and_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            channels = [{**config(channel=channel), 'id':channel, 'name':channel, 'note':''}
                        for channel in ('webhook', 'dingtalk', 'feishu')]
            channels.append({**config(channel='feishu', enabled=False), 'id':'disabled', 'name':'off', 'note':''})
            (Path(directory)/'notifications.json').write_text(json.dumps({'version':2, 'channels':channels}))
            adapters = create_notification_adapters(directory)
            self.assertEqual(set(adapters), {'webhook', 'dingtalk', 'feishu'})
            self.assertIsInstance(adapters['dingtalk'], DingTalkNotificationAdapter)
            self.assertIsInstance(adapters['feishu'], FeishuNotificationAdapter)
            self.assertIsInstance(create_notification_adapter(directory), WebhookNotificationAdapter)

    def test_business_rejection_dispatch_keeps_pending(self):
        store=DispatchTests.Store()
        adapter=DingTalkNotificationAdapter(config(channel="dingtalk"))
        opener=MagicMock();opener.open.return_value=self.response({"errcode":310000,"errmsg":"secret-token"})
        with patch("monitor.notifications.urllib.request.build_opener",return_value=opener):
            self.assertTrue(dispatch_one(store,adapter))
        self.assertEqual(store.finished,[])
        self.assertIn("平台代码 310000",store.failures[0])
        self.assertNotIn("secret-token",store.failures[0])


class DispatchTests(unittest.TestCase):
    class Store:
        def __init__(self):
            self.job = {"key": "m1:P0:v1", "payload": json.dumps(event()), "attempts": 0}
            self.finished, self.failures, self.requested = [], [], 0
        def outbox_job(self):
            self.requested += 1
            return self.job
        def outbox_finish(self, key, receipt=None):
            self.finished.append((key, receipt))
        def outbox_failure(self, job, error):
            self.failures.append(error)

    def test_disabled_adapter_does_not_take_or_finish_job(self):
        store = self.Store()
        self.assertFalse(dispatch_one(store, None))
        self.assertEqual(store.requested, 0)
        self.assertEqual(store.finished, [])

    def test_receipt_persisted_without_claiming_customer_acknowledgement(self):
        store = self.Store()
        receipt = {"http_status": 204, "customer_acknowledged": False}
        adapter = MagicMock()
        adapter.send.return_value = receipt
        self.assertTrue(dispatch_one(store, adapter))
        self.assertEqual(store.finished, [("m1:P0:v1", receipt)])
        adapter.send.assert_called_once()

    def test_legacy_adapter_and_store_remain_compatible(self):
        class LegacyStore(self.Store):
            def outbox_finish(self, key):
                self.finished.append(key)
        store = LegacyStore()
        adapter = MagicMock()
        adapter.send.return_value = None
        self.assertTrue(dispatch_one(store, adapter))
        self.assertEqual(store.finished, ["m1:P0:v1"])

    def test_failed_delivery_retains_pending_job_and_safe_http_detail(self):
        store = self.Store()
        adapter = MagicMock()
        adapter.send.side_effect = NotificationDeliveryError(429, "http_error")
        self.assertTrue(dispatch_one(store, adapter))
        self.assertEqual(store.finished, [])
        self.assertIn("HTTP 429", store.failures[0])
        self.assertIn("自动重试", store.failures[0])

    def test_unknown_failure_never_persists_arbitrary_exception_secrets(self):
        store = self.Store()
        adapter = MagicMock()
        adapter.send.side_effect = RuntimeError("https://private.example.test/private-token")
        self.assertTrue(dispatch_one(store, adapter))
        self.assertNotIn("private", store.failures[0])
        self.assertEqual(store.finished, [])


if __name__ == "__main__":
    unittest.main()
