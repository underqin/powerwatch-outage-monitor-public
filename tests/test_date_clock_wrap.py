import json, unittest
from unittest.mock import patch
from monitor.power_notice import extract_power_details, normalize_power_details
from monitor.llm import ModelClassifier
from tests.test_notice_pipeline import model

class DateClockWrapTests(unittest.TestCase):
    def test_date_clock_newline_survives_rule_and_model_validation(self):
        for date in ('November 08, 2026','08 November 2026','2026-11-08','2026年11月08日'):
            for newline in ('\n','\r\n'):
                body=('Incident ID: TESTPriority: P1Status: ScheduledMaintenance\n'
                      'Start Time: '+date+' 09:00 AMEstimated End Time: '+date+newline+
                      '01:00 PMMaintenance Duration:\nEstimated 4 hoursAffected Zone: us-west8-a')
                msg={'id':'synthetic-wrap','sender':'sender-3@example.test','subject':'power issue','body':body}
                with self.subTest(date=date,newline=repr(newline)):
                    facts=extract_power_details(msg)
                    self.assertEqual(facts['end_time_text'],'2026-11-08 13:00')
                    claim={'end_time_text':'2026-11-08 13:00','evidence':{'end_time_text':'Estimated End Time: '+date+newline+'01:00 PM'}}
                    self.assertEqual(normalize_power_details(claim,msg)['end_time_text'],'2026-11-08 13:00')
                    response={'choices':[{'finish_reason':'stop','message':{'content':json.dumps(model(claim))}}]}
                    with patch('monitor.llm.request_json',return_value=response):
                        r=ModelClassifier({'model':'test','base_url':'https://example.test','api_key':'private-secret'}).classify(msg)
                    self.assertEqual(r['power_details']['end_time_text'],'2026-11-08 13:00')
                    self.assertEqual(len(r['extraction_trace']),2)
                    import tempfile
                    from pathlib import Path
                    from monitor.store import Store, now
                    from monitor.customer_api import project_alert, alert_display_fields
                    from tests.test_notice_pipeline import rule, RecordingAdapter
                    from monitor.notifications import dispatch_one
                    from monitor.customer_notice import build_customer_notice
                    with tempfile.TemporaryDirectory() as directory:
                        store=Store(Path(directory)/'test.db')
                        try:
                            msg.update(thread_id='test-thread',received_at=now(),labels=['INBOX'])
                            store.record(msg,rule(facts),model_enabled=True)
                            store.model_finish(store.model_job(),r)
                            adapter=RecordingAdapter()
                            self.assertTrue(dispatch_one(store,adapter))
                            payload=adapter.sent[0][1]
                            self.assertIn('01:00 PM',build_customer_notice(payload,payload['power_details'])['message'])
                            store.publish_customer_alerts(project_alert)
                            api=alert_display_fields(store.customer_alerts()['items'][0]['payload'])
                            self.assertIn('01:00 PM',api['expected_end_time'])
                        finally:
                            store.db.close()

    def test_logs_trace_changes_without_secret_or_body(self):
        from monitor.diagnostics import validation_diff
        body='End time: TBD. PRIVATE-BODY'
        claim={'end_time_text':'2026-11-08 13:00','evidence':{'end_time_text':'End time: TBD.'}}
        response={'choices':[{'finish_reason':'stop','message':{'content':json.dumps(model(claim))}}]}
        with self.assertLogs('powerwatch.pipeline',level='INFO') as logs,patch('monitor.llm.request_json',return_value=response):
            result=ModelClassifier({'model':'test','base_url':'https://example.test','api_key':'private-secret'}).classify({'id':'m-test','sender':'test','subject':'power issue','body':body})
        text='\n'.join(logs.output)
        self.assertIn('model.validated',text)
        self.assertIn('source_validation_changed_claim',text)
        self.assertNotIn('private-secret',text)
        self.assertNotIn('PRIVATE-BODY',text)
        self.assertIsNone(result['power_details']['end_time_text'])

    def test_info_logs_emitted_without_root_logging_configuration(self):
        import subprocess,sys
        p=subprocess.run([sys.executable,'-c',"from monitor.diagnostics import emit; emit('probe','synthetic')"],capture_output=True,text=True,check=True)
        self.assertIn('"event": "probe"',p.stderr)
        self.assertIn('"message_id": "synthetic"',p.stderr)
