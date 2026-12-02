#!/usr/bin/env python3
"""Run with: python3 app.py. Python 3.10+, no third-party dependencies."""
import argparse
import html
import json
import logging
import os
import secrets
import signal
import threading
import time
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from monitor.config import ROOT, MAILBOX
from monitor.gmail import Gmail
from monitor.http_client import ApiError
from monitor.llm import ModelClassifier
from monitor.notifications import build_customer_notice, NotificationDeliveryError
from monitor.power_notice import extract_power_details
from monitor.service import Monitor
from monitor.store import Store
from monitor.customer_api import create_customer_api_server, load_settings as load_customer_api_settings


def monitor_health(monitor, gmail, store):
    """Health is based on actual successful live reads, not a cosmetic activity flag."""
    last_check = getattr(monitor, "last_check", monitor.last_success)
    queue = store.gmail_health() if hasattr(store, "gmail_health") else {}
    live_error = getattr(monitor, "last_live_error", monitor.last_error)
    backfill_error = getattr(monitor, "backfill_error", "")
    model_error = getattr(monitor, "model_error", "")
    models = store.model_counts() if hasattr(store, "model_counts") else {}
    model_queue = store.model_health() if hasattr(store, "model_health") else {}
    notification = monitor.notification_status() if hasattr(monitor, 'notification_status') else {}
    status, errors = "disconnected", []
    if gmail.connected:
        if last_check is None:
            status = "connecting"
        else:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(last_check)).total_seconds()
            status = "stale" if age > max(90, monitor.config["poll_seconds"] * 3) else "healthy"
        if live_error:
            errors.append("新邮件检查失败：" + live_error)
        if getattr(monitor, 'rule_recheck_error', ''):
            errors.append(monitor.rule_recheck_error)
        if backfill_error:
            errors.append("历史核对未完成：" + backfill_error)
        if queue.get("failed", 0):
            errors.append(f"{queue['failed']} 封邮件读取失败，尚未完成核查")
        if queue.get("retrying", 0):
            errors.append(f"{queue['retrying']} 封邮件读取异常，正在重试")
        oldest = queue.get("oldest_live_pending_age_seconds", queue.get("oldest_live_age_seconds", 0)) or 0
        if oldest > max(90, monitor.config["poll_seconds"] * 3):
            errors.append("新来信正文读取积压，监控处理已延迟")
        if model_error:
            errors.append("模型识别异常：" + model_error)
        elif model_queue.get("retrying", 0):
            errors.append(f"{model_queue['retrying']} 封邮件模型识别异常，正在重试")
        elif models.get("failed", 0):
            errors.append(f"{models['failed']} 封邮件模型识别失败，等待自动退避重试")
        if model_queue.get("pending", 0) and getattr(monitor, "model", {"enabled": True}).get("enabled", False):
            inflight = getattr(monitor, "model_inflight_started_at", None)
            heartbeat = getattr(monitor, "last_model_activity_at", None) or getattr(monitor, "started_at", None)
            threshold = 90  # Twice the model HTTP timeout; separate from Gmail polling.
            if inflight and (datetime.now(timezone.utc) - datetime.fromisoformat(inflight)).total_seconds() > threshold:
                errors.append("模型请求处理已超时，识别线程没有完成当前邮件")
            elif not inflight and heartbeat and (datetime.now(timezone.utc) - datetime.fromisoformat(heartbeat)).total_seconds() > threshold:
                errors.append("模型识别线程已停止响应，仍有邮件待核查")
        if notification.get('status') == 'error':
            errors.append('客户通知异常：' + notification.get('error', '通知尚未送达'))
        if errors:
            status = "error"
        elif status == "healthy" and (getattr(monitor, "backfilling", False) or monitor.syncing
                or queue.get("pending", 0) or queue.get("processing", 0) or model_queue.get("pending", 0)):
            status = "syncing"
    return {"status": status, "last_success": last_check,
            "last_error": "；".join(errors), "gmail_jobs": queue,
            "model_health": {**model_queue,
                "inflight_started_at": getattr(monitor, "model_inflight_started_at", None),
                "worker_heartbeat_at": getattr(monitor, "last_model_activity_at", None)},
            "sync_activity_at": getattr(monitor, "last_progress_at", None)}


def create_server(directory, port=8765, start_workers=True, notification_adapter=None):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(directory, 0o700)
    csrf = secrets.token_urlsafe(32)
    # This application only handles unplanned physical power incidents.
    store = Store(directory / "monitor.sqlite3", alert_priorities=('P0',),
                  notification_priorities=('P0',))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            # OAuth codes, API keys and email contents must never enter access logs.
            pass

        def host_ok(self):
            return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

        def reply(self, value, status=200, content_type="application/json; charset=utf-8"):
            data = json.dumps(value, ensure_ascii=False).encode() if content_type.startswith("application/json") else value
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            if not self.host_ok():
                self.reply({"error": "仅允许通过 127.0.0.1 访问"}, 403)
                return
            url = urlsplit(self.path)
            params = parse_qs(url.query)
            try:
                if url.path == "/" and ("code" in params or "error" in params or "state" in params):
                    gmail.complete_auth(params.get("state", [""])[0], params.get("code", [""])[0], "error" in params)
                    monitor.request_sync()
                    self.send_response(303)
                    self.send_header("Location", "/?connected=1")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                elif url.path == "/api/state":
                    health = monitor_health(monitor, gmail, store)
                    self.reply({"mailbox": MAILBOX, "connected": gmail.connected,
                        "has_credentials": gmail.has_credentials(), **health,
                        "model_error": monitor.model_error, "model_jobs": store.model_counts(),
                        "settings": monitor.settings(), "events": store.events(), "excluded_events": store.events(excluded=True),
                        "notification_channel": monitor.notification_status(),
                        "customer_api": {"enabled": self.server.customer_api_enabled,
                            "ready": self.server.customer_api_server is not None,
                            "port": self.server.customer_api_port,
                            "error": self.server.customer_api_error},
                        "alert_priorities": ['P0'],
                        "notification_priorities": ['P0'],
                        "outbox": store.outbox_counts(), "failed_models": store.failed_models(),
                        "counts": store.counts(), "mail_counts": store.mail_counts(),
                        "coverage": monitor.coverage(), "csrf_token": csrf})
                elif url.path == "/api/health":
                    health = monitor_health(monitor, gmail, store)
                    self.reply({**health, "connected": gmail.connected,
                        "model_jobs": store.model_counts(), "coverage": monitor.coverage(),
                        "notification_channel": monitor.notification_status()},
                        200 if health["status"] in ("healthy", "syncing") else 503)
                elif url.path == "/api/notifications/settings":
                    self.reply(monitor.notification_settings())
                elif url.path == "/api/mails":
                    self.reply(store.mails_page(page=int(params.get("page", ["1"])[0]),
                        page_size=int(params.get("page_size", ["50"])[0]),
                        search=params.get("search", [""])[0], folder=params.get("folder", ["all"])[0],
                        classification=params.get("classification", ["all"])[0]))
                elif url.path.startswith("/api/mails/"):
                    item = store.mail_detail(unquote(url.path[len("/api/mails/"):]))
                    self.reply(item if item else {"error": "邮件不存在或尚未同步"}, 200 if item else 404)
                elif url.path in ("/", "/static/app.js", "/static/style.css"):
                    path, content_type = {
                        "/": ("index.html", "text/html; charset=utf-8"),
                        "/static/app.js": ("app.js", "text/javascript; charset=utf-8"),
                        "/static/style.css": ("style.css", "text/css; charset=utf-8")}[url.path]
                    self.reply((ROOT / "static" / path).read_bytes(), content_type=content_type)
                else:
                    self.reply({"error": "页面不存在"}, 404)
            except (ValueError, ApiError) as error:
                if url.path.startswith("/api/"):
                    self.reply({"error": str(error)}, 400)
                else:
                    self.reply(("<!doctype html><meta charset='utf-8'><h2>Gmail 授权未完成</h2><p>" + html.escape(str(error)) + "</p><a href='/'>返回控制台</a>").encode(), 400, "text/html; charset=utf-8")

        def do_POST(self):
            origin = f"http://127.0.0.1:{self.server.server_port}"
            if not self.host_ok() or self.headers.get("Origin") != origin or not secrets.compare_digest(self.headers.get("X-CSRF-Token", ""), csrf):
                self.reply({"error": "请求校验失败，请刷新控制台"}, 403)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 128000 or not self.headers.get("Content-Type", "").startswith("application/json"):
                    raise ValueError("请求必须为 JSON，且不超过 128KB")
                value = json.loads(self.rfile.read(length))
                if not isinstance(value, dict):
                    raise ValueError("请求必须为 JSON 对象")
                path = urlsplit(self.path).path
                if path == "/api/credentials":
                    gmail.import_credentials(value)
                elif path == "/api/oauth/start":
                    auth_url = gmail.auth_url()
                    opened = webbrowser.open(auth_url)
                    self.reply({"ok": True, "opened": opened, "url": auth_url})
                    return
                elif path == "/api/disconnect":
                    # Wait for in-flight scanning before disconnecting; preserve events and cursor.
                    with monitor.sync_lock:
                        gmail.disconnect()
                    monitor.last_error = ""
                elif path == "/api/settings":
                    monitor.save_settings(value)
                elif path == "/api/notifications/settings":
                    self.reply({"ok": True, **monitor.save_notification_settings(value)})
                    return
                elif path == "/api/notifications/delete":
                    self.reply({"ok": True, **monitor.delete_notification_channel(value)})
                    return
                elif path == "/api/notifications/test":
                    self.reply({"ok": True, "receipt": monitor.test_notification_channel(value.get('id'))})
                    return
                elif path in ("/api/sync", "/api/rescan"):
                    if not gmail.connected:
                        raise ValueError("请先连接 Gmail")
                    monitor.request_sync(full=path == "/api/rescan")
                elif path == "/api/events/status":
                    store.update_status(value.get("id"), value.get("status"), value.get("reason", "人工确认不是机房电力或 TPU 物理维护通知"))
                elif path == "/api/demo":
                    monitor.demo()
                elif path == "/api/demo/clear":
                    store.clear_demo()
                elif path == "/api/model/retry":
                    store.retry_models()
                elif path == "/api/classify-test":
                    subject, body = value.get("subject", ""), value.get("body", "")
                    if not isinstance(subject, str) or not isinstance(body, str) or not (subject.strip() or body.strip()):
                        raise ValueError("请填写测试邮件的主题或正文")
                    message = {"subject": subject[:1000], "body": body[:16000], "sender": "测试样本"}
                    result = {"rule": monitor.classifier.classify(message, monitor.config["trusted_senders"]), "model": None}
                    if value.get("use_model") is True:
                        if not monitor.model["api_key"]:
                            raise ValueError("请先在设置中保存模型 API Key")
                        result["model"] = ModelClassifier(dict(monitor.model)).classify(message)
                    notice = result['rule'] if result['rule'] and result['rule']['priority'] == 'P0' else None
                    if not notice and result['model'] and result['model']['is_notice'] and result['model']['priority'] == 'P0':
                        notice = result['model']
                    if notice and notice['priority'] == 'P0':
                        details = notice.get('power_details') or extract_power_details(message, notice)
                        if result['model'] and result['model']['is_notice'] and result['model']['priority'] == 'P0':
                            details = result['model'].get('power_details') or details
                        preview_event = {**message, **notice, 'id': 'test-preview', 'source': 'test',
                            'status': notice.get('status', 'new'), 'power_details': details}
                        result['customer_notice'] = build_customer_notice(preview_event)
                        result['customer_notice']['preview_only'] = True
                    else:
                        result['customer_notice'] = None
                    self.reply(result)
                    return
                else:
                    self.reply({"error": "接口不存在"}, 404)
                    return
                self.reply({"ok": True})
            except NotificationDeliveryError as error:
                self.reply({"error": error.safe_message, "error_code": error.code}, 502)
            except (ValueError, ApiError, TypeError) as error:
                self.reply({"error": str(error)}, 400)
            except Exception:
                logging.exception("Local API request failed")
                self.reply({"error": "操作失败，请查看终端诊断"}, 500)

    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except Exception:
        store.db.close()
        raise
    gmail = Gmail(directory, f"http://127.0.0.1:{server.server_port}/")
    monitor = Monitor(directory, store, gmail, notification_adapter)
    server.monitor = monitor
    server.customer_api_enabled = False
    server.customer_api_server = None
    server.customer_api_port = None
    server.customer_api_error = ""
    if start_workers:
        monitor.start()
    return server


def start_customer_api(server, directory):
    """Expose only the separate bearer-protected read API when configured."""
    try:
        config = load_customer_api_settings(directory)
        server.customer_api_enabled = config["enabled"]
        server.customer_api_port = config["port"]
        if not config["enabled"]:
            return None
        api = create_customer_api_server(server.monitor.store, directory,
            health_provider=lambda: monitor_health(server.monitor, server.monitor.gmail,
                                                  server.monitor.store))
        server.customer_api_server = api
        worker = threading.Thread(target=api.serve_forever, daemon=True)
        worker.start()
        return worker
    except (OSError, ValueError):
        # A customer API problem must not stop Gmail ingestion or bot delivery.
        server.customer_api_error = "客户查询 API 未启动，请检查私有配置和监听端口"
        return None


def main():
    parser = argparse.ArgumentParser(description="Gmail TPU 电力通知监控")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    parser.add_argument("--open", action="store_true", help="在系统浏览器打开控制台")
    parser.add_argument("--demo", action="store_true", help="添加明确标注的演示事件")
    args = parser.parse_args()
    os.umask(0o077)
    def terminate(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, terminate)
    server = create_server(args.data_dir, args.port)
    api_worker = start_customer_api(server, args.data_dir)
    url = f"http://127.0.0.1:{server.server_port}"
    if args.demo:
        server.monitor.demo()
    print(f"TPU 通知监控已启动：{url}\n按 Ctrl+C 停止。", flush=True)
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if server.customer_api_server is not None:
            server.customer_api_server.shutdown()
            server.customer_api_server.server_close()
            if api_worker:
                api_worker.join(timeout=3)
        server.monitor.stop()
        server.server_close()


if __name__ == "__main__":
    main()
