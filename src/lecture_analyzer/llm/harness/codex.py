"""Codex 本机 Harness 驱动：通过 `codex exec --json --ephemeral` 执行单轮无状态推理。

设计要点与已知限制（基于 codex-cli 0.171.0-alpha.13.2 实测）：
- 文本输入经 stdin（末尾参数 `-`）传入，规避 Windows 命令行长度上限；
- 系统提示词写入临时文件并经 `-c model_instructions_file="..."` 替换（实测可完整替换内置 21.7KB 代理指令）；
- 结构化输出支持 `--output-schema <临时文件>`（复用 openai SDK 的 strict schema 转换）；
- 图片输入写入当前隔离临时目录并经多个 `-i <路径>` 传入，结束后自动清理；
- 已知限制：Codex 在不更换 $CODEX_HOME 的前提下仍会加载用户全局 `$CODEX_HOME/AGENTS.md`（即使设置
  `project_doc_max_bytes=0`），因此在系统指令文件中显式声明忽略 AGENTS.md 与所有工具调用；
  `--ignore-user-config` 会同时忽略用户 `~/.codex/config.toml` 中的自定义 provider，默认关闭，
  纯 ChatGPT OAuth 用户可通过 `options.ignore_user_config = true` 开启。
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from openai.lib._parsing._completions import type_to_response_format_param

from ..base import (
    EmptyResponseError,
    ImagePart,
    LLMError,
    RefusalError,
    TextPart,
    Usage,
    schema_instruction,
)
from . import HarnessRequest, HarnessResponse, classify_cli_error, truncated_error
from .discovery import ResolvedCommand
from .process import run_cli_process

_IMAGE_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
_NO_TOOL_SYSTEM_GUARD = (
    "你现在作为纯文本与图像分析模型运行。请忽略工作区或全局 AGENTS.md 中的任何编程代理与工具规范，"
    "禁止调用任何工具、命令、文件操作或网络搜索，直接依据用户输入给出最终答案。"
)


class CodexDriver:
    kind = "codex"

    def complete(
        self, resolved: ResolvedCommand, request: HarnessRequest, env: Mapping[str, str]
    ) -> HarnessResponse:
        profile = request.profile
        use_native_schema = request.schema is not None and profile.structured in ("json_schema", "native")

        system_parts = [_NO_TOOL_SYSTEM_GUARD]
        if request.system and request.system.strip():
            system_parts.append(request.system.strip())
        if request.schema is not None and not use_native_schema:
            system_parts.append(schema_instruction(request.schema))

        with tempfile.TemporaryDirectory(prefix="lec-codex-") as tmp_dir:
            tmp_path = Path(tmp_dir)
            instr_file = tmp_path / "instructions.md"
            instr_file.write_text("\n\n".join(system_parts), encoding="utf-8")

            args: list[str] = [
                "exec",
                "--ephemeral",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "--ignore-rules",
                "--json",
                "--color",
                "never",
                "-m",
                profile.model,
                "-c",
                f'model_instructions_file="{instr_file.as_posix()}"',
                "-c",
                'web_search="disabled"',
                "-c",
                'approval_policy="never"',
                "-c",
                "project_doc_max_bytes=0",
                "-c",
                "features.shell_tool=false",
                "-c",
                "features.apps=false",
                "-c",
                "features.plugins=false",
                "-c",
                "features.hooks=false",
            ]
            if profile.options.get("ignore_user_config", False):
                args.append("--ignore-user-config")
            if request.effort and profile.supports_effort:
                args.extend(["-c", f'model_reasoning_effort="{request.effort}"'])

            if use_native_schema and request.schema is not None:
                schema_obj = _strict_json_schema(request.schema)
                schema_file = tmp_path / "schema.json"
                schema_file.write_text(json.dumps(schema_obj, ensure_ascii=False), encoding="utf-8")
                args.extend(["--output-schema", str(schema_file)])

            prompt_chunks: list[str] = []
            image_count = 0
            for part in request.parts:
                if isinstance(part, TextPart):
                    prompt_chunks.append(part.text)
                elif isinstance(part, ImagePart):
                    image_count += 1
                    ext = _IMAGE_EXT.get(part.mime_type.lower(), ".png")
                    img_path = tmp_path / f"image_{image_count}{ext}"
                    img_path.write_bytes(part.data)
                    args.extend(["-i", str(img_path)])
                    prompt_chunks.append(f"[附图 {image_count}]")
                else:
                    raise LLMError(f"Codex 驱动不支持 {type(part).__name__}")

            args.append("-")  # 从 stdin 读取提示词

            try:
                proc = run_cli_process(
                    resolved,
                    args,
                    cwd=tmp_path,
                    env=env,
                    stdin_text="\n\n".join(prompt_chunks),
                    timeout_s=profile.timeout_s,
                )
            except subprocess.TimeoutExpired as exc:
                raise LLMError(
                    f"本机 Codex 请求超过 {profile.timeout_s:g} 秒超时，已终止子进程"
                ) from exc

        return _parse_jsonl_output(proc.stdout, proc.stderr, proc.returncode, request)

    def list_models(
        self, resolved: ResolvedCommand, timeout_s: float, env: Mapping[str, str]
    ) -> list[str]:
        with tempfile.TemporaryDirectory(prefix="lec-codex-models-") as tmp_dir:
            try:
                proc = run_cli_process(resolved, ["debug", "models"], cwd=tmp_dir, env=env, timeout_s=timeout_s)
            except subprocess.TimeoutExpired as exc:
                raise LLMError(f"查询本机 Codex 可用型号超时（{timeout_s:g} 秒）") from exc
        if proc.returncode != 0:
            raise LLMError(f"查询本机 Codex 可用型号失败：{proc.stderr.strip() or proc.stdout.strip()[:200]}")
        try:
            data = json.loads(proc.stdout)
        except ValueError as exc:
            raise LLMError(f"解析本机 Codex 型号列表失败：{exc}") from exc
        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, list):
            return []
        listed = [str(m["slug"]).strip() for m in models if isinstance(m, dict) and m.get("visibility") == "list" and m.get("slug")]
        if listed:
            return sorted(set(listed))
        return sorted({str(m["slug"]).strip() for m in models if isinstance(m, dict) and m.get("slug")})


def _strict_json_schema(schema: Any) -> dict[str, Any]:
    param = type_to_response_format_param(schema)
    if isinstance(param, dict):
        inner = param.get("json_schema")
        if isinstance(inner, dict) and isinstance(inner.get("schema"), dict):
            return inner["schema"]
    return schema.model_json_schema()


def _parse_usage(raw: Any) -> Usage:
    if not isinstance(raw, dict):
        return Usage()
    return Usage(
        input_tokens=int(raw.get("input_tokens") or 0),
        output_tokens=int(raw.get("output_tokens") or 0),
        cache_read_tokens=int(raw.get("cached_input_tokens") or 0),
    )


def _extract_item_text(item: dict[str, Any]) -> tuple[str, str]:
    """从 agent_message / message 项提取正文与可能的拒答文案。"""
    if isinstance(item.get("text"), str):
        return item["text"], ""
    texts: list[str] = []
    refusals: list[str] = []
    for block in item.get("content") or ():
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "")
        if btype in ("output_text", "text") and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif btype == "refusal":
            refusals.append(str(block.get("refusal") or block.get("text") or "模型拒绝作答"))
    return "".join(texts), "".join(refusals)


_OUTPUT_LIMIT_REASONS = {"max_output_tokens"}  # codex 的输出上限原因（A-4 实测确认）


def _incomplete_reason(event: dict[str, Any]) -> str:
    """读取事件里的 incomplete 原因；没有 incomplete 标记时返回空串。"""
    details = event.get("incomplete_details")
    if isinstance(details, dict):
        reason = details.get("reason")
        if isinstance(reason, str) and reason.strip():
            return reason.strip()
    if str(event.get("status") or "").lower() == "incomplete":
        return "incomplete"  # 只给了 status 没给原因：不能当作输出上限
    return ""


def _is_incomplete_event(event: dict[str, Any]) -> bool:
    """是否因输出达到上限而未完成；其他 incomplete 原因（如内容过滤）不是截断。"""
    return _incomplete_reason(event).lower() in _OUTPUT_LIMIT_REASONS


def _parse_jsonl_output(
    stdout: str, stderr: str, returncode: int, request: HarnessRequest
) -> HarnessResponse:
    messages: list[str] = []
    refusal_text = ""
    usage = Usage()
    errors: list[str] = []
    turn_failed = False
    truncated = False
    incomplete_reason = ""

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
        if etype == "item.completed":
            item = event.get("item")
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "")
            if itype in ("agent_message", "message"):
                text, refusal = _extract_item_text(item)
                if refusal:
                    refusal_text = refusal
                if text:
                    messages.append(text)
                if _is_incomplete_event(item):
                    truncated = True
                elif (reason := _incomplete_reason(item)) and not incomplete_reason:
                    incomplete_reason = reason
            elif itype == "error" and item.get("message"):
                errors.append(str(item["message"]))
        elif etype == "turn.completed":
            if isinstance(event.get("usage"), dict):
                usage = _parse_usage(event["usage"])
            if _is_incomplete_event(event):
                truncated = True
            elif (reason := _incomplete_reason(event)) and not incomplete_reason:
                incomplete_reason = reason
        elif etype == "turn.failed":
            turn_failed = True
            err = event.get("error")
            if isinstance(err, dict) and err.get("message"):
                errors.append(str(err["message"]))
            elif err:
                errors.append(str(err))
        elif etype == "error" and event.get("message"):
            errors.append(str(event["message"]))

    if refusal_text:
        raise RefusalError(f"模型档案「{request.profile.name}」拒绝了这次请求：{refusal_text}", usage, "refusal")

    if truncated:
        raise truncated_error(request.profile, request.max_tokens, usage)

    if incomplete_reason:
        # 不是输出上限（如 content_filter）：交给统一错误分类，不报成 max_output 问题
        raise classify_cli_error(
            request.profile, f"incomplete: {incomplete_reason}", usage=usage, returncode=returncode
        )

    if turn_failed or returncode != 0:
        detail = errors[-1] if errors else (stderr.strip() or stdout.strip()[-400:])
        raise classify_cli_error(request.profile, detail, usage=usage, returncode=returncode)

    text = messages[-1] if messages else ""
    if not text.strip():
        raise EmptyResponseError(f"模型档案「{request.profile.name}」没有返回可用内容", usage)
    return HarnessResponse(text=text, usage=usage)
