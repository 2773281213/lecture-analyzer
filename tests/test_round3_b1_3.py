"""第三轮第 1 批 B1-3 测试：转写页内过滤、播放快捷键与单节倍速、问答 Ctrl+Enter 与删空失败对话、引用正则修复。"""

from __future__ import annotations

import json

from lecture_analyzer.library import Library
from lecture_analyzer.llm import LLMError
from lecture_analyzer.pipeline import qa as qa_module
from lecture_analyzer.pipeline.qa import answer_question, clean_citations
from lecture_analyzer.web.rendering import cite_links, render_markdown

from .conftest import RoutingProvider
from .test_pipeline_run import _run
from .test_web import _post
from .test_web_analysis import _client


def test_d6_2_clean_citations_preserves_terms_and_code_blocks():
    """D-6(②) 回归：clean_citations 不误删 [H1]/[B12] 等术语，且保护代码段里的 [N1]/[M1]/[T1]。"""
    text = (
        "抗组胺药作用于 [H1] 受体，缺乏维生素 [B12]；"
        "代码 `[N1]` 和\n```\n[M1][T1]\n```\n保留，但无效引用 [Q9] 和 [K1] 去掉，有效 [N1] 保留。"
    )
    cleaned, cited = clean_citations(text, {"N1"})
    assert "[H1]" in cleaned
    assert "[B12]" in cleaned
    assert "`[N1]`" in cleaned
    assert "[M1][T1]" in cleaned
    assert "[Q9]" not in cleaned and "[K1]" not in cleaned
    assert "[N1]" in cleaned
    assert cited == ["N1"]


def test_d6_2_supplement_preserves_non_evidence_medical_terms(m1_env, monkeypatch):
    """D-6(②) 回归：问答补充中仅移除本次实际证据编号（如 [N1]），保留 [H1]/[M1]/[B12] 等术语。"""
    _run(m1_env)
    routes = {
        "QARetrieval": [json.dumps({"knowledge_points": ["K1"], "lectures": []})],
        "QAAnswer": [json.dumps({
            "found": True,
            "answer_md": "抗血凝 [N1]，作用不同于 [H1] 受体。",
            "supplement_md": "与 [H1] 受体、[M1] 巨噬细胞及维生素 [B12] 无直接关系 [N1]。",
        }, ensure_ascii=False)],
    }
    monkeypatch.setattr(
        qa_module, "create_provider",
        lambda p: RoutingProvider(routes, p.model_copy(update={"model": "fake"})),
    )
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        res = answer_question(m1_env.cfg, library, course, "阿司匹林和组胺有关系吗？", report=lambda _: None)
    assert "[H1]" in res["answer_md"] and "[N1]" in res["answer_md"]
    assert "[H1]" in res["supplement_md"] and "[M1]" in res["supplement_md"] and "[B12]" in res["supplement_md"]
    assert "[N1]" not in res["supplement_md"]


def test_d6_2_cite_links_skips_code_elements():
    """D-6(②) 回归：cite_links 渲染出处链接时必须跳过 <code> 标签内部。"""
    evidence = {"N1": {"id": "N1", "name": "阿司匹林", "lecture_id": 1, "seq": 1, "t": 1000}}
    html = render_markdown("正文见 [N1]，行内代码 `[N1]`，代码块：\n\n```\n[N1]\n```")
    linked = str(cite_links(html, evidence))
    assert linked.count('class="cite"') == 1
    assert "<code>[N1]</code>" in linked
    assert "<pre><code>[N1]\n</code></pre>" in linked


def test_c6_empty_failed_qa_thread_appears_in_sidebar_and_can_be_deleted(m1_env, monkeypatch):
    """C-6 回归：新对话首问失败且无成功轮次时，侧栏和页面均可见且可彻底删除。"""
    _run(m1_env)
    routes = {"QARetrieval": [LLMError("上游限流")]}
    monkeypatch.setattr(
        qa_module, "create_provider",
        lambda p: RoutingProvider(routes, p.model_copy(update={"model": "fake"})),
    )
    client = _client(m1_env)
    course_qa = f"/courses/{m1_env.course_id}/qa"
    asked = _post(client, course_qa, question="首问失败测试问题")
    assert asked.headers["location"] == f"{course_qa}?thread=1"

    page = client.get(asked.headers["location"]).text
    assert "没有答成" in page
    assert f'/courses/{m1_env.course_id}/qa/1/delete' in page
    assert "删除这段对话" in page
    assert "首问失败测试问题" in page and "未答成" in page
    assert "Ctrl+Enter" in page

    # 删除后，空失败对话与失败任务均不再残留
    deleted = _post(client, f"/courses/{m1_env.course_id}/qa/1/delete")
    assert deleted.status_code == 303
    after = client.get(f"{course_qa}?thread=1").text
    assert "首问失败测试问题" not in after
    assert "还没有对话" in client.get(course_qa).text


def test_c4_b2_lecture_page_renders_transcript_filter_and_single_part_speed_bar(m1_env):
    """A-1(页内) / B-2 / C-4：讲阅读页渲染转写实时过滤框、单节倍速切换栏与快捷键提示。"""
    _run(m1_env)
    client = _client(m1_env)
    html = client.get(f"/lectures/{m1_env.lecture_id}").text
    assert 'id="transcript-filter"' in html
    assert 'id="transcript-filter-clear"' in html
    assert 'id="player-speed-bar"' in html
    assert 'data-rate="1.5"' in html
    assert "空格 播放" in html
