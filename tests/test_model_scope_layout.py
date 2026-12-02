import copy,json,unittest
from unittest.mock import patch
from monitor.notice_layout import grounded_scope_sections,content_key
from monitor.llm import ModelClassifier
from monitor.power_notice import normalize_power_details
from monitor.customer_notice import build_customer_notice
from monitor.customer_api import project_alert
from monitor.notifications import DingTalkNotificationAdapter,FeishuNotificationAdapter

RAW='1 x TPU subblock subblock ID: synthetic-block-a VM Instance Id: 3392732940285140036 VM name: demo-tpu-vm-01 Recovery cohort: batch-blue Isolation policy: restart after power is stable'
GROUPS=[{'label':'','items':['1 x TPU subblock']},{'label':'subblock ID:','items':['synthetic-block-a']},{'label':'VM Instance Id:','items':['3392732940285140036']},{'label':'VM name:','items':['demo-tpu-vm-01']},{'label':'Recovery cohort:','items':['batch-blue']},{'label':'Isolation policy:','items':['restart after power is stable']}]
BODY='Urgent TPU power issue.\nAffected zone: us-west8-a\nImpact Scope: '+RAW

def response(groups=None,raw=RAW):
 return {'choices':[{'finish_reason':'stop','message':{'content':json.dumps({'is_notice':True,'priority':'P0','category':'突发停电','reason':'power issue','needs_review':False,'resolved':False,'power_details':{'impact_scope':raw,'impact_scope_sections':groups if groups is not None else GROUPS,'evidence':{'impact_scope':'Impact Scope: '+raw}}})}}]}

class ModelScopeLayoutTests(unittest.TestCase):
 def test_arbitrary_new_labels_are_model_selected_and_preserved(self):
  self.assertEqual(grounded_scope_sections(GROUPS,RAW),GROUPS)
  with patch('monitor.llm.request_json',side_effect=[response(),response()]) as calls:
   r=ModelClassifier({'model':'test','base_url':'https://example.test','api_key':'fake'}).classify({'subject':'power issue','sender':'sender-3@example.test','body':BODY})
  self.assertEqual(calls.call_count,2)
  f=r['power_details'];self.assertEqual(f['impact_scope_sections'],GROUPS)
  msg=build_customer_notice(r,f)['message']
  for label in ['VM Instance Id:','Recovery cohort:','Isolation policy:']:
   self.assertIn('\n\n'+label+'\n\n- ',msg)
  self.assertNotIn('\n\nVM\n\n',msg)
  e=dict(r,id='synthetic-model-layout',received_at='2026-10-14T00:00:00Z',detected_at='2026-10-14T00:01:00Z')
  self.assertEqual(project_alert(e)['message_markdown'],msg)
  for name,adapter in [('dingtalk',DingTalkNotificationAdapter),('feishu',FeishuNotificationAdapter)]:
   payload=adapter({'enabled':True,'channel':name,'url':'https://example.test/webhook'}).map_payload({'customer_notice':build_customer_notice(r,f)})
   mapped=payload['markdown']['text'] if name=='dingtalk' else payload['card']['elements'][0]['text']['content']
   self.assertEqual(mapped,msg)

 def test_layout_cannot_omit_change_add_or_move_source_facts(self):
  mutations=[]
  bad=copy.deepcopy(GROUPS);bad.pop();mutations.append(bad)
  bad=copy.deepcopy(GROUPS);bad[2]['items']=['5705670111097736592'];mutations.append(bad)
  bad=copy.deepcopy(GROUPS);bad.append({'label':'Extra ID:','items':['invented']});mutations.append(bad)
  bad=copy.deepcopy(GROUPS);bad.reverse();mutations.append(bad)
  bad=copy.deepcopy(GROUPS);bad[2]['label']='Instance Id:';mutations.append(bad)
  bad=copy.deepcopy(GROUPS);bad[2]['items']=[];mutations.append(bad)
  bad=copy.deepcopy(GROUPS);bad[2]={'label':'VM','items':['Instance Id: 3392732940285140036']};mutations.append(bad)
  for groups in mutations:
   with self.subTest(groups=groups):
    f=normalize_power_details({'impact_scope_sections':groups},{'body':BODY})
    self.assertEqual(f['impact_scope_sections'],[])
    self.assertEqual(f['impact_scope'],RAW)
    self.assertIn(RAW,build_customer_notice({'priority':'P0'},f)['message'])

 def test_malformed_layout_does_not_fail_valid_p0(self):
  for groups in [None,{},'wrong',[{'title':'bad','items':['id']}],[{'label':5,'items':['id']}],[{'label':'','items':[5]}]]:
   with self.subTest(groups=groups):
    value={'impact_scope_sections':groups}
    self.assertEqual(normalize_power_details(value,{'body':BODY})['impact_scope_sections'],[])

 def test_review_may_not_keep_layout_for_a_shortened_or_augmented_source(self):
  truncated='1 x TPU subblock subblock ID: synthetic-block-a'
  groups=GROUPS[:2]
  with patch('monitor.llm.request_json',side_effect=[response(),response(groups,truncated)]):
   r=ModelClassifier({'model':'test','base_url':'https://example.test','api_key':'fake'}).classify({'subject':'power issue','sender':'sender-3@example.test','body':BODY})
  self.assertEqual(r['power_details']['impact_scope'],RAW)
  self.assertEqual(r['power_details']['impact_scope_sections'],GROUPS)

 def test_model_layout_failure_does_not_block_notice_or_discard_complete_scope(self):
  with patch('monitor.llm.request_json',side_effect=[response(),TimeoutError()]):
   r=ModelClassifier({'model':'test','base_url':'https://example.test','api_key':'fake'}).classify({'subject':'power issue','sender':'sender-3@example.test','body':BODY})
  self.assertTrue(r['is_notice']);self.assertEqual(r['power_details']['impact_scope_sections'],GROUPS)
  self.assertEqual(r['extraction_review']['status'],'failed')

 def test_linewraps_and_original_bullets_only_change_layout_whitespace(self):
  raw='范围: 1 x TPU subblock\nVM\nInstance Id:\n- 3392732940285140036\n自定义新字段：\n• batch-blue'
  groups=[{'label':'范围:','items':['1 x TPU subblock']},{'label':'VM Instance Id:','items':['3392732940285140036']},{'label':'自定义新字段：','items':['batch-blue']}]
  self.assertEqual(grounded_scope_sections(groups,raw),groups)
  self.assertNotEqual(content_key('a-b'),content_key('ab'))

 def test_unknown_plain_source_is_kept_when_no_model_layout_available(self):
  text='完全新字段：私有运行组 alpha\nOnly New Field: opaque:value/99'
  f={'impact_scope':text,'impact_scope_sections':[]}
  self.assertIn('完全新字段：私有运行组 alpha\n\nOnly New Field: opaque:value/99',build_customer_notice({'priority':'P0'},f)['message'])

 def test_layout_survives_store_bot_snapshot_and_cache_refresh_without_resend(self):
  import tempfile
  from pathlib import Path
  from monitor.store import Store
  from monitor.classifier import Classifier
  from monitor.notifications import dispatch_one
  from tests.test_notice_pipeline import RecordingAdapter
  with tempfile.TemporaryDirectory() as directory:
   store=Store(Path(directory)/'state.sqlite3')
   try:
    message={'id':'synthetic-persist-layout','thread_id':'layout','subject':'power issue','sender':'sender-3@example.test','body':BODY,'received_at':'2026-10-14T00:00:00Z','labels':['INBOX'],'demo':False}
    rule=Classifier().classify(message)
    store.record(message,rule,model_enabled=True)
    with patch('monitor.llm.request_json',side_effect=[response(),response()]):
     r=ModelClassifier({'model':'test','base_url':'https://example.test','api_key':'fake'}).classify(message)
    store.model_finish(store.model_job(),r)
    stored=store.events()[0]
    self.assertEqual(stored['power_details']['impact_scope_sections'],GROUPS)
    adapter=RecordingAdapter();self.assertTrue(dispatch_one(store,adapter))
    delivered=adapter.sent[0][1]['customer_notice']['message']
    self.assertEqual(delivered,project_alert(stored)['message_markdown'])
    self.assertIn('VM Instance Id:\n\n- 3392732940285140036',delivered)
    before=[dict(x) for x in store.db.execute('SELECT * FROM outbox')]
    store.record(message,rule,refresh_rule_result=True)
    self.assertEqual(store.events()[0]['power_details']['impact_scope_sections'],GROUPS)
    self.assertFalse(dispatch_one(store,adapter))
    self.assertEqual([dict(x) for x in store.db.execute('SELECT * FROM outbox')],before)
   finally:store.db.close()

 def test_renderer_rejects_stale_layout_after_store_scope_changes(self):
  from monitor.store import _merge_power_details
  old={'impact_scope':RAW,'impact_scope_sections':GROUPS}
  new={'impact_scope':RAW+' New opaque data: tail-987'}
  merged=_merge_power_details(old,new)
  notice=build_customer_notice({'priority':'P0'},merged)
  self.assertEqual(notice['power_details']['impact_scope_sections'],[])
  self.assertIn(RAW+' New opaque data: tail-987',notice['message'])
