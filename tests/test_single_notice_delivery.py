"""Isolation tests: fake mail/model/adapters only, never contact configured bots."""
import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from monitor.notifications import dispatch_one
from monitor.store import Store, now
from tests.test_notice_pipeline import mail, rule, model, details


class Adapter:
    def __init__(self, callback=None, failure=False):
        self.sent = []
        self.callback = callback
        self.failure = failure

    def send(self, payload, *, idempotency_key):
        self.sent.append((idempotency_key, copy.deepcopy(payload)))
        if self.callback:
            self.callback()
        if self.failure:
            raise RuntimeError('synthetic private error')
        return {'http_status': 200, 'provider_accepted': True, 'customer_acknowledged': False}


class SingleNoticeDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)/'state.sqlite3'
        self.store = Store(self.path, notification_priorities=('P0',))

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def queue(self, models=False):
        self.store.record(mail(), rule(), model_enabled=models)

    def test_same_email_routes_once_to_each_enabled_channel(self):
        self.queue()
        self.assertEqual(self.store.outbox_route(['customer-a', 'customer-b', 'customer-a']), 2)
        self.assertEqual(self.store.outbox_route(['customer-a', 'customer-b']), 0)
        self.assertEqual(self.store.outbox_counts(), {'pending':2})
        one, two = Adapter(), Adapter()
        self.assertTrue(dispatch_one(self.store, one, channel_id='customer-a'))
        self.assertTrue(dispatch_one(self.store, two, channel_id='customer-b'))
        self.assertNotEqual(one.sent[0][0], two.sent[0][0])
        self.assertEqual(self.store.outbox_counts(), {'delivered':2})
        self.assertFalse(dispatch_one(self.store, one, channel_id='customer-a'))
        self.store.record(mail(), rule(), model_enabled=True)
        self.store.model_finish(self.store.model_job(), model(details(affected_racks=7)))
        self.assertEqual(self.store.outbox_counts(), {'delivered':2})

    def test_one_failed_channel_does_not_requeue_other_successful_channel(self):
        self.queue()
        self.store.outbox_route(['a', 'b'])
        self.assertTrue(dispatch_one(self.store, Adapter(), channel_id='a'))
        dispatch_one(self.store, Adapter(failure=True), channel_id='b')
        self.assertEqual(self.store.outbox_counts('a'), {'delivered':1})
        self.assertEqual(self.store.outbox_counts('b'), {'pending':1})
        self.assertEqual(self.store.outbox_health('b')['retrying'], 1)
        self.assertEqual(self.store.outbox_health('a')['last_error'], '')
        self.assertIsNone(self.store.outbox_job('a'))
        self.assertIsNone(self.store.outbox_job('b'))

    def test_pending_models_enrich_all_destinations_before_first_send(self):
        self.queue(models=True)
        self.store.outbox_route(['a', 'b'])
        self.assertIsNone(self.store.outbox_job('a'))
        self.store.model_finish(self.store.model_job(), model(details(zones=['us-central2-b'], affected_instances=22)))
        one, two = Adapter(), Adapter()
        self.assertTrue(dispatch_one(self.store, one, channel_id='a'))
        self.assertTrue(dispatch_one(self.store, two, channel_id='b'))
        self.assertEqual(one.sent[0][1]['power_details'], two.sent[0][1]['power_details'])
        self.assertEqual(one.sent[0][1]['power_details']['affected_instances'],22)
        self.assertEqual(self.store.outbox_counts(), {'delivered':2})

    def test_first_send_freezes_all_destinations_and_retry_payload(self):
        self.queue(models=True)
        self.store.outbox_route(['a', 'b'])
        job = self.store.model_job()
        self.store.model_failure(job, 'Synthetic initial model timeout')
        late=lambda:self.store.model_finish(job, model(details(zones=['us-central2-b'])))
        first, second=Adapter(callback=late), Adapter(failure=True)
        self.assertTrue(dispatch_one(self.store, first, channel_id='a'))
        dispatch_one(self.store, second, channel_id='b')
        snapshot=second.sent[0]
        self.assertEqual(snapshot[1]['power_details']['zones'], [])
        self.assertEqual(self.store.events()[0]['power_details']['zones'], ['us-central2-b'])
        due=self.store.db.execute("SELECT next_at FROM outbox WHERE channel_id='b'").fetchone()[0]
        retry=Adapter()
        with patch('monitor.store.time.time', return_value=due+1):
            self.assertTrue(dispatch_one(self.store, retry, channel_id='b'))
        self.assertEqual(retry.sent[0], snapshot)
        self.assertEqual(self.store.outbox_counts(), {'delivered':2})

    def test_adding_another_channel_never_replays_already_routed_mail(self):
        self.queue()
        self.store.outbox_route(['a'])
        dispatch_one(self.store, Adapter(), channel_id='a')
        self.assertEqual(self.store.outbox_route(['a', 'new-customer']),0)
        self.assertIsNone(self.store.outbox_job('new-customer'))
        self.store.record(mail('new-email'), rule())
        self.assertEqual(self.store.outbox_route(['a', 'new-customer']),2)
        self.assertEqual(self.store.outbox_counts('new-customer'), {'pending':1})

    def test_delete_cancels_only_its_own_pending_deliveries(self):
        self.queue()
        self.store.outbox_route(['a', 'b'])
        self.assertEqual(self.store.outbox_cancel_channel('a'), 1)
        self.assertEqual(self.store.outbox_counts('a'), {'cancelled':1})
        self.assertEqual(self.store.outbox_counts('b'), {'pending':1})
        self.assertTrue(dispatch_one(self.store, Adapter(), channel_id='b'))

    def test_restart_recovers_claim_without_unfreezing_or_new_model_submission(self):
        self.queue()
        self.store.outbox_route(['a'])
        claimed=self.store.outbox_job('a')
        self.assertEqual(claimed['status'],'processing')
        self.assertIsNone(self.store.outbox_job('a'))
        self.store.db.close()
        self.store=Store(self.path, notification_priorities=('P0',))
        self.store.outbox_recover()
        recovered=self.store.outbox_job('a')
        self.assertEqual(recovered['key'],claimed['key'])
        self.assertEqual(recovered['payload'],claimed['payload'])
        self.assertEqual(recovered['frozen'],1)
        self.store.outbox_finish(recovered['key'])
        self.assertEqual(self.store.outbox_counts(), {'delivered':1})

    def test_legacy_supplements_are_retired_receipts_are_retained(self):
        self.queue()
        first=dict(self.store.db.execute('SELECT * FROM outbox').fetchone())
        self.store.outbox_finish(first['key'], {'http_status':200})
        with self.store.db:
            self.store.db.execute("DELETE FROM state WHERE key='single_notice_outbox_v1'")
            self.store.db.execute("INSERT INTO outbox (key,event_id,payload,created_at,base_key,kind,revision,channel_id) VALUES (?,?,?,?,?,'update',2,'')",
                (first['key']+':update:2:old','m1',first['payload'],now(),first['base_key']))
        self.store.db.close()
        self.store=Store(self.path, notification_priorities=('P0',))
        self.assertEqual(self.store.outbox_counts(), {'delivered':1})
        self.assertEqual(self.store.db.execute("SELECT status FROM outbox WHERE kind='update'").fetchone()[0], 'superseded')
        self.assertEqual(json.loads(self.store.db.execute("SELECT receipt FROM outbox WHERE key=?",(first['key'],)).fetchone()[0]), {'http_status':200})
        self.assertEqual(self.store.outbox_route(['new-customer']),0)
        self.assertIsNone(self.store.outbox_job())

    def old_schema(self):
        legacy=Path(self.temp.name)/'old.sqlite3'
        db=sqlite3.connect(legacy)
        db.execute("""CREATE TABLE outbox(key TEXT PRIMARY KEY,event_id TEXT NOT NULL,payload TEXT NOT NULL,
            status TEXT DEFAULT 'pending',attempts INTEGER DEFAULT 0,next_at REAL DEFAULT 0,
            error TEXT DEFAULT '',created_at TEXT NOT NULL)""")
        payload={'id':'old-unsent','priority':'P0','source':'gmail',
            'customer_notice':{'schema_version':'powerwatch.customer-notice.v1','message':'Synthetic P0'},
            'notification':{'kind':'initial','revision':1,'idempotency_key':'old-unsent:P0'}}
        db.execute("INSERT INTO outbox (key,event_id,payload,created_at) VALUES (?,?,?,?)",
            ('old-unsent:P0','old-unsent',json.dumps(payload),now()))
        delivered={**payload,'id':'old-sent'}
        db.execute("INSERT INTO outbox (key,event_id,payload,status,created_at) VALUES (?,?,?,'delivered',?)",
            ('old-sent:P0','old-sent',json.dumps(delivered),now()))
        db.commit();db.close()
        self.store.db.close()
        self.store=Store(legacy, notification_priorities=('P0',))

    def test_true_old_schema_without_channel_config_can_deliver_unsent_to_first_channel(self):
        self.old_schema()
        self.assertEqual(self.store.outbox_prepare_channels([]),1)
        self.assertEqual(self.store.outbox_route(['first-channel']),1)
        adapter=Adapter()
        self.assertTrue(dispatch_one(self.store,adapter,channel_id='first-channel'))
        self.assertEqual(adapter.sent[0][1]['id'],'old-unsent')
        self.assertEqual(self.store.outbox_counts(),{'delivered':2})
        self.assertEqual(self.store.outbox_route(['second-channel']),0)
        self.assertIsNone(self.store.outbox_job('second-channel'))

    def test_true_old_schema_with_disabled_legacy_never_redirects_its_queue(self):
        self.old_schema()
        self.assertEqual(self.store.outbox_prepare_channels(['legacy']),0)
        self.assertEqual(self.store.outbox_route(['new-customer']),0)
        self.assertIsNone(self.store.outbox_job('new-customer'))
        self.assertEqual(self.store.outbox_counts('legacy'),{'delivered':1,'pending':1})
        adapter=Adapter()
        self.assertTrue(dispatch_one(self.store,adapter,channel_id='legacy'))
        self.assertEqual(adapter.sent[0][0],'old-unsent:P0')
        self.assertEqual(self.store.outbox_counts('legacy'),{'delivered':2})

if __name__ == '__main__':
    unittest.main()
