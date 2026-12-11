"""课程页的「考试方案」：分析（后台任务）、表格修改、确认、跳过。

- 分析前先保存来源讲和用户提供的考试说明，再提交「分析考试方案」任务；结果是待确认的草稿；
- 表格每一行带着原来那一条的编号（ref）：内容没改的行保留原来的出处（课堂原话、资料），改过或新增的行记为
  用户填写；清空的行删除；
- 确认：方案内容和上次确认的不同、且已有讲整理过笔记时，让用户二选一——「只更新打分与总复习」（默认，
  不重新整理笔记、不产生整理笔记的费用）或「按新方案重新整理全部讲的笔记」（显示费用与耗时的粗略预估）。
  第一次补充方案（前几讲没有考法、后来才补）同样这样选；第一次确认且没有笔记、或内容没变时只接着处理
  还没完成的讲。跳过同样接着处理还没完成的讲。
- 选择保留旧笔记时，在进度里记下旧方案的版本，课程页和讲阅读页据此用一行灰字提示，并提供
  「按新方案重新整理」的入口（只重做点了名的那几讲）。
"""

from __future__ import annotations

import math
from typing import Any, Callable, TypeVar

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from ..config import AppConfig
from ..exam_plans import (
    MAX_ITEMS, MAX_TEXT, MAX_TYPES, QUESTION_TYPES, SCOPE_LABELS, ExamPlan, ExamPlanStore, PlanComponent,
    PlanEvidence, PlanQuestionType, PlanRule, PlanScope, clean_user_text, is_phantom_other_type,
    plan_has_unconfirmed_edits, rebase_notes_plan, stale_note_lectures, stamp_notes_plan, strip_phantom_other_types,
)
from ..library import Course, Library
from ..pipeline.renotes import estimate_renotes
from .forms import (
    LONG_FORM_BYTES, Form, enqueue, flash, int_field, library_of, numbers, read_form, redirect, submit_job,
)

router = APIRouter()
PLAN_FORM_FIELDS = 600  # 题型 12 行 × 7 列，答题要求、范围、成绩构成各 30 行 × 3 列
CATEGORY_FILLED: dict[str, Callable[[ExamPlan], bool]] = {
    "考核方式": lambda p: bool(p.exam_form),
    "考试时长": lambda p: bool(p.duration_minutes),
    "成绩构成": lambda p: bool(p.components),
    "题型": lambda p: bool(p.question_types),
    "分值": lambda p: any(t.total_points for t in p.question_types),
    "答题要求": lambda p: bool(p.answer_rules),
    "考试范围": lambda p: bool(p.scope),
}
T = TypeVar("T")


def _anchor(course_id: int) -> str:
    return f"/courses/{course_id}#exam-plan"


@router.post("/courses/{course_id}/exam-plan/analyze")
async def analyze(request: Request, course_id: int) -> RedirectResponse:
    """保存来源讲和考试说明，提交分析任务。"""
    form = await read_form(request, LONG_FORM_BYTES)
    lecture_id = int_field(form, "lecture", "来源讲", required=False)
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        if lecture_id is not None and library.lecture_by_id(lecture_id).course_id != course.id:
            raise HTTPException(400, "所选的讲不属于这门课")
        ExamPlanStore(library).save_inputs(course, lecture_id, clean_user_text(form.get("user_text", "")))
        return submit_job(request, library, course, "exam_plan", {"lecture": lecture_id})


@router.post("/courses/{course_id}/exam-plan/save")
async def save(request: Request, course_id: int) -> RedirectResponse:
    """保存表格；action=confirm 时同时确认，并按用户选的方案处理已有笔记。"""
    form = await read_form(request, LONG_FORM_BYTES, PLAN_FORM_FIELDS)
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        store = ExamPlanStore(library)
        stored = store.get(course)
        previous = stored.plan if stored and stored.plan else ExamPlan()
        previous_fingerprint = stored.confirmed_fingerprint if stored else ""
        plan = parse_plan(form, previous)
        store.save_edit(course, plan)
        if form.get("action") != "confirm":
            flash(request, "已保存考试方案（还没有确认）")
            return redirect(_anchor(course_id))
        course, changed = store.confirm(course)
        noted = library.noted_lecture_count(course.id)
        # 页面只要已有笔记和有方案就会显示二选一；到底改没改以这里 confirm 返回的 changed 为准。
        # 默认（没选或选了 keep）只更新打分与总复习；明确选 all 就一定重整（方案指纹没变也不静默忽略）。
        requested = noted > 0 and form.get("renotes", "keep") == "all"
        if changed and noted:
            # 先把没有版本记录的旧笔记标成上一版方案；选重新整理时，重做完的讲会改记成新版本
            stamp_notes_plan(library, course, previous_fingerprint)
        if requested and course.slides == "unset":
            flash(request, "已确认考试方案。这门课还没有选择是否提供课件，所以没有重新整理笔记；"
                           "请先在课程页选择，再点「按新方案重新整理」")
            return redirect(_anchor(course_id))
        if requested:
            # 方案变了：沿用原来的全课重整；方案没变（例如事后才点「重新整理」）：只重做过时的讲，
            # 没有过时的讲时重做全部已有笔记的讲
            ids = [] if changed else _renotes_lecture_ids(library, course)
            job = enqueue(request, library, course, "run", {"lectures": ids, "force": ["extract"]})
            return redirect(f"/jobs/{job}")
        job = _continue(request, library, course)
    if job is None:
        if changed and noted:
            flash(request, "已确认考试方案：已有笔记保持不变（只更新打分与总复习，总复习里相关章节会提示待更新）；"
                           "以后新处理的讲使用新方案")
        else:
            flash(request, "已确认考试方案" + ("" if changed else "（内容没有变化）"))
        return redirect(_anchor(course_id))
    return redirect(f"/jobs/{job}")


@router.post("/courses/{course_id}/exam-plan/clean-other")
async def clean_other(request: Request, course_id: int) -> RedirectResponse:
    """清理旧版本留下的空白「其他」题型行。

    已确认且没有未确认修改的方案：直接把已确认版本同步成清理后的指纹，并让按旧指纹整理的笔记跟着改记，
    所以不会出现「笔记过时」，也不会诱导用户花钱重整笔记（不调用 stamp_notes_plan）。
    """
    await read_form(request)
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        store = ExamPlanStore(library)
        stored = store.get(course)
        if stored is None or stored.plan is None:
            flash(request, "还没有考试方案，无需清理")
            return redirect(_anchor(course_id))
        plan, removed = strip_phantom_other_types(stored.plan)
        if not removed:
            flash(request, "没有需要清理的空白「其他」题型行")
            return redirect(_anchor(course_id))
        clean = course.exam_plan == "confirmed" and not plan_has_unconfirmed_edits(library, course)
        old_fingerprint = stored.confirmed_fingerprint
        store.save_edit(course, plan)
        if clean:
            new_fingerprint = store.sync_confirmed_fingerprint(course)
            rebase_notes_plan(library, course, old_fingerprint, new_fingerprint)
            flash(request, f"已清理 {removed} 条旧版空白「其他」题型；已有笔记无需重新整理（按题型复习会自动归类），不产生额外费用")
        else:
            flash(request, f"已清理 {removed} 条旧版空白「其他」题型；方案尚未确认，请点「保存并确认」使清理生效")
    return redirect(_anchor(course_id))


def _renotes_lecture_ids(library: Library, course: Course) -> list[int]:
    """要按新方案重新整理的讲：优先只重做过时的讲；没有过时的讲时用全部已有笔记的讲。"""
    stale = stale_note_lectures(library, course)
    ids = [lecture.id for lecture in stale]
    return ids or sorted(library.noted_lecture_ids(course.id))


@router.post("/courses/{course_id}/exam-plan/renotes")
async def renotes(request: Request, course_id: int) -> RedirectResponse:
    """按新方案重新整理笔记：默认全部讲；带 lecture（可多个）时只重做这几讲。"""
    form = await read_form(request, LONG_FORM_BYTES, 200)
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        ids = numbers(form.getlist("lecture"), "讲的编号") if form.getlist("lecture") else []
        for lecture_id in ids:
            if library.lecture_by_id(lecture_id).course_id != course.id:
                raise HTTPException(400, "所选的讲不属于这门课")
        if course.exam_plan != "confirmed":
            flash(request, "请先保存并确认考试方案，再按新方案重新整理笔记")
            return redirect(_anchor(course_id))
        if plan_has_unconfirmed_edits(library, course):
            flash(request, "考试方案有未保存并确认的修改：请先保存并确认，再按新方案重新整理笔记")
            return redirect(_anchor(course_id))
        if course.slides == "unset":
            flash(request, "先在这门课选择是否提供课件，再按新方案重新整理笔记")
            return redirect(_anchor(course_id))
        if not ids and not library.noted_lecture_count(course.id):
            flash(request, "这门课还没有整理过笔记，不用重新整理")
            return redirect(_anchor(course_id))
        job = enqueue(request, library, course, "run", {"lectures": ids, "force": ["extract"]})
    return redirect(f"/jobs/{job}")


@router.post("/courses/{course_id}/exam-plan/skip")
async def skip(request: Request, course_id: int) -> RedirectResponse:
    """跳过考试方案：接着处理还没完成的讲（已整理的笔记不重做）。"""
    await read_form(request)
    with library_of(request) as library:
        course = ExamPlanStore(library).skip(library.course_by_id(course_id))
        job = _continue(request, library, course)
    if job is None:
        flash(request, "已跳过考试方案：后续分析不使用考试方案，可以随时回来分析或填写")
        return redirect(_anchor(course_id))
    return redirect(f"/jobs/{job}")


def _continue(request: Request, library: Library, course: Course) -> int | None:
    """确认或跳过之后：只接着处理还没完成的讲（已有笔记不重做）。没有需要处理的讲时返回 None。"""
    from ..pipeline.run import FINISHED, STEPS

    lectures = library.lectures(course)
    if not lectures or course.slides == "unset":  # 课件关卡还没过：等用户在课程页选择后再处理
        return None
    if all(lecture.step_state(step) in FINISHED for lecture in lectures for step in STEPS):
        return None
    return enqueue(request, library, course, "run", {"lectures": [], "force": []})


# ---------- 表格 → 方案 ----------


def parse_plan(form: Form, previous: ExamPlan) -> ExamPlan:
    """读表格。每行的 ref 是原来那一条的序号：内容没改时保留原来的出处，改过或新增的行记为用户填写。"""
    components = _rows(form, "comp", ("name", "percent"), previous.components, MAX_ITEMS,
                       lambda row, old: _component(row, old))
    types = _rows(form, "qt", ("name", "key", "count", "points", "total", "note"), previous.question_types, MAX_TYPES,
                  lambda row, old: _question_type(row, old))
    rules = _rows(form, "rule", ("text", "type"), previous.answer_rules, MAX_ITEMS, lambda row, old: _rule(row, old))
    scope = _rows(form, "scope", ("kind", "text"), previous.scope, MAX_ITEMS, lambda row, old: _scope(row, old))
    plan = ExamPlan(
        exam_form=_text(form.get("exam_form", ""), 60),
        duration_minutes=int(_number(form.get("duration_minutes", ""), "考试时长")),
        total_points=_number(form.get("total_points", ""), "卷面总分"),
        components=components, question_types=types, answer_rules=rules, scope=scope,
    )
    filled = {name for name, check in CATEGORY_FILLED.items() if check(plan)}
    return plan.model_copy(update={"not_mentioned": [x for x in previous.not_mentioned if x not in filled]})


def _rows(form: Form, prefix: str, columns: tuple[str, ...], previous: list[T], limit: int,
          build: Callable[[dict[str, str], T | None], T | None]) -> list[T]:
    values = {column: form.getlist(f"{prefix}_{column}") for column in columns}
    refs = form.getlist(f"{prefix}_ref")
    count = max((len(v) for v in values.values()), default=0)
    result: list[T] = []
    for i in range(count):
        row = {column: (values[column][i] if i < len(values[column]) else "").strip() for column in columns}
        ref = refs[i] if i < len(refs) else ""
        old = previous[int(ref)] if ref.isdigit() and int(ref) < len(previous) else None
        item = build(row, old)
        if item is not None:
            result.append(item)
    if len(result) > limit:
        raise HTTPException(400, f"最多 {limit} 行")
    return result


def _evidence(old: Any, same: bool) -> PlanEvidence:
    """内容没改时沿用原来的出处，否则记为用户填写。"""
    return old.evidence if old is not None and same else PlanEvidence(source="user")


def _component(row: dict[str, str], old: PlanComponent | None) -> PlanComponent | None:
    name = _text(row["name"], 40)
    if not name:
        return None
    percent = _number(row["percent"], "成绩占比")
    same = old is not None and (old.name, old.percent) == (name, percent)
    return PlanComponent(name=name, percent=percent, evidence=_evidence(old, same))


def _question_type(row: dict[str, str], old: PlanQuestionType | None) -> PlanQuestionType | None:
    name = _text(row["name"], 40)
    key = row["key"] if row["key"] in QUESTION_TYPES else ""
    filled = any(row[k] for k in ("count", "points", "total", "note"))
    if name == "其他" and key and key != "other":
        name = QUESTION_TYPES[key]  # 下拉框已改选具体题型、名称还留着默认的「其他」：按题型名存
    elif (not name or name == "其他") and key in ("", "other") and not filled:
        return None  # 表格里新增的空白行（默认选中「其他」）：没填任何内容就不算一种题型
    if not name and key:
        name = QUESTION_TYPES[key]
    if not name:
        return None
    count = int(_number(row["count"], "题数"))
    points = _number(row["points"], "每题分值")
    total = _number(row["total"], "合计分值")
    note = _text(row["note"], MAX_TEXT)
    same = old is not None and (old.name, old.count, old.points_each, old.note) == (name, count, points, note)
    if count > 0 and points > 0:  # 合计由代码算；只给合计时才用填写的合计
        total = 0
    elif same and old is not None and not total:
        total = old.total_points
    return PlanQuestionType(name=name, key=key or "other", count=count, points_each=points, total_points=total,
                            note=note, evidence=_evidence(old, same))


def _rule(row: dict[str, str], old: PlanRule | None) -> PlanRule | None:
    text = _text(row["text"], MAX_TEXT)
    if not text:
        return None
    kind = _text(row["type"], 40)
    same = old is not None and (old.text, old.question_type) == (text, kind)
    return PlanRule(text=text, question_type=kind, evidence=_evidence(old, same))


def _scope(row: dict[str, str], old: PlanScope | None) -> PlanScope | None:
    text = _text(row["text"], MAX_TEXT)
    if not text:
        return None
    kind = row["kind"] if row["kind"] in SCOPE_LABELS else "include"
    same = old is not None and (old.kind, old.text) == (kind, text)
    return PlanScope(kind=kind, text=text, evidence=_evidence(old, same))  # type: ignore[arg-type]


def _text(value: str, limit: int) -> str:
    text = " ".join(value.split())
    if len(text) > limit:
        raise HTTPException(400, f"有一项内容超过 {limit} 字，请精简")
    return text


def _number(value: str, label: str) -> float:
    text = value.strip()
    if not text:
        return 0
    try:
        number = float(text)
    except ValueError:
        raise HTTPException(400, f"{label}要填数字（现在是「{text}」）") from None
    if not math.isfinite(number) or number < 0 or number > 100_000:
        raise HTTPException(400, f"{label}不正确：{text}")
    return number


def plan_context(library: Library, course: Course, cfg: AppConfig | None = None) -> dict[str, Any]:
    """课程页考试方案卡片要用的数据（cfg 给出时才计算「重新整理全部笔记」的费用与耗时预估）。"""
    stored = ExamPlanStore(library).get(course)
    lectures = library.lectures(course)
    noted = library.noted_lecture_count(course.id)
    source_id = stored.source_lecture_id if stored and stored.source_lecture_id else (
        lectures[0].id if lectures else None)
    plan = stored.plan if stored else None
    changed = bool(stored and plan and plan.fingerprint() != stored.confirmed_fingerprint)
    # 只要有笔记、有方案就显示二选一：这张表单正是修改已确认方案的地方，不能等「changed」算出来才显示
    choice = bool(noted and plan)
    stale = stale_note_lectures(library, course)
    estimate = None
    if choice and cfg is not None:
        try:
            estimate = estimate_renotes(cfg, library, course).describe()
        except Exception:  # 档案没配好等：不挡住页面，只是不显示预估
            estimate = None
    return {
        "exam_plan": plan,
        "exam_plan_stored": stored,
        "exam_plan_source": source_id,
        "exam_plan_noted": noted,
        "exam_plan_changed": changed,
        # 确认时给用户的二选一：只在已有笔记、且方案是新的或改过时出现
        "exam_plan_choice": choice,
        "exam_plan_estimate": estimate,
        # 笔记按旧版方案整理的讲：课程页一行灰字提示 + 「按新方案重新整理」入口
        "exam_plan_stale_notes": stale,
        "exam_plan_stale_label": _stale_label([lecture.seq for lecture in stale]),
        # 旧版本留下的空白「其他」题型行数：大于 0 时在题型表格上方提示一键清理
        "exam_plan_phantom_other_count": sum(is_phantom_other_type(t) for t in plan.question_types) if plan else 0,
        "QUESTION_TYPES": QUESTION_TYPES,
        "SCOPE_LABELS": SCOPE_LABELS,
    }


def _stale_label(seqs: list[int]) -> str:
    """「第 3、5 讲」；讲太多时只列前几讲，避免一行字过长。"""
    if not seqs:
        return ""
    shown = "、".join(str(seq) for seq in seqs[:5])
    return f"第 {shown} 讲" + (f"等 {len(seqs)} 讲" if len(seqs) > 5 else "")
