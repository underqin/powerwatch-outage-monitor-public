"""Independent authenticated customer feed; never exposes the admin console."""
import base64
import hashlib
import hmac
import json
import re
import secrets
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .config import ROOT, private_json
from .customer_notice import build_customer_notice

CONFIG_FILE = "customer_api.json"
FEED_VERSION = "powerwatch.alert-feed.v1"
ALERT_VERSION = "powerwatch.alert.v1"
DEFAULTS = {"enabled": False, "bind": "127.0.0.1", "port": 8766,
            "allowed_hosts": ["127.0.0.1", "localhost"], "token": ""}


class CustomerApiError(ValueError):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def validate_settings(value):
    if not isinstance(value, dict):
        raise ValueError("客户查询 API 配置必须为对象")
    config = {**DEFAULTS, **value}
    if type(config["enabled"]) is not bool:
        raise ValueError("客户查询 API 启用状态必须为布尔值")
    if config["bind"] not in ("127.0.0.1", "0.0.0.0"):
        raise ValueError("客户查询 API 监听地址必须为 127.0.0.1 或 0.0.0.0")
    if type(config["port"]) is not int or not 1 <= config["port"] <= 65535:
        raise ValueError("客户查询 API 端口必须为 1–65535 的整数")
    hosts = config["allowed_hosts"]
    if (not isinstance(hosts, list) or not 1 <= len(hosts) <= 20
            or any(not isinstance(host, str) or len(host) > 253
                   or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", host)
                   for host in hosts)):
        raise ValueError("客户查询 API 允许主机必须为完整主机名列表，不使用通配符")
    config["allowed_hosts"] = sorted(set(host.lower() for host in hosts))
    token = config["token"]
    if not isinstance(token, str) or (token and not re.fullmatch(r"[A-Za-z0-9_-]{32,512}", token)):
        raise ValueError("客户查询 API 令牌格式无效")
    if config["enabled"] and not token:
        raise ValueError("启用客户查询 API 前必须配置访问令牌")
    return {key: config[key] for key in DEFAULTS}


def load_settings(directory):
    path = Path(directory) / CONFIG_FILE
    if not path.exists():
        return validate_settings(DEFAULTS)
    try:
        return validate_settings(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, UnicodeError, TypeError):
        raise ValueError("客户查询 API 配置无效，请检查私有配置文件") from None


def init_settings(directory, *, enabled=False, bind="127.0.0.1", port=8766, allowed_hosts=None):
    path = Path(directory) / CONFIG_FILE
    if path.exists():
        raise ValueError("客户查询 API 配置已存在，未覆盖原令牌；可使用 rotate-token")
    config = validate_settings({**DEFAULTS, "enabled": enabled, "bind": bind, "port": port,
                                "allowed_hosts": allowed_hosts or DEFAULTS["allowed_hosts"],
                                "token": secrets.token_urlsafe(32)})
    private_json(path, config)
    return path


def rotate_token(directory):
    path = Path(directory) / CONFIG_FILE
    if not path.exists():
        raise ValueError("客户查询 API 配置不存在，请先初始化")
    config = load_settings(directory)
    config["token"] = secrets.token_urlsafe(32)
    private_json(path, config)
    return path


def _utc(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError):
        return None


def alert_display_fields(payload):
    """Project the six customer fields from the same immutable notification text.

    This also upgrades old response shapes without modifying stored snapshots,
    cursors, delivery receipts, or guessing an absent timezone.
    """
    result = dict(payload)
    text = str(result.get('message_markdown') or '')
    def field(label):
        match = re.search(r"^\*\*" + re.escape(label) + r"：\*\*[ \t]*(.*?)(?=\n\n\*\*|\Z)", text, re.M | re.S)
        if not match:
            return ''
        return re.sub(r"\\([\\`*_\[\]()<>|~#])", r"\1", match.group(1).strip())
    resources = field('受影响资源')
    result.update({
        'maintenance_start_time': field('维护开始时间') or '尚未提供',
        'expected_end_time': field('预计结束时间') or '尚未提供',
        'maintenance_duration': field('维护总时长') or '尚未提供',
        'affected_area': field('影响区域') or '尚未提供',
        'affected_resources': [line[2:].strip() for line in resources.splitlines() if line.startswith('- ')],
        'impact_scope': field('影响范围') or '尚未提供',
    })
    return result


def project_alert(event):
    """Publish only the customer fields, keeping original evidence private."""
    if event.get("priority") != "P0" or event.get("demo") or event.get("status") == "excluded":
        raise ValueError("客户查询 API 只发布真实 P0 通知")
    event = dict(event)
    if isinstance(event.get("power_details"), str):
        event["power_details"] = json.loads(event["power_details"])
    notice = build_customer_notice(event)
    details, impact = notice["power_details"], notice["impact"]
    identifier = hashlib.sha256(event["id"].encode("utf-8")).hexdigest()[:32]
    return alert_display_fields({
        "schema_version": ALERT_VERSION, "id": "pwa_" + identifier,
        "priority": "P0", "event_type": "tpu_unplanned_power_warning",
        "title": notice["title"],
        "received_at": _utc(event.get("received_at")),
        "detected_at": _utc(event.get("detected_at")),
        "start_time": _utc(details["start_time"]), "end_time": _utc(details["end_time"]),
        "duration_minutes": details["duration_minutes"],
        "start_window_minutes": details["start_window_minutes"],
        **{field: details[field] for field in ("start_time_estimated", "end_time_estimated",
                                              "duration_estimated")},
        **impact,
        "message_markdown": notice["markdown_message"],
    })


def encode_cursor(epoch, sequence):
    data = json.dumps([epoch, sequence], separators=(",", ":")).encode()
    return "pc1." + base64.urlsafe_b64encode(data).decode().rstrip("=")


def decode_cursor(value, stream):
    if value is None:
        return 0
    if not isinstance(value, str) or not re.fullmatch(r"pc1\.[A-Za-z0-9_-]{1,300}", value):
        raise CustomerApiError("invalid_cursor", "游标格式无效")
    try:
        raw = value[4:] + "=" * (-len(value[4:]) % 4)
        epoch, sequence = json.loads(base64.b64decode(raw, altchars=b"-_", validate=True))
        if not isinstance(epoch, str) or type(sequence) is not int or sequence < 0:
            raise ValueError
    except (ValueError, TypeError, UnicodeError):
        raise CustomerApiError("invalid_cursor", "游标格式无效") from None
    if epoch != stream["epoch"] or sequence > stream["high_water"]:
        raise CustomerApiError("invalid_cursor", "游标不属于当前告警流，请重新初始化订阅", 409)
    return sequence


def _publish_ready(store):
    # Finish the existing ready backlog before returning a baseline cursor.
    # Bound work per request; a large initial import can retry safely.
    for _ in range(20):
        if store.publish_customer_alerts(project_alert, batch_size=500) < 500:
            return
    raise CustomerApiError("stream_initializing", "告警流正在初始化，请稍后重试", 503)


def create_customer_api_server(store, directory, *, port=None, bind=None, health_provider=None):
    settings = load_settings(directory)
    if not settings["enabled"]:
        raise ValueError("客户查询 API 尚未启用")
    host = bind if bind is not None else settings["bind"]
    number = port if port is not None else settings["port"]
    if host not in ("127.0.0.1", "0.0.0.0") or type(number) is not int or not 0 <= number <= 65535:
        raise ValueError("客户查询 API 监听地址或端口无效")

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(10)
            super().setup()

        def log_message(self, *args):
            # URLs, credentials and customer facts must not enter access logs.
            pass

        def reply(self, value, status=200):
            data = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if status == 401:
                self.send_header("WWW-Authenticate", 'Bearer realm="powerwatch-customer-api"')
            if status == 405:
                self.send_header("Allow", "GET")
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def error(self, error):
            self.reply({"error": {"code": error.code, "message": error.message}}, error.status)

        def authenticate(self):
            try:
                current = load_settings(directory)
            except ValueError:
                raise CustomerApiError("configuration_error", "客户 API 配置不可用", 503) from None
            if not current["enabled"]:
                raise CustomerApiError("disabled", "客户 API 已停用", 503)
            hosts = self.headers.get_all("Host") or []
            try:
                if len(hosts) != 1 or len(hosts[0]) > 300 or any(char in hosts[0] for char in "/?#@ \t\r\n"):
                    raise ValueError
                host = urlsplit("//" + hosts[0])
                if not host.hostname or host.hostname.lower() not in current["allowed_hosts"]:
                    raise ValueError
                if host.port is not None and not 1 <= host.port <= 65535:
                    raise ValueError
            except ValueError:
                raise CustomerApiError("invalid_host", "请求主机不在允许范围", 403) from None
            values = self.headers.get_all("Authorization") or []
            candidate = values[0][7:] if len(values) == 1 and values[0].startswith("Bearer ") else ""
            if not candidate or len(candidate) > 512 or not hmac.compare_digest(
                    candidate.encode("utf-8"), current["token"].encode("utf-8")):
                raise CustomerApiError("unauthorized", "API authentication required", 401)

        def do_GET(self):
            try:
                self.authenticate()
                if len(self.path) > 4096:
                    raise CustomerApiError("invalid_query", "查询参数无效")
                url = urlsplit(self.path)
                try:
                    params = parse_qs(url.query, keep_blank_values=True, strict_parsing=True)
                    if any(len(values) != 1 for values in params.values()):
                        raise ValueError
                except ValueError:
                    raise CustomerApiError("invalid_query", "查询参数无效") from None
                if url.path == "/v1/alerts":
                    if set(params) - {"cursor", "limit"}:
                        raise CustomerApiError("invalid_query", "仅接受 cursor 和 limit")
                    raw_limit = params.get("limit", ["50"])[0]
                    if not re.fullmatch(r"[0-9]{1,3}", raw_limit) or not 1 <= int(raw_limit) <= 100:
                        raise CustomerApiError("invalid_limit", "limit 必须为 1–100")
                    _publish_ready(store)
                    stream = store.customer_alert_stream()
                    sequence = decode_cursor(params.get("cursor", [None])[0], stream)
                    page = store.customer_alerts(sequence, int(raw_limit))
                    self.reply({"schema_version": FEED_VERSION,
                                "items": [alert_display_fields(item["payload"]) for item in page["items"]],
                                "next_cursor": encode_cursor(page["epoch"], page["next_sequence"]),
                                "has_more": page["has_more"]})
                elif url.path == "/v1/status":
                    if params:
                        raise CustomerApiError("invalid_query", "状态接口不接受查询参数")
                    _publish_ready(store)
                    stream = store.customer_alert_stream()
                    health = health_provider() if health_provider else {
                        "status": "unknown", "last_success": store.get("last_check") or store.get("last_success")}
                    self.reply({"schema_version": FEED_VERSION,
                                "latest_cursor": encode_cursor(stream["epoch"], stream["high_water"]),
                                "status": health.get("status", "unknown"),
                                "last_success": _utc(health.get("last_success"))})
                elif re.fullmatch(r"/v1/alerts/pwa_[0-9a-f]{32}", url.path):
                    if params:
                        raise CustomerApiError("invalid_query", "详情接口不接受查询参数")
                    _publish_ready(store)
                    item = store.customer_alert(url.path.rsplit("/", 1)[1])
                    if not item:
                        raise CustomerApiError("alert_not_found", "告警不存在", 404)
                    self.reply(alert_display_fields(item["payload"]))
                elif url.path == "/v1/openapi.json":
                    if params:
                        raise CustomerApiError("invalid_query", "文档接口不接受查询参数")
                    self.reply(json.loads((ROOT / "docs/customer-api.openapi.json").read_text(encoding="utf-8")))
                else:
                    raise CustomerApiError("not_found", "接口不存在", 404)
            except CustomerApiError as error:
                self.error(error)
            except Exception:
                self.error(CustomerApiError("internal_error", "客户 API 暂不可用，请稍后重试", 500))

        def reject_method(self):
            try:
                self.authenticate()
                raise CustomerApiError("method_not_allowed", "客户 API 仅允许 GET", 405)
            except CustomerApiError as error:
                self.error(error)

        do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = reject_method

    server = ThreadingHTTPServer((host, number), Handler)
    server.daemon_threads = True
    return server
