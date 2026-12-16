#!/usr/bin/env python3
"""MoMo Agent live production health doctor (read-only, privacy-safe, <300ms).

Audits the local Mac runtime telemetry, SQLite job/source integrity, mobile polling
rates, Remote Desktop WebRTC quality, and live Today single-RTT endpoint latency.
Never reads or prints user transcripts, notes, API keys, tokens, or IP addresses.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass, asdict
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from typing import Callable
import urllib.error
import urllib.request


DEFAULT_DATA_DIR = Path.home() / "Library/Application Support/MoMoAgent/Agent"

POLL_CHECK_ROUTES = {
    "/context/v1/memories",
    "/context/v1/sources",
    "/context/v1/transcription/status",
    "/context/v1/life-illustrations/manifest",
    "/momo/v1/briefing/edition",
    "/momo/v1/briefing/editions",
    "/momo/v1/briefing/reading",
}

HOT_READ_ROUTES = {
    "/momo/v1/briefing/edition",
    "/context/v1/memories",
    "/context/v1/sources",
}

PHONE_LINK_RE = re.compile(
    r"^(?P<ts>\d+(?:\.\d+)?)\s+(?P<attempt>[0-9a-fA-F-]+)\s+(?P<kind>received|response|upload-failure)\s+(?P<val>\S+)"
)


@dataclass
class CheckResult:
    name: str
    status: str  # PASS | WARN | FAIL | SKIP
    summary: str
    details: dict


def _daemon_info(data_dir: Path) -> tuple[int | None, float | None, bool]:
    pid_path = data_dir / "runtime/desktop-momo_agent.pid"
    if not pid_path.exists():
        return None, None, False
    try:
        mtime = pid_path.stat().st_mtime
        payload = json.loads(pid_path.read_text(encoding="utf-8"))
        pid = int(payload.get("pid", 0)) or None
    except Exception:
        return None, None, False
    alive = False
    if pid is not None:
        try:
            os.kill(pid, 0)
            alive = True
        except OSError:
            alive = False
    return pid, mtime, alive


def check_sqlite_jobs(data_dir: Path) -> CheckResult:
    db_path = data_dir / "context/context.sqlite"
    if not db_path.exists():
        return CheckResult("sqlite_jobs_integrity", "SKIP", "context.sqlite not found", {})
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            stale_unadmitted = conn.execute(
                """
                SELECT COUNT(*)
                FROM jobs j
                LEFT JOIN sources s ON s.id = j.source_id
                WHERE j.first_attempt IS NULL
                  AND j.state NOT IN ('done', 'superseded', 'running')
                  AND (s.id IS NULL OR s.deleted = 1 OR j.source_revision != s.revision)
                """
            ).fetchone()[0]
            state_rows = conn.execute(
                "SELECT state, COUNT(*) FROM jobs GROUP BY state"
            ).fetchall()
            states = {str(state): int(count) for state, count in state_rows}
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return CheckResult(
            "sqlite_jobs_integrity",
            "FAIL",
            f"SQLite read error: {type(exc).__name__}",
            {"error_type": type(exc).__name__},
        )

    size_mb = round(db_path.stat().st_size / (1024 * 1024), 1)
    details = {
        "stale_unadmitted_jobs": stale_unadmitted,
        "job_states": states,
        "db_size_mb": size_mb,
    }
    if stale_unadmitted > 0:
        return CheckResult(
            "sqlite_jobs_integrity",
            "FAIL",
            f"{stale_unadmitted} unadmitted pending job(s) have stale/deleted source_revision (risk of Conflict loop)",
            details,
        )
    return CheckResult(
        "sqlite_jobs_integrity",
        "PASS",
        f"0 stale unadmitted jobs (pending={states.get('pending', 0)}, done={states.get('done', 0)}, db={size_mb} MB)",
        details,
    )


def check_runtime_log(data_dir: Path) -> CheckResult:
    log_path = data_dir / "runtime/desktop-momo_agent.log"
    if not log_path.exists():
        return CheckResult("runtime_log_loops", "SKIP", "desktop-momo_agent.log not found", {})
    try:
        # Read only the tail (last 64 KiB) to stay O(1) even on large logs.
        with log_path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 65536))
            tail_text = fh.read().decode("utf-8", errors="replace")
    except OSError as exc:
        return CheckResult("runtime_log_loops", "WARN", f"Cannot read runtime log: {type(exc).__name__}", {})

    all_lines = tail_text.splitlines()
    # Scope to the current daemon session when a startup banner appears in the log tail,
    # so resolved historical errors from prior restarts do not trigger false failures.
    banner_idx = -1
    for i, ln in enumerate(all_lines):
        if '{"application": "MoMoAgent"' in ln or '"runtime_source":' in ln:
            banner_idx = i
    if banner_idx >= 0:
        lines = all_lines[banner_idx + 1 :][-250:]
        scope = "current_session"
    else:
        lines = all_lines[-250:]
        scope = "tail_250"

    conflicts = sum(1 for ln in lines if "Conflict" in ln or "dispatch transaction failed" in ln)
    db_locks = sum(1 for ln in lines if "database is locked" in ln)
    tracebacks = sum(1 for ln in lines if "Traceback (most recent call last):" in ln)
    details = {
        "scope": scope,
        "inspected_lines": len(lines),
        "conflict_or_dispatch_errors": conflicts,
        "database_locked_errors": db_locks,
        "tracebacks": tracebacks,
    }
    if conflicts >= 5 or db_locks >= 3:
        return CheckResult(
            "runtime_log_loops",
            "FAIL",
            f"Recurring runtime errors ({scope}, {len(lines)} lines: conflicts={conflicts}, db_locked={db_locks}, tracebacks={tracebacks})",
            details,
        )
    if conflicts > 0 or db_locks > 0 or tracebacks > 0:
        return CheckResult(
            "runtime_log_loops",
            "WARN",
            f"Recent log warnings ({scope}, {len(lines)} lines: conflicts={conflicts}, db_locked={db_locks}, tracebacks={tracebacks})",
            details,
        )
    return CheckResult(
        "runtime_log_loops",
        "PASS",
        f"0 Conflict / lock / traceback loops ({scope}, {len(lines)} lines inspected)",
        details,
    )


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * pct))))
    return ordered[idx]


def check_phone_link_log(data_dir: Path, window_minutes: int = 30) -> CheckResult:
    log_path = data_dir / "access/phone-link.log"
    if not log_path.exists():
        return CheckResult("phone_link_traffic", "SKIP", "phone-link.log not found", {})
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return CheckResult("phone_link_traffic", "WARN", f"Cannot read phone-link.log: {type(exc).__name__}", {})

    events: list[tuple[float, str, str, str]] = []
    for line in lines:
        m = PHONE_LINK_RE.match(line.strip())
        if m:
            events.append((float(m.group("ts")), m.group("attempt"), m.group("kind"), m.group("val")))
    if not events:
        return CheckResult("phone_link_traffic", "SKIP", "No structured events in phone-link.log", {})

    newest_ts = events[-1][0]
    cutoff = newest_ts - max(60, window_minutes * 60)
    recent = [e for e in events if e[0] >= cutoff]
    span_seconds = max(1.0, recent[-1][0] - recent[0][0]) if len(recent) >= 2 else 60.0
    span_minutes = span_seconds / 60.0

    started: dict[str, tuple[float, str]] = {}
    receive_body_attempts: set[str] = set()
    route_counts: dict[str, int] = defaultdict(int)
    route_latencies_ms: dict[str, list[float]] = defaultdict(list)
    status_5xx: dict[str, int] = defaultdict(int)
    client_body_drops: dict[str, int] = defaultdict(int)

    for ts, attempt, kind, val in recent:
        if kind == "received":
            started[attempt] = (ts, val)
            route_counts[val] += 1
        elif kind == "upload-failure":
            if val == "receive-body":
                receive_body_attempts.add(attempt)
        elif kind == "response":
            info = started.pop(attempt, None)
            dropped_body = attempt in receive_body_attempts
            receive_body_attempts.discard(attempt)
            if info:
                start_ts, route = info
                if ts >= start_ts:
                    route_latencies_ms[route].append((ts - start_ts) * 1000.0)
                if val.isdigit():
                    code = int(val)
                    if dropped_body or code == 408:
                        client_body_drops[route] += 1
                    elif code >= 500:
                        status_5xx[route] += 1

    route_stats = {}
    storm_routes: list[str] = []
    slow_routes: list[str] = []
    for route, count in sorted(route_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        rpm = round(count / max(span_minutes, 1.0), 2)
        lats = route_latencies_ms.get(route, [])
        p50 = round(_percentile(lats, 0.50), 1) if lats else None
        p95 = round(_percentile(lats, 0.95), 1) if lats else None
        route_stats[route] = {
            "count": count,
            "req_per_min": rpm,
            "p50_ms": p50,
            "p95_ms": p95,
            "errors_5xx": status_5xx.get(route, 0),
            "client_body_drops": client_body_drops.get(route, 0),
        }
        # Flag sustained idle/foreground polling storms (>6 req/min over >=2m).
        if route in POLL_CHECK_ROUTES and span_minutes >= 2.0 and count >= 12 and rpm > 6.0:
            storm_routes.append(f"{route} ({rpm}/min)")
        if route in HOT_READ_ROUTES and p95 is not None and p95 > 1000.0:
            slow_routes.append(f"{route} (p95={p95}ms)")

    total_5xx = sum(status_5xx.values())
    total_body_drops = sum(client_body_drops.values())
    details = {
        "window_span_minutes": round(span_minutes, 1),
        "total_requests": sum(route_counts.values()),
        "total_5xx": total_5xx,
        "total_client_body_drops": total_body_drops,
        "polling_storms": storm_routes,
        "slow_read_routes": slow_routes,
        "routes": route_stats,
    }
    if total_5xx >= 5:
        return CheckResult(
            "phone_link_traffic",
            "FAIL",
            f"{total_5xx} HTTP 5xx error(s) in recent {round(span_minutes, 1)}m window",
            details,
        )
    if storm_routes or slow_routes or total_5xx > 0 or total_body_drops >= 3:
        parts = []
        if storm_routes:
            parts.append("polling storm: " + ", ".join(storm_routes))
        if slow_routes:
            parts.append("slow Mac handler: " + ", ".join(slow_routes))
        if total_5xx:
            parts.append(f"5xx={total_5xx}")
        if total_body_drops:
            parts.append(f"client_body_drops={total_body_drops}")
        return CheckResult("phone_link_traffic", "WARN", "; ".join(parts), details)
    return CheckResult(
        "phone_link_traffic",
        "PASS",
        f"{sum(route_counts.values())} reqs over {round(span_minutes, 1)}m; 0 polling storms, 0 5xx"
        + (f", {total_body_drops} client body drop(s)" if total_body_drops else ""),
        details,
    )


def check_desktop_webrtc(data_dir: Path, daemon_started_at: float | None) -> CheckResult:
    nt_path = data_dir / "tailscale/network-timing.json"
    if not nt_path.exists():
        return CheckResult("desktop_webrtc_quality", "SKIP", "network-timing.json not found", {})
    try:
        doc = json.loads(nt_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return CheckResult("desktop_webrtc_quality", "WARN", f"Cannot parse network-timing.json: {type(exc).__name__}", {})

    sending = [
        e for e in doc.get("requests", [])
        if isinstance(e, dict)
        and e.get("category") == "desktop-video"
        and e.get("event") == "sending"
        and isinstance(e.get("statistics"), dict)
    ]
    if not sending:
        return CheckResult("desktop_webrtc_quality", "SKIP", "No desktop-video sending telemetry recorded", {})

    # Strict allowlist: never inspect IP/address/credential fields.
    def parse_sample(entry: dict) -> dict:
        stats = entry["statistics"]
        w = int(stats["outbound-rtp.frameWidth"]) if str(stats.get("outbound-rtp.frameWidth", "")).isdigit() else None
        h = int(stats["outbound-rtp.frameHeight"]) if str(stats.get("outbound-rtp.frameHeight", "")).isdigit() else None
        bytes_sent = int(stats["outbound-rtp.bytesSent"]) if str(stats.get("outbound-rtp.bytesSent", "")).isdigit() else None
        fps_raw = stats.get("outbound-rtp.framesPerSecond")
        fps = float(fps_raw) if fps_raw is not None and re.fullmatch(r"\d+(?:\.\d+)?", str(fps_raw)) else None
        rtt_raw = stats.get("pair.rttMs")
        rtt = float(rtt_raw) if rtt_raw is not None and re.fullmatch(r"\d+(?:\.\d+)?", str(rtt_raw)) else None
        return {
            "at": float(entry.get("at", 0.0)),
            "width": w,
            "height": h,
            "bytes_sent": bytes_sent,
            "fps": fps,
            "rtt_ms": rtt,
            "codec": str(stats.get("codec.mimeType", "")) or None,
            "quality_limitation": str(stats.get("outbound-rtp.qualityLimitationReason", "")) or None,
            "path_types": f"{stats.get('pair.localType', '?')}->{stats.get('pair.remoteType', '?')}",
        }

    samples = [parse_sample(e) for e in sending]
    recent = [s for s in samples if daemon_started_at is None or s["at"] >= daemon_started_at]
    historical = False
    active_samples = recent
    if not active_samples:
        historical = True
        active_samples = samples[-5:]

    last = active_samples[-1]
    bitrate_kbps = None
    if len(active_samples) >= 2:
        prev = active_samples[-2]
        dt = last["at"] - prev["at"]
        if dt > 0.5 and last["bytes_sent"] is not None and prev["bytes_sent"] is not None and last["bytes_sent"] >= prev["bytes_sent"]:
            bitrate_kbps = round(((last["bytes_sent"] - prev["bytes_sent"]) * 8.0) / (dt * 1000.0), 1)

    short_edge = min(last["width"], last["height"]) if last["width"] and last["height"] else None
    issues: list[str] = []
    if short_edge is not None and short_edge < 720:
        issues.append(f"low resolution {last['width']}x{last['height']}")
    if bitrate_kbps is not None and bitrate_kbps < 300.0:
        issues.append(f"low bitrate {bitrate_kbps} Kbps")
    if last["quality_limitation"] == "bandwidth":
        issues.append("bandwidth-limited")
    if last["rtt_ms"] is not None and last["rtt_ms"] > 600.0:
        issues.append(f"high RTT {last['rtt_ms']}ms")

    details = {
        "scope": "historical_before_restart" if historical else "current_daemon",
        "sample_count": len(active_samples),
        "last_at": datetime.fromtimestamp(last["at"]).isoformat(timespec="seconds"),
        "resolution": f"{last['width']}x{last['height']}" if last["width"] and last["height"] else None,
        "fps": last["fps"],
        "bitrate_kbps": bitrate_kbps,
        "rtt_ms": last["rtt_ms"],
        "codec": last["codec"],
        "quality_limitation": last["quality_limitation"],
        "path_types": last["path_types"],
    }
    if historical:
        note = f"No post-restart desktop session yet; last pre-restart sample was {details['resolution']} @ {bitrate_kbps or '?'} Kbps"
        return CheckResult("desktop_webrtc_quality", "PASS", note, details)
    if short_edge is not None and short_edge < 720:
        return CheckResult("desktop_webrtc_quality", "FAIL", "Degraded stream: " + ", ".join(issues), details)
    if issues:
        return CheckResult("desktop_webrtc_quality", "WARN", "Stream quality warning: " + ", ".join(issues), details)
    return CheckResult(
        "desktop_webrtc_quality",
        "PASS",
        f"Healthy stream: {details['resolution']} @ {bitrate_kbps or '?'} Kbps, RTT={last['rtt_ms']}ms ({last['codec']})",
        details,
    )


def check_live_today_probe(data_dir: Path, daemon_alive: bool) -> CheckResult:
    if not daemon_alive:
        return CheckResult("live_today_probe", "SKIP", "Mac daemon not running", {})
    conn_path = data_dir / "connection.json"
    key_path = data_dir / "api-key"
    if not conn_path.exists() or not key_path.exists():
        return CheckResult("live_today_probe", "SKIP", "connection.json or api-key missing", {})
    try:
        conn_info = json.loads(conn_path.read_text(encoding="utf-8"))
        port = int(conn_info["port"])
        api_key = key_path.read_text(encoding="utf-8").strip()
    except Exception as exc:
        return CheckResult("live_today_probe", "WARN", f"Cannot read local connection config: {type(exc).__name__}", {})

    url = f"http://127.0.0.1:{port}/momo/v1/briefing/edition"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    t0 = time.monotonic()
    try:
        with opener.open(req, timeout=5.0) as resp:
            status = resp.status
            body = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        return CheckResult(
            "live_today_probe",
            "FAIL",
            f"Local Today probe failed: {type(exc).__name__}",
            {"error_type": type(exc).__name__},
        )
    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
    has_summaries = isinstance(body.get("edition_summaries"), list)
    details = {
        "status": status,
        "elapsed_ms": elapsed_ms,
        "has_inline_edition_summaries": has_summaries,
        "summary_count": len(body.get("edition_summaries", [])) if has_summaries else 0,
    }
    if status != 200 or not has_summaries or elapsed_ms > 1000.0:
        return CheckResult(
            "live_today_probe",
            "FAIL",
            f"Today endpoint degraded (HTTP {status}, {elapsed_ms}ms, inline_summaries={has_summaries})",
            details,
        )
    if elapsed_ms > 250.0:
        return CheckResult(
            "live_today_probe",
            "WARN",
            f"Today endpoint slow on localhost ({elapsed_ms}ms, inline_summaries={has_summaries})",
            details,
        )
    return CheckResult(
        "live_today_probe",
        "PASS",
        f"HTTP 200 in {elapsed_ms}ms with {details['summary_count']} inline edition summaries",
        details,
    )


MAC_APP_RSS_WARN_MIB = 1536.0
MAC_APP_RSS_FAIL_MIB = 3072.0
MAC_APP_CPU_WARN_PCT = 85.0
MAC_APP_CPU_FAIL_PCT = 95.0


def _sample_mac_app_processes() -> list[dict]:
    """Return live MoMoAgentMac GUI processes via `ps` (privacy-safe: PID/CPU/RSS only)."""
    proc = subprocess.run(
        ["ps", "-axo", "pid=,pcpu=,rss=,comm="],
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    if proc.returncode != 0:
        return []
    matches: list[dict] = []
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        pid_s, cpu_s, rss_s, comm = parts
        if not (comm.endswith("/Contents/MacOS/MoMoAgentMac") or comm.endswith("/MoMoAgentMac")):
            continue
        try:
            pid = int(pid_s)
            cpu_pct = float(cpu_s)
            rss_mib = round(int(rss_s) / 1024.0, 1)
        except ValueError:
            continue
        matches.append({"pid": pid, "cpu_pct": cpu_pct, "rss_mib": rss_mib})
    return matches


def check_mac_app_process_health(
    *,
    sample_fn: Callable[[], list[dict]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    sample_interval: float = 1.0,
    platform_name: str | None = None,
) -> CheckResult:
    """Detect runaway macOS GUI memory leaks (e.g. SelectionOverlay @autoreleasepool leak)
    and sustained main-thread CPU livelocks on the running `MoMoAgentMac` process.
    """
    plat = sys.platform if platform_name is None else platform_name
    if plat != "darwin":
        return CheckResult("mac_app_process", "SKIP", f"Not macOS ({plat})", {})

    sampler = _sample_mac_app_processes if sample_fn is None else sample_fn
    try:
        first = sampler()
    except Exception as exc:
        return CheckResult(
            "mac_app_process",
            "WARN",
            f"Unable to sample MoMoAgentMac process: {type(exc).__name__}",
            {"error_type": type(exc).__name__},
        )
    if not first:
        return CheckResult("mac_app_process", "SKIP", "MoMoAgentMac GUI app not running", {})

    # Pick the highest-RSS GUI instance if multiple dev builds are open.
    primary = max(first, key=lambda p: (p["rss_mib"], p["cpu_pct"]))
    cpu_samples = [float(primary["cpu_pct"])]
    rss_mib = float(primary["rss_mib"])
    pid = int(primary["pid"])

    # Only pay the confirmation sleep when sample 1 shows elevated CPU, keeping healthy runs <300ms.
    if primary["cpu_pct"] >= MAC_APP_CPU_WARN_PCT:
        if sample_interval > 0:
            sleep_fn(sample_interval)
        try:
            second = sampler()
        except Exception:
            second = []
        second_match = next((p for p in second if int(p["pid"]) == pid), None)
        if second_match is not None:
            cpu_samples.append(float(second_match["cpu_pct"]))
            rss_mib = max(rss_mib, float(second_match["rss_mib"]))

    sustained_cpu = min(cpu_samples) if len(cpu_samples) >= 2 else 0.0
    peak_cpu = max(cpu_samples)
    details = {
        "pid": pid,
        "rss_mib": round(rss_mib, 1),
        "cpu_samples_pct": [round(c, 1) for c in cpu_samples],
        "sustained_cpu_pct": round(sustained_cpu, 1),
        "process_count": len(first),
    }

    if rss_mib >= MAC_APP_RSS_FAIL_MIB or sustained_cpu >= MAC_APP_CPU_FAIL_PCT:
        return CheckResult(
            "mac_app_process",
            "FAIL",
            f"MoMoAgentMac unhealthy (pid={pid}, rss={rss_mib:.1f} MiB, sustained_cpu={sustained_cpu:.1f}%)",
            details,
        )
    if rss_mib >= MAC_APP_RSS_WARN_MIB or sustained_cpu >= MAC_APP_CPU_WARN_PCT:
        return CheckResult(
            "mac_app_process",
            "WARN",
            f"MoMoAgentMac elevated load (pid={pid}, rss={rss_mib:.1f} MiB, sustained_cpu={sustained_cpu:.1f}%)",
            details,
        )
    return CheckResult(
        "mac_app_process",
        "PASS",
        f"MoMoAgentMac healthy (pid={pid}, rss={rss_mib:.1f} MiB, cpu={peak_cpu:.1f}%)",
        details,
    )


def run_doctor(data_dir: Path, window_minutes: int = 30, probe: bool = True) -> dict:
    pid, started_at, alive = _daemon_info(data_dir)
    results = [
        check_sqlite_jobs(data_dir),
        check_runtime_log(data_dir),
        check_phone_link_log(data_dir, window_minutes=window_minutes),
        check_desktop_webrtc(data_dir, daemon_started_at=started_at if alive else None),
    ]
    if probe:
        results.append(check_mac_app_process_health())
        results.append(check_live_today_probe(data_dir, daemon_alive=alive))
    return {
        "daemon_running": alive,
        "daemon_pid": pid if alive else None,
        "checks": [asdict(r) for r in results],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MoMo Agent live production health doctor")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--window-minutes", type=int, default=30)
    parser.add_argument("--no-probe", action="store_true", help="Skip live localhost HTTP probe")
    parser.add_argument("--strict", action="store_true", help="Treat WARN as non-zero exit")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    report = run_doctor(args.data_dir, window_minutes=args.window_minutes, probe=not args.no_probe)
    checks = report["checks"]
    has_fail = any(c["status"] == "FAIL" for c in checks)
    has_warn = any(c["status"] == "WARN" for c in checks)

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        daemon_label = f"running (pid={report['daemon_pid']})" if report["daemon_running"] else "stopped"
        print(f"MoMo Agent Health Doctor | daemon: {daemon_label}")
        for c in checks:
            print(f"  [{c['status']:4s}] {c['name']}: {c['summary']}")

    if has_fail or (args.strict and has_warn):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
