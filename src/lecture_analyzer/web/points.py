"""一门课按某种排法、只看某个范围时，一共有哪些考点。首页和看重点都从这里取，两边写的个数才一样。

三种排法：ai 是 AI 整理好的那份，points 按章节，types 按题型。范围见 SCOPES；没选过时，按章节只看重点和强调过的，
另外两种看全部。老师说不考的不算在里面。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from urllib.parse import quote as url_quote

from ..handoff.sources import CourseSources
from ..handoff.store import HandoffStore
from ..knowledge import CourseMemory
from ..library import Course, Library
from ..pipeline.review import review_lecture_keys, study_level, will_be_tested
from ..ui_state import CourseState
from ..user_marks import seen_topics
from .ai_doc import Doc, build_doc, topic_key, topic_names
from .chapters import chapter_groups
from .review_page import STRESSED, Item, Section, review_view
from .views import kp_states

EXAM = 4  # 老师说会考的那一档，见 pipeline.review.study_level
_KEY = re.compile(r"(?:^|-)(k-\d+)$")
SCOPES = {"all": "全部", "exam": "老师说会考的", "key": "重点和强调过的", "unseen": "没看过的"}


@dataclass(frozen=True)
class Quote:
    """老师说到考试的一句话。"""

    text: str
    where: str  # 「第 3 讲」


@dataclass(frozen=True)
class Point:
    """一个考点：细格子上的一格，翻书时的一页。"""

    id: str  # 记「上次看到哪」用的；换一版内容，同一个考点还是它
    anchor: str  # 地址里 # 后面的部分
    name: str
    section: str  # 在哪一节；画细格子时按它分组
    level: int
    seen: bool
    quote: Quote | None = None  # 说到考试的那一句，没有就空着


@dataclass(frozen=True)
class Reading:
    """这门课现在看到哪了。"""

    view: str
    scope: str
    points: list[Point] = field(default_factory=list)  # 只有这个范围里的
    last: Point | None = None  # 上次看到的
    next: Point | None = None  # 接下来该看的；都看过了为空
    exam_left: list[Point] = field(default_factory=list)  # 老师说会考、还没看的；这种排法里全部的，不管现在只看哪些

    @property
    def total(self) -> int:
        return len(self.points)

    @property
    def seen(self) -> int:
        return sum(point.seen for point in self.points)

    @property
    def started(self) -> bool:
        return self.last is not None or self.seen > 0


def pick_view(library: Library, course: Course, state: CourseState) -> str:
    """现在该用哪种排法：上次用的；没用过时，有 AI 整理好的先看它，没有就按章节。"""
    if state.view and (state.view != "ai" or has_ai(library, course)):
        return state.view
    return "ai" if has_ai(library, course) else "points"


def has_ai(library: Library, course: Course) -> bool:
    return bool(HandoffStore(library).results(course))


def pick_scope(view: str, state: CourseState, points: Sequence[Point] = ()) -> str:
    """只看哪些：上次选的；没选过时按章节只看重点和强调过的，另外两种看全部。

    选的那个范围里现在一个都没有（都看过了、换过一版内容），就看全部，不能打开是空的。
    """
    chosen = state.scope.get(view, "")
    if chosen in SCOPES:
        return chosen if not points or any(in_scope(point, chosen) for point in points) else "all"
    return "key" if view == "points" and any(in_scope(point, "key") for point in points) else "all"


def in_scope(point: Point, scope: str) -> bool:
    if point.level == 0:  # 老师说不考的，哪个范围都不放
        return False
    return {"exam": point.level >= EXAM, "key": point.level >= STRESSED, "unseen": not point.seen}.get(scope, True)


def reading(library: Library, course: Course, state: CourseState) -> Reading:
    """这门课在上次用的排法和范围里，有哪些考点、看到哪、接下来看哪个。"""
    view = pick_view(library, course, state)
    return read_on(view, state, course_points(library, course, view))


def read_on(view: str, state: CourseState, everything: Sequence[Point]) -> Reading:
    """everything 是这种排法里的全部考点。首页和看重点都用这一份算「接下来该看的」。"""
    scope = pick_scope(view, state, everything)
    points = [point for point in everything if in_scope(point, scope)]
    at = find_point(everything, state.at.get(view, ""))
    last = everything[at] if at >= 0 and in_scope(everything[at], scope) else None
    # 上次那个还没看完就接着看它；看完了、或者不在这个范围里，就从它往后找，后面都看过了再从头找
    ahead = [*everything[at:], *everything[:at]] if at >= 0 else everything
    return Reading(view, scope, points, last, next((point for point in ahead if in_scope(point, scope) and not point.seen), None),
                   [point for point in everything if in_scope(point, "exam") and not point.seen])


def type_point_id(question_type: str, key: int) -> str:
    """按题型时，同一个考点可能在两种题型里：连题型一起记，才知道看到的是哪一处。"""
    return f"{question_type}-k-{key}"


def find_point(points: Sequence[Point], at: str) -> int:
    """记着的那一个现在是第几个，找不到是 -1。

    以前按题型只记了考点编号；记过以后也可能改放到别的题型了：这两种都认那个考点第一次出现的地方。
    """
    exact = next((i for i, point in enumerate(points) if point.id == at), -1)
    if exact >= 0 or not (key := _KEY.search(at)):
        return exact
    return next((i for i, point in enumerate(points) if (found := _KEY.search(point.id)) and found[1] == key[1]), -1)


def back_link(course: Course, state: CourseState, usual: str) -> str:
    """临时看一眼的时候，「回到刚才看的」去哪：上次用的排法里看到的那一个。还没看过的课没有「刚才」。"""
    at = state.at.get(usual, "")
    return f"/courses/{course.id}/review?mode={usual}&keep=1#{url_quote(at)}" if at else ""


def tally(library: Library, course: Course, state: CourseState) -> tuple[str, int, int]:
    """首页上的小书只要个数，不用知道每个考点是什么：（范围, 一共几个, 看过几个）。和 reading 数出来的一样，只是快。"""
    view = pick_view(library, course, state)
    if view == "ai" and pick_scope(view, state) == "all":
        seen = {topic_key(name) for name in seen_topics(library, course.id)}
        keys = [topic_key(name) for name in topic_names(HandoffStore(library).results(course)[0].content_md)]
        return "all", len(keys), sum(key in seen for key in keys)
    found = reading(library, course, state)
    return found.scope, found.total, found.seen


def course_points(library: Library, course: Course, view: str) -> list[Point]:
    """这种排法里的全部考点，按翻的先后；包括老师说不考的（level 是 0）。"""
    if view == "ai":
        results = HandoffStore(library).results(course)
        if not results:
            return []
        shown = results[0]
        return ai_points(library, course, build_doc(shown.title, shown.content_md, shown.check, CourseSources(library, course)))
    return _type_points(library, course) if view == "types" else _chapter_points(library, course)


def ai_points(library: Library, course: Course, doc: Doc) -> list[Point]:
    seen = {topic_key(name) for name in seen_topics(library, course.id)}
    found = []
    for section in doc.sections:
        for topic in section.topics:
            said = [hint for hint in topic.hints if hint.get("words") and hint.get("strong", True)] if topic.level == EXAM else []
            quote = Quote(said[0]["words"]["meaning"] or said[0]["words"]["quote"], f"第 {said[0].get('seq')} 讲") if said else None
            found.append(Point(topic.key, topic.id, topic.name, section.id, topic.level, topic.key in seen, quote))
    return found


def _chapter_points(library: Library, course: Course) -> list[Point]:
    states = kp_states(library, course)
    by_key = {kp.key: state for kp, _, state in states}
    names = {kp.key: kp.name for kp, _, _ in states}
    in_review = review_lecture_keys(library, course)
    quotes: dict[int, Quote] = {}
    for signal in CourseMemory(library).history_signals(course):
        if signal.key in names and will_be_tested(signal.type, signal.strength, names[signal.key]):
            quotes.setdefault(signal.key, Quote(signal.meaning or signal.quote, f"第 {signal.seq} 讲"))
    return [Point(f"k-{kp.key}", f"k-{kp.key}", kp.name, f"{number}",
                  study_level(by_key[kp.key].priority, kp.key in quotes, kp.key in in_review), by_key[kp.key].reviewed,
                  quotes.get(kp.key))
            for number, group in enumerate(chapter_groups(library, course, [kp for kp, _, _ in states]))
            for kp in group.points]


def _type_points(library: Library, course: Course) -> list[Point]:
    view = review_view(library, course, mode="types")
    seen = set(view["seen"])

    def point(item: Item, section: Section) -> Point:
        told = item.entry.told
        quote = Quote(told[0].get("meaning") or told[0]["quote"], f"第 {told[0]['seq']} 讲") if told else None
        # 合成的大题要每个组成都看过才算看过，和答题卡一样
        return Point(type_point_id(section.name, item.entry.key), item.anchor, item.entry.name, section.anchor, item.entry.level,
                     all(key in seen for key in item.keys), quote)

    return [point(item, section) for section in view["sections"] for item in section.items]


def view_sizes(library: Library, course: Course, known: dict[str, int]) -> dict[str, int]:
    """目录最上面三种排法各有几个考点；known 是已经数过的。没有 AI 整理好的就没有 ai 这一项。"""
    sizes = dict(known)
    if "ai" not in sizes and (results := HandoffStore(library).results(course)):
        sizes["ai"] = len(topic_names(results[0].content_md))
    for view in ("points", "types"):
        if view not in sizes:
            sizes[view] = sum(point.level > 0 for point in course_points(library, course, view))
    return sizes
