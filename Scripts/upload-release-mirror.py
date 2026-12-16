#!/usr/bin/env python3
"""Upload signed macOS release artifacts (.dmg, .zip, latest.json, README.md) to ModelScope mirror.

Supports authentication via MODELSCOPE_TOKEN env var (CI) or existing local ~/.modelscope/credentials.
Verifies local SHA-256 before upload and verifies anonymous resolve URL accessibility after upload.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import urllib.error
import urllib.request

DEFAULT_REPO_ID = "asdjlkasjdasd/MoMo-Agent-Releases"
DEFAULT_REPO_TYPE = "dataset"
GITHUB_REPO = "Miri-Labs/MoMo-Agent"
MODELSCOPE_HOST = "https://www.modelscope.cn"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def format_mib(num_bytes: int) -> str:
    return f"{num_bytes / 1048576:.1f} MiB"


def mirror_resolve_url(repo_id: str, repo_type: str, path_in_repo: str) -> str:
    prefix = "datasets" if repo_type == "dataset" else "models"
    return f"{MODELSCOPE_HOST}/{prefix}/{repo_id}/resolve/master/{path_in_repo.lstrip('/')}"


def verify_anonymous_download(url: str, *, retries: int = 3) -> tuple[int, int]:
    """Verify anonymous HTTP Range request returns 200/206 without login wall."""
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "MoMo-Agent-Release-Mirror-Check/1.0",
                "Range": "bytes=0-1023",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read(1024)
                if resp.status in (200, 206) and len(data) > 0:
                    return resp.status, len(data)
                last_err = RuntimeError(f"Unexpected status {resp.status} or empty body for {url}")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = exc
        if attempt < retries:
            time.sleep(2 * attempt)
    raise RuntimeError(f"Anonymous mirror verification failed for {url}: {last_err}")


def build_readme(manifest: dict) -> str:
    tag = manifest["tag"]
    dmg = manifest["dmg"]
    zip_info = manifest["zip"]
    return (
        "---\n"
        "license: mit\n"
        "---\n\n"
        "# MoMo Agent macOS 安装包国内镜像（ModelScope Mirror）\n\n"
        "本仓库同步托管 [Miri-Labs/MoMo-Agent](https://github.com/Miri-Labs/MoMo-Agent) "
        "官方已签名并经 Apple 公证的 macOS（Apple Silicon）安装包，供中国大陆网络高速直连下载。\n\n"
        "所有安装包与 GitHub Release 二进制完全一致，请核对下方 SHA-256 校验值或直接通过 "
        "[momoagent.im/download](https://momoagent.im/download/) 下载。\n\n"
        f"## 最新版本：{tag}（{manifest['releaseDate']}）\n\n"
        f"- **DMG 安装包**（{dmg['sizeLabel']}）：[{dmg['filename']}]({dmg['mirrorUrl']})\n"
        f"  - SHA-256: `{dmg['sha256']}`\n"
        f"- **ZIP 自动更新包**（{zip_info['sizeLabel']}）：[{zip_info['filename']}]({zip_info['mirrorUrl']})\n"
        f"  - SHA-256: `{zip_info['sha256']}`\n"
        f"- **GitHub 官方 Release**：{manifest['releasesUrl']}\n"
        f"- **Commit**：`{manifest['commit']}`\n"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Upload MoMo Agent macOS release assets to ModelScope mirror.")
    parser.add_argument("--version", required=True, help="Semantic version, e.g. 0.8.42")
    parser.add_argument("--tag", required=True, help="GitHub Release tag, e.g. v0.8.42")
    parser.add_argument("--dmg", required=True, type=Path, help="Path to signed/notarized .dmg file")
    parser.add_argument("--zip", required=True, type=Path, help="Path to signed/notarized .zip file")
    parser.add_argument("--commit", default="", help="Git commit SHA")
    parser.add_argument("--release-date", default="", help="Release date YYYY-MM-DD")
    parser.add_argument("--expected-dmg-sha", default="", help="Optional expected SHA-256 for .dmg")
    parser.add_argument("--expected-zip-sha", default="", help="Optional expected SHA-256 for .zip")
    parser.add_argument("--repo-id", default=os.environ.get("MODELSCOPE_RELEASE_REPO", DEFAULT_REPO_ID))
    parser.add_argument("--repo-type", default=DEFAULT_REPO_TYPE, choices=("dataset", "model"))
    args = parser.parse_args()

    dmg_path = args.dmg.resolve()
    zip_path = args.zip.resolve()
    for p in (dmg_path, zip_path):
        if not p.is_file():
            raise SystemExit(f"Release artifact not found: {p}")

    dmg_sha = sha256_file(dmg_path)
    zip_sha = sha256_file(zip_path)
    if args.expected_dmg_sha and dmg_sha.lower() != args.expected_dmg_sha.lower():
        raise SystemExit(f"DMG SHA-256 mismatch: got {dmg_sha}, expected {args.expected_dmg_sha}")
    if args.expected_zip_sha and zip_sha.lower() != args.expected_zip_sha.lower():
        raise SystemExit(f"ZIP SHA-256 mismatch: got {zip_sha}, expected {args.expected_zip_sha}")

    dmg_size = dmg_path.stat().st_size
    zip_size = zip_path.stat().st_size
    release_date = args.release_date or time.strftime("%Y-%m-%d", time.gmtime())

    dmg_repo_path = f"{args.tag}/{dmg_path.name}"
    zip_repo_path = f"{args.tag}/{zip_path.name}"
    dmg_mirror_url = mirror_resolve_url(args.repo_id, args.repo_type, dmg_repo_path)
    zip_mirror_url = mirror_resolve_url(args.repo_id, args.repo_type, zip_repo_path)
    gh_base = f"https://github.com/{GITHUB_REPO}/releases/download/{args.tag}"

    manifest = {
        "schemaVersion": 1,
        "version": args.version,
        "tag": args.tag,
        "releaseDate": release_date,
        "commit": args.commit,
        "mirrorRepo": args.repo_id,
        "releasesUrl": f"https://github.com/{GITHUB_REPO}/releases/tag/{args.tag}",
        "dmg": {
            "filename": dmg_path.name,
            "size": dmg_size,
            "sizeLabel": format_mib(dmg_size),
            "sha256": dmg_sha,
            "mirrorUrl": dmg_mirror_url,
            "githubUrl": f"{gh_base}/{dmg_path.name}",
        },
        "zip": {
            "filename": zip_path.name,
            "size": zip_size,
            "sizeLabel": format_mib(zip_size),
            "sha256": zip_sha,
            "mirrorUrl": zip_mirror_url,
            "githubUrl": f"{gh_base}/{zip_path.name}",
        },
    }

    from modelscope.hub.api import HubApi

    api = HubApi()
    token = os.environ.get("MODELSCOPE_TOKEN", "").strip()
    if token:
        api.login(token)

    api.create_repo(
        args.repo_id,
        repo_type=args.repo_type,
        visibility="public",
        chinese_name="MoMo Agent 安装包镜像",
        license="MIT",
        exist_ok=True,
    )

    print(f"Uploading {dmg_path.name} ({format_mib(dmg_size)}) -> {args.repo_id}:{dmg_repo_path}", flush=True)
    api.upload_file(
        path_or_fileobj=str(dmg_path),
        path_in_repo=dmg_repo_path,
        repo_id=args.repo_id,
        repo_type=args.repo_type,
        commit_message=f"Upload {args.tag} {dmg_path.name}",
    )

    print(f"Uploading {zip_path.name} ({format_mib(zip_size)}) -> {args.repo_id}:{zip_repo_path}", flush=True)
    api.upload_file(
        path_or_fileobj=str(zip_path),
        path_in_repo=zip_repo_path,
        repo_id=args.repo_id,
        repo_type=args.repo_type,
        commit_message=f"Upload {args.tag} {zip_path.name}",
    )

    with tempfile.TemporaryDirectory(prefix="momo-mirror-") as tmp:
        tmp_dir = Path(tmp)
        latest_path = tmp_dir / "latest.json"
        readme_path = tmp_dir / "README.md"
        latest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        readme_path.write_text(build_readme(manifest), encoding="utf-8")

        api.upload_file(
            path_or_fileobj=str(latest_path),
            path_in_repo="latest.json",
            repo_id=args.repo_id,
            repo_type=args.repo_type,
            commit_message=f"Update latest.json to {args.tag}",
        )
        api.upload_file(
            path_or_fileobj=str(readme_path),
            path_in_repo="README.md",
            repo_id=args.repo_id,
            repo_type=args.repo_type,
            commit_message=f"Update README.md to {args.tag}",
        )

    latest_url = mirror_resolve_url(args.repo_id, args.repo_type, "latest.json")
    for label, url in (("DMG", dmg_mirror_url), ("ZIP", zip_mirror_url), ("latest.json", latest_url)):
        status, nbytes = verify_anonymous_download(url)
        print(f"Verified anonymous {label}: HTTP {status} ({nbytes}B probe) {url}", flush=True)

    github_output = os.environ.get("GITHUB_OUTPUT", "").strip()
    if github_output:
        with open(github_output, "a", encoding="utf-8") as fh:
            fh.write(f"dmg_mirror_url={dmg_mirror_url}\n")
            fh.write(f"zip_mirror_url={zip_mirror_url}\n")
            fh.write(f"latest_mirror_url={latest_url}\n")

    print(f"Mirror sync complete for {args.tag}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
