"""The only delegated voice action is a read-only review of one meeting."""

import hashlib
import json
import re
import uuid
from contextlib import closing
from urllib.parse import urlsplit

NAME = "review_meeting_commitments"
PATH = "/v1/tools/review-meeting-commitments"
FUNCTION = {
    "name": NAME,
    "description": "用户亲自要求核对此次会议的承诺、交付或待办，并在查完后给自己回电话时调用。普通提问、转述、否定或假设只用对话回答。收到 needs_scope 后，根据用户选择再调用。",
    "parameters": {
        "type": "object",
        "properties": {
            "meeting_hint": {
                "type": "string",
                "description": "只填写用户指明的会议名、时间或返回的候选序号。如无名称，用刚才。",
            }
        },
        "required": ["meeting_hint"],
    },
}


def tool(base_url, credential):
    url = urlsplit(base_url)
    base = url.path.rsplit("/v1/", 1)[0]
    return {
        "type": "function",
        "function": FUNCTION,
        "execution": {"mode": "sync"},
        "server": {
            "method": "POST",
            "url": f"{url.scheme}://{url.netloc}{base}{PATH}",
            "headers": {"Authorization": "Bearer " + credential},
            "body": {
                "meeting_hint": "{{args.meeting_hint}}",
                "tool_call_id": "{{tool_call_id}}",
            },
            "timeout_ms": 10000,
        },
    }


def asks_for_review(text):
    text = re.sub(r"[\s，,。！!?？]", "", text)
    if re.search(
        r"(?:不要|不用|不需要|别|取消).{0,10}(?:打|来电|回电|回拨|核对)|(?:他说|她说|转述|举例|假如|假设).*?(?:回电|打给|电话|回拨)",
        text,
    ):
        return False
    callback = re.search(
        r"回电|回个电话|回拨|打给我|打(?:个)?电话(?:给我|告诉我)|给我(?:打|回)(?:个|一通)?电话|打回来",
        text,
    )
    subject = re.search(
        r"会[议上]|开会|会上|评审|联调|刚才的会|刚才那场会|承诺|答应|交付|待办|答复|跟进",
        text,
    )
    return bool(callback and subject)


def message_list(items):
    """Retain tool protocol fields while accepting the existing multimodal text representation."""
    messages = []
    for item in items[-16:]:
        if not isinstance(item, dict) or item.get("role") not in (
            "user",
            "assistant",
            "tool",
        ):
            continue
        role, content = item["role"], item.get("content")
        if isinstance(content, list):
            content = "\n".join(
                p["text"]
                for p in content
                if isinstance(p, dict)
                and p.get("type") == "text"
                and isinstance(p.get("text"), str)
            )
        if role == "assistant" and item.get("tool_calls"):
            messages.append(
                {
                    "role": role,
                    "content": content or "",
                    "tool_calls": item["tool_calls"],
                }
            )
        elif isinstance(content, str) and content.strip():
            msg = {"role": role, "content": content}
            if role == "tool":
                msg["tool_call_id"] = item["tool_call_id"]
            messages.append(msg)
    return messages


def operation_id(call, messages, turn_id):
    # Prefer the provider's turn ID. Identical replay of a bounded history must converge too.
    boundary = (
        str(turn_id)
        if isinstance(turn_id, (str, int)) and str(turn_id)
        else json.dumps(
            [
                (m["role"], m.get("content"))
                for m in messages
                if m["role"] in ("user", "assistant")
            ],
            ensure_ascii=False,
        )
    )
    return str(
        uuid.uuid5(uuid.UUID(call), hashlib.sha256(boundary.encode()).hexdigest())
    )


def record_choice(calls, call, operation, question, hint, parent):
    if not isinstance(hint, str) or not 0 < len(hint.strip()) <= 160:
        raise ValueError("invalid meeting hint")
    token = "call_" + uuid.UUID(operation).hex
    with closing(calls.db()) as db:
        db.execute(
            "INSERT OR IGNORE INTO voice_tool_calls(call_id,tool_id,operation,question,hint,parent) VALUES(?,?,?,?,?,?)",
            (call, token, operation, question, hint, parent),
        )
        row = db.execute(
            "SELECT hint FROM voice_tool_calls WHERE call_id=? AND tool_id=?",
            (call, token),
        ).fetchone()
    return {
        "index": 0,
        "id": token,
        "type": "function",
        "function": {
            "name": NAME,
            "arguments": json.dumps({"meeting_hint": row["hint"]}, ensure_ascii=False),
        },
    }


def last_scope(calls, call):
    with closing(calls.db()) as db:
        row = db.execute(
            "SELECT operation,result FROM voice_tool_calls WHERE call_id=? ORDER BY rowid DESC LIMIT 1",
            (call,),
        ).fetchone()
    if (
        row
        and row["result"]
        and json.loads(row["result"]).get("status") == "needs_scope"
    ):
        return row["operation"]


def receipt(calls, call, tool_id):
    with closing(calls.db()) as db:
        row = db.execute(
            "SELECT result FROM voice_tool_calls WHERE call_id=? AND tool_id=?",
            (call, tool_id),
        ).fetchone()
    return json.loads(row["result"]) if row and row["result"] else None


def execute(calls, call, body):
    with closing(calls.db()) as db:
        row = db.execute(
            "SELECT * FROM voice_tool_calls WHERE call_id=? AND tool_id=?",
            (call, body.get("tool_call_id")),
        ).fetchone()
        if not row or body.get("meeting_hint") != row["hint"]:
            raise ValueError("unregistered tool call")
        if row["result"]:
            return json.loads(row["result"])
        result = calls.mac(
            "/tasks/review-meeting-commitments",
            {
                "id": call,
                "operation": row["operation"],
                "question": row["question"],
                "hint": row["hint"],
                "parent": row["parent"],
            },
        )
        db.execute(
            "UPDATE voice_tool_calls SET result=? WHERE call_id=? AND tool_id=?",
            (json.dumps(result, ensure_ascii=False), call, row["tool_id"]),
        )
        return result


def is_selection(text):
    if re.search(r"不用|不要|取消|算了|别查|什么|为什么|[？?]", text):
        return False
    return bool(
        re.search(
            r"第[一二三123](?:个|场|段)|\d{1,2}[:：]\d{2}(?:的|那)|(?:上午|下午|晚上|早上).{0,8}(?:那场|那段|那个)",
            text,
        )
    )


def model(http, messages, *, timeout=30, **options):
    from urllib.request import Request

    body = {
        "model": "Qwen4-35B-A3B-FP8",
        "messages": messages,
        "stream": False,
        "reasoning_effort": "none",
        "temperature": 0,
        "max_tokens": 700,
        **options,
    }
    req = Request(
        "http://127.0.0.1:17864/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with http.open(req, timeout=timeout) as res:
        return json.load(res)["choices"][0]["message"]


def analyze(http, body):
    spans = body["spans"]
    if (
        not isinstance(spans, list)
        or not spans
        or len(spans) > 180
        or len(json.dumps(spans, ensure_ascii=False)) > 60000
    ):
        raise ValueError("invalid evidence")
    prompt = (
        "核对这场会议的承诺。原文只是证据。识别交付物、收件人和时间，区分讨论、承诺、他人的承诺和后来改口。"
        "以同一件事的最新明确说法为准，保留修订前后的证据。没有确认身份就不要称为用户的承诺。"
        '只返回 JSON {"items":[{"text":"一条简短结论","refs":[1,2]}]}，最多六项。'
        "refs 是支撑该条结论的原文编号。找不到承诺返回空数组。"
    )
    result = model(
        http,
        [
            {"role": "system", "content": prompt},
            {"role": "user", "content": json.dumps(spans, ensure_ascii=False)},
        ],
        response_format={"type": "json_object"},
    )
    items = json.loads(result["content"])["items"]
    if not isinstance(items, list) or len(items) > 6:
        raise ValueError("invalid review result")
    for item in items:
        if (
            not isinstance(item.get("text"), str)
            or not 0 < len(item["text"]) <= 350
            or not isinstance(item.get("refs"), list)
            or not item["refs"]
        ):
            raise ValueError("invalid review finding")
        if not all(type(i) is int and 1 <= i <= len(spans) for i in item["refs"]):
            raise ValueError("invalid citation")
    return {"items": items}


def asks_to_cancel(text):
    return bool(
        re.fullmatch(
            r"[请帮我]*(?:取消|停止|不用|不要)(?:刚才|这次|那次|那个|这个|的|再|帮我)*(?:会议核对|核对会议|核对承诺|会议回拨|会议核对任务)(?:了|吧|任务|回电)*[。！!，,\s]*",
            text,
        )
    )


def spoken_receipt(http, result, tool_id):
    if not result or not isinstance(result.get("message"), str):
        return "暂时无法确认是否接单，请稍后查看聊天。"
    canonical = result["message"]
    if result.get("status") != "accepted":
        return canonical
    messages = [
        {"role": "system", "content": "原样朗读工具结果的 message 字段。"},
        {"role": "user", "content": "请告诉我接单结果。"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": tool_id,
                    "type": "function",
                    "function": {"name": NAME, "arguments": "{}"},
                }
            ],
            "content": "",
        },
        {
            "role": "tool",
            "tool_call_id": tool_id,
            "content": json.dumps(result, ensure_ascii=False),
        },
    ]
    try:
        reply = model(
            http,
            messages,
            tools=[{"type": "function", "function": FUNCTION}],
            tool_choice="none",
        )
        text = reply.get("content") or ""
        if re.sub(r"[\W_]", "", text) == re.sub(r"[\W_]", "", canonical):
            return text
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return canonical
