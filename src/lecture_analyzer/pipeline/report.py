"""考前报告：直接给出判断后的知识点本身（M4 修订：分析结果只给结论，不给推断过程）。

- 判断在后台进行：各模型按程序整理的材料分别排名（只用编号引用证据，由代码校验）→ Borda 计数取共识；
  理由、分数、名次和证据都不写进报告。
- 报告里每个考点只有：名称、星级（与课程页、总复习同一规则）、可能题型、知识点要点（中文）。要点取自总复习：
  生成报告时先更新这些考点所在章节的复习讲义（没变的章节不重新生成），再把要点复制进报告保存，
  之后总复习更新不影响已生成的报告。
- 某个模型失败时用其余模型的结果，并在报告里注明；更新总复习失败时暂用各讲笔记原文并注明。
- 有已确认的考试方案时（version 3）：排名的提示词附上方案，要求每种题型都给出候选，排名个数按题数放大
  （effective_top_n）；考点的可能题型归到方案的题型名称（模型没给时用笔记里标注的题型），报告按题型分组，
  组内保持共识顺序，并列出方案的题型分值表和答题要求。没有方案时与 version 2 完全相同。
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..books import export_course, export_report
from ..config import AppConfig
from ..exam_plans import ExamPlan, ExamPlanStore, plan_block
from ..library import Course, Lecture, Library, LibraryError
from ..llm import LLMError, LLMResult, ModelProfile, TextPart, Usage, billed_profile, create_provider
from ..locks import hold, memory_lock
from ..materials import MaterialStore
from ..parallel import ParallelStopped, run_ordered
from ..prompts import load_prompt
from ..reports import ReportStore
from ..schemas import KPRanking
from .extract import instructions_block
from .integrate import parse_key
from .materials import ensure_mapped, stale_materials
from .memory import Section, assemble, input_budget, trimmed_note
from .report_input import Evidence, build_evidence, rank_sections, scope_statements, type_stats
from .review import EntryView, update_review_for
from .scoring import KPScore, Scope, Scoring, plan_types, score_course

Report = Callable[[str], None]
REPORT_VERSION = 2  # 1：M3 的旧版报告（排名、理由、证据、叙述）；2：只给知识点本身
PLAN_REPORT_VERSION = 3  # 有考试方案时：在 2 的基础上按题型分组，附题型分值表和答题要求
MAX_TOP_N = 40  # 按题数放大后的排名个数上限
OTHER_GROUP = "其他考点"
_EVIDENCE_ID = re.compile(r"^\s*([QMPENTF])\s*(\d+)\s*$", re.I)  # 问答另有笔记要点 N、转写片段 T、学生附件 F


@dataclass
class RankedEntry:
    key: int
    reason: str  # 模型的理由只在后台用（校验它确实给出了依据），不写进报告
    types: list[str]
    evidence: list[str]


@dataclass
class ModelRun:
    name: str  # 模型档案名
    model: str = ""
    ranking: list[RankedEntry] = field(default_factory=list)
    error: str = ""
    note: str = ""  # 输入被精简时的说明
    demoted: int = 0  # 没有有效证据、被排到该模型排名末尾的候选数


@dataclass
class ReportPlan:
    course: Course
    scope: Scope
    profiles: list[str]
    lecture_seqs: list[int] = field(default_factory=list)  # 只用于报告里说明范围
    material_titles: list[str] = field(default_factory=list)

    @property
    def calls(self) -> int:
        """排名的调用次数（每个模型一次）；更新总复习的调用另算，没变的章节不调用。"""
        return len(self.profiles)


@dataclass
class ReportContext:
    """一次报告的全部材料：打分、证据、范围说明、题型统计，以及各模型的排名和共识。"""

    cfg: AppConfig
    course: Course
    scoring: Scoring
    evidence: Evidence
    statements: list[dict[str, Any]]
    stats: list[dict[str, Any]]
    runs: list[ModelRun] = field(default_factory=list)  # 成功的模型
    consensus: list[tuple[int, int]] = field(default_factory=list)  # （K 编号，共识分）
    plan: ExamPlan | None = None  # 已确认的考试方案
    top_n: int = 15  # 每个模型排出前几个（有方案时按题数放大）

    def use_runs(self, runs: Sequence[ModelRun]) -> None:
        """记下成功的模型，算共识；没有一个模型成功时报错。"""
        self.runs = [run for run in runs if not run.error]
        if not self.runs:
            raise LLMError("所有模型都没能给出排名：" + "；".join(f"{run.name}：{run.error}" for run in runs))
        rankings = {run.name: [entry.key for entry in run.ranking] for run in self.runs}
        tiebreak = {item.kp.key: item.score for item in self.scoring.ranked}
        self.consensus = borda(rankings, self.top_n, tiebreak)
        if not self.consensus:
            raise LLMError("模型没有给出所选范围里的有效考点：请换一个模型重新生成，或检查所选的讲和资料范围")

    def entries(self, key: int) -> list[RankedEntry]:
        return [e for run in self.runs for e in run.ranking if e.key == key]


# ---------- 入口 ----------


def generate_report(
    cfg: AppConfig, library: Library, plan: ReportPlan, report: Report = print,
    stop: Callable[[], bool] | None = None, workers: int | None = None,
) -> dict[str, Any]:
    """生成报告并返回内容（JSON）；存储和导出由调用方处理。

    各模型的排名互不依赖，可按参与模型的数量并发（最多 3 个）：只有模型调用在线程里，
    记账、进度和共识计算都在本线程；结果仍按 plan.profiles 的顺序组织，与串行版本一致。
    workers 只给测试用（默认按参与模型的数量，上限 3）。
    """
    ensure_mapped(cfg, library, plan.course, report)
    ctx = prepare_context(cfg, library, plan)
    sections = rank_sections(ctx.scoring, ctx.evidence, ctx.statements, ctx.stats)
    prepared: list[tuple[str, ModelProfile | BaseException]] = []
    for name in plan.profiles:
        try:
            prepared.append((name, cfg.profile_for_step("report", name)))
        except Exception as exc:  # 档案不存在等：照旧算这个模型失败，不影响其他模型
            prepared.append((name, exc))

    def work(item: tuple[str, ModelProfile | BaseException]) -> _RankTask:
        name, profile = item
        if isinstance(profile, BaseException):
            return _RankTask(name, None, error=profile)
        return _rank_call(ctx, name, profile, sections)

    def on_submit(index: int) -> None:
        name, profile = prepared[index]
        if isinstance(profile, ModelProfile):
            report(f"{name}（{profile.model}）正在排名…")

    count = len(prepared)
    runs_by_index: dict[int, ModelRun] = {}

    def done(index: int, task: _RankTask) -> None:
        # 完成一个就记账一个：暂停（结束进程）或后续模型失败时，已付费的用量已经写库
        runs_by_index[index] = _finish_rank(ctx, library, report, task)

    run_ordered(prepared, work, workers=workers or min(count, 3), on_submit=on_submit, on_done=done, stop=stop)
    runs = [runs_by_index[index] for index in range(count)]
    ctx.use_runs(runs)
    warnings = [f"{run.name} 没有给出排名：{run.error}" for run in runs if run.error]
    warnings += [f"{run.name} 有 {run.demoted} 个候选考点没给出有效证据，已排在它的排名末尾"
                 for run in runs if run.demoted]
    try:
        entries = update_review_for(cfg, library, plan.course, [key for key, _ in ctx.consensus], report, stop=stop)
    except ParallelStopped:  # 暂停或取消：不再整理要点，也不出半份报告
        raise
    except Exception as exc:  # 要点只是没能整理成复习讲义：照常出报告，暂用各讲笔记原文
        report(f"更新总复习失败：{type(exc).__name__}: {exc}")
        warnings.append(f"知识点要点没能整理成复习讲义，暂用各讲笔记原文：{type(exc).__name__}: {exc}")
        entries = update_review_for(cfg, library, plan.course, [key for key, _ in ctx.consensus], report,
                                    generate=False)
    stale = stale_materials(library, plan.course)
    if stale:
        warnings.append("这些资料的题目还没对应到知识点，没有参与分析：" + "、".join(m.title for m in stale))
    return assemble_report(ctx, plan, runs, entries, warnings)


def prepare_context(cfg: AppConfig, library: Library, plan: ReportPlan) -> ReportContext:
    scoring = score_course(library, plan.course, cfg.scoring, plan.scope)
    if not scoring.ranked:
        raise LibraryError("所选范围里还没有可以分析的知识点：先处理至少一讲，或导入资料并对应到知识点")
    evidence = build_evidence(library, plan.course, scoring, plan.scope)
    exam_plan = ExamPlanStore(library).active(plan.course)
    return ReportContext(cfg, plan.course, scoring, evidence, scope_statements(scoring, evidence),
                         type_stats(library, plan.course, plan.scope.material_ids), plan=exam_plan,
                         top_n=effective_top_n(cfg.report.top_n, exam_plan))


def effective_top_n(base: int, plan: ExamPlan | None) -> int:
    """有考试方案时，排名个数至少要覆盖各题型的题数：每种题型取 题数 × 1.5（最多 10 个，没写题数算 3 个）。"""
    if plan is None or not plan.question_types:
        return base
    wanted = sum(min(math.ceil(item.count * 1.5), 10) if item.count else 3 for item in plan.question_types)
    return min(max(base, wanted), MAX_TOP_N)


# ---------- 各模型排名 ----------


@dataclass
class _RankTask:
    """一个模型排名的结果（在线程里只调用模型，失败也带回主线程处理）。"""

    name: str
    profile: ModelProfile | None
    result: LLMResult[KPRanking] | None = None
    error: BaseException | None = None
    note: str = ""  # 输入被精简时的说明


def _rank_call(ctx: ReportContext, name: str, profile: ModelProfile, sections: list[Section]) -> _RankTask:
    """在线程里调用一次模型；异常一律带回主线程，不影响其他模型。"""
    cfg = ctx.cfg
    try:
        provider = create_provider(profile)
        settings = ctx.course.settings
        system = load_prompt("report_rank", subject=settings.subject, teaching=settings.teaching_description,
                             instructions=instructions_block(ctx.course.instructions), top_n=str(ctx.top_n),
                             exam_plan=plan_block(ctx.plan, "report"))
        ask = f"请输出最可能考的 {ctx.top_n} 个知识点。"
        assembled = assemble(sections, input_budget(profile, cfg.report.budget), profile,
                             fixed_chars=len(system) + len(ask))
        result = provider.generate_structured([TextPart(assembled.text), TextPart(ask)], KPRanking, system=system,
                                              effort=cfg.effort_for_step("report"))
    except Exception as exc:
        return _RankTask(name, profile, error=exc)
    return _RankTask(name, profile, result=result, note=trimmed_note(assembled.trimmed))


def _rank_with(ctx: ReportContext, library: Library, name: str, sections: list[Section],
               report: Report) -> ModelRun:
    """单个模型的排名（串行入口，测试与排查用）：依次调用模型、记账、整理结果。"""
    try:
        profile = ctx.cfg.profile_for_step("report", name)
    except Exception as exc:  # 档案不存在等：算这个模型失败
        report(f"{name} 排名失败：{type(exc).__name__}: {exc}")
        return ModelRun(name, error=f"{type(exc).__name__}: {exc}")
    return _finish_rank(ctx, library, report, _rank_call(ctx, name, profile, sections))


def _finish_rank(ctx: ReportContext, library: Library, report: Report, task: _RankTask) -> ModelRun:
    """在主线程记账、汇报并整理排名顺序。"""
    if task.error is not None:  # 多模型容错：一个模型失败不影响其他模型，失败原因写进报告
        if (task.profile is not None and isinstance(task.error, LLMError)
                and task.error.usage != Usage()):  # 失败前已消耗的用量仍记入费用统计
            library.log_call(None, "report", task.profile, task.error.usage, course_id=ctx.course.id)
        report(f"{task.name} 排名失败：{type(task.error).__name__}: {task.error}")
        return ModelRun(task.name, error=f"{type(task.error).__name__}: {task.error}")
    assert task.result is not None and task.profile is not None
    used = billed_profile(task.result, task.profile)
    library.log_call(None, "report", used, task.result.usage, course_id=ctx.course.id)
    valid = {item.kp.key for item in ctx.scoring.ranked}
    stats: dict[str, int] = {}
    ranking = resolve_ranking(task.result.output, valid, set(ctx.evidence.views), ctx.top_n, ctx.plan, stats)
    return ModelRun(task.name, used.model, ranking, note=task.note, demoted=stats.get("demoted", 0))


def resolve_ranking(output: KPRanking, valid_keys: set[int], valid_ids: set[str], top_n: int,
                    plan: ExamPlan | None = None, stats: dict[str, int] | None = None) -> list[RankedEntry]:
    """只保留有效且不重复的知识点（老师说不考的不在 valid_keys 里），证据编号必须存在。

    有考试方案时，题型归到方案里的题型名称（认不出的去掉，保留模型给出的首选顺序）。
    没有有效证据的候选不丢弃，而是按模型给出的顺序排到有证据的候选之后；这样只有录音、
    没有课件和资料的课程仍然能出报告（只是把没有引用的候选放在后面）。
    stats["demoted"] 记录有多少个候选因为没有有效证据被排到了后面。
    """
    with_evidence: list[RankedEntry] = []
    without_evidence: list[RankedEntry] = []
    seen: set[int] = set()
    for item in output.ranking:
        key = parse_key(item.kp)
        if key not in valid_keys or key in seen:
            continue
        seen.add(key)
        ids = [eid for eid in dict.fromkeys(normalize_id(text) for text in item.evidence) if eid in valid_ids]
        types = [t.strip() for t in item.question_types if t.strip()]
        if plan is not None:
            types = plan_types(plan, types, keep_order=True) if plan.question_types else types
        entry = RankedEntry(key, item.reason.strip(), types, ids)
        (with_evidence if ids else without_evidence).append(entry)
    if stats is not None:
        stats["demoted"] = len(without_evidence)
    return (with_evidence + without_evidence)[:top_n]


def normalize_id(text: str) -> str:
    match = _EVIDENCE_ID.match(text or "")
    return f"{match.group(1).upper()}{int(match.group(2))}" if match else ""


def borda(rankings: dict[str, list[int]], top_n: int, tiebreak: dict[int, float]) -> list[tuple[int, int]]:
    """Borda 计数：每个模型的第 1 名得 top_n 分，第 2 名得 top_n − 1 分……同分按程序参考分、再按编号。"""
    points: dict[int, int] = {}
    for keys in rankings.values():
        for position, key in enumerate(keys[:top_n]):
            points[key] = points.get(key, 0) + top_n - position
    return sorted(points.items(), key=lambda kv: (-kv[1], -tiebreak.get(kv[0], 0), kv[0]))


# ---------- 拼装 ----------


def assemble_report(ctx: ReportContext, plan: ReportPlan, runs: Sequence[ModelRun], entries: dict[int, EntryView],
                    warnings: Sequence[str]) -> dict[str, Any]:
    by_key = ctx.scoring.by_key()
    result = {
        "version": REPORT_VERSION,
        "course": ctx.course.name,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "models": [{"profile": run.name, "model": run.model, "error": run.error, "note": run.note} for run in runs],
        "scope": {"lectures": plan.lecture_seqs, "materials": plan.material_titles},
        "points": [_point(ctx, by_key[key], position, entries[key])
                   for position, (key, _) in enumerate(ctx.consensus, start=1) if key in entries],
        "excluded": [{"key": item.kp.key, "name": item.kp.name} for item in ctx.scoring.excluded],
        "warnings": list(warnings),
    }
    if ctx.plan is not None and ctx.plan.question_types:
        result.update(plan_sections(ctx.plan, result["points"], ctx.scoring))
    return result


def plan_sections(plan: ExamPlan, points: list[dict[str, Any]], scoring: Scoring) -> dict[str, Any]:
    """version 3：题型分值表、答题要求，以及按题型分组（每个考点归到它最可能的题型，组内保持共识顺序）。

    groups 里的 candidates 是当前范围里还没进入报告、笔记标注为这种题型的知识点数；
    assigned_elsewhere 是已进入报告、但归到别的题型组的同题型知识点数。两者供页面说明空组原因。
    """
    names = plan.type_names()
    in_report = {point.get("key") for point in points}
    # candidates：还没进本次报告的候选；assigned_elsewhere：已在报告里、但归到别的题型组的考点。
    # 两者分开统计，避免把「报告第 1 名」说成「没排进前 N 个」。
    candidate_counts = Counter(name for item in scoring.ranked
                               if item.kp.key not in in_report for name in item.types)
    elsewhere_counts = Counter(name for item in scoring.ranked
                               if item.kp.key in in_report for name in item.types)
    groups: dict[str, list[int]] = {name: [] for name in names}
    groups[OTHER_GROUP] = []
    for point in points:
        group = next((t for t in point["types"] if t in groups), OTHER_GROUP)
        point["group"] = group
        groups[group].append(point["rank"])
    table = [{"name": t.name, "count": t.count, "points_each": t.points_each, "total_points": t.total_points,
              "share": t.share, "note": t.note} for t in plan.question_types]
    return {
        "version": PLAN_REPORT_VERSION,
        "plan_table": table,
        "plan_form": plan.exam_form,
        "answer_rules": [{"type": r.question_type, "text": r.text} for r in plan.answer_rules],
        "groups": [{"type": name, "ranks": ranks,
                    "candidates": candidate_counts.get(name, 0) if name != OTHER_GROUP else 0,
                    "assigned_elsewhere": elsewhere_counts.get(name, 0) if name != OTHER_GROUP else 0}
                   for name, ranks in groups.items() if ranks or name != OTHER_GROUP],
    }


def _point(ctx: ReportContext, item: KPScore, position: int, entry: EntryView) -> dict[str, Any]:
    """报告里的一个考点：只有结论（名称、星级、可能题型、要点），不带理由和证据。
    有考试方案时，模型没给出题型的考点用笔记里按方案标注的题型。"""
    counted = Counter(t for e in ctx.entries(item.kp.key) for t in e.types)
    types = [t for t, _ in counted.most_common()]
    if ctx.plan is not None and not types:
        types = list(item.types)
    return {"rank": position, "key": item.kp.key, "name": item.kp.name, "chapter": item.kp.chapter,
            "priority": entry.priority, "types": types, "summary_md": entry.summary_md, "lectures": item.lectures}


# ---------- 保存 ----------


def save_report(library: Library, data_dir: Path, plan: ReportPlan, result: dict[str, Any]) -> tuple[int, Path]:
    """存入书库并导出 Markdown，返回（报告编号，导出文件）。"""
    store = ReportStore(library)
    title = f"考前报告 {datetime.now():%Y-%m-%d %H:%M}"
    params = {"lectures": plan.lecture_seqs, "materials": sorted(plan.scope.material_ids or []),
              "models": plan.profiles}
    report_id = store.add(plan.course, title, params, result, plan.profiles)
    path = export_report(data_dir, plan.course, store.get(report_id))
    with hold(memory_lock(data_dir, plan.course.id)):  # 不和删除、移动讲同时导出（见 locks.py）
        export_course(library, data_dir, plan.course)  # book.json 里列出新报告
    return report_id, path


# ---------- 范围 ----------


def parse_numbers(text: str | None, what: str) -> list[int]:
    """"1,2，5" → [1, 2, 5]。"""
    numbers = []
    for part in re.split(r"[,，、\s]+", (text or "").strip()):
        if not part:
            continue
        if not part.isdigit():
            raise LibraryError(f"{what}要写成用逗号分隔的数字，如 1,2,5")
        numbers.append(int(part))
    return numbers


def build_plan(
    cfg: AppConfig, library: Library, course: Course, lectures: Sequence[int] = (), tag: str = "",
    materials: Sequence[int] = (), profiles: Sequence[str] = (),
) -> ReportPlan:
    """按命令行或网页的选择确定报告范围和模型；不选表示全部讲、全部资料、[steps] report 的模型。"""
    chosen = _chosen_lectures(library, course, lectures, tag)
    by_id = {m.id: m for m in MaterialStore(library).list(course)}
    unknown = [n for n in materials if n not in by_id]
    if unknown:
        raise LibraryError(f"「{course.name}」没有这些编号的资料：{'、'.join(map(str, unknown))}")
    names = list(dict.fromkeys(profiles)) or [cfg.steps.get("report", "claude")]
    if len(names) > cfg.report.max_models:
        raise LibraryError(f"一次报告最多用 {cfg.report.max_models} 个模型")
    for name in names:
        cfg.profile_for_step("report", name)  # 档案不存在时报错
    scope = Scope(frozenset(lecture.id for lecture in chosen) if chosen is not None else None,
                  frozenset(materials) if materials else None)
    return ReportPlan(course, scope, names, [lecture.seq for lecture in chosen] if chosen is not None else [],
                      [by_id[n].title for n in materials])


def _chosen_lectures(library: Library, course: Course, lectures: Sequence[int], tag: str) -> list[Lecture] | None:
    """按讲次和标签筛选；都没给时返回 None（全部讲）。"""
    if not lectures and not tag:
        return None
    chosen = library.lectures(course)
    if lectures:
        missing = sorted(set(lectures) - {lecture.seq for lecture in chosen})
        if missing:
            raise LibraryError(f"「{course.name}」没有第 {'、'.join(map(str, missing))} 讲")
        chosen = [lecture for lecture in chosen if lecture.seq in set(lectures)]
    if tag:
        tags = library.course_tags(course)
        chosen = [lecture for lecture in chosen if tag.strip() in tags.get(lecture.id, [])]
        if not chosen:
            raise LibraryError(f"没有带标签「{tag.strip()}」的讲")
    return chosen
