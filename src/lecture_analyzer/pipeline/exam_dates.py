"""老师在课上说到考试时间的话：同一句里既说到考试，又有几月几号。

只列出来给用户参考，不从里面猜日期、也不自动填：听写会把数字听错，老师也常改时间。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..library import Course, Library

_NUMBER = r"[0-9０-９一二三四五六七八九十]+"
_EXAM = re.compile(r"考试|期末|期中|시험|기말|중간고사")
_DAY = re.compile(rf"{_NUMBER}\s*月.{{0,3}}{_NUMBER}\s*[号日]|\d+\s*월\s*\d+\s*일")


@dataclass(frozen=True)
class ToldDate:
    lecture_id: int
    seq: int
    start_ms: int
    text: str


def told_exam_dates(library: Library, course: Course) -> list[ToldDate]:
    """按讲次和时间排列。先用 LIKE 粗筛带「月」的句子，不必把整门课的听写都读出来。"""
    rows = library.conn.execute(
        "SELECT s.lecture_id, l.seq, s.start_ms, s.text FROM segment s JOIN lecture l ON l.id = s.lecture_id"
        " WHERE l.course_id = ? AND (s.text LIKE '%月%' OR s.text LIKE '%월%') ORDER BY l.seq, s.idx", (course.id,))
    return [ToldDate(row["lecture_id"], row["seq"], row["start_ms"], row["text"]) for row in rows
            if _EXAM.search(row["text"]) and _DAY.search(row["text"])]
