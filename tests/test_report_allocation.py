"""考前报告的章节分布配额、补位、局部报告和互斥题型（阶段 D）。"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from lecture_analyzer.course import CourseSettings
from lecture_analyzer.exam_plans import ExamPlan, ExamPlanStore, PlanChapterWeight, PlanQuestionType
from lecture_analyzer.knowledge import CourseMemory, ResolvedIntegration, ResolvedKP
from lecture_analyzer.library import Library
from lecture_analyzer.pipeline import report as report_module
from lecture_analyzer.pipeline import review as review_module
from lecture_analyzer.pipeline.allocation import hamilton
from lecture_analyzer.pipeline.report import (
    ModelRun, ReportContext, build_plan, generate_report, save_report,
)
from lecture_analyzer.pipeline.report_render import render_report_markdown
from lecture_analyzer.pipeline.report_input import Evidence
from lecture_analyzer.pipeline.scoring import KPScore, Scoring
from lecture_analyzer.schemas import LectureNotes
from lecture_analyzer.web import create_app

from .conftest import RoutingProvider

BASE = "http://127.0.0.1"
DB = "lecture.db"


def _make_course(env, name, lectures_spec):
    """lectures_spec: [(seq, [(key, name, chapter, question_types)])]；返回 (library, course, memory)。"""
    library = Library(env.cfg.data_dir / DB)
    course = library.add_course(name, CourseSettings(subject="药理学"))
    memory = CourseMemory(library)
    for seq, points in lectures_spec:
        lecture = library.add_lecture(course, seq, [env.tmp_path / f"{name}-{seq}.wav"])
        library.save_notes(lecture.id, LectureNotes(
            title=f"第{seq}讲", outline=["o"], examples=[], homework=[], signals=[],
            knowledge_points=[
                {"name": point_name, "summary_md": f"{point_name}的要点", "slide_pages": [],
                 "segment_ids": [index], "minutes": 5, "question_types": list(types)}
                for index, (_key, point_name, _chapter, types) in enumerate(points, start=1)
            ],
        ), "fake", "fake-model")
        memory.apply(course, lecture.id, ResolvedIntegration(
            kps=[ResolvedKP(note_index=index, key=key, is_new=True, name=point_name, chapter=chapter,
                            aliases=[], role="first", minutes=5)
                 for index, (key, point_name, chapter, _types) in enumerate(points, start=1)],
            signal_keys=[], references=[],
        ))
    return library, course, memory


def _confirm(library, course, plan):
    store = ExamPlanStore(library)
    store.save_draft(course, plan.computed(), "m")
    return store.confirm(library.course_by_id(course.id))[0]


def _dist_plan(chapters_a, chapters_b, *, exclusive=False, question_types=()):
    return ExamPlan(
        exam_form="闭卷",
        question_types=list(question_types),
        chapter_weights=[
            PlanChapterWeight(label="第一章组", chapter_range="", chapters=list(chapters_a), percent=50),
            PlanChapterWeight(label="第二章组", chapter_range="", chapters=list(chapters_b), percent=50),
        ],
        single_type_per_kp=exclusive,
    )


def _patch_models(monkeypatch, ranking, keys):
    review = {"overview_md": "", "entries": [
        {"kp": f"K{key}", "summary_md": f"要点{key}", "sources": [], "emphasis": [], "examples": []}
        for key in keys
    ]}
    brief = {"items": [{"kp": f"K{key}", "brief_md": f"- 速记{key}"} for key in keys]}
    routes = {
        "KPRanking": [json.dumps(ranking, ensure_ascii=False)],
        "ReviewChapter": [json.dumps(review, ensure_ascii=False)],
        "ReportBrief": [json.dumps(brief, ensure_ascii=False)],
    }
    created: list[RoutingProvider] = []

    def provider(profile):
        instance = RoutingProvider(routes, profile.model_copy(update={"model": "fake-model"}))
        created.append(instance)
        return instance

    monkeypatch.setattr(report_module, "create_provider", provider)
    monkeypatch.setattr(review_module, "create_provider", provider)
    return created


def _ranking(keys, types=None):
    return {"ranking": [
        {"kp": f"K{key}", "reason": "模型判断", "question_types": list((types or {}).get(key, [])), "evidence": []}
        for key in keys
    ]}


def _report(env, library, course, *, lectures=None, top_n=None, monkeypatch=None, ranking=None, keys=None):
    if top_n is not None:
        env.cfg.report.top_n = top_n
    created = _patch_models(monkeypatch, ranking, keys) if monkeypatch is not None else []
    plan = build_plan(env.cfg, library, course, lectures=lectures or (), profiles=["claude"])
    result = generate_report(env.cfg, library, plan, report=lambda _: None)
    return result, created, plan


def test_report_distribution_fills_from_ranked_and_renders_table(m1_env, monkeypatch):
    library, course, memory = _make_course(m1_env, "分布补位课", [
        (1, [(1, "第一章甲", "第一章", ["简答题"]), (2, "第一章乙", "第一章", ["简答题"]),
             (3, "第一章丙", "第一章", ["简答题"])]),
        (2, [(4, "第二章甲", "第二章", ["简答题"]), (5, "第二章乙", "第二章", ["简答题"])]),
    ])
    try:
        course = _confirm(library, course, _dist_plan(["第一章"], ["第二章"]))
        # 模型只排出第一章的 K1（单模型偏科）；top_n=3，组目标 [2,1]
        result, _created, plan = _report(
            m1_env, library, course, top_n=3, monkeypatch=monkeypatch,
            ranking=_ranking([1]), keys=[1, 2, 3, 4, 5],
        )
        points = result["points"]
        assert [p["key"] for p in points] == [1, 2, 4]
        assert [p["selection_source"] for p in points] == ["consensus", "coverage_fill", "coverage_fill"]
        assert points[0]["votes"] == 1
        for point in points[1:]:
            assert point["votes"] == 0 and point["reason"] == "按考试方案章节分布补位"
        dist = result["chapter_distribution"]
        assert dist["is_local"] is False and dist["fill_count"] == 2 and dist["uncovered"] == []
        assert [(g["label"], g["target"], g["actual"], g["percent"]) for g in dist["groups"]] == [
            ("第一章组", 2, 2, 50.0), ("第二章组", 1, 1, 50.0)]
        assert "plan_table" not in result and result.get("groups") is None

        markdown = render_report_markdown("考前报告", result)
        assert "## 章节分布（按考试方案）" in markdown and "> 按复习主项数近似卷面分布" in markdown
        assert "| 第一章组 | 第一章 | 50% | 2 | 2 |" in markdown
        assert "| 第二章组 | 第二章 | 50% | 1 | 1 |" in markdown
        assert "程序补位：2 个考点（按考试方案章节分布补位）" in markdown
        assert "未覆盖章：无" in markdown

        report_id, path = save_report(library, m1_env.cfg.data_dir, plan, result)
        export_markdown = path.read_text(encoding="utf-8")
        assert "## 章节分布（按考试方案）" in export_markdown and "程序补位：2 个考点" in export_markdown
        client = TestClient(create_app(m1_env.cfg), base_url=BASE)
        page = client.get(f"/reports/{report_id}").text
        assert "章节分布（按考试方案）" in page and "第一章组" in page and "程序补位：2 个考点" in page
    finally:
        library.close()


def test_report_local_scope_renormalizes_groups_and_marks_local(m1_env, monkeypatch):
    library, course, _memory = _make_course(m1_env, "局部报告课", [
        (1, [(1, "第一章甲", "第一章", ["简答题"])]),
        (2, [(2, "第二章甲", "第二章", ["简答题"]), (3, "第二章乙", "第二章", ["简答题"])]),
    ])
    try:
        course = _confirm(library, course, _dist_plan(["第一章"], ["第二章"]))
        result, _created, _plan = _report(
            m1_env, library, course, lectures=[1], top_n=2, monkeypatch=monkeypatch,
            ranking=_ranking([1]), keys=[1, 2, 3],
        )
        dist = result["chapter_distribution"]
        assert dist["is_local"] is True
        assert len(dist["groups"]) == 1
        group = dist["groups"][0]
        assert (group["label"], group["percent"], group["target"], group["actual"]) == ("第一章组", 100.0, 2, 1)
        assert [p["key"] for p in result["points"]] == [1]
        assert dist["fill_count"] == 0
        assert any("局部报告" in warning for warning in result["warnings"])
        assert any("供给不足" in warning and "第一章组" in warning for warning in result["warnings"])
        markdown = render_report_markdown("报告", result)
        assert "## 章节分布（按考试方案）（局部报告）" in markdown
        assert "| 第一章组 | 第一章 | 100% | 2 | 1 |" in markdown
    finally:
        library.close()


def test_report_shortage_group_redistributes_and_records_deviation(m1_env, monkeypatch):
    library, course, _memory = _make_course(m1_env, "缺口补位课", [
        (1, [(1, "第一章甲", "第一章", ["简答题"])]),
        (2, [(2, "第二章甲", "第二章", ["简答题"]), (3, "第二章乙", "第二章", ["简答题"]),
             (4, "第二章丙", "第二章", ["简答题"])]),
    ])
    try:
        course = _confirm(library, course, _dist_plan(["第一章"], ["第二章"]))
        result, _created, _plan = _report(
            m1_env, library, course, top_n=4, monkeypatch=monkeypatch,
            ranking=_ranking([2]), keys=[1, 2, 3, 4],
        )
        dist = result["chapter_distribution"]
        assert [(g["target"], g["actual"]) for g in dist["groups"]] == [(2, 1), (2, 3)]
        assert len(result["points"]) == 4
        assert any("第一章组" in w and "供给不足" in w for w in result["warnings"])
        assert any("第二章组" in w and "承接" in w for w in result["warnings"])
        assert any(p["selection_source"] == "coverage_fill" for p in result["points"])
        assert dist["fill_count"] >= 1
    finally:
        library.close()


def test_report_exclusive_rule_truncates_point_types_after_merge(m1_env, monkeypatch):
    question_types = [
        PlanQuestionType(name="简答题", key="short", count=4, points_each=10),
        PlanQuestionType(name="选择题", key="choice", count=20, points_each=1),
    ]
    library, course, _memory = _make_course(m1_env, "互斥报告课", [
        (1, [(1, "第一章甲", "第一章", ["简答题", "选择题"]),
             (2, "第一章乙", "第一章", ["选择题"])]),
        (2, [(3, "第二章甲", "第二章", ["简答题"])]),
    ])
    try:
        course = _confirm(library, course, _dist_plan(["第一章"], ["第二章"], exclusive=True,
                                                      question_types=question_types))
        from lecture_analyzer.pipeline.review_types import course_allocation
        allocation = course_allocation(library, course)
        assert allocation is not None and allocation.owner == {1: "选择题", 3: "简答题"}
        # 模型给 K1 合并出两个题型（简答在前），但 owner 是选择题；K2 未获归属 → 取合并结果第一个方案题型
        ranking = _ranking([3, 1, 2], types={1: ["简答题", "选择题"], 2: ["简答题", "选择题"], 3: ["简答题"]})
        result, created, _plan = _report(
            m1_env, library, course, top_n=3, monkeypatch=monkeypatch, ranking=ranking, keys=[1, 2, 3],
        )
        by_key = {p["key"]: p for p in result["points"]}
        assert set(by_key) == {1, 2, 3}
        assert by_key[1]["types"] == ["选择题"]
        assert by_key[2]["types"] == ["简答题"] and len(by_key[2]["types"]) == 1
        assert by_key[3]["types"] == ["简答题"]
        markdown = render_report_markdown("报告", result)
        assert "可能题型：简答题" not in markdown or "选择题" in markdown
        # 速记输入也使用同一最终题型
        brief_calls = [call for provider in created for call in provider.calls
                       if call["schema"].__name__ == "ReportBrief"]
        assert brief_calls, "应调用速记模型"
        text = brief_calls[0]["parts"][0].text
        assert "[K1] 第一章甲｜选择题" in text
    finally:
        library.close()


def test_report_distribution_selection_uses_same_qualified_set(m1_env):
    """M9：补位/共识只收在所选讲次有出现记录的合格点（仅资料命中的点不进候选池）。"""
    from lecture_analyzer.knowledge import KPAppearance, KnowledgePoint

    def item(key, name, seq=None):
        appearances = (KPAppearance(lecture_id=1, seq=seq, note_index=1, role="first", minutes=5),) if seq else ()
        return KPScore(KnowledgePoint(key, name, "第一章", (), appearances), [], [])

    ctx = ReportContext(
        cfg=None, course=None, scoring=Scoring(ranked=[item(1, "甲", 1), item(2, "乙")], excluded=[]),
        evidence=Evidence(), statements=[], stats=[], top_n=2,
        rules=type("Rules", (), {"active": True, "groups": (
            type("G", (), {"label": "第一章组", "chapters": ("第一章",), "percent": 100.0})(),)})(),
        plan=ExamPlan(exam_form="闭卷"), scope_chapters=None, scope_local=False,
    )
    ctx.use_runs([ModelRun("m", ranking=[type("E", (), {"key": 2, "types": [], "evidence": []})(),
                                          type("E", (), {"key": 1, "types": [], "evidence": []})()])])
    assert [key for key, _ in ctx.consensus] == [1]
    assert ctx.chapter_distribution["fill_count"] == 0
