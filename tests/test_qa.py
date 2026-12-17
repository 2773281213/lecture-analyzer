"""问答：检索相关知识点 → 代码整理证据（含笔记要点 N、转写片段 T）→ 回答，以及作为后台任务连续追问。"""

import json

import pytest

from lecture_analyzer.asr.base import Segment
from lecture_analyzer.conversations import QAStore, QATurn
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.job_handlers import run_job
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.library import Library, LibraryError
from lecture_analyzer.llm import LLMError
from lecture_analyzer.pipeline import qa as qa_module
from lecture_analyzer.pipeline.qa import answer_question, clean_citations, transcript_excerpt

from .conftest import RoutingProvider
from .test_pipeline_run import _run


def _fake_models(monkeypatch, retrieval: dict, answer: dict) -> list[RoutingProvider]:
    routes = {"QARetrieval": [json.dumps(retrieval, ensure_ascii=False)],
              "QAAnswer": [json.dumps(answer, ensure_ascii=False)]}
    created: list[RoutingProvider] = []

    def fake(profile):
        provider = RoutingProvider(routes, profile.model_copy(update={"model": f"fake-{profile.name}"}))
        created.append(provider)
        return provider

    monkeypatch.setattr(qa_module, "create_provider", fake)
    return created


def _inputs(created: list[RoutingProvider]) -> tuple[str, str]:
    """（检索的输入，回答的输入）。"""
    calls = [call for provider in created for call in provider.calls]
    by_schema = {call["schema"].__name__: call["parts"][0].text for call in calls}
    return by_schema["QARetrieval"], by_schema["QAAnswer"]


def test_answer_with_evidence_and_citations(m1_env, monkeypatch):
    _run(m1_env)
    created = _fake_models(
        monkeypatch, {"knowledge_points": ["K1", "K99", "k1"], "lectures": [3, 9]},
        {"found": True, "answer_md": "小于 75 mg 抗血凝 [N1][T1, Q1]，老师说期末会考 [K1][Q9]",
         "supplement_md": "大剂量还可以解热镇痛 [N1]"},
    )
    history = [QATurn(1, m1_env.course_id, None, 1, "阿司匹林是什么药？", {"answer_md": "解热镇痛药", "kps": [
        {"key": 1, "name": "阿司匹林的剂量分段"}]}, ["fake"], "2026-10-15T10:00:00")]
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        result = answer_question(m1_env.cfg, library, course, "  三段剂量分别是什么？ ", None, history,
                                 report=lambda _: None)
        costs = {row["step"] for row in library.cost_summary(course)}
    assert result["answer_md"] == "小于 75 mg 抗血凝 [N1][T1]，老师说期末会考"  # 不存在的编号去掉，连排最多留 2 个
    assert result["supplement_md"] == "大剂量还可以解热镇痛"  # 补充部分不写证据编号
    assert result["found"] and result["kps"] == [{"key": 1, "name": "阿司匹林的剂量分段"}]
    assert result["lectures"] == [3] and result["scope"] is None and result["question"] == "三段剂量分别是什么？"
    assert set(result["evidence"]) == {"N1", "T1", "Q1"}  # 只保留回答引用的证据
    note, excerpt, quote = (result["evidence"][key] for key in ("N1", "T1", "Q1"))
    assert note["lecture_id"] == m1_env.lecture_id and "抗血凝" in note["summary_md"] and note["t"] == 2000
    assert excerpt["text"] == "这个期末一定会考， 大家记住阿司匹林的三段剂量。" and excerpt["t"] == 1000
    assert quote["quote"] == "这个期末一定会考"
    models = {"retrieve": m1_env.cfg.profile_for_step("qa_retrieve").model, "answer": "claude-opus-5-5"}
    assert result["models"] == models  # 记录配置里的型号（与其他步骤一致）
    assert {"qa_retrieve", "qa"} <= costs

    retrieval_input, answer_input = _inputs(created)
    assert "[K1] 阿司匹林的剂量分段｜药理学总论｜第 3 讲" in retrieval_input
    assert "涉及知识点：K1" in retrieval_input and "整门课（共 1 讲）" in retrieval_input
    assert "[T1] K1 · 第3讲 00:01：这个期末一定会考" in answer_input
    assert "「这个期末一定会考」" in answer_input and "编造的一句话" not in answer_input  # 只用校验通过的原话
    assert "第 3 讲「量效关系」：回顾受体；阿司匹林的三段剂量" in answer_input  # 针对整讲提问时带上大纲


def test_lecture_scope_and_nothing_found(m1_env, monkeypatch):
    _run(m1_env)
    created = _fake_models(monkeypatch, {"knowledge_points": [], "lectures": []},
                           {"found": False, "answer_md": "课程内容里没有提到。", "supplement_md": ""})
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        lecture = library.lecture_by_id(m1_env.lecture_id)
        result = answer_question(m1_env.cfg, library, course, "期中考试在哪天？", lecture, report=lambda _: None)
        assert result["scope"] == {"lecture_id": lecture.id, "seq": 3}
        assert not result["found"] and result["evidence"] == {} and result["kps"] == []
        _, answer_input = _inputs(created)
        assert "只限第 3 讲「量效关系」" in answer_input and "（没有找到相关的知识点）" in answer_input

        other = library.add_course("病毒学", CourseSettings())
        with pytest.raises(LibraryError, match="不属于"):
            answer_question(m1_env.cfg, library, other, "问题", lecture, report=lambda _: None)
        with pytest.raises(LibraryError, match="还没有整合进课程记忆"):
            answer_question(m1_env.cfg, library, other, "问题", report=lambda _: None)
        with pytest.raises(LibraryError, match="不能为空"):
            answer_question(m1_env.cfg, library, course, "   ", report=lambda _: None)


def test_qa_jobs_continue_a_thread(m1_env, monkeypatch):
    _run(m1_env)
    created = _fake_models(monkeypatch, {"knowledge_points": ["K1"], "lectures": []},
                           {"found": True, "answer_md": "三段剂量 [N1]", "supplement_md": ""})
    db = m1_env.cfg.data_dir / "lecture.db"
    for question in ("阿司匹林的剂量怎么分？", "那大剂量呢？"):
        with Library(db) as library:
            course = library.course_by_id(m1_env.course_id)
            job = JobStore(library).add(course, "qa", {"thread": 1, "question": question,
                                                       "lecture_id": m1_env.lecture_id})
        run_job(m1_env.cfg, db, job.id)
    with Library(db) as library:
        course = library.course_by_id(m1_env.course_id)
        finished = JobStore(library).get(job.id)
        turns = QAStore(library).thread(course, 1)
    assert finished.state == "done", finished.error
    assert finished.result["url"] == f"/courses/{m1_env.course_id}/qa?thread=1#qa-{turns[-1].id}"
    assert [t.question for t in turns] == ["阿司匹林的剂量怎么分？", "那大剂量呢？"]
    assert turns[1].lecture_id == m1_env.lecture_id and turns[1].models[1] == "claude-opus-5-5"
    follow_up_retrieval = [call["parts"][0].text for provider in created for call in provider.calls
                           if call["schema"].__name__ == "QARetrieval"][-1]
    assert "问：阿司匹林的剂量怎么分？" in follow_up_retrieval  # 追问时带上之前的对话


def test_retrieval_failure_falls_back_to_lexical_hits(m1_env, monkeypatch):
    """检索模型不可用时，用问题里的知识点名称兜底；问题点名第 3 讲时补上范围。"""
    _run(m1_env)
    routes = {
        "QARetrieval": [LLMError("检索模型暂时不可用")],
        "QAAnswer": [json.dumps({"found": True, "answer_md": "见 [N1]", "supplement_md": ""}, ensure_ascii=False)],
    }
    monkeypatch.setattr(qa_module, "create_provider",
                        lambda profile: RoutingProvider(routes, profile.model_copy(update={"model": "fake"})))
    messages: list[str] = []
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        result = answer_question(m1_env.cfg, library, course, "第 3 讲的阿司匹林的剂量分段怎么复习？",
                                 report=messages.append)
    assert result["retrieval_fallback"] is True
    assert result["kps"] == [{"key": 1, "name": "阿司匹林的剂量分段"}]
    assert result["lectures"] == [3] and "N1" in result["evidence"]
    assert any("检索模型不可用" in message and "检索模型暂时不可用" in message for message in messages)


def test_retrieval_failure_without_lexical_hits_still_fails(m1_env, monkeypatch):
    """没有词法命中时不做兜底：保留原来的失败，不静默生成没有课程依据的回答。"""
    _run(m1_env)
    routes = {"QARetrieval": [LLMError("检索模型暂时不可用")],
              "QAAnswer": [json.dumps({"found": True, "answer_md": "见 [N1]", "supplement_md": ""},
                                      ensure_ascii=False)]}
    monkeypatch.setattr(qa_module, "create_provider",
                        lambda profile: RoutingProvider(routes, profile.model_copy(update={"model": "fake"})))
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        with pytest.raises(LLMError, match="检索模型暂时不可用"):
            answer_question(m1_env.cfg, library, course, "期中考试在哪天？", report=lambda _: None)


def test_found_without_citations_is_flagged(m1_env, monkeypatch):
    """声称找到依据却没有任何有效编号时保留回答，但结果要标记出来，供页面警告。"""
    _run(m1_env)
    _fake_models(
        monkeypatch, {"knowledge_points": ["K1"], "lectures": []},
        {"found": True, "answer_md": "阿司匹林小剂量抗血凝。", "supplement_md": ""},
    )
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        result = answer_question(m1_env.cfg, library, course, "阿司匹林的剂量怎么分？", report=lambda _: None)
    assert result["found"] is True and result["evidence"] == {} and result["citation_ok"] is False


def test_follow_up_uses_tutor_final_answer_and_keeps_more_than_200_chars(m1_env, monkeypatch):
    """引导思考的完整答案要进入追问上下文；普通回答的摘要也不能只取前 200 字。"""
    _run(m1_env)
    tutor_history = [QATurn(
        1, m1_env.course_id, None, 1, "阿司匹林的剂量怎么分？",
        {"answer_md": "先想想剂量分段。", "final_answer_md": "完整答案：小剂量抗血凝，大剂量解热镇痛。",
         "kps": [{"key": 1, "name": "阿司匹林的剂量分段"}]},
        ["fake"], "2026-10-15T10:00:00",
    )]
    created = _fake_models(
        monkeypatch, {"knowledge_points": ["K1"], "lectures": []},
        {"found": False, "answer_md": "课程内容里没有提到。", "supplement_md": ""},
    )
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        answer_question(m1_env.cfg, library, course, "那大剂量呢？", None, tutor_history, report=lambda _: None)

    retrieval_input, answer_input = _inputs(created)
    assert "完整答案：小剂量抗血凝" in retrieval_input  # 不是只看到引导语
    assert "完整答案：小剂量抗血凝" in answer_input

    long_answer = "开头。" + "铺" * 260 + "第 200 字之后的关键词。"
    normal_history = [QATurn(
        2, m1_env.course_id, None, 2, "上一问", {"answer_md": long_answer, "kps": []}, ["fake"],
        "2026-10-15T10:01:00",
    )]
    created = _fake_models(
        monkeypatch, {"knowledge_points": ["K1"], "lectures": []},
        {"found": False, "answer_md": "课程内容里没有提到。", "supplement_md": ""},
    )
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        answer_question(m1_env.cfg, library, course, "继续问", None, normal_history, report=lambda _: None)

    retrieval_input, _ = _inputs(created)
    assert "第 200 字之后的关键词" in retrieval_input


def test_clean_citations_and_excerpt():
    text, cited = clean_citations("见 [n1]、[T2，Q3] 和 [K4] [M 5][x]", {"N1", "T2", "M5"})
    # 第九轮复核：整组引用删净后，两侧原有的空格压成一个（不再留「和  [M5]」这样的双空格）
    assert text == "见 [N1]、[T2] 和 [M5][x]" and cited == ["N1", "T2", "M5"]
    segments = [Segment(i * 1000, i * 1000 + 900, f"第{i}句话。") for i in range(10)]
    excerpt, start = transcript_excerpt(segments, 5, limit=12)
    assert excerpt == "第3句话。 第4句话。" and start == 3000  # 从前一句开始，到字数上限为止
    assert transcript_excerpt(segments, 1, limit=3)[0] == "第0句话。"  # 至少取一句


def test_qa_schema_descriptions_leave_conditional_rules_to_prompts():
    """H-13：schema 描述只写类型和取值，留空条件与编号格式规则只写在系统提示词里。"""
    from lecture_analyzer.schemas import QAAnswer, QAItemAnswer

    choice = QAItemAnswer.model_fields["choice"].description
    assert "客观题填答案" in choice and "何时留空见系统提示词" in choice
    assert "basis" not in choice and "不是客观题" not in choice and "留空" not in choice.replace("何时留空", "")

    found = QAAnswer.model_fields["found"].description
    assert "课程内容或附件" in found  # 与 prompts/qa_answer.md 的 found 口径一致

    answer_md = QAAnswer.model_fields["answer_md"].description
    assert "回答正文（Markdown）" in answer_md and "证据编号的写法见系统提示词" in answer_md
    assert "方括号" not in answer_md and "每处依据" not in answer_md and "每段" not in answer_md
