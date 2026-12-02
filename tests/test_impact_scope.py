import unittest
from monitor.power_notice import extract_power_details, normalize_power_details
from monitor.customer_notice import build_customer_notice

class ImpactScopeTests(unittest.TestCase):
    def test_dynamic_scope_and_resources_stay_separate(self):
        for quantity in ('30 x TPU subblock', '18 × TPU subblocks'):
            for sep in ('', '\n'):
                msg={'subject':'TPU power issue','body':'受影响资源： • Cloud TPU Pod / Slices• 相关联的TPU主机'+sep+'影响范围： '+quantity}
                facts=extract_power_details(msg)
                self.assertEqual(facts['impact_scope'],quantity)
                self.assertNotIn('影响范围',facts['scope_text'])
                notice=build_customer_notice({'priority':'P0'},facts)
                self.assertIn('**影响范围：** '+quantity,notice['message'])
    def test_model_fills_unfamiliar_wording_with_literal_evidence(self):
        msg={'subject':'TPU power issue','body':'The capacity exposed to this power event amounts to 24 TPU subblocks.'}
        claim={'impact_scope':'24 TPU subblocks','evidence':{'impact_scope':msg['body']}}
        facts=normalize_power_details(claim,msg)
        self.assertEqual(facts['impact_scope'],'24 TPU subblocks')
        claim['impact_scope']='30 TPU subblocks'
        self.assertEqual(normalize_power_details(claim,msg)['impact_scope'],'')
    def test_missing_scope_does_not_invent_quantity(self):
        facts=extract_power_details({'body':'TPU power outage in us-west8-a'})
        self.assertIn('**影响范围：** 尚未提供',build_customer_notice({'priority':'P0'},facts)['message'])

    def test_scope_keeps_wrapped_ids_and_stops_before_next_field_or_signature(self):
        ids=['50f6cabff3cc3b9a246d5bb404a8a801','2d6f8114755c3e3495a5c2d4765e32f9']
        for newline in ('\n','\r\n','\n\n'):
            body='影响范围：2 x TPU subblock subblock IDs:'+newline+newline.join(ids)+'\n受影响资源：TPU hosts'
            facts=extract_power_details({'subject':'power issue','body':body})
            for identifier in ids:self.assertIn(identifier,facts['impact_scope'])
            self.assertNotIn('受影响资源',facts['impact_scope'])
            model={'impact_scope':facts['impact_scope'],'evidence':{'impact_scope':facts['evidence']['impact_scope']}}
            checked=normalize_power_details(model,{'subject':'power issue','body':body})
            notice=build_customer_notice({'priority':'P0'},checked)['message']
            for identifier in ids:self.assertIn(identifier,notice)
        facts=extract_power_details({'body':'影响范围：1 x TPU subblock\nsubblock ID:\n'+ids[0]+'\nRegards,\nSupport'})
        self.assertIn(ids[0],facts['impact_scope'])
        self.assertNotIn('Support',facts['impact_scope'])

    def test_model_cannot_replace_full_scope_with_idless_summary(self):
        body='影响范围：1 x TPU subblock subblock ID:\n50f6cabff3cc3b9a246d5bb404a8a801'
        facts=normalize_power_details({'impact_scope':'1 x TPU subblock subblock ID:', 'evidence':{'impact_scope':body}}, {'body':body})
        self.assertIn('50f6cabff3cc3b9a246d5bb404a8a801',facts['impact_scope'])
