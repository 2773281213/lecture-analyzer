"""总复习（按题型）：把一门课的知识点按题型归类，再按题型整理答题内容。

模式二与模式一（按章节）共用同一份材料与评分：
- 先按考试方案的题型给知识点归类：笔记里已按方案标注的题型直接用，没标注的交给模型轻量归类一次；
- 再按题型收集候选知识点，按重要程度和评分排序，组装成与模式一同构的模型输入（K / L / Q / E / M 编号）；
- 本模块只负责规划（3a）；按题型调用模型生成、落库与渲染在 3b 中实现。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Sequence

from pydantic import BaseModel

from ..config import ScoringConfig
from ..exam_plans import ExamPlan, ExamPlanStore, PlanQuestionType, normalize_type
from ..knowledge import CourseMemory, KnowledgePoint, StoredTypeMap
from ..library import Course, Library
from ..llm import LLMError, LLMResult, TextPart, Usage, billed_profile
from ..parallel import run_ordered
from ..prompts import load_prompt
from ..render import ROLE_LABELS, zh_aliases
from ..schemas import KPTypeClassification, TypeReviewGroup
from ..textnorm import normalize_zh
from .extract import instructions_block
from .integrate import parse_key
from .memory import Assembled, Item, Section, assemble, input_budget, snippet, trimmed_note
from .report_render import type_brief
from .review import (
    CourseMaterial,
    ReviewContext,
    chapter_state,
    clean_review_text,
    entry_sources,
    example_items,
    example_views,
    extract_numbers,
    format_quote_line,
    hit_view,
    kp_line,
    kp_priority_of,
    lecture_items,
    material_items,
    ordered_quotes,
    quote_items,
    quote_view,
    review_book,
    review_state,
    source_view,
    strip_repeated_title,
)
from .scoring import score_course

DEFAULT_QUESTION_TYPES: tuple[str, ...] = ("选择题", "填空题", "名词解释", "简答题", "论述题", "计算题")
_TYPE_KEYS = {"选择题": "choice", "填空题": "fill", "名词解释": "term", "简答题": "short",
              "论述题": "essay", "计算题": "calculation"}

TYPE_FORMAT_GUIDES = {
    "term": "写成 1–2 句可以直接默写的标准定义（本质属性 + 核心特征、机制或意义），**加粗**必答关键词；"
            "必要时补一句与易混概念的区别。",
    "choice": "列出高频考点结论和关键数值、比例、首选药物等；易混概念用 2–3 列简表或「A 与 B」对比；"
              "写出典型干扰项和易错点。",
    "fill": "用紧凑短句列出可能被挖空的关键词、数值、代表药物或菌种或部位，**加粗**最可能挖空的词。",
    "judge": "列出容易出成正误判断的说法（偷换概念、绝对化表述），写清正确结论和常见错误说法。",
    "short": "编号分点 3–6 点，每点先写**加粗**的踩分关键词，再用一句话解释。",
    "essay": "用「总—分—总」提纲：**总述**（概念、地位）→ **分述**（机制、分类对比、应用、影响因素，分点）→ **小结**。",
    "calculation": "核心公式（LaTeX）→ 符号含义与单位 → 解题步骤 → 易错点；输入里有例题时点明解题套路。",
    "case": "判断或诊断依据 → 机制分析 → 首选处理或用药及依据 → 禁忌与注意事项。",
    "other": "结合考试方案对这种题型的说明和答题要求，写出结构化的答题要点。",
}

MIN_TYPE_KPS = 10
MAX_TYPE_BATCH = 20


@dataclass(frozen=True)
class TargetType:
    """一种要整理的题型：方案里的题型行，或回退到通用 6 题型。"""

    name: str  # 展示用题型名，如「A1 型选择题」或「选择题」
    key: str  # 归一化题型代码，见 exam_plans.QUESTION_TYPES
    plan_row: dict[str, Any] | None  # 方案题型行；通用题型时为 None
    rules: tuple[str, ...]  # 适用于本题型的答题要求（含全局要求）


@dataclass
class TypeAssignmentPlan:
    targets: list[TargetType]
    generic: bool  # True 表示方案无有效题型、回退通用 6 题型
    note_map: dict[int, list[str]]  # 来自笔记的有效映射 {kp.key: [题型名, ...]}
    unclassified: list[KnowledgePoint]  # 映射后无任何题型的非排除知识点
    classify_fp: str  # 对 unclassified 算出的归类指纹；unclassified 为空时为 ""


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

    def fingerprint(self, system: str) -> str:
        """按未裁剪的材料计算，材料或提示词变了指纹就变；预切好的子输入不参与。"""
        text = system + "\n".join(item.full for section in self.sections for item in section.items)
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


class StoredTypeEntry(BaseModel):
    key: int
    answer_md: str
    signals: list[int]
    examples: list[list[int]]
    generated: bool


class StoredTypeGroup(BaseModel):
    strategy_md: str
    entries: list[StoredTypeEntry]


class StoredTypeAssignments(BaseModel):
    """轻量归类缓存的存储格式（存进 review_type_map.result_json）。"""

    assignments: dict[int, list[str]]


@dataclass
class TypeEntryView:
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


@dataclass
class TypeGroupView:
    question_type: str  # 题型展示名
    type_key: str  # 题型代码
    plan_row: dict[str, Any] | None
    rules: tuple[str, ...]
    strategy_md: str
    entries: list[TypeEntryView]  # primary 候选条目
    extra_entries: list[TypeEntryView]  # extra 折叠条目（复用模式一要点）
    state: str  # "ready" | "stale" | "missing"
    generated_at: str
    model: str


@dataclass
class TypeReviewBook:
    groups: list[TypeGroupView]
    generic: bool  # True 表示使用通用 6 题型
    classified: int  # 当前有多少知识点采用模型轻量归类结果
    unclassified_pending: int  # 还有多少非排除知识点尚未归类（或归类缓存过期）
    single_type_hint: bool  # 非通用且方案只有 1 种有效题型时为 True


def _plan_row(item: PlanQuestionType) -> dict[str, Any]:
    """方案题型行的展示字段；与网页表格的列保持一致。"""
    return {"name": item.name, "count": item.count, "points_each": item.points_each,
            "total_points": item.total_points, "share": item.share, "note": item.note}


def _rules_for(plan: ExamPlan | None, name: str) -> tuple[str, ...]:
    """本题型的答题要求：对所有题型都适用的全局要求，加上写明适用于该题型名称的要求。"""
    if plan is None:
        return ()
    rules: list[str] = []
    for rule in plan.answer_rules:
        text = rule.text.strip()
        if not text:
            continue
        question_type = rule.question_type.strip()
        if not question_type or question_type == name:
            rules.append(text)
    return tuple(dict.fromkeys(rules))


def _generic_targets(plan: ExamPlan | None) -> list[TargetType]:
    return [TargetType(name, key, None, _rules_for(plan, name)) for name, key in _TYPE_KEYS.items()]


def resolve_target_types(plan: ExamPlan | None) -> tuple[list[TargetType], bool]:
    """方案里的有效题型；方案没有或只有「其他」占位行时回退通用 6 题型。"""
    if plan is None:
        return (_generic_targets(plan), True)
    rows = [item for item in plan.question_types if not (item.key == "other" and item.name.strip() == "其他")]
    if not rows:
        return (_generic_targets(plan), True)
    targets = [TargetType(item.name, item.key, _plan_row(item), _rules_for(plan, item.name)) for item in rows]
    return (targets, False)


def map_note_types(raw_types: Sequence[str], targets: Sequence[TargetType]) -> list[str]:
    """笔记里的题型 → 方案题型名：先按名称精确匹配，再按归一化题型代码匹配；按 targets 顺序去重。"""
    by_name = {target.name: target for target in targets}
    resolved: list[TargetType] = []
    for raw in raw_types:
        text = raw.strip()
        if not text or text == "其他":
            continue
        target = by_name.get(text)
        if target is None:
            target = next((t for t in targets if t.key != "other" and normalize_type(text) == t.key), None)
        if target is not None and target not in resolved:
            resolved.append(target)
    return [target.name for target in targets if target in resolved]


def build_classify_system_prompt(course: Course, targets: Sequence[TargetType]) -> str:
    """轻量归类用的系统提示词。"""
    return load_prompt(
        "review_classify",
        subject=course.settings.subject,
        teaching=course.settings.teaching_description,
        instructions=instructions_block(course.instructions),
        target_types="、".join(target.name for target in targets),
    )


def build_type_system_prompt(course: Course, target: TargetType) -> str:
    """按题型整理答题内容的系统提示词；提示词变了指纹也要变。"""
    settings = course.settings
    rules = "\n".join(f"- {rule}" for rule in target.rules) if target.rules else "无"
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
    )


def _classify_item(material: CourseMaterial, kp: KnowledgePoint) -> Item:
    """轻量归类输入里的一条知识点：编号、名称、摘要，有例题时标「含例题」。"""
    line = f"[K{kp.key}] {kp.name}｜{snippet(material.fallback_summary(kp), 120)}"
    if material.examples.get(kp.key):
        line += "｜含例题"
    return Item(line, line)


def _classify_fingerprint(course: Course, targets: Sequence[TargetType], items: Sequence[Item]) -> str:
    """归类指纹 = 系统提示词 + 全部未归类知识点的输入；材料或提示词变了就变。"""
    text = build_classify_system_prompt(course, targets) + "\n".join(item.full for item in items)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def build_assignment_plan(library: Library, course: Course, material: CourseMaterial) -> TypeAssignmentPlan:
    """先合并笔记里已按方案标注的题型，剩下的非排除知识点交给模型轻量归类。"""
    targets, generic = resolve_target_types(ExamPlanStore(library).active(course))
    note_map: dict[int, list[str]] = {}
    unclassified: list[KnowledgePoint] = []
    for kp in material.tree:
        if kp_priority_of(material, kp) <= 0:
            continue
        mapped = map_note_types(material.kp_question_types(kp), targets)
        if mapped:
            note_map[kp.key] = mapped
        else:
            unclassified.append(kp)
    items = [_classify_item(material, kp) for kp in unclassified]
    classify_fp = _classify_fingerprint(course, targets, items) if items else ""
    return TypeAssignmentPlan(targets, generic, note_map, unclassified, classify_fp)


def cached_assignments(
    stored: StoredTypeMap | None, fingerprint: str, targets: Sequence[TargetType]
) -> dict[int, list[str]] | None:
    """解析归类缓存；指纹一致才返回，并只保留仍在 targets 里的题型名。"""
    if stored is None or stored.fingerprint != fingerprint:
        return None
    try:
        data = StoredTypeAssignments.model_validate_json(stored.result_json)
    except ValueError:
        return None
    valid_names = {target.name for target in targets}
    result: dict[int, list[str]] = {}
    for key, types in data.assignments.items():
        result[key] = list(dict.fromkeys(name for name in types if name in valid_names))
    return result


_REFERENCE = re.compile(r"^\s*[A-Za-z]\s*\d+\s*$")


def typed_references(values: Sequence[str], prefix: str) -> list[str]:
    """只保留以指定字母前缀开头的引用编号（忽略大小写和空白），供 extract_numbers 解析。"""
    wanted = prefix.upper()
    return [value for value in values
            if _REFERENCE.match(value or "")
            and re.sub(r"\s+", "", value or "").upper().startswith(wanted)]


def _resolve_classification(output: KPTypeClassification, plan: TypeAssignmentPlan) -> dict[int, list[str]]:
    """只保留未归类知识点的有效题型（每知识点前 3 个去重）；模型漏写的知识点记为没有适合题型。"""
    unclassified = {kp.key for kp in plan.unclassified}
    valid_names = {target.name for target in plan.targets}
    result: dict[int, list[str]] = {}
    for item in output.assignments:
        key = parse_key(item.kp)
        if key is None or key not in unclassified or key in result:
            continue
        types: list[str] = []
        for name in item.question_types:
            text = name.strip()
            if text in valid_names and text not in types:
                types.append(text)
            if len(types) >= 3:
                break
        result[key] = types
    for key in unclassified:
        result.setdefault(key, [])
    return result


def ensure_type_assignments(
    ctx: ReviewContext, course: Course, plan: TypeAssignmentPlan, material: CourseMaterial,
    *, regenerate_all: bool = False,
) -> tuple[dict[int, list[str]], int]:
    """补齐归类：没有未归类知识点时清掉旧缓存；否则查缓存，缓存失效就调一次模型并落库。

    返回 (完整映射 {kp.key: [题型名, ...]}, 本次被归类或缓存命中的知识点数)。
    """
    memory = CourseMemory(ctx.library)
    if not plan.unclassified:
        if memory.type_map(course.id) is not None:
            memory.clear_type_map(course.id)
        return (dict(plan.note_map), 0)

    stored = memory.type_map(course.id)
    if not regenerate_all and stored is not None:
        cached = cached_assignments(stored, plan.classify_fp, plan.targets)
        if cached is not None:
            return ({**plan.note_map, **cached}, len(cached))

    system = build_classify_system_prompt(course, plan.targets)
    items = [_classify_item(material, kp) for kp in plan.unclassified]
    ask = "请为下面每个课程知识点选择最适合出成的 1–3 种题型。"
    profile = ctx.provider.profile
    assembled = assemble(
        [Section("课程知识点", items, trim_rank=1, trim_note="输入超出预算，已精简：{count} 个知识点")],
        input_budget(profile, ctx.budget),
        profile,
        fixed_chars=len(system) + len(ask),
    )
    try:
        result = ctx.provider.generate_structured(
            [TextPart(assembled.text), TextPart(ask)], KPTypeClassification, system=system, effort=ctx.effort
        )
    except LLMError as exc:
        # 失败请求已消耗的用量也要记账；0 用量由 log_call 跳过
        ctx.library.log_call(None, "review", profile, exc.usage, course_id=course.id)
        raise
    used = billed_profile(result, ctx.provider.profile)
    classified = _resolve_classification(result.output, plan)
    memory.save_type_map(course.id, plan.classify_fp,
                         StoredTypeAssignments(assignments=classified).model_dump_json(), used)
    ctx.library.log_call(None, "review", used, result.usage, course_id=course.id)
    return ({**plan.note_map, **classified}, len(classified))


def _first_seq(kp: KnowledgePoint) -> int:
    return min((a.seq for a in kp.appearances), default=10**6)


def _chunks(values: Sequence[KnowledgePoint], size: int) -> list[list[KnowledgePoint]]:
    return [list(values[start:start + size]) for start in range(0, len(values), size)]


def _type_group_input(material: CourseMaterial, target: TargetType, primary: Sequence[KnowledgePoint],
                      extra: Sequence[KnowledgePoint] = ()) -> TypeGroupInput:
    """为一个题型的候选知识点组装模型输入；每个子输入独立编号 K / L / Q / E / M。"""
    data = TypeGroupInput(target=target, primary=list(primary), extra=list(extra), sections=[])
    kp_items: list[Item] = []
    lecture_entries: list[Item] = []
    quote_entries: list[Item] = []
    example_entries: list[Item] = []
    material_entries: list[Item] = []
    for kp in primary:
        priority = kp_priority_of(material, kp)
        line = kp_line(material, kp, priority)
        kp_items.append(Item(line, line))
        lecture_entries += lecture_items(material, kp, data, keep=priority)
        quote_entries += quote_items(material, kp, data)
        example_entries += example_items(material, kp, data)
        material_entries += material_items(material, kp, data.materials)
    data.sections = [
        Section("本题型知识点", kp_items),
        Section("各讲讲解", lecture_entries, trim_rank=3),
        Section("老师原话（已与录音转写核对）", quote_entries, trim_rank=2),
        Section("例题与课程资料题目", example_entries + material_entries, trim_rank=1),
    ]
    return data


def plan_type_review(
    library: Library, course: Course, regenerate_all: bool = False, *,
    assignments: dict[int, list[str]] | None = None, material: CourseMaterial | None = None,
) -> list[PlannedTypeGroup]:
    """按题型规划复习内容：归并笔记与缓存映射、打分、选重点候选并组装输入（不调模型）。"""
    material = material or CourseMaterial(library, course)
    if assignments is None:
        plan = build_assignment_plan(library, course, material)
        stored = CourseMemory(library).type_map(course.id)
        cached = cached_assignments(stored, plan.classify_fp, plan.targets) if stored is not None else None
        assignments = {**plan.note_map, **(cached or {})}
        targets = plan.targets
    else:
        targets, _ = resolve_target_types(ExamPlanStore(library).active(course))

    priority = {kp.key: kp_priority_of(material, kp) for kp in material.tree}
    scoring = score_course(library, course, ScoringConfig())
    scores = {item.kp.key: item.score for item in scoring.ranked}
    stored = CourseMemory(library).type_reviews(course.id)
    planned: list[PlannedTypeGroup] = []
    for target in targets:
        candidates = [kp for kp in material.tree
                      if priority[kp.key] > 0 and target.name in assignments.get(kp.key, [])]
        ordered = sorted(candidates, key=lambda kp: (-priority[kp.key], -scores.get(kp.key, 0.0),
                                                     _first_seq(kp), kp.key))
        high = [kp for kp in ordered if priority[kp.key] >= 2]
        primary = list(high)
        stars = [kp for kp in ordered if priority[kp.key] == 1]
        if len(primary) < MIN_TYPE_KPS:
            primary += stars[:MIN_TYPE_KPS - len(primary)]
        primary_keys = {kp.key for kp in primary}
        extra = [kp for kp in ordered if kp.key not in primary_keys]

        data = _type_group_input(material, target, primary, extra)
        if len(primary) > MAX_TYPE_BATCH:
            data.batches = [_type_group_input(material, target, chunk)
                            for chunk in _chunks(primary, MAX_TYPE_BATCH)]
        system = build_type_system_prompt(course, target)
        fingerprint = data.fingerprint(system)
        record = stored.get(target.name)
        needed = bool(primary) and (regenerate_all or record is None or record.fingerprint != fingerprint)
        planned.append(PlannedTypeGroup(data, fingerprint, needed))
    return planned


def resolve_type_group(output: TypeReviewGroup, group: TypeGroupInput) -> StoredTypeGroup:
    """只保留本题型 primary 里的知识点；引用换成书库位置，无效的丢弃；模型漏写的知识点由代码补上。"""
    names = {kp.key: kp.name for kp in group.primary}
    labels = group.labels()
    entries: dict[int, StoredTypeEntry] = {}
    for entry in output.entries:
        key = parse_key(entry.kp)
        if key not in names or key in entries:
            continue
        entries[key] = StoredTypeEntry(
            key=key,
            answer_md=strip_repeated_title(clean_review_text(entry.answer_md, labels), names[key]),
            signals=list(dict.fromkeys(
                group.quotes[n] for n in extract_numbers(typed_references(entry.emphasis, "Q")) if n in group.quotes
            )),
            examples=[list(ex) for ex in dict.fromkeys(
                group.examples[n] for n in extract_numbers(typed_references(entry.examples, "E")) if n in group.examples
            )],
            generated=True,
        )
    ordered = [entries.get(kp.key) or StoredTypeEntry(key=kp.key, answer_md="", signals=[], examples=[],
                                                       generated=False)
               for kp in group.primary]
    return StoredTypeGroup(strategy_md=clean_review_text(output.strategy_md, labels), entries=ordered)


def generate_type_review(ctx: ReviewContext, course: Course, *, regenerate_all: bool = False) -> list[str]:
    """生成需要更新的题型，返回各题型的处理说明；已经不存在的题型一并删除。

    与模式一同一套并发约定：只有模型调用在线程里，落库、记账和进度都在本线程；题型互不依赖，
    先归并笔记与归类缓存，再按题型并发生成。完成一个题型就存一个，中途失败不丢已生成的。
    """
    memory = CourseMemory(ctx.library)
    material = CourseMaterial(ctx.library, course)
    assign_plan = build_assignment_plan(ctx.library, course, material)
    if assign_plan.unclassified:
        ctx.report(f"正在归类 {len(assign_plan.unclassified)} 个未标注知识点的题型…")
        assignments, _ = ensure_type_assignments(ctx, course, assign_plan, material, regenerate_all=regenerate_all)
    else:
        assignments = dict(assign_plan.note_map)
    planned = plan_type_review(ctx.library, course, regenerate_all, assignments=assignments, material=material)
    profile = ctx.provider.profile
    notes: dict[int, str] = {}
    needed = [(index, item) for index, item in enumerate(planned) if item.needed and item.input.primary]

    def write(pair: tuple[int, PlannedTypeGroup]) -> tuple[PlannedTypeGroup, list[tuple[TypeGroupInput, Assembled, LLMResult[TypeReviewGroup]]]]:
        """在线程里只调用模型；输入组装是纯计算，不碰书库。大题型按预切好的批次逐批调用。"""
        _index, item = pair
        batches = item.input.batches or [item.input]
        system = build_type_system_prompt(course, item.input.target)
        results: list[tuple[TypeGroupInput, Assembled, LLMResult[TypeReviewGroup]]] = []
        for position, batch in enumerate(batches):
            ask = (f"请为题型「{item.input.target.name}」整理复习内容。" if position == 0
                   else f"请继续为题型「{item.input.target.name}」整理复习内容（本批只写输入里的知识点）。")
            assembled = assemble(batch.sections, input_budget(profile, ctx.budget), profile,
                                 fixed_chars=len(system) + len(ask))
            provider = ctx.provider if ctx.provider_factory is None else ctx.provider_factory()
            result = provider.generate_structured(
                [TextPart(assembled.text), TextPart(ask)], TypeReviewGroup, system=system, effort=ctx.effort
            )
            results.append((batch, assembled, result))
        return item, results

    def done(index: int, outcome: tuple[PlannedTypeGroup, list[tuple[TypeGroupInput, Assembled, LLMResult[TypeReviewGroup]]]]) -> None:
        item, results = outcome
        entries: dict[int, StoredTypeEntry] = {}
        strategy_md = ""
        trimmed_notes: list[str] = []
        save_profile = None
        for position, (batch, assembled, result) in enumerate(results):
            stored = resolve_type_group(result.output, batch)
            if position == 0:
                strategy_md = stored.strategy_md
            entries.update({entry.key: entry for entry in stored.entries})
            used = billed_profile(result, profile)
            if save_profile is None:
                save_profile = used
            ctx.library.log_call(None, "review", used, result.usage, course_id=course.id)
            if assembled.trimmed:
                trimmed_notes.append(trimmed_note(assembled.trimmed))
        ordered = [entries.get(kp.key) or StoredTypeEntry(key=kp.key, answer_md="", signals=[], examples=[],
                                                           generated=False)
                   for kp in item.input.primary]
        memory.save_type_review(course.id, item.input.target.name, item.input.target.key, item.fingerprint,
                                StoredTypeGroup(strategy_md=strategy_md, entries=ordered).model_dump_json(), save_profile)
        missing = sum(not entry.generated for entry in ordered)
        note = f"{item.input.target.name}：{len(ordered)} 个知识点" + (f"（{missing} 个由程序补全）" if missing else "")
        note += "".join(trimmed_notes)
        ctx.report(note)
        notes[index] = note

    def failed(_index: int, exc: BaseException) -> None:
        # 失败请求已消耗的用量也要记账；0 用量由 log_call 跳过
        if isinstance(exc, LLMError) and exc.usage != Usage():
            ctx.library.log_call(None, "review", profile, exc.usage, course_id=course.id)

    try:
        run_ordered(needed, write, workers=ctx.workers, on_done=done, on_error=failed, stop=ctx.stop)
    finally:
        memory.prune_type_reviews(course.id, [p.input.target.name for p in planned if p.input.primary])
    return [notes[index] for index in sorted(notes)]


def _type_entry_view(
    material: CourseMaterial, kp: KnowledgePoint, entry: StoredTypeEntry | None, reviewed: set[str],
    reviewed_times: dict[str, str] | None, fallback: str,
) -> TypeEntryView:
    """按题型的复习条目：已生成用模型写的答题内容，没生成的复用模式一要点或笔记原文。"""
    entry = entry if entry and entry.generated else None
    signals = material.signals.get(kp.key, [])
    hits = material.hits.get(kp.key, [])
    reviewed_state, days, review_stale = review_state(kp, reviewed, reviewed_times)
    return TypeEntryView(
        key=kp.key, name=kp.name, aliases=kp.aliases, norm_name=normalize_zh(kp.name),
        priority=kp_priority_of(material, kp),
        answer_md=(entry.answer_md if entry else "") or fallback,
        generated=entry is not None, reviewed=reviewed_state,
        sources=[view for source in entry_sources(kp)
                 if (view := source_view(material, kp, *source)) is not None],
        quotes=[quote_view(material, s) for s in ordered_quotes(signals, entry.signals if entry else [])],
        examples=example_views(material, kp, entry.examples if entry else ()),
        materials=[hit_view(hit, include_answer=True) for hit in hits],
        review_days=days,
        review_stale=review_stale,
    )


def type_review_book(library: Library, course: Course) -> TypeReviewBook:
    """整门课按题型的复习讲义：纯读取，不调模型；未生成的条目用模式一要点或各讲笔记原文预览。"""
    memory = CourseMemory(library)
    material = CourseMaterial(library, course)
    assign_plan = build_assignment_plan(library, course, material)
    stored_map = memory.type_map(course.id)
    assignments = dict(assign_plan.note_map)
    classified = 0
    unclassified_pending = 0
    if assign_plan.unclassified:
        cached = cached_assignments(stored_map, assign_plan.classify_fp, assign_plan.targets) \
            if stored_map is not None else None
        unclassified_pending = len(assign_plan.unclassified) \
            if (stored_map is None or stored_map.fingerprint != assign_plan.classify_fp) else 0
        if cached is not None:
            assignments.update(cached)
            classified = len(cached)

    planned = plan_type_review(library, course, assignments=assignments, material=material)
    points_by_key = {entry.key: entry.summary_md for chapter in review_book(library, course)
                     for entry in chapter.entries}
    stored_reviews = memory.type_reviews(course.id)
    reviewed = library.reviewed_names(course.id)
    reviewed_times = library.reviewed_times(course.id)
    groups: list[TypeGroupView] = []
    for p in planned:
        target = p.input.target
        record = stored_reviews.get(target.name)
        if assign_plan.generic and not p.input.primary and not p.input.extra and record is None:
            continue  # 没有考试方案时跳过既无候选也无历史记录的空题型
        state = chapter_state(record, p.fingerprint)
        data = StoredTypeGroup.model_validate_json(record.result_json) if record else None
        by_key = {entry.key: entry for entry in data.entries} if data else {}

        def fallback(kp: KnowledgePoint) -> str:
            return points_by_key.get(kp.key) or material.fallback_summary(kp)

        entries = [_type_entry_view(material, kp, by_key.get(kp.key), reviewed, reviewed_times, fallback(kp))
                   for kp in p.input.primary]
        extra_entries = [_type_entry_view(material, kp, None, reviewed, reviewed_times, fallback(kp))
                         for kp in p.input.extra]
        groups.append(TypeGroupView(
            question_type=target.name, type_key=target.key, plan_row=target.plan_row, rules=target.rules,
            strategy_md=data.strategy_md if data else "", entries=entries, extra_entries=extra_entries,
            state=state, generated_at=record.created_at if record else "", model=record.model if record else "",
        ))
    return TypeReviewBook(
        groups=groups, generic=assign_plan.generic, classified=classified,
        unclassified_pending=unclassified_pending,
        single_type_hint=(not assign_plan.generic) and len(assign_plan.targets) == 1,
    )


def render_type_review_markdown(course: Course, book: TypeReviewBook) -> str:
    """总复习（按题型）.md：按题型列出答题思路、答题要求和各知识点的答题内容。"""
    lines = [f"# {course.name} · 总复习（按题型）", ""]
    if book.generic:
        lines += ["> 本课程没有已确认的考试方案题型，按通用 6 种题型整理。", ""]
    elif book.classified:
        lines += ["> 部分知识点的题型由模型按内容轻量归类。", ""]
    for group in book.groups:
        brief = type_brief(group.plan_row) if group.plan_row else ""
        lines += ["", f"## {group.question_type}" + (f"（{brief}）" if brief else "")]
        if group.state == "stale":
            lines.append("> 本题型内容有更新，复习内容待重新生成。")
        elif group.state == "missing":
            lines.append("> 本题型还没有生成复习内容，下面是各讲笔记原文。")
        if group.rules:
            lines += ["", "**答题要求**", ""] + [f"- {rule}" for rule in group.rules]
        if group.strategy_md:
            lines += ["", group.strategy_md]
        for entry in group.entries:
            stars = "（不考）" if entry.priority == 0 else "★" * entry.priority
            shown = zh_aliases(entry.aliases)
            lines += ["", f"### {entry.name} {stars}", *([f"又称：{'、'.join(shown)}"] if shown else []), "",
                      entry.answer_md]
            if entry.quotes:
                lines += ["", *(format_quote_line(q) for q in entry.quotes)]
            for example in entry.examples:
                lines += ["", f"#### 例题：{example['title']}（第{example['seq']}讲）"]
                if example.get("problem_md"):
                    lines += ["", example["problem_md"].strip()]
                if example.get("solution_md"):
                    lines += ["", "**解答**", "", example["solution_md"].strip()]
            if entry.materials:
                lines.append("")
                for mat in entry.materials:
                    lines.append(f"- 资料：「{mat['title']}」{mat['label']}（{mat['type']}）")
                    content = (mat.get("content_md") or "").strip()
                    if content:
                        lines += [f"  > {row}" if row else "  >" for row in content.splitlines()]
        if group.extra_entries:
            lines += ["", "### 其余候选知识点"]
            for entry in group.extra_entries:
                stars = "（不考）" if entry.priority == 0 else "★" * entry.priority
                lines += ["", f"#### {entry.name} {stars}", "", entry.answer_md]
    return "\n".join(lines) + "\n"
