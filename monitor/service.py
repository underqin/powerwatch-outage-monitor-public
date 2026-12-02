import json
import hashlib
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from .classifier import Classifier
from .power_notice import is_simulated_power_notice
from .model_filter import SUPPORT_SKIP_REASON, model_skip_reason
from .sender_filter import sender_skip_reason
from .config import ROOT, DEFAULTS, load_config, private_json, validate_config
from .http_client import ApiError, validate_model_url
from .llm import ModelClassifier
from .mail import parse_gmail
from .store import now
from .notifications import dispatch_one, NotificationDeliveryError
from .channel_config import (DEFAULTS as NOTIFICATION_DEFAULTS, load_notification_channels,
    public_notification_settings, upsert_notification_channel, save_notification_channels,
    adapter_from_config, channel_test_payload, public_test_receipt)

MODEL_DEFAULTS = {"enabled": False, "base_url": "https://api.openai.com/v1", "model": "gpt-4.1-mini", "api_key": ""}


class Monitor:
    def __init__(self, directory, store, gmail, notification_adapter=None):
        self.directory, self.store, self.gmail = directory, store, gmail
        self.config = load_config(directory)
        self.classifier = Classifier()
        model_path = directory / "model.json"
        self.model = {**MODEL_DEFAULTS, **(json.loads(model_path.read_text(encoding="utf-8")) if model_path.exists() else {})}
        self.store.model_wait_enabled = bool(self.model['enabled'])
        self.stop_event, self.wake = threading.Event(), threading.Event()
        self.sync_lock = threading.Lock()
        self.live_lock, self.backfill_lock = threading.Lock(), threading.Lock()
        self.backfill_wake, self.gmail_wake = threading.Event(), threading.Event()
        self.config_lock = threading.RLock()
        self.force_full = False
        self.syncing = False
        self.full_sync_processed = 0
        self.full_sync_total = 0
        self.last_error, self.model_error = "", ""
        self.model_inflight_started_at = None
        self.last_model_activity_at = None
        self.started_at = now()
        self.last_success = store.get("last_success")
        self.last_check = store.get("last_check")
        self.last_progress_at = store.get("last_progress_at")
        self.last_live_error = ""
        self.backfill_error = store.get("last_backfill_error", "")
        generation = store.get("backfill_generation")
        if generation and not self.backfill_error:
            state = store.gmail_generation_state(generation)
            if state and state["status"] == "failed" and state["error"]:
                self.backfill_error = state["error"]
                store.set("last_backfill_error", self.backfill_error)
        self.backfilling = False
        self.backfill_processed = self.backfill_expected = 0
        self.notification_state_lock = threading.RLock()
        self.notification_mutation_lock = threading.RLock()
        self.notification_channel_locks = {}
        self.notification_workers = {}
        self.notification_wake = threading.Event()
        self.notification_channels = []
        self.notification_adapters = {}
        self.notification_config_error = ''
        self.notification_errors = {}
        self.notification_error = ''
        self.rule_recheck_error = store.get('last_rule_recheck_error', '')
        try:
            self.notification_channels = load_notification_channels(directory)
            self.notification_adapters = {channel['id']: adapter for channel in self.notification_channels
                if (adapter := adapter_from_config(channel)) is not None}
        except (ValueError, OSError):
            self.notification_config_error = '客户通知渠道配置无效，通知暂未发送；Gmail 监控仍运行'
        if notification_adapter is not None:
            # Injection is used by isolated tests and custom integration adapters.
            identifier = self.notification_channels[0]['id'] if self.notification_channels else 'legacy'
            if not self.notification_channels:
                self.notification_channels = [{**NOTIFICATION_DEFAULTS, 'id': identifier,
                    'name': '通知渠道', 'note': '', 'enabled': True}]
            self.notification_adapters[identifier] = notification_adapter
        if notification_adapter is None:
            for channel in self.notification_channels:
                self.store.activate_notification_channel(channel['id'])
        self.notification_adapter = next(iter(self.notification_adapters.values()), None)
        if not self.notification_config_error:
            self.store.outbox_prepare_channels([channel['id'] for channel in self.notification_channels])
        self.threads = []

    def start(self):
        if self.threads:
            return
        self.store.recover_gmail_tasks()
        self.store.outbox_recover()
        self.recheck_sender_scope()
        self.recheck_model_filters()
        # Refresh persisted source facts before either push workers or the
        # customer API can freeze their first snapshot after an upgrade.
        self._rule_recheck_loop()
        for target in (self._sync_loop, self._backfill_loop, self._gmail_worker_loop,
                       self._gmail_worker_loop, self._model_loop, self._notification_loop):
            thread = threading.Thread(target=target, daemon=True)
            thread.start()
            self.threads.append(thread)

    def recheck_cached_rules(self):
        signature = hashlib.sha256(b''.join((ROOT / name).read_bytes() for name in
            ('rules.json', 'monitor/classifier.py', 'monitor/power_notice.py', 'monitor/store.py')) +
            json.dumps([sorted(self.store.alert_priorities), self.config['trusted_senders'],
                        self.config.get('sender_filter_enabled', False), self.config.get('allowed_senders', [])]).encode()).hexdigest()
        if self.store.get('cached_rules_signature') == signature:
            return 0
        upgraded = 0
        for batch in self.store.cached_incoming_batches():
            for message in batch:
                if self.stop_event.is_set():
                    return upgraded
                with self.config_lock:
                    if sender_skip_reason(message, self.config):
                        continue
                    result = self._classify_mail(message)
                if not result or result['priority'] not in self.store.alert_priorities:
                    continue
                previous = message.pop('model_result', None)
                if previous and (not previous.get('is_notice') or previous.get('priority') != result['priority']):
                    if result['priority'] == 'P0' and is_simulated_power_notice(message):
                        result['reason'] += '；旧模型结论保留作历史记录，模拟通知按当前测试策略自动处理'
                    else:
                        result['needs_review'] = True
                        result['reason'] += '；新模板规则与旧模型结论不同，保留规则事件并待核实'
                with self.config_lock:
                    # Settings can change while a cache batch is being read.
                    if not sender_skip_reason(message, self.config):
                        upgraded += bool(self.store.record(message, result, refresh_rule_result=True))
        self.store.set('cached_rules_signature', signature)
        self.rule_recheck_error = ''
        self.store.set('last_rule_recheck_error', '')
        return upgraded

    def recheck_sender_scope(self):
        """Local scope changes preserve mailbox sync and past model/receipt records."""
        with self.config_lock:
            for batch in self.store.cached_incoming_batches():
                for message in batch:
                    self.store.set_sender_scope(message, sender_skip_reason(message, self.config))
            # A filtered historical failure is no longer an active task. Other
            # durable/inflight errors continue to contribute to real health.
            if not self.model_inflight_started_at:
                self.model_error = self.store.model_health()['worker_error']

    def _classify_mail(self, message):
        # An allowed TAM is source context for a concrete power signal, never
        # proof that every email is an outage. Content rules still decide P0.
        trusted = list(self.config['trusted_senders'])
        if self.config.get('sender_filter_enabled') and not sender_skip_reason(message, self.config):
            trusted.extend(self.config.get('allowed_senders', []))
        return self.classifier.classify(message, trusted)

    def recheck_model_filters(self):
        """Retire only unfinished requests excluded by an explicit/local policy."""
        skipped = 0
        for batch in self.store.unfinished_model_batches():
            for job in batch:
                try:
                    message = self.store.model_message(job)
                    with self.config_lock:
                        scope_reason = sender_skip_reason(message, self.config)
                        rule = None if scope_reason else self._classify_mail(message)
                        reason = scope_reason or model_skip_reason(message, rule, self.config)
                        if scope_reason:
                            self.store.set_sender_scope(message, scope_reason)
                            retired = self.store.skip_model_job(job, reason, kind='sender')
                            skipped += bool(retired or self.store.model_job_status(job['id']) == 'skipped')
                        elif reason:
                            skipped += self.store.skip_model_job(job, reason, kind='sender' if scope_reason else '')
                except (ValueError, TypeError, KeyError):
                    # A corrupt/legacy job remains visible in the model queue;
                    # it must never interrupt Gmail worker startup.
                    continue
        # A local cost skip is not a completed model result. The dedicated TAM
        # allowlist now always gets semantic inspection, including older skips.
        if self.model['enabled'] and self.config.get('sender_filter_enabled'):
            for batch in self.store.cached_incoming_batches():
                for message in batch:
                    with self.config_lock:
                        if sender_skip_reason(message, self.config):
                            continue
                        self.store.restore_cost_filtered_model(message['id'], SUPPORT_SKIP_REASON)
        return skipped

    def _rule_recheck_loop(self):
        try:
            self.recheck_cached_rules()
        except Exception:
            self.rule_recheck_error = '本地缓存模板核查未完成，需要重试；实时邮件监控仍运行'
            self.store.set('last_rule_recheck_error', self.rule_recheck_error)
            logging.exception('Cached rule calibration failed')

    def stop(self):
        self.stop_event.set()
        self.wake.set()
        self.backfill_wake.set()
        self.gmail_wake.set()
        self.notification_wake.set()
        for thread in list(self.threads):
            thread.join(timeout=2)

    def settings(self):
        with self.config_lock:
            return {**self.config, "model": {k: v for k, v in self.model.items() if k != "api_key"},
                    "has_api_key": bool(self.model.get("api_key"))}

    def _notification_channel_status(self, channel_id):
        queue = {"pending": 0, "delivered": 0, "cancelled": 0, "processing": 0, "retrying": 0,
                 **self.store.outbox_counts(channel_id=channel_id), **self.store.outbox_health(channel_id=channel_id)}
        with self.notification_state_lock:
            enabled = channel_id in self.notification_adapters
            error = self.notification_errors.get(channel_id, '') or queue.get('last_error', '')
        return {"status": 'error' if error or queue['retrying'] else ('ready' if enabled else 'unconfigured'),
                "enabled": enabled, "queue": queue, "error": error, "customer_acknowledged": False}

    def notification_status(self):
        queue = {"pending": 0, "delivered": 0, "cancelled": 0, "processing": 0, "retrying": 0,
                 **self.store.outbox_counts(), **self.store.outbox_health()}
        with self.notification_state_lock:
            enabled_ids = list(self.notification_adapters)
            errors = list(self.notification_errors.values())
            config_error = self.notification_config_error
            channels = list(self.notification_channels)
        error = config_error or self.notification_error or (errors[0] if errors else '') or queue.get('last_error', '')
        return {"status": 'error' if error or queue['retrying'] else ('ready' if enabled_ids else 'unconfigured'),
                "enabled": bool(enabled_ids), "enabled_count": len(enabled_ids), "configured_count": len(channels),
                "channel": next((channel['channel'] for channel in channels if channel['id'] in enabled_ids), None),
                "error": error, "queue": queue, "customer_acknowledged": False}

    def notification_settings(self):
        with self.notification_state_lock:
            channels = [dict(channel) for channel in self.notification_channels]
        public = [{**public_notification_settings(channel), **self._notification_channel_status(channel['id'])}
                  for channel in channels]
        state = self.notification_status()
        return {"channels": public, "state": state, "status": state}

    def save_notification_settings(self, value):
        # Mutations serialize list writes; a per-channel lock only waits for this
        # channel's in-flight send and receipt, leaving other P0 routes running.
        with self.notification_mutation_lock:
            with self.notification_state_lock:
                updated_channels, updated = upsert_notification_channel(self.notification_channels, value)
                previous = next((c for c in self.notification_channels if c['id'] == updated['id']), None)
                new_subscription = previous is None or (updated['enabled'] and not previous['enabled'])
                target_changed = previous is not None and any(previous.get(k) != updated.get(k) for k in ('channel', 'url', 'cms_event_name', 'cms_group_id', 'access_key_id'))
                lock = self.notification_channel_locks.setdefault(updated['id'], threading.RLock())
            with lock:
                adapter = adapter_from_config(updated)
                save_notification_channels(self.directory, updated_channels)
                self.store.activate_notification_channel(updated["id"], reset=new_subscription or target_changed)
                with self.notification_state_lock:
                    self.notification_channels = updated_channels
                    if adapter is None:
                        self.notification_adapters.pop(updated['id'], None)
                    else:
                        self.notification_adapters[updated['id']] = adapter
                    self.notification_adapter = next(iter(self.notification_adapters.values()), None)
                    self.notification_config_error = ''
                    self.store.outbox_prepare_channels([channel['id'] for channel in self.notification_channels])
        self.notification_wake.set()
        return {"id": updated['id'], **self.notification_settings()}

    def delete_notification_channel(self, value):
        identifier = value.get('id') if isinstance(value, dict) else None
        if not isinstance(identifier, str) or not identifier:
            raise ValueError('请选择需要删除的通知渠道')
        with self.notification_mutation_lock:
            with self.notification_state_lock:
                if not any(channel['id'] == identifier for channel in self.notification_channels):
                    raise ValueError('通知渠道不存在，请刷新列表')
                lock = self.notification_channel_locks.setdefault(identifier, threading.RLock())
            with lock:
                with self.notification_state_lock:
                    updated = [dict(channel) for channel in self.notification_channels if channel['id'] != identifier]
                save_notification_channels(self.directory, updated)
                with self.notification_state_lock:
                    self.notification_channels = updated
                    self.notification_adapters.pop(identifier, None)
                    self.notification_errors.pop(identifier, None)
                    self.notification_adapter = next(iter(self.notification_adapters.values()), None)
                    self.store.outbox_cancel_channel(identifier)
                    self.store.outbox_prepare_channels([channel['id'] for channel in self.notification_channels])
        self.notification_wake.set()
        return {"id": identifier, **self.notification_settings()}

    def test_notification_channel(self, identifier):
        with self.notification_state_lock:
            if self.notification_config_error:
                raise ValueError("请先修复并保存客户通知渠道配置")
            config = next((dict(channel) for channel in self.notification_channels if channel['id'] == identifier), None)
        if config is None:
            raise ValueError('通知渠道不存在，请刷新列表')
        adapter = adapter_from_config(config, allow_disabled=True)
        if adapter is None:
            raise ValueError("请先保存客户通知渠道的 HTTPS 地址")
        # Manual tests use their saved snapshot outside every production lock.
        try:
            receipt = adapter.send(channel_test_payload(), idempotency_key='notification-test-' + str(time.time_ns()))
        except NotificationDeliveryError:
            raise
        except Exception:
            raise NotificationDeliveryError(code='delivery_failed') from None
        return public_test_receipt(receipt, config['channel'])

    def save_settings(self, value):
        with self.config_lock:
            config = validate_config({**self.config, **value})
            scope_changed = any(config.get(key) != self.config.get(key) for key in
                                ('sender_filter_enabled', 'allowed_senders'))
            model = dict(self.model)
            incoming = value.get("model", {})
            if not isinstance(incoming, dict):
                raise ValueError("模型配置无效")
            for key in ("enabled", "base_url", "model", "api_key"):
                if key in incoming:
                    model[key] = incoming[key]
            if type(model["enabled"]) is not bool:
                raise ValueError("模型启用状态必须为布尔值")
            model["base_url"] = validate_model_url(model["base_url"])
            if not isinstance(model["model"], str) or not 1 <= len(model["model"]) <= 120:
                raise ValueError("请输入模型名称")
            if not isinstance(model["api_key"], str) or len(model["api_key"]) > 4096:
                raise ValueError("API Key 无效")
            if model["enabled"] and not model["api_key"]:
                raise ValueError("启用模型识别前，请填写 API Key")
            private_json(self.directory / "settings.json", config)
            private_json(self.directory / "model.json", model)
            self.config, self.model = config, model
            self.store.model_wait_enabled = bool(model['enabled'])
            self.recheck_sender_scope()
            self.recheck_model_filters()
            if scope_changed:
                self._rule_recheck_loop()
        self.wake.set()
        self.backfill_wake.set()

    def request_sync(self, full=False):
        if full:
            self.force_full = True
            self.backfill_wake.set()
        self.wake.set()

    @staticmethod
    def eligible(labels):
        labels = set(labels)
        # A self-addressed message can legitimately have both INBOX and SENT.
        return not labels & {"DRAFT", "TRASH"} and ("SENT" not in labels or "INBOX" in labels)

    def coverage(self):
        return {"scope": "all" if self.config["sync_all_mail"] else "recent",
                "sync_mode": "incremental", "full_reconcile_hours": self.config["full_reconcile_hours"],
                "next_full_check_at": self._next_full_check_at(),
                "full_sync_complete": self.config["sync_all_mail"] and self.store.get("full_sync_complete") == "1",
                "inventory_count": int(self.store.get("inventory_count", "0")),
                "inventory_checked_at": self.store.get("inventory_checked_at"),
                "cloud_messages_total": int(self.store.get("cloud_messages_total", "0")),
                "cloud_threads_total": int(self.store.get("cloud_threads_total", "0")),
                "processed": self.backfill_processed if self.backfilling else self.full_sync_processed,
                "expected": self.backfill_expected if self.backfilling else self.full_sync_total,
                "backfilling": self.backfilling, "backfill_error": self.backfill_error,
                "history_gap": self.store.get("history_gap") == "1",
                "last_progress_at": self.store.get("last_progress_at")}

    def _next_full_check_at(self):
        hours = self.config["full_reconcile_hours"]
        checked_at = self.store.get("inventory_checked_at")
        if not self.config["sync_all_mail"] or hours == 0 or not checked_at:
            return None
        try:
            checked = datetime.fromisoformat(checked_at)
            if checked.tzinfo is None:
                checked = checked.replace(tzinfo=timezone.utc)
            return (checked + timedelta(hours=hours)).isoformat()
        except (TypeError, ValueError, OverflowError):
            return None

    def _full_reconcile_due(self):
        if not self.config["sync_all_mail"] or self.config["full_reconcile_hours"] == 0:
            return False
        next_check = self._next_full_check_at()
        return not next_check or datetime.now(timezone.utc) >= datetime.fromisoformat(next_check)

    def _progress(self):
        self.last_progress_at = now()
        self.store.set("last_progress_at", self.last_progress_at)

    def _profile(self):
        profile = self.gmail.profile()
        self._progress()
        from .config import MAILBOX
        if profile["emailAddress"].lower() != MAILBOX:
            raise ValueError("Gmail 实际账户与目标邮箱不一致，已停止扫描")
        self.store.set("cloud_messages_total", profile.get("messagesTotal", "0"))
        self.store.set("cloud_threads_total", profile.get("threadsTotal", "0"))
        return profile

    def ingest(self, message_id, refresh_labels=False, model_source_priority=0):
        cached = self.store.mail_detail(message_id) if self.store.has_mail(message_id) else None
        try:
            if cached and refresh_labels:
                data = self.gmail.message_labels(message_id)
                self._progress()
                cached["labels"] = data.get("labelIds", [])
                self.store.update_mail_labels(message_id, cached["labels"])
            if cached:
                if not self.eligible(cached["labels"]):
                    self.store.cache_mail(cached, monitor_eligible=False)
                    return True
                if self.store.has_seen(message_id) and (not self.model["enabled"] or self.store.has_model_record(message_id)):
                    return True
                # Labels-only changes and first model backfill use the cached body.
                message = {key: cached[key] for key in ("id", "thread_id", "subject", "sender", "received_at", "body", "labels")}
                message["demo"] = False
            else:
                # Upgrade old seen/model records that didn't retain ordinary mail bodies.
                message = parse_gmail(self.gmail.message(message_id))
                self._progress()
        except ApiError as error:
            if error.status == 404:  # Deleted before retrieval; do not poison the cursor.
                self.store.mark_mail_deleted(message_id)
                return False
            raise
        if not self.eligible(message["labels"]):
            self.store.cache_mail(message, monitor_eligible=False)
            return True
        with self.config_lock:
            scope_reason = sender_skip_reason(message, self.config)
            result = None if scope_reason else self._classify_mail(message)
            if result and "SPAM" in message["labels"]:
                result["needs_review"] = True
                result["reason"] += "；邮件位于垃圾邮件文件夹"
            self.store.record(message, result, self.model["enabled"], model_source_priority=model_source_priority,
                              model_skip_reason=model_skip_reason(message, result, self.config), scope_skip_reason=scope_reason)
        return True

    def live_sync(self):
        """Discover changes only. Body I/O belongs to independent durable workers."""
        with self.live_lock:
            profile = self._profile()
            cursor = self.store.get("history_id")
            if not cursor:
                cursor = str(profile["historyId"])
                self.store.set("history_id", cursor)
                self.store.set("full_sync_complete", "0")
                self.force_full = True
                self.backfill_wake.set()
            recovered = False
            while True:
                page, latest = None, cursor
                try:
                    while True:
                        if self.stop_event.is_set():
                            raise ValueError("同步已停止，增量扫描位置保留")
                        params = {"startHistoryId": cursor, "maxResults": 500}
                        if page:
                            params["pageToken"] = page
                        data = self.gmail.get("/history", **params)
                        self._progress()
                        for record in data.get("history", []):
                            for added in record.get("messagesAdded", []):
                                self.store.gmail_enqueue(added["message"]["id"], priority=0)
                            changed = {item["message"]["id"] for kind in ("labelsAdded", "labelsRemoved")
                                       for item in record.get(kind, [])}
                            for message_id in changed:
                                self.store.gmail_enqueue(message_id, refresh_labels=True, priority=0)
                            for deleted in record.get("messagesDeleted", []):
                                self.store.mark_mail_deleted(deleted["message"]["id"])
                        latest = str(data.get("historyId", latest))
                        page = data.get("nextPageToken")
                        if not page:
                            break
                    break
                except ApiError as error:
                    if error.status != 404 or recovered:
                        raise
                    # A history gap needs full reconciliation, while fresh arrivals keep flowing.
                    cursor = str(profile["historyId"])
                    self.store.set("history_id", cursor)
                    self.store.mark_history_gap()
                    self.force_full = True
                    self.backfill_wake.set()
                    recovered = True
            # Every page's work is durable before the discovery cursor is acknowledged.
            self.store.set("history_id", latest)
            self.last_check = now()
            self.store.set("last_check", self.last_check)
            self.last_live_error = ""
            self.gmail_wake.set()
            return not recovered

    def process_gmail_one(self):
        task = self.store.gmail_claim()
        if not task:
            return False
        try:
            present = self.ingest(task["id"], refresh_labels=bool(task["refresh_labels"]), model_source_priority=task["priority"])
            self.store.gmail_finish(task, deleted=present is False)
            self._progress()
            health = self.store.gmail_health()
            if not any(health[key] for key in ("pending", "processing", "failed")):
                self.last_success = now()
                self.store.set("last_success", self.last_success)
        except Exception as error:
            message = str(error) if isinstance(error, (ApiError, ValueError)) else "邮件读取或解析失败"
            self.store.gmail_failure(task, message)
            if not isinstance(error, (ApiError, ValueError)):
                logging.exception("Gmail message worker failed")
        return True

    def _gmail_worker_loop(self):
        while not self.stop_event.is_set():
            self.gmail_wake.clear()
            if self.gmail.connected and self.process_gmail_one():
                continue
            self.gmail_wake.wait(0.2)

    def backfill_sync(self):
        """Enumerate independently, then await all body work and a real history catch-up."""
        with self.backfill_lock:
            self.backfilling = True
            generation = self.store.get("backfill_generation")
            state = self.store.gmail_generation_state(generation) if generation else None
            resumable = bool(self.config["sync_all_mail"] and state and state["listed_complete"] and
                             state["status"] in ("failed", "processing") and self.store.get("history_gap") != "1")
            self.backfill_processed = self.full_sync_processed = state["completed"] if resumable else 0
            self.backfill_expected = self.full_sync_total = state["total"] if resumable else int(self.store.get("cloud_messages_total", "0"))
            if not resumable:
                generation = None
            self.store.set("full_sync_complete", "0")
            try:
                profile = self._profile()
                # Live discovery may detect a gap while this profile request is running.
                resumable = resumable and self.store.get("history_gap") != "1"
                if resumable:
                    self.store.resume_gmail_generation(generation)
                    self.gmail_wake.set()
                else:
                    generation = self.store.begin_gmail_generation(profile["historyId"], profile.get("messagesTotal", 0))
                    self.backfill_expected = self.full_sync_total = int(profile.get("messagesTotal", 0))
                    previous = self.store.get("last_success")
                    cutoff = datetime.now(timezone.utc) - timedelta(days=self.config["lookback_days"])
                    if previous:
                        cutoff = min(cutoff, datetime.fromisoformat(previous) - timedelta(hours=1))
                    query = None if self.config["sync_all_mail"] else f"after:{int(cutoff.timestamp())}"
                    page = None
                    while True:
                        if self.stop_event.is_set():
                            raise ValueError("同步已停止，全量扫描尚未完成")
                        params = {"maxResults": 100, "includeSpamTrash": "true"}
                        if query:
                            params["q"] = query
                        if page:
                            params["pageToken"] = page
                        data = self.gmail.get("/messages", **params)
                        self._progress()
                        for message in data.get("messages", []):
                            self.store.gmail_enqueue(message["id"], refresh_labels=True, priority=10, generation=generation)
                        self.gmail_wake.set()
                        page = data.get("nextPageToken")
                        if not page:
                            break
                    self.store.gmail_generation_listed(generation)
                caught_up = False
                while not self.stop_event.is_set():
                    state = self.store.gmail_generation_state(generation)
                    self.backfill_processed = self.full_sync_processed = state["completed"]
                    self.backfill_expected = self.full_sync_total = state["total"]
                    if state["failed"]:
                        raise ValueError("全量补齐有邮件读取失败，请检查 Gmail 任务队列")
                    health = self.store.gmail_health()
                    if health["live_failed"]:
                        raise ValueError("实时收件存在读取失败，全量覆盖尚未完成")
                    ready = state["completed"] == state["total"] and not health["live_pending"] and not health["live_processing"]
                    if ready and not caught_up:
                        # Never replace the live cursor with the earlier listing baseline.
                        if not self.live_sync():
                            raise ValueError("补齐期间增量游标过期，需要重新开始完整历史核对")
                        caught_up = True
                        continue
                    if ready and caught_up:
                        if self.config["sync_all_mail"]:
                            self.store.finish_gmail_generation(generation)
                        else:
                            # Recent-only scans don't claim full mailbox completeness.
                            self.store.finish_recent_gmail_generation(generation)
                        self.last_success = now()
                        self.store.set("last_success", self.last_success)
                        self.backfill_error = ""
                        self.store.set("last_backfill_error", "")
                        return
                    self.stop_event.wait(0.1)
                raise ValueError("同步已停止，全量扫描尚未完成")
            except Exception as error:
                self.backfill_error = str(error) if isinstance(error, (ApiError, ValueError)) else "全量补齐异常"
                self.store.set("last_backfill_error", self.backfill_error)
                if generation:
                    self.store.gmail_generation_failure(generation, self.backfill_error)
                raise
            finally:
                self.backfilling = False

    def _backfill_loop(self):
        retry_at = 0
        while not self.stop_event.is_set():
            self.backfill_wake.clear()
            due = self._full_reconcile_due()
            full, self.force_full = self.force_full, False
            incomplete = self.store.get("full_sync_complete") != "1" if self.config["sync_all_mail"] else self.store.get("recent_scan_complete") != "1"
            needed = full or ((not self.store.get("history_id") or self.store.get("history_gap") == "1" or incomplete or due)
                              and time.time() >= retry_at)
            if self.gmail.connected and needed:
                try:
                    self.backfill_sync()
                    retry_at = 0
                except Exception as error:
                    self.backfill_error = str(error) if isinstance(error, (ApiError, ValueError)) else "全量补齐异常"
                    retry_at = time.time() + 900
                # Failed generations stay incomplete; don't immediately requeue failed reads.
                self.backfill_wake.wait(30)
            else:
                self.backfill_wake.wait(30)

    def sync(self, full=False):
        with self.sync_lock:
            profile = self.gmail.profile()
            from .config import MAILBOX
            if profile["emailAddress"].lower() != MAILBOX:
                raise ValueError("Gmail 实际账户与目标邮箱不一致，已停止扫描")
            cursor = self.store.get("history_id")
            self.store.set("cloud_messages_total", profile.get("messagesTotal", "0"))
            self.store.set("cloud_threads_total", profile.get("threadsTotal", "0"))
            all_mail = self.config["sync_all_mail"]
            audit_due = self._full_reconcile_due()
            if full or not cursor or (all_mail and self.store.get("full_sync_complete") != "1") or audit_due:
                self.full_sync(profile)
                return
            page = None
            latest = cursor
            try:
                while True:
                    if self.stop_event.is_set():
                        raise ValueError("同步已停止，扫描位置保留")
                    params = {"startHistoryId": cursor, "maxResults": 500}
                    if page:
                        params["pageToken"] = page
                    data = self.gmail.get("/history", **params)
                    for record in data.get("history", []):
                        for added in record.get("messagesAdded", []):
                            self.ingest(added["message"]["id"])
                        changed = {item["message"]["id"] for kind in ("labelsAdded", "labelsRemoved") for item in record.get(kind, [])}
                        for message_id in changed:
                            self.ingest(message_id, refresh_labels=True)
                        for deleted in record.get("messagesDeleted", []):
                            self.store.mark_mail_deleted(deleted["message"]["id"])
                    latest = data.get("historyId", latest)
                    page = data.get("nextPageToken")
                    if not page:
                        break
            except ApiError as error:
                if error.status != 404:
                    raise
                self.full_sync(profile)
                return
            # A failure before this point leaves the cursor intact for replay.
            self.store.set("history_id", latest)

    def full_sync(self, profile):
        previous = self.store.get("last_success")
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.config["lookback_days"])
        if previous:
            # Recover everything since the last successful scan, even after long downtime.
            cutoff = min(cutoff, datetime.fromisoformat(previous) - timedelta(hours=1))
        all_mail = self.config["sync_all_mail"]
        query = None if all_mail else f"after:{int(cutoff.timestamp())}"
        if all_mail:
            self.store.set("full_sync_complete", "0")
        self.full_sync_processed = 0
        self.full_sync_total = int(profile.get("messagesTotal", 0))
        inventory = set()
        page = None
        while True:
            if self.stop_event.is_set():
                raise ValueError("同步已停止，全量扫描尚未完成")
            params = {"maxResults": 100, "includeSpamTrash": "true"}
            if query:
                params["q"] = query
            if page:
                params["pageToken"] = page
            data = self.gmail.get("/messages", **params)
            for message in data.get("messages", []):
                if self.stop_event.is_set():
                    raise ValueError("同步已停止，全量扫描尚未完成")
                if message["id"] not in inventory:
                    inventory.add(message["id"])
                    if self.ingest(message["id"], refresh_labels=True) is False:
                        inventory.discard(message["id"])
                    self.full_sync_processed += 1
            page = data.get("nextPageToken")
            if not page:
                break
        # Baseline from BEFORE listing: arrivals during backfill appear in the next history scan.
        self.store.set("history_id", profile["historyId"])
        if all_mail:
            self.store.reconcile_mail_inventory(inventory)
            self.store.set("inventory_count", len(inventory))
            self.store.set("inventory_checked_at", now())
            self.store.set("full_sync_complete", "1")

    def _sync_loop(self):
        while not self.stop_event.is_set():
            self.wake.clear()
            if self.gmail.connected:
                self.syncing = True
                try:
                    self.live_sync()
                    self.last_error = ""
                except Exception as error:
                    self.last_error = str(error) if isinstance(error, (ApiError, ValueError)) else "同步异常，请查看终端诊断"
                    self.last_live_error = self.last_error
                    if not isinstance(error, (ApiError, ValueError)):
                        logging.exception("Gmail synchronization failed")
                finally:
                    self.syncing = False
            # Discovery checks keep their configured cadence, even during backfill or body failures.
            self.wake.wait(self.config["poll_seconds"])

    def _model_loop(self):
        while not self.stop_event.is_set():
            # Independent heartbeat: Gmail activity must not mask a stuck model worker.
            self.last_model_activity_at = now()
            with self.config_lock:
                config = dict(self.model)
            job = self.store.model_job() if config["enabled"] else None
            if not job:
                self.stop_event.wait(1)
                continue
            self.model_inflight_started_at = now()
            try:
                message = self.store.model_message(job)
                with self.config_lock:
                    scope_reason = sender_skip_reason(message, self.config)
                    if scope_reason:
                        self.store.set_sender_scope(message, scope_reason)
                    rule = None if scope_reason else self._classify_mail(message)
                    reason = scope_reason or model_skip_reason(message, rule, self.config)
                    skipped = bool(reason and self.store.skip_model_job(job, reason, kind='sender' if scope_reason else ''))
                    skipped = skipped or self.store.model_job_status(job['id']) not in ('pending', 'failed')
                if not scope_reason and not skipped:
                    result = ModelClassifier(config).classify(message)
                    with self.config_lock:
                        # A request started before a scope save may finish later;
                        # the new scope still prevents its result creating alerts.
                        if sender_skip_reason(message, self.config):
                            self.store.set_sender_scope(message, sender_skip_reason(message, self.config))
                        else:
                            self.store.model_finish(job, result)
                self.model_error = ""
            except Exception as error:
                with self.config_lock:
                    current = self.store.mail_detail(job['id'])
                    if current and current.get('scope_skip_reason'):
                        self.model_error = self.store.model_health()['worker_error']
                    else:
                        self.model_error = str(error) if isinstance(error, (ApiError, ValueError)) else "模型识别异常"
                        self.store.model_failure(job, self.model_error)
                self.stop_event.wait(1)
            finally:
                self.model_inflight_started_at = None
                self.last_model_activity_at = now()

    def demo(self):
        samples = [
            ("P0", "[Emergency] TPU power interruption — severe weather", "Due to flooding, Google Cloud TPU resources in us-central2-b will be shut down in 20 minutes. Please checkpoint your workloads now."),
            ("P0", "[Emergency] TPU power capacity issue", "We are actively responding to a curtailment request. All capacity optimized workloads in asia-northeast1-b may be shed within the next 5-30 minutes. Restoration time is unknown."),
            ("P0", "[Emergency] TPU facility power outage", "An unexpected facility power failure has shut down TPU racks in europe-west4-a. Engineers are restoring power.")]
        for index, (priority, subject, body) in enumerate(samples):
            identifier = "demo-" + priority + "-" + str(index + 1)
            message = {"id": identifier, "thread_id": identifier,
                       "subject": subject, "sender": "TAM 示例 <tam@example.com>",
                       "body": body, "received_at": now(), "demo": True}
            self.store.record(message, self.classifier.classify(message))

    def _route_notification_jobs(self):
        # A settings save can wait for one slow channel's HTTP request. Routing
        # must remain independent so newly arriving P0 reaches other channels.
        # Holding this short state lock through fan-out also orders deletion's
        # state removal and queue cancellation against a concurrent route.
        with self.notification_state_lock:
            identifiers = list(self.notification_adapters)
            return self.store.outbox_route(identifiers) if identifiers else 0

    def _ensure_notification_workers(self):
        with self.notification_state_lock:
            identifiers = list(self.notification_adapters)
            for identifier in identifiers:
                worker = self.notification_workers.get(identifier)
                if worker is None or not worker.is_alive():
                    worker = threading.Thread(target=self._notification_channel_loop, args=(identifier,), daemon=True)
                    self.notification_workers[identifier] = worker
                    self.threads.append(worker)
                    worker.start()

    def _notification_loop(self):
        while not self.stop_event.is_set():
            self.notification_wake.clear()
            try:
                self._route_notification_jobs()
                self._ensure_notification_workers()
            except Exception:
                self.notification_error = '客户通知路由异常，等待重试'
                logging.error('Notification routing failed; waiting to retry')
            else:
                self.notification_error = ''
            self.notification_wake.wait(1)

    def _notification_channel_loop(self, channel_id):
        while not self.stop_event.is_set():
            with self.notification_state_lock:
                if channel_id not in self.notification_adapters:
                    return
            self._dispatch_notification_once(channel_id)
            self.stop_event.wait(1)

    def _dispatch_notification_once(self, channel_id=None):
        if channel_id is None:
            self._route_notification_jobs()
            with self.notification_state_lock:
                identifiers = list(self.notification_adapters)
            return any([self._dispatch_notification_once(identifier) for identifier in identifiers])
        with self.notification_state_lock:
            lock = self.notification_channel_locks.setdefault(channel_id, threading.RLock())
        with lock:
            with self.notification_state_lock:
                adapter = self.notification_adapters.get(channel_id)
            if adapter is None:
                return False
            try:
                sent = dispatch_one(self.store, adapter, channel_id=channel_id)
                if sent and not self.store.outbox_health(channel_id=channel_id)['retrying']:
                    with self.notification_state_lock:
                        self.notification_errors.pop(channel_id, None)
                return sent
            except Exception:
                with self.notification_state_lock:
                    self.notification_errors[channel_id] = '客户通知派发异常，等待重试'
                logging.error('Notification dispatcher failed; waiting to retry')
                return False
