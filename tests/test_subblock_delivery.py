"""Regression: wrapped source IDs survive model merge and frozen delivery/API."""
import json
import tempfile
import unittest
from pathlib import Path
from monitor.store import Store
from monitor.power_notice import extract_power_details, normalize_power_details
from monitor.customer_api import project_alert, alert_display_fields
from monitor.customer_notice import build_customer_notice
from monitor.notifications import dispatch_one
from tests.test_notice_pipeline import mail, rule, model, RecordingAdapter

class SubblockDeliveryTests(unittest.TestCase):
    def test_wrapped_id_survives_first_delivery_and_api_without_resend(self):
        identifier='50f6cabff3cc3b9a246d5bb404a8a801'
        for newline, padding in [(n, p) for n in ('\n','\r\n','\n\n','\r\n\r\n') for p in ('', '邮件背景说明与上下文。'*12000)]:
            with self.subTest(newline=repr(newline), body_padding=len(padding)), tempfile.TemporaryDirectory() as directory:
                store=Store(Path(directory)/'test.sqlite3')
                self.addCleanup(store.db.close)
                message=mail()
                message['body']=(padding+newline+'GCP机房计划性电力维护通知'+newline+
                    '维护开始时间：2026年10月16日 10:00 AM预计结束时间：2026年10月16日 02:00 PM维护总时长：'+newline+
                    '预计4小时影响区域：us-west8-a受影响资源：• Cloud TPU Pod / Slices•'+newline+
                    '相关联的TPU主机影响范围：1\u00a0x TPU subblock subblock ID:'+newline+identifier)
                facts=extract_power_details(message)
                store.record(message,rule(facts),model_enabled=True)
                partial={'impact_scope':'1 x TPU subblock subblock ID:',
                    'evidence':{'impact_scope':message['body'].split('影响范围：',1)[1]}}
                checked=normalize_power_details(partial,message)
                store.model_finish(store.model_job(),model(checked))
                adapter=RecordingAdapter()
                self.assertTrue(dispatch_one(store,adapter))
                payload=adapter.sent[0][1]
                self.assertIn(identifier,json.dumps(payload))
                rendered=build_customer_notice(payload,payload['power_details'])['message']
                self.assertIn(identifier,rendered)
                self.assertIn('02:00 PM',rendered)
                self.assertIn('相关联的TPU主机',rendered)
                self.assertEqual(store.publish_customer_alerts(project_alert),1)
                api=alert_display_fields(store.customer_alerts()['items'][0]['payload'])
                self.assertIn(identifier,api['impact_scope'])
                self.assertIn(identifier,api['message_markdown'])
                store.record(message,rule(facts),refresh_rule_result=True)
                self.assertFalse(dispatch_one(store,adapter))
                self.assertEqual(store.publish_customer_alerts(project_alert),0)
                self.assertEqual(len(adapter.sent),1)
