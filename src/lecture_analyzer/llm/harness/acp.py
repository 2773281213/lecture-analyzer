"""通用 ACP（Agent Client Protocol v1）驱动：单次短生命周期 stdio JSON-RPC 2.0 调用。

由 AcpSpec 参数化驱动，新增一家 ACP 工具 = 加一条规格，不复制客户端：
- startup_args：启动参数（如 agy 的 `acp --include-default-customizations=false --disable-telemetry --sandbox`，
  dsh 的 `--profile acp`，custom-acp 直接用渠道的 args）；
- model_setter：设模型方式——set_model_with_fallback（session/set_model，失败回退 set_config_option）、
  config_option（直接 set_config_option 单值）、config_option_group（set_config_option 传 JSON 分组值）；
- effort_config_id / effort_values：思考档位的 configOptions id 与可选值（agy=thought_level，dsh=reasoning_effort）；
- warning_error_filter：把 ⚠ 开头的 agent_message_chunk 判为失败的回调（agy 用，其余 ACP 只记录不当作答案）；
- resume_method / close_method / cancel_method / cleanup_command / models_command / lost_patterns。

工具安全（如实说明）：ACP 客户端严格拒绝所有 session/request_permission 与 elicitation/create 回调，
并在提示词中禁止调用工具；除 claude-code 的 --restricted 工具级沙箱外，其余渠道默认 workspace_access=false。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from ...proc import kill_tree
from ..base import (
    AudioPart,
    EmptyResponseError,
    ImagePart,
    InputTooLargeError,
    LLMError,
    ModelUnavailableError,
    RefusalError,
    TextPart,
    Usage,
    looks_content_blocked,
    schema_instruction,
)
from . import (
    _AUTH_PATTERNS,
    _QUOTA_PATTERNS,
    HarnessCancelled,
    HarnessRequest,
    HarnessResponse,
    HarnessToolCallError,
    classify_cli_error,
    is_generic_cli_failure,
    is_session_uuid,
    short_detail,
    truncated_error,
)
from .discovery import ResolvedCommand
from .guards import harness_guard, turn_reminder
from .process import popen_command, run_cli_process

_EFFORT_ORDER = ("low", "medium", "high", "xhigh")
_EFFORT_SUFFIX = re.compile(r"^(?P<base>.+)-(?P<effort>low|medium|high|xhigh)$")
_AUDIO_EXT = {
    "audio/mp3": ".mp3",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
    "audio/mp4": ".m4a",
    "audio/m4a": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/webm": ".webm",
}
# agy acp 会把执行器告警/提示包装成以 ⚠ 开头的 agent_message_chunk 下发。
# 收窄后只认执行器特有短语；裸的 error / code 404 / quota / exhausted 可能是正文里的提醒文字，不能据此判失败。
_EXECUTOR_ERROR_HINT = re.compile(
    r"resource[_ ]exhausted|quota\s+(?:has\s+been\s+)?(?:exceeded|reached)|insufficient[_ ]balance",
    re.IGNORECASE,
)
# 信息性执行器提示（如「精简上下文模式」「Model fallback」）：从正文移除并记 debug 日志，不判失败
_EXECUTOR_INFO_HINT = re.compile(
    r"精简上下文|model\s+fallback",
    re.IGNORECASE,
)

_CLEANUP_LOCK = threading.Lock()
_CLEANUP_TIMEOUT_S = 15.0


@dataclass(frozen=True)
class AcpChunk:
    """流式 agent_message_chunk 的原始分块与告警标记；保留分块边界，避免先拼接再用正则猜。"""

    text: str
    warning: bool = False


def _is_executor_error_warning(text: str) -> bool:
    return bool(
        _EXECUTOR_ERROR_HINT.search(text)
        or looks_content_blocked(text)
        or _AUTH_PATTERNS.search(text)
        or _QUOTA_PATTERNS.search(text)
    )


def _normalize_chunks(chunks: Any) -> list[tuple[str, bool]]:
    """把分块列表规整成 (文本, 是否 ⚠ 开头)；兼容旧的纯字符串返回值（按单块正文处理）。"""
    if isinstance(chunks, str):
        return [(chunks, False)]
    normalized: list[tuple[str, bool]] = []
    for chunk in chunks or ():
        if isinstance(chunk, AcpChunk):
            normalized.append((chunk.text, chunk.warning))
        elif isinstance(chunk, str):
            normalized.append((chunk, chunk.lstrip().startswith("⚠")))
        elif isinstance(chunk, (tuple, list)) and len(chunk) == 2:
            normalized.append((str(chunk[0]), bool(chunk[1])))
    return normalized


def _split_executor_warnings_detail(
    chunks: Any,
) -> tuple[str, list[str], list[str], bool]:
    """按原始分块边界区分执行器错误、信息性提示与正文。

    返回（正文, 错误列表, 信息提示列表, 最后一块是否为执行器错误）。
    候选只含开头连续的 ⚠ 块，以及前面正文为空或以换行结尾的最后一块；
    其余位置（如 JSON 字符串跨块出现的 ⚠）一律算正文。
    """
    items = _normalize_chunks(chunks)
    if not items:
        return "", [], [], False
    count = len(items)
    candidates: set[int] = set()
    index = 0
    while index < count and items[index][1]:
        candidates.add(index)
        index += 1
    last = count - 1
    if last not in candidates and items[last][1]:
        before = "".join(
            text for idx, (text, _warn) in enumerate(items[:last]) if idx not in candidates
        )
        if (
            not before.strip()
            or before.endswith("\n")
            or _EXECUTOR_INFO_HINT.search(items[last][0])
        ):
            candidates.add(last)

    body_parts: list[str] = []
    errors: list[str] = []
    infos: list[str] = []
    last_error = False
    for idx, (text, warn) in enumerate(items):
        if idx in candidates and warn:
            stripped = text.strip()
            if _is_executor_error_warning(text):
                errors.append(stripped)
                if idx == last:
                    last_error = True
                continue
            if _EXECUTOR_INFO_HINT.search(text):
                infos.append(stripped)
                continue
        body_parts.append(text)
    return "".join(body_parts), errors, infos, last_error


def split_executor_warnings(chunks: Any) -> tuple[str, list[str], list[str]]:
    """纯函数：把 ACP 原始分块分为（正文, 执行器错误, 信息性执行器提示）。"""
    body, errors, infos, _last_error = _split_executor_warnings_detail(chunks)
    return body, errors, infos


@dataclass(frozen=True)
class AcpSpec:
    """一条 ACP 工具的启动与协议规格。"""

    kind: str
    display_name: str
    startup_args: tuple[str, ...] = ()
    model_setter: str = "set_model_with_fallback"  # set_model_with_fallback | config_option | config_option_group
    model_config_id: str = "model"
    model_group: tuple[str, ...] = ()  # config_option_group 时模型值前面的分组前缀
    mode_config_id: str = "mode"
    default_mode: str = "default"
    set_mode_default: bool = True
    effort_config_id: str = "thought_level"  # 空表示该工具不支持思考档位
    effort_values: tuple[str, ...] = ("low", "medium", "high", "xhigh")
    max_effort: str = "max"
    warning_error_filter: Callable[[str], bool] | None = None
    warning_prefix: str = ""  # 只把以该前缀开头的 agent_message_chunk 剥进 warnings；空表示不剥
    resume_method: str = "session/resume"
    close_method: str = "session/close"
    cancel_method: str = "session/cancel"
    cleanup_command: tuple[str, ...] | None = None  # 如 agy 的 ("conversations", "clean", "--yes")
    models_command: tuple[str, ...] | None = None
    lost_patterns: tuple[str, ...] = (
        "not found", "does not exist", "no conversation", "session not found",
        "resume failed", "failed to resume", "invalid session", "method not found",
    )
    logger_name: str = ""
    login_hint: str = ""
    # H-12 / D13：工具调用拦截策略是渠道内置规格值，不做成 TOML 配置项。
    # cancel 路径保留；只有在 A-9 / A-12 / A-13 实测确认 tool_call 通知可靠且误触发可接受后，
    # 才可把对应渠道（如 agy）从 observe 切换为 cancel。实测前默认 observe，只记录并计数。
    tool_call_policy: Literal["cancel", "observe"] = "observe"
    max_prompt_bytes: int = 0  # 0 = 未知，不限制


# agy 的规格：⚠ 告警过滤、设模型方式（set_model 优先，set_config_option 回退）、恢复/清理方式都写在这里
AGY_SPEC = AcpSpec(
    kind="antigravity",
    display_name="Antigravity",
    startup_args=("acp", "--include-default-customizations=false", "--disable-telemetry", "--sandbox"),
    model_setter="set_model_with_fallback",
    model_config_id="model",
    effort_config_id="thought_level",
    effort_values=("low", "medium", "high", "xhigh"),
    warning_error_filter=_is_executor_error_warning,
    warning_prefix="⚠",
    resume_method="session/resume",
    close_method="session/close",
    cancel_method="session/cancel",
    cleanup_command=("conversations", "clean", "--yes"),
    models_command=("models",),
    logger_name="antigravity",
    login_hint="agy",
    # agy acp 对一条 session/prompt 只保留前约 191.5 KB（所有文本块合计，UTF-8 字节），
    # 其余静默丢弃且 stopReason 仍是 end_turn；这里留出余量。
    max_prompt_bytes=180_000,
    # 待实测 A-9 / A-12 / A-13：确认 tool_call 通知时机与频率、增量字段和权限拦截行为前，
    # agy 先 observe 止损（只记录并计数）；满足方案前置条件后再评估是否改回 cancel。
    tool_call_policy="observe",
)

# DeepSeek Harness：走 dsh --profile acp（不用 headless），设模型用 set_config_option 的分组值
DSH_SPEC = AcpSpec(
    kind="deepseek-harness",
    display_name="DeepSeek Harness",
    startup_args=("--profile", "acp"),
    model_setter="config_option_group",
    model_config_id="model",
    model_group=("deepseek-account",),
    effort_config_id="reasoning_effort",
    effort_values=("low", "medium", "high"),
    warning_error_filter=None,
    resume_method="session/resume",
    close_method="session/close",
    cancel_method="session/cancel",
    cleanup_command=None,
    models_command=None,
    logger_name="deepseek-harness",
    login_hint="dsh",
    tool_call_policy="observe",
)

# 自定义 ACP：兼容外部 ACP v1（企业/Key 版 gemini --acp、kimi acp、devin acp、kiro-cli 等），
# 启动参数由渠道的 args 给出；默认无工作区、客户端拒绝全部 session/request_permission
CUSTOM_ACP_SPEC = AcpSpec(
    kind="custom-acp",
    display_name="自定义 ACP",
    startup_args=(),
    model_setter="set_model_with_fallback",
    model_config_id="model",
    effort_config_id="",
    warning_error_filter=None,
    resume_method="session/resume",
    close_method="session/close",
    cancel_method="session/cancel",
    cleanup_command=None,
    models_command=None,
    logger_name="custom-acp",
    login_hint="",
    tool_call_policy="observe",
)

ACP_SPECS: dict[str, AcpSpec] = {spec.kind: spec for spec in (AGY_SPEC, DSH_SPEC, CUSTOM_ACP_SPEC)}


def get_acp_spec(kind: str) -> AcpSpec | None:
    return ACP_SPECS.get((kind or "").strip().lower())


def _logger_for(spec: AcpSpec) -> logging.Logger:
    name = spec.logger_name or "acp"
    return logging.getLogger(f"lecture_analyzer.llm.harness.{name}")


def parse_agy_models(output: str) -> list[str]:
    """解析 `agy models` 的制表符列表，归并 -low/-medium/-high/-xhigh 变体为基础型号 ID。"""
    grouped: dict[str, list[str]] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if "\t" not in line:
            continue
        model_id = line.split("\t", 1)[0].strip()
        if not model_id or " " in model_id:
            continue
        match = _EFFORT_SUFFIX.match(model_id)
        base = match.group("base") if match else model_id
        grouped.setdefault(base, []).append(model_id)

    names: list[str] = []
    for base, raw_ids in grouped.items():
        # 单一变体（例如某模型只有一个 -medium）保留原 ID；多档位模型归并为基础 ID，与 ACP configOptions 一致
        if len(raw_ids) == 1 and _EFFORT_SUFFIX.match(raw_ids[0]):
            names.append(raw_ids[0])
        else:
            names.append(base)
    return sorted(set(names))


def _cleanup_native(
    resolved: ResolvedCommand,
    spec: AcpSpec,
    session_id: str,
    env: Mapping[str, str],
) -> None:
    """串行清理 ACP 工具落盘的临时会话记录；失败只记 debug 日志，不影响主结果。"""
    if not spec.cleanup_command or not is_session_uuid(session_id):
        _LOG_ACP.debug("拒绝清理非 UUID 的 %s 会话 id：%r", spec.display_name, session_id)
        return
    with _CLEANUP_LOCK:
        try:
            with tempfile.TemporaryDirectory(prefix=f"lec-{spec.kind}-clean-") as tmp_dir:
                run_cli_process(
                    resolved,
                    [*spec.cleanup_command, session_id],
                    cwd=tmp_dir,
                    env=env,
                    timeout_s=_CLEANUP_TIMEOUT_S,
                )
        except Exception as exc:  # noqa: BLE001 —— 清理只是收尾，绝不让已成功的结果失败
            _LOG_ACP.debug("清理 %s 临时会话 %s 失败：%s", spec.display_name, session_id, exc)


_LOG_ACP = logging.getLogger(__name__)


class AcpDriver:
    """按 AcpSpec 参数化的通用 ACP 驱动；kind 由规格给出，供注册表与限流按渠道区分。"""

    def __init__(self, spec: AcpSpec) -> None:
        self.spec = spec
        self.kind = spec.kind
        self._logger = _logger_for(spec)

    def _startup_args(self, request: HarnessRequest) -> list[str]:
        if self.spec.kind == "custom-acp":
            raw = getattr(request.profile, "args", None)
            return list(raw or [])
        return list(self.spec.startup_args)

    def complete(
        self, resolved: ResolvedCommand, request: HarnessRequest, env: Mapping[str, str]
    ) -> HarnessResponse:
        profile = request.profile
        args = self._startup_args(request)
        session_ref: list[str] = []
        try:
            with tempfile.TemporaryDirectory(prefix=f"lec-{self.spec.kind}-") as tmp_dir:
                return _run_acp_turn(
                    resolved, args, tmp_dir, env, request, self.spec, self._logger, session_ref=session_ref
                )
        finally:
            # 只要拿到了 sessionId，无论成功还是拒答/配额/超时/协议错误都要清理临时会话
            if session_ref and profile.options.get("cleanup_conversation", True):
                _cleanup_native(resolved, self.spec, session_ref[0], env)

    def list_models(
        self,
        resolved: ResolvedCommand,
        timeout_s: float,
        env: Mapping[str, str],
        profile: Any = None,
    ) -> list[str]:
        if not self.spec.models_command:
            raise NotImplementedError(
                f"{self.spec.display_name} 暂不支持免推理查询可用型号，请直接填写完整型号名"
            )
        with tempfile.TemporaryDirectory(prefix=f"lec-{self.spec.kind}-models-") as tmp_dir:
            try:
                proc = run_cli_process(
                    resolved, list(self.spec.models_command), cwd=tmp_dir, env=env, timeout_s=timeout_s
                )
            except subprocess.TimeoutExpired as exc:
                raise LLMError(f"查询本机 {self.spec.display_name} 可用型号超时（{timeout_s:g} 秒）") from exc
        if proc.returncode != 0:
            raise LLMError(
                f"查询本机 {self.spec.display_name} 可用型号失败："
                f"{proc.stderr.strip() or proc.stdout.strip()[:200]}"
            )
        return parse_agy_models(proc.stdout)


def _split_model_and_effort(raw_model: str, available_models: set[str]) -> tuple[str, str | None]:
    model = raw_model.strip()
    if model in available_models:
        return model, None
    match = _EFFORT_SUFFIX.match(model)
    if match and (not available_models or match.group("base") in available_models):
        return match.group("base"), match.group("effort")
    return model, None


def _split_group_model_and_effort(
    raw_model: str, available_models: set[str], default_group: tuple[str, ...]
) -> tuple[tuple[str, ...], str, str | None]:
    """config_option_group 渠道（如 deepseek-harness）的型号解析。

    model 可写成「分组/型号」（例如 deepseek-official/deepseek-flash）；只写型号时用规格默认分组。
    档位后缀（-low/-high）只作用于型号部分。
    """
    text = (raw_model or "").strip()
    group: tuple[str, ...] = tuple(default_group or ())
    model_part = text
    if "/" in text:
        head, _, tail = text.partition("/")
        head = head.strip()
        if head:
            group = (head,)
        model_part = tail
    model, effort = _split_model_and_effort(model_part, available_models)
    return group, model, effort


def _clamp_effort(target: str, available: list[str], order: tuple[str, ...]) -> str | None:
    """将统一 effort（low/medium/high/xhigh/max）收敛到当前模型支持的最高档。"""
    mapped = order[-1] if target == "max" else target
    if not available:
        return mapped if mapped in order else None
    if mapped in available:
        return mapped
    if mapped not in order:
        return available[-1]
    target_rank = order.index(mapped)
    candidates = [opt for opt in order if opt in available and order.index(opt) <= target_rank]
    return candidates[-1] if candidates else available[0]


def _plain_model_value(value: Any) -> str:
    """把 configOptions 里的分组模型值（如 '[\"deepseek-account\",\"deepseek-flash\"]'）规整成纯型号名。"""
    text = "" if value is None else str(value).strip()
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except ValueError:
            return text
        if isinstance(parsed, list) and parsed:
            return str(parsed[-1]).strip()
    return text


def _flatten_option_items(items: Any) -> list[Any]:
    """展开 configOptions 的可选值：既支持平铺的 {value}，也支持 dsh 那样按 {group, options: [...]} 嵌套分组。"""
    values: list[Any] = []
    for item in items or ():
        if not isinstance(item, dict):
            continue
        if item.get("value") is not None:
            values.append(item["value"])
        elif isinstance(item.get("options"), list):
            values.extend(_flatten_option_items(item["options"]))
    return values


def _raw_option_values(config_options: list[dict[str, Any]], config_id: str) -> tuple[Any, list[Any]]:
    """取某个 configOption 的原始 currentValue 与（展开后的）原始可选值，不做任何规整。"""
    for opt in config_options:
        if opt.get("id") == config_id:
            return opt.get("currentValue"), _flatten_option_items(opt.get("options"))
    return None, []


def _option_values(config_options: list[dict[str, Any]], config_id: str) -> tuple[str | None, list[str]]:
    current_raw, raw_values = _raw_option_values(config_options, config_id)
    current = _plain_model_value(current_raw)
    values = [_plain_model_value(value) for value in raw_values]
    return (current or None), [value for value in values if value]


def _group_option_value(config_options: list[dict[str, Any]], config_id: str, wanted: list[str]) -> str:
    """分组型号要发送的值：优先原样使用服务端给出的可选值字符串（避免空格等格式差异被判为未知选项），
    找不到时退回紧凑 JSON（dsh 的格式是 ["分组","型号"]，逗号后没有空格）。"""
    _, raw_values = _raw_option_values(config_options, config_id)
    for value in raw_values:
        if _group_value_list(value) == wanted:
            return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(wanted, ensure_ascii=False, separators=(",", ":"))


def _group_value_list(value: Any) -> list[str] | None:
    """把 configOptions 的 currentValue 还原成分组列表；无法识别分组时返回 None。"""
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value]
    text = "" if value is None else str(value).strip()
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except ValueError:
            return None
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed]
    return None


def _plan_model_switch(
    spec: AcpSpec, raw_model: str, config_options: list[dict[str, Any]]
) -> tuple[str, tuple[str, ...] | None, str | None, bool]:
    """决定会话要不要切换型号：返回（目标型号, 分组前缀, 档位后缀, 是否需要切换）。

    单次驱动与常驻会话共用。分组型渠道（如 deepseek-harness）按「分组 + 型号」整体比较：
    只换分组、型号名相同时也要切换；当前值无法识别为分组时一律切换，宁可多发一次 RPC。
    """
    current_model, available_models = _option_values(config_options, spec.model_config_id)
    if spec.model_setter != "config_option_group":
        target, effort = _split_model_and_effort(raw_model, set(available_models))
        return target, None, effort, bool(target) and target != current_model
    group, target, effort = _split_group_model_and_effort(raw_model, set(available_models), spec.model_group)
    current_raw = next(
        (opt.get("currentValue") for opt in config_options if opt.get("id") == spec.model_config_id), None
    )
    current_group = _group_value_list(current_raw)
    needs_switch = bool(target) and current_group != [*group, target]
    return target, group, effort, needs_switch


def _unknown_model_message(
    exc: LLMError,
    requested_model: str,
    config_options: list[dict[str, Any]] | None,
    spec: AcpSpec,
) -> ModelUnavailableError:
    """把 ACP 的 Unknown model ID 转成用户可处理的型号不可用错误。"""
    _, available = _option_values(config_options or [], spec.model_config_id)
    choices = f"当前可选型号：{'、'.join(available)}。" if available else ""
    return ModelUnavailableError(
        f"请求的型号「{requested_model}」已不可用（{exc}）。{choices}请到设置页换一个型号"
    )


def _is_unknown_model(exc: BaseException) -> bool:
    return "unknown model id" in str(exc).lower()


def _set_session_model(
    client: _AcpClient,
    profile: Any,
    session_id: str,
    target_model: str,
    spec: AcpSpec,
    *,
    model_group: tuple[str, ...] | None = None,
    config_options: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """按规格设置会话模型；返回服务端回传的最新 configOptions（没有则返回空列表）。"""
    requested_model = str(getattr(profile, "model", "") or target_model)
    if spec.model_setter == "config_option_group":
        prefix = list(model_group or spec.model_group)
        value: Any = _group_option_value(config_options or [], spec.model_config_id, [*prefix, target_model])
        try:
            resp, _ = client.call(
                "session/set_config_option",
                {"sessionId": session_id, "configId": spec.model_config_id, "value": value},
            )
            _check_rpc_error(resp, profile, client.stderr_text)
        except LLMError as exc:
            if _is_unknown_model(exc):
                raise _unknown_model_message(exc, requested_model, config_options, spec) from exc
            raise
        updated = (resp.get("result") or {}).get("configOptions")
        return updated if isinstance(updated, list) else []
    if spec.model_setter == "config_option":
        try:
            resp, _ = client.call(
                "session/set_config_option",
                {"sessionId": session_id, "configId": spec.model_config_id, "value": target_model},
            )
            _check_rpc_error(resp, profile, client.stderr_text)
        except LLMError as exc:
            if _is_unknown_model(exc):
                raise _unknown_model_message(exc, requested_model, config_options, spec) from exc
            raise
        updated = (resp.get("result") or {}).get("configOptions")
        return updated if isinstance(updated, list) else []
    # set_model_with_fallback：session/set_model 优先，旧版不支持时回退 set_config_option
    try:
        resp, _ = client.call("session/set_model", {"sessionId": session_id, "modelId": target_model})
        _check_rpc_error(resp, profile, client.stderr_text)
        updated = (resp.get("result") or {}).get("configOptions")
        if isinstance(updated, list):
            return updated
        return []
    except LLMError as exc:
        set_model_error = exc
    try:
        resp, _ = client.call(
            "session/set_config_option",
            {"sessionId": session_id, "configId": spec.model_config_id, "value": target_model},
        )
        _check_rpc_error(resp, profile, client.stderr_text)
    except LLMError as exc:
        # 两次都失败：只要有一次明确说型号不存在，就按型号不可用报，不让另一次的笼统报错盖住原因
        for error in (set_model_error, exc):
            if _is_unknown_model(error):
                raise _unknown_model_message(error, requested_model, config_options, spec) from exc
        raise
    updated = (resp.get("result") or {}).get("configOptions")
    return updated if isinstance(updated, list) else []


def _check_prompt_size(spec: AcpSpec, blocks: Any) -> None:
    """在写管道前拦住超过 ACP 单条消息上限的文本（只统计 text 块，按 UTF-8 字节）。"""
    limit = spec.max_prompt_bytes
    if not limit:
        return
    actual = sum(
        len(str(block.get("text") or "").encode("utf-8"))
        for block in (blocks or ())
        if isinstance(block, Mapping) and block.get("type") == "text"
    )
    if actual > limit:
        raise InputTooLargeError(
            f"单条消息过大：实际约 {actual / 1024:.1f} KB，上限 {limit / 1024:.1f} KB；"
            "请减少资料或换用没有这个限制的模型"
        )


def _audio_ext(mime_type: str) -> str:
    mime = mime_type.split(";", 1)[0].strip().lower()
    return _AUDIO_EXT.get(mime, ".mp3")


def _has_audio(parts: Any) -> bool:
    return any(isinstance(part, AudioPart) for part in parts)


@dataclass(frozen=True)
class ToolCallGuard:
    """H-12 单轮工具白名单：按本轮运行模式与目录给出允许读取的范围。

    注意：这不是文件访问的安全边界。tool_call 通知可能晚于工具执行，拦截只能在收到通知后止损；
    真正的硬前提是 workspace_access 默认关闭、空临时目录 cwd 与 guard 文本。
    """

    mode: str  # none / audio / workspace
    roots: tuple[Path, ...] = ()
    cwd: Path | None = None


def _build_tool_guard(
    request: HarnessRequest,
    *,
    audio_dir: Path | None = None,
    has_workspace: bool = False,
    workspace_dir: Path | None = None,
    cwd: Path | None = None,
) -> ToolCallGuard:
    """按本轮实际模式构造工具白名单：音频只放行音频临时目录读取，工作区只放行工作区读取/搜索。"""
    if _has_audio(request.parts):
        return ToolCallGuard("audio", (Path(audio_dir),) if audio_dir is not None else (), cwd)
    if has_workspace:
        root = Path(workspace_dir) if workspace_dir is not None else cwd
        return ToolCallGuard("workspace", (root,) if root is not None else (), cwd or root)
    return ToolCallGuard("none", (), cwd)


def _raw_tool_paths(update: Mapping[str, Any]) -> list[str]:
    """读取 locations[].path；取不到时再找 rawInput 里的路径参数。"""
    paths: list[str] = []

    def append(value: Any) -> None:
        if isinstance(value, str):
            text = value.strip()
            if text:
                paths.append(text)
        elif isinstance(value, (list, tuple)):
            for item in value:
                append(item)

    locations = update.get("locations")
    if isinstance(locations, (list, tuple)):
        for location in locations:
            if isinstance(location, Mapping):
                path = location.get("path")
                if isinstance(path, str) and path.strip():
                    append(path)
            elif isinstance(location, str):
                append(location)
    if paths:
        return paths

    raw_input = update.get("rawInput")
    if isinstance(raw_input, str):
        try:
            parsed = json.loads(raw_input)
        except ValueError:
            parsed = None
        if isinstance(parsed, Mapping):
            raw_input = parsed
    if isinstance(raw_input, Mapping):
        for key in (
            "path", "paths", "file_path", "filePath", "file", "files",
            "target_file", "targetFile", "directory", "dir",
        ):
            if key in raw_input:
                append(raw_input.get(key))
    return paths


def _resolve_tool_path(raw: str, guard: ToolCallGuard) -> Path | None:
    text = (raw or "").strip()
    if not text or "\x00" in text:
        return None
    try:
        if text.lower().startswith("file://"):
            parsed = urlsplit(text)
            raw_path = unquote(parsed.path)
            if os.name == "nt" and raw_path.startswith("/") and len(raw_path) > 2 and raw_path[2] == ":":
                raw_path = raw_path[1:]
            candidate = Path(raw_path)
        else:
            candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            base = guard.cwd or Path.cwd()
            candidate = base / candidate
        return candidate.resolve(strict=False)
    except (OSError, ValueError, RuntimeError):
        return None


def _under_any_root(path: Path, roots: tuple[Path, ...]) -> bool:
    for root in roots:
        try:
            resolved_root = root.resolve(strict=False)
        except (OSError, ValueError, RuntimeError):
            continue
        try:
            if path == resolved_root or path.is_relative_to(resolved_root):
                return True
        except ValueError:
            continue
    return False


def _merge_tool_call_update(
    states: dict[str, dict[str, Any]], update: Mapping[str, Any]
) -> tuple[dict[str, Any], str]:
    """按 toolCallId 合并 tool_call / tool_call_update 增量，返回（合并后的调用信息, 调用 id）。

    后续通知常只带 status="completed" 等增量字段；缺少的 kind / title / locations / rawInput
    必须沿用同一 toolCallId 的初始通知，不能让合法的 think/read 调用被误判。
    """
    call_id = str(update.get("toolCallId") or "").strip()
    if not call_id:
        return dict(update), ""
    merged = dict(states.get(call_id, {}))
    for key, value in update.items():
        if value is None:
            continue
        if key in ("locations", "rawInput") and value in ("", [], {}):
            continue  # 空增量不覆盖已有路径信息
        merged[key] = value
    states[call_id] = merged
    return merged, call_id


def _tool_call_allowed(
    update: Mapping[str, Any], guard: ToolCallGuard
) -> tuple[bool, str]:
    """判定一条 tool_call / tool_call_update 是否在 H-12 白名单内；返回（是否放行，工具标题）。"""
    title = str(update.get("title") or update.get("kind") or "未知工具")
    kind = str(update.get("kind") or "").strip().lower()
    if kind == "think":
        return True, title
    if guard.mode == "none":
        return False, title
    paths = _raw_tool_paths(update)
    if not paths:
        # 路径无法确定的调用（含 search 类）一律拒绝，不按 cwd 推断
        return False, title
    if guard.mode == "audio":
        allowed_kinds = {"read"}
    elif guard.mode == "workspace":
        allowed_kinds = {"read", "search"}
    else:
        return False, title
    if kind not in allowed_kinds:
        return False, title
    for raw in paths:
        resolved = _resolve_tool_path(raw, guard)
        if resolved is None or not _under_any_root(resolved, guard.roots):
            return False, title
    return True, title


def _build_prompt_blocks(
    request: HarnessRequest, *, audio_dir: Path | None = None, has_workspace: bool = False,
    full_prefix: bool = True,
) -> list[dict[str, Any]]:
    has_audio = _has_audio(request.parts)
    if has_audio and audio_dir is None:
        raise LLMError("ACP 驱动缺少音频临时目录")
    # 三种互斥模式按本轮实际情况三选一；带音频且挂载工作区时按 audio 处理
    mode = "audio" if has_audio else ("workspace" if has_workspace else "none")
    if full_prefix:
        # 完整前缀只在会话初始化（未 ready）或新建原生会话后发一次，统一称「会话初始化规则块」：
        # 课程 system + guard + schema 说明；ACP 的 structured 生效值恒为 prompt。
        prefix_parts: list[str] = []
        if request.system and request.system.strip():
            prefix_parts.append(f"<system_instructions>\n{request.system.strip()}\n</system_instructions>")
        prefix_parts.append(harness_guard(mode))
        if request.schema is not None:
            prefix_parts.append(schema_instruction(request.schema))
        first_text = "\n\n".join(prefix_parts)
    else:
        # 已就绪会话：只发一行规则提醒，避免长会话里重复几十份规则（同时防压缩后规则丢失）
        first_text = turn_reminder(mode, request.schema)

    blocks: list[dict[str, Any]] = [{"type": "text", "text": first_text}]
    audio_index = 0
    for part in request.parts:
        if isinstance(part, TextPart):
            blocks.append({"type": "text", "text": part.text})
        elif isinstance(part, ImagePart):
            blocks.append({
                "type": "image",
                "mimeType": part.mime_type,
                "data": base64.standard_b64encode(part.data).decode("ascii"),
            })
        elif isinstance(part, AudioPart):
            assert audio_dir is not None
            audio_index += 1
            audio_path = audio_dir / f"audio_{audio_index}{_audio_ext(part.mime_type)}"
            audio_path.write_bytes(part.data)
            blocks.append({
                "type": "text",
                "text": f"[音频附件 {audio_index}（{part.mime_type}）：{audio_path}]",
            })
        else:
            raise LLMError(f"ACP 驱动不支持 {type(part).__name__}")
    return blocks


@contextmanager
def _prepare_prompt_blocks(
    request: HarnessRequest, *, parent_dir: str | Path | None = None, has_workspace: bool = False,
    full_prefix: bool = True, guard_ref: list[ToolCallGuard] | None = None,
    workspace_dir: Path | None = None, cwd: Path | None = None,
) -> Iterator[list[dict[str, Any]]]:
    """构建 ACP prompt 块；含音频时把音频落盘到本轮临时目录供工具 read_file 读取，结束后清理。

    full_prefix=False 只在已就绪的持久会话里用（H-5）：首块只放一行提醒。
    guard_ref 若传入，会在临时目录建立后写入本轮 H-12 工具白名单（音频目录随上下文销毁）。
    """
    if not _has_audio(request.parts):
        if guard_ref is not None:
            guard_ref[:] = [_build_tool_guard(
                request, has_workspace=has_workspace, workspace_dir=workspace_dir, cwd=cwd,
            )]
        yield _build_prompt_blocks(request, has_workspace=has_workspace, full_prefix=full_prefix)
        return
    base = str(parent_dir) if parent_dir is not None else None
    with tempfile.TemporaryDirectory(prefix="lec-acp-audio-", dir=base) as audio_tmp:
        if guard_ref is not None:
            guard_ref[:] = [_build_tool_guard(
                request, audio_dir=Path(audio_tmp), has_workspace=has_workspace,
                workspace_dir=workspace_dir, cwd=cwd,
            )]
        yield _build_prompt_blocks(
            request, audio_dir=Path(audio_tmp), has_workspace=has_workspace, full_prefix=full_prefix
        )


def _parse_acp_usage(raw: Any) -> Usage:
    if not isinstance(raw, dict):
        return Usage()
    base_in = int(raw.get("inputTokens") or 0)
    cached_read = int(raw.get("cachedReadTokens") or 0)
    cached_write = int(raw.get("cachedWriteTokens") or 0)
    # 各 ACP 工具的 outputTokens 已包含 thoughtTokens
    out = int(raw.get("outputTokens") or 0)
    return Usage(input_tokens=base_in + cached_read + cached_write, output_tokens=out, cache_read_tokens=cached_read)


_ACP_SEND_WATCHDOG_POLL_S = 0.05
_ACP_SEND_WATCHDOG_JOIN_S = 2.0


class _AcpSendWatchdog:
    """仅用于 ACP 阻塞写入：取消或截止时间到达时结束进程树，不因直接子进程先退出而停表。"""

    def __init__(
        self, proc: subprocess.Popen[bytes], *, deadline: float | None,
        cancel: threading.Event | None, poll_s: float = _ACP_SEND_WATCHDOG_POLL_S,
    ) -> None:
        self.proc = proc
        self.deadline = deadline
        self.cancel = cancel
        self.reason: str | None = None
        self._poll_s = max(float(poll_s), 0.01)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> "_AcpSendWatchdog":
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._run, name="lec-acp-send-watchdog", daemon=True
            )
            self._thread.start()
        return self

    def stop(self) -> str | None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=_ACP_SEND_WATCHDOG_JOIN_S)
        return self.reason

    def _run(self) -> None:
        while True:
            # 不用 proc.poll() 提前结束：后代可能继承管道并在直接子进程退出后仍阻塞写入。
            if self.cancel is not None and self.cancel.is_set():
                self.reason = "cancelled"
                self._kill()
                return
            if self.deadline is not None and time.monotonic() >= self.deadline:
                self.reason = "timeout"
                self._kill()
                return
            if self._stop.wait(self._poll_s):
                return

    def _kill(self) -> None:
        try:
            kill_tree(self.proc)
        except Exception:  # noqa: BLE001 —— 写入路径仍有上层进程清理兜底
            _LOG_ACP.debug("ACP 写入 watchdog 终止进程树失败", exc_info=True)


class _AcpClient:
    """面向单次请求的极简 ACP JSON-RPC 2.0 同步客户端（Windows 管道安全超时）。"""

    def __init__(
        self, proc: subprocess.Popen[bytes], *, timeout_s: float, idle_s: float, label: str,
        warning_prefix: str = "", tool_call_policy: str = "observe",
        cancel_method: str = "session/cancel",
        cancel_event: threading.Event | None = None,
        cancel_grace_s: float = 5.0,
    ) -> None:
        self.proc = proc
        self.timeout_s = timeout_s
        self.idle_s = idle_s
        self.label = label
        self.warning_prefix = warning_prefix
        self.tool_call_policy = tool_call_policy
        self.cancel_method = cancel_method
        self.default_cancel_event = cancel_event
        self.cancel_grace_s = max(float(cancel_grace_s), 0.0)
        self.tool_call_violations = 0
        self._next_id = 0
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._stderr_chunks: list[str] = []
        self._stderr_len = 0
        # 取消线程会并发调用 send()（session/cancel），与 call() 的写入串行化，避免两条 JSON 行互相穿插
        self._send_lock = threading.Lock()

        self._stdout_thread = threading.Thread(target=self._pump_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._pump_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _pump_stdout(self) -> None:
        assert self.proc.stdout is not None
        try:
            for raw in self.proc.stdout:
                self._lines.put(raw.decode("utf-8", errors="replace"))
        finally:
            self._lines.put(None)

    def _pump_stderr(self) -> None:
        assert self.proc.stderr is not None
        for raw in self.proc.stderr:
            text = raw.decode("utf-8", errors="replace")
            if self._stderr_len < 16_000:
                self._stderr_chunks.append(text)
                self._stderr_len += len(text)

    @property
    def stderr_text(self) -> str:
        return "".join(self._stderr_chunks).strip()

    def send(
        self, payload: dict[str, Any], *, deadline: float | None = None,
        cancel: threading.Event | None = None, check_cancel: bool = False,
    ) -> None:
        assert self.proc.stdin is not None
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")

        def write() -> None:
            with self._send_lock:
                # 取消检查必须在持有发送锁之后、真正写管道之前；window B 在这里关闭。
                if check_cancel and cancel is not None and cancel.is_set():
                    raise HarnessCancelled(f"{self.label} ACP 调用在发送前请求已取消")
                try:
                    self.proc.stdin.write(data)
                    self.proc.stdin.flush()
                except OSError as exc:
                    raise LLMError(
                        f"本机 {self.label} ACP 管道写入失败：{exc}（{self.stderr_text[:200]}）"
                    ) from exc

        if deadline is None and cancel is None:
            write()
            return
        watchdog = _AcpSendWatchdog(self.proc, deadline=deadline, cancel=cancel).start()
        try:
            try:
                write()
            except BaseException:
                reason = watchdog.stop()
                if reason == "cancelled":
                    raise HarnessCancelled(f"{self.label} ACP 写入请求时已取消") from None
                if reason == "timeout":
                    raise TimeoutError(f"{self.label} ACP 写入请求超时") from None
                raise
            reason = watchdog.stop()
            if reason == "cancelled":
                raise HarnessCancelled(f"{self.label} ACP 写入请求时已取消")
            if reason == "timeout":
                raise TimeoutError(f"{self.label} ACP 写入请求超时")
        finally:
            # 写入期间由 watchdog 兜底；这里再确保监控线程不会遗留。
            watchdog.stop()

    def call(
        self,
        method: str,
        params: dict[str, Any],
        *,
        collect_text: bool = False,
        timeout_s: float | None = None,
        cancel_event: threading.Event | None = None,
        cancel_grace_s: float | None = None,
        tool_guard: ToolCallGuard | None = None,
    ) -> tuple[dict[str, Any], list[AcpChunk]]:
        # 调用方未显式给取消事件时，沿用客户端构造时登记的默认事件（无状态 Broker 调用用）。
        if cancel_event is None:
            cancel_event = getattr(self, "default_cancel_event", None)
        if cancel_grace_s is None:
            cancel_grace_s = float(getattr(self, "cancel_grace_s", 5.0))
        if cancel_event is not None and cancel_event.is_set():
            raise HarnessCancelled(f"{self.label} ACP 调用 {method} 前请求已取消")
        # 每次调用独立计时，常驻会话可复用同一个客户端连续多轮；发送大段输入也受同一截止时间/取消监控。
        deadline = time.monotonic() + (timeout_s if timeout_s is not None else self.timeout_s)
        self._next_id += 1
        req_id = self._next_id
        self.send(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
            deadline=deadline, cancel=cancel_event, check_cancel=True,
        )
        cancel_at: float | None = None
        last_data = time.monotonic()
        chunks: list[AcpChunk] = []
        tool_call_states: dict[str, dict[str, Any]] = {}
        tool_call_reported: set[str] = set()
        while True:
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                raise TimeoutError(f"{self.label} ACP 调用 {method} 超时")
            # 取消兜底：普通 ACP 发 session/cancel 后最多等 cancel_grace_s；无状态路径宽限为 0，立即中止。
            if cancel_event is not None and cancel_event.is_set():
                if cancel_at is None:
                    cancel_at = now
                if cancel_grace_s <= 0 or now - cancel_at >= cancel_grace_s:
                    raise HarnessCancelled(
                        f"{self.label} ACP 调用 {method} 在 {cancel_grace_s:g} 秒内未响应取消"
                    )
                grace_left = max(cancel_grace_s - (now - cancel_at), 0.0)
                wait_s = min(remaining, 1.0, grace_left)
            elif cancel_event is not None:
                # 常驻会话：短轮询以便及时响应取消；空闲判定由 last_data 维护，仍遵守 idle_s。
                idle_left = max(self.idle_s - (now - last_data), 0.0)
                wait_s = min(remaining, idle_left, 1.0)
            else:
                idle_left = max(self.idle_s - (now - last_data), 0.0)
                wait_s = min(remaining, idle_left)
            try:
                line = self._lines.get(timeout=wait_s)
            except queue.Empty:
                if cancel_event is not None:
                    if cancel_event.is_set():
                        continue  # 回到循环头部重新计算取消宽限，不按空闲超时误报
                    if time.monotonic() - last_data >= self.idle_s:
                        raise TimeoutError(f"{self.label} ACP 等待 {method} 响应超时") from None
                    continue
                raise TimeoutError(f"{self.label} ACP 等待 {method} 响应超时") from None
            last_data = time.monotonic()
            if line is None:
                raise RuntimeError(f"{self.label} ACP 进程意外退出：{self.stderr_text[:300]}")
            stripped = line.strip()
            if not stripped or not stripped.startswith("{"):
                continue
            try:
                msg = json.loads(stripped)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue

            if msg.get("id") == req_id and ("result" in msg or "error" in msg):
                return msg, chunks

            msg_method = msg.get("method")
            if msg_method == "session/update":
                msg_params = msg.get("params") or {}
                update = msg_params.get("update") or {}
                if (
                    tool_guard is not None
                    and isinstance(update, Mapping)
                    and update.get("sessionUpdate") in ("tool_call", "tool_call_update")
                ):
                    merged_update, call_id = _merge_tool_call_update(tool_call_states, update)
                    allowed, title = _tool_call_allowed(merged_update, tool_guard)
                    if not allowed:
                        if self.tool_call_policy == "cancel":
                            session_id = str(msg_params.get("sessionId") or params.get("sessionId") or "")
                            if session_id:
                                try:
                                    # H-11：session/cancel 是通知，不带 id
                                    self.send({
                                        "jsonrpc": "2.0",
                                        "method": self.cancel_method,
                                        "params": {"sessionId": session_id},
                                    })
                                except Exception:  # noqa: BLE001 —— 管道已断时仍抛出工具错误
                                    _LOG_ACP.debug("发送 session/cancel 失败", exc_info=True)
                            raise HarnessToolCallError(
                                f"{self.label} 在纯分析模式下尝试调用工具「{title}」，已中止本轮。"
                                "可以重试一次；反复出现请改用其他渠道。"
                            )
                        if not call_id or call_id not in tool_call_reported:
                            if call_id:
                                tool_call_reported.add(call_id)
                            self.tool_call_violations += 1
                            _LOG_ACP.warning(
                                "%s ACP 非预期工具调用（策略 observe，仅记录并计数）：%s",
                                self.label, title,
                            )
                if collect_text and update.get("sessionUpdate") == "agent_message_chunk":
                    content = update.get("content") or {}
                    chunk_text = content.get("text")
                    if content.get("type") == "text" and isinstance(chunk_text, str):
                        warning = bool(
                            self.warning_prefix
                            and chunk_text.lstrip().startswith(self.warning_prefix)
                        )
                        chunks.append(AcpChunk(chunk_text, warning))
            elif "id" in msg and isinstance(msg_method, str):
                # 严格拒绝所有权限申请与交互提问，防止代理修改文件、执行命令或挂起等待用户输入
                if "elicitation" in msg_method:
                    self.send({"jsonrpc": "2.0", "id": msg["id"], "result": {"action": "cancel"}})
                else:
                    self.send({"jsonrpc": "2.0", "id": msg["id"], "result": {"outcome": {"outcome": "cancelled"}}})


def _run_acp_turn(
    resolved: ResolvedCommand,
    args: list[str],
    cwd: str,
    env: Mapping[str, str],
    request: HarnessRequest,
    spec: AcpSpec,
    logger: logging.Logger,
    *,
    session_ref: list[str] | None = None,
) -> HarnessResponse:
    profile = request.profile
    if request.cancel is not None and request.cancel.is_set():
        raise HarnessCancelled("本机 ACP 请求在启动子进程前已取消")
    proc = popen_command(
        resolved,
        args,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    client = _AcpClient(
        proc, timeout_s=profile.timeout_s, idle_s=profile.stream_idle_s, label=spec.display_name,
        warning_prefix=spec.warning_prefix, tool_call_policy=spec.tool_call_policy,
        cancel_method=spec.cancel_method, cancel_event=request.cancel,
        cancel_grace_s=0.0,  # 无状态 ACP 不发 session/cancel：取消置位后立即抛错，由 finally 杀进程
    )
    session_id: str | None = None
    try:
        init_resp, _ = client.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        _check_rpc_error(init_resp, profile, client.stderr_text)

        new_resp, _ = client.call("session/new", {"cwd": cwd, "mcpServers": []})
        _check_rpc_error(new_resp, profile, client.stderr_text)
        new_result = new_resp.get("result") or {}
        session_id = str(new_result.get("sessionId") or "")
        if not session_id:
            raise LLMError(f"本机 {spec.display_name} ACP 未返回 sessionId")
        if session_ref is not None:
            session_ref.append(session_id)

        config_options: list[dict[str, Any]] = list(new_result.get("configOptions") or [])

        # 确保使用最严格的 default 权限模式（避免 accept-edits / auto 静默放行，也避免 plan 引导输出规划格式）
        if spec.set_mode_default:
            current_mode, available_modes = _option_values(config_options, spec.mode_config_id)
            if current_mode and current_mode != spec.default_mode and spec.default_mode in available_modes:
                mode_resp, _ = client.call(
                    "session/set_mode", {"sessionId": session_id, "modeId": spec.default_mode}
                )
                _check_rpc_error(mode_resp, profile, client.stderr_text)

        target_model, model_group, suffix_effort, needs_switch = _plan_model_switch(
            spec, profile.model, config_options
        )
        if needs_switch:
            config_options = (
                _set_session_model(
                    client, profile, session_id, target_model, spec,
                    model_group=model_group, config_options=config_options,
                )
                or config_options
            )

        desired_effort = request.effort if profile.supports_effort else None
        if desired_effort is None:
            desired_effort = suffix_effort  # type: ignore[assignment]
        if desired_effort is None and _has_audio(request.parts) and profile.supports_effort:
            desired_effort = "low"  # 音频转写/探测默认用低推理强度，避免消耗多余思考 token
        if desired_effort and spec.effort_config_id:
            current_thought, available_thoughts = _option_values(config_options, spec.effort_config_id)
            clamped = _clamp_effort(desired_effort, available_thoughts, spec.effort_values)
            if clamped and clamped != current_thought:
                thought_resp, _ = client.call(
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": spec.effort_config_id, "value": clamped},
                )
                _check_rpc_error(thought_resp, profile, client.stderr_text)

        # 无状态 ACP 的 cwd 永远是空临时目录：即使档案勾了 workspace_access 也不注入工作区规则
        guard_ref: list[ToolCallGuard] = []
        with _prepare_prompt_blocks(
            request, parent_dir=cwd, has_workspace=False, guard_ref=guard_ref, cwd=Path(cwd),
        ) as prompt_blocks:
            _check_prompt_size(spec, prompt_blocks)
            prompt_resp, raw_chunks = client.call(
                "session/prompt",
                {"sessionId": session_id, "prompt": prompt_blocks},
                collect_text=True,
                tool_guard=guard_ref[0] if guard_ref else None,
            )
        _check_rpc_error(prompt_resp, profile, client.stderr_text)

        result = prompt_resp.get("result") or {}
        usage = _parse_acp_usage(result.get("usage"))
        stop_reason = str(result.get("stopReason") or "")
        text, error_warnings, info_warnings, last_error = _split_executor_warnings_detail(
            raw_chunks
        )
        for warning in info_warnings:
            logger.debug("%s ACP 执行器提示：%s", spec.display_name, short_detail(warning))
        if error_warnings and (not text.strip() or last_error):
            raise classify_cli_error(profile, "\n".join(error_warnings), usage=usage)
        for warning in error_warnings:
            logger.warning(
                "%s ACP 执行器错误提示（正文有效，未判失败）：%s",
                spec.display_name,
                short_detail(warning),
            )

        if stop_reason == "refusal":
            raise RefusalError(f"模型档案「{profile.name}」拒绝了这次请求", usage, "refusal")
        if stop_reason in ("max_tokens", "length"):
            raise truncated_error(profile, request.max_tokens, usage)
        if stop_reason == "cancelled":
            raise LLMError(f"模型档案「{profile.name}」的请求被取消", usage)
        if not text.strip():
            raise EmptyResponseError(f"模型档案「{profile.name}」没有返回可用内容", usage)

        # 礼貌关闭会话并等待进程自行退出
        try:
            client.send({
                "jsonrpc": "2.0", "id": 9999, "method": spec.close_method,
                "params": {"sessionId": session_id},
            })
            if proc.stdin is not None:
                proc.stdin.close()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001 —— 下面 finally 会兜底强杀进程树
            pass
        return HarnessResponse(text=text, usage=usage)
    except TimeoutError as exc:
        raise LLMError(
            f"本机 {spec.display_name} 请求超时（上限 {profile.timeout_s:g} 秒），已终止子进程"
        ) from exc
    except RuntimeError as exc:
        if isinstance(exc, LLMError):
            raise
        raise classify_cli_error(profile, f"{exc} {client.stderr_text}", returncode=proc.poll()) from exc
    finally:
        kill_tree(proc)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def _check_rpc_error(resp: dict[str, Any], profile: Any, stderr_text: str) -> None:
    err = resp.get("error")
    if not err:
        return
    code = None
    if isinstance(err, dict):
        message = str(err.get("message") or err)
        data = err.get("data")
        detail = f"{message} {data}".strip() if data else message
        code = err.get("code")
    else:
        detail = str(err)
    # RPC 自身的报错优先：先只按它归类（如 dsh 的「Insufficient Balance」必须归为额度用尽才能触发回落），
    # 归不到具体类别时才结合 stderr 再归类一次（保留 agy 从 stderr 识别未登录的既有行为）。
    # 方法不存在（-32601）/参数错误（-32602）是请求本身的问题，不看 stderr：避免与本次请求无关的噪音
    # （例如 dsh 拉取其他账户型号列表的 HTTP 401）把它误判成「未登录」。
    primary = classify_cli_error(profile, detail)
    if not stderr_text or code in (-32601, -32602) or not is_generic_cli_failure(primary):
        raise primary
    raise classify_cli_error(profile, f"{detail} | {stderr_text}")
