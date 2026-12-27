"""「听原话」小窗的数据：一句话前后几句听写，以及从哪里开始放录音。各页面点录音时间时用，不离开当前页。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from ..library import Lecture, LibraryError
from .forms import library_of

router = APIRouter()
AROUND = 4  # 前后各几句


@router.get("/api/lectures/{lecture_id}/around")
def around(request: Request, lecture_id: int, t: int = 0) -> dict[str, Any]:
    """t 是那句话开始的毫秒数。lines 里每项是（开始毫秒, 文字, 是不是这一句）。"""
    with library_of(request) as library:
        try:
            lecture = library.lecture_by_id(lecture_id)
        except LibraryError:
            raise HTTPException(404, "没有这一讲") from None
        segments = library.segments(lecture_id)
    at = max((index for index, segment in enumerate(segments) if segment.start_ms <= t), default=0)
    lines = [(segment.start_ms, segment.text, index == at)
             for index, segment in enumerate(segments) if at - AROUND <= index <= at + AROUND]
    return {"seq": lecture.seq, "title": lecture.title, "lines": lines, "media": media_at(lecture, t)}


def media_at(lecture: Lecture, t: int) -> dict[str, Any] | None:
    """这句话在哪个录音文件的第几秒；原文件不在了返回 None，小窗里就不给播放按钮。"""
    for part, offset in reversed(list(zip(lecture.parts, lecture.part_offsets(), strict=True))):
        if offset <= t:
            return ({"url": f"/media/{lecture.id}/{part.part}", "start": (t - offset) / 1000}
                    if Path(part.media_path).is_file() else None)
    return None
