#!/usr/bin/env python3
"""Zero-pollution runner for standalone macOS Desktop Swift checks (`Tests/MacDesktop/`).

Compiles and runs standalone Swift executables inside a temporary directory (using SwiftPM's
`--scratch-path` and shared cache `~/Library/Caches/org.swift.swiftpm`), leaving no `.build`
artifacts in the checkout.

Usage:
  python3 -B Tests/Support/run-mac-desktop-checks.py
  python3 -B Tests/Support/run-mac-desktop-checks.py --list
  python3 -B Tests/Support/run-mac-desktop-checks.py DesktopAudioTimelineChecks DesktopUpdaterChecks
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
import platform
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SWIFTPM_CACHE = Path.home() / "Library/Caches/org.swift.swiftpm"


@dataclass(frozen=True)
class DesktopCheck:
    name: str
    sources: tuple[str, ...]
    needs_agent_client: bool = False
    needs_audio_dsp: bool = False
    frameworks: tuple[str, ...] = ()
    defines: tuple[str, ...] = ()


STANDALONE_CHECKS: tuple[DesktopCheck, ...] = (
    DesktopCheck(
        name="DesktopUpdaterChecks",
        sources=(
            "Apps/MacApp/Desktop/DesktopUpdaterCore.swift",
            "Tests/MacDesktop/DesktopUpdaterChecks.swift",
        ),
    ),
    DesktopCheck(
        name="NotchSurfaceChecks",
        sources=(
            "Apps/MacApp/Desktop/DesktopNotchSurface.swift",
            "Tests/MacDesktop/NotchSurfaceChecks.swift",
        ),
        frameworks=("AppKit", "SwiftUI"),
    ),
    DesktopCheck(
        name="CompanionStateChecks",
        sources=(
            "Apps/MacApp/Desktop/DesktopCompanionState.swift",
            "Apps/MacApp/Desktop/DesktopNotchLayout.swift",
            "Tests/MacDesktop/CompanionStateChecks.swift",
        ),
        needs_agent_client=True,
    ),
    DesktopCheck(
        name="DesktopAudioTimelineChecks",
        sources=(
            "Apps/MacApp/Desktop/DesktopAudioPlayer.swift",
            "Tests/MacDesktop/DesktopAudioTimelineChecks.swift",
        ),
        needs_agent_client=True,
        needs_audio_dsp=True,
        frameworks=("AVFoundation", "Accelerate", "SwiftUI"),
        defines=("MOMO_STANDALONE_AUDIO_TESTS",),
    ),
)


def _run(cmd: list[str], *, cwd: Path = ROOT) -> None:
    proc = subprocess.run(cmd, cwd=cwd)
    if proc.returncode != 0:
        raise SystemExit(proc.returncode)


def _build_agent_client(scratch_path: Path, cache_path: Path) -> Path:
    cmd = [
        "swift",
        "build",
        "--package-path",
        str(ROOT / "Packages/MoMoAgentAgentClient"),
        "--target",
        "MoMoAgentClient",
        "--scratch-path",
        str(scratch_path),
        "--cache-path",
        str(cache_path),
    ]
    _run(cmd)
    bin_path_proc = subprocess.run(
        [
            "swift",
            "build",
            "--package-path",
            str(ROOT / "Packages/MoMoAgentAgentClient"),
            "--scratch-path",
            str(scratch_path),
            "--cache-path",
            str(cache_path),
            "--show-bin-path",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return Path(bin_path_proc.stdout.strip())


def _build_audio_dsp(tmp_root: Path) -> tuple[Path, Path]:
    """Compile pure-Swift MoMoAudioDSP into a standalone static library without needing SherpaOnnx binaries."""
    dsp_dir = tmp_root / "momo-audio-dsp"
    dsp_dir.mkdir(parents=True, exist_ok=True)
    dsp_sources = sorted((ROOT / "Packages/MoMoAgentKit/Sources/MoMoAudioDSP").glob("*.swift"))
    if not dsp_sources:
        print("ERROR: Missing MoMoAudioDSP Swift sources", file=sys.stderr)
        raise SystemExit(1)
    lib_path = dsp_dir / "libMoMoAudioDSP.a"
    mod_path = dsp_dir / "MoMoAudioDSP.swiftmodule"
    cmd = [
        "swiftc",
        "-swift-version",
        "6",
        "-parse-as-library",
        "-module-name",
        "MoMoAudioDSP",
        "-emit-library",
        "-static",
        "-emit-module",
        "-emit-module-path",
        str(mod_path),
        "-o",
        str(lib_path),
        *(str(p) for p in dsp_sources),
    ]
    _run(cmd)
    return dsp_dir, lib_path


def _resolve_agent_client_link_inputs(bin_path: Path, scratch_path: Path) -> tuple[list[Path], list[Path]]:
    """Locate Swift module search paths and linkable archive/object inputs across SwiftPM & Swift Build layouts."""
    include_dirs: list[Path] = []
    for candidate in (bin_path, bin_path / "Modules"):
        if candidate.is_dir():
            include_dirs.append(candidate)

    for direct in (bin_path / "libMoMoAgentClient.a", bin_path / "MoMoAgentClient.o"):
        if direct.is_file():
            return include_dirs, [direct]

    legacy_objs = sorted((bin_path / "MoMoAgentClient.build").rglob("*.swift.o"))
    if legacy_objs:
        return include_dirs, legacy_objs

    for pattern in ("libMoMoAgentClient.a", "MoMoAgentClient.o"):
        matches = sorted(scratch_path.rglob(pattern))
        if matches:
            return include_dirs, [matches[0]]

    swift_objs = sorted(
        p for p in scratch_path.rglob("*.o") if "MoMoAgentClient" in str(p) and "Tests" not in str(p)
    )
    return include_dirs, swift_objs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run standalone macOS Desktop Swift checks.")
    parser.add_argument("checks", nargs="*", help="Optional subset of check names to run.")
    parser.add_argument("--list", action="store_true", help="List available standalone checks.")
    parser.add_argument(
        "--cache-path",
        type=Path,
        default=DEFAULT_SWIFTPM_CACHE,
        help="SwiftPM cache path reused across worktrees.",
    )
    args = parser.parse_args(argv)

    by_name = {c.name: c for c in STANDALONE_CHECKS}
    if args.list:
        for check in STANDALONE_CHECKS:
            print(check.name)
        return 0

    if platform.system() != "Darwin":
        print("ERROR: Tests/MacDesktop Swift checks require macOS.", file=sys.stderr)
        return 2

    if args.checks:
        unknown = [name for name in args.checks if name not in by_name]
        if unknown:
            print(
                f"ERROR: Unknown check(s): {', '.join(unknown)}. Available: {', '.join(by_name)}",
                file=sys.stderr,
            )
            return 2
        selected = [by_name[name] for name in args.checks]
    else:
        selected = list(STANDALONE_CHECKS)

    with tempfile.TemporaryDirectory(prefix="momo-mac-desktop-checks-") as tmp:
        tmp_root = Path(tmp)
        scratch_path = tmp_root / "swiftpm-build"
        agent_client_includes: list[Path] = []
        agent_client_links: list[Path] = []
        if any(c.needs_agent_client for c in selected):
            agent_client_bin = _build_agent_client(scratch_path, args.cache_path)
            agent_client_includes, agent_client_links = _resolve_agent_client_link_inputs(
                agent_client_bin, scratch_path
            )
            if not agent_client_links:
                print(
                    f"ERROR: Could not locate compiled MoMoAgentClient archive/objects under {scratch_path}",
                    file=sys.stderr,
                )
                return 1

        audio_dsp_include: Path | None = None
        audio_dsp_obj: Path | None = None
        if any(c.needs_audio_dsp for c in selected):
            audio_dsp_include, audio_dsp_obj = _build_audio_dsp(tmp_root)

        for check in selected:
            out_bin = tmp_root / check.name
            cmd = ["swiftc", "-parse-as-library", "-o", str(out_bin)]
            if check.needs_agent_client:
                for inc in agent_client_includes:
                    cmd.extend(["-I", str(inc)])
                cmd.extend(str(p) for p in agent_client_links)
            if check.needs_audio_dsp and audio_dsp_include is not None and audio_dsp_obj is not None:
                cmd.extend(["-I", str(audio_dsp_include), str(audio_dsp_obj)])
            for fw in check.frameworks:
                cmd.extend(["-framework", fw])
            for flag in check.defines:
                cmd.extend(["-D", flag])
            cmd.extend(str(ROOT / rel) for rel in check.sources)
            print(f"==> Compiling & running {check.name}")
            _run(cmd)
            _run([str(out_bin)])

    print(f"PASS: {len(selected)} macOS Desktop check(s) succeeded")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
