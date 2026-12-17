"""Codex 本机 Harness 驱动：通过 `codex exec --json --ephemeral` 执行单轮无状态推理。

设计要点与已知限制（基于 codex-cli 0.171.0-alpha.13.2 实测）：
- 文本输入经 stdin（末尾参数 `-`）传入，规避 Windows 命令行长度上限；
- 系统提示词写入临时文件并经 `-c model_instructions_file="..."` 替换（实测可完整替换内置 21.7KB 代理指令）；
- 结构化输出支持 `--output-schema <临时文件>`（复用 openai SDK 的 strict schema 转换）；
- 图片输入写入当前隔离临时目录并经多个 `-i <路径>` 传入，结束后自动清理；
- `isolate_user_config=true` 时每次调用在临时目录下建独立 CODEX_HOME：只复制源目录 auth.json 和
  config.toml 的 model_provider / model_providers 两段（有 profile 时提升其 model_provider），
  不复制 mcp_servers、profiles、AGENTS.md，也不回写 auth.json；源目录没有 auth.json 时明确报错，
  不静默回落到未隔离；
- 未开启隔离时仍可使用 `ignore_user_config=true` 传 `--ignore-user-config` 忽略用户配置。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import tomlkit
from openai.lib._parsing._completions import type_to_response_format_param

from ..base import (
    EmptyResponseError,
    ImagePart,
    LLMError,
    RefusalError,
    TextPart,
    Usage,
    effective_structured,
    schema_instruction,
)
from . import HarnessRequest, HarnessResponse, classify_cli_error, truncated_error
from .discovery import ResolvedCommand
from .guards import harness_guard
from .process import run_cli_process

_IMAGE_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def _codex_source_home(
    profile: Any = None, env: Mapping[str, str] | None = None
) -> Path:
    """源 CODEX_HOME：运行时以传入 env 为准，卡片预检用档案 env / 当前进程环境，否则 ~/.codex。"""
    raw = ""
    for source in (env,):
        if source is not None:
            for key, value in source.items():
                if str(key).upper() == "CODEX_HOME":
                    raw = str(value or "").strip()
                    break
        if raw:
            break
    if not raw and profile is not None:
        options = getattr(profile, "options", None)
        extra = options.get("env") if isinstance(options, Mapping) else None
        if isinstance(extra, Mapping):
            for key, value in extra.items():
                if str(key).upper() == "CODEX_HOME":
                    raw = str(value or "").strip()
                    break
    if not raw:
        raw = str(os.environ.get("CODEX_HOME") or "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".codex"


def _isolation_enabled(profile: Any) -> bool:
    return bool(getattr(profile, "isolate_user_config", False))


def _config_problem_text(path: Path, exc: Exception) -> str:
    detail = " ".join(str(exc).split())[:200]
    return (
        f"源配置 {path} 解析失败：{detail}。"
        "请修复 config.toml，或在卡片上关闭『隔离本机 Codex 配置』"
    )


def _source_config_problem(
    source_home: Path, *, include_providers: bool = True
) -> str | None:
    if not include_providers:
        return None
    path = source_home / "config.toml"
    if not path.is_file():
        return None
    try:
        tomlkit.parse(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 —— 解析失败要明确上报，不能静默降级
        return _config_problem_text(path, exc)
    return None


def _parse_source_config(source_home: Path) -> Any | None:
    path = source_home / "config.toml"
    if not path.is_file():
        return None
    try:
        return tomlkit.parse(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise LLMError(_config_problem_text(path, exc)) from exc


def _codex_isolation_problem(profile: Any, env: Mapping[str, str] | None = None) -> str | None:
    if getattr(profile, "harness_kind", "") != "codex" or not _isolation_enabled(profile):
        return None
    source_home = _codex_source_home(profile, env)
    if not (source_home / "auth.json").is_file():
        return (
            f"源目录没有 auth.json（{source_home}），调用会报错。"
            "请先运行 `codex login`，或在卡片上关闭『隔离本机 Codex 配置』"
        )
    include_providers = not bool(getattr(profile, "ignore_user_config", False))
    config_problem = _source_config_problem(source_home, include_providers=include_providers)
    if config_problem:
        return config_problem
    return None


def codex_isolation_problem(profile: Any) -> str | None:
    """隔离本机 Codex 配置的预检；返回不能隔离的原因，None 表示可用。运行时与设置页卡片共用。"""
    return _codex_isolation_problem(profile)


def _isolated_config_text(source_home: Path, *, include_providers: bool) -> str:
    """只抄顶层 model_provider 与 model_providers；存在 profile 时把其 model_provider 提到顶层。"""
    doc = tomlkit.document()
    if include_providers:
        source = _parse_source_config(source_home)
        if source is not None:
            for key in ("model_provider", "model_providers"):
                if key in source:
                    doc[key] = source[key]
            profile_name = source.get("profile")
            profiles = source.get("profiles")
            if isinstance(profile_name, str) and profile_name.strip() and isinstance(profiles, Mapping):
                selected = profiles.get(profile_name.strip())
                if isinstance(selected, Mapping) and "model_provider" in selected:
                    doc["model_provider"] = selected["model_provider"]
    return tomlkit.dumps(doc)


def _prepare_isolated_home(
    profile: Any, env: Mapping[str, str], tmp_path: Path
) -> tuple[Path, Path]:
    """在临时目录建独立 CODEX_HOME，返回（目录, 需要事后删除的 auth.json 副本路径）。"""
    source_home = _codex_source_home(profile, env)
    isolated = tmp_path / "codex-home"
    isolated.mkdir()
    auth_copy = isolated / "auth.json"
    shutil.copyfile(source_home / "auth.json", auth_copy)
    include_providers = not bool(getattr(profile, "ignore_user_config", False))
    (isolated / "config.toml").write_text(
        _isolated_config_text(source_home, include_providers=include_providers), encoding="utf-8"
    )
    return isolated, auth_copy


def _preflight_isolation(profile: Any, env: Mapping[str, str] | None = None) -> None:
    if not _isolation_enabled(profile):
        return
    problem = _codex_isolation_problem(profile, env)
    if problem:
        raise LLMError(f"Codex 隔离未生效：{problem}")


def _build_call_env(
    profile: Any, env: Mapping[str, str], tmp_path: Path
) -> tuple[dict[str, str], Path | None]:
    """complete() 与 list_models() 共用：按隔离开关构造子进程环境与需要事后删除的凭据副本。"""
    call_env = dict(env)
    if not _isolation_enabled(profile):
        return call_env, None
    _preflight_isolation(profile, env)
    isolated_home, auth_copy = _prepare_isolated_home(profile, env, tmp_path)
    call_env["CODEX_HOME"] = str(isolated_home)
    return call_env, auth_copy


def _cleanup_auth_copy(auth_copy: Path | None) -> None:
    if auth_copy is None:
        return
    try:
        auth_copy.unlink(missing_ok=True)
    except OSError:
        pass


class CodexDriver:
    kind = "codex"

    def complete(
        self, resolved: ResolvedCommand, request: HarnessRequest, env: Mapping[str, str]
    ) -> HarnessResponse:
        profile = request.profile
        use_native_schema = request.schema is not None and effective_structured(profile) == "native"
        isolate = _isolation_enabled(profile)
        _preflight_isolation(profile, env)

        system_parts = [harness_guard("none")]
        if request.system and request.system.strip():
            system_parts.append(request.system.strip())
        if request.schema is not None and not use_native_schema:
            system_parts.append(schema_instruction(request.schema))

        with tempfile.TemporaryDirectory(prefix="lec-codex-", ignore_cleanup_errors=True) as tmp_dir:
            tmp_path = Path(tmp_dir)
            call_env, auth_copy = _build_call_env(profile, env, tmp_path)
            try:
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
                if not isolate and profile.options.get("ignore_user_config", False):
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
                        env=call_env,
                        stdin_text="\n\n".join(prompt_chunks),
                        timeout_s=profile.timeout_s,
                        cancel=request.cancel,
                    )
                except subprocess.TimeoutExpired as exc:
                    raise LLMError(
                        f"本机 Codex 请求超过 {profile.timeout_s:g} 秒超时，已终止子进程"
                    ) from exc
            finally:
                # 临时目录被占用时仍有兜底：单独删除凭据副本，避免 auth.json 留在 %TEMP%
                _cleanup_auth_copy(auth_copy)

        return _parse_jsonl_output(proc.stdout, proc.stderr, proc.returncode, request)

    def list_models(
        self,
        resolved: ResolvedCommand,
        timeout_s: float,
        env: Mapping[str, str],
        profile: Any = None,
    ) -> list[str]:
        if profile is not None:
            _preflight_isolation(profile, env)
        with tempfile.TemporaryDirectory(
            prefix="lec-codex-models-", ignore_cleanup_errors=True
        ) as tmp_dir:
            tmp_path = Path(tmp_dir)
            if profile is not None:
                call_env, auth_copy = _build_call_env(profile, env, tmp_path)
            else:
                call_env, auth_copy = dict(env), None
            try:
                proc = run_cli_process(
                    resolved, ["debug", "models"], cwd=tmp_path, env=call_env, timeout_s=timeout_s
                )
            except subprocess.TimeoutExpired as exc:
                raise LLMError(f"查询本机 Codex 可用型号超时（{timeout_s:g} 秒）") from exc
            finally:
                _cleanup_auth_copy(auth_copy)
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
