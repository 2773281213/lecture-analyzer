"""网页写操作的公共部分：读取并校验表单、取整数和本机路径字段、提交后台任务、重定向。

所有写操作都经过这里，安全措施：
- 防跨站请求伪造：每次启动生成随机令牌，页面表单带隐藏字段 csrf，这里用 compare_digest 校验，不对返回 403；
- 防 DNS rebinding：Host 检查由 app.py 的 TrustedHostMiddleware 负责；
- 请求体有大小和字段数限制，所有字段先校验再写入；重定向地址由服务端拼出，不使用表单传来的地址；
- 本机路径（添加讲、导入资料时选的文件）必须是存在的绝对路径。书架只监听本机、写操作要带令牌，
  路径是使用者在自己电脑上选的，视为可信输入（与命令行一致）。
"""

from __future__ import annotations

import secrets
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse

from ..jobs import JobStore
from ..library import Course, Lecture, Library
from ..locks import hold, lecture_lock
from ..recordings import can_keep, keep_old, missing_recordings, missing_text

MAX_FORM_BYTES = 4096
MAX_FORM_FIELDS = 20
LONG_FORM_BYTES = 64 * 1024  # 课程提示词、多个文件路径
MAX_NAME_CHARS = 200
MAX_PATHS = 100
MAX_PATH_CHARS = 1000


class Form(dict[str, str]):
    """表单字段：按名称取第一个值；同名的多个值（复选框）用 getlist。"""

    def __init__(self, fields: dict[str, list[str]]) -> None:
        super().__init__({key: values[0] for key, values in fields.items()})
        self.lists = fields

    def getlist(self, name: str) -> list[str]:
        return self.lists.get(name, [])


class BodyTooLargeError(Exception):
    """请求体超出允许的大小上限。"""


async def read_body_limited(request: Request, limit: int) -> bytes:
    """流式读取请求体并限制上限；既先看 Content-Length，也按实际收到的分块字节计数。"""
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > limit):
        raise BodyTooLargeError
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise BodyTooLargeError
        chunks.append(chunk)
    return b"".join(chunks)


async def read_form(request: Request, max_bytes: int = MAX_FORM_BYTES, max_fields: int = MAX_FORM_FIELDS) -> Form:
    """读取 application/x-www-form-urlencoded 表单并校验令牌。"""
    try:
        body = await read_body_limited(request, max_bytes)
    except BodyTooLargeError:
        raise HTTPException(413, "表单内容过长") from None
    try:
        fields = parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=max_fields,
                          strict_parsing=False)
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(400, "表单格式不正确") from None
    form = Form(fields)
    expected = request.app.state.csrf_token.encode()
    if not secrets.compare_digest(form.get("csrf", "").encode(), expected):
        raise HTTPException(403, "页面放得太久了，刷新以后再试一次")
    return form


def library_of(request: Request) -> Library:
    return Library(request.app.state.cfg.data_dir / "lecture.db")


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def attachment_headers(filename: str) -> dict[str, str]:
    """RFC 5987 中文附件下载头（下载接口与诊断包共用）。"""
    return {"Content-Disposition": "attachment; filename*=UTF-8''" + quote(filename)}


def inline_headers(filename: str) -> dict[str, str]:
    """行内资源（WebVTT 字幕）的 RFC 5987 文件名头，不触发下载。"""
    return {"Content-Disposition": "inline; filename*=UTF-8''" + quote(filename)}


def _small_ascii_digits(value: str) -> bool:
    """只接受不超过 9 位的 ASCII 数字（str.isdigit 会放过 ² 等 int 无法解析的字符）。"""
    return 0 < len(value) <= 9 and value.isascii() and value.isdigit()


def int_field(form: dict[str, str], name: str, label: str, required: bool = True) -> int | None:
    value = form.get(name, "").strip()
    if not value and not required:
        return None
    if not _small_ascii_digits(value) or int(value) < 1:
        raise HTTPException(400, f"{label}必须是正整数")
    return int(value)


def numbers(values: list[str], label: str) -> list[int]:
    if any(not _small_ascii_digits(value.strip()) for value in values):
        raise HTTPException(400, f"{label}必须是正整数")
    return [int(value.strip()) for value in values]


def text_field(form: dict[str, str], name: str, label: str, limit: int = MAX_NAME_CHARS) -> str:
    value = form.get(name, "").strip()
    if len(value) > limit:
        raise HTTPException(400, f"{label}最多 {limit} 字")
    return value


def path_list(text: str, label: str, files_only: bool = False) -> list[Path]:
    """每行一个路径（资源管理器「复制文件地址」带的引号会去掉）；必须是存在的绝对路径，去重后保持顺序。"""
    paths: list[Path] = []
    for raw in text.splitlines():
        value = raw.strip().strip('"').strip()
        if not value:
            continue
        if len(value) > MAX_PATH_CHARS or "\x00" in value:
            raise HTTPException(400, f"{label}的路径过长或不合法")
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise HTTPException(400, f"{label}要写完整路径（如 D:\\录课\\第1讲.mp4）：{value}")
        if not (path.is_file() or (not files_only and path.is_dir())):
            raise HTTPException(400, f"找不到{label}：{value}")
        paths.append(path.resolve())
    if not paths:
        raise HTTPException(400, f"请选择{label}")
    if len(paths) > MAX_PATHS:
        raise HTTPException(400, f"一次最多 {MAX_PATHS} 个{label}")
    return list(dict.fromkeys(paths))


def submit_job(request: Request, library: Library, course: Course | None, kind: str, params: dict[str, Any],
               back: str, message: str) -> RedirectResponse:
    """提交后台任务，回到原来那一页（back 由服务端拼出），用 message 说开始做什么；同样的任务还没结束时不重复提交。
    做到哪了看顶栏，做完在任何一页都会弹出结果。"""
    enqueue(request, library, course, kind, params)
    flash(request, message)
    return redirect(back)


def enqueue(request: Request, library: Library, course: Course | None, kind: str, params: dict[str, Any]) -> int:
    """提交后台任务（或找到同样的、还没结束的任务），返回任务编号。"""
    store = JobStore(library)
    running = store.active(course, kind, params)
    if running is not None:
        return running.id
    job = store.add(course, kind, params)
    request.app.state.jobs.submit(job.id)
    return job.id


# ---------- 处理讲的参数、课件关卡、提示 ----------


def run_params(form: Form, library: Library, course: Course) -> dict[str, Any]:
    """处理讲的任务参数：lecture 为讲的编号（不选表示所有没完成的讲），force 为从哪一步起重做（all 表示全部）；
    job 为停下来的那个重做任务的编号，表示接着做它，已经重做好的步骤不再做一遍。"""
    from ..pipeline.run import STEPS

    ids = numbers(form.getlist("lecture"), "讲的编号")
    for lecture_id in ids:
        if library.lecture_by_id(lecture_id).course_id != course.id:
            raise HTTPException(400, "所选的讲不属于这门课")
    force = form.get("force", "").strip()
    if force and force not in (*STEPS, "all"):
        raise HTTPException(400, f"未知的步骤：{force}")
    params: dict[str, Any] = {"lectures": ids, "force": [force] if force else []}
    if force and form.get("job"):
        job = JobStore(library).get(numbers([form.get("job", "")], "这件事的编号")[0])
        if job.course_id != course.id or job.kind != "run" or job.params.get("force") != params["force"]:
            raise HTTPException(400, "接着做的不是这门课的这一次重做")
        params["since"] = job.since
    return params


def startable(library: Library, data_dir: Path, course: Course, params: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """提交「处理讲」之前先看录音在不在：返回（能做的那些讲的任务参数，没开始的是哪几讲、缺哪个文件）。

    一讲都不能做时参数为 None；录音都在时原样返回。没开始的讲，状态不动。"""
    from ..pipeline.run import FINISHED, STEPS

    ids, force, since = params["lectures"], params["force"], params.get("since", "")
    steps = STEPS if "all" in force else force
    lectures = [library.lecture_by_id(lecture_id) for lecture_id in ids] if ids else library.lectures(course)
    missing = {lecture.id: found for lecture in lectures
               if (found := missing_recordings(data_dir, lecture, lecture.steps_to_redo(steps, since) if since else force))}
    if not missing:
        return params, ""
    blocked = [lecture for lecture in lectures if lecture.id in missing]
    left = [lecture.id for lecture in lectures if lecture.id not in missing
            and (ids or force or any(lecture.step_state(step) not in FINISHED for step in STEPS))]
    words = (f"第 {'、'.join(str(lecture.seq) for lecture in blocked)} 讲没有开始："
             f"{missing_text(path for lecture in blocked for path in missing[lecture.id])}。把录音放回原处再点一次"
             + ("；只想重写笔记不需要录音，在「重做」里选「笔记写得不好」" if any(map(can_keep, blocked)) else ""))
    return ({**params, "lectures": left} if left else None), words


def submit_run(request: Request, library: Library, course: Course, params: dict[str, Any], back: str) -> RedirectResponse:
    """提交「处理讲」，录音不在原处的讲不开始，在提示里写明。"""
    doable, absent = startable(library, request.app.state.cfg.data_dir, course, params)
    started = ""
    if doable is not None:
        enqueue(request, library, course, "run", doable)
        started = run_message(library, doable)
    flash(request, "。".join(filter(None, (started, absent))), "error" if absent else "ok")
    return redirect(back)


def keep_lectures(request: Request, library: Library, lectures: Sequence[Lecture]) -> None:
    """这几讲不重做了，用回原来做好的；没有原来的内容可留的不动。"""
    kept = []
    for lecture in lectures:
        with hold(lecture_lock(request.app.state.cfg.data_dir, lecture.id), wait=0,
                  busy=f"第 {lecture.seq} 讲正在整理，先在「处理记录」里停一下"):
            kept += keep_old(library, [library.lecture_by_id(lecture.id)])
    flash(request, "不重做了，还是原来的笔记和老师的话" if kept else "没有改动：没有以前做好的内容可以保留")


def lecture_back(form: Form, default: str) -> str:
    """从一讲页交上来的（带 back_lecture）回到那一讲，其余回 default。"""
    value = form.get("back_lecture", "")
    return f"/lectures/{int(value)}" if value.isdecimal() else default


def run_message(library: Library, params: dict[str, Any]) -> str:
    """提交处理时说清楚开始做什么。"""
    force = (params["force"] or [""])[0]
    words = {"extract": "重写笔记", "slides": "重新对课件、写笔记", "transcribe": "重新转文字", "all": "从头重做"}.get(force, "整理")
    ids = params["lectures"]
    what = f"第 {library.lecture_by_id(ids[0]).seq} 讲" if len(ids) == 1 else (f"{len(ids)} 讲" if ids else "这门课")
    if params.get("since"):
        return f"接着做剩下的{what if len(ids) == 1 else ' ' + what}，可以离开这一页"
    return f"{what}开始{words}，可以离开这一页"


def gate_url(page: str, params: dict[str, Any]) -> str:
    """课件关卡：课程还没选择是否提供课件时，回到页面并弹出选择框（带上原本要处理的讲和步骤）。"""
    query = urlencode({"gate": "1", "lecture": params["lectures"], "force": params["force"]}, doseq=True)
    return f"{page}?{query}"


def flash(
    request: Request,
    message: str,
    kind: str = "ok",
    *,
    link: dict[str, str] | None = None,
    undo: tuple[str, list[tuple[str, str]]] | None = None,
) -> None:
    """下一个页面顶部显示的提示（单人使用的本机程序，存在应用状态里即可）；link 可选。

    undo 是「撤销」按钮要交到的地址和字段；带撤销的提示不会自己消失。"""
    request.app.state.flash = {"message": message, "kind": kind if undo is None else "undo", "link": link, "undo": undo}


def take_flash(request: Request) -> dict[str, Any] | None:
    message = getattr(request.app.state, "flash", None)
    request.app.state.flash = None
    return message
