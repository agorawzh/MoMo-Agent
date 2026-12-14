# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Download and SHA-256 verify the pinned Mac CoreML speech bundle (speech-coreml-v1).

Includes:
  - Silero VAD v6 CoreML (MIT)
  - ReDimNet2+ LMFT B6 CoreML (MIT)
  - MOSS-Transcribe-Diarize 0.9B CoreML (Apache-2.0)

Default destination:
  ~/Library/Application Support/MoMoAgent/Agent/models/speech-coreml-v1
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CATALOG = (
    REPO_ROOT
    / "Packages"
    / "MoMoMacSpeech"
    / "Sources"
    / "MoMoMacSpeech"
    / "Resources"
    / "mac-speech-coreml-v1.json"
)
DEFAULT_OUTPUT_DIR = (
    Path.home()
    / "Library"
    / "Application Support"
    / "MoMoAgent"
    / "Agent"
    / "models"
    / "speech-coreml-v1"
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_catalog(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("files"), list) or not data["files"]:
        raise ValueError(f"Invalid catalog format: {path}")
    seen_paths: set[str] = set()
    seen_assets: set[str] = set()
    for entry in data["files"]:
        rel = str(entry["path"])
        asset = str(entry["asset"])
        size = int(entry["byteCount"])
        digest = str(entry["sha256"])
        if rel.startswith("/") or ".." in Path(rel).parts or rel in seen_paths:
            raise ValueError(f"Unsafe or duplicate catalog path: {rel}")
        if asset.startswith("/") or ".." in Path(asset).parts or asset in seen_assets:
            raise ValueError(f"Unsafe or duplicate catalog asset: {asset}")
        if size <= 0 or len(digest) != 64:
            raise ValueError(f"Invalid size or sha256 for {rel}")
        seen_paths.add(rel)
        seen_assets.add(asset)
    return data


def is_verified(path: Path, expected_size: int, expected_sha256: str) -> bool:
    if not path.is_file():
        return False
    if path.stat().st_size != expected_size:
        return False
    return sha256_file(path) == expected_sha256


def download_asset(url: str, partial: Path, expected_size: int) -> None:
    partial.parent.mkdir(parents=True, exist_ok=True)
    if partial.exists() and partial.stat().st_size > expected_size:
        partial.unlink()
    cmd = [
        "curl",
        "--fail",
        "--location",
        "--show-error",
        "--connect-timeout",
        "30",
        "--retry",
        "3",
        "--retry-all-errors",
        "--continue-at",
        "-",
        "--output",
        str(partial),
        url,
    ]
    subprocess.run(cmd, check=True)


def verify_only(output_dir: Path, catalog: dict) -> int:
    missing_or_bad: list[str] = []
    for entry in catalog["files"]:
        target = output_dir / entry["path"]
        if not is_verified(target, int(entry["byteCount"]), str(entry["sha256"])):
            missing_or_bad.append(entry["path"])
    if missing_or_bad:
        print(
            f"Verification failed ({len(missing_or_bad)}/{len(catalog['files'])} missing or invalid):",
            file=sys.stderr,
        )
        for item in missing_or_bad:
            print(f"  - {item}", file=sys.stderr)
        return 1
    total_mb = sum(int(e["byteCount"]) for e in catalog["files"]) / (1024 * 1024)
    print(f"Verified all {len(catalog['files'])} Mac CoreML speech files ({total_mb:.1f} MiB) in {output_dir}")
    return 0


def resolve_base_urls(catalog: dict, base_url_override: str | None) -> list[str]:
    if base_url_override:
        return [base_url_override.rstrip("/") + "/"]
    catalog_base_url = str(catalog["baseURL"])
    hf_endpoint = os.environ.get("HF_ENDPOINT", "").strip().rstrip("/")
    if hf_endpoint and catalog_base_url.startswith("https://huggingface.co/"):
        return [hf_endpoint + catalog_base_url[len("https://huggingface.co"):]]
    urls: list[str] = []
    for raw in [catalog_base_url] + list(catalog.get("fallbackBaseURLs") or []):
        normalized = str(raw).rstrip("/") + "/"
        if normalized not in urls:
            urls.append(normalized)
    return urls


def prepare(output_dir: Path, catalog: dict, base_url_override: str | None = None) -> None:
    base_urls = resolve_base_urls(catalog, base_url_override)
    output_dir.mkdir(parents=True, exist_ok=True)
    staging_dir = output_dir / ".downloads"
    staging_dir.mkdir(parents=True, exist_ok=True)

    files = catalog["files"]
    total_bytes = sum(int(e["byteCount"]) for e in files)
    done_bytes = 0
    active_idx = 0

    for idx, entry in enumerate(files, start=1):
        rel = str(entry["path"])
        asset = str(entry["asset"])
        size = int(entry["byteCount"])
        expected_sha = str(entry["sha256"])
        target = output_dir / rel

        if is_verified(target, size, expected_sha):
            done_bytes += size
            print(f"[{idx}/{len(files)}] OK (cached) {rel}")
            continue

        partial = staging_dir / f"{asset.replace('/', '__')}.partial"
        last_err: Exception | None = None
        for offset in range(len(base_urls)):
            source_idx = (active_idx + offset) % len(base_urls)
            url = base_urls[source_idx] + asset
            print(f"[{idx}/{len(files)}] Downloading {rel} ({size / (1024 * 1024):.2f} MiB) from {base_urls[source_idx]}...")
            try:
                download_asset(url, partial, size)
                actual_size = partial.stat().st_size if partial.exists() else -1
                if actual_size != size:
                    partial.unlink(missing_ok=True)
                    raise ValueError(f"Size mismatch for {rel}: expected {size}, got {actual_size}")
                actual_sha = sha256_file(partial)
                if actual_sha != expected_sha:
                    partial.unlink(missing_ok=True)
                    raise ValueError(f"SHA-256 mismatch for {rel}: expected {expected_sha}, got {actual_sha}")
                active_idx = source_idx
                last_err = None
                break
            except Exception as exc:
                last_err = exc
                if offset + 1 < len(base_urls):
                    print(f"[{idx}/{len(files)}] Mirror failed ({exc}), trying fallback mirror...", file=sys.stderr)
        if last_err is not None:
            raise last_err

        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(partial), str(target))
        done_bytes += size
        print(f"[{idx}/{len(files)}] Verified {rel} ({done_bytes / (1024 * 1024):.1f}/{total_bytes / (1024 * 1024):.1f} MiB)")

    try:
        if staging_dir.exists() and not any(staging_dir.iterdir()):
            staging_dir.rmdir()
    except OSError:
        pass

    print(f"Mac CoreML speech bundle ready: {output_dir}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Destination directory (default: ~/Library/Application Support/MoMoAgent/Agent/models/speech-coreml-v1)",
    )
    parser.add_argument(
        "--catalog",
        type=Path,
        default=DEFAULT_CATALOG,
        help="Path to pinned mac-speech-coreml-v1.json catalog",
    )
    parser.add_argument(
        "--base-url",
        type=str,
        default=None,
        help="Optional mirror base URL overriding catalog baseURL (or set HF_ENDPOINT=https://hf-mirror.com)",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Verify existing files against pinned SHA-256 without downloading",
    )
    args = parser.parse_args(argv)
    catalog = load_catalog(args.catalog.resolve())
    output_dir = args.output_dir.expanduser().resolve()

    if args.verify_only:
        return verify_only(output_dir, catalog)
    prepare(output_dir, catalog, base_url_override=args.base_url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
