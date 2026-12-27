"""一门课：每节课、考试、课件三页要用的数据，还有页顶那一条（现在怎么样、该按哪个按钮）。

页顶只说最要紧的一件：正在做 > 等你决定 > 停下了 > 还没整理 > 笔记缺一段。停下来等人的（Todo.waits）才给实心按钮。
每一讲自己的情况写在那一行里；都好的不出声。课件换过、分值改过、可以重新分章这些不做也行的，只在「更多」里说（offers.py）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ..config import AppConfig
from ..job_words import (
    FINISHED, StopReason, continue_note, forced_steps, job_lectures, plain, remaining, seq_words, stop_reason,
)
from ..jobs import INTERRUPTED, Job, JobStore
from ..knowledge import CourseMemory, LectureCache
from ..library import LECTURE_STEPS, Course, Lecture, Library
from ..materials import ITEM_KINDS
from ..pipeline.coverage import NotesCoverage, gap_text, library_coverage
from ..pipeline.exam_dates import told_exam_dates
from ..pipeline.integrate import plan_rebuild
from ..pipeline.review import will_be_tested
from ..recordings import KEEP_WORDS, can_keep, missing_recordings, path_words, redo_failed
from ..reports import ReportStore
from ..ui_state import load_ui
from ..user_marks import exam_dates
from .exam_plan_page import plan_context
from .outdated import has_slide_pages, report_changes, slides_changed
from .spine import days_label, doing, lecture_step
from .model_select import Unready, named_unready
from .views import KPState, kp_states, material_rows, ready_profiles, unfinished, unready_models

HEAVY_KINDS = ("run", "rebuild", "exam_plan", "import_material", "process_material")
KIND_WORDS = {"rebuild": "给考点分章", "exam_plan": "找老师说的考试安排", "import_material": "加课件",
              "process_material": "认课件里的字"}
NEW_LECTURE = "还没整理"
# 整理一讲的每一步在干什么；和 LECTURE_STEPS 一一对应
STEP_NOW = {"media": "读录音", "transcribe": "把录音转成文字", "slides": "找对应的课件", "extract": "写笔记",
            "validate": "核对老师的话", "integrate": "给考点分章", "book": "收好这一讲"}
REFILL = "要把{these}的笔记重写一遍，写好以前旧的照常能看。现在做吗？"
MAX_REPORTS = 20
MANY_LECTURES = 20  # 超过这么多讲才出现「找一讲」


@dataclass
class LectureRow:
    """每节课里的一行。state：ok 都好 / gap 笔记缺一段 / old 可做可不做的（这里不说）/ todo 还没做完 / stopped 停下了 / running / queued。"""

    lecture: Lecture
    tags: list[str]
    state: str = "ok"
    issue: str = ""
    bars: list[tuple[float, float]] = field(default_factory=list)  # 细条上写进笔记的部分：（起点%，宽%）
    live: bool = False  # 细条表示的是做到哪一步
    untitled: bool = False  # 笔记没写出来，标题也不可信
    action: str = ""
    force: str = ""
    confirm: str = ""  # 会换掉现在的笔记，点了先问一句
    readable: bool = False  # 有笔记或者老师的话，点进去有东西看
    seen: int = 0
    total: int = 0


@dataclass
class Todo:
    """上面那条提示。tone：stop 停下了 / run 正在做 / 空是要动手。有 action 就是表单，否则 href 是链接。

    keep：多给一个「不重做了，保留原来的」按钮，交到这一讲或这门课的 /keep。"""

    title: str
    text: str = ""
    button: str = ""
    action: str = ""
    fields: list[tuple[str, Any]] = field(default_factory=list)
    href: str = ""
    dialog: str = ""
    tone: str = ""
    states: str = ""  # 「只看这 N 讲」要留下哪种状态的行
    count: int = 0
    why: str = ""
    keep: bool = False
    confirm: str = ""

    @property
    def waits(self) -> bool:
        """停下来等人动手的：停下了，或者要先回答一个问题才能接着做。"""
        return self.tone == "stop" or bool(self.dialog) or self.href == "#exam-plan"


def rebuildable(library: Library, course: Course) -> list[Lecture]:
    """要重新分章的讲；为空就是已经最新，按钮变灰。"""
    return plan_rebuild(library, CourseMemory(library), course, None)


def next_up(rows: Sequence[LectureRow], last_id: int) -> dict[str, Any]:
    """「接着看第 N 讲」指哪一讲：上次打开的那一讲；没打开过就是能看的第一讲。"""
    can = [row.lecture for row in rows if row.readable]
    last = next((lecture for lecture in can if lecture.id == last_id), None)
    return {"next_lecture": last or (can[0] if can else None), "next_seen": last is not None}


def upkeep(library: Library, course: Course) -> dict[str, Any]:
    """「这门课的设置」里花了多少、重做、重新分章要用的数据。"""
    costs, memory = library.cost_summary(course), CourseMemory(library)
    return {
        "all_lectures": library.lectures(course), "rebuild": rebuildable(library, course),
        "costs": costs, "cost_calls": sum(row["calls"] for row in costs),
        "cost_usd": sum(row["cost_usd"] or 0.0 for row in costs),
        "has_cost_price": any(row["cost_usd"] is not None for row in costs),
        "leftover_review": not memory.tree(course) and bool(
            memory.reviews(course.id) or memory.type_reviews(course.id) or memory.type_map(course.id)),
    }


def course_view(library: Library, course: Course, tag: str | None, cfg: AppConfig,
                fill_rules: bool = False) -> dict[str, Any]:
    tags = library.course_tags(course)
    lectures = library.lectures(course)
    states = kp_states(library, course)
    jobs = JobStore(library).active_jobs(course)
    heavy = [job for job in jobs if job.kind in HEAVY_KINDS]
    rebuild = rebuildable(library, course)
    plan = plan_context(library, course, cfg, fill_rules=fill_rules)
    rows = lecture_rows(library, course, lectures, states, heavy, plan["exam_plan_stale_notes"], rebuild, tags)
    ready = ready_profiles(cfg)
    unready = named_unready(cfg, unready_models(cfg, ready))
    materials = material_rows(library, course)
    exam = exam_dates(library).get(course.id)
    return {
        "course": course,
        "rows": [row for row in rows if tag is None or tag in row.tags], "all_lectures": lectures,
        "all_tags": sorted({t for values in tags.values() for t in values}), "active_tag": tag,
        "many": len(lectures) > MANY_LECTURES, **next_up(rows, load_ui(cfg.data_dir).course(course.id).lecture),
        "todo": _todo(library, course, rows, heavy, unready, cfg.data_dir), "summary": _summary(rows, heavy),
        "importing": _importing(jobs), "watch": [job.id for job in jobs], "report_job": next((job for job in jobs if job.kind == "report"), None),
        "exam_job": next((job for job in heavy if job.kind == "exam_plan"), None),
        "total_ms": sum(lecture.duration_ms or 0 for lecture in lectures),
        "unready_models": unready, "models": ready, "default_model": cfg.steps.get("report", ""),
        "ITEM_KINDS": ITEM_KINDS, "materials": materials, "pending_materials": sum(unfinished(row.material) for row in materials),
        "duplicates": sum(row.same_as is not None for row in materials), "kp_total": len(states),
        "reports": _reports(library, course),
        "exam": exam, "exam_label": days_label(exam) if exam else "", "told_dates": told_exam_dates(library, course),
        **_exam_talk(library, course, states),
        **plan,
    }


# ---------- 每一讲 ----------


def lecture_rows(library: Library, course: Course, lectures: Sequence[Lecture],
                 states: Sequence[tuple[Any, Any, KPState]], active: Sequence[Job], old_plan: Sequence[Lecture],
                 rebuild: Sequence[Lecture], tags: Mapping[int, list[str]] = MappingProxyType({})) -> list[LectureRow]:
    """每一讲现在怎么样；每节课列全部，一节课只问自己那一讲，两边说法一致。"""
    has_pages = has_slide_pages(library, course)
    old_ids, rebuild_ids = {x.id for x in old_plan}, {x.id for x in rebuild}
    live = _live_lectures(library, active)
    rows = []
    for lecture in lectures:
        row = LectureRow(lecture, tags.get(lecture.id, []))
        mine = [state for kp, _, state in states if any(a.lecture_id == lecture.id for a in kp.appearances)]
        row.total, row.seen = len(mine), sum(state.reviewed for state in mine)
        row.readable = bool(row.total) or lecture.step_state("transcribe") in FINISHED
        coverage = _coverage(library, lecture)
        row.untitled = coverage is not None and coverage.no_evidence and not coverage.has_content
        if lecture.id in live:
            _fill_live(row, live[lecture.id])
        elif not _fill_unfinished(row, slides_changed(course, lecture, has_pages)):
            if coverage is not None and coverage.incomplete:
                _fill_gap(row, coverage)
            elif slides_changed(course, lecture, has_pages):
                row.state, row.issue, row.force = "old", "课件换过，页码还是旧课件的", "slides"
            elif lecture.id in old_ids:
                row.state, row.issue, row.force = "old", "考试分值改过，还是按旧分值写的", "extract"
            elif lecture.id in rebuild_ids:
                row.state, row.issue = "old", "笔记更新过，考点还按以前的分章排着"
        rows.append(row)
    return rows


def _coverage(library: Library, lecture: Lecture) -> NotesCoverage | None:
    try:
        return library_coverage(library, lecture.id)
    except ValueError:  # 笔记读不出来：当作没写出来，不能让整页打不开
        return NotesCoverage(total=10**6, total_chars=10**6, has_content=False, has_citation=False, gap_chars=0,
                             gap_start_ms=None, gap_end_ms=None)


def _live_lectures(library: Library, active: Sequence[Job]) -> dict[int, str]:
    """正在处理的和排着队的讲：{讲的编号: 进度文字}；排队的为空字符串。"""
    live: dict[int, str] = {}
    for job in active:
        if job.kind != "run":
            continue
        for lecture in remaining(library, job):
            now = job.state == "running" and job.progress.startswith(f"第 {lecture.seq} 讲 ")
            if now or lecture.id not in live:
                live[lecture.id] = job.progress if now else ""
    return live


def _fill_live(row: LectureRow, progress: str) -> None:
    has_notes = bool(row.total)
    if not progress:
        row.state = "queued"
        row.issue = "排着队，轮到了就开始。旧笔记照常能看" if has_notes else "排着队，轮到了就开始"
        return
    row.state, row.live = "running", True
    index, _ = lecture_step(progress)
    row.issue = f"正在{STEP_NOW[LECTURE_STEPS[index - 1]]}，不用等它。第 {index} 步，共 {len(LECTURE_STEPS)} 步" if index else "正在整理，不用等它"
    row.bars = [(0.0, 100 * index / len(LECTURE_STEPS))]


def _fill_unfinished(row: LectureRow, old_slides: bool) -> bool:
    lecture = row.lecture
    failed = next((step for step in LECTURE_STEPS if lecture.step_state(step) == "failed"), None)
    if failed:
        row.state = "stopped"
        row.issue = "停在这里：" + stop_reason(str(lecture.status[failed].get("detail", ""))).short
        return True
    left = [step for step in LECTURE_STEPS if lecture.step_state(step) not in FINISHED]
    if left == ["slides"] and old_slides:
        return False
    if left in ([], ["integrate"], ["integrate", "book"]) and lecture.step_state("integrate") in ("done", "stale"):
        return False
    if left:
        row.state = "todo"
        fresh = len(left) == len(LECTURE_STEPS) and not row.total
        row.issue = NEW_LECTURE if fresh else ("有改动还没整理进去，旧笔记照常能看" if row.total else "做到一半，还没做完")
        row.action = "开始整理" if fresh else "接着做"
    return bool(left)


def _fill_gap(row: LectureRow, coverage: NotesCoverage) -> None:
    row.state, row.force = "gap", "extract"
    total = row.lecture.duration_ms or 0
    if coverage.no_evidence:
        row.issue = "笔记里没有一句来自录音" if coverage.has_content else "还没有写出笔记"
        row.action = "重写笔记"
        row.confirm = REFILL.format(these="这一讲") if coverage.has_content else ""
        return
    row.action, row.confirm = "补上", REFILL.format(these="这一讲")
    row.issue = f"缺{'中间一段：' if coverage.gap_end_ms is not None else ' '}{gap_text(coverage)}"
    if total and coverage.gap_start_ms is not None:
        start = min(100.0, 100 * coverage.gap_start_ms / total)
        row.bars = [(0.0, start)]
        if coverage.gap_end_ms is not None:
            end = min(100.0, 100 * coverage.gap_end_ms / total)
            row.bars.append((end, 100 - end))


def _summary(rows: Sequence[LectureRow], active: Sequence[Job]) -> str:
    """标题下面那一句：现在能不能看。"""
    if not rows:
        return ""
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.state] = counts.get(row.state, 0) + 1
    unread = [row for row in rows if not row.total]
    can = "都能看" if not unread else (f"{len(rows) - len(unread)} 讲能看" if len(unread) < len(rows) else "")
    if gap := counts.get("gap"):
        note = f"其中 {gap} 讲的笔记缺一段" if can else ""
    elif not can or unread:
        note = ""
    elif active:
        note = "正在整理的，旧笔记照常能看"
    else:
        note = "" if set(counts) - {"ok", "old"} else "整理好了"
    if can == "都能看" and note == "整理好了":
        return "都整理好了。"
    return "，".join(part for part in (can, note) if part) + ("。" if can else "")


# ---------- 上面那条提示 ----------


def _todo(library: Library, course: Course, rows: Sequence[LectureRow], active: Sequence[Job],
          unready: Sequence[Unready], data_dir: Path) -> Todo | None:
    busy = next((job for job in active if job.state == "running"), active[0] if active else None)
    if busy is not None:
        return _busy(library, busy, len(active) - 1)
    if rows and course.slides == "unset":
        return Todo("这门课有课件吗？", "有课件的话，笔记会标出老师讲的是第几页。选好以后才会开始整理。", "去选择", dialog="slides-ask")
    if course.exam_plan == "draft":
        return Todo("先确认怎么考", "从录音里找到了老师的考试说明。你核对过，才会接着写笔记。", "去确认", href="#exam-plan")
    store = JobStore(library)
    last = store.last_of_kind(course, "run")
    if course.exam_plan == "unset" and last is not None and last.result.get("awaiting_exam_plan"):
        return Todo("先确认怎么考", "写笔记前要知道题型和分值。" + _first_sentence(str(last.result.get("summary", ""))), "去确认",
                    href="#exam-plan")
    paused = [job for kind in HEAVY_KINDS if (job := store.last_of_kind(course, kind)) and job.paused]
    if paused:
        return _paused(library, max(paused, key=lambda job: job.id))
    return (_stopped(library, course, rows, last, data_dir) or _other_failure(store, course)
            or unready_todo(rows, unready) or _needs_work(course, rows))


def waiting_todo(library: Library, course: Course, cfg: AppConfig, lectures: Sequence[Lecture]) -> Todo | None:
    """首页要知道的：这门课是不是停下来等人动手（停下了、等确认）。没有这种迹象的课不用算整页那一套。"""
    broken = any(lecture.step_state(step) == "failed" for lecture in lectures for step in LECTURE_STEPS)
    undone = any(lecture.step_state("book") != "done" for lecture in lectures)
    halted = any(job.paused or job.state == "failed" or job.result.get("awaiting_exam_plan")
                 for job in _last_heavy(library, course))
    if not (broken or halted or course.exam_plan == "draft" or (undone and course.slides == "unset")):
        return None
    todo: Todo | None = course_view(library, course, None, cfg)["todo"]
    return todo if todo is not None and todo.waits else None


def waiting_token(library: Library, course: Course) -> str:
    """这一次停下的记号：首页点「先不管它」时记的是它；以后又停下，记号就变了，会再说一次。"""
    last = max(_last_heavy(library, course), key=lambda job: job.id, default=None)
    when = f"{last.id}-{last.updated_at}" if last is not None else "0"
    return f"stop:{course.id}:{when}:{course.slides}:{course.exam_plan}"


def _last_heavy(library: Library, course: Course) -> list[Job]:
    store = JobStore(library)
    return [job for kind in HEAVY_KINDS if (job := store.last_of_kind(course, kind)) is not None]


def _first_sentence(text: str) -> str:
    return plain(text.split("：", 1)[-1].split("\n")[0]) if "还没有转写" in text else ""


def _importing(jobs: Sequence[Job]) -> Todo | None:
    """课件页里的一条：交上去的正在加，或者还排着队。按路径写出是哪几份。"""
    mine = [job for job in jobs if job.kind == "import_material"]
    if not mine:
        return None
    names = [Path(str(path)).name or str(path) for job in mine for path in job.params.get("paths", [])]
    shown = "、".join(f"「{name}」" for name in names[:3]) + (f"等 {len(names)} 项" if len(names) > 3 else "")
    if all(job.state == "queued" for job in mine):
        return Todo(f"{shown}排着队，还没开始", "前面的事做完就自动开始。不用再加一次，也可以离开这一页。", tone="run")
    return Todo(f"正在加{shown}", "做完会显示在下面。可以离开这一页。", tone="run")


def _busy(library: Library, job: Job, waiting: int) -> Todo:
    lectures = job_lectures(library, job) if job.kind == "run" else []
    title, text = f"{doing(job)}，不用等它", "可以离开这一页，做完会告诉你。"
    if job.state == "queued":
        title, text = "排着队，前面还有别的事在做", "轮到了就自动开始。"
    elif len(lectures) > 1:
        left = {lecture.id for lecture in remaining(library, job)}
        now = next((i for i, x in enumerate(lectures, 1) if job.progress.startswith(f"第 {x.seq} 讲 ")), 0)
        done = len(lectures) - len(left)
        text = f"这次共 {len(lectures)} 讲，第 {max(now, 1)} 个。" + (f"已经做好 {done} 讲。" if done else "") + "做好一讲换上一讲，这期间旧笔记照常能看。关掉软件会停下，下次打开接着做。"
    if waiting > 0:
        text += f"后面还排着 {waiting} 件。"
    return Todo(title, text, tone="run")


def _paused(library: Library, job: Job) -> Todo:
    why = "上次关掉软件时还没做完" if job.progress == INTERRUPTED or "关闭时还没做完" in job.progress else "你点了「停一下」"
    text = continue_note(library, job) or "做好的部分都留着，接着做时不会重来。"
    return Todo(f"停下了：{why}", text, "接着做", f"/jobs/{job.id}/resume", [("back", "course")], tone="stop")


def _stopped(library: Library, course: Course, rows: Sequence[LectureRow], last: Job | None, data_dir: Path) -> Todo | None:
    """有讲没做完：说清停在哪、为什么、哪些做好了，按钮只做剩下的。"""
    failed = [row.lecture for row in rows if row.state == "stopped"]
    left, force, done = list(failed), "", []
    if last is not None and last.state == "failed":
        rest = remaining(library, last)
        if rest and (not failed or {x.id for x in failed} & {x.id for x in rest}):
            force = next(iter(last.params.get("force") or []), "")
            # 重做停下的，只接着做那一次的；别的讲以前没做完的，这次做完了再说，免得跟着从头重来
            left = rest if force else rest + [x for x in failed if x.id not in {y.id for y in rest}]
            done = [x for x in job_lectures(library, last) if x.id not in {y.id for y in left}]
    if not left:
        return None
    at = next((x for x in failed if x.id in {y.id for y in left}), left[0])
    detail = next((str(at.status[step].get("detail", "")) for step in LECTURE_STEPS if at.step_state(step) == "failed"),
                  last.error if last is not None else "")
    reason: StopReason = stop_reason(detail)
    text = f"{seq_words(done)}已经做好。" if done else ""
    missing = {x.id: paths for x in left if (paths := missing_recordings(
        data_dir, x, x.steps_to_redo(forced_steps(last), last.since) if force else ()))}
    doable = len(left) - len(missing)
    button = f"接着做剩下的 {len(left)} 讲" if len(left) > 1 else f"接着做第 {left[0].seq} 讲"
    if missing:
        first = sorted(missing, key=lambda lecture_id: lecture_id != at.id)  # 先写停下的那一讲缺的
        text += absent_text([path for lecture_id in first for path in missing[lecture_id]], all(x.total for x in rows))
        button = f"先做录音还在的 {doable} 讲" if doable else "接着做"
    elif force:
        text = continue_note(library, last, left)
    else:
        text += "做好的部分都留着，接着做时不会重来。"
    todo = Todo(f"停在第 {at.seq} 讲：{reason.short}", text, button, f"/courses/{course.id}/run",
                [("force", force), *([("job", last.id)] if force else []), *(("lecture", x.id) for x in left)], tone="stop",
                states="stopped", count=len(failed) if len(rows) > len(failed) > 1 else 0, why=reason.detail)
    # 整门课重做时，后面还没轮到的讲也一起不重做
    offered = any(redo_failed(x) or (x.id in missing and can_keep(x)) for x in left)
    return offer_keep(todo, f"/courses/{course.id}/keep", offered, stuck=not doable)


def absent_text(paths: Sequence[str], has_notes: bool) -> str:
    """录音不在原处时怎么办；笔记已经有了的，不建议删掉重加。"""
    return f"找不到 {path_words(paths)}。" + (
        "原来的笔记和老师的话都还在；想重做，先把录音放回原处。" if has_notes
        else "把录音放回原处再接着做；录音换了地方的，删掉这一讲，从新的位置重新加。")


def offer_keep(todo: Todo, url: str, offered: bool, stuck: bool) -> Todo:
    """重做没做成、原来的还在：给「保留原来的」这条路；录音不在、接着做也没用时，只留这一个按钮。"""
    if not offered:
        return todo
    if stuck:
        return replace(todo, action=url, button=KEEP_WORDS)
    return replace(todo, keep=True)


def _other_failure(store: JobStore, course: Course) -> Todo | None:
    for kind, words in KIND_WORDS.items():
        job = store.last_of_kind(course, kind)
        if job is not None and job.state == "failed":
            reason = stop_reason(job.error)
            return Todo(f"{words}停下了：{reason.short}", "做好的部分都留着，再试时接着做。", "再试一次", f"/jobs/{job.id}/retry",
                        [("back", "course")], tone="stop", why=reason.detail)
    return None


def unready_todo(rows: Sequence[LectureRow], unready: Sequence[Unready]) -> Todo | None:
    if not unready or (rows and not any(row.state == "todo" for row in rows)):  # 都处理过的不必催
        return None
    reasons = plain("".join(f"「{item.name}」用不了：{item.reason}。" for item in unready))
    return Todo("AI 还不能用，整理不了录音", f"{reasons}弄好以后点「测一下能不能用」试一下。", "去设置", href="/settings#models")


def _needs_work(course: Course, rows: Sequence[LectureRow]) -> Todo | None:
    """还没整理的、笔记缺一段的：只有一讲时那一行自己有按钮，页顶不再说一遍；讲太多、那一行不好找时才说。"""
    def make(state: str, force: str, title: str, text: str, button: str, confirm: str = "") -> Todo | None:
        found = [row for row in rows if row.state == state and row.force == force]
        count = len(found)
        if not found or (count == 1 and any(row.readable for row in rows) and len(rows) <= MANY_LECTURES):
            return None
        return Todo(title.format(n=count), text, button.format(n=count), f"/courses/{course.id}/run",
                    [("force", force), *(("lecture", row.lecture.id) for row in found)],
                    states=state, count=count if 1 < count < len(rows) else 0,
                    confirm=confirm.format(these="这一讲" if count == 1 else f"这 {count} 讲"))

    half = any(row.state == "todo" and row.issue != NEW_LECTURE for row in rows)
    untouched = all(row.state == "todo" for row in rows)
    return (
        make("todo", "", "{n} 讲还没整理" if not half else "{n} 讲还没做完",
             "先把录音转成文字，再写成笔记，做完就能看。" if untouched else "其他讲照常能看。",
             "开始整理" if not half else "接着做这 {n} 讲")
        or make("gap", "extract", "{n} 讲的笔记缺一段", _gap_words(rows), "都补上", REFILL))


def _gap_words(rows: Sequence[LectureRow]) -> str:
    gaps = [row for row in rows if row.state == "gap"]
    kinds = [("缺后半段", lambda r: r.issue.startswith("缺 ")), ("缺中间一段", lambda r: r.issue.startswith("缺中")),
             ("没用上录音", lambda r: "没有一句" in r.issue), ("还没写出笔记", lambda r: "没有写出" in r.issue)]
    parts = [f"{count} 讲{words}" for words, match in kinds if (count := sum(map(match, gaps)))]
    return "上次写笔记时没有读完：" + "，".join(parts) + "。已写好的部分照常能看。"


# ---------- 考试 ----------


def _reports(library: Library, course: Course) -> list[dict[str, Any]]:
    """考前报告，新的在前；写好以后笔记、分值又改过的，就说旧了。"""
    return [{"id": report.id, "title": report.title, "day": datetime.fromisoformat(report.created_at).date(),
             "changes": report_changes(library, course, report)}
            for report in ReportStore(library).list(course)[:MAX_REPORTS]]


def _exam_talk(library: Library, course: Course, states: Sequence[tuple[Any, Any, KPState]]) -> dict[str, Any]:
    """老师在课上说到考试的话，和说了不用细看的话。"""
    names = {kp.key: kp.name for kp, _, _ in states}
    data = LectureCache(library)

    def line(signal: Any) -> dict[str, Any]:
        return {"text": signal.meaning or signal.quote, "key": signal.key, "name": names.get(signal.key, ""),
                "lecture_id": signal.lecture_id, "seq": signal.seq, "strong": will_be_tested(signal.type, signal.strength, ""),
                "t": data.time(signal.lecture_id, signal.segment_ids)}

    signals = CourseMemory(library).history_signals(course)
    return {"exam_lines": [line(x) for x in signals if x.type == "exam_hint" and x.strength >= 2],
            "skip_lines": [line(x) for x in signals if x.type == "scope_exclude"]}
