"""网页里管理课程和资料：新建课程、修改设置、删除课程、课件关卡（选择是否提供课件）、处理与重建课程记忆、
导入和删除资料（单份，或在课程资料表里勾选几份一起删）。耗时的操作都提交成后台任务。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..asr import ASR_BACKENDS, language_problem
from ..config import AppConfig, ConfigError
from ..course import LANGUAGE_NAMES, CourseSettings, SettingsError, build_settings
from ..jobs import JobStore, organizing
from ..library import Course, Library
from ..materials import MATERIAL_KINDS, Material, MaterialStore
from ..pipeline import organize
from ..pipeline.organize import delete_course, rename_course, rerun_step_for_settings
from ..pipeline.run import STEP_LABELS
from ..ui_state import forget_course, load_ui
from .forms import (
    LONG_FORM_BYTES, Form, enqueue, flash, gate_url, int_field, library_of, numbers, path_list, read_form, redirect,
    keep_lectures, lecture_back, run_params, startable, submit_job, submit_run, text_field,
)
from .course_page import rebuildable, upkeep
from .model_select import profile_option_groups

router = APIRouter()
MATERIAL_FORM_FIELDS = 1000  # 批量删除资料：每份勾选的资料一个字段
MAX_COURSE_NAME = 60
MAX_SUBJECT = 40
SETTINGS_KEYS = ("subject", "teaching", "interpreted_to")
COMMON_LANGUAGES = ("zh", "ko", "en", "ja")  # 课程表单里直接勾选的语言；其他语言填代码
LOCAL_ASR = {
    "funasr:paraformer": "本地 Paraformer（只支持中文，支持热词）",
    "funasr:sensevoice": "本地 SenseVoice（中、英、日、韩、粤）",
    "qwen3:1.7b": "本地 Qwen3-ASR 1.7B（多语种，较准）",
    "qwen3:0.6b": "本地 Qwen3-ASR 0.6B（多语种，较快）",
}


def asr_choices(cfg: AppConfig) -> dict[str, str]:
    """课程可选的大模型转写方案：API 档案写 llm:<规范引用>，Harness 渠道写 llm:harness:<name>。

    与设置页共用 ensure_target_usable() 判断：必须有音频能力且当前可用（零/负预算等过滤掉）。
    白名单直接用 cfg.ref_for_target() 生成，与下拉框的规范引用一致（同名并存时 API 写 model:<name>）。
    旧课程记录的当前不可用值由 _settings_fields 的“未修改原样保留”逻辑处理。
    """
    choices = {"": f"和设置里一样（{ASR_BACKENDS.get(cfg.asr.backend, cfg.asr.backend)}）",
               "auto": ASR_BACKENDS["auto"]}
    for profile in cfg.models.values():
        if not profile.can_transcribe_audio:
            continue
        try:
            cfg.ensure_target_usable(profile)
        except ConfigError:
            continue
        choices[f"llm:{cfg.ref_for_target(profile)}"] = (
            f"用 AI 听：{profile.name}（{profile.model or '未填型号'}）"
        )
    for channel in cfg.harnesses.values():
        if not channel.can_transcribe_audio:
            continue
        try:
            cfg.ensure_target_usable(channel)
        except ConfigError:
            continue
        choices[f"llm:{cfg.ref_for_target(channel)}"] = (
            f"用 AI 听：{channel.name}（{channel.model or '未填型号'}）"
        )
    choices.update(LOCAL_ASR)
    return choices


def _canonical_course_asr(cfg: AppConfig, spec: str) -> str:
    """课程转写引用规范化：旧写法 llm:agy_gemini 若能解析成 Harness 渠道，规范成 llm:harness:agy_gemini。

    只影响编辑页的选中回显；不落库、不写盘，只打开不保存的课程不会被改写成新值。
    """
    text = (spec or "").strip()
    if text.startswith("llm:"):
        arg = text.split(":", 1)[1]
        from .model_select import canonical_profile_ref

        canonical = canonical_profile_ref(cfg, arg)
        if canonical is not None:
            return f"llm:{canonical}"
    return text


def asr_choices_grouped(cfg: AppConfig, current: str = "") -> dict[str, Any]:
    """课程页「转写方案」分组下拉：默认/自动、大模型转写（API / 本机 Harness 两组）、本地语音识别。"""
    groups = profile_option_groups(cfg, current, value_prefix="llm:", label_prefix="用 AI 听：",
                                   audio_only=True)
    return {
        "default_label": f"和设置里一样（{ASR_BACKENDS.get(cfg.asr.backend, cfg.asr.backend)}）",
        "auto_label": ASR_BACKENDS["auto"],
        "api": groups.api,
        "harness": groups.harness,
        "missing": groups.missing,
        "local": LOCAL_ASR,
    }


def like_recent(library: Library, data_dir: Path) -> dict[str, Any]:
    """新开一门课时，讲课说什么话、有没有现场翻译照着最近那门课来：上次看的那门，没看过就用最后加的那门。

    like 是「和发酵学一样：」；like_note 写在折着的那一行上，只有带上了现场翻译才有。
    """
    courses, last = library.courses(), load_ui(data_dir).last_course
    course = next((item for item in courses if item.id == last), max(courses, key=lambda item: item.id, default=None))
    if course is None:
        return {"defaults": CourseSettings(), "like": "", "like_note": ""}
    name, settings = course.name, course.settings
    like = f"和{' ' if name[:1].isascii() else ''}{name}{' ' if name[-1:].isascii() else ''}一样："
    spoken = "、".join(LANGUAGE_NAMES.get(code, code) for code in settings.languages)
    to = settings.interpreted_to
    return {"defaults": build_settings(teaching=",".join(settings.languages), interpreted_to=to), "like": like,
            "like_note": f"{like}{spoken}，现场翻译成{LANGUAGE_NAMES.get(to, to)}" if to else ""}


def _form_context(request: Request, course: Course | None, **extra: Any) -> dict[str, Any]:
    from .app import sync_cfg_from_disk

    cfg = sync_cfg_from_disk(request.app)
    if course is None:
        with library_of(request) as library:
            extra = like_recent(library, cfg.data_dir) | extra
    settings = course.settings if course else extra["defaults"]
    current_asr = _canonical_course_asr(cfg, course.asr or "") if course else ""
    return {"course": course, "asr_choices": asr_choices(cfg), "asr_groups": asr_choices_grouped(cfg, current_asr),
            "LANGUAGE_NAMES": LANGUAGE_NAMES,
            "COMMON_LANGUAGES": COMMON_LANGUAGES, "defaults": settings,
            "teaching_other": ",".join(code for code in settings.languages if code not in COMMON_LANGUAGES),
            "current_asr": current_asr,
            **extra}


def _settings_fields(
    form: Form, cfg: AppConfig, *, current_asr: str = "",
) -> dict[str, Any]:
    """表单里的课程设置：勾选的授课语言加上填写的其他语言代码；取值由 build_settings 校验，
    转写方案不支持课程的语言时拦下。

    课程转写新指定的目标必须是 asr_choices() 里的当前可用方案；编辑课程时，未修改的当前
    不可用引用（含旧规范写法）原样保留到数据库，不因保存其他字段被静默改指或拒绝。
    """
    asr = form.get("asr", "")
    choices = asr_choices(cfg)
    current_display = _canonical_course_asr(cfg, current_asr) if current_asr else ""
    preserve_current = bool(current_asr) and asr in (current_asr, current_display)
    if asr not in choices and not preserve_current:
        if asr.startswith("llm:"):
            try:
                target = cfg.resolve_target(asr.split(":", 1)[1])
            except ConfigError:
                target = None
            if target is not None:
                try:
                    cfg.ensure_target_usable(target)
                except ConfigError as exc:
                    raise HTTPException(400, f"现在用不了：{exc}") from None
                if not target.can_transcribe_audio:
                    raise HTTPException(400, f"「{target.name}」听不了录音，换一个")
        raise HTTPException(400, f"没有这种转文字的办法：{asr}")
    other = text_field(form, "teaching_other", "其他授课语言", 60)
    fields = {"subject": text_field(form, "subject", "学科", 40) or "医学",
              "teaching": ",".join([*form.getlist("teaching"), other]),
              "interpreted_to": text_field(form, "interpreted_to", "现场翻译成的语言", 20)}
    try:
        settings = build_settings(**fields)
    except SettingsError as exc:
        raise HTTPException(400, f"课程设置不正确：{exc}") from None
    problem = language_problem(cfg, asr or None, settings)
    if problem:
        raise HTTPException(400, problem)
    stored_asr = current_asr if preserve_current and asr not in choices else (asr or None)
    return {**fields, "asr": stored_asr, "instructions": form.get("instructions", "")}


@router.get("/courses/new", response_class=HTMLResponse)
def new_course(request: Request) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(request, "course_form.html", _form_context(request, None))


@router.post("/courses")
async def create_course(request: Request) -> RedirectResponse:
    from .app import sync_cfg_from_disk

    form = await read_form(request, LONG_FORM_BYTES)
    name = text_field(form, "name", "课程名", MAX_COURSE_NAME)
    if not name:
        raise HTTPException(400, "先写上课名")
    fields = _settings_fields(form, sync_cfg_from_disk(request.app))
    fields["subject"] = form.get("subject", "").strip() or name[:MAX_SUBJECT]  # 没写学科就用课名
    with library_of(request) as library:
        settings = build_settings(**{key: fields[key] for key in SETTINGS_KEYS})
        course = library.add_course(name, settings, fields["asr"], fields["instructions"])
        if form.get("slides") == "none":
            library.update_course(course.id, slides="none")
    return redirect(f"/courses/{course.id}")


@router.get("/courses/{course_id}/settings", response_class=HTMLResponse)
def course_settings(request: Request, course_id: int, saved: str = "") -> HTMLResponse:
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        extra = upkeep(library, course) | {"organizing": organizing(library, course)}
    rerun = saved if saved in STEP_LABELS else ""
    context = _form_context(request, course, saved=bool(saved), rerun=rerun, **extra)
    return request.app.state.templates.TemplateResponse(request, "course_form.html", context)


@router.post("/courses/{course_id}/settings")
async def save_course_settings(request: Request, course_id: int) -> RedirectResponse:
    from .app import sync_cfg_from_disk

    cfg = sync_cfg_from_disk(request.app)
    form = await read_form(request, LONG_FORM_BYTES)
    with library_of(request) as library:
        old = library.course_by_id(course_id)
        name = text_field(form, "name", "课名", MAX_COURSE_NAME)
        fields = _settings_fields(form, cfg, current_asr=old.asr or "")
        if name and name != old.name:
            if organizing(library, old):  # 打开这一页以后才开始整理的：课名先不改，别的照样存，不能让他白写
                flash(request, "课名没有改：正在整理录音，做完就能改。别的都存好了", "error")
            else:
                rename_course(library, cfg.data_dir, old, name)
        new = library.update_course(course_id, **fields)
        processed = any(lecture.status for lecture in library.lectures(new))
    step = rerun_step_for_settings(old, new) if processed else None
    return redirect(f"/courses/{course_id}/settings?saved={step or 'none'}")


@router.post("/courses/{course_id}/delete")
async def remove_course(request: Request, course_id: int) -> RedirectResponse:
    form = await read_form(request)
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        if form.get("confirm", "").strip() != course.name:
            raise HTTPException(400, "要写上完整的课名才能删")
        delete_course(library, request.app.state.cfg.data_dir, course)
    forget_course(request.app.state.cfg.data_dir, course_id)
    flash(request, f"删掉了「{course.name}」，原来的录音没有动")
    return redirect("/")


@router.post("/courses/{course_id}/harness/reset")
async def reset_harness(request: Request, course_id: int) -> RedirectResponse:
    """重置本课 Harness 上下文：先取消本课在途任务（经 Broker 取消对应会话在途 turn），
    再清映射、登记过的原生会话与课程工作区。"""
    await read_form(request)
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        active = JobStore(library).active_jobs(course)
    for job in active:
        request.app.state.jobs.cancel(job.id)
    from ..llm.harness.broker import reset_course_harness

    result = reset_course_harness(request.app.state.cfg.data_dir, course.id)
    if result.unconfirmed:
        flash(request, "已经让它忘掉，但没有收到回应，稍后再试一次", "warning")
    elif result.busy:
        flash(
            request,
            f"已忘掉 {result.cleaned} 段对话；还有 {result.busy} 段正在用，稍后再试",
            "warning",
        )
    else:
        flash(request, f"已忘掉这门课的 {result.cleaned} 段对话")
    return redirect(f"/courses/{course_id}/settings")


# ---------- 课件关卡、处理、重建 ----------


@router.post("/courses/{course_id}/slides")
async def no_slides(request: Request, course_id: int) -> RedirectResponse:
    """课件关卡：声明这门课不提供课件；then_run 时接着提交原本要做的处理。"""
    form = await read_form(request)
    with library_of(request) as library:
        course = library.update_course(course_id, slides="none")
        if form.get("then_run") == "1":
            return submit_run(request, library, course, run_params(form, library, course), f"/courses/{course_id}#chapters")
    return redirect(f"/courses/{course_id}")


@router.post("/courses/{course_id}/run")
async def run_course(request: Request, course_id: int) -> RedirectResponse:
    form = await read_form(request)
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        params = run_params(form, library, course)
        if course.slides == "unset":
            return redirect(gate_url(f"/courses/{course_id}", params))
        return submit_run(request, library, course, params, f"/courses/{course_id}#chapters")


@router.post("/courses/{course_id}/keep")
async def keep_course(request: Request, course_id: int) -> RedirectResponse:
    """整门课的重做停在了读录音或听写：不重做了，没重做的几讲都保留原来的。"""
    form = await read_form(request)
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        ids = run_params(form, library, course)["lectures"]
        keep_lectures(request, library, [library.lecture_by_id(lecture_id) for lecture_id in ids])
    return redirect(f"/courses/{course_id}#chapters")


@router.post("/courses/{course_id}/rebuild")
async def rebuild_course(request: Request, course_id: int) -> RedirectResponse:
    form = await read_form(request)
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        from_seq = int_field(form, "from_seq", "讲次", required=False)
        back = lecture_back(form, f"/courses/{course_id}#chapters")
        if from_seq is None and not rebuildable(library, course) and not JobStore(library).active_jobs(course):
            flash(request, "考点的分章已经是最新的，没有改动")
            return redirect(back)
        return submit_job(request, library, course, "rebuild", {"from_seq": from_seq}, back,
                          "开始重新给考点分章，可以离开这一页")


# ---------- 资料 ----------


@router.post("/courses/{course_id}/materials")
async def import_material(request: Request, course_id: int) -> RedirectResponse:
    """导入资料（后台任务）；从课件关卡来的（then_run）导入后接着处理原本要处理的讲。"""
    form = await read_form(request, LONG_FORM_BYTES)
    kind = form.get("kind", "")
    if kind not in MATERIAL_KINDS:
        raise HTTPException(400, "请选择资料类型")
    params = {"paths": [str(path) for path in path_list(form.get("paths", ""), "资料")], "kind": kind,
              "title": text_field(form, "title", "标题"), "process": form.get("process") == "1"}
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        enqueue(request, library, course, "import_material", params)
        if form.get("then_run") == "1":  # 同一条队列，导入完才开始处理
            doable, absent = startable(library, request.app.state.cfg.data_dir, course, run_params(form, library, course))
            if doable is not None:
                enqueue(request, library, course, "run", doable)
            flash(request, "开始加课件" + ("，加完接着整理录音" if doable else "") + (f"。{absent}" if absent else ""),
                  "error" if absent else "ok")
            return redirect(f"/courses/{course_id}#chapters")
    flash(request, "开始加了，做完会告诉你")
    return redirect(f"/courses/{course_id}#materials")


@router.post("/courses/{course_id}/materials/process")
async def process_materials(request: Request, course_id: int) -> RedirectResponse:
    await read_form(request)
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        return submit_job(request, library, course, "process_material", {"materials": []},
                          f"/courses/{course_id}#materials", "接着识别没识别完的，可以离开这一页")


@router.post("/materials/{material_id}/delete")
async def delete_material(request: Request, material_id: int) -> RedirectResponse:
    await read_form(request)
    with library_of(request) as library:
        material = MaterialStore(library).get(material_id)
        course = library.course_by_id(material.course_id)
        _remove_materials(request, library, course, [material])
    return redirect(f"/courses/{course.id}#materials")


@router.post("/courses/{course_id}/materials/delete")
async def delete_materials(request: Request, course_id: int) -> RedirectResponse:
    """删除课程资料表里勾选的几份资料（填错了、重复导入了的，删掉后重新导入）。"""
    form = await read_form(request, LONG_FORM_BYTES, MATERIAL_FORM_FIELDS)
    ids = list(dict.fromkeys(numbers(form.getlist("material"), "资料编号")))
    if not ids:
        raise HTTPException(400, "先勾选要删除的")
    with library_of(request) as library:
        course = library.course_by_id(course_id)
        store = MaterialStore(library)
        materials = [store.get(material_id) for material_id in ids]
        if any(material.course_id != course.id for material in materials):
            raise HTTPException(400, "所选的资料不属于这门课")
        _remove_materials(request, library, course, materials)
    return redirect(f"/courses/{course.id}#materials")


def _remove_materials(request: Request, library: Library, course: Course, materials: list[Material]) -> None:
    """删除资料，提示删了什么、哪些讲下次处理时要重新匹配课件。原文件不受影响。
    后台任务在处理别的讲和资料时也可以删除（见 organize.delete_materials）。"""
    result = organize.delete_materials(library, request.app.state.cfg.data_dir, course, materials)
    single = len(materials) == 1
    what = f"「{materials[0].title}」" if single else f" {len(materials)} 份"
    note = (f"；{len(result.affected)} 讲用到了{'这份' if single else '这些'}课件，下次整理时会重新找"
            if result.affected else "")
    if result.cancelled:
        note += f"；只认这几份课件的 {len(result.cancelled)} 件事也不做了"
    flash(request, f"删掉了{what}{note}")
