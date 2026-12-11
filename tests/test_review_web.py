"""总复习 Web 视图层测试：视图上下文、mode=types 路由与按题型 Markdown 下载。"""

import re
from urllib.parse import quote

from fastapi.testclient import TestClient

from lecture_analyzer.library import Library
from lecture_analyzer.pipeline.review import ChapterView, EntryView
from lecture_analyzer.pipeline.review_types import TypeEntryView, TypeGroupView, TypeReviewBook
from lecture_analyzer.web import create_app
from lecture_analyzer.web import views

BASE = "http://127.0.0.1"


class _FakeJobStore:
    """不碰书库的假任务存储：总复习页只关心 active_jobs 列表。"""

    def __init__(self, library):
        self.library = library

    def active_jobs(self, course):
        return []


def _entry(key: int, priority: int, reviewed: bool = False) -> EntryView:
    return EntryView(
        key=key, name=f"知识点{key}", aliases=(), norm_name=f"知识点{key}", priority=priority,
        summary_md="", generated=False, reviewed=reviewed, sources=[], quotes=[], examples=[],
    )


def _chapter(name: str, state: str, entries: list[EntryView]) -> ChapterView:
    return ChapterView(chapter=name, overview_md="", entries=entries, state=state, generated_at="", model="")


def _course(env):
    with Library(env.cfg.data_dir / "lecture.db") as library:
        return library.course_by_id(env.course_id)


def test_review_view_reports_missing_and_stale_separately(m1_env, monkeypatch):
    """一章已生成、一章未生成时：generated 只看 ready，missing 与 pending_count 分开统计。"""
    course = _course(m1_env)
    chapters = [_chapter("第一章", "ready", [_entry(1, 3)]), _chapter("第二章", "missing", [])]
    monkeypatch.setattr(views, "review_book_with_plan", lambda library, course: (chapters, [], ""))
    monkeypatch.setattr(views, "JobStore", _FakeJobStore)
    result = views.review_view(None, course, focus=False)
    assert result["generated"] is True
    assert result["ready_count"] == 1
    assert result["missing"] == ["第二章"]
    assert result["stale"] == []
    assert result["pending_count"] == 1


def test_review_view_focus_keeps_priority_2_and_3(m1_env, monkeypatch):
    """「只看重点」两种模式都按 priority >= 2 过滤：保留 3 和 2，排除 1 和 0。"""
    course = _course(m1_env)
    chapters = [_chapter("第一章", "ready", [_entry(1, 3), _entry(2, 2), _entry(3, 1), _entry(4, 0)])]
    monkeypatch.setattr(views, "review_book_with_plan", lambda library, course: (chapters, [], ""))
    monkeypatch.setattr(views, "JobStore", _FakeJobStore)
    focused = views.review_view(None, course, focus=True)["chapters"][0].entries
    assert [entry.priority for entry in focused] == [3, 2]
    assert [entry.priority for entry in views.review_view(None, course, focus=False)["chapters"][0].entries] == [3, 2, 1, 0]


def test_review_view_mode_types_and_markdown_download(m1_env):
    """mode=types 页面 200、按题型 Markdown 返回 RFC 5987 文件名；无效 mode 回落到 points。"""
    client = TestClient(create_app(m1_env.cfg), base_url=BASE, follow_redirects=False)
    page = client.get(f"/courses/{m1_env.course_id}/review?mode=types")
    assert page.status_code == 200

    markdown = client.get(f"/courses/{m1_env.course_id}/review/markdown?mode=types")
    assert markdown.status_code == 200
    assert f"filename*=UTF-8''{quote('药理学-总复习-按题型.md')}" in markdown.headers["content-disposition"]
    assert "# 药理学 · 总复习（按题型）" in markdown.text

    assert client.get(f"/courses/{m1_env.course_id}/review?mode=foo").status_code == 200
    points = client.get(f"/courses/{m1_env.course_id}/review/markdown?mode=foo")
    assert points.status_code == 200
    assert f"filename*=UTF-8''{quote('药理学-总复习.md')}" in points.headers["content-disposition"]
    assert "# 药理学 · 总复习" in points.text


def _page(env, monkeypatch, path: str, **patches) -> str:
    """打开总复习页面；patches 替换 views 里的数据来源（review_book_with_plan / type_review_book_with_plan）。"""
    for name, value in patches.items():
        monkeypatch.setattr(views, name, value)
    client = TestClient(create_app(env.cfg), base_url=BASE, follow_redirects=False)
    response = client.get(path)
    assert response.status_code == 200
    return response.text


def _ids(page: str) -> list[str]:
    return re.findall(r'\sid="([^"]+)"', page)


def test_partial_missing_chapters_still_show_generate_button_and_chip(m1_env, monkeypatch):
    """以前只要有一章生成过，生成按钮就消失；现在部分章节未生成时仍能生成剩余章节，并标出「未生成」。"""
    chapters = [_chapter("第一章", "ready", [_entry(1, 3)]), _chapter("第二章", "missing", [_entry(2, 2)])]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    assert f'action="/courses/{m1_env.course_id}/review/generate"' in page
    assert "生成剩余 / 更新章节" in page and "还有 1 章未生成：第二章" in page
    assert '<span class="chip state-pending">未生成</span>' in page


def test_all_ready_chapters_show_regenerate_all_button(m1_env, monkeypatch):
    chapters = [_chapter("第一章", "ready", [_entry(1, 3)])]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    assert 'name="all" value="1"' in page and "全部 1 章复习讲义已是最新" in page
    assert "生成剩余 / 更新章节" not in page


def _type_entry(key: int, priority: int) -> TypeEntryView:
    return TypeEntryView(key=key, name=f"知识点{key}", aliases=(), norm_name=f"知识点{key}", priority=priority,
                         answer_md=f"知识点{key}的答题要点", generated=True, reviewed=False, sources=[], quotes=[],
                         examples=[])


def _group(name: str, key: str, entries: list[TypeEntryView], extra: list[TypeEntryView] = (),
           state: str = "ready") -> TypeGroupView:
    return TypeGroupView(question_type=name, type_key=key, plan_row=None, rules=(), strategy_md="先写定义再写要点",
                         entries=entries, extra_entries=list(extra), state=state, generated_at="", model="")


def test_mode_types_page_single_tab_recall_label_and_generic_notice(m1_env, monkeypatch):
    """按题型默认只渲染第一个有效题型页签，通过 ?type= 切换；带题型自测提示语、唯一 id 与通用题型提示。"""
    book = TypeReviewBook(
        groups=[_group("名词解释", "term", [_type_entry(1, 3)]),
                _group("简答题", "short", [_type_entry(1, 3), _type_entry(2, 2)], extra=[_type_entry(3, 1)])],
        generic=True, classified=2, unclassified_pending=0, single_type_hint=False,
    )
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=types",
                 type_review_book_with_plan=lambda library, course: (book, None, None, []))
    ids = _ids(page)
    assert len(ids) == len(set(ids))
    assert "<h1>药理学 · 总复习 · 名词解释</h1>" in page
    assert 'id="t-1-k-1"' in page and 'id="t-2-k-1"' not in page and 'id="k-1"' not in page
    assert 'data-recall-label="想一想定义再看"' in page and "知识点1的答题要点" in page
    assert f'/courses/{m1_env.course_id}/review?mode=types&type={quote("简答题")}' in page
    assert f'href="/courses/{m1_env.course_id}/review#k-1">原知识点</a>' in page
    assert "按通用题型" in page and "其中 2 个知识点由模型自动归类" in page
    assert '<input type="hidden" name="mode" value="types">' in page
    assert '<input type="hidden" name="type" value="名词解释">' in page

    # 切换到第二个题型页签：展示简答题主卡、折叠 extra 卡与简答题自测提示语
    page2 = _page(m1_env, monkeypatch,
                  f"/courses/{m1_env.course_id}/review?mode=types&type={quote('简答题')}",
                  type_review_book_with_plan=lambda library, course: (book, None, None, []))
    ids2 = _ids(page2)
    assert len(ids2) == len(set(ids2))
    assert "<h1>药理学 · 总复习 · 简答题</h1>" in page2
    assert 'id="t-1-k-1"' in page2 and 'id="t-1-k-2"' in page2 and 'id="t-1-extra-k-3"' in page2
    assert 'data-recall-label="想一想分点答案再看"' in page2
    # 侧栏目录只列出当前选中题型的知识点
    assert "知识点2" in page2 and "全部 2 种题型的复习讲义已是最新" in page2


def test_single_type_page_hides_type_tabs_and_keeps_range_toggle_in_meta_bar(m1_env, monkeypatch):
    """只有一种题型时不显示题型页签；「全部｜只看重点」只剩一份，并和进度排在同一行。"""
    book = TypeReviewBook(
        groups=[_group("简答题", "short", [_type_entry(1, 3)])],
        generic=False, classified=0, unclassified_pending=0, single_type_hint=True,
    )
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=types&type={quote('简答题')}",
                 type_review_book_with_plan=lambda library, course: (book, None, None, []))
    assert 'aria-label="选择题型"' not in page
    assert page.count('aria-label="显示范围"') == 1
    start = page.index('<div class="meta-bar no-print">')
    bar = page[start:page.index("</div>", start)]
    assert 'aria-label="显示范围"' in bar and "data-review-full-kp" in bar
    assert "wide-only" not in page and "narrow-only" not in page


def test_mode_types_tab_fallback_and_focus_behavior(m1_env, monkeypatch):
    """无效 ?type= 回退到第一个有效题型；?focus=1 时优先回退到有重点条目的题型，且不丢总题型计数。"""
    book = TypeReviewBook(
        groups=[_group("填空题", "fill", [_type_entry(1, 1)]),
                _group("论述题", "essay", [_type_entry(2, 3)])],
        generic=False, classified=0, unclassified_pending=0, single_type_hint=False,
    )
    # 不存在的题型回退到第一个题型（非 focus 时填空题有条目）
    fallback = _page(m1_env, monkeypatch,
                     f"/courses/{m1_env.course_id}/review?mode=types&type={quote('不存在')}",
                     type_review_book_with_plan=lambda library, course: (book, None, None, []))
    assert "<h1>药理学 · 总复习 · 填空题</h1>" in fallback

    # focus=1 且未指定 type 时跳过 0 重点的填空题，直接落到有重点的论述题
    focused = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=types&focus=1",
                    type_review_book_with_plan=lambda library, course: (book, None, None, []))
    assert "<h1>药理学 · 总复习 · 论述题</h1>" in focused
    assert 'data-recall-label="想一想答题提纲再看"' in focused
    assert "全部 2 种题型的复习讲义已是最新" in focused

    # 全课无重点条目时 focus=1 仍显示总题型数与重新生成按钮，不崩溃
    only_low = TypeReviewBook(
        groups=[_group("填空题", "fill", [_type_entry(1, 1)]), _group("选择题", "choice", [_type_entry(2, 1)])],
        generic=False, classified=0, unclassified_pending=0, single_type_hint=False,
    )
    empty_focus = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=types&focus=1",
                        type_review_book_with_plan=lambda library, course: (only_low, None, None, []))
    assert "全部 2 种题型的复习讲义已是最新" in empty_focus
    assert "重新生成全部题型" in empty_focus and "没有标为重点的知识点" in empty_focus


def test_empty_course_hides_generate_buttons_and_all_stale_shows_update(m1_env, monkeypatch):
    """空课程两种模式都不渲染生成按钮；模式二全部题型 stale 时提示待更新而非未生成。"""
    empty_m1 = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                     review_book_with_plan=lambda library, course: ([], [], ""))
    assert f'action="/courses/{m1_env.course_id}/review/generate"' not in empty_m1
    assert "课程记忆还没有建立" in empty_m1

    empty_m2_book = TypeReviewBook(
        groups=[_group("填空题", "fill", [], state="missing")],
        generic=False, classified=0, unclassified_pending=0, single_type_hint=True,
    )
    empty_m2 = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=types",
                     type_review_book_with_plan=lambda library, course: (empty_m2_book, None, None, []))
    assert f'action="/courses/{m1_env.course_id}/review/generate"' not in empty_m2

    stale_book = TypeReviewBook(
        groups=[_group("选择题", "choice", [_type_entry(1, 3)], state="stale"),
                _group("简答题", "short", [_type_entry(2, 2)], state="stale")],
        generic=True, classified=2, unclassified_pending=2, single_type_hint=False,
    )
    stale_page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=types",
                       type_review_book_with_plan=lambda library, course: (stale_book, None, None, []))
    assert "按题型复习还没有生成" not in stale_page
    assert "这些题型的内容有更新，待重新生成" in stale_page
    assert "还有 2 个知识点待自动归类" in stale_page and "生成剩余 / 更新题型" in stale_page


def test_reviewed_toggle_no_js_preserves_type_focus_and_anchor(m1_env):
    """无脚本勾选已复习时，回跳 URL 保留 mode=types、type、focus 与卡片锚点。"""
    client = TestClient(create_app(m1_env.cfg), base_url=BASE, follow_redirects=False)
    csrf = re.search(r'name="csrf"\s+value="([^"]+)"', client.get(f"/courses/{m1_env.course_id}").text).group(1)
    resp = client.post(
        f"/courses/{m1_env.course_id}/reviewed",
        data={"csrf": csrf, "name": "阿司匹林", "key": "1", "reviewed": "1",
              "back": "review", "mode": "types", "type": "名词解释", "focus": "1", "anchor": "t-1-k-1"},
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == (
        f"/courses/{m1_env.course_id}/review?mode=types&type={quote('名词解释')}&focus=1#t-1-k-1"
    )


def test_report_page_links_to_mode_types_only_when_grouped(m1_env):
    """考前报告有题型分组（version 3）时直链对应题型；无题型分组时不显示按题型链接。"""
    from lecture_analyzer.reports import ReportStore

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        store = ReportStore(library)
        grouped = store.add(course, "有题型报告", {}, {
            "version": 3,
            "scope": {"lectures": [], "materials": []},
            "models": [{"profile": "fake", "model": "m"}],
            "warnings": [],
            "plan_form": "闭卷",
            "plan_table": [{"name": "名词解释", "count": 5, "points_each": 4, "total_points": 20, "share": 0.2, "note": ""},
                           {"name": "简答题", "count": 4, "points_each": 5, "total_points": 20, "share": 0.2, "note": ""}],
            "answer_rules": [],
            "groups": [{"type": "名词解释", "candidates": 1}, {"type": "简答题", "candidates": 3}],
            "points": [{"key": 1, "name": "阿司匹林", "priority": 3, "group": "名词解释", "summary_md": "定义"}],
            "excluded": [],
        }, ["fake"])
        plain = store.add(course, "无题型报告", {}, {
            "version": 2,
            "scope": {"lectures": [], "materials": []},
            "models": [{"profile": "fake", "model": "m"}],
            "warnings": [],
            "points": [{"key": 1, "name": "阿司匹林", "priority": 3, "summary_md": "要点"}],
            "excluded": [],
        }, ["fake"])

    client = TestClient(create_app(m1_env.cfg), base_url=BASE, follow_redirects=False)
    grouped_html = client.get(f"/reports/{grouped}").text
    assert f'/courses/{m1_env.course_id}/review?mode=types&type={quote("名词解释")}' in grouped_html
    assert f'/courses/{m1_env.course_id}/review?mode=types&type={quote("简答题")}' in grouped_html

    plain_html = client.get(f"/reports/{plain}").text
    assert "mode=types" not in plain_html


def test_review_page_renders_estimates_single_buttons_and_classify_only(m1_env):
    """真实课程数据渲染总复习双模式预估、单章/单题型试看按钮、仅自动归类按钮与按钮级确认文案。"""
    from lecture_analyzer.knowledge import CourseMemory
    from lecture_analyzer.pipeline.review import (
        CURRENT_REVIEW_FORMAT_VERSION, CourseMaterial, StoredChapter, course_system_prompt, plan_review,
    )
    from lecture_analyzer.pipeline.review_types import (
        StoredTypeAssignments, StoredTypeGroup, build_assignment_plan, plan_type_review,
    )
    from lecture_analyzer.pipeline.run import LectureRunner
    from .conftest import make_profile

    step_name = m1_env.cfg.steps["review"]
    priced_profile = m1_env.cfg.models[step_name].model_copy(
        update={"price_in": 4.0, "price_out": 20.0, "tokens_per_char": 1.2}
    )
    priced_cfg = m1_env.cfg.model_copy(update={"models": {**m1_env.cfg.models, step_name: priced_profile}})

    with Library(priced_cfg.data_dir / "lecture.db") as library:
        LectureRunner(priced_cfg, library, library.lecture_by_id(m1_env.lecture_id), report=lambda _: None).run()

    client = TestClient(create_app(priced_cfg), base_url=BASE, follow_redirects=False)

    # 1) 模式一未生成：顶部显示全量预估，单章标题旁显示「生成本章」与单章预估
    m1_missing = client.get(f"/courses/{m1_env.course_id}/review").text
    assert "预计调用 1 次、输入约" in m1_missing and "仅供参考" in m1_missing
    assert "约 1 次调用 · 约 $" in m1_missing
    assert ">生成本章</button>" in m1_missing
    assert 'name="chapter" value="药理学总论"' in m1_missing

    # 2) 模式二未归类且无有效题型：顶部显示先归类预估与「仅自动归类」次按钮
    m2_unclassified = client.get(f"/courses/{m1_env.course_id}/review?mode=types").text
    assert "预计先调用 1 次自动归类" in m2_unclassified
    assert 'name="classify_only" value="1"' in m2_unclassified
    assert "仅自动归类（1 次调用，约 $" in m2_unclassified

    # 3) 写入模式一已就绪记录与模式二归类 + 部分就绪题型：验证「重写本章」「重新生成本题型」「生成本题型」与 data-confirm
    with Library(priced_cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        memory = CourseMemory(library)
        [chap] = plan_review(library, course)
        # 写新格式（CURRENT_REVIEW_FORMAT_VERSION）的记录才是 ready 分支；旧格式会显示成 upgradable
        memory.save_review(course.id, chap.input.chapter, chap.fingerprint,
                           StoredChapter(overview_md="概览", entries=[],
                                         format_version=CURRENT_REVIEW_FORMAT_VERSION).model_dump_json(),
                           make_profile())

        material = CourseMaterial(library, course)
        assign_plan = build_assignment_plan(library, course, material)
        memory.save_type_map(
            course.id, assign_plan.classify_fp,
            StoredTypeAssignments(assignments={1: ["名词解释", "简答题"]}).model_dump_json(), make_profile(),
        )
        type_planned = {p.input.target.name: p for p in plan_type_review(library, course, include_batches=False)}
        memory.save_type_review(
            course.id, "名词解释", "term", type_planned["名词解释"].fingerprint,
            StoredTypeGroup(strategy_md="名解策略", entries=[]).model_dump_json(), make_profile(),
        )

    m1_ready = client.get(f"/courses/{m1_env.course_id}/review").text
    assert "全部 1 章复习讲义已是最新" in m1_ready and "预计调用 1 次、输入约" in m1_ready
    assert ">重写本章</button>" in m1_ready
    assert 'data-confirm="重新生成「药理学总论」这一章的复习讲义？会重新调用模型。"' in m1_ready

    m2_ready_tab = client.get(f"/courses/{m1_env.course_id}/review?mode=types&type={quote('名词解释')}").text
    assert "还有 1 种题型未生成：简答题" in m2_ready_tab and "预计调用 1 次、输入约" in m2_ready_tab
    assert ">重新生成本题型</button>" in m2_ready_tab
    assert 'data-confirm="重新生成「名词解释」的复习讲义？会重新调用模型。"' in m2_ready_tab
    assert 'name="question_type" value="名词解释"' in m2_ready_tab
    assert "约 1 次调用 · 约 $" in m2_ready_tab

    m2_missing_tab = client.get(f"/courses/{m1_env.course_id}/review?mode=types&type={quote('简答题')}").text
    assert ">生成本题型</button>" in m2_missing_tab
    assert 'name="question_type" value="简答题"' in m2_missing_tab


def test_review_estimates_only_swallow_config_error(m1_env, monkeypatch):
    """[中-4] 预估只静默省略 ConfigError（模型未配），不吞掉数据损坏或逻辑 ValueError。"""
    import pytest
    from lecture_analyzer.config import ConfigError
    from lecture_analyzer.pipeline.run import LectureRunner

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        LectureRunner(m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id), report=lambda _: None).run()
        course = library.course_by_id(m1_env.course_id)
        _, planned_pts, system = views.review_book_with_plan(library, course)
        _, material, assign_plan, planned_types = views.type_review_book_with_plan(library, course)
        assert planned_pts and material.tree

        bad_cfg = m1_env.cfg.model_copy(update={"steps": {**m1_env.cfg.steps, "review": "不存在的模型档案"}})
        assert views._points_estimates(bad_cfg, planned_pts, system, False) == (None, {})
        assert views._type_estimates(bad_cfg, course, material, assign_plan, planned_types, "", 0, 1, False) == (
            None, None, "",
        )

        monkeypatch.setattr(views, "estimate_points_review",
                            lambda *_a, **_k: (_ for _ in ()).throw(ValueError("损坏的 JSON")))
        with pytest.raises(ValueError, match="损坏的 JSON"):
            views._points_estimates(m1_env.cfg, planned_pts, system, False)

        monkeypatch.setattr(views, "estimate_type_review",
                            lambda *_a, **_k: (_ for _ in ()).throw(ValueError("损坏的笔记")))
        with pytest.raises(ValueError, match="损坏的笔记"):
            views._type_estimates(m1_env.cfg, course, material, assign_plan, planned_types, "", 0, 1, False)
        assert isinstance(ConfigError("x"), ValueError)


def test_review_view_builds_course_material_and_scoring_only_once(m1_env, monkeypatch):
    """总复习双模式复用规划结果：带 cfg 算预估时只构造 1 次 CourseMaterial，模式二只调用 1 次 score_course。"""
    from lecture_analyzer.knowledge import CourseMemory
    from lecture_analyzer.pipeline import review as review_mod
    from lecture_analyzer.pipeline import review_types as review_types_mod
    from lecture_analyzer.pipeline.review_types import StoredTypeAssignments, build_assignment_plan
    from lecture_analyzer.pipeline.run import LectureRunner
    from .conftest import make_profile

    step_name = m1_env.cfg.steps["review"]
    priced_profile = m1_env.cfg.models[step_name].model_copy(
        update={"price_in": 4.0, "price_out": 20.0, "tokens_per_char": 1.2}
    )
    priced_cfg = m1_env.cfg.model_copy(update={"models": {**m1_env.cfg.models, step_name: priced_profile}})

    with Library(priced_cfg.data_dir / "lecture.db") as library:
        LectureRunner(priced_cfg, library, library.lecture_by_id(m1_env.lecture_id), report=lambda _: None).run()
        course = library.course_by_id(m1_env.course_id)

        counts = {"material": 0, "score": 0}
        real_init = review_mod.CourseMaterial.__init__
        real_score = review_types_mod.score_course

        def counted_init(self, *args, **kwargs):
            counts["material"] += 1
            return real_init(self, *args, **kwargs)

        def counted_score(*args, **kwargs):
            counts["score"] += 1
            return real_score(*args, **kwargs)

        monkeypatch.setattr(review_mod.CourseMaterial, "__init__", counted_init)
        monkeypatch.setattr(review_types_mod, "score_course", counted_score)

        # 模式一（按章节）带预估：CourseMaterial 只建 1 次
        m1_ctx = views.review_view(library, course, focus=False, mode="points", cfg=priced_cfg)
        assert counts["material"] == 1 and counts["score"] == 0
        assert m1_ctx["review_estimate"] is not None and m1_ctx["chapter_estimates"]

        # 模式二未归类（含 classify_estimate）：CourseMaterial 与 score_course 各 1 次
        counts["material"] = counts["score"] = 0
        m2_before = views.review_view(library, course, focus=False, mode="types", cfg=priced_cfg)
        assert counts["material"] == 1 and counts["score"] == 1
        assert m2_before["review_estimate"] is not None and m2_before["classify_estimate"] is not None

        # 模式二已归类（含选中题型单题型预估）：CourseMaterial 与 score_course 仍各 1 次
        assign_plan = build_assignment_plan(library, course, review_mod.CourseMaterial(library, course))
        CourseMemory(library).save_type_map(
            course.id, assign_plan.classify_fp,
            StoredTypeAssignments(assignments={1: ["名词解释"]}).model_dump_json(), make_profile(),
        )
        counts["material"] = counts["score"] = 0
        m2_after = views.review_view(library, course, focus=False, mode="types", cfg=priced_cfg)
        assert counts["material"] == 1 and counts["score"] == 1
        assert m2_after["review_estimate"] is not None and m2_after["selected_type_estimate"]


def test_focus_mode_preserves_original_chapter_anchors(m1_env, monkeypatch):
    """?focus=1 隐藏无重点的整章时，其余章节仍保留原始 1-based #ch-N 锚点与表单编号。"""
    chapters = [
        _chapter("第 1 章 绪论", "ready", [_entry(1, 1)]),
        _chapter("第 2 章 受体", "ready", [_entry(2, 3)]),
        _chapter("第 3 章 代谢", "missing", [_entry(3, 2)]),
    ]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?focus=1",
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    assert "第 1 章 绪论" not in page and 'id="ch-1"' not in page and 'href="#ch-1"' not in page
    assert 'id="ch-2"' in page and 'href="#ch-2"' in page
    assert 'id="gen-ch-2"' in page and 'form="gen-ch-2"' in page
    assert 'id="ch-3"' in page and 'href="#ch-3"' in page
    assert 'id="gen-ch-3"' in page and 'form="gen-ch-3"' in page


def test_upgradable_chapter_counts_as_generated_and_offers_rewrite(m1_env):
    """旧格式记录（材料没变、只是 v0.6.0 的旧格式）：算已生成、不算待更新，页面顶部只提示一次、单章仍可重写。"""
    from lecture_analyzer.knowledge import CourseMemory
    from lecture_analyzer.pipeline.review import StoredChapter, plan_review
    from lecture_analyzer.pipeline.run import LectureRunner
    from .conftest import make_profile

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        LectureRunner(m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id), report=lambda _: None).run()
        course = library.course_by_id(m1_env.course_id)
        [chap] = plan_review(library, course)
        # 不写 format_version：按 1 处理，指纹仍与当前材料一致 → upgradable
        CourseMemory(library).save_review(
            course.id, chap.input.chapter, chap.fingerprint,
            StoredChapter(overview_md="旧格式概览", entries=[]).model_dump_json(), make_profile(),
        )

    client = TestClient(create_app(m1_env.cfg), base_url=BASE, follow_redirects=False)
    page = client.get(f"/courses/{m1_env.course_id}/review").text
    assert "还没有生成复习讲义" not in page  # 不再当成「没生成」
    assert "旧格式概览" in page  # 旧讲义照常显示
    # 18 章逐章重复的提示改成页面顶部唯一一条（带 no-print），文案也说明「照常可用」
    assert page.count("还是旧版讲义格式，照常可用") == 1
    assert "有 1 章还是旧版讲义格式，照常可用" in page
    assert "有新版精炼格式，可以按新格式重写本章" not in page
    assert 'name="all" value="1"' in page  # 单章重写按钮带 all=1，后台才不会判成「已是最新」
    assert "生成剩余 / 更新章节" not in page  # upgradable 不计入待更新
    # 管理区不再自相矛盾：有 upgradable 时不写「已是最新」，改写「都已生成，其中 M 章可用新版精炼格式重写」
    assert "全部 1 章都已生成，其中 1 章可用新版精炼格式重写（不影响现在使用）" in page
    assert "全部 1 章复习讲义已是最新" not in page

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        context = views.review_view(library, course, focus=False)
    assert context["generated"] is True and context["ready_count"] == 1
    assert context["pending_count"] == 0 and context["stale"] == []
    assert context["upgradable"] == [chap.input.chapter]

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        context = views.review_view(library, course, focus=False)
    assert context["generated"] is True and context["ready_count"] == 1
    assert context["pending_count"] == 0 and context["stale"] == []
    assert context["upgradable"] == [chap.input.chapter]


def _seed_reviews(env):
    """处理一讲并写入模式一、模式二（含归类缓存）和已复习进度，再导出全课文件。"""
    from lecture_analyzer.books import export_course
    from lecture_analyzer.knowledge import CourseMemory
    from lecture_analyzer.pipeline.review import (
        CURRENT_REVIEW_FORMAT_VERSION, CourseMaterial, StoredChapter, plan_review,
    )
    from lecture_analyzer.pipeline.review_types import (
        CURRENT_REVIEW_FORMAT_VERSION as TYPE_FORMAT_VERSION, StoredTypeAssignments, StoredTypeGroup,
        build_assignment_plan, plan_type_review,
    )
    from lecture_analyzer.pipeline.run import LectureRunner
    from .conftest import make_profile

    with Library(env.cfg.data_dir / "lecture.db") as library:
        LectureRunner(env.cfg, library, library.lecture_by_id(env.lecture_id), report=lambda _: None).run()
        course = library.course_by_id(env.course_id)
        library.set_reviewed(course.id, "阿司匹林", True)
        memory = CourseMemory(library)
        [chap] = plan_review(library, course)
        # 新格式记录：章节与题型都是 ready（旧格式记录会显示成 upgradable，不影响删除按钮的行为）
        memory.save_review(course.id, chap.input.chapter, chap.fingerprint,
                           StoredChapter(overview_md="概览", entries=[],
                                         format_version=CURRENT_REVIEW_FORMAT_VERSION).model_dump_json(),
                           make_profile())

        material = CourseMaterial(library, course)
        assign_plan = build_assignment_plan(library, course, material)
        memory.save_type_map(
            course.id, assign_plan.classify_fp,
            StoredTypeAssignments(assignments={1: ["名词解释", "简答题"]}).model_dump_json(), make_profile(),
        )
        type_planned = {p.input.target.name: p for p in plan_type_review(library, course, include_batches=False)}
        for name, key in (("名词解释", "term"), ("简答题", "short")):
            memory.save_type_review(
                course.id, name, key, type_planned[name].fingerprint,
                StoredTypeGroup(strategy_md=f"{name}策略", entries=[],
                                format_version=TYPE_FORMAT_VERSION).model_dump_json(), make_profile(),
            )
        export_course(library, env.cfg.data_dir, course)
        return chap.input.chapter


def test_remove_review_clears_db_exports_preserves_progress_and_blocks_active_job(m1_env):
    """remove_review 同步清理库记录、book.json 与导出的 Markdown，不删已复习进度，且受活动总复习任务保护。"""
    import json
    import pytest

    from lecture_analyzer.books import remove_review
    from lecture_analyzer.jobs import JobStore
    from lecture_analyzer.knowledge import CourseMemory
    from lecture_analyzer.library import LibraryError

    chapter_name = _seed_reviews(m1_env)
    folder = m1_env.cfg.data_dir / "books" / "药理学"
    assert (folder / "总复习.md").exists()
    assert (folder / "总复习-按题型.md").exists()

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        store = JobStore(library)
        job = store.add(course, "review", {"mode": "points"})
        with pytest.raises(LibraryError, match="正被后台任务用到"):
            remove_review(library, m1_env.cfg.data_dir, course, mode="points")
        store.cancel(job.id)

        # 1) 删除单章（本课仅一章）：总复习.md 删除，模式二与已复习进度完好
        res_ch = remove_review(library, m1_env.cfg.data_dir, course, mode="points", chapter=chapter_name)
        assert res_ch.chapters == 1 and res_ch.deleted
        assert not CourseMemory(library).reviews(course.id)
        assert not (folder / "总复习.md").exists()
        assert (folder / "总复习-按题型.md").exists()
        assert "阿司匹林" in library.reviewed_names(course.id)

        # 2) 删除单个题型：保留另一个题型和自动归类缓存
        res_one = remove_review(library, m1_env.cfg.data_dir, course, mode="types", question_type="名词解释")
        assert res_one.types == 1 and not res_one.cleared_type_map
        assert list(CourseMemory(library).type_reviews(course.id)) == ["简答题"]
        assert CourseMemory(library).type_map(course.id) is not None
        assert (folder / "总复习-按题型.md").exists()
        assert "简答题" in (folder / "总复习-按题型.md").read_text(encoding="utf-8")

        # 3) 删除全部按题型复习：清掉剩余题型和自动归类缓存，删掉 总复习-按题型.md，并从 book.json 移除 review_by_type
        res_all_types = remove_review(library, m1_env.cfg.data_dir, course, mode="types")
        assert res_all_types.types == 1 and res_all_types.cleared_type_map
        assert not CourseMemory(library).type_reviews(course.id)
        assert CourseMemory(library).type_map(course.id) is None
        assert not (folder / "总复习-按题型.md").exists()
        book = json.loads((folder / "book.json").read_text(encoding="utf-8"))
        assert "review_by_type" not in book
        assert all(item["state"] == "missing" for item in book["review"])
        assert "阿司匹林" in library.reviewed_names(course.id)


def test_review_delete_routes_and_buttons(m1_env):
    """课程页和总复习页渲染删除按钮；POST /review/delete 校验 CSRF、支持单章/单题型/整模式删除与回跳。"""
    chapter_name = _seed_reviews(m1_env)
    folder = m1_env.cfg.data_dir / "books" / "药理学"
    client = TestClient(create_app(m1_env.cfg), base_url=BASE, follow_redirects=False)

    course_html = client.get(f"/courses/{m1_env.course_id}").text
    csrf = re.search(r'name="csrf"\s+value="([^"]+)"', course_html).group(1)
    assert f'action="/courses/{m1_env.course_id}/review/delete"' in course_html
    assert "删除总复习" in course_html and "删除按题型复习" in course_html

    m1_html = client.get(f"/courses/{m1_env.course_id}/review").text
    assert len(_ids(m1_html)) == len(set(_ids(m1_html)))
    assert "删除全部总复习" in m1_html and "删除本章" in m1_html

    m2_html = client.get(f"/courses/{m1_env.course_id}/review?mode=types&type={quote('名词解释')}").text
    assert len(_ids(m2_html)) == len(set(_ids(m2_html)))
    assert "删除按题型复习" in m2_html and "删除本题型" in m2_html

    # 缺少 CSRF 拒绝；非法 mode 400
    assert client.post(f"/courses/{m1_env.course_id}/review/delete", data={"mode": "points"}).status_code == 403
    assert client.post(f"/courses/{m1_env.course_id}/review/delete", data={"csrf": csrf, "mode": "bad"}).status_code == 400

    # 1) 按题型删单个题型：保留 mode=types、type 和 focus=1
    r1 = client.post(
        f"/courses/{m1_env.course_id}/review/delete",
        data={"csrf": csrf, "mode": "types", "question_type": "名词解释", "focus": "1"},
    )
    assert r1.status_code == 303
    assert r1.headers["location"] == f"/courses/{m1_env.course_id}/review?mode=types&type={quote('名词解释')}&focus=1"
    after_one = client.get(r1.headers["location"]).text
    assert "已删除「名词解释」的复习讲义" in after_one
    # 删除 / 重写按钮都收进「管理按题型复习」，列出全部题型：只能核对被删的那一种不再有删除入口
    assert 'data-confirm="删除「名词解释」的复习讲义？各讲笔记和「已复习」进度不会受影响。"' not in after_one

    # 2) 从课程页删除全部重点知识点总复习：回跳到课程页 #review-modes，且删除 总复习.md
    r2 = client.post(
        f"/courses/{m1_env.course_id}/review/delete",
        data={"csrf": csrf, "mode": "points", "back": "course"},
    )
    assert r2.status_code == 303 and r2.headers["location"] == f"/courses/{m1_env.course_id}#review-modes"
    assert not (folder / "总复习.md").exists()
    course_after = client.get(f"/courses/{m1_env.course_id}").text
    assert "已删除全部 1 章总复习讲义" in course_after
    assert "重点知识点：已生成 0/1 章" in course_after
    assert "删除总复习" not in course_after and "删除按题型复习" in course_after

    # 3) 删除全部按题型复习：回跳到 mode=types，且删除 总复习-按题型.md 与按钮
    r3 = client.post(
        f"/courses/{m1_env.course_id}/review/delete",
        data={"csrf": csrf, "mode": "types"},
    )
    assert r3.status_code == 303 and r3.headers["location"] == f"/courses/{m1_env.course_id}/review?mode=types"
    assert not (folder / "总复习-按题型.md").exists()
    m2_after = client.get(r3.headers["location"]).text
    assert "删除按题型复习" not in m2_after and "删除本题型" not in m2_after
    assert chapter_name  # sanity check




# ---------- 第四轮：删除按钮 / 确认语边界 ----------


def _prepare_lecture(env) -> None:
    """跑通一讲的整合流程（之后可以在自己的书库连接里读课程记忆）。"""
    from lecture_analyzer.pipeline.run import LectureRunner

    with Library(env.cfg.data_dir / "lecture.db") as library:
        LectureRunner(env.cfg, library, library.lecture_by_id(env.lecture_id), report=lambda _: None).run()


def _save_type_map(library, course) -> None:
    """只写入题型自动归类缓存，不生成任何按题型讲义。"""
    from lecture_analyzer.knowledge import CourseMemory
    from lecture_analyzer.pipeline.review import CourseMaterial
    from lecture_analyzer.pipeline.review_types import StoredTypeAssignments, build_assignment_plan
    from .conftest import make_profile

    assign_plan = build_assignment_plan(library, course, CourseMaterial(library, course))
    CourseMemory(library).save_type_map(
        course.id, assign_plan.classify_fp,
        StoredTypeAssignments(assignments={1: ["名词解释"]}).model_dump_json(), make_profile(),
    )


def test_types_page_shows_orphan_stored_review_as_delete(m1_env):
    """活跃题型全部未生成、没有归类缓存、库里却有残留按题型讲义时：显示删除按钮，不出现只清缓存的确认语。"""
    from lecture_analyzer.knowledge import CourseMemory
    from lecture_analyzer.pipeline.review_types import StoredTypeGroup
    from .conftest import make_profile

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        _prepare_lecture(m1_env)
        course = library.course_by_id(m1_env.course_id)
        memory = CourseMemory(library)
        # 旧版自定义题型的残留讲义：不属于当前考试方案里的活跃题型，也没有自动归类缓存
        memory.save_type_review(course.id, "旧版题型", "term", "旧指纹",
                                StoredTypeGroup(strategy_md="旧策略", entries=[]).model_dump_json(), make_profile())
        assert memory.type_map(course.id) is None

    client = TestClient(create_app(m1_env.cfg), base_url=BASE, follow_redirects=False)
    page = client.get(f"/courses/{m1_env.course_id}/review?mode=types").text
    assert "清除本课的题型自动归类缓存？" not in page
    assert "删除按题型复习" in page and "清除自动归类" not in page
    assert ("data-confirm=\"删除本课残留的按题型总复习讲义和自动归类缓存？"
            "导出的 总复习-按题型.md 也会删除，各讲笔记和「已复习」进度不会受影响。\"") in page
    assert 'id="del-review-types"' in page


def test_types_page_clears_only_type_map_when_no_stored_review(m1_env):
    """只有自动归类缓存、没有残留讲义时：仍然只说清缓存，按钮是「清除自动归类」。"""
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        _prepare_lecture(m1_env)
        course = library.course_by_id(m1_env.course_id)
        _save_type_map(library, course)

    client = TestClient(create_app(m1_env.cfg), base_url=BASE, follow_redirects=False)
    page = client.get(f"/courses/{m1_env.course_id}/review?mode=types").text
    assert "清除自动归类" in page and "删除按题型复习" not in page
    assert 'data-confirm="清除本课的题型自动归类缓存？各讲笔记和「已复习」进度不会受影响。"' in page
    assert 'id="del-review-types"' in page


def test_course_page_confirm_only_clears_type_map(m1_env):
    """只剩自动归类缓存时，课程页确认语只说清缓存，不再声称会删除 总复习-按题型.md。"""
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        _prepare_lecture(m1_env)
        course = library.course_by_id(m1_env.course_id)
        _save_type_map(library, course)

    client = TestClient(create_app(m1_env.cfg), base_url=BASE, follow_redirects=False)
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert "清除自动归类" in page
    assert 'data-confirm="清除本课的题型自动归类缓存？各讲笔记和「已复习」进度不会受影响。"' in page
    assert "删除本课已生成的全部按题型总复习讲义和自动归类缓存？" not in page
    assert "总复习-按题型.md" not in page


def test_residual_review_delete_without_chapters_redirects_to_existing_anchor(m1_env):
    """无章节状态（没有课程记忆）时的残留总复习删除表单：回跳到页面上确实存在的锚点。"""
    from lecture_analyzer.knowledge import CourseMemory
    from lecture_analyzer.pipeline.review import StoredChapter
    from .conftest import make_profile

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        CourseMemory(library).save_review(
            course.id, "旧章节", "旧指纹", StoredChapter(overview_md="旧概览", entries=[]).model_dump_json(),
            make_profile(),
        )

    client = TestClient(create_app(m1_env.cfg), base_url=BASE, follow_redirects=False)
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert "删除残留总复习" in page
    assert 'id="analysis"' in page and 'id="review-modes"' not in page
    assert '<input type="hidden" name="back" value="analysis">' in page
    csrf = re.search(r'name="csrf"\s+value="([^"]+)"', page).group(1)

    response = client.post(f"/courses/{m1_env.course_id}/review/delete",
                           data={"csrf": csrf, "mode": "both", "back": "analysis"})
    assert response.status_code == 303
    assert response.headers["location"] == f"/courses/{m1_env.course_id}#analysis"
    assert 'id="analysis"' in client.get(response.headers["location"]).text


def test_remove_review_only_clearing_type_map_skips_export(m1_env, monkeypatch):
    """只清掉自动归类缓存、没删到讲义也没有残留导出文件时，不再整课重导。"""
    from lecture_analyzer import books
    from lecture_analyzer.knowledge import CourseMemory

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        _prepare_lecture(m1_env)
        course = library.course_by_id(m1_env.course_id)
        _save_type_map(library, course)
        folder = m1_env.cfg.data_dir / "books" / "药理学"
        assert not (folder / "总复习-按题型.md").exists()

        calls: list[tuple] = []
        monkeypatch.setattr(books, "export_course", lambda *args, **kwargs: calls.append(args))
        result = books.remove_review(library, m1_env.cfg.data_dir, course, mode="types")

        assert result.chapters == 0 and result.types == 0 and result.cleared_type_map
        assert calls == []
        assert CourseMemory(library).type_map(course.id) is None


def test_progress_skips_transcript_segments_on_types_page_and_reviewed_toggle(m1_env, monkeypatch):
    """按题型页与「已复习」勾选不再为进度统计读全课转写片段（不调用 kp_time），进度数字与旧口径一致。"""
    from lecture_analyzer.knowledge import CourseMemory, LectureCache

    _prepare_lecture(m1_env)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        # 旧口径（带转写时间戳的 _kp_chapters）统计一次作为期望值
        expected = views.progress([row for _, rows in views._kp_chapters(library, course) for row in rows])
        kp_name = CourseMemory(library).tree(course)[0].name

    client = TestClient(create_app(m1_env.cfg), base_url=BASE, follow_redirects=False)
    csrf = re.search(r'name="csrf"\s+value="([^"]+)"', client.get(f"/courses/{m1_env.course_id}").text).group(1)

    calls: list[tuple[int, int | None]] = []
    real_kp_time = LectureCache.kp_time

    def counted_kp_time(self, lecture_id, note_index):
        calls.append((lecture_id, note_index))
        return real_kp_time(self, lecture_id, note_index)

    monkeypatch.setattr(LectureCache, "kp_time", counted_kp_time)

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        assert views.course_progress(library, course) == expected
    assert calls == []

    assert client.get(f"/courses/{m1_env.course_id}/review?mode=types").status_code == 200
    assert calls == []

    toggled = client.post(
        f"/courses/{m1_env.course_id}/reviewed",
        data={"csrf": csrf, "name": kp_name, "key": "1", "reviewed": "1"},
        headers={"accept": "application/json"},
    )
    assert toggled.status_code == 200 and toggled.json()["ok"] is True
    assert calls == []

    # 勾选后接口返回的进度仍与旧口径一致（只在最后一步按旧口径算期望值，所以上面先断言没有读转写片段）
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        after = views.progress([row for _, rows in views._kp_chapters(library, course) for row in rows])
    assert after["kp_reviewed"] == expected["kp_reviewed"] + 1
    assert {field: toggled.json()[field] for field in after} == after
