"""Conservative, evidence-backed details for power notices; never infer outage duration."""

import re
from datetime import datetime, timedelta, timezone


EVENT_TYPES = {"unplanned_curtailment", "power_outage", "unknown"}
CERTAINTIES = {"possible", "confirmed", "unknown"}
EXTENTS = {"potentially_all", "all", "partial", "unknown"}
OCCURRENCES = {"occurred", "expected", "unknown"}
ESTIMATED_FIELDS = ("start_time_estimated", "end_time_estimated", "duration_estimated",
                    "affected_racks_estimated", "affected_instances_estimated", "affected_cells_estimated")
MAX_MINUTES = 525600
EN_FIELD = (r"(?:(?:Maintenance|Power\s+(?:outage|event)|Outage)\s+)?Start\s+Time|"
            r"(?:Estimated|Expected)\s+(?:End|Restoration)\s+Time|End\s+Time|"
            r"(?:Maintenance|Estimated|Outage)\s+Duration|"
            r"Affected\s+(?:Region|Zone|Resources)|Impact\s+Scope")
MONTHS = {name.lower(): index for index, name in enumerate(
    ('January','February','March','April','May','June','July','August','September','October','November','December'),1)}
MONTHS.update({name[:3]: value for name, value in list(MONTHS.items())})
ZONE = re.compile(rf"(?<![a-z0-9_-])[a-z]+(?:-[a-z0-9]+)*\d-[a-z](?=$|[^a-z0-9_-]|(?:{EN_FIELD})\s*[:：])", re.I)
EXAMPLE_SUBJECT = re.compile(r"\b(?:sample|template|tutorial|exercise|fictitious|example\s+(?:email|notice)|for\s+testing|training\s+(?:material|example))\b|示例|模板|教程|演练|模拟邮件", re.I)
POWER_NEGATION = re.compile(r"\b(?:no\s+(?:power\s+)?(?:outage|interruption|disruption)|will\s+not\s+(?:lose\s+power|be\s+(?:shut\s+down|impacted))|not\s+affected)\b|不会断电|不会停电|无停电|不受影响", re.I)
SIMULATED_NOTICE = re.compile(
    r"(?:\[|【)(?:test|simulation|simulated|drill|exercise|测试|演练|模拟)(?:\]|】)|"
    r"\b(?:simulat(?:ed|ion)|(?:test|testing)\s+(?:notification|notice|alert|email)|"
    r"(?:notification|notice|alert|email)\s+(?:for\s+)?testing|(?:power|outage)\s+(?:drill|exercise))\b|"
    r"(?:模拟|测试|演练)(?:性)?(?:邮件|通知|预警|告警|事件|断电|停电|机房|限电)|"
    r"(?:机房|断电|停电)[^。\n]{0,8}(?:模拟|测试|演练)", re.I)
SIMULATED_SOURCE_BOUNDARY = re.compile(
    r"\b(?:tutorial|training\s+(?:materials?|examples?|lessons?|course|exercise)|handbook|manual|lesson|post[- ]?mortem|retrospective|"
    r"historical|past\s+(?:power\s+)?(?:incident|outage)|"
    r"previous\s+(?:power\s+)?(?:incident|outage)|example\s+(?:email|notice)|sample\s+(?:email|notice)|"
    r"template|how\s+to)\b|教程|培训|教材|示例|模板|历史|复盘", re.I)
SIMULATED_POWER_RISK = re.compile(
    r"\b(?:power\s+(?:supply\s+)?(?:issues?|problems?|outages?|failures?|loss|interruption|"
    r"disruption|shutdown|constraints?|events?|capacity\s+events?)|curtailment|load[- ]shedding|"
    r"de[- ]energiz\w*|lost\s+(?:facility\s+)?power)\b|"
    r"断电|停电|限电|削减供电|供电(?:故障|中断|异常)|电力(?:故障|中断|事件)", re.I)
SIMULATED_FACILITY = re.compile(
    r"\b(?:TPUs?|tensor\s+processing\s+units?|Google\s+Cloud|GCP|"
    r"data\s*cent(?:er|re)s?|datacent(?:er|re)s?|facilit(?:y|ies))\b|"
    r"机房|数据中心|谷歌云|谷歌.*(?:供电|电力)", re.I)

_OLD_NOTICE_BOUNDARY = re.compile(
    r"(?im)^[ \t]*(?:>+[ \t]*)?(?:[-_=]{2,}[ \t]*)?"
    r"(?:(?:for\s+reference[,：:\s]+)?(?:(?:forwarded|quoted)\s+)?"
    r"(?:old|previous|earlier|historical|past)\s+(?:incident|outage|notice|notification|message|email|update)\b|"
    r"(?:以下(?:为|是)[：:\s]*)?(?:旧|此前|之前|上次|历史)(?:事故|事件|停电|断电|通知|邮件|更新))[^\n]*$")
_EMAIL_QUOTE_BOUNDARY = re.compile(
    r"(?im)^[ \t]*(?:On\s+[^\n]{3,240}\bwrote\s*[:：]|"
    r"在[^\n]{3,240}(?:写道|寫道)\s*[:：]|"
    r"[-_=]{2,}[ \t]*(?:Original\s+Message|Forwarded\s+message|原始邮件|原邮件|转发邮件)[^\n]*|"
    r"Begin\s+forwarded\s+message\s*:)[ \t]*$")
_LATEST_CONTEXT = re.compile(r"\b(?:latest|current|updated|update)\b|最新|当前|本次|此次", re.I)
_CURRENT_FORWARD_CONTEXT = re.compile(
    r"\b(?:forward(?:ing|ed)?\s+[^\n]{0,100}(?:notice|notification)|"
    r"(?:see|review|read)\s+(?:the\s+)?(?:full|original|current|complete)\s+[^\n]{0,30}(?:notice|notification)|"
    r"(?:full|original|current|complete)\s+(?:notice|notification)\s+is\s+forwarded)\b|"
    r"(?:转发|轉發)[^\n]{0,30}(?:当前|本次|最新|原始|完整)[^\n]{0,15}(?:通知|邮件)|"
    r"(?:请|請)?(?:查看|参见|參見|阅读|閱讀)[^\n]{0,20}(?:原始|完整|当前|本次)(?:通知|邮件)", re.I)
_EVENT_FIELD_PATTERNS = (
    r"(?:\b(?:outage\s+)?start(?:\s+time)?\b|停电开始|开始时间)[\s\S]{0,80}\d",
    r"(?:\b(?:end\s+time|(?:expected\s+)?restoration\s+time|resolution\s+time)\b|恢复时间|结束时间)[\s\S]{0,80}(?:\d|unknown|TBD|未知|不确定)",
    r"(?:\b(?:outage\s+)?duration\b|持续|时长)[\s\S]{0,50}\d",
    r"(?:\b(?:affected|impacted)\b[^\n]{0,35}\b(?:racks?|instances?|cells?)\b|受影响[^\n]{0,20}(?:机柜|实例|cell))[\s\S]{0,40}\d",
    r"\b(?:within|in)\s+(?:the\s+)?(?:next\s+)?\d[^\n]{0,25}\bminutes?\b|\d+\s*分钟(?:内|后)",
)


def _explicit_notice_dates(text):
    """Only explicit calendar dates establish chronology; never infer today/year."""
    dates = set()
    for match in re.finditer(r"\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})\b|"
                             r"(20\d{2})年(\d{1,2})月(\d{1,2})日", text):
        values = match.groups()[:3] if match.group(1) else match.groups()[3:]
        try:
            dates.add(datetime(*(int(value) for value in values)).date())
        except ValueError:
            continue
    return dates


def current_notice_body(message):
    """Select a substantive current update without discarding a forwarded original.

    Explicit old references need a current event ahead of them. A forward or
    original-message separator does not prove that the original is old: it is
    trimmed only when both sides have explicit dates and the tail is older.
    Reply quotes can mark a substantive latest update, while same-date notices
    and introductions forwarding a complete original retain that original.
    """
    body = str(message.get("body", ""))
    subject = str(message.get("subject", ""))
    candidates = [(match.start(), True) for match in _OLD_NOTICE_BOUNDARY.finditer(body)]
    candidates += [(match.start(), False) for match in _EMAIL_QUOTE_BOUNDARY.finditer(body)]
    for position, explicitly_old in sorted(candidates):
        prefix = body[:position].strip()
        if not prefix:
            continue
        facts = sum(bool(re.search(pattern, prefix, re.I)) for pattern in _EVENT_FIELD_PATTERNS)
        latest = bool(_LATEST_CONTEXT.search(prefix))
        body_risk = _has_positive_simulated_risk(prefix) or bool(_asserted_match(
            r"\b(?:power|electricity|supply)\s+(?:has|have|is|are|was|were)\s+"
            r"(?:now\s+|been\s+|fully\s+|completely\s+){0,3}(?:lost|interrupted|restored|recovered)\b|"
            r"供电已(?:中断|恢复)|电力已恢复|供電已(?:中斷|恢復)|電力已恢復", prefix))
        subject_risk = bool(SIMULATED_POWER_RISK.search(subject))
        current = body_risk or (subject_risk and latest and facts)
        if not current:
            continue
        if explicitly_old:
            return prefix
        marker = body[position:body.find('\n', position) if '\n' in body[position:] else len(body)]
        prefix_dates = _explicit_notice_dates(prefix)
        tail_dates = _explicit_notice_dates(body[position:])
        older_tail = bool(prefix_dates and tail_dates and max(tail_dates) < min(prefix_dates))
        if older_tail:
            return prefix
        forwarded = bool(re.search(r"Forwarded\s+message|Original\s+Message|Begin\s+forwarded|原始邮件|原邮件|转发邮件", marker, re.I))
        if forwarded or (prefix_dates and tail_dates) or _CURRENT_FORWARD_CONTEXT.search(prefix):
            continue
        if facts >= 2 or (latest and facts):
            return prefix
    return body


def current_notice_message(message):
    """Keep identifiers and metadata while using the same evidence body everywhere."""
    return {**message, "body": current_notice_body(message)}


def is_simulated_power_notice(message):
    """Recognize an explicit power-notice exercise, without assigning priority.

    A test marker alone grants no notice status. Tutorials and historical
    analyses keep their existing source boundary even when marked [TEST].
    """
    subject = str(message.get("subject", ""))
    body = current_notice_body(message)
    text = subject + "\n" + body
    if SIMULATED_SOURCE_BOUNDARY.search(subject):
        return False
    if re.search(r"(?im)^\s*(?:this\s+(?:is|email\s+is)\s+(?:a\s+)?|本文(?:是|用于)?|本邮件(?:是|用于)?)"
                 r"(?:tutorial|training\s+(?:material|example|lesson|course|exercise)|historical\s+(?:analysis|report)|教程|培训|历史分析)|"
                 r"^\s*(?:please|kindly)\s+(?:review|read|study|consult)\s+(?:this|the|following|attached)\s+(?:following\s+|attached\s+)?"
                 r"(?:tutorial|training\s+(?:material|example|lesson)|sample|template|guide)\b|"
                 r"^\s*(?:请阅读|请查看|请学习|请参考)(?:以下|这个|此)?(?:教程|教材|培训材料|示例|模板)", body, re.I | re.M):
        return False
    if re.search(r"\bnot\s+(?:(?:actually|currently)\s+)?simulat(?:ing|e)\s+(?:an?\s+)?(?:power\s+)?outage\b|"
                 r"\b(?:only|just|solely|merely)\s+(?:verif(?:y|ying)|test(?:ing)?|check(?:ing)?|validat(?:e|ing))\s+"
                 r"(?:the\s+)?(?:API\s+|email\s+|mail\s+|Gmail\s+)?(?:connectivity|connection|delivery)\b|"
                 r"(?:并非|不是|不)(?:在|进行)?模拟(?:断电|停电)(?:通知|告警)?|"
                 r"(?:仅|只)(?:用于|是|在)?(?:验证|测试|检查)(?:API|接口|邮箱|邮件)?(?:连通性|连通|连接|送达)", text, re.I):
        return False
    return bool(SIMULATED_NOTICE.search(text) and SIMULATED_FACILITY.search(text)
                and _has_positive_simulated_risk(text))


def _without_simulation_disclaimer(text):
    """A 'no real outage' disclaimer is neither risk evidence nor a contradiction."""
    disclaimer = re.compile(
        r"\b(?:no\s+(?:actual|real|live|production)\s+(?:power\s+)?(?:outage|interruption|disruption)|"
        r"(?:not|won['’]?t|will\s+not)\s+(?:cause|trigger|result\s+in)\s+(?:an?\s+)?"
        r"(?:actual|real|live|production)\s+(?:power\s+)?(?:outage|interruption|disruption)|"
        r"(?:no\s+(?:actual|real|production)\s+(?:TPU\s+)?(?:workloads?|instances?|racks?)\s+(?:are|will\s+be)\s+affected)|"
        r"(?:(?:actual|real|production)\s+(?:TPU\s+)?(?:workloads?|instances?|racks?)\s+"
        r"(?:are|is|will\s+be)\s+not\s+(?:actually\s+)?(?:affected|impacted)))\b|"
        r"(?:不会|不)(?:造成|触发|发生)(?:实际|真实)(?:机房)?(?:断电|停电)|"
        r"(?:没有|无|并非|不是)(?:实际|真实)(?:机房)?(?:断电|停电)|"
        r"(?:仅|只)(?:为|是)(?:模拟|测试|演练)(?:演练|通知|邮件)?[,，\s]*"
        r"(?:不会断电|不会停电|不受影响)", re.I)
    return disclaimer.sub(" ", text)


def _has_positive_simulated_risk(text):
    text = _without_simulation_disclaimer(text)
    for match in SIMULATED_POWER_RISK.finditer(text):
        prefix = re.split(r"[.!?;。；\n]", text[:match.start()])[-1]
        suffix = re.split(r"[.!?;。；\n]", text[match.end():], maxsplit=1)[0]
        if re.search(r"\b(?:no|not|without|never)\s+(?:(?:a|an|any|actual|real|live|production|ongoing|expected|simulated|facility)\s+)*$|"
                     r"(?:没有|不存在|不会发生|无|并非|不是)(?:实际|真实|机房|任何)?$", prefix, re.I):
            continue
        if re.match(r"\s*(?:is|are|was|were|will|can)\s+(?:not|never)\b|\s*(?:不会发生|不存在|没有发生)", suffix, re.I):
            continue
        return True
    return False


def _review_source_text(message):
    """Ignore an exercise's explicit non-production disclaimer, not nearby facts."""
    text = _text(message)
    return _without_simulation_disclaimer(text) if is_simulated_power_notice(message) else text


def source_requires_review(message):
    """Only source contradictions/examples need a review flag, never absent facts.

    The flag records ambiguity; notification delivery remains automatic. A
    missing time, location, count or configured TAM address is not a gate.
    """
    simulated = is_simulated_power_notice(message)
    return bool((EXAMPLE_SUBJECT.search(str(message.get("subject", ""))) and not simulated) or
                POWER_NEGATION.search(_review_source_text(message)))


def empty_power_details():
    return {"event_type": "unknown", "certainty": "unknown", "start_time": None,
            "start_time_text": None, "start_window_minutes": None, "end_time": None,
            "end_time_text": None, "duration_minutes": None,
            "start_source_text": "", "end_source_text": "", "duration_source_text": "",
            "zones": [], "regions": [], "cells": [], "affected_locations": [], "affected_cells": None,
            "affected_racks": None, "affected_instances": None, "occurrence": "unknown",
            "scope_text": "", "impact_scope": "", "impact_scope_sections": [], "scope_extent": "unknown", "resolution_known": False,
            **{field: False for field in ESTIMATED_FIELDS}, "evidence": {}}


def _text(message):
    return str(message.get("subject", "")) + "\n" + current_notice_body(message)


def _non_notice(result):
    return result is not None and (result.get("is_notice") is False or result.get("category") == "非相关")


def _quote(match):
    return re.sub(r"\s+", " ", match.group(0)).strip()[:240]


def _iso(value):
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError("时间必须是带时区的 ISO8601 字符串")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("时间必须是带时区的 ISO8601 字符串") from None
    if parsed.tzinfo is None:
        raise ValueError("时间缺少明确时区")
    return parsed.isoformat()


def extract_power_details(message, result=None):
    details = empty_power_details()
    if _non_notice(result):
        return details
    text = _text(message)
    # Remove unresolved variables while preserving literal locations outside placeholders.
    cleaned = re.sub(r"<[^>]*>|\{[^}]*\}|\[(?:zone|cell|count|rack|instance)[^\]]*\]", " ", text, flags=re.I)
    evidence = details["evidence"]
    curtailment = re.search(r"\b(?:curtailment|load[- ]shedding|rolling\s+blackouts?|power\s+constraint|capacity\s+reduction)\b|限电|削减供电", cleaned, re.I)
    outage = re.search(r"\b(?:power\s+(?:outage|failure|loss|interruption|shutdown)|de[- ]energiz\w*)\b|断电|停电|供电故障|电力中断", cleaned, re.I)
    if curtailment:
        details["event_type"] = "unplanned_curtailment"
        evidence["event_type"] = _quote(curtailment)
    elif outage:
        details["event_type"] = "power_outage"
        evidence["event_type"] = _quote(outage)

    possible = re.search(r"\b(?:it\s+is\s+possible|possibly|possible|may|might|could|potentially)\b|可能|或许|疑似", cleaned, re.I)
    confirmed = _asserted_match(r"\b(?:power\s+(?:was|has\s+been|is)\s+(?:lost|interrupted)|confirmed|will\s+(?:be\s+(?:shed|shut\s+down)|lose\s+power)|all\s+[^.!?\n]{0,100}?are\s+affected)\b|已(?:断电|停电)|确认.*(?:停电|限电)|将(?:会)?(?:断电|停电)", cleaned)
    actual = _asserted_match(r"\b(?:power\s+(?:interruption|outage|failure)|outage)[^.!?\n]{0,160}?\balready\s+resulted\s+in\s+(?:the\s+)?shutdown\b|\b(?:racks?|instances?|systems?|resources?)\s+(?:have|has)\s+(?:already\s+)?lost\s+(?:facility\s+)?power\b|\b(?:facility\s+)?power\s+(?:was|has\s+been|is)\s+(?:lost|interrupted)\b|已(?:断电|停电)|供电已中断", cleaned)
    if actual:
        details["certainty"], details["occurrence"] = "confirmed", "occurred"
        evidence["certainty"] = evidence["occurrence"] = _quote(actual)
    elif possible:
        details["certainty"] = "possible"
        evidence["certainty"] = _quote(possible)
    elif confirmed:
        details["certainty"] = "confirmed"
        evidence["certainty"] = _quote(confirmed)
    if not actual:
        future = re.search(r"\b(?:will|may|might|could)\s+(?:be\s+(?:shed|shut\s+down)|lose\s+power)|将(?:会)?(?:断电|停电)", cleaned, re.I)
        if future:
            details["occurrence"] = "expected"
            evidence["occurrence"] = _quote(future)

    window = re.search(r"\b(?:within|over)\s+(?:the\s+)?next\s+(\d+)\s*(?:-|–|—|to)\s*(\d+)\s*(?:minutes?|mins?)\b", cleaned, re.I)
    if window:
        low, high = int(window.group(1)), int(window.group(2))
        if 0 <= low <= high <= MAX_MINUTES:
            details["start_window_minutes"] = {"min": low, "max": high}
            evidence["start_window_minutes"] = _quote(window)
    else:
        single = re.search(r"\b(within\s+(?:the\s+next\s+)?|in\s+)(\d+)\s*(?:minutes?|mins?)\b", cleaned, re.I)
        chinese = re.search(r"(\d+)\s*分钟(内|后)", cleaned)
        if single:
            minutes = int(single.group(2))
            if minutes <= MAX_MINUTES:
                details["start_window_minutes"] = {"min": 0 if single.group(1).lower().startswith("within") else minutes, "max": minutes}
                evidence["start_window_minutes"] = _quote(single)
        elif chinese:
            minutes = int(chinese.group(1))
            if minutes <= MAX_MINUTES:
                details["start_window_minutes"] = {"min": 0 if chinese.group(2) == "内" else minutes, "max": minutes}
                evidence["start_window_minutes"] = _quote(chinese)

    # The same field parsers validate deterministic extraction and model quotes.
    # Preserve multiline header/value spans instead of borrowing unrelated dates.
    segments = list(_source_segments(cleaned))
    for segment in segments:
        for key in ("start_time", "end_time"):
            parsed = _event_time(segment, key)
            if parsed is not None:
                local_key = key + "_text"
                selected = key if parsed.tzinfo is not None else local_key
                details[key] = parsed.isoformat() if parsed.tzinfo is not None else None
                details[local_key] = _format_local_time(parsed) if parsed.tzinfo is None else None
                flag = key + "_estimated"
                details[flag] = _estimated(segment)
                evidence.pop(key if selected == local_key else local_key, None)
                evidence[selected] = segment[:300]
                evidence.pop(flag, None)
                if details[flag]:
                    evidence[flag] = segment[:300]
        value = _grounded_duration(segment)
        if value is not None:
            details["duration_minutes"] = value
            details["duration_estimated"] = _estimated(segment)
            evidence["duration_minutes"] = segment[:300]
            if details["duration_estimated"]:
                evidence["duration_estimated"] = segment[:300]
        for key in ("affected_racks", "affected_instances", "affected_cells"):
            value = _grounded_quantity(segment, key)
            if value is not None:
                details[key] = value
                flag = key + "_estimated"
                details[flag] = _estimated(segment)
                evidence[key] = segment[:300]
                if details[flag]:
                    evidence[flag] = segment[:300]

    _extract_location_quantities(cleaned, details)

    zone_matches = list(ZONE.finditer(cleaned))
    zones = sorted(set(match.group(0).lower() for match in zone_matches))
    if zones:
        details["zones"] = zones[:30]
        first_zone, last_zone = zone_matches[0], zone_matches[-1]
        evidence["zones"] = cleaned[first_zone.start():last_zone.end()][:300] if last_zone.end() - first_zone.start() <= 300 else first_zone.group(0)
    for segment in segments:
        region = re.search(r"\bregions?\s*[:=]\s*([a-z]+(?:-[a-z0-9]+)*\d)(?![-a-z0-9])\b", segment, re.I)
        if region:
            details["regions"] = sorted(set(details["regions"] + [region.group(1).lower()]))[:30]
            evidence["regions"] = region.group(0)
    cells = []
    cell_matches = []
    for match in re.finditer(r"\bcells?\s*[:=]\s*([a-z0-9][a-z0-9_.-]{0,79})\b", cleaned, re.I):
        if not match.group(1).isdecimal() and match.group(1).lower() not in {"unknown", "unspecified", "tbd", "placeholder", "approximately", "about", "around", "estimated", "roughly", "approx"}:
            cells.append(match.group(1))
            cell_matches.append(match)
    if cells:
        details["cells"] = sorted(set(cells))[:30]
        evidence["cells"] = re.sub(r"\s+", " ", cleaned[cell_matches[0].start():cell_matches[-1].end()])[:240]

    # Forwarding can join a folded line's "workloads" with the next "in".
    # Accept only that bounded preposition, retaining the literal source quote.
    scope = re.search(r"\b(?:all\s+of\s+your\s+|all\s+your\s+|all\s+|some\s+|a\s+subset\s+of\s+)?capacity[\s-]+optimi[sz]ed\s+workloads?(?=\b|in\b)|\b(?:all|some|a\s+subset\s+of)\s+(?:your\s+)?(?:TPU\s+)?(?:workloads?|instances?|racks?)\b|全部[^。\n]{0,50}?(?:工作负载|实例|机柜)|部分[^。\n]{0,50}?(?:工作负载|实例|机柜)", cleaned, re.I)
    if scope:
        details["scope_text"] = _quote(scope)
        evidence["scope_text"] = details["scope_text"]
        all_scope = bool(re.search(r"\ball\b|全部", scope.group(0), re.I))
        partial = bool(re.search(r"\bsome\b|\bsubset\b|部分", scope.group(0), re.I))
        details["scope_extent"] = "potentially_all" if all_scope and possible else "all" if all_scope else "partial" if partial else "unknown"
        if all_scope or partial:
            if all_scope and possible and possible.start() < scope.start() and scope.end() - possible.start() <= 240:
                evidence["scope_extent"] = re.sub(r"\s+", " ", cleaned[possible.start():scope.end()])
            else:
                evidence["scope_extent"] = details["scope_text"]
    else:
        resources = re.search(
            r"(?:受影响资源|受影響資源|affected\s+resources)\s*[:：]\s*"
            r"([\s\S]{1,300}?)(?=(?:影响范围|影響範圍|impact\s+scope|affected\s+scope|"
            rf"影响区域|维护开始时间|预计结束时间|{EN_FIELD})\s*[:：]|"
            r"\n[ \t]*(?:regards\b|best\s+regards\b|thanks\b|此致|谢谢|[-_=]{3,})|$)", cleaned, re.I)
        if resources:
            details["scope_text"] = resources.group(1).strip()
            evidence["scope_text"] = _quote(resources)

    impact_scope = re.search(
        r"(?:影响范围|影響範圍|impact\s+scope|affected\s+scope)\s*[:：]\s*"
        r"([\s\S]{1,2000}?)(?=(?:维护开始时间|预计结束时间|维护总时长|影响区域|受影响资源|"
        rf"{EN_FIELD})\s*[:：]|"
        r"\n[ \t]*(?:regards\b|best\s+regards\b|thanks\b|此致|谢谢|[-_=]{3,})|$)", cleaned, re.I)
    if impact_scope:
        details["impact_scope"] = impact_scope.group(1).strip()
        evidence["impact_scope"] = impact_scope.group(0).strip()[:2100]

    unknown_resolution = re.search(r"\b(?:cannot|can['’]?t|unable\s+to)[^.!?]{0,180}?(?:resolution|restoration|end)\s+(?:time|estimate)|\b(?:resolution|restoration|end)\s+(?:time|estimate)\s+(?:is\s+)?(?:unknown|unavailable|not\s+known|TBD)|(?:恢复|结束)时间[^。\n]{0,80}(?:未知|不确定)|(?:无法|不能).*?(?:恢复|结束)时间", cleaned, re.I)
    if unknown_resolution:
        details["end_time"] = None
        details["end_time_text"] = None
        details["end_time_estimated"] = False
        evidence.pop("end_time", None)
        evidence.pop("end_time_text", None)
        evidence.pop("end_time_estimated", None)
        evidence["resolution_known"] = _quote(unknown_resolution)
    else:
        details["resolution_known"] = details["end_time"] is not None or details["end_time_text"] is not None
        if details["resolution_known"]:
            evidence["resolution_known"] = evidence.get("end_time", evidence.get("end_time_text"))
    return details


def _asserted_match(pattern, text):
    """Past/actual wording inside a conditional clause is not an actual event."""
    for match in re.finditer(pattern, text, re.I):
        prefix = re.split(r"[.!?;\n。]", text[:match.start()])[-1]
        if not re.search(r"\b(?:if|unless|when|once|suppose|assuming|possible|possibly|potentially)\b|如果|假如|若", prefix, re.I):
            return match
    return None


def _time_output_instruction(text):
    """An instruction to write a result field is not an event-time statement."""
    return bool(re.search(
        r"\b(?:set|output|return|write)\s+(?:the\s+)?(?:start|end)(?:_time(?:_text)?|\s+time)\b|"
        r"(?:设置|設置|输出|輸出|返回|设为|設為)[^。\n]{0,40}"
        r"(?:start_time|end_time|开始时间|结束时间|恢复时间)", text, re.I))


def _source_segments(text):
    """Yield literal sentence/field spans, retaining a folded header and value."""
    # MIME soft wrapping may split a date from its clock. Preserve meaning by
    # folding only whitespace immediately before a clock after a calendar date.
    text = re.sub(r"((?:20\d{2}|\d{1,2}日|20\d{2}[-/]\d{1,2}[-/]\d{1,2}))"
                  r"[ \t]*\r?\n[ \t]*(?=\d{1,2}:\d{2})", r"\1 ", text)
    lines = list(re.finditer(r"[^\n]+", text))
    index = 0
    while index < len(lines):
        line = lines[index]
        segment = line.group(0).strip()
        # Fold successive value/meridian lines, including a header attached to PM.
        while index + 1 < len(lines):
            following = lines[index + 1]
            value_line = segment.endswith((":", "：")) and re.match(
                r"\s*(?:\d|[A-Za-z]+\s+\d|estimated\b|approximately\b|about\b|around\b|预计|預計|估计|估計|大约|大約|约|約)", following.group(0), re.I)
            meridian_line = re.match(rf"\s*(?:AM|PM)(?=$|[^A-Za-z]|{EN_FIELD})", following.group(0), re.I)
            if not (value_line or meridian_line):
                break
            segment = text[line.start():following.end()].strip()
            index += 1
        # A forwarding renderer can remove line breaks between labeled fields.
        # Slice at their literal labels; never rewrite the evidence quotation.
        headers = [] if _time_output_instruction(segment) else list(re.finditer(
            rf"(?:{EN_FIELD})\s*[:：]|"
            r"(?:预计|預計|估计|估計)?(?:停电|断电|维护|检修)?"
            r"(?:开始时间|结束时间|恢复时间|总时长|持续时长|持续时间|时长|持续)"
            r"(?:\s*[（(][^（）()\n]{1,32}[）)])?\s*[:：]|"
            r"(?:未|不|没有|沒有)?(?:受影响|受影響|影响|影響)(?:区域|區域|范围|範圍|资源|資源|机柜|机櫃|实例|實例|单元|單元)\s*[:：]",
            segment, re.I))
        boundaries = [0] + [match.start() for match in headers[1:]] + [len(segment)]
        parts = (segment[start:stop] for start, stop in zip(boundaries, boundaries[1:]))
        for field in parts:
            for part in re.split(r";|(?<=[.!?])\s+(?=[A-Za-z])", field):
                if part.strip():
                    yield part.strip()
        index += 1


def _estimated(quote):
    return bool(re.search(r"\b(?:estimated?|approximately|approx\.?|about|around|expected)\b|预计|預計|估计|估計|约|約", quote, re.I))


LOCATION_COUNTS = ("affected_cells", "affected_racks", "affected_instances")
LOCATION_FIELDS = {"zone", *LOCATION_COUNTS, *(key + "_estimated" for key in LOCATION_COUNTS)}


def _quantities_in_block(block, *, estimated_context=False):
    values = {key: None for key in LOCATION_COUNTS}
    values.update({key + "_estimated": False for key in LOCATION_COUNTS})
    quotes = {}
    for segment in _source_segments(block):
        for key in LOCATION_COUNTS:
            value = _grounded_quantity(segment, key)
            if value is not None and values[key] is None:
                values[key] = value
                values[key + "_estimated"] = estimated_context or _estimated(segment)
                quotes[key] = segment[:300]
    return values, quotes


def _extract_location_quantities(text, details):
    """Keep zone quantities distinct from explicitly supplied overall totals."""
    headers = list(re.finditer(r"(?im)^\s*zone\s*[:=]\s*([a-z]+(?:-[a-z0-9]+)*\d-[a-z])\b[^\n]*", text))
    total_headers = list(re.finditer(r"(?im)^\s*(?:total(?:\s+estimated)?\s+(?:impact|affected\s+(?:capacity|resources?))|overall(?:\s+estimated)?\s+impact)\s*:\s*$", text))
    locations = []
    for index, header in enumerate(headers):
        stop = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        stop = min([stop] + [match.start() for match in total_headers if header.end() <= match.start() < stop])
        block = text[header.end():stop]
        values, quotes = _quantities_in_block(block)
        if any(values[key] is not None for key in LOCATION_COUNTS):
            locations.append({"zone": header.group(1).lower(), **values})
    details['affected_locations'] = locations[:30]
    if locations:
        # Keep a literal bounded quotation. Each record's values are validated
        # against its own full source block, never against another zone's data.
        details['evidence']['affected_locations'] = text[headers[0].start():headers[0].start() + 300].strip()
    if len(headers) <= 1:
        return
    # Individual zone counts are not overall counts. Do not repeat totals as
    # another zone, add them to per-zone values, or use the last zone as total.
    if total_headers:
        total = total_headers[-1]
        stop = min([len(text)] + [header.start() for header in headers if header.start() >= total.end()])
        total_values, total_quotes = _quantities_in_block(text[total.end():stop],
            estimated_context=_estimated(total.group(0)))
    else:
        total_values, total_quotes = {}, {}
    for key in LOCATION_COUNTS:
        details[key] = total_values.get(key)
        details[key + '_estimated'] = total_values.get(key + '_estimated', False)
        details['evidence'].pop(key, None)
        details['evidence'].pop(key + '_estimated', None)
        if key in total_quotes:
            details['evidence'][key] = total_quotes[key]
            if details[key + '_estimated']:
                details['evidence'][key + '_estimated'] = total_quotes[key]


def _format_local_time(parsed):
    return parsed.strftime("%Y-%m-%d %H:%M:%S" if parsed.second else "%Y-%m-%d %H:%M")


def _local_time(value):
    """Validate the separate display field without assigning a timezone."""
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?", value):
        raise ValueError("无时区时间必须是 YYYY-MM-DD HH:MM 字符串")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("无时区时间无效") from None
    return _format_local_time(parsed)


def _event_time(quote, key):
    """Validate one explicitly labeled date and clock; retain missing timezone."""
    if _time_output_instruction(quote) or re.search(r"\b(?:unknown|TBD|not\s+known)\b|未知|不确定", quote, re.I):
        return None
    # Normalize explicit English month dates only for independent time validation.
    # The evidence retained by the caller stays the original literal quotation.
    month_names = '|'.join(sorted(MONTHS, key=len, reverse=True))
    quote = re.sub(rf"\b({month_names})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\s*,?\s*(20\d{{2}})\b",
                   lambda m: f"{m[3]}-{MONTHS[m[1].lower()]:02d}-{int(m[2]):02d}", quote, flags=re.I)
    quote = re.sub(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({month_names})\.?\s*,?\s*(20\d{{2}})\b",
                   lambda m: f"{m[3]}-{MONTHS[m[2].lower()]:02d}-{int(m[1]):02d}", quote, flags=re.I)
    clock = list(re.finditer(r"(?<![\d+-])([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?(?!\d)(?:\s*(AM|PM)(?![A-Za-z]))?", quote, re.I))
    dates = list(re.finditer(r"(?<!\d)(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)|"
                            r"(?<!\d)(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日", quote))
    if len(clock) != 1 or len(dates) != 1:
        return None  # A mixed start/end quotation cannot justify selecting either clock.
    between = quote[min(clock[0].end(), dates[0].end()):max(clock[0].start(), dates[0].start())]
    if re.search(r"[;.!?]", between) or ("\n" in between and between.strip().lower() not in ("", "at")):
        return None  # Don't attach a date from another header/sentence to this clock.
    starts = list(re.finditer(r"\b(?:start(?:ed|s|ing)?|begin(?:s|ning)?|began|onset)\b|开始", quote, re.I))
    ends = list(re.finditer(r"\b(?:end(?:ed|s|ing)?|resolution|resolved|restor(?:ed|ation|e)|recover(?:ed|y))\b|结束|恢复", quote, re.I))
    preceding = [(match.start(), "start_time") for match in starts if match.start() < clock[0].start()]
    preceding += [(match.start(), "end_time") for match in ends if match.start() < clock[0].start()]
    if not preceding or max(preceding)[1] != key:
        return None
    hour = int(clock[0].group(1))
    meridian = clock[0].group(4)
    if meridian:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if meridian.upper() == "PM" else 0)
    after = quote[clock[0].end():]
    zone_pattern = r"北京时间|北京時間|中国标准时间|中國標準時間|CEST|CET|JST|Z|(?:UTC|GMT)(?:[+-]\d{2}(?::?\d{2})?)?|[+-]\d{2}:?\d{2}"
    zone = re.match(r"\s*(?:[（(]\s*)?(" + zone_pattern + r")(?![A-Za-z0-9:+-])", after, re.I)
    if not zone:
        before = quote[:clock[0].start()]
        zone = re.search(r"(?<![A-Za-z0-9])(" + zone_pattern + r")\s*$", before, re.I)
    if not zone and dates[0].end() <= clock[0].start():
        # A timezone in the event's label is explicit too, e.g.
        # 维护开始时间（北京时间）：2026年10月16日 10:00 AM.
        label = quote[max(preceding)[0]:dates[0].start()]
        zone = re.search(r"(?:[（(]\s*)?(" + zone_pattern + r")(?:\s*[）)])?\s*[:：]?\s*$", label, re.I)
    offset = None
    if zone:
        zone_text = zone.group(1).upper()
        zone_text = re.sub(r"^(?:UTC|GMT)(?=[+-])", "", zone_text)
        named_offsets = {'CEST': 2, 'CET': 1, 'JST': 9,
                         '北京时间': 8, '北京時間': 8, '中国标准时间': 8, '中國標準時間': 8}
        offset = timezone(timedelta(hours=named_offsets[zone_text])) if zone_text in named_offsets else timezone.utc
        if zone_text.startswith(("+", "-")):
            digits = zone_text[1:].replace(":", "")
            hours, minutes = int(digits[:2]), int(digits[2:] or "0")
            if hours > 23 or minutes > 59:
                return None
            offset = timezone((1 if zone_text[0] == "+" else -1) * timedelta(hours=hours, minutes=minutes))
    elif (re.match(r"\s*(?:[+-]\d|[A-Z]{2,5}\b)", after) or
          re.search(r"\b(?:[A-Z]{2,5}|[A-Za-z]+/[A-Za-z_]+)\s*$", quote[:clock[0].start()]) or
          re.search(r"(?:时区|時區|timezone)\s*[:：=]\s*\S+|[（(]\s*[A-Z]{2,5}\s*[）)]", quote) or
          re.search(r"\b(?:UTC|GMT)(?:[+-]|\b)", quote, re.I) or
          re.search(r"\b(?:CST|CDT|PST|PDT|EST|EDT|MST|MDT|BST|IST|EET|EEST|AEST|AEDT|AKST|AKDT|HST)\b|"
                    r"(?:太平洋|东部|東部|中部|山地)(?:标准|標準|夏令)?(?:时间|時間)", quote, re.I)):
        # An unsupported or ambiguous supplied timezone (such as CST) is not
        # equivalent to an absent timezone; don't label it as unspecified.
        return None
    date_values = dates[0].groups()[:3] if dates[0].group(1) else dates[0].groups()[3:]
    try:
        return datetime(*map(int, date_values), hour,
                        int(clock[0].group(2)), int(clock[0].group(3) or 0), tzinfo=offset)
    except (ValueError, OverflowError):
        return None


def _grounded_time(quote, key):
    parsed = _event_time(quote, key)
    return parsed.isoformat() if parsed is not None and parsed.tzinfo is not None else None


def _grounded_time_text(quote, key):
    parsed = _event_time(quote, key.removesuffix("_text"))
    return _format_local_time(parsed) if parsed is not None and parsed.tzinfo is None else None


def _grounded_quantity(quote, key):
    noun = {"affected_racks": r"(?:TPU\s*)?(?:racks?|机柜|机櫃)",
            "affected_instances": r"(?:TPU\s*(?:VM\s*)?)?(?:instances?|VMs?|实例|實例)",
            "affected_cells": r"(?:TPU\s*)?(?:cells?|单元|單元)"}[key]
    approximation = r"(?:(?:approximately|about|around|estimated(?:\s+at)?)\s+)?"
    impact = r"affected|impacted|unavailable|shed|shut\s+down|受影响|断电"
    patterns = [
        rf"\b{approximation}(\d[\d,]*)\s+(?:{noun})\s+(?:(?:are|were|will\s+be|may\s+be|have\s+been)\s+)?(?:{impact})\b",
        rf"\b(?:affect(?:s|ed|ing)?|impact(?:s|ed|ing)?|shed|shut\s+down)\s+{approximation}(\d[\d,]*)\s+(?:{noun})\b",
        rf"\b(?:estimated\s+)?(?:affected|impacted)\s+(?:{noun})\s*[:=]\s*{approximation}(\d[\d,]*)\b",
        rf"\b{approximation}(\d[\d,]*)\s+(?:{noun})\s+(?:have|has)\s+(?:already\s+)?lost\s+(?:facility\s+)?power\b",
        rf"(?:影响|涉及)\s*(\d+)\s*(?:个|台)?(?:{noun})",
        rf"(?:受影响|受影響|影响|影響|涉及)\s*(?:的\s*)?(?:{noun})\s*(?:数量|數量|数|數)?\s*[:：=]\s*(?:约|約|预计|預計|大约|大約|估计|估計)?\s*(\d[\d,]*)\s*(?:个|個|台)?",
    ]
    values = {int(match.group(1).replace(",", "")) for pattern in patterns for match in re.finditer(pattern, quote, re.I)}
    if re.search(r"\bnot\s+(?:affected|impacted|unavailable)|\b(?:no|none)\s+(?:affected|impacted)?\s*(?:" + noun + r")\b|未受影响|不受影响|未受影響|不受影響", quote, re.I):
        return None
    return next(iter(values)) if len(values) == 1 and next(iter(values)) <= 1000000000 else None


def _grounded_duration(quote):
    # The source must express lasting/taking/duration, rather than a future start window.
    marker = re.search(r"\b(?:last(?:s|ing)?(?:\s+for)?|take(?:s)?|duration(?:\s+(?:is|of|will\s+be))?)\s*[:=]?\s*(?:estimated\s+|approximately\s+|about\s+|around\s+)?(\d+)\s*(hours?|hrs?|minutes?|mins?)\b|(?:持续(?:时间|时长)?|(?:总)?时长)\s*[:：]?\s*(?:预计|預計|估计|估計|大约|大約|约|約|为|為|是)*\s*(\d+)\s*(小时|小時|分钟|分鐘)", quote, re.I)
    if not marker or re.search(r"\b(?:unknown|TBD|not\s+(?:known|available))\b|未知|不确定", quote, re.I):
        return None
    prefix = re.split(r"[;\n.!?]", quote[:marker.start()])[-1]
    labeled_duration = re.match(r"^\s*(?:(?:estimated|maintenance|outage)\s+)?duration\s*[:=]", quote, re.I)
    if not labeled_duration and not re.search(r"\b(?:outages?|power\s+(?:issues?|interruption)|interruptions?|curtailment|impact)\b|持续|时长|停电", prefix + marker.group(0), re.I):
        return None
    number, unit = marker.group(1) or marker.group(3), marker.group(2) or marker.group(4)
    value = int(number) * (60 if unit.lower().startswith(("hour", "hr")) or unit in {"小时", "小時"} else 1)
    return value if value <= MAX_MINUTES else None


def _grounded_window(quote):
    match = re.search(r"\bbetween\s+(\d+)\s+and\s+(\d+)\s*(?:minutes?|mins?)\b", quote, re.I)
    if not match or not re.search(r"\b(?:start|begin|shed|next|from\s+now)\b", quote, re.I):
        return None
    low, high = map(int, match.groups())
    return {"min": low, "max": high} if 0 <= low <= high <= MAX_MINUTES else None


def _word_number(phrase):
    """Read an explicit English integer from zero through nine hundred ninety-nine."""
    small = {word: number for number, word in enumerate((
        'zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine',
        'ten', 'eleven', 'twelve', 'thirteen', 'fourteen', 'fifteen', 'sixteen',
        'seventeen', 'eighteen', 'nineteen'))}
    tens = dict(zip(('twenty', 'thirty', 'forty', 'fifty', 'sixty', 'seventy',
                     'eighty', 'ninety'), range(20, 100, 10)))
    words = phrase.lower().replace('-', ' ').split()
    if words in (['a'], ['an']):
        return 1
    total = 0
    if len(words) >= 2 and words[0] in small and 1 <= small[words[0]] <= 9 and words[1] == 'hundred':
        total, words = small[words[0]] * 100, words[2:]
        if words[:1] == ['and']:
            words = words[1:]
            if not words:
                return None
        if not words:
            return total
    if len(words) == 1 and words[0] in small:
        return total + small[words[0]]
    if len(words) == 1 and words[0] in tens:
        return total + tens[words[0]]
    if len(words) == 2 and words[0] in tens and words[1] in small and 1 <= small[words[1]] <= 9:
        return total + tens[words[0]] + small[words[1]]
    return None


def _grounded_word_duration(quote):
    """Independently check a model's duration against written number and unit."""
    match = re.search(
        r"\b(?:last(?:s|ed|ing)?(?:\s+for)?|take(?:s)?|duration(?:\s+(?:is|of|will\s+be))?)"
        r"\s*[:=]?\s*(?:approximately\s+|about\s+|around\s+)?"
        r"([a-z]+(?:[ -]+[a-z]+){0,4})\s+(hours?|hrs?|minutes?|mins?)\b", quote, re.I)
    if not match or re.search(r"\b(?:unknown|TBD|not\s+(?:known|available))\b|未知|不确定", quote, re.I):
        return None
    if not re.search(r"\b(?:outages?|interruptions?|curtailment|power|electricity|duration)\b", quote, re.I):
        return None
    number = _word_number(match.group(1))
    if number is None:
        return None
    value = number * (60 if match.group(2).lower().startswith(('hour', 'hr')) else 1)
    return value if value <= MAX_MINUTES else None


def _model_power_claim_supported(key, claim, context):
    """Check a cited sentence's polarity and power meaning, not its field syntax."""
    if re.search(r"\b(?:if|unless|when|once|suppose|assuming|hypothetical|tutorial|historical|previously|example)\b|"
                 r"\b(?:old|past|previous)\s+(?:power\s+)?(?:outage|incident|event)\b|"
                 r"如果|假如|若|历史事故|旧事故|上次事故", context, re.I):
        return False
    if re.search(r"\b(?:no|not|never)\s+(?:(?:actual|real|facility|utility|mains)\s+)*"
                 r"(?:power\s+(?:outage|loss|interruption)|outage|blackout)\b|"
                 r"\b(?:no|neither|none\s+of|not\s+(?:one|any|a\s+single))\b[^.!?\n]{0,80}"
                 r"\b(?:lost|lose|losing|without)\s+(?:(?:facility|utility|mains)\s+)?(?:power|electricity)\b|"
                 r"\b(?:not|never)\s+(?:yet\s+|actually\s+|already\s+|currently\s+|ever\s+)?"
                 r"(?:lost|lose|losing|suffer(?:ed|ing)?|experienc(?:e|ed|ing))\b|"
                 r"\bwithout\s+(?:any\s+)?(?:power\s+)?(?:outage|interruption|loss)\b|"
                 r"(?:不会|没有|并未|未曾|无)(?:发生|出现)?(?:断电|停电|掉电|失电|电力中断)", context, re.I):
        return False
    risk = bool(re.search(r"\b(?:power|electricity|electrical|blackouts?|curtailment|load[- ]shedding)\b|"
                          r"断电|停电|掉电|失电|限电|供电|电力", context, re.I))
    if not risk:
        return False
    loss = bool(re.search(
        r"\b(?:lost|losing)\s+(?:(?:facility|mains|utility)\s+)?(?:power|electricity|electrical\s+supply)\b|"
        r"\b(?:power|electricity|electrical\s+supply)\s+(?:has\s+been\s+|is\s+|was\s+)?"
        r"(?:lost|cut|interrupted|disrupted|out|off|gone|down)\b|"
        r"\b(?:experienc(?:e|ed|ing)|suffer(?:ed|ing)?)\s+(?:an?\s+)?(?:power\s+)?(?:outage|blackout)\b|"
        r"\b(?:are|is|remain(?:s)?)\s+(?:still\s+)?without\s+(?:power|electricity)\b|"
        r"已(?:断电|停电|失电|掉电)|供电(?:已经|已|目前)中断", context, re.I))
    possible = bool(re.search(r"\b(?:may|might|could|possibly|possible|potentially)\b|可能|疑似|或许", context, re.I))
    future_loss = bool(re.search(r"\b(?:will|shall|may|might|could|expected\s+to)\b[^.!?\n]{0,100}"
                                 r"\b(?:lose\s+(?:power|electricity)|(?:be\s+)?shed|power\s+(?:outage|interruption))\b|"
                                 r"(?:将|预计|可能)[^。\n]{0,30}(?:断电|停电|掉电|限电)", context, re.I))
    # 'may have lost power' remains possible; an independent explicit past loss
    # is required before accepting occurred/confirmed from the model.
    conditional_loss = bool(re.search(r"\b(?:may|might|could|would)\b[^.!?\n]{0,60}"
                                      r"\b(?:lost|losing|outage|blackout)\b", context, re.I))
    actual = loss and not conditional_loss
    if key == 'event_type':
        return ((claim == 'power_outage' and (loss or future_loss or bool(re.search(r"\b(?:power\s+(?:outage|failure|interruption)|blackouts?)\b|断电|停电", context, re.I)))) or
                (claim == 'unplanned_curtailment' and bool(re.search(r"\b(?:curtailment|load[- ]shedding|shed|shedding)\b|限电|削减供电", context, re.I))))
    if key == 'certainty':
        return (claim == 'confirmed' and (actual or (future_loss and not possible))) or (claim == 'possible' and possible)
    if key == 'occurrence':
        return (claim == 'occurred' and actual) or (claim == 'expected' and future_loss)
    return False


def normalize_power_details(value, message, result=None):
    """Validate model fields, then accept only claims backed by literal source evidence."""
    deterministic = extract_power_details(message, result)
    if value is None:
        return deterministic
    if not isinstance(value, dict) or any(key not in deterministic for key in value):
        raise ValueError("电力详情字段无效")
    evidence = value.get("evidence", {})
    if not isinstance(evidence, dict) or any(key not in deterministic or key == "evidence" or not isinstance(quote, str) or len(quote) > (2100 if key == "impact_scope" else 300) for key, quote in evidence.items()):
        raise ValueError("电力详情依据无效")
    for key, allowed in (("event_type", EVENT_TYPES), ("certainty", CERTAINTIES), ("scope_extent", EXTENTS), ("occurrence", OCCURRENCES)):
        if key in value and (not isinstance(value[key], str) or value[key] not in allowed):
            raise ValueError("电力详情枚举无效")
    for key in ("start_time", "end_time"):
        if value.get(key) is not None:
            _iso(value[key])
    for key in ("start_time_text", "end_time_text"):
        if value.get(key) is not None:
            _local_time(value[key])
    window = value.get("start_window_minutes")
    if window is not None and (not isinstance(window, dict) or set(window) != {"min", "max"} or
                               any(type(window[key]) is not int for key in ("min", "max")) or not 0 <= window["min"] <= window["max"] <= MAX_MINUTES):
        raise ValueError("电力事件开始窗口无效")
    for key in ("duration_minutes", "affected_racks", "affected_instances", "affected_cells"):
        number = value.get(key)
        if number is not None and (type(number) is not int or not 0 <= number <= (MAX_MINUTES if key == "duration_minutes" else 1000000000)):
            raise ValueError("电力详情数量或时长无效")
    for key in ("zones", "cells", "regions"):
        if key in value and (not isinstance(value[key], list) or len(value[key]) > 30 or
                             any(not isinstance(item, str) or not 1 <= len(item) <= 80 for item in value[key])):
            raise ValueError("电力详情地点无效")
    locations = value.get('affected_locations', [])
    if not isinstance(locations, list) or len(locations) > 30:
        raise ValueError("分区域电力详情无效")
    for location in locations:
        if not isinstance(location, dict) or set(location) - LOCATION_FIELDS or not isinstance(location.get('zone'), str) or not ZONE.fullmatch(location['zone']):
            raise ValueError("分区域电力详情无效")
        for key in LOCATION_COUNTS:
            number = location.get(key)
            if number is not None and (type(number) is not int or not 0 <= number <= 1000000000):
                raise ValueError("分区域电力数量无效")
            if key + '_estimated' in location and type(location[key + '_estimated']) is not bool:
                raise ValueError("分区域电力预计标记无效")
    if "impact_scope" in value and (not isinstance(value["impact_scope"], str) or len(value["impact_scope"]) > 2000):
        raise ValueError("影响范围字段无效")
    if "scope_text" in value and (not isinstance(value["scope_text"], str) or len(value["scope_text"]) > 300):
        raise ValueError("电力详情范围无效")
    if "resolution_known" in value and type(value["resolution_known"]) is not bool:
        raise ValueError("电力详情恢复状态无效")
    for key in ESTIMATED_FIELDS:
        if key in value and type(value[key]) is not bool:
            raise ValueError("电力详情预计标记无效")
    if _non_notice(result):
        return empty_power_details()
    source = _text(message)
    text = re.sub(r"\s+", " ", source).lower()
    source_segments = list(_source_segments(source))

    def literal_contexts(quote):
        normalized = re.sub(r"\s+", " ", quote).lower().strip()
        if not normalized or normalized not in text or re.search(r"<|>|\{[^}]*\}", quote):
            return []
        # Inspect the surrounding source sentence too: a cropped quote cannot
        # turn 'If the facility lost power' into an asserted actual outage.
        cited_segments = [re.sub(r"\s+", " ", segment).lower()
                          for segment in _source_segments(quote)]
        return [segment for segment in source_segments
                if any(cited in re.sub(r"\s+", " ", segment).lower() for cited in cited_segments)]

    for key in ('event_type', 'certainty', 'occurrence'):
        claim, quote = value.get(key), evidence.get(key, '')
        if deterministic[key] != 'unknown' or not claim or claim == 'unknown':
            continue
        if any(_model_power_claim_supported(key, claim, context) for context in literal_contexts(quote)):
            deterministic[key] = claim
            deterministic['evidence'][key] = quote
    # Accept model time corrections only when independently parsed source evidence
    # agrees; a partial rule result must not lock out a complete model value.
    for key in ("start_time", "end_time", "start_time_text", "end_time_text", "start_window_minutes", "duration_minutes", "affected_racks", "affected_instances", "affected_cells"):
        if key in LOCATION_COUNTS and len(deterministic['affected_locations']) > 1 and deterministic[key] is None:
            continue  # A valid single-zone quotation does not establish an overall total.
        quote = evidence.get(key, "")
        normalized_quote = re.sub(r"\s+", " ", quote).lower().strip()
        is_time = key in ("start_time", "end_time", "start_time_text", "end_time_text")
        if (deterministic[key] is not None and not is_time) or value.get(key) is None or not normalized_quote or normalized_quote not in text:
            continue
        if re.search(r"<|>|\{[^}]*\}", quote):
            continue
        if key in ("start_time", "end_time", "start_time_text", "end_time_text"):
            base_key = key.removesuffix("_text")
            counterpart = base_key if key.endswith("_text") else base_key + "_text"
            if deterministic[counterpart] is not None:
                continue
            if base_key == "end_time" and deterministic["evidence"].get("resolution_known") and not deterministic["resolution_known"]:
                continue
            supported = _grounded_time_text(quote, key) if key.endswith("_text") else _grounded_time(quote, key)
            claimed = _local_time(value[key]) if key.endswith("_text") else _iso(value[key])
        elif key in ("affected_racks", "affected_instances", "affected_cells"):
            supported, claimed = _grounded_quantity(quote, key), value[key]
        elif key == "duration_minutes":
            candidates = {_grounded_duration(segment) for segment in _source_segments(quote)}
            candidates.update(_grounded_word_duration(segment) for segment in _source_segments(quote)
                              if literal_contexts(segment) and not any(re.search(
                                  r"\b(?:if|unless|hypothetical|not\s+(?:last|take))\b|如果|假如", context, re.I)
                                  for context in literal_contexts(segment)))
            candidates.discard(None)
            supported, claimed = (next(iter(candidates)) if len(candidates) == 1 else None), value[key]
        else:
            supported, claimed = _grounded_window(quote), value[key]
        if supported is not None and supported == claimed:
            deterministic[key] = supported
            deterministic["evidence"][key] = quote
            flag = "duration_estimated" if key == "duration_minutes" else key.removesuffix("_text") + "_estimated"
            if flag in ESTIMATED_FIELDS:
                deterministic[flag] = _estimated(quote)
                if deterministic[flag]:
                    deterministic["evidence"][flag] = quote
            if key in ("end_time", "end_time_text"):
                deterministic["resolution_known"] = True
                deterministic["evidence"]["resolution_known"] = quote
    for key in ('start_source_text', 'end_source_text', 'duration_source_text'):
        claim, quote = value.get(key) or '', evidence.get(key, '')
        if not isinstance(claim, str) or len(claim) > 300:
            raise ValueError('原文时间表达无效')
        normalize = lambda text: re.sub(r"\s+", " ", text).strip().casefold()
        if (claim and normalize(claim) in normalize(quote) and normalize(quote) in text
                and not _time_output_instruction(quote)
                and not re.search(r"\b(?:if|hypothetical|example|previous|historical)\b|假如|如果|旧事故", quote, re.I)):
            deterministic[key] = claim
            deterministic['evidence'][key] = quote
    for key in ("scope_text", "impact_scope", "cells", "zones", "regions"):
        quote = evidence.get(key, "")
        normalized_quote = re.sub(r"\s+", " ", quote).lower().strip()
        if not normalized_quote or normalized_quote not in text:
            continue
        if key in {"scope_text", "impact_scope"} and value.get(key) and re.sub(r"[\s•ꔷ●]+", "", value[key]).lower() in re.sub(r"[\s•ꔷ●]+", "", normalized_quote):
            # Prefer a complete grounded model span; never replace a fuller rule
            # value with a clipped subset from the model.
            old = re.sub(r"[\s•ꔷ●]+", "", deterministic[key]).lower()
            new = re.sub(r"[\s•ꔷ●]+", "", value[key]).lower()
            if old and old not in new:
                continue
            deterministic[key] = value[key]
            deterministic["evidence"][key] = quote
        elif key == "cells" and value.get(key) and not re.search(r"<|>|\b(?:unknown|zone\(s\)|cell\(s\))\b", quote, re.I):
            cells = [item for item in value[key] if re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,79}", item, re.I)
                     and not item.isdecimal()
                     and item.lower() not in {"unknown", "unspecified", "tbd", "placeholder", "will", "be", "all", "approximately", "about", "around", "estimated", "roughly", "approx"}
                     and re.search(r"(?<![a-z0-9_.-])" + re.escape(item) + r"(?![a-z0-9_-])", normalized_quote, re.I)
                     and re.search(r"\bcells?\s*[:=]", quote, re.I)]
            deterministic[key] = sorted(set(deterministic[key] + cells))
            if cells:
                deterministic["evidence"][key] = quote
        elif key == "zones" and not deterministic[key] and value.get(key) and not re.search(r"<|>|\{[^}]*\}|\b(?:unknown|TBD)\b", quote, re.I):
            if re.search(r"\bzones?\s*[:=]", quote, re.I):
                zones = [item for item in value[key] if re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,79}", item, re.I)
                         and re.search(r"(?<![a-z0-9_.-])" + re.escape(item) + r"(?![a-z0-9_-])", normalized_quote, re.I)]
                if zones:
                    deterministic[key] = sorted(set(item.lower() for item in zones))
                    deterministic["evidence"][key] = quote
        elif key == "regions" and not deterministic[key] and value.get(key):
            if re.search(r"\bregions?\s*[:=]", quote, re.I) and not re.search(r"<|>|\{[^}]*\}", quote):
                regions = [item for item in value[key] if re.fullmatch(r"[a-z]+(?:-[a-z0-9]+)*\d", item, re.I)
                           and re.search(r"(?<![a-z0-9-])" + re.escape(item) + r"(?![a-z0-9-])", normalized_quote, re.I)]
                if regions:
                    deterministic[key] = sorted(set(item.lower() for item in regions))
                    deterministic["evidence"][key] = quote
    from .notice_layout import grounded_scope_sections
    deterministic['impact_scope_sections'] = grounded_scope_sections(value.get('impact_scope_sections'), deterministic['impact_scope'])
    return deterministic
