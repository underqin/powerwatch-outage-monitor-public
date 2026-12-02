"""Conservative model-cost filtering for clearly identified Google support cases."""

import re
from .sender_filter import sender_skip_reason


SUPPORT_SKIP_REASON = "Google Cloud Support 常规技术支持工单，未发现电力风险信号，按规则跳过模型识别"
MAX_CACHED_BODY = 24000

_GOOGLE_SUPPORT = re.compile(r"\bGoogle\s+Cloud(?:\s+Platform)?\s+Support\b", re.I)
_NUMBERED_SUPPORT_SUBJECT = re.compile(
    r"\bGoogle\s+Cloud(?:\s+Platform)?\s+Support\s*"
    r"(?:[-:#]\s*)?(?:(?:case\s*(?:number|id)?\s*)?[:#(\[]*\s*)?\d{5,20}\b", re.I)
_CASE_NUMBER = re.compile(
    r"\bcase\s*(?:(?:number|id)\s*)?[:#(\[\s-]*\d{5,20}\b", re.I)

# These are reasons to keep semantic inspection, not claims that an outage is
# happening. A negative/quoted/old reference still keeps the model path open.
_POWER_RISK = re.compile(
    r"\b(?:power|electricity|electrical|curtail\w*|shed|shedding|"
    r"de[- ]?energi[sz]\w*|blackouts?|brownouts?|outages?|mains|grid|"
    r"circuit[- ]breakers?|PDU|UPS|generators?)\b|"
    r"\butility\s+(?:power\s+)?(?:supply|failure|interruption)\b|"
    r"\bload[- ](?:shedding|reduction|curtailment)\b|"
    r"\bfeed\s+(?:feeding|serving)\s+[^.!?\n]{0,60}\b(?:TPU|accelerator)\s+"
    r"(?:racks?|cabinets?)\b[^.!?\n]{0,40}\btripped\b|"
    r"\b(?:TPU(?:\s+(?:racks?|cells?|hardware|infrastructure|devices?))?|"
    r"racks?|facilit(?:y|ies)|capacity[- ]optimized\s+workloads?|"
    r"data[- ]?cent(?:er|re)s?|datacent(?:er|re)s?)\b[^.!?\n]{0,120}"
    r"\b(?:(?:lose|lost)\s+(?:(?:facility|mains|utility)\s+)?(?:supply|energy)|"
    r"disconnect(?:ed|ion)?|drop(?:ped)?|powered\s+off|shut\s+down|shutdown|"
    r"de[- ]?energi[sz]\w*)\b|"
    r"断电|斷電|停电|停電|限电|限電|掉电|掉電|失电|失電|"
    r"电力|電力|供电|供電|电源|電源|电网|電網|削减供电|削減供電", re.I)


def model_skip_reason(message, rule_result=None, config=None):
    """Return a fixed reason only for a complete, risk-free Google support case.

    Enabled, explicitly allowed senders always retain semantic inspection,
    including support-looking mail. Their incident notifications can use a
    case reply subject and wording outside our cost-filter vocabulary.
    Unknown categories, missing bodies and potentially truncated cached bodies
    always retain model inspection. Sender identity alone never causes a skip;
    numbered Google Cloud Support subjects also work for forwarded replies.
    """
    if rule_result or not isinstance(message, dict) or message.get("body_complete") is False:
        return None
    if (isinstance(config, dict) and config.get("sender_filter_enabled") is True
            and sender_skip_reason(message, config) is None):
        return None
    body = message.get("body")
    if not isinstance(body, str) or not body.strip() or len(body) >= MAX_CACHED_BODY:
        return None
    subject = message.get("subject", "")
    sender = message.get("sender", "")
    if not isinstance(subject, str) or not isinstance(sender, str):
        return None
    text = subject + "\n" + body
    if _POWER_RISK.search(text):
        return None
    if _NUMBERED_SUPPORT_SUBJECT.search(subject):
        return SUPPORT_SKIP_REASON
    if _CASE_NUMBER.search(text) and _GOOGLE_SUPPORT.search(text + "\n" + sender):
        return SUPPORT_SKIP_REASON
    return None
