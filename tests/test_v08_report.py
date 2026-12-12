"""下一版 WP-B：考前报告（P1–P3）。

覆盖：
- 旧笔记回退正文的讲次前缀 `**第2讲**：` 在页面与导出都去掉（代码块不动）；
- 旧报告 JSON 里断层的 rank（1、8、12、13、16）在页面与导出连续编号为 1–5；
- `assemble_report` 遇到缺条目的共识项也生成连续 rank；
- 导出不再写「生成时间：」「范围：」；
- 页面顶部不再重复「范围：」，进度分母与考点数不一致时写「共 N 个考点」；
- 无题型分组的报告补齐侧栏考点目录；
- 折叠标题的「点开查看」带 no-print；默认视图是完整要点（旧 JSON 里残留的简写版本只在速记版里出现）；
- 考前速记的提示词不含易错条目与「必留一条」槽位；
- 「其他」脏方案（下拉框已改、名称没改）在导出、打分与分组里还原成正式题型，空题型组不进导出。
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import unquote

from lecture_analyzer import schemas
from lecture_analyzer.config import ScoringConfig
from lecture_analyzer.docx_render import DOCX_MIME
from lecture_analyzer.exam_plans import ExamPlanStore
from lecture_analyzer.library import Library
from lecture_analyzer.pipeline.report import ModelRun, assemble_report, clean_exam_plan, plan_sections
from lecture_analyzer.pipeline.report_render import render_report_markdown
from lecture_analyzer.pipeline.scoring import score_course
from lecture_analyzer.reports import ReportStore
from lecture_analyzer.textnorm import strip_lecture_prefix

from .test_pipeline_run import _run
from .test_report_v07 import _assemble, _ctx, _entry, _point, _ranks, _result
from .test_review_types import _course_with_points
from .test_docx_render import docx_text
from .test_v08_review import _genome_plan
from .test_web_analysis import _client

PROMPTS = Path(__file__).resolve().parents[1] / "src" / "lecture_analyzer" / "prompts"
KP_NAME = "阿司匹林的剂量分段"


# ---------- P1：讲次前缀清洗与连续编号 ----------


def test_strip_lecture_prefix_removes_only_lecture_marks():
    """只去掉行首的 `**第N讲**：` 讲次前缀；正文中间提讲次、代码块里的内容都不动。"""
    assert strip_lecture_prefix("**第2讲**：1. **底物消耗速率**：略") == "1. **底物消耗速率**：略"
    assert strip_lecture_prefix("第一段\n**第12讲**：1. 要点") == "第一段\n1. 要点"
    assert strip_lecture_prefix("正文里的第2讲不算前缀") == "正文里的第2讲不算前缀"
    assert strip_lecture_prefix("```\n**第2讲**：代码\n```") == "```\n**第2讲**：代码\n```"


def _old_report_result() -> dict:
    """发酵学旧报告的样子：rank 断层 1、8、12、13、16，正文带着 `**第2讲**：` 前缀。"""
    ranks = [1, 8, 12, 13, 16]
    points = [{"rank": rank, "key": rank, "name": f"考点{rank}", "chapter": "总论", "priority": 2,
               "types": ["简答题"], "summary_md": "完整要点", "lectures": [1]}
              for rank in ranks]
    points[0]["summary_md"] = "**第2讲**：1. **底物消耗速率**：按 Monod 方程\n2. **细胞得率**：按碳源折算"
    return {"version": 2, "course": "发酵学", "generated_at": "2026-11-09T16:48:02",
            "models": [{"profile": "agy_gemini", "model": "gemini-4-neon", "error": "", "note": ""}],
            "scope": {"lectures": [], "materials": []}, "warnings": [],
            "points": points, "excluded": []}


def _seed_report(env, result: dict) -> int:
    with Library(env.cfg.data_dir / "lecture.db") as library:
        return ReportStore(library).add(library.course_by_id(env.course_id), "考前报告", {}, result, ["fake"])


def test_old_report_is_numbered_continuously_on_page_and_export(m1_env):
    """旧报告的断层 rank 与讲次前缀：页面与导出都按显示顺序连续编号 1–5，正文正常渲染有序列表。"""
    _run(m1_env)
    report_id = _seed_report(m1_env, _old_report_result())
    client = _client(m1_env)
    page = client.get(f"/reports/{report_id}").text

    for number in range(1, 6):
        assert f'{number}. <a class="kp-link"' in page
    assert '13. <a class="kp-link"' not in page and '16. <a class="kp-link"' not in page
    assert "**第2讲**" not in page and "第2讲**" not in page
    # 去掉前缀后「1. 2.」被当成有序列表：说明旧笔记回退正文不再破版
    assert "<li><strong>底物消耗速率</strong>" in page

    markdown = client.get(f"/reports/{report_id}/markdown").text
    for number in range(1, 6):
        assert f"## {number}. 考点" in markdown
    assert "## 8." not in markdown and "## 13." not in markdown and "## 16." not in markdown
    assert "**第2讲**" not in markdown and "1. **底物消耗速率**" in markdown


def test_assemble_report_numbers_points_without_gaps():
    """共识项缺条目时先生成连续 rank：旧数据里 rank 从 1 直接跳到 13 的问题不再出现。"""
    ctx = _ctx([1, 2, 3])
    ctx.use_runs([ModelRun("a", "m", _ranks([1, 2, 3]))])
    result = _assemble(ctx, {1: _entry(1), 3: _entry(3)})
    assert [point["key"] for point in result["points"]] == [1, 3]
    assert [point["rank"] for point in result["points"]] == [1, 2]


# ---------- P2：导出与页面的依据清洗、进度口径、目录与轻提示 ----------


def test_report_export_has_no_generated_time_or_scope():
    """导出开头只有标题：生成时间与范围属于依据，一律不写；详细版不混进速记。"""
    result = _old_report_result()
    result["points"][0]["brief_md"] = "- **核心区别**：同型产乳酸"
    result["points"][0]["summary_md"] = "完整要点：同型产乳酸、异型产乙醇"
    markdown = render_report_markdown("考前报告", result)
    assert markdown.splitlines()[0] == "# 发酵学 · 考前报告"
    assert "生成时间：" not in markdown and "范围：" not in markdown
    assert markdown.count("完整要点：同型产乳酸、异型产乙醇") == 1
    assert "- **核心区别**：同型产乳酸" not in markdown


def test_legacy_report_exports_fall_back_to_summary_in_every_mode(m1_env):
    """旧报告（没有 brief_md）请求速记版或合集版也回退完整要点，不出现空的「考前速记」标签。"""
    _run(m1_env)
    result = _old_report_result()
    result["points"][0]["summary_md"] = "完整要点：同型产乳酸"
    report_id = _seed_report(m1_env, result)
    client = _client(m1_env)
    for content in ("full", "brief", "both"):
        response = client.get(f"/reports/{report_id}/markdown?content={content}")
        assert "完整要点：同型产乳酸" in response.text
        assert "**考前速记**" not in response.text and "**详细要点**" not in response.text
        # 没有速记的旧报告不改文件名：不凭空多出一个 -速记.md
        assert "-速记" not in unquote(response.headers["content-disposition"])


def test_report_docx_route_three_contents_with_formulas_and_no_evidence(m1_env):
    """考前报告 Word 导出：详细 / 速记 / 速记 + 详细三档都合法，公式转可读文本，零依据零 $。"""
    _run(m1_env)
    result = _old_report_result()
    result["points"][0]["summary_md"] = "完整要点：浓度 $10^{-3}$ mol/L 时同型产乳酸"
    result["points"][0]["brief_md"] = "- **阈值**：$10^{-3}$ mol/L"
    report_id = _seed_report(m1_env, result)
    client = _client(m1_env)

    def download(query: str = "") -> tuple[str, str]:
        response = client.get(f"/reports/{report_id}/docx{query}")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith(DOCX_MIME)
        name = unquote(response.headers["content-disposition"]).rsplit("''", 1)[1]
        return docx_text(response.content), name

    full, name_full = download()
    assert name_full.endswith(".docx") and "-速记" not in name_full
    assert "完整要点：浓度 10⁻³ mol/L 时同型产乳酸" in full and "考前速记" not in full
    assert "生成时间" not in full and "范围" not in full and "这个期末一定会考" not in full
    assert "$" not in full

    brief, name_brief = download("?content=brief")
    assert name_brief == name_full.removesuffix(".docx") + "-速记.docx"
    assert "阈值：10⁻³ mol/L" in brief and "完整要点：" not in brief

    both, name_both = download("?content=both")
    assert name_both == name_full.removesuffix(".docx") + "-速记与详细.docx"
    assert both.index("考前速记") < both.index("阈值：10⁻³ mol/L") < both.index("详细要点") < both.index("完整要点：")

    # 非法取值按详细版
    fallback, name_fallback = download("?content=bogus")
    assert name_fallback == name_full and fallback == full


def test_legacy_report_docx_falls_back_and_keeps_name(m1_env):
    """没有速记的旧报告：Word 三档都回退完整要点，文件名不凭空多出「-速记」。"""
    _run(m1_env)
    result = _old_report_result()
    result["points"][0]["summary_md"] = "完整要点：同型产乳酸"
    report_id = _seed_report(m1_env, result)
    client = _client(m1_env)
    for content in ("full", "brief", "both"):
        response = client.get(f"/reports/{report_id}/docx?content={content}")
        assert response.status_code == 200
        text = docx_text(response.content)
        assert "完整要点：同型产乳酸" in text and "考前速记" not in text and "详细要点" not in text
        assert "-速记" not in unquote(response.headers["content-disposition"])


def test_report_page_drops_scope_line_and_keeps_progress_honest(m1_env):
    """页面不再重复「范围：」；5 个考点只有 1 个能在当前课程记忆里对上时写「共 5 个考点」，不写 0/1。"""
    _run(m1_env)
    result = _old_report_result()
    result["points"][0]["key"] = 1
    result["points"][0]["name"] = KP_NAME
    report_id = _seed_report(m1_env, result)
    page = _client(m1_env).get(f"/reports/{report_id}").text

    assert "范围：" not in page
    assert "0/1 个考点" not in page
    assert "共 5 个考点" in page and "去总复习" in page


def test_ungrouped_report_has_sidebar_toc_and_light_hints(m1_env):
    """无题型分组的报告也有考点目录，顶部只有「排列说明」与一行无速记提示；折叠标题的「点开查看」不打印。"""
    _run(m1_env)
    result = _old_report_result()
    result["points"][0]["key"] = 1
    result["points"][0]["name"] = KP_NAME
    result["points"][0]["priority"] = 3
    report_id = _seed_report(m1_env, result)
    page = _client(m1_env).get(f"/reports/{report_id}").text

    for point in result["points"]:
        assert f'href="#p-{point["key"]}"' in page
    # 侧栏顺序与正文一致：先 ★★★ 再其余，折叠区的考点用 toc-rest 弱化
    assert page.index('href="#p-1"') < page.index('href="#p-8"')
    assert '<li class="toc-rest"><a href="#p-8"' in page
    assert '<summary>排列说明</summary>' in page
    assert page.index('<div class="meta-bar no-print">') < page.index('<summary>排列说明</summary>')
    # 这版报告没有速记：顶部只有一行「这版报告没有考前速记…」的轻提示（带 no-print），没有别的复习提示
    assert page.count('class="meta hint no-print"') == 1
    assert "这版报告没有考前速记" in page
    assert ('<summary>其余 4 个考点（★★ 及以下）<span class="no-print">，点开查看</span></summary>' in page)


# ---------- P3：考前速记的提示词与输出结构 ----------


def test_report_brief_prompt_has_fixed_skeleton_without_mistake_items():
    """速记提示词：3–4 条短标签骨架、单条与整条字数、每条最多加粗 2 处、公式只留 1 个；不单列易错条目。"""
    prompt = (PROMPTS / "report_brief.md").read_text(encoding="utf-8")
    assert "写 3–4 条" in prompt and "每条 1 句且不超过 40 字" in prompt
    assert "整条总计不超过 160 字" in prompt and "精简一半以上" in prompt
    assert "- **短标签**：核心结论或数值" in prompt
    assert "最多**加粗 2 处**" in prompt
    assert "只留 1 个核心公式" in prompt and "删去推导过程和长举例" in prompt
    assert "不要画表格" in prompt and "禁止 #、##、###" in prompt
    assert "不要写「老师说」「课堂上」「课件里」「板书」" in prompt
    # 不单列易错点：没有「必留一条易错」的槽位，示例里也不再示范易错条
    assert "必留一条" not in prompt and "**易错/陷阱**：" not in prompt
    assert "不要单列「易错点」「易错/陷阱」「易错提醒」条目" in prompt
    assert "- **核心关系**：" in prompt and "- **适用范围**：" in prompt  # 正面范例（通用示意，与用户课程无关）
    assert "不写标题、出处和易错点" in schemas.ReportBriefItem.model_fields["brief_md"].description


# ---------- P4：脏方案的题型归一 ----------


def test_genome_dirty_plan_becomes_five_real_types(tmp_path):
    """基因组学那种脏方案（3 条「其他 + term/fill/choice」+ 简答题 + 计算题）：
    导出、打分与分组都还原成 5 个正式题型，导出不出现 `## 其他` 和「另可能考：其他」。"""
    points = [(1, "考点一", ["名词解释"]), (2, "考点二", ["填空题"]), (3, "考点三", ["选择题"]),
              (4, "考点四", ["简答题"]), (5, "考点五", ["计算题"])]
    expected = ["名词解释", "填空题", "选择题", "简答题", "计算题"]
    library, course = _course_with_points(tmp_path, [points])
    with library:
        store = ExamPlanStore(library)
        store.save_draft(course, _genome_plan(), "fake")
        course = store.confirm(library.course_by_id(course.id))[0]
        plan = clean_exam_plan(store.active(course))
        assert plan is not None and plan.type_names() == expected

        # 打分：笔记里标注的题型要落到正式题型名上，不能全被映射成「其他」
        scoring = score_course(library, course, ScoringConfig())
        assert {item.kp.key: item.types for item in scoring.ranked} == {
            1: ["名词解释"], 2: ["填空题"], 3: ["选择题"], 4: ["简答题"], 5: ["计算题"]}

        ranked = [{"rank": index, "key": item.kp.key, "types": item.types}
                  for index, item in enumerate(scoring.ranked, start=1)]
        sections = plan_sections(plan, ranked, scoring)
        assert [row["name"] for row in sections["plan_table"]] == expected
        assert [group["type"] for group in sections["groups"]] == expected
        assert sorted(rank for group in sections["groups"] for rank in group["ranks"]) == [1, 2, 3, 4, 5]

        report_points = [{**point, "name": f"考点{point['rank']}", "chapter": "总论", "priority": 3,
                          "summary_md": "要点", "lectures": [1]} for point in ranked]
        markdown = render_report_markdown(
            "考前报告", _result(report_points, sections["plan_table"], sections["groups"]))
        assert "## 其他" not in markdown and "另可能考：其他" not in markdown
        assert "## 名词解释（5 题 × 4 分 = 20 分" in markdown and "## 计算题（2 题 × 10 分 = 20 分" in markdown


def test_export_skips_empty_type_groups():
    """方案里有这种题型、本次报告没有它的考点：导出不写空 `##` 标题和空组提示句（网页上仍说明）。"""
    result = _result(
        [_point(1, 1, "阿司匹林的剂量分段", ["其他", "简答题"], summary="- **小剂量**：抗血凝")],
        [{"name": "名词解释", "count": 5, "points_each": 4, "total_points": 20, "share": 0.5, "note": ""},
         {"name": "简答题", "count": 4, "points_each": 10, "total_points": 40, "share": 0.5, "note": ""}],
        [{"type": "名词解释", "ranks": [], "candidates": 3, "assigned_elsewhere": 0},
         {"type": "简答题", "ranks": [1], "candidates": 0, "assigned_elsewhere": 0}],
    )
    markdown = render_report_markdown("考前报告", result)
    assert "## 名词解释" not in markdown and "适合这种题型" not in markdown
    assert "## 简答题（4 题 × 10 分 = 40 分，占 50%）" in markdown
    assert "### 1. 阿司匹林的剂量分段 ★★★" in markdown and "- **小剂量**：抗血凝" in markdown
    # 方案表里没有「其他」行：「另可能考」里也不出现「其他」
    assert "另可能考：" not in markdown


def test_grouped_report_page_also_drops_other_in_other_possible_types(m1_env):
    """分组报告的网页与打印视图：「另可能考」也要过滤掉「其他」，与 Markdown / Word 导出口径一致。"""
    _run(m1_env)
    result = _result(
        [_point(1, 1, KP_NAME, ["其他", "简答题", "名词解释"], summary="- **小剂量**：抗血凝"),
         _point(2, 2, "另一种考点", ["简答题"])],
        [{"name": "简答题", "count": 4, "points_each": 10, "total_points": 40, "share": 1.0, "note": ""}],
        [{"type": "简答题", "ranks": [1, 2], "candidates": 0, "assigned_elsewhere": 0}],
    )
    for point in result["points"]:  # 分组视图按 point["group"] 归组
        point["group"] = "简答题"
    report_id = _seed_report(m1_env, result)
    page = _client(m1_env).get(f"/reports/{report_id}").text
    assert "另可能考：名词解释" in page  # 与组名不同的题型照常写
    assert "另可能考：其他、名词解释" not in page and "另可能考：其他" not in page
    # 导出（Markdown 与 Word 同源）本来就是这么写的：两边一致
    assert "另可能考：其他" not in render_report_markdown("考前报告", result)
