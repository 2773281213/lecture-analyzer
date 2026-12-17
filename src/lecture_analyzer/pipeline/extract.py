"""第一步：单讲抽取。只看本讲的转写和课件，输出结构化笔记与考点信号。

一讲由多节合并而成时，句子编号全讲连续，每节开头插一行分隔；整讲放不进所选模型时，
按 memory.plan_windows 分段整理，再由代码合并（见 memory.merge_notes）。
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass
from typing import Sequence

from ..asr.base import Segment
from ..course import CourseSettings, language_name
from ..llm import LLMError, LLMProvider, LLMResult, ModelProfile, TextPart, Usage, billed_profile
from ..llm.base import Effort
from ..llm.harness.guards import session_prefix_hash
from ..prompts import load_prompt
from ..schemas import LectureNotes, PageDigest
from ..textnorm import strip_foreign_asides
from ..timecode import format_ms
from .memory import Window, merge_notes, plan_windows


SLIDES_CHARS = 60_000  # 课件内容的总字数上限，超出时每页按比例截短
MIN_PAGE_CHARS = 300


@dataclass
class ExtractResult(LLMResult[LectureNotes]):
    windows: int = 1  # 分几段整理


def transcript_lines(segments: Sequence[Segment]) -> list[str]:
    """转写按句编号（从 1 开始，整讲连续），模型用这个编号标注出处；有语种时附上语种标记。"""
    return [
        f"[S{i}][{format_ms(seg.start_ms)}]{f'[{seg.lang}]' if seg.lang else ''} {seg.text}"
        for i, seg in enumerate(segments, start=1)
    ]


def part_starts(segments: Sequence[Segment], offsets: Sequence[int]) -> list[int]:
    """各节第一句的下标（从 0 开始）：按各节在整讲时间轴上的起点查找。"""
    starts = [seg.start_ms for seg in segments]
    return [bisect_left(starts, offset) for offset in offsets]


def render_transcript(segments: Sequence[Segment], starts: Sequence[int] = (), window: Window | None = None) -> str:
    """渲染转写；多节的讲在每节开头插一行「—— 第 K 节 ——」。window 指定只渲染其中一段。"""
    lines = transcript_lines(segments)
    window = window or Window(0, len(lines))
    markers = {start: k for k, start in enumerate(starts, start=1)} if len(starts) > 1 else {}
    rendered: list[str] = []
    for i in range(window.start, window.end):
        if i in markers:
            rendered.append(f"—— 第 {markers[i]} 节 ——")
        rendered.append(lines[i])
    return "\n".join(rendered)


def render_slides(digests: Sequence[PageDigest], sources: Sequence[str] = (), limit: int = SLIDES_CHARS) -> str:
    """课件页，每页以 [P页码] 开头，sources 给出时在括号里注明出处；总字数超过 limit 时每页按比例截短。"""
    total = sum(len(d.content_md) for d in digests)
    share = max(MIN_PAGE_CHARS, limit // max(len(digests), 1)) if total > limit else None
    blocks = []
    for index, digest in enumerate(digests):
        source = f"（{sources[index]}）" if index < len(sources) and sources[index] else ""
        content = digest.content_md
        if share is not None and len(content) > share:
            content = content[:share] + "…"
        blocks.append(f"[P{digest.page_no}]{source} {digest.title}\n{content}")
    return "\n\n".join(blocks)


# 以课件为参照的信号：没有课件的讲不产生（M4 验收：不提供课件的课也标出了「课件外补充」）
SLIDE_SIGNALS = ("off_slide", "skipped_slide")
NO_SLIDES = "（本讲没有课件：不要输出 off_slide、skipped_slide 信号，slide_pages 都填空列表）"


_INSTRUCTIONS_OPEN = "\n用户对本课程的补充要求如下（请遵守；"
_INSTRUCTIONS_CLOSE = "）：\n"
_INSTRUCTIONS_RULE = "与本提示词中的格式要求冲突时，以格式要求为准，例如 quote 仍须逐字照抄"
# 材料指纹兼容：review 的材料指纹把包装语算了进去，改措辞不能让有补充要求的课程的复习变成「待更新」；
# 指纹仍按改措辞前的旧包装语计算（只用于算指纹，不进提示词）。
_INSTRUCTIONS_RULE_FINGERPRINT = "与上面的格式要求冲突时以格式要求为准，例如 quote 仍须逐字照抄"


def _instructions_wrapped(instructions: str, rule: str) -> str:
    if not instructions.strip():
        return ""
    return f"{_INSTRUCTIONS_OPEN}{rule}{_INSTRUCTIONS_CLOSE}{instructions.strip()}\n"


def instructions_block(instructions: str) -> str:
    """用户对本课程的补充要求（课程提示词），附加在各步骤的提示词里。"""
    return _instructions_wrapped(instructions, _INSTRUCTIONS_RULE)


def instructions_fingerprint_block(instructions: str) -> str:
    """材料指纹里的 instructions 部分：沿用旧包装语，保证已有复习的指纹不变。"""
    return _instructions_wrapped(instructions, _INSTRUCTIONS_RULE_FINGERPRINT)


def interpretation_block(settings: CourseSettings) -> str:
    """有现场翻译时，说明哪些句子是老师原话、哪些是翻译。"""
    if not settings.interpreted:
        return ""
    return load_prompt(
        "extract_interpretation",
        source="、".join(language_name(code) for code in settings.languages),
        source_tags="、".join(f"[{code}]" for code in settings.languages),
        target=language_name(settings.interpreted_to),
        target_tag=settings.interpreted_to,
    ) + "\n"


def build_system_prompt(settings: CourseSettings, instructions: str = "", exam_plan: str = "") -> str:
    """exam_plan 为已确认的考试方案（exam_plans.plan_block 生成，没有方案时为空，提示词不变）。"""
    interpretation = interpretation_block(settings)
    return load_prompt(
        "extract",
        subject=settings.subject,
        teaching=settings.teaching_description,
        note_language=settings.note_language_name,
        term_rule=settings.term_rule,
        interpretation=interpretation,
        instructions=instructions_block(instructions),
        exam_plan=exam_plan,
    )


def extract_lecture(
    provider: LLMProvider,
    segments: Sequence[Segment],
    digests: Sequence[PageDigest],
    settings: CourseSettings,
    *,
    effort: Effort | None = None,
    starts: Sequence[int] = (),
    instructions: str = "",
    sources: Sequence[str] = (),
    exam_plan: str = "",
    on_call: Callable[[ModelProfile, Usage], None] | None = None,
    lecture_id: int | None = None,
) -> ExtractResult:
    """整理一讲的笔记。starts 为各节第一句的下标，用于插入节的分隔和按节分段；sources 为各页课件的出处。
    on_call 提供时每完成或失败一个窗口立刻上报用量，避免多窗口中途失败丢账。
    lecture_id 提供且当前在持久会话作用域内时，本讲课件只发第一窗：会话里已发过则本讲全部窗口都不重发，
    新建/重建会话时（映射里没有本讲标志）第一窗重发。"""
    system = build_system_prompt(settings, instructions, exam_plan)
    slides = "## 课件\n" + (render_slides(digests, sources) or NO_SLIDES)
    lines = transcript_lines(segments)
    windows = plan_windows([len(line) + 1 for line in lines], starts, len(system) + len(slides), provider.profile)
    notes: list[LectureNotes] = []
    usage = Usage()
    used_profile = provider.profile
    fallback_used = False
    fallback_reason = ""
    fallback_reset_at = ""
    # H-6：与 Broker 池算的会话前缀哈希同口径（extract 不挂载工作区；schema 是 LectureNotes）
    prefix_hash = session_prefix_hash(system, LectureNotes, False)
    courseware = _courseware_tracker(provider.profile, lecture_id, prefix_hash)
    already_sent = _courseware_already_sent(courseware)
    for number, window in enumerate(windows, start=1):
        ask = f"请按要求输出本讲的结构化笔记，笔记正文用{settings.note_language_name}。"
        if len(windows) > 1:
            ask = (f"本讲较长，分 {len(windows)} 段整理，这是第 {number} 段（S{window.start + 1}–S{window.end}），"
                   f"只整理这一段的内容。{ask}")
        parts: list[Part] = []
        # 第一窗且会话里还没有本讲课件时重发；否则不重发（会话里已有，或后续窗沿用第一窗的课件）
        if number == 1 and not already_sent:
            parts.append(TextPart(slides))
        parts.append(TextPart("## 课堂转写\n" + render_transcript(segments, starts, window)))
        parts.append(TextPart(ask))
        try:
            result = provider.generate_structured(parts, LectureNotes, system=system, effort=effort)
        except LLMError as exc:
            if on_call is not None and exc.usage != Usage():
                on_call(provider.profile, exc.usage)
            raise
        if on_call is not None:
            on_call(billed_profile(result, provider.profile), result.usage)
        notes.append(result.output)
        usage = usage + result.usage
        if result.fallback_used and result.used_profile is not None:
            used_profile = result.used_profile
            fallback_used = True
            if result.fallback_reason == "quota" or not fallback_reason:
                fallback_reason = result.fallback_reason or fallback_reason
            if result.fallback_reset_at:
                fallback_reset_at = result.fallback_reset_at
        if number == 1 and not already_sent:
            _mark_courseware_sent(courseware)
    merged = chinese_only(merge_notes(notes))
    if not digests:
        merged.signals = [signal for signal in merged.signals if signal.type not in SLIDE_SIGNALS]
    return ExtractResult(
        merged,
        usage,
        used_profile.model,
        used_profile=used_profile,
        fallback_used=fallback_used,
        fallback_reason=fallback_reason,
        fallback_reset_at=fallback_reset_at,
        windows=len(windows),
    )


def _courseware_tracker(
    profile: ModelProfile, lecture_id: int | None, prefix_hash: str = ""
) -> tuple[Any, int, str, int, str] | None:
    """返回（客户端，course_id, purpose, lecture_id, 前缀哈希）用于跨窗口共享课件；非持久会话/无作用域时返回 None。"""
    if lecture_id is None or not profile.is_harness:
        return None
    if str(profile.options.get("session_mode", "persistent")) != "persistent":
        return None
    from ..llm.harness.broker import SCOPE_VAR, client_from_env

    scope = SCOPE_VAR.get()
    if not scope or not isinstance(scope.get("course_id"), int) or not scope.get("purpose"):
        return None
    client = client_from_env()
    if client is None:
        return None
    return client, scope["course_id"], str(scope["purpose"]), lecture_id, prefix_hash


def _courseware_already_sent(tracker: tuple[Any, int, str, int, str] | None) -> bool:
    if tracker is None:
        return False
    client, course_id, purpose, lecture_id, prefix_hash = tracker
    try:
        return bool(client.courseware_sent(course_id, purpose, lecture_id, prefix_hash))
    except Exception:  # noqa: BLE001 —— 查询失败按“没发过”处理，宁可重发
        return False


def _mark_courseware_sent(tracker: tuple[Any, int, str, int, str] | None) -> None:
    if tracker is None:
        return
    client, course_id, purpose, lecture_id, _prefix_hash = tracker
    from ..llm.harness.broker import pop_last_ack

    try:
        ack = pop_last_ack()
        if ack and ack.get("request_id") and ack.get("course_id") == course_id and ack.get("purpose") == purpose:
            client.mark_courseware_sent(course_id, purpose, ack["request_id"], lecture_id)
    except Exception:  # noqa: BLE001 —— 标记失败只是下次重发课件，不影响结果
        pass


def chinese_only(notes: LectureNotes) -> LectureNotes:
    """去掉笔记里括号中的外语旁注（分析结果全中文）；原话 quote 是证据，保持原文不动。"""
    clean = strip_foreign_asides
    return notes.model_copy(update={
        "title": clean(notes.title),
        "outline": [clean(item) for item in notes.outline],
        "knowledge_points": [kp.model_copy(update={"name": clean(kp.name), "summary_md": clean(kp.summary_md)})
                             for kp in notes.knowledge_points],
        "examples": [ex.model_copy(update={"title": clean(ex.title), "problem_md": clean(ex.problem_md),
                                           "solution_md": clean(ex.solution_md)}) for ex in notes.examples],
        "homework": [clean(item) for item in notes.homework],
        "signals": [s.model_copy(update={"knowledge_point": clean(s.knowledge_point), "meaning": clean(s.meaning)})
                    for s in notes.signals],
    })
