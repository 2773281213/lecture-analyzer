"""「更多」最下面那一组：可做可不做的事。

不做也能照常看，所以只在「更多」里说，首页和看重点里一个字不提。每条写清楚做了会怎样、不做会怎样，
旁边是「以后不用提醒」。不用提醒按讲记：以后别的讲又有了同样的事，仍会说一次。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from ..exam_plans import ExamPlanStore, stale_note_lectures
from ..job_words import seq_words
from ..jobs import JobStore
from ..knowledge import CourseMemory
from ..library import Course, Lecture, Library
from ..pipeline.integrate import plan_rebuild
from .outdated import outdated_slides
from .views import notes_incomplete

REWRITE = "重写会换掉现在的笔记，有时会变少。确定吗？"
BUSY_KINDS = ("run", "rebuild")


@dataclass(frozen=True)
class Offer:
    """一件可做可不做的事。action 是提交地址；confirm 有字时，点了先问一句。"""

    title: str
    text: str
    button: str
    action: str
    tokens: tuple[str, ...]  # 点「以后不用提醒」时记下的，见 ui_state.dismiss
    fields: tuple[tuple[str, Any], ...] = ()
    confirm: str = ""


def course_offers(library: Library, course: Course, dismissed: Sequence[str]) -> list[Offer]:
    """这门课现在有哪些；正在整理的时候不说，做完了自然就没有了。"""
    if any(job.kind in BUSY_KINDS for job in JobStore(library).active_jobs(course)):
        return []
    stored = ExamPlanStore(library).get(course)
    plan = (stored.confirmed_fingerprint or "")[:12] if stored is not None else ""
    slides = outdated_slides(library, course)
    old = {lecture.id for lecture in slides}
    scored = [lecture for lecture in stale_note_lectures(library, course) if lecture.id not in old]
    chapters = plan_rebuild(library, CourseMemory(library), course, None)
    url, skip = f"/courses/{course.id}", set(dismissed)

    def left(kind: str, lectures: Sequence[Lecture], stamp: Callable[[Lecture], str]) -> dict[str, Lecture]:
        """还要提醒的讲：{记号: 讲}。笔记缺一段的不算：那一讲要先补上，另外有地方说。"""
        marks = {f"{kind}:{lecture.id}:{stamp(lecture)}": lecture for lecture in lectures if not notes_incomplete(library, lecture.id)}
        return {mark: lecture for mark, lecture in marks.items() if mark not in skip}

    offers = []
    if marks := left("plan", scored, lambda lecture: plan):
        offers.append(_rewrite(marks, "考试分值改过，{these}还是按旧分值写的。", f"{url}/exam-plan/renotes", ()))
    if marks := left("slides", slides, lambda lecture: ""):
        offers.append(_rewrite(marks, "课件换过，{these}里的页码还是旧课件的。", f"{url}/run", (("force", "slides"),)))
    if marks := left("chapters", chapters, lambda lecture: library.notes_time(lecture.id) or ""):
        offers.append(Offer("可以重新分一次章", f"{seq_words(list(marks.values()))}的笔记更新过，考点还按以前的分章排着。"
                            "现在照样能看，不分也行。重新分章不会改动笔记。", "重新分章", f"{url}/rebuild", tuple(marks)))
    return offers


def _rewrite(marks: dict[str, Lecture], why: str, action: str, fields: tuple[tuple[str, Any], ...]) -> Offer:
    lectures = list(marks.values())
    these = "这一讲" if len(lectures) == 1 else f"这 {len(lectures)} 讲"
    return Offer(f"{seq_words(lectures)}可以重写笔记", why.format(these=these) + "现在照样能看，不重写也行。重写会换掉现在的笔记，有时会变少。",
                 f"重写{these}", action, tuple(marks), (*fields, *(("lecture", lecture.id) for lecture in lectures)), REWRITE)
