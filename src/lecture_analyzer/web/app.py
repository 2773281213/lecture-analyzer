"""本地网页书架：书架（全部课程）→ 书（课程目录、知识点体系）→ 章（讲的阅读页，点时间戳播放原音视频）。

还有课程资料、考前报告（可打印、可下载 Markdown）和后台任务的页面。后台任务在子进程里执行（job_runner.py），
随应用启动和关闭。

写操作分在几个模块里：actions.py（标签、移动、报告等）、manage_courses.py 和 manage_lectures.py（课程、讲、资料）、
settings_page.py（设置）、qa_page.py（问答）、handoff_page.py（交给 AI 整理）、ui_page.py（界面记住的事）。

安全边界：
- 只监听本机，并检查 Host 头（TrustedHostMiddleware，防 DNS rebinding 读取转写内容）；
- 写操作要带每次启动生成的令牌（见 forms.py）；
- 媒体文件、资料页面图片只按编号提供，不接受任意路径；
- 模型输出渲染成 HTML 时禁用原始 HTML，公式原样转义后交给浏览器端的 KaTeX（见 rendering.py）。
"""

from __future__ import annotations

import hashlib
import mimetypes
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Sequence

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from markupsafe import Markup
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .. import __version__, backup
from ..books import build_course_book, build_lecture, render_lecture_markdown, report_filename
from ..config import AppConfig, ConfigError, load_config
from ..docx_render import DOCX_MIME, markdown_to_docx
from ..job_runner import JobRunner
from ..jobs import ACTIVE_STATES, Job, JobStore
from ..handoff.importer import plain_issue
from ..job_words import outcome, plain, progress_text, state_label, state_tone, stop_reason
from ..knowledge import CourseMemory
from ..library import Course, Lecture, Library, LibraryError, safe_name
from ..looks import SIZES, WORD_SIZES
from ..materials import MATERIAL_KINDS, Material, MaterialStore
from ..pipeline.ingest import page_image
from ..pipeline.report_render import REPORT_EXPORT_MODES, evidence_text, render_report_markdown, type_brief
from ..pipeline.review import REVIEW_STALE_DAYS, render_review_markdown, review_book
from ..pipeline.review_types import render_type_review_markdown, type_review_book
from ..pipeline.run import STEPS
from ..llm import reset_clause
from ..render import KIND_LABELS, quote_html, render_srt, render_vtt
from ..recordings import KEEP_WORDS
from ..reports import ReportStore, StoredReport
from ..timecode import format_ms
from ..ui_state import load_ui, open_course, save_lecture, save_place
from . import (
    add_page,
    actions, exam_plan_page, handoff_page, hear, lecture_page, looks_page, manage_courses, manage_lectures, qa_page,
    review_page, settings_page, shelf_page, ui_page,
)
from .ai_page import latest_entry
from .book_cover import drawing, slip
from .cards import chapter_parts, make_sheet
from .covers import COVERS
from .forms import attachment_headers, inline_headers, take_flash
from .course_page import course_view
from .jobs_page import job_view, jobs_view
from .looks_page import looks_of, word_style
from .part_export import is_part, review_part
from .points import SCOPES, back_link, has_ai, pick_view, view_sizes
from .rendering import (
    FILE_GONE, PAGE_GONE, cite_links, cn_date, cn_iso, duration, kp_url, mark_subheads, render_markdown,
)
from .spine import SORT_LABELS, now_info, spine
from .themes import NIGHT, THEMES, ui_prefs
from .views import (
    lecture_manage_state, material_view, report_view,
)

__all__ = ["create_app", "render_markdown"]

WEB_DIR = Path(__file__).parent
ALLOWED_HOSTS = ("127.0.0.1", "localhost")
STATE_LABELS = {"done": "完成", "skipped": "跳过", "failed": "失败", "stale": "待更新"}
# 只加在 text/html 响应上；PDF 等附件保持无 CSP，避免 WebView 自带 PDF 查看器被 object-src 拦截。
# 'unsafe-eval'：pywebview 的 webview/js/api.js 第 75 行用 new Function 生成 window.pywebview.api，
# shell.js 和 setup.html 都依赖它；'unsafe-inline'：模板里有内联脚本和事件属性。
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; "
    "connect-src 'self'; object-src 'none'; frame-ancestors 'self'; base-uri 'self'; "
    "form-action 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
    "style-src 'self' 'unsafe-inline'"
)

# Windows 上 Python 标准库 mimetypes 默认未注册 .woff2，提前注册确保静态字体以 font/woff2 输出
mimetypes.add_type("font/woff2", ".woff2")


def _cfg_signature(cfg: AppConfig) -> tuple[int, int, str] | None:
    """配置是否变化的签名：config.toml 的 mtime/size + 同目录 .env 内容的 sha256（C-10/D16）。

    .env 用内容摘要而不是 mtime/size，同尺寸、时间戳没变的修改也能发现。
    """
    source = cfg.source
    if source is None:
        return None
    try:
        stat = source.stat()
    except OSError:
        return None
    env_digest = ""
    env_path = source.parent / ".env"
    try:
        if env_path.is_file():
            env_digest = hashlib.sha256(env_path.read_bytes()).hexdigest()
    except OSError:
        env_digest = ""
    return (stat.st_mtime_ns, stat.st_size, env_digest)


def set_app_cfg(app: Any, cfg: AppConfig) -> None:
    app.state.cfg = cfg
    app.state.cfg_signature = _cfg_signature(cfg)


def sync_cfg_from_disk(app: Any) -> AppConfig:
    """外部修改过 config.toml 时自动同步内存配置；文件未变化或读取失败时保留现状。"""
    cfg: AppConfig = app.state.cfg
    source = cfg.source
    if source is None:
        return cfg
    current = _cfg_signature(cfg)
    recorded = getattr(app.state, "cfg_signature", None)
    if current is None or current == recorded:
        return cfg
    try:
        reloaded = load_config(source)
    except (ConfigError, OSError, ValueError):
        return cfg
    set_app_cfg(app, reloaded)
    return reloaded


def create_app(cfg: AppConfig, allowed_hosts: Sequence[str] = ALLOWED_HOSTS) -> FastAPI:
    db_path = cfg.data_dir / "lecture.db"

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        from ..llm.harness import broker

        # 启动时按间隔做一次在线热备；失败只记日志，不影响书架启动
        backup.startup_backup_quietly(db_path, cfg.data_dir)
        # 先拿执行器锁判定 owner，先启动共享 Broker，再启动任务队列：worker 子进程起来时 Broker 已经可用
        owner = app.state.jobs.prepare_owner()
        harness_broker = None
        if owner:
            harness_broker = broker.HarnessBrokerServer(cfg.data_dir, write_global=True)
            harness_broker.start()
        else:
            broker.discover_broker_env(cfg.data_dir)
        app.state.harness_broker = harness_broker
        app.state.jobs.start()
        try:
            yield
        finally:
            app.state.jobs.shutdown()
            if harness_broker is not None:
                harness_broker.stop()
            else:
                broker.clear_broker_env()

    app = FastAPI(title="课程书架", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.middleware("http")
    async def add_html_csp(request: Request, call_next: Any) -> Response:
        response = await call_next(request)
        if response.headers.get("content-type", "").lower().startswith("text/html"):
            response.headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
        return response

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(allowed_hosts))
    set_app_cfg(app, cfg)
    app.state.csrf_token = secrets.token_urlsafe(32)
    app.state.jobs = JobRunner(cfg, db_path)
    app.state.flash = None
    templates = _templates(app.state.csrf_token, db_path)
    app.state.templates = templates
    app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")
    for module in (actions, manage_courses, manage_lectures, settings_page, qa_page, exam_plan_page,
                   handoff_page, lecture_page, looks_page, shelf_page, add_page, ui_page, hear):
        app.include_router(module.router)
    _register_errors(app, templates)
    _register_pages(app, templates, db_path)
    _register_analysis_pages(app, templates, db_path)
    _register_data(app, db_path)
    return app


def _templates(csrf_token: str, db_path: Path) -> Jinja2Templates:
    templates = Jinja2Templates(directory=WEB_DIR / "templates")
    templates.env.filters.update(md=render_markdown, ts=format_ms, evidence=evidence_text, cite=cite_links,
                                 mark_subheads=mark_subheads)

    def spine_data(course: Course | None = None) -> dict[str, Any]:
        """书脊和抽屉：能换到哪些课、正在做什么、「更多」右边写的字。"""
        with Library(db_path) as library:
            return spine(library, db_path.parent, course)

    templates.env.globals.update(
        plain_issue=plain_issue, KEEP_WORDS=KEEP_WORDS, PAGE_GONE=PAGE_GONE, FILE_GONE=FILE_GONE,
        KIND_LABELS=KIND_LABELS, MATERIAL_KINDS=MATERIAL_KINDS, app_version=__version__, kp_url=kp_url, type_brief=type_brief, take_flash=take_flash, spine=spine_data, slip=slip, drawing=drawing,
        SORT_LABELS=SORT_LABELS, COVERS=COVERS,
        csrf_token=csrf_token, static_version=_static_version(), REVIEW_STALE_DAYS=REVIEW_STALE_DAYS,
        looks_of=looks_of, SIZES=SIZES, WORD_SIZES=WORD_SIZES, THEMES=THEMES, NIGHT_THEMES=NIGHT, ui_prefs=ui_prefs,
        # 内容已转义；老师原话用它自己的字体（class="said"，见 shell.css）
        quote_html=lambda quote, meaning="": Markup(f'<span class="said">{quote_html(quote, meaning)}</span>'),
    )
    templates.env.filters.update(cn_date=cn_date, duration=duration, plain=plain, cn_iso=cn_iso, job_label=state_label, job_tone=state_tone,
                                 job_progress=progress_text, stop_short=lambda error: stop_reason(error).short)
    templates.env.filters["reset_clause"] = reset_clause  # 额度预计恢复时间的中文说法
    return templates


def gate_request(gate: int, lectures: list[int], force: str) -> dict[str, Any] | None:
    """页面地址里的课件关卡参数（原本要处理的讲和步骤），用来弹出选择框。"""
    if not gate:
        return None
    return {"lectures": lectures[:200], "force": force if force in (*STEPS, "all") else ""}


def _static_version(static_dir: Path | None = None) -> str:
    """静态文件的版本号（递归按最近修改时间，仅在应用启动时计算一次），确保 vendor 子目录更新也会刷新浏览器缓存。"""
    root = static_dir or (WEB_DIR / "static")
    return format(max((path.stat().st_mtime_ns for path in root.rglob("*") if path.is_file()), default=0), "x")


def _register_errors(app: FastAPI, templates: Jinja2Templates) -> None:
    """出错时显示中文说明页；/api/ 下返回 JSON {"error": 说明}（与问答附件接口一致）。"""

    @app.exception_handler(LibraryError)
    async def library_error(request: Request, exc: LibraryError) -> Response:
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": str(exc)}, status_code=400)
        return templates.TemplateResponse(request, "error.html", {"message": str(exc)}, status_code=400)

    @app.exception_handler(RequestValidationError)
    async def bad_request(request: Request, exc: RequestValidationError) -> Response:
        """地址里的编号不是数字这类：网页显示中文说明，接口照样返回 JSON。"""
        message = "这个地址不对，可能是复制时少了一段。从书架重新点进来。"
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": message}, status_code=422)
        return templates.TemplateResponse(request, "error.html", {"message": message}, status_code=404)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": exc.detail}, status_code=exc.status_code, headers=exc.headers)
        # 没写中文说明的（地址写错、旧的链接）框架只给一句英文，换成能看懂的
        message = "这个地址不对，可能是旧的链接。从书架重新点进来。" if exc.detail in ("Not Found", "Method Not Allowed") else exc.detail
        return templates.TemplateResponse(request, "error.html", {"message": message}, status_code=exc.status_code)


def _register_pages(app: FastAPI, templates: Jinja2Templates, db_path: Path) -> None:
    @app.get("/courses/{course_id}", response_class=HTMLResponse)
    def course_page(request: Request, course_id: int, tag: str | None = None, gate: int = 0,
                    lecture: list[int] = Query(default=[]), force: str = "",
                    fill_rules: int = 0) -> HTMLResponse:
        with Library(db_path) as library:
            context = course_view(library, _course_or_404(library, course_id), tag, app.state.cfg,
                                  fill_rules=bool(fill_rules))
        context["gate"] = gate_request(gate, lecture, force)
        return templates.TemplateResponse(request, "course.html", context)

    @app.get("/courses/{course_id}/review", response_class=HTMLResponse)
    def review_html(request: Request, course_id: int, focus: int = 0, mode: str = "", scope: str = "", keep: int = 0,
                    question_type: str = Query(default="", alias="type")) -> HTMLResponse:
        """看重点。地址里带 keep 的（目录里换排法、首页那本书）才算用户换了排法；别处的链接点进来都是临时看一眼：
        上次用的排法、范围、看到哪一个都不改。地址里 # 后面带考点的，服务端看不到，由 review.js 认。"""
        with Library(db_path) as library:
            course = _course_or_404(library, course_id)
            data_dir = app.state.cfg.data_dir
            scope = scope if scope in SCOPES else "key" if focus else ""  # 地址里临时指定只看哪些，不改上次选的
            state = load_ui(data_dir).course(course.id)
            usual = pick_view(library, course, state)
            wanted = review_page.pick_mode(mode, question_type, bool(focus)) or usual
            look = not keep and (wanted != usual or bool(scope or question_type))
            if keep and (wanted != "ai" or has_ai(library, course)):
                save_place(data_dir, course.id, view=wanted)
            else:
                open_course(data_dir, course.id)
            if wanted == "ai":
                return handoff_page.render_ai(request, library, course, scope=scope, look=look)
            context = review_page.review_view(library, course, focus=bool(focus), mode=wanted,
                                              selected_type=question_type.strip(), cfg=app.state.cfg)
            ui = load_ui(data_dir)
            sheet = make_sheet(wanted, chapter_parts(library, course, context), ui.course(course.id), scope)
            context |= {
                "sheet": sheet, "sizes": view_sizes(library, course, {wanted: sheet.total}), "doing": review_page.doing(context),
                "entry": latest_entry(library, app.state.cfg, course),
                "offer": review_page.review_offer(course, context, ui.dismissed),
                "look": look, "back_to": back_link(course, state, usual),
            }
        return templates.TemplateResponse(request, "review.html", context)

    @app.get("/lectures/{lecture_id}", response_class=HTMLResponse)
    def read_lecture(request: Request, lecture_id: int, gate: int = 0, lecture: list[int] = Query(default=[]),
                     force: str = "") -> HTMLResponse:
        with Library(db_path) as library:
            current = _lecture_or_404(library, lecture_id)
            context = lecture_page.lecture_view(library, current, app.state.cfg)
            context.update(lecture_manage_state(library, app.state.cfg.data_dir, current))
        save_lecture(app.state.cfg.data_dir, current.course_id, current.id)
        context["gate"] = gate_request(gate, lecture, force)
        return templates.TemplateResponse(request, "lecture.html", context)

    @app.get("/books/{lecture_id}")
    def old_book_link(lecture_id: int) -> RedirectResponse:
        """M1 的旧地址（一讲曾叫"书"），重定向到讲的阅读页。"""
        return RedirectResponse(f"/lectures/{lecture_id}", status_code=301)


def _register_analysis_pages(app: FastAPI, templates: Jinja2Templates, db_path: Path) -> None:
    """课程资料、考前报告和后台任务的页面。"""

    @app.get("/materials/{material_id}", response_class=HTMLResponse)
    def material_page(request: Request, material_id: int) -> HTMLResponse:
        with Library(db_path) as library:
            context = material_view(library, app.state.cfg.data_dir, _material_or_404(library, material_id))
        return templates.TemplateResponse(request, "material.html", context)

    @app.get("/reports/{report_id}", response_class=HTMLResponse)
    def report_page(request: Request, report_id: int, view: str | None = None) -> Response:
        """考前报告页；?view=brief 看考前速记，选择记进 Cookie（旧报告没有速记，不记）。"""
        requested = view if view in ("full", "brief") else None
        pref = requested or ui_prefs(request)["report_view"]
        with Library(db_path) as library:
            context = report_view(library, _report_or_404(library, report_id).id)
        context["report_view"] = "brief" if pref == "brief" and context["has_briefs"] else "full"
        response = templates.TemplateResponse(request, "report.html", context)
        if requested is not None and context["has_briefs"]:
            response.set_cookie("lec_report_view", requested, max_age=31536000, path="/", samesite="lax")
        return response

    @app.get("/jobs", response_class=HTMLResponse)
    def jobs_page(request: Request) -> HTMLResponse:
        with Library(db_path) as library:
            context = jobs_view(library, app.state.cfg)
        return templates.TemplateResponse(request, "jobs.html", context)

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    def job_page(request: Request, job_id: int) -> HTMLResponse:
        with Library(db_path) as library:
            context = job_view(library, _job_or_404(library, job_id), app.state.cfg)
        return templates.TemplateResponse(request, "job.html", context)


def _register_data(app: FastAPI, db_path: Path) -> None:
    """媒体文件、资料页面图片、导出文件和 JSON 数据。"""

    @app.get("/materials/{material_id}/pages/{page_no}.png")
    def material_page_image(material_id: int, page_no: int) -> FileResponse:
        with Library(db_path) as library:
            material = _material_or_404(library, material_id)
        path = page_image(app.state.cfg.data_dir, material, page_no)
        if path is None:
            raise HTTPException(404, "没有这一页的图片")
        return FileResponse(path, media_type="image/png")

    @app.get("/reports/{report_id}/markdown")
    def report_markdown(report_id: int, content: str = "full") -> Response:
        """下载 Markdown：content 选详细版、速记版或「速记 + 详细」，文件名按版本区分防覆盖。"""
        with Library(db_path) as library:
            markdown, stem = _report_export(library, report_id, content)
        return Response(markdown, media_type="text/markdown; charset=utf-8",
                        headers=attachment_headers(f"{stem}.md"))

    @app.get("/reports/{report_id}/docx")
    def report_docx(request: Request, report_id: int, content: str = "full", size: str = "") -> Response:
        """下载 Word：正文与 Markdown 同源（公式转可读文本），文件名随内容版本区分防覆盖。"""
        with Library(db_path) as library:
            markdown, stem = _report_export(library, report_id, content)
        return Response(markdown_to_docx(markdown, style=word_style(request, size)), media_type=DOCX_MIME,
                        headers=attachment_headers(f"{stem}.docx"))

    def lecture_notes(lecture_id: int) -> tuple[str, str]:
        """一讲笔记导出的正文与文件名主干（不含扩展名）：Markdown 与 Word 共用。"""
        with Library(db_path) as library:
            lecture = _lecture_or_404(library, lecture_id)
            course = _course_or_404(library, lecture.course_id)
            content = render_lecture_markdown(library, CourseMemory(library), course, lecture)
        if content is None:
            raise HTTPException(404, "这一讲还没有整理笔记")
        return content, f"{safe_name(course.name)}-第{lecture.seq:02d}讲-笔记"

    @app.get("/lectures/{lecture_id}/markdown")
    def lecture_markdown(lecture_id: int) -> Response:
        content, stem = lecture_notes(lecture_id)
        return Response(content, media_type="text/markdown; charset=utf-8", headers=attachment_headers(f"{stem}.md"))

    @app.get("/lectures/{lecture_id}/docx")
    def lecture_docx(request: Request, lecture_id: int, size: str = "") -> Response:
        content, stem = lecture_notes(lecture_id)
        return Response(markdown_to_docx(content, style=word_style(request, size)), media_type=DOCX_MIME,
                        headers=attachment_headers(f"{stem}.docx"))

    @app.get("/lectures/{lecture_id}/srt")
    def lecture_srt(lecture_id: int) -> Response:
        with Library(db_path) as library:
            lecture = _lecture_or_404(library, lecture_id)
            course = _course_or_404(library, lecture.course_id)
            segments = library.segments(lecture.id)
        if not segments:
            raise HTTPException(404, "这一讲的录音还没有转成文字")
        filename = f"{safe_name(course.name)}-第{lecture.seq:02d}讲-转写.srt"
        return Response(render_srt(segments), media_type="application/x-subrip; charset=utf-8",
                        headers=attachment_headers(filename))

    @app.get("/lectures/{lecture_id}/vtt")
    def lecture_vtt(lecture_id: int, part: int | None = None) -> Response:
        """录像播放器用的 WebVTT 字幕；带 part 时只取这一节，并把时间改成从这一节开头算起。"""
        with Library(db_path) as library:
            lecture = _lecture_or_404(library, lecture_id)
            course = _course_or_404(library, lecture.course_id)
            segments = library.segments(lecture.id)
            if part is None:
                content = render_vtt(segments)
                filename = f"{safe_name(course.name)}-第{lecture.seq:02d}讲-转写.vtt"
            else:
                if part < 1 or part > len(lecture.parts):
                    raise HTTPException(404, "这一讲没有这一节")
                offsets = lecture.part_offsets()
                content = render_vtt(segments, offset_ms=offsets[part - 1],
                                     duration_ms=lecture.parts[part - 1].duration_ms)
                filename = f"{safe_name(course.name)}-第{lecture.seq:02d}讲-第{part}节-转写.vtt"
        return Response(content, media_type="text/vtt; charset=utf-8", headers=inline_headers(filename))

    @app.get("/courses/{course_id}/review/markdown")
    def review_markdown(course_id: int, mode: str = "points", focus: int = 0,
                        question_type: str = Query(default="", alias="type"),
                        which: str = "all", part: str = "", said: int = 1) -> Response:
        """下载 Markdown：按章 / 按题型，focus=1 只导 ★★ 及以上的重点；which、part、said 见 _review_export。"""
        with Library(db_path) as library:
            markdown, stem = _review_export(library, course_id, mode, bool(focus), question_type, which, part, bool(said))
        return Response(markdown, media_type="text/markdown; charset=utf-8",
                        headers=attachment_headers(f"{stem}.md"))

    @app.get("/courses/{course_id}/review/docx")
    def review_docx(request: Request, course_id: int, mode: str = "points", focus: int = 0,
                    question_type: str = Query(default="", alias="type"), size: str = "",
                    which: str = "all", part: str = "", said: int = 1) -> Response:
        """下载 Word：与 Markdown 同源同筛选（公式转可读文本），文件名按内容区分。"""
        with Library(db_path) as library:
            markdown, stem = _review_export(library, course_id, mode, bool(focus), question_type, which, part, bool(said))
        return Response(markdown_to_docx(markdown, style=word_style(request, size)), media_type=DOCX_MIME,
                        headers=attachment_headers(f"{stem}.docx"))

    @app.get("/api/jobs")
    def jobs_json() -> dict[str, Any]:
        """书脊上写的「正在做什么」和处理记录的列表。"""
        with Library(db_path) as library:
            store = JobStore(library)
            active = store.active_jobs()
            return {"active": len(active), **now_info(library), "jobs": [_job_dict(job) for job in store.latest(30)]}

    @app.get("/api/jobs/{job_id}")
    def job_json(job_id: int) -> dict[str, Any]:
        with Library(db_path) as library:
            return _job_dict(_job_or_404(library, job_id))

    @app.get("/media/{lecture_id}/{part}")
    def media(lecture_id: int, part: int) -> FileResponse:
        with Library(db_path) as library:
            lecture = _lecture_or_404(library, lecture_id)
        found = next((p for p in lecture.parts if p.part == part), None)
        if found is None:
            raise HTTPException(404, "这一讲没有这一节")
        path = Path(found.media_path)
        if not path.is_file():
            raise HTTPException(404, "原始音视频文件不存在（可能被移动或删除）")
        guessed = mimetypes.guess_type(path.name)[0] or ""
        # 只按音视频类型输出；其他文件（误登记的 .html/.svg 等）一律当作下载，避免在本站同源执行脚本
        media_type = guessed if guessed.startswith(("audio/", "video/")) else "application/octet-stream"
        return FileResponse(path, media_type=media_type, headers={"X-Content-Type-Options": "nosniff"})

    @app.get("/api/lectures/{lecture_id}")
    def lecture_json(lecture_id: int) -> dict[str, Any]:
        with Library(db_path) as library:
            return build_lecture(library, CourseMemory(library), _lecture_or_404(library, lecture_id))

    @app.get("/api/courses/{course_id}", response_model=None)
    def course_json(course_id: int, download: int = 0) -> Response | dict[str, Any]:
        with Library(db_path) as library:
            course = _course_or_404(library, course_id)
            data = build_course_book(library, CourseMemory(library), course)
        if download:
            return JSONResponse(data, headers=attachment_headers(f"{safe_name(course.name)}-book.json"))
        return data


def _job_dict(job: Job) -> dict[str, Any]:
    return {"id": job.id, "label": job.label, "course": job.course_id, "state": job.state, "state_label": state_label(job), "kind": job.kind,
            "active": job.state in ACTIVE_STATES, "progress": plain(job.progress), "error": plain(job.error),
            "tone": state_tone(job), "outcome": outcome(job),
            "url": job.result.get("url", ""), "summary": plain(str(job.result.get("summary") or "")),
            "warnings": job.result.get("warnings", []), "created_at": job.created_at, "updated_at": job.updated_at}


def _lecture_or_404(library: Library, lecture_id: int) -> Lecture:
    try:
        return library.lecture_by_id(lecture_id)
    except LibraryError:
        raise HTTPException(404, "没有这一讲") from None


def _material_or_404(library: Library, material_id: int) -> Material:
    try:
        return MaterialStore(library).get(material_id)
    except LibraryError:
        raise HTTPException(404, "没有这份资料") from None


def _report_or_404(library: Library, report_id: int) -> StoredReport:
    try:
        return ReportStore(library).get(report_id)
    except LibraryError:
        raise HTTPException(404, "没有这份考前报告") from None


def _job_or_404(library: Library, job_id: int) -> Job:
    try:
        return JobStore(library).get(job_id)
    except LibraryError:
        raise HTTPException(404, "没有这件事") from None


def _course_or_404(library: Library, course_id: int) -> Course:
    try:
        return library.course_by_id(course_id)
    except LibraryError:
        raise HTTPException(404, "没有这门课") from None


def _report_export(library: Library, report_id: int, content: str) -> tuple[str, str]:
    """考前报告导出的正文与文件名主干（不含扩展名）：Markdown 与 Word 共用。

    content 选详细 / 速记 / 速记 + 详细；没有速记的旧报告一律按详细版，文件名也不加后缀，
    免得凭空多出一个空的速记文件。
    """
    mode = content if content in REPORT_EXPORT_MODES else "full"
    report = _report_or_404(library, report_id)
    stem = report_filename(report).removesuffix(".md")
    has_briefs = any(str(point.get("brief_md") or "").strip() for point in report.result.get("points") or [])
    if has_briefs and mode != "full":
        stem += "-速记" if mode == "brief" else "-速记与详细"
    return render_report_markdown(report.title, report.result, content=mode), stem


def _review_export(library: Library, course_id: int, mode: str, focus: bool, question_type: str,
                   which: str = "all", part: str = "", said: bool = True) -> tuple[str, str]:
    """总复习导出的正文与文件名主干（不含扩展名）：Markdown 与 Word 共用同一套筛选。

    mode 为 types 时按题型导出；question_type 命中某个题型时只导这一组（未命中回退全部题型）；
    focus 只导 ★★ 及以上的重点。书库磁盘上的 总复习.md / 总复习-按题型.md 始终是全量（books.export_course）。
    打印小窗里选了「只印一部分」时，which 是范围、part 是页面上那一节，交给 part_export，文件名写明是哪一部分；
    said 为假时不写老师的原话。
    """
    course = _course_or_404(library, course_id)
    if is_part(which, part):
        return review_part(library, course, "types" if mode == "types" else "points", which, part or question_type.strip(), said)
    stem = f"{safe_name(course.name)}-总复习"
    if mode == "types":
        book = type_review_book(library, course)
        wanted = question_type.strip()
        wanted = wanted if any(group.question_type == wanted for group in book.groups) else ""
        markdown = render_type_review_markdown(course, book, focus_only=focus, question_type=wanted, said=said)
        stem += f"-{safe_name(wanted)}" if wanted else "-按题型"
    else:
        markdown = render_review_markdown(course, review_book(library, course), focus_only=focus, said=said)
    if focus:
        stem += "-重点"
    return markdown, stem
