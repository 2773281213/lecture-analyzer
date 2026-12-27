"""网页书架的小型写操作：给讲加删标签、把讲移到别的课程、调整课程在书架上的顺序、记录知识点的复习进度，
提交考前报告和总复习任务，取消、暂停、继续、重试任务（单个或全部），清理失败的任务。

都用普通表单 POST，处理完重定向回页面（303）。表单读取与校验、任务提交见 forms.py；
后台任务的参数先完整校验（课程、讲次、资料、模型都存在）再入队。
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from ..books import ReviewDeleteResult, remove_report, remove_review
from ..exam_plans import ExamPlanStore
from ..jobs import Job, JobStore
from ..knowledge import CourseMemory
from ..library import Library, LibraryError
from ..pipeline.organize import move_lecture
from ..pipeline.report import build_plan
from ..pipeline.review_types import resolve_target_types
from ..pipeline.type_judgement import override_names, user_types
from ..render import group_by_chapter
from ..reports import ReportStore
from ..textnorm import normalize_zh
from .forms import (
    MAX_NAME_CHARS, enqueue, flash, int_field, library_of, numbers, read_form, redirect, submit_job, text_field,
)
from .views import course_progress

router = APIRouter()
REPORT_FORM_BYTES = 16 * 1024  # 考前分析的表单有很多复选框
REPORT_FORM_FIELDS = 400


@router.post("/lectures/{lecture_id}/tags")
async def add_tag(request: Request, lecture_id: int) -> RedirectResponse:
    form = await read_form(request)
    with library_of(request) as library:
        library.add_tag(lecture_id, form.get("tag", ""))
    return redirect(f"/lectures/{lecture_id}#organize")


@router.post("/lectures/{lecture_id}/tags/remove")
async def remove_tag(request: Request, lecture_id: int) -> RedirectResponse:
    form = await read_form(request)
    with library_of(request) as library:
        library.lecture_by_id(lecture_id)
        library.remove_tag(lecture_id, form.get("tag", ""))
    return redirect(f"/lectures/{lecture_id}#organize")


@router.post("/lectures/{lecture_id}/move")
async def move(request: Request, lecture_id: int) -> RedirectResponse:
    form = await read_form(request)
    course_id = int_field(form, "course_id", "课程编号")
    seq = int_field(form, "seq", "第几讲", required=False)
    with library_of(request) as library:
        lecture = library.lecture_by_id(lecture_id)
        move_lecture(library, request.app.state.cfg.data_dir, lecture, library.course_by_id(course_id), seq)
    return redirect(f"/lectures/{lecture_id}")


@router.post("/courses/{course_id}/position")
async def position(request: Request, course_id: int) -> RedirectResponse:
    form = await read_form(request)
    direction = form.get("direction")
    if direction not in ("up", "down"):
        raise HTTPException(400, "只能上移或下移")
    with library_of(request) as library:
        library.move_course(course_id, -1 if direction == "up" else 1)
    return redirect("/settings#shelf")


MAX_TOPIC_FIELDS = 200  # 合成的大题会带上每个组成知识点的编号


@router.post("/courses/{course_id}/reviewed", response_model=None)
async def reviewed(request: Request, course_id: int) -> Response:
    form = await read_form(request, max_fields=MAX_TOPIC_FIELDS)
    name = normalize_zh(form.get("name", ""))
    if not name or len(name) > MAX_NAME_CHARS:
        raise HTTPException(400, "考点的名字不对")
    key = int_field(form, "key", "考点编号")
    state = form.get("reviewed") == "1"
    members = set(numbers(form.getlist("kp"), "考点编号"))  # 合成的大题：组成它的知识点一起标记
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        if members:
            for kp in CourseMemory(library).tree(course):
                if kp.key in members and state:
                    library.set_reviewed(course_id, normalize_zh(kp.name), True)
                elif kp.key in members:
                    library.clear_reviewed(course_id, kp.norm_names)
        elif state:
            library.set_reviewed(course_id, name, True)
        else:
            # 取消已复习时同时清除该知识点及其全部归一化别名，防止课程记忆重建改名后旧别名导致状态卡死
            names = {name}
            for kp in CourseMemory(library).tree(course):
                if kp.key == key:
                    names.update(kp.norm_names)
                    break
            library.clear_reviewed(course_id, names)
        if "application/json" in request.headers.get("accept", "").lower():
            return JSONResponse({"ok": True, "key": key, "reviewed": state, **course_progress(library, course)})
    if form.get("back") == "review":
        params: list[tuple[str, str]] = []
        if form.get("mode") == "types":
            params.append(("mode", "types"))
            qtype = form.get("type", "").strip()[:MAX_NAME_CHARS]
            if qtype:
                params.append(("type", qtype))
        if form.get("focus") == "1":
            params.append(("focus", "1"))
        query = f"?{urlencode(params)}" if params else ""
        raw_anchor = form.get("anchor", "").strip()
        anchor = raw_anchor if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", raw_anchor) else f"k-{key}"
        return redirect(f"/courses/{course_id}/review{query}#{anchor}")
    if form.get("back") == "report":
        # 考前报告卡片上的勾选：回到那份报告的同一个考点（锚点由页面给出 p-<考点编号>）
        report_id = int_field(form, "report_id", "报告编号", required=False)
        raw_anchor = form.get("anchor", "").strip()
        anchor = raw_anchor if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", raw_anchor) else f"p-{key}"
        if report_id is not None:
            return redirect(f"/reports/{report_id}#{anchor}")
    return redirect(f"/courses/{course_id}#k-{key}")


# ---------- 考前报告、总复习 ----------


@router.post("/courses/{course_id}/report")
async def submit_report(request: Request, course_id: int) -> RedirectResponse:
    form = await read_form(request, REPORT_FORM_BYTES, REPORT_FORM_FIELDS)
    params = {
        "lectures": numbers(form.getlist("lecture"), "第几讲"),
        "tag": form.get("tag", "").strip()[:MAX_NAME_CHARS],
        "materials": numbers(form.getlist("material"), "资料编号"),
        "models": [name.strip() for name in form.getlist("model") if name.strip()][:8],
    }
    cfg = request.app.state.cfg
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        try:  # 入队前先完整校验，参数不对时直接提示，而不是等任务失败
            build_plan(cfg, library, course, params["lectures"], params["tag"], params["materials"], params["models"])
        except ValueError as exc:  # ConfigError：模型档案不存在或能力不够
            raise LibraryError(str(exc)) from None
        return submit_job(request, library, course, "report", params, f"/courses/{course_id}#report",
                          "开始写考前报告，可以离开这一页")


@router.post("/reports/{report_id}/delete")
async def delete_report(request: Request, report_id: int) -> RedirectResponse:
    await read_form(request)
    with library_of(request) as library:
        report = ReportStore(library).get(report_id)
        course = library.course_by_id(report.course_id)
        remove_report(library, request.app.state.cfg.data_dir, course, report)
    flash(request, f"已删除「{report.title}」")
    return redirect(f"/courses/{course.id}#analysis")


@router.post("/courses/{course_id}/review/generate")
async def submit_review(request: Request, course_id: int) -> RedirectResponse:
    form = await read_form(request)
    chapter = text_field(form, "chapter", "章的名字", limit=200)
    question_type = text_field(form, "question_type", "题型名称", limit=80)
    classify_only = form.get("classify_only") == "1"
    mode = form.get("mode", "points")
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        params: dict[str, Any] = {"all": form.get("all") == "1"}
        if mode == "types":
            params["mode"] = "types"
            if classify_only or question_type:
                if not CourseMemory(library).tree(course):
                    raise LibraryError("这门课还没有考点，先整理好一讲")
            if question_type:
                targets, _ = resolve_target_types(ExamPlanStore(library).active(course))
                if question_type not in {target.name for target in targets}:
                    raise LibraryError(f"这门课没有题型「{question_type}」")
                params["question_type"] = question_type
            if classify_only:
                params["classify_only"] = True
        elif chapter:
            chapters = {name for name, _ in group_by_chapter(CourseMemory(library).tree(course))}
            if not chapters:
                raise LibraryError("这门课还没有考点，先整理好一讲")
            if chapter not in chapters:
                raise LibraryError(f"这门课没有这一章「{chapter}」")
            params["chapter"] = chapter
        return submit_job(request, library, course, "review", params, _review_url(course_id, params, _keep(form)),
                          "开始写讲义，做好一部分换上一部分")


@router.post("/courses/{course_id}/review/move")
async def move_type(request: Request, course_id: int) -> RedirectResponse:
    """把知识点（合成的大题是几个一起）改放到别的题型；to 为空时恢复自动判断。用户改的优先，重新判断也不会改回去。

    was 是「撤销」带回来的：每个知识点改放之前的题型（「编号:题型」，题型为空是当时由软件判断），几个一起改的一次放回。"""
    form = await read_form(request, max_fields=MAX_TOPIC_FIELDS)
    keys = set(numbers(form.getlist("kp"), "考点编号"))
    to = text_field(form, "to", "题型名称", limit=80)
    params = [("mode", "types")]
    if current := text_field(form, "type", "题型名称", limit=80):
        params.append(("type", current))
    if form.get("focus") == "1":
        params.append(("focus", "1"))
    params += _keep(form)
    was = dict(value.split(":", 1) for value in form.getlist("was") if ":" in value)
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        targets, _ = resolve_target_types(ExamPlanStore(library).active(course))
        for name in {to, *was.values()} - {"", *(target.name for target in targets)}:
            raise LibraryError(f"这门课没有题型「{name}」")
        memory = CourseMemory(library)
        tree = memory.tree(course)
        points = [kp for kp in tree if kp.key in keys]
        if not points:
            raise LibraryError("没有找到要改放的考点，刷新页面再试一次")
        taken = {normalize_zh(kp.name) for kp in tree}
        before = user_types(library, course, tree, {target.name for target in targets})
        memory.set_type_overrides(course_id, [name for kp in points for name in override_names(kp, taken)], "")
        for name in {was.get(str(kp.key), to) for kp in points} - {""}:
            memory.set_type_overrides(
                course_id, [normalize_zh(kp.name) for kp in points if was.get(str(kp.key), to) == name], name)
    names = "、".join(kp.name for kp in points[:3]) + (f" 等 {len(points)} 个考点" if len(points) > 3 else "")
    if was:
        flash(request, f"撤销了，「{names}」放回了原来的题型")
    else:
        undo = [("kp", str(kp.key)) for kp in points] + [("was", f"{kp.key}:{before.get(kp.key, '')}") for kp in points]
        undo += [("type", current)] * bool(current) + [("anchor", f"k-{points[0].key}")]
        undo += [("focus", "1")] * (form.get("focus") == "1")
        flash(request, f"已把「{names}」改放到{to}，以后重新整理也按你改的来" if to else f"「{names}」已恢复自动判断",
              undo=(f"/courses/{course_id}/review/move", undo))
    # 改放以后这一条不在原来的题型里了：回到它旁边那一条，不用从头再找
    anchor = form.get("anchor", "").strip()
    return redirect(f"/courses/{course_id}/review?{urlencode(params)}"
                    + (f"#{anchor}" if re.fullmatch(r"k-\d{1,9}", anchor) else ""))


@router.post("/courses/{course_id}/review/delete")
async def delete_review(request: Request, course_id: int) -> RedirectResponse:
    form = await read_form(request)
    mode = form.get("mode", "points").strip() or "points"
    if mode not in ("points", "types", "both"):
        raise HTTPException(400, "未知的复习模式")
    chapter = text_field(form, "chapter", "章的名字", limit=200) or None
    question_type = text_field(form, "question_type", "题型名称", limit=80) or None
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        outcome = remove_review(
            library, request.app.state.cfg.data_dir, course,
            mode=mode, chapter=chapter, question_type=question_type,
        )
    flash(request, _review_delete_message(mode, chapter, question_type, outcome))
    if form.get("back") == "course":
        return redirect(f"/courses/{course_id}#review-modes")
    if form.get("back") == "analysis":
        # 课程页没有章节时没有「总复习」区域（#review-modes），回到页面上确实存在的考前分析
        return redirect(f"/courses/{course_id}#analysis")
    if form.get("back") == "settings":  # 课程设置里「删掉剩下的讲义」
        return redirect(f"/courses/{course_id}/settings")
    params = [("mode", "types" if mode == "types" else "points")]
    if mode == "types" and question_type:
        params.append(("type", question_type[:MAX_NAME_CHARS]))
    if form.get("focus") == "1":
        params.append(("focus", "1"))
    params += _keep(form)
    return redirect(f"/courses/{course_id}/review?{urlencode(params)}")


def _keep(form: dict[str, str]) -> list[tuple[str, str]]:
    """看重点里交上来的（review.js 加的 keep）：原来是当真在看的，回去以后也还是；临时看一眼的回去还是临时看。"""
    return [("keep", "1")] if form.get("keep") == "1" else []


def _review_delete_message(
    mode: str, chapter: str | None, question_type: str | None, outcome: ReviewDeleteResult,
) -> str:
    if not outcome.deleted:
        return "没有可以删除的讲义"
    if chapter:
        return f"已删除「{chapter}」的讲义"
    if question_type:
        return f"已删除「{question_type}」的讲义"
    if mode == "points":
        return f"已删除全部 {outcome.chapters} 章讲义"
    if mode == "types":
        if outcome.types and outcome.cleared_type_map:
            return f"已删除 {outcome.types} 种题型的讲义和自动分好的题型"
        if outcome.types:
            return f"已删除 {outcome.types} 种题型的讲义"
        return "已清掉自动分好的题型"
    parts: list[str] = []
    if outcome.chapters:
        parts.append(f"{outcome.chapters} 章讲义")
    if outcome.types:
        parts.append(f"{outcome.types} 种题型讲义")
    elif outcome.cleared_type_map:
        parts.append("自动分好的题型")
    return "已删除这门课的讲义（" + "、".join(parts) + "）"


# ---------- 后台任务：取消、暂停、继续、重试 ----------
# 单个任务的按钮在任务页和任务列表里都有：表单带 back=jobs 时回到任务列表，否则回到这个任务的页面。
# 「全部暂停 / 全部继续 / 全部重试 / 清理失败」在任务列表页顶部。


def _review_url(course_id: int, params: dict[str, Any], keep: list[tuple[str, str]]) -> str:
    """提交总复习后回到原来那个视图；按章节也写明 mode，不然有 AI 整理成品的课会打开成品页。"""
    query = [("mode", "types" if params.get("mode") == "types" else "points")]
    if params.get("mode") == "types" and params.get("question_type"):
        query.append(("type", params["question_type"]))
    return f"/courses/{course_id}/review?{urlencode(query + keep)}"


def _back(form: dict[str, str], job: Job) -> str:
    """单个任务的按钮按完回哪里：课程页的提示条回课程页，任务列表回列表，其余回这个任务的页面。"""
    if form.get("back") == "shelf":
        return "/"
    if form.get("back") == "course" and job.course_id is not None:
        anchor = {"exam_plan": "exam-plan", "import_material": "materials", "process_material": "materials"}
        return f"/courses/{job.course_id}#{anchor.get(job.kind, 'chapters')}"
    if form.get("back") == "handoff" and job.params.get("handoff"):  # 停下核对：回到这一次整理
        return f"/handoffs/{int(job.params['handoff'])}/check"
    return "/jobs" if form.get("back") == "jobs" else f"/jobs/{job.id}"


@router.post("/jobs/pause-all")
async def pause_all_jobs(request: Request) -> RedirectResponse:
    await read_form(request)
    count = request.app.state.jobs.pause_all()
    flash(request, f"{count} 件都停下了，随时可以接着做" if count else "没有正在做的")
    return redirect("/jobs")


@router.post("/jobs/resume-all")
async def resume_all_jobs(request: Request) -> RedirectResponse:
    await read_form(request)
    count = request.app.state.jobs.resume_all()
    flash(request, f"{count} 件都接着做了" if count else "没有停下的")
    return redirect("/jobs")


@router.post("/jobs/retry-all")
async def retry_all_jobs(request: Request) -> RedirectResponse:
    await read_form(request)
    with library_of(request) as library:
        jobs = JobStore(library).retry_candidates()
        new_ids = {_resubmit(request, library, job) for job in jobs}
    flash(request, f"{len(new_ids)} 件都在重新做了" if new_ids else "没有要再试的")
    return redirect("/jobs")


@router.post("/jobs/clear-failed")
async def clear_failed_jobs(request: Request) -> RedirectResponse:
    """删除失败和已取消的任务记录（只删记录和日志，已处理好的内容、已完成的步骤不受影响）。"""
    await read_form(request)
    count = request.app.state.jobs.clear_failed()
    flash(request, f"删掉了 {count} 条没做成的记录" if count else "没有没做成的记录")
    return redirect("/jobs")


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(request: Request, job_id: int) -> RedirectResponse:
    form = await read_form(request)
    with library_of(request) as library:
        job = JobStore(library).get(job_id)  # 没有这个任务时提示
    request.app.state.jobs.cancel(job_id)  # 已经结束的任务不受影响
    return redirect(_back(form, job))


@router.post("/jobs/{job_id}/pause")
async def pause_job(request: Request, job_id: int) -> RedirectResponse:
    form = await read_form(request)
    with library_of(request) as library:
        job = JobStore(library).get(job_id)
    if not request.app.state.jobs.pause(job_id):
        flash(request, "这件事已经做完了，不用停", "error")
    return redirect(_back(form, job))


@router.post("/jobs/{job_id}/resume")
async def resume_job(request: Request, job_id: int) -> RedirectResponse:
    form = await read_form(request)
    with library_of(request) as library:
        job = JobStore(library).get(job_id)
    if not request.app.state.jobs.resume(job_id):
        flash(request, "这件事没有停下，不用再点", "error")
    return redirect(_back(form, job))


@router.post("/jobs/{job_id}/retry")
async def retry_job(request: Request, job_id: int) -> RedirectResponse:
    form = await read_form(request)
    with library_of(request) as library:
        job = JobStore(library).get(job_id)
        if not job.retryable:
            flash(request, "这件事已经做成了，不用再试", "error")
            return redirect(_back(form, job))
        new_id = _resubmit(request, library, job)
        new = JobStore(library).get(new_id)
    if form.get("back") == "course":
        flash(request, "接着做了，做好的部分不会重来")
    return redirect(_back(form, new))


def _resubmit(request: Request, library: Library, job: Job) -> int:
    """按原来的课程、类型和参数重新提交（同样的任务还没结束时用那个任务），返回任务编号。
    重做到一半的接着做：已经重做好的讲和步骤不再做一遍。"""
    course = library.course_by_id(job.course_id) if job.course_id is not None else None
    return enqueue(request, library, course, job.kind, job.continued_params)
