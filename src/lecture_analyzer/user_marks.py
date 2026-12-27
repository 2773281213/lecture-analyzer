"""用户自己标的三样东西（书库 v9）：不是本课内容的一段录音、考试日期、AI 整理里「看过了」的考点。

- 不是本课内容：下课忘了关录音、录进了别的课，确认后不再提示「笔记不完整」。只对确认时那份听写有效：
  记下听写的指纹，读取时对不上就当没有，重新听写后自动作废，不用另外清理；
- 考试日期：一门课一个，只给首页排序和倒计时用。不放进考试方案——方案一改，全部笔记都会被判成过期；
- 看过了：按考点名记（归一化后比较），和按章节复习的进度分开。成品入库新版本时，名字没变的考点仍算看过。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from .asr.base import Segment
from .library import Library, LibraryError
from .textnorm import normalize_zh

OFF_TOPIC_REASONS = {"left_on": "下课忘了关录音", "other_course": "录进了别的课"}
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_YEARS = range(2000, 2101)  # 手滑打成 0026 年之类的不收


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------- 不是本课内容 ----------


@dataclass(frozen=True)
class OffTopic:
    id: int
    lecture_id: int
    start_ms: int
    end_ms: int | None  # 为空表示一直到录音结尾
    reason: str
    confirmed_at: str

    @property
    def reason_label(self) -> str:
        return OFF_TOPIC_REASONS.get(self.reason, self.reason)

    def contains(self, start_ms: int) -> bool:
        """从这一刻开始的一句话在不在确认过的这一段里。"""
        return self.start_ms <= start_ms and (self.end_ms is None or start_ms < self.end_ms)


def transcript_fingerprint(segments: Sequence[Segment]) -> str:
    """一份听写的指纹：时间或文字有任何变化都会不同。"""
    digest = hashlib.sha256()
    for segment in segments:
        digest.update(f"{segment.start_ms}\t{segment.end_ms}\t{segment.text}\n".encode())
    return digest.hexdigest()


def off_topics(library: Library, lecture_id: int) -> list[OffTopic]:
    """这一讲现在仍然有效的确认，按时间排列；对应旧听写的不返回。"""
    rows = library.conn.execute(
        "SELECT * FROM lecture_off_topic WHERE lecture_id = ? ORDER BY start_ms, id", (lecture_id,)).fetchall()
    if not rows:
        return []  # 绝大多数讲没有确认过，不必为了算指纹把整份听写读出来
    current = transcript_fingerprint(library.segments(lecture_id))
    return [OffTopic(row["id"], row["lecture_id"], row["start_ms"], row["end_ms"], row["reason"], row["confirmed_at"])
            for row in rows if row["transcript"] == current]


def confirm_off_topic(library: Library, lecture_id: int, start_ms: int, end_ms: int | None, reason: str) -> OffTopic:
    """确认一段不是本课内容；同一起点再确认一次就是改原来那条，对应旧听写的顺手清掉。"""
    if reason not in OFF_TOPIC_REASONS:
        raise LibraryError("请选择这一段是什么")
    if start_ms < 0 or (end_ms is not None and end_ms <= start_ms):
        raise LibraryError("这一段的起止时间不正确")
    library.lecture_by_id(lecture_id)
    segments = library.segments(lecture_id)
    if not segments:
        raise LibraryError("这一讲还没有听写，不能确认")
    transcript, now = transcript_fingerprint(segments), _now()
    with library.immediate():
        library.conn.execute(
            "DELETE FROM lecture_off_topic WHERE lecture_id = ? AND (start_ms = ? OR transcript <> ?)",
            (lecture_id, start_ms, transcript))
        cursor = library.conn.execute(
            "INSERT INTO lecture_off_topic (lecture_id, start_ms, end_ms, reason, transcript, confirmed_at)"
            " VALUES (?, ?, ?, ?, ?, ?)", (lecture_id, start_ms, end_ms, reason, transcript, now))
    return OffTopic(int(cursor.lastrowid), lecture_id, start_ms, end_ms, reason, now)


def undo_off_topic(library: Library, lecture_id: int, record_id: int) -> bool:
    """撤销一条确认；已经撤销过的返回 False。"""
    with library.immediate():
        cursor = library.conn.execute(
            "DELETE FROM lecture_off_topic WHERE id = ? AND lecture_id = ?", (record_id, lecture_id))
    return cursor.rowcount > 0


# ---------- 考试日期 ----------


def parse_exam_date(text: str) -> date:
    """只认 2026-12-24 这一种写法（日期输入框交上来的就是它）。"""
    value = text.strip()
    try:
        day = date.fromisoformat(value) if _ISO_DATE.fullmatch(value) else None
    except ValueError:
        day = None
    if day is None or day.year not in _YEARS:
        raise LibraryError("考试日期不正确，请写成 2026-12-24 这样")
    return day


def exam_dates(library: Library) -> dict[int, date]:
    """填过考试日期的课：{课程编号: 日期}。"""
    found: dict[int, date] = {}
    for row in library.conn.execute("SELECT course_id, exam_date FROM course_exam_date"):
        try:
            found[row["course_id"]] = parse_exam_date(row["exam_date"])
        except LibraryError:
            continue  # 库里的值被改坏时当作没填，不能让首页打不开
    return found


def exam_date(library: Library, course_id: int) -> date | None:
    return exam_dates(library).get(course_id)


def set_exam_date(library: Library, course_id: int, day: date | None) -> None:
    """保存一门课的考试日期；传 None 表示清掉。"""
    library.course_by_id(course_id)
    with library.immediate():
        if day is None:
            library.conn.execute("DELETE FROM course_exam_date WHERE course_id = ?", (course_id,))
        else:
            library.conn.execute(
                "INSERT OR REPLACE INTO course_exam_date (course_id, exam_date, updated_at) VALUES (?, ?, ?)",
                (course_id, day.isoformat(), _now()))


# ---------- AI 整理的「看过了」 ----------


def seen_topics(library: Library, course_id: int) -> dict[str, str]:
    """这门课标过「看过了」的考点：{归一化的考点名: 时间}。查某个考点时先用 normalize_zh 处理它的名字。"""
    rows = library.conn.execute("SELECT name_norm, seen_at FROM handoff_seen WHERE course_id = ?", (course_id,))
    return {row["name_norm"]: row["seen_at"] for row in rows}


def set_topic_seen(library: Library, course_id: int, name: str, seen: bool) -> None:
    """name 是考点名本身，不带编号和「（老师说必考）」这类说明：换一版时说明可能变，名字不变就仍算看过。"""
    name_norm = normalize_zh(name)
    if not name_norm:
        raise LibraryError("考点名称不正确")
    library.course_by_id(course_id)
    with library.immediate():
        if seen:
            library.conn.execute(
                "INSERT OR REPLACE INTO handoff_seen (course_id, name_norm, seen_at) VALUES (?, ?, ?)",
                (course_id, name_norm, _now()))
        else:
            library.conn.execute(
                "DELETE FROM handoff_seen WHERE course_id = ? AND name_norm = ?", (course_id, name_norm))
