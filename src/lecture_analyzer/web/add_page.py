"""加录音（/add）：先挑哪门课，再选录音。

已经有的课，表单直接交到那门课的 /lectures 或 /lectures/batch/preview（lesson.js 按挑的课换地址）；
挑了「新开一门课」才交到这里：先把课开好，剩下的和前两个地址完全一样。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from ..course import LANGUAGE_NAMES, SettingsError, build_settings
from ..library import Library
from ..pipeline.organize import next_free_seq
from ..ui_state import load_ui
from .book_cover import cover_ids
from .forms import LONG_FORM_BYTES, library_of, path_list, read_form, text_field
from .manage_courses import COMMON_LANGUAGES, MAX_COURSE_NAME, MAX_SUBJECT, like_recent
from .manage_lectures import add_from_form, preview_from_form

router = APIRouter()


def _pick(library: Library, *wanted: int) -> int:
    """先用地址里写的那门，再用上次看的那门，都没有就用第一门；一门课都没有时是 0（新开一门）。"""
    ids = [course.id for course in library.courses()]
    return next((item for item in (*wanted, *ids[:1]) if item in ids), 0)


@router.get("/add", response_class=HTMLResponse)
def add_recording(request: Request, course: int = 0) -> HTMLResponse:
    data_dir = request.app.state.cfg.data_dir
    state = load_ui(data_dir)
    with library_of(request) as library:
        courses, covers = library.courses(), cover_ids(data_dir, library.courses(), state)
        picked = _pick(library, course, state.last_course)
        books = [{"id": item.id, "name": item.name, "cover": covers[item.id], "next_seq": next_free_seq(library, item),
                  "empty": not library.lectures(item)}
                 for item in courses]
        like = like_recent(library, data_dir)
    return request.app.state.templates.TemplateResponse(request, "add.html", {
        **like, "books": books, "picked": picked, "COMMON_LANGUAGES": COMMON_LANGUAGES,
        "LANGUAGE_NAMES": LANGUAGE_NAMES, "MAX_COURSE_NAME": MAX_COURSE_NAME})


@router.post("/add")
async def add_to_new_course(request: Request) -> Response:
    """新开一门课，顺手把录音加进去。录音先查一遍：找不到文件时不留下一门空的课。"""
    form = await read_form(request, LONG_FORM_BYTES)
    name = text_field(form, "name", "课名", MAX_COURSE_NAME)
    if not name:
        raise HTTPException(400, "先写上课名")
    media = path_list(form.get("paths", ""), "录音或录像文件", files_only=True)
    if form.get("slides", "").strip():
        path_list(form["slides"], "课件", files_only=True)
    try:
        settings = build_settings(subject=name[:MAX_SUBJECT], teaching=",".join(form.getlist("teaching")) or "zh",
                                  interpreted_to=text_field(form, "interpreted_to", "现场翻译成的语言", 20))
    except SettingsError as exc:
        raise HTTPException(400, f"课程设置不正确：{exc}") from None
    with library_of(request) as library:
        course = library.add_course(name, settings)
    if len(media) > 1 and form.get("split") == "1":
        return preview_from_form(request, form, course.id)
    return add_from_form(request, form, course.id)
