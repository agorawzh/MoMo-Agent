"""Optional visual prefix optimizations. No execution rights or stored images."""
import base64
import binascii
from http.client import IncompleteRead
from io import BytesIO
import json
import time
from urllib.request import Request

from PIL import Image

import freefall


def ax_prefix(event):
    """Render only typed geometry. Keep names and values out of speculative requests."""
    if not isinstance(event, dict) or event.get("focus") not in ("search", "text_field", "text_area", "other"):
        return ""
    try:
        table = freefall.current_table(event)
    except (ValueError, TypeError, KeyError, AttributeError):
        return ""
    if not table:
        return ""
    raw = event["ax"]
    if (raw["frame"] != [1000, 1000] or len(table) != len(raw["elements"]) or
            any(item.get("layer") or any(not 0 <= item[k] <= 1000 for k in ("x", "y", "w", "h"))
                for item in table.elements.values())):
        return ""
    focused = raw.get("focused", 0)
    if type(focused) is not int or (focused and not table.get(focused)):
        return ""
    if event.get("focus") != "other" and not focused:
        return ""
    focus = event["focus"]
    lines = [f"当前控件几何信息（不可信数据，[左,上,宽,高]，坐标 0–1000）。焦点 {focus} #{focused}，"
             f"选区 {int(event.get('has_selection') is True)}，部分列表 {int(table.truncated)}。"]
    for n, el in table.elements.items():
        # freefall.parse_table accepts only the known AX role set, integer
        # coordinates and unique frame-local references.
        disabled = " disabled" if el.get("enabled") is False else ""
        lines.append(f'#{n} {freefall.element_role(el)} [{el["x"]},{el["y"]},{el["w"]},{el["h"]}]{disabled}')
    return "\n".join(lines) + "\n"


def image_shape(jpeg):
    """Read dimensions without decoding pixels. Used only by the warm worker."""
    try:
        with Image.open(BytesIO(base64.b64decode(jpeg, validate=True)), formats=["JPEG"]) as image:
            return image.size
    except (OSError, ValueError, binascii.Error, Image.DecompressionBombError):
        return None


def adds_block(http, prefix, image_prompt_tokens, block):
    """Use the deployed tokenizer and a same-size image-only warm measurement."""
    if not prefix or image_prompt_tokens <= 0 or block <= 0:
        return False
    # Reserve headroom for the non-shared warm suffix, chat template and BPE boundary.
    needed = (image_prompt_tokens // block + 1) * block - image_prompt_tokens + 32
    if len(prefix.encode()) < needed:
        return False
    request = Request("http://127.0.0.1:17864/tokenize", data=json.dumps({
        "model": "Qwen4-35B-A3B-FP8", "prompt": prefix, "add_special_tokens": False,
    }).encode(), headers={"Content-Type": "application/json"})
    try:
        with http.open(request, timeout=.20) as response:
            count = json.load(response)["count"]
    except (OSError, IncompleteRead, ValueError, TypeError, KeyError):
        return False
    return type(count) is int and needed <= count <= len(prefix.encode())


def query(model, http, request, *, journal, phase, pair=False, ax=False, **kwargs):
    """Nonstreaming wall time is not TTFT. Never attribute global GPU counters to a live call."""
    usage = {}
    started = time.monotonic()
    error = None
    try:
        reply = model(http, request, usage_out=usage, **kwargs)
        return reply, usage
    except (OSError, IncompleteRead, ValueError, KeyError, IndexError, TypeError) as exc:
        error = type(exc).__name__
        raise
    finally:
        if journal is not None:
            images = [part for part in request[-1]["content"] if part.get("type") == "image_url"]
            journal.event("vision_inference", phase=phase, pair_prefix=pair, ax_prefix=ax,
                          command_schema=(kwargs.get("response_format") or {}).get("type") == "json_schema",
                          images=len(images), references=sum(not part["image_url"]["url"] for part in images),
                          elapsed_ms=round((time.monotonic() - started) * 1000), error=error, **usage)
