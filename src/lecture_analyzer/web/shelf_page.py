"""首页的书架：现在最该看的那门课最大，其他课站在旁边；还有保存考试日期。

谁最大：停下来等人的 → 考试最近的 → 上次看的 → 最近有动静的。
首页写的「一共几个、看过几个」，就是点进去那种排法、那个范围的个数（points.py）。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from ..config import AppConfig
from ..jobs import Job, JobStore
from ..library import Course, Lecture, Library
from ..ui_state import SORTS, CourseState, UiState, load_ui, save_sort
from ..user_marks import exam_dates, parse_exam_date, set_exam_date
from .book_cover import cover_ids
from .course_page import HEAVY_KINDS, Todo, waiting_todo, waiting_token
from .forms import flash, library_of, read_form, redirect
from .points import Reading, reading, tally
from .rendering import cn_date
from .spine import course_note, days_label, doing, exam_state, today
from .themes import keep_theme

router = APIRouter()
SOON_DAYS = 7  # 离考试不到这么多天，书上夹一张纸条
FILTER_FROM = 9  # 课多到这个数才出现「找一门课」
FIRST_TIER = 3  # 课多到摆不下一层时，第一层放大书和两本小的
ONE_TIER = 4  # 这么多门以内，一层摆下
TIER = 4  # 往下每一层放几本
MAX_CELLS = 60  # 超过这么多个考点，细格子换成一条进度条


@dataclass
class Book:
    """书架上的一本。小书只有个数；大书（big）另外有看到哪、下一个是什么。"""

    course: Course
    cover: str
    lectures: list[Lecture]
    exam: date | None = None
    doing: str = ""  # 「正在写第 8 讲的笔记」
    stopped: Todo | None = None
    token: str = ""  # 点「先不管它」时记下的
    scope: str = "all"
    total: int = 0
    seen: int = 0
    big: Reading | None = None
    lecture_cells: list[str] = field(default_factory=list)  # 正在整理时一讲一格：on 做好了，busy 正在做

    @property
    def upcoming(self) -> bool:
        return self.exam is not None and self.exam >= today()

    @property
    def days(self) -> int:
        return (self.exam - today()).days if self.exam else 0

    @property
    def slip_note(self) -> str:
        """7 天内考试的，书上夹的那张纸条。"""
        if not self.upcoming or self.days > SOON_DAYS:
            return ""
        return {0: "今天考试", 1: "明天考试", 2: "后天考试"}.get(self.days, f"{self.days} 天后考试")

    @property
    def exam_label(self) -> str:
        return days_label(self.exam) if self.upcoming else ""

    @property
    def duration_ms(self) -> int:
        return sum(lecture.duration_ms or 0 for lecture in self.lectures)

    @property
    def teacher(self) -> str:
        """「病毒学老师」；英文课名和后面的字之间空一格。"""
        name = self.course.name
        return f"{name}{' ' if name[-1:].isascii() else ''}老师"

    @property
    def activity(self) -> str:
        return max((lecture.last_activity for lecture in self.lectures), default="")

    @property
    def finished(self) -> bool:
        """每一讲都整理好了。整理好了却没有考点，多半是只有例题的习题课。"""
        return bool(self.lectures) and all(lecture.step_state("book") == "done" for lecture in self.lectures)

    @property
    def ready(self) -> int:
        return sum(cell == "on" for cell in self.lecture_cells)

    @property
    def unit(self) -> str:
        """数的是什么：只看重点时叫重点，其他叫考点。"""
        return {"key": "重点", "exam": "会考的考点"}.get(self.scope, "考点")

    @property
    def url(self) -> str:
        """点封面去哪：大书和实心按钮去同一个地方，就是接下来该看的那一个。"""
        home = f"/courses/{self.course.id}"
        if not self.total:
            return home if self.lectures else f"/add?course={self.course.id}"
        if self.big is None:
            return f"{home}/review"
        point = self.big.next or (self.big.points[0] if self.big.points else None)
        return f"{home}/review?mode={self.big.view}&keep=1" + (f"#{point.anchor}" if point else "")

    @property
    def cells(self) -> list[tuple[bool, bool]]:
        """细格子：（前面要不要空一点, 看过没有）；太多时为空，换成进度条。"""
        points = self.big.points if self.big else []
        if len(points) > MAX_CELLS:
            return []
        return [(i > 0 and point.section != points[i - 1].section, point.seen) for i, point in enumerate(points)]

    @property
    def exam_url(self) -> str:
        """右上角「老师说会考的，还有几个没看」去哪：同一种排法，只看老师说会考的。只是临时看一眼，不改原来看到哪。"""
        return f"/courses/{self.course.id}/review?mode={self.big.view}&scope=exam" if self.big else ""


@router.get("/", response_class=HTMLResponse)
def shelf(request: Request, sort: str = "") -> HTMLResponse:
    cfg: AppConfig = request.app.state.cfg
    keep_theme(request)  # 以前就选好了、还没记过的，打开首页时补上
    if sort in SORTS:  # 以前的地址：排法写在地址里
        save_sort(cfg.data_dir, sort)
    with library_of(request) as library:
        context = shelf_view(library, cfg)
    return request.app.state.templates.TemplateResponse(request, "shelf.html", context)


def shelf_view(library: Library, cfg: AppConfig) -> dict[str, Any]:
    state = load_ui(cfg.data_dir)
    courses, dates = library.courses(), exam_dates(library)
    covers = cover_ids(cfg.data_dir, courses, state)
    active = _busy_jobs(library)
    books = [_book(library, cfg, course, covers[course.id], dates.get(course.id), active.get(course.id)) for course in courses]
    big = _biggest(books, state)
    for book in books:
        _count(library, book, _home_state(state, book.course), full=book is big)
    rest = [book for book in _sorted(books, state.sort) if book is not big]
    beside = FIRST_TIER - 1 if len(books) > ONE_TIER else len(rest)
    return {
        "big": big, "beside": rest[:beside], "tiers": [rest[i:i + TIER] for i in range(beside, len(rest), TIER)],
        "everything": _sorted(books, state.sort) if len(books) >= FILTER_FROM else [],
        "waits": big is not None and big.stopped is not None and big.token not in state.later,
    }


def _home_state(state: UiState, course: Course) -> CourseState:
    """上次只看「没看过的」时，首页按全部来数：看过的不能从格子里消失。

    要写明是全部，不能直接去掉：按章节没选过时只看重点，停在不是重点的那一个就找不到了。
    """
    found = state.course(course.id)
    return replace(found, scope={view: "all" if scope == "unseen" else scope for view, scope in found.scope.items()})


def _busy_jobs(library: Library) -> dict[int, Job]:
    """每门课正在做的那件事；都在排队时是排在最前面的。"""
    jobs: dict[int, Job] = {}
    for job in JobStore(library).active_jobs():
        if job.course_id is not None and job.kind in HEAVY_KINDS and (job.course_id not in jobs or job.state == "running"):
            jobs[job.course_id] = job
    return jobs


def _book(library: Library, cfg: AppConfig, course: Course, cover: str, exam: date | None, job: Job | None) -> Book:
    book = Book(course, cover, library.lectures(course), exam)
    if job is not None:
        book.doing = doing(job) if job.state == "running" else "排着队，轮到了就开始"
        if job.kind == "run":
            now = next((x.id for x in book.lectures if job.progress.startswith(f"第 {x.seq} 讲 ")), 0)
            book.lecture_cells = ["busy" if x.id == now else "on" if x.step_state("book") == "done" else "" for x in book.lectures]
    elif (todo := waiting_todo(library, course, cfg, book.lectures)) is not None:
        book.stopped, book.token = todo, waiting_token(library, course)
    return book


def _biggest(books: Sequence[Book], state: UiState) -> Book | None:
    waiting = [book for book in books if book.stopped is not None and book.token not in state.later]
    soon = [book for book in books if book.upcoming]
    if waiting:
        return max(waiting, key=lambda book: book.activity)
    if soon:  # 几门同一天考时，取排在前面的
        return min(soon, key=lambda book: book.exam or date.max)
    last = next((book for book in books if book.course.id == state.last_course), None)
    return last or max(books, key=lambda book: book.activity, default=None)


def _count(library: Library, book: Book, state: CourseState, full: bool) -> None:
    if full:
        book.big = reading(library, book.course, state)
        book.scope, book.total, book.seen = book.big.scope, book.big.total, book.big.seen
    else:
        book.scope, book.total, book.seen = tally(library, book.course, state)


def _sorted(books: Sequence[Book], sort: str) -> list[Book]:
    if sort == "recent":
        return sorted(books, key=lambda book: book.activity, reverse=True)
    if sort == "name":
        return sorted(books, key=lambda book: book.course.name)
    if sort == "exam":  # 没填日期和已经考完的排在后面，彼此之间仍按自己排的顺序
        return sorted(books, key=lambda book: book.exam or date.max if book.upcoming else date.max)
    return list(books)


# ---------- 考试日期 ----------


@router.post("/courses/{course_id}/exam-date")
async def save_exam_date(request: Request, course_id: int) -> Response:
    """exam_date 写成 2026-12-24；留空表示清掉。back=course 时回到课程页的「考试」，否则回首页。

    课程页的脚本在后台交上来（Accept: application/json），回的是页面上要换的几处字：正在改的分数不能因为填日期没了。
    """
    form = await read_form(request)
    text = form.get("exam_date", "").strip()
    day = parse_exam_date(text) if text else None
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        set_exam_date(library, course_id, day)
        lectures = len(library.lectures(course))
    told = f"{course.name}：{day.month} 月 {day.day} 日考试，{days_label(day)}" if day else f"已清掉{course.name}的考试日期"
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"value": day.isoformat() if day else "", "day": cn_date(day) if day else "",
                             "left": days_label(day) if day else "", "menu": exam_state(day),
                             "note": course_note(day, lectures), "message": told})
    flash(request, told)
    return redirect(f"/courses/{course_id}#exam-plan" if form.get("back") == "course" else "/")
