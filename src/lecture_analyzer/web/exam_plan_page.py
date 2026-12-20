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
import re
from typing import Any, Callable, Sequence, TypeVar

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from ..config import AppConfig
from ..exam_plans import (
    MAX_ITEMS, MAX_TEXT, MAX_TYPES, QUESTION_TYPES, SCOPE_LABELS, ExamPlan, ExamPlanStore, PlanChapterWeight,
    PlanComponent, PlanEvidence, PlanQuestionType, PlanRule, PlanScope, canonical_percent, clean_user_text,
    detect_allocation_suggestions, is_phantom_other_type, maybe_rebase_notes_on_allocation_change, percent_units,
    plan_has_unconfirmed_edits, rebase_notes_plan, stale_note_lectures, stamp_notes_plan, strip_phantom_other_types,
)
from ..knowledge import CourseMemory
from ..library import Course, Library
from ..pipeline.allocation import allocation_rules
from ..pipeline.materials import material_hits
from ..pipeline.renotes import estimate_renotes
from ..pipeline.review import kp_priority
from ..render import group_by_chapter
from .forms import (
    LONG_FORM_BYTES, Form, enqueue, flash, int_field, library_of, numbers, read_form, redirect, submit_job,
)

router = APIRouter()
PLAN_FORM_FIELDS = 1200  # 原有表格 + 章节分组（最多 30 行 × 3 列 + 每章一行归属），随章节下拉扩大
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
        chapters = [chapter for chapter, _ in group_by_chapter(CourseMemory(library).tree(course))]
        has_groups = bool(previous.chapter_weights) or any(
            name.strip() for name in form.getlist("cw_name"))
        memory_incomplete = course_memory_incomplete(library, course) if has_groups else False
        plan = parse_plan(form, previous, chapters, memory_incomplete=memory_incomplete)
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
            # 只改了分配规则（内容指纹不变）时，让旧笔记跟着新指纹走，不被判成按旧方案整理。
            # 必须用确认后从库里读回的对象做内容比较：落库重读会统一数值类型（如 share 的 0/0.0）。
            confirmed = store.get(course)
            confirmed_plan = confirmed.plan if confirmed and confirmed.plan else plan
            confirmed_fingerprint = confirmed.confirmed_fingerprint if confirmed else previous_fingerprint
            maybe_rebase_notes_on_allocation_change(
                library, course, previous, previous_fingerprint, confirmed_plan, confirmed_fingerprint)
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

    兼容例外（仅限验证过的空白占位行删除）：已确认且没有未确认修改的方案，删掉的行全部经
    is_phantom_other_type 验证为空白占位行（没有题数、分值和说明），才直接把已确认版本同步成清理后的
    指纹，并让按旧指纹整理的笔记跟着改记，所以不会出现「笔记过时」，也不会诱导用户花钱重整笔记
    （不调用 stamp_notes_plan）。其他任何内容变化都不走这条捷径。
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


MEMORY_INCOMPLETE_MESSAGE = "课程记忆正在重建或尚未整合完，完成后再核对章节分组"


def course_memory_incomplete(library: Library, course: Course) -> bool:
    """课程记忆是否处于重建中/未整合完：有记忆任务在跑，或有笔记的讲还没完整进入当前记忆。

    笔记知识点数用 SQL 计数，按讲调用 Library.notes 会反序列化整份笔记 JSON，课程页每次打开都走这里；
    不逐讲解析笔记正文。
    """
    from ..jobs import JobStore
    from ..pipeline.integrate import up_to_date

    if any(job.kind in ("rebuild", "run") for job in JobStore(library).active_jobs(course)):
        return True
    note_counts = {row["lecture_id"]: int(row["n"]) for row in library.conn.execute(
        "SELECT n.lecture_id AS lecture_id, "
        "COALESCE(json_array_length(n.notes_json, '$.knowledge_points'), 0) AS n "
        "FROM lecture_note n JOIN lecture l ON l.id = n.lecture_id WHERE l.course_id = ?",
        (course.id,))}
    if not note_counts:
        return False
    memory = CourseMemory(library)
    touched = {row["lecture_id"]: int(row["n"]) for row in library.conn.execute(
        "SELECT lecture_id, COUNT(*) AS n FROM kp_lecture "
        "WHERE lecture_id IN (SELECT id FROM lecture WHERE course_id = ?) GROUP BY lecture_id",
        (course.id,))}
    for lecture in library.lectures(course):
        if lecture.id not in note_counts:
            continue
        state = lecture.step_state("integrate")
        if state in ("stale", "failed") or (state not in ("", "done") and not up_to_date(memory, lecture)):
            return True
        if touched.get(lecture.id, 0) != note_counts[lecture.id]:
            return True
    return False


def parse_plan(form: Form, previous: ExamPlan, chapters_in_order: Sequence[str] | None = None, *,
               memory_incomplete: bool = False) -> ExamPlan:
    """读表格。每行的 ref 是原来那一条的序号：内容没改时保留原来的出处，改过或新增的行记为用户填写。

    chapters_in_order 给出当前课程记忆的章节顺序时，核对章名存在；不给（旧测试直接构造表单）时跳过该核对。
    """
    components = _rows(form, "comp", ("name", "percent"), previous.components, MAX_ITEMS,
                       lambda row, old: _component(row, old))
    types = _rows(form, "qt", ("name", "key", "count", "points", "total", "note"), previous.question_types, MAX_TYPES,
                  lambda row, old: _question_type(row, old))
    rules = _rows(form, "rule", ("text", "type"), previous.answer_rules, MAX_ITEMS, lambda row, old: _rule(row, old))
    scope = _rows(form, "scope", ("kind", "text"), previous.scope, MAX_ITEMS, lambda row, old: _scope(row, old))
    weights, weight_ids = _chapter_weights(form, previous.chapter_weights)
    weights = _assign_chapters(form, weights, weight_ids, chapters_in_order,
                               previous_weights=previous.chapter_weights,
                               memory_incomplete=memory_incomplete)
    plan = ExamPlan(
        exam_form=_text(form.get("exam_form", ""), 60),
        duration_minutes=int(_number(form.get("duration_minutes", ""), "考试时长")),
        total_points=_number(form.get("total_points", ""), "卷面总分"),
        components=components, question_types=types, answer_rules=rules, scope=scope,
        chapter_weights=weights,
        single_type_per_kp=form.get("single_type_per_kp") == "1",
        min_per_chapter=1 if form.get("min_per_chapter") == "1" else 0,
    )
    plan = plan.computed()  # 先补齐 rest 组余数，再校验合计 = 100（M13）
    _validate_chapter_weights(plan, chapters_in_order)
    filled = {name for name, check in CATEGORY_FILLED.items() if check(plan)}
    return plan.model_copy(update={"not_mentioned": [x for x in previous.not_mentioned if x not in filled]})


def _chapter_weights(
    form: Form, previous: list[PlanChapterWeight],
) -> tuple[list[PlanChapterWeight], list[str]]:
    """章节分布行：返回（有效分组，与之一一对应的稳定行标识）。

    行标识优先用模板提交的 cw_id；旧表单没有 cw_id 时用 ref 派生的 rN，新增行用 nN。
    同一表单里改名、新增、删除分组时，章节归组下拉用这个行标识引用分组，不依赖可编辑的名称。
    """
    names = form.getlist("cw_name")
    ranges = form.getlist("cw_range")
    percents = form.getlist("cw_percent")
    ids = form.getlist("cw_id")
    refs = form.getlist("cw_ref")
    count = max(len(names), len(ranges), len(percents), len(ids), len(refs))
    weights: list[PlanChapterWeight] = []
    row_ids: list[str] = []
    for i in range(count):
        row = {
            "id": (ids[i] if i < len(ids) else "").strip(),
            "name": (names[i] if i < len(names) else "").strip(),
            "range": (ranges[i] if i < len(ranges) else "").strip(),
            "percent": (percents[i] if i < len(percents) else "").strip(),
        }
        ref = refs[i] if i < len(refs) else ""
        old_index = _ref_index(ref, len(previous))
        old = previous[old_index] if old_index is not None else None
        item = _chapter_weight(row, old)
        if item is None:
            continue
        row_id = row["id"] or (f"r{old_index}" if old_index is not None else f"n{i}")
        if row_id in row_ids:
            raise HTTPException(400, "分组行标识重复，请刷新页面后重试")
        weights.append(item)
        row_ids.append(row_id)
    if len(weights) > MAX_ITEMS:
        raise HTTPException(400, f"最多 {MAX_ITEMS} 行")
    return weights, row_ids


def _chapter_weight(row: dict[str, str], old: PlanChapterWeight | None) -> PlanChapterWeight | None:
    """章节分布表格的一行：名称非空才算一组；空行返回 None。"""
    label = _text(row["name"], 40)
    chapter_range = _text(row["range"], 10)
    percent_text = row["percent"].strip()
    if not label:
        if chapter_range or percent_text:
            raise HTTPException(400, "分组名称不能为空")
        return None
    if not percent_text and chapter_range == "rest" and old is not None and old.percent_error:
        same = (old.label, old.chapter_range) == (label, chapter_range)
        return PlanChapterWeight(
            label=label, chapter_range=chapter_range, percent=0.0, percent_error=old.percent_error,
            chapters=list(old.chapters) if same else [], evidence=_evidence(old, same),
        )
    raw_percent = _number(percent_text, "章节占比")
    if raw_percent > 100:
        raise HTTPException(400, f"章节占比要在 0 到 100 之间：{percent_text}")
    percent = canonical_percent(raw_percent)
    if raw_percent > 0 and percent <= 0:
        raise HTTPException(400, f"章节占比要在 0 到 100 之间且保留两位小数后大于 0：{percent_text}")
    if percent <= 0 and chapter_range != "rest":
        raise HTTPException(400, f"章节占比要大于 0：{percent_text}")
    same = old is not None and (old.label, old.chapter_range, canonical_percent(old.percent)) == (
        label, chapter_range, percent)
    # 暂存旧行的绑定：普通提交由章节行覆盖；章节暂时为空时保留旧绑定，章节恢复后继续生效
    chapters = list(old.chapters) if old is not None else []
    return PlanChapterWeight(label=label, chapter_range=chapter_range, percent=percent, chapters=chapters,
                             evidence=_evidence(old, same))


def _assign_chapters(
    form: Form, weights: list[PlanChapterWeight], row_ids: Sequence[str],
    chapters_in_order: Sequence[str] | None, *, previous_weights: Sequence[PlanChapterWeight] = (),
    memory_incomplete: bool = False,
) -> list[PlanChapterWeight]:
    """章节归组表 → 每组绑定的章名；所有保存路径经过同一条绑定不变量。"""
    return _reconcile_chapter_bindings(
        previous_weights, weights, row_ids,
        [name.strip() for name in form.getlist("ch_name")],
        [group.strip() for group in form.getlist("ch_group")],
        chapters_in_order, memory_incomplete=memory_incomplete,
    )


def _reconcile_chapter_bindings(
    previous_weights: Sequence[PlanChapterWeight],
    weights: list[PlanChapterWeight],
    row_ids: Sequence[str],
    submitted_names: Sequence[str],
    submitted_choices: Sequence[str],
    chapters_in_order: Sequence[str] | None,
    *, memory_incomplete: bool = False,
) -> list[PlanChapterWeight]:
    """统一执行章节绑定不变量；保留分布时只允许三类合法离开，其他提交返回 400。

    1. 提交里有该章的行，且显式选了别的组；
    2. 删除该组或整套分布（删除组后原章仍须逐章显式重选）；
    3. 记忆完整、该章确实已不存在，且当前每一章都显式选组（改名复核完成）。
    """
    if not weights:
        return []  # 整套删除分布始终允许
    names = [name.strip() for name in submitted_names]
    choices = [choice.strip() for choice in submitted_choices]
    order = list(chapters_in_order) if chapters_in_order is not None else None
    current = set(order) if order is not None else None
    old_bindings = [(chapter, w.label) for w in previous_weights
                    if w.chapter_range != "rest" for chapter in w.chapters]
    labels = [w.label for w in weights]
    id_to_label = dict(zip(row_ids, labels))
    rest_labels = {w.label for w in weights if w.chapter_range == "rest"}
    would_bind = False
    if memory_incomplete:
        for name, choice in zip(names, choices):
            if not name or not choice:
                continue
            label = id_to_label.get(choice)
            if label is None and choice in labels:
                label = choice
            if label is not None and label not in rest_labels:
                would_bind = True
                break
    if memory_incomplete and (old_bindings or would_bind):
        raise HTTPException(400, MEMORY_INCOMPLETE_MESSAGE)
    by_label: dict[str, list[str]] = {}
    submitted: dict[str, str] = {}
    submitted_rows = any(names)
    review_required = bool(
        order is not None and any(chapter not in current for chapter, _label in old_bindings)
    )
    if submitted_rows:
        if len(choices) < len(names):
            choices += [""] * (len(names) - len(choices))
        seen_rows: set[str] = set()
        for name, choice in zip(names, choices):
            if not name:
                continue
            if name in seen_rows:
                raise HTTPException(400, f"章节「{name}」被重复提交")
            seen_rows.add(name)
            if order is not None and name not in current:
                raise HTTPException(400, f"章节「{name}」在当前课程记忆中不存在")
            if review_required and not choice:
                index = order.index(name) + 1 if name in current else 0
                prefix = f"第{index}章《{name}》" if index else f"章节「{name}」"
                raise HTTPException(400, f"{prefix}还没有选择所属分组，请选择后再保存")
            chosen = ""
            if choice:
                label = id_to_label.get(choice)
                if label is None:
                    # 兼容旧表单：ch_group 直接提交分组名
                    if choice in labels:
                        label = choice
                    else:
                        index = order.index(name) + 1 if name in current else 0
                        prefix = f"第{index}章《{name}》" if index else f"章节「{name}」"
                        raise HTTPException(
                            400, f"{prefix}选择的分组已删除或未填写名称，请重新选择所属分组")
                chosen = label
                by_label.setdefault(label, []).append(name)
            submitted[name] = chosen
        if review_required and order is not None:
            for chapter in order:
                if not submitted.get(chapter):
                    index = order.index(chapter) + 1
                    raise HTTPException(400, f"第{index}章《{chapter}》还没有选择所属分组，请选择后再保存")
    if order is not None:
        if not submitted_rows and not order:
            # 当前课程确实还没有任何章节：旧行保留原有绑定，新行保持未绑定
            return [w.model_copy(update={"chapters": [] if w.chapter_range == "rest"
                                         else list(w.chapters)}) for w in weights]
        # 只要本次提交带了章节行且保留章节分布，就必须覆盖当前课程的每一章：
        # 缺任何一章（例如重建中打开旧页、重建完成后提交）统一拒绝，不再区分有没有旧绑定
        if submitted_rows:
            for chapter in order:
                if chapter not in submitted:
                    raise HTTPException(400, "课程章节已更新，请刷新页面后重新核对分组")
        if old_bindings:
            if submitted_rows:
                for chapter, old_label in old_bindings:
                    if chapter not in current:
                        # 记忆完整且已通过上面的逐章复核检查：确实改名/消失，允许离开
                        continue
                    chosen = submitted[chapter]
                    if chosen == old_label or (chosen and chosen != old_label):
                        continue
                    index = order.index(chapter) + 1
                    raise HTTPException(400, f"第{index}章《{chapter}》还没有选择所属分组，请选择后再保存")
            else:
                if order and any(chapter in current for chapter, _label in old_bindings):
                    raise HTTPException(400, "课程章节已更新，请刷新页面后重新核对分组")
                if review_required and order:
                    raise HTTPException(400, f"第1章《{order[0]}》还没有选择所属分组，请选择后再保存")
    updated: list[PlanChapterWeight] = []
    for w in weights:
        if w.chapter_range == "rest":
            updated.append(w.model_copy(update={"chapters": []}))
            continue
        if submitted_rows:
            chosen = by_label.get(w.label, [])
        else:
            chosen = list(w.chapters)  # 没提交章节行（只改分组）：保留同组原绑定
        updated.append(w.model_copy(update={"chapters": chosen}))
    return updated


def _validate_chapter_weights(plan: ExamPlan, chapters_in_order: Sequence[str] | None) -> None:
    """保存前校验：组名非空不重复、百分比 0–100、至多一个 rest 组、合计 100、章名存在且组间不重叠。"""
    weights = plan.chapter_weights
    if not weights:
        return
    labels = [w.label.strip() for w in weights]
    if any(not label for label in labels):
        raise HTTPException(400, "分组名称不能为空")
    if len(set(labels)) != len(labels):
        raise HTTPException(400, "分组名称不能重复")
    if sum(1 for w in weights if w.chapter_range == "rest") > 1:
        raise HTTPException(400, "最多只能有一个「其余章节」分组（rest）")
    if not any(w.percent_error for w in weights):
        for w in weights:
            if w.percent <= 0 or w.percent > 100:
                raise HTTPException(400, f"分组「{w.label}」的占比要在 0 到 100 之间（不含 0）")
        if sum(percent_units(w.percent) for w in weights) != 10000:
            raise HTTPException(400, "各组占比合计必须等于 100%")
    order = list(chapters_in_order) if chapters_in_order is not None else None
    used: set[str] = set()
    for w in weights:
        if w.chapter_range == "rest":
            continue
        for chapter in w.chapters:
            if order and chapter not in order:
                raise HTTPException(400, f"章节「{chapter}」在当前课程记忆中不存在")
            if chapter in used:
                raise HTTPException(400, f"章节「{chapter}」不能同时属于多个分组")
            used.add(chapter)


def _ref_index(ref: str, count: int) -> int | None:
    """表格行的旧序号引用：空或超出范围返回 None；非十进制或超长引用直接 400。"""
    text = ref.strip()
    if not text:
        return None
    if len(text) > 9 or not text.isascii() or not text.isdigit():
        raise HTTPException(400, "行引用格式不正确")
    value = int(text)
    return value if value < count else None


def _rows(form: Form, prefix: str, columns: tuple[str, ...], previous: list[T], limit: int,
          build: Callable[[dict[str, str], T | None], T | None]) -> list[T]:
    values = {column: form.getlist(f"{prefix}_{column}") for column in columns}
    refs = form.getlist(f"{prefix}_ref")
    count = max((len(v) for v in values.values()), default=0)
    result: list[T] = []
    for i in range(count):
        row = {column: (values[column][i] if i < len(values[column]) else "").strip() for column in columns}
        ref = refs[i] if i < len(refs) else ""
        old_index = _ref_index(ref, len(previous))
        old = previous[old_index] if old_index is not None else None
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


_CHAPTER_NO_RE = re.compile(r"第\s*([0-9一二三四五六七八九十]+)\s*章")
_CN_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _cn_number(text: str) -> int | None:
    """章号里的中文数字（一～二十）或阿拉伯数字 → 整数。"""
    if text.isdigit():
        return int(text)
    if text in _CN_DIGITS:
        return _CN_DIGITS[text]
    if text.startswith("十") and len(text) == 2 and text[1] in _CN_DIGITS:
        return 10 + _CN_DIGITS[text[1]]
    if text == "二十":
        return 20
    return None


def _range_indices(range_text: str, total: int) -> list[int]:
    """chapter_range 提示在课程记忆顺序上对应的章序号（1 起）。"""
    text = range_text.strip()
    if not text or text == "rest":
        return []
    match = re.fullmatch(r"([1-9][0-9]*)(-([1-9][0-9]*)?)?", text)
    if match is None:
        return []
    start = int(match.group(1))
    if match.group(2) is None:
        end = start
    else:
        end = int(match.group(3)) if match.group(3) else total
    return [i for i in range(max(start, 1), min(end, total) + 1)]


def _preset_chapter_groups(weights: Sequence[PlanChapterWeight], chapters: Sequence[str]) -> dict[str, str]:
    """章节归组下拉的默认值。

    - 已有非 rest 分组按真实绑定成员展开；已有 rest 组用动态剩余章节；
    - 只有尚未绑定的新分组才按 chapter_range 提示预选，而且不能抢走已有绑定/rest 的章；
    - 没有绑定也没有范围提示的章，有 rest 时归 rest，否则未分组。
    """
    preset: dict[str, str] = {}
    present = set(chapters)
    missing_bound = any(
        weight.chapter_range != "rest" and any(chapter not in present for chapter in weight.chapters)
        for weight in weights
    )
    for weight in weights:
        if weight.chapter_range == "rest":
            continue
        for chapter in weight.chapters:
            if chapter in present and chapter not in preset:
                preset[chapter] = weight.label
    if missing_bound:
        # 任一组的绑定章消失：整张归组表进入「需要复核」状态，不再把未归组的章自动塞进范围提示/rest
        return preset
    unbound = [weight for weight in weights if weight.chapter_range != "rest" and not weight.chapters]
    total = len(chapters)
    for index, chapter in enumerate(chapters, start=1):
        if chapter in preset:
            continue
        for weight in unbound:
            if index in _range_indices(weight.chapter_range, total):
                preset[chapter] = weight.label
                break
    rest = next((w for w in weights if w.chapter_range == "rest"), None)
    if rest is not None:
        for chapter in chapters:
            if chapter not in preset:
                preset[chapter] = rest.label
    return preset


def chapter_rows(library: Library, course: Course, memory: CourseMemory, chapters: Sequence[str],
                 preset: dict[str, str]) -> tuple[list[dict[str, Any]], str]:
    """章节归组表的行（序号、章名、讲次、知识点数、可考数、线索、默认所属组）与章号不一致告警。"""
    tree = memory.tree(course)
    seqs_by_chapter: dict[str, set[int]] = {}
    lecture_ids_by_chapter: dict[str, set[int]] = {}
    signals_by_kp: dict[int, list] = {}
    for signal in memory.history_signals(course):
        signals_by_kp.setdefault(signal.key, []).append(signal)
    hits = material_hits(library, course)
    stats_by_chapter: dict[str, list[int]] = {}
    for kp in tree:
        chapter = kp.chapter or "未分章节"
        stat = stats_by_chapter.setdefault(chapter, [0, 0])
        stat[0] += 1
        priority = kp_priority(signals_by_kp.get(kp.key, []), len({a.seq for a in kp.appearances}),
                               hits.get(kp.key, []))
        if priority > 0:
            stat[1] += 1
        for appearance in kp.appearances:
            seqs_by_chapter.setdefault(chapter, set()).add(appearance.seq)
            lecture_ids_by_chapter.setdefault(chapter, set()).add(appearance.lecture_id)
    lectures = library.lectures(course)
    seq_of_id = {lecture.id: lecture.seq for lecture in lectures}
    title_of_id = {lecture.id: lecture.title or "" for lecture in lectures}
    refs_by_lecture = {lecture.id: library.note_pages(lecture.id) for lecture in lectures}
    from ..materials import MaterialStore
    all_refs = list(dict.fromkeys(ref for refs in refs_by_lecture.values() for ref in refs))
    page_titles = MaterialStore(library).page_titles(all_refs) if all_refs else {}

    rows: list[dict[str, Any]] = []
    mismatches: list[str] = []
    for index, chapter in enumerate(chapters, start=1):
        lecture_ids = sorted(lecture_ids_by_chapter.get(chapter, set()),
                             key=lambda lid: seq_of_id.get(lid, 0))
        seqs = sorted(seqs_by_chapter.get(chapter, set()))
        clues: list[str] = []
        numbers: list[int] = []
        for lid in lecture_ids:
            title = title_of_id.get(lid, "")
            found = [n for text in _CHAPTER_NO_RE.findall(title) if (n := _cn_number(text)) is not None]
            if found:
                clues.append(title[:24])
                numbers.extend(found)
        slide_titles = list(dict.fromkeys(
            page_titles[ref] for lid in lecture_ids for ref in refs_by_lecture.get(lid, [])
            if ref in page_titles and page_titles[ref]
        ))
        for title in slide_titles:
            found = [n for text in _CHAPTER_NO_RE.findall(title) if (n := _cn_number(text)) is not None]
            if found:
                numbers.extend(found)
        if slide_titles:
            clues.append("课件：" + "、".join(t[:16] for t in slide_titles[:2]))
        clue = "；".join(clues)
        if len(clue) > 60:
            clue = clue[:59] + "…"
        for number in numbers:
            if number != index:
                mismatches.append(f"第{index}章《{chapter}》的线索是第{number}章")
                break
        stat = stats_by_chapter.get(chapter, [0, 0])
        rows.append({
            "index": index, "name": chapter,
            "lectures": "、".join(str(seq) for seq in seqs) if seqs else "—",
            "kp_total": stat[0], "kp_studiable": stat[1],
            "clue": clue or "—",
            "group": preset.get(chapter, ""),
        })
    warning = ""
    if mismatches:
        warning = ("检测到教材/课件章号与课程章节顺序不完全一致（如 " + "；".join(mismatches[:3])
                   + "），当前按课程章节顺序预选，请核对每章所属分组。")
    return rows, warning


def plan_context(library: Library, course: Course, cfg: AppConfig | None = None,
                 fill_rules: bool = False) -> dict[str, Any]:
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

    memory = CourseMemory(library)
    chapters = [chapter for chapter, _ in group_by_chapter(memory.tree(course))]
    rules = allocation_rules(plan, chapters, has_unconfirmed_edits=changed) if plan is not None else None
    suggestions = detect_allocation_suggestions(plan) if plan is not None else []
    form_plan = plan
    if fill_rules and plan is not None and suggestions:
        update: dict[str, Any] = {}
        for suggestion in suggestions:
            if suggestion.kind == "distribution":
                update["chapter_weights"] = list(suggestion.weights)
            elif suggestion.kind == "exclusive":
                update["single_type_per_kp"] = True
            elif suggestion.kind == "min_per_chapter":
                update["min_per_chapter"] = 1
        if update:
            form_plan = plan.model_copy(update=update)

    preset = _preset_chapter_groups(form_plan.chapter_weights if form_plan else (), chapters)
    rows, warning = chapter_rows(library, course, memory, chapters, preset) if chapters else ([], "")
    has_bound_chapters = any(w.chapter_range != "rest" and w.chapters
                             for w in (plan.chapter_weights if plan else ()))
    has_group_rows = bool(form_plan and form_plan.chapter_weights) and bool(rows)
    memory_incomplete = bool(
        (has_bound_chapters or has_group_rows) and course_memory_incomplete(library, course)
    )
    if form_plan is not None:
        missing_names = list(dict.fromkeys(
            chapter for weight in form_plan.chapter_weights if weight.chapter_range != "rest"
            for chapter in weight.chapters if chapter not in chapters
        ))
        if missing_names:
            note = ("绑定的章节在课程记忆中已不存在：" + "、".join(missing_names)
                    + "。请核对下列章节归组，重新选择缺失章对应的分组后再保存。")
            warning = f"{warning} {note}".strip()
    summaries: dict[str, dict[str, int]] = {}
    for weight in (form_plan.chapter_weights if form_plan else ()):
        chosen = [row for row in rows if row["group"] == weight.label]
        summaries[weight.label] = {"count": len(chosen),
                                   "kp_total": sum(row["kp_total"] for row in chosen),
                                   "kp_studiable": sum(row["kp_studiable"] for row in chosen)}

    # 只读视图：已确认时展示分组、各组章节与生效状态
    distribution_state = ""
    constraints_state = ""
    if plan is not None and rules is not None:
        reasons = "；".join(rules.reasons)
        if plan.chapter_weights:
            distribution_state = "生效" if (rules.groups and not rules.reasons) else f"未生效：{reasons or '条件不满足'}"
        if plan.single_type_per_kp or plan.min_per_chapter >= 1:
            constraints_state = "生效" if rules.active else f"未生效：{reasons or '条件不满足'}"
        if course.exam_plan != "confirmed":
            paused = "考试方案已跳过，规则不执行" if course.exam_plan == "skipped" else "方案尚未确认，规则暂停执行"
            if plan.chapter_weights:
                distribution_state = f"未生效：{paused}"
            if plan.single_type_per_kp or plan.min_per_chapter >= 1:
                constraints_state = f"未生效：{paused}"
    if rules is not None and rules.groups:
        rest_labels = {w.label for w in (plan.chapter_weights if plan else ()) if w.chapter_range == "rest"}
        display_groups = [{"label": g.label, "chapters": list(g.chapters), "percent": g.percent,
                           "rest": g.label in rest_labels} for g in rules.groups]
    else:
        display_groups = [{"label": w.label, "chapters": list(w.chapters), "percent": w.percent,
                           "rest": w.chapter_range == "rest"}
                          for w in (plan.chapter_weights if plan else ())]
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
        # 章节分布与出题约束
        "exam_plan_form": form_plan,
        "exam_plan_rules": rules,
        "exam_plan_unconfirmed": changed,
        "exam_plan_memory_incomplete": memory_incomplete,
        "exam_plan_memory_incomplete_message": MEMORY_INCOMPLETE_MESSAGE,
        "exam_plan_suggestions": suggestions,
        "exam_plan_suggestion_text": "；".join(s.text for s in suggestions)[:200],
        "exam_plan_fill_rules": bool(fill_rules and suggestions),
        "exam_plan_distribution_state": distribution_state,
        "exam_plan_constraints_state": constraints_state,
        "exam_plan_display_groups": display_groups,
        "exam_plan_chapters": rows,
        "exam_plan_chapter_warning": warning,
        "exam_plan_group_summaries": summaries,
        "QUESTION_TYPES": QUESTION_TYPES,
        "SCOPE_LABELS": SCOPE_LABELS,
    }


def _stale_label(seqs: list[int]) -> str:
    """「第 3、5 讲」；讲太多时只列前几讲，避免一行字过长。"""
    if not seqs:
        return ""
    shown = "、".join(str(seq) for seq in seqs[:5])
    return f"第 {shown} 讲" + (f"等 {len(seqs)} 讲" if len(seqs) > 5 else "")
