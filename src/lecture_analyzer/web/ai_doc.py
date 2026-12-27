"""把一份 AI 整理的成品（Markdown 原文和核对结果）整理成「AI 整理」页要的样子。

以 ### 拆成一个个考点，考点里的内容保持原来的 Markdown 结构，整块交给 render_markdown；出处、没通过的原因先换成
占位符，渲染完再换回来，所以小标题、加粗、表格、公式、嵌套列表都不会散。原文每一行都要有去处，不许丢。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from markupsafe import Markup, escape

from ..handoff.document import MARK, NO_ANSWER, Cite, Entry, parse_document, parse_marks, strip_marks
from ..handoff.importer import plain_detail
from ..handoff.sources import DIRECT, CourseSources, exam_talk
from ..textnorm import normalize_zh
from ..timecode import format_ms
from .rendering import render_markdown

_OPEN, _CLOSE = "\ue010", "\ue011"  # 占位符用私用区字符包住编号
_TOKEN = re.compile(f"{_OPEN}(\\d+){_CLOSE}")
_HEAD = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_BULLET = re.compile(r"^(\s*)(?:[-*•+]|\d{1,3}[.、)）])\s+")
_TABLE_LINE = re.compile(r"^\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?$")
_BLOCK_TAG = re.compile(r'<(?:li|p|tr|blockquote|h[1-6])( class="bad")?>')
_NUMBER = re.compile(r"^(?:\d{1,3}|[一二三四五六七八九十]{1,3})\s*[.、．)）]\s*")
_PAREN = re.compile(r"[（(]([^（）()]+)[）)]")
_CHAPTER = re.compile(r"第\s*[\d一二三四五六七八九十][^章]{0,30}章.{0,20}")
_NOT_TESTED = re.compile(r"不(?:会)?(?:再)?考|不用[看背记]")
# 核对清单里的说法是给整理的 AI 看的，页面上换成人话；没列的照原样
PLAIN_LABELS = {
    "强考试提示没有覆盖": "老师说会考的漏了", "没做语义核对": "内容还没核对", "依据没核上": "原文里没找到这句话",
    "标了提示编号，写的不是老师说的那件事": "写的不是老师说的那件事", "出处里找不到依据": "出处里没有这个内容",
    "部分内容没有依据": "有一部分在出处里没有", "★ 或「老师说会考」没有依据": "标了会考，但没找到老师说过",
}
LABEL_CHARS = 16  # 「关键词：内容」里关键词最多这么长才加粗


@dataclass
class Topic:
    """一个考点：答题卡上的一格。"""

    id: str
    number: int
    line: int
    name: str
    said: str = ""  # 标题里的「老师说必考」
    chapter: str = ""
    level: int = 1  # 和按章节一样：4 说会考、3 强调过、1 其他
    cite: Markup = Markup("")
    why: Markup = Markup("")  # 标题本身没通过核对的原因
    choice: str = ""  # 整理的 AI 写的选题理由
    lacking: list[str] = field(default_factory=list)  # 老师说的几项里没写全的
    hints: list[dict[str, Any]] = field(default_factory=list)
    blocks: list[dict[str, Any]] = field(default_factory=list)
    bad: int = 0

    @property
    def key(self) -> str:
        """「看过了」按考点名记：换一版名字没变，就还算看过。"""
        return topic_key(self.name)

    @property
    def tag(self) -> str:
        return self.said or {4: "老师说会考", 3: "老师强调过"}.get(self.level, "")


@dataclass
class Section:
    id: str
    title: str
    line: int  # 标题在第几行；没有标题、直接从考点开始的是 0
    note: str = ""
    why: Markup = Markup("")
    body: list[dict[str, Any]] = field(default_factory=list)
    topics: list[Topic] = field(default_factory=list)

    @property
    def watch(self) -> bool:
        return "需要留意" in self.title


@dataclass
class Doc:
    title: str
    title_line: int = 0  # 总标题在第几行，没写就是 0
    why: Markup = Markup("")
    intro: list[dict[str, Any]] = field(default_factory=list)
    sections: list[Section] = field(default_factory=list)
    issues: list[dict[str, Any]] = field(default_factory=list)  # 挡住入库的，at 是写在哪个考点
    tips: list[dict[str, Any]] = field(default_factory=list)
    hints: list[dict[str, Any]] = field(default_factory=list)  # 老师明确说到考试的，spots 是写在哪几个考点
    unanswered: list[str] = field(default_factory=list)

    @property
    def topics(self) -> list[Topic]:
        return [topic for section in self.sections for topic in section.topics]

    def count(self, level: int) -> int:
        return sum(topic.level >= level for topic in self.topics)

    @property
    def lost(self) -> list[dict[str, Any]]:
        """不属于哪一条的问题，正文里标不出来，要列在最前面。"""
        return [issue for issue in self.issues if not issue.get("line")]


def plain_label(issue: dict[str, Any]) -> str:
    label = str(issue.get("label") or "没通过核对")
    return PLAIN_LABELS.get(label, label)


def _detail(issue: dict[str, Any]) -> str:
    return plain_detail(str(issue.get("detail", ""))).replace("成品里", "资料里")


def topic_key(name: str) -> str:
    return hashlib.md5((normalize_zh(name) or name).encode(), usedforsecurity=False).hexdigest()[:10]


def split_title(text: str) -> tuple[str, str, str, bool]:
    """考点标题拆成（考点名，老师怎么说的，第几章，有没有 ★）；认不出的括号留在名字里。"""
    said: list[str] = []
    chapters: list[str] = []

    def take(match: re.Match[str]) -> str:
        parts = [part.strip() for part in re.split(r"[，,；;]", match.group(1)) if part.strip()]
        rest: list[str] = []
        for part in parts:
            if _CHAPTER.fullmatch(part):
                chapters.append(part)
            elif part.startswith("老师"):
                said.append(part)
            elif said and part not in rest and not rest:
                said[-1] += f"，{part}"  # 「老师说必考，要全部背下来」是一句话
            else:
                rest.append(part)
        if len(rest) == len(parts):
            return match.group(0)
        return f"（{'，'.join(rest)}）" if rest else ""

    text = strip_marks(text).strip()
    name = _PAREN.sub(take, text).strip()
    for _ in range(2):  # 「★ 1. 」「1. ★ 」两种写法都有
        name = _NUMBER.sub("", name.lstrip("★ ").strip())
    return name.strip() or text, "；".join(said), "；".join(chapters), "★" in text


def cite_text(cites: list[Cite]) -> str:
    """写进按钮、交给取原句的接口：L3 S10-S12;M16 P27。"""
    return ";".join(cite.label for cite in cites)


class _Builder:
    def __init__(self, content: str, check: dict[str, Any], sources: CourseSources) -> None:
        self.sources, self.check = sources, check
        content = content.replace("\r\n", "\n").replace("\r", "\n").replace(_OPEN, "").replace(_CLOSE, "")
        self.lines = content.split("\n")
        self.entries = {entry.line: entry for entry in parse_document(content)}
        self.inside = {n for entry in self.entries.values() for n in range(entry.line + 1, entry.end + 1)}
        self.tokens: list[tuple[str, Markup]] = []
        self.issues: dict[int, list[dict[str, Any]]] = {}
        for issue in check.get("issues") or []:
            if issue.get("blocking") and issue.get("line"):
                self.issues.setdefault(int(issue["line"]), []).append(issue)
        self.placed: set[int] = set()  # 已经标出来的行

    # ---------- 行末要接的东西 ----------

    def _token(self, html: Markup, kind: str = "") -> str:
        self.tokens.append((kind, html))
        return f"{_OPEN}{len(self.tokens) - 1}{_CLOSE}"

    def cite(self, cites: list[Cite], line: int = 0) -> Markup:
        """一条内容只放一个出处按钮，几处合在一起，点开一次列全。"""
        good = [cite for cite in cites if not self.sources.problem(cite)]
        if not good:
            return Markup("")
        first = good[0]
        if first.kind == "L":
            label = f"第 {first.ref} 讲 {format_ms(self.sources.lectures[first.ref].segments[first.start - 1].start_ms)}"
        else:
            part = re.match(r"ch\s*\d+", self.sources.materials[first.ref].title, re.I)
            label = f"课件 {part.group(0) + ' ' if part else ''}第 {first.start} 页"
        label += f" 等 {len(good)} 处" if len(good) > 1 else ""
        quotes = "\n".join((self.check.get("evidence") or {}).get(str(line)) or [])
        return Markup('<button type="button" class="cite" data-cite="{}" data-quote="{}" aria-haspopup="dialog" '
                      'aria-label="出处：{}">{}</button>').format(cite_text(good), quotes, label, label)

    def why(self, line: int) -> Markup:
        if line in self.issues:
            self.placed.add(line)
        return Markup("").join(Markup('<span class="why-bad"><b>{}。</b>{}。</span>').format(
            plain_label(issue), _detail(issue).rstrip("。")) for issue in self.issues.get(line, []))

    def _tail(self, line: int, raw: str) -> str:
        """这一行末尾的占位符：搜过哪些词、出处、没通过的原因。"""
        entry, tail = self.entries.get(line), ""
        if entry is None:
            return ""
        if entry.searched:
            tail += self._token(Markup('<span class="searched">搜过：{}</span>').format("、".join(entry.searched)))
        # 表头、引导行的出处是从别的行借来核对的，不在这里重复放按钮
        if cites := self.cite(entry.cites if entry.block else parse_marks(raw)[0], line):
            tail += self._token(cites)
        if line in self.issues:
            tail += self._token(self.why(line), "bad")
        return tail

    # ---------- 一段 Markdown ----------

    def chunk(self, rows: list[int]) -> list[dict[str, Any]]:
        """按顺序排好的几块：正文，或者「老师未公布答案」的留空框。rows 是行号。"""
        out: list[dict[str, Any]] = []
        text: list[str] = []
        table = False

        def flush() -> None:
            if any(line.strip() for line in text):
                out.append({"html": self._html("\n".join(text))})
            text.clear()

        rows = list(rows)
        while rows:
            number = rows.pop(0)
            raw = self.lines[number - 1]
            entry = self.entries.get(number)
            if entry is not None and entry.block:
                while rows and rows[0] <= entry.end:
                    rows.pop(0)
                text += ["", *self._block(entry), ""]
                table = False
                continue
            plain = strip_marks(raw).rstrip()
            following = self.lines[number].strip() if rows and rows[0] == number + 1 else ""
            starts = "|" in plain and "|" in following and _TABLE_LINE.match(following) is not None
            if starts and text and text[-1].strip():
                text.append("")
            table = starts or (table and "|" in plain)
            tail = self._tail(number, raw)
            if table:
                text.append(re.sub(r"\s*\|?\s*$", "", plain) + f" {tail} |" if tail else plain)
                continue
            if re.sub(r"[-*★_（）()。.！!；;：:\s]", "", plain) == NO_ANSWER:
                flush()
                out.append({"no_answer": True, "why": self.why(number)})
                continue
            bullet = _BULLET.match(plain)
            if plain.strip() and bullet is None and text and text[-1].strip() and not plain.startswith((" ", "\t")):
                text.append("")  # 每行自成一条：不并进上一条
            if bullet is not None and not bullet.group(1):
                plain = _bold_label(plain, bullet.end())
            text.append(f"{plain} {tail}" if tail else plain)
        flush()
        return out

    def _block(self, entry: Entry) -> list[str]:
        """公式块、代码块占几行，出处接在最后。"""
        rows = self.lines[entry.line - 1:entry.end]
        if entry.block == "math":
            rows = [strip_marks(row).rstrip() if index in (0, len(rows) - 1) or _only_marks(row) else row
                    for index, row in enumerate(rows)]
        else:
            rows = [row for index, row in enumerate(rows) if not (index and _only_marks(row))]
            rows[-1] = strip_marks(rows[-1]).rstrip() if len(rows) > 1 else rows[-1]
        while rows and not rows[-1].strip():
            rows.pop()
        tail = self._tail(entry.line, "")
        if not tail:
            return rows
        return [*rows, "", tail] if entry.block == "code" else [*rows[:-1], f"{rows[-1]} {tail}"]

    def _html(self, text: str) -> Markup:
        page = str(render_markdown(text))
        for key in [int(found) for found in _TOKEN.findall(page)]:
            if self.tokens[key][0] != "bad":
                continue
            at = page.index(f"{_OPEN}{key}{_CLOSE}")  # 没通过的：给所在的那一条加底色
            tags = list(_BLOCK_TAG.finditer(page, 0, at))
            if tags and not tags[-1].group(1):
                page = page[:tags[-1].end() - 1] + ' class="bad"' + page[tags[-1].end() - 1:]
        return Markup(re.sub(r"[ \t]*" + _TOKEN.pattern, lambda found: str(self.tokens[int(found.group(1))][1]), page))

    # ---------- 整份 ----------

    def build(self, title: str) -> Doc:
        doc = Doc(title)
        place, rows, titled = doc.intro, [], False

        def close() -> None:
            place.extend(self.chunk(rows))
            rows.clear()

        for number, raw in enumerate(self.lines, start=1):
            head = None if number in self.inside else _HEAD.match(strip_marks(raw).strip())
            level = len(head.group(1)) if head else 9
            if head is None or level > 3:
                rows.append(number)
                continue
            close()
            if level == 1 and not titled:
                titled, doc.title_line, doc.why, place = True, number, self.why(number), doc.intro
            elif level < 3:
                name, note = _section_title(head.group(2))
                doc.sections.append(Section(f"s-{len(doc.sections) + 1}", name, number, note, self.why(number)))
                place = doc.sections[-1].body
            else:
                if not doc.sections:
                    doc.sections.append(Section("s-1", "考点", 0))
                topic = self._topic(number, head.group(2), len(doc.topics) + 1, len(doc.sections[-1].topics) + 1)
                doc.sections[-1].topics.append(topic)
                place = topic.blocks
        close()
        self._attach(doc)
        return doc

    def _topic(self, line: int, text: str, index: int, number: int) -> Topic:
        name, said, chapter, star = split_title(text)
        entry = self.entries[line]
        choice = (self.check.get("choices") or {}).get(str(line), "")
        told = star or bool(said)
        return Topic(f"q-{index}", number, line, name, said, chapter,
                     4 if told and not _NOT_TESTED.search(said) else 1,
                     self.cite(entry.cites, line), self.why(line), choice)

    def _attach(self, doc: Doc) -> None:
        """核对结果接到考点上：老师原话、没写全的提示、每条问题在哪个考点。"""
        topics = doc.topics
        lectures = {seq: lecture.lecture_id for seq, lecture in self.sources.lectures.items()}

        def owner(line: int) -> Topic | None:
            """这一行属于哪个考点；在分节的开头、不属于任何考点时为空。"""
            start = max((n for n, entry in self.entries.items()
                         if entry.kind == "heading" and entry.level <= 3 and n <= line), default=0)
            return next((topic for topic in topics if topic.line == start), None)

        marked: dict[int, list[Topic]] = {}
        for line, entry in self.entries.items():
            if entry.hints and (topic := owner(line)) is not None:
                for number in entry.hints:
                    marked.setdefault(number, []).append(topic)
        for raw in self.check.get("hints") or []:
            hint = {**raw, "lecture_id": lectures.get(raw.get("seq", 0)), "words": hint_words(raw)}
            spots = list({topic.id: topic for topic in marked.get(raw.get("number", 0), [])}.values())
            hint["spots"] = spots
            if raw.get("strong", True):  # 旧记录里没有这一项，那时只存了必须回应的
                doc.hints.append(hint)
            if raw.get("state") in ("wrong", "missing"):
                continue  # 标了编号，写的却不是这件事
            for topic in spots:
                topic.hints.append(hint)
                if topic.level < 4:
                    topic.level = 4 if says_tested(raw) else 3
                if raw.get("state") == "partly" and raw.get("note"):
                    topic.lacking.append(str(raw["note"]).rstrip("。"))
        for raw in self.check.get("issues") or []:
            line = int(raw.get("line") or 0)
            topic = owner(line) if line else None
            issue = {**raw, "at": topic, "text": strip_marks(str(raw.get("text", ""))), "label": plain_label(raw), "detail": _detail(raw)}
            if raw.get("blocking"):
                doc.issues.append(issue)
                if topic is not None:
                    topic.bad += 1
            else:
                doc.tips.append(issue)
        for topic in topics:
            topic.hints.sort(key=lambda hint: not says_tested(hint))
        doc.unanswered = [split_title(text)[0] for text in self.check.get("unanswered") or []]


def says_tested(hint: dict[str, Any]) -> bool:
    """老师明说会考、会出题；只是强调、留作业的不算。"""
    if hint.get("type") == "exam_hint" and (hint.get("strength") or 0) >= 3:
        return True
    return any(said.get("hinted") or exam_talk(_NOT_TESTED.sub(" ", said.get("quote", ""))) == DIRECT
               for said in hint.get("said") or [])


def hint_words(hint: dict[str, Any]) -> dict[str, str]:
    """右栏里放的一句：中文意思和课堂原话。几句合成的提示，挑有中文意思、说到考试的那句放前面。"""
    said = [item for item in hint.get("said") or [] if item.get("quote")]
    best = sorted(said, key=lambda item: (not item.get("meaning"), not item.get("hinted")))
    if best and best[0].get("meaning"):
        return {"meaning": best[0]["meaning"], "quote": best[0]["quote"], "ms": best[0].get("ms")}
    return {"meaning": str(hint.get("meaning") or "").split(" / ")[0], "quote": str(hint.get("quote") or "").split(" / ")[0],
            "ms": hint.get("ms")}


def _section_title(text: str) -> tuple[str, str]:
    """「论述题（考 2 道，备 6 个）」：括号里的说明单独放。"""
    text = strip_marks(text).strip().lstrip("★ ")
    match = re.fullmatch(r"(.*?\S)\s*[（(]([^（）()]+)[）)]", text)
    return (match.group(1), match.group(2)) if match else (text, "")


def _only_marks(row: str) -> bool:
    return MARK.search(row) is not None and not strip_marks(row).strip()


def _bold_label(plain: str, start: int) -> str:
    """「关键词：内容」：关键词加粗，扫一眼就能找到。"""
    head, sep, rest = plain[start:].partition("：")
    if not sep or not rest.strip() or len(head) > LABEL_CHARS or re.search(r"[*`$|\[\]_]", head):
        return plain
    return f"{plain[:start]}**{head}：**{rest}"


def topic_names(content: str) -> list[str]:
    """只要考点的名字，按先后；和 build_doc 排出来的是同一批，不用读听写和课件。"""
    content = content.replace("\r\n", "\n").replace("\r", "\n").replace(_OPEN, "").replace(_CLOSE, "")
    inside = {n for entry in parse_document(content) for n in range(entry.line + 1, entry.end + 1)}
    heads = (_HEAD.match(strip_marks(raw).strip()) for number, raw in enumerate(content.split("\n"), start=1)
             if number not in inside)
    return [split_title(head.group(2))[0] for head in heads if head and len(head.group(1)) == 3]


def build_doc(title: str, content: str, check: dict[str, Any], sources: CourseSources) -> Doc:
    return _Builder(content, check, sources).build(title)


def cite_places(at: str, sources: CourseSources, evidence: list[str]) -> list[dict[str, Any]]:
    """点出处时看的原句：每处一段，lines 是（开始毫秒, 文字, 是不是核对时认定的依据）；课件给整页。"""
    cites = parse_marks(f"[[{at}]]")[0]
    wanted = [_bare(quote) for quote in evidence if _bare(quote)]
    places: list[dict[str, Any]] = []
    for cite in cites:
        if sources.problem(cite):
            continue
        if cite.kind == "L":
            lecture = sources.lectures[cite.ref]
            segments = lecture.segments[cite.start - 1:cite.end]
            lines = [(segment.start_ms, segment.text,
                      any(quote in _bare(segment.text) or _bare(segment.text) in quote for quote in wanted
                          if len(_bare(segment.text)) > 3)) for segment in segments]
            places.append({"title": f"第 {cite.ref} 讲 {format_ms(segments[0].start_ms)}", "lecture_id": lecture.lecture_id,
                           "seq": cite.ref, "t": segments[0].start_ms, "lines": lines})
            continue
        material = sources.materials[cite.ref]
        for page in range(cite.start, cite.end + 1):
            places.append({"title": f"课件「{material.title}」第 {page} 页", "material_id": cite.ref, "page": page,
                           "html": str(render_markdown(material.pages[page])) or str(escape("这一页没有文字"))})
    return places


def _bare(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum())

