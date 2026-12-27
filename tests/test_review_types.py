"""总复习「按题型」模式：v6 迁移、CourseMemory 的按题型存储，以及 3a 的题型解析、归类与规划。"""

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from lecture_analyzer.web import review_page
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.exam_plans import ExamPlan, ExamPlanStore, PlanChapterWeight, PlanQuestionType, PlanRule
from lecture_analyzer.knowledge import (
    CourseMemory, HistorySignal, KPAppearance, KnowledgePoint, ResolvedIntegration, ResolvedKP,
)
from lecture_analyzer.library import Library, LibraryError
from lecture_analyzer.library_schema import MIGRATIONS, SCHEMA_VERSION
from lecture_analyzer.pipeline import review_types
from lecture_analyzer.pipeline.review import (
    CourseMaterial, ReviewContext, StoredChapter, StoredEntry, plan_review, review_book, usable_question_types,
)
from lecture_analyzer.pipeline.review_types import (
    DEFAULT_QUESTION_TYPES, TYPE_FORMAT_GUIDES, StoredTypeAssignments, StoredTypeEntry, StoredTypeGroup, TargetType,
    answers_notice,
    TypeGroupInput, TypeGroupView, TypeReviewBook, build_assignment_plan, build_type_system_prompt, cached_assignments,
    course_allocation_rules, ensure_type_assignments, estimate_classify, estimate_type_review, generate_type_review,
    map_note_types, plan_type_review, plan_type_review_with_allocation, render_type_review_markdown,
    resolve_target_types, resolve_type_group, type_review_book, type_review_book_with_plan,
)
from lecture_analyzer.books import build_course_book, export_course
from lecture_analyzer.config import AppConfig, PathsConfig
from lecture_analyzer.web import create_app, views as web_views
from fastapi.testclient import TestClient
from lecture_analyzer.pipeline.scoring import KPScore, ScorePart, Scoring
from lecture_analyzer.schemas import LectureNotes, TypeReviewGroup, WorkedExample

from .conftest import RoutingProvider, dialog, judge_by_notes, make_profile, notice

DB = "lecture.db"
PENDING = "还没有综合判断题型"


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
        assert library.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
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


def test_ensure_type_assignments_judges_whole_course_once_and_caches_by_fingerprint(tmp_path):
    library, course, material = _assignment_course(tmp_path)
    plan = build_assignment_plan(library, course, material)
    assert plan.note_map == {1: ["简答题"]}
    assert [kp.key for kp in plan.unclassified] == [2, 3]
    assert plan.classify_fp

    # 笔记标注过的 K1 也一起判断；模型漏写时沿用笔记标注
    response = json.dumps({"assignments": [
        {"kp": "K2", "question_types": ["填空题"]},
        {"kp": "K3", "question_types": ["名词解释", "简答题"]},
    ]}, ensure_ascii=False)
    provider = RoutingProvider({"KPTypeClassification": [response]}, make_profile())
    merged, count = ensure_type_assignments(ReviewContext(library, provider), course, plan, material)
    assert merged == {1: ["简答题"], 2: ["填空题"], 3: ["名词解释", "简答题"]}
    assert count == 3 and len(provider.calls) == 1
    text = provider.calls[0]["parts"][0].text
    assert "[K1]" in text and "[K2]" in text and "[K3]" in text

    # 二次调用命中缓存：0 次模型调用，结果不变
    provider2 = RoutingProvider({"KPTypeClassification": [json.dumps({"assignments": []})]}, make_profile())
    merged2, count2 = ensure_type_assignments(ReviewContext(library, provider2), course, plan, material)
    assert merged2 == merged and count2 == 3 and len(provider2.calls) == 0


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


def _apply_points(library, course, memory, lecture, points):
    """写一讲笔记并叠加到 L2；points 是 (key, name, question_types) 列表。"""
    library.save_notes(lecture.id, LectureNotes(
        title="t", outline=["o"], examples=[], homework=[], signals=[],
        knowledge_points=[{"name": name, "summary_md": f"{name}的要点", "slide_pages": [],
                            "segment_ids": [index], "minutes": 5, "question_types": types}
                           for index, (key, name, types) in enumerate(points, start=1)],
    ), "fake", "fake-model")
    memory.apply(course, lecture.id, ResolvedIntegration(
        kps=[ResolvedKP(note_index=index, key=key, is_new=True, name=name, chapter="总论", aliases=[],
                        role="first", minutes=5)
             for index, (key, name, _) in enumerate(points, start=1)],
        signal_keys=[], references=[]))


def _course_with_points(tmp_path, lectures_points):
    """建一门课并写多讲 L2；lectures_points 是每讲 (key, name, question_types) 列表。"""
    library = Library(tmp_path / "lecture.db")
    course = library.add_course("药理学", CourseSettings(subject="药理学"))
    memory = CourseMemory(library)
    for seq, points in enumerate(lectures_points, start=1):
        lecture = library.add_lecture(course, seq, [tmp_path / f"{seq}.wav"])
        _apply_points(library, course, memory, lecture, points)
    return library, course


def _two_type_course(tmp_path):
    return _course_with_points(tmp_path, [
        [(1, "阿司匹林", ["名词解释"])],
        [(2, "布洛芬", ["简答题"])],
    ])


def _many_kp_course(tmp_path, count=25):
    points = [(key, f"知识点{key}", ["简答题"]) for key in range(1, count + 1)]
    return _course_with_points(tmp_path, [points, points])


def _confirm_many_short(library, course):
    """考 15 道简答题：名额 30，25 个知识点都进主项，用来测分批。"""
    course = _confirm(library, course, ExamPlan(exam_form="闭卷", question_types=[
        PlanQuestionType(name="简答题", key="short", count=15)]))
    judge_by_notes(library, course)
    return course


def _twelve_kp_course(tmp_path):
    points = [(key, f"知识点{key}", ["简答题"]) for key in range(1, 13)]
    return _course_with_points(tmp_path, [points])


def _single_kp_course(tmp_path):
    return _course_with_points(tmp_path, [[(1, "阿司匹林", [])]])


def _type_group_response(keys, strategy="思路"):
    return json.dumps({"strategy_md": strategy, "entries": [
        {"kp": f"K{key}", "answer_md": f"要点{key}", "emphasis": [], "examples": []} for key in keys
    ]}, ensure_ascii=False)


def test_generate_type_review_end_to_end_concurrent_and_incremental(tmp_path):
    library, course = _two_type_course(tmp_path)
    plan = build_assignment_plan(library, course, CourseMaterial(library, course))
    assert not plan.unclassified and plan.note_map == {1: ["名词解释"], 2: ["简答题"]}

    judge_by_notes(library, course)
    responses = [_type_group_response([1, 2]), _type_group_response([1, 2])]
    provider = RoutingProvider({"TypeReviewGroup": responses}, make_profile())
    notes = generate_type_review(ReviewContext(library, provider), course)
    assert len(notes) == 2 and len(provider.calls) == 2
    memory = CourseMemory(library)
    stored = memory.type_reviews(course.id)
    assert set(stored) == {"名词解释", "简答题"}
    assert StoredTypeGroup.model_validate_json(stored["名词解释"].result_json).strategy_md == "思路"
    assert [entry.key for entry in StoredTypeGroup.model_validate_json(stored["名词解释"].result_json).entries] == [1]
    assert [row["step"] for row in library.cost_summary(course)] == ["review"]

    # 材料没变：增量调用 0 次模型
    provider2 = RoutingProvider({"TypeReviewGroup": [_type_group_response([1])]}, make_profile())
    assert generate_type_review(ReviewContext(library, provider2), course) == []
    assert len(provider2.calls) == 0

    # 改了第 1 讲第 1 个知识点的笔记：重新判断一次全课，只有「名词解释」待更新
    lecture = library.lectures(course)[0]
    notes1 = library.notes(lecture.id)
    notes1.knowledge_points[0].summary_md = "新的名词解释要点"
    library.save_notes(lecture.id, notes1, "fake", "fake-model")
    provider3 = RoutingProvider({"KPTypeClassification": [json.dumps({"assignments": []})],
                                 "TypeReviewGroup": [_type_group_response([1], "名词解释新思路")]}, make_profile())
    notes3 = generate_type_review(ReviewContext(library, provider3), course)
    assert [call["schema"].__name__ for call in provider3.calls] == ["KPTypeClassification", "TypeReviewGroup"] and len(notes3) == 1 and "名词解释" in notes3[0]
    stored3 = memory.type_reviews(course.id)
    assert stored3["简答题"].fingerprint == stored["简答题"].fingerprint
    assert stored3["名词解释"].fingerprint != stored["名词解释"].fingerprint


def test_generate_type_review_batches_over_20_kps(tmp_path):
    library, course = _many_kp_course(tmp_path, 25)
    course = _confirm_many_short(library, course)
    planned = plan_type_review(library, course)
    short_group = next(p for p in planned if p.input.target.name == "简答题")
    assert [len(batch.primary) for batch in short_group.input.batches] == [13, 12]

    provider = RoutingProvider({"TypeReviewGroup": [_type_group_response(range(1, 14), "第1批思路"),
                                                    _type_group_response(range(14, 26), "")]}, make_profile())
    notes = generate_type_review(ReviewContext(library, provider), course)
    assert len(provider.calls) == 2
    next_ask = provider.calls[1]["parts"][1].text
    assert "请继续为题型「简答题」" in next_ask
    assert "严格遵循系统提示中的本题型格式要求" in next_ask and "strategy_md 留空字符串即可" in next_ask
    stored = StoredTypeGroup.model_validate_json(CourseMemory(library).type_reviews(course.id)["简答题"].result_json)
    assert stored.strategy_md == "第1批思路"
    assert [entry.key for entry in stored.entries] == list(range(1, 26))
    assert all(entry.generated for entry in stored.entries)
    assert notes == ["简答题：25 个知识点"]


def test_resolve_type_group_strips_citations_foreign_asides_and_repeated_title():
    kp1 = KnowledgePoint(key=1, name="阿司匹林的剂量分段", chapter="总论", aliases=(),
                         appearances=(KPAppearance(lecture_id=1, seq=1, note_index=1, role="first", minutes=5),))
    kp2 = KnowledgePoint(key=2, name="布洛芬", chapter="总论", aliases=(),
                         appearances=(KPAppearance(lecture_id=1, seq=1, note_index=2, role="first", minutes=5),))
    group = TypeGroupInput(
        target=TargetType("简答题", "short", None, ()), primary=[kp1, kp2], extra=[], sections=[],
        sources={"L1N1": (1, 1), "L1N2": (1, 2)}, quotes={1: 11, 2: 12}, examples={2: (1, 2)},
        materials={1: 5},
    )
    output = TypeReviewGroup.model_validate({
        "strategy_md": "抓住要点（见 Q1、Q2）。",
        "entries": [
            {"kp": "K1", "answer_md": "## 阿司匹林的剂量分段\n\n- 要点（见 Q1、E2）\n- 抗凝（anticoagulant）",
             "emphasis": ["Q1", "M3"], "examples": ["E2", "Q5"]},
            {"kp": "K9", "answer_md": "无效知识点", "emphasis": [], "examples": []},
        ],
    })
    stored = resolve_type_group(output, group)
    assert stored.strategy_md == "抓住要点。"
    k1, k2 = stored.entries
    assert k1.key == 1 and k1.generated
    assert "见 Q1" not in k1.answer_md and "E2" not in k1.answer_md and "anticoagulant" not in k1.answer_md
    assert not k1.answer_md.startswith("##")
    assert k1.signals == [11] and k1.examples == [[1, 2]]  # M3、Q5 被前缀过滤
    assert k2.key == 2 and not k2.generated and k2.answer_md == ""


def test_type_review_book_extra_uses_mode1_summary_and_renders_markdown(tmp_path):
    library, course = _twelve_kp_course(tmp_path)
    [chapter] = plan_review(library, course)
    stored_chapter = StoredChapter(
        overview_md="本章导语",
        entries=[StoredEntry(key=key, kp_name=f"知识点{key}", summary_md=f"模式一要点{key}", sources=[],
                             signals=[], examples=[], generated=True)
                 for key in range(1, 13)],
    )
    # 用真实的材料指纹保存，章节才是 ready（否则按 A2 旧正文在 stale 下不会复用）
    CourseMemory(library).save_review(course.id, chapter.input.chapter, chapter.fingerprint,
                                      stored_chapter.model_dump_json(), make_profile())
    book = type_review_book(library, course)
    [group] = book.groups
    assert [entry.key for entry in group.entries] == list(range(1, 11))
    assert [entry.key for entry in group.extra_entries] == [11, 12]
    assert all(not entry.generated for entry in group.extra_entries)
    assert group.extra_entries[0].answer_md == "模式一要点11"

    markdown = render_type_review_markdown(course, book)
    assert markdown.startswith("# 药理学 · 总复习（按题型）")
    assert "## 简答题" in markdown and "#### 其余候选知识点" in markdown
    # v0.7 起 extra 只列名称（不再整段贴模式一要点），分组标题与知识点（###）不同级
    assert "- 知识点11 ★" in markdown and "模式一要点11" not in markdown
    assert "�" not in markdown


def test_generic_course_skips_empty_types_after_classification(tmp_path):
    library, course = _single_kp_course(tmp_path)
    plan = build_assignment_plan(library, course, CourseMaterial(library, course))
    assert [kp.key for kp in plan.unclassified] == [1]

    provider = RoutingProvider({
        "KPTypeClassification": [json.dumps({"assignments": [
            {"kp": "K1", "question_types": ["简答题"]}]}, ensure_ascii=False)],
        "TypeReviewGroup": [_type_group_response([1])],
    }, make_profile())
    notes = generate_type_review(ReviewContext(library, provider), course)
    assert [call["schema"].__name__ for call in provider.calls].count("TypeReviewGroup") == 1
    type_asks = [call["parts"][1].text for call in provider.calls if call["schema"].__name__ == "TypeReviewGroup"]
    assert all("计算题" not in ask for ask in type_asks)
    assert notes == ["简答题：1 个知识点"]

    book = type_review_book(library, course)
    assert book.generic and book.classified == 1
    assert [group.question_type for group in book.groups] == ["简答题"]


def test_stale_type_map_still_displays_generated_groups_and_marks_stale(tmp_path):
    """[高-1] 归类指纹变化后，只读展示与导出仍沿用旧归类显示已生成题型，状态标为待更新且保留待归类计数。"""
    library, course = _single_kp_course(tmp_path)
    provider = RoutingProvider({
        "KPTypeClassification": [json.dumps({"assignments": [
            {"kp": "K1", "question_types": ["简答题"]}]}, ensure_ascii=False)],
        "TypeReviewGroup": [_type_group_response([1], "旧思路")],
    }, make_profile())
    generate_type_review(ReviewContext(library, provider), course)

    # 模拟归类指纹失效（例如新增讲次或方案变更）
    memory = CourseMemory(library)
    stored_map = memory.type_map(course.id)
    assert stored_map is not None
    memory.save_type_map(course.id, "stale-fp", stored_map.result_json, make_profile())

    # 严格读取仍返回 None；只读 allow_stale 恢复旧映射
    plan = build_assignment_plan(library, course, CourseMaterial(library, course))
    assert cached_assignments(memory.type_map(course.id), plan.classify_fp, plan.targets) is None
    assert cached_assignments(memory.type_map(course.id), plan.classify_fp, plan.targets, allow_stale=True) == {
        1: ["简答题"]
    }

    book = type_review_book(library, course)
    assert book.unclassified_pending == 1 and book.classified == 1
    assert len(book.groups) == 1
    group = book.groups[0]
    assert group.question_type == "简答题" and group.state == "stale"
    assert len(group.entries) == 1 and group.entries[0].answer_md == "要点1"
    markdown = render_type_review_markdown(course, book)
    # v0.7 起导出不写「待重新生成」这类过程提示，正文照常输出
    assert "要点1" in markdown
    assert "待重新生成" not in markdown and "还没有生成复习内容" not in markdown


def test_mode2_filters_cross_kp_example_pollution_on_write_and_read(tmp_path):
    """[高-2] 跨知识点引用同批其他知识点的例题 E{n}，写入与展示两端都不得串挂。"""
    library = Library(tmp_path / "lecture.db")
    course = library.add_course("药理学", CourseSettings(subject="药理学"))
    memory = CourseMemory(library)
    lecture = library.add_lecture(course, 1, [tmp_path / "1.wav"])
    library.save_notes(lecture.id, LectureNotes(
        title="t", outline=["o"], homework=[], signals=[],
        examples=[WorkedExample(title="阿司匹林剂量计算", problem_md="题干", solution_md="解答",
                                slide_pages=[], segment_ids=[1])],
        knowledge_points=[
            {"name": "阿司匹林", "summary_md": "要点1", "slide_pages": [], "segment_ids": [1],
             "minutes": 5, "question_types": ["简答题"]},
            {"name": "布洛芬", "summary_md": "要点2", "slide_pages": [], "segment_ids": [2],
             "minutes": 5, "question_types": ["简答题"]},
        ],
    ), "fake", "fake-model")
    memory.apply(course, lecture.id, ResolvedIntegration(
        kps=[
            ResolvedKP(note_index=1, key=1, is_new=True, name="阿司匹林", chapter="第一章", aliases=[], role="first",
                       minutes=5),
            ResolvedKP(note_index=2, key=2, is_new=True, name="布洛芬", chapter="第二章", aliases=[], role="first",
                       minutes=5),
        ],
        signal_keys=[], references=[],
    ))

    # 模型错误地把 K1 的例题 E1 同时引给了 K2
    bad_response = json.dumps({
        "strategy_md": "思路",
        "entries": [
            {"kp": "K1", "answer_md": "答案1", "emphasis": [], "examples": ["E1"]},
            {"kp": "K2", "answer_md": "答案2", "emphasis": [], "examples": ["E1"]},
        ],
    }, ensure_ascii=False)
    judge_by_notes(library, course)
    provider = RoutingProvider({"TypeReviewGroup": [bad_response]}, make_profile())
    generate_type_review(ReviewContext(library, provider), course)

    stored = StoredTypeGroup.model_validate_json(memory.type_reviews(course.id)["简答题"].result_json)
    by_key = {entry.key: entry for entry in stored.entries}
    assert by_key[1].examples == [[lecture.id, 1]]
    assert by_key[2].examples == []

    # 即便库里已有旧版写入的污染例题，只读展示也要过滤掉
    polluted = StoredTypeGroup(strategy_md="思路", entries=[
        StoredTypeEntry(key=1, answer_md="答案1", signals=[], examples=[[lecture.id, 1]], generated=True),
        StoredTypeEntry(key=2, answer_md="答案2", signals=[], examples=[[lecture.id, 1]], generated=True),
    ])
    record = memory.type_reviews(course.id)["简答题"]
    memory.save_type_review(course.id, "简答题", "short", record.fingerprint, polluted.model_dump_json(), make_profile())
    book = type_review_book(library, course)
    entries = {entry.key: entry for entry in book.groups[0].entries}
    assert len(entries[1].examples) == 1 and entries[2].examples == []


def test_rules_matching_by_normalized_type_and_dedup_targets():
    """[7b] 答题要求按归一化题型匹配，且同名题型自动去重。"""
    plan = ExamPlan(
        question_types=[
            PlanQuestionType(name="A1 型选择题", key="choice"),
            PlanQuestionType(name="A1 型选择题", key="choice"),
        ],
        answer_rules=[
            PlanRule(question_type="", text="字迹工整"),
            PlanRule(question_type="选择题", text="排除绝对化干扰项"),
            PlanRule(question_type="简答题", text="分点作答"),
        ],
    )
    targets, generic = resolve_target_types(plan)
    assert not generic and [t.name for t in targets] == ["A1 型选择题"]
    assert targets[0].rules == ("字迹工整", "排除绝对化干扰项")


def test_generate_type_review_replaces_old_type_map_and_handles_empty_course(tmp_path):
    """旧版归类缓存在更新时换成新的综合判断，并说清楚为什么重算；没有知识点时不误报「已是最新」。"""
    library, course = _two_type_course(tmp_path)
    memory = CourseMemory(library)
    memory.save_type_map(course.id, "old-fp",
                         StoredTypeAssignments(assignments={1: ["选择题"]}).model_dump_json(), make_profile())
    provider = RoutingProvider({"KPTypeClassification": [json.dumps({"assignments": []})],
                                "TypeReviewGroup": [_type_group_response([1]), _type_group_response([2])]},
                               make_profile())
    told: list[str] = []
    generate_type_review(ReviewContext(library, provider, report=told.append), course)
    replaced = StoredTypeAssignments.model_validate_json(memory.type_map(course.id).result_json)
    assert replaced.version == 2 and replaced.assignments == {1: ["名词解释"], 2: ["简答题"]}
    assert any("旧办法" in msg and "重新判断" in msg for msg in told)

    empty_course = library.add_course("空课", CourseSettings(subject="空课"))
    messages: list[str] = []
    notes = generate_type_review(ReviewContext(library, RoutingProvider({}, make_profile()), report=messages.append),
                                 empty_course)
    assert notes == [] and any("没有可以按题型整理的知识点" in msg for msg in messages)


def test_classified_excludes_empty_entries_and_include_batches_flag(tmp_path):
    """[7d] 归类为空列表的知识点不计入 classified；include_batches=False 跳过子批组装。"""
    library, course = _many_kp_course(tmp_path, 25)
    planned_full = plan_type_review(library, course)
    planned_read = plan_type_review(library, course, include_batches=False)
    group_full = next(p for p in planned_full if p.input.target.name == "简答题")
    group_read = next(p for p in planned_read if p.input.target.name == "简答题")
    assert len(group_full.input.batches) == 2 and group_read.input.batches == []
    assert group_read.fingerprint == group_full.fingerprint

    # 归类结果含空列表时只统计非空项
    sub = tmp_path / "c2"
    sub.mkdir()
    lib2, course2 = _course_with_points(sub, [[(1, "概念A", []), (2, "概念B", [])]])
    plan2 = build_assignment_plan(lib2, course2, CourseMaterial(lib2, course2))
    CourseMemory(lib2).save_type_map(
        course2.id, plan2.classify_fp,
        StoredTypeAssignments(assignments={1: ["名词解释"], 2: []}).model_dump_json(), make_profile(),
    )
    book = type_review_book(lib2, course2)
    assert book.classified == 1 and book.unclassified_pending == 0


def test_usable_question_types_trims_and_accepts_custom_other_type():
    """[7e] 去掉空白与「其他」，并允许方案里非「其他」的自定义题型。"""
    custom_plan = ExamPlan(question_types=[PlanQuestionType(name="实验设计题", key="other")])
    assert usable_question_types([" 实验设计题 ", "其他", ""], custom_plan) == ["实验设计题"]
    dirty_plan = ExamPlan(question_types=[PlanQuestionType(name="其他", key="other")])
    assert usable_question_types([" 简答题 ", " 其他 "], dirty_plan) == ["简答题"]


def test_cli_review_types_skips_export_when_already_latest(tmp_path, monkeypatch):
    """[7f] 已是最新且未重映射资料时，CLI 不执行耗时的全课导出。"""
    from lecture_analyzer import cli
    from lecture_analyzer.pipeline import materials

    library, course = _two_type_course(tmp_path)
    exported: list[str] = []
    monkeypatch.setattr(materials, "ensure_mapped", lambda *a, **kw: False)
    monkeypatch.setattr(review_types, "generate_type_review", lambda *a, **kw: [])
    monkeypatch.setattr(cli, "_export_course", lambda *a, **kw: exported.append("called"))
    monkeypatch.setattr("lecture_analyzer.pipeline.review.review_context", lambda *a, **kw: object())

    assert cli._review_types(object(), library, course, False, None) == "latest"
    assert exported == []


def test_only_type_and_classify_only_and_type_estimates(tmp_path, m1_env):
    """only_type 只生成指定题型且不删其他题型；classify_only 只写 review_type_map；预估覆盖归类前后。"""
    # 1) classify_only=True：只调用归类模型写 review_type_map，不写也不删 review_by_type
    sub_cls = tmp_path / "cls"
    sub_cls.mkdir()
    lib_cls, course_cls = _single_kp_course(sub_cls)
    mem_cls = CourseMemory(lib_cls)
    mem_cls.save_type_review(course_cls.id, "历史题型", "other", "fp-keep",
                             StoredTypeGroup(strategy_md="保留", entries=[]).model_dump_json(), make_profile())

    step_name = m1_env.cfg.steps["review"]
    priced_profile = m1_env.cfg.models[step_name].model_copy(
        update={"price_in": 4.0, "price_out": 20.0, "tokens_per_char": 1.2}
    )
    priced_cfg = m1_env.cfg.model_copy(update={"models": {**m1_env.cfg.models, step_name: priced_profile}})

    mat_cls = CourseMaterial(lib_cls, course_cls)
    assign_cls = build_assignment_plan(lib_cls, course_cls, mat_cls)
    planned_before = plan_type_review(lib_cls, course_cls, material=mat_cls, include_batches=False)
    est_before = estimate_type_review(priced_cfg, course_cls, planned_before, assign_cls, mat_cls)
    assert est_before.uncertain_after_classify and est_before.calls == 1 and est_before.classify_calls == 1
    cls_est = estimate_classify(priced_cfg, course_cls, assign_cls, mat_cls)
    assert cls_est.calls == 1 and cls_est.cost_usd is not None and cls_est.cost_usd > 0

    cls_resp = json.dumps({"assignments": [{"kp": "K1", "question_types": ["名词解释", "简答题"]}]}, ensure_ascii=False)
    cls_provider = RoutingProvider({"KPTypeClassification": [cls_resp]}, make_profile())
    cls_msgs: list[str] = []
    assert generate_type_review(
        ReviewContext(lib_cls, cls_provider, report=cls_msgs.append), course_cls, classify_only=True
    ) == []
    assert len(cls_provider.calls) == 1
    assert mem_cls.type_map(course_cls.id) is not None
    assert set(mem_cls.type_reviews(course_cls.id)) == {"历史题型"}
    assert any("仅自动归类" in m for m in cls_msgs)

    # 归类缓存建立后：全量预估不再 uncertain，2 种题型各 1 次调用；单题型仅 1 次调用
    planned_after = plan_type_review(lib_cls, course_cls, material=mat_cls, include_batches=False)
    est_after = estimate_type_review(priced_cfg, course_cls, planned_after, assign_cls, mat_cls)
    assert not est_after.uncertain_after_classify and est_after.calls == 2 and est_after.classify_calls == 0
    est_single = estimate_type_review(priced_cfg, course_cls, planned_after, assign_cls, mat_cls, only_type="名词解释")
    assert est_single.calls == 1 and est_single.classify_calls == 0

    # 2) only_type="名词解释"：只调用该题型模型，且不删除其他已存题型（含无候选的历史题型）
    lib_two, course_two = _two_type_course(tmp_path)
    judge_by_notes(lib_two, course_two)
    mem_two = CourseMemory(lib_two)
    mem_two.save_type_review(course_two.id, "简答题", "short", "fp-short",
                             StoredTypeGroup(strategy_md="简答原内容", entries=[]).model_dump_json(), make_profile())
    mem_two.save_type_review(course_two.id, "已废弃题型", "other", "fp-legacy",
                             StoredTypeGroup(strategy_md="不该被删", entries=[]).model_dump_json(), make_profile())

    only_provider = RoutingProvider({"TypeReviewGroup": [_type_group_response([1], "名解专属思路")]}, make_profile())
    only_msgs: list[str] = []
    notes = generate_type_review(
        ReviewContext(lib_two, only_provider, report=only_msgs.append), course_two, only_type="名词解释"
    )
    assert len(only_provider.calls) == 1 and len(notes) == 1
    assert any("本次只处理题型「名词解释」" in m for m in only_msgs)
    stored_two = mem_two.type_reviews(course_two.id)
    assert set(stored_two) == {"名词解释", "简答题", "已废弃题型"}
    assert stored_two["简答题"].fingerprint == "fp-short"
    assert stored_two["已废弃题型"].fingerprint == "fp-legacy"

    # 不存在的题型名抛出友好 LibraryError，且不触发模型调用
    bad_provider = RoutingProvider({}, make_profile())
    with pytest.raises(LibraryError, match="没有题型「病例分析题」"):
        generate_type_review(ReviewContext(lib_two, bad_provider), course_two, only_type="病例分析题")
    assert bad_provider.calls == []


def test_stale_type_map_estimate_stays_uncertain_and_cached_map_omits_classifying_report(tmp_path, m1_env):
    """[高-1][6a] 归类指纹过期但旧归类恢复了已生成题型时，顶部预估仍标 uncertain_after_classify；缓存命中时不误报「正在归类」。"""
    library, course = _single_kp_course(tmp_path)
    step_name = m1_env.cfg.steps["review"]
    priced_cfg = m1_env.cfg.model_copy(update={
        "models": {**m1_env.cfg.models,
                   step_name: m1_env.cfg.models[step_name].model_copy(
                       update={"price_in": 4.0, "price_out": 20.0, "tokens_per_char": 1.2})}
    })
    provider = RoutingProvider({
        "KPTypeClassification": [json.dumps({"assignments": [
            {"kp": "K1", "question_types": ["简答题"]}]}, ensure_ascii=False)],
        "TypeReviewGroup": [_type_group_response([1])],
    }, make_profile())
    generate_type_review(ReviewContext(library, provider), course)

    # 缓存已命中时再次运行（单题型或全量）：不应误报「正在归类…」
    msgs: list[str] = []
    generate_type_review(
        ReviewContext(library, RoutingProvider({}, make_profile()), report=msgs.append), course, only_type="简答题",
    )
    assert not any("正在归类" in msg for msg in msgs)

    # 模拟归类指纹失效：display_assignments 恢复旧归类使简答题 fingerprint 仍与旧记录一致（needed=False）
    memory = CourseMemory(library)
    stored_map = memory.type_map(course.id)
    assert stored_map is not None
    memory.save_type_map(course.id, "stale-fp", stored_map.result_json, make_profile())

    material = CourseMaterial(library, course)
    assign_plan = build_assignment_plan(library, course, material)
    shown = review_types.display_assignments(memory, course, assign_plan)
    planned = plan_type_review(library, course, assignments=shown.assignments, material=material, include_batches=False)
    est = estimate_type_review(priced_cfg, course, planned, assign_plan, material, include_ready=False)
    assert est.uncertain_after_classify is True and est.classify_calls == 1 and est.calls == 1
    # 判断题型之前不知道要写几步：说清先判断再分几步写，钱只算判断题型那一步
    told = est.describe()
    assert "先通读全课判断题型，再分几步写答案" in told and "只判断题型大约花 $" in told


def test_mode2_multi_batch_failure_logs_prior_usage_and_concurrent_stop(tmp_path):
    """[高-2] 模式二多批题型中途报错时，已完成批次用量记入账单且不写入半份题型；并发下 stop 不跨线程碰书库。"""
    from lecture_analyzer.llm import LLMError, LLMResult, Usage
    from lecture_analyzer.parallel import ParallelStopped

    library, course = _many_kp_course(tmp_path, 25)
    course = _confirm_many_short(library, course)
    profile = make_profile()

    class _FailSecondTypeBatch:
        def __init__(self) -> None:
            self.profile = profile
            self.calls = 0

        def generate_structured(self, parts, schema, *, system="", effort=None):
            self.calls += 1
            if self.calls == 1:
                return LLMResult(output=TypeReviewGroup.model_validate_json(_type_group_response(range(1, 14))),
                                 usage=Usage(input_tokens=1200, output_tokens=500), model="fake-model")
            raise LLMError("第 2 批限流", usage=Usage(input_tokens=300, output_tokens=0))

    provider = _FailSecondTypeBatch()
    with pytest.raises(LLMError, match="第 2 批限流"):
        generate_type_review(ReviewContext(library, provider, workers=2), course)
    assert provider.calls == 2
    assert CourseMemory(library).type_reviews(course.id) == {}
    summary = library.cost_summary(course)
    assert len(summary) == 1 and summary[0]["calls"] == 2
    assert summary[0]["input_tokens"] == 1500 and summary[0]["output_tokens"] == 500

    # 串行单题型批间 stop=True：第 1 批用量仍被记账
    stop_flag = {"hit": False}

    class _StopAfterFirstTypeBatch:
        def __init__(self) -> None:
            self.profile = profile
            self.calls = 0

        def generate_structured(self, parts, schema, *, system="", effort=None):
            self.calls += 1
            stop_flag["hit"] = True
            return LLMResult(output=TypeReviewGroup.model_validate_json(_type_group_response(range(1, 14))),
                             usage=Usage(input_tokens=900, output_tokens=350), model="fake-model")

    sub = tmp_path / "stop_m2"
    sub.mkdir()
    lib2, course2 = _many_kp_course(sub, 25)
    course2 = _confirm_many_short(lib2, course2)
    stop_provider = _StopAfterFirstTypeBatch()
    with pytest.raises(ParallelStopped):
        generate_type_review(
            ReviewContext(lib2, stop_provider, stop=lambda: stop_flag["hit"]), course2,
        )
    assert stop_provider.calls == 1
    assert CourseMemory(lib2).type_reviews(course2.id) == {}
    summary2 = lib2.cost_summary(course2)
    assert len(summary2) == 1 and summary2[0]["input_tokens"] == 900 and summary2[0]["output_tokens"] == 350


def test_type_review_book_with_plan_reuses_plan_and_matches_estimates(tmp_path, m1_env):
    """type_review_book_with_plan 返回的展示书、材料、规划与预估和独立调用保持一致，且大题型不造子批。"""
    library, course = _many_kp_course(tmp_path, 25)
    course = _confirm_many_short(library, course)
    book, material, assign_plan, planned = type_review_book_with_plan(library, course)
    assert book == type_review_book(library, course)
    assert len(material.tree) == 25 and not assign_plan.unclassified

    short_fast = next(p for p in planned if p.input.target.name == "简答题")
    full_planned = plan_type_review(library, course)
    short_full = next(p for p in full_planned if p.input.target.name == "简答题")
    assert short_fast.input.batches == [] and len(short_full.input.batches) == 2
    assert short_fast.fingerprint == short_full.fingerprint and short_fast.needed == short_full.needed

    step_name = m1_env.cfg.steps["review"]
    priced_cfg = m1_env.cfg.model_copy(update={
        "models": {**m1_env.cfg.models,
                   step_name: m1_env.cfg.models[step_name].model_copy(
                       update={"price_in": 4.0, "price_out": 20.0, "tokens_per_char": 1.2})}
    })
    est_fast = estimate_type_review(priced_cfg, course, planned, assign_plan, material)
    est_full = estimate_type_review(priced_cfg, course, full_planned, assign_plan, material)
    assert est_fast == est_full and est_fast.calls == 2


def test_type_system_prompt_includes_priority_length_and_material_coverage(tmp_path):
    """按题型系统提示词：紧扣本题型把得分点写全写透、覆盖 [M编号] 课程资料题目、strategy_md 置空。"""
    library = Library(tmp_path / DB)
    course = library.add_course("药理学", CourseSettings(subject="药理学"))
    target = TargetType("名词解释", "term", None, ("定义简洁准确",))
    prompt = build_type_system_prompt(course, target)
    assert "{{" not in prompt
    assert "紧扣本题型作答需要整理知识内容" in prompt
    assert "★★★/★★ 按得分点写全写透" in prompt and "★ 写 1–3 句最关键的结论" in prompt
    assert "[M编号]" in prompt and "覆盖这些题目考查的设问角度和关键得分点" in prompt
    assert "不要写 K、L、Q、E、M 编号" in prompt
    assert "strategy_md：固定输出空字符串" in prompt
    # 方案没有单列考试范围时也要给出明确的占位说明，不能把占位符原样发给模型
    assert "（方案没有单列考试范围）" in prompt

    # 论述题小结去套话：新指引只出现在论述题的提示词里，其他题型不带
    essay_prompt = build_type_system_prompt(course, TargetType("论述题", "essay", None, ()))
    assert "不重复上文、不写考试套话" in essay_prompt and "无素材的维度不硬凑" in essay_prompt
    for key in ("term", "choice", "fill", "judge", "short", "calculation", "case", "other"):
        other = build_type_system_prompt(course, TargetType(f"题型-{key}", key, None, ()))
        assert "不写考试套话" not in other and "无素材的维度不硬凑" not in other


def test_type_format_guides_written_through_and_23_balanced_batches(tmp_path, m1_env):
    """v0.8 的题型格式指引不再压条数与字数（逐字锁定）：把得分点写全写透、区分相近概念时不单列
    易错条目；每种都禁止写成 Markdown 标题；23 条均衡切 12+11 且指纹/预估不变。"""
    import math
    from lecture_analyzer.llm import Usage
    from lecture_analyzer.pipeline.review import CLASSIFY_OUTPUT_RATIO, round_estimate_cost

    term_guide = TYPE_FORMAT_GUIDES["term"]
    assert "只从输入中提取真正适合考名词解释的核心术语" in term_guide
    assert "一律舍弃" in term_guide
    assert "**术语名**：1–2 句标准定义" in term_guide
    assert "不要自创「标准定义（可直接默写）」「要点补充」等小标题" in term_guide

    expected_other_guides = {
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
    assert set(TYPE_FORMAT_GUIDES) == {"term", *expected_other_guides}
    # 全部题型（含 term）都要明确禁止写成 Markdown 标题
    assert all("不要写成 Markdown 标题" in guide for guide in TYPE_FORMAT_GUIDES.values())
    # 不再有按条数/字数压缩的骨架：选择题不再固定「2–3 条 + 1 条易混」，计算题不再固定 3 步
    assert "写 2–3 条" not in TYPE_FORMAT_GUIDES["choice"] and "篇幅示意" not in TYPE_FORMAT_GUIDES["choice"]
    assert "3–5 条" not in TYPE_FORMAT_GUIDES["fill"] and "3–5 条得分点" not in TYPE_FORMAT_GUIDES["short"]
    assert "≤45 字" not in TYPE_FORMAT_GUIDES["short"] and "250 字" not in TYPE_FORMAT_GUIDES["short"]

    sub_prompt = tmp_path / "prompt_check"
    sub_prompt.mkdir()
    lib_p = Library(sub_prompt / DB)
    course_p = lib_p.add_course("药理学", CourseSettings(subject="药理学"))
    for key, text in expected_other_guides.items():
        assert TYPE_FORMAT_GUIDES[key] == text
        rendered = build_type_system_prompt(course_p, TargetType(f"题型-{key}", key, None, ()))
        assert text in rendered

    # 23 个知识点均衡切批 12+11，指纹与 include_batches=False 一致，预估批数也为 2
    sub_23 = tmp_path / "b23"
    sub_23.mkdir()
    lib_23, course_23 = _many_kp_course(sub_23, 23)
    course_23 = _confirm_many_short(lib_23, course_23)
    full_23 = next(p for p in plan_type_review(lib_23, course_23, include_batches=True)
                   if p.input.target.name == "简答题")
    read_23 = next(p for p in plan_type_review(lib_23, course_23, include_batches=False)
                   if p.input.target.name == "简答题")
    assert [len(b.primary) for b in full_23.input.batches] == [12, 11]
    assert read_23.input.batches == [] and full_23.fingerprint == read_23.fingerprint

    step_name = m1_env.cfg.steps["review"]
    profile = m1_env.cfg.models[step_name].model_copy(
        update={"price_in": 4.0, "price_out": 20.0, "tokens_per_char": 1.2}
    )
    priced_cfg = m1_env.cfg.model_copy(update={"models": {**m1_env.cfg.models, step_name: profile}})
    mat_23 = CourseMaterial(lib_23, course_23)
    assign_23 = build_assignment_plan(lib_23, course_23, mat_23)
    est_full = estimate_type_review(priced_cfg, course_23, [full_23], assign_23, mat_23)
    est_read = estimate_type_review(priced_cfg, course_23, [read_23], assign_23, mat_23)
    assert est_full == est_read and est_full.calls == 2

    # 仅归类预估采用校准后的 CLASSIFY_OUTPUT_RATIO
    sub_cls = tmp_path / "cls_ratio"
    sub_cls.mkdir()
    lib_cls, course_cls = _single_kp_course(sub_cls)
    mat_cls = CourseMaterial(lib_cls, course_cls)
    assign_cls = build_assignment_plan(lib_cls, course_cls, mat_cls)
    cls_est = estimate_classify(priced_cfg, course_cls, assign_cls, mat_cls)
    in_tok = math.ceil(cls_est.input_chars * profile.tokens_per_char)
    out_tok = math.ceil(in_tok * CLASSIFY_OUTPUT_RATIO)
    assert cls_est.cost_usd == round_estimate_cost(profile.estimate_cost(Usage(in_tok, out_tok)), 1)


def test_generate_type_review_switches_to_backup_profile_mid_batches(tmp_path):
    """按题型生成时某一批被拒答：备用模型续完这一批，讲义完整落库，两批各按实际接手的档案记账。"""
    from lecture_analyzer.llm import FallbackProvider, RefusalError, Usage

    library, course = _many_kp_course(tmp_path, 25)
    course = _confirm_many_short(library, course)
    refusal = RefusalError("「claude」的模型以安全原因拒答（category=bio）", Usage(100, 0), "bio")
    primary = RoutingProvider({"TypeReviewGroup": [_type_group_response(range(1, 14), "第1批思路"), refusal]},
                              make_profile(name="claude", model="claude-x"))
    backup = RoutingProvider({"TypeReviewGroup": [_type_group_response(range(14, 26), "")]},
                             make_profile(name="gpt", model="gpt-x"))
    notes = generate_type_review(ReviewContext(library, FallbackProvider(primary, backup)), course)
    assert notes == ["简答题：25 个知识点"]
    assert len(primary.calls) == 2 and len(backup.calls) == 1  # 只有被拒答的第 2 批换了模型

    memory = CourseMemory(library)
    stored = StoredTypeGroup.model_validate_json(memory.type_reviews(course.id)["简答题"].result_json)
    assert stored.strategy_md == "第1批思路"
    assert [entry.key for entry in stored.entries] == list(range(1, 26))
    assert all(entry.generated for entry in stored.entries)
    # 合并落库沿用现有口径：记第 1 批（正常完成的那批）的档案
    row = library.conn.execute("SELECT model_profile, model FROM review_by_type WHERE course_id = ?",
                               (course.id,)).fetchone()
    assert (row["model_profile"], row["model"]) == ("claude", "claude-x")

    # 两批分别记在实际接手的档案上；第 2 批含被拒答那次已消耗的 100 输入
    review_cost = {row["model"]: row for row in library.cost_summary(course) if row["step"] == "review"}
    assert (review_cost["claude-x"]["calls"], review_cost["claude-x"]["input_tokens"]) == (1, 10)
    assert (review_cost["gpt-x"]["calls"], review_cost["gpt-x"]["input_tokens"]) == (1, 110)


def test_classify_cache_written_by_old_instructions_wrapper_still_hits(tmp_path):
    """H-13：有补充要求的课程，旧版（旧包装语）写入的归类缓存仍认得出来，重新判断之前照常显示，已有题型不变成 stale。"""
    import hashlib

    from lecture_analyzer.pipeline.extract import instructions_block, instructions_fingerprint_block
    from lecture_analyzer.prompts import load_prompt

    library, course = _course_with_points(tmp_path, [[
        (1, "阿司匹林", ["简答题"]),
        (2, "布洛芬", []),
        (3, "对乙酰氨基酚", []),
    ]])
    course = library.update_course(course.id, instructions="老师常考名词解释")
    material = CourseMaterial(library, course)
    plan = build_assignment_plan(library, course, material)
    assert plan.note_map == {1: ["简答题"]}
    assert [kp.key for kp in plan.unclassified] == [2, 3]
    assert instructions_block(course.instructions) != instructions_fingerprint_block(course.instructions)

    # 旧版本归类指纹：同一模板，但 instructions 用旧包装语（当时 instructions_block 的原文）
    old_system = load_prompt(
        "review_classify_v1",
        subject=course.settings.subject,
        teaching=course.settings.teaching_description,
        instructions=instructions_fingerprint_block(course.instructions),
        target_types="、".join(target.name for target in plan.targets),
    )
    old_items = [review_types._classify_item(material, kp) for kp in plan.unclassified]
    old_fp = hashlib.sha256(
        (old_system + "\n".join(item.full for item in old_items)).encode("utf-8")
    ).hexdigest()[:16]
    assert plan.classify_fp == old_fp  # 新代码算出的归类指纹与旧版一致

    # 实际判断使用新措辞
    assert instructions_block(course.instructions) in review_types.judgement_system_prompt(course, plan.targets)
    assert instructions_fingerprint_block(course.instructions) in review_types.build_classify_system_prompt(
        course, plan.targets, for_fingerprint=True
    )

    memory = CourseMemory(library)
    assignments = {2: ["填空题"], 3: ["名词解释", "简答题"]}
    memory.save_type_map(
        course.id, old_fp, StoredTypeAssignments(assignments=assignments).model_dump_json(), make_profile()
    )
    merged = review_types.display_assignments(memory, course, plan).assignments  # 只读展示：不调模型
    assert merged == {1: ["简答题"], **assignments}

    # 已有题型记录的材料指纹匹配：归类缓存命中后不应被 860 行强制标成 stale
    planned = plan_type_review(library, course, assignments=merged, material=material, include_batches=False)
    chosen = next(p for p in planned if p.input.target.name == "简答题" and p.input.primary)
    memory.save_type_review(
        course.id, chosen.input.target.name, chosen.input.target.key, chosen.fingerprint,
        StoredTypeGroup(strategy_md="旧思路", entries=[]).model_dump_json(), make_profile(),
    )
    book, _, book_plan, _ = type_review_book_with_plan(library, course)
    assert book_plan.classify_fp == old_fp and book.unclassified_pending == 0 and book.needs_judgement
    group = next(g for g in book.groups if g.question_type == "简答题")
    assert group.state in ("ready", "upgradable")


def _make_type_map_stale(memory: CourseMemory, course) -> None:
    """把归类缓存指纹改成过期值，让已生成题型在只读展示里标成 stale（不调用模型）。"""
    stored_map = memory.type_map(course.id)
    assert stored_map is not None
    memory.save_type_map(course.id, "stale-fp", stored_map.result_json, make_profile())


def test_stale_type_entry_falls_back_when_kp_name_mismatches_or_missing(tmp_path):
    """阶段 A：课程记忆重建后 K 编号复用，stale 时旧条目 kp_name 不匹配或无 kp_name 一律不复用旧正文。"""
    library, course = _single_kp_course(tmp_path)
    provider = RoutingProvider({
        "KPTypeClassification": [json.dumps({"assignments": [
            {"kp": "K1", "question_types": ["简答题"]}]}, ensure_ascii=False)],
        "TypeReviewGroup": [_type_group_response([1], "旧思路")],
    }, make_profile())
    generate_type_review(ReviewContext(library, provider), course)
    memory = CourseMemory(library)
    record = memory.type_reviews(course.id)["简答题"]

    # kp_name 不匹配（模拟 K1 换成了别的知识点）：回退到笔记原文，标记为预览
    data = StoredTypeGroup.model_validate_json(record.result_json)
    data.entries[0].kp_name = "头霉素"
    memory.save_type_review(course.id, "简答题", "short", record.fingerprint, data.model_dump_json(), make_profile())
    _make_type_map_stale(memory, course)
    book = type_review_book(library, course)
    [group] = book.groups
    assert group.state == "stale"
    assert group.entries[0].answer_md == "阿司匹林的要点" and not group.entries[0].generated

    # kp_name 为空（旧版本记录）：同样不复用
    data.entries[0].kp_name = ""
    memory.save_type_review(course.id, "简答题", "short", record.fingerprint, data.model_dump_json(), make_profile())
    book = type_review_book(library, course)
    assert book.groups[0].entries[0].answer_md == "阿司匹林的要点" and not book.groups[0].entries[0].generated

    # 同名（当前知识点）：stale 下仍复用旧正文
    data.entries[0].kp_name = "阿司匹林"
    memory.save_type_review(course.id, "简答题", "short", record.fingerprint, data.model_dump_json(), make_profile())
    book = type_review_book(library, course)
    assert book.groups[0].entries[0].answer_md == "要点1" and book.groups[0].entries[0].generated


def test_resolve_type_group_filters_cross_kp_quote_pollution():
    """阶段 A：模型给某 K 填了不属于它的 Q 编号时过滤掉（与 E 例题归属校验同口径）。"""
    appearance = (KPAppearance(lecture_id=1, seq=1, note_index=1, role="first", minutes=5),)
    kp1 = KnowledgePoint(key=1, name="阿司匹林", chapter="总论", aliases=(), appearances=appearance)
    kp2 = KnowledgePoint(key=2, name="布洛芬", chapter="总论", aliases=(), appearances=appearance)
    group = TypeGroupInput(
        target=TargetType("简答题", "short", None, ()), primary=[kp1, kp2], extra=[], sections=[],
        quotes={1: 11, 2: 12}, quote_owners={1: {1}, 2: {2}},
    )
    output = TypeReviewGroup.model_validate({
        "strategy_md": "",
        "entries": [{"kp": "K1", "answer_md": "答案1", "emphasis": ["Q2"], "examples": []}],
    })
    stored = resolve_type_group(output, group)
    assert stored.entries[0].signals == []  # Q2 属于 K2，被过滤


def test_export_notice_only_when_something_needs_updating(tmp_path):
    """导出开头的提醒：都写好了、或者那种题型里没有内容时不写；要写就用网页上的说法。"""
    course = Library(tmp_path / "lecture.db").add_course("药理学", CourseSettings(subject="药理学"))
    ready = TypeGroupView(question_type="简答题", type_key="short", plan_row=None, rules=(), strategy_md="",
                          entries=[], extra_entries=[], state="ready", generated_at="", model="m")
    missing = replace(ready, question_type="名词解释", type_key="term", state="missing")

    def head(groups, **changes):
        book = TypeReviewBook(**{"groups": groups, "generic": False, "classified": 0, "unclassified_pending": 0,
                                 "single_type_hint": False, "points": 9, **changes})
        return render_type_review_markdown(course, book).split("\n## ")[0]

    assert ">" not in head([ready, missing])
    assert ">" not in head([replace(ready, state="stale"), missing])  # 主项、附录都为空的旧组不算（M7/M11）
    assert "有 3 个知识点还没分到题型里" in head([ready], unclassified_pending=3)
    assert "笔记有变动，题型要重新判断一次" in head([ready], unclassified_pending=9)
    assert "还没有综合判断题型" in head([ready], unclassified_pending=9, needs_judgement=True)
    assert answers_notice(1, 0) == "1 种题型的答案写好以后笔记又更新过"
    assert answers_notice(0, 0) == ""


# ---------- 阶段 C：按题型总复习全课分配 ----------


def _chapter_course(tmp_path, points_spec):
    """建一门课、一讲多章知识点与已确认方案。points_spec: (key, name, chapter, question_types)。"""
    library = Library(tmp_path / "lecture.db")
    course = library.add_course("药理学", CourseSettings(subject="药理学"))
    memory = CourseMemory(library)
    lecture = library.add_lecture(course, 1, [tmp_path / "1.wav"])
    library.save_notes(lecture.id, LectureNotes(
        title="t", outline=["o"], examples=[], homework=[], signals=[],
        knowledge_points=[
            {"name": name, "summary_md": f"{name}的要点", "slide_pages": [], "segment_ids": [index],
             "minutes": 5, "question_types": list(types)}
            for index, (_key, name, _chapter, types) in enumerate(points_spec, start=1)
        ],
    ), "fake", "fake-model")
    memory.apply(course, lecture.id, ResolvedIntegration(
        kps=[ResolvedKP(note_index=index, key=key, is_new=True, name=name, chapter=chapter, aliases=[],
                        role="first", minutes=5)
             for index, (key, name, chapter, _types) in enumerate(points_spec, start=1)],
        signal_keys=[], references=[]))
    plan = ExamPlan(
        exam_form="闭卷",
        question_types=[
            PlanQuestionType(name="简答题", key="short", count=4, points_each=10),
            PlanQuestionType(name="选择题", key="choice", count=20, points_each=1),
        ],
        scope=[],
    )
    return library, course, memory, plan


def _confirm(library, course, plan):
    store = ExamPlanStore(library)
    store.save_draft(course, plan.computed(), "m")
    return store.confirm(library.course_by_id(course.id))[0]


def _rule_plan(*, exclusive=False, chapters=(), min_per_chapter=0):
    weights = [PlanChapterWeight(label="第一章组", chapter_range="1-1", chapters=["第一章"], percent=50),
               PlanChapterWeight(label="第二章组", chapter_range="2-2", chapters=["第二章"], percent=50)]
    return ExamPlan(
        exam_form="闭卷",
        question_types=[
            PlanQuestionType(name="简答题", key="short", count=4, points_each=10),
            PlanQuestionType(name="选择题", key="choice", count=20, points_each=1),
        ],
        chapter_weights=list(chapters or weights),
        single_type_per_kp=exclusive,
        min_per_chapter=min_per_chapter,
    )


def test_rules_active_allocation_exclusive_distribution_and_strict_cache(tmp_path):
    spec = [
        (1, "甲", "第一章", ["简答题"]),
        (2, "乙", "第一章", ["选择题"]),
        (3, "丙", "第一章", ["选择题", "简答题"]),  # 笔记题型原始先后保留（首选选择题）
        (4, "丁", "第二章", ["简答题"]),
        (5, "戊", "第二章", ["选择题"]),
        (6, "己", "第二章", []),  # 未标注、无缓存 → 待归类
    ]
    library, course, memory, _ = _chapter_course(tmp_path, spec)
    plan = _rule_plan(exclusive=True)
    course = _confirm(library, course, plan)

    # 过期缓存里给 K6 归了题型：规则生效时不得进入主项或附录
    assign_plan = build_assignment_plan(library, course, CourseMaterial(library, course))
    assert [kp.key for kp in assign_plan.unclassified] == [6]
    memory.save_type_map(course.id, "stale-fp",
                         StoredTypeAssignments(assignments={6: ["简答题"]}).model_dump_json(), make_profile())
    book, _, _, planned = type_review_book_with_plan(library, course)
    alloc_diag = book.allocation
    assert alloc_diag is not None and alloc_diag.pending_classify == (6,)
    assert book.unclassified_pending == 1 and book.classified == 0
    assert all(6 not in p.input.primary and 6 not in p.input.extra for p in planned)
    # 互斥：主项+附录每个 KP 至多一次；两组主项数分别为目标或诊断有缺口
    seen = []
    for p in planned:
        seen += [kp.key for kp in p.input.primary]
    assert len(seen) == len(set(seen))
    owners = set(seen)
    for group in alloc_diag.groups:
        assert group.actual <= group.target
    assert [g.target for g in alloc_diag.groups] == [2, 2]
    assert [g.actual for g in alloc_diag.groups] == [2, 2]
    chapter_counts = alloc_diag.chapter_counts
    assert chapter_counts == {"第一章": 2, "第二章": 2}

    # 页面/导出同一份分配：题型怎么分的只在网页上看，导出只写一句和网页一样的提醒
    context = review_page.review_view(library, course, focus=False, mode="types")
    assert context["book"].allocation == book.allocation
    markdown = render_type_review_markdown(course, book)
    assert "分布核对表" not in markdown and "主项" not in markdown and "| ---" not in markdown
    assert "无合适题型" not in markdown and "待归类" not in markdown
    assert f"> {context['notice'].title}。" in markdown
    book_json = build_course_book(library, memory, course, type_review=book)
    assert book_json["review_allocation"]["groups"][0]["target"] == 2
    assert book_json["review_allocation"]["pending_classify"] == [6]

    # 写入指纹匹配的有效归类缓存（K6 明确给空 = 无合适题型）：不再是待归类
    memory.save_type_map(course.id, assign_plan.classify_fp,
                         StoredTypeAssignments(assignments={6: []}).model_dump_json(), make_profile())
    book2 = type_review_book(library, course)
    assert book2.unclassified_pending == 0 and book2.no_suitable == 1
    assert book2.allocation.pending_classify == () and book2.allocation.no_suitable == (6,)
    # 有效缓存给 K6 题型后进入分配
    memory.save_type_map(course.id, assign_plan.classify_fp,
                         StoredTypeAssignments(assignments={6: ["简答题"]}).model_dump_json(), make_profile())
    book3, _, _, _ = type_review_book_with_plan(library, course)
    assert book3.unclassified_pending == 0 and book3.no_suitable == 0
    assert book3.allocation.pending_classify == ()


def test_exclusive_rule_chapter_review_tags_follow_allocator_owner(tmp_path):
    spec = [(1, "甲", "第一章", ["简答题", "选择题"]), (2, "乙", "第一章", ["选择题"]),
            (3, "丙", "第二章", ["简答题"])]
    library, course, _memory, _ = _chapter_course(tmp_path, spec)
    course = _confirm(library, course, _rule_plan(exclusive=True))
    from lecture_analyzer.pipeline.review_types import course_allocation
    allocation = course_allocation(library, course)
    # 预算 N=2（两组各 1）：第一章选 rank 最高的 K1，第二章选 K3；K2 在附录，但互斥唯一归属也包含附录首选
    # K1 首选简答题，但简答题配额只有 1（K3 只能用简答题），超配额代价高于偏好 → K1 归选择题
    assert allocation is not None and allocation.owner == {1: "选择题", 2: "选择题", 3: "简答题"}
    chapters = review_book(library, course)
    by_key = {entry.key: entry.question_types for chapter in chapters for entry in chapter.entries}
    for key in (1, 2, 3):
        assert by_key[key] == [allocation.owner[key]]  # 主项和附录都显示同一个唯一题型


def test_exclusive_appendix_only_group_visible_on_page_tabs_and_exports(tmp_path):
    # 11 个高星「选择题」+ 1 个低星「填空题」；互斥、预算 11 → 选择题有主项，填空题仅附录
    spec = [(key, f"选择知识点{key}", "第一章", ["选择题"]) for key in range(1, 12)]
    spec.append((12, "填空知识点12", "第一章", ["填空题"]))
    library, course, memory, _ = _chapter_course(tmp_path, spec)
    plan = ExamPlan(
        exam_form="闭卷",
        question_types=[PlanQuestionType(name="选择题", key="choice", count=10, points_each=2),
                        PlanQuestionType(name="填空题", key="fill", count=0, points_each=0)],
        single_type_per_kp=True,
    )
    # 高星让 11 个选择题全进 2 星
    lecture = library.lectures(course)[0]
    notes = library.notes(lecture.id)
    notes.knowledge_points = [kp.model_copy(update={"question_types": kp.question_types})
                              for kp in notes.knowledge_points]
    library.save_notes(lecture.id, notes, "fake", "fake-model")
    from lecture_analyzer.knowledge import HistorySignal as HS
    for key in range(1, 12):
        memory.conn.execute(
            "INSERT INTO signal (lecture_id, type, knowledge_point, strength, quote, meaning, slide_pages,"
            " segment_ids, valid, match_method) VALUES (?, 'exam_hint', ?, 3, '期末必考', '', '[]', '[1]', 1, 'exact')",
            (lecture.id, f"选择知识点{key}"))
        signal_id = memory.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        kp_row = memory.conn.execute("SELECT id FROM knowledge_point WHERE course_id=? AND key=?", (course.id, key)).fetchone()
        memory.conn.execute("INSERT INTO kp_signal (signal_id, kp_id) VALUES (?, ?)", (signal_id, kp_row["id"]))
    memory.conn.commit()
    course = _confirm(library, course, plan)
    book, _, _, planned = type_review_book_with_plan(library, course)
    by_type = {g.question_type: g for g in book.groups}
    assert len(by_type["选择题"].entries) == 11
    assert by_type["填空题"].entries == [] and [e.key for e in by_type["填空题"].extra_entries] == [12]
    # 仅主项参与生成和待更新统计；页面仍显示仅附录题型
    context = review_page.review_view(library, course, focus=False, mode="types", selected_type="填空题")
    assert [g.question_type for g in context["groups"]] == ["选择题", "填空题"]
    assert context["open_at"] == "t-2" and len(context["groups"][1].extra_entries) == 1
    # 仅主项参与生成和待更新统计：选择题（有主项）未生成计 1；仅附录的填空题不计
    assert context["missing"] == ["选择题"] and context["stale"] == [] and context["written"] == 0
    assert context["notice"].button == "判断题型并写答案"
    markdown = render_type_review_markdown(course, book)
    assert "## 填空题" in markdown and "- 填空知识点12 ★" in markdown


def test_rules_active_exports_and_book_json_include_allocation_but_no_rules_omit(tmp_path):
    # 无规则：不输出 review_allocation，Markdown 不带核对表（旧格式不变）
    library, course = _single_kp_course(tmp_path / "plain")
    book = type_review_book(library, course)
    assert book.allocation is None
    markdown = render_type_review_markdown(course, book)
    assert "分布核对表" not in markdown
    assert "review_allocation" not in build_course_book(library, CourseMemory(library), course, type_review=book)
    # 规则生效（仅互斥也可有诊断）：book.json 同级 review_allocation、Markdown 不写统计
    library2, course2, memory2, _ = _chapter_course(tmp_path / "rules", [
        (1, "甲", "第一章", ["简答题"]), (2, "乙", "第二章", ["选择题"]),
    ])
    course2 = _confirm(library2, course2, _rule_plan(exclusive=True))
    book2 = type_review_book(library2, course2)
    assert book2.allocation is not None
    assert "分布核对表" not in render_type_review_markdown(course2, book2)
    data = build_course_book(library2, memory2, course2, type_review=book2)
    assert "review_allocation" in data
    assert data["review_allocation"]["type_counts"]["简答题"] == 1


def test_rules_active_disables_legacy_fingerprint_match(tmp_path):
    """M12：规则生效时旧兼容指纹不能再把旧记录变成 upgradable，必须按当前材料指纹判 stale。"""
    from lecture_analyzer.exam_plans import legacy_review_plan_block
    library, course, memory, _ = _chapter_course(tmp_path, [(1, "甲", "第一章", ["简答题"])])
    course = _confirm(library, course, _rule_plan(exclusive=True))
    active_plan = ExamPlanStore(library).active(course)
    material = CourseMaterial(library, course)
    targets, _ = resolve_target_types(active_plan)
    [kp] = material.tree
    data = review_types._type_group_input(material, targets[0], [kp], [])
    old_fp = data.material_fingerprint(course, legacy_review_plan_block(active_plan))
    memory.save_type_review(course.id, targets[0].name, targets[0].key, old_fp,
                            StoredTypeGroup(strategy_md="", entries=[]).model_dump_json(), make_profile())
    book = type_review_book(library, course)
    group = next(g for g in book.groups if g.question_type == targets[0].name)
    assert group.state == "stale"  # 若旧兼容仍生效会是 upgradable
    planned, _ = plan_type_review_with_allocation(library, course)
    p = next(p for p in planned if p.input.target.name == targets[0].name)
    assert p.legacy_fingerprint == ""


def test_no_rules_allocation_none_and_old_selection_unchanged(tmp_path):
    library, course = _single_kp_course(tmp_path)
    book, _, _, planned = type_review_book_with_plan(library, course)
    assert book.allocation is None and book.no_suitable == 0
    plan2, allocation = plan_type_review_with_allocation(library, course)
    assert allocation is None
    assert [(p.input.target.name, [kp.key for kp in p.input.primary]) for p in plan2] == \
           [(p.input.target.name, [kp.key for kp in p.input.primary]) for p in planned]


def test_review_page_unconfirmed_edit_pauses_rules_with_same_sentence(tmp_path):
    library, course, _memory, _ = _chapter_course(tmp_path, [
        (1, "甲", "第一章", ["简答题"]), (2, "乙", "第二章", ["选择题"]),
    ])
    plan = _rule_plan(exclusive=True)
    course = _confirm(library, course, plan)
    store = ExamPlanStore(library)
    # 已确认方案后再改规则但不确认（save_edit 保持状态，产生未确认修改）
    store.save_edit(course, plan.model_copy(update={"single_type_per_kp": False}))
    book, _, _, _ = type_review_book_with_plan(library, course)
    assert book.allocation is None
    context = review_page.review_view(library, course, focus=False, mode="types")
    assert context["tips"][0] == "改过以后还没点「存好」"
    assert context["book"].allocation is None


# ---------- 修复轮 1：规则失效原因、暂停指纹、缓存合并与页面管理 ----------


def test_stale_old_entries_with_missing_key_do_not_crash_page_or_export(tmp_path):
    """02：旧 K 消失、同号换名、别名匹配、旧条目无名四种情形；页面与整课导出都不崩。"""
    import json as _json
    library, course, memory, _ = _chapter_course(tmp_path, [
        (1, "新名", "第一章", ["简答题"]), (2, "乙", "第一章", ["简答题"]), (3, "丙", "第一章", ["简答题"]),
    ])
    memory.conn.execute("UPDATE knowledge_point SET aliases = ? WHERE course_id = ? AND key = 2",
                        (_json.dumps(["别名甲"], ensure_ascii=False), course.id))
    memory.conn.commit()
    entries = [
        StoredEntry(key=47, kp_name="旧K", summary_md="消失旧K正文", sources=[], signals=[], examples=[],
                    generated=True),
        StoredEntry(key=1, kp_name="旧名", summary_md="换名旧正文", sources=[], signals=[], examples=[],
                    generated=True),
        StoredEntry(key=2, kp_name="别名甲", summary_md="别名旧正文", sources=[], signals=[], examples=[],
                    generated=True),
        StoredEntry(key=3, kp_name="", summary_md="无名旧正文", sources=[], signals=[], examples=[],
                    generated=True),
    ]
    memory.save_review(course.id, "第一章", "old-fp",
                       StoredChapter(overview_md="", entries=entries, format_version=3).model_dump_json(),
                       make_profile())
    memory.save_type_review(course.id, "简答题", "short", "old-type-fp",
                            StoredTypeGroup(strategy_md="", entries=[], format_version=3).model_dump_json(),
                            make_profile())
    book, _, _, _planned = type_review_book_with_plan(library, course)
    group = next(g for g in book.groups if g.question_type == "简答题")
    by_key = {entry.key: entry for entry in group.entries}
    assert 47 not in by_key
    assert "换名旧正文" not in by_key[1].answer_md and "新名的要点" in by_key[1].answer_md
    assert "别名旧正文" in by_key[2].answer_md  # 别名匹配可复用
    assert "无名旧正文" not in by_key[3].answer_md and "丙的要点" in by_key[3].answer_md
    page = TestClient(create_app(AppConfig(root=tmp_path, paths=PathsConfig(data_dir=tmp_path))),
                      base_url="http://127.0.0.1").get(f"/courses/{course.id}/review?mode=types").text
    assert "新名" in page and "乙" in page and "丙" in page
    export_course(library, tmp_path / "data", course)
    markdown = (tmp_path / "data" / "books" / "药理学" / "总复习-按题型.md").read_text(encoding="utf-8")
    assert "新名" in markdown and "乙" in markdown and "丙" in markdown
    data = json.loads((tmp_path / "data" / "books" / "药理学" / "book.json").read_text(encoding="utf-8"))
    assert data["review_by_type"]


def test_distribution_missing_bound_chapter_disables_rule_and_reason_reaches_page_export(tmp_path):
    from lecture_analyzer.exam_plans import PlanChapterWeight, plan_with_effective_rules
    library, course, memory, _ = _chapter_course(tmp_path, [
        (1, "甲", "第一章", ["简答题"]), (2, "乙", "第二章", ["选择题"]),
    ])
    weights = [
        PlanChapterWeight(label="组", chapter_range="", chapters=["第一章", "已删章"], percent=50),
        PlanChapterWeight(label="其余", chapter_range="rest", percent=50),
    ]
    course = _confirm(library, course, _rule_plan(chapters=weights))
    rules = course_allocation_rules(library, course)
    assert not rules.active and rules.groups == ()
    assert any("已删章" in reason and "核对章节归组" in reason for reason in rules.reasons)
    context = review_page.review_view(library, course, focus=False, mode="types")
    assert any("已删章" in tip for tip in context["tips"])
    book = type_review_book(library, course)
    assert book.allocation is None and any("已删章" in reason for reason in book.rule_reasons)
    markdown = render_type_review_markdown(course, book)
    assert "分配规则未生效" in markdown and "已删章" in markdown
    page = TestClient(create_app(AppConfig(root=tmp_path, paths=PathsConfig(data_dir=tmp_path))),
                      base_url="http://127.0.0.1").get(f"/courses/{course.id}/review?mode=types").text
    assert "考试里填的规则没用上" in page and "已删章" in page
    data = build_course_book(library, memory, course)
    assert any("已删章" in reason for reason in data["review_rule_reasons"])
    # 互斥等独立规则仍保留；分布失效原因独立传给诊断
    course = _confirm(library, course, _rule_plan(exclusive=True, chapters=weights))
    rules = course_allocation_rules(library, course)
    assert rules.active and rules.exclusive and rules.groups == ()
    book, _, _, _ = type_review_book_with_plan(library, course)
    assert book.allocation is not None and any("已删章" in reason for reason in book.rule_reasons)
    assert any("已删章" in reason for reason in book.allocation.rule_reasons)
    assert "分配规则未生效" in render_type_review_markdown(course, book)
    from lecture_analyzer.web.exam_plan_page import plan_context
    page_context = plan_context(library, course)
    assert "还没用上" in page_context["exam_plan_distribution_state"]
    assert "已删章" in page_context["exam_plan_distribution_state"]


def test_paused_rules_excluded_from_report_prompt_and_review_fingerprints(tmp_path):
    from lecture_analyzer.exam_plans import PlanChapterWeight, PlanScope, plan_block, plan_with_effective_rules
    library, course, _memory, _ = _chapter_course(tmp_path, [
        (1, "甲", "第一章", ["简答题"]), (2, "乙", "第二章", ["选择题"]),
    ])
    base = _rule_plan(exclusive=True)
    base = base.model_copy(update={"scope": [PlanScope(kind="focus", text="原重点文本保留")]})
    course = _confirm(library, course, base)
    store = ExamPlanStore(library)
    draft1 = base.model_copy(update={"chapter_weights": [
        PlanChapterWeight(label="甲", chapter_range="", chapters=["第一章"], percent=60),
        PlanChapterWeight(label="乙", chapter_range="rest", percent=40),
    ]})
    store.save_edit(course, draft1)
    rules = course_allocation_rules(library, course)
    assert not rules.active and "还没点「存好」" in rules.reasons[0]
    effective = plan_with_effective_rules(draft1, rules)
    text = plan_block(effective, "report")
    assert "章节分值分布" not in text and "出题约束" not in text
    assert "原重点文本保留" in text
    planned1, _ = plan_type_review_with_allocation(library, course, include_batches=False)
    fingerprints1 = [(p.input.target.name, p.fingerprint) for p in planned1]
    draft2 = base.model_copy(update={"chapter_weights": [
        PlanChapterWeight(label="甲", chapter_range="", chapters=["第一章"], percent=70),
        PlanChapterWeight(label="乙", chapter_range="rest", percent=30),
    ]})
    store.save_edit(course, draft2)
    planned2, _ = plan_type_review_with_allocation(library, course, include_batches=False)
    assert [(p.input.target.name, p.fingerprint) for p in planned2] == fingerprints1


def test_partial_old_cache_is_replaced_by_judging_the_whole_course(tmp_path):
    library, course, memory, _ = _chapter_course(tmp_path, [
        (1, "甲", "第一章", ["简答题"]), (2, "乙", "第一章", []), (3, "丙", "第一章", []),
    ])
    course = _confirm(library, course, _rule_plan(exclusive=True))
    material = CourseMaterial(library, course)
    assign_plan = build_assignment_plan(library, course, material)
    memory.save_type_map(
        course.id, assign_plan.classify_fp,
        StoredTypeAssignments(assignments={2: [], 1: ["选择题"]}).model_dump_json(), make_profile(),
    )
    book, _, _, planned = type_review_book_with_plan(library, course)
    assert book.unclassified_pending == 1 and book.no_suitable == 1 and book.classified == 0
    assert all(1 not in p.input.primary and 1 not in p.input.extra for p in planned
               if p.input.target.name == "选择题")
    provider = RoutingProvider({"KPTypeClassification": [json.dumps({"assignments": [
        {"kp": "K3", "question_types": ["选择题"]}]}, ensure_ascii=False)]}, make_profile())
    notes = generate_type_review(ReviewContext(library, provider), course, classify_only=True)
    assert list(notes) == [] and notes.changed is True
    text = provider.calls[0]["parts"][0].text
    assert "[K3]" in text and "[K2]" in text and "[K1]" in text
    stored = memory.type_map(course.id)
    assert stored is not None and json.loads(stored.result_json)["assignments"] == {
        "1": ["简答题"], "2": [], "3": ["选择题"]}  # 模型漏写的：有笔记标注的沿用，没有的算无合适题型
    book2, _, _, planned2 = type_review_book_with_plan(library, course)
    assert book2.unclassified_pending == 0 and book2.no_suitable == 1
    by_target = {p.input.target.name: p.input for p in planned2}
    assert [kp.key for kp in by_target["简答题"].primary] == [1]  # 旧缓存里多余的键不影响结果
    assert 1 not in [kp.key for kp in by_target["选择题"].primary]


def test_cache_change_without_note_rewrite_marks_changed_and_refreshes_export(tmp_path):
    library, course, memory, _ = _chapter_course(tmp_path, [
        (1, "甲", "第一章", ["简答题"]), (2, "乙", "第一章", []), (3, "丙", "第一章", []),
    ])
    course = _confirm(library, course, _rule_plan(exclusive=True))
    material = CourseMaterial(library, course)
    assign_plan = build_assignment_plan(library, course, material)
    memory.save_type_map(
        course.id, assign_plan.classify_fp,
        StoredTypeAssignments(assignments={2: []}).model_dump_json(), make_profile(),
    )
    from lecture_analyzer.pipeline.review import CURRENT_REVIEW_FORMAT_VERSION
    planned, _ = plan_type_review_with_allocation(library, course, include_batches=False)
    short = next(p for p in planned if p.input.primary)
    memory.save_type_review(
        course.id, "简答题", "short", short.fingerprint,
        StoredTypeGroup(strategy_md="", entries=[], format_version=CURRENT_REVIEW_FORMAT_VERSION).model_dump_json(),
        make_profile(),
    )
    out = tmp_path / "data"
    export_course(library, out, course)
    markdown = (out / "books" / "药理学" / "总复习-按题型.md").read_text(encoding="utf-8")
    assert PENDING in markdown
    provider = RoutingProvider({"KPTypeClassification": [json.dumps({"assignments": [
        {"kp": "K3", "question_types": ["选择题"]}]}, ensure_ascii=False)]}, make_profile())
    notes = generate_type_review(ReviewContext(library, provider), course, classify_only=True)
    assert list(notes) == [] and notes.changed is True
    export_course(library, out, course)
    markdown = (out / "books" / "药理学" / "总复习-按题型.md").read_text(encoding="utf-8")
    assert PENDING not in markdown and "无合适题型" not in markdown


def test_classify_only_job_with_cache_change_refreshes_auto_export(tmp_path, monkeypatch, m1_env):
    from lecture_analyzer.job_handlers import run_job
    from lecture_analyzer.jobs import JobStore
    from lecture_analyzer.pipeline import review as review_module

    library, course, memory, _ = _chapter_course(tmp_path, [
        (1, "甲", "第一章", ["简答题"]), (2, "乙", "第一章", []), (3, "丙", "第一章", []),
    ])
    course = _confirm(library, course, _rule_plan(exclusive=True))
    material = CourseMaterial(library, course)
    assign_plan = build_assignment_plan(library, course, material)
    memory.save_type_map(
        course.id, assign_plan.classify_fp,
        StoredTypeAssignments(assignments={2: []}).model_dump_json(), make_profile(),
    )
    from lecture_analyzer.pipeline.review import CURRENT_REVIEW_FORMAT_VERSION
    planned, _ = plan_type_review_with_allocation(library, course, include_batches=False)
    short = next(p for p in planned if p.input.primary)
    memory.save_type_review(
        course.id, "简答题", "short", short.fingerprint,
        StoredTypeGroup(strategy_md="", entries=[], format_version=CURRENT_REVIEW_FORMAT_VERSION).model_dump_json(),
        make_profile(),
    )
    cfg = m1_env.cfg.model_copy(update={"root": tmp_path, "paths": PathsConfig(data_dir=tmp_path)})
    export_course(library, tmp_path, course)
    markdown_path = tmp_path / "books" / "药理学" / "总复习-按题型.md"
    assert PENDING in markdown_path.read_text(encoding="utf-8")
    monkeypatch.setattr(review_module, "create_provider", lambda profile: RoutingProvider({
        "KPTypeClassification": [json.dumps({"assignments": [
            {"kp": "K3", "question_types": ["选择题"]}]}, ensure_ascii=False)],
    }, profile.model_copy(update={"model": "fake"})))
    job = JobStore(library).add(course, "review", {"all": False, "mode": "types", "classify_only": True})
    run_job(cfg, tmp_path / "lecture.db", job.id)
    markdown = markdown_path.read_text(encoding="utf-8")
    assert PENDING not in markdown and "无合适题型" not in markdown
    library.close()


def test_rules_active_without_generated_type_reviews_skips_preview_markdown_and_partial_adds_notice(tmp_path):
    from lecture_analyzer.pipeline.review import CURRENT_REVIEW_FORMAT_VERSION
    library, course, memory, _ = _chapter_course(tmp_path, [
        (1, "甲", "第一章", ["简答题"]), (2, "乙", "第一章", ["选择题"]), (3, "丙", "第一章", ["简答题"]),
    ])
    course = _confirm(library, course, _rule_plan(exclusive=True))
    out = tmp_path / "data"
    export_course(library, out, course)
    path = out / "books" / "药理学" / "总复习-按题型.md"
    assert not path.exists()  # 从未生成按题型复习：不写全是预览的文件
    disk = json.loads((out / "books" / "药理学" / "book.json").read_text(encoding="utf-8"))
    assert "review_allocation" in disk and "review_by_type" not in disk
    planned, _ = plan_type_review_with_allocation(library, course, include_batches=False)
    first = next(p for p in planned if p.input.primary)
    memory.save_type_review(
        course.id, first.input.target.name, first.input.target.key, first.fingerprint,
        StoredTypeGroup(strategy_md="", entries=[], format_version=CURRENT_REVIEW_FORMAT_VERSION).model_dump_json(),
        make_profile(),
    )
    export_course(library, out, course)
    assert path.exists()
    text = path.read_text(encoding="utf-8")
    assert "种题型的答案还没写，先显示笔记里的要点" in text


def test_no_rule_unconfirmed_base_save_keeps_book_and_export_structure(tmp_path):
    from lecture_analyzer.exam_plans import plan_has_unconfirmed_edits
    library, course, memory, plan = _chapter_course(tmp_path, [
        (1, "甲", "第一章", ["简答题"]), (2, "乙", "第一章", ["选择题"]),
    ])
    course = _confirm(library, course, plan)
    cfg = AppConfig(root=tmp_path, paths=PathsConfig(data_dir=tmp_path))
    out = tmp_path / "data"
    base_book = build_course_book(library, memory, course)
    assert "review_rule_reasons" not in base_book and "review_by_type" not in base_book
    export_course(library, out, course)
    base_files = {p.relative_to(out) for p in out.rglob("*") if p.is_file()}
    base_disk = json.loads((out / "books" / "药理学" / "book.json").read_text(encoding="utf-8"))
    store = ExamPlanStore(library)
    stored = store.get(course)
    store.save_edit(course, stored.plan.model_copy(update={"exam_form": "开卷"}))
    assert plan_has_unconfirmed_edits(library, library.course_by_id(course.id))
    after_book = build_course_book(library, memory, library.course_by_id(course.id))
    assert set(after_book) == set(base_book)
    assert "review_rule_reasons" not in after_book and "review_by_type" not in after_book
    export_course(library, out, library.course_by_id(course.id))
    after_files = {p.relative_to(out) for p in out.rglob("*") if p.is_file()}
    assert after_files == base_files
    assert not (out / "books" / "药理学" / "总复习-按题型.md").exists()
    after_disk = json.loads((out / "books" / "药理学" / "book.json").read_text(encoding="utf-8"))
    assert set(after_disk) == set(base_disk)
    assert "review_rule_reasons" not in after_disk
    page = TestClient(create_app(cfg), base_url="http://127.0.0.1").get(
        f"/courses/{course.id}/review?mode=types").text
    assert "考试里填的规则没用上" not in page and "规则先停用" not in page


def test_no_rule_web_download_keeps_old_structure_with_type_records(tmp_path):
    from lecture_analyzer.pipeline.review import CURRENT_REVIEW_FORMAT_VERSION
    library, course, memory, plan = _chapter_course(tmp_path, [
        (1, "甲", "第一章", ["简答题"]), (2, "乙", "第一章", ["选择题"]),
    ])
    course = _confirm(library, course, plan)
    planned, _ = plan_type_review_with_allocation(library, course, include_batches=False)
    first = next(p for p in planned if p.input.primary)
    memory.save_type_review(
        course.id, first.input.target.name, first.input.target.key, first.fingerprint,
        StoredTypeGroup(strategy_md="", entries=[], format_version=CURRENT_REVIEW_FORMAT_VERSION).model_dump_json(),
        make_profile(),
    )
    cfg = AppConfig(root=tmp_path, paths=PathsConfig(data_dir=tmp_path))
    web = TestClient(create_app(cfg), base_url="http://127.0.0.1").get(
        f"/api/courses/{course.id}?download=1").json()
    assert "review_by_type" not in web and "review_rule_reasons" not in web and "review_allocation" not in web
    out = tmp_path / "data"
    export_course(library, out, course)
    disk = json.loads((out / "books" / "药理学" / "book.json").read_text(encoding="utf-8"))
    assert "review_by_type" in disk and "review_rule_reasons" not in disk


def test_clearing_type_map_after_classify_job_refreshes_disk_export(tmp_path, monkeypatch, m1_env):
    """D：清缓存改变分配结果后，删除入口直接刷新磁盘 book.json（中间不手动 export）。"""
    from lecture_analyzer.config import AppConfig, PathsConfig
    from lecture_analyzer.job_handlers import run_job
    from lecture_analyzer.jobs import JobStore
    from lecture_analyzer.pipeline import review as review_module

    library, course, memory, _ = _chapter_course(tmp_path, [
        (1, "甲", "第一章", []), (2, "乙", "第二章", []),
    ])
    course = _confirm(library, course, _rule_plan(exclusive=True))
    cfg = m1_env.cfg.model_copy(update={"root": tmp_path, "paths": PathsConfig(data_dir=tmp_path)})
    payload = {"assignments": [{"kp": "K1", "question_types": ["简答题"]},
                               {"kp": "K2", "question_types": ["简答题"]}]}
    provider = RoutingProvider({"KPTypeClassification": [json.dumps(payload, ensure_ascii=False)]}, make_profile())
    monkeypatch.setattr(review_module, "create_provider", lambda profile: provider)
    job = JobStore(library).add(course, "review", {"mode": "types", "classify_only": True})
    run_job(cfg, tmp_path / "lecture.db", job.id)
    book_path = tmp_path / "books" / "药理学" / "book.json"
    before = json.loads(book_path.read_text(encoding="utf-8"))
    assert before["review_allocation"]["pending_classify"] == []
    client = TestClient(create_app(cfg), base_url="http://127.0.0.1", follow_redirects=False)
    response = client.post(f"/courses/{course.id}/review/delete",
                           data={"csrf": client.app.state.csrf_token, "mode": "types"})
    assert response.status_code == 303
    after = json.loads(book_path.read_text(encoding="utf-8"))
    alloc = after["review_allocation"]
    assert list(alloc["pending_classify"]) == [1, 2]
    assert alloc["N"] == 0 and all(group["actual"] == 0 for group in alloc["groups"])
    library.close()


def test_extra_only_stale_record_not_exported_and_single_type_preview_prompts(tmp_path):
    """E：仅附录旧记录不算当前主项存档；单型下载的未生成提示按所选范围计算。"""
    from lecture_analyzer.pipeline.review import CURRENT_REVIEW_FORMAT_VERSION
    spec = [(index, f"选{index}", "第一章", ["选择题"]) for index in range(1, 12)]
    spec.append((12, "简答", "第一章", ["简答题"]))
    (tmp_path / "extra_only").mkdir()
    library, course, memory, base_plan = _chapter_course(tmp_path / "extra_only", spec)
    lecture = library.lectures(course)[0]
    for key in range(1, 12):
        name = f"选{key}"
        memory.conn.execute(
            "INSERT INTO signal (lecture_id, type, knowledge_point, strength, quote, meaning, slide_pages,"
            " segment_ids, valid, match_method) VALUES (?, 'scope_include', ?, 3, '必考', '', '[]', '[1]', 1, 'exact')",
            (lecture.id, name))
        signal_id = memory.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        kp_id = memory.conn.execute("SELECT id FROM knowledge_point WHERE course_id=? AND key=?",
                                    (course.id, key)).fetchone()[0]
        memory.conn.execute("INSERT INTO kp_signal (signal_id, kp_id) VALUES (?, ?)", (signal_id, kp_id))
    memory.conn.commit()
    plain = ExamPlan(exam_form="闭卷", question_types=[
        PlanQuestionType(name="简答题", key="short"), PlanQuestionType(name="选择题", key="choice"),
    ])
    course = _confirm(library, course, plain)
    memory.save_type_review(
        course.id, "简答题", "short", "old-fp",
        StoredTypeGroup(strategy_md="", entries=[], format_version=CURRENT_REVIEW_FORMAT_VERSION).model_dump_json(),
        make_profile(),
    )
    store = ExamPlanStore(library)
    store.save_edit(course, plain.model_copy(update={"single_type_per_kp": True}))
    course, _ = store.confirm(library.course_by_id(course.id))
    out = tmp_path / "data"
    export_course(library, out, course)
    markdown_path = out / "books" / "药理学" / "总复习-按题型.md"
    assert not markdown_path.exists()
    disk = json.loads((out / "books" / "药理学" / "book.json").read_text(encoding="utf-8"))
    assert "review_by_type" not in disk and "review_allocation" in disk

    part = tmp_path / "partial"
    part.mkdir()
    library2, course2, memory2, base2 = _chapter_course(part, [
        (1, "简答点", "第一章", ["简答题"]), (2, "选择点", "第一章", ["选择题"]),
    ])
    plain2 = ExamPlan(exam_form="闭卷", question_types=base2.question_types)
    course2 = _confirm(library2, course2, plain2)
    planned, _ = plan_type_review_with_allocation(library2, course2, include_batches=False)
    choice = next(p for p in planned if p.input.target.name == "选择题")
    memory2.save_type_review(
        course2.id, "选择题", "choice", choice.fingerprint,
        StoredTypeGroup(strategy_md="", entries=[], format_version=CURRENT_REVIEW_FORMAT_VERSION).model_dump_json(),
        make_profile(),
    )
    book = type_review_book(library2, course2)
    full = render_type_review_markdown(course2, book)
    assert "1 种题型的答案还没写，先显示笔记里的要点" in full
    chosen = render_type_review_markdown(course2, book, question_type="选择题")
    assert "还没写" not in chosen
    missing = render_type_review_markdown(course2, book, question_type="简答题")
    assert "1 种题型的答案还没写，先显示笔记里的要点" in missing
    export_course(library2, part / "data", course2)
    assert "1 种题型的答案还没写，先显示笔记里的要点" in (
        part / "data" / "books" / "药理学" / "总复习-按题型.md").read_text(encoding="utf-8")
    library.close()
    library2.close()


def test_extra_only_type_page_management_distinguishes_appendix_and_primary(tmp_path):
    from lecture_analyzer.config import AppConfig, PathsConfig
    spec = [(key, f"选择知识点{key}", "第一章", ["选择题"]) for key in range(1, 12)]
    spec.append((12, "填空知识点12", "第一章", ["填空题"]))
    library, course, memory, _ = _chapter_course(tmp_path, spec)
    plan = ExamPlan(
        exam_form="闭卷",
        question_types=[PlanQuestionType(name="选择题", key="choice", count=0, points_each=0),
                        PlanQuestionType(name="填空题", key="fill", count=0, points_each=0)],
        single_type_per_kp=True,
    )
    course = _confirm(library, course, plan)
    # 主项选择题先生成一份记录（管理区才会展开），填空题仍只有附录
    planned, _ = plan_type_review_with_allocation(library, course, include_batches=False)
    choice = next(p for p in planned if p.input.target.name == "选择题")
    memory.save_type_review(course.id, "选择题", "choice", choice.fingerprint,
                            StoredTypeGroup(strategy_md="", entries=[], format_version=3).model_dump_json(),
                            make_profile())
    cfg = AppConfig(root=tmp_path, paths=PathsConfig(data_dir=tmp_path))
    client = TestClient(create_app(cfg), base_url="http://127.0.0.1")
    page = client.get(f"/courses/{course.id}/review?mode=types&type=填空题").text
    assert "没有专门备</small>" in page and "也可能出成填空题的 1 个" in page
    box = dialog(page, "handout")
    # 只有备了知识点的选择题能重写、能删；填空题没有答案可写，也不算「还没写」
    assert box.count(">重写这一种</button>") == 1 and box.count(">删除</button>") == 1
    assert 'name="question_type" value="填空题"' not in box and "还没写" not in notice(page)
    # 给仅附录题型留一份旧存档：可删除，但仍没有生成/重写主项的操作
    memory.save_type_review(course.id, "填空题", "fill", "old-fp",
                            StoredTypeGroup(strategy_md="", entries=[]).model_dump_json(), make_profile())
    page = client.get(f"/courses/{course.id}/review?mode=types&type=填空题").text
    box = dialog(page, "handout")
    assert box.count('name="question_type" value="填空题"') == 1 and box.count(">删除</button>") == 2
    assert box.count(">重写这一种</button>") == 1
    book = type_review_book(library, course)
    assert "1 种题型待更新" not in render_type_review_markdown(course, book)


def test_review_star_legend_follows_exclusive_rule_active_and_paused(tmp_path):
    library, course, _memory, _ = _chapter_course(tmp_path, [
        (1, "甲", "第一章", ["简答题"]), (2, "乙", "第二章", ["选择题"]),
    ])
    plan = _rule_plan(exclusive=True)
    course = _confirm(library, course, plan)
    cfg = AppConfig(root=tmp_path, paths=PathsConfig(data_dir=tmp_path))
    client = TestClient(create_app(cfg), base_url="http://127.0.0.1")
    page = client.get(f"/courses/{course.id}/review?mode=types").text
    assert "同一个考点只出一种题。" in dialog(page, "split")
    store = ExamPlanStore(library)
    store.save_edit(course, plan.model_copy(update={"min_per_chapter": 1}))  # 未确认修改 → 规则暂停
    page = client.get(f"/courses/{course.id}/review?mode=types").text
    # 规则停用后不再说「只出一种题」，连核对表都没有
    assert "改过以后还没点「存好」" in page and not dialog(page, "split") and "只出一种题" not in page


def test_type_review_download_notices_follow_actual_filtered_output(tmp_path):
    """P4：下载提示按筛选后的实际输出主项计算；待归类与是否存在预览正文分开写。"""
    import io
    import zipfile

    from lecture_analyzer.pipeline.review import CURRENT_REVIEW_FORMAT_VERSION

    def save_generated_choice(library, course, memory, fingerprint):
        memory.save_type_review(
            course.id, "选择题", "choice", fingerprint,
            StoredTypeGroup(strategy_md="", entries=[StoredTypeEntry(
                key=1, kp_name="选择点", answer_md="已生成选择正文", signals=[], examples=[],
                generated=True)], format_version=CURRENT_REVIEW_FORMAT_VERSION).model_dump_json(),
            make_profile(),
        )

    def mark_three_star(memory, course, lecture, key, name):
        memory.conn.execute(
            "INSERT INTO signal (lecture_id, type, knowledge_point, strength, quote, meaning, slide_pages,"
            " segment_ids, valid, match_method) VALUES (?, 'scope_include', ?, 3, '必考', '', '[]', '[1]', 1, 'exact')",
            (lecture.id, name))
        signal_id = memory.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        kp_id = memory.conn.execute("SELECT id FROM knowledge_point WHERE course_id=? AND key=?",
                                    (course.id, key)).fetchone()[0]
        memory.conn.execute("INSERT INTO kp_signal (signal_id, kp_id) VALUES (?, ?)", (signal_id, kp_id))
        memory.conn.commit()

    plan = ExamPlan(exam_form="闭卷", question_types=[
        PlanQuestionType(name="选择题", key="choice"), PlanQuestionType(name="简答题", key="short"),
    ])
    library, course, memory, _ = _chapter_course(tmp_path, [
        (1, "选择点", "第一章", ["选择题"]), (2, "简答点", "第一章", ["简答题"]),
    ])
    course = _confirm(library, course, plan)
    mark_three_star(memory, course, library.lectures(course)[0], 1, "选择点")
    planned, _ = plan_type_review_with_allocation(library, course, include_batches=False)
    choice = next(p for p in planned if p.input.target.name == "选择题")
    save_generated_choice(library, course, memory, choice.fingerprint)
    book = type_review_book(library, course)
    assert book.unclassified_pending == 0
    full = render_type_review_markdown(course, book)
    assert "1 种题型的答案还没写，先显示笔记里的要点" in full and "简答点" in full
    focused = render_type_review_markdown(course, book, focus_only=True)
    assert "已生成选择正文" in focused
    assert "还没写" not in focused and "先显示笔记" not in focused and "简答点" not in focused
    chosen = render_type_review_markdown(course, book, question_type="选择题")
    assert "还没写" not in chosen and "已生成选择正文" in chosen
    missing = render_type_review_markdown(course, book, question_type="简答题")
    assert "1 种题型的答案还没写，先显示笔记里的要点" in missing
    cfg = AppConfig(root=tmp_path, paths=PathsConfig(data_dir=tmp_path))
    client = TestClient(create_app(cfg), base_url="http://127.0.0.1")
    md = client.get(f"/courses/{course.id}/review/markdown?mode=types&focus=1").text
    assert "已生成选择正文" in md and "还没写" not in md and "先显示笔记" not in md
    docx = client.get(f"/courses/{course.id}/review/docx?mode=types&focus=1").content
    with zipfile.ZipFile(io.BytesIO(docx)) as archive:
        xml = archive.read("word/document.xml").decode("utf-8")
    assert "已生成选择正文" in xml and "还没写" not in xml and "先显示笔记" not in xml

    # 加一个尚未归类的点：单型下载仍提示全课待归类，但本文件没有预览正文时不写预览说明
    pending_dir = tmp_path / "pending"
    pending_dir.mkdir()
    library2, course2, memory2, _ = _chapter_course(pending_dir, [
        (1, "选择点", "第一章", ["选择题"]), (2, "简答点", "第一章", ["简答题"]),
        (3, "待归类新点", "第一章", []),
    ])
    course2 = _confirm(library2, course2, plan)
    mark_three_star(memory2, course2, library2.lectures(course2)[0], 1, "选择点")
    planned2, _ = plan_type_review_with_allocation(library2, course2, include_batches=False)
    choice2 = next(p for p in planned2 if p.input.target.name == "选择题")
    save_generated_choice(library2, course2, memory2, choice2.fingerprint)
    book2 = type_review_book(library2, course2)
    assert book2.unclassified_pending == 1
    single = render_type_review_markdown(course2, book2, question_type="选择题")
    assert PENDING in single and "已生成选择正文" in single
    assert "还没写" not in single and "先显示笔记" not in single
    cfg2 = AppConfig(root=pending_dir, paths=PathsConfig(data_dir=pending_dir))
    client2 = TestClient(create_app(cfg2), base_url="http://127.0.0.1")
    md2 = client2.get(f"/courses/{course2.id}/review/markdown?mode=types&type=选择题").text
    assert PENDING in md2 and "已生成选择正文" in md2
    assert "先显示笔记" not in md2
    library.close()
    library2.close()


def test_no_rules_partial_type_archive_keeps_all_groups_in_disk_book_json(tmp_path):
    """T2：无规则课程部分题型存档时，磁盘 book.json 的 review_by_type 仍列全部题型（v0.9.0 兼容）。"""
    library, course, memory, _ = _chapter_course(tmp_path, [
        (1, "名词点", "第一章", ["名词解释"]), (2, "简答点", "第一章", ["简答题"]),
        (3, "选择点", "第一章", ["选择题"]), (4, "填空点", "第一章", ["填空题"]),
    ])
    plan = ExamPlan(exam_form="闭卷", question_types=[
        PlanQuestionType(name="名词解释", key="term"), PlanQuestionType(name="简答题", key="short"),
        PlanQuestionType(name="选择题", key="choice"), PlanQuestionType(name="填空题", key="fill"),
    ])
    course = _confirm(library, course, plan)
    planned, _ = plan_type_review_with_allocation(library, course, include_batches=False)
    assert {p.input.target.name for p in planned} == {"名词解释", "简答题", "选择题", "填空题"}
    for item in planned:
        name = item.input.target.name
        if name == "名词解释":
            continue
        memory.save_type_review(
            course.id, name, item.input.target.key, item.fingerprint,
            StoredTypeGroup(strategy_md="", entries=[]).model_dump_json(), make_profile(),
        )
    out = tmp_path / "data"
    export_course(library, out, course)
    disk = json.loads((out / "books" / "药理学" / "book.json").read_text(encoding="utf-8"))
    review = disk["review_by_type"]
    assert {group["question_type"] for group in review} == {"名词解释", "简答题", "选择题", "填空题"}
    missing = next(group for group in review if group["question_type"] == "名词解释")
    assert missing["state"] == "missing" and missing["entries"]
    library.close()





