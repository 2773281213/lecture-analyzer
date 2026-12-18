"""按考试方案的结构化规则解析分配约束（纯函数，不依赖书库/模型；阶段 C/D 共用）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from ..exam_plans import ExamPlan, normalize_plan_types


@dataclass(frozen=True)
class AllocGroup:
    """已解析好的一个章节分组（rest 已展开成具体章名）。"""

    label: str
    chapters: tuple[str, ...]
    percent: float


@dataclass(frozen=True)
class AllocRules:
    """分配器要用的规则集合；active 为假时按无规则走旧逻辑。"""

    exclusive: bool  # 同一知识点只出一种题型
    groups: tuple[AllocGroup, ...]  # 空 = 不按章节配比（全课一个组、无比例）
    cover_chapters: bool  # 章节分布生效或 min_per_chapter>=1
    cover_required: bool  # 仅 min_per_chapter>=1 时 True（未满足才算违反要求）
    type_weights: dict[str, float] | None  # 方案题型都有 total_points>0 → 分值；否则都有 count>0 → 题数；否则 None
    active: bool  # 是否有任一规则生效
    reasons: tuple[str, ...] = ()  # 规则不生效的原因（页面与诊断共用）
    warnings: tuple[str, ...] = ()  # 生效但需要复核的提示


def hamilton(total: int, weights: Sequence[float]) -> list[int]:
    """最大余数法把 total 按权重分成整数：先 floor，再按余数降序、并列按输入顺序补齐。"""
    if not weights:
        return []
    if total <= 0:
        return [0] * len(weights)
    weight_sum = sum(weights) or 1.0
    scaled = [w / weight_sum for w in weights]
    floors = [int(scaled[i] * total) for i in range(len(weights))]
    remainders = [scaled[i] * total - floors[i] for i in range(len(weights))]
    order = sorted(range(len(weights)), key=lambda i: (-remainders[i], i))
    for i in order[: max(0, total - sum(floors))]:
        floors[i] += 1
    return floors


def allocation_rules(
    plan: ExamPlan | None,
    chapters_in_order: Sequence[str],
    *,
    has_unconfirmed_edits: bool = False,
) -> AllocRules:
    """把方案里的结构化规则解析成分配器要用的规则（§3.1 + M3/M4）。

    - 互斥：single_type_per_kp=True 即生效；
    - 章节分布：至少一组、非 rest 组都已绑定且章名存在、组间不重叠、百分比全 > 0 且合计 100；
      展开 rest 后当前课程记忆的每一章必须恰好属于一个组（M4），否则不生效并给原因；
    - 每章保底：min_per_chapter>=1 或章节分布生效时尝试每章至少一条（只有前者才算「必须」）。
    - 方案有未确认修改时，三项规则一律不生效（M3）。
    """
    if plan is None:
        return AllocRules(False, (), False, False, None, False)
    reasons: list[str] = []
    if has_unconfirmed_edits:
        reasons.append("方案有未确认的修改，规则暂停生效，请点保存并确认")
        return AllocRules(False, (), False, False, None, False, tuple(reasons))

    exclusive = bool(plan.single_type_per_kp)
    cover_required = plan.min_per_chapter >= 1
    groups: tuple[AllocGroup, ...] = ()
    distribution_active = False
    warnings: list[str] = []
    if plan.chapter_weights:
        distribution_active, groups, reasons, warnings = _resolve_distribution(plan.chapter_weights, chapters_in_order)
    cover_chapters = distribution_active or cover_required
    active = exclusive or distribution_active or cover_required
    return AllocRules(
        exclusive=exclusive,
        groups=groups,
        cover_chapters=cover_chapters,
        cover_required=cover_required,
        type_weights=_type_weights(plan),
        active=active,
        reasons=tuple(reasons),
        warnings=tuple(warnings),
    )


def _resolve_distribution(
    weights, chapters_in_order: Sequence[str],
) -> tuple[bool, tuple[AllocGroup, ...], list[str], list[str]]:
    """解析章节分布；返回 (是否生效, 分组, 不生效原因, 提示)。"""
    memory = list(dict.fromkeys(chapters_in_order))
    memory_set = set(memory)
    reasons: list[str] = []
    warnings: list[str] = []
    if not weights:
        return False, (), reasons, warnings
    if sum(1 for w in weights if w.chapter_range == "rest") > 1:
        reasons.append("最多只能有一个「其余章节」分组")
        return False, (), reasons, warnings
    labels = [w.label or ("其余章节" if w.chapter_range == "rest" else "未命名分组") for w in weights]
    if len(set(labels)) != len(labels):
        reasons.append("分组名称不能重复")
        return False, (), reasons, warnings

    bound: dict[str, list[str]] = {}
    seen: set[str] = set()
    for w, label in zip(weights, labels):
        if w.chapter_range == "rest":
            continue
        chapters = [c for c in dict.fromkeys(w.chapters) if c in memory_set]
        if len(chapters) < len(dict.fromkeys(w.chapters)):
            warnings.append(f"「{label}」有章节在课程记忆中已不存在，请复核")
        if not chapters:
            reasons.append(f"「{label}」尚未选择对应章节")
            return False, (), reasons, warnings
        if seen & set(chapters):
            reasons.append("有章节被分到多个组")
            return False, (), reasons, warnings
        seen |= set(chapters)
        bound[label] = chapters

    if any(w.percent <= 0 for w in weights):
        reasons.append("每个分组的占比都要大于 0")
        return False, (), reasons, warnings
    if abs(sum(w.percent for w in weights) - 100) > 0.01:
        reasons.append("各组占比合计必须等于 100%")
        return False, (), reasons, warnings

    rest_weight = next((w for w in weights if w.chapter_range == "rest"), None)
    rest_label = labels[weights.index(rest_weight)] if rest_weight is not None else ""
    rest_chapters = [c for c in memory if c not in seen]
    if rest_weight is not None:
        bound[rest_label] = rest_chapters
    elif rest_chapters:
        missing = "、".join(f"第{memory.index(name) + 1}章《{name}》未分组" for name in rest_chapters)
        reasons.append(missing)
        return False, (), reasons, warnings

    groups = tuple(
        AllocGroup(label=label, chapters=tuple(bound.get(label, ())), percent=w.percent)
        for label, w in zip(labels, weights)
    )
    return True, groups, reasons, warnings


def _type_weights(plan: ExamPlan) -> dict[str, float] | None:
    """题型软配额权重：有效题型都有 total_points>0 用分值占比；否则都有 count>0 用题数占比；否则 None。"""
    types = normalize_plan_types(plan).question_types
    valid = [t for t in types if t.name.strip() and not (t.key == "other" and t.name.strip() == "其他")]
    if not valid:
        return None
    if all(t.total_points > 0 for t in valid):
        total = sum(t.total_points for t in valid)
        return {t.name: t.total_points / total for t in valid}
    if all(t.count > 0 for t in valid):
        total = sum(t.count for t in valid)
        return {t.name: t.count / total for t in valid}
    return None
