"""按考试方案的章节分布与出题约束，给全课知识点分配题型（纯函数，不依赖书库/模型）。

- allocation_rules：把 ExamPlan 里的结构化规则解析成分配器要用的 AllocRules（阶段 C/D 共用）；
- hamilton：最大余数法取整，用于按权重分整数（如每组的复习主项数）；
- allocate：单次分层费用最小费用流（M5）：覆盖 > 超配额 > 重复 > rank 和 > 偏好，全部进费用，一次求解，无退让；
- type_slots / pick_essays：题型综合判断用的名额（按考几题定，不按分值）与论述题取舍。
"""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from typing import Any, Sequence

from ..exam_plans import ExamPlan, canonical_percent, has_allocation_rules, normalize_plan_types, percent_units


# 方案改过还没保存生效时，页面和诊断都用这一句
UNCONFIRMED_NOTICE = "改过以后还没点「存好」"


@dataclass(frozen=True)
class AllocPoint:
    """分配器的一个候选：知识点的章节、星级、分数、首次讲次与合法题型（按偏好排序）。"""

    key: int
    chapter: str
    priority: int
    score: float
    first_seq: int
    cands: tuple[str, ...]  # 合法题型名，按偏好排序；可能为空
    pending: bool = False  # 无候选且仍待归类（没有有效归类缓存）；False 且无候选表示「无合适题型」
    lock: int = 0  # 越大越先占名额：用户改放、选中的大题、老师点名的题型；0 = 按重要程度排
    pinned: bool = False  # 用户改放的：一定留下；有名额时不占名额，也不挤掉别的题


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


@dataclass(frozen=True)
class GroupDiagnostic:
    label: str
    chapters: tuple[str, ...]
    percent: float
    target: int  # 原目标 G_g（诊断按它报缺口，不静默改动）
    actual: int


@dataclass(frozen=True)
class Diagnostics:
    """分配诊断：页面、导出、离线验收共用。"""

    rules_active: dict[str, Any]
    N: int  # 总预算
    N_eff: int  # 满流目标（每组容量 min(G_g, C_g) 之和）
    groups: tuple[GroupDiagnostic, ...]
    chapter_counts: dict[str, int]  # 各章主项数（按课程记忆顺序）
    uncovered: tuple[dict[str, str], ...]  # 未覆盖章与原因（无候选 / 预算不足 / 题型容量）
    unclassified: tuple[int, ...]  # 没有任何合法候选的 KP（待归类或明确无合适题型）
    pending_classify: tuple[int, ...]  # 需要跑自动归类的 KP
    no_suitable: tuple[int, ...]  # 模型/笔记明确给空题的 KP
    excluded: int  # priority==0 的排除 KP 数
    type_counts: dict[str, int]  # 各题型主项数
    over_quota: int  # 超出题型软配额的主项条数
    warnings: tuple[str, ...]  # 中文提示
    ratio_note: str = "按复习主项数近似卷面分布"
    rule_reasons: tuple[str, ...] = ()  # 规则不生效原因（独立于分配结果，页面/导出共用）

    def to_dict(self) -> dict[str, Any]:
        """可 JSON 序列化的字典（book.json 用；元组统一转成列表）。"""
        def jsonable(value: Any) -> Any:
            if isinstance(value, dict):
                return {key: jsonable(item) for key, item in value.items()}
            if isinstance(value, (list, tuple)):
                return [jsonable(item) for item in value]
            return value

        return jsonable(asdict(self))


@dataclass(frozen=True)
class Allocation:
    primary: dict[str, list[int]]  # 每型主项，按 rank 排序
    extra: dict[str, list[int]]  # 每型附录
    owner: dict[int, str]  # 互斥时的唯一归属
    diagnostics: Diagnostics


def hamilton(total: int, weights: Sequence[float | int]) -> list[int]:
    """最大余数法把 total 按权重分成整数：用精确有理数求商和余数，余数并列按输入顺序。

    权重保留原始分值/题数或定点百分比，不先转成会丢余数的浮点份额；局部报告只在显示时舍入。
    """
    if not weights:
        return []
    if total <= 0:
        return [0] * len(weights)
    exact = [Fraction(str(w)) for w in weights]
    weight_sum = sum(exact, Fraction(0))
    if weight_sum <= 0:
        return [0] * len(weights)
    quotas = [Fraction(total) * weight / weight_sum for weight in exact]
    floors = [quota.numerator // quota.denominator for quota in quotas]
    remainders = [quota - floor for quota, floor in zip(quotas, floors)]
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
    has_rules = has_allocation_rules(plan)
    if has_unconfirmed_edits and has_rules:
        reasons.append(UNCONFIRMED_NOTICE)
        return AllocRules(False, (), False, False, None, False, tuple(reasons))
    if not has_rules:
        # 完全没设规则的课程：只保存基础字段不产生「规则暂停」诊断，保持 v0.9.0 的结构
        return AllocRules(False, (), False, False, None, False)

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

    invalid_percents = [(w.label or "未命名分组", w.percent_error) for w in weights if w.percent_error]
    if invalid_percents:
        for label, raw in invalid_percents:
            reasons.append(f"「{label}」模型给出的占比无效：{raw}，请填写")
        return False, (), reasons, warnings
    try:
        percents = [canonical_percent(w.percent) for w in weights]
    except ValueError:
        reasons.append("每个分组的占比必须是 0 到 100 的有限数字")
        return False, (), reasons, warnings
    if any(percent <= 0 for percent in percents):
        reasons.append("分组占比无效：每个分组的占比都要大于 0")
        return False, (), reasons, warnings
    if sum(percent_units(percent) for percent in percents) != 10000:
        reasons.append("各组占比合计必须等于 100%")
        return False, (), reasons, warnings

    bound: dict[str, list[str]] = {}
    seen: set[str] = set()
    missing: list[str] = []
    for w, label in zip(weights, labels):
        if w.chapter_range == "rest":
            continue
        declared = list(dict.fromkeys(w.chapters))
        chapters = [c for c in declared if c in memory_set]
        missing.extend(c for c in declared if c not in memory_set)
        if len(chapters) < len(declared):
            warnings.append(f"「{label}」有的章已经不在现在的分章里了，请复核")
        if missing:
            names = "、".join(dict.fromkeys(missing))
            reasons.append(f"填的章现在的分章里没有：{names}（请核对章节归组后重新保存）")
            return False, (), reasons, warnings
        if not chapters:
            reasons.append(f"「{label}」尚未选择对应章节")
            return False, (), reasons, warnings
        if seen & set(chapters):
            reasons.append("有章节被分到多个组")
            return False, (), reasons, warnings
        seen |= set(chapters)
        bound[label] = chapters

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
        AllocGroup(label=label, chapters=tuple(bound.get(label, ())), percent=percent)
        for label, percent, w in zip(labels, percents, weights)
    )
    return True, groups, reasons, warnings


def _type_weights(plan: ExamPlan) -> dict[str, float] | None:
    """题型软配额权重：有效题型都有 total_points>0 用分值占比；否则都有 count>0 用题数占比；否则 None。"""
    types = normalize_plan_types(plan).question_types
    valid = [t for t in types if t.name.strip() and not (t.key == "other" and t.name.strip() == "其他")]
    if not valid:
        return None
    if all(t.total_points > 0 for t in valid):
        return {t.name: t.total_points for t in valid}
    if all(t.count > 0 for t in valid):
        return {t.name: t.count for t in valid}
    return None


# ---------- 名额与论述题取舍（题型综合判断） ----------

MAX_ESSAY_SLOTS = 8
MAX_TYPE_SLOTS = 30  # 每种题型最多备多少个，与旧的主项上限一致
# 题型代码 → (名额是题数的几倍, 没填题数时每题按几分反推, 题数分值都没填时先备几个)
_SLOT_RULES = {
    **dict.fromkeys(("essay", "case"), (3, 20.0, 6)),
    **dict.fromkeys(("short", "term", "calculation", "other"), (2, 5.0, 20)),
    **dict.fromkeys(("choice", "fill", "judge"), (1, 2.0, 20)),
}


@dataclass(frozen=True)
class TypeSlots:
    """一种题型考几题、备几个。"""

    count: int  # 考几题；0 = 没填也推不出来
    slots: int  # 最多备几个
    estimated: bool = False  # 题数是估算的，要请用户补填

    def note(self, prepared: int) -> str:
        """页面上的一句话：「考 2 题，备了 6 个」。"""
        if not self.estimated:
            return f"考 {self.count} 题，备了 {prepared} 个"
        if self.count:
            return f"没填题数，按分值估算考 {self.count} 题，备了 {prepared} 个，请到考试方案补填题数"
        return f"没填题数，先备了 {prepared} 个，请到考试方案补填题数"


def _question_count(row: dict[str, Any] | None, default_points: float) -> tuple[int, bool]:
    """(考几题, 是否估算)：没填题数时按分值反推。"""
    row = row or {}
    if row.get("count", 0) > 0:
        return int(row["count"]), False
    total = row.get("total_points", 0) or 0
    if total <= 0:
        return 0, True
    return max(1, int(total / (row.get("points_each", 0) or default_points) + 0.5)), True


def type_slots(targets: Sequence[tuple[str, str, dict[str, Any] | None]]) -> dict[str, TypeSlots]:
    """每种题型的名额；targets 是 (题型名, 题型代码, 方案题型行)。名额按题数定，不按分值。"""
    result: dict[str, TypeSlots] = {}
    for name, key, row in targets:
        times, default_points, default_slots = _SLOT_RULES.get(key, _SLOT_RULES["other"])
        count, estimated = _question_count(row, default_points)
        cap = MAX_ESSAY_SLOTS if times == 3 else MAX_TYPE_SLOTS
        result[name] = TypeSlots(count, min(cap, count * times) if count else default_slots, estimated)
    return result


_FIT_POINTS = {3: 10.0, 2: 6.0}  # 适合程度换成 10 分制：3 能写满一道大题，2 勉强
_FIT_FLOOR = {3: 1.5, 2: 5.0}  # 够格的最低重要程度：老师几乎没讲、或勉强成题又不重要的，不拿来凑数


@dataclass(frozen=True)
class EssayCandidate:
    """一道可能的论述题，可以由几个知识点合成。"""

    keys: tuple[int, ...]  # 第一个是代表
    chapter: str
    importance: float  # 满分 10
    fit: int  # 3 / 2
    lock: int = 0  # 2 用户改放，1 老师点名，0 按分排

    @property
    def score(self) -> float:
        return round(0.5 * self.importance + 0.5 * _FIT_POINTS.get(self.fit, 0.0), 2)


def pick_essays(candidates: Sequence[EssayCandidate], slots: int, *, chapters: int) -> list[EssayCandidate]:
    """点名的先进，其余按重要程度和适合程度各一半排，取到名额为止；同一章不超过名额的一半，不够格不凑数。

    chapters 是全课章数：只有一章的课不限制同章数量。用户改放的一律保留。
    """
    ordered = sorted(candidates, key=lambda c: (-c.lock, -c.score))  # 同分时保持传入的先后
    limit = max(1, slots // 2) if chapters > 1 else slots
    picked: list[EssayCandidate] = []
    per_chapter: dict[str, int] = {}
    for item in ordered:
        if item.lock < 2 and len(picked) >= slots:
            break
        if not item.lock and (item.importance < _FIT_FLOOR.get(item.fit, 99.0)
                              or per_chapter.get(item.chapter, 0) >= limit):
            continue
        picked.append(item)
        per_chapter[item.chapter] = per_chapter.get(item.chapter, 0) + 1
    return picked


# ---------- 最小费用流（原图 + 残量网络，SPFA，按建边顺序遍历） ----------


def _add_edge(adj: list[list[list[Any]]], u: int, v: int, cap: int, cost: int,
              meta: tuple[Any, ...] | None = None) -> None:
    """add_edge(u→v)：残量边 [to, rev, cap, cost, orig_cap, meta]；反向边紧跟着建。"""
    if cap <= 0:
        return
    forward = [v, len(adj[v]), cap, cost, cap, meta]
    backward = [u, len(adj[u]), 0, -cost, 0, None]
    adj[u].append(forward)
    adj[v].append(backward)


def _min_cost_flow(adj: list[list[list[Any]]], source: int, sink: int, limit: int) -> int:
    """逐次最短增广路（SPFA，FIFO 队列，严格小于才更新，同费用保留先找到的路径），每次推 1 单位。"""
    flow = 0
    node_count = len(adj)
    while flow < limit:
        dist: list[int | None] = [None] * node_count
        prev_node = [-1] * node_count
        prev_edge = [-1] * node_count
        dist[source] = 0
        in_queue = [False] * node_count
        queue = deque([source])
        in_queue[source] = True
        while queue:
            u = queue.popleft()
            in_queue[u] = False
            base = dist[u]
            for index, edge in enumerate(adj[u]):
                if edge[2] <= 0:
                    continue
                v, nd = edge[0], base + edge[3]
                if dist[v] is None or nd < dist[v]:
                    dist[v] = nd
                    prev_node[v] = u
                    prev_edge[v] = index
                    if not in_queue[v]:
                        in_queue[v] = True
                        queue.append(v)
        if dist[sink] is None:
            break
        node = sink
        while node != source:
            u = prev_node[node]
            edge = adj[u][prev_edge[node]]
            edge[2] -= 1
            adj[node][edge[1]][2] += 1
            node = u
        flow += 1
    return flow


def _quota(n: int, weights: dict[str, float], type_names: Sequence[str], type_cap: int) -> dict[str, int]:
    """带上限的最大余数配额：超过 type_cap 的截到上限，余量按权重循环重分给未封顶题型，直到合计 = n。"""
    result = {t: 0 for t in type_names}
    remaining = n
    active = [t for t in type_names if weights.get(t, 0.0) > 0]
    while remaining > 0 and active:
        allocation = hamilton(remaining, [weights[t] for t in active])
        given = 0
        still_active: list[str] = []
        for t, amount in zip(active, allocation):
            room = type_cap - result[t]
            add = min(amount, room)
            result[t] += add
            given += add
            if result[t] < type_cap:
                still_active.append(t)
        if given == 0:
            break
        remaining -= given
        active = still_active
    return result


def _max_assignable(points: Sequence[AllocPoint], cands_of: dict[int, tuple[str, ...]], slots_of: dict[int, int],
                    capacity: dict[str, int]) -> int:
    """只看题型名额，这些候选最多能放下多少个（名额填不满时，章节比例按实际能放下的数量算）。"""
    type_nodes = {name: index for index, name in enumerate(capacity, start=1)}
    first = len(type_nodes) + 1
    sink = first + len(points)
    adj: list[list[list[Any]]] = [[] for _ in range(sink + 1)]
    for node, point in enumerate(points, start=first):
        _add_edge(adj, 0, node, slots_of[point.key], 0)
        for name in cands_of[point.key]:
            _add_edge(adj, node, type_nodes[name], 1, 0)
    for name, node in type_nodes.items():
        _add_edge(adj, node, sink, capacity[name], 0)
    return _min_cost_flow(adj, 0, sink, sum(capacity.values()))


def allocate(
    points: Sequence[AllocPoint],
    chapters_in_order: Sequence[str],
    type_names: Sequence[str],
    rules: AllocRules,
    *,
    type_cap: int = 30,
    min_total: int = 10,
    type_limits: dict[str, int] | None = None,
    chosen: Sequence[tuple[int, str]] | None = None,
) -> Allocation:
    """单次分层费用最小费用流（M5），确定性。

    type_limits 给出每种题型的名额时（题型综合判断），名额就是上限，不再按分值配比，也不会超出；
    章节比例、一个知识点一种题型、每章保底照常生效。用户改放的（pinned）另外加在后面，不占这些名额。
    chosen 给出已经选好的（知识点, 题型）时不再重新选，只加上用户改放的、统计诊断。

    费用字典序：①在最大流量下覆盖章数最多 → ②超出题型配额最少 → ③重复使用同一 KP 最少 →
    ④rank 和最小 → ⑤偏好序号和最小。
    """
    type_list = list(dict.fromkeys(type_names))
    type_set = set(type_list)
    chapters = list(dict.fromkeys(chapters_in_order))

    unique: dict[int, AllocPoint] = {}
    for point in sorted(points, key=lambda p: p.key):
        unique.setdefault(point.key, point)
    all_points = list(unique.values())
    eligible = [p for p in all_points if p.priority > 0]
    point_by_key = {p.key: p for p in all_points}
    excluded = sum(1 for p in all_points if p.priority <= 0)

    ranked = sorted(eligible, key=lambda p: (-p.lock, -p.priority, -p.score, p.first_seq, p.key))
    rank_of = {p.key: index for index, p in enumerate(ranked)}
    cands_of = {p.key: tuple(dict.fromkeys(t for t in p.cands if t in type_set)) for p in eligible}
    slots_of = {p.key: (1 if rules.exclusive else len(cands_of[p.key])) if cands_of[p.key] else 0
                for p in eligible}
    counted = [p for p in eligible if type_limits is None or not p.pinned]  # 参加分名额的
    active_points = [p for p in counted if slots_of[p.key] > 0]

    extra_chapters = sorted({(p.chapter or "未分章节") for p in all_points} - set(chapters))
    all_chapters = chapters + extra_chapters
    chapter_slots: dict[str, int] = {c: 0 for c in all_chapters}
    points_by_chapter: dict[str, list[AllocPoint]] = {c: [] for c in all_chapters}
    for p in active_points:
        chapter = p.chapter or "未分章节"
        chapter_slots[chapter] = chapter_slots.get(chapter, 0) + slots_of[p.key]
        points_by_chapter.setdefault(chapter, []).append(p)

    E = sum(slots_of[p.key] for p in counted)
    F = sum(slots_of[p.key] for p in counted if p.priority >= 2)
    H = sum(1 for c in chapters if chapter_slots.get(c, 0) > 0) if rules.cover_chapters else 0
    type_count = len(type_list)
    capacity = {t: type_cap if type_limits is None else max(0, type_limits.get(t, 0)) for t in type_list}

    if rules.groups:
        group_defs = [(g.label, tuple(dict.fromkeys(g.chapters)), g.percent) for g in rules.groups]
        C_g = [sum(chapter_slots.get(c, 0) for c in def_chapters) for _, def_chapters, _ in group_defs]
    else:
        group_defs = [("", tuple(chapters), 100.0)]
        C_g = [E]

    if type_limits is not None:
        budget = _max_assignable(active_points, cands_of, slots_of, capacity)
    else:
        budget = min(E, type_cap * type_count, max(F, H, min_total)) if type_count else 0
    if rules.groups:
        for (_, _, percent), slots in zip(group_defs, C_g):
            if percent > 0 and slots > 0:
                budget = min(budget, slots * 10000 // percent_units(percent))
    N = max(0, budget)
    if rules.groups:
        targets_g = hamilton(N, [percent_units(percent) for _, _, percent in group_defs])
    else:
        targets_g = [N]
    N_eff = sum(min(target, slots) for target, slots in zip(targets_g, C_g))

    weights: dict[str, float] | None = None
    if rules.type_weights is not None and type_limits is None:
        candidate_weights = {t: float(rules.type_weights.get(t, 0.0)) for t in type_list}
        if sum(candidate_weights.values()) > 0:
            weights = candidate_weights
    quota = _quota(N, weights, type_list, type_cap) if weights is not None else None

    P = type_count
    R = len(points)
    W = N * P + 1
    DUP = (N * R + 1) * W
    OVF = (N + 1) * DUP
    COV = (N + 1) * OVF

    source = 0
    next_node = 1
    group_nodes = list(range(next_node, next_node + len(group_defs)))
    next_node += len(group_defs)
    chapter_nodes: dict[str, int] = {}
    for chapter in all_chapters:
        chapter_nodes[chapter] = next_node
        next_node += 1
    kin: dict[int, int] = {}
    kout: dict[int, int] = {}
    for p in active_points:
        kin[p.key] = next_node
        kout[p.key] = next_node + 1
        next_node += 2
    type_nodes = {t: next_node + index for index, t in enumerate(type_list)}
    next_node += len(type_list)
    sink = next_node
    adj: list[list[list[Any]]] = [[] for _ in range(sink + 1)]

    for g_index, (_, def_chapters, _) in enumerate(group_defs):
        _add_edge(adj, source, group_nodes[g_index], min(targets_g[g_index], C_g[g_index]), 0)
    capacity_inf = max(N, 1)
    for g_index, (_, def_chapters, _) in enumerate(group_defs):
        group_node = group_nodes[g_index]
        for chapter in def_chapters:
            if chapter not in chapter_nodes:
                continue
            chapter_node = chapter_nodes[chapter]
            if rules.cover_chapters:
                _add_edge(adj, group_node, chapter_node, 1, 0)
                _add_edge(adj, group_node, chapter_node, capacity_inf, COV)
            else:
                _add_edge(adj, group_node, chapter_node, capacity_inf, 0)
    for chapter in all_chapters:
        chapter_node = chapter_nodes[chapter]
        for p in points_by_chapter.get(chapter, []):
            _add_edge(adj, chapter_node, kin[p.key], slots_of[p.key], 0)
    for p in active_points:
        rank = rank_of[p.key]
        if rules.exclusive:
            _add_edge(adj, kin[p.key], kout[p.key], 1, rank * W)
        else:
            for unit in range(slots_of[p.key]):
                _add_edge(adj, kin[p.key], kout[p.key], 1, rank * W + (DUP if unit > 0 else 0))
        for preference, type_name in enumerate(cands_of[p.key]):
            _add_edge(adj, kout[p.key], type_nodes[type_name], 1, preference,
                      meta=("assign", p.key, type_name))
    for type_name in type_list:
        type_node = type_nodes[type_name]
        if quota is not None:
            q = quota[type_name]
            _add_edge(adj, type_node, sink, q, 0)
            _add_edge(adj, type_node, sink, type_cap - q, OVF, meta=("overflow", type_name))
        else:
            _add_edge(adj, type_node, sink, capacity[type_name], 0)

    flow = len(chosen) if chosen is not None else _min_cost_flow(adj, source, sink, N_eff) if N_eff > 0 else 0
    selected: list[tuple[int, str]] = list(chosen or ())
    over_quota = 0
    for edges in adj:
        for edge in edges:
            meta = edge[5]
            if meta is None:
                continue
            used = edge[4] - edge[2]
            if not used:
                continue
            if meta[0] == "assign":
                selected.append((meta[1], meta[2]))
            elif meta[0] == "overflow":
                over_quota += used

    # 用户改放的一律留在主项里：不占名额，或被章节比例、每章保底挤掉的，都加在后面
    placed = {key for key, _ in selected}
    selected += [(p.key, cands_of[p.key][0]) for p in ranked if p.pinned and cands_of[p.key] and p.key not in placed]

    primary: dict[str, list[int]] = {t: [] for t in type_list}
    owner: dict[int, str] = {}
    for key, type_name in selected:
        primary[type_name].append(key)
        if rules.exclusive:
            owner[key] = type_name
    for type_name in type_list:
        primary[type_name].sort(key=lambda key: rank_of.get(key, 10**9))

    selected_pairs = set(selected)
    extra: dict[str, list[int]] = {t: [] for t in type_list}
    if rules.exclusive:
        for p in ranked:
            if p.key in owner or not cands_of[p.key]:
                continue
            # 附录确定的首选题型也写入 owner，章节标签/速记/报告与附录保持同一归属
            owner[p.key] = cands_of[p.key][0]
            extra[cands_of[p.key][0]].append(p.key)
    else:
        for p in ranked:
            for type_name in cands_of[p.key]:
                if (p.key, type_name) not in selected_pairs:
                    extra[type_name].append(p.key)
    for type_name in type_list:
        extra[type_name].sort(key=lambda key: rank_of.get(key, 10**9))

    chapter_counts = {c: 0 for c in chapters}
    for type_name in type_list:
        for key in primary[type_name]:
            chapter = point_by_key[key].chapter or "未分章节"
            chapter_counts[chapter] = chapter_counts.get(chapter, 0) + 1
    if rules.groups:
        group_actual = [sum(chapter_counts.get(c, 0) for c in def_chapters)
                        for _, def_chapters, _ in group_defs]
    else:
        group_actual = [flow]
    type_counts = {t: len(primary[t]) for t in type_list}
    group_of_chapter: dict[str, int] = {}
    for index, (_, def_chapters, _) in enumerate(group_defs):
        for chapter in def_chapters:
            group_of_chapter.setdefault(chapter, index)
    group_caps = [min(targets_g[i], C_g[i]) for i in range(len(group_defs))]

    def type_capacity_full(chapter_candidates: list[AllocPoint]) -> bool:
        """该章所有候选题型是否都已达到题型上限（只是已知限制，不等同于唯一根因）。"""
        return not any(type_counts.get(t, 0) < capacity[t]
                       for p in chapter_candidates for t in cands_of[p.key])

    def capacity_truncated(chapter_candidates: list[AllocPoint]) -> bool:
        """题型上限或总名额被 type_cap×题型数截断，属于容量原因（无法唯一归因时仍写题型容量）。"""
        return type_capacity_full(chapter_candidates) or bool(
            type_list and type_cap > 0 and N >= sum(capacity.values()))

    uncovered: list[dict[str, str]] = []
    if rules.cover_chapters:
        for chapter in chapters:
            if chapter_counts.get(chapter, 0) > 0:
                continue
            chapter_candidates = points_by_chapter.get(chapter, [])
            if not chapter_candidates:
                reason = "无候选"
            elif not rules.groups:
                reason = "题型容量" if capacity_truncated(chapter_candidates) else "预算不足"
            else:
                gi = group_of_chapter.get(chapter)
                if gi is None:
                    reason = "受多重限制"
                else:
                    target, actual, supply = targets_g[gi], group_actual[gi], C_g[gi]
                    if target == 0:
                        reason = "组目标不足"
                    elif supply <= target and actual >= supply:
                        reason = "组容量耗尽"
                    elif actual >= target and target < supply:
                        reason = "题型容量" if capacity_truncated(chapter_candidates) else "组目标不足"
                    elif actual < min(target, supply):
                        reason = "题型容量" if capacity_truncated(chapter_candidates) else "受多重限制"
                    else:
                        reason = "受多重限制"
            uncovered.append({"chapter": chapter, "reason": reason})

    no_cands = [p for p in ranked if not cands_of[p.key]]
    unclassified = tuple(p.key for p in no_cands)
    pending_keys = tuple(p.key for p in no_cands if p.pending)
    no_suitable = tuple(p.key for p in no_cands if not p.pending)

    warnings: list[str] = []
    for index, (label, def_chapters, _) in enumerate(group_defs):
        if not rules.groups:
            break
        target, actual = targets_g[index], group_actual[index]
        if C_g[index] == 0 and not actual:
            warnings.append(f"「{label}」组内没有有候选的知识点（目标 {target} 个、实际 0 个；无候选）")
        elif actual < target:
            if actual >= group_caps[index] and C_g[index] <= target:
                why = "组容量耗尽（组内可用候选已用尽）"
            elif actual < group_caps[index]:
                unselected_has_room = any(
                    type_counts.get(t, 0) < capacity[t]
                    for chapter in def_chapters
                    for p in points_by_chapter.get(chapter, [])
                    for t in cands_of[p.key]
                    if (p.key, t) not in selected_pairs
                )
                why = "受多重限制" if unselected_has_room else "题型容量"
            else:
                why = "组目标不足"
            warnings.append(f"「{label}」组的复习主项目标 {target} 个、实际 {actual} 个"
                            f"（缺口 {target - actual} 个：{why}）")
    if over_quota > 0:
        warnings.append(f"有 {over_quota} 个复习主项超出题型软配额")
    if rules.cover_chapters and uncovered:
        if rules.cover_required:
            warnings.append(f"每章至少 1 个考点的要求未满足：{len(uncovered)} 章未覆盖")
        else:
            warnings.append(f"提示：{len(uncovered)} 章没有复习主项（未要求每章保底）")

    rules_active = {
        "exclusive": rules.exclusive,
        "distribution": bool(rules.groups),
        "cover_chapters": rules.cover_chapters,
        "cover_required": rules.cover_required,
        "reasons": list(rules.reasons),
    }
    diagnostics = Diagnostics(
        rules_active=rules_active,
        N=N,
        N_eff=N_eff,
        groups=tuple(GroupDiagnostic(label=label, chapters=tuple(def_chapters), percent=percent,
                                     target=targets_g[index], actual=group_actual[index])
                     for index, (label, def_chapters, percent) in enumerate(group_defs)) if rules.groups else (),
        chapter_counts={c: chapter_counts.get(c, 0) for c in chapters},
        uncovered=tuple(uncovered),
        unclassified=unclassified,
        pending_classify=pending_keys,
        no_suitable=no_suitable,
        excluded=excluded,
        type_counts=type_counts,
        over_quota=over_quota,
        warnings=tuple(warnings),
        rule_reasons=tuple(rules.reasons),
    )
    return Allocation(primary=primary, extra=extra, owner=owner, diagnostics=diagnostics)

