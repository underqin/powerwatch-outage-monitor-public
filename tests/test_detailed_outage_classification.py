"""Regression coverage for a synthetic outage example."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from monitor.classifier import Classifier, current_notice_resolved
from monitor.llm import ModelClassifier, PROMPT


FIXTURE = json.loads((Path(__file__).parent / 'fixtures' / 'detailed_outage.json').read_text())


def message(**changes):
    return {**{key: FIXTURE[key] for key in ('subject', 'sender', 'body')}, **changes}


def model_result(**changes):
    return {'is_notice': True, 'priority': 'P0', 'category': '突发停电',
            'reason': '突发机房供电中断已造成机柜停机，预计稍后恢复',
            'needs_review': False, 'resolved': False, **changes}


def classify_model(result, sample=None):
    response = {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(result)}}]}
    classifier = ModelClassifier({'base_url':'https://model.example.test/v1', 'api_key':'not-real', 'model':'test'})
    with patch('monitor.llm.request_json', return_value=response):
        return classifier.classify(sample or message())


class DetailedOutageClassifierTests(unittest.TestCase):
    def test_synthetic_sample_is_active_p0_and_future_fully_restored_not_resolved(self):
        result = Classifier().classify(message())
        self.assertEqual(result['priority'], 'P0')
        self.assertEqual(result['status'], 'new')
        self.assertFalse(result['needs_review'])
        self.assertFalse(current_notice_resolved(message()))

    def test_scheduled_negations_stay_unplanned_even_without_emergency_keyword(self):
        for subject, body in (
            ('Google TPU power outage not scheduled', 'Facility power lost.'),
            ('Google TPU power issue not planned', 'Facility power lost.'),
            ('Google TPU power outage', 'This outage is not part of scheduled maintenance.'),
            ('谷歌 TPU 非计划性断电', '机房供电中断。'),
        ):
            with self.subTest(subject=subject):
                result = Classifier().classify(message(subject=subject, body=body))
                self.assertEqual(result['priority'], 'P0')

    def test_future_or_in_progress_recovery_never_closes_outage(self):
        for body in (
            'Expected restoration time is 21:12 CEST.',
            'Engineering teams are working to restore power.',
            'We will provide updates until power and TPU capacity have been fully restored.',
            'Power is expected to be restored in three hours.',
            'Once power has been restored, jobs can resume.',
            'Power has not yet been restored.',
            'The previous incident was fully restored yesterday. The current unplanned power outage has already resulted in shutdown.',
            '供电预计将在三小时后恢复。',
            '当前供电尚未恢复。',
        ):
            with self.subTest(body=body):
                sample = message(subject='Google TPU power issue', body=body)
                self.assertFalse(current_notice_resolved(sample))
                self.assertEqual(Classifier().classify(sample)['status'], 'new')

    def test_affirmative_completed_recovery_is_recognized(self):
        for subject, body in (
            ('Resolved: Google TPU power issue', 'Previous emergency shutdown.'),
            ('Google TPU power issue', 'Power has now been fully restored.'),
            ('Google TPU power issue', 'This was not scheduled, but power has now been restored.'),
            ('Google TPU power issue', '机房供电已恢复。'),
        ):
            with self.subTest(body=body):
                self.assertTrue(current_notice_resolved(message(subject=subject, body=body)))

    def test_explicit_lost_supply_and_tripped_physical_feed_are_p0(self):
        for body in (
            'TPU racks have lost power. Please stop all workloads immediately.',
            'All TPU racks lost facility electricity and will be unavailable.',
            'TPU racks will lose mains supply in 20 minutes.',
            'The utility supply has failed at the TPU facility.',
            'Electrical supply failure affects the Google data center.',
            'A failure in the electrical supply is taking multiple TPU racks offline.',
            'The feed serving all accelerator cabinets tripped. All workloads will be taken offline.',
            '机柜全部掉电，训练会停，恢复时间未知。',
            'TPU 機櫃失電，恢復時間未知。',
        ):
            with self.subTest(body=body):
                sample = message(subject='Incident update', sender='sender-4@example.test', body=body)
                result = Classifier().classify(sample, ['sender-4@example.test'])
                self.assertIsNotNone(result)
                self.assertEqual(result['priority'], 'P0')
                self.assertEqual(result['status'], 'new')

    def test_new_supply_terms_do_not_turn_denials_or_personal_power_into_p0(self):
        for subject, body in (
            ('TPU status', 'No TPU racks have lost power.'),
            ('TPU status', 'TPU racks have not lost facility electricity.'),
            ('TPU status', 'TPU racks will not lose mains supply.'),
            ('TPU状态', '机柜没有掉电。'),
            ('TPU状态', '机柜未曾失电。'),
            ('Laptop status', 'My laptop lost power due to its battery.'),
            ('Google Cloud software update', 'The network feed serving application workers tripped.'),
            ('TPU hardware procurement update', 'We lost supply of replacement TPU boards because the vendor discontinued this component. Existing capacity and facility power are unaffected.'),
        ):
            with self.subTest(body=body):
                self.assertIsNone(Classifier().classify(message(subject=subject, body=body)))

    def test_negated_relationship_to_planned_maintenance_stays_p0(self):
        for clause in ('not related to scheduled maintenance', 'not associated with scheduled maintenance',
                       'not a part of scheduled maintenance', 'not due to planned maintenance',
                       'not caused by a scheduled outage', 'unrelated to scheduled maintenance'):
            with self.subTest(clause=clause):
                result = Classifier().classify(message(subject='Google TPU power outage',
                                                       body='This outage is ' + clause + '.'))
                self.assertEqual(result['priority'], 'P0')

    def test_planned_recovery_does_not_make_actual_power_failure_planned(self):
        for clause in ('Engineers have planned a recovery operation for later tonight.',
                       'Scheduled power restoration will begin tonight.',
                       'Repairs are scheduled for tonight.',
                       '计划恢复供电，恢复时间未知。'):
            with self.subTest(clause=clause):
                result = Classifier().classify(message(subject='TPU power failure',
                    body='The TPU facility suffered a power failure. ' + clause))
                self.assertEqual(result['priority'], 'P0')

    def test_unrelated_planned_software_release_does_not_downgrade_power_outage(self):
        for body in ('TPU racks have lost power. A planned software release has been postponed.',
                     'TPU racks have lost facility electricity; a scheduled software update will be postponed.',
                     'TPU racks have lost power. A planned product launch is being reviewed.'):
            with self.subTest(body=body):
                result = Classifier().classify(message(subject='TPU power outage update', body=body))
                self.assertEqual(result['priority'], 'P0')

    def test_planning_language_never_removes_explicit_power_risk(self):
        for subject, body in (
            ('TPU scheduled power outage', 'Planned window'),
            ('Google TPU power outage', 'Scheduled window starts next week.'),
            ('Google TPU power outage', 'This is planned maintenance next week.'),
            ('Google TPU planned power curtailment', 'Supply will be interrupted during the planned window.'),
        ):
            with self.subTest(subject=subject, body=body):
                self.assertEqual(Classifier().classify(message(subject=subject, body=body))['priority'], 'P0')

    def test_power_risk_is_p0_and_ordinary_maintenance_remains_non_notice(self):
        for sender in ('sender-4@example.test', 'sender-3@example.test'):
            for subject, body, expected in (
                ('TPU scheduled power outage', 'A planned power interruption will occur next week.', 'P0'),
                ('Power issue', 'A scheduled power outage will affect TPU racks in five days.', 'P0'),
                ('TPU maintenance notice', 'Physical host hardware replacement is scheduled next week.', None),
                ('TPU hardware maintenance', 'Routine hardware replacement requires a scheduled shutdown.', None),
            ):
                with self.subTest(sender=sender, subject=subject):
                    sample = message(sender=sender, subject=subject, body=body)
                    result = Classifier().classify(sample, [sender])
                    self.assertEqual(result['priority'] if result else None, expected)

    def test_urgent_current_impact_overrides_planned_subject(self):
        for body in (
            'An unexpected facility power failure is taking TPU racks offline now.',
            'We are actively responding to a curtailment request. All capacity optimized '
            'workloads may be shed within the next 5-30 minutes.',
        ):
            with self.subTest(body=body):
                sample = message(subject='TPU scheduled power outage update', body=body)
                self.assertEqual(Classifier().classify(sample)['priority'], 'P0')

    def test_generic_software_and_network_emergencies_are_not_power_rule_notices(self):
        for subject, body in (
            ('Google TPU software error', 'An unexpected shutdown occurred after a TPU driver update.'),
            ('Emergency TPU software rollback', 'TPU VM unavailable after software update.'),
            ('Google TPU network incident', 'An unexpected network interruption has occurred.'),
            ('Google TPU status', 'There is no facility power outage.'),
        ):
            with self.subTest(subject=subject):
                self.assertIsNone(Classifier().classify(message(subject=subject, body=body)))

    def test_facility_power_denials_still_preserve_mixed_real_risk_and_simulations(self):
        for body in (
            'There is no facility power outage in zone a, but TPU racks in zone b have lost power.',
            'This is a simulated test notification only. No actual facility power outage. '
            'This simulated TPU power outage will require emergency shutdown in 20 minutes.',
        ):
            with self.subTest(body=body):
                sample = message(subject='TPU infrastructure status', body=body)
                self.assertEqual(Classifier().classify(sample)['priority'], 'P0')

    def test_disaster_physical_shutdown_or_evacuation_still_triggers_p0(self):
        for body in (
            'A flood is affecting the Google data center. TPU racks will be shut down within 20 minutes.',
            'A wildfire requires evacuation of the Google data center and an emergency shutdown of TPU capacity.',
            '谷歌机房发生洪水，需要疏散人员并关闭电源。',
        ):
            with self.subTest(body=body):
                self.assertEqual(Classifier().classify(message(subject='Google TPU incident', body=body))['priority'], 'P0')

    def test_partial_recovery_cannot_close_remaining_power_impact(self):
        for subject, body in (
            ('TPU power outage update', 'Power has been restored to 2 racks, but 42 TPU racks remain without power.'),
            ('Resolved: TPU power outage', 'Power is restored in europe-west4-a. TPU racks in europe-west4-b remain without facility supply.'),
            ('TPU power issue', 'Service is restored partially; most TPU racks still have no power.'),
            ('TPU partial power restoration', 'Power is restored to some racks. Other racks remain unavailable.'),
            ('TPU power issue', 'Power has been restored to only 2 racks.'),
            ('TPU power issue', 'Power has been restored in one zone. The outage remains ongoing in another zone.'),
            ('TPU机房电力故障', '部分供电已恢复，剩余机柜仍失电。'),
            ('TPU机房电力故障', '供电已恢复，部分机柜尚未恢复。'),
            ('Urgent TPU power issue update', 'Power has been restored to asia-northeast1-b. TPU racks in asia-northeast1-c are still offline due to the unplanned power outage.'),
            ('Resolved: TPU power outage', 'Power has been restored to asia-northeast1-b. TPU racks in asia-northeast1-c remain powered off due to the power event.'),
            ('TPU power outage update', 'Power has been restored in one zone. TPU racks in the other zone are still shut down because facility supply is unavailable.'),
        ):
            with self.subTest(body=body):
                sample = message(subject=subject, body=body)
                self.assertFalse(current_notice_resolved(sample))
                result = Classifier().classify(sample)
                self.assertIsNotNone(result)
                self.assertEqual(result['priority'], 'P0')
                self.assertEqual(result['status'], 'new')


class DetailedOutageModelTests(unittest.TestCase):
    def test_model_cannot_mark_future_update_promise_as_resolved(self):
        result = classify_model(model_result(resolved=True))
        self.assertFalse(result['resolved'])
        self.assertFalse(result['needs_review'])

    def test_model_false_resolved_corrected_for_source_completed_recovery(self):
        result = classify_model(model_result(resolved=False), message(subject='Resolved: TPU power issue', body='Power has been fully restored.'))
        self.assertTrue(result['resolved'])

    def test_model_completed_recovery_cannot_close_partial_outage(self):
        sample = message(subject='TPU power outage update',
            body='Power has been restored to 2 racks, but 42 TPU racks remain without power.')
        result = classify_model(model_result(resolved=True), sample)
        self.assertFalse(result['resolved'])

    def test_vm_may_word_does_not_downgrade_already_occurred_power_outage(self):
        result = classify_model(model_result(power_details={'certainty':'possible', 'occurrence':'expected',
                            'cells':['6'], 'affected_racks':None, 'affected_instances':None}))
        details = result['power_details']
        self.assertEqual(details['certainty'], 'confirmed')
        self.assertEqual(details['occurrence'], 'occurred')
        self.assertEqual(details['cells'], [])
        self.assertEqual(details['affected_cells'], 6)
        self.assertEqual(details['affected_racks'], 24)
        self.assertEqual(details['affected_instances'], 192)
        self.assertFalse(result['resolved'])

    def test_prompt_requests_estimated_fact_extraction_and_ambiguous_timezone_rejection(self):
        for marker in ('affected_cells', 'regions', 'occurrence', 'start_time_estimated', 'end_time_estimated',
                       'duration_estimated', 'affected_racks_estimated', 'affected_instances_estimated',
                       'CEST', 'CET', '含混 CST', 'approximately 42 racks', '336 TPU VM instances'):
            self.assertIn(marker, PROMPT)
        self.assertIn('“working to restore”', PROMPT)
        self.assertIn('resolved=false', PROMPT)
        self.assertIn('相邻的标题和下一行具体值', PROMPT)


if __name__ == '__main__':
    unittest.main()
