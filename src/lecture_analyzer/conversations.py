"""问答记录的存取：一门课里可以有多段对话，每段对话按顺序一问一答；回答连同证据存成 JSON。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .library import Course, Library, LibraryError

FORGOTTEN = "forgotten"  # 记在某一轮的结果里：之后提问不再带上到这一轮为止的问答


@dataclass(frozen=True)
class QATurn:
    id: int
    course_id: int
    lecture_id: int | None  # 限定某一讲时的讲；问整门课时为空
    thread: int  # 第几段对话
    question: str
    result: dict[str, Any]  # 回答、引用的证据、范围说明等（见 pipeline/qa.py）
    models: list[str]
    created_at: str


@dataclass(frozen=True)
class ThreadSummary:
    thread: int
    first_question: str
    turns: int
    updated_at: str
    attachment: str = ""  # 首轮第一个附件的文件名：问题本身没有信息量时用来区分不同作业

    @property
    def title(self) -> str:
        """侧栏标题：带附件的作业提问常常是同一句泛指令，前面带上文件名才不会几段对话撞名。"""
        if not self.attachment:
            return self.first_question
        return f"{self.attachment} · {self.first_question}" if self.first_question else self.attachment


# 附件作业的提问常是同一句指令：不填问题时补的默认文案（与 pipeline.qa 的 DEFAULT_ATTACHMENT_QUESTION
# 同一句，那边会 import 本模块，这里不反向引用），或「回答这些问题…」「严格用老师讲的知识回答以下问题」
# 这类泛指令。这样的首轮在侧栏里看不出是哪份作业，标题前面要补上第一个附件的文件名。
_GENERIC_ATTACHMENT_QUESTIONS = (
    "请依据课程内容回答附件中的问题",
    "回答这些", "回答以下", "回答附件", "回答本题", "回答这张", "根据附件", "依据附件", "按附件",
    "严格用老师讲的知识",
)


def first_attachment_name(question: str, result: dict[str, Any]) -> str:
    """首轮带附件、且问题是默认文案或泛指令时，返回第一个附件的文件名（否则空串）。"""
    attachments = result.get("attachments") or []
    if not attachments:
        return ""
    text = (question or "").strip()
    if text and not any(hint in text for hint in _GENERIC_ATTACHMENT_QUESTIONS):
        return ""
    return str(attachments[0].get("name") or "").strip()


class QAStore:
    def __init__(self, library: Library) -> None:
        self.conn = library.conn

    def add(self, course: Course, lecture_id: int | None, thread: int, question: str, result: dict[str, Any],
            models: list[str]) -> int:
        cursor = self.conn.execute(
            "INSERT INTO qa (course_id, lecture_id, thread, question, result_json, models, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (course.id, lecture_id, thread, question, json.dumps(result, ensure_ascii=False),
             json.dumps(models, ensure_ascii=False), datetime.now().isoformat(timespec="seconds")),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def get(self, turn_id: int) -> QATurn:
        row = self.conn.execute("SELECT * FROM qa WHERE id = ?", (turn_id,)).fetchone()
        if row is None:
            raise LibraryError(f"没有编号为 {turn_id} 的问答")
        return _turn(row)

    def thread(self, course: Course, thread: int) -> list[QATurn]:
        rows = self.conn.execute("SELECT * FROM qa WHERE course_id = ? AND thread = ? ORDER BY id", (course.id, thread))
        return [_turn(row) for row in rows]

    def threads(self, course: Course) -> list[ThreadSummary]:
        """这门课的各段对话，最近更新的在前。"""
        rows = self.conn.execute(
            "SELECT thread, COUNT(*) AS turns, MAX(created_at) AS updated,"
            " (SELECT question FROM qa q2 WHERE q2.course_id = qa.course_id AND q2.thread = qa.thread ORDER BY id"
            " LIMIT 1) AS first,"
            " (SELECT result_json FROM qa q3 WHERE q3.course_id = qa.course_id AND q3.thread = qa.thread"
            " ORDER BY id LIMIT 1) AS first_result"
            " FROM qa WHERE course_id = ? GROUP BY thread ORDER BY updated DESC, thread DESC",
            (course.id,),
        )
        return [ThreadSummary(row["thread"], row["first"], row["turns"], row["updated"],
                              first_attachment_name(row["first"], json.loads(row["first_result"])))
                for row in rows]

    def next_thread(self, course: Course) -> int:
        row = self.conn.execute("SELECT COALESCE(MAX(thread), 0) + 1 FROM qa WHERE course_id = ?", (course.id,))
        return int(row.fetchone()[0])

    def forget_before(self, course: Course, thread: int) -> None:
        """「让它忘掉前面的对话」：在最后一轮上记一笔，之后提问不再带上到这一轮为止的问答；问答本身都留着。"""
        row = self.conn.execute(
            "SELECT id, result_json FROM qa WHERE course_id = ? AND thread = ? ORDER BY id DESC LIMIT 1",
            (course.id, thread)).fetchone()
        if row is None:
            return
        result = {**json.loads(row["result_json"]), FORGOTTEN: True}
        self.conn.execute("UPDATE qa SET result_json = ? WHERE id = ?",
                          (json.dumps(result, ensure_ascii=False), row["id"]))
        self.conn.commit()

    def delete_thread(self, course: Course, thread: int) -> None:
        self.conn.execute("DELETE FROM qa WHERE course_id = ? AND thread = ?", (course.id, thread))
        self.conn.commit()


def remembered(turns: Sequence[QATurn]) -> list[QATurn]:
    """还记得的那几轮：最后一次「让它忘掉前面的对话」之后的。"""
    start = next((i + 1 for i in range(len(turns) - 1, -1, -1) if turns[i].result.get(FORGOTTEN)), 0)
    return list(turns[start:])


def _turn(row: Any) -> QATurn:
    return QATurn(
        id=row["id"], course_id=row["course_id"], lecture_id=row["lecture_id"], thread=row["thread"],
        question=row["question"], result=json.loads(row["result_json"]), models=json.loads(row["models"]),
        created_at=row["created_at"],
    )
