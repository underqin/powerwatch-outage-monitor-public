import copy,json,unittest
from unittest.mock import patch
from monitor.llm import ModelClassifier
from monitor.power_notice import empty_power_details
from monitor.customer_notice import build_customer_notice

class ModelReviewTests(unittest.TestCase):
    def response(self,fields=None):
        return {'choices':[{'finish_reason':'stop','message':{'content':json.dumps({
            'is_notice':True,'priority':'P0','category':'突发停电','reason':'power event',
            'needs_review':False,'resolved':False,'power_details':fields or empty_power_details()})}}]}
    def classify(self,responses,body):
        with patch('monitor.llm.request_json',side_effect=responses) as call:
            result=ModelClassifier({'model':'test','base_url':'https://example.test','api_key':'fake'}).classify(
                {'subject':'urgent power issue','sender':'sender-3@example.test','body':body})
        self.assertEqual(call.call_count,2)
        self.assertEqual(json.loads(call.call_args.kwargs['payload']['messages'][1]['content'])['body'],body)
        return result
    def test_review_recovers_missing_grounded_details(self):
        body='Power issue. The equipment exposed is host-alpha and host-beta. The block identifier is synthetic-block-987.'
        fields={'scope_text':'host-alpha and host-beta','impact_scope':'synthetic-block-987',
          'evidence':{'scope_text':'The equipment exposed is host-alpha and host-beta.', 'impact_scope':'The block identifier is synthetic-block-987.'}}
        r=self.classify([self.response(),self.response(fields)],body)
        self.assertEqual(r['extraction_review']['status'],'completed')
        self.assertIn('synthetic-block-987',build_customer_notice(r,r['power_details'])['message'])
    def test_review_timeout_or_bad_json_keeps_valid_first(self):
        for failure in (TimeoutError(), {'choices':[]},self.response()):
            with self.subTest(failure=type(failure).__name__):
                fields={'impact_scope':'synthetic-block-987','evidence':{'impact_scope':'The block identifier is synthetic-block-987.'}}
                r=self.classify([self.response(fields),failure],'Power issue. The block identifier is synthetic-block-987.')
                self.assertEqual(r['power_details']['impact_scope'],'synthetic-block-987')
    def test_unfamiliar_time_keeps_literal_source_not_invented_clock(self):
        body='Power issue. Work is due to begin after the evening shift handover. Restoration is anticipated before the following morning shift.'
        fields={'start_source_text':'Work is due to begin after the evening shift handover.',
                'end_source_text':'Restoration is anticipated before the following morning shift.'}
        fields['evidence']=copy.deepcopy(fields)
        r=self.classify([self.response(),self.response(fields)],body)
        self.assertIsNone(r['power_details']['start_time'])
        self.assertIn('evening shift handover',build_customer_notice(r,r['power_details'])['message'])
    def test_review_cannot_invent_scope_or_source_time(self):
        fields={'impact_scope':'invented-id','start_source_text':'tomorrow at 9',
                'evidence':{'impact_scope':'invented-id','start_source_text':'tomorrow at 9'}}
        r=self.classify([self.response(),self.response(fields)],'Power issue, details unknown.')
        self.assertEqual(r['power_details']['impact_scope'],'')
        self.assertEqual(r['power_details']['start_source_text'],'')

    def test_non_notice_does_not_use_extra_review_call(self):
        negative={'choices':[{'finish_reason':'stop','message':{'content':json.dumps({
            'is_notice':False,'priority':None,'category':'非相关','reason':'support ticket',
            'needs_review':False,'resolved':False,'power_details':{}})}}]}
        with patch('monitor.llm.request_json',return_value=negative) as call:
            result=ModelClassifier({'model':'test','base_url':'https://example.test','api_key':'fake'}).classify(
                {'subject':'Lunch plans','sender':'sender-3@example.test','body':'Lunch at noon?'})
        self.assertFalse(result['is_notice'])
        self.assertEqual(call.call_count,1)
