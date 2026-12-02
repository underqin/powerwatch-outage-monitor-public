import json
import unittest
from pathlib import Path
from unittest.mock import patch

from monitor.classifier import Classifier
from monitor.customer_notice import build_customer_notice
from monitor.llm import ModelClassifier, PROMPT
from monitor.power_notice import empty_power_details, extract_power_details, normalize_power_details


SAMPLES = json.loads((Path(__file__).parent / "fixtures" / "power_notice_samples.json").read_text())
TEMPLATE = SAMPLES[0]


def model_result(details=None, *, notice=True):
    result = {"is_notice": notice, "priority": "P0" if notice else None,
              "category": "疑似停电" if notice else "非相关", "reason": "Synthetic evidence only",
              "needs_review": notice, "resolved": False}
    if details is not None:
        result["power_details"] = details
    return result


class PowerNoticeRulesTests(unittest.TestCase):
    def test_templates_forwarded_unknown_sender_and_planned_cases(self):
        classifier = Classifier()
        for sample in SAMPLES:
            with self.subTest(name=sample["name"]):
                result = classifier.classify(sample)
                if sample["priority"] is None:
                    self.assertIsNone(result)
                    continue
                self.assertIsNotNone(result)
                self.assertEqual(result["priority"], sample["priority"])
                self.assertIn("power_details", result)
                self.assertFalse(result["needs_review"])

    def test_power_issue_titles_stay_suspected_without_source_or_impact(self):
        for title in ("Power issue", "Power issues", "Power problem", "Power supply issue"):
            with self.subTest(title=title):
                result = Classifier().classify({"subject": title, "sender": "unknown@example.com", "body": ""})
                self.assertEqual((result["priority"], result["category"]), ("P0", "疑似停电"))
                self.assertFalse(result["needs_review"])
                self.assertIn("来源尚未确认", result["reason"])
                self.assertEqual(result["power_details"]["certainty"], "unknown")

    def test_missing_customer_fields_do_not_gate_automatic_p0_rules(self):
        message = dict(TEMPLATE, sender="unconfigured-forwarder@example.com")
        result = Classifier().classify(message)
        self.assertEqual(result["priority"], "P0")
        self.assertFalse(result["sender_match"])
        self.assertFalse(result["needs_review"])
        for field in ("start_time", "end_time", "duration_minutes", "affected_racks", "affected_instances"):
            self.assertIsNone(result["power_details"][field])
        self.assertNotIn("待核实", result["reason"])

    def test_current_emergency_wins_over_quoted_old_planned_notice(self):
        message = dict(TEMPLATE, subject="Power issue", body=TEMPLATE["body"] + "\nQuoted old notice: Google TPU planned curtailment scheduled in five days.")
        result = Classifier().classify(message)
        self.assertEqual(result["priority"], "P0")
        self.assertEqual(result["power_details"]["event_type"], "unplanned_curtailment")
        self.assertEqual(result["power_details"]["certainty"], "possible")

    def test_all_power_issue_titles_are_p0_without_planning_classification(self):
        for title in ("Scheduled power issue notification", "Planned power supply issue"):
            with self.subTest(title=title):
                message = {"subject": title, "sender": "unknown@example.com",
                           "body": "Google Cloud planned power issue on 2026-10-09, in 5 days. Please prepare your workloads."}
                result = Classifier().classify(message)
                self.assertEqual(result["priority"], "P0")

    def test_plain_power_issue_title_stays_p0_when_body_only_quotes_old_plan(self):
        message = {"subject": "Power issue", "sender": "unknown@example.com",
                   "body": "Google Cloud power issue. Quoted old notice: planned curtailment was scheduled in 5 days."}
        result = Classifier().classify(message)
        self.assertEqual(result["priority"], "P0")
        self.assertEqual(result["category"], "疑似停电")

    def test_current_template_overrides_scheduled_power_issue_title(self):
        message = dict(TEMPLATE, subject="Scheduled power issue notification")
        result = Classifier().classify(message)
        self.assertEqual(result["priority"], "P0")
        self.assertEqual(result["power_details"]["event_type"], "unplanned_curtailment")
        self.assertEqual(result["power_details"]["start_window_minutes"], {"min": 5, "max": 30})

    def test_api_power_query_bi_and_personal_power_problems_are_not_outage_notices(self):
        cases = [
            ("[Action Required] Enable APIs", "Google Cloud API configuration. Maintain continuous access to the service."),
            ("Power Query update", "Google Cloud data connector instructions."),
            ("Power BI issue", "Google Cloud report software issue."),
            ("Laptop power issue", "My laptop battery and charger are failing."),
            ("Home power problem", "Our apartment lost electricity."),
        ]
        for subject, body in cases:
            with self.subTest(subject=subject):
                self.assertIsNone(Classifier().classify({"subject": subject, "body": body, "sender": "example@example.com"}))


class PowerNoticeDetailsTests(unittest.TestCase):
    def test_exact_template_preserves_window_possible_scope_and_unknown_quantities(self):
        details = extract_power_details(TEMPLATE, {"priority": "P0"})
        self.assertEqual(details["event_type"], "unplanned_curtailment")
        self.assertEqual(details["certainty"], "possible")
        self.assertEqual(details["scope_extent"], "potentially_all")
        self.assertEqual(details["start_window_minutes"], {"min": 5, "max": 30})
        self.assertIn("capacity optimized workloads", details["scope_text"])
        for key in ("start_time", "end_time", "duration_minutes", "affected_racks", "affected_instances"):
            self.assertIsNone(details[key])
        self.assertEqual((details["zones"], details["cells"]), ([], []))
        self.assertFalse(details["resolution_known"])
        for quote in details["evidence"].values():
            self.assertIn(quote, TEMPLATE["subject"] + "\n" + TEMPLATE["body"])

    def test_real_locations_and_dash_variants_do_not_make_placeholders_real(self):
        sample = SAMPLES[2]
        details = extract_power_details(sample, {"priority": "P0"})
        self.assertEqual(details["zones"], ["europe-west4-b", "us-central1-a"])
        self.assertEqual(details["cells"], ["c-east-01"])
        self.assertEqual(details["start_window_minutes"], {"min": 5, "max": 30})
        for separator in ("-", "–", "—", " to "):
            with self.subTest(separator=separator):
                changed = dict(TEMPLATE, body=TEMPLATE["body"].replace("5-30", "5" + separator + "30"))
                self.assertEqual(extract_power_details(changed)["start_window_minutes"], {"min": 5, "max": 30})

    def test_forwarded_workloads_joined_with_in_keeps_possible_all_without_inventing_locations(self):
        message = dict(TEMPLATE, subject="Power issue", body=(
            "We are actively responding to a curtailment request; It is possible all of your capacity optimized "
            "workloadsin <zone(s), cell(s)> will be shed within the next 5-30 minutes.We cannot identify at this "
            "time how much capacity will be shed or an expected resolution time but will provide updates."))
        result = Classifier().classify(message)
        self.assertEqual(result["priority"], "P0")
        power = result["power_details"]
        self.assertEqual(power["scope_text"], "all of your capacity optimized workloads")
        self.assertEqual(power["scope_extent"], "potentially_all")
        self.assertEqual(power["certainty"], "possible")
        self.assertEqual(power["start_window_minutes"], {"min": 5, "max": 30})
        self.assertEqual((power["zones"], power["cells"]), ([], []))
        self.assertIsNone(power["duration_minutes"])
        self.assertIsNone(power["affected_instances"])
        self.assertIsNone(power["end_time"])
        for quote in power["evidence"].values():
            self.assertIn(quote, message["subject"] + "\n" + message["body"])
        notice = build_customer_notice({"priority": "P0", "power_details": power})
        self.assertIn("可能影响相关范围内的全部容量优化型工作负载", notice["message"])

    def test_joined_scope_exception_does_not_match_arbitrary_word_suffix(self):
        message = dict(TEMPLATE, body="It is possible all capacity optimized workloadsinfrastructure will be shed.")
        power = extract_power_details(message)
        self.assertEqual(power["scope_text"], "")
        self.assertEqual(power["scope_extent"], "unknown")

    def test_explicit_start_end_duration_and_affected_counts_are_independent_fields(self):
        sample = SAMPLES[3]
        details = extract_power_details(sample)
        self.assertEqual(details["event_type"], "unplanned_curtailment")
        self.assertEqual(details["start_time"], "2026-10-04T18:00:00+08:00")
        self.assertEqual(details["end_time"], "2026-10-04T19:30:00+08:00")
        self.assertEqual(details["duration_minutes"], 90)
        self.assertEqual((details["affected_racks"], details["affected_instances"]), (3, 48))
        self.assertTrue(details["resolution_known"])
        self.assertIsNone(details["start_window_minutes"])

    def test_unknown_resolution_workload_scope_and_zone_variables_do_not_invent_numbers(self):
        message = dict(TEMPLATE, body=TEMPLATE["body"] + "\nzone: {ZONE}; cells: unknown; instances: <count>; racks: TBD.")
        details = extract_power_details(message)
        self.assertEqual(details["zones"], [])
        self.assertEqual(details["cells"], [])
        self.assertIsNone(details["affected_instances"])
        self.assertIsNone(details["affected_racks"])
        self.assertIsNone(details["duration_minutes"])
        self.assertFalse(details["resolution_known"])

    def test_relative_window_does_not_create_absolute_time_or_assumed_duration(self):
        message = dict(TEMPLATE, received_at="2026-10-04T10:00:00+08:00")
        details = extract_power_details(message)
        self.assertIsNone(details["start_time"])
        self.assertIsNone(details["end_time"])
        self.assertIsNone(details["duration_minutes"])
        self.assertEqual(details["start_window_minutes"], {"min": 5, "max": 30})

    def test_non_notice_does_not_extract_incidental_fields(self):
        self.assertEqual(extract_power_details(TEMPLATE, model_result(notice=False)), empty_power_details())


class CustomerMarkdownTests(unittest.TestCase):
    def notice(self, power, **overrides):
        event = {"priority": "P0", "subject": "PRIVATE ORIGINAL SUBJECT",
                 "reason": "模型依据：INTERNAL MODEL REASON", "needs_review": True,
                 "status": "new", "source": "gmail", "power_details": power,
                 **overrides}
        return build_customer_notice(event)

    def test_template_has_one_fixed_markdown_notice_with_six_customer_fields(self):
        notice = self.notice(extract_power_details(TEMPLATE))
        message = notice["message"]
        self.assertEqual(notice["title"], "TPU机房非计划性断电预警")
        self.assertEqual(notice["type"], "TPU机房非计划性断电预警")
        self.assertTrue(message.startswith("### TPU机房非计划性断电预警\n"))
        self.assertEqual(notice["markdown_message"], message)
        for field in ("维护开始时间", "预计结束时间", "维护总时长", "影响区域", "受影响资源"):
            self.assertIn("**" + field + "：**", message)
        self.assertNotIn("事件状态", message)
        self.assertEqual(notice["power_details"]["certainty"], "possible")
        self.assertIn("5–30 分钟", message)
        self.assertIn("开始窗口，非持续时长", message)
        self.assertIn("可能影响相关范围内的全部容量优化型工作负载", message)
        for forbidden in ("PRIVATE ORIGINAL SUBJECT", "INTERNAL MODEL REASON", "待人工", "待核实", "模型依据", "补充通知", "第 2 版", "持续 30 分钟"):
            self.assertNotIn(forbidden, message)
        self.assertEqual(message.count("尚未提供"), 3)
        self.assertIn("**影响区域：** us-west8-a", message)
        self.assertNotIn("影响数量", message)
        self.assertIsNone(notice["power_details"]["duration_minutes"])
        self.assertIsNone(notice["power_details"]["affected_instances"])

    def test_partial_known_details_preserve_customer_facts_and_combine_unknowns(self):
        power = dict(empty_power_details(), start_time="2026-10-04T10:30:00+08:00",
                     duration_minutes=20, zones=["us-central2-b"], affected_racks=3)
        before = json.dumps(power, sort_keys=True)
        notice = self.notice(power)
        self.assertIn("2026年10月4日 10:30 AM（北京时间）", notice["message"])
        self.assertIn("**维护总时长：** 20分钟", notice["message"])
        self.assertIn("**影响区域：** us-central2-b", notice["message"])
        self.assertNotIn("影响数量", notice["message"])
        self.assertNotIn("机柜", notice["message"])
        self.assertEqual(notice["power_details"]["affected_racks"], 3)
        self.assertNotIn("区域 / cell 尚未提供", notice["message"])
        self.assertEqual(json.dumps(power, sort_keys=True), before)
        self.assertIsNone(notice["power_details"]["end_time"])

    def test_display_times_convert_explicit_source_zones_without_changing_iso_facts(self):
        power = dict(empty_power_details(), start_time="2026-10-04T20:30:00Z",
                     end_time="2026-10-04T22:00:00+00:00")
        notice = self.notice(power)
        self.assertIn("2026年10月5日 04:30 AM（北京时间）", notice["message"])
        self.assertIn("2026年10月5日 06:00 AM（北京时间）", notice["message"])
        self.assertEqual(notice["power_details"]["start_time"], power["start_time"])
        self.assertEqual(notice["power_details"]["end_time"], power["end_time"])

    def test_relative_window_preserves_within_versus_exact_delay(self):
        ranged = self.notice({"start_window_minutes": {"min": 5, "max": 30}})["message"]
        exact = self.notice({"start_window_minutes": {"min": 20, "max": 20}})["message"]
        within = self.notice({"start_window_minutes": {"min": 0, "max": 20}})["message"]
        self.assertIn("原通知发出后的 5–30 分钟内可能开始", ranged)
        self.assertIn("原通知发出 20 分钟后可能开始", exact)
        self.assertIn("原通知发出后的 20 分钟内可能开始", within)
        for message in (ranged, exact, within):
            self.assertIn("开始窗口，非持续时长", message)

    def test_minimal_notice_does_not_claim_confirmed_outage_or_invent_a_start(self):
        notice = self.notice(empty_power_details(), received_at="2026-10-04T10:00:00+08:00")
        self.assertEqual(notice["information_completeness"], "minimal")
        self.assertNotIn("事件状态", notice["message"])
        self.assertEqual(notice["power_details"]["occurrence"], "unknown")
        self.assertNotIn("已经停电", notice["message"])
        self.assertNotIn("10:00", notice["message"])
        self.assertIsNone(notice["power_details"]["start_time"])

    def test_source_scope_markdown_does_not_create_links_or_new_message_sections(self):
        notice = self.notice(dict(empty_power_details(), scope_text="[click](https://example.test)\n### extra"))
        self.assertNotIn("[click](https://example.test)", notice["message"])
        self.assertNotIn("\n### extra", notice["message"])


class PowerNoticeModelTests(unittest.TestCase):
    def setUp(self):
        self.classifier = ModelClassifier({"base_url": "https://example.com/v1", "api_key": "fake", "model": "test"})

    def classify_response(self, result):
        response = {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}]}
        with patch("monitor.llm.request_json", return_value=response):
            return self.classifier.classify(TEMPLATE)

    def test_legacy_response_without_details_gets_deterministic_fallback(self):
        result = self.classify_response(model_result())
        self.assertEqual(result["power_details"]["start_window_minutes"], {"min": 5, "max": 30})
        self.assertIsNone(result["power_details"]["duration_minutes"])
        self.assertFalse(result["needs_review"])

    def test_missing_fields_do_not_restore_model_review_or_invent_facts(self):
        response = model_result(dict(empty_power_details(), certainty="confirmed", affected_instances=10000))
        response["reason"] = "Missing resource count and location, so model requested review"
        response["needs_review"] = True
        result = self.classify_response(response)
        self.assertFalse(result["needs_review"])
        self.assertIsNone(result["power_details"]["affected_instances"])
        self.assertIsNone(result["power_details"]["end_time"])
        self.assertEqual(result["power_details"]["certainty"], "possible")

    def test_prompt_keeps_unknown_facts_without_manual_confirmation(self):
        self.assertIn("识别出 P0 后无需人工确认", PROMPT)
        self.assertIn("不得因为这些字段不完整而设置 needs_review=true", PROMPT)

    def test_current_prompt_only_alerts_p0_and_preserves_plan_plus_new_emergency_priority(self):
        self.assertIn("平台只输出 P0 或非相关", PROMPT)
        self.assertIn("不要另做计划性分类", PROMPT)
        self.assertIn("不要因原文出现 planned、scheduled、计划或维护等词而否决断电相关邮件", PROMPT)
        self.assertIn("只输出 P0 或非相关", PROMPT)
        self.assertEqual(self.classify_response(model_result())["priority"], "P0")
        excluded = self.classify_response(model_result(notice=False))
        self.assertFalse(excluded["is_notice"])
        self.assertEqual(excluded["power_details"], empty_power_details())

    def test_model_cannot_convert_window_to_duration_or_invent_locations_counts_and_confirmation(self):
        details = dict(empty_power_details(), certainty="confirmed", scope_extent="all", duration_minutes=30,
                       affected_racks=300, affected_instances=4000, zones=["us-central1-a"],
                       start_window_minutes={"min": 5, "max": 30}, resolution_known=True,
                       evidence={"duration_minutes": "within the next 5-30 minutes", "certainty": "will be shed"})
        actual = self.classify_response(model_result(details))["power_details"]
        self.assertEqual(actual["certainty"], "possible")
        self.assertEqual(actual["scope_extent"], "potentially_all")
        self.assertIsNone(actual["duration_minutes"])
        self.assertIsNone(actual["affected_racks"])
        self.assertIsNone(actual["affected_instances"])
        self.assertEqual(actual["zones"], [])
        self.assertFalse(actual["resolution_known"])

    def test_malformed_model_details_are_rejected(self):
        malformed = [
            {"event_type": []}, {"certainty": "certain"}, {"scope_extent": "all_tpu"},
            {"start_window_minutes": {"min": 30, "max": 5}},
            {"start_window_minutes": {"min": True, "max": 30}},
            {"duration_minutes": -1}, {"affected_instances": "100"}, {"zones": "us-central1-a"},
            {"start_time": "2026-10-04T18:00:00"}, {"resolution_known": "false"}, {"evidence": {"zones": 123}},
        ]
        for value in malformed:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.classify_response(model_result(value))

    def test_grounded_model_cells_can_complement_known_syntax_without_placeholders(self):
        message = dict(TEMPLATE, body=TEMPLATE["body"] + "\nCells: cell-a, cell-b.")
        actual = normalize_power_details({"cells": ["cell-a", "cell-b", "invented"],
                                          "evidence": {"cells": "Cells: cell-a, cell-b."}}, message)
        self.assertEqual(actual["cells"], ["cell-a", "cell-b"])
        self.assertEqual(normalize_power_details({"cells": ["zone"], "evidence": {"cells": "<zone(s), cell(s)>"}}, TEMPLATE)["cells"], [])

    def test_free_format_rule_facts_remain_authoritative_over_model_claims(self):
        message = {"subject": "Power issue", "sender": "ops@example.com",
                   "body": "Power issue started at 14:00 UTC on 2026-10-04; 64 TPU instances affected; "
                           "8 racks affected; outages expected to take 2 hours. Zone: iad-1."}
        before = extract_power_details(message, model_result())
        self.assertEqual(before["start_time"], "2026-10-04T14:00:00+00:00")
        self.assertEqual(before["affected_instances"], 64)
        self.assertEqual(before["affected_racks"], 8)
        self.assertEqual(before["duration_minutes"], 120)
        actual = normalize_power_details({
            "start_time": "2026-10-04T14:00:00Z", "affected_instances": 64, "affected_racks": 8,
            "duration_minutes": 120, "zones": ["iad-1"], "evidence": {
                "start_time": "Power issue started at 14:00 UTC on 2026-10-04",
                "affected_instances": "64 TPU instances affected", "affected_racks": "8 racks affected",
                "duration_minutes": "outages expected to take 2 hours", "zones": "Zone: iad-1",
            }}, message, model_result())
        self.assertEqual(actual["start_time"], "2026-10-04T14:00:00+00:00")
        self.assertEqual(actual["affected_instances"], 64)
        self.assertEqual(actual["affected_racks"], 8)
        self.assertEqual(actual["duration_minutes"], 120)
        self.assertEqual(actual["zones"], ["iad-1"])
        self.assertIsNone(actual["end_time"])
        self.assertFalse(actual["resolution_known"])

    def test_model_complements_end_time_only_with_explicit_end_date_clock_and_zone(self):
        quote = "Power issue expected resolution at 16:00 UTC on 2026-10-04"
        message = {"subject": "Power issue", "body": quote}
        result = normalize_power_details({"end_time": "2026-10-04T16:00:00Z", "evidence": {"end_time": quote}}, message, model_result())
        self.assertEqual(result["end_time"], "2026-10-04T16:00:00+00:00")
        self.assertTrue(result["resolution_known"])
        wrong_field = normalize_power_details({"start_time": "2026-10-04T16:00:00Z", "evidence": {"start_time": quote}}, message, model_result())
        self.assertIsNone(wrong_field["start_time"])

    def test_unbacked_quantities_and_duration_units_or_semantics_are_not_model_facts(self):
        cases = [
            ("64 TPU instances affected", "affected_instances", 65, 64),
            ("64 workloads affected", "affected_instances", 64, None),
            ("64 TPU instances reserved", "affected_instances", 64, None),
            ("64 TPU instances reserved; 2 instances affected", "affected_instances", 64, 2),
            ("64 TPU instances affected", "affected_racks", 64, None),
            ("outages expected to take 2 hours", "duration_minutes", 2, 120),
            ("outages start in 2 hours", "duration_minutes", 120, None),
            ("API upgrade expected to take 2 hours", "duration_minutes", 120, None),
            ("within the next 5-30 minutes", "duration_minutes", 30, None),
        ]
        for quote, key, claimed, supported in cases:
            with self.subTest(quote=quote, key=key, claimed=claimed):
                message = {"subject": "Power issue", "body": quote}
                actual = normalize_power_details({key: claimed, "evidence": {key: quote}}, message, model_result())
                self.assertEqual(actual[key], supported)
                self.assertNotEqual(actual[key], claimed)
        actual = normalize_power_details({"affected_instances": 64,
                                          "evidence": {"affected_instances": "64 TPU instances affected"}}, TEMPLATE, model_result())
        self.assertIsNone(actual["affected_instances"])

    def test_absolute_time_does_not_use_received_date_default_zone_or_unrelated_date_fields(self):
        cases = [
            ("Power issue started at 14:00 UTC", "2026-10-04T14:00:00Z", None),
            ("Power issue started at 14:00 on 2026-10-04", "2026-10-04T14:00:00Z", None),
            ("Power issue started at 14:00 UTC on 2026-10-04", "2026-10-04T15:00:00Z", "2026-10-04T14:00:00+00:00"),
            ("Power issue started at 14:00 UTC+08:00 on 2026-10-04", "2026-10-04T14:00:00Z", "2026-10-04T14:00:00+08:00"),
            ("Power issue started at 14:00 UTC. Previous audit date 2026-10-04", "2026-10-04T14:00:00Z", None),
            ("Start date 2026-10-04; expected resolution at 14:00 UTC", "2026-10-04T14:00:00Z", None),
            ("Power issue starts at 14:00 UTC and ends at 16:00 UTC on 2026-10-04", "2026-10-04T14:00:00Z", None),
        ]
        for quote, claimed, supported in cases:
            with self.subTest(quote=quote):
                message = {"subject": "Power issue", "body": quote, "received_at": "2026-10-04T08:00:00+08:00"}
                actual = normalize_power_details({"start_time": claimed, "evidence": {"start_time": quote}}, message, model_result())
                self.assertEqual(actual["start_time"], supported)

    def test_unknown_resolution_in_source_cannot_be_overwritten_by_model_other_clock(self):
        quote = "Power issue expected resolution at 16:00 UTC on 2026-10-04"
        message = dict(TEMPLATE, body=TEMPLATE["body"] + "\nQuoted unrelated calendar: " + quote)
        actual = normalize_power_details({"end_time": "2026-10-04T16:00:00Z", "evidence": {"end_time": quote}}, message, model_result())
        self.assertIsNone(actual["end_time"])
        self.assertFalse(actual["resolution_known"])
        self.assertIsNone(actual["duration_minutes"])

    def test_missing_window_can_be_complemented_but_stays_independent_of_duration(self):
        quote = "Workloads expected to start shedding between 5 and 30 minutes from now"
        message = {"subject": "Power issue", "body": quote}
        actual = normalize_power_details({"start_window_minutes": {"min": 5, "max": 30},
                                          "evidence": {"start_window_minutes": quote}}, message, model_result())
        self.assertEqual(actual["start_window_minutes"], {"min": 5, "max": 30})
        self.assertIsNone(actual["duration_minutes"])


if __name__ == "__main__":
    unittest.main()
