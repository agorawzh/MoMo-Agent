"""Unified read-only external Connectors (Feishu personal OAuth & Composio email) for MoMo Agent.

All synced items are stored locally in `context.sqlite` (`connector_items`), indexed into
`memory_search` (BM25 + RRF), and surfaced to Dream & Morning Briefing without ever
exposing credentials to the UI or LLM.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
from email.header import decode_header, make_header
from email.utils import parseaddr
import hashlib
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen

import composio_mail
from composio_mail import ComposioKeyRejectedError, ConnectorError

CONNECTOR_KINDS = ("feishu", "email")
MAX_ITEM_CONTENT_CHARS = 16_000
DEFAULT_SYNC_DAYS = 7
DEFAULT_MAX_EMAILS = 80
DEFAULT_MAX_FEISHU_CHATS = 50
DEFAULT_MAX_FEISHU_MESSAGES_PER_CHAT = 20
DEFAULT_MAX_FEISHU_DOCS = 20

FEISHU_DOMAINS = {
    "feishu": {
        "label": "飞书 (中国大陆)",
        "auth_base": "https://accounts.feishu.cn",
        "api_base": "https://open.feishu.cn",
    },
    "lark": {
        "label": "Lark (海外)",
        "auth_base": "https://accounts.larksuite.com",
        "api_base": "https://open.larksuite.com",
    },
}

FEISHU_READONLY_SCOPES = (
    "im:chat:readonly "
    "im:message:readonly "
    "im:message.group_msg:get_as_user "
    "im:message.p2p_msg:get_as_user "
    "search:message "
    "docx:document:readonly "
    "drive:drive:readonly "
    "offline_access"
)

class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        t = tag.lower()
        if t in ("script", "style", "head"):
            self._skip += 1
        elif t in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4"):
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style", "head") and self._skip > 0:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if self._skip == 0 and data:
            self._parts.append(data)

    def text(self) -> str:
        raw = "".join(self._parts)
        raw = re.sub(r"[ \t\r\f\v]+", " ", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return raw.strip()


def _html_to_text(html_str: str) -> str:
    parser = _HTMLTextExtractor()
    try:
        parser.feed(html_str or "")
        return parser.text()
    except Exception:
        return re.sub(r"<[^>]+>", " ", html_str or "").strip()


def _decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value))).strip()
    except Exception:
        return str(value).strip()


def _atomic_private_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def ensure_connector_tables(db) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS connector_items (
            id TEXT PRIMARY KEY,
            connector TEXT NOT NULL,
            item_type TEXT NOT NULL,
            thread_id TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            sender TEXT NOT NULL DEFAULT '',
            channel TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL DEFAULT '',
            occurred_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            metadata TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_connector_items_kind_time
            ON connector_items(connector, occurred_at DESC);
        """
    )


def _config_path(data_dir: Path) -> Path:
    return Path(data_dir) / "connectors" / "config.json"


def has_connector_config(data_dir: Path) -> bool:
    return _config_path(data_dir).is_file()


@contextmanager
def _connector_lock(data_dir: Path, name: str):
    # The Mac service and the offline CLI both write this directory.
    directory = _config_path(data_dir).parent
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (directory / f".{name}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def load_connectors_config(data_dir: Path) -> dict[str, Any]:
    with _connector_lock(data_dir, "config"):
        return _load_connectors_config(data_dir)


def _load_connectors_config(data_dir: Path) -> dict[str, Any]:
    path = _config_path(data_dir)
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"email": {}, "feishu": {}}
    except (OSError, ValueError) as exc:
        raise ConnectorError("无法读取连接器配置，请检查本机配置文件。") from exc
    if not isinstance(cfg, dict):
        raise ConnectorError("本机连接器配置格式有误。")
    email = cfg.setdefault("email", {})
    cfg.setdefault("feishu", {})
    if email and email.get("mode") != "composio":
        cfg["email"] = {"mode": "composio", "needs_reconnect": True}
        _atomic_private_json(path, cfg)
    return cfg


def save_connectors_config(data_dir: Path, config: dict[str, Any]) -> None:
    with _connector_lock(data_dir, "config"):
        _atomic_private_json(_config_path(data_dir), config)


def _update_connector_section(data_dir: Path, kind: str, updates: dict[str, Any]) -> dict[str, Any]:
    with _connector_lock(data_dir, "config"):
        cfg = _load_connectors_config(data_dir)
        section = cfg.setdefault(kind, {})
        section.update(updates)
        _atomic_private_json(_config_path(data_dir), cfg)
        return section


def _upsert_connector_item(
    store,
    *,
    item_id: str,
    connector: str,
    item_type: str,
    thread_id: str,
    title: str,
    sender: str,
    channel: str,
    content: str,
    occurred_at: float,
    metadata: dict[str, Any] | None = None,
) -> bool:
    ensure_connector_tables(store.db)
    now = time.time()
    # Compare the same bounded representation we persist, even for long documents.
    title, sender, channel = title[:500], sender[:240], channel[:240]
    if len(content) > MAX_ITEM_CONTENT_CHARS:
        metadata = {**(metadata or {}), "content_sha256": hashlib.sha256(content.encode()).hexdigest()}
        content = content[:MAX_ITEM_CONTENT_CHARS]
    meta_json = json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True)
    existing = store.db.execute(
        "SELECT title, sender, channel, content, occurred_at, metadata FROM connector_items WHERE id=?",
        (item_id,),
    ).fetchone()
    if (
        existing
        and existing["title"] == title
        and existing["sender"] == sender
        and existing["channel"] == channel
        and existing["content"] == content
        and abs(float(existing["occurred_at"]) - float(occurred_at)) < 1.0
        and existing["metadata"] == meta_json
    ):
        return False
    with store.write():
        store.db.execute(
            """
            INSERT INTO connector_items(id, connector, item_type, thread_id, title, sender, channel, content, occurred_at, updated_at, metadata)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                item_type=excluded.item_type,
                thread_id=excluded.thread_id,
                title=excluded.title,
                sender=excluded.sender,
                channel=excluded.channel,
                content=excluded.content,
                occurred_at=excluded.occurred_at,
                updated_at=excluded.updated_at,
                metadata=excluded.metadata
            """,
            (
                item_id,
                connector,
                item_type,
                thread_id,
                title,
                sender,
                channel,
                content,
                float(occurred_at),
                now,
                meta_json,
            ),
        )
    return True


class _EmailOAuthCallbackCoordinator:
    """One-time localhost loopback OAuth return listener for Composio email authorization.

    Mirrors Linger's ConnectorOAuth flow: Composio redirects the browser to a single-use
    loopback URL after Gmail/Outlook approval, which renders a clean confirmation page and
    immediately reconciles the connection instead of waiting on UI polling alone.
    """

    _CALLBACK_PREFIX = "/oauth/connector/"
    _CALLBACK_TTL = 15 * 60.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._server: HTTPServer | None = None
        self._token_path: str = ""
        self._expires_at: float = 0.0

    def stop(self) -> None:
        with self._lock:
            srv = self._server
            self._server = None
            self._token_path = ""
            self._expires_at = 0.0
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass

    def prepare(self, data_dir: Path, *, on_connected=None) -> str:
        self.stop()
        token_path = self._CALLBACK_PREFIX + secrets.token_hex(24)
        expires_at = time.time() + self._CALLBACK_TTL
        coordinator = self

        class _CallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                parsed = urlsplit(self.path)
                with coordinator._lock:
                    expected = coordinator._token_path
                    expired = time.time() > coordinator._expires_at
                if not expected or parsed.path != expected or expired:
                    self._respond_html(404, "授权链接已失效", "请返回 MoMo Agent 重新发起邮箱连接。")
                    return

                with coordinator._lock:
                    coordinator._token_path = ""

                self._respond_html(
                    200,
                    "授权完成",
                    "MoMo Agent 已收到邮箱授权结果，正在同步连接状态。你可以关闭此标签页并返回应用。",
                )

                def _reconcile():
                    try:
                        # Composio occasionally takes a moment to flip INITIATED -> ACTIVE after redirect.
                        for attempt in range(4):
                            try:
                                res = refresh_email_oauth(data_dir)
                                if res.get("connected"):
                                    if res.get("new_connection") and on_connected is not None:
                                        on_connected()
                                    break
                            except Exception:
                                break
                            if attempt < 3:
                                time.sleep(1.2)
                    finally:
                        coordinator.stop()

                threading.Thread(target=_reconcile, daemon=True, name="momo-email-oauth-reconcile").start()

            def _respond_html(self, status: int, title: str, message: str):
                body = (
                    "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
                    f"<title>MoMo Agent · {title}</title>"
                    "<body style='font-family:-apple-system,BlinkMacSystemFont,sans-serif;"
                    "margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
                    "background:#f5f5f7;color:#1d1d1f;'>"
                    "<main style='max-width:420px;padding:32px 28px;border-radius:16px;background:#ffffff;"
                    "box-shadow:0 4px 20px rgba(0,0,0,0.06);text-align:center;'>"
                    f"<h1 style='margin:0 0 10px;font-size:20px;font-weight:600;'>{title}</h1>"
                    f"<p style='margin:0;font-size:14px;line-height:1.6;color:#6e6e73;'>{message}</p>"
                    "</main></body></html>"
                ).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
        port = server.server_port
        with self._lock:
            self._server = server
            self._token_path = token_path
            self._expires_at = expires_at
        threading.Thread(target=server.serve_forever, daemon=True, name="momo-email-oauth-callback").start()

        def _timeout_guard():
            time.sleep(self._CALLBACK_TTL)
            with self._lock:
                if self._server is server:
                    should_stop = True
                else:
                    should_stop = False
            if should_stop:
                self.stop()

        threading.Thread(target=_timeout_guard, daemon=True, name="momo-email-oauth-ttl").start()
        return f"http://127.0.0.1:{port}{token_path}"


_EMAIL_OAUTH = _EmailOAuthCallbackCoordinator()


def start_email_oauth(data_dir: Path, payload: dict[str, Any], *, on_connected=None) -> dict[str, Any]:
    provider = payload.get("provider")
    if provider not in composio_mail.SCOPES:
        raise ConnectorError("请选择 Gmail 或 Outlook。")
    client_kind = "ios" if str(payload.get("client") or "").strip().lower() == "ios" else "mac"
    with _connector_lock(data_dir, "mail"):
        cfg = load_connectors_config(data_dir)["email"]
        if cfg.get("account_id"):
            if (
                cfg.get("authorize_url")
                and cfg.get("provider") == provider
                and cfg.get("authorize_client", "mac") == client_kind
            ):
                return {"authorize_url": cfg["authorize_url"]}
            if cfg.get("authorize_url") and not cfg.get("connected"):
                # Switching providers or client surfaces (Mac <-> iOS) while an authorization is unfinished.
                _disconnect_email_locked(data_dir, cfg)
                cfg = load_connectors_config(data_dir)["email"]
            else:
                raise ConnectorError("请先断开当前邮箱连接。")
        key = str(payload.get("api_key") or cfg.get("api_key") or os.environ.get("COMPOSIO_API_KEY") or "").strip()
        configs = dict(cfg.get("configs", {})) if key == cfg.get("api_key") else {}
        if provider not in configs:
            configs[provider] = composio_mail.create_config(key, provider)
        user_id = cfg.get("user_id") or "momo-" + secrets.token_hex(16)
        _update_connector_section(data_dir, "email", {"mode": "composio", "api_key": key,
                                  "configs": configs, "user_id": user_id})
        use_loopback = on_connected is not None and client_kind != "ios"
        callback_url = _EMAIL_OAUTH.prepare(data_dir, on_connected=on_connected) if use_loopback else None
        try:
            link = (
                composio_mail.link(key, configs[provider], user_id, callback_url=callback_url)
                if callback_url
                else composio_mail.link(key, configs[provider], user_id)
            )
        except Exception:
            if callback_url:
                _EMAIL_OAUTH.stop()
            raise
        _update_connector_section(data_dir, "email", {
            "provider": provider, "config_id": configs[provider], "account_id": link["connected_account_id"],
            "authorize_url": link["redirect_url"], "authorize_client": client_kind,
            "connected": False, "enabled": False, "last_error": None,
        })
        return {"authorize_url": link["redirect_url"]}


def update_email_key(data_dir: Path, key: str) -> None:
    cleaned = key.strip()
    if not cleaned:
        raise ComposioKeyRejectedError("请输入有效的 Composio 项目 API key。")
    with _connector_lock(data_dir, "mail"):
        cfg = load_connectors_config(data_dir)["email"]
        if cfg.get("account_id"):
            candidate = {**cfg, "api_key": cleaned}
            # A different project cannot see this connected account.
            composio_mail.status(candidate, missing_ok=False)
            _update_connector_section(data_dir, "email", {"api_key": cleaned, "last_error": None})
        else:
            composio_mail.validate_key(cleaned)
            configs = dict(cfg.get("configs", {})) if cleaned == cfg.get("api_key") else {}
            _update_connector_section(data_dir, "email", {
                "mode": "composio",
                "api_key": cleaned,
                "configs": configs,
                "last_error": None,
            })


def refresh_email_oauth(data_dir: Path) -> dict[str, Any]:
    with _connector_lock(data_dir, "mail"):
        cfg = load_connectors_config(data_dir)["email"]
        if not cfg.get("account_id"):
            return {"connected": False, "pending": False}
        if cfg.get("connected"):
            return {"connected": True, "pending": False}
        state = composio_mail.status(cfg)
        if state in ("INITIATED", "INITIALIZING", "PENDING"):
            return {"connected": False, "pending": True}
        if state != "ACTIVE":
            _disconnect_email_locked(data_dir, cfg)
            raise ConnectorError("邮箱授权已结束，请重新连接。")
        address = composio_mail.mailbox(cfg)
        if not address:
            raise ConnectorError("邮箱服务未返回账号地址，请检查授权。")
        _update_connector_section(data_dir, "email", {"connected": True, "enabled": True, "account_label": address,
                                  "authorize_url": "", "authorize_client": "", "needs_reconnect": False, "last_error": None})
        return {"connected": True, "pending": False, "new_connection": True}


def disconnect_email(data_dir: Path) -> None:
    with _connector_lock(data_dir, "mail"):
        cfg = load_connectors_config(data_dir)["email"]
        _disconnect_email_locked(data_dir, cfg)


def _disconnect_email_locked(data_dir: Path, cfg: dict[str, Any]) -> None:
    _EMAIL_OAUTH.stop()
    if cfg.get("account_id"):
        composio_mail.revoke(cfg)
    _update_connector_section(data_dir, "email", {
        "mode": "composio", "enabled": False, "connected": False, "account_id": "", "account_label": "",
        "authorize_url": "", "authorize_client": "", "last_synced": None, "last_error": None, "needs_reconnect": False,
    })


def sync_email_connector(data_dir: Path, store) -> dict[str, Any]:
    cfg = load_connectors_config(data_dir)["email"]
    if cfg.get("authorize_url"):
        refresh_email_oauth(data_dir)
        cfg = load_connectors_config(data_dir)["email"]
    if not cfg.get("connected") or not cfg.get("enabled"):
        return {"connector": "email", "skipped": True, "synced": 0}
    account = cfg["account_label"]
    channel = f"{account}/INBOX"
    since = time.time() - DEFAULT_SYNC_DAYS * 86400
    policy = load_connector_policy(data_dir)
    synced = changed = 0
    try:
        if cfg["provider"] == "gmail":
            ensure_connector_tables(store.db)
            known_ids = {row[0] for row in store.db.execute(
                """SELECT json_extract(metadata, '$.uid') FROM connector_items
                   WHERE connector='email' AND channel=? AND occurred_at>=?
                     AND json_extract(metadata, '$.provider')='gmail'""", (channel, since)
            )}
            messages = composio_mail.gmail_messages(cfg, since, DEFAULT_MAX_EMAILS, _decode_mime_header,
                                                   _html_to_text, known_ids)
        else:
            messages = composio_mail.outlook_messages(cfg, since, DEFAULT_MAX_EMAILS, _html_to_text)
        for uid, message_id, thread, subject, sender, to, body, occurred in messages:
            stable_key = (message_id or f"{account}:INBOX:{uid}").strip()
            item_id = "email:" + hashlib.sha256(stable_key.encode()).hexdigest()[:24]
            subject = subject or "(无主题邮件)"
            content = f"主题：{subject}\n发件人：{sender}\n收件人：{to}\n\n{body}".strip()[:MAX_ITEM_CONTENT_CHARS]
            is_self = parseaddr(sender)[1].casefold() == account.casefold()
            action, rule = evaluate_connector_policy(policy, {
                "connector": "email", "sender": sender, "sender_type": "user", "channel": channel,
                "title": subject, "content": content, "msg_type": "email", "is_self": is_self,
            })
            with _connector_lock(data_dir, "mail"):
                if load_connectors_config(data_dir)["email"].get("account_id") != cfg["account_id"]:
                    return {"connector": "email", "synced": synced, "changed": changed}
                if action != "drop":
                    changed += _upsert_connector_item(
                        store, item_id=item_id, connector="email", item_type="email", thread_id=thread,
                        title=subject[:500], sender=sender[:240], channel=channel, content=content, occurred_at=occurred,
                        metadata={"folder": "INBOX", "provider": cfg["provider"], "uid": uid, "to": to[:240], "account": account,
                                  "is_self": is_self, "policy_action": action, "policy_rule": rule or ""},
                    )
                    synced += 1
    except (ConnectorError, ValueError, KeyError, TypeError) as exc:
        message = str(exc) if isinstance(exc, ConnectorError) else "邮箱服务返回了无法读取的邮件。"
        with _connector_lock(data_dir, "mail"):
            if load_connectors_config(data_dir)["email"].get("account_id") == cfg["account_id"]:
                _update_connector_section(data_dir, "email", {"last_error": message})
        raise ConnectorError(message) from exc
    with _connector_lock(data_dir, "mail"):
        if load_connectors_config(data_dir)["email"].get("account_id") == cfg["account_id"]:
            _update_connector_section(data_dir, "email", {"last_synced": time.time(), "last_error": None})
    return {"connector": "email", "synced": synced, "changed": changed}


# ── Feishu Personal OAuth 2.0 Connector (Read-Only) ───────────────────────────


def _feishu_endpoints(domain: str) -> dict[str, str]:
    key = domain if domain in FEISHU_DOMAINS else "feishu"
    return FEISHU_DOMAINS[key]


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    hdrs = {"Accept": "application/json", **(headers or {})}
    raw_body = None
    if body is not None:
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
    req = Request(url, data=raw_body, headers=hdrs, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        raise ConnectorError(f"飞书接口返回 HTTP {exc.code}：{detail}") from exc
    except URLError as exc:
        raise ConnectorError(f"无法连接飞书接口：{exc.reason}") from exc


def _exchange_feishu_code(
    *,
    domain: str,
    app_id: str,
    app_secret: str,
    code: str,
    redirect_uri: str,
    http_fn=_http_json,
) -> dict[str, Any]:
    ep = _feishu_endpoints(domain)
    res = http_fn(
        f"{ep['api_base']}/open-apis/authen/v2/oauth/token",
        method="POST",
        body={
            "grant_type": "authorization_code",
            "client_id": app_id,
            "client_secret": app_secret,
            "code": code,
            "redirect_uri": redirect_uri,
        },
    )
    if res.get("code") not in (None, 0) or not res.get("access_token"):
        msg = res.get("error_description") or res.get("msg") or "OAuth token 换取失败"
        raise ConnectorError(f"飞书授权失败：{msg}")
    expires_in = int(res.get("expires_in") or 7200)
    return {
        "access_token": str(res["access_token"]),
        "refresh_token": str(res.get("refresh_token") or ""),
        "expires_at": time.time() + max(60, expires_in - 120),
        "scope": str(res.get("scope") or ""),
    }


def _refresh_feishu_token(data_dir: Path, cfg: dict[str, Any], *, http_fn=_http_json) -> str:
    access_token = str(cfg.get("access_token") or "").strip()
    expires_at = float(cfg.get("expires_at") or 0)
    if access_token and time.time() < expires_at:
        return access_token
    refresh_token = str(cfg.get("refresh_token") or "").strip()
    app_id = str(cfg.get("app_id") or "").strip()
    app_secret = str(cfg.get("app_secret") or "").strip()
    domain = str(cfg.get("domain") or "feishu").strip()
    if not (refresh_token and app_id and app_secret):
        raise ConnectorError("飞书个人授权已过期，请在设置中重新授权登录。")
    ep = _feishu_endpoints(domain)
    res = http_fn(
        f"{ep['api_base']}/open-apis/authen/v2/oauth/token",
        method="POST",
        body={
            "grant_type": "refresh_token",
            "client_id": app_id,
            "client_secret": app_secret,
            "refresh_token": refresh_token,
        },
    )
    if res.get("code") not in (None, 0) or not res.get("access_token"):
        raise ConnectorError("飞书登录态刷新失败，请在设置中重新授权登录。")
    new_token = str(res["access_token"])
    new_refresh = str(res.get("refresh_token") or refresh_token)
    expires_in = int(res.get("expires_in") or 7200)
    _update_connector_section(
        data_dir,
        "feishu",
        {
            "access_token": new_token,
            "refresh_token": new_refresh,
            "expires_at": time.time() + max(60, expires_in - 120),
            "last_error": None,
        },
    )
    return new_token


def _fetch_feishu_user_info(domain: str, access_token: str, *, http_fn=_http_json) -> dict[str, Any]:
    ep = _feishu_endpoints(domain)
    try:
        res = http_fn(
            f"{ep['api_base']}/open-apis/authen/v1/user_info",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        return {
            "user_name": str(data.get("name") or data.get("en_name") or "").strip(),
            "open_id": str(data.get("open_id") or "").strip(),
        }
    except Exception:
        return {"user_name": "", "open_id": ""}


class _FeishuOAuthCoordinator:
    """Manages a single localhost loopback OAuth callback server for Feishu personal sign-in."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._server: HTTPServer | None = None
        self._state: str = ""
        self._expires_at: float = 0.0
        self._start_lock = threading.RLock()
        self._identity = None
        self._pending = {}
        self._timer: threading.Timer | None = None

    def status(self, data_dir: Path) -> dict:
        with self._lock:
            if self._identity and self._identity[0] == data_dir and self._expires_at > time.time():
                return dict(pending=True, redirect_uri=self._pending["redirect_uri"], expires_at=self._expires_at)
            return {"pending": False}

    def stop(self, expected_state=None, *, expired=False) -> None:
        with self._start_lock:
            self._stop(expected_state, expired)

    def _stop(self, expected_state, expired) -> None:
        with self._lock:
            if expected_state is not None and expected_state != self._state:
                return
            if self._timer:
                self._timer.cancel()
            if expired and self._identity:
                _update_connector_section(self._identity[0], "feishu", {"last_error": "飞书授权已过期，请重新授权。"})
            self._identity = None
            self._pending = {}
            self._timer = None
            srv = self._server
            self._server = None
            self._state = ""
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass

    def start(self, data_dir: Path, **kwargs) -> dict[str, Any]:
        with self._start_lock:
            return self._start(data_dir, **kwargs)

    def _start(
        self,
        data_dir: Path,
        *,
        app_id: str,
        app_secret: str,
        domain: str = "feishu",
        callback_port: int = 0,
        on_connected=None,
    ) -> dict[str, Any]:
        app_id = app_id.strip()
        app_secret = app_secret.strip()
        domain = domain if domain in FEISHU_DOMAINS else "feishu"
        if not app_id or not app_secret:
            raise ConnectorError("请先填写飞书应用的 App ID 和 App Secret。")

        identity = (data_dir, app_id, app_secret, domain)
        with self._lock:
            if (self._identity == identity and time.time() < self._expires_at
                    and (not callback_port or callback_port == self._server.server_port)):
                return dict(self._pending)
        self.stop()
        state = secrets.token_urlsafe(24)
        ep = _feishu_endpoints(domain)
        existing = load_connectors_config(data_dir).get("feishu") or {}
        credentials = dict(app_id=app_id, app_secret=app_secret, domain=domain)

        def finish(updates):
            # A delayed exchange must not mutate a disconnected or newer account.
            with self._lock:
                if self._state != state or not self._identity or time.time() >= self._expires_at:
                    return False
                _update_connector_section(data_dir, "feishu", updates)
                self._identity = None
                self._timer.cancel()
            threading.Thread(target=self.stop, args=(state,), daemon=True).start()
            return True

        coordinator = self

        class _CallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                parsed = urlsplit(self.path)
                if parsed.path != "/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                qs = parse_qs(parsed.query)
                got_state = (qs.get("state") or [""])[0]
                code = (qs.get("code") or [""])[0]
                err = (qs.get("error") or [""])[0]

                with coordinator._lock:
                    active = coordinator._state == state and coordinator._identity and time.time() < coordinator._expires_at
                if not active or got_state != state or not (code or err):
                    self._html(400, "无效或过期的授权回调，请返回 MoMo Agent 重试。")
                    return
                if err:
                    finish({"last_error": "飞书授权已取消，请重新授权。"})
                    self._html(400, "飞书授权未完成，你可以关闭此页面并返回 MoMo Agent。")
                    return

                redirect_uri = f"http://127.0.0.1:{self.server.server_port}/callback"
                try:
                    tok = _exchange_feishu_code(
                        domain=domain,
                        app_id=app_id,
                        app_secret=app_secret,
                        code=code,
                        redirect_uri=redirect_uri,
                    )
                    user = _fetch_feishu_user_info(domain, tok["access_token"])
                except Exception:
                    message = "飞书授权失败，请检查应用凭证、回调地址和权限后重试。"
                    finish({"last_error": message})
                    self._html(500, message)
                    return
                if not finish({
                    **credentials, **tok,
                    "user_name": user.get("user_name") or app_id,
                    "open_id": user.get("open_id") or "",
                    "connected": True, "enabled": True, "last_error": None,
                    "updated_at": time.time(), "last_synced": None,
                }):
                    self._html(400, "此授权已失效，请返回 MoMo Agent。")
                    return
                if on_connected is not None:
                    threading.Thread(target=on_connected, daemon=True).start()
                self._html(200, "飞书个人账号已授权成功！请关闭此页面返回 MoMo Agent。")

            def _html(self, status: int, message: str):
                body = (
                    "<!doctype html><html><meta charset='utf-8'>"
                    "<body style='font-family:-apple-system,sans-serif;padding:48px;text-align:center;color:#222'>"
                    f"<h2>MoMo Agent · 飞书连接器</h2><p>{message}</p></body></html>"
                ).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        port = int(callback_port or existing.get("callback_port") or 0)
        try:
            server = HTTPServer(("127.0.0.1", port), _CallbackHandler)
        except OSError:
            if callback_port or not port:
                raise
            server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
        redirect_uri = f"http://127.0.0.1:{server.server_port}/callback"
        try:
            # Keep the working account intact until its replacement is authorized.
            updates = {} if existing.get("connected") else credentials
            _update_connector_section(data_dir, "feishu", {
                **updates, "callback_port": server.server_port, "last_error": None,
            })
        except Exception:
            server.server_close()
            raise

        query = urlencode(
            {
                "client_id": app_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": FEISHU_READONLY_SCOPES,
                "state": state,
            }
        )
        authorize_url = f"{ep['auth_base']}/oauth/authorize?{query}"
        with self._lock:
            self._server = server
            self._state = state
            self._identity = identity
            self._expires_at = time.time() + 300
            self._pending = dict(connector="feishu", authorize_url=authorize_url,
                                 redirect_uri=redirect_uri, expires_at=self._expires_at)
            self._timer = threading.Timer(300, self.stop, args=(state,), kwargs={"expired": True})
            self._timer.daemon = True
            threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True, name="momo-feishu-oauth").start()
            self._timer.start()
            return dict(self._pending)


_FEISHU_OAUTH = _FeishuOAuthCoordinator()


def start_feishu_oauth(data_dir: Path, payload: dict[str, Any], *, on_connected=None) -> dict[str, Any]:
    existing = load_connectors_config(data_dir).get("feishu") or {}
    app_id = str(payload.get("app_id") or existing.get("app_id") or "").strip()
    saved_secret = existing.get("app_secret") if app_id == existing.get("app_id") else None
    app_secret = str(payload.get("app_secret") or saved_secret or "").strip()
    domain = str(payload.get("domain") or existing.get("domain") or "feishu").strip().lower()
    callback_port = int(payload.get("callback_port") or 0)
    return _FEISHU_OAUTH.start(
        data_dir,
        app_id=app_id,
        app_secret=app_secret,
        domain=domain,
        callback_port=callback_port,
        on_connected=on_connected,
    )


def _extract_feishu_message_text(msg_type: str, raw_content: str) -> str:
    if not raw_content:
        return ""
    try:
        parsed = json.loads(raw_content)
    except ValueError:
        return raw_content.strip()
    if not isinstance(parsed, dict):
        return str(parsed).strip()
    if msg_type == "text":
        return str(parsed.get("text") or "").strip()
    if msg_type == "post":
        parts: list[str] = []
        title = str(parsed.get("title") or "").strip()
        if title:
            parts.append(title)
        for para in parsed.get("content") or []:
            if isinstance(para, list):
                line = "".join(str(el.get("text") or el.get("href") or "") for el in para if isinstance(el, dict))
                if line.strip():
                    parts.append(line.strip())
        return "\n".join(parts).strip()
    if msg_type in ("interactive", "share_chat", "share_user"):
        return json.dumps(parsed, ensure_ascii=False)[:1500]
    return f"[{msg_type}] {str(parsed.get('file_name') or parsed.get('title') or '').strip()}".strip()


def _is_feishu_bot_message(msg: dict[str, Any]) -> bool:
    """Return True for Feishu bot/app/system/interactive-card messages."""
    mtype = str(msg.get("msg_type") or "").strip().lower()
    if mtype in ("interactive", "system"):
        return True
    sender = msg.get("sender") if isinstance(msg.get("sender"), dict) else {}
    stype = str(sender.get("sender_type") or "").strip().lower()
    if stype and stype != "user":
        return True
    sid = str(sender.get("id") or "").strip().lower()
    if sid.startswith("cli_"):
        return True
    return False


def _purge_feishu_bot_items(store) -> int:
    """Remove previously cached Feishu bot/app/interactive alert messages."""
    ensure_connector_tables(store.db)
    rows = store.db.execute(
        "SELECT id, sender, metadata FROM connector_items WHERE connector='feishu' AND item_type='feishu_message'"
    ).fetchall()
    to_delete: list[str] = []
    for r in rows:
        sid = str(r["sender"] or "").strip().lower()
        try:
            meta = json.loads(r["metadata"] or "{}")
        except ValueError:
            meta = {}
        mtype = str(meta.get("msg_type") or "").strip().lower()
        stype = str(meta.get("sender_type") or "").strip().lower()
        if sid.startswith("cli_") or mtype in ("interactive", "system") or (stype and stype != "user"):
            to_delete.append(r["id"])
    if not to_delete:
        return 0
    with store.write():
        store.db.executemany("DELETE FROM connector_items WHERE id=?", [(i,) for i in to_delete])
    return len(to_delete)


def _fetch_feishu_chat_members(
    ep: dict[str, str],
    headers: dict[str, str],
    chat_id: str,
    *,
    http_fn=_http_json,
) -> dict[str, str]:
    """Fetch open_id -> display name map for a Feishu chat (works with im:chat:readonly)."""
    try:
        res = http_fn(
            f"{ep['api_base']}/open-apis/im/v1/chats/{chat_id}/members?member_id_type=open_id&page_size=100",
            headers=headers,
        )
    except ConnectorError:
        return {}
    out: dict[str, str] = {}
    for item in (res.get("data") or {}).get("items") or []:
        mid = str(item.get("member_id") or "").strip()
        name = str(item.get("name") or "").strip()
        if mid and name:
            out[mid] = name
    return out


def _backfill_feishu_self_attribution(
    store,
    owner_open_id: str,
    owner_name: str,
    member_names: dict[str, str] | None = None,
    chat_names: dict[str, str] | None = None,
) -> int:
    """Tag existing cached Feishu messages with real sender names & [我（姓名）] / [对方姓名]."""
    ensure_connector_tables(store.db)
    names = member_names or {}
    cnames = chat_names or {}
    self_label = f"我（{owner_name}）" if owner_name else "我"
    rows = store.db.execute(
        "SELECT id, thread_id, sender, channel, content, metadata FROM connector_items WHERE connector='feishu' AND item_type='feishu_message'"
    ).fetchall()
    updates: list[tuple[str, str, str, str, str]] = []
    for r in rows:
        try:
            meta = json.loads(r["metadata"] or "{}")
        except ValueError:
            meta = {}
        raw_sid = str(meta.get("sender_id") or r["sender"] or "").strip()
        is_self = bool(owner_open_id and raw_sid == owner_open_id)
        peer_name = names.get(raw_sid, "")
        new_sender = self_label if is_self else (peer_name or raw_sid)
        old_channel = str(r["channel"] or "")
        new_channel = cnames.get(str(r["thread_id"] or ""), old_channel) or old_channel
        role_tag = self_label if is_self else (peer_name or "对方")

        content = str(r["content"] or "")
        # Strip leading [old_channel] and optional [我...]/[对方]/[old_sender] to rebuild cleanly.
        body = content
        if body.startswith(f"[{old_channel}] "):
            body = body[len(old_channel) + 3:]
        elif body.startswith(f"[{new_channel}] "):
            body = body[len(new_channel) + 3:]
        for old_tag in (f"[{self_label}] ", "[我] ", "[对方] ", f"[{peer_name}] " if peer_name else ""):
            if old_tag and body.startswith(old_tag):
                body = body[len(old_tag):]
                break
        new_content = f"[{new_channel}] [{role_tag}] {body}"

        meta["sender_id"] = raw_sid
        meta["is_self"] = is_self
        if peer_name:
            meta["sender_name"] = peer_name
        meta_json = json.dumps(meta, ensure_ascii=False, sort_keys=True)
        if (
            new_sender == r["sender"]
            and new_channel == old_channel
            and new_content == content
            and meta_json == (r["metadata"] or "")
        ):
            continue
        updates.append((new_sender, new_channel, new_content, meta_json, r["id"]))
    if not updates:
        return 0
    with store.write():
        store.db.executemany(
            "UPDATE connector_items SET sender=?, channel=?, content=?, metadata=? WHERE id=?",
            updates,
        )
    return len(updates)


def sync_feishu_connector(data_dir: Path, store, *, http_fn=_http_json) -> dict[str, Any]:
    cfg = load_connectors_config(data_dir).get("feishu") or {}
    if not cfg.get("enabled") or not cfg.get("connected"):
        return {"connector": "feishu", "skipped": True, "synced": 0}
    domain = str(cfg.get("domain") or "feishu").strip()
    ep = _feishu_endpoints(domain)
    owner_open_id = str(cfg.get("open_id") or "").strip()
    owner_name = str(cfg.get("user_name") or "").strip()
    self_label = f"我（{owner_name}）" if owner_name else "我"
    ignore_bots = bool(cfg.get("ignore_bots", True))
    muted_chats = {str(x).strip().lower() for x in (cfg.get("muted_chats") or []) if str(x).strip()}
    synced = 0
    changed = 0
    purged_bots = _purge_feishu_bot_items(store) if ignore_bots else 0
    failures: set[str] = set()

    def read(resource: str, url: str, **kwargs) -> dict:
        try:
            result = http_fn(url, **kwargs)
            if result.get("code") not in (None, 0) or not isinstance(result.get("data"), dict):
                raise ConnectorError(f"飞书{resource}读取失败")
            return result
        except ConnectorError:
            failures.add(resource)
            raise

    member_names: dict[str, str] = dict(cfg.get("member_names") or {})
    p2p_chat_names: dict[str, str] = {}
    try:
        token = _refresh_feishu_token(data_dir, cfg, http_fn=http_fn)
        headers = {"Authorization": f"Bearer {token}"}

        # 1. Sync recent group chats + discovered P2P (private) chats & messages (read-only)
        start_sec = int(time.time() - DEFAULT_SYNC_DAYS * 86400)
        chat_entries: list[tuple[str, str]] = []
        chat_modes: dict[str, str] = {}
        seen_chat_ids: set[str] = set()

        def _is_muted(cid: str, cname: str) -> bool:
            if not muted_chats:
                return False
            c_low = cid.lower()
            n_low = cname.lower()
            return any(m == c_low or m == n_low or (len(m) >= 2 and m in n_low) for m in muted_chats)

        try:
            chats_res = read("群聊列表",
                f"{ep['api_base']}/open-apis/im/v1/chats?page_size={DEFAULT_MAX_FEISHU_CHATS}",
                headers=headers,
            )
            for chat in ((chats_res.get("data") or {}).get("items") or [])[:DEFAULT_MAX_FEISHU_CHATS]:
                cid = str(chat.get("chat_id") or "").strip()
                cname = str(chat.get("name") or chat.get("description") or "飞书群聊").strip()
                cmode = str(chat.get("chat_mode") or "group").strip().lower()
                if cid and cid not in seen_chat_ids:
                    seen_chat_ids.add(cid)
                    chat_modes[cid] = cmode
                    if not _is_muted(cid, cname):
                        chat_entries.append((cid, cname))
        except ConnectorError:
            pass

        # 1b. Discover private (P2P) chats via user-scoped message search + persisted known_p2p_chat_ids
        known_p2p = [str(c).strip() for c in (cfg.get("known_p2p_chat_ids") or []) if str(c).strip()]
        discovered_p2p: list[str] = []
        try:
            search_msg_ids: list[str] = []
            for query_seed in ("", "的", "好"):
                try:
                    search_res = http_fn(
                        f"{ep['api_base']}/open-apis/search/v2/message?page_size=50",
                        method="POST",
                        headers=headers,
                        body={
                            "query": query_seed,
                            "from_types": ["user"],
                            "start_time": str(start_sec),
                        },
                    )
                    found_ids = (search_res.get("data") or {}).get("items") or []
                    for mid in found_ids:
                        mid_str = str(mid).strip()
                        if mid_str and mid_str not in search_msg_ids:
                            search_msg_ids.append(mid_str)
                    if search_msg_ids:
                        break
                except ConnectorError:
                    continue
            for mid in search_msg_ids[:25]:
                try:
                    m_detail = http_fn(
                        f"{ep['api_base']}/open-apis/im/v1/messages/{mid}",
                        headers=headers,
                    )
                    m_items = (m_detail.get("data") or {}).get("items") or []
                    for m_obj in m_items:
                        if ignore_bots and _is_feishu_bot_message(m_obj):
                            continue
                        cid = str(m_obj.get("chat_id") or "").strip()
                        if cid and cid not in seen_chat_ids and cid not in discovered_p2p and not _is_muted(cid, ""):
                            discovered_p2p.append(cid)
                except ConnectorError:
                    continue
        except ConnectorError:
            pass

        merged_p2p: list[str] = []
        for cid in [*discovered_p2p, *known_p2p]:
            if cid and cid not in seen_chat_ids and cid not in merged_p2p and not _is_muted(cid, ""):
                merged_p2p.append(cid)
        merged_p2p = merged_p2p[:30]
        if merged_p2p != known_p2p:
            _update_connector_section(data_dir, "feishu", {"known_p2p_chat_ids": merged_p2p})

        for cid in merged_p2p:
            seen_chat_ids.add(cid)
            members = _fetch_feishu_chat_members(ep, headers, cid, http_fn=http_fn)
            if members:
                member_names.update(members)
                peers = [name for mid, name in members.items() if mid != owner_open_id]
                if len(members) > 2 or (owner_open_id and len(peers) > 1):
                    chat_modes[cid] = "group"
                    cname = f"飞书群聊 ({peers[0]}等{len(members)}人)" if peers else f"飞书群聊 ({cid[-6:]})"
                else:
                    chat_modes[cid] = "p2p"
                    cname = f"飞书私聊 ({peers[0]})" if peers else f"飞书私聊 ({cid[-6:]})"
            else:
                chat_modes[cid] = "p2p"
                cname = f"飞书私聊 ({cid[-6:]})"
            p2p_chat_names[cid] = cname
            chat_entries.append((cid, cname))

        for chat_id, chat_name in chat_entries:
            if _is_muted(chat_id, chat_name):
                continue
            if chat_id not in p2p_chat_names:
                members = _fetch_feishu_chat_members(ep, headers, chat_id, http_fn=http_fn)
                if members:
                    member_names.update(members)
            try:
                msg_res = read("消息",
                    f"{ep['api_base']}/open-apis/im/v1/messages?"
                    + urlencode(
                        {
                            "container_id_type": "chat",
                            "container_id": chat_id,
                            "start_time": str(start_sec),
                            "sort_type": "ByCreateTimeDesc",
                            "page_size": str(DEFAULT_MAX_FEISHU_MESSAGES_PER_CHAT),
                        }
                    ),
                    headers=headers,
                )
            except ConnectorError:
                continue
            items = (msg_res.get("data") or {}).get("items") or []
            non_self_sids = {
                str(((m.get("sender") or {}).get("id")) or "").strip()
                for m in items
                if not m.get("deleted")
                and not (ignore_bots and _is_feishu_bot_message(m))
                and str(((m.get("sender") or {}).get("id")) or "").strip() not in ("", owner_open_id)
            }
            if len(non_self_sids) >= 2 and chat_modes.get(chat_id) == "p2p":
                chat_modes[chat_id] = "group"
                if chat_name.startswith("飞书私聊 ("):
                    chat_name = chat_name.replace("飞书私聊 (", "飞书群聊 (", 1)
                    p2p_chat_names[chat_id] = chat_name
            for m in items:
                if m.get("deleted"):
                    continue
                if ignore_bots and _is_feishu_bot_message(m):
                    continue
                mid = str(m.get("message_id") or "").strip()
                if not mid:
                    continue
                mtype = str(m.get("msg_type") or "text")
                body_content = str(((m.get("body") or {}).get("content")) or "")
                text = _extract_feishu_message_text(mtype, body_content)
                if not text:
                    continue
                sender_obj = m.get("sender") if isinstance(m.get("sender"), dict) else {}
                sender_type = str(sender_obj.get("sender_type") or "user").strip().lower()
                sender_id = str(sender_obj.get("id") or sender_type or "unknown")
                is_self = bool(owner_open_id and sender_id == owner_open_id)
                peer_name = member_names.get(sender_id, "")
                sender_display = self_label if is_self else (peer_name or sender_id)
                role_tag = self_label if is_self else (peer_name or "对方")
                create_ms = float(m.get("create_time") or 0)
                occurred_at = (create_ms / 1000.0) if create_ms > 1e11 else (create_ms or time.time())
                title = f"{chat_name} · {text.splitlines()[0][:60]}"
                policy = load_connector_policy(data_dir)
                p_action, p_rule = evaluate_connector_policy(
                    policy,
                    {
                        "connector": "feishu",
                        "sender": sender_display,
                        "sender_id": sender_id,
                        "sender_type": sender_type,
                        "channel": chat_name,
                        "thread_id": chat_id,
                        "title": title,
                        "content": text,
                        "msg_type": mtype,
                        "is_self": is_self,
                    },
                )
                if p_action == "drop":
                    continue
                if _upsert_connector_item(
                    store,
                    item_id=f"feishu:msg:{mid}",
                    connector="feishu",
                    item_type="feishu_message",
                    thread_id=chat_id,
                    title=title,
                    sender=sender_display,
                    channel=chat_name,
                    content=f"[{chat_name}] [{role_tag}] {text}",
                    occurred_at=occurred_at,
                    metadata={
                        "chat_id": chat_id,
                        "chat_mode": chat_modes.get(chat_id, ""),
                        "message_id": mid,
                        "msg_type": mtype,
                        "sender_type": sender_type,
                        "sender_id": sender_id,
                        **({"sender_name": peer_name} if peer_name else {}),
                        "is_self": is_self,
                        "policy_action": p_action,
                        "policy_rule": p_rule or "",
                    },
                ):
                    changed += 1
                synced += 1

        # 2. Sync recent personal cloud docs across root and subfolders (read-only, up to depth 2)
        try:
            doc_count = 0
            seen_folders: set[str] = {""}
            queue: list[tuple[str, int, str]] = [("", 0, "飞书云文档")]
            while queue and doc_count < DEFAULT_MAX_FEISHU_DOCS:
                folder_token, depth, folder_label = queue.pop(0)
                params = {"page_size": str(DEFAULT_MAX_FEISHU_DOCS), "order_by": "EditedTime", "direction": "DESC"}
                if folder_token:
                    params["folder_token"] = folder_token
                try:
                    files_res = read("云文档列表",
                        f"{ep['api_base']}/open-apis/drive/v1/files?{urlencode(params)}",
                        headers=headers,
                    )
                except ConnectorError:
                    if depth == 0:
                        raise
                    continue
                files = (files_res.get("data") or {}).get("files") or []
                for f in files:
                    if doc_count >= DEFAULT_MAX_FEISHU_DOCS:
                        break
                    ftype = str(f.get("type") or "").lower()
                    ftoken = str(f.get("token") or "").strip()
                    fname = str(f.get("name") or "飞书文档").strip()
                    if ftype == "folder" and ftoken and depth < 2 and ftoken not in seen_folders:
                        seen_folders.add(ftoken)
                        queue.append((ftoken, depth + 1, f"{folder_label}/{fname}"))
                        continue
                    if ftype not in ("docx", "doc") or not ftoken:
                        continue
                    doc_url = str(f.get("url") or "").strip()
                    raw_text = ""
                    if ftype == "docx":
                        try:
                            doc_res = read("文档正文",
                                f"{ep['api_base']}/open-apis/docx/v1/documents/{ftoken}/raw_content",
                                headers=headers,
                            )
                            raw_text = str(((doc_res.get("data") or {}).get("content")) or "").strip()
                        except ConnectorError:
                            raw_text = ""
                    mod_ts = float(f.get("modified_time") or time.time())
                    content = f"# {fname}\n\n{raw_text}" if raw_text else f"# {fname}\n\n(飞书文档链接: {doc_url})"
                    if _upsert_connector_item(
                        store,
                        item_id=f"feishu:doc:{ftoken}",
                        connector="feishu",
                        item_type="feishu_doc",
                        thread_id=ftoken,
                        title=fname,
                        sender=str(cfg.get("user_name") or ""),
                        channel=folder_label,
                        content=content,
                        occurred_at=mod_ts,
                        metadata={"token": ftoken, "type": ftype, "url": doc_url, "folder": folder_label},
                    ):
                        changed += 1
                    synced += 1
                    doc_count += 1
        except ConnectorError:
            # Drive scope is optional if the user only granted IM scopes.
            pass

        _backfill_feishu_self_attribution(store, owner_open_id, owner_name, member_names=member_names, chat_names=p2p_chat_names)
        if failures and not synced:
            raise ConnectorError(f"飞书{'、'.join(sorted(failures))}读取失败，请检查网络和用户身份权限。")
        warning = f"飞书仅部分同步，{'、'.join(sorted(failures))}读取失败。" if failures else None
        updates: dict[str, Any] = {"last_synced": time.time(), "last_error": warning}
        if member_names != (cfg.get("member_names") or {}):
            updates["member_names"] = member_names
        _update_connector_section(data_dir, "feishu", updates)
        return {"connector": "feishu", "synced": synced, "changed": changed, "purged_bots": purged_bots,
                **({"warning": warning} if warning else {})}
    except Exception as exc:
        err_msg = str(exc)[:300]
        _update_connector_section(data_dir, "feishu", {"last_error": err_msg})
        raise ConnectorError(err_msg) from exc


# ── Unified Status, Sync, Disconnect & Query APIs ─────────────────────────────


def connectors_status(data_dir: Path, store) -> dict[str, Any]:
    ensure_connector_tables(store.db)
    cfg = load_connectors_config(data_dir)
    counts = dict(store.db.execute("SELECT connector, COUNT(*) FROM connector_items GROUP BY connector").fetchall())

    feishu_cfg = cfg.get("feishu") or {}
    email_cfg = cfg.get("email") or {}

    return {
        "connectors": {
            "feishu": {
                "kind": "feishu",
                "mode": "readonly_oauth",
                **_FEISHU_OAUTH.status(data_dir),
                "enabled": bool(feishu_cfg.get("enabled")),
                "connected": bool(feishu_cfg.get("connected")),
                "domain": str(feishu_cfg.get("domain") or "feishu"),
                "app_id": str(feishu_cfg.get("app_id") or ""),
                "has_secret": bool(feishu_cfg.get("app_secret")),
                "account_label": str(feishu_cfg.get("user_name") or ""),
                "last_synced": feishu_cfg.get("last_synced"),
                "last_error": feishu_cfg.get("last_error"),
                "item_count": int(counts.get("feishu") or 0),
            },
            "email": {
                "kind": "email",
                "mode": "composio",
                "enabled": bool(email_cfg.get("enabled")),
                "connected": bool(email_cfg.get("connected")),
                "pending": bool(email_cfg.get("authorize_url")),
                "needs_reconnect": bool(email_cfg.get("needs_reconnect")),
                "has_api_key": bool(email_cfg.get("api_key") or os.environ.get("COMPOSIO_API_KEY")),
                "provider": email_cfg.get("provider") or "gmail",
                "account_label": email_cfg.get("account_label") or "",
                "last_synced": email_cfg.get("last_synced"),
                "last_error": email_cfg.get("last_error"),
                "item_count": int(counts.get("email") or 0),
            },
        },
    }


def disconnect_connector(data_dir: Path, store, connector: str, *, clear_data: bool = False) -> dict[str, Any]:
    if connector not in CONNECTOR_KINDS:
        raise ConnectorError("未知的连接器类型")
    if connector == "feishu":
        _FEISHU_OAUTH.stop()
        _update_connector_section(
            data_dir,
            "feishu",
            {
                "enabled": False,
                "connected": False,
                "access_token": "",
                "refresh_token": "",
                "expires_at": 0,
                "last_error": None,
            },
        )
    else:
        disconnect_email(data_dir)
    removed = 0
    if clear_data:
        ensure_connector_tables(store.db)
        with store.write():
            cur = store.db.execute("DELETE FROM connector_items WHERE connector=?", (connector,))
            removed = cur.rowcount
    return {"connector": connector, "disconnected": True, "removed_items": removed}


def sync_connectors(data_dir: Path, store, connector: str = "all") -> dict[str, Any]:
    targets = list(CONNECTOR_KINDS) if connector in ("", "all") else [connector]
    results: dict[str, Any] = {}
    for target in targets:
        if target not in CONNECTOR_KINDS:
            raise ConnectorError(f"不支持的连接器：{target}")
        try:
            if target == "email":
                results["email"] = sync_email_connector(data_dir, store)
            elif target == "feishu":
                results["feishu"] = sync_feishu_connector(data_dir, store)
        except ConnectorError as exc:
            results[target] = {"connector": target, "error": str(exc)}
    return {"results": results, "status": connectors_status(data_dir, store)}


def list_connector_items(
    store,
    *,
    connector: str = "all",
    limit: int = 30,
    since: float | None = None,
) -> list[dict[str, Any]]:
    ensure_connector_tables(store.db)
    limit = max(1, min(100, int(limit)))
    clauses: list[str] = []
    params: list[Any] = []
    if connector and connector != "all":
        clauses.append("connector=?")
        params.append(connector)
    if since is not None:
        clauses.append("occurred_at>=?")
        params.append(float(since))
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = store.db.execute(
        f"SELECT id, connector, item_type, thread_id, title, sender, channel, substr(content, 1, 280) AS preview, occurred_at, updated_at "
        f"FROM connector_items {where} ORDER BY occurred_at DESC LIMIT ?",
        (*params, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def read_connector_item(store, item_id: str) -> dict[str, Any] | None:
    ensure_connector_tables(store.db)
    row = store.db.execute("SELECT * FROM connector_items WHERE id=?", (item_id,)).fetchone()
    if not row:
        return None
    out = dict(row)
    try:
        out["metadata"] = json.loads(out.get("metadata") or "{}")
    except ValueError:
        out["metadata"] = {}
    return out


_P2P_CHANNEL_RE = re.compile(r"^飞书私聊(?:\s*\(([^)]+)\))?")
_SENDER_PREFIX_RE = re.compile(r"^\[[^\]]+\]\s*")
_TRIVIAL_ACK_RE = re.compile(
    r"^(?:好|好的|好滴|好哒|行|行吧|收到|嗯|嗯嗯|哦|哦哦|明白|了解|知道了|没问题|"
    r"谢谢|多谢|感谢|辛苦|辛苦了|可以|ok|okay|k|thx|thanks|thank you|got it|roger|sure|"
    r"(?:\[[^\]]{1,8}\]\s*)+)[！!。.~～,，\s]*$",
    re.IGNORECASE,
)
_AUTOMATED_EMAIL_RE = re.compile(
    r"(?:noreply|no-reply|donotreply|mailer-daemon|notification|newsletter|"
    r"digest@|updates@|alert@|unsubscribe|退订)",
    re.IGNORECASE,
)


def _extract_feishu_clean_line(raw_preview: str, channel: str) -> str:
    clean = str(raw_preview or "").strip()
    prefix = f"[{channel}] "
    if channel and clean.startswith(prefix):
        clean = clean[len(prefix):].strip()
    return clean


def _is_trivial_closing_ack(clean_line: str) -> bool:
    body = _SENDER_PREFIX_RE.sub("", clean_line).strip()
    if not body:
        return True
    if "?" in body or "？" in body:
        return False
    return bool(_TRIVIAL_ACK_RE.fullmatch(body))


def _infer_feishu_chat_mode(msgs: list[dict[str, Any]], tid: str, non_self_sids: set[str]) -> str:
    for m in reversed(msgs):
        cmode = str(m["_meta"].get("chat_mode") or "").strip().lower()
        if cmode in ("group", "topic"):
            return "group"
        if cmode == "p2p":
            return "group" if len(non_self_sids) >= 2 else "p2p"

    channel = str(msgs[-1].get("channel") or "").strip()
    match = _P2P_CHANNEL_RE.match(channel)
    if not match:
        return "group"
    if len(non_self_sids) >= 2:
        return "group"

    ch_peer = (match.group(1) or "").strip()
    if ch_peer and tid and ch_peer != tid[-6:]:
        for m in msgs:
            if m["_meta"].get("is_self"):
                continue
            disp = str(m["_meta"].get("sender_name") or m.get("sender") or "").strip()
            if disp and not disp.startswith(("ou_", "on_")) and disp != ch_peer:
                return "group"
    return "p2p"


def recent_connector_digest(
    store,
    *,
    hours: float = 24.0,
    limit: int = 12,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Compact, thread-grouped recent Feishu & Email items for Life Pulse, Morning Briefing, and Dream.

    Scans the full lookback window across threads, detects 1v1 DMs / direct inquiries awaiting
    an owner reply (`awaiting_reply: True`), reserves slots so overnight or daytime unanswered DMs
    are never evicted by chatty group threads or cloud docs, and preserves full multi-message questions.
    """
    ensure_connector_tables(store.db)
    now_ts = time.time() if now is None else float(now)
    since = now_ts - max(1.0, hours) * 3600.0
    cap = max(1, int(limit))
    rows = store.db.execute(
        "SELECT id, connector, item_type, thread_id, title, sender, channel, "
        "substr(content, 1, 800) AS preview, occurred_at, metadata "
        "FROM connector_items WHERE occurred_at>=? AND occurred_at<=? "
        "ORDER BY occurred_at DESC LIMIT 2000",
        (since, now_ts + 300.0),
    ).fetchall()

    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for r in rows:
        it = dict(r)
        try:
            meta = json.loads(it.get("metadata") or "{}")
        except ValueError:
            meta = {}
        policy_action = str(meta.get("policy_action") or "allow").strip().lower()
        if policy_action in ("drop", "archive_only"):
            continue
        if it["connector"] == "feishu" and it["item_type"] == "feishu_message":
            sid = str(meta.get("sender_id") or it.get("sender") or "").strip().lower()
            mtype = str(meta.get("msg_type") or "").strip().lower()
            stype = str(meta.get("sender_type") or "").strip().lower()
            if sid.startswith("cli_") or mtype in ("interactive", "system") or (stype and stype != "user"):
                continue
        it["_meta"] = meta
        it["_highlighted"] = policy_action == "highlight"
        tid = str(it.get("thread_id") or "").strip()
        gkey = (str(it["connector"]), str(it["item_type"]), tid or str(it["id"]))
        grouped.setdefault(gkey, []).append(it)

    entries: list[dict[str, Any]] = []
    for gkey, msgs in grouped.items():
        msgs.sort(key=lambda m: float(m.get("occurred_at") or 0.0))
        latest = msgs[-1]
        latest_meta = latest["_meta"]
        latest_is_self = bool(latest_meta.get("is_self"))
        any_self = any(bool(m["_meta"].get("is_self")) for m in msgs)
        highlighted = any(m["_highlighted"] for m in msgs)
        tid = str(latest.get("thread_id") or "").strip()
        item_type = str(latest["item_type"])
        chat_mode = ""
        is_dm = False
        awaiting_reply = False

        if latest["connector"] == "feishu" and item_type == "feishu_message":
            non_self_sids = {
                str(m["_meta"].get("sender_id") or m.get("sender") or "").strip()
                for m in msgs
                if not m["_meta"].get("is_self") and str(m["_meta"].get("sender_id") or m.get("sender") or "").strip()
            }
            chat_mode = _infer_feishu_chat_mode(msgs, tid, non_self_sids)
            is_dm = chat_mode == "p2p"

            last_self_idx = -1
            for idx, m in enumerate(msgs):
                if m["_meta"].get("is_self"):
                    last_self_idx = idx

            if is_dm and not latest_is_self:
                trailing_msgs = msgs[last_self_idx + 1 :]
                trailing_clean = [
                    _extract_feishu_clean_line(str(m.get("preview") or ""), str(m.get("channel") or ""))
                    for m in trailing_msgs
                ]
                trailing_bodies = [_SENDER_PREFIX_RE.sub("", ln).strip() for ln in trailing_clean if ln]
                combined_trailing = " ".join(b for b in trailing_bodies if b).strip()
                if combined_trailing:
                    if not any_self:
                        awaiting_reply = not (
                            len(trailing_msgs) == 1
                            and len(combined_trailing) <= 4
                            and _is_trivial_closing_ack(combined_trailing)
                        )
                    else:
                        awaiting_reply = not _is_trivial_closing_ack(combined_trailing)

            clean_lines = [
                _extract_feishu_clean_line(str(m.get("preview") or ""), str(m.get("channel") or ""))
                for m in msgs
            ]
            clean_lines = [ln for ln in clean_lines if ln]
            if not clean_lines:
                preview = ""
            elif len(clean_lines) == 1:
                preview = clean_lines[0][: (450 if awaiting_reply else 240)]
            elif awaiting_reply:
                tail_lines = clean_lines[-6:]
                per_msg_cap = max(180, 660 // len(tail_lines))
                preview = " / ".join(ln[:per_msg_cap] for ln in tail_lines)[:680]
            else:
                tail_lines = clean_lines[-4:]
                preview = " / ".join(ln[:140] for ln in tail_lines)[:320]

            entry = {
                "_key": gkey,
                "_is_dm": is_dm,
                "_any_self": any_self,
                "id": latest["id"],
                "connector": latest["connector"],
                "type": item_type,
                "thread_id": tid,
                "channel": latest["channel"],
                "sender": latest["sender"],
                "is_self": latest_is_self,
                "highlighted": highlighted,
                "awaiting_reply": awaiting_reply,
                **(
                    {"pending_hours": round(max(0.0, now_ts - float(latest["occurred_at"])) / 3600.0, 1)}
                    if awaiting_reply
                    else {}
                ),
                "chat_mode": chat_mode,
                "title": latest["title"],
                "preview": preview,
                "occurred_at": latest["occurred_at"],
                "message_count": len(msgs),
            }
        else:
            if item_type == "email" and not latest_is_self and not any_self:
                probe = f"{latest.get('sender') or ''} {latest.get('title') or ''} {str(latest.get('preview') or '')[:300]}"
                awaiting_reply = not bool(_AUTOMATED_EMAIL_RE.search(probe))
            preview = str(latest.get("preview") or "")[: (400 if awaiting_reply else 240)]
            entry = {
                "_key": gkey,
                "_is_dm": False,
                "_any_self": any_self,
                "id": latest["id"],
                "connector": latest["connector"],
                "type": item_type,
                "thread_id": tid,
                "channel": latest["channel"],
                "sender": latest["sender"],
                "is_self": latest_is_self,
                "highlighted": highlighted,
                "awaiting_reply": awaiting_reply,
                **(
                    {"pending_hours": round(max(0.0, now_ts - float(latest["occurred_at"])) / 3600.0, 1)}
                    if awaiting_reply
                    else {}
                ),
                "title": latest["title"],
                "preview": preview,
                "occurred_at": latest["occurred_at"],
            }
        entries.append(entry)

    # 1. Always preserve highlighted VIP/priority items first.
    highlighted_items = sorted(
        (e for e in entries if e["highlighted"]),
        key=lambda e: -float(e.get("occurred_at") or 0.0),
    )
    selected: list[dict[str, Any]] = highlighted_items[:cap]
    selected_keys = {e["_key"] for e in selected}

    # 2. Reserve guaranteed slots for awaiting_reply 1v1 DMs & personal emails so busy daytime chats
    #    or cloud docs cannot evict unanswered overnight/daytime inquiries.
    if len(selected) < cap:
        awaiting_cap = min(max(2, cap // 2), cap - len(selected))
        awaiting_candidates = sorted(
            (e for e in entries if e["_key"] not in selected_keys and e["awaiting_reply"]),
            key=lambda e: (
                0 if (e["_is_dm"] and not e["_any_self"]) else (1 if e["_is_dm"] else 2),
                -float(e.get("occurred_at") or 0.0),
            ),
        )
        for e in awaiting_candidates[:awaiting_cap]:
            selected.append(e)
            selected_keys.add(e["_key"])

    # 3. Fill remaining slots by recency across all remaining threads/docs.
    if len(selected) < cap:
        remaining = sorted(
            (e for e in entries if e["_key"] not in selected_keys),
            key=lambda e: -float(e.get("occurred_at") or 0.0),
        )
        selected.extend(remaining[: cap - len(selected)])

    selected.sort(
        key=lambda e: (
            0 if e["highlighted"] else (1 if e["awaiting_reply"] else 2),
            0 if (e["awaiting_reply"] and not e["_any_self"]) else 1,
            -float(e.get("occurred_at") or 0.0),
        )
    )
    for e in selected:
        e.pop("_key", None)
        e.pop("_is_dm", None)
        e.pop("_any_self", None)
    return selected[:cap]


def list_connector_activity_in_window(
    store,
    *,
    since=None,
    until=None,
    connector: str | None = None,
    sender: str | None = None,
    limit: int = 25,
    now: float | None = None,
) -> dict[str, Any]:
    """Thread-grouped Feishu & Email activity over an arbitrary `[since, until]` window,
    with optional `connector` or `sender` filtering for autonomous Dream exploration."""
    from context_store import parse_time_bound

    ensure_connector_tables(store.db)
    now_ts = time.time() if now is None else float(now)
    since_ts = parse_time_bound(since, is_end=False)
    until_ts = parse_time_bound(until, is_end=True)
    if since_ts is None:
        since_ts = (until_ts if until_ts is not None else now_ts) - 48.0 * 3600.0
    if until_ts is None:
        until_ts = now_ts + 300.0
    cap = max(1, min(int(limit or 25), 50))
    conn_filter = str(connector or "").strip().lower()
    if conn_filter in ("", "all"):
        conn_filter = ""
    sender_filter = str(sender or "").strip().lower()

    sql = (
        "SELECT id, connector, item_type, thread_id, title, sender, channel, "
        "substr(content, 1, 900) AS preview, occurred_at, metadata "
        "FROM connector_items WHERE occurred_at>=? AND occurred_at<=?"
    )
    params: list[Any] = [since_ts, until_ts]
    if conn_filter:
        sql += " AND connector=?"
        params.append(conn_filter)
    sql += " ORDER BY occurred_at DESC LIMIT 3000"
    rows = store.db.execute(sql, params).fetchall()

    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for r in rows:
        it = dict(r)
        try:
            meta = json.loads(it.get("metadata") or "{}")
        except ValueError:
            meta = {}
        policy_action = str(meta.get("policy_action") or "allow").strip().lower()
        if policy_action in ("drop", "archive_only"):
            continue
        if it["connector"] == "feishu" and it["item_type"] == "feishu_message":
            sid = str(meta.get("sender_id") or it.get("sender") or "").strip().lower()
            mtype = str(meta.get("msg_type") or "").strip().lower()
            stype = str(meta.get("sender_type") or "").strip().lower()
            if sid.startswith("cli_") or mtype in ("interactive", "system") or (stype and stype != "user"):
                continue
        it["_meta"] = meta
        tid = str(it.get("thread_id") or "").strip()
        gkey = (str(it["connector"]), str(it["item_type"]), tid or str(it["id"]))
        grouped.setdefault(gkey, []).append(it)

    threads: list[dict[str, Any]] = []
    for _, msgs in grouped.items():
        msgs.sort(key=lambda m: float(m.get("occurred_at") or 0.0))
        participants: dict[str, int] = {}
        for m in msgs:
            s_name = str(m.get("sender") or "").strip()
            if s_name and not m["_meta"].get("is_self"):
                participants[s_name] = participants.get(s_name, 0) + 1
        if sender_filter:
            title_low = str(msgs[-1].get("title") or "").lower()
            chan_low = str(msgs[-1].get("channel") or "").lower()
            hit_sender = any(sender_filter in name.lower() for name in participants) or (
                sender_filter in title_low or sender_filter in chan_low
            )
            if not hit_sender:
                continue
        latest = msgs[-1]
        first = msgs[0]
        if latest["connector"] == "feishu" and latest["item_type"] == "feishu_message":
            clean_lines = [
                _extract_feishu_clean_line(str(m.get("preview") or ""), str(m.get("channel") or ""))
                for m in msgs[-6:]
            ]
            snippet = " | ".join(ln for ln in clean_lines if ln)[:480]
        else:
            snippet = " ".join(str(latest.get("preview") or "").split())[:480]
        threads.append({
            "connector": latest["connector"],
            "item_type": latest["item_type"],
            "channel": latest["channel"],
            "title": latest["title"],
            "thread_id": str(latest.get("thread_id") or ""),
            "latest_id": latest["id"],
            "item_ids": [m["id"] for m in msgs[-5:]],
            "message_count": len(msgs),
            "participants": [
                {"name": name, "messages": cnt}
                for name, cnt in sorted(participants.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
            ],
            "first_occurred_at": float(first["occurred_at"]),
            "occurred_at": float(latest["occurred_at"]),
            "occurred_at_local": time.strftime("%Y-%m-%d %H:%M", time.localtime(float(latest["occurred_at"]))),
            "snippet": snippet,
        })
    threads.sort(key=lambda t: (-t["occurred_at"], -t["message_count"]))
    return {
        "window": {
            "since": since_ts,
            "until": until_ts,
            "since_local": time.strftime("%Y-%m-%d %H:%M", time.localtime(since_ts)),
            "until_local": time.strftime("%Y-%m-%d %H:%M", time.localtime(until_ts)),
        },
        "total_threads": len(threads),
        "threads": threads[:cap],
    }



# ── Live Read-Only Agent Tools & Channel Muting ──────────────────────────────


_FEISHU_DOC_URL_RE = re.compile(r"/(?:docx|docs|wiki)/([A-Za-z0-9_-]{8,})")


def extract_feishu_doc_token(url_or_token: str) -> str:
    raw = str(url_or_token or "").strip()
    if not raw:
        raise ConnectorError("请提供飞书文档链接或 document_id。")
    match = _FEISHU_DOC_URL_RE.search(raw)
    if match:
        return match.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{8,}", raw):
        return raw
    raise ConnectorError(f"无法从输入中识别飞书文档 token：{raw[:80]}")


def read_feishu_doc_live(data_dir: Path, url_or_token: str, *, http_fn=_http_json) -> dict[str, Any]:
    """Read a Feishu cloud document directly in real time via personal read-only OAuth."""
    cfg = load_connectors_config(data_dir).get("feishu") or {}
    if not cfg.get("connected"):
        raise ConnectorError("飞书连接器尚未授权连接。")
    domain = str(cfg.get("domain") or "feishu").strip()
    ep = _feishu_endpoints(domain)
    token = _refresh_feishu_token(data_dir, cfg, http_fn=http_fn)
    headers = {"Authorization": f"Bearer {token}"}
    doc_token = extract_feishu_doc_token(url_or_token)

    title = ""
    try:
        meta_res = http_fn(f"{ep['api_base']}/open-apis/docx/v1/documents/{doc_token}", headers=headers)
        title = str((((meta_res.get("data") or {}).get("document")) or {}).get("title") or "").strip()
    except ConnectorError:
        title = ""

    raw_res = http_fn(
        f"{ep['api_base']}/open-apis/docx/v1/documents/{doc_token}/raw_content",
        headers=headers,
    )
    content = str(((raw_res.get("data") or {}).get("content")) or "").strip()
    return {
        "connector": "feishu",
        "document_id": doc_token,
        "title": title or doc_token,
        "content": content,
        "length": len(content),
    }


def read_feishu_thread_live(
    data_dir: Path,
    chat_id: str,
    *,
    limit: int = 30,
    include_bots: bool = False,
    http_fn=_http_json,
) -> dict[str, Any]:
    """Read recent messages in a Feishu chat thread live (chronological order, bots filtered by default)."""
    cfg = load_connectors_config(data_dir).get("feishu") or {}
    if not cfg.get("connected"):
        raise ConnectorError("飞书连接器尚未授权连接。")
    cid = str(chat_id or "").strip()
    if not cid:
        raise ConnectorError("请提供飞书会话 chat_id。")
    domain = str(cfg.get("domain") or "feishu").strip()
    ep = _feishu_endpoints(domain)
    token = _refresh_feishu_token(data_dir, cfg, http_fn=http_fn)
    headers = {"Authorization": f"Bearer {token}"}
    page_size = max(1, min(50, int(limit)))

    msg_res = http_fn(
        f"{ep['api_base']}/open-apis/im/v1/messages?"
        + urlencode(
            {
                "container_id_type": "chat",
                "container_id": cid,
                "sort_type": "ByCreateTimeDesc",
                "page_size": str(page_size),
            }
        ),
        headers=headers,
    )
    raw_items = (msg_res.get("data") or {}).get("items") or []
    owner_open_id = str(cfg.get("open_id") or "").strip()
    owner_name = str(cfg.get("user_name") or "").strip()
    member_names: dict[str, str] = dict(cfg.get("member_names") or {})
    live_members = _fetch_feishu_chat_members(ep, headers, cid, http_fn=http_fn)
    if live_members:
        member_names.update(live_members)
    messages: list[dict[str, Any]] = []
    for m in reversed(raw_items):
        if m.get("deleted"):
            continue
        if not include_bots and _is_feishu_bot_message(m):
            continue
        mtype = str(m.get("msg_type") or "text")
        text = _extract_feishu_message_text(mtype, str(((m.get("body") or {}).get("content")) or ""))
        if not text:
            continue
        sender_obj = m.get("sender") if isinstance(m.get("sender"), dict) else {}
        sid = str(sender_obj.get("id") or "")
        is_self = bool(owner_open_id and sid == owner_open_id)
        sname = (f"我（{owner_name}）" if owner_name else "我") if is_self else (member_names.get(sid) or sid)
        create_ms = float(m.get("create_time") or 0)
        occurred_at = (create_ms / 1000.0) if create_ms > 1e11 else (create_ms or time.time())
        messages.append(
            {
                "message_id": str(m.get("message_id") or ""),
                "sender_id": sid,
                "sender_name": sname,
                "sender_role": "self" if is_self else "other",
                "is_self": is_self,
                "sender_type": str(sender_obj.get("sender_type") or "user"),
                "msg_type": mtype,
                "text": text,
                "occurred_at": occurred_at,
            }
        )
    return {"connector": "feishu", "chat_id": cid, "count": len(messages), "messages": messages}


def search_feishu_live(
    data_dir: Path,
    query: str,
    *,
    limit: int = 15,
    http_fn=_http_json,
) -> dict[str, Any]:
    """Live-search Feishu human messages using user_access_token and hydrate message text."""
    cfg = load_connectors_config(data_dir).get("feishu") or {}
    if not cfg.get("connected"):
        raise ConnectorError("飞书连接器尚未授权连接。")
    q = str(query or "").strip()
    if not q:
        raise ConnectorError("请提供搜索关键词。")
    domain = str(cfg.get("domain") or "feishu").strip()
    ep = _feishu_endpoints(domain)
    token = _refresh_feishu_token(data_dir, cfg, http_fn=http_fn)
    headers = {"Authorization": f"Bearer {token}"}
    cap = max(1, min(25, int(limit)))

    search_res = http_fn(
        f"{ep['api_base']}/open-apis/search/v2/message?page_size={cap}",
        method="POST",
        headers=headers,
        body={"query": q, "from_types": ["user"]},
    )
    msg_ids = [str(mid).strip() for mid in ((search_res.get("data") or {}).get("items") or []) if str(mid).strip()][:cap]
    owner_open_id = str(cfg.get("open_id") or "").strip()
    owner_name = str(cfg.get("user_name") or "").strip()
    member_names: dict[str, str] = dict(cfg.get("member_names") or {})
    hits: list[dict[str, Any]] = []
    for mid in msg_ids:
        try:
            detail = http_fn(f"{ep['api_base']}/open-apis/im/v1/messages/{mid}", headers=headers)
            for m in (detail.get("data") or {}).get("items") or []:
                if _is_feishu_bot_message(m):
                    continue
                mtype = str(m.get("msg_type") or "text")
                text = _extract_feishu_message_text(mtype, str(((m.get("body") or {}).get("content")) or ""))
                if not text:
                    continue
                sender_obj = m.get("sender") if isinstance(m.get("sender"), dict) else {}
                sid = str(sender_obj.get("id") or "")
                is_self = bool(owner_open_id and sid == owner_open_id)
                sname = (f"我（{owner_name}）" if owner_name else "我") if is_self else (member_names.get(sid) or sid)
                create_ms = float(m.get("create_time") or 0)
                occurred_at = (create_ms / 1000.0) if create_ms > 1e11 else (create_ms or time.time())
                hits.append(
                    {
                        "message_id": mid,
                        "chat_id": str(m.get("chat_id") or ""),
                        "sender_id": sid,
                        "sender_name": sname,
                        "sender_role": "self" if is_self else "other",
                        "is_self": is_self,
                        "text": text,
                        "occurred_at": occurred_at,
                    }
                )
        except ConnectorError:
            continue
    return {"connector": "feishu", "query": q, "count": len(hits), "matches": hits}


def mute_connector_channel(
    data_dir: Path,
    store,
    connector: str,
    target: str,
    *,
    mute: bool = True,
    clear_cached: bool = True,
) -> dict[str, Any]:
    """Add or remove a chat_id / channel name in the connector's local mute list."""
    if connector not in CONNECTOR_KINDS:
        raise ConnectorError("未知的连接器类型")
    key = str(target or "").strip()
    if not key:
        raise ConnectorError("请提供要静音的会话 ID 或名称。")
    cfg = load_connectors_config(data_dir).get(connector) or {}
    existing = [str(x).strip() for x in (cfg.get("muted_chats") or []) if str(x).strip()]
    lower_map = {x.lower(): x for x in existing}
    if mute:
        lower_map[key.lower()] = key
    else:
        lower_map.pop(key.lower(), None)
    updated = list(lower_map.values())
    _update_connector_section(data_dir, connector, {"muted_chats": updated})

    removed = 0
    if mute and clear_cached and store is not None:
        ensure_connector_tables(store.db)
        with store.write():
            cur = store.db.execute(
                "DELETE FROM connector_items WHERE connector=? AND (lower(thread_id)=? OR lower(channel)=? OR lower(channel) LIKE ?)",
                (connector, key.lower(), key.lower(), f"%{key.lower()}%"),
            )
            removed = cur.rowcount
    return {
        "connector": connector,
        "target": key,
        "muted": mute,
        "muted_chats": updated,
        "removed_items": removed,
    }


# ── Agent-Managed Declarative Connector Policy Engine ────────────────────────

POLICY_ACTIONS = ("drop", "archive_only", "highlight")

DEFAULT_POLICY_RULES: list[dict[str, Any]] = [
    {
        "id": "drop-feishu-bots",
        "connector": "feishu",
        "action": "drop",
        "match": {"sender_types": ["app", "bot", "system"], "msg_types": ["interactive", "system"]},
        "reason": "默认过滤飞书机器人与应用告警卡片，保留真人沟通",
        "created_by": "default",
        "enabled": True,
    },
    {
        "id": "archive-automated-noreply-emails",
        "connector": "email",
        "action": "archive_only",
        "match": {"sender_contains": ["noreply@", "no-reply@", "donotreply@", "mailer-daemon@"]},
        "reason": "自动通知邮件保留本地检索，不进入日常态势与晨间简报",
        "created_by": "default",
        "enabled": True,
    },
]


def _policy_path(data_dir: Path) -> Path:
    return Path(data_dir) / "connectors" / "policy.json"


def load_connector_policy(data_dir: Path) -> dict[str, Any]:
    path = _policy_path(data_dir)
    if path.is_file():
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict) and isinstance(parsed.get("rules"), list):
                return parsed
        except (OSError, ValueError):
            pass
    return {"version": 1, "rules": [dict(r) for r in DEFAULT_POLICY_RULES]}


def save_connector_policy(data_dir: Path, policy: dict[str, Any]) -> None:
    with _connector_lock(data_dir, "policy"):
        _atomic_private_json(_policy_path(data_dir), policy)


def _rule_matches_item(rule: dict[str, Any], item: dict[str, Any]) -> bool:
    if not rule.get("enabled", True):
        return False
    r_conn = str(rule.get("connector") or "all").strip().lower()
    i_conn = str(item.get("connector") or "").strip().lower()
    if r_conn not in ("", "all") and r_conn != i_conn:
        return False
    match = rule.get("match") if isinstance(rule.get("match"), dict) else {}
    if not match:
        return False

    sender = f"{item.get('sender') or ''} {item.get('sender_id') or ''}".lower()
    sender_type = str(item.get("sender_type") or "").strip().lower()
    channel = f"{item.get('channel') or ''} {item.get('thread_id') or ''}".lower()
    title = str(item.get("title") or "").lower()
    content = str(item.get("content") or "").lower()
    msg_type = str(item.get("msg_type") or "").strip().lower()

    # Every specified field in `match` must match (AND across fields, OR within list values),
    # except for the built-in bot rule where sender_types/msg_types are checked cleanly.
    checked = 0
    if "is_self" in match and match["is_self"] is not None:
        checked += 1
        if bool(item.get("is_self")) != bool(match["is_self"]):
            return False

    def _any_substr(haystack: str, needles: Any) -> bool:
        if not isinstance(needles, list) or not needles:
            return False
        return any(str(n).strip().lower() in haystack for n in needles if str(n).strip())

    def _in_set(val: str, allowed: Any) -> bool:
        if not isinstance(allowed, list) or not allowed:
            return False
        return val in {str(x).strip().lower() for x in allowed if str(x).strip()}

    # Special convenience: if both sender_types and msg_types are provided on a drop-bots rule, match either.
    if match.get("sender_types") and match.get("msg_types") and len(match) == 2:
        return _in_set(sender_type, match["sender_types"]) or _in_set(msg_type, match["msg_types"])

    if match.get("sender_types"):
        checked += 1
        if not _in_set(sender_type, match["sender_types"]):
            return False
    if match.get("msg_types"):
        checked += 1
        if not _in_set(msg_type, match["msg_types"]):
            return False
    if match.get("sender_contains"):
        checked += 1
        if not _any_substr(sender, match["sender_contains"]):
            return False
    if match.get("channel_contains"):
        checked += 1
        if not _any_substr(channel, match["channel_contains"]):
            return False
    if match.get("title_contains"):
        checked += 1
        if not _any_substr(title, match["title_contains"]):
            return False
    if match.get("content_contains"):
        checked += 1
        if not _any_substr(content, match["content_contains"]):
            return False
    return checked > 0


def evaluate_connector_policy(policy: dict[str, Any], item: dict[str, Any]) -> tuple[str, str | None]:
    """Evaluate declarative rules in priority order: highlight > drop > archive_only > allow."""
    rules = policy.get("rules") if isinstance(policy, dict) else []
    if not isinstance(rules, list):
        return "allow", None
    matched_by_action: dict[str, str] = {}
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        action = str(rule.get("action") or "").strip().lower()
        if action not in POLICY_ACTIONS:
            continue
        if _rule_matches_item(rule, item):
            matched_by_action.setdefault(action, str(rule.get("id") or ""))
    for priority in ("highlight", "drop", "archive_only"):
        if priority in matched_by_action:
            return priority, matched_by_action[priority]
    return "allow", None


def upsert_connector_policy_rule(
    data_dir: Path,
    store,
    rule: dict[str, Any],
    *,
    apply_retroactively: bool = True,
) -> dict[str, Any]:
    """Create or update a connector policy rule and optionally apply it to cached items."""
    if not isinstance(rule, dict):
        raise ConnectorError("规则必须是 JSON 对象。")
    action = str(rule.get("action") or "").strip().lower()
    if action not in POLICY_ACTIONS:
        raise ConnectorError(f"不支持的策略动作 `{action}`，可选：drop / archive_only / highlight")
    match = rule.get("match")
    if not isinstance(match, dict) or not match:
        raise ConnectorError("规则必须包含非空的 `match` 匹配条件。")
    connector = str(rule.get("connector") or "all").strip().lower()
    if connector not in ("all", *CONNECTOR_KINDS):
        raise ConnectorError(f"不支持的连接器 `{connector}`")
    rule_id = str(rule.get("id") or "").strip()
    if not rule_id:
        rule_id = f"{action}-{connector}-{secrets.token_hex(3)}"
    clean_rule = {
        "id": rule_id,
        "connector": connector,
        "action": action,
        "match": match,
        "reason": str(rule.get("reason") or "").strip(),
        "created_by": str(rule.get("created_by") or "agent").strip(),
        "enabled": bool(rule.get("enabled", True)),
        "updated_at": time.time(),
    }
    policy = load_connector_policy(data_dir)
    rules = [r for r in (policy.get("rules") or []) if isinstance(r, dict) and r.get("id") != rule_id]
    rules.append(clean_rule)
    policy["version"] = 1
    policy["rules"] = rules
    save_connector_policy(data_dir, policy)

    affected = 0
    if apply_retroactively and store is not None:
        affected = _apply_policy_retroactively(store, policy)
    return {"rule": clean_rule, "affected_cached_items": affected, "total_rules": len(rules)}


def delete_connector_policy_rule(data_dir: Path, store, rule_id: str) -> dict[str, Any]:
    rid = str(rule_id or "").strip()
    if not rid:
        raise ConnectorError("请提供要删除的规则 id。")
    policy = load_connector_policy(data_dir)
    before = len(policy.get("rules") or [])
    policy["rules"] = [r for r in (policy.get("rules") or []) if isinstance(r, dict) and r.get("id") != rid]
    removed = before - len(policy["rules"])
    save_connector_policy(data_dir, policy)
    if removed and store is not None:
        _apply_policy_retroactively(store, policy)
    return {"deleted": bool(removed), "rule_id": rid, "total_rules": len(policy["rules"])}


def _apply_policy_retroactively(store, policy: dict[str, Any]) -> int:
    ensure_connector_tables(store.db)
    rows = store.db.execute(
        "SELECT id, connector, item_type, thread_id, title, sender, channel, content, metadata FROM connector_items"
    ).fetchall()
    to_delete: list[str] = []
    to_update: list[tuple[str, str]] = []
    for r in rows:
        try:
            meta = json.loads(r["metadata"] or "{}")
        except ValueError:
            meta = {}
        item_ctx = {
            "connector": r["connector"],
            "sender": r["sender"],
            "sender_id": meta.get("sender_id") or "",
            "sender_type": meta.get("sender_type") or "user",
            "channel": r["channel"],
            "thread_id": r["thread_id"],
            "title": r["title"],
            "content": r["content"],
            "msg_type": meta.get("msg_type") or r["item_type"],
            "is_self": bool(meta.get("is_self")),
        }
        p_action, p_rule = evaluate_connector_policy(policy, item_ctx)
        if p_action == "drop":
            to_delete.append(r["id"])
        elif meta.get("policy_action") != p_action or meta.get("policy_rule") != (p_rule or ""):
            meta["policy_action"] = p_action
            meta["policy_rule"] = p_rule or ""
            to_update.append((json.dumps(meta, ensure_ascii=False, sort_keys=True), r["id"]))
    if to_delete or to_update:
        with store.write():
            if to_delete:
                store.db.executemany("DELETE FROM connector_items WHERE id=?", [(i,) for i in to_delete])
            if to_update:
                store.db.executemany("UPDATE connector_items SET metadata=? WHERE id=?", to_update)
    return len(to_delete) + len(to_update)


def connector_policy_stats(data_dir: Path, store, *, days: int = 7, limit: int = 12) -> dict[str, Any]:
    """Summarize top senders and channels over the last N days for noise auditing & policy proposals."""
    ensure_connector_tables(store.db)
    since = time.time() - max(1, min(30, int(days))) * 86400.0
    top_senders = [
        dict(r)
        for r in store.db.execute(
            "SELECT connector, sender, COUNT(*) AS count, MAX(occurred_at) AS latest_at "
            "FROM connector_items WHERE occurred_at>=? GROUP BY connector, sender ORDER BY count DESC LIMIT ?",
            (since, limit),
        ).fetchall()
    ]
    top_channels = [
        dict(r)
        for r in store.db.execute(
            "SELECT connector, channel, thread_id, COUNT(*) AS count, MAX(occurred_at) AS latest_at "
            "FROM connector_items WHERE occurred_at>=? GROUP BY connector, thread_id ORDER BY count DESC LIMIT ?",
            (since, limit),
        ).fetchall()
    ]
    policy = load_connector_policy(data_dir)
    return {
        "days": days,
        "rule_count": len(policy.get("rules") or []),
        "top_senders": top_senders,
        "top_channels": top_channels,
    }
