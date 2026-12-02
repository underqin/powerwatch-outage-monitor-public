"""Allowlist behavior against synthetic From headers and temporary settings."""

import copy
import json
import tempfile
import unittest
from pathlib import Path

from monitor.config import DEFAULTS, load_config, validate_config
from monitor.sender_filter import SENDER_SKIP_REASON, sender_address, sender_skip_reason
from monitor.model_filter import model_skip_reason


CONFIG = {"sender_filter_enabled": True, "allowed_senders": ["oncall@example.test"]}


class SenderFilterConfigurationTests(unittest.TestCase):
    def test_old_configuration_defaults_to_disabled_empty_allowlist(self):
        config = validate_config({"poll_seconds": 30, "trusted_senders": ["TAM@example.test"]})
        self.assertFalse(config["sender_filter_enabled"])
        self.assertEqual(config["allowed_senders"], [])
        self.assertEqual(config["trusted_senders"], ["tam@example.test"])
        self.assertFalse(DEFAULTS["sender_filter_enabled"])
        self.assertEqual(DEFAULTS["allowed_senders"], [])

    def test_addresses_trim_lowercase_deduplicate_and_sort(self):
        config = validate_config({"sender_filter_enabled": True,
                                  "allowed_senders": [" Zulu@EXAMPLE.TEST ", "oncall@example.test", "ONCALL@EXAMPLE.TEST"]})
        self.assertEqual(config["allowed_senders"], ["oncall@example.test", "zulu@example.test"])

    def test_enabled_requires_at_least_one_address_and_boolean_flag(self):
        with self.assertRaises(ValueError):
            validate_config({"sender_filter_enabled": True, "allowed_senders": []})
        for flag in ("true", 1, None, []):
            with self.subTest(flag=flag), self.assertRaises(ValueError):
                validate_config({"sender_filter_enabled": flag, "allowed_senders": ["oncall@example.test"]})
        self.assertEqual(validate_config({"sender_filter_enabled": False})["allowed_senders"], [])

    def test_allowlist_limit_and_invalid_mailboxes_are_rejected(self):
        addresses = [f"user{index}@example.test" for index in range(100)]
        self.assertEqual(len(validate_config({"allowed_senders": addresses})["allowed_senders"]), 100)
        with self.assertRaises(ValueError):
            validate_config({"allowed_senders": addresses + ["extra@example.test"]})
        invalid = ("not-email", "oncall@localhost", "oncall@example..test", "oncall@-example.test", ".oncall@example.test",
                   "on..call@example.test", "Synthetic <oncall@example.test>", "oncall@example.test,other@example.test",
                   "oncall@example.test\nBcc: other@example.test", None, "x" * 65 + "@example.test")
        for address in invalid:
            with self.subTest(address=address), self.assertRaises(ValueError):
                validate_config({"allowed_senders": [address]})
        for value in (None, "oncall@example.test", {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_config({"allowed_senders": value})

    def test_settings_loading_is_backward_compatible_and_has_no_shared_lists(self):
        with tempfile.TemporaryDirectory() as directory:
            first = load_config(directory)
            first["allowed_senders"].append("temporary@example.test")
            self.assertEqual(load_config(directory)["allowed_senders"], [])
            path = Path(directory) / "settings.json"
            path.write_text(json.dumps({"poll_seconds": 45}), encoding="utf-8")
            loaded = load_config(directory)
            self.assertEqual(loaded["poll_seconds"], 45)
            self.assertFalse(loaded["sender_filter_enabled"])
            self.assertEqual(loaded["allowed_senders"], [])


class SenderFilterMatchingTests(unittest.TestCase):
    def test_disabled_does_not_filter_any_mail(self):
        for message in ({"sender": "other@example.test"}, {"sender": "invalid"}, {}, None):
            with self.subTest(message=message):
                self.assertIsNone(sender_skip_reason(message, {}))
                self.assertIsNone(sender_skip_reason(message, {"sender_filter_enabled": False}))

    def test_valid_single_mailbox_matches_case_insensitively(self):
        for value in ("ONCALL@EXAMPLE.TEST", "Synthetic On-call <oncall@example.test>",
                      '"Support, On-call" <oncall@example.test>', "oncall@example.test (Support)",
                      "=?utf-8?b?5YC854+t?= <oncall@example.test>"):
            with self.subTest(value=value):
                self.assertEqual(sender_address(value), "oncall@example.test")
                self.assertIsNone(sender_skip_reason({"sender": value}, CONFIG))

    def test_display_name_body_replyto_or_similar_domain_cannot_impersonate_allowed_sender(self):
        for value in ('"oncall@example.test" <other@example.test>', "Google Support <other@example.test>",
                      "other@oncall.example.test", "oncall@example.test.attacker.test", "different@example.test"):
            with self.subTest(value=value):
                message = {"sender": value, "body": "From: oncall@example.test\nTPU power issue.",
                           "reply_to": "oncall@example.test"}
                self.assertEqual(sender_skip_reason(message, CONFIG), SENDER_SKIP_REASON)

    def test_multiple_group_and_malformed_headers_do_not_match(self):
        for value in ("oncall@example.test,other@example.test", "oncall@example.test,oncall@example.test",
                      "Oncall: oncall@example.test;", "oncall@example.test; other@example.test", "oncall@example.test,",
                      "<oncall@example.test>junk", "oncall@example.test garbage", "", None,
                      "oncall@example.test\nFrom: other@example.test", "oncall@example.test\r\nBcc: other@example.test",
                      "oncall@localhost", "<>"):
            with self.subTest(value=value):
                self.assertIsNone(sender_address(value))
                self.assertEqual(sender_skip_reason({"sender": value}, CONFIG), SENDER_SKIP_REASON)

    def test_sender_scope_precedes_power_content_and_keeps_input_unchanged(self):
        message = {"sender": "other@example.test", "subject": "Emergency Google TPU power outage",
                   "body": "All workloads may be shed within 5 minutes."}
        original_message = copy.deepcopy(message)
        original_config = copy.deepcopy(CONFIG)
        self.assertEqual(sender_skip_reason(message, CONFIG), SENDER_SKIP_REASON)
        self.assertEqual(message, original_message)
        self.assertEqual(CONFIG, original_config)

    def test_allowlisted_support_case_still_uses_existing_model_cost_filter(self):
        message = {"sender": "Synthetic <oncall@example.test>", "subject": "Google Cloud Support 76012345: case update",
                   "body": "The security activity has been contained. Regards."}
        self.assertIsNone(sender_skip_reason(message, CONFIG))
        self.assertIsNotNone(model_skip_reason(message))
        message["body"] += "\nFacility power issue may affect TPU capacity."
        self.assertIsNone(sender_skip_reason(message, CONFIG))
        self.assertIsNone(model_skip_reason(message))

    def test_invalid_enabled_configuration_is_fail_closed_and_reason_is_fixed(self):
        for config in ({"sender_filter_enabled": True, "allowed_senders": []},
                       {"sender_filter_enabled": True, "allowed_senders": "oncall@example.test"}):
            with self.subTest(config=config):
                self.assertEqual(sender_skip_reason({"sender": "oncall@example.test"}, config), SENDER_SKIP_REASON)
        self.assertNotIn("oncall@example.test", SENDER_SKIP_REASON)


if __name__ == "__main__":
    unittest.main()
