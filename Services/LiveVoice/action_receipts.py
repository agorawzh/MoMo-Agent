"""Associate OpenDive tool calls with the effects of one spoken request.

Reservations are kept on the existing speech scope. Never record raw input
or screen labels in the journal. A fresh frame alone grants no extra action.
"""
from collections import Counter
import hashlib
import re
import uuid

import freefall


class DuplicateEffect(ValueError):
    pass


class UnresolvedWrite(ValueError):
    """The Mac has not established a different destination for this value."""


def write_key(value):
    return hashlib.sha256(value.encode()).digest()


def edit_target(event):
    # Frame IDs and control ordinals change on every observation. Only use a
    # document identity issued by the Mac for this authorization.
    value = event.get("edit_target")
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value):
        return value
    return None


def _identity(line, event, element):
    # Match CommandParser's list prefixes and compact scrolling notation.
    line = re.sub(r"^(?:[-*>] |\d+[.)]\s+)", "", line.strip())
    line = re.sub(r"^scroll(?=[-+\d])", "scroll ", line, flags=re.I)
    line = re.sub(r"^(\w+):", r"\1 ", line)
    words = line.split(maxsplit=1)
    if not words:
        return None
    verb = words[0].lower()
    args = words[1] if len(words) > 1 else ""
    if verb in ("wait", "sleep", "done", "confirm", "display", "say", "move", "release"):
        return None
    if verb in ("press", "key", "hotkey"):
        verb = "press"
        keys = args.lower().split()
        if not keys or keys[1:] not in ([], ["1"], ["x1"]):
            raise DuplicateEffect("unbounded_key_repeat")
        args = keys[0]
        if args in ("pagedown", "pageup", "pgdown", "pgdn", "pgup"):
            verb = "scroll"
        if args == "enter":
            args = "return"
    if verb == "scroll":
        # Wheel notches, coordinates and page keys are not additional requests.
        return "scroll", ""
    if verb in ("click", "tap", "doubleclick", "rightclick", "middleclick"):
        # A native double click is one gesture. Do not accept extra repetitions
        # hidden in a normal click line.
        if re.search(r"(?:^|\s)x?[23]x?$", re.sub(r"\d+,\s*\d+", "", args), re.I):
            raise DuplicateEffect("unbounded_click_repeat")
        verb = "click"
        table = freefall.current_table(event) if element is not None else None
        control = table.get(element) if table else None
        if control and (name := freefall.element_name(control)):
            args = (control["role"], name, control.get("ancestor"))
        else:
            point = re.search(r"(\d+)\s*,\s*(\d+)", args)
            args = tuple(map(int, point.groups())) if point else "pointer"
    elif verb in ("type", "text"):
        return "type", write_key(args)
    elif verb in ("url", "goto", "navigate"):
        # OpenDive parses all three as .url. Browsers add the root slash.
        verb = "url"
        args = re.sub(r"^(https?://[^/?#]+)/*$", r"\1", args.casefold())
    else:
        args = " ".join(args.casefold().split())
    return verb, hashlib.sha256(str(args).encode()).digest()


def count(turn, family):
    return sum(len(ids) for (kind, _), ids in turn.early_actions.items() if kind == family)


def reserved_navigation(reservations, line):
    """A verified prefix may have completed in a different Pipecat tool call."""
    return _identity(line, {}, None) in reservations


def record_focus(turn, step, event):
    """Classify the effect from the Mac's acknowledgement, never from proposed coordinates."""
    if (turn.effect_limit != 1 or event.get("element_method") != "ax_focus" or event.get("step_id") != step
            or event.get("focus_matched") is not True or event.get("line_outcomes") != ["dispatched"]
            or event.get("focus") not in ("search", "text_field", "text_area")):
        return False
    # A single AX focus is preparation. Retain its fingerprint across steer
    # and poll so a duplicate cannot be dispatched under another frame ID.
    for key, ids in list(turn.early_actions.items()):
        if key[0] == "click" and step in ids:
            ids.remove(step)
            if not ids:
                del turn.early_actions[key]
            turn.early_actions.setdefault(("focus", key[1]), []).append(step)
            return True
    return False


def at_limit(turn):
    return (turn.effect and not turn.until and count(turn, turn.effect) >= turn.effect_limit)


def reserve(turn, request, event):
    """Validate the entire batch before reserving any line of it."""
    claims = Counter()
    text = request["text"]
    if not any(c in text for c in "\r\n"):
        text = text.replace("\\n", "\n")
    for line in text.splitlines():
        if not line.strip():
            continue
        key = _identity(line, event, request.get("element"))
        if key is None:
            continue
        family, _ = key
        if family == "click" and ("focus", key[1]) in turn.early_actions:
            raise DuplicateEffect("effect_consumed")
        if family == "scroll" and turn.until:
            # An open-ended search may make progress across several pages.
            # Never grant a second scroll in one batch or from stale evidence.
            if claims[key] or (key in turn.early_actions and not (
                    event.get("previous") and freefall.progressed(event))):
                raise DuplicateEffect("no_scroll_progress")
        elif family == turn.effect:
            # A focus receipt can allow planning the next *different* action.
            # It never increases the physical click allowance of a counted task.
            used = count(turn, family) + (count(turn, "focus") if family == "click" else 0)
            if used + sum(n for (kind, _), n in claims.items() if kind == family) >= turn.effect_limit:
                raise DuplicateEffect("effect_consumed")
        elif key in turn.early_actions or claims[key]:
            raise DuplicateEffect("effect_consumed")
        claims[key] += 1
    writes = {digest for kind, digest in claims if kind == "type"}
    if writes:
        target = edit_target(event)
        values = set(writes)
        if turn.literal or turn.dictation:
            values.add(write_key(turn.literal or turn.dictation))
        for value in values:
            previous = turn.unresolved_writes.get((turn.revision, value))
            if previous and (not target or None in previous or target in previous):
                raise UnresolvedWrite()
    if not claims:
        return None
    step = str(uuid.uuid4())
    request["step_id"] = step
    if writes:
        turn.write_targets[step] = {(turn.revision, key, target) for key in values}
    for key, amount in claims.items():
        turn.early_actions.setdefault(key, []).extend([step] * amount)
    turn.awaiting_receipt = True
    turn.step_id = step
    turn.dispatched = None
    turn.dispatch_stage = "execution"
    turn.retryable = False
    return step


def release(turn, step):
    """Only for a proven rejection before execution."""
    turn.write_targets.pop(step, None)
    for key, ids in list(turn.early_actions.items()):
        if step in ids:
            ids[:] = [value for value in ids if value != step]
            if not ids:
                del turn.early_actions[key]
    turn.dispatched = False
    turn.dispatch_stage = "preflight"
    turn.retryable = True
