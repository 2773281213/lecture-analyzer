"""v0.7 页面层：全局「显示依据」开关、三页统一顶栏与导出菜单、依据标记、报告视图切换与题型条、样式表规则。

三个页面（总复习 / 考前报告 / 提问）的依据默认不显示：老师原话、出处清单、模型名与生成信息都挂在
[data-evidence] 上，开关（Cookie lec_evidence）打开后由 <html data-show-evidence> 才显示。
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from urllib.parse import unquote

from fastapi.testclient import TestClient

from lecture_analyzer.conversations import QAStore
from lecture_analyzer.library import Library
from lecture_analyzer.reports import ReportStore
from lecture_analyzer.web import create_app
from lecture_analyzer.web.themes import ui_prefs

from .conftest import REPO_ROOT
from .test_pipeline_run import _run

BASE = "http://127.0.0.1"
STYLE_CSS = (REPO_ROOT / "src" / "lecture_analyzer" / "web" / "static" / "style.css").read_text(encoding="utf-8")
APP_JS = (REPO_ROOT / "src" / "lecture_analyzer" / "web" / "static" / "app.js").read_text(encoding="utf-8")

QUOTE = "这个期末一定会考"
KP_NAME = "阿司匹林的剂量分段"


def _request(**cookies: str) -> SimpleNamespace:
    """界面偏好只读 request.cookies，用这个假请求就够了。"""
    return SimpleNamespace(cookies=dict(cookies))


def _html_tag(page: str) -> str:
    start = page.index("<html")
    return page[start:page.index(">", start) + 1]


def _client(env) -> TestClient:
    return TestClient(create_app(env.cfg), base_url=BASE, follow_redirects=False)


def _seed_qa_turn(env) -> int:
    """一段问答记录：回答里有一处出处编号，带一个相关知识点。"""
    result = {
        "question": "阿司匹林的剂量怎么分？", "answer_md": "小于 75 mg 抗血凝 [N1]", "supplement_md": "",
        "found": True, "kps": [{"key": 1, "name": KP_NAME}], "lectures": [], "scope": None,
        "evidence": {"N1": {"id": "N1", "name": KP_NAME, "lecture_id": env.lecture_id, "seq": 3, "t": 2000,
                            "note_index": 1, "summary_md": "小于 75 mg 抗血凝"}},
        "attachments": [], "models": {"retrieve": "fake-retrieve", "answer": "fake-answer"}, "note": "",
    }
    with Library(env.cfg.data_dir / "lecture.db") as library:
        return QAStore(library).add(library.course_by_id(env.course_id), None, 1, "阿司匹林的剂量怎么分？",
                                   result, ["fake"])


def _seed_report(env, *, brief_md: str | None = None, plan_table: list[dict] | None = None,
                 groups: list[dict] | None = None) -> int:
    """一份考前报告：brief_md 给出时模拟带考前速记的新版报告，省略时模拟没有速记的旧报告。"""
    point = {"rank": 1, "key": 1, "name": KP_NAME, "priority": 3, "types": ["简答题"], "summary_md": "完整要点内容"}
    if brief_md is not None:
        point["brief_md"] = brief_md
    result: dict = {"version": 2, "course": "药理学", "generated_at": "2026-12-07T21:00:00",
                    "models": [{"profile": "fake", "model": "fake-model"}], "warnings": [],
                    "scope": {"lectures": [], "materials": []}, "points": [point], "excluded": []}
    if plan_table is not None:
        result.update(version=3, plan_table=plan_table, plan_form="", answer_rules=[],
                      groups=groups if groups is not None else [{"type": "简答题", "ranks": [1]}])
        point["group"] = "简答题"
    with Library(env.cfg.data_dir / "lecture.db") as library:
        return ReportStore(library).add(library.course_by_id(env.course_id), "考前报告", {}, result, ["fake"])


# ---------- 开关本身 ----------


def test_ui_prefs_reads_evidence_cookie():
    """没有 Cookie 时依据默认关闭；lec_evidence=1 才打开（"0" 与其他值都算关闭）。"""
    assert ui_prefs(_request())["evidence"] is False
    assert ui_prefs(_request(lec_evidence="1"))["evidence"] is True
    assert ui_prefs(_request(lec_evidence="0"))["evidence"] is False
    assert ui_prefs(_request(lec_evidence="on"))["evidence"] is False


def test_ui_prefs_reads_report_view_cookie():
    """考前报告默认看详细要点；lec_report_view=brief 才切到速记（取值不认识时按详细）。"""
    assert ui_prefs(_request())["report_view"] == "full"
    assert ui_prefs(_request(lec_report_view="brief"))["report_view"] == "brief"
    assert ui_prefs(_request(lec_report_view="full"))["report_view"] == "full"
    assert ui_prefs(_request(lec_report_view="bad"))["report_view"] == "full"


def test_three_pages_toggle_evidence_and_share_toolbar(m1_env):
    """三页都有「显示依据」按钮、粘性顶栏与导出菜单；<html> 上的 data-show-evidence 跟着 Cookie 走。"""
    _run(m1_env)
    report_id = _seed_report(m1_env)
    _seed_qa_turn(m1_env)
    client = _client(m1_env)
    urls = [f"/courses/{m1_env.course_id}/review", f"/reports/{report_id}", f"/courses/{m1_env.course_id}/qa?thread=1"]

    for url in urls:
        page = client.get(url).text
        assert "data-evidence-toggle" in page, url
        assert 'class="page-toolbar"' in page, url
        assert 'class="export-menu no-print"' in page, url
        assert "data-show-evidence" not in _html_tag(page), url
        assert 'aria-pressed="false"' in page, url

    client.cookies.set("lec_evidence", "1")
    for url in urls:
        page = client.get(url).text
        assert "data-show-evidence" in _html_tag(page), url
        assert 'aria-pressed="true"' in page, url


def test_export_menu_keeps_print_and_download_entries(m1_env):
    """导出菜单里保留打印 / 另存为 PDF 与下载入口（问答还有 Word），不出现带 clean 参数的链接。"""
    _run(m1_env)
    _seed_qa_turn(m1_env)
    client = _client(m1_env)
    review = client.get(f"/courses/{m1_env.course_id}/review").text
    assert "打印 / 另存为 PDF" in review and "全部知识点" in review
    assert f"/courses/{m1_env.course_id}/review/docx?mode=points" in review
    assert f"/courses/{m1_env.course_id}/review/markdown?mode=points" in review
    qa = client.get(f"/courses/{m1_env.course_id}/qa?thread=1").text
    assert "打印 / 另存为 PDF" in qa and "下载 Markdown" in qa and "下载 Word" in qa
    assert "clean=" not in qa


# ---------- 总复习 ----------


def test_review_page_marks_teacher_quotes_as_evidence(m1_env):
    """总复习卡片里的老师原话列表属于依据：带 data-evidence，默认不显示。"""
    _run(m1_env)
    page = _client(m1_env).get(f"/courses/{m1_env.course_id}/review").text
    assert '<ul class="quotes" data-evidence>' in page and QUOTE in page


# ---------- 提问 ----------


def test_qa_page_drops_k_numbers_and_folds_sources(m1_env):
    """问答页：知识点不再外露 K 编号、只在每轮底部出现一次；出处清单默认收起、属于依据；
    出处编号连同前导空格包在 cite-group 里（隐藏后不留悬空空格）。"""
    _run(m1_env)
    _seed_qa_turn(m1_env)
    page = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa?thread=1").text
    assert "K1 " not in page and KP_NAME in page
    assert page.count("相关知识点") == 1
    assert '<span class="cite-group" data-evidence> <a class="cite" href="/lectures/' in page
    assert '<details class="qa-sources" data-evidence>' in page
    assert '<details class="qa-sources" data-evidence open>' not in page
    assert "出处（1）：笔记 1" in page


# ---------- 考前报告 ----------


def test_report_page_defaults_to_full_view_with_three_export_modes(m1_env):
    """带速记的新报告默认看详细要点：「详细」高亮，导出菜单给三种内容各一个下载。"""
    _run(m1_env)
    report_id = _seed_report(m1_env, brief_md="- 速记：小剂量抗血凝")
    page = _client(m1_env).get(f"/reports/{report_id}").text
    assert "完整要点内容" in page and "速记：小剂量抗血凝" not in page
    assert f'class="is-active" href="/reports/{report_id}?view=full">详细' in page
    assert f'href="/reports/{report_id}?view=brief">速记' in page
    for content, label in (("full", "详细版"), ("brief", "速记版"), ("both", "速记 + 详细")):
        assert f'<span class="menu-label">{label}</span>' in page
        assert f'href="/reports/{report_id}/docx?content={content}">Word' in page
        assert f'href="/reports/{report_id}/markdown?content={content}">MD' in page
    assert "展开完整要点" not in page and "report-full-summary" not in page


def test_report_view_brief_shows_brief_and_sets_cookie(m1_env):
    """?view=brief 显示速记、切到「速记」高亮，并把选择记进 Cookie lec_report_view。"""
    _run(m1_env)
    report_id = _seed_report(m1_env, brief_md="- 速记：小剂量抗血凝")
    response = _client(m1_env).get(f"/reports/{report_id}?view=brief")
    assert "速记：小剂量抗血凝" in response.text and "完整要点内容" not in response.text
    assert f'class="is-active" href="/reports/{report_id}?view=brief">速记' in response.text
    assert "lec_report_view=brief" in response.headers.get("set-cookie", "")


def test_report_view_cookie_persists_and_switches_back(m1_env):
    """选择记在 Cookie 里：带 lec_report_view=brief 打开无参地址仍是速记，?view=full 切回详细并更新。"""
    _run(m1_env)
    report_id = _seed_report(m1_env, brief_md="- 速记：小剂量抗血凝")
    client = _client(m1_env)
    client.cookies.set("lec_report_view", "brief")
    page = client.get(f"/reports/{report_id}").text
    assert "速记：小剂量抗血凝" in page and "完整要点内容" not in page

    switched = client.get(f"/reports/{report_id}?view=full")
    assert "完整要点内容" in switched.text and "速记：小剂量抗血凝" not in switched.text
    assert "lec_report_view=full" in switched.headers.get("set-cookie", "")


def test_report_markdown_downloads_three_contents_with_distinct_names(m1_env):
    """无参、?content=full 与非法取值都下详细版且文件名不变；速记版与合集版各用自己的文件名。"""
    _run(m1_env)
    report_id = _seed_report(m1_env, brief_md="- **小剂量**：抗血凝")
    client = _client(m1_env)

    def filename(query: str) -> str:
        disposition = client.get(f"/reports/{report_id}/markdown{query}").headers["content-disposition"]
        return unquote(disposition).rsplit("''", 1)[1]

    full = filename("")
    assert full == filename("?content=full") == filename("?content=bad")
    assert full.endswith(".md") and "-速记" not in full
    assert filename("?content=brief") == full.removesuffix(".md") + "-速记.md"
    assert filename("?content=both") == full.removesuffix(".md") + "-速记与详细.md"

    brief = client.get(f"/reports/{report_id}/markdown?content=brief").text
    assert "- **小剂量**：抗血凝" in brief and "完整要点内容" not in brief
    both = client.get(f"/reports/{report_id}/markdown?content=both").text
    assert both.index("**考前速记**") < both.index("- **小剂量**：抗血凝") < both.index("**详细要点**")


def test_legacy_report_without_briefs_ignores_view_and_cookie(m1_env):
    """没有 brief_md 的报告：带 Cookie 或 ?view=brief 也只显示完整要点，顶栏没有切换，导出一项下载，
    页头给一行「这版报告没有考前速记…」的温和提示。"""
    _run(m1_env)
    report_id = _seed_report(m1_env)
    client = _client(m1_env)
    client.cookies.set("lec_report_view", "brief")
    for url in (f"/reports/{report_id}", f"/reports/{report_id}?view=brief"):
        page = client.get(url).text
        assert "完整要点内容" in page
        assert 'aria-label="显示内容"' not in page and f"href=\"/reports/{report_id}?view=" not in page
        assert f'href="/reports/{report_id}/markdown">MD' in page
        assert f'href="/reports/{report_id}/docx">Word' in page
        assert f'href="/reports/{report_id}/markdown?content=brief"' not in page
        assert "这版报告没有考前速记，去课程页" in page and "后可在顶部切换「详细｜速记」" in page


def test_report_point_evidence_is_read_from_library_and_marked(m1_env):
    """报告页的就地依据区从当前书库现查老师原话，带 data-evidence（默认不显示），不改报告 JSON。"""
    _run(m1_env)
    report_id = _seed_report(m1_env)
    page = _client(m1_env).get(f"/reports/{report_id}").text
    assert '<div class="point-evidence" data-evidence>' in page
    quote_at = page.index(QUOTE)
    assert page.rindex('data-recall>', 0, quote_at) < page.rindex(
        '<div class="point-evidence" data-evidence>', 0, quote_at)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        stored = ReportStore(library).get(report_id).result
    # 依据只在打开页面时现查：报告 JSON 的每个考点里都不写 evidence
    assert all("evidence" not in point for point in stored["points"])


def test_report_all_empty_plan_table_has_no_untold_cells(m1_env):
    """方案表全都没写题数和分值时，不出现全是「未提及」的表格，压成一行题型条。"""
    _run(m1_env)
    report_id = _seed_report(
        m1_env,
        plan_table=[{"name": "简答题", "count": 0, "points_each": 0, "total_points": 0, "share": 0, "note": ""}],
        groups=[{"type": "简答题", "ranks": [1]}],
    )
    page = _client(m1_env).get(f"/reports/{report_id}").text
    assert "题型与分值（考试方案）" in page
    assert "未提及" not in page
    assert "（分值未公布）" in page and 'class="plan-strip"' in page


# ---------- 样式表与脚本 ----------


def test_style_css_hides_evidence_and_prints_clean():
    """依据默认隐藏、自测联动、打印隐藏；已复习卡片不再整块压暗；有 ≤768px 断点。"""
    assert "html:not([data-show-evidence]) [data-evidence] { display: none !important; }" in STYLE_CSS
    assert "html.recall-pending [data-recall] ~ [data-evidence]" in STYLE_CSS
    assert "[data-recall].is-recall-hidden ~ [data-evidence]" in STYLE_CSS
    assert "[data-evidence] { display: none !important; }" in STYLE_CSS
    assert "@media print" in STYLE_CSS and "@media (max-width: 768px)" in STYLE_CSS
    assert "opacity: .72" not in STYLE_CSS
    assert "var(--card)" not in STYLE_CSS


def test_print_polish_is_scoped_to_three_pages(m1_env):
    """打印字号只作用于三页；@page 写在模板 head；问答打印不印重复大标题与「查看题目」摘要。"""
    _run(m1_env)
    report_id = _seed_report(m1_env)
    _seed_qa_turn(m1_env)
    client = _client(m1_env)
    pages = [client.get(f"/courses/{m1_env.course_id}/review").text,
             client.get(f"/reports/{report_id}").text,
             client.get(f"/courses/{m1_env.course_id}/qa?thread=1").text]
    for page in pages:
        assert "@page { margin: 15mm 14mm; }" in page
    qa_page = pages[2]
    assert '<h1 class="no-print">' in qa_page
    assert ":is(.review-main, .report, .qa-main) .prose { font-size: 10.5pt; line-height: 1.6; }" in STYLE_CSS
    assert ".qa-item-question > summary { display: none !important; }" in STYLE_CSS
    # 已复习的绿色左边框与灰标题同属界面状态：总复习与考前报告两类卡片在纸上都要还原
    assert ".review-entry.is-reviewed .card-head h3," in STYLE_CSS
    assert ".report-point.is-reviewed .card-head h3 { color: inherit; }" in STYLE_CSS
    assert "border-bottom: 1px solid #ccc" in STYLE_CSS


def test_app_js_toggles_evidence_cookie_and_closes_export_menu():
    """开关按钮同步 aria-pressed 并写 Cookie lec_evidence；导出菜单点外面或按 Esc 关闭。"""
    assert "data-evidence-toggle" in APP_JS and "lec_evidence" in APP_JS
    assert 'toggleAttribute("data-show-evidence"' in APP_JS
    assert "details.export-menu[open]" in APP_JS
    assert re.search(r'event\.key === "Escape"', APP_JS) is not None
