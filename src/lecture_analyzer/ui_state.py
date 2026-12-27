"""界面记住的事：每门课看到哪、怎么看、用哪张封面，哪些提醒不用再提。

存在书库的数据目录里（ui_state.json），不放浏览器里：桌面程序每次启动端口都不同，localStorage 会丢。
和 looks.json 一样，读出来的值一律当作不可信：文件坏了、取值不认识，都退回默认，不报错，下次保存时就改好了。
存不上（磁盘满了、文件被占住）也不报错，页面照常打开，见 state_file.py；要不要跟用户说，由调用的地方看返回值定。

看过哪些考点不在这里，照旧存在书库里；这里丢了，最多是从头找一下上次看到哪。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Container, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import state_file

STATE_FILE = "ui_state.json"
VIEWS = ("ai", "points", "types")  # 看重点的三种排法
FLAGS = ("long", "recall", "sources")  # 一长页、遮住答案、看出处
SORTS = ("exam", "recent", "name", "custom")  # 书架怎么排
MAX_TOKENS = 500  # 不用再提的、先不管的，只留最近这么多条
MAX_CHARS = 120  # 位置、范围这些短字段最长多少字

_lock = threading.Lock()


@dataclass(frozen=True)
class CourseState:
    """一门课的。at 和 scope 按排法分开记：三种排法里的考点不是同一批。"""

    view: str = ""  # 上次用哪种排法；空的由页面定
    at: Mapping[str, str] = field(default_factory=dict)  # 排法 → 看到哪一个
    scope: Mapping[str, str] = field(default_factory=dict)  # 排法 → 只看哪些
    cover: str = ""  # 封面编号
    lecture: int = 0  # 上次打开的是哪一讲（讲的编号）
    when: Mapping[str, int] = field(default_factory=dict)  # 排法 → 最后一次在那里翻动是什么时候（毫秒）


@dataclass(frozen=True)
class Theme:
    """现在用哪套配色。以 Cookie 为准（web/themes.py），这里只是抄一份：桌面程序开窗口时网页还没打开，读不到 Cookie。"""

    night: str = ""  # Windows 是深色时用哪一套
    day: str = ""  # Windows 是浅色时用哪一套
    chosen: str = ""  # 不跟着 Windows 换时一直用的那一套；空的就是跟着换


@dataclass(frozen=True)
class UiState:
    last_course: int = 0  # 上次看的是哪门课
    last_when: int = 0  # 那是什么时候（毫秒）
    courses: Mapping[int, CourseState] = field(default_factory=dict)
    flags: frozenset[str] = frozenset()  # 现在开着的，取值见 FLAGS
    dismissed: tuple[str, ...] = ()  # 不用再提的提醒
    later: tuple[str, ...] = ()  # 点过「先不管它」的那几次停下
    sort: str = SORTS[0]
    theme: Theme = Theme()

    def course(self, course_id: int) -> CourseState:
        return self.courses.get(course_id, CourseState())


# ---------- 读 ----------


def load_ui(data_dir: Path) -> UiState:
    with _lock:
        try:
            return _parse(state_file.read(data_dir / STATE_FILE))
        except state_file.Unreadable:
            return UiState()


def _parse(stored: dict[str, Any]) -> UiState:
    courses = stored.get("courses")
    last, flags, sort = stored.get("last_course"), stored.get("flags"), stored.get("sort")
    return UiState(
        last_course=last if type(last) is int else 0, last_when=_moment(stored.get("last_when")),
        courses={int(key): _course(value) for key, value in courses.items()
                 if key.isdecimal() and isinstance(value, dict)} if isinstance(courses, dict) else {},
        flags=frozenset(name for name in flags if name in FLAGS) if isinstance(flags, list) else frozenset(),
        dismissed=_tokens(stored.get("dismissed")), later=_tokens(stored.get("later")),
        sort=sort if sort in SORTS else SORTS[0], theme=_theme(stored.get("theme")))


def _course(value: dict[str, Any]) -> CourseState:
    when = value.get("when")
    return CourseState(view=value["view"] if value.get("view") in VIEWS else "", at=_by_view(value.get("at")),
                       when={view: _moment(when.get(view)) for view in VIEWS if view in when} if isinstance(when, dict) else {},
                       scope=_by_view(value.get("scope")), cover=_short(value.get("cover")),
                       lecture=value["lecture"] if type(value.get("lecture")) is int else 0)


def _theme(value: object) -> Theme:
    return Theme(*(_short(value.get(name)) for name in ("night", "day", "chosen"))) if isinstance(value, dict) else Theme()


def _by_view(value: object) -> dict[str, str]:
    return {view: text for view in VIEWS if (text := _short(value.get(view)))} if isinstance(value, dict) else {}


def _moment(value: object) -> int:
    """存着的时刻。比现在还晚的不算数：电脑的时钟往回调过，不能让以后存的都当成旧的。"""
    return value if type(value) is int and 0 < value <= _now() else 0


def _now() -> int:
    return int(time.time() * 1000)


def _short(value: object) -> str:
    return value if isinstance(value, str) and len(value) <= MAX_CHARS and value.isprintable() else ""


def _tokens(value: object) -> tuple[str, ...]:
    return tuple(text for item in value if (text := _short(item)))[-MAX_TOKENS:] if isinstance(value, list) else ()


# ---------- 写 ----------


def save_place(data_dir: Path, course_id: int, *, view: str = "", at: str = "", scope: str | None = None,
               when: int | None = None) -> UiState:
    """记下这门课现在用哪种排法、看到哪一个、只看哪些；它也就成了上次看的那门。没传的不动，scope 传空表示用默认范围。

    when 是人在那一页上最后翻动的时刻（毫秒），不传就是现在。页面离开时才发的那一条会比下一页的到得晚：
    后到的旧记录只补自己那种排法里看到哪，不能把排法、上次看的课改回去。
    """
    moment = min(when or _now(), _now())

    def change(state: UiState) -> UiState:
        old = state.course(course_id)
        kind = view if view in VIEWS else old.view
        new = old
        if kind and moment >= old.when.get(kind, 0):
            new = replace(new, view=kind if moment >= max(old.when.values(), default=0) else old.view,
                          at={**old.at, kind: at} if _short(at) else old.at, when={**old.when, kind: moment})
            if scope is not None:
                others = {key: value for key, value in old.scope.items() if key != kind}
                new = replace(new, scope={**others, kind: scope} if _short(scope) else others)
        state = replace(state, courses={**state.courses, course_id: new})
        return replace(state, last_course=course_id, last_when=moment) if moment >= state.last_when else state

    return _change(data_dir, change)


def open_course(data_dir: Path, course_id: int) -> UiState:
    """打开过这门课的看重点：它成了上次看的那门。用哪种排法、看到哪都不动。"""
    return _change(data_dir, lambda state: replace(state, last_course=course_id, last_when=_now()))


def save_lecture(data_dir: Path, course_id: int, lecture_id: int) -> UiState:
    """记下这门课上次打开的是哪一讲；它也就成了上次看的那门。"""
    return _change(data_dir, lambda state: replace(state, last_course=course_id, last_when=_now(), courses={
        **state.courses, course_id: replace(state.course(course_id), lecture=lecture_id)}))


def save_cover(data_dir: Path, course_id: int, cover: str) -> bool:
    """用户自己选的；没有存上返回 False，要跟他说一声。"""
    state = _change(data_dir, lambda state: _with_covers(state, {course_id: cover}))
    return state.course(course_id).cover == cover


def fill_covers(data_dir: Path, covers: Mapping[int, str], known: Container[str]) -> UiState:
    """替还没有封面的课挑的。只补空着的：刚才读不了文件时会以为都没有，不能把用户自己选的换掉。"""
    return _change(data_dir, lambda state: _with_covers(
        state, {key: cover for key, cover in covers.items() if state.course(key).cover not in known}))


def _with_covers(state: UiState, covers: Mapping[int, str]) -> UiState:
    return replace(state, courses={
        **state.courses, **{key: replace(state.course(key), cover=_short(cover)) for key, cover in covers.items()}})


def save_flag(data_dir: Path, name: str, on: bool) -> UiState:
    if name not in FLAGS:
        raise ValueError(f"没有这个开关：{name}")
    return _change(data_dir, lambda state: replace(state, flags=state.flags | {name} if on else state.flags - {name}))


def save_sort(data_dir: Path, sort: str) -> UiState:
    return _change(data_dir, lambda state: replace(state, sort=sort if sort in SORTS else SORTS[0]))


def save_theme(data_dir: Path, theme: Theme) -> UiState:
    return _change(data_dir, lambda state: replace(state, theme=theme))


def dismiss(data_dir: Path, tokens: Iterable[str]) -> UiState:
    """这几条提醒以后不用再提。"""
    return _change(data_dir, lambda state: replace(state, dismissed=_add(state.dismissed, tokens)))


def put_off(data_dir: Path, tokens: Iterable[str]) -> UiState:
    """这一次停下的先不管：不再占首页的大位置。"""
    return _change(data_dir, lambda state: replace(state, later=_add(state.later, tokens)))


def forget_course(data_dir: Path, course_id: int) -> UiState:
    """课删掉以后把它的也清掉：书库会把编号给下一门新课用，不能让新课接着旧课的位置和封面。"""
    return _change(data_dir, lambda state: replace(
        state, last_course=0 if state.last_course == course_id else state.last_course,
        courses={key: value for key, value in state.courses.items() if key != course_id}))


def _add(old: tuple[str, ...], new: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys([*old, *(token for token in new if _short(token))]))[-MAX_TOKENS:]


def _change(data_dir: Path, change: Callable[[UiState], UiState]) -> UiState:
    """读、改、写在同一把锁里，两个页面同时存也不会互相盖掉；没有变化就不写文件。

    返回的是现在真正存着的：现在读不了就不存（不能拿空的盖掉别的课），写不进去的还是原来那份。
    """
    path = data_dir / STATE_FILE
    with _lock:
        try:
            old = _parse(state_file.read(path))
        except state_file.Unreadable:
            return UiState()
        new = change(old)
        return new if new == old or state_file.write(path, _stored(new)) else old


def _stored(state: UiState) -> dict[str, Any]:
    courses = {str(key): {"view": course.view, "at": dict(course.at), "scope": dict(course.scope), "cover": course.cover,
                           "lecture": course.lecture, "when": dict(course.when)}
               for key, course in state.courses.items()}
    return {"last_course": state.last_course, "last_when": state.last_when, "courses": courses, "flags": sorted(state.flags),
            "dismissed": list(state.dismissed), "later": list(state.later), "sort": state.sort,
            "theme": {"night": state.theme.night, "day": state.theme.day, "chosen": state.theme.chosen}}
