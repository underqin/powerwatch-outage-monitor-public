"""Formatting matrix for bilingual notices, with source IDs and extra details."""
import unittest
from monitor.power_notice import extract_power_details, normalize_power_details
from monitor.customer_notice import build_customer_notice

ID='70a95a1a7966002f68b929466da64707'
EN=('Maintenance Start Time: {start}Estimated End Time: {end}Maintenance Duration:\n'
    'Estimated 4 hoursAffected Region: asia-northeast1-bAffected Resources:\n'
    'ꔷ Cloud TPU Pod / Slices\nꔷ Associated TPU Hosts\nꔷ VM group: training-workers\n'
    'Impact Scope: 1 x TPU subblock subblock ID:\n'+ID+'\nVM ID: vm-synthetic-8899\nCell ID: cell-synthetic-b\nRegards,\nOperations')
ZH=('维护开始时间：2026年11月05日 09:00 AM预计结束时间：2026年11月05日 01:00 PM维护总时长：'
    '预计4小时影响区域：asia-northeast1-b受影响资源：\nꔷ Cloud TPU Pod / Slices\nꔷ Associated TPU Hosts\nꔷ VM group: training-workers\n'
    '影响范围：1 x TPU subblock subblock ID:\n'+ID+'\nVM ID: vm-synthetic-8899\nCell ID: cell-synthetic-b\nRegards,\nOperations')

def cases():
    bases=[('english-month',EN.format(start='November 05, 2026 09:00 AM',end='November 05, 2026 01:00 PM')),
           ('english-abbrev',EN.format(start='Nov 5, 2026 09:00 AM',end='Nov 5, 2026 01:00 PM')),
           ('english-day-first',EN.format(start='5 November 2026 09:00 AM',end='5 November 2026 01:00 PM')),
           ('english-iso',EN.format(start='2026-11-05 09:00',end='2026-11-05 13:00')),
           ('chinese',ZH),('mixed',ZH.replace('预计结束时间：','Estimated End Time: ').replace('影响范围：','Impact Scope: '))]
    for name,body in bases:
        for layout,transform in [('lf',lambda s:s),('crlf',lambda s:s.replace('\n','\r\n')),
             ('blank-lines',lambda s:s.replace('\n','\n\n')),('wrapped-meridian',lambda s:s.replace(' AM','\nAM').replace(' PM','\nPM')),
             ('wrapped-slash',lambda s:s.replace('/ Slices','/\nSlices')),
             ('long-prefix',lambda s:'Background information.\n'*6000+s)]:
            yield name+'-'+layout,transform(body)

class MultilingualNoticeTests(unittest.TestCase):
    def test_36_layouts_keep_all_fields_and_extra_ids(self):
        for name,body in cases():
            with self.subTest(name=name):
                message={'subject':'urgent power issue','body':body}
                facts=extract_power_details(message)
                # Exercise source validation using grounded model claims too.
                facts=normalize_power_details(facts,message)
                self.assertEqual(facts['start_time_text'],'2026-11-05 09:00')
                self.assertEqual(facts['end_time_text'],'2026-11-05 13:00')
                self.assertEqual(facts['duration_minutes'],240)
                self.assertEqual(facts['zones'],['asia-northeast1-b'])
                notice=build_customer_notice({'priority':'P0'},facts)['message']
                for value in (ID,'vm-synthetic-8899','cell-synthetic-b','training-workers','Associated TPU Hosts'):
                    self.assertIn(value,notice)
                self.assertNotIn('Operations',notice)
                self.assertNotIn('us-west8-a',notice)

    def test_english_invalid_date_is_not_accepted(self):
        f=extract_power_details({'body':'Maintenance Start Time: November 31, 2026 09:00 AM'})
        self.assertIsNone(f['start_time_text'])

    def test_reordered_fields_and_multizone_scope(self):
        import itertools
        fields=['Maintenance Start Time: November 5, 2026 09:00 AM',
                'Estimated End Time: November 5, 2026 01:00 PM',
                'Maintenance Duration: Estimated 4 hours',
                'Affected Region: asia-northeast1-b, asia-northeast1-c',
                'Affected Resources: TPU hosts\nVM group: training-workers',
                'Impact Scope: 2 TPU subblocks\nsubblock IDs:\n'+ID+'\nsynthetic-second-block\nVM ID: vm-8899']
        # Pairwise rotation and reversed order, with both glued and separated fields.
        for shift in range(6):
            rotated=fields[shift:]+fields[:shift]
            for parts in (rotated,list(reversed(rotated))):
                for sep in ('\n','\n\n',''):
                    with self.subTest(shift=shift,sep=repr(sep),first=parts[0]):
                        f=extract_power_details({'body':sep.join(parts)})
                        self.assertEqual(f['start_time_text'],'2026-11-05 09:00')
                        self.assertEqual(f['end_time_text'],'2026-11-05 13:00')
                        self.assertEqual(f['duration_minutes'],240)
                        self.assertEqual(f['zones'],['asia-northeast1-b','asia-northeast1-c'])
                        self.assertIn(ID,f['impact_scope'])
                        self.assertIn('vm-8899',f['impact_scope'])
                        self.assertNotIn('Maintenance',f['impact_scope'])
                        self.assertNotIn('Impact Scope',f['scope_text'])

    def test_narrative_and_missing_fields(self):
        body=('An unexpected power outage started on November 5, 2026 at 09:00 AM JST. '
              'Expected power restoration on November 5, 2026 at 01:00 PM JST. '
              'Estimated outage duration: 4 hours. Affected zone: asia-northeast1-b.')
        f=extract_power_details({'body':body})
        self.assertEqual(f['start_time'],'2026-11-05T09:00:00+09:00')
        self.assertEqual(f['end_time'],'2026-11-05T13:00:00+09:00')
        self.assertEqual(f['duration_minutes'],240)
        missing=extract_power_details({'body':'TPU power issue in asia-northeast1-b. Workloads may be shed within the next 5-30 minutes. Recovery time unknown.'})
        self.assertIsNone(missing['duration_minutes'])
        self.assertIsNone(missing['end_time'])
        self.assertEqual(missing['start_window_minutes'],{'min':5,'max':30})
