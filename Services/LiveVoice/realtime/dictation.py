"""Call-local dictation. Only final user text can supply the contents of an edit."""
from dataclasses import dataclass, field
import re
import time

INTRO = re.compile(r"(?:[啊嗯呃，,\s]*)(?:(?:以下|下面|接下来)(?:是|的)?(?:这|一)?(?:段|些)?(?:文本|文字|内容|正文)|开始口述|照我说的写)")
WRITE = re.compile(r"(?:输入|写入|填入|写下|键入)(?:一下)?[，,：:。…\s]*$")
END = re.compile(r"(?:请|你|就|好[，,]?|现在|帮我)*(?:写到这里|到这里|口述结束|结束口述|"
                 r"(?:把)?(?:刚才|上面|这)?(?:的)?(?:这段|那段|内容|文字|正文)?(?:填写|填|写|输)进去|"
                 r"写入当前这条|确认写入)[吧了。！!\s]*$")
TAIL_TARGET = re.compile(r"(?:就|在|写在|填在|写入)*(?:当前|刚才|现在)(?:的|打开的)?这[条个份](?:里|文档|笔记)?[。！!]*")
INCOMPLETE_TAIL = re.compile(r"(?:你|请|帮我)*(?:填写|填|写|输)进去[，,]?再[。…]*")
EDIT = re.compile(r"(?:不是刚才那句[，,]?)?(?:把)?(?:最后|上)一句(?:话)?(?:改成|换成|改为)[，,：:\s]*(.+)", re.S)
QUOTED = re.compile(r'(.{0,100}?(?:输入|写入|填入|写下|键入))[：:\s]*[“「"](.+)[”」"][。！!]*$', re.S)
INDIRECT = re.compile(r"他说|她说|比如|例如|如果|怎么|如何|能否|不要|不用|别再|取消|是否|可以吗|请问")


@dataclass
class Dictation:
    target: str
    parts: list[tuple[int, str]] = field(default_factory=list)
    frozen: bool = False
    ending: bool = False
    updated: float = field(default_factory=time.monotonic)
    revision: str | None = None
    sealed: bool = False
    body_revision: int = 1

    @property
    def body(self):
        return "".join(value for _, value in self.parts)

    def reopen(self):
        if self.sealed:
            self.body_revision += 1
        self.sealed = False
        self.frozen = False
        self.ending = False

    def finish(self):
        if self.frozen:
            return "frozen"
        self.ending = False
        if not self.parts:
            return "missing_body"
        self.sealed = True
        return "body_ready"

    def consume(self, turn, text):
        if re.match(r"^(?:继续|恢复)口述", text):
            self.reopen()
            self.updated = time.monotonic()
            return "collecting_body"
        if re.match(r"^暂停口述|^先停一下口述", text):
            self.frozen = True
            return "frozen"
        if not self.parts:
            intro = INTRO.match(text)
            if intro:
                text = text[intro.end():].lstrip("，,：:。 ")
        if time.monotonic() - self.updated >= 30:
            self.frozen = True
        if END.fullmatch(text) or (self.ending and TAIL_TARGET.fullmatch(text)):
            return self.finish()
        edit = EDIT.fullmatch(text)
        tail = INCOMPLETE_TAIL.fullmatch(text)
        # A closed draft can block edits to itself, never an unrelated request.
        if self.sealed and not edit and not tail and (not self.ending or self.frozen):
            return "outside_dictation"
        if self.frozen:
            return "frozen"
        if self.ending:
            return "ambiguous_target"
        if tail:
            self.ending = True
            return "incomplete_tail"
        if edit:
            if not self.parts:
                return "missing_body"
            self.reopen()
            _, last = self.parts.pop()
            prefix = re.sub(r"[^。！？!?]+[。！？!?]*$", "", last)
            text = prefix + edit[1]
        self.updated = time.monotonic()
        if text:
            self.parts.append((turn, text))
        return "collecting_body" if self.parts else "missing_body"


def start(turn, text):
    """Recognize explicit boundaries only. Questions and quoted commands are inert."""
    quoted = QUOTED.fullmatch(text)
    intro = INTRO.search(text)
    if quoted and not INDIRECT.search(quoted[1]):
        draft = Dictation(quoted[1], [(turn, quoted[2])])
        return draft, draft.finish()
    if intro and not INDIRECT.search(text[:intro.start()]) and (
            not text[:intro.start()].strip() or re.search(r"输入|记录|写|填|口述", text[:intro.start()])):
        target = text[:intro.start()].strip(" ，,：:。")
        draft = Dictation(target or "当前选中的可编辑文档")
        return draft, draft.consume(turn, text[intro.start():])
    if WRITE.search(text) and not INDIRECT.search(text):
        return Dictation(text), "missing_body"
    return None, None
