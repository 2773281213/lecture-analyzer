"""每门课的封面和书名签：用哪张图案，图案怎么写进页面，课名怎么排。

有哪十种、新课挑哪种在 covers.py；挑好就记在 ui_state 里，删课、换顺序都不变。
书名签是竖的：中日韩文字竖着排，一两个字母或数字横着放正，更长的英文和真书脊一样转过来写。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path

from markupsafe import Markup
from starlette.requests import Request

from ..library import Course
from ..ui_state import UiState, fill_covers, load_ui
from .covers import COVERS, pick

TWO_LINES_FROM = 8  # 超过这么多个字分两列
_LATIN = re.compile(r"[!-~]+")
_UPRIGHT = re.compile(r"(?<![!-~])(?<![!-~] )([0-9A-Za-z]{1,2})(?![!-~])(?! [!-~])")  # 旁边也是英文词的（of the Cell）跟着横过来


def cover_ids(data_dir: Path, courses: Sequence[Course], state: UiState | None = None) -> dict[int, str]:
    """每门课的封面编号；还没有的挑一张并记住。"""
    state = state or load_ui(data_dir)
    found = {course.id: state.course(course.id).cover for course in courses}
    fresh: dict[int, str] = {}
    for course in sorted(courses, key=lambda item: item.id):  # 按加入的先后，挑的时候要避开最近几门的
        if found[course.id] not in COVERS:
            used = [found[key] for key in sorted(found) if found[key] in COVERS]
            fresh[course.id] = found[course.id] = pick(course.name, used)
    if fresh:
        kept = fill_covers(data_dir, fresh, COVERS)
        found.update({key: cover for key in fresh if (cover := kept.course(key).cover) in COVERS})
    return found


# ---------- 图案 ----------


@lru_cache(maxsize=1)
def _drawings() -> dict[str, Markup]:
    """covers.svg 里的十种图案，编号 → 整个 <symbol>。"""
    text = (Path(__file__).parent / "static" / "covers.svg").read_text(encoding="utf-8")
    return {match[1]: Markup(match[0]) for match in re.finditer(r'<symbol id="cover-(\w+)".*?</symbol>', text, re.DOTALL)}


def drawing(request: Request, cover: str) -> Markup:
    """这一页第一次用到这种封面时给出图案本身，再用到就是空的，只引用前面那份。

    图案不单独去取：桌面程序每次启动端口都不同，浏览器的缓存用不上，书会先是一块纯色，过一会儿图案才出来。
    """
    drawn: set[str] = getattr(request.state, "covers_drawn", set())
    if cover in drawn:
        return Markup()
    request.state.covers_drawn = drawn | {cover}
    return _drawings().get(cover, Markup())


# ---------- 书名签 ----------


def width(text: str) -> float:
    """竖着排有多长，以一个汉字为一：横过来的英文大约半个字，放正的一两个字母占一个字。"""
    upright = _UPRIGHT.sub("字", text)
    return sum(.62 if _LATIN.fullmatch(char) else .35 if char.isspace() else 1 for char in upright)


def title_lines(name: str) -> list[str]:
    """课名分一列还是两列。英文在空格处分，中文从中间分，不把一个英文词拆开。"""
    name = " ".join(name.split())
    if width(name) <= TWO_LINES_FROM:
        return [name]
    half = width(name) / 2
    cuts = [i for i in range(1, len(name)) if not (_LATIN.fullmatch(name[i - 1]) and _LATIN.fullmatch(name[i]))]
    if not cuts:
        return [name]
    at = min(cuts, key=lambda i: abs(width(name[:i].strip()) - half))
    return [name[:at].strip(), name[at:].strip()]


def slip(name: str) -> Markup:
    """书名签；大小由放的地方定，见 shell.css 的 .slip。"""
    lines = title_lines(name)
    inside = Markup("").join(
        Markup("<span>{}</span>").format(Markup(_UPRIGHT.sub(r"<i>\1</i>", str(Markup.escape(line))))) for line in lines)
    return Markup('<span class="slip{}" style="--n: {:.2f}">{}</span>').format(
        " two" if len(lines) > 1 else "", max(map(width, lines)), inside)
