"""v0.7 总复习后端测试：材料指纹与四态状态、按题型瘦身、纯净导出（依据只在页面上可选展示）。"""

from __future__ import annotations

import json

from lecture_analyzer.asr.base import Segment
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.exam_plans import ExamPlan, ExamPlanStore, PlanQuestionType, PlanRule, legacy_review_plan_block
from lecture_analyzer.knowledge import (
    CourseMemory, HistorySignal, LectureCache, ResolvedIntegration, ResolvedKP, StoredTypeMap,
)
from lecture_analyzer.library import Library
from lecture_analyzer.pipeline import review as review_module
from lecture_analyzer.pipeline import review_types
from lecture_analyzer.pipeline.review import (
    CURRENT_REVIEW_FORMAT_VERSION,

    CourseMaterial,
    EntryView,
    PlannedChapter,
    ReviewContext,
    StoredChapter,
    StoredEntry,
    chapter_inputs,
    chapter_state,
    entry_detail_lines,
    generate_review,
    legacy_system_prompt,
    plan_review,
    render_review_markdown,
    review_book,
    update_review_for,
)
from lecture_analyzer.pipeline.review_types import (
    MAX_TYPE_ASSIGNMENTS,
    MAX_TYPE_PRIMARY,
    StoredTypeAssignments,

    StoredTypeGroup,
    TargetType,
    TypeEntryView,
    TypeGroupView,
    TypeReviewBook,
    build_assignment_plan,
    cached_assignments,
    plan_type_review,
    render_type_review_markdown,
)
from lecture_analyzer.pipeline.type_judgement import _small_types
from lecture_analyzer.pipeline.validate import validate_signals
from lecture_analyzer.render import display_aliases
from lecture_analyzer.schemas import KPTypeClassification, LectureNotes, ReviewChapter
from lecture_analyzer.textnorm import demote_headings

from .conftest import RoutingProvider, judge_by_notes, make_profile

DB = "lecture.db"


def _one_kp_course(tmp_path):
    """一讲一课：K1 带一条已校验的「提示考试」原话和一道例题；用来验证指纹、导出与依据。"""
    library = Library(tmp_path / DB)
    course = library.add_course("药理学", CourseSettings(subject="药理学"))
    lecture = library.add_lecture(course, 1, [tmp_path / "1.wav"])
    segments = [Segment(0, 2000, "这个期末一定会考")]
    library.replace_segments(lecture.id, segments)
    notes = LectureNotes(
        title="第一讲", outline=["剂量分段"], homework=[],
        examples=[{"title": "剂量计算例题", "problem_md": "已知半衰期 4 小时，求给药间隔。",
                   "solution_md": "按公式计算得 4 小时。", "segment_ids": [1], "slide_pages": []}],
        knowledge_points=[{"name": "阿司匹林的剂量分段", "summary_md": "小于 75 mg：抗血凝",
                           "slide_pages": [], "segment_ids": [1], "minutes": 5}],
        signals=[{"type": "exam_hint", "knowledge_point": "阿司匹林的剂量分段", "strength": 3,
                  "quote": "这个期末一定会考", "segment_ids": [1], "slide_pages": []}],
    )
    library.save_notes(lecture.id, notes, "fake", "fake-model")
    library.replace_signals(lecture.id, validate_signals(notes.signals, segments))
    library.set_step(lecture.id, "extract", "done")
    library.set_step(lecture.id, "validate", "done")
    CourseMemory(library).apply(course, lecture.id, ResolvedIntegration(
        kps=[ResolvedKP(note_index=1, key=1, is_new=True, name="阿司匹林的剂量分段", chapter="总论",
                        aliases=["阿司匹林", "Aspirin"], role="first", minutes=5)],
        signal_keys=[1], references=[]))
    return library, course, lecture


def _legacy_record_json(summary: str, lecture_id: int) -> str:
    """v0.6.0 写下的章节记录：没有 format_version 字段。"""
    return json.dumps({"overview_md": "", "entries": [
        {"key": 1, "summary_md": summary, "sources": [[lecture_id, 1]], "signals": [],
         "examples": [], "generated": True}]}, ensure_ascii=False)


# ---------- 指纹与四态 ----------


def test_v06_legacy_record_is_upgradable_and_never_rewritten(m1_env, monkeypatch):
    """v0.6.0 的旧记录（旧提示词指纹、无 format_version）→ upgradable：报告不重写、只用旧讲义；改笔记才变 stale。"""
    from .test_pipeline_run import _run

    _run(m1_env)
    seen: list[RoutingProvider] = []

    def fake_provider(profile):
        provider = RoutingProvider({}, profile.model_copy(update={"model": "fake"}))
        seen.append(provider)
        return provider

    monkeypatch.setattr(review_module, "create_provider", fake_provider)
    with Library(m1_env.cfg.data_dir / DB) as library:
        course = library.course_by_id(m1_env.course_id)
        [chapter] = chapter_inputs(CourseMaterial(library, course))
        legacy_fp = chapter.fingerprint(legacy_system_prompt(library, course))
        material_fp = chapter.material_fingerprint(course)
        assert legacy_fp != material_fp
        memory = CourseMemory(library)
        memory.save_review(course.id, chapter.chapter, legacy_fp,
                           _legacy_record_json("旧格式要点", m1_env.lecture_id), make_profile())

        assert chapter_state(memory.reviews(course.id)[chapter.chapter], material_fp, legacy_fp) == "upgradable"
        chapters = {item.chapter: item for item in review_book(library, course)}
        assert chapters[chapter.chapter].state == "upgradable"
        assert chapters[chapter.chapter].entries[0].summary_md == "旧格式要点"
        # 材料没变：旧格式不算「需要重新生成」，考前报告不会顺手重写（不会有隐性费用）
        assert not any(item.needed for item in plan_review(library, course))

        # 考前报告式调用：零模型调用，且拿到的是旧讲义而不是各讲笔记原文
        entries = update_review_for(m1_env.cfg, library, course, [1], lambda _: None)
        assert seen == [] and entries[1].summary_md == "旧格式要点"

        # 改一讲笔记：材料真的变了 → stale，只读当前材料时回退各讲笔记原文
        notes = LectureCache(library).notes(m1_env.lecture_id)
        notes.knowledge_points[0].summary_md = "新笔记原文"
        library.save_notes(m1_env.lecture_id, notes, "fake", "fake-model")
        assert [item.input.chapter for item in plan_review(library, course) if item.needed] == [chapter.chapter]
        fresh = {item.chapter: item for item in review_book(library, course, only_current=True)}
        assert fresh[chapter.chapter].state == "stale"
        assert "旧格式要点" not in fresh[chapter.chapter].entries[0].summary_md
        assert "新笔记原文" in fresh[chapter.chapter].entries[0].summary_md


def _confirmed_plan(library, course):
    """给课程确认一份含「简答题」的考试方案（总分 100%）。"""
    store = ExamPlanStore(library)
    store.save_draft(course, ExamPlan(
        exam_form="闭卷笔试",
        question_types=[PlanQuestionType(name="简答题", count=4, points_each=10)],
        answer_rules=[PlanRule(question_type="简答题", text="先写结论，再按得分点分条写机制。")],
    ), "fake")
    course, _ = store.confirm(library.course_by_id(course.id))
    return course, store.active(course)


def test_v07_records_with_plan_are_upgradable_after_fingerprint_decoupling(tmp_path, monkeypatch, example_config):
    """有已确认方案、材料没变的 v0.7.0 记录：按章与按题型都只算「可用新版格式重写」，报告不会静默重跑。

    材料指纹改成「只含方案内容」后，旧记录存的是带旧用法句的指纹与旧提示词指纹；
    两者都要命中成 upgradable——判成 stale 的话，下次生成考前报告会把整门课重写一遍、消耗额度。
    """
    from lecture_analyzer.config import load_config

    library, course, _material = _priority2_course(tmp_path, 3)
    with library:
        course, plan = _confirmed_plan(library, course)
        assert plan is not None
        legacy_plan = legacy_review_plan_block(plan)
        memory = CourseMemory(library)

        # 按章：v0.7.0 用旧 plan_block 算出的材料指纹（format_version 记为 2）
        [chapter] = chapter_inputs(CourseMaterial(library, course), plan)
        legacy_chapter_fp = chapter.material_fingerprint(course, legacy_plan)
        memory.save_review(course.id, chapter.chapter, legacy_chapter_fp, StoredChapter(
            overview_md="旧导语",
            entries=[StoredEntry(key=key, summary_md=f"旧要点{key}", sources=[], signals=[], examples=[],
                                 generated=True) for key in (1, 2, 3)],
            format_version=2,
        ).model_dump_json(), make_profile())

        # 按题型：同样的旧指纹写进 review_by_type
        group = next(item for item in plan_type_review(library, course) if item.input.target.name == "简答题")
        legacy_type_fp = group.input.material_fingerprint(course, legacy_plan)
        assert legacy_type_fp != group.fingerprint  # 旧指纹与新指纹确实不同，才需要兜底
        memory.save_type_review(course.id, "简答题", "short", legacy_type_fp, StoredTypeGroup(
            strategy_md="", entries=[], format_version=2).model_dump_json(), make_profile())

        # 1) 状态：两处都是 upgradable，不是 stale
        chapters = {item.chapter: item for item in review_book(library, course)}
        assert chapters[chapter.chapter].state == "upgradable"
        assert chapters[chapter.chapter].entries[0].summary_md == "旧要点1"
        book, *_ = review_types.type_review_book_with_plan(library, course)
        assert {item.question_type: item.state for item in book.groups}["简答题"] == "upgradable"

        # 2) 规划：都不需要重新生成（按章与按题型）
        assert not any(item.needed for item in plan_review(library, course))
        assert not any(item.needed for item in plan_type_review(library, course))

        # 3) 考前报告式的 update_review_for 零模型调用，拿到的仍是旧讲义
        def no_provider(*_args, **_kwargs):  # 一旦真的重写就会走到这里
            raise AssertionError("材料没变时不应调用模型重写总复习")

        monkeypatch.setattr(review_module, "create_provider", no_provider)
        entries = update_review_for(load_config(example_config), library, course, [1], lambda _: None)
        assert entries[1].summary_md == "旧要点1"


def test_new_record_is_ready_and_survives_prompt_change(tmp_path, monkeypatch):
    """新生成记录（材料指纹 + format_version=2）为 ready；只改内置提示词模板仍是 ready，不会重写。"""
    library, course, _ = _one_kp_course(tmp_path)
    with library:
        [chapter] = chapter_inputs(CourseMaterial(library, course))
        material_fp = chapter.material_fingerprint(course)
        memory = CourseMemory(library)
        memory.save_review(course.id, chapter.chapter, material_fp, StoredChapter(
            overview_md="导语",
            entries=[StoredEntry(key=1, summary_md="要点", sources=[], signals=[], examples=[], generated=True)],
            format_version=CURRENT_REVIEW_FORMAT_VERSION,
        ).model_dump_json(), make_profile())

        record = memory.reviews(course.id)[chapter.chapter]
        assert chapter_state(record, material_fp) == "ready"
        assert not plan_review(library, course)[0].needed

        # 提示词升级：材料没变，指纹不变，章节保持 ready，也不会被重写
        monkeypatch.setattr(review_module, "load_prompt", lambda name, **values: "改过的总复习提示词")
        assert plan_review(library, course)[0].needed is False
        assert {item.chapter: item.state for item in review_book(library, course)}[chapter.chapter] == "ready"

        # 旧格式（缺 format_version）但材料指纹一致：只算「可用新格式重写」，不算待更新
        memory.save_review(course.id, chapter.chapter, material_fp,
                           _legacy_record_json("旧格式要点", 1), make_profile())
        assert chapter_state(memory.reviews(course.id)[chapter.chapter], material_fp) == "upgradable"

        # 材料真的变了：指纹随之改变（笔记原文进了章节材料）
        notes = LectureCache(library).notes(1)
        notes.knowledge_points[0].summary_md = "新的笔记原文"
        library.save_notes(1, notes, "fake", "fake-model")
        [changed] = chapter_inputs(CourseMaterial(library, course))
        assert changed.material_fingerprint(course) != material_fp


def test_display_aliases_drops_name_and_duplicates():
    """别名先走 zh_aliases，再剔除与名称重复（含只是名称一部分）的项，按归一化去重并保持原顺序。"""
    assert display_aliases(("阿司匹林", "Aspirin", "乙酰水杨酸", "乙酰水杨酸", " "), "阿司匹林的剂量分段") == [
        "乙酰水杨酸"]
    # 名称本身（含空白、标点差异）不再当别名重复显示
    assert display_aliases(("阿司匹林", "阿司匹林。"), "阿司匹林") == []
    assert display_aliases(("布洛芬",), "阿司匹林") == ["布洛芬"]
    assert display_aliases(()) == []


def test_demote_headings_caps_levels_and_keeps_code(tmp_path):
    """正文标题压到至少 ####；围栏与行内代码里的 # 不动，行尾换行与缩进保持原样。"""
    text = "# 一级\n## 二级\n### 三级\n#### 四级\n##### 五级\n正文里的 # 不是标题\n```python\n# 代码注释\n## 注释\n```\n- 列表\n  ## 缩进标题\n"
    demoted = demote_headings(text, 4)
    assert demoted.startswith("#### 一级\n#### 二级\n#### 三级\n#### 四级\n##### 五级\n")
    assert "正文里的 # 不是标题" in demoted
    assert "# 代码注释\n## 注释" in demoted
    assert "  #### 缩进标题\n" in demoted
    assert demote_headings("没有标题", 4) == "没有标题"
    assert demote_headings("", 4) == ""


# ---------- 按题型瘦身 ----------


def _priority2_course(tmp_path, count: int):
    """一讲一课 count 个「强调·强度2」知识点（都标了「简答题」），用于验证主力截断与分批一致。"""
    library = Library(tmp_path / DB)
    course = library.add_course("药理学", CourseSettings(subject="药理学"))
    lecture = library.add_lecture(course, 1, [tmp_path / "1.wav"])
    library.save_notes(lecture.id, LectureNotes(
        title="t", outline=["o"], examples=[], homework=[], signals=[],
        knowledge_points=[{"name": f"知识点{i}", "summary_md": f"要点{i}", "slide_pages": [], "segment_ids": [i],
                           "minutes": 5, "question_types": ["简答题"]} for i in range(1, count + 1)],
    ), "fake", "fake-model")
    CourseMemory(library).apply(course, lecture.id, ResolvedIntegration(
        kps=[ResolvedKP(note_index=i, key=i, is_new=True, name=f"知识点{i}", chapter="总论", aliases=[],
                        role="first", minutes=5) for i in range(1, count + 1)],
        signal_keys=[], references=[]))
    material = CourseMaterial(library, course)
    material.signals = {i: [HistorySignal(key=i, lecture_id=lecture.id, seq=1, type="emphasis", strength=2,
                                          quote="强调", segment_ids=[i])] for i in range(1, count + 1)}
    material.hits = {}
    return library, course, material


def test_max_type_primary_truncates_and_estimate_matches_batches(tmp_path, example_config):
    """超过 MAX_TYPE_PRIMARY 的 ★★ 进 extra；主力只留前 30，预估算出的次数与实际分批一致。"""
    from lecture_analyzer.config import load_config

    library, course, material = _priority2_course(tmp_path, MAX_TYPE_PRIMARY + 10)
    with library:
        assign_plan = build_assignment_plan(library, course, material)
        planned = plan_type_review(library, course, material=material)
        group = next(item for item in planned if item.input.target.name == "简答题")
        assert len(group.input.primary) == MAX_TYPE_PRIMARY
        assert [kp.key for kp in group.input.primary] == list(range(1, MAX_TYPE_PRIMARY + 1))
        assert [kp.key for kp in group.input.extra] == list(range(MAX_TYPE_PRIMARY + 1, MAX_TYPE_PRIMARY + 11))
        assert [len(batch.primary) for batch in group.input.batches] == [15, 15]

        cfg = load_config(example_config)
        estimate = review_types.estimate_type_review(cfg, course, planned, assign_plan, material)
        # 还没有综合判断过：先判断 1 次；30 个主力按 20 一批均衡切成 2 批
        assert estimate.calls == 3 and estimate.classify_calls == 1

        # 综合判断过以后：考 40 道也最多备 30 个，其余进 extra，不再计归类那一次
        store = ExamPlanStore(library)
        store.save_draft(course, ExamPlan(exam_form="闭卷", question_types=[
            PlanQuestionType(name="简答题", key="short", count=40)]).computed(), "m")
        course = store.confirm(library.course_by_id(course.id))[0]
        judge_by_notes(library, course)
        material = CourseMaterial(library, course)
        judged = plan_type_review(library, course, material=material)
        [group] = [item for item in judged if item.input.target.name == "简答题"]
        assert [kp.key for kp in group.input.primary] == list(range(1, MAX_TYPE_PRIMARY + 1))
        assert [kp.key for kp in group.input.extra] == list(range(MAX_TYPE_PRIMARY + 1, MAX_TYPE_PRIMARY + 11))
        assert [len(batch.primary) for batch in group.input.batches] == [15, 15]
        assign_plan = build_assignment_plan(library, course, material)
        estimate = review_types.estimate_type_review(cfg, course, judged, assign_plan, material)
        assert estimate.calls == 2 and estimate.classify_calls == 0
        # 全部重来时连题型也重新判断一次：估算与 generate_type_review(regenerate_all=True) 一致
        everything = review_types.estimate_type_review(cfg, course, judged, assign_plan, material, include_ready=True)
        assert everything.calls == 3 and everything.classify_calls == 1

        # 少量知识点仍按 MIN_TYPE_KPS 从 ★ 补足（不因截断而少送）
        (tmp_path / "small").mkdir()
        small_lib, small_course, small_material = _priority2_course(tmp_path / "small", 4)
        small = next(item for item in plan_type_review(small_lib, small_course, material=small_material)
                     if item.input.target.name == "简答题")
        assert len(small.input.primary) == 4


def test_classification_and_old_cache_cap_each_kp_at_two_types():
    """归类每个知识点最多 2 种题型；旧缓存里写了 3 种时只取前 2 种，不报错。"""
    targets = [TargetType("名词解释", "term", None, ()), TargetType("简答题", "short", None, ()),
              TargetType("论述题", "essay", None, ())]
    output = KPTypeClassification.model_validate({"assignments": [
        {"kp": "K1", "question_types": ["名词解释", "简答题", "论述题"]}]})
    assert MAX_TYPE_ASSIGNMENTS == 2
    assert _small_types(output.assignments[0], [], targets) == ["名词解释", "简答题"]

    stored = StoredTypeMap("fp", StoredTypeAssignments(assignments={1: ["名词解释", "简答题", "论述题"]}).model_dump_json(),
                           "fake-model", "2026-12-07T00:00:00")
    assert cached_assignments(stored, "fp", targets) == {1: ["名词解释", "简答题"]}


# ---------- 导出：总复习.md 与 总复习-按题型.md ----------


def test_render_review_markdown_has_no_evidence_or_process_lines(tmp_path):
    """总复习.md：无老师原话、无原始 HTML、无过程提示行；正文标题不高于 ####；未生成的章节照常输出笔记原文。"""
    library, course, _ = _one_kp_course(tmp_path)
    with library:
        [chapter] = chapter_inputs(CourseMaterial(library, course))
        output = ReviewChapter.model_validate({
            "overview_md": "## 本章导语\n\n说清剂量分段的考点。",
            "entries": [{"kp": "K1", "summary_md": "## 剂量分段\n\n- 小于 75 mg：**抗血凝**",
                         "sources": ["L1N1"], "emphasis": ["Q1"], "examples": ["E1"]}],
        })
        provider = RoutingProvider({"ReviewChapter": [output.model_dump_json()]}, make_profile())
        generate_review(ReviewContext(library, provider), course,
                        [PlannedChapter(chapter, chapter.material_fingerprint(course), True)])

        chapters = review_book(library, course)
        assert chapters[0].state == "ready"
        k1 = chapters[0].entries[0]
        assert k1.quotes and k1.quotes[0]["quote"] == "这个期末一定会考"  # 数据模型里仍有原话
        assert [example["title"] for example in k1.examples] == ["剂量计算例题"]

        markdown = render_review_markdown(course, chapters)
        # 老师直接说会考的原话要带上，其他原话照旧不进导出
        assert "课内原文：「这个期末一定会考」" in markdown and "【老师说会考】" in markdown and "- 强调（" not in markdown
        assert "<span" not in markdown and "<details" not in markdown
        assert "待重新生成" not in markdown and "还没有生成复习讲义" not in markdown
        assert "本章内容有更新" not in markdown
        assert "#### 本章导语" in markdown and "\n## 剂量分段" not in markdown and "#### 剂量分段" in markdown
        assert "#### 例题：剂量计算例题" in markdown and "（第1讲）" not in markdown
        assert "已知半衰期 4 小时，求给药间隔。" in markdown
        assert "又称：" not in markdown and "Aspirin" not in markdown  # 别名只是标题的一部分，不再重复
        assert _deepest_heading(markdown) <= 4

    # 还没有生成讲义的章节：照常输出笔记原文，只是不再加提示行
    empty_lib, empty_course, _ = _one_kp_course(tmp_path / "empty")
    with empty_lib:
        missing = render_review_markdown(empty_course, review_book(empty_lib, empty_course))
        assert "小于 75 mg：抗血凝" in missing
        assert "还没有生成复习讲义" not in missing and "> " not in missing


def _deepest_heading(markdown: str) -> int:
    """导出里最深的 Markdown 标题级别（代码块里的 # 不算：这里只看行首连续 # 后跟空格且不在围栏里）。"""
    deepest, in_fence = 0, False
    for line in markdown.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not line.startswith("#"):
            continue
        deepest = max(deepest, len(line) - len(line.lstrip("#")))
    return deepest


def test_render_type_review_markdown_is_slim_and_evidence_free(tmp_path):
    """按题型导出：全局答题要求只出现一次、extra 只列名称、不重复贴例题、不写过程行与原话。"""
    library = Library(tmp_path / DB)
    course = library.add_course("药理学", CourseSettings(subject="药理学"))
    entry = TypeEntryView(
        key=1, name="阿司匹林的剂量分段", aliases=("阿司匹林", "Aspirin", "阿司匹林的剂量分段"), norm_name="",
        priority=3, answer_md="## 剂量分段\n\n- 小于 75 mg：**抗血凝**", generated=True, reviewed=False, sources=[],
        quotes=[{"label": "强调", "type": "emphasis", "strength": 2, "quote": "这是老师的原话", "meaning": "意思",
                 "seq": 1, "lecture_id": 1, "t": 0}],
        examples=[{"title": "剂量计算例题", "problem_md": "已知半衰期 4 小时，求给药间隔。",
                   "solution_md": "按公式计算得 4 小时。", "seq": 1, "lecture_id": 1, "t": 0}],
    )
    extra = TypeEntryView(
        key=2, name="布洛芬", aliases=(), norm_name="", priority=1, answer_md="模式一要点2", generated=False,
        reviewed=False, sources=[], quotes=[], examples=[],
    )
    group = TypeGroupView(
        question_type="简答题", type_key="short", plan_row=None,
        rules=("答案要分点写。", "简答题先写结论再写机制。"), strategy_md="## 答题顺序\n\n先结论后机制。",
        entries=[entry], extra_entries=[extra], state="stale", generated_at="", model="m",
        global_rules=("答案要分点写。",),
    )
    book = TypeReviewBook(groups=[group], generic=False, classified=1, unclassified_pending=0, single_type_hint=True)
    markdown = render_type_review_markdown(course, book)

    assert markdown.count("答案要分点写。") == 1  # 全局要求只在文件开头出现一次
    assert "**通用答题要求**" in markdown and "**本题答题要求**" in markdown
    assert "简答题先写结论再写机制。" in markdown
    assert "#### 其余候选知识点" in markdown and "- 布洛芬 ★" in markdown and "模式一要点2" not in markdown
    assert "剂量计算例题" not in markdown and "已知半衰期 4 小时" not in markdown  # 例题不在按题型导出里重复
    assert "这是老师的原话" not in markdown and "<span" not in markdown and "<details" not in markdown
    assert "轻量归类" not in markdown and "待重新生成" not in markdown and "还没有生成复习内容" not in markdown
    assert "#### 剂量分段" in markdown and "答题顺序" not in markdown  # 模型写的 strategy_md 不再导出
    assert "又称：" not in markdown and "Aspirin" not in markdown  # 别名只是标题的一部分，不再重复
    assert _deepest_heading(markdown) <= 4


def test_entry_detail_lines_quotes_off_by_default_and_notice_skipped():
    """entry_detail_lines 默认不输出原话；资料题跳过考试通知、去掉出处标签，保留题型与题干和参考答案。"""
    entry = EntryView(
        key=1, name="阿司匹林的剂量分段", aliases=(), norm_name="", priority=3, summary_md="要点",
        generated=True, reviewed=False, sources=[],
        quotes=[{"label": "强调", "type": "emphasis", "strength": 2, "quote": "老师原话", "meaning": "",
                 "seq": 1, "lecture_id": 1, "t": 0}],
        examples=[],
        materials=[
            {"material_id": 1, "material_kind": "notice", "title": "考试通知", "kind": "考试通知",
             "label": "第 1 条", "type": "要考", "content_md": "第 5 章不考", "pages": []},
            {"material_id": 2, "material_kind": "mock_exam", "title": "模拟题（样例）", "kind": "模拟题",
             "label": "一、1", "type": "简答题，10 分", "content_md": "阿司匹林小剂量的作用？",
             "answer_md": "抗血凝。", "pages": []},
            {"material_id": 2, "material_kind": "mock_exam", "title": "模拟题（样例）", "kind": "模拟题",
             "label": "一、2", "type": "填空题，5 分", "content_md": "", "answer_md": "", "pages": []},
        ],
    )
    lines = entry_detail_lines(entry)
    text = "\n".join(lines)
    assert "老师原话" not in text and "- 强调" not in text
    assert "资料：" not in text and "考试通知" not in text and "第 5 章不考" not in text
    assert "- 相关练习（简答题，10 分）" in text and "  > 阿司匹林小剂量的作用？" in text
    assert "参考答案" in text and "抗血凝。" in text
    assert "一、2" not in text  # 没有题干就跳过

    with_quotes = "\n".join(entry_detail_lines(entry, include_quotes=True))
    assert "- 强调（第1讲 00:00）" in with_quotes and "「老师原话」" in with_quotes
    assert "已知半衰期" not in "\n".join(entry_detail_lines(entry, include_examples=False))


def test_type_review_group_records_material_fingerprint_and_format_version(tmp_path, monkeypatch):
    """按题型也改用材料指纹 + format_version：改提示词不再让所有题型一起变脏。"""
    library, course, _material = _priority2_course(tmp_path, 3)
    with library:
        judge_by_notes(library, course)
        provider = RoutingProvider({"TypeReviewGroup": [json.dumps({
            "strategy_md": "先结论后机制",
            "entries": [{"kp": f"K{key}", "answer_md": f"要点{key}", "emphasis": [], "examples": []}
                        for key in (1, 2, 3)],
        }, ensure_ascii=False)]}, make_profile())
        review_types.generate_type_review(ReviewContext(library, provider), course)
        stored = CourseMemory(library).type_reviews(course.id)["简答题"]
        assert stored.fingerprint != "fp-short"  # 存的是材料指纹
        assert StoredTypeGroup.model_validate_json(stored.result_json).format_version == CURRENT_REVIEW_FORMAT_VERSION

        material = CourseMaterial(library, course)
        group = next(item for item in plan_type_review(library, course, material=material)
                     if item.input.target.name == "简答题")
        assert group.fingerprint == stored.fingerprint and group.needed is False

        # 只改内置提示词与题型格式指引：材料没变，指纹不变，题型不会全部变脏
        monkeypatch.setattr(review_types, "load_prompt", lambda name, **values: "改过的按题型提示词")
        monkeypatch.setitem(review_types.TYPE_FORMAT_GUIDES, "short", "改过的简答题格式（不要写成 Markdown 标题）")
        assert next(item for item in plan_type_review(library, course, material=material)
                    if item.input.target.name == "简答题").needed is False


def test_stored_records_without_format_version_default_to_one():
    """旧记录（没有 format_version）照样能反序列化，默认 1。"""
    assert StoredTypeGroup.model_validate({"strategy_md": "", "entries": []}).format_version == 1
    assert StoredChapter.model_validate({"overview_md": "", "entries": []}).format_version == 1
    assert CURRENT_REVIEW_FORMAT_VERSION == 3
