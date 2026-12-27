"""考点打分：纯代码计算，权重全部可配置（[scoring]），每个知识点都给出分数的构成。

- 课堂：只计通过原话校验的信号，权重 × 强度；
- 资料：往年真题、模拟题、复习提纲、考试通知等里出现的题目，权重 × 分值系数（按同一份资料里分值的中位数折算，0.5–上限）；
- 加分：多讲出现、讲解时长、复习课里出现、课堂和资料里都出现；有已确认的考试方案时，再加「题型匹配」：
  权重 × 知识点适合的各题型（笔记里按方案标注）在方案里的分值占比之和（最多算 1）；
- 老师明确说不考（强度 3）或考试通知说不考、又没有说要考的知识点，分数清零，单独列出；
  较弱的"不考"（如"不用每种都背""这部分了解即可"）往往只排除一部分内容，只扣分，不整体排除。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from statistics import median

from ..config import ScoringConfig
from ..exam_plans import ExamPlan, ExamPlanStore, normalize_plan_types
from ..knowledge import CourseMemory, HistorySignal, KnowledgePoint, LectureCache
from ..library import Course, Library
from ..materials import MATERIAL_KINDS
from ..render import KIND_LABELS, SIGNAL_LABELS
from .materials import ITEM_TYPES, MaterialHit, material_hits

DEFAULT_SIGNAL_WEIGHTS = {
    "exam_hint": 5, "scope_include": 4, "emphasis": 3, "common_mistake": 2, "worked_example": 2, "derivation": 2,
    "homework": 2, "recap": 1, "off_slide": 1, "skipped_slide": -1, "scope_exclude": -1,
}
DEFAULT_MATERIAL_WEIGHTS = {
    "past_exam": 5, "mock_exam": 4, "review_outline": 4, "notice": 3, "exercise": 2, "other": 1,
}
INCLUDE_TYPES = {"exam_hint", "scope_include"}  # 说明要考（课堂信号，或考试通知里的条目）
STRONG_EXCLUDE = 3  # 课堂上"不考"的说法强度达到这个值（明确说不考）才整体排除知识点


@dataclass
class ScorePart:
    label: str  # 构成说明，如「提示考试 强度3 ×5」
    points: float


@dataclass
class KPScore:
    kp: KnowledgePoint
    signals: list[HistorySignal]
    hits: list[MaterialHit]
    parts: list[ScorePart] = field(default_factory=list)
    excluded: bool = False  # 老师或考试通知说不考
    types: list[str] = field(default_factory=list)  # 适合的题型（按考试方案整理的笔记里标注的，归到方案的题型名称）

    @property
    def score(self) -> float:
        return 0.0 if self.excluded else round(sum(part.points for part in self.parts), 2)

    @property
    def lectures(self) -> list[int]:
        return sorted({a.seq for a in self.kp.appearances})

    @property
    def minutes(self) -> float:
        return sum(a.minutes for a in self.kp.appearances)


@dataclass
class Scoring:
    ranked: list[KPScore]  # 按分数从高到低，不含"不考"的
    excluded: list[KPScore]

    def by_key(self) -> dict[int, KPScore]:
        return {item.kp.key: item for item in [*self.ranked, *self.excluded]}


@dataclass(frozen=True)
class Scope:
    """参与打分的范围：哪些讲、哪些资料；None 表示全部。"""

    lecture_ids: frozenset[int] | None = None
    material_ids: frozenset[int] | None = None

    def has_lecture(self, lecture_id: int) -> bool:
        return self.lecture_ids is None or lecture_id in self.lecture_ids

    def has_material(self, material_id: int) -> bool:
        return self.material_ids is None or material_id in self.material_ids


def score_course(library: Library, course: Course, cfg: ScoringConfig, scope: Scope = Scope()) -> Scoring:
    memory = CourseMemory(library)
    kinds = {lecture.id: lecture.kind for lecture in library.lectures(course)}
    signals = _group_signals(memory.history_signals(course), scope)
    hits = {key: [h for h in values if scope.has_material(h.material.id)]
            for key, values in material_hits(library, course).items()}
    factors = _score_factors([h for values in hits.values() for h in values], cfg.max_score_factor)
    # 方案题型先归一（空白「其他」行去掉、名称还是「其他」的行还原成正式题型名），
    # 否则笔记里标注的「名词解释」会被映射成「其他」，报告的分组与打分也跟着错
    plan = ExamPlanStore(library).active(course)
    plan = normalize_plan_types(plan) if plan is not None else None
    cache = LectureCache(library) if plan else None
    scores = []
    for kp in _in_scope(memory.tree(course), scope, hits):
        item = KPScore(kp, signals.get(kp.key, []), hits.get(kp.key, []))
        if plan and cache:
            item.types = plan_types(plan, cache.kp_question_types(kp))
        item.parts = score_parts(item, cfg, kinds, factors) + type_fit_parts(item.types, plan, cfg)
        item.excluded = is_excluded(item)
        scores.append(item)
    ranked = sorted((s for s in scores if not s.excluded), key=lambda s: (-s.score, _first_seq(s), s.kp.key))
    return Scoring(ranked, [s for s in scores if s.excluded])


def _in_scope(
    tree: Sequence[KnowledgePoint], scope: Scope, hits: dict[int, list[MaterialHit]]
) -> list[KnowledgePoint]:
    """所选范围里讲过、或在资料里出现过的知识点；出现记录只保留范围内的讲。"""
    points = []
    for kp in tree:
        appearances = tuple(a for a in kp.appearances if scope.has_lecture(a.lecture_id))
        if appearances or hits.get(kp.key):
            points.append(KnowledgePoint(kp.key, kp.name, kp.chapter, kp.aliases, appearances))
    return points


def _group_signals(history: Sequence[HistorySignal], scope: Scope) -> dict[int, list[HistorySignal]]:
    grouped: dict[int, list[HistorySignal]] = {}
    for signal in history:
        if scope.has_lecture(signal.lecture_id):
            grouped.setdefault(signal.key, []).append(signal)
    return grouped


def _first_seq(item: KPScore) -> int:
    return min((a.seq for a in item.kp.appearances), default=10**6)


def is_excluded(item: KPScore) -> bool:
    return excluded(item.signals, item.hits)


def excluded(signals: Sequence[HistorySignal], hits: Sequence[MaterialHit]) -> bool:
    """老师明确说不考（强度 3）或考试通知说不考，而且没有任何"要考"的说法（总复习的星级也用这条规则）。"""
    notice = {h.item.item_type for h in hits if h.material.kind == "notice"}
    include = bool(notice & INCLUDE_TYPES) or any(s.type in INCLUDE_TYPES for s in signals)
    strong = "scope_exclude" in notice or any(
        s.type == "scope_exclude" and s.strength >= STRONG_EXCLUDE for s in signals
    )
    return strong and not include


# ---------- 题型综合判断用的重要程度（满分 10，每一分都说得出来由） ----------

STRONG_EMPHASIS = 3  # 强调的强度达到这个值算「着重强调」
MATERIAL_STATEMENTS = {  # 资料里出现过，相当于老师说了什么
    "past_exam": (5.0, "往年真题考过"), "mock_exam": (4.0, "模拟题里有"), "review_outline": (4.0, "复习提纲里有"),
}


@dataclass(frozen=True)
class TeachingFacts:
    """算重要程度要看的事实：可以是一个知识点，也可以是合成一道大题的几个知识点合在一起。"""

    signals: tuple[HistorySignal, ...] = ()
    hits: tuple[MaterialHit, ...] = ()
    seqs: frozenset[int] = frozenset()  # 讲过或回头提到过的讲次
    in_final_review: bool = False  # 总复习课又讲到
    minutes: float = 0.0
    pages: int = 0  # 课件页数，只在没有录音时用


@dataclass(frozen=True)
class TimeMarks:
    """全课讲课时长的前四分之一、前一半的分界；没有录音的内容按课件页数看前一半。"""

    top_quarter: float
    top_half: float
    top_half_pages: float


@dataclass(frozen=True)
class Importance:
    parts: tuple[ScorePart, ...] = ()
    excluded: bool = False  # 老师明说不考
    conflict: bool = False  # 既说不考又着重强调：不去掉，标出来让用户自己看

    @property
    def total(self) -> float:
        return round(min(10.0, sum(part.points for part in self.parts)), 2)

    @property
    def brief(self) -> str:
        """给用户看的依据，如「老师说必考，总复习又讲了一遍」。"""
        return "，".join(part.label for part in self.parts)


def scope_conflict(signals: Sequence[HistorySignal], hits: Sequence[MaterialHit] = ()) -> bool:
    """同一个知识点既明确说不考，又说要考或着重强调。"""
    strong = any(s.type == "scope_exclude" and s.strength >= STRONG_EXCLUDE for s in signals) or any(
        h.material.kind == "notice" and h.item.item_type == "scope_exclude" for h in hits)
    return strong and (not excluded(signals, hits) or any(
        s.type == "emphasis" and s.strength >= STRONG_EMPHASIS for s in signals))


def _share_mark(values: Sequence[float], share: float) -> float:
    """排在前 share 的最小值；没有数据时为无穷大（谁都不算）。"""
    ordered = sorted((v for v in values if v > 0), reverse=True)
    count = int(len(values) * share)
    return ordered[min(count, len(ordered)) - 1] if ordered and count else float("inf")


def time_marks(facts: Sequence[TeachingFacts]) -> TimeMarks:
    recorded = [f.minutes for f in facts if f.minutes > 0]
    return TimeMarks(_share_mark(recorded, 0.25), _share_mark(recorded, 0.5),
                     _share_mark([f.pages for f in facts if f.pages > 0], 0.5))


def statement_part(signals: Sequence[HistorySignal], hits: Sequence[MaterialHit] = ()) -> ScorePart | None:
    """老师说了什么：只取最强的一句，不累加。"""
    found: list[ScorePart] = []
    for signal in signals:
        strong = signal.strength >= 3
        if signal.type == "exam_hint":
            found.append(ScorePart("老师说必考", 5) if strong else ScorePart("老师说会考", 4))
        elif signal.type == "scope_include":
            found.append(ScorePart("老师说一定要考", 5) if strong else ScorePart("老师说在考试范围里", 4))
        elif signal.type == "homework" and (strong or "整理" in signal.quote + signal.meaning):
            found.append(ScorePart("老师让大家整理", 5))
        elif signal.type == "emphasis" and signal.strength >= STRONG_EMPHASIS:
            found.append(ScorePart("老师着重强调", 3))
        elif signal.type in {"emphasis", "common_mistake", "worked_example", "derivation", "homework"}:
            found.append(ScorePart("老师强调过", 2))
    for hit in hits:
        if hit.item.item_type == "scope_exclude":
            continue
        if hit.material.kind in MATERIAL_STATEMENTS:
            points, label = MATERIAL_STATEMENTS[hit.material.kind]
            found.append(ScorePart(label, points))
        elif hit.material.kind == "notice" and hit.item.item_type in INCLUDE_TYPES:
            found.append(ScorePart("考试通知里点到", 4))
    return max(found, key=lambda part: part.points, default=None)


def _time_part(facts: TeachingFacts, marks: TimeMarks) -> ScorePart | None:
    if facts.minutes > 0:
        if facts.minutes >= marks.top_quarter:
            return ScorePart("讲得很细", 1.5)
        return ScorePart("讲得较细", 0.8) if facts.minutes >= marks.top_half else None
    return ScorePart("课件篇幅较多", 0.5) if facts.pages and facts.pages >= marks.top_half_pages else None


def shared_statement(
    items: Sequence[tuple[str, float, Sequence[HistorySignal], Sequence[MaterialHit]]],
) -> ScorePart | None:
    """合成的大题里老师说了什么；items 是每个知识点的 (名称, 讲课分钟数, 原话, 资料题)。

    老师那句话往往只说其中一条，按这一条占的讲课时长折算：一个小点被强调，不等于整道大题必考。
    """
    found = [(name, minutes, statement_part(signals, hits)) for name, minutes, signals, hits in items]
    said = [(name, part) for name, _, part in found if part is not None]
    if not said:
        return None
    weights = [minutes for _, minutes, _ in found]
    if sum(weights) <= 0:
        weights = [1.0] * len(found)
    points = sum(weight * part.points for weight, (_, _, part) in zip(weights, found) if part) / sum(weights)
    name, strongest = max(said, key=lambda item: item[1].points)
    everywhere = len(said) == len(found) and all(part.points == strongest.points for _, part in said)
    return ScorePart(strongest.label if everywhere else f"{strongest.label}其中的「{name}」", round(points, 2))


def importance(facts: TeachingFacts, marks: TimeMarks, statement: ScorePart | None = None) -> Importance:
    """重要程度，满分 10：老师说了什么 5、总复习又讲到 2、几讲里反复出现 1.5、讲课时长 1.5。

    statement 是合成的大题折算好的「老师说了什么」（见 shared_statement）；单个知识点不用给。
    """
    parts = [statement or statement_part(facts.signals, facts.hits)]
    if facts.in_final_review:
        parts.append(ScorePart("总复习又讲了一遍", 2))
    if len(facts.seqs) >= 2:
        parts.append(ScorePart(f"{len(facts.seqs)} 讲里都讲到", 1.5 if len(facts.seqs) >= 3 else 0.8))
    parts.append(_time_part(facts, marks))
    conflict = scope_conflict(facts.signals, facts.hits)
    return Importance(tuple(part for part in parts if part is not None),
                      excluded=excluded(facts.signals, facts.hits) and not conflict, conflict=conflict)


def score_parts(item: KPScore, cfg: ScoringConfig, kinds: dict[int, str], factors: dict[int, float]) -> list[ScorePart]:
    signal_weights = {**DEFAULT_SIGNAL_WEIGHTS, **cfg.signals}
    material_weights = {**DEFAULT_MATERIAL_WEIGHTS, **cfg.materials}
    parts = []
    for signal in item.signals:
        weight = signal_weights.get(signal.type, 0)
        if weight:
            label = f"第{signal.seq}讲 {SIGNAL_LABELS.get(signal.type, signal.type)} 强度{signal.strength} ×{weight:g}"
            parts.append(ScorePart(label, weight * signal.strength))
    for hit in item.hits:
        if hit.item.item_type == "scope_exclude":
            continue
        weight = material_weights.get(hit.material.kind, material_weights.get("other", 1))
        factor = factors.get(hit.item.id, 1.0)
        kind = MATERIAL_KINDS.get(hit.material.kind, hit.material.kind)
        label = (f"「{hit.material.title}」{hit.item.label or f'第 {hit.item.idx} 条'}"
                 f"（{kind}·{ITEM_TYPES.get(hit.item.item_type, '其他')}）"
                 f" ×{weight:g}" + (f"×分值系数{factor:.2g}" if factor != 1 else ""))
        parts.append(ScorePart(label, round(weight * factor, 2)))
    return parts + _bonuses(item, cfg, kinds)


def _bonuses(item: KPScore, cfg: ScoringConfig, kinds: dict[int, str]) -> list[ScorePart]:
    bonuses = []
    lectures = item.lectures
    if len(lectures) > 1:
        bonuses.append(ScorePart(f"在 {len(lectures)} 讲出现", cfg.per_extra_lecture * (len(lectures) - 1)))
    minutes_bonus = min(cfg.max_minutes_bonus, cfg.per_10_minutes * int(item.minutes // 10))
    if minutes_bonus > 0:
        bonuses.append(ScorePart(f"讲了约 {item.minutes:.0f} 分钟", minutes_bonus))
    review = [a.seq for a in item.kp.appearances if kinds.get(a.lecture_id) == "review"]
    if review:
        bonuses.append(ScorePart(f"{KIND_LABELS['review']}（第{review[0]}讲）里出现", cfg.review_lecture))
    exam_hits = [h for h in item.hits if h.item.item_type != "scope_exclude"]
    if exam_hits and (item.signals or item.kp.appearances):
        bonuses.append(ScorePart("课堂和资料里都出现", cfg.class_and_material))
    return bonuses


def plan_types(plan: ExamPlan, names: Sequence[str], *, keep_order: bool = False) -> list[str]:
    """笔记或模型标注的题型 → 方案里的题型名称（认不出的去掉）。

    keep_order=False（默认，用于打分与笔记展示）：按方案表顺序排列；
    keep_order=True（用于考前报告保留模型首选顺序）：按输入顺序去重。
    """
    if keep_order:
        return list(dict.fromkeys(item.name for name in names if (item := plan.match_type(name)) is not None))
    matched = {item.name for name in names if (item := plan.match_type(name)) is not None}
    return [item.name for item in plan.question_types if item.name in matched]


def type_fit_parts(types: Sequence[str], plan: ExamPlan | None, cfg: ScoringConfig) -> list[ScorePart]:
    """题型匹配：权重 × 适合的各题型在方案里的分值占比之和（最多算 1）；没有方案、没有标注或方案没给分值时不加分。"""
    if plan is None or not types or cfg.question_type_fit <= 0:
        return []
    shares = {item.name: item.share for item in plan.question_types}
    share = min(sum(shares.get(name, 0) for name in types), 1.0)
    if share <= 0:
        return []
    return [ScorePart(f"题型匹配：{'、'.join(types)}（占 {share:.0%}）×{cfg.question_type_fit:g}",
                      round(cfg.question_type_fit * share, 2))]


def _score_factors(hits: Sequence[MaterialHit], cap: float) -> dict[int, float]:
    """分值系数：题目分值 ÷ 同一份资料里有分值的题目的中位数，限制在 0.5 到 cap 之间；没写分值的为 1。"""
    by_material: dict[int, dict[int, float]] = {}  # 一道题对应几个知识点时只算一次
    for hit in hits:
        if hit.item.score:
            by_material.setdefault(hit.material.id, {})[hit.item.id] = hit.item.score
    factors = {}
    for hit in hits:
        scores = by_material.get(hit.material.id)
        if hit.item.score and scores:
            factors[hit.item.id] = min(cap, max(0.5, hit.item.score / median(scores.values())))
    return factors
