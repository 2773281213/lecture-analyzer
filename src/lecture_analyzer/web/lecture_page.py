"""一节课：页顶那一条、跟着老师原话的笔记、老师的话、底下的播放条要用的数据；还有「这段不是这门课的」的确认和撤销。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from ..asr.base import Segment
from ..books import lecture_media_type, media_type
from ..config import AppConfig
from ..exam_plans import lecture_notes_stale
from ..jobs import JobStore
from ..knowledge import CourseMemory, LectureCache
from ..library import CheckedSignal, Course, Lecture, Library, LibraryError
from ..materials import PAGE_KINDS, MaterialStore
from ..pipeline.coverage import library_coverage, long_gaps
from ..pipeline.ingest import page_file
from ..pipeline.integrate import match_signal_note
from ..pipeline.review import review_lecture_keys, signal_priority, study_level, will_be_tested
from ..pipeline.run import STEPS
from ..pipeline.slides import describe_pages
from ..recordings import missing_recordings, redo_failed
from ..render import RELATION_LABELS, ROLE_LABELS, first_time
from ..schemas import LectureNotes, Signal
from ..timecode import format_ms
from ..user_marks import OffTopic, confirm_off_topic, off_topics, undo_off_topic
from .course_page import HEAVY_KINDS, STEP_NOW, LectureRow, Todo, absent_text, lecture_rows, offer_keep, unready_todo
from .forms import flash, library_of, read_form, redirect
from .model_select import named_unready
from .views import KPState, kp_states, page_url, ready_profiles, unready_models

router = APIRouter()
MARKED_TYPES = ("exam_hint", "scope_include", "emphasis", "common_mistake")  # 老师的话里标出来的：说到考试的涂黄，其余画线
QUOTE_WORDS = {"exam_hint": "说到考试", "scope_exclude": "老师说不用细看", "scope_include": "考试范围",
               "common_mistake": "容易错", "worked_example": "例题"}
EXAM_TYPES = ("exam_hint", "scope_include")  # 说的是考试：涂黄
EXCERPT_MS = 90_000  # 摘开头和结尾时，在这么长的范围里挑中文的句子
_HANZI = re.compile(r"[\u4e00-\u9fff]")
STATE_WORDS = {"done": "完成", "skipped": "不用做", "running": "正在做", "failed": "没有做成", "stale": "要更新"}


# ---------- 页顶那一条提示 ----------


@dataclass(frozen=True)
class Gap:
    """笔记缺的那一段。kind：tail 缺结尾 / middle 缺中间 / none 没有一句来自录音 / empty 没写出笔记。"""

    kind: str
    start_ms: int = 0
    end_ms: int | None = None  # 一直到讲尾时为空
    length_ms: int = 0
    span: str = ""  # 「1:56:49 之后」「0:25:37–0:35:59」
    head: list[tuple[int, str]] = field(default_factory=list)  # 这一段开头说了什么：（毫秒, 文字）
    tail: list[tuple[int, str]] = field(default_factory=list)


def find_gap(library: Library, lecture: Lecture, segments: Sequence[Segment]) -> Gap | None:
    """现在要提示的缺口；笔记完整、或者那一段已经确认过不是本课内容时为 None。"""
    coverage = library_coverage(library, lecture.id)
    if coverage is None or not coverage.incomplete:
        return None
    if coverage.no_evidence:
        return Gap("none" if coverage.has_content else "empty")
    start, end = coverage.gap_start_ms or 0, coverage.gap_end_ms
    inside = [s for s in segments if s.start_ms >= start and (end is None or s.start_ms < end)]
    last = inside[-1].start_ms
    head = [s for s in inside if s.start_ms < start + EXCERPT_MS and _is_chinese(s.text)] or inside
    tail = [s for s in inside if s.start_ms > last - EXCERPT_MS and _is_chinese(s.text)] or inside
    first = [(s.start_ms, s.text) for s in head[:3]]
    return Gap("tail" if end is None else "middle", start, end, inside[-1].end_ms - start, _span(start, end), first,
               [(s.start_ms, s.text) for s in tail[-2:] if (s.start_ms, s.text) not in first])


def _is_chinese(text: str) -> bool:
    """老师讲外语、后面跟着翻译的听写：摘中文的那几句。"""
    return len(_HANZI.findall(text)) >= max(4, len(text) * 0.4)


def _span(start: int, end: int | None) -> str:
    if end is None:
        return f"{format_ms(start)} 之后"
    left, right = format_ms(start), format_ms(end)
    return f"{'0:' if right.count(':') > left.count(':') else ''}{left}–{right}"


def _notice(row: LectureRow, missing: Sequence[str] = ()) -> Todo | None:
    """笔记缺一段（gap）以外的情况。只说最要紧的一件；可做可不做的在「更多」里，这里不说。"""
    run = f"/lectures/{row.lecture.id}/run"
    if row.state in ("running", "queued"):
        return Todo(row.issue, "做完这一页会自动更新。", tone="run")
    if row.state == "stopped":
        todo = Todo("这一讲" + row.issue.replace("停在这里", "停下了"), absent_text(missing, bool(row.total)) if missing
                    else "做好的部分都留着，接着做只补没做完的。", "接着做", run, tone="stop")
        return offer_keep(todo, f"/lectures/{row.lecture.id}/keep", redo_failed(row.lecture), stuck=bool(missing))
    if row.state == "todo":
        fresh = row.action == "开始整理"
        return Todo("这一讲还没整理" if fresh else "这一讲" + row.issue,
                    absent_text(missing, bool(row.total)) if missing
                    else "先把录音转成文字，再写成笔记，在后台做。" if fresh else "", row.action, run)
    return None


# ---------- 整页的数据 ----------


def lecture_view(library: Library, lecture: Lecture, cfg: AppConfig | None = None) -> dict[str, Any]:
    course = library.course_by_id(lecture.course_id)
    memory, data = CourseMemory(library), LectureCache(library)
    segments, notes = data.segments(lecture.id), data.notes(lecture.id)
    signals = library.signals(lecture.id)
    kps = _signal_notes(memory, lecture, notes, [item.signal for item in signals])
    heavy = [job for job in JobStore(library).active_jobs(course) if job.kind in HEAVY_KINDS]
    states = kp_states(library, course)
    row = lecture_rows(library, course, [lecture], states, heavy,
                       [lecture] if lecture_notes_stale(library, course, lecture) else [],
                       [lecture] if lecture.step_state("integrate") == "stale" else [])[0]
    gap = find_gap(library, lecture, segments) if row.state == "gap" else None
    missing = missing_recordings(cfg.data_dir, lecture) if cfg is not None else []
    notice = None if gap else _notice(row, missing)
    if cfg is not None and row.state == "todo":  # 模型还用不了就开始不了，和课程页说一样的话
        notice = unready_todo([row], named_unready(cfg, unready_models(cfg, ready_profiles(cfg)))) or notice
    total = _total_ms(lecture, segments)
    confirmed = off_topics(library, lecture.id)
    siblings = library.lectures(course)
    at = [item.id for item in siblings].index(lecture.id)
    references = _references(memory, lecture, notes, data)
    links = _kp_links(library, memory, course, lecture, data, states)
    return {
        "course": course, "lecture": lecture, "notes": notes, "segments": segments, "row": row, "gap": gap,
        "notice": notice,
        "prev": siblings[at - 1] if at else None, "next": siblings[at + 1] if at + 1 < len(siblings) else None,
        "quotes": _quotes(signals, kps, segments), "marked": _marked(signals, len(segments)),
        "hidden_quotes": sum(_ordinary(item.signal) for item in signals),
        "references": references, "kp_links": links, "elsewhere": _elsewhere(links, references),
        "time_of": lambda ids: first_time(ids, segments),
        "media_kind": lecture_media_type(lecture), "parts": _parts(lecture),
        "has_media": any(Path(part.media_path).is_file() for part in lecture.parts),
        "total_ms": total, "lost": _lost(library, lecture, gap, confirmed, total),
        "off_topics": [{"id": item.id, "span": _span(item.start_ms, item.end_ms), "reason": item.reason_label}
                       for item in confirmed],
        "steps": [(STEP_NOW[step], lecture.status.get(step, {})) for step in STEPS], "STATE_WORDS": STATE_WORDS,
        "model": library.notes_model(lecture.id), "tags": library.tags(lecture.id),
        "other_courses": [item for item in library.courses() if item.id != course.id],
        "page_materials": MaterialStore(library).list(course, PAGE_KINDS),
        **_slide_info(library, course, lecture, cfg),
    }


def _slide_info(library: Library, course: Course, lecture: Lecture, cfg: AppConfig | None) -> dict[str, Any]:
    """本讲对应的课件页，以及笔记里 P1、P2… 的出处和页面图片地址；图片文件不在的地址为空。"""
    store = MaterialStore(library)
    current = store.lecture_pages(lecture.id)
    titles = {m.id: m.title for m in store.list(course)}
    refs = library.note_pages(lecture.id)
    matched = describe_pages([page.ref for page in current], titles) if current else ""
    return {
        "matched_pages": matched,
        "matched_short": [_plain_pages(item) for item in matched.split("；")] if matched else [],
        "matched_manual": bool(current) and current[0].source == "manual",
        "page_links": {index: {"url": page_url(ref) if cfg is None or page_file(
                           cfg.data_dir, ref.material_id, ref.page_no).is_file() else "", "label": label}
                       for index, (ref, label) in enumerate(zip(refs, store.page_labels(refs)), start=1)},
    }


def _plain_pages(text: str) -> str:
    return " ".join(text.replace("「", "").replace("」", " ").split())


# ---------- 录音和时间轴 ----------


def _total_ms(lecture: Lecture, segments: Sequence[Segment]) -> int:
    """整讲多长：取录音时长和最后一句里大的那个（有的讲最后一句比录音还长一点）。
    几段录音里有时长还不知道的（刚添加、还没处理）返回 0，页面改用浏览器自带的播放条逐段放。"""
    if not segments and not all(part.duration_ms for part in lecture.parts):
        return 0
    recorded = sum(part.duration_ms or 0 for part in lecture.parts)
    return max(recorded, lecture.duration_ms or 0, max((s.end_ms for s in segments), default=0))


def _parts(lecture: Lecture) -> list[dict[str, Any]]:
    return [{"src": f"/media/{lecture.id}/{part.part}", "offset": offset, "duration": part.duration_ms or 0,
             "video": media_type(part.media_path) == "video"}
            for part, offset in zip(lecture.parts, lecture.part_offsets(), strict=True)]


def _lost(library: Library, lecture: Lecture, gap: Gap | None, confirmed: Sequence[OffTopic],
          total: int) -> list[dict[str, Any]]:
    """时间轴上没写进笔记的几段，和确认过不是本课内容的几段：左边位置和宽度都是百分比。"""
    if not total:
        return []
    if gap is not None and gap.kind in ("none", "empty"):
        words = "整讲都没写进笔记" if gap.kind == "none" else "还没有笔记"
        return [{"left": 0, "width": 100, "label": words, "off": False, "title": words}]
    spans = set(long_gaps(library, lecture.id))
    if gap is not None:
        spans.add((gap.start_ms, gap.start_ms + gap.length_ms))
    found = [(start, end, "没写进笔记", False) for start, end in spans]
    found += [(item.start_ms, item.end_ms or total, "你确认过，不是这门课的", True) for item in confirmed]
    result = []
    for start, end, label, off in sorted(found):
        left = min(100.0, 100 * start / total)
        result.append({"left": round(left, 2), "width": round(min(100.0, 100 * end / total) - left, 2), "label": label,
                       "off": off, "title": f"{format_ms(start)}–{format_ms(end)}，{label}"})
    return result


# ---------- 老师原话 ----------


@dataclass(frozen=True)
class Quote:
    text: str  # 意思；原话本来就是中文时就是原话
    original: str  # 外语原话，没有时为空
    t: int | None
    said: bool  # 说到考试的，涂黄
    word: str  # 是哪种话：说到考试、强调过、容易错……
    valid: bool  # 和录音核对上了


def _quotes(signals: Sequence[CheckedSignal], kps: Sequence[int | None],
            segments: Sequence[Segment]) -> dict[int, list[Quote]]:
    """每个知识点下面老师说过的话；0 是没有对应到知识点的。推导、回顾、作业这些一般的不列（条数见 hidden_quotes）。"""
    found: dict[int, list[Quote]] = {}
    for item, kp in zip(signals, kps, strict=True):
        signal = item.signal
        if _ordinary(signal) or not (signal.meaning or signal.quote):
            continue
        found.setdefault(kp or 0, []).append(Quote(
            signal.meaning or signal.quote, signal.quote if signal.meaning else "",
            first_time(signal.segment_ids, segments), signal.type in EXAM_TYPES,
            QUOTE_WORDS.get(signal.type, "强调过"), item.valid))
    return found


def _ordinary(signal: Signal) -> bool:
    return signal_priority(signal.type, signal.strength) == 1 and signal.type != "worked_example"


def _marked(signals: Sequence[CheckedSignal], count: int) -> dict[int, str]:
    """听写里要标出来的句子：{第几句（从 1 数）: exam / strong}。没核对上的不标。"""
    marked: dict[int, str] = {}
    for item in signals:
        if not item.valid or item.signal.type not in MARKED_TYPES:
            continue
        for index in item.signal.segment_ids:
            if 1 <= index <= count and marked.get(index) != "exam":
                marked[index] = "exam" if item.signal.type in EXAM_TYPES else "strong"
    return marked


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


# ---------- 和全课知识点、前几讲的联系 ----------


@dataclass
class KPLink:
    key: int
    level: int  # 复习时分的档，见 review.study_level
    reviewed: bool
    others: list[dict[str, Any]] = field(default_factory=list)  # 这个知识点在其他讲的出现


def _kp_links(library: Library, memory: CourseMemory, course: Course, lecture: Lecture, data: LectureCache,
              states: Sequence[tuple[Any, Any, KPState]]) -> dict[int, KPLink]:
    """本讲笔记第几个知识点 → 它在全课知识点里的编号、档次、看过没有、还在哪几讲讲过。"""
    names = {kp.key: kp.name for kp, _, _ in states}
    said = {s.key for s in memory.history_signals(course) if will_be_tested(s.type, s.strength, names.get(s.key, ""))}
    in_review = review_lecture_keys(library, course)
    links: dict[int, KPLink] = {}
    for kp, _, state in states:
        others = [{"seq": a.seq, "role": ROLE_LABELS.get(a.role, a.role), "lecture_id": a.lecture_id,
                   "t": data.kp_time(a.lecture_id, a.note_index)}
                  for a in kp.appearances if a.lecture_id != lecture.id]
        for mine in (a for a in kp.appearances if a.lecture_id == lecture.id):
            level = study_level(state.priority, kp.key in said, kp.key in in_review)
            links[mine.note_index] = KPLink(kp.key, level, state.reviewed, others)
    return links


def _references(memory: CourseMemory, lecture: Lecture, notes: LectureNotes | None,
                data: LectureCache) -> dict[int, list[dict[str, Any]]]:
    """与前几讲的联系，按本讲第几个知识点分组；0 是对不上知识点的。"""
    count = len(notes.knowledge_points) if notes else 0
    found: dict[int, list[dict[str, Any]]] = {}
    for ref in memory.references(lecture.id):
        found.setdefault(ref.note_index if 1 <= ref.note_index <= count else 0, []).append({
            "relation": RELATION_LABELS.get(ref.relation, ref.relation), "seq": ref.target_seq,
            "lecture_id": ref.target_lecture_id, "t": data.kp_time(ref.target_lecture_id, ref.target_note_index),
            "name": ref.kp_name, "explanation": ref.explanation,
        })
    return found


def _elsewhere(links: dict[int, KPLink], references: dict[int, list[dict[str, Any]]]) -> dict[int, list[dict[str, Any]]]:
    """这个知识点还在哪几讲讲过；已经写在「联系」里的讲不重复。"""
    return {index: rest for index, link in links.items()
            if (rest := [o for o in link.others
                         if o["lecture_id"] not in {r["lecture_id"] for r in references.get(index, [])}])}


# ---------- 这段不是本课内容 ----------


@router.post("/lectures/{lecture_id}/coverage/confirm")
async def confirm_gap(request: Request, lecture_id: int) -> RedirectResponse:
    """只认页面上正提示的那一段：打开页面以后又重新听写、重写过笔记的，要重新看一遍再确认。"""
    form = await read_form(request)
    start, end = _millis(form.get("start_ms", "")), _millis(form.get("end_ms", ""), empty=True)
    with library_of(request) as library:
        lecture = library.lecture_by_id(lecture_id)
        gap = find_gap(library, lecture, library.segments(lecture_id))
        if gap is None or gap.kind not in ("tail", "middle") or (gap.start_ms, gap.end_ms) != (start, end):
            flash(request, "这一讲刚更新过，没有确认。看看现在页顶怎么说", kind="error")
            return redirect(f"/lectures/{lecture_id}")
        try:
            confirm_off_topic(library, lecture_id, start, end, form.get("reason", ""))
        except LibraryError as exc:
            raise HTTPException(400, str(exc)) from None
    flash(request, "好，这一段以后不提醒了。想改主意，到「管理这一讲」的整理经过里撤销")
    return redirect(f"/lectures/{lecture_id}")


@router.post("/lectures/{lecture_id}/coverage/undo")
async def undo_gap(request: Request, lecture_id: int) -> RedirectResponse:
    record = _millis((await read_form(request)).get("record", ""))
    with library_of(request) as library:
        undone = undo_off_topic(library, lecture_id, record)
        coverage = library_coverage(library, lecture_id)
    again = "，页顶会接着说这一段没写进笔记" if coverage is not None and coverage.incomplete else ""
    flash(request, f"已撤销{again}" if undone else "这一条已经撤销过了，没有改动")
    return redirect(f"/lectures/{lecture_id}")


def _millis(value: str, empty: bool = False) -> int | None:
    if empty and not value:
        return None
    if not (value.isascii() and value.isdigit() and len(value) <= 9):
        raise HTTPException(400, "这一段的起止时间不正确")
    return int(value)
