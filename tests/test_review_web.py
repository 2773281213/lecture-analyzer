"""总复习 Web 视图层测试：视图上下文、mode=types 路由与按题型 Markdown 下载。"""

import re
from urllib.parse import quote

from fastapi.testclient import TestClient

from lecture_analyzer.web import review_page
from lecture_analyzer.library import Library
from lecture_analyzer.pipeline.review import ChapterView, EntryView
from lecture_analyzer.pipeline.review_types import TypeEntryView, TypeGroupView, TypeReviewBook
from lecture_analyzer.web import create_app
from lecture_analyzer.web import views

from .conftest import dialog, notice

BASE = "http://127.0.0.1"


def _entry(key: int, priority: int, reviewed: bool = False) -> EntryView:
    return EntryView(
        key=key, name=f"知识点{key}", aliases=(), norm_name=f"知识点{key}", priority=priority,
        summary_md="", generated=False, reviewed=reviewed, sources=[], quotes=[], examples=[],
    )


def _chapter(name: str, state: str, entries: list[EntryView]) -> ChapterView:
    return ChapterView(chapter=name, overview_md="", entries=entries, state=state, generated_at="", model="")


def _view(env, **options) -> dict:
    with Library(env.cfg.data_dir / "lecture.db") as library:
        return review_page.review_view(library, library.course_by_id(env.course_id), **options)


def test_review_view_reports_missing_and_stale_separately(m1_env, monkeypatch):
    """一章写好、一章没写、一章旧了：分开统计，页顶只提旧了的那一章。"""
    chapters = [_chapter("第一章", "ready", [_entry(1, 3)]), _chapter("第二章", "missing", []),
                _chapter("第三章", "stale", [_entry(2, 3)])]
    monkeypatch.setattr(review_page, "review_book_with_plan", lambda library, course: (chapters, [], ""))
    result = _view(m1_env)
    assert result["written"] == 2 and result["has_stored"]
    assert result["missing"] == ["第二章"] and result["stale"] == ["第三章"]
    # 旧了的章照样显示旧讲义，不能说成「显示的是笔记」
    assert result["notice"].title.startswith("有 1 章讲义写好以后") and "旧讲义" in result["notice"].text


def test_focus_starts_at_stressed_and_keeps_the_rest_on_the_page(m1_env, monkeypatch):
    """?focus=1 打开时停在「强调过」：priority 3 和 2 算在内，1 和 0 仍在页面里，换成「全部」就看得到。"""
    chapters = [_chapter("第一章", "ready", [_entry(1, 3), _entry(2, 2), _entry(3, 1), _entry(4, 0)])]
    monkeypatch.setattr(review_page, "review_book_with_plan", lambda library, course: (chapters, [], ""))
    focused = _view(m1_env, focus=True)
    assert focused["start"] == review_page.STRESSED
    levels = [item.entry.level for section in focused["sections"] for item in section.items]
    assert levels == [3, 2, 1, 0]
    assert focused["counts"][2] == 2 and focused["total"] == 4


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
        monkeypatch.setattr(review_page if hasattr(review_page, name) else views, name, value)
    client = TestClient(create_app(env.cfg), base_url=BASE, follow_redirects=False)
    response = client.get(path)
    assert response.status_code == 200
    return response.text


def _row(box: str, name: str) -> str:
    """「讲义」弹框里某一章、某一种题型那一行。"""
    return next(row for row in re.findall(r"<tr>.*?</tr>", box, re.S) if f"<td>{name}" in row)


def _ids(page: str) -> list[str]:
    return re.findall(r'\sid="([^"]+)"', page)


def test_partial_missing_chapters_can_be_written_all_at_once_or_one_by_one(m1_env, monkeypatch):
    """部分章节没写讲义时，「讲义」里既能写完剩下的，也能单写那一章，并标出「还没写」。"""
    chapters = [_chapter("第一章", "ready", [_entry(1, 3)]), _chapter("第二章", "missing", [_entry(2, 2)])]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    box = dialog(page, "handout")
    assert f'action="/courses/{m1_env.course_id}/review/generate"' in box
    assert ">写完剩下的</button>" in box
    ready, missing = _row(box, "第一章"), _row(box, "第二章")
    assert "<td>最新</td>" in ready and ">重写这一章</button>" in ready and ">删除</button>" in ready
    assert "<td>还没写</td>" in missing and ">写这一章</button>" in missing and "删除" not in missing


def test_all_ready_chapters_show_regenerate_all_button(m1_env, monkeypatch):
    """全部写好时页顶不出声；「全部重写」要先确认，并带 all=1。"""
    chapters = [_chapter("第一章", "ready", [_entry(1, 3)])]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    box = dialog(page, "handout")
    assert '<button class="btn line" name="all" value="1">全部重写</button>' in box
    assert 'data-confirm="全部重写会换掉现在的讲义。确定吗？"' in box
    assert not notice(page) and "写完剩下的" not in page and "更新讲义" not in page


def _type_entry(key: int, priority: int) -> TypeEntryView:
    return TypeEntryView(key=key, name=f"知识点{key}", aliases=(), norm_name=f"知识点{key}", priority=priority,
                         answer_md=f"知识点{key}的答题要点", generated=True, reviewed=False, sources=[], quotes=[],
                         examples=[])


def _group(name: str, key: str, entries: list[TypeEntryView], extra: list[TypeEntryView] = (),
           state: str = "ready") -> TypeGroupView:
    return TypeGroupView(question_type=name, type_key=key, plan_row=None, rules=(), strategy_md="先写定义再写要点",
                         entries=entries, extra_entries=list(extra), state=state, generated_at="", model="")


def test_mode_types_page_lists_every_type_with_recall_label_and_generic_notice(m1_env, monkeypatch):
    """按题型一页放全：每种题型一节，编号不重复，带各自的自测提示；?type= 只决定打开时停在哪一节。"""
    book = TypeReviewBook(
        groups=[_group("名词解释", "term", [_type_entry(1, 3)]),
                _group("简答题", "short", [_type_entry(1, 3), _type_entry(2, 2)], extra=[_type_entry(3, 1)])],
        generic=True, classified=2, unclassified_pending=0, single_type_hint=False,
    )
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=types",
                 type_review_book_with_plan=lambda library, course: (book, None, None, []))
    ids = _ids(page)
    assert len(ids) == len(set(ids))
    assert {"t-1", "t-1-k-1", "t-2", "t-2-k-1", "t-2-k-2"} <= set(ids) and "k-1" not in ids
    assert 'data-open-at=""' in page
    assert "想一想定义，再看答案" in page and "想一想分几点答，再看答案" in page
    assert "知识点1的答题要点" in page and "知识点2的答题要点" in page
    assert f'href="/courses/{m1_env.course_id}/review?mode=points#k-1">看笔记里怎么写的</a>' in page
    assert "还没填考什么题型" in page and "按你们的题型重新分" in page
    # 可能出成简答题的那一条，折叠着给出链接
    extra = page[page.index("也可能出成简答题的 1 个"):]
    assert f'href="/courses/{m1_env.course_id}/review?mode=points#k-3">知识点3</a>' in extra[:300]
    assert '<input type="hidden" name="mode" value="types">' in dialog(page, "handout")
    assert not notice(page)  # 都写好了，不出声

    linked = _page(m1_env, monkeypatch,
                   f"/courses/{m1_env.course_id}/review?mode=types&type={quote('简答题')}",
                   type_review_book_with_plan=lambda library, course: (book, None, None, []))
    assert 'data-open-at="t-2"' in linked and 'id="t-1-k-1"' in linked and 'id="t-2-k-2"' in linked


def test_single_type_page_has_no_type_picker_and_one_scope_row(m1_env, monkeypatch):
    """只有一种题型时：打印里「哪一节」只有这一种，看哪些只在目录里有一排，条上写着第几个。"""
    book = TypeReviewBook(
        groups=[_group("简答题", "short", [_type_entry(1, 3)])],
        generic=False, classified=0, unclassified_pending=0, single_type_hint=True,
    )
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=types&type={quote('简答题')}",
                 type_review_book_with_plan=lambda library, course: (book, None, None, []))
    assert dialog(page, "export").split('name="part"', 1)[1].split("</select>", 1)[0].count("<option") == 2
    toc = page[page.index('id="toc"'):page.index("</main>")]
    assert re.findall(r'data-scope="(\w+)"', toc) == ["all", "unseen"]  # 和「全部」一样多的不列
    assert 'class="nth"' in page and 'class="tally"' in page
    assert "只填了「简答题」一种题型" in page


def test_mode_types_unknown_type_and_focus_behavior(m1_env, monkeypatch):
    """不存在的 ?type= 从头看；?focus=1 只看重点；一条重点都没有时改看「全部」，不会打开就是空的。"""
    book = TypeReviewBook(
        groups=[_group("填空题", "fill", [_type_entry(1, 1)]),
                _group("论述题", "essay", [_type_entry(2, 3)])],
        generic=False, classified=0, unclassified_pending=0, single_type_hint=False,
    )
    base = f"/courses/{m1_env.course_id}/review?mode=types"
    fallback = _page(m1_env, monkeypatch, f"{base}&type={quote('不存在')}",
                     type_review_book_with_plan=lambda library, course: (book, None, None, []))
    assert 'data-open-at=""' in fallback and 'data-scope="all" data-start="t-1-k-1"' in fallback
    assert 'id="t-1-k-1"' in fallback and 'id="t-2-k-2"' in fallback

    focused = _page(m1_env, monkeypatch, f"{base}&focus=1",
                    type_review_book_with_plan=lambda library, course: (book, None, None, []))
    assert 'data-scope="key" data-start="t-2-k-2"' in focused and "想一想答题提纲，再看答案" in focused
    assert dialog(focused, "handout").count("<td>最新</td>") == 2

    only_low = TypeReviewBook(
        groups=[_group("填空题", "fill", [_type_entry(1, 1)]), _group("选择题", "choice", [_type_entry(2, 1)])],
        generic=False, classified=0, unclassified_pending=0, single_type_hint=False,
    )
    no_focus = _page(m1_env, monkeypatch, f"{base}&focus=1",
                     type_review_book_with_plan=lambda library, course: (only_low, None, None, []))
    assert 'data-scope="all" data-start="t-1-k-1"' in no_focus and ">全部重写</button>" in dialog(no_focus, "handout")


def test_empty_course_hides_generate_buttons_and_all_stale_shows_update(m1_env, monkeypatch):
    """空课程两种模式都不渲染生成按钮；模式二全部题型 stale 时提示待更新而非未生成。"""
    empty_m1 = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                     review_book_with_plan=lambda library, course: ([], [], ""))
    assert f'action="/courses/{m1_env.course_id}/review/generate"' not in empty_m1
    assert "还没有考点" in empty_m1 and "录音整理好一讲，这里就有内容了。" in empty_m1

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
    assert dialog(stale_page, "handout").count("<td>旧了，笔记更新过</td>") == 2 and "还没写" not in stale_page
    # 这门课没有知识点，2 个待分的就是全部：说整门课要重新判断，并带上答案旧了
    assert "题型要重新判断一次" in notice(stale_page) and "2 种题型的答案写好以后笔记又更新过" in notice(stale_page)
    assert "更新题型和答案" in notice(stale_page) and ">更新答案</button>" in dialog(stale_page, "handout")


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
        CURRENT_REVIEW_FORMAT_VERSION, CourseMaterial, StoredChapter, plan_review,
    )
    from lecture_analyzer.pipeline.review_types import (
        StoredTypeAssignments, StoredTypeGroup, build_assignment_plan, plan_type_review,
    )
    from lecture_analyzer.pipeline.run import LectureRunner
    from .conftest import judge_by_notes, make_profile

    step_name = m1_env.cfg.steps["review"]
    priced_profile = m1_env.cfg.models[step_name].model_copy(
        update={"price_in": 4.0, "price_out": 20.0, "tokens_per_char": 1.2}
    )
    priced_cfg = m1_env.cfg.model_copy(update={"models": {**m1_env.cfg.models, step_name: priced_profile}})

    with Library(priced_cfg.data_dir / "lecture.db") as library:
        LectureRunner(priced_cfg, library, library.lecture_by_id(m1_env.lecture_id), report=lambda _: None).run()

    client = TestClient(create_app(priced_cfg), base_url=BASE, follow_redirects=False)

    # 1) 模式一未生成：顶部显示全量预估，单章标题旁显示「生成本章」与单章预估
    m1_missing = dialog(client.get(f"/courses/{m1_env.course_id}/review").text, "handout")
    assert "大约要几分钟，大约花 $" in m1_missing
    assert "大约 1 步，$" in m1_missing
    assert ">写这一章</button>" in _row(m1_missing, "药理学总论")
    assert 'name="chapter" value="药理学总论"' in _row(m1_missing, "药理学总论")

    # 2) 模式二未归类且无有效题型：顶部显示先归类预估与「仅自动归类」次按钮
    m2_unclassified = client.get(f"/courses/{m1_env.course_id}/review?mode=types").text
    assert "先通读全课判断题型，再分几步写答案" in m2_unclassified
    assert 'name="classify_only" value="1"' in m2_unclassified
    assert "只分题型，不写答案" in dialog(m2_unclassified, "handout")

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

        judge_by_notes(library, course, {1: ["名词解释", "简答题"]})
        type_planned = {p.input.target.name: p for p in plan_type_review(library, course, include_batches=False)}
        memory.save_type_review(
            course.id, "名词解释", "term", type_planned["名词解释"].fingerprint,
            StoredTypeGroup(strategy_md="名解策略", entries=[]).model_dump_json(), make_profile(),
        )

    m1_ready = dialog(client.get(f"/courses/{m1_env.course_id}/review?mode=points").text, "handout")
    assert ">全部重写</button>" in m1_ready and "大约要几分钟" in m1_ready
    row = _row(m1_ready, "药理学总论")
    assert 'name="all" value="1">重写这一章</button>' in row and "大约 1 步，$" in row
    assert 'data-confirm="重写会换掉现在的「药理学总论」。确定吗？"' in row

    types_page = client.get(f"/courses/{m1_env.course_id}/review?mode=types").text
    m2 = dialog(types_page, "handout")
    assert "1 种题型的答案还没写" in notice(types_page) and "写 1 种题型" in notice(types_page)
    assert "大约要几分钟" in m2
    ready, missing = _row(m2, "名词解释"), _row(m2, "简答题")
    assert 'name="all" value="1">重写这一种</button>' in ready and "大约 1 步，$" in ready
    assert 'data-confirm="重写会换掉现在的「名词解释」。确定吗？"' in ready
    assert 'name="question_type" value="名词解释"' in ready
    assert ">写这一种</button>" in missing and 'name="question_type" value="简答题"' in missing
    assert "大约 1 步，$" in missing and "data-confirm" not in missing


def test_review_estimates_only_swallow_config_error(m1_env, monkeypatch):
    """[中-4] 预估只静默省略 ConfigError（模型未配），不吞掉数据损坏或逻辑 ValueError。"""
    import pytest
    from lecture_analyzer.config import ConfigError
    from lecture_analyzer.pipeline.run import LectureRunner

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        LectureRunner(m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id), report=lambda _: None).run()
        course = library.course_by_id(m1_env.course_id)
        _, planned_pts, system = review_page.review_book_with_plan(library, course)
        book, material, assign_plan, planned_types = review_page.type_review_book_with_plan(library, course)
        assert planned_pts and material.tree

        bad_cfg = m1_env.cfg.model_copy(update={"steps": {**m1_env.cfg.steps, "review": "不存在的模型档案"}})
        assert review_page._points_estimates(bad_cfg, planned_pts, system, False) == (None, {})
        assert review_page._type_estimates(bad_cfg, course, material, assign_plan, planned_types, book, book.groups, False) == (
            None, None, {},
        )

        monkeypatch.setattr(review_page, "estimate_points_review",
                            lambda *_a, **_k: (_ for _ in ()).throw(ValueError("损坏的 JSON")))
        with pytest.raises(ValueError, match="损坏的 JSON"):
            review_page._points_estimates(m1_env.cfg, planned_pts, system, False)

        monkeypatch.setattr(review_page, "estimate_type_review",
                            lambda *_a, **_k: (_ for _ in ()).throw(ValueError("损坏的笔记")))
        with pytest.raises(ValueError, match="损坏的笔记"):
            review_page._type_estimates(m1_env.cfg, course, material, assign_plan, planned_types, book, book.groups, False)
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
        m1_ctx = review_page.review_view(library, course, focus=False, mode="points", cfg=priced_cfg)
        assert counts["material"] == 1 and counts["score"] == 0
        assert m1_ctx["estimate"] is not None and m1_ctx["estimates"]

        # 模式二未归类（含 classify_estimate）：CourseMaterial 与 score_course 各 1 次
        counts["material"] = counts["score"] = 0
        m2_before = review_page.review_view(library, course, focus=False, mode="types", cfg=priced_cfg)
        assert counts["material"] == 1 and counts["score"] == 1
        assert m2_before["estimate"] is not None and m2_before["classify_estimate"] is not None

        # 模式二已归类（含逐个题型的预估）：CourseMaterial 与 score_course 仍各 1 次
        assign_plan = build_assignment_plan(library, course, review_mod.CourseMaterial(library, course))
        CourseMemory(library).save_type_map(
            course.id, assign_plan.classify_fp,
            StoredTypeAssignments(assignments={1: ["名词解释"]}).model_dump_json(), make_profile(),
        )
        counts["material"] = counts["score"] = 0
        m2_after = review_page.review_view(library, course, focus=False, mode="types", cfg=priced_cfg)
        assert counts["material"] == 1 and counts["score"] == 1
        assert m2_after["estimate"] is not None and m2_after["estimates"]


def test_focus_mode_preserves_original_chapter_anchors(m1_env, monkeypatch):
    """?focus=1 时没有重点的章只是先不显示：#ch-N 编号和不带 focus 时一样，旧链接不会错位。"""
    chapters = [
        _chapter("第 1 章 绪论", "ready", [_entry(1, 1)]),
        _chapter("第 2 章 受体", "ready", [_entry(2, 3)]),
        _chapter("第 3 章 代谢", "missing", [_entry(3, 2)]),
    ]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?focus=1",
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    for number, name in ((1, "第 1 章 绪论"), (2, "第 2 章 受体"), (3, "第 3 章 代谢")):
        section = page[page.index(f'id="ch-{number}"'):][:200]
        assert name in section and f'data-part="ch-{number}"' in page
        assert f'name="chapter" value="{name}"' in dialog(page, "handout")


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
    assert "旧格式概览" in page  # 旧讲义照常显示
    assert not notice(page)  # 旧格式不影响使用，页顶不提
    row = _row(dialog(page, "handout"), chap.input.chapter)
    assert "最新（以前的格式，可以重写）" in row
    assert 'name="all" value="1">重写这一章</button>' in row  # 带 all=1，后台才不会判成「已是最新」
    assert "写完剩下的" not in page and "更新讲义" not in page  # 不计入要更新的

    context = _view(m1_env)
    assert context["written"] == 1 and context["stale"] == [] and context["missing"] == []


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
        with pytest.raises(LibraryError, match="还有别的事要用"):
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


def _unconfirmed_deletes(page: str) -> list[str]:
    """没有先确认的删除表单。"""
    return [form for form in re.findall(r"<form[^>]*>", page) if "/review/delete" in form and "data-confirm" not in form]


def test_review_delete_routes_and_buttons(m1_env):
    """总复习页渲染删除按钮（课程页不再有）；POST /review/delete 校验 CSRF、支持单章/单题型/整模式删除与回跳。"""
    chapter_name = _seed_reviews(m1_env)
    folder = m1_env.cfg.data_dir / "books" / "药理学"
    client = TestClient(create_app(m1_env.cfg), base_url=BASE, follow_redirects=False)

    course_html = client.get(f"/courses/{m1_env.course_id}").text
    csrf = re.search(r'name="csrf"\s+value="([^"]+)"', course_html).group(1)
    assert f'action="/courses/{m1_env.course_id}/review/delete"' not in course_html  # 都在复习页里删

    m1_html = client.get(f"/courses/{m1_env.course_id}/review").text
    assert len(_ids(m1_html)) == len(set(_ids(m1_html)))
    m1_box = dialog(m1_html, "handout")
    # 删除前都要确认，并说清楚导出文件会一起删、笔记和看过的记录不动
    assert f'data-confirm="删掉「{chapter_name}」的讲义以后找不回来，想要只能重写。笔记和看过的记录不受影响。"' in _row(m1_box, chapter_name)
    assert 'data-confirm="删掉全部讲义以后，找不回来。书库里导出的旧文件也会一起删掉，笔记和看过的记录不受影响。"' in m1_box
    assert _unconfirmed_deletes(m1_html) == []

    m2_html = client.get(f"/courses/{m1_env.course_id}/review?mode=types&type={quote('名词解释')}").text
    assert len(_ids(m2_html)) == len(set(_ids(m2_html)))
    m2_box = dialog(m2_html, "handout")
    assert 'data-confirm="删掉「名词解释」的讲义以后找不回来，想要只能重写。笔记和看过的记录不受影响。"' in _row(m2_box, "名词解释")
    assert ">删除全部答案</button>" in m2_box and "书库里导出的旧文件也会一起删掉" in m2_box
    assert _unconfirmed_deletes(m2_html) == []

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
    assert "已删除「名词解释」的讲义" in after_one
    gone, kept = _row(dialog(after_one, "handout"), "名词解释"), _row(dialog(after_one, "handout"), "简答题")
    assert ">删除</button>" not in gone and ">写这一种</button>" in gone and ">删除</button>" in kept

    # 2) 旧页面带 back=course 删除全部重点知识点总复习：旧锚点 #review-modes 打开时转到复习页，且删除 总复习.md
    r2 = client.post(
        f"/courses/{m1_env.course_id}/review/delete",
        data={"csrf": csrf, "mode": "points", "back": "course"},
    )
    assert r2.status_code == 303 and r2.headers["location"] == f"/courses/{m1_env.course_id}#review-modes"
    assert not (folder / "总复习.md").exists()
    course_after = client.get(f"/courses/{m1_env.course_id}").text
    assert "已删除全部 1 章讲义" in course_after
    assert '"review-modes": url + "/review"' in course_after  # 课程页开头的脚本负责转过去
    m1_after = client.get(f"/courses/{m1_env.course_id}/review?mode=points").text
    assert "review/delete" not in m1_after and ">写成讲义</button>" in m1_after
    assert "删除全部答案" in client.get(f"/courses/{m1_env.course_id}/review?mode=types").text

    # 3) 删除全部按题型复习：回跳到 mode=types，且删除 总复习-按题型.md 与按钮
    r3 = client.post(
        f"/courses/{m1_env.course_id}/review/delete",
        data={"csrf": csrf, "mode": "types"},
    )
    assert r3.status_code == 303 and r3.headers["location"] == f"/courses/{m1_env.course_id}/review?mode=types"
    assert not (folder / "总复习-按题型.md").exists()
    m2_after = client.get(r3.headers["location"]).text
    assert "review/delete" not in m2_after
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
    box = dialog(page, "handout")
    assert ">删除全部答案</button>" in box and "清掉自动分好的题型" not in page
    row = _row(box, "旧版题型")  # 也能只删这一种；没有知识点归它，所以不给重写
    assert ">删除</button>" in row and "review/generate" not in row
    assert ('data-confirm="删掉全部按题型的答案和自动分好的题型以后，找不回来。书库里导出的旧文件也会一起删掉，'
            '笔记和看过的记录不受影响。"') in box


def test_types_page_clears_only_type_map_when_no_stored_review(m1_env):
    """只有自动归类缓存、没有残留讲义时：仍然只说清缓存，按钮是「清掉自动分好的题型」。"""
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        _prepare_lecture(m1_env)
        course = library.course_by_id(m1_env.course_id)
        _save_type_map(library, course)

    client = TestClient(create_app(m1_env.cfg), base_url=BASE, follow_redirects=False)
    page = client.get(f"/courses/{m1_env.course_id}/review?mode=types").text
    box = dialog(page, "handout")
    assert ">清掉自动分好的题型</button>" in box and "删除全部答案" not in box
    assert 'data-confirm="清掉自动分好的题型？你改放过的不受影响。"' in box


def test_review_page_confirm_only_clears_type_map(m1_env):
    """只剩自动归类缓存时，复习页确认语只说清缓存，不再声称会删除 总复习-按题型.md。"""
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        _prepare_lecture(m1_env)
        course = library.course_by_id(m1_env.course_id)
        _save_type_map(library, course)

    client = TestClient(create_app(m1_env.cfg), base_url=BASE, follow_redirects=False)
    assert "自动归类" not in client.get(f"/courses/{m1_env.course_id}").text
    page = client.get(f"/courses/{m1_env.course_id}/review?mode=types").text
    assert "清掉自动分好的题型" in page and "删除全部按题型的答案" not in page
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
    page = client.get(f"/courses/{m1_env.course_id}/settings").text
    assert "删掉剩下的讲义" in page and '<input type="hidden" name="back" value="settings">' in page
    back = client.get(f"/courses/{m1_env.course_id}").text
    assert 'id="analysis"' in back and 'id="review-modes"' not in back
    csrf = re.search(r'name="csrf"\s+value="([^"]+)"', page).group(1)

    response = client.post(f"/courses/{m1_env.course_id}/review/delete",
                           data={"csrf": csrf, "mode": "both", "back": "settings"})
    assert response.status_code == 303
    assert response.headers["location"] == f"/courses/{m1_env.course_id}/settings"
    assert "删掉剩下的讲义" not in client.get(response.headers["location"]).text  # 删完就没有这一行了
    old = client.post(f"/courses/{m1_env.course_id}/review/delete", data={"csrf": csrf, "mode": "both", "back": "analysis"})
    assert old.headers["location"] == f"/courses/{m1_env.course_id}#analysis"  # 以前打开着的页面交上来的，照旧回到考试那一页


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


def _progress_with_transcripts(library: Library, course) -> dict[str, int]:
    """按总复习里的条目数进度（条目带转写时间戳，慢），用来核对不读转写的那一种算法。"""
    from lecture_analyzer.pipeline.review import review_book

    return views.progress([entry for chapter in review_book(library, course) for entry in chapter.entries])


def test_progress_skips_transcript_segments_on_types_page_and_reviewed_toggle(m1_env, monkeypatch):
    """按题型页与「已复习」勾选不再为进度统计读全课转写片段（不调用 kp_time），进度数字与旧口径一致。"""
    from lecture_analyzer.knowledge import CourseMemory, LectureCache

    _prepare_lecture(m1_env)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        # 旧口径（逐个知识点读转写时间戳）统计一次作为期望值
        expected = _progress_with_transcripts(library, course)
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
        after = _progress_with_transcripts(library, course)
    assert after["kp_reviewed"] == expected["kp_reviewed"] + 1
    assert {field: toggled.json()[field] for field in after} == after
