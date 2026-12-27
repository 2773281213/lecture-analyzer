"""把课程记忆的小章归到课件的大章：答题卡和目录按大章分组才看得过来（例如课程记忆有 24 个小章，课件只有 8 章）。

只用来分组显示，不改知识点的章节。能直接对上带章号课件的知识点不到六成时不合并，原样用小章——
硬凑出来的大章比小章更难找。
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field

from ..knowledge import KnowledgePoint, LectureCache
from ..library import Course, Library, PageRef
from ..materials import MaterialStore
from ..render import group_by_chapter

MIN_MATCHED = 0.6
_DECK_TITLES = (re.compile(r"ch\s*(\d+)\s*[-－_ .]\s*(.+)", re.I), re.compile(r"第\s*(\d+)\s*章\s*(.*)"))


@dataclass
class ChapterGroup:
    label: str  # 大章的章号；小章和对不上的没有
    name: str
    points: list[KnowledgePoint] = field(default_factory=list)


def deck_title(title: str) -> tuple[int, str] | None:
    """课件标题里的（章号, 章名）；「ch3-细胞结构」「第 3 章 细胞结构」都认，没有章号返回 None。"""
    for pattern in _DECK_TITLES:
        if found := pattern.search(title):
            return int(found[1]), found[2].strip()
    return None


def chapter_groups(library: Library, course: Course, tree: Sequence[KnowledgePoint]) -> list[ChapterGroup]:
    decks = {material.id: found for material in MaterialStore(library).list(course)
             if (found := deck_title(material.title)) is not None}
    home = _homes(library, tree, decks) if tree and decks else {}
    small = group_by_chapter(tree)
    if not home:
        return [ChapterGroup("", name, list(points)) for name, points in small]
    groups: dict[tuple[int, str], ChapterGroup] = {}
    for name, points in small:  # 小章按出现的先后走一遍，大章里的知识点就保持原来的顺序
        for kp in points:
            deck = home.get(kp.key)
            number, title = deck or (10_000, name)  # 对不上的小章单独成组，排在最后
            label = str(number) if deck else ""
            groups.setdefault((number, title), ChapterGroup(label, title or name)).points.append(kp)
    return [group for _, group in sorted(groups.items(), key=lambda item: item[0][0])]


def _homes(library: Library, tree: Sequence[KnowledgePoint],
           decks: dict[int, tuple[int, str]]) -> dict[int, tuple[int, str]]:
    """每个知识点属于哪个大章；直接对得上的不到六成时返回空。"""
    data = LectureCache(library)
    home: dict[int, tuple[int, str]] = {}
    for kp in tree:
        hits = Counter(deck for ref in _slide_refs(data, kp) if (deck := decks.get(ref.material_id)))
        if hits:
            home[kp.key] = hits.most_common(1)[0][0]
    if len(home) < MIN_MATCHED * len(tree):
        return {}
    # 笔记没写页码的，跟着同一小章里多数的走；还剩下的，跟着那一讲主要用的课件走
    small: dict[str, Counter[tuple[int, str]]] = defaultdict(Counter)
    for kp in tree:
        if kp.key in home:
            small[kp.chapter][home[kp.key]] += 1
    main = _main_decks(data, tree, decks)
    for kp in tree:
        if kp.key in home:
            continue
        if small[kp.chapter]:
            home[kp.key] = small[kp.chapter].most_common(1)[0][0]
        elif kp.appearances and all(a.lecture_id in main for a in kp.appearances):
            home[kp.key] = main[kp.appearances[0].lecture_id]
    return home


def _slide_refs(data: LectureCache, kp: KnowledgePoint) -> list[PageRef]:
    """这个知识点在各讲笔记里引用的课件页。"""
    refs = []
    for appearance in kp.appearances:
        note, pages = data.note_kp(appearance.lecture_id, appearance.note_index), data.note_pages(appearance.lecture_id)
        for page in note.slide_pages if note else ():
            number = int(str(page).lstrip("P") or 0) if str(page).lstrip("P").isdigit() else 0
            if 1 <= number <= len(pages):
                refs.append(pages[number - 1])
    return refs


def _main_decks(data: LectureCache, tree: Sequence[KnowledgePoint],
                decks: dict[int, tuple[int, str]]) -> dict[int, tuple[int, str]]:
    """每一讲用得最多的课件；用得最多的那份没有章号（整门课的总课件）时不算。"""
    main = {}
    for lecture_id in {a.lecture_id for kp in tree for a in kp.appearances}:
        used = Counter(ref.material_id for ref in data.note_pages(lecture_id)).most_common(1)
        if used and used[0][0] in decks:
            main[lecture_id] = decks[used[0][0]]
    return main
