"""Source-backed content for a single edit. Never a router for later speech."""
from dataclasses import dataclass, field
import re
import time

from .intent import has_content

# These delimit literal data or a confirmation. A bare input verb is not
# evidence that the following turns belong to a document.
QUOTED = re.compile(r'(.{0,100}?(?:输入|写入|填入|写下|键入))[：:\s]*[“「"](.+)[”」"][。！!]*$', re.S)
INDIRECT = re.compile(r"他说|她说|比如|例如|如果|怎么|如何|能否|不要|不用|别再|取消|是否|可以吗|请问")
NEXT = re.compile(r"(?:下(?:一|1)句|接下来(?:的)?一句)")
RECORD = re.compile(r"逐字|原样|照抄|照录|记录|写入|写进|写下|记下|输入|口述")
CONFIRM = re.compile(r"(?:请|你|就|好[，,]?|现在|帮我)*(?:写到这里|到这里|口述结束|结束口述|"
                     r"(?:把)?(?:刚才|上面|这)?(?:的)?(?:这段|那段|内容|文字|正文)?(?:填写|填|写|输)进去|"
                     r"写入当前这条|确认写入)[吧了。！!\s]*$")
TAIL = re.compile(r"(?:你|请|帮我)*(?:填写|填|写|输)进去[，,]?再[。…]*")
TARGET = re.compile(r"(?:就|在|写在|填在|写入)*(?:当前|刚才|现在)(?:的)?(?:打开的)?这[条个份](?:里|文档|笔记)?[。！!]*")


def explicit_next(text):
    return bool(NEXT.search(text) and RECORD.search(text) and not INDIRECT.search(text))


def quoted(text):
    match = QUOTED.fullmatch(text)
    return match if match and not INDIRECT.search(match[1]) else None


@dataclass(frozen=True)
class Fragment:
    turn: int
    epoch: int
    window: int
    text: str
    start: int = 0

    @property
    def end(self):
        return self.start + len(self.text)


@dataclass
class Draft:
    target: str
    revision: str
    scope: str = "continuous"
    parts: list[Fragment] = field(default_factory=list)
    pending: Fragment | None = None
    verbatim: bool = False
    frozen: bool = False
    ending: bool = False
    updated: float = field(default_factory=time.monotonic)
    sealed: bool = False
    body_revision: int = 0

    @property
    def body(self):
        return "".join(part.text for part in self.parts)

    def describe(self):
        frozen = self.frozen or time.monotonic() - self.updated >= 30
        return dict(target=self.target, scope=self.scope, parts=len(self.parts), sealed=self.sealed,
                    verbatim=self.verbatim,
                    frozen=frozen, version=self.body_revision,
                    pending_fragment=self.pending.text if self.pending and not frozen else None)

    def apply(self, snapshot, action, literal=None, *, include_pending=False):
        """Mutate only after a current, authorized semantic decision. Copy from ASR."""
        if not snapshot.final or self.revision != snapshot.grant_revision:
            return "stale_content"
        text = snapshot.text
        if action == "resume_content":
            self.frozen = self.sealed = self.ending = False
            self.updated = time.monotonic()
            self.body_revision += 1
            return "collecting_body"
        if action == "pause_content" or time.monotonic() - self.updated >= 30:
            self.frozen = True
        if self.frozen:
            return "frozen"
        if action == "commit":
            if self.pending:
                return "ambiguous_target"
            if not (CONFIRM.fullmatch(text) or (self.ending and TARGET.fullmatch(text))):
                return "ambiguous_target"
            self.ending = False
            if not self.parts:
                return "missing_body"
            self.sealed = True
            return "body_ready"
        if action == "wait":
            self.ending = self.ending or bool(TAIL.fullmatch(text))
            if not self.ending and not self.sealed and self.scope == "continuous":
                self.pending = Fragment(snapshot.turn, snapshot.epoch, snapshot.window, text)
            return "incomplete_tail" if self.ending else "missing_body"
        if action not in ("content", "revise") or self.ending or (self.sealed and action != "revise"):
            return "ambiguous_target"
        if self.scope == "captured" and action == "content":
            return "outside_content"
        if action == "revise" and (not self.parts or not literal):
            return "missing_body"
        start = 0
        if literal is not None:
            if not isinstance(literal, str) or not literal.strip() or text.count(literal) != 1:
                return "invalid_fragment"
            start = text.index(literal)
            text = text[start:start + len(literal)]
        if not has_content(text):
            return "empty_fragment"
        if any(part.turn == snapshot.turn and part.epoch == snapshot.epoch for part in self.parts):
            return "duplicate_fragment"
        parts = self.parts.copy()
        if include_pending and self.pending and action == "content":
            parts.append(self.pending)
        if action == "revise":
            last = parts.pop()
            prefix = re.sub(r"[^。！？!?]+[。！？!?]*$", "", last.text)
            if prefix:
                parts.append(Fragment(last.turn, last.epoch, last.window, prefix, last.start))
        parts.append(Fragment(snapshot.turn, snapshot.epoch, snapshot.window, text, start))
        if len(parts) > 128 or sum(len(p.text.encode()) for p in parts) > 4096:
            self.frozen = True
            return "body_too_long"
        self.parts = parts
        self.pending = None
        self.updated = time.monotonic()
        self.body_revision += 1
        self.sealed = self.scope == "quoted"
        if self.scope == "next":
            self.scope = "captured"
        return "body_ready" if self.sealed else "collecting_body"
