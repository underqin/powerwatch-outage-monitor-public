"""Synthetic power-notice exercises retain grounded fields without external I/O."""

import re
import unittest

from monitor.power_notice import (
    extract_power_details, is_simulated_power_notice, normalize_power_details,
    source_requires_review,
)


BODY = """This is a test notification for a simulated TPU power capacity event.
We are responding to an unplanned temporary facility power constraint.
It is possible all of your capacity optimized workloads in asia-northeast1-b
will be shed within the next 5-30 minutes.

Start time: 2026-10-04 22:05 JST
Estimated end time: 2026-10-04 23:05 JST
Estimated outage duration: 1 hour
Region: asia-northeast1
Zone: asia-northeast1-b
Affected TPU cells: 1
Affected racks: 4
Estimated affected TPU instances: 32
We will provide updates when the event is resolved.
"""


def message(subject="[TEST] Google Cloud TPU Power Capacity Event", body=BODY):
    return {"subject": subject, "body": body, "sender": "synthetic@example.test",
            "received_at": "2026-10-04T00:00:00+08:00"}


class SimulatedNoticeSourceTests(unittest.TestCase):
    def test_explicit_english_and_chinese_exercises_need_facility_and_power_risk(self):
        for subject, body in (
            ("[TEST] Google Cloud TPU Power Event", "Power constraint may affect TPU capacity."),
            ("Google Cloud Power Capacity Event", "This is a simulated test notification for TPU power curtailment."),
            ("Power issue exercise", "This is a test notification for Google Cloud TPU workloads."),
            ("模拟断电通知", "谷歌 TPU 机房供电中断，影响4个机柜。"),
            ("【测试】TPU机房非计划断电通知", "受影响实例32个。"),
        ):
            with self.subTest(subject=subject):
                self.assertTrue(is_simulated_power_notice(message(subject, body)))
                self.assertFalse(source_requires_review(message(subject, body)))

    def test_test_marker_alone_or_nonphysical_product_issue_is_not_simulated_power_notice(self):
        for subject, body in (
            ("[TEST] Check mailbox connectivity", "Google Cloud TPU mail delivery test."),
            ("[TEST] Power BI report issue", "Google Cloud API configuration update."),
            ("[TEST] Laptop power failure", "Test notification for a faulty battery."),
            ("Google Cloud TPU power outage", "An unplanned facility power outage has occurred."),
        ):
            with self.subTest(subject=subject):
                self.assertFalse(is_simulated_power_notice(message(subject, body)))

    def test_only_negated_outage_or_disclaimer_cannot_supply_positive_risk(self):
        for body in (
            "No power outage. No TPU resources affected.",
            "This is a simulated test notification. No actual power outage has occurred.",
            "This is a simulated test notification. No real power interruption occurred.",
            "A power outage is not expected. No TPU resources affected.",
            "This is a test notification for Google Cloud. There is no power event.",
        ):
            with self.subTest(body=body):
                self.assertFalse(is_simulated_power_notice(message("[TEST] Google Cloud API connectivity test", body)))

    def test_only_connectivity_and_explicit_non_outage_purpose_reject_quote_of_power_risk(self):
        for body in (
            "Please review this tutorial and the sample quoted below.\n" + BODY +
            "We are only verifying API connectivity, not simulating an outage alert.",
            BODY + "We are only verifying API connectivity.",
            BODY + "We are not simulating an outage alert.",
            BODY + "本邮件仅用于验证接口连通性，并非模拟断电告警。",
        ):
            with self.subTest(body=body):
                self.assertFalse(is_simulated_power_notice(message(body=body)))

    def test_instructional_intro_alone_does_not_grant_simulated_alert_path(self):
        for intro in (
            "Please review this tutorial and the sample quoted below.",
            "Please read the following sample.",
            "Kindly consult this training material.",
            "请参考以下教程。",
        ):
            with self.subTest(intro=intro):
                self.assertFalse(is_simulated_power_notice(message(body=intro + "\n" + BODY)))

    def test_training_workloads_are_resources_not_training_material(self):
        source = message("[TEST] TPU training workloads urgent power outage")
        self.assertTrue(is_simulated_power_notice(source))
        self.assertFalse(source_requires_review(source))

    def test_tutorial_training_and_historical_analysis_keep_their_boundary(self):
        for subject, body in (
            ("[TEST] Tutorial: Google TPU simulated outage", BODY),
            ("Training example: simulated TPU power outage", BODY),
            ("[TEST] Historical outage analysis for Google Cloud", BODY),
            ("[TEST] Historical Google Cloud TPU power outage", BODY),
            ("[TEST] Previous power outage in Google Cloud TPU infrastructure", BODY),
            ("历史复盘：TPU机房模拟断电邮件", BODY),
            ("[TEST] Google TPU Power Event", "This is a training example.\n" + BODY),
            ("[TEST] Google TPU Power Event", "This is a training exercise.\n" + BODY),
            ("[TEST] Google TPU Power Event", "This is a historical analysis.\n" + BODY),
        ):
            with self.subTest(subject=subject):
                self.assertFalse(is_simulated_power_notice(message(subject, body)))

    def test_only_explicit_simulation_disclaimers_are_exempted(self):
        disclaimers = (
            "No real power outage has occurred. Production TPU workloads are not affected.",
            "This test will not cause a real power interruption.",
            "仅为模拟演练，不会停电。",
        )
        for disclaimer in disclaimers:
            with self.subTest(disclaimer=disclaimer):
                self.assertFalse(source_requires_review(message(body=BODY + disclaimer)))

    def test_concrete_negation_in_same_sentence_as_disclaimer_is_not_removed(self):
        for contradiction in (
            "No real power outage has occurred; simulated racks in asia-northeast1-b are not affected.",
            "No real power outage has occurred, but TPU instances in asia-northeast1-b are not affected.",
            "The affected TPU workloads will not lose power.",
            "仅为模拟演练，但A区不受影响。",
            "该机房不受影响。",
        ):
            with self.subTest(contradiction=contradiction):
                self.assertTrue(source_requires_review(message(body=BODY + contradiction)))

    def test_simulation_disclaimer_does_not_exempt_real_notice_negation(self):
        source = message("Google TPU unplanned power outage", "TPU instances are not affected.")
        self.assertFalse(is_simulated_power_notice(source))
        self.assertTrue(source_requires_review(source))


class SimulatedNoticeFactTests(unittest.TestCase):
    def test_start_end_duration_scope_and_counts_are_retained(self):
        source = message()
        self.assertTrue(is_simulated_power_notice(source))
        facts = extract_power_details(source, {"priority": "P0"})
        expected = {
            "event_type": "unplanned_curtailment", "certainty": "possible",
            "occurrence": "expected", "start_time": "2026-10-04T22:05:00+09:00",
            "end_time": "2026-10-04T23:05:00+09:00", "duration_minutes": 60,
            "start_window_minutes": {"min": 5, "max": 30},
            "regions": ["asia-northeast1"], "zones": ["asia-northeast1-b"],
            "affected_cells": 1, "affected_racks": 4, "affected_instances": 32,
            "start_time_estimated": False, "end_time_estimated": True,
            "duration_estimated": True, "affected_instances_estimated": True,
            "scope_extent": "potentially_all", "resolution_known": True,
        }
        for field, value in expected.items():
            with self.subTest(field=field):
                self.assertEqual(facts[field], value)
        self.assertFalse(source_requires_review(source))
        literal_source = re.sub(r"\s+", " ", source["subject"] + "\n" + source["body"])
        for field, quote in facts["evidence"].items():
            with self.subTest(evidence=field):
                self.assertIn(re.sub(r"\s+", " ", quote), literal_source)

    def test_test_marker_neither_discards_fields_nor_promotes_simulation_to_actual_fact(self):
        facts = extract_power_details(message())
        normal = extract_power_details(message("Google Cloud TPU Power Capacity Event", BODY))
        self.assertEqual(facts, normal)
        self.assertNotEqual(facts["occurrence"], "occurred")

    def test_model_omissions_or_unbacked_claims_do_not_discard_literal_simulated_fields(self):
        source = message()
        baseline = extract_power_details(source)
        claimed = {"start_time": None, "end_time": None, "affected_cells": 999,
                   "affected_racks": 999, "affected_instances": 999,
                   "occurrence": "occurred", "certainty": "confirmed", "evidence": {}}
        self.assertEqual(normalize_power_details(claimed, source, {"priority": "P0"}), baseline)

    def test_missing_simulated_details_stay_unknown_without_received_time_inference(self):
        source = message(body="This is a simulated test notification for an unplanned TPU power capacity event. "
                              "TPU workloads may be shed within the next 5-30 minutes.")
        facts = normalize_power_details({"affected_instances": 32, "start_time": "2026-10-04T00:00:00+08:00",
                                         "duration_minutes": 30, "evidence": {}}, source, {"priority": "P0"})
        self.assertTrue(is_simulated_power_notice(source))
        self.assertEqual(facts["start_window_minutes"], {"min": 5, "max": 30})
        for field in ("start_time", "end_time", "duration_minutes", "affected_cells", "affected_racks", "affected_instances"):
            self.assertIsNone(facts[field])
        self.assertEqual(facts["zones"], [])
        self.assertEqual(facts["regions"], [])


if __name__ == "__main__":
    unittest.main()
