"""本机 Harness 直连适配器：复用本机已登录的 CLI（Claude Code / Antigravity / Codex）。

Broker 可达时（环境变量里已注入 url/token），所有调用都经 Broker 执行，由 Broker 统一限流与取消；
Broker 不可达（连接失败）时回退到进程内直连无状态驱动，流水线不中断。业务错误（额度用尽、拒答等）
由 Broker 原样回传后照常抛出，绝不触发回退。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel

from .base import (
    Effort,
    HarnessChannel,
    LLMError,
    LLMProvider,
    Part,
    TextPart,
    Usage,
    _STATELESS_PARTS,
    _repair_hint,
    _repair_hint_persistent,
    retry_transient,
)
from .harness import (
    DEFAULT_MAX_CONCURRENCY,
    HARNESS_QUEUE_TIMEOUT_CAP_S,
    HarnessDriver,
    HarnessRequest,
    HarnessTransientError,
    harness_slot,
)
from .harness.acp import AcpDriver, get_acp_spec
from .harness.claude_code import ClaudeCodeDriver
from .harness.codex import CodexDriver
from .harness.discovery import ResolvedCommand, get_harness_spec, resolve_harness_command, supported_harnesses
from .harness.process import build_clean_env

_LOG = logging.getLogger(__name__)

# H-7：上一次结果来自持久会话时，纠错只发短提示；同时在这里留一份「完整版」输入，
# 万一下一次调用 Broker 恰好不可达、退回无状态直连，_complete 改用完整版（不会只给一句话）。
_REPAIR_FALLBACK = threading.local()

_DRIVERS: dict[str, HarnessDriver] = {
    "claude-code": ClaudeCodeDriver(),
    "codex": CodexDriver(),
}


def _driver_for(kind: str) -> HarnessDriver:
    if kind in _DRIVERS:
        return _DRIVERS[kind]
    spec = get_acp_spec(kind)
    if spec is not None:
        return AcpDriver(spec)
    raise LLMError(
        f"模型档案的 harness 无效：{kind or '（未填写）'}（可选：{' / '.join(supported_harnesses())}）"
    )


class HarnessProvider(LLMProvider):
    """统一封装本机 Harness 驱动：可执行文件解析、环境清洗、并发限流与瞬时重试。"""

    def __init__(self, profile: HarnessChannel) -> None:
        super().__init__(profile)
        kind = profile.harness_kind
        try:
            self._driver = _driver_for(kind)
        except LLMError as exc:
            raise LLMError(
                f"模型档案「{profile.name}」的 harness 无效：{kind or '（未填写）'}"
                f"（可选：{' / '.join(supported_harnesses())}）"
            ) from exc
        self._resolved = self._resolve_command()

    def _resolve_command(self) -> ResolvedCommand:
        explicit = str(self.profile.options.get("command") or "").strip()
        if explicit.lower().endswith(".ps1"):
            raise LLMError(
                f"本机 Harness 渠道「{self.profile.name}」的 command 指向 .ps1 脚本，"
                "Windows 下不支持直接执行，请改填对应的 .exe 或 .cmd 路径"
            )
        resolved = resolve_harness_command(self.profile.harness_kind, explicit)
        if resolved is None:
            spec = get_harness_spec(self.profile.harness_kind)
            label = spec.display_name if spec else self.profile.harness_kind
            if explicit:
                raise LLMError(
                    f"本机 Harness 渠道「{self.profile.name}」指定的本机 CLI 不存在或不可执行：{explicit}"
                )
            raise LLMError(
                f"找不到本机 {label} CLI：请先安装并在终端完成登录，"
                f"或在 config.toml 的 [harnesses.{self.profile.name}] 里设置 command"
            )
        return resolved

    def _clean_env(self) -> dict[str, str]:
        raw_extra = self.profile.options.get("env")
        extra_env: dict[str, str] | None = None
        if raw_extra is not None:
            if not isinstance(raw_extra, dict):
                raise LLMError(f"本机 Harness 渠道「{self.profile.name}」的 env 必须是表（dict）")
            extra_env = {str(k): str(v) for k, v in raw_extra.items()}
        strip_vars = (self.profile.api_key_env, self.profile.base_url_env, self.profile.model_env)
        return build_clean_env(
            extra_strip_vars=strip_vars,
            extra_env=extra_env,
            prepend_path=self._resolved.executable.parent,
        )

    def _max_concurrency(self) -> int:
        raw: Any = self.profile.options.get("max_concurrency", DEFAULT_MAX_CONCURRENCY)
        try:
            value = int(raw)
        except (TypeError, ValueError) as exc:
            raise LLMError(f"本机 Harness 渠道「{self.profile.name}」的 max_concurrency 必须是正整数") from exc
        return max(value, 1)

    def _repair_parts(
        self, parts: Sequence[Part], error: Exception, schema: type[BaseModel] | None = None
    ) -> Sequence[Part]:
        """H-7：上一次经 Broker 的持久会话成功（有 ack）时只发修复提示；否则按无状态版重发原资料。

        调用方给了无状态路径的完整历史版（stateless_parts）时，完整版以它为基础，
        这样回退到无状态直连的纠错轮同样带着完整历史。
        """
        from .harness.broker import peek_last_ack

        alternate = _STATELESS_PARTS.get()
        base_parts = alternate if alternate is not None else parts
        full_parts = [*base_parts, TextPart(_repair_hint(error, schema))]
        if peek_last_ack() is not None:
            # 留完整版供 _complete 在回退无状态直连时使用；短提示只用于持久会话。
            # 同时记下短提示本身：下一次 _complete 只有收到同一份短提示时才换用完整版，
            # 防止上一轮遗留的线程本地状态误伤另一个请求（H-7）。
            short_parts = [TextPart(_repair_hint_persistent(error, schema))]
            _REPAIR_FALLBACK.value = (short_parts, full_parts)
            return short_parts
        _REPAIR_FALLBACK.value = None
        return full_parts

    def _uses_persistent_session_now(self) -> bool:
        """本次调用是否会走 Broker 的持久会话（与 broker.handle_complete 的 use_persistent 同口径）。"""
        if not self.profile.uses_persistent_session:
            return False
        from .harness.broker import default_scope

        return bool(default_scope(self.profile).get("purpose"))

    def _complete(
        self,
        parts: Sequence[Part],
        *,
        system: str | None,
        schema: type[BaseModel] | None,
        effort: Effort | None,
        max_tokens: int,
    ) -> tuple[str, Usage]:
        from .harness.broker import BrokerUnavailable, am_i_serving, clear_last_ack, client_from_env

        # 每轮 _complete 开始先清掉线程本地的 ack 残留：只有“本轮最终采用的结果来自原生持久会话”才允许推进 last_seen
        clear_last_ack()
        # 调用方给的无状态路径完整历史版输入（没有则 None）
        stateless_parts = _STATELESS_PARTS.get()
        # 纠错短提示对应的完整版输入：本轮开始时取出（不让上一轮残留）；
        # 只有本次 parts 就是当初那份短提示时才认（防止线程本地状态误伤无关请求）
        repair = getattr(_REPAIR_FALLBACK, "value", None)
        _REPAIR_FALLBACK.value = None
        repair_fallback = None
        if repair is not None:
            short_parts, full_parts = repair
            if list(parts) == list(short_parts):
                repair_fallback = full_parts
        # Broker 处理线程内不要再经客户端递归调用自己；其余情况优先走 Broker 统一执行
        if not am_i_serving():
            client = client_from_env(timeout_s=self.profile.timeout_s)
            if client is not None:
                # 本次若不会走持久会话（stateless 档案/无用途），Broker 侧也是无状态：带完整历史版
                use_persistent = self._uses_persistent_session_now()
                full_parts = repair_fallback if repair_fallback is not None else stateless_parts
                broker_parts = parts if use_persistent else (full_parts if full_parts is not None else parts)
                broker_alt = full_parts if use_persistent else None
                try:
                    return self._complete_via_broker(
                        client, broker_parts, system=system, schema=schema, effort=effort,
                        max_tokens=max_tokens,
                        stateless_parts=broker_alt,
                    )
                except BrokerUnavailable as exc:
                    _LOG.warning("本机 Harness Broker 不可达（%s），回退直连无状态驱动", exc)
        if repair_fallback is not None:
            # 持久会话的短纠错提示不能发给无状态驱动（Broker 不可达/环境变量已失效都走这里）：
            # 换回原资料（或完整历史版）+ 无状态版提示
            parts = repair_fallback
        elif stateless_parts is not None:
            # 直连路径无持久会话记忆：改发完整历史版输入
            parts = stateless_parts
        # 直连路径没有常驻会话与课程工作区：剥掉调用方按预检注入的工作区提示，避免提示里出现不存在的工具
        from .harness.workspace import strip_workspace_hints

        system, local_parts = strip_workspace_hints(system, parts)
        return self._complete_local(local_parts, system=system, schema=schema, effort=effort, max_tokens=max_tokens)

    def _complete_via_broker(
        self,
        client: Any,
        parts: Sequence[Part],
        *,
        system: str | None,
        schema: type[BaseModel] | None,
        effort: Effort | None,
        max_tokens: int,
        stateless_parts: Sequence[Part] | None = None,
    ) -> tuple[str, Usage]:
        from .harness.broker import default_scope

        scope = default_scope(self.profile)

        def invoke() -> tuple[str, Usage]:
            return client.complete(
                self.profile, parts, system=system, schema=schema, effort=effort,
                max_tokens=max_tokens, scope=scope, stateless_parts=stateless_parts,
            )

        return retry_transient(
            invoke,
            (HarnessTransientError,),
            self.profile.name,
            max_retries=self.profile.options.get("max_retries"),
        )

    def _complete_local(
        self,
        parts: Sequence[Part],
        *,
        system: str | None,
        schema: type[BaseModel] | None,
        effort: Effort | None,
        max_tokens: int,
    ) -> tuple[str, Usage]:
        # 直连路径由调用方（本进程）承担 transient 重试
        return retry_transient(
            lambda: self._complete_once(
                parts, system=system, schema=schema, effort=effort, max_tokens=max_tokens
            ),
            (HarnessTransientError,),
            self.profile.name,
            max_retries=self.profile.options.get("max_retries"),
        )

    def _complete_once(
        self,
        parts: Sequence[Part],
        *,
        system: str | None,
        schema: type[BaseModel] | None,
        effort: Effort | None,
        max_tokens: int,
        cancel: threading.Event | None = None,
    ) -> tuple[str, Usage]:
        """执行一次调用（不重试）。Broker 服务端无状态路径用它，重试只由客户端做，避免双层重试乘积。

        cancel 由 Broker 的无状态路径传入：取消时子进程会被终止，产出可识别的 HarnessCancelled。
        """
        request = HarnessRequest(
            profile=self.profile,
            parts=parts,
            system=system,
            schema=schema,
            effort=effort,
            max_tokens=max_tokens,
            cancel=cancel,
        )
        env = self._clean_env()
        limit = self._max_concurrency()
        timeout_s = max(float(self.profile.timeout_s), 0.0)
        queue_deadline = time.monotonic() + min(timeout_s, HARNESS_QUEUE_TIMEOUT_CAP_S)
        with harness_slot(
            self.profile.harness_kind, limit, deadline=queue_deadline, cancel=cancel
        ):
            response = self._driver.complete(self._resolved, request, env)
        return response.text, response.usage

    def list_remote_models(self) -> list[str]:
        return self._driver.list_models(
            self._resolved, self.profile.timeout_s, self._clean_env(), profile=self.profile
        )
