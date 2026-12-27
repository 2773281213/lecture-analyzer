"""「只印一部分」存成 Word 或 Markdown：哪一节、只要会考的。

挑考点用的是看重点那一页自己的分节和分档（review_page、ai_doc、points.in_scope），所以存下来的和页面上选的、
直接打印出来的是同一批。整份的不走这里，内容和以前一样。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from fastapi import HTTPException

from ..handoff.importer import checked_markdown, final_markdown
from ..handoff.sources import CourseSources
from ..handoff.store import HandoffResult
from ..library import Course, Library, safe_name
from ..pipeline.review import render_review_markdown, review_book
from ..pipeline.review_types import render_type_review_markdown, type_review_book
from .ai_doc import Doc, build_doc
from .points import SCOPES, Point, ai_points, in_scope
from .review_page import Section, review_view

INTRO = "s-0"  # AI 整理好的那份最前面的几句话，页面上叫「写在前面」


def is_part(which: str, part: str) -> bool:
    """选的是不是一部分；都没选就是整份。认不出的范围当没选。"""
    return bool(part) or (which in SCOPES and which != "all")


def _title(section: str, which: str) -> str:
    """「选择题，老师说会考的」：写在标题里。文件名用同样的话。"""
    return "，".join(filter(None, (section, SCOPES[which] if which in SCOPES and which != "all" else "")))


def _stem(course: Course, title: str) -> str:
    return "-".join([safe_name(course.name), *(safe_name(name) for name in title.split("，"))])


def _missing(section: bool = False) -> HTTPException:
    return HTTPException(404, "没有找到这一节，回去刷新一下再选" if section else "这一部分里一个考点都没有，换个范围再存")


# ---------- 按章节、按题型 ----------


def review_part(library: Library, course: Course, mode: str, which: str, part: str, said: bool) -> tuple[str, str]:
    """返回（正文, 文件名主干）。part 是页面上那一节的编号，按题型时也认题型的名字。"""
    view = review_view(library, course, mode=mode)
    sections: list[Section] = view["sections"]
    if part:
        sections = [section for section in sections if part in (section.anchor, section.name)]
        if not sections:
            raise _missing(section=True)
    seen = set(view["seen"])

    def wanted(section: Section) -> set[int]:
        return {item.entry.key for item in section.items
                if which not in SCOPES or which == "all"
                or in_scope(Point("", "", "", "", item.entry.level, all(key in seen for key in item.keys)), which)}

    keys = {section.name if mode == "types" else section.anchor: wanted(section) for section in sections}
    if not any(keys.values()):
        raise _missing()
    first = sections[0]
    title = _title(" ".join(filter(None, (first.label, first.name))) if part else "", which)
    if mode == "types":
        markdown = _types(library, course, keys, title, said, scoped=which in SCOPES and which != "all")
    else:
        every = set().union(*keys.values())
        chapters = [replace(chapter, entries=[entry for entry in chapter.entries if entry.key in every])
                    for chapter in review_book(library, course)]
        markdown = render_review_markdown(course, [chapter for chapter in chapters if chapter.entries],
                                          focus_only=which == "key", title=title, said=said)
    return markdown, _stem(course, title)


def _types(library: Library, course: Course, keys: dict[str, set[int]], title: str, said: bool, *, scoped: bool) -> str:
    """keys 是每种题型留下哪几个；只要会考的这类范围里，「其余候选知识点」也不列。"""
    book = type_review_book(library, course)
    groups = [replace(group, entries=[entry for entry in group.entries if entry.key in keys[group.question_type]],
                      extra_entries=[] if scoped else group.extra_entries)
              for group in book.groups if keys.get(group.question_type)]
    return render_type_review_markdown(course, replace(book, groups=groups), title=title, said=said)


# ---------- AI 整理好的 ----------


def result_part(library: Library, course: Course, result: HandoffResult, checked: bool, which: str, part: str) -> tuple[str, str]:
    """AI 整理好的那份只留一部分：按行挑，留下的每一行都是原文。"""
    sources = CourseSources(library, course)
    doc = build_doc(result.title, result.content_md, result.check, sources)
    section = next((section for section in doc.sections if section.id == part), None)
    if part and section is None and not (part == INTRO and doc.intro):
        raise _missing(section=True)
    keep = _kept_lines(doc, {point.anchor for point in ai_points(library, course, doc) if in_scope(point, which)}
                       if which in SCOPES and which != "all" else None, part)
    if keep is None:
        raise _missing()
    title = _title(section.title if section else "写在前面" if part else "", which)
    body = checked_markdown(result, sources, keep) if checked else final_markdown(result, keep)
    return f"# {course.name} · {title}\n\n{body}", _stem(course, title) + ("-核对版" if checked else "")


def _kept_lines(doc: Doc, chosen: set[str] | None, part: str) -> Callable[[int], bool] | None:
    """哪几行要留下：选中的考点，和它们那一节的标题、开头。chosen 为空表示那一节全要；一行都没有时返回空。"""
    starts: list[tuple[int, bool]] = [(1, part == INTRO and chosen is None)]  # 从第几行起，要不要
    for section in doc.sections:
        here = part in ("", section.id)
        topics = [(topic.line, here and (chosen is None or topic.id in chosen)) for topic in section.topics]
        starts += [(section.line, here and (chosen is None or any(on for _, on in topics)))] if section.line else []
        starts += topics
    if not any(on for _, on in starts):
        return None
    first_line = doc.title_line

    def keep(number: int) -> bool:
        return number != first_line and [on for start, on in starts if start <= number][-1]

    return keep
