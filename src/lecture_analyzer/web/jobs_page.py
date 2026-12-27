"""处理记录：做过什么、结果怎样，按天列出来；还没做完的单独放在最上面。单独一条的页面也在这里。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from ..config import AppConfig
from ..job_words import continue_note, plain, state_label, stop_reason, unchanged
from ..jobs import ACTIVE_STATES, STATE_LABELS, Job, JobStore
from ..library import Library
from ..materials import MATERIAL_KINDS
from . import views
from .model_select import named_unready, target_titles
from .spine import step_words, today

# 「看哪些」：正在做的和停下的平时没有，没有就不列出来
GROUPS = (("active", "正在做"), ("paused", "停下的"), ("stop", "没做成"), ("none", "没有改动"), ("done", "做完了"))
# 一件事现在怎么样，和按钮上的字是同一套（停一下、不做了、再试一次）；顺利做完的不写。jobs.js 更新进度时用同样的话
_STATES = {**STATE_LABELS, "done": ""}


@dataclass(frozen=True)
class Row:
    """处理记录里的一条。"""

    job: Job
    course: str
    title: str  # 「整理第 3 讲」
    group: str  # GROUPS 里的一种
    text: str  # 结果或做到哪了，一句话
    state: str  # 要特别说明的状态；顺利做完的不写
    models: tuple[str, ...]  # 点名用的模型
    note: str  # 停下来的：点「接着做」「再试一次」会做什么

    @property
    def time(self) -> str:
        """几点交上去的；还没做完的不按天分组，不是今天的写日期。"""
        day = self.job.created_at[:10]
        if self.job.finished or not day or day == today().isoformat():
            return self.job.created_at[11:16]
        return day[5:].replace("-", "/")


def _refused(job: Job) -> bool:
    """AI 整理好的资料，核对没通过：任务是跑完了，东西没有存进来，算没做成。"""
    return job.kind == "handoff_import" and job.state == "done" and "没有入库" in str(job.result.get("summary", ""))


def _group(job: Job) -> str:
    if job.state in ACTIVE_STATES:
        return "active"
    if job.retryable or _refused(job):
        return "stop"
    if job.paused:
        return "paused"
    return "none" if unchanged(job) else "done"


def _run_title(params: dict[str, Any], seqs: dict[int, int]) -> str:
    """处理讲的任务做的是哪几讲、是接着做还是重做。"""
    force = list(params.get("force") or [])
    verb = "整理" if not force else "重做" if "all" in force else f"从「{step_words(force[0])}」起重做"
    ids = [int(value) for value in params.get("lectures") or []]
    found = sorted({seqs[lecture_id] for lecture_id in ids if lecture_id in seqs})
    if not ids:
        return f"{verb}整门课"
    return f"{verb}第 {'、'.join(map(str, found))} 讲" if found else f"{verb}后来删掉的讲"


def job_title(job: Job, seqs: dict[int, int]) -> str:
    """这件事叫什么：能写清是哪几讲、哪一类资料、问了什么的就写清。"""
    params = job.params
    if job.kind == "run":
        return _run_title(params, seqs)
    if job.kind == "rebuild" and params.get("from_seq"):
        return f"{job.label}（从第 {params['from_seq']} 讲起）"
    if job.kind == "import_material":
        return f"导入{MATERIAL_KINDS.get(str(params.get('kind')), '资料')}"
    if job.kind == "review" and params.get("classify_only"):
        return "判断题型"
    if job.kind == "qa" and params.get("question"):
        question = " ".join(str(params["question"]).split())
        return f"问：{question[:40]}{'…' if len(question) > 40 else ''}"
    return plain(job.label)


def _text(job: Job) -> str:
    if job.state == "failed":
        return stop_reason(job.error).short
    if job.state == "cancelled":
        return "做好的部分都留着"
    if job.state != "done":
        return plain(job.progress)
    warnings = job.result.get("warnings") or []
    return plain(str(job.result.get("summary") or "")) or (f"做完了，有 {len(warnings)} 处要留意" if warnings else "")


def _seqs(library: Library) -> dict[int, int]:
    return dict(library.conn.execute("SELECT id, seq FROM lecture").fetchall())


def _row(library: Library, job: Job, courses: dict[int, str], seqs: dict[int, int], titles: dict[str, str]) -> Row:
    group = _group(job)
    course = courses.get(job.course_id, "已删除的课程") if job.course_id else ""
    label = _STATES.get(job.state, state_label(job))
    if job.state == "done" and state_label(job) not in (STATE_LABELS["done"], "没有改动"):
        label = state_label(job)  # 停下等确认
    text = _text(job)
    if _refused(job):
        label = "没通过核对"
    if group == "none":
        label, text = "没有改动", text.replace("，没有改动", "")
    models = tuple(titles.get(name, name) for name in job.params.get("models") or [])
    return Row(job, course, job_title(job, seqs), group, text, label, models, continue_note(library, job))


def day_label(day: str) -> str:
    """「今天」「昨天」「12 月 3 日」，不是今年的写上年份。"""
    try:
        when = date.fromisoformat(day)
    except ValueError:
        return day
    name = f"{when.month} 月 {when.day} 日"
    if when.year != today().year:
        return f"{when.year} 年 {name}"
    return {today(): f"今天，{name}", today() - timedelta(days=1): f"昨天，{name}"}.get(when, name)


def jobs_view(library: Library, cfg: AppConfig) -> dict[str, Any]:
    """处理记录：全部任务，最新的在前；顶部几个按钮的计数；还有没就绪的模型时提示（排队的任务做到那一步会停下）。"""
    store = JobStore(library)
    titles = target_titles(cfg)
    courses, seqs = {course.id: course.name for course in library.courses()}, _seqs(library)
    rows = [_row(library, job, courses, seqs, titles) for job in store.latest()]
    days: dict[str, list[Row]] = {}
    for row in rows:
        if row.job.finished:
            days.setdefault(row.job.created_at[:10], []).append(row)
    counts = {key: sum(row.group == key for row in rows) for key, _ in GROUPS}
    return {
        "total": len(rows), "open_rows": [row for row in rows if not row.job.finished],
        "days": [(day_label(day), items) for day, items in days.items()],
        "groups": [(key, label, counts[key]) for key, label in GROUPS if counts[key]],
        "unready_models": named_unready(cfg, views.unready_models(cfg, views.ready_profiles(cfg))),
        "active_count": counts["active"], "paused_count": counts["paused"],
        "retry_count": len(store.retry_candidates()), "clear_count": sum(row.job.retryable for row in rows),
    }


def job_view(library: Library, job: Job, cfg: AppConfig) -> dict[str, Any]:
    """单独一条：做到哪了、用了多久、出了什么错、日志的末尾。"""
    course = library.course_by_id(job.course_id) if job.course_id else None
    row = _row(library, job, {course.id: course.name} if course else {}, _seqs(library), target_titles(cfg))
    log_tail, log_truncated = views.read_job_log_tail(cfg.data_dir, job.id) if job.retryable else ("", False)
    return {
        "job": job, "course": course, "row": row, "started": _started(job.created_at),
        "elapsed": views.format_elapsed(job.created_at, job.updated_at if (job.finished or job.paused) else None),
        "log_tail": log_tail, "log_truncated": log_truncated,
    }


def _started(created_at: str) -> str:
    try:
        when = datetime.fromisoformat(created_at)
    except ValueError:
        return created_at
    return f"{day_label(when.date().isoformat())} {when:%H:%M}"
