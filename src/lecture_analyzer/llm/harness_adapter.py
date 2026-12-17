"""本机 Harness 直连适配器：复用本机已登录的 CLI（Claude Code / Antigravity / Codex）。

Broker 可达时（环境变量里已注入 url/token），所有调用都经 Broker 执行，由 Broker 统一限流与取消；
Broker 不可达（连接失败）时回退到进程内直连无状态驱动，流水线不中断。业务错误（额度用尽、拒答等）
由 Broker 原样回传后照常抛出，绝不触发回退。
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel

from .base import (
    Effort,
    HarnessChannel,
    LLMError,
    LLMProvider,
    Part,
    Usage,
    retry_transient,
)
from .harness import (
    DEFAULT_MAX_CONCURRENCY,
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
        # Broker 处理线程内不要再经客户端递归调用自己；其余情况优先走 Broker 统一执行
        if not am_i_serving():
            client = client_from_env(timeout_s=self.profile.timeout_s)
            if client is not None:
                try:
                    return self._complete_via_broker(
                        client, parts, system=system, schema=schema, effort=effort, max_tokens=max_tokens
                    )
                except BrokerUnavailable as exc:
                    _LOG.warning("本机 Harness Broker 不可达（%s），回退直连无状态驱动", exc)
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
    ) -> tuple[str, Usage]:
        from .harness.broker import default_scope

        scope = default_scope(self.profile)

        def invoke() -> tuple[str, Usage]:
            return client.complete(
                self.profile, parts, system=system, schema=schema, effort=effort,
                max_tokens=max_tokens, scope=scope,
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
    ) -> tuple[str, Usage]:
        """执行一次调用（不重试）。Broker 服务端无状态路径用它，重试只由客户端做，避免双层重试乘积。"""
        request = HarnessRequest(
            profile=self.profile,
            parts=parts,
            system=system,
            schema=schema,
            effort=effort,
            max_tokens=max_tokens,
        )
        env = self._clean_env()
        limit = self._max_concurrency()
        with harness_slot(self.profile.harness_kind, limit):
            response = self._driver.complete(self._resolved, request, env)
        return response.text, response.usage

    def list_remote_models(self) -> list[str]:
        return self._driver.list_models(
            self._resolved, self.profile.timeout_s, self._clean_env(), profile=self.profile
        )
