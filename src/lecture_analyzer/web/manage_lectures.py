"""网页里管理一讲：加一讲（可附一份固定对应的课件、添加后立即处理）、修改标题日期和类型、追加一节、
处理或从某一步重做、手动指定课件页、删除一讲。耗时的操作都提交成后台任务。
后台任务在处理别的讲时，这一讲照样可以追加节、删除（只有正在处理这一讲时不行，见 locks.py）。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..books import export_course
from ..lecture_batch import plan_batch_lectures
from ..library import LECTURE_KINDS, LibraryError, PageRef
from ..locks import UI_WAIT, hold, lecture_lock, memory_lock
from ..materials import MaterialStore
from ..pipeline.organize import delete_lecture, next_free_seq
from ..pipeline.slides import parse_page_spec
from ..recordings import RecordingMissing, check_earlier_parts
from .course_page import seq_words
from .forms import (
    LONG_FORM_BYTES, Form, enqueue, flash, gate_url, int_field, library_of, path_list, read_form, redirect,
    keep_lectures, run_params, submit_run, text_field,
)

router = APIRouter()
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PAGES = re.compile(r"^\d+(-\d+)?$")


def _lecture_fields(form: Form) -> dict[str, Any]:
    kind = form.get("kind", "normal")
    if kind not in LECTURE_KINDS:
        raise HTTPException(400, "讲的类型不正确")
    date = form.get("date", "").strip()
    if date and not _DATE.match(date):
        raise HTTPException(400, "日期要写成 2026-10-16 这样")
    return {"title": text_field(form, "title", "标题"), "date": date, "kind": kind}


@router.post("/courses/{course_id}/lectures")
async def add_lecture(request: Request, course_id: int) -> RedirectResponse:
    return add_from_form(request, await read_form(request, LONG_FORM_BYTES), course_id)


def add_from_form(request: Request, form: Form, course_id: int) -> RedirectResponse:
    """把选好的录音接成一讲；「加录音」里新开一门课时也走这里。"""
    media = path_list(form.get("paths", ""), "录音或录像文件", files_only=True)
    slides = path_list(form["slides"], "课件", files_only=True) if form.get("slides", "").strip() else []
    fields = _lecture_fields(form)
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        seq = int_field(form, "seq", "第几讲", required=False) or next_free_seq(library, course)
        lecture = library.add_lecture(course, seq, media, **fields)
        if slides:  # 导入后固定对应到这一讲（后台任务，导入完才开始处理）
            enqueue(request, library, course, "import_material",
                    {"paths": [str(slides[0])], "kind": "slides", "title": "", "process": True,
                     "pin_lecture": lecture.id})
        if form.get("run") == "1":
            params = {"lectures": [lecture.id], "force": []}
            if course.slides == "unset" and not slides:
                return redirect(gate_url(f"/courses/{course_id}", params))
            enqueue(request, library, course, "run", params)
    flash(request, f"加好了第 {lecture.seq} 讲" + ("，开始整理了" if form.get("run") == "1" else ""))
    return redirect(f"/courses/{course_id}#chapters")


@router.post("/courses/{course_id}/lectures/batch/preview", response_class=HTMLResponse)
async def preview_batch_lectures(request: Request, course_id: int) -> HTMLResponse:
    return preview_from_form(request, await read_form(request, LONG_FORM_BYTES), course_id)


def preview_from_form(request: Request, form: Form, course_id: int) -> HTMLResponse:
    """一次加好几讲：先把文件按名字归组，列成一张表给人核对，点了「加进去」才真的加。"""
    media = path_list(form.get("paths", ""), "录音或录像文件", files_only=True)
    fields = _lecture_fields(form)
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        existing = {lecture.seq for lecture in library.lectures(course)}
        rows = plan_batch_lectures(media, next_free_seq(library, course), existing)
    context = {
        "course": course, "rows": rows, "kind": fields["kind"], "date": fields["date"],
        "run": form.get("run") == "1",
    }
    return request.app.state.templates.TemplateResponse(request, "batch_preview.html", context)


@router.post("/courses/{course_id}/lectures/batch")
async def add_batch_lectures(request: Request, course_id: int) -> RedirectResponse:
    """确认批量添加：讲次相同的几行合成一讲；和已有的讲冲突时在创建前拒绝，不会静默覆盖。"""
    form = await read_form(request, LONG_FORM_BYTES, max_fields=2000)
    row_count = int_field(form, "row_count", "预览行数") or 0
    if row_count > 200:
        raise HTTPException(400, "一次最多添加 200 讲")
    fields = _lecture_fields(form)
    rows: dict[int, tuple[list[str], list[Path]]] = {}  # 讲次 → 填过的标题、按表里顺序接起来的文件
    for index in range(row_count):
        if form.get(f"include{index}") != "1":
            continue
        seq = int_field(form, f"seq{index}", f"第 {index + 1} 行的「第几讲」")
        if seq > 9999:
            raise HTTPException(400, "第几讲不能超过 9999")
        title = text_field(form, f"title{index}", "标题")
        files = path_list("\n".join(form.getlist(f"files{index}")), "录音或录像文件", files_only=True)
        titles, merged = rows.setdefault(seq, ([], []))
        merged.extend(files)
        if title and title not in titles:
            titles.append(title)
    if not rows:
        raise HTTPException(400, "请至少保留一行要添加的讲")
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        existing = {lecture.seq for lecture in library.lectures(course)}
        conflicts = sorted(rows.keys() & existing)
        if conflicts:
            raise HTTPException(400, f"这门课已有第 {'、'.join(str(seq) for seq in conflicts)} 讲，回去改一下是第几讲")
        created = library.add_lectures(course, [
            (seq, files, "、".join(titles)[:200], fields["date"], fields["kind"])
            for seq, (titles, files) in rows.items()
        ])
        if form.get("run") == "1":
            if course.slides == "unset":
                flash(request, f"加好了 {len(created)} 讲。先选这门课有没有课件，才会开始整理")
                return redirect(f"/courses/{course_id}#chapters")
            enqueue(request, library, course, "run", {"lectures": [lecture.id for lecture in created], "force": []})
    parts = sum(len(lecture.parts) for lecture in created)
    flash(request, f"加好了 {len(created)} 讲" + (f"，共 {parts} 段录音" if parts > len(created) else "") + ("，开始整理了" if form.get("run") == "1" else ""))
    return redirect(f"/courses/{course_id}#chapters")


@router.post("/lectures/{lecture_id}/edit")
async def edit_lecture(request: Request, lecture_id: int) -> RedirectResponse:
    form = await read_form(request)
    fields = _lecture_fields(form)
    data_dir = request.app.state.cfg.data_dir
    with library_of(request) as library:
        lecture = library.lecture_by_id(lecture_id)
        library.update_lecture(lecture_id, **fields)
        flash(request, "存好了")
        if lecture.step_state("book") == "done":  # 已上架的讲重新导出，标题等跟着更新
            course = library.course_by_id(lecture.course_id)
            try:
                with hold(memory_lock(data_dir, course.id), wait=UI_WAIT):
                    export_course(library, data_dir, course)
            except LibraryError:  # 后台任务正在整合课程记忆或导出：它导出时会带上新的标题
                flash(request, "存好了。正在导出这门课，导出的文件会一起更新")
    return redirect(f"/lectures/{lecture_id}#manage")


@router.post("/lectures/{lecture_id}/parts")
async def add_parts(request: Request, lecture_id: int) -> RedirectResponse:
    form = await read_form(request, LONG_FORM_BYTES)
    media = path_list(form.get("paths", ""), "录音或录像文件", files_only=True)
    with library_of(request) as library:
        lecture = library.lecture_by_id(lecture_id)
        busy = f"第 {lecture.seq} 讲正在整理，等它做完，或者在「处理记录」里停一下，再接录音"
        with hold(lecture_lock(request.app.state.cfg.data_dir, lecture_id), wait=0, busy=busy):
            try:
                check_earlier_parts(request.app.state.cfg.data_dir, lecture)
            except RecordingMissing as exc:
                flash(request, str(exc), "error")
                return redirect(f"/lectures/{lecture_id}")
            for path in media:
                lecture = library.add_part(lecture_id, path)
    flash(request, f"已接上 {len(media)} 段录音，现在共 {len(lecture.parts)} 段。按页顶的按钮整理新的部分，转过文字的不会重来")
    return redirect(f"/lectures/{lecture_id}")


@router.post("/lectures/{lecture_id}/run")
async def run_lecture(request: Request, lecture_id: int) -> RedirectResponse:
    """处理这一讲；force 为从哪一步起重做。课程还没选择是否提供课件时先弹出选择框。"""
    form = await read_form(request)
    with library_of(request) as library:
        lecture = library.lecture_by_id(lecture_id)
        course = library.course_by_id(lecture.course_id)
        params = {**run_params(form, library, course), "lectures": [lecture_id]}
        if course.slides == "unset":
            return redirect(gate_url(f"/lectures/{lecture_id}", params))
        return submit_run(request, library, course, params, f"/lectures/{lecture_id}")


@router.post("/lectures/{lecture_id}/keep")
async def keep_lecture(request: Request, lecture_id: int) -> RedirectResponse:
    """重做停在了读录音或听写：不重做了，恢复成做好的样子。"""
    await read_form(request)
    with library_of(request) as library:
        keep_lectures(request, library, [library.lecture_by_id(lecture_id)])
    return redirect(f"/lectures/{lecture_id}")


@router.post("/lectures/{lecture_id}/pages")
async def set_pages(request: Request, lecture_id: int) -> RedirectResponse:
    """手动指定这一讲对应的课件页（一份资料的某个页码区间），或恢复自动匹配。"""
    form = await read_form(request)
    with library_of(request) as library:
        lecture = library.lecture_by_id(lecture_id)
        store = MaterialStore(library)
        auto = form.get("mode") == "auto"
        refs: list[PageRef] = []
        if not auto:  # 校验都在锁外做完，提示用原来的 400，不必等锁
            material_id = int_field(form, "material", "资料")
            pages = form.get("pages", "").strip().replace(" ", "")
            if pages and not _PAGES.match(pages):
                raise HTTPException(400, "页码要写成 3-30 这样（不填表示整份资料）")
            materials = store.list(library.course_by_id(lecture.course_id))
            try:
                refs = parse_page_spec(f"{material_id}:{pages}" if pages else str(material_id), materials)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
        busy = f"第 {lecture.seq} 讲正在整理，等它做完，或者在「处理记录」里停一下，再改课件页"
        with hold(lecture_lock(request.app.state.cfg.data_dir, lecture_id), wait=0, busy=busy):
            store.set_lecture_pages(lecture_id, refs, "auto" if auto else "manual")
            library.reset_steps(lecture_id, ["slides"])
    flash(request, ("已恢复自动匹配" if auto else "已改用你指定的课件页") + "。按页顶的按钮更新这一讲的笔记")
    return redirect(f"/lectures/{lecture_id}")


@router.post("/lectures/{lecture_id}/delete")
async def remove_lecture(request: Request, lecture_id: int) -> RedirectResponse:
    form = await read_form(request)
    if form.get("confirm") != "1":
        raise HTTPException(400, "请先勾选确认，再删除")
    with library_of(request) as library:
        lecture = library.lecture_by_id(lecture_id)
        result = delete_lecture(library, request.app.state.cfg.data_dir, lecture)
    note = f"；{seq_words(result.stale)}的考点要重新分章" if result.stale else ""
    if result.cancelled:
        note += f"；只整理这一讲的 {len(result.cancelled)} 件事也不做了"
    flash(request, f"删掉了第 {lecture.seq} 讲，原来的录音没有动{note}")
    return redirect(f"/courses/{lecture.course_id}")
