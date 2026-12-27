"""测试模型档案能否连通与能力是否真的可用（命令行 `lec models --ping` 和设置页共用）。

C-8 语义探针：
- 看图：96×32 PNG 三条竖色带，从红/绿/蓝/黄里随机取 3 种排列（共 24 种），提示词不给示例序列，
  解析时优先整串精确匹配，否则取回复末尾最后一段连续的 [RGBY]{3}；
- 听音：内置 `llm/assets/probe_482.wav`（16kHz 单声道 TTS 朗读「四八二」）；文件缺失时退回静音样本，
  并把结果标为 transport_only；
- 结构化：字段名只写在 JSON Schema 里（sum_7f / sky_k2），提示词只要求计算 17+25 和判断天空颜色；
- supports_effort 为 true 时所有探针统一传 effort=low；截断按 TruncatedOutputError 判为 inconclusive；
- 不做 effort 差分重试探针。随机色序的随机猜测基线为 1/24，实际误报率用多轮种子回放估计。
"""

from __future__ import annotations

import io
import random
import re
import struct
import time
import wave
import zlib
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from .base import (
    AudioPart,
    HarnessChannel,
    ImagePart,
    ModelProfile,
    TextPart,
    TruncatedOutputError,
    effective_structured,
)
from .error_hints import NOT_TESTED_CODES, Issue, diagnose, structured_fallback
from .registry import create_provider

PROBE_TIMEOUT_SECONDS = 60.0  # 探活与拉取远端型号列表的短超时（部分中转站或推理型号首包较慢，取 60 秒避免误报）
VISION_GUESS_BASELINE = "随机猜测基线为 1/24"
PROBE_AUDIO_PATH = Path(__file__).resolve().parent / "assets" / "probe_482.wav"
_PROBE_COLORS: dict[str, tuple[int, int, int]] = {
    "R": (255, 0, 0),
    "G": (0, 255, 0),
    "B": (0, 0, 255),
    "Y": (255, 255, 0),
}
_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}


def _probe_secrets(profile: ModelProfile | HarnessChannel) -> tuple[str, ...]:
    """本次快照实际使用的密钥（快照副本的 api_key 返回冻结值）；用于截断前精确脱敏。"""
    if not isinstance(profile, ModelProfile):
        return ()
    try:
        secret = profile.api_key()
    except Exception:  # noqa: BLE001 —— 凭据读取失败时不阻断探测
        secret = None
    return (str(secret),) if secret else ()


def _redact_known(text: Any, secrets: Sequence[str]) -> str:
    value = str(text or "")
    for secret in sorted({str(item) for item in secrets if item}, key=len, reverse=True):
        value = value.replace(secret, "***")
    return value


def short_error(exc: Exception, limit: int = 200, *, secrets: Sequence[str] = ()) -> str:
    raw = f"{type(exc).__name__}: {exc}"
    redacted = _redact_known(raw, secrets)
    text = " ".join(redacted.split())
    text = _redact_known(text, secrets)
    return text if len(text) <= limit else text[:limit] + "……"


def short_error_for_target(
    exc: Exception, target: ModelProfile | HarnessChannel, limit: int = 200, *, secrets: Sequence[str] = ()
) -> str:
    """按目标密钥做完整脱敏后再截断（复用 C-9 探测快照脱敏；先脱敏，后截断）。"""
    raw = f"{type(exc).__name__}: {exc}"
    body = getattr(exc, "body", None)
    if body is not None:
        raw += f" {body}"
    try:
        from .probe_cache import redact_for_target

        redacted = redact_for_target(target, raw)
    except Exception:  # noqa: BLE001 —— 脱敏失败时至少做已知密钥精确替换
        redacted = _redact_known(raw, secrets)
    text = " ".join(redacted.split())
    text = _redact_known(text, secrets)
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


def _probe_reply_text(result: Any) -> str:
    """取 generate_text 的文本结果；兼容 .text 与旧的 .output 两种形状。"""
    text = getattr(result, "text", None)
    if text is None:
        text = getattr(result, "output", "")
    return str(text or "")


_OK_RE = re.compile(r"(?<![A-Za-z0-9_])OK(?![A-Za-z0-9_])", re.IGNORECASE)


def ping_detailed(
    profile: ModelProfile | HarnessChannel,
) -> tuple[bool, str, Issue | None]:
    """测试连接并返回（是否可用，脱敏后的说明，结构化诊断 Issue 或 None）。

    与 ping() 使用同一套请求逻辑；失败时按异常类型与状态码翻译成 Issue（C-16），
    说明文字先按快照密钥脱敏再截断。ping() 保持返回 2 元组，供旧调用方使用。
    """
    started = time.perf_counter()
    secrets = _probe_secrets(profile)
    direct = _probe_profile(profile)
    try:
        result = create_provider(direct).generate_text(
            [TextPart("请只回复：OK")],
            effort="low" if direct.supports_effort else None,
            max_tokens=min(direct.max_output, 2048),
        )
    except Exception as exc:  # noqa: BLE001 —— 各家 SDK 的异常类型不同，统一转成说明
        detail = short_error_for_target(exc, direct, secrets=secrets)
        issue = diagnose(exc, direct)
        if issue is not None:
            issue = Issue(
                level=issue.level, code=issue.code, target=issue.target, field=issue.field,
                message=_redact_known(issue.message, secrets), suggested=issue.suggested,
            )
        return False, detail, issue
    reply = _probe_reply_text(result)
    safe_reply = _redact_known(reply, secrets)
    excerpt = " ".join(safe_reply.split())[:100]
    if not reply.strip():
        return False, "回复为空", None
    usage = result.usage
    detail = f"{time.perf_counter() - started:.1f}s，输入 {usage.input_tokens} / 输出 {usage.output_tokens} token"
    if not _OK_RE.search(reply):
        detail += f"；已连通，但模型没有按要求只回复 OK（回复：{excerpt or '（空）'}）"
    return True, _redact_known(detail, secrets), None


def ping(profile: ModelProfile | HarnessChannel) -> tuple[bool, str]:
    """返回（是否可用，说明）；说明里只有耗时、用量或错误信息，不含密钥。

    测试连接用于验证连通性与鉴权：请求成功并返回非空内容即判为连接通过；
    回复缺少独立的 OK 只在说明里附提示，不再判失败（Claude 拍板的 D5 调整）。
    """
    ok, detail, _issue = ping_detailed(profile)
    return ok, detail


@dataclass(frozen=True)
class CapabilityResult:
    key: str  # vision / audio / structured
    label: str
    status: str  # ok 支持 / failed 不支持 / skipped 未声明 / inconclusive 结论不明 / transport_only 只验证传输
    detail: str
    effective_mode: str = ""
    fix: Issue | None = field(default=None)

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.fix is not None:
            data["fix"] = asdict(self.fix)
        return data


class _ProbeStructured(BaseModel):
    """结构化探针：字段名只存在于 schema 里，提示词不出现。"""

    sum_7f: int
    sky_k2: Literal["red", "green", "blue"]


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def _encode_png(width: int, height: int, rows: list[bytes]) -> bytes:
    raw = b"".join(b"\x00" + row for row in rows)
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)  # 8 位 RGB
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(raw))
        + _png_chunk(b"IEND", b"")
    )


def _tiny_png(size: int = 8) -> bytes:
    """生成一张纯红色小 PNG（保留给旧测试与提示词示例用）。"""
    rows = [b"\xff\x00\x00" * size for _ in range(size)]
    return _encode_png(size, size, rows)


def _band_png(sequence: str, width: int = 96, height: int = 32) -> bytes:
    """按 R/G/B/Y 三色顺序生成三条竖色带的 PNG；宽度按比例切分，保证 96×32。"""
    if len(sequence) != 3 or any(char not in _PROBE_COLORS for char in sequence):
        raise ValueError(f"色带序列必须是 R/G/B/Y 中的 3 个字符：{sequence!r}")
    row = bytearray()
    for x in range(width):
        row.extend(_PROBE_COLORS[sequence[min(x * 3 // width, 2)]])
    return _encode_png(width, height, [bytes(row) for _ in range(height)])


def _random_band_sequence(rng: Any = None) -> str:
    """从 R/G/B/Y 中随机取 3 种排列（没有重复，共 24 种）。"""
    source = rng if rng is not None else random.SystemRandom()
    return "".join(source.sample("RGBY", 3))


_VISION_WRAPPERS = "\"'“”‘’()（）[]【】{}<>《》「」『』"
_VISION_PUNCT = " \t\r\n。．.!！?？,，;；:：、"
_VISION_TRAIL_CHARS = _VISION_PUNCT + _VISION_WRAPPERS
_VISION_OPEN_WRAPPERS = "\"'“‘（([【《「『<{"
_VISION_TAIL_RE = re.compile(r"(?<![A-Za-z0-9_])([RGBY]{3})$")
_VISION_NEGATED_RE = re.compile(
    r"(?:不是|并非|不对|错误|否定|not|isn'?t|is not|wrong)\s*[，,:：]?\s*$",
    re.IGNORECASE,
)


def _vision_reply_matches(reply: str, sequence: str) -> bool:
    """只接受整串答案或位于回复末尾的色序（可带末尾空白/标点）；否定答案与中途猜测不算通过。

    先剥掉答案外围的中英文引号、括号与句末标点，再要求色序前是 ASCII 单词边界，
    最后检查色序前是否带否定词；「不是 RGB，是 GYB」这类纠正后的肯定答案仍通过。
    """
    text = (reply or "").strip().upper()
    if text.strip(_VISION_TRAIL_CHARS).strip() == sequence:
        return True
    work = text.rstrip(_VISION_TRAIL_CHARS)
    match = _VISION_TAIL_RE.search(work)
    if match is None or match.group(1) != sequence:
        return False
    prefix = work[:match.start()].rstrip()
    prefix = prefix.rstrip(_VISION_OPEN_WRAPPERS).rstrip()
    if _VISION_NEGATED_RE.search(prefix):
        return False
    return True


def _silent_wav(milliseconds: int = 100) -> bytes:
    """生成一段 16kHz 单声道静音 WAV（音频样本缺失时的兜底）。"""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16_000)
        audio.writeframes(b"\x00\x00" * (16_000 * milliseconds // 1000))
    return buffer.getvalue()


def _audio_sample() -> tuple[bytes, bool]:
    """返回（音频字节，是否使用了静音兜底）。"""
    path = PROBE_AUDIO_PATH
    try:
        if path.is_file():
            data = path.read_bytes()
            if data.startswith(b"RIFF") and len(data) > 44:
                return data, False
    except OSError:
        pass
    return _silent_wav(2000), True


def _cn_to_number(token: str) -> str:
    """把中文数字片段换算成阿拉伯数字串；「四八二」按逐位读法，含十/百/千按位值换算。"""
    if not token:
        return ""
    if not any(char in _CN_UNITS for char in token):
        return "".join(str(_CN_DIGITS[char]) for char in token if char in _CN_DIGITS)
    total = 0
    current = 0
    for char in token:
        if char in _CN_DIGITS:
            current = _CN_DIGITS[char]
        elif char in _CN_UNITS:
            unit = _CN_UNITS[char]
            if current == 0:
                current = 1
            total += current * unit
            current = 0
    total += current
    return str(total)


_CN_NUMBER_SEP = r"[\s、,，.．·\-]+"  # 中文数字分隔符（保持原样）
_ARABIC_NUMBER_SEP = r"[\s、,，·\-]+"  # 阿拉伯数字分隔符：不含小数点
_CN_DIGIT_CHAR = "[零〇一二三四五六七八九两十百千]"
_CN_QUANTITY_NEXT = "[个位种次共]"  # 后面跟这些字的中文数字是数量说明（如「三个数字」「一共」）
_DIGIT_SEQ_RE = re.compile(rf"\d+(?:{_ARABIC_NUMBER_SEP}\d+)*")


def _join_single_digits(text: str) -> str:
    """找出最长的阿拉伯数字分组序列；整段都是单个数字且两端不紧邻小数或中文数字时才拼接。"""
    def repl(match: re.Match[str]) -> str:
        start, end = match.start(), match.end()
        before = text[max(0, start - 2):start]
        after = text[end:end + 2]
        # 前面是「数字+小数点」或后面是「小数点+数字」：属于小数，整段不拼
        if re.fullmatch(r".?\d[.．]", before) or re.match(r"[.．]\d", after):
            return match.group(0)
        # 两端直接或经分隔符连着中文数字：属于中阿混排的数字序列，整段不拼；
        # 右侧中文数字若紧跟量词/「共」（如「三个数字」「一共」），属于数量说明，豁免
        if re.search(rf"{_CN_DIGIT_CHAR}(?:{_ARABIC_NUMBER_SEP})?$", text[:start]) or re.match(
            rf"(?:{_ARABIC_NUMBER_SEP})?{_CN_DIGIT_CHAR}(?!{_CN_QUANTITY_NEXT})", text[end:]
        ):
            return match.group(0)
        groups = re.split(_ARABIC_NUMBER_SEP, match.group(0))
        # 整段都是单个数字（至少两个）才拼；含多位数分组则整段原样保留
        if len(groups) >= 2 and all(len(group) == 1 for group in groups):
            return "".join(groups)
        return match.group(0)

    return _DIGIT_SEQ_RE.sub(repl, text)


def _spoken_numbers(text: str) -> list[str]:
    text = (text or "").strip()
    # 先把「四、八、二」这类分隔中文数字拼成连续的「四八二」，再处理分隔开的单个阿拉伯数字
    text = re.sub(
        rf"(?<=[零〇一二三四五六七八九两]){_CN_NUMBER_SEP}(?=[零〇一二三四五六七八九两])",
        "",
        text,
    )
    text = _join_single_digits(text)
    tokens = re.findall(r"\d+|[零〇一二三四五六七八九两十百千]+", text)
    values: list[str] = []
    for token in tokens:
        if token.isdigit():
            values.append(token)
        else:
            value = _cn_to_number(token)
            if value:
                values.append(value)
    return values


def _audio_reply_matches(reply: str, expected: str = "482") -> bool:
    return expected in _spoken_numbers(reply)


def _structured_fix(target: ModelProfile | HarnessChannel) -> Issue | None:
    """结构化失败时按当前生效模式往下一档给建议（已经是 prompt 时不给）。"""
    mode = effective_structured(target)
    suggested = structured_fallback(target)
    if suggested is None:
        return None
    return Issue(
        level="hint",
        code="cap.structured_failure",
        target=target.name,
        field="structured",
        message=f"结构化输出失败，建议将 structured 改为 {suggested}（当前生效方式：{mode}）",
        suggested=suggested,
    )


def check_capabilities(
    profile: ModelProfile | HarnessChannel, *, rng: Any = None
) -> list[CapabilityResult]:
    """按档案声明的 vision/audio/structured 分别发一个语义探针，返回逐项结果。

    复用各适配器的标准请求路径；沿用探活的 60 秒短超时、不重试、不触发备用档案。
    未声明（vision/audio 为 false，structured 为 prompt）的能力不发请求，直接标为「未声明」。
    所有探针在 supports_effort 时统一传 effort=low；输出被截断判为 inconclusive。
    """
    audio_declared = bool(profile.can_transcribe_audio)
    secrets = _probe_secrets(profile)
    checks = [
        ("vision", "看图", bool(profile.vision)),
        ("audio", "听音频", audio_declared),
        ("structured", "结构化输出", effective_structured(profile) != "prompt"),
    ]
    effective_mode = effective_structured(profile)
    results = [
        CapabilityResult(
            key, label, "skipped" if not declared else "failed", "未声明" if not declared else "",
            effective_mode=effective_mode,
        )
        for key, label, declared in checks
    ]
    if not any(declared for _, _, declared in checks):
        return results

    direct = _probe_profile(profile)
    if audio_declared and not direct.audio:
        direct = direct.model_copy(update={"audio": True})
    try:
        provider = create_provider(direct)
    except Exception as exc:  # noqa: BLE001 —— 配置或 SDK 初始化错误，统一显示摘要
        fix = diagnose(exc, direct)
        return [
            result if result.status == "skipped"
            else CapabilityResult(  # 连工具或 SDK 都没起来，等于没测
                result.key, result.label, "inconclusive",
                short_error_for_target(exc, direct, secrets=secrets),
                effective_mode=effective_mode, fix=fix,
            )
            for result in results
        ]

    effort = "low" if direct.supports_effort else None
    max_tokens = min(direct.max_output, 2048)
    band_sequence = ""
    if bool(profile.vision):
        band_sequence = _random_band_sequence(rng)
    audio_bytes, audio_fallback = _audio_sample() if audio_declared else (b"", False)

    def probe_vision() -> CapabilityResult:
        png = _band_png(band_sequence)
        prompt = (
            "图片中有三条竖向色带。请从左到右，用 R（红）、G（绿）、B（蓝）、Y（黄）中的字母"
            "表示每条色带的颜色，只回复 3 个字母，不要解释。"
        )
        result = provider.generate_text(
            [TextPart(prompt), ImagePart(png, "image/png")],
            effort=effort, max_tokens=max_tokens,
        )
        reply = _probe_reply_text(result)
        if _vision_reply_matches(reply, band_sequence):
            return CapabilityResult(
                "vision", "看图", "ok", "支持", effective_mode=effective_mode,
            )
        safe_reply = _redact_known(reply, secrets)
        excerpt = " ".join(safe_reply.split())[:80] or "（空回复）"
        return CapabilityResult(
            "vision", "看图", "failed",
            f"色序不正确（回复：{excerpt}；{VISION_GUESS_BASELINE}）",
            effective_mode=effective_mode,
        )

    def probe_audio() -> CapabilityResult:
        prompt = (
            "请听这段音频，把听到的三个数字写出来；只回复数字，不要解释。"
        )
        result = provider.generate_text(
            [TextPart(prompt), AudioPart(audio_bytes, "audio/wav")],
            effort=effort, max_tokens=max_tokens,
        )
        reply = _probe_reply_text(result)
        safe_reply = _redact_known(reply, secrets)
        if audio_fallback:
            excerpt = " ".join(safe_reply.split())[:80] or "（空回复）"
            return CapabilityResult(
                "audio", "听音频", "transport_only",
                f"音频样本缺失，仅验证了传输（回复：{excerpt}）",
                effective_mode=effective_mode,
            )
        if _audio_reply_matches(reply, "482"):
            return CapabilityResult("audio", "听音频", "ok", "支持", effective_mode=effective_mode)
        excerpt = " ".join(safe_reply.split())[:80] or "（空回复）"
        return CapabilityResult(
            "audio", "听音频", "failed", f"听到的数字不是 482（回复：{excerpt}）",
            effective_mode=effective_mode,
        )

    def probe_structured() -> CapabilityResult:
        prompt = (
            "请计算 17 + 25，并说出天空通常是什么颜色（red、green、blue 三选一）。"
            "按要求的 JSON 结构只输出结果，不要解释。"
        )
        result = provider.generate_structured(
            [TextPart(prompt)], _ProbeStructured,
            effort=effort, max_tokens=max_tokens, retry_invalid=False,
        )
        output = result.output
        if output.sum_7f == 42 and output.sky_k2 == "blue":
            return CapabilityResult(
                "structured", "结构化输出", "ok", "支持", effective_mode=effective_mode,
            )
        fix = _structured_fix(profile)
        detail = f"返回内容不符合预期（sum_7f={output.sum_7f}，sky_k2={output.sky_k2}）"
        if fix is not None:
            detail += f"；{fix.message}"
        return CapabilityResult(
            "structured", "结构化输出", "failed", detail,
            effective_mode=effective_mode, fix=fix,
        )

    runners = {
        "vision": probe_vision,
        "audio": probe_audio,
        "structured": probe_structured,
    }
    for index, (key, label, declared) in enumerate(checks):
        if not declared:
            continue
        try:
            results[index] = runners[key]()
        except TruncatedOutputError as exc:
            results[index] = CapabilityResult(
                key, label, "inconclusive",
                f"输出被截断，结论不明：{short_error_for_target(exc, direct, secrets=secrets)}",
                effective_mode=effective_mode,
            )
        except Exception as exc:  # noqa: BLE001 —— 各家 SDK 异常不同，统一转成界面说明
            fix = diagnose(exc, direct) or (_structured_fix(profile) if key == "structured" else None)
            detail = short_error_for_target(exc, direct, secrets=secrets)
            if fix is not None and key == "structured" and fix.code == "cap.structured_failure":
                detail += f"；{fix.message}"
            missed = isinstance(exc, (ConnectionError, TimeoutError)) or (fix is not None and fix.code in NOT_TESTED_CODES)
            results[index] = CapabilityResult(
                key, label, "inconclusive" if missed else "failed", _redact_known(detail, secrets),
                effective_mode=effective_mode, fix=fix,
            )
    return results
