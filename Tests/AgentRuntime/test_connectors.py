"""Unit tests for read-only Feishu personal OAuth & Composio email connectors."""
from __future__ import annotations

from email.message import EmailMessage
import base64
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
for rel in ("Apps/MacApp/Context", "Apps/MacApp/Runtime"):
    p = str(ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)

import composio_mail
import connectors
from context_server import ContextService
from context_store import ContextStore
from memory_search import MemorySearch


class ConnectorsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "Agent"
        (self.data / "context").mkdir(parents=True)
        (self.data / "hermes/memories").mkdir(parents=True)
        self.store = ContextStore(self.data / "context")

    def tearDown(self) -> None:
        connectors._FEISHU_OAUTH.stop()
        connectors._EMAIL_OAUTH.stop()
        self.store.close()
        self.tmp.cleanup()

    def test_gmail_readonly_sync_decodes_chinese_and_indexes_into_memory_search(self):
        msg = EmailMessage()
        msg["Subject"] = "季度复盘会议纪要 - 浦东办公室"
        msg["From"] = "Alice <alice@example.com>"
        msg["To"] = "owner@example.com"
        msg["Message-ID"] = "<msg-q4-review@example.com>"
        msg["Date"] = "Thu, 19 Nov 2026 09:30:00 +0800"
        msg.set_content("请在下周五前确认预算方案，关键代号：ALPHA-QUARTZ-77。")

        msg_html = EmailMessage()
        msg_html["Subject"] = "航班确认单"
        msg_html["From"] = "Airline <notify@airline.example>"
        msg_html["Message-ID"] = "<msg-flight@example.com>"
        msg_html.add_alternative("<html><body><p>航班号 MU5101 已出票</p></body></html>", subtype="html")

        cfg = {"mode": "composio", "provider": "gmail", "user_id": "owner", "account_id": "account",
               "api_key": "test-project-key", "account_label": "owner@example.com", "enabled": True, "connected": True}
        connectors.save_connectors_config(self.data, {"email": cfg, "feishu": {}})
        messages = {"101": msg, "102": msg_html}

        fetched = []
        internal_date = str(int(time.time() * 1000))

        def proxy(key, path, *, method, body):
            self.assertEqual(body["method"], "GET")
            self.assertEqual(path, "/tools/execute/proxy")
            message_id = body["endpoint"].rsplit("/", 1)[1]
            if message_id == "messages":
                return {"status": 200, "data": {"messages": [{"id": i} for i in messages]}}
            self.assertEqual(body["parameters"][0]["value"], "full")
            fetched.append(message_id)
            msg = messages[message_id]
            part = msg.get_body()
            raw = base64.urlsafe_b64encode(part.get_payload(decode=True)).decode()
            payload = {"headers": [{"name": k, "value": str(v)} for k, v in msg.items()],
                       "parts": [{"mimeType": part.get_content_type(), "body": {"data": raw}},
                                 {"filename": "attachment.txt", "mimeType": "text/plain", "body": {"attachmentId": "id"}}]}
            return {"status": 200, "data": {"internalDate": internal_date, "payload": payload, "threadId": message_id}}

        with patch.object(composio_mail, "request", side_effect=proxy):
            res = connectors.sync_email_connector(self.data, self.store)
            self.assertEqual(res["synced"], 2)
            self.assertEqual(res["changed"], 2)
            self.assertEqual(connectors.sync_email_connector(self.data, self.store)["changed"], 0)
        status = connectors.connectors_status(self.data, self.store)
        self.assertEqual(fetched, ["101", "102"])
        self.assertNotIn("test-project-key", json.dumps(status))
        self.assertEqual(status["connectors"]["email"]["item_count"], 2)

        # Indexed into unified memory_search and readable via read_evidence
        searcher = MemorySearch(self.data)
        found = searcher.search("ALPHA-QUARTZ-77", kind="connector")
        self.assertEqual(len(found["matches"]), 1)
        hit = found["matches"][0]
        self.assertEqual(hit["connector"], "email")
        evidence = searcher.read(hit["id"], hit["revision"])
        self.assertIn("浦东办公室", evidence["text"])
        self.assertIn("ALPHA-QUARTZ-77", evidence["text"])

        # HTML-only email stripped cleanly
        found_flight = searcher.search("MU5101", kind="connector")
        self.assertEqual(len(found_flight["matches"]), 1)

    def test_upgrade_removes_legacy_password_and_keeps_existing_items(self):
        connectors.save_connectors_config(self.data, {
            "email": {"connected": True, "password": "old-value"}, "feishu": {"domain": "lark"}})
        connectors._upsert_connector_item(self.store, item_id="email:historical", connector="email",
            item_type="email", thread_id="1", title="旧邮件", sender="", channel="", content="旧邮件", occurred_at=1)
        status = connectors.connectors_status(self.data, self.store)["connectors"]
        self.assertFalse(status["email"]["connected"])
        self.assertTrue(status["email"]["needs_reconnect"])
        self.assertEqual(status["email"]["item_count"], 1)
        self.assertNotIn("old-value", connectors._config_path(self.data).read_text())
        self.assertEqual(status["feishu"]["domain"], "lark")

    def test_outlook_connect_resume_import_and_revoke(self):
        responses = []
        def request(key, path, *, method="GET", body=None, missing_ok=False):
            self.assertEqual(key, "project-key")
            responses.append((method, path))
            if path == "/auth_configs":
                self.assertEqual(body["auth_config"]["credentials"]["scopes"], "offline_access,User.Read,Mail.Read")
                return {"auth_config": {"id": "ac_test"}}
            if path == "/connected_accounts/link":
                self.user_id = body["user_id"]
                return {"connected_account_id": "ca_test", "redirect_url": "https://connect.composio.dev/test"}
            if path == "/connected_accounts/ca_test":
                if method == "DELETE":
                    return {}
                return {"status": self.remote_state, "user_id": self.user_id, "toolkit": {"slug": "outlook"},
                        "auth_config": {"id": "ac_test"}}
            self.assertEqual(path, "/tools/execute/proxy")
            self.assertEqual(body["method"], "GET")
            if body["endpoint"] == "/v1.0/me":
                return {"status": 200, "data": {"mail": "me@example.com"}}
            self.assertEqual(body["endpoint"], "/v1.0/me/mailFolders/inbox/messages")
            return {"status": 200, "data": {"value": [{"id": "msg", "internetMessageId": "<msg@example.com>",
                "conversationId": "thread", "subject": "预算", "receivedDateTime": "2026-11-22T15:03:11Z",
                "from": {"emailAddress": {"address": "me@example.com"}},
                "body": {"contentType": "html", "content": "<p>Q4 预算</p>"}}]}}

        with patch.object(composio_mail, "request", side_effect=request):
            args = {"provider": "outlook", "api_key": "project-key"}
            link = connectors.start_email_oauth(self.data, args)
            self.assertEqual(connectors.start_email_oauth(self.data, args), link)
            self.assertEqual(responses.count(("POST", "/connected_accounts/link")), 1)
            self.remote_state = "INITIATED"
            self.assertTrue(connectors.refresh_email_oauth(self.data)["pending"])
            self.remote_state = "ACTIVE"
            self.assertTrue(connectors.refresh_email_oauth(self.data)["connected"])
            self.assertEqual(connectors.sync_email_connector(self.data, self.store)["changed"], 1)
            connectors.disconnect_connector(self.data, self.store, "email")
            self.assertIn(("DELETE", "/connected_accounts/ca_test"), responses)
            state = connectors.connectors_status(self.data, self.store)["connectors"]["email"]
            self.assertFalse(state["connected"])
            self.assertEqual(state["item_count"], 1)

    def test_http_pending_denial_retry_and_failed_disconnect(self):
        (self.data / "api-key").write_text("test-local-key")
        service = ContextService(self.data, {"data_url": "http://127.0.0.1:0", "workspace_id": "test"})
        service.threads[0].start()
        self.addCleanup(service.close)
        base = f"http://127.0.0.1:{service.server.server_port}/v1/connectors"

        def call(path="", payload=None):
            req = Request(base + path, data=None if payload is None else json.dumps(payload).encode(),
                          headers={"Authorization": "Bearer test-local-key", "Content-Type": "application/json"})
            with urlopen(req) as response:
                return json.load(response)

        args = {"provider": "gmail", "api_key": "test-project"}
        with patch.object(composio_mail, "create_config", return_value="config"), patch.object(
            composio_mail, "link", return_value={"redirect_url": "https://connect.composio.dev/test",
                                                "connected_account_id": "account"}):
            call("/email/oauth/start", args)
            self.assertTrue(call()["connectors"]["email"]["pending"])
            with patch.object(composio_mail, "status", return_value="FAILED"), patch.object(composio_mail, "revoke"):
                with self.assertRaises(HTTPError) as denied:
                    call("/email/oauth/check", {})
                self.assertEqual(denied.exception.code, 400)
                denied.exception.close()
            self.assertFalse(call()["connectors"]["email"]["pending"])
            call("/email/oauth/start", args)
            with patch.object(composio_mail, "revoke", side_effect=connectors.ConnectorError("服务暂不可用")):
                with self.assertRaises(HTTPError) as unavailable:
                    call("/disconnect", {"connector": "email"})
                unavailable.exception.close()
                self.assertTrue(call()["connectors"]["email"]["pending"])
            with self.assertRaises(HTTPError) as removed:
                call("/email/configure", {})
            self.assertEqual(removed.exception.code, 404)
            removed.exception.close()

    def test_linger_style_pre_auth_key_validation_provider_switch_and_loopback_callback(self):
        (self.data / "api-key").write_text("test-local-key")
        service = ContextService(self.data, {"data_url": "http://127.0.0.1:0", "workspace_id": "test"})
        service.threads[0].start()
        self.addCleanup(service.close)
        base = f"http://127.0.0.1:{service.server.server_port}/v1/connectors"

        def call(path="", payload=None):
            req = Request(base + path, data=None if payload is None else json.dumps(payload).encode(),
                          headers={"Authorization": "Bearer test-local-key", "Content-Type": "application/json"})
            with urlopen(req) as response:
                return json.load(response)

        # 1. Invalid key before auth returns structured composio_key_rejected error code
        with patch.object(composio_mail, "request", side_effect=composio_mail.ComposioKeyRejectedError("bad key")):
            with self.assertRaises(HTTPError) as rejected:
                call("/email/key", {"api_key": "bad-key"})
            self.assertEqual(rejected.exception.code, 400)
            body = json.loads(rejected.exception.read().decode())
            rejected.exception.close()
            self.assertEqual(body["error"]["code"], "composio_key_rejected")

        # 2. Valid key validates via GET /auth_configs?limit=1 and persists before OAuth
        seen_paths = []
        captured_callbacks = []

        def fake_request(key, path, *, method="GET", body=None, missing_ok=False):
            seen_paths.append((method, path))
            if path == "/auth_configs?limit=1":
                return {"items": []}
            if path == "/auth_configs":
                return {"auth_config": {"id": f"ac_{body['toolkit']['slug']}"}}
            if path == "/connected_accounts/link":
                captured_callbacks.append(body.get("callback_url"))
                return {
                    "connected_account_id": f"ca_{len(captured_callbacks)}",
                    "redirect_url": f"https://connect.composio.dev/s/{len(captured_callbacks)}",
                }
            if path.startswith("/connected_accounts/ca_"):
                if method == "DELETE":
                    return {}
                return {
                    "status": "ACTIVE",
                    "user_id": connectors.load_connectors_config(self.data)["email"]["user_id"],
                    "toolkit": {"slug": "outlook"},
                    "auth_config": {"id": "ac_outlook"},
                }
            if path == "/tools/execute/proxy":
                return {"status": 200, "data": {"mail": "owner@outlook.com"}}
            raise AssertionError(f"Unexpected Composio path: {method} {path}")

        with patch.object(composio_mail, "request", side_effect=fake_request), patch.object(
            service, "trigger_connector_sync"
        ) as sync_spy:
            call("/email/key", {"api_key": "valid-project-key"})
            self.assertIn(("GET", "/auth_configs?limit=1"), seen_paths)
            self.assertTrue(call()["connectors"]["email"]["has_api_key"])

            # 3. Start Gmail OAuth (creates loopback callback), then switch directly to Outlook while pending
            call("/email/oauth/start", {"provider": "gmail"})
            self.assertTrue(call()["connectors"]["email"]["pending"])
            self.assertEqual(call()["connectors"]["email"]["provider"], "gmail")
            self.assertTrue(captured_callbacks[-1] and captured_callbacks[-1].startswith("http://127.0.0.1:"))

            # 3b. iOS client requesting Gmail OAuth omits Mac-only 127.0.0.1 callback_url
            call("/email/oauth/start", {"provider": "gmail", "client": "ios"})
            self.assertIsNone(captured_callbacks[-1])
            self.assertIn(("DELETE", "/connected_accounts/ca_1"), seen_paths)

            # 3c. Switching back to Outlook on Mac recreates loopback callback
            call("/email/oauth/start", {"provider": "outlook"})
            self.assertEqual(call()["connectors"]["email"]["provider"], "outlook")
            self.assertIn(("DELETE", "/connected_accounts/ca_2"), seen_paths)

            # 4. Hitting loopback callback URL renders completion page & auto-reconciles Outlook!
            cb = captured_callbacks[-1]
            self.assertTrue(cb and cb.startswith("http://127.0.0.1:"))
            with urlopen(cb) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("授权完成", resp.read().decode("utf-8"))

            deadline = time.time() + 3.0
            while time.time() < deadline:
                st = call()["connectors"]["email"]
                if st["connected"]:
                    break
                time.sleep(0.05)
            st = call()["connectors"]["email"]
            self.assertTrue(st["connected"])
            self.assertFalse(st["pending"])
            self.assertEqual(st["account_label"], "owner@outlook.com")
            sync_spy.assert_called_with("email")

    def test_feishu_authorization_during_periodic_sync_gets_one_followup(self):
        import threading
        import secrets
        (self.data / "api-key").write_text(secrets.token_hex(32))
        service = ContextService(self.data, {"data_url": "http://127.0.0.1:0", "workspace_id": "test"})
        entered, release, done = threading.Event(), threading.Event(), threading.Event()
        calls = []

        def sync(data, store, connector):
            calls.append(connector)
            if connector == "all":
                entered.set()
                release.wait(5)
            else:
                done.set()

        with patch("context_server.sync_connectors", side_effect=sync):
            try:
                worker = next(t for t in service.threads if t.name == "momo-connector-sync")
                worker.start()
                service.trigger_connector_sync("all")
                self.assertTrue(entered.wait(3))
                service.trigger_connector_sync("feishu")
                service.trigger_connector_sync("feishu")
                release.set()
                self.assertTrue(done.wait(3))
            finally:
                release.set()
                service.close()
        self.assertFalse(worker.is_alive())
        self.assertEqual(calls, ["all", "feishu"])

    def test_feishu_repeated_start_pending_cli_and_callback_sync_once(self):
        import argparse
        import threading
        import momo_cli
        (self.data / "api-key").write_text("test-local-key")
        service = ContextService(self.data, {"data_url": "http://127.0.0.1:0", "workspace_id": "test"})
        service.threads[0].start()
        self.addCleanup(service.close)
        base = f"http://127.0.0.1:{service.server.server_port}"
        (self.data / "connection.json").write_text(json.dumps({"data_url": base}))
        args = argparse.Namespace(item_id="", items=False, action="status")
        def status():
            return momo_cli._cmd_connectors(self.data, args)["connectors"]["feishu"]

        def start():
            req = Request(base + "/v1/connectors/feishu/oauth/start",
                          data=json.dumps(dict(app_id="cli_local", app_secret="test-only")).encode(),
                          headers={"Authorization": "Bearer test-local-key", "Content-Type": "application/json"})
            with urlopen(req, timeout=3) as response:
                return json.load(response)

        first = start()
        self.assertEqual(first, start())
        state = parse_qs(urlsplit(first["authorize_url"]).query)["state"][0]
        info = status()
        self.assertTrue(info["pending"])
        self.assertNotIn(state, str(info))
        self.assertNotIn("test-only", str(info))
        self.assertEqual(info["redirect_uri"], first["redirect_uri"])
        with self.assertRaises(HTTPError):
            urlopen(first["redirect_uri"] + "?state=unrelated&error=denied", timeout=3)
        self.assertTrue(status()["pending"])
        approved = threading.Event()
        with patch.object(connectors, "_exchange_feishu_code", return_value={"access_token": "local"}) as exchange, \
             patch.object(connectors, "_fetch_feishu_user_info", return_value={"user_name": "Test"}), \
             patch.object(service, "trigger_connector_sync", side_effect=lambda _: approved.set()) as sync:
            with urlopen(first["redirect_uri"] + "?code=test&state=" + state, timeout=3) as response:
                self.assertEqual(response.status, 200)
            self.assertTrue(approved.wait(2))
            exchange.assert_called_once()
            sync.assert_called_once_with("feishu")
        self.assertTrue(status()["connected"])
        self.assertFalse(status()["pending"])
        self.assertIsNone(status()["last_synced"])

    def test_feishu_expiry_reuses_port_and_old_state_cannot_close_new_request(self):
        args = dict(app_id="cli_local", app_secret="test-only")
        first = connectors.start_feishu_oauth(self.data, args)
        old = parse_qs(urlsplit(first["authorize_url"]).query)["state"][0]
        connectors._FEISHU_OAUTH.stop(old, expired=True)
        info = connectors.connectors_status(self.data, self.store)["connectors"]["feishu"]
        self.assertFalse(info["pending"])
        self.assertIn("过期", info["last_error"])
        new = connectors.start_feishu_oauth(self.data, {})
        self.assertEqual(new["redirect_uri"], first["redirect_uri"])
        state = parse_qs(urlsplit(new["authorize_url"]).query)["state"][0]
        self.assertNotEqual(old, state)
        connectors._FEISHU_OAUTH.stop(old, expired=True)
        with self.assertRaises(HTTPError):
            urlopen(new["redirect_uri"] + "?error=denied&state=" + state, timeout=3)
        info = connectors.connectors_status(self.data, self.store)["connectors"]["feishu"]
        self.assertFalse(info["pending"])
        self.assertFalse(info["connected"])
        self.assertIn("取消", info["last_error"])

    def test_feishu_failed_reauthorization_preserves_working_account(self):
        connectors.save_connectors_config(self.data, {"feishu": dict(app_id="old", app_secret="old-test",
            connected=True, enabled=True, access_token="old-access")})
        with self.assertRaises(connectors.ConnectorError):
            connectors.start_feishu_oauth(self.data, {"app_id": "replacement"})
        started = connectors.start_feishu_oauth(self.data, dict(app_id="replacement", app_secret="new-test"))
        state = parse_qs(urlsplit(started["authorize_url"]).query)["state"][0]
        with patch.object(connectors, "_exchange_feishu_code", side_effect=ValueError("internal-detail")):
            with self.assertRaises(HTTPError) as exc:
                urlopen(started["redirect_uri"] + "?code=test&state=" + state, timeout=3)
            self.assertNotIn(b"internal-detail", exc.exception.read())
        info = connectors.load_connectors_config(self.data)["feishu"]
        self.assertEqual(info["app_id"], "old")
        self.assertEqual(info["access_token"], "old-access")
        self.assertNotIn("internal-detail", info["last_error"])

    def test_feishu_http_200_permission_denial_is_not_a_successful_sync(self):
        connectors.save_connectors_config(self.data, {"feishu": dict(enabled=True, connected=True,
            access_token="local", expires_at=time.time()+3600, last_synced=123)})
        with self.assertRaises(connectors.ConnectorError):
            connectors.sync_feishu_connector(self.data, self.store, http_fn=lambda *a, **kw: {"code": 99991672})
        info = connectors.connectors_status(self.data, self.store)["connectors"]["feishu"]
        self.assertEqual(info["last_synced"], 123)
        self.assertIn("群聊", info["last_error"])
        self.assertIn("云文档", info["last_error"])

    def test_feishu_oauth_start_token_refresh_and_sync_chats_plus_docs(self):
        started = connectors.start_feishu_oauth(
            self.data,
            {"app_id": "cli_test_app", "app_secret": "sec_test_secret", "domain": "feishu"},
        )
        parsed = urlsplit(started["authorize_url"])
        self.assertEqual(parsed.hostname, "accounts.feishu.cn")
        qs = parse_qs(parsed.query)
        self.assertEqual(qs["client_id"], ["cli_test_app"])
        self.assertIn("im:message:readonly", qs["scope"][0])
        self.assertIn("im:message.group_msg:get_as_user", qs["scope"][0])
        self.assertIn("im:message.p2p_msg:get_as_user", qs["scope"][0])
        self.assertIn("search:message", qs["scope"][0])
        self.assertIn("docx:document:readonly", qs["scope"][0])
        connectors._FEISHU_OAUTH.stop()

        # Simulate connected Feishu account with expired access token requiring refresh
        connectors.save_connectors_config(
            self.data,
            {
                "email": {},
                "feishu": {
                    "domain": "feishu",
                    "app_id": "cli_test_app",
                    "app_secret": "sec_test_secret",
                    "access_token": "expired_tok",
                    "refresh_token": "ref_tok_1",
                    "expires_at": time.time() - 60,
                    "user_name": "测试主人",
                    "enabled": True,
                    "connected": True,
                },
            },
        )

        stamp = int(time.time())
        doc_body = "核心里程碑：飞书个人只读同步上线。" + "正文" * 9000
        msg_body = "下周二发布 MoMo Connectors 首期"

        def fake_http(url, *, method="GET", headers=None, body=None, timeout=20.0):
            if url.endswith("/open-apis/authen/v2/oauth/token"):
                self.assertEqual(body["grant_type"], "refresh_token")
                return {"code": 0, "access_token": "fresh_tok_2", "refresh_token": "ref_tok_2", "expires_in": 7200}
            self.assertEqual(headers["Authorization"], "Bearer fresh_tok_2")
            if "/members?" in url:
                return {"code": 0, "data": {"items": [{"member_id": "ou_pm", "name": "小王"}]}}
            if "/open-apis/im/v1/chats" in url:
                return {"code": 0, "data": {"items": [{"chat_id": "oc_1", "name": "产品核心群"}]}}
            if "/open-apis/search/v2/message" in url:
                return {"code": 0, "data": {"items": ["om_p2p_1"]}}
            if url.endswith("/open-apis/im/v1/messages/om_p2p_1"):
                return {"code": 0, "data": {"items": [{"message_id": "om_p2p_1", "chat_id": "oc_p2p_9"}]}}
            if "/open-apis/im/v1/messages" in url:
                if "container_id=oc_p2p_9" in url:
                    return {
                        "code": 0,
                        "data": {
                            "items": [
                                {
                                    "message_id": "om_p2p_1",
                                    "msg_type": "text",
                                    "create_time": str(stamp * 1000),
                                    "sender": {"id": "ou_boss"},
                                    "body": {"content": json.dumps({"text": "私聊同步验证：明天下午三点单聊对齐"})},
                                }
                            ]
                        },
                    }
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "message_id": "om_100",
                                "msg_type": "text",
                                "create_time": str(stamp * 1000),
                                "sender": {"id": "ou_pm"},
                                "body": {"content": json.dumps({"text": msg_body})},
                            }
                        ]
                    },
                }
            if "/open-apis/drive/v1/files" in url:
                if "folder_token=fld_sub" in url:
                    return {
                        "code": 0,
                        "data": {
                            "files": [
                                {
                                    "token": "doxcn_sub",
                                    "type": "docx",
                                    "name": "子目录需求文档",
                                    "url": "https://feishu.cn/docx/doxcn_sub",
                                    "modified_time": str(stamp),
                                }
                            ]
                        },
                    }
                return {
                    "code": 0,
                    "data": {
                        "files": [
                            {
                                "token": "doxcn_abc",
                                "type": "docx",
                                "name": "Q4 Roadmap",
                                "url": "https://feishu.cn/docx/doxcn_abc",
                                "modified_time": str(stamp),
                            },
                            {
                                "token": "fld_sub",
                                "type": "folder",
                                "name": "产品资料",
                            },
                        ]
                    },
                }
            if "/open-apis/docx/v1/documents/doxcn_abc/raw_content" in url:
                return {"code": 0, "data": {"content": doc_body}}
            if "/open-apis/docx/v1/documents/doxcn_sub/raw_content" in url:
                return {"code": 0, "data": {"content": "子目录文档正文：支持私聊与子目录。"}}
            raise AssertionError(f"Unexpected URL: {url}")

        res = connectors.sync_feishu_connector(self.data, self.store, http_fn=fake_http)
        self.assertEqual(res["synced"], 4)
        self.assertEqual(res["changed"], 4)

        def changed():
            return connectors.sync_feishu_connector(self.data, self.store, http_fn=fake_http)["changed"]

        self.assertEqual(changed(), 0)
        doc_body += "尾部修订"
        self.assertEqual(changed(), 1)
        msg_body += "，调整到周三"
        self.assertEqual(changed(), 1)
        self.assertEqual(changed(), 0)

        # Verify secrets are redacted from status
        st = connectors.connectors_status(self.data, self.store)
        raw_st = json.dumps(st, ensure_ascii=False)
        self.assertNotIn("sec_test_secret", raw_st)
        self.assertNotIn("fresh_tok_2", raw_st)
        self.assertNotIn("ref_tok_2", raw_st)
        self.assertEqual(st["connectors"]["feishu"]["item_count"], 4)

        # Verify digest & search (group + P2P private chat + root doc + subfolder doc)
        digest = connectors.recent_connector_digest(self.store, hours=24.0, limit=10)
        self.assertEqual(len(digest), 4)
        searcher = MemorySearch(self.data)
        self.assertEqual(len(searcher.search("Connectors 首期", kind="connector")["matches"]), 1)
        self.assertEqual(len(searcher.search("单聊对齐", kind="connector")["matches"]), 1)
        self.assertEqual(len(searcher.search("Q4 Roadmap", kind="connector")["matches"]), 1)
        sub_hits = searcher.search("子目录需求", kind="connector")["matches"]
        self.assertTrue(any("doxcn_sub" in m["id"] for m in sub_hits))

        # Disconnect with clear_data removes mirrored items
        disc = connectors.disconnect_connector(self.data, self.store, "feishu", clear_data=True)
        self.assertEqual(disc["removed_items"], 4)
        self.assertEqual(connectors.connectors_status(self.data, self.store)["connectors"]["feishu"]["item_count"], 0)

    def test_feishu_bot_filtering_thread_grouping_mute_and_live_read_tools(self):
        connectors.save_connectors_config(
            self.data,
            {
                "email": {},
                "feishu": {
                    "domain": "feishu",
                    "app_id": "cli_test_app",
                    "app_secret": "sec_test_secret",
                    "access_token": "tok_live",
                    "refresh_token": "ref_live",
                    "expires_at": time.time() + 3600,
                    "user_name": "测试主人",
                    "enabled": True,
                    "connected": True,
                },
            },
        )
        now = time.time()
        # Seed a legacy bot alert card that should be purged automatically on sync
        connectors._upsert_connector_item(
            self.store,
            item_id="feishu:msg:om_legacy_bot",
            connector="feishu",
            item_type="feishu_message",
            thread_id="oc_alert",
            title="告警群 · 生产告警",
            sender="cli_alert_bot",
            channel="告警群",
            content="[告警群] 生产告警",
            occurred_at=now - 30,
            metadata={"chat_id": "oc_alert", "msg_type": "interactive", "sender_type": "app"},
        )

        def fake_http(url, *, method="GET", headers=None, body=None, timeout=20.0):
            if "/open-apis/im/v1/chats" in url:
                return {"code": 0, "data": {"items": [{"chat_id": "oc_team", "name": "核心产品群"}]}}
            if "/open-apis/search/v2/message" in url:
                return {"code": 0, "data": {"items": ["om_h1"]}}
            if url.endswith("/open-apis/im/v1/messages/om_h1"):
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "message_id": "om_h1",
                                "chat_id": "oc_team",
                                "msg_type": "text",
                                "create_time": str(int((now - 60) * 1000)),
                                "sender": {"id": "ou_alice", "sender_type": "user"},
                                "body": {"content": json.dumps({"text": "明天三点评审"})},
                            }
                        ]
                    },
                }
            if "/open-apis/im/v1/messages" in url:
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "message_id": "om_bot_1",
                                "msg_type": "interactive",
                                "create_time": str(int((now - 10) * 1000)),
                                "sender": {"id": "cli_deploy_bot", "sender_type": "app"},
                                "body": {"content": json.dumps({"title": "生产部署成功"})},
                            },
                            {
                                "message_id": "om_h2",
                                "msg_type": "text",
                                "create_time": str(int((now - 20) * 1000)),
                                "sender": {"id": "ou_alice", "sender_type": "user"},
                                "body": {"content": json.dumps({"text": "记得带上最新报价单"})},
                            },
                            {
                                "message_id": "om_h1",
                                "msg_type": "text",
                                "create_time": str(int((now - 60) * 1000)),
                                "sender": {"id": "ou_alice", "sender_type": "user"},
                                "body": {"content": json.dumps({"text": "明天三点评审"})},
                            },
                        ]
                    },
                }
            if "/open-apis/drive/v1/files" in url:
                return {"code": 0, "data": {"files": []}}
            if url.endswith("/open-apis/docx/v1/documents/doxcnLive12345"):
                return {"code": 0, "data": {"document": {"title": "实时文档标题"}}}
            if url.endswith("/open-apis/docx/v1/documents/doxcnLive12345/raw_content"):
                return {"code": 0, "data": {"content": "这是实时拉取的飞书文档正文。"}}
            raise AssertionError(f"Unexpected URL: {url}")

        res = connectors.sync_feishu_connector(self.data, self.store, http_fn=fake_http)
        self.assertEqual(res["purged_bots"], 1)
        self.assertEqual(res["synced"], 2)  # Only 2 human messages, bot message skipped

        # Digest groups the 2 messages in oc_team into 1 chronological thread entry
        digest = connectors.recent_connector_digest(self.store, hours=24.0, limit=10)
        self.assertEqual(len(digest), 1)
        self.assertEqual(digest[0]["message_count"], 2)
        self.assertIn("明天三点评审", digest[0]["preview"])
        self.assertIn("记得带上最新报价单", digest[0]["preview"])

        # Live read tools work in real time
        doc = connectors.read_feishu_doc_live(self.data, "https://example.feishu.cn/docx/doxcnLive12345?from=copy", http_fn=fake_http)
        self.assertEqual(doc["title"], "实时文档标题")
        self.assertIn("实时拉取", doc["content"])

        thread = connectors.read_feishu_thread_live(self.data, "oc_team", http_fn=fake_http)
        self.assertEqual(thread["count"], 2)
        self.assertEqual(thread["messages"][0]["text"], "明天三点评审")
        self.assertEqual(thread["messages"][1]["text"], "记得带上最新报价单")

        searched = connectors.search_feishu_live(self.data, "评审", http_fn=fake_http)
        self.assertEqual(searched["count"], 1)
        self.assertEqual(searched["matches"][0]["chat_id"], "oc_team")

        # Muting removes cached items and skips future sync
        muted = connectors.mute_connector_channel(self.data, self.store, "feishu", "核心产品群", mute=True)
        self.assertEqual(muted["removed_items"], 2)
        res_after_mute = connectors.sync_feishu_connector(self.data, self.store, http_fn=fake_http)
        self.assertEqual(res_after_mute["synced"], 0)

    def test_self_attribution_and_dynamic_connector_policy_engine(self):
        now = time.time()
        connectors.save_connectors_config(
            self.data,
            {
                "email": {},
                "feishu": {
                    "domain": "feishu",
                    "app_id": "cli_test",
                    "app_secret": "sec_test",
                    "access_token": "tok",
                    "refresh_token": "ref",
                    "expires_at": now + 3600,
                    "open_id": "ou_owner_me",
                    "user_name": "税昀昊",
                    "enabled": True,
                    "connected": True,
                },
            },
        )
        # Seed cached Feishu message sent by owner (before backfill) + marketing & VIP emails
        connectors._upsert_connector_item(
            self.store,
            item_id="feishu:msg:om_self_1",
            connector="feishu",
            item_type="feishu_message",
            thread_id="oc_dm_1",
            title="飞书私聊 · 这是我自己发给同事的",
            sender="ou_owner_me",
            channel="飞书私聊",
            content="[飞书私聊] 这是我自己发给同事的",
            occurred_at=now - 60,
            metadata={"chat_id": "oc_dm_1", "msg_type": "text", "sender_type": "user"},
        )
        connectors._upsert_connector_item(
            self.store,
            item_id="email:promo1",
            connector="email",
            item_type="email",
            thread_id="t1",
            title="限时折扣 5 折促销",
            sender="deals@promo.example",
            channel="me@gmail.com/INBOX",
            content="退订请点这里",
            occurred_at=now - 30,
            metadata={"account": "me@gmail.com"},
        )
        connectors._upsert_connector_item(
            self.store,
            item_id="email:bill1",
            connector="email",
            item_type="email",
            thread_id="t2",
            title="本月云服务账单",
            sender="billing@cloud.example",
            channel="me@gmail.com/INBOX",
            content="账单金额 100 元",
            occurred_at=now - 20,
            metadata={"account": "me@gmail.com"},
        )
        connectors._upsert_connector_item(
            self.store,
            item_id="email:vip1",
            connector="email",
            item_type="email",
            thread_id="t3",
            title="下周合作条款确认",
            sender="vip@partner.example",
            channel="me@gmail.com/INBOX",
            content="请确认最终条款",
            occurred_at=now - 100,
            metadata={"account": "me@gmail.com"},
        )

        # Backfill self-attribution on existing Feishu cache
        backfilled = connectors._backfill_feishu_self_attribution(self.store, "ou_owner_me", "税昀昊")
        self.assertEqual(backfilled, 1)
        item = connectors.read_connector_item(self.store, "feishu:msg:om_self_1")
        self.assertTrue(item["metadata"]["is_self"])
        self.assertEqual(item["sender"], "我（税昀昊）")
        self.assertIn("[我（税昀昊）]", item["content"])

        # Agent upserts 3 declarative policies: drop promo, archive_only billing, highlight VIP
        r_drop = connectors.upsert_connector_policy_rule(
            self.data,
            self.store,
            {"id": "drop-promo", "connector": "email", "action": "drop", "match": {"sender_contains": ["promo.example"]}},
        )
        self.assertGreaterEqual(r_drop["affected_cached_items"], 1)
        self.assertIsNone(connectors.read_connector_item(self.store, "email:promo1"))

        connectors.upsert_connector_policy_rule(
            self.data,
            self.store,
            {"id": "archive-billing", "connector": "email", "action": "archive_only", "match": {"sender_contains": ["billing@"]}},
        )
        connectors.upsert_connector_policy_rule(
            self.data,
            self.store,
            {"id": "vip-partner", "connector": "email", "action": "highlight", "match": {"sender_contains": ["vip@partner.example"]}},
        )

        # Digest excludes archive_only (bill1), excludes dropped (promo1), and boosts VIP (vip1) to #1 despite older timestamp!
        digest = connectors.recent_connector_digest(self.store, hours=24.0, limit=10)
        ids = [d["id"] for d in digest]
        self.assertNotIn("email:promo1", ids)
        self.assertNotIn("email:bill1", ids)
        self.assertEqual(ids[0], "email:vip1")
        self.assertTrue(digest[0]["highlighted"])

        # Policy stats & delete work cleanly
        stats = connectors.connector_policy_stats(self.data, self.store, days=7)
        self.assertGreaterEqual(stats["rule_count"], 5)
        deleted = connectors.delete_connector_policy_rule(self.data, self.store, "archive-billing")
        self.assertTrue(deleted["deleted"])

    def test_recent_connector_digest_retains_unanswered_dm_beyond_72_msgs_and_distinguishes_groups_and_replied(self):
        now = time.time()

        # 1. Seed a 12.5-hour-old 1v1 P2P Feishu DM with 2 consecutive detailed questions (>260 chars total, no reply from owner)
        q1 = "周明凌晨咨询一下，下周春季发布会的客户案例页里，离线转写准确率相对通用模型到底怎么测出来的，优势具体体现在哪里？"
        q2 = "另外第二块产品能力表格里，我们需要确认一下是否支持实时会议纪要、多语种摘要以及自动提取行动项这几个核心能力模块。"
        connectors._upsert_connector_item(
            self.store,
            item_id="feishu:msg:om_dm_q1",
            connector="feishu",
            item_type="feishu_message",
            thread_id="oc_dm_zhouming",
            title="飞书私聊 (周明) · 春季发布会",
            sender="周明",
            channel="飞书私聊 (周明)",
            content=f"[飞书私聊 (周明)] [周明] {q1}",
            occurred_at=now - 12.6 * 3600,
            metadata={
                "chat_id": "oc_dm_zhouming",
                "chat_mode": "p2p",
                "sender_id": "ou_zhouming",
                "sender_name": "周明",
                "sender_type": "user",
                "msg_type": "text",
                "is_self": False,
                "policy_action": "allow",
            },
        )
        connectors._upsert_connector_item(
            self.store,
            item_id="feishu:msg:om_dm_q2",
            connector="feishu",
            item_type="feishu_message",
            thread_id="oc_dm_zhouming",
            title="飞书私聊 (周明) · 产品能力",
            sender="周明",
            channel="飞书私聊 (周明)",
            content=f"[飞书私聊 (周明)] [周明] {q2}",
            occurred_at=now - 12.5 * 3600,
            metadata={
                "chat_id": "oc_dm_zhouming",
                "chat_mode": "p2p",
                "sender_id": "ou_zhouming",
                "sender_name": "周明",
                "sender_type": "user",
                "msg_type": "text",
                "is_self": False,
                "policy_action": "allow",
            },
        )

        # 2. Seed an already-replied 1v1 DM (owner sent the latest message) -> MUST NOT be awaiting_reply
        connectors._upsert_connector_item(
            self.store,
            item_id="feishu:msg:om_replied_1",
            connector="feishu",
            item_type="feishu_message",
            thread_id="oc_dm_replied",
            title="飞书私聊 (林浩) · 报价确认",
            sender="林浩",
            channel="飞书私聊 (林浩)",
            content="[飞书私聊 (林浩)] [林浩] 明天的报价表能先发我看一眼吗？",
            occurred_at=now - 10.0 * 3600,
            metadata={"chat_id": "oc_dm_replied", "sender_id": "ou_linhao", "sender_name": "林浩", "sender_type": "user", "msg_type": "text", "is_self": False, "policy_action": "allow"},
        )
        connectors._upsert_connector_item(
            self.store,
            item_id="feishu:msg:om_replied_2",
            connector="feishu",
            item_type="feishu_message",
            thread_id="oc_dm_replied",
            title="飞书私聊 (林浩) · 已发",
            sender="我（主人）",
            channel="飞书私聊 (林浩)",
            content="[飞书私聊 (林浩)] [我（主人）] 已经发到你邮箱了，查收一下。",
            occurred_at=now - 9.5 * 3600,
            metadata={"chat_id": "oc_dm_replied", "sender_id": "ou_owner", "sender_type": "user", "msg_type": "text", "is_self": True, "policy_action": "allow"},
        )

        # 3. Seed a back-and-forth DM ending with a trivial closing ack ("好的") -> MUST NOT be awaiting_reply
        connectors._upsert_connector_item(
            self.store,
            item_id="feishu:msg:om_ack_1",
            connector="feishu",
            item_type="feishu_message",
            thread_id="oc_dm_ack",
            title="飞书私聊 (陈雪) · 会议改期",
            sender="我（主人）",
            channel="飞书私聊 (陈雪)",
            content="[飞书私聊 (陈雪)] [我（主人）] 下午改到三点可以吗？",
            occurred_at=now - 4.0 * 3600,
            metadata={"chat_id": "oc_dm_ack", "sender_id": "ou_owner", "sender_type": "user", "msg_type": "text", "is_self": True, "policy_action": "allow"},
        )
        connectors._upsert_connector_item(
            self.store,
            item_id="feishu:msg:om_ack_2",
            connector="feishu",
            item_type="feishu_message",
            thread_id="oc_dm_ack",
            title="飞书私聊 (陈雪) · 好的",
            sender="陈雪",
            channel="飞书私聊 (陈雪)",
            content="[飞书私聊 (陈雪)] [陈雪] 好的",
            occurred_at=now - 3.9 * 3600,
            metadata={"chat_id": "oc_dm_ack", "sender_id": "ou_chenxue", "sender_name": "陈雪", "sender_type": "user", "msg_type": "text", "is_self": False, "policy_action": "allow"},
        )

        # 4. Seed 27 active group threads + 80 newer messages (even some mislabeled "飞书私聊 (...)" with 2+ speakers) + 5 cloud docs
        for g in range(27):
            tid = f"oc_group_{g:02d}"
            ch_label = f"飞书私聊 (某群成员{g})" if g < 10 else f"研发项目群{g}"
            for m in range(3):
                sender_id = f"ou_grp_{g}_{m}"
                connectors._upsert_connector_item(
                    self.store,
                    item_id=f"feishu:msg:om_grp_{g}_{m}",
                    connector="feishu",
                    item_type="feishu_message",
                    thread_id=tid,
                    title=f"{ch_label} · 讨论{m}",
                    sender=f"同事{g}_{m}",
                    channel=ch_label,
                    content=f"[{ch_label}] [同事{g}_{m}] 日常同步消息 {g}-{m}",
                    occurred_at=now - (g * 3 + m) * 120.0,
                    metadata={
                        "chat_id": tid,
                        "sender_id": sender_id,
                        "sender_type": "user",
                        "msg_type": "text",
                        "is_self": False,
                        "policy_action": "allow",
                    },
                )
        for d in range(5):
            connectors._upsert_connector_item(
                self.store,
                item_id=f"feishu:doc:dox_{d}",
                connector="feishu",
                item_type="feishu_doc",
                thread_id=f"dox_{d}",
                title=f"周会文档_{d}",
                sender="主人",
                channel="飞书云文档",
                content=f"# 周会文档_{d}\n内容",
                occurred_at=now - (d + 1) * 60.0,
                metadata={"token": f"dox_{d}", "type": "docx"},
            )

        # Both limit=12 (Today Todo / Briefing) and limit=8 (Life Pulse) retain 周明's 12.5h unanswered DM!
        for lim in (12, 8):
            digest = connectors.recent_connector_digest(self.store, hours=24.0, limit=lim, now=now)
            self.assertEqual(len(digest), lim)
            by_tid = {d["thread_id"]: d for d in digest}
            self.assertIn("oc_dm_zhouming", by_tid)
            dm_entry = by_tid["oc_dm_zhouming"]
            self.assertTrue(dm_entry["awaiting_reply"])
            self.assertGreaterEqual(dm_entry["pending_hours"], 12.4)
            # Both questions must remain intact without getting clipped at 260 chars
            self.assertIn("离线转写准确率", dm_entry["preview"])
            self.assertIn("自动提取行动项这几个核心能力模块", dm_entry["preview"])
            # Mislabeled multi-speaker group chats must NOT be promoted as awaiting_reply DMs
            for g in range(10):
                tid = f"oc_group_{g:02d}"
                if tid in by_tid:
                    self.assertFalse(by_tid[tid]["awaiting_reply"])
            # Replied & trivial-ack threads must NOT be awaiting_reply
            self.assertFalse(by_tid.get("oc_dm_replied", {}).get("awaiting_reply", False))
            self.assertFalse(by_tid.get("oc_dm_ack", {}).get("awaiting_reply", False))

    def test_feishu_sync_marks_multi_member_discovered_chats_as_group_and_sets_chat_mode(self):
        now = time.time()
        connectors.save_connectors_config(
            self.data,
            {
                "email": {},
                "feishu": {
                    "domain": "feishu",
                    "app_id": "cli_test",
                    "app_secret": "sec_test",
                    "access_token": "tok_live",
                    "refresh_token": "ref_live",
                    "expires_at": now + 3600,
                    "open_id": "ou_owner",
                    "user_name": "主人",
                    "enabled": True,
                    "connected": True,
                },
            },
        )

        def fake_http(url, *, method="GET", headers=None, body=None, timeout=20.0):
            if "/open-apis/im/v1/chats/" in url and url.endswith("/members?member_id_type=open_id&page_size=100"):
                if "oc_p2p_real" in url:
                    return {
                        "code": 0,
                        "data": {
                            "items": [
                                {"member_id": "ou_owner", "name": "主人"},
                                {"member_id": "ou_peer1", "name": "赵敏"},
                            ]
                        },
                    }
                if "oc_group_overflow" in url:
                    return {
                        "code": 0,
                        "data": {
                            "items": [
                                {"member_id": "ou_owner", "name": "主人"},
                                {"member_id": "ou_a", "name": "张三"},
                                {"member_id": "ou_b", "name": "李四"},
                            ]
                        },
                    }
                return {"code": 0, "data": {"items": []}}
            if "/open-apis/im/v1/chats" in url:
                return {"code": 0, "data": {"items": []}}
            if "/open-apis/search/v2/message" in url:
                return {"code": 0, "data": {"items": ["om_p2p", "om_grp"]}}
            if url.endswith("/open-apis/im/v1/messages/om_p2p"):
                return {"code": 0, "data": {"items": [{"message_id": "om_p2p", "chat_id": "oc_p2p_real"}]}}
            if url.endswith("/open-apis/im/v1/messages/om_grp"):
                return {"code": 0, "data": {"items": [{"message_id": "om_grp", "chat_id": "oc_group_overflow"}]}}
            if "/open-apis/im/v1/messages" in url:
                cid = "oc_p2p_real" if "container_id=oc_p2p_real" in url else "oc_group_overflow"
                sender = "ou_peer1" if cid == "oc_p2p_real" else "ou_a"
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "message_id": f"om_{cid}",
                                "msg_type": "text",
                                "create_time": str(int(now * 1000)),
                                "sender": {"id": sender, "sender_type": "user"},
                                "body": {"content": json.dumps({"text": f"消息来自 {cid}"})},
                            }
                        ]
                    },
                }
            if "/open-apis/drive/v1/files" in url:
                return {"code": 0, "data": {"files": []}}
            raise AssertionError(f"Unexpected URL: {url}")

        connectors.sync_feishu_connector(self.data, self.store, http_fn=fake_http)
        p2p_item = connectors.read_connector_item(self.store, "feishu:msg:om_oc_p2p_real")
        grp_item = connectors.read_connector_item(self.store, "feishu:msg:om_oc_group_overflow")
        self.assertEqual(p2p_item["metadata"]["chat_mode"], "p2p")
        self.assertEqual(p2p_item["channel"], "飞书私聊 (赵敏)")
        self.assertEqual(grp_item["metadata"]["chat_mode"], "group")
        self.assertTrue(grp_item["channel"].startswith("飞书群聊"))


if __name__ == "__main__":
    unittest.main()
