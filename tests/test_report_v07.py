"""v0.7 考前报告后端：共识截断、题型名次加权、考前速记、三种导出内容与纯净 Markdown。"""

import json
from types import SimpleNamespace

from lecture_analyzer.books import export_course, report_filename
from lecture_analyzer.exam_plans import ExamPlan, PlanQuestionType
from lecture_analyzer.knowledge import KPAppearance, KnowledgePoint
from lecture_analyzer.library import Library
from lecture_analyzer.pipeline.report import (
    ModelRun, RankedEntry, ReportContext, ReportPlan, assemble_report, build_plan, clean_briefs, clean_exam_plan,
    effective_top_n, generate_report, merge_point_types, plan_sections, save_report,
)
from lecture_analyzer.pipeline.report_render import plan_has_numbers, render_report_markdown
from lecture_analyzer.pipeline.review import EntryView
from lecture_analyzer.pipeline.scoring import KPScore, Scope, Scoring
from lecture_analyzer.reports import ReportStore
from lecture_analyzer.schemas import ReportBrief, ReportBriefItem

from .test_pipeline_run import _run
from .test_report import _fake_models, _prepare

# ---------- 工具 ----------


def _kp(key: int) -> KnowledgePoint:
    return KnowledgePoint(key, f"知识点{key}", "总论", (), (KPAppearance(1, 1, 1, "first", 10),))


def _ctx(keys, top_n: int = 15, types=("简答题",), plan: ExamPlan | None = None) -> ReportContext:
    """只含打分的报告上下文（不连书库、不调模型）：用来测共识、题型合并与拼装。"""
    items = []
    for key in keys:
        item = KPScore(_kp(key), [], [])
        item.types = list(types)
        items.append(item)
    return ReportContext(
        cfg=None, course=SimpleNamespace(name="药理学"), scoring=Scoring(items, []),  # type: ignore[arg-type]
        evidence=SimpleNamespace(views={}), statements=[], stats=[], plan=plan, top_n=top_n,
    )


def _entry(key: int, priority: int = 3, summary: str = "完整要点") -> EntryView:
    return EntryView(key=key, name=f"知识点{key}", aliases=(), norm_name=f"知识点{key}", priority=priority,
                     summary_md=summary, generated=True, reviewed=False, sources=[], quotes=[], examples=[])


def _ranks(keys) -> list[RankedEntry]:
    return [RankedEntry(key, "", ["简答题"], ["Q1"]) for key in keys]


def _assemble(ctx: ReportContext, entries: dict[int, EntryView]) -> dict:
    plan = ReportPlan(SimpleNamespace(name="药理学"), Scope(), ["claude"])  # type: ignore[arg-type]
    return assemble_report(ctx, plan, ctx.runs, entries, [])


def _point(rank: int, key: int, name: str, types: list[str], summary: str = "完整要点") -> dict:
    return {"rank": rank, "key": key, "name": name, "chapter": "总论", "priority": 3, "types": types,
            "summary_md": summary, "lectures": [1]}


def _result(points: list[dict], plan_table: list[dict], groups: list[dict], **extra) -> dict:
    result = {
        "version": 3, "course": "药理学", "generated_at": "2026-12-01T10:00:00",
        "models": [{"profile": "agy_gemini", "model": "gemini-4-neon", "error": "", "note": ""}],
        "scope": {"lectures": [], "materials": []},
        "warnings": ["gemini 没有给出排名：LLMError: 中转站断网"],
        "plan_form": "闭卷笔试", "plan_table": plan_table, "groups": groups, "points": points,
        "excluded": [], "answer_rules": [],
    }
    result.update(extra)
    return result


# ---------- 排名收敛 ----------


def test_report_keeps_only_top_n_points():
    """两个模型合计 19 个候选、top_n=15 时，报告只有 15 个考点（borda 本身仍返回并集）。"""
    keys = list(range(1, 20))
    ctx = _ctx(keys, top_n=15)
    ctx.use_runs([ModelRun("a", "m", _ranks(keys[:15])), ModelRun("b", "m", _ranks(keys[4:]))])
    assert len(ctx.consensus) == 15
    result = _assemble(ctx, {key: _entry(key) for key in keys})
    assert [point["key"] for point in result["points"]] == [key for key, _ in ctx.consensus]
    assert len(result["points"]) == 15


def test_question_types_are_rank_weighted_and_capped():
    """名次加权：模型排第二的通用小题型不能压过各自的首选；最多保留 2 个题型。"""
    # 旧行为按出现次数合并：选择题 2 票排第一，考点被归进选择题组
    merged = merge_point_types([["简答题", "选择题"], ["名词解释", "选择题"]])
    assert merged == ["简答题", "选择题"]

    # 单模型时保持它自己的首选顺序；给出更多题型时只留前 2 个
    assert merge_point_types([["论述题", "选择题"]]) == ["论述题", "选择题"]
    assert merge_point_types([["论述题", "选择题", "名词解释", "判断题"]]) == ["论述题", "选择题"]

    # 同分时保持首次出现的先后
    assert merge_point_types([["论述题", "选择题"], ["论述题", "名词解释"]]) == ["论述题", "选择题"]
    assert merge_point_types([[], []]) == []


def test_point_types_follow_rank_weight_when_assembling():
    plan = ExamPlan(question_types=[PlanQuestionType(name="选择题", count=40, points_each=1),
                                    PlanQuestionType(name="简答题", count=4, points_each=10),
                                    PlanQuestionType(name="名词解释", count=5, points_each=4)]).computed()
    ctx = _ctx([1], plan=plan)
    ctx.use_runs([ModelRun("a", "m", [RankedEntry(1, "", ["简答题", "选择题"], ["Q1"])]),
                  ModelRun("b", "m", [RankedEntry(1, "", ["名词解释", "选择题"], ["Q1"])])])
    result = _assemble(ctx, {1: _entry(1)})
    assert result["points"][0]["types"] == ["简答题", "选择题"]
    assert result["points"][0]["group"] == "简答题"


# ---------- 考前速记 ----------


def test_report_brief_is_written_and_costs_one_more_call(m1_env, monkeypatch):
    """速记提炼成功：考点写入 brief_md（复用 review 档案、记账到 report），磁盘导出仍是详细版。"""
    _prepare(m1_env, monkeypatch)
    ranking = {"ranking": [{"kp": "K1", "reason": "模拟题出了", "question_types": ["简答题"], "evidence": ["Q1"]}]}
    brief = {"items": [{"kp": "K1", "brief_md": "- **小于 75 mg**：抗血凝\n- **大剂量**：解热镇痛"}]}
    created = _fake_models(monkeypatch, {"KPRanking": [json.dumps(ranking, ensure_ascii=False)],
                                         "ReviewChapter": [json.dumps({"overview_md": "", "entries": [
                                             {"kp": "K1", "summary_md": "完整要点：小于 75 mg 抗血凝；大剂量解热镇痛",
                                              "sources": [], "emphasis": [], "examples": []}]},
                                             ensure_ascii=False)],
                                         "ReportBrief": [json.dumps(brief, ensure_ascii=False)]})
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        plan = build_plan(m1_env.cfg, library, course)
        result = generate_report(m1_env.cfg, library, plan, report=lambda _: None)
        _report_id, path = save_report(library, m1_env.cfg.data_dir, plan, result)
        report_calls = [row["calls"] for row in library.cost_summary(course) if row["step"] == "report"]

    point = result["points"][0]
    assert point["summary_md"] == "完整要点：小于 75 mg 抗血凝；大剂量解热镇痛"
    assert point["brief_md"].startswith("- **小于 75 mg**")
    # 速记复用 [steps] review 的档案与推理强度，用量记到步骤 report（排名 1 次 + 速记 1 次）
    [(provider, call)] = [(provider, call) for provider in created for call in provider.calls
                          if call["schema"].__name__ == "ReportBrief"]
    assert provider.profile.name == m1_env.cfg.steps["review"]
    assert call["effort"] == m1_env.cfg.effort_for_step("review")
    # 输入是「[K 编号] 名称｜首选题型｜星级」+ 完整要点
    assert call["parts"][0].text.startswith("## [K1] 阿司匹林的剂量分段｜简答题｜★★★")
    assert "完整要点：小于 75 mg 抗血凝" in call["parts"][0].text
    assert sum(report_calls) == 2
    assert "考前速记没能生成" not in "；".join(result["warnings"])
    # 书库磁盘上的 考前报告-*.md 存详细版：与页面默认视图、无参下载保持一致
    markdown = path.read_text(encoding="utf-8")
    assert "完整要点：小于 75 mg 抗血凝；大剂量解热镇痛" in markdown
    assert "- **小于 75 mg**：抗血凝" not in markdown and "考前速记" not in markdown


def test_report_brief_failure_keeps_report_and_falls_back(m1_env, monkeypatch):
    """速记提炼失败（这里是没配路由）：报告照常生成，写一条 warning，brief_md 留空，正文回退完整要点。"""
    _prepare(m1_env, monkeypatch)
    ranking = {"ranking": [{"kp": "K1", "reason": "模拟题出了", "question_types": ["简答题"], "evidence": ["Q1"]}]}
    _fake_models(monkeypatch, {"KPRanking": [json.dumps(ranking, ensure_ascii=False)],
                               "ReviewChapter": [json.dumps({"overview_md": "", "entries": [
                                   {"kp": "K1", "summary_md": "完整要点：小于 75 mg 抗血凝",
                                    "sources": [], "emphasis": [], "examples": []}]}, ensure_ascii=False)]})
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        plan = build_plan(m1_env.cfg, library, library.course_by_id(m1_env.course_id))
        result = generate_report(m1_env.cfg, library, plan, report=lambda _: None)
        _report_id, path = save_report(library, m1_env.cfg.data_dir, plan, result)

    assert result["points"][0]["brief_md"] == ""
    assert "考前速记没能生成，已保留完整要点" in result["warnings"]
    markdown = path.read_text(encoding="utf-8")
    assert "完整要点：小于 75 mg 抗血凝" in markdown
    assert render_report_markdown("考前报告", result, content="brief").count("完整要点：小于 75 mg") == 1
    assert "考前速记没能生成" not in markdown  # warning 不进导出


def test_clean_briefs_drops_unknown_kps_and_empty_text():
    """只接受输入里存在的 K 编号；空速记和重复编号都不写；引用编号去掉、标题压到 4 级。"""
    ctx = _ctx([1, 2])
    ctx.use_runs([ModelRun("a", "m", _ranks([1, 2]))])
    ctx.evidence = SimpleNamespace(views={"Q3": {}})  # type: ignore[assignment]
    entries = {1: _entry(1), 2: _entry(2)}
    output = ReportBrief(items=[
        ReportBriefItem(kp="K1", brief_md="### 一、剂量\n- **小剂量**抗血凝（Q3）"),
        ReportBriefItem(kp="K1", brief_md="- 重复的编号不覆盖"),
        ReportBriefItem(kp="K9", brief_md="- 输入里没有这个考点"),
        ReportBriefItem(kp="K2", brief_md="   "),
    ])
    briefs = clean_briefs(ctx, entries, output)
    assert set(briefs) == {1}
    assert briefs[1].startswith("#### 一、剂量") and "（Q3）" not in briefs[1]


# ---------- 三种导出内容 ----------


def test_export_content_modes_full_brief_and_both():
    """详细（默认）只写完整要点；速记版只写速记；合集版同一考点内速记在前、详细要点在后。"""
    point = _point(1, 1, "阿司匹林的剂量分段", ["简答题"], summary="完整要点：小于 75 mg 抗血凝")
    point["brief_md"] = "- **小剂量**：抗血凝"
    no_brief = _point(2, 2, "肝药酶诱导", ["简答题"], summary="第二点完整要点")
    result = _result([point, no_brief], [], [{"type": "简答题", "ranks": [1, 2], "candidates": 0,
                                              "assigned_elsewhere": 0}])

    full = render_report_markdown("考前报告", result)
    assert "完整要点：小于 75 mg 抗血凝" in full and "- **小剂量**：抗血凝" not in full
    assert "**考前速记**" not in full and "**详细要点**" not in full
    # 显式 full 与非法取值都按详细版处理，旧链接不受影响
    assert render_report_markdown("考前报告", result, content="full") == full
    assert render_report_markdown("考前报告", result, content="bad") == full

    brief = render_report_markdown("考前报告", result, content="brief")
    assert "- **小剂量**：抗血凝" in brief and "完整要点：小于 75 mg 抗血凝" not in brief
    assert "第二点完整要点" in brief  # 没有速记的考点回退完整要点
    assert "**考前速记**" not in brief

    both = render_report_markdown("考前报告", result, content="both")
    assert both.index("**考前速记**") < both.index("- **小剂量**：抗血凝") < both.index("**详细要点**")
    assert both.index("**详细要点**") < both.index("完整要点：小于 75 mg 抗血凝")
    # 没有速记的考点不写空的速记标签，只留详细要点
    assert both.count("**考前速记**") == 1 and both.count("**详细要点**") == 1
    assert "第二点完整要点" in both


def test_every_point_exports_its_own_full_summary():
    """每个考点的导出正文都是它自己的完整要点，不受其他考点影响。"""
    ctx = _ctx([1, 2])
    ctx.use_runs([ModelRun("a", "m", _ranks([1, 2]))])
    result = _assemble(ctx, {1: _entry(1, summary="第一点完整要点"), 2: _entry(2, summary="第二点完整要点")})
    assert [point["summary_md"] for point in result["points"]] == ["第一点完整要点", "第二点完整要点"]
    markdown = render_report_markdown("考前报告", result)
    assert "第一点完整要点" in markdown and "第二点完整要点" in markdown


def test_legacy_brief_md_in_old_json_is_not_mixed_into_full_export():
    """旧报告 JSON 里若还留着 brief_md，详细版（默认）导出仍只写 summary_md。"""
    point = _point(1, 1, "阿司匹林的剂量分段", ["简答题"], summary="完整要点：小于 75 mg 抗血凝")
    point["brief_md"] = "- **小于 75 mg**：抗血凝"
    result = _result([point],
                     [{"name": "简答题", "count": 4, "points_each": 10, "total_points": 40, "share": 1.0, "note": ""}],
                     [{"type": "简答题", "ranks": [1], "candidates": 0, "assigned_elsewhere": 0}])
    markdown = render_report_markdown("考前报告", result)
    assert "完整要点：小于 75 mg 抗血凝" in markdown
    assert "- **小于 75 mg**：抗血凝" not in markdown

# ---------- 考试方案与排版 ----------


def test_plan_has_numbers_needs_any_number():
    assert plan_has_numbers([{"name": "简答题", "count": 4, "points_each": 0, "total_points": 0, "share": 0}])
    assert plan_has_numbers([{"name": "简答题", "count": 0, "points_each": 0, "total_points": 0, "share": 0.4}])
    assert not plan_has_numbers([{"name": "简答题", "count": 0, "points_each": 0, "total_points": 0, "share": 0}])
    # 页面可能直接传 PlanQuestionType
    assert plan_has_numbers([PlanQuestionType(name="简答题", count=4, points_each=10)])


def test_plan_table_without_numbers_becomes_one_line():
    """全空分值的方案表压成一行，不画满屏「未提及」，方案备注（出处说明）也不写进导出。"""
    rows = [{"name": name, "count": 0, "points_each": 0, "total_points": 0, "share": 0,
             "note": "题数和分值课上未说，老师称课件里有说明"} for name in ("名词解释", "简答题", "填空题")]
    result = _result([_point(1, 1, "阿司匹林的剂量分段", ["简答题"])], rows,
                     [{"type": "简答题", "ranks": [1], "candidates": 0, "assigned_elsewhere": 0}])
    markdown = render_report_markdown("考前报告", result)
    assert "题型：名词解释、简答题、填空题（分值未公布）" in markdown
    assert "| 题型 |" not in markdown and "未提及" not in markdown
    assert "老师称课件里有说明" not in markdown


def test_plan_table_with_numbers_keeps_table_and_unique_notes():
    """有分值时保留表格；同一句备注在多行重复时只写一次。"""
    rows = [{"name": "简答题", "count": 4, "points_each": 10, "total_points": 40, "share": 0.4, "note": "8 题选做 4 题"},
            {"name": "填空题", "count": 10, "points_each": 2, "total_points": 20, "share": 0.2, "note": "8 题选做 4 题"}]
    result = _result([_point(1, 1, "阿司匹林的剂量分段", ["简答题"])], rows,
                     [{"type": "简答题", "ranks": [1], "candidates": 0, "assigned_elsewhere": 0}])
    markdown = render_report_markdown("考前报告", result)
    assert "| 题型 | 分值 | 说明 |" in markdown and "8 题选做 4 题" in markdown
    assert markdown.count("8 题选做 4 题") == 1


def test_blank_other_rows_are_dropped_when_generating_and_rendering():
    """空白「其他」行与它形成的空组：新生成时不进方案表和分组，旧报告渲染时过滤。"""
    plan = ExamPlan(question_types=[PlanQuestionType(name="其他"), PlanQuestionType(name="简答题", count=4),
                                    PlanQuestionType(name="其他")]).computed()
    sections = plan_sections(plan, [{"rank": 1, "key": 1, "types": ["简答题"]}], Scoring([], []))
    assert [row["name"] for row in sections["plan_table"]] == ["简答题"]
    assert [group["type"] for group in sections["groups"]] == ["简答题"]

    # 只有空白「其他」行的方案整体为空时按无方案处理（不虚增 top_n，也不建空组）
    assert clean_exam_plan(ExamPlan(question_types=[PlanQuestionType(name="其他")]).computed()) is None
    # 清理后没有题型、但还有考试范围等信息时保留方案：范围要交给排名模型，但不按题型分组、不放大 top_n
    scoped = clean_exam_plan(ExamPlan(exam_form="闭卷笔试", question_types=[PlanQuestionType(name="其他")]).computed())
    assert scoped is not None and scoped.question_types == [] and scoped.exam_form == "闭卷笔试"
    assert effective_top_n(15, scoped) == 15
    kept = clean_exam_plan(ExamPlan(question_types=[PlanQuestionType(name="其他"),
                                                    PlanQuestionType(name="简答题", count=4)]).computed())
    assert kept is not None and kept.type_names() == ["简答题"]

    # 旧报告：空白「其他」行和空组在渲染时过滤
    rows = [{"name": "其他", "count": 0, "points_each": 0, "total_points": 0, "share": 0, "note": ""},
            {"name": "简答题", "count": 4, "points_each": 10, "total_points": 40, "share": 1.0, "note": ""}]
    result = _result([_point(5, 7, "阿司匹林的剂量分段", ["简答题"])], rows,
                     [{"type": "其他", "ranks": []}, {"type": "简答题", "ranks": [5]}])
    markdown = render_report_markdown("考前报告", result)
    assert "## 其他" not in markdown and "| 其他 |" not in markdown
    # 组内从 1 重新编号；与组名相同的题型不再重复写
    assert "### 1. 阿司匹林的剂量分段 ★★★" in markdown and "### 5." not in markdown
    assert "可能题型：" not in markdown

    # 方案表只剩空白「其他」行时整段不写，不留一个空标题
    other_only = _result([_point(1, 7, "同型与异型乳酸发酵", ["其他"])],
                         [{"name": "其他", "count": 0, "points_each": 0, "total_points": 0, "share": 0, "note": ""}],
                         [{"type": "其他", "ranks": [1]}])
    text = render_report_markdown("考前报告", other_only)
    assert "题型与分值（考试方案）" not in text and "| 其他 |" not in text


def test_every_export_mode_has_no_model_name_warnings_quotes_or_evidence_ids():
    """三种导出都不带依据与过程信息：没有模型档案名、warnings、老师原话和引用编号，也不写空题型组。

    正文是总复习里的要点本身（保存进报告前已经去掉引用编号），排名的理由与证据不进导出。
    """
    point = _point(1, 1, "阿司匹林的剂量分段", ["简答题"], summary="小于 75 mg 抗血凝")
    point["brief_md"] = "- **小于 75 mg**：抗血凝"
    result = _result(
        [point],
        [{"name": "简答题", "count": 4, "points_each": 10, "total_points": 40, "share": 1.0, "note": ""},
         {"name": "名词解释", "count": 0, "points_each": 0, "total_points": 0, "share": 0, "note": ""}],
        [{"type": "名词解释", "ranks": [], "candidates": 0, "assigned_elsewhere": 0},
         {"type": "简答题", "ranks": [1], "candidates": 0, "assigned_elsewhere": 0}],
    )
    for content in ("full", "brief", "both"):
        markdown = render_report_markdown("考前报告", result, content=content)
        for text in ("agy_gemini", "gemini-4-neon", "LLMError", "中转站断网", "模型：", "注意：",
                     "星级与课程页、总复习相同", "模拟题出了", "理由"):
            assert text not in markdown
        assert "小于 75 mg" in markdown  # 详细版是完整要点，速记版是速记，两者都在
        assert "## 名词解释" not in markdown  # 空题型组只在网页上说明
        assert "生成时间：" not in markdown and "范围：" not in markdown


def test_export_course_rewrites_existing_report_markdown(m1_env):
    """export_course 按新版渲染规则重写磁盘上已有的 考前报告-*.md（文件名与 book.json 不变，正文用详细版）。"""
    _run(m1_env)
    rows = [{"name": "其他", "count": 0, "points_each": 0, "total_points": 0, "share": 0, "note": ""}]
    point = _point(1, 1, "阿司匹林的剂量分段", ["简答题"], summary="- **小剂量**：抗血凝")
    point["brief_md"] = "- 速记：小剂量抗血凝"
    result = _result([point], rows,
                     [{"type": "其他", "ranks": []}, {"type": "简答题", "ranks": [1]}])
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        report_id = ReportStore(library).add(course, "考前报告 2026-12-01 10:00", {}, result, ["agy_gemini"])
        stored = ReportStore(library).get(report_id)
        path = m1_env.cfg.data_dir / "books" / "药理学" / report_filename(stored)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("旧版导出｜模型：agy_gemini（gemini-4-neon）\n> 注意：LLMError: 中转站断网\n",
                        encoding="utf-8")
        export_course(library, m1_env.cfg.data_dir, course)

    markdown = path.read_text(encoding="utf-8")
    assert "旧版导出" not in markdown and "agy_gemini" not in markdown and "注意：" not in markdown
    assert "- **小剂量**：抗血凝" in markdown and "## 其他" not in markdown
    assert "速记：小剂量抗血凝" not in markdown  # 书库里的导出是详细版，速记只从页面下载
    book = json.loads((path.parent / "book.json").read_text(encoding="utf-8"))
    assert [set(item) for item in book["reports"]] == [{"id", "title", "created_at", "models", "file"}]
