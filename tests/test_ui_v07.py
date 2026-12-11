"""v0.7 页面层：全局「显示依据」开关、三页统一顶栏与导出菜单、依据标记、报告速记与题型条、样式表规则。

三个页面（总复习 / 考前报告 / 提问）的依据默认不显示：老师原话、出处清单、模型名与生成信息都挂在
[data-evidence] 上，开关（Cookie lec_evidence）打开后由 <html data-show-evidence> 才显示。
"""

from __future__ import annotations

import re
from types import SimpleNamespace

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


def _seed_report(env, *, brief: str | None, plan_table: list[dict] | None = None,
                 groups: list[dict] | None = None) -> int:
    """一份考前报告：brief 为 None 时模拟旧报告（没有 brief_md 键）。"""
    point = {"rank": 1, "key": 1, "name": KP_NAME, "priority": 3, "types": ["简答题"], "summary_md": "完整要点内容"}
    if brief is not None:
        point["brief_md"] = brief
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


def test_three_pages_toggle_evidence_and_share_toolbar(m1_env):
    """三页都有「显示依据」按钮、粘性顶栏与导出菜单；<html> 上的 data-show-evidence 跟着 Cookie 走。"""
    _run(m1_env)
    report_id = _seed_report(m1_env, brief="考前速记内容")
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
    assert "打印 / 另存为 PDF" in review and "下载总复习 .md" in review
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


def test_report_page_shows_brief_and_folds_full_summary(m1_env):
    """有考前速记时正文显示速记，完整要点折进「展开完整要点」；旧报告没有 brief_md 直接显示完整要点。"""
    _run(m1_env)
    with_brief = _seed_report(m1_env, brief="考前速记内容")
    legacy_point = _seed_report(m1_env, brief=None)
    client = _client(m1_env)

    page = client.get(f"/reports/{with_brief}").text
    assert "考前速记内容" in page and "展开完整要点" in page and "完整要点内容" in page
    assert page.index("考前速记内容") < page.index('class="report-full-summary')

    fallback = client.get(f"/reports/{legacy_point}").text
    assert "完整要点内容" in fallback and "展开完整要点" not in fallback


def test_report_point_evidence_is_read_from_library_and_marked(m1_env):
    """报告页的就地依据区从当前书库现查老师原话，带 data-evidence（默认不显示），不改报告 JSON。"""
    _run(m1_env)
    report_id = _seed_report(m1_env, brief="考前速记内容")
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
        m1_env, brief="考前速记内容",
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
    assert "[data-evidence], .report-full-summary { display: none !important; }" in STYLE_CSS
    assert "@media print" in STYLE_CSS and "@media (max-width: 768px)" in STYLE_CSS
    assert "opacity: .72" not in STYLE_CSS
    assert "var(--card)" not in STYLE_CSS


def test_print_polish_is_scoped_to_three_pages(m1_env):
    """打印字号只作用于三页；@page 写在模板 head；问答打印不印重复大标题与「查看题目」摘要。"""
    _run(m1_env)
    report_id = _seed_report(m1_env, brief="考前速记内容")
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
    assert ".review-entry.is-reviewed .card-head h3 { color: inherit; }" in STYLE_CSS
    assert "border-bottom: 1px solid #ccc" in STYLE_CSS


def test_app_js_toggles_evidence_cookie_and_closes_export_menu():
    """开关按钮同步 aria-pressed 并写 Cookie lec_evidence；导出菜单点外面或按 Esc 关闭。"""
    assert "data-evidence-toggle" in APP_JS and "lec_evidence" in APP_JS
    assert 'toggleAttribute("data-show-evidence"' in APP_JS
    assert "details.export-menu[open]" in APP_JS
    assert re.search(r'event\.key === "Escape"', APP_JS) is not None
