"""总复习「按题型」模式：v6 迁移、CourseMemory 的按题型存储，以及 3a 的题型解析、归类与规划。"""

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from lecture_analyzer.course import CourseSettings
from lecture_analyzer.exam_plans import ExamPlan, PlanQuestionType
from lecture_analyzer.knowledge import (
    CourseMemory, HistorySignal, KPAppearance, KnowledgePoint, ResolvedIntegration, ResolvedKP,
)
from lecture_analyzer.library import Library
from lecture_analyzer.library_schema import MIGRATIONS, SCHEMA_VERSION
from lecture_analyzer.pipeline import review_types
from lecture_analyzer.pipeline.review import CourseMaterial, ReviewContext
from lecture_analyzer.pipeline.review_types import (
    DEFAULT_QUESTION_TYPES, StoredTypeGroup, TargetType, TypeGroupInput, build_assignment_plan,
    ensure_type_assignments, generate_type_review, map_note_types, plan_type_review, render_type_review_markdown,
    resolve_target_types, resolve_type_group, type_review_book,
)
from lecture_analyzer.pipeline.scoring import KPScore, ScorePart, Scoring
from lecture_analyzer.schemas import LectureNotes, TypeReviewGroup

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

    # 改了第 1 讲第 1 个知识点的笔记：只有「名词解释」待更新
    lecture = library.lectures(course)[0]
    notes1 = library.notes(lecture.id)
    notes1.knowledge_points[0].summary_md = "新的名词解释要点"
    library.save_notes(lecture.id, notes1, "fake", "fake-model")
    provider3 = RoutingProvider({"TypeReviewGroup": [_type_group_response([1], "名词解释新思路")]}, make_profile())
    notes3 = generate_type_review(ReviewContext(library, provider3), course)
    assert len(provider3.calls) == 1 and len(notes3) == 1 and "名词解释" in notes3[0]
    stored3 = memory.type_reviews(course.id)
    assert stored3["简答题"].fingerprint == stored["简答题"].fingerprint
    assert stored3["名词解释"].fingerprint != stored["名词解释"].fingerprint


def test_generate_type_review_batches_over_20_kps(tmp_path):
    library, course = _many_kp_course(tmp_path, 25)
    provider = RoutingProvider({"TypeReviewGroup": [_type_group_response(range(1, 21)),
                                                    _type_group_response(range(21, 26))]}, make_profile())
    notes = generate_type_review(ReviewContext(library, provider), course)
    assert len(provider.calls) == 2
    assert "请继续为题型「简答题」" in provider.calls[1]["parts"][1].text
    stored = StoredTypeGroup.model_validate_json(CourseMemory(library).type_reviews(course.id)["简答题"].result_json)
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


def test_type_review_book_extra_uses_mode1_summary_and_renders_markdown(tmp_path, monkeypatch):
    library, course = _twelve_kp_course(tmp_path)
    summaries = {key: f"模式一要点{key}" for key in range(1, 13)}
    monkeypatch.setattr(review_types, "review_book",
                        lambda library, course: [SimpleNamespace(entries=[
                            SimpleNamespace(key=key, summary_md=summaries[key]) for key in summaries])])
    book = type_review_book(library, course)
    [group] = book.groups
    assert [entry.key for entry in group.entries] == list(range(1, 11))
    assert [entry.key for entry in group.extra_entries] == [11, 12]
    assert all(not entry.generated for entry in group.extra_entries)
    assert group.extra_entries[0].answer_md == "模式一要点11"

    markdown = render_type_review_markdown(course, book)
    assert markdown.startswith("# 药理学 · 总复习（按题型）")
    assert "## 简答题" in markdown and "### 其余候选知识点" in markdown
    assert "#### 知识点11 ★" in markdown and "模式一要点11" in markdown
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
