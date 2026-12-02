import unittest
from monitor.power_notice import extract_power_details
from monitor.customer_notice import build_customer_notice

class WrappedNoticeTests(unittest.TestCase):
    def test_wrapped_meridian_and_resource_list(self):
        body=('GCP机房计划性电力维护通知维护开始时间：2026年10月16日 10:00 AM预计结束时间：2026年10月16日 02:00\n'
              'PM维护总时长：预计4小时影响区域：us-west8-a受影响资源：• Cloud TPU Pod /\n'
              'Slices• 相关联的TPU主机影响范围：30 x TPU subblock')
        for text in (body,body.replace('\n',' ')):
            facts=extract_power_details({'subject':'power issue','body':text})
            notice=build_customer_notice({'priority':'P0'},facts)['message']
            self.assertIn('2026年10月16日 02:00 PM',notice)
            self.assertIn('- Cloud TPU Pod / Slices\n- 相关联的TPU主机',notice)
            self.assertIn('**影响范围：** 30 x TPU subblock',notice)

    def test_grounded_model_can_repair_partial_rule_result(self):
        from unittest.mock import patch
        from monitor.power_notice import normalize_power_details
        msg={'subject':'TPU power issue','body':'预计结束时间：2026年10月16日 02:00\nPM\n受影响资源：Cloud TPU Pod /\nSlices• 相关联的TPU主机\n影响范围：30 x TPU subblock'}
        partial=extract_power_details(msg)
        partial['scope_text']='Cloud TPU Pod /'
        partial['end_time_text']='2026-10-16 02:00'
        model={'end_time_text':'2026-10-16 14:00','scope_text':'Cloud TPU Pod / Slices\n相关联的TPU主机',
               'evidence':{'end_time_text':'预计结束时间：2026年10月16日 02:00\nPM','scope_text':'受影响资源：Cloud TPU Pod /\nSlices• 相关联的TPU主机'}}
        with patch('monitor.power_notice.extract_power_details',return_value=partial):
            result=normalize_power_details(model,msg)
        self.assertEqual(result['end_time_text'],'2026-10-16 14:00')
        self.assertIn('相关联的TPU主机',result['scope_text'])

    def test_model_bullet_on_wrapped_resource_continuation(self):
        notice=build_customer_notice({'priority':'P0'},{'scope_text':'Cloud TPU Pod /\n- Slices\n- 相关联的TPU主机'})['message']
        self.assertIn('- Cloud TPU Pod / Slices\n- 相关联的TPU主机',notice)
