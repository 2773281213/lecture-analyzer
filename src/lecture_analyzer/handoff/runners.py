"""谁来整理：把交接包交给对应的 harness，之后的对话都在那边进行。

两种接入，流程里只有这一层不同（交接包、任务说明、核对、入库、渲染都共用）：
- native：打开一个新的终端窗口，直接运行 Claude Code / Antigravity 的交互界面（本模块）；
- codexhost：经 codexhost 命令行派一个会话（codexhost.py），能用它列出的任意 harness。

接口（Runner）：交出去之前先查能不能用（没登录、没运行），然后是开始、继续（重新打开，可带一条意见）、查进度、
取消、取结果。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ..library import LibraryError
from ..llm.harness import is_session_uuid
from ..llm.harness.cleanup import claude_config_dir
from ..llm.harness.discovery import ResolvedCommand, get_harness_spec, resolve_harness_command
from ..llm.harness.process import build_clean_env, run_cli_process
from .importer import product_path
from .package import AGY_SETTINGS, IMPORT_COMMAND, RULES, TASK_FILE

NATIVE, CODEXHOST = "native", "codexhost"
RUNNER_LABELS = {NATIVE: "直接打开窗口", CODEXHOST: "经 CodexHost"}
OPENING = f"请先读 README.md 和 {TASK_FILE}，然后按里面的步骤开始整理。"
TAKE_OVER = (f"这个文件夹里的工作是另一个工具做到一半的，请接着做，不要从头来。先读 README.md 和 {TASK_FILE}，"
             "再看已有的 成品.md、选题说明.md、未收录提示.md 和草稿文件，弄清做到哪一步，然后继续。")
LOGIN_CHECK_TIMEOUT_S = 10.0
TRUST_HINT = "第一次打开会先问是否信任这个文件夹：用方向键选 Yes 再回车（默认选中的是退出），之后会自动开始。"
EFFORTS = ("low", "medium", "high", "xhigh", "max")

# 进度状态
WAITING, RUNNING, NEEDS_INPUT, STOPPED, UNKNOWN = "waiting", "running", "needs_input", "stopped", "unknown"


class RunnerError(LibraryError):
    """拉起或联系 harness 失败；说明里写清怎么办。"""


class SignedOut(RunnerError):
    """这个工具还没有登录；command 是要运行的登录命令。"""

    def __init__(self, message: str, command: str) -> None:
        super().__init__(message)
        self.command = command


@dataclass(frozen=True)
class LaunchRequest:
    package: Path
    title: str
    harness: str
    model: str = ""
    effort: str = ""
    opening: str = OPENING  # 新开会话时说的第一句话


@dataclass(frozen=True)
class RunnerStatus:
    state: str
    message: str
    questions: list[str] = field(default_factory=list)
    link: str = ""
    web: str = ""  # 会话链接在这台电脑上打不开时，改用的本机网页地址
    product: bool = False  # 交接包里有没有成品文件；判断有没有做出东西只看它


class Runner(Protocol):
    def preflight(self, harness: str) -> None:
        """交出去之前先看能不能用；确定没登录或没运行时抛 RunnerError，说明该做什么。查不出来就不拦。"""

    def start(self, request: LaunchRequest) -> dict[str, Any]:
        """开始：返回续接要用的会话信息。"""

    def resume(self, request: LaunchRequest, session: dict[str, Any], message: str = "") -> dict[str, Any]:
        """继续上次会话，可以带一条意见；返回（可能更新过的）会话信息。"""

    def status(self, request: LaunchRequest, session: dict[str, Any]) -> RunnerStatus: ...

    def cancel(self, session: dict[str, Any]) -> None: ...


def fetch_result(package: Path) -> Path | None:
    """取结果：两种接入都以交接包里的成品文件为准，不看对方报告的「完成」。"""
    path = product_path(package)
    try:
        return path if path.stat().st_size > 0 else None
    except OSError:
        return None


def missing_package(package: Path) -> str:
    """交接包被删掉或移走时的说明；文件夹还在时为空串。"""
    return "" if package.is_dir() else f"整理用的文件夹不见了：{package}。可以放弃这次的，再让 AI 整理一份"


def require_package(package: Path) -> None:
    if message := missing_package(package):
        raise RunnerError(message)


def create_runner(kind: str) -> Runner:
    if kind == NATIVE:
        return NativeRunner()
    if kind == CODEXHOST:
        from .codexhost import CodexHostRunner

        return CodexHostRunner()
    raise RunnerError(f"未知的接入方式：{kind}")


# ---------- 原生窗口 ----------

# 会话里不需要的宿主变量：带着它们，新窗口会被当成别的会话的子会话，或者没有颜色
_SESSION_PREFIXES = ("CLAUDE_CODE_", "CLAUDE_AGENT_SDK_", "CODEXHOST_", "CLAUDE_PID", "CLAUDE_EFFORT")
_SESSION_KEEP = ("CLAUDE_CODE_GIT_BASH_PATH",)
# 最后一个会让 cmd 不在当前目录找程序：agy 按相对路径运行 .agents 里的联网拦截脚本，找不到就等于没拦
_SESSION_EXACT = ("AI_AGENT", "CODEX_THREAD_ID", "NO_COLOR", "TERM", "NODEFAULTCURRENTDIRECTORYINEXEPATH")
_SAFE_VALUE = re.compile(r"[A-Za-z0-9][\w.\-\[\]/~:]{0,80}")


def window_env(executable: Path) -> dict[str, str]:
    """交互窗口的环境：在 build_clean_env（去掉中转站地址、密钥、宿主会话变量）的基础上，保留正常的终端显示。"""
    env = build_clean_env(prepend_path=executable.parent)
    for name in list(env):
        upper = name.upper()
        if upper in _SESSION_KEEP:
            continue
        if upper in _SESSION_EXACT or upper.startswith(_SESSION_PREFIXES):
            del env[name]
    return env


def _checked(value: str, label: str) -> str:
    """型号和档位要拼进命令行：只允许常见字符。"""
    text = value.strip()
    if text and not _SAFE_VALUE.fullmatch(text):
        raise RunnerError(f"{label}里有不允许的字符：{text}")
    return text


def claude_arguments(request: LaunchRequest, session_id: str, *, resume: bool, message: str) -> list[str]:
    """Claude Code 交互界面的参数（2.1.357 的 --help 核对过）。

    --safe-mode 不加载用户的 CLAUDE.md、技能、插件和 MCP：编程规范和搜索类工具与整理资料无关，搜索还会带进课外内容；
    它连交接包里的 CLAUDE.md 也不加载，所以硬性要求用 --append-system-prompt 带上（续接时也要带）。
    --disallowedTools 关掉自带的联网工具。文件读写和命令照常可用，入库命令预先放行，不用每次点同意
    （「:*」和「 *」两种写法在 2.1.357 上都实测能匹配带参数和不带参数的调用）。
    """
    commands = ",".join(f"{tool}({name}:*)" for tool, name in (
        ("Bash", f"./{IMPORT_COMMAND}"), ("Bash", IMPORT_COMMAND), ("PowerShell", f".\\{IMPORT_COMMAND}"),
        ("PowerShell", f"./{IMPORT_COMMAND}")))
    args = [
        "--safe-mode", "--strict-mcp-config",
        "--disallowedTools", "WebFetch,WebSearch",
        "--allowedTools", f"Read,Glob,Grep,Write,Edit,{commands}",
        "--permission-mode", "acceptEdits",
        "--append-system-prompt", RULES,
    ]
    if model := _checked(request.model, "型号"):
        args += ["--model", model]
    if effort := _checked(request.effort, "思考强度"):
        args += ["--effort", effort]
    args += ["--resume" if resume else "--session-id", session_id]  # 单值选项放最后，后面的开场白才不会被多值选项吃掉
    return [*args, message] if message else args


def agy_arguments(request: LaunchRequest, conversation: str, *, resume: bool, message: str) -> list[str]:
    """Antigravity 交互界面的参数（1.6.3）。

    不能用 --mode auto：它会把入库命令关进终端沙箱，写不进书库。联网由交接包里的拦截脚本和会话设置挡住
    （package.write_tool_settings）。--prompt-interactive 必须放最后，否则会把后面的选项吃掉。
    """
    args = ["--mode", "accept-edits"]
    if model := _checked(request.model, "型号"):
        args += ["--model", model]
    if effort := _checked(request.effort, "思考强度"):
        args += ["--effort", effort]
    args += ["--settings", str(request.package / AGY_SETTINGS)]
    if resume:
        args += ["--conversation", conversation]
    return [*args, "--prompt-interactive", message] if message else args


def console_command(resolved: ResolvedCommand, args: list[str], *, hint: str = "") -> str:
    """新窗口的命令行：cmd /k 运行，harness 退出后窗口不关，能看到报错，也能手动运行入库命令；hint 是开头显示的一行话。"""
    parts = [*resolved.runner, *args]
    for part in parts:
        if any(ch in part for ch in '"%\r\n'):
            raise RunnerError(f"启动参数里有不能放进命令行的字符：{part}")
    first = f"chcp 65001 >nul & {f'echo {hint} & ' if hint else ''}"
    return f'cmd.exe /d /s /k "{first}' + " ".join(f'"{part}"' for part in parts) + '"'


def open_console(command: str, cwd: Path, env: Mapping[str, str]) -> None:
    from .shelf import spawn_detached

    if os.name != "nt":
        raise RunnerError("打开交互窗口目前只支持 Windows；可以自己在交接包文件夹里启动对应的命令行")
    spawn_detached(command, cwd=cwd, env=dict(env), flags=subprocess.CREATE_NEW_CONSOLE)


class NativeRunner:
    """直接打开 Claude Code / Antigravity 的交互窗口。窗口里的进度只有用户看得到，本软件只看有没有成品。"""

    def preflight(self, harness: str) -> None:
        resolved = self._resolve(harness)
        if signed_out(resolved, harness):
            command = "claude auth login" if harness == "claude-code" else "agy login"
            raise SignedOut(f"{harness_label(harness)} 还没有登录：请打开终端运行 {command}，登录后再点开始", command)

    def start(self, request: LaunchRequest) -> dict[str, Any]:
        return self._start(request, request.opening)

    def resume(self, request: LaunchRequest, session: dict[str, Any], message: str = "") -> dict[str, Any]:
        message = _one_line(message)
        claude = request.harness == "claude-code"
        session_id = str(session.get("session_id") or "") if claude else agy_conversation(request.package)
        if not session_id or (claude and not _claude_session_exists(session_id)):
            # 上次窗口在第一轮之前就关了，没有可以续的对话：重新开始，意见一起带上
            return self._start(request, f"{request.opening} 用户另外说：{message}" if message else request.opening)
        self._open(request, self._arguments(request, session_id, resume=True, message=message))
        return session

    def status(self, request: LaunchRequest, session: dict[str, Any]) -> RunnerStatus:
        label = harness_label(request.harness)
        product = fetch_result(request.package) is not None
        return RunnerStatus(WAITING, f"已交给 {label}，等待结果。过程和对话都在 {label} 的窗口里。", product=product)

    def cancel(self, session: dict[str, Any]) -> None:
        """窗口归用户管，不去关它；放弃只是不再等结果。"""

    def _start(self, request: LaunchRequest, message: str) -> dict[str, Any]:
        """Claude Code 能指定会话编号；agy 的编号由它自己生成，续接时按文件夹去查（agy_conversation）。"""
        session_id = str(uuid.uuid4())
        self._open(request, self._arguments(request, session_id, resume=False, message=message))
        return {"session_id": session_id} if request.harness == "claude-code" else {"harness": request.harness}

    @staticmethod
    def _resolve(harness: str) -> ResolvedCommand:
        spec = get_harness_spec(harness)
        if spec is None or harness not in NATIVE_HARNESSES:
            raise RunnerError(f"直接打开窗口只支持 {'、'.join(map(harness_label, NATIVE_HARNESSES))}")
        resolved = resolve_harness_command(harness, "")
        if resolved is None:
            raise RunnerError(f"找不到 {spec.display_name} 的命令 {spec.command_name}：请先安装，"
                              f"并在终端运行一次 {spec.command_name} 完成登录")
        return resolved

    @staticmethod
    def _arguments(request: LaunchRequest, session_id: str, *, resume: bool, message: str) -> list[str]:
        build = claude_arguments if request.harness == "claude-code" else agy_arguments
        return build(request, session_id, resume=resume, message=message)

    def _open(self, request: LaunchRequest, args: list[str]) -> None:
        resolved = self._resolve(request.harness)
        require_package(request.package)
        # agy 用会话设置临时信任这个文件夹，不会再问；Claude Code 的信任由用户自己确认
        hint = TRUST_HINT if request.harness == "claude-code" else ""
        open_console(console_command(resolved, args, hint=hint), request.package, window_env(resolved.executable))


def signed_out(resolved: ResolvedCommand, harness: str) -> bool:
    """确定没登录才返回真。检查用各家自己的状态命令，不花额度；检查失败、超时、看不懂结果时都当作已登录，不拦用户。"""
    args = ["auth", "status"] if harness == "claude-code" else ["login", "--status"]
    try:
        with tempfile.TemporaryDirectory(prefix="lec-login-") as folder:
            done = run_cli_process(resolved, args, cwd=folder, env=window_env(resolved.executable),
                                   timeout_s=LOGIN_CHECK_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError, LibraryError):
        return False
    if harness == "claude-code":
        try:
            data = json.loads(done.stdout)
        except ValueError:
            return False
        return isinstance(data, dict) and data.get("loggedIn") is False
    return done.returncode == 1 and "signed in as" not in done.stdout.lower()  # agy 的 --help：没登录时退出码为 1


NATIVE_HARNESSES = ("claude-code", "antigravity")


def harness_label(harness: str) -> str:
    spec = get_harness_spec(harness)
    return spec.display_name if spec is not None else harness


def _one_line(message: str) -> str:
    """意见放在启动参数里：并成一行，去掉命令行里会出问题的字符。"""
    return re.sub(r"\s+", " ", message.replace('"', "”").replace("%", "％")).strip()


def _claude_session_exists(session_id: str) -> bool:
    if not is_session_uuid(session_id):
        return False
    projects = claude_config_dir() / "projects"
    return projects.is_dir() and any(projects.glob(f"*/{session_id}.jsonl"))


def agy_conversation(package: Path) -> str:
    """agy 记着每个文件夹最近一次对话的编号；读不到时返回空串（按没有对话处理，重新开始）。"""
    path = Path.home() / ".gemini" / "antigravity-cli" / "cache" / "last_conversations.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    wanted = os.path.normcase(str(package))
    for folder, conversation in (data.items() if isinstance(data, dict) else ()):
        if os.path.normcase(str(folder)) == wanted and is_session_uuid(conversation):
            return str(conversation)
    return ""
