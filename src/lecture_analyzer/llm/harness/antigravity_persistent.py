"""Antigravity 常驻 ACP 会话入口：通用 AcpPersistentSession 的 agy 规格装配（实现见 acp_persistent.py）。"""

from __future__ import annotations

from typing import Any

from .acp import AGY_SPEC
from .acp_persistent import AcpPersistentSession
from .discovery import ResolvedCommand

__all__ = ["AntigravityPersistentSession"]


class AntigravityPersistentSession(AcpPersistentSession):
    """Antigravity 的常驻 ACP 会话（保持 v0.5.x 构造签名）。"""

    def __init__(
        self,
        resolved: ResolvedCommand,
        profile: Any,
        env: dict[str, str],
        session_id: str,
        workspace_dir: Any = None,
    ) -> None:
        super().__init__(AGY_SPEC, resolved, profile, env, session_id, workspace_dir=workspace_dir)
