"""各类后台任务的处理，在任务子进程里执行（见 worker.py；测试时直接调用 run_job）。

参数在提交前已经校验过（web/actions.py）；这里照样按编号取出课程、讲和资料，取不到时任务失败并说明原因。
每个处理函数返回任务结果：url 是"查看结果"的地址，warnings 是要提醒的事项。
"""

from __future__ import annotations

import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .config import AppConfig
from .jobs import Job, JobStore
from .library import Course, Lecture, Library, LibraryError, error_text
from .llm.harness import HarnessCancelled

Report = Callable[[str], None]
Handler = Callable[[AppConfig, Library, Job, Report], dict[str, Any]]


def run_job(cfg: AppConfig, db_path: Path, job_id: int) -> None:
    """执行一个任务：结果、失败原因都写回任务表；任务已被取消时什么也不做。"""
    with Library(db_path) as library:
        store = JobStore(library)
        store.start(job_id)  # 执行器已经标为进行中时什么也不做
        job = store.get(job_id)
        if job.state != "running":
            return
        try:
            result = HANDLERS[job.kind](cfg, library, job, lambda message: store.report(job_id, message))
        except HarnessCancelled:
            raise  # 被取消/重置：不得标成 failed；任务状态已由 JobRunner 置为 cancelled，这里直接退出
        except Exception as exc:  # 任务边界：记录失败原因，网页上显示；完整的出错位置写进任务日志
            traceback.print_exc()
            store.fail(job_id, f"{type(exc).__name__}: {error_text(exc)}")
            return
        store.finish(job_id, result)


def _course(library: Library, job: Job) -> Course:
    if job.course_id is None:
        raise LibraryError("任务缺少课程")
    return library.course_by_id(job.course_id)


def _course_url(course: Course, anchor: str = "") -> str:
    return f"/courses/{course.id}{anchor}"


def _stopped(library: Library, job_id: int) -> Callable[[], bool]:
    """任务被暂停或取消时返回真（并发调用不再提交新的请求）。

    平时任务系统会直接结束子进程；这里兜住另一种书架程序先改了任务状态、进程还没被结束的窗口。
    任务记录已被清理（例如课程被删除）时也按停止处理。
    """
    def check() -> bool:
        try:
            return JobStore(library).get(job_id).state != "running"
        except LibraryError:
            return True
    return check


class _LectureReport:
    """处理多讲时，在进度前面加上正在处理的是第几讲。"""

    def __init__(self, report: Report) -> None:
        self.report = report
        self.prefix = ""

    def announce(self, lecture: Lecture) -> None:
        self.prefix = f"第 {lecture.seq} 讲 · "

    def __call__(self, message: str) -> None:
        self.report(self.prefix + message)


# ---------- 讲与课程记忆 ----------


def _run(cfg: AppConfig, library: Library, job: Job, report: Report) -> dict[str, Any]:
    """处理讲：lectures 为讲的编号（空表示这门课所有没完成的讲）；force 为要重跑的步骤（all 表示全部）；
    since 表示这是接着做停下来的重做（见 jobs.py）：只做剩下的讲，做到一半的那一讲从没做完的步骤做起。

    考试方案还没确认时停在整理笔记之前：任务照常结束（不算失败），结果转到课程页的考试方案。"""
    from .job_words import forced_steps, job_lectures, remaining
    from .pipeline.exam_plan import AwaitingExamPlan
    from .pipeline.run import RunOptions, existing_lectures, process_lectures

    course = _course(library, job)
    params = job.params
    ids = [int(i) for i in params.get("lectures") or []]
    lectures = existing_lectures(library, ids)  # 排队期间可能已被删除
    if ids and not lectures:
        return {"url": _course_url(course), "summary": "要处理的讲已被删除"}
    since, kept = str(params.get("since") or ""), 0
    if since:
        lectures = remaining(library, job, again=True)
        kept = len(job_lectures(library, job)) - len(lectures)
        if not lectures:
            return {"url": _course_url(course), "summary": "要重做的讲都已经重做好了，没有改动", "unchanged": True}
    options = RunOptions(force=frozenset(forced_steps(job)), since=since,
                         model=params.get("model") or None, asr=params.get("asr") or None,
                         stop=_stopped(library, job.id))
    progress = _LectureReport(report)
    try:
        processed = process_lectures(cfg, library, course, lectures or None, options, progress, progress.announce)
    except AwaitingExamPlan as exc:
        return {"url": _course_url(course, "#exam-plan"), "summary": error_text(exc), "awaiting_exam_plan": True}
    if not processed and ids and not existing_lectures(library, ids):  # 等这些讲的锁期间被删除了
        return {"url": _course_url(course), "summary": "要处理的讲已被删除"}
    url = f"/lectures/{ids[0]}" if len(ids) == 1 else _course_url(course)
    if not processed and ids:
        subject = "这一讲" if len(ids) == 1 else "这些讲"
        return {
            "url": url,
            "summary": (
                f"{subject}都已经做好，没有改动；要重写笔记，请用「重做」"
            ),
            "unchanged": True,
        }
    if not processed:
        return {"url": url, "summary": "每一讲都已经做好，没有改动", "unchanged": True}
    if since:
        return {"url": url, "summary": f"接着做完了 {processed} 讲" + (f"，之前做好的 {kept} 讲没有重来" if kept else "")}
    return {"url": url, "summary": f"处理了 {processed} 讲"}


def _rebuild(cfg: AppConfig, library: Library, job: Job, report: Report) -> dict[str, Any]:
    from .pipeline.run import rebuild_course

    course = _course(library, job)
    from_seq = job.params.get("from_seq")
    outcome = rebuild_course(cfg, library, course, int(from_seq) if from_seq else None,
                             job.params.get("model") or None, report)
    if outcome is None:
        return {"url": _course_url(course), "summary": "考点分章已经是最新的，没有改动", "unchanged": True}
    return {"url": _course_url(course),
            "summary": f"{len(outcome.integrated)} 讲的考点重新分好了章"}


def _exam_plan(cfg: AppConfig, library: Library, job: Job, report: Report) -> dict[str, Any]:
    """分析考试方案（来源讲和考试说明在提交前已保存），结果为待确认的草稿。"""
    from .pipeline.exam_plan import analyze_exam_plan

    course = _course(library, job)
    lecture_id = job.params.get("lecture")
    analysis = analyze_exam_plan(cfg, library, course, int(lecture_id) if lecture_id else None, report=report)
    return {"url": _course_url(course, "#exam-plan"), "summary": f"找到了考试说明，等你确认：{analysis.summary}"}


# ---------- 课程资料 ----------


def _import_material(cfg: AppConfig, library: Library, job: Job, report: Report) -> dict[str, Any]:
    """导入资料（文件、文件夹或压缩包），process 为真时接着逐页识别；
    pin_lecture 为讲的编号时，把这一讲固定对应到导入的课件（添加讲时附带的课件）。"""
    from .pipeline.ingest import import_materials, pin_lecture_pages
    from .pipeline.materials import process_materials

    course = _course(library, job)
    params = job.params
    result = import_materials(library, cfg.data_dir, course, [Path(p) for p in params["paths"]], params["kind"],
                              params.get("title", ""), report=report)
    if params.get("pin_lecture"):
        pin_lecture_pages(library, int(params["pin_lecture"]), result.materials[0])
    if params.get("process", True):
        process_materials(cfg, library, course, result.materials, report=report)
    single = len(result.materials) == 1
    reused = f"，{result.reused} 份之前已导入、沿用原来的" if result.reused else ""
    return {"url": f"/materials/{result.materials[0].id}" if single else _course_url(course, "#materials"),
            "summary": f"导入了 {len(result.materials) - result.reused} 份资料{reused}",
            "warnings": [f"跳过 {source}：{reason}" for source, reason in result.skipped]}


def _process_material(cfg: AppConfig, library: Library, job: Job, report: Report) -> dict[str, Any]:
    """继续处理资料：materials 为资料编号（空表示这门课所有没处理完的）。"""
    from .materials import MaterialStore
    from .pipeline.materials import process_materials

    course = _course(library, job)
    store = MaterialStore(library)
    ids = [int(i) for i in job.params.get("materials") or []]
    materials = store.existing(ids)  # 排队期间可能已被删除
    if ids and not materials:
        return {"url": _course_url(course, "#materials"), "summary": "要处理的资料已被删除"}
    process_materials(cfg, library, course, materials or None, report=report)
    return {"url": f"/materials/{ids[0]}" if len(ids) == 1 else _course_url(course, "#materials")}


# ---------- 本地模型 ----------


def _download_models(cfg: AppConfig, library: Library, job: Job, report: Report) -> dict[str, Any]:
    from .asr.models import download_models

    downloaded = download_models(cfg, job.params.get("spec") or None, report)
    return {"url": "/settings#asr", "summary": f"下载了 {len(downloaded)} 个模型" if downloaded else "模型都已下载"}


# ---------- 考前报告与总复习 ----------


def _report(cfg: AppConfig, library: Library, job: Job, report: Report) -> dict[str, Any]:
    from .pipeline.report import build_plan, generate_report, save_report

    course = _course(library, job)
    params = job.params
    plan = build_plan(cfg, library, course, params.get("lectures", []), params.get("tag", ""),
                      params.get("materials", []), params.get("models", []))
    result = generate_report(cfg, library, plan, report=report, stop=_stopped(library, job.id))
    report_id, _ = save_report(library, cfg.data_dir, plan, result)
    return {"url": f"/reports/{report_id}", "report_id": report_id, "warnings": result["warnings"]}


def _review(cfg: AppConfig, library: Library, job: Job, report: Report) -> dict[str, Any]:
    from dataclasses import replace
    from urllib.parse import quote

    from .books import export_course
    from .knowledge import CourseMemory
    from .locks import hold, memory_lock
    from .pipeline.materials import ensure_mapped
    from .pipeline.review import generate_review, plan_review, review_context

    course = _course(library, job)
    mode = job.params.get("mode", "points")
    force_all = bool(job.params.get("all"))
    if mode == "types":
        from .pipeline.review_types import generate_type_review

        remapped = ensure_mapped(cfg, library, course, report)
        if not CourseMemory(library).tree(course):
            raise LibraryError("这门课还没有整理好的内容，先处理至少一讲")
        classify_only = bool(job.params.get("classify_only"))
        only_type = (job.params.get("question_type") or "").strip() or None
        notes = generate_type_review(
            review_context(cfg, library, report, stop=_stopped(library, job.id)),
            course,
            regenerate_all=force_all,
            only_type=only_type,
            classify_only=classify_only,
        )
        if notes or getattr(notes, "changed", False) or remapped:
            with hold(memory_lock(cfg.data_dir, course.id),
                      on_wait=lambda: report("等这门课的其他操作结束后导出…")):
                export_course(library, cfg.data_dir, course)
        url = f"/courses/{course.id}/review?mode=types"
        if only_type:
            url += f"&type={quote(only_type)}"
        result: dict[str, Any] = {"url": url, "groups": len(notes)}
        if classify_only:
            result["classify_only"] = True
        return result

    remapped = ensure_mapped(cfg, library, course, report)
    only_chapter = (job.params.get("chapter") or "").strip() or None
    planned = plan_review(library, course, regenerate_all=force_all and not only_chapter)
    if not planned:
        raise LibraryError("这门课还没有整理好的内容，先处理至少一讲")
    url = f"/courses/{course.id}/review"
    if only_chapter:
        index = next((idx for idx, p in enumerate(planned, start=1) if p.input.chapter == only_chapter), None)
        if index is None:
            raise LibraryError(f"这门课没有章节「{only_chapter}」")
        planned = [
            replace(p, needed=(p.needed or force_all) if p.input.chapter == only_chapter else False)
            for p in planned
        ]
        url = f"{url}#ch-{index}"
        needed = [p for p in planned if p.needed]
        if needed:
            report(f"本次只处理第 {index} 章「{only_chapter}」（共 {len(needed[0].input.points)} 个知识点）")
            generate_review(review_context(cfg, library, report, stop=_stopped(library, job.id)), course, planned)
        else:
            report(f"第 {index} 章「{only_chapter}」已是最新，不需要重新生成")
    else:
        needed = [p for p in planned if p.needed]
        if needed:
            report(f"将生成 {len(needed)} 章（共 {len(planned)} 章）")
            generate_review(review_context(cfg, library, report, stop=_stopped(library, job.id)), course, planned)
    if needed or remapped:
        with hold(memory_lock(cfg.data_dir, course.id), on_wait=lambda: report("等这门课的其他操作结束后导出…")):
            export_course(library, cfg.data_dir, course)
    return {"url": url, "chapters": len(needed)}


# ---------- 问答 ----------


def _qa(cfg: AppConfig, library: Library, job: Job, report: Report) -> dict[str, Any]:
    """回答一个问题并存进这段对话：thread 为对话编号，lecture_id 为限定的讲（空表示整门课），
    attachments 为学生随问题上传的附件。"""
    from .conversations import QAStore
    from .pipeline.qa import answer_question
    from .qa_attachments import load_job_attachments

    course = _course(library, job)
    params = job.params
    lecture = library.lecture_by_id(int(params["lecture_id"])) if params.get("lecture_id") else None
    attachments = load_job_attachments(cfg.data_dir, course.id, params.get("attachments"))
    store = QAStore(library)
    thread = int(params["thread"])
    options = {}
    if params.get("tutor"):
        options["tutor"] = True  # 关闭时不传，原有调用方式不变
    if params.get("course_only"):
        options["course_only"] = True  # 关闭时不传，原有调用方式不变
    if params.get("answer_style") in ("concise", "detailed"):
        options["answer_style"] = params["answer_style"]
    if params.get("question_range"):
        options["question_range"] = str(params["question_range"])
    if params.get("ocr_multi"):
        options["ocr_multi"] = True
    if params.get("reask_indices"):  # 页内重答：按全局序号确定地取回原题，不解析追问文字
        options["reask_indices"] = [int(value) for value in params["reask_indices"]]
    from .llm.harness import broker as harness_broker
    from .pipeline.qa import _QA_THREAD

    # 本机 Harness 持久会话按问答对话区分：清掉上一轮残留的 ack，并把对话编号传给模型层
    harness_broker.clear_last_ack()
    thread_token = _QA_THREAD.set(thread)
    try:
        result = answer_question(cfg, library, course, params["question"], lecture, store.thread(course, thread),
                                 report, attachments=attachments, stop=_stopped(library, job.id), **options)
    finally:
        _QA_THREAD.reset(thread_token)
    if JobStore(library).get(job.id).state != "running":  # 回答期间被取消或暂停（例如对话已被删除）：不写回
        return {"url": f"/courses/{course.id}/qa"}
    turn_id = store.add(course, lecture.id if lecture else None, thread, result["question"], result,
                        list(result["models"].values()))
    # 只有本轮由原生持久会话作答且落库成功才推进 last_seen_turn_id（回落/失败轮次不推进）
    ack = harness_broker.pop_last_ack()
    if ack and ack.get("course_id") == course.id and ack.get("purpose") == f"qa:{thread}":
        client = harness_broker.client_from_env()
        if client is not None:
            client.ack_session(course.id, f"qa:{thread}", ack["request_id"], turn_id)
    return {"url": f"/courses/{course.id}/qa?thread={thread}#qa-{turn_id}", "turn_id": turn_id}


# ---------- 交给 AI 整理 ----------


def _handoff_import(cfg: AppConfig, library: Library, job: Job, report: Report) -> dict[str, Any]:
    """手动导入交接包里的成品：核对没通过就不入库，转到清单页（用户可以在那里选择仍然入库）。"""
    from .handoff.importer import run_import
    from .handoff.store import HandoffStore

    handoff = HandoffStore(library).get(int(job.params["handoff"]))
    outcome = run_import(cfg, Path(handoff.package_dir), force=bool(job.params.get("force")), progress=report)
    if outcome.result is None:
        return {"url": f"/handoffs/{handoff.id}/check",
                "summary": f"核对有 {len(outcome.report.blocking)} 处没有通过，没有入库"}
    return {"url": f"/handoffs/results/{outcome.result.id}", "summary": f"已入库第 {outcome.result.version} 版"}


HANDLERS: dict[str, Handler] = {
    "run": _run,
    "rebuild": _rebuild,
    "exam_plan": _exam_plan,
    "import_material": _import_material,
    "process_material": _process_material,
    "download_models": _download_models,
    "report": _report,
    "review": _review,
    "qa": _qa,
    "handoff_import": _handoff_import,
}
