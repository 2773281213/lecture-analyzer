"""Antigravity 常驻 ACP 会话：单进程多轮 session/prompt，进程重启后用 session/resume 恢复。

与无状态 antigravity.py 的区别：
- 一个 `agy acp` 进程复用多次 session/prompt，不每次重建；
- 空闲回收只关 stdin（detach），不发 session/close（session/close 会强杀会话的后台任务）；
- session/resume 后重新校验并设置 model / thought_level；
- 文件读写不经权限回调（实测），所以这里仍保持空临时目录 cwd + 拒绝 run_command/elicitation 的保守策略。
"""

from __future__ import annotations

import logging
import subprocess
import tempfile
import threading
import time
from typing import Any

from ...proc import kill_tree
from ..base import EmptyResponseError, LLMError, RefusalError, Usage
from . import (
    HarnessCancelled,
    HarnessRequest,
    HarnessResponse,
    HarnessSessionLost,
    classify_cli_error,
    is_session_uuid,
)
from .antigravity import (
    _AcpClient,
    _check_rpc_error,
    _clamp_effort,
    _has_audio,
    _is_executor_error_warning,
    _option_values,
    _parse_acp_usage,
    _prepare_prompt_blocks,
    _set_session_model,
    _split_model_and_effort,
)
from .discovery import ResolvedCommand
from .process import popen_command

_LOST_PATTERNS = (
    "not found",
    "does not exist",
    "no conversation",
    "session not found",
    "resume failed",
    "failed to resume",
    "invalid session",
)
_CANCEL_GRACE_S = 5.0  # session/cancel 后最多等这么久；超时仍未收尾则杀进程，下一轮 session/resume
_LOG = logging.getLogger(__name__)


def _lost_session_resp(resp: dict[str, Any]) -> bool:
    """session/resume 返回的 RPC error 是否是「会话已不存在」类错误。"""
    error = resp.get("error")
    if not isinstance(error, dict):
        return False
    message = str(error.get("message") or "").lower()
    return any(pattern in message for pattern in _LOST_PATTERNS)


class AntigravityPersistentSession:
    """一个原生 agy 会话对应的长驻 ACP 进程；同一时刻只允许一轮。"""

    def __init__(self, resolved: ResolvedCommand, profile: Any, env: dict[str, str], session_id: str,
                 workspace_dir: Any = None) -> None:
        self._resolved = resolved
        self._profile = profile
        self._env = env
        self.session_id = session_id
        self.workspace_dir = workspace_dir
        self.ready = False
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._client: _AcpClient | None = None
        self._tmp_dir: tempfile.TemporaryDirectory[str] | None = None
        self._cancel_event = threading.Event()
        self._cancel_since: float | None = None
        self._needs_rebuild = False  # 首轮未成功即被取消/失败：通知池侧清理映射并重建
        self._session_created = False  # 本轮是否刚经 session/new 新建过真实服务端会话
        self._available_thoughts: list[str] = []
        self._active_thought: str | None = None
        self._suffix_effort: str | None = None

    def _args(self) -> list[str]:
        return ["acp", "--include-default-customizations=false", "--disable-telemetry", "--sandbox"]

    def _cwd(self) -> str:
        if self.workspace_dir is not None and self.workspace_dir.is_dir():
            return str(self.workspace_dir)
        return self._tmp_dir.name if self._tmp_dir is not None else "."

    def _start(self, request: HarnessRequest) -> None:
        resume = self.ready
        self._tmp_dir = tempfile.TemporaryDirectory(prefix="lec-agy-sess-")
        proc = popen_command(
            self._resolved,
            self._args(),
            cwd=self._cwd(),
            env=self._env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._proc = proc
        client = _AcpClient(proc, timeout_s=self._profile.timeout_s, idle_s=self._profile.stream_idle_s)
        self._client = client
        try:
            init_resp, _ = client.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
            _check_rpc_error(init_resp, self._profile, client.stderr_text)

            if resume:
                resp, _ = client.call(
                    "session/resume", {"sessionId": self.session_id, "cwd": self._cwd(), "mcpServers": []}
                )
                if _lost_session_resp(resp):
                    raise HarnessSessionLost(f"Antigravity 会话 {self.session_id} 已不存在，需要重建")
                _check_rpc_error(resp, self._profile, client.stderr_text)
                result = resp.get("result") or {}
                self.session_id = str(result.get("sessionId") or self.session_id)
                self._session_created = False
            else:
                resp, _ = client.call("session/new", {"cwd": self._cwd(), "mcpServers": []})
                _check_rpc_error(resp, self._profile, client.stderr_text)
                result = resp.get("result") or {}
                new_sid = str(result.get("sessionId") or "").strip()
                if new_sid:
                    self.session_id = new_sid
                    self._session_created = True

            config_options: list[dict[str, Any]] = list(result.get("configOptions") or [])
            self._apply_config(client, config_options, request)
        except Exception:
            self._close_proc()
            raise

    def _sync_thought_level(self, client: _AcpClient, request: HarnessRequest) -> None:
        desired_effort = request.effort if self._profile.supports_effort else None
        if desired_effort is None:
            desired_effort = self._suffix_effort
        if desired_effort is None and _has_audio(request.parts) and self._profile.supports_effort:
            desired_effort = "low"
        if not desired_effort:
            return
        clamped = _clamp_effort(desired_effort, self._available_thoughts)
        if clamped and clamped != self._active_thought:
            thought_resp, _ = client.call(
                "session/set_config_option",
                {"sessionId": self.session_id, "configId": "thought_level", "value": clamped},
            )
            _check_rpc_error(thought_resp, self._profile, client.stderr_text)
            self._active_thought = clamped

    def _apply_config(self, client: _AcpClient, config_options: list[dict[str, Any]], request: HarnessRequest) -> None:
        # 保持最严格的 default 权限模式
        current_mode, available_modes = _option_values(config_options, "mode")
        if current_mode and current_mode != "default" and "default" in available_modes:
            mode_resp, _ = client.call("session/set_mode", {"sessionId": self.session_id, "modeId": "default"})
            _check_rpc_error(mode_resp, self._profile, client.stderr_text)

        current_model, available_models = _option_values(config_options, "model")
        target_model, suffix_effort = _split_model_and_effort(self._profile.model, set(available_models))
        self._suffix_effort = suffix_effort
        if target_model and target_model != current_model:
            config_options = _set_session_model(client, self._profile, self.session_id, target_model) or config_options

        current_thought, available_thoughts = _option_values(config_options, "thought_level")
        self._available_thoughts = list(available_thoughts)
        self._active_thought = current_thought
        self._sync_thought_level(client, request)

    def _close_proc(self) -> None:
        proc = self._proc
        self._proc = None
        self._client = None
        if proc is not None:
            # detach：只关 stdin，不发 session/close
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                kill_tree(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        if self._tmp_dir is not None:
            self._tmp_dir.cleanup()
            self._tmp_dir = None
        if not self.ready:
            self._needs_rebuild = True
            if (
                self._session_created
                and self._profile.options.get("cleanup_conversation", True)
                and is_session_uuid(self.session_id)
            ):
                try:
                    from . import cleanup

                    cleanup.clean_agy_session(self.session_id)
                except Exception:  # noqa: BLE001 —— 清理只是收尾，绝不阻断上层错误抛出
                    _LOG.debug("清理未完成 Antigravity 会话 %s 失败", self.session_id, exc_info=True)
            self._session_created = False

    def close(self) -> None:
        with self._lock:
            self._close_proc()

    def force_close(self) -> None:
        """不加锁地打断进程，供宿主退出时打破可能阻塞的 in-flight turn。"""
        proc = self._proc
        if proc is not None and proc.poll() is None:
            kill_tree(proc)

    def cancel(self) -> None:
        """无锁打断在途 turn：写 session/cancel 请求；进程保持存活，本轮以 stopReason=cancelled 收尾。

        若 5 秒内没有收尾（无响应/无 result），由 _AcpClient.call 抛 HarnessCancelled，turn() 强杀进程兜底。
        """
        self._cancel_event.set()
        client = self._client
        if client is not None and self.session_id:
            try:
                client.send({
                    "jsonrpc": "2.0",
                    "id": 0,
                    "method": "session/cancel",
                    "params": {"sessionId": self.session_id},
                })
            except Exception:  # noqa: BLE001 —— 打断失败仍有超时杀进程兜底
                _LOG.debug("向 Antigravity 写 session/cancel 失败", exc_info=True)

    def cleanup_native(self) -> None:
        """只删本会话登记过的 conversation id（作废清理时调用）。"""
        from . import cleanup

        cleanup.clean_agy_session(self.session_id)

    def turn(self, request: HarnessRequest) -> HarnessResponse:
        with self._lock:
            self._cancel_event.clear()
            self._cancel_since = None
            warnings: list[str] = []
            try:
                started_now = self._proc is None or self._proc.poll() is not None
                if started_now:
                    if self._proc is not None:
                        self._close_proc()
                    self._start(request)  # 握手 / session/resume 也在同一异常归类里，超时/崩溃转 LLMError
                assert self._client is not None
                if not started_now:
                    # 复用已存活 ACP 进程时按本轮 effort 同步 thought_level（避免沿用上一轮思考深度）
                    self._sync_thought_level(self._client, request)
                audio_parent = (
                    self._tmp_dir.name
                    if (self.workspace_dir is None and self._tmp_dir is not None)
                    else None
                )
                with _prepare_prompt_blocks(request, parent_dir=audio_parent) as prompt_blocks:
                    prompt_resp, text = self._client.call(
                        "session/prompt",
                        {"sessionId": self.session_id, "prompt": prompt_blocks},
                        collect_text=True,
                        warnings_out=warnings,
                        cancel_event=self._cancel_event,
                        cancel_grace_s=_CANCEL_GRACE_S,
                    )
                _check_rpc_error(prompt_resp, self._profile, self._client.stderr_text)
            except HarnessCancelled:
                self._close_proc()
                raise
            except TimeoutError as exc:
                detail = self._client.stderr_text if self._client is not None else ""
                self._close_proc()
                raise LLMError(
                    f"本机 Antigravity 请求超时（上限 {self._profile.timeout_s:g} 秒），已结束会话进程：{detail[-200:]}"
                ) from exc
            except LLMError:
                if not self.ready:
                    self._close_proc()
                raise  # HarnessSessionLost / 配额 / 拒答 / 内容审核等原样抛出，不得二次归类
            except RuntimeError as exc:
                detail = self._client.stderr_text if self._client is not None else ""
                self._close_proc()
                raise classify_cli_error(self._profile, f"{exc} {detail}") from exc

            result = prompt_resp.get("result") or {}
            usage = _parse_acp_usage(result.get("usage"))
            stop_reason = str(result.get("stopReason") or "")

            error_warnings = [w for w in warnings if _is_executor_error_warning(w)]
            if error_warnings:
                if not self.ready:
                    self._close_proc()
                raise classify_cli_error(self._profile, "\n".join(error_warnings), usage=usage)

            if stop_reason == "refusal":
                if not self.ready:
                    self._close_proc()
                raise RefusalError(f"模型档案「{self._profile.name}」拒绝了这次请求", usage, "refusal")
            if stop_reason in ("max_tokens", "length"):
                if not self.ready:
                    self._close_proc()
                raise LLMError(
                    f"输出达到上限（{request.max_tokens} token）被截断，请调大模型档案「{self._profile.name}」的 max_output",
                    usage,
                )
            if stop_reason == "cancelled":
                if not self.ready:
                    self._close_proc()
                raise HarnessCancelled(f"模型档案「{self._profile.name}」的请求被取消")
            if not text.strip():
                if not self.ready:
                    self._close_proc()
                raise EmptyResponseError(f"模型档案「{self._profile.name}」没有返回可用内容", usage)

            self.ready = True
            self._session_created = False
            return HarnessResponse(text=text, usage=usage)
