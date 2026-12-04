"""设置页与课程页共用的「模型档案 / 本机 Harness」分组下拉选项构造。

全站下拉统一口径：API 档案 value="<name>"，Harness 渠道 value="harness:<name>"（课程转写再加 "llm:" 前缀）。
两个 <optgroup>（API / 中转站、本机 Harness）与「（不存在）」占位项只在这里构造一次，
设置页的 5 处下拉和课程页都调用，避免各模板里各写一遍循环判断。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..config import AppConfig
from ..llm import HarnessChannel, ModelProfile


def canonical_profile_ref(cfg: AppConfig, ref: str) -> str | None:
    """把引用规范成与选项一致的口径：Harness 渠道 harness:<name>，API 档案裸名；解析失败返回 None。

    旧配置或手改配置写了裸名 agy_gemini 时，也能规范成 harness:agy_gemini 来匹配选中项。
    """
    target = cfg._resolve_optional_target(ref)
    if isinstance(target, HarnessChannel):
        return f"harness:{target.name}"
    if isinstance(target, ModelProfile):
        return target.name
    return None


@dataclass
class GroupedProfileOptions:
    """两个 <optgroup> 的选项，以及当前引用指向不存在目标时的「（不存在）」占位项。"""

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
      「（不存在）」占位项，防止保存时静默篡改引用。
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

    def add(name: str, target: ModelProfile | HarnessChannel, is_harness: bool) -> None:
        ref = (value_prefix + "harness:" + name) if is_harness else (value_prefix + name)
        if allowed is not None and ref not in allowed:
            return
        if exclude is not None and ref == exclude:
            return
        if audio_only and not target.can_transcribe_audio:
            return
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
    if canonical is None and current:
        groups.missing = {"value": current, "label": f"{current}（不存在）", "selected": True}
    return groups
