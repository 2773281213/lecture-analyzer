"""第二轮 · 包 2（页面修复与打磨）的回归测试。

重点是用标准库 html.parser 真正解析页面，验证「按题型管理列表的按钮绑定的就是这一行题型的表单」，
再端到端提交删除，确认只删掉点的那一种题型（这是会误删数据的缺陷，不能只做字符串包含断言）。
其余覆盖：专属答题要求、打印净化、侧栏按章折叠、考前报告的卡片头 / 锚点 / 展开策略、问答单轮导出与
文字出处、连排引用对称、窄屏顶栏与胶囊样式收敛。
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import quote

from fastapi.testclient import TestClient

from lecture_analyzer.conversations import QAStore
from lecture_analyzer.knowledge import CourseMemory
from lecture_analyzer.library import Library
from lecture_analyzer.pipeline.review_types import StoredTypeGroup, TypeReviewBook
from lecture_analyzer.reports import ReportStore
from lecture_analyzer.web import create_app
from lecture_analyzer.web import views
from lecture_analyzer.web.rendering import cite_links, render_markdown

from .conftest import REPO_ROOT, make_profile
from .test_pipeline_run import _run
from .test_review_web import _group, _type_entry

BASE = "http://127.0.0.1"
STYLE_CSS = (REPO_ROOT / "src" / "lecture_analyzer" / "web" / "static" / "style.css").read_text(encoding="utf-8")
APP_JS = (REPO_ROOT / "src" / "lecture_analyzer" / "web" / "static" / "app.js").read_text(encoding="utf-8")


def _client(env) -> TestClient:
    return TestClient(create_app(env.cfg), base_url=BASE, follow_redirects=False)


def _get(env, monkeypatch, path: str, **patches) -> str:
    """打开页面；patches 替换 views 里的数据来源（不改视图逻辑本身）。"""
    return _get_with(_client(env), monkeypatch, path, **patches)


def _get_with(client: TestClient, monkeypatch, path: str, **patches) -> str:
    """用同一个 client 打开页面（要接着提交表单时必须复用，CSRF 令牌才对应得上）。"""
    for name, value in patches.items():
        monkeypatch.setattr(views, name, value)
    response = client.get(path)
    assert response.status_code == 200
    return response.text


# ---------- 一个够用的 HTML 解析器：表单绑定、隐藏字段、管理列表行 ----------


class _FormProbe(HTMLParser):
    """把页面里的 form（id、action、隐藏字段）、带 form= 的按钮与管理列表的行收集起来。

    只跟踪少数几个标签的进出，够用来判断「按钮 → 表单 → question_type」是否对齐。
    """

    def __init__(self) -> None:  # noqa: D107 - 简单容器
        super().__init__(convert_charrefs=True)
        self.ids: list[str] = []
        self.forms: dict[str, dict] = {}
        self.rows: list[dict] = []
        self.buttons: list[dict] = []
        self._form: dict | None = None
        self._manage_depth = 0
        self._row: dict | None = None
        self._button: dict | None = None
        self._span_depth = 0
        self._row_name_parts: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        classes = (values.get("class") or "").split()
        if values.get("id"):
            self.ids.append(values["id"])
        if tag == "form":
            form = {"id": values.get("id"), "action": values.get("action", ""), "inputs": {}}
            self._form = form
            if form["id"]:
                self.forms[form["id"]] = form
        elif tag == "input" and self._form is not None and values.get("type") == "hidden":
            if values.get("name"):
                self._form["inputs"].setdefault(values["name"], values.get("value", ""))
        elif tag == "ul" and "manage-list" in classes:
            self._manage_depth += 1
        elif tag == "li" and self._manage_depth:
            self._row = {"name": "", "buttons": []}
            self.rows.append(self._row)
        elif tag == "span":
            self._span_depth += 1
            if self._row is not None and not self._row["name"] and "chip" not in classes and "grow" not in classes:
                self._row_name_parts = []
        elif tag == "button":
            self._button = {"form": values.get("form"), "confirm": values.get("data-confirm") or "", "text": ""}
            self.buttons.append(self._button)
            if self._row is not None:
                self._row["buttons"].append(self._button)

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._form = None
        elif tag == "ul" and self._manage_depth:
            self._manage_depth -= 1
        elif tag == "li":
            self._row = None
        elif tag == "span":
            self._span_depth = max(0, self._span_depth - 1)
            if self._row_name_parts is not None and self._row is not None and self._span_depth == 0:
                if not self._row["name"]:
                    self._row["name"] = "".join(self._row_name_parts).strip()
                self._row_name_parts = None
        elif tag == "button":
            self._button = None

    def handle_data(self, data: str) -> None:
        if self._row_name_parts is not None:
            self._row_name_parts.append(data)
        if self._button is not None:
            self._button["text"] += data.strip()


def _seed_three_type_reviews(env) -> None:
    """写入三种题型的已生成记录：删除后可以查库确认只删掉点的那一种。"""
    with Library(env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(env.course_id)
        memory = CourseMemory(library)
        for name, key in (("选择题", "choice"), ("名词解释", "term"), ("简答题", "short")):
            memory.save_type_review(
                course.id, name, key, f"{name}指纹",
                StoredTypeGroup(strategy_md=f"{name}策略", entries=[]).model_dump_json(), make_profile(),
            )


def _three_type_book() -> TypeReviewBook:
    """三种题型都已生成；正在看的第三种是「待更新」（正文标题旁会有按钮），最容易暴露表单错位。"""
    return TypeReviewBook(
        groups=[_group("选择题", "choice", [_type_entry(1, 3)]),
                _group("名词解释", "term", [_type_entry(1, 2)]),
                _group("简答题", "short", [_type_entry(1, 3)], state="stale")],
        generic=True, classified=0, unclassified_pending=0, single_type_hint=False,
    )


def test_type_manage_buttons_bind_their_own_form_and_delete_only_that_type(m1_env, monkeypatch):
    """P0：管理列表每一行的按钮绑定的都是「这一行题型」的隐藏表单，点「选择题」不会删掉正在看的「简答题」。"""
    _run(m1_env)
    _seed_three_type_reviews(m1_env)
    book = _three_type_book()
    client = _client(m1_env)
    page = _get_with(client, monkeypatch,
                     f"/courses/{m1_env.course_id}/review?mode=types&type={quote('简答题')}",
                     type_review_book_with_plan=lambda library, course: (book, None, None, []))

    probe = _FormProbe()
    probe.feed(page)
    assert len(probe.ids) == len(set(probe.ids)), "页面里有重复的 id"

    # 管理列表：三行，就是全部三种题型
    assert [row["name"] for row in probe.rows] == ["选择题", "名词解释", "简答题"]

    # 每个带 form= 的按钮都必须指向真实存在的表单，且表单里的 question_type 就是这一行的题型
    for row in probe.rows:
        name = row["name"]
        assert row["buttons"], f"{name} 这一行没有按钮"
        for button in row["buttons"]:
            form = probe.forms.get(button["form"])
            assert form is not None, f"{name} 的按钮指向不存在的表单 {button['form']}"
            assert form["inputs"]["question_type"] == name, f"{name} 的按钮提交的是 {form['inputs']['question_type']}"
            if button["confirm"]:
                assert f"「{name}」" in button["confirm"]
            wanted = "/review/delete" if "删除" in button["text"] else "/review/generate"
            assert form["action"].endswith(wanted), f"{name} 的「{button['text']}」指向 {form['action']}"

    # 正文里当前题型标题旁的按钮同样绑到「简答题」的表单
    heading_buttons = [b for b in probe.buttons if b["text"] == "更新本题型"]
    assert heading_buttons, "当前题型的标题旁应该有更新按钮（它此时是待更新）"
    for button in heading_buttons:
        form = probe.forms[button["form"]]
        assert form["inputs"]["question_type"] == "简答题"

    # 端到端：按解析出来的「选择题」删除表单直接提交，只删掉选择题
    choice_row = probe.rows[0]
    delete_button = next(b for b in choice_row["buttons"] if "删除" in b["text"])
    form = probe.forms[delete_button["form"]]
    response = client.post(form["action"], data=dict(form["inputs"]))
    assert response.status_code == 303

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        remaining = set(CourseMemory(library).type_reviews(m1_env.course_id))
    assert remaining == {"名词解释", "简答题"}, "只应删掉「选择题」，正在看的题型与其他题型都要保留"


def test_chapter_manage_buttons_bind_their_own_form(m1_env, monkeypatch):
    """章节模式的管理列表同样逐行核对：每个按钮绑定的表单里 chapter 就是这一行的章名（没有类似错位）。"""
    from .test_review_web import _chapter

    chapters = [_chapter("第一章 总论", "ready", [_type_entry(1, 3)]),
                _chapter("第二章 各论", "missing", [_type_entry(2, 2)]),
                _chapter("第三章 代谢", "stale", [_type_entry(3, 1)])]
    page = _get(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                review_book_with_plan=lambda library, course: (chapters, [], "系统提示"))
    probe = _FormProbe()
    probe.feed(page)
    assert len(probe.ids) == len(set(probe.ids))
    assert [row["name"] for row in probe.rows] == ["第一章 总论", "第二章 各论", "第三章 代谢"]
    for row in probe.rows:
        for button in row["buttons"]:
            form = probe.forms.get(button["form"])
            assert form is not None, f"{row['name']} 的按钮指向不存在的表单 {button['form']}"
            assert form["inputs"]["chapter"] == row["name"]
            if button["confirm"]:
                assert f"「{row['name']}」" in button["confirm"]
            wanted = "/review/delete" if "删除" in button["text"] else "/review/generate"
            assert form["action"].endswith(wanted)


def test_type_page_shows_exclusive_rules_and_skips_empty_strategy(m1_env, monkeypatch):
    """按题型正文只列本题专属要求（通用要求已在顶部写过）；模型写的 strategy_md 不再渲染。"""
    _run(m1_env)
    generic = ("按老师要求的格式作答",)

    def book_with_rules() -> TypeReviewBook:
        first = _group("简答题", "short", [_type_entry(1, 3)])
        first.rules = (*generic, "每条先写踩分关键词")
        first.strategy_md = "## 先定义再分点"
        bare = _group("名词解释", "term", [_type_entry(1, 2)])
        bare.rules = generic
        bare.strategy_md = ""
        for group in (first, bare):
            group.global_rules = generic
        return TypeReviewBook(groups=[first, bare], generic=False, classified=0, unclassified_pending=0,
                              single_type_hint=False)

    page = _get(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=types&type={quote('简答题')}",
                type_review_book_with_plan=lambda library, course: (book_with_rules(), None, None, []))
    assert "通用答题要求" in page
    assert "本题答题要求" in page and "每条先写踩分关键词" in page
    # 答题要求只来自考试方案：模型自由发挥的 strategy_md（这里是一条 Markdown 标题）不再渲染
    assert "先定义再分点" not in page
    # 顶部通用要求里已经写过的那一条不再在本题里重复
    assert page.count("按老师要求的格式作答") == 1

    bare = _get(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=types&type={quote('名词解释')}",
                type_review_book_with_plan=lambda library, course: (book_with_rules(), None, None, []))
    assert 'class="type-strategy"' in bare
    assert bare.count('class="type-strategy"') == 1  # 只剩顶部那份通用要求，没有空的本题策略块
    assert "本题答题要求" not in bare


def test_review_page_prints_clean_and_folds_sidebar_by_chapter(m1_env, monkeypatch):
    """总复习：进度行与旧格式提示都带 no-print 且只出现一次；侧栏每章一个折叠组，知识点链接带全名提示。"""
    from dataclasses import replace

    from lecture_analyzer.pipeline.review import ChapterView

    entries = [_type_entry(1, 3), _type_entry(2, 2), _type_entry(3, 1)]
    chapters = [
        ChapterView(chapter="第一章 总论", overview_md="", entries=entries, state="upgradable",
                    generated_at="", model=""),
        ChapterView(chapter="第二章 各论", overview_md="", entries=[replace(entries[0], key=4, name="第二章知识点")],
                    state="ready", generated_at="", model=""),
    ]
    page = _get(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                review_book_with_plan=lambda library, course: (chapters, [], "系统提示"))

    assert '<p class="meta no-print">' in page and "已复习 0/" in page
    assert '<details class="meta-tip no-print">' in page  # 长的星级说明收进折叠
    # 旧格式提示从「每章一条」改成顶部唯一一条
    assert page.count("还是旧版讲义格式，照常可用") == 1
    assert "有 1 章还是旧版讲义格式" in page
    assert page.count('<details class="toc-chapter"') == 2
    assert page.count("<details class=\"toc-chapter\" open>") == 1  # 只展开第一章
    assert 'title="第二章知识点"' in page  # 单行截断的知识点链接仍能看全名
    assert "全部 2 章都已生成，其中 1 章可用新版精炼格式重写（不影响现在使用）" in page


def _evidence_views() -> dict[str, dict]:
    return {
        "N1": {"id": "N1", "name": "笔记", "lecture_id": 3, "seq": 3, "t": 2000, "note_index": 1, "summary_md": "s"},
        "T2": {"id": "T2", "name": "转写", "lecture_id": 3, "seq": 4, "t": None, "note_index": 1, "summary_md": "s"},
    }


def _cite(text: str) -> str:
    return str(cite_links(render_markdown(text), _evidence_views()))


def test_cite_links_keep_punctuation_and_brackets_inside_one_group():
    """顿号/逗号连排与只包着引用的外层括号整组进同一个 cite-group；无效编号断开且原样保留；代码里不动。"""
    comma = _cite("见 [N1]、[T2] 两处")
    assert comma.count('class="cite-group"') == 1 and "N1</a>、<" in comma and "、" not in comma.split("</span>")[-1]

    spaced = _cite("见 [N1]，[T2]。")
    assert spaced.count('class="cite-group"') == 1 and "，" not in spaced.split("</span>")[-1]

    bracketed = _cite("见（[N1]、[T2]）说明")
    assert bracketed.count('class="cite-group"') == 1
    group = re.search(r'<span class="cite-group" data-evidence>(.*?)</span>', bracketed).group(1)
    assert group.startswith("（") and group.endswith("）")  # 括号和分隔符一起隐藏，不留孤立的「（）」
    single = _cite("见 ([N1]) 说明")
    group = re.search(r'<span class="cite-group" data-evidence>(.*?)</span>', single).group(1)
    assert group.lstrip().startswith("(") and group.rstrip().endswith(")")

    mixed = _cite("见 [N1]、[X9] 两处")
    assert "[X9]" in mixed  # 不在依据里的编号原样保留
    assert mixed.count('class="cite-group"') == 1  # 只在有效编号上成组
    assert "、[X9]" in mixed

    code = _cite("代码 `[N1]` 不动")
    assert "<code>[N1]</code>" in code


def test_cite_links_wrap_text_sources_as_evidence():
    """正文里的文字出处（〔第 3 讲 12:34〕与旧的（《资料名》第 5 页））包进 cite-group cite-text，随依据隐藏。"""
    braced = _cite("第 3 讲说的是〔第 3 讲 12:34〕剂量")
    assert '<span class="cite-group cite-text" data-evidence>' in braced
    assert "〔第 3 讲 12:34〕" in braced
    assert braced.count("cite-text") == 1

    legacy = _cite("旧的（《药理学》第 5 页）写法")
    assert '<span class="cite-group cite-text" data-evidence>（《药理学》第 5 页）</span>' in legacy

    assert "cite-text" not in _cite("代码 `〔第 3 讲 12:34〕` 不动")


class _CardHeadProbe(HTMLParser):
    """统计每个 .card-head 的直接子元素个数（多于 2 个说明右侧信息又被拆成两块，space-between 后会悬空）。"""

    def __init__(self) -> None:  # noqa: D107 - 简单容器
        super().__init__(convert_charrefs=True)
        self.heads: list[list[str]] = []
        self._depth: int | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = (dict(attrs).get("class") or "").split()
        if self._depth is None:
            if "card-head" in classes:
                self._depth = 0
                self.heads.append([])
            return
        self._depth += 1
        if self._depth == 1:
            self.heads[-1].append(tag)

    def handle_endtag(self, tag: str) -> None:
        if self._depth is None:
            return
        self._depth -= 1
        if self._depth < 0:
            self._depth = None


def _seed_report(env, result: dict) -> int:
    with Library(env.cfg.data_dir / "lecture.db") as library:
        return ReportStore(library).add(library.course_by_id(env.course_id), "考前报告", {}, result, ["fake"])


def _report_result(points: list[dict], *, plan_table: list[dict] | None = None,
                   groups: list[dict] | None = None, answer_rules: list[dict] | None = None) -> dict:
    result: dict = {"version": 2, "course": "药理学", "generated_at": "2026-12-08T09:00:00",
                    "models": [{"profile": "fake", "model": "fake-model"}], "warnings": [],
                    "scope": {"lectures": [], "materials": []}, "points": points, "excluded": []}
    if plan_table is not None or groups is not None:
        result.update(version=3, plan_table=plan_table or [], plan_form="", answer_rules=answer_rules or [],
                      groups=groups or [])
    return result


def _point(rank: int, key: int, name: str, priority: int, group: str, types: list[str],
           brief_md: str | None = None) -> dict:
    point = {"rank": rank, "key": key, "name": name, "priority": priority, "group": group,
             "types": types, "summary_md": f"{name}的完整要点"}
    if brief_md is not None:  # 新版报告的考前速记：只在速记视图里显示
        point["brief_md"] = brief_md
    return point


def test_report_card_head_single_meta_anchor_map_and_answer_rules(m1_env):
    """报告卡片头只有「标题」「元信息」两个直接子元素；分组里写「另可能考」；锚点按组名映射；无方案表也显示答题要求。"""
    points = [_point(1, 1, "阿司匹林的剂量分段", 3, "简答题", ["简答题", "选择题"]),
              _point(2, 2, "肝药酶诱导", 2, "简答题", ["简答题"])]
    plan_table = [{"name": "简答题", "count": 5, "points_each": 4, "total_points": 20, "share": 0.2, "note": ""},
                  {"name": "论述题", "count": 0, "points_each": 0, "total_points": 0, "share": 0, "note": ""}]
    report_id = _seed_report(m1_env, _report_result(
        points, plan_table=plan_table, groups=[{"type": "简答题", "ranks": [1, 2]}],
        answer_rules=[{"type": "简答题", "text": "分点作答"}],
    ))
    page = _client(m1_env).get(f"/reports/{report_id}").text

    probe = _CardHeadProbe()
    probe.feed(page)
    assert probe.heads and all(len(children) == 2 for children in probe.heads), probe.heads
    assert page.count('class="card-meta"') == len(probe.heads)
    assert "另可能考：选择题" in page
    assert "综合第 1" in page
    # 锚点按组名映射：只有真的排进报告的题型有锚点，方案表里的其他题型不指向别处
    assert '<a href="#g-1">简答题</a>' in page
    assert '<a href="#g-2">论述题</a>' not in page and "#g-2" not in page
    assert "<h3>答题要求</h3>" in page and "分点作答" in page
    assert '<p class="eyebrow">' not in page

    # 方案表为空时答题要求照常显示
    bare_id = _seed_report(m1_env, _report_result(
        points, plan_table=[], groups=[{"type": "简答题", "ranks": [1, 2]}],
        answer_rules=[{"type": "简答题", "text": "先写定义"}],
    ))
    bare = _client(m1_env).get(f"/reports/{bare_id}").text
    assert "答题要求" in bare and "先写定义" in bare
    assert '<h2 class="report-section">答题要求</h2>' in bare  # 没有方案表时直接以小标题给答题要求
    assert "题型与分值（考试方案）" not in bare and "未公布" not in bare


def test_report_full_view_expands_first_three_points_per_group(m1_env):
    """详细视图每组默认展开前 3 个考点（★★★ 优先），其余折起来；正文是完整要点。"""
    points = [_point(rank, rank, f"考点{rank}", 2, "简答题", ["简答题"], brief_md=f"速记{rank}")
              for rank in range(1, 6)]
    report_id = _seed_report(m1_env, _report_result(
        points, plan_table=[], groups=[{"type": "简答题", "ranks": [1, 2, 3, 4, 5]}]))
    page = _client(m1_env).get(f"/reports/{report_id}").text
    folded = page.index('<details class="rest-points">')
    for rank in (1, 2, 3):
        assert page.index(f'id="p-{rank}"') < folded
    for rank in (4, 5):
        assert folded < page.index(f'id="p-{rank}"')
    for rank in range(1, 6):
        assert f"考点{rank}的完整要点" in page and f"速记{rank}" not in page
    assert "展开完整要点" not in page
    # 「（点开查看）」只是打印时的提示：包在 no-print 里，纸上不会出现
    assert '本题型其余 2 个考点<span class="no-print">（点开查看）</span>' in page


def test_report_brief_view_shows_brief_and_expands_every_group(m1_env):
    """速记视图：正文换成速记、全部分组展开（没有 rest-points），排列说明写全部展开。"""
    points = [_point(rank, rank, f"考点{rank}", 2, "简答题", ["简答题"], brief_md=f"速记{rank}")
              for rank in range(1, 6)]
    report_id = _seed_report(m1_env, _report_result(
        points, plan_table=[], groups=[{"type": "简答题", "ranks": [1, 2, 3, 4, 5]}]))
    page = _client(m1_env).get(f"/reports/{report_id}?view=brief").text
    assert '<details class="rest-points">' not in page and "本题型其余" not in page
    for rank in range(1, 6):
        assert f"速记{rank}" in page and f"考点{rank}的完整要点" not in page
    assert "全部展开，正文是考前速记" in page


def test_ungrouped_report_brief_view_expands_all_points(m1_env):
    """无分组的报告切速记视图：标题写「考点（N 个）」，全部展开，目录不把其余考点弱化。"""
    points = [_point(rank, rank, f"考点{rank}", 3 if rank == 1 else 2, "简答题", ["简答题"], brief_md=f"速记{rank}")
              for rank in range(1, 4)]
    report_id = _seed_report(m1_env, _report_result(points))
    page = _client(m1_env).get(f"/reports/{report_id}?view=brief").text
    assert "考点（3 个）" in page and "必考（★★★" not in page
    assert '<details class="rest-points">' not in page and '<li class="toc-rest">' not in page
    for rank in range(1, 4):
        assert f"速记{rank}" in page and f"考点{rank}的完整要点" not in page


def _seed_multi_turn(env, *, all_grounded: bool, thread: int) -> None:
    """在一段独立的对话里放一轮多题作业；all_grounded 为真时所有题目都有课程依据。"""
    basis = "course" if all_grounded else "none"
    questions = [{"index": index, "label": str(index), "question": f"第{index}题", "basis": basis,
                  "answer_md": f"答案{index}", "choice": None} for index in (1, 2)]
    result = {
        "question": "作业", "answer_md": "", "multi": True, "found": True, "kps": [], "lectures": [],
        "scope": None, "attachments": [], "models": {"retrieve": "fake-retrieve", "answer": "fake-answer"},
        "note": "", "evidence": {},
        "coverage": {"total": 2, "grounded": 2 if all_grounded else 0,
                     "inferred": 0, "missing": 0 if all_grounded else 2, "failed": 0},
        "questions": questions,
    }
    with Library(env.cfg.data_dir / "lecture.db") as library:
        QAStore(library).add(library.course_by_id(env.course_id), None, thread, "作业", result, ["fake"])


def test_qa_single_turn_export_and_grounded_chip(m1_env):
    """问答页：单轮对话不重复「仅导出本轮」（顶栏导出就是这一轮），两轮时才按轮给入口；
    全部有课程依据时胶囊与统计细分随依据开关隐藏；文字出处也随依据隐藏。"""
    _run(m1_env)
    single = {
        "question": "剂量怎么分？", "answer_md": "小于 75 mg 抗血凝〔第 3 讲 12:34〕", "supplement_md": "",
        "found": True, "kps": [], "lectures": [], "scope": None, "attachments": [], "evidence": {},
        "models": {"retrieve": "fake-retrieve", "answer": "fake-answer"}, "note": "",
    }
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        QAStore(library).add(library.course_by_id(m1_env.course_id), None, 1, "剂量怎么分？", single, ["fake"])
    page = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa?thread=1").text
    assert "/qa/1/export.docx" in page and "/qa/1/export.md" in page  # 顶栏导出整段对话
    assert "仅导出本轮" not in page and "?turn=" not in page and "clean=" not in page
    assert '<span class="cite-group cite-text" data-evidence>〔第 3 讲 12:34〕</span>' in page
    assert '<p class="eyebrow">' not in page

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:  # 同一段对话的第二个问题
        second_id = QAStore(library).add(library.course_by_id(m1_env.course_id), None, 1, "接着问？", single, ["fake"])
    two_turns = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa?thread=1").text
    assert "仅导出本轮" in two_turns and f"/qa/1/export.md?turn={second_id}" in two_turns

    _seed_multi_turn(m1_env, all_grounded=True, thread=2)
    grounded = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa?thread=2").text
    assert '<span class="chip" data-evidence>课程有依据</span>' in grounded
    assert "共 2 题" in grounded and "推断 0 题" not in grounded
    assert '<span data-evidence>（课程有依据 2 题）</span>' in grounded

    _seed_multi_turn(m1_env, all_grounded=False, thread=3)
    mixed = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa?thread=3").text
    assert '<span class="chip" data-evidence>课程有依据</span>' not in mixed
    assert "未找到 2 题" in mixed


def test_narrow_toolbar_capsules_and_toc_autoreveal_rules():
    """样式表与脚本：窄屏顶栏单行（标题可收缩、隐藏面包屑、范围切换下沉）、胶囊收敛、目录跟随展开所在章。"""
    assert ".page-toolbar > div { min-width: 0; flex: 1 1 auto; }" in STYLE_CSS
    assert "text-overflow: ellipsis" in STYLE_CSS
    narrow = STYLE_CSS[STYLE_CSS.index("@media (max-width: 768px)"):]
    assert "flex-wrap: nowrap" in narrow
    assert ".page-toolbar .crumb { display: none; }" in narrow
    assert ".narrow-only { display: inline-flex; }" in narrow
    assert ".wide-only { display: none; }" in narrow
    # 静态标签收敛成同一套：四个类共用一条规则，只靠语义颜色区分
    assert ".chip, .tag, .role, .sig {" in STYLE_CSS
    assert ".pill, .appear {" in STYLE_CSS
    assert "var(--card)" not in STYLE_CSS
    # 侧栏目录跟随滚动时自动展开所在章
    assert "toc-chapter" in APP_JS and "revealTocChapter" in APP_JS
