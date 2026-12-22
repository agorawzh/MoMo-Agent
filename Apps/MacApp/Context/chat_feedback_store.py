"""Managed Markdown persistence, tombstone sync, archival, and CRUD store for learned preferences.

Split from `chat_feedback.py` and shared with `momo_memory.py` so managed `<!-- momo-fb:... -->`
block parsing has a single source of truth and all SQLite + Markdown mutations enforce atomic
fail-closed consistency (never committing `status='active'` when Markdown persistence fails).
"""
from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3
import time
from typing import Any
import uuid

from chat_feedback_sources import (
    ALLOWED_TARGET_FILES,
    COLD_ARCHIVE_DAYS,
    LEARNINGS_HOT_MAX_CHARS,
    PROACTIVE_PREFERENCES_HOT_MAX_CHARS,
    RULE_PRIORITY,
    _NON_WORD_NORM_RE,
    _merge_evidence,
    _open_conversation_db,
    _parse_evidence_map,
    _redact_grant_tokens,
    _safe_int,
    _serialize_evidence_map,
    _table_exists,
)

log = logging.getLogger("momo.chat_feedback")

# ── Shared Managed-Block Constants & Pure Helpers (reused by momo_memory.py) ──

MANAGED_BLOCK_START = "<!-- momo-fb:start -->"
MANAGED_BLOCK_END = "<!-- momo-fb:end -->"
ARCHIVE_BLOCK_START = "<!-- momo-fb-archive:start -->"
ARCHIVE_BLOCK_END = "<!-- momo-fb-archive:end -->"

_MANAGED_HEADING_BY_FILE = {
    "LEARNINGS.md": "## 学到的偏好",
    "PROACTIVE_PREFERENCES.md": "## 近期学到的互动偏好",
}
_COLD_ARCHIVE_HEADING = "## 历史归档"
_HOT_STOP_HEADINGS = ("## 历史归档", "## 观察池", "## Archive", "## Archived", "## Observing")
_RULE_MARKER_RE = re.compile(r"\s*<!--\s*momo-fb:([A-Za-z0-9_.:-]+)\s*-->\s*$")
_ANY_RULE_MARKER_RE = re.compile(r"<!--\s*momo-fb:([A-Za-z0-9_.:-]+)\s*-->")
_SOURCE_TAG_SUFFIX_RE = re.compile(r"\s*[（(](?:来自[^）)]{1,48}|已编辑)[）)]\s*$")


class PreferencePersistenceError(RuntimeError):
    """Raised when Markdown persistence fails so SQLite transactions roll back without split-brain."""


@contextmanager
def _dual_store_locks(data_dir: Path, *, include_user_md: bool = True):
    """Acquire dual-store file locks in strict global acyclic order: `.notebooks.lock` -> `USER.md.lock`."""
    from momo_memory import MoMoMemory

    mem = MoMoMemory(Path(data_dir))
    with mem.notebook_lock():
        if include_user_md:
            with mem.user_md_lock():
                yield
        else:
            yield


@contextmanager
def _immediate_tx(conn: sqlite3.Connection):
    """Execute an explicit SQLite `BEGIN IMMEDIATE` transaction, rolling back unless `commit()` is called."""
    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    conn.execute("BEGIN IMMEDIATE")
    committed = False
    try:
        def _commit() -> None:
            nonlocal committed
            if not committed:
                conn.execute("COMMIT")
                committed = True

        yield _commit
    finally:
        if not committed:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        conn.isolation_level = prev_isolation


def find_managed_block_bounds(lines: list[str], start_marker: str, end_marker: str) -> tuple[int | None, int | None]:
    """Return `(start_idx, end_idx)` for an intact delimited managed block, or `(None, None)`."""
    start_idx = next((i for i, ln in enumerate(lines) if ln.strip() == start_marker), None)
    if start_idx is None:
        return None, None
    end_idx = next((i for i in range(start_idx + 1, len(lines)) if lines[i].strip() == end_marker), None)
    if end_idx is None:
        return None, None
    return start_idx, end_idx


# Alias for internal backwards compatibility.
_find_managed_block_bounds = find_managed_block_bounds


def extract_marked_block(text: str, start_marker: str, end_marker: str) -> tuple[str | None, str]:
    """Return `(block_text, heading_above)` for a delimited managed feedback block, if intact."""
    lines = text.splitlines()
    start_idx, end_idx = find_managed_block_bounds(lines, start_marker, end_marker)
    if start_idx is None or end_idx is None:
        return None, ""
    heading = ""
    for j in range(start_idx - 1, -1, -1):
        stripped = lines[j].strip()
        if not stripped:
            continue
        if stripped.startswith("## "):
            heading = stripped
        break
    return "\n".join(lines[start_idx : end_idx + 1]), heading


def replace_or_insert_marked_block(
    text: str,
    block_text: str,
    *,
    start_marker: str,
    end_marker: str,
    preferred_heading: str,
    before_heading: str = "",
) -> str:
    """Restore an exact managed feedback block into `text` without duplicating rule lines."""
    lines = text.splitlines()
    start_idx, end_idx = find_managed_block_bounds(lines, start_marker, end_marker)
    if start_idx is not None and end_idx is not None:
        merged = lines[:start_idx] + block_text.splitlines() + lines[end_idx + 1 :]
        return "\n".join(merged).strip()

    # Strip any stray copies of markers/rule IDs already covered by the restored block.
    covered_ids = set(_ANY_RULE_MARKER_RE.findall(block_text)) - {"start", "end"}
    cleaned_lines: list[str] = []
    for ln in lines:
        if ln.strip() in (start_marker, end_marker):
            continue
        ids_in_line = set(_ANY_RULE_MARKER_RE.findall(ln)) - {"start", "end"}
        if ids_in_line and ids_in_line.issubset(covered_ids):
            continue
        cleaned_lines.append(ln)

    block_lines = block_text.splitlines()
    if preferred_heading:
        h_idx = next((i for i, ln in enumerate(cleaned_lines) if ln.strip() == preferred_heading), None)
        if h_idx is not None:
            insert_at = h_idx + 1
            while insert_at < len(cleaned_lines) and not cleaned_lines[insert_at].strip().startswith("## "):
                insert_at += 1
            while insert_at > h_idx + 1 and not cleaned_lines[insert_at - 1].strip():
                insert_at -= 1
            cleaned_lines[insert_at:insert_at] = block_lines
            return "\n".join(cleaned_lines).strip()

    if before_heading:
        b_idx = next((i for i, ln in enumerate(cleaned_lines) if ln.strip() == before_heading), None)
        if b_idx is not None:
            insertion = ([preferred_heading] if preferred_heading else []) + block_lines + [""]
            if b_idx > 0 and cleaned_lines[b_idx - 1].strip():
                insertion = [""] + insertion
            cleaned_lines[b_idx:b_idx] = insertion
            return "\n".join(cleaned_lines).strip()

    if cleaned_lines and cleaned_lines[-1].strip():
        cleaned_lines.append("")
    if preferred_heading:
        cleaned_lines.append(preferred_heading)
    cleaned_lines.extend(block_lines)
    return "\n".join(cleaned_lines).strip()


def preserve_managed_feedback_blocks(existing: str, incoming: str, rel_posix: str = "") -> str:
    """Force-preserve host-managed `momo-fb` blocks when Dream/agent calls `write_notebook(mode='replace')`."""
    if not existing or "<!-- momo-fb" not in existing:
        return incoming
    result = incoming
    default_heading = _MANAGED_HEADING_BY_FILE.get(Path(rel_posix).name, "")
    active_block, active_heading = extract_marked_block(existing, MANAGED_BLOCK_START, MANAGED_BLOCK_END)
    archive_block, archive_heading = extract_marked_block(existing, ARCHIVE_BLOCK_START, ARCHIVE_BLOCK_END)

    if active_block is not None:
        result = replace_or_insert_marked_block(
            result,
            active_block,
            start_marker=MANAGED_BLOCK_START,
            end_marker=MANAGED_BLOCK_END,
            preferred_heading=active_heading or default_heading,
            before_heading=_COLD_ARCHIVE_HEADING,
        )
    else:
        # Legacy files that have `<!-- momo-fb:rule_xxx -->` lines without explicit start/end delimiters:
        legacy_lines = [
            ln for ln in existing.splitlines()
            if _ANY_RULE_MARKER_RE.search(ln)
            and ln.strip() not in (MANAGED_BLOCK_START, MANAGED_BLOCK_END, ARCHIVE_BLOCK_START, ARCHIVE_BLOCK_END)
        ]
        if legacy_lines:
            wrapped = "\n".join([MANAGED_BLOCK_START, *legacy_lines, MANAGED_BLOCK_END])
            result = replace_or_insert_marked_block(
                result,
                wrapped,
                start_marker=MANAGED_BLOCK_START,
                end_marker=MANAGED_BLOCK_END,
                preferred_heading=default_heading,
                before_heading=_COLD_ARCHIVE_HEADING,
            )

    if archive_block is not None:
        result = replace_or_insert_marked_block(
            result,
            archive_block,
            start_marker=ARCHIVE_BLOCK_START,
            end_marker=ARCHIVE_BLOCK_END,
            preferred_heading=archive_heading or _COLD_ARCHIVE_HEADING,
        )
    return result


# ── Rule Signatures & Hot-Section Extraction ──────────────────────────────────


def rule_signature(target_file: str, rule_text: str) -> str:
    """Deterministic canonical signature for dedupe and revoked-rule tombstone matching."""
    cleaned = _RULE_MARKER_RE.sub("", str(rule_text or "").strip())
    cleaned = _SOURCE_TAG_SUFFIX_RE.sub("", cleaned).strip()
    if cleaned.startswith(("- ", "* ", "• ")):
        cleaned = cleaned[2:].strip()
    norm_text = _NON_WORD_NORM_RE.sub("", cleaned).lower()
    norm_target = str(target_file or "LEARNINGS.md").strip().upper()
    digest = hashlib.sha256(f"{norm_target}:{norm_text}".encode("utf-8")).hexdigest()[:24]
    return f"sig_{digest}"


def _rule_text_fingerprint(rule_text: str) -> str:
    cleaned = _RULE_MARKER_RE.sub("", str(rule_text or "").strip())
    cleaned = _SOURCE_TAG_SUFFIX_RE.sub("", cleaned).strip()
    if cleaned.startswith(("- ", "* ", "• ")):
        cleaned = cleaned[2:].strip()
    return _NON_WORD_NORM_RE.sub("", cleaned).lower()


def extract_hot_learnings(markdown: str | None, *, max_chars: int = LEARNINGS_HOT_MAX_CHARS) -> str:
    """Extract only the active hot-injection section of LEARNINGS.md within the hard char cap."""
    raw = str(markdown or "").strip()
    if not raw:
        return ""
    kept: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if any(stripped.startswith(h) for h in _HOT_STOP_HEADINGS):
            break
        kept.append(line)
    active = "\n".join(kept).strip()
    if not active:
        return ""
    if len(active) <= max_chars:
        return active
    return active[: max(0, max_chars - 1)].rstrip() + "…"


# ── Managed Markdown Sync, Tombstone Detection & 45-Day Cold Archival ─────────


def _format_managed_bullet(rule_id: str, rule_text: str, source_tag: str) -> str:
    clean_text = _RULE_MARKER_RE.sub("", str(rule_text or "").strip())
    clean_text = _SOURCE_TAG_SUFFIX_RE.sub("", clean_text).strip()
    if clean_text.startswith(("- ", "* ", "• ")):
        clean_text = clean_text[2:].strip()
    clean_tag = str(source_tag or "").strip()[:40]
    suffix = f"（{clean_tag}）" if clean_tag else ""
    return f"- {clean_text}{suffix} <!-- momo-fb:{rule_id} -->"


def _strip_managed_bullet_text(line: str) -> str:
    body = _RULE_MARKER_RE.sub("", line.strip())
    if body.startswith(("- ", "* ", "• ")):
        body = body[2:].strip()
    body = _SOURCE_TAG_SUFFIX_RE.sub("", body).strip()
    return body


def _read_target_markdown(data_dir: Path, target_file: str) -> str | None:
    from momo_memory import MoMoMemory

    mem = MoMoMemory(Path(data_dir))
    fpath = mem.memories_dir / target_file
    if not fpath.is_file():
        return None
    try:
        return fpath.read_text(encoding="utf-8")
    except OSError:
        return None


def _ensure_managed_block(
    lines: list[str],
    *,
    heading: str,
    start_marker: str,
    end_marker: str,
    before_heading: str = "",
    adopt_legacy_markers: bool = False,
) -> tuple[list[str], int, int]:
    """Ensure `start_marker` .. `end_marker` exists under `heading`; return `(lines, start_idx, end_idx)`."""
    working = list(lines)
    start_idx, end_idx = find_managed_block_bounds(working, start_marker, end_marker)
    if start_idx is not None and end_idx is not None:
        return working, start_idx, end_idx

    # Clean stray orphan delimiter lines before recreating a valid pair.
    working = [ln for ln in working if ln.strip() not in (start_marker, end_marker)]

    adopted: list[str] = []
    if adopt_legacy_markers:
        arch_idx = next((i for i, ln in enumerate(working) if ln.strip() == _COLD_ARCHIVE_HEADING), None)
        limit = arch_idx if arch_idx is not None else len(working)
        kept: list[str] = []
        for idx, ln in enumerate(working):
            if idx < limit and _ANY_RULE_MARKER_RE.search(ln):
                adopted.append(ln)
            else:
                kept.append(ln)
        working = kept

    block = [start_marker, *adopted, end_marker]
    h_idx = next((i for i, ln in enumerate(working) if ln.strip() == heading), None)
    if h_idx is not None:
        insert_at = h_idx + 1
        while insert_at < len(working) and not working[insert_at].strip().startswith("## "):
            insert_at += 1
        while insert_at > h_idx + 1 and not working[insert_at - 1].strip():
            insert_at -= 1
        working[insert_at:insert_at] = block
    elif before_heading:
        b_idx = next((i for i, ln in enumerate(working) if ln.strip() == before_heading), None)
        if b_idx is not None:
            insertion = [heading, *block, ""]
            if b_idx > 0 and working[b_idx - 1].strip():
                insertion = [""] + insertion
            working[b_idx:b_idx] = insertion
        else:
            if working and working[-1].strip():
                working.append("")
            working.extend([heading, *block])
    else:
        if working and working[-1].strip():
            working.append("")
        working.extend([heading, *block])

    s_idx, e_idx = find_managed_block_bounds(working, start_marker, end_marker)
    assert s_idx is not None and e_idx is not None
    return working, s_idx, e_idx


def _enforce_hot_section_budget(
    markdown: str,
    *,
    max_chars: int,
    allow_archive: bool,
    keep_rule_id: str | None = None,
) -> tuple[str, list[str]]:
    """Keep the hot prefix under `max_chars`, demoting oldest managed bullets while keeping block bounds intact."""
    lines = markdown.splitlines()
    archive_idx = next((i for i, ln in enumerate(lines) if ln.strip() == _COLD_ARCHIVE_HEADING), None)
    hot_lines = lines[:archive_idx] if archive_idx is not None else list(lines)
    cold_lines = lines[archive_idx:] if archive_idx is not None else []
    demoted: list[str] = []
    demoted_ids: list[str] = []
    keep_id = str(keep_rule_id or "").strip()
    while len("\n".join(hot_lines).strip()) > max_chars:
        managed_idx: int | None = None
        managed_rule_id = ""
        for i, ln in enumerate(hot_lines):
            stripped = ln.strip()
            if stripped in (MANAGED_BLOCK_START, MANAGED_BLOCK_END, ARCHIVE_BLOCK_START, ARCHIVE_BLOCK_END):
                continue
            m = _ANY_RULE_MARKER_RE.search(ln)
            if not m:
                continue
            rid = m.group(1)
            if rid in ("start", "end"):
                continue
            if keep_id and rid == keep_id:
                continue
            managed_idx = i
            managed_rule_id = rid
            break
        if managed_idx is None:
            break
        demoted.append(hot_lines.pop(managed_idx))
        demoted_ids.append(managed_rule_id)
    if demoted and allow_archive:
        cold_lines, _as, a_end = _ensure_managed_block(
            cold_lines,
            heading=_COLD_ARCHIVE_HEADING,
            start_marker=ARCHIVE_BLOCK_START,
            end_marker=ARCHIVE_BLOCK_END,
        )
        for item in demoted:
            cold_lines.insert(a_end, item)
            a_end += 1
    merged = "\n".join(hot_lines).rstrip()
    if cold_lines:
        merged = merged + "\n\n" + "\n".join(cold_lines).lstrip()
    return merged.strip(), demoted_ids


def _upsert_rule_in_markdown_detailed(
    data_dir: Path,
    *,
    target_file: str,
    rule_id: str,
    rule_text: str,
    source_tag: str,
    archived: bool = False,
) -> tuple[bool, list[str], str]:
    """Atomically upsert a managed preference rule under `.notebooks.lock`; returns `(ok, demoted_ids, error)`."""
    if target_file not in ALLOWED_TARGET_FILES:
        raise ValueError(f"Unsupported target_file: {target_file}")
    from momo_memory import MoMoMemory

    mem = MoMoMemory(Path(data_dir))
    marker = f"<!-- momo-fb:{rule_id} -->"

    if target_file == "USER.md":
        if archived:
            ok_rm, _removed, err_rm = _remove_rule_from_markdown(
                data_dir, target_file="USER.md", rule_id=rule_id, rule_text=rule_text
            )
            return ok_rm, [], ("" if ok_rm else (err_rm or "Failed removing rule from USER.md"))
        entry_text = f"{rule_text.strip()} {marker}"
        try:
            with mem.user_md_lock(), mem.store() as store:
                existing_match = next((e for e in store.user_entries if marker in e), None)
                if existing_match is not None:
                    res = store.patch("user", existing_match, entry_text)
                else:
                    res = store.add("user", entry_text)
                ok = bool(res.get("success"))
                err = str(res.get("error") or res.get("message") or "") if not ok else ""
                return ok, [], err
        except OSError as exc:
            return False, [], str(exc)

    bullet = _format_managed_bullet(rule_id, rule_text, source_tag)
    demoted_ids: list[str] = []

    def _transform(existing: str | None) -> str:
        demoted_ids.clear()
        if existing is not None and existing.strip():
            base_text = existing
        elif target_file == "PROACTIVE_PREFERENCES.md":
            from life_pulse import DEFAULT_PROACTIVE_PREFERENCES_MD

            base_text = DEFAULT_PROACTIVE_PREFERENCES_MD
        else:
            base_text = "# MoMo 学习日志\n\n## 学到的偏好\n"

        # Remove any prior occurrence of this rule_id first (supports moving between hot & archive blocks).
        lines = [ln for ln in base_text.splitlines() if marker not in ln]
        if archived:
            lines, _s, end_idx = _ensure_managed_block(
                lines,
                heading=_COLD_ARCHIVE_HEADING,
                start_marker=ARCHIVE_BLOCK_START,
                end_marker=ARCHIVE_BLOCK_END,
            )
            lines.insert(end_idx, bullet)
        else:
            lines, _s, end_idx = _ensure_managed_block(
                lines,
                heading=_MANAGED_HEADING_BY_FILE[target_file],
                start_marker=MANAGED_BLOCK_START,
                end_marker=MANAGED_BLOCK_END,
                before_heading=_COLD_ARCHIVE_HEADING,
                adopt_legacy_markers=True,
            )
            lines.insert(end_idx, bullet)

        new_body = "\n".join(lines).strip()
        if not archived and target_file == "LEARNINGS.md":
            new_body, demoted = _enforce_hot_section_budget(
                new_body,
                max_chars=LEARNINGS_HOT_MAX_CHARS,
                allow_archive=True,
                keep_rule_id=rule_id,
            )
            demoted_ids.extend(demoted)
        elif not archived and target_file == "PROACTIVE_PREFERENCES.md":
            new_body, demoted = _enforce_hot_section_budget(
                new_body,
                max_chars=PROACTIVE_PREFERENCES_HOT_MAX_CHARS,
                allow_archive=False,
                keep_rule_id=rule_id,
            )
            demoted_ids.extend(demoted)
        return new_body

    try:
        res = mem.read_modify_write_notebook(target_file, _transform)
    except OSError as exc:
        return False, [], str(exc)
    ok = bool(res.get("success"))
    err = str(res.get("error") or res.get("message") or "") if not ok else ""
    return ok, (list(demoted_ids) if ok else []), err


def _upsert_rule_in_markdown(
    data_dir: Path,
    *,
    target_file: str,
    rule_id: str,
    rule_text: str,
    source_tag: str,
    archived: bool = False,
) -> tuple[bool, list[str]]:
    """Backwards-compatible wrapper returning `(success, demoted_rule_ids)`."""
    ok, demoted_ids, _err = _upsert_rule_in_markdown_detailed(
        data_dir,
        target_file=target_file,
        rule_id=rule_id,
        rule_text=rule_text,
        source_tag=source_tag,
        archived=archived,
    )
    return ok, demoted_ids


def _archive_demoted_rules(
    conn: sqlite3.Connection,
    demoted_ids: list[str],
    *,
    now_ts: float,
    commit: bool = True,
) -> int:
    """Sync hot-budget evicted rules to status='archived' in DB without revoking or writing tombstones."""
    clean_ids = [rid for rid in dict.fromkeys(str(x).strip() for x in demoted_ids) if rid]
    if not clean_ids:
        return 0
    placeholders = ",".join("?" for _ in clean_ids)
    sql = (
        f"UPDATE feedback_learned_rules SET status='archived', updated_at=? "
        f"WHERE status='active' AND id IN ({placeholders})"
    )
    params = (now_ts, *clean_ids)
    if commit:
        with conn:
            cur = conn.execute(sql, params)
            return int(cur.rowcount or 0)
    cur = conn.execute(sql, params)
    return int(cur.rowcount or 0)


def _upsert_revoked_tombstone(
    conn: sqlite3.Connection,
    *,
    signature: str,
    rule_text: str,
    target_file: str,
    revoked_at: float,
) -> None:
    conn.execute(
        """INSERT INTO feedback_revoked_rules(signature, rule_text, target_file, revoked_at)
           VALUES(?,?,?,?)
           ON CONFLICT(signature) DO UPDATE SET revoked_at=excluded.revoked_at""",
        (signature, rule_text, target_file, revoked_at),
    )


def _remove_rule_from_markdown(
    data_dir: Path,
    *,
    target_file: str,
    rule_id: str,
    rule_text: str = "",
) -> tuple[bool, bool, str]:
    """Remove a managed rule from Markdown under `.notebooks.lock`; returns `(ok, removed, error)`.

    Distinguishes write/lock/I/O failures (`ok=False`) from idempotent no-op removals where the
    marker is already absent (`ok=True, removed=False`) so callers never split-brain SQLite vs disk.
    """
    if target_file not in ALLOWED_TARGET_FILES:
        return False, False, f"Unsupported target_file: {target_file}"
    from momo_memory import MoMoMemory

    mem = MoMoMemory(Path(data_dir))
    marker = f"<!-- momo-fb:{rule_id} -->"
    if target_file == "USER.md":
        try:
            with mem.user_md_lock(), mem.store() as store:
                # Strict marker-only removal on USER.md so hand-written user entries are never touched.
                match = next((e for e in store.user_entries if marker in e), None)
                if match is None:
                    return True, False, ""
                res = store.remove("user", match)
                ok = bool(res.get("success"))
                err = str(res.get("error") or res.get("message") or "") if not ok else ""
                return ok, ok, err
        except OSError as exc:
            return False, False, str(exc)

    fp = _rule_text_fingerprint(rule_text) if rule_text else ""
    removed_flag = False

    def _transform(existing: str | None) -> str | None:
        nonlocal removed_flag
        removed_flag = False
        if existing is None:
            return None
        old_lines = existing.splitlines()
        new_lines: list[str] = []
        in_managed = False
        in_archive = False
        for ln in old_lines:
            stripped = ln.strip()
            if stripped == MANAGED_BLOCK_START:
                in_managed = True
                new_lines.append(ln)
                continue
            if stripped == MANAGED_BLOCK_END:
                in_managed = False
                new_lines.append(ln)
                continue
            if stripped == ARCHIVE_BLOCK_START:
                in_archive = True
                new_lines.append(ln)
                continue
            if stripped == ARCHIVE_BLOCK_END:
                in_archive = False
                new_lines.append(ln)
                continue
            if marker in ln:
                removed_flag = True
                continue
            # Fingerprint fallback is strictly scoped inside managed blocks so hand-written user bullets are never touched.
            if (
                (in_managed or in_archive)
                and fp
                and stripped.startswith(("- ", "* ", "• "))
                and _rule_text_fingerprint(ln) == fp
            ):
                removed_flag = True
                continue
            new_lines.append(ln)
        if not removed_flag:
            return None
        new_body = "\n".join(new_lines).strip()
        return new_body or f"# {Path(target_file).stem}"

    try:
        with mem.notebook_lock():
            kind, clean_slug, rel_posix, full_path = mem.resolve_notebook_target(path=target_file)
            if mem._is_deleted_notebook(kind, clean_slug, rel_posix) or not full_path.is_file():
                return True, False, ""
            res = mem.read_modify_write_notebook(target_file, _transform)
    except OSError as exc:
        return False, False, str(exc)
    ok = bool(res.get("success"))
    err = str(res.get("error") or res.get("message") or "") if not ok else ""
    if not ok and "was deleted by user" in err:
        return True, False, ""
    return ok, (removed_flag if ok else False), err


def _apply_live_markdown_edit_in_tx(
    conn: sqlite3.Connection,
    *,
    row: sqlite3.Row,
    target_file: str,
    matched_line: str,
    now_ts: float,
) -> bool:
    """Sync a user's manual Markdown edit of a managed active rule inside an open SQLite transaction."""
    live_text = _strip_managed_bullet_text(matched_line)
    if not live_text or _rule_text_fingerprint(live_text) == _rule_text_fingerprint(row["rule_text"]):
        return False
    rule_id = row["id"]
    new_sig = rule_signature(target_file, live_text)
    conflict = conn.execute(
        "SELECT 1 FROM feedback_learned_rules WHERE signature=? AND id != ?",
        (new_sig, rule_id),
    ).fetchone()
    if conflict is not None:
        return False
    cur = conn.execute(
        """UPDATE feedback_learned_rules
           SET rule_text=?, signature=?, user_edited=1, source_priority=?,
               source_tag='已编辑', updated_at=?
           WHERE id=? AND status='active'""",
        (live_text[:400], new_sig, RULE_PRIORITY["user_edited"], now_ts, rule_id),
    )
    return cur.rowcount == 1


def _revoke_active_rule_with_tombstone_in_tx(
    conn: sqlite3.Connection,
    *,
    row: sqlite3.Row,
    target_file: str,
    now_ts: float,
) -> bool:
    """CAS-transition an active rule to revoked and write a tombstone ONLY when `rowcount == 1`."""
    cur = conn.execute(
        "UPDATE feedback_learned_rules SET status='revoked', updated_at=? WHERE id=? AND status='active'",
        (now_ts, row["id"]),
    )
    if cur.rowcount != 1:
        return False
    _upsert_revoked_tombstone(
        conn,
        signature=row["signature"],
        rule_text=row["rule_text"],
        target_file=target_file,
        revoked_at=now_ts,
    )
    return True


def sync_user_markdown_deletions(data_dir: Path, *, now_ts: float | None = None) -> dict[str, int]:
    """Detect user manual deletions/edits strictly under `.notebooks.lock` -> `USER.md.lock` -> `BEGIN IMMEDIATE`."""
    base = Path(data_dir)
    ts = float(time.time() if now_ts is None else now_ts)
    revoked_count = 0
    edited_count = 0
    archived_count = 0
    # Strict acyclic lock order: `.notebooks.lock` -> `USER.md.lock` -> SQLite `BEGIN IMMEDIATE`.
    with _dual_store_locks(base, include_user_md=True):
        conn = _open_conversation_db(base, readonly=False)
        if conn is None:
            return {"revoked": 0, "edited": 0, "archived": 0}
        with closing(conn), _immediate_tx(conn) as commit:
            active_rows = conn.execute(
                "SELECT * FROM feedback_learned_rules WHERE status='active'"
            ).fetchall()
            if not active_rows:
                return {"revoked": 0, "edited": 0, "archived": 0}
            active_user_ids = {row["id"] for row in active_rows if row["target_file"] == "USER.md"}
            cache: dict[str, str | None] = {}
            user_markers_cache: set[str] | None = None
            for row in active_rows:
                tfile = row["target_file"]
                if tfile not in cache:
                    cache[tfile] = _read_target_markdown(base, tfile)
                content = cache[tfile]
                rule_id = row["id"]
                marker = f"<!-- momo-fb:{rule_id} -->"
                # Missing file or OSError -> NEVER bulk-revoke or write false tombstones.
                if content is None:
                    continue

                if tfile == "USER.md":
                    if not content.strip():
                        continue
                    matched_line = next((ln for ln in content.splitlines() if marker in ln), None)
                    if matched_line is not None:
                        if _apply_live_markdown_edit_in_tx(
                            conn,
                            row=row,
                            target_file=tfile,
                            matched_line=matched_line,
                            now_ts=ts,
                        ):
                            edited_count += 1
                        continue
                    # USER.md has no managed block delimiters: only tombstone when other managed momo-fb
                    # markers remain present AND only this active rule's marker disappeared.
                    if user_markers_cache is None:
                        user_markers_cache = {
                            m.group(1)
                            for m in _ANY_RULE_MARKER_RE.finditer(content)
                            if m.group(1) not in ("start", "end")
                        }
                    other_markers_present = bool(user_markers_cache - {rule_id})
                    missing_active_user_ids = active_user_ids - user_markers_cache
                    if not other_markers_present or missing_active_user_ids != {rule_id}:
                        continue
                    expected_fp = _rule_text_fingerprint(row["rule_text"])
                    still_present = bool(
                        expected_fp
                        and any(expected_fp in _rule_text_fingerprint(ln) for ln in content.splitlines() if ln.strip())
                    )
                    if not still_present and _revoke_active_rule_with_tombstone_in_tx(
                        conn,
                        row=row,
                        target_file=tfile,
                        now_ts=ts,
                    ):
                        revoked_count += 1
                    continue

                lines = content.splitlines()
                start_idx, end_idx = find_managed_block_bounds(lines, MANAGED_BLOCK_START, MANAGED_BLOCK_END)
                arch_start, arch_end = find_managed_block_bounds(lines, ARCHIVE_BLOCK_START, ARCHIVE_BLOCK_END)
                if arch_start is not None and arch_end is not None:
                    archive_lines = lines[arch_start + 1 : arch_end]
                else:
                    cold_idx = next((i for i, ln in enumerate(lines) if ln.strip() == _COLD_ARCHIVE_HEADING), None)
                    archive_lines = lines[cold_idx + 1 :] if cold_idx is not None else []

                if start_idx is not None and end_idx is not None:
                    managed_lines = lines[start_idx + 1 : end_idx]
                    matched_line = next((ln for ln in managed_lines if marker in ln), None)
                    if matched_line is not None:
                        if _apply_live_markdown_edit_in_tx(
                            conn,
                            row=row,
                            target_file=tfile,
                            matched_line=matched_line,
                            now_ts=ts,
                        ):
                            edited_count += 1
                        continue
                else:
                    managed_lines = []

                # If the marker moved into the cold archive block (e.g. hot-budget demotion),
                # sync DB status to 'archived' — NEVER revoke and NEVER write a tombstone.
                if any(marker in ln for ln in archive_lines):
                    cur = conn.execute(
                        "UPDATE feedback_learned_rules SET status='archived', updated_at=? WHERE id=? AND status='active'",
                        (ts, rule_id),
                    )
                    if cur.rowcount == 1:
                        archived_count += 1
                    continue

                # Only inspect deletions when managed block boundaries are intact (never bulk-revoke if block missing).
                if start_idx is None or end_idx is None:
                    continue

                expected_fp = _rule_text_fingerprint(row["rule_text"])
                still_present = bool(
                    expected_fp
                    and any(expected_fp in _rule_text_fingerprint(ln) for ln in managed_lines if ln.strip())
                )
                if not still_present and _revoke_active_rule_with_tombstone_in_tx(
                    conn,
                    row=row,
                    target_file=tfile,
                    now_ts=ts,
                ):
                    revoked_count += 1
            commit()
    return {"revoked": revoked_count, "edited": edited_count, "archived": archived_count}


def archive_stale_rules(
    data_dir: Path,
    *,
    now_ts: float | None = None,
    archive_after_days: float = COLD_ARCHIVE_DAYS,
) -> int:
    """Move unedited active rules without fresh evidence for >45 days to archived/cold storage."""
    base = Path(data_dir)
    ts = float(time.time() if now_ts is None else now_ts)
    cutoff = ts - float(archive_after_days) * 86400.0

    # Strict acyclic lock order: `.notebooks.lock` -> `USER.md.lock` -> SQLite `BEGIN IMMEDIATE`.
    with _dual_store_locks(base, include_user_md=True):
        conn = _open_conversation_db(base, readonly=False)
        if conn is None:
            return 0
        archived = 0
        with closing(conn):
            candidate_ids = [
                str(r["id"])
                for r in conn.execute(
                    """SELECT id FROM feedback_learned_rules
                       WHERE status='active' AND user_edited=0 AND last_evidenced_at < ?""",
                    (cutoff,),
                ).fetchall()
            ]
            for rid in candidate_ids:
                with _immediate_tx(conn) as commit:
                    row = conn.execute(
                        """SELECT * FROM feedback_learned_rules
                           WHERE id=? AND status='active' AND user_edited=0 AND last_evidenced_at < ?""",
                        (rid, cutoff),
                    ).fetchone()
                    if row is None:
                        continue
                    tfile = row["target_file"]
                    if tfile == "LEARNINGS.md":
                        ok, _ = _upsert_rule_in_markdown(
                            base,
                            target_file=tfile,
                            rule_id=rid,
                            rule_text=row["rule_text"],
                            source_tag=row["source_tag"],
                            archived=True,
                        )
                        if not ok:
                            log.warning("Skipping stale archive for rule %s: Markdown write failed", rid)
                            continue
                    else:
                        rm_ok, _removed, rm_err = _remove_rule_from_markdown(
                            base,
                            target_file=tfile,
                            rule_id=rid,
                            rule_text=row["rule_text"],
                        )
                        if not rm_ok:
                            log.warning("Skipping stale archive for rule %s: Markdown removal failed (%s)", rid, rm_err)
                            continue
                    cur = conn.execute(
                        "UPDATE feedback_learned_rules SET status='archived', updated_at=? WHERE id=? AND status='active'",
                        (ts, rid),
                    )
                    if cur.rowcount == 1:
                        commit()
                        archived += 1
        return archived


def run_idle_maintenance(data_dir: str | Path, *, now_ts: float | None = None) -> dict[str, int]:
    """Low-frequency idle maintenance for manual Markdown sync and 45-day stale archival (never called on GET)."""
    base = Path(data_dir)
    if not (base / "runtime" / "conversation.sqlite").is_file():
        return {"revoked": 0, "edited": 0, "archived": 0}
    ts = float(time.time() if now_ts is None else now_ts)
    sync_res = sync_user_markdown_deletions(base, now_ts=ts)
    archived = sync_res["archived"] + archive_stale_rules(base, now_ts=ts)
    return {"revoked": sync_res["revoked"], "edited": sync_res["edited"], "archived": archived}


def _load_revoked_tombstones(conn: sqlite3.Connection) -> tuple[set[str], set[str], list[dict[str, Any]]]:
    """Query fresh revoked signatures, fingerprints, and raw tombstone rows from SQLite."""
    revoked_rows = [
        dict(r)
        for r in conn.execute("SELECT signature, rule_text, target_file, revoked_at FROM feedback_revoked_rules").fetchall()
    ]
    revoked_sigs = {r["signature"] for r in revoked_rows if r.get("signature")}
    revoked_fps: set[str] = set()
    for r in revoked_rows:
        tfile = str(r.get("target_file") or "")
        rtext = str(r.get("rule_text") or "")
        if tfile and rtext:
            revoked_sigs.add(rule_signature(tfile, rtext))
        fp = _rule_text_fingerprint(rtext)
        if fp:
            revoked_fps.add(fp)
    return revoked_sigs, revoked_fps, revoked_rows


def _load_revoked_and_active(
    conn: sqlite3.Connection,
) -> tuple[set[str], set[str], list[dict[str, Any]], list[dict[str, Any]]]:
    revoked_sigs, revoked_fps, revoked_rows = _load_revoked_tombstones(conn)
    # Two indexed equality queries hitting feedback_learned_rules_status_updated(status, updated_at DESC)
    # without SQLite TEMP B-TREE FOR ORDER BY.
    active_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM feedback_learned_rules WHERE status='active' ORDER BY updated_at DESC"
        ).fetchall()
    ]
    observing_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM feedback_learned_rules WHERE status='observing' ORDER BY updated_at DESC"
        ).fetchall()
    ]
    combined_rows = sorted(
        active_rows + observing_rows,
        key=lambda r: float(r.get("updated_at") or 0.0),
        reverse=True,
    )
    return revoked_sigs, revoked_fps, revoked_rows, combined_rows


def _matches_revoked_rule(
    target_file: str,
    candidate_text: str,
    revoked_sigs: set[str],
    revoked_fps: set[str],
) -> bool:
    if rule_signature(target_file, candidate_text) in revoked_sigs:
        return True
    fp = _rule_text_fingerprint(candidate_text)
    return bool(fp and fp in revoked_fps)


def mark_feedback_distilled(
    data_dir: str | Path,
    *,
    through_seq: int | None = None,
    run_id: str | None = None,
    status: str = "done",
    summary: dict[str, Any] | None = None,
    now_ts: float | None = None,
) -> int:
    """Advance chat_feedback_events.distilled_at up to through_seq and record a distill run."""
    base = Path(data_dir)
    if not (base / "runtime" / "conversation.sqlite").is_file():
        return 0
    ts = float(time.time() if now_ts is None else now_ts)
    conn = _open_conversation_db(base, readonly=False)
    if conn is None:
        return 0
    with closing(conn):
        if through_seq is None:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM chat_feedback_events WHERE distilled_at IS NULL"
            ).fetchone()
            target_seq = int(row[0] or 0) if row else 0
        else:
            target_seq = int(through_seq)
        if target_seq <= 0:
            return 0
        with conn:
            updated = conn.execute(
                "UPDATE chat_feedback_events SET distilled_at=? WHERE distilled_at IS NULL AND seq <= ?",
                (ts, target_seq),
            ).rowcount
            rid = str(run_id or f"distill-{uuid.uuid4().hex[:12]}")
            conn.execute(
                """INSERT OR REPLACE INTO feedback_distill_runs(id, through_seq, event_count, status, summary_json, created_at)
                   VALUES(?,?,?,?,?,?)""",
                (
                    rid,
                    target_seq,
                    int(updated),
                    str(status or "done"),
                    json.dumps(summary or {}, ensure_ascii=False, separators=(",", ":")),
                    ts,
                ),
            )
        return int(updated)


# ── Phase 3 Learned Preferences Management API ────────────────────────────────


def _format_proposal_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "rule_text": row["rule_text"],
        "target_file": row["target_file"],
        "category": row["category"],
        "source_tag": row["source_tag"],
        "evidence_quote": row["evidence_quote"],
        "status": row["status"],
        "created_at": row["created_at"],
        "decided_at": row["decided_at"],
    }


def _format_rule_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "rule_text": row["rule_text"],
        "target_file": row["target_file"],
        "category": row["category"],
        "status": row["status"],
        "source_tag": row["source_tag"],
        "evidence_quote": row["evidence_quote"],
        "hit_count": int(row["hit_count"]),
        "distinct_days": int(row["distinct_days"]),
        "last_evidenced_at": row["last_evidenced_at"],
        "user_edited": bool(row["user_edited"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_learned_preferences(data_dir: str | Path, *, now_ts: float | None = None) -> dict[str, Any]:
    """Pure read-only query returning pending preference proposals and active/observing learned rules.

    Uses two indexed equality queries (`status='active'` and `status='observing'`) against
    `feedback_learned_rules_status_updated(status, updated_at DESC)` to eliminate SQLite `TEMP B-TREE`.
    """
    base = Path(data_dir)
    if not (base / "runtime" / "conversation.sqlite").is_file():
        return {"pending_proposals": [], "items": [], "counts": {"pending": 0, "active": 0, "observing": 0}}
    conn = _open_conversation_db(base, readonly=True)
    if conn is None:
        return {"pending_proposals": [], "items": [], "counts": {"pending": 0, "active": 0, "observing": 0}}
    with closing(conn):
        proposals = (
            [
                _format_proposal_row(r)
                for r in conn.execute(
                    "SELECT * FROM feedback_preference_proposals WHERE status='pending' ORDER BY created_at DESC LIMIT 50"
                ).fetchall()
            ]
            if _table_exists(conn, "feedback_preference_proposals")
            else []
        )
        items: list[dict[str, Any]] = []
        if _table_exists(conn, "feedback_learned_rules"):
            active_rows = conn.execute(
                "SELECT * FROM feedback_learned_rules WHERE status='active' ORDER BY updated_at DESC LIMIT 100"
            ).fetchall()
            items.extend(_format_rule_row(r) for r in active_rows)
            remaining = 100 - len(items)
            if remaining > 0:
                observing_rows = conn.execute(
                    "SELECT * FROM feedback_learned_rules WHERE status='observing' ORDER BY updated_at DESC LIMIT ?",
                    (remaining,),
                ).fetchall()
                items.extend(_format_rule_row(r) for r in observing_rows)
    return {
        "pending_proposals": proposals,
        "items": items,
        "counts": {
            "pending": len(proposals),
            "active": sum(1 for it in items if it["status"] == "active"),
            "observing": sum(1 for it in items if it["status"] == "observing"),
        },
    }


def decide_preference_proposal(
    data_dir: str | Path,
    proposal_id: str,
    action: str,
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Approve (write to Markdown + active rule) or reject (write revoked tombstone) a preference proposal.

    Guards against TOCTOU races via `BEGIN IMMEDIATE` + `WHERE id=? AND status='pending'` (`rowcount == 1`),
    and rolls back SQLite cleanly if Markdown persistence returns `ok == False` (preventing DB/Markdown split-brain).
    """
    base = Path(data_dir)
    pid = str(proposal_id or "").strip()
    act = str(action or "").strip().lower()
    if not pid:
        raise ValueError("Missing proposal_id")
    if act not in ("approve", "reject"):
        raise ValueError("action must be 'approve' or 'reject'")
    ts = float(time.time() if now_ts is None else now_ts)
    # Lock order: acquire `.notebooks.lock` -> `USER.md.lock` BEFORE SQLite `BEGIN IMMEDIATE` when
    # Markdown will be written so waiting on Dream/USER.md never holds a conversation.sqlite write tx open.
    lock_ctx = _dual_store_locks(base, include_user_md=True) if act == "approve" else nullcontext()
    with lock_ctx:
        conn = _open_conversation_db(base, readonly=False)
        assert conn is not None
        with closing(conn), _immediate_tx(conn) as commit:
            prop = conn.execute(
                "SELECT * FROM feedback_preference_proposals WHERE id=?",
                (pid,),
            ).fetchone()
            if prop is None:
                raise LookupError("Preference proposal not found")
            target_status = "approved" if act == "approve" else "rejected"
            if prop["status"] == target_status:
                existing_rule = conn.execute(
                    "SELECT * FROM feedback_learned_rules WHERE signature=?",
                    (prop["signature"],),
                ).fetchone()
                return {
                    "ok": True,
                    "changed": False,
                    "proposal": _format_proposal_row(prop),
                    "item": _format_rule_row(existing_rule) if existing_rule and act == "approve" else None,
                }
            if prop["status"] != "pending":
                raise ValueError(f"Proposal already {prop['status']}")

            if act == "approve":
                sig = prop["signature"]
                prop_keys = set(prop.keys())
                prop_prio = _safe_int(
                    prop["source_priority"] if "source_priority" in prop_keys else None,
                    RULE_PRIORITY["repeated_decision"] if prop["category"] == "decision" else RULE_PRIORITY["repeated_thumb"],
                )
                prop_topic = str((prop["bucket_topic"] if "bucket_topic" in prop_keys else "") or "")
                prop_direction = str((prop["bucket_direction"] if "bucket_direction" in prop_keys else "") or "")
                prop_ev_raw = (prop["evidence_seqs_json"] if "evidence_seqs_json" in prop_keys else "{}") or "{}"
                prop_ev_map = _parse_evidence_map(prop_ev_raw)

                cur = conn.execute(
                    "UPDATE feedback_preference_proposals SET status='approved', decided_at=? WHERE id=? AND status='pending'",
                    (ts, pid),
                )
                if cur.rowcount != 1:
                    raise ValueError("Proposal state changed concurrently")
                conn.execute("DELETE FROM feedback_revoked_rules WHERE signature=?", (sig,))
                existing = conn.execute(
                    "SELECT * FROM feedback_learned_rules WHERE signature=?",
                    (sig,),
                ).fetchone()
                if existing is not None:
                    rid = str(existing["id"])
                    merged_map, new_hits, new_days, _ = _merge_evidence(
                        _parse_evidence_map(existing["evidence_seqs_json"]),
                        prop_ev_map,
                        existing_hits=_safe_int(existing["hit_count"], 1, min_val=1),
                        existing_days=_safe_int(existing["distinct_days"], 1, min_val=1),
                    )
                    existing_keys = set(existing.keys())
                    existing_dir = str((existing["bucket_direction"] if "bucket_direction" in existing_keys else "") or "")
                    conn.execute(
                        """UPDATE feedback_learned_rules
                           SET rule_text=?, target_file=?, category=?, status='active',
                               source_tag=?, evidence_quote=?, hit_count=?, distinct_days=?,
                               source_priority=MAX(source_priority, ?),
                               evidence_seqs_json=?, bucket_topic=?, bucket_direction=?,
                               last_evidenced_at=?, updated_at=?
                           WHERE id=?""",
                        (
                            prop["rule_text"],
                            prop["target_file"],
                            prop["category"],
                            prop["source_tag"],
                            prop["evidence_quote"],
                            new_hits,
                            new_days,
                            prop_prio,
                            _serialize_evidence_map(merged_map),
                            prop_topic or str(existing["bucket_topic"] or ""),
                            prop_direction or existing_dir,
                            ts,
                            ts,
                            rid,
                        ),
                    )
                else:
                    rid = f"rule_{uuid.uuid4().hex[:12]}"
                    init_hits = max(1, len(prop_ev_map))
                    init_days = max(1, len({d for d in prop_ev_map.values() if d and d != "unknown"})) if prop_ev_map else 1
                    conn.execute(
                        """INSERT INTO feedback_learned_rules(
                               id, signature, rule_text, target_file, category, status,
                               source_tag, evidence_quote, hit_count, distinct_days,
                               last_evidenced_at, user_edited, source_priority, evidence_seqs_json,
                               bucket_topic, bucket_direction, created_at, updated_at
                           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            rid,
                            sig,
                            prop["rule_text"],
                            prop["target_file"],
                            prop["category"],
                            "active",
                            prop["source_tag"],
                            prop["evidence_quote"],
                            init_hits,
                            init_days,
                            ts,
                            0,
                            prop_prio,
                            _serialize_evidence_map(prop_ev_map),
                            prop_topic,
                            prop_direction,
                            ts,
                            ts,
                        ),
                    )
                ok, demoted_ids, md_err = _upsert_rule_in_markdown_detailed(
                    base,
                    target_file=prop["target_file"],
                    rule_id=rid,
                    rule_text=prop["rule_text"],
                    source_tag=prop["source_tag"],
                )
                if not ok:
                    raise PreferencePersistenceError(md_err or f"Failed to persist rule to {prop['target_file']}")
                _archive_demoted_rules(conn, demoted_ids, now_ts=ts, commit=False)
                commit()
                updated_prop = conn.execute("SELECT * FROM feedback_preference_proposals WHERE id=?", (pid,)).fetchone()
                updated_rule = conn.execute("SELECT * FROM feedback_learned_rules WHERE id=?", (rid,)).fetchone()
                return {
                    "ok": True,
                    "changed": True,
                    "proposal": _format_proposal_row(updated_prop),
                    "item": _format_rule_row(updated_rule),
                }

            cur = conn.execute(
                "UPDATE feedback_preference_proposals SET status='rejected', decided_at=? WHERE id=? AND status='pending'",
                (ts, pid),
            )
            if cur.rowcount != 1:
                raise ValueError("Proposal state changed concurrently")
            _upsert_revoked_tombstone(
                conn,
                signature=prop["signature"],
                rule_text=prop["rule_text"],
                target_file=prop["target_file"],
                revoked_at=ts,
            )
            commit()
            updated_prop = conn.execute("SELECT * FROM feedback_preference_proposals WHERE id=?", (pid,)).fetchone()
            return {
                "ok": True,
                "changed": True,
                "proposal": _format_proposal_row(updated_prop),
                "item": None,
            }


def edit_learned_preference(
    data_dir: str | Path,
    rule_id: str,
    rule_text: str,
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Edit a learned preference rule, mark user_edited=1 / source_tag='已编辑', and sync Markdown atomically."""
    base = Path(data_dir)
    rid = str(rule_id or "").strip()
    clean_text = _redact_grant_tokens(str(rule_text or "").strip())[:400]
    if not rid:
        raise ValueError("Missing rule_id")
    if not clean_text:
        raise ValueError("rule_text must be non-empty")
    ts = float(time.time() if now_ts is None else now_ts)

    with _dual_store_locks(base, include_user_md=True):
        conn = _open_conversation_db(base, readonly=False)
        assert conn is not None
        with closing(conn), _immediate_tx(conn) as commit:
            row = conn.execute("SELECT * FROM feedback_learned_rules WHERE id=?", (rid,)).fetchone()
            if row is None:
                raise LookupError("Learned preference not found")
            if row["status"] == "revoked":
                raise ValueError("Cannot edit a revoked preference")
            new_sig = rule_signature(row["target_file"], clean_text)
            conflict = conn.execute(
                "SELECT id FROM feedback_learned_rules WHERE signature=? AND id != ?",
                (new_sig, rid),
            ).fetchone()
            if conflict is not None:
                raise ValueError("An identical preference rule already exists")
            conn.execute(
                """UPDATE feedback_learned_rules
                   SET rule_text=?, signature=?, user_edited=1, source_priority=?,
                       source_tag='已编辑', last_evidenced_at=?, updated_at=?
                   WHERE id=?""",
                (clean_text, new_sig, RULE_PRIORITY["user_edited"], ts, ts, rid),
            )
            conn.execute("DELETE FROM feedback_revoked_rules WHERE signature=?", (new_sig,))
            if row["status"] == "active":
                ok, demoted_ids, md_err = _upsert_rule_in_markdown_detailed(
                    base,
                    target_file=row["target_file"],
                    rule_id=rid,
                    rule_text=clean_text,
                    source_tag="已编辑",
                )
                if not ok:
                    raise PreferencePersistenceError(md_err or f"Failed to persist rule to {row['target_file']}")
                _archive_demoted_rules(conn, demoted_ids, now_ts=ts, commit=False)
            commit()
            updated = conn.execute("SELECT * FROM feedback_learned_rules WHERE id=?", (rid,)).fetchone()
            return {"ok": True, "changed": True, "item": _format_rule_row(updated)}


def revoke_learned_preference(
    data_dir: str | Path,
    rule_id: str,
    *,
    restore: bool = False,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Forget a learned rule (remove from Markdown + write tombstone) or undo with restore=True atomically."""
    base = Path(data_dir)
    rid = str(rule_id or "").strip()
    if not rid:
        raise ValueError("Missing rule_id")
    ts = float(time.time() if now_ts is None else now_ts)

    with _dual_store_locks(base, include_user_md=True):
        conn = _open_conversation_db(base, readonly=False)
        assert conn is not None
        with closing(conn), _immediate_tx(conn) as commit:
            row = conn.execute("SELECT * FROM feedback_learned_rules WHERE id=?", (rid,)).fetchone()
            if row is None:
                raise LookupError("Learned preference not found")
            if not restore:
                if row["status"] == "revoked":
                    return {"ok": True, "changed": False, "restored": False, "item": _format_rule_row(row)}
                rm_ok, _removed, rm_err = _remove_rule_from_markdown(
                    base,
                    target_file=row["target_file"],
                    rule_id=rid,
                    rule_text=row["rule_text"],
                )
                if not rm_ok:
                    raise PreferencePersistenceError(
                        rm_err or f"Failed to remove rule from {row['target_file']}"
                    )
                conn.execute(
                    "UPDATE feedback_learned_rules SET status='revoked', updated_at=? WHERE id=?",
                    (ts, rid),
                )
                _upsert_revoked_tombstone(
                    conn,
                    signature=row["signature"],
                    rule_text=row["rule_text"],
                    target_file=row["target_file"],
                    revoked_at=ts,
                )
                commit()
                updated = conn.execute("SELECT * FROM feedback_learned_rules WHERE id=?", (rid,)).fetchone()
                return {"ok": True, "changed": True, "restored": False, "item": _format_rule_row(updated)}

            target_status = "observing" if row["category"] == "observing" else "active"
            if row["status"] == target_status:
                return {"ok": True, "changed": False, "restored": True, "item": _format_rule_row(row)}
            conn.execute("DELETE FROM feedback_revoked_rules WHERE signature=?", (row["signature"],))
            conn.execute(
                "UPDATE feedback_learned_rules SET status=?, updated_at=? WHERE id=?",
                (target_status, ts, rid),
            )
            if target_status == "active":
                ok, demoted_ids, md_err = _upsert_rule_in_markdown_detailed(
                    base,
                    target_file=row["target_file"],
                    rule_id=rid,
                    rule_text=row["rule_text"],
                    source_tag=row["source_tag"],
                )
                if not ok:
                    raise PreferencePersistenceError(md_err or f"Failed to restore rule to {row['target_file']}")
                _archive_demoted_rules(conn, demoted_ids, now_ts=ts, commit=False)
            commit()
            updated = conn.execute("SELECT * FROM feedback_learned_rules WHERE id=?", (rid,)).fetchone()
            return {"ok": True, "changed": True, "restored": True, "item": _format_rule_row(updated)}
