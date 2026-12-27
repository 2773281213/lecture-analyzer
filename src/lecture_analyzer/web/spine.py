"""书脊、「更多」和「换一本」要用的数据：有哪些课、考试还有几天、正在做什么、可做可不做的有哪些。

课内每一页都要，所以只读最少的几张表。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from ..handoff.store import HandoffStore
from ..jobs import Job, JobStore
from ..job_words import STEP_WORDS, remaining
from ..library import Course, Library
from ..materials import MaterialStore
from ..pipeline.run import STEP_LABELS
from ..ui_state import load_ui
from ..user_marks import exam_dates
from .book_cover import cover_ids
from .offers import Offer, course_offers

# 正在做的事写成一句话；和处理记录里的任务名不同，这里说的是「在干什么」
_DOING = {
    "run": "正在整理录音", "rebuild": "正在给考点分章", "exam_plan": "正在找老师说的考试安排",
    "import_material": "正在加课件", "process_material": "正在认课件里的字", "download_models": "正在下载录音转文字要用的文件",
    "report": "正在写考前报告", "review": "正在写讲义", "qa": "正在回答问题", "handoff_import": "正在核对 AI 整理好的资料",
}
# 整理一讲的每一步；{n} 是第几讲
_STEP_DOING = {
    "media": "正在读第 {n} 讲的录音", "transcribe": "正在把第 {n} 讲转成文字", "slides": "正在给第 {n} 讲找课件",
    "extract": "正在写第 {n} 讲的笔记", "validate": "正在核对第 {n} 讲里老师的话", "integrate": "正在给第 {n} 讲的考点分章",
    "book": "正在收好第 {n} 讲",
}
SORT_LABELS = {"exam": "先考的在前", "recent": "最近有动静的在前", "name": "按课名", "custom": "自己排"}
QUIET_KINDS = ("qa", "handoff_import")  # 自己的页面会显示结果，做完不另外弹提示
_LECTURE = re.compile(r"第 (\d+) 讲")
_COUNT = re.compile(r"(\d+)\s*/\s*(\d+)")


def today() -> date:
    return date.today()


def days_label(day: date) -> str:
    """离考试还有几天的说法。"""
    left = (day - today()).days
    if left < 0:
        return "考完了"
    return {0: "今天考", 1: "明天考", 2: "后天考"}.get(left, f"还有 {left} 天")


def exam_state(day: date | None) -> str:
    """「更多」里考试那一行右边写的。"""
    return f"{day.month} 月 {day.day} 日考" if day else "还没填日期"


def course_note(day: date | None, lectures: int) -> str:
    """「换一本」里每门课右边写的：还没考的写还有几天，其他的写几讲。"""
    return days_label(day) if day is not None and day >= today() else f"{lectures} 讲"


@dataclass(frozen=True)
class CourseMenu:
    """「更多」里「这门课」那一组写在右边的几个字，和最下面可做可不做的。"""

    exam: str
    slides: int
    has_ai: bool
    offers: list[Offer]


def spine(library: Library, data_dir: Path, course: Course | None = None) -> dict[str, Any]:
    """书脊和几个抽屉要用的；course 是现在翻开的那门课，课外的页面没有。"""
    state = load_ui(data_dir)
    courses = library.courses()
    covers = cover_ids(data_dir, courses, state)
    lectures = dict(library.conn.execute("SELECT course_id, COUNT(*) FROM lecture GROUP BY course_id").fetchall())
    exams = exam_dates(library)
    menu = None
    if course is not None:
        menu = CourseMenu(exam=exam_state(exams.get(course.id)),
                          slides=len(MaterialStore(library).list(course)), has_ai=bool(HandoffStore(library).results(course)),
                          offers=course_offers(library, course, state.dismissed))
    return {
        "courses": [{"id": item.id, "name": item.name, "cover": covers[item.id],
                     "note": course_note(exams.get(item.id), lectures.get(item.id, 0))} for item in courses],
        "cover": covers.get(course.id, "") if course else "", "menu": menu, "flags": state.flags, "sort": state.sort, **now_info(library),
    }


def now_info(library: Library) -> dict[str, Any]:
    """书脊上那一句：正在做的优先；没有在做、但有停下来没做完的，就说停下了；点它到处理记录里的那一条。"""
    store = JobStore(library)
    active = store.active_jobs()
    ids = [job.id for job in active if job.kind not in QUIET_KINDS]
    if active:
        doing_now = next((job for job in active if job.state == "running"), active[0])
        return {"now": now_text(active), "stop": False, "href": f"/jobs#job-{doing_now.id}", "watch": ids,
                "course": doing_now.course_id or 0}
    stopped = _stopped_job(library, store)
    if stopped is None:
        return {"now": "", "stop": False, "href": "/jobs", "watch": ids, "course": 0}
    return {"now": "停下了，等你处理", "stop": True, "href": f"/jobs#job-{stopped.id}", "watch": ids,
            "course": stopped.course_id or 0}


def _stopped_job(library: Library, store: JobStore) -> Job | None:
    for course in library.courses():
        job = store.last_of_kind(course, "run")
        if job is not None and (job.paused or (job.state == "failed" and remaining(library, job))):
            return job
    return None


def now_text(active: Sequence[Job]) -> str:
    """正在做什么、做到哪了；没有在做的返回空字符串。"""
    job = next((item for item in active if item.state == "running"), None)
    if job is None:
        return f"{len(active)} 件事在排队" if active else ""
    others = f"（还有 {len(active) - 1} 件）" if len(active) > 1 else ""
    return doing(job) + others


def lecture_step(progress: str) -> tuple[int, str]:
    """进度文字说的是第几步、在干什么；看不出来时返回 (0, "")。"""
    step = next((key for key, label in STEP_LABELS.items() if f"「{label}」" in progress), None)
    if step is None and "转写" in progress:
        step = "transcribe"
    return (list(STEP_LABELS).index(step) + 1, STEP_WORDS[step]) if step else (0, "")


def step_words(step: str) -> str:
    """处理的一步叫什么（「听写」「写笔记」），不出现内部名字。"""
    return STEP_WORDS.get(step, step)


def doing(job: Job) -> str:
    text = _DOING.get(job.kind, f"正在{job.label}")
    lecture, count = _LECTURE.search(job.progress), _COUNT.search(job.progress)
    if job.kind == "run" and lecture:
        index, _ = lecture_step(job.progress)
        return (_STEP_DOING[list(STEP_LABELS)[index - 1]] if index else "正在整理第 {n} 讲").format(n=lecture[1])
    return text + (f"，{count[1]} / {count[2]}" if count else "")
