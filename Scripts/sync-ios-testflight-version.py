#!/usr/bin/env python3
"""Sync the latest approved public TestFlight iOS build to momoagent.im/versions.json.

Only considers builds that are:
1. Attached to the public TestFlight external beta group,
2. Valid and non-expired (`processingState == "VALID"` and `expired != True`),
3. Approved for external testing (`externalBuildState` in `{"BETA_APPROVED", "IN_BETA_TESTING"}`).

When a newer approved build is live compared to the currently published manifest at
`https://momoagent.im/versions.json` (or when `--force` is set), dispatches the
`momo-ios-version-published` repository_dispatch event to `xilanhua12138/WatchMyLife-web`.
"""
from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass
import json
import os
import re
import sys
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

APP_ID = "6845394740"
BETA_GROUP_ID = "1ee8db52-a5c8-4c8c-917e-dd889bb01971"
WEB_REPO = "xilanhua12138/WatchMyLife-web"
DISPATCH_EVENT_TYPE = "momo-ios-version-published"
DEFAULT_MANIFEST_URL = "https://momoagent.im/versions.json"
DEFAULT_TESTFLIGHT_URL = "https://testflight.apple.com/join/CyXeY2MP"
LIVE_EXTERNAL_STATES = frozenset({"BETA_APPROVED", "IN_BETA_TESTING"})

_SEMVER_RE = re.compile(r"^[vV]?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z.-]+))?$")


@dataclass(frozen=True)
class ApprovedTestFlightBuild:
    build_id: str
    version: str
    build: int
    external_state: str
    published_at: str | None
    notes_zh: str | None
    notes_en: str | None


def parse_semver(raw: Any) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]] | None:
    """Return a strictly comparable SemVer key tuple, or None if invalid."""
    if not isinstance(raw, str):
        return None
    match = _SEMVER_RE.match(raw.strip())
    if not match:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    prerelease = match.group(4)
    if prerelease is None:
        return (major, minor, patch, 1, ())
    parts: list[tuple[int, int | str]] = []
    for part in prerelease.split("."):
        if part.isdigit():
            parts.append((0, int(part)))
        else:
            parts.append((1, part))
    return (major, minor, patch, 0, tuple(parts))


def normalize_semver(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    match = _SEMVER_RE.match(raw.strip())
    if not match:
        return None
    base = f"{match.group(1)}.{match.group(2)}.{match.group(3)}"
    return f"{base}-{match.group(4)}" if match.group(4) else base


def parse_positive_int(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.isdigit():
            value = int(stripped)
            return value if value > 0 else None
    return None


def _clean_notes(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.replace("\r\n", "\n").strip()
    return cleaned[:3800] if cleaned else None


def select_latest_approved_build(payload: dict[str, Any]) -> ApprovedTestFlightBuild | None:
    """Select the highest (SemVer, build) approved public TestFlight build from an ASC /v1/builds response."""
    builds = payload.get("data") or []
    included = payload.get("included") or []

    included_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for item in included:
        item_type = item.get("type")
        item_id = item.get("id")
        if item_type and item_id:
            included_by_key[(item_type, item_id)] = item

    best: tuple[tuple[Any, int], ApprovedTestFlightBuild] | None = None

    for build in builds:
        attrs = build.get("attributes") or {}
        if attrs.get("processingState") != "VALID":
            continue
        if attrs.get("expired") is True:
            continue

        build_num = parse_positive_int(attrs.get("version"))
        if build_num is None:
            continue

        rels = build.get("relationships") or {}

        beta_detail_ref = (rels.get("buildBetaDetail") or {}).get("data") or {}
        beta_detail = included_by_key.get((beta_detail_ref.get("type", ""), beta_detail_ref.get("id", "")))
        if not beta_detail:
            # Fallback: ASC sometimes uses the build id directly for buildBetaDetails.
            beta_detail = included_by_key.get(("buildBetaDetails", build.get("id", "")))
        external_state = ((beta_detail or {}).get("attributes") or {}).get("externalBuildState")
        if external_state not in LIVE_EXTERNAL_STATES:
            continue

        pre_ref = (rels.get("preReleaseVersion") or {}).get("data") or {}
        pre = included_by_key.get((pre_ref.get("type", ""), pre_ref.get("id", "")))
        pre_attrs = (pre or {}).get("attributes") or {}
        if pre_attrs.get("platform") not in (None, "IOS"):
            continue
        marketing_version = normalize_semver(pre_attrs.get("version"))
        semver_key = parse_semver(marketing_version)
        if not marketing_version or semver_key is None:
            continue

        notes_zh: str | None = None
        notes_en: str | None = None
        loc_refs = (rels.get("betaBuildLocalizations") or {}).get("data") or []
        for ref in loc_refs:
            loc = included_by_key.get((ref.get("type", ""), ref.get("id", "")))
            loc_attrs = (loc or {}).get("attributes") or {}
            locale = (loc_attrs.get("locale") or "").lower()
            whats_new = _clean_notes(loc_attrs.get("whatsNew"))
            if not whats_new:
                continue
            if locale in ("zh-hans", "zh-cn", "zh") and notes_zh is None:
                notes_zh = whats_new
            elif locale in ("en-us", "en-gb", "en") and notes_en is None:
                notes_en = whats_new

        candidate = ApprovedTestFlightBuild(
            build_id=str(build.get("id") or ""),
            version=marketing_version,
            build=build_num,
            external_state=external_state,
            published_at=attrs.get("uploadedDate"),
            notes_zh=notes_zh,
            notes_en=notes_en,
        )
        sort_key = (semver_key, build_num)
        if best is None or sort_key > best[0]:
            best = (sort_key, candidate)

    return best[1] if best else None


def should_dispatch_update(
    candidate: ApprovedTestFlightBuild,
    live_manifest: dict[str, Any] | None,
    *,
    force: bool = False,
    url: str = DEFAULT_TESTFLIGHT_URL,
) -> tuple[bool, str]:
    """Return (should_dispatch, reason) comparing an approved build against the live manifest."""
    if force:
        return True, "forced by caller"
    if not isinstance(live_manifest, dict):
        return True, "no live manifest available"
    live_ios = live_manifest.get("ios")
    if not isinstance(live_ios, dict):
        return True, "live manifest has no ios section"

    live_version = normalize_semver(live_ios.get("latestVersion"))
    live_semver = parse_semver(live_version)
    live_build = parse_positive_int(live_ios.get("latestBuild"))
    cand_semver = parse_semver(candidate.version)
    if live_semver is None or live_build is None or cand_semver is None:
        return True, "live manifest version/build could not be parsed"

    cand_key = (cand_semver, candidate.build)
    live_key = (live_semver, live_build)
    if cand_key < live_key:
        return False, f"live manifest ({live_version} build {live_build}) is already newer than {candidate.version} build {candidate.build}"
    if cand_key > live_key:
        return True, f"newer approved TestFlight build {candidate.version} ({candidate.build}) > {live_version} ({live_build})"

    # Same version + build: only sync if metadata (notes or URL) meaningfully changed.
    live_notes = live_ios.get("notes") if isinstance(live_ios.get("notes"), dict) else {}
    live_zh = _clean_notes(live_notes.get("zh-Hans"))
    live_en = _clean_notes(live_notes.get("en"))
    if (candidate.notes_zh and candidate.notes_zh != live_zh) or (candidate.notes_en and candidate.notes_en != live_en):
        return True, f"localized release notes updated for {candidate.version} ({candidate.build})"
    if live_ios.get("url") != url:
        return True, f"update URL changed for {candidate.version} ({candidate.build})"
    return False, f"live manifest already up to date at {candidate.version} ({candidate.build})"


def build_dispatch_payload(
    candidate: ApprovedTestFlightBuild,
    *,
    url: str = DEFAULT_TESTFLIGHT_URL,
    channel: str = "testflight",
    allow_downgrade: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "latestVersion": candidate.version,
        "latestBuild": candidate.build,
        "channel": channel,
        "url": url,
    }
    if candidate.notes_zh:
        payload["notesZh"] = candidate.notes_zh
    if candidate.notes_en:
        payload["notesEn"] = candidate.notes_en
    if candidate.published_at:
        payload["publishedAt"] = candidate.published_at
    if allow_downgrade:
        payload["allowDowngrade"] = True
    return payload


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def make_asc_jwt(*, p8_base64: str, key_id: str, issuer_id: str) -> str:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, utils

    private_key = serialization.load_pem_private_key(base64.b64decode(p8_base64), password=None)
    now = int(time.time())
    header = _b64u(json.dumps({"alg": "ES256", "kid": key_id, "typ": "JWT"}).encode("utf-8"))
    claims = _b64u(
        json.dumps({"iss": issuer_id, "iat": now, "exp": now + 600, "aud": "appstoreconnect-v1"}).encode("utf-8")
    )
    signature = private_key.sign(f"{header}.{claims}".encode("ascii"), ec.ECDSA(hashes.SHA256()))
    r, s = utils.decode_dss_signature(signature)
    return f"{header}.{claims}.{_b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


def fetch_asc_group_builds(*, token: str, app_id: str, beta_group_id: str) -> dict[str, Any]:
    query = urllib.parse.urlencode(
        {
            "filter[app]": app_id,
            "filter[betaGroups]": beta_group_id,
            "filter[expired]": "false",
            "filter[processingState]": "VALID",
            "include": "preReleaseVersion,buildBetaDetail,betaBuildLocalizations",
            "sort": "-uploadedDate",
            "limit": "50",
        }
    )
    req = urllib.request.Request(
        f"https://api.appstoreconnect.apple.com/v1/builds?{query}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_live_manifest(manifest_url: str) -> dict[str, Any] | None:
    req = urllib.request.Request(
        manifest_url,
        headers={"Accept": "application/json", "User-Agent": "MoMoAgent-TestFlightSync/1.0"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        print(f"Warning: failed to read live manifest ({exc.code}); will proceed with dispatch check.", file=sys.stderr)
        return None
    except Exception as exc:  # noqa: BLE001
        print(f"Warning: could not fetch live manifest ({exc}); will proceed with dispatch check.", file=sys.stderr)
        return None


def dispatch_to_website(*, web_sync_token: str, web_repo: str, payload: dict[str, Any]) -> None:
    body = json.dumps({"event_type": DISPATCH_EVENT_TYPE, "client_payload": payload}).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.github.com/repos/{web_repo}/dispatches",
        data=body,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {web_sync_token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "MoMoAgent-TestFlightSync/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        if resp.status not in (200, 201, 204):
            raise RuntimeError(f"Unexpected GitHub dispatch status: {resp.status}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-id", default=os.environ.get("ASC_APP_ID", APP_ID))
    parser.add_argument("--beta-group-id", default=os.environ.get("ASC_BETA_GROUP_ID", BETA_GROUP_ID))
    parser.add_argument("--manifest-url", default=os.environ.get("MANIFEST_URL", DEFAULT_MANIFEST_URL))
    parser.add_argument("--testflight-url", default=os.environ.get("TESTFLIGHT_URL", DEFAULT_TESTFLIGHT_URL))
    parser.add_argument("--web-repo", default=os.environ.get("WEB_REPO", WEB_REPO))
    parser.add_argument("--force", action="store_true", help="Dispatch even if live manifest matches")
    parser.add_argument("--dry-run", action="store_true", help="Print decision without dispatching")
    args = parser.parse_args(argv)

    p8 = os.environ.get("ASC_API_KEY_P8_BASE64", "").strip()
    key_id = os.environ.get("ASC_KEY_ID", "").strip()
    issuer_id = os.environ.get("ASC_ISSUER_ID", "").strip()
    web_sync_token = os.environ.get("WEB_SYNC_TOKEN", "").strip()

    if not (p8 and key_id and issuer_id):
        print("Skipping TestFlight version sync: ASC_API_KEY_P8_BASE64 / ASC_KEY_ID / ASC_ISSUER_ID not configured.")
        return 0

    token = make_asc_jwt(p8_base64=p8, key_id=key_id, issuer_id=issuer_id)
    asc_payload = fetch_asc_group_builds(token=token, app_id=args.app_id, beta_group_id=args.beta_group_id)
    candidate = select_latest_approved_build(asc_payload)
    if candidate is None:
        print("No approved non-expired build found in public TestFlight beta group; nothing to sync.")
        return 0

    print(
        f"Latest approved TestFlight build: v{candidate.version} (build {candidate.build}, state={candidate.external_state})"
    )

    live_manifest = fetch_live_manifest(args.manifest_url)
    should_sync, reason = should_dispatch_update(
        candidate,
        live_manifest,
        force=args.force,
        url=args.testflight_url,
    )
    print(f"Sync decision: dispatch={should_sync} ({reason})")
    if not should_sync:
        return 0

    dispatch_payload = build_dispatch_payload(
        candidate,
        url=args.testflight_url,
        allow_downgrade=args.force,
    )
    if args.dry_run:
        print("Dry run payload:")
        print(json.dumps(dispatch_payload, ensure_ascii=False, indent=2))
        return 0

    if not web_sync_token:
        print("Skipping dispatch: WEB_SYNC_TOKEN is not configured.", file=sys.stderr)
        return 0

    dispatch_to_website(web_sync_token=web_sync_token, web_repo=args.web_repo, payload=dispatch_payload)
    print(f"Dispatched {DISPATCH_EVENT_TYPE} for iOS v{candidate.version} ({candidate.build}) to {args.web_repo}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
