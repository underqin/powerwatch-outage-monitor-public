"""DingTalk member selection and real Markdown mentions, with no real sends."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from monitor.channel_config import (
    DEFAULTS, channel_test_payload, load_notification_channels,
    merge_notification_config, public_notification_settings,
    save_notification_channels, upsert_notification_channel,
)
from monitor.notifications import DingTalkNotificationAdapter, validate_notification_config
from monitor.service import Monitor
from monitor.store import Store


def config(**changes):
    return {**DEFAULTS, 'channel':'dingtalk', 'enabled':True,
            'url':'https://receiver.example.test/bot?token=not-real', **changes}


def notice():
    return {'customer_notice': {'schema_version':'powerwatch.customer-notice.v1',
            'title':'TPU机房非计划性断电预警', 'source':'gmail', 'message':'### TPU机房非计划性断电预警\n\n**影响数量：** 尚未提供'}}


class MentionConfigTests(unittest.TestCase):
    def test_old_config_defaults_none_without_enabling_mentions(self):
        old = {'channel':'dingtalk', 'enabled':True, 'url':'https://receiver.example.test/bot'}
        validated = validate_notification_config(old)
        self.assertEqual(validated['mention_mode'], 'none')
        self.assertEqual(validated['mention_mobiles'], [])
        self.assertEqual(validated['mention_user_ids'], [])
        mapped = DingTalkNotificationAdapter(old).map_payload(notice())
        self.assertEqual(mapped['at'], {'isAtAll':False})
        self.assertNotIn('@', mapped['markdown']['text'])

    def test_members_accept_mobile_and_user_id_deduplicate_and_mask_publicly(self):
        previous = config(mention_mode='members', mention_mobiles=['13900000001', '13900000001'],
                          mention_user_ids=['dummy_member_001', 'dummy_member_001'])
        validated = validate_notification_config(previous)
        self.assertEqual(validated['mention_mobiles'], ['13900000001'])
        self.assertEqual(validated['mention_user_ids'], ['dummy_member_001'])
        public = public_notification_settings(validated)
        self.assertEqual(public['mention_mode'], 'members')
        self.assertEqual(public['mention_mobile_count'], 1)
        self.assertEqual(public['mention_user_id_count'], 1)
        self.assertTrue(public['has_mention_mobiles'])
        self.assertTrue(public['has_mention_user_ids'])
        self.assertIn('*', public['mention_mobiles_hint'][0])
        self.assertIn('*', public['mention_user_ids_hint'][0])
        self.assertNotIn('13900000001', json.dumps(public))
        self.assertNotIn('dummy_member_001', json.dumps(public))

    def test_empty_edit_preserves_targets_and_explicit_clear_removes(self):
        original = config(mention_mode='members', mention_mobiles=['13900000001'], mention_user_ids=['member_001'])
        retained = merge_notification_config(original, {'mention_mobiles':[], 'mention_user_ids':[]})
        self.assertEqual(retained['mention_mobiles'], original['mention_mobiles'])
        self.assertEqual(retained['mention_user_ids'], original['mention_user_ids'])
        one_cleared = merge_notification_config(original, {'clear_mention_mobiles':True})
        self.assertEqual(one_cleared['mention_mobiles'], [])
        self.assertEqual(one_cleared['mention_user_ids'], ['member_001'])
        both_cleared = merge_notification_config(original, {'mention_mode':'none', 'clear_mention_mobiles':True,
                                                          'clear_mention_user_ids':True})
        self.assertEqual(both_cleared['mention_mobiles'], [])
        self.assertEqual(both_cleared['mention_user_ids'], [])

    def test_member_edits_append_deduplicate_and_preserve_saved_selection(self):
        original = config(id='channel-a', mention_mode='members',
                          mention_mobiles=['13900000001'], mention_user_ids=['member_001'])
        snapshot = json.dumps(original, sort_keys=True)
        added = merge_notification_config(original, {
            'mention_mobiles': ['13900000002', '13900000001', '13900000002'],
            'mention_user_ids': ['member_002', 'member_001']})
        self.assertEqual(added['mention_mobiles'], ['13900000001', '13900000002'])
        self.assertEqual(added['mention_user_ids'], ['member_001', 'member_002'])
        self.assertEqual(json.dumps(original, sort_keys=True), snapshot)

    def test_public_target_ids_are_opaque_scoped_and_stable_on_config_refresh(self):
        original = config(id='channel-a', mention_mode='members',
                          mention_mobiles=['13900000001'], mention_user_ids=['member_001'])
        public = public_notification_settings(original)
        refreshed = public_notification_settings({**original, 'name': '重新命名', 'timeout_seconds': 20})
        self.assertEqual(public['mention_mobile_targets'], refreshed['mention_mobile_targets'])
        self.assertEqual(public['mention_user_id_targets'], refreshed['mention_user_id_targets'])
        self.assertEqual(set(public['mention_mobile_targets'][0]), {'id', 'hint'})
        encoded = json.dumps(public)
        for raw in ('13900000001', 'member_001', 'token=not-real'):
            self.assertNotIn(raw, encoded)
        other_channel = public_notification_settings({**original, 'id': 'channel-b'})
        self.assertNotEqual(public['mention_mobile_targets'][0]['id'],
                            other_channel['mention_mobile_targets'][0]['id'])

    def test_identical_masked_hints_can_be_removed_individually_in_both_lists(self):
        original = config(id='channel-a', mention_mode='members',
                          mention_mobiles=['13900000001', '13911111101'],
                          mention_user_ids=['member_001', 'member_101'])
        public = public_notification_settings(original)
        for field in ('mention_mobile_targets', 'mention_user_id_targets'):
            self.assertEqual(public[field][0]['hint'], public[field][1]['hint'])
            self.assertNotEqual(public[field][0]['id'], public[field][1]['id'])
        edited = merge_notification_config(original, {'remove_mention_target_ids': [
            public['mention_mobile_targets'][0]['id'], public['mention_user_id_targets'][1]['id']]})
        self.assertEqual(edited['mention_mobiles'], ['13911111101'])
        self.assertEqual(edited['mention_user_ids'], ['member_001'])
        self.assertEqual(original['mention_mobiles'], ['13900000001', '13911111101'])

    def test_remove_and_add_are_validated_as_one_final_selection(self):
        original = config(id='channel-a', mention_mode='members', mention_mobiles=['13900000001'])
        identifier = public_notification_settings(original)['mention_mobile_targets'][0]['id']
        edited = merge_notification_config(original, {'remove_mention_target_ids': [identifier],
            'mention_mobiles': ['13900000002']})
        self.assertEqual(edited['mention_mobiles'], ['13900000002'])
        with self.assertRaises(ValueError) as caught:
            merge_notification_config(original, {'remove_mention_target_ids': [identifier]})
        self.assertIn('至少一个', str(caught.exception))
        cleared = merge_notification_config(original, {'remove_mention_target_ids': [identifier],
            'mention_mode': 'none'})
        self.assertEqual(cleared['mention_mobiles'], [])

    def test_unknown_stale_and_cross_channel_ids_reject_entire_edit(self):
        original = config(id='channel-a', mention_mode='members', mention_mobiles=['13900000001', '13900000002'])
        public = public_notification_settings(original)
        valid_id = public['mention_mobile_targets'][0]['id']
        other_id = public_notification_settings({**original, 'id': 'channel-b'})['mention_mobile_targets'][1]['id']
        stale_config = {**original, 'mention_mobiles': ['13900000001']}
        stale_id = public['mention_mobile_targets'][1]['id']
        for previous, identifiers in ((original, [valid_id, 'mt_' + '0' * 64]),
                                      (original, [valid_id, other_id]),
                                      (stale_config, [valid_id, stale_id])):
            snapshot = json.dumps(previous, sort_keys=True)
            with self.subTest(count=len(previous['mention_mobiles'])), self.assertRaises(ValueError) as caught:
                merge_notification_config(previous, {'remove_mention_target_ids': identifiers,
                    'mention_mobiles': ['13900000003']})
            self.assertIn('刷新', str(caught.exception))
            self.assertEqual(json.dumps(previous, sort_keys=True), snapshot)
            self.assertNotIn('139000000', str(caught.exception))
        with patch('monitor.channel_config._MENTION_TARGET_KEY', b'different-private-process-key'):
            with self.assertRaises(ValueError) as caught:
                merge_notification_config(original, {'remove_mention_target_ids': [valid_id]})
            self.assertIn('刷新', str(caught.exception))

    def test_bad_removal_inputs_and_non_dingtalk_removals_rejected(self):
        original = config(id='channel-a', mention_mode='members', mention_mobiles=['13900000001'])
        identifier = public_notification_settings(original)['mention_mobile_targets'][0]['id']
        for bad in ('not-a-list', [None], [{}], [True], ['private-phone'], [identifier] * 201):
            with self.subTest(kind=type(bad).__name__), self.assertRaises(ValueError) as caught:
                merge_notification_config(original, {'remove_mention_target_ids': bad})
            self.assertNotIn('private-phone', str(caught.exception))
        with self.assertRaises(ValueError) as caught:
            merge_notification_config(original, {'channel': 'feishu', 'enabled': False,
                                                 'remove_mention_target_ids': [identifier]})
        self.assertIn('仅支持钉钉', str(caught.exception))
        for channel in ('webhook', 'feishu'):
            with self.subTest(channel=channel), self.assertRaises(ValueError) as caught:
                merge_notification_config(config(channel=channel), {'mention_mobiles': ['13900000001']})
            self.assertIn('仅支持钉钉', str(caught.exception))

    def test_combined_member_limit_after_deduplication_and_removal(self):
        values = ['13900000' + f'{index:03d}' for index in range(100)]
        original = config(id='channel-a', mention_mode='members', mention_mobiles=values)
        retained = merge_notification_config(original, {'mention_mobiles': values * 2})
        self.assertEqual(retained['mention_mobiles'], values)
        with self.assertRaises(ValueError) as caught:
            merge_notification_config(original, {'mention_mobiles': ['13900000999']})
        self.assertIn('最多 100', str(caught.exception))
        identifier = public_notification_settings(original)['mention_mobile_targets'][0]['id']
        exchanged = merge_notification_config(original, {'remove_mention_target_ids': [identifier],
            'mention_mobiles': ['13900000999']})
        self.assertEqual(len(exchanged['mention_mobiles']), 100)
        self.assertNotIn(values[0], exchanged['mention_mobiles'])
        self.assertIn('13900000999', exchanged['mention_mobiles'])

    def test_switch_type_discards_all_dingtalk_member_settings(self):
        original = config(mention_mode='members', mention_mobiles=['13900000001'], mention_user_ids=['member_001'])
        switched = merge_notification_config(original, {'channel':'feishu', 'enabled':False})
        self.assertEqual(switched['mention_mode'], 'none')
        self.assertEqual(switched['mention_mobiles'], [])
        self.assertEqual(switched['mention_user_ids'], [])

    def test_invalid_member_inputs_are_rejected_without_echoing_values(self):
        cases = [
            {'mention_mode':'members'}, {'mention_mode':'PRIVATE-MODE'},
            {'mention_mobiles':'PRIVATE-LIST'}, {'mention_user_ids':'PRIVATE-LIST'},
            {'mention_mobiles':['PRIVATE-PHONE']}, {'mention_mobiles':['13900000001\n@all']},
            {'mention_user_ids':['PRIVATE-UID<script>']}, {'mention_user_ids':['x\n@all']},
            {'mention_user_ids':['all']}, {'mention_user_ids':['everyone']},
            {'mention_mobiles':['13900000001']*101}, {'mention_user_ids':[True]},
            {'channel':'feishu', 'mention_mode':'all'},
            {'channel':'webhook', 'mention_mobiles':['13900000001']},
        ]
        for changes in cases:
            with self.subTest(keys=list(changes)), self.assertRaises(ValueError) as caught:
                validate_notification_config(config(**changes))
            self.assertNotIn('PRIVATE', str(caught.exception))
            self.assertNotIn('13900000001', str(caught.exception))
        with self.assertRaises(ValueError):
            merge_notification_config(config(), {'clear_mention_mobiles':'yes'})

    def test_legacy_migration_keeps_none_and_roundtrip_private_collection_keeps_selection(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            legacy = {'channel':'dingtalk', 'enabled':True, 'url':'https://receiver.example.test/bot'}
            (directory/'notifications.json').write_text(json.dumps(legacy))
            channels = load_notification_channels(directory)
            self.assertEqual(channels[0]['id'], 'legacy')
            self.assertEqual(channels[0]['mention_mode'], 'none')
            channels, edited = upsert_notification_channel(channels, {'id':'legacy', 'mention_mode':'members',
                'mention_mobiles':['13900000001'], 'mention_user_ids':['member_001']})
            save_notification_channels(directory, channels)
            loaded = load_notification_channels(directory)
            self.assertEqual(loaded[0]['mention_mode'], 'members')
            self.assertEqual(loaded[0]['mention_mobiles'], edited['mention_mobiles'])
            self.assertEqual(loaded[0]['mention_user_ids'], edited['mention_user_ids'])
            self.assertEqual((directory/'notifications.json').stat().st_mode & 0o777, 0o600)


class MentionPayloadTests(unittest.TestCase):
    def test_member_body_and_at_fields_match_both_mobile_and_user_id(self):
        adapter = DingTalkNotificationAdapter(config(mention_mode='members', mention_mobiles=['13900000001'],
                                                     mention_user_ids=['member_001']))
        original = notice()
        before = json.dumps(original)
        mapped = adapter.map_payload(original)
        self.assertEqual(mapped['msgtype'], 'markdown')
        self.assertEqual(mapped['at'], {'isAtAll':False, 'atMobiles':['13900000001'], 'atUserIds':['member_001']})
        self.assertIn('@13900000001', mapped['markdown']['text'])
        self.assertIn('@member_001', mapped['markdown']['text'])
        self.assertEqual(json.dumps(original), before)

    def test_all_excludes_specific_targets_even_when_retained_for_future_edit(self):
        adapter = DingTalkNotificationAdapter(config(mention_mode='all', mention_mobiles=['13900000001'],
                                                     mention_user_ids=['member_001']))
        mapped = adapter.map_payload(notice())
        self.assertEqual(mapped['at'], {'isAtAll':True})
        self.assertIn('@所有人', mapped['markdown']['text'])
        self.assertNotIn('13900000001', mapped['markdown']['text'])
        self.assertNotIn('member_001', mapped['markdown']['text'])

    def test_none_ignores_retained_targets_and_never_adds_mentions(self):
        adapter = DingTalkNotificationAdapter(config(mention_mode='none', mention_mobiles=['13900000001'],
                                                     mention_user_ids=['member_001']))
        mapped = adapter.map_payload(notice())
        self.assertEqual(mapped['at'], {'isAtAll':False})
        self.assertNotIn('@', mapped['markdown']['text'])

    def test_manual_channel_test_uses_saved_members_but_no_real_mail_or_outbox(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            store = Store(directory/'monitor.sqlite3')
            gmail = MagicMock()
            gmail.connected = False
            monitor = Monitor(directory, store, gmail)
            saved = monitor.save_notification_settings(config(name='成员提醒测试', enabled=False,
                mention_mode='members', mention_mobiles=['13900000001'], mention_user_ids=['member_001']))
            response = MagicMock()
            response.status = 200
            response.read.return_value = b'{"errcode":0,"errmsg":"ok"}'
            response.__enter__.return_value = response
            opener = MagicMock()
            opener.open.return_value = response
            try:
                with patch('monitor.notifications.urllib.request.build_opener', return_value=opener):
                    receipt = monitor.test_notification_channel(saved['id'])
                body = json.loads(opener.open.call_args.args[0].data)
                self.assertEqual(body['at']['atMobiles'], ['13900000001'])
                self.assertEqual(body['at']['atUserIds'], ['member_001'])
                self.assertIn('不是实际断电通知', body['markdown']['text'])
                self.assertIn('@member_001', body['markdown']['text'])
                self.assertTrue(receipt['provider_accepted'])
                self.assertEqual(store.outbox_counts(), {})
                self.assertEqual(store.model_counts(), {})
                gmail.assert_not_called()
                self.assertEqual(gmail.method_calls, [])
                self.assertNotIn('13900000001', json.dumps(saved))
            finally:
                store.db.close()


if __name__ == '__main__':
    unittest.main()
