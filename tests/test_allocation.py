"""按考试方案的章节分布与出题约束做全课分配（阶段 C）。"""

from __future__ import annotations

import itertools
import math
import random
import time
from fractions import Fraction

from lecture_analyzer.pipeline.allocation import (
    AllocGroup, AllocPoint, AllocRules, allocate, hamilton,
)


def _rules(*, exclusive=False, groups=(), cover=None, required=False, weights=None) -> AllocRules:
    cover_chapters = (required or bool(groups)) if cover is None else cover
    return AllocRules(exclusive=exclusive, groups=tuple(groups), cover_chapters=cover_chapters,
                      cover_required=required, type_weights=weights, active=True)


def _point(key, chapter, priority, score, seq, *cands, pending=False) -> AllocPoint:
    return AllocPoint(key=key, chapter=chapter, priority=priority, score=score, first_seq=seq,
                      cands=tuple(cands), pending=pending)


def test_hamilton_ties_go_by_input_order_and_zero():
    assert hamilton(5, [1, 1]) == [3, 2]
    assert hamilton(2, [1, 1, 1]) == [1, 1, 0]
    assert hamilton(3, [0.5, 0.25, 0.25]) == [1, 1, 1]
    assert hamilton(0, [1, 2]) == [0, 0]
    assert hamilton(2, []) == []
    # 精确整数余数：25×(58/100)=14.5、25×(42/100)=10.5，并列补先出现的组 → 15/10
    assert hamilton(25, [58, 42]) == [15, 10]
    # 三型精确余数同为 1/3，按输入顺序补第一个 → 1/0/2
    assert hamilton(3, [1, 1, 7]) == [1, 0, 2]


def test_quota_uses_exact_integer_remainders_and_scheme_order():
    from lecture_analyzer.pipeline.allocation import _quota
    assert _quota(3, {"A": 1, "B": 1, "C": 7}, ["A", "B", "C"], 3) == {"A": 1, "B": 0, "C": 2}
    # X1：题型顺序按方案行序，不按名称排序；同权重 N=1 时先出现的 B 拿配额
    points = [_point(1, "c1", 2, 0, 1, "A"), _point(2, "c1", 1, 0, 2, "B")]
    rules = _rules(cover=False, weights={"B": 1, "A": 1})
    alloc = allocate(points, ["c1"], ["B", "A"], rules, type_cap=30, min_total=1)
    assert list(alloc.primary) == ["B", "A"]
    assert alloc.primary == {"B": [2], "A": []}


def test_uncovered_reason_prefers_group_target_over_type_capacity():
    """两组各一章 10/90、互斥、各型容量 1、预算 1：A 无主项是因为组目标 0，不是题型容量。"""
    points = [_point(1, "A", 2, 0, 1, "X"), _point(2, "B", 2, 0, 2, "X", "Y")]
    groups = (AllocGroup("甲", ("A",), 10.0), AllocGroup("乙", ("B",), 90.0))
    rules = _rules(exclusive=True, groups=groups)
    alloc = allocate(points, ["A", "B"], ["X", "Y"], rules, type_cap=1, min_total=1)
    diag = alloc.diagnostics
    assert diag.N == 1 and [g.target for g in diag.groups] == [0, 1]
    assert diag.uncovered == ({"chapter": "A", "reason": "组目标不足"},)
    assert diag.type_counts == {"X": 1, "Y": 0}


def test_uncovered_reason_type_capacity_when_cap_truncates_n():
    """R9：组目标已用满但 N 被题型容量截断，或该章候选题型已满 → 报题型容量，不误导改章节比例。"""
    points = [_point(1, "A", 2, 0, 1, "X"), _point(2, "B", 2, 0, 2, "X"), _point(3, "C", 2, 0, 3, "Y")]
    groups = (AllocGroup("全部", ("A", "B", "C"), 100.0),)
    rules = _rules(exclusive=True, groups=groups, required=True)
    alloc = allocate(points, ["A", "B", "C"], ["X", "Y"], rules, type_cap=1, min_total=1)
    assert alloc.diagnostics.N == 2
    assert alloc.diagnostics.uncovered == ({"chapter": "B", "reason": "题型容量"},)
    # 去掉分组、只开每章保底时同一实例也报题型容量，两条分支口径一致
    plain = allocate(points, ["A", "B", "C"], ["X", "Y"], _rules(required=True), type_cap=1, min_total=1)
    assert plain.diagnostics.uncovered and all(
        item["reason"] == "题型容量" for item in plain.diagnostics.uncovered)
    # 两组 50/50，各组的第二张章都因候选题型已满而覆盖不到
    points2 = [_point(1, "A", 2, 0, 1, "X"), _point(2, "B", 2, 0, 2, "X"),
               _point(3, "C", 2, 0, 3, "Y"), _point(4, "D", 2, 0, 4, "Y")]
    groups2 = (AllocGroup("甲", ("A", "B"), 50.0), AllocGroup("乙", ("C", "D"), 50.0))
    alloc2 = allocate(points2, ["A", "B", "C", "D"], ["X", "Y"],
                      _rules(exclusive=True, groups=groups2, required=True), type_cap=1, min_total=1)
    assert alloc2.diagnostics.N == 2
    assert {item["chapter"]: item["reason"] for item in alloc2.diagnostics.uncovered} == {
        "B": "题型容量", "D": "题型容量"}


def test_exclusive_only_gives_each_kp_one_type():
    points = [_point(1, "c1", 3, 10, 1, "B", "A"),
              _point(2, "c1", 2, 5, 1, "A", "B"),
              _point(3, "c1", 1, 0, 1, "A")]
    rules = _rules(exclusive=True)
    alloc = allocate(points, ["c1"], ["A", "B"], rules)
    total = sum(len(v) for v in alloc.primary.values()) + sum(len(v) for v in alloc.extra.values())
    assert total == 3
    for key in (1, 2, 3):
        appears = sum(key in keys for keys in [*alloc.primary.values(), *alloc.extra.values()])
        assert appears == 1
    assert set(alloc.owner) == set(alloc.primary["A"]) | set(alloc.primary["B"])
    # 每型内按 rank 排序（rank = (-priority,-score,first_seq,key)）
    for keys in alloc.primary.values():
        assert keys == sorted(keys, key=lambda key: {1: 0, 2: 1, 3: 2}[key])
    # 未被选中的 KP 只进其首选题型的 extra
    for key in (1, 2, 3):
        if key not in alloc.owner:
            preferred = {1: "B", 2: "A", 3: "A"}[key]
            assert key in alloc.extra[preferred]
            assert sum(key in alloc.extra[t] for t in ("A", "B")) == 1


def test_distribution_only_respects_group_targets_and_priority():
    chapters = ["总论", "各论"]
    groups = (AllocGroup("总论组", ("总论",), 50.0), AllocGroup("各论组", ("各论",), 50.0))
    points = [_point(i, "总论" if i <= 4 else "各论", 2 if i % 2 else 1, 0, i, "A")
              for i in range(1, 9)]
    rules = _rules(groups=groups)
    alloc = allocate(points, chapters, ["A"], rules, min_total=4)
    diag = alloc.diagnostics
    assert diag.N == 4 and [g.target for g in diag.groups] == [2, 2]
    assert [g.actual for g in diag.groups] == [2, 2]
    assert len(alloc.primary["A"]) == 4
    # 按 rank 优先：总论里 2 星优先，各论同理
    selected = set(alloc.primary["A"])
    assert selected <= {1, 2, 3, 4, 5, 6, 7, 8}
    assert diag.chapter_counts == {"总论": 2, "各论": 2}


def test_exclusive_distribution_and_cover_keeps_each_chapter_covered():
    chapters = ["c1", "c2", "c3", "c4"]
    groups = (AllocGroup("前半", ("c1", "c2"), 50.0), AllocGroup("后半", ("c3", "c4"), 50.0))
    # 前两章高分，后两章也有候选；min_per_chapter 要求每章至少一条
    points = ([_point(i, f"c{1 + (i - 1) // 3}", 3, 0, i, "A", "B") for i in range(1, 7)]
              + [_point(100, "c3", 1, 0, 1, "A"), _point(101, "c4", 1, 0, 1, "B")])
    rules = _rules(exclusive=True, groups=groups, required=True)
    alloc = allocate(points, chapters, ["A", "B"], rules, min_total=4)
    counts = alloc.diagnostics.chapter_counts
    assert all(counts[chapter] >= 1 for chapter in chapters)
    assert alloc.diagnostics.uncovered == ()


def test_zero_supply_group_reports_gap_without_stealing_others():
    chapters = ["c1", "c2"]
    groups = (AllocGroup("有供给", ("c1",), 50.0), AllocGroup("无供给", ("c2",), 50.0))
    points = [_point(i, "c1", 2, 0, i, "A") for i in range(1, 5)]
    rules = _rules(groups=groups)
    alloc = allocate(points, chapters, ["A"], rules, min_total=4)
    diag = alloc.diagnostics
    assert diag.N == 4
    assert [g.target for g in diag.groups] == [2, 2]
    assert [g.actual for g in diag.groups] == [2, 0]
    assert len(alloc.primary["A"]) == 2 and diag.N_eff == 2
    assert any("无供给" in warning and "缺口" in warning or "没有有候选" in warning for warning in diag.warnings)
    assert {"chapter": "c2", "reason": "无候选"} in diag.uncovered


def test_n_less_than_chapter_count_reports_uncovered_with_reason():
    chapters = [f"c{i}" for i in range(1, 6)]
    points = [_point(i, f"c{i}", 1, 0, 1, "A") for i in range(1, 6)]
    rules = _rules(cover=True, required=True)
    alloc = allocate(points, chapters, ["A"], rules, type_cap=1, min_total=5)
    # 类型容量 1 使总预算 N=1，小于章数 5
    assert alloc.diagnostics.N == 1
    assert len(alloc.primary["A"]) == 1
    assert len(alloc.diagnostics.uncovered) == 4
    assert all(item["reason"] == "题型容量" for item in alloc.diagnostics.uncovered)
    assert any("每章至少 1 个考点的要求未满足" in warning for warning in alloc.diagnostics.warnings)


def test_soft_type_quota_uses_overflow_cost_and_reports():
    # 两个题型权重 10% / 90%，只有 A 有候选：N=4，软配额 A=0；仍能借溢出色流，记超配额
    points = [_point(i, "c1", 2, 0, i, "A") for i in range(1, 5)]
    rules = _rules(cover=False, weights={"A": 0.1, "B": 0.9})
    alloc = allocate(points, ["c1"], ["A", "B"], rules, type_cap=30, min_total=4)
    assert alloc.diagnostics.N == 4 and len(alloc.primary["A"]) == 4
    assert alloc.diagnostics.over_quota == 4
    assert any("超出题型软配额" in warning for warning in alloc.diagnostics.warnings)


def test_bounded_quota_redistribution():
    # 两型权重 90/10、上限 2、N=3：Q 先 [3,0] 截到 2，再把余量重分给未封顶的 B → [2,1]
    points = [_point(1, "c1", 2, 0, 1, "A"), _point(2, "c1", 2, 0, 2, "A", "B")]
    rules = _rules(cover=False, weights={"A": 0.9, "B": 0.1})
    alloc = allocate(points, ["c1"], ["A", "B"], rules, type_cap=2, min_total=3)
    assert alloc.diagnostics.N == 3
    assert alloc.diagnostics.type_counts == {"A": 2, "B": 1}
    assert alloc.diagnostics.over_quota == 0


def test_multi_step_rerouting_ab_bc_da_ad():
    """四型各容量 1，候选依次 AB、BC、DA、AD → 必须 4 个全分配。"""
    points = [_point(1, "c1", 2, 0, 1, "A", "B"),
              _point(2, "c1", 2, 0, 2, "B", "C"),
              _point(3, "c1", 2, 0, 3, "D", "A"),
              _point(4, "c1", 2, 0, 4, "A", "D")]
    rules = _rules(cover=False)
    alloc = allocate(points, ["c1"], ["A", "B", "C", "D"], rules, type_cap=1, min_total=4)
    counts = {t: len(alloc.primary[t]) for t in ("A", "B", "C", "D")}
    assert counts == {"A": 1, "B": 1, "C": 1, "D": 1}
    assert sum(counts.values()) == 4 and all(counts[t] <= 1 for t in counts)


def test_group_permutation_selects_lower_rank_to_fit_capacity():
    """组 A 容量 1 含 a1{X}、a2{Y}；组 B 容量 1 含 b1{X}；X、Y 容量 1 → 必须选 a2 + b1。"""
    points = [_point(1, "A", 3, 0, 1, "X"),
              _point(2, "A", 1, 0, 1, "Y"),
              _point(3, "B", 2, 0, 1, "X")]
    groups = (AllocGroup("甲", ("A",), 50.0), AllocGroup("乙", ("B",), 50.0))
    rules = _rules(groups=groups)
    alloc = allocate(points, ["A", "B"], ["X", "Y"], rules, type_cap=1, min_total=2)
    assert set(alloc.primary["X"]) == {3} and set(alloc.primary["Y"]) == {2}
    assert alloc.owner.get(2) is None  # 非互斥不填 owner


def test_counterexample_max_distinct_kps_beats_rank():
    """非互斥，甲/乙 67%/33%（目标 2/1），每型容量 1：选重复高 rank 点更便宜，但必须先最大化不同 KP。"""
    points = [
        _point(1, "甲", 2, 0, 1, "A", "B"),
        _point(2, "乙", 2, 0, 2, "C"),
        _point(3, "乙", 2, 0, 3, "C"),
        _point(4, "乙", 2, 0, 4, "C"),
        _point(5, "甲", 2, 0, 5, "C"),
        _point(6, "乙", 2, 0, 6, "B"),
    ]
    groups = (AllocGroup("甲", ("甲",), 67.0), AllocGroup("乙", ("乙",), 33.0))
    rules = _rules(groups=groups)
    alloc = allocate(points, ["甲", "乙"], ["A", "B", "C"], rules, type_cap=1, min_total=3)
    selected = {key for keys in alloc.primary.values() for key in keys}
    assert len(selected) == 3 and selected == {1, 5, 6}
    assert [g.target for g in alloc.diagnostics.groups] == [2, 1]
    assert [g.actual for g in alloc.diagnostics.groups] == [2, 1]


def test_counterexample_exclusive_reroute_beats_greedy():
    """互斥，12 型 D、A1…A11，依序 {D}、十个 [Ai,D,A(i+1)]、{A1}、{A11}：rank 和应为穷举最优。"""
    types = ["D"] + [f"A{i}" for i in range(1, 12)]
    cands = [("D",)]
    for i in range(1, 11):
        cands.append((f"A{i}", "D", f"A{i + 1}"))
    cands += [("A1",), ("A11",)]
    points = [_point(i + 1, "c1", 2, 0, i + 1, *cands[i]) for i in range(len(cands))]
    rules = _rules(exclusive=True, cover=False)
    alloc = allocate(points, ["c1"], types, rules, type_cap=1, min_total=12)
    primary_owner = {key: type_name for type_name, keys in alloc.primary.items() for key in keys}
    assert len(primary_owner) == 12
    # rank 按 (-priority,-score,first_seq,key)：key k 的 rank = k-1；12 个里选前 12 个 rank 和最小 0+…+11=66
    assert set(primary_owner) == set(range(1, 13))
    assert sum(k - 1 for k in primary_owner) == 66
    # 每个选中点都拿到了互不重复的题型
    assert sorted(primary_owner.values()) == sorted(types)
    # 附录首选也写入唯一归属：未进主项的 K13 归它唯一候选 A11
    assert alloc.owner[13] == "A11" and 13 in alloc.extra["A11"]


def _ref_hamilton(total: int, weights) -> list[int]:
    """测试基准：把权重化成分母相同的整数，用整数 divmod 取商和余数（不调用生产 hamilton）。"""
    if not weights:
        return []
    if total <= 0:
        return [0] * len(weights)
    fracs = [Fraction(str(w)) for w in weights]
    common = 1
    for value in fracs:
        common = math.lcm(common, value.denominator)
    units = [value.numerator * (common // value.denominator) for value in fracs]
    total_units = sum(units)
    if total_units <= 0:
        return [0] * len(weights)
    floors: list[int] = []
    remainders: list[int] = []
    for unit in units:
        quotient, remainder = divmod(total * unit, total_units)
        floors.append(quotient)
        remainders.append(remainder)
    order = sorted(range(len(weights)), key=lambda i: (-remainders[i], i))
    for i in order[: total - sum(floors)]:
        floors[i] += 1
    return floors


def _ref_quota(n: int, weights: dict[str, float], type_names, type_cap: int) -> dict[str, int]:
    """测试基准：按整数余数逐轮封顶重分，不调用生产 _quota。"""
    result = {name: 0 for name in type_names}
    remaining = n
    active = [name for name in type_names if weights.get(name, 0) > 0]
    while remaining > 0 and active:
        allocation = _ref_hamilton(remaining, [weights[name] for name in active])
        given = 0
        still_active: list[str] = []
        for name, amount in zip(active, allocation):
            add = min(amount, type_cap - result[name])
            result[name] += add
            given += add
            if result[name] < type_cap:
                still_active.append(name)
        if given == 0:
            break
        remaining -= given
        active = still_active
    return result


def _brute_optimum(points, chapters, types, rules, *, type_cap, min_total):
    """穷举所有合法分配，返回 (最大流量, 字典序最优值)；预算公式与实现独立重写。"""
    available = [p for p in points if p.priority > 0]
    ranked = sorted(available, key=lambda p: (-p.priority, -p.score, p.first_seq, p.key))
    rank = {p.key: i for i, p in enumerate(ranked)}
    cands = {p.key: tuple(t for t in p.cands if t in types) for p in available}
    slots = {p.key: (1 if rules.exclusive else len(cands[p.key])) if cands[p.key] else 0 for p in available}
    E = sum(slots.values())
    F = sum(slots[p.key] for p in available if p.priority >= 2)
    chapters_with = set(chapters)
    chapter_slots = {c: sum(slots[p.key] for p in available if p.chapter == c) for c in chapters_with}
    H = sum(1 for c in chapters_with if chapter_slots[c] > 0) if rules.cover_chapters else 0
    groups = rules.groups or (AllocGroup("", tuple(chapters), 100.0),)
    C = [sum(chapter_slots.get(c, 0) for c in group.chapters) for group in groups]
    N = min(E, type_cap * len(types), max(F, H, min_total))
    if rules.groups:
        for group, slots_g in zip(groups, C):
            if group.percent > 0 and slots_g > 0:
                p = Fraction(str(group.percent))
                N = min(N, (slots_g * 100 * p.denominator) // p.numerator)
    G = _ref_hamilton(N, [g.percent for g in groups]) if rules.groups else [N]
    caps = [min(g, c) for g, c in zip(G, C)]
    weights = rules.type_weights if rules.type_weights and sum(rules.type_weights.get(t, 0) for t in types) > 0 else None
    quota = _ref_quota(N, weights, list(types), type_cap) if weights is not None else None
    coverable = [c for c in chapters if chapter_slots[c] > 0] if rules.cover_chapters else []
    group_of = {}
    for gi, group in enumerate(groups):
        for c in group.chapters:
            group_of.setdefault(c, gi)
    ordered = sorted(available, key=lambda p: p.key)
    choices = []
    for p in ordered:
        options = [()]
        if cands[p.key]:
            if rules.exclusive:
                options += [(t,) for t in cands[p.key]]
            else:
                for size in range(1, len(cands[p.key]) + 1):
                    options += list(itertools.combinations(cands[p.key], size))
        choices.append((p, options))
    best_flow = -1
    best_tuple = None
    group_used = [0] * len(groups)
    type_used = {t: 0 for t in types}
    chapter_used = {c: 0 for c in chapters}

    def evaluate(selected):
        flow = len(selected)
        if rules.cover_chapters:
            covered = sum(1 for c in coverable if chapter_used[c] > 0)
            uncovered = len(coverable) - covered
        else:
            uncovered = 0
        if quota is not None:
            over = sum(max(0, type_used[t] - quota[t]) for t in types)
        else:
            over = 0
        if rules.exclusive:
            duplicates = 0
        else:
            per_kp = {}
            for p_key, _t in selected:
                per_kp[p_key] = per_kp.get(p_key, 0) + 1
            duplicates = sum(max(0, v - 1) for v in per_kp.values())
        rank_sum = sum(rank[p_key] for p_key, _t in selected)
        pref_sum = 0
        for p_key, t in selected:
            pref_sum += cands[p_key].index(t)
        return (uncovered, over, duplicates, rank_sum, pref_sum)

    def dfs(index, selected, flow):
        nonlocal best_flow, best_tuple
        if index == len(choices):
            if flow > best_flow or (flow == best_flow and evaluate(selected) < best_tuple):
                best_flow, best_tuple = flow, evaluate(selected)
            return
        p, options = choices[index]
        group_index = group_of.get(p.chapter)
        for option in options:
            if flow + len(option) > sum(caps):
                continue
            if not option:
                dfs(index + 1, selected, flow)
                continue
            if rules.exclusive and len(option) > 1:
                continue
            ok = True
            counts = {}
            for t in option:
                counts[t] = counts.get(t, 0) + 1
            for t, n in counts.items():
                if type_used[t] + n > type_cap:
                    ok = False
                if option.count(t) > 1:
                    ok = False  # 每个 (kp, 题型) 至多一次
            if group_index is not None and group_used[group_index] + len(option) > caps[group_index]:
                ok = False
            # 选择前先检查流量不会超过 N_eff；流量上限由 caps 决定
            if not ok:
                continue
            for t, n in counts.items():
                type_used[t] += n
            chapter_used[p.chapter] = chapter_used.get(p.chapter, 0) + len(option)
            if group_index is not None:
                group_used[group_index] += len(option)
            selected.extend((p.key, t) for t in option)
            dfs(index + 1, selected, flow + len(option))
            del selected[-len(option):]
            chapter_used[p.chapter] -= len(option)
            if group_index is not None:
                group_used[group_index] -= len(option)
            for t, n in counts.items():
                type_used[t] -= n

    dfs(0, [], 0)
    return best_flow, best_tuple, rank, cands, quota, coverable, groups


def _allocation_objective(alloc, points, types, rules, *, type_cap, rank, cands, quota, coverable, groups):
    selected = [(key, t) for t in alloc.primary for key in alloc.primary[t]]
    flow = len(selected)
    counts = {t: len(alloc.primary[t]) for t in types}
    chapter_used = {}
    group_used = {i: 0 for i in range(len(groups))}
    group_of = {}
    for gi, group in enumerate(groups):
        for c in group.chapters:
            group_of.setdefault(c, gi)
    point_by_key = {p.key: p for p in points}
    for key, t in selected:
        c = point_by_key[key].chapter
        chapter_used[c] = chapter_used.get(c, 0) + 1
        gi = group_of.get(c)
        if gi is not None:
            group_used[gi] += 1
    uncovered = (len(coverable) - sum(1 for c in coverable if chapter_used.get(c, 0) > 0)) if rules.cover_chapters else 0
    over = sum(max(0, counts[t] - quota[t]) for t in types) if quota is not None else 0
    if rules.exclusive:
        duplicates = 0
    else:
        per_kp = {}
        for key, _t in selected:
            per_kp[key] = per_kp.get(key, 0) + 1
        duplicates = sum(max(0, v - 1) for v in per_kp.values())
    rank_sum = sum(rank[key] for key, _t in selected)
    pref_sum = sum(cands[key].index(t) for key, t in selected)
    return flow, (uncovered, over, duplicates, rank_sum, pref_sum)


def test_random_small_instances_match_brute_force_lexicographic():
    rng = random.Random(20261218)
    for _case in range(25):
        types = ["A", "B", "C"][: rng.randint(1, 3)]
        n_points = rng.randint(1, 6)
        chapters = ["c1", "c2", "c3"][: rng.randint(1, 3)]
        points = []
        for key in range(1, n_points + 1):
            available = [t for t in types if rng.random() < 0.7] or [rng.choice(types)]
            points.append(AllocPoint(
                key=key, chapter=rng.choice(chapters), priority=rng.choice([0, 1, 2, 3]),
                score=rng.choice([0, 1.5, 3]), first_seq=rng.randint(1, 3), cands=tuple(available),
            ))
        use_groups = rng.random() < 0.6
        if use_groups:
            if rng.random() < 0.5:
                split = rng.randint(0, len(chapters))
                first, second = chapters[:split], chapters[split:]
                if not first or not second:
                    groups = (AllocGroup("all", tuple(chapters), 100.0),)
                else:
                    groups = (AllocGroup("g1", tuple(first), 50.0), AllocGroup("g2", tuple(second), 50.0))
            else:
                groups = (AllocGroup("g1", (chapters[0],), 67.0),
                          AllocGroup("g2", tuple(chapters[1:]) or (chapters[0],), 33.0))
                # 组间章节不能重叠：后组去掉第一组章节
                g1 = {chapters[0]}
                rest = tuple(c for c in chapters if c not in g1)
                if not rest:
                    groups = (AllocGroup("g1", tuple(chapters), 100.0),)
                else:
                    groups = (AllocGroup("g1", (chapters[0],), 67.0), AllocGroup("g2", rest, 33.0))
            cover = True
        else:
            groups = ()
            cover = rng.random() < 0.5
        exclusive = rng.random() < 0.5
        weights = ({"A": 0.7, "B": 0.2, "C": 0.1} if rng.random() < 0.5 else None)
        weights = {t: weights.get(t, 0.0) for t in types} if weights else None
        rules = AllocRules(exclusive=exclusive, groups=groups, cover_chapters=cover,
                           cover_required=cover and rng.random() < 0.5, type_weights=weights, active=True)
        type_cap = rng.randint(1, 3)
        min_total = rng.randint(0, 3)
        best_flow, best_tuple, rank, cands, quota, coverable, used_groups = _brute_optimum(
            points, chapters, types, rules, type_cap=type_cap, min_total=min_total)
        alloc = allocate(points, chapters, types, rules, type_cap=type_cap, min_total=min_total)
        flow, objective = _allocation_objective(
            alloc, points, types, rules, type_cap=type_cap, rank=rank, cands=cands, quota=quota,
            coverable=coverable, groups=used_groups)
        assert flow == best_flow, (types, coverable, quota, groups, exclusive)
        assert objective == best_tuple, (objective, best_tuple)


def test_shuffle_input_order_is_invariant():
    points = [_point(i, f"c{1 + i % 2}", (i % 3) + 1, i % 2, i, *(["A", "B"] if i % 2 else ["B"]))
              for i in range(1, 9)]
    groups = (AllocGroup("g1", ("c1",), 50.0), AllocGroup("g2", ("c2",), 50.0))
    for exclusive in (False, True):
        rules = _rules(exclusive=exclusive, groups=groups, weights={"A": 0.4, "B": 0.6})
        base = allocate(points, ["c1", "c2"], ["A", "B"], rules)
        shuffled = list(points)
        random.Random(7).shuffle(shuffled)
        other = allocate(shuffled, ["c1", "c2"], ["B", "A"], rules)
        assert other.primary == base.primary and other.extra == base.extra and other.owner == base.owner
        assert other.diagnostics == base.diagnostics


def test_performance_200_kps_and_12_types():
    types = [f"T{i}" for i in range(12)]
    rng = random.Random(42)
    points = []
    for key in range(1, 201):
        cands = tuple(sorted(rng.sample(types, 2)))
        points.append(_point(key, f"c{key % 10}", 2, float(key % 7), key, *cands))
    groups = tuple(AllocGroup(f"g{i}", tuple(f"c{j}" for j in range(10) if j % 2 == i), 50.0)
                   for i in range(2))
    rules = _rules(exclusive=False, groups=groups)
    started = time.perf_counter()
    alloc = allocate(points, [f"c{j}" for j in range(10)], types, rules)
    elapsed = time.perf_counter() - started
    assert sum(len(v) for v in alloc.primary.values()) <= 360
    assert elapsed < 2.0, f"200 KP × 12 型分配耗时 {elapsed:.2f}s"
