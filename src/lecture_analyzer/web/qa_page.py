"""问答页：一门课里的多段对话。可以新开对话、接着追问、限定某一讲、随问题添加附件；提问作为轻任务在后台回答
（不会被正在跑的转写挡住），页面显示进度，答完自动刷新；没答成的问题留在对话里，显示原因，可以重新提问。
回答里的出处编号渲染成链接（见 app.py 的 cite 过滤器）。附件先通过本页的小接口上传到书库，提问时只提交编号。"""

from __future__ import annotations

import secrets
from contextlib import suppress

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from .. import dataflow
from ..conversations import QAStore, ThreadSummary
from ..job_runner import log_path
from ..jobs import Job, JobStore
from ..knowledge import CourseMemory
from ..library import Course, Library, LibraryError
from ..pipeline.qa import MAX_QUESTION_CHARS
from ..qa_attachments import (
    MAX_FILE_BYTES, MAX_FILES, AttachmentError, discard_attachment, discard_saved, get_attachment, human_size,
    mark_used, resolve_attachments, save_attachment,
)
from .forms import (
    LONG_FORM_BYTES, BodyTooLargeError, enqueue, flash, int_field, library_of, read_body_limited, read_form, redirect,
)
from .views import spine_color

router = APIRouter()


def _csrf_ok(request: Request) -> bool:
    supplied = request.headers.get("x-csrf", "")
    return bool(supplied) and secrets.compare_digest(supplied, request.app.state.csrf_token)


def _ready_lectures(library: Library, course: Course) -> set[int]:
    """已整合进课程记忆、可以限定范围提问的讲。"""
    return {a.lecture_id for kp in CourseMemory(library).tree(course) for a in kp.appearances}


def _job_thread(job: Job) -> int:
    """任务所属的对话编号；参数里没有或为 None 时按 0 处理。"""
    return int(job.params.get("thread") or 0)


def _thread_jobs(library: Library, course: Course, thread: int, answered_at: str) -> tuple[list[Job], list[Job]]:
    """这段对话里还在回答的问题，以及最后一次回答之后失败或取消的问题。"""
    jobs = [job for job in JobStore(library).of_kind(course, "qa") if _job_thread(job) == thread]
    pending = [job for job in jobs if not job.finished]
    failed = [job for job in jobs if job.state in ("failed", "cancelled") and job.updated_at > answered_at]
    return pending, failed


@router.post("/courses/{course_id}/qa/attachments")
async def upload_attachment(request: Request, course_id: int) -> Response:
    """接收拖进来的一个文件。文件名放在查询参数里，正文是文件本身（不依赖 multipart 解析库）。"""
    if not _csrf_ok(request):
        return JSONResponse({"error": "页面令牌已失效，请刷新页面后重试"}, status_code=403)
    with library_of(request) as library:
        try:
            library.course_by_id(course_id)
        except LibraryError:
            return JSONResponse({"error": "没有这门课"}, status_code=404)
    name = request.query_params.get("name", "")
    try:
        data = await read_body_limited(request, MAX_FILE_BYTES)
    except BodyTooLargeError:
        return JSONResponse({"error": f"附件超过 {MAX_FILE_BYTES // (1024 * 1024)} MB，请压缩或拆分后再上传"},
                            status_code=413)
    try:
        attachment = save_attachment(request.app.state.cfg.data_dir, course_id, name, data)
    except AttachmentError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"attachment": attachment.summary()})


@router.get("/courses/{course_id}/qa/attachments/{token}")
def download_attachment(request: Request, course_id: int, token: str) -> FileResponse:
    """查看或下载提问里的附件；只按随机编号查找，不接受路径。"""
    with library_of(request) as library:
        try:
            library.course_by_id(course_id)
        except LibraryError:
            raise HTTPException(404, "没有这门课") from None
    try:
        attachment = get_attachment(request.app.state.cfg.data_dir, course_id, token)
    except AttachmentError as exc:
        raise HTTPException(404, str(exc)) from None
    return FileResponse(
        attachment.path, media_type=attachment.mime, filename=attachment.name,
        content_disposition_type="inline",
        headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"},
    )


@router.delete("/courses/{course_id}/qa/attachments/{token}")
async def remove_attachment(request: Request, course_id: int, token: str) -> Response:
    """删除一个还没提交提问的上传；已提交的附件随对话保留。"""
    if not _csrf_ok(request):
        return JSONResponse({"error": "页面令牌已失效，请刷新页面后重试"}, status_code=403)
    with library_of(request) as library:
        try:
            library.course_by_id(course_id)
        except LibraryError:
            return JSONResponse({"error": "没有这门课"}, status_code=404)
    removed = discard_attachment(request.app.state.cfg.data_dir, course_id, token, only_unused=True)
    return JSONResponse({"removed": removed})


def _all_threads(library: Library, course: Course) -> list[ThreadSummary]:
    """这门课的所有对话：除已回答的对话外，还包含仅有进行中或失败任务的空对话，方便侧栏回看和删除。"""
    saved = QAStore(library).threads(course)
    seen = {t.thread for t in saved}
    extra: dict[int, ThreadSummary] = {}
    for job in JobStore(library).of_kind(course, "qa"):
        tid = _job_thread(job)
        if not tid or tid in seen:
            continue
        if job.finished and job.state != "failed":
            continue
        question = str(job.params.get("question") or "未命名提问")
        updated = job.updated_at or job.created_at
        prev = extra.get(tid)
        if prev is None or updated > prev.updated_at:
            extra[tid] = ThreadSummary(tid, question, 0, updated)
    return sorted([*saved, *extra.values()], key=lambda t: (t.updated_at, t.thread), reverse=True)


@router.get("/courses/{course_id}/qa", response_class=HTMLResponse)
def qa_page(request: Request, course_id: int, thread: int = 0, lecture: int = 0) -> HTMLResponse:
    """thread 为 0 时是新对话；lecture 为预先选好的提问范围（从讲的页面点「就这一讲提问」）。"""
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        store = QAStore(library)
        turns = store.thread(course, thread) if thread else []
        pending, failed = _thread_jobs(library, course, thread, turns[-1].created_at if turns else "")
        last_scope = turns[-1].lecture_id if turns else None  # 追问时默认沿用上一问的范围
        last_tutor = (bool(turns[-1].result.get("tutor")) if turns else
                      next((bool(job.params.get("tutor")) for job in [*pending, *failed]), False))
        ready = _ready_lectures(library, course)
        scope = lecture or last_scope or 0
        context = {
            "course": course, "spine": spine_color(course), "threads": _all_threads(library, course), "thread": thread,
            "turns": turns, "pending": pending, "failed": failed, "lectures": library.lectures(course),
            "scope": scope if scope in ready else 0, "ready": ready, "tutor_default": last_tutor,
            "has_memory": bool(ready), "max_chars": MAX_QUESTION_CHARS,
            "max_files": MAX_FILES, "max_file_bytes": MAX_FILE_BYTES, "max_file_size": human_size(MAX_FILE_BYTES),
            "qa_hosts": dataflow.qa_hosts(request.app.state.cfg),
        }
    return request.app.state.templates.TemplateResponse(request, "qa.html", context)


@router.post("/courses/{course_id}/qa")
async def ask(request: Request, course_id: int) -> RedirectResponse:
    form = await read_form(request, LONG_FORM_BYTES)
    question = form.get("question", "").strip()
    if not question:
        raise HTTPException(400, "请输入问题")
    if len(question) > MAX_QUESTION_CHARS:
        raise HTTPException(400, f"问题最多 {MAX_QUESTION_CHARS} 字")
    lecture_id = int_field(form, "lecture", "讲", required=False)
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        if lecture_id and library.lecture_by_id(lecture_id).course_id != course.id:
            raise HTTPException(400, "所选的讲不属于这门课")
        if lecture_id and lecture_id not in _ready_lectures(library, course):
            raise HTTPException(400, "这一讲还没有整合进课程记忆，先处理这一讲再提问")
        attachments = resolve_attachments(request.app.state.cfg.data_dir, course.id, form.getlist("attachment"))
        thread = int_field(form, "thread", "对话编号", required=False) or _new_thread(library, course)
        params = {"thread": thread, "question": question, "lecture_id": lecture_id,
                  "attachments": [attachment.summary() for attachment in attachments]}
        if form.get("tutor") == "1":  # 引导思考按这一轮提问保存；对话里的下一问沿用上一轮的选择
            params["tutor"] = True
        enqueue(request, library, course, "qa", params)
        for attachment in attachments:
            mark_used(request.app.state.cfg.data_dir, attachment)
    return redirect(f"/courses/{course_id}/qa?thread={thread}")


def _new_thread(library: Library, course: Course) -> int:
    """新对话的编号：已存的对话和提过问的对话（含还在回答、没答成的）都要避开。"""
    asked = [_job_thread(job) + 1 for job in JobStore(library).of_kind(course, "qa")]
    return max([QAStore(library).next_thread(course), *asked])


@router.post("/courses/{course_id}/qa/{thread}/delete")
async def delete_thread(request: Request, course_id: int, thread: int) -> RedirectResponse:
    await read_form(request)
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        store = QAStore(library)
        turns = store.thread(course, thread)
        jobs = [job for job in JobStore(library).of_kind(course, "qa")
                if _job_thread(job) == thread]
    # 删除前已经失败/取消的任务一并从任务表移除，避免空失败对话残留；正在排队/运行中的任务只取消并保留 cancelled 记录
    stale_ids = [job.id for job in jobs if job.state in ("failed", "cancelled")]
    for job in jobs:  # 还没答完的问题一并取消：答完后不会再把这段对话写回来
        if not job.finished:
            request.app.state.jobs.cancel(job.id)
    data_dir = request.app.state.cfg.data_dir
    with library_of(request) as library:
        QAStore(library).delete_thread(library.course_by_id(course_id), thread)
        if stale_ids:
            JobStore(library).remove(stale_ids)
    for saved in [turn.result.get("attachments") for turn in turns] + [job.params.get("attachments") for job in jobs]:
        discard_saved(data_dir, course_id, saved)
    for job_id in stale_ids:
        # Windows：日志还被别的进程或句柄占用时删不掉，忽略即可（与 job_runner.clear_failed 一致）
        with suppress(OSError):
            log_path(data_dir, job_id).unlink(missing_ok=True)
    # 删除对话后一并清掉本机 Harness 映射、登记过的原生会话与池中常驻进程；失败只记日志，不阻断删对话
    try:
        from ..llm.harness.broker import reset_scope_harness

        reset_scope_harness(request.app.state.cfg.data_dir, course_id, f"qa:{thread}")
    except Exception:  # noqa: BLE001
        pass
    return redirect(f"/courses/{course_id}/qa")


@router.post("/courses/{course_id}/qa/{thread}/reset")
async def reset_thread(request: Request, course_id: int, thread: int) -> RedirectResponse:
    """重置这段对话的 Harness 上下文：先取消在途的 QA 任务（经 Broker 取消对应会话的在途 turn），
    再清映射与登记过的原生会话，防止旧调用回写过期的 last_seen_turn_id。"""
    await read_form(request)
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        jobs = [job for job in JobStore(library).of_kind(course, "qa")
                if _job_thread(job) == thread and not job.finished]
    for job in jobs:
        request.app.state.jobs.cancel(job.id)
    from ..llm.harness.broker import reset_scope_harness

    reset_scope_harness(request.app.state.cfg.data_dir, course_id, f"qa:{thread}")
    flash(request, "已重置这段对话的上下文")
    return redirect(f"/courses/{course_id}/qa?thread={thread}")
