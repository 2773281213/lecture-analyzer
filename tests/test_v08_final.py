"""发布前最后一版：总复习 / 考前报告卡片上的「提问」入口。

覆盖：
- 两种卡片头都带 no-print 的「提问」链接，地址带知识点编号，不开新标签；
- 提问页 ?kp= 只在「有课程记忆 + 查得到本课这个知识点 + 新对话」时预填并聚焦，不自动提交；
- 考前报告只有对得上知识点的考点才有「提问」，找不到时不预填。
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from lecture_analyzer.conversations import QAStore
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.library import Library
from lecture_analyzer.reports import ReportStore

from .test_pipeline_run import _run
from .test_web_analysis import _client


def _seed_report(env, points: list[dict], version: int = 2) -> int:
    result = {"version": version, "course": "药理学", "generated_at": "2026-12-05T09:00:00", "models": [],
              "warnings": [], "scope": {"lectures": [], "materials": []}, "points": points, "excluded": []}
    with Library(env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(env.course_id)
        return ReportStore(library).add(course, "考前报告", {}, result, ["fake"])


def _ask_link(course_id: int, key: int) -> str:
    return f'<a class="appear no-print" href="/courses/{course_id}/qa?kp={key}">提问</a>'


def _question_box(page: str) -> str:
    start = page.index('<textarea name="question"')
    return page[start:page.index("</textarea>", start)]


def test_review_card_ask_link_prefills_new_conversation_only(m1_env):
    """总复习卡片上有「提问」，?kp= 预填知识点名并聚焦；不自动提交；查不到知识点或不是新对话时不预填。"""
    _run(m1_env)
    client = _client(m1_env)
    review = client.get(f"/courses/{m1_env.course_id}/review").text
    # 链接的确切形态就说明了它不带 target="_blank"（桌面版只有一个窗口）
    assert _ask_link(m1_env.course_id, 1) in review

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
    """查不到的知识点编号、已经在聊的对话都不预填：提问框保持空、不抢焦点。"""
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
