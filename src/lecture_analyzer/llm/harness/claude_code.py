"""Claude Code 本机 Harness 驱动：通过非交互 stream-json 双向管道调用 claude.exe。

隔离策略（已在 Claude Code 2.1.318 实测验证）：
- `--safe-mode`：关闭全局 CLAUDE.md、skills、hooks、MCP、plugins、custom commands，同时保留 claude.ai OAuth 登录；
  注意不能用 `--bare`，`--bare` 会跳过 OAuth/keychain 并强制要求 ANTHROPIC_API_KEY；
- `--tools ""` + `--strict-mcp-config` + `--disable-slash-commands` + `--permission-prompts none`：
  禁用所有内置读写/命令工具与外部 MCP（带 `--json-schema` 时 CLI 仅自动挂载内部虚拟工具 StructuredOutput）；
- `--no-session-persistence`：不在磁盘留下历史会话；
- `--system-prompt-file <临时文件>`：完整替换默认系统提示词且规避 Windows 命令行长度上限。
  注：`--system-prompt-file` 在 `claude --help` 中未单独列项（仅在 `--bare` 描述里以 `--system-prompt[-file]` 提及），
  已在 Claude Code 2.1.318 实测可用。
"""

from __future__ import annotations

import base64
import json
import subprocess
import tempfile
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from ..base import (
    EmptyResponseError,
    ImagePart,
    LLMError,
    Part,
    RefusalError,
    TextPart,
    Usage,
    effective_structured,
    schema_instruction,
)
from . import HarnessRequest, HarnessResponse, classify_cli_error, quota_error, truncated_error
from .discovery import ResolvedCommand
from .guards import harness_guard
from .process import run_cli_process

# 内联 --json-schema 的安全长度上限（字符）；超过时自动退回 prompt 注入，规避 Windows 命令行长度限制
_MAX_INLINE_SCHEMA_CHARS = 8_000


class ClaudeCodeDriver:
    kind = "claude-code"

    def complete(
        self, resolved: ResolvedCommand, request: HarnessRequest, env: Mapping[str, str]
    ) -> HarnessResponse:
        profile = request.profile
        use_native_schema = False
        schema_json = ""
        if request.schema is not None and effective_structured(profile) == "native":
            schema_json = json.dumps(
                request.schema.model_json_schema(), ensure_ascii=False, separators=(",", ":")
            )
            # 经 cmd.exe 包装的自定义 .cmd 受 8191 字符命令行上限约束（转义后还会膨胀），仅原生可执行文件内联 --json-schema
            use_native_schema = (not resolved.is_batch) and len(schema_json) <= _MAX_INLINE_SCHEMA_CHARS

        guard = harness_guard(
            "none", "StructuredOutput" if use_native_schema else None
        )
        system_text = guard
        if request.system and request.system.strip():
            system_text = f"{system_text}\n\n{request.system.strip()}"
        if request.schema is not None and not use_native_schema:
            system_text = f"{system_text}\n\n{schema_instruction(request.schema)}"

        call_env = dict(env)
        if request.max_tokens > 0:
            # Claude Code CLI 通过环境变量接收最大输出 token 预算（已在 2.1.318 二进制确认支持）
            call_env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(request.max_tokens)

        stdin_payload = _build_stdin_message(request.parts)

        with tempfile.TemporaryDirectory(prefix="lec-claude-") as tmp_dir:
            sys_file = Path(tmp_dir) / "system.txt"
            sys_file.write_text(system_text, encoding="utf-8")

            args: list[str] = [
                "-p",
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--verbose",
                "--model",
                profile.model,
                "--tools",
                "",
                "--safe-mode",
                "--strict-mcp-config",
                "--disable-slash-commands",
                "--no-session-persistence",
                "--permission-prompts",
                "none",
                "--system-prompt-file",
                str(sys_file),
            ]
            if request.effort and profile.supports_effort:
                args.extend(["--effort", request.effort])
            if use_native_schema:
                args.extend(["--json-schema", schema_json])

            try:
                proc = run_cli_process(
                    resolved,
                    args,
                    cwd=tmp_dir,
                    env=call_env,
                    stdin_text=stdin_payload,
                    timeout_s=profile.timeout_s,
                    cancel=request.cancel,
                )
            except subprocess.TimeoutExpired as exc:
                raise LLMError(
                    f"本机 Claude Code 请求超过 {profile.timeout_s:g} 秒超时，已终止子进程"
                ) from exc

        return _parse_stream_output(proc.stdout, proc.stderr, proc.returncode, request)

    def list_models(
        self,
        resolved: ResolvedCommand,
        timeout_s: float,
        env: Mapping[str, str],
        profile: Any = None,
    ) -> list[str]:
        raise NotImplementedError(
            "Claude Code CLI 暂不支持免推理查询可用型号，请直接填写 opus / sonnet / haiku 或完整型号名"
        )


def _to_block(part: Part) -> dict[str, Any]:
    if isinstance(part, TextPart):
        return {"type": "text", "text": part.text}
    if isinstance(part, ImagePart):
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": part.mime_type,
                "data": base64.standard_b64encode(part.data).decode("ascii"),
            },
        }
    raise LLMError(f"Claude Code 驱动不支持 {type(part).__name__}")


def _build_stdin_message(parts: Any) -> str:
    message = {
        "type": "user",
        "message": {"role": "user", "content": [_to_block(part) for part in parts]},
    }
    return json.dumps(message, ensure_ascii=False) + "\n"


def _format_reset_ts(raw: Any) -> str:
    if isinstance(raw, (int, float)) and raw > 0:
        try:
            return datetime.fromtimestamp(raw).strftime("%Y-%m-%d %H:%M")
        except (OSError, OverflowError, ValueError):
            return str(raw)
    return str(raw).strip() if raw else ""


def _parse_usage(raw: Any) -> Usage:
    if not isinstance(raw, dict):
        return Usage()
    base_in = int(raw.get("input_tokens") or 0)
    cache_read = int(raw.get("cache_read_input_tokens") or 0)
    cache_write = int(raw.get("cache_creation_input_tokens") or 0)
    out = int(raw.get("output_tokens") or 0)
    return Usage(input_tokens=base_in + cache_read + cache_write, output_tokens=out, cache_read_tokens=cache_read)


def _fallback_hint(request: HarnessRequest) -> str:
    if request.profile.fallback_profile is not None:
        return ""
    return '；这类拒答与型号有关，可在 config.toml 里给这个档案加 options.fallback = "档案名"'


def _parse_stream_output(
    stdout: str, stderr: str, returncode: int, request: HarnessRequest
) -> HarnessResponse:
    assistant_texts: list[str] = []
    structured_tool_input: Any = None
    last_stop_reason: str | None = None
    last_stop_category = ""
    last_assistant_usage: Usage | None = None
    result_event: dict[str, Any] | None = None
    rate_limit_rejected = False
    rate_limit_reset = ""

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue

        etype = event.get("type")
        if etype == "rate_limit_event":
            info = event.get("rate_limit_info")
            if isinstance(info, dict) and str(info.get("status", "")).lower() == "rejected":
                rate_limit_rejected = True
                rate_limit_reset = _format_reset_ts(info.get("resetsAt"))
        elif etype == "assistant":
            msg = event.get("message")
            if not isinstance(msg, dict):
                continue
            if msg.get("stop_reason"):
                last_stop_reason = str(msg["stop_reason"])
            details = msg.get("stop_details")
            if isinstance(details, dict) and details.get("category"):
                last_stop_category = str(details["category"])
            if isinstance(msg.get("usage"), dict):
                last_assistant_usage = _parse_usage(msg["usage"])
            for block in msg.get("content") or ():
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    assistant_texts.append(block["text"])
                elif block.get("type") == "tool_use" and block.get("name") == "StructuredOutput":
                    structured_tool_input = block.get("input")
        elif etype == "result":
            result_event = event

    usage = _parse_usage((result_event or {}).get("usage"))
    if usage == Usage() and last_assistant_usage is not None:
        usage = last_assistant_usage

    stop_reason = str((result_event or {}).get("stop_reason") or last_stop_reason or "")
    subtype = str((result_event or {}).get("subtype") or "")
    is_error = bool((result_event or {}).get("is_error"))

    if stop_reason == "refusal":
        raise RefusalError(
            f"Claude 拒绝了这次请求（类别：{last_stop_category or '未知'}）{_fallback_hint(request)}",
            usage,
            last_stop_category,
        )

    if stop_reason == "max_tokens" or subtype == "error_max_tokens":
        raise truncated_error(request.profile, request.max_tokens, usage)

    error_detail = _collect_error_detail(result_event, stderr, stdout)
    if rate_limit_rejected and (is_error or returncode != 0):
        raise quota_error(request.profile, error_detail, usage=usage, reset_at=rate_limit_reset)

    if is_error or returncode != 0:
        raise classify_cli_error(request.profile, error_detail, usage=usage, returncode=returncode)

    text = _extract_text(result_event, structured_tool_input, assistant_texts, wants_schema=request.schema is not None)
    if not text.strip():
        if rate_limit_rejected:
            raise quota_error(request.profile, error_detail, usage=usage, reset_at=rate_limit_reset)
        raise EmptyResponseError(f"模型档案「{request.profile.name}」没有返回可用内容", usage)
    return HarnessResponse(text=text, usage=usage)


def _collect_error_detail(result_event: dict[str, Any] | None, stderr: str, stdout: str) -> str:
    parts: list[str] = []
    if result_event:
        errors = result_event.get("errors")
        if isinstance(errors, list):
            parts.extend(str(item) for item in errors if item)
        res = result_event.get("result")
        if isinstance(res, str) and res.strip():
            parts.append(res.strip())
    if stderr.strip():
        parts.append(stderr.strip())
    if not parts and stdout.strip():
        parts.append(stdout.strip()[-400:])
    return " | ".join(parts)


def _extract_text(
    result_event: dict[str, Any] | None,
    structured_tool_input: Any,
    assistant_texts: list[str],
    *,
    wants_schema: bool,
) -> str:
    if wants_schema:
        structured = (result_event or {}).get("structured_output")
        if structured is not None:
            return structured if isinstance(structured, str) else json.dumps(structured, ensure_ascii=False)
        if structured_tool_input is not None:
            return (
                structured_tool_input
                if isinstance(structured_tool_input, str)
                else json.dumps(structured_tool_input, ensure_ascii=False)
            )
    if result_event and isinstance(result_event.get("result"), str) and result_event["result"].strip():
        return result_event["result"]
    return "".join(assistant_texts)
