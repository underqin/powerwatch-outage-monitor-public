"""Customer layout preserves every extracted fact across bot and API outputs."""
import copy
import re
import unittest
from monitor.customer_notice import build_customer_notice
from monitor.customer_api import project_alert, alert_display_fields
from monitor.notifications import DingTalkNotificationAdapter, FeishuNotificationAdapter

BLOCKS=['e33e7ff1d4870b6026ea0a25bfb37a57','70a95a1a7966002f68b929466da64707','9c8aeafaf90bdbf49be39f76c5032b99']
INSTANCES=['3392732940285140036','6585141214884074490','4339724078089279580']
SOURCE='3 x TPU subblock subblock ID:\n'+'\n'.join(BLOCKS)+' Instance Id: '+' '.join(INSTANCES)


def event(scope, sections=None):
    return {'id':'synthetic-layout','priority':'P0','subject':'power issue','received_at':'2026-10-14T02:00:00Z','detected_at':'2026-10-14T02:01:00Z','power_details':{
        'start_time_text':'2026-11-08 09:00','end_time_text':'2026-11-08 13:00','duration_minutes':240,'duration_estimated':True,'zones':['us-west8-a'],
        'scope_text':'Cloud TPU Pod / Slices\nAssociated TPU Hosts','impact_scope':scope, 'impact_scope_sections':sections or []}}


def plain(value):
    value=re.sub(r'\\([\\`*_\[\]()<>|~#])',r'\1',value)
    value=re.sub(r'^- ', '',value,flags=re.M)
    return ''.join(value.split())


class NoticeLayoutTests(unittest.TestCase):
    def test_compound_identifier_labels_keep_their_complete_name_and_values(self):
        labels=['VM Instance Id', 'VM Instance IDs', 'vm instance id', 'VM_Instance_Id',
                'VM-Instance-ID', 'TPU VM Instance ID', 'Cloud TPU VM Instance ID',
                'Virtual Machine Instance ID', 'Compute Engine Instance ID', 'TPU Host ID',
                'VM ID', 'TPU subblock ID']
        for label in labels:
            for layout in [label, label.replace(' ', '\r\n'), label.replace(' ', '\n\n')]:
                for separator in [' ', '\n', '\r\n\r\n']:
                    with self.subTest(label=label,layout=layout,separator=repr(separator)):
                        raw='1 x TPU subblock subblock ID: '+BLOCKS[0]+separator+layout+': '+INSTANCES[0]+' '+INSTANCES[1]+' VM name: demo-tpu-vm-01'
                        sections=[{'label':'','items':['1 x TPU subblock']},{'label':'subblock ID:','items':[BLOCKS[0]]},{'label':label+':','items':INSTANCES[:2]},{'label':'VM name:','items':['demo-tpu-vm-01']}]
                        rendered=project_alert(event(raw,sections))['impact_scope']
                        self.assertIn(label+':\n\n- '+INSTANCES[0]+'\n- '+INSTANCES[1],rendered)
                        self.assertNotIn('\n\nVM\n\n',rendered)
                        self.assertIn('VM name:\n\n- demo-tpu-vm-01',rendered)
                        self.assertEqual(plain(rendered),plain(raw))
                        for identifier in [BLOCKS[0],*INSTANCES[:2]]:
                            self.assertEqual(rendered.count(identifier),1)

    def test_vm_name_and_vm_instance_id_are_separate_fields_without_stray_prefix(self):
        for order in [0,1]:
            scope=['VM Instance Id: '+INSTANCES[0],'VM name: demo-tpu-vm-01']
            if order:scope.reverse()
            raw='1 x TPU subblock subblock ID: '+BLOCKS[0]+'\n'+'\n'.join(scope)
            groups=[{'label':'VM Instance Id:','items':[INSTANCES[0]]},{'label':'VM name:','items':['demo-tpu-vm-01']}]
            if order:groups.reverse()
            sections=[{'label':'','items':['1 x TPU subblock']},{'label':'subblock ID:','items':[BLOCKS[0]]},*groups]
            notice=build_customer_notice(event(raw,sections))
            rendered=project_alert(event(raw,sections))['impact_scope']
            self.assertEqual(plain(rendered),plain(raw))
            self.assertIn('VM Instance Id:\n\n- '+INSTANCES[0],rendered)
            self.assertNotIn('\n\nVM\n\n',notice['message'])

    def test_screenshot_ids_grouped_once_in_source_order(self):
        sections=[{'label':'','items':['3 x TPU subblock']},{'label':'subblock ID:','items':BLOCKS},{'label':'Instance Id:','items':INSTANCES}]
        before=event(SOURCE,sections);saved=copy.deepcopy(before)
        notice=build_customer_notice(before)
        scope=alert_display_fields({'message_markdown':notice['message']})['impact_scope']
        self.assertTrue(notice['message'].endswith('**影响范围：**\n\n'+scope))
        self.assertIn('3 x TPU subblock\n\nsubblock ID:\n\n- '+BLOCKS[0],scope)
        self.assertIn('Instance Id:\n\n- '+INSTANCES[0],scope)
        for identifier in BLOCKS+INSTANCES:
            self.assertIn('- '+identifier,scope)
            self.assertEqual(scope.count(identifier),1)
        self.assertEqual(plain(scope),plain(SOURCE))
        self.assertEqual(before,saved)
        self.assertEqual(notice['power_details']['impact_scope'],SOURCE)

    def test_all_layouts_keep_every_character_and_extra_note(self):
        note='恢复条件：电源稳定后按批次恢复；所属业务组：training-group-a。'
        bases=[SOURCE, SOURCE.replace('\n',' '), SOURCE.replace('\n','\r\n'), SOURCE.replace('\n','\n\n'),
               SOURCE.replace('subblock ID:','子块编号：').replace('Instance Id:','实例ID：'),
               SOURCE.replace('subblock ID:','subblock\nID:').replace('Instance Id:','Instance\r\nId:')]
        for source in bases:
            for extra in ['\n'+note,' '+note,'\nVM ID:\nvm-synthetic-a\nvm-synthetic-b\n'+note]:
                with self.subTest(source=source,extra=extra):
                    raw=source+extra
                    block_label='子块编号：' if '子块编号' in source else 'subblock ID:'
                    instance_label='实例ID：' if '实例ID' in source else 'Instance Id:'
                    extras=([{'label':'VM ID:','items':['vm-synthetic-a','vm-synthetic-b']}] if 'VM ID:' in extra else [])
                    sections=[{'label':'','items':['3 x TPU subblock']},{'label':block_label,'items':BLOCKS},{'label':instance_label,'items':INSTANCES},*extras,{'label':'','items':[note]}]
                    scope=project_alert(event(raw,sections))['impact_scope']
                    self.assertEqual(plain(scope),plain(raw))
                    for identifier in BLOCKS+INSTANCES:
                        self.assertEqual(scope.count(identifier),1)
                    self.assertIn(note,scope)

    def test_single_scope_and_unknown_are_still_compact(self):
        for raw in ['30 x TPU subblock','']:
            expected=raw or '尚未提供'
            self.assertTrue(build_customer_notice(event(raw))['message'].endswith('**影响范围：** '+expected))

    def test_unknown_fields_and_identifiers_are_never_dropped(self):
        raw='范围待调整\nCustom label: 任意附加说明\n短编号: x1\nGPU serial:\nSN-123\nNote: 属于业务 team_x'
        scope=project_alert(event(raw))['impact_scope']
        self.assertEqual(plain(scope),plain(raw))
        for line in raw.splitlines():self.assertIn(line,scope)

    def test_duplicate_ids_are_preserved_in_their_groups(self):
        raw='Zone us-west8-a\nsubblock ID: '+BLOCKS[0]+'\nZone us-west8-b\nsubblock ID: '+BLOCKS[0]
        scope=project_alert(event(raw))['impact_scope']
        self.assertEqual(scope.count(BLOCKS[0]),2)
        self.assertEqual(plain(scope),plain(raw))

    def test_rendering_does_not_clip_large_extracted_scope(self):
        identifiers=[f'{i:032x}' for i in range(120)]
        raw='120 x TPU subblock\nsubblock ID:\n'+'\n'.join(identifiers)+'\n附加信息：末尾完整保留'
        sections=[{'label':'','items':['120 x TPU subblock']},{'label':'subblock ID:','items':identifiers},{'label':'附加信息：','items':['末尾完整保留']}]
        notice=build_customer_notice(event(raw,sections))
        self.assertEqual(notice['power_details']['impact_scope'],raw)
        scope=project_alert(event(raw,sections))['impact_scope']
        self.assertEqual(plain(scope),plain(raw))
        for identifier in identifiers:self.assertIn('- '+identifier,scope)

    def test_multiline_fallback_times_keep_notes_and_api_fields(self):
        value=event(SOURCE)
        value['power_details'].update(start_time_text=None,start_source_text='明天上午开始\n以供应商当地时间为准',end_time_text=None,end_source_text='供电稳定后恢复\n预计分批启动',duration_minutes=None,duration_source_text='预计半天\n最终以现场恢复为准')
        api=project_alert(value)
        self.assertEqual(api['maintenance_start_time'],'明天上午开始\n\n以供应商当地时间为准')
        self.assertEqual(api['expected_end_time'],'供电稳定后恢复\n\n预计分批启动')
        self.assertEqual(api['maintenance_duration'],'预计半天\n\n最终以现场恢复为准')
        self.assertEqual(api['affected_resources'],['Cloud TPU Pod / Slices','Associated TPU Hosts'])

    def test_bot_adapters_use_identical_formatted_message_without_transport(self):
        value=event(SOURCE);notice=build_customer_notice(value)
        for kind,adapter in [('dingtalk',DingTalkNotificationAdapter),('feishu',FeishuNotificationAdapter)]:
            mapped=adapter({'enabled':True,'channel':kind,'url':'https://example.test/webhook'}).map_payload({'customer_notice':notice})
            text=mapped['markdown']['text'] if kind=='dingtalk' else mapped['card']['elements'][0]['text']['content']
            self.assertEqual(text,notice['message'])
        api=project_alert(value)
        self.assertEqual(api['message_markdown'],notice['message'])
        self.assertEqual(alert_display_fields(api),api)

    def test_unsafe_source_markup_stays_literal(self):
        raw=SOURCE+'\n# malicious heading\n**false field：** <script>x</script>\n[link](https://example.test)'
        msg=build_customer_notice(event(raw))['message']
        self.assertNotIn('\n# malicious',msg)
        self.assertIn(r'\# malicious',msg)
        self.assertIn(r'\*\*false field：\*\*',msg)
        self.assertEqual(plain(project_alert(event(raw))['impact_scope']),plain(raw))
