"""总复习（按题型）：把一门课的知识点按题型归类，再按题型整理答题内容。

模式二与模式一（按章节）共用同一份材料与评分：
- 先给全课知识点分题型：模型通读全课综合判断一次，再按重要程度和名额取舍（见 type_judgement）；
  还没有综合判断过的课，照旧用笔记里的标注和旧版归类结果显示，更新时才重新判断；
- 再按题型收集候选知识点，按重要程度和评分排序，组装成与模式一同构的模型输入（K / L / Q / E / M 编号）；
- 按题型并发调用模型生成答题内容、落库，并负责页面展示数据组装与 Markdown 渲染；
- 每种题型的存储指纹同样是材料指纹（不含内置提示词与题型格式指引），改提示词不会让全部题型一起变脏。
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from pydantic import BaseModel

from ..config import AppConfig, ScoringConfig
from ..exam_plans import (
    SCOPE_LABELS, ExamPlan, ExamPlanStore, PlanQuestionType, legacy_review_plan_block, normalize_plan_types,
    normalize_type, plan_fingerprint_text, plan_has_unconfirmed_edits, plan_with_effective_rules,
)
from ..knowledge import CourseMemory, KnowledgePoint, StoredTypeMap
from ..library import Course, Library, LibraryError
from ..llm import LLMError, TextPart, Usage, billed_profile
from ..prompts import load_prompt
from ..render import display_aliases, group_by_chapter
from ..schemas import KPTypeClassification, TypeReviewGroup
from ..textnorm import demote_headings, normalize_zh
from .allocation import (
    Allocation, AllocPoint, AllocRules, Diagnostics, TypeSlots, allocate, allocation_rules, type_slots,
)
from .extract import instructions_block, instructions_fingerprint_block
from .integrate import parse_key
from .memory import Item, Section, assemble, input_budget, snippet
from .report_render import type_brief
from .review import (
    CLASSIFY_OUTPUT_RATIO,
    CURRENT_REVIEW_FORMAT_VERSION,
    REVIEW_OUTPUT_RATIO,
    REVIEW_TITLE_LEVEL,
    BatchResult,
    CourseMaterial,
    Leveled,
    ReviewContext,
    ReviewEstimate,
    StoredChapter,
    StoredEntry,
    balanced_chunks,
    batch_note,
    call_batches,
    chapter_inputs,
    chapter_state,
    clean_review_text,
    course_material_text,
    entry_detail_lines,
    entry_sources,
    example_items,
    example_views,
    extract_numbers,
    hit_view,
    kp_line,
    kp_priority_of,
    lecture_items,
    legacy_fingerprints,
    legacy_system_prompt,
    material_items,
    merge_batches,
    ordered_quotes,
    quote_items,
    quote_view,
    review_state,
    round_estimate_cost,
    run_review_batches,
    sections_char_count,
    source_view,
    stored_entry_matches,
    strip_repeated_title,
    told_lines,
)
from .scoring import score_course
from .type_judgement import (
    MAX_TYPE_ASSIGNMENTS, StoredTypeAssignments, TypeSelection, course_facts, judged_keys, judgement_fingerprint,
    judgement_sections, judgement_system_prompt, load_judgement, match_target, resolve_judgement, select_types,
    shown_priority,
)

DEFAULT_QUESTION_TYPES: tuple[str, ...] = ("选择题", "填空题", "名词解释", "简答题", "论述题", "计算题")
_TYPE_KEYS = {"选择题": "choice", "填空题": "fill", "名词解释": "term", "简答题": "short",
              "论述题": "essay", "计算题": "calculation"}

TYPE_FORMAT_GUIDES = {
    "term": "只从输入中提取真正适合考名词解释的核心术语（若原知识点包含大段药物分类、临床应用、适应证/禁忌或多项药效/不良反应清单，一律舍弃，留给简答或选择题，不要搬进名词解释；★★★/★★ 也只需把所有适合考名词解释的术语定义写完整、不漏关键限定词）。"
            "每条术语固定按「**术语名**：1–2 句标准定义（本质属性 + 核心特征、机制或意义），**加粗**必答关键词。」排版，"
            "需要时可补充一句与相近概念的核心区别，不要单列「易错点」条目；不要自创「标准定义（可直接默写）」「要点补充」等小标题，也不要写成多点展开的简答清单；"
            "不要写成 Markdown 标题。",
    "choice": "分条整理高频考点，每条以「**考点词**：准确结论、条件或数值」展开，把判断标准和关键限定词讲清楚（不限条数）；"
              "涉及相近概念需要区分时，直接用「**概念 A 与概念 B 的区别**」写清知识差异，或用不超过 3 列的小表格对比（用表格时不再用列表重复）；"
              "不要单列「易错点」「易混/干扰」标签，不要分成多级小标题，也不要写成 Markdown 标题。",
    "fill": "分条列出最可能被挖空的关键词、数值、代表药物、菌种或部位及其完整结论（不限条数）；每条只**加粗**真正会挖空的 1–2 个词，不要整句加粗；"
            "不要单列「易错点」，不要写成 Markdown 标题。",
    "judge": "分条写清容易被偷换概念或绝对化的准确知识结论与限定条件（如范围词、因果方向、关键阈值），**加粗**核心限定词；不要单列「易错点」，不要写成 Markdown 标题。",
    "short": "按这一题型的常见设问方式与踩分顺序编号分条组织：每条以「**得分词**：详细说明」起头，把判分需要的原理、步骤、条件、关键数值与必要举例讲清楚（每条可写多句，不设条数和字数上限），"
             "开头可用 1 句点出常见问法（如「简述……的过程」「为什么……」「比较……与……」），让人一眼看出答什么；每条只讲一个子维度，尽量 1–3 句讲透，超过 3 句就拆成下一条或二级小点；"
             "各条之间不要重复，正文克制加粗，不要单列「易错点」，不要写成 Markdown 标题。",
    "essay": "用「总—分—总」结构：**总述**（界定概念或核心地位）→ **分述**（按材料涵盖的机制、分类对比、应用、影响因素等维度充分展开，无素材的维度不硬凑）→ **小结**（点明适用边界或核心结论，不重复上文、不写考试套话）；不要单列「易错点」，不要写成 Markdown 标题。",
    "calculation": "按 3 块组织：**公式**（LaTeX，写清适用条件，不再用中文版重复改写）→ **符号**（分号并列写清含义与单位）→ **步骤**（分步讲清推导、代入与单位换算流程，输入里有例题时讲透解题套路）；不要单列「易错」块，不要写成 Markdown 标题。",
    "case": "判断或诊断依据 → 机制分析 → 首选处理或用药及依据 → 禁忌与注意事项；不要写成 Markdown 标题。",
    "other": "结合考试方案对这种题型的说明和答题要求，写出结构化的答题要点；不要写成 Markdown 标题。",
}

MIN_TYPE_KPS = 10
MAX_TYPE_BATCH = 20
MAX_TYPE_PRIMARY = 30  # 每种题型最多送多少个主力候选：★★ 及以上按重要程度和评分取前 30，其余进 extra


@dataclass(frozen=True)
class TargetType:
    """一种要整理的题型：方案里的题型行，或回退到通用 6 题型。"""

    name: str  # 展示用题型名，如「A1 型选择题」或「选择题」
    key: str  # 归一化题型代码，见 exam_plans.QUESTION_TYPES
    plan_row: dict[str, Any] | None  # 方案题型行；通用题型时为 None
    rules: tuple[str, ...]  # 适用于本题型的答题要求（含全局要求）
    scope: tuple[str, ...] = ()  # 方案里的考试范围条目（要考/不考/重点）：提示词据此略去标为「不考」的细节


@dataclass
class TypeAssignmentPlan:
    targets: list[TargetType]
    generic: bool  # True 表示方案无有效题型、回退通用 6 题型
    note_map: dict[int, list[str]]  # 来自笔记的有效映射 {kp.key: [题型名, ...]}
    unclassified: list[KnowledgePoint]  # 映射后无任何题型的非排除知识点
    classify_fp: str  # 旧版归类缓存的指纹（只用来认旧缓存）；unclassified 为空时为 ""
    points: list[KnowledgePoint] = field(default_factory=list)  # 参加综合判断的全部知识点
    judge_fp: str = ""  # 综合判断的指纹


@dataclass
class TypeGroupInput:
    target: TargetType
    primary: list[KnowledgePoint]  # 需要按题型生成答题内容的重点候选
    extra: list[KnowledgePoint]  # 其余 ★ 候选（折叠展示，不送模型）
    sections: list[Section]
    sources: dict[str, tuple[int, int]] = field(default_factory=dict)
    quotes: dict[int, int] = field(default_factory=dict)
    examples: dict[int, tuple[int, int]] = field(default_factory=dict)
    materials: dict[int, int] = field(default_factory=dict)
    batches: list[TypeGroupInput] = field(default_factory=list)  # primary 超过 MAX_TYPE_BATCH 时预切好的子输入
    example_owners: dict[tuple[int, int], set[int]] = field(default_factory=dict)  # 例题 (讲编号, 例题序号) -> 归属知识点编号集合
    quote_owners: dict[int, set[int]] = field(default_factory=dict)  # 原话 Q 编号 -> 归属知识点编号集合
    members: dict[int, tuple[KnowledgePoint, ...]] = field(default_factory=dict)  # 合成的大题 -> 组成它的知识点

    def fingerprint(self, system: str) -> str:
        """按未裁剪的材料计算，材料或提示词变了指纹就变；预切好的子输入不参与。"""
        text = system + "\n".join(item.full for section in self.sections for item in section.items)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]

    def material_fingerprint(self, course: Course, exam_plan: str = "") -> str:
        """材料指纹：课程设置口径、课程说明、考试方案与本题型材料，不含内置的提示词模板正文。

        这样以后调整 prompts/review_by_type.md 或 TYPE_FORMAT_GUIDES 不会让全部题型一起变脏。
        """
        text = course_material_text(course, exam_plan) + "\n" + "\n".join(
            item.full for section in self.sections for item in section.items)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]

    def labels(self) -> set[str]:
        """给模型的编号（K、L、Q、E、M）。"""
        return ({f"K{kp.key}" for kp in self.primary} | set(self.sources) | {f"Q{n}" for n in self.quotes}
                | {f"E{n}" for n in self.examples} | {f"M{n}" for n in self.materials})


@dataclass
class PlannedTypeGroup:
    input: TypeGroupInput
    fingerprint: str
    needed: bool  # 需要（重新）生成
    legacy_fingerprint: str = ""  # v0.7.0 用旧方案用法句算出的指纹（材料没变时算 upgradable）
    state: str = ""  # ready / upgradable / stale / missing


class StoredTypeEntry(BaseModel):
    key: int
    kp_name: str = ""  # 生成时记录的知识点名称：课程记忆重建后 K 编号会复用，stale 时靠它判断正文是否还属于这个 K
    answer_md: str
    signals: list[int]
    examples: list[list[int]]
    generated: bool


class StoredTypeGroup(BaseModel):
    """一种题型的复习内容存储格式（内部库 JSON）：format_version 只有本模块用。"""

    strategy_md: str
    entries: list[StoredTypeEntry]
    format_version: int = 1  # 旧记录反序列化得到 1；新生成写入 CURRENT_REVIEW_FORMAT_VERSION


@dataclass
class TypeEntryView(Leveled):
    key: int
    name: str
    aliases: tuple[str, ...]
    norm_name: str
    priority: int
    answer_md: str  # 生成后为本题型答题内容；未生成/extra 复用模式一要点或笔记原文
    generated: bool
    reviewed: bool
    sources: list[dict[str, Any]]
    quotes: list[dict[str, Any]]
    examples: list[dict[str, Any]]
    materials: list[dict[str, Any]] = field(default_factory=list)
    review_days: int | None = None
    review_stale: bool = False
    reason: str = ""  # 为什么放在这种题型
    flags: tuple[str, ...] = ()  # 说法有冲突 / 没有录音 / 没有课件
    members: tuple[str, ...] = ()  # 合成的大题由哪几个知识点组成
    keys: tuple[int, ...] = ()  # 改放题型时一起改的知识点编号
    moved: bool = False  # 用户改放过
    in_review: bool = False  # 复习课上又讲到


@dataclass
class TypeGroupView:
    question_type: str  # 题型展示名
    type_key: str  # 题型代码
    plan_row: dict[str, Any] | None
    rules: tuple[str, ...]
    strategy_md: str
    entries: list[TypeEntryView]  # primary 候选条目
    extra_entries: list[TypeEntryView]  # extra 折叠条目（复用模式一要点）
    state: str  # "ready" | "upgradable" | "stale" | "missing"
    generated_at: str
    model: str
    global_rules: tuple[str, ...] = ()  # 考试方案里的全局答题要求：导出时只在文件开头写一次
    slots: TypeSlots | None = None  # 考几题、备几个

    @property
    def count_note(self) -> str:
        """「考 2 题，备了 6 个」；没填题数的写明是估算的。"""
        return self.slots.note(len(self.entries)) if self.slots else f"{len(self.entries)} 个知识点"


@dataclass
class TypeReviewBook:
    groups: list[TypeGroupView]
    generic: bool  # True 表示使用通用 6 题型
    classified: int  # 当前有多少知识点采用模型轻量归类结果
    unclassified_pending: int  # 还有多少非排除知识点尚未归类（需要跑自动归类）
    single_type_hint: bool  # 非通用且方案只有 1 种有效题型时为 True
    allocation: Diagnostics | None = None  # 规则生效时的分配诊断（无规则为 None）
    no_suitable: int = 0  # 明确没有合适题型的知识点数（与待归类区分）
    rule_reasons: tuple[str, ...] = ()  # 分配规则未生效原因（独立于分配结果，页面/导出共用）
    needs_judgement: bool = False  # 还没有综合判断过，现在显示的是笔记标注和旧版归类的结果
    points: int = 0  # 全课一共多少知识点
    merge_hints: tuple[str, ...] = ()  # 「可能能合成一道论述」的提示


def _plan_row(item: PlanQuestionType) -> dict[str, Any]:
    """方案题型行的展示字段；与网页表格的列保持一致。"""
    return {"name": item.name, "count": item.count, "points_each": item.points_each,
            "total_points": item.total_points, "share": item.share, "note": item.note}


def _rules_for(plan: ExamPlan | None, name: str, type_key: str = "") -> tuple[str, ...]:
    """本题型的答题要求：全局要求加上适用于该题型的要求（先精确按名称匹配，再按归一化题型代码兜底）。"""
    if plan is None:
        return ()
    rules: list[str] = []
    for rule in plan.answer_rules:
        text = rule.text.strip()
        if not text:
            continue
        question_type = rule.question_type.strip()
        if (not question_type or question_type == name
                or (type_key and type_key != "other" and normalize_type(question_type) == type_key)):
            rules.append(text)
    return tuple(dict.fromkeys(rules))


def global_answer_rules(plan: ExamPlan | None) -> tuple[str, ...]:
    """考试方案里没有指定题型的全局答题要求：导出时只在文件开头写一次，各题型下只写专属要求。"""
    if plan is None:
        return ()
    return tuple(dict.fromkeys(
        text for rule in plan.answer_rules if not rule.question_type.strip() and (text := rule.text.strip())
    ))


def _scope_lines(plan: ExamPlan | None) -> tuple[str, ...]:
    """方案里的考试范围条目（要考 / 不考 / 重点）：按题型的提示词据此略去标为「不考」的细节。"""
    if plan is None:
        return ()
    return tuple(f"{SCOPE_LABELS[item.kind]}：{item.text}" for item in plan.scope)


def _generic_targets(plan: ExamPlan | None) -> list[TargetType]:
    """回退到通用 6 题型时同样带上方案里的考试范围（与 resolve_target_types 同一口径）：
    否则方案里写明「不考」，按题型的系统提示词里也不会有这一条。"""
    scope = _scope_lines(plan)
    return [TargetType(name, key, None, _rules_for(plan, name, key), scope) for name, key in _TYPE_KEYS.items()]


def resolve_target_types(plan: ExamPlan | None) -> tuple[list[TargetType], bool]:
    """方案里的有效题型（与报告、打分共用 normalize_plan_types 的口径）；为空时回退通用 6 题型。

    normalize_plan_types 已经跳过空白「其他」占位行、按题型代码还原了名称还是「其他」的行并按名称去重；
    这里只再挡一次「其他」这种不成题型的行，然后照旧带上方案表行、答题要求与考试范围。
    """
    if plan is None:
        return (_generic_targets(plan), True)
    targets: list[TargetType] = []
    scope = _scope_lines(plan)
    for item in normalize_plan_types(plan).question_types:
        name = item.name.strip()
        if not name or (item.key == "other" and name == "其他"):
            continue
        targets.append(TargetType(name, item.key, {**_plan_row(item), "name": name},
                                  _rules_for(plan, name, item.key), scope))
    if not targets:
        return (_generic_targets(plan), True)
    return (targets, False)


def map_note_types(raw_types: Sequence[str], targets: Sequence[TargetType], *, keep_order: bool = False) -> list[str]:
    """笔记里的题型 → 方案题型名：先按名称精确匹配，再按归一化题型代码匹配。

    keep_order=False（默认，旧行为）：按 targets 顺序去重；keep_order=True（分配路径）：保留笔记里的原始先后
    （首选在前），去重。
    """
    resolved: list[TargetType] = []
    for raw in raw_types:
        target = match_target(raw, targets)
        if target is not None and target not in resolved:
            resolved.append(target)
    if keep_order:
        return [target.name for target in resolved]
    return [target.name for target in targets if target in resolved]


def build_classify_system_prompt(
    course: Course, targets: Sequence[TargetType], *, for_fingerprint: bool = False
) -> str:
    """旧版逐条归类的系统提示词：现在只用来算旧归类缓存的指纹，让旧结果照常认得出来（不再发给模型）。

    for_fingerprint=True 时 instructions 沿用更早的包装语，与复习材料指纹同口径。
    """
    instructions = (
        instructions_fingerprint_block(course.instructions) if for_fingerprint else instructions_block(course.instructions)
    )
    return load_prompt(
        "review_classify_v1",
        subject=course.settings.subject,
        teaching=course.settings.teaching_description,
        instructions=instructions,
        target_types="、".join(target.name for target in targets),
    )


def build_type_system_prompt(course: Course, target: TargetType) -> str:
    """按题型整理答题内容的系统提示词；提示词变了指纹也要变。"""
    settings = course.settings
    rules = "\n".join(f"- {rule}" for rule in target.rules) if target.rules else "无"
    scope = "\n".join(f"- {item}" for item in target.scope) if target.scope else "（方案没有单列考试范围）"
    return load_prompt(
        "review_by_type",
        subject=settings.subject,
        teaching=settings.teaching_description,
        note_language=settings.note_language_name,
        term_rule=settings.term_rule,
        instructions=instructions_block(course.instructions),
        question_type=target.name,
        type_guide=TYPE_FORMAT_GUIDES.get(target.key, TYPE_FORMAT_GUIDES["other"]),
        answer_rules=rules,
        exam_scope=scope,
    )


def _classify_item(material: CourseMaterial, kp: KnowledgePoint) -> Item:
    """旧版归类输入里的一条知识点（只用来算旧归类缓存的指纹）。"""
    line = f"[K{kp.key}] {kp.name}｜{snippet(material.fallback_summary(kp), 120)}"
    if material.examples.get(kp.key):
        line += "｜含例题"
    return Item(line, line)


def _classify_fingerprint(course: Course, targets: Sequence[TargetType], items: Sequence[Item]) -> str:
    """旧版归类缓存的指纹 = 旧系统提示词 + 全部未归类知识点的输入。"""
    text = build_classify_system_prompt(course, targets, for_fingerprint=True) + "\n".join(item.full for item in items)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def build_assignment_plan(library: Library, course: Course, material: CourseMaterial) -> TypeAssignmentPlan:
    """列出参加综合判断的知识点；同时合并笔记里的题型标注，供还没有综合判断的课显示。"""
    targets, generic = resolve_target_types(ExamPlanStore(library).active(course))
    note_map: dict[int, list[str]] = {}
    unclassified: list[KnowledgePoint] = []
    for kp in material.tree:
        if kp_priority_of(material, kp) <= 0:
            continue
        mapped = map_note_types(material.kp_question_types(kp), targets, keep_order=True)
        if mapped:
            note_map[kp.key] = mapped
        else:
            unclassified.append(kp)
    items = [_classify_item(material, kp) for kp in unclassified]
    classify_fp = _classify_fingerprint(course, targets, items) if items else ""
    return TypeAssignmentPlan(targets, generic, note_map, unclassified, classify_fp, course_facts(material).points,
                              judgement_fingerprint(course, targets, judgement_sections(material)))


def judgement_pending(stored: StoredTypeMap | None, plan: TypeAssignmentPlan) -> set[int] | None:
    """综合判断还差哪些知识点；从来没有综合判断过时为 None（只有旧版归类的也算没有）。

    材料变了（指纹不一致）时优先报新增或改名的知识点；都对得上、只是内容改了，就算全部待判断。
    """
    judgement = load_judgement(stored)
    if judgement is None or stored is None:
        return None
    points = {kp.key for kp in plan.points}
    missing = points - judged_keys(judgement, plan.points)
    return missing if missing or stored.fingerprint == plan.judge_fp else points


def cached_assignments(
    stored: StoredTypeMap | None, fingerprint: str, targets: Sequence[TargetType], *, allow_stale: bool = False,
) -> dict[int, list[str]] | None:
    """解析归类缓存；默认要求指纹一致，allow_stale=True 时允许只读展示沿用旧归类，只保留仍在 targets 里的题型名。

    旧缓存里一个知识点写了 3 种题型时只取前 2 种（与新的归类上限一致），不报错。
    """
    if stored is None or (not allow_stale and stored.fingerprint != fingerprint):
        return None
    try:
        data = StoredTypeAssignments.model_validate_json(stored.result_json)
    except ValueError:
        return None
    valid_names = {target.name for target in targets}
    result: dict[int, list[str]] = {}
    for key, types in data.assignments.items():
        kept = list(dict.fromkeys(name for name in types if name in valid_names))
        result[key] = kept[:MAX_TYPE_ASSIGNMENTS]
    return result


@dataclass
class MergedAssignments:
    """按当前待归类键集校验、裁剪、合并后的归类结果（页面、估算、更新共用）。"""

    assignments: dict[int, list[str]]  # 笔记映射 + 有效缓存（只覆盖当前未归类知识点）
    pending: set[int]  # 仍需补归类的知识点（缓存缺键）
    classified: int  # 采用缓存且非空的知识点数
    no_suitable: int  # 缓存里明确为空列表、不重跑的知识点数


def merge_assignments(
    note_map: dict[int, list[str]], unclassified: Sequence[KnowledgePoint],
    stored: StoredTypeMap | None, fingerprint: str, targets: Sequence[TargetType], *,
    allow_stale: bool = False,
) -> MergedAssignments:
    """页面、估算、更新共用的缓存校验与合并。

    - 只认当前待归类键集：缓存里多余的键丢弃，不会覆盖笔记映射；
    - 缺键算待归类（需要补归类）；显式空列表算「无合适题型」，不重跑；
    - allow_stale=True 只用于只读展示：指纹不一致时仍展示旧归类，但所有待归类键都记为待归类。
    """
    assignments = {key: list(types) for key, types in note_map.items()}
    unclassified_keys = {kp.key for kp in unclassified}
    if not unclassified_keys:
        return MergedAssignments(assignments, set(), 0, 0)
    cached = cached_assignments(stored, fingerprint, targets, allow_stale=allow_stale) if stored is not None else None
    if cached is None:
        return MergedAssignments(assignments, set(unclassified_keys), 0, 0)
    valid = {
        key: list(types)[:MAX_TYPE_ASSIGNMENTS]
        for key, types in cached.items() if key in unclassified_keys
    }
    fingerprint_matches = stored is not None and stored.fingerprint == fingerprint
    pending = set(unclassified_keys) if (allow_stale and not fingerprint_matches) else (
        unclassified_keys - set(valid))
    for key, types in valid.items():
        assignments[key] = types  # 未归类键不在 note_map 中；多余键已被裁剪
    classified = sum(bool(types) for types in valid.values())
    no_suitable = sum(1 for key, types in valid.items() if not types and key not in pending)
    return MergedAssignments(assignments, pending, classified, no_suitable)


_JUDGE_ASK = "请通读上面全课的知识点，判断每个知识点适合的题型，并列出能写成大题的内容。"
_REFERENCE = re.compile(r"^\s*[A-Za-z]\s*\d+\s*$")


def typed_references(values: Sequence[str], prefix: str) -> list[str]:
    """只保留以指定字母前缀开头的引用编号（忽略大小写和空白），供 extract_numbers 解析。"""
    wanted = prefix.upper()
    return [value for value in values
            if _REFERENCE.match(value or "")
            and re.sub(r"\s+", "", value or "").upper().startswith(wanted)]


def judgement_stale(stored: StoredTypeMap | None, plan: TypeAssignmentPlan) -> bool:
    """要不要（重新）综合判断：没有判断过，或判断之后材料变了。"""
    pending = judgement_pending(stored, plan)
    return pending is None or bool(pending)


def ensure_type_assignments(
    ctx: ReviewContext, course: Course, plan: TypeAssignmentPlan, material: CourseMaterial,
    *, regenerate_all: bool = False,
) -> tuple[dict[int, list[str]], int]:
    """保证有一份当前有效的综合判断：没有、材料变了或要求全部重来时，让模型通读全课判断一次并落库。

    返回 ({知识点编号: [首选题型, 备选题型]}, 有题型的知识点数)。
    """
    memory = CourseMemory(ctx.library)
    if not plan.points:
        if memory.type_map(course.id) is not None:
            memory.clear_type_map(course.id)
        return ({}, 0)
    stored = memory.type_map(course.id)
    judgement = load_judgement(stored)
    if judgement is None or regenerate_all or judgement_stale(stored, plan):
        judgement = _judge_course(ctx, course, plan, material)
    return dict(judgement.assignments), sum(bool(types) for types in judgement.assignments.values())


def _judge_course(
    ctx: ReviewContext, course: Course, plan: TypeAssignmentPlan, material: CourseMaterial,
) -> StoredTypeAssignments:
    """调用一次模型，通读全课判断每部分内容适合什么题型。"""
    system = judgement_system_prompt(course, plan.targets)
    profile = ctx.provider.profile
    assembled = assemble(judgement_sections(material), input_budget(profile, ctx.budget), profile,
                         fixed_chars=len(system) + len(_JUDGE_ASK))
    try:
        result = ctx.provider.generate_structured(
            [TextPart(assembled.text), TextPart(_JUDGE_ASK)], KPTypeClassification, system=system, effort=ctx.effort
        )
    except LLMError as exc:
        # 失败请求已消耗的用量也要记账；0 用量由 log_call 跳过
        ctx.library.log_call(None, "review", profile, exc.usage, course_id=course.id)
        raise
    used = billed_profile(result, ctx.provider.profile)
    judgement = resolve_judgement(result.output, material, plan.targets, plan.note_map)
    CourseMemory(ctx.library).save_type_map(course.id, plan.judge_fp, judgement.model_dump_json(), used)
    ctx.library.log_call(None, "review", used, result.usage, course_id=course.id)
    return judgement


def _first_seq(kp: KnowledgePoint) -> int:
    return min((a.seq for a in kp.appearances), default=10**6)


def _type_group_input(material: CourseMaterial, target: TargetType, primary: Sequence[KnowledgePoint],
                      extra: Sequence[KnowledgePoint] = (),
                      members: dict[int, tuple[KnowledgePoint, ...]] | None = None) -> TypeGroupInput:
    """为一个题型的候选知识点组装模型输入；每个子输入独立编号 K / L / Q / E / M。

    members 是合成的大题由哪几个知识点组成：材料取全部组成知识点的，答案写在代表编号这一条里。
    """
    data = TypeGroupInput(target=target, primary=list(primary), extra=list(extra), sections=[],
                          members={kp.key: parts for kp in primary if (parts := (members or {}).get(kp.key))})
    kp_items: list[Item] = []
    lecture_entries: list[Item] = []
    quote_entries: list[Item] = []
    example_entries: list[Item] = []
    material_entries: list[Item] = []
    for kp in primary:
        parts = data.members.get(kp.key, (kp,))
        priority = shown_priority(material, parts)
        line = kp_line(material, kp, priority)
        if len(parts) > 1:
            line += (f"｜合成的大题：把 {'、'.join(f'K{part.key} {part.name}' for part in parts)} 的内容"
                     f"连成一篇，只写 K{kp.key} 这一条")
        kp_items.append(Item(line, line))
        before_quotes, before_examples = len(data.quotes), len(data.examples)
        for part in parts:
            lecture_entries += lecture_items(material, part, data, keep=priority)
            quote_entries += quote_items(material, part, data)
            example_entries += example_items(material, part, data)
            material_entries += material_items(material, part, data.materials)
        for number in range(before_quotes + 1, len(data.quotes) + 1):
            data.quote_owners.setdefault(number, set()).add(kp.key)
        for number in range(before_examples + 1, len(data.examples) + 1):
            data.example_owners.setdefault(data.examples[number], set()).add(kp.key)
    data.sections = [
        Section("本题型知识点", kp_items),
        Section("各讲讲解", lecture_entries, trim_rank=3),
        Section("老师原话（已与录音转写核对）", quote_entries, trim_rank=2),
        Section("例题与课程资料题目", example_entries + material_entries, trim_rank=1),
    ]
    return data


def course_chapters(library: Library, course: Course) -> tuple[str, ...]:
    """当前课程记忆的章节顺序（与页面、分配器共用同一口径）。"""
    return tuple(chapter for chapter, _ in group_by_chapter(CourseMemory(library).tree(course)))


def course_allocation_rules(library: Library, course: Course, plan: ExamPlan | None = None) -> AllocRules:
    """按方案与当前课程章节解析分配规则；方案有未确认修改时规则一律不生效（M3）。"""
    if plan is None:
        plan = ExamPlanStore(library).active(course)
    if plan is None:
        return allocation_rules(None, ())
    return allocation_rules(plan, course_chapters(library, course),
                            has_unconfirmed_edits=plan_has_unconfirmed_edits(library, course))


def strict_assignments(
    memory: CourseMemory, course: Course, assign_plan: TypeAssignmentPlan,
) -> tuple[dict[int, list[str]], set[int]]:
    """严格有效的题型归属：笔记映射 ∪ 指纹匹配的有效归类缓存（缺键算待归类）。"""
    stored = memory.type_map(course.id)
    merged = merge_assignments(assign_plan.note_map, assign_plan.unclassified, stored,
                               assign_plan.classify_fp, assign_plan.targets)
    return merged.assignments, merged.pending


def _allocation_points(
    library: Library, course: Course, material: CourseMaterial, assignments: dict[int, list[str]],
    pending_keys: set[int], targets: Sequence[TargetType],
) -> list[AllocPoint]:
    """把课程知识点整理成分配器输入：priority==0 也传入（用于统计排除数），由 allocate 过滤。"""
    priority = {kp.key: kp_priority_of(material, kp) for kp in material.tree}
    scoring = score_course(library, course, ScoringConfig())
    scores = {item.kp.key: item.score for item in scoring.ranked}
    valid_types = {target.name for target in targets}
    points: list[AllocPoint] = []
    for kp in material.tree:
        mapped = [name for name in assignments.get(kp.key, []) if name in valid_types]
        cands = tuple(dict.fromkeys(mapped))
        points.append(AllocPoint(
            key=kp.key, chapter=kp.chapter or "未分章节", priority=priority[kp.key],
            score=scores.get(kp.key, 0.0), first_seq=_first_seq(kp), cands=cands,
            pending=(kp.key in pending_keys and not cands),
        ))
    return points


@dataclass
class TypePlanning:
    """一次按题型规划的结果。"""

    planned: list[PlannedTypeGroup]
    allocation: Allocation | None  # 规则生效时的全课分配
    selection: TypeSelection | None  # 有综合判断时的取舍；None = 还在用旧版归类结果


def _selection(library: Library, course: Course, material: CourseMaterial, targets: Sequence[TargetType],
               rules: AllocRules) -> TypeSelection | None:
    """有综合判断时按它取舍；没有时返回 None，照旧按旧版归类结果来。

    材料变了但还没重新判断时，对得上名称的知识点沿用上次的判断，新增的算待归类。
    """
    judgement = load_judgement(CourseMemory(library).type_map(course.id))
    if judgement is None:
        return None
    return select_types(material, targets, judgement, rules, course_chapters(library, course))


def plan_type_review_with_allocation(
    library: Library, course: Course, regenerate_all: bool = False, *,
    assignments: dict[int, list[str]] | None = None, material: CourseMaterial | None = None,
    include_batches: bool = True,
) -> tuple[list[PlannedTypeGroup], Allocation | None]:
    """按题型规划复习内容，并返回全课分配结果（规则生效时；否则为 None）。"""
    planning = _plan_types(library, course, regenerate_all, assignments=assignments, material=material,
                           include_batches=include_batches)
    return planning.planned, planning.allocation


def _plan_types(
    library: Library, course: Course, regenerate_all: bool = False, *,
    assignments: dict[int, list[str]] | None = None, material: CourseMaterial | None = None,
    include_batches: bool = True,
) -> TypePlanning:
    """有综合判断时按名额取舍（type_judgement）；还没有时沿用旧版归类：

    - 归并笔记与缓存映射、打分、选重点候选并组装输入（不调模型）；
    - 规则生效时：一次性对全课调用 allocate，各题型的 primary/extra 取自分配结果（不再用旧的 30/10 选取逻辑）；
    - 规则不生效时：完全走旧逻辑（逐行不变）。
    """
    material = material or CourseMaterial(library, course)
    memory = CourseMemory(library)
    active_plan = ExamPlanStore(library).active(course)
    rules = course_allocation_rules(library, course, active_plan)
    effective_plan = plan_with_effective_rules(active_plan, rules)
    exam_plan = plan_fingerprint_text(effective_plan, include_allocation=True)
    # M12：规则生效时禁用旧兼容指纹匹配，旧记录不能以 upgradable 绕过新规则
    legacy_plan = "" if rules.active else legacy_review_plan_block(active_plan)
    pending_keys: set[int] = set()
    targets, _ = resolve_target_types(active_plan)
    selection = _selection(library, course, material, targets, rules)
    if selection is not None:
        assignments = {}
    elif assignments is None:
        assign_plan = build_assignment_plan(library, course, material)
        if rules.active:
            assignments, pending_keys = strict_assignments(memory, course, assign_plan)
        else:
            stored_map = memory.type_map(course.id)
            cached = cached_assignments(stored_map, assign_plan.classify_fp, assign_plan.targets) \
                if stored_map is not None else None
            assignments = {**assign_plan.note_map, **(cached or {})}
    elif rules.active:
        assign_plan = build_assignment_plan(library, course, material)
        _, pending_keys = strict_assignments(memory, course, assign_plan)

    priority = {kp.key: kp_priority_of(material, kp) for kp in material.tree}
    scoring = score_course(library, course, ScoringConfig())
    scores = {item.kp.key: item.score for item in scoring.ranked}
    stored = memory.type_reviews(course.id)
    kp_by_key = {kp.key: kp for kp in material.tree} if selection is None else selection.points
    members = selection.members if selection is not None else None
    allocation: Allocation | None = selection.allocation if selection is not None else None
    if rules.active and selection is None:
        points = _allocation_points(library, course, material, assignments, pending_keys, targets)
        allocation = allocate(points, course_chapters(library, course), [target.name for target in targets], rules,
                              type_cap=MAX_TYPE_PRIMARY)
    planned: list[PlannedTypeGroup] = []
    for target in targets:
        if allocation is not None:
            primary = [kp_by_key[key] for key in allocation.primary.get(target.name, []) if key in kp_by_key]
            extra = [kp_by_key[key] for key in allocation.extra.get(target.name, []) if key in kp_by_key]
        else:
            candidates = [kp for kp in material.tree
                          if priority[kp.key] > 0 and target.name in assignments.get(kp.key, [])]
            ordered = sorted(candidates, key=lambda kp: (-priority[kp.key], -scores.get(kp.key, 0.0),
                                                         _first_seq(kp), kp.key))
            high = [kp for kp in ordered if priority[kp.key] >= 2][:MAX_TYPE_PRIMARY]
            primary = list(high)
            stars = [kp for kp in ordered if priority[kp.key] == 1]
            if len(primary) < MIN_TYPE_KPS:
                primary += stars[:MIN_TYPE_KPS - len(primary)]
            primary_keys = {kp.key for kp in primary}
            extra = [kp for kp in ordered if kp.key not in primary_keys]

        data = _type_group_input(material, target, primary, extra, members)
        if include_batches and len(primary) > MAX_TYPE_BATCH:
            data.batches = [_type_group_input(material, target, chunk, members=members)
                            for chunk in balanced_chunks(primary, MAX_TYPE_BATCH)]
        fingerprint = data.material_fingerprint(course, exam_plan)
        legacy_fp = data.material_fingerprint(course, legacy_plan) if legacy_plan else ""
        record = stored.get(target.name)
        # v0.7.0 的按题型记录用旧的方案用法句算指纹：材料没变时同样只算「可用新版格式重写」，不变红
        state = chapter_state(record, fingerprint, legacy_fp)
        needed = bool(primary) and (regenerate_all or state in ("missing", "stale"))
        planned.append(PlannedTypeGroup(data, fingerprint, needed, legacy_fp, state))
    return TypePlanning(planned, allocation if rules.active else None, selection)


def plan_type_review(
    library: Library, course: Course, regenerate_all: bool = False, *,
    assignments: dict[int, list[str]] | None = None, material: CourseMaterial | None = None,
    include_batches: bool = True,
) -> list[PlannedTypeGroup]:
    """按题型规划复习内容：归并笔记与缓存映射、打分、选重点候选并组装输入（不调模型）。

    include_batches=False 用于只读页面展示：跳过 20 知识点子批的重复构造，仅算材料指纹与完整候选。
    无新规则时每种题型的主力候选最多 MAX_TYPE_PRIMARY 个（★★ 及以上按重要程度和评分取前 30），溢出的进 extra；
    规则生效时由 allocate 统一分配（见 plan_type_review_with_allocation）。
    """
    planned, _ = plan_type_review_with_allocation(
        library, course, regenerate_all, assignments=assignments, material=material, include_batches=include_batches)
    return planned


def course_allocation(library: Library, course: Course) -> Allocation | None:
    """规则生效时的全课分配（严格输入、不调模型）：按题型页、按章节页的题型标签与考前报告共用（M8）。

    没规则或规则未生效（含方案有未确认修改）时返回 None。
    """
    active_plan = ExamPlanStore(library).active(course)
    rules = course_allocation_rules(library, course, active_plan)
    if not rules.active:
        return None
    material = CourseMaterial(library, course)
    targets, _ = resolve_target_types(active_plan)
    selection = _selection(library, course, material, targets, rules)
    if selection is not None:
        return selection.allocation
    assign_plan = build_assignment_plan(library, course, material)
    assignments, pending_keys = strict_assignments(CourseMemory(library), course, assign_plan)
    points = _allocation_points(library, course, material, assignments, pending_keys, targets)
    return allocate(points, course_chapters(library, course), [t.name for t in targets], rules,
                    type_cap=MAX_TYPE_PRIMARY)


def estimate_classify(
    cfg: AppConfig, course: Course, assign_plan: TypeAssignmentPlan, material: CourseMaterial,
) -> ReviewEstimate:
    """估算一次全课综合判断的开销（复用 ModelProfile.estimate_cost，不调模型）。"""
    profile = cfg.profile_for_step("review")
    if not assign_plan.points:
        raw = profile.estimate_cost(Usage(0, 0))
        return ReviewEstimate(calls=0, input_chars=0, cost_usd=0.0 if raw is not None else None)
    system = judgement_system_prompt(course, assign_plan.targets)
    sec_chars = sections_char_count(judgement_sections(material)) + len(_JUDGE_ASK)
    per_call_cap = max(input_budget(profile, cfg.memory.review_budget) - len(system), 0)
    chars = len(system) + min(sec_chars, per_call_cap)
    in_tokens = math.ceil(chars * profile.tokens_per_char)
    out_tokens = math.ceil(in_tokens * CLASSIFY_OUTPUT_RATIO)
    cost = round_estimate_cost(profile.estimate_cost(Usage(in_tokens, out_tokens)), 1)
    return ReviewEstimate(calls=1, input_chars=chars, cost_usd=cost, classify_calls=1)


def estimate_type_review(
    cfg: AppConfig, course: Course, planned: Sequence[PlannedTypeGroup],
    assign_plan: TypeAssignmentPlan, material: CourseMaterial, *,
    only_type: str | None = None, include_ready: bool = False,
) -> ReviewEstimate:
    """按已规划的题型分组与归类状态估算调用次数、输入字数与费用（不重读库、不造批）。"""
    profile = cfg.profile_for_step("review")
    stale = judgement_stale(CourseMemory(material.library).type_map(course.id), assign_plan)
    need_classify = bool(assign_plan.points) and (stale or (include_ready and only_type is None))

    classify_calls = 0
    classify_chars = 0
    classify_in = classify_out = 0
    if need_classify:
        cls_est = estimate_classify(cfg, course, assign_plan, material)
        classify_calls = cls_est.calls
        classify_chars = cls_est.input_chars
        classify_in = math.ceil(classify_chars * profile.tokens_per_char)
        classify_out = math.ceil(classify_in * CLASSIFY_OUTPUT_RATIO)

    group_calls = 0
    group_chars = 0
    for item in planned:
        target = item.input.target
        if only_type is not None and target.name != only_type:
            continue
        if not item.input.primary or (not include_ready and not item.needed):
            continue
        batches = len(item.input.batches) if item.input.batches else math.ceil(len(item.input.primary) / MAX_TYPE_BATCH)
        system = build_type_system_prompt(course, target)
        per_call_cap = max(input_budget(profile, cfg.memory.review_budget) - len(system), 0)
        sec_chars = sections_char_count(item.input.sections)
        group_calls += batches
        group_chars += batches * len(system) + min(sec_chars, batches * per_call_cap)

    # 要重新判断题型，且当前按上次的结果检不出待重做的题型时，判断后批次数未定
    if only_type is None and need_classify and stale and group_calls == 0:
        cost = round_estimate_cost(profile.estimate_cost(Usage(classify_in, classify_out)), classify_calls)
        return ReviewEstimate(
            calls=classify_calls,
            input_chars=classify_chars,
            cost_usd=cost,
            classify_calls=classify_calls,
            uncertain_after_classify=True,
        )

    total_calls = classify_calls + group_calls
    total_chars = classify_chars + group_chars
    group_in = math.ceil(group_chars * profile.tokens_per_char)
    group_out = math.ceil(group_in * REVIEW_OUTPUT_RATIO)
    raw_cost = profile.estimate_cost(Usage(classify_in + group_in, classify_out + group_out))
    cost = round_estimate_cost(raw_cost, total_calls)
    return ReviewEstimate(
        calls=total_calls,
        input_chars=total_chars,
        cost_usd=cost,
        classify_calls=classify_calls,
    )


def resolve_type_group(output: TypeReviewGroup, group: TypeGroupInput) -> StoredTypeGroup:
    """只保留本题型 primary 里的知识点；引用换成书库位置，无效或跨知识点的例题丢弃；漏写由代码补上。"""
    names = {kp.key: kp.name for kp in group.primary}
    labels = group.labels()
    entries: dict[int, StoredTypeEntry] = {}
    for entry in output.entries:
        key = parse_key(entry.kp)
        if key not in names or key in entries:
            continue
        entries[key] = StoredTypeEntry(
            key=key,
            kp_name=names[key],
            answer_md=strip_repeated_title(clean_review_text(entry.answer_md, labels), names[key]),
            signals=list(dict.fromkeys(
                group.quotes[n] for n in extract_numbers(typed_references(entry.emphasis, "Q"))
                if n in group.quotes and (not group.quote_owners or key in group.quote_owners.get(n, ()))
            )),
            examples=[list(ex) for ex in dict.fromkeys(
                group.examples[n] for n in extract_numbers(typed_references(entry.examples, "E"))
                if n in group.examples
                and (not group.example_owners or key in group.example_owners.get(group.examples[n], ()))
            )],
            generated=True,
        )
    ordered = [entries.get(kp.key) or _blank_type_entry(kp.key) for kp in group.primary]
    return StoredTypeGroup(strategy_md=clean_review_text(output.strategy_md, labels), entries=ordered)


def _blank_type_entry(key: int, kp_name: str = "") -> StoredTypeEntry:
    """模型漏写的知识点：由代码补位，展示时用模式一要点或各讲笔记原文。"""
    return StoredTypeEntry(key=key, kp_name=kp_name, answer_md="", signals=[], examples=[], generated=False)


def _judge_note(plan: TypeAssignmentPlan, has_old_result: bool) -> str:
    """要重新判断时说清楚为什么。"""
    note = f"正在通读全课 {len(plan.points)} 个知识点，综合判断适合的题型（调用 1 次模型）…"
    return "这门课的题型还是旧办法分的，先重新判断一次。" + note if has_old_result else note


class GeneratedReview(list):
    """generate_type_review 的返回：兼容 list[str]，另带 changed（归类/讲义/分配是否变化）供自动导出判断。"""

    def __init__(self, items=(), *, changed: bool = False) -> None:
        super().__init__(items)
        self.changed = changed


def generate_type_review(
    ctx: ReviewContext, course: Course, *, regenerate_all: bool = False,
    only_type: str | None = None, classify_only: bool = False,
) -> list[str]:
    """生成需要更新的题型，返回各题型的处理说明；全量生成时已经不存在的题型一并删除。

    与模式一同一套并发约定：只有模型调用在线程里，落库、记账和进度都在本线程；题型互不依赖，
    先归并笔记与归类缓存，再按题型并发生成。完成一个题型就存一个，中途失败不丢已生成的。
    - classify_only=True：只执行自动归类并写入 review_type_map，不写也不清理 review_by_type；
    - only_type 非空：只生成该题型，且跳过 prune_type_reviews 避免误删其他已存题型。
    返回列表带 changed 属性：归类缓存、题型记录或分配相关记录有变化时也置真，供自动导出刷新。
    """
    memory = CourseMemory(ctx.library)
    material = CourseMaterial(ctx.library, course)
    before_map = memory.type_map(course.id)
    before_map_sig = (before_map.fingerprint, before_map.result_json) if before_map else None
    before_reviews = {name: (record.fingerprint, record.result_json)
                      for name, record in memory.type_reviews(course.id).items()}
    before_allocation = course_allocation(ctx.library, course)
    before_allocation_sig = before_allocation.diagnostics.to_dict() if before_allocation is not None else None
    assign_plan = build_assignment_plan(ctx.library, course, material)
    stale = judgement_stale(before_map, assign_plan)
    has_old_result = load_judgement(before_map) is None and bool(before_reviews or before_map)
    if classify_only:
        if not material.tree:
            ctx.report("没有可以按题型归类的知识点")
            return GeneratedReview()
        if assign_plan.points and (regenerate_all or stale):
            ctx.report("本次仅自动归类：" + _judge_note(assign_plan, has_old_result))
        _, count = ensure_type_assignments(ctx, course, assign_plan, material, regenerate_all=regenerate_all)
        ctx.report(f"已完成自动归类（{count} 个知识点分配了题型）")
        after_map = memory.type_map(course.id)
        after_map_sig = (after_map.fingerprint, after_map.result_json) if after_map else None
        after_allocation = course_allocation(ctx.library, course)
        after_allocation_sig = after_allocation.diagnostics.to_dict() if after_allocation is not None else None
        return GeneratedReview(changed=(before_map_sig != after_map_sig
                                         or before_allocation_sig != after_allocation_sig))

    target_type = only_type.strip() if only_type else None
    if target_type and target_type not in {target.name for target in assign_plan.targets}:
        raise LibraryError(f"这门课没有题型「{target_type}」")

    if assign_plan.points and ((regenerate_all and not target_type) or stale):
        ctx.report(_judge_note(assign_plan, has_old_result))
    # 没有知识点时也调用，以便顺带清除已经失效的归类结果（不调用模型）；单题型重写不强制重新判断全课
    assignments, _ = ensure_type_assignments(
        ctx, course, assign_plan, material, regenerate_all=regenerate_all and not target_type,
    )
    planned = plan_type_review(ctx.library, course, regenerate_all, assignments=assignments, material=material)
    notes: dict[int, str] = {}
    if target_type:
        matched = [(index, item) for index, item in enumerate(planned) if item.input.target.name == target_type]
        if not matched or not matched[0][1].input.primary:
            raise LibraryError(f"题型「{target_type}」目前没有可整理的候选知识点")
        needed = [(index, item) for index, item in matched if item.needed]
        if needed:
            ctx.report(f"本次只处理题型「{target_type}」（{len(needed[0][1].input.primary)} 个重点候选知识点）")
        else:
            ctx.report(f"题型「{target_type}」已是最新，不需要重新生成")
    else:
        needed = [(index, item) for index, item in enumerate(planned) if item.needed and item.input.primary]
        active = sum(bool(item.input.primary) for item in planned)
        if needed:
            ctx.report(f"将生成 {len(needed)} 种题型（共 {active} 种）："
                       + "、".join(item.input.target.name for _, item in needed))
        elif active == 0:
            ctx.report("没有可以按题型整理的知识点")
        else:
            ctx.report("按题型复习已是最新，不需要重新生成")
    systems = {index: build_type_system_prompt(course, item.input.target) for index, item in needed}

    def write(pair: tuple[int, PlannedTypeGroup],
              batch_stop: Callable[[], bool] | None) -> tuple[PlannedTypeGroup, list[BatchResult]]:
        index, item = pair
        name = item.input.target.name
        return item, call_batches(ctx, systems[index], item.input.batches or [item.input], TypeReviewGroup,
                                  f"请为题型「{name}」整理复习内容。",
                                  f"请继续为题型「{name}」整理复习内容（本批只写输入里的知识点；格式、标题层级与详略必须严格遵循系统提示中的本题型格式要求，不要因本批知识点较少而额外展开或自创小标题，strategy_md 留空字符串即可）。",
                                  stop=batch_stop)

    def done(index: int, outcome: tuple[PlannedTypeGroup, list[BatchResult]]) -> None:
        item, results = outcome
        target = item.input.target
        first, entries, used, trimmed = merge_batches(ctx, course, results, resolve_type_group,
                                                      [kp.key for kp in item.input.primary], _blank_type_entry)
        group = StoredTypeGroup(strategy_md=first.strategy_md, entries=entries,
                                format_version=CURRENT_REVIEW_FORMAT_VERSION)
        memory.save_type_review(course.id, target.name, target.key, item.fingerprint,
                                group.model_dump_json(), used)
        notes[index] = batch_note(target.name, entries, trimmed)
        ctx.report(notes[index])

    try:
        run_review_batches(ctx, course, needed, write, done)
    finally:
        if not target_type:
            memory.prune_type_reviews(course.id, [p.input.target.name for p in planned if p.input.primary])
    after_map = memory.type_map(course.id)
    after_map_sig = (after_map.fingerprint, after_map.result_json) if after_map else None
    after_reviews = {name: (record.fingerprint, record.result_json)
                     for name, record in memory.type_reviews(course.id).items()}
    after_allocation = course_allocation(ctx.library, course)
    after_allocation_sig = after_allocation.diagnostics.to_dict() if after_allocation is not None else None
    changed = (bool(notes) or before_map_sig != after_map_sig or before_reviews != after_reviews
               or before_allocation_sig != after_allocation_sig)
    return GeneratedReview([notes[index] for index in sorted(notes)], changed=changed)


def _type_entry_view(
    material: CourseMaterial, kp: KnowledgePoint, entry: StoredTypeEntry | None, reviewed: set[str],
    reviewed_times: dict[str, str] | None, fallback: str, selection: TypeSelection | None = None,
) -> TypeEntryView:
    """按题型的复习条目：已生成用模型写的答题内容，没生成的复用模式一要点或笔记原文。

    合成的大题把组成它的知识点的出处、原话、例题和资料题都列上。
    """
    entry = entry if entry and entry.generated else None
    parts = selection.members.get(kp.key, (kp,)) if selection is not None else (kp,)
    signals = [s for part in parts for s in material.signals.get(part.key, ())]
    hits = list({h.item.id: h for part in parts for h in material.hits.get(part.key, ())}.values())
    cited = [ex for ex in (entry.examples if entry else ()) if len(ex) >= 2]
    examples = []
    for part in parts:
        allowed = set(material.examples.get(part.key, ()))
        examples += example_views(material, part, [ex for ex in cited if (ex[0], ex[1]) in allowed])
    states = [review_state(part, reviewed, reviewed_times) for part in parts]
    reviewed_state = all(state[0] for state in states)
    days = max((state[1] for state in states if state[1] is not None), default=None) if reviewed_state else None
    review_stale = reviewed_state and any(state[2] for state in states)
    return TypeEntryView(
        key=kp.key, name=kp.name, aliases=kp.aliases, norm_name=normalize_zh(kp.name),
        priority=shown_priority(material, parts) if selection is not None else kp_priority_of(material, kp),
        answer_md=(entry.answer_md if entry else "") or fallback,
        generated=entry is not None, reviewed=reviewed_state,
        sources=[view for source in entry_sources(kp)
                 if (view := source_view(material, kp, *source)) is not None],
        quotes=[quote_view(material, s) for s in ordered_quotes(signals, entry.signals if entry else [])],
        examples=examples,
        materials=[hit_view(hit, include_answer=True) for hit in hits],
        review_days=days,
        review_stale=review_stale,
        reason=selection.reasons.get(kp.key, "") if selection is not None else "",
        flags=selection.flags.get(kp.key, ()) if selection is not None else (),
        members=tuple(part.name for part in parts) if len(parts) > 1 else (),
        keys=tuple(part.key for part in parts),
        moved=selection is not None and any(part.key in selection.moved for part in parts),
        in_review=any(part.key in material.review_keys for part in parts),
    )


def _stored_mode1_summaries(memory: CourseMemory, course: Course, material: CourseMaterial,
                            plan: ExamPlan | None) -> dict[int, str]:
    """读模式一已生成的要点，供按题型的预览 / extra 复用：只取满足 A2 规则的条目。

    章节状态 ready / upgradable 时照旧按 key 复用；stale / missing 时只有条目 kp_name 与当前知识点
    匹配才复用（课程记忆重建后 K 编号会复用，旧正文可能属于别的知识点）。
    """
    summaries: dict[int, str] = {}
    reviews = memory.reviews(course.id)
    if not reviews:
        return summaries
    exam_plan = plan_fingerprint_text(plan)
    legacy_plan = legacy_review_plan_block(plan)
    legacy_system = legacy_system_prompt(material.library, course)
    kp_by_key = {kp.key: kp for kp in material.tree}
    for chapter in chapter_inputs(material, plan, include_batches=False):
        record = reviews.get(chapter.chapter)
        if record is None:
            continue
        fingerprint = chapter.material_fingerprint(course, exam_plan)
        state = chapter_state(record, fingerprint,
                              legacy_fingerprints(chapter, course, legacy_system, legacy_plan))
        try:
            data = StoredChapter.model_validate_json(record.result_json)
        except ValueError:
            continue
        reuse_all = state in ("ready", "upgradable")
        for entry in data.entries:
            if not entry.generated or not entry.summary_md:
                continue
            kp = kp_by_key.get(entry.key)
            if kp is None:
                continue  # 课程记忆重建后旧 K 已合并/删除：不参与匹配，避免空对象报错
            if reuse_all or stored_entry_matches(entry, kp):
                summaries[entry.key] = entry.summary_md
    return summaries


@dataclass
class DisplayAssignments:
    """只读展示用的题型归属：笔记映射 + 归类缓存（允许沿用指纹已过期的旧归类）。"""

    assignments: dict[int, list[str]]
    classified: int  # 采用模型归类结果（非空）的知识点数
    unclassified_pending: int  # 归类缓存缺失或过期时，待重新归类的知识点数
    no_suitable: int = 0  # 缓存里明确给空列表的知识点数


def display_assignments(memory: CourseMemory, course: Course, assign_plan: TypeAssignmentPlan) -> DisplayAssignments:
    """页面、导出与费用预估共用：只读展示允许沿用旧归类缓存，但缺键仍算待归类。"""
    stored_map = memory.type_map(course.id)
    merged = merge_assignments(assign_plan.note_map, assign_plan.unclassified, stored_map,
                               assign_plan.classify_fp, assign_plan.targets, allow_stale=True)
    return DisplayAssignments(merged.assignments, merged.classified, len(merged.pending), merged.no_suitable)


def type_review_book_with_plan(
    library: Library, course: Course,
) -> tuple[TypeReviewBook, CourseMaterial, TypeAssignmentPlan, list[PlannedTypeGroup]]:
    """一次构造按题型讲义与规划材料，供总复习页同时渲染与算预估（避免重复读库与二次打分）。"""
    memory = CourseMemory(library)
    material = CourseMaterial(library, course)
    assign_plan = build_assignment_plan(library, course, material)
    active_plan = ExamPlanStore(library).active(course)
    rules = course_allocation_rules(library, course, active_plan)
    no_suitable = 0
    assignments: dict[int, list[str]] | None = None
    judged_pending = judgement_pending(memory.type_map(course.id), assign_plan)
    if judged_pending is not None:
        classified = unclassified_pending = 0  # 有综合判断：下面按取舍结果统计
    elif rules.active:
        # M6：规则生效时页面/估算/导出与分配器共用严格有效的归类输入（过期缓存不进主项或附录）
        assignments, pending_keys = strict_assignments(memory, course, assign_plan)
        classified = sum(bool(assignments.get(kp.key)) for kp in assign_plan.unclassified)
        unclassified_pending = len(pending_keys)
        no_suitable = sum(1 for kp in assign_plan.unclassified
                          if kp.key not in pending_keys and not assignments.get(kp.key))
    else:
        shown = display_assignments(memory, course, assign_plan)
        assignments, classified, unclassified_pending = shown.assignments, shown.classified, shown.unclassified_pending
        no_suitable = shown.no_suitable

    planning = _plan_types(library, course, assignments=assignments, material=material, include_batches=False)
    planned, allocation, selection = planning.planned, planning.allocation, planning.selection
    if selection is not None:
        unclassified_pending = len(judged_pending or ())
        no_suitable = len(selection.allocation.diagnostics.no_suitable)
        classified = len(assign_plan.points) - no_suitable - len(selection.allocation.diagnostics.pending_classify)
    slots = type_slots([(t.name, t.key, t.plan_row) for t in assign_plan.targets])
    global_rules = global_answer_rules(active_plan)
    points_by_key = _stored_mode1_summaries(memory, course, material, active_plan)
    stored_reviews = memory.type_reviews(course.id)
    reviewed = library.reviewed_names(course.id)
    reviewed_times = library.reviewed_times(course.id)
    groups: list[TypeGroupView] = []
    for p in planned:
        target = p.input.target
        record = stored_reviews.get(target.name)
        if assign_plan.generic and not p.input.primary and not p.input.extra and record is None:
            continue  # 没有考试方案时跳过既无候选也无历史记录的空题型
        state = chapter_state(record, p.fingerprint, p.legacy_fingerprint)
        if record is not None and unclassified_pending > 0 and not rules.active:
            state = "stale"  # 归类缓存已过期或有新未归类知识点：已生成题型需随新归类更新（旧规则路径照旧）
        data = StoredTypeGroup.model_validate_json(record.result_json) if record else None
        by_key = {entry.key: entry for entry in data.entries} if data else {}
        # stale / missing 时只复用 kp_name 与当前知识点匹配的旧正文（课程记忆重建后 K 编号会复用）
        reuse_all = state in ("ready", "upgradable")

        def pick(kp: KnowledgePoint) -> StoredTypeEntry | None:
            entry = by_key.get(kp.key)
            if entry is None or not entry.generated:
                return None
            return entry if reuse_all or stored_entry_matches(entry, kp) else None

        def summary(kp: KnowledgePoint) -> str:
            return points_by_key.get(kp.key) or material.fallback_summary(kp) or "待补"

        def fallback(kp: KnowledgePoint) -> str:
            parts = p.input.members.get(kp.key)
            if parts:  # 合成的大题还没生成：依次列出组成它的知识点的要点
                return "\n\n".join(f"**{part.name}**\n\n{summary(part)}" for part in parts)
            return summary(kp)

        entries = [_type_entry_view(material, kp, pick(kp), reviewed, reviewed_times, fallback(kp), selection)
                   for kp in p.input.primary]
        extra_entries = [_type_entry_view(material, kp, None, reviewed, reviewed_times, fallback(kp), selection)
                         for kp in p.input.extra]
        groups.append(TypeGroupView(
            question_type=target.name, type_key=target.key, plan_row=target.plan_row, rules=target.rules,
            strategy_md=data.strategy_md if data else "", entries=entries, extra_entries=extra_entries,
            state=state, generated_at=record.created_at if record else "", model=record.model if record else "",
            global_rules=global_rules, slots=slots.get(target.name),
        ))
    book = TypeReviewBook(
        groups=groups, generic=assign_plan.generic, classified=classified,
        unclassified_pending=unclassified_pending,
        single_type_hint=(not assign_plan.generic) and len(assign_plan.targets) == 1,
        allocation=allocation.diagnostics if allocation is not None else None,
        no_suitable=no_suitable,
        rule_reasons=tuple(rules.reasons),
        needs_judgement=judged_pending is None and bool(assign_plan.points),
        points=len(material.tree),
        merge_hints=selection.hints if selection is not None else (),
    )
    return book, material, assign_plan, planned


def type_review_book(library: Library, course: Course) -> TypeReviewBook:
    """整门课按题型的复习讲义：纯读取，不调模型；未生成的条目用模式一要点或各讲笔记原文预览。"""
    book, _, _, _ = type_review_book_with_plan(library, course)
    return book


def judgement_notice(book: TypeReviewBook) -> str:
    """题型还要不要重新判断，网页和导出的文件用同一句话；不用时为空。"""
    if book.needs_judgement:
        return "还没有综合判断题型"
    if not book.unclassified_pending:
        return ""
    if book.unclassified_pending >= book.points:  # 上次判断以后笔记改过，整门课都要重看一遍
        return "笔记有变动，题型要重新判断一次"
    return f"有 {book.unclassified_pending} 个知识点还没分到题型里"


def answers_notice(stale: int, missing: int) -> str:
    """答案旧了、还没写的各有几种题型，网页和导出的文件用同一句话；都写好了时为空。"""
    parts = [f"{stale} 种题型的答案写好以后笔记又更新过" if stale else "",
             f"{missing} 种题型的答案还没写，先显示笔记里的要点" if missing else ""]
    return "；".join(part for part in parts if part)


def _export_notice(book: TypeReviewBook, states: Sequence[str]) -> str:
    """导出文件开头的一句提醒：只说这份文件里真有的题型；题型判断是全课的事，单独下载一种题型也写。"""
    judge = judgement_notice(book) if book.unclassified_pending else ""
    answers = answers_notice(states.count("stale"), states.count("missing"))
    if not judge and not answers:
        return ""
    return "。".join(part for part in (judge, answers) if part) + "。在课程书架里更新题型和答案以后，再导出一次就是新的。"


def render_type_review_markdown(course: Course, book: TypeReviewBook, *, focus_only: bool = False,
                                question_type: str = "", title: str = "", said: bool = True) -> str:
    """总复习（按题型）.md：全局答题要求只在开头写一次，各题型下只写专属要求与答题内容。

    开头最多一句提醒（说法和网页一样）；题型是怎么分的、老师原话都只在网页上看，不写进文件。
    答题要求只来自考试方案；模型自由发挥的 strategy_md 不导出（它写出来全是放之四海皆准的套话）。
    question_type 命中某个题型时只导出这一组（未命中回退全部组，不报错）；focus_only 只留 ★★ 及以上
    并清空「其余候选知识点」。书库磁盘上的 总复习-按题型.md 始终是全量。title、said 见 render_review_markdown。
    """
    wanted = question_type.strip()
    groups = [group for group in book.groups if group.question_type == wanted] if wanted else list(book.groups)
    if not groups:
        groups, wanted = list(book.groups), ""
    heading = f"总复习（{wanted}）" if wanted else "总复习（按题型）"
    if focus_only:
        heading = heading[:-1] + " · 重点）"
    lines = [f"# {course.name} · {title or heading}", ""]
    if book.generic:
        lines += ["> 还没填考什么题型，先按常见的选择、填空、名词解释、简答、论述、计算来分。", ""]
    # P4：先做题型与星级筛选，按这份文件实际输出的主项写提醒
    output: list[tuple[TypeGroupView, list[TypeEntryView], list[TypeEntryView]]] = []
    for group in groups:
        entries = [entry for entry in group.entries if entry.level >= 2] if focus_only else group.entries
        extras = [] if focus_only else group.extra_entries
        if entries or extras:
            output.append((group, entries, extras))
    notice = _export_notice(book, [group.state for group, entries, _extras in output if entries])
    if notice:
        lines += [f"> {notice}", ""]
    if book.rule_reasons:
        lines += ["> 分配规则未生效：" + "；".join(book.rule_reasons), ""]
    global_rules = book.groups[0].global_rules if book.groups else ()
    if global_rules:
        lines += ["**通用答题要求**", ""] + [f"- {rule}" for rule in global_rules]
    for group, entries, extras in output:
        brief = type_brief(group.plan_row) if group.plan_row else ""
        lines += ["", f"## {group.question_type}" + (f"（{brief}）" if brief else "")]
        rules = [rule for rule in group.rules if rule not in global_rules]
        if rules:
            lines += ["", "**本题答题要求**", ""] + [f"- {rule}" for rule in rules]
        for entry in entries:
            shown = display_aliases(entry.aliases, entry.name)
            lines += ["", f"### {entry.name} {entry.tier}", *([f"又称：{'、'.join(shown)}"] if shown else []),
                      *(told_lines(entry) if said else []), "",
                      demote_headings(entry.answer_md, REVIEW_TITLE_LEVEL),
                      *entry_detail_lines(entry, include_examples=False)]
        if extras:
            lines += ["", "#### 其余候选知识点", ""]
            lines += [f"- {entry.name} {entry.tier}" for entry in extras]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)) + "\n"
