"""登记过的原生会话作废清理：只删本应用在会话映射里登记过的原生会话，找不到/失败只记日志。

- Claude Code：按 UUID 精确删除 CLAUDE_CONFIG_DIR（未设时 ~/.claude）下 projects/*/<uuid>.jsonl；
- Antigravity：复用无状态驱动的 `agy conversations clean --yes <id>`（串行、限时）。
这里绝不使用 `claude purge` 之类的全局清理，也不碰未登记的文件。
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

from . import is_session_uuid
from .antigravity import _cleanup_conversation
from .discovery import resolve_harness_command
from .process import build_clean_env

_LOG = logging.getLogger(__name__)


def claude_config_dir() -> Path:
    """Claude Code 会话落盘根目录（CLAUDE_CONFIG_DIR 优先，未设时 ~/.claude）。"""
    raw = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(raw) if raw else Path.home() / ".claude"


def delete_claude_session(session_id: str) -> int:
    """删除登记过的 Claude 会话文件 projects/*/<uuid>.jsonl 及同级 <uuid>/ 附属目录；返回删除了几个条目。

    只接受严格 UUID：缓存映射 JSON 在本机可写目录，被篡改的 id 可能是 ../ 越界路径，先校验再拼路径。
    """
    if not is_session_uuid(session_id):
        _LOG.warning("拒绝删除非 UUID 的 Claude Code 会话 id：%r", session_id)
        return 0
    projects = claude_config_dir() / "projects"
    if not projects.is_dir():
        return 0
    removed = 0
    try:
        for folder in projects.iterdir():
            if not folder.is_dir():
                continue
            for target in (folder / f"{session_id}.jsonl", folder / session_id):
                try:
                    if target.is_file():
                        target.unlink(missing_ok=True)
                        removed += 1
                    elif target.is_dir():
                        shutil.rmtree(target, ignore_errors=True)
                        removed += 1
                except OSError:
                    _LOG.debug("删除 Claude Code 会话条目失败：%s", target, exc_info=True)
            # 删掉该会话后若项目目录已空，一并删除（仍限定在 projects/ 之下、且由上面的 UUID 校验过）
            if folder.is_dir():
                try:
                    if not any(folder.iterdir()):
                        folder.rmdir()
                        removed += 1
                except OSError:
                    _LOG.debug("删除空的 Claude Code 项目目录失败：%s", folder, exc_info=True)
    except OSError:
        _LOG.debug("扫描 Claude Code 会话目录失败：%s", projects, exc_info=True)
    return removed


def clean_agy_session(session_id: str) -> None:
    """删除登记过的 agy conversation；只接受严格 UUID（UUID 不含前导连字符，天然免疫 CLI 选项注入）。"""
    if not is_session_uuid(session_id):
        _LOG.warning("拒绝清理非 UUID 的 Antigravity 会话 id：%r", session_id)
        return
    try:
        resolved = resolve_harness_command("antigravity", "")
    except Exception:  # noqa: BLE001
        resolved = None
    if resolved is None:
        _LOG.debug("清理 Antigravity 会话 %s 失败：找不到 agy 命令", session_id)
        return
    try:
        _cleanup_conversation(resolved, session_id, build_clean_env())
    except Exception:  # noqa: BLE001 —— 清理只是收尾
        _LOG.debug("清理 Antigravity 会话 %s 失败", session_id, exc_info=True)


def clean_native_session(kind: str, session_id: str) -> None:
    """按渠道清理已登记过的原生会话（删除渠道时统一入口）。"""
    if not is_session_uuid(session_id):
        _LOG.warning("拒绝清理非 UUID 的 %s 会话 id：%r", kind, session_id)
        return
    if kind == "claude-code":
        delete_claude_session(session_id)
        return
    if kind == "antigravity":
        clean_agy_session(session_id)
        return
    from .acp import _cleanup_native, get_acp_spec

    spec = get_acp_spec(kind)
    if spec is None or not spec.cleanup_command:
        return
    try:
        resolved = resolve_harness_command(kind, "")
    except Exception:  # noqa: BLE001
        resolved = None
    if resolved is None:
        return
    try:
        _cleanup_native(resolved, spec, session_id, build_clean_env())
    except Exception:  # noqa: BLE001 —— 清理只是收尾
        _LOG.debug("清理 %s 会话 %s 失败", kind, session_id, exc_info=True)
