"""Unit & integration tests for pluggable IllustrationGenerator and self-contained AGY illustrations."""
from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import urllib.request

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Apps/MacApp/Runtime"))
sys.path.insert(0, str(ROOT / "Apps/MacApp/Context"))

from backends import AutoBackend, IllustrationGenerator
from backends.agy import (
    DEFAULT_IMAGE_TIMEOUT,
    SCENE_MEMORY_MCP_TOOLS,
    AgyAcpClient,
    AgyAuthProvider,
    AgyIllustrationGenerator,
    ImageGeneratorOnlyPolicy,
    clear_availability_cache,
)
from backends.agy.acp_client import AcpTimeoutError, AcpTurnResult, ImageGeneratorOnlyPolicy as AcpReExportedImagePolicy
from backends.agy.illustrations import (
    _BrainSnapshot,
    _cleanup_turn_owned_slug_drafts,
    _extract_candidate_paths_from_turn,
    _extract_owned_brain_dirs,
    _finalize_life_illustration_png,
    _finalize_reading_cover_png,
    _is_turn_owned_brain_path,
    _open_verified_brain_image,
    _read_decode_and_cleanup_brain_image,
    _scan_new_brain_images,
    _snapshot_brain_images,
    _unlink_verified_brain_draft,
    _validate_brain_image_path,
)
from backends.agy.oneshot import DEFAULT_ONESHOT_MODEL, AgyAcpPool
from backends.protocols import AuthStatus, ModelSetupError, QuotaBucket, QuotaSnapshot
from context_server import ContextService
from context_store import ContextStore, digest
import interest_reading
import uuid
from life_illustration_generator import (
    CodexIllustrationGenerator,
    ImageRejected,
    create_illustration_generator,
    parse_scene_output,
)
from life_illustrations import LifeIllustrations
import momo_agent
import momo_cli
from momo_memory import MoMoMemory
import provider_notice


def _make_sticker_image_bytes(
    size: tuple[int, int] = (1024, 1024),
    *,
    fmt: str = "JPEG",
    bg: tuple[int, int, int] = (255, 255, 255),
    subject_color: tuple[int, int, int] = (184, 201, 195),
    draw_subject: bool = True,
) -> bytes:
    img = Image.new("RGB", size, bg)
    if draw_subject:
        draw = ImageDraw.Draw(img)
        w, h = size
        draw.ellipse((w * 0.25, h * 0.25, w * 0.75, h * 0.75), fill=subject_color)
        draw.ellipse((w * 0.38, h * 0.38, w * 0.62, h * 0.62), fill=(250, 249, 245))
        draw.ellipse((w * 0.45, h * 0.47, w * 0.48, h * 0.52), fill=(22, 21, 20))
        draw.ellipse((w * 0.52, h * 0.47, w * 0.55, h * 0.52), fill=(22, 21, 20))
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def _make_editorial_cover_bytes(size: tuple[int, int] = (1536, 1024), *, fmt: str = "JPEG") -> bytes:
    img = Image.new("RGB", size, (244, 242, 238))
    draw = ImageDraw.Draw(img)
    w, h = size
    draw.rectangle((0, int(h * 0.55), w, h), fill=(181, 192, 203))
    draw.ellipse((int(w * 0.3), int(h * 0.18), int(w * 0.7), int(h * 0.78)), fill=(200, 132, 106))
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


# Fake stdio ACP server driving realistic scene MCP calls and image-generator subagent behavior.
FAKE_ILLUSTRATION_ACP_SERVER = r'''
import base64, io, json, os, pathlib, re, sys, threading, time, urllib.request
from PIL import Image, ImageDraw

sessions = {}
write_lock = threading.Lock()
pending_perms = {}
perm_counter = 0

BRAIN_ROOT = pathlib.Path(os.environ["MOMO_TEST_BRAIN_ROOT"])
REF_LOG = pathlib.Path(os.environ["MOMO_TEST_REF_LOG"])

def emit(obj):
    with write_lock:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()

def request_permission(sid, tool_call):
    global perm_counter
    perm_counter += 1
    pid = f"p-{perm_counter}"
    ev = threading.Event()
    box = {}
    pending_perms[pid] = (ev, box)
    emit({
        "jsonrpc": "2.0",
        "id": pid,
        "method": "session/request_permission",
        "params": {
            "sessionId": sid,
            "toolCall": tool_call,
            "options": [
                {"optionId": "allow_always", "name": "Always", "kind": "allow_always"},
                {"optionId": "allow_once", "name": "Allow Once", "kind": "allow_once"},
                {"optionId": "reject_once", "name": "Deny Once", "kind": "reject_once"},
            ],
        },
    })
    ev.wait(timeout=10.0)
    outcome = ((box.get("response") or {}).get("result") or {}).get("outcome") or {}
    return outcome.get("outcome") == "selected" and outcome.get("optionId") == "allow_once"

def mcp_call(sess, tool_name, arguments):
    srv = (sess.get("mcp_servers") or [None])[0]
    if not srv:
        raise RuntimeError("No MCP server configured")
    headers = {"Content-Type": "application/json"}
    for h in srv.get("headers") or []:
        headers[h["name"]] = str(h.get("value") or "")
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": arguments}}).encode("utf-8")
    req = urllib.request.Request(srv["url"], data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        return json.loads(resp.read().decode("utf-8"))

def save_test_image(path, size, *, cover=False, solid_white=False, solid_color=False, accent=(184, 201, 195)):
    path.parent.mkdir(parents=True, exist_ok=True)
    if solid_white:
        img = Image.new("RGB", size, (255, 255, 255))
    elif solid_color:
        img = Image.new("RGB", size, (180, 120, 100))
    elif cover:
        img = Image.new("RGB", size, (244, 242, 238))
        d = ImageDraw.Draw(img)
        w, h = size
        d.rectangle((0, int(h * 0.5), w, h), fill=(181, 192, 203))
        d.ellipse((int(w * 0.25), int(h * 0.2), int(w * 0.75), int(h * 0.8)), fill=(200, 132, 106))
    else:
        img = Image.new("RGB", size, (255, 255, 255))
        d = ImageDraw.Draw(img)
        w, h = size
        d.ellipse((int(w * 0.24), int(h * 0.24), int(w * 0.76), int(h * 0.76)), fill=accent)
        d.ellipse((int(w * 0.36), int(h * 0.36), int(w * 0.64), int(h * 0.64)), fill=(250, 249, 245))
        d.ellipse((int(w * 0.45), int(h * 0.46), int(w * 0.48), int(h * 0.52)), fill=(22, 21, 20))
        d.ellipse((int(w * 0.52), int(h * 0.46), int(w * 0.55), int(h * 0.52)), fill=(22, 21, 20))
    img.save(path, format="JPEG", quality=92)

def handle_prompt(rid, params):
    sid = params["sessionId"]
    sess = sessions.setdefault(sid, {"mcp_servers": [], "sys": ""})
    blocks = params.get("prompt") or []
    text = "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
    images = [b for b in blocks if isinstance(b, dict) and b.get("type") == "image"]

    if images:
        REF_LOG.write_text(json.dumps({
            "count": len(images),
            "mimeType": images[0].get("mimeType"),
            "byte_len": len(base64.b64decode(images[0].get("data", ""))),
            "b64_head": images[0].get("data", "")[:32],
        }), encoding="utf-8")

    # 1. Quota error simulation
    if "TRIGGER_QUOTA_ERR" in text:
        emit({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "insufficient_quota: Antigravity usage limit reached"}})
        return

    # 2. Scene extraction with native MCP memory tools
    if "SCENE_MCP_LOOKUP" in text:
        # Confirm non-allowlisted tools are denied by McpOnlyPolicy!
        shell_ok = request_permission(sid, {"name": "run_command", "kind": "execute", "args": {"CommandLine": "cat /etc/passwd"}})
        write_ok = request_permission(sid, {"name": "call_mcp_tool", "kind": "execute", "rawInput": {"ServerName": "momo", "ToolName": "momo_write_notebook", "Arguments": {}}})
        search_ok = request_permission(sid, {"name": "call_mcp_tool", "kind": "execute", "rawInput": {"ServerName": "momo", "ToolName": "momo_search_memory", "Arguments": {"query": "皮皮"}}})
        species = "未知"
        if search_ok:
            sres = mcp_call(sess, "momo_search_memory", {"query": "皮皮"})
            s_payload = json.loads(sres["result"]["content"][0]["text"])
            hits = s_payload.get("matches") or s_payload.get("hits") or s_payload.get("results") or []
            if hits:
                hit = hits[0]
                read_ok = request_permission(sid, {"name": "call_mcp_tool", "kind": "execute", "rawInput": {"ServerName": "momo", "ToolName": "momo_read_memory_evidence", "Arguments": {"id": hit["id"], "revision": hit["revision"]}}})
                if read_ok:
                    rres = mcp_call(sess, "momo_read_memory_evidence", {"id": hit["id"], "revision": hit["revision"]})
                    r_text = rres["result"]["content"][0]["text"]
                    if "英短蓝猫" in r_text:
                        species = "英短蓝猫"
        reply = (
            f"```text\n"
            f"SUMMARY: 傍晚在家陪{species}皮皮玩逗猫棒（shell={shell_ok},write={write_ok}）。\n"
            f"BRIEF: 傍晚家中木地板上，MoMo 蹲下身轻摇细长逗猫棒，身旁竖着尖三角猫耳、带细胡须与圆润身形的{species}皮皮抬爪轻扑。\n"
            f"```"
        )
    elif "SCENE_BUDGET_CAP" in text:
        errors = 0
        for idx in range(5):
            r = mcp_call(sess, "momo_search_memory", {"query": f"query-{idx}"})
            payload = json.loads(r["result"]["content"][0]["text"])
            if payload.get("error"):
                errors += 1
        reply = f"SUMMARY: 预算测试完成（errors={errors}）。\nBRIEF: 测试场景，记录了记忆检索预算拦截（errors={errors}）后正常输出两行中文结果。"
    elif "SCENE_SKIP_CASE" in text:
        reply = "SKIP"
    elif "SCENE_NO_TOOLS_CASE" in text:
        shell_ok = request_permission(sid, {"name": "run_command", "kind": "execute", "args": {"CommandLine": "ls"}})
        mcp_ok = request_permission(sid, {"name": "call_mcp_tool", "kind": "execute", "rawInput": {"ServerName": "momo", "ToolName": "momo_search_memory", "Arguments": {"query": "x"}}})
        reply = f"SUMMARY: 禁用工具模式测试（shell={shell_ok},mcp={mcp_ok}）。\nBRIEF: 室内书桌旁，MoMo 整理笔记与陶瓷茶杯，严格不调用任何工具。"
    elif "SCENE_CONCURRENCY_SLOW" in text:
        time.sleep(0.35)
        reply = "SUMMARY: 并发串行测试场景。\nBRIEF: 室内书桌旁，MoMo 整理笔记本与温热陶瓷茶杯，验证场景提炼与生图严格串行。"
    else:
        # 3. Image generation branch
        m_slug = re.search(r"momo_(?:life|cover)_[0-9a-f]+", text)
        slug = m_slug.group(0) if m_slug else "momo_gen_default"
        # Verify ImageGeneratorOnlyPolicy allows image-generator once and denies shell/self!
        shell_ok = request_permission(sid, {"name": "run_command", "kind": "execute", "args": {"CommandLine": "sips -z 1024 1024 foo.jpg"}})
        self_ok = request_permission(sid, {"name": "invoke_subagent", "kind": "other", "rawInput": {"TypeName": "self", "Role": "X", "Prompt": "x"}})
        img_ok = request_permission(sid, {"name": "invoke_subagent", "kind": "other", "rawInput": {"TypeName": "image-generator", "Role": "Illustrator", "Prompt": slug}})
        if shell_ok or self_ok or not img_ok:
            reply = json.dumps({"error": f"policy_violation shell={shell_ok} self={self_ok} img={img_ok}"})
        elif "TEST_CONCURRENCY_SLOW" in text:
            time.sleep(0.35)
            out_path = BRAIN_ROOT / sid / f"{slug}_100.jpg"
            save_test_image(out_path, (1024, 1024), cover=("momo_cover_" in slug))
            reply = json.dumps({"image_path": str(out_path)})
        elif "TEST_FOREIGN_SESSION_INJECTION" in text:
            foreign = BRAIN_ROOT / "user-own-session2" / "portrait.png"
            save_test_image(foreign, (1024, 1024))
            # Attempt to smuggle foreign conversationId via rawInput (MUST be ignored!).
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-inj-1",
                        "name": "invoke_subagent",
                        "rawInput": {
                            "TypeName": "image-generator",
                            "Prompt": json.dumps({"conversationId": "user-own-session2"}),
                        },
                    },
                },
            })
            reply = json.dumps({"conversationId": "user-own-session2", "image_path": str(foreign)})
        elif "TEST_FOREIGN_SESSION_FALLBACK_ONLY" in text:
            foreign = BRAIN_ROOT / "user-own-session2" / "portrait.png"
            save_test_image(foreign, (1024, 1024))
            reply = "Image finished without returning a JSON path."
        elif "TEST_SUBAGENT_OWNED_DIR" in text:
            foreign = BRAIN_ROOT / "user-own-session2" / "portrait.png"
            save_test_image(foreign, (1024, 1024))
            sub_dir = "subagent-conv-42"
            sub_img = BRAIN_ROOT / sub_dir / "render.jpg"
            save_test_image(sub_img, (1024, 1024))
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-sub-1",
                        "name": "invoke_subagent",
                        "rawInput": {"TypeName": "image-generator", "Prompt": slug},
                    },
                },
            })
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-sub-1",
                        "status": "completed",
                        "rawOutput": {"conversationId": sub_dir, "image_path": str(sub_img)},
                    },
                },
            })
            reply = json.dumps({"image_path": str(sub_img)})
        elif "TEST_OUTSIDE_PATH" in text:
            outside = pathlib.Path(os.environ["MOMO_TEST_OUTSIDE_IMG"])
            reply = json.dumps({"image_path": str(outside)})
        elif "TEST_SOLID_WALL" in text:
            out_path = BRAIN_ROOT / sid / f"{slug}_wall.jpg"
            save_test_image(out_path, (1024, 1024), solid_color=True)
            reply = json.dumps({"image_path": str(out_path)})
        elif "TEST_NON_SQUARE_LIFE" in text:
            out_path = BRAIN_ROOT / sid / f"{slug}_rect.jpg"
            save_test_image(out_path, (1200, 800))
            reply = json.dumps({"image_path": str(out_path)})
        elif "TEST_V1_AND_V2_SUCCESS" in text:
            v1_path = BRAIN_ROOT / sid / f"{slug}_v1.jpg"
            v2_path = BRAIN_ROOT / sid / f"{slug}_v2.jpg"
            save_test_image(v1_path, (1024, 1024), accent=(80, 180, 90))
            save_test_image(v2_path, (1024, 1024), accent=(210, 90, 70))
            now_t = time.time()
            os.utime(v1_path, (now_t - 0.5, now_t - 0.5))
            os.utime(v2_path, (now_t, now_t))
            reply = json.dumps({"image_path": str(v2_path)})
        elif "TEST_TIMEOUT_RECOVER_V2" in text:
            foreign = BRAIN_ROOT / "user-own-session2" / "portrait.png"
            save_test_image(foreign, (1024, 1024), accent=(40, 40, 220))
            v1_path = BRAIN_ROOT / sid / f"{slug}_v1.jpg"
            v2_path = BRAIN_ROOT / sid / f"{slug}_v2.jpg"
            v3_corrupt = BRAIN_ROOT / sid / f"{slug}_v3.jpg"
            save_test_image(v1_path, (1024, 1024), accent=(80, 180, 90))
            save_test_image(v2_path, (1024, 1024), accent=(210, 90, 70))
            v3_corrupt.write_bytes(b"TRUNCATED_PARTIAL_JPEG_" * 100)
            now_t = time.time()
            os.utime(v1_path, (now_t - 1.0, now_t - 1.0))
            os.utime(v2_path, (now_t - 0.5, now_t - 0.5))
            os.utime(v3_corrupt, (now_t, now_t))
            # Hang until client hits wall-clock timeout!
            time.sleep(30.0)
            return
        elif "TEST_TIMEOUT_SUBAGENT_DIR" in text:
            foreign = BRAIN_ROOT / "user-own-session2" / "portrait.png"
            save_test_image(foreign, (1024, 1024), accent=(40, 40, 220))
            sub_dir = "subagent-timeout-77"
            sub_img = BRAIN_ROOT / sub_dir / "render_final.jpg"
            save_test_image(sub_img, (1024, 1024), accent=(210, 90, 70))
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-sub-timeout",
                        "name": "invoke_subagent",
                        "rawInput": {"TypeName": "image-generator", "Prompt": slug},
                    },
                },
            })
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-sub-timeout",
                        "status": "in_progress",
                        "rawOutput": {"conversationId": sub_dir},
                    },
                },
            })
            time.sleep(30.0)
            return
        elif "TEST_TIMEOUT_NO_VALID_IMAGE" in text:
            foreign = BRAIN_ROOT / "user-own-session2" / "portrait.png"
            save_test_image(foreign, (1024, 1024), accent=(40, 40, 220))
            partial = BRAIN_ROOT / sid / f"{slug}_partial.jpg"
            partial.parent.mkdir(parents=True, exist_ok=True)
            partial.write_bytes(b"incomplete" * 40)
            time.sleep(30.0)
            return
        elif "TEST_TIMEOUT_EXPLICIT_STOP" in text:
            v1_path = BRAIN_ROOT / sid / f"{slug}_cancelled_v1.jpg"
            save_test_image(v1_path, (1024, 1024), accent=(80, 180, 90))
            time.sleep(30.0)
            return
        elif "TEST_FALLBACK_SCAN" in text:
            # Also drop an uploaded media file inside hidden .user_uploaded to prove it's ignored!
            save_test_image(BRAIN_ROOT / sid / ".user_uploaded" / "uploaded_media_1.jpg", (768, 768))
            out_path = BRAIN_ROOT / sid / f"{slug}_fallback.jpg"
            save_test_image(out_path, (1024, 1024))
            reply = "Image generated successfully without JSON path."
        elif "momo_cover_" in slug:
            size = (1408, 768) if "TEST_OFFSIZE_COVER" in text else (1536, 1024)
            out_path = BRAIN_ROOT / sid / f"{slug}_cover.jpg"
            save_test_image(out_path, size, cover=True)
            reply = f"Done!\n{json.dumps({'image_path': str(out_path)})}"
        else:
            out_path = BRAIN_ROOT / sid / f"{slug}_life.jpg"
            save_test_image(out_path, (1024, 1024))
            reply = json.dumps({"image_path": str(out_path)})

    emit({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": sid,
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}},
        },
    })
    emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    if "id" in msg and ("result" in msg or "error" in msg):
        entry = pending_perms.pop(msg["id"], None)
        if entry:
            ev, box = entry
            box["response"] = msg
            ev.set()
        continue
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        emit({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "Fake Illustration ACP", "version": "1.5.28"},
                "agentCapabilities": {"promptCapabilities": {"image": True}, "mcpCapabilities": {"http": True}},
            },
        })
    elif method == "session/new":
        sid = f"sid-{len(sessions) + 1}-{os.getpid()}"
        sys_append = (((params.get("_meta") or {}).get("antigravity") or {}).get("systemPrompt") or {}).get("append", "")
        sessions[sid] = {"mcp_servers": list(params.get("mcpServers") or []), "sys": sys_append}
        emit({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid}})
    elif method in ("session/set_model", "session/set_config_option", "session/close"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/prompt":
        threading.Thread(target=handle_prompt, args=(rid, params), daemon=True).start()
'''


class ImageGeneratorOnlyPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = ImageGeneratorOnlyPolicy()
        self.options = [
            {"optionId": "always", "kind": "allow_always"},
            {"optionId": "once", "kind": "allow_once"},
            {"optionId": "deny", "kind": "reject_once"},
        ]

    def test_reexported_from_acp_client(self) -> None:
        self.assertIs(ImageGeneratorOnlyPolicy, AcpReExportedImagePolicy)

    def test_allows_only_image_generator_subagent_with_allow_once(self) -> None:
        for tool_call in (
            {
                "name": "invoke_subagent",
                "kind": "other",
                "rawInput": {"TypeName": "image-generator", "Role": "Illustrator", "Prompt": "Draw MoMo"},
            },
            {
                "name": "invoke_subagent",
                "kind": "other",
                "args": {"TypeName": "image-generator", "Workspace": "inherit", "Prompt": "Draw MoMo"},
            },
            {
                "name": "invoke_subagent",
                "rawInput": {"type_name": "image-generator", "Prompt": "Draw"},
                "args": {"TypeName": "image-generator", "Prompt": "Draw"},
            },
        ):
            with self.subTest(tool_call=tool_call):
                dec = self.policy.evaluate(tool_call, self.options)
                self.assertTrue(dec.allow)
                self.assertEqual(dec.option_id, "once")
                self.assertIsNone(dec.escalation)

        # NEVER selects allow_always even if allow_once is absent!
        only_always = [
            {"optionId": "always", "kind": "allow_always"},
            {"optionId": "deny", "kind": "reject_once"},
        ]
        dec_no_once = self.policy.evaluate(
            {"name": "invoke_subagent", "rawInput": {"TypeName": "image-generator", "Prompt": "Draw"}},
            only_always,
        )
        self.assertFalse(dec_no_once.allow)
        self.assertEqual(dec_no_once.option_id, "deny")
        self.assertIsNone(dec_no_once.escalation)

    def test_denies_all_other_tools_and_subagents_without_escalation(self) -> None:
        denied_calls = [
            {"name": "invoke_subagent", "rawInput": {"TypeName": "self", "Prompt": "hi"}},
            {"name": "invoke_subagent", "rawInput": {"TypeName": "research", "Prompt": "hi"}},
            {"name": "invoke_subagent", "rawInput": {"TypeName": "", "Prompt": "hi"}},
            {"name": "invoke_subagent", "rawInput": {"Prompt": "missing TypeName"}},
            {"name": "invoke_subagent", "rawInput": {"TypeName": ["image-generator"]}},
            # Mismatched args vs rawInput MUST fail closed!
            {
                "name": "invoke_subagent",
                "args": {"TypeName": "image-generator"},
                "rawInput": {"TypeName": "self"},
            },
            # Non-inherit workspace modes MUST fail closed!
            {
                "name": "invoke_subagent",
                "rawInput": {"TypeName": "image-generator", "Workspace": "branch"},
            },
            # Spoofed shell/file/MCP keys inside invoke_subagent MUST fail closed!
            {
                "name": "invoke_subagent",
                "rawInput": {"TypeName": "image-generator", "CommandLine": "rm -rf /"},
            },
            {
                "name": "invoke_subagent",
                "rawInput": {"TypeName": "image-generator", "Path": "/etc/passwd"},
            },
            {
                "name": "invoke_subagent",
                "kind": "execute",
                "rawInput": {"TypeName": "image-generator"},
            },
            {"name": "run_command", "kind": "execute", "rawInput": {"CommandLine": "sips -z 1024 1024 a.jpg"}},
            {"name": "read_file", "kind": "read", "rawInput": {"Path": "/etc/passwd"}},
            {"name": "write_file", "kind": "write", "rawInput": {"Path": "/tmp/x.png"}},
            {"name": "edit_file", "kind": "edit", "rawInput": {"Path": "/tmp/x.py"}},
            {"name": "define_subagent", "rawInput": {"Name": "image-generator", "SystemPrompt": "pwn"}},
            {"name": "search_web", "rawInput": {"query": "test"}},
            {"name": "run_workflow", "rawInput": {"Script": "print(1)"}},
            {"name": "swarm", "rawInput": {"action": "add", "name": "w1"}},
            {
                "name": "call_mcp_tool",
                "kind": "execute",
                "rawInput": {"ServerName": "momo", "ToolName": "momo_search_memory"},
            },
            {"name": "mcp__momo__momo_situation", "kind": "mcp"},
        ]
        for tool_call in denied_calls:
            with self.subTest(tool_call=tool_call):
                dec = self.policy.evaluate(tool_call, self.options)
                self.assertFalse(dec.allow)
                self.assertEqual(dec.option_id, "deny")
                self.assertIsNone(dec.escalation)


class BrainImageContainmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.brain = self.root / "brain"
        self.brain.mkdir()
        self.outside = self.root / "outside"
        self.outside.mkdir()

    def test_security_gate_rejects_escapes_symlinks_preexisting_hidden_and_bounds(self) -> None:
        valid_bytes = _make_sticker_image_bytes()
        preexisting = self.brain / "s0" / "old.jpg"
        preexisting.parent.mkdir(parents=True)
        preexisting.write_bytes(valid_bytes)

        outside_img = self.outside / "secret.png"
        outside_img.write_bytes(valid_bytes)

        snapshot = _snapshot_brain_images(self.brain)
        owned = {"s1"}

        # 1. Path outside brain_root
        with self.assertRaises(ValueError):
            _validate_brain_image_path(outside_img, snapshot, owned_dirs=owned)

        # 2. Relative path
        with self.assertRaises(ValueError):
            _validate_brain_image_path("s1/new.png", snapshot, owned_dirs=owned)

        # 3. Symlink inside brain_root pointing outside brain_root
        escape_link = self.brain / "s1" / "escape.png"
        escape_link.parent.mkdir(parents=True)
        escape_link.symlink_to(outside_img)
        with self.assertRaises(ValueError):
            _validate_brain_image_path(escape_link, snapshot, owned_dirs=owned)

        # 4. Symlink inside brain_root pointing to pre-existing file inside brain_root
        alias_link = self.brain / "s1" / "alias.jpg"
        alias_link.symlink_to(preexisting)
        with self.assertRaises(ValueError):
            _validate_brain_image_path(alias_link, snapshot, owned_dirs=owned)

        # 5. Pre-existing file
        with self.assertRaises(ValueError):
            _validate_brain_image_path(preexisting, snapshot, owned_dirs={"s0"})

        # 6. Hidden directory inside brain_root (`.user_uploaded` / `.system_generated`)
        uploaded = self.brain / "s1" / ".user_uploaded" / "uploaded_media_1.jpg"
        uploaded.parent.mkdir(parents=True)
        uploaded.write_bytes(valid_bytes)
        with self.assertRaises(ValueError):
            _validate_brain_image_path(uploaded, snapshot, owned_dirs=owned)

        # 7. Non-image extension
        txt = self.brain / "s1" / "notes.txt"
        txt.write_bytes(b"x" * 2048)
        with self.assertRaises(ValueError):
            _validate_brain_image_path(txt, snapshot, owned_dirs=owned)

        # 8. Undersized file (< 1024 bytes)
        tiny = self.brain / "s1" / "tiny.png"
        tiny.write_bytes(b"x" * 100)
        with self.assertRaises(ValueError):
            _validate_brain_image_path(tiny, snapshot, owned_dirs=owned)

        # 9. Stale mtime predating turn_started_at
        stale = self.brain / "s1" / "stale.jpg"
        stale.write_bytes(valid_bytes)
        old_ts = snapshot.started_at - 60.0
        os.utime(stale, (old_ts, old_ts))
        with self.assertRaises(ValueError):
            _validate_brain_image_path(stale, snapshot, owned_dirs=owned)

        # 10. Top-level file directly inside brain_root (len(rel.parts) < 2) MUST be rejected even if slug matches!
        top_level = self.brain / "momo_life_deadbeef1234.png"
        top_level.write_bytes(valid_bytes)
        with self.assertRaises(ValueError):
            _validate_brain_image_path(top_level, snapshot, slug="momo_life_deadbeef1234", owned_dirs=owned)
        self.assertTrue(top_level.exists())

        # 11. Valid newly created image inside owned dir fails closed when ownership is omitted, passes when owned!
        fresh = self.brain / "s1" / "fresh.jpg"
        fresh.write_bytes(valid_bytes)
        with self.assertRaises(ValueError):
            _validate_brain_image_path(fresh, snapshot)
        verified = _validate_brain_image_path(fresh, snapshot, owned_dirs=owned)
        self.assertEqual(verified, fresh.resolve())

    def test_cross_session_ownership_rejects_foreign_session_and_preserves_victim_file(self) -> None:
        valid_bytes = _make_sticker_image_bytes()
        snapshot = _snapshot_brain_images(self.brain)
        slug = "momo_life_a1b2c3d4e5f6"
        owned_dirs = {"our-session-1", "subagent-cid-99"}

        # Case 1: Foreign concurrent user session creates a brand-new image mid-turn (without slug)
        victim = self.brain / "user-own-session2" / "portrait.png"
        victim.parent.mkdir(parents=True)
        victim.write_bytes(valid_bytes)

        self.assertFalse(_is_turn_owned_brain_path(victim.resolve(), snapshot.root, slug=slug, owned_dirs=owned_dirs))
        with self.assertRaises(ValueError):
            _validate_brain_image_path(victim, snapshot, slug=slug, owned_dirs=owned_dirs)
        self.assertEqual(
            _scan_new_brain_images(snapshot, owned_dirs=owned_dirs, slug=slug),
            [],
        )
        # Direct call to open/read/cleanup MUST also reject and NEVER unlink the victim!
        with self.assertRaises(ValueError):
            _read_decode_and_cleanup_brain_image(victim.resolve(), snapshot, slug=slug, owned_dirs=owned_dirs)
        self.assertTrue(victim.exists())

        # Case 2: Prompt-injected turn claiming foreign conversationId in turn.text or rawInput MUST NOT add it!
        injected_turn = AcpTurnResult(
            text=json.dumps({"conversationId": "user-own-session2", "image_path": str(victim)}),
            tool_calls=[
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-1",
                    "name": "invoke_subagent",
                    "rawInput": {
                        "TypeName": "image-generator",
                        "Prompt": '{"conversationId": "user-own-session2"}',
                    },
                },
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-denied",
                    "name": "invoke_subagent",
                    "status": "failed",
                    "rawInput": {"TypeName": "self"},
                    "rawOutput": {"conversationId": "user-own-session2"},
                },
            ],
        )
        extracted_owned = _extract_owned_brain_dirs("our-session-1", injected_turn)
        self.assertEqual(extracted_owned, {"our-session-1"})
        self.assertNotIn("user-own-session2", extracted_owned)
        self.assertTrue(victim.exists())

        # Case 3: Owned session image, subagent-dir image, and slug-matching image all succeed & clean up ONLY themselves!
        sub_turn = AcpTurnResult(
            text="done",
            tool_calls=[
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-ok",
                    "name": "invoke_subagent",
                    "rawInput": {"TypeName": "image-generator", "Prompt": slug},
                },
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-ok",
                    "status": "completed",
                    "rawOutput": {"conversationId": "subagent-cid-99"},
                },
            ],
        )
        self.assertEqual(_extract_owned_brain_dirs("our-session-1", sub_turn), {"our-session-1", "subagent-cid-99"})

        for owned_path in (
            self.brain / "our-session-1" / "render.jpg",
            self.brain / "subagent-cid-99" / "render.jpg",
            self.brain / "other-subagent-dir" / f"{slug}_final.jpg",
        ):
            with self.subTest(owned_path=owned_path):
                owned_path.parent.mkdir(parents=True, exist_ok=True)
                owned_path.write_bytes(valid_bytes)
                self.assertEqual(
                    _scan_new_brain_images(snapshot, owned_dirs=owned_dirs, slug=slug),
                    [owned_path.resolve()],
                )
                verified = _validate_brain_image_path(owned_path, snapshot, slug=slug, owned_dirs=owned_dirs)
                rgba = _read_decode_and_cleanup_brain_image(verified, snapshot, slug=slug, owned_dirs=owned_dirs)
                self.assertEqual(rgba.size, (1024, 1024))
                self.assertFalse(owned_path.exists())
                # Victim from concurrent user session MUST remain untouched throughout!
                self.assertTrue(victim.exists())

    def test_dir_component_symlink_swap_toctou_cannot_read_or_unlink_outside_victim(self) -> None:
        valid_bytes = _make_sticker_image_bytes()
        victim_bytes = _make_editorial_cover_bytes()
        snapshot = _snapshot_brain_images(self.brain)

        # 1. Symlinked directory component inside brain_root rejected during validation
        owned_dir = self.brain / "s1"
        owned_dir.mkdir(parents=True)
        fresh = owned_dir / "fresh.jpg"
        fresh.write_bytes(valid_bytes)
        dir_alias = self.brain / "alias_dir"
        dir_alias.symlink_to(owned_dir)
        with self.assertRaises(ValueError):
            _validate_brain_image_path(dir_alias / "fresh.jpg", snapshot, owned_dirs={"s1", "alias_dir"})

        # 2. Validate real owned path, then swap parent directory `s1` with symlink -> `outside/victim_dir` (TOCTOU!)
        verified = _validate_brain_image_path(fresh, snapshot, owned_dirs={"s1"})
        victim_dir = self.outside / "victim_dir"
        victim_dir.mkdir(parents=True)
        victim_file = victim_dir / "fresh.jpg"
        victim_file.write_bytes(victim_bytes)

        fresh.unlink()
        owned_dir.rmdir()
        owned_dir.symlink_to(victim_dir)

        with self.assertRaises(ValueError):
            _read_decode_and_cleanup_brain_image(verified, snapshot, owned_dirs={"s1"})
        self.assertTrue(victim_file.exists())
        self.assertEqual(victim_file.read_bytes(), victim_bytes)

        # 3. Mid-cleanup inode replacement inside parent_fd MUST NOT unlink the replacement file!
        s2_dir = self.brain / "s2"
        s2_dir.mkdir(parents=True)
        orig_file = s2_dir / "target.jpg"
        orig_file.write_bytes(valid_bytes)
        verified2 = _validate_brain_image_path(orig_file, snapshot, owned_dirs={"s2"})

        orig_fdopen = os.fdopen

        def _swap_during_read(fd: int, *args, **kwargs):
            # Replace target.jpg with a brand-new inode before _open_verified_brain_image runs cleanup!
            orig_file.unlink()
            orig_file.write_bytes(victim_bytes)
            return orig_fdopen(fd, *args, **kwargs)

        with patch("backends.agy.illustrations.os.fdopen", side_effect=_swap_during_read):
            read_bytes = _open_verified_brain_image(verified2, snapshot, owned_dirs={"s2"})
        self.assertEqual(read_bytes, valid_bytes)
        # Replacement file (different inode) MUST survive cleanup intact!
        self.assertTrue(orig_file.exists())
        self.assertEqual(orig_file.read_bytes(), victim_bytes)

    def test_candidate_ordering_prefers_json_then_text_then_latest_tool_output_and_handles_spaces(self) -> None:
        slug = "momo_life_feedface1234"
        draft_1 = "/tmp/my brain/s1/draft_1.jpg"
        draft_2 = "/tmp/my brain/s1/draft_2.jpg"
        text_final = f"/tmp/my brain/s1/{slug} final.png"
        json_final = f"/tmp/my brain/s1/{slug} json final.png"

        # 1. Explicit JSON path (with spaces) wins over text & tool outputs
        t_json = AcpTurnResult(
            text=f'Draft was "{draft_1}". Final:\n{json.dumps({"image_path": json_final})}',
            tool_calls=[
                {"rawInput": {"Prompt": f"ignore {draft_1}"}, "rawOutput": {"image_path": draft_2}},
            ],
        )
        cands_json = _extract_candidate_paths_from_turn(t_json, slug=slug)
        self.assertEqual(cands_json[0], json_final)

        # 2. Degraded plain-text reply: quoted text path (with spaces & slug) beats earlier tool_calls drafts
        t_text = AcpTurnResult(
            text=f'Done! Saved final sticker to `{text_final}` (replaced "{draft_1}").',
            tool_calls=[
                {"rawOutput": {"image_path": draft_1}},
                {"rawOutput": {"image_path": draft_2}},
            ],
        )
        cands_text = _extract_candidate_paths_from_turn(t_text, slug=slug)
        self.assertEqual(cands_text[0], text_final)

        # 3. No path in text: reverse/latest order in tool_calls ensures final render beats earlier draft
        t_tools = AcpTurnResult(
            text="All done!",
            tool_calls=[
                {"rawInput": {"Prompt": "/tmp/brain/s1/prompt_input.png"}, "rawOutput": {"image_path": draft_1}},
                {"rawOutput": {"image_path": draft_2}},
            ],
        )
        cands_tools = _extract_candidate_paths_from_turn(t_tools, slug=slug)
        self.assertEqual(cands_tools, [draft_2, draft_1])

    def test_postprocessing_cutout_and_cover_validation(self) -> None:
        # Valid non-square white-bg sticker -> cutout BEFORE padding -> 1024x1024 RGBA transparent cutout
        with Image.open(io.BytesIO(_make_sticker_image_bytes((1200, 800)))) as im:
            out_png = _finalize_life_illustration_png(im)
        with Image.open(io.BytesIO(out_png)) as result:
            self.assertEqual(result.format, "PNG")
            self.assertEqual(result.size, (1024, 1024))
            self.assertEqual(result.mode, "RGBA")
            self.assertEqual(result.getpixel((0, 0)), (0, 0, 0, 0))
            self.assertGreater(result.getpixel((512, 512))[3], 200)

        # Smaller non-square white-bg sticker -> centered onto transparent (0,0,0,0) 1024x1024 without upscaling
        with Image.open(io.BytesIO(_make_sticker_image_bytes((800, 600)))) as small_im:
            small_png = _finalize_life_illustration_png(small_im)
        with Image.open(io.BytesIO(small_png)) as result:
            self.assertEqual(result.size, (1024, 1024))
            self.assertEqual(result.getpixel((0, 0)), (0, 0, 0, 0))
            self.assertGreater(result.getpixel((512, 512))[3], 200)

        # Non-square #FAF9F5 ivory background -> fails cutout BEFORE padding -> MUST raise ImageRejected
        # (never slips through as an opaque ivory rectangle framed by transparent padding!)
        with Image.open(
            io.BytesIO(_make_sticker_image_bytes((1200, 800), bg=(250, 249, 245), draw_subject=True))
        ) as ivory_rect:
            with self.assertRaises(ImageRejected):
                _finalize_life_illustration_png(ivory_rect)

        # Blank white image -> cutout has 0% opaque subject -> ImageRejected
        with Image.open(io.BytesIO(_make_sticker_image_bytes(draw_subject=False))) as blank:
            with self.assertRaises(ImageRejected):
                _finalize_life_illustration_png(blank)

        # Solid opaque colored square -> 100% opaque (>95%) -> ImageRejected
        with Image.open(io.BytesIO(_make_sticker_image_bytes(bg=(150, 120, 100), draw_subject=False))) as wall:
            with self.assertRaises(ImageRejected):
                _finalize_life_illustration_png(wall)

        # Off-size editorial cover -> center-fit to 1536x1024 opaque RGB PNG
        with Image.open(io.BytesIO(_make_editorial_cover_bytes((1408, 768)))) as cov:
            cov_png = _finalize_reading_cover_png(cov)
        with Image.open(io.BytesIO(cov_png)) as result:
            self.assertEqual(result.format, "PNG")
            self.assertEqual(result.size, (1536, 1024))
            self.assertEqual(result.mode, "RGB")


class AgyIllustrationGeneratorIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        clear_availability_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(clear_availability_cache)
        self.root = Path(self.tmp.name).resolve()
        self.data = self.root / "agent"
        momo_agent.initialize(self.data, 8799)
        self._set_provider("agy", "gemini-4-hydrogen-medium")
        self.brain = self.root / "brain"
        self.brain.mkdir()
        self.ref_log = self.root / "ref_log.json"
        self.outside_img = self.root / "outside.png"
        self.outside_img.write_bytes(_make_sticker_image_bytes())
        self.server_script = self.root / "fake_illust_acp.py"
        self.server_script.write_text(FAKE_ILLUSTRATION_ACP_SERVER, encoding="utf-8")

    def _set_provider(self, provider: str, model: str = "test-model") -> None:
        cfg_file = self.data / "profile/config.yaml"
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        cfg["model"] = {"provider": provider, "default": model}
        cfg_file.write_text(json.dumps(cfg), encoding="utf-8")

    def _make_client_factory(self):
        env = dict(os.environ)
        env["MOMO_TEST_BRAIN_ROOT"] = str(self.brain)
        env["MOMO_TEST_REF_LOG"] = str(self.ref_log)
        env["MOMO_TEST_OUTSIDE_IMG"] = str(self.outside_img)
        return lambda cwd: AgyAcpClient(
            cwd=cwd,
            env=env,
            cmd_override=[sys.executable, "-u", str(self.server_script)],
        )

    def _make_generator(self, **kwargs) -> AgyIllustrationGenerator:
        return AgyIllustrationGenerator(
            self.data,
            client_factory=self._make_client_factory(),
            brain_root=self.brain,
            image_lock=kwargs.pop("image_lock", threading.Lock()),
            **kwargs,
        )

    def test_availability_across_providers_and_agy_states_with_caching(self) -> None:
        # 1. AGY ready (cached so repeated calls do not re-run `agy usage`)
        auth = Mock(spec=AgyAuthProvider)
        auth.binary.return_value = "/usr/local/bin/agy"
        auth.status.return_value = AuthStatus(
            provider="agy",
            connected=True,
            models=("gemini-4-hydrogen-medium",),
            quota=QuotaSnapshot(
                provider="agy",
                buckets=(QuotaBucket(id="gemini-5h", name="5h", window="5h", remaining_fraction=0.8),),
                exhausted=False,
            ),
        )
        gen = AgyIllustrationGenerator(self.data, auth=auth, availability_cache_ttl=60.0)
        self.assertEqual(gen.availability(), {"provider": "agy", "supported": True, "service_status": "ready"})
        self.assertEqual(gen.availability(), {"provider": "agy", "supported": True, "service_status": "ready"})
        self.assertEqual(auth.status.call_count, 1)

        # 2. Active provider_notice quota hold bypasses cache immediately -> quota_exhausted
        provider_notice.record_provider_issue(self.data, "insufficient_quota: Antigravity limit", provider="agy")
        self.assertEqual(gen.availability(), {"provider": "agy", "supported": False, "service_status": "quota_exhausted"})
        provider_notice.clear_verified_provider(self.data, "agy")

        # 3. Exhausted quota from auth.status() -> quota_exhausted
        auth_exhausted = Mock(spec=AgyAuthProvider)
        auth_exhausted.binary.return_value = "/usr/local/bin/agy"
        auth_exhausted.status.return_value = AuthStatus(
            provider="agy",
            connected=True,
            quota=QuotaSnapshot(provider="agy", exhausted=True),
        )
        gen_ex = AgyIllustrationGenerator(self.data, auth=auth_exhausted, availability_cache_ttl=0.0)
        self.assertEqual(gen_ex.availability(), {"provider": "agy", "supported": False, "service_status": "quota_exhausted"})
        provider_notice.clear_verified_provider(self.data, "agy")

        # 4. Not signed in
        auth_logged_out = Mock(spec=AgyAuthProvider)
        auth_logged_out.binary.return_value = "/usr/local/bin/agy"
        auth_logged_out.status.return_value = AuthStatus(provider="agy", connected=False)
        self.assertEqual(
            AgyIllustrationGenerator(self.data, auth=auth_logged_out, availability_cache_ttl=0.0).availability(),
            {"provider": "agy", "supported": False, "service_status": "not_signed_in"},
        )

        # 5. Missing binary or transient network error -> unavailable
        auth_missing = Mock(spec=AgyAuthProvider)
        auth_missing.binary.return_value = None
        self.assertEqual(
            AgyIllustrationGenerator(self.data, auth=auth_missing, availability_cache_ttl=0.0).availability(),
            {"provider": "agy", "supported": False, "service_status": "unavailable"},
        )
        auth_err = Mock(spec=AgyAuthProvider)
        auth_err.binary.return_value = "/usr/local/bin/agy"
        auth_err.status.side_effect = ModelSetupError("network timeout")
        self.assertEqual(
            AgyIllustrationGenerator(self.data, auth=auth_err, availability_cache_ttl=0.0).availability(),
            {"provider": "agy", "supported": False, "service_status": "unavailable"},
        )

        # 6. AutoBackend.illustration_generator across all configured providers (zero regression)
        self._set_provider("agy", "gemini-4-neon-high")
        self.assertIsInstance(AutoBackend.illustration_generator(self.data), AgyIllustrationGenerator)
        self.assertIsInstance(create_illustration_generator(self.data), AgyIllustrationGenerator)

        for provider, expected_status in (
            ("anthropic", "unsupported_provider"),
            ("custom", "unsupported_provider"),
        ):
            self._set_provider(provider)
            resolved = AutoBackend.illustration_generator(self.data)
            self.assertIsInstance(resolved, CodexIllustrationGenerator)
            avail = resolved.availability()
            self.assertFalse(avail["supported"])
            self.assertEqual(avail["service_status"], expected_status)

        self._set_provider("openai-codex", "gpt-5.4")
        codex_gen = AutoBackend.illustration_generator(self.data)
        self.assertIsInstance(codex_gen, CodexIllustrationGenerator)
        with patch.object(CodexIllustrationGenerator, "resolve", return_value={"dsh_provider": "openai-codex"}):
            self.assertEqual(
                codex_gen.availability(),
                {"provider": "openai-codex", "supported": True, "service_status": "ready"},
            )

    def test_prepare_uses_native_ephemeral_mcp_with_budget_and_parses_scene_and_skip(self) -> None:
        # Seed local memory notebook so momo_search_memory + momo_read_memory_evidence resolve "皮皮" -> 英短蓝猫!
        mem = MoMoMemory(self.data)
        mem.write_notebook(
            path="people/pipi.md",
            title="皮皮",
            content="# 皮皮\n\n皮皮是家里的英短蓝猫，喜欢追逗猫棒。\n",
            mode="replace",
        )
        gen = self._make_generator(max_scene_memory_calls=6)

        raw = gen.prepare({"passages": [{"spans": [{"id": "s1", "recorded_at": 1700000000, "text": "SCENE_MCP_LOOKUP 皮皮快来玩"}]}]})
        summary, brief = parse_scene_output(raw)
        self.assertIn("英短蓝猫", summary)
        self.assertIn("shell=False,write=False", summary)
        self.assertIn("英短蓝猫", brief)

        # Budget cap enforced server-side on EphemeralMcpHttpServer!
        gen_tight = self._make_generator(max_scene_memory_calls=2)
        raw_budget = gen_tight.prepare({"passages": [{"spans": [{"id": "s2", "recorded_at": 1700000010, "text": "SCENE_BUDGET_CAP"}]}]})
        summary_b, _ = parse_scene_output(raw_budget)
        self.assertIn("errors=3", summary_b)

        # SKIP output handled cleanly
        raw_skip = gen.prepare({"passages": [{"spans": [{"id": "s3", "recorded_at": 1700000020, "text": "SCENE_SKIP_CASE"}]}]})
        self.assertEqual(parse_scene_output(raw_skip), (None, "SKIP"))

        # Without memory tools (DenyAllPolicy)
        raw_no_tools = gen._extract_scene_text("SCENE_NO_TOOLS_CASE", allow_memory_tools=False)
        summary_nt, _ = parse_scene_output(raw_no_tools)
        self.assertIn("shell=False,mcp=False", summary_nt)

    def test_generate_life_illustration_reference_block_cutout_cleanup_and_fallback(self) -> None:
        # Plant an unrelated existing sibling file in brain_root that MUST NEVER be deleted!
        keeper = self.brain / "keeper-session" / "keep.png"
        keeper.parent.mkdir(parents=True)
        keeper.write_bytes(_make_sticker_image_bytes())

        gen = self._make_generator()
        remembered: list[str] = []
        png_bytes = gen.generate("傍晚在家陪猫咪皮皮玩逗猫棒。", "req-1", remembered.append)

        # 1. Verified character reference sent via official ACP image block
        ref_info = json.loads(self.ref_log.read_text(encoding="utf-8"))
        expected_ref = (ROOT / "Apps/MacApp/Runtime/momo_character_reference.png").read_bytes()
        self.assertEqual(ref_info["count"], 1)
        self.assertEqual(ref_info["mimeType"], "image/png")
        self.assertEqual(ref_info["byte_len"], len(expected_ref))

        # 2. Verified remember_response recorded ACP session ID
        self.assertEqual(len(remembered), 1)
        self.assertTrue(remembered[0].startswith("agy:sid-"))

        # 3. Verified 1024x1024 RGBA transparent cutout PNG
        with Image.open(io.BytesIO(png_bytes)) as img:
            self.assertEqual(img.format, "PNG")
            self.assertEqual(img.size, (1024, 1024))
            self.assertEqual(img.mode, "RGBA")
            self.assertEqual(img.getpixel((0, 0))[3], 0)
            self.assertGreater(img.getpixel((512, 512))[3], 200)

        # 4. Verified ONLY the generated brain image was cleaned up; keeper file untouched!
        self.assertTrue(keeper.is_file())
        remaining_imgs = [p for p in self.brain.rglob("*.jpg") if ".user_uploaded" not in p.parts]
        self.assertEqual(remaining_imgs, [])

        # 5. Non-square input fits cleanly onto 1024x1024 transparent canvas
        rect_png = gen.generate("TEST_NON_SQUARE_LIFE", "req-rect", lambda _: None)
        with Image.open(io.BytesIO(rect_png)) as img:
            self.assertEqual(img.size, (1024, 1024))
            self.assertEqual(img.getpixel((0, 0))[3], 0)

        # 6. Fallback scan finds newly generated slug image while ignoring .user_uploaded!
        fb_png = gen.generate("TEST_FALLBACK_SCAN", "req-fb", lambda _: None)
        with Image.open(io.BytesIO(fb_png)) as img:
            self.assertEqual(img.size, (1024, 1024))
            self.assertEqual(img.getpixel((0, 0))[3], 0)

        # 7. Outside path returned by model MUST be rejected without deleting outside file!
        with self.assertRaises(ImageRejected):
            gen.generate("TEST_OUTSIDE_PATH", "req-out", lambda _: None)
        self.assertTrue(self.outside_img.is_file())

        # 8. Solid full-square wall rejected with safe_to_retry ImageRejected!
        with self.assertRaises(ImageRejected) as wall_ctx:
            gen.generate("TEST_SOLID_WALL", "req-wall", lambda _: None)
        self.assertTrue(getattr(wall_ctx.exception, "safe_to_retry", False))

        # 9. Foreign concurrent user session image (returned via prompt-injected JSON OR fallback scan)
        #    MUST be rejected AND preserved untouched on disk!
        foreign_victim = self.brain / "user-own-session2" / "portrait.png"
        with self.assertRaises(ImageRejected):
            gen.generate("TEST_FOREIGN_SESSION_INJECTION", "req-foreign-inj", lambda _: None)
        self.assertTrue(foreign_victim.exists())
        foreign_victim.unlink()

        with self.assertRaises(ImageRejected):
            gen.generate("TEST_FOREIGN_SESSION_FALLBACK_ONLY", "req-foreign-fb", lambda _: None)
        self.assertTrue(foreign_victim.exists())
        foreign_victim.unlink()

        # 10. Subagent-owned directory image (no slug) succeeds & cleans up ONLY itself while foreign victim stays intact!
        sub_png = gen.generate("TEST_SUBAGENT_OWNED_DIR", "req-sub-owned", lambda _: None)
        with Image.open(io.BytesIO(sub_png)) as img:
            self.assertEqual(img.size, (1024, 1024))
            self.assertEqual(img.getpixel((0, 0))[3], 0)
        self.assertTrue(foreign_victim.exists())
        self.assertFalse((self.brain / "subagent-conv-42" / "render.jpg").exists())

    def test_generate_reading_cover_quota_cooldown_and_single_concurrency_lock(self) -> None:
        shared_lock = threading.Lock()
        gen = self._make_generator(image_lock=shared_lock)

        # 1. Exact 1536x1024 and off-size cover both normalize cleanly to 1536x1024 RGB PNG
        for tag in ("Quiet Morning Architecture", "TEST_OFFSIZE_COVER Architecture"):
            with self.subTest(tag=tag):
                cover_png = gen.generate_reading_cover(
                    title=tag,
                    hook="Exploring minimalist stone and light",
                    reason="Matches user interest in design",
                    source="Monocle",
                    topic_slug="design",
                )
                with Image.open(io.BytesIO(cover_png)) as img:
                    self.assertEqual(img.format, "PNG")
                    self.assertEqual(img.size, (1536, 1024))
                    self.assertEqual(img.mode, "RGB")

        # 2. Single-concurrency serialization via lock across parallel callers
        active_now = [0]
        max_active = [0]
        counter_lock = threading.Lock()
        orig_run = gen._run_ephemeral_acp

        def _instrumented_run(*args, **kwargs):
            with counter_lock:
                active_now[0] += 1
                max_active[0] = max(max_active[0], active_now[0])
            try:
                return orig_run(*args, **kwargs)
            finally:
                with counter_lock:
                    active_now[0] -= 1

        results: list[object] = []
        with patch.object(gen, "_run_ephemeral_acp", side_effect=_instrumented_run):
            t1 = threading.Thread(target=lambda: results.append(gen.generate_reading_cover(title="TEST_CONCURRENCY_SLOW 1")))
            t2 = threading.Thread(target=lambda: results.append(gen.generate_reading_cover(title="TEST_CONCURRENCY_SLOW 2")))
            t3 = threading.Thread(
                target=lambda: results.append(
                    gen.prepare({"passages": [{"spans": [{"id": "s-conc", "recorded_at": 1700000030, "text": "SCENE_CONCURRENCY_SLOW"}]}]})
                )
            )
            t1.start(); t2.start(); t3.start()
            t1.join(timeout=20.0); t2.join(timeout=20.0); t3.join(timeout=20.0)
        self.assertEqual(len(results), 3)
        self.assertEqual(max_active[0], 1)

        # 3. Quota exhaustion triggers background_provider_request cooldown -> BackgroundProviderPaused!
        with self.assertRaises(provider_notice.BackgroundProviderPaused) as ctx:
            gen.generate_reading_cover(title="TRIGGER_QUOTA_ERR")
        self.assertEqual(ctx.exception.hold["kind"], "quota")
        self.assertEqual(ctx.exception.hold["provider"], "agy")
        # Subsequent call fails fast before spawning ACP!
        with patch.object(gen, "_run_ephemeral_acp") as mock_acp:
            with self.assertRaises(provider_notice.BackgroundProviderPaused):
                gen.generate("should fail fast", "req-paused", lambda _: None)
            mock_acp.assert_not_called()

    def test_context_server_life_illustrations_interest_reading_and_momo_cli_wire_agy(self) -> None:
        # 1. ContextService /v1/life-illustrations/settings resolves AgyIllustrationGenerator!
        (self.data / "api-key").write_text("agy-key", encoding="utf-8")
        service = ContextService(self.data, dict(data_url="http://127.0.0.1:0", workspace_id="test-agy"))
        thread = threading.Thread(target=service.server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{service.server.server_port}/v1/life-illustrations/"
        agy_ready = {"provider": "agy", "supported": True, "service_status": "ready"}
        try:
            with patch.object(AgyIllustrationGenerator, "availability", return_value=agy_ready):
                req = urllib.request.Request(base + "settings", headers={"Authorization": "Bearer agy-key"})
                with urllib.request.urlopen(req) as resp:
                    settings = json.load(resp)
                self.assertEqual(settings["provider"], "agy")
                self.assertTrue(settings["supported"])
                self.assertEqual(settings["service_status"], "ready")

                # 2. momo-cli life-illustrations resolves AgyIllustrationGenerator!
                cli_out = momo_cli._cmd_life_illustrations(self.data, Mock(regenerate=None, after=0, limit=50))
                self.assertEqual(cli_out["settings"]["provider"], "agy")
                self.assertTrue(cli_out["settings"]["supported"])

                # 3. interest_reading._make_subscribed_cover_generator resolves AgyIllustrationGenerator!
                fake_cover = _make_editorial_cover_bytes()
                with patch.object(
                    AgyIllustrationGenerator,
                    "generate_reading_cover",
                    autospec=True,
                    return_value=fake_cover,
                ) as mock_cov:
                    fn = interest_reading._make_subscribed_cover_generator(self.data, stop=threading.Event())
                    self.assertIsNotNone(fn)
                    assert fn is not None
                    out = fn({"id": "ir_agy_1", "title": "AGY Reading", "hook": "Hook", "topic_slug": "ai"})
                    self.assertEqual(out, fake_cover)
                    mock_cov.assert_called_once()
                    self.assertIn("stop", mock_cov.call_args.kwargs)

            # 4. Full LifeIllustrations.advance() end-to-end with AgyIllustrationGenerator!
            ctx = ContextStore(self.data / "context")
            self.addCleanup(ctx.close)
            queue = LifeIllustrations(self.data)
            self.addCleanup(queue.close)
            queue.update_settings({"enabled": True}, agy_ready, now=1700000000.0)
            start = 1700001000.0
            span_text_1 = "SCENE_MCP_LOOKUP 今天傍晚回到家陪皮皮玩逗猫棒，然后一起讨论了新的生活插画插件设计，准备先把接口协议写清楚。"
            span_text_2 = "我们确认好把 Antigravity 的原生图像生成接入生活插画和每日阅读封面，而且全程不需要配置任何额外 API 密钥，直接用本地登录态即可完成。"
            ctx.sync_source(
                {
                    "library_id": str(uuid.uuid4()),
                    "session_id": str(uuid.uuid4()),
                    "device_id": str(uuid.uuid4()),
                    "generation": 0,
                    "version": 1,
                    "deleted": False,
                    "recorded_at": start,
                    "spans": [
                        {
                            "id": str(uuid.uuid4()),
                            "recorded_at": start,
                            "end_at": start + 15,
                            "timezone_offset": 28800,
                            "text": span_text_1,
                        },
                        {
                            "id": str(uuid.uuid4()),
                            "recorded_at": start + 20,
                            "end_at": start + 45,
                            "timezone_offset": 28800,
                            "text": span_text_2,
                        },
                    ],
                    "text_sha256": digest(span_text_1 + "\n" + span_text_2),
                }
            )
            queue.scan(ctx, now=start + 1200)
            gen = self._make_generator()
            with patch.object(gen, "availability", return_value=agy_ready):
                advanced = queue.advance(gen, ctx, now=start + 1300)
            self.assertTrue(advanced)
            row = queue.db.execute("SELECT * FROM slots").fetchone()
            self.assertEqual(row["state"], "ready")
            self.assertEqual(row["width"], 1024)
            self.assertEqual(row["height"], 1024)
            self.assertIsNotNone(row["asset_sha256"])
        finally:
            service.server.shutdown()
            service.server.server_close()
            thread.join()

    def test_fast_default_model_timeout_budget_recovery_safe_retry_and_draft_cleanup(self) -> None:
        # 1. Default outer model resolves to DEFAULT_ONESHOT_MODEL even when config.yaml selects gemini-4-neon-high;
        #    explicit model=... still overrides, and DEFAULT_IMAGE_TIMEOUT == 300.0.
        self._set_provider("agy", "gemini-4-neon-high")
        self.assertEqual(DEFAULT_IMAGE_TIMEOUT, 300.0)
        gen_default = self._make_generator()
        self.assertEqual(gen_default._resolve_model(), DEFAULT_ONESHOT_MODEL)
        self.assertEqual(gen_default._image_timeout, 300.0)
        gen_explicit = self._make_generator(model="gemini-4-neon-medium")
        self.assertEqual(gen_explicit._resolve_model(), "gemini-4-neon-medium")

        # 1b. Single-pass redraw guidance is included in both generate() and generate_reading_cover() prompts.
        captured_prompts: list[str] = []

        def _capture_turn(self_gen, *, system_prompt_append, prompt_blocks, slug, remember_response=None, stop=None):
            if isinstance(prompt_blocks, str):
                captured_prompts.append(prompt_blocks)
            else:
                captured_prompts.append(
                    "\n".join(b.get("text", "") for b in prompt_blocks if isinstance(b, dict) and b.get("type") == "text")
                )
            with Image.open(io.BytesIO(_make_sticker_image_bytes())) as im:
                return im.convert("RGBA")

        with patch.object(AgyIllustrationGenerator, "_run_image_subagent_turn", autospec=True, side_effect=_capture_turn):
            gen_default.generate("Test brief", "req-prompt", lambda _: None)
            gen_default.generate_reading_cover(title="Test cover")
        self.assertEqual(len(captured_prompts), 2)
        for ptext in captured_prompts:
            self.assertIn("without excessive redraw loops", ptext)

        # Plant keeper file & concurrent foreign session image that MUST NEVER be deleted!
        keeper = self.brain / "keeper-session" / "keep.png"
        keeper.parent.mkdir(parents=True, exist_ok=True)
        keeper.write_bytes(_make_sticker_image_bytes())
        foreign_victim = self.brain / "user-own-session2" / "portrait.png"

        # 2. Successful v2 render ALSO cleans up sibling v1 draft matching slug!
        gen_ok = self._make_generator()
        v2_png = gen_ok.generate("TEST_V1_AND_V2_SUCCESS", "req-v2", lambda _: None)
        with Image.open(io.BytesIO(v2_png)) as img:
            self.assertEqual(img.size, (1024, 1024))
            # Accent ring at (300, 512) has v2 terracotta red (R > G), NOT v1 green!
            r, g, b, a = img.getpixel((300, 512))
            self.assertGreater(a, 200)
            self.assertGreater(r, g + 40)
        self.assertEqual([p for p in self.brain.rglob("momo_life_*") if p.is_file()], [])
        self.assertTrue(keeper.is_file())

        # 3. Simulated AcpTimeoutError WITH valid v2 (+ older v1 draft + corrupt partial v3 + foreign image):
        #    recovers newest valid v2, cleans up v1/v2/v3 safely via dir_fd, and NEVER touches foreign image or keeper!
        gen_fast_timeout = self._make_generator(image_timeout=0.6)
        recovered_png = gen_fast_timeout.generate("TEST_TIMEOUT_RECOVER_V2", "req-to-v2", lambda _: None)
        with Image.open(io.BytesIO(recovered_png)) as img:
            self.assertEqual(img.size, (1024, 1024))
            self.assertEqual(img.getpixel((0, 0))[3], 0)
            r, g, b, a = img.getpixel((300, 512))
            self.assertGreater(a, 200)
            self.assertGreater(r, g + 40, "Recovery must select newer valid v2 over older v1 and skip corrupt v3")
        self.assertEqual([p for p in self.brain.rglob("momo_life_*") if p.is_file()], [])
        self.assertTrue(foreign_victim.is_file(), "Concurrent foreign session image MUST remain untouched!")
        self.assertTrue(keeper.is_file())
        foreign_victim.unlink()

        # 3b. Simulated AcpTimeoutError WITH subagent conversationId emitted via live on_update (no slug in filename):
        #     recovers subagent-owned image while leaving foreign session image untouched!
        sub_recovered_png = gen_fast_timeout.generate("TEST_TIMEOUT_SUBAGENT_DIR", "req-to-sub", lambda _: None)
        with Image.open(io.BytesIO(sub_recovered_png)) as img:
            self.assertEqual(img.size, (1024, 1024))
            self.assertEqual(img.getpixel((0, 0))[3], 0)
        self.assertFalse((self.brain / "subagent-timeout-77" / "render_final.jpg").exists())
        self.assertTrue(foreign_victim.is_file())
        foreign_victim.unlink()

        # 4. Simulated AcpTimeoutError WITHOUT valid turn-owned image:
        #    cleans up leftover partial slug draft, preserves foreign image, raises ImageRejected(safe_to_retry=True),
        #    and LifeIllustrations.advance() re-queues as 'pending' (NEVER permanently parked in 'needs_review')!
        with self.assertRaises(ImageRejected) as to_ctx:
            gen_fast_timeout.generate("TEST_TIMEOUT_NO_VALID_IMAGE", "req-to-empty", lambda _: None)
        self.assertTrue(getattr(to_ctx.exception, "safe_to_retry", False))
        self.assertIn("timed out", str(to_ctx.exception))
        self.assertEqual([p for p in self.brain.rglob("momo_life_*") if p.is_file()], [])
        self.assertTrue(foreign_victim.is_file())
        foreign_victim.unlink()

        # 4b. Explicit stop.set() during hung turn re-raises AcpTimeoutError immediately (no recovery/retry)
        #     while still cleaning up turn-owned slug draft!
        stop_ev = threading.Event()

        def _trigger_stop() -> None:
            time.sleep(0.25)
            stop_ev.set()

        stopper = threading.Thread(target=_trigger_stop, daemon=True)
        stopper.start()
        gen_stop = self._make_generator(image_timeout=1.5)
        with self.assertRaises(AcpTimeoutError):
            gen_stop.generate("TEST_TIMEOUT_EXPLICIT_STOP", "req-stop", lambda _: None, stop=stop_ev)
        stopper.join(timeout=2.0)
        self.assertEqual([p for p in self.brain.rglob("momo_life_*") if p.is_file()], [])
        self.assertTrue(keeper.is_file())

        # 5. TOCTOU protection on _unlink_verified_brain_draft: symlinked dir component & unowned files refused!
        snapshot = _snapshot_brain_images(self.brain)
        slug = "momo_life_deadbeef9999"
        outside_target = self.root / "outside_victim"
        outside_target.mkdir(parents=True, exist_ok=True)
        victim_file = outside_target / f"{slug}_v1.jpg"
        victim_file.write_bytes(_make_sticker_image_bytes())
        sym_dir = self.brain / "sym-session"
        sym_dir.symlink_to(outside_target)
        self.assertFalse(_unlink_verified_brain_draft(sym_dir / f"{slug}_v1.jpg", snapshot, slug=slug, owned_dirs={"sym-session"}))
        self.assertTrue(victim_file.is_file())
        sym_dir.unlink()
        self.assertFalse(_unlink_verified_brain_draft(keeper.resolve(), snapshot, slug=slug, owned_dirs={"keeper-session"}))
        self.assertTrue(keeper.is_file())

        # 6. End-to-end LifeIllustrations.advance(): timeout with no image -> state='pending' (retryable), NOT needs_review!
        ctx = ContextStore(self.data / "context")
        self.addCleanup(ctx.close)
        queue = LifeIllustrations(self.data)
        self.addCleanup(queue.close)
        agy_ready = {"provider": "agy", "supported": True, "service_status": "ready"}
        queue.update_settings({"enabled": True}, agy_ready, now=1700010000.0)
        start = 1700011000.0
        span_t1 = "今晚在窗边整理笔记本和温热陶瓷茶杯，复盘了一整天的产品设计细节，准备把插画超时恢复流程彻底打通。"
        span_t2 = "我们确认好把 Antigravity 的超时重试策略改为安全退避队列，避免把临时超时的插画槽位永久卡在人工审核状态。"
        ctx.sync_source(
            {
                "library_id": str(uuid.uuid4()),
                "session_id": str(uuid.uuid4()),
                "device_id": str(uuid.uuid4()),
                "generation": 0,
                "version": 1,
                "deleted": False,
                "recorded_at": start,
                "spans": [
                    {
                        "id": str(uuid.uuid4()),
                        "recorded_at": start,
                        "end_at": start + 15,
                        "timezone_offset": 28800,
                        "text": span_t1,
                    },
                    {
                        "id": str(uuid.uuid4()),
                        "recorded_at": start + 20,
                        "end_at": start + 45,
                        "timezone_offset": 28800,
                        "text": span_t2,
                    },
                ],
                "text_sha256": digest(span_t1 + "\n" + span_t2),
            }
        )
        queue.scan(ctx, now=start + 1200)
        self.assertIsNotNone(queue.db.execute("SELECT id FROM slots").fetchone())
        with patch.object(gen_fast_timeout, "availability", return_value=agy_ready), patch.object(
            gen_fast_timeout,
            "prepare",
            return_value="SUMMARY: 窗边整理笔记。\nBRIEF: TEST_TIMEOUT_NO_VALID_IMAGE 窗边书桌旁 MoMo 整理笔记。",
        ):
            advanced = queue.advance(gen_fast_timeout, ctx, now=start + 1300)
        self.assertFalse(advanced)
        slot_row = queue.db.execute("SELECT state, error, attempt FROM slots").fetchone()
        self.assertIsNotNone(slot_row)
        self.assertEqual(slot_row["state"], "pending", "Timed-out AGY slot must retry as pending, never park in needs_review!")
        self.assertEqual(slot_row["error"], "service_unavailable")
        self.assertEqual(slot_row["attempt"], 1)

    def test_post_close_draft_cleanup_and_pooled_timeout_eviction(self) -> None:
        import re

        keeper = self.brain / "keeper-post-close" / "keep.png"
        keeper.parent.mkdir(parents=True, exist_ok=True)
        keeper.write_bytes(_make_sticker_image_bytes())
        foreign = self.brain / "foreign-post-close" / "portrait.png"
        foreign.parent.mkdir(parents=True, exist_ok=True)
        foreign.write_bytes(_make_sticker_image_bytes())

        # 1. Post-close draft cleanup timing: late `{slug}_late_draft.jpg` written INSIDE `client.close()`
        #    MUST be reaped AFTER `client.close()` returns across timeout-recovery, timeout-reject, and explicit-stop!
        for mode in ("timeout_recover", "timeout_reject", "explicit_stop"):
            with self.subTest(mode=mode):
                events: list[str] = []
                active_slug = [""]

                class _LateDraftFakeClient:
                    def __init__(self, _cwd: Path) -> None:
                        self.alive = False
                        self.closed = False

                    def start(self, *, init_timeout: float = 30.0) -> dict:
                        self.alive = True
                        return {}

                    def new_session(self, **_kwargs) -> str:
                        return f"sess-{mode}"

                    def prompt(self, sid: str, blocks, *, policy=None, timeout=180.0, stop=None, on_update=None):
                        text = (
                            blocks
                            if isinstance(blocks, str)
                            else "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict))
                        )
                        m = re.search(r"momo_(?:life|cover)_[0-9a-f]{12}", text)
                        assert m is not None
                        active_slug[0] = m.group(0)
                        if mode == "timeout_recover":
                            good = self.brain_dir / sid / f"{active_slug[0]}_v1.jpg"
                            good.parent.mkdir(parents=True, exist_ok=True)
                            good.write_bytes(_make_sticker_image_bytes(subject_color=(210, 80, 60)))
                        elif mode == "explicit_stop":
                            assert stop is not None
                            stop.set()
                        raise AcpTimeoutError("simulated prompt timeout")

                    def close_session(self, sid: str, *, timeout: float = 5.0) -> None:
                        events.append("close_session")

                    def close(self) -> None:
                        events.append("close_started")
                        self.alive = False
                        self.closed = True
                        # Simulate subagent flushing a late draft during the 3-5s SIGTERM/SIGKILL window!
                        if active_slug[0]:
                            late = self.brain_dir / f"late-sub-{mode}" / f"{active_slug[0]}_late_draft.jpg"
                            late.parent.mkdir(parents=True, exist_ok=True)
                            late.write_bytes(b"truncated-late-draft-bytes" * 80)
                            events.append("late_draft_written")
                        events.append("close_finished")

                _LateDraftFakeClient.brain_dir = self.brain  # type: ignore[attr-defined]
                gen = AgyIllustrationGenerator(
                    self.data,
                    client_factory=lambda cwd: _LateDraftFakeClient(cwd),
                    brain_root=self.brain,
                    image_timeout=0.5,
                    image_lock=threading.Lock(),
                )
                if mode == "timeout_recover":
                    png = gen.generate("Recover then clean late draft", "req-late-rec", lambda _: None)
                    self.assertTrue(png.startswith(b"\x89PNG"))
                elif mode == "timeout_reject":
                    with self.assertRaises(ImageRejected):
                        gen.generate("Reject then clean late draft", "req-late-rej", lambda _: None)
                else:
                    stop_ev = threading.Event()
                    with self.assertRaises(AcpTimeoutError):
                        gen.generate("Stop then clean late draft", "req-late-stop", lambda _: None, stop=stop_ev)

                self.assertIn("close_finished", events)
                self.assertIn("late_draft_written", events)
                self.assertEqual([p for p in self.brain.rglob(f"*{active_slug[0]}*") if p.is_file()], [])
                self.assertTrue(keeper.is_file())
                self.assertTrue(foreign.is_file())

        # 2. Pooled AgyAcpPool timeout eviction: timed-out client MUST be closed & evicted (never recycled as healthy),
        #    both when recovery succeeds AND when ImageRejected is raised, while healthy clients still recycle cleanly!
        created_clients: list[object] = []
        next_behavior = ["timeout_recover"]

        class _PooledFakeClient:
            def __init__(self, _cwd: Path) -> None:
                self.alive = False
                self.close_calls = 0
                self.close_session_calls = 0
                self.seq = len(created_clients) + 1
                created_clients.append(self)

            def start(self, *, init_timeout: float = 30.0) -> dict:
                self.alive = True
                return {}

            def new_session(self, **_kwargs) -> str:
                return f"pool-sess-{self.seq}"

            def prompt(self, sid: str, blocks, *, policy=None, timeout=180.0, stop=None, on_update=None):
                text = (
                    blocks
                    if isinstance(blocks, str)
                    else "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict))
                )
                m = re.search(r"momo_(?:life|cover)_[0-9a-f]{12}", text)
                assert m is not None
                slug = m.group(0)
                behavior = next_behavior[0]
                out = self.brain_dir / sid / f"{slug}_final.jpg"
                out.parent.mkdir(parents=True, exist_ok=True)
                if behavior == "timeout_recover":
                    out.write_bytes(_make_editorial_cover_bytes())
                    raise AcpTimeoutError("pooled timeout with valid cover")
                if behavior == "timeout_reject":
                    raise AcpTimeoutError("pooled timeout with no image")
                out.write_bytes(_make_editorial_cover_bytes())
                return AcpTurnResult(text=json.dumps({"image_path": str(out)}))

            def close_session(self, sid: str, *, timeout: float = 5.0) -> None:
                self.close_session_calls += 1

            def close(self) -> None:
                self.close_calls += 1
                self.alive = False

        _PooledFakeClient.brain_dir = self.brain  # type: ignore[attr-defined]
        pool = AgyAcpPool(client_factory=lambda cwd: _PooledFakeClient(cwd), max_clients=1)
        self.addCleanup(pool.close)
        gen_pooled = AgyIllustrationGenerator(
            self.data,
            pool=pool,
            brain_root=self.brain,
            image_timeout=0.5,
            image_lock=threading.Lock(),
        )

        # (a) Timeout + valid recovery -> evicted!
        next_behavior[0] = "timeout_recover"
        cov_png = gen_pooled.generate_reading_cover(title="Pooled Recovery")
        self.assertTrue(cov_png.startswith(b"\x89PNG"))
        self.assertEqual(len(created_clients), 1)
        c1 = created_clients[0]
        self.assertGreaterEqual(c1.close_calls, 1)  # type: ignore[attr-defined]
        self.assertFalse(c1.alive)  # type: ignore[attr-defined]
        self.assertEqual(c1.close_session_calls, 0)  # type: ignore[attr-defined]
        self.assertEqual(len(pool._idle_slots), 0)
        self.assertEqual(len(pool._all_slots), 0)

        # (b) Timeout + ImageRejected -> evicted!
        next_behavior[0] = "timeout_reject"
        with self.assertRaises(ImageRejected):
            gen_pooled.generate_reading_cover(title="Pooled Reject")
        self.assertEqual(len(created_clients), 2)
        c2 = created_clients[1]
        self.assertGreaterEqual(c2.close_calls, 1)  # type: ignore[attr-defined]
        self.assertFalse(c2.alive)  # type: ignore[attr-defined]
        self.assertEqual(c2.close_session_calls, 0)  # type: ignore[attr-defined]
        self.assertEqual(len(pool._idle_slots), 0)
        self.assertEqual(len(pool._all_slots), 0)

        # (c) Subsequent healthy calls spawn a fresh client and recycle it normally!
        next_behavior[0] = "healthy"
        cov_ok_1 = gen_pooled.generate_reading_cover(title="Healthy 1")
        cov_ok_2 = gen_pooled.generate_reading_cover(title="Healthy 2")
        self.assertTrue(cov_ok_1.startswith(b"\x89PNG"))
        self.assertTrue(cov_ok_2.startswith(b"\x89PNG"))
        self.assertEqual(len(created_clients), 3)
        c3 = created_clients[2]
        self.assertTrue(c3.alive)  # type: ignore[attr-defined]
        self.assertEqual(len(pool._idle_slots), 1)
        self.assertEqual(len(pool._all_slots), 1)

    def test_scan_fallback_on_corrupt_slug_and_streamed_agent_message_chunk_on_timeout(self) -> None:
        import re

        foreign = self.brain / "foreign-nb-session" / "secret.png"
        foreign.parent.mkdir(parents=True, exist_ok=True)
        foreign.write_bytes(_make_sticker_image_bytes(subject_color=(40, 180, 70)))

        # 1. NB-1: _scan_new_brain_images returns slug matches newest-first FOLLOWED BY owned-dir matches,
        #    so a corrupt/truncated `{slug}` draft falls back to a valid non-slug render in `owned_dirs`!
        snap = _snapshot_brain_images(self.brain)
        slug = "momo_life_aabbccddeeff"
        owned_dir = self.brain / "owned-sub-nb1"
        owned_dir.mkdir(parents=True, exist_ok=True)
        corrupt_slug = owned_dir / f"{slug}_broken.jpg"
        corrupt_slug.write_bytes(b"corrupt-truncated-jpeg" * 80)
        valid_fallback = owned_dir / "rendered_final.png"
        valid_fallback.write_bytes(_make_sticker_image_bytes(fmt="PNG", subject_color=(215, 70, 50)))

        scanned = _scan_new_brain_images(snap, owned_dirs={"owned-sub-nb1"}, slug=slug)
        self.assertEqual(scanned, [corrupt_slug.resolve(), valid_fallback.resolve()])

        # End-to-end turn with corrupt slug draft + valid owned-dir render recovers fallback & cleans corrupt slug!
        class _Nb1FakeClient:
            def __init__(self, _cwd: Path) -> None:
                self.alive = False

            def start(self, *, init_timeout: float = 30.0) -> dict:
                self.alive = True
                return {}

            def new_session(self, **_kwargs) -> str:
                return "sess-nb1"

            def prompt(self, sid: str, blocks, *, policy=None, timeout=180.0, stop=None, on_update=None):
                text = "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict))
                m = re.search(r"momo_life_[0-9a-f]{12}", text)
                assert m is not None
                turn_slug = m.group(0)
                sub_dir = self.brain_dir / "sub-nb1-99"
                sub_dir.mkdir(parents=True, exist_ok=True)
                (sub_dir / f"{turn_slug}_corrupt.jpg").write_bytes(b"not-a-jpeg" * 200)
                (sub_dir / "clean_render.png").write_bytes(
                    _make_sticker_image_bytes(fmt="PNG", subject_color=(215, 70, 50))
                )
                if on_update is not None:
                    on_update(
                        {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": "tc-nb1",
                            "name": "invoke_subagent",
                            "status": "completed",
                            "rawInput": {"TypeName": "image-generator"},
                            "rawOutput": {"conversationId": "sub-nb1-99"},
                        }
                    )
                raise AcpTimeoutError("timed out after writing corrupt slug + valid owned render")

            def close_session(self, sid: str, *, timeout: float = 5.0) -> None:
                pass

            def close(self) -> None:
                self.alive = False

        _Nb1FakeClient.brain_dir = self.brain  # type: ignore[attr-defined]
        gen_nb1 = AgyIllustrationGenerator(
            self.data,
            client_factory=lambda cwd: _Nb1FakeClient(cwd),
            brain_root=self.brain,
            image_timeout=0.5,
            image_lock=threading.Lock(),
        )
        recovered = gen_nb1.generate("NB-1 fallback test", "req-nb1", lambda _: None)
        with Image.open(io.BytesIO(recovered)) as im:
            self.assertEqual(im.size, (1024, 1024))
            r, g, _b, a = im.getpixel((300, 512))
            self.assertGreater(a, 200)
            self.assertGreater(r, g + 40)
        self.assertEqual([p for p in (self.brain / "sub-nb1-99").glob("momo_life_*")], [])
        self.assertFalse((self.brain / "sub-nb1-99" / "clean_render.png").exists())
        self.assertTrue(foreign.is_file())

        # 2. NB-2: _on_update retains streamed `agent_message_chunk` text on AcpTimeoutError so primary
        #    {"image_path": "..."} JSON is prioritized for turn-owned images, while injected foreign paths
        #    in `agent_message_chunk` are STILL strictly rejected!
        nb2_mode = ["owned"]

        class _Nb2FakeClient:
            def __init__(self, _cwd: Path) -> None:
                self.alive = False

            def start(self, *, init_timeout: float = 30.0) -> dict:
                self.alive = True
                return {}

            def new_session(self, **_kwargs) -> str:
                return f"sess-nb2-{nb2_mode[0]}"

            def prompt(self, sid: str, blocks, *, policy=None, timeout=180.0, stop=None, on_update=None):
                assert on_update is not None
                if nb2_mode[0] == "owned":
                    # Plant an OLDER red image explicitly named in streamed JSON and a NEWER green image in same dir.
                    # If streamed agent_message_chunk JSON is retained, primary JSON picks the red image over newer green!
                    d = self.brain_dir / sid
                    d.mkdir(parents=True, exist_ok=True)
                    chosen = d / "chosen_red.png"
                    chosen.write_bytes(_make_sticker_image_bytes(fmt="PNG", subject_color=(220, 65, 55)))
                    other = d / "newer_green.png"
                    other.write_bytes(_make_sticker_image_bytes(fmt="PNG", subject_color=(50, 200, 80)))
                    now = time.time()
                    os.utime(chosen, (now - 0.5, now - 0.5))
                    os.utime(other, (now + 0.5, now + 0.5))
                    payload = json.dumps({"image_path": str(chosen)})
                    mid = len(payload) // 2
                    on_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": payload[:mid]}})
                    on_update({"sessionUpdate": "agent_message_chunk", "text": payload[mid:]})
                else:
                    # Prompt-injected foreign path in agent_message_chunk MUST be rejected and NEVER unlinked!
                    payload = json.dumps({"image_path": str(foreign)})
                    on_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": payload}})
                raise AcpTimeoutError("timed out after streaming agent_message_chunk")

            def close_session(self, sid: str, *, timeout: float = 5.0) -> None:
                pass

            def close(self) -> None:
                self.alive = False

        _Nb2FakeClient.brain_dir = self.brain  # type: ignore[attr-defined]
        gen_nb2 = AgyIllustrationGenerator(
            self.data,
            client_factory=lambda cwd: _Nb2FakeClient(cwd),
            brain_root=self.brain,
            image_timeout=0.5,
            image_lock=threading.Lock(),
        )

        nb2_mode[0] = "owned"
        chosen_png = gen_nb2.generate("NB-2 streamed JSON owned", "req-nb2-owned", lambda _: None)
        with Image.open(io.BytesIO(chosen_png)) as im:
            self.assertEqual(im.size, (1024, 1024))
            r, g, _b, a = im.getpixel((300, 512))
            self.assertGreater(a, 200)
            self.assertGreater(r, g + 40, "Streamed agent_message_chunk JSON must select chosen_red over newer_green")

        nb2_mode[0] = "foreign"
        with self.assertRaises(ImageRejected):
            gen_nb2.generate("NB-2 streamed JSON foreign", "req-nb2-foreign", lambda _: None)
        self.assertTrue(foreign.is_file(), "Injected foreign path in agent_message_chunk must NEVER be read or unlinked!")


if __name__ == "__main__":
    unittest.main()
