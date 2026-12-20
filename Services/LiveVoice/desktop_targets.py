"""Optional operations on application-specific controls reported by the Mac."""

import re

import freefall
from desktop_loop import TaskBlocked


def command(event, task):
    if (event.get("ax")
            and not task.get("search_focus_requested") and "Before finishing" not in event["context"]
            and re.search(r"(?:搜索|查找)\s*联系人", task["goal"])
            and re.search(r"^Frontmost app: (?:企业微信|WeCom|WeWork|微信|WeChat)\.$", event["context"], re.M | re.I)):
        field = freefall.search_field(event)
        if field and field != event["ax"].get("focused"):
            task["search_focus_requested"] = True
            event.pop("upload_uuid", None)
            return f"focus #{field}"
    targets = event.get("targets") or {}
    if task.get("pawn_move") or "board" in targets:
        move = pawn_command(targets, task)
        if move:
            return move
    if task.get("clearing") or targets.get("composer"):
        spoken = task["goal"].split("\n本轮原话：")[-1].strip()
        spoken = re.sub(r"[，。\s]", "", spoken)
        field = r"(?:当前|这个)?(?:聊天|消息)?输入框[里中的]*(?:内容|文字)?"
        if re.fullmatch(rf"(?:请|帮我)*(?:(?:删除|清空|清除){field}|把{field}(?:删掉|删除|清空|清除))", spoken):
            return clear_composer_command(targets.get("composer"), event.get("focus"), task)
    return None


def clear_composer_command(editor, focus, task):
    if not editor:
        raise TaskBlocked("没有确认当前聊天的输入框。")
    if editor["empty"] == "true":
        task["verified"] = True
        return "done 当前输入框已清空。"
    if task.get("clearing"):
        raise TaskBlocked("输入框尚未清空，我先停下了。")
    if editor["focused"] != "true" or focus != "text_area":
        return "click " + editor["point"]
    task["clearing"] = True
    return "press cmd+a\npress delete"


def pawn_command(targets, task):
    """Map an explicit pawn request to hit-tested Chess squares. Never replay a drag."""
    pieces = targets.get("pieces", {})
    if task.get("pawn_move"):
        source, destination, piece = task["pawn_move"]
        if pieces.get(source) == "" and pieces.get(destination) == piece:
            task["verified"] = True
            return f"done 已从 {source} 走到 {destination}。"
        if not task.get("checked_move"):
            task["checked_move"] = True
            return "wait 500"
        raise TaskBlocked("没有核实兵的落点，我先停下了。")
    goal = task["goal"].split("\n本轮原话：")[0]
    if not re.search(r"兵|卒|pawn", goal, re.I) or not re.search(r"前|走|移|进|推", goal):
        return None
    step = re.search(r"(?:前|进|走|移|推)[移动走进了向前，,\s]*([一二两12])(?:个|格|步|[。，！]|$)", goal)
    ordinal = re.search(r"第\s*([一二三四五六七八1-8])\s*(?:个|颗|枚|只|列)?\s*(?:的)?(?:小?兵|卒)", goal)
    square = re.search(r"(?<![a-z])([a-h][2-7])", goal.lower())
    if not step or not (ordinal or square):
        raise TaskBlocked("请说清哪一个兵和步数，比如“最左边第一个兵向前走两格”。")
    side = targets["board"].get("turn")
    if side not in ("white", "black"):
        raise TaskBlocked("还没有确认轮到哪一方走棋。")
    white = side == "white"
    if ("黑兵" in goal and white) or ("白兵" in goal and not white):
        raise TaskBlocked("还没有轮到指定的一方走棋。")
    home, direction = (2, 1) if white else (7, -1)
    points = targets["points"]
    if square:
        source = square[1]
    else:
        digit = ordinal[1]
        index = int(digit) - 1 if digit.isdigit() else "一二三四五六七八".index(digit)
        rank = [file + str(home) for file in "abcdefgh"]
        if not all(cell in points for cell in rank):
            raise TaskBlocked("没看清完整的一排兵，请把棋盘移到屏幕中间。")
        rank.sort(key=lambda cell: int(points[cell].split(",")[0]), reverse="右" in goal)
        source = rank[index]
    piece = pieces.get(source, "")
    if piece.casefold() not in (("白兵", "white pawn") if white else ("黑兵", "black pawn")):
        raise TaskBlocked("指定格没有当前一方的兵，请重新指定。")
    count = 1 if step[1] in ("1", "一") else 2
    if count == 2 and int(source[1]) != home:
        raise TaskBlocked("这枚兵已经离开起始位置，只能向前走一格。")
    for distance in range(1, count + 1):
        destination = source[0] + str(int(source[1]) + direction * distance)
        if pieces.get(destination) != "":
            raise TaskBlocked("前方棋格不可用，请换一步。")
    if source not in points or destination not in points:
        raise TaskBlocked("没有核实棋格位置，请把棋盘完整显示出来。")
    task["pawn_move"] = (source, destination, piece)
    return f"drag {points[source]} {points[destination]}"


def correct_contact_focus(text, goal, event, recent):
    """A failed click must not turn a contact query into a chat draft."""
    if event.get("focus") not in ("other", "text_area") or not re.search(r"(?:搜索|查找)\s*联系人", goal):
        return text
    apps = re.findall(r"^Frontmost app: (.+)\.$", event["context"], re.M)
    if not apps or apps[-1].casefold() not in ("企业微信", "wecom", "wework"):
        return text
    typing = any(line.strip().startswith("type ") for line in text.splitlines())
    repeated = text.startswith("click ") and recent and recent[-1].startswith("click ")
    if (typing or repeated) and "press cmd+f" not in recent:
        return "press cmd+f"
    if typing:
        raise TaskBlocked("搜索框还没有获得焦点，我先停下了。")
    return text
