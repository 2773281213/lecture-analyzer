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

from lecture_analyzer.web import review_page
from lecture_analyzer.conversations import QAStore
from lecture_analyzer.knowledge import CourseMemory
from lecture_analyzer.library import Library
from lecture_analyzer.pipeline.review_types import StoredTypeGroup, TypeReviewBook
from lecture_analyzer.reports import ReportStore
from lecture_analyzer.web import create_app
from lecture_analyzer.web import views
from lecture_analyzer.web.rendering import cite_links, render_markdown

from .conftest import REPO_ROOT, dialog, make_profile
from .test_pipeline_run import _run
from .test_review_web import _group, _type_entry

BASE = "http://127.0.0.1"
STATIC = REPO_ROOT / "src" / "lecture_analyzer" / "web" / "static"


def _client(env) -> TestClient:
    return TestClient(create_app(env.cfg), base_url=BASE, follow_redirects=False)


def _get(env, monkeypatch, path: str, **patches) -> str:
    """打开页面；patches 替换 views 里的数据来源（不改视图逻辑本身）。"""
    return _get_with(_client(env), monkeypatch, path, **patches)


def _get_with(client: TestClient, monkeypatch, path: str, **patches) -> str:
    """用同一个 client 打开页面（要接着提交表单时必须复用，CSRF 令牌才对应得上）。"""
    for name, value in patches.items():
        monkeypatch.setattr(review_page if hasattr(review_page, name) else views, name, value)
    response = client.get(path)
    assert response.status_code == 200
    return response.text


# ---------- 一个够用的 HTML 解析器：表单绑定、隐藏字段、管理列表行 ----------


class _FormProbe(HTMLParser):
    """把页面里的 id，以及「讲义」弹框表格每一行的名字和表单（地址、隐藏字段、按钮、确认语）收集起来。

    只跟踪少数几个标签的进出，够用来判断「这一行的按钮」提交的是不是「这一行」。
    """

    def __init__(self) -> None:  # noqa: D107 - 简单容器
        super().__init__(convert_charrefs=True)
        self.ids: list[str] = []
        self.rows: list[dict] = []
        self._in_handout = False
        self._row: dict | None = None
        self._form: dict | None = None
        self._cell_text: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if values.get("id"):
            self.ids.append(values["id"])
        if tag == "dialog":
            self._in_handout = values.get("id") == "handout"
        elif tag == "tr" and self._in_handout:
            self._row = {"name": "", "forms": []}
        elif self._row is None:
            return
        elif tag == "td" and not self._row["name"]:
            self._cell_text = []
        elif tag == "small" and self._cell_text is not None:  # 名字后面的小字
            self._row["name"], self._cell_text = "".join(self._cell_text).strip(), None
        elif tag == "form":
            self._form = {"action": values.get("action", ""), "confirm": values.get("data-confirm") or "",
                          "inputs": {}, "text": ""}
            self._row["forms"].append(self._form)
        elif tag == "input" and self._form is not None:
            self._form["inputs"][values["name"]] = values.get("value", "")

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._form = None
        elif tag == "td" and self._cell_text is not None:
            self._row["name"] = "".join(self._cell_text).split("，")[0].strip()
            self._cell_text = None
        elif tag == "tr" and self._row is not None:
            if self._row["name"]:  # 表头那一行没有 td
                self.rows.append(self._row)
            self._row = None

    def handle_data(self, data: str) -> None:
        if self._cell_text is not None:
            self._cell_text.append(data)
        if self._form is not None:
            self._form["text"] += data.strip()


def _check_rows(rows: list[dict], field: str) -> None:
    """每一行的每个表单，提交的都是这一行自己，确认语说的也是这一行。"""
    for row in rows:
        name = row["name"]
        assert row["forms"], f"{name} 这一行没有按钮"
        for form in row["forms"]:
            assert form["inputs"][field] == name, f"{name} 的按钮提交的是 {form['inputs'][field]}"
            if form["confirm"]:
                assert f"「{name}」" in form["confirm"]
            wanted = "/review/delete" if "删除" in form["text"] else "/review/generate"
            assert form["action"].endswith(wanted), f"{name} 的「{form['text']}」指向 {form['action']}"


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
    """P0：「讲义」表格每一行提交的都是这一行的题型，点「选择题」的删除不会删掉正在看的「简答题」。"""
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

    # 三行，就是全部三种题型；第三种旧了，给的是更新
    assert [row["name"] for row in probe.rows] == ["选择题", "名词解释", "简答题"]
    _check_rows(probe.rows, "question_type")
    assert [form["text"] for form in probe.rows[2]["forms"]] == ["更新这一种", "删除"]

    # 端到端：按解析出来的「选择题」删除表单直接提交，只删掉选择题
    form = next(form for form in probe.rows[0]["forms"] if form["text"] == "删除")
    response = client.post(form["action"], data=dict(form["inputs"]))
    assert response.status_code == 303

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        remaining = set(CourseMemory(library).type_reviews(m1_env.course_id))
    assert remaining == {"名词解释", "简答题"}, "只应删掉「选择题」，正在看的题型与其他题型都要保留"


def test_chapter_manage_buttons_bind_their_own_form(m1_env, monkeypatch):
    """按章节同样逐行核对：每个表单里的 chapter 就是这一行的章名。"""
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
    _check_rows(probe.rows, "chapter")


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
    shared, short, term = (page[page.index(f'id="{part}"'):].split("</header>", 1)[0] for part in ("rules", "t-1", "t-2"))
    assert "各种题型都适用" in shared and "按老师要求的格式作答" in shared
    assert "答题要求" in short and "每条先写踩分关键词" in short
    # 答题要求只来自考试方案：模型自由发挥的 strategy_md（这里是一条 Markdown 标题）不再渲染
    assert "先定义再分点" not in page
    # 最前面写过的通用要求，不在每种题型里再写一遍
    assert page.count("按老师要求的格式作答") == 1

    assert "答题要求" not in term  # 没有专属要求的题型不留空框


def test_review_page_prints_clean_and_contents_cover_every_point(m1_env, monkeypatch):
    """目录按章分组，一行一个考点；目录、顶上一条、按钮、提示都不进打印，打印另有标题。"""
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

    toc = page[page.index('id="toc"'):page.index("</main>")]
    assert "全部 <span data-n>4</span>" in toc and toc.count('class="toc-part"') == 2
    assert re.findall(r'<a href="#([^"]+)"><span class="num">', toc) == ["k-1", "k-2", "k-3", "k-4"] == re.findall(r'<article [^>]* id="([^"]+)"', page)
    assert "第二章知识点</span>" in toc
    assert '<div class="print-only print-head"><p class="name">药理学，看重点</p>' in page

    printing = (REPO_ROOT / "src/lecture_analyzer/web/static/review.css").read_text(encoding="utf-8").split("@media print")[-1]
    hidden = printing[printing.index(".review::after"):printing.index("display: none !important")]
    for part in (".strip", ".foot", ".toc", ".lines-top", ".step-page", ".finish", ".veil", ".mark", ".rest", ".cite", ".not-printed"):
        assert part in hidden, part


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
    assert comma.count('class="cite-group"') == 1 and "</a>、<" in comma and "N1" not in comma and "、" not in comma.split("</span>")[-1]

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

    # 每个考点分两边：左边题目和怎么考，右边要背的
    heads = re.findall(r'<article class="report-point.*?<header>(.*?)</header>\s*<div class="report-body">', page, re.S)
    assert len(heads) == 2 and "也可能考选择题" in heads[0] and "也可能考" not in heads[1]
    assert "data-evidence>在整份报告里排第 1<" in heads[0]
    # 锚点按组名映射：只有真的排进报告的题型有锚点，方案表里的其他题型不指向别处
    assert '<a href="#g-1">简答题</a>' in page and "#g-2" not in page
    assert "<h3>答题要求</h3>" in page and "分点作答" in page
    assert '<p class="eyebrow">' not in page

    # 方案表为空时答题要求照常显示
    bare_id = _seed_report(m1_env, _report_result(
        points, plan_table=[], groups=[{"type": "简答题", "ranks": [1, 2]}],
        answer_rules=[{"type": "简答题", "text": "先写定义"}],
    ))
    bare = _client(m1_env).get(f"/reports/{bare_id}").text
    assert "答题要求" in bare and "先写定义" in bare
    assert '<h2 class="sec">答题要求</h2>' in bare  # 没有方案表时直接以小标题给答题要求
    assert ">怎么考" not in bare and "没公布" not in bare


def test_report_full_view_expands_first_three_points_per_group(m1_env):
    """详细视图每组默认展开前 3 个考点（★★★ 优先），其余折起来；正文是完整要点。"""
    points = [_point(rank, rank, f"考点{rank}", 2, "简答题", ["简答题"], brief_md=f"速记{rank}")
              for rank in range(1, 6)]
    report_id = _seed_report(m1_env, _report_result(
        points, plan_table=[], groups=[{"type": "简答题", "ranks": [1, 2, 3, 4, 5]}]))
    page = _client(m1_env).get(f"/reports/{report_id}").text
    folded = page.index('<details class="fold rest-points">')
    for rank in (1, 2, 3):
        assert page.index(f'id="p-{rank}"') < folded
    for rank in (4, 5):
        assert folded < page.index(f'id="p-{rank}"')
    for rank in range(1, 6):
        assert f"考点{rank}的完整要点" in page and f"速记{rank}" not in page
    assert "展开完整要点" not in page
    assert "<summary>这种题还有 2 个考点</summary>" in page


def test_report_brief_view_shows_brief_and_expands_every_group(m1_env):
    """速记视图：正文换成速记、全部分组展开（没有 rest-points），没有折着的。"""
    points = [_point(rank, rank, f"考点{rank}", 2, "简答题", ["简答题"], brief_md=f"速记{rank}")
              for rank in range(1, 6)]
    report_id = _seed_report(m1_env, _report_result(
        points, plan_table=[], groups=[{"type": "简答题", "ranks": [1, 2, 3, 4, 5]}]))
    page = _client(m1_env).get(f"/reports/{report_id}?view=brief").text
    assert 'rest-points">' not in page and "这种题还有" not in page
    for rank in range(1, 6):
        assert f"速记{rank}" in page and f"考点{rank}的完整要点" not in page


def test_ungrouped_report_brief_view_expands_all_points(m1_env):
    """无分组的报告切速记视图：标题写「考点（N 个）」，全部展开，目录不把其余考点弱化。"""
    points = [_point(rank, rank, f"考点{rank}", 3 if rank == 1 else 2, "简答题", ["简答题"], brief_md=f"速记{rank}")
              for rank in range(1, 4)]
    report_id = _seed_report(m1_env, _report_result(points))
    page = _client(m1_env).get(f"/reports/{report_id}?view=brief").text
    assert "考点<small>3 个</small>" in page and "最可能考的<small>" not in page
    assert 'rest-points">' not in page and '<li class="toc-rest">' not in page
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
    """问答页：单轮对话不重复「只存这一问」（顶栏导出就是这一轮），两轮时才按轮给入口；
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
    assert "只存这一问" not in page and 'name="turn"' not in page and "clean=" not in page
    assert '<span class="cite-group cite-text" data-evidence>〔第 3 讲 12:34〕</span>' in page
    assert '<p class="eyebrow">' not in page

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:  # 同一段对话的第二个问题
        second_id = QAStore(library).add(library.course_by_id(m1_env.course_id), None, 1, "接着问？", single, ["fake"])
    two_turns = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa?thread=1").text
    assert f'data-dialog="export" data-print-part="qa-{second_id}">只印或只存这一问</button>' in two_turns
    assert f'<option value="{second_id}" data-part="qa-{second_id}">接着问？</option>' in dialog(two_turns, "export")

    _seed_multi_turn(m1_env, all_grounded=True, thread=2)
    grounded = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa?thread=2").text
    assert '<span class="qa-mark" data-evidence>课里有</span>' in grounded
    assert "一共 2 题" in grounded and "推断的 0 题" not in grounded
    assert '<span data-evidence>，课里都有</span>' in grounded

    _seed_multi_turn(m1_env, all_grounded=False, thread=3)
    mixed = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa?thread=3").text
    assert '<span class="qa-mark" data-evidence>课里有</span>' not in mixed
    assert "没找到的 2 题" in mixed


def test_narrow_strip_and_chip_and_toc_rules():
    """窄屏顶上那一条保持一行（在哪一节让位给第几个）；小标签在一份样式里只有一套写法；目录打开时翻到正在看的那一个。"""
    styles = {name: (STATIC / f"{name}.css").read_text(encoding="utf-8") for name in ("shell", "shelf", "review", "lesson", "pages")}
    assert "@container page (max-width: 62rem) { .strip .where { display: none; } }" in styles["review"]
    for name, css in styles.items():
        assert len(re.findall(r"(?m)^\.chip \{", css)) <= 1, name
    assert re.search(r"(?m)^\.chip \{", styles["pages"])
    review = (STATIC / "review.js").read_text(encoding="utf-8")
    assert 'scrollIntoView({ block: "center" })' in review and "toc.scrollTop" in review
