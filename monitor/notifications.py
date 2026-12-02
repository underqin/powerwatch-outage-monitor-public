from .diagnostics import emit, facts_summary
"""Customer notice schema and optional HTTPS delivery adapter.

The wire schema belongs to PowerWatch. It is not an Alibaba API contract or an
acknowledgement that a customer has read an alert.
"""
import base64
import hashlib
import hmac
import inspect
import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from .http_client import NoRedirect

from .customer_notice import P0_NOTICE_TITLE, SCHEMA_VERSION, build_customer_notice, normalize_power_details

class NotificationDeliveryError(Exception):
    """Only fixed diagnostics may be persisted or displayed to the operator."""

    def __init__(self, status=0, code="delivery_failed", provider_code=None):
        self.status = int(status) if type(status) is int else 0
        self.code = code if code in {"http_error", "redirect_rejected", "network_error", "delivery_failed", "invalid_payload", "provider_rejected", "invalid_response"} else "delivery_failed"
        self.provider_code = provider_code if type(provider_code) is int else None
        labels = {"http_error": "渠道推送未获成功响应", "redirect_rejected": "渠道推送重定向已拒绝",
                  "network_error": "渠道推送网络连接失败", "delivery_failed": "渠道推送失败",
                  "invalid_payload": "客户通知数据无效", "provider_rejected": "通知平台未接受消息",
                  "invalid_response": "通知平台未返回明确成功响应"}
        self.safe_message = labels[self.code] + (f"（HTTP {self.status}）" if self.status else "")
        if self.provider_code is not None:
            self.safe_message += f"（平台代码 {self.provider_code}）"
        super().__init__(self.safe_message)


class NotificationAdapter(Protocol):
    def send(self, payload: dict, *, idempotency_key: str) -> dict | None:
        """Deliver or raise. Receiver deduplicates by the stable idempotency key."""
        ...


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def _mention_targets(value, *, mobiles=False):
    """Keep member identifiers as data, never as arbitrary Markdown input."""
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError("通知成员必须为列表，每类最多 100 位")
    output = []
    pattern = r"\+?[1-9]\d{5,19}" if mobiles else r"[A-Za-z0-9_.:-]{1,128}"
    for item in value:
        if not isinstance(item, str) or not re.fullmatch(pattern, item, flags=re.ASCII):
            raise ValueError("通知成员的手机号或用户 ID 格式无效")
        if not mobiles and item.lower() in {'all', 'everyone'}:
            raise ValueError("通知所有群成员请使用 @所有人 选项")
        if item not in output:
            output.append(item)
    return output


def validate_mentions(config, channel):
    mode = config.get('mention_mode', 'none')
    if not isinstance(mode, str) or mode not in {'none', 'all', 'members'}:
        raise ValueError("通知成员选项必须为不 @、@所有人或指定成员")
    mobiles = _mention_targets(config.get('mention_mobiles', []), mobiles=True)
    user_ids = _mention_targets(config.get('mention_user_ids', []))
    if channel != 'dingtalk' and (mode != 'none' or mobiles or user_ids):
        raise ValueError("成员 @ 配置目前仅支持钉钉渠道")
    if mode == 'members' and not mobiles and not user_ids:
        raise ValueError("指定通知成员时，请填写至少一个手机号或用户 ID")
    return {'mention_mode': mode, 'mention_mobiles': mobiles, 'mention_user_ids': user_ids}


def validate_webhook_config(config):
    """Validate without reflecting URLs or secrets in errors."""
    if not isinstance(config, dict):
        raise ValueError("客户通知配置必须为对象")
    enabled = config.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError("客户通知启用选项必须为布尔值")
    channel = config.get("channel", "webhook")
    if not isinstance(channel, str) or channel not in {"webhook", "dingtalk", "feishu", "aliyun_cms"}:
        raise ValueError("客户通知渠道必须为 webhook、dingtalk、feishu 或 aliyun_cms")
    url = config.get("url", "")
    if not isinstance(url, str) or any(c in url for c in "\r\n"):
        raise ValueError("客户通知地址格式无效")
    if url:
        try:
            parsed = urllib.parse.urlsplit(url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
                raise ValueError
            parsed.port
        except ValueError:
            raise ValueError("客户通知地址必须是 HTTPS 地址，不能含用户名、密码或片段") from None
    timeout = config.get("timeout_seconds", 10)
    if type(timeout) not in {int, float} or not math.isfinite(timeout) or not 1 <= timeout <= 60:
        raise ValueError("渠道请求超时必须为 1–60 秒")
    output = {"enabled": enabled, "channel": channel, "url": url, "timeout_seconds": timeout}
    for key in ("bearer_token", "hmac_secret", "signing_secret"):
        value = config.get(key, "")
        if not isinstance(value, str) or len(value) > 8192 or any(c in value for c in "\r\n"):
            raise ValueError("客户通知认证配置格式无效")
        output[key] = value
    output.update(validate_mentions(config, channel))
    if channel == 'aliyun_cms':
        from .aliyun_cms import ENDPOINT, validate_cms_fields
        output.update(validate_cms_fields(config))
        output['url'] = ENDPOINT
        for key in ('bearer_token', 'hmac_secret', 'signing_secret'):
            output[key] = ''
    return output


validate_notification_config = validate_webhook_config


class WebhookNotificationAdapter:
    """Post the PowerWatch schema; subclass/map it for a customer's real API."""

    def __init__(self, config):
        self.config = validate_webhook_config(config)
        if not self.config["enabled"] or not self.config["url"]:
            raise ValueError("客户通知渠道未配置或未启用")

    def map_payload(self, payload):
        """Override when the customer supplies a confirmed API mapping."""
        customer_notice = payload.get("customer_notice")
        if isinstance(customer_notice, dict) and customer_notice.get("schema_version") == SCHEMA_VERSION:
            return customer_notice
        return payload if payload.get("schema_version") == SCHEMA_VERSION else build_customer_notice(payload)

    def request_url(self):
        return self.config["url"]

    def authentication_headers(self, body):
        headers = {}
        if self.config["bearer_token"]:
            headers["Authorization"] = "Bearer " + self.config["bearer_token"]
        if self.config["hmac_secret"]:
            timestamp = str(int(time.time()))
            signature = hmac.new(self.config["hmac_secret"].encode("utf-8"), timestamp.encode("ascii") + b"." + body, hashlib.sha256).hexdigest()
            headers["X-PowerWatch-Timestamp"] = timestamp
            headers["X-PowerWatch-Signature"] = "sha256=" + signature
        return headers

    def response_receipt(self, response):
        """Override only for a customer's confirmed business-response contract.

        The default does not parse a response body or assume customer ack.
        """
        return {"transport": "webhook", "http_status": response.status,
                "delivered_at": _utc_now(), "customer_acknowledged": False}

    def send(self, payload, *, idempotency_key):
        if not isinstance(idempotency_key, str) or not idempotency_key or len(idempotency_key) > 1000 or any(c in idempotency_key for c in "\r\n"):
            raise NotificationDeliveryError(code="invalid_payload")
        try:
            body = json.dumps(self.map_payload(payload), ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError, AttributeError):
            raise NotificationDeliveryError(code="invalid_payload") from None
        headers = {"Content-Type": "application/json; charset=utf-8", "Accept": "application/json", "Idempotency-Key": idempotency_key}
        headers.update(self.authentication_headers(body))
        request = urllib.request.Request(self.request_url(), data=body, headers=headers, method="POST")
        try:
            with urllib.request.build_opener(NoRedirect()).open(request, timeout=self.config["timeout_seconds"]) as response:
                status = response.status
                if not 200 <= status < 300:
                    raise NotificationDeliveryError(status, "redirect_rejected" if 300 <= status < 400 else "http_error")
                # A success can be 204 or a non-JSON body. It proves HTTP delivery
                # only; the customer API's business acknowledgement is separate.
                return self.response_receipt(response)
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
            raise NotificationDeliveryError(status, "redirect_rejected" if 300 <= status < 400 else "http_error") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise NotificationDeliveryError(0, "network_error") from None
        except NotificationDeliveryError:
            raise
        except Exception:
            raise NotificationDeliveryError(0, "delivery_failed") from None


class _BotNotificationAdapter(WebhookNotificationAdapter):
    """A bot HTTP 200 alone is not a successful platform acceptance."""

    transport = "bot"

    def notice_message(self, payload):
        notice = super().map_payload(payload)
        message = notice.get("markdown_message") or notice.get("message")
        if not isinstance(message, str) or not message.strip():
            raise NotificationDeliveryError(code="invalid_payload")
        return message

    def notice_title(self, payload):
        notice = super().map_payload(payload)
        return notice.get('title') or ('客户通知渠道测试' if notice.get('source') == 'test' else P0_NOTICE_TITLE)

    def authentication_headers(self, body):
        # Provider robot signatures are distinct from the generic webhook HMAC.
        return {"Authorization": "Bearer " + self.config["bearer_token"]} if self.config["bearer_token"] else {}

    def response_json(self, response):
        try:
            body = response.read(32769)
            if len(body) > 32768:
                raise ValueError
            result = json.loads(body)
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (ValueError, TypeError, UnicodeError):
            raise NotificationDeliveryError(response.status, "invalid_response") from None

    def accepted_receipt(self, response):
        return {"transport": self.transport, "http_status": response.status,
                "provider_accepted": True, "delivered_at": _utc_now(), "customer_acknowledged": False}


class DingTalkNotificationAdapter(_BotNotificationAdapter):
    transport = "dingtalk"

    def map_payload(self, payload):
        message = self.notice_message(payload)
        mode = self.config['mention_mode']
        at = {'isAtAll': mode == 'all'}
        if mode == 'all':
            message += '\n\n@所有人'
        elif mode == 'members':
            mobiles, user_ids = self.config['mention_mobiles'], self.config['mention_user_ids']
            at.update(atMobiles=list(mobiles), atUserIds=list(user_ids))
            targets = list(dict.fromkeys([*mobiles, *user_ids]))
            message += '\n\n' + ' '.join('@' + target for target in targets)
        return {"msgtype": "markdown", "markdown": {"title": self.notice_title(payload),
                "text": message}, 'at': at}

    def request_url(self):
        secret = self.config["signing_secret"]
        if not secret:
            return self.config["url"]
        timestamp = str(int(time.time() * 1000))
        signed = hmac.new(secret.encode("utf-8"), (timestamp + "\n" + secret).encode("utf-8"), hashlib.sha256).digest()
        sign = base64.b64encode(signed).decode("ascii")
        url = urllib.parse.urlsplit(self.config["url"])
        query = [(name, value) for name, value in urllib.parse.parse_qsl(url.query, keep_blank_values=True) if name not in {"timestamp", "sign"}]
        query.extend([("timestamp", timestamp), ("sign", sign)])
        return urllib.parse.urlunsplit((url.scheme, url.netloc, url.path, urllib.parse.urlencode(query), ""))

    def response_receipt(self, response):
        result = self.response_json(response)
        code = result.get("errcode")
        if type(code) is not int:
            raise NotificationDeliveryError(response.status, "invalid_response")
        if code != 0:
            raise NotificationDeliveryError(response.status, "provider_rejected", provider_code=code)
        return self.accepted_receipt(response)


class FeishuNotificationAdapter(_BotNotificationAdapter):
    transport = "feishu"

    def map_payload(self, payload):
        body = {"msg_type": "interactive", "card": {
            "config": {"wide_screen_mode": True},
            "header": {"template": "blue" if payload.get('source') == 'test' or payload.get('customer_notice', {}).get('source') == 'test' else "red",
                       "title": {"tag": "plain_text", "content": self.notice_title(payload)}},
            "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": self.notice_message(payload)}}]}}
        secret = self.config["signing_secret"]
        if secret:
            timestamp = str(int(time.time()))
            # Feishu uses timestamp + newline + secret AS THE KEY, signing an
            # empty message. This is not DingTalk's secret-key HMAC algorithm.
            signed = hmac.new((timestamp + "\n" + secret).encode("utf-8"), b"", hashlib.sha256).digest()
            body.update(timestamp=timestamp, sign=base64.b64encode(signed).decode("ascii"))
        return body

    def response_receipt(self, response):
        result = self.response_json(response)
        code = result.get("code") if "code" in result else result.get("StatusCode")
        if type(code) is not int:
            raise NotificationDeliveryError(response.status, "invalid_response")
        if code != 0:
            raise NotificationDeliveryError(response.status, "provider_rejected", provider_code=code)
        return self.accepted_receipt(response)


def create_notification_adapter(directory):
    """Compatibility helper returning the first enabled saved adapter.

    Production uses the full per-channel adapter map, never this single view.
    """
    path = Path(directory) / "notifications.json"
    if not path.exists():
        path = Path(directory) / "webhook.json"
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict) and 'channels' in value:
            return next(iter(create_notification_adapters(directory).values()), None)
        config = validate_webhook_config(value)
    except (ValueError, OSError):
        raise ValueError("客户通知配置读取失败，请检查本地私有配置") from None
    if not config["enabled"] or not config["url"]:
        return None
    from .channel_config import adapter_from_config
    return adapter_from_config(config)


def create_notification_adapters(directory):
    """Load every enabled channel, retaining its stable configuration ID."""
    from .channel_config import adapter_from_config, load_notification_channels
    return {channel['id']: adapter for channel in load_notification_channels(directory)
            if (adapter := adapter_from_config(channel)) is not None}


def dispatch_one(store, adapter: NotificationAdapter | None, channel_id=None):
    """At-least-once delivery; a crash after send may replay the same stable key."""
    if adapter is None:
        return False
    job = store.outbox_job(channel_id=channel_id) if channel_id is not None else store.outbox_job()
    if not job:
        return False
    try:
        payload = json.loads(job['payload'])
        emit('delivery.started', job.get('event_id',''), channel_id=channel_id, key=job['key'], facts=facts_summary(payload.get('power_details')))
        receipt = adapter.send(payload, idempotency_key=job["key"])
        emit('delivery.accepted', job.get('event_id',''), channel_id=channel_id, key=job['key'], http_status=receipt.get('http_status') if isinstance(receipt,dict) else None)
        if "receipt" in inspect.signature(store.outbox_finish).parameters:
            store.outbox_finish(job["key"], receipt=receipt)
        else:
            store.outbox_finish(job["key"])
    except NotificationDeliveryError as error:
        emit('delivery.failed', job.get('event_id',''), channel_id=channel_id, key=job['key'], error_type=type(error).__name__)
        store.outbox_failure(job, error.safe_message + "，将自动重试")
    except Exception as error:
        emit("delivery.failed", job.get("event_id", ""), channel_id=channel_id, key=job["key"], error_type=type(error).__name__)
        store.outbox_failure(job, "渠道推送失败，将自动重试")
    return True
