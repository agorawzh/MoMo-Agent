#!/usr/bin/env python3
"""Attach a processed TestFlight build to the public beta group and submit for review.

Idempotently waits for the build matching BUILD to become VALID on App Store Connect,
sets usesNonExemptEncryption=false, populates zh-Hans / en-US What's New notes if empty,
attaches the build to the public external beta group with retry for ASC eventual
consistency (transient 404/5xx right after VALID), submits for TestFlight Beta Review,
and verifies the new build and all previous public beta builds are present in the group.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

APP_ID = "6845394740"
BETA_GROUP_ID = "1ee8db52-a5c8-4c8c-917e-dd889bb01971"
RETRYABLE_ATTACH_STATUSES = frozenset({404, 429, 500, 502, 503, 504})
DEFAULT_ATTACH_BACKOFFS = (10, 15, 20, 30, 30, 45, 60)


def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def make_asc_client(p8_b64: str, key_id: str, issuer_id: str):
    key = serialization.load_pem_private_key(base64.b64decode(p8_b64), password=None)

    def make_jwt() -> str:
        now = int(time.time())
        hdr = b64u(json.dumps({"alg": "ES256", "kid": key_id, "typ": "JWT"}).encode())
        pay = b64u(
            json.dumps(
                {"iss": issuer_id, "iat": now, "exp": now + 600, "aud": "appstoreconnect-v1"}
            ).encode()
        )
        sig = key.sign(f"{hdr}.{pay}".encode(), ec.ECDSA(hashes.SHA256()))
        r, s = utils.decode_dss_signature(sig)
        return f"{hdr}.{pay}.{b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"

    def api(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": f"Bearer {make_jwt()}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"https://api.appstoreconnect.apple.com{path}",
            data=data,
            headers=headers,
            method=method,
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}

    return api


def collect_whats_new(version: str, build: str) -> dict[str, str]:
    highlights: list[str] = []
    try:
        out = subprocess.check_output(
            ["git", "log", "--no-merges", "-n", "12", "--pretty=%s"],
            text=True,
            timeout=10,
        )
        for line in out.splitlines():
            msg = line.strip()
            if not msg or re.search(r"bump version|chore\(release\)", msg, re.I):
                continue
            highlights.append(msg)
            if len(highlights) >= 5:
                break
    except Exception:
        pass

    if highlights:
        bullets = "\n".join(f"• {item}" for item in highlights)
        en_bullets = "\n".join(f"- {item}" for item in highlights)
    else:
        bullets = "• 性能与稳定性优化，改善 iPhone、Apple Watch 与 Mac 协同体验"
        en_bullets = "- Stability and performance improvements across iPhone, Apple Watch, and Mac sync."

    zh = (
        f"MoMo Agent v{version}（Build {build}）测试更新：\n"
        f"{bullets}\n"
        "• 欢迎通过 TestFlight 截屏或邮件反馈问题"
    )[:3800]
    en = (
        f"MoMo Agent v{version} (Build {build}):\n"
        f"{en_bullets}\n"
        "- Send feedback with a screenshot in TestFlight or by email."
    )[:3800]
    return {"zh-Hans": zh, "en-US": en}


def attach_build(
    api: Callable[[str, str, dict[str, Any] | None], dict[str, Any]],
    version: str,
    build: str,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    whats_new_fn: Callable[[str, str], dict[str, str]] = collect_whats_new,
    max_poll_attempts: int = 40,
    attach_backoffs: tuple[int, ...] = DEFAULT_ATTACH_BACKOFFS,
) -> int:
    build_obj = None
    for attempt in range(max_poll_attempts):
        res = api(
            "GET",
            f"/v1/builds?filter[app]={APP_ID}&filter[version]={build}&include=buildBetaDetail,preReleaseVersion&limit=5",
            None,
        )
        items = res.get("data", [])
        if items:
            build_obj = items[0]
            state = build_obj["attributes"].get("processingState")
            included = res.get("included", [])
            included_summary = [
                {"type": inc.get("type"), "id": inc.get("id"), "attributes": inc.get("attributes")}
                for inc in included
            ]
            print(
                f"[attempt {attempt + 1}] build {build} count={len(items)} id={build_obj['id']} "
                f"state={state} expired={build_obj['attributes'].get('expired')} "
                f"attrs={json.dumps(build_obj['attributes'], sort_keys=True)}",
                flush=True,
            )
            if included_summary:
                print(
                    f"[attempt {attempt + 1}] included={json.dumps(included_summary, sort_keys=True)}",
                    flush=True,
                )
            if state == "VALID":
                break
            if state in ("FAILED", "INVALID"):
                raise SystemExit(f"Build {build} entered state {state}")
        else:
            print(f"[attempt {attempt + 1}] waiting for build {build} to appear...", flush=True)
        if attempt + 1 < max_poll_attempts:
            sleep_fn(15)

    if not build_obj or build_obj["attributes"].get("processingState") != "VALID":
        print("Build is still processing on App Store Connect; finish beta group attachment once VALID.")
        return 0

    build_id = build_obj["id"]
    if build_obj["attributes"].get("usesNonExemptEncryption") is not False:
        api(
            "PATCH",
            f"/v1/builds/{build_id}",
            {
                "data": {
                    "type": "builds",
                    "id": build_id,
                    "attributes": {"usesNonExemptEncryption": False},
                }
            },
        )
        print("Set usesNonExemptEncryption=false", flush=True)

    # Populate zh-Hans and en-US TestFlight What's New before submitting for Beta Review.
    try:
        existing_locs = api("GET", f"/v1/builds/{build_id}/betaBuildLocalizations", None).get("data", [])
        by_locale = {loc["attributes"].get("locale"): loc for loc in existing_locs}
        for locale, notes in whats_new_fn(version, build).items():
            current = by_locale.get(locale)
            if current:
                if not (current.get("attributes", {}).get("whatsNew") or "").strip():
                    api(
                        "PATCH",
                        f"/v1/betaBuildLocalizations/{current['id']}",
                        {
                            "data": {
                                "type": "betaBuildLocalizations",
                                "id": current["id"],
                                "attributes": {"whatsNew": notes},
                            }
                        },
                    )
                    print(f"Updated betaBuildLocalization ({locale}) for build {build}", flush=True)
            else:
                api(
                    "POST",
                    "/v1/betaBuildLocalizations",
                    {
                        "data": {
                            "type": "betaBuildLocalizations",
                            "attributes": {"locale": locale, "whatsNew": notes},
                            "relationships": {"build": {"data": {"type": "builds", "id": build_id}}},
                        }
                    },
                )
                print(f"Created betaBuildLocalization ({locale}) for build {build}", flush=True)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        exc.close()
        print(f"Beta localization update status {exc.code}: {detail}", flush=True)

    # Inspect target beta group and existing builds for diagnostics.
    try:
        group_info = api("GET", f"/v1/betaGroups/{BETA_GROUP_ID}", None).get("data", {})
        print(f"Beta group attrs: {json.dumps(group_info.get('attributes', {}), sort_keys=True)}", flush=True)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        exc.close()
        print(f"Beta group lookup status {exc.code}: {detail}", flush=True)

    # Add only the new build. Earlier builds must remain available during review.
    def group_builds() -> dict[str, str]:
        path = f"/v1/betaGroups/{BETA_GROUP_ID}/builds?limit=20"
        builds: dict[str, str] = {}
        while path:
            page = api("GET", path, None)
            builds.update({b["id"]: b["attributes"]["version"] for b in page["data"]})
            path = (page.get("links", {}).get("next") or "").removeprefix(
                "https://api.appstoreconnect.apple.com"
            )
        print(f"Public beta group builds: {sorted(builds.values())}", flush=True)
        return builds

    previous = group_builds()
    if previous:
        try:
            details = api(
                "GET",
                f"/v1/buildBetaDetails?filter[build]={','.join(previous.keys())}&limit=50",
                None,
            ).get("data", [])
            summary = {
                previous.get(d["id"], d["id"]): d.get("attributes", {}).get("externalBuildState")
                for d in details
            }
            print(f"Existing group externalBuildStates: {json.dumps(summary, sort_keys=True)}", flush=True)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")
            exc.close()
            print(f"Existing group detail status {exc.code}: {detail}", flush=True)

    if build_id in previous:
        print(f"Build {build} ({build_id}) is already in public beta group", flush=True)
    else:
        attached = False
        attach_endpoints = [
            (
                "builds->betaGroups",
                f"/v1/builds/{build_id}/relationships/betaGroups",
                {"data": [{"type": "betaGroups", "id": BETA_GROUP_ID}]},
            ),
            (
                "betaGroups->builds",
                f"/v1/betaGroups/{BETA_GROUP_ID}/relationships/builds",
                {"data": [{"type": "builds", "id": build_id}]},
            ),
        ]
        max_attach_attempts = len(attach_backoffs) + 1
        for attach_attempt in range(1, max_attach_attempts + 1):
            retryable = False
            for label, endpoint, payload in attach_endpoints:
                try:
                    api("POST", endpoint, payload)
                    print(
                        f"Attached build {build} ({build_id}) to public beta group via {label} (attempt {attach_attempt})",
                        flush=True,
                    )
                    attached = True
                    break
                except urllib.error.HTTPError as exc:
                    detail = exc.read().decode(errors="replace")
                    exc.close()
                    print(
                        f"Beta group attach via {label} attempt {attach_attempt} status {exc.code}: {detail}",
                        flush=True,
                    )
                    if exc.code in RETRYABLE_ATTACH_STATUSES:
                        retryable = True
            if attached:
                break
            if retryable and attach_attempt < max_attach_attempts:
                sleep_fn(attach_backoffs[attach_attempt - 1])
                continue
            break

    try:
        api(
            "POST",
            "/v1/betaAppReviewSubmissions",
            {
                "data": {
                    "type": "betaAppReviewSubmissions",
                    "relationships": {"build": {"data": {"type": "builds", "id": build_id}}},
                }
            },
        )
        print(f"Submitted build {build} for TestFlight Beta Review", flush=True)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        exc.close()
        print(f"Beta review submit status {exc.code}: {detail}", flush=True)

    current: dict[str, str] = {}
    for verify_attempt in range(1, 4):
        current = group_builds()
        if build_id in current:
            break
        if verify_attempt < 3:
            sleep_fn(5)

    if missing := previous.keys() - current.keys():
        raise SystemExit(f"Missing previous beta builds: {[previous[k] for k in missing]}")
    if build_id not in current:
        raise SystemExit(f"New build {build} not found in public beta group")
    print(f"Verified build {build} and all {len(previous)} previous public beta builds", flush=True)
    return 0


def main() -> int:
    version = os.environ["VERSION"]
    build = os.environ["BUILD"]
    api = make_asc_client(
        os.environ["ASC_P8"],
        os.environ["ASC_KEY_ID"],
        os.environ["ASC_ISSUER_ID"],
    )
    return attach_build(api, version, build)


if __name__ == "__main__":
    raise SystemExit(main())
