"""Claude Code 常驻 stream-json 会话：单进程多轮，进程重启后用 --resume 恢复。

与无状态 claude_code.py 的区别：
- 去掉 --no-session-persistence，改用 --session-id <uuid>（新建）或 --resume <uuid>（恢复），把会话落盘；
- 同一进程可连续发送多个 user 消息，每轮读到一个 result 事件即返回，进程保持存活；
- 仅当第一轮成功后才把会话标记为可 resume（首轮落盘前失败时 .jsonl 不存在，--resume 会报错）。
"""

from __future__ import annotations

import json
import logging
import queue
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from ...proc import kill_tree
from ..base import LLMError, TextPart, Usage, effective_structured, schema_instruction
from . import HarnessCancelled, HarnessRequest, HarnessResponse, HarnessSessionLost, classify_cli_error
from .claude_code import _build_stdin_message, _parse_stream_output
from .discovery import ResolvedCommand
from .guards import harness_guard, turn_reminder
from .process import popen_command

_MAX_INLINE_SCHEMA_CHARS = 8_000
_LOST_PATTERNS = ("no conversation", "conversation not found", "session not found", "not exist",
                  "already in use")
_CANCEL_GRACE_S = 5.0  # interrupt 后最多等这么久；超时仍未收尾则杀进程，下一轮 --resume
_LOG = logging.getLogger(__name__)


class _StderrTail:
    """有上限地收集 stderr 文本，出错时只展示末尾一段（脱敏、防爆内存）。"""

    def __init__(self, limit: int = 16_000) -> None:
        self._chunks: list[str] = []
        self._size = 0
        self._limit = limit
        self._lock = threading.Lock()

    def feed(self, text: str) -> None:
        with self._lock:
            if self._size >= self._limit:
                return
            self._chunks.append(text)
            self._size += len(text)

    def clear(self) -> None:
        with self._lock:
            self._chunks = []
            self._size = 0

    def text(self) -> str:
        with self._lock:
            return "".join(self._chunks).strip()


class ClaudePersistentSession:
    """一个原生会话对应的长驻子进程；同一时刻只允许一轮（内部锁）。"""

    def __init__(
        self,
        resolved: ResolvedCommand,
        profile: Any,
        env: dict[str, str],
        schema: Any,
        schema_json: str,
        session_id: str,
        workspace_dir: Path | None = None,
    ) -> None:
        self._resolved = resolved
        self._profile = profile
        self._env = env
        self._schema = schema
        self._schema_json = schema_json
        self.session_id = session_id
        self.workspace_dir = workspace_dir
        self.ready = False
        self._started_resume = False
        # 与无状态驱动一致：结构化输出仅在 C-7 生效值为 native、内联长度安全、非批处理时走 --json-schema，否则降级 prompt 注入
        self._use_native = (
            schema is not None
            and effective_structured(profile) == "native"
            and not resolved.is_batch
            and len(schema_json) <= _MAX_INLINE_SCHEMA_CHARS
        )
        self._lock = threading.RLock()
        # stdin 写锁：turn() 写大图/长输入与 cancel() 写 interrupt 可能并发，串行化避免 JSON 行交错
        self._stdin_lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._stderr = _StderrTail()
        self._pump: threading.Thread | None = None
        self._tmp_dir: tempfile.TemporaryDirectory[str] | None = None
        self._cancel_event = threading.Event()
        self._cancel_since: float | None = None
        # 取消代际：cancel() 递增并置位 event；turn 结束消费到 _consumed_seq，避免上一轮残留的 event 误伤下一轮
        self._cancel_lock = threading.Lock()
        self._cancel_seq = 0
        self._consumed_seq = 0
        self._needs_rebuild = False  # 首轮未成功即被强杀/超时关闭：池侧应作废重建（换新 UUID）
        # 每轮由池设置、只在进程启动时生效的值；_active_* 记录当前存活进程启动时实际使用的值（H-6）
        self._system = ""
        self._effort: str | None = None
        self._active_effort: str | None = None
        self._active_max_tokens: str | None = None

    # ---- 进程生命周期 ----

    def _start(self) -> None:
        resume = self.ready
        self._started_resume = resume
        self._tmp_dir = tempfile.TemporaryDirectory(prefix="lec-cc-sess-")
        sys_file = Path(self._tmp_dir.name) / "system.txt"
        sys_text = self._current_system()
        sys_file.write_text(sys_text, encoding="utf-8")
        # 记下本次进程实际生效的 effort 与输出上限：后续轮次变化时用 --resume 重启（H-6）
        self._active_effort = (
            self._effort if (self._effort and self._profile.supports_effort) else None
        )
        self._active_max_tokens = self._env.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS")

        args: list[str] = [
            "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose",
            "--model", self._profile.model,
            "--safe-mode",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--permission-prompts", "none",
            "--system-prompt-file", str(sys_file),
            "--autocompact", "auto",
        ]
        if self.workspace_dir is not None and self.workspace_dir.is_dir():
            # 只读工作区：白名单只读工具 + --restricted 把文件工具限制在工作区，写入与执行在工具层面不存在
            args.extend([
                "--restricted",
                "--tools", "Read,Glob,Grep",
                "--allowedTools", "Read,Glob,Grep",
                "--disallowedTools", "Write,Edit,Bash,PowerShell,WebFetch,WebSearch,Agent,NotebookEdit",
                "--permission-mode", "dontAsk",
            ])
        else:
            args.extend(["--tools", ""])
        if self._use_native:
            args.extend(["--json-schema", self._schema_json])
        if getattr(self, "_effort", None) and self._profile.supports_effort:
            args.extend(["--effort", str(self._effort)])
        if resume:
            args.extend(["--resume", self.session_id])
        else:
            args.extend(["--session-id", self.session_id])

        cwd = str(self.workspace_dir) if self.workspace_dir is not None and self.workspace_dir.is_dir() else self._tmp_dir.name
        proc = popen_command(
            self._resolved,
            args,
            cwd=cwd,
            env=self._env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._proc = proc
        self._lines = queue.Queue()
        self._stderr = _StderrTail()
        self._pump = threading.Thread(target=self._pump_stdout, daemon=True)
        self._pump.start()
        threading.Thread(target=self._pump_stderr, daemon=True).start()

    def _current_system(self) -> str:
        has_workspace = self.workspace_dir is not None and self.workspace_dir.is_dir()
        guard = harness_guard(
            "workspace" if has_workspace else "none",
            "StructuredOutput" if self._use_native else None,
        )
        system = guard
        saved = getattr(self, "_system", None)
        if saved and saved.strip():
            system = f"{system}\n\n{saved.strip()}"
        if self._schema is not None and not self._use_native:
            system = f"{system}\n\n{schema_instruction(self._schema)}"
        return system

    def set_turn_params(self, system: str | None, effort: str | None, max_tokens: int) -> None:
        """每轮更新 system/effort/max_tokens；system 变化由池新建原生会话处理，这里只记录启动用文本。"""
        self._system = (system or "").strip()
        self._effort = effort
        if max_tokens > 0:
            self._env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(max_tokens)

    def _turn_params_changed(self) -> bool:
        """本轮 effort 或输出上限是否与当前存活进程启动时不同（H-6，仅按请求变化的值）。"""
        desired_effort = self._effort if (self._effort and self._profile.supports_effort) else None
        desired_max = self._env.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS")
        return desired_effort != self._active_effort or desired_max != self._active_max_tokens

    def _pump_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            for raw in self._proc.stdout:
                self._lines.put(raw.decode("utf-8", errors="replace"))
        finally:
            self._lines.put(None)

    def _pump_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            for raw in self._proc.stderr:
                self._stderr.feed(raw.decode("utf-8", errors="replace"))
        except Exception:  # noqa: BLE001
            pass

    def _close_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            kill_tree(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        if self._pump is not None:
            self._pump.join(timeout=2)
            self._pump = None
        if self._tmp_dir is not None:
            self._tmp_dir.cleanup()
            self._tmp_dir = None
        if not self.ready:
            # 首轮没成功就被关闭：claude 启动时可能已把 <uuid>.jsonl 落盘，删掉并按“重建”标记，
            # 防止下次用原 uuid 重试报 Session already in use（只有 ready=True 被杀才 --resume）
            self._needs_rebuild = True
            try:
                from . import cleanup

                cleanup.delete_claude_session(self.session_id)
            except Exception:  # noqa: BLE001
                _LOG.debug("清理未完成 Claude 会话 %s 失败", self.session_id, exc_info=True)

    def close(self) -> None:
        """关闭进程（会话仍落盘，可再 resume）；由池在空闲回收/关闭时调用。"""
        with self._lock:
            self._close_proc()

    def force_close(self) -> None:
        """不加锁地打断进程，供宿主退出时打破可能阻塞的 in-flight turn。"""
        proc = self._proc
        if proc is not None and proc.poll() is None:
            kill_tree(proc)

    def cancel(self) -> None:
        """无锁打断在途 turn：置位取消事件并尝试写 control_request interrupt。

        进程尚未就绪（_proc 为 None）时先置位事件；turn() 会在 _start 前/后检查并补发 interrupt，
        保证取消落在任何窗口都不会丢失（修复 e2e 实测的 interrupt 漏写竞态）。
        """
        with self._cancel_lock:
            self._cancel_seq += 1
        self._cancel_event.set()
        self._write_interrupt()

    def _write_interrupt(self) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return
        try:
            payload = json.dumps({
                "type": "control_request",
                "request_id": str(uuid.uuid4()),
                "request": {"subtype": "interrupt"},
            }, ensure_ascii=False) + "\n"
            with self._stdin_lock:
                proc.stdin.write(payload.encode("utf-8"))
                proc.stdin.flush()
        except OSError:
            _LOG.debug("向 Claude Code 写 interrupt 失败", exc_info=True)

    def cleanup_native(self) -> None:
        """只删本会话登记过的 UUID 对应的 ~/.claude 会话文件（作废清理时调用）。"""
        from . import cleanup

        cleanup.delete_claude_session(self.session_id)

    # ---- 执行一轮 ----

    def turn(self, request: HarnessRequest) -> HarnessResponse:
        with self._lock:
            self._stderr.clear()  # 每轮只归因本轮错误，不带上一轮的陈旧 stderr
            # 消费上一轮结束后到达的取消：本轮直接取消，不起进程
            with self._cancel_lock:
                if self._cancel_seq != self._consumed_seq:
                    self._consumed_seq = self._cancel_seq
                    self._cancel_event.clear()
                    self._cancel_since = None
                    raise HarnessCancelled("Claude Code 本轮已被取消")
                self._cancel_since = None
            try:
                started_now = self._proc is None or self._proc.poll() is not None
                if not started_now and self.ready and self._turn_params_changed():
                    # 运行中的进程仍用启动时的 effort / 输出上限：关闭后用 --resume 带新参数重启，system 不变
                    self._close_proc()
                    started_now = True
                if started_now:
                    if self._proc is not None and self._proc.poll() is not None:
                        self._close_proc()
                    # _start 前检查：取消已到达则不起进程
                    if self._cancel_event.is_set():
                        raise HarnessCancelled("Claude Code 本轮已被取消")
                    self._start()
                # _proc 就绪后、写 stdin 前检查：取消若落在 _start 窗口内，不发 prompt 直接中止
                if self._cancel_event.is_set():
                    self._close_proc()
                    raise HarnessCancelled("Claude Code 本轮已被取消")
                assert self._proc is not None and self._proc.stdin is not None
                parts = list(request.parts)
                if self.ready:
                    # 后续轮次（含 --resume 重启后）追加一行规则提醒：首轮已在 system 里发过完整规则，
                    # 之后只在 user 消息末尾补一行，帮助长会话压缩后仍记得工具/输出规则。
                    workspace = self.workspace_dir is not None and self.workspace_dir.is_dir()
                    parts.append(TextPart(turn_reminder("workspace" if workspace else "none", self._schema)))
                try:
                    data = _build_stdin_message(parts).encode("utf-8")
                    with self._stdin_lock:
                        self._proc.stdin.write(data)
                        self._proc.stdin.flush()
                except OSError as exc:
                    self._close_proc()
                    raise LLMError(f"Claude Code 会话管道写入失败：{exc}") from exc

                profile = request.profile
                deadline = time.monotonic() + profile.timeout_s
                idle_s = profile.stream_idle_s
                lines: list[str] = []
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self._close_proc()
                        raise LLMError(f"本机 Claude Code 请求超过 {profile.timeout_s:g} 秒超时，已结束会话进程")
                    wait_s = min(remaining, idle_s)
                    # interrupt 发出后最多等 _CANCEL_GRACE_S；超时仍未收尾就杀进程
                    if self._cancel_event.is_set():
                        if self._cancel_since is None:
                            self._cancel_since = time.monotonic()
                        cancel_left = _CANCEL_GRACE_S - (time.monotonic() - self._cancel_since)
                        if cancel_left <= 0:
                            self._close_proc()
                            raise HarnessCancelled(
                                f"Claude Code 在 {_CANCEL_GRACE_S:g} 秒内未响应 interrupt，已结束会话进程"
                            )
                        wait_s = min(wait_s, cancel_left)
                    try:
                        line = self._lines.get(timeout=wait_s)
                    except queue.Empty:
                        if self._cancel_event.is_set():
                            continue  # 回到循环头部重新计算取消宽限，不按空闲超时误报
                        self._close_proc()
                        raise LLMError("本机 Claude Code 流式响应长时间没有数据，已结束会话进程") from None
                    if line is None:
                        detail = self._stderr.text()
                        self._close_proc()
                        raise classify_cli_error(profile, detail or "Claude Code 会话进程意外退出")
                    line = line.strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    lines.append(line)
                    if event.get("type") == "result":
                        break

                # interrupt 收尾：is_error + terminal_reason=aborted_streaming 视为本轮已取消，会话进程保持存活
                result_event: dict[str, Any] | None = None
                for raw in reversed(lines):
                    try:
                        parsed = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(parsed, dict) and parsed.get("type") == "result":
                        result_event = parsed
                        break
                if (
                    result_event is not None
                    and result_event.get("is_error")
                    and str(result_event.get("terminal_reason") or "") == "aborted_streaming"
                ):
                    raise HarnessCancelled("Claude Code 本轮已被取消（aborted_streaming），会话进程保持存活")

                was_resume = self._started_resume
                try:
                    response = _parse_stream_output("\n".join(lines), self._stderr.text(), 0, request)
                except LLMError as exc:
                    if was_resume and any(pattern in str(exc).lower() for pattern in _LOST_PATTERNS):
                        raise HarnessSessionLost(f"Claude Code 会话 {self.session_id} 已不存在：{exc}") from exc
                    raise
                self.ready = True
                return response
            finally:
                # 本轮结束：消费本轮的取消，并清掉事件，避免残留误伤下一轮
                with self._cancel_lock:
                    self._consumed_seq = self._cancel_seq
                self._cancel_event.clear()
