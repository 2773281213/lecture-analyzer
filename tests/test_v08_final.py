"""发布前最后一版：四项发布前的轻量改进。

覆盖：
- 总复习 / 考前报告卡片上的「提问」入口：链接带考点编号、no-print、不开新标签；提问页 ?kp= 只在
  「有课程记忆 + 查得到本课这个知识点 + 新对话」时预填并聚焦，不自动提交；报告里只有对得上知识点的考点才有；
- 提问页侧栏作业命名（首轮带附件且问题是默认文案 / 泛指令时前置附件文件名）与单题、非选择题卡片的
  一键纯净复制（克隆正文、去掉 [data-evidence] 后取文本）；
- 考前报告的「全部｜未复习」页内筛选：只有能勾选的考点参与，旧报告不渲染控件；与总复习同一套
  applyReviewFilter（自动展开命中折叠区、筛空的组与折叠区隐藏、清空后恢复）；
- 没有考前速记的报告补一行温和提示，并链到课程页重新生成。
"""

from __future__ import annotations

import re
from pathlib import Path

from lecture_analyzer.conversations import QAStore
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.library import Library
from lecture_analyzer.reports import ReportStore
from lecture_analyzer.textnorm import normalize_zh

from .test_pipeline_run import _run
from .test_web_analysis import _client

WEB = Path(__file__).resolve().parents[1] / "src" / "lecture_analyzer" / "web"


def _seed_report(env, points: list[dict], version: int = 2) -> int:
    result = {"version": version, "course": "药理学", "generated_at": "2026-12-05T09:00:00", "models": [],
              "warnings": [], "scope": {"lectures": [], "materials": []}, "points": points, "excluded": []}
    with Library(env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(env.course_id)
        return ReportStore(library).add(course, "考前报告", {}, result, ["fake"])


def _ask_link(course_id: int, key: int) -> str:
    """考前报告卡片上的链接。"""
    return f'<a class="btn plain" href="/courses/{course_id}/qa?kp={key}">问一问</a>'


def _question_box(page: str) -> str:
    start = page.index('<textarea id="qa-question" name="question"')
    return page[start:page.index("</textarea>", start)]


def test_review_card_ask_link_prefills_new_conversation_only(m1_env):
    """「更多」里有「拿这个问一个问题」，?kp= 预填知识点名并聚焦；不自动提交；查不到知识点或不是新对话时不预填。"""
    _run(m1_env)
    client = _client(m1_env)
    review = client.get(f"/courses/{m1_env.course_id}/review").text
    more = review.split('id="flap-more"', 1)[1].split("</dialog>", 1)[0]
    link = re.search(r"<a [^>]*data-ask[^>]*>", more).group(0)
    assert f'href="/courses/{m1_env.course_id}/qa"' in link and "_blank" not in link  # 桌面版只有一个窗口
    script = (Path(__file__).resolve().parents[1] / "src/lecture_analyzer/web/static/review.js").read_text(encoding="utf-8")
    assert '"?kp=" + now.box.dataset.key' in script  # 点的时候带上正在看的那一个
    named = client.get(f"/courses/{m1_env.course_id}/qa", params={"about": "阿司匹林"}).text  # AI 整理好的没有编号，带名字
    assert "关于「阿司匹林」：" in _question_box(named)

    asked = client.get(f"/courses/{m1_env.course_id}/qa?kp=1")
    assert asked.status_code == 200
    box = _question_box(asked.text)
    assert "关于「阿司匹林的剂量分段」：" in box
    assert " autofocus" in box
    # 不自动提交：只是 GET，既没有新问答记录，也没有排队/在跑的任务
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        assert QAStore(library).threads(course) == []
        assert JobStore(library).of_kind(course, "qa") == []


def test_qa_kp_prefill_skipped_for_unknown_key_and_existing_thread(m1_env):
    """查不到的考点编号、已经在聊的对话都不预填：提问框保持空、不抢焦点。"""
    _run(m1_env)
    client = _client(m1_env)
    unknown = _question_box(client.get(f"/courses/{m1_env.course_id}/qa?kp=999").text)
    assert "关于「" not in unknown and "autofocus" not in unknown

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        QAStore(library).add(library.course_by_id(m1_env.course_id), None, 1, "剂量怎么分？",
                             {"question": "剂量怎么分？", "answer_md": "答", "found": True, "kps": [], "lectures": [],
                              "scope": None, "evidence": {}, "attachments": [], "models": {}, "note": ""}, ["fake"])
    follow_up = _question_box(client.get(f"/courses/{m1_env.course_id}/qa?kp=1&thread=1").text)
    assert "关于「" not in follow_up and "autofocus" not in follow_up


def test_report_ask_link_only_for_points_matched_to_knowledge_point(m1_env):
    """考前报告里能对上知识点的考点才有「提问」，对不上的旧考点没有。"""
    _run(m1_env)
    report_id = _seed_report(m1_env, [
        {"rank": 1, "key": 1, "name": "阿司匹林的剂量分段", "priority": 3, "types": ["简答题"], "summary_md": "要点"},
        {"rank": 2, "key": 999, "name": "已删除的知识点", "priority": 2, "types": ["简答题"], "summary_md": "要点"},
    ])
    page = _client(m1_env).get(f"/reports/{report_id}").text
    assert page.count(_ask_link(m1_env.course_id, 1)) == 1
    assert "qa?kp=999" not in page


# ---------- 第 2 项：提问页侧栏作业命名 + 一键纯净复制 ----------

COPY_BTN = '<button type="button" class="link" data-qa-copy'


def _attachment(name: str) -> dict:
    return {"id": "0123456789abcdef01234567", "name": name, "size": 2048, "size_text": "2.0 KB",
            "mime": "application/pdf", "is_image": False}


def _answer(answer_md: str, attachments: list[dict] | None = None) -> dict:
    return {"question": "", "answer_md": answer_md, "supplement_md": "", "found": True, "kps": [],
            "lectures": [], "scope": None, "evidence": {}, "attachments": attachments or [],
            "models": {"retrieve": "fake", "answer": "fake"}, "note": ""}


def _note_evidence() -> dict:
    return {"N1": {"id": "N1", "label": "第3讲笔记", "name": "剂量分段", "summary_md": "要点", "seq": 3,
                   "lecture_id": 3, "note_index": 1, "t": None}}


def test_sidebar_title_prefixes_first_attachment_for_generic_questions(m1_env):
    """首轮带附件、且问题是默认文案或泛指令时侧栏标题前置第一个附件名；问题本身有信息量时保持原样。"""
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        store = QAStore(library)
        store.add(course, None, 1, "严格用老师讲的知识回答以下问题",
                  _answer("答", [_attachment("第三章作业.docx")]), ["fake"])
        store.add(course, None, 2, "回答这些问题，并根据课程涉及到知识点的重要程度给他们作区分",
                  _answer("答", [_attachment("作业截图.pdf")]), ["fake"])
        store.add(course, None, 3, "请依据课程内容回答附件中的问题",
                  _answer("答", [_attachment("第三次作业.pdf")]), ["fake"])
        store.add(course, None, 4, "阿司匹林的剂量怎么分？", _answer("答", [_attachment("课件.pdf")]), ["fake"])
        titles = {summary.thread: summary.title for summary in store.threads(course)}
    assert titles[1] == "第三章作业.docx · 严格用老师讲的知识回答以下问题"
    assert titles[2].startswith("作业截图.pdf · 回答这些问题")
    assert titles[3] == "第三次作业.pdf · 请依据课程内容回答附件中的问题"
    assert titles[4] == "阿司匹林的剂量怎么分？"  # 已经有信息量的具体问题不前置文件名


def test_past_list_names_attachment_and_single_answer_has_plain_copy(m1_env):
    """「之前问过的」显示带文件名的标题；单题回答带 no-print 的「复制」，正文与它要复制的范围都标在 DOM 上。"""
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        QAStore(library).add(course, None, 1, "严格用老师讲的知识回答以下问题",
                             {**_answer("按小剂量开始，逐步加量 [N1]。", [_attachment("第三章作业.docx")]),
                              "evidence": _note_evidence()}, ["fake"])
    listed = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa").text
    # 「问过的」先写问的话，带了哪份文件写在小字里，不同的作业分得开；没有空格的长文件名也不会把版面撑出去
    row = listed.split('<ul class="past">', 1)[1].split("</li>", 1)[0]
    assert "<b>严格用老师讲的知识回答以下问题</b>" in row and "带了 第三章作业.docx" in row
    css = (WEB / "static" / "pages.css").read_text(encoding="utf-8")
    assert re.search(r"\.past b \{[^}]*overflow-wrap: anywhere;", css)
    page = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa?thread=1").text
    assert "<h1>严格用老师讲的知识回答以下问题</h1>" in page and "第三章作业.docx" in page
    # 单题回答：复制按钮带 no-print，正文本身标了 data-qa-copy-body（qa.js 从这个节点克隆）
    assert COPY_BTN in page
    assert '<div class="prose" data-qa-copy-body>' in page and "按小剂量开始，逐步加量" in page
    # 出处编号包在 data-evidence 里：克隆后整块删掉，剪贴板里不会有 N1 上标与出处文字
    assert '<span class="cite-group" data-evidence>' in page and ">N1</a>" not in page
    app_js = (WEB / "static" / "qa.js").read_text(encoding="utf-8")
    assert 'clone.querySelectorAll("[data-evidence]")' in app_js
    assert "copyPlainText(bodyPlainText(body))" in app_js


def test_multi_card_gives_copy_button_to_non_choice_questions_only(m1_env):
    """多题作业：非选择题卡片各带一个 no-print「复制」；选择题没进速查条时也不额外挂按钮。"""
    questions = [
        {"index": 1, "question": "第一题（选择）", "label": "1", "shared": "", "is_choice": True,
         "answer_md": "**答案：A**", "choice": "A", "supplement_md": "", "inferred_choice": "", "inferred_md": "",
         "basis": "course", "kps": [], "evidence": [], "citation_ok": True},
        {"index": 2, "question": "第二题（简答）", "label": "2", "shared": "", "is_choice": False,
         "answer_md": "简答要点一。", "choice": "", "supplement_md": "", "inferred_choice": "", "inferred_md": "",
         "basis": "course", "kps": [], "evidence": [], "citation_ok": True},
    ]
    result = {**_answer("简答要点一。"), "multi": True, "question_count": 2,
              "coverage": {"total": 2, "grounded": 2, "inferred": 0, "missing": 0, "failed": 0},
              "questions": questions}
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        QAStore(library).add(library.course_by_id(m1_env.course_id), None, 1, "作业", result, ["fake"])
    page = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa?thread=1").text
    choice_card, answer_card = page.split('<article class="qa-item-card')[1:]
    assert COPY_BTN not in choice_card
    assert COPY_BTN in answer_card.split('<div class="turn-acts no-print">', 1)[1]
    assert '<div class="prose" data-qa-copy-body>' in answer_card and "简答要点一" in answer_card


# ---------- 第 3 项：考前报告的「全部｜未复习」筛选 ----------


def test_report_filter_offers_all_and_unreviewed_for_checkable_points(m1_env):
    """新报告在元信息条里给「全部｜未复习」两个按钮（不加搜索框、不放「重点」），卡片状态供「未复习」判断。"""
    _run(m1_env)
    report_id = _seed_report(m1_env, [
        {"rank": 1, "key": 1, "name": "阿司匹林的剂量分段", "priority": 3, "types": [], "summary_md": "要点"},
    ])
    client = _client(m1_env)
    page = client.get(f"/reports/{report_id}").text
    assert 'data-review-filter' in page
    assert 'data-review-scope="all"' in page and 'data-review-scope="unreviewed"' in page
    assert 'data-review-scope="focus"' not in page  # 报告页只放两项
    assert "data-review-search" not in page  # 不加搜索框，720 宽的顶栏才不挤
    assert "data-review-filter" in page.split('<div class="btns report-views no-print">', 1)[1].split("</header>", 1)[0]
    assert "data-report-point" in page  # 只有能勾选的考点参与筛选
    # 全部可勾考点都复习完之后切「未复习」，由 report.js 显示这句空状态提示
    assert ('<p class="lead no-print" data-review-empty hidden>这份报告里的考点都看过了。</p>' in page)
    # 无分组报告的必考组包进 .block：整组被筛空时连标题一起隐藏，不留孤立的 <h2>
    start = page.index('<section class="block">')
    assert re.search(r'<section class="block">\s*<h2 class="sec">最可能考的', page)
    assert start < page.index('id="p-1"') < page.index("</section>", start)

    # 筛选在 report.js：折叠区自动展开、看回全部时收回，筛空的组隐藏
    script = (WEB / "static" / "report.js").read_text(encoding="utf-8")
    assert "[data-report-point]" in script and "dataset.filterOpened" in script
    assert "box.hidden = !anyShown(box)" in script  # 块里还有看得见的考点就不藏
    assert '".report-point:not([hidden])"' in script  # 空状态按页面上所有看得见的考点判断

    # 勾成已复习后卡片带 is-reviewed、控件 aria-pressed=true：「未复习」就是按这个状态把已复习的卡片藏起来
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        library.set_reviewed(m1_env.course_id, normalize_zh("阿司匹林的剂量分段"), True)
    reviewed = client.get(f"/reports/{report_id}").text
    assert 'class="report-point is-reviewed"' in reviewed and 'aria-pressed="true"' in reviewed


def test_report_without_checkable_points_has_no_filter_control(m1_env):
    """对不上知识点的报告与旧版报告都没有可勾的考点：不显示这个筛选控件。"""
    _run(m1_env)
    client = _client(m1_env)
    stale_id = _seed_report(m1_env, [
        {"rank": 1, "key": 999, "name": "已删除的知识点", "priority": 2, "types": [], "summary_md": "要点"},
    ])
    assert "data-review-filter" not in client.get(f"/reports/{stale_id}").text

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        legacy_id = ReportStore(library).add(course, "旧报告", {}, {
            "version": 1, "course": "药理学", "generated_at": "2026-01-02T08:00:00", "models": [],
            "scope": {"lectures": [], "materials": []},
            "priorities": [{"rank": 1, "key": None, "name": "旧考点"}],
        }, ["fake"])
    legacy = client.get(f"/reports/{legacy_id}").text
    assert "这是旧版报告" in legacy and "data-review-filter" not in legacy


# ---------- 第 4 项：没有速记的报告补一行温和提示 ----------

NO_BRIEF_HINT = "这份没有速记"


def test_report_without_briefs_shows_a_gentle_hint(m1_env):
    """没有考前速记的新格式报告给一行 no-print 提示，并链到课程页重新生成；有速记时不出现。"""
    _run(m1_env)
    client = _client(m1_env)
    plain_id = _seed_report(m1_env, [
        {"rank": 1, "key": 1, "name": "阿司匹林的剂量分段", "priority": 3, "types": [], "summary_md": "先背三段剂量"},
    ])
    plain = client.get(f"/reports/{plain_id}").text
    assert plain.count(NO_BRIEF_HINT) == 1  # 折在「这份报告怎么来的」里，只说一次，说清去哪补
    assert f'<a href="/courses/{m1_env.course_id}#analysis">重写一份</a>' in plain
    assert 'href="/reports/' + str(plain_id) + '?view=brief"' not in plain  # 没有速记就没有切换

    brief_id = _seed_report(m1_env, [
        {"rank": 1, "key": 1, "name": "阿司匹林的剂量分段", "priority": 3, "types": [], "summary_md": "先背三段剂量",
         "brief_md": "- **剂量**：小剂量开始，逐步加量"},
    ])
    brief = client.get(f"/reports/{brief_id}").text
    assert NO_BRIEF_HINT not in brief
    assert f'href="/reports/{brief_id}?view=brief"' in brief  # 有速记时顶栏有切换


# ---------- 验收收口：qa.js 里只能靠源码断言的三处细节 ----------


def test_qa_js_moves_caret_flashes_once_and_flattens_katex():
    """① 预填后光标移到末尾；③ 连点不卡在「已复制」；④ 公式只留可见那一份（KaTeX 的 mathml 副本先删掉）。"""
    app_js = (WEB / "static" / "qa.js").read_text(encoding="utf-8")
    # ① 带初始值的 autofocus 会把光标放在最开头：初始化时挪到末尾
    assert 'textarea[name="question"][autofocus]' in app_js
    assert "box.setSelectionRange(box.value.length, box.value.length)" in app_js
    assert "function setupQuestionPrefill()" in app_js and "setupQuestionPrefill();" in app_js
    # ③ 原文字只在第一次点击时缓存，之后每次先清掉上一个定时器再重设
    assert "if (!button.dataset.copyLabel) button.dataset.copyLabel = button.textContent;" in app_js
    assert "clearTimeout(Number(button.dataset.copyTimer));" in app_js
    # ④ KaTeX 的双层节点：先删 .katex-mathml，再把 .katex 换回 .katex-html 压平后的单行文字
    assert 'clone.querySelectorAll(".katex-mathml")' in app_js
    assert 'el.querySelector(".katex-html")' in app_js
    assert r'replace(/\s+/g, " ").trim()' in app_js



