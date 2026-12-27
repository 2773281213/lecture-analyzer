"""第六轮：多题作业的题目拆分、分题检索、逐题校验、课件正文与追问重答。"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from pathlib import Path

import pytest

from lecture_analyzer.asr.base import Segment
from lecture_analyzer.conversations import QATurn
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.knowledge import CourseMemory, ResolvedIntegration, ResolvedKP
from lecture_analyzer.library import Library, PageRef
from lecture_analyzer.llm import HarnessChannel, LLMError, Usage
from lecture_analyzer.materials import MaterialStore
from lecture_analyzer.pipeline import qa as qa_module
from lecture_analyzer.pipeline import report_input as report_input_module
from lecture_analyzer.pipeline.qa import (
    _cn_number,
    _normalize_choice,
    _question_numbers_in,
    _question_refs_in,
    answer_question,
)
from lecture_analyzer.pipeline.qa_questions import Question, detect_homework, split_homework_questions
from lecture_analyzer.pipeline.report_input import build_evidence
from lecture_analyzer.pipeline.scoring import score_course
from lecture_analyzer.qa_attachments import StoredAttachment, read_attachments
from lecture_analyzer.schemas import KnowledgePointNote, LectureNotes, PageDigest

from .conftest import FakeProvider, RoutingProvider, assert_no_open_transaction, make_profile

PHARM_QUESTIONS = [
    "1、哮喘产生最直接的原因是什么，治疗应从哪几个方面进行，临床如何进行药物组配；",
    "2、从血压形成因素考虑，简述抗高血压药物分类及代表药物，其中泌尿系统中能应用于抗血压有哪些，且其哪些结构特点决定其不良反应；",
    "3、胃最易发生什么疾病，该疾病产生原因是什么，临床应如何选择药物；",
    "4、菌生物各有哪些细胞结构，临床上治疗菌生物疾病主要有哪些机制；",
    "5、简述镇静催眠药物主要药理学作用；为什么说镇静催眠药物基本不存在生理睡眠状态，临床使用的药物主要有哪些药理学作用；",
    "6、从血栓形成过程，论述临床如何应用抗血栓药物；",
    "7、药物体内过程包括那几部分，药物产生药理学作用发生在哪个环节，病理部位药物稳态浓度高低有与哪些因素有关；",
    "8、解热镇痛药物分几类，每类药物在使用过程中，主要用于哪些疾病；",
    "9、心绞痛产生直接原因是什么，急性发作期，临床治疗主要采用什么药物；",
    "10、骨质疏松症产生主要原因是什么，临床治疗，以哪些药物为基药；",
]

PHARM_PLAN = {
    1: [(51, "哮喘的病因与治疗"), (5, "药物体内过程")],
    2: [(46, "抗高血压药物分类"), (31, "利尿药")],
    3: [(54, "消化性溃疡")],
    4: [(68, "病原微生物结构"), (70, "抗菌药不良反应与细菌耐药机制")],
    5: [(23, "镇静催眠药")],
    6: [(38, "抗血栓药物")],
    7: [(27, "发热机制与 NSAIDs 作用原理"), (28, "阿司匹林"), (29, "其他非甾体抗炎药")],
    8: [(43, "心绞痛病因机制与临床分型"), (44, "硝酸酯类抗心绞痛药")],
    9: [(45, "钙通道阻滞剂与 β 受体阻断药抗心绞痛")],
    12: [(67, "骨质疏松防治与钙磷代谢调节药物")],
}
PHARM_PAGE_TEXT = {
    7: ("三、解热镇痛抗炎药物分类",
        "三、解热镇痛抗炎药物分类：水杨酸盐类、乙酰苯胺类、芳基乙酸类、芳基丙酸类、1,2-苯并噻嗪类、选择性 COX-2 抑制药。"),
    77: ("第六节 抗心绞痛药物学",
         "第六节 抗心绞痛药物学：心绞痛是冠状动脉供血不足导致心肌急剧、暂时缺血缺氧的临床综合征。"),
    78: ("一、心绞痛",
         "一、心绞痛：急性发作期常用硝酸甘油、硝酸异山梨酯等硝酸酯类药物，也可用钙通道阻滞剂。"),
    71: ("（二）骨质疏松", "（二）骨质疏松：破骨与成骨之间失衡，骨吸收大于骨形成。"),
    72: ("破骨与成骨之间失衡", "破骨与成骨之间失衡是骨质疏松发生的关键环节。"),
    73: ("化学因素", "化学因素包括钙、磷代谢和激素水平变化。"),
}


def _seed_course(library: Library, media: Path):
    """建一门带 12 讲、18 个知识点和课件页的药理学课程。"""
    course = library.add_course("药理学作业", CourseSettings(subject="药理学"))
    library.update_course(course.id, slides="provided", exam_plan="skipped")
    material = MaterialStore(library).add(course, "slides", "药理学课件.pdf", "test")
    MaterialStore(library).save_pages(material.id, [
        PageDigest(page_no=page_no, title=title, content_md=content, terms=[])
        for page_no, (title, content) in PHARM_PAGE_TEXT.items()
    ])
    for seq in range(1, 13):
        lecture = library.add_lecture(course, seq, [media], title=f"第{seq}讲")
        rows = PHARM_PLAN.get(seq, [])
        if not rows:
            continue
        segments = [Segment(i * 1000, i * 1000 + 900, f"第{seq}讲第{i}句课程内容。") for i in range(1, 4)]
        library.replace_segments(lecture.id, segments)
        notes = []
        resolved = []
        pages: list[PageRef] = []
        for note_index, (key, name) in enumerate(rows, start=1):
            slide_pages: list[int] = []
            if seq == 7:
                pages = [PageRef(material.id, 7)]
                slide_pages = [1]
            elif seq == 8:
                pages = [PageRef(material.id, 77), PageRef(material.id, 78)]
                slide_pages = [note_index]
            elif seq == 9:
                pages = [PageRef(material.id, 78)]
                slide_pages = [1]
            elif seq == 12:
                pages = [PageRef(material.id, 71), PageRef(material.id, 72), PageRef(material.id, 73)]
                slide_pages = [1, 2, 3]
            notes.append(KnowledgePointNote(
                name=name, summary_md=f"{name}：课程笔记要点。" + "要点" * 80,
                slide_pages=slide_pages, segment_ids=[1], minutes=2.0,
            ))
            resolved.append(ResolvedKP(note_index=note_index, key=key, is_new=True, name=name,
                                       chapter="药理学", aliases=[], role="first", minutes=2.0))
        library.save_notes(lecture.id, LectureNotes(
            title=f"第{seq}讲", outline=[name for _, name in rows], knowledge_points=notes,
            examples=[], homework=[], signals=[],
        ), "fake", "fake", pages=pages)
        CourseMemory(library).apply(course, lecture.id, ResolvedIntegration(
            kps=resolved, signal_keys=[], references=[]))
    return course


def _attachment(path: Path, course_id: int, text: str) -> StoredAttachment:
    path.write_text(text, encoding="utf-8")
    return StoredAttachment(id="a" * 24, course_id=course_id, name="hw.txt", size=path.stat().st_size,
                            mime="text/plain", suffix=".txt", path=path, created_at="2026-11-30T00:00:00")


class DynamicMultiProvider(FakeProvider):
    """按输入里的题号返回逐题结果；回答时优先引用本批可见的 P 证据。"""

    def __init__(self, question_keys: dict[int, list[int]], *, fail_batches: set[int] | None = None,
                 profile=None, check_transaction: bool = True):
        super().__init__([], profile or make_profile(name="fake"))
        self.question_keys = question_keys
        self.fail_batches = fail_batches or set()
        self.answer_calls = 0
        self.lock = threading.Lock()
        self.check_transaction = check_transaction

    def _complete(self, parts, *, system, schema, effort, max_tokens):
        if self.check_transaction:
            assert_no_open_transaction()
        self.calls.append({"parts": list(parts), "system": system, "schema": schema,
                           "effort": effort, "max_tokens": max_tokens})
        text = parts[0].text
        if schema is not None and schema.__name__ == "QARetrievalBatch":
            indexes = [int(value) for value in re.findall(r"^Q(\d+)：", text, re.M)]
            return json.dumps({"questions": [
                {"index": index, "knowledge_points": [f"K{key}" for key in self.question_keys[index]],
                 "lectures": []}
                for index in indexes
            ]}, ensure_ascii=False), Usage(input_tokens=10, output_tokens=5)
        if schema is not None and schema.__name__ == "QAAnswerBatch":
            with self.lock:
                self.answer_calls += 1
                call_number = self.answer_calls
            if call_number in self.fail_batches:
                raise LLMError("本批回答失败", usage=Usage(input_tokens=1000, output_tokens=500))
            indexes = [int(value) for value in re.findall(r"^### 第 (\d+) 题", text, re.M)]
            blocks = re.split(r"(?=^### 第 \d+ 题)", text, flags=re.M)
            answers = []
            for block in blocks:
                match = re.search(r"^### 第 (\d+) 题", block, re.M)
                if match is None:
                    continue
                index = int(match.group(1))
                allowed = re.findall(r"\[([QMPENT]\d+)\]", block.split("本题可引用编号：", 1)[-1].split("\n", 1)[0])
                cite = next((eid for eid in allowed if eid.startswith("P")), allowed[0] if allowed else "")
                if cite:
                    answers.append({"index": index, "answer_md": f"依据课程内容回答 [{cite}]",
                                    "choice": "", "basis": "course", "supplement_md": ""})
                else:
                    answers.append({"index": index, "answer_md": "课程中没有找到依据。",
                                    "choice": "", "basis": "none", "supplement_md": ""})
            return json.dumps({"answers": answers}, ensure_ascii=False), Usage(input_tokens=10, output_tokens=5)
        raise AssertionError(f"未预期的 schema: {schema}")


def _run_answer(m1_env, monkeypatch, provider, question: str, attachment=None, history=(), course_id=None,
                workers: int = 1):
    monkeypatch.setattr(qa_module, "create_provider", lambda _profile: provider)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(course_id or m1_env.course_id)
        attachments = [attachment] if attachment is not None else []
        return answer_question(m1_env.cfg, library, course, question, report=lambda _: None,
                               history=list(history), attachments=attachments, workers=workers)


def test_split_pharm_homework_and_reject_single_subquestions():
    questions = split_homework_questions("制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    assert len(questions) == 10 and [q.index for q in questions] == list(range(1, 11))
    single = "请回答下面的问题：\n1. 什么是受体？\n2. 什么是量效关系？\n3. 什么是半数有效量？\n请分点说明。"
    assert split_homework_questions(single) == []


def test_split_100_choice_questions_with_navigation_noise():
    lines = ["作业", "一. 单选题（100分）", "题量: 100"]
    for index in range(1, 101):
        lines += [str(index), str(index + 10), str(index + 20)]
        lines.append(f"{index}. (单选题) 第{index}题的题干内容，请选择最恰当的一项。( )")
        lines += ["A 选项甲", "B 选项乙", "C 选项丙", "D 选项丁"]
    questions = split_homework_questions("\n".join(lines))
    assert len(questions) == 100 and questions[0].index == 1 and questions[-1].index == 100
    assert all(q.is_choice for q in questions)


def test_multi_pharm_acceptance_all_questions_grounded_with_page_content(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "pharm_hw.txt", course.id,
                                 "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    provider = DynamicMultiProvider({index: keys for index, keys in enumerate([
        [51], [46, 31], [54], [68, 70], [23], [38], [5], [27, 28, 29], [43, 44, 45], [67],
    ], start=1)})
    result = _run_answer(m1_env, monkeypatch, provider, "回答附件里的 10 道题", attachment,
                         course_id=course.id)
    assert result["multi"] and result["question_count"] == 10
    assert result["coverage"] == {"total": 10, "grounded": 10, "inferred": 0, "missing": 0, "failed": 0}
    assert any(kp["key"] == 51 for kp in result["questions"][0]["kps"])
    assert any(kp["key"] == 31 for kp in result["questions"][1]["kps"])
    assert {kp["key"] for kp in result["questions"][8]["kps"]} >= {43, 44, 45}
    assert any(kp["key"] == 67 for kp in result["questions"][9]["kps"])
    # 全部证据编号共享同一份 Evidence，引用的 P 证据必须真的带课件正文
    assert result["evidence"] and all(eid in result["evidence"] for item in result["questions"] for eid in item["evidence"])
    assert any("水杨酸盐类" in view.get("content", "") for view in result["evidence"].values())
    assert any("心绞痛" in view.get("content", "") for view in result["evidence"].values())
    assert any("骨质疏松" in view.get("content", "") for view in result["evidence"].values())
    answer_inputs = [call["parts"][0].text for call in provider.calls
                     if call["schema"] is not None and call["schema"].__name__ == "QAAnswerBatch"]
    assert any("水杨酸盐类" in text for text in answer_inputs)
    assert len([call for call in provider.calls if call["schema"].__name__ == "QARetrievalBatch"]) == 1


def test_multi_100_choice_batches_and_coverage(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        lines = ["作业", "一. 单选题（100分）", "题量: 100"]
        for index in range(1, 101):
            lines += [str(index), str(index + 10), str(index + 20)]
            lines.append(f"{index}. (单选题) 第{index}题的题干内容，请选择最恰当的一项。( )")
            lines += ["A 选项甲", "B 选项乙", "C 选项丙", "D 选项丁"]
        attachment = _attachment(m1_env.tmp_path / "virus_hw.txt", course.id, "\n".join(lines))
    keys = [5, 23, 27, 28, 29, 31, 38, 43, 44, 45, 46, 51, 54, 67, 68, 70]
    provider = DynamicMultiProvider({index: [keys[(index - 1) % len(keys)]] for index in range(1, 101)})
    result = _run_answer(m1_env, monkeypatch, provider, "回答这些问题", attachment, course_id=course.id)
    assert result["multi"] and result["question_count"] == 100
    assert result["coverage"]["total"] == 100 and result["coverage"]["grounded"] == 100
    assert len([call for call in provider.calls if call["schema"].__name__ == "QARetrievalBatch"]) == 5
    assert len([call for call in provider.calls if call["schema"].__name__ == "QAAnswerBatch"]) == 10
    first_answer = next(call["parts"][0].text for call in provider.calls
                        if call["schema"].__name__ == "QAAnswerBatch")
    assert "第 100 题" not in first_answer and "第 1 题" in first_answer


def test_multi_one_batch_failure_keeps_other_answers(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "pharm_hw.txt", course.id,
                                 "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    provider = DynamicMultiProvider({index: [key] for index, key in enumerate(
        [51, 46, 54, 68, 23, 38, 5, 27, 43, 67], start=1)}, fail_batches={1})
    result = _run_answer(m1_env, monkeypatch, provider, "回答附件里的 10 道题", attachment, course_id=course.id)
    assert result["coverage"]["failed"] == 3
    assert result["coverage"]["grounded"] == 7
    assert result["found"] is True
    assert "回答失败" in result["answer_md"]


def test_multi_all_answer_batches_fail_raises(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "pharm_hw.txt", course.id,
                                 "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    provider = DynamicMultiProvider({index: [key] for index, key in enumerate(
        [51, 46, 54, 68, 23, 38, 5, 27, 43, 67], start=1)}, fail_batches={1, 2, 3, 4})
    with pytest.raises(LLMError, match="本批回答失败"):
        _run_answer(m1_env, monkeypatch, provider, "回答附件里的 10 道题", attachment, course_id=course.id)


def test_followup_reanswers_only_q9_with_lecture_hint(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "pharm_hw.txt", course.id,
                                 "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    provider = DynamicMultiProvider({
        1: [51], 2: [46, 31], 3: [54], 4: [68, 70], 5: [23],
        6: [38], 7: [5], 8: [27, 28, 29], 9: [43, 44, 45], 10: [67],
    })
    first = _run_answer(m1_env, monkeypatch, provider, "回答附件里的 10 道题", attachment, course_id=course.id)
    turn = QATurn(1, course.id, None, 1, "回答附件里的 10 道题", first, ["fake"], "2026-11-30T00:00:00")
    provider.calls.clear()
    result = _run_answer(m1_env, monkeypatch, provider,
                         "我已经翻到第九题的答案了，在第八讲及第九讲，请再看一遍", history=[turn],
                         course_id=course.id)
    assert result["multi"] and result["question_count"] == 1
    assert result["questions"][0]["index"] == 9
    assert {kp["key"] for kp in result["questions"][0]["kps"]} >= {43, 44, 45}
    retrieval = next(call["parts"][0].text for call in provider.calls
                     if call["schema"].__name__ == "QARetrievalBatch")
    assert "第八讲及第九讲" in retrieval and "上一轮" not in retrieval  # 原始问题作为补充要求传入
    assert "Q9：" in retrieval


def test_single_question_gets_page_content(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
    routes = {
        "QARetrieval": [json.dumps({"knowledge_points": ["K43", "K44", "K45"], "lectures": []},
                                   ensure_ascii=False)],
        "QAAnswer": [json.dumps({"found": True, "answer_md": "心绞痛 [P1]", "supplement_md": ""},
                                 ensure_ascii=False)],
    }
    provider = RoutingProvider(routes, make_profile(name="fake"))
    monkeypatch.setattr(qa_module, "create_provider", lambda _profile: provider)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(course.id)
        result = answer_question(m1_env.cfg, library, course, "心绞痛产生的直接原因及急性期用药",
                                 report=lambda _: None)
    answer_input = next(call["parts"][0].text for call in provider.calls
                        if call["schema"].__name__ == "QAAnswer")
    assert "第六节 抗心绞痛药物学" in answer_input
    assert any("心绞痛" in view.get("content", "") for view in result["evidence"].values())


def test_course_only_clears_supplement_and_auto_detects_phrase(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
    routes = {
        "QARetrieval": [json.dumps({"knowledge_points": ["K43", "K44", "K45"], "lectures": []},
                                   ensure_ascii=False)],
        "QAAnswer": [json.dumps({"found": True, "answer_md": "心绞痛 [P1]",
                                 "supplement_md": "通用知识补充"}, ensure_ascii=False)],
    }
    provider = RoutingProvider(routes, make_profile(name="fake"))
    monkeypatch.setattr(qa_module, "create_provider", lambda _profile: provider)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(course.id)
        result = answer_question(
            m1_env.cfg, library, course,
            "不得联网搜索，所有内容必须从课程记忆中寻找：心绞痛产生的直接原因是什么，急性期主要用什么药",
            report=lambda _: None,
        )
    assert result["course_only"] is True
    assert result["course_only_source"] == "question"
    assert result["supplement_md"] == ""


def test_no_evidence_choice_is_moved_to_inference_and_not_selected(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "pharm_hw.txt", course.id,
                                 "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    questions = split_homework_questions("制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    routes = {
        "QARetrievalBatch": [json.dumps({"questions": [
            {"index": question.index, "knowledge_points": [], "lectures": []} for question in questions
        ]}, ensure_ascii=False)],
        "QAAnswerBatch": [json.dumps({"answers": [
            {"index": question.index, "answer_md": "A 选项甲", "choice": "A",
             "basis": "none", "supplement_md": ""}
            for question in questions
        ]}, ensure_ascii=False)],
    }
    provider = RoutingProvider(routes, make_profile(name="fake"))
    result = _run_answer(m1_env, monkeypatch, provider, "回答附件里的 10 道题", attachment, course_id=course.id)
    assert result["coverage"]["missing"] == 10
    assert all(item["choice"] == "" for item in result["questions"])
    # 没有知识点的题不送回答模型：直接生成「课程中没有找到依据」，不借用同批其他题的选项
    assert all(item["inferred_choice"] == "" for item in result["questions"])
    assert not [call for call in provider.calls if call["schema"].__name__ == "QAAnswerBatch"]
    assert all("课程中没有找到依据" in item["answer_md"] for item in result["questions"])


def test_chinese_lecture_numbers_are_recognized():
    from lecture_analyzer.pipeline.qa import _lecture_seqs_in_question
    assert _lecture_seqs_in_question("第八讲及第九讲") == {8, 9}
    assert _lecture_seqs_in_question("第十二讲") == {12}


def test_report_evidence_p_has_no_content(m1_env):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        scoring = score_course(library, course, m1_env.cfg.scoring)
        evidence = build_evidence(library, course, scoring)
    assert all("content" not in view for number, view in evidence.views.items() if number.startswith("P"))


def test_multi_result_page_renders_cards(m1_env):
    from lecture_analyzer.conversations import QAStore
    from .test_web_analysis import _client

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        result = {
            "question": "作业", "answer_md": "共 2 题：课程有依据 0 题，推断 0 题，未找到 2 题",
            "supplement_md": "", "found": False, "kps": [], "lectures": [], "scope": None,
            "evidence": {}, "attachments": [], "models": {"retrieve": "fake", "answer": "fake"},
            "note": "", "multi": True, "question_count": 2,
            "coverage": {"total": 2, "grounded": 0, "inferred": 0, "missing": 2, "failed": 0},
            "tutor_skipped": True, "followup_note": "本次作业分节重新编号，已按全文顺序定位。",
            "citation_ok": False,
            "questions": [
                {"index": 1, "question": "第一题题干", "label": "一、1", "shared": "", "is_choice": False, "kps": [],
                 "answer_md": "课程中没有找到依据。", "supplement_md": "", "choice": "",
                 "inferred_choice": "", "inferred_md": "", "basis": "none", "evidence": [],
                 "citation_ok": True},
                {"index": 2, "question": "第二题题干", "label": "二、3", "shared": "", "is_choice": False, "kps": [],
                 "answer_md": "课程中没有找到依据。", "supplement_md": "", "choice": "",
                 "inferred_choice": "", "inferred_md": "", "basis": "none", "evidence": [],
                 "citation_ok": True},
            ],
        }
        QAStore(library).add(course, None, 1, "作业", result, ["fake"])
    client = _client(m1_env)
    page = client.get(f"/courses/{course.id}/qa?thread=1").text
    assert "一题一题答，2 题" in page
    assert "第 1 题" in page and "第 2 题（二、3）" in page
    assert "课里没找到" in page
    assert "一次问很多题时不能先引导，下面直接给了答案" in page
    assert "本次作业分节重新编号" in page
    assert "有的题没写出自课里哪儿" in page


def test_course_only_source_controls_checkbox_and_chip(m1_env):
    from lecture_analyzer.conversations import QAStore
    from .test_web_analysis import _client

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        store = QAStore(library)
        store.add(course, None, 1, "自动识别", {
            "question": "不要联网，心绞痛用什么药", "answer_md": "答", "supplement_md": "", "found": True,
            "kps": [], "lectures": [], "scope": None, "evidence": {}, "attachments": [],
            "models": {"retrieve": "fake", "answer": "fake"}, "note": "", "course_only": True,
            "course_only_source": "question",
        }, ["fake"])
    client = _client(m1_env)
    page = client.get(f"/courses/{course.id}/qa?thread=1").text
    assert "按你写的要求，只用课上的内容" in page
    assert 'name="course_only" value="1" checked' not in page

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(course.id)
        QAStore(library).add(course, None, 2, "勾选", {
            "question": "心绞痛用什么药", "answer_md": "答", "supplement_md": "", "found": True,
            "kps": [], "lectures": [], "scope": None, "evidence": {}, "attachments": [],
            "models": {"retrieve": "fake", "answer": "fake"}, "note": "", "course_only": True,
            "course_only_source": "checkbox",
        }, ["fake"])
    page = client.get(f"/courses/{course.id}/qa?thread=2").text
    assert "只用课上的内容</span>" in page and "按你写的要求" not in page
    assert 'name="course_only" value="1" checked' in page


def test_new_pages_only_use_defined_css_variables():
    """提问页踩过：卡片底色用了没定义的变量，整块变透明。新样式里用到的变量都要有定义或给了备用值。"""
    static = Path(__file__).resolve().parents[1] / "src" / "lecture_analyzer" / "web" / "static"
    text = "".join(path.read_text(encoding="utf-8") for path in sorted(static.glob("*.css")))
    templates = "".join(p.read_text(encoding="utf-8") for p in (static.parent / "templates").glob("*.html"))
    scripts = "".join(p.read_text(encoding="utf-8") for p in static.glob("*.js"))
    defined = set(re.findall(r"(--[\w-]+)\s*:", text + templates)) | set(re.findall(r'"(--[\w-]+)"', scripts))
    used = set(re.findall(r"var\((--[\w-]+)\)", text))
    looks = "".join(path.read_text(encoding="utf-8") for path in (static.parents[1] / "looks.py", static.parent / "book_cover.py"))
    assert ".qa-item-card" in text
    assert {name for name in used - defined if name not in looks} == set()
    assert "background: var(--card);" not in text


# ---------- 第 1 组：拆题边界（复审 1–6 + B.1.4 反例） ----------

_PAD = "（请结合课堂笔记认真作答，写出必要的说明文字。）"


def _essay(topic: str) -> str:
    return f"{topic}的内容不少于十二个字，请说明理由。" + _PAD


def test_split_section_restart_keeps_every_question():
    text = ("药理学作业\n一、单选题\n"
            + "\n".join(f"{i}、{_essay(f'单选题{i}')}" for i in range(1, 6))
            + "\n二、简答题\n"
            + "\n".join(f"{i}、{_essay(f'简答题{i}')}" for i in range(1, 4)))
    questions = split_homework_questions(text)
    assert [q.label for q in questions] == ["一、1", "一、2", "一、3", "一、4", "一、5",
                                            "二、1", "二、2", "二、3"]
    assert questions[-1].text.startswith("简答题3")
    assert "二、简答题" not in questions[4].text


def test_split_part_headers_restart_numbering():
    text = ("作业\n第一部分 单选题\n"
            + "\n".join(f"{i}、{_essay(f'单选题{i}')}" for i in range(1, 4))
            + "\n第二部分 简答题\n"
            + "\n".join(f"{i}、{_essay(f'简答题{i}')}" for i in range(1, 4)))
    questions = split_homework_questions(text)
    assert len(questions) == 6
    assert questions[0].label.startswith("第一部分")
    assert questions[-1].label.startswith("第二部分")
    assert questions[-1].text.startswith("简答题3")


def test_split_cross_section_continuous_numbering_keeps_second_half():
    text = ("作业\n一、单选题\n"
            + "\n".join(f"{i}、{_essay(f'单选题{i}')}" for i in range(1, 6))
            + "\n二、简答题\n"
            + "\n".join(f"{i}、{_essay(f'简答题{i}')}" for i in range(6, 9)))
    questions = split_homework_questions(text)
    assert len(questions) == 8
    assert [q.label for q in questions] == [str(i) for i in range(1, 9)]
    assert questions[-1].text.startswith("简答题8")


def test_split_requirements_list_does_not_replace_real_questions():
    text = ("药理学作业\n作业要求：\n1. 独立完成，不得抄袭。\n2. 字迹工整，条理清楚。\n"
            "3. 答案写在答题纸上。\n"
            + "\n".join(f"{i}、{_essay(f'真题{i}')}" for i in range(1, 7)))
    questions = split_homework_questions(text)
    assert len(questions) == 6
    assert all(q.text.startswith("真题") for q in questions)
    assert all("独立完成" not in q.text for q in questions)


def test_split_parenthesized_subitems_stay_in_parent_question():
    text = "作业\n" + "\n".join(
        f"{i}、简述第{i}类药物的相关知识。\n（1）作用机制是什么\n（2）临床应用有哪些\n（3）主要不良反应有哪些"
        for i in range(1, 5)
    )
    questions = split_homework_questions(text)
    assert len(questions) == 4
    assert all("（1）作用机制" in q.text and "（3）主要不良反应" in q.text for q in questions)
    assert [q.text.splitlines()[0] for q in questions] == [f"简述第{i}类药物的相关知识。" for i in range(1, 5)]


def test_split_numbered_sublist_in_another_style_stays_in_parent():
    text = ("作业\n1、简述第1类药物的相关知识：" + _PAD + "\n1. 机制\n2. 用途\n3. 副作用\n"
            + "\n".join(f"{i}、{_essay(f'第{i}题')}" for i in range(2, 5)))
    questions = split_homework_questions(text)
    assert len(questions) == 4
    assert "1. 机制" in questions[0].text and "3. 副作用" in questions[0].text
    assert questions[1].text.startswith("第2题")


def test_split_decimal_and_percent_lines_stay_in_question():
    text = ("作业\n1、某药静脉注射后其表观分布容积为" + _PAD
            + "\n2.5 L/kg，请计算初始血药浓度。\n0.9%氯化钠注射液 500ml 静滴，请说明。\n"
            + "\n".join(f"{i}、{_essay(f'第{i}题')}" for i in range(2, 5)))
    questions = split_homework_questions(text)
    assert len(questions) == 4
    assert "2.5 L/kg" in questions[0].text and "0.9%氯化钠" in questions[0].text


def test_split_table_numbers_are_not_navigation():
    text = ("作业\n1、某药静脉注射后测得血药浓度如下表，求消除半衰期：" + _PAD
            + "\n时间(h)\n浓度(mg/L)\n1\n80\n2\n40\n4\n10\n"
            + "2、某药的时间列如下，求参数：" + _PAD + "\n1\n2\n3\n4\n"
            + "\n".join(f"{i}、{_essay(f'第{i}题')}" for i in range(3, 5)))
    questions = split_homework_questions(text)
    assert len(questions) == 4
    assert "80" in questions[0].text and "4\n10" in questions[0].text
    assert "1\n2\n3\n4" in questions[1].text


def test_split_image_only_question_keeps_its_number():
    with_header = ("作业\n" + "\n".join(f"{i}、{_essay(f'第{i}题')}" for i in range(1, 5))
                   + "\n5、\n" + "\n".join(f"{i}、{_essay(f'第{i}题')}" for i in range(6, 8)))
    questions = split_homework_questions(with_header)
    assert [q.label for q in questions] == ["1", "2", "3", "4", "5", "6", "7"]
    assert questions[4].text == "（题目为图片，见附件）"
    without_header = ("\n".join(f"{i}、{_essay(f'第{i}题')}" for i in range(1, 3))
                      + "\n3、\n" + "\n".join(f"{i}、{_essay(f'第{i}题')}" for i in range(4, 6)))
    assert len(split_homework_questions(without_header)) == 5


def test_split_missing_number_keeps_original_label():
    text = "作业\n" + "\n".join(
        f"{i}、{_essay(f'第{i}题')}" for i in [1, 2, 3, 4, 6, 7, 8]
    )
    questions = split_homework_questions(text)
    assert [q.index for q in questions] == list(range(1, 8))
    assert [q.label for q in questions] == ["1", "2", "3", "4", "6", "7", "8"]
    assert all("第5题" not in q.text for q in questions)


def _case_stem() -> str:
    return (
        "患者，男，58岁，因反复胸闷、气短3年，加重1周入院。既往高血压病史10年，哮喘病史20年。"
        "查体：血压160/95mmHg，心率88次/分，双肺可闻及哮鸣音。心电图示ST段压低。"
        "请结合病例回答下列问题："
    )


def test_split_case_with_short_subquestions_stays_single():
    text = ("附件病例\n" + _case_stem()
            + "\n1. 该患者最可能的诊断是什么？\n2. 急性发作时首选什么药物？\n3. 为什么该患者不宜选用普萘洛尔？")
    assert split_homework_questions(text) == []
    assert split_homework_questions("这是作业里的一道题，不会做：" + text[5:], require_header=True) == []


def test_split_case_with_choice_questions_keeps_shared_stem():
    text = ("阅读下面病例，回答 1-4 题\n" + _case_stem()
            + "\n1. 该患者最可能的诊断是什么？\nA 心绞痛\nB 肺炎\nC 哮喘\nD 胃炎"
            + "\n2. 首选什么药物？\nA 硝酸甘油\nB 青霉素\nC 奥美拉唑\nD 布洛芬"
            + "\n3. 不宜用哪种药？\nA 普萘洛尔\nB 硝酸甘油\nC 硝苯地平\nD 阿司匹林"
            + "\n4. 进一步检查？\nA 心电图\nB 胸片\nC 胃镜\nD 血常规")
    questions = split_homework_questions(text)
    assert len(questions) == 4 and all(q.is_choice for q in questions)
    assert all("既往高血压病史" in q.shared for q in questions)


def test_split_case_with_five_essays_keeps_shared_stem_and_all_questions():
    text = ("病例分析\n" + _case_stem() + "\n"
            + "\n".join(f"{i}、{_essay(f'病例问题{i}')}" for i in range(1, 6)))
    questions = split_homework_questions(text)
    assert len(questions) == 5
    assert all("反复胸闷" in q.shared for q in questions)


def test_split_no_header_four_essays_is_multi():
    text = "\n".join(f"{i}、{_essay(f'第{i}题')}" for i in range(1, 5))
    assert len(split_homework_questions(text)) == 4


def _virology_form() -> str:
    lines = ["作业", "一. 单选题（100分）", "题量: 100", "满分: 100", "作答时间: 11-18 至 11-30"]
    for index in range(1, 101):
        if index == 1:
            lines += [str(n) for n in range(1, 11)]
            lines.append("一. 单选题（共100题，100分）")
            lines += [str(n) for n in range(11, 16)]
        if index <= 2:
            lines += [str(n) for n in range(16 if index == 1 else 41, 41 if index == 1 else 66)]
        lines.append(f"{index}. (单选题) 第{index}题的题干内容，请选择最恰当的一项。( )")
        lines += ["A", "选项甲", "B", "选项乙", "C", "选项丙", "D", "选项丁"]
        if index == 70:
            lines.append("六、动物细胞与细胞培养")
    return "\n".join(lines)


def test_split_chaoxing_form_clears_navigation_and_topic_divider():
    questions = split_homework_questions(_virology_form())
    assert len(questions) == 100 and all(q.is_choice for q in questions)
    assert not [line for line in questions[0].text.splitlines() if line.strip().isdigit()]
    assert not [line for line in questions[1].text.splitlines() if line.strip().isdigit()]
    assert all("动物细胞与细胞培养" not in q.text for q in questions)
    assert questions[69].text.rstrip().endswith("选项丁")


def test_detect_homework_reports_consumed_attachments():
    homework = "\n".join(f"{i}、{_essay(f'第{i}题')}" for i in range(1, 5))
    found, consumed = detect_homework([homework, "这是一张课件截图里的说明文字，没有编号题目。"])
    assert len(found) == 4 and consumed == [0]


# ---------- 第 2 组：按题选页、性能与单题稳定排序 ----------

def test_rank_page_refs_keeps_original_order_on_zero_overlap():
    refs = [PageRef(9, 30), PageRef(9, 31), PageRef(9, 32), PageRef(9, 33), PageRef(3, 2)]
    digests = {ref: PageDigest(page_no=ref.page_no, title="无关标题", content_md="完全无关的页面内容", terms=[])
               for ref in refs}
    ranked = report_input_module._rank_page_refs(refs, "What is angina?", digests, 4)
    assert ranked == refs[:4]


def test_excerpt_around_finds_two_and_three_char_terms():
    page = "课程导论。" * 120 + "哮喘发作时首选支气管舒张药。" + "补充说明。" * 80 + "急性发作期首选硝酸甘油。"
    excerpt = report_input_module._excerpt_around(page, "心绞痛急性期用什么药，哮喘怎么办", 400)
    assert "硝酸甘油" in excerpt or "心绞痛" in excerpt or "哮喘" in excerpt
    excerpt2 = report_input_module._excerpt_around(page, "哮喘的治疗", 400)
    assert "哮喘" in excerpt2


def test_multi_evidence_selects_pages_per_question_and_deduplicates(m1_env):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        scoring = score_course(library, course, m1_env.cfg.scoring)
        keys = {1: [51], 2: [46, 31], 3: [54], 4: [68, 70], 5: [23], 6: [38], 7: [5],
                8: [27, 28, 29], 9: [43, 44, 45], 10: [67]}
        queries = [(index, PHARM_QUESTIONS[index - 1], keys[index]) for index in range(1, 11)]
        evidence, pages_by_q = report_input_module.build_multi_evidence(
            library, course, scoring, queries, page_chars=400)
    page_views = {number: view for number, view in evidence.views.items() if number.startswith("P")}
    assert len(page_views) == len(evidence.page_ids)
    # Q1（哮喘）绝不能拿到为心绞痛/骨质疏松选的页
    assert all(page_views[number]["page_no"] != 78 for number in pages_by_q.get(1, []))
    assert all("心绞痛" not in page_views[number].get("content", "") for number in pages_by_q.get(1, []))
    # Q8/Q9/Q10 必须命中各自的课件正文
    assert any(page_views[number]["page_no"] == 7 for number in pages_by_q[8])
    assert any("水杨酸盐类" in page_views[number].get("content", "") for number in pages_by_q[8])
    assert {page_views[number]["page_no"] for number in pages_by_q[9]} & {77, 78}
    assert {page_views[number]["page_no"] for number in pages_by_q[10]} & {71, 72, 73}
    assert any("心绞痛" in page_views[number].get("content", "") for number in pages_by_q[9])
    assert any("骨质疏松" in page_views[number].get("content", "") for number in pages_by_q[10])


def test_page_selection_performance_100_questions_300_pages():
    import time

    digests = {}
    for page_no in range(1, 301):
        content = "药物作用机制与临床应用的说明文字。" * 30 + f"第{page_no}页的独特内容。"
        digests[PageRef(1, page_no)] = PageDigest(page_no=page_no, title=f"第{page_no}页",
                                                   content_md=content, terms=[])
    index = report_input_module._PageIndex(digests)
    queries = [f"第{index}题：某药的作用机制和临床应用是什么，请说明理由。" for index in range(1, 101)]
    started = time.perf_counter()
    for query in queries:
        report_input_module._select_question_pages(query, [], index)
        report_input_module._excerpt_with_grams("药物作用机制与临床应用的说明文字。" * 40, 
                                                report_input_module._bigrams(report_input_module.normalize_zh(query)), 400)
    assert time.perf_counter() - started < 5


# ---------- 第 3 组：逐题检索与回答主链路 ----------

def _answer_blocks(text: str) -> list[str]:
    return [block for block in re.split(r"(?=^### 第 \d+ 题)", text, flags=re.M) if block.startswith("### 第 ")]


def _block_index(block: str) -> int:
    return int(re.search(r"^### 第 (\d+) 题", block, re.M).group(1))


def _allowed_ids(block: str) -> list[str]:
    line = block.split("本题可引用编号：", 1)[-1].split("\n", 1)[0]
    return re.findall(r"\[([QMPENT]\d+)\]", line)


class ScriptedAnswerProvider(DynamicMultiProvider):
    """检索用 DynamicMultiProvider 的映射，回答内容由 builder 按输入动态生成。"""

    def __init__(self, question_keys: dict[int, list[int]], builder):
        super().__init__(question_keys)
        self.builder = builder

    def _complete(self, parts, *, system, schema, effort, max_tokens):
        if schema is not None and schema.__name__ == "QAAnswerBatch":
            self.answer_calls += 1
            self.calls.append({"parts": list(parts), "system": system, "schema": schema,
                               "effort": effort, "max_tokens": max_tokens})
            return json.dumps({"answers": self.builder(parts[0].text)}, ensure_ascii=False), Usage(10, 5)
        return super()._complete(parts, system=system, schema=schema, effort=effort, max_tokens=max_tokens)


def _evidence_owners(text: str) -> dict[str, set[int]]:
    owners: dict[str, set[int]] = {}
    for eid, keys in re.findall(r"^\[([QMPENT]\d+)\] ((?:K\d+)(?:、K\d+)*)", text, re.M):
        owners[eid] = {int(key[1:]) for key in keys.split("、")}
    return owners


def test_answer_input_lists_each_questions_own_kps_and_citable_ids(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "pharm_hw.txt", course.id,
                                 "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    provider = DynamicMultiProvider({index: keys for index, keys in enumerate([
        [51], [46, 31], [54], [68, 70], [23], [38], [5], [27, 28, 29], [43, 44, 45], [67],
    ], start=1)})
    _run_answer(m1_env, monkeypatch, provider, "回答附件里的 10 道题", attachment, course_id=course.id)
    answer_input = next(call["parts"][0].text for call in provider.calls
                        if call["schema"].__name__ == "QAAnswerBatch")
    blocks = _answer_blocks(answer_input)
    assert blocks and all("本题知识点：" in block and "本题可引用编号：" in block for block in blocks)
    first = next(block for block in blocks if _block_index(block) == 1)
    assert "本题知识点：K51" in first
    assert "K46" not in first.split("本题可引用编号：", 1)[0]


def test_cross_question_citation_is_stripped_and_citation_ok_false(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "pharm_hw.txt", course.id,
                                 "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))

    def builder(text: str):
        owners = _evidence_owners(text)
        answers = []
        for block in _answer_blocks(text):
            index = _block_index(block)
            own_keys = {int(key) for key in re.findall(r"K(\d+)", block.split("本题知识点：", 1)[-1].split("\n", 1)[0])}
            allowed = _allowed_ids(block)
            if index == 1:
                foreign = next((eid for eid, keys in owners.items() if eid.startswith("N") and not keys & own_keys), "")
                answers.append({"index": index, "answer_md": f"依据 [{foreign}]", "choice": "",
                                "basis": "course", "supplement_md": ""})
            else:
                answers.append({"index": index, "answer_md": f"依据 [{allowed[0]}]", "choice": "",
                                "basis": "course", "supplement_md": ""})
        return answers

    provider = ScriptedAnswerProvider({index: keys for index, keys in enumerate([
        [51], [46, 31], [54], [68, 70], [23], [38], [5], [27, 28, 29], [43, 44, 45], [67],
    ], start=1)}, builder)
    result = _run_answer(m1_env, monkeypatch, provider, "回答附件里的 10 道题", attachment, course_id=course.id)
    assert result["questions"][0]["basis"] == "none"
    assert result["questions"][0]["evidence"] == []
    assert result["citation_ok"] is False


def test_model_omitted_question_marks_citation_not_ok(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "pharm_hw.txt", course.id,
                                 "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))

    def builder(text: str):
        answers = []
        for block in _answer_blocks(text):
            index = _block_index(block)
            if index == 1:
                continue
            allowed = _allowed_ids(block)
            answers.append({"index": index, "answer_md": f"依据 [{allowed[0]}]", "choice": "",
                            "basis": "course", "supplement_md": ""})
        return answers

    provider = ScriptedAnswerProvider({index: [51] for index in range(1, 11)}, builder)
    result = _run_answer(m1_env, monkeypatch, provider, "回答附件里的 10 道题", attachment, course_id=course.id)
    assert result["questions"][0]["basis"] == "none"
    assert result["citation_ok"] is False


def test_inference_text_and_supplement_have_no_evidence_ids(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "pharm_hw.txt", course.id,
                                 "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))

    def builder(text: str):
        answers = []
        for block in _answer_blocks(text):
            index = _block_index(block)
            answers.append({"index": index, "answer_md": "推断 [N1] 内容", "choice": "B",
                            "basis": "inference", "supplement_md": "一般认为有效 [N2] [K46]（beta blocker）"})
        return answers

    provider = ScriptedAnswerProvider({index: keys for index, keys in enumerate([
        [51], [46, 31], [54], [68, 70], [23], [38], [5], [27, 28, 29], [43, 44, 45], [67],
    ], start=1)}, builder)
    result = _run_answer(m1_env, monkeypatch, provider, "回答附件里的 10 道题", attachment, course_id=course.id)
    assert all("N1" not in item["answer_md"] and "N2" not in item["supplement_md"]
               for item in result["questions"])
    assert all("K46" not in item["supplement_md"] for item in result["questions"])
    assert all("beta blocker" not in item["supplement_md"] for item in result["questions"])
    assert all(item["evidence"] == [] for item in result["questions"])
    assert result["evidence"] == {}


def test_choice_normalization_multi_and_judge():
    question = Question(1, "判断题：该说法是否正确？", True, "1", "")
    assert _normalize_choice("正确", question) == "对"
    assert _normalize_choice("F", question) == "错"
    assert _normalize_choice("C, A、D", Question(2, "多选题：请选择", True, "2", "")) == "ACD"
    assert _normalize_choice("选A", Question(3, "单选题", True, "3", "")) == "A"


def test_failed_answer_batch_usage_logged_once(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "pharm_hw.txt", course.id,
                                 "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    provider = DynamicMultiProvider({index: [51] for index in range(1, 11)}, fail_batches={1})
    _run_answer(m1_env, monkeypatch, provider, "回答附件里的 10 道题", attachment, course_id=course.id)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        rows = library.conn.execute(
            "SELECT COUNT(*) FROM llm_call WHERE step = 'qa' AND input_tokens = 1000").fetchone()[0]
    assert rows == 1


def test_max_kps_cap_is_per_batch_and_deduplicated(m1_env, monkeypatch):
    questions = "\n".join(f"{i}、{_essay(f'第{i}题')}" for i in range(1, 13))
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "twelve.txt", course.id, "作业\n" + questions)
    provider = DynamicMultiProvider({index: [43, 44, 45, 67] for index in range(1, 13)})
    result = _run_answer(m1_env, monkeypatch, provider, "回答附件里的 12 道题", attachment, course_id=course.id)
    assert result["question_count"] == 12
    assert all(len(item["kps"]) == 4 for item in result["questions"])


def _mixed_form() -> str:
    lines = ["作业", "一. 单选题（95分）", "题量: 100"]
    for index in range(1, 101):
        if index <= 95:
            lines.append(f"{index}. (单选题) 第{index}题的题干内容，请选择最恰当的一项。( )")
            lines += ["A 选项甲", "B 选项乙", "C 选项丙", "D 选项丁"]
        else:
            if index == 96:
                lines.append("二、简答题")
            lines.append(f"{index}、{_essay(f'简答题{index}')}")
    return "\n".join(lines)


def test_answer_batches_grouped_by_question_type(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "mixed.txt", course.id, _mixed_form())
    keys = [5, 23, 27, 28, 29, 31, 38, 43, 44, 45, 46, 51, 54, 67, 68, 70]
    provider = DynamicMultiProvider({index: [keys[(index - 1) % len(keys)]] for index in range(1, 101)})
    result = _run_answer(m1_env, monkeypatch, provider, "回答这些问题", attachment, course_id=course.id)
    assert result["question_count"] == 100
    assert result["coverage"]["grounded"] == 100
    assert provider.answer_calls == 12  # 95 道选择题 10 批 + 5 道简答题 2 批


def test_successful_empty_retrieval_is_not_treated_as_fallback(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "pharm_hw.txt", course.id,
                                 "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    provider = DynamicMultiProvider({index: [] for index in range(1, 11)})
    result = _run_answer(m1_env, monkeypatch, provider, "回答附件里的 10 道题", attachment, course_id=course.id)
    assert result["coverage"]["missing"] == 10
    assert "retrieval_fallback" not in result
    assert not [call for call in provider.calls if call["schema"].__name__ == "QAAnswerBatch"]


def test_multi_ignores_tutor_and_reports_skipped(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "pharm_hw.txt", course.id,
                                 "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    provider = DynamicMultiProvider({index: [51] for index in range(1, 11)})
    monkeypatch.setattr(qa_module, "create_provider", lambda _profile: provider)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(course.id)
        result = answer_question(m1_env.cfg, library, course, "回答附件里的 10 道题", report=lambda _: None,
                                 attachments=[attachment], tutor=True, workers=1)
    assert "tutor" not in result and result["tutor_skipped"] is True
    answer_system = next(call["system"] for call in provider.calls
                         if call["schema"].__name__ == "QAAnswerBatch")
    assert "引导思考" not in answer_system


def test_followup_lecture_hint_notes_enter_allowed_ids(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "pharm_hw.txt", course.id,
                                 "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    full = {index: [key] for index, key in enumerate([51, 46, 54, 68, 23, 38, 5, 27, 43, 67], start=1)}
    first = _run_answer(m1_env, monkeypatch, DynamicMultiProvider(full), "回答附件里的 10 道题", attachment,
                        course_id=course.id)
    turn = QATurn(1, course.id, None, 1, "回答附件里的 10 道题", first, ["fake"], "2026-11-30T00:00:00")
    provider = DynamicMultiProvider({9: [45]})
    result = _run_answer(m1_env, monkeypatch, provider, "第9题，答案在第八讲", history=[turn], course_id=course.id)
    assert result["reask"] is True and result["question_count"] == 1
    answer_input = next(call["parts"][0].text for call in provider.calls
                        if call["schema"].__name__ == "QAAnswerBatch")
    block = _answer_blocks(answer_input)[0]
    allowed = set(_allowed_ids(block))
    owners = _evidence_owners(answer_input)
    assert any(eid in allowed and keys & {43, 44} for eid, keys in owners.items() if eid.startswith("N"))
    retrieval = next(call["parts"][0].text for call in provider.calls
                     if call["schema"].__name__ == "QARetrievalBatch")
    assert "学生提示的第 8 讲知识点" in retrieval


# ---------- 第 4 组：追问与附件路由 ----------

def test_cn_number_and_question_number_parser():
    assert _cn_number("一百二十") == 120
    assert _cn_number("一百零五") == 105
    assert _cn_number("二百") == 200
    assert _cn_number("两百") == 200
    assert _cn_number("两") == 2
    assert _cn_number("十二") == 12
    assert _cn_number("九十九") == 99
    assert _question_numbers_in("第1、5题再讲一下") == [1, 5]
    assert _question_numbers_in("第2、3、7题我不会") == [2, 3, 7]
    assert _question_numbers_in("第1,3,5题") == [1, 3, 5]
    assert _question_numbers_in("第3、5-7、10题") == [3, 5, 6, 7, 10]
    assert _question_numbers_in("第九到第十二题") == [9, 10, 11, 12]
    assert _question_numbers_in("第一百二十题为什么选C") == [120]
    refs = _question_refs_in("二、第3题怎么做")
    assert len(refs) == 1 and refs[0].section == "二" and refs[0].number == 3


def _turn(course_id: int, result: dict, question: str = "作业") -> QATurn:
    return QATurn(1, course_id, None, 1, question, result, ["fake"], "2026-11-30T00:00:00")


def test_new_homework_attachment_takes_priority_over_followup(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        first_attachment = _attachment(m1_env.tmp_path / "hw1.txt", course.id,
                                       "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    first = _run_answer(m1_env, monkeypatch, DynamicMultiProvider({i: [51] for i in range(1, 11)}),
                        "回答附件里的 10 道题", first_attachment, course_id=course.id)
    second_text = "\n".join(f"{i}、{_essay(f'第二次作业第{i}题')}" for i in range(1, 5))
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        second_attachment = _attachment(m1_env.tmp_path / "hw2.txt", course.id, "第二次作业\n" + second_text)
    provider = DynamicMultiProvider({i: [51] for i in range(1, 5)})
    result = _run_answer(m1_env, monkeypatch, provider, "这是第二次作业，请逐题回答，第 1 题最重要",
                         second_attachment, history=[_turn(course.id, first, "回答附件里的 10 道题")],
                         course_id=course.id)
    assert result["question_count"] == 4
    assert result["questions"][0]["question"].startswith("第二次作业第1题")
    assert "哮喘产生最直接的原因" not in result["questions"][0]["question"]


def test_followup_with_image_sends_image_to_answer_batch(m1_env, monkeypatch):
    import base64

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        homework = _attachment(m1_env.tmp_path / "hw1.txt", course.id,
                               "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    first = _run_answer(m1_env, monkeypatch, DynamicMultiProvider({i: [43] for i in range(1, 11)}),
                        "回答附件里的 10 道题", homework, course_id=course.id)
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aF9sAAAAASUVORK5CYII=")
    path = m1_env.tmp_path / "shot.png"
    path.write_bytes(png)
    shot = StoredAttachment(id="b" * 24, course_id=course.id, name="shot.png", size=len(png),
                            mime="image/png", suffix=".png", path=path, created_at="x")
    provider = DynamicMultiProvider({9: [43]}, profile=make_profile(name="fake", vision=True))
    monkeypatch.setattr(qa_module, "_require_attachment_vision", lambda *args, **kwargs: None)
    result = _run_answer(m1_env, monkeypatch, provider, "第9题的答案在这页课件上", shot,
                         history=[_turn(course.id, first, "回答附件里的 10 道题")], course_id=course.id)
    assert result["question_count"] == 1
    answer_parts = next(call["parts"] for call in provider.calls
                        if call["schema"].__name__ == "QAAnswerBatch")
    from lecture_analyzer.llm import ImagePart
    assert any(isinstance(part, ImagePart) for part in answer_parts)


def test_followup_searches_full_history_beyond_three_turns(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        homework = _attachment(m1_env.tmp_path / "hw1.txt", course.id,
                               "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    first = _run_answer(m1_env, monkeypatch, DynamicMultiProvider({i: [67] for i in range(1, 11)}),
                        "回答附件里的 10 道题", homework, course_id=course.id)
    reask9 = {"multi": True, "reask": True, "question_count": 1,
              "questions": [dict(first["questions"][8])]}
    reask8 = {"multi": True, "reask": True, "question_count": 1,
              "questions": [dict(first["questions"][7])]}
    reask7 = {"multi": True, "reask": True, "question_count": 1,
              "questions": [dict(first["questions"][6])]}
    history = [_turn(course.id, first, "回答附件里的 10 道题"), _turn(course.id, reask9, "第9题"),
               _turn(course.id, reask8, "第8题"), _turn(course.id, reask7, "第7题")]
    provider = DynamicMultiProvider({10: [67]})
    result = _run_answer(m1_env, monkeypatch, provider, "那第10题呢", history=history, course_id=course.id)
    assert result["question_count"] == 1 and result["questions"][0]["index"] == 10


def test_followup_multi_section_ambiguity_uses_global_index_and_note(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
    questions = []
    for position, label in enumerate(["一、1", "一、2", "一、3", "二、1", "二、2", "二、3"], start=1):
        questions.append({"index": position, "question": f"第{label}题的题干", "is_choice": False,
                          "label": label, "shared": "", "kps": [], "answer_md": "答", "supplement_md": "",
                          "choice": "", "inferred_choice": "", "inferred_md": "", "basis": "none",
                          "evidence": [], "citation_ok": True})
    previous = {"multi": True, "question_count": 6, "questions": questions, "coverage": {}}
    provider = DynamicMultiProvider({3: [43]})
    result = _run_answer(m1_env, monkeypatch, provider, "第 3 题再看一遍",
                         history=[_turn(course.id, previous)], course_id=course.id)
    assert result["question_count"] == 1
    assert result["questions"][0]["index"] == 3
    assert result["questions"][0]["label"] == "一、3"
    assert "分节重新编号" in result["followup_note"]

def test_multi_homework_reread_with_higher_page_limit(m1_env, monkeypatch):
    """13 页作业在单题上限下会丢最后一页；多题模式重读 40 页后 13 题全部保留。"""
    import pymupdf

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
    path = m1_env.tmp_path / "thirteen.pdf"
    doc = pymupdf.open()
    for index in range(1, 14):
        page = doc.new_page()
        body = ("作业\n" if index == 1 else "") + f"{index}、第{index}题的内容不少于十二个字，请说明理由。" + "补充说明文字。" * 20
        page.insert_textbox(pymupdf.Rect(50, 50, 550, 800), body, fontname="china-s", fontsize=10)
    doc.save(path)
    attachment = StoredAttachment(id="c" * 24, course_id=course.id, name="thirteen.pdf", size=path.stat().st_size,
                                  mime="application/pdf", suffix=".pdf", path=path, created_at="x")
    default = read_attachments([attachment], m1_env.tmp_path / "work-default")
    assert "【第 13 页】" not in default[0].text and default[0].truncated
    expanded = read_attachments([attachment], m1_env.tmp_path / "work-expanded", max_pages=40, max_text_chars=60_000)
    assert "【第 13 页】" in expanded[0].text and not expanded[0].truncated
    provider = DynamicMultiProvider({index: [51] for index in range(1, 14)})
    result = _run_answer(m1_env, monkeypatch, provider, "回答附件里的 13 道题", attachment, course_id=course.id)
    assert result["question_count"] == 13
    assert "truncated" not in result["attachments"][0]


# ---------- 第 6 组：多批并发 ----------

class SlowThreadSafeProvider(DynamicMultiProvider):
    """回答线程里故意延迟，验证并发结果与串行逐字一致；answer_calls 由父类加锁。"""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("check_transaction", False)  # 并发时主线程正在记账，不能按单线程假设断言
        super().__init__(*args, **kwargs)

    def _complete(self, parts, *, system, schema, effort, max_tokens):
        if schema is not None and schema.__name__ == "QAAnswerBatch":
            with self.lock:
                call_number = self.answer_calls + 1
            time.sleep(max(0.01, 0.12 - 0.03 * call_number))  # 倒序延迟，强制后提交的批先完成
        return super()._complete(parts, system=system, schema=schema, effort=effort, max_tokens=max_tokens)


def _answer_fingerprint(result):
    return (
        [(item["index"], item["question"], item["answer_md"], item["basis"], item["choice"], item["evidence"])
         for item in result["questions"]],
        result["answer_md"],
        sorted(result["evidence"]),
        result["coverage"],
    )


def test_concurrent_answers_match_serial_order(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "pharm_hw.txt", course.id,
                                 "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    keys = {index: keys for index, keys in enumerate([
        [51], [46, 31], [54], [68, 70], [23], [38], [5], [27, 28, 29], [43, 44, 45], [67],
    ], start=1)}
    serial = _run_answer(m1_env, monkeypatch, SlowThreadSafeProvider(keys), "回答附件里的 10 道题",
                         attachment, course_id=course.id, workers=1)
    concurrent = _run_answer(m1_env, monkeypatch, SlowThreadSafeProvider(keys), "回答附件里的 10 道题",
                             attachment, course_id=course.id, workers=3)
    assert _answer_fingerprint(serial) == _answer_fingerprint(concurrent)


def test_multi_answers_stay_unscoped_keep_job_id_and_overlap(m1_env, monkeypatch):
    """真实多题入口 + 已有 thread + 默认持久档案 + 假 Broker：不设 qa 作用域，job_id 传播且批次并发。"""
    from lecture_analyzer.llm.harness import broker, discovery
    from lecture_analyzer.llm.harness.discovery import ResolvedCommand

    # 本用例经假 Broker 拦截调用，不实际启动 CLI；屏蔽本机 CLI 发现，避免未安装 claude 的环境（如 CI）失败
    fake_resolved = ResolvedCommand(Path(sys.executable), (sys.executable,))
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": fake_resolved if kind == "claude-code" else None,
    )
    monkeypatch.setattr(
        discovery, "resolve_harness_command",
        lambda kind, explicit="": fake_resolved if kind == "claude-code" else None,
    )

    profile = HarnessChannel(
        name="qa_persistent_broker", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True, session_mode="persistent",
    )
    cfg = m1_env.cfg.model_copy(update={
        "harnesses": {**m1_env.cfg.harnesses, profile.name: profile},
        "steps": {
            **m1_env.cfg.steps,
            "qa": f"harness:{profile.name}",
            "qa_retrieve": f"harness:{profile.name}",
        },
    })
    seen: list[tuple[str, dict | None, int | None]] = []
    lock = threading.Lock()
    overlap = threading.Barrier(2, timeout=5)
    helper = DynamicMultiProvider({index: [51] for index in range(1, 11)}, check_transaction=False)

    class FakeBrokerClient:
        def complete(self, broker_profile, parts, *, system, schema, effort, max_tokens,
                     scope=None, stateless_parts=None):
            schema_name = schema.__name__ if schema is not None else ""
            with lock:
                seen.append((schema_name, scope, broker.current_job_id()))
            if schema_name == "QAAnswerBatch":
                overlap.wait()
            return helper._complete(
                parts, system=system, schema=schema, effort=effort, max_tokens=max_tokens
            )

    monkeypatch.setattr(broker, "client_from_env", lambda **kwargs: FakeBrokerClient())
    broker.clear_broker_env()
    job_token = broker.set_job_id(77)
    thread_token = qa_module._QA_THREAD.set(1)
    try:
        with Library(cfg.data_dir / "lecture.db") as library:
            course = _seed_course(library, m1_env.media)
            attachment = _attachment(m1_env.tmp_path / "pharm_multi.txt", course.id,
                                     "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
            result = answer_question(
                cfg, library, library.course_by_id(course.id), "回答附件里的 10 道题",
                attachments=[attachment], workers=2, report=lambda _: None,
            )
    finally:
        qa_module._QA_THREAD.reset(thread_token)
        broker.JOB_VAR.reset(job_token)

    assert result["coverage"]["failed"] == 0
    answer_seen = [row for row in seen if row[0] == "QAAnswerBatch"]
    assert len(answer_seen) >= 2 and helper.answer_calls == len(answer_seen)
    assert all(not (scope or {}).get("purpose") for _, scope, _ in answer_seen)
    assert all(job_id == 77 for _, _, job_id in answer_seen)
    assert all(scope is None or scope.get("course_id") is None for _, scope, _ in seen)


def test_concurrent_one_batch_failure_keeps_other_batches(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "pharm_hw.txt", course.id,
                                 "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    provider = SlowThreadSafeProvider({index: [51] for index in range(1, 11)}, fail_batches={1})
    result = _run_answer(m1_env, monkeypatch, provider, "回答附件里的 10 道题", attachment,
                         course_id=course.id, workers=3)
    assert result["coverage"]["failed"] == 3
    assert result["coverage"]["grounded"] == 7
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        rows = library.conn.execute(
            "SELECT COUNT(*) FROM llm_call WHERE step = 'qa' AND input_tokens = 1000").fetchone()[0]
    assert rows == 1


def test_concurrent_stop_stops_submitting_new_batches(m1_env, monkeypatch):
    from lecture_analyzer.parallel import ParallelStopped

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "pharm_hw.txt", course.id,
                                 "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    provider = SlowThreadSafeProvider({index: [51] for index in range(1, 11)})
    monkeypatch.setattr(qa_module, "create_provider", lambda _profile: provider)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(course.id)
        with pytest.raises(ParallelStopped):
            answer_question(m1_env.cfg, library, course, "回答附件里的 10 道题", report=lambda _: None,
                            attachments=[attachment], workers=2, stop=lambda: provider.answer_calls >= 1)
    assert provider.answer_calls < 4  # 10 道问答题共 4 批；停止后不再提交第 4 批


# ---------- 第三轮：验收复核收口修复 ----------

def _page_digest(page_no: int, title: str, content: str) -> PageDigest:
    return PageDigest(page_no=page_no, title=title, content_md=content, terms=[])


def test_fallback_page_selection_recalls_topics_in_300_page_course():
    digests = {}
    for page_no in range(1, 16):
        digests[PageRef(1, page_no)] = _page_digest(
            page_no, "心绞痛专题", "心绞痛是冠状动脉供血不足导致心肌急剧暂时缺血缺氧的临床综合征。"
                                   "急性发作期常用硝酸甘油、硝酸异山梨酯等硝酸酯类药物，也可用钙通道阻滞剂。")
    for page_no in range(16, 28):
        digests[PageRef(1, page_no)] = _page_digest(
            page_no, "骨质疏松专题", "骨质疏松是破骨与成骨之间失衡，骨吸收大于骨形成；"
                                     "主要原因是钙磷代谢和激素水平变化。临床基药包括钙剂和维生素D。")
    for page_no in range(28, 38):
        digests[PageRef(1, page_no)] = _page_digest(
            page_no, "哮喘专题", "哮喘产生最直接的原因是支气管平滑肌痉挛和气道炎症；"
                                  "治疗应从解除痉挛、抗炎和避免诱因方面进行，临床常用支气管舒张药和糖皮质激素。")
    for page_no in range(38, 301):
        digests[PageRef(1, page_no)] = _page_digest(
            page_no, "一般药物说明", "临床药物说明：本章介绍药物的一般概念和临床使用方法。")
    index = report_input_module._PageIndex(digests)
    asthma = report_input_module._select_question_pages(PHARM_QUESTIONS[0], [], index)
    angina = report_input_module._select_question_pages(PHARM_QUESTIONS[8], [], index)
    bone = report_input_module._select_question_pages(PHARM_QUESTIONS[9], [], index)
    assert asthma and all(28 <= ref.page_no <= 37 for ref in asthma)
    assert angina and all(1 <= ref.page_no <= 15 for ref in angina)
    assert bone and all(16 <= ref.page_no <= 27 for ref in bone)
    assert report_input_module._select_question_pages("临床药物如何使用，请说明", [], index) == []


def test_followup_with_empty_retrieval_still_answers_from_lecture_notes(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        homework = _attachment(m1_env.tmp_path / "hw1.txt", course.id,
                               "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    full = {index: [key] for index, key in enumerate([51, 46, 54, 68, 23, 38, 5, 27, 43, 67], start=1)}
    first = _run_answer(m1_env, monkeypatch, DynamicMultiProvider(full), "回答附件里的 10 道题", homework,
                        course_id=course.id)
    turn = QATurn(1, course.id, None, 1, "回答附件里的 10 道题", first, ["fake"], "2026-11-30T00:00:00")
    provider = DynamicMultiProvider({2: []})
    result = _run_answer(m1_env, monkeypatch, provider, "第2题，答案在第八讲，再看一遍", history=[turn],
                         course_id=course.id)
    assert result["question_count"] == 1 and result["questions"][0]["index"] == 2
    assert provider.answer_calls >= 1
    assert result["questions"][0]["basis"] == "course"


def test_followup_with_screenshot_and_empty_retrieval_still_calls_answer_model(m1_env, monkeypatch):
    import base64

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        homework = _attachment(m1_env.tmp_path / "hw1.txt", course.id,
                               "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    first = _run_answer(m1_env, monkeypatch, DynamicMultiProvider({i: [43] for i in range(1, 11)}),
                        "回答附件里的 10 道题", homework, course_id=course.id)
    turn = QATurn(1, course.id, None, 1, "回答附件里的 10 道题", first, ["fake"], "2026-11-30T00:00:00")
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aF9sAAAAASUVORK5CYII=")
    path = m1_env.tmp_path / "shot2.png"
    path.write_bytes(png)
    shot = StoredAttachment(id="d" * 24, course_id=course.id, name="shot2.png", size=len(png),
                            mime="image/png", suffix=".png", path=path, created_at="x")
    provider = DynamicMultiProvider({3: []}, profile=make_profile(name="fake", vision=True))
    monkeypatch.setattr(qa_module, "_require_attachment_vision", lambda *args, **kwargs: None)
    result = _run_answer(m1_env, monkeypatch, provider, "第3题的答案在这张截图里", shot,
                         history=[turn], course_id=course.id)
    assert result["question_count"] == 1 and provider.answer_calls >= 1
    from lecture_analyzer.llm import ImagePart
    answer_parts = next(call["parts"] for call in provider.calls
                        if call["schema"].__name__ == "QAAnswerBatch")
    assert any(isinstance(part, ImagePart) for part in answer_parts)


def test_section_title_marks_questions_as_choice():
    text = ("作业\n一、单选题\n"
            "1. 第一题题干内容不少于十二个字。 A. 甲选项 B. 乙选项 C. 丙选项 D. 丁选项\n"
            "2. 第二题题干内容不少于十二个字。 A. 甲选项 B. 乙选项 C. 丙选项 D. 丁选项\n"
            "3. 第三题题干内容不少于十二个字。 A. 甲选项 B. 乙选项 C. 丙选项 D. 丁选项")
    questions = split_homework_questions(text)
    assert len(questions) == 3 and all(q.is_choice for q in questions)


def test_requirements_with_qing_do_not_replace_real_questions():
    text = ("作业要求：\n1. 请独立完成，不得抄袭。\n2. 请保持字迹工整，条理清楚。\n"
            "3. 请在周五前提交答题纸。\n"
            + "\n".join(f"{i}、{_essay(f'真题{i}')}" for i in range(1, 5)))
    questions = split_homework_questions(text)
    assert len(questions) == 4
    assert all(q.text.startswith("真题") for q in questions)


def test_part_headers_with_system_names_keep_both_sections():
    text = ("作业\n第一部分 呼吸系统\n"
            + "\n".join(f"{i}、{_essay(f'呼吸题{i}')}" for i in range(1, 4))
            + "\n第二部分 循环系统\n"
            + "\n".join(f"{i}、{_essay(f'循环题{i}')}" for i in range(1, 4)))
    questions = split_homework_questions(text)
    assert len(questions) == 6
    assert questions[0].label.startswith("第一部分")
    assert questions[-1].label.startswith("第二部分")


def test_question_box_multi_with_screenshot_passes_image_to_answer(m1_env, monkeypatch):
    import base64

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aF9sAAAAASUVORK5CYII=")
    path = m1_env.tmp_path / "box.png"
    path.write_bytes(png)
    shot = StoredAttachment(id="e" * 24, course_id=course.id, name="box.png", size=len(png),
                            mime="image/png", suffix=".png", path=path, created_at="x")
    provider = DynamicMultiProvider({i: [43] for i in range(1, 4)}, profile=make_profile(name="fake", vision=True))
    monkeypatch.setattr(qa_module, "_require_attachment_vision", lambda *args, **kwargs: None)
    question_text = ("作业\n1、第一题的内容不少于十二个字，请说明。" + _PAD +
                     "\n2、第二题的内容不少于十二个字，请说明。" + _PAD +
                     "\n3、第三题的内容不少于十二个字，请说明。" + _PAD)
    result = _run_answer(m1_env, monkeypatch, provider, question_text, shot, course_id=course.id)
    assert result["question_count"] == 3 and provider.answer_calls >= 1
    from lecture_analyzer.llm import ImagePart
    answer_parts = next(call["parts"] for call in provider.calls
                        if call["schema"].__name__ == "QAAnswerBatch")
    assert any(isinstance(part, ImagePart) for part in answer_parts)


def test_shared_material_enters_retrieval_and_lexical_fallback(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
    shared = "患者，男，58岁，既往高血压病史10年，哮喘病史20年。请阅读病例回答 1-3 题。"
    text = ("阅读下面病例，回答 1-3 题\n" + shared + "\n"
            "1. 该患者最可能的诊断是什么？\nA 心绞痛\nB 肺炎\nC 哮喘\nD 胃炎\n"
            "2. 首选什么药物？\nA 硝酸甘油\nB 青霉素\nC 奥美拉唑\nD 布洛芬\n"
            "3. 不宜用哪种药？\nA 普萘洛尔\nB 硝酸甘油\nC 硝苯地平\nD 阿司匹林")
    attachment = _attachment(m1_env.tmp_path / "case.txt", course.id, text)
    provider = DynamicMultiProvider({1: [51], 2: [51], 3: [51]})
    _run_answer(m1_env, monkeypatch, provider, "回答附件里的病例题", attachment, course_id=course.id)
    retrieval = next(call["parts"][0].text for call in provider.calls
                     if call["schema"].__name__ == "QARetrievalBatch")
    assert "既往高血压病史" in retrieval


def test_collect_multi_only_builds_evidence_for_involved_kps(m1_env):
    from lecture_analyzer.pipeline.qa import QAContext
    from lecture_analyzer.pipeline.qa_questions import Question

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        ctx = QAContext(m1_env.cfg, library, course, "第9题", None, [])
        question = Question(1, PHARM_QUESTIONS[8], False, "9", "")
        evidence, _pages, _extra, _kps = qa_module._collect_multi(ctx, [question], {1: [43]})
    assert set(evidence.by_kp) == {43}


def test_followup_note_reports_global_number_and_other_section():
    from lecture_analyzer.pipeline.qa import _followup_note, _question_refs_in

    refs = _question_refs_in("第一部分、第3题怎么做")
    assert len(refs) == 1 and refs[0].section == "第一部分" and refs[0].number == 3
    refs = _question_refs_in("第一部分、3题怎么做")
    assert len(refs) == 1 and refs[0].section == "第一部分" and refs[0].number == 3
    note = _followup_note(3, "二、1", "三")
    assert "第 3 题（二、1）" in note and "三、第 3 题" in note


def test_detect_homework_does_not_swallow_reference_notes(m1_env):
    homework = "作业\n" + "\n".join(f"{i}、{_essay(f'第{i}题')}" for i in range(1, 5))
    notes = ("作业参考要点\n1. 回答抗高血压药物时，要先写分类，再写代表药物及机制。"
             "2. 回答利尿药时，要写出结构特点与不良反应的关系。")
    found, consumed = detect_homework([homework, notes])
    assert len(found) == 4 and consumed == [0]


def test_placeholder_images_single_page_multisection_and_dedupe(m1_env):
    from types import SimpleNamespace
    from lecture_analyzer.qa_attachments import AttachmentContent
    from lecture_analyzer.pipeline.qa import _placeholder_images, _unique_attachment_contents
    from lecture_analyzer.pipeline.qa_questions import IMAGE_PLACEHOLDER, Question

    png = b"png"
    attachment = StoredAttachment(id="f" * 24, course_id=1, name="scan.pdf", size=10,
                                  mime="application/pdf", suffix=".pdf", path=Path("scan.pdf"), created_at="x")
    single = AttachmentContent(attachment, "1、第一题图片\n2、第二题图片", 1, [(1, png)], True, False)
    ctx = SimpleNamespace(attachments=[single])
    questions = [Question(1, IMAGE_PLACEHOLDER, False, "1", ""), Question(2, IMAGE_PLACEHOLDER, False, "2", "")]
    images = _placeholder_images(ctx, [0], questions)
    assert set(images) == {1, 2} and all(item.images == [(1, png)] for item in images.values())
    two_pages = AttachmentContent(
        attachment, "【第 1 页】\n一、1、第一题图片\n【第 2 页】\n二、1、第二题图片", 2,
        [(1, png), (2, b"png2")], True, False)
    ctx2 = SimpleNamespace(attachments=[two_pages])
    questions2 = [Question(1, IMAGE_PLACEHOLDER, False, "一、1", ""),
                  Question(2, IMAGE_PLACEHOLDER, False, "二、1", "")]
    images2 = _placeholder_images(ctx2, [0], questions2)
    assert images2[1].images == [(1, png)] and images2[2].images == [(2, b"png2")]
    assert len(_unique_attachment_contents([images[1], images[1]])) == 1

class RetrievalFailProvider(DynamicMultiProvider):
    def _complete(self, parts, *, system, schema, effort, max_tokens):
        if schema is not None and schema.__name__ == "QARetrievalBatch":
            self.calls.append({"parts": list(parts), "system": system, "schema": schema,
                               "effort": effort, "max_tokens": max_tokens})
            raise LLMError("检索失败")
        return super()._complete(parts, system=system, schema=schema, effort=effort, max_tokens=max_tokens)


def test_retrieval_failure_uses_shared_material_for_lexical_fallback(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
    shared = ("患者，男，58岁，既往高血压病史10年，哮喘的病因与治疗需要重点考虑，"
              "哮喘病史20年。请阅读病例回答 1-3 题。")
    text = ("阅读下面病例，回答 1-3 题\n" + shared + "\n"
            "1. 该患者最可能的诊断是什么？\nA 心绞痛\nB 肺炎\nC 哮喘\nD 胃炎\n"
            "2. 首选什么药物？\nA 硝酸甘油\nB 青霉素\nC 奥美拉唑\nD 布洛芬\n"
            "3. 不宜用哪种药？\nA 普萘洛尔\nB 硝酸甘油\nC 硝苯地平\nD 阿司匹林")
    attachment = _attachment(m1_env.tmp_path / "case-fail.txt", course.id, text)
    provider = RetrievalFailProvider({1: [51], 2: [51], 3: [51]})
    result = _run_answer(m1_env, monkeypatch, provider, "回答附件里的病例题", attachment, course_id=course.id)
    assert result["retrieval_fallback"] is True
    assert all(item["kps"] for item in result["questions"])


def test_truncation_wording_only_mentions_unanswered_questions_in_multi(m1_env):
    from lecture_analyzer.conversations import QAStore
    from .test_web_analysis import _client

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        store = QAStore(library)
        base = {"question": "长附件", "answer_md": "答", "supplement_md": "", "found": True,
                "kps": [], "lectures": [], "scope": None, "evidence": {},
                "attachments": [{"id": "a" * 24, "name": "long.txt", "size": 10, "size_text": "10 B",
                                 "mime": "text/plain", "is_image": False, "pages": 1, "truncated": True}],
                "models": {"retrieve": "fake", "answer": "fake"}, "note": ""}
        store.add(course, None, 1, "单题", dict(base), ["fake"])
        multi = dict(base, multi=True, question_count=1, coverage={"total": 1},
                     questions=[{"index": 1, "question": "题", "label": "1", "shared": "", "is_choice": False,
                                 "kps": [], "answer_md": "答", "supplement_md": "", "choice": "",
                                 "inferred_choice": "", "inferred_md": "", "basis": "none",
                                 "evidence": [], "citation_ok": True}])
        store.add(course, None, 2, "多题", multi, ["fake"])
    client = _client(m1_env)
    single_page = client.get(f"/courses/{course.id}/qa?thread=1").text
    multi_page = client.get(f"/courses/{course.id}/qa?thread=2").text
    assert "只展开了一部分" in single_page and "没展开的题没有答" not in single_page
    assert "没展开的题没有答" in multi_page

def test_concurrent_retrieval_many_batches(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "viro-many.txt", course.id, _virology_form())
    keys = [5, 23, 27, 28, 29, 31, 38, 43, 44, 45, 46, 51, 54, 67, 68, 70]
    provider = SlowThreadSafeProvider({index: [keys[(index - 1) % len(keys)]] for index in range(1, 101)})
    result = _run_answer(m1_env, monkeypatch, provider, "回答这些问题", attachment, course_id=course.id, workers=3)
    assert result["question_count"] == 100 and result["coverage"]["grounded"] == 100
    assert len([call for call in provider.calls if call["schema"].__name__ == "QARetrievalBatch"]) == 5


def test_lecture_hint_notes_not_added_when_question_already_in_hint(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "pharm_hw.txt", course.id,
                                 "制药工程平时作业\n" + "\n".join(PHARM_QUESTIONS))
    full = {index: [key] for index, key in enumerate([51, 46, 54, 68, 23, 38, 5, 27, 43, 67], start=1)}
    first = _run_answer(m1_env, monkeypatch, DynamicMultiProvider(full), "回答附件里的 10 道题", attachment,
                        course_id=course.id)
    turn = QATurn(1, course.id, None, 1, "回答附件里的 10 道题", first, ["fake"], "2026-11-30T00:00:00")
    provider = DynamicMultiProvider({9: [43]})
    _run_answer(m1_env, monkeypatch, provider, "第9题，答案在第八讲", history=[turn], course_id=course.id)
    answer_input = next(call["parts"][0].text for call in provider.calls
                        if call["schema"].__name__ == "QAAnswerBatch")
    block = _answer_blocks(answer_input)[0]
    allowed = set(_allowed_ids(block))
    owners = _evidence_owners(answer_input)
    assert not any(eid in allowed and keys & {44, 45} for eid, keys in owners.items() if eid.startswith("N"))

def test_fallback_ignores_generic_phrases_and_recalls_angina():
    digests = {}
    generic = "临床治疗主要采用综合药物方案，产生原因与机制复杂。直接原因与主要不良反应需要结合临床观察。"
    for page_no in range(1, 16):
        digests[PageRef(1, page_no)] = _page_digest(
            page_no, "心绞痛专题", "心绞痛是冠状动脉供血不足导致心肌急剧暂时缺血缺氧的临床综合征。"
                                   "急性发作期常用硝酸甘油、硝酸异山梨酯等硝酸酯类药物，也可用钙通道阻滞剂。")
    for page_no in range(16, 28):
        digests[PageRef(1, page_no)] = _page_digest(
            page_no, "骨质疏松专题", "骨质疏松是破骨与成骨之间失衡，骨吸收大于骨形成；"
                                     "主要原因是钙磷代谢和激素水平变化。临床基药包括钙剂和维生素D。")
    for page_no in range(28, 38):
        digests[PageRef(1, page_no)] = _page_digest(
            page_no, "哮喘专题", "哮喘产生最直接的原因是支气管平滑肌痉挛和气道炎症；"
                                  "治疗应从解除痉挛、抗炎和避免诱因方面进行，临床常用支气管舒张药和糖皮质激素。")
    for page_no in range(38, 301):
        content = generic if page_no <= 112 else "本章介绍课程的一般概念和章节结构。"
        digests[PageRef(1, page_no)] = _page_digest(page_no, "其他章节", content)
    index = report_input_module._PageIndex(digests)
    angina = report_input_module._select_question_pages(PHARM_QUESTIONS[8], [], index)
    assert angina and all(1 <= ref.page_no <= 15 for ref in angina)
    assert report_input_module._select_question_pages(
        "癫痫持续状态发作的直接原因是什么，临床治疗主要药物有哪些作用机制？", [], index) == []
    assert report_input_module._select_question_pages(
        "胃溃疡的常见原因和临床表现是什么，临床如何治疗？", [], index) == []


def test_placeholder_space_separated_section_maps_page():
    from types import SimpleNamespace
    from lecture_analyzer.qa_attachments import AttachmentContent
    from lecture_analyzer.pipeline.qa import _placeholder_images
    from lecture_analyzer.pipeline.qa_questions import IMAGE_PLACEHOLDER, Question

    attachment = StoredAttachment(id="g" * 24, course_id=1, name="scan.pdf", size=10,
                                  mime="application/pdf", suffix=".pdf", path=Path("scan.pdf"), created_at="x")
    content = AttachmentContent(
        attachment,
        "【第 1 页】\n第一部分 呼吸\n1、第一题\n【第 2 页】\n第二部分 循环\n1、\n2、第二题",
        2, [(1, b"one"), (2, b"two")], True, False)
    ctx = SimpleNamespace(attachments=[content])
    images = _placeholder_images(
        ctx, [0], [Question(1, IMAGE_PLACEHOLDER, False, "第二部分、1", "")])
    assert images[1].images == [(2, b"two")]


def test_placeholder_section_spanning_pages_maps_page():
    from types import SimpleNamespace
    from lecture_analyzer.qa_attachments import AttachmentContent
    from lecture_analyzer.pipeline.qa import _placeholder_images
    from lecture_analyzer.pipeline.qa_questions import IMAGE_PLACEHOLDER, Question

    attachment = StoredAttachment(id="h" * 24, course_id=1, name="scan.pdf", size=10,
                                  mime="application/pdf", suffix=".pdf", path=Path("scan.pdf"), created_at="x")
    content = AttachmentContent(
        attachment,
        "【第 1 页】\n二、选择题\n1、第一题\n2、第二题\n【第 2 页】\n3、第三题",
        2, [(1, b"one"), (2, b"two")], True, False)
    ctx = SimpleNamespace(attachments=[content])
    images = _placeholder_images(
        ctx, [0], [Question(1, IMAGE_PLACEHOLDER, False, "二、3", "")])
    assert images[1].images == [(2, b"two")]


def test_run_ocr_batches_raises_parallel_stopped_on_cancel(m1_env, monkeypatch):
    from types import SimpleNamespace

    from lecture_analyzer.llm.base import LLMResult
    from lecture_analyzer.parallel import ParallelStopped
    from lecture_analyzer.schemas import PageDigestBatch

    class OneBatchProvider:
        def generate_structured(self, parts, schema, *, system=None, effort=None):
            return LLMResult(
                output=PageDigestBatch(pages=[PageDigest(page_no=1, title="t", content_md="第一页", terms=[])]),
                usage=Usage(input_tokens=5, output_tokens=3),
                model="fake",
            )

    monkeypatch.setattr(qa_module, "create_provider", lambda _profile: OneBatchProvider())
    monkeypatch.setattr(qa_module, "OCR_BATCH_PAGES", 1)
    checks = 0

    def should_stop() -> bool:
        nonlocal checks
        checks += 1
        return checks >= 2

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        ctx = SimpleNamespace(cfg=m1_env.cfg, library=library, course=course)
        with pytest.raises(ParallelStopped):
            qa_module._run_ocr_batches(
                ctx, m1_env.cfg.profile_for_step("page_digest"),
                [(0, 1, b"png1"), (0, 2, b"png2")],
                report=lambda _: None, stop=should_stop,
            )


def test_missed_history_items_compacts_long_multi_question_turn():
    questions = [
        {
            "index": i,
            "label": str(i),
            "question": f"第{i}题的长题干文本内容用于测试摘要裁剪长度表现" * 2,
            "basis": "course" if i % 3 == 1 else ("inference" if i % 3 == 2 else "none"),
            "choice": "A" if i % 3 == 1 else "",
            "inferred_choice": "B" if i % 3 == 2 else "",
            "answer_md": ("详细解释说明文本内容" * 40),
            "inferred_md": ("推断解释文本内容" * 30),
        }
        for i in range(1, 13)
    ]
    turn = QATurn(
        10, 1, None, 1, "请回答附件里的 12 道练习题" * 3,
        {"multi": True, "answer_md": "汇总正文" * 800, "questions": questions},
        ["opus"], "2026-12-01T00:00:00",
    )
    items = qa_module._missed_history_items([turn])
    assert len(items) == 1
    assert len(items[0].full) <= qa_module.MULTI_MISSED_CHARS + 50
    assert "逐题结果摘要：" in items[0].full
    assert "1." in items[0].full and "汇总正文" not in items[0].full


def test_workspace_candidates_appends_matching_transcript_and_material_paths(m1_env, monkeypatch):
    from types import SimpleNamespace

    from lecture_analyzer.llm.base import LLMResult
    from lecture_analyzer.llm.harness import broker as broker_mod

    calls: list[dict] = []
    # H-8/D10：工作区只在 Broker 可达且同步成功时挂载；测试里给出一个不退出的 Broker 客户端替身
    monkeypatch.setattr(
        broker_mod, "client_from_env",
        lambda: SimpleNamespace(session_last_seen=lambda *args: None),
    )

    class CapturingProvider:
        def generate_structured(self, parts, schema, *, system=None, effort=None):
            text = "\n".join(getattr(part, "text", "") for part in parts)
            calls.append({"schema": schema.__name__, "text": text})
            if schema.__name__ == "QARetrieval":
                return LLMResult(output=schema(knowledge_points=[], lectures=[]), usage=Usage(), model="opus")
            return LLMResult(output=schema(found=True, answer_md="回答", supplement_md=""), usage=Usage(), model="opus")

    monkeypatch.setattr(qa_module, "create_provider", lambda _profile: CapturingProvider())
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        lec1 = next(x for x in library.lectures(course) if x.seq == 1)
        lec2 = next(x for x in library.lectures(course) if x.seq == 2)
        library.replace_segments(lec1.id, [Segment(0, 1000, "老师口头补充了罕见指标XYZ的具体阈值。")])

    harness_qa = HarnessChannel(
        name="claude_local",
        harness="claude-code",
        model="opus",
        vision=True,
        structured="json_schema",
        supports_effort=True,
        session_mode="persistent",
        workspace_access=True,
    )
    cfg = m1_env.cfg.model_copy(update={
        "harnesses": {**m1_env.cfg.harnesses, "claude_local": harness_qa},
        "steps": {**m1_env.cfg.steps, "qa": "harness:claude_local"},
    })
    tok = qa_module._QA_THREAD.set(1)
    try:
        with Library(cfg.data_dir / "lecture.db") as library:
            course = library.course_by_id(course.id)
            answer_question(cfg, library, course, "什么是罕见指标XYZ和水杨酸盐类？", report=lambda _: None)
            all_scope_ask = next(c["text"] for c in calls if c["schema"] == "QAAnswer")
            assert "工作区可能包含相关内容的资料文件" in all_scope_ask
            assert "`lectures/01_" in all_scope_ask and "/转写.txt`" in all_scope_ask
            assert "`materials/" in all_scope_ask and "/pages.md`" in all_scope_ask

            calls.clear()
            answer_question(cfg, library, course, "什么是罕见指标XYZ和水杨酸盐类？", report=lambda _: None, lecture=lec2)
            lec2_ask = next(c["text"] for c in calls if c["schema"] == "QAAnswer")
            assert "`lectures/01_" not in lec2_ask
            assert "`materials/" not in lec2_ask
    finally:
        qa_module._QA_THREAD.reset(tok)



@pytest.mark.parametrize("case", ["stateless", "no_broker", "sync_failed", "sync_missing"])
def test_qa_workspace_hints_only_when_workspace_really_mounted(m1_env, monkeypatch, case):
    """H-8/D10：无状态、Broker 不可达、同步失败或目录不存在时，系统提示与候选文件提示都不注入。"""
    from types import SimpleNamespace

    from lecture_analyzer.llm.base import LLMResult
    from lecture_analyzer.llm.harness import broker as broker_mod, workspace as ws_mod
    from lecture_analyzer.pipeline.qa import WORKSPACE_HINT

    calls: list[dict] = []

    class CapturingProvider:
        def generate_structured(self, parts, schema, *, system=None, effort=None):
            text = "\n".join(getattr(part, "text", "") for part in parts)
            calls.append({"schema": schema.__name__, "text": text, "system": system or ""})
            if schema.__name__ == "QARetrieval":
                return LLMResult(output=schema(knowledge_points=[], lectures=[]), usage=Usage(), model="opus")
            return LLMResult(output=schema(found=True, answer_md="回答", supplement_md=""), usage=Usage(), model="opus")

    monkeypatch.setattr(qa_module, "create_provider", lambda _profile: CapturingProvider())
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        lec = next(x for x in library.lectures(course) if x.seq == 1)
        library.replace_segments(lec.id, [Segment(0, 1000, "老师口头补充了罕见指标XYZ的具体阈值。")])

    harness_qa = HarnessChannel(
        name="claude_local",
        harness="claude-code",
        model="opus",
        vision=True,
        structured="json_schema",
        supports_effort=True,
        session_mode="stateless" if case == "stateless" else "persistent",
        workspace_access=True,
    )
    cfg = m1_env.cfg.model_copy(update={
        "harnesses": {**m1_env.cfg.harnesses, "claude_local": harness_qa},
        "steps": {**m1_env.cfg.steps, "qa": "harness:claude_local"},
    })
    if case == "no_broker":
        monkeypatch.setattr(broker_mod, "client_from_env", lambda: None)
    else:
        monkeypatch.setattr(
            broker_mod, "client_from_env",
            lambda: SimpleNamespace(session_last_seen=lambda *args: None),
        )
    if case == "sync_failed":
        def fail_sync(*args, **kwargs):
            raise RuntimeError("工作区同步失败")
        monkeypatch.setattr(ws_mod, "sync_course_workspace", fail_sync)
    elif case == "sync_missing":
        monkeypatch.setattr(ws_mod, "sync_course_workspace", lambda *args, **kwargs: m1_env.tmp_path / "missing-ws")

    tok = qa_module._QA_THREAD.set(1)
    try:
        with Library(cfg.data_dir / "lecture.db") as library:
            answer_question(cfg, library, library.course_by_id(course.id), "什么是罕见指标XYZ和水杨酸盐类？",
                            report=lambda _: None)
    finally:
        qa_module._QA_THREAD.reset(tok)
    answer_call = next(c for c in calls if c["schema"] == "QAAnswer")
    assert WORKSPACE_HINT not in answer_call["system"]
    assert "工作区可能包含相关内容的资料文件" not in answer_call["text"]


def test_workspace_mounted_checks_thread_broker_profile_and_directory(tmp_path, monkeypatch):
    """H-8/D10 的完整条件表：thread、Harness 渠道、常驻会话、workspace_access、Broker、同步目录都要满足。"""
    from types import SimpleNamespace

    from lecture_analyzer.llm.harness import broker as broker_mod, workspace as ws_mod
    from lecture_analyzer.pipeline.qa import _workspace_mounted

    root = tmp_path / "workspace"
    root.mkdir()
    sync_calls: list[tuple] = []

    def ok_sync(data_dir, course_id):
        sync_calls.append((data_dir, course_id))
        return root

    monkeypatch.setattr(ws_mod, "sync_course_workspace", ok_sync)
    monkeypatch.setattr(broker_mod, "client_from_env", lambda: SimpleNamespace())
    ctx = SimpleNamespace(thread=1, cfg=SimpleNamespace(data_dir=tmp_path), course=SimpleNamespace(id=3))
    harness = HarnessChannel(name="c", harness="claude-code", model="opus", workspace_access=True)
    assert _workspace_mounted(ctx, harness) == root

    no_thread = SimpleNamespace(thread=None, cfg=ctx.cfg, course=ctx.course)
    assert _workspace_mounted(no_thread, harness) is None
    assert _workspace_mounted(ctx, make_profile(adapter="openai_compat")) is None
    assert _workspace_mounted(ctx, harness.model_copy(update={"session_mode": "stateless"})) is None
    assert _workspace_mounted(ctx, harness.model_copy(update={"workspace_access": False})) is None
    assert len(sync_calls) == 1  # 前面这些不满足条件的情况都不做工作区同步

    monkeypatch.setattr(broker_mod, "client_from_env", lambda: None)
    assert _workspace_mounted(ctx, harness) is None and len(sync_calls) == 1

    monkeypatch.setattr(broker_mod, "client_from_env", lambda: SimpleNamespace())

    def bad_sync(*args, **kwargs):
        raise OSError("磁盘不可写")

    monkeypatch.setattr(ws_mod, "sync_course_workspace", bad_sync)
    assert _workspace_mounted(ctx, harness) is None
    monkeypatch.setattr(ws_mod, "sync_course_workspace", lambda *args, **kwargs: tmp_path / "not-there")
    assert _workspace_mounted(ctx, harness) is None


def test_qa_workspace_hints_stripped_after_broker_falls_back_to_direct(m1_env, monkeypatch, tmp_path):
    """H-8 竞态：QA 预检时 Broker 可达并注入工作区提示，随后 Broker 不可达回退直连，最终提示不得残留。"""
    from lecture_analyzer.llm.base import LLMResult
    from lecture_analyzer.llm.harness import broker as broker_mod, workspace as ws_mod
    from lecture_analyzer.llm.harness.broker import BrokerUnavailable
    from lecture_analyzer.llm.harness_adapter import HarnessProvider
    from lecture_analyzer.pipeline.qa import WORKSPACE_CANDIDATES_NOTE, WORKSPACE_HINT

    from .test_harness_adapter import _CLAUDE_STUB, _write_py_stub

    _, resolved = _write_py_stub(tmp_path, "fake_claude_fallback.py", _CLAUDE_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "claude-code" else None,
    )
    # 预检同步成功：工作区里放一份命中的转写，确保 QA 真的会注入候选文件提示
    ws_root = tmp_path / "workspace"
    transcript = ws_root / "lectures" / "01_测试" / "转写.txt"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("阿司匹林小剂量抑制血小板聚集。", encoding="utf-8")
    sync_calls: list[int] = []
    monkeypatch.setattr(ws_mod, "sync_course_workspace", lambda data_dir, cid: sync_calls.append(cid) or ws_root)

    answer_json = json.dumps({"found": True, "answer_md": "回答", "supplement_md": ""}, ensure_ascii=False)
    dump = tmp_path / "dump.json"
    harness_qa = HarnessChannel(
        name="claude_local",
        harness="claude-code",
        model="opus",
        vision=True,
        structured="prompt",
        supports_effort=True,
        session_mode="persistent",
        workspace_access=True,
        env={"STUB_MODE": "text", "STUB_TEXT": answer_json, "STUB_DUMP": str(dump)},
    )
    cfg = m1_env.cfg.model_copy(update={
        "harnesses": {**m1_env.cfg.harnesses, "claude_local": harness_qa},
        "steps": {**m1_env.cfg.steps, "qa": "harness:claude_local"},
    })

    class DeadBroker:
        def __init__(self) -> None:
            self.complete_calls = 0

        def session_last_seen(self, *args):
            return None

        def complete(self, *args, **kwargs):
            self.complete_calls += 1
            raise BrokerUnavailable("Broker 在预检之后退出")

    dead = DeadBroker()
    monkeypatch.setattr(broker_mod, "client_from_env", lambda *args, **kwargs: dead)

    class RetrievalProvider:
        def generate_structured(self, parts, schema, *, system=None, effort=None):
            return LLMResult(output=schema(knowledge_points=[], lectures=[]), usage=Usage(), model="fake")

    harness_calls: list[dict] = []
    real_harness = HarnessProvider(harness_qa)

    class RecordingHarnessProvider:
        def generate_structured(self, parts, schema, *, system=None, effort=None):
            harness_calls.append({
                "schema": schema.__name__,
                "system": system or "",
                "text": "\n".join(getattr(part, "text", "") for part in parts),
            })
            return real_harness.generate_structured(parts, schema, system=system, effort=effort)

    retrieval_provider = RetrievalProvider()

    def provider_for(profile):
        if isinstance(profile, HarnessChannel) and profile.name == "claude_local":
            return RecordingHarnessProvider()
        return retrieval_provider

    monkeypatch.setattr(qa_module, "create_provider", provider_for)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        lec = next(x for x in library.lectures(course) if x.seq == 1)
        library.replace_segments(lec.id, [Segment(0, 1000, "阿司匹林小剂量抑制血小板聚集。")])

    tok = qa_module._QA_THREAD.set(1)
    try:
        with Library(cfg.data_dir / "lecture.db") as library:
            answer_question(cfg, library, library.course_by_id(course.id), "阿司匹林小剂量怎么用？",
                            report=lambda _: None)
    finally:
        qa_module._QA_THREAD.reset(tok)

    # 预检阶段确实注入了（否则本测试没有验证到剥离）
    assert sync_calls
    qa_call = next(call for call in harness_calls if call["schema"] == "QAAnswer")
    assert WORKSPACE_HINT in qa_call["system"]
    assert WORKSPACE_CANDIDATES_NOTE in qa_call["text"]
    # 最终回退直连：驱动实际收到的系统提示和问题里都没有工作区提示
    assert dead.complete_calls == 1
    captured = json.loads(dump.read_text(encoding="utf-8"))
    assert "本会话可在课程工作区中按需查阅资料" not in captured["system_text"]
    assert "课程的助教" in captured["system_text"]  # 系统提示本体保留
    stdin_text = "\n".join(
        block.get("text", "")
        for block in captured["stdin"]["message"]["content"]
        if block.get("type") == "text"
    )
    assert WORKSPACE_CANDIDATES_NOTE not in stdin_text
    assert "阿司匹林小剂量" in stdin_text


def test_fallback_visibility_in_qa_extract_and_clean_exports(m1_env, monkeypatch):
    import io
    import zipfile

    from lecture_analyzer.conversations import QAStore
    from lecture_analyzer.llm import FallbackProvider, QuotaExhaustedError, RefusalError
    from lecture_analyzer.llm.base import LLMResult
    from lecture_analyzer.pipeline import run as run_mod
    from lecture_analyzer.pipeline.qa_export import render_qa_docx, render_qa_markdown
    from .test_pipeline_run import _run
    from .test_web_analysis import _client

    class _QuotaOrRefusalProvider(FakeProvider):
        def __init__(self, exc_factory, profile):
            super().__init__([], profile)
            self._exc_factory = exc_factory

        def generate_structured(self, parts, schema, *, system=None, effort=None, max_tokens=None, retry_invalid=True):
            raise self._exc_factory(schema)

        def _complete(self, parts, *, system, schema, effort, max_tokens):
            raise self._exc_factory(schema)

    base_qa = m1_env.cfg.profile_for_step("qa")
    primary = base_qa.model_copy(update={"options": {**base_qa.options, "fallback_on_quota": True}})
    fallback = make_profile(name="claude_api", model="claude-sonnet-fallback")

    # 1) 单题拒答回落：result["fallback"] reason=refusal，HTML 展示回落提示但不显示额度字样
    answer_payload = json.dumps({"found": True, "answer_md": "小剂量 75mg [N1]", "supplement_md": ""}, ensure_ascii=False)
    refusal_primary = _QuotaOrRefusalProvider(lambda _s: RefusalError("refused"), primary)
    fb_routes = {
        "QARetrieval": [json.dumps({"knowledge_points": ["K1"], "lectures": []})],
        "QAAnswer": [answer_payload],
    }
    monkeypatch.setattr(
        qa_module,
        "create_provider",
        lambda profile: (
            FallbackProvider(refusal_primary, RoutingProvider(fb_routes, fallback))
            if profile.name == primary.name
            else RoutingProvider(fb_routes, fallback)
        ),
    )
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
    res_refusal = _run_answer(m1_env, monkeypatch, FallbackProvider(refusal_primary, RoutingProvider(fb_routes, fallback)),
                              "阿司匹林小剂量？", course_id=course.id)
    assert res_refusal["fallback"] == {
        "from": primary.name, "to": fallback.name, "model": fallback.model, "reason": "refusal"
    }

    # 2) 单题额度用尽（带 reset_at）回落 + extract 步骤摘要回落说明
    quota_primary = _QuotaOrRefusalProvider(
        lambda _s: QuotaExhaustedError("quota exhausted", reset_at="2026-12-03 04:00"), primary
    )
    res_quota = _run_answer(m1_env, monkeypatch, FallbackProvider(quota_primary, RoutingProvider(fb_routes, fallback)),
                            "再问一次阿司匹林？", course_id=course.id)
    assert res_quota["fallback"] == {
        "from": primary.name, "to": fallback.name, "model": fallback.model,
        "reason": "quota", "reset_at": "2026-12-03 04:00",
    }

    # 3) 多题逐题作答额度回落
    multi_att = _attachment(m1_env.tmp_path / "fb_hw.txt", course.id, "\n".join(PHARM_QUESTIONS[:3]))
    multi_fb = FallbackProvider(
        quota_primary,
        DynamicMultiProvider({1: [51], 2: [46], 3: [54]}, profile=fallback),
    )
    multi_res = _run_answer(
        m1_env, monkeypatch, multi_fb,
        "请回答附件里的题目", attachment=multi_att, course_id=course.id,
    )
    assert multi_res["fallback"] == {
        "from": primary.name, "to": fallback.name, "model": fallback.model,
        "reason": "quota", "reset_at": "2026-12-03 04:00",
    }

    # 4) 未触发回落 + 兼容无 fallback 字段的旧对话
    ok_res = _run_answer(m1_env, monkeypatch, RoutingProvider(fb_routes, fallback),
                         "无回落问答", course_id=course.id)
    assert "fallback" not in ok_res
    legacy_res = {k: v for k, v in ok_res.items() if k != "fallback"}

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        c = library.course_by_id(course.id)
        store = QAStore(library)
        store.add(c, None, 10, "拒答问题", res_refusal, [fallback.model])
        store.add(c, None, 11, "额度问题", res_quota, [fallback.model])
        store.add(c, None, 12, "多题额度问题", multi_res, [fallback.model])
        store.add(c, None, 13, "旧版本地记录", legacy_res, [fallback.model])

    client = _client(m1_env)
    html_refusal = client.get(f"/courses/{course.id}/qa?thread=10").text
    assert f"这一次换成备用的 {fallback.name} 来答。" in html_refusal
    assert "原来那个额度用完了" not in html_refusal

    html_quota = client.get(f"/courses/{course.id}/qa?thread=11").text
    assert f"这一次换成备用的 {fallback.name} 来答（原来那个额度用完了，预计 2026-12-03 04:00 恢复）。" in html_quota

    html_multi = client.get(f"/courses/{course.id}/qa?thread=12").text
    assert f"这一次换成备用的 {fallback.name} 来答（原来那个额度用完了，预计 2026-12-03 04:00 恢复）。" in html_multi

    html_legacy = client.get(f"/courses/{course.id}/qa?thread=13").text
    assert "qa-fallback-note" not in html_legacy

    # 5) 导出 Word 与 Markdown（纯净版与带出处版）均不含回落提示
    for sample in (res_refusal, res_quota, multi_res):
        for clean in (False, True):
            md = render_qa_markdown(course.name, sample, clean=clean)
            assert "备用模型" not in md and "额度已用尽" not in md
            docx_bytes = render_qa_docx(course.name, sample, clean=clean)
            with zipfile.ZipFile(io.BytesIO(docx_bytes), "r") as zf:
                xml_text = zf.read("word/document.xml").decode("utf-8")
            assert "备用模型" not in xml_text and "额度已用尽" not in xml_text

    # 6) extract 步回落时，任务摘要包含备用模型与预计恢复时间
    _run(m1_env)
    notes_obj = LectureNotes(
        title="量效关系", outline=["剂量分段"], knowledge_points=[],
        examples=[], homework=[], signals=[],
    )

    class _ExtractFallbackProvider(FakeProvider):
        def generate_structured(self, parts, schema, *, system=None, effort=None, max_tokens=None, retry_invalid=True):
            if schema.__name__ == "LectureNotes":
                return LLMResult(
                    output=notes_obj,
                    usage=Usage(input_tokens=10, output_tokens=5),
                    model=fallback.model,
                    used_profile=fallback,
                    fallback_used=True,
                    fallback_reason="quota",
                    fallback_reset_at="2026-12-03 04:00",
                )
            return super().generate_structured(
                parts, schema, system=system, effort=effort, max_tokens=max_tokens, retry_invalid=retry_invalid
            )

    monkeypatch.setattr(run_mod, "create_provider", lambda profile: _ExtractFallbackProvider([], profile))
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        lec = library.lecture_by_id(m1_env.lecture_id)
        runner = run_mod.LectureRunner(m1_env.cfg, library, lec, run_mod.RunOptions(), report=lambda _: None)
        state, detail = runner._step_extract()
    assert state == "done"
    assert f"备用模型 {fallback.name} 接手" in detail
    assert "原来的模型额度预计 2026-12-03 04:00 恢复" in detail


def _qa_harness_capture(m1_env, monkeypatch):
    """持久 Harness 的 QA 测试夹具：记录传给模型的文本，返回 cfg / 档案 / 课程 / 历史 / 运行函数。"""
    from lecture_analyzer.llm.base import LLMResult

    calls: list[dict] = []

    class CapturingProvider:
        def generate_structured(self, parts, schema, *, system=None, effort=None, max_tokens=None,
                                retry_invalid=True, **kwargs):
            text = "\n".join(getattr(part, "text", "") for part in parts)
            calls.append({"schema": schema.__name__, "text": text, "system": system or ""})
            if schema.__name__ == "QARetrieval":
                return LLMResult(output=schema(knowledge_points=[], lectures=[]), usage=Usage(), model="fake")
            return LLMResult(output=schema(found=True, answer_md="回答", supplement_md=""), usage=Usage(), model="fake")

    monkeypatch.setattr(qa_module, "create_provider", lambda _profile: CapturingProvider())
    harness = HarnessChannel(
        name="qa_claude", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True, session_mode="persistent", workspace_access=False,
    )
    cfg = m1_env.cfg.model_copy(update={
        "harnesses": {**m1_env.cfg.harnesses, harness.name: harness},
        "steps": {**m1_env.cfg.steps, "qa": f"harness:{harness.name}"},
    })
    with Library(cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
    history = [QATurn(1, 1, None, 1, "上一轮的问题", {"answer_md": "上一轮的回答"}, ["opus"],
                      "2026-12-01T00:00:00")]

    def run() -> None:
        tok = qa_module._QA_THREAD.set(1)
        try:
            with Library(cfg.data_dir / "lecture.db") as library:
                answer_question(cfg, library, library.course_by_id(course.id), "追问",
                                report=lambda _: None, history=history)
        finally:
            qa_module._QA_THREAD.reset(tok)

    return cfg, harness, course.id, history, calls, run


@pytest.mark.parametrize("mismatch", ["profile_name", "harness_kind", "model", "fingerprint", "prefix_hash"])
def test_qa_history_requires_same_persistent_session_identity(m1_env, monkeypatch, mismatch):
    """评审修复 1：前缀哈希相同但档案名/harness/型号/运行时指纹不同，都不按旧会话的 last_seen 省略历史。"""
    from lecture_analyzer.llm.harness import broker as broker_mod
    from lecture_analyzer.llm.harness.broker import start_temp_broker
    from lecture_analyzer.llm.harness.guards import session_prefix_hash
    from lecture_analyzer.schemas import QAAnswer

    cfg, harness, course_id, _history, calls, run = _qa_harness_capture(m1_env, monkeypatch)
    broker_mod.clear_broker_env()
    run()  # 没有 Broker：走完整历史分支，同时拿到本轮 system 以计算前缀哈希
    system = next(call["system"] for call in calls if call["schema"] == "QAAnswer")
    calls.clear()
    identity = {
        "profile_name": harness.name, "harness_kind": harness.harness_kind, "model": harness.model,
        "fingerprint": harness.runtime_fingerprint(),
        "prefix_hash": session_prefix_hash(system, QAAnswer, False),
    }
    replacements = {
        "profile_name": "old_profile", "harness_kind": "antigravity",
        "model": "old-model", "fingerprint": "0" * 64, "prefix_hash": "old-prefix",
    }
    record = {"course_id": course_id, "purpose": "qa:1", "last_seen_turn_id": 5, **identity}
    record[mismatch] = replacements[mismatch]
    with start_temp_broker(cfg.data_dir) as server:
        server._store.put(course_id, "qa:1", record)
        run()
    answer_call = next(call for call in calls if call["schema"] == "QAAnswer")
    assert "之前的对话" in answer_call["text"]
    assert "上一轮的问题" in answer_call["text"]
    assert "本会话未覆盖的对话记录" not in answer_call["text"]


def test_qa_history_omitted_only_when_session_identity_fully_matches(m1_env, monkeypatch):
    """评审修复 1 对照：档案名、harness、型号、运行时指纹、前缀哈希全部一致时才按 last_seen 省略已见历史。"""
    from lecture_analyzer.llm.harness import broker as broker_mod
    from lecture_analyzer.llm.harness.broker import start_temp_broker
    from lecture_analyzer.llm.harness.guards import session_prefix_hash
    from lecture_analyzer.schemas import QAAnswer

    cfg, harness, course_id, _history, calls, run = _qa_harness_capture(m1_env, monkeypatch)
    broker_mod.clear_broker_env()
    run()
    system = next(call["system"] for call in calls if call["schema"] == "QAAnswer")
    calls.clear()
    identity = {
        "profile_name": harness.name, "harness_kind": harness.harness_kind, "model": harness.model,
        "fingerprint": harness.runtime_fingerprint(),
        "prefix_hash": session_prefix_hash(system, QAAnswer, False),
    }
    with start_temp_broker(cfg.data_dir) as server:
        server._store.put(course_id, "qa:1", {
            "course_id": course_id, "purpose": "qa:1", "last_seen_turn_id": 5, **identity,
        })
        run()
    answer_call = next(call for call in calls if call["schema"] == "QAAnswer")
    assert "之前的对话" not in answer_call["text"]
    assert "上一轮的问题" not in answer_call["text"]  # 原生会话已见过这一轮
    assert "本会话未覆盖的对话记录" not in answer_call["text"]


def test_qa_persistent_broker_fallback_e2e_keeps_full_history(m1_env, monkeypatch, tmp_path):
    """端到端确认：真实 Broker 持久会话先写入映射，换档案/回落时仍保留完整对话历史。"""
    from lecture_analyzer.llm import FallbackProvider
    from lecture_analyzer.llm.base import LLMResult
    from lecture_analyzer.llm.harness import broker as broker_mod
    from lecture_analyzer.llm.harness import discovery as discovery_mod
    from lecture_analyzer.llm.harness.broker import start_temp_broker
    from lecture_analyzer.llm.harness_adapter import HarnessProvider
    from lecture_analyzer.schemas import QAAnswer

    from .test_harness_adapter import _write_py_stub

    stub = """
import json, os, pathlib, sys

state_dir = pathlib.Path(os.environ["STUB_STATE_DIR"])
stdin_log = pathlib.Path(os.environ["STUB_STDIN_LOG"])
refuse_file = pathlib.Path(os.environ["STUB_REFUSE_FILE"])

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    with stdin_log.open("a", encoding="utf-8") as fh:
        fh.write(line + "\\n")
    if refuse_file.is_file():
        emit({"type": "result", "subtype": "success", "is_error": False,
              "stop_reason": "refusal", "usage": {"input_tokens": 5, "output_tokens": 0}})
        continue
    emit({"type": "result", "subtype": "success", "is_error": False, "stop_reason": "tool_use",
          "structured_output": {"found": True, "answer_md": "第一轮回答", "supplement_md": ""},
          "usage": {"input_tokens": 5, "output_tokens": 3}})
"""
    _, resolved = _write_py_stub(tmp_path, "qa_persistent_stub.py", stub)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "claude-code" else None,
    )
    # QA 的会话身份判断也调用 discovery 的解析函数；两边必须解析到同一个假 CLI
    monkeypatch.setattr(
        discovery_mod, "resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "claude-code" else None,
    )
    state_dir = tmp_path / "qa_states"
    stdin_log = tmp_path / "qa_stdin.log"
    refuse_file = tmp_path / "qa_refuse"
    harness = HarnessChannel(
        name="qa_claude", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True, session_mode="persistent",
        workspace_access=False,
        env={"STUB_STATE_DIR": str(state_dir), "STUB_STDIN_LOG": str(stdin_log),
             "STUB_REFUSE_FILE": str(refuse_file)},
    )
    cfg = m1_env.cfg.model_copy(update={
        "harnesses": {**m1_env.cfg.harnesses, harness.name: harness},
        "steps": {**m1_env.cfg.steps, "qa": f"harness:{harness.name}"},
    })
    backup = make_profile(name="backup_api", adapter="anthropic", model="backup-model")

    class RecordingBackup:
        profile = backup

        def __init__(self) -> None:
            self.calls: list[str] = []

        def generate_structured(self, parts, schema, *, system=None, effort=None, max_tokens=None,
                                retry_invalid=True, stateless_parts=None):
            self.calls.append("\n".join(getattr(part, "text", "") for part in parts))
            return LLMResult(output=QAAnswer(found=True, answer_md="备用回答", supplement_md=""),
                             usage=Usage(), model=backup.model, used_profile=backup)

    class RetrievalProvider:
        def generate_structured(self, parts, schema, *, system=None, effort=None, **kwargs):
            return LLMResult(output=schema(knowledge_points=[], lectures=[]), usage=Usage(), model="fake")

    recording = RecordingBackup()
    fallback_provider = FallbackProvider(HarnessProvider(harness), lambda: recording)
    retrieval = RetrievalProvider()

    def provider_for(profile):
        if isinstance(profile, HarnessChannel) and profile.name == harness.name:
            return fallback_provider
        return retrieval

    monkeypatch.setattr(qa_module, "create_provider", provider_for)
    broker_mod.clear_broker_env()
    tok = qa_module._QA_THREAD.set(1)
    try:
        with start_temp_broker(cfg.data_dir) as server:
            with Library(cfg.data_dir / "lecture.db") as library:
                course = _seed_course(library, m1_env.media)
            with Library(cfg.data_dir / "lecture.db") as library:
                answer_question(cfg, library, library.course_by_id(course.id), "第一轮问题",
                                report=lambda _: None)
            ack = broker_mod.pop_last_ack()
            assert ack and ack.get("request_id")
            client = broker_mod.client_from_env()
            assert client is not None
            assert client.ack_session(course.id, "qa:1", ack["request_id"], 1)
            refuse_file.write_text("1", encoding="utf-8")
            history = [QATurn(1, 1, None, 1, "上一轮的问题", {"answer_md": "上一轮的回答"}, ["opus"],
                              "2026-12-01T00:00:00")]
            with Library(cfg.data_dir / "lecture.db") as library:
                second = answer_question(cfg, library, library.course_by_id(course.id), "追问",
                                         history=history, report=lambda _: None)
            assert server._store.get(course.id, "qa:1") is not None
    finally:
        qa_module._QA_THREAD.reset(tok)

    # 主档案的持久会话已经见过上一轮：第二轮的持久路径输入不带「之前的对话」
    user_lines = [json.loads(line) for line in stdin_log.read_text(encoding="utf-8").splitlines()
                  if json.loads(line).get("type") == "user"]
    assert len(user_lines) >= 2
    primary_text = "\n".join(block.get("text", "") for block in user_lines[-1]["message"]["content"]
                             if block.get("type") == "text")
    assert "之前的对话" not in primary_text and "上一轮的问题" not in primary_text
    # 回落备用 API 档案收到无状态完整历史版输入
    assert recording.calls and "之前的对话" in recording.calls[0]
    assert "上一轮的问题" in recording.calls[0]
    assert second.get("fallback", {}).get("to") == backup.name


def test_qa_switch_profile_e2e_keeps_full_history(m1_env, monkeypatch, tmp_path):
    """第一轮持久会话用档案 A，第二轮主动把 qa 步骤改为档案 B：B 的首轮输入带完整历史。"""
    from lecture_analyzer.llm.base import LLMResult
    from lecture_analyzer.llm.harness import broker as broker_mod
    from lecture_analyzer.llm.harness import discovery as discovery_mod
    from lecture_analyzer.llm.harness.broker import start_temp_broker
    from lecture_analyzer.llm.harness_adapter import HarnessProvider
    from lecture_analyzer.schemas import QAAnswer

    from .test_harness_adapter import _write_py_stub

    stub = """
import json, os, pathlib, sys

stdin_log = pathlib.Path(os.environ["STUB_STDIN_LOG"])

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    if not line.strip():
        continue
    with stdin_log.open("a", encoding="utf-8") as fh:
        fh.write(line)
    emit({"type": "result", "subtype": "success", "is_error": False, "stop_reason": "tool_use",          "structured_output": {"found": True, "answer_md": "档案回答", "supplement_md": ""},
          "usage": {"input_tokens": 5, "output_tokens": 3}})
"""
    _, resolved = _write_py_stub(tmp_path, "qa_switch_profile_stub.py", stub)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "claude-code" else None,
    )
    monkeypatch.setattr(
        discovery_mod, "resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "claude-code" else None,
    )
    log_a = tmp_path / "qa_a_stdin.log"
    log_b = tmp_path / "qa_b_stdin.log"
    profile_a = HarnessChannel(
        name="qa_claude_a", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True, session_mode="persistent",
        workspace_access=False,
        env={"STUB_STATE_DIR": str(tmp_path / "qa_a_states"), "STUB_STDIN_LOG": str(log_a)},
    )
    profile_b = HarnessChannel(
        name="qa_claude_b", harness="claude-code", model="sonnet", vision=True,
        structured="json_schema", supports_effort=True, session_mode="persistent",
        workspace_access=False,
        env={"STUB_STATE_DIR": str(tmp_path / "qa_b_states"), "STUB_STDIN_LOG": str(log_b)},
    )
    base = m1_env.cfg.model_copy(update={
        "harnesses": {**m1_env.cfg.harnesses, profile_a.name: profile_a, profile_b.name: profile_b},
    })
    cfg_a = base.model_copy(update={"steps": {**base.steps, "qa": f"harness:{profile_a.name}"}})
    cfg_b = base.model_copy(update={"steps": {**base.steps, "qa": f"harness:{profile_b.name}"}})

    class RetrievalProvider:
        def generate_structured(self, parts, schema, *, system=None, effort=None, **kwargs):
            return LLMResult(output=schema(knowledge_points=[], lectures=[]), usage=Usage(), model="fake")

    retrieval = RetrievalProvider()
    monkeypatch.setattr(
        qa_module, "create_provider",
        lambda profile: HarnessProvider(profile) if isinstance(profile, HarnessChannel) else retrieval,
    )
    broker_mod.clear_broker_env()
    tok = qa_module._QA_THREAD.set(1)
    try:
        with start_temp_broker(cfg_a.data_dir) as server:
            with Library(cfg_a.data_dir / "lecture.db") as library:
                course = _seed_course(library, m1_env.media)
            with Library(cfg_a.data_dir / "lecture.db") as library:
                first = answer_question(cfg_a, library, library.course_by_id(course.id), "第一轮问题",
                                        report=lambda _: None)
            assert first["found"] and first["answer_md"]
            ack = broker_mod.pop_last_ack()
            assert ack and ack.get("request_id")
            client = broker_mod.client_from_env()
            assert client is not None
            assert client.ack_session(course.id, "qa:1", ack["request_id"], 1)
            # 直接用第一轮实际产生的问答作为第二轮历史，不另造历史内容。
            history = [QATurn(
                1, 1, None, 1, "第一轮问题", first, [profile_a.model],
                "2026-12-01T00:00:00",
            )]
            with Library(cfg_b.data_dir / "lecture.db") as library:
                second = answer_question(cfg_b, library, library.course_by_id(course.id), "追问",
                                         history=history, report=lambda _: None)
            assert second["found"]
            assert server._store.get(course.id, "qa:1") is not None
    finally:
        qa_module._QA_THREAD.reset(tok)

    assert json.loads(log_a.read_text(encoding="utf-8").splitlines()[0])["type"] == "user"
    b_lines = [json.loads(line) for line in log_b.read_text(encoding="utf-8").splitlines()
               if line.strip()]
    user_lines = [line for line in b_lines if line.get("type") == "user"]
    assert user_lines
    b_text = "\n".join(block.get("text", "") for block in user_lines[0]["message"]["content"]
                       if block.get("type") == "text")
    assert "之前的对话" in b_text
    assert "第一轮问题" in b_text
    assert first["answer_md"] in b_text


def test_qa_persistent_harness_fallback_api_receives_full_history(m1_env, monkeypatch):
    """评审修复 1：持久 Harness 拒答回落到 API 时，备用模型拿到带「之前的对话」的完整历史版输入。"""
    from lecture_analyzer.llm import FallbackProvider, RefusalError
    from lecture_analyzer.llm.base import LLMResult
    from lecture_analyzer.llm.harness import broker as broker_mod
    from lecture_analyzer.llm.harness.broker import start_temp_broker
    from lecture_analyzer.llm.harness.guards import session_prefix_hash
    from lecture_analyzer.schemas import QAAnswer

    cfg, harness, course_id, _history, calls, run = _qa_harness_capture(m1_env, monkeypatch)
    broker_mod.clear_broker_env()
    run()
    system = next(call["system"] for call in calls if call["schema"] == "QAAnswer")
    calls.clear()
    identity = {
        "profile_name": harness.name, "harness_kind": harness.harness_kind, "model": harness.model,
        "fingerprint": harness.runtime_fingerprint(),
        "prefix_hash": session_prefix_hash(system, QAAnswer, False),
    }
    backup = make_profile(name="backup_api", adapter="anthropic", model="backup-model")
    primary_calls: list[str] = []
    fallback_calls: list[str] = []

    class RefusingPrimary:
        profile = harness

        def generate_structured(self, parts, schema, *, system=None, effort=None, max_tokens=None,
                                retry_invalid=True, stateless_parts=None):
            primary_calls.append("\n".join(getattr(part, "text", "") for part in parts))
            raise RefusalError("主档案拒答")

    class RecordingBackup:
        profile = backup

        def generate_structured(self, parts, schema, *, system=None, effort=None, max_tokens=None,
                                retry_invalid=True, stateless_parts=None):
            text = "\n".join(getattr(part, "text", "") for part in parts)
            fallback_calls.append(text)
            return LLMResult(output=QAAnswer(found=True, answer_md="回答", supplement_md=""),
                             usage=Usage(), model=backup.model, used_profile=backup)

    class RetrievalProvider:
        def generate_structured(self, parts, schema, *, system=None, effort=None, **kwargs):
            return LLMResult(output=schema(knowledge_points=[], lectures=[]), usage=Usage(), model="fake")

    fallback_provider = FallbackProvider(RefusingPrimary(), lambda: RecordingBackup())

    def provider_for(profile):
        if isinstance(profile, HarnessChannel) and profile.name == harness.name:
            return fallback_provider
        return RetrievalProvider()

    monkeypatch.setattr(qa_module, "create_provider", provider_for)
    with start_temp_broker(cfg.data_dir) as server:
        server._store.put(course_id, "qa:1", {
            "course_id": course_id, "purpose": "qa:1", "last_seen_turn_id": 5, **identity,
        })
        run()
    # 主档案持久会话：历史已在原生会话里，组装出的输入省略了这段历史
    assert primary_calls and "之前的对话" not in primary_calls[0] and "上一轮的问题" not in primary_calls[0]
    # 备用 API 档案：完整历史版输入
    assert fallback_calls and "之前的对话" in fallback_calls[0]
    assert "上一轮的问题" in fallback_calls[0]


def test_qa_api_profile_does_not_query_broker_session_progress(m1_env, monkeypatch):
    """评审修复 1：当前档案不是持久 Harness 时，QA 不查询 Broker 会话进度，直接注入完整历史。"""
    from lecture_analyzer.llm.base import LLMResult
    from lecture_analyzer.llm.harness import broker as broker_mod

    calls: list[dict] = []

    class CapturingProvider:
        def generate_structured(self, parts, schema, *, system=None, effort=None, **kwargs):
            text = "\n".join(getattr(part, "text", "") for part in parts)
            calls.append({"schema": schema.__name__, "text": text})
            if schema.__name__ == "QARetrieval":
                return LLMResult(output=schema(knowledge_points=[], lectures=[]), usage=Usage(), model="fake")
            return LLMResult(output=schema(found=True, answer_md="回答", supplement_md=""), usage=Usage(), model="fake")

    monkeypatch.setattr(qa_module, "create_provider", lambda _profile: CapturingProvider())

    def fail_client(*args, **kwargs):
        raise AssertionError("API 档案不应查询 Broker 会话进度")

    monkeypatch.setattr(broker_mod, "client_from_env", fail_client)
    history = [QATurn(1, 1, None, 1, "上一轮的问题", {"answer_md": "上一轮的回答"}, ["opus"],
                      "2026-12-01T00:00:00")]
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
    tok = qa_module._QA_THREAD.set(1)
    try:
        with Library(m1_env.cfg.data_dir / "lecture.db") as library:
            answer_question(m1_env.cfg, library, library.course_by_id(course.id), "追问",
                            report=lambda _: None, history=history)
    finally:
        qa_module._QA_THREAD.reset(tok)
    answer_call = next(call for call in calls if call["schema"] == "QAAnswer")
    assert "之前的对话" in answer_call["text"] and "上一轮的问题" in answer_call["text"]
