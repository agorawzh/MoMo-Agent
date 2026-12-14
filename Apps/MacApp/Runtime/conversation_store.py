"""Durable product inbox, visible messages, completion receipts and notification outbox.

DeepSeek Harness owns execution sessions.
"""
import base64
from collections.abc import Iterator
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
import uuid
from aiohttp import web
from conversation_events import ConversationEvents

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
_BINARY_FILE_BYTES = 3 * 1024 * 1024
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


def collect_deliverable_attachments(
    text: str | None,
    *,
    allowed_roots: list[Path] | tuple[Path, ...],
    extra_dirs: list[Path] | tuple[Path, ...] = (),
    source_key: str = "",
    max_items: int = 4,
    max_text_bytes: int = 512_000,
    max_image_bytes: int = 1_048_576,
    max_binary_bytes: int = _BINARY_FILE_BYTES,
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
        limit = max_text_bytes if is_text else (max_image_bytes if image_type else max_binary_bytes)
        too_large = "文本附件超过大小上限。" if is_text else f"单文件超过 {limit / 1048576:g} MiB 上限。"
        if st.st_size > limit or (is_text and total_text_bytes + st.st_size > max_text_bytes * 2):
            _file_failure(rp, too_large)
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
            if total_text_bytes + encoded_bytes > max_text_bytes * 2:
                _file_failure(rp, too_large)
                continue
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
            else:
                _file_failure(rp, "本条消息的附件总量超限，请拆开发送。")
        else:
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            item = {
                "id": att_id,
                "name": rp.name,
                "kind": "image" if image_type else "document",
                "media_type": image_type or _DELIVERABLE_BINARY_TYPES[ext],
                "byte_count": len(raw_bytes),
                "data": b64,
            }
            if image_type in {"image/png", "image/jpeg"} and len(raw_bytes) <= 64_000:
                item["preview"] = b64
            if not _append(item):
                _file_failure(rp, "本条消息的附件总量超限，请拆开发送。")

    return attachments or None

class ProductStore:
    # Inputs survive restarts and are never pruned. Keep this minimum guarantee
    # stable for the lifetime of the paired instance, including across upgrades.
    MESSAGE_RETENTION_SECONDS = 86400

    def __init__(self, path, connection):
        self.notification_available = False
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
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
        # No tool invocation survives a product process restart.
        self.db.execute("UPDATE computer_calls SET state='ended' WHERE state!='ended'")
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO works(id,native_root,title,created_at,context_through_seq,context_json) VALUES(?,?,?,?,?,?)',
                (self.identity['root'],self.identity['root'],'之前的对话',time.time(),0,'[]'))
            self.db.execute('UPDATE inputs SET work_id=? WHERE work_id IS NULL',(self.identity['root'],))
        Path(path).chmod(0o600)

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
        return json.dumps(value, ensure_ascii=False, separators=(',', ':'))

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
        return dict(data=data, next_cursor=cursor, has_more=more)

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
