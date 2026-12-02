"""Seed out-of-scope historical rows without extending the production API."""
import json
import time

from monitor.store import now


def seed_legacy_notice(store, message, priority, *, queued=True, model_status=None):
    if priority not in ('P1', 'P2'):
        raise ValueError('This fixture seeds historical out-of-scope records only')
    store.record(message, None)
    timestamp = now()
    with store.db:
        store.db.execute('''INSERT INTO events (id,thread_id,subject,sender,received_at,
            detected_at,body,priority,category,reason,needs_review,sender_match,status,
            matched_keywords,demo,power_details) VALUES (?,?,?,?,?,?,?,?,?,?,0,0,'new','{}',0,'{}')''',
            (message['id'], message['thread_id'], message['subject'], message['sender'],
             message['received_at'], timestamp, message['body'], priority,
             '历史通知', 'Synthetic historical record'))
        if queued:
            key = message['id'] + ':' + priority
            payload = {**{name: message[name] for name in ('id', 'subject', 'sender', 'received_at')},
                       'detected_at': timestamp, 'priority': priority, 'category': '历史通知',
                       'reason': 'Synthetic historical record', 'needs_review': False,
                       'status': 'new', 'power_details': {}, 'customer_notice': {'message': 'Historical notice'}}
            store.db.execute('''INSERT INTO outbox (key,event_id,payload,created_at,base_key,channel_id)
                VALUES (?,?,?,?,?,'legacy')''', (key, message['id'], json.dumps(payload), timestamp, key))
        if model_status:
            store.db.execute('''INSERT INTO model_jobs (id,message,priority,status,created_at)
                VALUES (?,?,?,?,?)''', (message['id'], json.dumps(message), priority, model_status, time.time()))
