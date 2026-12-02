"""CMS contract and real classifier/outbox regressions; no cloud calls."""
import base64
import hashlib
import hmac
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from urllib.parse import parse_qs, quote
from unittest.mock import MagicMock, patch

from monitor.aliyun_cms import ENDPOINT, AliyunCmsNotificationAdapter
from monitor.channel_config import (adapter_from_config, channel_test_payload,
    public_notification_settings, merge_notification_config, validate_channel,
    save_notification_channels)
from monitor.classifier import Classifier
from monitor.notifications import NotificationDeliveryError
from monitor.service import Monitor
from monitor.store import Store, now


def config(**changes):
    return validate_channel({'id': 'cms-test', 'name': 'CMS', 'channel': 'aliyun_cms',
        'enabled': True, 'access_key_id': 'TestAccessId', 'access_key_secret': 'TestSecret', **changes})


def response(result=None):
    value = MagicMock()
    value.status = 200
    value.read.return_value = json.dumps(result if result is not None else {'Code': '200', 'RequestId': 'request-123'}).encode()
    value.__enter__.return_value = value
    return value


def mail(identifier='p0', **changes):
    return {'id': identifier, 'thread_id': identifier, 'sender': 'sender-2@example.test',
        'subject': '[TEST] Google Cloud TPU power issue',
        'body': 'Simulated unexpected power outage. TPU workloads will be shed in us-west8-a.',
        'received_at': now(), 'labels': ['INBOX'], 'demo': False, **changes}


class CmsAdapterTests(unittest.TestCase):
    def test_wire_signature_content_and_receipt(self):
        opener = MagicMock()
        opener.open.return_value = response()
        with patch('monitor.aliyun_cms.urllib.request.build_opener', return_value=opener):
            receipt = adapter_from_config(config()).send({'priority': 'P0', 'subject': '断电 + & 测试'}, idempotency_key='stable-key')
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, ENDPOINT)
        self.assertNotIn('AccessKey', request.full_url)
        params = {k: v[0] for k, v in parse_qs(request.data.decode()).items()}
        sig = params.pop('Signature')
        canonical = '&'.join(quote(k, safe='~') + '=' + quote(v, safe='~') for k, v in sorted(params.items()))
        expected = base64.b64encode(hmac.new(b'TestSecret&', ('POST&%2F&' + quote(canonical, safe='~')).encode(), hashlib.sha1).digest()).decode()
        self.assertEqual(sig, expected)
        self.assertEqual(params['EventInfo.1.EventName'], 'PowerWatch_P0_Outage')
        self.assertEqual(params['EventInfo.1.GroupId'], '0')
        self.assertEqual(params['Action'], 'PutCustomEvent')
        self.assertEqual(json.loads(params['EventInfo.1.Content'])['message'], '断电 + & 测试')
        self.assertFalse(receipt['customer_acknowledged'])
        self.assertEqual(receipt['request_id'], 'request-123')
        self.assertNotIn('TestSecret', json.dumps(receipt))

    def test_http_200_requires_business_success_and_valid_receipt(self):
        for result in ({'Code': 'Forbidden', 'Message': 'secret-must-not-leak'}, {}, [],
                       {'Code': '200'}, {'Code': '200', 'RequestId': '<script>'}):
            with self.subTest(result=result), patch('monitor.aliyun_cms.urllib.request.build_opener') as build:
                build.return_value.open.return_value = response(result)
                with self.assertRaises(NotificationDeliveryError) as caught:
                    adapter_from_config(config()).send({'priority': 'P0'}, idempotency_key='key')
                self.assertNotIn('secret-must-not-leak', str(caught.exception))

    def test_network_and_redirect_errors_are_safe(self):
        for error in (urllib.error.URLError('secret'), TimeoutError('secret'),
                      urllib.error.HTTPError(ENDPOINT, 302, 'secret', {}, None)):
            with patch('monitor.aliyun_cms.urllib.request.build_opener') as build:
                build.return_value.open.side_effect = error
                with self.assertRaises(NotificationDeliveryError) as caught:
                    adapter_from_config(config()).send({'priority': 'P0'}, idempotency_key='key')
                self.assertNotIn('secret', str(caught.exception))

    def test_non_p0_rejected_before_network_and_explicit_test_marked(self):
        with patch('monitor.aliyun_cms.urllib.request.build_opener') as build:
            for priority in (None, 'P1', 'P2'):
                with self.assertRaises(NotificationDeliveryError):
                    adapter_from_config(config()).send({'priority': priority}, idempotency_key='key')
            build.assert_not_called()
            build.return_value.open.return_value = response()
            adapter_from_config(config()).send(channel_test_payload(), idempotency_key='test')
            params = parse_qs(build.return_value.open.call_args.args[0].data.decode())
            self.assertTrue(json.loads(params['EventInfo.1.Content'][0])['test'])

    def test_private_config_roundtrip_switch_and_validation(self):
        current = config()
        public = public_notification_settings(current)
        self.assertNotIn('TestAccessId', json.dumps(public))
        self.assertNotIn('TestSecret', json.dumps(public))
        self.assertTrue(public['has_access_key_secret'])
        updated = merge_notification_config(current, {'enabled': False, 'access_key_secret': ''})
        self.assertEqual(updated['access_key_secret'], 'TestSecret')
        self.assertIsNone(adapter_from_config(updated))
        self.assertIsInstance(adapter_from_config(updated, allow_disabled=True), AliyunCmsNotificationAdapter)
        self.assertNotIn('access_key_secret', merge_notification_config(updated, {'channel': 'webhook'}))
        for changes in ({'access_key_secret': ''}, {'cms_event_name': 'bad\nname'}, {'cms_group_id': 'bad'}):
            with self.assertRaises(ValueError):
                config(**changes)


class CmsPipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.path = self.directory / 'test.sqlite3'
        self.store = Store(self.path)
        save_notification_channels(self.directory, [config()])
        self.monitor = Monitor(self.directory, self.store, object())

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def record(self, value):
        self.store.record(value, Classifier().classify(value))

    def test_classifier_delivery_restart_no_repeat_and_no_history(self):
        self.record(mail('historical', received_at='2020-01-01T00:00:00+00:00'))
        self.record(mail('ordinary', subject='Account update', body='Please check your account settings.'))
        self.record(mail('demo', demo=True))
        self.record(mail())
        with patch('monitor.aliyun_cms.urllib.request.build_opener') as build:
            build.return_value.open.return_value = response()
            self.monitor._dispatch_notification_once()
            self.assertEqual(build.return_value.open.call_count, 1)
            self.assertEqual(self.store.outbox_counts('cms-test')['delivered'], 1)
            self.store.db.close()
            self.store = Store(self.path)
            self.monitor = Monitor(self.directory, self.store, object())
            self.record(mail())
            self.monitor._dispatch_notification_once()
            self.assertEqual(build.return_value.open.call_count, 1)

    def test_failed_delivery_retries_after_restart_with_same_event_id(self):
        self.record(mail())
        with patch('monitor.aliyun_cms.urllib.request.build_opener') as build:
            build.return_value.open.side_effect = TimeoutError('secret')
            self.monitor._dispatch_notification_once()
            first = parse_qs(build.return_value.open.call_args.args[0].data.decode())
            self.assertEqual(self.store.outbox_health('cms-test')['retrying'], 1)
            self.store.db.close()
            self.store = Store(self.path)
            self.monitor = Monitor(self.directory, self.store, object())
            with self.store.db:
                self.store.db.execute("UPDATE outbox SET next_at=0 WHERE channel_id='cms-test'")
            build.return_value.open.side_effect = None
            build.return_value.open.return_value = response()
            self.monitor._dispatch_notification_once()
            second = parse_qs(build.return_value.open.call_args.args[0].data.decode())
            self.assertEqual(json.loads(first['EventInfo.1.Content'][0])['event_id'], json.loads(second['EventInfo.1.Content'][0])['event_id'])
            self.assertEqual(self.store.outbox_counts('cms-test')['delivered'], 1)

    def test_cms_failure_does_not_block_another_channel(self):
        other = MagicMock()
        other.send.return_value = {'http_status': 200}
        self.monitor.notification_adapters['other'] = other
        self.record(mail())
        with patch('monitor.aliyun_cms.urllib.request.build_opener') as build:
            build.return_value.open.side_effect = TimeoutError()
            self.monitor._dispatch_notification_once()
        other.send.assert_called_once()
        self.assertEqual(self.store.outbox_counts('other')['delivered'], 1)

    def test_model_only_p0_enters_cms_queue(self):
        from tests.test_notice_pipeline import model
        value = mail('model-only')
        self.store.record(value, None, model_enabled=True)
        self.store.model_finish(self.store.model_job(), model())
        with patch('monitor.aliyun_cms.urllib.request.build_opener') as build:
            build.return_value.open.return_value = response()
            self.monitor._dispatch_notification_once()
            build.return_value.open.assert_called_once()

    def test_ingest_sender_filter_and_cms_dispatch(self):
        from tests.test_live_monitor import raw_synthetic
        import time
        value = mail('ingest')
        raw = raw_synthetic(value)
        raw['internalDate'] = str(int(time.time() * 1000) + 1000)
        gmail = MagicMock()
        gmail.message.return_value = raw
        self.monitor.gmail = gmail
        self.monitor.config.update(sender_filter_enabled=True, allowed_senders=['sender-2@example.test'])
        self.monitor.ingest('ingest')
        with patch('monitor.aliyun_cms.urllib.request.build_opener') as build:
            build.return_value.open.return_value = response()
            self.monitor._dispatch_notification_once()
            build.return_value.open.assert_called_once()
            raw = raw_synthetic(mail('blocked', sender='outside@example.com'))
            raw['internalDate'] = str(int(time.time() * 1000) + 1000)
            gmail.message.return_value = raw
            self.monitor.ingest('blocked')
            self.monitor._dispatch_notification_once()
            self.assertEqual(build.return_value.open.call_count, 1)

    def test_target_change_and_reenable_do_not_replay_queued_mail(self):
        self.record(mail('old-target'))
        self.monitor._route_notification_jobs()
        self.monitor.save_notification_settings({'id': 'cms-test', 'cms_group_id': '12345'})
        self.record(mail('before-pause'))
        self.monitor.save_notification_settings({'id': 'cms-test', 'enabled': False})
        self.monitor.save_notification_settings({'id': 'cms-test', 'enabled': True})
        self.record(mail('after-enable'))
        with patch('monitor.aliyun_cms.urllib.request.build_opener') as build:
            build.return_value.open.return_value = response()
            self.monitor._dispatch_notification_once()
            build.return_value.open.assert_called_once()
            params = parse_qs(build.return_value.open.call_args.args[0].data.decode())
            self.assertEqual(params['EventInfo.1.GroupId'], ['12345'])
