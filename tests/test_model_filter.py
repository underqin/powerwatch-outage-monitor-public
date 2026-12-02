"""Synthetic support-case prefilter tests; no mailbox, credentials or network."""

import copy
import unittest

from monitor.model_filter import SUPPORT_SKIP_REASON, model_skip_reason


def support_message(**changes):
    return {
        "subject": "Google Cloud Support 76012345: Your GCP customer has a critical problem with their Google Cloud Project",
        "sender": "Google Cloud Support via Support Team <synthetic@example.test>",
        "body": "Google Cloud Platform Support\nAn open case (#76012345) needs follow-up.\n"
                "Abusive activity has been contained.\nref:_example:ref\nGoogle Cloud Support",
        **changes,
    }


class ModelFilterTests(unittest.TestCase):
    def test_each_exact_allowlisted_sender_keeps_support_mail_model_inspection(self):
        config = {'sender_filter_enabled': True,
                  'allowed_senders': ['sender-4@example.test', 'sender-3@example.test']}
        for sender in ('Synthetic TAM <sender-4@example.test>', 'Synthetic Forwarder <sender-3@example.test>'):
            for changes in ({}, {'body': ''}, {'body_complete': False},
                            {'body': 'The feed serving all accelerator cabinets tripped.'}):
                with self.subTest(sender=sender, changes=changes):
                    self.assertIsNone(model_skip_reason(support_message(sender=sender, **changes), config=config))

    def test_disabled_or_absent_sender_filter_keeps_existing_support_cost_filter(self):
        sample = support_message(sender='sender-4@example.test')
        for config in (None, {}, {'sender_filter_enabled': False,
                                 'allowed_senders': ['sender-4@example.test']}):
            with self.subTest(config=config):
                self.assertEqual(model_skip_reason(sample, config=config), SUPPORT_SKIP_REASON)

    def test_display_spoofs_multiple_from_and_invalid_scope_do_not_gain_exemption(self):
        config = {'sender_filter_enabled': True, 'allowed_senders': ['sender-4@example.test']}
        for sender in ('"sender-4@example.test" <other@example.test>',
                       'sender-4@example.test, other@example.test',
                       'Team: sender-4@example.test;', 'sender-6@example.test',
                       'sender-3@example.test'):
            with self.subTest(sender=sender):
                self.assertEqual(model_skip_reason(support_message(sender=sender), config=config), SUPPORT_SKIP_REASON)
        for invalid in ({'sender_filter_enabled': True, 'allowed_senders': []},
                        {'sender_filter_enabled': True, 'allowed_senders': ['not-an-address']}):
            with self.subTest(config=invalid):
                self.assertEqual(model_skip_reason(support_message(sender='sender-4@example.test'),
                                                   config=invalid), SUPPORT_SKIP_REASON)

    def test_physical_feed_trip_is_preserved_outside_allowlist_cost_policy(self):
        self.assertIsNone(model_skip_reason(support_message(
            body='The feed serving all accelerator cabinets tripped. All workloads will be taken offline.')))

    def test_numbered_google_support_case_and_third_party_replies_skip(self):
        for prefix in ("", "Re: ", "RE: Re: ", "Fwd: ", "FW: Re: "):
            with self.subTest(prefix=prefix):
                message = support_message(subject=prefix + support_message()["subject"],
                                          sender="Synthetic External Reply <reply@example.test>",
                                          body="Thanks, the abusive activity has been contained. Regards.")
                self.assertEqual(model_skip_reason(message), SUPPORT_SKIP_REASON)

    def test_case_number_requires_google_support_context(self):
        for context in ("body", "subject", "sender"):
            with self.subTest(context=context):
                message = {"subject": "[Case #90000123] ACTION REQUIRED: Suspicious Activity (Phishing)",
                           "sender": "Synthetic Support <support@example.test>",
                           "body": "Please investigate and confirm that the activity has been contained."}
                message[context] += "\nGoogle Cloud Platform Support"
                self.assertEqual(model_skip_reason(message), SUPPORT_SKIP_REASON)
        other_case = {"subject": "[Case #90000123] ACTION REQUIRED", "sender": "OpenAI Support <support@example.test>",
                      "body": "An unrelated support issue requires attention."}
        self.assertIsNone(model_skip_reason(other_case))

    def test_body_case_signature_supports_followup_without_numbered_subject(self):
        message = support_message(subject="Re: Please provide an update",
                                  body="We have an open case (#90000123).\nGoogle Cloud Platform Support\nref:_example:ref")
        self.assertEqual(model_skip_reason(message), SUPPORT_SKIP_REASON)

    def test_ordinary_case_number_formats_require_support_context(self):
        for reference in ("Case Number: 90000123", "Case ID 90000123", "Case #90000123", "open case (#90000123)"):
            with self.subTest(reference=reference):
                message = support_message(subject=reference, body="Google Cloud Support: please confirm closure.")
                self.assertEqual(model_skip_reason(message), SUPPORT_SKIP_REASON)

    def test_google_sender_or_support_name_without_case_evidence_does_not_skip(self):
        for subject in ("Google Cloud Support update", "Google Cloud product announcement", "Support follow-up"):
            with self.subTest(subject=subject):
                self.assertIsNone(model_skip_reason(support_message(subject=subject, body="Please review the update.")))

    def test_generic_critical_security_and_service_disruption_remain_support_cases(self):
        for body in ("Critical problem with the Google Cloud Project.", "Suspicious security activity was contained.",
                     "We have resolved the software service disruption.", "This is an automatically closed duplicate case.",
                     "Thanks. Regards, Synthetic Engineer"):
            with self.subTest(body=body):
                self.assertEqual(model_skip_reason(support_message(body=body)), SUPPORT_SKIP_REASON)

    def test_any_rule_event_keeps_model_inspection(self):
        for result in ({"priority": "P0"}, {"category": "疑似停电"}):
            with self.subTest(result=result):
                self.assertIsNone(model_skip_reason(support_message(), result))

    def test_power_risk_anywhere_in_support_thread_takes_precedence(self):
        for risk in (
            "Power issue in the facility.", "There is a power supply failure.", "A possible outage is under investigation.",
            "Electricity availability is constrained.", "A curtailment request is being processed.",
            "Capacity optimized workloads may be shed.", "Load-shedding may affect this zone.",
            "This data center is de-energized.", "A brownout affected the site.", "TPU racks have lost facility power.",
            "TPU racks have lost supply.", "The TPU hardware will be shut down.",
            "谷歌TPU机房供电异常。", "TPU机柜掉电。", "資料中心供電中斷，機櫃失電。",
            "We confirmed no power outage, but are still investigating the TPU impact.",
        ):
            with self.subTest(risk=risk):
                self.assertIsNone(model_skip_reason(support_message(body="Google Cloud Support\n" + risk)))
                self.assertIsNone(model_skip_reason(support_message(subject=support_message()["subject"] + " — " + risk)))

    def test_quoted_and_late_body_risks_are_not_stripped_or_truncated(self):
        for prefix in ("> Previous message: ", "Quoted old incident: "):
            with self.subTest(prefix=prefix):
                self.assertIsNone(model_skip_reason(support_message(body="Routine support update.\n" + prefix + "TPU power issue.")))
        self.assertIsNone(model_skip_reason(support_message(body="x" * 17000 + "\nA curtailment request may affect TPU workloads.")))

    def test_electrical_equipment_and_indirect_supply_failures_keep_model_path(self):
        for body in (
            "Due to a tripped circuit breaker, all TPU racks have lost mains supply. Please checkpoint immediately.",
            "The utility supply to the Google data center has failed. All TPU racks will be disconnected in 20 minutes.",
            "Grid failure at the Google TPU facility: all capacity-optimized workloads will be dropped in 20 minutes.",
            "The PDU feeding this TPU cell has failed.",
            "The UPS cannot sustain this TPU facility.",
            "A generator fault may affect this Google data center.",
            "All TPU racks will lose supply within 20 minutes.",
            "The TPU facility will be disconnected shortly.",
            "Capacity-optimized workloads will be dropped in 20 minutes.",
        ):
            with self.subTest(body=body):
                self.assertIsNone(model_skip_reason(support_message(
                    subject="Google Cloud Support 12345678: TPU incident update", body=body)))

    def test_missing_invalid_or_potentially_truncated_body_defaults_to_model(self):
        for body in (None, "", "   ", 123, "x" * 24000, "x" * 25000):
            with self.subTest(body_type=type(body).__name__):
                self.assertIsNone(model_skip_reason(support_message(body=body)))
        missing = support_message()
        missing.pop("body")
        self.assertIsNone(model_skip_reason(missing))
        self.assertIsNone(model_skip_reason(None))
        self.assertIsNone(model_skip_reason(support_message(body_complete=False)))
        self.assertEqual(model_skip_reason(support_message(body_complete=True)), SUPPORT_SKIP_REASON)
        self.assertEqual(model_skip_reason(support_message(body="x" * 23999)), SUPPORT_SKIP_REASON)

    def test_reason_is_fixed_and_input_is_unchanged(self):
        message = support_message()
        original = copy.deepcopy(message)
        reason = model_skip_reason(message)
        self.assertEqual(reason, SUPPORT_SKIP_REASON)
        self.assertNotIn("76012345", reason)
        self.assertNotIn("synthetic@example.test", reason)
        self.assertEqual(message, original)


if __name__ == "__main__":
    unittest.main()
