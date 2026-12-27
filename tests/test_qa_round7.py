"""第七轮：提问交互、导出、回答风格、预览/只答部分题、DOCX 增强与扫描件逐题。"""

from __future__ import annotations

import base64
import io
import json
import re
import zipfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

import pymupdf
import pytest
from fastapi.testclient import TestClient

from lecture_analyzer.conversations import QAStore
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.exam_plans import ExamPlan, ExamPlanStore, PlanQuestionType, PlanRule
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.library import Library, LibraryError
from lecture_analyzer.pipeline import qa as qa_module
from lecture_analyzer.pipeline.qa import (
    DEFAULT_ATTACHMENT_QUESTION,
    STYLE_INSTRUCTIONS,
    answer_question,
    preview_homework,
)
from lecture_analyzer.pipeline.qa_export import merge_thread_questions, render_qa_docx, render_qa_markdown
from lecture_analyzer.pipeline.qa_questions import split_homework_questions
from lecture_analyzer.qa_attachments import StoredAttachment, read_attachments, save_attachment

from .conftest import RoutingProvider, make_profile
from .test_pipeline_run import _run
from .test_qa_multi import (
    PHARM_QUESTIONS,
    DynamicMultiProvider,
    _attachment,
    _essay,
    _seed_course,
    _turn,
    _virology_form,
)
from .test_web_analysis import _client

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aF9sAAAAASUVORK5CYII="
)


def _csrf(client: TestClient) -> str:
    return client.app.state.csrf_token


def _run_answer(m1_env, monkeypatch, provider, question: str, attachment=None, history=(),
                course_id=None, workers: int = 1, **kwargs):
    monkeypatch.setattr(qa_module, "create_provider", lambda _profile: provider)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(course_id or m1_env.course_id)
        attachments = [attachment] if attachment is not None else []
        return answer_question(m1_env.cfg, library, course, question, report=lambda _: None,
                               history=list(history), attachments=attachments, workers=workers, **kwargs)


def _make_blank_pdf(path: Path, pages: int) -> bytes:
    doc = pymupdf.open()
    try:
        for _ in range(pages):
            doc.new_page(width=200, height=200)
        data = doc.tobytes()
    finally:
        doc.close()
    path.write_bytes(data)
    return data


# ---------- 第 1 批：R7-3 回答风格与题型/考试方案 + R7-4 预览/只答部分题/前缀顺序 ----------


def test_r7_3_single_default_prompt_unchanged_and_style_rules(m1_env, monkeypatch):
    _run(m1_env)
    created: list[RoutingProvider] = []

    def fake(profile):
        routes = {
            "QARetrieval": [json.dumps({"knowledge_points": ["K1"], "lectures": []})],
            "QAAnswer": [json.dumps({"found": True, "answer_md": "阿司匹林三段剂量 [N1]", "supplement_md": ""})],
        }
        provider = RoutingProvider(routes, profile.model_copy(update={"model": f"fake-{profile.name}"}))
        created.append(provider)
        return provider

    monkeypatch.setattr(qa_module, "create_provider", fake)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        default_res = answer_question(m1_env.cfg, library, course, "三段剂量分别是什么？", report=lambda _: None)
        concise_res = answer_question(m1_env.cfg, library, course, "三段剂量分别是什么？",
                                      report=lambda _: None, answer_style="concise")
        auto_concise = answer_question(m1_env.cfg, library, course, "请给三段剂量的简练标准答案",
                                       report=lambda _: None)
        auto_detailed = answer_question(m1_env.cfg, library, course, "三段剂量请详细讲解一下",
                                        report=lambda _: None)
    answer_systems = [
        call["system"] for provider in created for call in provider.calls
        if call["schema"].__name__ == "QAAnswer"
    ]
    assert "【回答风格" not in answer_systems[0]
    assert "answer_style" not in default_res
    assert STYLE_INSTRUCTIONS["concise"] in answer_systems[1]
    assert concise_res["answer_style"] == "concise" and concise_res["answer_style_source"] == "select"
    assert STYLE_INSTRUCTIONS["concise"] in answer_systems[2]
    assert auto_concise["answer_style"] == "concise" and auto_concise["answer_style_source"] == "question"
    assert STYLE_INSTRUCTIONS["detailed"] in answer_systems[3]
    assert auto_detailed["answer_style"] == "detailed" and auto_detailed["answer_style_source"] == "question"


def test_r7_3_question_types_and_exam_plan_multi(m1_env, monkeypatch):
    text = (
        "药理学综合练习作业\n"
        "一、名词解释\n"
        "1、首过消除的药理学含义是什么？\n"
        "二、简答题\n"
        "1、简述抗高血压药物分类及代表药物。\n"
        "三、论述题\n"
        "1、论述临床如何根据血栓形成过程应用抗血栓药物。\n"
        "四、单选题\n"
        "1、急性心绞痛发作期首选药物是（ ）\n"
        "A. 硝酸甘油\nB. 阿托品\n"
    )
    qs = split_homework_questions(text)
    assert [q.question_type for q in qs] == ["term", "short", "essay", "choice"]

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        plan = ExamPlan(
            exam_form="闭卷笔试",
            question_types=[PlanQuestionType(name="名词解释", count=5, points_each=3)],
            answer_rules=[PlanRule(question_type="名词解释", text="先给准确定义，再补一句代表药例子")],
        )
        store = ExamPlanStore(library)
        store.save_draft(course, plan, "fake")
        store.confirm(course)
        attachment = _attachment(m1_env.tmp_path / "typed_hw.txt", course.id, text)
    provider = DynamicMultiProvider({1: [5], 2: [46], 3: [38], 4: [44]})
    result = _run_answer(m1_env, monkeypatch, provider, "回答这份作业", attachment, course_id=course.id,
                         answer_style="concise")
    answer_calls = [call for call in provider.calls if call["schema"].__name__ == "QAAnswerBatch"]
    assert answer_calls
    assert "先给准确定义，再补一句代表药例子" in answer_calls[0]["system"]
    assert "每题如标明了题型" in answer_calls[0]["system"]
    assert STYLE_INSTRUCTIONS["concise"] in answer_calls[0]["system"]
    combined_input = "\n".join(call["parts"][0].text for call in answer_calls)
    assert "题型：名词解释" in combined_input
    assert "题型：简答题" in combined_input
    assert "题型：论述题" in combined_input
    assert "题型：选择题" in combined_input
    assert [item.get("question_type") for item in result["questions"]] == ["term", "short", "essay", "choice"]
    assert result["answer_style"] == "concise"


def test_r7_4_question_range_and_subset_ask_on_new_homework(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        viro_att = _attachment(m1_env.tmp_path / "viro100.txt", course.id, _virology_form())
        pharm_att = _attachment(m1_env.tmp_path / "pharm10.txt", course.id,
                                "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    mapping = {i: [43] for i in range(1, 101)}
    provider = DynamicMultiProvider(mapping)
    result = _run_answer(m1_env, monkeypatch, provider, "回答指定题目", viro_att,
                         course_id=course.id, question_range="1-10, 27-36")
    r_calls = [call for call in provider.calls if call["schema"].__name__ == "QARetrievalBatch"]
    a_calls = [call for call in provider.calls if call["schema"].__name__ == "QAAnswerBatch"]
    assert len(r_calls) == 1 and len(a_calls) == 2
    assert [item["index"] for item in result["questions"]] == [*range(1, 11), *range(27, 37)]
    assert result["question_count"] == 20 and result["filtered_from"] == 100

    # 问题框明确「只答第 9、10 题」时，新上传附件也只答 2 题
    provider2 = DynamicMultiProvider({9: [43, 44], 10: [67]})
    res2 = _run_answer(m1_env, monkeypatch, provider2, "只答第 9、10 题", pharm_att, course_id=course.id)
    assert [item["index"] for item in res2["questions"]] == [9, 10]
    assert res2["filtered_from"] == 10

    # 不存在的题号范围应明确报错
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        c = library.course_by_id(course.id)
        with pytest.raises(LibraryError, match="题号范围"):
            answer_question(m1_env.cfg, library, c, "回答", attachments=[pharm_att],
                            report=lambda _: None, question_range="999")


def test_r7_4_retrieve_batch_prefix_stable_across_batches(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        # 45 道选择题 → 3 批检索（20 + 20 + 5），最后一批题数不同，system 仍应逐字一致
        lines = ["一. 单选题（共45题，100分）"]
        for i in range(1, 46):
            lines += [f"{i}. (单选题) 病毒学第 {i} 题的题干内容？", "A. 选项一", "B. 选项二"]
        att = _attachment(m1_env.tmp_path / "viro45.txt", course.id, "\n".join(lines))
    provider = DynamicMultiProvider({i: [43] for i in range(1, 46)})
    _run_answer(m1_env, monkeypatch, provider, "回答全部", att, course_id=course.id)
    r_calls = [call for call in provider.calls if call["schema"].__name__ == "QARetrievalBatch"]
    assert len(r_calls) == 3
    assert len({call["system"] for call in r_calls}) == 1
    prefixes = [call["parts"][0].text.split("## 本批题目")[0] for call in r_calls]
    assert len(set(prefixes)) == 1
    assert "## 课程知识点" in prefixes[0] and "## 各讲大纲" in prefixes[0]


def test_r7_4_preview_endpoint_and_blank_question_with_attachment(m1_env):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
    client = _client(m1_env)
    token = _csrf(client)
    viro = save_attachment(m1_env.cfg.data_dir, course.id, "viro.txt", _virology_form().encode("utf-8"))
    png = save_attachment(m1_env.cfg.data_dir, course.id, "one.png", TINY_PNG)
    scan_bytes = _make_blank_pdf(m1_env.tmp_path / "scan2.pdf", pages=2)
    scan = save_attachment(m1_env.cfg.data_dir, course.id, "scan2.pdf", scan_bytes)

    # 无 CSRF 令牌被拒绝
    bad = client.post(f"/courses/{course.id}/qa/preview", json={"attachments": [viro.id]})
    assert bad.status_code == 403

    # 100 题整卷与指定范围预览
    resp = client.post(f"/courses/{course.id}/qa/preview",
                       headers={"X-CSRF": token}, json={"attachments": [viro.id]})
    assert resp.status_code == 200
    preview = resp.json()["preview"]
    assert preview["mode"] == "multi" and preview["question_count"] == 100
    assert preview["retrieve_calls"] == 5 and preview["answer_calls"] == 10

    resp_sub = client.post(f"/courses/{course.id}/qa/preview", headers={"X-CSRF": token},
                           json={"attachments": [viro.id], "question_range": "1-10, 27-36"})
    sub = resp_sub.json()["preview"]
    assert sub["selected_count"] == 20 and sub["retrieve_calls"] == 1 and sub["answer_calls"] == 2

    # 单张图片不触发扫描件逐题提示；2 页扫描 PDF 提示 scanned
    one_img = preview_homework(m1_env.cfg, [png])
    assert one_img["mode"] == "single"
    two_scan = preview_homework(m1_env.cfg, [scan])
    assert two_scan["mode"] == "scanned" and two_scan["scanned_pages"] == 2

    # 有附件时允许空问题框提交（自动补默认提示）；无附件时仍 400
    empty_no_att = client.post(f"/courses/{course.id}/qa", data={"csrf": token, "question": "   "})
    assert empty_no_att.status_code == 400

    ok_att = client.post(
        f"/courses/{course.id}/qa",
        data={"csrf": token, "question": "", "attachment": viro.id,
              "answer_style": "concise", "question_range": "1-5"},
        follow_redirects=False,
    )
    assert ok_att.status_code == 303
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        jobs = JobStore(library).of_kind(library.course_by_id(course.id), "qa")
        assert jobs[-1].params["question"] == DEFAULT_ATTACHMENT_QUESTION
        assert jobs[-1].params["answer_style"] == "concise"
        assert jobs[-1].params["question_range"] == "1-5"

    # 页面按显式 select 沿用 answer_style_default；question 自动识别的不沿用
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        c = library.course_by_id(course.id)
        store = QAStore(library)
        base = {"question": "问", "answer_md": "答", "supplement_md": "", "found": True,
                "kps": [], "lectures": [], "scope": None, "evidence": {}, "attachments": [],
                "models": {"retrieve": "m", "answer": "m"}, "note": ""}
        store.add(c, None, 10, "问", {**base, "answer_style": "concise", "answer_style_source": "select"}, ["m"])
        store.add(c, None, 11, "问", {**base, "answer_style": "concise", "answer_style_source": "question"}, ["m"])
    p_sel = client.get(f"/courses/{course.id}/qa?thread=10").text
    p_auto = client.get(f"/courses/{course.id}/qa?thread=11").text
    assert '<option value="concise" selected>' in p_sel
    assert '<option value="concise" selected>' not in p_auto


# ---------- 第 2 批：R7-1 页内重答与筛选 + R7-2 Markdown / Word 导出与合并 ----------


def test_r7_1_reask_validation_and_bulk_cap(m1_env):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        other = library.add_course("其他课", CourseSettings(subject="其他"))
        other_lec = library.add_lecture(other, 1, [m1_env.media], title="别课第1讲")
        lectures = {lec.seq: lec for lec in library.lectures(course)}
        store = QAStore(library)
        questions = [
            {"index": 1, "label": "一、1", "question": "第一部分题1", "shared": "", "is_choice": False,
             "kps": [{"key": 51, "name": "哮喘"}], "answer_md": "答1 [N1]", "supplement_md": "",
             "choice": "", "inferred_choice": "", "inferred_md": "", "basis": "course",
             "evidence": ["N1"], "citation_ok": True},
            {"index": 2, "label": "二、1", "question": "第二部分题1", "shared": "", "is_choice": False,
             "kps": [], "answer_md": "课程中没有找到依据。", "supplement_md": "",
             "choice": "", "inferred_choice": "", "inferred_md": "", "basis": "none",
             "evidence": [], "citation_ok": True},
        ]
        # 追加 34 道未找到题测试 30 题上限
        for idx in range(3, 37):
            questions.append({
                "index": idx, "label": f"二、{idx - 1}", "question": f"题目{idx}", "shared": "",
                "is_choice": False, "kps": [], "answer_md": "课程中没有找到依据。", "supplement_md": "",
                "choice": "", "inferred_choice": "", "inferred_md": "", "basis": "none",
                "evidence": [], "citation_ok": True,
            })
        res = {
            "question": "整份作业", "answer_md": "合并", "supplement_md": "", "found": True,
            "kps": [], "lectures": [], "scope": None,
            "evidence": {"N1": {"id": "N1", "label": "第1讲笔记", "name": "哮喘", "summary_md": "要点",
                                "seq": 1, "lecture_id": lectures[1].id, "note_index": 1, "t": 1000}},
            "attachments": [], "models": {"retrieve": "m", "answer": "m"}, "note": "",
            "multi": True, "question_count": len(questions), "questions": questions,
            "coverage": {"total": len(questions), "grounded": 1, "inferred": 0,
                         "missing": len(questions) - 1, "failed": 0},
        }
        turn_id = store.add(course, None, 1, "整份作业", res, ["m"])
        lec8_id, lec9_id = lectures[8].id, lectures[9].id
        unready_lec_id = lectures[10].id  # PHARM_PLAN 没有第 10 讲，未整合进课程记忆

    client = _client(m1_env)
    token = _csrf(client)
    html = client.get(f"/courses/{course.id}/qa?thread=1").text
    assert 'data-qa-filter="none"' in html
    assert "<summary>再问一次</summary>" in html and "再问这道题" in html
    assert "把没答成和没找到的 30 题再问一次" in html and "一共 35 题，每次最多 30 题" in html
    assert '<details class="fold qa-sources" data-evidence>' in html  # 出处清单默认收起（关掉依据时整块不显示）

    # 非法标签、跨课讲次、未整合讲次、超过 3 讲、无 CSRF 均拒绝
    assert client.post(f"/courses/{course.id}/qa/reask", data={"thread": 1, "reask_label": "二、1"}).status_code == 403
    assert client.post(f"/courses/{course.id}/qa/reask",
                       data={"csrf": token, "thread": 1, "reask_label": "伪造题号999"}).status_code == 400
    assert client.post(f"/courses/{course.id}/qa/reask",
                       data={"csrf": token, "thread": 1, "reask_label": "二、1",
                             "hint_lecture": str(other_lec.id)}).status_code == 400
    assert client.post(f"/courses/{course.id}/qa/reask",
                       data={"csrf": token, "thread": 1, "reask_label": "二、1",
                             "hint_lecture": str(unready_lec_id)}).status_code == 400
    assert client.post(
        f"/courses/{course.id}/qa/reask",
        data={"csrf": token, "thread": "1", "reask_label": "二、1",
              "hint_lecture": [str(lectures[1].id), str(lectures[2].id),
                               str(lectures[3].id), str(lectures[4].id)]},
    ).status_code == 400

    # 合法单题重答 + 多讲提示
    ok = client.post(
        f"/courses/{course.id}/qa/reask",
        data={"csrf": token, "thread": "1", "reask_label": "二、1",
              "hint_lecture": [str(lec8_id), str(lec9_id)],
              "note": "从课件里找", "answer_style": "detailed", "course_only": "1"},
        follow_redirects=False,
    )
    assert ok.status_code == 303
    # 一键重答未找到题受 30 题上限保护
    bulk = client.post(
        f"/courses/{course.id}/qa/reask",
        data={"csrf": token, "thread": 1, "reask_mode": "unsolved", "reask_turn": str(turn_id)},
        follow_redirects=False,
    )
    assert bulk.status_code == 303
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        jobs = JobStore(library).of_kind(library.course_by_id(course.id), "qa")
        single_job, bulk_job = jobs[-2], jobs[-1]
        assert single_job.params["question"] == "二、第 1 题，答案可能在第 8、9 讲，从课件里找"
        assert single_job.params["answer_style"] == "detailed" and single_job.params["course_only"] is True
        assert bulk_job.params["question"].count("题") == 30


def test_r7_2_merge_export_markdown_and_docx_roundtrip(m1_env):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        lectures = {lec.seq: lec for lec in library.lectures(course)}
        store = QAStore(library)
        ev1 = {
            "N1": {"id": "N1", "label": "第1讲笔记", "name": "哮喘", "summary_md": "要点1",
                   "seq": 1, "lecture_id": lectures[1].id, "note_index": 1, "t": 1000},
        }
        turn1_res = {
            "question": "整卷作业", "answer_md": "合并", "supplement_md": "", "found": True,
            "kps": [{"key": 51, "name": "哮喘"}], "lectures": [1], "scope": None,
            "evidence": ev1, "attachments": [], "models": {"retrieve": "m", "answer": "m"}, "note": "",
            "multi": True, "question_count": 4,
            "questions": [
                {"index": 1, "label": "1", "question": "哮喘题 & <测试>\x0b $C_{ss}$", "shared": "",
                 "is_choice": True, "kps": [{"key": 51, "name": "哮喘"}], "answer_md": "依据 [N1]",
                 "supplement_md": "", "choice": "B", "inferred_choice": "", "inferred_md": "",
                 "basis": "course", "evidence": ["N1"], "citation_ok": True},
                {"index": 2, "label": "2", "question": "选择题2", "shared": "",
                 "is_choice": True, "kps": [{"key": 51, "name": "哮喘"}], "answer_md": "依据 [N1]",
                 "supplement_md": "", "choice": "C", "inferred_choice": "", "inferred_md": "",
                 "basis": "course", "evidence": ["N1"], "citation_ok": True},
                {"index": 3, "label": "3", "question": "选择题3", "shared": "",
                 "is_choice": True, "kps": [], "answer_md": "课程中没有找到依据。",
                 "supplement_md": "", "choice": "", "inferred_choice": "D", "inferred_md": "通用推断",
                 "basis": "none", "evidence": [], "citation_ok": True},
                {"index": 4, "label": "4", "question": "心绞痛机制与用药", "shared": "",
                 "is_choice": False, "kps": [], "answer_md": "课程中没有找到依据。",
                 "supplement_md": "", "choice": "", "inferred_choice": "", "inferred_md": "",
                 "basis": "none", "evidence": [], "citation_ok": True},
            ],
            "coverage": {"total": 4, "grounded": 2, "inferred": 0, "missing": 2, "failed": 0},
        }
        # 第 2 轮追问 Q4，故意也用 N1（指向第 8 讲），校验合并时自动重编为 N2 且不覆盖第 1 讲 N1
        ev2 = {
            "N1": {"id": "N1", "label": "第8讲笔记", "name": "心绞痛", "summary_md": "硝酸甘油",
                   "seq": 8, "lecture_id": lectures[8].id, "note_index": 1, "t": 2000},
        }
        turn2_res = {
            "question": "第 4 题，在第八讲", "answer_md": "Q4", "supplement_md": "", "found": True,
            "kps": [{"key": 43, "name": "心绞痛"}], "lectures": [8], "scope": None,
            "evidence": ev2, "attachments": [], "models": {"retrieve": "m", "answer": "m"}, "note": "",
            "multi": True, "reask": True, "question_count": 1,
            "questions": [
                {"index": 4, "label": "4", "question": "心绞痛机制与用药", "shared": "",
                 "is_choice": False, "kps": [{"key": 43, "name": "心绞痛"}],
                 "answer_md": "**急性发作期**首选硝酸甘油 [N1]\n- 扩张冠状动脉",
                 "supplement_md": "", "choice": "", "inferred_choice": "", "inferred_md": "",
                 "basis": "course", "evidence": ["N1"], "citation_ok": True},
            ],
            "coverage": {"total": 1, "grounded": 1, "inferred": 0, "missing": 0, "failed": 0},
        }
        t1 = store.add(course, None, 1, "整卷作业", turn1_res, ["m"])
        store.add(course, None, 1, "第 4 题，在第八讲", turn2_res, ["m"])
        turns = store.thread(course, 1)

    merged = merge_thread_questions(turns)
    assert merged["merged_reasks"] == 1
    assert merged["coverage"] == {"total": 4, "grounded": 3, "inferred": 0, "missing": 1, "failed": 0}
    assert set(merged["evidence"]) == {"N1", "N2"}
    assert merged["evidence"]["N1"]["seq"] == 1 and merged["evidence"]["N2"]["seq"] == 8
    assert "[N2]" in merged["questions"][3]["answer_md"]

    md_full = render_qa_markdown(course.name, merged, clean=False)
    assert "## 答案速查表" in md_full and "| 1 | B | 2 | C | 3 | D（推断） |" in md_full
    assert "## 参考出处" in md_full and "**[N1]**" in md_full and "**[N2]**" in md_full
    md_clean = render_qa_markdown(course.name, merged, clean=True)
    assert "[N1]" not in md_clean and "[N2]" not in md_clean and "## 参考出处" not in md_clean

    # .docx 合法 ZIP + XML 转义 + _read_docx 往返校验
    docx_bytes = render_qa_docx(course.name, merged, clean=False)
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        assert zf.testzip() is None
        body = zf.read("word/document.xml").decode("utf-8")
    assert '<w:vertAlign w:val="subscript" /></w:rPr><w:t>ss</w:t>' in body
    out_path = m1_env.tmp_path / "exported.docx"
    out_path.write_bytes(docx_bytes)
    att = StoredAttachment("e" * 24, course.id, "exported.docx", len(docx_bytes),
                           "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                           ".docx", out_path, "2026-12-01T00:00:00")
    read_back = read_attachments([att], m1_env.tmp_path / "work")[0].text
    # 公式转为可读文本：$C_{ss}$ 的 ss 是真正的下标（上面看过），正文里不留下划线，也不留 $ 定界符
    assert "哮喘题 & <测试>" in read_back and "Css" in read_back and "$" not in read_back
    assert "首选硝酸甘油 [N2]" in read_back and "参考出处" in read_back

    # HTTP 下载路由（默认纯净 / 单轮 / 显式带出处 / 404）
    client = _client(m1_env)
    r_md = client.get(f"/courses/{course.id}/qa/1/export.md")
    # 默认就是纯净版（v0.7 起导出彻底不带依据），文件名也不再标注「-纯净版」
    assert r_md.status_code == 200 and "首选硝酸甘油" in r_md.text
    assert "[N2]" not in r_md.text and "## 参考出处" not in r_md.text
    assert "-纯净版" not in unquote(r_md.headers["content-disposition"])
    r_full = client.get(f"/courses/{course.id}/qa/1/export.md?clean=0")
    assert r_full.status_code == 200 and "首选硝酸甘油 [N2]" in r_full.text
    assert "## 参考出处" in r_full.text and "-带出处" in unquote(r_full.headers["content-disposition"])
    r_t1 = client.get(f"/courses/{course.id}/qa/1/export.md?turn={t1}")
    assert r_t1.status_code == 200 and "首选硝酸甘油" not in r_t1.text
    r_docx = client.get(f"/courses/{course.id}/qa/1/export.docx?clean=1")
    assert r_docx.status_code == 200 and r_docx.content[:2] == b"PK"
    with zipfile.ZipFile(io.BytesIO(r_docx.content)) as zf:
        assert zf.testzip() is None
    assert client.get(f"/courses/{course.id}/qa/999/export.md").status_code == 404
    assert client.get(f"/courses/{course.id}/qa/1/export.docx?turn=9999").status_code == 404


def test_r7_2_merge_multi_includes_choice_in_answer_md(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        lines = ["一. 单选题（共3题，100分）",
                 "1. 急性心绞痛发作期临床治疗最常用的首选速效药物是下列哪一项？\nA. 阿托品\nB. 硝酸甘油\nC. 青霉素\nD. 咖啡因",
                 "2. 支气管哮喘慢性气道炎症长期控制最常用的首选药物是下列哪一项？\nA. 吸入糖皮质激素\nB. 咖啡因\nC. 阿托品\nD. 吗啡",
                 "3. 骨质疏松症临床基础治疗通常以哪类药物作为基础补充药物？\nA. 钙剂与维生素D\nB. 阿司匹林\nC. 氯丙嗪\nD. 地西泮"]
        att = _attachment(m1_env.tmp_path / "choice3.txt", course.id, "\n".join(lines))

    class ChoiceProvider(DynamicMultiProvider):
        def _complete(self, parts, *, system, schema, effort, max_tokens):
            if schema is not None and schema.__name__ == "QAAnswerBatch":
                self.calls.append({"parts": list(parts), "system": system, "schema": schema,
                                   "effort": effort, "max_tokens": max_tokens})
                return json.dumps({"answers": [
                    {"index": 1, "answer_md": "急性发作期首选硝酸甘油 [N1]", "choice": "B",
                     "basis": "course", "supplement_md": ""},
                    {"index": 2, "answer_md": "吸入糖皮质激素 [N2]", "choice": "A",
                     "basis": "course", "supplement_md": ""},
                    {"index": 3, "answer_md": "钙剂为基础药 [N3]", "choice": "A",
                     "basis": "course", "supplement_md": ""},
                ]}, ensure_ascii=False), qa_module.Usage(10, 5)
            return super()._complete(parts, system=system, schema=schema, effort=effort, max_tokens=max_tokens)

    res = _run_answer(m1_env, monkeypatch, ChoiceProvider({1: [44], 2: [51], 3: [67]}),
                      "回答选择题", att, course_id=course.id)
    assert "**答案：B**" in res["answer_md"] and "**答案：A**" in res["answer_md"]


# ---------- 第 3 批：R7-5 DOCX 增强 + R7-6 拍照/扫描件按需逐题 ----------


def _build_custom_docx(path: Path, doc_xml: str, *, numbering_xml: str = "",
                       rels_xml: str = "", media: dict[str, bytes] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
        if numbering_xml:
            zf.writestr("word/numbering.xml", numbering_xml.encode("utf-8"))
        if rels_xml:
            zf.writestr("word/_rels/document.xml.rels", rels_xml.encode("utf-8"))
        for member, payload in (media or {}).items():
            zf.writestr(member, payload)
    data = buf.getvalue()
    path.write_bytes(data)
    return data


def test_r7_5_docx_auto_numbering_omml_and_embedded_images(m1_env, monkeypatch):
    from lecture_analyzer import qa_attachments

    numbering = """<?xml version="1.0" encoding="UTF-8"?>
    <w:numbering xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
      <w:abstractNum w:abstractNumId="1">
        <w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/></w:lvl>
      </w:abstractNum>
      <w:num w:numId="7"><w:abstractNumId w:val="1"/></w:num>
    </w:numbering>"""
    rels = """<?xml version="1.0" encoding="UTF-8"?>
    <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
      <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/img1.png"/>
      <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/vec.emf"/>
      <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/bad.png"/>
      <Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/img2.png"/>
    </Relationships>"""
    items = [
        "哮喘产生最直接的原因是什么，治疗应从哪几个方面进行？",
        "简述抗高血压药物分类及代表药物的药理学特点。",
        "胃最易发生什么疾病，临床应如何选择药物治疗？",
        "心绞痛急性发作期临床治疗主要采用什么药物？",
        "骨质疏松症临床基础治疗以哪些药物为基药？",
    ]
    body_parts = [
        '<w:p><w:r><w:t>药理学自动编号平时作业</w:t></w:r></w:p>',
        *(f'<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="7"/></w:numPr></w:pPr>'
          f'<w:r><w:t>{text}</w:t></w:r></w:p>' for text in items),
        '<w:p><w:r><w:t>稳态血药浓度公式：</w:t></w:r>'
        '<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
        '<m:r><m:t>Css = D / (CL * τ)</m:t></m:r></m:oMath></w:p>',
        '<w:p><w:r><w:drawing><a:blip xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:embed="rId1"/></w:drawing></w:r>'
        '<w:r><w:drawing><a:blip xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:embed="rId2"/></w:drawing></w:r>'
        '<w:r><w:drawing><a:blip xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:embed="rId3"/></w:drawing></w:r>'
        '<w:r><w:drawing><a:blip xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:embed="rId4"/></w:drawing></w:r></w:p>',
    ]
    doc_xml = ('<?xml version="1.0" encoding="UTF-8"?>'
               '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
               f'<w:body>{"".join(body_parts)}</w:body></w:document>')
    docx_path = m1_env.tmp_path / "auto_num.docx"
    data = _build_custom_docx(
        docx_path, doc_xml, numbering_xml=numbering, rels_xml=rels,
        media={"word/media/img1.png": TINY_PNG, "word/media/vec.emf": b"emf-data",
               "word/media/bad.png": b"not-a-valid-png", "word/media/img2.png": TINY_PNG},
    )
    att = StoredAttachment("f" * 24, 1, "auto_num.docx", len(data), "", ".docx", docx_path, "x")
    content = read_attachments([att], m1_env.tmp_path / "work1")[0]
    assert content.has_text and "Css = D / (CL * τ)" in content.text
    assert len(content.images) == 2  # 跳过 .emf 和损坏的 bad.png，成功取出 img1/img2
    qs = split_homework_questions(content.text)
    assert len(qs) == 5 and [q.index for q in qs] == [1, 2, 3, 4, 5]

    # 图片数量上限截断
    capped = read_attachments([att], m1_env.tmp_path / "work2", max_image_pages=1)[0]
    assert len(capped.images) == 1 and capped.truncated is True

    # 纯截图 DOCX（无文字，仅 2 张内嵌图）不报错，可被识别为 2 页图片附件
    img_only_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:body><w:p><w:r><w:drawing><a:blip xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:embed="rId1"/></w:drawing></w:r></w:p>'
        '<w:p><w:r><w:drawing><a:blip xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:embed="rId4"/></w:drawing></w:r></w:p>'
        '</w:body></w:document>'
    )
    pure_path = m1_env.tmp_path / "pure_img.docx"
    pure_data = _build_custom_docx(pure_path, img_only_xml, rels_xml=rels,
                                   media={"word/media/img1.png": TINY_PNG, "word/media/img2.png": TINY_PNG})
    pure_att = StoredAttachment("0" * 24, 1, "pure_img.docx", len(pure_data), "", ".docx", pure_path, "x")
    pure_content = read_attachments([pure_att], m1_env.tmp_path / "work3")[0]
    assert not pure_content.has_text and len(pure_content.images) == 2 and pure_content.page_count == 2
    assert preview_homework(m1_env.cfg, [pure_att])["mode"] == "scanned"

    # 超大内嵌图片（防压缩炸弹）：静默跳过不中断
    monkeypatch.setattr(qa_attachments, "MAX_XML_BYTES", 5000)
    big_media = {"word/media/img1.png": b"\x89PNG" + b"\x00" * 6000, "word/media/img2.png": TINY_PNG}
    bomb_path = m1_env.tmp_path / "big_img.docx"
    bomb_data = _build_custom_docx(bomb_path, img_only_xml, rels_xml=rels, rels_xml_unused=None if False else "",
                                   media=big_media) if False else _build_custom_docx(
        bomb_path, img_only_xml, rels_xml=rels, media=big_media)
    bomb_att = StoredAttachment("1" * 24, 1, "big_img.docx", len(bomb_data), "", ".docx", bomb_path, "x")
    bomb_content = read_attachments([bomb_att], m1_env.tmp_path / "work4")[0]
    assert len(bomb_content.images) == 1


class OcrAwareProvider(DynamicMultiProvider):
    """带看图档案的假模型：可按需返回扫描件转写结果，也能模拟 OCR 失败。"""

    def __init__(self, question_keys, *, ocr_pages=None, fail_ocr: bool = False):
        super().__init__(question_keys)
        self.profile = self.profile.model_copy(update={"vision": True})
        self.ocr_pages = ocr_pages or {}
        self.fail_ocr = fail_ocr
        self.ocr_seen = 0

    def _complete(self, parts, *, system, schema, effort, max_tokens):
        name = schema.__name__ if schema is not None else ""
        if name == "PageDigestBatch":
            self.calls.append({"parts": list(parts), "system": system, "schema": schema,
                               "effort": effort, "max_tokens": max_tokens})
            if self.fail_ocr:
                raise qa_module.LLMError("OCR 服务繁忙", usage=qa_module.Usage(100, 10))
            page_count = sum(1 for p in parts if isinstance(p, qa_module.ImagePart))
            pages = []
            for local in range(1, page_count + 1):
                self.ocr_seen += 1
                text = self.ocr_pages.get(self.ocr_seen, self.ocr_pages.get(local, ""))
                pages.append({"page_no": local, "title": "", "content_md": text, "terms": []})
            return json.dumps({"pages": pages}, ensure_ascii=False), qa_module.Usage(200, 100)
        if name == "QARetrieval":
            self.calls.append({"parts": list(parts), "system": system, "schema": schema,
                               "effort": effort, "max_tokens": max_tokens})
            return json.dumps({"knowledge_points": ["K51"], "lectures": []}), qa_module.Usage(10, 5)
        if name == "QAAnswer":
            self.calls.append({"parts": list(parts), "system": system, "schema": schema,
                               "effort": effort, "max_tokens": max_tokens})
            return json.dumps({"found": True, "answer_md": "单题回答 [N1]", "supplement_md": ""},
                              ensure_ascii=False), qa_module.Usage(10, 5)
        return super()._complete(parts, system=system, schema=schema, effort=effort, max_tokens=max_tokens)


def test_r7_6_scanned_ocr_multi_and_fallbacks(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
    scan2_bytes = _make_blank_pdf(m1_env.tmp_path / "scan_hw2.pdf", pages=2)
    scan2 = save_attachment(m1_env.cfg.data_dir, course.id, "scan_hw2.pdf", scan2_bytes)
    one_png = save_attachment(m1_env.cfg.data_dir, course.id, "single.png", TINY_PNG)
    scan14_bytes = _make_blank_pdf(m1_env.tmp_path / "scan_hw14.pdf", pages=14)
    scan14 = save_attachment(m1_env.cfg.data_dir, course.id, "scan_hw14.pdf", scan14_bytes)

    # 1) 默认关闭 ocr_multi：不调 OCR，走单题看图路径
    p_off = OcrAwareProvider({})
    r_off = _run_answer(m1_env, monkeypatch, p_off, "回答扫描件", scan2, course_id=course.id, ocr_multi=False)
    assert not any(c["schema"].__name__ == "PageDigestBatch" for c in p_off.calls)
    assert not r_off.get("multi")

    # 2) 单张图片即使传 ocr_multi=True 也一律不做 OCR
    p_single = OcrAwareProvider({})
    r_single = _run_answer(m1_env, monkeypatch, p_single, "看这张图", one_png, course_id=course.id, ocr_multi=True)
    assert not any(c["schema"].__name__ == "PageDigestBatch" for c in p_single.calls)
    assert not r_single.get("multi")

    # 3) 2 页扫描 PDF 开启 ocr_multi=True → 识别出 4 题进入逐题模式，记账 qa_ocr
    ocr_text = {
        1: "药理学扫描作业\n1、哮喘产生最直接的原因是什么，治疗应从哪几个方面进行？\n"
           "2、简述抗高血压药物分类及代表药物的药理学特点。",
        2: "3、心绞痛急性发作期临床治疗主要采用什么药物？\n"
           "4、骨质疏松症临床治疗以哪些药物为基药？",
    }
    p_ok = OcrAwareProvider({1: [51], 2: [46], 3: [44], 4: [67]}, ocr_pages=ocr_text)
    r_ok = _run_answer(m1_env, monkeypatch, p_ok, "逐题作答", scan2, course_id=course.id, ocr_multi=True)
    assert r_ok["multi"] is True and r_ok["ocr_multi"] is True and r_ok["question_count"] == 4
    assert sum(1 for c in p_ok.calls if c["schema"].__name__ == "PageDigestBatch") == 1
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        steps = {row["step"] for row in library.cost_summary(library.course_by_id(course.id))}
        assert "qa_ocr" in steps

    # 4) OCR 抛 LLMError → 无损退回单题看图，不失败
    p_fail = OcrAwareProvider({}, fail_ocr=True)
    r_fail = _run_answer(m1_env, monkeypatch, p_fail, "回答扫描件", scan2, course_id=course.id, ocr_multi=True)
    assert not r_fail.get("multi") and r_fail["found"] is True and "识别暂时失败" in r_fail["note"]

    # 5) OCR 后不足 3 题 → 无损退回单题路径
    p_few = OcrAwareProvider({}, ocr_pages={1: "只有一张药理曲线图，没有编号题目", 2: "图注说明"})
    r_few = _run_answer(m1_env, monkeypatch, p_few, "解释图表", scan2, course_id=course.id, ocr_multi=True)
    assert not r_few.get("multi") and "未识别出至少 3 道" in r_few["note"]

    # 6) 14 页扫描 PDF 超过 12 页上限 → 只识别前 12 页（2 批 × 6 页）并标记 truncated
    pages_12 = {i: f"{i}、第{i}题：药理学关于心绞痛与哮喘机制的第{i}道详细问答题？" for i in range(1, 13)}
    p_14 = OcrAwareProvider({i: [43] for i in range(1, 20)}, ocr_pages=pages_12)
    r_14 = _run_answer(m1_env, monkeypatch, p_14, "逐题回答", scan14, course_id=course.id, ocr_multi=True)
    ocr_calls = [c for c in p_14.calls if c["schema"].__name__ == "PageDigestBatch"]
    assert len(ocr_calls) == 2
    assert sum(sum(1 for p in c["parts"] if isinstance(p, qa_module.ImagePart)) for c in ocr_calls) == 12
    assert r_14["question_count"] == 12 and r_14["attachments"][0]["truncated"] is True



# ---------- 第 5 批：独立复审后的修复（P1-1 多附件重答定位、P1-5 只答部分题后追问） ----------


def _named_attachment(path: Path, course_id: int, name: str, text: str, token: str) -> StoredAttachment:
    """两份以上附件必须用不同的 id，否则按附件去重时会被当成同一个文件。"""
    path.write_text(text, encoding="utf-8")
    return StoredAttachment(token * 24, course_id, name, path.stat().st_size, "text/plain", ".txt",
                            path, "2026-12-02T00:00:00")


def _run_with_attachments(m1_env, monkeypatch, provider, question: str, attachments, history=(),
                          course_id=None, **kwargs):
    monkeypatch.setattr(qa_module, "create_provider", lambda _profile: provider)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(course_id or m1_env.course_id)
        return answer_question(m1_env.cfg, library, course, question, report=lambda _: None,
                               history=list(history), attachments=list(attachments), workers=1, **kwargs)


class SinglePathProvider(DynamicMultiProvider):
    """单题路径：一次检索 + 一次回答。"""

    def _complete(self, parts, *, system, schema, effort, max_tokens):
        name = schema.__name__ if schema is not None else ""
        if name == "QARetrieval":
            self.calls.append({"parts": list(parts), "system": system, "schema": schema,
                               "effort": effort, "max_tokens": max_tokens})
            return json.dumps({"knowledge_points": ["K51"], "lectures": []}), qa_module.Usage(10, 5)
        if name == "QAAnswer":
            self.calls.append({"parts": list(parts), "system": system, "schema": schema,
                               "effort": effort, "max_tokens": max_tokens})
            return json.dumps({"found": True, "answer_md": "单题回答 [N1]", "supplement_md": ""},
                              ensure_ascii=False), qa_module.Usage(10, 5)
        return super()._complete(parts, system=system, schema=schema, effort=effort, max_tokens=max_tokens)


_PAD = "（请结合课堂笔记认真作答，写出必要的说明文字。）"
_SECTION_HW_A = (
    "药理学作业一\n一、简答题\n"
    f"1、哮喘产生最直接的原因是什么，治疗应从哪几个方面进行？{_PAD}\n"
    f"2、简述抗高血压药物分类及代表药物有哪些？{_PAD}\n"
    "二、简答题\n"
    f"1、心绞痛急性发作期临床治疗主要采用什么药物？{_PAD}\n"
    f"2、骨质疏松症临床治疗以哪些药物为基药？{_PAD}\n"
)
_SECTION_HW_B = (
    "药理学作业二\n一、简答题\n"
    f"1、镇静催眠药物主要有哪些药理学作用？{_PAD}\n"
    f"2、抗血栓药物按作用环节如何分类应用？{_PAD}\n"
    "二、简答题\n"
    f"1、胃溃疡产生原因及临床选药原则是什么？{_PAD}\n"
    f"2、细菌耐药机制主要有哪些类型？{_PAD}\n"
)


def test_review_reask_multi_attachment_sections_and_numbering(m1_env, monkeypatch):
    """双附件分节 / 双附件无节作业的单题重答都要确定地命中同题，重号提示完整。"""
    from lecture_analyzer.pipeline.qa import _filter_detected_questions, _section_of_label, label_base
    from lecture_analyzer.pipeline.qa_questions import detect_homework

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
    att_a = _named_attachment(m1_env.tmp_path / "hw_a.txt", course.id, "hw_a.txt", _SECTION_HW_A, "c")
    att_b = _named_attachment(m1_env.tmp_path / "hw_b.txt", course.id, "hw_b.txt", _SECTION_HW_B, "d")
    detected, consumed = detect_homework([_SECTION_HW_A, _SECTION_HW_B])
    assert consumed == [0, 1]
    assert [q.label for q in detected] == ["1-一、1", "1-一、2", "1-二、1", "1-二、2",
                                           "2-一、1", "2-一、2", "2-二、1", "2-二、2"]
    # 附件前缀不影响节号与原始显示编号
    assert _section_of_label("2-一、1") == "一" and _section_of_label("2-1") == ""
    assert label_base("2-一、1") == "一、1" and label_base("10") == "10"

    provider = DynamicMultiProvider({index: [51] for index in range(1, 9)})
    first = _run_with_attachments(m1_env, monkeypatch, provider, "回答这两份作业", [att_a, att_b],
                                  course_id=course.id)
    assert first["question_count"] == 8 and first["questions"][4]["label"] == "2-一、1"
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        c = library.course_by_id(course.id)
        store = QAStore(library)
        store.add(c, None, 1, "回答这两份作业", first, ["m"])
        turns = store.thread(c, 1)

    client = _client(m1_env)
    token = _csrf(client)
    resp = client.post(f"/courses/{course.id}/qa/reask",
                       data={"csrf": token, "thread": "1", "reask_label": "2-一、1"},
                       follow_redirects=False)
    assert resp.status_code == 303
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        job = JobStore(library).of_kind(library.course_by_id(course.id), "qa")[-1]
    # 带附件前缀的 label 拼引用时改用全局序号，并把目标题序号结构化传下去
    assert job.params["question"].startswith("第 5 题，")
    assert job.params["reask_indices"] == [5]

    follow = _run_with_attachments(m1_env, monkeypatch, DynamicMultiProvider({5: [51]}),
                                   job.params["question"], [], history=turns, course_id=course.id,
                                   reask_indices=job.params["reask_indices"])
    assert follow["question_count"] == 1
    assert follow["questions"][0]["index"] == 5 and follow["questions"][0]["label"] == "2-一、1"
    assert "镇静催眠药物" in follow["questions"][0]["question"]

    # 双附件无节号：重号提示完整（不能出现「、第 3 题」这种残缺文案），重答同样按序号命中
    plain_a = "药理学作业一\n" + "\n".join(f"{i}、{_essay(f'第一次作业第{i}题')}" for i in range(1, 4))
    plain_b = "药理学作业二\n" + "\n".join(f"{i}、{_essay(f'第二次作业第{i}题')}" for i in range(1, 4))
    plain, _ = detect_homework([plain_a, plain_b])
    assert [q.label for q in plain] == ["1-1", "1-2", "1-3", "2-1", "2-2", "2-3"]
    _selected, note, filtered_from = _filter_detected_questions(plain, "回答作业", "1-3")
    assert filtered_from == 6  # 整份作业 6 题里只答了 3 题
    assert "「、第" not in note and "请写明原题号" not in note and "1-3" in note and "重答这道题" in note

    rows = [{"index": q.index, "label": q.label, "question": q.text, "shared": "", "is_choice": False,
             "kps": [], "answer_md": "课程中没有找到依据。", "supplement_md": "", "choice": "",
             "inferred_choice": "", "inferred_md": "", "basis": "none", "evidence": [],
             "citation_ok": True} for q in plain]
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        c = library.course_by_id(course.id)
        store = QAStore(library)
        store.add(c, None, 2, "回答作业", {
            "question": "回答作业", "answer_md": "合并", "supplement_md": "", "found": True, "kps": [],
            "lectures": [], "scope": None, "evidence": {}, "attachments": [],
            "models": {"retrieve": "m", "answer": "m"}, "note": "", "multi": True,
            "question_count": len(rows), "questions": rows, "coverage": {}}, ["m"])
        turns2 = store.thread(c, 2)
    resp2 = client.post(f"/courses/{course.id}/qa/reask",
                        data={"csrf": token, "thread": "2", "reask_label": "2-1"},
                        follow_redirects=False)
    assert resp2.status_code == 303
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        job2 = JobStore(library).of_kind(library.course_by_id(course.id), "qa")[-1]
    assert job2.params["reask_indices"] == [4]
    assert job2.params["question"].startswith("第 4 题，")
    follow2 = _run_with_attachments(m1_env, monkeypatch, DynamicMultiProvider({4: [51]}),
                                    job2.params["question"], [], history=turns2, course_id=course.id,
                                    reask_indices=job2.params["reask_indices"])
    assert follow2["question_count"] == 1 and follow2["questions"][0]["label"] == "2-1"
    assert "第二次作业第1题" in follow2["questions"][0]["question"]


def test_review_partial_answer_then_followup_stays_in_current_homework(m1_env, monkeypatch):
    """只答部分题之后，同一对话的追问不能越过本轮捞到旧作业的题。"""
    from lecture_analyzer.pipeline.qa import current_homework_items
    from lecture_analyzer.web.qa_page import _thread_homework_items

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)

    def item(index: int, text: str) -> dict:
        return {"index": index, "label": str(index), "question": text, "shared": "",
                "is_choice": False, "kps": [], "answer_md": "答", "supplement_md": "",
                "choice": "", "inferred_choice": "", "inferred_md": "", "basis": "none",
                "evidence": [], "citation_ok": True}

    old = {"multi": True, "question_count": 10,
           "questions": [item(index, f"旧作业第{index}题") for index in range(1, 11)], "coverage": {}}
    new = {"multi": True, "filtered_from": 10, "question_count": 2,
           "questions": [item(1, "新作业第1题"), item(2, "新作业第2题")], "coverage": {}}
    turns = [_turn(course.id, old, "旧作业"), _turn(course.id, new, "新作业只答前两题")]

    # 只答 2 题的本轮也是「非追问的多题轮」：当前作业只有这两题
    assert [row["index"] for row in current_homework_items(turn.result for turn in turns)] == [1, 2]
    assert [row["index"] for row in _thread_homework_items(turns)] == [1, 2]

    ctx = SimpleNamespace(question="第 5 题再查一遍", full_history=turns)
    assert qa_module._question_refs_in(ctx.question)[0].number == 5
    assert qa_module._followup_questions(ctx) == ([], "")

    result = _run_with_attachments(m1_env, monkeypatch, SinglePathProvider({}),
                                   "第 5 题再查一遍", [], history=turns, course_id=course.id)
    assert not result.get("multi") and "questions" not in result
    assert "旧作业第5题" not in result["answer_md"]

# ---------- 第 6 批：独立复审后的修复（P1-2 导出、P1-3 题型、P1-4 范围、P1-6 扫描件、P2-7/P2-8/P2-9） ----------


def _docx_attachment(m1_env, course_id: int, name: str, doc_xml: str, rels_xml: str,
                     media: dict[str, bytes], token: str = "3") -> StoredAttachment:
    path = m1_env.tmp_path / name
    data = _build_custom_docx(path, doc_xml, rels_xml=rels_xml, media=media)
    return StoredAttachment(token * 24, course_id, name, len(data), "", ".docx", path, "x")


def _docx_document(paragraphs: list[str]) -> str:
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f'<w:body>{"".join(paragraphs)}</w:body></w:document>')


def _blip(rid: str) -> str:
    return ('<w:drawing><a:blip xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            f'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:embed="{rid}"/></w:drawing>')


def _image_rels(count: int) -> str:
    rows = "".join(
        f'<Relationship Id="rId{index}" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        f'relationships/image" Target="media/img{index}.png"/>' for index in range(1, count + 1))
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{rows}</Relationships>")


def test_review_docx_export_grid_and_line_breaks(m1_env):
    """导出的 .docx 必须有 <w:tblGrid>，多行题干/推断写成 <w:br/>，不把换行塞进 <w:t>。"""
    data = {
        "questions": [
            {"index": 1, "label": "1", "is_choice": True, "basis": "course", "choice": "B",
             "question": "1、关于阿司匹林的作用，下列哪项说法正确？\nA. 抑制 COX\nB. 只抑制 COX-1\n"
                         "C. 无抗炎作用\nD. 不抑制血小板",
             "answer_md": "答案：B [N1]", "supplement_md": ""},
            {"index": 2, "label": "2", "is_choice": True, "basis": "course", "choice": "A",
             "question": "2、下列哪项是硝酸甘油的作用？\nA. 扩张血管\nB. 收缩血管",
             "answer_md": "答案：A [N1]", "supplement_md": ""},
            {"index": 3, "label": "3", "is_choice": True, "basis": "none", "choice": "",
             "question": "3、钙剂的作用机制是什么？", "answer_md": "课程中没有找到依据。",
             "supplement_md": "", "inferred_md": "推断第一行\n推断第二行"},
        ],
        "coverage": {"total": 3, "grounded": 2, "inferred": 0, "missing": 1, "failed": 0},
        "evidence": {"N1": {"id": "N1", "label": "第1讲笔记", "name": "阿司匹林", "summary_md": "要点",
                            "seq": 1, "lecture_id": 1, "note_index": 1, "t": 1000}},
    }
    docx = render_qa_docx("药理学", data)
    with zipfile.ZipFile(io.BytesIO(docx)) as zf:
        assert zf.testzip() is None
        xml = zf.read("word/document.xml").decode("utf-8")
    assert "<w:tbl>" in xml and "<w:tblGrid>" in xml
    grid = xml.split("<w:tblGrid>", 1)[1].split("</w:tblGrid>", 1)[0]
    assert grid.count("<w:gridCol") == 6  # 3 组「题号 | 答案」× 2 列（不足 5 组时按实际题数）
    texts = re.findall(r"<w:t[^>]*>(.*?)</w:t>", xml, re.S)
    assert texts and all("\n" not in text for text in texts)
    assert re.search(r"<w:br\s*/?>", xml)  # 换行写成 <w:br/>，不是塞进 <w:t>

    # 往返：多行题干的选项、多行推断各占一行
    out_path = m1_env.tmp_path / "review_export.docx"
    out_path.write_bytes(docx)
    att = StoredAttachment("9" * 24, 1, "review_export.docx", len(docx), "", ".docx", out_path, "x")
    text = read_attachments([att], m1_env.tmp_path / "work_export")[0].text
    assert "正确？\nA. 抑制 COX\nB. 只抑制 COX-1\nC. 无抗炎作用\nD. 不抑制血小板" in text
    assert "推断第一行\n推断第二行" in text


def test_review_judge_word_with_options_stays_choice():
    """题干含「判断」但有 A–H 选项行的题是选择题，只有选项不足 2 行时才算判断题。"""
    from lecture_analyzer.pipeline.qa_questions import _infer_question_type

    options_body = ("请判断下列关于阿司匹林的药理学作用哪项说法正确？（ ）\n"
                    "A. 抑制 COX\nB. 只抑制 COX-1\nC. 无抗炎作用\nD. 不抑制血小板")
    assert _infer_question_type("", options_body, True, "") == "choice"
    assert _infer_question_type("", "判断：阿司匹林小剂量可以抗血小板聚集。", True, "") == "judge"
    assert _infer_question_type("", "这是选择题：请判断哪项说法正确", True, "") == "choice"

    text = ("药理学作业\n"
            "1、请判断下列关于阿司匹林的药理学作用哪项说法正确？（ ）\n"
            "A. 抑制COX\nB. 只抑制COX-1\nC. 无抗炎作用\nD. 不抑制血小板\n"
            f"2、{_essay('简述硝酸甘油的作用机制')}\n3、{_essay('简述钙通道阻滞剂的适应证')}\n")
    qs = split_homework_questions(text)
    assert len(qs) == 3 and qs[0].is_choice and qs[0].question_type == "choice"


def test_review_range_parser_spaces_and_section_inheritance():
    """题号范围：空格范围符号要展开成整段，同节复数枚举要继承最近一次显式节号。"""
    from lecture_analyzer.pipeline.qa import _parse_range_refs

    def pairs(spec: str) -> list[tuple[str, int]]:
        return [(ref.section, ref.number) for ref in _parse_range_refs(spec)]

    assert pairs("1 - 5") == [("", number) for number in range(1, 6)]
    assert pairs("1 到 5") == [("", number) for number in range(1, 6)]
    assert pairs("1 ~ 5") == [("", number) for number in range(1, 6)]
    assert pairs("二、1、3") == [("二", 1), ("二", 3)]
    assert pairs("二、1-3、5") == [("二", 1), ("二", 2), ("二", 3), ("二", 5)]
    # 之前的写法不回退
    assert pairs("1-10") == [("", number) for number in range(1, 11)]
    assert pairs("1，3") == [("", 1), ("", 3)]
    assert pairs("1、5") == [("", 1), ("", 5)]
    assert pairs("15") == [("", 15)]
    assert pairs("第 9 题") == [("", 9)]
    assert pairs("二、1-3") == [("二", 1), ("二", 2), ("二", 3)]
    assert pairs("第一部分、2") == [("第一部分", 2)]
    assert pairs("第九到第十二题") == [("", number) for number in range(9, 13)]
    assert pairs("") == []


def test_review_scanned_limits_and_ocr_fallback(m1_env, monkeypatch):
    """扫描件三处修复：OCR 失败不放大图片、纯图 DOCX 页数如实、额度耗尽的扫描件仍是扫描件。"""
    from lecture_analyzer.qa_attachments import MAX_IMAGE_PAGES

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)

    def image_calls(provider, schema_name: str) -> list[int]:
        return [sum(1 for part in call["parts"] if isinstance(part, qa_module.ImagePart))
                for call in provider.calls if call["schema"].__name__ == schema_name]

    # 1) OCR 抛 LLMError：单题路径仍按默认图片上限读取，不把放宽到 12 张的版本交过去
    scan14 = save_attachment(m1_env.cfg.data_dir, course.id, "scan14.pdf",
                             _make_blank_pdf(m1_env.tmp_path / "scan14.pdf", pages=14))
    p_fail = OcrAwareProvider({}, fail_ocr=True)
    r_fail = _run_answer(m1_env, monkeypatch, p_fail, "回答扫描件", scan14, course_id=course.id, ocr_multi=True)
    assert not r_fail.get("multi")
    assert image_calls(p_fail, "QARetrieval") == [MAX_IMAGE_PAGES]
    assert image_calls(p_fail, "QAAnswer") == [MAX_IMAGE_PAGES]

    # 2) 纯图 DOCX：10 张内嵌图被 8 张额度截断，page_count / truncated 如实反映，识别时重读到 10 张
    pure_doc = _docx_document([f"<w:p><w:r>{_blip(f'rId{index}')}</w:r></w:p>" for index in range(1, 11)])
    pure = _docx_attachment(m1_env, course.id, "pure10.docx", pure_doc, _image_rels(10),
                            {f"word/media/img{index}.png": TINY_PNG for index in range(1, 11)})
    pure_content = read_attachments([pure], m1_env.tmp_path / "work_pure")[0]
    assert not pure_content.has_text and len(pure_content.images) == MAX_IMAGE_PAGES
    assert pure_content.page_count == 10 and pure_content.truncated is True
    pure_preview = preview_homework(m1_env.cfg, [pure])
    assert pure_preview["mode"] == "scanned" and pure_preview["scanned_pages"] == 10
    assert pure_preview["ocr_pages"] == 10 and pure_preview["truncated"] is True
    ocr_pages = {index: f"{index}、第{index}题：药理学图文题第{index}道，请说明理由。{_PAD}"
                 for index in range(1, 11)}
    p_pure = OcrAwareProvider({index: [51] for index in range(1, 11)}, ocr_pages=ocr_pages)
    r_pure = _run_answer(m1_env, monkeypatch, p_pure, "逐题作答", pure, course_id=course.id, ocr_multi=True)
    assert sum(image_calls(p_pure, "PageDigestBatch")) == 10
    assert r_pure["question_count"] == 10

    # 3) 前一份附件占满图片额度：后面的 2 页扫描件拿到空图片，仍要判为扫描件并触发识别
    notes_path = m1_env.tmp_path / "notes8.pdf"
    doc = pymupdf.open()
    for page_no in range(1, 9):
        page = doc.new_page()
        page.insert_textbox(pymupdf.Rect(50, 50, 550, 800), f"药理学课件第{page_no}页正文。",
                            fontname="china-s", fontsize=10)
    doc.save(notes_path)
    doc.close()
    notes8 = save_attachment(m1_env.cfg.data_dir, course.id, "notes8.pdf", notes_path.read_bytes())
    scan2 = save_attachment(m1_env.cfg.data_dir, course.id, "scan2.pdf",
                            _make_blank_pdf(m1_env.tmp_path / "scan2.pdf", pages=2))
    both_preview = preview_homework(m1_env.cfg, [notes8, scan2])
    assert both_preview["mode"] == "scanned" and both_preview["scanned_pages"] == 2
    scan_text = {
        1: "药理学扫描作业\n1、哮喘产生最直接的原因是什么，治疗应从哪几个方面进行？{0}\n"
           "2、简述抗高血压药物分类及代表药物的药理学特点。{0}".format(_PAD),
        2: "3、心绞痛急性发作期临床治疗主要采用什么药物？{0}\n"
           "4、骨质疏松症临床治疗以哪些药物为基药？{0}".format(_PAD),
    }
    p_scan = OcrAwareProvider({1: [51], 2: [46], 3: [44], 4: [67]}, ocr_pages=scan_text)
    r_scan = _run_with_attachments(m1_env, monkeypatch, p_scan, "逐题作答", [notes8, scan2],
                                   course_id=course.id, ocr_multi=True)
    assert len([call for call in p_scan.calls if call["schema"].__name__ == "PageDigestBatch"]) == 1
    assert r_scan["multi"] is True and r_scan["question_count"] == 4


def test_review_docx_numbering_robust_to_bad_values(m1_env):
    """ilvl 非数字不报错、%n 一次性替换（越界清掉、%10 不被 %1 误替换、父层用 start）、<w:br/> 转换行。"""
    numbering = """<?xml version="1.0" encoding="UTF-8"?>
    <w:numbering xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
      <w:abstractNum w:abstractNumId="1">
        <w:lvl w:ilvl="0"><w:start w:val="5"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/></w:lvl>
        <w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2."/></w:lvl>
        <w:lvl w:ilvl="9"><w:start w:val="50"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%10."/></w:lvl>
      </w:abstractNum>
      <w:abstractNum w:abstractNumId="3">
        <w:lvl w:ilvl="0"><w:start w:val="5"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2."/></w:lvl>
        <w:lvl w:ilvl="1"><w:start w:val="3"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2."/></w:lvl>
      </w:abstractNum>
      <w:abstractNum w:abstractNumId="2">
        <w:lvl w:ilvl="abc"><w:lvlText/></w:lvl>
      </w:abstractNum>
      <w:num w:numId="7"><w:abstractNumId w:val="1"/></w:num>
      <w:num w:numId="8"><w:abstractNumId w:val="2"/></w:num>
      <w:num w:numId="9"><w:abstractNumId w:val="3"/></w:num>
    </w:numbering>"""

    def numbered(num_id: int, ilvl: str, text: str) -> str:
        return (f'<w:p><w:pPr><w:numPr><w:ilvl w:val="{ilvl}"/><w:numId w:val="{num_id}"/></w:numPr>'
                f'</w:pPr><w:r><w:t>{text}</w:t></w:r></w:p>')

    paragraphs = [
        numbered(8, "abc", "异常编号的一段文字"),  # ilvl 非数字：跳过这一层，不报错
        numbered(9, "1", "父层没出现"),  # 父层没出现时用父层的 start（5），本层第一个是 3
        numbered(7, "0", "题目甲"),
        numbered(7, "1", "子项"),
        numbered(7, "9", "十级"),  # %10 不能被 %1 误替换
        numbered(9, "0", "越界百分号"),  # %2 超出当前层：清掉
        '<w:p><w:r><w:t>1. 某病毒特征？</w:t></w:r><w:r><w:br/><w:t>A. 甲</w:t></w:r>'
        '<w:r><w:cr/><w:t>B. 乙</w:t></w:r></w:p>',
    ]
    path = m1_env.tmp_path / "badnum.docx"
    data = _build_custom_docx(path, _docx_document(paragraphs), numbering_xml=numbering)
    att = StoredAttachment("4" * 24, 1, "badnum.docx", len(data), "", ".docx", path, "x")
    text = read_attachments([att], m1_env.tmp_path / "work_num")[0].text
    assert "异常编号的一段文字" in text
    assert "5.3. 父层没出现" in text
    assert "5. 题目甲" in text and "5.1. 子项" in text
    assert "50. 十级" in text and "20." not in text
    assert "5. 越界百分号" in text and "%2" not in text
    assert "1. 某病毒特征？\nA. 甲\nB. 乙" in text


def test_review_docx_mixed_images_follow_their_question(m1_env, monkeypatch):
    """图文混排 DOCX：题干里有「【图 N】」的题，图片随该题所在的检索批和回答批发送。"""
    from lecture_analyzer.llm import ImagePart

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
    texts = [
        f"1、哮喘产生最直接的原因是什么，治疗应从哪几个方面进行？{_PAD}",
        f"2、下面这个结构式属于哪一类抗高血压药物，请说明构效关系。{_PAD}",
        f"3、胃最易发生什么疾病，临床应如何选择药物治疗？{_PAD}",
        f"4、心绞痛急性发作期临床治疗主要采用什么药物？{_PAD}",
    ]
    paragraphs = ['<w:p><w:r><w:t>药理学图文混排作业</w:t></w:r></w:p>']
    for position, text in enumerate(texts, start=1):
        image = f"<w:r>{_blip('rId1')}</w:r>" if position == 2 else ""
        paragraphs.append(f'<w:p><w:r><w:t>{text}</w:t></w:r>{image}</w:p>')
    mixed = _docx_attachment(m1_env, course.id, "mixed.docx", _docx_document(paragraphs),
                             _image_rels(1), {"word/media/img1.png": TINY_PNG}, token="5")
    content = read_attachments([mixed], m1_env.tmp_path / "work_mixed")[0]
    assert len(content.images) == 1 and "【图 1】" in content.text
    questions = split_homework_questions(content.text)
    assert len(questions) == 4
    assert "【图 1】" in questions[1].text and "【图 1】" not in questions[0].text

    provider = DynamicMultiProvider({index: [51] for index in range(1, 5)},
                                    profile=make_profile(name="fake", vision=True))
    result = _run_answer(m1_env, monkeypatch, provider, "回答这份作业", mixed, course_id=course.id)
    assert result["question_count"] == 4 and "【图 1】" in result["questions"][1]["question"]
    retrieval = [[sum(1 for part in call["parts"] if isinstance(part, ImagePart))]
                 for call in provider.calls if call["schema"].__name__ == "QARetrievalBatch"]
    answers = [[sum(1 for part in call["parts"] if isinstance(part, ImagePart))]
               for call in provider.calls if call["schema"].__name__ == "QAAnswerBatch"]
    assert retrieval == [[1]]
    assert answers == [[1], [0]]  # 第 1 批（含第 2 题）发出图片，第 2 批（第 4 题）不发


def test_review_frontend_preview_resets_range_and_hides_on_failure():
    """前端：非逐题模式清空并禁用题号范围；预览失败隐藏旧预览并重置控件。"""
    app_js = (Path(__file__).resolve().parents[1] / "src" / "lecture_analyzer" / "web"
              / "static" / "qa.js").read_text(encoding="utf-8")
    assert "function resetRangeField()" in app_js
    reset_block = app_js.split("function resetRangeField()", 1)[1].split("}", 1)[0]
    assert "rangeWrap.hidden = true" in reset_block
    assert 'rangeInput.value = "";' in reset_block and "rangeInput.disabled = true;" in reset_block
    hide_block = app_js.split("function hidePreview()", 1)[1].split("}\n", 1)[0]
    assert "previewBox.hidden = true" in hide_block and "resetRangeField();" in hide_block
    # 预览请求失败的 catch 分支要隐藏旧预览（不能只是空注释）
    assert "// 预览失败（含 403/500 等非 JSON 响应）不影响正常提问，但要把上一次的预览清掉" in app_js
    failure_tail = app_js.split("// 预览失败（含 403/500 等非 JSON 响应）不影响正常提问，但要把上一次的预览清掉", 1)[1]
    assert failure_tail.lstrip().startswith("hidePreview();")
    assert "if (p.mode === \"multi\")" in app_js and "rangeInput.disabled = false;" in app_js


# ---------- 第 6 批：发布前修复（P1 混排扫描件重读与回退上限、P2-A 共用材料图片、P2-B 纯图 DOCX 坏图计数） ----------


def test_prerelease_p1_mixed_image_text_pdf_plus_scan_ocr_and_fallback(m1_env, monkeypatch):
    """12 页图文 PDF + 2 页扫描 PDF：预览与 ocr_multi 一致触发识别；不足 3 题退回单题也不超 8 张图。"""
    from lecture_analyzer.qa_attachments import MAX_IMAGE_PAGES

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)

    doc = pymupdf.open()
    for page_no in range(1, 13):
        page = doc.new_page(width=240, height=240)
        page.insert_text((20, 30), f"Note p{page_no}")
        page.insert_image(pymupdf.Rect(20, 50, 120, 150), stream=TINY_PNG)
    img12_bytes = doc.tobytes()
    doc.close()

    img12 = save_attachment(m1_env.cfg.data_dir, course.id, "imgtext12.pdf", img12_bytes)
    scan2 = save_attachment(m1_env.cfg.data_dir, course.id, "scan2.pdf",
                            _make_blank_pdf(m1_env.tmp_path / "scan2_p1.pdf", pages=2))

    preview = preview_homework(m1_env.cfg, [img12, scan2])
    assert preview["mode"] == "scanned" and preview["scanned_pages"] == 2 and preview["ocr_calls"] == 1

    def image_calls(provider, schema_name: str) -> list[int]:
        return [sum(1 for part in call["parts"] if isinstance(part, qa_module.ImagePart))
                for call in provider.calls if call["schema"].__name__ == schema_name]

    # 1) OCR 识别出 4 题：必须确实调起 PageDigestBatch（2 页），不被前置 12 图占满
    scan_text = {
        1: "药理学扫描作业\n1、哮喘产生最直接的原因是什么，治疗应从哪几个方面进行？{0}\n"
           "2、简述抗高血压药物分类及代表药物的药理学特点。{0}".format(_PAD),
        2: "3、心绞痛急性发作期临床治疗主要采用什么药物？{0}\n"
           "4、骨质疏松症临床治疗以哪些药物为基药？{0}".format(_PAD),
    }
    p_ok = OcrAwareProvider({1: [51], 2: [46], 3: [44], 4: [67]}, ocr_pages=scan_text)
    r_ok = _run_with_attachments(m1_env, monkeypatch, p_ok, "逐题作答", [img12, scan2],
                                 course_id=course.id, ocr_multi=True)
    assert image_calls(p_ok, "PageDigestBatch") == [2]
    assert r_ok["multi"] is True and r_ok["ocr_multi"] is True and r_ok["question_count"] == 4

    # 2) OCR 识别不足 3 题或全部未出文字：退回单题路径时图片总数不超过 MAX_IMAGE_PAGES（8）
    p_few = OcrAwareProvider({}, ocr_pages={1: "仅有一张曲线示意图", 2: "图注说明"})
    r_few = _run_with_attachments(m1_env, monkeypatch, p_few, "解释图表", [img12, scan2],
                                  course_id=course.id, ocr_multi=True)
    assert not r_few.get("multi")
    assert image_calls(p_few, "PageDigestBatch") == [2]
    assert image_calls(p_few, "QARetrieval") == [MAX_IMAGE_PAGES]
    assert image_calls(p_few, "QAAnswer") == [MAX_IMAGE_PAGES]

    # 3) 有效图片不足 2 张不进入 OCR（如 10 张图里 9 张损坏的纯图 DOCX，以及重读仍不足 2 页时）：退回 list(contents)
    bad9_doc = _docx_document([f"<w:p><w:r>{_blip(f'rId{i}')}</w:r></w:p>" for i in range(1, 11)])
    bad9_media = {f"word/media/img{i}.png": (TINY_PNG if i == 1 else b"broken") for i in range(1, 11)}
    bad9 = _docx_attachment(m1_env, course.id, "bad9.docx", bad9_doc, _image_rels(10), bad9_media, token="6")
    p_skip = OcrAwareProvider({})
    r_skip = _run_with_attachments(m1_env, monkeypatch, p_skip, "看图回答", [img12, bad9],
                                   course_id=course.id, ocr_multi=True)
    assert image_calls(p_skip, "PageDigestBatch") == []
    assert image_calls(p_skip, "QARetrieval") == [MAX_IMAGE_PAGES]
    assert image_calls(p_skip, "QAAnswer") == [MAX_IMAGE_PAGES]
    assert not r_skip.get("multi")

    # 重读扫描件抛出异常导致可识别页不足 2 页（len(pages) < 2）：同样退回原 8 图 contents，不漏出 12 图
    orig_read = qa_module.read_attachments

    def fail_expand(items, *args, **kwargs):
        if kwargs.get("max_image_pages", 0) > MAX_IMAGE_PAGES:
            raise LibraryError("重读受限")
        return orig_read(items, *args, **kwargs)

    monkeypatch.setattr(qa_module, "read_attachments", fail_expand)
    p_len = OcrAwareProvider({})
    r_len = _run_with_attachments(m1_env, monkeypatch, p_len, "看图回答", [img12, scan2],
                                  course_id=course.id, ocr_multi=True)
    assert image_calls(p_len, "PageDigestBatch") == []
    assert image_calls(p_len, "QARetrieval") == [MAX_IMAGE_PAGES]
    assert image_calls(p_len, "QAAnswer") == [MAX_IMAGE_PAGES]
    assert not r_len.get("multi")


def test_prerelease_p2a_docx_shared_images_sent_per_batch_and_deduped(m1_env, monkeypatch):
    """P2-A：共用材料中的「【图 N】」随每批发送，同批内按附件与图片编号去重（不重复发图 1）。"""
    from lecture_analyzer.llm import ImagePart

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
    paragraphs = [
        f"<w:p><w:r><w:t>共用阅读材料：请结合下面的药理作用曲线图与分子结构式回答以下各题。</w:t></w:r><w:r>{_blip('rId1')}</w:r></w:p>",
        f"<w:p><w:r><w:t>1、哮喘产生最直接的原因是什么，治疗应从哪几个方面进行？{_PAD}</w:t></w:r></w:p>",
        f"<w:p><w:r><w:t>2、请根据下图结构式说明抗高血压药物分类及特点：{_PAD}</w:t></w:r><w:r>{_blip('rId2')}</w:r></w:p>",
        f"<w:p><w:r><w:t>3、胃最易发生什么疾病，临床应如何选择药物治疗？{_PAD}</w:t></w:r></w:p>",
        f"<w:p><w:r><w:t>4、心绞痛急性发作期临床治疗主要采用什么药物？{_PAD}</w:t></w:r></w:p>",
    ]
    att = _docx_attachment(
        m1_env, course.id, "shared_mix.docx", _docx_document(paragraphs), _image_rels(2),
        {"word/media/img1.png": TINY_PNG, "word/media/img2.png": TINY_PNG}, token="7",
    )
    provider = DynamicMultiProvider({i: [51] for i in range(1, 5)}, profile=make_profile(name="fake", vision=True))
    result = _run_answer(m1_env, monkeypatch, provider, "回答全部", att, course_id=course.id)
    assert result["question_count"] == 4
    # 第 1 批含 Q1–Q3（共用图 1 + Q2 的图 2）→ 合并去重后正好 2 张图；第 2 批含 Q4（共用图 1）→ 1 张图
    retrieval = [sum(1 for p in c["parts"] if isinstance(p, ImagePart))
                 for c in provider.calls if c["schema"].__name__ == "QARetrievalBatch"]
    answers = [sum(1 for p in c["parts"] if isinstance(p, ImagePart))
               for c in provider.calls if c["schema"].__name__ == "QAAnswerBatch"]
    assert retrieval == [2]
    assert answers == [2, 1]


def test_prerelease_p2b_pure_docx_corrupt_images_not_counted(m1_env):
    """P2-B：纯图 DOCX 的图片总数不计入损坏图片，page_count 与 truncated 保持一致。"""
    from lecture_analyzer.qa_attachments import MAX_IMAGE_PAGES

    doc = _docx_document([f"<w:p><w:r>{_blip(f'rId{i}')}</w:r></w:p>" for i in range(1, 11)])
    # 10 张图里第 2、9 张损坏：恰好剩 8 张有效图，不应标截断也不应算成 10 页
    media_8_ok = {f"word/media/img{i}.png": (b"not-a-png" if i in (2, 9) else TINY_PNG) for i in range(1, 11)}
    att_8 = _docx_attachment(m1_env, 1, "pure10_corrupt2.docx", doc, _image_rels(10), media_8_ok, token="8")
    c_8 = read_attachments([att_8], m1_env.tmp_path / "work_corrupt8")[0]
    assert not c_8.has_text and len(c_8.images) == MAX_IMAGE_PAGES
    assert c_8.page_count == 8 and c_8.truncated is False
    prev_8 = preview_homework(m1_env.cfg, [att_8])
    assert prev_8["scanned_pages"] == 8 and prev_8["ocr_calls"] == 2 and prev_8["truncated"] is False

    # 第 2 张损坏、第 9/10 张有效（共 9 张有效图）：前 8 张入列，第 10 张超额记截断、total=9
    media_9_ok = {f"word/media/img{i}.png": (b"not-a-png" if i == 2 else TINY_PNG) for i in range(1, 11)}
    att_9 = _docx_attachment(m1_env, 1, "pure10_corrupt1.docx", doc, _image_rels(10), media_9_ok, token="9")
    c_9 = read_attachments([att_9], m1_env.tmp_path / "work_corrupt9")[0]
    assert len(c_9.images) == MAX_IMAGE_PAGES and c_9.page_count == 9 and c_9.truncated is True
    prev_9 = preview_homework(m1_env.cfg, [att_9])
    assert prev_9["scanned_pages"] == 9 and prev_9["truncated"] is True

    # 超额成员为空文件时，不计入 total 也不标记 truncated
    media_empty = {f"word/media/img{i}.png": (b"" if i in (9, 10) else TINY_PNG) for i in range(1, 11)}
    att_emp = _docx_attachment(m1_env, 1, "pure8_empty2.docx", doc, _image_rels(10), media_empty, token="a")
    c_emp = read_attachments([att_emp], m1_env.tmp_path / "work_emp")[0]
    assert len(c_emp.images) == 8 and c_emp.page_count == 8 and c_emp.truncated is False
