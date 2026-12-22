"""Shared CommonMark `momo-choices` block scanner and host grant-token security helpers.

Single source of truth imported by:
- `Apps/MacApp/Runtime/conversation_store.py` (authoritative server-side card_kind + excerpts)
- `Apps/MacApp/Runtime/backends/agy/policies.py` (escalation card formatting + model sanitization)
- `Apps/MacApp/Context/life_pulse.py` (proactive engagement parsing & prompt redaction)
- `Apps/MacApp/Context/chat_feedback*.py` (feedback ledger & preference learning redaction)

All fenced-block scanning uses line-level CommonMark state tracking aligned with
`Apps/iPhoneApp/Features/Assistant/Rendering/Web/vendor/marked.js` and `chat-core.js:parseChoiceSpec`
rather than flat regex matching (`CODING_STANDARDS.md §6`).
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any

# ── Single-Source Message Reaction Taxonomy (shared by conversation_store & chat_feedback) ──

POSITIVE_LEARNING_REACTIONS: frozenset[str] = frozenset({"thumbs_up", "heart", "spark"})
NEGATIVE_LEARNING_REACTIONS: frozenset[str] = frozenset({"thumbs_down"})
SOCIAL_ONLY_REACTIONS: frozenset[str] = frozenset({"smile"})
LEARNING_REACTIONS: frozenset[str] = POSITIVE_LEARNING_REACTIONS | NEGATIVE_LEARNING_REACTIONS
SUPPORTED_MESSAGE_REACTIONS: frozenset[str] = LEARNING_REACTIONS | SOCIAL_ONLY_REACTIONS

# ── Host Grant-Token & Action-Confirm Security Helpers ────────────────────────

CONFIRM_PREFIX_LITERAL = "我确认授权执行这一项："
ACTION_CONFIRM_ID_PREFIX = "action-confirm-"
HOST_GRANT_TOKEN_RE = re.compile(r"(我确认授权执行这一项：\s*)\[#[0-9a-f]{12}\]")
RAW_GRANT_TAG_RE = re.compile(r"\[#[0-9a-f]{12}\]")


def make_action_confirm_card_id(grant_ids: Sequence[str]) -> str:
    """Derive a stable, host-owned explicit card ID (`action-confirm-<12hex>`) without exposing raw grant IDs."""
    material = ",".join(str(gid).strip() for gid in grant_ids if str(gid).strip())
    digest = hashlib.sha256(f"action-confirm:{material}".encode("utf-8")).hexdigest()[:12]
    return f"{ACTION_CONFIRM_ID_PREFIX}{digest}"


def is_action_confirm_card_key(card_key: str | None, card_id: str | None = None) -> bool:
    """Return True when `card_key` or `card_id` uses the host-owned `action-confirm-*` namespace."""
    for candidate in (card_key, card_id):
        if candidate and str(candidate).strip().lower().startswith(ACTION_CONFIRM_ID_PREFIX):
            return True
    return False


def is_action_confirm_text(text: Any) -> bool:
    """Return True when `text` contains the host confirmation prefix or a raw `[#<12hex>]` grant tag."""
    if not text:
        return False
    raw = str(text)
    return CONFIRM_PREFIX_LITERAL in raw or bool(RAW_GRANT_TAG_RE.search(raw))


def contains_action_confirm_marker(text: Any) -> bool:
    """Return True when `text` contains any live or redacted host authorization marker."""
    if not text:
        return False
    raw = str(text)
    return is_action_confirm_text(raw) or "[#redacted]" in raw


def value_contains_action_confirm(value: Any, *, include_redacted: bool = False) -> bool:
    """Recursively scan strings, dicts, and lists for host confirmation markers."""
    check = contains_action_confirm_marker if include_redacted else is_action_confirm_text
    if isinstance(value, str):
        return check(value)
    if isinstance(value, dict):
        return any(
            value_contains_action_confirm(k, include_redacted=include_redacted)
            or value_contains_action_confirm(v, include_redacted=include_redacted)
            for k, v in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(value_contains_action_confirm(item, include_redacted=include_redacted) for item in value)
    return False


def redact_grant_tokens(text: str | None) -> str:
    """Redact host `[#<12hex>]` grant tags (both prefixed and standalone) into `[#redacted]`."""
    raw = str(text or "")
    if not raw:
        return raw
    redacted = HOST_GRANT_TOKEN_RE.sub(r"\1[#redacted]", raw)
    if "[#" in redacted:
        redacted = RAW_GRANT_TAG_RE.sub("[#redacted]", redacted)
    return redacted


def sanitize_prompt_grant_text(text: str | None) -> str:
    """Strip host confirmation prefixes and redact `[#<12hex>]` tokens before embedding text in LLM prompts."""
    raw = redact_grant_tokens(text)
    if not raw:
        return ""
    cleaned = raw.replace(CONFIRM_PREFIX_LITERAL, "")
    cleaned = " ".join(cleaned.split()).strip()
    return cleaned


# ── CommonMark Line-Level Fenced Code Block Scanner ───────────────────────────

_MD_ANY_CONTAINER_PREFIX_RE = re.compile(r"^(?:[ \t]*(?:>[ \t]?|(?:[-*+]|\d{1,9}[.)])[ \t]+))*[ \t]*")
_MD_LIST_MARKER_RE = re.compile(r"^([-*+]|\d{1,9}[.)])([ \t]+|$)")
_OPENING_FENCE_RE = re.compile(r"^(`{3,}|~{3,})[ \t]*(.*)$")
_CM_BACKSLASH_ESC_RE = re.compile(r"\\([!\"#$%&'()*+,\-./:;<=>?@\[\\\]^_`{|}~])")


@dataclass(frozen=True)
class FencedBlock:
    """One fenced code block emitted by the CommonMark line-level scanner."""

    start_line: int
    end_line: int  # exclusive line index
    orig_lines: tuple[str, ...]
    body_lines: tuple[str, ...]
    prefix: str
    fence_char: str
    fence_len: int
    info: str
    raw_lang: str
    decoded_lang: str
    valid_non_choice_indent: bool
    bq_depth: int

    @property
    def is_momo_choice(self) -> bool:
        return self.decoded_lang == "momo-choices"

    @property
    def is_momo_choice_or_prefixed(self) -> bool:
        return self.decoded_lang in ("momo-choices", "language-momo-choices")


def leading_indent_columns(text: str) -> tuple[int, str]:
    """Return `(indent_columns, rest)` measuring spaces and 4-column CommonMark tab stops."""
    cols = 0
    pos = 0
    n = len(text)
    while pos < n and text[pos] in (" ", "\t"):
        if text[pos] == "\t":
            cols += 4 - (cols % 4)
        else:
            cols += 1
        pos += 1
    return cols, text[pos:]


def normalize_fence_lang(info: str) -> tuple[str, str]:
    """Return `(raw_lang_token, decoded_lang_token)` aligned with `vendor/marked.js` info-string handling.

    Applies CommonMark backslash unescaping (`momo\\-choices` -> `momo-choices`) without HTML-entity
    decoding so `momo&#45;choices` is never misclassified as `language-momo-choices`.
    """
    raw_token = (info or "").strip().split(None, 1)[0] if (info or "").strip() else ""
    if not raw_token:
        return "", ""
    decoded = _CM_BACKSLASH_ESC_RE.sub(r"\1", raw_token).strip().lower()
    return raw_token.lower(), decoded


def _strip_all_blockquotes(line: str) -> tuple[int, str, str]:
    """Strip all valid CommonMark leading `>` markers; return `(depth, prefix, rest)`."""
    depth = 0
    pos = 0
    n = len(line)
    while pos < n:
        cols, after_ws = leading_indent_columns(line[pos:])
        if cols > 3 or not after_ws.startswith(">"):
            break
        gt_idx = line.find(">", pos)
        pos = gt_idx + 1
        if pos < n and line[pos] in (" ", "\t"):
            pos += 1
        depth += 1
    return depth, line[:pos], line[pos:]


def _visual_column_advance(text: str, start_col: int) -> int:
    col = start_col
    for ch in text:
        if ch == "\t":
            col += 4 - (col % 4)
        else:
            col += 1
    return col


def strip_blockquote_depth(line: str, depth: int) -> tuple[bool, str]:
    """Strip up to `depth` leading Markdown blockquote `>` markers; returns `(matched_depth, rest)`."""
    rest = line
    matched = 0
    while matched < depth:
        m = re.match(r"^[ \t]*>[ \t]?", rest)
        if not m:
            return False, line
        rest = rest[m.end() :]
        matched += 1
    return True, rest


def _leading_ws_from_col(text: str, start_col: int) -> tuple[int, int, str]:
    """Advance over leading spaces/tabs from `start_col`; return `(ws_chars, end_col, rest)`."""
    col = start_col
    idx = 0
    n = len(text)
    while idx < n and text[idx] in (" ", "\t"):
        if text[idx] == "\t":
            col += 4 - (col % 4)
        else:
            col += 1
        idx += 1
    return idx, col, text[idx:]


def _strip_strict_containers(line: str, base_indent_cols: int = 0) -> tuple[str, int, str, int]:
    """Strip CommonMark blockquote/list containers honoring `base_indent_cols` from enclosing list items.

    Returns `(prefix, content_col, rest, allowed_base_col)` where a fenced opener is valid iff
    `content_col <= allowed_base_col + 3`.
    """
    _bq_depth, bq_prefix, _after_bq = _strip_all_blockquotes(line)
    pos = len(bq_prefix)
    rel_col = 0
    allowed_base = max(0, int(base_indent_cols))
    n = len(line)
    while pos < n:
        ws_chars, ws_end_col, rest = _leading_ws_from_col(line[pos:], rel_col)
        if ws_end_col > allowed_base + 3:
            return line[:pos], ws_end_col, rest, allowed_base
        if rest.startswith(">"):
            pos += ws_chars + 1
            gt_end_col = ws_end_col + 1
            if pos < n and line[pos] == " ":
                pos += 1
                rel_col = 0
            elif pos < n and line[pos] == "\t":
                tab_stop = gt_end_col + (4 - (gt_end_col % 4))
                pos += 1
                rel_col = max(0, tab_stop - gt_end_col - 1)
            else:
                rel_col = 0
            allowed_base = 0
            continue
        m_list = _MD_LIST_MARKER_RE.match(rest)
        if m_list and m_list.group(2):
            marker = m_list.group(1)
            sep = m_list.group(2)
            marker_end_col = ws_end_col + len(marker)
            sep_end_col = _visual_column_advance(sep, marker_end_col)
            sep_width = sep_end_col - marker_end_col
            if sep_width >= 5:
                # CommonMark: >=5 columns after list marker is an indented code block inside the item.
                prefix_end = pos + ws_chars + len(marker) + 1
                return line[:prefix_end], sep_end_col, rest[m_list.end() :], marker_end_col + 1
            pos += ws_chars + m_list.end()
            rel_col = sep_end_col
            allowed_base = sep_end_col
            continue
        return line[:pos], ws_end_col, rest, allowed_base
    return line[:pos], rel_col, "", allowed_base


def match_fence_opener(
    line: str,
    *,
    allow_any_indent_for_choice: bool = False,
    base_indent_cols: int = 0,
) -> tuple[str, str, int, str, str, str, bool] | None:
    """Parse a Markdown fenced code block opener line following CommonMark rules.

    Returns `(prefix, fence_char, fence_len, info, raw_lang, decoded_lang, valid_non_choice_indent)`.
    - In strict mode (`allow_any_indent_for_choice=False`, aligned with `marked.js`), any fence requires
      `indent_cols <= allowed_base_col + 3` after valid container markers (`>`, list markers). Top-level
      lines indented by 4+ spaces or a leading tab are indented code blocks and never open a fence, while
      nested sub-lists, blockquotes, and fences inside active list items inherit `base_indent_cols`.
    - In defense-in-depth sanitizer mode (`allow_any_indent_for_choice=True`), `momo-choices` openers
      also match at arbitrary indentation.
    """
    strict_prefix, content_col, strict_rest, allowed_base = _strip_strict_containers(
        line,
        base_indent_cols=base_indent_cols,
    )
    m_strict_open = _OPENING_FENCE_RE.match(strict_rest)
    if m_strict_open and content_col <= allowed_base + 3:
        fence_str = m_strict_open.group(1)
        fence_char = fence_str[0]
        info = m_strict_open.group(2)
        if not (fence_char == "`" and "`" in info):
            raw_lang, decoded_lang = normalize_fence_lang(info)
            return strict_prefix, fence_char, len(fence_str), info, raw_lang, decoded_lang, True

    if allow_any_indent_for_choice:
        m_any = _MD_ANY_CONTAINER_PREFIX_RE.match(line)
        any_prefix = m_any.group(0) if m_any else ""
        any_rest = line[len(any_prefix) :]
        m_any_open = _OPENING_FENCE_RE.match(any_rest)
        if m_any_open:
            fence_str = m_any_open.group(1)
            fence_char = fence_str[0]
            info = m_any_open.group(2)
            if not (fence_char == "`" and "`" in info):
                raw_lang, decoded_lang = normalize_fence_lang(info)
                if decoded_lang in ("momo-choices", "language-momo-choices"):
                    return any_prefix, fence_char, len(fence_str), info, raw_lang, decoded_lang, False

    return None


def scan_fenced_blocks(
    markdown: str | None,
    *,
    defense_in_depth: bool = False,
) -> list[FencedBlock]:
    """Scan CommonMark fenced code blocks line-by-line, tracking outer fences, list indents, and blockquotes."""
    raw = str(markdown or "")
    if not raw:
        return []
    lines = raw.splitlines()
    blocks: list[FencedBlock] = []
    # Active list-item content columns per blockquote depth: list of (bq_depth, content_col).
    list_stack: list[tuple[int, int]] = []
    idx = 0
    total = len(lines)
    while idx < total:
        line = lines[idx]
        line_bq, _bq_prefix, after_bq = _strip_all_blockquotes(line)
        if not after_bq.strip():
            # Blank lines (including bare `>`) do not pop active list items at matching/shallower depth.
            while list_stack and list_stack[-1][0] > line_bq:
                list_stack.pop()
            idx += 1
            continue

        while list_stack and list_stack[-1][0] > line_bq:
            list_stack.pop()
        line_indent, line_rest = leading_indent_columns(after_bq)
        while list_stack and list_stack[-1][0] == line_bq and list_stack[-1][1] > line_indent:
            list_stack.pop()
        current_base_col = list_stack[-1][1] if (list_stack and list_stack[-1][0] == line_bq) else 0

        # Check if this line starts one or more nested list items (e.g. `- item`, `1. item`, `- ```momo-choices`).
        scan_col = line_indent
        scan_rest = line_rest
        item_base_col = current_base_col
        while scan_col <= item_base_col + 3:
            m_list = _MD_LIST_MARKER_RE.match(scan_rest)
            if not m_list:
                break
            marker = m_list.group(1)
            sep = m_list.group(2)
            after_marker = scan_rest[m_list.end() :]
            marker_end_col = scan_col + len(marker)
            if not sep or not after_marker.strip():
                content_col = marker_end_col + 1
                next_col_base = content_col
            else:
                sep_end_col = _visual_column_advance(sep, marker_end_col)
                # CommonMark: >4 spaces after list marker means indented code inside list, content col = marker + 1.
                if (sep_end_col - marker_end_col) >= 5:
                    content_col = marker_end_col + 1
                    next_col_base = sep_end_col
                else:
                    content_col = sep_end_col
                    next_col_base = content_col
            list_stack.append((line_bq, content_col))
            item_base_col = content_col
            sub_indent, sub_rest = leading_indent_columns(after_marker)
            scan_col = next_col_base + sub_indent
            scan_rest = sub_rest

        opened = match_fence_opener(
            line,
            allow_any_indent_for_choice=defense_in_depth,
            base_indent_cols=current_base_col,
        )
        if opened is None:
            idx += 1
            continue

        prefix, fence_char, fence_len, info, raw_lang, decoded_lang, valid_non_choice = opened
        is_choice = (
            decoded_lang in ("momo-choices", "language-momo-choices")
            if defense_in_depth
            else decoded_lang == "momo-choices"
        )
        if not is_choice and not valid_non_choice:
            idx += 1
            continue

        bq_depth = prefix.count(">")
        fence_base_col = list_stack[-1][1] if (list_stack and list_stack[-1][0] == bq_depth) else 0
        closing_re = re.compile(rf"^{re.escape(fence_char)}{{{fence_len},}}[ \t]*$")
        start_line = idx
        orig_lines: list[str] = [line]
        body_lines: list[str] = []
        idx += 1
        while idx < total:
            cur = lines[idx]
            if bq_depth > 0:
                ok_bq, inner = strip_blockquote_depth(cur, bq_depth)
                if not ok_bq:
                    break
            else:
                inner = cur
            close_indent, close_rest = leading_indent_columns(inner)
            if fence_base_col > 0 and close_rest and close_indent < fence_base_col and not defense_in_depth:
                # Non-blank line dedented past active list-item content column terminates the list item & fence.
                break
            if (defense_in_depth or close_indent <= fence_base_col + 3) and closing_re.match(close_rest):
                orig_lines.append(cur)
                idx += 1
                break
            if defense_in_depth and not is_choice:
                # Defense-in-depth sanitizer mode: never allow a non-choice fence state to swallow a line
                # whose container-stripped decoded info string opens a `momo-choices` block.
                nested = match_fence_opener(cur, allow_any_indent_for_choice=True)
                if nested is not None and nested[5] in ("momo-choices", "language-momo-choices"):
                    break
            orig_lines.append(cur)
            body_lines.append(inner)
            idx += 1

        blocks.append(
            FencedBlock(
                start_line=start_line,
                end_line=idx,
                orig_lines=tuple(orig_lines),
                body_lines=tuple(body_lines),
                prefix=prefix,
                fence_char=fence_char,
                fence_len=fence_len,
                info=info,
                raw_lang=raw_lang,
                decoded_lang=decoded_lang,
                valid_non_choice_indent=valid_non_choice,
                bq_depth=bq_depth,
            )
        )
    return blocks


# ── `chat-core.js:parseChoiceSpec`-Aligned Card Validation & Extraction ───────


def normalize_choice_spec(raw_body: str) -> dict[str, Any] | None:
    """Validate a `momo-choices` JSON body using the exact validity rules of `chat-core.js:parseChoiceSpec`.

    Returns the parsed raw dict only when the client WebView would actually render a card for it,
    preventing invalid/non-card JSON blocks from shifting positional `card-0`, `card-1` indices.
    """
    body = str(raw_body or "").strip()
    if not body:
        return None
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None

    raw_options = parsed.get("options") if isinstance(parsed.get("options"), list) else []
    options: list[dict[str, str]] = []
    for entry in raw_options:
        if len(options) >= 12:
            break
        if isinstance(entry, str):
            label = entry.strip()
            if label:
                options.append({"label": label, "reply": label, "disposition": ""})
        elif isinstance(entry, dict):
            label = str(entry.get("label") or entry.get("title") or entry.get("text") or "").strip()
            if not label:
                continue
            reply = str(entry.get("reply") or label).strip() or label
            disposition = str(entry.get("disposition") or "").strip().lower()
            options.append({"label": label, "reply": reply, "disposition": disposition})

    raw_kind = str(parsed.get("kind") or "").strip().lower()
    is_binary = raw_kind == "decision"
    if not is_binary and len(options) == 0:
        return None
    if is_binary:
        explicit_binary_reply = (
            str(parsed.get("reply") or "").strip()
            or next((opt["reply"] for opt in options if opt["disposition"] != "decline"), "")
        )
        if not explicit_binary_reply:
            return None
    return parsed


def extract_momo_choices_blocks(markdown: str | None) -> list[dict[str, Any]]:
    """Extract rendered `momo-choices` card specs in exact `marked.js` + `chat-core.js` card order."""
    raw = str(markdown or "")
    if not raw or "choices" not in raw.lower():
        return []
    specs: list[dict[str, Any]] = []
    for block in scan_fenced_blocks(raw, defense_in_depth=False):
        if not block.is_momo_choice:
            continue
        spec = normalize_choice_spec("\n".join(block.body_lines))
        if spec is not None:
            specs.append(spec)
    return specs


def strip_momo_choices_blocks(markdown: str | None) -> str:
    """Remove rendered `momo-choices` fenced blocks while keeping outer code examples intact."""
    raw = str(markdown or "")
    if not raw or "choices" not in raw.lower():
        return raw.strip()
    lines = raw.splitlines()
    blocks = [b for b in scan_fenced_blocks(raw, defense_in_depth=False) if b.is_momo_choice]
    if not blocks:
        return raw.strip()
    skip_ranges = [(b.start_line, b.end_line) for b in blocks]
    out: list[str] = []
    range_idx = 0
    for line_no, line in enumerate(lines):
        while range_idx < len(skip_ranges) and line_no >= skip_ranges[range_idx][1]:
            range_idx += 1
        if range_idx < len(skip_ranges) and skip_ranges[range_idx][0] <= line_no < skip_ranges[range_idx][1]:
            continue
        out.append(line)
    return "\n".join(out).strip()


def stash_momo_choices_blocks(markdown: str | None) -> tuple[str, list[str]]:
    """Replace rendered `momo-choices` fenced blocks with stable placeholders for safe prose rewriting."""
    raw = str(markdown or "")
    if not raw or "choices" not in raw.lower():
        return raw, []
    lines = raw.splitlines()
    blocks = [b for b in scan_fenced_blocks(raw, defense_in_depth=False) if b.is_momo_choice]
    if not blocks:
        return raw, []
    saved: list[str] = []
    out: list[str] = []
    cursor = 0
    for block in blocks:
        if block.start_line > cursor:
            out.extend(lines[cursor : block.start_line])
        idx = len(saved)
        saved.append("\n".join(block.orig_lines))
        out.append(f"__MOMO_CHOICE_BLOCK_{idx}__")
        cursor = block.end_line
    if cursor < len(lines):
        out.extend(lines[cursor:])
    return "\n".join(out), saved


def extract_choice_reply_texts(
    markdown: str | None,
    *,
    exclude_action_confirm: bool = True,
) -> list[str]:
    """Extract user reply strings declared in rendered `momo-choices` blocks (excluding host grant cards)."""
    replies: list[str] = []
    for spec in extract_momo_choices_blocks(markdown):
        kind = str(spec.get("kind") or "").strip().lower()
        explicit_id = str(spec.get("id") or spec.get("card_id") or spec.get("cardID") or "").strip()
        if exclude_action_confirm and (
            kind == "action_confirm"
            or is_action_confirm_card_key(explicit_id)
            or value_contains_action_confirm(spec, include_redacted=True)
        ):
            continue
        if kind == "decision":
            top_reply = str(spec.get("reply") or "").strip()
            if top_reply and (not exclude_action_confirm or not is_action_confirm_text(top_reply)):
                replies.append(top_reply)
        options = spec.get("options")
        if not isinstance(options, list):
            continue
        for entry in options[:12]:
            if isinstance(entry, str) and entry.strip():
                val = entry.strip()
            elif isinstance(entry, dict):
                val = str(entry.get("reply") or entry.get("label") or entry.get("title") or "").strip()
            else:
                val = ""
            if val and (not exclude_action_confirm or not is_action_confirm_text(val)):
                replies.append(val)
    return replies
