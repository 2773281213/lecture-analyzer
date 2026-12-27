"""考前报告：直接给出判断后的知识点本身（M4 修订：分析结果只给结论，不给推断过程）。

- 判断在后台进行：各模型按程序整理的材料分别排名（只用编号引用证据，由代码校验）→ Borda 计数取共识；
  理由、分数、名次和证据都不写进报告。
- 报告里每个考点只有：名称、星级（与课程页、总复习同一规则）、可能题型、知识点要点（中文）。要点取自总复习：
  生成报告时先更新这些考点所在章节的复习讲义（没变的章节不重新生成），再把要点复制进报告保存，
  之后总复习更新不影响已生成的报告。正文默认是总复习里的完整要点，可切到考前速记视图。
- 考点数不超过 top_n：Borda 取的是各模型结果的并集，再由报告这边截到 top_n，篇幅不随模型数膨胀。
- 可能题型按名次加权合并（模型给的第 1 个权重 2、第 2 个权重 1，其后不计），最多 2 个，避免通用小题型
  压过各模型的首选。
- 考前速记（v0.7）：再调用一次模型，把每个考点的要点提炼成 3–4 条速记（brief_md），页面顶栏可在「详细｜速记」
  之间整页切换（默认详细），导出分详细 / 速记 / 速记 + 详细三种；失败不影响报告，正文回退到完整要点。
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
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from ..books import export_course, export_report
from ..config import AppConfig
from ..exam_plans import (
    ExamPlan, ExamPlanStore, normalize_plan_types, percent_units, plan_block, plan_with_effective_rules,
)
from ..knowledge import CourseMemory
from ..library import Course, Lecture, Library, LibraryError
from ..llm import (
    HarnessChannel, LLMError, LLMResult, ModelProfile, TextPart, Usage, billed_profile, create_provider,
)
from ..locks import hold, memory_lock
from ..materials import MaterialStore
from ..parallel import STOP_MESSAGE, ParallelStopped, run_ordered
from ..prompts import load_prompt
from ..reports import ReportStore
from ..schemas import KPRanking, ReportBrief
from ..textnorm import strip_citations
from .allocation import Allocation, AllocRules, hamilton
from .extract import instructions_block
from .integrate import parse_key
from .materials import ensure_mapped, stale_materials
from .memory import Item, Section, assemble, input_budget, snippet, trimmed_note
from .report_input import Evidence, build_evidence, rank_sections, scope_statements, type_stats
from .report_render import demote_body_headings
from .review import CourseMaterial, EntryView, kp_priority_of, update_review_for
from .review_types import course_allocation, course_allocation_rules, course_chapters
from .scoring import KPScore, Scope, Scoring, plan_types, score_course

Report = Callable[[str], None]
REPORT_VERSION = 2  # 1：M3 的旧版报告（排名、理由、证据、叙述）；2：只给知识点本身
PLAN_REPORT_VERSION = 3  # 有考试方案时：在 2 的基础上按题型分组，附题型分值表和答题要求
MAX_TOP_N = 40  # 按题数放大后的排名个数上限
OTHER_GROUP = "其他考点"
MAX_POINT_TYPES = 2  # 每个考点最多写几种可能题型
_TYPE_WEIGHTS = (2, 1)  # 模型给的第 1、第 2 个题型的权重，其后的题型不计
BRIEF_HEADING_LEVEL = 4  # 考前速记里的正文标题压到这一级（分组模式下考点标题是 3 级）
BRIEF_KEEP_CHARS = 120  # 输入超预算时，每个考点保留的要点字数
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
    foreign: int = 0  # 引用了别的知识点的证据、已忽略的个数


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
    consensus: list[tuple[int, int]] = field(default_factory=list)  # （K 编号，共识分/票）
    plan: ExamPlan | None = None  # 已确认的考试方案
    top_n: int = 15  # 每个模型排出前几个（有方案时按题数放大）
    rules: AllocRules | None = None  # 分配规则（章节分布/互斥等，阶段 D 用）
    allocation: Allocation | None = None  # 规则生效时的全课分配（互斥 owner 等）
    scope: Scope = field(default_factory=Scope)
    scope_chapters: tuple[str, ...] | None = None  # 所选讲次覆盖的章节（None=全部讲）
    scope_local: bool = False  # 所选讲次只覆盖部分章节（局部报告）
    chapter_distribution: dict[str, Any] | None = None
    point_meta: dict[int, dict[str, Any]] = field(default_factory=dict)
    distribution_warnings: list[str] = field(default_factory=list)
    full_priorities: dict[int, int] = field(default_factory=dict)  # 全课最终星级（跨讲排除也要排除）
    # 排名候选与报告输出分开：分布生效时只过滤交给模型的候选/材料，最终报告仍用 scoring.excluded
    ranking_scoring: Scoring | None = None
    ranking_evidence: Evidence | None = None
    ranking_statements: list[dict[str, Any]] | None = None

    def qualified_items(self) -> list[KPScore]:
        """M9：所选讲次有出现记录 ∧ 范围内未排除（scoring.ranked）∧ 全课最终星级 > 0。"""
        return [item for item in self.scoring.ranked
                if item.kp.appearances and self.full_priorities.get(item.kp.key, 1) > 0]

    def qualified_keys(self) -> set[int]:
        return {item.kp.key for item in self.qualified_items()}

    def use_runs(self, runs: Sequence[ModelRun]) -> None:
        """记下成功的模型，算共识；没有一个模型成功时报错。

        - 没有章节分布规则时：共识截断到 top_n（旧行为，borda 返回并集后不截断会随模型数膨胀）；
        - 章节分布生效时：保留未截断的共识并集，后接范围内未上榜的合格点（在所选讲次有出现记录、
          priority>0、未被排除），按 hamilton(top_n, w) 的组目标选点（每组先覆盖不同章，再补满；
          供给不足时其余组顺延补位并记偏差），最终展示顺序保持共识优先。
        """
        self.runs = [run for run in runs if not run.error]
        if not self.runs:
            raise LLMError("所有模型都没能给出排名：" + "；".join(f"{run.name}：{run.error}" for run in runs))
        rankings = {run.name: [entry.key for entry in run.ranking] for run in self.runs}
        tiebreak = {item.kp.key: item.score for item in self.scoring.ranked}
        full = borda(rankings, self.top_n, tiebreak)
        if not full:
            raise LLMError("模型没有给出所选范围里的有效考点：请换一个模型重新生成，或检查所选的讲和资料范围")
        if self._distribution_active():
            self._select_with_distribution(full)
        else:
            self.consensus = full[: self.top_n]

    def _distribution_active(self) -> bool:
        return bool(self.rules is not None and self.rules.active and self.rules.groups and self.plan is not None)

    def _select_with_distribution(self, full: list[tuple[int, int]]) -> None:
        """章节分布生效时的报告选点：共识优先 + 合格点补位 + 组目标覆盖/补满/顺延。"""
        qualified_items = self.qualified_items()
        qualified = {item.kp.key: item for item in qualified_items}
        chapter_of = {key: (item.kp.chapter or "未分章节") for key, item in qualified.items()}
        is_local = self.scope_local
        scope_set = set(self.scope_chapters or ())
        active_groups: list[tuple[str, tuple[str, ...], float]] = []
        for group in self.rules.groups:
            if is_local:
                chapters = tuple(c for c in group.chapters
                                 if self.scope_chapters is None or c in scope_set)
                if not chapters:
                    continue  # 只有局部报告才删除与范围无交集的组；全课保留零供给组
            else:
                chapters = tuple(group.chapters)
            active_groups.append((group.label, chapters, float(group.percent)))
        if not active_groups:
            self.distribution_warnings.append("章节分布未生效原因导致无法按组选点，使用共识前 N 个")
            self.consensus = [(key, score) for key, score in full if key in qualified][: self.top_n]
            return

        total_percent = sum(percent for _, _, percent in active_groups) or 1.0
        normalized = [
            (label, chapters, round(percent / total_percent * 100.0, 2) if is_local else percent)
            for label, chapters, percent in active_groups
        ]
        targets = hamilton(self.top_n, [percent_units(percent) for _, _, percent in active_groups])
        group_of_chapter: dict[str, int] = {}
        for index, (_label, chapters, _percent) in enumerate(normalized):
            for chapter in chapters:
                group_of_chapter.setdefault(chapter, index)

        # 候选池：未截断的共识并集（按共识顺序）→ 本次范围内未上榜的合格点（按 scoring.ranked 顺序）
        pool: list[tuple[int, str, int]] = []
        seen_consensus: set[int] = set()
        for key, score in full:
            if key in qualified and key not in seen_consensus:
                seen_consensus.add(key)
                pool.append((key, "consensus", score))
        for item in qualified_items:
            key = item.kp.key
            if key not in seen_consensus:
                pool.append((key, "coverage_fill", 0))
        votes = {key: sum(1 for run in self.runs if any(entry.key == key for entry in run.ranking))
                 for key in qualified}

        by_group: dict[int, list[tuple[int, str, int]]] = {i: [] for i in range(len(normalized))}
        for entry in pool:
            group_index = group_of_chapter.get(chapter_of.get(entry[0], ""))
            if group_index is not None:
                by_group[group_index].append(entry)

        selected: dict[int, tuple[int, str, int]] = {}  # key -> (group_index, source, score)
        for group_index, candidates in by_group.items():
            limit = targets[group_index]
            chosen: list[tuple[int, str, int]] = []
            covered: set[str] = set()
            for entry in candidates:  # 先按候选顺序给不同章各取 1 个（覆盖）
                if len(chosen) >= limit:
                    break
                chapter = chapter_of.get(entry[0], "")
                if chapter in covered:
                    continue
                covered.add(chapter)
                chosen.append(entry)
            for entry in candidates:  # 再按顺序补满
                if len(chosen) >= limit:
                    break
                if entry not in chosen:
                    chosen.append(entry)
            for entry in chosen:
                selected[entry[0]] = (group_index, entry[1], entry[2])
        # 某组供给不足：顺延补位分两轮——先按池顺序给尚未覆盖的章各取 1 个（避免缺额全落回已覆盖章），再按池顺序补满
        if len(selected) < self.top_n:
            covered_now = {chapter_of.get(key, "") for key in selected}
            for entry in pool:
                if len(selected) >= self.top_n:
                    break
                if entry[0] in selected:
                    continue
                group_index = group_of_chapter.get(chapter_of.get(entry[0], ""))
                if group_index is None:
                    continue
                chapter = chapter_of.get(entry[0], "")
                if chapter in covered_now:
                    continue
                selected[entry[0]] = (group_index, entry[1], entry[2])
                covered_now.add(chapter)
            for entry in pool:
                if len(selected) >= self.top_n:
                    break
                if entry[0] in selected:
                    continue
                group_index = group_of_chapter.get(chapter_of.get(entry[0], ""))
                if group_index is None:
                    continue
                selected[entry[0]] = (group_index, entry[1], entry[2])

        ordered = [entry for entry in pool if entry[0] in selected]
        self.consensus = [(key, score if source == "consensus" else 0) for key, source, score in ordered]
        self.point_meta = {
            key: {
                "selection_source": source,
                "votes": votes.get(key, 0) if source == "consensus" else 0,
            }
            for key, source, score in ordered
        }
        group_actual = [0] * len(normalized)
        chapter_counts: dict[str, int] = {}
        for key, (group_index, _source, _score) in selected.items():
            group_actual[group_index] += 1
            chapter = chapter_of.get(key, "")
            chapter_counts[chapter] = chapter_counts.get(chapter, 0) + 1
        uncovered = [chapter for _label, chapters, _percent in normalized
                     for chapter in chapters if chapter_counts.get(chapter, 0) == 0]
        fill_count = sum(1 for key, (_, source, _) in selected.items() if source == "coverage_fill")
        group_gaps = [max(targets[i] - group_actual[i], 0) for i in range(len(normalized))]
        group_accepted = [max(group_actual[i] - targets[i], 0) for i in range(len(normalized))]
        accepted_total = sum(group_accepted)
        unfilled = max(0, self.top_n - len(selected))
        group_notes: list[str] = []
        for index, (label, chapters, _percent) in enumerate(normalized):
            target, actual = targets[index], group_actual[index]
            notes: list[str] = []
            if group_gaps[index]:
                notes.append(f"供给不足，缺口 {group_gaps[index]} 个")
            elif group_accepted[index]:
                notes.append(f"承接其他组顺延补位 {group_accepted[index]} 个")
            missing_chapters = [chapter for chapter in chapters if chapter_counts.get(chapter, 0) == 0]
            if missing_chapters:
                notes.append("未覆盖：" + "、".join(missing_chapters))
            group_notes.append("；".join(notes))
        warnings: list[str] = []
        if is_local:
            warnings.append("局部报告：所选讲次只覆盖部分章节，章节分布按与范围相交的组重新归一")
        for index, (label, _chapters, _percent) in enumerate(normalized):
            if group_notes[index]:
                warnings.append(f"「{label}」组目标 {targets[index]} 个、实际 {group_actual[index]} 个"
                                f"（{group_notes[index]}）")
        if accepted_total or unfilled or any(group_gaps):
            warnings.append(f"章节分布顺延：承接 {accepted_total} 个、未补足 {unfilled} 个")
        self.distribution_warnings = warnings
        self.chapter_distribution = {
            "ratio_note": "按复习主项数近似卷面分布",
            "is_local": is_local,
            "groups": [
                {"label": label, "chapters": list(chapters), "percent": percent,
                 "target": targets[index], "actual": group_actual[index],
                 "gap": group_gaps[index], "accepted": group_accepted[index],
                 "note": group_notes[index]}
                for index, (label, chapters, percent) in enumerate(normalized)
            ],
            "accepted": accepted_total,
            "unfilled": unfilled,
            "uncovered": uncovered,
            "fill_count": fill_count,
        }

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
    rank_scoring = ctx.ranking_scoring or ctx.scoring
    rank_evidence = ctx.ranking_evidence if ctx.ranking_evidence is not None else ctx.evidence
    rank_statements = ctx.ranking_statements if ctx.ranking_statements is not None else ctx.statements
    sections = rank_sections(rank_scoring, rank_evidence, rank_statements, ctx.stats)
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
    warnings = _ranking_warnings(runs) + list(ctx.distribution_warnings)
    try:
        entries = update_review_for(cfg, library, plan.course, [key for key, _ in ctx.consensus], report, stop=stop)
    except ParallelStopped:  # 暂停或取消：不再整理要点，也不出半份报告
        raise
    except Exception as exc:  # 要点只是没能整理成复习讲义：照常出报告，暂用各讲笔记原文
        report(f"更新讲义失败：{type(exc).__name__}: {exc}")
        warnings.append(f"知识点要点没能整理成复习讲义，暂用各讲笔记原文：{type(exc).__name__}: {exc}")
        entries = update_review_for(cfg, library, plan.course, [key for key, _ in ctx.consensus], report,
                                    generate=False)
    stale = stale_materials(library, plan.course)
    if stale:
        warnings.append("这些资料的题目还没对应到知识点，没有参与分析：" + "、".join(m.title for m in stale))
    briefs = _distill_report_briefs(ctx, library, entries, warnings, report, stop=stop)
    return assemble_report(ctx, plan, runs, entries, warnings, briefs=briefs)


def _ranking_warnings(runs: Sequence[ModelRun]) -> list[str]:
    """各模型排名的失败、降级与越界证据提醒。"""
    warnings = [f"{run.name} 没有给出排名：{run.error}" for run in runs if run.error]
    warnings += [f"{run.name} 有 {run.demoted} 个候选考点没给出有效证据，已排在它的排名末尾"
                 for run in runs if run.demoted]
    warnings += [f"{run.name} 有 {run.foreign} 个证据编号不属于所引用的知识点，已忽略"
                 for run in runs if run.foreign]
    return warnings


def prepare_context(cfg: AppConfig, library: Library, plan: ReportPlan) -> ReportContext:
    scoring = score_course(library, plan.course, cfg.scoring, plan.scope)
    if not scoring.ranked:
        raise LibraryError("所选范围里还没有可以分析的知识点：先处理至少一讲，或导入资料并对应到知识点")
    evidence = build_evidence(library, plan.course, scoring, plan.scope)
    raw_plan = clean_exam_plan(ExamPlanStore(library).active(plan.course))
    rules = course_allocation_rules(library, plan.course, raw_plan) if raw_plan is not None else None
    exam_plan = plan_with_effective_rules(raw_plan, rules)
    allocation = course_allocation(library, plan.course) if (rules is not None and rules.active) else None
    full_material = CourseMaterial(library, plan.course)
    full_priorities = {kp.key: kp_priority_of(full_material, kp) for kp in full_material.tree}
    scope_chapters: tuple[str, ...] | None = None
    scope_local = False
    if exam_plan is not None and plan.scope.lecture_ids is not None:
        all_chapters = course_chapters(library, plan.course)
        tree = CourseMemory(library).tree(plan.course)
        covered = {
            (kp.chapter or "未分章节") for kp in tree
            if any(plan.scope.has_lecture(appearance.lecture_id) for appearance in kp.appearances)
        }
        scope_chapters = tuple(chapter for chapter in all_chapters if chapter in covered)
        scope_local = set(scope_chapters) != set(all_chapters)
    ctx = ReportContext(cfg, plan.course, scoring, evidence, scope_statements(scoring, evidence),
                        type_stats(library, plan.course, plan.scope.material_ids), plan=exam_plan,
                        top_n=effective_top_n(cfg.report.top_n, exam_plan), rules=rules, allocation=allocation,
                        scope=plan.scope, scope_chapters=scope_chapters, scope_local=scope_local,
                        full_priorities=full_priorities)
    if ctx._distribution_active():
        # C：分布生效时排名前就按 M9 资格集合准备候选；不把不合格点（含标注不考的）发进排名请求。
        # P2：只替换排名用的评分/材料，ctx.scoring 保持原范围评分，报告末尾仍输出明确不考清单。
        # Q1：排名证据从原证据按合格点过滤，保留原编号，避免发给模型的编号与校验证据错位。
        qualified = ctx.qualified_items()
        if not qualified:
            raise LibraryError("所选范围里没有符合当前考试方案分配资格的合格知识点：请调整所选的讲或资料范围后再试")
        qualified_keys = {item.kp.key for item in qualified}
        ctx.ranking_scoring = replace(ctx.scoring, ranked=qualified, excluded=[])
        ctx.ranking_evidence = _filter_evidence(ctx.evidence, qualified_keys)
        ctx.ranking_statements = scope_statements(ctx.ranking_scoring, ctx.ranking_evidence)
    return ctx


def _filter_evidence(evidence: Evidence, keys: set[int]) -> Evidence:
    """按知识点集合过滤证据：只删只属于不合格点的编号，保留原编号及多知识点共用证据。"""
    owners: dict[str, set[int]] = {}
    for key, numbers in evidence.by_kp.items():
        for number in numbers:
            owners.setdefault(number, set()).add(key)
    keep = {number for number, own in owners.items() if own & keys}
    return Evidence(
        views={number: view for number, view in evidence.views.items() if number in keep},
        by_kp={key: [number for number in numbers if number in keep]
               for key, numbers in evidence.by_kp.items() if key in keys},
        item_ids={item_id: number for item_id, number in evidence.item_ids.items() if number in keep},
        page_ids={ref: number for ref, number in evidence.page_ids.items() if number in keep},
    )


def clean_exam_plan(plan: ExamPlan | None) -> ExamPlan | None:
    """把方案题型归一到正式名称（见 normalize_plan_types）；方案整个为空时按无方案处理。

    空白「其他」行会让 effective_top_n 按「每种题型算 3 个」虚增排名个数，也会让所有考点的可能题型变成「其他」；
    名称还写着「其他」、题型代码有效的行则是用户真实选中的题型，要还原成「名词解释/填空题/选择题」。
    归一后即使没有有效题型，方案里的考试范围、「不考」说明和答题要求仍要交给排名模型，所以方案保留；
    没有题型时 effective_top_n 不放大、assemble_report 也不按题型分组（两处都判断 question_types）。
    """
    if plan is None:
        return None
    plan = normalize_plan_types(plan)
    return None if plan.is_empty else plan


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
    # M9：章节分布生效时，共识候选与补位候选共用同一资格集合
    if ctx._distribution_active():
        valid = ctx.qualified_keys()
    stats: dict[str, int] = {}
    evidence = ctx.ranking_evidence if ctx.ranking_evidence is not None else ctx.evidence
    ranking = resolve_ranking(
        task.result.output, valid, ctx.top_n, evidence=evidence, plan=ctx.plan, stats=stats
    )
    return ModelRun(task.name, used.model, ranking, note=task.note, demoted=stats.get("demoted", 0),
                    foreign=stats.get("foreign", 0))


def resolve_ranking(output: KPRanking, valid_keys: set[int], top_n: int, *, evidence: Evidence,
                    plan: ExamPlan | None = None, stats: dict[str, int] | None = None) -> list[RankedEntry]:
    """只保留有效且不重复的知识点（老师说不考的不在 valid_keys 里），证据编号必须属于这个知识点。

    有考试方案时，题型归到方案里的题型名称（认不出的去掉，保留模型给出的首选顺序）。
    没有有效证据的候选不丢弃，而是按模型给出的顺序排到有证据的候选之后；这样只有录音、
    没有课件和资料的课程仍然能出报告（只是把没有引用的候选放在后面）。
    stats["demoted"] 记录有多少个候选因为没有有效证据被排到了后面；stats["foreign"] 记录模型
    引用了别的知识点（或没有挂到任何知识点）的证据编号个数，这些编号会被忽略。
    """
    with_evidence: list[RankedEntry] = []
    without_evidence: list[RankedEntry] = []
    seen: set[int] = set()
    foreign = 0
    for item in output.ranking:
        key = parse_key(item.kp)
        if key not in valid_keys or key in seen:
            continue
        seen.add(key)
        owned = set(evidence.of(key))
        candidates = [eid for eid in dict.fromkeys(normalize_id(text) for text in item.evidence)
                      if eid in evidence.views]
        ids = [eid for eid in candidates if eid in owned]
        foreign += sum(1 for eid in candidates if eid not in owned)
        types = [t.strip() for t in item.question_types if t.strip()]
        if plan is not None:
            types = plan_types(plan, types, keep_order=True) if plan.question_types else types
        entry = RankedEntry(key, item.reason.strip(), types, ids)
        (with_evidence if ids else without_evidence).append(entry)
    if stats is not None:
        stats["demoted"] = len(without_evidence)
        stats["foreign"] = foreign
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


# ---------- 考前速记 ----------


def _distill_report_briefs(ctx: ReportContext, library: Library, entries: dict[int, EntryView],
                           warnings: list[str], report: Report = print,
                           stop: Callable[[], bool] | None = None) -> dict[int, str]:
    """把本次报告各考点的要点提炼成 3–4 条考前速记（一次结构化调用），返回 {K 编号: 速记}。

    复用 [steps] review 的档案和推理强度（不用另加配置项），用量记到步骤 report。
    任何异常（暂停、取消等停止信号除外）都不能让报告失败：写一条 warning 并返回空字典，
    正文回退到完整要点；个别考点漏写时那一个考点的速记留空。
    """
    profile: ModelProfile | HarnessChannel | None = None
    try:
        if stop is not None and stop():
            raise ParallelStopped(STOP_MESSAGE)
        sections = brief_sections(ctx, entries)
        if not sections:
            return {}
        profile = ctx.cfg.profile_for_step("review")
        settings = ctx.course.settings
        system = load_prompt("report_brief", subject=settings.subject, teaching=settings.teaching_description)
        ask = f"请为这 {len(sections)} 个考点写出考前速记。"
        assembled = assemble(sections, input_budget(profile, ctx.cfg.report.budget), profile,
                             fixed_chars=len(system) + len(ask))
        report(f"正在提炼 {len(sections)} 个考点的考前速记…{trimmed_note(assembled.trimmed)}")
        provider = create_provider(profile)
        result = provider.generate_structured([TextPart(assembled.text), TextPart(ask)], ReportBrief,
                                              system=system, effort=ctx.cfg.effort_for_step("review"))
        used = billed_profile(result, profile)
        library.log_call(None, "report", used, result.usage, course_id=ctx.course.id)
        return clean_briefs(ctx, entries, result.output)
    except ParallelStopped:  # 暂停或取消：不再发请求，也不出半份报告
        raise
    except Exception as exc:  # 速记只是锦上添花：失败照常出报告，正文用完整要点
        if profile is not None and isinstance(exc, LLMError) and exc.usage != Usage():
            library.log_call(None, "report", profile, exc.usage, course_id=ctx.course.id)
        report(f"考前速记没能生成：{type(exc).__name__}: {exc}")
        warnings.append("考前速记没能生成，已保留完整要点")
        return {}


def brief_items(ctx: ReportContext, entries: dict[int, EntryView]) -> list[tuple[int, EntryView, KPScore]]:
    """本次速记输入里的考点（共识顺序）：只含既在共识里、又拿到复习条目的 K。"""
    by_key = ctx.scoring.by_key()
    return [(key, entries[key], by_key[key]) for key, _score in ctx.consensus
            if key in entries and key in by_key]


def brief_sections(ctx: ReportContext, entries: dict[int, EntryView]) -> list[Section]:
    """每个考点一段：标题行写编号、名称、首选题型、星级，正文是它在总复习里的完整要点。

    输入超出预算时按共识顺序从后往前裁剪（名次靠后的考点先只留要点开头）。
    """
    sections: list[Section] = []
    for position, (key, entry, item) in enumerate(brief_items(ctx, entries), start=1):
        types = point_types(ctx, item)
        head = "｜".join([f"[K{key}] {item.kp.name}", types[0] if types else "题型未定",
                          "★" * entry.priority if entry.priority else "一般"])
        text = entry.summary_md.strip()
        sections.append(Section(head, [Item(text, snippet(text, BRIEF_KEEP_CHARS), keep=0)],
                                trim_rank=-position))  # 名次越靠后越先裁剪
    return sections


def clean_briefs(ctx: ReportContext, entries: dict[int, EntryView], output: ReportBrief) -> dict[int, str]:
    """只接受输入里存在的 K 编号；去掉引用编号，并把正文标题压到考点标题的下一级。"""
    allowed = {key for key, _entry, _item in brief_items(ctx, entries)}
    labels = set(getattr(ctx.evidence, "views", {}) or {})
    briefs: dict[int, str] = {}
    for item in output.items:
        key = parse_key(item.kp)
        text = (item.brief_md or "").strip()
        if key not in allowed or key in briefs or not text:
            continue
        briefs[key] = demote_body_headings(strip_citations(text, labels), BRIEF_HEADING_LEVEL)
    return briefs


# ---------- 拼装 ----------


def assemble_report(ctx: ReportContext, plan: ReportPlan, runs: Sequence[ModelRun], entries: dict[int, EntryView],
                    warnings: Sequence[str], briefs: dict[int, str] | None = None) -> dict[str, Any]:
    """拼装报告；briefs 是考前速记（{K 编号: 速记}），没有速记的考点 brief_md 为空字符串。"""
    by_key = ctx.scoring.by_key()
    result = {
        "version": REPORT_VERSION,
        "course": ctx.course.name,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "models": [{"profile": run.name, "model": run.model, "error": run.error, "note": run.note} for run in runs],
        "scope": {"lectures": plan.lecture_seqs, "materials": plan.material_titles},
        # 先过滤掉没有条目的共识项再编号：旧数据里缺条目时不能留下 1 → 13 这样的跳号
        "points": [_point(ctx, by_key[key], position, entries[key], briefs)
                   for position, key in enumerate(
                       (key for key, _score in ctx.consensus if key in entries), start=1)],
        "excluded": [{"key": item.kp.key, "name": item.kp.name} for item in ctx.scoring.excluded],
        "warnings": list(warnings),
    }
    if ctx.plan is not None and ctx.plan.question_types:
        result.update(plan_sections(ctx.plan, result["points"], ctx.ranking_scoring or ctx.scoring))
    if ctx.chapter_distribution is not None:
        result["chapter_distribution"] = ctx.chapter_distribution
    return result


def plan_sections(plan: ExamPlan, points: list[dict[str, Any]], scoring: Scoring) -> dict[str, Any]:
    """version 3：题型分值表、答题要求，以及按题型分组（每个考点归到它最可能考的题型，组内保持共识顺序）。

    groups 里的 candidates 是当前范围里还没进入报告、笔记标注为这种题型的知识点数；
    assigned_elsewhere 是已进入报告、但归到别的题型组的同题型知识点数。两者供页面说明空组原因。
    旧版本留下的空白「其他」行先清理掉、名称还是「其他」的行还原成正式题型名，不写进分值表，也不建空组。
    """
    plan = normalize_plan_types(plan)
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


def merge_point_types(lists: Sequence[Sequence[str]]) -> list[str]:
    """按名次加权合并各模型给的题型：第 1 个权重 2、第 2 个权重 1，其后不计。

    同分时保持首次出现的先后（sorted 是稳定排序），最多保留 MAX_POINT_TYPES 个。
    单模型时结果就是它自己的首选顺序，考点不会被并到别的题型组里。
    """
    order: list[str] = []
    scores: dict[str, int] = {}
    for types in lists:
        seen: list[str] = []
        for name in types:
            text = (name or "").strip()
            if text and text not in seen:
                seen.append(text)
        for position, name in enumerate(seen[: len(_TYPE_WEIGHTS)]):
            if name not in scores:
                order.append(name)
                scores[name] = 0
            scores[name] += _TYPE_WEIGHTS[position]
    return sorted(order, key=lambda name: -scores[name])[:MAX_POINT_TYPES]


def point_types(ctx: ReportContext, item: KPScore) -> list[str]:
    """一个考点的可能题型：各模型给的题型按名次加权合并；模型都没给时用笔记里按方案标注的题型。

    M8：互斥生效时在合并与笔记回退之后定最终题型——有分配 owner 用 owner，否则取合并结果的首个方案题型，截为 1 个。
    """
    types = merge_point_types([entry.types for entry in ctx.entries(item.kp.key)])
    if not types and ctx.plan is not None:
        types = list(item.types)
    if ctx.rules is not None and ctx.rules.active and ctx.rules.exclusive:
        owner = ctx.allocation.owner.get(item.kp.key) if ctx.allocation is not None else None
        if owner:
            return [owner]
        return types[:1]
    return types


def _point(ctx: ReportContext, item: KPScore, position: int, entry: EntryView,
           briefs: dict[int, str] | None = None) -> dict[str, Any]:
    """报告里的一个考点：只有结论（名称、星级、可能题型、要点），不带理由和证据。

    有考试方案时，模型没给出题型的考点用笔记里按方案标注的题型；brief_md 是考前速记，没有时为空。
    章节分布生效时附带选点来源与票数；程序补位的考点 selection_source=coverage_fill、票数 0、理由固定。
    """
    point = {"rank": position, "key": item.kp.key, "name": item.kp.name, "chapter": item.kp.chapter,
             "priority": entry.priority, "types": point_types(ctx, item), "summary_md": entry.summary_md,
             "lectures": item.lectures, "brief_md": (briefs or {}).get(item.kp.key, "")}
    if ctx.chapter_distribution is not None:
        meta = ctx.point_meta.get(item.kp.key, {})
        source = meta.get("selection_source", "consensus")
        point["selection_source"] = source
        point["votes"] = meta.get("votes", 0)
        if source == "coverage_fill":
            point["reason"] = "按考试方案章节分布补位"
    return point


# ---------- 保存 ----------


def save_report(library: Library, data_dir: Path, plan: ReportPlan, result: dict[str, Any]) -> tuple[int, Path]:
    """存入书库并导出 Markdown，返回（报告编号，导出文件）。"""
    store = ReportStore(library)
    title = f"考前报告 {datetime.now():%Y-%m-%d %H:%M}"
    params = {"lectures": plan.lecture_seqs, "materials": sorted(plan.scope.material_ids or []),
              "models": plan.profiles}
    report_id = store.add(plan.course, title, params, result, plan.profiles)
    with hold(memory_lock(data_dir, plan.course.id)):  # 不和删除、移动讲、改课名同时导出（见 locks.py）
        course = library.course_by_id(plan.course.id)  # 写报告要好几分钟，中途可能改过名
        path = export_report(data_dir, course, store.get(report_id))
        export_course(library, data_dir, course)  # book.json 里列出新报告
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
