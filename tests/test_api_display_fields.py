import unittest
from monitor.customer_api import alert_display_fields

class ApiDisplayFieldsTests(unittest.TestCase):
    def test_legacy_snapshot_returns_all_six_fields_without_mutation(self):
        p={'id':'original','start_time':None,'end_time':None,'message_markdown':'### 告警\n\n**维护开始时间：** 2026年10月16日 10:00 AM\n\n**预计结束时间：** 2026年10月16日 02:00 PM\n\n**维护总时长：** 预计4小时\n\n**影响区域：** us-west8-a\n\n**受影响资源：**\n\n- Cloud TPU Pod /Slices\n- 相关联的TPU主机\n- 相关联的VM主机\n\n**影响范围：** 30 x TPU subblock'}
        r=alert_display_fields(p)
        self.assertEqual(r['maintenance_start_time'],'2026年10月16日 10:00 AM')
        self.assertEqual(r['expected_end_time'],'2026年10月16日 02:00 PM')
        self.assertEqual(r['maintenance_duration'],'预计4小时')
        self.assertEqual(r['affected_area'],'us-west8-a')
        self.assertEqual(r['affected_resources'],['Cloud TPU Pod /Slices','相关联的TPU主机','相关联的VM主机'])
        self.assertEqual(r['impact_scope'],'30 x TPU subblock')
        self.assertNotIn('impact_scope',p)
        self.assertIsNone(r['start_time'])
        self.assertEqual(alert_display_fields(r),r)
    def test_missing_fields_are_explicit(self):
        r=alert_display_fields({'message_markdown':'old notice'})
        self.assertEqual(r['impact_scope'],'尚未提供')
        self.assertEqual(r['affected_resources'],[])
