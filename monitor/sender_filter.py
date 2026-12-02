"""Exact single-From mailbox filtering, independent of subject and body."""

import re
from email import policy
from email.errors import HeaderParseError
from email.parser import HeaderParser


SENDER_SKIP_REASON = "发件人未列入监控白名单，按规则跳过告警和模型识别"
_LOCAL = r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+"
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_EMAIL = re.compile(rf"{_LOCAL}@{_LABEL}(?:\.{_LABEL})+")


def _canonical_email(value):
    if not isinstance(value, str):
        return None
    address = value.strip()
    if len(address) > 254 or not _EMAIL.fullmatch(address):
        return None
    local = address.split("@", 1)[0]
    if len(local) > 64 or local.startswith(".") or local.endswith(".") or ".." in local:
        return None
    return address.lower()


def normalize_allowed_senders(value):
    """Validate plain addresses; display names and address lists are not entries."""
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError("发件人白名单必须是邮箱列表（最多 100 个）")
    addresses = [_canonical_email(item) for item in value]
    if any(item is None for item in addresses):
        raise ValueError("请输入完整有效的发件人白名单邮箱地址")
    return sorted(set(addresses))


def sender_address(value):
    """Return one valid From address; reject ambiguous or malformed headers."""
    if not isinstance(value, str) or not value.strip() or len(value) > 2048:
        return None
    if any((ord(char) < 32 and char != "\t") or ord(char) == 127 for char in value):
        return None
    value = value.strip()
    if value.startswith((",", ";")) or value.endswith((",", ";")):
        return None
    try:
        header = HeaderParser(policy=policy.default).parsestr("From: " + value + "\n\n")["From"]
        if not header or header.defects or len(header.addresses) != 1:
            return None
        if any(group.display_name is not None for group in header.groups):
            return None
        return _canonical_email(header.addresses[0].addr_spec)
    except (HeaderParseError, IndexError, TypeError, ValueError):
        return None


def sender_skip_reason(message, config):
    """An enabled allowlist takes precedence over all content classifiers.

    Match the actual From mailbox, never a display name, quoted sender or
    body. Disabled filtering preserves the existing monitoring behavior.
    """
    if not isinstance(config, dict) or config.get("sender_filter_enabled") is not True:
        return None
    try:
        allowed = normalize_allowed_senders(config.get("allowed_senders", []))
    except ValueError:
        return SENDER_SKIP_REASON
    address = sender_address(message.get("sender")) if isinstance(message, dict) else None
    return None if address is not None and address in allowed else SENDER_SKIP_REASON
