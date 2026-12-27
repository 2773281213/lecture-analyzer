"""考试方案：先弄清这门课怎么考（题型分值、答题要求、考试范围），再按它分析知识点。"""

import re
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from lecture_analyzer.asr.base import Segment
from lecture_analyzer.cli import app as cli_app
from lecture_analyzer.config import ScoringConfig
from lecture_analyzer.exam_plans import (
    QUESTION_TYPES, ExamPlan, ExamPlanStore, PlanChapterWeight, PlanEvidence, PlanQuestionType, PlanScope,
    detect_allocation_suggestions, is_phantom_other_type, legacy_review_plan_block, normalize_type,
    notes_plan_fingerprint, plan_block, plan_fingerprint_text, plan_has_unconfirmed_edits, plan_text,
    rebase_notes_plan, stale_note_lectures, strip_phantom_other_types,
)
from lecture_analyzer.pipeline.allocation import allocation_rules
from lecture_analyzer.job_handlers import run_job
from lecture_analyzer.job_runner import JobRunner
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.library import Library
from lecture_analyzer.library_schema import MIGRATIONS
from lecture_analyzer.pipeline import extract, review
from lecture_analyzer.pipeline.exam_plan import AwaitingExamPlan, to_plan, transcript_excerpt
from lecture_analyzer.pipeline.materials import ITEM_TYPES
from lecture_analyzer.pipeline.memory import merge_notes
from lecture_analyzer.pipeline.organize import move_lecture
from lecture_analyzer.pipeline.report import build_plan, effective_top_n, generate_report, save_report
from lecture_analyzer.pipeline.run import LectureRunner, RunOptions
from lecture_analyzer.pipeline.scoring import score_course, type_fit_parts
from lecture_analyzer.schemas import ExamPlanOutput, LectureNotes
from lecture_analyzer.web import create_app

from .conftest import LECTURE_NOTES, REPO_ROOT, make_wav
from .test_report import REVIEW, _fake_models
from .test_web import BASE, _post

PLAN_OUTPUT = {
    "exam_form": "闭卷笔试", "duration_minutes": 120, "total_points": 100,
    "components": [{"name": "期末考试", "percent": 70, "source": "user", "quote": "期末占 70%", "segment_ids": []}],
    "question_types": [
        {"type": "名词解释", "count": 5, "points_each": 4, "total_points": 0, "note": "", "source": "user",
         "quote": "名词解释 5 题每题 4 分", "segment_ids": []},
        {"type": "简答题", "count": 4, "points_each": 10, "total_points": 0, "note": "", "source": "lecture",
         "quote": "这个期末一定会考", "segment_ids": [2]},
        {"type": "A1 型选择题", "count": 40, "points_each": 1, "total_points": 0, "note": "", "source": "lecture",
         "quote": "选择题四十道", "segment_ids": [1]},
    ],
    "answer_rules": [{"text": "简答题要写出作用机制和临床应用", "question_type": "简答题", "source": "user", "quote": "",
                      "segment_ids": []}],
    "scope": [{"kind": "exclude", "text": "药物经济学不考", "source": "user", "quote": "", "segment_ids": []}],
    "chapter_weights": [], "single_type_per_kp": False, "min_per_chapter": 0,
    "not_mentioned": ["考试范围"],
}
DB = "lecture.db"


def _db(env):
    return env.cfg.data_dir / DB


def _set(env, **fields):
    with Library(_db(env)) as library:
        return library.update_course(env.course_id, **fields)


def _course(env):
    with Library(_db(env)) as library:
        return library.course_by_id(env.course_id)


def _with_plan_route(env, notes=None):
    env.routes["ExamPlanOutput"] = [json.dumps(PLAN_OUTPUT, ensure_ascii=False)]
    if notes is not None:
        env.routes["LectureNotes"] = [json.dumps(notes, ensure_ascii=False)]


def _run(env, lecture_id=None, **options):
    messages: list[str] = []
    with Library(_db(env)) as library:
        lecture = library.lecture_by_id(lecture_id or env.lecture_id)
        LectureRunner(env.cfg, library, lecture, RunOptions(**options), report=messages.append).run()
        return library.lecture_by_id(lecture.id), messages


def _calls(env, schema):
    return [call for provider in env.provider_calls for call in provider.calls if call["schema"] is not None
            and call["schema"].__name__ == schema]


def _typed_notes():
    notes = json.loads(json.dumps(LECTURE_NOTES))
    notes["knowledge_points"][0]["question_types"] = ["简答题", "名词解释", "论述题"]  # 论述题不在方案里
    return notes


# ---------- 题型、合计与指纹 ----------


def test_question_types_follow_material_item_types():
    assert all(ITEM_TYPES[key] == label for key, label in QUESTION_TYPES.items())


@pytest.mark.parametrize("name,key", [
    ("名词解释", "term"), ("单项选择题", "choice"), ("A1 型题", "choice"), ("B型题", "choice"), ("问答题", "short"),
    ("简述题", "short"), ("病案分析", "case"), ("论述题", "essay"), ("是非题", "judge"), ("作文", "other"),
])
def test_normalize_type(name, key):
    assert normalize_type(name) == key


def test_totals_and_shares_are_computed_by_code_and_fingerprint_ignores_sources():
    plan = ExamPlan(question_types=[
        PlanQuestionType(name="名词解释", count=5, points_each=4, total_points=99),  # 有题数和分值时不用填写的合计
        PlanQuestionType(name="病例分析", total_points=30),
        PlanQuestionType(name="选择题", count=50),  # 没说分值
    ]).computed()
    assert [(t.key, t.total_points, t.share) for t in plan.question_types] == [
        ("term", 20, 0.4), ("case", 30, 0.6), ("choice", 0, 0)]
    moved = plan.model_copy(update={"question_types": [
        plan.question_types[0].model_copy(update={"evidence": PlanEvidence(source="lecture", quote="另一句")}),
        *plan.question_types[1:]]})
    assert moved.fingerprint() == plan.fingerprint()
    assert plan.match_type("名词解释").name == "名词解释" and plan.match_type("A2 型题").name == "选择题"
    assert plan.match_type("论述题") is None
    assert plan_block(None) == "" and plan_block(ExamPlan()) == ""


def test_review_plan_usage_sentence_does_not_affect_fingerprint():
    """复习用法句与 review.md 统一为「不考的一律略去」；这句用法不进材料指纹，旧讲义不会因此变成待更新。"""
    plan = ExamPlan(question_types=[PlanQuestionType(name="简答题", count=4, points_each=10)]).computed()
    review_block = plan_block(plan, "review")
    assert "方案标明重点或高分值模块的内容写全写透" in review_block
    assert "方案『考试范围』里标为不考的子主题或细节一律略去" in review_block
    assert "整个知识点被程序标为『不考』时按星级规则处理" in review_block
    assert "一句话带过" not in review_block
    # 旧版冻结文案保留给旧指纹识别用，不能跟着改
    assert "一句话带过" in legacy_review_plan_block(plan)
    # 材料指纹只含方案内容，不含用法说明
    fingerprint_text = plan_fingerprint_text(plan)
    assert "写全写透" not in fingerprint_text and "一句话带过" not in fingerprint_text


# ---------- 转写摘录与原话核对 ----------


def test_transcript_excerpt_keeps_the_start_and_keyword_windows():
    segments = [Segment(i * 30_000, i * 30_000 + 20_000, f"第{i}句讲药理") for i in range(240)]  # 两小时
    segments[180] = Segment(180 * 30_000, 180 * 30_000 + 20_000, "期末考试是闭卷，名词解释五道")
    items = transcript_excerpt(segments, lead_minutes=1, window_minutes=1)
    assert len(items) == 2
    lead, window = items
    assert "[S1]" in lead.full and "[S2]" in lead.full and "[S3]" not in lead.full
    assert "[S179]" in window.full and "[S181]" in window.full and "[S183]" in window.full
    assert "[S178]" not in window.full and window.full.endswith("……")
    assert lead.keep > window.keep > 0 and lead.short == "" == window.short  # 超出预算时先去掉关键词段
    assert transcript_excerpt([], 40, 2) == []


def test_classroom_quotes_are_checked_against_the_transcript(m1_env):
    from .conftest import LECTURE_SEGMENTS

    with Library(_db(m1_env)) as library:
        lecture = library.lecture_by_id(m1_env.lecture_id)
    output = ExamPlanOutput.model_validate(PLAN_OUTPUT)
    output.question_types[1].segment_ids = [3]  # 编号偏了一句：前后放宽一句仍核对得上
    output.answer_rules[0].source = "lecture"
    output.answer_rules[0].quote = "大家记住阿司匹林的三段剂量"
    output.answer_rules[0].segment_ids = [1]  # 编号错得太远：全文查找后改到原话实际所在的句子
    plan = to_plan(output, lecture, LECTURE_SEGMENTS)
    short, choice = plan.question_types[1].evidence, plan.question_types[2].evidence
    assert short.verified and short.seq == 3 and short.t == 1000
    assert not choice.verified and choice.quote == "选择题四十道"  # 编造的原话保留并标出，由用户判断
    rule = plan.answer_rules[0].evidence
    assert rule.verified and rule.segment_ids == [3] and rule.t == 2000
    assert plan.question_types[0].evidence.source == "user" and plan.question_types[0].evidence.verified


# ---------- 分析与关卡 ----------


def test_gate_analyzes_then_stops_before_extract_and_confirmed_plan_drives_notes(m1_env):
    _set(m1_env, exam_plan="unset")
    _with_plan_route(m1_env, _typed_notes())
    with pytest.raises(AwaitingExamPlan, match="请到课程页核对"):
        _run(m1_env)
    with Library(_db(m1_env)) as library:
        lecture = library.lecture_by_id(m1_env.lecture_id)
        course = library.course_by_id(m1_env.course_id)
        stored = ExamPlanStore(library).get(course)
        steps = {row["step"] for row in library.cost_summary(course)}
    assert lecture.step_state("transcribe") == "done" and lecture.step_state("extract") not in ("failed", "done")
    assert course.exam_plan == "draft" and "exam_plan" in steps
    assert [t.name for t in stored.plan.question_types] == ["名词解释", "简答题", "A1 型选择题"]
    assert [t.share for t in stored.plan.question_types] == [0.2, 0.4, 0.4]
    [call] = _calls(m1_env, "ExamPlanOutput")
    text = call["parts"][0].text
    assert "课堂转写摘录（第 3 讲）" in text and "这个期末一定会考" in text and "（没有提供）" in text
    assert not _calls(m1_env, "LectureNotes")  # 停在整理笔记之前

    with Library(_db(m1_env)) as library:
        ExamPlanStore(library).confirm(library.course_by_id(m1_env.course_id))
    lecture, _ = _run(m1_env)
    assert lecture.step_state("extract") == "done"
    system = _calls(m1_env, "LectureNotes")[-1]["system"]
    assert "本课程的考试方案" in system and "名词解释，5 题 × 4 分 = 20 分，占 20%" in system
    # 措辞收紧：整理笔记时每个知识点只选最核心的 1–2 种题型，按最可能出现的先后排列
    assert "［简答题］简答题要写出作用机制和临床应用" in system and "question_types 只选最核心的 1–2 种题型" in system
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        scoring = score_course(library, course, ScoringConfig())
    [item] = scoring.ranked
    assert item.types == ["名词解释", "简答题"]  # 归到方案的题型，按方案顺序；论述题不在方案里
    [fit] = [part for part in item.parts if part.label.startswith("题型匹配")]
    assert fit.points == 3.6 and "占 60%" in fit.label  # 6 × (0.2 + 0.4)


def test_auto_confirm_continues_without_stopping(m1_env):
    _set(m1_env, exam_plan="unset")
    _with_plan_route(m1_env)
    m1_env.cfg.exam_plan.auto_confirm = True
    lecture, messages = _run(m1_env)
    assert lecture.step_state("book") == "done" and _course(m1_env).exam_plan == "confirmed"
    assert any("自动采用考试方案" in m for m in messages)


def test_source_lecture_must_be_transcribed_first(m1_env):
    _set(m1_env, exam_plan="unset")
    _with_plan_route(m1_env)
    with Library(_db(m1_env)) as library:
        library.add_lecture(library.course_by_id(m1_env.course_id), 1, [make_wav(m1_env.tmp_path / "第一讲.wav")])
    with pytest.raises(AwaitingExamPlan, match="第 1 讲还没有转写"):
        _run(m1_env)
    assert not _calls(m1_env, "ExamPlanOutput")

    with Library(_db(m1_env)) as library:  # 填了考试说明就可以不等第 1 讲：只用说明分析
        ExamPlanStore(library).save_inputs(library.course_by_id(m1_env.course_id), None, "闭卷，名词解释 5 题每题 4 分")
    with pytest.raises(AwaitingExamPlan, match="请到课程页核对"):
        _run(m1_env)
    text = _calls(m1_env, "ExamPlanOutput")[-1]["parts"][0].text
    assert "闭卷，名词解释 5 题每题 4 分" in text and "课堂转写摘录\n（没有）" in text


def test_prompts_are_unchanged_without_a_confirmed_plan(m1_env):
    course = _course(m1_env)
    settings = course.settings
    assert extract.build_system_prompt(settings) == extract.build_system_prompt(settings, "", "")
    assert "考试方案" not in extract.build_system_prompt(settings)
    assert review.build_system_prompt(course) == review.build_system_prompt(course, "")
    with Library(_db(m1_env)) as library:
        ExamPlanStore(library).save_draft(course, ExamPlan.model_validate({"exam_form": "闭卷"}), "m")
        draft = library.course_by_id(course.id)
        assert ExamPlanStore(library).active(draft) is None  # 草稿不进入提示词
        assert review.course_system_prompt(library, draft) == review.build_system_prompt(draft)


def test_old_notes_without_question_types_and_merged_windows():
    old = json.loads(json.dumps(LECTURE_NOTES))
    assert LectureNotes.model_validate(old).knowledge_points[0].question_types == []
    a, b = _typed_notes(), json.loads(json.dumps(LECTURE_NOTES))
    b["knowledge_points"][0]["question_types"] = ["选择题", "简答题"]
    merged = merge_notes([LectureNotes.model_validate(a), LectureNotes.model_validate(b)])
    assert merged.knowledge_points[0].question_types == ["简答题", "名词解释", "论述题", "选择题"]


def test_type_fit_parts():
    assert type_fit_parts(["简答题"], None, ScoringConfig()) == []
    plan = ExamPlan(question_types=[PlanQuestionType(name="简答题", count=4, points_each=10),
                                    PlanQuestionType(name="病例分析", total_points=60)]).computed()
    [part] = type_fit_parts(["简答题", "病例分析"], plan, ScoringConfig(question_type_fit=5))
    assert part.points == 5 and "占 100%" in part.label
    assert type_fit_parts(["简答题"], plan, ScoringConfig(question_type_fit=0)) == []


# ---------- 考前报告按题型分组 ----------


def test_report_is_grouped_by_question_type(m1_env, monkeypatch):
    _set(m1_env, exam_plan="unset")
    _with_plan_route(m1_env, _typed_notes())
    m1_env.cfg.exam_plan.auto_confirm = True
    _run(m1_env)
    ranking = {"ranking": [{"kp": "K1", "reason": "老师说期末一定会考", "question_types": ["简答", "论述题"],
                            "evidence": ["Q1"]}]}
    brief = {"items": [{"kp": "K1", "brief_md": "- **小于 75 mg**：抗血凝"}]}
    created = _fake_models(monkeypatch, {"KPRanking": [json.dumps(ranking, ensure_ascii=False)],
                                         "ReviewChapter": [json.dumps(REVIEW, ensure_ascii=False)],
                                         "ReportBrief": [json.dumps(brief, ensure_ascii=False)]})
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        plan = build_plan(m1_env.cfg, library, course)
        result = generate_report(m1_env.cfg, library, plan, report=lambda _: None)
        report_id, path = save_report(library, m1_env.cfg.data_dir, plan, result)
    assert result["version"] == 3 and result["plan_form"] == "闭卷笔试"
    assert [row["name"] for row in result["plan_table"]] == ["名词解释", "简答题", "A1 型选择题"]
    assert result["points"][0]["types"] == ["简答题"] and result["points"][0]["group"] == "简答题"
    assert result["groups"] == [{"type": "名词解释", "ranks": [], "candidates": 0, "assigned_elsewhere": 1},
                                {"type": "简答题", "ranks": [1], "candidates": 0, "assigned_elsewhere": 1},
                                {"type": "A1 型选择题", "ranks": [], "candidates": 0, "assigned_elsewhere": 0}]
    rank_calls = [c for p in created for c in p.calls if c["schema"].__name__ == "KPRanking"]
    assert "本课程的考试方案" in rank_calls[0]["system"] and "最可能考的 24 个" in rank_calls[0]["system"]
    assert "适合题型：名词解释、简答题" in rank_calls[0]["parts"][0].text
    review_calls = [c for p in created for c in p.calls if c["schema"].__name__ == "ReviewChapter"]
    assert "重点知识点讲义" in review_calls[0]["system"] and "适合题型：" in review_calls[0]["parts"][0].text
    markdown = path.read_text(encoding="utf-8")
    assert "## 题型与分值（考试说明）：闭卷笔试" in markdown and "## 简答题（4 题 × 10 分 = 40 分，占 40%）" in markdown
    assert "### 1. 阿司匹林的剂量分段 ★★★" in markdown
    # 空题型组只在网页上说明（见下面的页面断言）：导出不写空 `## 名词解释` 标题和空组提示句
    assert "## 名词解释" not in markdown and "已经按其他题型排进本次报告" not in markdown
    # 组内从 1 编号；与组名相同的题型不再重复写「可能题型」
    assert "可能题型：" not in markdown and "另可能考：" not in markdown
    # 导出默认是详细版（完整要点）；速记只在速记版下载与页面速记视图里出现
    assert "小于 75 mg 抗血凝" in markdown
    assert "考前速记" not in markdown and "考前速记没能生成" not in "；".join(result["warnings"])
    assert "fake-model" not in markdown and "模型：" not in markdown
    page = TestClient(create_app(m1_env.cfg), base_url=BASE).get(f"/reports/{report_id}").text
    assert ">怎么考" in page and "简答题要写出作用机制和临床应用" in page
    assert page.index('id="g-2"') < page.index('id="p-1"')
    assert "已经放在别的题型里了" in page and "没有适合出这种题的考点，可以把范围选大一点" in page
    assert "没有适合出这种题的考点。" not in page
    assert (path.parent / "考试方案.md").read_text(encoding="utf-8").startswith("# 药理学 · 考试方案（已确认）")


def test_effective_top_n():
    assert effective_top_n(15, None) == 15
    plan = ExamPlan(question_types=[PlanQuestionType(name="名词解释", count=5), PlanQuestionType(name="选择题", count=60),
                                    PlanQuestionType(name="病例分析")])
    assert effective_top_n(15, plan) == 8 + 10 + 3  # 题数 × 1.5、每种最多 10 个、没写题数算 3 个
    assert effective_top_n(30, plan) == 30


# ---------- 网页 ----------


def _client(env):
    app = create_app(env.cfg)
    app.state.jobs = JobRunner(env.cfg, _db(env), command=lambda job_id: ["unused"])  # 只提交、不执行
    return TestClient(app, base_url=BASE, follow_redirects=False)


def _plan_form(**extra):
    form = {
        "exam_form": "闭卷", "duration_minutes": "120", "total_points": "",
        "qt_ref": ["0", "1", ""], "qt_name": ["名词解释", "", "病例分析"], "qt_key": ["term", "short", "other"],
        "qt_count": ["6", "4", ""], "qt_points": ["4", "10", ""], "qt_total": ["", "", "30"], "qt_note": ["", "", ""],
        "rule_ref": ["0", ""], "rule_type": ["简答题", ""], "rule_text": ["简答题要写出作用机制和临床应用", "用规范术语"],
        "scope_ref": [""], "scope_kind": ["focus"], "scope_text": ["第三章是重点"],
        "comp_ref": [""], "comp_name": [""], "comp_percent": [""],
    }
    return form | extra


def test_course_page_card_save_confirm_and_skip(m1_env):
    _run(m1_env)  # 先按没有方案整理过一讲
    _set(m1_env, exam_plan="unset")
    client = _client(m1_env)
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert 'id="exam-plan"' in page and "从录音里找" in page and '>自己填</button>' in page and "这门课不设" in page

    analyzed = _post(client, f"/courses/{m1_env.course_id}/exam-plan/analyze", lecture=str(m1_env.lecture_id),
                     user_text="闭卷，名词解释 5 题")
    with Library(_db(m1_env)) as library:
        job = JobStore(library).latest(1)[0]
        stored = ExamPlanStore(library).get(library.course_by_id(m1_env.course_id))
    assert analyzed.headers["location"] == f"/courses/{m1_env.course_id}#exam-plan" and job.kind == "exam_plan"
    assert job.params == {"lecture": m1_env.lecture_id} and stored.user_text == "闭卷，名词解释 5 题"

    assert "正在从录音里找老师说的考试安排" in client.get(f"/courses/{m1_env.course_id}").text

    with Library(_db(m1_env)) as library:  # 模拟分析结果
        JobStore(library).cancel(job.id)
        course = library.course_by_id(m1_env.course_id)
        ExamPlanStore(library).save_draft(course, to_plan(ExamPlanOutput.model_validate(PLAN_OUTPUT),
                                                          library.lecture_by_id(m1_env.lecture_id),
                                                          library.segments(m1_env.lecture_id)).computed(), "m")
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert "老师是这样说的，对吗？" in page and "录音里没找到这句原话，你看看对不对" in page
    assert '<button class="btn go" form="plan-form" name="action" value="confirm">就是这样</button>' in page
    edit = page.split('id="plan-edit"', 1)[1]
    assert edit.startswith(" hidden") and '<button class="btn line" name="action" value="confirm">存好</button>' in edit  # 有不对的才展开表格

    saved = _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="save", **_plan_form())
    assert saved.headers["location"] == f"/courses/{m1_env.course_id}#exam-plan"
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        plan = ExamPlanStore(library).get(course).plan
    assert course.exam_plan == "draft"
    assert [(t.name, t.key, t.total_points) for t in plan.question_types] == [
        ("名词解释", "term", 24), ("简答题", "short", 40), ("病例分析", "case", 30)]
    assert plan.question_types[0].evidence.source == "user"  # 改了题数：记为用户填写
    assert plan.question_types[1].evidence.source == "lecture"  # 名称清空时按归类补上，其余没改：保留课堂出处
    assert plan.answer_rules[0].evidence.source == "user" and [s.kind for s in plan.scope] == ["focus"]
    assert plan.not_mentioned == []  # 填了考试范围：不再算"没有提到"

    confirmed = _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="confirm", renotes="all",
                      **_plan_form())
    with Library(_db(m1_env)) as library:
        job = JobStore(library).latest(1)[0]
    assert confirmed.headers["location"] == f"/courses/{m1_env.course_id}#chapters"
    assert job.kind == "run" and job.params == {"force": ["extract"], "lectures": []}  # 已整理过的讲按方案重新整理
    assert _course(m1_env).exam_plan == "confirmed"

    again = _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="confirm", **_plan_form())
    assert again.headers["location"] == f"/courses/{m1_env.course_id}#exam-plan"  # 内容没变：不重新处理
    with Library(_db(m1_env)) as library:
        assert JobStore(library).latest(1)[0].id == job.id
    assert "内容没有变化" in client.get(f"/courses/{m1_env.course_id}").text

    assert _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="save",
                 **_plan_form(qt_count=["x", "", ""])).status_code == 400
    skipped = _post(client, f"/courses/{m1_env.course_id}/exam-plan/skip")
    assert skipped.status_code == 303 and _course(m1_env).exam_plan == "skipped"


def test_run_job_waits_for_the_plan(m1_env):
    _set(m1_env, exam_plan="unset")
    _with_plan_route(m1_env)
    with Library(_db(m1_env)) as library:
        job = JobStore(library).add(library.course_by_id(m1_env.course_id), "run", {"lectures": [], "force": []})
    run_job(m1_env.cfg, _db(m1_env), job.id)
    with Library(_db(m1_env)) as library:
        done = JobStore(library).get(job.id)
    assert done.state == "done" and done.result["awaiting_exam_plan"]
    assert done.result["url"] == f"/courses/{m1_env.course_id}#exam-plan" and "请到课程页核对" in done.result["summary"]


# ---------- 迁移、命令行、移动讲 ----------


def test_migration_from_v4_adds_the_plan(tmp_path):
    path = tmp_path / DB
    conn = sqlite3.connect(path)
    for version in range(1, 5):
        conn.executescript(MIGRATIONS[version])
    conn.execute("INSERT INTO course (name, subject, teaching, note_language, created_at) VALUES ('病毒学', '病毒学',"
                 " 'zh', 'zh', '2026-10-01')")
    conn.commit()
    conn.close()
    with Library(path) as library:
        [course] = library.courses()
        assert course.exam_plan == "unset" and ExamPlanStore(library).get(course) is None
    assert (tmp_path / f"{DB}.bak-v4").is_file()


def test_cli_plan_commands(m1_env, monkeypatch):
    runner = CliRunner()
    config = ["--config", str(m1_env.cfg.source)]
    _set(m1_env, exam_plan="unset")
    _with_plan_route(m1_env)
    with Library(_db(m1_env)) as library:  # 先转写（停在整理笔记之前）
        try:
            LectureRunner(m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id), report=lambda _: None).run()
        except AwaitingExamPlan:
            pass
    shown = runner.invoke(cli_app, ["plan", "show", "药理学", *config])
    assert shown.exit_code == 0 and "待确认" in shown.output and "名词解释" in shown.output
    assert "原话未核对上" in shown.output
    run = runner.invoke(cli_app, ["run", "药理学", *config])
    assert run.exit_code == 0 and "请到课程页核对" in run.output and "lec plan confirm" in run.output
    confirmed = runner.invoke(cli_app, ["plan", "confirm", "药理学", *config])
    assert confirmed.exit_code == 0 and "已确认" in confirmed.output and _course(m1_env).exam_plan == "confirmed"
    skipped = runner.invoke(cli_app, ["plan", "skip", "药理学", *config])
    assert skipped.exit_code == 0 and _course(m1_env).exam_plan == "skipped"


def test_moving_a_lecture_to_a_course_with_another_plan_rewrites_notes(m1_env):
    from lecture_analyzer.course import CourseSettings

    _run(m1_env)
    with Library(_db(m1_env)) as library:
        target = library.add_course("药理学（二）", CourseSettings(subject="药理学"))
        target = library.update_course(target.id, slides="none")
        store = ExamPlanStore(library)
        store.save_draft(target, ExamPlan(exam_form="开卷"), "m")
        target, _ = store.confirm(library.course_by_id(target.id))
        result = move_lecture(library, m1_env.cfg.data_dir, library.lecture_by_id(m1_env.lecture_id), target)
        moved = library.lecture_by_id(m1_env.lecture_id)
    assert result.rerun_from == "extract" and moved.step_state("extract") != "done"


def test_blank_question_type_rows_do_not_create_other(m1_env):
    """表格末尾 3 个空白新增行（默认选中「其他」）没填任何内容：保存时不得凭空生成「其他」题型。"""
    client = _client(m1_env)
    blank = ("", "", "")
    saved = _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="save", **_plan_form(
        qt_ref=("0", *blank), qt_name=("名词解释", *blank), qt_key=("term", "other", "other", "other"),
        qt_count=("6", *blank), qt_points=("4", *blank), qt_total=("", "", "", ""), qt_note=("", "", "", ""),
    ))
    assert saved.status_code == 303
    with Library(_db(m1_env)) as library:
        plan = ExamPlanStore(library).get(library.course_by_id(m1_env.course_id)).plan
    assert [t.name for t in plan.question_types] == ["名词解释"]  # 只有填了内容的行才算一种题型
    assert "其他" not in [t.name for t in plan.question_types]


def test_phantom_other_type_detection_and_strip():
    """只把未改名、无题数、无分值、无说明的「其他」识别为旧版空白行。"""
    assert is_phantom_other_type(PlanQuestionType(name="其他", key="other"))
    assert is_phantom_other_type(PlanQuestionType(name=" 其他 ", key="other"))
    assert not is_phantom_other_type(PlanQuestionType(name="其他", key="other", count=5))
    assert not is_phantom_other_type(PlanQuestionType(name="其他", key="other", points_each=2))
    assert not is_phantom_other_type(PlanQuestionType(name="其他", key="other", total_points=10))
    assert not is_phantom_other_type(PlanQuestionType(name="其他", key="other", note="含选做题"))
    assert not is_phantom_other_type(PlanQuestionType(name="综合题", key="other"))
    assert not is_phantom_other_type(PlanQuestionType(name="其他", key="short"))

    clean_plan = ExamPlan(question_types=[
        PlanQuestionType(name="名词解释", key="term", count=5, points_each=4),
        PlanQuestionType(name="综合题", key="other", total_points=30),
        PlanQuestionType(name="其他", key="other", note="口头补充"),
    ]).computed()
    same_plan, removed_zero = strip_phantom_other_types(clean_plan)
    assert removed_zero == 0 and same_plan is clean_plan

    dirty_plan = clean_plan.model_copy(update={"question_types": [
        *clean_plan.question_types,
        PlanQuestionType(name="其他", key="other"),
        PlanQuestionType(name="其他", key="other"),
    ]}).computed()
    stripped, removed = strip_phantom_other_types(dirty_plan)
    assert removed == 2
    assert [(t.name, t.key, t.total_points, t.share) for t in stripped.question_types] == [
        ("名词解释", "term", 20, 0.4), ("综合题", "other", 30, 0.6), ("其他", "other", 0, 0)]


def test_phantom_other_cleanup_rebase_exception_only_for_verified_blank_rows(m1_env):
    """兼容例外：仅当清理的是经 is_phantom_other_type 验证的空白占位行时，才直接同步指纹并 rebase。"""
    dirty_plan = ExamPlan(
        exam_form="闭卷笔试",
        question_types=[
            PlanQuestionType(name="名词解释", key="term", count=5, points_each=4),
            PlanQuestionType(name="综合题", key="other", total_points=30),
            PlanQuestionType(name="其他", key="other"),
            PlanQuestionType(name="其他", key="other"),
        ],
    ).computed()
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        store = ExamPlanStore(library)
        store.save_draft(course, dirty_plan, "m")
        course, _ = store.confirm(library.course_by_id(course.id))
        old_fp = store.get(course).confirmed_fingerprint
        # 第 3 讲：按清理前已确认方案整理（带 plan_fp = old_fp）
        LectureRunner(m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id), report=lambda _: None).run()
        # 第 4 讲：模拟升级前已整理好笔记、没有记录 plan_fp（为 None）的旧讲
        legacy = library.add_lecture(course, 4, [make_wav(m1_env.tmp_path / "第四讲.wav")])
        LectureRunner(m1_env.cfg, library, legacy, report=lambda _: None).run()
        status = library.lecture_by_id(legacy.id).status
        status["extract"].pop("plan_fp", None)
        library.conn.execute("UPDATE lecture SET status = ? WHERE id = ?", (json.dumps(status), legacy.id))
        library.conn.commit()
        assert notes_plan_fingerprint(library.lecture_by_id(m1_env.lecture_id)) == old_fp
        assert notes_plan_fingerprint(library.lecture_by_id(legacy.id)) is None

    client = _client(m1_env)
    token = client.app.state.csrf_token
    before = client.get(f"/courses/{m1_env.course_id}").text
    assert 'id="phantom-other"' in before
    assert "清掉这 2 行" in before
    assert "不用重写笔记" in before
    assert f'<form id="clean-other-form" method="post" action="/courses/{m1_env.course_id}/exam-plan/clean-other"' in before
    clean_form_html = before.split('id="clean-other-form"', 1)[1].split("</form>", 1)[0]
    assert f'name="csrf" value="{token}"' in clean_form_html

    # 缺少或伪造 CSRF 必须拒绝，不改数据库
    url = f"/courses/{m1_env.course_id}/exam-plan/clean-other"
    assert client.post(url, data={}).status_code == 403
    assert client.post(url, data={"csrf": "bad"}).status_code == 403

    cleaned = _post(client, url)
    assert cleaned.status_code == 303 and cleaned.headers["location"] == f"/courses/{m1_env.course_id}#exam-plan"

    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        stored = ExamPlanStore(library).get(course)
        assert course.exam_plan == "confirmed"
        assert not plan_has_unconfirmed_edits(library, course)
        assert [t.name for t in stored.plan.question_types] == ["名词解释", "综合题"]
        assert stored.confirmed_fingerprint == stored.plan.fingerprint() != old_fp
        assert notes_plan_fingerprint(library.lecture_by_id(m1_env.lecture_id)) == stored.confirmed_fingerprint
        assert notes_plan_fingerprint(library.lecture_by_id(legacy.id)) is None
        assert stale_note_lectures(library, course) == []

    after = client.get(f"/courses/{m1_env.course_id}").text
    assert "清掉了 2 行空白的「其他」，笔记不用重写" in after
    assert 'id="phantom-other"' not in after and 'id="clean-other-form"' not in after
    assert "还是按旧的" not in after

    # 再次提交：提示无需清理
    again = _post(client, url)
    assert again.status_code == 303
    assert "没有空白的「其他」，没有改动" in client.get(f"/courses/{m1_env.course_id}").text


def test_clean_phantom_other_preserves_unconfirmed_edits_and_genuinely_stale_notes(m1_env):
    """草稿态或有未确认修改时清理不同步已确认指纹；本来就过时的笔记不会被误标成最新。"""
    _run(m1_env)
    client = _client(m1_env)
    url = f"/courses/{m1_env.course_id}/exam-plan/clean-other"

    # 1) 草稿状态：清理空白行后仍保持 draft，不自动确认
    draft_plan = ExamPlan(exam_form="闭卷", question_types=[
        PlanQuestionType(name="简答题", key="short", count=4, points_each=10),
        PlanQuestionType(name="其他", key="other"),
    ]).computed()
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        ExamPlanStore(library).save_draft(course, draft_plan, "m")
    assert _post(client, url).status_code == 303
    draft_page = client.get(f"/courses/{m1_env.course_id}").text
    assert "清掉了 1 行空白的「其他」，点「存好」才算数" in draft_page
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        stored = ExamPlanStore(library).get(course)
        assert course.exam_plan == "draft" and stored.confirmed_fingerprint == ""
        assert [t.name for t in stored.plan.question_types] == ["简答题"]

    # 2) 已确认方案下，本来就按更早旧方案整理的讲（older_fp）及无方案讲（""）保持过时，不被 rebase 误改
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        store = ExamPlanStore(library)
        store.save_draft(course, draft_plan, "m")
        course, _ = store.confirm(library.course_by_id(course.id))
        old_fp = store.get(course).confirmed_fingerprint
        library.set_step_extra(m1_env.lecture_id, "extract", plan_fp="0000000000000000")
        assert rebase_notes_plan(library, course, "", "newfp") == 0
    assert _post(client, url).status_code == 303
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        stored = ExamPlanStore(library).get(course)
        assert stored.confirmed_fingerprint != old_fp
        assert notes_plan_fingerprint(library.lecture_by_id(m1_env.lecture_id)) == "0000000000000000"
        assert [lec.id for lec in stale_note_lectures(library, course)] == [m1_env.lecture_id]

    # 3) 已确认方案但有「只保存」的未确认修改时，清理空白行不得静默把未确认修改变成已确认
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        store = ExamPlanStore(library)
        confirmed_fp = store.get(course).confirmed_fingerprint
        edited = ExamPlan(exam_form="开卷", question_types=[
            PlanQuestionType(name="简答题", key="short", count=4, points_each=10),
            PlanQuestionType(name="其他", key="other"),
        ]).computed()
        store.save_edit(course, edited)
        assert plan_has_unconfirmed_edits(library, course)
    assert _post(client, url).status_code == 303
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        stored = ExamPlanStore(library).get(course)
        assert stored.confirmed_fingerprint == confirmed_fp
        assert plan_has_unconfirmed_edits(library, course)
        assert [t.name for t in stored.plan.question_types] == ["简答题"]


# ---------- 阶段 B：考试方案结构化规则 ----------

# course 3（微生物药物学）v0.9.0 已确认方案的内容（不含出处）；无新规则时指纹必须保持 26f0f3ec3c7a7ad8
COURSE3_PLAN = {
    "exam_form": "", "duration_minutes": 0, "total_points": 0.0,
    "components": [{"name": "课堂纠错加分（老师讲错时指出可加分，比例未说明）", "percent": 0.0}],
    "question_types": [
        {"name": "名词解释", "key": "term", "count": 0, "points_each": 0.0, "total_points": 0.0, "share": 0.0, "note": ""},
        {"name": "选择题", "key": "choice", "count": 0, "points_each": 0.0, "total_points": 0.0, "share": 0.0, "note": ""},
        {"name": "论述题", "key": "essay", "count": 0, "points_each": 0.0, "total_points": 0.0, "share": 0.0, "note": ""},
        {"name": "简答题", "key": "short", "count": 0, "points_each": 0.0, "total_points": 0.0, "share": 0.0, "note": ""},
    ],
    "answer_rules": [],
    "scope": [{"kind": "focus", "text": "分值分布前六章出50%后面50%", "evidence": {}},
              {"kind": "focus", "text": "同个知识点只可能出一种题目", "evidence": {}}],
    "not_mentioned": ["考核方式", "分值", "答题要求"],
}


def _rules_plan(**updates):
    """构造像从库里读出、已 computed 的方案（走一次 JSON 往返，数值类型与 stored 一致）。"""
    plan = ExamPlan.model_validate(COURSE3_PLAN | updates).computed()
    return ExamPlan.model_validate_json(plan.model_dump_json())


def test_old_plan_json_has_new_field_defaults_and_course3_fingerprint_unchanged():
    plan = ExamPlan.model_validate(COURSE3_PLAN)
    assert plan.chapter_weights == [] and plan.single_type_per_kp is False and plan.min_per_chapter == 0
    assert plan.fingerprint() == "26f0f3ec3c7a7ad8"
    assert plan.content_fingerprint() == plan.fingerprint() == "26f0f3ec3c7a7ad8"
    # 默认值字段不出现在指纹载荷里：序列化时显式带上默认值，指纹仍不变
    with_defaults = plan.model_dump()
    assert ExamPlan.model_validate(with_defaults).fingerprint() == "26f0f3ec3c7a7ad8"
    # 旧 JSON 没有新字段（例如资料条目的最小 JSON）也能读出默认值
    tiny = ExamPlan.model_validate({"exam_form": "闭卷", "question_types": [], "scope": [], "not_mentioned": []})
    assert tiny.chapter_weights == [] and not tiny.single_type_per_kp and tiny.min_per_chapter == 0


def test_content_fingerprint_ignores_allocation_rules_and_fingerprint_changes():
    plan = _rules_plan(single_type_per_kp=True)
    assert plan.fingerprint() != ExamPlan.model_validate(COURSE3_PLAN).fingerprint()
    assert plan.content_fingerprint() == "26f0f3ec3c7a7ad8"
    # chapters 排序去重、percent 规范化为最多 2 位小数；只改出处不影响指纹
    a = ExamPlan(question_types=[PlanQuestionType(name="简答题", key="short", count=4, points_each=10)],
                 chapter_weights=[
                     PlanChapterWeight(label="前六章", chapter_range="1-6", chapters=["b", "a", "a"], percent=50.0),
                     PlanChapterWeight(label="其余", chapter_range="rest", percent=50.001),
                 ]).computed()
    b = a.model_copy(update={"chapter_weights": [
        PlanChapterWeight(label="前六章", chapter_range="1-6", chapters=["a", "b"], percent=50,
                          evidence=PlanEvidence(source="lecture", quote="另一句", verified=False)),
        PlanChapterWeight(label="其余", chapter_range="rest", percent=50.0),
    ]})
    assert a.fingerprint() == b.fingerprint()
    # 只改约束字段也算未确认修改
    changed = a.model_dump() | {"single_type_per_kp": True}
    assert ExamPlan.model_validate(changed).fingerprint() != a.fingerprint()


def test_plan_text_allocation_lines_only_when_rules_exist():
    plain = ExamPlan.model_validate(COURSE3_PLAN)
    assert plan_text(plain) == plan_text(plain, include_allocation=False)
    assert "章节分值分布" not in plan_text(plain) and "出题约束" not in plan_text(plain)
    assert plan_block(plain, "report") != plan_block(plain, "extract")
    assert "章节分值分布" not in plan_block(plain, "report") and "出题约束" not in plan_block(plain, "extract")
    plan = _rules_plan(chapter_weights=[
        PlanChapterWeight(label="前六章", chapter_range="1-6", percent=50),
        PlanChapterWeight(label="其余章节", chapter_range="rest", percent=50),
    ])
    assert "章节分值分布：前六章（待绑定章节） 50%；其余章节 50%" in plan_text(plan)
    bound = plan.model_copy(update={"chapter_weights": [
        plan.chapter_weights[0].model_copy(update={"chapters": ["总论", "各论"]}), plan.chapter_weights[1]]})
    text = plan_text(bound, include_allocation=True)
    assert "前六章（总论、各论） 50%；其余章节 50%" in text
    assert "章节分值分布" not in plan_text(bound, include_allocation=False)
    constrained = _rules_plan(single_type_per_kp=True, min_per_chapter=1)
    assert "出题约束：同一知识点只出一种题型、每章至少 1 个考点" in plan_text(constrained)
    # 笔记/总复习/问答的 plan_block 不带分配规则，报告带
    for use in ("extract", "review", "qa", "qa_multi"):
        assert "章节分值分布" not in plan_block(constrained, use) and "出题约束" not in plan_block(constrained, use)
    assert "出题约束" in plan_block(constrained, "report")
    assert "章节分值分布" in plan_block(bound, "report")
    assert "章节分值分布" not in plan_fingerprint_text(bound)  # 默认 False：模式一不因改分布变脏
    assert "章节分值分布" in plan_fingerprint_text(bound, include_allocation=True)
    assert "章节分值分布" not in legacy_review_plan_block(bound)  # 旧兼容指纹不含新规则


def test_rest_group_and_effective_conditions():
    chapters = ["总论", "第一章", "第二章", "第三章", "第四章", "第五章", "第六章", "第七章"]
    plan = _rules_plan(chapter_weights=[
        PlanChapterWeight(label="前六章", chapter_range="1-6",
                          chapters=["总论", "第一章", "第二章", "第三章", "第四章", "第五章"], percent=50),
        PlanChapterWeight(label="其余章节", chapter_range="rest", percent=50),
    ])
    rules = allocation_rules(plan, chapters)
    assert rules.active and rules.groups
    assert rules.groups[0].chapters == ("总论", "第一章", "第二章", "第三章", "第四章", "第五章")
    assert rules.groups[1].chapters == ("第六章", "第七章")
    assert rules.cover_chapters and not rules.cover_required and not rules.exclusive
    # rest 动态吸收新章节
    grown = allocation_rules(plan, [*chapters, "第八章"])
    assert grown.groups[1].chapters == ("第六章", "第七章", "第八章")
    # 未绑定：不生效并给原因
    unbound = _rules_plan(chapter_weights=[PlanChapterWeight(label="前六章", chapter_range="1-6", percent=100)])
    rules = allocation_rules(unbound, chapters)
    assert not rules.active and "「前六章」尚未选择对应章节" in rules.reasons
    # 绑定的章名已不存在 → 视为未绑定并提示复核
    gone = _rules_plan(chapter_weights=[PlanChapterWeight(label="前六章", chapter_range="1-6", chapters=["总论", "已删章"],
                                                          percent=100)])
    rules = allocation_rules(gone, chapters)
    assert not rules.active and any("「前六章」有的章已经不在现在的分章里" in w and "复核" in w for w in rules.warnings)
    assert any("已删章" in reason and "核对章节归组" in reason for reason in rules.reasons)
    # 组里唯一绑定的章名也消失了：仍要列出缺失名，而不是笼统说未选择
    gone_only = _rules_plan(chapter_weights=[PlanChapterWeight(label="前六章", chapter_range="1-6",
                                                               chapters=["已删章"], percent=100)])
    rules = allocation_rules(gone_only, chapters)
    assert not rules.active and any("已删章" in reason for reason in rules.reasons)
    # 组间重叠
    overlap = _rules_plan(chapter_weights=[
        PlanChapterWeight(label="A", chapter_range="", chapters=["总论", "第一章"], percent=50),
        PlanChapterWeight(label="B", chapter_range="", chapters=["第一章", "第二章"], percent=50),
    ])
    rules = allocation_rules(overlap, chapters)
    assert not rules.active and any("多个组" in r for r in rules.reasons)
    # 百分比合计 / 大于 0
    bad_sum = _rules_plan(chapter_weights=[PlanChapterWeight(label="A", chapter_range="", chapters=["总论"], percent=80)])
    assert not allocation_rules(bad_sum, chapters).active
    zero = _rules_plan(chapter_weights=[
        PlanChapterWeight(label="A", chapter_range="", chapters=["总论"], percent=100),
        PlanChapterWeight(label="B", chapter_range="", chapters=["第一章"], percent=0),
    ])
    assert not allocation_rules(zero, chapters).active
    # M4：没有 rest 组且有章未分组 → 不生效
    partial = _rules_plan(chapter_weights=[
        PlanChapterWeight(label="前六章", chapter_range="", chapters=["总论", "第一章"], percent=100)])
    rules = allocation_rules(partial, chapters)
    assert not rules.active and "未分组" in rules.reasons[0] and "第3章《第二章》" in rules.reasons[0]
    # 最多一个 rest 组
    two_rest = _rules_plan(chapter_weights=[
        PlanChapterWeight(label="R1", chapter_range="rest", percent=50),
        PlanChapterWeight(label="R2", chapter_range="rest", percent=50)])
    assert not allocation_rules(two_rest, chapters).active


def test_exclusive_and_min_per_chapter_and_unconfirmed_rules_suspend():
    chapters = ["总论", "第一章"]
    only = _rules_plan(single_type_per_kp=True)
    rules = allocation_rules(only, chapters)
    assert rules.active and rules.exclusive and not rules.cover_chapters and rules.groups == ()
    minimum = _rules_plan(min_per_chapter=1)
    rules = allocation_rules(minimum, chapters)
    assert rules.active and rules.cover_chapters and rules.cover_required and not rules.exclusive
    # min_per_chapter 只支持 0/1：to_plan 超出按 1 存
    output = ExamPlanOutput.model_validate(PLAN_OUTPUT | {"min_per_chapter": 5})
    assert to_plan(output, None, []).min_per_chapter == 1
    # M3：方案有未确认修改时三项规则都不生效
    both = _rules_plan(single_type_per_kp=True, chapter_weights=only.chapter_weights)
    rules = allocation_rules(both, chapters, has_unconfirmed_edits=True)
    assert not rules.active and rules.reasons == ("改过以后还没点「存好」",)


def test_rule_only_change_does_not_stale_notes_but_is_unconfirmed_until_confirm(m1_env):
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        store = ExamPlanStore(library)
        store.save_draft(course, ExamPlan(exam_form="闭卷"), "m")
        course, _ = store.confirm(library.course_by_id(course.id))
    _run(m1_env)
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        store = ExamPlanStore(library)
        old = store.get(course).plan
        old_fp = store.get(course).confirmed_fingerprint
        assert notes_plan_fingerprint(library.lecture_by_id(m1_env.lecture_id)) == old_fp
        new = old.model_copy(update={"single_type_per_kp": True})
        store.save_edit(course, new)
        assert plan_has_unconfirmed_edits(library, course)
        # 确认（只改了规则）后：确认时 rebase，把按旧指纹整理的笔记跟着新指纹走，不把笔记判成按旧方案整理
        from lecture_analyzer.exam_plans import maybe_rebase_notes_on_allocation_change
        course, changed = store.confirm(library.course_by_id(course.id))
        assert changed and not plan_has_unconfirmed_edits(library, course)
        new_fp = store.get(course).confirmed_fingerprint
        assert maybe_rebase_notes_on_allocation_change(library, course, old, old_fp, new) == 1
        assert notes_plan_fingerprint(library.lecture_by_id(m1_env.lecture_id)) == new_fp
        assert stale_note_lectures(library, course) == []
        # 旧方案内容不可得（确认指纹被别的编辑覆盖）时不 rebase：保守
        assert maybe_rebase_notes_on_allocation_change(library, course, None, old_fp, new) == 0


def test_detect_allocation_suggestions_positive_and_negative_cases():
    def detect(text, kind="focus"):
        return detect_allocation_suggestions(ExamPlan(scope=[PlanScope(kind=kind, text=text)]))

    hits = detect("分值分布前六章出50%后面50%")
    [hit] = hits
    assert hit.kind == "distribution"
    assert [(w.label, w.chapter_range, w.percent) for w in hit.weights] == [("前6章", "1-6", 50), ("其余章节", "rest", 50)]
    exclusive = detect("同个知识点只可能出一种题目")
    assert [s.kind for s in exclusive] == ["exclusive"] and exclusive[0].single_type_per_kp
    assert [s.kind for s in detect("每个知识点只出一种题型")] == ["exclusive"]
    assert [s.kind for s in detect("同一考点仅考1种题型")] == ["exclusive"]
    [minimum] = detect("每章至少一道题")
    assert minimum.kind == "min_per_chapter" and minimum.min_per_chapter == 1
    assert [s.kind for s in detect("每章最少1题")] == ["min_per_chapter"]
    assert [s.kind for s in detect("分值分布前六章占50%、其余章节占50%")] == ["distribution"]
    assert [s.kind for s in detect("前3章出40%，后面50%")] == []  # 合计不是 100
    for text in ("未必只出一种题型", "每题只有一个答案", "前六章重点", "总评50%", "前六章占平时成绩50%", "知识点分布很广"):
        assert detect(text) == [], text
    assert detect("同个知识点只可能出一种题目", kind="exclude") == []  # 只扫 focus
    # 已结构化的字段非空时不再给建议
    plan = ExamPlan(scope=[PlanScope(kind="focus", text="同个知识点只可能出一种题目")], single_type_per_kp=True)
    assert detect_allocation_suggestions(plan) == []
    plan = ExamPlan(scope=[PlanScope(kind="focus", text="同个知识点只可能出一种题目")],
                    chapter_weights=[PlanChapterWeight(label="A", chapter_range="rest", percent=100)])
    assert [s.kind for s in detect_allocation_suggestions(plan)] == ["exclusive"]


def test_rules_form_save_validation_and_rest_computed(m1_env):
    """表单解析：保存分布 + 章节归组；rest 组余数由 computed 补齐、chapters 清空；非法输入返回表单错误。"""
    _run(m1_env)  # 建立课程记忆（章节：药理学总论）
    client = _client(m1_env)
    url = f"/courses/{m1_env.course_id}/exam-plan/save"
    form = _plan_form(
        cw_ref=["", ""], cw_name=["全部", ""], cw_range=["rest", ""], cw_percent=["", ""],
        single_type_per_kp="1", ch_name=["药理学总论"], ch_group=["全部"],
    )
    saved = _post(client, url, action="save", **form)
    assert saved.status_code == 303
    with Library(_db(m1_env)) as library:
        plan = ExamPlanStore(library).get(library.course_by_id(m1_env.course_id)).plan
    assert plan.single_type_per_kp and plan.min_per_chapter == 0
    [weight] = plan.chapter_weights
    assert (weight.label, weight.chapter_range, weight.percent, weight.chapters) == ("全部", "rest", 100, [])
    assert plan.chapter_weights[0].evidence.source == "user"

    # 分组名称非空、百分比 0–100、合计 100、最多一个 rest、章名存在、不重复提交
    bad_forms = [
        dict(cw_name=["A"], cw_range=["1-1"], cw_percent=["50"], ch_name=["药理学总论"], ch_group=["A"]),
        dict(cw_name=["A"], cw_range=[""], cw_percent=["101"]),
        dict(cw_name=[""], cw_range=["rest"], cw_percent=["100"]),
        dict(cw_name=["A", "A"], cw_range=["", ""], cw_percent=["50", "50"]),
        dict(cw_name=["A", "B"], cw_range=["rest", "rest"], cw_percent=["50", "50"]),
        dict(cw_name=["A"], cw_range=[""], cw_percent=["100"], ch_name=["不存在的章"], ch_group=["A"]),
        dict(cw_name=["A"], cw_range=[""], cw_percent=["100"], ch_name=["药理学总论", "药理学总论"],
             ch_group=["A", "A"]),
        dict(cw_name=["A"], cw_range=[""], cw_percent=["100"], ch_name=["药理学总论"], ch_group=["不存在"]),
    ]
    for bad in bad_forms:
        fields = _plan_form(**bad)
        assert _post(client, url, action="save", **fields).status_code == 400, bad

    # 已有章节绑定再次保存（不提交 ch_name）：课程已有章时拒绝，保留原绑定；显式提交章节行清空则解除绑定
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        store = ExamPlanStore(library)
        old = store.get(course).plan
        bound = old.model_copy(update={"chapter_weights": [old.chapter_weights[0].model_copy(
            update={"label": "前几章", "chapter_range": "1-1", "chapters": ["药理学总论"], "percent": 100})]})
        store.save_edit(course, bound)
    form2 = _plan_form(cw_ref=["0", ""], cw_name=["前几章", ""], cw_range=["1-1", ""], cw_percent=["100", ""])
    rejected = _post(client, url, action="save", **form2)
    assert rejected.status_code == 400 and "考点重新分过章了，刷新以后再选一遍" in rejected.text
    with Library(_db(m1_env)) as library:
        plan = ExamPlanStore(library).get(library.course_by_id(m1_env.course_id)).plan
    assert plan.chapter_weights[0].chapters == ["药理学总论"]
    form3 = _plan_form(cw_ref=["0", ""], cw_name=["前几章", ""], cw_range=["1-1", ""], cw_percent=["100", ""],
                       ch_name=["药理学总论"], ch_group=[""])
    unassigned = _post(client, url, action="save", **form3)
    assert unassigned.status_code == 400 and "还没有算进哪一行" in unassigned.text
    with Library(_db(m1_env)) as library:
        plan = ExamPlanStore(library).get(library.course_by_id(m1_env.course_id)).plan
    assert plan.chapter_weights[0].chapters == ["药理学总论"]


def test_plan_page_fill_rules_prefills_without_saving_and_shows_binding_table(m1_env):
    from lecture_analyzer.exam_plans import PlanChapterWeight
    _run(m1_env)
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        plan = ExamPlan(scope=[
            PlanScope(kind="focus", text="分值分布前六章出50%后面50%"),
            PlanScope(kind="focus", text="同个知识点只可能出一种题目"),
        ])
        ExamPlanStore(library).save_draft(course, plan, "m")
    client = _client(m1_env)
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert "老师的话里有 2 条能直接用来分配题目" in page
    assert f'href="/courses/{m1_env.course_id}?fill_rules=1#exam-plan">填进表格</a>' in page
    assert "各章占多少分？" in page and "药理学总论" in page
    assert 'name="cw_name" value="前6章"' not in page  # 未点填入规则：表单里没有建议
    filled = client.get(f"/courses/{m1_env.course_id}?fill_rules=1").text
    assert 'name="cw_name" value="前6章"' in filled
    assert 'value="1-6"' in filled and 'value="50"' in filled and 'name="cw_percent" value="50"' in filled
    assert 'data-points="' in filled and "其余各章" in filled  # 每一段有几个考点由脚本写出来
    assert 'name="single_type_per_kp" value="1" checked' in filled
    # GET 只预填表单，不写库，原 focus 文本保留
    with Library(_db(m1_env)) as library:
        stored = ExamPlanStore(library).get(library.course_by_id(m1_env.course_id)).plan
    assert stored.chapter_weights == [] and not stored.single_type_per_kp
    assert [s.text for s in stored.scope] == ["分值分布前六章出50%后面50%", "同个知识点只可能出一种题目"]


def test_plan_page_shows_unconfirmed_line_and_readonly_rules_and_binding_alert(m1_env):
    from lecture_analyzer.exam_plans import PlanChapterWeight
    _run(m1_env)
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        store = ExamPlanStore(library)
        plan = ExamPlan(exam_form="闭卷", single_type_per_kp=True, chapter_weights=[
            PlanChapterWeight(label="前几章", chapter_range="1-1", chapters=["药理学总论"], percent=100)])
        store.save_draft(course, plan, "m")
        course, _ = store.confirm(library.course_by_id(course.id))
    client = _client(m1_env)
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert "各章占多少分（在用）" in page and "<dt>出题规则（在用）</dt><dd>同一个考点只出一种题</dd>" in page
    assert "改过以后还没存好" not in page
    # 只保存一个规则修改：未确认 → 规则暂停生效并提示
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        stored = ExamPlanStore(library).get(course)
        ExamPlanStore(library).save_edit(course, stored.plan.model_copy(update={"min_per_chapter": 1}))
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert "改过以后还没存好" in page and "还没用上：改过以后还没点「存好」" in page


def test_reanalyze_preserves_bound_chapters(m1_env):
    from lecture_analyzer.pipeline.exam_plan import _preserve_chapter_bindings, analyze_exam_plan
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        old = ExamPlan(chapter_weights=[
            PlanChapterWeight(label="前几章", chapter_range="1-1", chapters=["药理学总论"], percent=50),
            PlanChapterWeight(label="其余章节", chapter_range="rest", percent=50),
        ])
        ExamPlanStore(library).save_draft(course, old, "m")
    output = PLAN_OUTPUT | {
        "chapter_weights": [
            {"label": "前几章", "chapter_range": "1-1", "percent": 50, "source": "user", "quote": "", "segment_ids": []},
            {"label": "其余章节", "chapter_range": "rest", "percent": 50, "source": "user", "quote": "",
             "segment_ids": []},
        ],
        "single_type_per_kp": True, "min_per_chapter": 0,
    }
    m1_env.routes["ExamPlanOutput"] = [json.dumps(output, ensure_ascii=False)]
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        result = analyze_exam_plan(m1_env.cfg, library, course, user_text="按说明分析")
    assert result.plan.chapter_weights[0].chapters == ["药理学总论"]
    assert result.plan.chapter_weights[1].chapters == []
    assert result.plan.single_type_per_kp
    # 组名/范围提示不同的新组不沿用旧绑定（模型重新分析的组 chapters 为空）
    changed = old.model_copy(update={"chapter_weights": [old.chapter_weights[0].model_copy(
        update={"label": "另一个组", "chapters": []})]})
    merged = _preserve_chapter_bindings(changed, old)
    assert merged.chapter_weights[0].chapters == []


def test_book_plan_payload_omits_default_new_keys():
    from lecture_analyzer.books import _plan_book_payload
    plain = ExamPlan.model_validate(COURSE3_PLAN)
    payload = _plan_book_payload(plain)
    assert "chapter_weights" not in payload and "single_type_per_kp" not in payload and "min_per_chapter" not in payload
    assert set(payload) == set(COURSE3_PLAN)
    with_rules = _rules_plan(single_type_per_kp=True, min_per_chapter=1,
                             chapter_weights=[PlanChapterWeight(label="全部", chapter_range="rest", percent=100)])
    payload = _plan_book_payload(with_rules)
    assert payload["single_type_per_kp"] is True and payload["min_per_chapter"] == 1 and payload["chapter_weights"]


# ---------- 修复轮 1：网页往返、章节绑定、精度、分组标识与旧文本范围 ----------


class _PlanFormParser:
    """从真实渲染的 HTML 里读取考试方案表单（含 input/select/textarea 与选中值）。"""

    def __init__(self) -> None:
        from html.parser import HTMLParser
        outer = self
        self.fields: dict[str, list[str]] = {}
        self._in_form = False
        self._select: str | None = None
        self._options: list[tuple[str, bool]] = []
        self._textarea: str | None = None
        self._buffer: list[str] = []

        class Parser(HTMLParser):
            def handle_starttag(self, tag, attrs):
                data = dict(attrs)
                if tag == "form":
                    outer._in_form = "plan-form" in (data.get("class") or "")
                    return
                if not outer._in_form:
                    return
                if tag == "input":
                    name = data.get("name")
                    if not name or name == "csrf":
                        return
                    kind = data.get("type", "text")
                    if kind in ("checkbox", "radio") and "checked" not in data:
                        return
                    outer.fields.setdefault(name, []).append(data.get("value", "1" if kind == "checkbox" else ""))
                elif tag == "select":
                    outer._select = data.get("name")
                    outer._options = []
                elif tag == "option" and outer._select:
                    outer._options.append((data.get("value", ""), "selected" in data))
                elif tag == "textarea":
                    outer._textarea = data.get("name")
                    outer._buffer = []

            def handle_data(self, text):
                if outer._in_form and outer._textarea:
                    outer._buffer.append(text)

            def handle_endtag(self, tag):
                if not outer._in_form:
                    return
                if tag == "form":
                    outer._in_form = False
                elif tag == "select" and outer._select:
                    selected = next((value for value, chosen in outer._options if chosen), None)
                    if selected is None and outer._options:
                        selected = outer._options[0][0]
                    outer.fields.setdefault(outer._select, []).append(selected or "")
                    outer._select = None
                    outer._options = []
                elif tag == "textarea" and outer._textarea:
                    outer.fields.setdefault(outer._textarea, []).append("".join(outer._buffer))
                    outer._textarea = None

        self._parser = Parser()

    def parse(self, html: str) -> dict[str, list[str]]:
        self._parser.feed(html)
        return self.fields


def _fields_from_context(context) -> dict[str, list[str]]:
    """按 plan_context 的预填表单生成与浏览器同名的字段（章节下拉用稳定行标识）。"""
    plan = context["exam_plan_form"]
    fields: dict[str, list[str]] = {
        "exam_form": [plan.exam_form],
        "duration_minutes": [str(plan.duration_minutes)],
        "total_points": [str(plan.total_points) if plan.total_points else ""],
        "qt_ref": [str(i) for i in range(len(plan.question_types))] + [""],
        "qt_name": [t.name for t in plan.question_types] + [""],
        "qt_key": [t.key for t in plan.question_types] + ["other"],
        "qt_count": [str(t.count) if t.count else "" for t in plan.question_types] + [""],
        "qt_points": [str(t.points_each) if t.points_each else "" for t in plan.question_types] + [""],
        "qt_total": [str(t.total_points) if t.total_points else "" for t in plan.question_types] + [""],
        "qt_note": [t.note for t in plan.question_types] + [""],
        "rule_ref": [str(i) for i in range(len(plan.answer_rules))] + [""],
        "rule_type": [r.question_type for r in plan.answer_rules] + [""],
        "rule_text": [r.text for r in plan.answer_rules] + [""],
        "scope_ref": [str(i) for i in range(len(plan.scope))] + [""],
        "scope_kind": [s.kind for s in plan.scope] + ["include"],
        "scope_text": [s.text for s in plan.scope] + [""],
        "comp_ref": [str(i) for i in range(len(plan.components))] + [""],
        "comp_name": [c.name for c in plan.components] + [""],
        "comp_percent": [str(c.percent) if c.percent else "" for c in plan.components] + [""],
        "cw_id": [f"r{i}" for i in range(len(plan.chapter_weights))],
        "cw_ref": [str(i) for i in range(len(plan.chapter_weights))],
        "cw_name": [w.label for w in plan.chapter_weights],
        "cw_range": [w.chapter_range for w in plan.chapter_weights],
        "cw_percent": [str(w.percent) if w.percent else "" for w in plan.chapter_weights],
    }
    if plan.single_type_per_kp:
        fields["single_type_per_kp"] = ["1"]
    if plan.min_per_chapter >= 1:
        fields["min_per_chapter"] = ["1"]
    label_to_id = {w.label: f"r{i}" for i, w in enumerate(plan.chapter_weights)}
    fields["ch_name"] = [row["name"] for row in context["exam_plan_chapters"]]
    fields["ch_group"] = [label_to_id.get(row["group"], "") for row in context["exam_plan_chapters"]]
    return fields


def test_web_plan_prefill_roundtrip_rebases_with_zero_share_plan(m1_env):
    """01：渲染预填表单 → 原样提交 → 确认 → 重读，只改规则不会让笔记变成按旧方案整理。"""
    from lecture_analyzer.web.exam_plan_page import plan_context

    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        store = ExamPlanStore(library)
        plan = ExamPlan(
            exam_form="闭卷",
            question_types=[
                PlanQuestionType(name="名词解释", key="term", count=0, points_each=0),
                PlanQuestionType(name="简答题", key="short", count=0, points_each=0),
            ],
            scope=[PlanScope(kind="focus", text="分值分布前六章出50%后面50%"),
                   PlanScope(kind="focus", text="同个知识点只可能出一种题目")],
        )
        store.save_draft(course, plan, "m")
        course, _ = store.confirm(library.course_by_id(course.id))
        old_fp = store.get(course).confirmed_fingerprint
    _run(m1_env)
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        assert notes_plan_fingerprint(library.lecture_by_id(m1_env.lecture_id)) == old_fp
        before = [lecture.seq for lecture in stale_note_lectures(library, course)]
        assert before == []
        context = plan_context(library, course, fill_rules=True)
        assert context["exam_plan_form"].chapter_weights  # 预填了建议规则
        assert context["exam_plan_form"].single_type_per_kp
    client = _client(m1_env)
    page = client.get(f"/courses/{m1_env.course_id}?fill_rules=1").text
    assert 'name="cw_name" value="前6章"' in page
    fields = _PlanFormParser().parse(page)
    assert fields.get("cw_name") and fields.get("single_type_per_kp") == ["1"]
    response = _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="confirm", **fields)
    assert response.status_code == 303
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        store = ExamPlanStore(library)
        stored = store.get(course)
        assert stored.plan.single_type_per_kp and stored.plan.chapter_weights
        assert [lecture.seq for lecture in stale_note_lectures(library, course)] == before
        assert notes_plan_fingerprint(library.lecture_by_id(m1_env.lecture_id)) == stored.confirmed_fingerprint
        assert stored.confirmed_fingerprint == stored.plan.fingerprint()
    # 再保存一次同一份预填表单（含未变规则）仍保持绑定
    with Library(_db(m1_env)) as library:
        context = plan_context(library, library.course_by_id(m1_env.course_id))
        again = _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="confirm",
                      **_fields_from_context(context))
    assert again.status_code == 303


def test_chapter_binding_preset_preserves_manual_choice_across_roundtrips(m1_env):
    """03：已有绑定不被范围提示抢走；连续原样确认、切换互斥、新增章后都保留人工选择。"""
    from lecture_analyzer.course import CourseSettings
    from lecture_analyzer.knowledge import CourseMemory, ResolvedIntegration, ResolvedKP
    from lecture_analyzer.web.exam_plan_page import plan_context
    from lecture_analyzer.web.forms import Form
    from lecture_analyzer.web.exam_plan_page import parse_plan

    library = Library(_db(m1_env))
    course = library.add_course("多章课", CourseSettings(subject="药理学"))
    memory = CourseMemory(library)
    chapters = [f"第{i}章" for i in range(1, 9)]
    lecture = library.add_lecture(course, 1, [m1_env.tmp_path / "1.wav"])
    library.save_notes(lecture.id, LectureNotes(
        title="t", outline=["o"], examples=[], homework=[], signals=[],
        knowledge_points=[{"name": f"知识点{i}", "summary_md": "要点", "slide_pages": [], "segment_ids": [i],
                           "minutes": 5} for i in range(1, 9)],
    ), "fake", "fake-model")
    memory.apply(course, lecture.id, ResolvedIntegration(
        kps=[ResolvedKP(note_index=i, key=i, is_new=True, name=f"知识点{i}", chapter=chapters[i - 1],
                        aliases=[], role="first", minutes=5) for i in range(1, 9)],
        signal_keys=[], references=[]))
    store = ExamPlanStore(library)
    plan = ExamPlan(exam_form="闭卷", chapter_weights=[
        PlanChapterWeight(label="前六章", chapter_range="1-6", chapters=chapters[:5], percent=50),
        PlanChapterWeight(label="其余章节", chapter_range="rest", percent=50),
    ])
    store.save_draft(course, plan, "m")
    course, _ = store.confirm(library.course_by_id(course.id))

    def current_plan():
        return ExamPlanStore(library).get(library.course_by_id(course.id)).plan

    context = plan_context(library, course)
    rows = {row["name"]: row["group"] for row in context["exam_plan_chapters"]}
    assert rows["第5章"] == "前六章" and rows["第6章"] == "其余章节"  # 范围提示 1-6 不抢走人工归入 rest 的第 6 章
    plan1 = parse_plan(Form(_fields_from_context(context)), current_plan(), chapters)
    assert plan1.chapter_weights[0].chapters == chapters[:5]
    store.save_edit(library.course_by_id(course.id), plan1)
    context2 = plan_context(library, course)
    plan2 = parse_plan(Form(_fields_from_context(context2)), current_plan(), chapters)
    assert plan2.chapter_weights[0].chapters == chapters[:5]
    # 单独切换互斥后再原样提交，绑定不变
    toggled = _fields_from_context(context2) | {"single_type_per_kp": ["1"]}
    plan3 = parse_plan(Form(toggled), current_plan(), chapters)
    assert plan3.single_type_per_kp and plan3.chapter_weights[0].chapters == chapters[:5]
    store.save_edit(library.course_by_id(course.id), plan3)
    # 新增第 9 章：已有绑定保持，新章进入 rest
    lecture2 = library.add_lecture(course, 2, [m1_env.tmp_path / "2.wav"])
    library.save_notes(lecture2.id, LectureNotes(
        title="t2", outline=["o"], examples=[], homework=[], signals=[],
        knowledge_points=[{"name": "知识点9", "summary_md": "要点", "slide_pages": [], "segment_ids": [1],
                           "minutes": 5}],
    ), "fake", "fake-model")
    memory.apply(course, lecture2.id, ResolvedIntegration(
        kps=[ResolvedKP(note_index=1, key=9, is_new=True, name="知识点9", chapter="第9章",
                        aliases=[], role="first", minutes=5)], signal_keys=[], references=[]))
    context3 = plan_context(library, course)
    rows3 = {row["name"]: row["group"] for row in context3["exam_plan_chapters"]}
    assert rows3["第5章"] == "前六章" and rows3["第6章"] == "其余章节" and rows3["第9章"] == "其余章节"
    plan4 = parse_plan(Form(_fields_from_context(context3)), current_plan(), chapters + ["第9章"])
    assert plan4.chapter_weights[0].chapters == chapters[:5]
    library.close()


def test_plan_percent_precision_normalized_and_rejected_inputs(m1_env):
    """06：百分比统一两位小数；超精度归一到同一数值，极小正数/超范围拒绝，持久化与求解同值。"""
    from lecture_analyzer.web.exam_plan_page import parse_plan
    from lecture_analyzer.web.forms import Form
    from lecture_analyzer.exam_plans import canonical_percent, percent_units

    _run(m1_env)
    client = _client(m1_env)
    url = f"/courses/{m1_env.course_id}/exam-plan/save"
    fields = _plan_form(
        cw_id=["r0", "r1"], cw_ref=["", ""], cw_name=["A", "B"], cw_range=["", ""],
        cw_percent=["49.999", "50.001"], ch_name=["药理学总论"], ch_group=["r0"],
    )
    assert _post(client, url, action="save", **fields).status_code == 303
    with Library(_db(m1_env)) as library:
        plan = ExamPlanStore(library).get(library.course_by_id(m1_env.course_id)).plan
    assert [w.percent for w in plan.chapter_weights] == [50.0, 50.0]
    assert sum(percent_units(w.percent) for w in plan.chapter_weights) == 10000
    assert canonical_percent(49.999) == 50.0 and canonical_percent(50.005) == 50.01
    assert PlanChapterWeight(label="A", percent=49.999).percent == 50.0
    for bad in ("1e-320", "101", "nan", "inf"):
        bad_fields = _plan_form(
            cw_id=["r0", "r1"], cw_ref=["", ""], cw_name=["A", "B"], cw_range=["", ""],
            cw_percent=[bad, "100" if bad == "1e-320" else "50"],
            ch_name=["药理学总论"], ch_group=["r0"],
        )
        assert _post(client, url, action="save", **bad_fields).status_code == 400, bad
    good = _plan_form(
        cw_id=["r0", "r1"], cw_ref=["", ""], cw_name=["A", "B"], cw_range=["", ""],
        cw_percent=["33.33", "66.67"], ch_name=["药理学总论"], ch_group=["r0"],
    )
    assert _post(client, url, action="save", **good).status_code == 303
    with Library(_db(m1_env)) as library:
        plan = ExamPlanStore(library).get(library.course_by_id(m1_env.course_id)).plan
    assert [w.percent for w in plan.chapter_weights] == [33.33, 66.67]


def test_plan_group_row_ids_rename_add_delete_in_one_request(m1_env):
    """16：分组改名、同请求新增并绑定、删除后改归 rest 都按稳定行标识解析。"""
    _run(m1_env)
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        store = ExamPlanStore(library)
        plan = ExamPlan(exam_form="闭卷", chapter_weights=[
            PlanChapterWeight(label="前6章", chapter_range="1-1", chapters=["药理学总论"], percent=50),
            PlanChapterWeight(label="其余章节", chapter_range="rest", percent=50),
        ])
        store.save_draft(course, plan, "m")
        store.confirm(library.course_by_id(course.id))
    client = _client(m1_env)
    url = f"/courses/{m1_env.course_id}/exam-plan/save"
    # 重命名 r0 + 把章节绑定到 r0；同请求一次保存
    rename = _plan_form(
        cw_id=["r0", "r1"], cw_ref=["0", "1"], cw_name=["总论", "其余章节"], cw_range=["1-1", "rest"],
        cw_percent=["50", "50"], ch_name=["药理学总论"], ch_group=["r0"],
    )
    assert _post(client, url, action="save", **rename).status_code == 303
    with Library(_db(m1_env)) as library:
        saved = ExamPlanStore(library).get(library.course_by_id(m1_env.course_id)).plan
    assert [w.label for w in saved.chapter_weights] == ["总论", "其余章节"]
    assert saved.chapter_weights[0].chapters == ["药理学总论"]
    # 新增 n0 并绑定章节；r0 删除，原章节改归 rest
    add = _plan_form(
        cw_id=["r1", "n0"], cw_ref=["1", ""], cw_name=["其余章节", "新组"], cw_range=["rest", ""],
        cw_percent=["40", "60"], ch_name=["药理学总论"], ch_group=["n0"],
    )
    assert _post(client, url, action="save", **add).status_code == 303
    with Library(_db(m1_env)) as library:
        saved = ExamPlanStore(library).get(library.course_by_id(m1_env.course_id)).plan
    assert [w.label for w in saved.chapter_weights] == ["其余章节", "新组"]
    assert saved.chapter_weights[1].chapters == ["药理学总论"]
    # 删除新组后把章节改归 rest（r1）
    delete = _plan_form(
        cw_id=["r1"], cw_ref=["1"], cw_name=["其余章节"], cw_range=["rest"], cw_percent=["100"],
        ch_name=["药理学总论"], ch_group=["r1"],
    )
    assert _post(client, url, action="save", **delete).status_code == 303
    with Library(_db(m1_env)) as library:
        saved = ExamPlanStore(library).get(library.course_by_id(m1_env.course_id)).plan
    assert [w.label for w in saved.chapter_weights] == ["其余章节"] and saved.chapter_weights[0].chapters == []


def test_old_text_range_rejects_zero_and_leading_zero_and_bad_refs(m1_env):
    """19：范围正则不接受前 0 章/前导零；超长/非十进制行引用返回 400。"""
    assert detect_allocation_suggestions(ExamPlan(scope=[PlanScope(kind="focus", text="前0章50%后面50%")])) == []
    assert detect_allocation_suggestions(ExamPlan(scope=[PlanScope(kind="focus", text="前06章50%后面50%")])) == []
    _run(m1_env)
    client = _client(m1_env)
    url = f"/courses/{m1_env.course_id}/exam-plan/save"
    for ref in ("9" * 4301, "１２", "²"):
        bad = _plan_form(cw_ref=[ref], cw_id=["r0"], cw_name=["A"], cw_range=[""], cw_percent=["100"],
                         ch_name=["药理学总论"], ch_group=["r0"])
        assert _post(client, url, action="save", **bad).status_code == 400, ref[:10]
    # 正常保存不受影响
    good = _plan_form(cw_ref=[""], cw_id=["r0"], cw_name=["A"], cw_range=["1-1"], cw_percent=["100"],
                      ch_name=["药理学总论"], ch_group=["r0"])
    assert _post(client, url, action="save", **good).status_code == 303


# ---------- 修复轮 2：旧文本越界、模型越界、开放范围、章节复核与稳定行缺失 ----------


def test_old_text_over_100_percent_is_skipped_and_course_page_stays_200(m1_env):
    plan = ExamPlan(exam_form="闭卷", scope=[
        PlanScope(kind="focus", text="前六章出150%后面50%"),
        PlanScope(kind="focus", text="前六章出60%后面400%"),
    ])
    assert detect_allocation_suggestions(plan) == []
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        store = ExamPlanStore(library)
        store.save_draft(course, plan, "m")
        course, _ = store.confirm(library.course_by_id(course.id))
    client = _client(m1_env)
    for suffix in ("", "?fill_rules=1"):
        response = client.get(f"/courses/{m1_env.course_id}{suffix}")
        assert response.status_code == 200
    from lecture_analyzer.web.exam_plan_page import plan_context
    with Library(_db(m1_env)) as library:
        context = plan_context(library, library.course_by_id(m1_env.course_id))
    assert context["exam_plan_suggestions"] == []


def test_model_percent_over_100_or_nonfinite_degrades_without_failing_analysis(m1_env):
    from lecture_analyzer.pipeline.exam_plan import analyze_exam_plan
    output = PLAN_OUTPUT | {
        "chapter_weights": [
            {"label": "前六章", "chapter_range": "1-6", "percent": 120, "source": "user", "quote": "前六章120",
             "segment_ids": []},
            {"label": "其余章节", "chapter_range": "rest", "percent": 80, "source": "user", "quote": "",
             "segment_ids": []},
        ],
    }
    for value in (120, 100.004, float("nan"), float("inf")):
        payload = json.loads(json.dumps(output))
        payload["chapter_weights"][0]["percent"] = value
        out = ExamPlanOutput.model_validate(payload)
        plan = to_plan(out, None, [])
        assert plan.chapter_weights[0].percent == 0.0
        assert plan.chapter_weights[0].label == "前六章" and plan.chapter_weights[0].chapter_range == "1-6"
    with Library(_db(m1_env)) as library:
        for value in (120, float("nan"), float("inf")):
            payload = json.loads(json.dumps(output))
            payload["chapter_weights"][0]["percent"] = value
            m1_env.routes["ExamPlanOutput"] = [json.dumps(payload, ensure_ascii=False)]
            course = library.course_by_id(m1_env.course_id)
            result = analyze_exam_plan(m1_env.cfg, library, course, user_text="前六章占120分，总分200")
            assert result.plan.chapter_weights[0].percent == 0.0
            stored = ExamPlanStore(library).get(library.course_by_id(course.id))
            assert stored is not None and stored.plan.chapter_weights[0].percent == 0.0
        rules = allocation_rules(stored.plan, ["药理学总论"])
        assert not rules.active and "占比无效" in "；".join(rules.reasons)


def test_range_hint_open_interval_and_preset_ranges(tmp_path):
    from lecture_analyzer.web.exam_plan_page import _range_indices, plan_context
    assert _range_indices("1-6", 11) == [1, 2, 3, 4, 5, 6]
    assert _range_indices("7-", 11) == [7, 8, 9, 10, 11]
    assert _range_indices("3", 11) == [3]
    assert _range_indices("rest", 11) == []
    assert _range_indices("0-6", 11) == [] and _range_indices("06", 11) == [] and _range_indices("0", 11) == []
    from .test_review_types import _chapter_course, _confirm
    library, course, _memory, _ = _chapter_course(tmp_path, [
        (index, f"点{index}", f"第{index}章", ["简答题"]) for index in range(1, 12)
    ])
    plan = ExamPlan(exam_form="闭卷", chapter_weights=[
        PlanChapterWeight(label="前六章", chapter_range="1-6", percent=50),
        PlanChapterWeight(label="第七章起", chapter_range="7-", percent=50),
    ])
    course = _confirm(library, course, plan)
    context = plan_context(library, course)
    by_chapter = {row["name"]: row["group"] for row in context["exam_plan_chapters"]}
    assert [by_chapter[f"第{index}章"] for index in range(1, 7)] == ["前六章"] * 6
    assert [by_chapter[f"第{index}章"] for index in range(7, 12)] == ["第七章起"] * 5


def test_renamed_chapter_is_not_preselected_into_rest_and_requires_explicit_choice(tmp_path, m1_env):
    from lecture_analyzer.config import AppConfig, PathsConfig
    from lecture_analyzer.web.exam_plan_page import plan_context
    from .test_review_types import _chapter_course, _confirm
    library, course, memory, _ = _chapter_course(tmp_path, [
        (1, "甲", "第一章", ["简答题"]), (2, "乙", "第二章", ["简答题"]), (3, "丙", "第三章", ["简答题"]),
    ])
    plan = ExamPlan(exam_form="闭卷", chapter_weights=[
        PlanChapterWeight(label="前两章", chapter_range="1-2", chapters=["第一章", "第二章"], percent=50),
        PlanChapterWeight(label="其余章节", chapter_range="rest", percent=50),
    ], single_type_per_kp=True)
    course = _confirm(library, course, plan)
    memory.conn.execute("UPDATE knowledge_point SET chapter = ? WHERE course_id = ? AND key = 2",
                        ("第二章（新版）", course.id))
    memory.conn.commit()
    course = library.course_by_id(course.id)
    context = plan_context(library, course)
    rows = {row["name"]: row["group"] for row in context["exam_plan_chapters"]}
    assert rows["第二章（新版）"] == "" and rows["第一章"] == "前两章"
    assert "第二章" in context["exam_plan_chapter_warning"] and "已经不在" in context["exam_plan_chapter_warning"]
    cfg = m1_env.cfg.model_copy(update={"root": tmp_path, "paths": PathsConfig(data_dir=tmp_path)})
    client = TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)
    page = client.get(f"/courses/{course.id}").text
    assert "<option value=\"\">选一章</option>" in page and "这几章已经不在考点的分章里" in page and "第二章" in page
    fields = _fields_from_context(context)
    bad = _post(client, f"/courses/{course.id}/exam-plan/save", action="confirm", **fields)
    assert bad.status_code == 400
    assert "还没有算进哪一行" in bad.text and "第二章（新版）" in bad.text
    assert "r0" not in bad.text and "n0" not in bad.text
    # 用户显式把未归组的章选进其余章节后才能保存，绑定和规则生效
    fixed = {key: list(value) for key, value in fields.items()}
    fixed["ch_group"] = ["r0" if name == "第一章" else "r1" for name in fixed["ch_name"]]
    ok = _post(client, f"/courses/{course.id}/exam-plan/save", action="confirm", **fixed)
    assert ok.status_code == 303
    with Library(tmp_path / DB) as fetched:
        saved = ExamPlanStore(fetched).get(fetched.course_by_id(course.id)).plan
        rules = allocation_rules(saved, ["第一章", "第二章（新版）", "第三章"])
        assert rules.active and rules.groups[0].chapters == ("第一章",)
        assert rules.groups[1].chapters == ("第二章（新版）", "第三章")


def test_removed_group_or_unfilled_new_row_returns_readable_error_without_internal_ids(tmp_path, m1_env):
    from lecture_analyzer.config import AppConfig, PathsConfig
    from lecture_analyzer.web.exam_plan_page import plan_context
    from .test_review_types import _chapter_course, _confirm
    library, course, _memory, _ = _chapter_course(tmp_path, [
        (1, "甲", "第一章", ["简答题"]), (2, "乙", "第二章", ["简答题"]),
    ])
    plan = ExamPlan(exam_form="闭卷", chapter_weights=[
        PlanChapterWeight(label="前六章", chapter_range="1-1", chapters=["第一章"], percent=50),
        PlanChapterWeight(label="其余章节", chapter_range="rest", percent=50),
    ])
    course = _confirm(library, course, plan)
    context = plan_context(library, course)
    cfg = m1_env.cfg.model_copy(update={"root": tmp_path, "paths": PathsConfig(data_dir=tmp_path)})
    client = TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)
    page = client.get(f"/courses/{course.id}").text
    assert client.get(f"/courses/{course.id}").status_code == 200
    script = (REPO_ROOT / "src/lecture_analyzer/web/static/lesson.js").read_text(encoding="utf-8")
    # 删掉一段、改了一段以后，每一章算在哪一段由脚本按现在选的重算，不会留着指向删掉的那一段
    assert 'if (li.matches("[data-span]")) weights.change();' in script and 'owner.value = row ? get(row, "id").value : wanted ?' in script
    fields = _fields_from_context(context)
    # 删除 r0 整行字段，但章节下拉仍指向 r0
    deleted = {key: list(value) for key, value in fields.items()}
    for key in ("cw_id", "cw_ref", "cw_name", "cw_range", "cw_percent"):
        deleted[key] = deleted[key][1:]
    bad = _post(client, f"/courses/{course.id}/exam-plan/save", action="save", **deleted)
    assert bad.status_code == 400
    assert "第1章《第一章》原来在的那一行删掉了" in bad.text
    assert "r0" not in bad.text and "n0" not in bad.text
    # 选了未填写的空白新行 n0
    blank = {key: list(value) for key, value in fields.items()}
    blank["ch_group"] = ["r0", "n0"]
    bad = _post(client, f"/courses/{course.id}/exam-plan/save", action="save", **blank)
    assert bad.status_code == 400
    assert "第2章《第二章》原来在的那一行删掉了" in bad.text
    assert "n0" not in bad.text


def test_exam_plan_int_fields_reject_unicode_digits_and_huge_numbers(m1_env):
    client = _client(m1_env)
    for value in ("²", "١", "1" * 4301):
        for path, label in ((f"/courses/{m1_env.course_id}/exam-plan/renotes", "讲的编号"),
                            (f"/courses/{m1_env.course_id}/exam-plan/analyze", "来源讲")):
            response = _post(client, path, lecture=value)
            assert response.status_code == 400, (path, value[:5], response.status_code)
            assert f"{label}必须是正整数" in response.text


# ---------- 修复轮 3：A、B、G ----------


def test_renamed_chapter_requires_explicit_group_even_when_group_name_or_percent_changes(tmp_path, m1_env):
    """A：复核依据来自保存前方案+当前章节；改名/改比例/改范围/删行不能替代显式归组；整套删除可保存。"""
    from lecture_analyzer.config import AppConfig, PathsConfig
    from lecture_analyzer.web.exam_plan_page import plan_context
    from .test_review_types import _chapter_course, _confirm

    library, course, memory, _ = _chapter_course(tmp_path, [
        (1, "甲", "第一章", ["简答题"]), (2, "乙", "第二章", ["简答题"]), (3, "丙", "第三章", ["简答题"]),
    ])
    plan = ExamPlan(exam_form="闭卷", chapter_weights=[
        PlanChapterWeight(label="前两章", chapter_range="1-2", chapters=["第一章", "第二章"], percent=50),
        PlanChapterWeight(label="其余章节", chapter_range="rest", percent=50),
    ], single_type_per_kp=True)
    course = _confirm(library, course, plan)
    memory.conn.execute("UPDATE knowledge_point SET chapter = ? WHERE course_id = ? AND key = 2",
                        ("第二章（新版）", course.id))
    memory.conn.commit()
    course = library.course_by_id(course.id)
    context = plan_context(library, course)
    fields = _fields_from_context(context)
    cfg = m1_env.cfg.model_copy(update={"root": tmp_path, "paths": PathsConfig(data_dir=tmp_path)})
    client = TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)
    store = ExamPlanStore(library)
    before = store.get(course).plan.model_dump_json()

    def rejected(changed):
        response = _post(client, f"/courses/{course.id}/exam-plan/save", action="confirm", **changed)
        assert response.status_code == 400, response.text
        assert "第二章（新版）" in response.text and "还没有算进哪一行" in response.text
        assert store.get(course).plan.model_dump_json() == before

    renamed = {key: list(value) for key, value in fields.items()}
    renamed["cw_name"][0] = "总论"
    rejected(renamed)
    repriced = {key: list(value) for key, value in fields.items()}
    repriced["cw_percent"] = ["60", "40"]
    rejected(repriced)
    reranged = {key: list(value) for key, value in fields.items()}
    reranged["cw_range"][0] = "1-3"
    rejected(reranged)

    fixed = {key: list(value) for key, value in fields.items()}
    fixed["cw_name"][0] = "总论"
    fixed["ch_group"] = ["r0" if name in ("第一章", "第二章（新版）") else "r1" for name in fixed["ch_name"]]
    response = _post(client, f"/courses/{course.id}/exam-plan/save", action="confirm", **fixed)
    assert response.status_code == 303, response.text
    saved = store.get(library.course_by_id(course.id)).plan
    rules = allocation_rules(saved, ["第一章", "第二章（新版）", "第三章"])
    assert rules.active and rules.exclusive
    assert rules.groups[0].chapters == ("第一章", "第二章（新版）")
    assert rules.groups[1].chapters == ("第三章",)

    # 整套分布删除时允许保存（两个分组行都删掉，即使旧下拉值仍残留在本次提交里）
    removed = {key: list(value) for key, value in fields.items()}
    for key in ("cw_id", "cw_ref", "cw_name", "cw_range", "cw_percent"):
        removed.pop(key, None)
    removed.pop("single_type_per_kp", None)
    response = _post(client, f"/courses/{course.id}/exam-plan/save", action="confirm", **removed)
    assert response.status_code == 303, response.text
    final = store.get(library.course_by_id(course.id)).plan
    assert final.chapter_weights == [] and not final.single_type_per_kp


def test_model_invalid_percent_recorded_and_not_autofilled(m1_env):
    """B：模型无效占比记录原因、不补余数、落库/确认后仍保留；表单填合法值后清空；空字段不进入 JSON/提示。"""
    from lecture_analyzer.books import _plan_book_payload
    from lecture_analyzer.pipeline.exam_plan import analyze_exam_plan, to_plan
    from lecture_analyzer.web.exam_plan_page import plan_context
    from lecture_analyzer.exam_plans import plan_text

    def model_output(ordinary, rest):
        return PLAN_OUTPUT | {"chapter_weights": [
            {"label": "前六章", "chapter_range": "1-6", "percent": ordinary, "source": "user", "quote": "前六章",
             "segment_ids": []},
            {"label": "其余章节", "chapter_range": "rest", "percent": rest, "source": "user", "quote": "后面",
             "segment_ids": []},
        ]}

    for value in (120, 100.004, float("nan"), float("inf"), -10):
        for invalid_rest in (False, True):
            ordinary, rest = (60, value) if invalid_rest else (value, 60)
            out = ExamPlanOutput.model_validate(model_output(ordinary, rest))
            plan = to_plan(out, None, [])
            target = plan.chapter_weights[1 if invalid_rest else 0]
            assert target.percent == 0.0 and target.percent_error
            computed = plan.computed()
            target2 = computed.chapter_weights[1 if invalid_rest else 0]
            assert target2.percent == 0.0 and target2.percent_error == target.percent_error
            if invalid_rest:
                assert computed.chapter_weights[0].percent == 60.0
                assert computed.chapter_weights[1].percent != 40.0
    # 真正省略的 rest（percent=0 且无错误）继续补余数
    omitted = to_plan(ExamPlanOutput.model_validate(model_output(60, 0)), None, []).computed()
    assert omitted.chapter_weights[1].percent == 40.0 and omitted.chapter_weights[1].percent_error == ""

    payload = model_output(60, 120)
    m1_env.routes["ExamPlanOutput"] = [json.dumps(payload, ensure_ascii=False)]
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        analyze_exam_plan(m1_env.cfg, library, course, user_text="前六章和后面各50%")
        store = ExamPlanStore(library)
        stored = store.get(library.course_by_id(course.id))
        assert stored.plan.chapter_weights[1].percent == 0.0
        assert "120" in stored.plan.chapter_weights[1].percent_error
        course, _ = store.confirm(library.course_by_id(course.id))
        reread = store.get(course).plan
        assert reread.chapter_weights[1].percent == 0.0 and "120" in reread.chapter_weights[1].percent_error
        rules = allocation_rules(reread, ["药理学总论"])
        assert not rules.active and any("模型给出的占比无效：120" in r for r in rules.reasons)
        assert "percent_error" not in plan_text(reread)
        assert "percent_error" not in plan_block(reread, "report")
        context = plan_context(library, course)
    client = _client(m1_env)
    fields = _fields_from_context(context)
    fields["cw_percent"] = ["60", "40"]
    response = _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="save", **fields)
    assert response.status_code == 303, response.text
    with Library(_db(m1_env)) as library:
        fixed = ExamPlanStore(library).get(library.course_by_id(m1_env.course_id)).plan
        assert [w.percent for w in fixed.chapter_weights] == [60.0, 40.0]
        assert all(w.percent_error == "" for w in fixed.chapter_weights)
        data = _plan_book_payload(fixed)
        assert all("percent_error" not in weight for weight in data["chapter_weights"])


def test_exam_plan_markdown_and_page_state_follow_confirm_save_confirm_skip_delete(tmp_path, m1_env):
    """G：只保存/跳过/待确认的状态声明与导出一致；无规则只保存内容与 v0.9.0 相同；无规则 JSON 结构不变。"""
    from lecture_analyzer.books import export_course
    from lecture_analyzer.config import AppConfig, PathsConfig
    from lecture_analyzer.exam_plans import plan_text
    from .test_review_types import _chapter_course, _confirm, _rule_plan

    library, course, _memory, _ = _chapter_course(tmp_path, [
        (1, "甲", "第一章", ["简答题"]), (2, "乙", "第二章", ["简答题"]),
    ])
    plan = _rule_plan(exclusive=True)
    course = _confirm(library, course, plan)
    store = ExamPlanStore(library)
    cfg = AppConfig(root=tmp_path, paths=PathsConfig(data_dir=tmp_path))
    client = TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)
    out = tmp_path / "data"
    md_path = out / "books" / "药理学" / "考试方案.md"

    def exported():
        export_course(library, out, course)
        return md_path.read_text(encoding="utf-8")

    text = exported()
    assert "考试方案（已确认）" in text.splitlines()[0] and "尚未确认，暂停执行" not in text
    page = client.get(f"/courses/{course.id}").text
    assert "各章的分数在用" in page

    # 只保存 60/40：文件标题不再写已确认，规则处标暂停执行；页面不宣称生效
    edited = plan.model_copy(update={"chapter_weights": [
        PlanChapterWeight(label="第一章组", chapter_range="1-1", chapters=["第一章"], percent=60),
        PlanChapterWeight(label="第二章组", chapter_range="2-2", chapters=["第二章"], percent=40),
    ]})
    store.save_edit(course, edited)
    text = exported()
    first_line = text.splitlines()[0]
    assert "已确认" not in first_line and "尚未确认，暂停执行" in text
    assert "章节分值分布：第一章组（第一章） 60%；第二章组（第二章） 40%（尚未确认，暂停执行）" in text
    assert "各章的分数在用" not in client.get(f"/courses/{course.id}").text

    # 再确认：恢复已确认、无暂停说明
    course, _ = store.confirm(course)
    text = exported()
    assert "考试方案（已确认）" in text.splitlines()[0] and "尚未确认，暂停执行" not in text
    assert "各章的分数在用" in client.get(f"/courses/{course.id}").text

    # 待确认草稿状态不显示生效
    library.update_course(course.id, exam_plan="draft")
    assert "各章的分数在用" not in client.get(f"/courses/{course.id}").text
    library.update_course(course.id, exam_plan="confirmed")

    # 跳过：编辑区也不显示生效
    response = _post(client, f"/courses/{course.id}/exam-plan/skip")
    assert response.status_code == 303
    course = library.course_by_id(course.id)
    page = client.get(f"/courses/{course.id}").text
    assert "各章的分数在用" not in page
    assert "已确认" not in exported().splitlines()[0]

    # 删除全部分组并取消勾选：无规则状态，导出无规则行，JSON 不新增诊断键
    plain = ExamPlan(exam_form="闭卷", question_types=plan.question_types)
    store.save_edit(library.course_by_id(course.id), plain)
    course, _ = store.confirm(library.course_by_id(course.id))
    export_course(library, out, course)
    text = md_path.read_text(encoding="utf-8")
    assert "章节分值分布" not in text and "出题约束" not in text
    assert "各章的分数在用" not in client.get(f"/courses/{course.id}").text
    book = json.loads((out / "books" / "药理学" / "book.json").read_text(encoding="utf-8"))
    assert "review_allocation" not in book and "review_rule_reasons" not in book

    # 无规则只保存基础字段：考试方案.md 与 v0.9.0 的渲染完全相同
    store.save_edit(library.course_by_id(course.id), plain.model_copy(update={"exam_form": "开卷"}))
    export_course(library, out, library.course_by_id(course.id))
    stored_plan = store.get(library.course_by_id(course.id)).plan
    expected = f"# 药理学 · 考试方案（已确认）\n\n{plan_text(stored_plan) or '（没有内容）'}\n"
    assert md_path.read_text(encoding="utf-8") == expected


def test_stale_no_chapter_form_rejected_after_chapters_recover_and_empty_course_allowed(tmp_path):
    """P1：无章节旧页面不能覆盖恢复后的绑定；整套删除与当前无章节可保存。"""
    from lecture_analyzer.config import AppConfig, PathsConfig
    from lecture_analyzer.knowledge import ResolvedIntegration, ResolvedKP
    from lecture_analyzer.web.exam_plan_page import plan_context
    from .test_review_types import _chapter_course, _confirm

    library, course, memory, _ = _chapter_course(tmp_path, [
        (1, "甲", "第一章", ["简答题"]), (2, "乙", "第二章", ["简答题"]),
        (3, "丙", "第三章", ["简答题"]),
    ])
    lecture = library.lectures(course)[0]
    plan = ExamPlan(exam_form="闭卷", question_types=[], chapter_weights=[
        PlanChapterWeight(label="首组", chapter_range="1-1", chapters=["第一章"], percent=50),
        PlanChapterWeight(label="过渡组", chapter_range="2-2", chapters=["第二章"], percent=10),
        PlanChapterWeight(label="其余章节", chapter_range="rest", percent=40),
    ])
    course = _confirm(library, course, plan)
    cfg = AppConfig(root=tmp_path, paths=PathsConfig(data_dir=tmp_path))
    client = TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)

    def snapshot():
        return (dict(library.conn.execute("SELECT * FROM exam_plan WHERE course_id=?",
                                          (course.id,)).fetchone()),
                library.course_by_id(course.id).exam_plan)

    # 真实的无章节页面：课程记忆清空后页面没有 ch_name / ch_group 字段
    memory.reset(course.id)
    assert plan_context(library, course)["exam_plan_chapters"] == []
    old_fields = _PlanFormParser().parse(client.get(f"/courses/{course.id}").text)
    assert "ch_name" not in old_fields and "ch_group" not in old_fields
    assert old_fields["cw_name"][:3] == ["首组", "过渡组", "其余章节"]
    # 恢复课程章节并改名第二章：当前课程又有章，旧绑定与旧无章节页面都过期
    memory.apply(course, lecture.id, ResolvedIntegration(
        kps=[
            ResolvedKP(note_index=1, key=1, is_new=True, name="甲", chapter="第一章", aliases=[],
                       role="first", minutes=5),
            ResolvedKP(note_index=2, key=2, is_new=True, name="乙改名", chapter="第二章（新版）", aliases=[],
                       role="first", minutes=5),
            ResolvedKP(note_index=3, key=3, is_new=True, name="丙", chapter="第三章", aliases=[],
                       role="first", minutes=5),
        ], signal_keys=[], references=[]))
    # 原样提交无章节旧表单：只改组名 / 只改比例 / 删除过渡组改 rest，均拒绝且库不变
    variants = []
    renamed = {key: list(values) for key, values in old_fields.items()}
    renamed["cw_name"][0] = "总论"
    variants.append(renamed)
    reweighted = {key: list(values) for key, values in old_fields.items()}
    reweighted["cw_percent"] = ["60", "10", "30"]
    variants.append(reweighted)
    deleted = {key: list(values) for key, values in old_fields.items()}
    for key in ("cw_id", "cw_ref", "cw_name", "cw_range", "cw_percent"):
        if key in deleted:
            del deleted[key][1]
    deleted["cw_percent"][1] = "50"
    variants.append(deleted)
    for fields in variants:
        before = snapshot()
        response = _post(client, f"/courses/{course.id}/exam-plan/save", action="save", **fields)
        assert response.status_code == 400, response.text
        assert "考点重新分过章了，刷新以后再选一遍" in response.text
        assert snapshot() == before

    # 整套删除分布可保存
    removed = {key: list(values) for key, values in old_fields.items()
               if not key.startswith("cw_")}
    response = _post(client, f"/courses/{course.id}/exam-plan/save", action="save", **removed)
    assert response.status_code == 303, response.text
    assert ExamPlanStore(library).get(library.course_by_id(course.id)).plan.chapter_weights == []

    # 另一门没有任何绑定、且确实还没有任何章节的课程：仍可保存分组
    empty = tmp_path / "empty_course"
    empty.mkdir()
    library2, course2, memory2, _ = _chapter_course(empty, [
        (1, "甲", "第一章", ["简答题"]), (2, "乙", "第二章", ["简答题"]),
    ])
    plan2 = ExamPlan(exam_form="闭卷", question_types=[], chapter_weights=[
        PlanChapterWeight(label="首组", chapter_range="1-1", chapters=[], percent=50),
        PlanChapterWeight(label="其余章节", chapter_range="rest", percent=50),
    ])
    course2 = _confirm(library2, course2, plan2)
    memory2.reset(course2.id)
    cfg2 = AppConfig(root=empty, paths=PathsConfig(data_dir=empty))
    client2 = TestClient(create_app(cfg2), base_url=BASE, follow_redirects=False)
    fields2 = _PlanFormParser().parse(client2.get(f"/courses/{course2.id}").text)
    assert "ch_name" not in fields2 and "ch_group" not in fields2
    response = _post(client2, f"/courses/{course2.id}/exam-plan/save", action="save", **fields2)
    assert response.status_code == 303, response.text
    saved2 = ExamPlanStore(library2).get(library2.course_by_id(course2.id)).plan
    assert len(saved2.chapter_weights) == 2
    library.close()
    library2.close()


def test_tiny_nonzero_percent_not_omitted_and_raw_error_precision(m1_env):
    """P3/T3：0 < 原值且舍入为 0 不当作省略；原值 0/留空仍补余数；异常原值保留可还原字符串。"""
    from lecture_analyzer.pipeline.exam_plan import to_plan
    from lecture_analyzer.web.exam_plan_page import plan_context

    def output(ordinary, rest):
        return ExamPlanOutput.model_validate(PLAN_OUTPUT | {"chapter_weights": [
            {"label": "前六章", "chapter_range": "1-6", "percent": ordinary, "source": "user", "quote": "前六章",
             "segment_ids": []},
            {"label": "其余章节", "chapter_range": "rest", "percent": rest, "source": "user", "quote": "后面",
             "segment_ids": []},
        ]})

    for value, should_error, expected in ((0.001, True, 0.0), (0.004, True, 0.0), (0.005, False, 0.01),
                                           (0.1, False, 0.1)):
        for rest_side in (False, True):
            ordinary, rest = (60, value) if rest_side else (value, 60)
            plan = to_plan(output(ordinary, rest), None, [])
            weight = plan.chapter_weights[1 if rest_side else 0]
            if should_error:
                assert weight.percent == 0.0 and weight.percent_error
                computed = plan.computed()
                target = computed.chapter_weights[1 if rest_side else 0]
                assert target.percent == 0.0 and target.percent_error == weight.percent_error
                if rest_side:
                    assert computed.chapter_weights[0].percent == 60.0
                    assert computed.chapter_weights[1].percent == 0.0  # 不得补成 40
            else:
                assert weight.percent == expected and weight.percent_error == ""
                if rest_side:
                    assert plan.computed().chapter_weights[1].percent == expected
    # 真正省略（0 或表单留空）继续补余数
    assert to_plan(output(60, 0), None, []).computed().chapter_weights[1].percent == 40.0
    # T3：越界原值保留能还原数值的文本
    out = to_plan(output(60, 100.00001), None, [])
    assert out.chapter_weights[1].percent_error == "100.00001"
    assert any("模型给出的占比无效：100.00001，请填写" in reason
               for reason in allocation_rules(out, ["药理学总论"]).reasons)

    # 真实表单：rest 填 0.001 / 0.004 返回 400；填 0 仍补余数并保存
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        baseline = ExamPlan(exam_form="闭卷", chapter_weights=[
            PlanChapterWeight(label="首组", chapter_range="1-1", chapters=["药理学总论"], percent=50),
            PlanChapterWeight(label="其余章节", chapter_range="rest", percent=50),
        ])
        ExamPlanStore(library).save_draft(course, baseline.computed(), "m")
        course = library.course_by_id(course.id)
        context = plan_context(library, course)
    client = _client(m1_env)
    fields = _fields_from_context(context)
    for tiny in ("0.001", "0.004"):
        with Library(_db(m1_env)) as library:
            before = dict(library.conn.execute(
                "SELECT * FROM exam_plan WHERE course_id=?", (m1_env.course_id,)).fetchone())
        bad = {key: list(values) for key, values in fields.items()}
        bad["cw_percent"] = ["60", tiny]
        response = _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="save", **bad)
        assert response.status_code == 400, response.text
        with Library(_db(m1_env)) as library:
            assert dict(library.conn.execute(
                "SELECT * FROM exam_plan WHERE course_id=?", (m1_env.course_id,)).fetchone()) == before
        bad = {key: list(values) for key, values in fields.items()}
        bad["cw_percent"] = [tiny, "40"]
        response = _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="save", **bad)
        assert response.status_code == 400, response.text
    zero = {key: list(values) for key, values in fields.items()}
    zero["cw_percent"] = ["60", "0"]
    response = _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="save", **zero)
    assert response.status_code == 303, response.text
    with Library(_db(m1_env)) as library:
        saved = ExamPlanStore(library).get(library.course_by_id(m1_env.course_id)).plan
        assert [w.percent for w in saved.chapter_weights] == [60.0, 40.0]


def test_empty_chapter_memory_keeps_bindings_on_confirm_then_restores_or_requires_review(tmp_path):
    """Q2：章节暂时为空时只改考核方式并确认，旧绑定保留；章节恢复后原样生效，改名则走复核。"""
    from lecture_analyzer.config import AppConfig, PathsConfig
    from lecture_analyzer.knowledge import ResolvedIntegration, ResolvedKP
    from lecture_analyzer.web.exam_plan_page import plan_context
    from .conftest import make_profile
    from .test_review_types import _chapter_course, _confirm

    names = [f"知识点{i}" for i in range(1, 6)]
    chapters = [f"第{i}章" for i in range(1, 6)]

    def make(tmp_dir):
        tmp_dir.mkdir()
        library, course, memory, _ = _chapter_course(tmp_dir, [
            (key, name, chapter, ["简答题"]) for key, (name, chapter) in enumerate(zip(names, chapters), 1)
        ])
        plan = ExamPlan(exam_form="闭卷", question_types=[], chapter_weights=[
            PlanChapterWeight(label="首组", chapter_range="1-5", chapters=list(chapters), percent=50),
            PlanChapterWeight(label="其余章节", chapter_range="rest", percent=50),
        ])
        course = _confirm(library, course, plan)
        lecture = library.lectures(course)[0]
        # 这一讲原本已完整处理：validate done + integrate done + 有整合日志
        library.set_step(lecture.id, "validate", "done")
        library.set_step(lecture.id, "integrate", "done", "完整")
        memory.save_log(lecture.id, ResolvedIntegration(
            kps=[ResolvedKP(note_index=index, key=index, is_new=True, name=name, chapter=chapter,
                            aliases=[], role="first", minutes=5)
                 for index, (name, chapter) in enumerate(zip(names, chapters), 1)],
            signal_keys=[], references=[]), make_profile())
        # 重建中断：清空 L2 并重置 integrate（记忆尚未恢复）
        memory.reset(course.id)
        library.reset_steps(lecture.id, ["integrate"])
        cfg = AppConfig(root=tmp_dir, paths=PathsConfig(data_dir=tmp_dir))
        client = TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)
        return library, course, memory, lecture, client

    def restore(memory, course, lecture, current_chapters):
        memory.apply(course, lecture.id, ResolvedIntegration(
            kps=[ResolvedKP(note_index=index, key=index, is_new=True, name=name,
                            chapter=current_chapters[index - 1], aliases=[], role="first", minutes=5)
                 for index, name in enumerate(names, 1)],
            signal_keys=[], references=[]))
        memory.library.set_step(lecture.id, "integrate", "done", "完整")

    def submit_without_chapters(client, course_id):
        fields = _PlanFormParser().parse(client.get(f"/courses/{course_id}").text)
        assert "ch_name" not in fields and "ch_group" not in fields
        fields["exam_form"] = ["开卷"]
        response = _post(client, f"/courses/{course_id}/exam-plan/save", action="confirm", **fields)
        assert response.status_code == 400
        assert "考点正在重新分章，或者还没有分好，等分好了再选各章占多少" in response.text
        return fields

    # 记忆暂空的过渡期：拒绝确认，原五章绑定保持不变
    library, course, memory, lecture, client = make(tmp_path / "same")
    submit_without_chapters(client, course.id)
    saved = ExamPlanStore(library).get(library.course_by_id(course.id)).plan
    assert saved.chapter_weights[0].chapters == chapters
    restore(memory, library.course_by_id(course.id), lecture, chapters)
    course = library.course_by_id(course.id)
    fields = _fields_from_context(plan_context(library, course))
    fields["exam_form"] = ["开卷"]
    response = _post(client, f"/courses/{course.id}/exam-plan/save", action="confirm", **fields)
    assert response.status_code == 303, response.text
    assert exam_plan_context_state(library, course) == "在用"
    saved = ExamPlanStore(library).get(course).plan
    assert saved.exam_form == "开卷" and saved.chapter_weights[0].chapters == chapters

    # 恢复时其中一章改名：旧绑定保留在库，页面要求重新选择所属分组
    library2, course2, memory2, lecture2, client2 = make(tmp_path / "renamed")
    submit_without_chapters(client2, course2.id)
    assert ExamPlanStore(library2).get(library2.course_by_id(course2.id)).plan.chapter_weights[0].chapters == chapters
    renamed = ["第1章", "第2章", "第3章", "第4章", "第5章（新版）"]
    restore(memory2, library2.course_by_id(course2.id), lecture2, renamed)
    course2 = library2.course_by_id(course2.id)
    fields2 = _fields_from_context(plan_context(library2, course2))
    response = _post(client2, f"/courses/{course2.id}/exam-plan/save", action="confirm", **fields2)
    assert response.status_code == 400
    assert "第5章（新版）" in response.text and "还没有算进哪一行" in response.text
    assert ExamPlanStore(library2).get(course2).plan.chapter_weights[0].chapters == chapters
    library.close()
    library2.close()


def exam_plan_context_state(library, course):
    from lecture_analyzer.web.exam_plan_page import plan_context
    return plan_context(library, course)["exam_plan_distribution_state"]


def test_n1_memory_incomplete_stale_page_and_rebuild_reject_keep_plan(tmp_path):
    """N1：重建中/记忆不完整/旧页漏章都返回 400 且库不变；重新取完整页后可确认。"""
    import re
    from lecture_analyzer.config import AppConfig, PathsConfig
    from lecture_analyzer.jobs import JobStore
    from lecture_analyzer.knowledge import ResolvedIntegration, ResolvedKP
    from lecture_analyzer.web.exam_plan_page import plan_context
    from .conftest import make_profile
    from .test_review_types import _chapter_course, _confirm

    chapters = [f"第{i}章" for i in range(1, 7)]
    names = [f"知识点{i}" for i in range(1, 7)]
    library, course, memory, _ = _chapter_course(tmp_path, [
        (key, name, chapter, ["简答题"]) for key, (name, chapter) in enumerate(zip(names, chapters), 1)
    ])
    plan = ExamPlan(exam_form="闭卷", question_types=[], chapter_weights=[
        PlanChapterWeight(label="前六章", chapter_range="1-6", chapters=list(chapters), percent=50),
        PlanChapterWeight(label="其余章节", chapter_range="rest", percent=50),
    ])
    course = _confirm(library, course, plan)
    lecture = library.lectures(course)[0]
    # 这一讲原本已完整处理：validate done + integrate done + 有整合日志，重建失败/取消时才真实反映
    library.set_step(lecture.id, "validate", "done")
    library.set_step(lecture.id, "integrate", "done", "完整")
    memory.save_log(lecture.id, ResolvedIntegration(
        kps=[ResolvedKP(note_index=index, key=index, is_new=True, name=name, chapter=chapter,
                        aliases=[], role="first", minutes=5)
             for index, (name, chapter) in enumerate(zip(names, chapters), 1)],
        signal_keys=[], references=[]), make_profile())
    cfg = AppConfig(root=tmp_path, paths=PathsConfig(data_dir=tmp_path))
    client = TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)
    url = f"/courses/{course.id}/exam-plan/save"
    memory_msg = "考点正在重新分章，或者还没有分好，等分好了再选各章占多少"

    def snapshot():
        return (dict(library.conn.execute("SELECT * FROM exam_plan WHERE course_id=?",
                                          (course.id,)).fetchone()),
                library.course_by_id(course.id).exam_plan)

    fields = _PlanFormParser().parse(client.get(f"/courses/{course.id}").text)
    assert fields["ch_name"] == chapters
    fields["exam_form"] = ["开卷"]

    # 排队/运行中的重建任务：即使内存当前看似完整，也拒绝保存和确认
    job = JobStore(library).add(course, "rebuild", {"from_seq": None})
    for action in ("save", "confirm"):
        before = snapshot()
        response = _post(client, url, action=action, **fields)
        assert response.status_code == 400 and memory_msg in response.text
        assert snapshot() == before
    page = client.get(f"/courses/{course.id}").text
    assert memory_msg in page
    assert re.search(r'name="action" value="confirm"[^>]*disabled', page)
    assert re.search(r'name="action" value="save"[^>]*disabled', page)
    JobStore(library).cancel(job.id)

    # 重建完成后打开过旧页（只有五章行）：漏掉仍存在且已绑定的第六章，拒绝
    stale_page = {key: list(values) for key, values in fields.items()}
    stale_page["ch_name"] = chapters[:5]
    stale_page["ch_group"] = [fields["ch_group"][0]] * 5
    for action in ("save", "confirm"):
        before = snapshot()
        response = _post(client, url, action=action, **stale_page)
        assert response.status_code == 400
        assert "考点重新分过章了，刷新以后再选一遍" in response.text
        assert snapshot() == before

    # 记忆不完整且没有活跃任务（重建被取消/失败，记忆尚未恢复）
    memory.reset(course.id)
    library.reset_steps(lecture.id, ["integrate"])  # 重建中断：integrate 未完成
    no_chapters = _PlanFormParser().parse(client.get(f"/courses/{course.id}").text)
    assert "ch_name" not in no_chapters and "ch_group" not in no_chapters
    no_chapters["exam_form"] = ["开卷"]
    for action in ("save", "confirm"):
        before = snapshot()
        response = _post(client, url, action=action, **no_chapters)
        assert response.status_code == 400 and memory_msg in response.text
        assert snapshot() == before
    page = client.get(f"/courses/{course.id}").text
    assert memory_msg in page
    assert re.search(r'name="action" value="confirm"[^>]*disabled', page)

    # 记忆已恢复但整合步骤处于 stale/failed：仍算不完整
    memory.apply(course, lecture.id, ResolvedIntegration(
        kps=[ResolvedKP(note_index=index, key=index, is_new=True, name=name, chapter=chapter,
                        aliases=[], role="first", minutes=5)
             for index, (name, chapter) in enumerate(zip(names, chapters), 1)],
        signal_keys=[], references=[]))
    library.set_step(lecture.id, "integrate", "failed", "重建中途失败")
    full_fields = _PlanFormParser().parse(client.get(f"/courses/{course.id}").text)
    full_fields["exam_form"] = ["开卷"]
    before = snapshot()
    response = _post(client, url, action="confirm", **full_fields)
    assert response.status_code == 400 and memory_msg in response.text
    assert snapshot() == before

    # 完整记忆 + 新取完整页面：合法确认，六章绑定与分布保持生效
    library.set_step(lecture.id, "integrate", "done", "完整")
    full_fields = _PlanFormParser().parse(client.get(f"/courses/{course.id}").text)
    full_fields["exam_form"] = ["开卷"]
    response = _post(client, url, action="confirm", **full_fields)
    assert response.status_code == 303, response.text
    saved = ExamPlanStore(library).get(library.course_by_id(course.id)).plan
    assert saved.exam_form == "开卷" and saved.chapter_weights[0].chapters == chapters
    assert exam_plan_context_state(library, library.course_by_id(course.id)) == "在用"
    library.close()


def test_chapter_binding_invariant_randomized_property():
    """N1 不变量性质测试：随机状态中只有满足三条例外之一才允许旧绑定章节离开原组。"""
    import random
    from fastapi import HTTPException
    from lecture_analyzer.web.exam_plan_page import parse_plan
    from lecture_analyzer.web.forms import Form

    rng = random.Random(20261219)
    pool = [f"第{i}章" for i in range(1, 9)]

    def percents(count):
        values = {1: ["100"], 2: ["50", "50"], 3: ["50", "25", "25"]}[count]
        rng.shuffle(values)
        return values

    for _case in range(120):
        old_count = rng.randint(1, 3)  # 最后一组可能作为 rest；其余为非 rest 组
        old_labels = [f"旧组{i}" for i in range(old_count)]
        old_percents = percents(old_count)
        old_ranges = [""] * old_count
        old_weights = []
        old_nonrest = [i for i in range(old_count) if rng.random() > 0.25 or old_count == 1]
        if not old_nonrest:
            old_nonrest = [0]
        for i in range(old_count):
            old_weights.append(PlanChapterWeight(
                label=old_labels[i], chapter_range="rest" if i not in old_nonrest else "",
                chapters=[], percent=float(old_percents[i])))
        old_bindings = []
        force_first = _case % 12 == 0
        force_group_only = _case % 12 == 1
        for chapter in pool:
            if not (force_first or force_group_only) and rng.random() < 0.55:
                old_index = rng.choice(old_nonrest)
                old_bindings.append((chapter, old_index, old_labels[old_index]))
                old_weights[old_index].chapters.append(chapter)
        old_bound_chapters = {ch for ch, _, _ in old_bindings}
        previous = ExamPlan(exam_form="闭卷", chapter_weights=old_weights)
        current = [chapter for chapter in pool if rng.random() < 0.65]
        if force_first:
            current = pool[:rng.randint(1, 4)]
        if force_group_only:
            current = []

        # 新分组：可保留/改名旧行、删除旧行或新增行，也可能整套删除
        if rng.random() < 0.12:
            new_rows = []
        else:
            new_count = rng.randint(1, min(3, old_count + 1))
            kept = rng.sample(range(old_count), min(old_count, new_count))
            new_rows = []
            for old_index in kept:
                label = old_labels[old_index] if rng.random() < 0.5 else f"改名组{old_index}"
                new_rows.append({"ref": str(old_index), "label": label,
                                 "range": "rest" if (old_index not in old_nonrest and rng.random() < 0.8) else ""})
            while len(new_rows) < new_count:
                index = len(new_rows)
                new_rows.append({"ref": "", "label": f"新组{index}", "range": ""})
            # 统一重命名冲突
            used = set()
            for index, row in enumerate(new_rows):
                if row["label"] in used:
                    row["label"] = f"{row['label']}_{index}"
                used.add(row["label"])
            if rng.random() < 0.35 and not any(row["range"] == "rest" for row in new_rows):
                new_rows[rng.randrange(len(new_rows))]["range"] = "rest"
            new_percents = percents(len(new_rows))
            for row, percent in zip(new_rows, new_percents):
                row["percent"] = percent
                row["id"] = f"g{len([r for r in new_rows if 'id' in r])}"
        if force_first and not new_rows:
            new_rows = [{"ref": "", "label": "新组0", "range": "", "percent": "100"}]
        if force_first:
            new_rows[0]["range"] = ""
        if force_group_only and not new_rows:
            new_rows = [{"ref": "", "label": "新组0", "range": "", "percent": "100"}]
        for index, row in enumerate(new_rows):
            row["id"] = f"g{index}"
        token_to_label = {row["id"]: row["label"] for row in new_rows}
        new_labels = {row["label"] for row in new_rows}
        rest_labels = {row["label"] for row in new_rows if row["range"] == "rest"}

        # 提交行：当前章节的任意子集，选择任意新组或留空
        submitted = []
        if rng.random() < 0.9:
            for chapter in current:
                if rng.random() < 0.75:
                    choices = [""] + [row["id"] for row in new_rows]
                    submitted.append((chapter, rng.choice(choices)))
        if force_first:
            submitted = [(current[0], "g0")] + [item for item in submitted if item[0] != current[0]]
        submitted_map = {chapter: (token_to_label.get(token, "") if token else "")
                         for chapter, token in submitted}
        would_bind = any(submitted_map.get(chapter) and submitted_map[chapter] not in rest_labels
                         for chapter, _token in submitted)
        memory_incomplete = rng.random() < 0.3 or force_first or force_group_only

        fields_extra = {
            "cw_id": [row["id"] for row in new_rows],
            "cw_ref": [row["ref"] for row in new_rows],
            "cw_name": [row["label"] for row in new_rows],
            "cw_range": [row["range"] for row in new_rows],
            "cw_percent": [row.get("percent", "") for row in new_rows],
            "ch_name": [chapter for chapter, _token in submitted],
            "ch_group": [token for _chapter, token in submitted],
        }
        base = _plan_form(**fields_extra)
        fields = {}
        for key, value in base.items():
            values = list(value) if isinstance(value, (list, tuple)) else [value]
            if values:
                fields[key] = values

        # 测试内独立写的期望：只依据生成输入判断成功或 400
        if not new_rows:
            expected_success = True
        elif memory_incomplete and old_bindings:
            expected_success = False
        elif memory_incomplete and would_bind:
            expected_success = False
        elif submitted_map and any(chapter not in submitted_map for chapter in current):
            # F1：提交了章节行且保留分布时，必须覆盖当前每一章；不再区分有没有旧绑定
            expected_success = False
        else:
            current_set = set(current)
            expected_success = True
            for chapter, _old_index, _old_label in old_bindings:
                if chapter in current_set:
                    if not submitted_map.get(chapter):
                        expected_success = False
                        break
                else:
                    if not all(submitted_map.get(item) for item in current):
                        expected_success = False
                        break
        if expected_success:
            result = parse_plan(Form(fields), previous, current, memory_incomplete=memory_incomplete)
            if new_rows:
                kept_old = {int(row["ref"]) for row in new_rows if row["ref"]}
                for chapter, old_index, old_label in old_bindings:
                    resulting = next((w.label for w in result.chapter_weights if chapter in w.chapters), None)
                    if resulting == old_label:
                        continue
                    condition1 = bool(submitted_map.get(chapter)) and submitted_map[chapter] != old_label
                    condition2 = (not new_rows) or (old_index not in kept_old) or (old_label not in new_labels)
                    condition3 = (not memory_incomplete and chapter not in current
                                  and all(submitted_map.get(item) for item in current))
                    assert condition1 or condition2 or condition3, (chapter, old_label, resulting, submitted_map)
        else:
            with pytest.raises(HTTPException) as excinfo:
                parse_plan(Form(fields), previous, current, memory_incomplete=memory_incomplete)
            assert excinfo.value.status_code == 400


def test_first_chapter_binding_requires_complete_memory_and_unbound_saves_allowed(tmp_path):
    """S1：首次绑定在记忆不完整时也拒绝；无绑定/无分组/无章节的合法保存和按钮不受阻。"""
    import re

    from lecture_analyzer.config import AppConfig, PathsConfig
    from lecture_analyzer.jobs import JobStore
    from lecture_analyzer.knowledge import ResolvedIntegration, ResolvedKP
    from lecture_analyzer.web.exam_plan_page import plan_context
    from .test_review_types import _chapter_course, _confirm

    chapters = [f"第{i}章" for i in range(1, 7)]
    names = [f"知识点{i}" for i in range(1, 7)]
    memory_msg = "考点正在重新分章，或者还没有分好，等分好了再选各章占多少"

    def build(directory, with_groups):
        directory.mkdir()
        library, course, memory, _ = _chapter_course(directory, [
            (key, name, chapter, ["简答题"]) for key, (name, chapter) in enumerate(zip(names, chapters), 1)
        ])
        plan = ExamPlan(exam_form="闭卷", question_types=[], chapter_weights=[
            PlanChapterWeight(label="前六章", chapter_range="1-6", chapters=[], percent=50),
            PlanChapterWeight(label="其余章节", chapter_range="rest", percent=50),
        ] if with_groups else [])
        course = _confirm(library, course, plan)
        lecture = library.lectures(course)[0]
        cfg = AppConfig(root=directory, paths=PathsConfig(data_dir=directory))
        client = TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)
        return library, course, memory, lecture, client

    def restore(memory, course, lecture, keys):
        memory.reset(course.id)
        memory.apply(course, lecture.id, ResolvedIntegration(
            kps=[ResolvedKP(note_index=key, key=key, is_new=True, name=names[key - 1],
                            chapter=chapters[key - 1], aliases=[], role="first", minutes=5)
                 for key in keys],
            signal_keys=[], references=[]))

    def snapshot(library, course):
        return dict(library.conn.execute("SELECT * FROM exam_plan WHERE course_id=?",
                                         (course.id,)).fetchone())

    # ① 无旧绑定 + 重建进行中（记忆只恢复 5 章）+ 提交首次绑定 → 400，库不变
    library, course, memory, lecture, client = build(tmp_path / "first_binding", True)
    restore(memory, course, lecture, range(1, 6))
    job = JobStore(library).add(course, "rebuild", {"from_seq": None})  # 重建进行中
    page = client.get(f"/courses/{course.id}").text
    assert memory_msg in page
    assert re.search(r'name="action" value="confirm"[^>]*disabled', page)
    assert re.search(r'name="action" value="save"[^>]*disabled', page)
    fields = _PlanFormParser().parse(page)
    assert fields["ch_name"] == chapters[:5] and fields["ch_group"]
    assert all(choice != "" for choice in fields["ch_group"])
    for action in ("save", "confirm"):
        before = snapshot(library, course)
        response = _post(client, f"/courses/{course.id}/exam-plan/save", action=action, **fields)
        assert response.status_code == 400 and memory_msg in response.text
        assert snapshot(library, course) == before
    # 记忆完整后同样绑定操作成功，首组 6 章
    JobStore(library).cancel(job.id)
    restore(memory, course, lecture, range(1, 7))
    page = client.get(f"/courses/{course.id}").text
    assert memory_msg not in page
    assert not re.search(r'name="action" value="confirm"[^>]*disabled', page)
    fields = _PlanFormParser().parse(page)
    fields["exam_form"] = ["开卷"]
    response = _post(client, f"/courses/{course.id}/exam-plan/save", action="confirm", **fields)
    assert response.status_code == 303, response.text
    saved = ExamPlanStore(library).get(library.course_by_id(course.id)).plan
    assert saved.exam_form == "开卷" and saved.chapter_weights[0].chapters == chapters
    assert plan_context(library, library.course_by_id(course.id))["exam_plan_distribution_state"] == "在用"

    # ② 无旧绑定 + 记忆不完整 + 没有分组，只改考核方式：按钮可用且保存成功
    library2, course2, memory2, lecture2, client2 = build(tmp_path / "no_groups", False)
    memory2.reset(course2.id)
    page2 = client2.get(f"/courses/{course2.id}").text
    assert memory_msg not in page2
    assert not re.search(r'name="action" value="confirm"[^>]*disabled', page2)
    assert not re.search(r'name="action" value="save"[^>]*disabled', page2)
    fields2 = _PlanFormParser().parse(page2)
    fields2["exam_form"] = ["开卷"]
    response = _post(client2, f"/courses/{course2.id}/exam-plan/save", action="save", **fields2)
    assert response.status_code == 303, response.text
    saved2 = ExamPlanStore(library2).get(library2.course_by_id(course2.id)).plan
    assert saved2.exam_form == "开卷" and saved2.chapter_weights == []

    # ③ 还没有任何章节时确认只含名称和占比的分组：允许
    library3, course3, memory3, lecture3, client3 = build(tmp_path / "group_only", True)
    memory3.reset(course3.id)
    page3 = client3.get(f"/courses/{course3.id}").text
    assert memory_msg not in page3
    assert not re.search(r'name="action" value="confirm"[^>]*disabled', page3)
    fields3 = _PlanFormParser().parse(page3)
    assert "ch_name" not in fields3 and fields3["cw_name"][:2] == ["前六章", "其余章节"]
    fields3["exam_form"] = ["开卷"]
    response = _post(client3, f"/courses/{course3.id}/exam-plan/save", action="confirm", **fields3)
    assert response.status_code == 303, response.text
    saved3 = ExamPlanStore(library3).get(library3.course_by_id(course3.id)).plan
    assert saved3.exam_form == "开卷"
    assert [w.chapters for w in saved3.chapter_weights[:2]] == [[], []]
    library.close()
    library2.close()
    library3.close()


def test_course_memory_incomplete_uses_plan_rebuild_without_notes_deserialization(tmp_path, monkeypatch):
    """完整度改用 plan_rebuild 判断：不逐讲反序列化笔记，结论与「重建课程记忆」按钮的判断一致。"""
    from lecture_analyzer.knowledge import CourseMemory, ResolvedIntegration, ResolvedKP
    from lecture_analyzer.pipeline.integrate import plan_rebuild
    from lecture_analyzer.web.exam_plan_page import course_memory_incomplete
    from .conftest import make_profile
    from .test_review_types import _chapter_course

    names = [f"知识点{i}" for i in range(1, 5)]
    chapters = [f"第{i}章" for i in range(1, 5)]
    library, course, memory, _ = _chapter_course(tmp_path, [
        (key, name, chapter, ["简答题"]) for key, (name, chapter) in enumerate(zip(names, chapters), 1)
    ])
    lecture = library.lectures(course)[0]
    resolved = ResolvedIntegration(
        kps=[ResolvedKP(note_index=key, key=key, is_new=True, name=names[key - 1], chapter=chapters[key - 1],
                        aliases=[], role="first", minutes=5) for key in range(1, 5)],
        signal_keys=[], references=[])
    # 这一讲原本已完整处理：validate done + integrate done + 有整合日志
    library.set_step(lecture.id, "validate", "done")
    library.set_step(lecture.id, "integrate", "done", "完整")
    memory.save_log(lecture.id, resolved, make_profile())

    def forbidden_notes(*_args, **_kwargs):
        raise AssertionError("课程记忆完整度检查不应调用 Library.notes 反序列化")

    monkeypatch.setattr(Library, "notes", forbidden_notes)

    def check(label):
        expected = bool(plan_rebuild(library, CourseMemory(library), course, None))
        assert course_memory_incomplete(library, course) is expected, label

    check("完整")
    library.set_step(lecture.id, "integrate", "stale", "重建待更新")
    check("integrate stale")
    library.reset_steps(lecture.id, ["integrate"])
    library.set_step(lecture.id, "integrate", "failed", "整合失败")
    check("integrate failed")
    # 上游重置（validate 不再 done）：plan_rebuild 无课可做，判为完整，不会锁死方案
    library.reset_steps(lecture.id, ["validate", "integrate"])
    check("上游重置后")
    library.close()


def test_plan_form_dynamic_row_controls_and_extra_rows_roundtrip(m1_env):
    """考试方案 5 个多行区均提供新增/删除行模板，动态追加超出默认空行数后可正常保存并保留未删行的出处。"""
    from lecture_analyzer.exam_plans import MAX_ITEMS, MAX_TYPES

    _run(m1_env)
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        ExamPlanStore(library).save_draft(course, ExamPlan(), "m")
    client = _client(m1_env)
    page = client.get(f"/courses/{m1_env.course_id}").text
    for kind in ("qt", "rule", "scope", "cw", "comp"):
        assert f'data-plan-list="{kind}"' in page
        assert f'data-plan-add="{kind}"' in page
        assert f'data-plan-limit="{kind}"' in page
        assert f'data-plan-tpl="{kind}"' in page
    assert f'data-plan-max="{MAX_TYPES}"' in page
    assert f'data-plan-max="{MAX_ITEMS}"' in page
    # <template> 放在 </form> 外，不污染表单字段数量
    initial = _PlanFormParser().parse(page)
    # 题型还空着时只摆一行；归类、说明折在「其余的」里，和上面一行对一行
    assert [len(initial[name]) for name in ("qt_ref", "qt_name", "qt_count", "qt_points", "qt_total", "qt_key", "qt_note")] == [1] * 7
    assert len(initial["rule_text"]) == 1
    assert len(initial["scope_text"]) == 1
    assert len(initial["cw_name"]) == 1
    assert len(initial["comp_name"]) == 1

    url = f"/courses/{m1_env.course_id}/exam-plan/save"
    # 动态追加超出初始空行数的表单（5 种题型、3 条答题要求、3 条考试范围、3 个章节分组含 n2 绑定、3 条成绩构成）
    extra = _plan_form(
        exam_form="闭卷笔试", duration_minutes="120", total_points="100",
        qt_ref=["", "", "", "", ""],
        qt_name=["单选题", "多选题", "填空题", "简答题", "论述题"],
        qt_key=["choice", "choice", "fill", "short", "essay"],
        qt_count=["20", "5", "10", "4", "2"],
        qt_points=["1", "2", "1", "5", "20"],
        qt_total=["", "", "", "", ""],
        qt_note=["", "", "", "", ""],
        rule_ref=["", "", ""],
        rule_type=["简答题", "论述题", ""],
        rule_text=["分点作答", "结合临床病例", "字迹工整"],
        scope_ref=["", "", ""],
        scope_kind=["include", "focus", "exclude"],
        scope_text=["第1-8章", "机制与不良反应", "第14章不考"],
        cw_id=["n0", "n1", "n2"], cw_ref=["", "", ""],
        cw_name=["前两章", "中两章", "其余章节"],
        cw_range=["1-2", "3-4", "rest"],
        cw_percent=["30", "30", "40"],
        ch_name=["药理学总论"], ch_group=["n2"],
        comp_ref=["", "", ""],
        comp_name=["平时", "实验", "期末"],
        comp_percent=["20", "20", "60"],
    )
    response = _post(client, url, action="confirm", **extra)
    assert response.status_code == 303, response.text
    with Library(_db(m1_env)) as library:
        saved = ExamPlanStore(library).get(library.course_by_id(m1_env.course_id)).plan
    assert [t.name for t in saved.question_types] == ["单选题", "多选题", "填空题", "简答题", "论述题"]
    assert saved.types_total == 100.0
    assert len(saved.answer_rules) == 3
    assert len(saved.scope) == 3
    assert [w.label for w in saved.chapter_weights] == ["前两章", "中两章", "其余章节"]
    assert len(saved.components) == 3

    # 给第 2 个题型打上课堂出处，删除第 1 行并新增 1 行，验证第 2 行通过 ref=1 保留原出处
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        store = ExamPlanStore(library)
        current = store.get(course).plan
        qts = list(current.question_types)
        qts[1] = qts[1].model_copy(update={"evidence": PlanEvidence(source="lecture", quote="多选五道", seq=1)})
        store.save_edit(course, current.model_copy(update={"question_types": qts}))
    after_delete = _plan_form(
        exam_form="闭卷笔试", duration_minutes="120", total_points="100",
        qt_ref=["1", ""],
        qt_name=["多选题", "病例分析"],
        qt_key=["choice", "case"],
        qt_count=["5", "1"],
        qt_points=["2", "20"],
        qt_total=["", ""],
        qt_note=["", ""],
    )
    response2 = _post(client, url, action="save", **after_delete)
    assert response2.status_code == 303, response2.text
    with Library(_db(m1_env)) as library:
        updated = ExamPlanStore(library).get(library.course_by_id(m1_env.course_id)).plan
    assert [t.name for t in updated.question_types] == ["多选题", "病例分析"]
    assert updated.question_types[0].evidence.source == "lecture"
    assert updated.question_types[0].evidence.quote == "多选五道"
    assert updated.question_types[1].evidence.source == "user"


def test_edit_form_shows_known_scores_and_folds_the_rest(m1_env):
    """「改一改」一种题型一行：只知道多少分、不知道几题的，看得到、改得了，存一遍也不丢；其余的都折着。"""
    _run(m1_env)
    names = [("选择题", "choice", 20), ("填空题", "fill", 20), ("简答题", "short", 20), ("论述题", "essay", 40)]
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        plan = ExamPlan(question_types=[PlanQuestionType(name=n, key=k, total_points=p) for n, k, p in names]
                        + [PlanQuestionType(name="名词解释", key="term", count=5, points_each=4)])
        ExamPlanStore(library).save_draft(course, plan, "m")
        ExamPlanStore(library).confirm(course)
    client = _client(m1_env)
    url = f"/courses/{m1_env.course_id}"
    page = client.get(url).text
    form = _PlanFormParser().parse(page)
    assert form["qt_total"] == ["20", "20", "20", "40", "20"]
    assert form["qt_count"] == ["", "", "", "", "5"] and form["qt_key"] == ["choice", "fill", "short", "essay", "term"]
    edit = page[page.index('id="plan-form"'):page.index('data-plan-tpl="qt"')]
    shown, rest = edit.split("其余的，不填也行</summary>")
    totals = re.findall(r'<input name="qt_total"[^>]*>', shown)
    assert ["readonly" in one for one in totals] == [False] * 4 + [True]  # 有几题、每题几分的才由代码算
    assert re.sub(r"<[^>]+>", "", shown).split("加一种题型")[1].split() == ["一共", "120", "分", "最多", "12", "种", "不知道有几题，就只在右边写这一种多少分。"]
    for name in ("qt_key", "qt_note", "total_points", "duration_minutes", "exam_form", "rule_text", "scope_text", "cw_name", "comp_name"):
        assert f'name="{name}"' in rest and f'name="{name}"' not in shown, name
    # 原样存一遍，分数还在；直接改一个分数，也存得下
    saved = _post(client, f"{url}/exam-plan/save", action="confirm", **{k: v for k, v in form.items() if k not in ("csrf", "action", "renotes")})
    assert saved.status_code == 303
    form["qt_total"][0] = "35"
    _post(client, f"{url}/exam-plan/save", action="confirm", **{k: v for k, v in form.items() if k not in ("csrf", "action", "renotes")})
    with Library(_db(m1_env)) as library:
        types = ExamPlanStore(library).get(library.course_by_id(m1_env.course_id)).plan.question_types
    assert [t.total_points for t in types] == [35, 20, 20, 40, 20] and types[0].count == 0


def test_old_ways_of_writing_chapter_shares_survive_a_save(tmp_path, m1_env):
    """「各章占多少分」：不连着的几章、「前两章」这样的名字、排在中间的「其余章节」，打开什么都不动就存，一个字不变。
    连着的几章显示成「从第几章到第几章」，不连着的先写成字，其余各章占的由剩下的算。"""
    from lecture_analyzer.config import AppConfig, PathsConfig
    from .test_review_types import _chapter_course, _confirm

    names = ["绪论", "细胞", "遗传", "代谢", "生态", "进化"]
    library, course, _memory, _ = _chapter_course(tmp_path, [
        (key, f"考点{key}", name, ["简答题"]) for key, name in enumerate(names, 1)])
    said = PlanEvidence(source="user", quote="前两章占一半")
    plan = ExamPlan(total_points=80, chapter_weights=[
        PlanChapterWeight(label="前两章", chapter_range="1-2", chapters=names[:2], percent=50, evidence=said),
        PlanChapterWeight(label="其余章节", chapter_range="rest", percent=12.5),
        PlanChapterWeight(label="老师点名的", chapters=["代谢", "进化"], percent=37.5),
    ])
    course = _confirm(library, course, plan)
    store = ExamPlanStore(library)
    before = store.get(course).plan
    client = TestClient(create_app(AppConfig(root=tmp_path, paths=PathsConfig(data_dir=tmp_path))), base_url=BASE, follow_redirects=False)
    page = client.get(f"/courses/{course.id}").text
    rows = re.findall(r'<li class="share" data-span data-chapters="([\d ]+)">.*?</li>', page, re.S)
    assert rows == ["1 2", "4 6"] and '<option value="2" selected>第 2 章 细胞</option>' in page
    assert "<span>第 4、6 章</span>" in page and "data-repick>重新选</button>" in page and "<b>其余各章</b>" in page
    assert not re.search(r"rest</|1-6|所属组|范围提示", page.split('id="plan-form"', 1)[1].split("</form>", 1)[0])  # 看得见的字里没有这些写法
    fields = _PlanFormParser().parse(page)
    assert _post(client, f"/courses/{course.id}/exam-plan/save", **{**fields, "action": "confirm"}).status_code == 303
    assert store.get(library.course_by_id(course.id)).plan == before
    library.close()
