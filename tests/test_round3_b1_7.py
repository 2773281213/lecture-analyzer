"""第三轮第 1 批 B1-7 回归测试：报告题型分组顺序、考试方案、问答附件与裁剪、N+1 性能、计费与 ASR/媒体边界。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from lecture_analyzer import media
from lecture_analyzer.asr import models as asr_models
from lecture_analyzer.asr.base import Segment
from lecture_analyzer.asr.qwen3_backend import Qwen3ASRBackend
from lecture_analyzer.config import ScoringConfig, load_config
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.exam_plans import ExamPlan, ExamPlanStore, PlanQuestionType
from lecture_analyzer.knowledge import CourseMemory, LectureCache
from lecture_analyzer.library import Library, LibraryError, PageRef
from lecture_analyzer.llm import LLMError, ModelProfile, TextPart, Usage
from lecture_analyzer.materials import MaterialStore, NewItem
from lecture_analyzer.pipeline import exam_plan as exam_plan_module
from lecture_analyzer.pipeline import extract as extract_module
from lecture_analyzer.pipeline import qa as qa_module
from lecture_analyzer.pipeline import report as report_module
from lecture_analyzer.pipeline import report_input as report_input_module
from lecture_analyzer.pipeline import review as review_module
from lecture_analyzer.pipeline.exam_plan import AwaitingExamPlan, ensure_exam_plan, transcript_excerpt
from lecture_analyzer.pipeline.report import (
    ModelRun, ReportContext, ReportPlan, assemble_report, resolve_ranking,
)
from lecture_analyzer.pipeline.review import EntryView
from lecture_analyzer.pipeline.scoring import KPScore, Scope, Scoring, score_course
from lecture_analyzer.qa_attachments import save_attachment
from lecture_analyzer.schemas import KPRanking, LectureNotes, PageDigest
from lecture_analyzer.web.exam_plan_page import plan_context

from .conftest import LECTURE_NOTES, FakeProvider, RoutingProvider, make_profile, make_wav
from .test_pipeline_run import _run


# ---------- D-6(①)：考前报告按模型首选顺序归组 ----------


def test_d6_1_report_preserves_model_preferred_question_type():
    """方案表把选择题排在前面，但模型预测论述题为首选时，考点应归入论述题而非被挤进选择题。"""
    plan = ExamPlan(question_types=[
        PlanQuestionType(name="选择题", count=40, points_each=1),
        PlanQuestionType(name="名词解释", count=5, points_each=4),
        PlanQuestionType(name="论述题", count=2, points_each=20),
    ]).computed()
    output = KPRanking.model_validate({
        "ranking": [
            {"kp": "K1", "reason": "重要机制适合出大题", "question_types": ["论述题", "选择题"], "evidence": ["Q1"]}
        ]
    })
    entries = resolve_ranking(output, {1}, {"Q1"}, top_n=10, plan=plan)
    assert entries[0].types == ["论述题", "选择题"]

    # 拼装报告时应归入「论述题」分组
    from lecture_analyzer.knowledge import KnowledgePoint, KPAppearance

    kp = KnowledgePoint(1, "受体作用机制", "总论", (), (KPAppearance(1, 1, 1, "first", 10),))
    item = KPScore(kp, [], [])
    scoring = Scoring([item], [])
    course = SimpleNamespace(name="药理学")
    ctx = ReportContext(
        cfg=None, course=course, scoring=scoring, evidence=None,  # type: ignore[arg-type]
        statements=[], stats=[], plan=plan, top_n=10,
    )
    ctx.use_runs([ModelRun("claude", "m", entries)])
    entry_view = EntryView(
        key=1, name="受体作用机制", aliases=(), norm_name="受体作用机制", priority=3,
        summary_md="要点", generated=True, reviewed=False, sources=[], quotes=[], examples=[],
    )
    result = assemble_report(ctx, ReportPlan(course, Scope(), ["claude"]), ctx.runs, {1: entry_view}, [])
    assert result["points"][0]["group"] == "论述题"
    assert [g for g in result["groups"] if g["type"] == "论述题"][0]["ranks"] == [1]


# ---------- D-6(⑤)：考试方案分母、外语关键词、已导入通知放行关卡 ----------


def test_d6_5_partial_question_scores_use_total_points_as_denominator():
    plan = ExamPlan(
        total_points=100,
        question_types=[
            PlanQuestionType(name="选择题", count=20, points_each=2),  # 40 分
            PlanQuestionType(name="简答题", count=4),  # 分值未提及（0 分）
        ],
    ).computed()
    assert plan.question_types[0].share == pytest.approx(0.4)


@pytest.mark.parametrize("text", [
    "The final exam will be closed-book with multiple-choice and essay questions.",
    "기말고사 배점은 객관식 40점 서술형 60점입니다.",
    "試験の配点は選択問題と論述問題で100点満点です。",
])
def test_d6_5_transcript_excerpt_matches_multilingual_exam_keywords(text: str):
    segments = [Segment(i * 30_000, i * 30_000 + 20_000, f"normal sentence {i}") for i in range(120)]
    segments[100] = Segment(100 * 30_000, 100 * 30_000 + 20_000, text)
    items = transcript_excerpt(segments, lead_minutes=1, window_minutes=1)
    assert len(items) == 2
    assert text in items[1].full


def test_d6_5_ensure_exam_plan_allows_imported_notice_without_transcript(m1_env):
    """第 1 讲还没转写，但课程已有拆好条目的考试通知时，关卡应直接分析考试方案而不拦截。"""
    db = m1_env.cfg.data_dir / "lecture.db"
    m1_env.routes["ExamPlanOutput"] = [json.dumps({
        "exam_form": "闭卷", "duration_minutes": 90, "total_points": 100,
        "components": [], "question_types": [], "answer_rules": [], "scope": [], "not_mentioned": [],
    }, ensure_ascii=False)]
    with Library(db) as library:
        course = library.update_course(m1_env.course_id, exam_plan="unset")
        # 添加未转写的第 1 讲作为默认来源讲
        library.add_lecture(course, 1, [make_wav(m1_env.tmp_path / "l1.wav")])
        store = MaterialStore(library)
        notice = store.add(course, "notice", "期末考试通知", "notice.pdf")
        store.replace_items(notice.id, [
            NewItem(label="1", item_type="info", content_md="闭卷笔试 90 分钟，满分 100 分", score=None, answer_md="", pages=[1])
        ])
        store.set_step(notice.id, "items", "done")
        with pytest.raises(AwaitingExamPlan, match="请到课程页核对"):
            ensure_exam_plan(m1_env.cfg, library, course, report=lambda _: None)
        assert library.course_by_id(course.id).exam_plan == "draft"


# ---------- D-6(⑥)：问答纯图附件视觉降级/校验与 trim_rank ----------


def test_d6_6_qa_checks_retrieve_vision_for_image_only_attachment(m1_env, tmp_path: Path, monkeypatch):
    """纯图附件在检索档案不能看图时降级只用文字、由回答档案看图；只有回答档案也不能看图时才报错。"""
    _run(m1_env)
    import pymupdf

    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 32, 32), False)
    pix.clear_with(255)
    att = save_attachment(m1_env.cfg.data_dir, m1_env.course_id, "题图.png", pix.tobytes("png"))

    routes = {
        "QARetrieval": [json.dumps({"knowledge_points": ["K1"], "lectures": []})],
        "QAAnswer": [json.dumps({"found": True, "answer_md": "见 [N1][F1]", "supplement_md": ""}, ensure_ascii=False)],
    }
    monkeypatch.setattr(
        qa_module, "create_provider",
        lambda p: RoutingProvider(routes, p.model_copy(update={"model": "fake"})),
    )

    # qa 模型支持看图，qa_retrieve 不支持看图：检索阶段降级跳过图片，照常回答
    m1_env.cfg.models["gemini"] = m1_env.cfg.models["gemini"].model_copy(update={"vision": False})
    m1_env.cfg.models["claude"] = m1_env.cfg.models["claude"].model_copy(update={"vision": True})
    m1_env.cfg.steps["qa_retrieve"] = "gemini"
    m1_env.cfg.steps["qa"] = "claude"

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        res = qa_module.answer_question(
            m1_env.cfg, library, course, "这道题怎么做？", report=lambda _: None, attachments=[att],
        )
    assert res["found"] is True

    # 回答模型也不支持看图时才报错
    m1_env.cfg.models["claude"] = m1_env.cfg.models["claude"].model_copy(update={"vision": False})
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        with pytest.raises(LibraryError, match="不支持图片输入"):
            qa_module.answer_question(
                m1_env.cfg, library, course, "这道题怎么做？", report=lambda _: None, attachments=[att],
            )


def test_d6_6_qa_attachment_section_has_trim_rank(m1_env, monkeypatch):
    """长附件文本在预算紧张时应触发裁剪（trim_rank 不为 None），而不是直接抛 BudgetError。"""
    _run(m1_env)
    long_text = ("阿司匹林临床问题说明。" * 1200).encode("utf-8")
    att = save_attachment(m1_env.cfg.data_dir, m1_env.course_id, "长附件.txt", long_text)

    routes = {
        "QARetrieval": [json.dumps({"knowledge_points": ["K1"], "lectures": []})],
        "QAAnswer": [json.dumps({"found": True, "answer_md": "见 [N1]", "supplement_md": ""}, ensure_ascii=False)],
    }
    monkeypatch.setattr(
        qa_module, "create_provider",
        lambda p: RoutingProvider(routes, p.model_copy(update={"model": "fake"})),
    )
    # 设小一点的 max_context，使完整附件超出预算但裁剪后的短摘要放得下
    for name in ("gemini", "claude"):
        m1_env.cfg.models[name] = m1_env.cfg.models[name].model_copy(
            update={"max_context": 16_000, "max_output": 4_000, "tokens_per_char": 1.0}
        )
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        res = qa_module.answer_question(
            m1_env.cfg, library, course, "长附件里的要点是什么？", report=lambda _: None, attachments=[att],
        )
    assert res["found"] is True
    assert "精简" in res["note"] and "学生上传的附件" in res["note"]


# ---------- D-7：消除 build_evidence / plan_context / course_references N+1 ----------


def test_d7_build_evidence_and_plan_context_avoid_full_deserialization(m1_env, monkeypatch):
    _run(m1_env)
    db = m1_env.cfg.data_dir / "lecture.db"
    with Library(db) as library:
        course = library.update_course(m1_env.course_id, slides="provided")
        store = MaterialStore(library)
        mat = store.add(course, "slides", "药理课件", "s.pdf")
        store.save_pages(mat.id, [
            PageDigest(page_no=i, title=f"第{i}页标题", content_md="长正文" * 50, terms=["受体"])
            for i in range(1, 6)
        ])
        notes = library.notes(m1_env.lecture_id)
        assert notes is not None
        notes.knowledge_points[0].slide_pages = [1, 2]
        library.save_notes(
            m1_env.lecture_id, notes, "fake", "fake",
            pages=[PageRef(mat.id, 1), PageRef(mat.id, 2)],
        )

        # build_evidence 应查 page_titles 而不是把整份课件的 PageDigest（含 content_md）全部反序列化
        scoring = score_course(library, course, ScoringConfig())
        monkeypatch.setattr(
            MaterialStore, "page_digests",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("build_evidence 不应调用 page_digests 全量反序列化")),
        )
        ev = report_input_module.build_evidence(library, course, scoring, Scope())
        p_views = [v for k, v in ev.views.items() if k.startswith("P")]
        assert [v["title"] for v in p_views] == ["第1页标题", "第2页标题"]

        # plan_context 计数已有笔记讲数时不应反序列化 LectureNotes JSON
        monkeypatch.setattr(
            Library, "notes",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("plan_context 不应调用 Library.notes 反序列化")),
        )
        ctx = plan_context(library, course)
        assert ctx["exam_plan_noted"] == 1

        # course_references 应单条 SQL 查出全课程联系，不再逐讲调 references() 造成 N+1
        monkeypatch.setattr(
            CourseMemory, "references",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("course_references 不应逐讲调用 references()")),
        )
        assert CourseMemory(library).course_references(course) == []


def test_d8_report_rank_logs_usage_on_llm_error(m1_env, monkeypatch):
    """考前报告某模型抛 LLMError 但已有用量时，也应写入 llm_call。"""
    _run(m1_env)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        plan = report_module.build_plan(m1_env.cfg, library, course, profiles=["claude"])
        ctx = report_module.prepare_context(m1_env.cfg, library, plan)
        sections = report_input_module.rank_sections(ctx.scoring, ctx.evidence, ctx.statements, ctx.stats)
        monkeypatch.setattr(
            report_module, "create_provider",
            lambda p: FakeProvider([LLMError("截断", Usage(500, 120))], p),
        )
        before_rows = library.cost_summary(course)
        assert not any(r["step"] == "report" for r in before_rows)
        run = report_module._rank_with(ctx, library, "claude", sections, lambda _: None)
        assert run.error
        after_rows = library.cost_summary(course)
        assert len(after_rows) == len(before_rows) + 1
        rows = [r for r in after_rows if r["step"] == "report"]
        assert len(rows) == 1 and rows[0]["calls"] == 1 and rows[0]["input_tokens"] == 500 and rows[0]["output_tokens"] == 120


# ---------- D-8：计费、ASR 与媒体边界 ----------


def test_d8_price_cache_read_zero_falls_back_to_price_in():
    """price_cache_read = 0 或未填沿用 price_in（与 config.example.toml「不清楚可以先填 0」一致）。"""
    usage = Usage(input_tokens=1_000_000, output_tokens=0, cache_read_tokens=500_000)
    zero_cache = make_profile(price_in=4.0, price_out=20.0, price_cache_read=0.0)
    assert zero_cache.estimate_cost(usage) == pytest.approx(1_000_000 * 4.0 / 1e6)

    default_cache = make_profile(price_in=4.0, price_out=20.0)
    assert default_cache.estimate_cost(usage) == pytest.approx(1_000_000 * 4.0 / 1e6)

    explicit_cache = make_profile(price_in=4.0, price_out=20.0, price_cache_read=0.2)
    assert explicit_cache.estimate_cost(usage) == pytest.approx((500_000 * 4.0 + 500_000 * 0.2) / 1e6)


def test_d8_generate_structured_preserves_first_attempt_usage_on_second_llm_error():
    from pydantic import BaseModel

    class M(BaseModel):
        x: int

    provider = FakeProvider(["not json", LLMError("第二次截断", Usage(30, 15))])
    with pytest.raises(LLMError) as info:
        provider.generate_structured([TextPart("hi")], M)
    # 第一次失败消耗 (10, 5)，第二次抛出消耗 (30, 15)，合计应为 (40, 20)
    assert info.value.usage == Usage(40, 20)


def test_d8_extract_and_report_log_usage_on_partial_or_llm_error(tmp_path: Path):
    # 多窗口 extract 第 1 窗成功、第 2 窗失败：on_call 应记下第 1 窗及第 2 窗失败前的用量
    profile = make_profile(max_context=12_000, max_output=4_000, tokens_per_char=1.0)
    provider = FakeProvider([
        json.dumps(LECTURE_NOTES, ensure_ascii=False),
        LLMError("第二段超时", Usage(120, 30)),
    ], profile)
    segs = [Segment(i * 1000, i * 1000 + 500, "这是一段很长的课堂讲解内容" * 12) for i in range(60)]
    logged: list[tuple[ModelProfile, Usage]] = []

    with pytest.raises(LLMError, match="第二段超时"):
        extract_module.extract_lecture(
            provider, segs, [], CourseSettings(),
            on_call=lambda p, u: logged.append((p, u)),
        )
    assert len(logged) == 2
    assert logged[0][1] == Usage(10, 5)
    assert logged[1][1] == Usage(120, 30)


def test_d8_required_repos_auto_returns_local_models(example_config: Path):
    cfg = load_config(example_config)
    repos = asr_models.required_repos(cfg, "auto")
    assert asr_models.FUNASR_REPOS["paraformer-zh"] in repos
    assert asr_models.QWEN3_REPOS[cfg.asr.qwen3_size] in repos
    assert len(repos) == len(set(repos))


def test_d8_qwen3_selects_dtype_for_cpu_and_legacy_gpu():
    from lecture_analyzer.asr import qwen3_backend

    fake_torch = SimpleNamespace(
        bfloat16="bf16",
        float16="fp16",
        float32="fp32",
        cuda=SimpleNamespace(is_available=lambda: True, is_bf16_supported=lambda: False),
    )
    assert qwen3_backend._preferred_dtype(fake_torch, "cpu") == "fp32"
    assert qwen3_backend._preferred_dtype(fake_torch, "cuda:0") == "fp16"

    fake_torch_bf16 = SimpleNamespace(
        bfloat16="bf16",
        float16="fp16",
        float32="fp32",
        cuda=SimpleNamespace(is_available=lambda: True, is_bf16_supported=lambda: True),
    )
    assert qwen3_backend._preferred_dtype(fake_torch_bf16, "cuda:0") == "bf16"


def test_d8_media_ffmpeg_timeout_and_non_positive_max_seconds(tmp_path: Path, monkeypatch):
    def timeout_run(*args, **kwargs):
        assert kwargs.get("timeout") is not None
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs["timeout"])

    monkeypatch.setattr(media.subprocess, "run", timeout_run)
    with pytest.raises(media.MediaError, match="超时"):
        media.run_ffmpeg(["-version"])

    dummy = tmp_path / "a.wav"
    dummy.write_bytes(b"0")
    with pytest.raises(media.MediaError, match="大于 0"):
        media.extract_audio(dummy, tmp_path / "out.wav", max_seconds=0)
    with pytest.raises(media.MediaError, match="大于 0"):
        media.extract_audio(dummy, tmp_path / "out.wav", max_seconds=-5)
    with pytest.raises(media.MediaError, match="不能为负"):
        media.extract_audio(dummy, tmp_path / "out.wav", start_seconds=-1)
