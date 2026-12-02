"""Every facility power-risk email maps to the single supported P0 workflow."""
import json
import unittest
from pathlib import Path

from monitor.classifier import Classifier


FIXTURE = json.loads((Path(__file__).parent / 'fixtures' /
                     'forwarded_planned_power_notice.json').read_text(encoding='utf-8'))


def message(**changes):
    return {**FIXTURE, **changes}


class ForwardedPowerClassificationTests(unittest.TestCase):
    def test_power_risk_transport_subject_with_maintenance_body_stays_p0(self):
        for subject in (FIXTURE['subject'], 'Re: ' + FIXTURE['subject'],
                        '[ALERT AUTO-FORWARD] emergency TPU power outage'):
            with self.subTest(subject=subject):
                result = Classifier().classify(message(subject=subject), ['allowed@example.test'])
                self.assertEqual(result['priority'], 'P0')

    def test_planning_words_never_change_power_risk_priority(self):
        for subject, body in (
            ('Google TPU scheduled power outage', 'The interruption will take place next week.'),
            ('Google TPU planned power curtailment', 'Save training checkpoints.'),
            ('谷歌 TPU 计划性断电通知', '预计中断4小时。'),
            ('TPU status', 'A planned power outage will affect Cloud TPU resources.'),
        ):
            with self.subTest(subject=subject):
                self.assertEqual(Classifier().classify(message(subject=subject, body=body))['priority'], 'P0')

    def test_actual_power_emergency_and_planned_repair_both_stay_p0(self):
        for impact in ('An unexpected power failure is taking TPU racks offline now.',
                       'TPU racks have lost power. Scheduled power restoration starts tonight.',
                       'The TPU facility suffered a power failure.',
                       '供电已中断，计划恢复供电，恢复时间未知。',
                       'We are actively responding to a curtailment request. All capacity optimized '
                       'workloads may be shed within the next 5-30 minutes.'):
            with self.subTest(impact=impact):
                result = Classifier().classify(message(body=FIXTURE['body'] + '\n' + impact),
                                               ['allowed@example.test'])
                self.assertEqual(result['priority'], 'P0')

    def test_maintenance_without_facility_power_risk_is_not_a_notice(self):
        for subject, body in (
            ('Google TPU scheduled hardware maintenance', 'Routine host replacement next week.'),
            ('Google Cloud planned software release', 'The new dashboard launches next week.'),
            ('TPU status', 'There is no facility power outage.'),
        ):
            with self.subTest(subject=subject):
                self.assertIsNone(Classifier().classify(message(subject=subject, body=body)))


if __name__ == '__main__':
    unittest.main()
