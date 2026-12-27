"""通用 ACP 常驻会话：单进程多轮 session/prompt，进程重启后用 session/resume（或 spec 指定）恢复。

与无状态 acp.py 的区别：
- 一个 ACP 进程复用多次 session/prompt，不每次重建；
- 空闲回收只关 stdin（detach），不发 session/close（session/close 会强杀会话的后台任务）；
- 恢复后重新校验并设置 model / 思考档位；
- 文件读写不经权限回调的工具（如 agy）仍保持空临时目录 cwd + 拒绝 run_command/elicitation 的保守策略。
"""

from __future__ import annotations

import logging
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from ...proc import kill_tree
from ..base import EmptyResponseError, LLMError, RefusalError
from . import (
    HarnessCancelled,
    HarnessRequest,
    HarnessResponse,
    HarnessSessionLost,
    HarnessToolCallError,
    classify_cli_error,
    is_session_uuid,
    truncated_error,
)
from .acp import (
    AcpSpec,
    _AcpClient,
    _check_prompt_size,
    _check_rpc_error,
    _clamp_effort,
    _cleanup_native,
    _has_audio,
    _option_values,
    _parse_acp_usage,
    _plan_model_switch,
    _prepare_prompt_blocks,
    _set_session_model,
    _split_executor_warnings_detail,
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
    "method not found",
    "unknown method",
)
_CANCEL_GRACE_S = 5.0  # session/cancel 后最多等这么久；超时仍未收尾则杀进程，下一轮 session/resume
_LOG = logging.getLogger(__name__)


def _lost_session_resp(resp: dict[str, Any], spec: AcpSpec) -> bool:
    """session/resume 返回的 RPC error 是否是「会话已不存在」类错误（含工具不支持 resume）。"""
    error = resp.get("error")
    if not isinstance(error, dict):
        return False
    message = str(error.get("message") or "").lower()
    code = error.get("code")
    if code in (-32601, -32000) and ("method" in message or "resume" in message):
        return True
    return any(pattern in message for pattern in (*spec.lost_patterns, *_LOST_PATTERNS))


class AcpPersistentSession:
    """一个原生 ACP 会话对应的长驻进程；同一时刻只允许一轮。"""

    def __init__(
        self,
        spec: AcpSpec,
        resolved: ResolvedCommand,
        profile: Any,
        env: dict[str, str],
        session_id: str,
        workspace_dir: Any = None,
    ) -> None:
        self._spec = spec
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
        self._needs_rebuild = False  # 首轮未成功即被取消/失败：通知池侧清理映射并重建
        self._session_created = False  # 本轮是否刚经 session/new 新建过真实服务端会话
        self._available_thoughts: list[str] = []
        self._active_thought: str | None = None
        self._suffix_effort: str | None = None

    def _args(self) -> list[str]:
        if self._spec.kind == "custom-acp":
            return list(getattr(self._profile, "args", None) or [])
        return list(self._spec.startup_args)

    def _has_workspace(self) -> bool:
        """本轮是否真的以课程工作区为 cwd；提示词里的工作区规则必须与它同口径。"""
        return self.workspace_dir is not None and self.workspace_dir.is_dir()

    def _cwd(self) -> str:
        if self._has_workspace():
            return str(self.workspace_dir)
        return self._tmp_dir.name if self._tmp_dir is not None else "."

    def _start(self, request: HarnessRequest) -> None:
        resume = self.ready
        self._tmp_dir = tempfile.TemporaryDirectory(prefix=f"lec-{self._spec.kind}-sess-")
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
        client = _AcpClient(
            proc, timeout_s=self._profile.timeout_s, idle_s=self._profile.stream_idle_s,
            label=self._spec.display_name, warning_prefix=self._spec.warning_prefix,
            tool_call_policy=self._spec.tool_call_policy, cancel_method=self._spec.cancel_method,
            # 握手/配置阶段的取消立即生效；已经发出的 prompt 由 turn() 显式传 5 秒宽限期。
            cancel_event=request.cancel, cancel_grace_s=0.0,
        )
        self._client = client
        try:
            init_resp, _ = client.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
            _check_rpc_error(init_resp, self._profile, client.stderr_text)

            result: dict[str, Any] = {}
            if resume:
                resp, _ = client.call(
                    self._spec.resume_method,
                    {"sessionId": self.session_id, "cwd": self._cwd(), "mcpServers": []},
                )
                if _lost_session_resp(resp, self._spec):
                    raise HarnessSessionLost(
                        f"{self._spec.display_name} 会话 {self.session_id} 已不存在，需要重建"
                    )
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
        if not self._spec.effort_config_id:
            return
        desired_effort = request.effort if self._profile.supports_effort else None
        if desired_effort is None:
            desired_effort = self._suffix_effort
        if desired_effort is None and _has_audio(request.parts) and self._profile.supports_effort:
            desired_effort = "low"
        if not desired_effort:
            return
        clamped = _clamp_effort(desired_effort, self._available_thoughts, self._spec.effort_values)
        if clamped and clamped != self._active_thought:
            thought_resp, _ = client.call(
                "session/set_config_option",
                {"sessionId": self.session_id, "configId": self._spec.effort_config_id, "value": clamped},
            )
            _check_rpc_error(thought_resp, self._profile, client.stderr_text)
            self._active_thought = clamped

    def _apply_config(
        self, client: _AcpClient, config_options: list[dict[str, Any]], request: HarnessRequest
    ) -> None:
        # 保持最严格的 default 权限模式
        if self._spec.set_mode_default:
            current_mode, available_modes = _option_values(config_options, self._spec.mode_config_id)
            if current_mode and current_mode != self._spec.default_mode and self._spec.default_mode in available_modes:
                mode_resp, _ = client.call(
                    "session/set_mode", {"sessionId": self.session_id, "modeId": self._spec.default_mode}
                )
                _check_rpc_error(mode_resp, self._profile, client.stderr_text)

        target_model, model_group, suffix_effort, needs_switch = _plan_model_switch(
            self._spec, self._profile.model, config_options
        )
        self._suffix_effort = suffix_effort
        if needs_switch:
            config_options = (
                _set_session_model(
                    client, self._profile, self.session_id, target_model, self._spec,
                    model_group=model_group, config_options=config_options,
                )
                or config_options
            )

        current_thought, available_thoughts = _option_values(config_options, self._spec.effort_config_id)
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

                    cleanup.clean_native_session(self._spec.kind, self.session_id)
                except Exception:  # noqa: BLE001 —— 清理只是收尾，绝不阻断上层错误抛出
                    _LOG.debug(
                        "清理未完成 %s 会话 %s 失败", self._spec.display_name, self.session_id, exc_info=True
                    )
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
        """无锁打断在途 turn：写 session/cancel 通知；进程保持存活，本轮以 stopReason=cancelled 收尾。

        按 ACP 规范 session/cancel 是通知，不带 id（带 id 会被严格实现当成未知请求）。
        取消状态只由请求级事件 HarnessRequest.cancel 提供；这里只负责发送通知，不维护/清空独立事件。
        若 5 秒内没有收尾（无响应/无 result），由 _AcpClient.call 抛 HarnessCancelled，turn() 强杀进程兜底。
        """
        client = self._client
        if client is not None and self.session_id:
            try:
                client.send({
                    "jsonrpc": "2.0",
                    "method": self._spec.cancel_method,
                    "params": {"sessionId": self.session_id},
                })
            except Exception:  # noqa: BLE001 —— 打断失败仍有超时杀进程兜底
                _LOG.debug("向 %s 写 session/cancel 失败", self._spec.display_name, exc_info=True)

    def cleanup_native(self) -> None:
        """只删本会话登记过的原生会话（作废清理时调用）。"""
        _cleanup_native(self._resolved, self._spec, self.session_id, self._env)

    def turn(self, request: HarnessRequest) -> HarnessResponse:
        cancel_event = request.cancel
        with self._lock:
            # timeout_s / stream_idle_s 是调度字段，不参与 C-12 会话身份；每轮按当前档案刷新，
            # 复用已有客户端以及之后重新握手新建客户端都使用本轮设置。
            self._profile = request.profile
            if self._client is not None:
                self._client.timeout_s = float(self._profile.timeout_s)
                self._client.idle_s = float(self._profile.stream_idle_s)
                self._client.default_cancel_event = cancel_event
            # 池在 begin_turn() 之后、进入 turn() 之前的取消已经写入请求事件，绝不能被本轮清掉。
            if cancel_event is not None and cancel_event.is_set():
                raise HarnessCancelled("持久 ACP 请求在进入本轮前已取消")
            try:
                started_now = self._proc is None or self._proc.poll() is not None
                if started_now:
                    if self._proc is not None:
                        self._close_proc()
                    self._start(request)  # 握手 / session/resume 也在同一异常归类里，超时/崩溃转 LLMError
                assert self._client is not None
                if not started_now:
                    # 复用已存活 ACP 进程时按本轮 effort 同步思考档位（避免沿用上一轮思考深度）
                    self._sync_thought_level(self._client, request)
                audio_parent = (
                    self._tmp_dir.name
                    if (self.workspace_dir is None and self._tmp_dir is not None)
                    else None
                )
                guard_ref = []
                with _prepare_prompt_blocks(
                    request, parent_dir=audio_parent, has_workspace=self._has_workspace(),
                    full_prefix=not self.ready, guard_ref=guard_ref, cwd=Path(self._cwd()),
                    workspace_dir=self.workspace_dir if self._has_workspace() else None,
                ) as prompt_blocks:
                    _check_prompt_size(self._spec, prompt_blocks)
                    prompt_resp, raw_chunks = self._client.call(
                        "session/prompt",
                        {"sessionId": self.session_id, "prompt": prompt_blocks},
                        collect_text=True,
                        cancel_event=cancel_event,
                        cancel_grace_s=_CANCEL_GRACE_S,
                        tool_guard=guard_ref[0] if guard_ref else None,
                    )
                _check_rpc_error(prompt_resp, self._profile, self._client.stderr_text)
            except HarnessCancelled:
                self._close_proc()
                raise
            except HarnessToolCallError:
                # D13：先标记作废并关闭进程；池侧随后显式清理登记过的原生会话，避免泄漏
                self._needs_rebuild = True
                self._close_proc()
                raise
            except TimeoutError as exc:
                detail = self._client.stderr_text if self._client is not None else ""
                self._close_proc()
                raise LLMError(
                    f"本机 {self._spec.display_name} 请求超时"
                    f"（上限 {self._profile.timeout_s:g} 秒），已结束会话进程：{detail[-200:]}"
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
            text, error_warnings, info_warnings, last_error = _split_executor_warnings_detail(
                raw_chunks
            )
            for warning in info_warnings:
                _LOG.debug("%s ACP 执行器提示：%s", self._spec.display_name, warning)
            if error_warnings and (not text.strip() or last_error):
                if not self.ready:
                    self._close_proc()
                raise classify_cli_error(self._profile, "\n".join(error_warnings), usage=usage)
            for warning in error_warnings:
                _LOG.warning(
                    "%s ACP 执行器错误提示（正文有效，未判失败）：%s",
                    self._spec.display_name,
                    warning,
                )

            if stop_reason == "refusal":
                if not self.ready:
                    self._close_proc()
                raise RefusalError(f"模型档案「{self._profile.name}」拒绝了这次请求", usage, "refusal")
            if stop_reason in ("max_tokens", "length"):
                if not self.ready:
                    self._close_proc()
                raise truncated_error(self._profile, request.max_tokens, usage)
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
