#!/usr/bin/env python3
"""Sign a bundled MoMo Agent.app inside-out with Developer ID + Hardened Runtime."""
from __future__ import annotations
import argparse
import os
from pathlib import Path
import subprocess
import sys
import time

MAGICS = {
    b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca",
    b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca",
}
ENTITLED_EXECUTABLES = {"python3.14", "node", "agent-desktop-macos-helper"}


def is_macho(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with path.open("rb") as fp:
            return fp.read(4) in MAGICS
    except OSError:
        return False


TRANSIENT_CODESIGN_MARKERS = (
    "timestamp",
    "timed out",
    "connection",
    "network",
    "temporarily unavailable",
)


def codesign(path: Path, identity: str, entitlements: Path | None = None, attempts: int = 4) -> None:
    cmd = ["codesign", "--force", "--sign", identity, "--timestamp", "--options", "runtime"]
    if entitlements is not None:
        cmd.extend(["--entitlements", str(entitlements)])
    cmd.append(str(path))
    for attempt in range(1, attempts + 1):
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            return
        stderr = (result.stderr or "").strip()
        lower = stderr.lower()
        if attempt < attempts and any(marker in lower for marker in TRANSIENT_CODESIGN_MARKERS):
            delay = attempt * 2
            print(
                f"[sign-mac-hardened] transient codesign error on {path.name} "
                f"(attempt {attempt}/{attempts}): {stderr}; retrying in {delay}s",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(delay)
            continue
        if stderr:
            print(stderr, file=sys.stderr, flush=True)
        raise subprocess.CalledProcessError(result.returncode, cmd, output=result.stdout, stderr=result.stderr)


def sign_app(app: Path, identity: str, entitlements: Path) -> None:
    app = app.resolve()
    entitlements = entitlements.resolve()
    main_exe = (app / "Contents/MacOS/MoMoAgentMac").resolve()

    nested_apps = sorted(
        [p for p in app.rglob("*.app") if p != app and p.is_dir()],
        key=lambda p: len(p.parts),
        reverse=True,
    )
    frameworks = sorted(
        [p for p in (app / "Contents/Frameworks").glob("*.framework") if p.is_dir()],
        key=lambda p: len(p.parts),
        reverse=True,
    )
    framework_exes = set()
    for fw in frameworks:
        for root, _, files in os.walk(fw):
            for name in files:
                p = Path(root) / name
                if is_macho(p):
                    framework_exes.add(p.resolve())

    for nested_app in nested_apps:
        stale_ticket = nested_app / "Contents/CodeResources"
        if stale_ticket.exists():
            stale_ticket.unlink()

    libs: list[Path] = []
    exes: list[Path] = []
    for root, _, files in os.walk(app):
        for name in files:
            p = Path(root) / name
            if not is_macho(p):
                continue
            rp = p.resolve()
            if rp == main_exe or rp in framework_exes:
                continue
            (libs if p.suffix in (".dylib", ".so", ".node") else exes).append(p)

    print(f"Signing {len(libs)} libs, {len(exes)} executables, {len(nested_apps)} nested apps, {len(frameworks)} frameworks...")
    for p in sorted(libs):
        codesign(p, identity)
    for p in sorted(exes):
        codesign(p, identity, entitlements if p.name in ENTITLED_EXECUTABLES else None)
    for nested_app in nested_apps:
        codesign(nested_app, identity)
    for fw in frameworks:
        codesign(fw, identity)

    codesign(app, identity, entitlements)
    subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", required=True, type=Path)
    parser.add_argument("--sign", required=True, help="Developer ID Application certificate name or SHA-1")
    parser.add_argument(
        "--entitlements",
        type=Path,
        default=Path(__file__).resolve().with_name("MoMoAgentMac.notarize.entitlements"),
    )
    args = parser.parse_args()
    sign_app(args.app, args.sign, args.entitlements)


if __name__ == "__main__":
    main()
