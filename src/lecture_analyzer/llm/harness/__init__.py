"""本机 Harness 直连驱动包：公共类型、并发限流与错误分类工具。"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel

from ..base import (
    ContentBlockedError,
    Effort,
    HarnessChannel,
    LLMError,
    ModelProfile,
    Part,
    QuotaExhaustedError,
    RefusalError,
    TruncatedOutputError,
    Usage,
    looks_content_blocked,
)
from .discovery import ResolvedCommand, get_harness_spec, probe_harness_version, resolve_harness_command

DEFAULT_MAX_CONCURRENCY = 2
HARNESS_QUEUE_TIMEOUT_CAP_S = 300.0  # 排队预算上限：作用域锁与并发槽共用
_SLOT_POLL_SECONDS = 0.1  # 等待并发槽时检查取消事件的间隔


class HarnessTransientError(RuntimeError):
    """可重试的瞬时错误（网络闪断、服务端繁忙或短时限流），由 retry_transient 统一退避重试。"""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class HarnessSessionLost(LLMError):
    """原生会话在服务端已不存在（被清理/过期），应作废映射并新建会话；QA 由漏轮补齐兜底历史。"""


class HarnessToolCallError(LLMError):
    """纯分析模式下收到白名单外的 tool_call：通知取消本轮并作废会话，不重试也不回落。"""


# 能由本程序设置输出上限的 Harness 渠道（Claude Code 经 CLAUDE_CODE_MAX_OUTPUT_TOKENS）；
# 其余渠道的 CLI 不接受本程序设置的上限，max_output 只参与分段规划。
_NATIVE_OUTPUT_LIMIT = {"claude-code"}


def truncated_error(
    profile: ModelProfile | HarnessChannel,
    max_tokens: int,
    usage: Usage | None = None,
) -> TruncatedOutputError:
    """构造统一的输出截断异常：能设置上限的渠道提示调大 max_output，不能设置的说明是 CLI 自身上限。"""
    if profile.harness_kind in _NATIVE_OUTPUT_LIMIT:
        return TruncatedOutputError(
            f"输出达到上限（{max_tokens} token）被截断。"
            f"请调大档案「{profile.name}」的 max_output，或调低本步骤的 effort。",
            usage,
        )
    spec = get_harness_spec(profile.harness_kind)
    label = spec.display_name if spec else (profile.harness_kind or profile.name)
    return TruncatedOutputError(
        f"本机 {label} 的输出被 CLI 自身的上限截断（这个 CLI 不接受本程序设置的输出上限）。"
        f"可以调小档案「{profile.name}」的 max_output，整理笔记会把长讲切成更小的段；"
        "也可以调低本步骤的 effort，或改用 API 档案。",
        usage,
    )


class HarnessCancelled(LLMError):
    """本轮被取消（用户取消任务/重置上下文）：会话进程保持存活，下一轮继续；不得当作崩溃销毁。"""


_SESSION_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def is_session_uuid(value: Any) -> bool:
    """会话 id 必须严格是标准 UUID（8-4-4-4-12 十六进制），防止映射 JSON 被篡改后越界删文件或 CLI 选项注入。"""
    return isinstance(value, str) and bool(_SESSION_UUID_RE.fullmatch(value))


@dataclass(frozen=True)
class HarnessRequest:
    profile: ModelProfile | HarnessChannel
    parts: Sequence[Part]
    system: str | None
    schema: type[BaseModel] | None
    effort: Effort | None
    max_tokens: int
    cancel: threading.Event | None = None  # Broker 无状态路径取消时置位，驱动据此结束子进程
    stateless_parts: Sequence[Part] | None = None  # 持久会话重建时改用的完整输入（如带课件的分窗请求）


@dataclass(frozen=True)
class HarnessResponse:
    text: str
    usage: Usage


class HarnessDriver(Protocol):
    kind: str

    def complete(
        self, resolved: ResolvedCommand, request: HarnessRequest, env: Mapping[str, str]
    ) -> HarnessResponse: ...

    def list_models(
        self,
        resolved: ResolvedCommand,
        timeout_s: float,
        env: Mapping[str, str],
        profile: ModelProfile | HarnessChannel | None = None,
    ) -> list[str]: ...


# 进程内按 (harness_kind, limit) 维护的并发信号量。
# 说明：只约束同一 Python 进程内的多线程并发（如 worker 子进程里的 page_digest / review_workers），
# 不跨独立进程协调。
_SEM_LOCK = threading.Lock()
_SEMAPHORES: dict[tuple[str, int], threading.Semaphore] = {}


@contextmanager
def harness_slot(
    kind: str, limit: int, *, deadline: float | None = None, cancel: threading.Event | None = None,
    timeout_s: float | None = None,
) -> Iterator[None]:
    """限制同一进程内同时运行的本机 Harness CLI 子进程数量。

    deadline 是本次请求的总排队截止时间；等待时短间隔检查 cancel，取消后抛 HarnessCancelled，
    截止时间到达仍无空槽才抛可重试的瞬态错误。timeout_s 仅为兼容调用方，等价于从现在起的截止时间。
    """
    cap = max(int(limit), 1)
    key = (kind, cap)
    with _SEM_LOCK:
        semaphore = _SEMAPHORES.get(key)
        if semaphore is None:
            semaphore = threading.Semaphore(cap)
            _SEMAPHORES[key] = semaphore
    if deadline is None and timeout_s is not None:
        deadline = time.monotonic() + max(float(timeout_s), 0.0)
    while True:
        if cancel is not None and cancel.is_set():
            raise HarnessCancelled("等待本机 Harness 并发槽时请求已取消")
        if deadline is None and cancel is None:
            semaphore.acquire()
            break
        if deadline is None:
            wait = _SLOT_POLL_SECONDS
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # 截止时间恰好到达时，空槽可能刚释放：最后非阻塞试一次，避免误报忙碌。
                if semaphore.acquire(blocking=False):
                    break
                raise HarnessTransientError(
                    f"本机 Harness「{kind}」并发已满（上限 {cap}），等待到请求排队截止时间仍未轮到，请稍后重试"
                )
            wait = min(_SLOT_POLL_SECONDS, remaining) if cancel is not None else remaining
        if semaphore.acquire(timeout=wait):
            break
    if cancel is not None and cancel.is_set():
        semaphore.release()
        raise HarnessCancelled("等待本机 Harness 并发槽时请求已取消")
    try:
        yield
    finally:
        semaphore.release()


# ---------- 公共错误模式匹配（供三家驱动共用，避免重复正则） ----------

_AUTH_PATTERNS = re.compile(
    r"not logged in|please (?:log ?in|sign ?in|authenticate)|authentication required"
    r"|invalid[_ ]?api[_ ]?key|unauthorized|\b401\b|oauth.*expired|token.*expired"
    r"|login required|ineligibletiererror|credentials? (?:not found|missing|expired)",
    re.IGNORECASE,
)

_QUOTA_PATTERNS = re.compile(
    r"resource[_ ]?exhausted|hit your (?:usage |)limit|usage[_ ]?limit[_ ]?reached"
    r"|quota(?: has been)? (?:exceeded|reached)"
    r"|weekly limit|five[- ]?hour limit|out of (?:credits|quota|usage)"
    r"|insufficient[_ ]?(?:quota|balance)|plan limit|subscription limit|exhausted.*quota"
    r"|额度(已用尽|不足)|余额不足",
    re.IGNORECASE,
)

_TRANSIENT_PATTERNS = re.compile(
    r"\b(?:408|409|429|500|502|503|504|529)\b|overloaded|temporarily unavailable"
    r"|service unavailable|bad gateway|gateway timeout|rate[_ ]?limit"
    r"|connection (?:reset|refused|closed|aborted)|econnreset|etimedout|socket hang up|fetch failed",
    re.IGNORECASE,
)

_REFUSAL_PATTERNS = re.compile(
    r"stop_reason[\"']?\s*[:=]\s*[\"']?refusal|model refused|refused to (?:answer|respond|comply)",
    re.IGNORECASE,
)

_TRUNCATED_PATTERNS = re.compile(
    r"max[_ ]?(?:output[_ ]?)?tokens|output.*truncat|finish_reason[\"']?\s*[:=]\s*[\"']?length",
    re.IGNORECASE,
)

_CLI_FLAG_PATTERNS = re.compile(
    r"unknown (?:option|flag)|unrecognized (?:option|argument|flag)|invalid option|unexpected argument",
    re.IGNORECASE,
)

_RESET_HINT = re.compile(
    r"(?:resets?\s+(?:at|in)\s+[^\n.;,]{2,40}|try again (?:at|in|after)\s+[^\n.;,]{2,40})",
    re.IGNORECASE,
)


def short_detail(text: str, limit: int = 300) -> str:
    compact = " ".join((text or "").split())
    return compact if len(compact) <= limit else compact[:limit] + "……"


def extract_reset_hint(text: str) -> str:
    match = _RESET_HINT.search(text or "")
    return match.group(0).strip() if match else ""


def quota_error(
    profile: ModelProfile | HarnessChannel,
    detail: str,
    usage: Usage | None = None,
    reset_at: str = "",
) -> QuotaExhaustedError:
    """构造统一的订阅额度用尽异常；未配备用档案时提示如何配置 fallback。"""
    spec = get_harness_spec(profile.harness_kind)
    label = spec.display_name if spec else (profile.harness_kind or profile.name)
    reset = reset_at or extract_reset_hint(detail)
    reset_part = f"（重置时间：{reset}）" if reset else ""
    fallback_hint = ""
    if profile.fallback_profile is None:
        fallback_hint = '，可在档案里配置 options.fallback = "档案名" 回落到 API 档案'
    extra = f"：{short_detail(detail, 180)}" if detail else ""
    return QuotaExhaustedError(
        f"本机 {label} 订阅额度用尽{reset_part}{fallback_hint}{extra}",
        usage=usage,
        reset_at=reset,
    )


def classify_cli_error(
    profile: ModelProfile | HarnessChannel,
    detail: str,
    *,
    usage: Usage | None = None,
    returncode: int | None = None,
) -> Exception:
    """按错误文案将本机 CLI 失败归一化为现有异常体系（可重试的返回 HarnessTransientError）。"""
    spec = get_harness_spec(profile.harness_kind)
    label = spec.display_name if spec else (profile.harness_kind or profile.name)
    login = spec.login_hint if spec else "对应 CLI"
    snippet = short_detail(detail)

    if _AUTH_PATTERNS.search(detail):
        return LLMError(
            f"本机 {label} 未登录或登录已失效，请先在终端运行 `{login}` 完成登录后重试：{snippet}",
            usage,
        )
    if _QUOTA_PATTERNS.search(detail):
        return quota_error(profile, detail, usage=usage)
    if _REFUSAL_PATTERNS.search(detail):
        return RefusalError(f"模型档案「{profile.name}」拒绝了这次请求：{snippet}", usage, "refusal")
    if looks_content_blocked(detail):
        return ContentBlockedError(
            f"模型档案「{profile.name}」的这次输入被上游的内容审核拦下：{snippet}", usage
        )
    if _TRUNCATED_PATTERNS.search(detail):
        return truncated_error(profile, profile.max_output, usage)
    if _CLI_FLAG_PATTERNS.search(detail):
        explicit = str(profile.options.get("command") or "").strip()
        resolved = resolve_harness_command(profile.harness_kind, explicit) if profile.harness_kind else None
        version = probe_harness_version(resolved) if resolved is not None else ""
        ver_info = f"（当前版本：{version}）" if version else ""
        return LLMError(
            f"本机 {label} CLI 版本可能不兼容{ver_info}：参数被拒绝（{snippet}）。"
            "请升级本程序或检查 CLI 版本；若开启了只读工作区，可在设置页关闭该渠道的工作区"
            "（即 [harnesses.<名称>] 的 workspace_access = false），或改用 API 档案",
            usage,
        )
    if _TRANSIENT_PATTERNS.search(detail):
        return HarnessTransientError(f"{label} 暂时不可用：{snippet}")
    code_info = f"（退出码 {returncode}）" if returncode not in (None, 0) else ""
    generic = LLMError(f"本机 {label} 调用失败{code_info}：{snippet or '无错误输出'}", usage)
    generic.generic_cli_failure = True  # 没能归到具体类别（登录/额度/拒答/拦截/截断/参数/瞬时）
    return generic


def is_generic_cli_failure(exc: Exception) -> bool:
    """classify_cli_error 是否只给出了兜底的「调用失败」（调用方可据此再结合 stderr 归类一次）。"""
    return bool(getattr(exc, "generic_cli_failure", False))
