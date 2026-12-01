"""总复习「按题型」模式：v6 迁移、CourseMemory 的按题型存储，以及 3a 的题型解析、归类与规划。"""

import json
import sqlite3
from pathlib import Path

from lecture_analyzer.course import CourseSettings
from lecture_analyzer.exam_plans import ExamPlan, PlanQuestionType
from lecture_analyzer.knowledge import CourseMemory, HistorySignal, KPAppearance, KnowledgePoint
from lecture_analyzer.library import Library
from lecture_analyzer.library_schema import MIGRATIONS, SCHEMA_VERSION
from lecture_analyzer.pipeline import review_types
from lecture_analyzer.pipeline.review import CourseMaterial, ReviewContext
from lecture_analyzer.pipeline.review_types import (
    DEFAULT_QUESTION_TYPES, TargetType, build_assignment_plan, ensure_type_assignments, map_note_types,
    plan_type_review, resolve_target_types,
)
from lecture_analyzer.pipeline.scoring import KPScore, ScorePart, Scoring
from lecture_analyzer.schemas import LectureNotes

from .conftest import RoutingProvider, make_profile

DB = "lecture.db"


def _legacy_library(path: Path) -> None:
    """建一个停在 v5 的旧书库，并写一门课。"""
    conn = sqlite3.connect(path)
    try:
        for version in range(1, 6):
            conn.executescript(MIGRATIONS[version])
        conn.execute(
            "INSERT INTO course (name, subject, teaching, note_language, created_at)"
            " VALUES ('病毒学', '病毒学', 'zh', 'zh', '2026-10-01')"
        )
        conn.commit()
    finally:
        conn.close()


def test_migration_from_v5_adds_type_review_tables(tmp_path):
    path = tmp_path / DB
    _legacy_library(path)
    with Library(path) as library:
        assert library.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 6
        [course] = library.courses()
        assert course.name == "病毒学"
        memory = CourseMemory(library)
        assert memory.type_reviews(course.id) == {} and memory.type_map(course.id) is None
        columns = {row["name"] for row in library.conn.execute("PRAGMA table_info(review_by_type)")}
        assert columns == {"course_id", "question_type", "type_key", "fingerprint", "result_json", "model_profile",
                           "model", "created_at"}
        map_columns = {row["name"] for row in library.conn.execute("PRAGMA table_info(review_type_map)")}
        assert map_columns == {"course_id", "fingerprint", "result_json", "model_profile", "model", "created_at"}
    assert (tmp_path / f"{DB}.bak-v5").is_file()


def test_course_memory_type_review_and_map_crud_and_cascade(tmp_path):
    profile = make_profile()
    with Library(tmp_path / DB) as library:
        course = library.add_course("药理学", CourseSettings(subject="药理学"))
        memory = CourseMemory(library)
        assert memory.type_reviews(course.id) == {} and memory.type_map(course.id) is None

        memory.save_type_review(course.id, "名词解释", "term", "f1", '{"v": 1}', profile)
        memory.save_type_review(course.id, "简答题", "short", "f1", '{"v": 2}', profile)
        stored = memory.type_reviews(course.id)
        assert set(stored) == {"名词解释", "简答题"}
        first = stored["名词解释"]
        assert (first.question_type, first.type_key, first.fingerprint, first.result_json, first.model) == (
            "名词解释", "term", "f1", '{"v": 1}', "fake-model")
        assert first.created_at

        # 同一题型再存一次：覆盖原来那份，不新增
        memory.save_type_review(course.id, "名词解释", "term", "f2", '{"v": 3}', profile)
        stored = memory.type_reviews(course.id)
        assert len(stored) == 2
        assert (stored["名词解释"].fingerprint, stored["名词解释"].result_json) == ("f2", '{"v": 3}')

        # 只保留现有的题型
        memory.prune_type_reviews(course.id, ["简答题"])
        assert set(memory.type_reviews(course.id)) == {"简答题"}

        # 归类缓存：读、覆盖、清空
        memory.save_type_map(course.id, "map-1", '{"assignments": []}', profile)
        cached = memory.type_map(course.id)
        assert cached is not None
        assert (cached.fingerprint, cached.result_json, cached.model) == ("map-1", '{"assignments": []}', "fake-model")
        assert cached.created_at
        memory.save_type_map(course.id, "map-2", '{"assignments": [1]}', profile)
        assert memory.type_map(course.id).fingerprint == "map-2"
        memory.clear_type_map(course.id)
        assert memory.type_map(course.id) is None

        # 删除课程：两张新表的对应行都随外键级联删除
        memory.save_type_review(course.id, "名词解释", "term", "f2", '{"v": 3}', profile)
        memory.save_type_map(course.id, "map-3", "{}", profile)
        library.delete_course(course.id)
        assert memory.type_reviews(course.id) == {} and memory.type_map(course.id) is None
        for table in ("review_by_type", "review_type_map"):
            assert library.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_resolve_target_types_filters_other_and_falls_back_to_generic():
    plan = ExamPlan(question_types=[
        PlanQuestionType(name="A1 型选择题", key="choice"),
        PlanQuestionType(name="简答题", key="short"),
        PlanQuestionType(name="其他", key="other"),
    ])
    targets, generic = resolve_target_types(plan)
    assert not generic and [t.name for t in targets] == ["A1 型选择题", "简答题"]
    assert [t.key for t in targets] == ["choice", "short"] and targets[0].plan_row["name"] == "A1 型选择题"

    dirty = ExamPlan(question_types=[PlanQuestionType(name="其他", key="other"),
                                     PlanQuestionType(name="其他", key="other")])
    targets, generic = resolve_target_types(dirty)
    assert generic and [t.name for t in targets] == list(DEFAULT_QUESTION_TYPES)
    assert all(t.plan_row is None for t in targets)

    targets, generic = resolve_target_types(None)
    assert generic and [t.name for t in targets] == list(DEFAULT_QUESTION_TYPES)

    custom = ExamPlan(question_types=[PlanQuestionType(name="实验设计题", key="other")])
    targets, generic = resolve_target_types(custom)
    assert not generic and [t.name for t in targets] == ["实验设计题"] and targets[0].key == "other"


def test_map_note_types_matches_exact_name_then_normalized_key():
    targets = [
        TargetType("A1 型选择题", "choice", None, ()),
        TargetType("选择题", "choice", None, ()),
        TargetType("名词解释", "term", None, ()),
        TargetType("判断题", "judge", None, ()),
        TargetType("其他", "other", None, ()),
    ]
    assert map_note_types(["选择题", "A1 型选择题", "名词解释", "", "其他", "判断题"], targets) == \
        ["A1 型选择题", "选择题", "名词解释", "判断题"]
    # 没有精确名称匹配时按归一化题型代码匹配；「其他」不能作为目标题型
    assert map_note_types(["单项选择", "简答"], targets) == ["A1 型选择题"]
    assert map_note_types([], targets) == []


def _assignment_course(tmp_path):
    library = Library(tmp_path / "lecture.db")
    course = library.add_course("药理学", CourseSettings(subject="药理学"))
    lecture = library.add_lecture(course, 1, [tmp_path / "1.wav"])
    library.save_notes(lecture.id, LectureNotes(
        title="t", outline=["o"], examples=[], homework=[], signals=[],
        knowledge_points=[
            {"name": "阿司匹林", "summary_md": "小剂量抗血凝", "slide_pages": [], "segment_ids": [1],
             "minutes": 5, "question_types": ["简答题"]},
            {"name": "布洛芬", "summary_md": "解热镇痛", "slide_pages": [], "segment_ids": [2], "minutes": 5},
            {"name": "对乙酰氨基酚", "summary_md": "退热", "slide_pages": [], "segment_ids": [3], "minutes": 5},
        ]), "fake", "fake-model")
    material = CourseMaterial(library, course)
    material.signals = {}
    material.hits = {}
    material.examples = {}
    material.tree = [
        KnowledgePoint(key=index, name=name, chapter="总论", aliases=(),
                       appearances=(KPAppearance(lecture_id=lecture.id, seq=1, note_index=index,
                                                 role="first", minutes=5),))
        for index, name in enumerate(["阿司匹林", "布洛芬", "对乙酰氨基酚"], start=1)
    ]
    return library, course, material


def test_ensure_type_assignments_only_classifies_unmapped_and_caches_by_fingerprint(tmp_path):
    library, course, material = _assignment_course(tmp_path)
    plan = build_assignment_plan(library, course, material)
    assert plan.note_map == {1: ["简答题"]}
    assert [kp.key for kp in plan.unclassified] == [2, 3]
    assert plan.classify_fp

    response = json.dumps({"assignments": [
        {"kp": "K2", "question_types": ["填空题"]},
        {"kp": "K3", "question_types": ["名词解释", "简答题"]},
    ]}, ensure_ascii=False)
    provider = RoutingProvider({"KPTypeClassification": [response]}, make_profile())
    merged, count = ensure_type_assignments(ReviewContext(library, provider), course, plan, material)
    assert merged == {1: ["简答题"], 2: ["填空题"], 3: ["名词解释", "简答题"]}
    assert count == 2 and len(provider.calls) == 1
    text = provider.calls[0]["parts"][0].text
    assert "[K1]" not in text and "[K2]" in text and "[K3]" in text

    # 二次调用命中缓存：0 次模型调用，结果不变
    provider2 = RoutingProvider({"KPTypeClassification": [json.dumps({"assignments": []})]}, make_profile())
    merged2, count2 = ensure_type_assignments(ReviewContext(library, provider2), course, plan, material)
    assert merged2 == merged and count2 == 2 and len(provider2.calls) == 0


def _priority_course(tmp_path):
    library = Library(tmp_path / "lecture.db")
    course = library.add_course("药理学", CourseSettings(subject="药理学"))
    lecture = library.add_lecture(course, 1, [tmp_path / "1.wav"])
    names = [f"知识点{i}" for i in range(1, 17)]
    library.save_notes(lecture.id, LectureNotes(
        title="t", outline=["o"], examples=[], homework=[], signals=[],
        knowledge_points=[{"name": name, "summary_md": f"{name}的要点", "slide_pages": [],
                            "segment_ids": [index], "minutes": 5} for index, name in enumerate(names, start=1)],
    ), "fake", "fake-model")
    material = CourseMaterial(library, course)
    material.hits = {}
    material.examples = {}
    material.tree = [
        KnowledgePoint(key=index, name=names[index - 1], chapter="总论", aliases=(),
                       appearances=(KPAppearance(lecture_id=lecture.id, seq=1, note_index=index,
                                                 role="first", minutes=5),))
        for index in range(1, 17)
    ]

    def signal(key, kind, strength):
        return HistorySignal(key=key, lecture_id=lecture.id, seq=1, type=kind, strength=strength,
                             quote="老师原话", segment_ids=[1])

    material.signals = {
        1: [signal(1, "exam_hint", 1)],  # ★★★
        2: [signal(2, "emphasis", 2)],  # ★★
        3: [signal(3, "emphasis", 2)],  # ★★
        **{key: [signal(key, "recap", 1)] for key in range(4, 16)},  # 12 个 ★
        16: [signal(16, "scope_exclude", 3)],  # 不考
    }
    return library, course, material


def test_plan_type_review_selects_priority2_and_fills_to_10_by_score(tmp_path, monkeypatch):
    library, course, material = _priority_course(tmp_path)
    by_key = {kp.key: kp for kp in material.tree}

    def kpscore(key, score):
        item = KPScore(by_key[key], [], [])
        item.parts = [ScorePart("测试分", score)]
        return item

    ranked = [kpscore(1, 50), kpscore(2, 60), kpscore(3, 55)] + \
        [kpscore(key, 100 - (key - 4)) for key in range(4, 16)]
    monkeypatch.setattr(review_types, "score_course",
                        lambda library, course, cfg: Scoring(ranked=ranked, excluded=[]))

    assignments = {key: ["简答题"] for key in range(1, 16)}
    planned = plan_type_review(library, course, assignments=assignments, material=material)
    group = next(group for group in planned if group.input.target.name == "简答题")
    assert [kp.key for kp in group.input.primary] == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    assert [kp.key for kp in group.input.extra] == [11, 12, 13, 14, 15]
    assert 16 not in [kp.key for kp in group.input.primary] + [kp.key for kp in group.input.extra]
    assert group.needed
    assert all(group.needed is False for group in planned if group.input.target.name != "简答题")

    # 指纹只随题型材料与提示词变化，不受模式一 review_chapter 内容变化影响
    fingerprint = group.fingerprint
    CourseMemory(library).save_review(course.id, "总论", "旧指纹",
                                      json.dumps({"overview_md": "", "entries": []}), make_profile())
    planned_after = plan_type_review(library, course, assignments=assignments, material=material)
    group_after = next(group for group in planned_after if group.input.target.name == "简答题")
    assert group_after.fingerprint == fingerprint
