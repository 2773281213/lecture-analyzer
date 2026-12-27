"""导出：一门课是一本书（data/books/<课程>/），每讲一个文件夹。

- book.json（schema_version 3）：整本书——课程设置、各讲目录、知识点体系、跨讲联系、课程资料；
- 第NN讲/lecture.json：一讲的笔记、考点信号、逐句转写、各节信息、对应的课件页、与课程知识点的对应；
- 导出文件不含本机绝对路径：音视频和资料的来源只写文件名（public_name），避免分享时暴露用户名和目录结构；
- 第NN讲/笔记.md、课程总览.md、总复习.md（生成过复习讲义后）、考前报告-时间.md：便于直接阅读的 Markdown。
导出文件都由书库生成，每次上架整门课一起重写，保证与书库一致。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .archive import ARCHIVE_SUFFIXES
from .exam_plans import (
    ExamPlan, ExamPlanStore, StoredPlan, has_allocation_rules, plan_has_unconfirmed_edits, plan_text,
)
from .jobs import ensure_unblocked, review_blockers
from .knowledge import CourseMemory, KnowledgePoint
from .library import EXAM_PLAN_LABELS, Course, Lecture, Library, LibraryError, safe_name
from .locks import UI_WAIT, hold, memory_lock
from .materials import MaterialStore
from .pipeline.report_render import render_report_markdown
from .pipeline.review import ChapterView, render_review_markdown, review_book
from .pipeline.review_types import (
    TypeReviewBook, course_allocation_rules, render_type_review_markdown, type_review_book,
)
from .pipeline.validate import pass_rate
from .render import render_notes, render_overview, signal_stats
from .reports import ReportStore, StoredReport

BOOK_SCHEMA_VERSION = 3
VIDEO_SUFFIXES = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"}


def media_type(path: str) -> str:
    return "video" if Path(path).suffix.lower() in VIDEO_SUFFIXES else "audio"


def public_name(value: str, *, archive_entry: bool = True) -> str:
    """导出时只保留文件名：不把本机用户名、盘符和目录结构写进 book.json / lecture.json。

    只有当「!」前面那段的后缀是已知压缩包格式（.zip/.7z/.rar）时才按压缩包内部路径切分；
    文件名本身带「!」（如 重要!期末复习.pdf、Hello!.pdf）不会被误切，音视频路径可传 archive_entry=False。
    """
    text = str(value).strip()
    if archive_entry and "!" in text:
        prefix, inner = text.rsplit("!", 1)
        if Path(prefix).suffix.lower() in ARCHIVE_SUFFIXES:
            text = inner
    name = Path(text).name
    return name or text


def lecture_media_type(lecture: Lecture) -> str:
    """有一节是录像就按录像播放（录像播放器也能放音频）。"""
    return "video" if any(media_type(part.media_path) == "video" for part in lecture.parts) else "audio"


def course_dir(data_dir: Path, course: Course) -> Path:
    return data_dir / "books" / safe_name(course.name)


def lecture_dir(data_dir: Path, course: Course, lecture: Lecture) -> Path:
    return course_dir(data_dir, course) / f"第{lecture.seq:02d}讲"


def work_dir(data_dir: Path, lecture_id: int) -> Path:
    """一讲的中间文件（抽出的音频、转写分片缓存）。"""
    return data_dir / "work" / f"lecture-{lecture_id}"


def build_lecture(library: Library, memory: CourseMemory, lecture: Lecture) -> dict[str, Any]:
    data, _ = _lecture_export_bundle(library, memory, lecture)
    return data


def _lecture_export_bundle(
    library: Library, memory: CourseMemory, lecture: Lecture, course: Course | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """一次读取单讲全部数据，供 lecture.json 和 笔记.md 复用，避免导出时重复查库与反序列化。"""
    course = course or library.course_by_id(lecture.course_id)
    notes = library.notes(lecture.id)
    segments = library.segments(lecture.id)
    checked = library.signals(lecture.id)
    model = library.notes_model(lecture.id)
    keys = memory.kp_keys(lecture.id)
    signal_keys = memory.signal_keys(lecture.id)
    references = memory.references(lecture.id)
    store = MaterialStore(library)
    refs = library.note_pages(lecture.id)
    page_labels = store.page_labels(refs)
    data = {
        "schema_version": BOOK_SCHEMA_VERSION,
        "id": lecture.id,
        "course": _course_info(course),
        "lecture": {
            "seq": lecture.seq,
            "title": lecture.title or (notes.title if notes else ""),
            "date": lecture.date,
            "kind": lecture.kind,
            "duration_ms": lecture.duration_ms,
            "tags": library.tags(lecture.id),
            "media_type": lecture_media_type(lecture),
            "parts": [
                {"part": p.part, "media_path": public_name(p.media_path, archive_entry=False), "media_type": media_type(p.media_path),
                 "duration_ms": p.duration_ms, "offset_ms": offset}
                for p, offset in zip(lecture.parts, lecture.part_offsets())
            ],
        },
        "notes": notes.model_dump() if notes else None,
        "signals": [
            {**c.signal.model_dump(), "segment_ids": c.segment_ids, "valid": c.valid, "match_method": c.method,
             "kp_key": key}
            for c, key in zip(checked, signal_keys)
        ],
        "transcript": [
            {"idx": i, "start_ms": s.start_ms, "end_ms": s.end_ms, "text": s.text, "lang": s.lang}
            for i, s in enumerate(segments, start=1)
        ],
        "slides": _slides_info(store, lecture, refs, page_labels),
        "memory": {
            "state": lecture.step_state("integrate"),
            "knowledge_points": [{"note_index": index, "kp_key": key} for index, key in sorted(keys.items())],
            "references": [_reference_info(ref) for ref in references],
        },
        "processing": {
            "status": lecture.status,
            "notes_model": {"profile": model[0], "model": model[1]} if model else None,
            "validation_pass_rate": pass_rate(checked) if checked else None,
        },
    }
    return data, {
        "notes": notes, "segments": segments, "signals": checked,
        "references": references, "page_labels": page_labels,
    }


def build_course_book(
    library: Library, memory: CourseMemory, course: Course, review: list[ChapterView] | None = None,
    *, lectures: list[Lecture] | None = None, tree: list[KnowledgePoint] | None = None,
    stats: dict[int, dict[str, Any]] | None = None, stored_plan: StoredPlan | None = None,
    plan_loaded: bool = False, type_review: TypeReviewBook | None = None,
) -> dict[str, Any]:
    tree = tree if tree is not None else memory.tree(course)
    stats = stats if stats is not None else signal_stats(memory.history_signals(course))
    lectures = lectures if lectures is not None else library.lectures(course)
    tags = library.course_tags(course)
    review = review if review is not None else review_book(library, course)
    rules = course_allocation_rules(library, course)
    if type_review is None:
        # 只有规则生效或带规则但未生效（需展示原因）时才自动补建诊断；无规则课程网页下载保持 v0.9.0 结构
        if rules.active or rules.reasons:
            type_review = type_review_book(library, course)
    plan_record = stored_plan if plan_loaded else ExamPlanStore(library).get(course)
    book = {
        "schema_version": BOOK_SCHEMA_VERSION,
        "course": {**_course_info(course), "instructions": course.instructions},
        "exam_plan": _exam_plan_info(course, plan_record),
        "lectures": [
            {"id": lecture.id, "seq": lecture.seq, "title": lecture.title, "date": lecture.date, "kind": lecture.kind,
             "duration_ms": lecture.duration_ms, "parts": len(lecture.parts), "tags": tags.get(lecture.id, []),
             "status": {step: info.get("state", "") for step, info in lecture.status.items()}}
            for lecture in lectures
        ],
        "knowledge_points": [_kp_info(kp, stats.get(kp.key, {})) for kp in tree],
        "references": [_reference_info(ref) for ref in memory.course_references(course)],
        "materials": [
            {"id": m.id, "kind": m.kind, "title": m.title, "source": public_name(m.source, archive_entry=True),
             "page_count": m.page_count,
             "status": {step: info.get("state", "") for step, info in m.status.items()}}
            for m in MaterialStore(library).list(course)
        ],
        "reports": [
            {"id": r.id, "title": r.title, "created_at": r.created_at, "models": r.models, "file": report_filename(r)}
            for r in ReportStore(library).list(course)
        ],
        "review": [
            {"chapter": chapter.chapter, "state": chapter.state, "generated_at": chapter.generated_at,
             "model": chapter.model, "overview_md": chapter.overview_md,
             "entries": [{"kp_key": e.key, "priority": e.priority, "summary_md": e.summary_md, "generated": e.generated,
                          "reviewed": e.reviewed} for e in chapter.entries]}
            for chapter in review
        ],
    }
    # 规则生效时带同一份分配诊断（无规则时不输出该键，旧书 JSON 不变）
    if type_review is not None and type_review.allocation is not None:
        book["review_allocation"] = type_review.allocation.to_dict()
    if type_review is not None and type_review.rule_reasons:
        book["review_rule_reasons"] = list(type_review.rule_reasons)
    if type_review is not None:
        if rules.active or rules.reasons:
            # 分配规则有效/待核对时，按「有主项且有存档」过滤
            type_groups = [group for group in type_review.groups
                           if group.entries and group.state != "missing"]
        elif any(group.state != "missing" and (group.entries or not group.extra_entries)
                 for group in type_review.groups):
            # 无规则课程保持 v0.9.0：部分题型有存档时仍列全部题型（含未生成的预览）
            type_groups = list(type_review.groups)
        else:
            type_groups = []
        if type_groups:
            book["review_by_type"] = [
                {"question_type": group.question_type, "type_key": group.type_key, "state": group.state,
                 "generated_at": group.generated_at, "model": group.model, "strategy_md": group.strategy_md,
                 "entries": [{"kp_key": entry.key, "priority": entry.priority, "answer_md": entry.answer_md,
                              "generated": entry.generated, "reviewed": entry.reviewed}
                             for entry in group.entries]}
                for group in type_groups
            ]
    return book


def export_course(library: Library, data_dir: Path, course: Course) -> dict[int, Path]:
    """导出整门课，返回 {讲的编号: 文件夹}。

    课名重新读一遍：任务开始以后可能改过名，按旧名字导出会多出一个文件夹，以后也改不回去。
    """
    course = library.course_by_id(course.id)
    memory = CourseMemory(library)
    folder = course_dir(data_dir, course)
    folder.mkdir(parents=True, exist_ok=True)
    lectures = library.lectures(course)
    folders = {lecture.id: export_lecture(library, memory, data_dir, course, lecture) for lecture in lectures}
    review = review_book(library, course)
    # 有按题型记录，或规则生效/有未生效原因时都计算（首次生成前也要带诊断；无规则且无记录时保持旧结构）
    rules = course_allocation_rules(library, course)
    type_book = (type_review_book(library, course)
                 if (memory.type_reviews(course.id) or rules.active or rules.reasons) else None)
    tree = memory.tree(course)
    stats = signal_stats(memory.history_signals(course))
    stored = ExamPlanStore(library).get(course)
    book = build_course_book(
        library, memory, course, review, lectures=lectures, tree=tree, stats=stats,
        stored_plan=stored, plan_loaded=True, type_review=type_book,
    )
    (folder / "book.json").write_text(json.dumps(book, ensure_ascii=False, indent=1), encoding="utf-8")
    overview = render_overview(course, lectures, tree, stats)
    (folder / "课程总览.md").write_text(overview, encoding="utf-8")
    if any(chapter.state != "missing" for chapter in review):
        (folder / "总复习.md").write_text(render_review_markdown(course, review), encoding="utf-8")
    else:
        (folder / "总复习.md").unlink(missing_ok=True)
    # 当前有主项的题型一份存档都没有时不写全是预览的文件；仅附录旧记录也不算存档
    if type_book is not None and any(group.entries and group.state != "missing" for group in type_book.groups):
        (folder / "总复习-按题型.md").write_text(
            render_type_review_markdown(course, type_book), encoding="utf-8"
        )
    else:
        (folder / "总复习-按题型.md").unlink(missing_ok=True)
    if stored is not None and stored.plan is not None:
        (folder / "考试方案.md").write_text(
            render_exam_plan_markdown(course, stored.plan,
                                      unconfirmed=plan_has_unconfirmed_edits(library, course)),
            encoding="utf-8",
        )
    # 已有报告的 Markdown 按当前的渲染规则重写：导出格式（纯净版、压方案表、组内编号）升级后，
    # 磁盘上的旧文件不会自动更新，只有点下载才会用上新版；文件名规则不变，book.json 结构也不变
    for report in ReportStore(library).list(course):
        export_report(data_dir, course, report)
    return folders


def _exam_plan_info(course: Course, stored: StoredPlan | None) -> dict[str, Any]:
    plan = stored.plan if stored else None
    return {"state": course.exam_plan, "plan": _plan_book_payload(plan),
            "confirmed_at": stored.confirmed_at if stored else ""}


def _plan_book_payload(plan: ExamPlan | None) -> dict[str, Any] | None:
    """book.json 里的考试方案：无新规则时剔除三个新键，保证旧书 JSON 逐字节不变（M1）。"""
    if plan is None:
        return None
    data = plan.model_dump()
    for weight in data.get("chapter_weights") or []:
        if not weight.get("percent_error"):
            weight.pop("percent_error", None)
    if not data.get("chapter_weights"):
        data.pop("chapter_weights", None)
    if not data.get("single_type_per_kp"):
        data.pop("single_type_per_kp", None)
    if not data.get("min_per_chapter"):
        data.pop("min_per_chapter", None)
    return data


def render_exam_plan_markdown(course: Course, plan: ExamPlan, *, unconfirmed: bool = False) -> str:
    paused = bool(unconfirmed and has_allocation_rules(plan))
    state = "有未确认修改（尚未确认）" if paused else EXAM_PLAN_LABELS.get(course.exam_plan, course.exam_plan)
    body = plan_text(plan, allocation_note="（尚未确认，暂停执行）" if paused else "")
    return f"# {course.name} · 考试方案（{state}）\n\n{body or '（没有内容）'}\n"


def report_filename(report: StoredReport) -> str:
    stamp = report.created_at.replace("-", "").replace(":", "").replace("T", "-")[:13]
    return f"考前报告-{stamp}-{report.id}.md"


@dataclass(frozen=True)
class ReviewDeleteResult:
    chapters: int = 0
    types: int = 0
    cleared_type_map: bool = False

    @property
    def deleted(self) -> bool:
        return bool(self.chapters or self.types or self.cleared_type_map)


def remove_review(
    library: Library,
    data_dir: Path,
    course: Course,
    *,
    mode: str = "points",
    chapter: str | None = None,
    question_type: str | None = None,
) -> ReviewDeleteResult:
    """删除总复习讲义（按章节、按题型或两者），保留各讲笔记与「已复习」进度，并同步导出文件。"""
    if mode not in ("points", "types", "both"):
        raise LibraryError(f"未知的复习模式：{mode}")
    if chapter is not None and mode != "points":
        raise LibraryError("按章节删除只适用于重点知识点模式")
    if question_type is not None and mode != "types":
        raise LibraryError("按题型删除只适用于按题型模式")
    ensure_unblocked(review_blockers(library, course), f"「{course.name}」的讲义", "删除")
    memory = CourseMemory(library)
    with hold(memory_lock(data_dir, course.id), wait=UI_WAIT,
              busy=f"「{course.name}」正在给知识点分章或导出，请过一会儿再删除讲义"):
        ensure_unblocked(review_blockers(library, course), f"「{course.name}」的讲义", "删除")
        chapters_deleted = 0
        types_deleted = 0
        cleared_map = False
        if mode in ("points", "both"):
            chapters_deleted = memory.delete_review(course.id, chapter)
        if mode in ("types", "both"):
            types_deleted, cleared_map = memory.delete_type_review(
                course.id, question_type, clear_map=(question_type is None),
            )
        result = ReviewDeleteResult(chapters=chapters_deleted, types=types_deleted, cleared_type_map=cleared_map)
        folder = course_dir(data_dir, course)
        stale_md = (
            (mode in ("points", "both") and (folder / "总复习.md").exists())
            or (mode in ("types", "both") and (folder / "总复习-按题型.md").exists())
        )
        # 自动归类缓存会改变规则生效时的分配结果（N/待归类/组实际数），此时必须刷新导出；
        # 规则未生效（无规则/已跳过等）时清缓存不影响导出文件，保留旧的免重导行为
        cache_affects_allocation = bool(
            result.cleared_type_map and course_allocation_rules(library, course).active)
        if result.chapters or result.types or cache_affects_allocation or stale_md:
            export_course(library, data_dir, course)
    return result


def remove_report(library: Library, data_dir: Path, course: Course, report: StoredReport) -> None:
    """删除一份考前报告：书库里的记录、导出的 Markdown，并更新 book.json 里的报告列表。"""
    with hold(memory_lock(data_dir, course.id), wait=UI_WAIT,
              busy=f"「{course.name}」正在后台给知识点分章或导出，请过一会儿再删除报告"):
        ReportStore(library).remove(report.id)
        (course_dir(data_dir, course) / report_filename(report)).unlink(missing_ok=True)
        export_course(library, data_dir, course)


def export_report(data_dir: Path, course: Course, report: StoredReport) -> Path:
    folder = course_dir(data_dir, course)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / report_filename(report)
    path.write_text(render_report_markdown(report.title, report.result), encoding="utf-8")
    return path


def _render_lecture_md(course: Course, lecture: Lecture, title: str, raw: dict[str, Any]) -> str | None:
    """由已加载的单讲数据渲染笔记 Markdown（导出与网页下载共用）。"""
    notes = raw["notes"]
    if notes is None:
        return None
    heading = f"{course.name} 第{lecture.seq}讲：{title}"
    return render_notes(
        notes, raw["segments"], raw["signals"], heading=heading,
        references=raw["references"], page_labels=raw["page_labels"],
    )


def render_lecture_markdown(library: Library, memory: CourseMemory, course: Course, lecture: Lecture) -> str | None:
    """渲染单讲笔记 Markdown；尚未整理笔记时返回 None。"""
    data, raw = _lecture_export_bundle(library, memory, lecture, course=course)
    return _render_lecture_md(course, lecture, data["lecture"]["title"], raw)


def export_lecture(library: Library, memory: CourseMemory, data_dir: Path, course: Course, lecture: Lecture) -> Path:
    folder = lecture_dir(data_dir, course, lecture)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "book.json").unlink(missing_ok=True)  # M1 导出的旧文件，已改名为 lecture.json
    data, raw = _lecture_export_bundle(library, memory, lecture, course=course)
    (folder / "lecture.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    markdown = _render_lecture_md(course, lecture, data["lecture"]["title"], raw)
    if markdown is not None:
        (folder / "笔记.md").write_text(markdown, encoding="utf-8")
    return folder


def _slides_info(store: MaterialStore, lecture: Lecture, refs: list[Any], labels: list[str]) -> dict[str, Any]:
    """笔记里 P1、P2… 对应的课件页，以及这一讲当前匹配到的页（重新整理笔记前两者可能不同）。"""
    return {
        "notes_pages": [
            {"p": index, "material_id": ref.material_id, "page_no": ref.page_no, "label": label}
            for index, (ref, label) in enumerate(zip(refs, labels), start=1)
        ],
        "matched": [
            {"material_id": page.ref.material_id, "page_no": page.ref.page_no, "source": page.source}
            for page in store.lecture_pages(lecture.id)
        ],
    }


def _course_info(course: Course) -> dict[str, Any]:
    settings = course.settings
    return {"id": course.id, "name": course.name, "subject": settings.subject, "teaching": settings.teaching,
            "interpreted_to": settings.interpreted_to, "note_language": settings.note_language,
            "slides": course.slides}


def _kp_info(kp: KnowledgePoint, stats: dict[str, Any]) -> dict[str, Any]:
    return {
        "key": kp.key, "name": kp.name, "chapter": kp.chapter, "aliases": list(kp.aliases),
        "appearances": [{"seq": a.seq, "role": a.role, "minutes": a.minutes, "note_index": a.note_index}
                        for a in kp.appearances],
        "signals": stats,
    }


def _reference_info(ref) -> dict[str, Any]:
    return {"note_index": ref.note_index, "kp_key": ref.key, "kp_name": ref.kp_name, "target_seq": ref.target_seq,
            "relation": ref.relation, "explanation": ref.explanation, "segment_ids": ref.segment_ids}
