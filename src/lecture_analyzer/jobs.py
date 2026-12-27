"""后台任务表：在书架里处理讲、导入和识别资料、重建课程记忆、下载本地模型、生成考前报告和总复习、问答。

- 任务记在 job 表里（类型、参数、状态、进度说明、结果、错误），网页轮询 /api/jobs/{编号} 显示进度；
- 每个任务在独立的子进程里执行（执行器见 job_runner.py，各类任务的处理见 job_handlers.py）；
- 两条队列：重任务（转写占显卡、大量调用模型）一个个排队执行；轻任务（报告、总复习、问答）另开一条，
  不会被正在跑的转写挡住；
- 状态按"排队中 → 进行中 → 完成 / 失败 / 已取消"单向变化：取消之后子进程再写回的进度和结果都不生效；
- 暂停：排队中或进行中 → 已暂停（进行中的子进程被结束，之后写回的进度和结果同样不生效）；
  继续：已暂停 → 排队中，按原来的编号排队，已完成的步骤、已识别的页不重做；
- 重试：失败或已取消的任务按同样的参数重新提交一个新任务（旧任务留在列表里，看得出失败原因）；
- 从某一步起重做的任务，继续和重试时参数里多一项 since（最早提出重做的时间）：在它之后重做好的步骤不再做一遍。
  用户重新点「重做」是新任务，没有这一项，全部重做；
- 清理：删除失败和已取消的任务记录（只是任务记录：已处理好的内容、已完成的步骤都不在任务表里，不受影响）；
- 书架关闭（或上次意外退出）时没做完的任务标为已暂停，打开后点「继续」接着做；已暂停的任务保持暂停。
- 任务没结束时照样可以删除、移动其他讲，追加节，删除其他资料：只有正在处理或点名用到那一讲、那份资料的任务才挡住
  （此刻正在处理的由锁判断，见 locks.py）；删除整门课仍要等这门课的任务都结束。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .library import Course, Lecture, Library, LibraryError


@dataclass(frozen=True)
class JobKind:
    label: str
    lane: str  # heavy：占显卡或大量调用模型，排队一个个执行；light：报告、问答，另开一条队列


JOB_KINDS: dict[str, JobKind] = {
    "run": JobKind("整理录音", "heavy"),
    "rebuild": JobKind("重新给考点分章", "heavy"),
    "exam_plan": JobKind("找考试说明", "heavy"),  # 与处理讲排在同一队列：要读处理讲刚写好的转写
    "import_material": JobKind("导入资料", "heavy"),
    "process_material": JobKind("识别资料", "heavy"),
    "download_models": JobKind("下载录音转文字的模型", "heavy"),
    "report": JobKind("写考前报告", "light"),
    "review": JobKind("写讲义", "light"),
    "qa": JobKind("问问题", "light"),
    "handoff_import": JobKind("把 AI 整理好的资料存进书架", "light"),
}
LANES = ("heavy", "light")
ACTIVE_STATES = ("queued", "running")
FINISHED_STATES = ("done", "failed", "cancelled")
RETRYABLE_STATES = ("failed", "cancelled")
STATE_LABELS = {"queued": "排着队", "running": "正在做", "paused": "停下了", "done": "做完了", "failed": "没做成",
                "cancelled": "不做了"}
INTERRUPTED = "软件关掉时还没做完，先停下了：点「继续」接着做，做好的部分都留着"
MAX_PROGRESS_CHARS = 500


@dataclass(frozen=True)
class Job:
    id: int
    course_id: int | None  # 下载本地模型这类与课程无关的任务为空
    kind: str
    params: dict[str, Any]
    state: str
    progress: str
    result: dict[str, Any]
    error: str
    created_at: str
    updated_at: str

    @property
    def label(self) -> str:
        info = JOB_KINDS.get(self.kind)
        return info.label if info else self.kind

    @property
    def finished(self) -> bool:
        """完成、失败或已取消（已暂停的任务还没结束，可以继续）。"""
        return self.state in FINISHED_STATES

    @property
    def paused(self) -> bool:
        return self.state == "paused"

    @property
    def retryable(self) -> bool:
        return self.state in RETRYABLE_STATES

    @property
    def since(self) -> str:
        """重做是什么时候提出的：接着做的任务沿用最早那一次的时间。"""
        return str(self.params.get("since") or self.created_at)

    @property
    def continued_params(self) -> dict[str, Any]:
        """接着做这个任务用的参数；没有要求重做的，本来就只做没做完的步骤，原样返回。"""
        return {**self.params, "since": self.since} if self.kind == "run" and self.params.get("force") else self.params


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _params_json(params: dict[str, Any]) -> str:
    return json.dumps(params, ensure_ascii=False, sort_keys=True)  # 排好序，相同参数的任务可以直接比较


class JobStore:
    def __init__(self, library: Library) -> None:
        self.conn = library.conn

    def add(self, course: Course | None, kind: str, params: dict[str, Any]) -> Job:
        if kind not in JOB_KINDS:
            raise LibraryError(f"未知的任务类型：{kind}")
        now = _now()
        cursor = self.conn.execute(
            "INSERT INTO job (course_id, kind, params, state, created_at, updated_at) VALUES (?, ?, ?, 'queued', ?, ?)",
            (course.id if course else None, kind, _params_json(params), now, now),
        )
        self.conn.commit()
        return self.get(int(cursor.lastrowid))

    def get(self, job_id: int) -> Job:
        row = self.conn.execute("SELECT * FROM job WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise LibraryError(f"没有编号为 {job_id} 的任务")
        return _job(row)

    # ---------- 状态变化（只在当前状态符合时生效） ----------

    def start(self, job_id: int) -> bool:
        """排队中 → 进行中；任务已被取消时返回 False。"""
        return self._change("UPDATE job SET state = 'running', progress = '开始…', updated_at = ?"
                            " WHERE id = ? AND state = 'queued'", (_now(), job_id))

    def report(self, job_id: int, message: str) -> None:
        self._change("UPDATE job SET progress = ?, updated_at = ? WHERE id = ? AND state = 'running'",
                     (message[:MAX_PROGRESS_CHARS], _now(), job_id))

    def finish(self, job_id: int, result: dict[str, Any]) -> bool:
        return self._change("UPDATE job SET state = 'done', progress = '完成', result = ?, updated_at = ?"
                            " WHERE id = ? AND state = 'running'",
                            (json.dumps(result, ensure_ascii=False), _now(), job_id))

    def fail(self, job_id: int, error: str) -> bool:
        return self._change("UPDATE job SET state = 'failed', error = ?, updated_at = ?"
                            " WHERE id = ? AND state IN ('queued', 'running')", (error, _now(), job_id))

    def cancel(self, job_id: int) -> bool:
        """排队中、进行中或已暂停 → 已取消（进度说明保留，看得出停在哪里）；已经结束的任务返回 False。"""
        return self._change("UPDATE job SET state = 'cancelled', updated_at = ?"
                            " WHERE id = ? AND state IN ('queued', 'running', 'paused')", (_now(), job_id))

    def pause(self, job_id: int) -> bool:
        """排队中或进行中 → 已暂停（进度说明保留）；其他状态返回 False。"""
        return self._change("UPDATE job SET state = 'paused', updated_at = ?"
                            " WHERE id = ? AND state IN ('queued', 'running')", (_now(), job_id))

    def resume(self, job_id: int) -> bool:
        """已暂停 → 排队中，已经重做好的步骤不再做一遍；不是暂停状态时返回 False。"""
        params = _params_json(self.get(job_id).continued_params)
        return self._change("UPDATE job SET state = 'queued', params = ?, updated_at = ? WHERE id = ? AND state = 'paused'",
                            (params, _now(), job_id))

    def pause_interrupted(self) -> int:
        """书架关闭（或上次意外退出）时没做完的任务：排队中、进行中 → 已暂停，进度说明写明原因，返回几个。

        不标为失败：打开书架后点「全部继续」按原来的编号接着做，不必重新提交、也不留下一串失败的记录；
        也不自动继续：关掉书架可能就是想让显卡或模型额度停下来。"""
        cursor = self.conn.execute(
            "UPDATE job SET state = 'paused', progress = ?, updated_at = ? WHERE state IN ('queued', 'running')",
            (INTERRUPTED, _now()),
        )
        self.conn.commit()
        return cursor.rowcount

    def _change(self, sql: str, values: tuple[Any, ...]) -> bool:
        cursor = self.conn.execute(sql, values)
        self.conn.commit()
        return cursor.rowcount == 1

    # ---------- 查询 ----------

    def recent(self, course: Course, limit: int = 5) -> list[Job]:
        rows = self.conn.execute("SELECT * FROM job WHERE course_id = ? ORDER BY id DESC LIMIT ?", (course.id, limit))
        return [_job(row) for row in rows]

    def of_kind(self, course: Course, kind: str) -> list[Job]:
        """这门课某一类型的全部任务，按提交顺序。"""
        rows = self.conn.execute("SELECT * FROM job WHERE course_id = ? AND kind = ? ORDER BY id", (course.id, kind))
        return [_job(row) for row in rows]

    def latest(self, limit: int | None = None) -> list[Job]:
        """任务，最新的在前：不给 limit 时为全部（任务页），给了只取最新的几个。"""
        rows = self.conn.execute("SELECT * FROM job ORDER BY id DESC LIMIT ?", (-1 if limit is None else limit,))
        return [_job(row) for row in rows]  # SQLite 的 LIMIT -1 表示不限

    def active(self, course: Course | None, kind: str, params: dict[str, Any]) -> Job | None:
        """同一门课、同一类型、同样参数、还没结束的任务（避免重复提交）。"""
        row = self.conn.execute(
            "SELECT * FROM job WHERE course_id IS ? AND kind = ? AND params = ? AND state IN ('queued', 'running')"
            " ORDER BY id LIMIT 1",
            (course.id if course else None, kind, _params_json(params)),
        ).fetchone()
        return _job(row) if row else None

    def paused_jobs(self) -> list[Job]:
        rows = self.conn.execute("SELECT * FROM job WHERE state = 'paused' ORDER BY id")
        return [_job(row) for row in rows]

    def last_of_kind(self, course: Course, kind: str) -> Job | None:
        """这门课这一类任务里最近提交的一个。"""
        row = self.conn.execute("SELECT * FROM job WHERE course_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
                                (course.id, kind)).fetchone()
        return _job(row) if row else None

    def retry_candidates(self) -> list[Job]:
        """「全部重试」要重新提交的任务：同一门课、同一类型、同样参数的任务只看最新的一个，它失败或被取消时才算
        （后来已经重新提交并完成、或者还在排队/进行中/暂停的，不再重复提交）。接着做的和原来那个算同样的。按提交顺序。"""
        rows = self.conn.execute(
            "SELECT * FROM job WHERE id IN"
            " (SELECT MAX(id) FROM job GROUP BY course_id, kind, json_remove(params, '$.since'))"
            " AND state IN ('failed', 'cancelled') ORDER BY id")
        return [_job(row) for row in rows]

    def failed_jobs(self) -> list[Job]:
        """失败或已取消的任务（「清理失败」要删除的），按提交顺序。"""
        rows = self.conn.execute("SELECT * FROM job WHERE state IN ('failed', 'cancelled') ORDER BY id")
        return [_job(row) for row in rows]

    def remove(self, job_ids: Sequence[int]) -> int:
        """删除这些任务里失败或已取消的记录（其他状态的不删），返回删除了几个。"""
        cursor = self.conn.executemany("DELETE FROM job WHERE id = ? AND state IN ('failed', 'cancelled')",
                                       [(job_id,) for job_id in job_ids])
        self.conn.commit()
        return max(cursor.rowcount, 0)

    def active_jobs(self, course: Course | None = None) -> list[Job]:
        """还没结束的任务（不给课程时为全部）。"""
        if course is None:
            rows = self.conn.execute("SELECT * FROM job WHERE state IN ('queued', 'running') ORDER BY id")
        else:
            rows = self.conn.execute(
                "SELECT * FROM job WHERE course_id = ? AND state IN ('queued', 'running') ORDER BY id", (course.id,))
        return [_job(row) for row in rows]

    def next_queued(self, lane: str) -> Job | None:
        """这条队列里最早提交、还在排队的任务。"""
        rows = self.conn.execute("SELECT * FROM job WHERE state = 'queued' ORDER BY id")
        return next((_job(row) for row in rows if row["kind"] in JOB_KINDS and JOB_KINDS[row["kind"]].lane == lane),
                    None)


def unfinished_jobs(library: Library, course: Course) -> list[Job]:
    """这门课还没结束的任务：排队中、进行中和已暂停的（暂停的任务继续后也会读写这门课的数据），按编号。"""
    store = JobStore(library)
    jobs = store.active_jobs(course) + [job for job in store.paused_jobs() if job.course_id == course.id]
    return sorted(jobs, key=lambda job: job.id)


def organizing(library: Library, course: Course) -> bool:
    """这门课是不是正在整理录音（排着队的、停下的不算）。"""
    return any(job.kind == "run" and job.state == "running" for job in JobStore(library).active_jobs(course))


def ensure_idle(library: Library, course: Course, action: str) -> None:
    """删除整门课之前：这门课不能有还没结束的任务（任务进程正在读写这些数据）。"""
    jobs = unfinished_jobs(library, course)
    if jobs:
        names = job_names(jobs)
        raise LibraryError(f"「{course.name}」还有事没做完（{names}），等它们做完或者不做了，再{action}"
                           "（关掉软件时没做完的会停下，在「处理记录」里点「接着做」或「不做了」）")


# ---------- 删除或移动一讲、删除资料时：只看真正用到它的任务 ----------
# 处理讲、处理资料的任务不算：它们跳过已删除的讲和资料，此刻正在处理的那一讲、那份资料由锁挡住（locks.py）。

READING_KINDS = ("report", "review", "qa")  # 进行中时正在读这门课的笔记、资料和课程记忆


def lecture_blockers(library: Library, lecture: Lecture) -> list[Job]:
    """删除或移动一讲之前，会因此出错的、还没结束的任务：点名用到这一讲的（考试方案的来源讲、限定这一讲的问答、
    选了这一讲的考前报告、导入后固定到这一讲的课件），以及这门课正在进行的考前报告、总复习和问答。"""
    course = library.course_by_id(lecture.course_id)
    return [job for job in unfinished_jobs(library, course) if _reading(job) or _names_lecture(job, lecture)]


def reading_jobs(library: Library, course: Course) -> list[Job]:
    """这门课正在进行的考前报告、总复习和问答（例如把一讲移进这门课之前要等它们）。"""
    return [job for job in JobStore(library).active_jobs(course) if _reading(job)]


def review_blockers(library: Library, course: Course) -> list[Job]:
    """删除总复习之前，正在或即将写总复习的任务：排队中/进行中的总复习，以及正在进行的考前报告。"""
    return [
        job for job in JobStore(library).active_jobs(course)
        if job.kind == "review" or (job.kind == "report" and job.state == "running")
    ]


def material_blockers(library: Library, course: Course, material_id: int) -> list[Job]:
    """删除一份资料之前，会因此出错的、还没结束的任务：选了这份资料的考前报告，以及这门课正在进行的考前报告、
    总复习和问答。"""
    return [job for job in unfinished_jobs(library, course)
            if _reading(job) or (job.kind == "report" and material_id in _ids(job.params.get("materials")))]


def job_names(jobs: Sequence[Job]) -> str:
    """给人看的：是哪几件事，同名的只写一次，最多三件。"""
    return "、".join(list(dict.fromkeys(f"「{job.label}」" for job in jobs))[:3])


def ensure_unblocked(jobs: Sequence[Job], what: str, action: str) -> None:
    if jobs:
        names = job_names(jobs)
        raise LibraryError(f"{what}还有别的事要用（{names}），等它们做完，或者在「处理记录」里点「不做了」，再{action}")


def cancel_orphans(library: Library, course: Course, kind: str, key: str, target_id: int) -> list[Job]:
    """只处理这一讲（这份资料）、还没开始或已暂停的任务：删除之后没有意义了，取消并返回它们。
    调用方已经拿着这一讲（这份资料）的锁，任务即使恰好开始，也只会发现它已被删除。"""
    store = JobStore(library)
    orphans = [job for job in unfinished_jobs(library, course)
               if job.kind == kind and job.state != "running" and _ids(job.params.get(key)) == [target_id]]
    return [job for job in orphans if store.cancel(job.id)]


def _reading(job: Job) -> bool:
    return job.state == "running" and job.kind in READING_KINDS


def _names_lecture(job: Job, lecture: Lecture) -> bool:
    params = job.params
    if job.kind == "report":  # 考前报告按讲次选讲
        return lecture.seq in _ids(params.get("lectures"))
    key = {"exam_plan": "lecture", "qa": "lecture_id", "import_material": "pin_lecture"}.get(job.kind)
    return key is not None and lecture.id in _ids(params.get(key))


def _ids(value: Any) -> list[int]:
    """任务参数里的编号（单个、列表或空）。"""
    values = value if isinstance(value, list) else [value]
    return [int(v) for v in values if v not in (None, "") and str(v).isdigit()]


def _job(row: Any) -> Job:
    return Job(
        id=row["id"], course_id=row["course_id"], kind=row["kind"], params=json.loads(row["params"]),
        state=row["state"], progress=row["progress"], result=json.loads(row["result"] or "{}"), error=row["error"],
        created_at=row["created_at"], updated_at=row["updated_at"],
    )
