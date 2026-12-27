"""哪些内容旧了：课件换过的讲、写好以后又有改动的考前报告。首页、课程页、一讲页、报告页用同一套判断。"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from ..exam_plans import ExamPlanStore
from ..job_words import FINISHED
from ..library import Course, Lecture, Library
from ..materials import PAGE_KINDS, MaterialStore
from ..reports import StoredReport


def slides_changed(course: Course, lecture: Lecture, has_pages: bool) -> bool:
    """笔记写好以后课件换过：匹配课件那一步被清掉了，或者当时还没有课件、现在有了。"""
    if course.slides == "none" or not has_pages or lecture.step_state("extract") != "done":
        return False
    state = lecture.step_state("slides")
    return state not in FINISHED or state == "skipped"


def has_slide_pages(library: Library, course: Course) -> bool:
    return bool(MaterialStore(library).list(course, PAGE_KINDS))


def outdated_slides(library: Library, course: Course) -> list[Lecture]:
    has_pages = has_slide_pages(library, course)
    return [lecture for lecture in library.lectures(course) if slides_changed(course, lecture, has_pages)]


def report_changes(library: Library, course: Course, report: StoredReport) -> str:
    """报告写好以后变了什么（「有 2 讲笔记更新过」「题型分值改过」）；没变就是空字符串。"""
    times = {x.seq: time for x in library.lectures(course) if (time := library.notes_time(x.id))}
    chosen = set(report.params.get("lectures") or [])
    whole = not chosen or all(seq in chosen for seq, time in times.items() if time <= report.created_at)
    newer = sum(time > report.created_at and (whole or seq in chosen) for seq, time in times.items())
    changes = [f"有 {newer} 讲笔记更新过"] if newer else []
    if _plan_changed(library, course, report.result):
        changes.append("题型分值改过")
    return "，".join(changes)


def _plan_changed(library: Library, course: Course, result: Mapping[str, Any]) -> bool:
    """只比报告里存着的题型表：没有按题型分组的旧报告、现在不设题型的课都不算。"""
    if course.exam_plan != "confirmed" or "plan_table" not in result:
        return False
    stored = ExamPlanStore(library).get(course)
    if stored is None or stored.plan is None or stored.plan.fingerprint() != stored.confirmed_fingerprint:
        return False  # 有改动还没保存生效：报告对应的仍是现在生效的那一份
    now = [{"name": t.name, "count": t.count, "points_each": t.points_each, "total_points": t.total_points}
           for t in stored.plan.question_types]
    return _amounts(now) != _amounts(result["plan_table"])


def _amounts(rows: Sequence[Mapping[str, Any]]) -> list[tuple[Any, ...]]:
    return [(row.get("name"), *(float(row.get(key) or 0) for key in ("count", "points_each", "total_points")))
            for row in rows]
