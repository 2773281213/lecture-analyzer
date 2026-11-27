"""测试模型档案能否连通：发一个很短的请求（命令行 `lec models --ping` 和设置页的「测试连接」共用）。"""

from __future__ import annotations

import time

from .base import ModelProfile, TextPart
from .registry import create_provider

PROBE_TIMEOUT_SECONDS = 60.0  # 探活与拉取远端型号列表的短超时（部分中转站或推理型号首包较慢，取 60 秒避免误报）


def short_error(exc: Exception, limit: int = 200) -> str:
    text = " ".join(f"{type(exc).__name__}: {exc}".split())
    return text if len(text) <= limit else text[:limit] + "……"


def _probe_profile(profile: ModelProfile, *, placeholder_model: bool = False) -> ModelProfile:
    """构造用于探活/列型号的短超时档案：不触发备用档案、超时上限 60 秒且关闭长退避重试。"""
    timeout = min(profile.timeout_s, PROBE_TIMEOUT_SECONDS)
    options = {
        **profile.options,
        "stream_idle_s": min(profile.stream_idle_s, PROBE_TIMEOUT_SECONDS),
        "max_retries": 0,
    }
    updates: dict[str, object] = {"fallback_profile": None, "timeout_s": timeout, "options": options}
    if placeholder_model:
        updates["model"] = profile.model or "-"
    return profile.model_copy(update=updates)


def list_remote_models(profile: ModelProfile) -> list[str]:
    """查询档案对应服务端的可用型号列表（使用 60 秒短超时，不触发备用档案和长退避）。"""
    probe = _probe_profile(profile, placeholder_model=True)
    return sorted({name.strip() for name in create_provider(probe).list_remote_models() if name and name.strip()})


def ping(profile: ModelProfile) -> tuple[bool, str]:
    """返回（是否可用，说明）；说明里只有耗时、用量或错误信息，不含密钥。"""
    started = time.perf_counter()
    direct = _probe_profile(profile)
    try:
        result = create_provider(direct).generate_text(
            [TextPart("请只回复：OK")],
            effort="low" if direct.supports_effort else None,
            max_tokens=min(direct.max_output, 2048),
        )
    except Exception as exc:  # noqa: BLE001 —— 各家 SDK 的异常类型不同，统一转成说明
        return False, short_error(exc)
    usage = result.usage
    return True, f"{time.perf_counter() - started:.1f}s，输入 {usage.input_tokens} / 输出 {usage.output_tokens} token"
