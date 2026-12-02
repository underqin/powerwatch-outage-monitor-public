"""Independent maintenance inbox. No mail outbox or customer notification side effects."""
import base64
import hashlib
import json
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

from monitor.http_client import ApiError, request_json

RESOURCE = re.compile(r'(?://compute.googleapis.com/|https://www.googleapis.com/compute/v1/|https://compute.googleapis.com/compute/v1/)?projects/([a-zA-Z0-9_-]+)/zones/([a-zA-Z0-9_-]+)/reservations/([a-zA-Z0-9_-]+)')
STATES = {'SCHEDULED', 'STARTED', 'SUCCEEDED', 'CANCELLED'}


def parse_event(entry, test_log_id=None):
    if not isinstance(entry, dict):
        raise ValueError('LogEntry must be an object')
    log_id = 'maintenance.googleapis.com%2Fmaintenance_events'
    if test_log_id is not None:
        if not re.fullmatch(r'pw-maintenance-test-[a-zA-Z0-9-]+', test_log_id):
            raise ValueError('Invalid synthetic test log id')
        log_id = test_log_id
    if not str(entry.get('logName', '')).endswith('/logs/' + log_id):
        raise ValueError('Not a maintenance_events LogEntry')
    payload = entry.get('jsonPayload')
    if not isinstance(payload, dict):
        raise ValueError('Missing jsonPayload')
    resource = payload.get('resource')
    if not isinstance(resource, dict):
        raise ValueError('Missing resource')
    name, state = payload.get('name'), payload.get('state')
    if not isinstance(name, str) or not name or not isinstance(state, str) or state not in STATES:
        raise ValueError('Missing event name or unsupported state')
    match = RESOURCE.fullmatch(str(resource.get('resourceName', '')))
    if not match:
        raise ValueError('Unsupported resource: expected zonal Compute Reservation')
    for value in (entry.get('timestamp'), payload.get('maintenanceScheduledStartTime'), payload.get('maintenanceScheduledEndTime')):
        if value is not None:
            if not isinstance(value, str) or not value:
                raise ValueError('Invalid timestamp')
            stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if stamp.tzinfo is None:
                raise ValueError('Timestamp must include timezone')
    return {'name': name, 'state': state, 'resource': resource['resourceName'],
            'project': match[1], 'zone': match[2], 'reservation': match[3],
            'scheduled_start': payload.get('maintenanceScheduledStartTime'),
            'scheduled_end': payload.get('maintenanceScheduledEndTime'),
            'event_time': entry.get('timestamp')}


class GoogleREST:
    """Token provider is injected; credentials never enter persisted events."""
    def __init__(self, token_provider):
        self.token_provider = token_provider

    def call(self, url, payload=None):
        # Pull may wait server-side for messages; use a dedicated timeout without
        # changing the shared HTTP defaults used by the existing mail pipeline.
        return request_json(url, headers={'Authorization': 'Bearer ' + self.token_provider()},
                            payload=payload, timeout=60)

    def pages(self, path):
        token, seen = '', set()
        while True:
            response = self.call('https://compute.googleapis.com/compute/v1/' + path +
                                 ('?' + urlencode({'pageToken': token}) if token else ''))
            if not isinstance(response, dict) or not isinstance(response.get('items', []), list):
                raise ValueError('Invalid Compute response')
            if response.get('warning', {}).get('code') not in (None, 'NO_RESULTS_ON_PAGE'):
                raise ValueError('Incomplete Compute response')
            yield from response.get('items', [])
            token = response.get('nextPageToken', '')
            if not token:
                break
            if not isinstance(token, str):
                raise ValueError('Invalid pagination token')
            if token in seen:
                raise ValueError('Repeated pagination token')
            seen.add(token)

    def resolve(self, event):
        path = 'projects/{project}/zones/{zone}/reservations/{reservation}'.format(**event)
        result = []
        for block in self.pages(path + '/reservationBlocks'):
            name = block.get('name', '')
            if not isinstance(name, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', name):
                raise ValueError('Invalid Block name')
            for sub in self.pages(path + '/reservationBlocks/' + name + '/reservationSubBlocks'):
                maintenance = sub.get('reservationSubBlockMaintenance', {}).get('upcomingGroupMaintenance') or {}
                if maintenance.get('maintenanceStatus') == 'PENDING':
                    result.append({'block': name, 'name': sub.get('name'), 'id': sub.get('id'),
                                   'physical_subblock': sub.get('physicalTopology', {}).get('subBlock'),
                                   'window_start': maintenance.get('windowStartTime'),
                                   'window_end': maintenance.get('windowEndTime'), 'status': 'PENDING'})
        return result


class MaintenanceStore:
    def __init__(self, path, initialize=True):
        self.path = Path(path)
        if not initialize:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS maintenance_inbox (
                key TEXT PRIMARY KEY, raw TEXT NOT NULL, source TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', event TEXT, result TEXT,
                attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
                error TEXT, received_at REAL NOT NULL, queried_at REAL)''')
        self.path.chmod(0o600)

    @contextmanager
    def connect(self, readonly=False):
        target = self.path.resolve().as_uri() + '?mode=ro' if readonly else self.path
        db = sqlite3.connect(target, timeout=30, uri=readonly)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def ingest(self, raw, source='pubsub'):
        # Log content deduplication survives redelivery under a different Pub/Sub message id.
        canonical = json.dumps(raw, sort_keys=True, ensure_ascii=False)
        key = hashlib.sha256((source + canonical).encode()).hexdigest()
        with self.connect() as db:
            db.execute('INSERT OR IGNORE INTO maintenance_inbox(key,raw,source,received_at) VALUES(?,?,?,?)',
                       (key, canonical, source, time.time()))
        return key

    def process(self, resolver, now=None, source=None, test_log_id=None):
        if test_log_id is not None and source != 'cloud-test':
            raise ValueError('Synthetic log parsing requires isolated cloud-test source')
        now = time.time() if now is None else now
        with self.connect() as db:
            rows = db.execute("SELECT * FROM maintenance_inbox WHERE status IN ('pending','retry') AND retry_at<=? AND (? IS NULL OR source=?) ORDER BY received_at LIMIT 20", (now, source, source)).fetchall()
        for row in rows:
            event, result, error = None, None, None
            try:
                event = parse_event(json.loads(row['raw']), test_log_id=test_log_id)
            except (ValueError, TypeError, AttributeError):
                status, error = 'quarantined', 'invalid_or_unsupported_event'
            else:
                try:
                    result = resolver.resolve(event) if event['state'] == 'SCHEDULED' else []
                    status = 'resolved' if event['state'] == 'SCHEDULED' else 'recorded'
                except ApiError as exc:
                    status, error = 'retry', ('permission_denied' if exc.status == 403 else 'api_error_' + str(exc.status))
                except Exception:
                    status, error = 'retry', 'query_failed'
            attempts = row['attempts'] + 1
            with self.connect() as db:
                db.execute('UPDATE maintenance_inbox SET status=?,event=?,result=?,attempts=?,retry_at=?,error=?,queried_at=? WHERE key=?',
                           (status, json.dumps(event), json.dumps(result), attempts,
                            now + min(3600, 30 * 2 ** min(attempts - 1, 7)), error, now, row['key']))
        return len(rows)

    def records(self):
        with self.connect(readonly=True) as db:
            rows = db.execute('SELECT key,source,status,event,result,attempts,error,received_at,queried_at,retry_at FROM maintenance_inbox ORDER BY received_at DESC,rowid DESC LIMIT 100').fetchall()
        return [{**dict(row), 'event': json.loads(row['event'] or 'null'),
                 'result': json.loads(row['result'] or 'null')} for row in rows]


def validate_subscription(subscription):
    if not isinstance(subscription, str) or not re.fullmatch(r'projects/[a-zA-Z0-9_-]+/subscriptions/[a-zA-Z0-9_.~+%-]+', subscription):
        raise ValueError('Expected full subscription path')


def pull_once(api, subscription, store, source='pubsub'):
    validate_subscription(subscription)
    base = 'https://pubsub.googleapis.com/v1/' + subscription
    response = api.call(base + ':pull', {'maxMessages': 20})
    for item in response.get('receivedMessages', []):
        try:
            raw = json.loads(base64.b64decode(item['message']['data'], validate=True))
        except (ValueError, KeyError, TypeError):
            # Preserve undecodable data for later offline analysis; never store ACK handles.
            raw = {'invalid_message': True, 'message': item.get('message')}
        store.ingest(raw, source=source)
        # ACK only after durable commit. Query retries are independent of Pub/Sub retention.
        api.call(base + ':acknowledge', {'ackIds': [item['ackId']]})
