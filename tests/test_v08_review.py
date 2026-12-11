"""v0.8 总复习：考试方案「其他」脏行、空题型组导出、依据边界、不考条目归底与提示词骨架。"""

from __future__ import annotations

import re
from urllib.parse import unquote

from fastapi.testclient import TestClient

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

from .test_docx_render import docx_text
from .test_pipeline_run import _run

BASE = "http://127.0.0.1"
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
        monkeypatch.setattr(views, name, value)
    client = TestClient(create_app(env.cfg), base_url=BASE, follow_redirects=False)
    response = client.get(path)
    assert response.status_code == 200
    return response.text


def test_review_card_head_lecture_capsule_and_example_seq_are_evidence(m1_env, monkeypatch):
    """卡片头讲次胶囊与例题里的「（第X讲）」都是出处：挂在 data-evidence 上，依据关时页面与打印都不出现。"""
    chapters = [ChapterView("药理学总论", "", [_entry_view(m1_env)], "ready", "", "")]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    assert 'class="appear" data-evidence href="/lectures/' in page
    assert "第1讲·首次讲" in page  # 仍然渲染，只是被 data-evidence 默认隐藏
    assert "<span data-evidence>（第1讲）</span>" in page


def test_review_progress_line_only_mentions_stale_when_nonzero(m1_env, monkeypatch):
    """没有超过 7 天未回顾的知识点时，进度行不再写「0 个超过 7 天未回顾」。"""
    fresh = [ChapterView("药理学总论", "", [_entry_view(m1_env, reviewed=True, review_days=1)], "ready", "", "")]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                 review_book_with_plan=lambda library, course: (fresh, [], ""))
    assert "已复习 1/1 个知识点" in page and "超过 7 天未回顾" not in page

    stale = [ChapterView("药理学总论", "", [_entry_view(m1_env, reviewed=True, review_days=10)], "ready", "", "")]
    old_page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                     review_book_with_plan=lambda library, course: (stale, [], ""))
    assert "其中 1 个超过 7 天未回顾" in old_page


def test_not_generated_notice_is_the_only_entry_when_orphan_reviews_remain(m1_env, monkeypatch):
    """还有残留旧讲义但当前章节都没生成时，只出现一条提示（带删除入口），不再叠一个大提示框和「管理复习讲义」。"""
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
    assert "还没有生成复习讲义，下面先按章节列出各讲笔记要点" in page
    assert "列出各讲笔记原文和老师原话" not in page
    assert 'class="review-manage' not in page
    assert 'form="del-review-points"' in page and "删除旧版总复习" in page


def test_upgradable_chapters_show_one_muted_hint_and_no_per_chapter_rewrite(m1_env, monkeypatch):
    """8 章都是旧格式时：顶部只有 1 行不带提示框样式的小灰字，章节标题旁不再挂 8 个「重写本章」。"""
    chapters = [ChapterView(f"第{i}章", "", [_entry_view(m1_env)], "upgradable", "", "") for i in range(1, 9)]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    assert page.count("还是旧版讲义格式，照常可用") == 1
    assert '<p class="meta hint no-print">有 8 章还是旧版讲义格式，照常可用' in page
    assert 'class="notice no-print">有 8 章' not in page
    assert not any("重写本章" in head for head in re.findall(r"<h2>(.*?)</h2>", page, re.S))
    assert "重写本章" in page  # 逐章重写入口收进「管理复习讲义」
    assert '<span class="chip state-hint">可用新格式重写</span>' in page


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
    assert "本题答题要求" in page and "答案要分点写。" in page
    assert '<span class="chip state-stale no-print">待更新</span>' in page  # 状态胶囊不进打印
    assert f'class="appear no-print" href="/courses/{m1_env.course_id}/review#k-1">原知识点</a>' in page
    assert 'class="appear" data-evidence href="/lectures/' in page

    bare = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=types",
                 type_review_book_with_plan=lambda library, course: (book_with(()), None, None, []))
    assert "type-strategy" not in bare and strategy not in bare


def _point(key: int, priority: int, name: str = "", summary: str = "") -> EntryView:
    return EntryView(key=key, name=name or f"知识点{key}", aliases=(), norm_name=f"知识点{key}", priority=priority,
                     summary_md=summary or f"知识点{key}的要点", generated=True, reviewed=False, sources=[],
                     quotes=[], examples=[])


def test_not_taken_points_are_collected_at_page_end(m1_env, monkeypatch):
    """不考的知识点不出现在章节卡片与侧栏子目录里，全课统一收在页面最末的折叠清单里（只列名称）。"""
    chapters = [ChapterView("高通量测序技术", "", [
        _point(1, 3, "第三代测序技术的基本原理"),
        _point(2, 1, "测序读长的一般知识"),
        _point(3, 0, "第三代测序技术的技术创新", "SMRT 酶学改进：采用耐激光照射的高活性修饰聚合酶……" * 5),
    ], "ready", "", "")]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    assert 'id="excluded"' in page and "不考的知识点（1 个）" in page
    assert '<li>第三代测序技术的技术创新</li>' in page
    assert 'id="k-3"' not in page and 'href="#k-3"' not in page  # 章节卡片与侧栏都不列
    assert "SMRT 酶学改进" not in page  # 不再展开长正文
    assert "其余 1 个一般知识点（★" in page  # 一般知识点仍折在章末


def test_chapter_with_only_excluded_points_is_hidden(m1_env, monkeypatch):
    """整章都只有不考知识点时页面不渲染这个章节、侧栏也不列（与导出一致）；
    未生成 / 待更新的章节照常显示，「生成本章 / 更新本章」按钮保留。"""
    chapters = [ChapterView("只有不考的一章", "", [_point(1, 0, "不考的小节")], "ready", "", ""),
                ChapterView("还没生成的一章", "", [_point(2, 0, "不考的小节二")], "missing", "", ""),
                ChapterView("待更新的一章", "", [_point(3, 0, "不考的小节三")], "stale", "", "")]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    assert 'id="ch-1"' not in page and 'href="#ch-1"' not in page  # 正文与侧栏都没有这一章
    assert "<h2>只有不考的一章" not in page
    assert 'id="ch-2"' in page and 'href="#ch-2"' in page and "生成本章" in page  # 未生成：照常显示
    assert 'id="ch-3"' in page and "更新本章" in page  # 待更新：照常显示
    assert "不考的知识点（3 个）" in page and "<li>不考的小节</li>" in page  # 名称仍收在文末清单


def test_upgradable_chapter_with_only_excluded_points_keeps_manage_forms(m1_env, monkeypatch):
    """旧格式（upgradable）、全是「不考」、没有导语的章节：正文与目录都不渲染，
    但「管理复习讲义」里的重写 / 删除按钮要靠的 gen-ch-N、del-ch-N 两个隐藏表单仍在。"""
    chapters = [ChapterView("只有不考的一章", "", [_point(1, 0, "不考的小节")], "upgradable", "", "")]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    assert 'id="ch-1"' not in page and 'href="#ch-1"' not in page
    assert "<h2>只有不考的一章" not in page
    assert 'id="gen-ch-1"' in page and 'id="del-ch-1"' in page
    assert 'form="gen-ch-1"' in page and 'form="del-ch-1"' in page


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


def test_single_type_page_hides_type_tabs_and_merges_range_toggle(m1_env, monkeypatch):
    """只有一种题型时不显示题型页签；范围切换只剩一份，放进 meta-bar 与进度同一行。"""
    entry = TypeEntryView(key=1, name="阿司匹林的剂量分段", aliases=(), norm_name="阿司匹林的剂量分段",
                          priority=3, answer_md="小于 75 mg 抗血凝", generated=True, reviewed=False,
                          sources=[], quotes=[], examples=[])
    group = TypeGroupView(question_type="简答题", type_key="short", plan_row=None, rules=(), strategy_md="",
                          entries=[entry], extra_entries=[], state="ready", generated_at="", model="")
    book = TypeReviewBook(groups=[group], generic=False, classified=0, unclassified_pending=0,
                          single_type_hint=True)
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=types",
                 type_review_book_with_plan=lambda library, course: (book, None, None, []))
    assert 'aria-label="选择题型"' not in page
    assert page.count('aria-label="显示范围"') == 1
    start = page.index('<div class="meta-bar no-print">')
    bar = page[start:page.index("</div>", start)]
    assert 'aria-label="显示范围"' in bar and "data-review-full-kp" in bar
    assert "wide-only" not in page and "narrow-only" not in page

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
        assert "这个期末一定会考" not in text and "生成时间" not in text

    types = client.get(f"{base}/docx?mode=types")
    assert types.status_code == 200
    assert unquote(types.headers["content-disposition"]).rsplit("''", 1)[1].endswith("-总复习-按题型.docx")
    assert "$" not in docx_text(types.content)
    # 未知题型安全回退全部题型，不 500、文件名不带题型名
    unknown = client.get(f"{base}/docx?mode=types&type=不存在的题型")
    assert unknown.status_code == 200
    assert unquote(unknown.headers["content-disposition"]).rsplit("''", 1)[1].endswith("-总复习-按题型.docx")
    assert "$" not in docx_text(client.get(f"{base}/docx").content)


def test_export_menu_offers_word_and_markdown_per_scope(m1_env, monkeypatch):
    """导出菜单：每个内容选项右侧并排 Word 与 MD；按题型时还多一行「当前题型」。"""
    base = f"/courses/{m1_env.course_id}/review"
    chapters = [ChapterView("药理学总论", "", [_entry_view(m1_env)], "ready", "", "")]
    page = _page(m1_env, monkeypatch, base,
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    assert "全部知识点" in page and "仅重点（★★ 以上）" in page
    for query in ("mode=points", "mode=points&focus=1"):
        assert f'href="{base}/docx?{query}">Word' in page
        assert f'href="{base}/markdown?{query}">MD' in page

    book = _two_type_book()
    type_page = _page(m1_env, monkeypatch, f"{base}?mode=types&type=简答题",
                      type_review_book_with_plan=lambda library, course: (book, None, None, []))
    encoded = "%E7%AE%80%E7%AD%94%E9%A2%98"
    assert "当前题型（简答题）" in type_page
    assert f'href="{base}/docx?mode=types&type={encoded}">Word' in type_page
    assert f'href="{base}/markdown?mode=types&type={encoded}">MD' in type_page
    assert "全部题型" in type_page and "全部题型（仅重点）" in type_page
    assert f'href="{base}/docx?mode=types&focus=1">Word' in type_page
