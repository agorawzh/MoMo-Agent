"""Thin, idempotent scheduler for user-defined MoMo Personal Agent tasks.

A scheduled task is simply a user-authored prompt bound to a local schedule
(`daily`, `weekdays`, `weekly`, `once`) with a persisted `next_run_at` timestamp.
When `next_run_at <= now`, the scheduler atomically claims the slot and hands
execution to MoMo's real Agent runtime (`AgyWorkerRunner` under AGY, or an
explicit trigger under SuperAgent/DSH) — never a crippled static-context oneshot.
"""
from __future__ import annotations

from contextlib import closing
import datetime as _dt
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid

SCHEDULE_KINDS = ("daily", "weekdays", "weekly", "once")
DEFAULT_GRACE_SECONDS = 2 * 3600  # 2h catch-up window after Mac wake-from-sleep
MAX_TITLE_CHARS = 120
MAX_PROMPT_CHARS = 8000

_SCHEMA_READY_PATHS: set[str] = set()
_SCHEMA_LOCK = threading.Lock()

_WEEKDAY_ZH = ("一", "二", "三", "四", "五", "六", "日")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


class TaskNotFoundError(LookupError):
    """Raised when a scheduled task ID does not exist."""


def scheduled_tasks_db_path(data_dir: Path) -> Path:
    return Path(data_dir) / "runtime" / "scheduled_tasks.sqlite"


def _local_tz() -> _dt.tzinfo:
    return _dt.datetime.now().astimezone().tzinfo or _dt.timezone.utc


def _parse_hhmm(raw: str) -> tuple[int, int, str]:
    text = str(raw or "").strip()
    m = _TIME_RE.match(text)
    if not m:
        raise ValueError("time must be HH:MM (24-hour)")
    h, mi = int(m.group(1)), int(m.group(2))
    return h, mi, f"{h:02d}:{mi:02d}"


def _normalize_weekdays(raw) -> list[int]:
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return []
        try:
            raw = json.loads(raw)
        except Exception:
            raw = [part.strip() for part in raw.split(",") if part.strip()]
    if not isinstance(raw, (list, tuple, set)):
        raise ValueError("weekdays must be a list of integers 0..6 (0=Mon..6=Sun)")
    out: list[int] = []
    for item in raw:
        val = int(item)
        if not 0 <= val <= 6:
            raise ValueError("weekdays values must be between 0 (Mon) and 6 (Sun)")
        if val not in out:
            out.append(val)
    out.sort()
    return out


def format_schedule_label(
    schedule_kind: str,
    time_hhmm: str,
    weekdays: list[int],
    once_date: str | None,
) -> str:
    if schedule_kind == "daily":
        return f"每天 {time_hhmm}"
    if schedule_kind == "weekdays":
        return f"工作日 {time_hhmm}"
    if schedule_kind == "weekly":
        days = sorted({d for d in weekdays if 0 <= d <= 6}) or [0]
        if days == [0, 1, 2, 3, 4]:
            return f"工作日 {time_hhmm}"
        if days == [5, 6]:
            return f"周末 {time_hhmm}"
        labels = "、".join(_WEEKDAY_ZH[d] for d in days)
        return f"每周{labels} {time_hhmm}"
    if schedule_kind == "once":
        return f"{once_date or ''} {time_hhmm}".strip()
    return time_hhmm


def _matches_day(schedule_kind: str, day: _dt.date, weekdays: list[int], once_date: str | None) -> bool:
    if schedule_kind == "daily":
        return True
    if schedule_kind == "weekdays":
        return day.weekday() < 5
    if schedule_kind == "weekly":
        return day.weekday() in (weekdays or [0])
    if schedule_kind == "once":
        return bool(once_date and day.isoformat() == once_date)
    return False


def compute_next_run_at(
    *,
    schedule_kind: str,
    time_hhmm: str,
    weekdays: list[int],
    once_date: str | None,
    after_ts: float,
    tz: _dt.tzinfo | None = None,
) -> float | None:
    """Compute the earliest occurrence strictly after `after_ts` in local time."""
    zone = tz or _local_tz()
    hour, minute, _ = _parse_hhmm(time_hhmm)
    after_dt = _dt.datetime.fromtimestamp(after_ts, tz=zone)

    if schedule_kind == "once":
        if not once_date or not _DATE_RE.match(once_date):
            return None
        target_day = _dt.date.fromisoformat(once_date)
        occ = _dt.datetime(target_day.year, target_day.month, target_day.day, hour, minute, 0, tzinfo=zone)
        return occ.timestamp() if occ.timestamp() > after_ts else None

    for delta_days in range(0, 15):
        cand_day = after_dt.date() + _dt.timedelta(days=delta_days)
        if not _matches_day(schedule_kind, cand_day, weekdays, once_date):
            continue
        occ = _dt.datetime(cand_day.year, cand_day.month, cand_day.day, hour, minute, 0, tzinfo=zone)
        if occ.timestamp() > after_ts:
            return occ.timestamp()
    return None


def build_scheduled_trigger_prompt(
    task: dict,
    *,
    trigger_kind: str = "scheduled",
    now_ts: float | None = None,
) -> str:
    """Build the explicit user-authored mandate passed into MoMo's full Agent runtime."""
    ts = time.time() if now_ts is None else float(now_ts)
    local_now = _dt.datetime.fromtimestamp(ts, tz=_local_tz()).strftime("%Y-%m-%d %H:%M %A")
    mode_tag = "定时触发" if trigger_kind == "scheduled" else "手动试跑"
    return (
        f"[定时任务 · {task['title']}（{task['schedule_label']} · {mode_tag}）]\n"
        f"当前本地时间：{local_now}\n\n"
        f"主人预设的任务要求：\n{task['prompt'].strip()}\n\n"
        "执行指引：\n"
        "- 这是主人明确预设的定时任务，请直接围绕上述要求自主调用你的完整工具（录音列表/转写、记忆搜索与活页、今日待办、Apple 日历/提醒/备忘录、飞书/邮件、健康与态势、联网搜索等）获取真实上下文并完成任务。\n"
        "- 若长录音或记录较多，可自主分页读取或检索关键片段，不要遗漏重要事实；若某项数据今天确实为空，如实简短说明即可。\n"
        "- 若主人要求写入活页笔记或待办，直接落地并在回复中自然说明；仅当主人在任务要求中明确希望无新内容时保持静默且未做可见变更时，才以 `[dropped]` 静默结案。\n"
        "- 最终直接输出给主人看的正文，以 `**任务标题**` 开头自然呈现，语气真诚克制，不复述本系统说明。"
    )


class ScheduledTaskStore:
    """Thread-safe SQLite store for scheduled tasks and idempotent slot dispatches."""

    def __init__(self, data_dir: Path, *, tz: _dt.tzinfo | None = None) -> None:
        self.data_dir = Path(data_dir)
        self.db_path = scheduled_tasks_db_path(self.data_dir)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._tz = tz
        self._ensure_schema()

    def _zone(self) -> _dt.tzinfo:
        return self._tz or _local_tz()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _ensure_schema(self) -> None:
        key = str(self.db_path.resolve())
        with _SCHEMA_LOCK:
            if key in _SCHEMA_READY_PATHS and self.db_path.exists():
                return
            with closing(self._connect()) as conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS scheduled_tasks (
                        id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        prompt TEXT NOT NULL,
                        schedule_kind TEXT NOT NULL DEFAULT 'daily',
                        time_hhmm TEXT NOT NULL DEFAULT '22:00',
                        weekdays_json TEXT NOT NULL DEFAULT '[]',
                        once_date TEXT,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        next_run_at REAL,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        last_run_at REAL,
                        last_run_status TEXT,
                        last_run_summary TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_sched_tasks_due
                        ON scheduled_tasks(enabled, next_run_at);
                    CREATE TABLE IF NOT EXISTS scheduled_task_dispatches (
                        task_id TEXT NOT NULL,
                        slot_key TEXT NOT NULL,
                        work_id TEXT NOT NULL,
                        dispatched_at REAL NOT NULL,
                        PRIMARY KEY (task_id, slot_key)
                    );
                    """
                )
                conn.commit()
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass
            _SCHEMA_READY_PATHS.add(key)

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> dict:
        try:
            weekdays = json.loads(row["weekdays_json"] or "[]")
            if not isinstance(weekdays, list):
                weekdays = []
        except Exception:
            weekdays = []
        weekdays = [int(x) for x in weekdays if isinstance(x, int) or str(x).isdigit()]
        kind = str(row["schedule_kind"])
        hhmm = str(row["time_hhmm"])
        once_date = row["once_date"]
        return {
            "id": str(row["id"]),
            "title": str(row["title"]),
            "prompt": str(row["prompt"]),
            "schedule_kind": kind,
            "time": hhmm,
            "weekdays": weekdays,
            "once_date": once_date,
            "enabled": bool(row["enabled"]),
            "next_run_at": float(row["next_run_at"]) if row["next_run_at"] is not None else None,
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "last_run_at": float(row["last_run_at"]) if row["last_run_at"] is not None else None,
            "last_run_status": row["last_run_status"],
            "last_run_summary": row["last_run_summary"],
            "schedule_label": format_schedule_label(kind, hhmm, weekdays, once_date),
        }

    def list_tasks(self) -> list[dict]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM scheduled_tasks ORDER BY enabled DESC, time_hhmm ASC, created_at DESC"
            ).fetchall()
        return [self._row_to_task(r) for r in rows]

    def get_task(self, task_id: str) -> dict | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM scheduled_tasks WHERE id=?", (task_id,)).fetchone()
        return self._row_to_task(row) if row else None

    def create_task(
        self,
        *,
        title: str,
        prompt: str,
        schedule_kind: str = "daily",
        time_hhmm: str = "22:00",
        weekdays: list[int] | None = None,
        once_date: str | None = None,
        enabled: bool = True,
        now_ts: float | None = None,
    ) -> dict:
        clean_title = str(title or "").strip()[:MAX_TITLE_CHARS]
        clean_prompt = str(prompt or "").strip()[:MAX_PROMPT_CHARS]
        if not clean_title:
            raise ValueError("title is required")
        if not clean_prompt:
            raise ValueError("prompt is required")
        kind = str(schedule_kind or "daily").strip().lower()
        if kind not in SCHEDULE_KINDS:
            raise ValueError(f"schedule_kind must be one of {SCHEDULE_KINDS}")
        _, _, norm_time = _parse_hhmm(time_hhmm)
        norm_weekdays = (_normalize_weekdays(weekdays) or [0]) if kind == "weekly" else []
        clean_once: str | None = None
        if kind == "once":
            raw_once = str(once_date or "").strip()
            if not _DATE_RE.match(raw_once):
                raise ValueError("once_date (YYYY-MM-DD) is required when schedule_kind='once'")
            _dt.date.fromisoformat(raw_once)
            clean_once = raw_once

        ts = time.time() if now_ts is None else float(now_ts)
        next_run = (
            compute_next_run_at(
                schedule_kind=kind,
                time_hhmm=norm_time,
                weekdays=norm_weekdays,
                once_date=clean_once,
                after_ts=ts,
                tz=self._zone(),
            )
            if enabled
            else None
        )
        task_id = f"st_{uuid.uuid4().hex[:12]}"
        with closing(self._connect()) as conn:
            conn.execute(
                """INSERT INTO scheduled_tasks(
                    id, title, prompt, schedule_kind, time_hhmm, weekdays_json, once_date,
                    enabled, next_run_at, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    task_id,
                    clean_title,
                    clean_prompt,
                    kind,
                    norm_time,
                    json.dumps(norm_weekdays),
                    clean_once,
                    1 if enabled else 0,
                    next_run,
                    ts,
                    ts,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM scheduled_tasks WHERE id=?", (task_id,)).fetchone()
        return self._row_to_task(row)

    def update_task(self, task_id: str, fields: dict, *, now_ts: float | None = None) -> dict:
        ts = time.time() if now_ts is None else float(now_ts)
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM scheduled_tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                conn.rollback()
                raise TaskNotFoundError(f"Scheduled task '{task_id}' not found")
            current = self._row_to_task(row)

            title = str(fields["title"]).strip()[:MAX_TITLE_CHARS] if fields.get("title") is not None else current["title"]
            prompt = str(fields["prompt"]).strip()[:MAX_PROMPT_CHARS] if fields.get("prompt") is not None else current["prompt"]
            if not title or not prompt:
                conn.rollback()
                raise ValueError("title and prompt cannot be empty")
            kind = str(fields.get("schedule_kind") or current["schedule_kind"]).strip().lower()
            if kind not in SCHEDULE_KINDS:
                conn.rollback()
                raise ValueError(f"schedule_kind must be one of {SCHEDULE_KINDS}")
            raw_time = fields["time"] if "time" in fields and fields["time"] is not None else current["time"]
            _, _, norm_time = _parse_hhmm(raw_time)
            if kind == "weekly":
                raw_wd = fields["weekdays"] if "weekdays" in fields and fields["weekdays"] is not None else current["weekdays"]
                norm_weekdays = _normalize_weekdays(raw_wd) or [0]
            else:
                norm_weekdays = []
            if kind == "once":
                raw_once = str(fields.get("once_date") if fields.get("once_date") is not None else (current["once_date"] or "")).strip()
                if not _DATE_RE.match(raw_once):
                    conn.rollback()
                    raise ValueError("once_date (YYYY-MM-DD) is required when schedule_kind='once'")
                _dt.date.fromisoformat(raw_once)
                clean_once: str | None = raw_once
            else:
                clean_once = None

            enabled = bool(fields["enabled"]) if "enabled" in fields and fields["enabled"] is not None else current["enabled"]
            schedule_changed = (
                kind != current["schedule_kind"]
                or norm_time != current["time"]
                or norm_weekdays != current["weekdays"]
                or clean_once != current["once_date"]
            )
            if not enabled:
                next_run = None
            elif schedule_changed or not current["enabled"] or current["next_run_at"] is None:
                next_run = compute_next_run_at(
                    schedule_kind=kind,
                    time_hhmm=norm_time,
                    weekdays=norm_weekdays,
                    once_date=clean_once,
                    after_ts=ts,
                    tz=self._zone(),
                )
            else:
                next_run = current["next_run_at"]

            conn.execute(
                """UPDATE scheduled_tasks SET
                    title=?, prompt=?, schedule_kind=?, time_hhmm=?, weekdays_json=?,
                    once_date=?, enabled=?, next_run_at=?, updated_at=?
                   WHERE id=?""",
                (
                    title,
                    prompt,
                    kind,
                    norm_time,
                    json.dumps(norm_weekdays),
                    clean_once,
                    1 if enabled else 0,
                    next_run,
                    ts,
                    task_id,
                ),
            )
            conn.commit()
            updated = conn.execute("SELECT * FROM scheduled_tasks WHERE id=?", (task_id,)).fetchone()
        return self._row_to_task(updated)

    def toggle_task(self, task_id: str, enabled: bool | None = None, *, now_ts: float | None = None) -> dict:
        current = self.get_task(task_id)
        if current is None:
            raise TaskNotFoundError(f"Scheduled task '{task_id}' not found")
        target = (not current["enabled"]) if enabled is None else bool(enabled)
        return self.update_task(task_id, {"enabled": target}, now_ts=now_ts)

    def delete_task(self, task_id: str) -> None:
        with closing(self._connect()) as conn:
            cur = conn.execute("DELETE FROM scheduled_tasks WHERE id=?", (task_id,))
            conn.execute("DELETE FROM scheduled_task_dispatches WHERE task_id=?", (task_id,))
            conn.commit()
            if cur.rowcount == 0:
                raise TaskNotFoundError(f"Scheduled task '{task_id}' not found")

    def claim_due_tasks(
        self,
        *,
        now_ts: float | None = None,
        grace_seconds: int = DEFAULT_GRACE_SECONDS,
    ) -> list[tuple[dict, str, str]]:
        """Atomically advance `next_run_at` for due tasks and return `[(task, slot_key, work_id)]` to fire.

        Tasks whose `next_run_at` expired beyond `grace_seconds` (e.g. Mac slept for days)
        quietly roll forward to their next future slot without retroactive bursts.
        """
        ts = time.time() if now_ts is None else float(now_ts)
        zone = self._zone()
        claimed: list[tuple[dict, str, str]] = []
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT * FROM scheduled_tasks WHERE enabled=1 AND next_run_at IS NOT NULL AND next_run_at <= ? ORDER BY next_run_at ASC",
                (ts,),
            ).fetchall()
            for row in rows:
                task = self._row_to_task(row)
                due_at = float(row["next_run_at"])
                slot_dt = _dt.datetime.fromtimestamp(due_at, tz=zone)
                slot_key = slot_dt.strftime("%Y-%m-%dT%H:%M")

                if task["schedule_kind"] == "once":
                    next_enabled = 0
                    next_at = None
                else:
                    next_enabled = 1
                    next_at = compute_next_run_at(
                        schedule_kind=task["schedule_kind"],
                        time_hhmm=task["time"],
                        weekdays=task["weekdays"],
                        once_date=task["once_date"],
                        after_ts=max(ts, due_at),
                        tz=zone,
                    )

                within_grace = (ts - due_at) <= grace_seconds
                work_id = f"sched-{task['id']}-{slot_key.replace(':', '')}"
                inserted = False
                if within_grace:
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO scheduled_task_dispatches(task_id, slot_key, work_id, dispatched_at) VALUES(?,?,?,?)",
                        (task["id"], slot_key, work_id, ts),
                    )
                    inserted = cur.rowcount > 0

                conn.execute(
                    """UPDATE scheduled_tasks SET
                        enabled=?, next_run_at=?, updated_at=?,
                        last_run_status=CASE WHEN ? THEN 'running' ELSE last_run_status END
                       WHERE id=?""",
                    (next_enabled, next_at, ts, 1 if inserted else 0, task["id"]),
                )
                if inserted:
                    refreshed = conn.execute("SELECT * FROM scheduled_tasks WHERE id=?", (task["id"],)).fetchone()
                    claimed.append((self._row_to_task(refreshed), slot_key, work_id))
            conn.commit()
        return claimed

    def claim_manual_run(self, task_id: str, *, now_ts: float | None = None) -> tuple[dict, str, str]:
        """Claim an immediate manual run for `task_id` and return `(task, slot_key, work_id)`."""
        ts = time.time() if now_ts is None else float(now_ts)
        slot_key = f"manual-{int(ts * 1000)}-{uuid.uuid4().hex[:6]}"
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM scheduled_tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                conn.rollback()
                raise TaskNotFoundError(f"Scheduled task '{task_id}' not found")
            work_id = f"sched-{task_id}-{slot_key}"
            conn.execute(
                "INSERT INTO scheduled_task_dispatches(task_id, slot_key, work_id, dispatched_at) VALUES(?,?,?,?)",
                (task_id, slot_key, work_id, ts),
            )
            conn.execute(
                "UPDATE scheduled_tasks SET last_run_status='running', updated_at=? WHERE id=?",
                (ts, task_id),
            )
            conn.commit()
            refreshed = conn.execute("SELECT * FROM scheduled_tasks WHERE id=?", (task_id,)).fetchone()
        return self._row_to_task(refreshed), slot_key, work_id

    def record_outcome(
        self,
        task_id: str,
        *,
        status: str,
        summary: str | None = None,
        now_ts: float | None = None,
    ) -> None:
        ts = time.time() if now_ts is None else float(now_ts)
        clean_summary = (re.sub(r"\s+", " ", summary).strip()[:200]) if summary else None
        with closing(self._connect()) as conn:
            conn.execute(
                """UPDATE scheduled_tasks SET
                    last_run_at=?, last_run_status=?, last_run_summary=?, updated_at=?
                   WHERE id=?""",
                (ts, status, clean_summary, ts, task_id),
            )
            conn.commit()
