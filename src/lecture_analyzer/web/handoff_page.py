"""「交给 AI 整理」的网页部分：总复习页里的入口和成品列表、结果页、下载、手动导入。

整理的过程和对话都在 Claude Code / Antigravity / CodexHost 那边；这里只负责交出去、显示在等结果、收回来。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, TypeVar

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from ..config import AppConfig
from ..docx_render import DOCX_MIME, markdown_to_docx
from ..exam_plans import ExamPlanStore
from ..handoff import codexhost
from ..handoff.importer import checked_markdown, final_markdown, harness_channel, last_report, write_fix_list
from ..handoff.runners import (
    CODEXHOST, EFFORTS, NATIVE, NATIVE_HARNESSES, RUNNER_LABELS, RunnerError, fetch_result, harness_label,
    missing_package, require_package,
)
from ..handoff.service import (
    MAX_REQUIREMENTS_CHARS, MAX_TYPES_CHARS, AlreadyWaiting, abandon, hand_off, reopen, status, switch,
)
from ..handoff.sources import CourseSources
from ..handoff.store import WAITING, Handoff, HandoffResult, HandoffStore
from ..library import Course, Library, LibraryError, safe_name
from ..llm.harness.discovery import resolve_harness_command
from ..ui_state import load_ui, save_place
from ..user_marks import set_topic_seen
from .ai_doc import cite_places
from .ai_page import WRITTEN, ai_view, panel_values, step_of
from .forms import (
    LONG_FORM_BYTES, MAX_NAME_CHARS, Form, attachment_headers, enqueue, flash, int_field, library_of, read_form, redirect,
    text_field,
)
from .hear import media_at
from .looks_page import word_style
from .part_export import is_part, result_part
from .points import back_link, pick_view, view_sizes

router = APIRouter()
T = TypeVar("T")
MAX_SHORT = 120
MAX_CITE_CHARS = 4000


def handoff_view(library: Library, course: Course, cfg: AppConfig) -> dict[str, Any]:
    """总复习页里这一块要用的数据。"""
    store = HandoffStore(library)
    handoffs = store.list(course)
    previous = handoffs[0].params if handoffs else {}
    waiting = [{
        "item": item, "label": harness_label(item.harness), "via": RUNNER_LABELS.get(item.runner, item.runner),
        "codexhost": item.runner == CODEXHOST, "product": fetch_result(Path(item.package_dir)) is not None,
        "check": last_report(cfg.data_dir, item.id), "missing": missing_package(Path(item.package_dir)),
    } for item in handoffs if item.state == WAITING]
    return {
        "waiting": waiting, "results": [result_row(result) for result in store.results(course)],
        "targets": _targets(cfg),
        "question_types": str(previous.get("question_types") or "") or _plan_types(library, course),
        "requirements": str(previous.get("requirements") or ""),
    }


def _targets(cfg: AppConfig) -> dict[str, Any]:
    """「交给谁」那一排选项要用的：直接打开窗口的两家和思考强度。"""
    return {"native": [{"id": kind, "label": harness_label(kind),
                        "installed": resolve_harness_command(kind, "") is not None,
                        "model": channel.model if (channel := harness_channel(cfg, kind)) is not None else ""}
                       for kind in NATIVE_HARNESSES],
            "efforts": EFFORTS}


def _plan_types(library: Library, course: Course) -> str:
    """没交接过时，用考试方案里的题型当初值（有题数的才写题数）。"""
    stored = ExamPlanStore(library).get(course)
    types = stored.plan.question_types if stored is not None and stored.plan is not None else []
    return "，".join(f"{item.name} {item.count} 道" if item.count else item.name
                    for item in types if item.name.strip() not in ("", "其他"))


def result_row(result: HandoffResult) -> dict[str, Any]:
    check = result.check
    blocking = [issue for issue in check.get("issues") or [] if issue.get("blocking")]
    return {
        "item": result, "label": harness_label(result.harness), "via": RUNNER_LABELS.get(result.runner, result.runner),
        "passed": bool(check.get("passed")), "blocking": blocking,
        "hints": [issue for issue in check.get("issues") or [] if not issue.get("blocking")],
        "items": check.get("items", 0), "no_basis": check.get("no_basis", 0), "judge": check.get("judge", ""),
        "judge_error": check.get("judge_error", ""), "coverage": check.get("hints") or [],
        "unanswered": check.get("unanswered") or [],
    }


async def _with_library(request: Request, action: Callable[[Library], T]) -> T:
    """导出和联系 harness 要几秒，放进线程；书库连接不能跨线程，在那个线程里打开。"""
    def work() -> T:
        with library_of(request) as library:
            return action(library)

    return await run_in_threadpool(work)


def _review_url(course_id: int) -> str:
    return f"/courses/{course_id}/review?mode=ai"


def _handoff_url(handoff: Handoff) -> str:
    """停在这一次交接上：同时有几份没入库时，不会跳到另一份。"""
    return f"/handoffs/{handoff.id}/check"


# ---------- 交出去 ----------


def _target(form: Form) -> dict[str, str]:
    """表单里选的：怎么打开、交给谁、型号、思考强度。两种接入各有一套字段。"""
    runner = form.get("runner", NATIVE)
    if runner not in (NATIVE, CODEXHOST):
        raise HTTPException(400, "接入方式不正确")
    prefix = "" if runner == NATIVE else "ch_"
    if runner == CODEXHOST and (cli := text_field(form, "codexhost_cli", "codexhost 的路径", 1000)):
        codexhost.save_cli_path(cli)
        if not form.get("ch_harness", "").strip():  # 刚才找不到它，还没有名单可选
            raise RunnerError("CodexHost 的位置记下了，再选一下用里面的哪个")
    return {"runner": runner, "harness": text_field(form, f"{prefix}harness", "交给谁", MAX_SHORT),
            "model": text_field(form, f"{prefix}model", "型号", MAX_SHORT),
            "effort": text_field(form, f"{prefix}effort", "想多久", MAX_SHORT)}


def _refusal(exc: LibraryError, form: Form, open_: str) -> dict[str, Any]:
    """没交成：原因和填过的内容一起放回面板。"""
    return {"open": open_, "values": panel_values(form), "error": "" if isinstance(exc, AlreadyWaiting) else str(exc),
            "command": getattr(exc, "command", ""), "need_path": getattr(exc, "code", "") == "NOT_FOUND"}


@router.post("/courses/{course_id}/handoffs", response_model=None)
async def submit_handoff(request: Request, course_id: int) -> Response:
    form = await read_form(request, LONG_FORM_BYTES)
    cfg: AppConfig = request.app.state.cfg
    question_types = text_field(form, "question_types", "题型和题数", MAX_TYPES_CHARS)
    requirements = text_field(form, "requirements", "特别要求", MAX_REQUIREMENTS_CHARS)
    try:
        target = _target(form)
        params = {"question_types": question_types, "requirements": requirements,
                  "model": target["model"], "effort": target["effort"]}
        await _with_library(request, lambda library: hand_off(
            cfg, library, library.course_by_id(course_id), runner=target["runner"], harness=target["harness"],
            params=params, new=form.get("new") == "1"))
    except (RunnerError, AlreadyWaiting) as exc:
        with library_of(request) as library:
            return render_ai(request, library, library.course_by_id(course_id), panel=_refusal(exc, form, "handoff"))
    flash(request, f"已交给 {harness_label(target['harness'])}。过程和对话都在它那边，满意了就对它说「存进书架」。")
    return redirect(_review_url(course_id))


@router.post("/handoffs/{handoff_id}/switch", response_model=None)
async def switch_handoff(request: Request, handoff_id: int) -> Response:
    """换一个工具接着做：同一个交接包，让它先看已有的草稿。"""
    form = await read_form(request, LONG_FORM_BYTES)
    cfg: AppConfig = request.app.state.cfg
    try:
        target = _target(form)
        handoff = await _with_library(request, lambda library: switch(
            cfg, library, HandoffStore(library).get(handoff_id), **target))
    except RunnerError as exc:
        with library_of(request) as library:
            current = HandoffStore(library).get(handoff_id)
            return render_ai(request, library, library.course_by_id(current.course_id), handoff_id=current.id,
                             panel=_refusal(exc, form, "switch"))
    flash(request, f"已换成 {harness_label(handoff.harness)} 接着做，它会先看已有的草稿。原来的窗口可以关上了。")
    return redirect(_handoff_url(handoff))


@router.post("/handoffs/{handoff_id}/reopen")
async def reopen_handoff(request: Request, handoff_id: int) -> RedirectResponse:
    """重新打开窗口。fix=1 时把没通过的条目一起带过去：没入库的看最近一次核对，入了库的（result）看那一版。"""
    form = await read_form(request)
    cfg: AppConfig = request.app.state.cfg

    def action(library: Library) -> tuple[Handoff, str]:
        handoff, message = HandoffStore(library).get(handoff_id), ""
        if form.get("fix") == "1":
            require_package(Path(handoff.package_dir))
            result = int_field(form, "result", "哪一版", required=False)
            check = _result_or_404(library, result).check if result else last_report(cfg.data_dir, handoff.id)
            message = write_fix_list(Path(handoff.package_dir), check or {})
        return reopen(library, handoff, message), message

    try:
        handoff, message = await _with_library(request, action)
    except RunnerError as exc:  # 没装、文件夹不见了、连不上：留在原来的页面说
        with library_of(request) as library:
            handoff = HandoffStore(library).get(handoff_id)
        flash(request, f"没有打开：{exc}", "warn")
        return redirect(_handoff_url(handoff))
    flash(request, f"已重新打开 {harness_label(handoff.harness)} 的会话"
          + ("，没通过的清单也带过去了。" if message else "。"))
    return redirect(_handoff_url(handoff))


@router.post("/handoffs/{handoff_id}/abandon")
async def abandon_handoff(request: Request, handoff_id: int) -> RedirectResponse:
    await read_form(request)

    def action(library: Library) -> tuple[Handoff, str, bool]:
        handoff = HandoffStore(library).get(handoff_id)
        written = step_of(library, request.app.state.cfg, handoff)["kind"] in WRITTEN
        return handoff, abandon(library, handoff), written

    handoff, warning, written = await _with_library(request, action)
    done = "已放弃这次的整理，" + ("写好的那份没有存进书架" if written else "不再等结果")
    flash(request, warning or done, "warn" if warning else "ok")
    return redirect(_review_url(handoff.course_id))


# ---------- 收回来 ----------


@router.post("/handoffs/{handoff_id}/import")
async def import_handoff(request: Request, handoff_id: int) -> RedirectResponse:
    """手动导入：核对可能要几分钟，交给后台任务。"""
    form = await read_form(request)
    with library_of(request) as library:
        handoff = HandoffStore(library).get(handoff_id)
        require_package(Path(handoff.package_dir))
        if fetch_result(Path(handoff.package_dir)) is None:
            raise LibraryError("资料还没有写出来，等它写好再核对")
        enqueue(request, library, library.course_by_id(handoff.course_id), "handoff_import",
                      {"handoff": handoff.id, "force": form.get("force") == "1"})
    return redirect(_handoff_url(handoff))


def render_ai(request: Request, library: Library, course: Course, *, result: HandoffResult | None = None,
              handoff_id: int = 0, panel: dict[str, Any] | None = None, status_code: int = 200, scope: str = "",
              look: bool = False) -> HTMLResponse:
    """有资料可看的用看重点那一页，和按章节、按题型同一份模板；还没有的是「让 AI 整理一份」的整页。

    scope 是地址里临时指定的范围，不改上次选的；look 是临时看一眼，见 app.review_html。看旧的一版也是临时看。
    """
    cfg: AppConfig = request.app.state.cfg
    state = load_ui(cfg.data_dir).course(course.id)
    usual = pick_view(library, course, state)
    chosen = replace(state, scope={**state.scope, "ai": scope}) if scope else state
    context = ai_view(library, course, cfg, handoff_view(library, course, cfg), chosen, result=result,
                      handoff_id=handoff_id, panel=panel)
    sheet, shown = context["sheet"], context["shown"]
    outdated = shown is not None and shown.id != context["versions"][0].id
    if shown is not None and not outdated and not look and not state.at.get("ai"):
        usual = "ai"  # 刚存进书架、还一次没看过的：打开了就算换过来，以后打开看重点先看它
        save_place(cfg.data_dir, course.id, view="ai")
    context |= {"look": look or usual != "ai" or outdated, "outdated": outdated,
                "back_to": "" if outdated and usual == "ai" else back_link(course, state, usual)}
    context["sizes"] = view_sizes(library, course, {"ai": sheet.total} if sheet is not None else {})
    return request.app.state.templates.TemplateResponse(request, "review.html" if sheet is not None else "review_ai.html", context,
                                                        status_code=status_code)


@router.get("/handoffs/{handoff_id}/check", response_class=HTMLResponse)
def check_page(request: Request, handoff_id: int) -> HTMLResponse:
    """这一次交接现在的样子；没通过时有清单和正文。核对任务做完也到这里。"""
    with library_of(request) as library:
        handoff = HandoffStore(library).get(handoff_id)
        return render_ai(request, library, library.course_by_id(handoff.course_id), handoff_id=handoff.id)


@router.get("/handoffs/results/{result_id}", response_class=HTMLResponse)
def result_page(request: Request, result_id: int) -> HTMLResponse:
    with library_of(request) as library:
        result = _result_or_404(library, result_id)
        return render_ai(request, library, library.course_by_id(result.course_id), result=result)


@router.get("/api/courses/{course_id}/cite")
def cite_text(request: Request, course_id: int, at: str = "", quote: str = "") -> dict[str, Any]:
    """点出处时看的课内原句。at 是「L3 S10-S12;M16 P27」；quote 是核对时认定的依据，一行一句，用来标出是哪几句。"""
    with library_of(request) as library:
        sources = CourseSources(library, library.course_by_id(course_id))
        places = cite_places(at[:MAX_CITE_CHARS], sources, quote[:MAX_CITE_CHARS].split("\n"))
        for place in places:
            if "lecture_id" in place:
                place["media"] = media_at(library.lecture_by_id(place["lecture_id"]), place["t"])
    if not places:
        raise HTTPException(404, "找不到这个出处，录音转的文字或课件可能换过")
    return {"places": places}


@router.post("/courses/{course_id}/handoffs/seen")
async def topic_seen(request: Request, course_id: int) -> JSONResponse:
    """勾「看过了」：按考点名记，和「按章节」分开。"""
    form = await read_form(request)
    name, seen = text_field(form, "name", "考点名称", MAX_NAME_CHARS), form.get("reviewed") == "1"
    with library_of(request) as library:
        set_topic_seen(library, course_id, name, seen)
    return JSONResponse({"ok": True, "reviewed": seen})


@router.get("/handoffs/results/{result_id}/docx")
def result_docx(request: Request, result_id: int, checked: int = 0, size: str = "", which: str = "all",
                part: str = "") -> Response:
    markdown, stem = _export(request, result_id, bool(checked), which, part)
    return Response(markdown_to_docx(markdown, compact=True, style=word_style(request, size)), media_type=DOCX_MIME,
                    headers=attachment_headers(f"{stem}.docx"))


@router.get("/handoffs/results/{result_id}/markdown")
def result_markdown(request: Request, result_id: int, checked: int = 0, which: str = "all", part: str = "") -> Response:
    markdown, stem = _export(request, result_id, bool(checked), which, part)
    return Response(markdown, media_type="text/markdown; charset=utf-8", headers=attachment_headers(f"{stem}.md"))


def _export(request: Request, result_id: int, checked: bool, which: str, part: str) -> tuple[str, str]:
    with library_of(request) as library:
        result = _result_or_404(library, result_id)
        if is_part(which, part):
            return result_part(library, library.course_by_id(result.course_id), result, checked, which, part)
        markdown = (checked_markdown(result, CourseSources(library, library.course_by_id(result.course_id)))
                    if checked else final_markdown(result))
    return markdown, f"{safe_name(result.title)}-第{result.version}版" + ("-核对版" if checked else "")


@router.post("/handoffs/results/{result_id}/delete")
async def delete_result(request: Request, result_id: int) -> RedirectResponse:
    await read_form(request)
    with library_of(request) as library:
        result = _result_or_404(library, result_id)
        HandoffStore(library).remove_result(result.id)
        left = len(HandoffStore(library).results(library.course_by_id(result.course_id)))
    flash(request, f"已删除《{result.title}》第 {result.version} 版，"
          + (f"还有 {left} 版，不受影响" if left else "这门课现在没有 AI 整理好的资料了"))
    return redirect(_review_url(result.course_id))


def _result_or_404(library: Library, result_id: int) -> HandoffResult:
    try:
        return HandoffStore(library).result(result_id)
    except LibraryError:
        raise HTTPException(404, "没有这份 AI 整理好的资料") from None


# ---------- CodexHost 的名单和会话状态（页面按需来取） ----------


@router.get("/api/handoffs/{handoff_id}/status")
def handoff_status(request: Request, handoff_id: int) -> dict[str, Any]:
    with library_of(request) as library:
        handoff = HandoffStore(library).get(handoff_id)
        step = step_of(library, request.app.state.cfg, handoff)
        info = status(library, handoff)
    return {"step": step["kind"], "state": info.state, "message": info.message, "questions": info.questions, "link": info.link,
            "web": info.web, "product": info.product}


@router.get("/api/codexhost/harnesses", response_model=None)
def codexhost_harnesses() -> dict[str, Any] | JSONResponse:
    try:
        return {"harnesses": [{"id": item, "label": harness_label(item)} for item in codexhost.list_harnesses()]}
    except RunnerError as exc:
        return JSONResponse({"error": str(exc), "need_path": getattr(exc, "code", "") == "NOT_FOUND"}, status_code=503)


@router.get("/api/codexhost/harnesses/{harness}", response_model=None)
def codexhost_harness(harness: str) -> dict[str, Any] | JSONResponse:
    try:
        return codexhost.inspect_harness(harness[:MAX_SHORT])
    except RunnerError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
