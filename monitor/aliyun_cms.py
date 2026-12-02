"""Alibaba Cloud CMS RPC adapter. Credentials stay in private channel settings."""
import base64
import hashlib
import hmac
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone

from .http_client import NoRedirect
from .notifications import NotificationDeliveryError

ENDPOINT = 'https://metrics.cn-hangzhou.aliyuncs.com/'
CMS_FIELDS = ('access_key_id', 'access_key_secret')


def validate_cms_fields(value):
    output = {}
    for field in CMS_FIELDS:
        candidate = value.get(field, '')
        if not isinstance(candidate, str) or len(candidate) > 256 or (candidate and not re.fullmatch(r'[A-Za-z0-9]+', candidate)):
            raise ValueError('阿里云 AccessKey 格式无效')
        if value.get('enabled') and not candidate:
            raise ValueError('启用 CMS 前请配置阿里云 AccessKey ID 和 Secret')
        output[field] = candidate
    event = value.get('cms_event_name', 'PowerWatch_P0_Outage')
    group = value.get('cms_group_id', '0')
    if not isinstance(event, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}', event):
        raise ValueError('CMS 事件名称需为字母开头的字母、数字或下划线，最多 64 字符')
    if not isinstance(group, str) or not re.fullmatch(r'[0-9]{1,32}', group):
        raise ValueError('CMS 应用分组 ID 必须为数字，未分组使用 0')
    return {**output, 'cms_event_name': event, 'cms_group_id': group}


def signed_form(parameters, secret):
    """Alibaba RPC v1 signing: RFC3986 canonical query and HMAC-SHA1."""
    quote = lambda value: urllib.parse.quote(str(value), safe='~')
    canonical = '&'.join(quote(key) + '=' + quote(value) for key, value in sorted(parameters.items()))
    to_sign = 'POST&%2F&' + quote(canonical)
    signature = base64.b64encode(hmac.new((secret + '&').encode(), to_sign.encode(), hashlib.sha1).digest()).decode()
    return urllib.parse.urlencode({**parameters, 'Signature': signature}).encode()


class AliyunCmsNotificationAdapter:
    def __init__(self, config):
        self.config = {**config, **validate_cms_fields(config)}
        if not config.get('enabled'):
            raise ValueError('CMS 渠道未启用')

    def send(self, payload, *, idempotency_key):
        if not isinstance(payload, dict) or not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 1000:
            raise NotificationDeliveryError(code='invalid_payload')
        notice = payload.get('customer_notice') or {}
        is_test = payload.get('source') == 'test' and notice.get('test_only') is True
        if payload.get('priority') != 'P0' and not is_test:
            raise NotificationDeliveryError(code='invalid_payload')
        # Stable correlation key is for auditing; CMS does not guarantee deduplication.
        event_id = hashlib.sha256(idempotency_key.encode()).hexdigest()
        subject = str(payload.get('subject') or '')[:256]
        test_marker = is_test or bool(re.search(r'\[(?:TEST|测试)\]', subject, flags=re.I))
        message = str(notice.get('message') or subject or 'P0 电力告警')[:1500]
        content = {'source': 'powerwatch', 'event_id': event_id, 'priority': 'P0',
                   'test': test_marker, 'subject': subject,
                   'message': ('【联调测试，无真实断电】\n' if test_marker else '') + message}
        params = {'Action': 'PutCustomEvent', 'Version': '2019-01-01', 'Format': 'JSON',
                  'AccessKeyId': self.config['access_key_id'], 'SignatureMethod': 'HMAC-SHA1',
                  'SignatureVersion': '1.0', 'SignatureNonce': str(uuid.uuid4()),
                  'Timestamp': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                  'EventInfo.1.EventName': self.config['cms_event_name'],
                  'EventInfo.1.GroupId': self.config['cms_group_id'],
                  'EventInfo.1.Time': str(int(time.time() * 1000)),
                  'EventInfo.1.Content': json.dumps(content, ensure_ascii=False, separators=(',', ':'))}
        request = urllib.request.Request(ENDPOINT, data=signed_form(params, self.config['access_key_secret']),
                    headers={'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json'}, method='POST')
        try:
            with urllib.request.build_opener(NoRedirect()).open(request, timeout=self.config['timeout_seconds']) as response:
                if response.status != 200:
                    raise NotificationDeliveryError(response.status, 'http_error')
                raw = response.read(32769)
                if len(raw) > 32768:
                    raise NotificationDeliveryError(response.status, 'invalid_response')
                result = json.loads(raw)
                if not isinstance(result, dict) or 'Code' not in result:
                    raise NotificationDeliveryError(response.status, 'invalid_response')
                if str(result['Code']) != '200':
                    raise NotificationDeliveryError(response.status, 'provider_rejected')
                request_id = result.get('RequestId', '')
                if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,128}', request_id):
                    raise NotificationDeliveryError(response.status, 'invalid_response')
                return {'transport': 'aliyun_cms', 'http_status': 200, 'provider_accepted': True,
                        'request_id': request_id, 'event_id': event_id,
                        'event_name': self.config['cms_event_name'], 'group_id': self.config['cms_group_id'],
                        'delivered_at': datetime.now(timezone.utc).isoformat(), 'customer_acknowledged': False}
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
            raise NotificationDeliveryError(status, 'redirect_rejected' if 300 <= status < 400 else 'http_error') from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise NotificationDeliveryError(code='network_error') from None
        except (ValueError, TypeError, UnicodeError):
            raise NotificationDeliveryError(code='invalid_response') from None
