"""经 CodexHost 交接：用 codexhost 命令行派一个会话，能用它列出的任意 harness、型号和思考强度（0.56.1 核对过）。

- 身份：外部程序调用时，命令行自己读本机的 ~/.codexhost/cli-credentials.json；本软件不读、不存里面的令牌。
  书架如果是从 CodexHost 会话里启动的，会继承 CODEXHOST_* 变量，派出去的活就成了那个会话的子任务，
  所以每次调用都先清掉这些变量，只保留自定义的数据目录；
- 「completed」不等于做成了：额度用完、登录失效、把活丢到后台就结束，都会显示 completed。有没有做出东西只看
  交接包里的成品文件，这里只如实转述会话状态；
- codex:// 链接要在 Windows 里登记过打开方式才点得开；没登记时启动 CodexHost 桌面端，并给出本机网页地址；
- 会话可能停下来提问，用户也可能在 CodexHost 里直接打断或接着聊，所以状态每次都现查，不自己记。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

from .. import apphome
from ..proc import NO_WINDOW
from .runners import (
    NEEDS_INPUT, RUNNING, STOPPED, UNKNOWN, LaunchRequest, RunnerError, RunnerStatus, fetch_result,
    require_package,
)
from .shelf import spawn_detached

CLI_ENV = "CODEXHOST_CLI_PATH"
SETTING = "codexhost_cli"  # 用户在书架里填的命令行路径
_KEEP_ENV = ("CODEXHOST_DATA_DIR",)
# 最后一个会让 cmd 不在当前目录找程序，Antigravity 的联网拦截脚本就启动不了
_STRIP_EXACT = ("CODEX_THREAD_ID", "CLAUDECODE", "AI_AGENT", "NODEFAULTCURRENTDIRECTORYINEXEPATH")
CALL_TIMEOUT_S = 60.0
STATUS_TIMEOUT_S = 10.0
INSPECT_TIMEOUT_S = 90.0  # 查型号要等对应 harness 启动
OPENING_FILE = "开场.txt"
FALLBACK_HINT = "也可以改用「直接打开窗口」，它不依赖 CodexHost。"
_NOT_FOUND = ("找不到 CodexHost 的命令行 codexhost：请先安装并打开 CodexHost；装在别处的话，在下面填 codexhost.exe 的完整路径。"
              + FALLBACK_HINT)
_ERROR_HINTS = {
    "RUNTIME_UNREACHABLE": "连不上 CodexHost：请先打开 CodexHost，再试一次。" + FALLBACK_HINT,
    "THREAD_BUSY": "那边还在忙，这条意见没有送出去（也不会保留）。等它停下来再发，或直接在 CodexHost 的会话里说。",
}


class CodexHostError(RunnerError):
    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


def find_cli() -> Path | None:
    """命令行的位置：环境变量 → PATH → 用户在书架里填的路径。"""
    candidates = (os.environ.get(CLI_ENV, ""), shutil.which("codexhost") or "",
                  str(apphome.read_settings().get(SETTING) or ""))
    for candidate in candidates:
        text = candidate.strip().strip('"')
        if text and Path(text).is_file():
            return Path(text)
    return None


def save_cli_path(value: str) -> None:
    text = value.strip().strip('"')
    if not text or not Path(text).is_file():
        raise CodexHostError(f"这个文件不存在：{text or '（没有填）'}")
    apphome.write_settings({**apphome.read_settings(), SETTING: text})


def external_env() -> dict[str, str]:
    """以外部程序的身份调用：去掉继承来的会话变量，其余照旧。"""
    return {name: value for name, value in os.environ.items()
            if name.upper() in _KEEP_ENV
            or not (name.upper().startswith("CODEXHOST_") or name.upper() in _STRIP_EXACT)}


def _run(args: list[str], timeout_s: float) -> subprocess.CompletedProcess[bytes]:
    cli = find_cli()
    if cli is None:
        raise CodexHostError(_NOT_FOUND, "NOT_FOUND")
    try:
        return subprocess.run([str(cli), *args], capture_output=True, stdin=subprocess.DEVNULL,
                              env=external_env(), timeout=timeout_s, creationflags=NO_WINDOW, check=False)
    except subprocess.TimeoutExpired:
        raise CodexHostError(f"CodexHost 在 {timeout_s:g} 秒内没有回应，请确认它正常运行后再试。{FALLBACK_HINT}",
                             "TIMEOUT") from None
    except OSError as exc:
        raise CodexHostError(f"没能运行 {cli}：{exc}", "NOT_FOUND") from exc


def call(args: list[str], *, timeout_s: float = CALL_TIMEOUT_S) -> dict[str, Any]:
    """运行一条 codexhost 命令并解析 JSON；失败时换成用户能照做的说明。"""
    done = _run([*args, "--format", "json"], timeout_s)
    stdout = done.stdout.decode("utf-8", errors="replace")
    if done.returncode == 0:
        data = _json(stdout)
        if data is None:
            raise CodexHostError("CodexHost 返回了看不懂的内容，可能是版本不兼容", "BAD_OUTPUT")
        return data
    error = (_json(done.stderr.decode("utf-8", errors="replace")) or _json(stdout) or {}).get("error") or {}
    code = str(error.get("code") or "")
    raise CodexHostError(_ERROR_HINTS.get(code) or f"CodexHost 报错：{error.get('message') or '没有说明'}", code)


def host_status() -> tuple[str, str]:
    """（CodexHost 是否在运行的原话，如 running；本机网页地址，没开网页时为空）。命令失败时两个都为空。"""
    try:
        text = _run(["status"], STATUS_TIMEOUT_S).stdout.decode("utf-8", errors="replace")
    except CodexHostError as exc:
        if exc.code == "NOT_FOUND":
            raise
        return "", ""
    host = re.search(r"(?m)^Host:\s*([\w-]+)", text)
    web = re.search(r"(?m)^Web:\s*running.*?(https?://\S+)", text)
    return host.group(1).lower() if host else "", web.group(1) if web else ""


def _json(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text, strict=False)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


# ---------- 可选的 harness、型号、思考强度 ----------


def list_harnesses() -> list[str]:
    found = [str(item) for item in call(["harness", "list"]).get("harnesses") or [] if item]
    if not found:
        raise CodexHostError("CodexHost 里没有可用的 harness：请先在 CodexHost 里启用一个。" + FALLBACK_HINT, "EMPTY")
    return found


def inspect_harness(harness: str) -> dict[str, Any]:
    """一个 harness 现在能选的型号和思考强度：{ready, message, models: [{id, label, thinking}], thinking: [{id, label}]}。

    名单每次现查：型号会临时从列表里消失，不写死也不缓存。
    """
    inspection = call(["harness", "inspect", harness], timeout_s=INSPECT_TIMEOUT_S).get("inspection") or {}
    catalog = inspection.get("catalog") or {}
    models = []
    for model in catalog.get("models") or []:
        model_id = str((model.get("ref") or {}).get("id") or "")
        if not model_id:
            continue
        label, resolved = str(model.get("label") or model_id), str(model.get("resolvedModelLabel") or "")
        models.append({"id": model_id, "label": f"{label}（{resolved}）" if resolved and resolved != label else label,
                       "thinking": [str(t) for t in model.get("supportedThinkingOptionIds") or []]})
    ready = inspection.get("status") == "ready"
    message = "" if ready else (str(inspection.get("message") or inspection.get("reason") or "")
                                or f"CodexHost 说 {harness} 现在不可用（{inspection.get('status') or '状态未知'}），"
                                   "请在 CodexHost 里检查安装和登录。")
    return {"ready": ready, "message": message, "models": models,
            "thinking": [{"id": str(t.get("id")), "label": str(t.get("label") or t.get("id"))}
                         for t in catalog.get("thinkingOptions") or [] if t.get("id")]}


# ---------- 接入 ----------


class CodexHostRunner:
    def preflight(self, harness: str) -> None:
        host, _ = host_status()
        if host and host != "running":
            raise CodexHostError("CodexHost 没有在运行：请先打开 CodexHost，再试一次。" + FALLBACK_HINT, "NOT_RUNNING")

    def start(self, request: LaunchRequest) -> dict[str, Any]:
        require_package(request.package)
        opening = request.package / OPENING_FILE
        opening.write_text(request.opening + "\n", encoding="utf-8")
        args = ["delegate", "start", "--harness", request.harness, "--cwd", str(request.package),
                "--task-file", str(opening), "--task-name", request.title[:120]]
        if request.model.strip():
            args += ["--model", request.model.strip()]
        if request.effort.strip():
            args.append(f"--thinking={request.effort.strip()}")
        thread_id = _thread_id(call(args))
        if not thread_id:
            raise CodexHostError("CodexHost 没有返回会话编号，可能是版本不兼容；请到 CodexHost 里看有没有新会话", "BAD_OUTPUT")
        session = {"thread_id": thread_id, "link": thread_link(thread_id)}
        open_link(session["link"])
        return session

    def resume(self, request: LaunchRequest, session: dict[str, Any], message: str = "") -> dict[str, Any]:
        """没有意见时只把会话切出来；有意见时发一条消息，对方忙着时如实说没送到。"""
        require_package(request.package)
        if not session.get("thread_id"):
            text = message.strip()
            return self.start(replace(request, opening=f"{request.opening} 用户另外说：{text}") if text else request)
        if message.strip():
            path = request.package / OPENING_FILE
            path.write_text(message.strip() + "\n", encoding="utf-8")
            call(["thread", "send", _require_thread(session), "--message-file", str(path)])
        open_link(str(session.get("link") or ""))
        return session

    def status(self, request: LaunchRequest, session: dict[str, Any]) -> RunnerStatus:
        found = self._status(request, session)
        if link_registered():
            return found
        try:
            return replace(found, web=host_status()[1])
        except CodexHostError:
            return found

    @staticmethod
    def _status(request: LaunchRequest, session: dict[str, Any]) -> RunnerStatus:
        link = str(session.get("link") or "")
        product = fetch_result(request.package) is not None
        try:
            snapshot = call(["thread", "read", _require_thread(session)])
        except CodexHostError as exc:
            return RunnerStatus(UNKNOWN, f"查不到会话现在的状态：{exc}", link=link, product=product)
        questions = [text for item in snapshot.get("pendingQuestions") or [] if (text := _question_text(item))]
        if snapshot.get("pendingQuestions"):
            return RunnerStatus(NEEDS_INPUT, "它停下来等你回答，请打开会话回答。",
                                questions or ["（问题内容请在会话里看）"], link, product=product)
        state = str(snapshot.get("status") or "")
        if state in ("running", "queued", "starting", "pending"):
            return RunnerStatus(RUNNING, f"正在整理。{_latest_progress(snapshot)}".strip(), link=link, product=product)
        reply = _final_reply(snapshot)
        if product:
            message = "这一轮已经结束，成品文件已经写出来了；满意的话在会话里说「入库」，或在这里手动导入。"
        else:
            message = "这一轮已经结束，但没有写出成品，不算完成。常见原因是额度用完、登录失效，请打开会话看看。"
        detail = f"（会话状态：{state or '未知'}）" + (f"它最后说：{reply}" if reply else "")
        return RunnerStatus(STOPPED, message + detail, link=link, product=product)

    def cancel(self, session: dict[str, Any]) -> None:
        if session.get("thread_id"):
            call(["thread", "cancel", _require_thread(session)])  # 会话本来就停着时返回 false，不算错


def thread_link(thread_id: str) -> str:
    return f"codex://threads/{thread_id}"


def link_registered() -> bool:
    """这台电脑能不能直接打开 codex:// 链接。有的机器只登记了协议名、没有登记打开它的程序，点了只会报错。"""
    if os.name != "nt":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"codex\shell\open\command") as key:
            return bool(str(winreg.QueryValueEx(key, "")[0]).strip())
    except OSError:
        return False


def open_link(link: str) -> None:
    """把会话切到用户面前：链接能用就直接打开，否则启动 CodexHost 桌面端，由用户在里面点开会话。

    打不开不影响已经派出去的活，页面上还有链接和网页地址。
    """
    if os.name != "nt" or not link.startswith("codex://threads/"):
        return
    if link_registered():
        try:
            os.startfile(link)  # noqa: S606 —— 只打开固定协议的会话链接
            return
        except OSError:
            pass
    cli = find_cli()
    if cli is None:
        return
    try:
        spawn_detached([str(cli), "app"], cwd=cli.parent, env=external_env(), flags=NO_WINDOW)
    except OSError:
        pass


def _require_thread(session: dict[str, Any]) -> str:
    thread_id = str(session.get("thread_id") or "")
    if not thread_id:
        raise CodexHostError("这次整理没有记下 CodexHost 会话，请再让 AI 整理一份")
    return thread_id


def _thread_id(data: dict[str, Any]) -> str:
    """派活的返回里取会话编号；各种写法都认（threadId、thread 链接、嵌在 child / thread 对象里）。"""
    for key in ("threadId", "childThreadId", "thread", "child"):
        value = data.get(key)
        if isinstance(value, dict):
            if found := _thread_id({**value, "threadId": value.get("threadId") or value.get("id")}):
                return found
        elif isinstance(value, str) and value:
            return value.removeprefix("codex://threads/")
    return ""


def _question_text(item: Any) -> str:
    """从提问里挑出给用户看的文字；不同 harness 的结构不一样。"""
    texts: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            texts.extend(str(value[key]) for key in ("title", "question", "prompt", "message")
                         if isinstance(value.get(key), str) and value[key].strip())
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(item.get("request") if isinstance(item, dict) else item)
    return " / ".join(dict.fromkeys(texts))[:500]


def _latest_progress(snapshot: dict[str, Any]) -> str:
    progress = snapshot.get("progress")
    last = progress[-1] if isinstance(progress, list) and progress else progress
    text = last.get("text") if isinstance(last, dict) else last
    return f"最近一句：{_short(str(text))}" if text else ""


def _final_reply(snapshot: dict[str, Any]) -> str:
    result = snapshot.get("result")
    if isinstance(result, dict):
        result = result.get("text") or result.get("message") or result.get("content")
    return _short(str(result)) if isinstance(result, str) and result.strip() else ""


def _short(text: str, limit: int = 160) -> str:
    compact = " ".join(text.split())
    return compact if len(compact) <= limit else compact[:limit] + "…"
