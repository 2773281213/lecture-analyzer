"""交接的几个动作：交给它、重新打开、换工具接着做、放弃、查状态。网页和命令行共用。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from ..config import AppConfig
from ..library import Course, Library, LibraryError
from .importer import harness_channel, resolve_checker
from .package import build_package, remove_packages
from .runners import (
    CODEXHOST, NATIVE, NATIVE_HARNESSES, STOPPED, TAKE_OVER, LaunchRequest, Runner, RunnerError, RunnerStatus,
    create_runner, harness_label, missing_package, require_package,
)
from .store import ABANDONED, WAITING, Handoff, HandoffStore

MAX_TYPES_CHARS, MAX_REQUIREMENTS_CHARS = 1000, 4000


class AlreadyWaiting(LibraryError):
    """这门课已有一份在等结果：先问用户是接着上次的，还是另做一份。"""

    def __init__(self, handoff: Handoff) -> None:
        super().__init__(f"这门课已经有一份在等结果（交接 #{handoff.id}，交给 {harness_label(handoff.harness)}，"
                         f"{handoff.created_at.replace('T', ' ')}）。接着上次的：lec handoff reopen {handoff.id}；"
                         "另做一份：加 --new")
        self.handoff = handoff


def launch_request(library: Library, handoff: Handoff) -> LaunchRequest:
    course = library.course_by_id(handoff.course_id)
    request = LaunchRequest(
        package=Path(handoff.package_dir), title=f"课程书架·{course.name}考前整理", harness=handoff.harness,
        model=str(handoff.params.get("model") or ""), effort=str(handoff.params.get("effort") or ""),
    )
    return replace(request, opening=TAKE_OVER) if handoff.params.get("taken_over") else request


def _target_params(cfg: AppConfig, runner: str, harness: str, params: dict[str, Any]) -> dict[str, Any]:
    """检查接入方式和交给谁；没填型号的，用设置里给这一家配置的。"""
    if runner not in (NATIVE, CODEXHOST):
        raise RunnerError(f"未知的接入方式：{runner}")
    if not harness.strip():
        raise RunnerError("请选择交给谁")
    if runner == NATIVE and harness not in NATIVE_HARNESSES:
        raise RunnerError(f"直接打开窗口不支持「{harness}」")
    if runner == NATIVE and not params.get("model") and (channel := harness_channel(cfg, harness)) is not None:
        return {**params, "model": channel.model}
    return dict(params)


def hand_off(cfg: AppConfig, library: Library, course: Course, *, runner: str = NATIVE, harness: str = "claude-code",
             params: dict[str, Any] | None = None, engine: Runner | None = None, launch: bool = True,
             new: bool = False) -> Handoff:
    """导出交接包并拉起对应的 harness。

    能提前发现的问题都在导出之前说清楚：已有一份在等结果（new 为真时不问）、核对档案名不对、没登录、没运行。
    拉起失败时撤掉这条记录和刚导出的文件夹，让用户改了再试。
    """
    params = _target_params(cfg, runner, harness, params or {})
    store = HandoffStore(library)
    if not new and (waiting := store.waiting(course)):
        raise AlreadyWaiting(waiting[0])
    if params.get("checker"):
        resolve_checker(cfg, str(params["checker"]))
    if launch:
        engine = engine or create_runner(runner)
        engine.preflight(harness)
    handoff = store.add(course, runner, harness, params)
    try:
        package = build_package(
            library, cfg.data_dir, course, handoff.id, config=cfg.source or cfg.root / "config.toml",
            question_types=str(params.get("question_types") or ""), requirements=str(params.get("requirements") or ""),
            checker=str(params.get("checker") or ""),
        )
        store.set_package(handoff.id, str(package))
        handoff = store.get(handoff.id)
        if launch:
            store.set_session(handoff.id, engine.start(launch_request(library, handoff)))
    except BaseException:
        store.remove(handoff.id)
        remove_packages(cfg.data_dir, course, [handoff.id])
        raise
    return store.get(handoff.id)


def reopen(library: Library, handoff: Handoff, message: str = "", engine: Runner | None = None) -> Handoff:
    """重新打开上次的会话，可以顺带一条意见；有没有可续的会话由各接入自己判断，没有就重新开始。"""
    if handoff.state == ABANDONED:
        raise LibraryError("这次整理已经放弃了")
    require_package(Path(handoff.package_dir))
    engine = engine or create_runner(handoff.runner)
    session = engine.resume(launch_request(library, handoff), handoff.session, message)
    store = HandoffStore(library)
    if session != handoff.session:
        store.set_session(handoff.id, session)
    return store.get(handoff.id)


def switch(cfg: AppConfig, library: Library, handoff: Handoff, *, runner: str, harness: str, model: str = "",
           effort: str = "", engine: Runner | None = None) -> Handoff:
    """换一个工具接着做（例如额度用完）：同一个交接包、同一条记录，开场白让它先看已有的草稿。"""
    if handoff.state == ABANDONED:
        raise LibraryError("这次整理已经放弃了")
    require_package(Path(handoff.package_dir))
    params = _target_params(cfg, runner, harness,
                            {**handoff.params, "model": model, "effort": effort, "taken_over": True})
    engine = engine or create_runner(runner)
    engine.preflight(harness)
    try:  # 先请原来的停下，免得两边同时改一份成品；停不下来不影响换人（窗口由用户自己关）
        create_runner(handoff.runner).cancel(handoff.session)
    except RunnerError:
        pass
    store = HandoffStore(library)
    request = launch_request(library, replace(handoff, runner=runner, harness=harness, params=params))
    session = engine.start(request)  # 拉起来了才改记录
    store.set_target(handoff.id, runner, harness, params)
    store.set_session(handoff.id, session)
    return store.get(handoff.id)


def abandon(library: Library, handoff: Handoff, engine: Runner | None = None) -> str:
    """不再等结果；已入库的版本保留。返回要提醒用户的话（取消失败时）。"""
    HandoffStore(library).set_state(handoff.id, ABANDONED)
    if handoff.state != WAITING:
        return ""
    try:
        (engine or create_runner(handoff.runner)).cancel(handoff.session)
    except RunnerError as exc:
        return f"已经不再等结果，但没能停下那边的会话：{exc}"
    return ""


def status(library: Library, handoff: Handoff, engine: Runner | None = None) -> RunnerStatus:
    if message := missing_package(Path(handoff.package_dir)):
        return RunnerStatus(STOPPED, message, link=str(handoff.session.get("link") or ""))
    return (engine or create_runner(handoff.runner)).status(launch_request(library, handoff), handoff.session)
