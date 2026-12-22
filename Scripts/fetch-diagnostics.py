#!/usr/bin/env python3
"""Maintainer CLI to list, download, verify, and unpack MoMo Agent diagnostic bundles.

Auth token lookup order (never commit secrets):
1. MOMO_DIAG_ADMIN_SECRET environment variable
2. ~/.config/momo-diag-admin-secret (must be mode 0600)

Examples:
  python3 Scripts/fetch-diagnostics.py list
  python3 Scripts/fetch-diagnostics.py MOMO-7K4P-9X2M
  python3 Scripts/fetch-diagnostics.py delete MOMO-7K4P-9X2M
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile

DEFAULT_GATEWAY_URL = "https://diag.momoagent.im"
DEFAULT_SECRET_PATH = Path.home() / ".config/momo-diag-admin-secret"
BUNDLE_ID_RE = re.compile(r"^MOMO-[23456789ABCDEFGHJKMNPQRSTVWXYZ]{4}-[23456789ABCDEFGHJKMNPQRSTVWXYZ]{4}$")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(req.full_url, code, "Redirects disabled", headers, fp)


def load_admin_secret() -> str:
    env_val = os.environ.get("MOMO_DIAG_ADMIN_SECRET", "").strip()
    if env_val:
        return env_val
    if DEFAULT_SECRET_PATH.is_file():
        if DEFAULT_SECRET_PATH.is_symlink() or (DEFAULT_SECRET_PATH.stat().st_mode & 0o077):
            raise SystemExit(f"ERROR: {DEFAULT_SECRET_PATH} must have private permissions (chmod 600)")
        token = DEFAULT_SECRET_PATH.read_text(encoding="utf-8").strip()
        if token:
            return token
    raise SystemExit(
        "ERROR: Missing admin secret. Set MOMO_DIAG_ADMIN_SECRET or store it in ~/.config/momo-diag-admin-secret (chmod 600)."
    )


def api_request(base_url: str, path: str, *, method: str = "GET", secret: str) -> tuple[int, bytes, dict[str, str]]:
    url = base_url.rstrip("/") + path
    req = urllib.request.Request(
        url,
        method=method,
        headers={
            "Authorization": f"Bearer {secret}",
            "User-Agent": "MoMoAgent-DiagFetch/1.0",
        },
    )
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(req, timeout=30) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, resp.read(), headers
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise SystemExit(f"HTTP {exc.code} for {method} {path}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f"Network error for {url}: {exc}") from exc


def cmd_list(base_url: str, secret: str, limit: int) -> int:
    _, raw, _ = api_request(base_url, f"/admin/bundles?limit={limit}", secret=secret)
    data = json.loads(raw.decode("utf-8"))
    bundles = data.get("bundles", [])
    if not bundles:
        print("No diagnostic bundles stored.")
        return 0
    for b in bundles:
        kb = b["size_bytes"] / 1024.0
        note = f" | note: {b['note']}" if b.get("note") else ""
        print(
            f"{b['id']}  {b['created_at']}  {kb:6.1f} KiB  "
            f"app={b.get('app_version') or '-'}  platform={b.get('platform') or '-'}{note}"
        )
    return 0


def cmd_fetch(base_url: str, secret: str, bundle_id: str, out_dir: Path | None) -> int:
    normalized = bundle_id.strip().upper()
    if not BUNDLE_ID_RE.match(normalized):
        raise SystemExit(f"Invalid bundle ID: {bundle_id}")
    _, zip_bytes, headers = api_request(base_url, f"/admin/bundles/{normalized}", secret=secret)
    actual_sha = hashlib.sha256(zip_bytes).hexdigest()
    expected_sha = headers.get("x-momo-bundle-sha256", "").strip().lower()
    if expected_sha and actual_sha != expected_sha:
        raise SystemExit(f"SHA-256 mismatch: expected {expected_sha}, got {actual_sha}")

    target_dir = out_dir.expanduser().resolve() if out_dir else Path(tempfile.gettempdir()) / f"momo-diag-{normalized}"
    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    zip_path = target_dir / f"momo-diag-{normalized}.zip"
    zip_path.write_bytes(zip_bytes)
    os.chmod(zip_path, 0o600)

    extract_dir = target_dir / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            # Prevent Zip Slip traversal
            dest = (extract_dir / member.filename).resolve()
            if not str(dest).startswith(str(extract_dir.resolve()) + os.sep):
                raise SystemExit(f"Refusing unsafe zip member path: {member.filename}")
            if member.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(zf.read(member))

    print(f"Downloaded {normalized} ({len(zip_bytes) / 1024:.1f} KiB, sha256={actual_sha[:12]}...)")
    print(f"Extracted: {extract_dir}")

    summary_path = extract_dir / "summary.json"
    if summary_path.is_file():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        app = summary.get("app") or {}
        rt = summary.get("runtime") or {}
        notice = summary.get("provider_notice")
        client = summary.get("client_context") or {}
        print("\n--- Summary ---")
        print(f"App:      {app.get('version')} ({app.get('build')}) | macOS {app.get('macos_version')} ({app.get('arch')})")
        print(f"Runtime:  engine={rt.get('engine')} provider={rt.get('provider')} model={rt.get('model')} host={rt.get('endpoint_host')}")
        print(f"DSH:      ready={rt.get('dsh_ready')} error={rt.get('dsh_error')}")
        if client.get("note"):
            print(f"Note:     [{client.get('platform', '-')}] {client['note']}")
        if notice:
            print(f"Notice:   kind={notice.get('kind')} provider={notice.get('provider')} msg={notice.get('short_error')}")
        runs = (summary.get("bridge") or {}).get("recent_chat_runs") or []
        failed = [r for r in runs if r.get("status") == "failed"]
        print(f"Runs:     {len(runs)} recent ({len(failed)} failed)")
        for r in failed[:5]:
            print(
                f"  - {r.get('run_id')} gen={r.get('generation')} polled={r.get('polled')} "
                f"dur={r.get('duration_s')}s err={r.get('error')}"
            )
    return 0


def cmd_delete(base_url: str, secret: str, bundle_id: str) -> int:
    normalized = bundle_id.strip().upper()
    if not BUNDLE_ID_RE.match(normalized):
        raise SystemExit(f"Invalid bundle ID: {bundle_id}")
    _, raw, _ = api_request(base_url, f"/admin/bundles/{normalized}", method="DELETE", secret=secret)
    print(raw.decode("utf-8"))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch MoMo Agent uploaded diagnostic bundles")
    parser.add_argument("target", help="'list', 'delete', or bundle ID (e.g. MOMO-7K4P-9X2M)")
    parser.add_argument("bundle_id", nargs="?", default=None, help="Bundle ID when target is 'delete'")
    parser.add_argument("--url", default=os.environ.get("MOMO_DIAGNOSTICS_UPLOAD_URL", DEFAULT_GATEWAY_URL))
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--out", type=Path, default=None, help="Output directory for downloaded bundle")
    args = parser.parse_args(argv)

    secret = load_admin_secret()
    if args.target == "list":
        return cmd_list(args.url, secret, args.limit)
    if args.target == "delete":
        if not args.bundle_id:
            raise SystemExit("Usage: fetch-diagnostics.py delete MOMO-XXXX-XXXX")
        return cmd_delete(args.url, secret, args.bundle_id)
    return cmd_fetch(args.url, secret, args.target, args.out)


if __name__ == "__main__":
    raise SystemExit(main())
