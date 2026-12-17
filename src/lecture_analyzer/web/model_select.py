"""设置页与课程页共用的「模型档案 / 本机 Harness」分组下拉选项构造。

全站下拉统一口径：API 档案 value="<name>"，Harness 渠道 value="harness:<name>"（课程转写再加 "llm:" 前缀）。
两个 <optgroup>（API / 中转站、本机 Harness）与「（不存在）」占位项只在这里构造一次，
设置页的 5 处下拉和课程页都调用，避免各模板里各写一遍循环判断。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..config import AppConfig, ConfigError
from ..llm import HarnessChannel, ModelProfile


def canonical_profile_ref(cfg: AppConfig, ref: str) -> str | None:
    """把引用规范成与选项一致的口径：Harness 写 harness:<name>，API 冲突时写 model:<name>。

    解析失败返回 None。旧配置或手改配置写了裸名 agy_gemini 时，也能规范成 harness:agy_gemini
    来匹配选中项；同名 API 与 Harness 并存时 API 带 model: 前缀，避免选中项或提交值歧义。
    """
    target = cfg._resolve_optional_target(ref)
    if isinstance(target, HarnessChannel):
        return f"harness:{target.name}"
    if isinstance(target, ModelProfile):
        return cfg.ref_for_target(target)
    return None


def _unavailable_reason(cfg: AppConfig, target: ModelProfile | HarnessChannel) -> str:
    """当前保留项不可用的简短原因（零预算写具体数值，其余写可读原因）。"""
    try:
        cfg.ensure_target_usable(target)
    except ConfigError as exc:
        match = re.search(r"输入预算为\s*(-?\d+)", str(exc))
        if match:
            return f"输入预算为 {match.group(1)}"
        return "当前不可用"
    if not target.is_configured:
        return "未填写型号"
    if isinstance(target, ModelProfile) and target.missing_base_url:
        return "缺少接口地址"
    return "不满足当前筛选条件"


@dataclass
class GroupedProfileOptions:
    """两个 <optgroup> 的选项，以及当前引用不存在/被过滤时的明确选中占位项。"""

    api: list[dict[str, Any]] = field(default_factory=list)
    harness: list[dict[str, Any]] = field(default_factory=list)
    missing: dict[str, Any] | None = None


def profile_option_groups(
    cfg: AppConfig,
    current: str = "",
    *,
    allowed: set[str] | None = None,
    audio_only: bool = False,
    exclude: str | None = None,
    value_prefix: str = "",
    label_prefix: str = "",
    attrs: dict[str, dict[str, Any]] | None = None,
) -> GroupedProfileOptions:
    """构造「API / 中转站」与「本机 Harness」两组选项。

    - current 先经 canonical_profile_ref 规范成选中值；解析失败时保留一条 value=current 的
      「（不存在）」占位项；目标存在但被 allowed/能力/预算等过滤掉时，也保留一条明确
      selected 的「（不可用：原因）」占位项，防止保存时静默篡改引用。
    - allowed 只列给定引用集合内的目标（各步骤按能力筛选、fallback 按已就绪筛选）；
    - audio_only 只列 can_transcribe_audio 的目标（大模型转写下拉）；
    - exclude 排除某个引用（渠道卡片自己的 fallback 下拉）；
    - value_prefix / label_prefix 供课程页生成 "llm:<ref>" / 「大模型转写：」这类变体；
    - attrs 按引用附加额外属性（单模型快速配置的 data-steps）。
    """
    raw = current
    if value_prefix and current.startswith(value_prefix):
        raw = current[len(value_prefix):]
    canonical = canonical_profile_ref(cfg, raw)
    selected_value = (value_prefix + canonical) if canonical is not None else current
    groups = GroupedProfileOptions()
    emitted_values: set[str] = set()

    def add(name: str, target: ModelProfile | HarnessChannel, is_harness: bool) -> None:
        ref = value_prefix + cfg.ref_for_target(target)
        if allowed is not None and ref not in allowed:
            return
        if exclude is not None and ref == exclude:
            return
        if audio_only:
            if not target.can_transcribe_audio:
                return
            try:
                cfg.ensure_target_usable(target)
            except ConfigError:
                return
        emitted_values.add(ref)
        option: dict[str, Any] = {
            "value": ref,
            "label": f"{label_prefix}{name}（{target.model or '未填型号'}）",
            "selected": ref == selected_value,
        }
        option.update((attrs or {}).get(ref, {}))
        (groups.harness if is_harness else groups.api).append(option)

    for name, profile in cfg.models.items():
        if profile.is_harness:
            continue  # 旧格式 harness 条目以 HarnessChannel 出现一次，不混入 API 组
        add(name, profile, False)
    for name, channel in cfg.harnesses.items():
        add(name, channel, True)
    if current and selected_value not in emitted_values:
        target = cfg._resolve_optional_target(raw)
        if canonical is None or target is None:
            groups.missing = {"value": current, "label": f"{current}（不存在）", "selected": True}
        else:
            label = f"{target.name}（不可用：{_unavailable_reason(cfg, target)}）"
            groups.missing = {"value": current, "label": label, "selected": True}
    return groups
