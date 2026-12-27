"""设置页与课程页共用的「模型档案 / 本机 Harness」分组下拉选项构造。

全站下拉统一口径：API 档案 value="<name>"，Harness 渠道 value="harness:<name>"（课程转写再加 "llm:" 前缀）。
两个 <optgroup>（API / 中转站、本机 Harness）与「（不存在）」占位项只在这里构造一次，
设置页的 5 处下拉和课程页都调用，避免各模板里各写一遍循环判断。
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Any

from ..config import AppConfig, ConfigError
from ..dataflow import DataFlowRow
from ..llm import HarnessChannel, ModelProfile
from ..llm.harness.discovery import get_harness_spec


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


_TOOL_TITLES = {"antigravity": "Gemini", "claude-code": "Claude", "codex": "Codex", "deepseek-harness": "DeepSeek"}
_KEY_TITLES = {
    "claude": "Claude", "gpt": "GPT", "openai": "GPT", "gemini": "Gemini", "deepseek": "DeepSeek",
    "qwen": "千问", "kimi": "Kimi", "glm": "GLM", "openrouter": "OpenRouter",
}


def _plain_title(target: ModelProfile | HarnessChannel) -> str:
    if isinstance(target, HarnessChannel):
        return f"{_TOOL_TITLES.get(target.harness_kind, target.name)}（本机）"
    title = _KEY_TITLES.get(target.name.lower())
    return f"{title}（自己的密钥）" if title else target.name


def target_titles(cfg: AppConfig) -> dict[str, str]:
    """每个账号和工具在界面上叫什么：引用 → 名称。认得的写「Gemini（本机）」，重名的后面带上配置里的名字。"""
    targets = [*(p for p in cfg.models.values() if not p.is_harness), *cfg.harnesses.values()]
    plain = {cfg.ref_for_target(target): _plain_title(target) for target in targets}
    counts = Counter(plain.values())
    return {
        ref: f"{title[:-1]}，{ref.split(':', 1)[-1]}）" if counts[title] > 1 and title.endswith("）") else title
        for ref, title in plain.items()
    }


@dataclass(frozen=True)
class Unready:
    """还用不了的一个账号或工具：叫什么、哪些事要用它、为什么用不了。"""

    name: str
    steps: list[str]
    reason: str


def named_unready(cfg: AppConfig, unready: list[tuple[str, list[str]]]) -> list[Unready]:
    """还没准备好的模型（views.unready_models 的结果）换成设置里别处用的叫法，写明各自缺什么。"""
    titles = target_titles(cfg)
    return [Unready(titles.get(name, name), steps, unready_reason(cfg, name)) for name, steps in unready]


def unready_reason(cfg: AppConfig, ref: str) -> str:
    """这个账号或工具为什么用不了：没找到程序、缺型号、缺地址、没填密钥各说各的（和设置里的说法一样）。"""
    target = cfg._resolve_optional_target(ref)
    if target is None:
        return "设置里没有它，要换一个"
    if not target.is_configured:
        return "还没填型号"
    if isinstance(target, HarnessChannel):
        spec = get_harness_spec(target.harness_kind)
        if spec is None:
            return "不认识这个工具，要换一个"
        if target.harness_command.lower().endswith(".ps1"):
            return "填的程序是 .ps1，用不了，要换成 .exe 或 .cmd"
        return f"电脑上没找到 {spec.display_name}，重新找一遍，或者换一个"
    return "还没填地址" if target.missing_base_url else "还没填密钥"


def shown_rows(cfg: AppConfig, rows: list[DataFlowRow]) -> list[DataFlowRow]:
    """「我的内容会发给谁」里的账号和工具，换成设置里别处用的叫法；两样东西重名、分不清时照原样写。"""
    titles, names = target_titles(cfg), {}
    for target in [*(p for p in cfg.models.values() if not p.is_harness), *cfg.harnesses.values()]:
        title = titles[cfg.ref_for_target(target)]
        for key in (target.name, cfg.ref_for_target(target), f"{target.name}（本机）"):
            names[key] = title if names.get(key, title) == title else key
    return [replace(row, profile=names.get(row.profile, row.profile),
                    fallbacks=tuple(replace(f, name=names.get(f.name, f.name)) for f in row.fallbacks)) for row in rows]


def _unavailable_reason(cfg: AppConfig, target: ModelProfile | HarnessChannel) -> str:
    """当前保留项不可用的简短原因（零预算写具体数值，其余写可读原因）。"""
    try:
        cfg.ensure_target_usable(target)
    except ConfigError as exc:
        match = re.search(r"输入预算为\s*(-?\d+)", str(exc))
        if match:
            return f"输入预算为 {match.group(1)}"
        return "现在用不了"
    if not target.is_configured:
        return "还没填型号"
    if isinstance(target, ModelProfile) and target.missing_base_url:
        return "还没填地址"
    return "做不了这件事"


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
    titles = target_titles(cfg)
    emitted_values: set[str] = set()

    def add(target: ModelProfile | HarnessChannel, is_harness: bool) -> None:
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
            "label": f"{label_prefix}{titles[cfg.ref_for_target(target)]} · {target.model or '还没填型号'}",
            "selected": ref == selected_value,
        }
        option.update((attrs or {}).get(ref, {}))
        (groups.harness if is_harness else groups.api).append(option)

    for profile in cfg.models.values():
        if profile.is_harness:
            continue  # 旧格式 harness 条目以 HarnessChannel 出现一次，不混入 API 组
        add(profile, False)
    for channel in cfg.harnesses.values():
        add(channel, True)
    if current and selected_value not in emitted_values:
        target = cfg._resolve_optional_target(raw)
        if canonical is None or target is None:
            groups.missing = {"value": current, "label": f"{current}（已经不在了）", "selected": True}
        else:
            label = f"{titles[canonical]}（用不了：{_unavailable_reason(cfg, target)}）"
            groups.missing = {"value": current, "label": label, "selected": True}
    return groups
