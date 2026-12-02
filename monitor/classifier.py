import json
import re
from email.utils import parseaddr
from .config import ROOT
from .power_notice import EXAMPLE_SUBJECT, current_notice_message, extract_power_details, is_simulated_power_notice, source_requires_review


_PRECAUTION = (
    r"\b(?:avoid|prevent|protect\s+against|in\s+case\s+of)\s+"
    r"(?:(?:an?|the|any|possible|potential|unexpected|emergency|unplanned)\s+){0,5}"
    r"(?:shutdown|shut\s+down|outage|interruption|disruption)\b|"
    r"(?:避免|防止|预防|以防)(?:可能|意外|紧急|突发|非计划)?(?:停机|关机|中断|停电|断电)"
)
def _current_power_impact(body):
    """An asserted current loss of supply cannot be hidden by a future plan."""
    body = re.sub(
        r"\bno\s+(?:TPU\s+)?(?:racks?|cells?|cabinets?|instances?|facility|facilities)\s+"
        r"(?:have|has)\s+(?:already\s+)?lost\s+"
        r"(?:(?:facility|utility|mains|site|electrical)\s+)?(?:power|electricity|supply)\b|"
        r"(?:机房|機房|机柜|機櫃|TPU)[^。\n]{0,15}(?:没有|未曾|并未|不会)(?:断电|斷電|停电|停電|掉电|掉電|失电|失電)",
        '', body, flags=re.I)
    return bool(re.search(
        r"\b(?:TPU\s+)?(?:racks?|cells?|cabinets?|instances?|facility|facilities)\s+"
        r"(?:(?:have|has|had)\s+)?(?:already\s+|now\s+)?"
        r"lost\s+(?:(?:facility|utility|mains|site|electrical)\s+)?(?:power|electricity|supply)\b|"
        r"\b(?:power|electricity|(?:facility|utility|mains|electrical)\s+(?:supply|feed))\s+"
        r"(?:(?:has|have|had)\s+(?:been\s+)?|(?:is|are|was|were)\s+)?"
        r"(?:already\s+|now\s+)?(?:lost|failed|interrupted|tripped)\b|"
        r"\b(?:facility|facilities|TPU\s+(?:racks?|cells?|cabinets?))\s+"
        r"(?:has\s+|have\s+)?(?:suffered|experienced)\s+(?:an?\s+)?"
        r"(?:power|electricity|electrical)\s+(?:outage|failure|loss|interruption)\b|"
        r"\b(?:power\s+(?:interruption|outage|failure)|outage)[^.!?\n]{0,100}"
        r"\balready\s+resulted\s+in\s+(?:the\s+)?shutdown\b|"
        r"\b(?:racks?|cells?|cabinets?|facility|facilities)\s+(?:are|is|remain(?:s)?)\s+"
        r"(?:still\s+|now\s+|currently\s+)?without\s+(?:(?:facility|utility|mains)\s+)?(?:power|supply)\b|"
        r"(?:供电|供電)(?:已经|已|现已|目前)(?:中断|中斷)|"
        r"(?:机房|機房|机柜|機櫃|TPU)[^。\n]{0,20}(?:已经|已|仍|目前|全部)(?:断电|斷電|停电|停電|掉电|掉電|失电|失電)",
        body, re.I))


def current_notice_resolved(message):
    """A future restoration promise is not evidence of completed recovery."""
    message = current_notice_message(message)
    subject = str(message.get('subject', ''))
    body = str(message.get('body', ''))
    unresolved = r"\b(?:not|never)\s+(?:yet\s+|fully\s+|completely\s+|been\s+|now\s+){0,3}(?:resolved|restored|recovered)\b|未恢复|尚未恢复|尚未解除|未解除"
    future = r"\b(?:will|would|should|may|might|could|expected|expect|estimate|until|once|when|soon)\b[^.!?\n]{0,100}\b(?:resolved|restored|recovered)\b|(?:预计|预期|将|待|直至|直到)[^。\n]{0,60}(?:恢复|解除)"
    recovery = r"\b(?:resolved|recovered|restored|cancelled|canceled|all[- ]clear)\b|已恢复|故障解除|已取消"
    # Recovery of a subset never closes the still-affected incident. Check
    # current residual impact before accepting a subject or one restored zone.
    partial = (
        r"\b(?:partial|partly|partially)\s+(?:power\s+|service\s+|capacity\s+)?(?:restoration|recovery|restored|recovered)\b|"
        r"\b(?:restored|recovered)\s+(?:only\s+)?(?:partly|partially)\b|"
        r"\b(?:power|supply|service|capacity)\b[^.!?\n]{0,80}\b(?:only|just)\s+(?:some|\d+)\b|"
        r"\b(?:still|remain(?:s)?|remaining|continue(?:s)?\s+to\s+be)\b[^.!?\n]{0,90}"
        r"\b(?:without\s+(?:(?:facility|mains|utility)\s+)?(?:power|supply|electricity)|"
        r"(?:no|lost)\s+(?:power|supply)|(?:unavailable|disconnected|de[- ]energiz\w*))\b|"
        r"\b(?:power|supply|outage|interruption)\b[^.!?\n]{0,70}\b(?:remains?\s+(?:disrupted|interrupted|ongoing)|is\s+ongoing|continues?)\b|"
        r"(?:仅|只|部分)(?:有|机柜|机房|区域|供电|电力|服务|容量|已经|已|的)*恢复|"
        r"(?:仍|依然|其余|剩余|部分)[^。\n]{0,60}(?:未恢复|尚未恢复|没有供电|无供电|失电|掉电|断电|停电)"
    )
    if re.search(unresolved + '|' + partial, subject + '\n' + body, re.I):
        return False
    residual_hardware = (
        r"\b(?:TPU(?:\s+(?:racks?|cells?|hardware|infrastructure))?|racks?|cells?|cabinets?|facilit(?:y|ies))\b"
        r"[^.!?\n]{0,90}\b(?:still|remain(?:s)?)\b[^.!?\n]{0,45}"
        r"\b(?:offline|powered\s+off|shut\s+down|shutdown)\b|"
        r"(?:TPU|机柜|機櫃|机房|機房|数据中心|資料中心)[^。\n]{0,60}(?:仍|依然)[^。\n]{0,20}(?:关机|關機|离线|離線)"
    )
    if (re.search(r"\b(?:power|electricity|electrical|mains|utility)\b|供电|供電|电力|電力|断电|斷電|停电|停電",
                  subject + '\n' + body, re.I) and re.search(residual_hardware, body, re.I)):
        return False
    if re.search(recovery, subject, re.I) and not re.search(unresolved + '|' + future, subject, re.I):
        return True
    # Only an affirmative complete state counts. Bare 'fully restored' inside
    # 'until ... fully restored' or 'working to restore' cannot close an alert.
    for sentence in re.split(r"[.!?。\n]+", body):
        if re.search(unresolved + '|' + future, sentence, re.I):
            continue
        if re.search(r"\b(?:previous|historical|old|past)\s+(?:power\s+)?(?:incident|outage|event|interruption)\b|(?:此前|上次|历史|旧)(?:停电|故障|事件)", sentence, re.I):
            continue
        if re.search(r"\b(?:power|supply|service|outage|incident|capacity|workloads?)\b[^;]{0,100}\b(?:has|have|is|are|was|were)\s+(?:now\s+|been\s+|fully\s+|completely\s+){0,3}(?:restored|resolved|recovered)\b|(?:供电|电力|停电|故障|事件)[^。\n]{0,40}(?:已恢复|已解除|已取消)", sentence, re.I):
            return True
    return False


class Classifier:
    def __init__(self, path=None):
        patterns = json.loads((path or ROOT / "rules.json").read_text(encoding="utf-8"))
        self.rules = {key: re.compile(pattern, re.I) for key, pattern in patterns.items()}

    def classify(self, message, trusted_senders=()):
        message = current_notice_message(message)
        subject = message["subject"]
        body = message["body"]
        text = subject + "\n" + body
        # Teaching material and an explicitly non-outage connectivity check
        # are not alerts. A review flag cannot protect this boundary because
        # genuine P0 delivery intentionally does not wait for human approval.
        explanatory = r"\b(?:tutorial|training\s+(?:material|example|lesson)|email\s+template|example\s+(?:email|notice)|sample\s+(?:email|notice)|historical\s+(?:analysis|report)|post[- ]?mortem|retrospective)\b|教程|教材|历史分析|事故复盘"
        explanatory_intro = r"(?im)^\s*(?:please\s+(?:review|read|study)\s+(?:this|the)\s+(?:tutorial|training\s+(?:material|example)|sample\s+(?:email|notice))|this\s+(?:is|email\s+is)\s+(?:a\s+)?(?:tutorial|training\s+(?:material|example)|historical\s+(?:analysis|report))|本文(?:是|用于)?(?:教程|教材|历史分析))\b"
        connectivity_only = r"\b(?:not\s+simulating\s+(?:an?\s+)?(?:power\s+)?outage\s+(?:alert|notice)|only\s+(?:verifying|testing|checking)\s+(?:the\s+)?API\s+connectivity)\b|仅(?:用于|做)?(?:API|接口)连通(?:性)?测试"
        if (re.search(explanatory, subject, re.I) or re.search(explanatory_intro, body) or
                re.search(connectivity_only, text, re.I)):
            return None
        simulation = is_simulated_power_notice(message)
        if not simulation and not self.rules['power'].search(subject):
            # A body whose only power phrase explicitly denies an outage is
            # not positive evidence. Keep mixed or conflicting risk notices.
            without_denials = re.sub(
                r"\bno\s+(?:(?:actual|real|live|production)\s+)?"
                r"(?:(?:facility|utility|mains|site|electrical)\s+)?"
                r"(?:(?:power|electricity|supply)\s+)?"
                r"(?:outage|failure|loss|interruption|disruption)\b|不会断电|不会停电|无停电",
                '', body, flags=re.I)
            without_denials = re.sub(
                r"\b(?:no\s+(?:TPU\s+)?(?:racks?|cells?|instances?|workloads?)\s+(?:have|has)\s+|"
                r"(?:do|does|did|have|has|will|would|should|can|could)\s+(?:not|never)\s+(?:(?:ever|yet)\s+)?)"
                r"(?:lose|lost)\s+(?:(?:(?:facility|utility|mains|site|electrical)\s+)?(?:power|electricity)|"
                r"(?:facility|utility|mains|site|electrical)\s+supply)\b|"
                r"(?:没有|并未|未曾|未|不会)(?:出现|发生)?(?:掉电|掉電|失电|失電)",
                '', without_denials, flags=re.I)
            if without_denials != body and not self.rules['power'].search(without_denials):
                return None
        matches = {key: sorted(set(m.group(0).lower() for m in rule.finditer(text)))[:8]
                   for key, rule in self.rules.items()}
        sender = parseaddr(message["sender"])[1].lower()
        sender_match = sender in trusted_senders
        capacity_template = bool(matches.get("curtailment_request") and matches.get("capacity_shedding"))
        power_issue_title = bool(re.search(r"\bpower\s+(?:supply\s+)?(?:issues?|problems?)\b|供电(?:故障|异常)|电力故障", subject, re.I))
        personal_power = bool(re.search(r"\b(?:laptop|notebook|battery|charger|apartment|home)\b|笔记本|充电器|家里|住宅", text, re.I))
        if personal_power and not matches["cloud"] and not capacity_template:
            return None
        if not matches["cloud"] and not sender_match and not capacity_template and not power_issue_title:
            return None
        power = bool(matches["power"])
        # A planned maintenance notice may recommend checkpoints to "avoid
        # unexpected shutdown". The precaution is not an active emergency.
        current_risk_text = re.sub(_PRECAUTION, '', text, flags=re.I)
        urgent_marker = bool(self.rules['emergency'].search(current_risk_text))
        disaster = bool(re.search(
            r"\b(?:natural\s*disaster|earthquake|wildfire|hurricane|flood(?:s|ing)?|"
            r"typhoon|severe\s*weather)\b|自然灾害|地震|洪水|台风|野火|山火|暴雨",
            current_risk_text, re.I))
        physical_danger = bool(re.search(
            r"\b(?:shutdown|shut\s*down|powered?\s*off|de[- ]energiz\w*|evacuat\w*)\b|"
            r"停机|关机|疏散|撤离|断开电源|关闭电源", current_risk_text, re.I))
        # Generic unplanned software/network interruption is not facility
        # power evidence. Leave it for the model; preserve disaster-driven
        # physical shutdown/evacuation risk even before power is mentioned.
        emergency = bool(urgent_marker and power) or _current_power_impact(body) or bool(
            disaster and physical_danger and (matches['facility'] or matches['cloud']))
        if not power and not emergency:
            # This platform handles only unplanned P0 power risk. Routine
            # physical maintenance is out of scope even when it mentions TPU.
            return None

        # A forwarded old incident must not override a clear current recovery subject.
        resolved = current_notice_resolved(message)
        negated = bool(matches["negation"])
        urgent_shedding = capacity_template and bool(matches.get("urgent_shedding"))
        if emergency or urgent_shedding:
            priority, category, reason = "P0", "突发停电", "紧急 / 灾害与电力或中断信号"
            if urgent_shedding:
                category, reason = "疑似停电", "正在响应限电请求，客户计算工作负载可能即将在数分钟内被削减"
        elif power_issue_title:
            priority, category, reason = "P0", "疑似停电", "标题明确提示电力问题，自动保留为 P0 电力风险"
        elif power:
            priority, category, reason = "P0", "疑似停电", "存在机房断电或限电信号，自动保留为 P0 电力风险"
        else:
            return None
        # Missing impact details or an unconfigured TAM allowlist never delay
        # an urgent alert. Only conflicting/illustrative source content is marked.
        review = source_requires_review(message) if simulation else negated
        if negated and review:
            reason += "；含否定表达，需确认是否影响 TPU"
        if not sender_match:
            reason += "；发件地址未列入 TAM 地址列表"
        if not matches["cloud"] and not sender_match:
            reason += "；Google / TPU 来源尚未确认"
        example = bool(EXAMPLE_SUBJECT.search(subject))
        if example and not simulation:
            review = True
            reason += "；邮件标题提示模板或演练，不能确认当前事件"
        if simulation:
            matches['simulation'] = ['模拟电力通知通路测试']
            reason += "；模拟电力通知，按测试通路自动识别和推送"
        result = {
            "priority": priority, "category": category, "reason": reason,
            "needs_review": review, "status": "resolved" if resolved else "new",
            "sender_match": sender_match,
            "matched_keywords": {key: val for key, val in matches.items() if val},
        }
        result["power_details"] = extract_power_details(message, result)
        return result
