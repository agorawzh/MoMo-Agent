"""Publish a foreground voice invitation from the MoMo Mac. Use --event for a custom event JSON."""

import argparse
import json
from pathlib import Path
import uuid
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

MEETING_TEST = {
    "reason": "测试 · 确认会议时间",
    "opening": "我想跟你确认一下明天的会议。阿宁提议改到下午三点，你方便吗？",
    "context": "这是一条测试事件。原定明天上午十点的项目评审会，阿宁提议改到下午三点，地点是青禾会议室，因为上午需要完成设备联调。时间尚未得到用户确认。",
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", required=True, help="HTTPS voice gateway base URL, ending in /momo-voice")
    parser.add_argument("--event", type=Path, help="JSON with reason, opening, context, and optionally id and ttl_seconds")
    parser.add_argument("--config", type=Path, default=Path.home() / "Library/Application Support/MoMoAgent/LiveVoiceBridge/config.json")
    args = parser.parse_args()
    url = urlsplit(args.gateway)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
        parser.error("Supply the HTTPS URL of your configured voice gateway")
    event = json.loads(args.event.read_text()) if args.event else dict(MEETING_TEST)
    event.setdefault("id", str(uuid.uuid4()))
    key = json.loads(args.config.read_text())["macKey"]
    request = Request(args.gateway.rstrip("/") + "/v1/invitations", data=json.dumps(event).encode(),
                      headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    with build_opener(NoRedirect()).open(request, timeout=10) as response:
        print(json.dumps(json.load(response)))


if __name__ == "__main__":
    main()
