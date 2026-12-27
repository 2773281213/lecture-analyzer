"""题型综合判断：重要程度、适合题型、取舍与用户改放。"""

import json
import re
import sqlite3

import pytest
from fastapi.testclient import TestClient

from lecture_analyzer.config import AppConfig, PathsConfig
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.exam_plans import ExamPlan, ExamPlanStore, PlanChapterWeight, PlanQuestionType
from lecture_analyzer.knowledge import (
    CourseMemory, HistorySignal, ResolvedIntegration, ResolvedKP, ResolvedReference,
)
from lecture_analyzer.library import CheckedSignal, Library
from lecture_analyzer.library_schema import MIGRATIONS, SCHEMA_VERSION
from lecture_analyzer.pipeline.allocation import (
    AllocGroup, AllocPoint, AllocRules, EssayCandidate, allocate, pick_essays, type_slots,
)
from lecture_analyzer.pipeline.review import ReviewContext
from lecture_analyzer.pipeline.review_types import (
    StoredTypeAssignments, course_allocation, generate_type_review, type_review_book, type_review_book_with_plan,
)
from lecture_analyzer.pipeline.scoring import TeachingFacts, importance, shared_statement, time_marks
from lecture_analyzer.schemas import LectureNotes, Signal
from lecture_analyzer.web import create_app

from .conftest import RoutingProvider, make_profile


def _signal(kind, strength, quote="原话", meaning=""):
    return HistorySignal(key=1, lecture_id=1, seq=1, type=kind, strength=strength, quote=quote, segment_ids=[1],
                         meaning=meaning)


# ---------- 一、重要程度（程序算，满分 10） ----------


@pytest.mark.parametrize(("signals", "points"), [
    ([("exam_hint", 3)], 5), ([("homework", 3)], 5), ([("exam_hint", 2)], 4), ([("scope_include", 2)], 4),
    ([("emphasis", 3)], 3), ([("emphasis", 2)], 2), ([("common_mistake", 2)], 2), ([("off_slide", 2)], 0),
    ([("emphasis", 3), ("exam_hint", 3), ("emphasis", 3)], 5),  # 取最强的一句，不累加
])
def test_importance_uses_strongest_statement_only(signals, points):
    facts = TeachingFacts(signals=tuple(_signal(*s) for s in signals))
    assert importance(facts, time_marks([facts])).total == points


def test_importance_adds_final_review_repeats_and_time_up_to_ten():
    facts = [TeachingFacts(minutes=m) for m in (40, 30, 20, 10, 5, 4, 3, 2)]
    marks = time_marks(facts)
    assert [importance(f, marks).total for f in facts] == [1.5, 1.5, 0.8, 0.8, 0, 0, 0, 0]
    full = TeachingFacts(signals=(_signal("exam_hint", 3),), seqs=frozenset({1, 3, 9}), in_final_review=True, minutes=40)
    assert importance(full, marks).total == 10
    assert importance(TeachingFacts(seqs=frozenset({1, 2})), marks).total == 0.8
    # 没有录音、只有课件：最多 0.5，不会因为页数多就排到前面
    slides = [TeachingFacts(pages=p) for p in (60, 30, 2, 1)]
    assert [importance(f, time_marks([*facts, *slides])).total for f in slides] == [0.5, 0.5, 0, 0]


def test_statement_about_one_piece_does_not_make_the_whole_composite_a_must():
    """老师只说其中一个小点必考：按它占的讲课时长折算，并写明说的是哪一条。"""
    must = (_signal("exam_hint", 3),)
    part = shared_statement([("壳粒计算", 10, must, ()), ("结构", 20, (), ()), ("疾病", 20, (), ())])
    assert part.points == 1.0 and "壳粒计算" in part.label
    whole = shared_statement([("甲", 10, must, ()), ("乙", 30, must, ())])
    assert whole.points == 5.0 and whole.label == "老师说必考"
    assert shared_statement([("甲", 10, (), ()), ("乙", 30, (), ())]) is None


def test_explicit_exclusion_with_strong_emphasis_is_a_conflict_not_silently_dropped():
    both = TeachingFacts(signals=(_signal("scope_exclude", 3), _signal("emphasis", 3)))
    result = importance(both, time_marks([both]))
    assert result.conflict and not result.excluded and result.total == 3
    only = TeachingFacts(signals=(_signal("scope_exclude", 3), _signal("emphasis", 2)))
    assert importance(only, time_marks([only])).excluded


# ---------- 二、名额 ----------


def _row(count=0, points_each=0.0, total=0.0):
    return {"count": count, "points_each": points_each, "total_points": total}


def test_type_slots_follow_question_counts_not_points():
    slots = type_slots([("论述题", "essay", _row(2, 20, 40)), ("简答题", "short", _row(10, 2, 20)),
                        ("选择题", "choice", _row(20, 2, 40))])
    assert {name: s.slots for name, s in slots.items()} == {"论述题": 6, "简答题": 20, "选择题": 20}
    assert all(not s.estimated for s in slots.values())
    assert type_slots([("论述题", "essay", _row(5))])["论述题"].slots == 8  # 最多 8 道


def test_type_slots_estimate_missing_counts_from_points():
    slots = type_slots([("论述题", "essay", _row(total=40)), ("简答题", "short", _row(total=20)),
                        ("选择题", "choice", _row(total=20)), ("填空题", "fill", None)])
    assert (slots["论述题"].count, slots["论述题"].slots) == (2, 6)
    assert (slots["简答题"].count, slots["简答题"].slots) == (4, 8)
    assert (slots["选择题"].count, slots["选择题"].slots) == (10, 10)
    assert all(s.estimated for s in slots.values()) and slots["填空题"].count == 0
    assert "估算" in slots["论述题"].note(6) and "补填" in slots["论述题"].note(6)
    assert "补填" in slots["填空题"].note(3)
    assert type_slots([("论述题", "essay", _row(2))])["论述题"].note(6) == "考 2 题，备了 6 个"


# ---------- 三、论述取舍 ----------


def _essay(key, chapter="一", value=5.0, fit=3, lock=0):
    return EssayCandidate(keys=(key,), chapter=chapter, importance=value, fit=fit, lock=lock)


def test_pick_essays_named_first_then_half_importance_half_fit():
    picked = pick_essays([_essay(1, "一", 9, 2), _essay(2, "二", 7, 3), _essay(3, "三", 1, 2, lock=1)], 2, chapters=9)
    # 点名的先进；其余：K2 = 7/2+10/2=8.5，K1 = 9/2+6/2=7.5
    assert [c.keys[0] for c in picked] == [3, 2]


def test_pick_essays_limits_one_chapter_to_half_and_never_pads():
    same = [_essay(k, "一", 9) for k in range(1, 6)]
    assert len(pick_essays([*same, _essay(9, "二", 2)], 6, chapters=4)) == 4  # 一章最多 3 道 + 另一章 1 道
    assert len(pick_essays(same, 6, chapters=1)) == 5  # 全课只有一章时不限制
    # 不够格的不凑数：勉强成题又不重要；适合但老师几乎没讲
    assert pick_essays([_essay(1, value=4.9, fit=2), _essay(2, value=1.0, fit=3)], 6, chapters=4) == []


def test_allocate_with_slots_never_exceeds_type_slots_and_locks_come_first():
    rules = AllocRules(True, (), False, False, None, True)
    points = [AllocPoint(k, "一", 1, 10 - k, 1, ("简答题", "选择题")) for k in range(1, 7)]
    points.append(AllocPoint(9, "一", 1, 0.0, 1, ("简答题",), lock=2))
    result = allocate(points, ["一"], ["简答题", "选择题"], rules, type_limits={"简答题": 2, "选择题": 1})
    assert {name: len(keys) for name, keys in result.primary.items()} == {"简答题": 2, "选择题": 1}
    assert result.primary["简答题"][0] == 9  # 用户改放、老师点名的先占名额
    assert sorted(k for keys in result.primary.values() for k in keys) == [1, 2, 9]
    assert result.diagnostics.over_quota == 0


@pytest.mark.parametrize("groups", [
    (),  # 每章保底
    (AllocGroup("前", ("一",), 20.0), AllocGroup("后", ("二", "三"), 80.0)),  # 章节比例
])
def test_pinned_points_stay_even_when_chapter_rules_would_push_them_out(groups):
    rules = AllocRules(True, groups, True, False, None, True)
    points = [AllocPoint(k, chapter, 1, 1.0, k, ("简答题",), lock=2 if k < 3 else 0, pinned=k < 3)
              for k, chapter in ((1, "一"), (2, "一"), (3, "二"), (4, "三"))]
    result = allocate(points, ["一", "二", "三"], ["简答题"], rules, type_limits={"简答题": 2})
    assert result.primary["简答题"][:2] == [1, 2]  # 用户改放的一条不少
    assert not {1, 2} & set(result.extra["简答题"])
    assert result.diagnostics.type_counts["简答题"] == len(result.primary["简答题"])


# ---------- 四、整门课 ----------

NAMES = {1: "实验甲", 2: "过程乙的起始", 3: "过程乙的扩散", 4: "过程乙的结局", 5: "数字丙", 6: "体系丁", 7: "概念戊", 8: "考试安排"}
CHAPTERS = {1: "第一章", 2: "第二章", 3: "第二章", 4: "第二章", 5: "第一章", 6: "第三章", 7: "第一章", 8: "总复习"}
FOUR = ["起因", "步骤", "结果", "意义"]
OLD_TYPES = {k: ["论述题", "简答题"] for k in range(1, 8)}


def _plan(**changes):
    values = dict(exam_form="闭卷", single_type_per_kp=True, question_types=[
        PlanQuestionType(name="论述题", key="essay", count=1),
        PlanQuestionType(name="简答题", key="short", count=1),
        PlanQuestionType(name="选择题", key="choice", count=2),
    ])
    values.update(changes)
    return ExamPlan(**values)


def _add_lecture(library, course, seq, title, keys, signals=(), references=()):
    """signals: (K编号, 类型, 强度, 原话)；references: (本讲第几个知识点, K编号, 目标讲次)。"""
    lecture = library.add_lecture(course, seq, [library.path.parent / f"{seq}.wav"], title=title)
    library.save_notes(lecture.id, LectureNotes(
        title=title, outline=["o"], examples=[], homework=[], signals=[],
        knowledge_points=[{"name": NAMES[k], "summary_md": f"{NAMES[k]}的要点", "slide_pages": [], "segment_ids": [i],
                           "minutes": 20 - k, "question_types": OLD_TYPES.get(k, [])}
                          for i, k in enumerate(keys, start=1)]), "fake", "fake-model")
    library.replace_signals(lecture.id, [CheckedSignal(
        Signal(type=kind, knowledge_point=NAMES[k], strength=strength, quote=quote, meaning="", segment_ids=[1],
               slide_pages=[]), True, "window", [1]) for k, kind, strength, quote in signals])
    CourseMemory(library).apply(course, lecture.id, ResolvedIntegration(
        kps=[ResolvedKP(note_index=i, key=k, is_new=True, name=NAMES[k], chapter=CHAPTERS[k], aliases=[],
                        role="first", minutes=20 - k) for i, k in enumerate(keys, start=1)],
        signal_keys=[k for k, *_ in signals],
        references=[ResolvedReference(note_index=n, key=k, target_seq=seq_, relation="recap", explanation="",
                                      segment_ids=[]) for n, k, seq_ in references]))
    return lecture


def _course(tmp_path, plan=None):
    library = Library(tmp_path / "lecture.db")
    course = library.add_course("免疫学", CourseSettings(subject="免疫学"))
    _add_lecture(library, course, 1, "绪论", [1, 5, 7], signals=[
        (1, "homework", 3, "主观题提前公布，大家自己写答案"), (5, "exam_hint", 3, "这个数字必考"), (5, "emphasis", 3, "记住")])
    _add_lecture(library, course, 2, "过程与体系", [2, 3, 4, 6], signals=[(3, "emphasis", 3, "很重要")])
    _add_lecture(library, course, 3, "总复习", [8], references=[(1, 3, 2), (1, 6, 2)])
    if plan is not None:
        store = ExamPlanStore(library)
        store.save_draft(course, plan.computed(), "m")
        course = store.confirm(library.course_by_id(course.id))[0]
    return library, course


def _judgement(**changes):
    small = {1: ["简答题"], 2: ["简答题", "选择题"], 3: ["简答题"], 4: ["选择题"], 5: ["选择题"], 6: ["简答题"],
             7: ["选择题"], 8: []}
    data = {
        "assignments": [{"kp": f"K{k}", "question_types": types, "named_type": "论述题" if k == 1 else "",
                         "reason": "单个数字" if k == 5 else "两三点能答完", "not_point": k == 8}
                        for k, types in small.items()],
        "essays": [
            {"title": "过程乙的全过程", "kps": ["K2", "K3", "K4"], "kind": "过程或机制", "aspects": FOUR, "fit": 3, "named": False, "reason": "完整的过程"},
            {"title": "实验甲", "kps": ["K1"], "kind": "过程或机制", "aspects": FOUR, "fit": 3, "named": True, "reason": "完整的实验推理"},
            {"title": "体系丁", "kps": ["K6"], "kind": "过程或机制", "aspects": FOUR, "fit": 3, "named": False, "reason": "成体系的分类"},
        ],
    }
    data.update(changes)
    return json.dumps(data, ensure_ascii=False)


def _group_response(*keys):
    return json.dumps({"strategy_md": "", "entries": [
        {"kp": f"K{k}", "answer_md": f"答案{k}", "emphasis": [], "examples": []} for k in keys]}, ensure_ascii=False)


def _generate(library, course, judgement=None, **kwargs):
    provider = RoutingProvider({"KPTypeClassification": [judgement or _judgement()],
                                "TypeReviewGroup": [_group_response(*range(1, 9))]}, make_profile())
    reports = []
    generate_type_review(ReviewContext(library, provider, report=reports.append), course, **kwargs)
    return provider, reports


def _names(book):
    return {group.question_type: [entry.name for entry in group.entries] for group in book.groups}


def test_whole_course_is_judged_once_and_emphasis_alone_is_not_an_essay(tmp_path):
    library, course = _course(tmp_path, _plan())
    provider, reports = _generate(library, course)
    calls = [c for c in provider.calls if c["schema"].__name__ == "KPTypeClassification"]
    assert len(calls) == 1
    text = calls[0]["parts"][0].text
    assert all(f"[K{k}]" in text for k in range(1, 9))  # 笔记标注过题型的也一起判断
    assert "主观题提前公布" in text  # 原话给模型，用来认出老师点名的题型
    assert "数字丙" not in "".join(_names(type_review_book(library, course))["论述题"])
    assert any("重新判断" in line or "综合判断" in line for line in reports)

    names = _names(type_review_book(library, course))
    # 老师点名的先进；三条拆碎的知识点合成一道大题，不再出现在别的题型里
    assert names["论述题"] == ["实验甲", "过程乙的全过程", "体系丁"]
    assert not {"过程乙的起始", "过程乙的扩散", "过程乙的结局", "实验甲"} & {*names["简答题"], *names["选择题"]}
    assert names["选择题"] == ["数字丙", "概念戊"]
    assert "考试安排" not in str(names)
    # 再点一次更新：判断还有效，不再调用
    assert not [c for c in _generate(library, course)[0].calls if c["schema"].__name__ == "KPTypeClassification"]


def test_composite_essay_merges_material_and_owner_covers_members(tmp_path):
    library, course = _course(tmp_path, _plan())
    provider, _ = _generate(library, course)
    essay_input = next(c["parts"][0].text for c in provider.calls if c["schema"].__name__ == "TypeReviewGroup"
                       and "过程乙的全过程" in c["parts"][0].text)
    assert all(f"{NAMES[k]}的要点" in essay_input for k in (2, 3, 4))
    entry = next(e for g in type_review_book(library, course).groups for e in g.entries if e.name == "过程乙的全过程")
    assert entry.members == ("过程乙的起始", "过程乙的扩散", "过程乙的结局")
    assert entry.generated and entry.answer_md == "答案2"
    owner = course_allocation(library, course).owner
    assert {owner[k] for k in (2, 3, 4)} == {"论述题"}


def test_essay_reason_combines_evidence_and_fit(tmp_path):
    library, course = _course(tmp_path, _plan())
    _generate(library, course)
    essays = {e.name: e.reason for g in type_review_book(library, course).groups if g.type_key == "essay" for e in g.entries}
    assert "点名" in essays["实验甲"] and "完整的实验推理" in essays["实验甲"]
    assert "总复习" in essays["体系丁"] and "成体系的分类" in essays["体系丁"]


def test_unselected_big_topics_return_to_their_first_choice(tmp_path):
    essays = json.loads(_judgement())["essays"]
    essays += [{"title": "", "kps": ["K7"], "fit": 2, "named": False, "reason": "勉强"}]
    library, course = _course(tmp_path, _plan())
    _generate(library, course, _judgement(essays=essays))
    names = _names(type_review_book(library, course))
    assert "概念戊" not in names["论述题"] and "概念戊" in names["选择题"]


def test_point_named_for_another_type_is_not_merged_into_an_essay(tmp_path):
    """老师说出成客观选择题的内容，模型合进了大题也要拿出来，照老师说的放。"""
    library, course = _course(tmp_path, _plan())
    lecture = library.lectures(course)[1]
    library.replace_signals(lecture.id, [CheckedSignal(
        Signal(type="exam_hint", knowledge_point=NAMES[3], strength=3, quote="这个出成客观选择题", meaning="",
               segment_ids=[1], slide_pages=[]), True, "window", [1])])
    kp_id = library.conn.execute("SELECT id FROM knowledge_point WHERE key = 3").fetchone()[0]
    library.conn.execute("INSERT INTO kp_signal (signal_id, kp_id) VALUES (?, ?)",
                         (library.signal_ids(lecture.id)[0], kp_id))
    library.conn.commit()
    data = json.loads(_judgement())
    data["assignments"][2]["named_type"] = "选择题"
    _generate(library, course, json.dumps(data, ensure_ascii=False))
    book = type_review_book(library, course)
    essay = next(e for g in book.groups for e in g.entries if e.members)
    assert essay.members == ("过程乙的起始", "过程乙的结局")
    assert "过程乙的扩散" in _names(book)["选择题"]


def test_recap_entries_credit_every_point_they_cover_and_few_aspects_are_not_a_full_essay(tmp_path):
    """书库只把复习汇总连到一两个知识点；模型说明它复习到哪些，全部算「总复习又讲到」。"""
    library, course = _course(tmp_path, _plan())
    data = json.loads(_judgement())
    data["recaps"] = [{"kp": "K8", "covers": ["K1", "K2", "K99"]}, {"kp": "K7", "covers": ["K5"]}]  # K7 不是复习汇总
    data["essays"][2]["aspects"] = ["只有", "两面"]
    data["essays"][0]["kind"] = "其他"  # 逐项介绍一个对象，不是四类大题
    _generate(library, course, json.dumps(data, ensure_ascii=False))
    stored = StoredTypeAssignments.model_validate_json(CourseMemory(library).type_map(course.id).result_json)
    assert stored.recaps == {8: [1, 2]}
    assert [topic.fit for topic in stored.essays] == [2, 3, 2]
    essays = {e.name: e.reason for g in type_review_book(library, course).groups if g.type_key == "essay" for e in g.entries}
    assert "总复习又讲了一遍" in essays["实验甲"]


def test_chapter_distribution_still_applies(tmp_path):
    plan = _plan(chapter_weights=[
        PlanChapterWeight(label="前", chapter_range="1-1", chapters=["第一章"], percent=50),
        PlanChapterWeight(label="后", chapter_range="rest", percent=50)])
    library, course = _course(tmp_path, plan)
    _generate(library, course)
    diagnostics = type_review_book(library, course).allocation
    assert diagnostics is not None and [g.actual for g in diagnostics.groups] == [g.target for g in diagnostics.groups]


def test_no_rule_course_uses_slots_without_diagnostics(tmp_path):
    library, course = _course(tmp_path, _plan(single_type_per_kp=False))
    _generate(library, course)
    book = type_review_book(library, course)
    assert book.allocation is None
    assert [len(g.entries) for g in book.groups if g.type_key == "essay"] == [3]
    assert course_allocation(library, course) is None


# ---------- 五、旧书库、旧归类结果 ----------


def test_v7_library_upgrades_to_v8_with_backup(tmp_path):
    path = tmp_path / "lecture.db"
    conn = sqlite3.connect(path)
    for version in range(1, 8):
        conn.executescript(MIGRATIONS[version])
    conn.execute("INSERT INTO course (id, name, subject, teaching, note_language, created_at)"
                 " VALUES (1, '旧课', '', 'zh', 'zh', '2026-01-01')")
    conn.commit()
    conn.close()
    with Library(path) as library:
        assert library.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        memory = CourseMemory(library)
        assert library.course("旧课").id == 1 and memory.type_overrides(1) == {}
        memory.set_type_overrides(1, ["甲"], "简答题")
        library.delete_course(1)
        assert library.conn.execute("SELECT COUNT(*) FROM review_type_override").fetchone()[0] == 0
    backup = sqlite3.connect(tmp_path / "lecture.db.bak-v7")
    assert backup.execute("PRAGMA user_version").fetchone()[0] == 7
    backup.close()


def test_old_classification_is_still_shown_and_page_says_it_will_be_judged_again(tmp_path):
    library, course = _course(tmp_path, _plan())
    book = type_review_book(library, course)
    assert book.needs_judgement
    assert _names(book)["论述题"]  # 旧的标注照样能看
    page = _client(tmp_path).get(f"/courses/{course.id}/review?mode=types").text
    assert "还没有综合判断" in page
    _generate(library, course)
    assert not type_review_book(library, course).needs_judgement
    assert "还没有综合判断" not in _client(tmp_path).get(f"/courses/{course.id}/review?mode=types").text


def test_old_cache_without_version_is_read_as_old_result(tmp_path):
    old = StoredTypeAssignments.model_validate_json('{"assignments": {"1": ["简答题"]}}')
    assert old.version == 1 and old.essays == [] and old.assignments == {1: ["简答题"]}


def test_new_lecture_keeps_showing_last_judgement_until_judged_again(tmp_path):
    library, course = _course(tmp_path, _plan())
    _generate(library, course)
    NAMES[9], CHAPTERS[9] = "新知识点", "第三章"
    try:
        _add_lecture(library, course, 4, "补课", [9])
        book = type_review_book(library, course)
        assert _names(book)["论述题"] == ["实验甲", "过程乙的全过程", "体系丁"]
        assert book.unclassified_pending
    finally:
        del NAMES[9], CHAPTERS[9]


# ---------- 六、用户改放 ----------


def _client(tmp_path):
    cfg = AppConfig(root=tmp_path, paths=PathsConfig(data_dir=tmp_path))
    return TestClient(create_app(cfg), base_url="http://127.0.0.1")


def _move(client, course, keys, to):
    token = client.app.state.csrf_token
    return client.post(f"/courses/{course.id}/review/move", data={
        "csrf": token, "kp": [str(k) for k in keys], "to": to, "type": "论述题"}, follow_redirects=False)


def test_user_move_wins_and_survives_judging_again(tmp_path):
    library, course = _course(tmp_path, _plan())
    _generate(library, course)
    client = _client(tmp_path)
    assert _move(client, course, [2, 3, 4], "简答题").status_code == 303
    assert _move(client, course, [5], "论述题").status_code == 303
    names = _names(type_review_book(library, course))
    assert names["论述题"][0] == "数字丙" and "过程乙的全过程" not in names["论述题"]
    assert set(names["简答题"]) <= {"过程乙的起始", "过程乙的扩散", "过程乙的结局"}
    _generate(library, course, regenerate_all=True)  # 全部重新判断、重新整理
    again = _names(type_review_book(library, course))
    assert again == names
    moved = next(e for g in type_review_book(library, course).groups for e in g.entries if e.name == "数字丙")
    assert moved.moved and "你" in moved.reason
    # 恢复自动
    assert _move(client, course, [5], "").status_code == 303
    assert "数字丙" not in _names(type_review_book(library, course))["论述题"]


def test_user_move_is_not_pushed_out_by_chapter_distribution(tmp_path):
    library, course = _course(tmp_path, _plan(chapter_weights=[
        PlanChapterWeight(label="前", chapter_range="1-1", chapters=["第一章"], percent=10),
        PlanChapterWeight(label="后", chapter_range="rest", percent=90)]))
    _generate(library, course)
    client = _client(tmp_path)
    _move(client, course, [5, 7], "简答题")
    _move(client, course, [1], "论述题")
    names = _names(type_review_book(library, course))
    assert {"数字丙", "概念戊"} <= set(names["简答题"]) and "实验甲" in names["论述题"]


def test_moved_points_do_not_take_slots_from_the_others(tmp_path):
    """名额只有 1 个时改放进来一条：原来备的那条还在；别的题型也不跟着换。"""
    library, course = _course(tmp_path, _plan(question_types=[
        PlanQuestionType(name="简答题", count=1, points_each=10, total_points=10),
        PlanQuestionType(name="论述题", count=1, points_each=20, total_points=20)]))
    _generate(library, course)
    before = _names(type_review_book(library, course))
    essay = next(g for g in type_review_book(library, course).groups if g.question_type == "论述题")
    composite = next(e for e in essay.entries if len(e.keys) > 1)
    client = _client(tmp_path)
    _move(client, course, composite.keys, "简答题")
    after = _names(type_review_book(library, course))
    assert set(before["简答题"]) <= set(after["简答题"])
    assert len(after["简答题"]) == len(before["简答题"]) + len(composite.keys)
    assert after["论述题"] == [name for name in before["论述题"] if name != composite.name]


def test_undo_puts_a_composite_essay_back_in_one_go(tmp_path):
    library, course = _course(tmp_path, _plan())
    _generate(library, course)
    client = _client(tmp_path)
    _move(client, course, [5], "论述题")  # 早先改放过的一条：撤销后回到论述题，不是回到自动判断
    before = _names(type_review_book(library, course))
    for keys in ([2, 3, 4], [5]):
        response = _move(client, course, keys, "简答题")
        toast = client.get(response.headers["location"]).text.split('id="toast"', 1)[1].split("</div>", 1)[0]
        assert "撤销" in toast and 'data-kind="undo"' in toast
        fields: dict[str, list[str]] = {}
        for name, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', toast):
            fields.setdefault(name, []).append(value)
        assert fields["kp"] == [str(key) for key in keys]
        done = client.post(re.search(r'action="([^"]+)"', toast)[1], data=fields, follow_redirects=False)
        assert done.headers["location"].endswith(f"#k-{keys[0]}")
        assert _names(type_review_book(library, course)) == before
    assert CourseMemory(library).type_overrides(course.id) == {"数字丙": "论述题"}


def test_moving_a_point_leaves_another_point_named_like_its_alias_alone(tmp_path):
    """「概念戊」的别名里有另一个知识点「数字丙」的名称：两条的改放各记各的。"""
    library, course = _course(tmp_path, _plan())
    library.conn.execute("UPDATE knowledge_point SET aliases = ? WHERE name = ?",
                         (json.dumps(["数字丙", "戊的旧名"], ensure_ascii=False), "概念戊"))
    library.conn.commit()
    _generate(library, course)
    client = _client(tmp_path)
    _move(client, course, [5], "论述题")
    names = _names(type_review_book(library, course))
    assert "数字丙" in names["论述题"] and "概念戊" not in names["论述题"]  # 不会连带改放
    _move(client, course, [7], "简答题")
    assert CourseMemory(library).type_overrides(course.id) == {"数字丙": "论述题", "概念戊": "简答题"}


def test_move_rejects_unknown_type_and_point(tmp_path):
    library, course = _course(tmp_path, _plan())
    _generate(library, course)
    client = _client(tmp_path)
    _move(client, course, [5], "口试题")
    _move(client, course, [99], "论述题")
    assert CourseMemory(library).type_overrides(course.id) == {}


# ---------- 七、页面 ----------


def test_page_shows_counts_reason_and_move_form(tmp_path):
    library, course = _course(tmp_path, _plan())
    _generate(library, course)
    page = _client(tmp_path).get(f"/courses/{course.id}/review?mode=types&type=论述题").text
    assert "考 1 道，备 3 个" in page
    assert "完整的实验推理" in page and "改放到" in page
    assert "过程乙的起始" in page  # 合成的大题写明由哪几个知识点组成


def test_marking_a_composite_essay_reviewed_marks_its_points(tmp_path):
    library, course = _course(tmp_path, _plan())
    _generate(library, course)
    client = _client(tmp_path)

    def toggle(state):
        client.post(f"/courses/{course.id}/reviewed", data={
            "csrf": client.app.state.csrf_token, "name": "过程乙的全过程", "key": "2", "reviewed": state,
            "back": "review", "mode": "types", "kp": ["2", "3", "4"]}, follow_redirects=False)
        return next(e for g in type_review_book(library, course).groups for e in g.entries if e.members).reviewed

    assert toggle("1") and library.reviewed_names(course.id) == {"过程乙的起始", "过程乙的扩散", "过程乙的结局"}
    assert not toggle("0") and library.reviewed_names(course.id) == set()


def test_page_marks_scope_conflict_and_missing_recording(tmp_path):
    library, course = _course(tmp_path, _plan())
    lecture = library.lectures(course)[0]
    library.replace_signals(lecture.id, [CheckedSignal(
        Signal(type=kind, knowledge_point=NAMES[5], strength=3, quote=quote, meaning="", segment_ids=[1],
               slide_pages=[]), True, "window", [1]) for kind, quote in (("scope_exclude", "这个不考"), ("emphasis", "很重要"))])
    ids = library.signal_ids(lecture.id)
    kp_id = library.conn.execute("SELECT id FROM knowledge_point WHERE key = 5").fetchone()[0]
    library.conn.executemany("INSERT INTO kp_signal (signal_id, kp_id) VALUES (?, ?)", [(i, kp_id) for i in ids])
    library.conn.commit()
    _generate(library, course)
    entry = next(e for g in type_review_book(library, course).groups for e in [*g.entries, *g.extra_entries]
                 if e.name == "数字丙")
    assert "说法有冲突" in entry.flags and entry.priority > 0


def test_hint_when_one_chapter_has_three_important_short_answers(tmp_path):
    library, course = _course(tmp_path, _plan(question_types=[
        PlanQuestionType(name="论述题", key="essay", count=1), PlanQuestionType(name="简答题", key="short", count=4)]))
    lecture = library.lectures(course)[1]
    rows = library.conn.execute("SELECT id, key FROM knowledge_point").fetchall()
    ids = {row["key"]: row["id"] for row in rows}
    library.replace_signals(lecture.id, [CheckedSignal(
        Signal(type="exam_hint", knowledge_point=NAMES[k], strength=3, quote="必考", meaning="", segment_ids=[1],
               slide_pages=[]), True, "window", [1]) for k in (2, 3, 4)])
    library.conn.executemany("INSERT INTO kp_signal (signal_id, kp_id) VALUES (?, ?)",
                             list(zip(library.signal_ids(lecture.id), (ids[2], ids[3], ids[4]))))
    library.conn.commit()
    kinds = [{"kp": f"K{k}", "question_types": ["简答题"]} for k in range(1, 8)]
    _generate(library, course, _judgement(assignments=kinds, essays=[]))
    book = type_review_book_with_plan(library, course)[0]
    [hint] = book.merge_hints
    assert "第二章" in hint and "合成一道论述" in hint
