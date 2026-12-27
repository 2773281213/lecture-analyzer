"""界面记住的事的提交地址（/ui/…），存法见 ui_state.py。

页面脚本用 fetch 或 sendBeacon 交上来（shell.js 的 lec.place、lec.flag、keepTheme），不用回什么，返回 204；
表单交上来的（带 Accept: text/html）回到原来那一页。
"""

from __future__ import annotations

import re
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from ..library import Library, LibraryError
from ..ui_state import FLAGS, SORTS, VIEWS, dismiss, put_off, save_cover, save_flag, save_place, save_sort
from .covers import COVERS
from .forms import Form, int_field, library_of, read_form, redirect
from .points import SCOPES
from .themes import keep_theme

router = APIRouter(prefix="/ui")
MAX_TOKENS = 200  # 一次最多交多少条「不用再提」


def _course(library: Library, form: Form) -> int:
    course_id = int_field(form, "course", "课程编号")
    try:
        return library.course_by_id(course_id).id
    except LibraryError:
        raise HTTPException(404, "没有这门课") from None


@router.post("/place")
async def place(request: Request) -> Response:
    """看到哪了：course 必填；view 排法，at 看到哪一个，scope 只看哪些（空表示换回默认），
    when 是人最后翻动的时刻（毫秒），离开页面时才发的那一条靠它认出是旧的。"""
    form = await read_form(request)
    view, scope = form.get("view", ""), form.get("scope")
    if view and view not in VIEWS:
        raise HTTPException(400, "没有这种排法")
    if scope and scope not in SCOPES:
        raise HTTPException(400, "没有这个范围")
    with library_of(request) as library:
        course_id = _course(library, form)
    when = form.get("when", "")
    save_place(request.app.state.cfg.data_dir, course_id, view=view, at=form.get("at", ""), scope=scope,
               when=int(when) if re.fullmatch(r"[0-9]{1,15}", when) else None)
    return Response(status_code=204)


@router.post("/flag")
async def flag(request: Request) -> Response:
    """开关：name 是 long 一长页、recall 遮住答案、sources 看出处；on 是 1 或 0。"""
    form = await read_form(request)
    if form.get("name") not in FLAGS:
        raise HTTPException(400, "没有这个开关")
    save_flag(request.app.state.cfg.data_dir, form["name"], form.get("on") == "1")
    return Response(status_code=204)


@router.post("/theme")
async def theme(request: Request) -> Response:
    """刚换了配色。选的是哪套写在 Cookie 里，跟着这次请求一起来，这里抄一份给桌面程序下次开窗口时用。"""
    await read_form(request)
    keep_theme(request)
    return Response(status_code=204)


@router.post("/dismiss")
async def no_remind(request: Request) -> Response:
    """可做可不做的，点了「以后不用提醒」。"""
    form = await read_form(request, max_bytes=64 * 1024, max_fields=MAX_TOKENS + 3)
    dismiss(request.app.state.cfg.data_dir, form.getlist("token"))
    if "text/html" not in request.headers.get("accept", ""):
        return Response(status_code=204)
    course_id = int_field(form, "course", "课程编号", required=False)
    return redirect(f"/courses/{course_id}" if course_id else "/")


@router.post("/later")
async def later(request: Request) -> RedirectResponse:
    """停下来的先不管：这一次的不再占首页最大的位置，下次再停下仍会说。"""
    form = await read_form(request)
    put_off(request.app.state.cfg.data_dir, form.getlist("token"))
    return redirect("/")


@router.post("/cover")
async def cover(request: Request) -> Response:
    """换封面。页面在后台交上来，不刷新，免得正在写的课名和要求没了；没有存上要让页面知道。"""
    form = await read_form(request)
    if form.get("cover") not in COVERS:
        raise HTTPException(400, "没有这张封面")
    with library_of(request) as library:
        course_id = _course(library, form)
    if not save_cover(request.app.state.cfg.data_dir, course_id, form["cover"]):
        raise HTTPException(503, "封面没有存上，可能是磁盘满了")
    if "text/html" not in request.headers.get("accept", ""):
        return Response(status_code=204)
    return redirect(f"/courses/{course_id}/settings")


@router.post("/sort")
async def sort(request: Request) -> RedirectResponse:
    """书架怎么排。"""
    form = await read_form(request)
    if form.get("sort") not in SORTS:
        raise HTTPException(400, "没有这种排法")
    save_sort(request.app.state.cfg.data_dir, form["sort"])
    return redirect("/settings#shelf")
