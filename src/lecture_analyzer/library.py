"""书库（SQLite）：一门课是一本书，一讲是书里的一章；一讲可以由多个文件（节）组成，处理时合并成一讲。

这里保存课程设置、讲的信息与处理进度、转写、课件页、笔记、考点信号、标签、复习进度和模型调用记录；
课程记忆（L2）和总复习的读写在 knowledge.py。表结构与迁移在 library_schema.py。
每次操作用独立连接即可（单机、低并发）；网页服务按请求各开一个连接。
后台任务在子进程里执行，和界面同时读写书库：书库用 WAL 模式（读写互不阻塞），写入遇到对方正在写时等待；
因此不要在没提交的写操作期间调用模型（会让其他进程等待超时）。
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from .asr.base import Segment
from .course import CourseSettings, SettingsError, build_settings
from .library_schema import SCHEMA_VERSION, migrate
from .llm import ModelProfile, Usage
from .schemas import LectureNotes, PageDigest, Signal

LECTURE_KINDS = ("normal", "exercise", "review")  # 普通课 / 习题课 / 复习课
LECTURE_STEPS = ("media", "transcribe", "slides", "extract", "validate", "integrate", "book")
# 每一步依赖的上游步骤：上游结果有变化时，传递依赖它的下游步骤必须重置并重跑
STEP_DEPS: dict[str, tuple[str, ...]] = {
    "media": (),
    "transcribe": ("media",),
    "slides": ("transcribe",),
    "extract": ("transcribe", "slides"),
    "validate": ("extract",),
    "integrate": ("validate",),
    "book": ("integrate",),
}
MAX_INSTRUCTIONS_CHARS = 4000
BUSY_TIMEOUT_SECONDS = 30  # 其他进程正在写书库时，最多等这么久
_OPEN_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.35)  # Windows 强杀子进程后 -wal/-shm 句柄释放的毫秒级滞后退避（总计 0.7s）
_TRANSIENT_OPEN_ERRORS = ("disk i/o error", "locking protocol")
MAX_TAG_CHARS = 20
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_UNSAFE_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_FILENAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def safe_name(name: str) -> str:
    """去掉 Windows 文件名里不允许的字符，并规避 CON/NUL 等系统保留名。"""
    cleaned = _UNSAFE_FILENAME_CHARS.sub("_", name).strip(" .") or "未命名"
    if cleaned.split(".")[0].upper() in _RESERVED_FILENAMES:
        cleaned = f"_{cleaned}"
    return cleaned


def downstream_steps(step: str) -> list[str]:
    """返回传递依赖 step 的全部下游步骤（按 LECTURE_STEPS 顺序）。"""
    affected: set[str] = set()
    for candidate in LECTURE_STEPS:
        deps = STEP_DEPS[candidate]
        if step in deps or affected.intersection(deps):
            affected.add(candidate)
    return [candidate for candidate in LECTURE_STEPS if candidate in affected]

# 允许修改的字段各用一条固定语句，不拼接 SQL
_UPDATE_LECTURE_SQL = {
    "title": "UPDATE lecture SET title = ? WHERE id = ?",
    "duration_ms": "UPDATE lecture SET duration_ms = ? WHERE id = ?",
    "date": "UPDATE lecture SET date = ? WHERE id = ?",
    "kind": "UPDATE lecture SET kind = ? WHERE id = ?",
}
_UPDATE_COURSE_SQL = {
    "subject": "UPDATE course SET subject = ? WHERE id = ?",
    "teaching": "UPDATE course SET teaching = ? WHERE id = ?",
    "interpreted_to": "UPDATE course SET interpreted_to = ? WHERE id = ?",
    "note_language": "UPDATE course SET note_language = ? WHERE id = ?",
    "asr": "UPDATE course SET asr = ? WHERE id = ?",
    "instructions": "UPDATE course SET instructions = ? WHERE id = ?",
    "slides": "UPDATE course SET slides = ? WHERE id = ?",
    "exam_plan": "UPDATE course SET exam_plan = ? WHERE id = ?",
}
_SETTINGS_FIELDS = ("subject", "teaching", "interpreted_to", "note_language")
SLIDES_LABELS = {"unset": "未选择", "none": "不提供", "provided": "已提供"}  # 分析前必须先选择是否提供课件
SLIDES_CHOICES = tuple(SLIDES_LABELS)
# 考试方案：整理笔记前必须已确认或已跳过（方案关卡，见 pipeline/exam_plan.py）
EXAM_PLAN_LABELS = {"unset": "未设置", "draft": "待确认", "confirmed": "已确认", "skipped": "已跳过"}
_PARTS_OF_LECTURE = "SELECT * FROM lecture_part WHERE lecture_id = ? ORDER BY part"
_PARTS_OF_COURSE = (
    "SELECT p.* FROM lecture_part p JOIN lecture l ON l.id = p.lecture_id WHERE l.course_id = ?"
    " ORDER BY p.lecture_id, p.part"
)
_ALL_PARTS = "SELECT * FROM lecture_part ORDER BY lecture_id, part"


class LibraryError(LookupError):
    """书库里找不到对象、输入不合法，或数据不一致。"""


def error_text(exc: BaseException) -> str:
    """显示给使用者的报错：异常原文，加上处理途中用 add_note 补充的说明（例如前面哪几讲没有更新）。"""
    return "\n".join([str(exc), *getattr(exc, "__notes__", ())])


@dataclass(frozen=True)
class Course:
    id: int
    name: str
    settings: CourseSettings
    asr: str | None  # 课程专用的转写方案；为空时用 config.toml 的 [asr]
    instructions: str = ""  # 用户对这门课的补充要求（课程提示词）
    position: int = 0  # 书架上的自定义顺序
    slides: str = "unset"  # 是否提供课件：unset 还没选择 / none 不提供 / provided 已提供
    exam_plan: str = "unset"  # 考试方案：unset 未设置 / draft 待确认 / confirmed 已确认 / skipped 已跳过


@dataclass(frozen=True)
class LecturePart:
    part: int  # 第几节，从 1 开始
    media_path: str
    duration_ms: int | None  # 抽音频后填写


@dataclass(frozen=True)
class Lecture:
    id: int
    course_id: int
    seq: int
    title: str
    date: str
    kind: str
    duration_ms: int | None
    created_at: str = ""
    parts: tuple[LecturePart, ...] = ()
    status: dict[str, dict[str, Any]] = field(default_factory=dict)

    def step_state(self, step: str) -> str:
        return str(self.status.get(step, {}).get("state", ""))

    def kept_since(self, since: str) -> bool:
        """从 since（提出重做的时间）起，这一讲又决定保留原来的、不重做了。"""
        return str(self.status.get("media", {}).get("kept_at", "")) >= since

    def steps_to_redo(self, steps: Iterable[str], since: str) -> list[str]:
        """要求重做的这些步骤里，从 since（提出重做的时间）起还没重做好的；没记下完成时间的，按没重做算。
        用户后来说保留原来的，就一步都不重做；只是当时录音不在的，还要再试。"""
        if self.kept_since(since) and not self.status["media"].get("absent"):
            return []
        return [step for step in steps if self.step_state(step) not in ("done", "skipped")
                or str(self.status[step].get("at", "")) < since]

    @property
    def integrate_log_current(self) -> bool:
        """级联清空 integrate 前，其整合日志是否曾处于最新的 done 状态（用于快照重放判定）。"""
        info = self.status.get("integrate", {})
        return info.get("state") == "done" or bool(info.get("log_current"))

    def part_offsets(self) -> list[int]:
        """各节在整讲时间轴上的起点（毫秒）；时长未知的节按 0 计（只在抽音频之前出现）。"""
        offsets, total = [], 0
        for part in self.parts:
            offsets.append(total)
            total += part.duration_ms or 0
        return offsets

    @property
    def last_activity(self) -> str:
        """最近一次处理的时间（没处理过时为添加时间），用于"最近更新"排序。"""
        return max([info.get("at", "") for info in self.status.values()] + [self.created_at])


@dataclass(frozen=True, order=True)
class PageRef:
    """课程资料里的一页。"""

    material_id: int
    page_no: int  # 从 1 开始


@dataclass(frozen=True)
class CheckedSignal:
    """通过原话校验后的考点信号；segment_ids 可能已校正为原话实际所在的位置。"""

    signal: Signal
    valid: bool
    method: str  # window / fuzzy / global / slide；未通过时为空
    segment_ids: list[int]


def _clear_step(status: dict[str, dict[str, Any]], step: str, *, preserve_integrate_snapshot: bool) -> None:
    """清除单个步骤的进度；若本次为 extract 之前的级联清空且原 integrate 为 done，保留快照最新标记。"""
    if step == "integrate" and preserve_integrate_snapshot:
        prev = status.get("integrate", {})
        if prev.get("state") == "done" or prev.get("log_current"):
            status["integrate"] = {"state": "", "log_current": True}
            return
    status.pop(step, None)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def clean_tag(tag: str) -> str:
    value = tag.strip()
    if not value or len(value) > MAX_TAG_CHARS or _CONTROL_CHARS.search(value):
        raise LibraryError(f"标签要求 1–{MAX_TAG_CHARS} 个字，且不含控制字符")
    return value


def clean_instructions(text: str) -> str:
    value = text.strip()
    if len(value) > MAX_INSTRUCTIONS_CHARS:
        raise LibraryError(f"课程提示词最多 {MAX_INSTRUCTIONS_CHARS} 字，当前 {len(value)} 字")
    return value


def _is_transient_open_error(exc: sqlite3.OperationalError) -> bool:
    """仅匹配强杀进程瞬间可能出现的 WAL/SHM 句柄滞后错误；绝不吞掉损坏或权限错误。"""
    msg = str(exc).lower()
    return any(marker in msg for marker in _TRANSIENT_OPEN_ERRORS)


def _open_library_conn(path: Path) -> sqlite3.Connection:
    backups = {v: str(path.with_name(f"{path.name}.bak-v{v}")) for v in range(1, SCHEMA_VERSION)}
    for attempt in range(len(_OPEN_RETRY_DELAYS) + 1):
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            # 从旧版本升级前先备份（lecture.db.bak-v1、bak-v2……），迁移出问题时可以恢复
            migrate(conn, backups)
        except sqlite3.OperationalError as exc:
            if conn is not None:
                conn.close()
            if attempt >= len(_OPEN_RETRY_DELAYS) or not _is_transient_open_error(exc):
                raise
            time.sleep(_OPEN_RETRY_DELAYS[attempt])
            continue
        except BaseException:
            if conn is not None:
                conn.close()
            raise
        with suppress(sqlite3.OperationalError):  # 设置一次后记在书库文件里；其他进程正占用时切换不了，下次再试
            conn.execute("PRAGMA journal_mode = WAL")
        return conn
    raise AssertionError("unreachable")


class Library:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.conn = _open_library_conn(path)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Library:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def immediate(self) -> Iterator[None]:
        """读-改-写同一行（如处理进度）时先拿写锁：两个进程交错时不会覆盖对方刚写的内容。
        不在事务中时用 BEGIN IMMEDIATE 包住读改写并提交；已在事务中（之前有未提交的写、已持有写锁）
        时不另开事务。注意 set_step / reset_steps 写完总会立即提交（与原来一致），不能放进需要
        整体回滚的外层事务。事务只包住几毫秒的读写，不能跨模型调用。"""
        if self.conn.in_transaction:
            yield
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.rollback()
            raise
        self.conn.commit()

    # ---------- 课程（书） ----------

    def add_course(self, name: str, settings: CourseSettings, asr: str | None = None, instructions: str = "") -> Course:
        with self.immediate():
            self._check_name(name)
            position = self.conn.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM course").fetchone()[0]
            try:
                cursor = self.conn.execute(
                    "INSERT INTO course (name, subject, teaching, interpreted_to, note_language, asr, instructions,"
                    " position, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (name, settings.subject, settings.teaching, settings.interpreted_to, settings.note_language, asr,
                     clean_instructions(instructions), position, _now()),
                )
            except sqlite3.IntegrityError:
                raise LibraryError(f"课程「{name}」已存在") from None
            # SQLite 会复用删除后空出的编号：旧版本遗留的费用记录不能算到新课程头上
            self.conn.execute("UPDATE llm_call SET course_id = NULL WHERE course_id = ?", (cursor.lastrowid,))
        self.conn.commit()
        return self.course(name)

    def _check_name(self, name: str, course_id: int = 0) -> None:
        """课名不能和别的课一样。导出目录按 safe_name(course.name) 命名（Windows 路径大小写不敏感），也不能碰撞。"""
        dir_name = safe_name(name)
        for existing in self.courses():
            if existing.id == course_id:
                continue
            if existing.name == name:
                raise LibraryError(f"课程「{name}」已存在")
            if safe_name(existing.name).casefold() == dir_name.casefold():
                raise LibraryError(
                    f"课程「{name}」的导出目录名（{dir_name}）与已有课程「{existing.name}」冲突，请换一个名称"
                )

    def rename_course(self, course_id: int, name: str) -> Course:
        """改课名；导出目录跟着课名走，要一起搬，见 pipeline.organize.rename_course。"""
        with self.immediate():
            self._check_name(name, course_id)
            self.conn.execute("UPDATE course SET name = ? WHERE id = ?", (name, course_id))
        self.conn.commit()
        return self.course_by_id(course_id)

    def course(self, name: str) -> Course:
        row = self.conn.execute("SELECT * FROM course WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise LibraryError(f"没有名为「{name}」的课程，可用 `lec course list` 查看")
        return _course(row)

    def course_by_id(self, course_id: int) -> Course:
        row = self.conn.execute("SELECT * FROM course WHERE id = ?", (course_id,)).fetchone()
        if row is None:
            raise LibraryError(f"没有编号为 {course_id} 的课程")
        return _course(row)

    def courses(self) -> list[Course]:
        return [_course(row) for row in self.conn.execute("SELECT * FROM course ORDER BY position, id")]

    def update_course(self, course_id: int, **fields: Any) -> Course:
        unknown = set(fields) - set(_UPDATE_COURSE_SQL)
        if unknown:
            raise LibraryError(f"不能直接修改这些字段：{', '.join(sorted(unknown))}")
        if "instructions" in fields:
            fields["instructions"] = clean_instructions(fields["instructions"])
        if fields.get("slides", "unset") not in SLIDES_CHOICES:
            raise LibraryError(f"课件选择只能是 {', '.join(SLIDES_CHOICES)}")
        if fields.get("exam_plan", "unset") not in EXAM_PLAN_LABELS:
            raise LibraryError(f"考试方案状态只能是 {', '.join(EXAM_PLAN_LABELS)}")
        if set(fields) & set(_SETTINGS_FIELDS):  # 语言等设置合在一起校验，并换算成规范写法
            current = self.course_by_id(course_id).settings.model_dump()
            try:
                settings = build_settings(**{**current, **{k: v for k, v in fields.items() if k in _SETTINGS_FIELDS}})
            except SettingsError as exc:
                raise LibraryError(f"课程设置不正确：{exc}") from None
            fields.update({k: getattr(settings, k) for k in _SETTINGS_FIELDS if k in fields or k == "interpreted_to"})
        for name, value in fields.items():
            self.conn.execute(_UPDATE_COURSE_SQL[name], (value, course_id))
        self.conn.commit()
        return self.course_by_id(course_id)

    def move_course(self, course_id: int, offset: int) -> None:
        """在书架上前移（offset < 0）或后移一格；已在两端时不动。"""
        order = [course.id for course in self.courses()]
        if course_id not in order:
            raise LibraryError(f"没有编号为 {course_id} 的课程")
        index = order.index(course_id)
        target = index + (1 if offset > 0 else -1)
        if not 0 <= target < len(order):
            return
        order[index], order[target] = order[target], order[index]
        positions = [(position, cid) for position, cid in enumerate(order, start=1)]
        self.conn.executemany("UPDATE course SET position = ? WHERE id = ?", positions)
        self.conn.commit()

    # ---------- 讲（章）与节 ----------

    def _insert_lecture(
        self,
        course: Course,
        seq: int,
        media: Sequence[Path],
        *,
        title: str = "",
        date: str = "",
        kind: str = "normal",
    ) -> int:
        """只写入一讲及其各节，不提交事务；单个添加和批量添加共用。"""
        if not media:
            raise LibraryError("一讲至少要有一个录音或录像文件")
        if kind not in LECTURE_KINDS:
            raise LibraryError(f"讲的类型只能是 {', '.join(LECTURE_KINDS)}")
        try:
            cursor = self.conn.execute(
                "INSERT INTO lecture (course_id, seq, title, date, kind, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (course.id, seq, title, date, kind, _now()),
            )
        except sqlite3.IntegrityError:
            raise LibraryError(f"课程「{course.name}」已有第 {seq} 讲") from None
        self.conn.executemany(
            "INSERT INTO lecture_part (lecture_id, part, media_path) VALUES (?, ?, ?)",
            [(cursor.lastrowid, i, str(path)) for i, path in enumerate(media, start=1)],
        )
        # SQLite 会复用删除后空出的编号：旧版本遗留的费用记录不能算到新讲的头上
        self.conn.execute("UPDATE llm_call SET lecture_id = NULL WHERE lecture_id = ?", (cursor.lastrowid,))
        return int(cursor.lastrowid)

    def add_lecture(
        self,
        course: Course,
        seq: int,
        media: Sequence[Path],
        *,
        title: str = "",
        date: str = "",
        kind: str = "normal",
    ) -> Lecture:
        """添加一讲；media 按顺序是第 1、2… 节。"""
        self._insert_lecture(course, seq, media, title=title, date=date, kind=kind)
        self.conn.commit()
        return self.lecture(course, seq)

    def add_lectures(
        self,
        course: Course,
        rows: Sequence[tuple[int, Sequence[Path], str, str, str]],
    ) -> list[Lecture]:
        """批量添加（seq, media, title, date, kind）：整批同一个事务，任何一行失败都全部回滚。"""
        ids: list[int] = []
        try:
            for seq, media, title, date, kind in rows:
                ids.append(self._insert_lecture(course, seq, media, title=title, date=date, kind=kind))
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return [self.lecture_by_id(lecture_id) for lecture_id in ids]

    def add_part(self, lecture_id: int, media_path: Path) -> Lecture:
        """给一讲追加一节；抽音频及其全部下游步骤需要重跑。"""
        lecture = self.lecture_by_id(lecture_id)
        self.conn.execute(
            "INSERT INTO lecture_part (lecture_id, part, media_path) VALUES (?, ?, ?)",
            (lecture_id, len(lecture.parts) + 1, str(media_path)),
        )
        self.conn.commit()
        self.reset_steps(lecture_id, ["media", *downstream_steps("media")])
        return self.lecture_by_id(lecture_id)

    def set_part_duration(self, lecture_id: int, part: int, duration_ms: int) -> None:
        self.conn.execute(
            "UPDATE lecture_part SET duration_ms = ? WHERE lecture_id = ? AND part = ?", (duration_ms, lecture_id, part)
        )
        self.conn.commit()

    def lecture(self, course: Course, seq: int) -> Lecture:
        row = self.conn.execute("SELECT * FROM lecture WHERE course_id = ? AND seq = ?", (course.id, seq)).fetchone()
        if row is None:
            raise LibraryError(f"课程「{course.name}」没有第 {seq} 讲，可用 `lec lecture list` 查看")
        return _lecture(row, self._parts(_PARTS_OF_LECTURE, row["id"]))

    def lecture_by_id(self, lecture_id: int) -> Lecture:
        row = self.conn.execute("SELECT * FROM lecture WHERE id = ?", (lecture_id,)).fetchone()
        if row is None:
            raise LibraryError(f"没有编号为 {lecture_id} 的讲")
        return _lecture(row, self._parts(_PARTS_OF_LECTURE, lecture_id))

    def lectures(self, course: Course | None = None) -> list[Lecture]:
        """按课程、讲次排序。"""
        if course is None:
            rows = self.conn.execute("SELECT * FROM lecture ORDER BY course_id, seq").fetchall()
            parts = self._parts(_ALL_PARTS)
        else:
            rows = self.conn.execute("SELECT * FROM lecture WHERE course_id = ? ORDER BY seq", (course.id,)).fetchall()
            parts = self._parts(_PARTS_OF_COURSE, course.id)
        return [_lecture(row, parts) for row in rows]

    def _parts(self, query: str, *params: Any) -> dict[int, list[LecturePart]]:
        grouped: dict[int, list[LecturePart]] = {}
        for row in self.conn.execute(query, params):
            grouped.setdefault(row["lecture_id"], []).append(
                LecturePart(row["part"], row["media_path"], row["duration_ms"])
            )
        return grouped

    def update_lecture(self, lecture_id: int, **fields: Any) -> None:
        unknown = set(fields) - set(_UPDATE_LECTURE_SQL)
        if unknown:
            raise LibraryError(f"不能直接修改这些字段：{', '.join(sorted(unknown))}")
        if "kind" in fields and fields["kind"] not in LECTURE_KINDS:
            raise LibraryError(f"讲的类型只能是 {', '.join(LECTURE_KINDS)}")
        for name, value in fields.items():
            self.conn.execute(_UPDATE_LECTURE_SQL[name], (value, lecture_id))
        self.conn.commit()

    def move_lecture(self, lecture_id: int, course: Course, seq: int) -> None:
        """把一讲移到另一门课（改正放错的课程）；同步清理原课程的跨课外键引用和旧课件页快照。"""
        if seq < 1:
            raise LibraryError("讲次必须是正整数")
        try:
            self.conn.execute("UPDATE lecture SET course_id = ?, seq = ? WHERE id = ?", (course.id, seq, lecture_id))
        except sqlite3.IntegrityError:
            raise LibraryError(f"课程「{course.name}」已有第 {seq} 讲") from None
        # 清理跨课程残留引用：原课程的考试方案来源讲、限定该讲的问答、笔记引用的原课程课件页快照
        self.conn.execute(
            "UPDATE exam_plan SET source_lecture_id = NULL WHERE source_lecture_id = ? AND course_id != ?",
            (lecture_id, course.id),
        )
        self.conn.execute(
            "UPDATE qa SET lecture_id = NULL WHERE lecture_id = ? AND course_id != ?",
            (lecture_id, course.id),
        )
        self.conn.execute("UPDATE lecture_note SET pages = '[]' WHERE lecture_id = ?", (lecture_id,))
        self.conn.commit()

    def delete_lecture(self, lecture_id: int) -> None:
        """删除一讲在书库里的全部内容（转写、笔记、信号、各节记录……，由外键级联删除）；原始音视频不动。
        课程记忆和导出文件由调用方处理（见 pipeline/organize.delete_lecture）。"""
        lecture = self.lecture_by_id(lecture_id)  # 不存在时报错
        # 费用记录留在课程账上，但不再指向这个编号（编号会被新讲复用）；讲级记录本来没有 course_id，补上
        self.conn.execute(
            "UPDATE llm_call SET course_id = COALESCE(course_id, ?), lecture_id = NULL WHERE lecture_id = ?",
            (lecture.course_id, lecture_id))
        self.conn.execute("DELETE FROM doc_page WHERE owner_type = 'lecture' AND owner_id = ?", (lecture_id,))
        self.conn.execute("DELETE FROM lecture WHERE id = ?", (lecture_id,))
        self.conn.commit()

    def delete_course(self, course_id: int) -> None:
        """删除一门课及其全部讲、课程记忆、资料、报告、任务和问答（外键级联）；文件由调用方清理。"""
        self.course_by_id(course_id)
        owners = [("lecture", lid) for (lid,) in self.conn.execute("SELECT id FROM lecture WHERE course_id = ?",
                                                                    (course_id,))]
        owners += [("material", mid) for (mid,) in self.conn.execute("SELECT id FROM material WHERE course_id = ?",
                                                                      (course_id,))]
        self.conn.executemany("DELETE FROM doc_page WHERE owner_type = ? AND owner_id = ?", owners)
        # 费用记录只留在总账里：课程和讲的编号会被复用，不能算到新课程头上
        self.conn.execute(
            "UPDATE llm_call SET course_id = NULL, lecture_id = NULL"
            " WHERE course_id = ? OR lecture_id IN (SELECT id FROM lecture WHERE course_id = ?)", (course_id, course_id))
        self.conn.execute("DELETE FROM course WHERE id = ?", (course_id,))
        self.conn.commit()

    def set_step(
        self, lecture_id: int, step: str, state: str, detail: str = "", *, reset: Iterable[str] = (),
        extra: dict[str, Any] | None = None,
    ) -> None:
        reset_list = list(reset)
        # 仅当 extract 之前的上游变更级联清空下游时，才为原状态为 done 的 integrate 保留快照最新标记
        preserve_snapshot = "extract" in reset_list and step not in ("extract", "validate")
        with self.immediate():  # 读-改-写整段拿写锁，两个进程同时改进度时不会丢写
            status = self.lecture_by_id(lecture_id).status
            # extra 记这一步的附加信息（例如整理笔记用的考试方案版本），不改变状态的读法
            status[step] = {"state": state, "at": _now(), "detail": detail, **(extra or {})}
            for downstream in reset_list:
                if downstream != step:
                    _clear_step(status, downstream, preserve_integrate_snapshot=preserve_snapshot)
            self._save_status(lecture_id, status)

    def set_step_extra(self, lecture_id: int, step: str, **values: Any) -> None:
        """给某一步的进度补记附加信息（不改状态和详情），例如旧笔记按哪一版考试方案整理。"""
        with self.immediate():
            status = self.lecture_by_id(lecture_id).status
            info = dict(status.get(step) or {})
            info.update(values)
            status[step] = info
            self._save_status(lecture_id, status)

    def keep_steps(self, lecture_id: int, steps: Iterable[str], *, absent: bool = False) -> None:
        """这一讲不重做了：把 steps 恢复成做好的，并记下是什么时候决定的（之前要求重做它的任务就不再算没做完）。
        absent：不是用户说的，是当时录音不在；接着做那个任务时要再试一次。"""
        with self.immediate():
            status = self.lecture_by_id(lecture_id).status
            for step in steps:
                # 用笔记的时间：听写还是写笔记时的那一份，不能显得比笔记新
                status[step] = {"state": "done", "at": self.notes_time(lecture_id) or _now(), "detail": "沿用原来的"}
            status["media"] = {**status.get("media", {}), "kept_at": _now(), "absent": absent}
            self._save_status(lecture_id, status)

    def reset_steps(self, lecture_id: int, steps: Iterable[str]) -> None:
        """清除这些步骤的进度，下次运行时重跑（依赖它们的步骤也会跟着重跑）。"""
        step_list = list(steps)
        # 与 set_step 一致：连同 extract 一起级联重置（如追加节）且未覆写笔记时，保留 done 整合日志的最新标记
        preserve_snapshot = "extract" in step_list
        with self.immediate():  # 读-改-写整段拿写锁，两个进程同时改进度时不会丢写
            status = self.lecture_by_id(lecture_id).status
            for step in step_list:
                _clear_step(status, step, preserve_integrate_snapshot=preserve_snapshot)
            self._save_status(lecture_id, status)

    def _save_status(self, lecture_id: int, status: dict[str, dict[str, Any]]) -> None:
        """写回进度并立即提交（与原来一致：调用方之前未提交的写也一并提交）。"""
        payload = json.dumps(status, ensure_ascii=False)
        self.conn.execute("UPDATE lecture SET status = ? WHERE id = ?", (payload, lecture_id))
        self.conn.commit()

    # ---------- 标签与复习进度 ----------

    def add_tag(self, lecture_id: int, tag: str) -> None:
        self.lecture_by_id(lecture_id)  # 不存在时报错
        value = clean_tag(tag)
        self.conn.execute("INSERT OR IGNORE INTO lecture_tag (lecture_id, tag) VALUES (?, ?)", (lecture_id, value))
        self.conn.commit()

    def remove_tag(self, lecture_id: int, tag: str) -> None:
        self.conn.execute("DELETE FROM lecture_tag WHERE lecture_id = ? AND tag = ?", (lecture_id, tag.strip()))
        self.conn.commit()

    def tags(self, lecture_id: int) -> list[str]:
        rows = self.conn.execute("SELECT tag FROM lecture_tag WHERE lecture_id = ? ORDER BY tag", (lecture_id,))
        return [row["tag"] for row in rows]

    def course_tags(self, course: Course) -> dict[int, list[str]]:
        """这门课各讲的标签：{讲的编号: [标签]}。"""
        rows = self.conn.execute(
            "SELECT t.lecture_id, t.tag FROM lecture_tag t JOIN lecture l ON l.id = t.lecture_id"
            " WHERE l.course_id = ? ORDER BY t.tag",
            (course.id,),
        )
        grouped: dict[int, list[str]] = {}
        for row in rows:
            grouped.setdefault(row["lecture_id"], []).append(row["tag"])
        return grouped

    def reviewed_names(self, course_id: int) -> set[str]:
        rows = self.conn.execute("SELECT name_norm FROM kp_review WHERE course_id = ?", (course_id,))
        return {row["name_norm"] for row in rows}

    def reviewed_times(self, course_id: int) -> dict[str, str]:
        """这门课各知识点上次标为已复习的时间：{归一化名称: reviewed_at}（本地时间，ISO 格式）。"""
        rows = self.conn.execute("SELECT name_norm, reviewed_at FROM kp_review WHERE course_id = ?", (course_id,))
        return {row["name_norm"]: row["reviewed_at"] for row in rows}

    def set_reviewed(self, course_id: int, name_norm: str, reviewed: bool) -> None:
        """按归一化的知识点名称记录复习进度，课程记忆重建后名称不变的进度仍然有效。"""
        if reviewed:
            self.conn.execute(
                "INSERT OR REPLACE INTO kp_review (course_id, name_norm, reviewed_at) VALUES (?, ?, ?)",
                (course_id, name_norm, _now()),
            )
        else:
            self.conn.execute("DELETE FROM kp_review WHERE course_id = ? AND name_norm = ?", (course_id, name_norm))
        self.conn.commit()

    def clear_reviewed(self, course_id: int, names_norm: Iterable[str]) -> None:
        """一次清除某个知识点（含其所有归一化别名）的已复习记录，避免重建改名后别名残留导致取消失败。"""
        names = [n for n in dict.fromkeys(names_norm) if n]
        if not names:
            return
        self.conn.executemany(
            "DELETE FROM kp_review WHERE course_id = ? AND name_norm = ?",
            [(course_id, name) for name in names],
        )
        self.conn.commit()

    # ---------- 内容 ----------

    def replace_segments(self, lecture_id: int, segments: Sequence[Segment]) -> None:
        self.conn.execute("DELETE FROM segment WHERE lecture_id = ?", (lecture_id,))
        self.conn.executemany(
            "INSERT INTO segment (lecture_id, idx, start_ms, end_ms, text, lang) VALUES (?, ?, ?, ?, ?, ?)",
            [(lecture_id, i, s.start_ms, s.end_ms, s.text, s.lang) for i, s in enumerate(segments, start=1)],
        )
        self.conn.commit()

    def segments(self, lecture_id: int) -> list[Segment]:
        rows = self.conn.execute(
            "SELECT start_ms, end_ms, text, lang FROM segment WHERE lecture_id = ? ORDER BY idx", (lecture_id,)
        )
        return [Segment(row["start_ms"], row["end_ms"], row["text"], row["lang"]) for row in rows]

    def replace_pages(self, owner_type: str, owner_id: int, digests: Iterable[PageDigest]) -> None:
        self.conn.execute("DELETE FROM doc_page WHERE owner_type = ? AND owner_id = ?", (owner_type, owner_id))
        self.conn.executemany(
            "INSERT INTO doc_page (owner_type, owner_id, page_no, title, content_md, terms) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (owner_type, owner_id, d.page_no, d.title, d.content_md, json.dumps(d.terms, ensure_ascii=False))
                for d in digests
            ],
        )
        self.conn.commit()

    def pages(self, owner_type: str, owner_id: int) -> list[PageDigest]:
        rows = self.conn.execute(
            "SELECT * FROM doc_page WHERE owner_type = ? AND owner_id = ? ORDER BY page_no", (owner_type, owner_id)
        )
        return [
            PageDigest(page_no=r["page_no"], title=r["title"], content_md=r["content_md"], terms=json.loads(r["terms"]))
            for r in rows
        ]

    def save_notes(
        self, lecture_id: int, notes: LectureNotes, model_profile: str, model: str,
        pages: Sequence[PageRef] = (),
    ) -> None:
        """pages：整理笔记时给模型看的课件页，笔记里的页码 P1、P2… 依次对应其中各页。"""
        self.conn.execute(
            "INSERT OR REPLACE INTO lecture_note (lecture_id, notes_json, model_profile, model, created_at, pages)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (lecture_id, notes.model_dump_json(), model_profile, model, _now(),
             json.dumps([[ref.material_id, ref.page_no] for ref in pages])),
        )
        # 新笔记已覆写：若此前残留了“旧整合日志最新”的快照标记，立即清除，避免崩溃窗口下错放旧日志
        row = self.conn.execute("SELECT status FROM lecture WHERE id = ?", (lecture_id,)).fetchone()
        if row is not None:
            status = json.loads(row["status"])
            if status.get("integrate", {}).get("log_current"):
                status.pop("integrate", None)
                self.conn.execute(
                    "UPDATE lecture SET status = ? WHERE id = ?",
                    (json.dumps(status, ensure_ascii=False), lecture_id),
                )
        self.conn.commit()

    def notes(self, lecture_id: int) -> LectureNotes | None:
        row = self.conn.execute("SELECT notes_json FROM lecture_note WHERE lecture_id = ?", (lecture_id,)).fetchone()
        return LectureNotes.model_validate_json(row["notes_json"]) if row else None

    def noted_lecture_count(self, course_id: int) -> int:
        """这门课已有笔记的讲数（只做 SQL 计数，不反序列化笔记正文）。"""
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM lecture_note n JOIN lecture l ON l.id = n.lecture_id WHERE l.course_id = ?",
            (course_id,),
        ).fetchone()
        return int(row["n"]) if row else 0

    def noted_lecture_ids(self, course_id: int) -> set[int]:
        """这门课已有笔记的讲的编号（只做 SQL 查询）。"""
        rows = self.conn.execute(
            "SELECT n.lecture_id FROM lecture_note n JOIN lecture l ON l.id = n.lecture_id WHERE l.course_id = ?",
            (course_id,),
        )
        return {int(row["lecture_id"]) for row in rows}

    def note_pages(self, lecture_id: int) -> list[PageRef]:
        """笔记里的页码 P1、P2… 对应的课件页（整理笔记时的快照，之后重新匹配课件也不会错位）。"""
        row = self.conn.execute("SELECT pages FROM lecture_note WHERE lecture_id = ?", (lecture_id,)).fetchone()
        return [PageRef(material_id, page_no) for material_id, page_no in json.loads(row["pages"])] if row else []

    def notes_time(self, lecture_id: int) -> str:
        """笔记的生成时间，没有笔记时为空串；与各步骤进度里的 at 都由 _now() 写入，可以直接按字符串比较先后。"""
        row = self.conn.execute("SELECT created_at FROM lecture_note WHERE lecture_id = ?", (lecture_id,)).fetchone()
        return row["created_at"] if row else ""

    def notes_model(self, lecture_id: int) -> tuple[str, str] | None:
        row = self.conn.execute(
            "SELECT model_profile, model FROM lecture_note WHERE lecture_id = ?", (lecture_id,)
        ).fetchone()
        return (row["model_profile"], row["model"]) if row else None

    def replace_signals(self, lecture_id: int, checked: Sequence[CheckedSignal]) -> None:
        self.conn.execute("DELETE FROM signal WHERE lecture_id = ?", (lecture_id,))
        self.conn.executemany(
            "INSERT INTO signal (lecture_id, type, knowledge_point, strength, quote, meaning, segment_ids, slide_pages,"
            " valid, match_method) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    lecture_id, c.signal.type, c.signal.knowledge_point, c.signal.strength, c.signal.quote,
                    c.signal.meaning, json.dumps(c.segment_ids), json.dumps(c.signal.slide_pages), int(c.valid),
                    c.method,
                )
                for c in checked
            ],
        )
        self.conn.commit()

    def signals(self, lecture_id: int) -> list[CheckedSignal]:
        rows = self.conn.execute("SELECT * FROM signal WHERE lecture_id = ? ORDER BY id", (lecture_id,))
        return [_checked_signal(row) for row in rows]

    def signal_ids(self, lecture_id: int) -> list[int]:
        """各条信号在表里的编号，顺序与 signals() 一致。"""
        rows = self.conn.execute("SELECT id FROM signal WHERE lecture_id = ? ORDER BY id", (lecture_id,))
        return [row["id"] for row in rows]

    # ---------- 模型调用记录 ----------

    def log_call(
        self, lecture_id: int | None, step: str, profile: ModelProfile, usage: Usage, course_id: int | None = None
    ) -> None:
        """记录一次模型调用的用量，费用按模型档案里的单价估算；按课程的调用（如总复习）记 course_id。"""
        self.conn.execute(
            "INSERT INTO llm_call (lecture_id, course_id, step, model_profile, model, input_tokens, output_tokens,"
            " cache_read_tokens, cost_usd, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (lecture_id, course_id, step, profile.name, profile.model, usage.input_tokens, usage.output_tokens,
             usage.cache_read_tokens, profile.estimate_cost(usage), _now()),
        )
        self.conn.commit()

    def cost_summary(self, course: Course | None = None) -> list[dict[str, Any]]:
        """按步骤和模型汇总用量与估算费用。"""
        query = (
            "SELECT step, model, COUNT(*) AS calls, SUM(input_tokens) AS input_tokens,"
            " SUM(output_tokens) AS output_tokens, SUM(cost_usd) AS cost_usd FROM llm_call"
        )
        params: tuple[Any, ...] = ()
        if course is not None:
            query += " WHERE lecture_id IN (SELECT id FROM lecture WHERE course_id = ?) OR course_id = ?"
            params = (course.id, course.id)
        query += " GROUP BY step, model ORDER BY step, model"
        return [dict(row) for row in self.conn.execute(query, params)]


def _course(row: sqlite3.Row) -> Course:
    settings = CourseSettings(subject=row["subject"], teaching=row["teaching"],
                              interpreted_to=row["interpreted_to"], note_language=row["note_language"])
    return Course(
        id=row["id"], name=row["name"], settings=settings, asr=row["asr"],
        instructions=row["instructions"], position=row["position"], slides=row["slides"],
        exam_plan=row["exam_plan"],
    )


def _lecture(row: sqlite3.Row, parts: dict[int, list[LecturePart]]) -> Lecture:
    return Lecture(
        id=row["id"],
        course_id=row["course_id"],
        seq=row["seq"],
        title=row["title"],
        date=row["date"],
        kind=row["kind"],
        duration_ms=row["duration_ms"],
        created_at=row["created_at"],
        parts=tuple(parts.get(row["id"], ())),
        status=json.loads(row["status"]),
    )


def _checked_signal(row: sqlite3.Row) -> CheckedSignal:
    signal = Signal(
        type=row["type"],
        knowledge_point=row["knowledge_point"],
        strength=row["strength"],
        quote=row["quote"],
        meaning=row["meaning"],
        segment_ids=json.loads(row["segment_ids"]),
        slide_pages=json.loads(row["slide_pages"]),
    )
    return CheckedSignal(signal, bool(row["valid"]), row["match_method"], json.loads(row["segment_ids"]))
