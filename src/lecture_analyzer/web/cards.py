"""看重点的一页：三种排法（AI 整理好的、按章节、按题型）都排成同一个样子，模板和脚本只认这里的 Part 和 Card。

内容来自 review_page（按章节、按题型）和 ai_doc（AI 整理好的），一个字不改；有哪些考点、从哪个看起由 points.py 定，
首页用的也是它，两边的个数和「下一个」才一致。
"""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from markupsafe import Markup

from ..library import Course, Library
from ..pipeline.review import EntryView, will_be_tested
from ..pipeline.review_types import TypeGroupView, TypeReviewBook
from ..render import display_aliases
from ..textnorm import demote_headings
from ..ui_state import CourseState
from .ai_doc import Doc, Topic, says_tested
from .points import Point, Reading, read_on, type_point_id
from .rendering import mark_subheads, render_markdown
from .review_page import RECALL_LABELS, Item, Section

TELLS = ("exam_hint", "scope_include")  # 说到考试的话：涂荧光笔
MAX_ABOUT = 60  # 带到提问框里的考点名最多多长
STRESSES = ("emphasis", "common_mistake")  # 强调过、容易错：画线
SAID_LABELS = {
    "exam_hint": "说到考试", "scope_include": "说到考试", "scope_exclude": "说不用细看", "emphasis": "强调过",
    "common_mistake": "容易错", "worked_example": "讲过的例题", "recap": "回顾时讲到", "off_slide": "课件上没有",
    "derivation": "推导时说的", "homework": "布置过作业", "skipped_slide": "课件上跳过了",
}


@dataclass(frozen=True)
class Said:
    """老师的一句话：中文在外面，课堂原话点开看。"""

    text: str
    orig: str  # 没有中文意思时为空，text 就是原话
    kind: str  # hl 涂荧光笔 / ul 画线 / 空的不上色
    label: str
    where: str  # 「第 3 讲」
    lecture_id: int | None = None
    t: int | None = None
    local: bool = False  # 录音在这台电脑上，能听
    unchecked: bool = False  # 没和录音核对上


@dataclass
class Card:
    """一个考点：翻书时的一页，目录里的一行，细格子上的一格。"""

    id: str
    anchor: str
    name: str
    number: int
    level: int
    seen: bool
    keys: str  # 勾「看过了」要带上的编号，空格隔开；合成的大题不止一个
    post_name: str
    post_key: str
    weight: str
    said: list[Said] = field(default_factory=list)
    body: list[dict[str, Any]] = field(default_factory=list)
    also: str = ""  # 别的叫法
    cautions: list[str] = field(default_factory=list)  # 说法有冲突、只写了一部分
    why: str = ""  # 为什么选它
    chapter: str = ""
    recall: str = ""  # 遮住答案时先想什么
    days: int | None = None  # 几天前看过的
    ask: str = ""  # 拿这个去提问的地址
    entry: Any = None  # 按章节、按题型的原始条目：例题、练习、出处还要用
    move_keys: tuple[int, ...] = ()
    cite: Markup = Markup("")
    why_bad: Markup = Markup("")
    bad: int = 0

    @property
    def size(self) -> str:
        """标题多长：短的字大，长的字小。"""
        width = sum(1 if unicodedata.east_asian_width(ch) in "WF" else .55 for ch in self.name)
        return "" if width <= 9 else "mid" if width <= 18 else "small"

    @property
    def no_answer(self) -> bool:
        return any(block.get("no_answer") for block in self.body)


@dataclass
class Part:
    """一节：按章节是一章，按题型是一种题型，AI 整理好的是它分的一节。"""

    anchor: str
    title: str
    note: str = ""  # 考几道、备几个
    cards: list[Card] = field(default_factory=list)
    intros: list[tuple[str, list[dict[str, Any]]]] = field(default_factory=list)  # 这一节讲什么：（小标题, 正文）
    rules: list[str] = field(default_factory=list)  # 答题要求
    merges: list[str] = field(default_factory=list)  # 还可能合成一道大题的
    extra: list[Any] = field(default_factory=list)  # 也可能出成这种题型的
    guess: bool = False  # 题数是估的
    told: str = ""  # 答案还没写时说一句
    why_bad: Markup = Markup("")

    @property
    def walked(self) -> list[Card]:
        """会翻到的；老师说不考的另外收着。"""
        return [card for card in self.cards if card.level > 0]


@dataclass
class Sheet:
    view: str
    parts: list[Part]
    reading: Reading
    start: str  # 打开时先看哪一个（锚点）；一个都没有时为空

    @property
    def cards(self) -> list[Card]:
        return [card for part in self.parts for card in part.cards]

    @property
    def total(self) -> int:
        return sum(card.level > 0 for card in self.cards)

    @property
    def skipped(self) -> list[Card]:
        """老师说不考的：不放进来翻，在目录最后折着。"""
        return [card for card in self.cards if card.level == 0]

    @property
    def last_looks(self) -> list[Part]:
        """没有考点、只有几句话的一节（「需要留意的地方」）：翻到底时再提一次。"""
        first = next((i for i, part in enumerate(self.parts) if part.cards), len(self.parts))
        return [part for part in self.parts[first:] if not part.cards]

    @property
    def seen_keys(self) -> str:
        return " ".join(dict.fromkeys(key for card in self.cards if card.seen for key in card.keys.split()))

    def count(self, least: int) -> int:
        return sum(card.level >= least for card in self.cards)


def make_sheet(view: str, parts: list[Part], state: CourseState, scope: str = "") -> Sheet:
    """scope 是地址里临时指定的范围（?scope=exam、?focus=1），不改上次选的。"""
    if scope:
        state = CourseState(state.view, state.at, {**state.scope, view: scope}, state.cover)
    points = [Point(card.id, card.anchor, card.name, part.anchor, card.level, card.seen) for part in parts for card in part.cards]
    reading = read_on(view, state, points)
    first = reading.next or next(iter(reading.points or points), None)  # 只有老师说不考的时，就从它看起
    return Sheet(view, parts, reading, first.anchor if first else "")


def _local_audio(library: Library, lecture_ids: set[int]) -> set[int]:
    """录音还在这台电脑上的讲：别的讲不给「听这一句」。"""
    return {key for key in lecture_ids
            if (parts := library.lecture_by_id(key).parts) and all(Path(part.media_path).is_file() for part in parts)}


# ---------- 按章节、按题型 ----------


def chapter_parts(library: Library, course: Course, view: dict[str, Any]) -> list[Part]:
    """review_page.review_view 的 sections 排成一节一节。"""
    sections: list[Section] = view["sections"]
    items = [item for section in sections for item in section.items]
    local = _local_audio(library, {quote["lecture_id"] for item in items for quote in [*item.entry.quotes, *item.unchecked]})
    seen, book = set(view["seen"]), view.get("book")
    movable = book is not None and len(view["type_names"]) > 1 and not book.needs_judgement
    parts = [_part(course, section, seen, local, book, movable) for section in sections]
    shared = sections[0].group.global_rules if sections and sections[0].group is not None else ()
    # 每种题型都适用的答题要求只写一次，放在最前面
    return [Part("rules", "答题要求", "各种题型都适用", rules=list(shared)), *parts] if shared else parts


def _part(course: Course, section: Section, seen: set[int], local: set[int], book: TypeReviewBook | None, movable: bool) -> Part:
    group = section.group
    part = Part(section.anchor, " ".join(filter(None, (section.label, section.name))),
                cards=[_card(course, item, group, seen, local, movable) for item in section.items],
                intros=[(item.intro.chapter, [{"html": render_markdown(demote_headings(item.intro.overview_md, 4))}])
                        for item in section.items if item.intro is not None])
    if group is None or book is None:
        return part
    part.note, part.guess = slots_note(group), bool(group.entries and group.slots and group.slots.estimated)
    part.rules, part.extra = [rule for rule in group.rules if rule not in group.global_rules], group.extra_entries
    part.told = "答案还没写，先看笔记里的要点。" if group.entries and group.state == "missing" else ""
    part.merges = list(book.merge_hints) if group.type_key == "essay" else []
    return part


def slots_note(group: TypeGroupView) -> str:
    """「考 2 道，备 6 个」；没填题数、按分值算的写明是大约。"""
    points = (group.plan_row or {}).get("total_points")
    worth = f"{points:g} 分，" if points else ""
    if not group.entries:
        return f"{worth}没有专门备"
    count = group.slots.count if group.slots else 0
    asked = f"{'大约' if group.slots and group.slots.estimated else ''}考 {count} 道，" if count else ""
    return f"{worth}{asked}备 {len(group.entries)} 个"


def _card(course: Course, item: Item, group: TypeGroupView | None, seen: set[int], local: set[int], movable: bool) -> Card:
    entry = item.entry
    markdown = entry.summary_md if isinstance(entry, EntryView) else entry.answer_md
    quotes = [*entry.quotes, *item.unchecked]
    reason = ""
    if group is not None and entry.reason and (entry.moved or group.type_key == "essay"):
        reason = "你改放到这里的" if entry.moved else f"为什么选它：{entry.reason}"
    return Card(
        id=f"k-{entry.key}" if group is None else type_point_id(group.question_type, entry.key), anchor=item.anchor, name=entry.name, number=item.number, level=entry.level,
        seen=all(key in seen for key in item.keys), keys=" ".join(map(str, item.keys)), post_name=entry.norm_name,
        post_key=str(entry.key), weight=_weight(entry, quotes), said=_order([_said(quote, entry.name, local) for quote in quotes]),
        body=[{"html": mark_subheads(render_markdown(demote_headings(markdown, 4)))}],
        also="、".join(display_aliases(entry.aliases, entry.name)), cautions=list(getattr(entry, "flags", ())), why=reason,
        recall=RECALL_LABELS.get(group.type_key, "") if group is not None else "",
        days=entry.review_days,
        ask=f"/courses/{course.id}/qa?kp={entry.key}", entry=entry, move_keys=item.keys if movable else ())


def _weight(entry: Any, quotes: Sequence[dict[str, Any]]) -> str:
    """老师有多看重它：只说一句话，说的是真正的原因。"""
    kinds = {quote["type"] for quote in quotes if not quote.get("unchecked")}
    lectures = len({source["lecture_id"] for source in entry.sources})
    if entry.level == 0:
        return "老师说不考"
    if entry.level == 4:
        return "老师说会考"
    if entry.level == 3:
        return "老师划过重点" if kinds & {*TELLS, *STRESSES} else "练习或考试资料里出现过"
    if entry.level == 2:
        return ("老师强调过" if "emphasis" in kinds else "老师说容易错" if "common_mistake" in kinds
                else "复习课上又讲到" if entry.in_review else f"{lectures} 讲都讲到了" if lectures > 1 else "老师强调过")
    return "老师没有特别强调"


def _said(quote: dict[str, Any], name: str, local: set[int]) -> Said:
    kind, unchecked = quote["type"], bool(quote.get("unchecked"))
    told = will_be_tested(kind, quote.get("strength", 0), name) or kind in TELLS
    return Said(text=quote.get("meaning") or quote["quote"], orig=quote["quote"] if quote.get("meaning") else "",
                kind="" if unchecked else "hl" if told else "ul" if kind in STRESSES else "",
                label=SAID_LABELS.get(kind, quote.get("label", "")), where=f"第 {quote['seq']} 讲", lecture_id=quote["lecture_id"],
                t=quote["t"], local=quote["lecture_id"] in local, unchecked=unchecked)


def _order(said: list[Said]) -> list[Said]:
    """说到考试的在最前，然后是强调过的；窄窗口里只先露出第一句。"""
    return sorted(said, key=lambda item: ("hl", "ul", "").index(item.kind) + (3 if item.unchecked else 0))


# ---------- AI 整理好的 ----------


def ai_parts(library: Library, course: Course, doc: Doc, seen: set[str]) -> list[Part]:
    local = _local_audio(library, {hint["lecture_id"] for topic in doc.topics for hint in topic.hints if hint.get("lecture_id")})
    parts = [Part("s-0", "写在前面", intros=[("", doc.intro)])] if doc.intro else []
    for section in doc.sections:
        parts.append(Part(section.id, section.title, section.note, [_topic_card(course, topic, seen, local) for topic in section.topics],
                          [("", section.body)] if section.body else [], why_bad=section.why))
    return parts


def _topic_card(course: Course, topic: Topic, seen: set[str], local: set[int]) -> Card:
    return Card(
        id=topic.key, anchor=topic.id, name=topic.name, number=topic.number, level=topic.level, seen=topic.key in seen,
        keys=topic.key, post_name=topic.name, post_key=topic.key, weight=topic.tag or "老师没有特别强调",
        said=_order([_hint(hint, local) for hint in topic.hints]), body=topic.blocks,
        cautions=[f"只写了一部分：{text}" for text in topic.lacking],
        why=f"为什么放在这种题型：{topic.choice}（AI 归类说明）" if topic.choice else "",
        chapter=topic.chapter, ask=f"/courses/{course.id}/qa?{urlencode({'about': topic.name[:MAX_ABOUT]})}", cite=topic.cite, why_bad=topic.why, bad=topic.bad)


def _hint(hint: dict[str, Any], local: set[int]) -> Said:
    words, told = hint["words"], says_tested(hint)
    return Said(text=words["meaning"] or words["quote"], orig=words["quote"] if words["meaning"] else "", kind="hl" if told else "ul",
                label="说到考试" if told else SAID_LABELS.get(hint.get("type", ""), "强调过"),
                where=f"第 {hint['seq']} 讲" if hint.get("seq") else str(hint.get("when") or ""), lecture_id=hint.get("lecture_id"),
                t=words.get("ms"), local=hint.get("lecture_id") in local)
