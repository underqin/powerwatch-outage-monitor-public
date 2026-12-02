import copy
import json
import unittest
from pathlib import Path

from monitor.customer_notice import build_customer_notice, effective_locations, normalize_power_details
from monitor.power_notice import extract_power_details
from monitor.notifications import DingTalkNotificationAdapter, FeishuNotificationAdapter


def event(**updates):
    value = {"id": "synthetic-detailed-outage", "priority": "P0", "subject": "TPU power outage",
             "status": "new", "source": "test", "received_at": "2026-10-04T19:00:00+08:00"}
    value.update(updates)
    return value


def outage_facts(**updates):
    value = {
        "event_type": "power_outage", "certainty": "confirmed", "occurrence": "occurred",
        "start_time": "2026-08-18T19:24:00+02:00", "end_time": "2026-08-18T22:24:00+02:00",
        "end_time_estimated": True, "duration_minutes": 180, "duration_estimated": True,
        "regions": ["europe-west3"], "zones": ["europe-west3-b"], "cells": [],
        "affected_cells": 6, "affected_racks": 24, "affected_instances": 192,
        "affected_racks_estimated": True, "affected_instances_estimated": True,
        "scope_extent": "partial", "resolution_known": True,
    }
    value.update(updates)
    return value


class CustomerFactFormattingTests(unittest.TestCase):
    def test_forwarded_notice_matches_requested_template_in_both_bot_formats(self):
        source = json.loads((Path(__file__).parent / "fixtures" / "forwarded_planned_power_notice.json").read_text())
        facts = extract_power_details(source)
        before = copy.deepcopy(facts)
        notice = build_customer_notice(event(), facts)
        expected = (
            "### TPU机房非计划性断电预警\n\n"
            "**维护开始时间：** 2026年8月22日 09:00 AM\n\n"
            "**预计结束时间：** 2026年8月22日 01:00 PM\n\n"
            "**维护总时长：** 预计4小时\n\n"
            "**影响区域：** us-west8-a\n\n"
            "**受影响资源：**\n\n"
            "- Cloud TPU Pod / Slices\n- 相关联的TPU主机\n\n**影响范围：** 尚未提供"
        )
        self.assertEqual(notice["message"], expected)
        self.assertEqual(facts, before)
        self.assertIsNone(notice["power_details"]["start_time"])
        self.assertIsNone(notice["power_details"]["end_time"])
        for adapter_type, channel in ((DingTalkNotificationAdapter, "dingtalk"), (FeishuNotificationAdapter, "feishu")):
            adapter = adapter_type({"enabled": True, "channel": channel, "url": "https://example.test/webhook"})
            mapped = adapter.map_payload({"customer_notice": notice})
            if channel == "dingtalk":
                self.assertEqual(mapped["markdown"]["title"], notice["title"])
                self.assertEqual(mapped["markdown"]["text"], expected)
            else:
                self.assertEqual(mapped["card"]["header"]["title"]["content"], notice["title"])
                self.assertEqual(mapped["card"]["elements"][0]["text"]["content"], expected)

    def test_resource_list_preserves_line_items_and_does_not_split_pod_slices(self):
        for bullets in (("- ", "- "), ("ꔷ ", "ꔷ ")):
            body = "受影响资源：\n" + bullets[0] + "Cloud TPU Pod / Slices\n" + bullets[1] + "相关联的TPU主机。"
            facts = extract_power_details({"subject": "Google TPU power issue", "body": body})
            message = build_customer_notice(event(), facts)["message"]
            self.assertIn("- Cloud TPU Pod / Slices\n- 相关联的TPU主机", message)

    def test_missing_resources_are_not_filled_from_the_example_template(self):
        message = build_customer_notice(event(), {"zones": ["us-west8-a"]})["message"]
        self.assertIn("**受影响资源：**\n\n- 尚未提供", message)
        self.assertNotIn("Cloud TPU Pod / Slices", message)

    def test_missing_location_uses_customer_zone_without_changing_original_facts(self):
        facts = {"cells": ["cell-a"], "affected_cells": 3}
        before = copy.deepcopy(facts)
        notice = build_customer_notice(event(), facts)
        self.assertEqual(facts, before)
        self.assertEqual(notice["power_details"]["zones"], [])
        self.assertEqual(notice["impact"]["zones"], ["us-west8-a"])
        self.assertIn("**影响区域：** us-west8-a", notice["message"])
        self.assertIn("- cell：cell-a；3 个 TPU cell", notice["message"])
        self.assertNotIn("默认", notice["message"])
        self.assertNotIn("default", json.dumps(notice["impact"]))

    def test_explicit_region_only_never_adds_conflicting_customer_zone(self):
        facts = {"regions": ["europe-west3"], "cells": ["cell-a"]}
        impact = effective_locations(facts)
        self.assertEqual(impact["zones"], [])
        message = build_customer_notice(event(), facts)["message"]
        self.assertIn("**影响区域：** europe-west3", message)
        self.assertIn("- cell：cell-a", message)
        self.assertNotIn("us-west8-a", message)

    def test_customer_location_projection_preserves_every_source_zone_and_only_cell_counts(self):
        facts = {"zones": ["asia-northeast1-b"], "cells": ["cell-a"],
                 "affected_racks": 66, "affected_instances": 528, "affected_cells": 9,
                 "affected_locations": [
                     {"zone": "asia-northeast1-b", "affected_cells": 5, "affected_racks": 36,
                      "affected_instances": 288},
                     {"zone": "asia-northeast1-c", "affected_cells": 4, "affected_cells_estimated": True,
                      "affected_racks": 30, "affected_instances": 240},
                 ]}
        before = copy.deepcopy(facts)
        impact = effective_locations(facts)
        self.assertEqual(facts, before)
        self.assertEqual(impact["zones"], ["asia-northeast1-b", "asia-northeast1-c"])
        self.assertEqual(impact["cells"], ["cell-a"])
        self.assertEqual(impact["affected_cells"], 9)
        self.assertEqual(impact["affected_locations"][1], {
            "zone": "asia-northeast1-c", "affected_cells": 4, "affected_cells_estimated": True,
        })
        self.assertNotIn("rack", json.dumps(impact))
        self.assertNotIn("instance", json.dumps(impact))
        self.assertNotIn("us-west8-a", json.dumps(impact))

    def test_source_zone_in_per_location_fact_wins_over_fallback(self):
        facts = {"affected_locations": [{"zone": "europe-west3-b", "affected_cells": 6}]}
        notice = build_customer_notice(event(), facts)
        self.assertEqual(notice["impact"]["zones"], ["europe-west3-b"])
        self.assertIn("**影响区域：** europe-west3-b", notice["message"])
        self.assertIn("- 6 个 TPU cell", notice["message"])
        self.assertNotIn("us-west8-a", notice["message"])

    def test_placeholder_geography_does_not_stop_customer_zone_fallback(self):
        impact = effective_locations({"regions": ["<region>", "REGION"], "zones": ["[zone]"],
                                      "affected_locations": [{"zone": "<zone>"}]})
        self.assertEqual(impact["regions"], [])
        self.assertEqual(impact["zones"], ["us-west8-a"])
        self.assertEqual(impact["affected_locations"], [])

    def test_multi_zone_jst_notice_keeps_per_zone_facts_and_explicit_totals(self):
        facts = outage_facts(
            start_time="2026-10-04T22:05:00+09:00", end_time="2026-10-05T02:05:00+09:00",
            duration_minutes=240, regions=["asia-northeast1"], zones=["asia-northeast1-b", "asia-northeast1-c"],
            affected_cells=9, affected_cells_estimated=True, affected_racks=66, affected_instances=528,
            affected_locations=[
                {"zone": "asia-northeast1-b", "affected_cells": 5, "affected_racks": 36,
                 "affected_instances": 288, "affected_racks_estimated": True, "affected_instances_estimated": True},
                {"zone": "asia-northeast1-c", "affected_cells": 4, "affected_racks": 30,
                 "affected_instances": 240, "affected_racks_estimated": True, "affected_instances_estimated": True},
            ],
        )
        notice = build_customer_notice(event(), facts)
        message = notice["message"]
        self.assertNotIn("事件状态", message)
        self.assertIn("2026年10月4日 09:05 PM（北京时间）", message)
        self.assertIn("**预计结束时间：** 2026年10月5日 01:05 AM（北京时间）", message)
        self.assertIn("预计4小时", message)
        self.assertIn("总计约9 个 TPU cell", message)
        self.assertNotIn("影响数量", message)
        self.assertNotIn("机柜", message)
        self.assertNotIn("实例", message)
        self.assertIn("- **zone：asia-northeast1-b**：5 个 TPU cell", message)
        self.assertIn("- **zone：asia-northeast1-c**：4 个 TPU cell", message)
        self.assertEqual(notice["power_details"]["affected_instances"], 528)
        self.assertEqual(notice["power_details"]["affected_cells"], 9)
        self.assertEqual(len(notice["power_details"]["affected_locations"]), 2)

    def test_per_zone_counts_are_never_added_to_or_substituted_for_explicit_total(self):
        notice = build_customer_notice(event(), {
            "affected_cells": 9, "affected_racks": 60, "affected_instances": 500,
            "affected_locations": [
                {"zone": "asia-northeast1-b", "affected_cells": 5, "affected_racks": 36, "affected_instances": 288},
                {"zone": "asia-northeast1-c", "affected_cells": 4, "affected_racks": 30, "affected_instances": 240},
            ],
        })
        self.assertEqual(notice["power_details"]["affected_racks"], 60)
        self.assertEqual(notice["power_details"]["affected_instances"], 500)
        self.assertNotIn("影响数量", notice["message"])
        self.assertNotIn("机柜", notice["message"])
        self.assertNotIn("实例", notice["message"])
        self.assertNotIn("实例 1028 个", notice["message"])
        self.assertNotIn("实例 528 个", notice["message"])

    def test_per_zone_data_without_source_total_does_not_invent_total(self):
        notice = build_customer_notice(event(), {"affected_locations": [
            {"zone": "asia-northeast1-b", "affected_cells": 5, "affected_racks": 36, "affected_instances": 288},
            {"zone": "asia-northeast1-c", "affected_cells": 4, "affected_racks": 30, "affected_instances": 240},
        ]})
        for key in ("affected_cells", "affected_racks", "affected_instances"):
            self.assertIsNone(notice["power_details"][key])
        self.assertNotIn("影响数量", notice["message"])
        self.assertIn("**分区影响明细：**", notice["message"])
        self.assertEqual(notice["information_completeness"], "partial")

    def test_invalid_per_zone_fields_are_not_formatted_as_known_counts(self):
        notice = build_customer_notice(event(), {"affected_locations": [
            {"zone": "<zone>", "affected_cells": 999},
            {"zone": "asia-northeast1-b", "affected_cells": True, "affected_racks": "36", "affected_instances": -2},
            {"zone": "asia-northeast1-b", "affected_cells": 5},
        ]})
        locations = notice["power_details"]["affected_locations"]
        self.assertEqual(len(locations), 1)
        for key in ("affected_cells", "affected_racks", "affected_instances"):
            self.assertIsNone(locations[0][key])
        self.assertNotIn("999", notice["message"])
        self.assertNotIn("36", notice["message"])
        self.assertNotIn("True", notice["message"])

    def test_detailed_outage_has_actual_state_and_separate_estimates(self):
        facts = outage_facts()
        before = copy.deepcopy(facts)
        notice = build_customer_notice(event(), facts)
        message = notice["message"]
        self.assertIn("### TPU机房非计划性断电预警", message)
        self.assertNotIn("事件状态", message)
        self.assertEqual(notice["power_details"]["occurrence"], "occurred")
        self.assertIn("**维护开始时间：** 2026年8月19日 01:24 AM（北京时间）", message)
        self.assertIn("**预计结束时间：** 2026年8月19日 04:24 AM（北京时间）", message)
        self.assertIn("预计3小时", message)
        self.assertIn("**影响区域：** europe-west3、europe-west3-b", message)
        self.assertIn("- 6 个 TPU cell", message)
        self.assertNotIn("影响数量", message)
        self.assertNotIn("机柜", message)
        self.assertNotIn("实例", message)
        self.assertNotIn("已恢复", message)
        self.assertNotIn("可能发生", message)
        for forbidden in ("人工", "核实", "模型依据", "补充通知"):
            self.assertNotIn(forbidden, message)
        self.assertEqual(notice["power_details"]["start_time"], facts["start_time"])
        self.assertEqual(notice["power_details"]["end_time"], facts["end_time"])
        self.assertEqual(facts, before)

    def test_occurred_status_is_not_weakened_by_possible_vm_impact(self):
        notice = build_customer_notice(event(), outage_facts(certainty="possible"))
        self.assertNotIn("事件状态", notice["message"])
        self.assertEqual(notice["power_details"]["certainty"], "possible")
        self.assertEqual(notice["power_details"]["occurrence"], "occurred")

    def test_explicit_expected_occurrence_never_claims_outage_already_happened(self):
        notice = build_customer_notice(event(), outage_facts(occurrence="expected"))
        self.assertNotIn("事件状态", notice["message"])
        self.assertEqual(notice["power_details"]["occurrence"], "expected")
        self.assertNotIn("已发生", notice["message"])
        self.assertNotIn("已恢复", notice["message"])

    def test_possible_future_occurrence_retains_possible_wording(self):
        notice = build_customer_notice(event(), {
            "event_type": "unplanned_curtailment", "occurrence": "expected", "certainty": "possible",
            "start_window_minutes": {"min": 5, "max": 30},
        })
        self.assertNotIn("事件状态", notice["message"])
        self.assertEqual(notice["power_details"]["certainty"], "possible")
        self.assertNotIn("预计发生", notice["message"])
        self.assertNotIn("已发生", notice["message"])
        self.assertIsNone(notice["power_details"]["duration_minutes"])
        self.assertIn("开始窗口，非持续时长", notice["message"])

    def test_legacy_confirmed_notice_without_occurrence_stays_safe(self):
        notice = build_customer_notice(event(), {"certainty": "confirmed", "end_time": "2026-08-18T22:24:00+02:00",
                                                "end_time_estimated": True})
        self.assertEqual(notice["power_details"]["occurrence"], "unknown")
        self.assertNotIn("已发生", notice["message"])
        self.assertNotIn("已恢复", notice["message"])
        self.assertIn("尚未提供", notice["message"])

    def test_estimates_do_not_create_missing_values(self):
        notice = build_customer_notice(event(), {
            "start_time_estimated": True, "end_time_estimated": True, "duration_estimated": True,
            "affected_racks_estimated": True, "affected_instances_estimated": True, "affected_cells_estimated": True,
        })
        details = notice["power_details"]
        for key in ("start_time", "end_time", "duration_minutes", "affected_racks", "affected_instances", "affected_cells"):
            self.assertIsNone(details[key])
        self.assertNotIn("约None", notice["message"])
        self.assertNotIn("预计恢复时间", notice["message"])
        self.assertEqual(notice["information_completeness"], "minimal")

    def test_count_of_cells_is_not_a_cell_identifier(self):
        notice = build_customer_notice(event(), {"affected_cells": 6, "cells": ["6", "cell-a"]})
        self.assertEqual(notice["power_details"]["cells"], ["cell-a"])
        self.assertEqual(notice["power_details"]["affected_cells"], 6)
        self.assertIn("cell：cell-a；6 个 TPU cell", notice["message"])
        self.assertNotIn("cell：6", notice["message"])

    def test_approximate_cell_count_and_exact_instance_count_stay_distinct(self):
        notice = build_customer_notice(event(), {"affected_cells": 4, "affected_cells_estimated": True,
                                                "affected_instances": 64, "affected_instances_estimated": False})
        self.assertIn("约4 个 TPU cell", notice["message"])
        self.assertNotIn("实例 64 个", notice["message"])
        self.assertEqual(notice["power_details"]["affected_instances"], 64)
        self.assertNotIn("约64", notice["message"])

    def test_estimated_mixed_hour_duration_has_no_truncation(self):
        notice = build_customer_notice(event(), {"duration_minutes": 90, "duration_estimated": True})
        self.assertIn("预计1小时30分钟", notice["message"])
        self.assertNotIn("约1小时；", notice["message"])

    def test_unknown_timezone_is_not_assumed_to_be_cest_or_beijing(self):
        notice = build_customer_notice(event(), {"start_time": "2026-08-18T19:24:00",
                                                "end_time": "2026-08-18 22:24 CEST", "end_time_estimated": True})
        self.assertIsNone(notice["power_details"]["start_time"])
        self.assertIsNone(notice["power_details"]["end_time"])
        self.assertNotIn("北京时间", notice["message"])

    def test_invalid_extensions_are_unknown_and_do_not_accept_bool_as_count(self):
        value = normalize_power_details({"occurrence": "restored", "regions": ["<region>", "REGION", "europe-west3", "europe-west3"],
                                         "affected_cells": True, "duration_estimated": "true", "end_time_estimated": 1})
        self.assertEqual(value["occurrence"], "unknown")
        self.assertEqual(value["regions"], ["europe-west3"])
        self.assertIsNone(value["affected_cells"])
        self.assertFalse(value["duration_estimated"])
        self.assertFalse(value["end_time_estimated"])

    def test_source_text_cannot_inject_customer_markdown(self):
        message = build_customer_notice(event(), {"scope_text": "**all racks** <script>attack</script>\n# Injected"})["message"]
        self.assertIn(r"\*\*all racks\*\*", message)
        self.assertIn(r"\<script\>", message)
        self.assertIn(r"- \# Injected", message)
        self.assertNotIn("\n# Injected", message)


if __name__ == "__main__":
    unittest.main()
