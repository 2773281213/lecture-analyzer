import json

from fastapi.testclient import TestClient
from typer.testing import CliRunner

from lecture_analyzer.course import CourseSettings
from lecture_analyzer.knowledge import CourseMemory, HistorySignal, KnowledgePoint, KPAppearance, LectureCache
from lecture_analyzer.library import Course, Library
from lecture_analyzer.pipeline.integrate import integrate_through
from lecture_analyzer.pipeline.memory import Item, Section, assemble
from lecture_analyzer.pipeline.review import (
    CLASSIFY_OUTPUT_RATIO, REVIEW_OUTPUT_RATIO, ChapterInput, CourseMaterial, PlannedChapter, ReviewContext,
    ReviewEstimate, StoredChapter, balanced_chunks, build_system_prompt, chapter_inputs, course_system_prompt,
    estimate_points_review, generate_review, kp_priority, plan_review, render_review_markdown, resolve_review,
    review_book, review_book_with_plan, update_review_for,
)
from lecture_analyzer.pipeline.run import LectureRunner
from lecture_analyzer.schemas import LectureNotes, ReviewChapter
from lecture_analyzer.web import create_app

from .conftest import RoutingProvider, make_profile
from .test_integrate import RESULTS, _context, course_env  # noqa: F401 —— 复用整合测试的课程


def _signal(kind, strength=2, seq=1):
    return HistorySignal(key=1, lecture_id=1, seq=seq, type=kind, strength=strength, quote="q", segment_ids=[1])


def test_priority_rules():
    assert kp_priority([_signal("exam_hint", 1)], 1) == 3
    assert kp_priority([_signal("emphasis", 3)], 1) == 3
    assert kp_priority([_signal("emphasis", 2)], 1) == 2
    assert kp_priority([_signal("common_mistake", 1)], 1) == 2
    assert kp_priority([], 2) == 2  # 在两讲以上出现
    assert kp_priority([_signal("recap", 1)], 1) == 1
    assert kp_priority([_signal("scope_exclude", 3)], 3) == 0
    assert kp_priority([_signal("scope_exclude", 2)], 3) == 2  # 较弱的"不考"不整体排除
    assert kp_priority([_signal("scope_exclude", 3), _signal("exam_hint", 2)], 1) == 3


def _chapter(overview, entries):
    return json.dumps({"overview_md": overview, "entries": [
        {"kp": kp, "summary_md": summary, "sources": sources, "emphasis": emphasis, "examples": []}
        for kp, summary, sources, emphasis in entries
    ]}, ensure_ascii=False)


def _integrated(course_env):  # noqa: F811
    library, course, ids = course_env
    ctx, _ = _context(library, [RESULTS[1], RESULTS[2], RESULTS[3]])
    integrate_through(ctx, course, library.lecture_by_id(ids[3]))
    return library, course, ids


def test_generate_review_by_chapter_with_validated_references(course_env):  # noqa: F811
    library, course, ids = _integrated(course_env)
    planned = plan_review(library, course)
    assert [p.input.chapter for p in planned] == ["命名", "分类", "形态"] and all(p.needed for p in planned)
    responses = [
        _chapter("命名一章", [("K1", "按宿主命名", ["L1N1"], [])]),
        _chapter("分类一章", [("K2", "ICTV 按复制方式分类", ["L1N2", "L9N9"], ["Q1", "Q7"]), ("K9", "不在本章", [], [])]),
        _chapter("形态一章", [("K4", "衣壳对称", ["L3N2"], ["Q1"])]),
    ]
    provider = RoutingProvider({"ReviewChapter": responses}, make_profile())
    notes = generate_review(ReviewContext(library, provider), course, planned)
    assert notes[1] == "分类：2 个知识点（1 个由程序补全）"  # K3 卫星病毒模型漏写
    assert "[Q1] K2 · 强调·强度2 · 第1讲 00:00：「复制方式很重要」" in provider.calls[1]["parts"][0].text

    chapters = {c.chapter: c for c in review_book(library, course)}
    classify = chapters["分类"]
    assert classify.state == "ready" and classify.overview_md == "分类一章"
    k2, k3 = classify.entries
    assert (k2.name, k2.priority, k2.summary_md, k2.generated) == ("ICTV 分类", 2, "ICTV 按复制方式分类", True)
    assert [s["seq"] for s in k2.sources] == [1]  # 无效的 L9N9 被丢弃
    assert [q["quote"] for q in k2.quotes] == ["复制方式很重要", "昨天学过分类"]  # 引用的在前，其余按强度
    assert not k3.generated and "卫星病毒的要点" in k3.summary_md and "**第2讲**：" not in k3.summary_md  # 单讲原文不加讲次前缀
    assert chapters["形态"].entries[0].quotes[0]["quote"] == "衣壳一定要记住"

    markdown = render_review_markdown(course, list(chapters.values()))
    assert "### ICTV 分类 ★★" in markdown
    # v0.7 起导出不带依据：老师原话只在页面上可选展示，导出的 .md 里不出现（数据模型仍保留，见上面的 quotes 断言）
    assert "- 强调（第1讲 00:00）" not in markdown and "复制方式很重要" not in markdown

    # 材料没变：不需要重新生成；改了第 3 讲的笔记：只有「形态」一章待更新
    assert not any(p.needed for p in plan_review(library, course))
    notes3 = library.notes(ids[3])
    notes3.knowledge_points[1].summary_md = "衣壳对称：二十面体与螺旋"
    library.save_notes(ids[3], notes3, "fake", "fake-model")
    assert [p.input.chapter for p in plan_review(library, course) if p.needed] == ["形态"]
    assert {c.chapter: c.state for c in review_book(library, course)}["形态"] == "stale"
    with Library(library.path) as other:
        assert [row["step"] for row in other.cost_summary(course)] == ["integrate", "review"]


def test_review_text_has_no_citations_or_repeated_title():
    # M4 验收：要点里留着「（见 Q6、Q7）」「（Q7，重点）」这类编号（页面不显示编号），开头还重复知识点名称
    def kp(key, name):
        return KnowledgePoint(key=key, name=name, chapter="总论", aliases=(),
                              appearances=(KPAppearance(lecture_id=1, seq=1, note_index=key, role="first", minutes=5),))

    chapter = ChapterInput("总论", [kp(3, "基因组的极性（正链、负链）"), kp(4, "第V类：负极性单链RNA病毒的增殖策略"),
                                  kp(5, "药物作用机制"), kp(6, "噬菌体药物与噬菌体裂解酶")], [],
                           sources={"L1N3": (1, 3)}, quotes={1: 11, 2: 12}, examples={1: (1, 0)})
    entries = [
        ("K3", "## 基因组的极性\n\n- 正链（Q1，重点）与 mRNA 同向（见 Q1、Q2）\n- 双向性（具体操作，见例题 E1）；"
               "垂直传播（种子传毒也算，见 K3。）\n- 雌二醇（E2）、大肠杆菌（K12）、（见第 3 讲）、（L1N3 之外）照常保留"),
        ("K4", "**第V类：负极性单链RNA病毒**\n\n- 几乎都有包膜"),
        ("K5", "### 1. 崩解\n\n片剂先崩解"),
        ("K6", "**噬菌体药物（活菌药思路）**\n\n用噬菌体杀菌"),
    ]
    output = ReviewChapter.model_validate({"overview_md": "抓住极性（见 K3）。", "entries": [
        {"kp": key, "summary_md": md, "sources": ["L1N3"], "emphasis": ["Q1"], "examples": []} for key, md in entries]})
    stored = resolve_review(output, chapter)
    assert stored.overview_md == "抓住极性。"
    assert [entry.summary_md for entry in stored.entries] == [
        "- 正链（重点）与 mRNA 同向\n- 双向性（具体操作）；垂直传播（种子传毒也算）\n"
        "- 雌二醇（E2）、大肠杆菌（K12）、（见第 3 讲）、（L1N3 之外）照常保留",  # 没有这个编号的、不只是编号的保留
        "- 几乎都有包膜",
        "#### 1. 崩解\n\n片剂先崩解",  # 小节标题不是知识点名称：保留，但入库时压到 ####（不与页面卡片标题抢级）
        "**噬菌体药物（活菌药思路）**\n\n用噬菌体杀菌",  # 知识点的前半部分，也是小节标题
    ]
    system = build_system_prompt(Course(id=1, name="病毒学", settings=CourseSettings(subject="病毒学"), asr=None))
    assert "也不要写 K、L、Q、E 编号" in system and "不要用知识点名称作开头的标题" in system


def test_review_progress_survives_rebuild_by_name(course_env):  # noqa: F811
    library, course, ids = _integrated(course_env)
    library.set_reviewed(course.id, "ictv分类", True)  # 网页提交的是归一化后的名称
    assert [e.reviewed for c in review_book(library, course) for e in c.entries if e.key == 2] == [True]
    memory = CourseMemory(library)
    memory.reset(course.id)
    for seq in (1, 2, 3):
        memory.apply(course, ids[seq], memory.log(ids[seq]))
    assert [e.reviewed for c in review_book(library, course) for e in c.entries if e.key == 2] == [True]


def test_review_book_only_current_uses_notes_for_stale_chapter(m1_env, monkeypatch):
    """报告失败回退用 only_current：过时章节不再拿旧讲义，改用当前各讲笔记原文。"""
    from lecture_analyzer.pipeline import review as review_module
    from .test_pipeline_run import _run

    _run(m1_env)
    review = {"overview_md": "", "entries": [
        {"kp": "K1", "summary_md": "旧要点", "sources": ["L3N1"], "emphasis": [], "examples": []}]}
    monkeypatch.setattr(review_module, "create_provider",
                        lambda profile: RoutingProvider({"ReviewChapter": [json.dumps(review, ensure_ascii=False)]},
                                                        profile.model_copy(update={"model": "fake"})))
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        update_review_for(m1_env.cfg, library, course, [1], lambda _: None)
        notes = LectureCache(library).notes(m1_env.lecture_id)
        notes.knowledge_points[0].summary_md = "新笔记原文"
        library.save_notes(m1_env.lecture_id, notes, "fake", "fake-model")
        chapters = {chapter.chapter: chapter for chapter in review_book(library, course)}
        assert chapters["药理学总论"].state == "stale"
        assert "旧要点" in chapters["药理学总论"].entries[0].summary_md
        fresh = {chapter.chapter: chapter for chapter in review_book(library, course, only_current=True)}
        assert "旧要点" not in fresh["药理学总论"].entries[0].summary_md
        assert "新笔记原文" in fresh["药理学总论"].entries[0].summary_md


def test_review_page_and_command(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        LectureRunner(m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id), report=lambda _: None).run()
    client = TestClient(create_app(m1_env.cfg), base_url="http://127.0.0.1")
    page = client.get(f"/courses/{m1_env.course_id}/review")
    assert page.status_code == 200 and "还没有生成复习讲义" in page.text
    assert "阿司匹林的剂量分段" in page.text and "这个期末一定会考" in page.text and "★★★" in page.text
    assert "阿司匹林的剂量分段" in client.get(f"/courses/{m1_env.course_id}/review?focus=1").text

    from lecture_analyzer import cli

    review_json = _chapter("药理学总论导语", [("K1", "**三段剂量**", ["L3N1"], ["Q1"])])
    monkeypatch.setattr("lecture_analyzer.pipeline.review.create_provider",  # 命令行与后台任务共用 review_context
                        lambda profile: RoutingProvider({"ReviewChapter": [review_json]}, profile))
    args = ["--config", str(m1_env.cfg.root / "config.toml")]
    result = CliRunner().invoke(cli.app, ["review", "药理学", *args])
    assert result.exit_code == 0, result.output
    assert "将调用模型生成 1 章" in result.output and "药理学总论：1 个知识点" in result.output
    assert "复习讲义已是最新" in CliRunner().invoke(cli.app, ["review", "药理学", *args]).output
    exported = (m1_env.cfg.data_dir / "books" / "药理学" / "总复习.md").read_text(encoding="utf-8")
    assert "药理学总论导语" in exported and "### 阿司匹林的剂量分段 ★★★" in exported
    page = client.get(f"/courses/{m1_env.course_id}/review").text
    assert "药理学总论导语" in page and "<strong>三段剂量</strong>" in page


def test_fallback_summary_single_vs_multi_lecture_markdown(tmp_path):
    """单讲笔记原文不加讲次前缀；多讲直接按讲次顺序拼接，也不再拼「**第N讲**」（v0.8 起）。"""
    library = Library(tmp_path / "lecture.db")
    course = library.add_course("药理学", CourseSettings(subject="药理学"))
    l1 = library.add_lecture(course, 1, [tmp_path / "1.wav"])
    l2 = library.add_lecture(course, 2, [tmp_path / "2.wav"])
    notes1 = LectureNotes(title="t", outline=["o"], examples=[], homework=[],
                          knowledge_points=[{"name": "阿司匹林", "summary_md": "- 要点：小剂量抗血凝",
                                              "slide_pages": [], "segment_ids": [1], "minutes": 5}],
                          signals=[])
    notes2 = LectureNotes(title="t", outline=["o"], examples=[], homework=[],
                          knowledge_points=[{"name": "阿司匹林", "summary_md": "- 要点：大剂量解热镇痛",
                                              "slide_pages": [], "segment_ids": [1], "minutes": 5}],
                          signals=[])
    library.save_notes(l1.id, notes1, "fake", "fake-model")
    library.save_notes(l2.id, notes2, "fake", "fake-model")
    material = CourseMaterial(library, course)
    single = KnowledgePoint(key=1, name="阿司匹林", chapter="总论", aliases=(),
                            appearances=(KPAppearance(lecture_id=l1.id, seq=1, note_index=1, role="first", minutes=5),))
    assert material.fallback_summary(single) == "- 要点：小剂量抗血凝"
    both = KnowledgePoint(key=1, name="阿司匹林", chapter="总论", aliases=(),
                          appearances=(KPAppearance(lecture_id=l1.id, seq=1, note_index=1, role="first", minutes=5),
                                       KPAppearance(lecture_id=l2.id, seq=2, note_index=1, role="deepen", minutes=5)))
    assert material.fallback_summary(both) == "- 要点：小剂量抗血凝\n\n- 要点：大剂量解热镇痛"


def test_chapter_input_marks_priority_and_protects_high_priority_on_trim(tmp_path):
    """输入行标星级，高星级知识点的讲解 keep 值更大，在紧预算下更晚被裁剪。"""
    library = Library(tmp_path / "lecture.db")
    course = library.add_course("药理学", CourseSettings(subject="药理学"))
    lecture = library.add_lecture(course, 1, [tmp_path / "1.wav"])
    library.save_notes(lecture.id, LectureNotes(title="t", outline=["o"], examples=[], homework=[],
                                                knowledge_points=[
                                                    {"name": "重点", "summary_md": "重点要点", "slide_pages": [],
                                                     "segment_ids": [1], "minutes": 5},
                                                    {"name": "一般", "summary_md": "一般要点", "slide_pages": [],
                                                     "segment_ids": [2], "minutes": 5},
                                                ], signals=[]), "fake", "fake-model")
    material = CourseMaterial(library, course)
    material.signals = {1: [HistorySignal(key=1, lecture_id=lecture.id, seq=1, type="exam_hint", strength=1,
                                          quote="q", segment_ids=[1])]}
    material.hits = {}
    material.tree = [
        KnowledgePoint(key=1, name="重点", chapter="总论", aliases=(),
                       appearances=(KPAppearance(lecture_id=lecture.id, seq=1, note_index=1, role="first", minutes=5),)),
        KnowledgePoint(key=2, name="一般", chapter="总论", aliases=(),
                       appearances=(KPAppearance(lecture_id=lecture.id, seq=1, note_index=2, role="first", minutes=5),)),
    ]
    [chapter] = chapter_inputs(material)
    assert "｜★★★" in chapter.sections[0].items[0].full
    assert "｜★" in chapter.sections[0].items[1].full
    assert chapter.sections[1].items[0].keep == 3
    assert chapter.sections[1].items[1].keep == 1

    # H-13 起裁剪说明与末尾汇总也计入预算，条目要够长才有「只裁掉低优先级一条」的预算区间
    assembled = assemble([Section("各讲讲解", [
        Item("高优先级讲解" * 10, "高优先级短", keep=3),
        Item("低优先级讲解" * 30, "低优先级短", keep=1),
    ], trim_rank=1)], 140, make_profile())
    assert "高优先级讲解" in assembled.text and "低优先级短" in assembled.text
    assert "低优先级讲解" not in assembled.text
    assert assembled.trimmed == {"各讲讲解": 1}


def test_generate_review_splits_large_chapter_over_15_kps(tmp_path):
    """18 个知识点的大章按每批 15 个拆成两次调用，结果合并成 18 条并只落库 1 条 review_chapter。"""
    library = Library(tmp_path / "lecture.db")
    course = library.add_course("药理学", CourseSettings(subject="药理学"))
    lecture = library.add_lecture(course, 1, [tmp_path / "1.wav"])
    library.save_notes(lecture.id, LectureNotes(
        title="t", outline=["o"], examples=[], homework=[],
        knowledge_points=[{"name": f"知识点{i}", "summary_md": f"要点{i}", "slide_pages": [],
                           "segment_ids": [i], "minutes": 5} for i in range(1, 19)],
        signals=[]), "fake", "fake-model")
    material = CourseMaterial(library, course)
    material.hits = {}
    material.tree = [KnowledgePoint(key=i, name=f"知识点{i}", chapter="总论", aliases=(),
                                    appearances=(KPAppearance(lecture_id=lecture.id, seq=1, note_index=i,
                                                              role="first", minutes=5),))
                     for i in range(1, 19)]
    [chapter] = chapter_inputs(material)
    assert len(chapter.points) == 18
    assert [len(batch.points) for batch in chapter.batches] == [9, 9]

    responses = [
        _chapter("第1批导语", [(f"K{i}", f"要点{i}", [], []) for i in range(1, 10)]),
        _chapter("", [(f"K{i}", f"要点{i}", [], []) for i in range(10, 19)]),
    ]
    provider = RoutingProvider({"ReviewChapter": responses}, make_profile())
    planned = [PlannedChapter(input=chapter,
                              fingerprint=chapter.fingerprint(course_system_prompt(library, course)),
                              needed=True)]
    notes = generate_review(ReviewContext(library, provider), course, planned)
    assert len(provider.calls) == 2
    next_ask = provider.calls[1]["parts"][1].text
    assert "请继续为「总论」" in next_ask
    assert "严格遵循系统提示" in next_ask and "overview_md 留空字符串即可" in next_ask
    stored = CourseMemory(library).reviews(course.id)["总论"]
    parsed = StoredChapter.model_validate_json(stored.result_json)
    assert parsed.overview_md == "第1批导语"
    assert [entry.key for entry in parsed.entries] == list(range(1, 19))
    assert all(entry.generated for entry in parsed.entries)
    assert notes == ["总论：18 个知识点"]


def test_review_estimate_describe_and_points_calculation(course_env, m1_env):  # noqa: F811
    """ReviewEstimate 覆盖有单价、无单价、归类后批次数待定三种文案；按章节估算直接复用 planned。"""
    priced = ReviewEstimate(calls=18, input_chars=106_000, cost_usd=1.65)
    assert priced.describe() == "预计调用 18 次、输入约 10.6 万字（约 $1.65，仅供参考）"
    assert priced.brief() == "约 18 次调用 · 约 $1.65"

    with_cls = ReviewEstimate(calls=4, input_chars=32_000, cost_usd=0.63, classify_calls=1)
    assert with_cls.describe() == "预计调用 4 次（含 1 次自动归类）、输入约 3.2 万字（约 $0.63，仅供参考）"

    unpriced = ReviewEstimate(calls=3, input_chars=6_500, cost_usd=None)
    assert unpriced.describe() == "预计调用 3 次、输入约 6.5 千字（仅供参考）"
    assert "$" not in unpriced.describe() and unpriced.brief() == "约 3 次调用"

    uncertain_priced = ReviewEstimate(calls=1, input_chars=6_000, cost_usd=0.08, classify_calls=1,
                                      uncertain_after_classify=True)
    assert uncertain_priced.describe() == "预计先调用 1 次自动归类（输入约 6 千字，约 $0.08），归类后再按题型分批生成（仅供参考）"
    assert uncertain_priced.classify_brief() == "1 次调用，约 $0.08"

    uncertain_unpriced = ReviewEstimate(calls=1, input_chars=850, cost_usd=None, classify_calls=1,
                                        uncertain_after_classify=True)
    assert uncertain_unpriced.describe() == "预计先调用 1 次自动归类（输入约 850 字），归类后再按题型分批生成（仅供参考）"
    assert uncertain_unpriced.classify_brief() == "1 次调用"

    library, course, _ = _integrated(course_env)
    planned = plan_review(library, course)
    system = course_system_prompt(library, course)

    # 默认测试配置无单价：只算调用次数与字数，cost_usd 为 None
    step_name = m1_env.cfg.steps["review"]
    base_profile = m1_env.cfg.models[step_name]
    unpriced_cfg = m1_env.cfg.model_copy(update={
        "models": {**m1_env.cfg.models, step_name: base_profile.model_copy(update={"price_in": 0.0, "price_out": 0.0})}
    })
    est_no_price = estimate_points_review(unpriced_cfg, planned, system)
    assert est_no_price.calls == 3 and est_no_price.input_chars > 0 and est_no_price.cost_usd is None

    # 配置单价后：全量 3 章 3 次调用，单章仅 1 次调用；已就绪章默认跳过，include_ready=True 时计入
    priced_cfg = m1_env.cfg.model_copy(update={
        "models": {**m1_env.cfg.models,
                   step_name: base_profile.model_copy(update={"price_in": 4.0, "price_out": 20.0, "tokens_per_char": 1.2})}
    })
    full_est = estimate_points_review(priced_cfg, planned, system)
    one_est = estimate_points_review(priced_cfg, planned, system, only_chapter="分类")
    assert full_est.calls == 3 and full_est.cost_usd is not None and full_est.cost_usd > 0
    assert one_est.calls == 1 and 0 < one_est.input_chars < full_est.input_chars

    CourseMemory(library).save_review(course.id, "命名", planned[0].fingerprint,
                                      StoredChapter(overview_md="", entries=[]).model_dump_json(), make_profile())
    refreshed = plan_review(library, course)
    assert estimate_points_review(priced_cfg, refreshed, system).calls == 2
    assert estimate_points_review(priced_cfg, refreshed, system, include_ready=True).calls == 3


def test_multi_batch_failure_and_stop_log_prior_usage_without_partial_save(tmp_path):
    """[高-2] 多批章节第 2 批失败或批间被停止时：第 1 批已完成用量记进账单，且不落半份讲义。"""
    import pytest
    from lecture_analyzer.llm import LLMError, LLMResult, Usage
    from lecture_analyzer.parallel import ParallelStopped
    from lecture_analyzer.schemas import ReviewChapter

    library = Library(tmp_path / "lecture.db")
    course = library.add_course("药理学", CourseSettings(subject="药理学"))
    lecture = library.add_lecture(course, 1, [tmp_path / "1.wav"])
    library.save_notes(lecture.id, LectureNotes(
        title="t", outline=["o"], examples=[], homework=[],
        knowledge_points=[{"name": f"知识点{i}", "summary_md": f"要点{i}", "slide_pages": [],
                           "segment_ids": [i], "minutes": 5} for i in range(1, 19)],
        signals=[]), "fake", "fake-model")
    material = CourseMaterial(library, course)
    material.hits = {}
    material.tree = [KnowledgePoint(key=i, name=f"知识点{i}", chapter="总论", aliases=(),
                                    appearances=(KPAppearance(lecture_id=lecture.id, seq=1, note_index=i,
                                                              role="first", minutes=5),))
                     for i in range(1, 19)]
    [chapter] = chapter_inputs(material)
    planned = [PlannedChapter(input=chapter, fingerprint="fp", needed=True)]
    profile = make_profile()

    # 1) 第 1 批成功、第 2 批抛 LLMError：两批用量均记入 call_log，review_chapter 不写半份
    class _FailSecondBatch:
        def __init__(self) -> None:
            self.profile = profile
            self.calls = 0

        def generate_structured(self, parts, schema, *, system="", effort=None):
            self.calls += 1
            if self.calls == 1:
                payload = _chapter("", [(f"K{i}", f"要点{i}", [], []) for i in range(1, 10)])
                return LLMResult(output=ReviewChapter.model_validate_json(payload),
                                 usage=Usage(input_tokens=1000, output_tokens=400), model="fake-model")
            raise LLMError("第 2 批超时", usage=Usage(input_tokens=500, output_tokens=0))

    fail_provider = _FailSecondBatch()
    with pytest.raises(LLMError, match="第 2 批超时"):
        generate_review(ReviewContext(library, fail_provider), course, planned)
    assert fail_provider.calls == 2
    assert CourseMemory(library).reviews(course.id) == {}
    summary = library.cost_summary(course)
    assert len(summary) == 1 and summary[0]["calls"] == 2
    assert summary[0]["input_tokens"] == 1500 and summary[0]["output_tokens"] == 400

    # 2) 第 1 批成功后批间 stop() 为真：不再发第 2 批，抛 ParallelStopped，且第 1 批用量已补记
    lib2 = Library(tmp_path / "stop.db")
    course2 = lib2.add_course("药理学", CourseSettings(subject="药理学"))
    lec2 = lib2.add_lecture(course2, 1, [tmp_path / "1.wav"])
    lib2.save_notes(lec2.id, library.notes(lecture.id), "fake", "fake-model")
    stop_flag = {"stopped": False}

    class _StopAfterFirst:
        def __init__(self) -> None:
            self.profile = profile
            self.calls = 0

        def generate_structured(self, parts, schema, *, system="", effort=None):
            self.calls += 1
            stop_flag["stopped"] = True
            payload = _chapter("", [(f"K{i}", f"要点{i}", [], []) for i in range(1, 10)])
            return LLMResult(output=ReviewChapter.model_validate_json(payload),
                             usage=Usage(input_tokens=800, output_tokens=300), model="fake-model")

    stop_provider = _StopAfterFirst()
    with pytest.raises(ParallelStopped):
        generate_review(ReviewContext(lib2, stop_provider, stop=lambda: stop_flag["stopped"]), course2, planned)
    assert stop_provider.calls == 1
    assert CourseMemory(lib2).reviews(course2.id) == {}
    summary2 = lib2.cost_summary(course2)
    assert len(summary2) == 1 and summary2[0]["calls"] == 1
    assert summary2[0]["input_tokens"] == 800 and summary2[0]["output_tokens"] == 300


def test_chapter_inputs_skip_batches_and_review_book_with_plan(tmp_path, m1_env):
    """include_batches=False 跳过大章预切批且指纹不变；review_book_with_plan 规划与预估和 plan_review 一致。"""
    from lecture_analyzer.knowledge import ResolvedIntegration, ResolvedKP

    library = Library(tmp_path / "lecture.db")
    course = library.add_course("药理学", CourseSettings(subject="药理学"))
    lecture = library.add_lecture(course, 1, [tmp_path / "1.wav"])
    library.save_notes(lecture.id, LectureNotes(
        title="t", outline=["o"], examples=[], homework=[], signals=[],
        knowledge_points=[{"name": f"知识点{i}", "summary_md": f"要点{i}", "slide_pages": [],
                           "segment_ids": [i], "minutes": 5} for i in range(1, 19)],
    ), "fake", "fake-model")
    CourseMemory(library).apply(course, lecture.id, ResolvedIntegration(
        kps=[ResolvedKP(note_index=i, key=i, is_new=True, name=f"知识点{i}", chapter="总论",
                        aliases=[], role="first", minutes=5) for i in range(1, 19)],
        signal_keys=[], references=[],
    ))

    material = CourseMaterial(library, course)
    system = course_system_prompt(library, course)
    [with_batches] = chapter_inputs(material, include_batches=True)
    [without_batches] = chapter_inputs(material, include_batches=False)
    assert len(with_batches.batches) == 2 and without_batches.batches == []
    assert without_batches.fingerprint(system) == with_batches.fingerprint(system)

    chapters, planned, built_system = review_book_with_plan(library, course)
    full_planned = plan_review(library, course)
    assert chapters == review_book(library, course)
    assert built_system == system
    assert len(planned) == 1 and planned[0].input.batches == []
    assert planned[0].fingerprint == full_planned[0].fingerprint and planned[0].needed == full_planned[0].needed

    step_name = m1_env.cfg.steps["review"]
    priced_cfg = m1_env.cfg.model_copy(update={
        "models": {**m1_env.cfg.models,
                   step_name: m1_env.cfg.models[step_name].model_copy(
                       update={"price_in": 4.0, "price_out": 20.0, "tokens_per_char": 1.2})}
    })
    est_fast = estimate_points_review(priced_cfg, planned, built_system)
    est_full = estimate_points_review(priced_cfg, full_planned, system)
    assert est_fast == est_full and est_fast.calls == 2


def test_balanced_chunks_and_calibrated_output_ratios(course_env, m1_env):  # noqa: F811
    """均衡切批保持最少批数与原始顺序且消除极小尾批；输出比例常量与预估计算一致。"""
    import math
    from lecture_analyzer.llm import Usage
    from lecture_analyzer.pipeline.review import round_estimate_cost

    assert balanced_chunks([], 20) == []
    assert [len(c) for c in balanced_chunks(range(20), 20)] == [20]
    chunks_23 = balanced_chunks(range(23), 20)
    assert [len(c) for c in chunks_23] == [12, 11]
    assert [item for chunk in chunks_23 for item in chunk] == list(range(23))
    assert [len(c) for c in balanced_chunks(range(46), 20)] == [16, 15, 15]
    assert [len(c) for c in balanced_chunks(range(18), 15)] == [9, 9]

    assert REVIEW_OUTPUT_RATIO == 0.45
    assert CLASSIFY_OUTPUT_RATIO == 0.18

    library, course, _ = _integrated(course_env)
    planned = plan_review(library, course)
    system = course_system_prompt(library, course)
    step_name = m1_env.cfg.steps["review"]
    profile = m1_env.cfg.models[step_name].model_copy(
        update={"price_in": 4.0, "price_out": 20.0, "tokens_per_char": 1.2}
    )
    priced_cfg = m1_env.cfg.model_copy(update={"models": {**m1_env.cfg.models, step_name: profile}})
    est = estimate_points_review(priced_cfg, planned, system)
    in_tokens = math.ceil(est.input_chars * profile.tokens_per_char)
    out_tokens = math.ceil(in_tokens * REVIEW_OUTPUT_RATIO)
    assert est.cost_usd == round_estimate_cost(profile.estimate_cost(Usage(in_tokens, out_tokens)), est.calls)


def test_generate_review_switches_to_backup_profile_on_refusal(course_env):  # noqa: F811
    """主档案在总复习里被拒答（中转站透传的 claude refusal (bio)）时，由备用档案接手写完整章并落库。

    走的是完整的生成链路（generate_review）：断言讲义落库用的是实际作答的备用档案，llm_call 也记在它名下。
    """
    from dataclasses import replace

    from lecture_analyzer.llm import FallbackProvider, RefusalError, Usage

    library, course, _ids = _integrated(course_env)
    planned = [replace(item, needed=item.input.chapter == "命名") for item in plan_review(library, course)]
    assert [item.input.chapter for item in planned if item.needed] == ["命名"]

    refusal = RefusalError("模型档案「claude」的模型以安全原因拒答（category=bio）", Usage(100, 0), "bio")
    primary = RoutingProvider({"ReviewChapter": [refusal]}, make_profile(name="claude", model="claude-x"))
    backup = RoutingProvider({"ReviewChapter": [_chapter("命名一章", [("K1", "按宿主命名", ["L1N1"], [])])]},
                             make_profile(name="gpt", model="gpt-x"))
    notes = generate_review(ReviewContext(library, FallbackProvider(primary, backup)), course, planned)
    assert notes == ["命名：1 个知识点"]  # 整章生成成功，没有把拒答抛出去

    # 换备用档案重跑的是同一次请求：输入与系统提示词都一样
    assert len(primary.calls) == 1 and len(backup.calls) == 1
    assert backup.calls[0]["parts"] == primary.calls[0]["parts"]
    assert backup.calls[0]["system"] == primary.calls[0]["system"]

    chapters = {chapter.chapter: chapter for chapter in review_book(library, course)}
    assert chapters["命名"].state == "ready" and chapters["命名"].entries[0].summary_md == "按宿主命名"

    # 落库记录的是实际作答的备用档案
    row = library.conn.execute("SELECT model_profile, model FROM review_chapter WHERE course_id = ? AND chapter = ?",
                               (course.id, "命名")).fetchone()
    assert (row["model_profile"], row["model"]) == ("gpt", "gpt-x")

    # 账单按 used_profile 记在备用档案上，被拒答那次已消耗的 100 输入也计入
    [review_cost] = [row for row in library.cost_summary(course) if row["step"] == "review"]
    assert (review_cost["model"], review_cost["calls"], review_cost["input_tokens"], review_cost["output_tokens"]) == (
        "gpt-x", 1, 110, 5)


def test_instructions_wording_new_in_prompt_and_old_in_material_fingerprint():
    """H-13：给模型的包装语不再说「上面」；材料指纹沿用旧包装语，避免已有复习被标成待更新。"""
    from types import SimpleNamespace

    from lecture_analyzer.pipeline.extract import instructions_block, instructions_fingerprint_block
    from lecture_analyzer.pipeline.review import course_material_text

    old = (
        "\n用户对本课程的补充要求如下（请遵守；与上面的格式要求冲突时以格式要求为准，"
        "例如 quote 仍须逐字照抄）：\n补充要求\n"
    )
    new = instructions_block("补充要求")
    assert "上面" not in new
    assert "与本提示词中的格式要求冲突时，以格式要求为准，例如 quote 仍须逐字照抄" in new
    assert instructions_fingerprint_block("补充要求") == old
    assert instructions_block("   ") == "" and instructions_fingerprint_block("   ") == ""

    course = SimpleNamespace(settings=CourseSettings(subject="药理学"), instructions="补充要求")
    material = course_material_text(course)
    assert old.strip() in material and new.strip() not in material
    prompt = build_system_prompt(course)
    assert new.strip() in prompt and old.strip() not in prompt


def _mode1_stale_course(tmp_path):
    """建一门课并保存一份 stale 的旧章节（指纹不匹配），供阶段 A 的错挂修复测试复用。"""
    from lecture_analyzer.knowledge import ResolvedIntegration, ResolvedKP
    from lecture_analyzer.pipeline.review import StoredEntry

    library = Library(tmp_path / "lecture.db")
    course = library.add_course("药理学", CourseSettings(subject="药理学"))
    memory = CourseMemory(library)
    lecture = library.add_lecture(course, 1, [tmp_path / "1.wav"])
    library.save_notes(lecture.id, LectureNotes(
        title="t", outline=["o"], examples=[], homework=[], signals=[],
        knowledge_points=[{"name": "概念与核心结构", "summary_md": "新笔记正文", "slide_pages": [],
                           "segment_ids": [1], "minutes": 5, "question_types": []}],
    ), "fake", "fake-model")
    memory.apply(course, lecture.id, ResolvedIntegration(
        kps=[ResolvedKP(note_index=1, key=1, is_new=True, name="概念与核心结构", chapter="总论", aliases=[],
                        role="first", minutes=5)],
        signal_keys=[], references=[],
    ))
    return library, course, StoredEntry


def test_stale_mode1_entry_falls_back_when_kp_name_mismatches_or_missing(tmp_path):
    """阶段 A：stale 章节里旧条目 kp_name 不匹配或无 kp_name 时回退笔记原文，只有同名才复用。"""
    library, course, StoredEntry = _mode1_stale_course(tmp_path)
    memory = CourseMemory(library)

    def view_for(kp_name: str):
        stored = StoredChapter(overview_md="", entries=[
            StoredEntry(key=1, kp_name=kp_name, summary_md="头霉素旧正文", sources=[], signals=[], examples=[],
                        generated=True),
        ])
        memory.save_review(course.id, "总论", "stale-fp", stored.model_dump_json(), make_profile())
        [chapter] = review_book(library, course)
        return chapter

    assert view_for("头霉素").state == "stale"
    assert view_for("头霉素").entries[0].summary_md == "新笔记正文"  # 不匹配：回退
    assert not view_for("头霉素").entries[0].generated

    assert view_for("").entries[0].summary_md == "新笔记正文"  # 无 kp_name：回退
    assert not view_for("").entries[0].generated

    matched = view_for("概念与核心结构")
    assert matched.entries[0].summary_md == "头霉素旧正文"  # 同名：复用（章节仍 stale）
    assert matched.entries[0].generated and matched.state == "stale"


def test_ready_mode1_entry_reuses_old_body_without_kp_name(tmp_path):
    """阶段 A：ready 章节照旧按 key 复用，不依赖 kp_name。"""
    library, course, StoredEntry = _mode1_stale_course(tmp_path)
    memory = CourseMemory(library)
    [planned] = plan_review(library, course)
    stored = StoredChapter(overview_md="", entries=[
        StoredEntry(key=1, kp_name="", summary_md="旧正文", sources=[], signals=[], examples=[], generated=True),
    ])
    memory.save_review(course.id, planned.input.chapter, planned.fingerprint, stored.model_dump_json(), make_profile())
    [chapter] = review_book(library, course)
    assert chapter.state in ("ready", "upgradable")
    assert chapter.entries[0].summary_md == "旧正文" and chapter.entries[0].generated


def test_review_stale_notice_export(tmp_path):
    """阶段 A/M11：总复习.md 开头只在存在 stale 章节时写说明，missing 不写。"""
    library, course, StoredEntry = _mode1_stale_course(tmp_path)
    memory = CourseMemory(library)
    memory.save_review(course.id, "总论", "stale-fp", StoredChapter(
        overview_md="", entries=[StoredEntry(key=1, kp_name="头霉素", summary_md="旧正文", sources=[], signals=[],
                                             examples=[], generated=True)],
    ).model_dump_json(), make_profile())
    markdown = render_review_markdown(course, review_book(library, course))
    assert markdown.startswith("# 药理学 · 总复习")
    assert "1 章待更新" in markdown and "以下部分内容为当前笔记预览" in markdown

    # 没有生成讲义（全 missing）：不写说明
    library2 = Library(tmp_path / "lecture2.db")
    course2 = library2.add_course("药理学", CourseSettings(subject="药理学"))
    library2.add_lecture(course2, 1, [tmp_path / "1.wav"])
    missing = render_review_markdown(course2, review_book(library2, course2))
    assert "> 注意" not in missing




