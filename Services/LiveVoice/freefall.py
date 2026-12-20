"""Freefall 67d37571: command names, element tables and Live AX resolver.
MIT, Copyright (c) 2026 Freefall contributors. See Vendor/OpenDive/THIRD_PARTY_NOTICES.md.
"""
from __future__ import annotations

import json
import re
import time
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

def quote(text: str) -> str:
    """Double-quoted, with the escapes `_unquote` (and the Swift parser) read."""
    s = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
    return f'"{s}"'


NAME_KEYS = ("title", "label", "placeholder", "help", "id")


def element_name(el: dict) -> str:
    """The element's visible name: title, label, placeholder, help (tooltip),
    then id."""
    for k in NAME_KEYS:
        v = el.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def element_role(el: dict) -> str:
    """AXButton -> button, AXTextField -> textfield."""
    r = str(el.get("role") or "")
    return (r[2:] if r.startswith("AX") else r).lower() or "element"


MAX_ELEMENTS = 150  # what the prompt may carry; the client sends at most this many
MAX_WIRE_ELEMENTS = 300  # a table longer than this is refused outright
MAX_TEXT = 200
PROMPT_VALUE_CHARS = 60
# help: the AX help text (tooltip); ancestor: the nearest named ancestor of an
# element without a name of its own; dialog: the title and text of the dialog,
# sheet or alert around it. The safety gate reads all three.
TEXT_KEYS = ("title", "label", "placeholder", "id", "value", "help", "ancestor", "dialog")
# layer: the open menu, popover, sheet or dialog an element sits in. The
# client lists those elements first; the prompt marks them, so the model
# targets what is on top instead of a control behind it with the same name.
LAYERS = ("menu", "popover", "sheet", "dialog")
ACTIONABLE = {
    "AXButton",
    "AXCheckBox",
    "AXRadioButton",
    "AXMenuItem",
    "AXMenuButton",
    "AXPopUpButton",
    "AXLink",
    "AXDisclosureTriangle",
    "AXTab",
    "AXTextField",
    "AXTextArea",
    "AXSearchField",
    "AXComboBox",
    "AXCell",
    "AXRow",
    "AXSlider",
    "AXIncrementor",
    "AXColorWell",
}


def _printable_chars(text: str) -> Iterator[str]:
    for ch in text:
        if ch.isprintable():
            yield ch
        elif unicodedata.category(ch) != "Cf":
            yield " "


def _clean_text(v: Any) -> str | None:
    """One line of printable text, capped; None when empty or not a string.
    Format characters (zero-width space and joiners, soft hyphen, direction
    marks) are dropped rather than spaced, so "Se\u200bnd" reads as Send for
    the safety gate instead of "Se nd"."""
    if not isinstance(v, str):
        return None
    # Format characters are never printable. A printable label still needs
    # its spaces collapsed before applying the length cap.
    if not v.isprintable():
        v = "".join(_printable_chars(v))
    return " ".join(v.split())[:MAX_TEXT] or None


def _int(v: Any) -> int | None:
    return v if type(v) is int and -(2**31) <= v < 2**31 else None


@dataclass
class ElementTable:
    table: str  # the client's id for this table; element commands carry it back
    frame_seq: int
    width: int  # the frame size the rects are in
    height: int
    elements: dict[int, dict]
    truncated: bool = False
    fields_complete: bool = False
    t: float = field(default_factory=time.monotonic)

    def get(self, n: int) -> dict | None:
        return self.elements.get(n)

    def __len__(self) -> int:
        return len(self.elements)

    def fits(self, width: int, height: int) -> bool:
        return (self.width, self.height) == (width, height)

    def lines(self, space: str = "pixels", limit: int = MAX_ELEMENTS) -> list[str]:
        """Compact prompt lines: `#2 button "Search" @734,144`.

        The point is the element's centre in the coordinate space the model
        writes (pixels or the 0-1000 grid), so it can match ids to the image.
        """
        out = []
        for n, el in list(self.elements.items())[:limit]:
            cx, cy = el["x"] + el["w"] // 2, el["y"] + el["h"] // 2
            if space == "norm1000":
                cx, cy = round(cx * 1000 / max(1, self.width)), round(cy * 1000 / max(1, self.height))
            name = element_name(el)
            line = f"#{n} {element_role(el)}"
            if name:
                line += " " + quote(name[:PROMPT_VALUE_CHARS])
            value = el.get("value")
            if value and value != name:
                line += " = " + quote(value[:PROMPT_VALUE_CHARS])
            if el.get("enabled") is False:
                line += " (disabled)"
            if el.get("layer"):
                line += f" (in open {el['layer']})"
            out.append(f"{line} @{cx},{cy}")
        return out

    def state_text(self, limit: int = 40) -> str:
        """Names and values for a decision question ("App state ...")."""
        parts = []
        for el in list(self.elements.values())[:limit]:
            name, value = element_name(el), el.get("value")
            if not (name or value):
                continue
            s = f"{element_role(el)} {quote(name[:40])}" if name else element_role(el)
            if value and value != name:
                s += f" = {quote(value[:PROMPT_VALUE_CHARS])}"
            parts.append(s)
        return "; ".join(parts)


def parse_table(data: dict) -> ElementTable:
    """Validate an `ax.elements` payload. Raises ValueError when malformed.

    Keeps elements whose centre lies inside the frame and caps the table at
    MAX_ELEMENTS in the client's order (actionable and enabled first).
    """
    table, seq, frame, els = data.get("table"), data.get("frame_seq"), data.get("frame"), data.get("elements")
    if not (isinstance(table, str) and 0 < len(table) <= 64 and table.isprintable()):
        raise ValueError("invalid element table id")
    if _int(seq) is None or seq < 0:
        raise ValueError("invalid element table frame_seq")
    if not (isinstance(frame, list) and len(frame) == 2 and all(_int(v) is not None and v > 0 for v in frame)):
        raise ValueError("invalid element table frame size")
    if not isinstance(els, list) or len(els) > MAX_WIRE_ELEMENTS:
        raise ValueError("invalid or oversized element list")
    w, h = frame
    out: dict[int, dict] = {}
    seen: set[int] = set()
    for e in els:
        if not isinstance(e, dict):
            raise ValueError("invalid element")
        n, role = _int(e.get("n")), _clean_text(e.get("role"))
        box = [_int(e.get(k)) for k in ("x", "y", "w", "h")]
        if n is None or not 1 <= n <= MAX_ELEMENTS or role is None or None in box or n in seen:
            raise ValueError("invalid element")
        seen.add(n)
        x, y, ew, eh = box
        if ew <= 0 or eh <= 0 or not (0 <= x + ew // 2 < w and 0 <= y + eh // 2 < h):
            continue  # not on the frame: the model cannot see it, so it does not get it
        if role not in ACTIONABLE or role == "AXSecureTextField":
            continue
        el: dict[str, Any] = {"role": role[:64], "x": x, "y": y, "w": ew, "h": eh}
        for k in TEXT_KEYS:
            if k in ("value", "dialog"):
                continue
            v = _clean_text(e.get(k))
            if v:
                el[k] = v
        if e.get("enabled") is False:
            el["enabled"] = False
        if e.get("layer") in LAYERS:
            el["layer"] = e["layer"]
        out[n] = el
        if len(out) >= MAX_ELEMENTS:
            break
    capped = len(out) >= MAX_ELEMENTS and len(els) > len(out)
    truncated = data.get("truncated", False) is not False or capped
    # Legacy hosts have only one completeness bit. Never infer uniqueness
    # from a filtered payload, an open layer or a truthy non-boolean.
    fields_complete = (data.get("fields_complete", not truncated) is True
                       and len(out) == len(els) and not any(el.get("layer") for el in out.values()))
    return ElementTable(table, seq, w, h, out, truncated=truncated, fields_complete=fields_complete)


TEXT_ROLES = {"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"}
BUTTON_ROLES = {
    "AXButton",
    "AXMenuButton",
    "AXPopUpButton",
    "AXLink",
    "AXDisclosureTriangle",
    "AXCheckBox",
    "AXRadioButton",
    "AXTab",
    "AXMenuItem",
}
ROLE_WORDS: dict[str, set[str]] = {
    "搜索框": {"AXSearchField"},
    "输入框": TEXT_ROLES,
    "编辑框": {"AXTextArea"},
    "按钮": BUTTON_ROLES,
    "联系人": {"AXRow", "AXCell"},
    "结果": {"AXRow", "AXCell"},
    "链接": {"AXLink"},
    "标签页": {"AXTab", "AXRadioButton"},
    "field": TEXT_ROLES,
    "box": TEXT_ROLES,
    "input": TEXT_ROLES,
    "textbox": TEXT_ROLES,
    "searchbox": TEXT_ROLES,
    "bar": TEXT_ROLES,
    "button": BUTTON_ROLES,
    "link": {"AXLink"},
    "checkbox": {"AXCheckBox"},
    "tab": {"AXTab", "AXRadioButton"},
    "menu": {"AXMenuItem", "AXMenuButton", "AXPopUpButton", "AXMenuBarItem"},
}
ORDINALS = {
    "first": 1,
    "1st": 1,
    "second": 2,
    "2nd": 2,
    "third": 3,
    "3rd": 3,
    "fourth": 4,
    "4th": 4,
    "fifth": 5,
    "5th": 5,
    "sixth": 6,
    "6th": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
    "tenth": 10,
    "last": -1,
}
STOP = {
    "the",
    "a",
    "an",
    "on",
    "in",
    "of",
    "to",
    "at",
    "for",
    "please",
    "that",
    "this",
    "it",
    "one",
    "item",
    "element",
    "named",
    "called",
    "labeled",
    "with",
    "list",
    "page",
    "screen",
    "window",
    "click",
    "open",
    "press",
    "tap",
}
INTERACTIVE = (
    TEXT_ROLES | BUTTON_ROLES | {"AXCell", "AXRow", "AXMenuBarItem", "AXDisclosureTriangle", "AXImage", "AXStaticText"}
)


def words(text: str) -> list[str]:
    out = []
    for word in re.findall(r"[a-z0-9]+|[一-鿿]+", unicodedata.normalize("NFKC", text).casefold()):
        out.append(word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word)
    return out


def candidate_text(c: dict) -> str:
    return " ".join(str(c.get(k) or "") for k in ("title", "label", "placeholder", "id", "value"))


def describe(c: dict) -> str:
    name = next((c[k] for k in ("title", "label", "placeholder", "id") if c.get(k)), "")
    return f"{c.get('role', '')} '{name}'".strip()


def score_candidate(target_words: list[str], roles: set[str] | None, c: dict) -> float:
    cw = set(words(candidate_text(c)))
    if not target_words:
        s = 0.6 if roles else 0.0
    else:
        hit = sum(
            1 for w in target_words if w in cw or any(x.startswith(w) or w.startswith(x) for x in cw if len(x) > 2)
        )
        s = hit / len(target_words)
    role = c.get("role", "")
    if roles:
        s = s + 0.3 if role in roles else s * 0.5
    if role == "AXStaticText":
        s *= 0.8
    elif role not in INTERACTIVE:
        s *= 0.6
    if c.get("w", 1) <= 0 or c.get("h", 1) <= 0:
        s = 0.0
    return min(s, 1.0)


def match_ax(target: str, candidates: list[dict], threshold: float = 0.5) -> tuple[dict, float] | None:
    """Best AX candidate for a description, with ordinals ("second result")."""
    candidates = [c for c in candidates if c.get("enabled") is not False]
    target = unicodedata.normalize("NFKC", target).strip().casefold()
    exact = [c for c in candidates if target and any(
        unicodedata.normalize("NFKC", str(c.get(k) or "")).strip().casefold() == target for k in NAME_KEYS
    )]
    if exact:
        return (exact[0], 1.0) if len(exact) == 1 else None
    ordinal_cn = ORDINAL_CN.fullmatch(target)
    if ordinal_cn:
        index, last, target = ordinal_cn.groups()
        number = -1 if last else int(index) if index.isdigit() else "一二三四五六七八九十".index(index) + 1
    toks = words(target)
    ordinal = next((ORDINALS[t] for t in toks if t in ORDINALS), None)
    if ordinal_cn:
        ordinal = number
    roles: set[str] | None = None
    for t in toks:
        if t in ROLE_WORDS:
            roles = (roles or set()) | ROLE_WORDS[t]
    content = [t for t in toks if t not in STOP and t not in ORDINALS and t not in ROLE_WORDS]
    scored = [(score_candidate(content, roles, c), c) for c in candidates]
    scored = [(s, c) for s, c in scored if s > 0]
    if not scored:
        return None
    best = max(s for s, _ in scored)
    if best < threshold:
        return None
    if ordinal is None:
        if sum(s == best for s, _ in scored) > 1:
            return None
        s, c = max(scored, key=lambda sc: (sc[0], bool(sc[1].get("layer")), -sc[1].get("y", 0)))
        return c, s
    # Ordinals: among good matches, keep the most common role (rows of
    # results rather than the heading that also says "results"), then count
    # in reading order.
    group = [(s, c) for s, c in scored if s >= best - 0.15]
    counts: dict[str, int] = {}
    for _, c in group:
        counts[c.get("role", "")] = counts.get(c.get("role", ""), 0) + 1
    role = max(counts, key=lambda r: (counts[r], r in INTERACTIVE and r != "AXStaticText"))
    group = sorted(
        (c for _, c in group if c.get("role", "") == role), key=lambda c: (round(c.get("y", 0) / 8), c.get("x", 0))
    )
    if not group:
        return None
    i = len(group) - 1 if ordinal == -1 else ordinal - 1
    if i >= len(group):
        return None
    return group[i], best


def current_table(event):
    raw = event.get("ax")
    if not raw:
        return None
    table = parse_table(raw)
    if table.table != event.get("frame") or not table.fits(1000, 1000):
        raise ValueError("Element table does not match current observation")
    return table


def named_field(event, name, choose=None):
    """Use labelled AX fields only. A translated label still needs focus and visual verification."""
    table = current_table(event)
    if not table:
        return None
    def label(value):
        return unicodedata.normalize("NFKC", value).casefold().strip().rstrip(":").strip()
    wanted = label(name)
    if not wanted:
        return None
    overlays = [el for el in table.elements.values() if el.get("layer")]
    def visible(el):
        if el.get("layer"):
            return True
        return not any(o["layer"] in ("sheet", "dialog") or (
            el["x"] < o["x"] + o["w"] and o["x"] < el["x"] + el["w"]
            and el["y"] < o["y"] + o["h"] and o["y"] < el["y"] + el["h"]) for o in overlays)
    candidates = {}
    for n, el in table.elements.items():
        if el["role"] not in TEXT_ROLES or el.get("enabled") is False or not visible(el):
            continue
        labels = {label(el.get(key, "")) for key in ("title", "label", "placeholder")} - {""}
        if labels:
            candidates[n] = labels
    matches = [n for n, labels in candidates.items() if wanted in labels]
    if matches or not candidates or not choose:
        return matches[0] if len(matches) == 1 else None
    n = choose(name, {i: sorted(labels) for i, labels in candidates.items()})
    if type(n) is not int or n not in candidates or any(
            labels & candidates[n] for i, labels in candidates.items() if i != n):
        return None
    return n


def focus_point(table, number):
    """Pick the widest unobstructed horizontal span, still subject to native hit-testing."""
    field = table.get(number)
    y = field["y"] + field["h"] // 2
    left, right = max(0, field["x"]), min(table.width, field["x"] + field["w"])
    obstacles = sorted((el["x"], el["x"] + el["w"]) for n, el in table.elements.items()
                       if n != number and el["y"] <= y < el["y"] + el["h"]
                       and (el["role"] in BUTTON_ROLES or el.get("layer")))
    gaps = []
    for start, end in obstacles:
        if left < start:
            gaps.append((left, min(right, start)))
        left = max(left, end)
        if left >= right:
            break
    if left < right:
        gaps.append((left, right))
    if not gaps:
        raise IncompleteTarget("Field is covered")
    start, end = max(gaps, key=lambda span: span[1] - span[0])
    return f"click {(start + end) // 2},{y}"


def unique_editor(event):
    """A focus candidate, never evidence of the user's intended document."""
    table = current_table(event)
    if not table or not table.fields_complete:
        return None
    editors = [n for n, el in table.elements.items()
               if el["role"] == "AXTextArea" and el.get("enabled") is not False]
    return editors[0] if len(editors) == 1 else None


def bind_action(text, event, element=None):
    """Bind only a final, single command. Never retarget a stale explicit reference."""
    point = re.fullmatch(r"click (\d{1,4}), *(\d{1,4})", text)
    typing = text.startswith("type ") and bool(text[5:].strip()) and text.splitlines() == [text]
    if not (point or typing) and element is None:
        return None
    table = current_table(event)
    if element is not None:
        el = table.get(element) if table and type(element) is int else None
        if not el or el.get("enabled") is False:
            raise ValueError("Invalid control")
    elif not table or (table.truncated and not typing):
        return None
    if typing:
        focused = event["ax"].get("focused")
        field = table.get(focused) if type(focused) is int else None
        if (field and field["role"] in TEXT_ROLES and field.get("enabled") is not False
                and event.get("focus") != "secure" and element in (None, focused)):
            return focused
    if point:
        x, y = map(int, point.groups())
        hits = [n for n, el in table.elements.items()
                if el["x"] <= x < el["x"] + el["w"] and el["y"] <= y < el["y"] + el["h"]]
        if element in hits:
            return element
        # Preserve the exact point of a caret click, row selection or custom canvas action.
        if element is None and len(hits) == 1:
            el = table.get(hits[0])
            if el["role"] in BUTTON_ROLES and el.get("enabled") is not False:
                return hits[0]
            composer = (event.get("targets") or {}).get("composer") or {}
            if (el["role"] == "AXTextArea" and el.get("enabled") is not False
                    and composer.get("empty") == "true" and composer.get("point") == f"{x},{y}"):
                return hits[0]
    if element is not None:
        raise ValueError("Command does not match control")
    return None


def search_field(event):
    """Resolve only an unambiguous, enabled search box with complete field coverage."""
    table = current_table(event)
    if not table or not table.fields_complete:
        return None
    fields = [n for n, el in table.elements.items() if el.get("enabled") is not False and
              (el["role"] == "AXSearchField" or
               (el["role"] == "AXTextField" and el.get("placeholder", "").casefold() in ("搜索", "search", "查找")))]
    # WeCom exposes its sidebar search box as a single unnamed AXTextField.
    # Only use it when the native composer and the field establish the chat layout.
    composer = (event.get("targets") or {}).get("composer")
    if not fields and composer and re.search(r"^Frontmost app: (?:企业微信|WeCom|WeWork)\.$", event["context"], re.M | re.I):
        x, y = map(int, composer["point"].split(","))
        fields = [n for n, el in table.elements.items()
                  if el["role"] == "AXTextField" and el.get("enabled") is not False and not element_name(el)
                  and not el.get("layer") and el["x"] + el["w"] < x and el["y"] + el["h"] < y
                  and el["w"] >= 3 * el["h"]]
    return fields[0] if len(fields) == 1 else None


REFERENCE = re.compile(r'(click|press|focus|type)\s+(?:#([1-9]\d*)|@"([^"\n]{1,100})")(?:\s+(.+))?', re.I)
ORDINAL_CN = re.compile(r"(?:第([一二三四五六七八九十]|[1-9][0-9]?)|(最后)一?)个?(.+)")


class IncompleteTarget(ValueError):
    """A named target might be visible once the accessibility tree settles."""


def resolve(line, event, choose, locate=None):
    """Return a single OpenDive line plus a local element binding for preflight."""
    # Qwen sometimes uses the point marker before an element ID. Only
    # reinterpret an isolated numeric reference, never coordinates or a literal.
    line = re.sub(r"^click\s+@(\d{1,4}),\s*(\d{1,4})\Z", r"click \1,\2", line, flags=re.I)
    line = re.sub(r"^(click|press|focus)\s+@([1-9]\d{0,2})\Z", r"\1 #\2", line, flags=re.I)
    annotated = re.fullmatch(r'(click|press|focus)\s+[@#]([1-9]\d{0,2})\s+"([^"\n]{1,60})"', line, re.I)
    if annotated:
        verb, ref, label = annotated.groups()
        table = current_table(event)
        el = table.get(int(ref)) if table else None
        if not el or element_name(el) != label:
            raise IncompleteTarget("Reference label changed")
        line = f"{verb} #{ref}"
    match = REFERENCE.fullmatch(line)
    if not match:
        if any(re.match(r'^(?:click|press|focus|type)\s+(?:#\d|@")', part.strip(), re.I)
               for part in line.splitlines()):
            raise ValueError("Invalid element action")
        return line, None
    table = current_table(event)
    if table is None:
        raise ValueError("No active element table")
    verb, raw_id, target, text = match.groups()
    verb = verb.lower()
    if raw_id:
        n = int(raw_id)
    else:
        # A ranked subset has no reliable ordinal positions. Never let a
        # language-model tie-breaker pick the nth row from only that subset.
        normalized = unicodedata.normalize("NFKC", target).strip().casefold()
        ordinal = ORDINAL_CN.fullmatch(normalized) or any(w in ORDINALS for w in words(normalized))
        field_query = normalized in ROLE_WORDS and ROLE_WORDS[normalized] <= TEXT_ROLES
        if (table.truncated and ordinal) or (field_query and not table.fields_complete):
            if locate and verb == "click" and not text:
                point = locate(target)
                if point:
                    return point, None
            raise IncompleteTarget("Incomplete target coverage")
        candidates = [c for c in table.elements.values() if c.get("enabled") is not False]
        found = match_ax(target, candidates)
        if found:
            n = next(n for n, el in table.elements.items() if el is found[0])
        else:
            exact = [c for c in candidates if element_name(c).casefold() == target.casefold()]
            if len(exact) > 1:
                raise ValueError("Ambiguous control")
            n = choose(target, table)
            if n is None and locate and verb == "click" and not text:
                point = locate(target)
                if point:
                    return point, None
    el = table.get(n)
    if not el or el.get("enabled") is False:
        raise ValueError("Unknown or disabled control")
    if verb in ("type", "focus") and el["role"] not in TEXT_ROLES:
        raise ValueError("Target is not a text field")
    if verb == "type":
        if not text:
            raise ValueError("Missing element text")
        if event["ax"].get("focused") == n:
            if text.startswith('"'):
                text = json.loads(text)
            if not isinstance(text, str) or not text.strip() or any(c in text for c in "\r\n\\"):
                raise ValueError("Expected a single line of text")
            return "type " + text, n
    elif text:
        raise ValueError("Unexpected element arguments")
    # The host checks the element at the exact point again before OpenDive runs.
    return f'click {el["x"] + el["w"] // 2},{el["y"] + el["h"] // 2}', n


def progressed(event):
    """Freefall's small-change check, in MoMo's normalized 1000 x 1000 space."""
    rect = event.get("changed_rect")
    return bool(isinstance(rect, list) and len(rect) == 4 and
                all(type(x) is int and 0 <= x <= 1000 for x in rect) and rect[2] * rect[3] >= 20_000)
