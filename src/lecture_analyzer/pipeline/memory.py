"""按模型的上下文预算组装输入：整理笔记的分段与合并，以及跨讲整合、总复习输入的按序裁剪。

token 按"字数 × 档案的 tokens_per_char"估算（M0 实测的换算比例）。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Sequence

from ..llm import HarnessChannel, ModelProfile
from ..schemas import KnowledgePointNote, LectureNotes
from ..textnorm import normalize_zh

OUTPUT_RATIO = 0.35  # 笔记输出约为转写输入的 0.3 倍（药理学、病毒学实测），留些余量
OUTPUT_BASE = 1500  # 笔记里与长度无关的部分（标题、大纲等）
SAFETY_TOKENS = 4000  # 估算误差与格式说明的余量
PROMPT_RESERVE_BYTES = 20_000  # 单条消息里留给规则、schema 说明和提问的字节数
# 被裁剪的部分没写 trim_note 时的默认说明（{count} 替换为裁掉的条数）；只有真的裁过才出现
DEFAULT_TRIM_NOTE = "（本部分另有 {count} 条因篇幅被精简或省略）"


class BudgetError(RuntimeError):
    """输入放不进所选模型的上下文。"""


def estimate_tokens(text: str, profile: ModelProfile) -> int:
    return math.ceil(len(text) * profile.tokens_per_char)


def input_budget(profile: ModelProfile | HarnessChannel, cap: int | None = None) -> int:
    """可用于输入的 token：上下文上限减去输出上限和余量；cap 为配置里的预算上限。"""
    budget = profile.max_context - profile.max_output - SAFETY_TOKENS
    return min(budget, cap) if cap else budget


def prompt_byte_budget(profile: ModelProfile | HarnessChannel) -> int:
    """可用于资料正文的单条消息字节预算；0 表示模型没有登记上限。"""
    limit = getattr(profile, "prompt_byte_limit", 0)
    return limit - PROMPT_RESERVE_BYTES if limit else 0


def max_transcript_tokens(
    profile: ModelProfile | HarnessChannel, fixed_tokens: int = 0
) -> float:
    """单段转写最多能放多少 token（不计固定内容与输出预算时的上限）。

    与 plan_windows 里 fits() 的两个条件完全等价：
    - 输入预算：transcript + fixed <= input_budget(profile)；
    - 输出预算：transcript * OUTPUT_RATIO + OUTPUT_BASE <= max_output。
    fixed_tokens 是每段都要带的固定内容（系统提示词、课件）的 token 估算。
    """
    return min(
        input_budget(profile) - fixed_tokens,
        (profile.max_output - OUTPUT_BASE) / OUTPUT_RATIO,
    )


# ---------- 整理笔记的分段 ----------


@dataclass(frozen=True)
class Window:
    start: int  # 起始句子下标（从 0 开始，含）
    end: int  # 结束下标（不含）


def plan_windows(
    line_lengths: Sequence[int], part_starts: Sequence[int], fixed_chars: int, profile: ModelProfile,
    *, line_bytes: Sequence[int] | None = None, fixed_bytes: int = 0,
) -> list[Window]:
    """把一讲的转写分成能放进模型的若干段。

    line_lengths：每句渲染后的字数；part_starts：各节第一句的下标（第 1 节为 0）；
    fixed_chars：每段都要带的固定内容（系统提示词、课件）的字数。
    整讲放得下就一段；否则按节切，单节仍放不下再对半切，最后把相邻的段尽量合并，减少调用次数。
    """
    prefix = [0]
    for length in line_lengths:
        prefix.append(prefix[-1] + length)
    byte_prefix: list[int] | None = None
    if line_bytes is not None:
        byte_prefix = [0]
        for length in line_bytes:
            byte_prefix.append(byte_prefix[-1] + length)
    fixed = math.ceil(fixed_chars * profile.tokens_per_char)
    byte_limit = prompt_byte_budget(profile)

    def fits(window: Window) -> bool:
        transcript = math.ceil((prefix[window.end] - prefix[window.start]) * profile.tokens_per_char)
        if transcript > max_transcript_tokens(profile, fixed):
            return False
        if byte_limit and byte_prefix is not None:
            window_bytes = byte_prefix[window.end] - byte_prefix[window.start]
            if fixed_bytes + window_bytes > byte_limit:
                return False
        return True

    whole = Window(0, len(line_lengths))
    if fits(whole):
        return [whole]
    bounds = sorted({0, *(s for s in part_starts if 0 < s < len(line_lengths)), len(line_lengths)})
    pieces: list[Window] = []
    for start, end in zip(bounds, bounds[1:]):
        pieces.extend(_split_until_fits(Window(start, end), fits))
    return _merge_adjacent(pieces, fits)


def _split_until_fits(window: Window, fits) -> list[Window]:
    if fits(window):
        return [window]
    if window.end - window.start <= 1:
        raise BudgetError("课件或单句转写过长，放不进所选模型的上下文，请换用上下文更大的模型")
    middle = (window.start + window.end) // 2
    return _split_until_fits(Window(window.start, middle), fits) + _split_until_fits(Window(middle, window.end), fits)


def _merge_adjacent(windows: list[Window], fits) -> list[Window]:
    merged = [windows[0]]
    for window in windows[1:]:
        candidate = Window(merged[-1].start, window.end)
        if fits(candidate):
            merged[-1] = candidate
        else:
            merged.append(window)
    return merged


def merge_notes(parts: Sequence[LectureNotes]) -> LectureNotes:
    """把分段整理的笔记合并成一讲：各项按顺序拼接，同名知识点合并要点、出处和时长。"""
    if len(parts) == 1:
        return parts[0]
    titles = list(dict.fromkeys(p.title.strip() for p in parts if p.title.strip()))
    signals = []
    seen_signals: set[tuple[Any, ...]] = set()
    for part in parts:
        for signal in part.signals:
            quote = normalize_zh(signal.quote)
            if quote:
                key: tuple[Any, ...] = (signal.type, quote)
            else:
                key = (signal.type, signal.knowledge_point, tuple(signal.slide_pages))
            if key not in seen_signals:
                seen_signals.add(key)
                signals.append(signal)
    return LectureNotes(
        title="；".join(titles[:3]),
        outline=[item for p in parts for item in p.outline],
        knowledge_points=_merge_points([kp for p in parts for kp in p.knowledge_points]),
        examples=[ex for p in parts for ex in p.examples],
        homework=list(dict.fromkeys(item for p in parts for item in p.homework)),
        signals=signals,
    )


def _merge_points(points: Sequence[KnowledgePointNote]) -> list[KnowledgePointNote]:
    """名称相同（归一化后）的知识点合并，保持首次出现的位置。"""
    merged: dict[str, KnowledgePointNote] = {}
    for kp in points:
        key = normalize_zh(kp.name) or kp.name
        old = merged.get(key)
        merged[key] = kp if old is None else KnowledgePointNote(
            name=old.name,
            summary_md=f"{old.summary_md}\n\n{kp.summary_md}",
            slide_pages=sorted({*old.slide_pages, *kp.slide_pages}),
            segment_ids=sorted({*old.segment_ids, *kp.segment_ids}),
            minutes=old.minutes + kp.minutes,
            question_types=list(dict.fromkeys([*old.question_types, *kp.question_types])),
        )
    return list(merged.values())


# ---------- 跨讲整合、总复习：按优先级裁剪 ----------


@dataclass
class Item:
    full: str
    short: str = ""  # 裁剪后剩下的文字；空串表示整条去掉
    keep: float = 0  # 同一部分里数值小的先裁剪


@dataclass
class Section:
    heading: str
    items: list[Item] = field(default_factory=list)
    trim_rank: int | None = None  # 不同部分的裁剪顺序：数字小的先裁；None 表示不能裁剪
    empty_text: str = "（无）"
    # 条目被裁掉后追加的说明（{count} 替换为裁掉的条数）；只有真的裁过才出现
    trim_note: str = ""


@dataclass
class Assembled:
    text: str
    tokens: int
    trimmed: dict[str, int]  # 部分标题 → 被裁剪的条数
    kept: tuple[tuple[int, ...], ...] = ()  # 每段最终保留下来的条目下标（供调用方过滤已裁剪内容）


def _trim_note_text(section: Section, count: int) -> str:
    """这一部分裁掉 count 条后的说明；没写 trim_note 时用默认说明（含裁剪条数）。"""
    if not count:
        return ""
    return (section.trim_note or DEFAULT_TRIM_NOTE).format(count=count)


def _trim_summary(trimmed: dict[str, int]) -> str:
    """全部裁剪完成后附在资料末尾的汇总句；没有裁剪时为空串。"""
    if not trimmed:
        return ""
    detail = "、".join(f"{name} {count} 条" for name, count in trimmed.items())
    return f"（以上资料因篇幅有删节：{detail}。被省略的内容不代表课程里没有。）"


def _assemble_tokens(sections: Sequence[Section], budget: int, profile: ModelProfile, fixed_chars: int = 0) -> Assembled:
    """按预算拼出输入文本。超出预算时按 (trim_rank, keep) 从小到大逐条裁剪；全部裁完仍超出就报错。"""
    fixed = math.ceil(fixed_chars * profile.tokens_per_char)
    current = [[item.full for item in section.items] for section in sections]
    # 逐段精确维护渲染后的字数（含换行、空段占位符、裁剪说明和段间空行），避免估算漂移导致提前停裁或误报超预算
    non_empty = [sum(bool(text) for text in texts) for texts in current]
    char_sums = [sum(len(text) for text in texts if text) for texts in current]
    trim_counts = [0] * len(sections)

    def trim_note(index: int) -> str:
        return _trim_note_text(sections[index], trim_counts[index])

    def summary_chars() -> int:
        summary = _trim_summary(trimmed)
        return len(summary) + 2 if summary else 0

    def section_chars(index: int) -> int:
        section = sections[index]
        header = len(section.heading) + 4  # "## " + heading + "\n"
        count = non_empty[index]
        body = char_sums[index] + count - 1 if count else len(section.empty_text)
        note = trim_note(index)
        if note:
            body = len(note) if not count else body + 1 + len(note)
        return header + body

    total_chars = sum(section_chars(i) for i in range(len(sections))) + max(len(sections) - 1, 0) * 2
    order = sorted(
        (
            (section.trim_rank, item.keep, si, ii)
            for si, section in enumerate(sections) if section.trim_rank is not None
            for ii, item in enumerate(section.items) if item.short != item.full
        ),
    )
    trimmed: dict[str, int] = {}
    for _, _, si, ii in order:
        if fixed + math.ceil((total_chars + summary_chars()) * profile.tokens_per_char) <= budget:
            break
        old = current[si][ii]
        new = sections[si].items[ii].short
        before = section_chars(si)
        if old:
            non_empty[si] -= 1
            char_sums[si] -= len(old)
        if new:
            non_empty[si] += 1
            char_sums[si] += len(new)
        trim_counts[si] += 1
        total_chars += section_chars(si) - before
        current[si][ii] = new
        trimmed[sections[si].heading] = trimmed.get(sections[si].heading, 0) + 1
    text = "\n\n".join(_render(s, texts, trim_counts[i]) for i, (s, texts) in enumerate(zip(sections, current)))
    summary = _trim_summary(trimmed)
    if summary:
        text = f"{text}\n\n{summary}" if text else summary
    tokens = fixed + estimate_tokens(text, profile)
    if tokens > budget:
        raise BudgetError(
            f"输入约 {tokens} token，超出模型档案「{profile.name}」的预算 {budget} token，请换用上下文更大的模型"
        )
    kept = tuple(tuple(index for index, value in enumerate(texts) if value) for texts in current)
    return Assembled(text, tokens, trimmed, kept)


def assemble(sections: Sequence[Section], budget: int, profile: ModelProfile, fixed_chars: int = 0) -> Assembled:
    """按 token 预算拼出输入；模型有单条消息字节上限时再二分缩小 token 预算。"""
    result = _assemble_tokens(sections, budget, profile, fixed_chars)
    byte_limit = prompt_byte_budget(profile)
    if not byte_limit:
        return result
    fixed_bytes = fixed_chars * 3
    if fixed_bytes + len(result.text.encode("utf-8")) <= byte_limit:
        return result

    upper = min(budget, result.tokens)
    low, high = 0, upper
    best: Assembled | None = None
    while low <= high:
        middle = (low + high) // 2
        try:
            candidate = _assemble_tokens(sections, middle, profile, fixed_chars)
        except BudgetError:
            low = middle + 1
            continue
        if fixed_bytes + len(candidate.text.encode("utf-8")) <= byte_limit:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    if best is not None:
        return best
    raise BudgetError(
        f"超出单条消息上限：上限 {byte_limit / 1024:.1f} KB，"
        "请减少资料或换用没有这个限制的模型"
    )


def _render(section: Section, texts: Sequence[str], trim_count: int = 0) -> str:
    lines = [text for text in texts if text]
    body = "\n".join(lines) if lines else section.empty_text
    note = _trim_note_text(section, trim_count)
    if note:
        body = note if not lines else f"{body}\n{note}"
    return f"## {section.heading}\n{body}"


TOO_LONG = "内容太多，这些只看了一部分或没有看："


def trimmed_note(trimmed: dict[str, int]) -> str:
    """处理记录和回答下面的裁剪说明；材料的名字去掉写给模型看的括号，和界面一样叫「老师的话」。"""
    if not trimmed:
        return ""
    names = {name: re.sub(r"（.*?）", "", name).replace("转写片段", "老师的话") for name in trimmed}
    return f"；{TOO_LONG}" + "、".join(f"{names[name]} {count} 条" for name, count in trimmed.items())


def snippet(text: str, limit: int) -> str:
    """压成一行并截断，用于知识点要点的简短说明。"""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"
