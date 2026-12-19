"""考前报告的章节分布配额、补位、局部报告和互斥题型（阶段 D）。"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from lecture_analyzer.books import export_course
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.exam_plans import ExamPlan, ExamPlanStore, PlanChapterWeight, PlanQuestionType, PlanScope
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
                {"name": point[1], "summary_md": f"{point[1]}的要点", "slide_pages": [],
                 "segment_ids": [index], "minutes": 5, "question_types": list(point[3])}
                for index, point in enumerate(points, start=1)
            ],
        ), "fake", "fake-model")
        memory.apply(course, lecture.id, ResolvedIntegration(
            kps=[ResolvedKP(note_index=index, key=point[0], is_new=(point[4] if len(point) > 4 else True),
                            name=point[1], chapter=point[2], aliases=[], role="first", minutes=5)
                 for index, point in enumerate(points, start=1)],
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
        assert allocation is not None and allocation.owner == {1: "选择题", 2: "选择题", 3: "简答题"}
        # 模型给 K1 合并出两个题型（简答在前），但 owner 是选择题；K2 附录首选也进入唯一归属
        ranking = _ranking([3, 1, 2], types={1: ["简答题", "选择题"], 2: ["简答题", "选择题"], 3: ["简答题"]})
        result, created, _plan = _report(
            m1_env, library, course, top_n=3, monkeypatch=monkeypatch, ranking=ranking, keys=[1, 2, 3],
        )
        by_key = {p["key"]: p for p in result["points"]}
        assert set(by_key) == {1, 2, 3}
        assert by_key[1]["types"] == ["选择题"]
        assert by_key[2]["types"] == ["选择题"] and len(by_key[2]["types"]) == 1
        assert by_key[3]["types"] == ["简答题"]
        markdown = render_report_markdown("报告", result)
        assert "可能题型：简答题" not in markdown or "选择题" in markdown
        # 速记输入也使用同一最终题型
        brief_calls = [call for provider in created for call in provider.calls
                       if call["schema"].__name__ == "ReportBrief"]
        assert brief_calls, "应调用速记模型"
        text = brief_calls[0]["parts"][0].text
        assert "[K1] 第一章甲｜选择题" in text
        assert "[K2] 第一章乙｜选择题" in text
        # 同一 K 的章节题型标签也与报告/附录一致
        from lecture_analyzer.pipeline.review import review_book
        chapters = review_book(library, course)
        chapter_types = {entry.key: entry.question_types for chapter in chapters for entry in chapter.entries}
        assert chapter_types[1] == ["选择题"] and chapter_types[2] == ["选择题"] and chapter_types[3] == ["简答题"]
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


def test_report_full_scope_keeps_empty_rest_group_target_and_gap(m1_env, monkeypatch):
    """08：全课报告保留零供给 rest 组，按原权重出目标 2/2，实际 4/0 并显示缺口。"""
    library, course, memory = _make_course(m1_env, "空rest报告课", [
        (1, [(1, "第一章甲", "第一章", ["简答题"]), (2, "第一章乙", "第一章", ["简答题"]),
             (3, "第一章丙", "第一章", ["简答题"]), (4, "第一章丁", "第一章", ["简答题"])]),
    ])
    try:
        plan = ExamPlan(exam_form="闭卷", chapter_weights=[
            PlanChapterWeight(label="第一章组", chapter_range="", chapters=["第一章"], percent=50),
            PlanChapterWeight(label="第二章组", chapter_range="rest", percent=50),
        ])
        course = _confirm(library, course, plan)
        result, _created, plan = _report(
            m1_env, library, course, top_n=4, monkeypatch=monkeypatch,
            ranking=_ranking([1]), keys=[1, 2, 3, 4],
        )
        dist = result["chapter_distribution"]
        assert dist["is_local"] is False
        assert [(g["label"], g["target"], g["actual"]) for g in dist["groups"]] == [
            ("第一章组", 2, 4), ("第二章组", 2, 0)]
        assert any("第二章组" in warning and "实际 0" in warning for warning in result["warnings"])
        assert any("第一章组" in warning and "承接" in warning for warning in result["warnings"])
        assert len(result["points"]) == 4 and dist["fill_count"] == 3
        assert dist["groups"][0]["note"] == "承接其他组顺延补位 2 个"
        assert "供给不足" in dist["groups"][1]["note"]
        markdown = render_report_markdown("报告", result)
        assert "| 第二章组 | — | 50% | 2 | 0 |" in markdown
        assert "承接其他组顺延补位 2 个" in markdown and "供给不足" in markdown
        report_id, _path = save_report(library, m1_env.cfg.data_dir, plan, result)
        client = TestClient(create_app(m1_env.cfg), base_url=BASE)
        page = client.get(f"/reports/{report_id}").text
        assert "第二章组" in page and "章节分布（按考试方案）" in page
        assert "承接其他组顺延补位 2 个" in page and "供给不足" in page
        import io
        import re
        import zipfile
        docx = client.get(f"/reports/{report_id}/docx").content
        with zipfile.ZipFile(io.BytesIO(docx)) as archive:
            xml = archive.read("word/document.xml").decode("utf-8")
        text = re.sub(r"<[^>]+>", "", xml)
        assert "承接其他组顺延补位 2 个" in text and "供给不足" in text
    finally:
        library.close()


def test_report_overflow_fill_first_covers_unselected_chapters(m1_env, monkeypatch):
    """R5：顺延名额先覆盖尚未入选的章，再按候选顺序补满；uncovered 不应因顺延而退化。"""
    library, course, _memory = _make_course(m1_env, "顺延覆盖课", [
        (1, [(1, "第一章甲", "第一章", ["简答题"]), (2, "第一章乙", "第一章", ["简答题"]),
             (3, "第二章甲", "第二章", ["简答题"]), (4, "第三章甲", "第三章", ["简答题"])]),
    ])
    try:
        plan = ExamPlan(exam_form="闭卷", question_types=[PlanQuestionType(name="简答题", key="short",
                                                                           count=2, points_each=10)],
                        chapter_weights=[
                            PlanChapterWeight(label="全部章", chapter_range="1-3",
                                              chapters=["第一章", "第二章", "第三章"], percent=50),
                            PlanChapterWeight(label="空余组", chapter_range="rest", percent=50),
                        ])
        course = _confirm(library, course, plan)
        result, _created, _plan = _report(
            m1_env, library, course, top_n=4, monkeypatch=monkeypatch,
            ranking=_ranking([1]), keys=[1, 2, 3, 4],
        )
        assert [p["key"] for p in result["points"]][0] == 1
        dist = result["chapter_distribution"]
        assert [(g["target"], g["actual"]) for g in dist["groups"]] == [(2, 4), (2, 0)]
        assert dist["uncovered"] == []
        assert dist["groups"][0]["note"] == "承接其他组顺延补位 2 个"
        assert "供给不足" in dist["groups"][1]["note"]
    finally:
        library.close()


def test_report_distribution_preflight_rejects_empty_qualified_set_without_model_calls(m1_env, monkeypatch):
    """C：分布生效时排名前先按 M9 资格集过滤；为空直接提示调整范围，provider 与账单均 0。"""
    from lecture_analyzer.library import LibraryError
    from lecture_analyzer.pipeline.report import build_plan, generate_report

    library, course, memory = _make_course(m1_env, "零合格报告课", [
        (1, [(1, "唯一考点", "第一章", ["简答题"])]),
        (2, [(1, "唯一考点", "第一章", [], False), (2, "第二章考点", "第二章", ["简答题"])]),
    ])
    try:
        lecture2 = next(lecture for lecture in library.lectures(course) if lecture.seq == 2)
        memory.conn.execute(
            "INSERT INTO signal (lecture_id, type, knowledge_point, strength, quote, meaning, slide_pages,"
            " segment_ids, valid, match_method) VALUES (?, 'scope_exclude', ?, 3, '明确不考', '', '[]', '[1]', 1, 'exact')",
            (lecture2.id, "唯一考点"))
        signal_id = memory.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        kp_row = memory.conn.execute("SELECT id FROM knowledge_point WHERE course_id=? AND key=1",
                                     (course.id,)).fetchone()
        memory.conn.execute("INSERT INTO kp_signal (signal_id, kp_id) VALUES (?, ?)", (signal_id, kp_row["id"]))
        memory.conn.commit()
        course = _confirm(library, course, _dist_plan(["第一章"], ["第二章"]))
        created = _patch_models(monkeypatch, _ranking([1]), [1, 2])
        plan = build_plan(m1_env.cfg, library, course, lectures=[1], profiles=["claude"])
        import pytest
        with pytest.raises(LibraryError) as excinfo:
            generate_report(m1_env.cfg, library, plan, report=lambda _: None)
        assert "调整" in str(excinfo.value) and "范围" in str(excinfo.value)
        assert created == [] or all(not provider.calls for provider in created)
        calls = library.conn.execute("SELECT COUNT(*) FROM llm_call WHERE course_id = ?", (course.id,)).fetchone()[0]
        assert calls == 0
    finally:
        library.close()


def test_report_distribution_preflight_removes_unqualified_from_ranking_candidates(m1_env, monkeypatch):
    """C 非空：不合格点不作为普通候选发给模型，结果校验仍会丢弃它。"""
    from lecture_analyzer.pipeline.report import build_plan, generate_report

    library, course, memory = _make_course(m1_env, "资格过滤报告课", [
        (1, [(1, "被排除点", "第一章", ["简答题"]), (2, "合格点", "第一章", ["简答题"])]),
        (2, [(1, "被排除点", "第一章", [], False)]),
    ])
    try:
        lecture2 = next(lecture for lecture in library.lectures(course) if lecture.seq == 2)
        memory.conn.execute(
            "INSERT INTO signal (lecture_id, type, knowledge_point, strength, quote, meaning, slide_pages,"
            " segment_ids, valid, match_method) VALUES (?, 'scope_exclude', ?, 3, '明确不考', '', '[]', '[1]', 1, 'exact')",
            (lecture2.id, "被排除点"))
        signal_id = memory.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        kp_row = memory.conn.execute("SELECT id FROM knowledge_point WHERE course_id=? AND key=1",
                                     (course.id,)).fetchone()
        memory.conn.execute("INSERT INTO kp_signal (signal_id, kp_id) VALUES (?, ?)", (signal_id, kp_row["id"]))
        memory.conn.commit()
        plan = ExamPlan(exam_form="闭卷", chapter_weights=[
            PlanChapterWeight(label="第一章组", chapter_range="1-1", chapters=["第一章"], percent=50),
            PlanChapterWeight(label="空余组", chapter_range="rest", percent=50),
        ])
        course = _confirm(library, course, plan)
        result, created, _plan = _report(
            m1_env, library, course, lectures=[1], top_n=2, monkeypatch=monkeypatch,
            ranking=_ranking([1, 2]), keys=[1, 2],
        )
        ranking_calls = [call for provider in created for call in provider.calls
                         if call["schema"].__name__ == "KPRanking"]
        assert ranking_calls
        prompt = "\n".join(part.text for part in ranking_calls[0]["parts"])
        assert "[K1] 被排除点" not in prompt
        assert "[K2] 合格点" in prompt
        assert [point["key"] for point in result["points"]] == [2]
    finally:
        library.close()


def test_report_shortage_notes_dont_claim_unfilled_as_accepted(m1_env, monkeypatch):
    """F：供给不足时逐组只写缺口/承接；总承接=超出目标之和，未补足=Top N-实际选点数。"""
    library, course, _memory = _make_course(m1_env, "缺口说明课", [
        (1, [(1, "第一章甲", "第一章", ["简答题"])]),
        (2, [(2, "第二章甲", "第二章", ["简答题"])]),
    ])
    try:
        course = _confirm(library, course, _dist_plan(["第一章"], ["第二章"]))
        result, _created, plan = _report(
            m1_env, library, course, top_n=6, monkeypatch=monkeypatch,
            ranking=_ranking([1]), keys=[1, 2],
        )
        dist = result["chapter_distribution"]
        assert [(g["target"], g["actual"]) for g in dist["groups"]] == [(3, 1), (3, 1)]
        assert dist["groups"][0]["gap"] == 2 and dist["groups"][1]["gap"] == 2
        assert dist["groups"][0]["accepted"] == 0 and dist["groups"][1]["accepted"] == 0
        assert dist["accepted"] == 0 and dist["unfilled"] == 4
        for group in dist["groups"]:
            assert "缺口 2 个" in group["note"] and "已顺延" not in group["note"]
        assert not any("已顺延" in warning for warning in result["warnings"])
        assert any("承接 0 个、未补足 4 个" in warning for warning in result["warnings"])
        markdown = render_report_markdown("报告", result)
        assert "承接 0 个、未补足 4 个" in markdown and "已顺延" not in markdown
        report_id, _path = save_report(library, m1_env.cfg.data_dir, plan, result)
        page = TestClient(create_app(m1_env.cfg), base_url=BASE).get(f"/reports/{report_id}").text
        assert "承接 0 个、未补足 4 个" in page and "已顺延" not in page
    finally:
        library.close()


def test_report_local_shortage_note_and_summary(m1_env, monkeypatch):
    """F 局部报告：只剩一组时缺口如实记录，不写成已顺延；未补足=Top N-实际点数。"""
    library, course, _memory = _make_course(m1_env, "局缺口报告课", [
        (1, [(1, "第一章甲", "第一章", ["简答题"])]),
        (2, [(2, "第二章甲", "第二章", ["简答题"])]),
    ])
    try:
        course = _confirm(library, course, _dist_plan(["第一章"], ["第二章"]))
        result, _created, _plan = _report(
            m1_env, library, course, lectures=[1], top_n=3, monkeypatch=monkeypatch,
            ranking=_ranking([1]), keys=[1, 2],
        )
        dist = result["chapter_distribution"]
        assert [(g["target"], g["actual"]) for g in dist["groups"]] == [(3, 1)]
        assert dist["groups"][0]["gap"] == 2 and dist["groups"][0]["accepted"] == 0
        assert dist["accepted"] == 0 and dist["unfilled"] == 2
        assert "缺口 2 个" in dist["groups"][0]["note"] and "已顺延" not in dist["groups"][0]["note"]
        markdown = render_report_markdown("报告", result)
        assert "承接 0 个、未补足 2 个" in markdown and "已顺延" not in markdown
    finally:
        library.close()


def test_report_local_scope_excludes_point_excluded_in_other_lecture(m1_env, monkeypatch):
    """07：局部报告资格还要满足全课最终星级 > 0；别的讲明确不考的点不能当补位。"""
    library, course, memory = _make_course(m1_env, "跨讲排除报告课", [
        (1, [(1, "跨讲排除点", "第二章", []), (2, "第一章点", "第一章", [])]),
        (2, [(1, "跨讲排除点", "第二章", [], False)]),
    ])
    try:
        lecture2 = next(lecture for lecture in library.lectures(course) if lecture.seq == 2)
        memory.conn.execute(
            "INSERT INTO signal (lecture_id, type, knowledge_point, strength, quote, meaning, slide_pages,"
            " segment_ids, valid, match_method) VALUES (?, 'scope_exclude', ?, 3, '明确不考', '', '[]', '[1]', 1, 'exact')",
            (lecture2.id, "跨讲排除点"))
        signal_id = memory.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        kp_row = memory.conn.execute("SELECT id FROM knowledge_point WHERE course_id=? AND key=1",
                                     (course.id,)).fetchone()
        memory.conn.execute("INSERT INTO kp_signal (signal_id, kp_id) VALUES (?, ?)", (signal_id, kp_row["id"]))
        memory.conn.commit()
        course = _confirm(library, course, _dist_plan(["第一章"], ["第二章"]))
        result, _created, _plan = _report(
            m1_env, library, course, lectures=[1], top_n=2, monkeypatch=monkeypatch,
            ranking=_ranking([1, 2]), keys=[1, 2],
        )
        assert [p["key"] for p in result["points"]] == [2]
        dist = result["chapter_distribution"]
        assert [(g["label"], g["target"], g["actual"]) for g in dist["groups"]] == [
            ("第一章组", 1, 1), ("第二章组", 1, 0)]
        assert any("第二章组" in warning and "实际 0" in warning for warning in result["warnings"])
    finally:
        library.close()


def test_paused_rules_not_in_report_ranking_prompt(m1_env, monkeypatch):
    """05：暂停（未确认）规则不进入排名提示词，原 focus 文本保留。"""
    library, course, _memory = _make_course(m1_env, "暂停规则报告课", [
        (1, [(1, "第一章甲", "第一章", ["简答题"]), (2, "第二章甲", "第二章", ["简答题"])]),
    ])
    try:
        base = _dist_plan(["第一章"], ["第二章"])
        base = base.model_copy(update={"scope": [PlanScope(kind="focus", text="保留的重点文本")]})
        course = _confirm(library, course, base)
        store = ExamPlanStore(library)
        store.save_edit(course, base.model_copy(update={"chapter_weights": [
            PlanChapterWeight(label="第一章组", chapter_range="", chapters=["第一章"], percent=60),
            PlanChapterWeight(label="第二章组", chapter_range="", chapters=["第二章"], percent=40),
        ]}))
        _result, created, _plan = _report(
            m1_env, library, course, top_n=2, monkeypatch=monkeypatch,
            ranking=_ranking([1, 2]), keys=[1, 2],
        )
        systems = [call["system"] for provider in created for call in provider.calls
                   if call["schema"].__name__ == "KPRanking"]
        assert systems and "保留的重点文本" in systems[0]
        assert "章节分值分布" not in systems[0] and "出题约束" not in systems[0] and "60%" not in systems[0]
    finally:
        library.close()


def test_web_download_and_disk_export_share_review_allocation_even_before_records(m1_env):
    """10：网页下载与磁盘导出同一构书入口；首次生成前规则课也有诊断，无规则课程旧结构不变。"""
    library, course, _memory = _make_course(m1_env, "网页导出诊断课", [
        (1, [(1, "第一章甲", "第一章", ["简答题"]), (2, "第二章甲", "第二章", ["简答题"])]),
    ])
    try:
        course = _confirm(library, course, _dist_plan(["第一章"], ["第二章"]))
        client = TestClient(create_app(m1_env.cfg), base_url=BASE)
        web = client.get(f"/api/courses/{course.id}?download=1").json()
        export_course(library, m1_env.cfg.data_dir, course)
        disk = json.loads((m1_env.cfg.data_dir / "books" / course.name / "book.json").read_text(encoding="utf-8"))
        assert "review_allocation" in web and web["review_allocation"] == disk["review_allocation"]
        assert "review_by_type" not in web and "review_by_type" not in disk
        assert web["review_allocation"]["groups"][0]["target"] == 1
        assert web["review_allocation"]["pending_classify"] == []
    finally:
        library.close()


def _evidence_number_course(m1_env):
    """跨讲排除点 K1 在所选第 1 讲有原话，但全课星级为 0；K2/K3 合格。"""
    library, course, memory = _make_course(m1_env, "证据编号课", [
        (1, [(1, "跨讲排除点", "第一章", ["简答题"]), (2, "合格点二", "第一章", ["简答题"]),
             (3, "合格点三", "第一章", ["简答题"])]),
        (2, [(1, "跨讲排除点", "第一章", [], False)]),
    ])
    lecture1 = next(lecture for lecture in library.lectures(course) if lecture.seq == 1)
    lecture2 = next(lecture for lecture in library.lectures(course) if lecture.seq == 2)

    def add_signal(lecture, key, name, kind, quote):
        memory.conn.execute(
            "INSERT INTO signal (lecture_id, type, knowledge_point, strength, quote, meaning, slide_pages,"
            " segment_ids, valid, match_method) VALUES (?, ?, ?, 3, ?, '', '[]', '[1]', 1, 'exact')",
            (lecture.id, kind, name, quote))
        signal_id = memory.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        kp_id = memory.conn.execute("SELECT id FROM knowledge_point WHERE course_id=? AND key=?",
                                    (course.id, key)).fetchone()[0]
        memory.conn.execute("INSERT INTO kp_signal (signal_id, kp_id) VALUES (?, ?)", (signal_id, kp_id))

    add_signal(lecture1, 1, "跨讲排除点", "emphasis", "原话K1")
    add_signal(lecture1, 2, "合格点二", "emphasis", "原话K2")
    add_signal(lecture1, 3, "合格点三", "emphasis", "原话K3")
    add_signal(lecture2, 1, "跨讲排除点", "scope_exclude", "不考K1")
    memory.conn.commit()
    plan = ExamPlan(exam_form="闭卷", question_types=[
        PlanQuestionType(name="简答题", key="short", count=0, points_each=0),
    ], chapter_weights=[
        PlanChapterWeight(label="全章组", chapter_range="1-1", chapters=["第一章"], percent=50),
        PlanChapterWeight(label="其余章节", chapter_range="rest", percent=50),
    ])
    return library, _confirm(library, course, plan), memory


def test_distribution_ranking_evidence_preserves_original_numbers_and_views(m1_env):
    """Q1：排名证据按合格点过滤，但保留 ctx.evidence 的原编号与原内容的对应。"""
    library, course, _memory = _evidence_number_course(m1_env)
    try:
        plan = build_plan(m1_env.cfg, library, course, lectures=[1], profiles=["claude"])
        ctx = report_module.prepare_context(m1_env.cfg, library, plan)
        assert ctx.ranking_evidence is not None and ctx.ranking_evidence.views
        for number, view in ctx.ranking_evidence.views.items():
            assert number in ctx.evidence.views
            assert ctx.evidence.views[number] == view
        # 不合格的 K1 的原话编号不再属于排名证据，合格点保留自己的原编号
        assert ctx.evidence.of(1) and ctx.evidence.of(2)
        assert not (set(ctx.evidence.of(1)) & set(ctx.ranking_evidence.views))
        for key in (2, 3):
            assert ctx.ranking_evidence.of(key) == ctx.evidence.of(key)
    finally:
        library.close()


def test_distribution_ranking_citations_resolve_to_filtered_evidence_without_foreign(m1_env, monkeypatch):
    """Q1：模拟 provider 引用排名提示里看到的编号，报告校验要按同一编号解析，foreign/demoted 为 0。"""
    import re
    from lecture_analyzer.pipeline import review as review_module

    library, course, _memory = _evidence_number_course(m1_env)
    review = {"overview_md": "", "entries": [
        {"kp": f"K{key}", "summary_md": f"要点{key}", "sources": [], "emphasis": [], "examples": []}
        for key in (2, 3)
    ]}
    brief = {"items": [{"kp": f"K{key}", "brief_md": f"- 速记{key}"} for key in (2, 3)]}
    routes = {
        "KPRanking": [json.dumps(_ranking([2]), ensure_ascii=False)],
        "ReviewChapter": [json.dumps(review, ensure_ascii=False)],
        "ReportBrief": [json.dumps(brief, ensure_ascii=False)],
    }

    class DynamicProvider(RoutingProvider):
        def _complete(self, parts, *, system, schema, effort, max_tokens):
            if schema is not None and schema.__name__ == "KPRanking":
                text = "\n".join(getattr(part, "text", str(part)) for part in parts)
                evidence_ids = []
                for line in text.splitlines():
                    match = re.match(r"\[Q(\d+)\]\s+(\S+)\s+·", line)
                    if match and "K2" in match.group(2).split("、"):
                        evidence_ids.append(f"Q{match.group(1)}")
                assert evidence_ids
                self.routes["KPRanking"] = [json.dumps({"ranking": [
                    {"kp": "K2", "reason": "模型判断", "question_types": [], "evidence": [evidence_ids[0]]},
                ]}, ensure_ascii=False)]
            return super()._complete(parts, system=system, schema=schema, effort=effort, max_tokens=max_tokens)

    def provider(profile):
        return DynamicProvider(routes, profile.model_copy(update={"model": "fake-model"}))

    monkeypatch.setattr(report_module, "create_provider", provider)
    monkeypatch.setattr(review_module, "create_provider", provider)
    captured = []
    original_resolve = report_module.resolve_ranking

    def resolve(output, valid_keys, top_n, *, evidence, plan=None, stats=None):
        entries = original_resolve(output, valid_keys, top_n, evidence=evidence, plan=plan, stats=stats)
        captured.append((entries, evidence, dict(stats or {})))
        return entries

    monkeypatch.setattr(report_module, "resolve_ranking", resolve)
    try:
        plan = build_plan(m1_env.cfg, library, course, lectures=[1], profiles=["claude"])
        result = generate_report(m1_env.cfg, library, plan, report=lambda _: None)
        assert len(captured) == 1
        entries, evidence, stats = captured[0]
        assert stats["foreign"] == 0 and stats["demoted"] == 0
        assert entries[0].key == 2 and len(entries[0].evidence) == 1
        evidence_id = entries[0].evidence[0]
        assert evidence.views[evidence_id]["quote"] == "原话K2"
        assert not any("没给出有效证据" in warning or "不属于所引用的知识点" in warning
                       for warning in result["warnings"])
        assert [point["key"] for point in result["points"]] == [2, 3]
    finally:
        library.close()


def test_report_distribution_keeps_explicit_excluded_in_all_outputs(m1_env, monkeypatch):
    """P2：排名候选过滤不抹掉报告输出用的明确不考清单；四处导出都保留 K1。"""
    import io
    import zipfile

    library, course, memory = _make_course(m1_env, "排除清单报告课", [
        (1, [(1, "明确不考点", "第一章", ["简答题"]), (2, "合格点甲", "第一章", ["简答题"]),
             (3, "合格点乙", "第一章", ["简答题"])]),
    ])
    try:
        lecture = library.lectures(course)[0]
        memory.conn.execute(
            "INSERT INTO signal (lecture_id, type, knowledge_point, strength, quote, meaning, slide_pages,"
            " segment_ids, valid, match_method) VALUES (?, 'scope_exclude', ?, 3, '明确不考', '', '[]', '[1]', 1, 'exact')",
            (lecture.id, "明确不考点"))
        signal_id = memory.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        kp_id = memory.conn.execute("SELECT id FROM knowledge_point WHERE course_id=? AND key=1",
                                    (course.id,)).fetchone()[0]
        memory.conn.execute("INSERT INTO kp_signal (signal_id, kp_id) VALUES (?, ?)", (signal_id, kp_id))
        memory.conn.commit()
        plan = ExamPlan(exam_form="闭卷", chapter_weights=[
            PlanChapterWeight(label="全章组", chapter_range="1-1", chapters=["第一章"], percent=50),
            PlanChapterWeight(label="其余章节", chapter_range="rest", percent=50),
        ])
        course = _confirm(library, course, plan)
        result, created, built = _report(
            m1_env, library, course, top_n=2, monkeypatch=monkeypatch,
            ranking=_ranking([2, 3]), keys=[1, 2, 3],
        )
        assert [point["key"] for point in result["points"]] == [2, 3]
        assert [(item["key"], item["name"]) for item in result["excluded"]] == [(1, "明确不考点")]
        ranking_calls = [call for provider in created for call in provider.calls
                         if call["schema"].__name__ == "KPRanking"]
        assert ranking_calls
        prompt = "\n".join(part.text for part in ranking_calls[0]["parts"])
        assert "[K1] 明确不考点" not in prompt and "[K2] 合格点甲" in prompt
        full = render_report_markdown("报告", result)
        combined = render_report_markdown("报告", result, content="both")
        for text in (full, combined):
            assert "## 不考的知识点" in text and "明确不考点" in text
        report_id, path = save_report(library, m1_env.cfg.data_dir, built, result)
        disk = path.read_text(encoding="utf-8")
        assert "## 不考的知识点" in disk and "明确不考点" in disk
        client = TestClient(create_app(m1_env.cfg), base_url=BASE)
        page = client.get(f"/reports/{report_id}").text
        assert "不考的知识点" in page and "明确不考点" in page
        docx = client.get(f"/reports/{report_id}/docx").content
        with zipfile.ZipFile(io.BytesIO(docx)) as archive:
            xml = archive.read("word/document.xml").decode("utf-8")
        assert "不考的知识点" in xml and "明确不考点" in xml
    finally:
        library.close()


def test_local_report_empty_type_excludes_unqualified_points_from_candidates(m1_env, monkeypatch):
    """N2：局部报告的空题型不把全课已排除、未参加排名的点算成落榜候选。"""
    library, course, memory = _make_course(m1_env, "局部空题型报告课", [
        (1, [(1, "不合格简答", "第一章", ["简答题"]), (2, "选择甲", "第一章", ["选择题"]),
             (3, "选择乙", "第二章", ["选择题"])]),
        (2, [(1, "不合格简答", "第一章", [], False)]),
    ])
    try:
        lecture2 = next(lecture for lecture in library.lectures(course) if lecture.seq == 2)
        memory.conn.execute(
            "INSERT INTO signal (lecture_id, type, knowledge_point, strength, quote, meaning, slide_pages,"
            " segment_ids, valid, match_method) VALUES (?, 'scope_exclude', ?, 3, '明确不考', '', '[]', '[1]', 1, 'exact')",
            (lecture2.id, "不合格简答"))
        signal_id = memory.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        kp_id = memory.conn.execute("SELECT id FROM knowledge_point WHERE course_id=? AND key=1",
                                    (course.id,)).fetchone()[0]
        memory.conn.execute("INSERT INTO kp_signal (signal_id, kp_id) VALUES (?, ?)", (signal_id, kp_id))
        memory.conn.commit()
        plan = ExamPlan(exam_form="闭卷", question_types=[
            PlanQuestionType(name="简答题", key="short", count=0, points_each=0),
            PlanQuestionType(name="选择题", key="choice", count=0, points_each=0),
        ], chapter_weights=[
            PlanChapterWeight(label="第一章组", chapter_range="", chapters=["第一章"], percent=50),
            PlanChapterWeight(label="第二章组", chapter_range="", chapters=["第二章"], percent=50),
        ], single_type_per_kp=True)
        course = _confirm(library, course, plan)
        result, _created, built = _report(
            m1_env, library, course, lectures=[1], monkeypatch=monkeypatch,
            ranking=_ranking([2, 3]), keys=[1, 2, 3],
        )
        assert [point["key"] for point in result["points"]] == [2, 3]
        sections = {group["type"]: group for group in result["groups"]}
        assert sections["简答题"]["candidates"] == 0
        assert sections["简答题"]["assigned_elsewhere"] == 0
        report_id, _path = save_report(library, m1_env.cfg.data_dir, built, result)
        page = TestClient(create_app(m1_env.cfg), base_url=BASE).get(f"/reports/{report_id}").text
        assert "所选范围内没有符合条件的候选" in page
        assert "可以在总复习里查看" not in page
        assert "适合这种题型" not in page
        # 全课报告仍把明确不考的 K1 列入排除清单，且不被算作落榜候选
        full, _created2, full_plan = _report(
            m1_env, library, course, monkeypatch=monkeypatch,
            ranking=_ranking([2, 3]), keys=[1, 2, 3],
        )
        assert any(item["key"] == 1 for item in full["excluded"])
        full_sections = {group["type"]: group for group in full["groups"]}
        assert full_sections["简答题"]["candidates"] == 0
        full_id, _path2 = save_report(library, m1_env.cfg.data_dir, full_plan, full)
        full_page = TestClient(create_app(m1_env.cfg), base_url=BASE).get(f"/reports/{full_id}").text
        assert "所选范围内没有符合条件的候选" in full_page and "不合格简答" in full_page
    finally:
        library.close()
