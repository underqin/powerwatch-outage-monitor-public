"""Regression coverage for a synthetic multi-zone incident."""
import copy
import json
import re
import unittest
from pathlib import Path

from monitor.classifier import Classifier
from monitor.customer_notice import build_customer_notice
from monitor.power_notice import extract_power_details, normalize_power_details
from monitor.store import _merge_power_details

SAMPLE = json.loads((Path(__file__).parent / 'fixtures/multi_zone_outage.json').read_text())
TOTAL = 'Total estimated impact:\n\nAffected TPU cells: 9\nAffected TPU racks: approximately 40 racks\nAffected TPU instances: approximately 320 instances'


class MultiZoneOutageTests(unittest.TestCase):
    def test_multi_zone_fixture_has_both_zone_facts_and_separate_explicit_totals(self):
        result = Classifier().classify(SAMPLE)
        details = result['power_details']
        self.assertEqual(result['priority'], 'P0')
        self.assertEqual(result['status'], 'new')
        self.assertFalse(result['needs_review'])
        self.assertEqual(details['start_time'], '2026-08-20T23:17:00+09:00')
        self.assertEqual(details['end_time'], '2026-08-21T03:17:00+09:00')
        self.assertEqual(details['duration_minutes'], 240)
        self.assertEqual(details['cells'], [])
        self.assertEqual(details['regions'], ['asia-northeast2'])
        self.assertEqual((details['affected_cells'], details['affected_racks'], details['affected_instances']), (9,40,320))
        locations = details['affected_locations']
        self.assertEqual([(row['zone'],row['affected_cells'],row['affected_racks'],row['affected_instances']) for row in locations],
                         [('asia-northeast2-a',5,24,192),('asia-northeast2-b',4,16,128)])
        self.assertTrue(details['duration_estimated'])
        self.assertTrue(details['end_time_estimated'])
        self.assertTrue(details['affected_racks_estimated'])
        self.assertTrue(details['affected_instances_estimated'])
        notice = build_customer_notice({**SAMPLE, **result})
        self.assertNotIn('事件状态',notice['message'])
        self.assertIn('2026年8月20日 10:17 PM',notice['message'])
        self.assertIn('2026年8月21日 02:17 AM',notice['message'])
        self.assertIn('4小时',notice['message'])
        for text in ('5 个 TPU cell', '4 个 TPU cell', '总计约9 个 TPU cell'):
            self.assertIn(text,notice['message'])
        for text in ('影响数量', '机柜', '实例'):
            self.assertNotIn(text,notice['message'])
        self.assertNotIn('尚未提供',notice['message'].replace('**影响范围：** 尚未提供', ''))

    def test_total_before_zone_blocks_remains_distinct_and_is_not_repeated_as_zone(self):
        source = {**SAMPLE,'body':SAMPLE['body'].replace(TOTAL,'').replace('Affected locations:',TOTAL+'\n\nAffected locations:')}
        details = extract_power_details(source)
        self.assertEqual((details['affected_cells'],details['affected_racks'],details['affected_instances']),(9,40,320))
        self.assertEqual(len(details['affected_locations']),2)
        self.assertEqual(details['affected_locations'][1]['affected_racks'],16)

    def test_without_total_preserve_each_zone_and_do_not_promote_last_count_or_model_quote(self):
        source = {**SAMPLE,'body':SAMPLE['body'].replace(TOTAL,'')}
        value={'affected_cells':4,'affected_racks':16,'affected_instances':128,'evidence':{
            'affected_cells':'Affected TPU cells: 4','affected_racks':'Affected racks: approximately 16 racks',
            'affected_instances':'Estimated affected TPU instances: approximately 128 instances'}}
        details=normalize_power_details(value,source)
        self.assertEqual(len(details['affected_locations']),2)
        for key in ('affected_cells','affected_racks','affected_instances'):
            self.assertIsNone(details[key])

    def test_model_cannot_invent_a_zone_or_swap_its_quantity(self):
        value={'affected_locations':[{'zone':'asia-northeast2-a','affected_cells':999,
                                     'affected_racks':999,'affected_instances':999}]}
        details=normalize_power_details(value,SAMPLE)
        self.assertEqual(details,extract_power_details(SAMPLE))
        self.assertEqual(details['affected_locations'][0]['affected_racks'],24)

    def test_wrong_location_shape_and_bool_counts_are_rejected(self):
        for invalid in ('bad',[{'zone':'<zone>','affected_cells':5}],
                        [{'zone':'asia-northeast2-a','affected_cells':True}],
                        [{'zone':'asia-northeast2-a','unexpected':1}]):
            with self.subTest(invalid=invalid),self.assertRaises(ValueError):
                normalize_power_details({'affected_locations':invalid},SAMPLE)

    def test_cached_old_numeric_cells_and_wrong_last_zone_totals_are_corrected(self):
        old={'cells':['4','5','9'],'affected_cells':4,'affected_racks':16,'affected_instances':128,
             'evidence':{'cells':'4, 5, 9'}}
        fresh=extract_power_details(SAMPLE)
        merged=_merge_power_details(old,fresh)
        self.assertEqual(merged['cells'],[])
        self.assertEqual((merged['affected_cells'],merged['affected_racks'],merged['affected_instances']),(9,40,320))
        no_total=extract_power_details({**SAMPLE,'body':SAMPLE['body'].replace(TOTAL,'')})
        corrected=_merge_power_details(old,no_total)
        self.assertEqual(corrected['cells'],[])
        for key in ('affected_cells','affected_racks','affected_instances'):
            self.assertIsNone(corrected[key])


if __name__=='__main__':
    unittest.main()
