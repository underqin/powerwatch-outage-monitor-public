from .diagnostics import emit, facts_summary, fingerprint
import json
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from .power_notice import extract_power_details
from .notifications import build_customer_notice


MODEL_EXTRACTION_WAIT_SECONDS = 30


def now():
    return datetime.now(timezone.utc).isoformat()


def _merge_power_details(previous, incoming):
    """Keep known facts, but correct old cell counts misread as identifiers."""
    details = {**previous, 'evidence': dict(previous.get('evidence') or {})}

    def has_fact(value):
        return value is not None and value not in ('unknown', '', [], {})

    for name, value in incoming.items():
        if not has_fact(value):
            continue
        if name == 'resolution_known' and not value:
            continue
        if name.endswith('_estimated'):
            fact = name.removesuffix('_estimated')
            if fact == 'duration':
                fact = 'duration_minutes'
            if not (has_fact(incoming.get(fact)) or
                    (fact in ('start_time', 'end_time') and has_fact(incoming.get(fact + '_text')))):
                continue
        if name == 'scope_text' and ' '.join(str(details.get(name, '')).split()).casefold() == ' '.join(value.split()).casefold():
            continue
        if name == 'evidence':
            details[name] = {**details.get(name, {}), **value}
        else:
            details[name] = value

    # A source wall clock and an offset timestamp describe the same field.
    # Prefer the new grounded representation, never a stale cached timezone.
    for field in ('start_time', 'end_time'):
        if has_fact(incoming.get(field)):
            details[field + '_text'] = None
            details['evidence'].pop(field + '_text', None)
        elif has_fact(incoming.get(field + '_text')):
            details[field] = None
            details['evidence'].pop(field, None)
    if (incoming.get('resolution_known') is False and
            incoming.get('evidence', {}).get('resolution_known') and
            not has_fact(incoming.get('end_time')) and not has_fact(incoming.get('end_time_text'))):
        details.update(end_time=None, end_time_text=None, end_time_estimated=False, resolution_known=False)
        for field in ('end_time', 'end_time_text', 'end_time_estimated'):
            details['evidence'].pop(field, None)

    # A literal "Affected TPU cells: 6" is a quantity. Prior parser versions
    # cached "6" as a cell ID; an empty new ID list must remove that mistake.
    count = incoming.get('affected_cells')
    count_evidence = incoming.get('evidence', {}).get('affected_cells')
    location_counts = any(row.get('affected_cells') is not None for row in incoming.get('affected_locations', []))
    location_evidence = incoming.get('evidence', {}).get('affected_locations')
    if ((count is not None and count_evidence) or (location_counts and location_evidence)) and not incoming.get('cells'):
        old_cells = details.get('cells', [])
        quantity_words = {'approximately', 'about', 'around', 'estimated', 'roughly', 'approx'}
        details['cells'] = [cell for cell in old_cells if not str(cell).isdecimal() and str(cell).lower() not in quantity_words]
        if not details['cells']:
            details.get('evidence', {}).pop('cells', None)
    if len(incoming.get('affected_locations', [])) > 1:
        for name in ('affected_cells', 'affected_racks', 'affected_instances'):
            if incoming.get(name) is None:
                details[name] = None
                details[name + '_estimated'] = False
                details.get('evidence', {}).pop(name, None)
                details.get('evidence', {}).pop(name + '_estimated', None)
    return details


class Store:
    def __init__(self, path, alert_priorities=None, notification_priorities=None):
        self.alert_priorities = frozenset(('P0',) if alert_priorities is None else alert_priorities)
        if self.alert_priorities != {'P0'}:
            raise ValueError('告警范围仅支持 P0')
        self.notification_priorities = frozenset(('P0',) if notification_priorities is None else notification_priorities)
        if self.notification_priorities != {'P0'}:
            raise ValueError('客户通知范围仅支持 P0')
        self.model_wait_enabled = True
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY, scanned_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS mails (
                id TEXT PRIMARY KEY, thread_id TEXT, subject TEXT, sender TEXT,
                received_at TEXT, body TEXT NOT NULL DEFAULT '', labels TEXT NOT NULL DEFAULT '[]',
                scanned_at TEXT NOT NULL, monitor_eligible INTEGER NOT NULL DEFAULT 1,
                present INTEGER NOT NULL DEFAULT 1, rule_result TEXT, model_result TEXT);
            CREATE INDEX IF NOT EXISTS mails_received ON mails (received_at DESC, id DESC);
            CREATE TABLE IF NOT EXISTS gmail_tasks (
                id TEXT PRIMARY KEY,refresh_labels INTEGER NOT NULL DEFAULT 0,
                priority INTEGER NOT NULL DEFAULT 10,status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,next_at REAL NOT NULL DEFAULT 0,error TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,updated_at REAL NOT NULL,version INTEGER NOT NULL DEFAULT 1,
                claimed_at REAL,claim_token TEXT);
            CREATE INDEX IF NOT EXISTS gmail_tasks_due ON gmail_tasks (status,priority,next_at,created_at);
            CREATE TABLE IF NOT EXISTS gmail_generations (
                id TEXT PRIMARY KEY,status TEXT NOT NULL,started_at REAL NOT NULL,
                baseline_history TEXT,expected INTEGER NOT NULL DEFAULT 0,error TEXT NOT NULL DEFAULT '',
                listed_complete INTEGER NOT NULL DEFAULT 0,completed_at TEXT);
            CREATE TABLE IF NOT EXISTS gmail_inventory (
                generation TEXT NOT NULL,id TEXT NOT NULL,required_version INTEGER NOT NULL,
                deleted INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(generation,id));
            CREATE TABLE IF NOT EXISTS mail_deletions (id TEXT PRIMARY KEY,deleted_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY, thread_id TEXT, subject TEXT, sender TEXT,
                received_at TEXT, detected_at TEXT, body TEXT, priority TEXT,
                category TEXT, reason TEXT, needs_review INTEGER, sender_match INTEGER,
                status TEXT, matched_keywords TEXT, demo INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS model_jobs (
                id TEXT PRIMARY KEY, message TEXT NOT NULL, priority TEXT NOT NULL,
                attempts INTEGER DEFAULT 0, next_at REAL DEFAULT 0,
                status TEXT DEFAULT 'pending', error TEXT DEFAULT '',created_at REAL NOT NULL DEFAULT 0,
                source_priority INTEGER NOT NULL DEFAULT 10);
            CREATE TABLE IF NOT EXISTS outbox (
                key TEXT PRIMARY KEY, event_id TEXT NOT NULL, payload TEXT NOT NULL,
                status TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0,
                next_at REAL DEFAULT 0, error TEXT DEFAULT '', created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS customer_alert_feed (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                public_id TEXT NOT NULL UNIQUE,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL);
        """)
        # Older databases didn't retain model enqueue time. Migrate unfinished jobs
        # from their recorded scan time; never invent an old age from the email date.
        with self.lock, self.db:
            self.db.execute("INSERT OR IGNORE INTO state (key,value) VALUES ('customer_alert_stream_epoch',?)",
                (uuid.uuid4().hex,))
            mail_columns = {row['name'] for row in self.db.execute('PRAGMA table_info(mails)')}
            if 'model_skip_reason' not in mail_columns:
                self.db.execute("ALTER TABLE mails ADD COLUMN model_skip_reason TEXT NOT NULL DEFAULT ''")
            if 'scope_skip_reason' not in mail_columns:
                self.db.execute("ALTER TABLE mails ADD COLUMN scope_skip_reason TEXT NOT NULL DEFAULT ''")
            event_columns = {row['name'] for row in self.db.execute('PRAGMA table_info(events)')}
            if 'power_details' not in event_columns:
                self.db.execute("ALTER TABLE events ADD COLUMN power_details TEXT NOT NULL DEFAULT '{}'")
            outbox_columns = {row['name'] for row in self.db.execute('PRAGMA table_info(outbox)')}
            for column, declaration in (("base_key", "TEXT NOT NULL DEFAULT ''"),
                    ("fingerprint", "TEXT NOT NULL DEFAULT ''"), ("revision", "INTEGER NOT NULL DEFAULT 1"),
                    ("kind", "TEXT NOT NULL DEFAULT 'initial'"), ("receipt", "TEXT"), ("sent_at", "TEXT"),
                    ("channel_id", "TEXT NOT NULL DEFAULT 'legacy'"), ("frozen", "INTEGER NOT NULL DEFAULT 0"),
                    ("scope_cancel_reason", "TEXT NOT NULL DEFAULT ''")):
                if column not in outbox_columns:
                    self.db.execute(f'ALTER TABLE outbox ADD COLUMN {column} {declaration}')
            self.db.execute("""UPDATE outbox SET base_key=key WHERE base_key=''
                AND json_extract(payload,'$.priority')='P0'""")
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(model_jobs)")}
            if "created_at" not in columns:
                self.db.execute("ALTER TABLE model_jobs ADD COLUMN created_at REAL NOT NULL DEFAULT 0")
            if "source_priority" not in columns:
                self.db.execute("ALTER TABLE model_jobs ADD COLUMN source_priority INTEGER NOT NULL DEFAULT 10")
            for column in ('skip_kind', 'skipped_from_status'):
                if column not in columns:
                    self.db.execute(f"ALTER TABLE model_jobs ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            self.db.execute("CREATE INDEX IF NOT EXISTS model_jobs_due ON model_jobs (status,source_priority,priority,created_at,next_at)")
            rows = self.db.execute("""SELECT j.id,
                COALESCE(m.scanned_at,s.scanned_at) AS scanned_at FROM model_jobs j
                LEFT JOIN mails m ON m.id=j.id LEFT JOIN seen s ON s.id=j.id
                WHERE j.status!='done' AND j.created_at<=0""").fetchall()
            for row in rows:
                timestamp = time.time()
                if row["scanned_at"]:
                    try:
                        scanned = datetime.fromisoformat(row["scanned_at"])
                        if scanned.tzinfo is None:
                            scanned = scanned.replace(tzinfo=timezone.utc)
                        timestamp = scanned.timestamp()
                    except (TypeError, ValueError, OverflowError):
                        pass
                self.db.execute("UPDATE model_jobs SET created_at=? WHERE id=?", (timestamp, row["id"]))

        self._migrate_single_notice_outbox()

    def _migrate_single_notice_outbox(self):
        """Retain receipts but retire unsent revisions from the old supplement policy."""
        with self.lock, self.db:
            self.db.execute("CREATE INDEX IF NOT EXISTS outbox_channel_due ON outbox (channel_id,status,next_at,created_at)")
            self.db.execute("""UPDATE outbox SET frozen=1 WHERE event_id IN
                (SELECT id FROM events WHERE priority='P0') AND
                (attempts>0 OR receipt IS NOT NULL OR sent_at IS NOT NULL OR status='delivered')""")
            if self.get('single_notice_outbox_v1'):
                return
            groups = self.db.execute("""SELECT DISTINCT o.event_id,o.channel_id FROM outbox o
                JOIN events e ON e.id=o.event_id WHERE e.priority='P0'""").fetchall()
            for group in groups:
                rows = self.db.execute("SELECT * FROM outbox WHERE event_id=? AND channel_id=? ORDER BY created_at,revision,key",
                    (group['event_id'], group['channel_id'])).fetchall()
                active = [row for row in rows if row['status'] in ('pending', 'processing')]
                sent = any(row['status'] == 'delivered' or row['receipt'] or row['sent_at'] for row in rows)
                if sent:
                    for row in active:
                        self.db.execute("UPDATE outbox SET status='superseded',error='' WHERE key=?", (row['key'],))
                elif active:
                    keep = next((row for row in active if row['frozen']), active[0])
                    for row in active:
                        if row['key'] != keep['key']:
                            self.db.execute("UPDATE outbox SET status='superseded',error='' WHERE key=?", (row['key'],))
                    if not keep['frozen']:
                        event = self.db.execute('SELECT * FROM events WHERE id=?', (group['event_id'],)).fetchone()
                        if event:
                            payload = self._notice_payload(dict(event), keep['key'])
                            self.db.execute("UPDATE outbox SET payload=?,kind='initial',revision=1 WHERE key=?",
                                (json.dumps(payload, ensure_ascii=False), keep['key']))
            self.set('single_notice_outbox_v1', now())

    def get(self, key, default=None):
        with self.lock:
            row = self.db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set(self, key, value):
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, str(value)))

    def publish_customer_alerts(self, projector, batch_size=500):
        """Append ready P0 snapshots without claiming any push or model job.

        Initial model extraction can enrich the first notice for up to 30
        seconds; a failed attempt releases the source fallback immediately.
        Snapshot publication is independent of bot configuration and freezes only
        this pull feed: later classification/extraction changes cannot produce a
        second API notification for the same email.
        """
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or not 1 <= batch_size <= 500:
            raise ValueError('客户告警发布批次无效')
        with self.lock, self.db:
            rows = self.db.execute('''SELECT e.* FROM events e
                JOIN mails m ON m.id=e.id
                LEFT JOIN model_jobs j ON j.id=e.id
                WHERE e.demo=0 AND e.status!='excluded' AND e.priority='P0'
                    AND m.present=1 AND m.monitor_eligible=1 AND m.scope_skip_reason=''
                    AND (?=0 OR j.id IS NULL OR j.status!='pending' OR j.attempts>0
                        OR j.created_at+?<=?)
                    AND NOT EXISTS (SELECT 1 FROM customer_alert_feed f WHERE f.event_id=e.id)
                ORDER BY e.detected_at,e.id LIMIT ?''',
                (int(self.model_wait_enabled), MODEL_EXTRACTION_WAIT_SECONDS, time.time(), batch_size)).fetchall()
            for row in rows:
                event = dict(row)
                event['power_details'] = json.loads(event.get('power_details') or '{}')
                event['matched_keywords'] = json.loads(event['matched_keywords'])
                for name in ('needs_review', 'sender_match', 'demo'):
                    event[name] = bool(event[name])
                payload = projector(event)
                if not isinstance(payload, dict) or not isinstance(payload.get('id'), str) or not 1 <= len(payload['id']) <= 128:
                    raise ValueError('客户告警快照标识无效')
                serialized = json.dumps(payload, ensure_ascii=False, allow_nan=False)
                self.db.execute('''INSERT INTO customer_alert_feed (event_id,public_id,payload,created_at)
                    VALUES (?,?,?,?)''', (event['id'], payload['id'], serialized, now()))
                emit('api.snapshot_created', event['id'], public_id=payload['id'], facts=facts_summary(event.get('power_details')))
            return len(rows)

    def _customer_alert_stream(self):
        epoch = self.db.execute("SELECT value FROM state WHERE key='customer_alert_stream_epoch'").fetchone()[0]
        high_water = self.db.execute('SELECT COALESCE(MAX(sequence),0) FROM customer_alert_feed').fetchone()[0]
        return {'epoch': epoch, 'high_water': high_water}

    def customer_alert_stream(self):
        """A durable stream identity and insertion watermark, independent of dates."""
        with self.lock:
            return self._customer_alert_stream()

    @staticmethod
    def _customer_alert_visible(row):
        return bool(row['current_priority'] == 'P0' and not row['current_demo'] and
                    row['current_status'] != 'excluded' and row['present'] and
                    row['monitor_eligible'] and row['scope_skip_reason'] == '')

    def customer_alerts(self, after_sequence=0, limit=100):
        """Read bounded pages, advancing over entries which are no longer visible.

        Hidden entries retain their sequence and immutable snapshot for audit.
        Advancing over them keeps a polling client from getting stuck; a newly
        ready model-only P0 is appended later even if its mail date is older.
        """
        if isinstance(after_sequence, bool) or not isinstance(after_sequence, int) or after_sequence < 0:
            raise ValueError('客户告警游标无效')
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError('客户告警分页大小无效')
        with self.lock:
            stream = self._customer_alert_stream()
            if after_sequence > stream['high_water']:
                raise ValueError('客户告警游标超过当前数据范围')
            rows = self.db.execute('''SELECT f.sequence,f.payload,
                    e.priority AS current_priority,e.demo AS current_demo,e.status AS current_status,
                    m.present,m.monitor_eligible,m.scope_skip_reason
                FROM customer_alert_feed f LEFT JOIN events e ON e.id=f.event_id
                LEFT JOIN mails m ON m.id=f.event_id
                WHERE f.sequence>? AND f.sequence<=? ORDER BY f.sequence LIMIT ?''',
                (after_sequence, stream['high_water'], limit)).fetchall()
            items = [{'sequence': row['sequence'], 'payload': json.loads(row['payload'])}
                     for row in rows if self._customer_alert_visible(row)]
            next_sequence = rows[-1]['sequence'] if rows else after_sequence
            return {**stream, 'items': items, 'next_sequence': next_sequence,
                    'has_more': next_sequence < stream['high_water']}

    def customer_alert(self, public_id):
        """Return an existing public snapshot only while its source remains eligible."""
        if not isinstance(public_id, str) or not 1 <= len(public_id) <= 128:
            return None
        with self.lock:
            row = self.db.execute('''SELECT f.sequence,f.payload,
                    e.priority AS current_priority,e.demo AS current_demo,e.status AS current_status,
                    m.present,m.monitor_eligible,m.scope_skip_reason
                FROM customer_alert_feed f LEFT JOIN events e ON e.id=f.event_id
                LEFT JOIN mails m ON m.id=f.event_id WHERE f.public_id=?''', (public_id,)).fetchone()
            if not row or not self._customer_alert_visible(row):
                return None
            return {'sequence': row['sequence'], 'payload': json.loads(row['payload'])}

    def has_seen(self, message_id):
        with self.lock:
            return self.db.execute("SELECT 1 FROM seen WHERE id=?", (message_id,)).fetchone() is not None

    def has_model_record(self, message_id):
        """All durable job states prevent scans from submitting the same email again."""
        with self.lock:
            return self.db.execute("SELECT 1 FROM model_jobs WHERE id=?", (message_id,)).fetchone() is not None

    def has_mail(self, message_id):
        with self.lock:
            return self.db.execute("SELECT 1 FROM mails WHERE id=?", (message_id,)).fetchone() is not None

    def cached_incoming_batches(self, batch_size=200):
        """Local-only rule calibration; no Gmail or model calls, bounded reads."""
        cursor = ''
        while True:
            with self.lock:
                rows = self.db.execute('''SELECT id,thread_id,subject,sender,received_at,body,labels,model_result
                    FROM mails WHERE present=1 AND monitor_eligible=1 AND id>? ORDER BY id LIMIT ?''',
                    (cursor, batch_size)).fetchall()
            if not rows:
                return
            batch = []
            for row in rows:
                message = dict(row)
                message['labels'] = json.loads(message['labels'])
                message['model_result'] = json.loads(message['model_result']) if message['model_result'] else None
                batch.append(message)
            yield batch
            cursor = rows[-1]['id']

    def _cache_mail(self, message, monitor_eligible=True):
        """Update the mailbox view without changing durable classification or dedup state."""
        if message.get("demo", False):
            return
        labels = message.get("labels", [])
        if not isinstance(labels, (list, tuple)) or any(not isinstance(label, str) for label in labels):
            raise ValueError("邮件标签格式无效")
        self.db.execute("""INSERT INTO mails
            (id,thread_id,subject,sender,received_at,body,labels,scanned_at,monitor_eligible,present)
            VALUES (?,?,?,?,?,?,?,?,?,1)
            ON CONFLICT(id) DO UPDATE SET thread_id=excluded.thread_id,subject=excluded.subject,
                sender=excluded.sender,received_at=excluded.received_at,body=excluded.body,
                labels=excluded.labels,scanned_at=excluded.scanned_at,
                monitor_eligible=excluded.monitor_eligible,present=1""", (
            message["id"], message.get("thread_id", message["id"]), message.get("subject", "（无主题）"),
            message.get("sender", ""), message.get("received_at", ""), message.get("body", ""),
            json.dumps(sorted(set(labels)), ensure_ascii=False), now(), int(bool(monitor_eligible))))

    def cache_mail(self, message, monitor_eligible=True):
        with self.lock, self.db:
            self._cache_mail(message, monitor_eligible)

    def update_mail_labels(self, message_id, labels):
        if not isinstance(labels, (list, tuple)) or any(not isinstance(label, str) for label in labels):
            raise ValueError("邮件标签格式无效")
        # Deleted/drafted/sent mail remains visible but is not a newly received notification.
        label_set = set(labels)
        eligible = not label_set.intersection({"DRAFT", "TRASH"}) and ("SENT" not in label_set or "INBOX" in label_set)
        with self.lock, self.db:
            self.db.execute("UPDATE mails SET labels=?,monitor_eligible=?,present=1 WHERE id=?", (
                json.dumps(sorted(set(labels)), ensure_ascii=False), int(eligible), message_id))

    def mark_mail_deleted(self, message_id):
        with self.lock, self.db:
            self.db.execute("UPDATE mails SET present=0 WHERE id=?", (message_id,))
            self.db.execute("INSERT OR REPLACE INTO mail_deletions VALUES (?,?)", (message_id, time.time()))
            self.db.execute("UPDATE gmail_inventory SET deleted=1 WHERE id=?", (message_id,))
            # An authoritative permanent deletion resolves unreadable queued tasks.
            # In-flight claims keep their token so their late response cannot revive the mail.
            self.db.execute("""UPDATE gmail_tasks SET status='done',attempts=0,next_at=0,error='',
                claim_token=NULL,claimed_at=NULL,updated_at=? WHERE id=? AND status IN ('pending','failed')""",
                (time.time(), message_id))

    def recover_gmail_tasks(self):
        """Only run at worker startup, after the previous process has stopped."""
        with self.lock, self.db:
            self.db.execute("UPDATE gmail_tasks SET status='pending',claim_token=NULL,claimed_at=NULL,next_at=0 WHERE status='processing'")

    def gmail_enqueue(self, message_id, refresh_labels=False, priority=0, generation=None):
        timestamp = time.time()
        with self.lock, self.db:
            row = self.db.execute("SELECT * FROM gmail_tasks WHERE id=?", (message_id,)).fetchone()
            if row is None:
                self.db.execute("""INSERT INTO gmail_tasks
                    (id,refresh_labels,priority,created_at,updated_at) VALUES (?,?,?,?,?)""",
                    (message_id, int(refresh_labels), int(priority), timestamp, timestamp))
                version = 1
            else:
                version = row["version"]
                if row['status'] == 'failed':
                    # History-page replays and inventory listings are not a
                    # successful retry. Preserve the failure and its deadline.
                    version += 1
                    self.db.execute("""UPDATE gmail_tasks SET refresh_labels=MAX(refresh_labels,?),
                        priority=MIN(priority,?),updated_at=?,version=? WHERE id=?""",
                        (int(refresh_labels), int(priority), timestamp, version, message_id))
                elif row["status"] == "done":
                    if refresh_labels or not self.has_mail(message_id):
                        version += 1
                        self.db.execute("""UPDATE gmail_tasks SET refresh_labels=?,priority=?,status='pending',
                            attempts=0,next_at=0,error='',created_at=?,updated_at=?,version=? WHERE id=?""",
                            (int(refresh_labels), int(priority),
                             timestamp, timestamp, version, message_id))
                elif row["status"] == "processing":
                    # A change arriving during retrieval needs a later read; never lose it on finish.
                    version += 1
                    self.db.execute("""UPDATE gmail_tasks SET refresh_labels=MAX(refresh_labels,?),
                        priority=MIN(priority,?),updated_at=?,version=? WHERE id=?""",
                        (int(refresh_labels), int(priority), timestamp, version, message_id))
                else:
                    self.db.execute("""UPDATE gmail_tasks SET refresh_labels=MAX(refresh_labels,?),
                        priority=MIN(priority,?),updated_at=? WHERE id=?""",
                        (int(refresh_labels), int(priority), timestamp, message_id))
            if generation:
                self.db.execute("""INSERT INTO gmail_inventory (generation,id,required_version) VALUES (?,?,?)
                    ON CONFLICT(generation,id) DO UPDATE SET required_version=MAX(required_version,excluded.required_version)""",
                    (generation, message_id, version))
        return version

    def gmail_claim(self):
        timestamp = time.time()
        token = str(threading.get_ident()) + ":" + str(time.time_ns())
        with self.lock, self.db:
            # A single UPDATE obtains SQLite's writer lock before choosing a task.
            self.db.execute("""UPDATE gmail_tasks SET status='processing',claimed_at=?,claim_token=?
                WHERE id=(SELECT id FROM gmail_tasks WHERE status IN ('pending','failed') AND next_at<=?
                    ORDER BY priority,CASE WHEN attempts=0 THEN 0 ELSE 1 END,created_at,id LIMIT 1)
                    AND status IN ('pending','failed')""", (timestamp, token, timestamp))
            row = self.db.execute("SELECT * FROM gmail_tasks WHERE claim_token=? AND status='processing'", (token,)).fetchone()
        return dict(row) if row else None

    def gmail_finish(self, task, deleted=False):
        with self.lock, self.db:
            row = self.db.execute("SELECT * FROM gmail_tasks WHERE id=? AND claim_token=? AND status='processing'", (task["id"], task["claim_token"])).fetchone()
            if not row:
                return
            tombstone = self.db.execute("SELECT deleted_at FROM mail_deletions WHERE id=?", (task["id"],)).fetchone()
            deleted_in_flight = tombstone and tombstone["deleted_at"] >= task["claimed_at"]
            changed = row["version"] != task["version"] and not deleted_in_flight and not deleted
            self.db.execute("""UPDATE gmail_tasks SET status=?,attempts=0,next_at=0,error='',
                claim_token=NULL,claimed_at=NULL,updated_at=? WHERE id=?""",
                ("pending" if changed else "done", time.time(), task["id"]))
            if deleted:
                self.mark_mail_deleted(task["id"])
            # A concurrent history deletion wins over a body response already in flight.
            self.db.execute("""UPDATE mails SET present=0 WHERE id=? AND EXISTS
                (SELECT 1 FROM mail_deletions d WHERE d.id=mails.id AND d.deleted_at>=?)""",
                (task["id"], task["claimed_at"]))

    def gmail_failure(self, task, error):
        with self.lock, self.db:
            row = self.db.execute("SELECT * FROM gmail_tasks WHERE id=? AND claim_token=? AND status='processing'", (task["id"], task["claim_token"])).fetchone()
            if not row:
                return
            deleted = self.db.execute("SELECT 1 FROM mail_deletions WHERE id=? AND deleted_at>=?",
                (task["id"], task["claimed_at"])).fetchone()
            if deleted:
                self.db.execute("""UPDATE gmail_tasks SET status='done',attempts=0,next_at=0,error='',
                    claim_token=NULL,claimed_at=NULL,updated_at=? WHERE id=?""", (time.time(), task["id"]))
                self.db.execute("UPDATE mails SET present=0 WHERE id=?", (task["id"],))
                return
            attempts = row["attempts"] + 1
            self.db.execute("""UPDATE gmail_tasks SET status=?,attempts=?,next_at=?,error=?,
                claim_token=NULL,claimed_at=NULL,updated_at=? WHERE id=?""",
                ("failed" if attempts >= 3 else "pending", attempts,
                 time.time() + min(300, 15 * 2 ** min(attempts, 5)), str(error)[:300], time.time(), task["id"]))

    def gmail_health(self):
        with self.lock:
            rows = self.db.execute("SELECT * FROM gmail_tasks WHERE status!='done'").fetchall()
        output = {key: 0 for key in ("pending", "processing", "failed", "retrying", "live_pending", "live_processing", "live_failed", "live_retrying")}
        pending, live_pending, errors = [], [], []
        for row in rows:
            output[row["status"]] += 1
            live = row["priority"] == 0
            if live:
                output["live_" + row["status"]] += 1
            if row["status"] in ("pending", "processing"):
                pending.append(row["created_at"])
                if live:
                    live_pending.append(row["created_at"])
                if row["attempts"]:
                    output["retrying"] += 1
                    if live:
                        output["live_retrying"] += 1
            if row["error"]:
                errors.append((row["updated_at"], row["error"]))
        for key, values in (("oldest_pending", pending), ("oldest_live_pending", live_pending)):
            timestamp = min(values) if values else None
            output[key + "_at"] = datetime.fromtimestamp(timestamp, timezone.utc).isoformat() if timestamp else None
            output[key + "_age_seconds"] = max(0, time.time() - timestamp) if timestamp else 0
        output["oldest_due_at"] = min((row["next_at"] for row in rows if row["status"] == "pending"), default=None)
        output["worker_error"] = max(errors)[1] if errors else ""
        return output

    def gmail_counts(self):
        return self.gmail_health()

    def begin_gmail_generation(self, baseline_history, expected=0):
        generation = str(time.time_ns())
        with self.lock, self.db:
            self.db.execute("INSERT INTO gmail_generations (id,status,started_at,baseline_history,expected) VALUES (?,?,?,?,?)",
                (generation, "enumerating", time.time(), str(baseline_history), int(expected)))
            self.set("backfill_generation", generation)
            self.set("full_sync_complete", "0")
        return generation

    def mark_history_gap(self):
        with self.lock, self.db:
            self.db.executemany("INSERT OR REPLACE INTO state VALUES (?,?)", (
                ("history_gap", "1"), ("history_gap_detected_at", str(time.time())), ("full_sync_complete", "0")))

    def gmail_generation_state(self, generation):
        with self.lock:
            row = self.db.execute("SELECT * FROM gmail_generations WHERE id=?", (generation,)).fetchone()
            if not row:
                return None
            counts = self.db.execute("""SELECT COUNT(*) total,
                SUM(CASE WHEN i.deleted=1 OR (t.status='done' AND t.version>=i.required_version) THEN 1 ELSE 0 END) completed,
                SUM(CASE WHEN i.deleted=0 AND t.status='failed' THEN 1 ELSE 0 END) failed
                FROM gmail_inventory i LEFT JOIN gmail_tasks t ON t.id=i.id WHERE i.generation=?""", (generation,)).fetchone()
        return {**dict(row), "total": counts["total"], "completed": counts["completed"] or 0, "failed": counts["failed"] or 0}

    def gmail_generation_listed(self, generation):
        with self.lock, self.db:
            self.db.execute("UPDATE gmail_generations SET listed_complete=1,status='processing' WHERE id=?", (generation,))

    def gmail_generation_failure(self, generation, error):
        with self.lock, self.db:
            self.db.execute("UPDATE gmail_generations SET status='failed',error=? WHERE id=?", (str(error)[:300], generation))
            self.set("full_sync_complete", "0")

    def resume_gmail_generation(self, generation):
        """Retry unread failed IDs without refreshing already completed inventory items."""
        with self.lock, self.db:
            state = self.gmail_generation_state(generation)
            if not state or not state["listed_complete"] or state["status"] == "complete":
                raise ValueError("没有可恢复的完整邮件清单")
            failed = self.db.execute("""SELECT t.id,t.priority,t.refresh_labels FROM gmail_inventory i
                JOIN gmail_tasks t ON t.id=i.id WHERE i.generation=? AND i.deleted=0 AND t.status='failed'""",
                (generation,)).fetchall()
            for task in failed:
                self.gmail_enqueue(task["id"], refresh_labels=bool(task["refresh_labels"]),
                    priority=task["priority"], generation=generation)
            self.db.execute("UPDATE gmail_generations SET status='processing' WHERE id=?", (generation,))
            self.set("full_sync_complete", "0")
        return len(failed)

    def finish_recent_gmail_generation(self, generation):
        """A successful limited scan is neither a failure nor full-mailbox coverage."""
        with self.lock, self.db:
            state = self.gmail_generation_state(generation)
            if not state or not state["listed_complete"] or state["completed"] != state["total"] or state["failed"]:
                raise ValueError("近期邮件扫描正文队列尚未成功完成")
            self.db.execute("UPDATE gmail_generations SET status='recent_complete',completed_at=?,error='' WHERE id=?", (now(), generation))
            self.set("recent_scan_complete", "1")
            self.set("full_sync_complete", "0")
            self.set("history_gap", "0")

    def finish_gmail_generation(self, generation):
        with self.lock, self.db:
            state = self.gmail_generation_state(generation)
            if not state or not state["listed_complete"] or state["completed"] != state["total"] or state["failed"]:
                raise ValueError("全量扫描正文队列尚未成功完成")
            try:
                gap_at = float(self.get("history_gap_detected_at", "0"))
            except (TypeError, ValueError):
                gap_at = 0
            if self.get("history_gap") == "1" and gap_at >= state["started_at"]:
                raise ValueError("本轮清单开始后增量游标过期，需要重新完整核对")
            health = self.gmail_health()
            if health["live_pending"] or health["live_processing"] or health["live_failed"]:
                raise ValueError("实时收件队列尚未成功完成")
            self.db.execute("""UPDATE mails SET present=CASE WHEN id IN (
                    SELECT id FROM gmail_inventory WHERE generation=? AND deleted=0
                    UNION SELECT id FROM gmail_tasks WHERE priority=0 AND status='done' AND updated_at>=?)
                AND NOT EXISTS (SELECT 1 FROM mail_deletions d WHERE d.id=mails.id AND d.deleted_at>=?)
                THEN 1 ELSE 0 END""", (generation, state["started_at"], state["started_at"]))
            count = self.db.execute("SELECT COUNT(*) FROM mails WHERE present=1").fetchone()[0]
            self.db.execute("UPDATE gmail_generations SET status='complete',completed_at=?,error='' WHERE id=?", (now(), generation))
            self.set("inventory_count", count)
            self.set("inventory_checked_at", now())
            self.set("full_sync_complete", "1")
            self.set("history_gap", "0")

    def reconcile_mail_inventory(self, message_ids):
        """Call only after a successful complete enumeration, never a partial page scan."""
        ids = set(message_ids)
        if any(not isinstance(message_id, str) or not message_id for message_id in ids):
            raise ValueError("邮件清单格式无效")
        with self.lock, self.db:
            # A temporary table avoids SQL variable limits for large mailboxes.
            self.db.execute("CREATE TEMP TABLE IF NOT EXISTS mail_inventory (id TEXT PRIMARY KEY)")
            self.db.execute("DELETE FROM mail_inventory")
            self.db.executemany("INSERT INTO mail_inventory VALUES (?)", ((message_id,) for message_id in ids))
            self.db.execute("""UPDATE mails SET present=CASE WHEN
                EXISTS (SELECT 1 FROM mail_inventory i WHERE i.id=mails.id) THEN 1 ELSE 0 END""")
            self.db.execute("DELETE FROM mail_inventory")

    @staticmethod
    def _mail_decision():
        return """CASE
            WHEN e.status='excluded' THEN 'non_notice'
            WHEN e.id IS NOT NULL AND e.needs_review=1 THEN 'review'
            WHEN e.id IS NOT NULL THEN 'notice'
            WHEN m.monitor_eligible=0 THEN 'unmonitored'
            WHEN j.status='failed' THEN 'failed'
            WHEN j.status='pending' THEN 'pending'
            WHEN j.status IN ('done','skipped') THEN 'non_notice'
            WHEN s.id IS NOT NULL THEN 'rule_only'
            ELSE 'unscanned' END"""

    @staticmethod
    def _mail_joins():
        return """FROM mails m
            LEFT JOIN seen s ON s.id=m.id
            LEFT JOIN model_jobs j ON j.id=m.id
            LEFT JOIN events e ON e.id=m.id AND e.demo=0 AND e.priority='P0'"""

    def _mail_columns(self, detail=False):
        body = "m.body," if detail else ""
        return f"""m.id,m.thread_id,m.subject,m.sender,m.received_at,{body}m.labels,m.scanned_at,
            m.monitor_eligible,m.present,m.rule_result,m.model_result,m.model_skip_reason,m.scope_skip_reason,
            j.status AS model_status,j.attempts AS model_attempts,j.error AS model_error,
            e.id AS event_id,e.priority,e.category,e.reason,e.needs_review,e.status,
            e.detected_at,e.sender_match,e.matched_keywords,
            {self._mail_decision()} AS decision"""

    @staticmethod
    def _mail_item(row, detail=False):
        item = dict(row)
        item["labels"] = json.loads(item["labels"])
        rule = json.loads(item.pop("rule_result")) if item.get("rule_result") else None
        model = json.loads(item.pop("model_result")) if item.get("model_result") else None
        item["rule_hit"] = isinstance(rule, dict)
        item["rule_reason"] = rule.get("reason", "") if rule else ""
        item["model_reason"] = model.get("reason", "") if model else ""
        if (rule and rule.get("matched_keywords", {}).get("simulation") and
                item.get("priority") == "P0" and model and not model.get("is_notice")):
            item["model_reason"] = "历史模型结论（模拟通路启用前，当前已按测试策略识别）：" + item["model_reason"]
        item["model_attempts"] = item["model_attempts"] or 0
        item["model_error"] = item["model_error"] or ""
        for key in ("monitor_eligible", "present", "needs_review"):
            item[key] = bool(item[key])
        item['recognition_eligible'] = item['monitor_eligible'] and not item['scope_skip_reason']
        item["decision_label"] = {
            "notice": "电力通知", "review": "待核查",
            "unmonitored": "不参与监控", "failed": "模型识别失败", "pending": "待模型识别",
            "non_notice": "非电力通知", "rule_only": "已规则扫描", "unscanned": "待扫描",
        }[item["decision"]]
        if item["model_status"] == "done" and model is None and item["event_id"] is None:
            item["decision_label"] = "已识别（旧记录）"
        item["rule_result"] = rule
        item["model_result"] = model
        item["event"] = {
            "id": item["event_id"], "priority": item["priority"], "category": item["category"],
            "reason": item["reason"], "needs_review": item["needs_review"], "status": item["status"],
            "detected_at": item["detected_at"], "sender_match": bool(item["sender_match"]),
            "matched_keywords": json.loads(item["matched_keywords"]) if item["matched_keywords"] else {},
        } if item["event_id"] else None
        item.pop("matched_keywords")
        item.pop("sender_match")
        return item

    def mails_page(self, page=1, page_size=50, search="", folder="all", classification="all"):
        """Page over the full current mailbox; list rows deliberately omit message bodies."""
        try:
            page, page_size = max(1, int(page)), max(1, min(100, int(page_size)))
        except (TypeError, ValueError):
            raise ValueError("分页参数无效")
        filters, params = ["m.present=1"], []
        folders = {"inbox": "INBOX", "sent": "SENT", "draft": "DRAFT", "spam": "SPAM", "trash": "TRASH"}
        folder = {"drafts": "draft"}.get(folder, folder)
        if folder in folders:
            filters.append("EXISTS (SELECT 1 FROM json_each(m.labels) WHERE value=?)")
            params.append(folders[folder])
        elif folder == "archived":
            filters.append("NOT EXISTS (SELECT 1 FROM json_each(m.labels) WHERE value IN ('INBOX','SENT','DRAFT','SPAM','TRASH'))")
        elif folder != "all":
            raise ValueError("邮件文件夹无效")
        if search:
            search = str(search)[:300]
            escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            filters.append("(m.subject LIKE ? ESCAPE '\\' OR m.sender LIKE ? ESCAPE '\\')")
            params.extend(["%" + escaped + "%"] * 2)
        classification = {"unrelated": "non_notice", "not_monitored": "unmonitored"}.get(classification, classification)
        valid = {"excluded", "notice", "review", "unmonitored", "failed", "pending", "non_notice", "rule_only", "unscanned"}
        if classification in ("notice", "alerts"):
            filters.append(f"({self._mail_decision()}) IN ('notice','review')")
        elif classification == "excluded":
            # Preserve the older audit query; the user-facing classification is non_notice.
            filters.append("e.status='excluded'")
        elif classification in valid:
            filters.append(f"({self._mail_decision()})=?")
            params.append(classification)
        elif classification != "all":
            raise ValueError("邮件识别状态无效")
        where = " WHERE " + " AND ".join(filters)
        with self.lock:
            total = self.db.execute("SELECT COUNT(*) " + self._mail_joins() + where, params).fetchone()[0]
            pages = (total + page_size - 1) // page_size
            page = min(page, max(1, pages))
            rows = self.db.execute("SELECT " + self._mail_columns() + " " + self._mail_joins() + where +
                " ORDER BY m.received_at DESC,m.id DESC LIMIT ? OFFSET ?", (*params, page_size, (page - 1) * page_size)).fetchall()
        return {"items": [self._mail_item(row) for row in rows], "total": total, "page": page,
                "page_size": page_size, "pages": pages}

    def mail_detail(self, message_id):
        with self.lock:
            row = self.db.execute("SELECT " + self._mail_columns(detail=True) + " " +
                self._mail_joins() + " WHERE m.id=?", (message_id,)).fetchone()
        return self._mail_item(row, detail=True) if row else None

    def mail_counts(self):
        with self.lock:
            total = self.db.execute("SELECT COUNT(*) FROM mails WHERE present=1").fetchone()[0]
            labels = self.db.execute("""SELECT j.value,COUNT(*) n FROM mails m,json_each(m.labels) j
                WHERE m.present=1 GROUP BY j.value""").fetchall()
            archived = self.db.execute("""SELECT COUNT(*) FROM mails m WHERE m.present=1 AND
                NOT EXISTS (SELECT 1 FROM json_each(m.labels) WHERE value IN ('INBOX','SENT','DRAFT','SPAM','TRASH'))""").fetchone()[0]
            deleted = self.db.execute("SELECT COUNT(*) FROM mails WHERE present=0").fetchone()[0]
            eligible = self.db.execute("SELECT COUNT(*) FROM mails WHERE present=1 AND monitor_eligible=1").fetchone()[0]
            recognition = self.db.execute("SELECT COUNT(*) FROM mails WHERE present=1 AND monitor_eligible=1 AND scope_skip_reason=''").fetchone()[0]
        counts = {row["value"]: row["n"] for row in labels}
        return {"total": total, "inbox": counts.get("INBOX", 0), "sent": counts.get("SENT", 0),
                "draft": counts.get("DRAFT", 0), "spam": counts.get("SPAM", 0), "trash": counts.get("TRASH", 0),
                "archived": archived, "deleted": deleted, "monitor_eligible": eligible,
                "recognition_eligible": recognition, "scope_filtered": eligible - recognition,
                "unread": counts.get("UNREAD", 0)}

    def record(self, message, result, model_enabled=False, model_source_priority=0, refresh_rule_result=False,
               model_skip_reason=None, scope_skip_reason=None):
        """Persist the event and seen ID together; replay after failures is harmless."""
        emit('mail.classified', message.get('id',''), body_chars=len(message.get('body','')),
             body_hash=fingerprint(message.get('body','')), priority=(result or {}).get('priority'),
             scope_filtered=bool(scope_skip_reason), model_skipped=bool(model_skip_reason), refresh=refresh_rule_result)
        with self.lock, self.db:
            if result and result.get('priority') != 'P0':
                result = None
            if refresh_rule_result:
                current = self.db.execute('SELECT labels,present,monitor_eligible FROM mails WHERE id=?', (message['id'],)).fetchone()
                if not current or not current['present'] or not current['monitor_eligible']:
                    return False
                message = {**message, 'labels': json.loads(current['labels'])}
            if not message.get("demo", False):
                self._cache_mail(message)
                self._set_sender_scope(message, scope_skip_reason or '')
                if scope_skip_reason:
                    result = None
                self.db.execute("UPDATE mails SET rule_result=" + ("?" if refresh_rule_result else "COALESCE(rule_result,?)") + " WHERE id=?",
                    (json.dumps(result, ensure_ascii=False), message["id"]))
            if scope_skip_reason:
                model_skip_reason = scope_skip_reason
            if model_skip_reason and not result and not message.get('demo', False):
                # Local filtering is not a successful model result. Retain a
                # durable skipped ID so later syncs never queue it again.
                existing = self.db.execute('SELECT status FROM model_jobs WHERE id=?', (message['id'],)).fetchone()
                event_exists = self.db.execute('SELECT 1 FROM events WHERE id=?', (message['id'],)).fetchone()
                if not existing and not event_exists:
                    self.db.execute("INSERT INTO model_jobs (id,message,priority,created_at,source_priority,status,skip_kind,skipped_from_status) VALUES (?,?,'unclassified',?,?,'skipped',?,?)",
                        (message['id'], json.dumps(message, ensure_ascii=False) if scope_skip_reason else '{}',
                         time.time(), int(model_source_priority), 'sender' if scope_skip_reason else '',
                         'pending' if scope_skip_reason else ''))
                    self.db.execute('UPDATE mails SET model_skip_reason=? WHERE id=?', (model_skip_reason, message['id']))
            elif model_enabled:
                compact = dict(message)
                self.db.execute("INSERT OR IGNORE INTO model_jobs (id,message,priority,created_at,source_priority) VALUES (?,?,?,?,?)",
                    (message["id"], json.dumps(compact, ensure_ascii=False), 'P0' if result else 'unclassified', time.time(), int(model_source_priority)))
            if self.has_seen(message["id"]):
                if not refresh_rule_result or not result:
                    return False
                old = self.db.execute('SELECT * FROM events WHERE id=?', (message['id'],)).fetchone()
                if old:
                    if old['status'] == 'excluded' or old['priority'] != 'P0':
                        return False
                    incoming = result.get('power_details') or extract_power_details(message, result)
                    details = _merge_power_details(json.loads(old['power_details'] or '{}'), incoming)
                    metadata_changed = (old['category'] != result['category'] or bool(old['needs_review']) != bool(result['needs_review']))
                    if details == json.loads(old['power_details'] or '{}') and not metadata_changed:
                        return False
                    self.db.execute('UPDATE events SET power_details=?,category=?,needs_review=? WHERE id=?',
                        (json.dumps(details, ensure_ascii=False), result['category'], int(result['needs_review']), message['id']))
                    self._enqueue_event(message['id'])
                    return True
            timestamp = now()
            if result:
                self.db.execute("""INSERT INTO events (id,thread_id,subject,sender,received_at,
                    detected_at,body,priority,category,reason,needs_review,sender_match,status,
                    matched_keywords,demo,power_details) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                    message["id"], message["thread_id"], message["subject"], message["sender"],
                    message["received_at"], timestamp, message["body"],
                    result["priority"], result["category"], result["reason"],
                    int(result["needs_review"]), int(result["sender_match"]), result["status"],
                    json.dumps(result["matched_keywords"], ensure_ascii=False), int(message.get("demo", False)),
                    json.dumps(result.get('power_details') or extract_power_details(message, result), ensure_ascii=False)))
            self.db.execute("INSERT OR IGNORE INTO seen VALUES (?,?)", (message["id"], timestamp))
            if result and not message.get("demo", False):
                self._enqueue_event(message["id"])
        return bool(result)

    def preview_layout_source(self, event_id):
        """Read one existing preview for explicit layout-only maintenance."""
        with self.lock:
            row = self.db.execute("SELECT id,subject,body,power_details FROM events WHERE id=? AND priority='P0' AND status!='excluded'", (event_id,)).fetchone()
            if not row:
                raise ValueError('通知不存在或不在可排版范围')
            value = dict(row)
            value['power_details'] = json.loads(value['power_details'] or '{}')
            return value

    def save_preview_layout(self, event_id, expected_scope, sections):
        """Persist presentation only, never enqueue, republish or reclassify.

        Compare the current source again inside the transaction so a model
        result for stale facts cannot overwrite a newly extracted scope.
        """
        from .notice_layout import grounded_scope_sections, content_key
        checked = grounded_scope_sections(sections, expected_scope)
        if not checked:
            raise ValueError('排版与完整影响范围不一致')
        with self.lock, self.db:
            row = self.db.execute("SELECT power_details FROM events WHERE id=? AND priority='P0' AND status!='excluded'", (event_id,)).fetchone()
            if not row:
                return False
            details = json.loads(row['power_details'] or '{}')
            if details.get('impact_scope') != expected_scope:
                return False
            if details.get('impact_scope_sections') == checked:
                return False
            details['impact_scope_sections'] = checked
            changed = self.db.execute('UPDATE events SET power_details=? WHERE id=? AND power_details=?',
                (json.dumps(details,ensure_ascii=False),event_id,row['power_details'])).rowcount
            if not changed:
                return False
            mail = self.db.execute('SELECT model_result FROM mails WHERE id=?', (event_id,)).fetchone()
            if mail and mail['model_result']:
                result = json.loads(mail['model_result'])
                facts = result.get('power_details')
                if isinstance(facts,dict) and content_key(facts.get('impact_scope','')) == content_key(expected_scope):
                    facts['impact_scope_sections'] = checked
                    self.db.execute('UPDATE mails SET model_result=? WHERE id=?', (json.dumps(result,ensure_ascii=False),event_id))
        emit('layout.persisted', event_id, source_hash=fingerprint(expected_scope), groups=len(checked), preview_only=True)
        return True

    def events(self, excluded=False):
        with self.lock:
            condition = "status='excluded'" if excluded else "status!='excluded'"
            priorities = sorted(self.alert_priorities)
            placeholders = ','.join('?' for _ in priorities)
            rows = self.db.execute(f"SELECT * FROM events WHERE {condition} AND priority IN ({placeholders}) ORDER BY detected_at DESC LIMIT 500", priorities).fetchall()
        output = []
        for row in rows:
            item = dict(row)
            item["matched_keywords"] = json.loads(item["matched_keywords"])
            item['power_details'] = json.loads(item.get('power_details') or '{}')
            for key in ("needs_review", "sender_match", "demo"):
                item[key] = bool(item[key])
            item['customer_notice'] = build_customer_notice(item)
            output.append(item)
        return output

    def update_status(self, event_id, status, reason="人工确认不是机房电力或 TPU 物理维护通知"):
        if status not in ("acknowledged", "new", "resolved", "excluded"):
            raise ValueError("无效的事件状态")
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 600:
            raise ValueError("请填写有效的排除依据（最多 600 字）")
        with self.lock, self.db:
            cursor = self.db.execute("UPDATE events SET status=? WHERE id=? AND priority='P0'", (status, event_id))
            if not cursor.rowcount:
                raise ValueError("事件不存在")
            if status == "excluded":
                self.db.execute("UPDATE events SET reason=reason || ?,needs_review=0 WHERE id=?", ("；人工排除：" + reason, event_id))
                self.db.execute("""UPDATE outbox SET status='cancelled',error='人工排除误报',scope_cancel_reason=''
                    WHERE event_id=? AND (status IN ('pending','processing') OR
                    (status='cancelled' AND scope_cancel_reason!=''))""", (event_id,))
            elif status == "new":
                self._enqueue_event(event_id)

    def clear_demo(self):
        with self.lock, self.db:
            self.db.execute("DELETE FROM seen WHERE id IN (SELECT id FROM events WHERE demo=1)")
            self.db.execute("DELETE FROM events WHERE demo=1")

    def counts(self):
        with self.lock:
            scanned = self.db.execute("SELECT COUNT(*) FROM seen WHERE id NOT LIKE 'demo-%'").fetchone()[0]
            priorities = sorted(self.alert_priorities)
            placeholders = ','.join('?' for _ in priorities)
            rows = self.db.execute(f"SELECT priority,COUNT(*) n FROM events WHERE status='new' AND demo=0 AND priority IN ({placeholders}) GROUP BY priority", priorities).fetchall()
        return {"scanned": scanned, "active": {row["priority"]: row["n"] for row in rows}}

    def model_job(self):
        with self.lock:
            row = self.db.execute("""SELECT * FROM model_jobs WHERE status IN ('pending','failed') AND next_at<=?
                AND NOT EXISTS (SELECT 1 FROM mails WHERE mails.id=model_jobs.id AND scope_skip_reason!='')
                ORDER BY source_priority,CASE WHEN attempts=0 THEN 0 ELSE 1 END,priority,created_at,id
                LIMIT 1""", (time.time(),)).fetchone()
        return dict(row) if row else None

    def model_job_status(self, identifier):
        with self.lock:
            row = self.db.execute('SELECT status FROM model_jobs WHERE id=?', (identifier,)).fetchone()
        return row['status'] if row else None

    def model_message(self, job):
        """Filter against the full cached body, not the shorter API payload."""
        with self.lock:
            row = self.db.execute('SELECT id,thread_id,subject,sender,received_at,body,labels FROM mails WHERE id=?',
                (job['id'],)).fetchone()
        if row and row['body']:
            message = dict(row)
            message['labels'] = json.loads(message['labels'])
            return message
        message = json.loads(job['message'])
        if not isinstance(message, dict) or not isinstance(message.get('body', ''), str):
            raise ValueError('模型队列邮件格式无效')
        # Legacy queue bodies may be truncated without a complete mail cache.
        if len(message.get('body', '')) >= 16000:
            message['body_complete'] = False
        return message

    def unfinished_model_batches(self, batch_size=200):
        cursor = ''
        while True:
            with self.lock:
                rows = self.db.execute("SELECT * FROM model_jobs WHERE status IN ('pending','failed') AND id>? ORDER BY id LIMIT ?",
                    (cursor, batch_size)).fetchall()
            if not rows:
                return
            yield [dict(row) for row in rows]
            cursor = rows[-1]['id']

    def _set_sender_scope(self, message, reason):
        """Apply an explicit recognition scope without rewriting historical results."""
        previous = self.db.execute('SELECT scope_skip_reason FROM mails WHERE id=?', (message['id'],)).fetchone()
        self.db.execute('UPDATE mails SET scope_skip_reason=? WHERE id=?', (reason, message['id']))
        if reason:
            self.db.execute("""UPDATE model_jobs SET skipped_from_status=status,skip_kind='sender',status='skipped'
                WHERE id=? AND status IN ('pending','failed')""", (message['id'],))
            self.db.execute("""UPDATE mails SET model_skip_reason=? WHERE id=? AND EXISTS
                (SELECT 1 FROM model_jobs WHERE id=? AND status='skipped' AND skip_kind='sender')""",
                (reason, message['id'], message['id']))
            self.db.execute("""UPDATE outbox SET status='cancelled',scope_cancel_reason=? WHERE event_id=?
                AND status='pending' AND receipt IS NULL AND sent_at IS NULL
                AND json_extract(payload,'$.priority')='P0'""", (reason, message['id']))
        else:
            if previous and previous['scope_skip_reason']:
                # Resume the same unsent task, even after a failed attempt. Its
                # frozen payload, key, attempts, retry deadline and delivery
                # error survive the temporary policy. Receipts never replay.
                self.db.execute("""UPDATE outbox SET status='pending',
                    error=CASE WHEN scope_cancel_reason='' THEN '' ELSE error END,scope_cancel_reason=''
                    WHERE event_id=? AND status='cancelled'
                    AND (scope_cancel_reason=? OR (scope_cancel_reason='' AND error=?))
                    AND receipt IS NULL AND sent_at IS NULL
                    AND json_extract(payload,'$.priority')='P0'
                    AND NOT EXISTS (SELECT 1 FROM events WHERE events.id=outbox.event_id AND status='excluded')""",
                    (message['id'], previous['scope_skip_reason'], previous['scope_skip_reason']))
            job = self.db.execute("SELECT * FROM model_jobs WHERE id=? AND status='skipped' AND skip_kind='sender'",
                (message['id'],)).fetchone()
            if job:
                # Removing a temporary filter restores failed jobs as failures;
                # no extra automatic retries or repeated completed-model calls.
                restored = 'failed' if job['skipped_from_status'] == 'failed' else 'pending'
                self.db.execute("""UPDATE model_jobs SET status=?,skip_kind='',skipped_from_status='',message=? WHERE id=?""",
                    (restored, json.dumps(message, ensure_ascii=False), message['id']))
                self.db.execute("UPDATE mails SET model_skip_reason='' WHERE id=?", (message['id'],))

    def set_sender_scope(self, message, reason):
        with self.lock, self.db:
            self._set_sender_scope(message, reason or '')

    def restore_cost_filtered_model(self, message_id, expected_skip_reason):
        """Resume one never-completed cost-filtered job from the current cache.

        The caller verifies its current sender policy. This narrow transition
        cannot reopen a sender exclusion, completed result or human rejection,
        and never changes notification jobs or their delivery evidence.
        """
        if not isinstance(expected_skip_reason, str) or not expected_skip_reason:
            return False
        with self.lock, self.db:
            row = self.db.execute("""SELECT m.id,m.thread_id,m.subject,m.sender,
                m.received_at,m.body,m.labels FROM model_jobs j JOIN mails m ON m.id=j.id
                WHERE j.id=? AND j.status='skipped' AND j.skip_kind!='sender'
                AND m.present=1 AND m.monitor_eligible=1 AND m.scope_skip_reason=''
                AND (m.model_result IS NULL OR m.model_result='') AND m.model_skip_reason=?
                AND NOT EXISTS (SELECT 1 FROM events e WHERE e.id=j.id AND e.status='excluded')""",
                (message_id, expected_skip_reason)).fetchone()
            if not row:
                return False
            message = dict(row)
            try:
                labels = json.loads(message['labels'])
            except (TypeError, ValueError):
                return False
            if not isinstance(labels, list) or any(not isinstance(label, str) for label in labels):
                return False
            label_set = set(labels)
            if label_set & {'DRAFT', 'TRASH'} or ('SENT' in label_set and 'INBOX' not in label_set):
                return False
            message['labels'] = labels
            changed = self.db.execute("""UPDATE model_jobs SET status='pending',
                skip_kind='',skipped_from_status='',message=? WHERE id=? AND status='skipped'
                AND skip_kind!='sender'""", (json.dumps(message, ensure_ascii=False), message_id)).rowcount
            if changed:
                self.db.execute("UPDATE mails SET model_skip_reason='' WHERE id=?", (message_id,))
            return bool(changed)

    def skip_model_job(self, job, reason, kind=''):
        """Retire an unnecessary request without overwriting past model results."""
        with self.lock, self.db:
            if kind != 'sender' and self.db.execute('SELECT 1 FROM events WHERE id=?', (job['id'],)).fetchone():
                return False
            changed = self.db.execute("""UPDATE model_jobs SET skipped_from_status=status,skip_kind=?,status='skipped',
                message=CASE WHEN ?='sender' THEN message ELSE '{}' END WHERE id=? AND status IN ('pending','failed')""",
                (kind, kind, job['id'])).rowcount
            if changed:
                self.db.execute('UPDATE mails SET model_skip_reason=? WHERE id=?', (reason, job['id']))
            return bool(changed)

    def model_failure(self, job, error):
        attempt = job["attempts"] + 1
        with self.lock, self.db:
            self.db.execute("UPDATE model_jobs SET attempts=?,next_at=?,status=?,error=? WHERE id=? AND status IN ('pending','failed')",
                (attempt, time.time() + min(300, 30 * 2 ** min(attempt, 4)), "failed" if attempt >= 3 else "pending", error, job["id"]))

    def model_finish(self, job, result):
        # The queued copy may stop at 16k while semantic classification used
        # the 24k mail cache. Persist and extract from that same available body.
        message = self.model_message(job)
        emit('model.persisting', job['id'], review=result.get('extraction_review'), facts=facts_summary(result.get('power_details')))
        with self.lock, self.db:
            current = self.db.execute('SELECT status FROM model_jobs WHERE id=?', (job['id'],)).fetchone()
            if current and current['status'] == 'skipped':
                return
            # Keep both positive and negative results after the completed queue body is cleared.
            self.db.execute("UPDATE mails SET model_result=? WHERE id=?",
                (json.dumps(result, ensure_ascii=False), job["id"]))
            row = self.db.execute("SELECT * FROM events WHERE id=?", (job["id"],)).fetchone()
            if row and (row["status"] == "excluded" or row['priority'] != 'P0'):
                # Exclusions and records outside the current scope remain immutable.
                self.db.execute("UPDATE model_jobs SET status='done',message='{}',error='' WHERE id=?", (job["id"],))
                return
            if row:
                # Keep an urgent rule alert if the model disagrees, and surface the disagreement.
                old = dict(row)
                keywords = json.loads(old["matched_keywords"])
                keywords["模型"] = [result["reason"]]
                incoming_notice = result['is_notice'] and result.get('priority') == 'P0'
                disagree = not incoming_notice
                status = old["status"]
                # Model-only recovery claims cannot silently close an active rule alert.
                recovery_review = result["resolved"] and status == "new"
                details = json.loads(old.get('power_details') or '{}')
                if incoming_notice:
                    incoming = result.get('power_details') or extract_power_details(message, result)
                    details = _merge_power_details(details, incoming)
                self.db.execute("""UPDATE events SET category=?,reason=?,needs_review=?,
                    matched_keywords=?,status=?,power_details=? WHERE id=?""", (
                    result["category"] if incoming_notice else old["category"],
                    old["reason"] + "；模型：" + result["reason"],
                    int(old["needs_review"] or result["needs_review"] or disagree or recovery_review),
                    json.dumps(keywords, ensure_ascii=False), status,
                    json.dumps(details, ensure_ascii=False), job["id"]))
            elif result["is_notice"] and result.get('priority') == 'P0':
                self.db.execute("""INSERT INTO events (id,thread_id,subject,sender,received_at,
                    detected_at,body,priority,category,reason,needs_review,sender_match,status,
                    matched_keywords,demo,power_details) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                    message["id"], message["thread_id"], message["subject"], message["sender"],
                    message["received_at"], now(), message["body"], result["priority"],
                    result["category"], "模型：" + result["reason"], int(result["needs_review"]), 0,
                    "resolved" if result["resolved"] else "new",
                    json.dumps({"模型": [result["reason"]]}, ensure_ascii=False), 0,
                    json.dumps(result.get('power_details') or extract_power_details(message, result), ensure_ascii=False)))
            self.db.execute("UPDATE model_jobs SET status='done',message='{}',error='' WHERE id=?", (job["id"],))
            self._enqueue_event(job["id"])

    def model_counts(self):
        with self.lock:
            rows = self.db.execute("SELECT status,COUNT(*) n FROM model_jobs GROUP BY status").fetchall()
        return {row["status"]: row["n"] for row in rows}

    def model_health(self):
        """Read durable failures and age, including pending retries after a restart."""
        with self.lock:
            rows = self.db.execute("SELECT status,attempts,error,created_at FROM model_jobs WHERE status IN ('pending','failed')").fetchall()
        pending = [row for row in rows if row["status"] == "pending"]
        timestamp = min((row["created_at"] for row in pending if row["created_at"] > 0), default=None)
        errors = [row for row in rows if row["error"]]
        return {"pending": len(pending), "retrying": sum(row["attempts"] > 0 for row in pending),
                "failed": sum(row["status"] == "failed" for row in rows),
                "oldest_pending_age_seconds": max(0, time.time() - timestamp) if timestamp else 0,
                "worker_error": max(errors, key=lambda row: row["created_at"])["error"] if errors else ""}

    def retry_models(self):
        with self.lock, self.db:
            # A retry request is not success: retain the failed state and all
            # evidence until the worker actually obtains a valid response.
            self.db.execute("UPDATE model_jobs SET next_at=0 WHERE status IN ('pending','failed') AND attempts>0")

    def _notice_payload(self, event, key):
        event['power_details'] = json.loads(event.get('power_details') or '{}') if isinstance(event.get('power_details'), str) else event.get('power_details') or {}
        payload = {k: event[k] for k in ("id", "subject", "sender", "received_at", "detected_at", "priority", "category", "reason", "needs_review", "status")}
        payload["source"] = "gmail"
        payload['power_details'] = event['power_details']
        payload['customer_notice'] = build_customer_notice(event)
        payload['notification'] = {'kind': 'initial', 'revision': 1, 'idempotency_key': key}
        payload['customer_notice']['notification'] = dict(payload['notification'])
        return payload

    def _enqueue_event(self, event_id):
        """One notice per Gmail message. Enrich until first claim, then freeze forever."""
        if self.db.execute("SELECT 1 FROM mails WHERE id=? AND scope_skip_reason!=''", (event_id,)).fetchone():
            return
        row = self.db.execute("SELECT * FROM events WHERE id=? AND demo=0 AND status!='excluded'", (event_id,)).fetchone()
        if not row or row['priority'] not in self.notification_priorities:
            return
        event = dict(row)
        previous = self.db.execute("SELECT * FROM outbox WHERE event_id=? ORDER BY created_at,key", (event_id,)).fetchall()
        # A late model result or human status change never sends another notification.
        if any(item['frozen'] or item['status'] in ('processing', 'delivered') or item['receipt'] or item['sent_at'] for item in previous):
            return
        # A queue left by a historical scope never becomes a new current alert.
        if any(json.loads(item['payload']).get('priority') != 'P0' for item in previous):
            return
        active = [item for item in previous if item['status'] in ('pending', 'routed')]
        if active:
            for item in active:
                payload = self._notice_payload(dict(event), item['key'])
                self.db.execute("UPDATE outbox SET payload=?,next_at=? WHERE key=? AND frozen=0 AND attempts=0",
                    (json.dumps(payload, ensure_ascii=False), 0, item['key']))
            return
        base_key = event_id + ':P0'
        key = base_key if not self.db.execute('SELECT 1 FROM outbox WHERE key=?', (base_key,)).fetchone() else base_key + ':restore:' + str(len(previous) + 1)
        payload = self._notice_payload(event, key)
        self.db.execute("""INSERT INTO outbox (key,event_id,payload,created_at,base_key,kind,channel_id,next_at)
            VALUES (?,?,?,?,?,'initial','',0)""", (key, event_id, json.dumps(payload, ensure_ascii=False), now(), base_key))

    def activate_notification_channel(self, channel_id, reset=False):
        """Persist the subscription boundary; retries survive ordinary restarts."""
        with self.lock, self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS notification_subscriptions (channel_id TEXT PRIMARY KEY, since TEXT NOT NULL)")
            if reset:
                self.db.execute("INSERT OR REPLACE INTO notification_subscriptions VALUES (?,?)", (channel_id, now()))
            else:
                self.db.execute("INSERT OR IGNORE INTO notification_subscriptions VALUES (?,?)", (channel_id, now()))
            self._cancel_old_channel_jobs(channel_id)

    def _channel_event_current(self, channel_id, event_id):
        self.db.execute("CREATE TABLE IF NOT EXISTS notification_subscriptions (channel_id TEXT PRIMARY KEY, since TEXT NOT NULL)")
        boundary = self.db.execute("SELECT since FROM notification_subscriptions WHERE channel_id=?", (channel_id,)).fetchone()
        if not boundary:
            return True  # Legacy isolated adapters without a managed subscription.
        event = self.db.execute("SELECT received_at,detected_at FROM events WHERE id=?", (event_id,)).fetchone()
        if not event:
            return False
        # Gmail arrival time rejects old mail discovered/classified after enable.
        try:
            since = datetime.fromisoformat(boundary['since'])
            return all(datetime.fromisoformat(event[key].replace('Z', '+00:00')) > since
                       for key in ('received_at', 'detected_at'))
        except (ValueError, TypeError, AttributeError):
            return False

    def _cancel_old_channel_jobs(self, channel_id):
        rows = self.db.execute("SELECT key,event_id FROM outbox WHERE channel_id=? AND status IN ('pending','processing')", (channel_id,)).fetchall()
        for row in rows:
            if not self._channel_event_current(channel_id, row['event_id']):
                self.db.execute("UPDATE outbox SET status='cancelled',error='早于渠道启用时间，不补发历史告警',scope_cancel_reason='' WHERE key=?", (row['key'],))

    def outbox_prepare_channels(self, configured_ids):
        """Unconfigured legacy queues become sources; attempted delivery stays audited."""
        if 'legacy' in configured_ids:
            return 0
        with self.lock, self.db:
            return self.db.execute("""UPDATE outbox SET channel_id='' WHERE channel_id='legacy'
                AND status='pending' AND frozen=0 AND attempts=0 AND receipt IS NULL AND sent_at IS NULL
                AND json_extract(payload,'$.priority')='P0'""").rowcount

    def outbox_route(self, channel_ids):
        """Fan out each new mail once; adding a channel never replays delivered mail."""
        channel_ids = list(dict.fromkeys(channel_ids))
        if any(not isinstance(value, str) or not value or len(value) > 100 for value in channel_ids):
            raise ValueError('通知渠道标识无效')
        if not channel_ids:
            return 0
        count = 0
        with self.lock, self.db:
            rows = self.db.execute("SELECT * FROM outbox WHERE channel_id='' AND status='pending' AND frozen=0").fetchall()
            for row in rows:
                if self.db.execute("SELECT 1 FROM mails WHERE id=? AND scope_skip_reason!=''", (row['event_id'],)).fetchone():
                    continue
                if self.db.execute("SELECT 1 FROM events WHERE id=? AND status='excluded'", (row['event_id'],)).fetchone():
                    continue
                payload = json.loads(row['payload'])
                if payload.get('priority') not in self.notification_priorities:
                    continue
                for channel_id in channel_ids:
                    if not self._channel_event_current(channel_id, row['event_id']):
                        continue
                    key = row['key'] + ':channel:' + channel_id
                    routed = json.loads(row['payload'])
                    routed['notification']['idempotency_key'] = key
                    routed['customer_notice']['notification'] = dict(routed['notification'])
                    count += self.db.execute("""INSERT OR IGNORE INTO outbox
                        (key,event_id,payload,created_at,base_key,kind,channel_id,next_at)
                        VALUES (?,?,?,?,?,'initial',?,?)""", (key, row['event_id'], json.dumps(routed, ensure_ascii=False),
                            row['created_at'], row['base_key'], channel_id, row['next_at'])).rowcount
                self.db.execute("UPDATE outbox SET status='routed' WHERE key=?", (row['key'],))
        return count

    def outbox_cancel_channel(self, channel_id):
        with self.lock, self.db:
            return self.db.execute("""UPDATE outbox SET status='cancelled',error='通知渠道已删除',scope_cancel_reason=''
                WHERE channel_id=? AND json_extract(payload,'$.priority')='P0' AND (status IN ('pending','processing') OR
                (status='cancelled' AND scope_cancel_reason!=''))""", (channel_id,)).rowcount

    def outbox_recover(self):
        """Run once after the old process has stopped; retain the original snapshot."""
        with self.lock, self.db:
            self.db.execute("""UPDATE outbox SET status='pending' WHERE status='processing'
                AND json_extract(payload,'$.priority')='P0'""")

    def outbox_job(self, channel_id=None):
        with self.lock, self.db:
            if channel_id is not None:
                self._cancel_old_channel_jobs(channel_id)
            priorities = sorted(self.notification_priorities)
            placeholders = ','.join('?' for _ in priorities)
            channel_filter = ' AND channel_id=?' if channel_id is not None else ''
            timestamp = time.time()
            params = [timestamp, *priorities] + ([channel_id] if channel_id is not None else []) + [
                int(self.model_wait_enabled), MODEL_EXTRACTION_WAIT_SECONDS, timestamp]
            row = self.db.execute(f"""SELECT * FROM outbox WHERE status='pending' AND next_at<=?
                AND json_extract(payload,'$.priority') IN ({placeholders}) {channel_filter}
                AND NOT EXISTS (SELECT 1 FROM mails WHERE mails.id=outbox.event_id AND scope_skip_reason!='')
                AND NOT EXISTS (SELECT 1 FROM events WHERE events.id=outbox.event_id AND status='excluded')
                AND (?=0 OR frozen=1 OR NOT EXISTS (SELECT 1 FROM model_jobs
                    WHERE model_jobs.id=outbox.event_id AND status='pending' AND attempts=0
                        AND created_at+?>?))
                ORDER BY created_at,key LIMIT 1""", params).fetchone()
            if not row:
                return None
            self.db.execute("UPDATE outbox SET frozen=1 WHERE event_id=?", (row['event_id'],))
            self.db.execute("UPDATE outbox SET status='processing' WHERE key=? AND status='pending'", (row['key'],))
            return dict(self.db.execute('SELECT * FROM outbox WHERE key=?', (row['key'],)).fetchone())

    def outbox_counts(self, channel_id=None):
        with self.lock:
            priorities = sorted(self.notification_priorities)
            placeholders = ','.join('?' for _ in priorities)
            channel_filter = ' AND channel_id=?' if channel_id is not None else ''
            rows = self.db.execute(f"SELECT status,COUNT(*) n FROM outbox WHERE status NOT IN ('routed','superseded') AND json_extract(payload,'$.priority') IN ({placeholders}) {channel_filter} GROUP BY status",
                [*priorities, *([channel_id] if channel_id is not None else [])]).fetchall()
        return {row['status']: row['n'] for row in rows}

    def outbox_health(self, channel_id=None):
        with self.lock:
            priorities = sorted(self.notification_priorities)
            placeholders = ','.join('?' for _ in priorities)
            channel_filter = ' AND channel_id=?' if channel_id is not None else ''
            rows = self.db.execute(f"SELECT status,attempts,error,created_at FROM outbox WHERE status IN ('pending','processing') AND json_extract(payload,'$.priority') IN ({placeholders}) {channel_filter}",
                [*priorities, *([channel_id] if channel_id is not None else [])]).fetchall()
        errors = [row for row in rows if row['error']]
        return {**self.outbox_counts(channel_id), 'pending': sum(row['status'] == 'pending' for row in rows),
                'processing': sum(row['status'] == 'processing' for row in rows),
                'retrying': sum(row['attempts'] > 0 for row in rows),
                'last_error': errors[-1]['error'] if errors else ''}

    def outbox_finish(self, key, receipt=None):
        with self.lock, self.db:
            if receipt is not None:
                self.db.execute('UPDATE outbox SET receipt=?,sent_at=? WHERE key=?', (json.dumps(receipt, ensure_ascii=False), now(), key))
            self.db.execute("UPDATE outbox SET status='delivered',frozen=1,error='',sent_at=COALESCE(sent_at,?) WHERE key=? AND status IN ('pending','processing')", (now(), key))

    def outbox_failure(self, job, error):
        with self.lock, self.db:
            attempts = job['attempts'] + 1
            self.db.execute("UPDATE outbox SET status='pending',frozen=1,attempts=?,next_at=?,error=? WHERE key=? AND status IN ('pending','processing')",
                (attempts, time.time() + min(900, 30 * 2 ** min(attempts, 5)), str(error)[:300], job['key']))

    def failed_models(self):
        with self.lock:
            rows = self.db.execute("SELECT id,message,error,attempts FROM model_jobs WHERE status='failed' ORDER BY id DESC LIMIT 100").fetchall()
        result = []
        for row in rows:
            try:
                message = json.loads(row['message'])
            except (TypeError, ValueError):
                message = None
            if not isinstance(message, dict):
                message = {}
            message = {**message, 'subject': message.get('subject') or '历史模型任务正文格式无效',
                       'thread_id': message.get('thread_id') or row['id']}
            result.append({'id': row['id'], 'message': message, 'error': row['error'], 'attempts': row['attempts']})
        return result
