"""Antigravity 本机 Harness 驱动入口：通用 ACP 驱动的 agy 规格装配（实现见 acp.py）。

本模块保留 v0.5.x 的导入面（AntigravityDriver、parse_agy_models、_cleanup_conversation 及部分共享工具），
避免外围（cleanup.py、既有测试）大面积改动；真正的 ACP 客户端只有 acp.py 一份。
"""

from __future__ import annotations

from collections.abc import Mapping

from .acp import (
    AGY_SPEC,
    _AcpClient,
    _check_rpc_error,
    _cleanup_native,
    _clamp_effort,
    _has_audio,
    _is_executor_error_warning,
    _option_values,
    _parse_acp_usage,
    _prepare_prompt_blocks,
    _set_session_model,
    _split_model_and_effort,
    AcpDriver,
    parse_agy_models,
)
from .discovery import ResolvedCommand

__all__ = [
    "AntigravityDriver",
    "parse_agy_models",
    "_cleanup_conversation",
    "_AcpClient",
    "_check_rpc_error",
    "_clamp_effort",
    "_has_audio",
    "_is_executor_error_warning",
    "_option_values",
    "_parse_acp_usage",
    "_prepare_prompt_blocks",
    "_set_session_model",
    "_split_model_and_effort",
]


class AntigravityDriver(AcpDriver):
    """Antigravity 的无状态 ACP 驱动（agy 规格）。"""

    kind = "antigravity"

    def __init__(self) -> None:
        super().__init__(AGY_SPEC)


def _cleanup_conversation(resolved: ResolvedCommand, session_id: str, env: Mapping[str, str]) -> None:
    """串行清理 agy acp 落盘的临时会话记录（兼容旧调用）；失败只记 debug 日志。"""
    _cleanup_native(resolved, AGY_SPEC, session_id, env)
