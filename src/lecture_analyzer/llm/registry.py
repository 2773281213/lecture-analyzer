"""适配器注册表：把模型档案（config.toml）变成可调用的 LLMProvider 实例。

新增一种接入方式：在 _ADAPTERS 里加一行"类型名 → 模块:类名"。
同一接入方式下的新模型：只改 config.toml，不用动代码。
档案配了 options.fallback 时，这里会把它包成 FallbackProvider：主模型拒答就换下一个档案。
"""

from __future__ import annotations

import importlib

from .base import HarnessChannel, LLMError, LLMProvider, ModelProfile

# 延迟导入：只有真正用到某家模型时才加载它的 SDK
_ADAPTERS: dict[str, str] = {
    "anthropic": "lecture_analyzer.llm.anthropic_adapter:AnthropicProvider",
    "gemini": "lecture_analyzer.llm.gemini_adapter:GeminiProvider",
    "openai_compat": "lecture_analyzer.llm.openai_compat:OpenAICompatProvider",
}


def adapter_types() -> list[str]:
    return list(_ADAPTERS)


def create_provider(target: ModelProfile | HarnessChannel) -> LLMProvider:
    provider = _build(target)
    fallback = target.fallback_profile
    if fallback is None:
        return provider
    from .fallback import FallbackProvider  # 延迟导入：多数档案没有备用

    return FallbackProvider(provider, lambda: create_provider(fallback))


def _build(target: ModelProfile | HarnessChannel) -> LLMProvider:
    if isinstance(target, HarnessChannel):
        from .harness_adapter import HarnessProvider

        return HarnessProvider(target)
    adapter = _ADAPTERS.get(target.adapter)
    if adapter is None:
        raise LLMError(f"未知的适配器类型：{target.adapter}（可选：{', '.join(_ADAPTERS)}）")
    module_name, class_name = adapter.split(":")
    provider_cls = getattr(importlib.import_module(module_name), class_name)
    return provider_cls(target)
