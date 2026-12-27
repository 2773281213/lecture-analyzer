"""设置页：一行一件事。谁来帮你整理、书架、备份和求助、少用的。
第一次使用时（?welcome=1）顶上有一段引导，「加一个」自动展开。

- 密钥只显示"已设置 / 来源"，从不回显；保存时存进 Windows 凭据管理器（config_edit.save_key）；
- config.toml 的修改保留注释（config_edit.py）；改完重新读取配置，后台任务的子进程每次都重新读取；
- 取值不对时在页面顶部提示，不改动任何文件。
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shlex
import tomllib
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from .. import __version__, backup as backup_store, community, config_edit, dataflow
from ..apphome import sync_warning
from ..asr.models import QWEN3_REPOS, cache_root, model_status
from ..config import (
    STEP_REQUIREMENTS,
    AppConfig,
    ConfigError,
    _missing_capabilities,
    fallback_chain,
    field_sources,
)
from ..credentials import check_name, delete_secret
from ..doctor import BundleError, bundle_bytes, run_doctor
from ..llm import HarnessChannel, ModelProfile, presets as llm_presets, probe_cache
from ..llm.base import structured_choices
from ..llm.error_hints import Issue, diagnose, diagnose_base_url
from ..llm.probe import (
    CapabilityResult,
    check_capabilities,
    list_remote_models,
    ping_detailed,
    short_error,
    short_error_for_target,
)
from ..pipeline.memory import max_transcript_tokens
from . import views
from .forms import attachment_headers, enqueue, flash, int_field, library_of, read_form, redirect
from .manage_courses import LOCAL_ASR
from .model_select import named_unready, profile_option_groups, shown_rows, target_titles

router = APIRouter()
_LOG = logging.getLogger(__name__)
SETTINGS_FORM_BYTES = 8 * 1024
MAX_KEY_CHARS = 400
_SLOW_HARNESS_STEPS = ("page_digest", "match", "qa_retrieve")
# 工作区访问风险分级（按 Harness 渠道类型；Codex 无状态、不显示）
_WORKSPACE_RISK = {
    "claude-code": ("低", "--restricted 只读沙箱，只能用 Read / Glob / Grep"),
    "antigravity": ("高", "文件工具不经权限确认、不受工作区目录限制"),
    "deepseek-harness": ("未验证", "客户端会拒绝全部权限请求，但能否限制目录取决于工具本身"),
    "custom-acp": ("未验证", "客户端会拒绝全部权限请求，但能否限制目录取决于工具本身"),
}
# 各渠道只读隔离状态行（Codex 由隔离开关动态生成）
_ISOLATION_STATUS = {
    "claude-code": "已隔离（--safe-mode、--strict-mcp-config）",
    "antigravity": "部分隔离（--include-default-customizations=false，作用域待实测）",
    "deepseek-harness": "取决于工具本身",
    "custom-acp": "取决于工具本身",
}


def _preset_usable_steps(kind: str) -> list[str]:
    """按 Harness 预设能力列出可兼容的步骤键。"""
    return [
        step
        for step in config_edit.STEP_LABELS
        if config_edit.harness_preset_step_problem(kind, step) is None
    ]


def _steps_checklist_items(
    cfg: AppConfig,
    *,
    usable_steps: set[str],
    default_checked: str = "unconfigured",
    slow_harness: bool = False,
) -> list[dict[str, Any]]:
    """构造步骤勾选清单的渲染项：不兼容步骤禁用并写明原因；默认按用途勾选。"""
    items: list[dict[str, Any]] = []
    for step, label in config_edit.STEP_LABELS.items():
        base = label.split("（")[0]
        reason = config_edit.step_requirement_reason(step)
        compatible = step in usable_steps
        checked = False
        if compatible:
            if default_checked == "all":
                checked = True
            else:
                current = cfg.steps.get(step, "")
                target = cfg._resolve_optional_target(current) if current else None
                checked = target is None or not target.is_configured
        text = base
        if reason:
            text += f"（{reason}）"
        if slow_harness and step in _SLOW_HARNESS_STEPS:
            text += "（本机冷启动约 2–5 秒/次）"
        items.append({
            "value": step,
            "label": text,
            "checked": checked,
            "disabled": not compatible,
        })
    return items


def _step_labels(steps: list[str]) -> str:
    return "、".join(config_edit.STEP_LABELS[s].split("（")[0] for s in steps)


def _step_selection_from_form(
    form: Any, *, require_one: bool = True
) -> tuple[list[str] | None, str | None]:
    """读取步骤勾选清单：无 steps_present 走旧客户端行为；空勾选按 require_one 决定报错或 []。"""
    if form.get("steps_present") != "1":
        return None, None
    raw = form.getlist("steps")
    selected = config_edit.normalize_step_selection(raw)
    if require_one and not selected:
        return None, "先勾选至少一件事"
    return selected, None


def _applied_steps_for_harness(
    kind: str, steps_arg: list[str] | None, apply_steps: bool
) -> tuple[list[str], list[str]]:
    """一键添加后实际切换/因能力跳过的步骤（兼容旧 apply_steps=1 的 extract + qa）。"""
    if steps_arg is not None:
        requested = steps_arg
    elif apply_steps:
        requested = ["extract", "qa"]
    else:
        requested = []
    skipped = [
        step for step in requested if config_edit.harness_preset_step_problem(kind, step)
    ]
    applied = [step for step in requested if step not in skipped]
    return applied, skipped


def _wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "").lower()


_BUILTIN_HARNESS_KINDS = ("claude-code", "antigravity", "deepseek-harness", "codex")


def _harness_cli_status() -> list[dict[str, Any]]:
    """离线探测四种内置 Harness CLI：是否检测到、文件名与添加表单的默认参数（不启动进程、不发请求）。"""
    from ..llm.harness.discovery import get_harness_spec, resolve_harness_command

    items: list[dict[str, Any]] = []
    for kind in _BUILTIN_HARNESS_KINDS:
        spec = get_harness_spec(kind)
        if spec is None:
            continue
        resolved = resolve_harness_command(kind)
        preset = config_edit.harness_preset(kind)
        display_name = spec.display_name
        if kind == "codex":
            display_name = f"{spec.display_name}（实验性 · 无状态只读）"
        items.append({
            "kind": kind,
            "display_name": display_name,
            "found": resolved is not None,
            "cli": resolved.filename if resolved else "",
            "default_model": str(preset["default_model"]),
            "usable_steps": ",".join(_preset_usable_steps(kind)),
            "login_hint": spec.login_hint,
        })
    return items


def _detected_harnesses(status: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """本机检测到的 Harness CLI（一键添加表单的选项）；未找到的结果不会进这里，也不缓存。"""
    rows = status if status is not None else _harness_cli_status()
    return [item for item in rows if item["found"]]


def _target_anchor(target: ModelProfile | HarnessChannel) -> str:
    """目标卡片的页面锚点：Harness 渠道用 harness-<name>，API 档案用 model-<name>。"""
    return f"harness-{target.name}" if isinstance(target, HarnessChannel) else f"model-{target.name}"


_CAP_LABELS = {"vision": "看图", "audio": "听录音", "structured": "结构化输出"}
# U-12：Issue.field → 卡片控件 id 后缀与界面标签（只做锚点映射，不在这里写诊断规则）
_FIELD_ANCHORS: dict[str, tuple[str, str]] = {
    "model": ("-f-model", "型号"),
    "base_url": ("-f-base_url", "接口地址"),
    "api_key_env": ("-f-key", "密钥"),
    "structured": ("-f-structured", "更多选项 › 结构化输出"),
    "vision": ("-f-vision", "更多选项 › 看图"),
    "audio": ("-f-audio", "更多选项 › 听录音"),
    "supports_effort": ("-f-supports_effort", "更多选项 › 能调想多久"),
    "max_output": ("-f-max_output", "更多选项 › 输出上限"),
    "max_context": ("-f-max_context", "更多选项 › 上下文上限"),
    "timeout_s": ("-f-timeout_s", "更多选项 › 超时秒数"),
    "fallback": ("-f-fallback", "备用模型"),
    "options.fallback": ("-f-fallback", "更多选项 › 备用模型"),
    "fallback_on_quota": ("-f-fallback_on_quota", "更多选项 › 额度用完换备用"),
    "max_concurrency": ("-f-max_concurrency", "更多选项 › 同时几个"),
    "options.stream": ("-f-stream", "更多选项 › 流式输出"),
    "options.include_usage": ("-f-include_usage", "更多选项 › 统计流式用量"),
    "options.max_tokens_param": ("-f-max_tokens_param", "更多选项 › 输出上限参数名"),
    "options.refusal_fallback": ("-f-refusal_fallback", "更多选项 › 被拒绝时换一个"),
}


def _field_href(target: ModelProfile | HarnessChannel, field: str) -> str:
    """Issue.field → 卡片控件锚点；字段为空或未映射时返回空串。"""
    mapped = _FIELD_ANCHORS.get(field)
    if mapped is None:
        return ""
    return f"#{_target_anchor(target)}{mapped[0]}"


def _fix_payload(target: ModelProfile | HarnessChannel, issue: Issue | None) -> dict[str, Any] | None:
    """U-12：把 Issue 转成页面用的 {text, href, label, suggested}；不自动改配置。"""
    if issue is None:
        return None
    href = _field_href(target, issue.field)
    mapped = _FIELD_ANCHORS.get(issue.field)
    suggested = issue.suggested
    if isinstance(suggested, bool):
        suggested = "true" if suggested else "false"
    elif suggested is not None:
        suggested = str(suggested)
    return {
        "text": issue.message,
        "href": href,
        "label": mapped[1] if href and mapped else "",
        "suggested": suggested,
    }


def _flash_link_for_issue(
    target: ModelProfile | HarnessChannel, issue: Issue | None
) -> dict[str, str] | None:
    """无 JS 的 flash 链接：带 ?open=adv，让服务端把高级区 details 渲染成 open。"""
    payload = _fix_payload(target, issue)
    if not payload or not payload["href"]:
        return None
    return {
        "href": f"/settings?open=adv{payload['href']}",
        "label": f"去改：{payload['label']}",
    }


def _flash_link_for_field(
    target: ModelProfile | HarnessChannel, field: str, *, open_advanced: bool = False
) -> dict[str, str] | None:
    href = _field_href(target, field)
    mapped = _FIELD_ANCHORS.get(field)
    if not href or mapped is None:
        return None
    return {
        "href": f"/settings{'?open=adv' if open_advanced else ''}{href}",
        "label": f"去改：{mapped[1]}",
    }


def _base_url_save_warning(
    target: ModelProfile | HarnessChannel,
) -> tuple[str, dict[str, str] | None]:
    """C-14：保存地址后给出静态诊断提示，但不改写 URL。"""
    if not isinstance(target, ModelProfile):
        return "", None
    issues = diagnose_base_url(target.adapter, target.request_url())
    if not issues:
        return "", None
    first = issues[0]
    text = f"；注意：{first.message}"
    if len(issues) > 1:
        text += "；" + "；".join(issue.message for issue in issues[1:])
    return text, _flash_link_for_field(target, first.field, open_advanced=False)


def _record_title(record: dict[str, Any] | None) -> str:
    if not isinstance(record, dict):
        return ""
    parts: list[str] = []
    checked = str(record.get("checked_at") or "")
    if checked:
        parts.append(f"测试时间：{checked}")
    ping = record.get("ping")
    if isinstance(ping, dict):
        detail = str(ping.get("detail") or "")
        match = re.search(r"\d+(?:\.\d+)?s", detail)
        if match:
            parts.append(f"耗时：{match.group(0)}")
    fingerprint = str(record.get("fingerprint") or "")
    if fingerprint:
        parts.append(f"指纹：{fingerprint[:8]}")
    cli_version = str(record.get("cli_version") or "")
    if cli_version:
        parts.append(f"CLI 版本：{cli_version}")
    return " · ".join(parts)


def status_for(
    row: dict[str, Any], record: dict[str, Any] | None, is_stale: bool
) -> dict[str, str]:
    """U-4 / D20：由静态就绪信息与探测缓存记录算出一个 chip（label / cls / title）。

    - 还没填密钥 / 没填型号 / 缺少接口地址 / 未找到 CLI；
    - API 前置：填了密钥，没测过（不用密钥，没测过）；Harness 前置：装了，没测过；
    - 探测记录：已过期 → 能力异常 → 能用 → 能连上 / 连不上；
    - 全部的能力都是 skipped 时不算「能用」，连接状态保持不变。
    """
    title = _record_title(record)
    if not row.get("ready"):
        if not str(row.get("model") or "").strip():
            reason = "还没填型号"
        elif row.get("missing_base_url"):
            reason = "还没填地址"
        elif row.get("key_invalid"):
            reason = "密钥的名字不合法"
        elif row.get("is_harness"):
            return {"label": _plain_issue(str(row.get("auth_issue") or "电脑上没找到这个工具")), "cls": "state-failed", "title": title}
        else:
            reason = "还没填密钥"
        return {"label": reason, "cls": "state-failed", "title": title}

    if isinstance(record, dict):
        if is_stale:
            return {"label": "设置改过，要重新测", "cls": "state-stale", "title": title}
        failed = probe_cache.capability_failed(record)
        if failed:
            labels = "、".join(_CAP_LABELS.get(key, key) for key in failed)
            return {"label": f"测了不行：{labels}", "cls": "state-failed", "title": title}
        if probe_cache.capability_verified(record):
            return {"label": "能用", "cls": "state-done", "title": title}
        ping = record.get("ping")
        ping_status = str(ping.get("status") or "") if isinstance(ping, dict) else ""
        if ping_status == "ok":
            return {"label": "能连上", "cls": "state-done", "title": title}
        if ping_status in ("failed", "inconclusive"):
            label = "连不上" if ping_status == "failed" else "没测出来"
            cls = "state-failed" if ping_status == "failed" else "state-stale"
            return {"label": label, "cls": cls, "title": title}

    if row.get("is_harness"):
        return {"label": "装了，没测过", "cls": "state-pending", "title": title}
    key_source = str(row.get("key_source") or "")
    if "本机免密" in key_source or key_source == "不需要密钥" or (
        row.get("key_optional") and not row.get("key_set")
    ):
        return {"label": "不用密钥，没测过", "cls": "state-pending", "title": title}
    return {"label": "填了密钥，没测过", "cls": "state-pending", "title": title}


def _structured_groups_for(adapter: str, current: str) -> list[dict[str, Any]]:
    """把 structured_choices(adapter) 的选项标上当前选中项，供模板直接渲染 optgroup。"""
    groups: list[dict[str, Any]] = []
    for group in structured_choices(adapter):
        groups.append({
            "label": group["label"],
            "options": [
                {**option, "selected": option["value"] == current}
                for option in group["options"]
            ],
        })
    return groups


def _advanced_source(target: ModelProfile | HarnessChannel, field: str, *, option: bool = False) -> str:
    """U-5 来源标签：options 键看是否真的存在；顶层字段看 model_fields_set；否则默认。"""
    if option:
        keys = target.options or {}
        return "[options]" if keys.get(field, None) is not None or field in keys else "默认"
    return "config.toml" if field in target.model_fields_set else "默认"


def _advanced_values(target: ModelProfile | HarnessChannel) -> dict[str, Any]:
    """U-5 渲染所需的高级字段当前值与来源。"""
    is_harness = isinstance(target, HarnessChannel)
    if is_harness:
        values: dict[str, Any] = {
            "vision": bool(target.vision),
            "supports_effort": bool(target.supports_effort),
            "max_output": target.max_output,
            "max_context": target.max_context,
            "timeout_s": target.timeout_s,
            "fallback_on_quota": bool(target.fallback_on_quota),
            "max_concurrency": target.max_concurrency,
        }
        sources = {field: _advanced_source(target, field) for field in values}
        if target.supports_audio_transport:
            values["audio"] = bool(target.audio)
            sources["audio"] = _advanced_source(target, "audio")
        if target.harness_kind in ("claude-code", "codex"):
            values["structured"] = target.structured
            values["structured_groups"] = _structured_groups_for(target.harness_kind, target.structured)
            sources["structured"] = _advanced_source(target, "structured")
        return {"values": values, "sources": sources, "editable_fields": config_edit.advanced_field_names(target)}
    options = target.options or {}
    values = {
        "structured": target.structured,
        "structured_groups": _structured_groups_for(target.adapter, target.structured),
        "vision": bool(target.vision),
        "supports_effort": bool(target.supports_effort),
        "max_output": target.max_output,
        "max_context": target.max_context,
        "timeout_s": target.timeout_s,
        "fallback": str(options.get("fallback") or ""),
    }
    sources = {
        "structured": _advanced_source(target, "structured"),
        "vision": _advanced_source(target, "vision"),
        "supports_effort": _advanced_source(target, "supports_effort"),
        "max_output": _advanced_source(target, "max_output"),
        "max_context": _advanced_source(target, "max_context"),
        "timeout_s": _advanced_source(target, "timeout_s"),
        "fallback": "[options]" if "fallback" in options else "默认",
    }
    if target.supports_audio_transport:
        values["audio"] = bool(target.audio)
        sources["audio"] = _advanced_source(target, "audio")
    if target.adapter == "openai_compat":
        values["stream"] = bool(options.get("stream", False))
        values["include_usage"] = bool(options.get("include_usage", True))
        values["max_tokens_param"] = str(options.get("max_tokens_param", "max_tokens"))
        sources["stream"] = _advanced_source(target, "stream", option=True)
        sources["include_usage"] = _advanced_source(target, "include_usage", option=True)
        sources["max_tokens_param"] = _advanced_source(target, "max_tokens_param", option=True)
    if target.adapter == "anthropic":
        values["refusal_fallback"] = bool(options.get("refusal_fallback", True))
        sources["refusal_fallback"] = _advanced_source(target, "refusal_fallback", option=True)
    values["api_key_env"] = target.api_key_env
    sources["api_key_env"] = (
        "config.toml" if "api_key_env" in target.model_fields_set and target.api_key_env else "默认"
    )
    return {"values": values, "sources": sources, "editable_fields": config_edit.advanced_field_names(target)}


def _access_summary(cfg: AppConfig, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """U-1 接入概览：状态计数（U-4 前只分已就绪 / 未就绪）、步骤覆盖、cfg.issues() 发现的问题。

    第三章口径：C-4 落地后改用 issues()，hint 级也上屏（非 hint 的 message 与旧 check() 一致）。
    """
    steps_ok = 0
    steps_bad = 0
    for step in config_edit.STEP_LABELS:
        try:
            target = cfg.resolve_target(cfg.steps.get(step, ""))
            cfg.ensure_target_usable(target)
        except ConfigError:
            steps_bad += 1
            continue
        unusable = (
            not target.is_configured
            or (isinstance(target, ModelProfile) and target.missing_base_url)
            or bool(_missing_capabilities(step, target))
        )
        if unusable:
            steps_bad += 1
        else:
            steps_ok += 1
    return {
        "counts": {
            "total": len(rows),
            "ready": sum(1 for row in rows if row["ready"]),
            "not_ready": sum(1 for row in rows if not row["ready"]),
        },
        "steps_ok": steps_ok,
        "steps_bad": steps_bad,
        "issues": cfg.issues(),
    }


def _format_transcript_chars(chars: int) -> str:
    """把单段可容纳的转写字数格式化成界面文案（一万以上用「万字」保留一位小数）。"""
    if chars >= 10_000:
        return f"{chars / 10_000:.1f} 万字"
    return f"{chars} 字"


def _raw_fallback_ref(target: ModelProfile | HarnessChannel) -> str:
    if isinstance(target, HarnessChannel):
        return (target.fallback or "").strip()
    return str((target.options or {}).get("fallback") or "").strip()


def _fallback_display(
    step: str,
    target: ModelProfile | HarnessChannel,
    chain: list[ModelProfile | HarnessChannel],
    issues: list[Issue],
) -> dict[str, Any]:
    """U-8：把 3A 的 fallback_chain 结果整理成矩阵里的备用链与警告。"""
    entries: list[dict[str, Any]] = []
    for item in chain[1:]:
        missing = _missing_capabilities(step, item)
        entries.append({
            "name": item.name,
            "ok": not missing,
            "kind": "ok" if not missing else "capability",
            "missing": missing,
            "missing_text": "、".join(_CAP_LABELS.get(cap, cap) for cap in missing),
            "reason": "",
        })
    for issue in issues:
        if issue.code in ("fallback.missing", "fallback.unconfigured", "fallback.invalid"):
            wanted = _raw_fallback_ref(chain[-1] if chain else target) or _raw_fallback_ref(target)
            reason = {
                "fallback.missing": "不存在",
                "fallback.unconfigured": "未填型号",
                "fallback.invalid": "现在用不了",
            }[issue.code]
            entries.append({
                "name": wanted, "ok": False, "kind": "invalid", "missing": [],
                "missing_text": "", "reason": reason,
            })
            break
    warnings: list[str] = []
    for issue in issues:
        if issue.code == "fallback.capability" and f"步骤「{step}」" in issue.message:
            continue  # 已在对应链节点上标 ⚠，避免同一行重复
        if issue.code in ("fallback.capability", "fallback.cycle", "fallback.depth"):
            if issue.message not in warnings:
                warnings.append(issue.message)
    return {"entries": entries, "warnings": warnings, "raw": _raw_fallback_ref(target)}


def _step_hints(step: str, target: ModelProfile | HarnessChannel) -> list[str]:
    """U-8：慢 Harness 提示与整理笔记的分段字数（按 memory.py 的公式算，不设经验阈值）。"""
    hints: list[str] = []
    if isinstance(target, HarnessChannel) and step in _SLOW_HARNESS_STEPS:
        hints.append("用电脑上的工具做，每次要多等 2–5 秒")
    if step == "extract":
        tokens = max_transcript_tokens(target)
        chars = max(0, math.floor(tokens / target.tokens_per_char))
        if chars > 0:
            hints.append(
                f"一段大约写 {_format_transcript_chars(chars)}老师的话（不算课件，实际更少），"
                "更长的课会分几段整理"
            )
        else:
            hints.append("一次能读能写的太少，没法分段整理")
    return hints


def _build_step_rows(
    cfg: AppConfig,
    steps: list[tuple[str, str, str, list[str]]],
    step_groups: dict[str, Any],
    status_by_ref: dict[str, dict[str, str]],
) -> list[dict[str, Any]]:
    """U-8：步骤映射矩阵的 5 列数据（步骤 / 档案 / 所需能力 / 状态 / 备用链与提示）。"""
    rows: list[dict[str, Any]] = []
    for step, label, current, usable in steps:
        target = cfg._resolve_optional_target(current) if current else None
        if target is None:
            status = {
                "label": "选的账号已经不在了" if current else "还没选交给谁",
                "cls": "state-failed",
                "title": "",
            }
            fallback = {"entries": [], "warnings": [], "raw": ""}
            hints: list[str] = []
        else:
            ref = cfg.ref_for_target(target)
            status = status_by_ref.get(ref) or {
                "label": "还没填好", "cls": "state-failed", "title": "",
            }
            chain, issues = fallback_chain(cfg, ref)
            fallback = _fallback_display(step, target, chain, issues)
            hints = _step_hints(step, target)
        requirements = "、".join(_CAP_LABELS.get(cap, cap) for cap in STEP_REQUIREMENTS.get(step, ())) or "—"
        rows.append({
            "step": step,
            "label": label,
            "current": current,
            "usable": usable,
            "groups": step_groups[step],
            "requirements": requirements,
            "status": status,
            "fallback": fallback,
            "hints": hints,
        })
    return rows


def _access_progress(
    cfg: AppConfig,
    row: dict[str, Any],
    usable_steps: list[str],
) -> dict[str, Any] | None:
    """U-6：未被任何引用位置引用的新卡片显示接入进度（④型号 ⑤探测 ⑥分配步骤）。"""
    if row.get("refs"):
        return None
    record = row.get("probe_record")
    stale = bool(row.get("probe_stale"))
    ping = record.get("ping") if isinstance(record, dict) else None
    ping_ok = (
        not stale
        and isinstance(ping, dict)
        and str(ping.get("status") or "") == "ok"
    )
    caps_ok = (
        not stale
        and isinstance(record, dict)
        and probe_cache.capability_verified(record)
    )
    key_item = None
    if not row.get("is_harness"):
        key_source = str(row.get("key_source") or "")
        key_done = bool(
            row.get("key_set") or row.get("key_optional")
            or "本机免密" in key_source or key_source == "不需要密钥"
        )
        key_item = {"done": key_done, "text": "✓" if key_done else "待填"}
    checklist = _steps_checklist_items(
        cfg,
        usable_steps=set(usable_steps),
        default_checked="unconfigured",
        slow_harness=bool(row.get("is_harness")),
    )
    return {
        "key": key_item,
        "model_done": bool(str(row.get("model") or "").strip()),
        "probe_done": ping_ok or caps_ok,
        "probe_label": str((row.get("status") or {}).get("label") or ""),
        "probe_cls": str((row.get("status") or {}).get("cls") or ""),
        "capability_verified": caps_ok,
        "can_fetch_remote": bool(row.get("can_fetch_remote")),
        "checklist": checklist,
        "ref": row["ref"],
    }


# 旧版本有、现在不再支持的设置：写清楚为什么不起作用
_RETIRED = {
    "jobs.heavy_workers": "处理录音、导入资料这类事，这个版本一次只做一件",
    "jobs.light_workers": "写讲义、写考前报告、提问这类事，这个版本一次只做一件（可以和处理录音同时进行）",
}


def ignored_settings(cfg: AppConfig) -> list[dict[str, str]]:
    """配置文件里写了、但这个版本不认的项：整节不认时逐项列出来，带上写的值和不起作用的原因。"""
    issues = [i for i in cfg.issues() if i.code in ("config.unknown_field", "config.unknown_step")]
    if not issues:
        return []
    try:
        raw = tomllib.loads(cfg.source.read_text(encoding="utf-8-sig")) if cfg.source else {}
    except (OSError, ValueError):
        raw = {}
    found = []
    for issue in issues:
        value: Any = raw
        for part in issue.field.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        entries = {f"{issue.field}.{key}": item for key, item in value.items()} if isinstance(value, dict) and value else {issue.field: value}
        for name, item in entries.items():
            why = _RETIRED.get(name) or (
                f"没有这一项，是不是想写 {issue.suggested}" if issue.suggested else "这个版本没有这一项"
            )
            found.append({"name": f"{name} = {json.dumps(item, ensure_ascii=False, default=str)}" if item is not None else name, "why": why})
    return found


_ISSUE_WORDS = (
    (re.compile(r"(?:模型)?(?:档案|渠道)(?=「)"), ""),
    (re.compile(r"步骤「(\w+)」"), lambda m: f"「{config_edit.STEP_LABELS.get(m[1], m[1]).split('（')[0]}」"),
    (re.compile(r"未找到本机 CLI（([^）]*)）"), r"电脑上没找到 \1"),
    (re.compile(r"没有填写 model"), "没填型号"), (re.compile(r"没有填写接口地址"), "没填地址"),
    (re.compile(r"没有名为(「[^」]*」)的(?:模型档案|渠道|账号|本机|或|工具| |Harness)+"), r"没有\1"),
)


def _plain_issue(text: str) -> str:
    """配置检查的话换成设置页上的叫法。"""
    for pattern, words in _ISSUE_WORDS:
        text = pattern.sub(words, text)
    return text


def _issue_texts(cfg: AppConfig) -> tuple[list[str], list[str]]:
    """配置检查的结果：影响使用的、只是建议的。没填型号又没在用的账号不提建议。"""
    problems: list[str] = []
    advice: list[str] = []
    for issue in cfg.issues():
        if issue.code in ("config.unknown_field", "config.unknown_step"):
            continue
        text = _plain_issue(issue.message)
        if issue.field.startswith("steps."):
            step = config_edit.STEP_LABELS.get(issue.field[6:], issue.field[6:]).split("（")[0]
            text = text if step in text else f"{step}：{text}"
        if issue.level != "hint":
            problems.append(text)
            continue
        target = cfg._resolve_optional_target(issue.target) if issue.target else None
        if target is None or target.is_configured:
            advice.append(text)
    return list(dict.fromkeys(problems)), list(dict.fromkeys(advice))


def _used_text(cfg: AppConfig, ref: str) -> str:
    """这个账号现在做几件事。"""
    count = sum(_same_ref(cfg, cfg.steps.get(step, ""), ref) for step in config_edit.STEP_LABELS)
    parts = [f"{count} 件事在用"] if count else []
    if cfg.asr.backend == "llm" and _same_ref(cfg, cfg.asr.llm_profile, ref):
        parts.append("录音转文字在用")
    return "，".join(parts) or "没有在用"


def _same_ref(cfg: AppConfig, ref: str, other: str) -> bool:
    target = cfg._resolve_optional_target(ref)
    return target is not None and cfg.ref_for_target(target) == other


def settings_view(cfg: AppConfig, courses=()) -> dict[str, Any]:
    from ..llm.harness.broker import read_pool_stats

    pool_stats = read_pool_stats(cfg.data_dir)
    harness_status = _harness_cli_status()
    steps = [(step, label, cfg.steps.get(step, ""), _usable(cfg, step)) for step, label in config_edit.STEP_LABELS.items()]
    api_rows = [_profile_row(name, profile, pool_stats, cfg) for name, profile in cfg.models.items()]
    harness_rows = [_harness_row(name, channel, pool_stats, cfg) for name, channel in cfg.harnesses.items()]
    for row in api_rows:
        row["ref"] = cfg.ref_for_target(cfg.models[row["name"]])
        record, stale = probe_cache.read(cfg, cfg.models[row["name"]])
        row["probe_record"], row["probe_stale"] = record, stale
        row["status"] = status_for(row, record, stale)
        row["advanced"] = _advanced_values(cfg.models[row["name"]])
    for row in harness_rows:
        row["ref"] = cfg.ref_for_target(cfg.harnesses[row["name"]])
        record, stale = probe_cache.read(cfg, cfg.harnesses[row["name"]])
        row["probe_record"], row["probe_stale"] = record, stale
        row["status"] = status_for(row, record, stale)
        row["advanced"] = _advanced_values(cfg.harnesses[row["name"]])
    rows = [*api_rows, *harness_rows]
    titles = target_titles(cfg)
    for row in rows:
        row["title"] = titles.get(row["ref"], row["name"])
        row["used"] = _used_text(cfg, row["ref"])
        row["how"] = f"电脑上的 {row['harness_name']}，用订阅额度" if row["is_harness"] else (
            f"中转站 {row['relay_host']}" if row["relay_host"] else "自己的密钥"
        )
    status_by_ref = {row["ref"]: row["status"] for row in rows}
    compatible_counts = {row["ref"]: sum(1 for _, _, _, usable in steps if row["ref"] in usable) for row in rows}
    for row in rows:
        row["compatible_steps"] = compatible_counts[row["ref"]]
    # 删除与替代改指交互：引用检查、候选与改指都用带命名空间的规范引用
    for row in rows:
        row["refs"] = config_edit.reference_locations(cfg, row["ref"], courses=courses)
        row["replacements"] = config_edit.compatible_replacements(cfg, row["ref"], courses)
    slow_harness_steps = []
    for step, label, current, _ in steps:
        if step not in _SLOW_HARNESS_STEPS:
            continue
        if isinstance(cfg._resolve_optional_target(current), HarnessChannel):
            slow_harness_steps.append(label.split("（")[0])
    backups = backup_store.list_backups(cfg.data_dir)
    latest_backup = backup_store.last_backup(cfg.data_dir)
    ready_rows = [row for row in rows if row["ready"]]
    # 已就绪/已配置的目标下拉：API 用裸名，Harness 用 harness:<name>（添加表单与卡片 fallback 共用）
    fallback_refs = {row["ref"] for row in rows if row["ready"] or row["model"]}
    # 每个目标可用的步骤清单（供单模型快速配置的下拉 data-usable 与勾选清单默认值）
    usable_steps_by_ref = {
        row["ref"]: [step for step, _, _, usable in steps if row["ref"] in usable] for row in rows
    }
    # 全站 <optgroup> 分组下拉：只在这里构造两组选项与规范选中值，模板只做循环渲染。
    # 「全部交给」默认停在现在用得最多的那一个上
    most_used = Counter(
        cfg.ref_for_target(target) for step in config_edit.STEP_LABELS
        if (target := cfg._resolve_optional_target(cfg.steps.get(step, "")))
    ).most_common(1)
    in_use = next((row for row in rows if most_used and row["ref"] == most_used[0][0]), None)
    problems, advice = _issue_texts(cfg)
    quick_default = in_use or (ready_rows[0] if ready_rows else (rows[0] if rows else None))
    quick_ref = quick_default["ref"] if quick_default else ""
    quick_groups = profile_option_groups(
        cfg,
        quick_ref,
        allowed={row["ref"] for row in rows},
        attrs={
            row["ref"]: {"data": {"usable": ",".join(usable_steps_by_ref[row["ref"]])}}
            for row in rows
        },
    )
    quick_steps = _steps_checklist_items(
        cfg,
        usable_steps=set(usable_steps_by_ref.get(quick_ref, [])),
        default_checked="all",
        slow_harness=bool(quick_default and quick_default.get("is_harness")),
    )
    detected = _detected_harnesses(harness_status)
    first_kind = detected[0]["kind"] if detected else "claude-code"
    add_harness_steps = _steps_checklist_items(
        cfg,
        usable_steps=set(_preset_usable_steps(first_kind)),
        default_checked="unconfigured",
        slow_harness=True,
    )
    add_custom_steps = _steps_checklist_items(
        cfg,
        usable_steps=set(_preset_usable_steps("custom-acp")),
        default_checked="unconfigured",
        slow_harness=True,
    )
    step_groups = {
        step: profile_option_groups(cfg, current, allowed=set(usable))
        for step, _, current, usable in steps
    }
    # U-6：新卡片（未被任何引用位置引用）的接入进度；U-8：步骤映射矩阵
    for row in rows:
        row["access_progress"] = _access_progress(cfg, row, usable_steps_by_ref[row["ref"]])
    step_rows = _build_step_rows(cfg, steps, step_groups, status_by_ref)
    asr_llm_groups = profile_option_groups(cfg, cfg.asr.llm_profile, audio_only=True)
    fallback_groups = profile_option_groups(cfg, "", allowed=fallback_refs)
    for row in rows:
        row["replacement_groups"] = profile_option_groups(
            cfg, "", allowed={item["ref"] for item in row["replacements"]}
        )
    for row in harness_rows:
        row["fallback_groups"] = profile_option_groups(
            cfg, row["fallback"], allowed=fallback_refs, exclude=row["ref"]
        )
    for row in api_rows:
        profile = cfg.models[row["name"]]
        row["fallback"] = str((profile.options or {}).get("fallback") or "")
        row["fallback_groups"] = profile_option_groups(
            cfg, row["fallback"], allowed=fallback_refs, exclude=row["ref"]
        )
    return {
        "profiles": api_rows,
        "harness_profiles": harness_rows,
        "all_profiles": rows,
        "ready_profiles": ready_rows,
        "quick_default": quick_default,
        "quick_groups": quick_groups,
        "quick_steps": quick_steps,
        "add_harness_steps": add_harness_steps,
        "add_custom_steps": add_custom_steps,
        "step_groups": step_groups,
        "step_rows": step_rows,
        "asr_llm_groups": asr_llm_groups,
        "fallback_groups": fallback_groups,
        "detected_harnesses": detected,
        "harness_status": harness_status,
        "api_presets": list(llm_presets.API_PRESETS.values()),
        "conservative_note": llm_presets.CONSERVATIVE_MAX_OUTPUT_NOTE,
        "api_profiles": list(cfg.models),
        "harness_names": list(cfg.harnesses),
        "legacy_harness_models": sorted(target_titles(cfg).get(f"harness:{name}", name) for name in cfg.legacy_harness_models),
        "slow_harness_steps": slow_harness_steps,
        "steps": steps, "asr": cfg.asr, "ASR_BACKENDS": config_edit.ASR_BACKENDS,
        "LOCAL_ASR": LOCAL_ASR, "audio_profiles": [row["ref"] for row in rows if row["audio"]],
        "funasr_presets": _funasr_presets(), "qwen3_sizes": list(QWEN3_REPOS),
        "local_models": {spec: _download_state(cfg, spec) for spec in LOCAL_ASR}, "model_root": cache_root(cfg),
        "env_keys": config_edit.env_keys(cfg), "home": cfg.root, "data_dir": cfg.data_dir,
        "sync_warning": sync_warning(cfg.data_dir) or sync_warning(cfg.root),
        "digest_workers": cfg.materials.digest_workers,
        "app_version": __version__,
        "backup_items": backups, "last_backup": latest_backup,
        "backup_keep": backup_store.KEEP_BACKUPS, "backup_interval_hours": backup_store.BACKUP_INTERVAL_HOURS,
        "dataflow": shown_rows(cfg, dataflow.data_flow_rows(cfg)),
        "dataflow_asr": (shown_rows(cfg, [row for row in [dataflow.asr_row(cfg)] if row]) or [None])[0],
        "dataflow_course_asr": shown_rows(cfg, dataflow.course_asr_rows(cfg, courses)),
        "dataflow_local_asr": dataflow.local_asr_row(cfg, courses),
        "access_summary": _access_summary(cfg, rows),
        "ignored": ignored_settings(cfg), "in_use": in_use,
        "unready": named_unready(cfg, views.unready_models(cfg, views.ready_profiles(cfg))),
        "problems": problems, "advice": advice,
        "config_dir": cfg.source.parent if cfg.source else cfg.root,
        "asr_now": _asr_now(cfg, titles),
        "feedback_url": community.NEW_ISSUE_URL,
    }


# 费用里除了各步骤，还有这几样
_COST_STEPS = {"handoff_check": "核对 AI 整理好的资料", "transcribe": "录音转文字", "asr": "录音转文字", "classify": "分题型"}


def _cost_step(step: str) -> str:
    return _COST_STEPS.get(step) or config_edit.STEP_LABELS.get(step, step).split("（")[0]


def _amount(tokens: int | None) -> str:
    return f"{(tokens or 0) / 10_000:.1f} 万" if (tokens or 0) >= 10_000 else str(tokens or 0)


def _asr_now(cfg: AppConfig, titles: dict[str, str]) -> str:
    """现在由谁把录音变成文字，一句话。"""
    if cfg.asr.backend != "llm":
        return config_edit.ASR_BACKENDS.get(cfg.asr.backend, cfg.asr.backend).split("（")[0]
    target = cfg._resolve_optional_target(cfg.asr.llm_profile)
    if target is None:
        return "还没选交给谁"
    return f"现在用 {titles.get(cfg.ref_for_target(target), target.name)}"


def _funasr_presets() -> list[str]:
    from ..asr.funasr_backend import PRESETS

    return list(PRESETS)


def _download_state(cfg: AppConfig, spec: str) -> dict[str, int]:
    status = model_status(cfg, spec)
    return {"missing": sum(not done for _, done in status), "total": len(status)}


def _profile_row(
    name: str, profile: ModelProfile, pool_stats: dict[str, dict[str, int]] | None = None,
    cfg: AppConfig | None = None,
) -> dict[str, Any]:
    env_path = (cfg.root / ".env") if cfg is not None else None
    # C-11：三个字段的来源统一由 config.field_sources 给出（凭据管理器 / .env / 系统环境变量 / config.toml / 默认值）
    sources = field_sources(profile, env_path)
    key_var = profile.api_key_env
    key_invalid = bool(key_var) and sources["api_key"].label == "变量名不合法"
    allows_empty = profile.allows_empty_api_key
    key_env_missing = not key_var.strip() and not allows_empty
    missing_url = profile.missing_base_url
    key_set = bool(profile.api_key())
    # C-11：字段实际由系统环境变量生效时（例如 .env 被清空后系统变量仍有值），卡片上明确提示
    system_vars = list(dict.fromkeys(
        source.var
        for field in ("model", "base_url", "api_key")
        for source in (sources[field],)
        if source.kind in ("system_env", "sdk_env") and source.var
    ))
    system_env_hint = (
        f"系统环境变量仍在生效：{'、'.join(system_vars)}" if system_vars else ""
    )
    return {
        "name": name, "adapter": profile.adapter, "model": profile.model, "base_url": profile.resolved_base_url() or "",
        "model_place": sources["model"].label,
        "url_place": sources["base_url"].label,
        "url_placeholder": profile.base_url_hint(),
        "endpoint_label": profile.endpoint_label(),
        "requires_base_url": profile.requires_explicit_base_url,
        "missing_base_url": missing_url,
        "key_env": key_var, "key_source": sources["api_key"].label,
        "key_env_missing": key_env_missing,
        "suggested_key_env": (
            config_edit.suggest_api_key_env(cfg, name) if cfg is not None and key_env_missing else ""
        ),
        "key_set": key_set, "key_in_credential": sources["api_key"].kind == "credential",
        "key_invalid": key_invalid,
        "key_optional": bool(key_var.strip()) and allows_empty and not key_set,
        "ready": profile.is_configured and not missing_url and not key_invalid and profile.has_usable_auth,
        "vision": profile.vision, "audio": profile.can_transcribe_audio, "structured": profile.structured,
        "audio_toggleable": profile.adapter in ("gemini", "openai_compat"),
        "gemini": config_edit.is_gemini_profile(profile),
        "access_mode": "official" if profile.adapter == "gemini" else "relay",
        "relay_host": dataflow.relay_host(profile),
        "sources": sources,
        "system_env_hint": system_env_hint,
        "config_path": str(cfg.source) if cfg is not None and cfg.source is not None else "",
        "env_path": str(env_path) if env_path is not None else "",
        "can_fetch_remote": True,
        "is_harness": False, "harness_name": "", "harness_cli": "", "harness_login_hint": "", "auth_issue": "",
    }


def _harness_row(
    name: str, channel: HarnessChannel, pool_stats: dict[str, dict[str, int]] | None, cfg: AppConfig
) -> dict[str, Any]:
    """渲染一个本机 Harness 渠道卡片需要的数据（不渲染 base_url / 密钥框）。"""
    from ..llm.harness.discovery import get_harness_spec

    spec = get_harness_spec(channel.harness_kind)
    resolved = channel.harness_resolved()
    auth_issue = channel.auth_issue() or ""
    kind_stats = pool_stats.get(channel.harness_kind, {}) if pool_stats is not None else {}
    risk_level, risk_text = _WORKSPACE_RISK.get(channel.harness_kind, ("", ""))
    isolation_problem = ""
    if channel.harness_kind == "codex":
        from ..llm.harness.codex import codex_isolation_problem

        isolation_problem = codex_isolation_problem(channel) or ""
        if channel.isolate_user_config:
            if isolation_problem:
                isolation_status = f"没能隔开你自己的设置：{isolation_problem}"
            else:
                isolation_status = "已隔离（独立 CODEX_HOME）"
        else:
            isolation_status = "会读取你的 ~/.codex 配置和 AGENTS.md"
    else:
        isolation_status = _ISOLATION_STATUS.get(channel.harness_kind, "取决于工具本身")
    workspace_confirm = ""
    if risk_level == "高":
        workspace_confirm = (
            f"让它翻看课程文件后，{spec.display_name if spec else channel.harness_kind} "
            "可能不问你就读别的文件夹里的文件。要继续吗？"
        )
    return {
        "name": name, "adapter": channel.adapter, "model": channel.model, "base_url": "",
        "model_place": "config.toml", "url_place": "config.toml",
        "url_placeholder": channel.base_url_hint(),
        "endpoint_label": channel.endpoint_label(),
        "requires_base_url": False, "missing_base_url": False,
        "key_env": "", "key_source": "用这台电脑上登录好的工具",
        "key_set": False, "key_in_credential": False,
        "key_invalid": False, "key_optional": False,
        "ready": channel.is_configured and not auth_issue,
        "vision": channel.vision, "audio": channel.can_transcribe_audio, "structured": channel.structured,
        "audio_toggleable": False,
        "gemini": False, "access_mode": "relay", "relay_host": "",
        "is_harness": True,
        "harness_name": spec.display_name if spec else (channel.harness_kind or "未配置"),
        "harness_kind": channel.harness_kind,
        "harness_cli": resolved.filename if resolved else "",
        "harness_login_hint": spec.login_hint if spec else "",
        "auth_issue": auth_issue,
        "session_mode": channel.session_mode,
        "workspace_access": channel.workspace_access,
        "is_legacy": name in cfg.legacy_harness_models,
        "is_custom_acp": channel.harness_kind == "custom-acp",
        "is_codex": channel.harness_kind == "codex",
        "is_dsh": channel.harness_kind == "deepseek-harness",
        "is_antigravity": channel.harness_kind == "antigravity",
        "is_stateless": channel.session_mode == "stateless",
        "isolate_user_config": channel.isolate_user_config,
        "isolation_problem": isolation_problem,
        "isolation_status": isolation_status,
        "workspace_risk_level": risk_level,
        "workspace_risk_text": risk_text,
        "workspace_confirm": workspace_confirm,
        "supports_audio_transport": channel.supports_audio_transport,
        "command": channel.command,
        "args": shlex.join(channel.args),
        "fallback": channel.fallback or "",
        "has_pool_stats": pool_stats is not None,
        "pool_active": int(kind_stats.get("active", 0)),
        "pool_idle": int(kind_stats.get("idle", 0)),
        "can_fetch_remote": channel.harness_kind in ("antigravity", "codex"),
    }


def _usable(cfg: AppConfig, step: str) -> list[str]:
    """能用于这一步的目标引用（由目标对象生成规范引用；同名 API 带 model: 前缀）。"""
    refs: list[str] = []
    for target in [*cfg.models.values(), *cfg.harnesses.values()]:
        ref = cfg.ref_for_target(target)
        try:
            cfg.profile_for_step(step, ref)
        except ValueError:
            continue
        refs.append(ref)
    return refs


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, welcome: int = 0, open: str = "") -> HTMLResponse:
    from .app import sync_cfg_from_disk

    cfg = sync_cfg_from_disk(request.app)
    with library_of(request) as library:
        costs = [{**row, "step": _cost_step(str(row["step"])), "input_tokens": _amount(row["input_tokens"]),
                  "output_tokens": _amount(row["output_tokens"])} for row in library.cost_summary()]
        courses = library.courses()
    context = {
        **settings_view(cfg, courses),
        "costs": costs,
        "welcome": bool(welcome),
        "total_cost": sum(row["cost_usd"] or 0 for row in costs),
        # U-12：无 JS 降级时用 ?open=adv 让服务端直接渲染 details 的 open 属性
        "open_advanced": open == "adv",
    }
    return request.app.state.templates.TemplateResponse(request, "settings.html", context)


def _apply(request: Request, change: Callable[[AppConfig], tuple[AppConfig | None, str]]) -> None:
    """执行一项修改：成功时换上新配置并提示；取值不对（ConfigError、CredentialError 等）时提示原因。"""
    from .app import set_app_cfg, sync_cfg_from_disk

    sync_cfg_from_disk(request.app)
    try:
        cfg, message = change(request.app.state.cfg)
    except ValueError as exc:
        flash(request, str(exc), "error")
        return
    if cfg is not None:
        set_app_cfg(request.app, cfg)
    flash(request, message)


def _advanced_form_values(
    target: ModelProfile | HarnessChannel, form: Any
) -> dict[str, Any] | None:
    """U-5：仅在表单带 advanced_present=1 时收集高级字段。

    模板会为每个适用字段渲染控件：复选框不提交即表示未勾选（False），文本/数值输入没提交时跳过，
    避免旧表单或局部请求把未渲染的复选框静默写成 False（D22①）。
    """
    if form.get("advanced_present") != "1":
        return None
    values: dict[str, Any] = {}
    for field in config_edit.advanced_field_names(target):
        if field == "refusal_fallback":
            # 兼容旧表单：没渲染这个字段时不把它误写成 false；新表单用 presence 区分「未勾选」
            if form.get("refusal_fallback_present") == "1" or "refusal_fallback" in form:
                values[field] = form.get("refusal_fallback") == "1"
        elif field in (
            "vision", "audio", "supports_effort", "fallback_on_quota", "stream", "include_usage",
        ):
            values[field] = form.get(field) == "1"
        elif field in form:
            values[field] = form.get(field, "")
    return values


def _profile_name(request: Request, name: str) -> str:
    if name not in request.app.state.cfg.models:
        raise HTTPException(404, "没有这个账号")
    return name


def _harness_name(request: Request, name: str) -> str:
    if name not in request.app.state.cfg.harnesses:
        raise HTTPException(404, "没有这个本机工具")
    return name


@router.post("/settings/models/add")
async def add_api_profile(request: Request) -> RedirectResponse:
    """U-3：设置页添加 API / 中转站档案（预设一次性展开写入，密钥存凭据管理器）。"""
    from .app import set_app_cfg, sync_cfg_from_disk

    sync_cfg_from_disk(request.app)
    form = await read_form(request, SETTINGS_FORM_BYTES, max_fields=40)
    name = form.get("name", "").strip()
    raw_key = form.get("key", "")
    if len(raw_key) > MAX_KEY_CHARS:
        raise HTTPException(400, "密钥过长")
    preset = form.get("preset", "").strip() or None
    # U-3：显式勾选值优先（兼容没有 presence 的旧客户端）；只有 presence 字段有效且未勾选时才传 False。
    # 模板里的 presence 默认 disabled，由 JS 在预设联动或用户操作勾选框后启用，无 JS 时沿用预设值。
    vision_raw = form.get("vision")
    audio_raw = form.get("audio")
    vision_arg = (
        True if vision_raw == "1"
        else False if (form.get("vision_present") == "1" or vision_raw == "0")
        else None
    )
    audio_arg = (
        True if audio_raw == "1"
        else False if (form.get("audio_present") == "1" or audio_raw == "0")
        else None
    )
    try:
        updated = config_edit.add_api_profile(
            request.app.state.cfg,
            name,
            form.get("adapter", "").strip(),
            form.get("model", ""),
            form.get("base_url", ""),
            form.get("api_key_env", ""),
            vision=vision_arg,
            audio=audio_arg,
            structured=form.get("structured", "").strip() or None,
            preset=preset,
        )
    except ValueError as exc:
        flash(request, str(exc), "error")
        return redirect("/settings#models")
    set_app_cfg(request.app, updated)
    warn_text, warn_link = _base_url_save_warning(updated.profile(name))
    key_env = updated.profile(name).api_key_env
    if raw_key.strip() and key_env:
        try:
            config_edit.save_key(updated, key_env, raw_key)
        except ValueError as exc:
            flash(request, f"已添加「{name}」，但密钥没存上：{exc}{warn_text}", "error", link=warn_link)
            return redirect(f"/settings#model-{name}")
        flash(request, f"已加上「{name}」，并将 {key_env} 存入凭据管理器{warn_text}", link=warn_link)
    else:
        flash(request, f"已加上「{name}」{warn_text}", link=warn_link)
    return redirect(f"/settings#model-{name}")


@router.post("/settings/harnesses/add")
@router.post("/settings/models/add-harness")
async def add_harness(request: Request) -> RedirectResponse:
    """设置页一键添加本机 Harness 档案（原子写入 config.toml，重名自动加序号）。"""
    from .app import set_app_cfg, sync_cfg_from_disk

    sync_cfg_from_disk(request.app)
    form = await read_form(request, SETTINGS_FORM_BYTES, max_fields=40)
    kind = form.get("harness", "").strip()
    model = form.get("model", "")
    fallback = form.get("fallback", "").strip()
    steps_arg, steps_error = _step_selection_from_form(form, require_one=False)
    if steps_error:
        flash(request, steps_error, "error")
        return redirect("/settings#harnesses")
    apply_steps = form.get("apply_steps") == "1" if steps_arg is None else False
    try:
        updated, name = config_edit.add_harness_profile(
            request.app.state.cfg, kind, model, fallback,
            apply_steps=apply_steps, steps=steps_arg,
        )
    except ValueError as exc:
        flash(request, str(exc), "error")
        return redirect("/settings#harnesses")
    set_app_cfg(request.app, updated)
    applied, skipped = _applied_steps_for_harness(kind, steps_arg, apply_steps)
    msg = f"已加上「{name}」"
    if applied:
        msg += f"，这几件事改由它来做：{_step_labels(applied)}"
    if skipped:
        msg += f"（这几件它做不了，没有交给它：{_step_labels(skipped)}）"
    flash(request, msg)
    return redirect(f"/settings#harness-{name}")


@router.post("/settings/harnesses/add-custom")
async def add_custom_acp(request: Request) -> RedirectResponse:
    """设置页添加自定义 ACP 工具：command 必填，args 经 shlex 解析成列表后原子写盘。"""
    from .app import set_app_cfg, sync_cfg_from_disk

    sync_cfg_from_disk(request.app)
    form = await read_form(request, SETTINGS_FORM_BYTES, max_fields=40)
    command = form.get("command", "")
    model = form.get("model", "")
    fallback = form.get("fallback", "").strip()
    steps_arg, steps_error = _step_selection_from_form(form, require_one=False)
    if steps_error:
        flash(request, steps_error, "error")
        return redirect("/settings#harnesses")
    apply_steps = form.get("apply_steps") == "1" if steps_arg is None else False
    try:
        args = config_edit.parse_custom_acp_args(form.get("args", ""))
        updated, name = config_edit.add_harness_profile(
            request.app.state.cfg, "custom-acp", model, fallback,
            apply_steps=apply_steps, steps=steps_arg, command=command, args=args,
        )
    except ValueError as exc:
        flash(request, str(exc), "error")
        return redirect("/settings#harnesses")
    set_app_cfg(request.app, updated)
    applied, skipped = _applied_steps_for_harness("custom-acp", steps_arg, apply_steps)
    msg = f"已加上「{name}」"
    if applied:
        msg += f"，这几件事改由它来做：{_step_labels(applied)}"
    if skipped:
        msg += f"（这几件它做不了，没有交给它：{_step_labels(skipped)}）"
    flash(request, msg)
    return redirect(f"/settings#harness-{name}")


@router.post("/settings/harnesses/migrate")
async def migrate_harnesses(request: Request) -> RedirectResponse:
    """把旧 [models.x] adapter="harness" 显式迁移到 [harnesses.x]（保留注释、原子替换）。"""
    from .app import set_app_cfg, sync_cfg_from_disk

    sync_cfg_from_disk(request.app)
    await read_form(request)
    try:
        updated, moved = config_edit.migrate_legacy_harnesses(request.app.state.cfg)
    except ValueError as exc:
        flash(request, str(exc), "error")
        return redirect("/settings#harnesses")
    set_app_cfg(request.app, updated)
    if moved:
        flash(request, f"已改成新写法 {len(moved)} 个旧写法的工具：{'、'.join(moved)}")
    else:
        flash(request, "没有要改的旧写法")
    return redirect("/settings#harnesses")


@router.post("/settings/harnesses/refresh")
async def refresh_harness_discovery(request: Request) -> RedirectResponse:
    """重新解析本机 CLI 路径（清掉发现缓存）：不检查登录，也不发模型请求。

    路由必须注册在 /settings/harnesses/{name} 之前，否则会被当成名为 refresh 的渠道。
    """
    from .app import sync_cfg_from_disk
    from ..llm.harness.discovery import clear_discovery_cache

    sync_cfg_from_disk(request.app)
    await read_form(request)
    clear_discovery_cache()
    flash(request, "已重新找过一遍电脑上的工具")
    return redirect("/settings#harnesses")


@router.post("/settings/models/{name}")
async def save_profile(request: Request, name: str) -> RedirectResponse:
    from .app import set_app_cfg, sync_cfg_from_disk

    sync_cfg_from_disk(request.app)
    form = await read_form(request, SETTINGS_FORM_BYTES, max_fields=40)
    name = _profile_name(request, name)
    raw_key = form.get("key", "")
    if len(raw_key) > MAX_KEY_CHARS:
        raise HTTPException(400, "密钥过长")
    audio_override = (form.get("audio") == "1") if form.get("audio_present") == "1" else None
    cfg = request.app.state.cfg
    profile = cfg.profile(name)
    advanced_values = _advanced_form_values(profile, form)
    # 档案还没有密钥变量名时，允许在卡片上补填（已有变量名时不覆盖，避免无意改掉正在用的名字）。
    # 表单缺这个字段或留空但填了密钥时，采用页面显示的建议变量名，避免静默丢弃用户粘贴的密钥。
    new_key_env = form.get("api_key_env", "").strip() if not profile.api_key_env else ""
    if raw_key.strip() and not profile.api_key_env and not new_key_env:
        new_key_env = config_edit.suggest_api_key_env(cfg, name)
    try:
        # 写盘前先校验密钥变量名，避免型号/地址已写盘而密钥因变量名不合法报错导致半写入
        if raw_key.strip() and profile.api_key_env:
            check_name(profile.api_key_env)
        if new_key_env:
            check_name(new_key_env)
        updated = config_edit.set_profile(
            cfg, name, form.get("model", ""), form.get("base_url", ""), audio=audio_override,
            api_key_env=new_key_env or None, advanced_values=advanced_values,
        )
    except ValueError as exc:
        flash(request, str(exc), "error")
        return redirect(f"/settings#model-{name}")
    # 型号和地址已成功落盘：先同步内存配置，即使后续写凭据管理器失败也不致内存与磁盘分裂
    set_app_cfg(request.app, updated)
    warn_text, warn_link = _base_url_save_warning(updated.profile(name))
    key_env = profile.api_key_env or new_key_env
    if raw_key.strip() and key_env:
        try:
            config_edit.save_key(updated, key_env, raw_key)
        except ValueError as exc:
            flash(request, f"存好了「{name}」的型号和接口地址，但密钥没存上：{exc}{warn_text}", "error", link=warn_link)
            return redirect(f"/settings#model-{name}")
        flash(request, f"存好了「{name}」的型号、接口地址，并将 {key_env} 存入凭据管理器{warn_text}", link=warn_link)
    else:
        flash(request, f"存好了「{name}」的型号和接口地址{warn_text}", link=warn_link)
    return redirect(f"/settings#model-{name}")


async def _delete_target_from_form(request: Request, name: str, section: str) -> tuple[AppConfig | None, str]:
    """删除 API 档案 / 本机 Harness 渠道共用的前半段：读表单 → 打开书库 → delete_target。

    出错时已 flash 并返回 (None, 出错锚点)；成功返回 (新配置, 出错锚点)（成功时锚点不用）。
    """
    from .app import sync_cfg_from_disk

    sync_cfg_from_disk(request.app)
    form = await read_form(request, SETTINGS_FORM_BYTES)
    if section == "harnesses":
        name = _harness_name(request, name)
        target_ref = f"harness:{name}"
        anchor = f"/settings#harness-{name}"
    else:
        name = _profile_name(request, name)
        target_ref = f"model:{name}"
        anchor = f"/settings#model-{name}"
    replacement = form.get("replacement", "").strip()
    try:
        with library_of(request) as library:
            updated = config_edit.delete_target(
                request.app.state.cfg, target_ref, library=library, replacement=replacement
            )
    except ValueError as exc:
        flash(request, str(exc), "error")
        return None, anchor
    return updated, anchor


@router.post("/settings/models/{name}/delete")
async def delete_api_profile(request: Request, name: str) -> RedirectResponse:
    """删除 API / 中转站档案：不删凭据管理器密钥；被引用时默认阻止并列出全部引用，可选替代者改指。"""
    from .app import set_app_cfg

    updated, anchor = await _delete_target_from_form(request, name, "models")
    if updated is None:
        return redirect(anchor)
    set_app_cfg(request.app, updated)
    flash(request, f"已删除「{name}」（它的密钥还留在 Windows 凭据管理器里）")
    return redirect("/settings#models")


@router.post("/settings/harnesses/{name}")
async def save_harness(request: Request, name: str) -> RedirectResponse:
    """保存本机 Harness 渠道：型号、回落、会话模式、工作区、音频；custom-acp 可改 command/args。"""
    from .app import set_app_cfg, sync_cfg_from_disk

    sync_cfg_from_disk(request.app)
    form = await read_form(request, SETTINGS_FORM_BYTES, max_fields=40)
    name = _harness_name(request, name)
    channel = request.app.state.cfg.channel(name)
    advanced_values = _advanced_form_values(channel, form)
    audio = (form.get("audio") == "1") if form.get("audio_present") == "1" else None
    workspace_access = (form.get("workspace_access") == "1") if form.get("workspace_access_present") == "1" else None
    isolate_user_config = (
        (form.get("isolate_user_config") == "1")
        if form.get("isolate_user_config_present") == "1" else None
    )
    session_mode = form.get("session_mode", "").strip() or None
    fallback = form.get("fallback", "").strip()
    command = form.get("command")
    args_raw = form.get("args")
    try:
        args = config_edit.parse_custom_acp_args(args_raw) if args_raw is not None else None
        updated = config_edit.set_harness_channel(
            request.app.state.cfg,
            name,
            form.get("model", ""),
            audio=audio,
            session_mode=session_mode,
            workspace_access=workspace_access,
            isolate_user_config=isolate_user_config,
            fallback=fallback,
            command=command,
            args=args,
            advanced_values=advanced_values,
        )
    except ValueError as exc:
        flash(request, str(exc), "error")
        return redirect(f"/settings#harness-{name}")
    set_app_cfg(request.app, updated)
    # C-12：保存设置不主动重置会话（不打断在途任务）；池键含运行时指纹，下次调用自然重建
    flash(request, f"存好了「{name}」的设置，下次用到它就按新的来")
    return redirect(f"/settings#harness-{name}")


@router.post("/settings/harnesses/{name}/reset")
async def reset_harness_sessions(request: Request, name: str) -> RedirectResponse:
    """手动重置某个本机 Harness 渠道的常驻会话（会中断这个渠道正在进行的问答或整理）。"""
    from .app import sync_cfg_from_disk
    from ..llm.harness.broker import reset_channel_harness

    sync_cfg_from_disk(request.app)
    await read_form(request)
    name = _harness_name(request, name)
    try:
        result = await run_in_threadpool(reset_channel_harness, request.app.state.cfg.data_dir, name)
    except Exception as exc:  # noqa: BLE001 —— 运行态清理失败只提示，不改配置
        flash(request, f"没能清空「{name}」的对话：{short_error(exc)}", "error")
        return redirect(f"/settings#harness-{name}")
    if result.unconfirmed:
        flash(request, "已经让它清空对话，正在清空，还没有确认", "warning")
    elif result.busy:
        flash(request, f"清空了 {result.cleaned} 段对话；还有 {result.busy} 段正在用，等一会儿再试", "warning")
    else:
        flash(request, f"已清空 {result.cleaned} 段对话")
    return redirect(f"/settings#harness-{name}")


@router.post("/settings/harnesses/{name}/delete")
async def delete_harness(request: Request, name: str) -> RedirectResponse:
    """删除本机 Harness 渠道：写盘成功后清理运行态；被引用时默认阻止并列出全部引用。"""
    from .app import set_app_cfg
    from ..llm.harness.broker import reset_channel_harness

    updated, anchor = await _delete_target_from_form(request, name, "harnesses")
    if updated is None:
        return redirect(anchor)
    # 先换上新配置，再在线程池清理 Broker 在途 turn、池进程、映射与已登记原生会话
    set_app_cfg(request.app, updated)
    try:
        result = await run_in_threadpool(reset_channel_harness, updated.data_dir, name)
    except Exception as exc:  # noqa: BLE001 —— 运行态清理失败只警告，不把删除改成失败
        flash(request, f"已删除「{name}」，但它的对话没有清干净：{short_error(exc)}", "error")
        return redirect("/settings#harnesses")
    if result.unconfirmed:
        _LOG.warning("删除渠道 %s 后运行态重置响应超时，结果未确认", name)
        flash(request, f"已删除「{name}」，它的对话正在清空，还没有确认", "warning")
    elif result.busy:
        _LOG.warning("删除渠道 %s 后有 %d 个会话正忙未重置", name, result.busy)
        flash(
            request,
            f"已删除「{name}」（清空了 {result.cleaned} 段对话；还有 {result.busy} 段正在用，等一会儿再试）",
            "warning",
        )
    else:
        flash(request, f"已删除「{name}」（并清空 {result.cleaned} 段对话）")
    return redirect("/settings#harnesses")


@router.post("/settings/models/{name}/access")
async def set_profile_access(request: Request, name: str) -> RedirectResponse:
    """Gemini 类档案：在中转站（OpenAI 兼容 /v1）和 Google 官方直连之间切换。"""
    form = await read_form(request)
    name = _profile_name(request, name)
    mode = form.get("mode", "").strip()
    labels = {"relay": "中转站（OpenAI 兼容 /v1）", "official": "Google 官方直连"}
    if mode not in labels:
        raise HTTPException(400, "接入方式只能是中转站或 Google 官方直连")

    def change(cfg: AppConfig) -> tuple[AppConfig, str]:
        updated, cleared = config_edit.set_gemini_access(cfg, name, mode)
        message = f"「{name}」已改成{labels[mode]}，要重新测一下能不能用"
        if cleared:
            message = f"已清除中转地址 {cleared}。{message}"
        if mode == "official":
            # 档案里的地址删了，但 SDK 自己会读这个环境变量；它仍指向中转时直接连官方不起作用
            sdk_url = os.environ.get("GOOGLE_GEMINI_BASE_URL", "").strip()
            if sdk_url:
                message += (
                    f" 环境变量 GOOGLE_GEMINI_BASE_URL 仍指向 {sdk_url}，直接连官方不起作用，"
                    "请到 .env 或系统环境里删除"
                )
        return updated, message

    _apply(request, change)
    return redirect(f"/settings#model-{name}")


@router.post("/settings/models/{name}/key")
async def save_key(request: Request, name: str) -> RedirectResponse:
    form = await read_form(request, SETTINGS_FORM_BYTES)
    profile = request.app.state.cfg.profile(_profile_name(request, name))
    value = form.get("key", "")
    if len(value) > MAX_KEY_CHARS:
        raise HTTPException(400, "密钥过长")

    def change(cfg: AppConfig) -> tuple[None, str]:
        config_edit.save_key(cfg, profile.api_key_env, value)
        return None, f"已把 {profile.api_key_env} 存进 Windows 凭据管理器"

    _apply(request, change)
    return redirect(f"/settings#model-{name}")


@router.post("/settings/models/{name}/key/delete")
async def delete_key(request: Request, name: str) -> RedirectResponse:
    await read_form(request)
    profile = request.app.state.cfg.profile(_profile_name(request, name))

    def change(cfg: AppConfig) -> tuple[None, str]:
        delete_secret(profile.api_key_env)
        return None, f"已从凭据管理器删除 {profile.api_key_env}"

    _apply(request, change)
    return redirect(f"/settings#model-{name}")


def _status_for_target(
    cfg: AppConfig, target: ModelProfile | HarnessChannel, record: dict[str, Any] | None, stale: bool
) -> dict[str, str]:
    """为探测路由的 JSON 响应计算与页面一致的 status。"""
    row = (
        _harness_row(target.name, target, None, cfg)
        if isinstance(target, HarnessChannel)
        else _profile_row(target.name, target, None, cfg)
    )
    return status_for(row, record, stale)


_PROBE_CONFIG_CHANGED = "设置改过了，这次测的没有记下"


def _current_probe_target(
    cfg: AppConfig, original: ModelProfile | HarnessChannel
) -> ModelProfile | HarnessChannel | None:
    """按探测开始时的命名空间与名称，在当前配置里解析目标；已删除时返回 None。"""
    if isinstance(original, HarnessChannel):
        return cfg.harnesses.get(original.name)
    return cfg.models.get(original.name)


def _snapshot_matches(
    cfg: AppConfig,
    target: ModelProfile | HarnessChannel,
    snapshot: probe_cache.ProbeSnapshot,
) -> bool:
    try:
        snap_root = snapshot.cache_root or probe_cache.normalized_cache_root(snapshot.data_dir)
        if snap_root != probe_cache.normalized_cache_root(cfg.data_dir):
            return False  # 书库切换：旧书库的探测结果不能写入当前书库的缓存
        current_key = cfg.ref_for_target(target)
        current_fp = probe_cache.fingerprint(cfg, target, data_dir=cfg.data_dir)
    except (ConfigError, TypeError, ValueError):
        return False
    return current_key == snapshot.key and current_fp == snapshot.fingerprint


def _probe_record_status(
    cfg: AppConfig, target: ModelProfile | HarnessChannel
) -> dict[str, str]:
    record, stale = probe_cache.read(cfg, target, data_dir=cfg.data_dir)
    return _status_for_target(cfg, target, record, stale)


def _snapshot_cancelled_status(request: Request, target_ref: str) -> dict[str, str]:
    from .app import sync_cfg_from_disk

    cfg_now = sync_cfg_from_disk(request.app)
    try:
        current = cfg_now.resolve_target(target_ref)
    except ConfigError:
        current = None
    if current is not None:
        return _probe_record_status(cfg_now, current)
    return {
        "label": "设置改过，要重新测",
        "cls": "state-stale",
        "title": _PROBE_CONFIG_CHANGED,
    }


def _anchor_for_ref(target_ref: str) -> str:
    ref = target_ref.strip()
    if ref.startswith("harness:"):
        return f"harness-{ref[len('harness:'):]}"
    if ref.startswith("model:"):
        return f"model-{ref[len('model:'):]}"
    return f"model-{ref}"


def _discarded_probe_status(
    cfg: AppConfig, snapshot: probe_cache.ProbeSnapshot
) -> dict[str, str]:
    current = _current_probe_target(cfg, snapshot.target)
    if current is None:
        return {
            "label": "设置改过，要重新测",
            "cls": "state-stale",
            "title": _PROBE_CONFIG_CHANGED,
        }
    return _probe_record_status(cfg, current)


def _redacted_results(
    snapshot: probe_cache.ProbeSnapshot, results: list[CapabilityResult]
) -> list[CapabilityResult]:
    """能力详情与修复提示在进入响应正文或缓存前统一按快照密钥脱敏。"""
    safe: list[CapabilityResult] = []
    for result in results:
        fix = result.fix
        if fix is not None:
            fix = replace(fix, message=snapshot.redact(fix.message))
        safe.append(replace(result, detail=snapshot.redact(result.detail), fix=fix))
    return safe


def _brief_ping_reason(detail: str, limit: int = 120) -> str:
    """把 ping_detailed 返回的 detail 精简成无 JS flash 用的简短原因：去异常类名前缀并截断。"""
    text = " ".join((detail or "").split())
    text = re.sub(r"^[A-Za-z_][A-Za-z0-9_]*:\s+", "", text).strip()
    if not text:
        return ""
    return text if len(text) <= limit else text[:limit] + "……"


async def _probe_test(request: Request, target_ref: str) -> Response:
    """测试连接：只记录规范引用；快照在 _ENV_LOCK 内经单次读取重新解析目标并固定请求。"""
    from .app import sync_cfg_from_disk

    anchor = _anchor_for_ref(target_ref)
    try:
        snapshot = probe_cache.snapshot(request.app.state.cfg, target_ref)
    except probe_cache.ProbeSnapshotError as exc:
        msg = f"「{_anchor_for_ref(target_ref).split('-', 1)[-1]}」{exc}"
        status = _snapshot_cancelled_status(request, target_ref)
        if _wants_json(request):
            return JSONResponse({
                "ok": False, "message": msg, "detail": msg, "status": status,
                "discarded": True, "fix": None,
            })
        flash(request, msg, "error")
        return redirect(f"/settings#{anchor}")
    target = snapshot.target
    if not target.is_configured:
        msg = f"「{target.name}」还没有填写型号"
        if _wants_json(request):
            return JSONResponse({"ok": False, "message": msg, "detail": msg, "fix": None})
        flash(request, msg, "error")
        return redirect(f"/settings#{_target_anchor(target)}")
    ok, text, issue = await run_in_threadpool(ping_detailed, snapshot.request_target)
    safe_text = snapshot.redact(text)
    if issue is not None:
        issue = replace(issue, message=snapshot.redact(issue.message))
    cfg_now = sync_cfg_from_disk(request.app)
    current = _current_probe_target(cfg_now, snapshot.target)
    discarded = current is None or not _snapshot_matches(cfg_now, current, snapshot)
    status: dict[str, str]
    fix_payload: dict[str, Any] | None = None
    flash_link: dict[str, str] | None = None
    if discarded:
        status = _discarded_probe_status(cfg_now, snapshot)
        msg = f"「{snapshot.target.name}」{_PROBE_CONFIG_CHANGED}"
    else:
        assert current is not None
        record = probe_cache.write_ping(
            cfg_now, current, ok, safe_text,
            fix=issue if not ok else None,
            data_dir=snapshot.data_dir,
            redact_secrets=snapshot.secrets,
            expected_fingerprint=snapshot.fingerprint,
            expected_key=snapshot.key,
        )
        if record is None:
            discarded = True
            status = _discarded_probe_status(cfg_now, snapshot)
            msg = f"「{snapshot.target.name}」{_PROBE_CONFIG_CHANGED}"
        else:
            status = _status_for_target(cfg_now, current, record, False)
            if not ok and issue is not None:
                msg = snapshot.redact(
                    f"「{snapshot.target.name}」（{current.model}）连不上：{issue.message}"
                )
                fix_payload = _fix_payload(current, issue)
                flash_link = _flash_link_for_issue(current, issue)
            elif not ok:
                msg = snapshot.redact(
                    f"「{snapshot.target.name}」（{current.model}）连不上"
                )
            else:
                msg = snapshot.redact(
                    f"「{snapshot.target.name}」（{current.model}）连接成功：{safe_text}"
                )
    if discarded:
        if _wants_json(request):
            return JSONResponse({
                "ok": False, "message": msg, "detail": msg, "status": status,
                "discarded": True, "fix": None,
            })
        flash(request, msg, "error")
        return redirect(f"/settings#{anchor}")
    if _wants_json(request):
        return JSONResponse({
            "ok": ok, "message": msg, "detail": safe_text, "status": status,
            "discarded": False, "fix": fix_payload,
        })
    flash_message = msg
    if not ok and issue is None:
        # 有 JS 时前端会把 detail 放进折叠的「原始错误」，JSON 的 message 保持不含原始错误（U-12）；
        # 无 JS 的 flash 没有折叠区，未命中诊断规则时附上简短原因，避免只看到「连不上」。
        reason = _brief_ping_reason(safe_text)
        if reason:
            flash_message = snapshot.redact(f"{msg}：{reason}")
    flash(request, flash_message, "ok" if ok else "error", link=flash_link)
    return redirect(f"/settings#{anchor}")


def _capability_text(result: CapabilityResult) -> str:
    if result.status == "ok":
        return "支持"
    if result.status == "failed":
        return "不支持"
    if result.status == "inconclusive":
        return "没测成"
    if result.status == "transport_only":
        return "仅验证传输"
    if result.status == "skipped":
        return "没勾选，没测"
    return result.status or "未知"


async def _probe_capabilities(request: Request, target_ref: str) -> Response:
    """检测能力：只记录规范引用；快照在 _ENV_LOCK 内经单次读取重新解析目标并固定请求。"""
    from .app import sync_cfg_from_disk

    anchor = _anchor_for_ref(target_ref)
    try:
        snapshot = probe_cache.snapshot(request.app.state.cfg, target_ref)
    except probe_cache.ProbeSnapshotError as exc:
        msg = f"「{_anchor_for_ref(target_ref).split('-', 1)[-1]}」{exc}"
        status = _snapshot_cancelled_status(request, target_ref)
        if _wants_json(request):
            return JSONResponse({
                "ok": False, "message": msg, "detail": msg, "results": [], "status": status,
                "discarded": True, "fix": None,
            })
        flash(request, msg, "error")
        return redirect(f"/settings#{anchor}")
    target = snapshot.target
    if not target.is_configured:
        msg = f"「{target.name}」还没有填写型号"
        if _wants_json(request):
            return JSONResponse({"ok": False, "message": msg, "detail": msg, "fix": None})
        flash(request, msg, "error")
        return redirect(f"/settings#{_target_anchor(target)}")
    results = await run_in_threadpool(check_capabilities, snapshot.request_target)
    safe_results = _redacted_results(snapshot, results)
    result_dicts = [result.as_dict() for result in safe_results]
    top_issue = next((result.fix for result in safe_results if result.fix is not None), None)
    all_skipped = not results or all(result.status == "skipped" for result in results)
    cfg_now = sync_cfg_from_disk(request.app)
    current = _current_probe_target(cfg_now, snapshot.target)
    discarded = current is None or not _snapshot_matches(cfg_now, current, snapshot)
    status: dict[str, str]
    fix_payload: dict[str, Any] | None = None
    flash_link: dict[str, str] | None = None
    if discarded:
        status = _discarded_probe_status(cfg_now, snapshot)
        msg = f"「{snapshot.target.name}」{_PROBE_CONFIG_CHANGED}"
    elif all_skipped:
        status = _probe_record_status(cfg_now, current)
        text = "；".join(f"{result.label}：{_capability_text(result)}" for result in safe_results)
        msg = snapshot.redact(f"「{snapshot.target.name}」测下来：{text}")
    else:
        assert current is not None
        record = probe_cache.write_capabilities(
            cfg_now, current, safe_results, fix=top_issue,
            data_dir=snapshot.data_dir,
            redact_secrets=snapshot.secrets,
            expected_fingerprint=snapshot.fingerprint,
            expected_key=snapshot.key,
        )
        if record is None:
            discarded = True
            status = _discarded_probe_status(cfg_now, snapshot)
            msg = f"「{snapshot.target.name}」{_PROBE_CONFIG_CHANGED}"
        else:
            status = _status_for_target(cfg_now, current, record, False)
            text = "；".join(f"{result.label}：{_capability_text(result)}" for result in safe_results)
            msg = snapshot.redact(f"「{snapshot.target.name}」测下来：{text}")
    if not discarded and top_issue is not None and current is not None:
        fix_payload = _fix_payload(current, top_issue)
        flash_link = _flash_link_for_issue(current, top_issue)
    if discarded:
        if _wants_json(request):
            return JSONResponse({
                "ok": False, "message": msg, "detail": msg, "results": [], "status": status,
                "discarded": True, "fix": None,
            })
        flash(request, msg, "error")
        return redirect(f"/settings#{anchor}")
    if _wants_json(request):
        return JSONResponse({
            "ok": True, "message": msg, "results": result_dicts, "status": status,
            "fix": fix_payload,
        })
    flash_message = msg if top_issue is None else f"{msg}；{top_issue.message}"
    flash(
        request, flash_message,
        "error" if any(result.status == "failed" for result in safe_results) else "ok",
        link=flash_link,
    )
    return redirect(f"/settings#{anchor}")


async def _probe_remote(
    request: Request, target: ModelProfile | HarnessChannel, raw_url: str = ""
) -> Response:
    """获取可用型号：API 档案与 Harness 渠道共用同一套 JSON/重定向响应逻辑。"""
    anchor = _target_anchor(target)
    try:
        if raw_url:
            validated_url = config_edit._validate_base_url(raw_url)
            target = target.model_copy(update={"base_url": validated_url, "base_url_env": ""})
        models = await run_in_threadpool(list_remote_models, target)
    except Exception as exc:  # noqa: BLE001 —— 统一先按目标密钥脱敏、再截断
        detail = short_error_for_target(exc, target)
        issue = diagnose(exc, target)
        friendly = f"没查到「{target.name}」的可用型号"
        if issue is not None:
            friendly += f"：{issue.message}"
        if _wants_json(request):
            return JSONResponse({
                "ok": False, "error": friendly, "detail": detail,
                "fix": _fix_payload(target, issue),
            })
        flash(request, friendly, "error", link=_flash_link_for_issue(target, issue))
        return redirect(f"/settings#{anchor}")
    if _wants_json(request):
        return JSONResponse({"ok": True, "models": models, "fix": None})
    preview = "、".join(models[:15]) + (f"……（共 {len(models)} 个）" if len(models) > 15 else "")
    flash(request, f"「{target.name}」可用型号：{preview}" if models else f"「{target.name}」没有查到可用型号")
    return redirect(f"/settings#{anchor}")


@router.post("/settings/models/{name}/test", response_model=None)
async def test_profile(request: Request, name: str) -> Response:
    await read_form(request)
    return await _probe_test(request, f"model:{name}")


@router.post("/settings/models/{name}/capabilities", response_model=None)
async def check_profile_capabilities(request: Request, name: str) -> Response:
    """按档案声明的能力逐项探测；支持 AJAX JSON 与无 JS 表单降级。"""
    await read_form(request)
    return await _probe_capabilities(request, f"model:{name}")


@router.post("/settings/models/{name}/remote", response_model=None)
async def fetch_remote_models(request: Request, name: str) -> Response:
    """查询该模型档案服务端可用的型号列表（支持 AJAX JSON 与无 JS 表单降级）。"""
    form = await read_form(request, SETTINGS_FORM_BYTES)
    profile = request.app.state.cfg.profile(_profile_name(request, name))
    return await _probe_remote(request, profile, form.get("base_url", "").strip())


@router.post("/settings/harnesses/{name}/test", response_model=None)
async def test_harness(request: Request, name: str) -> Response:
    await read_form(request)
    return await _probe_test(request, f"harness:{name}")


@router.post("/settings/harnesses/{name}/capabilities", response_model=None)
async def check_harness_capabilities(request: Request, name: str) -> Response:
    await read_form(request)
    return await _probe_capabilities(request, f"harness:{name}")


@router.post("/settings/harnesses/{name}/remote", response_model=None)
async def fetch_harness_remote_models(request: Request, name: str) -> Response:
    await read_form(request, SETTINGS_FORM_BYTES)
    return await _probe_remote(request, request.app.state.cfg.channel(_harness_name(request, name)))


@router.post("/settings/keys/move")
async def move_keys(request: Request) -> RedirectResponse:
    await read_form(request)

    def change(cfg: AppConfig) -> tuple[None, str]:
        moved = config_edit.move_env_keys(cfg)
        return None, ("已移到凭据管理器：" + "、".join(moved)) if moved else ".env 里没有需要移动的密钥"

    _apply(request, change)
    return redirect("/settings#models")


@router.post("/settings/steps/quick")
async def quick_steps(request: Request) -> RedirectResponse:
    """单模型快速配置：选一个已配置档案（或本机 Harness 渠道），套用所选/全部能力兼容的步骤。"""
    form = await read_form(request, SETTINGS_FORM_BYTES, max_fields=40)
    name = form.get("profile", "").strip()
    try:
        request.app.state.cfg.resolve_target(name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    include_asr = form.get("use_for_asr") == "1"
    chosen_steps, steps_error = _step_selection_from_form(form, require_one=True)
    if steps_error:
        flash(request, steps_error, "error")
        return redirect("/settings#steps")

    def change(cfg: AppConfig) -> tuple[AppConfig, str]:
        previous = dict(cfg.steps)
        updated, applied, skipped = config_edit.apply_single_model(
            cfg, name, include_asr=include_asr, steps=chosen_steps
        )
        target = cfg.resolve_target(name)
        title = target_titles(cfg).get(cfg.ref_for_target(target), name)
        changed = [step for step in applied if updated.steps.get(step) != previous.get(step)]
        msg = f"{len(applied)} 件事都交给了「{title}」" if changed or not applied else f"没有改动，这 {len(applied)} 件事本来就交给「{title}」"
        if include_asr and target.can_transcribe_audio:
            msg += "，录音转文字也交给了它"
        if skipped:
            msg += f"（这几件它做不了，没有交给它：{_step_labels(skipped)}）"
        return updated, msg

    _apply(request, change)
    return redirect("/settings#who")


@router.post("/settings/steps")
async def save_steps(request: Request) -> RedirectResponse:
    form = await read_form(request, SETTINGS_FORM_BYTES)
    steps = {step: form[step] for step in config_edit.STEP_LABELS if form.get(step)}
    _apply(request, lambda cfg: (config_edit.set_steps(cfg, steps), "存好了"))
    return redirect("/settings#steps")


@router.post("/settings/asr")
async def save_asr(request: Request) -> RedirectResponse:
    form = await read_form(request, SETTINGS_FORM_BYTES)
    keys = ("backend", "funasr_preset", "qwen3_size", "device", "model_dir", "llm_profile")
    values = {key: form[key] for key in keys if key in form}
    _apply(request, lambda cfg: (config_edit.set_asr(cfg, values), "存好了，以后按这个办法把录音变成文字"))
    return redirect("/settings#asr")


@router.post("/settings/general")
async def save_general(request: Request) -> RedirectResponse:
    form = await read_form(request)
    workers = int_field(form, "digest_workers", "并发数") or 1
    _apply(request, lambda cfg: (config_edit.set_general(cfg, workers), "存好了"))
    return redirect("/settings#general")


@router.post("/settings/models-download")
async def download_models(request: Request) -> RedirectResponse:
    form = await read_form(request)
    spec = form.get("spec", "")
    if spec not in LOCAL_ASR:
        raise HTTPException(400, "没有这种转文字的办法")
    with library_of(request) as library:
        job_id = enqueue(request, library, None, "download_models", {"spec": spec})
    return redirect(f"/jobs/{job_id}")


@router.post("/settings/diagnostics/bundle")
async def diagnostics_bundle(request: Request) -> Response:
    """生成本机诊断包并在浏览器里下载；包内文本已脱敏，不自动发送到任何地方。"""
    await read_form(request)
    report = await run_in_threadpool(run_doctor, request.app.state.cfg.source)
    try:
        content = await run_in_threadpool(bundle_bytes, report)
    except BundleError as exc:
        raise HTTPException(500, str(exc)) from exc
    filename = f"课程书架-出错记录-{datetime.now():%Y%m%d-%H%M%S}.zip"
    return Response(content=content, media_type="application/zip", headers=attachment_headers(filename))
