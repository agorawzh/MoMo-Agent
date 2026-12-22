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

# Auto-discover all Tests/AgentRuntime/test_*.py suites by default so newly added tests
# never silently rot outside CI and concurrent PRs never collide on an append-only list.
# Exclude ONLY host-toolchain or live-network suites that cannot run on headless Linux CI.
NON_CI_TEST_FILES: dict[str, str] = {
    "Tests/AgentRuntime/test_relay_server_e2e.py": "requires Go toolchain (go build on Deploy/relay)",
}

REQUIRED_TEST_MODULES: tuple[str, ...] = ("aiohttp", "mcp", "anthropic", "httpx")


def discover_core_test_files(root: Path = ROOT) -> tuple[str, ...]:
    test_dir = root / "Tests/AgentRuntime"
    if not test_dir.is_dir():
        return ()
    discovered: list[str] = []
    for path in sorted(test_dir.glob("test_*.py")):
        rel = path.relative_to(root).as_posix()
        if rel not in NON_CI_TEST_FILES:
            discovered.append(rel)
    return tuple(discovered)


CORE_TEST_FILES: tuple[str, ...] = discover_core_test_files()


def _python_has_modules(python_bin: Path, modules: tuple[str, ...]) -> bool:
    if not python_bin.is_file():
        return False
    check_expr = "; ".join(f"import {mod}" for mod in modules)
    probe = subprocess.run(
        [str(python_bin), "-B", "-c", check_expr],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return probe.returncode == 0


def _resolve_python() -> str | None:
    if all(importlib.util.find_spec(mod) is not None for mod in REQUIRED_TEST_MODULES):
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
        if _python_has_modules(candidate, REQUIRED_TEST_MODULES):
            return str(candidate)
    if importlib.util.find_spec("aiohttp") is not None:
        return sys.executable
    for candidate in candidates:
        if _python_has_modules(candidate, ("aiohttp",)):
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
            "ERROR: No Python interpreter with runtime test dependencies found.\n"
            "Install test dependencies (aiohttp aiortc cryptography pillow httpx openai anthropic pyyaml ruamel.yaml mcp==2.3.0)\n"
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
