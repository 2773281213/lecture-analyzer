"""v0.8 总复习：考试方案「其他」脏行、空题型组导出、依据边界、不考条目归底与提示词骨架。"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote

from fastapi.testclient import TestClient

from lecture_analyzer.web import review_page
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.docx_render import DOCX_MIME
from lecture_analyzer.exam_plans import ExamPlan, PlanQuestionType, PlanScope
from lecture_analyzer.knowledge import (
    CourseMemory, ResolvedIntegration, ResolvedKP,
)
from lecture_analyzer.library import Library
from lecture_analyzer.pipeline.review import (
    CURRENT_REVIEW_FORMAT_VERSION, ChapterView, EntryView, build_system_prompt, render_review_markdown, review_book,
)
from lecture_analyzer.pipeline.review_types import (
    TargetType, TypeEntryView, TypeGroupView, TypeReviewBook, build_type_system_prompt,
    render_type_review_markdown, resolve_target_types,
)
from lecture_analyzer.schemas import LectureNotes
from lecture_analyzer.web import create_app, views
from lecture_analyzer.web.exam_plan_page import parse_plan

from .conftest import dialog, notice
from .test_docx_render import docx_text
from .test_pipeline_run import _run

BASE = "http://127.0.0.1"
STATIC = Path(review_page.__file__).with_name("static")
DB = "lecture.db"


class _Form:
    """方案表格的最小输入：只有 get / getlist，和 Starlette 的 FormData 用法一致。"""

    def __init__(self, values: dict[str, str | list[str]]) -> None:
        self.values = values

    def get(self, key: str, default: str = "") -> str:
        value = self.values.get(key, default)
        return value if isinstance(value, str) else default

    def getlist(self, key: str) -> list[str]:
        value = self.values.get(key, [])
        return [value] if isinstance(value, str) else list(value)


def _genome_plan() -> ExamPlan:
    """基因组学真实方案的脏数据：3 条下拉框改过的「其他」行 + 简答题 + 计算题。"""
    return ExamPlan(question_types=[
        PlanQuestionType(name="其他", key="term", count=5, points_each=4),
        PlanQuestionType(name="其他", key="fill", count=10, points_each=2),
        PlanQuestionType(name="其他", key="choice", count=20, points_each=1),
        PlanQuestionType(name="简答题", key="short", count=4, points_each=10),
        PlanQuestionType(name="计算题", key="calculation", count=2, points_each=10),
    ]).computed()


def test_resolve_target_types_restores_other_rows_with_real_keys():
    """「其他」只是没改过的名称：按题型代码还原成正式题型名，不再漏出一个叫「其他」的页签。"""
    targets, generic = resolve_target_types(_genome_plan())
    assert not generic
    assert [t.name for t in targets] == ["名词解释", "填空题", "选择题", "简答题", "计算题"]
    assert [t.key for t in targets] == ["term", "fill", "choice", "short", "calculation"]
    assert targets[0].plan_row["name"] == "名词解释" and targets[0].plan_row["count"] == 5


def test_saved_plan_row_named_other_gets_real_type_name():
    """表格里名称还写着「其他」、下拉框已选具体题型时，保存的题型名改成该题型，不再留下「其他」。"""
    form = _Form({
        "qt_ref": ["", "", ""], "qt_name": ["其他", "其他", "其他"],
        "qt_key": ["other", "term", "short"], "qt_count": ["", "5", "4"],
        "qt_points": ["", "4", "10"], "qt_total": ["", "", ""], "qt_note": ["", "", ""],
    })
    plan = parse_plan(form, ExamPlan())
    # 第一行名称是「其他」、代码也是 other 且什么都没填：空白占位行直接丢弃
    assert [(item.name, item.key, item.count) for item in plan.question_types] == [
        ("名词解释", "term", 5), ("简答题", "short", 4)]


def test_other_row_without_a_valid_type_key_saves_instead_of_failing():
    """名称是「其他」、下拉框没选具体题型（key 为空或无效）时按名称存，不再 KeyError 让保存页 500。"""
    for key in ("", "bogus"):
        form = _Form({"qt_ref": [""], "qt_name": ["其他"], "qt_key": [key], "qt_count": ["5"],
                      "qt_points": ["4"], "qt_total": [""], "qt_note": [""]})
        plan = parse_plan(form, ExamPlan())
        assert [(item.name, item.key, item.count) for item in plan.question_types] == [("其他", "other", 5)]


def test_row_with_only_a_selected_type_is_kept():
    """新增一行只选了下拉框里的题型（名称、题数、分值、说明都没填）也要按题型名保存，不再整行丢掉。"""
    form = _Form({"qt_ref": [""], "qt_name": [""], "qt_key": ["choice"], "qt_count": [""],
                  "qt_points": [""], "qt_total": [""], "qt_note": [""]})
    plan = parse_plan(form, ExamPlan())
    assert [(item.name, item.key) for item in plan.question_types] == [("选择题", "choice")]


def test_blank_other_row_is_still_dropped():
    """名称「其他」+ 题型 other + 什么都没填的空白行照旧丢弃（新增行默认就是这样）。"""
    form = _Form({"qt_ref": [""], "qt_name": ["其他"], "qt_key": ["other"], "qt_count": [""],
                  "qt_points": [""], "qt_total": [""], "qt_note": [""]})
    assert parse_plan(form, ExamPlan()).question_types == []


def _entry(key: int, priority: int) -> TypeEntryView:
    return TypeEntryView(key=key, name=f"知识点{key}", aliases=(), norm_name=f"知识点{key}", priority=priority,
                         answer_md=f"知识点{key}的答题要点", generated=True, reviewed=False, sources=[], quotes=[],
                         examples=[])


def _group(name: str, key: str, entries: list[TypeEntryView], strategy: str = "") -> TypeGroupView:
    return TypeGroupView(question_type=name, type_key=key, plan_row=None, rules=(), strategy_md=strategy,
                         entries=entries, extra_entries=[], state="ready", generated_at="", model="")


def _entry_view(env, *, priority: int = 3, reviewed: bool = False, review_days: int | None = None) -> EntryView:
    """一条真实形状的复习条目：带讲次胶囊、一条已校验原话和一道例题。"""
    lecture_id = getattr(env, "lecture_id", 1)
    return EntryView(
        key=1, name="阿司匹林的剂量分段", aliases=(), norm_name="阿司匹林的剂量分段", priority=priority,
        summary_md="小于 $75$ mg：**抗血凝**", generated=True, reviewed=reviewed,
        sources=[{"seq": 1, "lecture_id": lecture_id, "role": "首次讲", "t": 2000}],
        quotes=[{"label": "提示考试", "type": "exam_hint", "strength": 3, "quote": "这个期末一定会考",
                 "meaning": "", "seq": 1, "lecture_id": lecture_id, "t": 2000}],
        examples=[{"title": "剂量计算例题", "problem_md": "已知半衰期 4 小时，求给药间隔。", "solution_md": "",
                   "seq": 1, "lecture_id": lecture_id, "t": None}],
        review_days=review_days,
    )


def _page(env, monkeypatch, path: str, **patches) -> str:
    """打开总复习页面；patches 替换 views 里的数据来源。"""
    for name, value in patches.items():
        monkeypatch.setattr(review_page if hasattr(review_page, name) else views, name, value)
    client = TestClient(create_app(env.cfg), base_url=BASE, follow_redirects=False)
    response = client.get(path)
    assert response.status_code == 200
    return response.text


def test_review_card_shows_lectures_and_teacher_quote_as_evidence(m1_env, monkeypatch):
    """每条都看得到出处：第几讲（带时间，点了能去听）、老师原话、例题在第几讲。"""
    chapters = [ChapterView("药理学总论", "", [_entry_view(m1_env)], "ready", "", "")]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    assert f'data-source href="/lectures/{m1_env.lecture_id}?t=2000" title="第 1 讲首次讲">第 1 讲</a>' in page
    assert '<span class="hl">这个期末一定会考</span>' in page and '>说到考试<u>看' in page and "data-play>听这一句</button>" in page
    assert "例题：剂量计算例题（第 1 讲）" in page


def test_seen_note_says_how_many_days_only_when_known(m1_env, monkeypatch):
    """看过的那一个写着几天前看过；今天看的、没看过、或不知道哪天看的，不写天数。"""
    for days, expected in ((1, "1 天前看过了"), (10, "10 天前看过了"), (0, ""), (None, "")):
        chapters = [ChapterView("药理学总论", "", [_entry_view(m1_env, reviewed=days is not None, review_days=days)],
                                "ready", "", "")]
        page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                     review_book_with_plan=lambda library, course, rows=chapters: (rows, [], ""))
        assert expected in page if expected else "天前看过了" not in page


def test_not_generated_notice_is_the_only_entry_when_orphan_reviews_remain(m1_env, monkeypatch):
    """还有残留旧讲义但当前章节都没生成时，页顶不提；删除和「写成讲义」都在「讲义」里。"""
    from .conftest import make_profile
    from lecture_analyzer.knowledge import CourseMemory
    from lecture_analyzer.pipeline.review import StoredChapter

    with Library(m1_env.cfg.data_dir / DB) as library:
        course = library.course_by_id(m1_env.course_id)
        CourseMemory(library).save_review(
            course.id, "旧章节", "fp", StoredChapter(overview_md="旧概览", entries=[]).model_dump_json(),
            make_profile(),
        )

    chapters = [ChapterView("药理学总论", "", [_entry_view(m1_env)], "missing", "", "")]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    box = dialog(page, "handout")
    assert "现在显示的是每节课笔记里的原文" in box and ">写成讲义</button>" in box
    assert not notice(page)
    assert ">删除全部讲义</button>" in box and page.count(">删除全部讲义</button>") == 1
    assert 'name="chapter" value="旧章节"' not in box  # 旧章节不在当前目录里，只能整份删


def test_upgradable_chapters_are_only_mentioned_in_the_handout_dialog(m1_env, monkeypatch):
    """8 章都是旧格式时：正文里不提，「讲义」表里每章写明状态并能重写。"""
    chapters = [ChapterView(f"第{i}章", "", [_entry_view(m1_env)], "upgradable", "", "") for i in range(1, 9)]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    box = dialog(page, "handout")
    assert not notice(page) and page.count("以前的格式") == box.count("以前的格式") == 8
    assert box.count(">重写这一章</button>") == 8 and page.count("重写这一章") == 8


def test_type_tab_hides_generated_strategy_and_prints_clean(m1_env, monkeypatch):
    """按题型的答题要求只来自考试方案；模型写的 strategy_md 不再渲染（空方案时连策略框都没有）。"""
    entry = TypeEntryView(key=1, name="阿司匹林的剂量分段", aliases=(), norm_name="阿司匹林的剂量分段",
                          priority=3, answer_md="小于 $75$ mg：**抗血凝**", generated=True, reviewed=False,
                          sources=[{"seq": 1, "lecture_id": m1_env.lecture_id, "role": "首次讲", "t": 2000}],
                          quotes=[], examples=[])
    strategy = "先拆解设问再逐点作答，写出规范公式并明确临界阈值。"

    def book_with(rules: tuple[str, ...]) -> TypeReviewBook:
        group = TypeGroupView(question_type="简答题", type_key="short", plan_row=None, rules=rules,
                              strategy_md=strategy, entries=[entry], extra_entries=[], state="stale",
                              generated_at="", model="")
        return TypeReviewBook(groups=[group], generic=False, classified=0, unclassified_pending=0,
                              single_type_hint=False)

    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=types",
                 type_review_book_with_plan=lambda library, course: (book_with(("答案要分点写。",)), None, None, []))
    assert strategy not in page
    assert '<div data-part-rules><h3>答题要求</h3>' in page and page.count("答案要分点写。") == 1
    assert "这些答案旧了" in notice(page) and "现在照样能看，不做也行" in notice(page)
    assert f'href="/courses/{m1_env.course_id}/review?mode=points#k-1">看笔记里怎么写的</a>' in page
    assert f'data-source href="/lectures/{m1_env.lecture_id}?t=2000"' in page

    bare = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=types",
                 type_review_book_with_plan=lambda library, course: (book_with(()), None, None, []))
    assert "答题要求" not in bare and strategy not in bare


def _point(key: int, priority: int, name: str = "", summary: str = "") -> EntryView:
    return EntryView(key=key, name=name or f"知识点{key}", aliases=(), norm_name=f"知识点{key}", priority=priority,
                     summary_md=summary or f"知识点{key}的要点", generated=True, reviewed=False, sources=[],
                     quotes=[], examples=[])


def test_not_taken_points_are_marked_and_left_out_of_the_default_scope(m1_env, monkeypatch):
    """老师说不考的：标明「老师说不考」，翻的时候不放进来，只在目录最后折着。"""
    chapters = [ChapterView("高通量测序技术", "", [
        _point(1, 3, "第三代测序技术的基本原理"),
        _point(2, 1, "测序读长的一般知识"),
        _point(3, 0, "第三代测序技术的技术创新"),
    ], "ready", "", "")]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    card = page[page.index('id="k-3"'):]
    assert 'data-level="0"' in card[:400] and '<p class="weight">老师说不考</p>' in card[:1200]
    assert page.count(">老师说不考</p>") == 1
    toc = page[page.index('id="toc"'):page.index("</main>")]
    listed, skipped = toc.split("老师说不考的 1 个</summary>")
    assert 'data-for="k-3"' in skipped and 'data-for="k-3"' not in listed and "第三代测序技术的技术创新" in skipped
    assert 'data-scope="key" data-start="k-1"' in page and "全部 <span data-n>2</span>" in toc


def test_not_taken_points_fold_on_screen_and_print_only_the_name():
    """不考的内容不占地方：哪个范围里都翻不到，要从目录最后点进去；打印只留名字。"""
    script = (STATIC / "review.js").read_text(encoding="utf-8")
    assert "all: { name: \"\", test: (card) => card.level > 0 }" in script
    printing = (STATIC / "review.css").read_text(encoding="utf-8").split("@media print")[-1]
    assert '.leaves[data-level="0"] :is(.quotes, .leaf.r) { display: none !important; }' in printing


def test_chapter_with_only_excluded_points_stays_reachable(m1_env, monkeypatch):
    """整章都是老师说不考的：翻不到，但目录最后能点进去；哪种状态的章都能在「讲义」里写、更新、删除。"""
    chapters = [ChapterView("只有不考的一章", "", [_point(1, 0, "不考的小节")], "ready", "", ""),
                ChapterView("还没生成的一章", "", [_point(2, 0, "不考的小节二")], "missing", "", ""),
                ChapterView("待更新的一章", "", [_point(3, 0, "不考的小节三")], "stale", "", ""),
                ChapterView("要考的一章", "", [_point(4, 3)], "ready", "", "")]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    assert 'data-scope="key" data-start="k-4"' in page and "老师说不考的 3 个</summary>" in page
    assert re.findall(r'<article [^>]*data-level="(\d)"', page) == ["0", "0", "0", "3"]
    box = dialog(page, "handout")
    assert ">写这一章</button>" in box and ">更新这一章</button>" in box and box.count(">重写这一章</button>") == 2


def test_upgradable_chapter_with_only_excluded_points_keeps_manage_forms(m1_env, monkeypatch):
    """旧格式、全是「不考」、没有导语的章：「讲义」里的重写和删除仍在；没有别的内容时就从它看起，打开不是空的。"""
    chapters = [ChapterView("只有不考的一章", "", [_point(1, 0, "不考的小节")], "upgradable", "", "")]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    assert "老师说不考的 1 个" in page and 'data-start="k-1"' in page and "不考的小节" in page
    box = dialog(page, "handout")
    assert box.count('name="chapter" value="只有不考的一章"') == 2  # 重写、删除各一个表单
    assert ">重写这一章</button>" in box and ">删除</button>" in box


def test_markdown_puts_not_taken_points_in_a_final_list(tmp_path):
    """总复习.md 只导出必考/次重点/一般条目，不考的知识点只在文末「不考的知识点」列名称。"""
    library = Library(tmp_path / DB)
    course = library.add_course("基因组学", CourseSettings(subject="基因组学"))
    with library:
        chapters = [ChapterView("高通量测序技术", "", [
            _point(1, 3, "第三代测序技术的基本原理"),
            _point(2, 0, "第三代测序技术的技术创新", "SMRT 酶学改进：采用耐激光照射的高活性修饰聚合酶"),
        ], "ready", "", ""), ChapterView("只有不考的一章", "", [_point(3, 0, "不考的小节")], "ready", "", "")]
        markdown = render_review_markdown(course, chapters)
    assert "### 第三代测序技术的基本原理 ★★★" in markdown
    assert "### 第三代测序技术的技术创新" not in markdown and "SMRT 酶学改进" not in markdown
    assert "## 只有不考的一章" not in markdown  # 整章都不考时不导出空章节标题
    assert markdown.rstrip().endswith("## 不考的知识点\n\n- 第三代测序技术的技术创新\n- 不考的小节")


def _two_lecture_course(tmp_path):
    """一讲一课、两讲讲同一个知识点：第二个知识点的要点由各讲笔记原文拼成。"""
    library = Library(tmp_path / DB)
    course = library.add_course("药理学", CourseSettings(subject="药理学"))
    lectures = [library.add_lecture(course, seq, [tmp_path / f"{seq}.wav"]) for seq in (1, 2)]
    for lecture, text in zip(lectures, ("第一讲写的要点", "第二讲写的要点")):
        library.save_notes(lecture.id, LectureNotes(
            title="t", outline=["o"], examples=[], homework=[], signals=[],
            knowledge_points=[{"name": "阿司匹林的剂量分段", "summary_md": text, "slide_pages": [],
                               "segment_ids": [1], "minutes": 5}],
        ), "fake", "fake-model")
    memory = CourseMemory(library)
    memory.apply(course, lectures[0].id, ResolvedIntegration(
        kps=[ResolvedKP(note_index=1, key=1, is_new=True, name="阿司匹林的剂量分段", chapter="总论",
                        aliases=[], role="first", minutes=5)], signal_keys=[], references=[]))
    memory.apply(course, lectures[1].id, ResolvedIntegration(
        kps=[ResolvedKP(note_index=1, key=1, is_new=False, name="阿司匹林的剂量分段", chapter="总论",
                        aliases=[], role="review", minutes=5)], signal_keys=[], references=[]))
    return library, course


def test_markdown_fallback_for_multi_lecture_points_has_no_lecture_prefix(tmp_path):
    """多讲拼回的笔记原文不再带「**第1讲**」前缀（既泄露讲次，又破坏有序列表解析）。"""
    library, course = _two_lecture_course(tmp_path)
    with library:
        markdown = render_review_markdown(course, review_book(library, course))
    assert "第一讲写的要点" in markdown and "第二讲写的要点" in markdown
    assert "**第1讲**" not in markdown and "**第2讲**" not in markdown


def test_not_taken_scope_is_injected_into_type_prompt(tmp_path):
    """考试方案里写明「不考」的子主题要进按题型的系统提示词，并配一条「一律略去、不得展开」的硬指令。"""
    library = Library(tmp_path / DB)
    course = library.add_course("基因组学", CourseSettings(subject="基因组学"))
    plan = ExamPlan(question_types=[PlanQuestionType(name="简答题", key="short", count=4)],
                    scope=[PlanScope(kind="exclude", text="SMRT 技术的技术创新部分（酶学改进等）可以不记")]).computed()
    with library:
        [short] = resolve_target_types(plan)[0]
        prompt = build_type_system_prompt(course, short)
    assert "- 不考：SMRT 技术的技术创新部分（酶学改进等）可以不记" in prompt
    assert "一律略去" in prompt
    assert "{{" not in prompt


def test_generic_type_targets_keep_the_plan_scope(tmp_path):
    """方案里没有有效题型、回退到通用 6 题型时，考试范围（标为「不考」的条目）照样进按题型的系统提示词。"""
    library = Library(tmp_path / DB)
    course = library.add_course("基因组学", CourseSettings(subject="基因组学"))
    plan = ExamPlan(question_types=[PlanQuestionType(name="其他", key="other")],
                    scope=[PlanScope(kind="exclude", text="SMRT 技术的技术创新部分可以不记")]).computed()
    with library:
        targets, generic = resolve_target_types(plan)
        assert generic
        prompt = build_type_system_prompt(course, targets[0])
    assert "- 不考：SMRT 技术的技术创新部分可以不记" in prompt
    assert "一律略去" in prompt


def test_review_prompts_write_points_through_and_skip_mistakes(tmp_path):
    """按章提示词按星级安排详略、不压条数、不列易错点并附一条详细结构示意；
    按题意提示词同样写全写透，公式只写一次。"""
    library = Library(tmp_path / DB)
    course = library.add_course("基因组学", CourseSettings(subject="基因组学"))
    with library:
        chapter_prompt = build_system_prompt(course)
        type_prompt = build_type_system_prompt(course, TargetType("计算题", "calculation", None, ()))
    assert ("★★★：先用 1 句给出**核心结论**，再按逻辑维度分条详细展开机制、步骤、条件、分类对比、关键数值、公式与课堂举例"
            "（每条可写多句，不设条数和字数上限，把得分点写全写透）") in chapter_prompt
    assert ("★★：先用 1 句给出**核心结论**，再分条讲清核心机制、关键条件与必记数值，详略适中") in chapter_prompt
    assert "★：1–3 句简要概括定义与核心结论，不铺开长列表" in chapter_prompt
    assert "不考：固定 1 句简要交代概念定位，不展开正文" in chapter_prompt
    # 不再有字数/条数硬上限，也不再要求单列易错条目
    assert "硬性上限" not in chapter_prompt and "260 字" not in chapter_prompt and "≤45 字" not in chapter_prompt
    assert "不要单列「易错点」「易错提醒」「陷阱」条目或小节" in chapter_prompt
    # 卡片内不许复述前文，正文克制加粗（2–3 处）
    assert "**不要重复复述**" in chapter_prompt and "只**加粗** 2–3 处" in chapter_prompt
    assert "不要刻意压缩成简略速记" in chapter_prompt
    # 一条只讲结构的正面范例（详细展开的样子），锚定颗粒度而不是照抄某门课的内容
    assert "**核心结论**：用 **A 因子**控制每步只放行 **1 个单位**" in chapter_prompt
    assert "只是结构示意" in chapter_prompt
    assert "**易错点**" not in chapter_prompt
    assert "按得分点写全写透" in type_prompt and "1–3 句最关键的结论" in type_prompt
    assert "不要单列「易错点」「易错提醒」条目或小节" in type_prompt and "写完整" not in type_prompt
    assert "不再用中文版重复改写" in type_prompt and "分号并列" in type_prompt
    assert CURRENT_REVIEW_FORMAT_VERSION == 3


def test_type_export_skips_empty_groups_and_other_heading(tmp_path):
    """导出不出现空 `## 其他`，也不给 0 条目的题型留空标题；模型写的 strategy_md 同样不导出。"""
    library = Library(tmp_path / DB)
    course = library.add_course("基因组学", CourseSettings(subject="基因组学"))
    with library:
        book = TypeReviewBook(
            groups=[_group("其他", "other", []), _group("计算题", "calculation", []),
                    _group("简答题", "short", [_entry(5, 3)], strategy="简答题作答时先按设问拆解出核心概念……")],
            generic=False, classified=0, unclassified_pending=0, single_type_hint=False,
        )
        markdown = render_type_review_markdown(course, book)
    assert "## 其他" not in markdown and "## 计算题" not in markdown
    assert "## 简答题" in markdown and "知识点5的答题要点" in markdown
    assert "先按设问拆解出核心概念" not in markdown
    assert "\n\n\n" not in markdown  # 标题与第一个二级标题之间不再留双空行


def test_type_export_has_no_double_blank_lines_with_generic_and_global_rules(tmp_path):
    """generic 与通用答题要求两条路径同时存在时，也不出现 3 个连续换行。"""
    library = Library(tmp_path / DB)
    course = library.add_course("药理学", CourseSettings(subject="药理学"))
    entry = TypeEntryView(key=1, name="知识点1", aliases=(), norm_name="知识点1", priority=3,
                          answer_md="知识点1的答题要点", generated=True, reviewed=False, sources=[], quotes=[],
                          examples=[])
    group = TypeGroupView(question_type="简答题", type_key="short", plan_row=None, rules=("专属要求",),
                          strategy_md="", entries=[entry], extra_entries=[], state="ready",
                          generated_at="", model="", global_rules=("通用要求",))
    book = TypeReviewBook(groups=[group], generic=True, classified=0, unclassified_pending=0,
                          single_type_hint=False)
    with library:
        markdown = render_type_review_markdown(course, book)
    assert "\n\n\n" not in markdown
    assert "**通用答题要求**" in markdown and "**本题答题要求**" in markdown


def test_scope_row_leaves_out_empty_and_duplicate_levels(m1_env, monkeypatch):
    """只有一种题型、一条划重点时：目录里不列空的「老师说会考的」，也不列和「全部」一样多的。"""
    entry = TypeEntryView(key=1, name="阿司匹林的剂量分段", aliases=(), norm_name="阿司匹林的剂量分段",
                          priority=3, answer_md="小于 75 mg 抗血凝", generated=True, reviewed=False,
                          sources=[], quotes=[], examples=[])
    group = TypeGroupView(question_type="简答题", type_key="short", plan_row=None, rules=(), strategy_md="",
                          entries=[entry], extra_entries=[], state="ready", generated_at="", model="")
    book = TypeReviewBook(groups=[group], generic=False, classified=0, unclassified_pending=0,
                          single_type_hint=True)
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=types",
                 type_review_book_with_plan=lambda library, course: (book, None, None, []))
    toc = page[page.index('id="toc"'):page.index("</main>")]
    assert re.findall(r'data-scope="\w+"[^>]*>([^<]+) <span data-n>(\d+)', toc) == [("全部", "1"), ("没看过的", "1")]


# ---------- 导出多选项（全部 / 仅重点、全部题型 / 当前题型）与 Word ----------


def _focus_chapters() -> list[ChapterView]:
    """三章：一章含三档星级与不考条目，一章只有 ★（仅重点时应整章跳过），
    还有一章只有导语、没有可展开条目（全量导出照旧保留，仅重点时跳过）。"""
    return [ChapterView("重点章", "", [_point(1, 3), _point(2, 2), _point(3, 1), _point(4, 0)], "ready", "", ""),
            ChapterView("只有一星章", "", [_point(5, 1)], "ready", "", ""),
            ChapterView("导语章", "本章只有导语。", [_point(6, 0)], "ready", "", "")]


def _typed(key: int, priority: int, name: str) -> TypeEntryView:
    return TypeEntryView(key=key, name=name, aliases=(), norm_name=name, priority=priority,
                         answer_md=f"{name}的答题要点", generated=True, reviewed=False, sources=[], quotes=[],
                         examples=[])


def _two_type_book() -> TypeReviewBook:
    """两个题型：简答题有 ★★★/★/不考条目与「其余候选」，名词解释有一条 ★★。"""
    rules = ("答案要分点写。",)
    short = TypeGroupView(question_type="简答题", type_key="short", plan_row=None, rules=("先写结论。",),
                          strategy_md="", entries=[_typed(1, 3, "三星简答"), _typed(2, 1, "一星简答"),
                                                   _typed(3, 0, "不考简答")],
                          extra_entries=[_typed(4, 1, "候选简答")], state="ready", generated_at="", model="",
                          global_rules=rules)
    term = TypeGroupView(question_type="名词解释", type_key="term", plan_row=None, rules=(), strategy_md="",
                         entries=[_typed(5, 2, "两星名解")], extra_entries=[], state="ready", generated_at="",
                         model="", global_rules=rules)
    return TypeReviewBook(groups=[short, term], generic=False, classified=0, unclassified_pending=0,
                          single_type_hint=False)


def test_chapter_export_focus_only_keeps_two_stars_and_skips_thin_chapters(tmp_path):
    """按章导出 ?focus=1：只留 ★★ 及以上、整章都是 ★ 就跳过、不写文末不考清单；默认仍是全量。"""
    library = Library(tmp_path / DB)
    course = library.add_course("基因组学", CourseSettings(subject="基因组学"))
    with library:
        full = render_review_markdown(course, _focus_chapters())
        focus = render_review_markdown(course, _focus_chapters(), focus_only=True)

    assert full.splitlines()[0] == "# 基因组学 · 总复习"
    assert "### 知识点3 ★" in full and "### 知识点4 （不考）" not in full
    assert "## 不考的知识点" in full and "- 知识点4" in full  # 磁盘导出（默认参数）仍是全量
    # 只有导语、没有可展开条目的章：全量照旧保留（磁盘上的 总复习.md 不变），仅重点时跳过
    assert "## 导语章" in full and "本章只有导语。" in full
    assert "## 导语章" not in focus
    assert focus.splitlines()[0] == "# 基因组学 · 总复习（重点）"
    assert "（已过滤 ★ 与不考）" in focus
    assert "### 知识点1 ★★★" in focus and "### 知识点2 ★★" in focus
    assert "知识点3 ★" not in focus and "知识点4" not in focus
    assert "## 只有一星章" not in focus and "## 不考的知识点" not in focus


def test_type_export_can_pick_one_question_type_and_drop_extras(tmp_path):
    """按题型导出：type 命中某个题型时只导这一组（未命中回退全部），focus=1 再清空「其余候选」。"""
    library = Library(tmp_path / DB)
    course = library.add_course("基因组学", CourseSettings(subject="基因组学"))
    book = _two_type_book()
    with library:
        only_short = render_type_review_markdown(course, book, question_type="简答题")
        focus = render_type_review_markdown(course, book, question_type="简答题", focus_only=True)
        unknown = render_type_review_markdown(course, book, question_type="不存在的题型")
        whole = render_type_review_markdown(course, book)

    assert only_short.splitlines()[0] == "# 基因组学 · 总复习（简答题）"
    assert "三星简答" in only_short and "## 名词解释" not in only_short and "两星名解" not in only_short
    assert only_short.count("答案要分点写。") == 1  # 通用答题要求仍只写一次
    assert "候选简答" in only_short  # 未过滤时「其余候选知识点」照常保留
    assert focus.splitlines()[0] == "# 基因组学 · 总复习（简答题 · 重点）"
    assert "三星简答" in focus and "一星简答" not in focus and "不考简答" not in focus
    assert "其余候选知识点" not in focus and "候选简答" not in focus
    # 未命中的题型安全回退全部题型，标题不带题型名
    assert unknown.splitlines()[0] == "# 基因组学 · 总复习（按题型）" and "两星名解" in unknown
    # 默认（磁盘导出走的路）仍是全量
    assert whole.splitlines()[0] == "# 基因组学 · 总复习（按题型）"
    assert "一星简答" in whole and "候选简答" in whole and "两星名解" in whole


def test_review_docx_route_returns_valid_word_for_both_modes(m1_env):
    """总复习 Word：按章（含 ?focus=1）与按题型都能下到合法 .docx，文件名区分，正文零 $ 零依据。"""
    _run(m1_env)
    client = TestClient(create_app(m1_env.cfg), base_url=BASE, follow_redirects=False)
    base = f"/courses/{m1_env.course_id}/review"

    for query, suffix in (("", "-总复习.docx"), ("?focus=1", "-总复习-重点.docx")):
        response = client.get(f"{base}/docx{query}")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith(DOCX_MIME)
        assert unquote(response.headers["content-disposition"]).rsplit("''", 1)[1].endswith(suffix)
        text = docx_text(response.content)
        assert "阿司匹林的剂量分段" in text
        assert "课内原文：「这个期末一定会考」" in text and "生成时间" not in text

    types = client.get(f"{base}/docx?mode=types")
    assert types.status_code == 200
    assert unquote(types.headers["content-disposition"]).rsplit("''", 1)[1].endswith("-总复习-按题型.docx")
    assert "$" not in docx_text(types.content)
    # 未知题型安全回退全部题型，不 500、文件名不带题型名
    unknown = client.get(f"{base}/docx?mode=types&type=不存在的题型")
    assert unknown.status_code == 200
    assert unquote(unknown.headers["content-disposition"]).rsplit("''", 1)[1].endswith("-总复习-按题型.docx")
    assert "$" not in docx_text(client.get(f"{base}/docx").content)


def test_export_dialog_offers_word_and_markdown(m1_env, monkeypatch):
    """「打印」：Word 和 Markdown 带着现在的排法；按题型时能只选一种。选范围后由 review.js 填上。"""
    base = f"/courses/{m1_env.course_id}/review"
    chapters = [ChapterView("药理学总论", "", [_entry_view(m1_env), _point(2, 1)], "ready", "", "")]
    box = dialog(_page(m1_env, monkeypatch, base,
                       review_book_with_plan=lambda library, course: (chapters, [], "")), "export")
    assert "重点和强调过的 1 个" in box and "全部 2 个" in box
    form = box[box.index("<form"):]
    assert form.startswith(f'<form method="get" action="{base}/docx"') and '<button class="btn go" data-word>存成 Word</button>' in form
    assert 'name="mode" value="points"' in form and 'name="which" value="all" checked' in form and 'name="size"' in form
    assert f'data-file href="{base}/markdown?mode=points">Markdown</a>' in box

    book = _two_type_book()
    box = dialog(_page(m1_env, monkeypatch, f"{base}?mode=types&type=简答题",
                       type_review_book_with_plan=lambda library, course: (book, None, None, [])), "export")
    assert 'name="mode" value="types"' in box and '<select name="part" data-print-parts><option value="">全部</option>' in box
    assert re.search(r'<option value="(t-\d+)" data-part="\1">简答题</option>', box)
