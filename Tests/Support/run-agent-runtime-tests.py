#!/usr/bin/env python3
"""Single-source-of-truth runner for MoMo Agent core AgentRuntime Python tests.

Runs with -B (no __pycache__ pollution) and automatically selects an interpreter
that has the runtime test dependencies (aiohttp, etc.) installed — using the active
Python on CI/venv or falling back to the local MoMo Agent runtime venv on macOS.

Usage:
  python3 -B Tests/Support/run-agent-runtime-tests.py
  python3 -B Tests/Support/run-agent-runtime-tests.py -v
  python3 -B Tests/Support/run-agent-runtime-tests.py Tests/AgentRuntime/test_superagent_runtime.py -k turn_error
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]

CORE_TEST_FILES: tuple[str, ...] = (
    "Tests/AgentRuntime/test_architecture_invariants.py",
    "Tests/AgentRuntime/test_attach_testflight_build.py",
    "Tests/AgentRuntime/test_momo_doctor.py",
    "Tests/AgentRuntime/test_context.py",
    "Tests/AgentRuntime/test_memory_review.py",
    "Tests/AgentRuntime/test_interest_reading.py",
    "Tests/AgentRuntime/test_transcript_ingestion.py",
    "Tests/AgentRuntime/test_dream_evidence.py",
    "Tests/AgentRuntime/test_voice_feedback.py",
    "Tests/AgentRuntime/test_acoustic_context.py",
    "Tests/AgentRuntime/test_webrtc.py",
    "Tests/AgentRuntime/test_relay_access.py",
    "Tests/AgentRuntime/test_momo_memory.py",
    "Tests/AgentRuntime/test_morning_briefing.py",
    "Tests/AgentRuntime/test_weekly_wrapped.py",
    "Tests/AgentRuntime/test_recording_summary.py",
    "Tests/AgentRuntime/test_background_quota.py",
    "Tests/AgentRuntime/test_proactive_feedback.py",
    "Tests/AgentRuntime/test_conversation_events.py",
    "Tests/AgentRuntime/test_deliverable_attachments.py",
    "Tests/AgentRuntime/test_push_notifications.py",
    "Tests/AgentRuntime/test_superagent_runtime.py",
    "Tests/AgentRuntime/test_connectors.py",
    "Tests/AgentRuntime/test_apple_pim_delivery.py",
    "Tests/AgentRuntime/test_model_setup.py",
    "Tests/AgentRuntime/test_backends_registry.py",
    "Tests/AgentRuntime/test_agy_acp_client.py",
    "Tests/AgentRuntime/test_agy_backend.py",
    "Tests/AgentRuntime/test_agy_illustrations.py",
)


def _python_has_aiohttp(python_bin: Path) -> bool:
    if not python_bin.is_file():
        return False
    probe = subprocess.run(
        [str(python_bin), "-B", "-c", "import aiohttp"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return probe.returncode == 0


def _resolve_python() -> str | None:
    if importlib.util.find_spec("aiohttp") is not None:
        return sys.executable

    candidates: list[Path] = []
    override = os.environ.get("MOMO_TEST_PYTHON", "").strip()
    if override:
        candidates.append(Path(override).expanduser())
    candidates.extend([
        ROOT / ".venv/bin/python3",
        Path.home() / "Library/Application Support/MoMoAgent/Agent/runtime/venv/bin/python3",
    ])
    for candidate in candidates:
        if _python_has_aiohttp(candidate):
            return str(candidate)
    return None


def _has_explicit_targets(args: list[str]) -> bool:
    skip_next = False
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg in ("-k", "--pattern", "-p", "-s", "-t"):
            skip_next = True
            continue
        if not arg.startswith("-"):
            return True
    return False


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    python_bin = _resolve_python()
    if python_bin is None:
        print(
            "ERROR: No Python interpreter with 'aiohttp' found.\n"
            "Install test dependencies (aiohttp aiortc cryptography pillow openai rich pyyaml)\n"
            "or point MOMO_TEST_PYTHON to a runtime venv.",
            file=sys.stderr,
        )
        return 2

    unittest_args = args if _has_explicit_targets(args) else [*args, *CORE_TEST_FILES]
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [python_bin, "-B", "-m", "unittest", *unittest_args],
        cwd=ROOT,
        env=env,
    )
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
