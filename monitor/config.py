import json
import os
import re
from pathlib import Path
from .sender_filter import normalize_allowed_senders

ROOT = Path(__file__).resolve().parent.parent
MAILBOX = os.environ.get("POWERWATCH_MAILBOX", "").strip().lower()
DEFAULTS = {"poll_seconds": 30, "lookback_days": 7, "sync_all_mail": True,
            "full_reconcile_hours": 0, "trusted_senders": [],
            "sender_filter_enabled": False, "allowed_senders": []}


def private_json(path, value):
    """Atomic, owner-only storage; never expose tokens in the web API."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def validate_config(value):
    output = dict(DEFAULTS)
    sync_all = value.get("sync_all_mail", True)
    if type(sync_all) is not bool:
        raise ValueError("全邮箱同步选项必须为布尔值")
    output["sync_all_mail"] = sync_all
    for key, low, high in [("poll_seconds", 10, 300), ("lookback_days", 1, 365), ("full_reconcile_hours", 0, 168)]:
        number = value.get(key, output[key])
        if type(number) is not int or not low <= number <= high:
            raise ValueError(f"{key} 必须为 {low}–{high} 的整数")
        output[key] = number
    senders = value.get("trusted_senders", [])
    if not isinstance(senders, list) or len(senders) > 100:
        raise ValueError("TAM 地址必须是邮箱列表（最多 100 个）")
    if any(not isinstance(x, str) or not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", x) for x in senders):
        raise ValueError("请输入完整的 TAM 发件邮箱地址")
    output["trusted_senders"] = sorted(set(x.lower() for x in senders))
    sender_filter = value.get("sender_filter_enabled", False)
    if type(sender_filter) is not bool:
        raise ValueError("发件人白名单开关必须为布尔值")
    output["sender_filter_enabled"] = sender_filter
    output["allowed_senders"] = normalize_allowed_senders(value.get("allowed_senders", []))
    if sender_filter and not output["allowed_senders"]:
        raise ValueError("开启发件人白名单时，请至少添加一个邮箱地址")
    return output


def load_config(directory):
    path = Path(directory) / "settings.json"
    if path.exists():
        return validate_config(json.loads(path.read_text(encoding="utf-8")))
    return validate_config({})
