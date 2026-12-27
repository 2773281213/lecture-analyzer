"""看重点里「AI 整理好的」：现在进行到哪一步、看哪一版、面板里填好的内容。

交接的动作和下载在 handoff_page；资料怎么拆成考点在 ai_doc，怎么排成一页一页在 cards。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import AppConfig
from ..handoff.document import document_title
from ..handoff.importer import checked_since, last_report, read_product
from ..handoff.runners import (
    CODEXHOST, EFFORTS, RUNNER_LABELS, fetch_result, harness_label, missing_package,
)
from ..handoff.sources import CourseSources
from ..handoff.store import ABANDONED, Handoff, HandoffResult, HandoffStore
from ..job_words import plain
from ..jobs import JobStore
from ..library import Course, Library, LibraryError
from ..ui_state import CourseState
from ..user_marks import seen_topics
from .ai_doc import build_doc, topic_key
from .cards import ai_parts, make_sheet

EFFORT_LABELS = {"low": "低", "medium": "中", "high": "高", "xhigh": "很高", "max": "最高"}
IMPORT_KIND = "handoff_import"
WRITTEN = ("ready", "changed", "failed", "unfinished")  # 资料已经写出来、还没存进书架的几步


def step_of(library: Library, cfg: AppConfig, item: Handoff) -> dict[str, Any]:
    """这一次交接现在到哪一步。页面每隔几秒问一次，kind 变了就换成新的样子。

    checking 正在核对；waiting 还没有成品；ready 成品写出来了；changed 入库以后又改过；failed 核对有没通过的；
    unfinished 核对没有做完（额度用完等）；imported 已经入库；missing 文件夹不见了；abandoned 已放弃。
    """
    store, jobs = HandoffStore(library), JobStore(library)
    course = library.course_by_id(item.course_id)
    package = Path(item.package_dir)
    step: dict[str, Any] = {"item": item, "label": harness_label(item.harness), "kind": "waiting", "error": "",
                            "via": RUNNER_LABELS.get(item.runner, item.runner), "check": None, "content": "",
                            "codexhost": item.runner == CODEXHOST, "result": None}
    results = [result for result in store.results(course) if result.handoff_id == item.id]
    step["result"] = latest = results[0] if results else None
    job = next((job for job in jobs.active_jobs(course)
                if job.kind == IMPORT_KIND and job.params.get("handoff") == item.id), None)
    if job is not None:
        return {**step, "kind": "checking", "job": job}
    if item.state == ABANDONED:
        return {**step, "kind": "abandoned"}
    if message := missing_package(package):
        return {**step, "kind": "missing", "error": message}
    if fetch_result(package) is None:
        return {**step, "kind": "imported" if latest else "waiting"}
    last = jobs.last_of_kind(course, IMPORT_KIND)
    if last is not None and last.params.get("handoff") == item.id and last.state == "failed":
        step["error"] = plain(last.error)  # 核对任务自己出了错，不是有条目没通过
    try:
        step["content"] = read_product(package)
    except LibraryError as exc:
        return {**step, "kind": "ready", "error": str(exc)}
    if latest is not None and latest.content_md == step["content"]:
        return {**step, "kind": "imported"}
    check = last_report(cfg.data_dir, item.id)
    if check and not check.get("passed") and checked_since(cfg.data_dir, item.id, package):
        return {**step, "kind": "unfinished" if check.get("judge_error") else "failed", "check": check}
    return {**step, "kind": "changed" if latest else "ready"}


@dataclass(frozen=True)
class AiEntry:
    """看重点顶上的一行：这份资料正在改，或者写好了等着核对。title 说现在怎么样，button 去看进展。"""

    title: str
    text: str
    button: str
    href: str = ""
    tone: str = "run"

    @property
    def acts(self) -> bool:
        """要用户去做点什么；只是在等的不用醒目。"""
        return self.tone != "run"


def ai_entry(library: Library, cfg: AppConfig, item: Handoff) -> AiEntry | None:
    """最近一次还没存进书架的，照实写到哪一步了；写好了没人去点就会一直等下去，所以要说。"""
    step = step_of(library, cfg, item)
    kind, who, href = step["kind"], step["label"], f"/handoffs/{item.id}/check"
    if kind == "checking":
        return AiEntry(f"正在核对 {who} 写好的资料", "不用等它，这里照常能看。", "看进展", href)
    if kind == "waiting":
        return AiEntry(f"正在 {who} 里{'改' if step['result'] else '写'}这份资料", "不用等它，这里照常能看。", "看进展", href)
    if kind == "ready" and step["error"]:
        return AiEntry("资料写好了，但上次核对没有做成", "再核对一次，对得上就存进书架。", "去核对", href, "stop")
    if kind == "changed":
        return AiEntry(f"{who} 又改过这份资料，还没存进书架", "核对过，这里就换成新的。", "去核对", href, "")
    if kind == "ready":
        return AiEntry(f"{who} 写好了，还没存进书架", "核对过，就能在这里看。", "去核对", href, "")
    if kind == "failed":
        count = sum(bool(issue.get("blocking")) for issue in step["check"].get("issues") or [])
        return AiEntry(f"新写的有 {count} 条没通过核对，还没存进书架", "改完再存，或者直接存，由你决定。", "去处理", href, "")
    if kind == "unfinished":
        return AiEntry("核对没有做完，还没存进书架", "接着核对时，做过的不会重来。", "去接着核对", href, "stop")
    if kind == "missing":
        return AiEntry("整理用的文件夹不见了", "可以放弃这次的，再重新整理一份。", "去处理", href, "stop")
    return None


def latest_entry(library: Library, cfg: AppConfig, course: Course) -> AiEntry | None:
    """顶上那一行说哪一次：没存进书架的里最近的；都存过了，就看最新那一版后来有没有又改过。"""
    store = HandoffStore(library)
    results = store.results(course)
    items = [*store.waiting(course), *(store.get(result.handoff_id) for result in results[:1])]
    return next(filter(None, (ai_entry(library, cfg, item) for item in items)), None)


def ai_view(library: Library, course: Course, cfg: AppConfig, handoff: dict[str, Any], state: CourseState, *,
            result: HandoffResult | None = None, handoff_id: int = 0, panel: dict[str, Any] | None = None) -> dict[str, Any]:
    """AI 整理好的那一页的数据。result 是指定看的那一版；handoff_id 是指定看进展的那一次；panel 是没交成时填过的内容和原因。

    step 有值时，页面先给那一步的整页；已经有整理好的资料、又没有指定看进展的，不打断，只在顶上放一行（entry）。
    """
    store = HandoffStore(library)
    results = [row["item"] for row in handoff["results"]]
    waiting = [row["item"] for row in handoff["waiting"]]
    if handoff_id:
        focus = store.get(handoff_id)
        if focus.course_id != course.id:
            raise LibraryError("这次整理不是这门课的")
    else:
        focus = waiting[0] if waiting and not results else None
    step = step_of(library, cfg, focus) if focus is not None else None
    if step is not None and step["kind"] in ("imported", "abandoned"):
        result, step = result or step["result"], None
    pending = step is not None and step["check"] is not None  # 没通过核对的，先看那一份，标出是哪几条
    shown = result or (results[0] if results and step is None else None)
    doc, sheet = None, None
    if pending or shown is not None:
        sources = CourseSources(library, course)
        doc = (build_doc(document_title(step["content"], f"{course.name} 考前资料"), step["content"], step["check"], sources)
               if pending else build_doc(shown.title, shown.content_md, shown.check, sources))
        sheet = make_sheet("ai", ai_parts(library, course, doc, {topic_key(name) for name in seen_topics(library, course.id)}), state)
    owner = store.get(shown.handoff_id) if shown is not None else None
    others = [item for item in waiting if step is None or item.id != step["item"].id]
    return {
        "course": course, "mode": "ai", "handoff": handoff, "step": step, "doc": doc, "sheet": sheet,
        "check": (step["check"] if pending else shown.check if shown else {}) or {}, "pending": pending,
        "shown": None if pending else shown, "versions": results, "others": others,
        "entry": latest_entry(library, cfg, course) if step is None else None,
        # 之后可能换过工具：按钮写的是现在由谁接着做，不是这一版当时是谁整理的
        "owner": owner, "now_with": harness_label(owner.harness) if owner else "",
        "can_continue": owner is not None and owner.state != ABANDONED and not missing_package(Path(owner.package_dir)),
        "label_of": harness_label, "effort_labels": {name: EFFORT_LABELS[name] for name in EFFORTS},
        "written": step is not None and step["kind"] in WRITTEN,  # 放弃的话，写好的这份就没有了
        "lecture_count": len(library.lectures(course)), "panel": panel or {"values": {}, "open": ""},
    }


def panel_values(form: dict[str, str]) -> dict[str, str]:
    """没交成时把填过的原样带回面板。"""
    keys = ("runner", "harness", "model", "effort", "ch_harness", "ch_model", "ch_effort", "codexhost_cli",
            "question_types", "requirements", "new")
    return {key: form[key] for key in keys if key in form}


