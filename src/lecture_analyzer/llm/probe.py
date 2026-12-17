"""测试模型档案能否连通与能力是否真的可用（命令行 `lec models --ping` 和设置页共用）。"""

from __future__ import annotations

import io
import struct
import time
import wave
import zlib
from dataclasses import asdict, dataclass

from pydantic import BaseModel

from .base import AudioPart, HarnessChannel, ImagePart, ModelProfile, TextPart, effective_structured
from .registry import create_provider

PROBE_TIMEOUT_SECONDS = 60.0  # 探活与拉取远端型号列表的短超时（部分中转站或推理型号首包较慢，取 60 秒避免误报）


def short_error(exc: Exception, limit: int = 200) -> str:
    text = " ".join(f"{type(exc).__name__}: {exc}".split())
    return text if len(text) <= limit else text[:limit] + "……"


def _probe_profile(
    profile: ModelProfile | HarnessChannel, *, placeholder_model: bool = False
) -> ModelProfile | HarnessChannel:
    """构造用于探活/列型号的短超时档案：不触发备用档案、超时上限 60 秒且关闭长退避重试。"""
    timeout = min(profile.timeout_s, PROBE_TIMEOUT_SECONDS)
    if isinstance(profile, HarnessChannel):
        updates: dict[str, object] = {
            "fallback_profile": None,
            "timeout_s": timeout,
            "max_retries": 0,
            "stream_idle_override": min(profile.stream_idle_s, PROBE_TIMEOUT_SECONDS),
        }
        if placeholder_model:
            updates["model"] = profile.model or "-"
        return profile.model_copy(update=updates)
    options = {
        **profile.options,
        "stream_idle_s": min(profile.stream_idle_s, PROBE_TIMEOUT_SECONDS),
        "max_retries": 0,
    }
    updates: dict[str, object] = {"fallback_profile": None, "timeout_s": timeout, "options": options}
    if placeholder_model:
        updates["model"] = profile.model or "-"
    return profile.model_copy(update=updates)


def list_remote_models(profile: ModelProfile | HarnessChannel) -> list[str]:
    """查询档案对应服务端的可用型号列表（使用 60 秒短超时，不触发备用档案和长退避）。"""
    probe = _probe_profile(profile, placeholder_model=True)
    return sorted({name.strip() for name in create_provider(probe).list_remote_models() if name and name.strip()})


def ping(profile: ModelProfile | HarnessChannel) -> tuple[bool, str]:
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


@dataclass(frozen=True)
class CapabilityResult:
    key: str  # vision / audio / structured
    label: str
    status: str  # ok 支持 / failed 不支持 / skipped 未声明
    detail: str

    def as_dict(self) -> dict[str, str]:
        return asdict(self)


class _ProbeStructured(BaseModel):
    ok: bool


def _tiny_png(size: int = 8) -> bytes:
    """生成一张纯红色小 PNG，探活用，不依赖图片库或外部文件。"""
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * size for _ in range(size))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)  # 8 位 RGB
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def _silent_wav(milliseconds: int = 100) -> bytes:
    """生成一段极短的 16kHz 单声道静音 WAV，探活用。"""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16_000)
        audio.writeframes(b"\x00\x00" * (16_000 * milliseconds // 1000))
    return buffer.getvalue()


def check_capabilities(profile: ModelProfile | HarnessChannel) -> list[CapabilityResult]:
    """按档案声明的 vision/audio/structured 分别发一个极小请求，返回逐项结果。

    复用各适配器的标准请求路径；沿用探活的 60 秒短超时、不重试、不触发备用档案。
    未声明（vision/audio 为 false，structured 为 prompt）的能力不发请求，直接标为「未声明」。
    """
    audio_declared = bool(profile.can_transcribe_audio)
    checks = [
        ("vision", "看图", bool(profile.vision)),
        ("audio", "听音频", audio_declared),
        ("structured", "结构化输出", effective_structured(profile) != "prompt"),
    ]
    results = [CapabilityResult(key, label, "skipped" if not declared else "failed", "未声明" if not declared else "")
               for key, label, declared in checks]
    if not any(declared for _, _, declared in checks):
        return results

    direct = _probe_profile(profile)
    if audio_declared and not direct.audio:
        direct = direct.model_copy(update={"audio": True})
    try:
        provider = create_provider(direct)
    except Exception as exc:  # noqa: BLE001 —— 配置或 SDK 初始化错误，统一显示摘要
        return [result if result.status == "skipped" else
                CapabilityResult(result.key, result.label, "failed", short_error(exc)) for result in results]

    requests = {
        "vision": lambda: provider.generate_text(
            [TextPart("请只回复 OK。"), ImagePart(_tiny_png(), "image/png")],
            max_tokens=min(direct.max_output, 2048),
        ),
        "audio": lambda: provider.generate_text(
            [TextPart("请只回复 OK。"), AudioPart(_silent_wav(), "audio/wav")],
            max_tokens=min(direct.max_output, 2048),
        ),
        "structured": lambda: provider.generate_structured(
            [TextPart('请只输出一个 JSON 对象：{"ok": true}')], _ProbeStructured,
            max_tokens=min(direct.max_output, 2048), retry_invalid=False,
        ),
    }
    for index, (key, label, declared) in enumerate(checks):
        if not declared:
            continue
        try:
            requests[key]()
        except Exception as exc:  # noqa: BLE001 —— 各家 SDK 异常不同，统一转成界面说明
            results[index] = CapabilityResult(key, label, "failed", short_error(exc))
        else:
            results[index] = CapabilityResult(key, label, "ok", "支持")
    return results
