"""本机 Harness 子进程环境清洗与受控执行。

应用启动时 load_config 会将书库 .env 里的中转站地址与密钥写入 os.environ。
子进程启动前按黑名单彻底清洗这些路由与密钥变量（Windows 下大小写不敏感），
同时保留 CODEX_HOME、CLAUDE_CONFIG_DIR、代理与证书、以及系统运行所必需的变量。
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ...proc import NO_WINDOW, kill_tree
from .discovery import ResolvedCommand
from .job import assign_harness_child

# 按前缀清洗的路由/密钥/宿主嵌套变量（大写比对）
_STRIP_PREFIXES = (
    "ANTHROPIC_",
    "OPENAI_",
    "GEMINI_",
    "DEEPSEEK_",
    "DASHSCOPE_",
    "MOONSHOT_",
    "ZHIPUAI_",
    "CODEXHOST_",
    "LEC_HARNESS_BROKER_",  # Broker 令牌只给 worker，绝不传给 Harness CLI 子进程
)

# 按精确变量名清洗的环境变量（大写比对）；注意刻意不清洗 CODEX_HOME 与 CLAUDE_CONFIG_DIR
_STRIP_EXACT = frozenset({
    "GOOGLE_API_KEY",
    "GOOGLE_GEMINI_BASE_URL",
    "GOOGLE_VERTEX_BASE_URL",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
    "CODE_ASSIST_ENDPOINT",
    "CLAUDE_MODEL",
    "GPT_MODEL",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_SIMPLE",
    "CLAUDE_CODE_BARE",
})

# 由 load_config 动态登记的所有模型档案声明过的变量名（只存变量名，从不存值）
_CONFIGURED_VARS_LOCK = threading.Lock()
_CONFIGURED_ENV_VARS: set[str] = set()


def register_configured_env_vars(names: Iterable[str]) -> None:
    """登记配置档案里声明过的 api_key_env / base_url_env / model_env 变量名，启动子进程时一并剥离。"""
    cleaned = {name.strip().upper() for name in names if name and name.strip()}
    if not cleaned:
        return
    with _CONFIGURED_VARS_LOCK:
        _CONFIGURED_ENV_VARS.update(cleaned)


def clear_configured_env_vars() -> None:
    """清空动态登记的变量名集合（供单元测试使用）。"""
    with _CONFIGURED_VARS_LOCK:
        _CONFIGURED_ENV_VARS.clear()


def _should_strip(name: str, extra_upper: frozenset[str]) -> bool:
    upper = name.upper()
    if upper in _STRIP_EXACT or upper in extra_upper:
        return True
    return upper.startswith(_STRIP_PREFIXES)


def _find_env_key(env: dict[str, str], target: str) -> str:
    """Windows 环境变量名大小写不敏感，修改前先找回原大小写键名避免产生重复键。"""
    if os.name != "nt":
        return target
    target_upper = target.upper()
    for existing in env:
        if existing.upper() == target_upper:
            return existing
    return target


def build_clean_env(
    *,
    base_env: Mapping[str, str] | None = None,
    extra_strip_vars: Iterable[str] = (),
    extra_env: Mapping[str, str] | None = None,
    prepend_path: Path | None = None,
) -> dict[str, str]:
    """构造清洗后的子进程环境变量表：剔除中转/嵌套干扰项，保留本地登录、代理与证书，最后叠加 options.env。"""
    source = os.environ if base_env is None else base_env
    with _CONFIGURED_VARS_LOCK:
        dynamic = set(_CONFIGURED_ENV_VARS)
    dynamic.update(name.strip().upper() for name in extra_strip_vars if name and name.strip())
    strip_exact = frozenset(dynamic)

    cleaned = {key: value for key, value in source.items() if not _should_strip(key, strip_exact)}

    # 统一 UTF-8 与无彩色输出，避免 Windows 默认代码页或 ANSI 转义污染 JSON 解析
    defaults = {
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "NO_COLOR": "1",
        "TERM": "dumb",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }
    for key, value in defaults.items():
        cleaned[_find_env_key(cleaned, key)] = value

    if prepend_path is not None:
        path_key = _find_env_key(cleaned, "PATH")
        current = cleaned.get(path_key, "")
        folder = str(prepend_path)
        parts = [p for p in current.split(os.pathsep) if p]
        lower_set = {p.lower() for p in parts} if os.name == "nt" else set(parts)
        if (folder.lower() if os.name == "nt" else folder) not in lower_set:
            cleaned[path_key] = os.pathsep.join([folder, *parts]) if parts else folder

    # options.env 最后叠加，允许用户显式覆写代理、CLAUDE_CONFIG_DIR 等
    if extra_env:
        for key, value in extra_env.items():
            name = str(key).strip()
            if name:
                cleaned[_find_env_key(cleaned, name)] = str(value)

    return cleaned


# cmd.exe 会解释的元字符（含 % 变量展开、! 延迟展开、引号与管道/重定向符），统一用 ^ 转义
_CMD_META = re.compile(r'([()\][%!^"`<>&|;, *?])')


def _escape_cmd_arg(value: str) -> str:
    """把单个参数转义成可安全穿过 `cmd.exe /s /c` 和 .cmd 里 `%*` 二次展开的形式。

    规则与 npm 生态通用的 cross-spawn 一致：先按 MSVC CRT 规则加引号（引号前的反斜杠加倍并转义引号、
    结尾反斜杠加倍），再给所有元字符加 ^；因为目标是批处理脚本（%* 会被 cmd 再解析一遍），所以转义两次。
    这样 `%PATH%`、`50%`、引号、`&`、`|`、结尾反斜杠都能原样到达最终程序。
    """
    value = re.sub(r'(\\*)"', lambda m: m.group(1) * 2 + '\\"', value)
    value = re.sub(r"(\\*)$", lambda m: m.group(1) * 2, value)
    value = f'"{value}"'
    for _ in range(2):
        value = _CMD_META.sub(r"^\1", value)
    return value


def popen_command(
    resolved: ResolvedCommand,
    args: Sequence[str],
    *,
    cwd: Path | str,
    env: Mapping[str, str],
    stdin: int = subprocess.DEVNULL,
    stdout: int = subprocess.PIPE,
    stderr: int = subprocess.PIPE,
) -> subprocess.Popen[bytes]:
    """统一启动本机 CLI 子进程：带 NO_WINDOW、UTF-8 环境，并正确处理 Windows .cmd/.bat 的空格与中文路径。"""
    if resolved.is_batch and os.name == "nt":
        comspec = env.get("ComSpec") or env.get("COMSPEC") or "cmd.exe"
        # 脚本路径本身只做元字符转义（不加引号），参数按批处理规则双重转义；整行原样交给 CreateProcessW
        script = _CMD_META.sub(r"^\1", str(resolved.executable))
        inner = " ".join([script, *(_escape_cmd_arg(item) for item in args)])
        cmdline = f'"{comspec}" /d /v:off /s /c "{inner}"'
        proc = subprocess.Popen(
            cmdline,
            executable=comspec,
            cwd=str(cwd),
            env=dict(env),
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            creationflags=NO_WINDOW,
        )
        assign_harness_child(proc)
        return proc
    proc = subprocess.Popen(
        [*resolved.runner, *args],
        cwd=str(cwd),
        env=dict(env),
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        creationflags=NO_WINDOW,
    )
    assign_harness_child(proc)
    return proc


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: str
    stderr: str


_CLI_POLL_INTERVAL_S = 0.2  # 轮询取消标志与总截止时间的间隔


def _close_process_streams(proc: subprocess.Popen[bytes]) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def run_cli_process(
    resolved: ResolvedCommand,
    args: Sequence[str],
    *,
    cwd: Path | str,
    env: Mapping[str, str],
    stdin_text: str | None = None,
    timeout_s: float = 600.0,
    cancel: threading.Event | None = None,
) -> ProcessResult:
    """运行一次性 CLI 子进程（无弹窗、UTF-8 管道），超时或取消时强制终止整棵子进程树。

    cancel 给出时每 0.2 秒检查一次，置位后立刻结束进程并抛出 HarnessCancelled；
    总时长超过 timeout_s 时抛出 subprocess.TimeoutExpired（由各驱动转成业务超时提示）。
    """
    if cancel is not None and cancel.is_set():
        from . import HarnessCancelled

        raise HarnessCancelled("本机 Harness 请求在启动子进程前已取消")
    proc = popen_command(
        resolved,
        args,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    input_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
    deadline = time.monotonic() + timeout_s
    out_bytes: bytes | None = None
    err_bytes: bytes | None = None
    first = True
    try:
        while True:
            if cancel is not None and cancel.is_set():
                from . import HarnessCancelled

                raise HarnessCancelled("本机 Harness 请求已取消，已终止子进程")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(
                    proc.args, timeout_s, output=out_bytes, stderr=err_bytes
                )
            try:
                out_bytes, err_bytes = proc.communicate(
                    input=input_bytes if first else None,
                    timeout=min(_CLI_POLL_INTERVAL_S, remaining),
                )
            except subprocess.TimeoutExpired as exc:
                first = False
                out_bytes = exc.output if exc.output is not None else out_bytes
                err_bytes = exc.stderr if exc.stderr is not None else err_bytes
                continue
            first = False
            break
        return ProcessResult(
            returncode=proc.returncode or 0,
            stdout=(out_bytes or b"").decode("utf-8", errors="replace"),
            stderr=(err_bytes or b"").decode("utf-8", errors="replace"),
        )
    except BaseException:
        kill_tree(proc)
        # 排空管道并释放句柄，避免子进程退出后的资源泄漏警告
        _close_process_streams(proc)
        raise
