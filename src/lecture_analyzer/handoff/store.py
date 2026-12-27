"""交接记录与入库成品的存取（表 handoff、handoff_result，schema v7）。

一次「交给它」是一条交接记录；代理每入库一次，就在这条记录下新增一个版本，旧版本保留。
只新增这两类记录，不改动笔记、知识点和总复习。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..library import Course, Library, LibraryError

WAITING, IMPORTED, ABANDONED = "waiting", "imported", "abandoned"
COURSE_GONE = "这门课已经删除，成品没有入库"
STATE_LABELS = {WAITING: "等待结果", IMPORTED: "已入库", ABANDONED: "已放弃"}


@dataclass(frozen=True)
class Handoff:
    id: int
    course_id: int
    runner: str  # native：直接打开 harness 窗口；codexhost：经 CodexHost 派会话
    harness: str
    params: dict[str, Any]
    state: str
    package_dir: str
    session: dict[str, Any]  # 续接会话要用的信息（会话编号、CodexHost 链接）
    created_at: str
    updated_at: str

    @property
    def state_label(self) -> str:
        return STATE_LABELS.get(self.state, self.state)


@dataclass(frozen=True)
class HandoffResult:
    id: int
    handoff_id: int
    course_id: int
    version: int
    title: str
    content_md: str
    check: dict[str, Any]
    forced: bool  # 核对没通过，用户明确要求仍然入库
    created_at: str
    runner: str  # 入库时是谁整理的；之后换工具接着做，旧版本的来源不变
    harness: str
    model: str


class HandoffStore:
    def __init__(self, library: Library) -> None:
        self.library = library
        self.conn = library.conn

    # ---------- 交接记录 ----------

    def add(self, course: Course, runner: str, harness: str, params: dict[str, Any]) -> Handoff:
        now = _now()
        with self.library.immediate():
            cursor = self.conn.execute(
                "INSERT INTO handoff (course_id, runner, harness, params, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (course.id, runner, harness, _dump(params), now, now),
            )
        return self.get(int(cursor.lastrowid))

    def get(self, handoff_id: int) -> Handoff:
        row = self.conn.execute("SELECT * FROM handoff WHERE id = ?", (handoff_id,)).fetchone()
        if row is None:
            raise LibraryError(f"没有编号为 {handoff_id} 的交接记录")
        return _handoff(row)

    def exists(self, handoff_id: int) -> bool:
        return self.conn.execute("SELECT 1 FROM handoff WHERE id = ?", (handoff_id,)).fetchone() is not None

    def list(self, course: Course) -> list[Handoff]:
        rows = self.conn.execute("SELECT * FROM handoff WHERE course_id = ? ORDER BY id DESC", (course.id,))
        return [_handoff(row) for row in rows]

    def waiting(self, course: Course) -> list[Handoff]:
        return [item for item in self.list(course) if item.state == WAITING]

    def set_package(self, handoff_id: int, package_dir: str) -> None:
        self._update("UPDATE handoff SET package_dir = ?, updated_at = ? WHERE id = ?", package_dir, handoff_id)

    def set_target(self, handoff_id: int, runner: str, harness: str, params: dict[str, Any]) -> None:
        """换另一个工具接着做：同一条记录、同一个交接包，会话从头记。"""
        with self.library.immediate():
            self.conn.execute("UPDATE handoff SET runner = ?, harness = ?, params = ?, session = '{}', state = ?,"
                              " updated_at = ? WHERE id = ?",
                              (runner, harness, _dump(params), WAITING, _now(), handoff_id))

    def set_session(self, handoff_id: int, session: dict[str, Any]) -> None:
        self._update("UPDATE handoff SET session = ?, updated_at = ? WHERE id = ?", _dump(session), handoff_id)

    def set_state(self, handoff_id: int, state: str) -> None:
        self._update("UPDATE handoff SET state = ?, updated_at = ? WHERE id = ?", state, handoff_id)

    def remove(self, handoff_id: int) -> None:
        """删除一条交接记录（连同它的成品）；只用于还没拉起成功就失败的记录。"""
        with self.library.immediate():
            self.conn.execute("DELETE FROM handoff WHERE id = ?", (handoff_id,))

    def _update(self, sql: str, value: str, handoff_id: int) -> None:
        with self.library.immediate():
            self.conn.execute(sql, (value, _now(), handoff_id))

    # ---------- 成品 ----------

    def add_result(self, handoff: Handoff, title: str, content_md: str, check: dict[str, Any],
                   forced: bool) -> HandoffResult:
        """新增一个版本，并把交接记录标为已入库（之后还可以接着改、再入库）。

        核对要几分钟，这期间用户可能放弃了交接或删了课，所以写入前在同一个事务里再看一次。
        """
        with self.library.immediate():
            row = self.conn.execute("SELECT state FROM handoff WHERE id = ?", (handoff.id,)).fetchone()
            if row is None:
                raise LibraryError(COURSE_GONE)
            if row["state"] == ABANDONED:
                raise LibraryError("核对的时候，这次整理已在课程书架里放弃，没有入库；需要的话再让 AI 整理一份")
            cursor = self.conn.execute(
                "INSERT INTO handoff_result (handoff_id, course_id, version, title, content_md, check_json, forced,"
                " runner, harness, model, created_at)"
                " SELECT ?, ?, COALESCE(MAX(version), 0) + 1, ?, ?, ?, ?, ?, ?, ?, ?"
                " FROM handoff_result WHERE handoff_id = ?",
                (handoff.id, handoff.course_id, title, content_md, _dump(check), int(forced), handoff.runner,
                 handoff.harness, str(handoff.params.get("model") or ""), _now(), handoff.id),
            )
            self.conn.execute("UPDATE handoff SET state = ?, updated_at = ? WHERE id = ?",
                              (IMPORTED, _now(), handoff.id))
        return self.result(int(cursor.lastrowid))

    def result(self, result_id: int) -> HandoffResult:
        row = self.conn.execute("SELECT * FROM handoff_result WHERE id = ?", (result_id,)).fetchone()
        if row is None:
            raise LibraryError(f"没有编号为 {result_id} 的 AI 整理成品")
        return _result(row)

    def results(self, course: Course) -> list[HandoffResult]:
        rows = self.conn.execute("SELECT * FROM handoff_result WHERE course_id = ? ORDER BY id DESC", (course.id,))
        return [_result(row) for row in rows]

    def remove_result(self, result_id: int) -> None:
        with self.library.immediate():
            self.conn.execute("DELETE FROM handoff_result WHERE id = ?", (result_id,))


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _dump(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False)


def _load(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _handoff(row: Any) -> Handoff:
    return Handoff(
        id=row["id"], course_id=row["course_id"], runner=row["runner"], harness=row["harness"],
        params=_load(row["params"]), state=row["state"], package_dir=row["package_dir"],
        session=_load(row["session"]), created_at=row["created_at"], updated_at=row["updated_at"],
    )


def _result(row: Any) -> HandoffResult:
    return HandoffResult(
        id=row["id"], handoff_id=row["handoff_id"], course_id=row["course_id"], version=row["version"],
        title=row["title"], content_md=row["content_md"], check=_load(row["check_json"]), forced=bool(row["forced"]),
        created_at=row["created_at"], runner=row["runner"], harness=row["harness"], model=row["model"],
    )
