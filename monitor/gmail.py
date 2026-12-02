import base64
import hashlib
import json
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlencode, quote
from .config import MAILBOX, private_json
from .http_client import ApiError, request_json

SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
API = "https://gmail.googleapis.com/gmail/v1/users/me"


class Gmail:
    def __init__(self, directory, redirect_uri):
        self.directory = Path(directory)
        self.redirect_uri = redirect_uri
        self.lock = threading.RLock()
        self.pending = None
        self.token = None
        path = self.directory / "token.json"
        if path.exists():
            self.token = json.loads(path.read_text(encoding="utf-8"))
            if not MAILBOX or self.token.get("email", "").lower() != MAILBOX:
                raise ValueError("本地授权账户与监控邮箱不一致")

    @property
    def connected(self):
        with self.lock:
            return self.token is not None

    def has_credentials(self):
        return (self.directory / "credentials.json").exists()

    def credentials(self):
        path = self.directory / "credentials.json"
        if not path.exists():
            raise ValueError("请先导入 Google OAuth 客户端 JSON")
        value = json.loads(path.read_text(encoding="utf-8"))
        self.check_redirect(value)
        return self.validate_credentials(value)

    @staticmethod
    def validate_credentials(value):
        if not isinstance(value, dict) or ("installed" in value) == ("web" in value):
            raise ValueError("需要 Google 下载的 Web 应用或桌面应用 OAuth JSON")
        client = value.get("web", value.get("installed"))
        if not isinstance(client, dict) or not isinstance(client.get("client_id"), str) or not client["client_id"].endswith(".apps.googleusercontent.com"):
            raise ValueError("OAuth JSON 缺少有效的 Google client_id")
        if not isinstance(client.get("client_secret", ""), str) or ("web" in value and not client.get("client_secret")):
            raise ValueError("Web OAuth 客户端需要有效的 client_secret")
        return {"client_id": client["client_id"], "client_secret": client.get("client_secret", "")}

    def check_redirect(self, value):
        self.validate_credentials(value)
        if "web" in value and self.redirect_uri not in value["web"].get("redirect_uris", []):
            raise ValueError(f"请在 Web OAuth 客户端添加授权重定向 URI：{self.redirect_uri}，然后重新下载 JSON")

    def import_credentials(self, value):
        self.validate_credentials(value)
        self.check_redirect(value)
        with self.lock:
            if self.token:
                raise ValueError("请先断开当前邮箱连接，再更换 OAuth 客户端")
            private_json(self.directory / "credentials.json", value)

    def auth_url(self):
        with self.lock:
            if not MAILBOX:
                raise ValueError("请设置 POWERWATCH_MAILBOX 后重启 PowerWatch，再连接 Gmail")
            client = self.credentials()
            verifier = secrets.token_urlsafe(64)
            state = secrets.token_urlsafe(32)
            self.pending = {"state": state, "verifier": verifier, "expires": time.time() + 600}
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
                "client_id": client["client_id"], "redirect_uri": self.redirect_uri,
                "response_type": "code", "scope": SCOPE, "access_type": "offline",
                "prompt": "consent", "login_hint": MAILBOX, "state": state,
                "code_challenge": challenge, "code_challenge_method": "S256"})

    def complete_auth(self, state, code, denied=False):
        with self.lock:
            pending = self.pending
            if not pending or pending["expires"] < time.time() or not secrets.compare_digest(pending["state"], state):
                raise ValueError("授权已过期或 state 无效，请重新点击连接 Gmail")
            self.pending = None
            if denied or not code:
                raise ValueError("Google 授权未完成，请重新连接")
            token = request_json("https://oauth2.googleapis.com/token", form={
                **self.credentials(), "code": code, "code_verifier": pending["verifier"],
                "grant_type": "authorization_code", "redirect_uri": self.redirect_uri})
            if SCOPE not in token.get("scope", "").split() or not token.get("refresh_token"):
                raise ValueError("需要 Gmail 只读权限及离线授权，请重新连接")
            profile = request_json(API + "/profile", headers={"Authorization": "Bearer " + token["access_token"]})
            if profile["emailAddress"].lower() != MAILBOX:
                raise ValueError(f"请选择 {MAILBOX} 账户；当前账户不匹配，未保存授权")
            token["expires_at"] = time.time() + token.get("expires_in", 3600)
            token["email"] = MAILBOX
            private_json(self.directory / "token.json", token)
            self.token = token

    def access_token(self, force=False):
        with self.lock:
            if not self.token:
                raise ValueError("邮箱尚未连接，请完成 Google 授权")
            if force or self.token.get("expires_at", 0) < time.time() + 60:
                try:
                    fresh = request_json("https://oauth2.googleapis.com/token", form={
                        **self.credentials(), "refresh_token": self.token["refresh_token"], "grant_type": "refresh_token"})
                except ApiError as error:
                    if error.code == "invalid_grant":
                        self.disconnect()
                        raise ValueError("Google 授权已过期或被撤销，请重新连接 Gmail") from None
                    raise
                self.token.update(fresh)
                self.token["expires_at"] = time.time() + fresh.get("expires_in", 3600)
                private_json(self.directory / "token.json", self.token)
            return self.token["access_token"]

    def get(self, route, **params):
        url = API + route + ("?" + urlencode(params) if params else "")
        try:
            return request_json(url, headers={"Authorization": "Bearer " + self.access_token()})
        except ApiError as error:
            if error.status != 401:
                raise
            return request_json(url, headers={"Authorization": "Bearer " + self.access_token(force=True)})

    def profile(self):
        return self.get("/profile")

    def message(self, message_id):
        return self.get("/messages/" + quote(message_id, safe=""), format="raw")

    def message_labels(self, message_id):
        return self.get("/messages/" + quote(message_id, safe=""), format="minimal")

    def disconnect(self):
        with self.lock:
            self.token = None
            self.pending = None
            (self.directory / "token.json").unlink(missing_ok=True)
