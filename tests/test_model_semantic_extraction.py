"""Model evidence travels into the first customer snapshots; all I/O is synthetic."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from monitor.classifier import Classifier
from monitor.customer_api import project_alert
from monitor.llm import ModelClassifier
from monitor.power_notice import empty_power_details, extract_power_details, normalize_power_details
from monitor.store import Store


LOSS = 'The Google facility lost power.'
DURATION = 'This interruption will last four hours.'


def source(body=LOSS + ' ' + DURATION):
    return {'id': 'semantic-m1', 'thread_id': 'semantic-t1', 'subject': 'Power issue',
            'sender': 'synthetic@example.test', 'received_at': '2026-10-13T07:58:00+00:00',
            'body': body, 'labels': ['INBOX'], 'demo': False}


def claims(**changes):
    return {'event_type': 'power_outage', 'certainty': 'confirmed', 'occurrence': 'occurred',
            'duration_minutes': 240, 'evidence': {
                'event_type': LOSS, 'certainty': LOSS, 'occurrence': LOSS,
                'duration_minutes': DURATION}, **changes}


def model_response(details):
    result = {'is_notice': True, 'priority': 'P0', 'category': '突发停电',
              'reason': '机房已失去供电，原文明确持续四小时。', 'needs_review': False,
              'resolved': False, 'power_details': details}
    return {'choices': [{'finish_reason': 'stop', 'message': {
        'content': json.dumps(result, ensure_ascii=False)}}]}


class ModelSemanticExtractionTests(unittest.TestCase):
    def normalize(self, details=None, message=None):
        return normalize_power_details(claims() if details is None else details,
                                       source() if message is None else message,
                                       {'is_notice': True, 'priority': 'P0'})

    def test_model_fills_unknown_semantics_and_written_duration_with_literal_evidence(self):
        baseline = extract_power_details(source())
        self.assertEqual((baseline['certainty'], baseline['occurrence']), ('unknown', 'unknown'))
        self.assertIsNone(baseline['duration_minutes'])
        result = self.normalize()
        self.assertEqual((result['event_type'], result['certainty'], result['occurrence']),
                         ('power_outage', 'confirmed', 'occurred'))
        self.assertEqual(result['duration_minutes'], 240)
        self.assertIsNone(result['start_time'])
        self.assertIsNone(result['end_time'])
        self.assertFalse(result['resolution_known'])

    def test_fabricated_or_mismatched_model_claims_are_not_accepted(self):
        bad = claims(duration_minutes=900, evidence={key: 'Invented power outage lasting fifteen hours.'
                                                    for key in claims()['evidence']})
        self.assertEqual(self.normalize(bad), extract_power_details(source()))
        self.assertIsNone(self.normalize(claims(duration_minutes=900))['duration_minutes'])

    def test_cropped_conditional_or_negated_loss_cannot_become_confirmed(self):
        for body, quote in (
            ('If the Google facility lost power, contact support.', 'the Google facility lost power'),
            ('The Google facility has not lost power.', 'lost power'),
            ('The Google facility may have lost power.', 'lost power'),
            ('No TPU racks lost power.', 'lost power'),
            ('Neither Google facility lost power.', 'lost power'),
            ('The Google facility is not currently losing power.', 'losing power'),
            ('Previously, the Google facility lost power.', 'the Google facility lost power'),
            ('When the Google facility lost power, this exercise would start.', 'the Google facility lost power'),
        ):
            with self.subTest(body=body):
                details = claims(evidence={key: quote for key in ('event_type', 'certainty', 'occurrence')})
                result = self.normalize(details, source(body))
                self.assertNotEqual(result['certainty'], 'confirmed')
                self.assertNotEqual(result['occurrence'], 'occurred')

    def test_future_recovery_does_not_create_completed_outage_or_duration(self):
        body = 'The Google facility expects power to be restored in four hours.'
        details = claims(evidence={key: body for key in claims()['evidence']})
        result = self.normalize(details, source(body))
        self.assertEqual(result['certainty'], 'unknown')
        self.assertEqual(result['occurrence'], 'unknown')
        self.assertIsNone(result['duration_minutes'])
        self.assertFalse(result['resolution_known'])

    def test_multi_sentence_model_quote_and_new_outage_wording_can_fill_unknowns(self):
        body = 'The Google facility is experiencing a blackout. Engineers are investigating.'
        details = claims(evidence={key: body for key in ('event_type', 'certainty', 'occurrence')})
        result = self.normalize(details, source(body))
        self.assertEqual((result['event_type'], result['certainty'], result['occurrence']),
                         ('power_outage', 'confirmed', 'occurred'))

    def test_raw_model_cannot_close_event_on_future_recovery_promise(self):
        message = source(LOSS + ' Engineers expect power to be restored in four hours.')
        raw = model_response(claims())
        parsed = json.loads(raw['choices'][0]['message']['content'])
        parsed['resolved'] = True
        raw['choices'][0]['message']['content'] = json.dumps(parsed)
        config = {'model': 'synthetic-model', 'base_url': 'https://example.test/v1', 'api_key': 'synthetic'}
        with patch('monitor.llm.request_json', return_value=raw):
            result = ModelClassifier(config).classify(message)
        self.assertFalse(result['resolved'])
        self.assertEqual(result['power_details']['occurrence'], 'occurred')
        self.assertIsNone(result['power_details']['duration_minutes'])

    def test_literal_source_actual_state_wins_over_model_possible_or_expected(self):
        message = source('TPU racks have lost power. This interruption will last four hours.')
        details = claims(certainty='possible', occurrence='expected', evidence={
            'certainty': 'TPU racks have lost power.', 'occurrence': 'TPU racks have lost power.',
            'duration_minutes': DURATION})
        result = self.normalize(details, message)
        self.assertEqual((result['certainty'], result['occurrence']), ('confirmed', 'occurred'))

    def test_independent_word_number_and_unit_validation_is_bounded(self):
        for phrase, minutes in (('four hours', 240), ('twenty-four minutes', 24),
                                ('one hundred and five minutes', 105), ('an hour', 60)):
            with self.subTest(phrase=phrase):
                quote = 'Estimated interruption duration: ' + phrase
                message = source(LOSS + ' ' + quote)
                result = self.normalize({'duration_minutes': minutes, 'evidence': {'duration_minutes': quote}}, message)
                self.assertEqual(result['duration_minutes'], minutes)
                self.assertTrue(result['duration_estimated'])
                wrong = self.normalize({'duration_minutes': minutes + 1, 'evidence': {'duration_minutes': quote}}, message)
                self.assertIsNone(wrong['duration_minutes'])

    def test_ranges_non_duration_counts_and_conditional_duration_are_not_guessed(self):
        for quote in ('This interruption will last four to five hours.',
                      'This interruption will last four hours and fifteen minutes.',
                      'Four hours of training precede the power outage.',
                      'If the interruption happens, it will last four hours.'):
            with self.subTest(quote=quote):
                result = self.normalize({'duration_minutes': 240, 'evidence': {'duration_minutes': quote}},
                                        source(LOSS + ' ' + quote))
                self.assertIsNone(result['duration_minutes'])

    def test_non_notice_remains_empty_and_time_claims_still_require_explicit_timezone(self):
        self.assertEqual(normalize_power_details(claims(), source(), {'is_notice': False}), empty_power_details())
        quote = 'Start time: 2026-10-16 10:00 AM'
        result = self.normalize({'start_time': '2026-10-16T10:00:00+08:00',
                                 'evidence': {'start_time': quote}}, source(LOSS + '\n' + quote))
        self.assertIsNone(result['start_time'])
        self.assertEqual(result['start_time_text'], '2026-10-16 10:00')

    def test_raw_model_response_reaches_first_bot_and_customer_api_snapshots(self):
        message = source()
        raw = model_response(claims())
        original = copy.deepcopy(raw)
        config = {'model': 'synthetic-model', 'base_url': 'https://example.test/v1', 'api_key': 'synthetic'}
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'monitor.sqlite3')
            self.addCleanup(store.db.close)
            rule = Classifier().classify(message)
            store.record(message, rule, model_enabled=True)
            store.outbox_route(['synthetic-bot'])
            self.assertIsNone(store.outbox_job('synthetic-bot'))
            self.assertEqual(store.publish_customer_alerts(project_alert), 0)
            with patch('monitor.llm.request_json', return_value=raw) as request:
                result = ModelClassifier(config).classify(message)
            self.assertEqual(raw, original)
            self.assertEqual(request.call_count, 2)
            self.assertLessEqual(request.call_args.kwargs['timeout'], 15)
            store.model_finish(store.model_job(), result)
            bot = store.outbox_job('synthetic-bot')
            self.assertIsNotNone(bot)
            payload = json.loads(bot['payload'])
            self.assertEqual(payload['power_details']['duration_minutes'], 240)
            self.assertEqual(payload['power_details']['occurrence'], 'occurred')
            self.assertEqual(payload['power_details']['certainty'], 'confirmed')
            self.assertIn('**维护总时长：** 4小时', payload['customer_notice']['message'])
            self.assertEqual(store.publish_customer_alerts(project_alert), 1)
            api = store.customer_alerts()['items'][0]['payload']
            self.assertEqual(api['duration_minutes'], 240)
            self.assertIn('**维护总时长：** 4小时', api['message_markdown'])
            self.assertEqual(store.publish_customer_alerts(project_alert), 0)


if __name__ == '__main__':
    unittest.main()
