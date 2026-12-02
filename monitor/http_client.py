import json
import urllib.error
import urllib.parse
import urllib.request


class ApiError(Exception):
    def __init__(self, status, code="request_failed"):
        self.status, self.code = status, code
        super().__init__(f"API 请求失败（HTTP {status}，{code}）")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Do not forward bearer secrets to redirects.


def request_json(url, headers=None, form=None, payload=None, timeout=20):
    headers = dict(headers or {})
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        code = "request_failed"
        try:
            detail = json.loads(error.read(4096)).get("error")
            candidate = detail.get("status", detail.get("code")) if isinstance(detail, dict) else detail
            if isinstance(candidate, str) and candidate.replace("_", "").isalnum() and len(candidate) <= 80:
                code = candidate
        except (ValueError, AttributeError):
            pass
        raise ApiError(error.code, code) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise ApiError(0, "network_error") from None


def validate_model_url(value):
    url = urllib.parse.urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError("模型 API 地址必须是无凭据、无查询参数的 HTTPS 地址")
    return value.rstrip("/")
