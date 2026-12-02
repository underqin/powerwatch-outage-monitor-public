"""Private notification settings and safe web-facing configuration metadata."""
import json
import os
import tempfile
import re
import uuid
import hashlib
import hmac
import secrets
from pathlib import Path
from urllib.parse import urlsplit

from .notifications import (
    DingTalkNotificationAdapter, FeishuNotificationAdapter,
    WebhookNotificationAdapter, build_customer_notice,
    validate_notification_config,
)

DEFAULTS = {
    "enabled": False, "channel": "webhook", "url": "", "timeout_seconds": 10,
    "bearer_token": "", "hmac_secret": "", "signing_secret": "",
    "mention_mode": "none", "mention_mobiles": [], "mention_user_ids": [],
}
PRIVATE_FIELDS = ("url", "bearer_token", "hmac_secret", "signing_secret")
CHANNEL_LABELS = {"webhook": "Webhook", "dingtalk": "钉钉", "feishu": "飞书"}
CHANNEL_LABELS['aliyun_cms'] = '阿里云 CMS 电话告警'
CMS_PRIVATE_FIELDS = ('access_key_id', 'access_key_secret')
COLLECTION_VERSION = 2
# Public member IDs are opaque capabilities for this process, not hashes that
# expose low-entropy phone numbers. Config reloads preserve them; a restart
# invalidates old forms and asks the operator to refresh before editing.
_MENTION_TARGET_KEY = secrets.token_bytes(32)


def _mention_target_id(config, field, value):
    context = json.dumps([config.get("id", ""), field, value], ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    return "mt_" + hmac.new(_MENTION_TARGET_KEY, context, hashlib.sha256).hexdigest()


def _mention_hint(value, *, mobile=False):
    if mobile:
        return value[:3] + "****" + value[-2:]
    return "****" if len(value) <= 4 else value[:2] + "****" + value[-2:]


def _remove_mention_targets(previous, incoming, output):
    identifiers = incoming.get("remove_mention_target_ids", [])
    if not isinstance(identifiers, list) or len(identifiers) > 200 or any(
            not isinstance(value, str) or not re.fullmatch(r"mt_[0-9a-f]{64}", value)
            for value in identifiers):
        raise ValueError("待移除的通知成员无效，请刷新渠道配置后重试")
    if not identifiers:
        return
    if previous["channel"] != "dingtalk" or output["channel"] != "dingtalk":
        raise ValueError("成员 @ 配置目前仅支持钉钉渠道")
    known = {_mention_target_id(previous, field, value): (field, value)
             for field in ("mention_mobiles", "mention_user_ids")
             for value in previous.get(field, [])}
    if any(identifier not in known for identifier in identifiers):
        raise ValueError("通知成员列表已更新，请刷新渠道配置后重试")
    removed = {known[identifier] for identifier in identifiers}
    for field in ("mention_mobiles", "mention_user_ids"):
        output[field] = [value for value in output.get(field, [])
                         if (field, value) not in removed]


def _append_mention_targets(saved, added):
    if not isinstance(added, list) or any(not isinstance(value, str) for value in added):
        raise ValueError("通知成员必须为手机号或用户 ID 列表")
    # Validate the final distinct selection once, so adding an already-saved
    # member cannot count twice or replace another member.
    return list(dict.fromkeys([*saved, *added]))


def _channel_identity(value):
    identifier = value.get("id")
    if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identifier):
        raise ValueError("通知渠道 ID 无效")
    name = value.get("name", CHANNEL_LABELS.get(value.get("channel", "webhook"), "通知渠道"))
    note = value.get("note", "")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 or any(char in name for char in "\r\n\x00"):
        raise ValueError("通知渠道名称必须为 1–80 个字符")
    if not isinstance(note, str) or len(note) > 500 or "\x00" in note:
        raise ValueError("通知渠道备注最多为 500 个字符")
    return {"id": identifier, "name": name.strip(), "note": note.strip()}


def validate_channel(value):
    if not isinstance(value, dict):
        raise ValueError("通知渠道配置必须为对象")
    config = validate_notification_config(value)
    if config["enabled"] and not config["url"]:
        raise ValueError("启用客户通知前，请填写该渠道的 HTTPS 地址")
    return {**_channel_identity(value), **config}


def load_notification_channels(directory):
    """Migrate an old single configuration in memory without losing secrets."""
    path = Path(directory) / "notifications.json"
    if not path.exists():
        path = Path(directory) / "webhook.json"
    if not path.exists():
        return []
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError
        if "channels" in value:
            channels = value["channels"]
            if not isinstance(channels, list) or len(channels) > 50:
                raise ValueError
        else:
            legacy = validate_notification_config(value)
            channels = [{**legacy, "id": "legacy", "name": CHANNEL_LABELS[legacy["channel"]] + "通知", "note": ""}]
        output = [validate_channel(channel) for channel in channels]
        if len({item["id"] for item in output}) != len(output):
            raise ValueError
        return output
    except (ValueError, OSError, UnicodeError, TypeError):
        raise ValueError("客户通知渠道配置无效，请在客户通知渠道页面重新保存") from None


def upsert_notification_channel(channels, incoming):
    if not isinstance(incoming, dict):
        raise ValueError("通知渠道配置必须为对象")
    identifier = incoming.get("id")
    current = next((channel for channel in channels if channel["id"] == identifier), None) if identifier else None
    if identifier and current is None:
        raise ValueError("通知渠道不存在，请刷新列表")
    if current is None:
        if len(channels) >= 50:
            raise ValueError("最多可配置 50 个通知渠道")
        current = {**DEFAULTS, "id": uuid.uuid4().hex,
                   "name": CHANNEL_LABELS.get(incoming.get("channel", "webhook"), "通知渠道"), "note": ""}
    merged = merge_notification_config(current, incoming)
    identity = _channel_identity({**current, **{key: incoming[key] for key in ("name", "note") if key in incoming}})
    updated = {**merged, **identity}
    output = [updated if channel["id"] == updated["id"] else dict(channel) for channel in channels]
    if not any(channel["id"] == updated["id"] for channel in channels):
        output.append(updated)
    return output, updated


def save_notification_channels(directory, channels):
    validated = [validate_channel(channel) for channel in channels]
    if len(validated) > 50 or len({channel["id"] for channel in validated}) != len(validated):
        raise ValueError("通知渠道列表无效")
    save_notification_config(directory, {"version": COLLECTION_VERSION, "channels": validated})


def load_notification_config(directory):
    """Prefer the platform configuration; read the legacy file only if absent."""
    path = Path(directory) / "notifications.json"
    if not path.exists():
        path = Path(directory) / "webhook.json"
    if not path.exists():
        return dict(DEFAULTS)
    try:
        value = validate_notification_config(json.loads(path.read_text(encoding="utf-8")))
        if value["enabled"] and not value["url"]:
            raise ValueError
        return value
    except (ValueError, OSError, UnicodeError, TypeError):
        raise ValueError("客户通知渠道配置无效，请在客户通知渠道页面重新保存") from None


def public_notification_settings(config):
    """Do not return URL paths, query tokens or any credential values."""
    url = config.get("url", "")
    hint = ""
    if url:
        try:
            parsed = urlsplit(url)
            host = parsed.hostname or ""
            if ":" in host:
                host = "[" + host + "]"
            hint = "https://" + host + (":" + str(parsed.port) if parsed.port else "") + "/…"
        except ValueError:
            hint = "已保存地址"
    metadata = {key: config[key] for key in ("id", "name", "note") if key in config}
    if config.get('channel') == 'aliyun_cms':
        metadata.update({key: config[key] for key in ('cms_event_name', 'cms_group_id')})
        metadata.update({'has_' + key: bool(config.get(key)) for key in CMS_PRIVATE_FIELDS})
    mobiles = config.get('mention_mobiles', [])
    user_ids = config.get('mention_user_ids', [])
    mentions = {'mention_mode': config.get('mention_mode', 'none'),
                'has_mention_mobiles': bool(mobiles), 'has_mention_user_ids': bool(user_ids),
                'mention_mobile_count': len(mobiles), 'mention_user_id_count': len(user_ids),
                'mention_mobiles_hint': [_mention_hint(value, mobile=True) for value in mobiles],
                'mention_user_ids_hint': [_mention_hint(value) for value in user_ids],
                'mention_mobile_targets': [{"id": _mention_target_id(config, "mention_mobiles", value),
                                            "hint": _mention_hint(value, mobile=True)} for value in mobiles],
                'mention_user_id_targets': [{"id": _mention_target_id(config, "mention_user_ids", value),
                                             "hint": _mention_hint(value)} for value in user_ids]}
    ready = bool(url) and (config.get('channel') != 'aliyun_cms' or all(config.get(key) for key in CMS_PRIVATE_FIELDS))
    return {**metadata, **mentions, "enabled": config["enabled"], "channel": config["channel"],
            "timeout_seconds": config["timeout_seconds"], "has_url": ready,
            "url_hint": hint, **{"has_" + field: bool(config.get(field))
                                  for field in PRIVATE_FIELDS if field != "url"}}


def merge_notification_config(previous, incoming):
    """Blank fields preserve values; member additions append and removals use IDs."""
    if not isinstance(incoming, dict):
        raise ValueError("客户通知配置必须为对象")
    previous = dict(previous)
    channel = incoming.get("channel", previous["channel"])
    output = dict(previous)
    if channel != previous["channel"]:
        output.update({field: "" for field in PRIVATE_FIELDS})
        for field in (*CMS_PRIVATE_FIELDS, 'cms_event_name', 'cms_group_id'):
            output.pop(field, None)
        output.update(mention_mode='none', mention_mobiles=[], mention_user_ids=[])
    for field in ("enabled", "channel", "timeout_seconds"):
        if field in incoming:
            output[field] = incoming[field]
    for field in (*PRIVATE_FIELDS, *CMS_PRIVATE_FIELDS) if channel == 'aliyun_cms' else PRIVATE_FIELDS:
        clear = incoming.get("clear_" + field, False)
        if type(clear) is not bool:
            raise ValueError("清除通知配置的选项必须为布尔值")
        if field in incoming:
            value = incoming[field]
            if not isinstance(value, str) or len(value) > 8192 or any(char in value for char in "\r\n"):
                raise ValueError("客户通知地址或认证配置格式无效")
            if value.strip():
                output[field] = value.strip()
        if clear:
            output[field] = ""
    if channel == 'aliyun_cms':
        for field in ('cms_event_name', 'cms_group_id'):
            if field in incoming:
                output[field] = incoming[field]
    if 'mention_mode' in incoming:
        output['mention_mode'] = incoming['mention_mode']
    _remove_mention_targets(previous, incoming, output)
    for field in ('mention_mobiles', 'mention_user_ids'):
        clear = incoming.get('clear_' + field, False)
        if type(clear) is not bool:
            raise ValueError('清除通知成员的选项必须为布尔值')
        if field in incoming:
            output[field] = _append_mention_targets(output.get(field, []), incoming[field])
        if clear:
            output[field] = []
    output = validate_notification_config(output)
    if output["enabled"] and not output["url"]:
        raise ValueError("启用客户通知前，请填写该渠道的 HTTPS 地址")
    return output


def save_notification_config(directory, config):
    """Atomically replace the owner-only file, without a readable temp file."""
    directory = Path(directory)
    path = directory / "notifications.json"
    temporary = None
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(directory, 0o700)
        descriptor, temporary = tempfile.mkstemp(prefix=".notifications-", suffix=".tmp", dir=directory)
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(config, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except (OSError, ValueError, TypeError):
        raise ValueError("客户通知配置保存失败，原渠道设置保留，请重试") from None
    finally:
        if temporary:
            try:
                Path(temporary).unlink(missing_ok=True)
            except OSError:
                pass


def adapter_from_config(config, *, allow_disabled=False):
    value = validate_notification_config(config)
    if not value["url"] or (not value["enabled"] and not allow_disabled):
        return None
    if allow_disabled:
        value["enabled"] = True
    if value['channel'] == 'aliyun_cms':
        from .aliyun_cms import AliyunCmsNotificationAdapter
        return AliyunCmsNotificationAdapter(value)
    adapter_class = {"webhook": WebhookNotificationAdapter, "dingtalk": DingTalkNotificationAdapter,
                     "feishu": FeishuNotificationAdapter}[value["channel"]]
    return adapter_class(value)


def channel_test_payload():
    """A fixed synthetic notice, never a cached email or a customer alert."""
    notice = build_customer_notice({"id": "notification-test", "source": "test", "priority": None,
                                    "subject": "客户通知渠道测试", "category": "渠道测试", "status": "test"})
    notice["message"] = ("【PowerWatch 客户通知渠道测试】\n"
                         "这是一条渠道连通性测试消息，不是实际断电通知。\n"
                         "不包含任何邮箱邮件内容；请确认本渠道能正常接收消息。")
    notice["markdown_message"] = notice["message"]
    notice["title"] = "客户通知渠道测试"
    notice["type"] = "渠道测试"
    notice["test_only"] = True
    return {"id": "notification-test", "source": "test", "priority": None,
            "customer_notice": notice}


def public_test_receipt(receipt, channel):
    """Provider bodies or arbitrary adapter fields never enter the API response."""
    output = {"transport": channel, "customer_acknowledged": False}
    if isinstance(receipt, dict):
        if type(receipt.get("http_status")) is int and 200 <= receipt["http_status"] < 300:
            output["http_status"] = receipt["http_status"]
        if receipt.get("provider_accepted") is True:
            output["provider_accepted"] = True
    return output
