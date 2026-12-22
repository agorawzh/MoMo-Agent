"""Durable product inbox, visible messages, completion receipts and notification outbox.

DeepSeek Harness owns execution sessions.
"""
import base64
from collections.abc import Iterator
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from aiohttp import web
from conversation_events import ConversationEvents
from momo_choices_parser import (
    CONFIRM_PREFIX_LITERAL as _CONFIRM_PREFIX_LITERAL,
    HOST_GRANT_TOKEN_RE as _HOST_GRANT_TOKEN_RE,
    RAW_GRANT_TAG_RE as _RAW_GRANT_TAG_RE,
    SUPPORTED_MESSAGE_REACTIONS,
    extract_momo_choices_blocks as _parse_momo_choices_blocks,
    is_action_confirm_card_key as _is_action_confirm_card_key,
    is_action_confirm_text as _is_action_confirm_text,
    redact_grant_tokens as _redact_grant_tokens,
    strip_momo_choices_blocks as _strip_momo_choices_blocks,
    value_contains_action_confirm as _value_contains_action_confirm,
)


class ConversationConflictError(Exception):
    """Domain conflict raised by ProductStore and translated to structured JSON 409 by gateway."""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = str(code or "conflict")
        super().__init__(message or self.code)

_DELIVERABLE_DOC_TYPES = {
    '.html': 'text/html',
    '.htm': 'text/html',
    '.md': 'text/markdown',
    '.markdown': 'text/markdown',
    '.csv': 'text/csv',
    '.json': 'application/json',
    '.txt': 'text/plain',
    '.tsv': 'text/tab-separated-values',
}
_DELIVERABLE_IMAGE_TYPES = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.webp': 'image/webp',
    '.gif': 'image/gif',
    '.heic': 'image/heic',
    '.heif': 'image/heif',
    '.avif': 'image/avif',
}
_DELIVERABLE_BINARY_TYPES = {
    '.pdf': 'application/pdf',
    '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    '.pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    '.zip': 'application/zip',
    '.mp3': 'audio/mpeg',
    '.m4a': 'audio/mp4',
    '.wav': 'audio/wav',
    '.mp4': 'video/mp4',
    '.mov': 'video/quicktime',
}
# New types require an explicit reference so incidental build/media artifacts aren't sent.
_AUTO_SCAN_PRIORITY = {'.html': 0, '.htm': 0, '.md': 1, '.markdown': 1, '.csv': 2, '.png': 3, '.jpg': 3, '.jpeg': 3}
_DELIVERABLE_EXTENSIONS = _DELIVERABLE_DOC_TYPES.keys() | _DELIVERABLE_IMAGE_TYPES.keys() | _DELIVERABLE_BINARY_TYPES.keys()
_EXPLICIT_ONLY = _DELIVERABLE_EXTENSIONS - _AUTO_SCAN_PRIORITY.keys() - {'.json', '.txt'}
# Leave room below the client's 8 MiB ceiling for JSON and snapshot metadata.
_MESSAGE_PAGE_BYTES = 6 * 1024 * 1024
_DELIVERABLE_WIRE_BYTES = _MESSAGE_PAGE_BYTES - 256 * 1024
# Raw binaries up to 4 MiB (~5.33 MiB base64) stay inline for 0-RTT & older-client compatibility;
# larger deliverables up to 50 MiB (100 MiB total per message) offload to content-addressed
# /momo/v1/conversation/attachments/<sha256>.
_INLINE_FILE_BYTES = 4 * 1024 * 1024
_BINARY_FILE_BYTES = 50 * 1024 * 1024
_IMAGE_FILE_BYTES = _BINARY_FILE_BYTES
_MESSAGE_TOTAL_ATTACHMENT_BYTES = 100 * 1024 * 1024
_IGNORED_FILENAMES = frozenset({
    'memory.md', 'user.md', 'package.json', 'pnpm-lock.yaml', 'package-lock.json',
    'tsconfig.json', 'cordis.yml', 'cordis.patch.yml', 'pnpm-workspace.yaml',
})
_IGNORED_DIRNAMES = frozenset({'.git', 'node_modules', '__pycache__', '.venv', 'venv', 'attachments'})
_PATH_START = r"(?<![\w/$:.%?&=#~+-])"
_WORKSPACE_VAR = '$DSH_SUPERAGENT_MOMO_WORKSPACE'
_INLINE_CODE = re.compile(r"`([^`\r\n]+)`")
# The new formats use a dedicated path-only line (or list item), never prose,
# link labels, or a filename inferred from text inside a code block.
_DELIVERY_PREFIX = r" {0,3}(?:(?:[-*+]|\d+[.)])[ \t]+)?附件[ \t]*[：:]"
_DELIVERY_START = re.compile(_DELIVERY_PREFIX)
_DELIVERY_LINE = re.compile(
    _DELIVERY_PREFIX + r"[ \t]*(?:`([^`\r\n]+)`|\[[^\[\]\r\n]+\]\((?:<([^<>\r\n]+)>|([^\s()<>]+))\))[ \t]*"
)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_FEEDBACK_CONTEXT_MAX_CHARS = 400
_FEEDBACK_SINCE_DEFAULT_LIMIT = 500
_FEEDBACK_SINCE_MAX_LIMIT = 1000
_CONVERSATION_SCHEMA_LOCK = threading.Lock()
_CONVERSATION_SCHEMA_READY_KEYS: set[tuple[str, int, int]] = set()
_CHAT_FEEDBACK_SCHEMA_LOCK = threading.Lock()
_CHAT_FEEDBACK_SCHEMA_READY_KEYS: set[tuple[str, int, int]] = set()

_CHAT_FEEDBACK_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS chat_feedback_events(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    operation_id TEXT UNIQUE NOT NULL,
    event_type TEXT NOT NULL,
    message_id TEXT NOT NULL,
    card_key TEXT NOT NULL DEFAULT '',
    disposition TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    context_json TEXT NOT NULL,
    device_id TEXT NOT NULL DEFAULT 'local',
    created_at REAL NOT NULL,
    distilled_at REAL
);
CREATE INDEX IF NOT EXISTS chat_feedback_events_undistilled
    ON chat_feedback_events(distilled_at, seq) WHERE distilled_at IS NULL;
CREATE INDEX IF NOT EXISTS chat_feedback_events_msg
    ON chat_feedback_events(message_id, seq);
CREATE INDEX IF NOT EXISTS chat_feedback_events_created
    ON chat_feedback_events(created_at, seq);
CREATE INDEX IF NOT EXISTS chat_feedback_events_cleared_created
    ON chat_feedback_events(event_type, created_at, message_id)
    WHERE event_type='reaction_cleared';

CREATE TABLE IF NOT EXISTS chat_message_reactions(
    message_id TEXT PRIMARY KEY,
    reaction TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_message_reactions_updated
    ON chat_message_reactions(updated_at, message_id, reaction);

CREATE TABLE IF NOT EXISTS chat_choice_states(
    message_id TEXT NOT NULL,
    card_key TEXT NOT NULL,
    card_id TEXT,
    disposition TEXT NOT NULL,
    status TEXT NOT NULL,
    selected_json TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    reply_message_id TEXT,
    reply_op TEXT,
    reply_text TEXT NOT NULL DEFAULT '',
    send_reply INTEGER NOT NULL DEFAULT 0,
    operation_id TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (message_id, card_key)
);
CREATE INDEX IF NOT EXISTS chat_choice_states_updated
    ON chat_choice_states(updated_at, message_id, card_key);
CREATE INDEX IF NOT EXISTS chat_choice_states_op
    ON chat_choice_states(operation_id);

CREATE TABLE IF NOT EXISTS feedback_distill_runs(
    id TEXT PRIMARY KEY,
    through_seq INTEGER NOT NULL,
    event_count INTEGER NOT NULL,
    status TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS feedback_distill_runs_created
    ON feedback_distill_runs(created_at DESC);

CREATE TABLE IF NOT EXISTS feedback_revoked_rules(
    signature TEXT PRIMARY KEY,
    rule_text TEXT NOT NULL,
    target_file TEXT NOT NULL,
    revoked_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS feedback_preference_proposals(
    id TEXT PRIMARY KEY,
    rule_text TEXT NOT NULL,
    target_file TEXT NOT NULL,
    category TEXT NOT NULL,
    source_tag TEXT NOT NULL,
    evidence_quote TEXT NOT NULL,
    signature TEXT NOT NULL,
    status TEXT NOT NULL,
    source_priority INTEGER NOT NULL DEFAULT 40,
    bucket_topic TEXT NOT NULL DEFAULT '',
    evidence_seqs_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    decided_at REAL
);
CREATE INDEX IF NOT EXISTS feedback_proposals_status_created
    ON feedback_preference_proposals(status, created_at DESC);
CREATE INDEX IF NOT EXISTS feedback_proposals_signature
    ON feedback_preference_proposals(signature);

CREATE TABLE IF NOT EXISTS feedback_learned_rules(
    id TEXT PRIMARY KEY,
    signature TEXT UNIQUE NOT NULL,
    rule_text TEXT NOT NULL,
    target_file TEXT NOT NULL,
    category TEXT NOT NULL,
    status TEXT NOT NULL,
    source_tag TEXT NOT NULL,
    evidence_quote TEXT NOT NULL,
    hit_count INTEGER NOT NULL DEFAULT 1,
    distinct_days INTEGER NOT NULL DEFAULT 1,
    last_evidenced_at REAL NOT NULL,
    user_edited INTEGER NOT NULL DEFAULT 0,
    source_priority INTEGER NOT NULL DEFAULT 20,
    evidence_seqs_json TEXT NOT NULL DEFAULT '{}',
    bucket_topic TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS feedback_learned_rules_status_updated
    ON feedback_learned_rules(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS feedback_learned_rules_target_status
    ON feedback_learned_rules(target_file, status);
"""


def _conv_db_identity(db_path: Path) -> tuple[str, int, int] | None:
    try:
        st = os.stat(db_path)
        if st.st_size > 0:
            return (str(db_path.resolve()), st.st_dev, st.st_ino)
    except OSError:
        pass
    return None


def _resolve_conn_db_identity(
    db: sqlite3.Connection,
    db_path: str | Path | None = None,
) -> tuple[str, int, int] | None:
    if db_path is not None:
        return _conv_db_identity(Path(db_path))
    try:
        for row in db.execute("PRAGMA database_list").fetchall():
            if str(row[1]) == "main":
                file_path = str(row[2] or "").strip()
                if file_path:
                    return _conv_db_identity(Path(file_path))
                return None
    except sqlite3.Error:
        return None
    return None


def _compact_excerpt(text: str | None, *, strip_choices: bool = False, limit: int = _FEEDBACK_CONTEXT_MAX_CHARS) -> str:
    raw = str(text or "")
    if strip_choices:
        raw = _strip_momo_choices_blocks(raw)
    raw = _redact_grant_tokens(raw)
    compact = " ".join(raw.split()).strip()
    return compact[:limit]


def _classify_message_origin(run_id: str | None, source_key: str | None) -> str:
    rid = str(run_id or "")
    skey = str(source_key or "")
    if skey.startswith("dream-briefing:"):
        return "briefing"
    if skey.startswith("speaker-proposal:"):
        return "speaker_proposal"
    if rid.startswith("run_proactive_") or (skey.startswith("superagent:") and not rid.startswith("run_momo_")):
        return "proactive"
    return "chat"


def _resolve_server_card_kind(
    message_content: str | None,
    *,
    card_key: str,
    card_id: str | None,
    client_kind: str,
    reply_text: str = "",
    selected_labels: list[str] | tuple[str, ...] = (),
    unselected_labels: list[str] | tuple[str, ...] = (),
    card_title: str = "",
) -> str:
    """Authoritative server-side card_kind resolution; never downgrade or misclassify host grant cards."""
    if client_kind == "action_confirm":
        return "action_confirm"
    if _is_action_confirm_card_key(card_key, card_id):
        return "action_confirm"
    if any(
        _is_action_confirm_text(val)
        for val in (reply_text, card_title, *selected_labels, *unselected_labels)
    ):
        return "action_confirm"
    has_action_confirm_block = False
    for idx, spec in enumerate(_parse_momo_choices_blocks(message_content)):
        spec_kind = str(spec.get("kind") or "").strip().lower()
        explicit_id = str(spec.get("id") or spec.get("card_id") or spec.get("cardID") or "").strip()
        spec_is_confirm = (
            spec_kind == "action_confirm"
            or _is_action_confirm_card_key(explicit_id)
            or _value_contains_action_confirm(spec)
        )
        if spec_is_confirm:
            has_action_confirm_block = True
        computed_key = explicit_id or f"card-{idx}"
        if computed_key == card_key or (card_id and explicit_id and explicit_id == card_id):
            if spec_is_confirm:
                return "action_confirm"
            if spec_kind in ("decision", "choice"):
                return spec_kind
            return client_kind
    # Fail closed if the persisted message contains any host authorization card and card_key did not match.
    if has_action_confirm_block or _is_action_confirm_text(message_content):
        return "action_confirm"
    return client_kind


def _classify_response_shape(content: str | None) -> str:
    raw = str(content or "")
    stripped = _strip_momo_choices_blocks(raw).strip()
    if not stripped:
        return "concise"
    if "```" in stripped:
        return "code_block"
    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    if any(ln.startswith("|") and "|" in ln[1:] for ln in lines) and any(
        re.match(r"^\|?[\s:-]+\|[\s|:-]+$", ln) for ln in lines
    ):
        return "table"
    bullet_lines = sum(1 for ln in lines if re.match(r"^(?:[-*+•]|\d+[.)])\s+", ln))
    if bullet_lines >= 2:
        return "checklist"
    if any(ln.startswith(("# ", "## ", "### ")) for ln in lines):
        return "structured"
    return "detailed" if len(stripped) >= 260 else "concise"


def ensure_chat_feedback_schema(
    db: sqlite3.Connection,
    *,
    db_path: str | Path | None = None,
) -> None:
    """Idempotently create chat feedback & preference learning tables, indexes, and additive columns.

    Caches `(resolved_path, st_dev, st_ino)` in-process so hot HTTP write/maintenance opens never
    re-run DDL or `PRAGMA table_info` on an already-initialized database (`CODING_STANDARDS.md §2`).
    """
    ident = _resolve_conn_db_identity(db, db_path)
    if ident is not None:
        with _CHAT_FEEDBACK_SCHEMA_LOCK:
            if ident in _CHAT_FEEDBACK_SCHEMA_READY_KEYS:
                return
    db.executescript(_CHAT_FEEDBACK_SCHEMA_SQL)
    migrations = (
        ("chat_choice_states", "reply_op", "TEXT"),
        ("chat_choice_states", "reply_text", "TEXT NOT NULL DEFAULT ''"),
        ("chat_choice_states", "send_reply", "INTEGER NOT NULL DEFAULT 0"),
        ("feedback_preference_proposals", "source_priority", "INTEGER NOT NULL DEFAULT 40"),
        ("feedback_preference_proposals", "bucket_topic", "TEXT NOT NULL DEFAULT ''"),
        ("feedback_preference_proposals", "bucket_direction", "TEXT NOT NULL DEFAULT ''"),
        ("feedback_preference_proposals", "evidence_seqs_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("feedback_learned_rules", "source_priority", "INTEGER NOT NULL DEFAULT 20"),
        ("feedback_learned_rules", "evidence_seqs_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("feedback_learned_rules", "bucket_topic", "TEXT NOT NULL DEFAULT ''"),
        ("feedback_learned_rules", "bucket_direction", "TEXT NOT NULL DEFAULT ''"),
    )
    existing_by_table: dict[str, set[str]] = {}
    for table, col, decl in migrations:
        if table not in existing_by_table:
            existing_by_table[table] = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        if col not in existing_by_table[table]:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
            existing_by_table[table].add(col)
    final_ident = _resolve_conn_db_identity(db, db_path)
    if final_ident is not None:
        with _CHAT_FEEDBACK_SCHEMA_LOCK:
            if len(_CHAT_FEEDBACK_SCHEMA_READY_KEYS) >= 256:
                _CHAT_FEEDBACK_SCHEMA_READY_KEYS.clear()
            _CHAT_FEEDBACK_SCHEMA_READY_KEYS.add(final_ident)


def _reply_lines(text: str) -> Iterator[tuple[str, bool]]:
    fence = None
    for line in text.splitlines():
        marker = _FENCE.match(line)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = None
            yield line, False
        elif marker:
            fence = marker[1]
            yield line, False
        else:
            yield line, True


def strip_delivery_directives(text: str) -> str:
    # These are transport instructions, not clickable links in the chat transcript.
    return '\n'.join(line for line, prose in _reply_lines(text) if not (prose and _DELIVERY_START.match(line))).strip()


def _strip_path_punctuation(raw: str) -> str:
    return raw.strip().rstrip(".,;:!?)>]}\"'`，。；：！？）》】")


def _store_deliverable_asset(asset_directory: Path, payload: bytes) -> str:
    digest = hashlib.sha256(payload).hexdigest()
    asset_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = asset_directory / digest
    if target.is_file() and not target.is_symlink():
        return digest
    fd, tmp_name = tempfile.mkstemp(prefix=".asset-", dir=asset_directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return digest


def collect_deliverable_attachments(
    text: str | None,
    *,
    allowed_roots: list[Path] | tuple[Path, ...],
    extra_dirs: list[Path] | tuple[Path, ...] = (),
    source_key: str = "",
    asset_directory: Path | None = None,
    max_items: int = 4,
    max_text_bytes: int = 512_000,
    max_inline_bytes: int = _INLINE_FILE_BYTES,
    max_image_bytes: int | None = None,
    max_binary_bytes: int | None = None,
    max_total_bytes: int = _MESSAGE_TOTAL_ATTACHMENT_BYTES,
    delivery_errors: list[str] | None = None,
    delivery_cwd: Path | None = None,
    legacy_since_ns: int | None = None,
) -> list[dict] | None:
    """Resolve exact declarations; auto-discover legacy artifacts only absent explicit intent."""
    resolved_roots: list[Path] = []
    root_aliases: list[tuple[str, Path]] = []
    workspace_root = None
    for index, root in enumerate(allowed_roots):
        try:
            raw_root = Path(root)
            exp_root = raw_root.expanduser()
            r = exp_root.resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if r.is_dir():
            if index == 0:
                workspace_root = r
            if r not in resolved_roots:
                resolved_roots.append(r)
            for alias in (str(raw_root), str(exp_root), str(r)):
                if alias and not any(a == alias for a, _ in root_aliases):
                    root_aliases.append((alias.rstrip("/"), r))

    explicit_dirs: list[Path] = []
    for d in extra_dirs:
        try:
            local_dir = Path(d).expanduser().absolute()
            rd = local_dir.resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if not rd.is_dir() or rd in resolved_roots or rd in explicit_dirs:
            continue
        # An alias to another ticket (or the workspace itself) isn't a delivery root.
        for alias, root in root_aliases:
            alias_path = Path(alias).absolute()
            if local_dir.is_relative_to(alias_path) and rd == root / local_dir.relative_to(alias_path):
                explicit_dirs.append(rd)
                break

    if delivery_cwd is not None:
        # Direct chat shares the workspace, not a per-ticket output directory.
        # It can declare exact files there, but never lists or scans the workspace.
        explicit_dirs = [workspace_root] if workspace_root and delivery_cwd.absolute() in {
            Path(alias).absolute() for alias, root in root_aliases if root == workspace_root
        } else []

    explicit_files: set[Path] = set()

    def _is_allowed_file(candidate: Path, *, delivery: bool = False, legacy_path: bool = False) -> Path | None:
        try:
            rp = candidate.expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        if not rp.is_file():
            return None
        matched_root = next((r for r in resolved_roots if rp.is_relative_to(r)), None)
        if matched_root is None or rp != candidate:
            return None
        rel_parts = rp.relative_to(matched_root).parts
        if any(part.startswith('.') or part.lower() in _IGNORED_DIRNAMES for part in rel_parts[:-1]):
            return None
        if rp.name.startswith('.') or rp.name.lower() in _IGNORED_FILENAMES:
            return None
        ext = rp.suffix.lower()
        in_ticket = any(rp.is_relative_to(directory) for directory in explicit_dirs)
        if delivery:
            return rp if in_ticket and ext in _DELIVERABLE_EXTENSIONS else None
        if legacy_path:
            supported = _DELIVERABLE_EXTENSIONS - _EXPLICIT_ONLY
            return rp if ext in supported and in_ticket else None
        return rp if in_ticket and ext in _AUTO_SCAN_PRIORITY else None

    ordered_files: list[Path] = []
    seen_paths: set[Path] = set()

    def _add(p: Path | None) -> None:
        if p is not None and p not in seen_paths:
            seen_paths.add(p)
            ordered_files.append(p)

    def _note(problem: str) -> None:
        if delivery_errors is not None and problem not in delivery_errors:
            if len(delivery_errors) < 8:
                delivery_errors.append(problem)
            elif len(delivery_errors) == 8:
                delivery_errors.append("还有其他附件未发送。")

    def _file_failure(path: Path, reason: str) -> None:
        # Do not leak local paths or turn file names into Markdown/HTML.
        name = ''.join(ch if ch.isalnum() or ch in ' .-_' else ' ' for ch in path.name[:80]).strip()
        _note(f"附件「{name or '未命名文件'}」未发送：{reason}")

    # Match the known prefix as a unit, including spaces in "Application Support".
    prefixes = [_WORKSPACE_VAR, *(alias for alias, _ in root_aliases)]
    absolute_path = re.compile(
        _PATH_START + "(?:" + "|".join(map(re.escape, prefixes)) + r""")/[^\s`"'<>()\[\]{}，。；：！？）》】]+"""
    )
    legacy_reference = False

    def _resolve_reference(raw: str, *, delivery: bool) -> None:
        nonlocal legacy_reference
        if not delivery:
            if not any(raw.startswith(prefix + '/') for prefix in prefixes):
                return
            # A missing named artifact must not enable a directory-wide fallback.
            legacy_reference = True
        path = Path(raw)
        if path.suffix.lower() not in _DELIVERABLE_EXTENSIONS or ":" in raw or ".." in path.parts or "\x00" in raw:
            if delivery:
                _note("有附件未发送：路径或文件格式不受支持。")
            return
        if raw.startswith(_WORKSPACE_VAR + '/'):
            candidates = [workspace_root.joinpath(*path.parts[1:])] if workspace_root else []
        elif path.is_absolute():
            candidates = [root / path.relative_to(alias) for alias, root in root_aliases if path.is_relative_to(alias)]
        elif delivery and not raw.startswith(("$", "~")):
            candidates = [directory / path for directory in explicit_dirs]
        else:
            candidates = []
        matches = {p for candidate in candidates if (p := _is_allowed_file(candidate, delivery=delivery, legacy_path=not delivery)) is not None}
        if len(matches) != 1:
            if delivery:
                reason = "当前任务目录中找不到唯一对应的文件。"
                if not path.is_absolute() and not raw.startswith(("$", "~")):
                    _file_failure(path, reason)
                else:
                    _note("有附件未发送：" + reason)
            return
        file = matches.pop()
        explicit_files.add(file)
        _add(file)

    prose_lines = [line for line, prose in _reply_lines(text or "") if prose]
    declared = any(_DELIVERY_START.match(line) for line in prose_lines)
    for line in prose_lines:
        if _DELIVERY_START.match(line):
            if match := _DELIVERY_LINE.fullmatch(line):
                path = next(value for value in match.groups() if value is not None)
                _resolve_reference(path, delivery=True)
            else:
                _note("有附件未发送：请在单独一行用「附件：」标明准确路径。")
            continue
        # Compatibility: exact absolute paths only, never infer a file from a link
        # label, surrounding prose, or a pasted ticket summary.
        if declared or '[' in line or ']' in line:
            continue
        for quoted in _INLINE_CODE.finditer(line):
            _resolve_reference(quoted[1], delivery=False)
        for unquoted in absolute_path.finditer(_INLINE_CODE.sub(' ', line)):
            _resolve_reference(_strip_path_punctuation(unquoted[0]), delivery=False)

    # Scan ticket-specific directories (depth <= 2) for legacy deliverables.
    extra_candidates: list[tuple[int, float, Path]] = []
    for ed in (() if declared or legacy_reference or delivery_cwd is not None else explicit_dirs):
        try:
            entries = [ed, *[child for child in ed.iterdir() if child.is_dir() and not child.name.startswith('.') and child.name.lower() not in _IGNORED_DIRNAMES]]
        except OSError:
            continue
        for folder in entries:
            try:
                children = list(folder.iterdir())
            except OSError:
                continue
            for child in children:
                rp = _is_allowed_file(child)
                if rp is None or rp in seen_paths:
                    continue
                try:
                    mtime = rp.stat().st_mtime
                except OSError:
                    continue
                extra_candidates.append((_AUTO_SCAN_PRIORITY[rp.suffix.lower()], -mtime, rp))

    paths_by_name: dict[str, set[Path]] = {}
    for _, _, rp in extra_candidates:
        paths_by_name.setdefault(rp.name.casefold(), set()).add(rp)
    extra_candidates.sort()
    for _, _, rp in extra_candidates:
        if len(paths_by_name[rp.name.casefold()]) == 1:
            _add(rp)
        else:
            _note("有同名附件未自动发送：请标明要发送的准确路径。")

    if not ordered_files:
        return None

    attachments: list[dict] = []
    total_text_bytes = 0
    total_attachment_bytes = 0
    wire_bytes = 2  # []
    wire_limit = min(_DELIVERABLE_WIRE_BYTES, _MESSAGE_PAGE_BYTES - 64 * 1024 - len(json.dumps(text)))

    def _append(item: dict) -> bool:
        nonlocal wire_bytes
        size = len(json.dumps(item)) + 2  # Full JSON encoding, plus list separator.
        if wire_bytes + size > wire_limit:
            return False
        attachments.append(item)
        wire_bytes += size
        return True

    for rp in ordered_files:
        if len(attachments) >= max_items:
            if rp in explicit_files:
                _file_failure(rp, f"每条消息最多发送 {max_items} 个附件。")
            continue
        try:
            st = rp.stat()
        except OSError:
            _file_failure(rp, "文件无法读取。")
            continue
        # A resumed AGY session can mention an old absolute path in ordinary
        # prose. Re-sending an unchanged file requires an explicit delivery line.
        if not declared and legacy_since_ns is not None and st.st_mtime_ns < legacy_since_ns:
            continue
        if st.st_size <= 0:
            _file_failure(rp, "文件为空。")
            continue
        ext = rp.suffix.lower()
        att_id = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"momo-deliverable:{source_key}:{rp}:{st.st_mtime_ns}:{st.st_size}",
            )
        )
        is_text = ext in _DELIVERABLE_DOC_TYPES
        image_type = _DELIVERABLE_IMAGE_TYPES.get(ext)
        effective_binary_limit = (
            max_binary_bytes
            if max_binary_bytes is not None
            else (_BINARY_FILE_BYTES if asset_directory is not None else max_inline_bytes)
        )
        effective_image_limit = (
            max_image_bytes
            if max_image_bytes is not None
            else (_IMAGE_FILE_BYTES if asset_directory is not None else max_inline_bytes)
        )
        if is_text:
            limit = max(max_text_bytes, effective_binary_limit) if asset_directory is not None else max_text_bytes
            too_large = "文本附件超过大小上限。" if asset_directory is None else f"单文件超过 {limit / 1048576:g} MiB 上限。"
        else:
            limit = effective_image_limit if image_type else effective_binary_limit
            too_large = f"单文件超过 {limit / 1048576:g} MiB 上限。"
        if st.st_size > limit or (is_text and asset_directory is None and total_text_bytes + st.st_size > max_text_bytes * 2):
            _file_failure(rp, too_large)
            continue
        if asset_directory is not None and total_attachment_bytes + st.st_size > max_total_bytes:
            _file_failure(rp, f"本条消息的附件总量超过 {max_total_bytes / 1048576:g} MiB 上限，请拆开发送。")
            continue
        try:
            with rp.open('rb') as stream:
                raw_bytes = stream.read(limit + 1)
        except OSError:
            _file_failure(rp, "文件无法读取。")
            continue
        if not raw_bytes or len(raw_bytes) > limit:
            _file_failure(rp, too_large if raw_bytes else "文件为空。")
            continue
        if asset_directory is not None and total_attachment_bytes + len(raw_bytes) > max_total_bytes:
            _file_failure(rp, f"本条消息的附件总量超过 {max_total_bytes / 1048576:g} MiB 上限，请拆开发送。")
            continue
        if is_text:
            try:
                decoded = raw_bytes.decode('utf-8')
            except UnicodeDecodeError:
                _file_failure(rp, "文本不是 UTF-8，请转码后重试。")
                continue
            if not decoded.strip():
                _file_failure(rp, "文件为空。")
                continue
            encoded_bytes = len(raw_bytes)
            can_inline_text = encoded_bytes <= max_text_bytes and total_text_bytes + encoded_bytes <= max_text_bytes * 2
            if can_inline_text:
                item = {
                    "id": att_id,
                    "name": rp.name,
                    "kind": "document",
                    "media_type": _DELIVERABLE_DOC_TYPES[ext],
                    "byte_count": encoded_bytes,
                    "text": decoded,
                }
                if _append(item):
                    total_text_bytes += encoded_bytes
                    total_attachment_bytes += encoded_bytes
                    continue
            if asset_directory is not None:
                try:
                    digest = _store_deliverable_asset(asset_directory, raw_bytes)
                except OSError:
                    _file_failure(rp, "附件暂存失败。")
                    continue
                item = {
                    "id": att_id,
                    "name": rp.name,
                    "kind": "document",
                    "media_type": _DELIVERABLE_DOC_TYPES[ext],
                    "byte_count": encoded_bytes,
                    "asset_sha256": digest,
                }
                if _append(item):
                    total_attachment_bytes += encoded_bytes
                else:
                    _file_failure(rp, "本条消息的附件总量超限，请拆开发送。")
            elif not can_inline_text:
                _file_failure(rp, too_large)
            else:
                _file_failure(rp, "本条消息的附件总量超限，请拆开发送。")
        else:
            media_type = image_type or _DELIVERABLE_BINARY_TYPES[ext]
            kind = "image" if image_type else "document"
            preview_b64 = None
            if image_type in {"image/png", "image/jpeg"} and len(raw_bytes) <= 64_000:
                preview_b64 = base64.b64encode(raw_bytes).decode("ascii")
            inlined = False
            if len(raw_bytes) <= max_inline_bytes:
                b64 = preview_b64 if preview_b64 is not None else base64.b64encode(raw_bytes).decode("ascii")
                item = {
                    "id": att_id,
                    "name": rp.name,
                    "kind": kind,
                    "media_type": media_type,
                    "byte_count": len(raw_bytes),
                    "data": b64,
                }
                if preview_b64 is not None:
                    item["preview"] = preview_b64
                inlined = _append(item)
                if inlined:
                    total_attachment_bytes += len(raw_bytes)
            if not inlined:
                if asset_directory is not None:
                    try:
                        digest = _store_deliverable_asset(asset_directory, raw_bytes)
                    except OSError:
                        _file_failure(rp, "附件暂存失败。")
                        continue
                    item = {
                        "id": att_id,
                        "name": rp.name,
                        "kind": kind,
                        "media_type": media_type,
                        "byte_count": len(raw_bytes),
                        "asset_sha256": digest,
                    }
                    if preview_b64 is not None:
                        item["preview"] = preview_b64
                    if _append(item):
                        total_attachment_bytes += len(raw_bytes)
                    else:
                        _file_failure(rp, "本条消息的附件总量超限，请拆开发送。")
                else:
                    _file_failure(rp, "本条消息的附件总量超限，请拆开发送。")

    return attachments or None

class ProductStore:
    # Inputs survive restarts and are never pruned. Keep this minimum guarantee
    # stable for the lifetime of the paired instance, including across upgrades.
    MESSAGE_RETENTION_SECONDS = 86400

    def __init__(self, path, connection):
        self.notification_available = False
        db_path = Path(path)
        self.db = sqlite3.connect(db_path)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        ident = _conv_db_identity(db_path)
        with _CONVERSATION_SCHEMA_LOCK:
            schema_ready = ident is not None and ident in _CONVERSATION_SCHEMA_READY_KEYS
        if not schema_ready:
            self.db.executescript('''
            CREATE TABLE IF NOT EXISTS identity(id TEXT PRIMARY KEY, root TEXT NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS messages(seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
                role TEXT NOT NULL, content TEXT NOT NULL, created_at REAL NOT NULL,
                operation_id TEXT, run_id TEXT, source_key TEXT UNIQUE);
            CREATE TABLE IF NOT EXISTS inputs(operation_id TEXT PRIMARY KEY, content TEXT NOT NULL,
                run_id TEXT UNIQUE NOT NULL, owner_scope TEXT NOT NULL, target_run_id TEXT, target_generation INTEGER, state TEXT NOT NULL DEFAULT 'pending');
            CREATE TABLE IF NOT EXISTS completions(event_key TEXT PRIMARY KEY, owner TEXT NOT NULL,
                event_json TEXT NOT NULL, source_message_id INTEGER NOT NULL, prompt TEXT NOT NULL, origin_admission_id TEXT,
                state TEXT NOT NULL DEFAULT 'pending', admission_id TEXT, reported_message_id TEXT, result_text TEXT NOT NULL DEFAULT '',
                last_error TEXT, created_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS notifications(message_id TEXT PRIMARY KEY, state TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS legacy_sessions(root TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS legacy_consumptions(source_message_id INTEGER PRIMARY KEY, admission_id TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS reads(device TEXT PRIMARY KEY, through_seq INTEGER NOT NULL);
            ''')
            if 'source_session' not in {row[1] for row in self.db.execute('PRAGMA table_info(messages)')}:
                self.db.execute('ALTER TABLE messages ADD COLUMN source_session TEXT')
        with self.db:
            if not self.db.execute('SELECT 1 FROM identity').fetchone():
                self.db.execute('INSERT INTO identity VALUES(?,?,?)',
                    ('conversation-' + connection['assistant_id'], 'momo-main-' + connection['assistant_id'], time.time()))
        self.identity = dict(self.db.execute('SELECT * FROM identity').fetchone())
        if self.identity['root'] != 'momo-main-' + connection['assistant_id']:
            self.db.close(); raise ValueError('Conversation belongs to another assistant')
        self.events = ConversationEvents(self.db, self.identity['id'])
        if not schema_ready:
            self.db.executescript("CREATE TABLE IF NOT EXISTS works(id TEXT PRIMARY KEY,native_root TEXT UNIQUE NOT NULL,origin_run_id TEXT,title TEXT NOT NULL,created_at REAL NOT NULL,context_through_seq INTEGER NOT NULL,context_json TEXT NOT NULL,cancel_requested INTEGER NOT NULL DEFAULT 0);\nCREATE TABLE IF NOT EXISTS work_children(id TEXT PRIMARY KEY,work_id TEXT NOT NULL,origin_run_id TEXT,kind TEXT NOT NULL,native_id TEXT NOT NULL,incarnation REAL NOT NULL,generation INTEGER NOT NULL,title TEXT NOT NULL,state TEXT NOT NULL,cancel_requested INTEGER NOT NULL DEFAULT 0);\nCREATE TABLE IF NOT EXISTS work_cancels(operation_id TEXT PRIMARY KEY,target TEXT NOT NULL,generation INTEGER NOT NULL,state TEXT NOT NULL DEFAULT 'pending');\nCREATE TABLE IF NOT EXISTS computer_waits(run_id TEXT PRIMARY KEY,work_id TEXT NOT NULL,generation INTEGER NOT NULL,tool_call_id TEXT,lease_epoch INTEGER,state TEXT NOT NULL);")
            for name, declaration in [('work_id','TEXT'),('intent',"TEXT NOT NULL DEFAULT 'legacy'"),('delivery_state',"TEXT NOT NULL DEFAULT 'pending'"),('attachments_json','TEXT')]:
                if name not in {row[1] for row in self.db.execute('PRAGMA table_info(inputs)')}:
                    self.db.execute(f'ALTER TABLE inputs ADD COLUMN {name} {declaration}')
            for table, name, declaration in [('works','active_context',"TEXT NOT NULL DEFAULT '[]'"),
                    ('work_cancels','target_run_id','TEXT'),('completions','report_attempt','INTEGER NOT NULL DEFAULT 0'),
                    ('messages','attachments_json','TEXT'), ('messages','confirmation_json','TEXT')]:
                if name not in {row[1] for row in self.db.execute(f'PRAGMA table_info({table})')}:
                    self.db.execute(f'ALTER TABLE {table} ADD COLUMN {name} {declaration}')
            self.db.executescript('''
            CREATE INDEX IF NOT EXISTS messages_assistant_run_seq ON messages(run_id, seq) WHERE role='assistant';
            CREATE TABLE IF NOT EXISTS report_retries(operation_id TEXT PRIMARY KEY,event_key TEXT NOT NULL,attempt INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS completion_attempts(admission_id TEXT PRIMARY KEY,event_key TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS computer_calls(call_id TEXT PRIMARY KEY,run_id TEXT NOT NULL,work_id TEXT NOT NULL,
                generation INTEGER NOT NULL,state TEXT NOT NULL,wait_reason TEXT,blocking_work_id TEXT,lease_epoch INTEGER);
            ''')
            ensure_chat_feedback_schema(self.db, db_path=db_path)
        # No tool invocation survives a product process restart.
        self.db.execute("UPDATE computer_calls SET state='ended' WHERE state!='ended'")
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO works(id,native_root,title,created_at,context_through_seq,context_json) VALUES(?,?,?,?,?,?)',
                (self.identity['root'],self.identity['root'],'之前的对话',time.time(),0,'[]'))
            self.db.execute('UPDATE inputs SET work_id=? WHERE work_id IS NULL',(self.identity['root'],))
        db_path.chmod(0o600)
        final_ident = _conv_db_identity(db_path)
        if final_ident is not None:
            with _CONVERSATION_SCHEMA_LOCK:
                _CONVERSATION_SCHEMA_READY_KEYS.add(final_ident)

    def accept(self, operation, content, scope, target=None, generation=None, work_id=None, active_context=None, attachments=None):
        with self.db:
            existing = self.db.execute('SELECT * FROM inputs WHERE operation_id=?', (operation,)).fetchone()
            if existing:
                if (existing['content'],existing['target_run_id'],existing['target_generation']) != (content,target,generation) or (work_id and existing['work_id'] != work_id):
                    raise web.HTTPConflict(reason='operation_conflict')
                return dict(existing)
            run = 'run_momo_' + operation.replace('-', '')
            attachments_json = json.dumps(attachments, ensure_ascii=False) if attachments else None
            msg_attachments = [{k: v for k, v in item.items() if k != 'data' or not item.get('preview')} for item in attachments] if attachments else None
            msg_attachments_json = json.dumps(msg_attachments, ensure_ascii=False) if msg_attachments else None
            if target is None:
                work_id = 'work-' + operation
                rows = self.db.execute("""SELECT m.seq,m.role,m.content FROM messages m LEFT JOIN inputs i ON i.operation_id=m.operation_id
                    WHERE m.role IN ('user','assistant') AND (i.intent IS NULL OR i.intent!='steer' OR i.delivery_state='applied')
                    ORDER BY m.seq DESC LIMIT 40""").fetchall()
                history = []; size = 0
                for row in rows:
                    if not row['content']: continue
                    size += len(row['content'].encode())
                    if size > 24576: break
                    history.append({'role':row['role'],'content':row['content']})
                title = ' '.join(content.split())[:64] or (attachments[0]['name'][:64] if attachments else '任务')
                self.db.execute('INSERT INTO works(id,native_root,origin_run_id,title,created_at,context_through_seq,context_json) VALUES(?,?,?,?,?,?,?)',
                    (work_id,'momo-work-' + operation,run,title,time.time(), rows[0]['seq'] if rows else 0,json.dumps(history[::-1],ensure_ascii=False)))
                self.db.execute('UPDATE works SET active_context=? WHERE id=?',(json.dumps(active_context or [],ensure_ascii=False),work_id))
            self.db.execute('INSERT INTO inputs(operation_id,content,run_id,owner_scope,target_run_id,target_generation,work_id,intent,attachments_json) VALUES(?,?,?,?,?,?,?,?,?)',
                            (operation,content,run,scope,target,generation,work_id,'steer' if target else 'new',attachments_json))
            self.db.execute('INSERT INTO messages(id,role,content,created_at,operation_id,run_id,attachments_json) VALUES(?,?,?,?,?,?,?)',
                            ('user-' + operation, 'user', content, time.time(), operation, run, msg_attachments_json))
            self.message_event('user-' + operation)
        return dict(self.db.execute('SELECT * FROM inputs WHERE operation_id=?', (operation,)).fetchone())

    @staticmethod
    def _format_message(row):
        item = dict(row)
        raw = item.pop('attachments_json', None)
        if raw:
            try: item['attachments'] = json.loads(raw)
            except ValueError: pass
        confirmation = item.pop('confirmation_json', None)
        if confirmation:
            item['confirmation'] = json.loads(confirmation)
        return item

    def message_states(self, operation_ids=None):
        # An already-read bubble can become not_applied without deletion or duplication.
        query = "SELECT operation_id,delivery_state FROM inputs WHERE intent='steer'"
        if operation_ids is not None:
            if not operation_ids:
                return {}
            query += ' AND operation_id IN (' + ','.join('?' for _ in operation_ids) + ')'
        return {'user-'+r['operation_id']:r['delivery_state'] for r in self.db.execute(query, operation_ids or ())}

    @staticmethod
    def wire_json(value):
        return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)

    @classmethod
    def wire_size(cls, value):
        return len(cls.wire_json(value).encode('utf-8'))

    def page(self, after=0, before=None, limit=100):
        comparator, cursor, order = ('<', before, 'DESC') if before is not None else ('>', after, 'ASC')
        rows = self.db.execute(f"""SELECT m.*,i.delivery_state FROM messages m
            LEFT JOIN inputs i ON i.operation_id=m.operation_id AND i.intent='steer'
            WHERE m.seq {comparator} ? ORDER BY m.seq {order} LIMIT ?""", (cursor, limit + 1))
        data = []
        size, more = self.wire_size(dict(data=[], next_cursor=cursor, has_more=False)), False
        try:
            for row in rows:
                if len(data) >= limit:
                    more = True
                    break
                item = self._format_message(row)
                if item['delivery_state'] is None:
                    del item['delivery_state']
                wire_size = self.wire_size(item) + bool(data) + len(str(item['seq'])) - len(str(cursor))
                # Preserve an indivisible legacy row rather than silently skipping its sequence.
                if data and size + wire_size > _MESSAGE_PAGE_BYTES:
                    more = True
                    break
                data.append(item)
                size += wire_size
                cursor = item['seq']
        finally:
            rows.close()
        if before is not None:
            data.reverse()
        feedback = self.feedback_for_messages([item['id'] for item in data])
        return dict(
            data=data,
            next_cursor=cursor,
            has_more=more,
            message_feedback=feedback['message_feedback'],
            choice_states=feedback['choice_states'],
        )

    @staticmethod
    def _format_choice_state(row) -> dict:
        selected: dict = {}
        raw = row['selected_json']
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    selected = parsed
            except (ValueError, TypeError):
                selected = {}
        return {
            'message_id': row['message_id'],
            'card_key': row['card_key'],
            'card_id': row['card_id'] or '',
            'card_kind': str(selected.get('card_kind') or 'choice'),
            'card_topic': str(selected.get('card_topic') or ''),
            'card_title': str(selected.get('card_title') or ''),
            'disposition': row['disposition'],
            'status': row['status'],
            'selected_option_ids': list(selected.get('selected_option_ids') or []),
            'selected_labels': list(selected.get('selected_labels') or []),
            'unselected_labels': list(selected.get('unselected_labels') or []),
            'reason': row['reason'] or '',
            'reply_message_id': row['reply_message_id'],
            'operation_id': row['operation_id'],
            'updated_at': row['updated_at'],
        }

    def _freeze_feedback_context(self, message_row) -> dict:
        prev_user = self.db.execute(
            "SELECT content FROM messages WHERE role='user' AND seq < ? ORDER BY seq DESC LIMIT 1",
            (message_row['seq'],),
        ).fetchone()
        raw_content = str(message_row['content'] or '')
        card_topic = ''
        for spec in _parse_momo_choices_blocks(raw_content):
            topic = str(spec.get('topic') or spec.get('card_topic') or '').strip()
            if topic:
                card_topic = topic[:80]
                break
        return {
            'user_prompt_excerpt': _compact_excerpt(prev_user['content'] if prev_user else ''),
            'assistant_excerpt': _compact_excerpt(raw_content, strip_choices=True),
            'source_key': str(message_row['source_key'] or '')[:160],
            'origin_kind': _classify_message_origin(message_row['run_id'], message_row['source_key']),
            'card_topic': card_topic,
            'response_shape': _classify_response_shape(raw_content),
        }

    def feedback_for_messages(self, message_ids) -> dict:
        """Single-connection batched lookup for message thumbs-up reactions and choice card states."""
        ids = list(dict.fromkeys(str(mid) for mid in (message_ids or ()) if mid))
        if not ids:
            return {'message_feedback': {}, 'choice_states': {}}
        message_feedback: dict[str, str] = {}
        choice_states: dict[str, dict] = {}
        chunk_size = 450
        for start in range(0, len(ids), chunk_size):
            batch = ids[start : start + chunk_size]
            placeholders = ','.join('?' for _ in batch)
            for row in self.db.execute(
                f"SELECT message_id, reaction FROM chat_message_reactions WHERE message_id IN ({placeholders})",
                batch,
            ):
                if row['reaction']:
                    message_feedback[row['message_id']] = row['reaction']
            for row in self.db.execute(
                f"SELECT * FROM chat_choice_states WHERE message_id IN ({placeholders})",
                batch,
            ):
                key = f"{row['message_id']}:{row['card_key']}"
                choice_states[key] = self._format_choice_state(row)
        return {'message_feedback': message_feedback, 'choice_states': choice_states}

    def feedback_watermark(self) -> float:
        """Indexed O(1) latest feedback timestamp (0.0 when all 3 feedback tables are empty)."""
        row = self.db.execute(
            """SELECT MAX(ts) FROM (
                   SELECT MAX(updated_at) AS ts FROM chat_message_reactions
                   UNION ALL
                   SELECT MAX(updated_at) AS ts FROM chat_choice_states
                   UNION ALL
                   SELECT MAX(created_at) AS ts FROM chat_feedback_events
               )"""
        ).fetchone()
        max_ts = float(row[0]) if row and row[0] is not None else 0.0
        return max_ts if max_ts > 0.0 else 0.0

    def feedback_since(self, after_ts: float | None = None, *, limit: int = _FEEDBACK_SINCE_DEFAULT_LIMIT) -> dict:
        """Single-connection bounded full or incremental feedback/choice snapshot for cross-device sync.

        Both initial (`after_ts=None` / `<= 0`) and incremental (`after_ts > 0`) calls paginate
        chronologically (`ORDER BY updated_at ASC`) with multi-table `safe_ts` clamping so clients
        never drop older entries or waste a trailing empty RTT when total rows exceed `limit`.
        """
        bounded_limit = max(1, min(_FEEDBACK_SINCE_MAX_LIMIT, int(limit or _FEEDBACK_SINCE_DEFAULT_LIMIT)))
        message_feedback: dict[str, str] = {}
        choice_states: dict[str, dict] = {}
        cleared_message_ids: list[str] = []
        is_initial = after_ts is None or float(after_ts) <= 0.0
        since = 0.0 if is_initial else float(after_ts)

        def _fetch_bounded_asc(
            query_gt: str,
            query_eq: str,
            exists_gt: str,
            ts_col: str,
        ) -> tuple[list[sqlite3.Row], bool, float | None]:
            rows = self.db.execute(query_gt, (since, bounded_limit + 1)).fetchall()
            if len(rows) <= bounded_limit:
                return rows, False, None
            page = rows[:bounded_limit]
            boundary_ts = float(page[-1][ts_col])
            next_ts = float(rows[bounded_limit][ts_col])
            if next_ts > boundary_ts:
                return page, True, boundary_ts
            earlier = [float(r[ts_col]) for r in page if float(r[ts_col]) < boundary_ts]
            if earlier:
                safe = earlier[-1]
                trimmed = [r for r in page if float(r[ts_col]) <= safe]
                return trimmed, True, safe
            tie_rows = self.db.execute(query_eq, (boundary_ts,)).fetchall()
            more_after = self.db.execute(exists_gt, (boundary_ts,)).fetchone() is not None
            return tie_rows, more_after, (boundary_ts if more_after else None)

        rx_rows, rx_trunc, rx_safe = _fetch_bounded_asc(
            "SELECT message_id, reaction, updated_at FROM chat_message_reactions "
            "WHERE updated_at > ? ORDER BY updated_at ASC, message_id ASC LIMIT ?",
            "SELECT message_id, reaction, updated_at FROM chat_message_reactions "
            "WHERE updated_at = ? ORDER BY message_id ASC",
            "SELECT 1 FROM chat_message_reactions WHERE updated_at > ? LIMIT 1",
            "updated_at",
        )
        if is_initial:
            clr_rows, clr_trunc, clr_safe = [], False, None
        else:
            clr_rows, clr_trunc, clr_safe = _fetch_bounded_asc(
                "SELECT message_id, created_at FROM chat_feedback_events "
                "WHERE event_type='reaction_cleared' AND created_at > ? ORDER BY created_at ASC, message_id ASC LIMIT ?",
                "SELECT message_id, created_at FROM chat_feedback_events "
                "WHERE event_type='reaction_cleared' AND created_at = ? ORDER BY message_id ASC",
                "SELECT 1 FROM chat_feedback_events WHERE event_type='reaction_cleared' AND created_at > ? LIMIT 1",
                "created_at",
            )
        ch_rows, ch_trunc, ch_safe = _fetch_bounded_asc(
            "SELECT * FROM chat_choice_states WHERE updated_at > ? ORDER BY updated_at ASC, message_id ASC, card_key ASC LIMIT ?",
            "SELECT * FROM chat_choice_states WHERE updated_at = ? ORDER BY message_id ASC, card_key ASC",
            "SELECT 1 FROM chat_choice_states WHERE updated_at > ? LIMIT 1",
            "updated_at",
        )

        safe_bounds = [s for s in (rx_safe, clr_safe, ch_safe) if s is not None]
        has_more = bool(rx_trunc or clr_trunc or ch_trunc)
        safe_ts: float | None = min(safe_bounds) if safe_bounds else None

        if safe_ts is not None:
            rx_rows = [r for r in rx_rows if float(r['updated_at']) <= safe_ts]
            clr_rows = [r for r in clr_rows if float(r['created_at']) <= safe_ts]
            ch_rows = [r for r in ch_rows if float(r['updated_at']) <= safe_ts]

        max_ts = since
        for row in rx_rows:
            if row['reaction']:
                message_feedback[row['message_id']] = row['reaction']
            if row['updated_at'] and float(row['updated_at']) > max_ts:
                max_ts = float(row['updated_at'])

        cleared_candidates: list[str] = []
        for row in clr_rows:
            mid = row['message_id']
            if mid not in message_feedback:
                cleared_candidates.append(mid)
            if row['created_at'] and float(row['created_at']) > max_ts:
                max_ts = float(row['created_at'])

        if cleared_candidates:
            unique_cleared = list(dict.fromkeys(cleared_candidates))
            still_active: set[str] = set()
            for start in range(0, len(unique_cleared), 450):
                batch = unique_cleared[start : start + 450]
                placeholders = ','.join('?' for _ in batch)
                for r in self.db.execute(
                    f"SELECT message_id FROM chat_message_reactions WHERE message_id IN ({placeholders})",
                    batch,
                ):
                    still_active.add(r['message_id'])
            cleared_message_ids = [mid for mid in unique_cleared if mid not in still_active]

        for row in ch_rows:
            key = f"{row['message_id']}:{row['card_key']}"
            choice_states[key] = self._format_choice_state(row)
            if row['updated_at'] and float(row['updated_at']) > max_ts:
                max_ts = float(row['updated_at'])

        server_ts = safe_ts if safe_ts is not None else max_ts
        return {
            'message_feedback': message_feedback,
            'cleared_message_ids': cleared_message_ids,
            'choice_states': choice_states,
            'server_ts': server_ts,
            'has_more': has_more,
        }

    def record_message_feedback(
        self,
        operation_id: str,
        message_id: str,
        reaction: str | None,
        *,
        device_id: str = 'local',
        note: str = '',
        now: float | None = None,
    ) -> dict:
        op = str(operation_id or '').strip()
        if not op or len(op) > 128 or any(ord(c) < 32 for c in op):
            raise ValueError('Invalid operation_id')
        mid = str(message_id or '').strip()
        if not mid or len(mid) > 160:
            raise ValueError('Invalid message_id')
        norm_reaction: str | None
        if reaction is None or reaction == '':
            norm_reaction = None
        elif isinstance(reaction, str) and reaction.strip() in SUPPORTED_MESSAGE_REACTIONS:
            norm_reaction = reaction.strip()
        else:
            raise ValueError('Unsupported reaction')
        clean_note = _redact_grant_tokens(str(note or '').strip())[:400]
        clean_device = str(device_id or 'local').strip()[:128] or 'local'
        ts = float(time.time() if now is None else now)
        target_event_type = 'reaction_set' if norm_reaction else 'reaction_cleared'
        target_disposition = norm_reaction or 'cleared'

        with self.db:
            existing_event = self.db.execute(
                'SELECT * FROM chat_feedback_events WHERE operation_id=?',
                (op,),
            ).fetchone()
            if existing_event is not None:
                if (
                    existing_event['message_id'] != mid
                    or existing_event['event_type'] != target_event_type
                    or existing_event['disposition'] != target_disposition
                ):
                    raise ConversationConflictError('operation_conflict')
                cur = self.db.execute(
                    'SELECT reaction, updated_at FROM chat_message_reactions WHERE message_id=?',
                    (mid,),
                ).fetchone()
                return {
                    'ok': True,
                    'idempotent': True,
                    'changed': False,
                    'message_id': mid,
                    'reaction': cur['reaction'] if cur else None,
                    'updated_at': cur['updated_at'] if cur else existing_event['created_at'],
                }

            msg_row = self.db.execute(
                'SELECT seq, id, role, content, run_id, source_key FROM messages WHERE id=?',
                (mid,),
            ).fetchone()
            if msg_row is None:
                raise LookupError('Message not found')
            if msg_row['role'] != 'assistant':
                raise ValueError('Feedback is only supported on assistant messages')

            cur = self.db.execute(
                'SELECT reaction, updated_at FROM chat_message_reactions WHERE message_id=?',
                (mid,),
            ).fetchone()
            if norm_reaction is not None:
                if cur is not None and cur['reaction'] == norm_reaction:
                    return {
                        'ok': True,
                        'idempotent': False,
                        'changed': False,
                        'message_id': mid,
                        'reaction': cur['reaction'],
                        'updated_at': cur['updated_at'],
                    }
                ctx = self._freeze_feedback_context(msg_row)
                payload = {'reaction': norm_reaction}
                if clean_note:
                    payload['note'] = clean_note
                self.db.execute(
                    """INSERT INTO chat_feedback_events(
                           operation_id, event_type, message_id, card_key, disposition,
                           payload_json, context_json, device_id, created_at
                       ) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        op,
                        target_event_type,
                        mid,
                        '',
                        target_disposition,
                        json.dumps(payload, ensure_ascii=False, separators=(',', ':')),
                        json.dumps(ctx, ensure_ascii=False, separators=(',', ':')),
                        clean_device,
                        ts,
                    ),
                )
                self.db.execute(
                    """INSERT INTO chat_message_reactions(message_id, reaction, operation_id, updated_at)
                       VALUES(?,?,?,?)
                       ON CONFLICT(message_id) DO UPDATE SET
                           reaction=excluded.reaction,
                           operation_id=excluded.operation_id,
                           updated_at=excluded.updated_at""",
                    (mid, norm_reaction, op, ts),
                )
                return {
                    'ok': True,
                    'idempotent': False,
                    'changed': True,
                    'message_id': mid,
                    'reaction': norm_reaction,
                    'updated_at': ts,
                }

            if cur is None:
                return {
                    'ok': True,
                    'idempotent': False,
                    'changed': False,
                    'message_id': mid,
                    'reaction': None,
                    'updated_at': ts,
                }
            ctx = self._freeze_feedback_context(msg_row)
            self.db.execute(
                """INSERT INTO chat_feedback_events(
                       operation_id, event_type, message_id, card_key, disposition,
                       payload_json, context_json, device_id, created_at
                   ) VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    op,
                    target_event_type,
                    mid,
                    '',
                    target_disposition,
                    json.dumps({'reaction': None}, ensure_ascii=False, separators=(',', ':')),
                    json.dumps(ctx, ensure_ascii=False, separators=(',', ':')),
                    clean_device,
                    ts,
                ),
            )
            self.db.execute('DELETE FROM chat_message_reactions WHERE message_id=?', (mid,))
            return {
                'ok': True,
                'idempotent': False,
                'changed': True,
                'message_id': mid,
                'reaction': None,
                'updated_at': ts,
            }

    @staticmethod
    def _extract_recovery_reply(cur, *, fallback_reply_text: str = '', fallback_send_reply: bool = False) -> dict | None:
        if cur is None or cur['status'] != 'submitted':
            return None
        row_keys = set(cur.keys())
        stored_op = (cur['reply_op'] if 'reply_op' in row_keys else None) or ''
        stored_text = (cur['reply_text'] if 'reply_text' in row_keys else None) or ''
        stored_send = bool(cur['send_reply']) if 'send_reply' in row_keys else False
        if stored_send and stored_op and stored_text.strip():
            return {'reply_op': stored_op, 'reply_text': stored_text}
        # Legacy rows written before reply_op/reply_text columns existed:
        if not stored_op and fallback_send_reply and fallback_reply_text.strip():
            rmid = str(cur['reply_message_id'] or '')
            if rmid.startswith('user-'):
                candidate_op = rmid[len('user-'):]
                try:
                    uuid.UUID(candidate_op)
                except ValueError:
                    return None
                return {'reply_op': candidate_op, 'reply_text': fallback_reply_text}
        return None

    def record_choice_decision(
        self,
        operation_id: str,
        message_id: str,
        card_key: str,
        *,
        disposition: str | None = None,
        card_id: str | None = None,
        card_kind: str = 'choice',
        card_topic: str = '',
        card_title: str = '',
        selected_option_ids=(),
        selected_labels=(),
        unselected_labels=(),
        reason: str = '',
        reply_message_id: str | None = None,
        reply_op: str | None = None,
        reply_text: str = '',
        send_reply: bool = False,
        update_reason: bool = False,
        device_id: str = 'local',
        now: float | None = None,
    ) -> dict:
        op = str(operation_id or '').strip()
        if not op or len(op) > 128 or any(ord(c) < 32 for c in op):
            raise ValueError('Invalid operation_id')
        mid = str(message_id or '').strip()
        if not mid or len(mid) > 160:
            raise ValueError('Invalid message_id')
        ckey = str(card_key or '').strip()
        if not ckey or len(ckey) > 128 or any(ord(c) < 32 for c in ckey):
            raise ValueError('Invalid card_key')
        client_kind = str(card_kind or 'choice').strip().lower()
        if client_kind not in ('decision', 'choice', 'action_confirm'):
            raise ValueError('Invalid card_kind')
        clean_topic = str(card_topic or '').strip()[:80]
        raw_title = str(card_title or '').strip()
        clean_title = _redact_grant_tokens(raw_title)[:240]
        clean_card_id = str(card_id).strip()[:128] if card_id else None
        clean_reason = _redact_grant_tokens(str(reason or '').strip())[:500]
        clean_device = str(device_id or 'local').strip()[:128] or 'local'
        opt_ids = [str(x).strip()[:128] for x in (selected_option_ids or ()) if str(x).strip()][:12]
        raw_sel_labels = [str(x).strip() for x in (selected_labels or ()) if str(x).strip()][:12]
        raw_unsel_labels = [str(x).strip() for x in (unselected_labels or ()) if str(x).strip()][:12]
        sel_labels = [_redact_grant_tokens(x)[:160] for x in raw_sel_labels]
        unsel_labels = [_redact_grant_tokens(x)[:160] for x in raw_unsel_labels]
        raw_reply_text = str(reply_text or '')
        ts = float(time.time() if now is None else now)

        if not update_reason:
            norm_disp = str(disposition or '').strip().lower()
            if norm_disp not in ('proceed', 'decline', 'defer'):
                raise ValueError('Invalid disposition')
        else:
            norm_disp = str(disposition or '').strip().lower()
            if norm_disp == 'proceed':
                raise ValueError('Cannot change declined choice back to proceed')
            if norm_disp and norm_disp not in ('decline', 'defer'):
                raise ValueError('Invalid disposition')

        expected_event_type = 'choice_reason_updated' if update_reason else 'choice_decided'

        with self.db:
            existing_event = self.db.execute(
                'SELECT * FROM chat_feedback_events WHERE operation_id=?',
                (op,),
            ).fetchone()
            if existing_event is not None:
                if (
                    existing_event['message_id'] != mid
                    or existing_event['card_key'] != ckey
                    or existing_event['event_type'] != expected_event_type
                    or (not update_reason and existing_event['disposition'] != norm_disp)
                    or (update_reason and norm_disp and existing_event['disposition'] != norm_disp)
                ):
                    raise ConversationConflictError('operation_conflict')
                cur = self.db.execute(
                    'SELECT * FROM chat_choice_states WHERE message_id=? AND card_key=?',
                    (mid, ckey),
                ).fetchone()
                if cur is None:
                    raise ConversationConflictError('operation_conflict')
                recovery = self._extract_recovery_reply(
                    cur, fallback_reply_text=raw_reply_text, fallback_send_reply=send_reply
                )
                return {
                    'ok': True,
                    'idempotent': True,
                    'changed': False,
                    'already_decided': False,
                    'choice_state': self._format_choice_state(cur),
                    **({'_recovery_reply': recovery} if recovery else {}),
                }

            msg_row = self.db.execute(
                'SELECT seq, id, role, content, run_id, source_key FROM messages WHERE id=?',
                (mid,),
            ).fetchone()
            if msg_row is None:
                raise LookupError('Message not found')
            if msg_row['role'] != 'assistant':
                raise ValueError('Choice decisions are only supported on assistant messages')

            clean_kind = _resolve_server_card_kind(
                msg_row['content'],
                card_key=ckey,
                card_id=clean_card_id,
                client_kind=client_kind,
                reply_text=raw_reply_text,
                selected_labels=raw_sel_labels,
                unselected_labels=raw_unsel_labels,
                card_title=raw_title,
            )

            cur = self.db.execute(
                'SELECT * FROM chat_choice_states WHERE message_id=? AND card_key=?',
                (mid, ckey),
            ).fetchone()

            if update_reason:
                if cur is None:
                    raise ValueError('Choice card has not been decided yet')
                if cur['status'] != 'declined':
                    raise ConversationConflictError('choice_already_submitted')
                existing_selected = {}
                try:
                    parsed = json.loads(cur['selected_json'] or '{}')
                    if isinstance(parsed, dict):
                        existing_selected = parsed
                except (ValueError, TypeError):
                    existing_selected = {}
                persisted_kind = str(existing_selected.get('card_kind') or clean_kind)
                if persisted_kind != 'action_confirm' and clean_kind == 'action_confirm':
                    persisted_kind = 'action_confirm'
                ctx = self._freeze_feedback_context(msg_row)
                event_payload = {
                    'card_id': cur['card_id'],
                    'card_kind': persisted_kind,
                    'card_topic': str(existing_selected.get('card_topic') or clean_topic),
                    'card_title': str(existing_selected.get('card_title') or clean_title),
                    'selected_option_ids': list(existing_selected.get('selected_option_ids') or []),
                    'selected_labels': list(existing_selected.get('selected_labels') or []),
                    'unselected_labels': list(existing_selected.get('unselected_labels') or []),
                    'reason': clean_reason,
                }
                self.db.execute(
                    """INSERT INTO chat_feedback_events(
                           operation_id, event_type, message_id, card_key, disposition,
                           payload_json, context_json, device_id, created_at
                       ) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        op,
                        'choice_reason_updated',
                        mid,
                        ckey,
                        cur['disposition'],
                        json.dumps(event_payload, ensure_ascii=False, separators=(',', ':')),
                        json.dumps(ctx, ensure_ascii=False, separators=(',', ':')),
                        clean_device,
                        ts,
                    ),
                )
                self.db.execute(
                    'UPDATE chat_choice_states SET reason=?, updated_at=? WHERE message_id=? AND card_key=?',
                    (clean_reason, ts, mid, ckey),
                )
                updated_row = self.db.execute(
                    'SELECT * FROM chat_choice_states WHERE message_id=? AND card_key=?',
                    (mid, ckey),
                ).fetchone()
                return {
                    'ok': True,
                    'idempotent': False,
                    'changed': True,
                    'already_decided': False,
                    'choice_state': self._format_choice_state(updated_row),
                }

            if cur is not None:
                recovery = self._extract_recovery_reply(
                    cur, fallback_reply_text=raw_reply_text, fallback_send_reply=send_reply
                )
                return {
                    'ok': True,
                    'idempotent': False,
                    'changed': False,
                    'already_decided': True,
                    'choice_state': self._format_choice_state(cur),
                    **({'_recovery_reply': recovery} if recovery else {}),
                }

            status = 'submitted' if norm_disp == 'proceed' else 'declined'
            persist_send_reply = bool(norm_disp == 'proceed' and send_reply and reply_op and raw_reply_text.strip())
            persisted_reply_op = reply_op if persist_send_reply else None
            persisted_reply_text = raw_reply_text if persist_send_reply else ''
            selected_obj = {
                'card_kind': clean_kind,
                'card_topic': clean_topic,
                'card_title': clean_title,
                'selected_option_ids': opt_ids,
                'selected_labels': sel_labels,
                'unselected_labels': unsel_labels,
            }
            event_payload = {
                **selected_obj,
                'card_id': clean_card_id,
                'reason': clean_reason,
                'reply_message_id': reply_message_id if norm_disp == 'proceed' else None,
                'reply_op': persisted_reply_op,
                'reply_text': _redact_grant_tokens(persisted_reply_text)[:1000] if persist_send_reply else '',
                'send_reply': persist_send_reply,
            }
            ctx = self._freeze_feedback_context(msg_row)
            self.db.execute(
                """INSERT INTO chat_feedback_events(
                       operation_id, event_type, message_id, card_key, disposition,
                       payload_json, context_json, device_id, created_at
                   ) VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    op,
                    'choice_decided',
                    mid,
                    ckey,
                    norm_disp,
                    json.dumps(event_payload, ensure_ascii=False, separators=(',', ':')),
                    json.dumps(ctx, ensure_ascii=False, separators=(',', ':')),
                    clean_device,
                    ts,
                ),
            )
            self.db.execute(
                """INSERT INTO chat_choice_states(
                       message_id, card_key, card_id, disposition, status,
                       selected_json, reason, reply_message_id, reply_op, reply_text, send_reply,
                       operation_id, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    mid,
                    ckey,
                    clean_card_id,
                    norm_disp,
                    status,
                    json.dumps(selected_obj, ensure_ascii=False, separators=(',', ':')),
                    clean_reason,
                    reply_message_id if norm_disp == 'proceed' else None,
                    persisted_reply_op,
                    persisted_reply_text,
                    1 if persist_send_reply else 0,
                    op,
                    ts,
                ),
            )
            inserted_row = self.db.execute(
                'SELECT * FROM chat_choice_states WHERE message_id=? AND card_key=?',
                (mid, ckey),
            ).fetchone()
            return {
                'ok': True,
                'idempotent': False,
                'changed': True,
                'already_decided': False,
                'choice_state': self._format_choice_state(inserted_row),
                **(
                    {'_recovery_reply': {'reply_op': persisted_reply_op, 'reply_text': persisted_reply_text}}
                    if persist_send_reply
                    else {}
                ),
            }

    def append_assistant(self, key, content, created, run_id=None, attachments=None, confirmation=None):
        attachments_json = json.dumps(attachments, ensure_ascii=False) if attachments else None
        with self.db:
            found = self.db.execute('SELECT id, attachments_json FROM messages WHERE source_key=?', (key,)).fetchone()
            if found:
                if attachments_json and not found['attachments_json']:
                    self.db.execute('UPDATE messages SET attachments_json=? WHERE id=?', (attachments_json, found['id']))
                return found['id']
            identifier = 'assistant-' + hashlib.sha256(key.encode()).hexdigest()[:32]
            self.db.execute(
                'INSERT INTO messages(id,role,content,created_at,run_id,source_key,attachments_json,confirmation_json) VALUES(?,?,?,?,?,?,?,?)',
                (identifier, 'assistant', content, created, run_id, key, attachments_json,
                 json.dumps(confirmation, ensure_ascii=False) if confirmation else None),
            )
            self.message_event(identifier)
        return identifier

    def append_legacy(self, key, role, content, created, run_id, session):
        # Backfill is presentation only: never replay old inputs or send new notifications.
        if self.db.execute('SELECT 1 FROM messages WHERE source_key=?', (key,)).fetchone(): return
        identifier = 'legacy-' + hashlib.sha256(key.encode()).hexdigest()[:32]
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO messages(id,role,content,created_at,run_id,source_key,source_session) VALUES(?,?,?,?,?,?,?)',
                (identifier, role, content, created, run_id, key, session))
            self.message_event(identifier)

    def project_assistant(self, admission, ordinal, content, created, run_id, attachments=None):
        # Interim callbacks and native persisted messages have independent ordinals.
        # Never let the first acknowledgement consume the final answer's identity.
        key = f'native-turn:{admission}:{ordinal}'
        attachments_json = json.dumps(attachments, ensure_ascii=False) if attachments else None
        with self.db:
            found = self.db.execute('SELECT id, attachments_json FROM messages WHERE source_key=?', (key,)).fetchone()
            if found:
                if attachments_json and not found['attachments_json']:
                    self.db.execute('UPDATE messages SET attachments_json=? WHERE id=?', (attachments_json, found['id']))
                return found['id']
            previous = self.db.execute('SELECT id,content,attachments_json FROM messages WHERE source_key=?',
                                       (f'turn:{admission}:{ordinal}',)).fetchone()
            if previous is None or previous['content'] != content:
                previous = self.db.execute("SELECT id,content,attachments_json FROM messages WHERE source_key LIKE ? AND run_id=? AND content=? ORDER BY seq LIMIT 1",
                                           (f'interim:{admission}:%', run_id, content)).fetchone()
            if previous is not None and previous['content'] == content:
                # Preserve already-rendered IDs and cursor positions when upgrading or
                # when the runtime persists an interim callback as a native assistant row.
                if attachments_json and not previous['attachments_json']:
                    self.db.execute('UPDATE messages SET source_key=?, attachments_json=? WHERE id=?', (key, attachments_json, previous['id']))
                else:
                    self.db.execute('UPDATE messages SET source_key=? WHERE id=?', (key, previous['id']))
                return previous['id']
        return self.append_assistant(key, content, created, run_id, attachments=attachments)

    def message_event(self, identifier):
        message = self.db.execute('SELECT * FROM messages WHERE id=?', (identifier,)).fetchone()
        self.events.append('message.created', {'message': self._format_message(message)})
