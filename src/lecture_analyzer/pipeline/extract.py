"""第一步：单讲抽取。只看本讲的转写和课件，输出结构化笔记与考点信号。

一讲由多节合并而成时，句子编号全讲连续，每节开头插一行分隔；整讲放不进所选模型时，
按 memory.plan_windows 分段整理，再由代码合并（见 memory.merge_notes）。
"""

from __future__ import annotations

import hashlib
from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Sequence

from ..asr.base import Segment
from ..course import CourseSettings, language_name
from ..llm import HarnessChannel, LLMError, LLMProvider, LLMResult, ModelProfile, TextPart, Usage, billed_profile
from ..llm.base import Effort
from ..llm.harness.guards import session_prefix_hash
from ..prompts import load_prompt
from ..schemas import LectureNotes, PageDigest
from ..textnorm import strip_foreign_asides
from ..timecode import format_ms
from .memory import BudgetError, Window, merge_notes, plan_windows, prompt_byte_budget


SLIDES_CHARS = 60_000  # 课件内容的总字数上限，超出时每页按比例截短
MIN_PAGE_CHARS = 300
SLIDES_BYTE_RATIO = 0.35  # 分段时先给课件留的字节，占单条消息可用字节的比例；分完段还有空余再加，见 fit_slides
SLIDES_HEADING = "## 课件\n"
DIRECTORY_MIN_CHARS = 40  # 每页正文留不到这么多字时改为只列页码和标题
DIRECTORY_TITLE_CHARS = 40
DIRECTORY_MIN_TITLE_CHARS = 8
_COURSEWARE_FINGERPRINT_CHARS = 16


@dataclass
class ExtractResult(LLMResult[LectureNotes]):
    windows: int = 1  # 分几段整理


@dataclass(frozen=True)
class _CoursewareSession:
    """课件标记绑定的完整持久会话身份；任一字段变化都按「新会话没看过课件」处理。"""
    client: Any
    course_id: int
    purpose: str
    lecture_id: int
    prefix_hash: str
    content_fingerprint: str
    runtime_fingerprint: str
    profile_name: str
    harness_kind: str
    model: str


def transcript_lines(segments: Sequence[Segment]) -> list[str]:
    """转写按句编号（从 1 开始，整讲连续），模型用这个编号标注出处；有语种时附上语种标记。"""
    return [
        f"[S{i}][{format_ms(seg.start_ms)}]{f'[{seg.lang}]' if seg.lang else ''} {seg.text}"
        for i, seg in enumerate(segments, start=1)
    ]


def slides_byte_limit(profile: ModelProfile | HarnessChannel) -> int:
    """分段时先给课件内容留的字节；模型没有单条消息上限时为 0。"""
    budget = prompt_byte_budget(profile)
    return int(budget * SLIDES_BYTE_RATIO) if budget > 0 else 0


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


def _render_slide_pages(
    digests: Sequence[PageDigest], sources: Sequence[str], share: int | None
) -> tuple[str, int]:
    """按统一字数上限渲染课件页；返回（整段文本，正文总字数）。"""
    blocks = []
    content_chars = 0
    for index, digest in enumerate(digests):
        source = f"（{sources[index]}）" if index < len(sources) and sources[index] else ""
        content = digest.content_md
        if share is not None and len(content) > share:
            content = content[:share] + "…"
        content_chars += len(content)
        blocks.append(f"[P{digest.page_no}]{source} {digest.title}\n{content}")
    return "\n\n".join(blocks), content_chars


def _directory_title(digest: PageDigest, limit: int) -> str:
    title = " ".join((digest.title or "").split()) or "（无标题）"
    if len(title) <= limit:
        return title
    return title[: limit - 1] + "…"


def _render_slide_directory(
    digests: Sequence[PageDigest], *, title_chars: int, keep: int | None = None
) -> str:
    """目录模式：只保留页码和标题，标题最多 title_chars 字；keep 指定保留前多少页。"""
    total = len(digests)
    kept = total if keep is None else max(0, min(keep, total))
    header = (
        f"（本讲匹配到 {total} 页课件，页数过多，以下只列页码和标题；请以课堂转写为准）"
    )
    lines = [
        f"[P{digest.page_no}] {_directory_title(digest, title_chars)}"
        for digest in digests[:kept]
    ]
    text = "\n".join([header, *lines])
    omitted = total - kept
    if omitted:
        text += f"\n\n（已省略 {omitted} 页）"
    return text


def render_slides(
    digests: Sequence[PageDigest],
    sources: Sequence[str] = (),
    limit: int = SLIDES_CHARS,
    byte_limit: int = 0,
) -> str:
    """课件页，每页以 [P页码] 开头，sources 给出时在括号里注明出处。

    不超限时保持原输出；页数多或字节超限时用二分找到每页最多能留多少字，
    留不到 40 字就改用目录模式。byte_limit 非 0 时保证返回值不超过该 UTF-8 字节数。
    """
    if not digests:
        return ""
    total = sum(len(d.content_md) for d in digests)
    legacy_share = max(MIN_PAGE_CHARS, limit // len(digests)) if total > limit else None
    legacy_text, legacy_chars = _render_slide_pages(digests, sources, legacy_share)
    legacy_bytes = len(legacy_text.encode("utf-8"))
    if limit // len(digests) >= MIN_PAGE_CHARS and byte_limit == 0:
        return legacy_text
    if legacy_chars <= limit and (byte_limit == 0 or legacy_bytes <= byte_limit):
        return legacy_text

    def fits(share: int) -> bool:
        text, chars = _render_slide_pages(digests, sources, share)
        return chars <= limit and (byte_limit == 0 or len(text.encode("utf-8")) <= byte_limit)

    max_len = max(len(d.content_md) for d in digests)
    low, high, best = 0, max_len, -1
    while low <= high:
        middle = (low + high) // 2
        if fits(middle):
            best = middle
            low = middle + 1
        else:
            high = middle - 1
    # 截短到正文全长时省略号会消失，字节数可能略微回落；向上补查边界。
    while best >= 0 and best < max_len and fits(best + 1):
        best += 1
    if best >= DIRECTORY_MIN_CHARS:
        text, _ = _render_slide_pages(digests, sources, best)
        if byte_limit == 0 or len(text.encode("utf-8")) <= byte_limit:
            return text

    total_pages = len(digests)
    for title_chars in range(DIRECTORY_TITLE_CHARS, DIRECTORY_MIN_TITLE_CHARS - 1, -1):
        text = _render_slide_directory(digests, title_chars=title_chars)
        if byte_limit == 0 or len(text.encode("utf-8")) <= byte_limit:
            return text
    low, high = 0, total_pages
    best_keep: str | None = None
    while low <= high:
        middle = (low + high) // 2
        text = _render_slide_directory(
            digests, title_chars=DIRECTORY_MIN_TITLE_CHARS, keep=middle
        )
        if byte_limit == 0 or len(text.encode("utf-8")) <= byte_limit:
            best_keep = text
            low = middle + 1
        else:
            high = middle - 1
    if best_keep is not None:
        return best_keep
    return ""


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


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _plan_lecture(
    profile: ModelProfile | HarnessChannel, system: str, slides: str, lines: Sequence[str], starts: Sequence[int]
) -> list[Window]:
    """按提示词、课件（不含标题）和转写的实际长度分段；lines 为 transcript_lines 的结果。"""
    fixed = system + SLIDES_HEADING + slides
    return plan_windows(
        [len(line) + 1 for line in lines], starts, len(fixed), profile,
        line_bytes=[_utf8_len(line) + 1 for line in lines], fixed_bytes=_utf8_len(fixed),
    )


def fit_slides(
    profile: ModelProfile | HarnessChannel, system: str, segments: Sequence[Segment], starts: Sequence[int],
    digests: Sequence[PageDigest], sources: Sequence[str] = (),
) -> str:
    """送给模型的课件内容，不含标题；没有课件时为 NO_SLIDES。整理笔记和费用预估共用。

    模型有单条消息上限时，先按固定比例给课件留位置并分段，再把消息里没用完的空间让给课件。
    所有段用同一份课件（持久会话里只发一次，会话重建时每段都要带），所以按转写最长的那一段算空余；
    放宽后段数变多或放不下，就退回固定比例的结果。
    """
    reserved = slides_byte_limit(profile)
    slides = render_slides(digests, sources, byte_limit=reserved) or NO_SLIDES
    if not reserved or not digests:
        return slides
    lines = transcript_lines(segments)
    try:
        windows = _plan_lecture(profile, system, slides, lines, starts)
        longest = max(sum(_utf8_len(line) + 1 for line in lines[w.start:w.end]) for w in windows)
        spare = prompt_byte_budget(profile) - _utf8_len(system + SLIDES_HEADING) - longest
        if spare > reserved:
            larger = render_slides(digests, sources, byte_limit=spare)
            if len(_plan_lecture(profile, system, larger, lines, starts)) <= len(windows):
                return larger
    except BudgetError:  # 放不下：用固定比例的结果，仍放不下时由正式分段报错
        pass
    return slides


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
    只有确认本讲课件已发进当前完整会话身份（档案名、Harness、型号、运行时指纹、前缀哈希和课件内容指纹都匹配，
    或第一窗确实经该持久会话成功）时，后续窗口才省略课件；API、无状态 Harness 与回落备用路径每窗都带课件。"""
    system = build_system_prompt(settings, instructions, exam_plan)
    fitted = fit_slides(provider.profile, system, segments, starts, digests, sources)
    windows = _plan_lecture(provider.profile, system, fitted, transcript_lines(segments), starts)
    slides = SLIDES_HEADING + fitted
    slides_fingerprint = _slides_fingerprint(slides)
    notes: list[LectureNotes] = []
    usage = Usage()
    used_profile = provider.profile
    fallback_used = False
    fallback_reason = ""
    fallback_reset_at = ""
    # H-6：与 Broker 池算的会话前缀哈希同口径（extract 不挂载工作区；schema 是 LectureNotes）
    prefix_hash = session_prefix_hash(system, LectureNotes, False)
    courseware = _courseware_tracker(provider, lecture_id, prefix_hash, slides_fingerprint)
    # 只有确认本讲课件已经发进这个持久会话（前缀、内容指纹都匹配）时才省略；
    # API 档案、无状态 Harness 与回落备用的请求没有持久会话，不能省略。
    session_has_slides = _courseware_already_sent(courseware)
    for number, window in enumerate(windows, start=1):
        base_ask = f"请按要求输出本讲的结构化笔记，笔记正文用{settings.note_language_name}。"
        if len(windows) > 1:
            base_ask = (f"本讲较长，分 {len(windows)} 段整理，这是第 {number} 段（S{window.start + 1}–S{window.end}），"
                        f"只整理这一段的内容。{base_ask}")
        omit_slides = session_has_slides
        ask = base_ask
        if omit_slides and number > 1:
            ask += "\n本讲课件已在本会话第 1 段发送。"
        parts: list[Part] = []
        if not omit_slides:
            parts.append(TextPart(slides))
        transcript_part = TextPart("## 课堂转写\n" + render_transcript(segments, starts, window))
        parts.extend([transcript_part, TextPart(ask)])
        # 持久会话省略课件时，一旦某一窗回落到 API/无状态驱动，必须改用带课件的完整版输入。
        stateless_parts: list[Part] | None = None
        if omit_slides and courseware is not None:
            stateless_parts = [TextPart(slides), transcript_part, TextPart(base_ask)]
        try:
            if stateless_parts is not None:
                result = provider.generate_structured(
                    parts, LectureNotes, system=system, effort=effort, stateless_parts=stateless_parts
                )
            else:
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
        if number == 1 and not omit_slides and _mark_courseware_sent(courseware):
            # 第一窗确实走了这个持久会话并已写入标记；后面的窗口才可以省略课件。
            session_has_slides = True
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


def _slides_fingerprint(slides: str) -> str:
    """课件内容指纹：课件变了（页面文字、截短结果或“无课件”说明变了）就不能复用旧会话的课件。"""
    return hashlib.sha256(slides.encode("utf-8", "surrogatepass")).hexdigest()[:_COURSEWARE_FINGERPRINT_CHARS]


def _provider_runtime_fingerprint(provider: LLMProvider, profile: HarnessChannel) -> str:
    """按当前实际解析出的命令计算运行时指纹，与 pool 写入会话映射的口径一致。"""
    current: Any = provider
    seen: set[int] = set()
    while id(current) not in seen:
        seen.add(id(current))
        if hasattr(current, "_resolved"):
            break
        primary = getattr(current, "primary", None)
        if primary is None:
            break
        current = primary
    resolved = getattr(current, "_resolved", None)
    command = str(getattr(resolved, "executable", "") or "") or None
    return profile.runtime_fingerprint(command)


def _courseware_tracker(
    provider: LLMProvider, lecture_id: int | None, prefix_hash: str = "", fingerprint: str = ""
) -> _CoursewareSession | None:
    """返回课件标记所需的完整会话身份；非持久会话、无作用域或没有 Broker 时返回 None。"""
    profile = provider.profile
    if lecture_id is None or not isinstance(profile, HarnessChannel) or not profile.uses_persistent_session:
        return None
    from ..llm.harness.broker import SCOPE_VAR, client_from_env

    scope = SCOPE_VAR.get()
    if not scope or not isinstance(scope.get("course_id"), int) or not scope.get("purpose"):
        return None
    client = client_from_env()
    if client is None:
        return None
    return _CoursewareSession(
        client=client,
        course_id=scope["course_id"],
        purpose=str(scope["purpose"]),
        lecture_id=lecture_id,
        prefix_hash=prefix_hash,
        content_fingerprint=fingerprint,
        # 与 pool._complete_locked 写进会话映射的身份字段完全一致
        runtime_fingerprint=_provider_runtime_fingerprint(provider, profile),
        profile_name=profile.name,
        harness_kind=profile.harness_kind,
        model=profile.model,
    )


def _courseware_already_sent(tracker: _CoursewareSession | None) -> bool:
    if tracker is None:
        return False
    try:
        return bool(tracker.client.courseware_sent(
            tracker.course_id, tracker.purpose, tracker.lecture_id,
            tracker.prefix_hash, tracker.content_fingerprint,
            runtime_fingerprint=tracker.runtime_fingerprint,
            profile_name=tracker.profile_name,
            harness_kind=tracker.harness_kind,
            model=tracker.model,
        ))
    except Exception:  # noqa: BLE001 —— 查询失败按“没发过”处理，宁可重发
        return False


def _mark_courseware_sent(tracker: _CoursewareSession | None) -> bool:
    """成功后登记本讲课件已发；只有本轮确实走了同一个持久会话（匹配身份与 ack）时才返回 True。"""
    if tracker is None:
        return False
    from ..llm.harness.broker import pop_last_ack

    try:
        ack = pop_last_ack()
        if ack and ack.get("request_id") and ack.get("course_id") == tracker.course_id \
                and ack.get("purpose") == tracker.purpose:
            # ack 若带会话身份（新版 Broker 会带），必须与主档案的完整身份一致；
            # 主档案拒答、持久备用档案作答产生的 ack 不得记到主档案的课件状态上。
            expected_ack_identity = {
                "profile_name": tracker.profile_name,
                "harness_kind": tracker.harness_kind,
                "model": tracker.model,
                "runtime_fingerprint": tracker.runtime_fingerprint,
                "prefix_hash": tracker.prefix_hash,
            }
            if any(key in ack and ack.get(key) != value for key, value in expected_ack_identity.items()):
                return False
            return bool(tracker.client.mark_courseware_sent(
                tracker.course_id, tracker.purpose, ack["request_id"], tracker.lecture_id,
                tracker.content_fingerprint,
                prefix_hash=tracker.prefix_hash,
                runtime_fingerprint=tracker.runtime_fingerprint,
                profile_name=tracker.profile_name,
                harness_kind=tracker.harness_kind,
                model=tracker.model,
            ))
    except Exception:  # noqa: BLE001 —— 标记失败只是下次重发课件，不影响结果
        pass
    return False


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
