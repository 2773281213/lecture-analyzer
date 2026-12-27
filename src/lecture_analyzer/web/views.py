"""网页各页面要展示的数据（书架、课程目录与知识点体系、资料、考前报告、后台任务）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence

from ..config import AppConfig
from ..config_edit import STEP_LABELS as CONFIG_STEP_LABELS
from ..job_runner import log_path
from ..jobs import Job, job_names, lecture_blockers, material_blockers
from ..knowledge import CourseMemory, HistorySignal, KnowledgePoint
from ..library import Course, Lecture, Library, PageRef
from ..llm.base import HarnessChannel, ModelProfile
from ..locks import is_free, lecture_lock, material_lock
from ..materials import ITEM_KINDS, Material, MaterialStore
from ..pipeline.ingest import page_image
from ..pipeline.materials import ITEM_TYPES, material_hits, stale_materials
from ..pipeline.coverage import library_coverage
from ..pipeline.review import (
    REVIEW_STALE_DAYS, CourseMaterial, hit_view, kp_priority, ordered_quotes, quote_view, review_state,
)
from ..pipeline.run import STEP_LABELS, STEPS
from ..pipeline.report_render import plan_has_numbers, plan_rows, visible_groups
from ..reports import ReportStore
from ..render import signal_stats
from ..textnorm import demote_headings, normalize_zh, strip_lecture_prefix
from .outdated import report_changes


def notes_incomplete(library: Library, lecture_id: int) -> bool:
    """这一讲的笔记是否不完整；笔记读不出来（JSON 损坏）也按不完整显示，不能让整页打不开。"""
    try:
        coverage = library_coverage(library, lecture_id)
    except ValueError:
        return True
    return coverage is not None and coverage.incomplete


def progress(rows: Sequence[Any]) -> dict[str, int]:
    """复习进度：rows 里每项都有 reviewed 和 priority（课程页的知识点行、复习页的条目都适用）。"""
    return {
        "kp_total": len(rows),
        "kp_reviewed": sum(row.reviewed for row in rows),
        "key_total": sum(row.priority == 3 for row in rows),
        "key_reviewed": sum(row.priority == 3 and row.reviewed for row in rows),
        # 已复习但超过 REVIEW_STALE_DAYS 天没回顾的知识点（复习时间无法解析时不算）
        "kp_stale": sum(row.reviewed and (getattr(row, "review_days", None) or 0) > REVIEW_STALE_DAYS
                        for row in rows),
    }


def is_reviewed(kp: KnowledgePoint, reviewed: set[str]) -> bool:
    return bool(kp.norm_names & reviewed)


# ---------- 课程（书）页 ----------


@dataclass
class KPState:
    """一个知识点的复习状态与重要程度：不含转写时间戳，课程页与进度统计共用。"""

    priority: int  # 重要程度，见 review.kp_priority
    reviewed: bool
    review_days: int | None = None  # 距上次复习几天；没有记录或时间无法解析时为空


def course_progress(library: Library, course: Course) -> dict[str, int]:
    """计算一门课当前的知识点复习进度（供页面与无刷新勾选接口复用；不读转写片段算时间戳）。"""
    return progress([state for _, _, state in kp_states(library, course)])


def kp_states(
    library: Library, course: Course,
) -> list[tuple[KnowledgePoint, dict[str, Any], KPState]]:
    """逐个知识点算考点信号统计、复习状态与重要程度（不读转写片段，进度统计与课程页共用）。"""
    memory = CourseMemory(library)
    history = memory.history_signals(course)
    by_key: dict[int, list[HistorySignal]] = {}
    for signal in history:  # 先按知识点编号分组，避免每个知识点都遍历全课信号
        by_key.setdefault(signal.key, []).append(signal)
    stats = signal_stats(history)
    reviewed = library.reviewed_names(course.id)
    reviewed_times = library.reviewed_times(course.id)
    hits = material_hits(library, course)
    states: list[tuple[KnowledgePoint, dict[str, Any], KPState]] = []
    for kp in memory.tree(course):
        signals = by_key.get(kp.key, [])
        priority = kp_priority(signals, len({a.seq for a in kp.appearances}), hits.get(kp.key, []))
        reviewed_state, days, _ = review_state(kp, reviewed, reviewed_times)
        states.append((kp, stats.get(kp.key, {}), KPState(priority, reviewed_state, days)))
    return states


# ---------- 讲（章）的阅读页 ----------


def lecture_manage_state(library: Library, data_dir: Any, lecture: Lecture) -> dict[str, Any]:
    """这一讲现在能不能追加节、删除或移动：后台正在处理这一讲时都不行；有任务点名用到它时不能删除或移动。
    后台任务在处理别的讲时都可以（提交时还会再检查一次）。"""
    processing = not is_free(lecture_lock(data_dir, lecture.id))
    if processing:
        block = "这一讲正在整理，做完（或者在「处理记录」里停一下）才能删除、移动"
    else:
        jobs = lecture_blockers(library, lecture)
        block = f"{job_names(jobs)}正用着它，做完（或者不做了）才能删除、移动这一讲" if jobs else ""
    return {"lecture_processing": processing, "manage_block": block}


def material_delete_block(library: Library, data_dir: Any, course: Course, material: Material) -> str:
    """这份资料现在不能删除的原因（空表示可以）。"""
    if not is_free(material_lock(data_dir, material.id)):
        return "正在认这份资料，做完（或者在「处理记录」里停一下）才能删除"
    jobs = material_blockers(library, course, material.id)
    return f"{job_names(jobs)}正用着它，做完（或者不做了）才能删除这份资料" if jobs else ""


def page_url(ref: PageRef) -> str:
    return f"/materials/{ref.material_id}/pages/{ref.page_no}.png"


# ---------- 课程资料 ----------


@dataclass
class MaterialRow:
    material: Material
    digested: int  # 已识别的页数
    items: int
    stale: bool  # 题目与知识点的对应待更新
    same_as: int | None = None  # 同一类型、同一来源的另一份资料（多半是重复导入的）：留下的那份的编号


def same_source(materials: Sequence[Material]) -> dict[int, int]:
    """同一类型、同一来源导入了几份的资料：{编号: 留下的那份的编号}（以前中断后继续、重试导入任务会重复导入）。

    每组留一份：拆完页、识别完的优先，同样时留最早的；其余（含没拆完页的残缺资料）标出来，方便勾选删除。"""
    groups: dict[tuple[str, str], list[Material]] = {}
    for material in materials:  # 按书架上的顺序（最早的在前）
        groups.setdefault((material.kind, material.source), []).append(material)
    same: dict[int, int] = {}
    for group in groups.values():
        if len(group) > 1:
            keep = max(group, key=lambda m: (m.step_state("pages") == "done", m.step_state("digest") == "done"))
            same.update({m.id: keep.id for m in group if m.id != keep.id})
    return same


def unfinished(material: Material) -> bool:
    """还没处理完的资料：页面没识别完，或者试题类资料还没拆题。"""
    return material.step_state("digest") != "done" or (material.kind in ITEM_KINDS and
                                                        material.step_state("items") != "done")


def material_rows(library: Library, course: Course) -> list[MaterialRow]:
    store = MaterialStore(library)
    stale = {m.id for m in stale_materials(library, course)}
    materials = store.list(course)
    pages = store.page_counts(course)
    items = store.item_counts(course)
    same = same_source(materials)
    return [MaterialRow(m, pages.get(m.id, 0), items.get(m.id, 0), m.id in stale, same.get(m.id))
            for m in materials]


def material_view(library: Library, data_dir: Any, material: Material) -> dict[str, Any]:
    course = library.course_by_id(material.course_id)
    store = MaterialStore(library)
    names = {kp.key: kp.name for kp in CourseMemory(library).tree(course)}
    lectures = {lecture.id: lecture for lecture in library.lectures(course)}
    using = [lectures[i] for i in store.lectures_using(material.id) if i in lectures]
    return {
        "course": course, "material": material,
        "pages": [(page, page_image(data_dir, material, page.page_no) is not None) for page in store.pages(material.id)],
        "items": [(item, [(key, names.get(key, "")) for key in item.kp_keys]) for item in store.items(material.id)],
        "stale": material.id in {m.id for m in stale_materials(library, course)},
        "unfinished": unfinished(material),
        "delete_block": material_delete_block(library, data_dir, course, material),
        "lectures": sorted(using, key=lambda lecture: lecture.seq),
        "ITEM_TYPES": ITEM_TYPES,
    }


def ready_profiles(cfg: AppConfig) -> list[str]:
    """填好了型号、必要接口地址和密钥（或本机免密）、可以直接调用的模型档案与 Harness 渠道。"""
    ready = [name for name, profile in cfg.models.items()
             if profile.is_configured and not profile.missing_base_url and profile.has_usable_auth]
    for name, channel in cfg.harnesses.items():
        if channel.is_configured and channel.has_usable_auth:
            ready.append(f"harness:{name}")
    return ready


def _canonical_ref(cfg: AppConfig, ref: str) -> str:
    """把步骤/转写里的引用规范成与 ready_profiles 一致的口径：harness:<name> 或裸档案名。"""
    target = cfg._resolve_optional_target(ref)
    if isinstance(target, HarnessChannel):
        return f"harness:{target.name}"
    if isinstance(target, ModelProfile):
        return target.name
    return (ref or "").strip()


def unready_models(cfg: AppConfig, ready: Sequence[str]) -> list[tuple[str, list[str]]]:
    """各步骤指定的、还没就绪的模型档案（没填型号、缺少密钥或不存在）和用到它的步骤：[(档案名, [步骤])]。

    用到这些步骤的任务要等处理到那一步才失败（往往已经转写、识别了很久），所以在提交任务的页面先提示。
    ready 为 ready_profiles 的结果（调用方已经算过，免得再读一遍凭据管理器）。"""
    uses = [(CONFIG_STEP_LABELS.get(step, step).split("（")[0], name) for step, name in cfg.steps.items()]
    if cfg.asr.backend == "llm":
        uses.insert(0, ("录音转文字", cfg.asr.llm_profile))
    missing: dict[str, list[str]] = {}
    for label, name in uses:
        canonical = _canonical_ref(cfg, name)
        if canonical not in ready:
            missing.setdefault(canonical, []).append(label)
    return list(missing.items())


# ---------- 考前报告与后台任务 ----------


# 报告 warnings 里学生需要知道的那几句：其余（模型失败、证据不足被降级等）只在「关于本报告」里给技术信息
_STUDENT_WARNINGS: tuple[tuple[str, str], ...] = (
    ("考前速记没能生成", "考前速记没能生成，已保留完整要点。"),
    ("知识点要点没能整理成复习讲义", "有的考点没写成讲义，先用各讲笔记的原文。"),
    ("这些资料的题目还没对应到知识点", ""),  # 原句本身就是学生要知道的（哪些资料没参与分析）
)


def split_warnings(warnings: Sequence[str]) -> tuple[list[str], list[str]]:
    """把报告的 warnings 拆成（学生需要看的，技术信息）：技术信息放进「关于本报告」的折叠区。"""
    student: list[str] = []
    technical: list[str] = []
    for text in warnings:
        message = next((fixed or text for prefix, fixed in _STUDENT_WARNINGS if text.startswith(prefix)), "")
        if message:
            student.append(message)
        else:
            technical.append(text)
    return student, technical


def point_evidence(
    library: Library, course: Course, points: Sequence[dict[str, Any]],
    point_kp: Callable[[dict[str, Any]], KnowledgePoint | None], material: CourseMaterial | None = None,
) -> dict[Any, dict[str, Any]]:
    """每个考点通过校验的老师原话与资料命中：从当前书库实时读取，不改报告里存的结果。

    报告只存考点本身，原话和题目在页面打开时按知识点编号现查；查不到的考点不写进结果。
    material 传进来时复用（页面已经读过一次课程材料）。"""
    evidence: dict[Any, dict[str, Any]] = {}
    if not points:
        return evidence
    data = material or CourseMaterial(library, course)
    for point in points:
        kp = point_kp(point)
        key = point.get("key")
        if kp is None or key is None:
            continue
        quotes = [quote_view(data, signal) for signal in ordered_quotes(data.signals.get(kp.key, []), ())]
        hits = [view for view in (hit_view(hit) for hit in data.hits.get(kp.key, []))
                if view.get("material_kind") != "notice"]
        if quotes or hits:
            evidence[key] = {"quotes": quotes, "materials": hits}
    return evidence


def report_view(library: Library, report_id: int) -> dict[str, Any]:
    report = ReportStore(library).get(report_id)
    course = library.course_by_id(report.course_id)
    # 复习进度按 point 的 key 和名称核对：重建课程记忆后 key 可能被别的知识点占用，
    # 名称对不上时再按归一化名称/别名找一次；两者都找不到的旧知识不计入分母。
    tree = CourseMemory(library).tree(course)
    by_key = {kp.key: kp for kp in tree}
    by_name: dict[str, KnowledgePoint] = {}
    for kp in tree:
        for name in kp.norm_names:
            by_name.setdefault(name, kp)

    def point_kp(point: dict[str, Any]) -> KnowledgePoint | None:
        name = normalize_zh(str(point.get("name", "")))
        kp = by_key.get(point.get("key"))
        if kp is not None and name in kp.norm_names:
            return kp
        return by_name.get(name) if name else None

    reviewed = library.reviewed_names(course.id)
    reviewed_times = library.reviewed_times(course.id)
    points = report.result.get("points", [])
    statuses: list[tuple[bool, int | None, bool]] = []
    # 每个考点自己的「已复习」状态：报告页在卡片上复用总复习的勾选控件，只给能在当前课程记忆里
    # 找到知识点的考点（找不到的旧知识没有可勾的对象，页面也不渲染控件）
    point_review: dict[Any, dict[str, Any]] = {}
    for point in points:
        kp = point_kp(point)
        if kp is None:
            continue
        state, days, stale = review_state(kp, reviewed, reviewed_times)
        statuses.append((state, days, stale))
        if point.get("key") is not None:
            point_review[point["key"]] = {"key": kp.key, "name": normalize_zh(kp.name),
                                          "reviewed": state, "stale": stale}
    review_progress = {
        "reviewed": sum(1 for state, _, _ in statuses if state),
        "total": len(statuses),
        "stale": sum(1 for _, _, stale in statuses if stale),
    }
    plan_table = plan_rows(report.result)
    student_warnings, technical_warnings = split_warnings(report.result.get("warnings") or [])
    groups = visible_groups(report.result)
    return {"course": course, "report": report, "changes": report_changes(library, course, report), "result": report.result,
            "legacy": report.result.get("version", 1) < 2,
            # 分母口径：points_total 是本报告的全部考点；review_progress 只统计当前课程记忆里还能对上的考点，
            # 两者不一致时页面写「共 N 个考点」，避免出现 0/1 这种与下方考点数自相矛盾的进度
            "review_progress": review_progress, "points_total": len(points), "point_review": point_review,
            "demote_headings": demote_headings, "strip_lecture_prefix": strip_lecture_prefix,
            # 页面展示用：旧报告里空白的「其他」行、空的「其他」组在这里就去掉，导出与页面口径一致
            "display_plan_table": plan_table, "plan_has_numbers": plan_has_numbers(plan_table),
            "display_groups": groups,
            "chapter_distribution": report.result.get("chapter_distribution"),
            # 题型条与方案表的锚点按组名映射（g-1、g-2…），不能用方案表的行号：方案里的题型不一定都排进了报告
            "group_anchor_map": {str(group["type"]): f"g-{index}"
                                 for index, group in enumerate(groups, start=1)},
            # 有考前速记（新版报告）时顶栏才有「详细｜速记」切换；旧报告没有速记，只能看完整要点
            "has_briefs": any(str(point.get("brief_md") or "").strip() for point in points),
            "point_evidence": point_evidence(library, course, points, point_kp),
            "student_warnings": student_warnings, "technical_warnings": technical_warnings}


MAX_JOB_LOG_BYTES = 64 * 1024  # 任务日志页面只读末尾 64 KB，避免大日志撑爆内存与页面


def read_job_log_tail(data_dir: Path, job_id: int, max_bytes: int = MAX_JOB_LOG_BYTES) -> tuple[str, bool]:
    """只按整数任务 ID 读取已知日志目录下的 job-<id>.log 末尾内容（不接受路径参数）；返回（文本，是否截断）。"""
    if isinstance(job_id, bool) or not isinstance(job_id, int) or job_id <= 0:
        return "", False
    path = log_path(data_dir, job_id)
    if path.is_symlink() or not path.is_file():
        return "", False
    try:
        with path.open("rb") as file:
            size = file.seek(0, os.SEEK_END)
            truncated = size > max_bytes
            if truncated:
                file.seek(size - max_bytes)
            else:
                file.seek(0)
            raw = file.read(max_bytes)
    except OSError:
        return "", False
    text = raw.decode("utf-8", errors="replace")
    if truncated and "\n" in text:
        text = text.split("\n", 1)[1]
    return text.strip(), truncated


def format_elapsed(created_at: str, end_at: str | None = None) -> str:
    """把两个 ISO 时间戳之间的时长格式化成简洁中文（如 45 秒、3 分 12 秒、1 小时 5 分）。"""
    try:
        start = datetime.fromisoformat(created_at)
        end = datetime.fromisoformat(end_at) if end_at else datetime.now()
    except ValueError:
        return ""
    seconds = max(0, int((end - start).total_seconds()))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分 {secs} 秒"
    if minutes:
        return f"{minutes} 分 {secs} 秒"
    return f"{secs} 秒"
