"""用能听音频的大模型转写（如 Gemini）：按固定时长切片，逐片转写后拼回整体时间轴。

适用于任何声明了 audio = true 的模型档案，不绑定某一家。为适应长课：
- 每片结果按型号缓存在工作目录，重跑时跳过已完成的片段（缓存是否作废由调用方决定）；
- 某片被上游内容审核拦截时对半切开重试，最短切到 MIN_PIECE_SECONDS。拦截有几种表现：返回空结果或拦截说明
  （同一片段用同一型号重试仍被拦截）、请求阶段就返回 400「blocked by ...'s filters」（ContentBlockedError），
  或者输出在中途被截断、带修正提示重试仍不完整（M4 验收实测）；
  最短的片段仍被主模型拦截，再依次换用备用模型（实测换个型号常能转写，但备用模型转写长片段会漏掉大量内容，
  所以只用在最短的片段上）；都失败的区间记入 skipped，由调用方决定是否用本地模型补转。
- 不可用的结果与被拦截同样处理，读缓存时也按这个标准：一半以上的句子是空的或「[听不清]」；有现场翻译的课里
  整段没有一句授课语言。M4 验收：备用型号会把老师的韩语原话写成「[听不清]」或干脆漏掉，只留下翻译的中文
  （病毒学的缓存里主型号 95 片每片都有韩语，备用型号 38 片里 14 片一句韩语都没有）；本地模型至少能转出韩语原文。
"""

from __future__ import annotations

import re
import threading
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, SimpleQueue
from typing import Callable, Sequence

from pydantic import BaseModel, Field

from ..course import CourseSettings
from ..llm import (
    AudioPart, EmptyResponseError, LLMError, LLMProvider, ModelProfile, StructuredOutputError, TextPart, Usage,
    billed_profile,
)
from ..media import encode_mp3, halve_wav, split_wav, wav_duration_ms
from ..parallel import run_ordered
from ..prompts import load_prompt
from ..timecode import parse_timecode
from .base import ASRBackend, ASRError, Segment

MIN_PIECE_SECONDS = 150  # 被拦截时最短切到 2.5 分钟，再短就放弃这一段
LANGUAGE_CHECK_LINES = 5  # 少于这么多句时只有翻译也正常（例如一节末尾的几句翻译）；漏掉原话的分片都有 8 句以上
_UNCLEAR = re.compile(r"[\s\[\]（）()【】]*([听聽]不清[楚]?[\s\[\]（）()【】]*)*")  # 整句只有「[听不清]」标记


@dataclass
class _UsageTicket:
    """线程里的一次请求用量：主线程记账后 set，线程再继续（写缓存前必须等到这一确认）。"""

    profile: ModelProfile
    usage: Usage
    event: threading.Event = field(default_factory=threading.Event)
    error: BaseException | None = None


class TranscriptLine(BaseModel):
    start: str = Field(description="开始时间，相对本段音频开头，格式 mm:ss")
    end: str = Field(description="结束时间，相对本段音频开头，格式 mm:ss")
    lang: str = Field(description="这一句的语种代码：zh、ko、en 等")
    text: str


class TranscriptChunk(BaseModel):
    lines: list[TranscriptLine]


class LLMTranscriber(ASRBackend):
    """alternates：最短的片段仍被主模型拦截时依次换用的备用模型（实测拦截与型号有关）。"""

    def __init__(
        self,
        provider: LLMProvider,
        work_dir: Path,
        chunk_minutes: float = 10,
        settings: CourseSettings | None = None,
        alternates: Sequence[LLMProvider] = (),
        workers: int = 1,
        should_stop: Callable[[], bool] | None = None,
        provider_factory: Callable[[], LLMProvider] | None = None,
        alternate_factories: Sequence[Callable[[], LLMProvider]] = (),
    ) -> None:
        self.providers = [provider, *alternates]
        for candidate in self.providers:
            if not candidate.profile.can_transcribe_audio:
                detail = "当前接入方式不能发送音频" if candidate.profile.audio else "audio = false"
                raise ASRError(f"模型档案「{candidate.profile.name}」不支持音频输入（{detail}）")
        self.provider = provider
        self.work_dir = work_dir
        self.chunk_seconds = chunk_minutes * 60
        self.settings = settings or CourseSettings()
        self.name = f"llm:{provider.profile.name}"
        self.usage_by_model: dict[str, tuple[ModelProfile, Usage]] = {}  # 各型号的用量（含被拦截请求消耗的输入）
        self.skipped: list[tuple[int, int]] = []  # 没能转写的区间（毫秒）
        # 并发转写：每个切片在线程里单独建适配器（与逐页识别一样，不在线程之间共用连接）；
        # 不给工厂时共用传入的 provider，方便直接构造（默认仍是串行）
        self.workers = max(int(workers), 1)
        self.should_stop = should_stop
        self._provider_factory = provider_factory
        self._alternate_factories = list(alternate_factories)
        # 并发转写时线程里的每次请求用量先进队列，由主线程 poll 记账；串行时保持逐请求直接记账
        self._billing: SimpleQueue[_UsageTicket] | None = None
        self._system = ""
        self._instruction = ""

    @property
    def usage(self) -> Usage:
        """各型号用量之和。"""
        total = Usage()
        for _, usage in self.usage_by_model.values():
            total = total + usage
        return total

    def _add_usage(self, profile: ModelProfile, usage: Usage) -> None:
        """记一次请求的用量：按型号聚合进 usage_by_model，并立即回调 on_usage（若有），让调用方逐次记账。"""
        _, previous = self.usage_by_model.get(profile.model, (profile, Usage()))
        self.usage_by_model[profile.model] = (profile, previous + usage)
        if self.on_usage is not None and usage != Usage():  # 内容审核拦截等 0 用量不记
            self.on_usage(profile, usage)

    def transcribe(self, wav: Path, hotwords: Sequence[str] = ()) -> list[Segment]:
        self.skipped = []
        self._system = load_prompt(
            "transcribe", subject=self.settings.subject, teaching=self.settings.teaching_description
        )
        self._instruction = "请转写这段录音。"
        if hotwords:
            self._instruction += "\n可能出现的专业术语：" + "、".join(hotwords)
        chunk_dir = self.work_dir / f"{wav.stem}_chunks_{int(self.chunk_seconds)}s"
        pieces = split_wav(wav, self.chunk_seconds, chunk_dir)
        self._billing = None
        if self.workers <= 1 or len(pieces) <= 1:
            segments: list[Segment] = []
            for index, (piece, offset_ms) in enumerate(pieces, start=1):
                self.notify(f"第 {index}/{len(pieces)} 片")
                segments.extend(self._transcribe_piece(piece, offset_ms))
            return segments
        return self._transcribe_pieces(pieces)

    def _transcribe_pieces(self, pieces: Sequence[tuple[Path, int]]) -> list[Segment]:
        """并发转写各个切片；完成一片就在主线程收一处缺口，最后按片的顺序拼接。

        每次请求的用量由线程放进队列，主线程在 run_ordered 的 poll 里及时记账；线程等到这一确认后才写缓存，
        保证“有缓存的结果一定已经记过账”，进程随时被结束也不会漏记已完成请求的用量。
        """
        results: dict[int, list[Segment]] = {}
        self._billing = SimpleQueue()

        def work(item: tuple[Path, int]) -> tuple[list[Segment], list[tuple[int, int]]]:
            piece, offset_ms = item
            skipped: list[tuple[int, int]] = []
            return self._transcribe_piece(piece, offset_ms, skipped, self._piece_providers()), skipped

        def on_submit(index: int) -> None:
            self.notify(f"第 {index + 1}/{len(pieces)} 片")

        def on_done(index: int, outcome: tuple[list[Segment], list[tuple[int, int]]]) -> None:
            segments, skipped = outcome
            self.skipped.extend(skipped)
            results[index] = segments

        def on_error(_index: int, _exc: BaseException) -> None:
            self._drain_billing()  # 失败请求的用量也已经在队列里，先记账

        try:
            run_ordered(pieces, work, workers=self.workers, on_submit=on_submit, on_done=on_done,
                        on_error=on_error, stop=self.should_stop, poll=self._drain_billing)
            self.skipped.sort()  # 完成顺序不定：缺口按时间排，补转说明与串行一致
        finally:
            try:
                self._drain_billing()
            except BaseException:  # 记账失败已在 poll 里抛出过；这里不能掩盖原始异常
                traceback.print_exc()
            self._billing = None
        return [segment for index in range(len(pieces)) for segment in results[index]]

    def _drain_billing(self) -> None:
        """主线程排空线程里攒下的用量并记账；线程在对应事件 set 之前不会写缓存。"""
        queue = self._billing
        if queue is None:
            return
        while True:
            try:
                ticket = queue.get_nowait()
            except Empty:
                return
            try:
                self._add_usage(ticket.profile, ticket.usage)
            except BaseException as exc:
                ticket.error = exc
                raise
            finally:
                ticket.event.set()

    def _piece_providers(self) -> Sequence[LLMProvider]:
        """每片单独建适配器（不在线程之间共用连接）；没有工厂时用构造时传入的 provider。"""
        if self._provider_factory is None:
            return self.providers
        primary = self._provider_factory()
        if not self._alternate_factories:
            return [primary]
        return [primary, *(factory() for factory in self._alternate_factories)]

    def _transcribe_piece(
        self, piece: Path, offset_ms: int, skipped: list[tuple[int, int]] | None = None,
        providers: Sequence[LLMProvider] | None = None,
    ) -> list[Segment]:
        """转写一片。skipped 给出时把没能转写的区间交给调用方，不直接改实例状态（线程里用）。"""
        providers = providers or self.providers
        lines = self._load_cache(piece)
        if lines is None:
            # 先只用主模型；切到最短仍被拦截才换备用模型（实测备用模型转写 10 分钟的长片段会漏掉大量内容）
            shortest = wav_duration_ms(piece) <= MIN_PIECE_SECONDS * 1000
            lines = self._request_any(piece, providers if shortest else providers[:1])
        if lines is None:  # 被拦截：对半切开重试，已是最短就记为没能转写
            return self._split_and_retry(piece, offset_ms, skipped, providers)
        return _to_segments(lines, offset_ms)

    def _request_any(self, piece: Path, providers: Sequence[LLMProvider]) -> list[TranscriptLine] | None:
        """依次用这些模型转写；成功就按该型号缓存，都被拦截时返回 None。"""
        for provider in providers:
            try:
                lines = self._request(provider, piece)
            except LLMError as exc:
                # 失败请求（如输出被截断、被拦截、结构化校验失败）已消耗的用量也要记账；0 用量由 _add_usage 跳过
                self._record_usage(provider.profile, exc.usage)
                if not isinstance(exc, (EmptyResponseError, StructuredOutputError)):
                    raise
                continue
            if unusable(lines, self._source_languages):
                continue
            # 成功请求的用量已确认记账（_record_usage 返回）后才写缓存：有缓存的结果一定已记账
            self._save_cache(provider, piece, lines)
            return lines
        return None

    def _split_and_retry(
        self, piece: Path, offset_ms: int, skipped: list[tuple[int, int]] | None = None,
        providers: Sequence[LLMProvider] | None = None,
    ) -> list[Segment]:
        duration_ms = wav_duration_ms(piece)
        if duration_ms <= MIN_PIECE_SECONDS * 1000:
            if skipped is None:
                self.skipped.append((offset_ms, offset_ms + duration_ms))
            else:
                skipped.append((offset_ms, offset_ms + duration_ms))
            return []
        halves = halve_wav(piece, piece.parent / f"{piece.stem}_halves")
        return [seg for half, start in halves
                for seg in self._transcribe_piece(half, offset_ms + start, skipped, providers)]

    def _request(self, provider: LLMProvider, piece: Path) -> list[TranscriptLine]:
        mp3 = piece.with_suffix(".mp3")
        if not mp3.is_file():
            encode_mp3(piece, mp3)
        result = provider.generate_structured(
            [AudioPart(mp3.read_bytes(), "audio/mp3"), TextPart(self._instruction)], TranscriptChunk,
            system=self._system,
        )
        self._record_usage(billed_profile(result, provider.profile), result.usage)
        return result.output.lines

    def _record_usage(self, profile: ModelProfile, usage: Usage) -> None:
        """串行时立即记账；并发时交给主线程记账，并等它确认后才返回（调用方随后才写缓存）。"""
        if self._billing is None:
            self._add_usage(profile, usage)
            return
        ticket = _UsageTicket(profile, usage)
        self._billing.put(ticket)
        ticket.event.wait()
        if ticket.error is not None:
            raise ticket.error

    @property
    def _source_languages(self) -> list[str]:
        """有现场翻译时的授课语言：结果里一句都没有，说明老师的原话被漏掉了。"""
        return self.settings.languages if self.settings.interpreted else []

    @staticmethod
    def _cache_path(provider: LLMProvider, piece: Path) -> Path:
        model = re.sub(r"[^\w.-]", "_", provider.profile.model)
        return piece.with_name(f"{piece.stem}.{model}.json")

    def _load_cache(self, piece: Path) -> list[TranscriptLine] | None:
        """按主模型、备用模型的顺序找已有的、可用的结果；损坏的缓存（例如写到一半时任务被取消）当作没有。"""
        for provider in self.providers:
            path = self._cache_path(provider, piece)
            if not path.is_file():
                continue
            try:
                lines = TranscriptChunk.model_validate_json(path.read_text(encoding="utf-8")).lines
            except ValueError:
                continue
            if not unusable(lines, self._source_languages):
                return lines
        return None

    def _save_cache(self, provider: LLMProvider, piece: Path, lines: Sequence[TranscriptLine]) -> None:
        payload = TranscriptChunk(lines=list(lines)).model_dump_json()
        self._cache_path(provider, piece).write_text(payload, encoding="utf-8")


def unusable(lines: Sequence[TranscriptLine], source_languages: Sequence[str] = ()) -> bool:
    """结果不可用：一半以上的句子是空的或只有「[听不清]」；或者给了授课语言（有现场翻译的课），清楚的句子不少，
    却没有一句授课语言。多半是上游过滤了老师的原话。没有句子（整段静音）不算。"""
    clear = [line for line in lines if not _UNCLEAR.fullmatch(line.text)]
    if len(clear) * 2 < len(lines):
        return True
    if not source_languages or len(clear) < LANGUAGE_CHECK_LINES:
        return False
    sources = {_base_language(code) for code in source_languages}
    return not any(_base_language(line.lang) in sources for line in clear)


def _base_language(code: str) -> str:
    return code.strip().lower().split("-")[0]


def _to_segments(lines: Sequence[TranscriptLine], offset_ms: int) -> list[Segment]:
    """换算成整段音频的时间；时间缺失或倒退时取不早于上一句的时间，保证时间轴单调。"""
    segments: list[Segment] = []
    last_end = offset_ms
    for line in lines:
        text = line.text.strip()
        if not text:
            continue
        start = _time_not_before(line.start, offset_ms, last_end)
        end = _time_not_before(line.end, offset_ms, start)
        segments.append(Segment(start, end, text, line.lang.strip().lower()))
        last_end = end
    return segments


def _time_not_before(value: str, offset_ms: int, floor_ms: int) -> int:
    try:
        return max(offset_ms + parse_timecode(value), floor_ms)
    except ValueError:
        return floor_ms
