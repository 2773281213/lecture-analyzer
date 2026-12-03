"""Antigravity 本机 Harness 驱动：通过单次短生命周期 `agy acp`（stdio JSON-RPC 2.0）调用。

设计要点（均已在 agy 1.5.19 实测验证）：
- 不走 `agy -p`：`-p` 要求把 prompt 放命令行参数，6 万+ token 会撞 Windows 32KB 长度上限；
- 走单次短命 `agy acp --include-default-customizations=false --disable-telemetry --sandbox`：
  握手仅 ~0.28s，原生支持 base64 图片与按模型动态 `thought_level`；
- 工具安全（如实说明）：ACP 只提供 default / accept-edits / auto / plan 四种模式，这里保持最严格的 default 权限询问模式，
  叠加 `--sandbox`、空临时工作目录、客户端立即拒绝所有 `session/request_permission` 与 `elicitation/create` 回调，
  并在提示词中明确禁止调用任何工具；但 agy 的文件读写不经权限回调、不受 cwd 限制，只能靠空目录与提示词约束，
  不是真正的沙箱；
- 配额保护：不传 `_meta.antigravity.systemPrompt.append`（会破坏默认 Agent 的 1× 配额计费），
  改为将系统指令前置拼入首段文本块；
- 会话清理：ACP 协议未实现 `session/delete`（返回 -32601），因此 `session/close` 后用进程内锁串行执行
  `agy conversations clean --yes <sessionId>`（可通过 `options.cleanup_conversation = false` 关闭）。
"""

from __future__ import annotations

import base64
import json
import logging
import queue
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ...proc import kill_tree
from ..base import (
    AudioPart,
    EmptyResponseError,
    ImagePart,
    LLMError,
    Part,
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
    classify_cli_error,
    is_session_uuid,
    short_detail,
)
from .discovery import ResolvedCommand
from .process import popen_command, run_cli_process

_LOG = logging.getLogger(__name__)
_CLEANUP_LOCK = threading.Lock()
_CLEANUP_TIMEOUT_S = 15.0
_EFFORT_ORDER = ("low", "medium", "high", "xhigh")
_EFFORT_SUFFIX = re.compile(r"^(?P<base>.+)-(?P<effort>low|medium|high|xhigh)$")
_NO_TOOL_GUARD = "重要：请勿调用任何工具、命令、文件读取或网络搜索，仅依据本消息中提供的全部内容直接作答。"
_AUDIO_NO_TOOL_GUARD = (
    "重要：本消息附带了待处理的本地音频文件。请先调用 read_file 工具读取本消息中列出的全部音频文件，"
    "然后仅依据读取到的音频内容与本消息直接作答；严禁读取其他文件、写文件、执行命令或联网搜索。"
)
# 显式开启课程工作区时：允许按需 Read/Glob/Grep 查工作区，但仍禁写文件/执行命令/联网
_WORKSPACE_GUARD = (
    "本会话带只读课程工作区：可以用 Read / Glob / Grep 按需查阅工作区文件（先看 INDEX.md）。"
    "严禁写文件、执行命令或联网搜索；从工作区查到的内容用「（第 X 讲 HH:MM）」或「（《资料名》第 P 页）」注明。"
)
_AUDIO_WORKSPACE_GUARD = (
    "本会话带只读课程工作区，且本消息附带了待处理的本地音频文件：请先调用 read_file 工具读取本消息中列出的全部音频文件，"
    "也可按需用 Read / Glob / Grep 查阅工作区文件（先看 INDEX.md）。"
    "严禁写文件、执行命令或联网搜索；从工作区查到的内容用「（第 X 讲 HH:MM）」或「（《资料名》第 P 页）」注明。"
)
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
# agy acp 会把执行器告警/错误包装成以 ⚠ 开头的 agent_message_chunk 下发；含下列特征的视为失败而非提示
_EXECUTOR_ERROR_HINT = re.compile(
    r"\berror\b|resource_exhausted|\bcode\s+\d{3}\b|quota|exhausted",
    re.IGNORECASE,
)


def _is_executor_error_warning(text: str) -> bool:
    return bool(
        _EXECUTOR_ERROR_HINT.search(text)
        or looks_content_blocked(text)
        or _AUTH_PATTERNS.search(text)
        or _QUOTA_PATTERNS.search(text)
    )


class AntigravityDriver:
    kind = "antigravity"

    def complete(
        self, resolved: ResolvedCommand, request: HarnessRequest, env: Mapping[str, str]
    ) -> HarnessResponse:
        profile = request.profile
        args = ["acp", "--include-default-customizations=false", "--disable-telemetry", "--sandbox"]

        session_ref: list[str] = []
        try:
            with tempfile.TemporaryDirectory(prefix="lec-agy-") as tmp_dir:
                return _run_acp_turn(resolved, args, tmp_dir, env, request, session_ref=session_ref)
        finally:
            # 只要拿到了 sessionId，无论成功还是拒答/配额/超时/协议错误都要清理临时会话
            if session_ref and profile.options.get("cleanup_conversation", True):
                _cleanup_conversation(resolved, session_ref[0], env)

    def list_models(
        self, resolved: ResolvedCommand, timeout_s: float, env: Mapping[str, str]
    ) -> list[str]:
        with tempfile.TemporaryDirectory(prefix="lec-agy-models-") as tmp_dir:
            try:
                proc = run_cli_process(resolved, ["models"], cwd=tmp_dir, env=env, timeout_s=timeout_s)
            except subprocess.TimeoutExpired as exc:
                raise LLMError(f"查询本机 Antigravity 可用型号超时（{timeout_s:g} 秒）") from exc
        if proc.returncode != 0:
            raise LLMError(f"查询本机 Antigravity 可用型号失败：{proc.stderr.strip() or proc.stdout.strip()[:200]}")
        return parse_agy_models(proc.stdout)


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


def _cleanup_conversation(resolved: ResolvedCommand, session_id: str, env: Mapping[str, str]) -> None:
    """串行清理 agy acp 落盘的临时会话记录；失败只记 debug 日志，不影响主结果。"""
    if not is_session_uuid(session_id):
        _LOG.debug("拒绝清理非 UUID 的 Antigravity 会话 id：%r", session_id)
        return
    with _CLEANUP_LOCK:
        try:
            with tempfile.TemporaryDirectory(prefix="lec-agy-clean-") as tmp_dir:
                run_cli_process(
                    resolved,
                    ["conversations", "clean", "--yes", session_id],
                    cwd=tmp_dir,
                    env=env,
                    timeout_s=_CLEANUP_TIMEOUT_S,
                )
        except Exception as exc:  # noqa: BLE001 —— 清理只是收尾，绝不让已成功的结果失败
            _LOG.debug("清理 Antigravity 临时会话 %s 失败：%s", session_id, exc)


def _split_model_and_effort(raw_model: str, available_models: set[str]) -> tuple[str, str | None]:
    model = raw_model.strip()
    if model in available_models:
        return model, None
    match = _EFFORT_SUFFIX.match(model)
    if match and (not available_models or match.group("base") in available_models):
        return match.group("base"), match.group("effort")
    return model, None


def _clamp_effort(target: str, available: list[str]) -> str | None:
    """将统一 effort（low/medium/high/xhigh/max）收敛到当前模型支持的最高档。"""
    mapped = "xhigh" if target == "max" else target
    if not available:
        return mapped if mapped in _EFFORT_ORDER else None
    if mapped in available:
        return mapped
    if mapped not in _EFFORT_ORDER:
        return available[-1]
    target_rank = _EFFORT_ORDER.index(mapped)
    candidates = [opt for opt in _EFFORT_ORDER if opt in available and _EFFORT_ORDER.index(opt) <= target_rank]
    return candidates[-1] if candidates else available[0]


def _option_values(config_options: list[dict[str, Any]], config_id: str) -> tuple[str | None, list[str]]:
    for opt in config_options:
        if opt.get("id") == config_id:
            current = opt.get("currentValue")
            values = [str(item["value"]) for item in opt.get("options") or () if isinstance(item, dict) and item.get("value")]
            return (str(current) if current else None), values
    return None, []


def _set_session_model(
    client: _AcpClient,
    profile: ModelProfile,
    session_id: str,
    target_model: str,
) -> list[dict[str, Any]]:
    """设置会话模型：优先 `session/set_model`（agy 1.5.21 推荐，参数 modelId），失败回退 `session/set_config_option`。

    返回服务端回传的最新 configOptions（没有则返回空列表）。两条路径都在单测中覆盖。
    """
    try:
        resp, _ = client.call("session/set_model", {"sessionId": session_id, "modelId": target_model})
        _check_rpc_error(resp, profile, client.stderr_text)
        updated = (resp.get("result") or {}).get("configOptions")
        if isinstance(updated, list):
            return updated
        return []
    except LLMError:
        # 旧版 agy 不支持 session/set_model：回退 set_config_option(configId=model)
        resp, _ = client.call(
            "session/set_config_option",
            {"sessionId": session_id, "configId": "model", "value": target_model},
        )
        _check_rpc_error(resp, profile, client.stderr_text)
        updated = (resp.get("result") or {}).get("configOptions")
        return updated if isinstance(updated, list) else []


def _audio_ext(mime_type: str) -> str:
    mime = mime_type.split(";", 1)[0].strip().lower()
    return _AUDIO_EXT.get(mime, ".mp3")


def _has_audio(parts: Any) -> bool:
    return any(isinstance(part, AudioPart) for part in parts)


def _build_prompt_blocks(request: HarnessRequest, *, audio_dir: Path | None = None) -> list[dict[str, Any]]:
    has_audio = _has_audio(request.parts)
    if has_audio and audio_dir is None:
        raise LLMError("Antigravity 驱动缺少音频临时目录")
    prefix_parts: list[str] = []
    if request.system and request.system.strip():
        prefix_parts.append(f"<system_instructions>\n{request.system.strip()}\n</system_instructions>")
    if bool(request.profile.options.get("workspace_access", False)):
        prefix_parts.append(_AUDIO_WORKSPACE_GUARD if has_audio else _WORKSPACE_GUARD)
    else:
        prefix_parts.append(_AUDIO_NO_TOOL_GUARD if has_audio else _NO_TOOL_GUARD)
    if request.schema is not None:
        prefix_parts.append(schema_instruction(request.schema))

    blocks: list[dict[str, Any]] = [{"type": "text", "text": "\n\n".join(prefix_parts)}]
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
            raise LLMError(f"Antigravity 驱动不支持 {type(part).__name__}")
    return blocks


@contextmanager
def _prepare_prompt_blocks(
    request: HarnessRequest, *, parent_dir: str | Path | None = None
) -> Iterator[list[dict[str, Any]]]:
    """构建 ACP prompt 块；含音频时把音频落盘到本轮临时目录供 agy read_file 读取，结束后清理。"""
    if not _has_audio(request.parts):
        yield _build_prompt_blocks(request)
        return
    base = str(parent_dir) if parent_dir is not None else None
    with tempfile.TemporaryDirectory(prefix="lec-agy-audio-", dir=base) as audio_tmp:
        yield _build_prompt_blocks(request, audio_dir=Path(audio_tmp))


def _parse_acp_usage(raw: Any) -> Usage:
    if not isinstance(raw, dict):
        return Usage()
    base_in = int(raw.get("inputTokens") or 0)
    cached_read = int(raw.get("cachedReadTokens") or 0)
    cached_write = int(raw.get("cachedWriteTokens") or 0)
    # agy 的 outputTokens 已包含 thoughtTokens（CodexHost acp-usage.ts 已核实）
    out = int(raw.get("outputTokens") or 0)
    return Usage(input_tokens=base_in + cached_read + cached_write, output_tokens=out, cache_read_tokens=cached_read)


class _AcpClient:
    """面向单次请求的极简 ACP JSON-RPC 2.0 同步客户端（Windows 管道安全超时）。"""

    def __init__(self, proc: subprocess.Popen[bytes], *, timeout_s: float, idle_s: float) -> None:
        self.proc = proc
        self.timeout_s = timeout_s
        self.idle_s = idle_s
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

    def send(self, payload: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            with self._send_lock:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
        except OSError as exc:
            raise LLMError(f"本机 Antigravity ACP 管道写入失败：{exc}（{self.stderr_text[:200]}）") from exc

    def call(
        self,
        method: str,
        params: dict[str, Any],
        *,
        collect_text: bool = False,
        warnings_out: list[str] | None = None,
        timeout_s: float | None = None,
        cancel_event: threading.Event | None = None,
        cancel_grace_s: float = 5.0,
    ) -> tuple[dict[str, Any], str]:
        self._next_id += 1
        req_id = self._next_id
        self.send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})

        # 每次调用独立计时，常驻会话可复用同一个客户端连续多轮
        deadline = time.monotonic() + (timeout_s if timeout_s is not None else self.timeout_s)
        cancel_at: float | None = None
        last_data = time.monotonic()
        chunks: list[str] = []
        while True:
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                raise TimeoutError(f"Antigravity ACP 调用 {method} 超时")
            # 取消兜底：session/cancel 发出后最多等 cancel_grace_s，无响应则抛 HarnessCancelled（调用方强杀进程）
            if cancel_event is not None and cancel_event.is_set():
                if cancel_at is None:
                    cancel_at = now
                if now - cancel_at > cancel_grace_s:
                    raise HarnessCancelled(f"Antigravity ACP 调用 {method} 在 {cancel_grace_s:g} 秒内未响应取消")
            if cancel_event is not None:
                # 常驻会话：短轮询以便及时响应取消；空闲判定由 last_data 维护，仍遵守 idle_s
                idle_left = self.idle_s - (now - last_data)
                wait_s = min(remaining, idle_left, 1.0)
            else:
                wait_s = min(remaining, self.idle_s)
            try:
                line = self._lines.get(timeout=wait_s)
            except queue.Empty:
                if cancel_event is not None:
                    if cancel_event.is_set():
                        continue  # 回到循环头部重新计算取消宽限，不按空闲超时误报
                    if time.monotonic() - last_data >= self.idle_s:
                        raise TimeoutError(f"Antigravity ACP 等待 {method} 响应超时") from None
                    continue
                raise TimeoutError(f"Antigravity ACP 等待 {method} 响应超时") from None
            last_data = time.monotonic()
            if line is None:
                raise RuntimeError(f"Antigravity ACP 进程意外退出：{self.stderr_text[:300]}")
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
                return msg, "".join(chunks)

            msg_method = msg.get("method")
            if msg_method == "session/update" and collect_text:
                update = (msg.get("params") or {}).get("update") or {}
                if update.get("sessionUpdate") == "agent_message_chunk":
                    content = update.get("content") or {}
                    chunk_text = content.get("text")
                    if content.get("type") == "text" and isinstance(chunk_text, str):
                        if chunk_text.lstrip().startswith("⚠"):
                            if warnings_out is not None:
                                warnings_out.append(chunk_text.strip())
                        else:
                            chunks.append(chunk_text)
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
    *,
    session_ref: list[str] | None = None,
) -> HarnessResponse:
    profile = request.profile
    proc = popen_command(
        resolved,
        args,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    client = _AcpClient(proc, timeout_s=profile.timeout_s, idle_s=profile.stream_idle_s)
    session_id: str | None = None
    try:
        init_resp, _ = client.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        _check_rpc_error(init_resp, profile, client.stderr_text)

        new_resp, _ = client.call("session/new", {"cwd": cwd, "mcpServers": []})
        _check_rpc_error(new_resp, profile, client.stderr_text)
        new_result = new_resp.get("result") or {}
        session_id = str(new_result.get("sessionId") or "")
        if not session_id:
            raise LLMError("本机 Antigravity ACP 未返回 sessionId")
        if session_ref is not None:
            session_ref.append(session_id)

        config_options: list[dict[str, Any]] = list(new_result.get("configOptions") or [])

        # 确保使用最严格的 default 权限模式（避免 accept-edits / auto 静默放行，也避免 plan 引导输出规划格式）
        current_mode, available_modes = _option_values(config_options, "mode")
        if current_mode and current_mode != "default" and "default" in available_modes:
            mode_resp, _ = client.call("session/set_mode", {"sessionId": session_id, "modeId": "default"})
            _check_rpc_error(mode_resp, profile, client.stderr_text)

        current_model, available_models = _option_values(config_options, "model")
        target_model, suffix_effort = _split_model_and_effort(profile.model, set(available_models))
        if target_model and target_model != current_model:
            config_options = _set_session_model(client, profile, session_id, target_model) or config_options

        desired_effort = request.effort if profile.supports_effort else None
        if desired_effort is None:
            desired_effort = suffix_effort  # type: ignore[assignment]
        if desired_effort is None and _has_audio(request.parts) and profile.supports_effort:
            desired_effort = "low"  # 音频转写/探测默认用低推理强度，避免消耗多余思考 token
        if desired_effort:
            current_thought, available_thoughts = _option_values(config_options, "thought_level")
            clamped = _clamp_effort(desired_effort, available_thoughts)
            if clamped and clamped != current_thought:
                thought_resp, _ = client.call(
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": "thought_level", "value": clamped},
                )
                _check_rpc_error(thought_resp, profile, client.stderr_text)

        warnings: list[str] = []
        with _prepare_prompt_blocks(request, parent_dir=cwd) as prompt_blocks:
            prompt_resp, text = client.call(
                "session/prompt",
                {"sessionId": session_id, "prompt": prompt_blocks},
                collect_text=True,
                warnings_out=warnings,
            )
        _check_rpc_error(prompt_resp, profile, client.stderr_text)

        result = prompt_resp.get("result") or {}
        usage = _parse_acp_usage(result.get("usage"))
        stop_reason = str(result.get("stopReason") or "")

        error_warnings: list[str] = []
        for warning in warnings:
            if _is_executor_error_warning(warning):
                error_warnings.append(warning)
            else:
                _LOG.debug("Antigravity ACP 执行器提示：%s", short_detail(warning))
        if error_warnings:
            raise classify_cli_error(profile, "\n".join(error_warnings), usage=usage)

        if stop_reason == "refusal":
            raise RefusalError(f"模型档案「{profile.name}」拒绝了这次请求", usage, "refusal")
        if stop_reason in ("max_tokens", "length"):
            raise LLMError(
                f"输出达到上限（{request.max_tokens} token）被截断，请调大模型档案「{profile.name}」的 max_output",
                usage,
            )
        if stop_reason == "cancelled":
            raise LLMError(f"模型档案「{profile.name}」的请求被取消", usage)
        if not text.strip():
            raise EmptyResponseError(f"模型档案「{profile.name}」没有返回可用内容", usage)

        # 礼貌关闭会话并等待进程自行退出
        try:
            client.send({"jsonrpc": "2.0", "id": 9999, "method": "session/close", "params": {"sessionId": session_id}})
            if proc.stdin is not None:
                proc.stdin.close()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001 —— 下面 finally 会兜底强杀进程树
            pass
        return HarnessResponse(text=text, usage=usage)
    except TimeoutError as exc:
        raise LLMError(
            f"本机 Antigravity 请求超时（上限 {profile.timeout_s:g} 秒），已终止子进程"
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
    if isinstance(err, dict):
        message = str(err.get("message") or err)
        data = err.get("data")
        detail = f"{message} {data}".strip() if data else message
    else:
        detail = str(err)
    if stderr_text:
        detail = f"{detail} | {stderr_text}"
    raise classify_cli_error(profile, detail)
