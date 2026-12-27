"""笔记完整性：按笔记引用到的句子编号，判断课堂转写有没有整段漏掉。"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import groupby
from typing import Sequence

from ..asr.base import Segment
from ..library import Library
from ..schemas import LectureNotes
from ..timecode import format_ms
from ..user_marks import OffTopic, off_topics

MIN_EVIDENCE_SEGMENTS = 15  # 转写短于这两个数时，没有知识点和例题也算正常
MIN_EVIDENCE_CHARS = 800
# 最长的一段没有被引用的转写，同时达到下面两个数才算不完整：
# 比例按 31 讲真实数据校准，完整的笔记里这一段最多占全讲 7%；分段整理时只要有一段返回空，
# 就至少占 19%（按真实分段逐段模拟），取两者之间；字数约合 10 分钟，避免短录音因为引用稀疏被误报。
MAX_GAP_RATIO = 0.15
MIN_GAP_CHARS = 3000
LONG_GAP_MS = 10 * 60 * 1000  # 没到上面的门槛、但长过这个数的，只在时间轴上画出来，不提示

_Line = tuple[int, int, int, int]  # 一句转写：编号（从 1 开始）、字数、开始和结束时间（毫秒）


@dataclass(frozen=True)
class NotesCoverage:
    total: int
    total_chars: int
    has_content: bool  # 有知识点或例题（习题课可能只有例题）
    has_citation: bool  # 至少引用到一句真实存在的转写
    gap_chars: int  # 最长的一段没有被引用的转写；全部引用到时为 0
    gap_start_ms: int | None
    gap_end_ms: int | None  # 这一段一直到讲尾时为空

    @property
    def no_evidence(self) -> bool:
        return (
            self.total >= MIN_EVIDENCE_SEGMENTS
            and self.total_chars >= MIN_EVIDENCE_CHARS
            and not (self.has_content and self.has_citation)
        )

    @property
    def incomplete(self) -> bool:
        return self.no_evidence or (
            self.gap_chars >= MIN_GAP_CHARS
            and self.gap_chars > self.total_chars * MAX_GAP_RATIO
        )


def notes_coverage(notes: LectureNotes, segments: Sequence[Segment]) -> NotesCoverage:
    return _coverage(notes, [
        (number, len(segment.text), segment.start_ms, segment.end_ms)
        for number, segment in enumerate(segments, start=1)
    ])


def library_coverage(library: Library, lecture_id: int) -> NotesCoverage | None:
    """直接从书库算完整性；只读句子编号、字数和时间，不读转写正文。还没有笔记时返回 None。
    用户确认过「不是本课内容」的那一段不算缺。"""
    notes = library.notes(lecture_id)
    if notes is None:
        return None
    return _coverage(notes, _library_lines(library, lecture_id), off_topics(library, lecture_id))


def long_gaps(library: Library, lecture_id: int) -> list[tuple[int, int]]:
    """没写进笔记、也没确认过不是本课内容、长过 LONG_GAP_MS 的每一段：（开始毫秒, 结束毫秒）。"""
    notes = library.notes(lecture_id)
    if notes is None:
        return []
    found = _gaps(_library_lines(library, lecture_id), _cited(notes), off_topics(library, lecture_id))
    return [(gap[0][2], gap[-1][3]) for gap in found if gap[-1][3] - gap[0][2] >= LONG_GAP_MS]


def _library_lines(library: Library, lecture_id: int) -> list[_Line]:
    rows = library.conn.execute(
        "SELECT idx, LENGTH(text) AS chars, start_ms, end_ms FROM segment WHERE lecture_id = ? ORDER BY idx",
        (lecture_id,),
    )
    return [(row["idx"], row["chars"], row["start_ms"], row["end_ms"]) for row in rows]


def gap_text(coverage: NotesCoverage) -> str:
    """没整理到的那一段：到讲尾写「1:56:49 之后的内容」，在中间写「0:12:00–1:10:00 的内容」；没有时为空串。"""
    if coverage.gap_start_ms is None:
        return ""
    start = format_ms(coverage.gap_start_ms)
    if coverage.gap_end_ms is None:
        return f"{start} 之后的内容"
    end = format_ms(coverage.gap_end_ms)
    if end.count(":") > start.count(":"):  # 结束超过一小时：开始也补上小时，免得 12:00 被看成 12 点
        start = f"0:{start}"
    return f"{start}–{end} 的内容"


def _cited(notes: LectureNotes) -> set[int]:
    """知识点、例题和考点信号引用到的句子都算整理过；超出范围的编号自然对不上，等于没有引用。"""
    return {
        segment_id
        for item in (*notes.knowledge_points, *notes.examples, *notes.signals)
        for segment_id in item.segment_ids
    }


def _gaps(lines: Sequence[_Line], cited: set[int], ignored: Sequence[OffTopic]) -> list[list[_Line]]:
    """一段一段没被引用的转写；确认过不是本课内容的句子不算缺。"""
    def missing(line: _Line) -> bool:
        return line[0] not in cited and not any(topic.contains(line[2]) for topic in ignored)

    return [list(group) for lost, group in groupby(lines, key=missing) if lost]


def _coverage(notes: LectureNotes, lines: Sequence[_Line], ignored: Sequence[OffTopic] = ()) -> NotesCoverage:
    cited = _cited(notes)
    longest = max(_gaps(lines, cited, ignored), key=_chars, default=[])
    return NotesCoverage(
        total=len(lines),
        total_chars=_chars(lines),
        has_content=bool(notes.knowledge_points or notes.examples),
        has_citation=any(line[0] in cited for line in lines),
        gap_chars=_chars(longest),
        gap_start_ms=longest[0][2] if longest else None,
        gap_end_ms=longest[-1][3] if longest and longest[-1] != lines[-1] else None,
    )


def _chars(lines: Sequence[_Line]) -> int:
    return sum(line[1] for line in lines)
