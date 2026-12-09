"""Collect a finished managed call's gateway and iPhone files into one directory on the Mac."""

import argparse
import json
import os
import subprocess
import tempfile
import uuid
from pathlib import Path


def merge_timeline(folder, call):
    events = []
    for origin, log in (("gateway", "gateway.jsonl"), ("iphone", "iphone.jsonl")):
        for line in (folder / origin / log).read_text().splitlines():
            row = json.loads(line)
            if row["call_id"] != call:
                raise ValueError("Call ID mismatch in " + log)
            events.append({**row, "source": origin})
    with (folder / "timeline.jsonl").open("w") as timeline:
        for row in sorted(events, key=lambda event: event["ts_ms"]):
            timeline.write(json.dumps(row, ensure_ascii=False) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("call", type=uuid.UUID, help="Call UUID (also the gateway diagnostics directory name)")
    parser.add_argument("--gateway", required=True, help="SSH host or SSH config alias")
    parser.add_argument("--identity", type=Path)
    parser.add_argument("--device", required=True, help="Paired iPhone device identifier")
    parser.add_argument("--bundle-id", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.gateway.startswith("-") or any(c.isspace() for c in args.gateway):
        parser.error("Invalid SSH host")
    call = str(args.call)
    os.umask(0o077)
    args.output.mkdir(parents=True, exist_ok=True)
    destination = args.output.resolve() / call
    if destination.exists():
        parser.error(f"Already collected at {destination}")
    with tempfile.TemporaryDirectory(dir=args.output) as temp:
        folder = Path(temp) / call
        folder.mkdir()
        source = f"{args.gateway}:/var/lib/momo-voice-callback/diagnostics/{call}"
        identity = ["-i", str(args.identity)] if args.identity else []
        subprocess.run(["scp", "-q", "-r", *identity, source, str(folder / "gateway")], check=True)
        subprocess.run([
            "xcrun", "devicectl", "device", "copy", "from", "--device", args.device,
            "--domain-type", "appDataContainer", "--domain-identifier", args.bundle_id,
            "--source", f"Library/Application Support/MoMoAgent/LiveVoice/diagnostics/{call}",
            "--destination", str(folder / "iphone"), "--timeout", "120", "--quiet",
        ], check=True)
        merge_timeline(folder, call)
        folder.rename(destination)
    print(destination)


if __name__ == "__main__":
    main()
