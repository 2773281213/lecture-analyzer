"""网页各页面要展示的数据（书架、课程目录与知识点体系、讲的阅读页、资料、考前报告、后台任务）。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence

from ..books import lecture_media_type, media_type
from ..config import AppConfig, ConfigError
from ..config_edit import STEP_LABELS as CONFIG_STEP_LABELS
from ..job_runner import log_path
from ..jobs import Job, JobStore, lecture_blockers, material_blockers
from ..exam_plans import ExamPlanStore, has_allocation_rules, lecture_notes_stale, plan_has_unconfirmed_edits
from ..knowledge import CourseMemory, HistorySignal, KnowledgePoint, LectureCache
from ..library import CheckedSignal, Course, Lecture, Library, PageRef
from ..llm.base import HarnessChannel, ModelProfile
from ..locks import is_free, lecture_lock, material_lock
from ..materials import ITEM_KINDS, PAGE_KINDS, Material, MaterialStore
from ..pipeline.ingest import page_image
from ..pipeline.integrate import match_signal_note
from ..pipeline.materials import ITEM_TYPES, material_hits, stale_materials
from ..pipeline.organize import next_free_seq
from ..pipeline.review import (
    REVIEW_STALE_DAYS, CourseMaterial, PlannedChapter, ReviewEstimate, estimate_points_review, hit_view,
    kp_priority, ordered_quotes, quote_view, review_book_with_plan, review_state, signal_priority,
)
from ..pipeline.review_status import review_status_summary
from ..pipeline.review_types import (
    PlannedTypeGroup, TypeAssignmentPlan, estimate_classify, estimate_type_review, type_review_book_with_plan,
)
from ..pipeline.run import STEP_LABELS, STEPS
from ..pipeline.slides import describe_pages
from ..pipeline.report_render import plan_has_numbers, plan_rows, visible_groups
from ..reports import ReportStore
from ..render import RELATION_LABELS, ROLE_LABELS, SIGNAL_LABELS, display_aliases, first_time, group_by_chapter, signal_stats
from ..schemas import LectureNotes, Signal
from ..textnorm import demote_headings, normalize_zh, strip_lecture_prefix
from .exam_plan_page import plan_context

# 书脊颜色：按课程编号轮换，和样式表里的配色一致
SPINE_COLORS = ("#2f6f62", "#9a4a37", "#3d5a80", "#7a5c2e", "#5b4b8a", "#4f6d3a")
SORTS = {"custom": "自定义", "recent": "最近更新", "name": "名称"}


def spine_color(course: Course) -> str:
    return SPINE_COLORS[(course.id - 1) % len(SPINE_COLORS)]


def lecture_state(lecture: Lecture) -> tuple[str, str]:
    """一讲的整体状态：（样式名，中文说明）。"""
    for step in STEPS:
        if lecture.step_state(step) == "failed":
            return "failed", f"{STEP_LABELS[step]}失败"
    if lecture.step_state("integrate") == "stale":
        return "stale", "课程记忆待更新"
    if lecture.step_state("book") == "done":
        return "done", "已上架"
    if any(lecture.step_state(step) for step in STEPS):
        return "running", "处理中"
    return "pending", "待处理"


def progress(rows: Sequence[Any]) -> dict[str, int]:
    """复习进度：rows 里每项都有 reviewed 和 priority（课程页的知识点行、复习页的条目都适用）。"""
    return {
        "kp_total": len(rows),
        "kp_reviewed": sum(row.reviewed for row in rows),
        "key_total": sum(row.priority == 3 for row in rows),
        "key_reviewed": sum(row.priority == 3 and row.reviewed for row in rows),
        # 已复习但超过 REVIEW_STALE_DAYS 天没回顾的知识点（复习时间无法解析时不算）
        "kp_stale": sum(row.reviewed and (getattr(row, "review_days", None) or 0) > REVIEW_STALE_DAYS
                        for row in rows),
    }


# ---------- 书架 ----------


@dataclass
class ShelfBook:
    course: Course
    spine: str
    lectures: int
    duration_ms: int
    last_activity: str
    states: list[tuple[str, str, int]]  # （样式名，中文说明，讲数）
    kp_total: int
    kp_reviewed: int


def shelf_books(library: Library, sort: str) -> list[ShelfBook]:
    memory = CourseMemory(library)
    books = [_shelf_book(library, memory, course) for course in library.courses()]
    if sort == "recent":
        books.sort(key=lambda b: b.last_activity, reverse=True)
    elif sort == "name":
        books.sort(key=lambda b: b.course.name)
    return books


def _shelf_book(library: Library, memory: CourseMemory, course: Course) -> ShelfBook:
    lectures = library.lectures(course)
    states: dict[tuple[str, str], int] = {}
    for lecture in lectures:
        state = lecture_state(lecture)
        states[state] = states.get(state, 0) + 1
    tree = memory.tree(course)
    reviewed = library.reviewed_names(course.id)
    return ShelfBook(
        course=course,
        spine=spine_color(course),
        lectures=len(lectures),
        duration_ms=sum(lecture.duration_ms or 0 for lecture in lectures),
        last_activity=max((lecture.last_activity for lecture in lectures), default=""),
        states=[(key, label, count) for (key, label), count in states.items()],
        kp_total=len(tree),
        kp_reviewed=sum(is_reviewed(kp, reviewed) for kp in tree),
    )


def is_reviewed(kp: KnowledgePoint, reviewed: set[str]) -> bool:
    return bool(kp.norm_names & reviewed)


# ---------- 课程（书）页 ----------


@dataclass
class KPRow:
    kp: KnowledgePoint
    norm_name: str  # 记复习进度用的名称
    appearances: list[dict[str, Any]]  # 讲次、角色、跳转链接
    signals: list[tuple[str, int]]  # （信号类型中文名，条数）
    reviewed: bool
    priority: int  # 重要程度，见 review.kp_priority
    review_days: int | None = None  # 距上次复习几天；没有记录或时间无法解析时为空


def course_view(library: Library, course: Course, tag: str | None, cfg: AppConfig,
                fill_rules: bool = False) -> dict[str, Any]:
    tags = library.course_tags(course)
    lectures = library.lectures(course)
    chapters = _kp_chapters(library, course)
    materials = material_rows(library, course)
    ready = ready_profiles(cfg)
    costs = library.cost_summary(course)
    return {
        "unready_models": unready_models(cfg, ready),
        "materials": materials,
        "pending_materials": any(unfinished(row.material) for row in materials),
        "reports": ReportStore(library).list(course)[:20],
        "jobs": JobStore(library).recent(course),
        "active_jobs": JobStore(library).active_jobs(course),
        "next_seq": next_free_seq(library, course),
        "models": ready,
        "default_model": cfg.steps.get("report", ""),
        "all_lectures": lectures,
        "course": course,
        "spine": spine_color(course),
        "lectures": [(lecture, lecture_state(lecture), tags.get(lecture.id, [])) for lecture in lectures
                     if tag is None or tag in tags.get(lecture.id, [])],
        "all_tags": sorted({t for values in tags.values() for t in values}),
        "active_tag": tag,
        "chapters": chapters,
        "total_ms": sum(lecture.duration_ms or 0 for lecture in lectures),
        "costs": costs,
        "cost_calls": sum(row["calls"] for row in costs),
        "cost_usd": sum(row["cost_usd"] or 0.0 for row in costs),
        "has_cost_price": any(row["cost_usd"] is not None for row in costs),
        **progress([row for _, rows in chapters for row in rows]),
        **review_status(library, course, chapters),
        "review_pending": review_pending(library, course),
        **plan_context(library, course, cfg, fill_rules=fill_rules),
    }


def review_status(library: Library, course: Course, chapters: list[tuple[str, list[KPRow]]]) -> dict[str, Any]:
    """课程页「总复习」状态条：只读已生成讲义的键（不跑 review_book，不查是否过时），耗时可忽略。"""
    memory = CourseMemory(library)
    names = {chapter for chapter, _ in chapters}
    reviews = memory.reviews(course.id)
    return {
        "review_chapters_done": len(names & reviews.keys()),
        "review_chapters_stored": len(reviews),
        "review_chapters_total": len(names),
        "review_types_done": len(memory.type_reviews(course.id)),
        "review_has_type_map": memory.type_map(course.id) is not None,
    }


def review_pending(library: Library, course: Course) -> str:
    """课程页「总复习」入口旁的状态标记（与复习页共用的章节/主项题型/待归类汇总）。

    只反映讲义本身：章节 stale、主项题型 stale、待归类 -> 待更新；有缺章/缺主项题型 -> 待生成；
    仅旧格式 -> 可升级。方案未确认、笔记按旧方案整理在课程页各自独立提示，不混进这个标记。
    """
    return review_status_summary(library, course).label


@dataclass
class KPState:
    """一个知识点的复习状态与重要程度：不含转写时间戳，课程页与进度统计共用。"""

    priority: int  # 重要程度，见 review.kp_priority
    reviewed: bool
    review_days: int | None = None  # 距上次复习几天；没有记录或时间无法解析时为空


def course_progress(library: Library, course: Course) -> dict[str, int]:
    """计算一门课当前的知识点复习进度（供页面与无刷新勾选接口复用；不读转写片段算时间戳）。"""
    return progress([state for _, _, state in _kp_states(library, course)])


def _kp_states(
    library: Library, course: Course,
) -> list[tuple[KnowledgePoint, dict[str, Any], KPState]]:
    """逐个知识点算考点信号统计、复习状态与重要程度（不读转写片段，进度统计与课程页共用）。"""
    memory = CourseMemory(library)
    history = memory.history_signals(course)
    by_key: dict[int, list[HistorySignal]] = {}
    for signal in history:  # 先按知识点编号分组，避免每个知识点都遍历全课信号
        by_key.setdefault(signal.key, []).append(signal)
    stats = signal_stats(history)
    reviewed = library.reviewed_names(course.id)
    reviewed_times = library.reviewed_times(course.id)
    hits = material_hits(library, course)
    states: list[tuple[KnowledgePoint, dict[str, Any], KPState]] = []
    for kp in memory.tree(course):
        signals = by_key.get(kp.key, [])
        priority = kp_priority(signals, len({a.seq for a in kp.appearances}), hits.get(kp.key, []))
        reviewed_state, days, _ = review_state(kp, reviewed, reviewed_times)
        states.append((kp, stats.get(kp.key, {}), KPState(priority, reviewed_state, days)))
    return states


def _kp_chapters(library: Library, course: Course) -> list[tuple[str, list[KPRow]]]:
    """按章节分组的知识点体系。"""
    cache = LectureCache(library)
    states = _kp_states(library, course)
    rows = {kp.key: _kp_row(kp, stats, state, cache) for kp, stats, state in states}
    return [
        (chapter, [rows[kp.key] for kp in points])
        for chapter, points in group_by_chapter([kp for kp, _, _ in states])
    ]


def _kp_row(kp: KnowledgePoint, stats: dict[str, Any], state: KPState, data: LectureCache) -> KPRow:
    appearances = [
        {"seq": a.seq, "role": ROLE_LABELS.get(a.role, a.role), "lecture_id": a.lecture_id,
         "t": data.kp_time(a.lecture_id, a.note_index), "minutes": a.minutes}
        for a in kp.appearances
    ]
    signals = [(SIGNAL_LABELS.get(t, t), v["count"]) for t, v in stats.items()]
    return KPRow(kp, normalize_zh(kp.name), appearances, signals, state.reviewed, state.priority, state.review_days)


# ---------- 总复习页 ----------

# 按题型自测时的遮罩提示语（按 exam_plans.QUESTION_TYPES 代码映射，统一收口在一处）
TYPE_RECALL_LABELS: dict[str, str] = {
    "term": "想一想定义再看",
    "choice": "想一想关键结论与相近概念的区别再看",
    "fill": "想一想必背关键词与数值再看",
    "judge": "想一想关键限定条件与正确结论再看",
    "short": "想一想分点答案再看",
    "essay": "想一想答题提纲再看",
    "calculation": "想一想公式和步骤再看",
    "case": "想一想诊断与处理要点再看",
}


def review_view(library: Library, course: Course, focus: bool, mode: str = "points",
                selected_type: str = "", cfg: AppConfig | None = None) -> dict[str, Any]:
    """总复习页数据：mode 为 "types" 时按单题型页签展示，其余按章节；focus 为真时只看重点（★★ 及以上）。"""
    mode = "types" if mode == "types" else "points"
    active_jobs = JobStore(library).active_jobs(course)
    if mode == "types":
        book, material, assign_plan, planned = type_review_book_with_plan(library, course)
        # M7：主项或附录非空的题型都要在网页上可见；只有主项参与生成和待更新统计
        active_groups = [group for group in book.groups if group.entries or group.extra_entries]
        primary_groups = [group for group in book.groups if group.entries]
        active_type_count = len(active_groups)
        primary_type_count = len(primary_groups)
        missing_types = [group.question_type for group in primary_groups if group.state == "missing"]
        stale_types = [group.question_type for group in primary_groups if group.state == "stale"]
        upgradable_types = [group.question_type for group in primary_groups if group.state == "upgradable"]
        # upgradable 是「材料没变、只是旧格式」：算已生成，不算待更新（旧题型没有旧版兼容，只会是 stale）
        ready_type_count = sum(group.state in ("ready", "upgradable") for group in primary_groups)
        pending_type_count = len(missing_types) + len(stale_types)

        filtered_groups = [
            replace(group, entries=[entry for entry in group.entries if entry.priority >= 2], extra_entries=[])
            if focus else group
            for group in active_groups
        ]
        type_tabs = [
            {"name": group.question_type, "type_key": group.type_key,
             "count": len(shown.entries) if group.entries else len(group.extra_entries),
             "total": len(group.entries), "state": (group.state if group.entries else "ready"),
             "has_primary": bool(group.entries), "has_extra": bool(group.extra_entries),
             "extra_count": len(group.extra_entries), "has_record": group.state != "missing"}
            for group, shown in zip(active_groups, filtered_groups)
        ]
        # 题型名 → 页签序号（1 起）：页面上每个题型一套隐藏表单（gen-type-N / del-type-N），
        # 正文标题旁的按钮与管理列表的按钮都按题型名查到序号再绑定，避免「点第 1 行却提交正在看的题型」
        type_tab_index = {tab["name"]: index for index, tab in enumerate(type_tabs, start=1)}
        by_name = {group.question_type: group for group in filtered_groups}
        wanted = selected_type.strip()
        if wanted and wanted in by_name:
            current = by_name[wanted]
        else:
            # 未指定或题型不存在时，优先回退到当前 focus 下第一个有条目的题型
            current = next((group for group in filtered_groups if group.entries or group.extra_entries),
                           filtered_groups[0] if filtered_groups else None)
        chosen_name = current.question_type if current is not None else ""
        type_groups = [current] if (current is not None and (current.entries or current.extra_entries)) else []
        recall_label = TYPE_RECALL_LABELS.get(current.type_key, "想一想再看") if current is not None else "想一想再看"
        all_ready = active_type_count > 0 and pending_type_count == 0 and book.unclassified_pending == 0
        # 分成两个字段：库里已有按题型讲义（含当前页签看不到的残留旧记录）与只有自动归类缓存，
        # 影响范围不同，按钮文案和确认语要分开说（同一个请求里各查一次库）
        memory = CourseMemory(library) if library is not None else None
        has_stored_type_reviews = bool(
            ready_type_count or stale_types or (memory is not None and bool(memory.type_reviews(course.id)))
        )
        has_type_map = bool(book.classified > 0 or (memory is not None and memory.type_map(course.id) is not None))
        review_estimate, classify_estimate, selected_type_estimate = _type_estimates(
            cfg, course, material, assign_plan, planned, chosen_name, active_type_count,
            book.unclassified_pending, all_ready,
        )
        stored_record = ExamPlanStore(library).get(course) if library is not None else None
        stored_plan = stored_record.plan if stored_record is not None else None
        pause_notice = ("方案有未确认的修改，规则暂停生效，请点保存并确认"
                        if (has_allocation_rules(stored_plan)
                            and library is not None and plan_has_unconfirmed_edits(library, course)) else "")
        return {
            "course": course, "spine": spine_color(course), "mode": mode, "focus": focus,
            "active_jobs": active_jobs, "demote_headings": demote_headings,
            "display_aliases": display_aliases,
            **course_progress(library, course),
            "chapters": [], "chapter_numbers": {}, "generated": ready_type_count > 0, "stale": stale_types,
            "missing": [], "ready_count": 0, "pending_count": 0, "total_chapters": 0,
            "upgradable": [], "upgradable_types": upgradable_types,
            "has_stored_review": False, "has_stored_type_reviews": has_stored_type_reviews,
            "has_type_map": has_type_map,
            "type_book": book, "type_groups": type_groups, "type_tabs": type_tabs,
            "type_tab_index": type_tab_index,
            "selected_type": chosen_name, "active_type_count": active_type_count,
            "recall_label": recall_label,
            "allocation": book.allocation,
            "allocation_notice": pause_notice,
            "rule_reasons": tuple(
                reason for reason in book.rule_reasons
                if reason != pause_notice
            ),
            "missing_types": missing_types, "stale_types": stale_types,
            "primary_type_count": primary_type_count,
            "ready_type_count": ready_type_count, "pending_type_count": pending_type_count,
            "review_estimate": review_estimate, "classify_estimate": classify_estimate,
            "selected_type_estimate": selected_type_estimate, "chapter_estimates": {},
        }
    chapters, planned, system = review_book_with_plan(library, course)
    chapter_numbers = {chapter.chapter: index for index, chapter in enumerate(chapters, start=1)}
    missing = [chapter.chapter for chapter in chapters if chapter.state == "missing"]
    stale = [chapter.chapter for chapter in chapters if chapter.state == "stale"]
    upgradable = [chapter.chapter for chapter in chapters if chapter.state == "upgradable"]
    # upgradable 的讲义材料没变，只是旧格式：照常显示成已生成，单独提示「可以用新格式重写」，不算待更新
    ready_count = sum(chapter.state in ("ready", "upgradable") for chapter in chapters)
    pending_count = len(missing) + len(stale)

    total_chapters = len(chapters)
    all_ready = total_chapters > 0 and pending_count == 0
    has_stored_review = bool(
        ready_count or stale
        or (library is not None and bool(CourseMemory(library).reviews(course.id)))
    )
    review_estimate, chapter_estimates = _points_estimates(cfg, planned, system, all_ready)
    summary = progress([entry for chapter in chapters for entry in chapter.entries])
    if focus:
        chapters = [replace(chapter, entries=[entry for entry in chapter.entries if entry.priority >= 2])
                    for chapter in chapters]
        chapters = [chapter for chapter in chapters if chapter.entries]
    return {
        "course": course, "spine": spine_color(course), "mode": mode, "focus": focus,
        "active_jobs": active_jobs, "demote_headings": demote_headings,
        "display_aliases": display_aliases,
        **summary,
        "chapters": chapters, "chapter_numbers": chapter_numbers, "generated": ready_count > 0, "stale": stale,
        "missing": missing, "ready_count": ready_count, "pending_count": pending_count,
        "total_chapters": total_chapters,
        "upgradable": upgradable, "upgradable_types": [],
        "has_stored_review": has_stored_review,
        "has_stored_type_reviews": False, "has_type_map": False,
        "type_book": None, "type_groups": [], "type_tabs": [], "type_tab_index": {},
        "selected_type": "",
        "active_type_count": 0, "recall_label": "",
        "allocation": None, "allocation_notice": "", "rule_reasons": (),
        "missing_types": [], "stale_types": [],
        "ready_type_count": 0, "pending_type_count": 0,
        "review_estimate": review_estimate, "classify_estimate": None,
        "selected_type_estimate": "", "chapter_estimates": chapter_estimates,
    }


def _points_estimates(
    cfg: AppConfig | None, planned: Sequence[PlannedChapter], system: str, all_ready: bool,
) -> tuple[ReviewEstimate | None, dict[str, str]]:
    """按章节模式的顶部全量预估与各单章简短预估（直接复用 review_book_with_plan 的规划，不重复读库）。"""
    if cfg is None or not planned:
        return None, {}
    try:
        top = estimate_points_review(cfg, planned, system, include_ready=all_ready)
        per_chapter = {
            item.input.chapter: brief
            for item in planned
            if item.input.points and (brief := estimate_points_review(cfg, [item], system, include_ready=True).brief())
        }
        return (top if top.calls > 0 else None), per_chapter
    except ConfigError:
        return None, {}


def _type_estimates(
    cfg: AppConfig | None, course: Course, material: CourseMaterial | None,
    assign_plan: TypeAssignmentPlan | None, planned: Sequence[PlannedTypeGroup],
    chosen_name: str, active_type_count: int, unclassified_pending: int, all_ready: bool,
) -> tuple[ReviewEstimate | None, ReviewEstimate | None, str]:
    """按题型模式的顶部全量预估、仅归类预估与当前页签单题型简短预估（复用已算材料，不重复读库和打分）。"""
    if cfg is None or material is None or assign_plan is None or not material.tree:
        return None, None, ""
    try:
        top = estimate_type_review(cfg, course, planned, assign_plan, material, include_ready=all_ready)
        classify_est = (estimate_classify(cfg, course, assign_plan, material)
                        if unclassified_pending > 0 and active_type_count == 0 else None)
        selected_brief = ""
        if chosen_name:
            single = estimate_type_review(
                cfg, course, planned, assign_plan, material, only_type=chosen_name, include_ready=True,
            )
            selected_brief = single.brief()
        return (
            top if top.calls > 0 else None,
            classify_est if classify_est and classify_est.calls > 0 else None,
            selected_brief,
        )
    except ConfigError:
        return None, None, ""


# ---------- 讲（章）的阅读页 ----------


@dataclass
class KeySignal:
    """要显示的考点信号：绝对重点、次重点和例题。"""

    item: CheckedSignal  # 校验过的信号
    kp: int | None  # 本讲第几个知识点（从 1 数），没有对应时为 None
    priority: int  # 重要程度，见 review.signal_priority


def _job_names(jobs: Sequence[Job]) -> str:
    return "、".join(f"#{job.id} {job.label}" for job in jobs[:3])


def lecture_manage_state(library: Library, data_dir: Any, lecture: Lecture) -> dict[str, Any]:
    """这一讲现在能不能追加节、删除或移动：后台正在处理这一讲时都不行；有任务点名用到它时不能删除或移动。
    后台任务在处理别的讲时都可以（提交时还会再检查一次）。"""
    processing = not is_free(lecture_lock(data_dir, lecture.id))
    if processing:
        block = "这一讲正在后台处理，处理完（或在「后台任务」里暂停）后才能删除或移动"
    else:
        jobs = lecture_blockers(library, lecture)
        block = f"后台任务 {_job_names(jobs)} 完成（或取消）后才能删除或移动这一讲" if jobs else ""
    return {"lecture_processing": processing, "manage_block": block}


def material_delete_block(library: Library, data_dir: Any, course: Course, material: Material) -> str:
    """这份资料现在不能删除的原因（空表示可以）。"""
    if not is_free(material_lock(data_dir, material.id)):
        return "这份资料正在后台处理（识别、拆题或对应知识点），处理完（或在「后台任务」里暂停）后才能删除"
    jobs = material_blockers(library, course, material.id)
    return f"后台任务 {_job_names(jobs)} 完成（或取消）后才能删除这份资料" if jobs else ""


def lecture_view(library: Library, lecture: Lecture) -> dict[str, Any]:
    course = library.course_by_id(lecture.course_id)
    memory = CourseMemory(library)
    data = LectureCache(library)
    segments = data.segments(lecture.id)
    notes = data.notes(lecture.id)
    offsets = lecture.part_offsets()
    signals = library.signals(lecture.id)
    signal_kps = _signal_notes(memory, lecture, notes, [item.signal for item in signals])
    key_signals = _key_signals(signals, signal_kps)
    return {
        "course": course,
        "lecture": lecture,
        "notes": notes,
        "segments": segments,
        "signals": signals,
        "signal_kps": signal_kps,
        "key_signals": key_signals,
        "hidden_signals": len(signals) - len(key_signals),
        "media_kind": lecture_media_type(lecture),
        "parts": [
            {"src": f"/media/{lecture.id}/{part.part}", "offset": offset, "duration": part.duration_ms or 0,
             "video": media_type(part.media_path) == "video"}
            for part, offset in zip(lecture.parts, offsets)
        ],
        "total_ms": _continuous_total(lecture, offsets),
        "spine": spine_color(course),
        "time_of": lambda ids: first_time(ids, segments),
        "steps": [(STEP_LABELS[s], lecture.status.get(s, {})) for s in STEPS],
        "model": library.notes_model(lecture.id),
        "kp_links": _kp_links(memory, course, lecture, data),
        "references": _references(memory, lecture, notes, data),
        "memory_state": lecture.step_state("integrate"),
        "notes_stale": lecture_notes_stale(library, course, lecture),
        "tags": library.tags(lecture.id),
        "siblings": library.lectures(course),  # 侧栏的上一讲 / 下一讲和讲次列表
        "other_courses": [c for c in library.courses() if c.id != course.id],
        "active_jobs": JobStore(library).active_jobs(course),
        "page_materials": MaterialStore(library).list(course, PAGE_KINDS),
        **_slide_info(library, course, lecture),
    }


def _slide_info(library: Library, course: Course, lecture: Lecture) -> dict[str, Any]:
    """本讲对应的课件页，以及笔记里 P1、P2… 的出处和页面图片地址。"""
    store = MaterialStore(library)
    current = store.lecture_pages(lecture.id)
    titles = {m.id: m.title for m in store.list(course)}
    refs = library.note_pages(lecture.id)
    links = {
        index: {"url": page_url(ref), "label": label}
        for index, (ref, label) in enumerate(zip(refs, store.page_labels(refs)), start=1)
    }
    return {
        "matched_pages": describe_pages([page.ref for page in current], titles) if current else "",
        "matched_manual": bool(current) and current[0].source == "manual",
        "page_links": links,
    }


def page_url(ref: PageRef) -> str:
    return f"/materials/{ref.material_id}/pages/{ref.page_no}.png"


# ---------- 课程资料 ----------


@dataclass
class MaterialRow:
    material: Material
    digested: int  # 已识别的页数
    items: int
    stale: bool  # 题目与知识点的对应待更新
    same_as: int | None = None  # 同一类型、同一来源的另一份资料（多半是重复导入的）：留下的那份的编号


def same_source(materials: Sequence[Material]) -> dict[int, int]:
    """同一类型、同一来源导入了几份的资料：{编号: 留下的那份的编号}（以前中断后继续、重试导入任务会重复导入）。

    每组留一份：拆完页、识别完的优先，同样时留最早的；其余（含没拆完页的残缺资料）标出来，方便勾选删除。"""
    groups: dict[tuple[str, str], list[Material]] = {}
    for material in materials:  # 按书架上的顺序（最早的在前）
        groups.setdefault((material.kind, material.source), []).append(material)
    same: dict[int, int] = {}
    for group in groups.values():
        if len(group) > 1:
            keep = max(group, key=lambda m: (m.step_state("pages") == "done", m.step_state("digest") == "done"))
            same.update({m.id: keep.id for m in group if m.id != keep.id})
    return same


def unfinished(material: Material) -> bool:
    """还没处理完的资料：页面没识别完，或者试题类资料还没拆题。"""
    return material.step_state("digest") != "done" or (material.kind in ITEM_KINDS and
                                                        material.step_state("items") != "done")


def material_rows(library: Library, course: Course) -> list[MaterialRow]:
    store = MaterialStore(library)
    stale = {m.id for m in stale_materials(library, course)}
    materials = store.list(course)
    pages = store.page_counts(course)
    items = store.item_counts(course)
    same = same_source(materials)
    return [MaterialRow(m, pages.get(m.id, 0), items.get(m.id, 0), m.id in stale, same.get(m.id))
            for m in materials]


def material_view(library: Library, data_dir: Any, material: Material) -> dict[str, Any]:
    course = library.course_by_id(material.course_id)
    store = MaterialStore(library)
    names = {kp.key: kp.name for kp in CourseMemory(library).tree(course)}
    lectures = {lecture.id: lecture for lecture in library.lectures(course)}
    using = [lectures[i] for i in store.lectures_using(material.id) if i in lectures]
    return {
        "course": course, "material": material, "spine": spine_color(course),
        "pages": [(page, page_image(data_dir, material, page.page_no) is not None) for page in store.pages(material.id)],
        "items": [(item, [(key, names.get(key, "")) for key in item.kp_keys]) for item in store.items(material.id)],
        "stale": material.id in {m.id for m in stale_materials(library, course)},
        "unfinished": unfinished(material),
        "delete_block": material_delete_block(library, data_dir, course, material),
        "lectures": sorted(using, key=lambda lecture: lecture.seq),
        "ITEM_TYPES": ITEM_TYPES,
    }


def ready_profiles(cfg: AppConfig) -> list[str]:
    """填好了型号、必要接口地址和密钥（或本机免密）、可以直接调用的模型档案与 Harness 渠道。"""
    ready = [name for name, profile in cfg.models.items()
             if profile.is_configured and not profile.missing_base_url and profile.has_usable_auth]
    for name, channel in cfg.harnesses.items():
        if channel.is_configured and channel.has_usable_auth:
            ready.append(f"harness:{name}")
    return ready


def _canonical_ref(cfg: AppConfig, ref: str) -> str:
    """把步骤/转写里的引用规范成与 ready_profiles 一致的口径：harness:<name> 或裸档案名。"""
    target = cfg._resolve_optional_target(ref)
    if isinstance(target, HarnessChannel):
        return f"harness:{target.name}"
    if isinstance(target, ModelProfile):
        return target.name
    return (ref or "").strip()


def unready_models(cfg: AppConfig, ready: Sequence[str]) -> list[tuple[str, list[str]]]:
    """各步骤指定的、还没就绪的模型档案（没填型号、缺少密钥或不存在）和用到它的步骤：[(档案名, [步骤])]。

    用到这些步骤的任务要等处理到那一步才失败（往往已经转写、识别了很久），所以在提交任务的页面先提示。
    ready 为 ready_profiles 的结果（调用方已经算过，免得再读一遍凭据管理器）。"""
    uses = [(CONFIG_STEP_LABELS.get(step, step).split("（")[0], name) for step, name in cfg.steps.items()]
    if cfg.asr.backend == "llm":
        uses.insert(0, ("转写", cfg.asr.llm_profile))
    missing: dict[str, list[str]] = {}
    for label, name in uses:
        canonical = _canonical_ref(cfg, name)
        if canonical not in ready:
            missing.setdefault(canonical, []).append(label)
    return list(missing.items())


# ---------- 考前报告与后台任务 ----------


# 报告 warnings 里学生需要知道的那几句：其余（模型失败、证据不足被降级等）只在「关于本报告」里给技术信息
_STUDENT_WARNINGS: tuple[tuple[str, str], ...] = (
    ("考前速记没能生成", "考前速记没能生成，已保留完整要点。"),
    ("知识点要点没能整理成复习讲义", "知识点要点没能整理成复习讲义，暂用各讲笔记原文。"),
    ("这些资料的题目还没对应到知识点", ""),  # 原句本身就是学生要知道的（哪些资料没参与分析）
)


def split_warnings(warnings: Sequence[str]) -> tuple[list[str], list[str]]:
    """把报告的 warnings 拆成（学生需要看的，技术信息）：技术信息放进「关于本报告」的折叠区。"""
    student: list[str] = []
    technical: list[str] = []
    for text in warnings:
        message = next((fixed or text for prefix, fixed in _STUDENT_WARNINGS if text.startswith(prefix)), "")
        if message:
            student.append(message)
        else:
            technical.append(text)
    return student, technical


def point_evidence(
    library: Library, course: Course, points: Sequence[dict[str, Any]],
    point_kp: Callable[[dict[str, Any]], KnowledgePoint | None], material: CourseMaterial | None = None,
) -> dict[Any, dict[str, Any]]:
    """每个考点通过校验的老师原话与资料命中：从当前书库实时读取，不改报告里存的结果。

    报告只存考点本身，原话和题目在页面打开时按知识点编号现查；查不到的考点不写进结果。
    material 传进来时复用（页面已经读过一次课程材料）。"""
    evidence: dict[Any, dict[str, Any]] = {}
    if not points:
        return evidence
    data = material or CourseMaterial(library, course)
    for point in points:
        kp = point_kp(point)
        key = point.get("key")
        if kp is None or key is None:
            continue
        quotes = [quote_view(data, signal) for signal in ordered_quotes(data.signals.get(kp.key, []), ())]
        hits = [view for view in (hit_view(hit) for hit in data.hits.get(kp.key, []))
                if view.get("material_kind") != "notice"]
        if quotes or hits:
            evidence[key] = {"quotes": quotes, "materials": hits}
    return evidence


def report_view(library: Library, report_id: int) -> dict[str, Any]:
    report = ReportStore(library).get(report_id)
    course = library.course_by_id(report.course_id)
    # 复习进度按 point 的 key 和名称核对：重建课程记忆后 key 可能被别的知识点占用，
    # 名称对不上时再按归一化名称/别名找一次；两者都找不到的旧知识不计入分母。
    tree = CourseMemory(library).tree(course)
    by_key = {kp.key: kp for kp in tree}
    by_name: dict[str, KnowledgePoint] = {}
    for kp in tree:
        for name in kp.norm_names:
            by_name.setdefault(name, kp)

    def point_kp(point: dict[str, Any]) -> KnowledgePoint | None:
        name = normalize_zh(str(point.get("name", "")))
        kp = by_key.get(point.get("key"))
        if kp is not None and name in kp.norm_names:
            return kp
        return by_name.get(name) if name else None

    reviewed = library.reviewed_names(course.id)
    reviewed_times = library.reviewed_times(course.id)
    points = report.result.get("points", [])
    statuses: list[tuple[bool, int | None, bool]] = []
    # 每个考点自己的「已复习」状态：报告页在卡片上复用总复习的勾选控件，只给能在当前课程记忆里
    # 找到知识点的考点（找不到的旧知识没有可勾的对象，页面也不渲染控件）
    point_review: dict[Any, dict[str, Any]] = {}
    for point in points:
        kp = point_kp(point)
        if kp is None:
            continue
        state, days, stale = review_state(kp, reviewed, reviewed_times)
        statuses.append((state, days, stale))
        if point.get("key") is not None:
            point_review[point["key"]] = {"key": kp.key, "name": normalize_zh(kp.name),
                                          "reviewed": state, "stale": stale}
    review_progress = {
        "reviewed": sum(1 for state, _, _ in statuses if state),
        "total": len(statuses),
        "stale": sum(1 for _, _, stale in statuses if stale),
    }
    plan_table = plan_rows(report.result)
    student_warnings, technical_warnings = split_warnings(report.result.get("warnings") or [])
    groups = visible_groups(report.result)
    return {"course": course, "report": report, "result": report.result, "spine": spine_color(course),
            "legacy": report.result.get("version", 1) < 2,
            # 分母口径：points_total 是本报告的全部考点；review_progress 只统计当前课程记忆里还能对上的考点，
            # 两者不一致时页面写「共 N 个考点」，避免出现 0/1 这种与下方考点数自相矛盾的进度
            "review_progress": review_progress, "points_total": len(points), "point_review": point_review,
            "demote_headings": demote_headings, "strip_lecture_prefix": strip_lecture_prefix,
            # 页面展示用：旧报告里空白的「其他」行、空的「其他」组在这里就去掉，导出与页面口径一致
            "display_plan_table": plan_table, "plan_has_numbers": plan_has_numbers(plan_table),
            "display_groups": groups,
            "chapter_distribution": report.result.get("chapter_distribution"),
            # 题型条与方案表的锚点按组名映射（g-1、g-2…），不能用方案表的行号：方案里的题型不一定都排进了报告
            "group_anchor_map": {str(group["type"]): f"g-{index}"
                                 for index, group in enumerate(groups, start=1)},
            # 有考前速记（新版报告）时顶栏才有「详细｜速记」切换；旧报告没有速记，只能看完整要点
            "has_briefs": any(str(point.get("brief_md") or "").strip() for point in points),
            "point_evidence": point_evidence(library, course, points, point_kp),
            "student_warnings": student_warnings, "technical_warnings": technical_warnings}


MAX_JOB_LOG_BYTES = 64 * 1024  # 任务日志页面只读末尾 64 KB，避免大日志撑爆内存与页面


def read_job_log_tail(data_dir: Path, job_id: int, max_bytes: int = MAX_JOB_LOG_BYTES) -> tuple[str, bool]:
    """只按整数任务 ID 读取已知日志目录下的 job-<id>.log 末尾内容（不接受路径参数）；返回（文本，是否截断）。"""
    if isinstance(job_id, bool) or not isinstance(job_id, int) or job_id <= 0:
        return "", False
    path = log_path(data_dir, job_id)
    if path.is_symlink() or not path.is_file():
        return "", False
    try:
        with path.open("rb") as file:
            size = file.seek(0, os.SEEK_END)
            truncated = size > max_bytes
            if truncated:
                file.seek(size - max_bytes)
            else:
                file.seek(0)
            raw = file.read(max_bytes)
    except OSError:
        return "", False
    text = raw.decode("utf-8", errors="replace")
    if truncated and "\n" in text:
        text = text.split("\n", 1)[1]
    return text.strip(), truncated


def format_elapsed(created_at: str, end_at: str | None = None) -> str:
    """把两个 ISO 时间戳之间的时长格式化成简洁中文（如 45 秒、3 分 12 秒、1 小时 5 分）。"""
    try:
        start = datetime.fromisoformat(created_at)
        end = datetime.fromisoformat(end_at) if end_at else datetime.now()
    except ValueError:
        return ""
    seconds = max(0, int((end - start).total_seconds()))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分 {secs} 秒"
    if minutes:
        return f"{minutes} 分 {secs} 秒"
    return f"{secs} 秒"


def job_view(library: Library, job: Job, data_dir: Path | None = None) -> dict[str, Any]:
    course = library.course_by_id(job.course_id) if job.course_id else None
    elapsed = format_elapsed(job.created_at, job.updated_at if (job.finished or job.paused) else None)
    log_tail, log_truncated = (
        read_job_log_tail(data_dir, job.id)
        if data_dir is not None and job.state in ("failed", "cancelled")
        else ("", False)
    )
    return {
        "job": job, "course": course, "spine": spine_color(course) if course else SPINE_COLORS[0],
        "elapsed": elapsed, "log_tail": log_tail, "log_truncated": log_truncated,
    }


def jobs_view(library: Library, cfg: AppConfig) -> dict[str, Any]:
    """任务页：全部任务，最新的在前；顶部按钮的计数：全部暂停 / 全部继续 / 全部重试 / 清理失败；
    还有没就绪的模型时提示（排队的任务处理到那一步会失败）。"""
    store = JobStore(library)
    jobs = store.latest()
    return {"jobs": jobs, "course_names": {course.id: course.name for course in library.courses()},
            "unready_models": unready_models(cfg, ready_profiles(cfg)),
            "has_active": any(not job.finished for job in jobs),
            "active_count": len(store.active_jobs()), "paused_count": len(store.paused_jobs()),
            "retry_count": len(store.retry_candidates()), "clear_count": sum(job.retryable for job in jobs)}


def _continuous_total(lecture: Lecture, offsets: Sequence[int]) -> int | None:
    """多节的讲在播放器上连成一条整讲进度条，返回整讲时长；只有一节（原生控件就是整讲），
    或还有节的时长未知（抽音频之前）时返回 None，保留原生控件逐节播放。"""
    if len(lecture.parts) < 2 or not all(part.duration_ms for part in lecture.parts):
        return None
    return offsets[-1] + (lecture.parts[-1].duration_ms or 0)


@dataclass
class KPLink:
    key: int
    name: str
    chapter: str
    role: str
    others: list[dict[str, Any]] = field(default_factory=list)  # 这个知识点在其他讲的出现


def _kp_links(memory: CourseMemory, course: Course, lecture: Lecture, data: LectureCache) -> dict[int, KPLink]:
    """本讲笔记第几个知识点 → 它在课程知识点体系里的位置。"""
    links: dict[int, KPLink] = {}
    for kp in memory.tree(course):
        mine = [a for a in kp.appearances if a.lecture_id == lecture.id]
        others = [
            {"seq": a.seq, "role": ROLE_LABELS.get(a.role, a.role), "lecture_id": a.lecture_id,
             "t": data.kp_time(a.lecture_id, a.note_index)}
            for a in kp.appearances if a.lecture_id != lecture.id
        ]
        for appearance in mine:
            links[appearance.note_index] = KPLink(kp.key, kp.name, kp.chapter,
                                                  ROLE_LABELS.get(appearance.role, appearance.role), others)
    return links


def _signal_notes(
    memory: CourseMemory, lecture: Lecture, notes: LectureNotes | None, signals: Sequence[Signal]
) -> list[int | None]:
    """本讲各条信号对应本讲第几个知识点（从 1 数），顺序与 signals 一致；没有对应时为 None。"""
    if notes is None:
        return [None] * len(signals)
    note_of_key: dict[int, int] = {}
    for note_index, key in sorted(memory.kp_keys(lecture.id).items()):
        note_of_key.setdefault(key, note_index)  # 几个知识点并入同一个课程知识点时取最靠前的
    keys = memory.signal_keys(lecture.id)
    result: list[int | None] = []
    for position, signal in enumerate(signals):
        key = keys[position] if position < len(keys) else None
        note_index = note_of_key.get(key) if key is not None else None
        if note_index is None or not 1 <= note_index <= len(notes.knowledge_points):
            note_index = match_signal_note(signal, notes)
        result.append(note_index)
    return result


def _key_signals(signals: Sequence[CheckedSignal], signal_kps: Sequence[int | None]) -> list[KeySignal]:
    """要显示的信号：重要程度 2 以上的（绝对重点、次重点），再加上例题；顺序与 signals 一致。

    推导、回顾、作业、课件相关的信号使用者觉得是噪音，不显示（条数见 hidden_signals）。"""
    keys: list[KeySignal] = []
    for position, item in enumerate(signals):
        priority = signal_priority(item.signal.type, item.signal.strength)
        if priority >= 2 or item.signal.type == "worked_example":
            keys.append(KeySignal(item, signal_kps[position], priority))
    return keys


def _references(memory: CourseMemory, lecture: Lecture, notes: LectureNotes | None, data: LectureCache) -> list[dict]:
    result = []
    for ref in memory.references(lecture.id):
        here = (notes.knowledge_points[ref.note_index - 1].name
                if notes and 1 <= ref.note_index <= len(notes.knowledge_points) else "")
        result.append({
            "relation": RELATION_LABELS.get(ref.relation, ref.relation),
            "t": first_time(ref.segment_ids, data.segments(lecture.id)),
            "here": here,
            "target_seq": ref.target_seq,
            "target_lecture_id": ref.target_lecture_id,
            "target_t": data.kp_time(ref.target_lecture_id, ref.target_note_index),
            "target_name": ref.kp_name,
            "explanation": ref.explanation,
        })
    return result
