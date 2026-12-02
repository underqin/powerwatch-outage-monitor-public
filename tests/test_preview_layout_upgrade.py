import copy,json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from monitor.store import Store
from monitor.llm import ModelClassifier
from monitor.customer_notice import build_customer_notice
from monitor.customer_api import project_alert
from monitor.classifier import Classifier
from monitor.notifications import dispatch_one
from tests.test_notice_pipeline import RecordingAdapter

SCOPE='1 x TPU subblock   subblock ID:\r\n50f6cabff3cc3b9a246d5bb404a8a801 VM Instance Id:\r\n\r\n3392732940285140036 VM name:  demo-tpu-vm-01'
SECTIONS=[{'label':'','items':['1 x TPU subblock'],'style':'paragraph'},
 {'label':'subblock ID:','items':['50f6cabff3cc3b9a246d5bb404a8a801'],'style':'list'},
 {'label':'VM Instance Id:','items':['3392732940285140036'],'style':'list'},
 {'label':'VM name:','items':['demo-tpu-vm-01'],'style':'paragraph'}]
EXPECTED='**影响范围：**\n\n1 x TPU subblock\n\nsubblock ID:\n\n- 50f6cabff3cc3b9a246d5bb404a8a801\n\nVM Instance Id:\n\n- 3392732940285140036\n\nVM name:\n\n- demo-tpu-vm-01'

class PreviewLayoutUpgradeTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.store=Store(Path(self.temp.name)/'monitor.sqlite3')
  self.message={'id':'saved-before-layout','thread_id':'saved','subject':'power issue','body':'Urgent TPU power issue.\nImpact Scope: '+SCOPE,'sender':'sender-3@example.test','received_at':'2026-10-14T06:00:00Z','labels':['INBOX'],'demo':False}
  self.rule=Classifier().classify(self.message);self.store.record(self.message,self.rule,model_enabled=True)
  self.result={'is_notice':True,'priority':'P0','category':'突发停电','reason':'old successful extraction','needs_review':False,'resolved':False,'power_details':{'impact_scope':SCOPE},'extraction_review':{'status':'completed'}}
  self.store.model_finish(self.store.model_job(),self.result)
  self.adapter=RecordingAdapter();self.assertTrue(dispatch_one(self.store,self.adapter))
  self.store.publish_customer_alerts(project_alert)
 def tearDown(self):
  self.store.db.close();self.temp.cleanup()
 def saved(self):
  return {name:[dict(r) for r in self.store.db.execute('SELECT * FROM '+name)] for name in ['outbox','model_jobs','customer_alert_feed','gmail_tasks']}
 def test_legacy_preview_upgrades_to_requested_exact_layout_without_resend(self):
  before=self.saved();event_before=dict(self.store.db.execute('SELECT * FROM events').fetchone());model_before=self.store.mail_detail(self.message['id'])['model_result']
  source=self.store.preview_layout_source(self.message['id']);self.assertFalse(source['power_details'].get('impact_scope_sections'))
  self.assertTrue(self.store.save_preview_layout(self.message['id'],SCOPE,SECTIONS))
  event=self.store.events()[0]
  self.assertTrue(event['customer_notice']['message'].endswith(EXPECTED))
  self.assertEqual(event['power_details']['impact_scope'],SCOPE)
  self.assertEqual(self.saved(),before)
  self.assertFalse(dispatch_one(self.store,self.adapter));self.assertEqual(len(self.adapter.sent),1)
  event_after=dict(self.store.db.execute('SELECT * FROM events').fetchone())
  self.assertEqual({k:v for k,v in event_before.items() if k!='power_details'},{k:v for k,v in event_after.items() if k!='power_details'})
  model_after=self.store.mail_detail(self.message['id'])['model_result']
  self.assertEqual({k:v for k,v in model_before.items() if k!='power_details'},{k:v for k,v in model_after.items() if k!='power_details'})
  self.assertEqual(model_after['power_details']['impact_scope_sections'],SECTIONS)
  self.assertFalse(self.store.save_preview_layout(self.message['id'],SCOPE,SECTIONS))
 def test_layout_for_changed_scope_does_not_overwrite_anything(self):
  before=self.saved();self.assertFalse(self.store.save_preview_layout(self.message['id'],SCOPE+' NEW',SECTIONS+[{'label':'','items':['NEW'],'style':'paragraph'}]))
  self.assertEqual(self.saved(),before)
  self.assertFalse(self.store.preview_layout_source(self.message['id'])['power_details'].get('impact_scope_sections'))
 def test_invalid_style_or_missing_value_never_changes_saved_data(self):
  for bad in [SECTIONS[:-1],[*SECTIONS[:-1],{'label':'VM name:','items':['changed'],'style':'paragraph'}],[dict(SECTIONS[0],style='html'),*SECTIONS[1:]]]:
   with self.subTest(bad=bad),self.assertRaises(ValueError):self.store.save_preview_layout(self.message['id'],SCOPE,bad)
  self.assertFalse(self.store.preview_layout_source(self.message['id'])['power_details'].get('impact_scope_sections'))
 def test_formatter_sends_complete_mail_and_existing_scope_without_classification(self):
  classifier=ModelClassifier({'base_url':'https://example.test','model':'fake','api_key':'fake'})
  payload={'choices':[{'finish_reason':'stop','message':{'content':json.dumps({'impact_scope_sections':SECTIONS})}}]}
  with patch('monitor.llm.request_json',return_value=payload) as call:
   groups=classifier.format_saved_scope(self.message,SCOPE)
  self.assertEqual(groups,SECTIONS)
  data=json.loads(call.call_args.kwargs['payload']['messages'][1]['content'])
  self.assertEqual(data['body'],self.message['body']);self.assertEqual(data['impact_scope'],SCOPE)
  self.assertEqual(call.call_count,1)
 def test_future_extraction_uses_model_selected_paragraph_or_list_style(self):
  from monitor.notice_layout import grounded_scope_sections
  self.assertEqual(grounded_scope_sections(SECTIONS,SCOPE),SECTIONS)
  notice=build_customer_notice({'priority':'P0'},{'impact_scope':SCOPE,'impact_scope_sections':SECTIONS})
  self.assertTrue(notice['message'].endswith(EXPECTED))
  self.assertIn('- demo-tpu-vm-01',notice['message'])

 def test_legacy_paragraph_style_and_unknown_fields_use_consistent_value_bullets(self):
  # Preserve the existing model's groups; display rules apply to every field,
  # including a new label absent from all mail recognition rules.
  extra=' New field label: opaque-value-xyz'
  sections=[*SECTIONS,{'label':'New field label:','items':['opaque-value-xyz'],'style':'paragraph'}]
  source=SCOPE+extra
  notice=build_customer_notice({'priority':'P0'},{'impact_scope':source,'impact_scope_sections':sections})
  self.assertEqual(notice['power_details']['impact_scope_sections'],sections)
  for group in sections:
   if group['label']:
    self.assertIn(group['label']+'\n\n'+'\n'.join('- '+item for item in group['items']),notice['message'])
  self.assertIn('**影响范围：**\n\n1 x TPU subblock',notice['message'])
  self.assertEqual(notice['power_details']['impact_scope'],source)
