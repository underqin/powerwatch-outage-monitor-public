"""Evidence-preserving customer notification schema and concise Markdown."""
import re
from datetime import datetime, timedelta, timezone
from .notice_layout import grounded_scope_sections

SCHEMA_VERSION = "powerwatch.customer-notice.v1"
P0_NOTICE_TITLE = "TPU机房非计划性断电预警"
DEFAULT_CUSTOMER_ZONE = "us-west8-a"


def _text(value, *, limit=2000):
    if not isinstance(value, (str, int, float)) or type(value) is bool:
        return None
    text = str(value).strip()
    return text[:limit] if limit is not None else text


def _known(value):
    text = _text(value)
    return text if text and text.lower() not in {"unknown", "null", "none", "n/a", "未知", "未提供", "不详", "待确认"} else None


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _iso_timestamp(value):
    text = _known(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        # Both machine-readable UTC and customer display time must fit datetime.
        # An invalid extreme date must not block later alerts in a feed batch.
        parsed.astimezone(timezone.utc)
        parsed.astimezone(timezone(timedelta(hours=8)))
    except (ValueError, OverflowError):
        return None
    return text


def _local_time_text(value):
    """Keep a validated source wall clock without inventing an offset."""
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?", value):
        return None
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return None
    return value


def _locations(value):
    if not isinstance(value, list):
        return []
    locations = []
    for item in value:
        location = _known(item)
        if not location or any(char in location for char in "<>[]{}") or location.lower() in {"region", "regions", "zone", "zones", "cell", "cells", "your-region", "region-name", "your-zone", "zone-name", "cell-name"}:
            continue
        if location not in locations:
            locations.append(location)
    return locations[:100]


def _affected_locations(value):
    """Keep per-zone facts separate from source-provided totals."""
    if not isinstance(value, list):
        return []
    locations = []
    seen = set()
    for item in value[:100]:
        if not isinstance(item, dict):
            continue
        zones = _locations([item.get("zone")])
        if not zones or zones[0] in seen:
            continue
        seen.add(zones[0])
        locations.append({
            "zone": zones[0],
            **{field: _count(item.get(field)) for field in ("affected_cells", "affected_racks", "affected_instances")},
            **{field: item.get(field) is True for field in (
                "affected_cells_estimated", "affected_racks_estimated", "affected_instances_estimated",
            )},
        })
    return locations


def normalize_power_details(value):
    """Accept explicit structured facts only; no inferred times or quantities."""
    details = value if isinstance(value, dict) else {}
    event_type = details.get("event_type")
    if not isinstance(event_type, str) or event_type not in {"unplanned_curtailment", "power_outage", "unknown"}:
        event_type = "unknown"
    certainty = details.get("certainty")
    if not isinstance(certainty, str) or certainty not in {"possible", "confirmed", "unknown"}:
        certainty = "unknown"
    extent = details.get("scope_extent")
    if not isinstance(extent, str) or extent not in {"potentially_all", "all", "partial", "unknown"}:
        extent = "unknown"
    occurrence = details.get("occurrence")
    if not isinstance(occurrence, str) or occurrence not in {"occurred", "expected", "unknown"}:
        occurrence = "unknown"
    window = details.get("start_window_minutes")
    if isinstance(window, dict):
        minimum, maximum = _count(window.get("min")), _count(window.get("max"))
        window = {"min": minimum, "max": maximum} if minimum is not None and maximum is not None and minimum <= maximum else None
    else:
        window = None
    evidence = details.get("evidence")
    evidence = {str(key)[:100]: _text(text, limit=500) for key, text in evidence.items()
                if isinstance(key, str) and isinstance(text, str) and text.strip()} if isinstance(evidence, dict) else {}
    return {
        "event_type": event_type, "certainty": certainty, "occurrence": occurrence,
        "start_time": _iso_timestamp(details.get("start_time")),
        "start_time_text": _local_time_text(details.get("start_time_text")),
        "start_window_minutes": window,
        "end_time": _iso_timestamp(details.get("end_time")),
        "end_time_text": _local_time_text(details.get("end_time_text")),
        "duration_minutes": _count(details.get("duration_minutes")),
        "regions": _locations(details.get("regions")),
        "zones": _locations(details.get("zones")),
        # A bare count such as "Affected TPU cells: 6" is never a cell ID.
        "cells": [cell for cell in _locations(details.get("cells")) if not cell.isdigit()],
        "affected_cells": _count(details.get("affected_cells")),
        "affected_racks": _count(details.get("affected_racks")),
        "affected_instances": _count(details.get("affected_instances")),
        "affected_locations": _affected_locations(details.get("affected_locations")),
        # Rendering must not shorten already extracted and validated facts.
        "scope_text": _text(details.get("scope_text"), limit=None) or "",
        **{key: _text(details.get(key), limit=None) or "" for key in ("start_source_text", "end_source_text", "duration_source_text")},
        "impact_scope": _text(details.get("impact_scope"), limit=None) or "",
        "impact_scope_sections": grounded_scope_sections(details.get("impact_scope_sections"), details.get("impact_scope")),
        "scope_extent": extent,
        "resolution_known": details.get("resolution_known") is True,
        **{field: details.get(field) is True for field in (
            "start_time_estimated", "end_time_estimated", "duration_estimated",
            "affected_racks_estimated", "affected_instances_estimated", "affected_cells_estimated",
        )},
        "evidence": evidence,
    }


def effective_locations(details, default_zone=DEFAULT_CUSTOMER_ZONE):
    """Project customer locations without changing the extracted source facts.

    A customer zone is used only when no region or zone is supplied. Explicit
    source locations always take precedence. Rack and instance counts are kept
    in the original extraction, but are outside this customer-facing contract.
    """
    facts = normalize_power_details(details)
    locations = [
        {"zone": row["zone"], "affected_cells": row["affected_cells"],
         "affected_cells_estimated": row["affected_cells_estimated"]}
        for row in facts["affected_locations"]
    ]
    zones = list(facts["zones"])
    for row in locations:
        if row["zone"] not in zones:
            zones.append(row["zone"])
    if not facts["regions"] and not zones:
        zones = _locations([default_zone])
    return {
        "regions": list(facts["regions"]), "zones": zones,
        "cells": list(facts["cells"]), "affected_locations": locations,
        "affected_cells": facts["affected_cells"],
        "affected_cells_estimated": facts["affected_cells_estimated"],
    }


def _markdown_text(value):
    """Keep source facts as text rather than allowing them to format a message."""
    value = re.sub(r"\s+", " ", str(value)).strip()
    return re.sub(r"([\\`*_\[\]()<>|~#])", r"\\\1", value)


def _markdown_field(label, value):
    """Preserve source paragraphs without guessing field names or ID types."""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) <= 1:
        return "**" + label + "：** " + _markdown_text(lines[0] if lines else "尚未提供")
    return "**" + label + "：**\n\n" + "\n\n".join(_markdown_text(line) for line in lines)


def _markdown_scope(details):
    groups = details['impact_scope_sections']
    if not groups:
        return _markdown_field('影响范围', details['impact_scope'] or '尚未提供')
    blocks = []
    for group in groups:
        if group['label']:
            blocks.append(_markdown_text(group['label']))
        # All named detail values share the same list indentation, including
        # single names/descriptions. This also fixes older stored groups whose
        # model selected paragraph style, without changing their facts.
        if group['label'] or group.get('style') == 'list':
            blocks.append('\n'.join('- ' + _markdown_text(item) for item in group['items']))
        else:
            blocks.extend(_markdown_text(item) for item in group['items'])
    return '**影响范围：**\n\n' + '\n\n'.join(blocks)


def _notice_time(value):
    """Use the customer date format without assigning an absent timezone."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    suffix = ""
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone(timedelta(hours=8)))
        suffix = "（北京时间）"
    clock = f"{parsed.hour % 12 or 12:02d}:{parsed.minute:02d} {'AM' if parsed.hour < 12 else 'PM'}"
    return f"{parsed.year}年{parsed.month}月{parsed.day}日 {clock}" + suffix


def _estimated_duration(minutes):
    """Keep estimates distinct from actual duration and use readable units."""
    hours, remainder = divmod(minutes, 60)
    if hours and remainder:
        return f"{hours}小时{remainder}分钟"
    return f"{hours}小时" if hours else f"{minutes}分钟"


def _resource_items(scope):
    """Separate source resource lines, including a folded TPU host list."""
    scope = re.sub(r"/\s*\n\s*(?=Slices\b)", "/ ", scope, flags=re.I)
    scope = re.sub(r"[•ꔷ●]", "\n", scope)
    scope = re.sub(r"(?<=[A-Za-z0-9/])\s*(?=(?:相关联的|关联的)\s*TPU\s*主机)", "\n", scope)
    items = []
    for part in re.split(r"[\r\n；;]+", scope):
        part = re.sub(r"^\s*(?:[-*]\s+|[•ꔷ●]\s*)", "", part).strip().rstrip("。")
        if part and items and items[-1].endswith("/"):
            items[-1] += " " + part
        elif part and part not in items:
            items.append(part)
    return items


def build_customer_notice(event, power_details=None):
    """Build a customer message without guessing absent times or resource counts.

    The five customer fields remain visible even in minimal notices. Relative
    start windows refer to the source notification, never the receipt time or
    outage duration. Missing facts do not require a manual confirmation step.
    """
    if not isinstance(event, dict):
        raise ValueError("事件必须为对象")
    details = normalize_power_details(power_details if power_details is not None else event.get("power_details"))
    impact = effective_locations(details)
    priority = event.get("priority")
    if priority not in (None, "P0"):
        raise ValueError("客户通知只支持 P0 非计划性断电")
    event_type = details["event_type"]
    planning = "unplanned" if event_type == "unplanned_curtailment" else "unknown"
    title = P0_NOTICE_TITLE if priority == "P0" else "通知渠道测试" if event.get("source") == "test" else "电力通知"
    notice = {
        "schema_version": SCHEMA_VERSION, "title": title, "type": title,
        "event_id": _text(event.get("id")), "source": _text(event.get("source")) or "gmail",
        "subject": _text(event.get("subject")) or "电力事件通知",
        "priority": priority, "category": _text(event.get("category")),
        "status": _text(event.get("status")) or "new", "needs_review": bool(event.get("needs_review")),
        "received_at": _iso_timestamp(event.get("received_at")),
        "detected_at": _iso_timestamp(event.get("detected_at")),
        "planning": planning, "power_details": details, "impact": impact,
        "evidence": {"reason": _text(event.get("reason")), "sender": _text(event.get("sender"))},
        "delivery": {"customer_acknowledged": False},
    }
    supplied = {
        "event_type": event_type != "unknown", "certainty": details["certainty"] != "unknown",
        "start_time_or_window": bool(details["start_time"] or details["start_time_text"] or details["start_window_minutes"] or details["start_source_text"]),
        "end_time": bool(details["end_time"] or details["end_time_text"] or details["end_source_text"]), "duration_minutes": details["duration_minutes"] is not None or bool(details["duration_source_text"]),
        "zones": bool(details["zones"] or details["affected_locations"]),
        "cells": bool(details["cells"]) or details["affected_cells"] is not None
                 or any(row["affected_cells"] is not None for row in details["affected_locations"]),
        "scope_text": bool(details["scope_text"]), "resolution_known": details["resolution_known"],
    }
    notice["missing_fields"] = [name for name, present in supplied.items() if not present]
    substantive = bool(details["regions"] or details["affected_locations"]) or any(supplied[name] for name in ("start_time_or_window", "end_time", "duration_minutes", "zones", "cells", "scope_text"))
    notice["information_completeness"] = "complete" if not notice["missing_fields"] else "partial" if substantive else "minimal"

    if details["start_time"]:
        start = _notice_time(details["start_time"])
        if details["start_time_estimated"]:
            start = "预计 " + start
    elif details["start_time_text"]:
        start = _notice_time(details["start_time_text"])
        if details["start_time_estimated"]:
            start = "预计 " + start
    elif details["start_window_minutes"]:
        window = details["start_window_minutes"]
        if window["min"] == window["max"]:
            period = f"原通知发出 {window['max']} 分钟后"
        elif window["min"] == 0:
            period = f"原通知发出后的 {window['max']} 分钟内"
        else:
            period = f"原通知发出后的 {window['min']}–{window['max']} 分钟内"
        start = period + "可能开始（以 Google 原通知时间为准；开始窗口，非持续时长）"
    else:
        start = details["start_source_text"] or "尚未提供"
    if details["end_time"]:
        end = _notice_time(details["end_time"])
    elif details["end_time_text"]:
        end = _notice_time(details["end_time_text"])
    else:
        end = details["end_source_text"] or "尚未提供，等待后续更新"
    if details["duration_minutes"] is not None:
        duration = ("预计" if details["duration_estimated"] else "") + _estimated_duration(details["duration_minutes"])
    else:
        duration = details["duration_source_text"] or "尚未提供"

    area = "、".join(dict.fromkeys(impact["regions"] + impact["zones"])) or "尚未提供"
    scope_parts = []
    if impact["cells"]:
        scope_parts.append("cell：" + "、".join(impact["cells"]))
    if impact["affected_cells"] is not None:
        prefix = "约" if impact["affected_cells_estimated"] else ""
        if len(impact["affected_locations"]) > 1:
            prefix = "总计" + prefix
        scope_parts.append(f"{prefix}{impact['affected_cells']} 个 TPU cell")
    elif len(impact["affected_locations"]) == 1:
        location = impact["affected_locations"][0]
        if location["affected_cells"] is not None:
            prefix = "约" if location["affected_cells_estimated"] else ""
            scope_parts.append(f"{prefix}{location['affected_cells']} 个 TPU cell")
    scope = details["scope_text"]
    capacity = bool(re.search(r"capacity[\s-]+optimi[sz]ed\s+workloads?", scope, re.I))
    target = "相关范围内的全部容量优化型工作负载" if capacity else "全部相关资源"
    if details["scope_extent"] == "potentially_all":
        scope_parts.append("可能影响" + target)
    elif details["scope_extent"] == "all":
        scope_parts.append(("可能影响" if details["certainty"] != "confirmed" else "影响") + target)
    resources = _resource_items(scope) if scope and details["scope_extent"] not in {"potentially_all", "all"} else []
    if scope_parts:
        resources.append("；".join(scope_parts))
    if not resources:
        resources.append("尚未提供")

    parts = [
        "### " + title,
        _markdown_field("维护开始时间", start),
        _markdown_field("预计结束时间", end),
        _markdown_field("维护总时长", duration),
        _markdown_field("影响区域", area),
        "**受影响资源：**\n\n" + "\n".join("- " + _markdown_text(item) for item in resources),
    ]
    parts.append(_markdown_scope(details))
    if len(impact["affected_locations"]) > 1:
        rows = []
        for location in impact["affected_locations"]:
            value = location["affected_cells"]
            prefix = "约" if location["affected_cells_estimated"] else ""
            count = f"：{prefix}{value} 个 TPU cell" if value is not None else ""
            rows.append("- **" + _markdown_text("zone：" + location["zone"]) + "**" + _markdown_text(count))
        parts.append("**分区影响明细：**\n" + "\n".join(rows))
    notice["message"] = "\n\n".join(parts)
    notice["markdown_message"] = notice["message"]
    return notice
