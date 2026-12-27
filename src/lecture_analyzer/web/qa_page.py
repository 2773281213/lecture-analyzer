"""问答页：一门课里的多段对话。可以新开对话、接着追问、限定某一讲、随问题添加附件；提问作为轻任务在后台回答
（不会被正在跑的转写挡住），页面显示进度，答完自动刷新；没答成的问题留在对话里，显示原因，可以重新提问。
回答里的出处编号渲染成链接（见 app.py 的 cite 过滤器）。附件先通过本页的小接口上传到书库，提问时只提交编号。"""

from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from .. import dataflow
from ..conversations import QAStore, QATurn, ThreadSummary
from ..docx_render import DOCX_MIME
from ..job_runner import log_path
from ..jobs import Job, JobStore
from ..knowledge import CourseMemory
from ..library import Course, Library, LibraryError, safe_name
from ..pipeline.ingest import page_file
from ..pipeline.qa import (
    ANSWER_STYLE_LABELS, ANSWER_STYLES, DEFAULT_ATTACHMENT_QUESTION, MAX_QUESTION_CHARS,
    current_homework_items, has_choice_prefix, label_base, preview_homework,
)
from ..pipeline.qa_export import (
    choice_quick_entries, demote_headings, merge_thread_questions, render_qa_docx, render_qa_markdown,
    strip_inference_prefix,
)
from ..qa_attachments import (
    MAX_FILE_BYTES, MAX_FILES, AttachmentError, discard_attachment, discard_saved, get_attachment, human_size,
    mark_used, resolve_attachments, save_attachment,
)
from .forms import (
    LONG_FORM_BYTES, MAX_FORM_BYTES, BodyTooLargeError, attachment_headers, enqueue, flash, int_field, library_of,
    read_body_limited, read_form, redirect,
)
from .looks_page import word_style

router = APIRouter()
_LOG = logging.getLogger(__name__)
MAX_BULK_REASK = 30
MAX_HINT_LECTURES = 3
MAX_REASK_NOTE_CHARS = 300
# 证据编号首字母对应的中文类型（与提示词里的证据分区一致）
EVIDENCE_KINDS: tuple[tuple[str, str], ...] = (
    ("N", "笔记"), ("T", "老师的话"), ("Q", "说到考试的话"), ("M", "资料里的题"),
    ("P", "课件"), ("E", "例题"), ("F", "你带的文件"),
)
_EVIDENCE_KIND_BY_CODE = dict(EVIDENCE_KINDS)


def mark_gone(data_dir: Path, course_id: int, asked: dict[str, Any]) -> None:
    """依据里的课件图片、随问题带的附件，文件已经不在的记下来（gone）：页面照样列出来，但不给点开是 404 的链接。"""
    def missing(token: str) -> bool:
        try:
            get_attachment(data_dir, course_id, token)
        except AttachmentError:
            return True
        return False

    gone = {str(item.get("id")): missing(str(item.get("id"))) for item in asked.get("attachments") or []}
    for item in asked.get("attachments") or []:
        item["gone"] = gone[str(item.get("id"))]
    for view in (asked.get("evidence") or {}).values():
        if view["id"][0] == "P":
            view["gone"] = not page_file(data_dir, view["material_id"], view["page_no"]).is_file()
        elif view["id"][0] == "F":
            token = str(view.get("token"))
            view["gone"] = gone[token] if token in gone else missing(token)


def evidence_summary(evidence: dict) -> str:
    """把一轮回答的证据按类型汇总成一行，如「出处 12 处：笔记 5、课件 4」（只列非零类型）。

    页面正文里的编号默认隐藏，出处折叠块需要一个能一眼看懂的标题；没有证据时返回空串，模板据此不渲染该块。
    """
    counts: dict[str, int] = {}
    for eid in (evidence or {}):
        label = _EVIDENCE_KIND_BY_CODE.get(str(eid)[:1].upper())
        if label:
            counts[label] = counts.get(label, 0) + 1
    total = sum(counts.values())
    if not total:
        return ""
    parts = [f"{label} {counts[label]}" for _code, label in EVIDENCE_KINDS if counts.get(label)]
    return f"出处 {total} 处：" + "、".join(parts)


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
        return JSONResponse({"error": "这一页打开太久了，刷新一下再试"}, status_code=403)
    with library_of(request) as library:
        try:
            library.course_by_id(course_id)
        except LibraryError:
            return JSONResponse({"error": "没有这门课"}, status_code=404)
    name = request.query_params.get("name", "")
    try:
        data = await read_body_limited(request, MAX_FILE_BYTES)
    except BodyTooLargeError:
        return JSONResponse({"error": f"文件超过 {MAX_FILE_BYTES // (1024 * 1024)} MB，压缩或拆开再加"},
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
        return JSONResponse({"error": "这一页打开太久了，刷新一下再试"}, status_code=403)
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


@router.post("/courses/{course_id}/qa/preview")
async def preview_attachments(request: Request, course_id: int) -> Response:
    """提交前只读预览：本机拆题并估算批次数和费用，不调用任何模型。"""
    if not _csrf_ok(request):
        return JSONResponse({"error": "这一页打开太久了，刷新一下再试"}, status_code=403)
    with library_of(request) as library:
        try:
            library.course_by_id(course_id)
        except LibraryError:
            return JSONResponse({"error": "没有这门课"}, status_code=404)
    try:
        raw = await read_body_limited(request, MAX_FORM_BYTES)
        payload = json.loads(raw.decode("utf-8")) if raw else {}
    except BodyTooLargeError:
        return JSONResponse({"error": "预览请求过大"}, status_code=413)
    except (UnicodeDecodeError, ValueError):
        return JSONResponse({"error": "预览请求格式不正确"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "预览请求格式不正确"}, status_code=400)
    tokens = payload.get("attachments")
    if not isinstance(tokens, list):
        return JSONResponse({"error": "附件列表格式不正确"}, status_code=400)
    question_range = str(payload.get("question_range") or "").strip()[:200]
    answer_style = str(payload.get("answer_style") or "").strip()
    question = str(payload.get("question") or "").strip()[:MAX_QUESTION_CHARS]
    if answer_style not in ANSWER_STYLES:
        answer_style = "default"
    if not tokens:
        return JSONResponse({"preview": {"mode": "single", "question_count": 0}})
    try:
        attachments = resolve_attachments(request.app.state.cfg.data_dir, course_id, [str(t) for t in tokens])
        summary = preview_homework(
            request.app.state.cfg, attachments, question_range=question_range, answer_style=answer_style,
            question=question)
    except (AttachmentError, LibraryError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"preview": summary})


def _qa_harness_context(cfg: object, course_id: int, thread: int) -> dict[str, int] | None:
    """只对启用持久 Harness 会话的问答线程读取上下文轮数与最近输入 token；非 Harness 档案返回 None。"""
    if thread <= 0:
        return None
    try:
        target = cfg.target_for_step("qa")  # type: ignore[attr-defined]
    except ValueError:
        return None
    if not target.is_harness or not target.uses_persistent_session:
        return None
    from ..llm.harness.broker import read_session_status

    status = read_session_status(cfg.data_dir, course_id, f"qa:{thread}")  # type: ignore[attr-defined]
    if not status:
        return None
    turns = int(status.get("turn_count") or 0)
    if turns <= 0:
        return None
    return {"turn_count": turns, "last_context_tokens": int(status.get("last_context_tokens") or 0)}


@router.get("/courses/{course_id}/qa", response_class=HTMLResponse)
def qa_page(request: Request, course_id: int, thread: int = 0, lecture: int = 0, kp: int = 0, about: str = "") -> HTMLResponse:
    """thread 为 0 时是新对话；lecture 为预先选好的提问范围（从讲的页面点「就这一讲提问」）；
    kp 是看重点 / 考前报告里「问一个问题」带来的考点编号，about 是没有编号的考点名（AI 整理好的），都只用来预填提问框。"""
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        store = QAStore(library)
        turns = store.thread(course, thread) if thread else []
        pending, failed = _thread_jobs(library, course, thread, turns[-1].created_at if turns else "")
        for asked in [*(turn.result for turn in turns), *(job.params for job in [*pending, *failed])]:
            mark_gone(request.app.state.cfg.data_dir, course_id, asked)
        last_scope = turns[-1].lecture_id if turns else None  # 追问时默认沿用上一问的范围
        last_tutor = (bool(turns[-1].result.get("tutor")) if turns else
                      next((bool(job.params.get("tutor")) for job in [*pending, *failed]), False))
        last_course_only = (
            bool(turns[-1].result.get("course_only"))
            and turns[-1].result.get("course_only_source") == "checkbox"
            if turns else next((bool(job.params.get("course_only")) for job in [*pending, *failed]), False)
        )
        last_style = (
            str(turns[-1].result.get("answer_style") or "default")
            if turns and turns[-1].result.get("answer_style_source") == "select"
            else next((str(job.params.get("answer_style")) for job in [*pending, *failed]
                       if job.params.get("answer_style") in ANSWER_STYLE_LABELS), "default")
        )
        ready = _ready_lectures(library, course)
        # 卡片上的「提问」带着知识点编号过来：只有「有课程记忆 + 查得到本课这个知识点 + 当前是新对话」时
        # 才预填一句「关于「××」：」并把焦点放进提问框；不自动提交，也不调用模型。
        prefill = ""
        if kp and not thread and ready:
            name = next((point.name for point in CourseMemory(library).tree(course) if point.key == kp), "")
            prefill = f"关于「{name}」：" if name else ""
        elif about.strip() and not thread and ready:
            prefill = f"关于「{about.strip()[:60]}」："
        scope = lecture or last_scope or 0
        has_multi_turns = any(bool(turn.result.get("questions")) for turn in turns)
        latest_multi_turn_id = next((turn.id for turn in reversed(turns) if turn.result.get("questions")), 0)
        current_unsolved = _unsolved_current_items(turns) if latest_multi_turn_id else []
        choice_quick_by_turn = {
            turn.id: entries
            for turn in turns
            if (entries := choice_quick_entries(turn.result.get("questions") or []))
        }
        context = {
            "course": course, "threads": _all_threads(library, course), "thread": thread,
            "answering": {_job_thread(job) for job in JobStore(library).of_kind(course, "qa") if not job.finished},
            "turns": turns, "pending": pending, "failed": failed, "lectures": library.lectures(course),
            "scope": scope if scope in ready else 0, "ready": ready, "tutor_default": last_tutor,
            "question_prefill": prefill,
            "course_only_default": last_course_only, "answer_style_default": last_style,
            "ANSWER_STYLE_LABELS": ANSWER_STYLE_LABELS, "has_multi_turns": has_multi_turns,
            "latest_multi_turn_id": latest_multi_turn_id,
            "current_homework_turn_ids": _current_homework_turn_ids(turns),
            "current_unsolved_count": len(current_unsolved),
            "choice_quick_by_turn": choice_quick_by_turn,
            "has_choice_prefix": has_choice_prefix,
            "strip_inference_prefix": strip_inference_prefix,
            "demote_headings": demote_headings,
            "evidence_summary": evidence_summary,
            "max_bulk_reask": MAX_BULK_REASK,
            "has_memory": bool(ready), "max_chars": MAX_QUESTION_CHARS,
            "max_files": MAX_FILES, "max_file_bytes": MAX_FILE_BYTES, "max_file_size": human_size(MAX_FILE_BYTES),
            "qa_hosts": dataflow.qa_hosts(request.app.state.cfg),
            "harness_context": _qa_harness_context(request.app.state.cfg, course_id, thread),
        }
    return request.app.state.templates.TemplateResponse(request, "qa.html", context)


def _validated_reask_indices(
    library: Library, course: Course, thread: int, attachments: Sequence[object], raw_values: Sequence[str],
) -> list[int]:
    """失败任务重试时保留原来的重答序号：必须指向当前作业里真实存在的题，且不能再带新附件。"""
    values = [value.strip() for value in raw_values if value.strip()]
    if not values:
        return []
    if attachments:
        raise HTTPException(400, "再问一次时不能加文件")
    if len(values) > MAX_BULK_REASK:
        raise HTTPException(400, f"一次最多再问 {MAX_BULK_REASK} 题")
    if any(not value.isdigit() or int(value) < 1 for value in values):
        raise HTTPException(400, "要再问的题号不对")
    if not thread:
        raise HTTPException(400, "没有说是哪一段问答")
    items = _thread_homework_items(QAStore(library).thread(course, thread))
    valid = {int(item["index"]) for item in items}
    indices = list(dict.fromkeys(int(value) for value in values))
    if any(index not in valid for index in indices):
        raise HTTPException(400, "这道题不在这段问答里")
    return indices


@router.post("/courses/{course_id}/qa")
async def ask(request: Request, course_id: int) -> RedirectResponse:
    form = await read_form(request, LONG_FORM_BYTES)
    question = form.get("question", "").strip()
    if len(question) > MAX_QUESTION_CHARS:
        raise HTTPException(400, f"问题最多 {MAX_QUESTION_CHARS} 字")
    answer_style = form.get("answer_style", "default").strip() or "default"
    if answer_style not in ANSWER_STYLES:
        raise HTTPException(400, "没有这种答法")
    question_range = form.get("question_range", "").strip()
    if len(question_range) > 200:
        raise HTTPException(400, "题号范围最多 200 字")
    lecture_id = int_field(form, "lecture", "讲", required=False)
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        if lecture_id and library.lecture_by_id(lecture_id).course_id != course.id:
            raise HTTPException(400, "所选的讲不属于这门课")
        if lecture_id and lecture_id not in _ready_lectures(library, course):
            raise HTTPException(400, "这一讲还没有整理好，先整理这一讲再问")
        attachments = resolve_attachments(request.app.state.cfg.data_dir, course.id, form.getlist("attachment"))
        if not question:
            if not attachments:
                raise HTTPException(400, "请输入问题")
            question = DEFAULT_ATTACHMENT_QUESTION
        thread = int_field(form, "thread", "对话编号", required=False)
        reask_indices = _validated_reask_indices(
            library, course, thread or 0, attachments, form.getlist("reask_index"))
        thread = thread or _new_thread(library, course)
        params: dict[str, object] = {
            "thread": thread, "question": question, "lecture_id": lecture_id,
            "attachments": [attachment.summary() for attachment in attachments],
        }
        if reask_indices:
            params["reask_indices"] = reask_indices
        if form.get("tutor") == "1":  # 引导思考按这一轮提问保存；对话里的下一问沿用上一轮的选择
            params["tutor"] = True
        if form.get("course_only") == "1":  # 只用课程内容按这一轮保存；追问时沿用上一轮的选择
            params["course_only"] = True
        if answer_style != "default":
            params["answer_style"] = answer_style
        if question_range:
            params["question_range"] = question_range
        if form.get("ocr_multi") == "1":
            params["ocr_multi"] = True
        enqueue(request, library, course, "qa", params)
        for attachment in attachments:
            mark_used(request.app.state.cfg.data_dir, attachment)
    return redirect(f"/courses/{course_id}/qa?thread={thread}")


def _thread_homework_items(turns: list[QATurn]) -> list[dict[str, object]]:
    """收集当前作业的合法题目（与按题号追问共用同一套止步规则）。"""
    return current_homework_items(turn.result for turn in turns)


def _current_homework_turn_ids(turns: Sequence[QATurn]) -> set[int]:
    """当前作业包含的轮次：倒序看到最近一条「非追问的多题轮」为止（与 current_homework_items 同一边界）。

    只有这些轮次才渲染「重答 / 补充提示」：同对话里上传新作业后，旧作业的卡片不能再去重答新作业的同号题。
    """
    ids: set[int] = set()
    for turn in reversed(turns):
        saved = turn.result.get("questions")
        if not isinstance(saved, list) or not saved:
            continue
        ids.add(turn.id)
        if not turn.result.get("reask"):
            break
    return ids


def _current_homework_lecture_id(turns: Sequence[QATurn]) -> int | None:
    """当前作业原定的讲次范围：整门课作业为 None，限定单讲作业返回那一讲。"""
    for turn in reversed(turns):
        if not turn.result.get("questions"):
            continue
        if not turn.result.get("reask"):
            return turn.lecture_id
    return None


def _unsolved_current_items(turns: list[QATurn]) -> list[dict[str, object]]:
    """当前作业仍未解决的题：已解决的自动扣除，失败（error）优先排在未找到（none）之前。"""
    unsolved = [
        item for item in _thread_homework_items(turns)
        if item.get("basis") not in ("course", "inference")
    ]
    unsolved.sort(key=lambda item: (0 if item.get("basis") == "error" else 1, int(item.get("index") or 0)))  # type: ignore[arg-type]
    return unsolved


def _canonical_ref_text(item: dict[str, object]) -> str:
    """只使用数据库里已存的题号与节号拼装规范引用，不信任前端传入的原始标签。

    单附件分节作业用「二、第 1 题」保留节号；label 带「2-」附件前缀时改用全局序号，
    追问解析器按序号能唯一定位（各附件重号时自然语言无法区分是哪一份附件）。
    """
    index = int(item["index"])  # type: ignore[arg-type]
    raw = str(item.get("label") or "")
    label = label_base(raw)
    if label == raw and "、" in label:
        section, number = label.split("、", 1)
        if section and number.isdigit():
            return f"{section}、第 {number} 题"
    return f"第 {index} 题"


def _validated_hint_seqs(
    library: Library, course: Course, raw_ids: list[str], ready: set[int],
) -> list[int]:
    """校验讲次提示：每个编号必须属于本课程且已整合进课程记忆，最多 3 讲。"""
    unique = list(dict.fromkeys(value.strip() for value in raw_ids if value.strip()))
    if len(unique) > MAX_HINT_LECTURES:
        raise HTTPException(400, f"一次最多提示 {MAX_HINT_LECTURES} 讲")
    seqs: list[int] = []
    for value in unique:
        if not value.isdigit() or int(value) < 1:
            raise HTTPException(400, "讲的编号不对")
        lecture_id = int(value)
        try:
            lecture = library.lecture_by_id(lecture_id)
        except LibraryError:
            raise HTTPException(400, "所选的讲不存在") from None
        if lecture.course_id != course.id:
            raise HTTPException(400, "所选的讲不属于这门课")
        if lecture.id not in ready:
            raise HTTPException(400, "选的这一讲还没有整理好")
        seqs.append(lecture.seq)
    return sorted(set(seqs))


@router.post("/courses/{course_id}/qa/reask")
async def reask(request: Request, course_id: int) -> RedirectResponse:
    """页内重答单题或一键重答未找到/失败题：服务端校验题号与讲次后拼装追问。"""
    form = await read_form(request, MAX_FORM_BYTES)
    thread = int_field(form, "thread", "对话编号", required=True)
    answer_style = form.get("answer_style", "default").strip() or "default"
    if answer_style not in ANSWER_STYLES:
        raise HTTPException(400, "没有这种答法")
    note = form.get("note", "").strip()
    if len(note) > MAX_REASK_NOTE_CHARS:
        raise HTTPException(400, f"补充说明最多 {MAX_REASK_NOTE_CHARS} 字")
    mode = form.get("reask_mode", "single").strip() or "single"
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        turns = QAStore(library).thread(course, thread)  # type: ignore[arg-type]
        if not turns:
            raise HTTPException(404, "这段问答里没有能再问的题")
        ready = _ready_lectures(library, course)
        hint_seqs: list[int] = []
        if mode == "unsolved":
            turn_id = int_field(form, "reask_turn", "问答轮次", required=False)
            if turn_id:
                target = next((t for t in turns if t.id == turn_id), None)
                if target is None or not isinstance(target.result.get("questions"), list):
                    raise HTTPException(400, "没找到要再问的题")
            elif not _thread_homework_items(turns):
                raise HTTPException(400, "没找到要再问的题")
            unsolved = _unsolved_current_items(turns)[:MAX_BULK_REASK]
            if not unsolved:
                raise HTTPException(400, "没有要再问的题了，都答好了")
            refs = "、".join(_canonical_ref_text(item) for item in unsolved)
            question = f"{refs}，请再仔细从课程笔记和课件中查找依据并作答"
            indices = [int(item["index"]) for item in unsolved]  # type: ignore[arg-type]
        else:
            raw_label = form.get("reask_label", "").strip()
            raw_index = form.get("reask_index", "").strip()
            items = _thread_homework_items(turns)
            matched = None
            if raw_index:  # 卡片重答优先用结构化序号定位：多附件重号时 label 无法唯一定位
                if not raw_index.isdigit() or int(raw_index) < 1:
                    raise HTTPException(400, "要再问的题号不对")
                matched = next((item for item in items if int(item["index"]) == int(raw_index)), None)
            if matched is None:
                matched = next(
                    (item for item in items
                     if raw_label and raw_label in (str(item.get("label") or ""), str(item.get("index") or ""))),
                    None,
                )
            if matched is None:
                raise HTTPException(400, "这道题不在这段问答里")
            hint_seqs = _validated_hint_seqs(library, course, form.getlist("hint_lecture"), ready)
            parts = [_canonical_ref_text(matched)]
            if hint_seqs:
                parts.append(f"答案可能在第 {'、'.join(map(str, hint_seqs))} 讲")
            parts.append(note or "请再仔细查找课程笔记和课件后重新作答")
            question = "，".join(parts)
            indices = [int(matched["index"])]
        # 没勾提示讲次时沿用原作业的讲次范围：限定单讲作业不会因为重答被悄悄放宽成整门课
        reask_lecture = None if mode == "single" and hint_seqs else _current_homework_lecture_id(turns)
        params: dict[str, object] = {
            "thread": thread, "question": question, "lecture_id": reask_lecture, "attachments": [],
            # 重答的题目用结构化序号传下去：多附件重号时自然语言无法唯一定位
            "reask_indices": indices,
        }
        if form.get("course_only") == "1":
            params["course_only"] = True
        if answer_style != "default":
            params["answer_style"] = answer_style
        enqueue(request, library, course, "qa", params)
    return redirect(f"/courses/{course_id}/qa?thread={thread}")


def _export_bundle(request: Request, course_id: int, thread: int, turn: int) -> tuple[Course, dict[str, object]]:
    with library_of(request) as library:
        try:
            course = library.course_by_id(course_id)
        except LibraryError:
            raise HTTPException(404, "没有这门课") from None
        turns = QAStore(library).thread(course, thread)
    if not turns:
        raise HTTPException(404, "这段问答还没有答案，没有可存的")
    try:
        data = merge_thread_questions(turns, turn_id=turn or None)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    return course, data


def _export_filename(course: Course, thread: int, turn: int, clean: bool, ext: str) -> str:
    """默认导出纯净版，文件名不再加后缀；只有显式要带出处的旧链接才标「-带出处」。"""
    suffix = f"-第{turn}轮" if turn else ""
    clean_tag = "" if clean else "-带出处"
    return f"{safe_name(course.name)}-问答-{thread}{suffix}{clean_tag}.{ext}"


@router.get("/courses/{course_id}/qa/{thread}/export.md")
def export_qa_markdown(request: Request, course_id: int, thread: int, turn: int = 0, clean: int = 1) -> Response:
    """默认导出纯净版；`?clean=0` 兼容旧的带出处版链接。"""
    course, data = _export_bundle(request, course_id, thread, turn)
    content = render_qa_markdown(course.name, data, clean=bool(clean))
    filename = _export_filename(course, thread, turn, bool(clean), "md")
    return Response(content, media_type="text/markdown; charset=utf-8", headers=attachment_headers(filename))


@router.get("/courses/{course_id}/qa/{thread}/export.docx")
def export_qa_docx(request: Request, course_id: int, thread: int, turn: int = 0, clean: int = 1,
                   size: str = "") -> Response:
    """默认导出纯净版；`?clean=0` 兼容旧的带出处版链接。"""
    course, data = _export_bundle(request, course_id, thread, turn)
    payload = render_qa_docx(course.name, data, clean=bool(clean), style=word_style(request, size))
    filename = _export_filename(course, thread, turn, bool(clean), "docx")
    return Response(payload, media_type=DOCX_MIME, headers=attachment_headers(filename))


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

        result = reset_scope_harness(request.app.state.cfg.data_dir, course_id, f"qa:{thread}")
        if result.busy or result.unconfirmed:
            _LOG.warning(
                "删除对话 %s/%s 后 Harness 清理未完全完成：cleaned=%d busy=%d unconfirmed=%s",
                course_id, thread, result.cleaned, result.busy, result.unconfirmed,
            )
    except Exception:  # noqa: BLE001
        _LOG.warning("删除对话 %s/%s 后 Harness 清理失败", course_id, thread, exc_info=True)
    return redirect(f"/courses/{course_id}/qa")


@router.post("/courses/{course_id}/qa/{thread}/reset")
async def reset_thread(request: Request, course_id: int, thread: int) -> RedirectResponse:
    """让它忘掉前面的对话：记下从哪一轮起不再带上，再重置本机工具那边的会话。先取消在途的 QA 任务（经 Broker 取消对应会话的在途 turn），
    再清映射与登记过的原生会话，防止旧调用回写过期的 last_seen_turn_id。"""
    await read_form(request)
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        jobs = [job for job in JobStore(library).of_kind(course, "qa")
                if _job_thread(job) == thread and not job.finished]
        QAStore(library).forget_before(course, thread)
    for job in jobs:
        request.app.state.jobs.cancel(job.id)
    from ..llm.harness.broker import reset_scope_harness

    result = reset_scope_harness(request.app.state.cfg.data_dir, course_id, f"qa:{thread}")
    if result.unconfirmed:
        flash(request, "以后再问不会带上前面的问答；电脑上的工具还没回话，不确定那边清掉没有", "warning")
    elif result.busy:
        flash(request, "以后再问不会带上前面的问答；电脑上的工具正忙，那边的记录没清掉，过一会儿再点一次", "warning")
    else:
        flash(request, "以后再问不会带上前面的问答，问过的都还在")
    return redirect(f"/courses/{course_id}/qa?thread={thread}")
