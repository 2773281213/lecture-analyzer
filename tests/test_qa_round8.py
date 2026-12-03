"""第八轮：题型与方案对齐、Harness 衔接、重答去重与报错可见性、100 题速查与 DOM 瘦身、DOCX 边界清理。"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from lecture_analyzer.asr.base import Segment
from lecture_analyzer.config import ModelProfile
from lecture_analyzer.conversations import QAStore, QATurn
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.exam_plans import ExamPlan, ExamPlanStore, PlanQuestionType, PlanRule
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.knowledge import CourseMemory, ResolvedIntegration, ResolvedKP
from lecture_analyzer.library import Library
from lecture_analyzer.llm import LLMError, Usage
from lecture_analyzer.pipeline import qa as qa_module
from lecture_analyzer.pipeline.qa import (
    WORKSPACE_HINT,
    _answer_batches,
    _question_refs_in,
    _summarize_multi_turn,
    answer_question,
    preview_homework,
    qa_system_with_workspace,
)
from lecture_analyzer.pipeline.qa_questions import split_homework_questions
from lecture_analyzer.pipeline.review_types import TYPE_FORMAT_GUIDES
from lecture_analyzer.qa_attachments import StoredAttachment, _W_NS, _DocxNumberTracker, read_attachments, save_attachment
from lecture_analyzer.schemas import KnowledgePointNote, LectureNotes
from lecture_analyzer.web import create_app

from .conftest import make_profile


class _BatchProvider:
    """按轮询/回调生成多题与部分失败的测试替身。"""

    def __init__(self, fail_answer_call: int | None = None, answer_fn=None) -> None:
        self.profile = make_profile(name="fake", model="fake-model")
        self.calls: list[dict] = []
        self.fail_answer_call = fail_answer_call
        self.answer_fn = answer_fn
        self._answer_idx = 0

    def generate_structured(self, parts, schema, system=None, max_tokens=None, effort=None):
        text = "\n".join(getattr(p, "text", "") for p in parts if hasattr(p, "text"))
        self.calls.append({"schema": schema, "system": system or "", "text": text})
        name = schema.__name__
        if name == "QARetrievalBatch":
            import re

            qs = []
            for m in re.finditer(r"Q(\d+)：", text):
                qs.append({"index": int(m.group(1)), "knowledge_points": ["K1"], "lectures": []})
            return type("R", (), {
                "output": schema.model_validate({"questions": qs}),
                "usage": Usage(100, 30),
                "model": "fake-ret",
                "used_profile": self.profile,
                "fallback_used": False,
            })()
        if name == "QAAnswerBatch":
            self._answer_idx += 1
            if self.fail_answer_call == self._answer_idx:
                raise LLMError("429 Too Many Requests Bearer sk-secret12345678")
            import re

            idxs = [int(m.group(1)) for m in re.finditer(r"### 第 (\d+) 题", text)]
            answers = self.answer_fn(idxs, text) if self.answer_fn else [
                {"index": i, "answer_md": f"答{i} [N1]", "choice": "", "basis": "course", "supplement_md": ""}
                for i in idxs
            ]
            return type("R", (), {
                "output": schema.model_validate({"answers": answers}),
                "usage": Usage(200, 60),
                "model": "fake-ans",
                "used_profile": self.profile,
                "fallback_used": False,
            })()
        raise AssertionError(f"unexpected schema: {name}")


def _seed_two_lectures(library: Library, media: Path) -> tuple[int, list[int]]:
    course = library.add_course("药理与微生物", CourseSettings(subject="药理学"))
    library.update_course(course.id, slides="none", exam_plan="skipped")
    lec1 = library.add_lecture(course, 1, [media], title="抗菌药物概论")
    lec2 = library.add_lecture(course, 2, [media], title="心血管药理")
    mem = CourseMemory(library)
    for lec, key, name, body in [
        (lec1, 1, "青霉素作用机制", "抑制细菌细胞壁肽聚糖粘肽交联，导致细菌破裂死亡。"),
        (lec2, 2, "硝酸甘油与心绞痛", "扩张静脉降低前负荷，急性发作舌下含服迅速缓解。"),
    ]:
        library.replace_segments(lec.id, [Segment(1000, 2000, f"{name}：{body}")])
        note = KnowledgePointNote(name=name, summary_md=body, slide_pages=[], segment_ids=[1], minutes=2.0)
        library.save_notes(lec.id, LectureNotes(
            title=lec.title, outline=[name], knowledge_points=[note], examples=[], homework=[], signals=[],
        ), "fake", "fake", pages=[])
        mem.apply(course, lec.id, ResolvedIntegration(
            kps=[ResolvedKP(note_index=1, key=key, is_new=True, name=name, chapter="药理", aliases=[], role="first", minutes=2.0)],
            signal_keys=[], references=[],
        ))
    return course.id, [lec1.id, lec2.id]


def test_r8_question_types_choice_alignment_and_judge_tf(m1_env, monkeypatch):
    """A1 型题（同行选项）、长括号配伍题、是非题都要识别成客观题 10 题一批，且是非题 T/F 归一成对/错。"""
    a1_text = (
        "一、A1 型题\n"
        + "\n".join(f"{i}. 青霉素与头孢菌素类作用特点题干第 {i} 题？ A. 细胞壁 B. 蛋白质 C. 核酸 D. 细胞膜"
                    for i in range(1, 11))
    )
    a1_qs = split_homework_questions(a1_text)
    assert len(a1_qs) == 10
    assert all(q.is_choice and q.question_type == "choice" for q in a1_qs)
    assert len(_answer_batches(a1_qs)) == 1

    match_text = (
        "二、配伍题（每题选出最符合作用机制的抗菌药物，每题 1 分共 4 分）\n"
        + "\n".join(f"{i}. 能选择性抑制细菌二氢叶酸还原酶并与磺胺联用的代表药物是哪一种？" for i in range(1, 5))
    )
    match_qs = split_homework_questions(match_text)
    assert len(match_qs) == 4 and all(q.is_choice and q.question_type == "choice" for q in match_qs)
    assert len(_answer_batches(match_qs)) == 1

    tf_text = (
        "三、是非题（请逐题判断下面关于细菌细胞壁与青霉素作用靶点的表述是否正确）\n"
        "1. 革兰阳性菌与革兰阴性菌细胞壁的核心结构支架都含有肽聚糖这一成分。\n"
        "2. 支原体因为含有较完整的肽聚糖细胞壁结构所以对青霉素高度敏感。\n"
        "3. 青霉素类药物主要通过抑制细菌细胞壁粘肽合成中的转肽酶发挥杀菌作用。\n"
    )
    tf_qs = split_homework_questions(tf_text)
    assert len(tf_qs) == 3 and all(q.is_choice and q.question_type == "judge" for q in tf_qs)
    assert len(_answer_batches(tf_qs)) == 1

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        cid, _ = _seed_two_lectures(library, m1_env.media)
        att_path = m1_env.tmp_path / "tf.txt"
        att = save_attachment(m1_env.cfg.data_dir, cid, "tf.txt", tf_text.encode("utf-8"))
    provider = _BatchProvider(answer_fn=lambda idxs, _t: [
        {"index": i, "answer_md": "见讲义 [N1]", "choice": "T" if i % 2 else "F", "basis": "course", "supplement_md": ""}
        for i in idxs
    ])
    monkeypatch.setattr(qa_module, "create_provider", lambda _p: provider)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        res = answer_question(m1_env.cfg, library, library.course_by_id(cid), "请作答",
                              report=lambda _: None, attachments=[att], workers=1)
    assert [q["choice"] for q in res["questions"]] == ["对", "错", "对"]


def test_r8_multi_reuses_review_types_and_strips_phantom_other(m1_env, monkeypatch):
    """逐题提示词应过滤空白「其他」占位行，并从 review_types 读取对应题型格式与方案定制规则。"""
    hw = (
        "药理学练习\n"
        "一、计算题\n"
        "1. 已知某抗菌药物消除速率常数为 0.3465 h⁻¹，请计算其半衰期。\n"
        "2. 已知某药物表观分布容积为 40 L、血浆靶浓度 5 mg/L，请计算负荷剂量。\n"
        "三、名词解释\n"
        "1. 抑制细胞壁合成的转肽酶及青霉素抗药性机制如何定义？\n"
    )
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        cid, _ = _seed_two_lectures(library, m1_env.media)
        course = library.course_by_id(cid)
        plan = ExamPlan(
            exam_form="闭卷",
            question_types=[
                PlanQuestionType(name="名解", key="term", count=5, points_each=4),
                PlanQuestionType(name="其他", key="other"),
            ],
            answer_rules=[
                PlanRule(question_type="名解", text="必须给出英文全称及1个代表药"),
                PlanRule(question_type="计算题", text="写出公式并保留两位小数"),
            ],
        )
        store = ExamPlanStore(library)
        store.save_draft(course, plan, "fake")
        store.confirm(course)
        att = save_attachment(m1_env.cfg.data_dir, cid, "calc.txt", hw.encode("utf-8"))

    provider = _BatchProvider()
    monkeypatch.setattr(qa_module, "create_provider", lambda _p: provider)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        answer_question(m1_env.cfg, library, library.course_by_id(cid), "作答",
                        report=lambda _: None, attachments=[att], workers=1)
    answer_calls = [c for c in provider.calls if c["schema"].__name__ == "QAAnswerBatch"]
    assert answer_calls
    sys_prompt = answer_calls[0]["system"]
    user_text = answer_calls[0]["text"]
    assert "- 其他（" not in sys_prompt
    assert "本批题型作答要求" in user_text
    assert TYPE_FORMAT_GUIDES["calculation"] in user_text
    assert "写出公式并保留两位小数" in user_text
    assert "对应考试方案：名解" in user_text
    assert "必须给出英文全称及1个代表药" in user_text


def test_r8_harness_scoped_workspace_preview_and_100_turn_summary(m1_env):
    """单讲 Harness 收紧工作区目录、预览标注 Harness 并发上限、100 题摘要不被中途截半。"""
    harness_qa = ModelProfile(
        name="claude_local", adapter="harness", model="opus", vision=True,
        options={"harness": "claude-code", "workspace_access": True, "max_concurrency": 3},
    )
    scoped_sys = qa_system_with_workspace("BASE", harness_qa, True, lecture_seq=4)
    assert "lectures/04_*/" in scoped_sys and "严禁查阅其他讲次文件夹、`INDEX.md` 或 `materials/`" in scoped_sys
    unscoped_sys = qa_system_with_workspace("BASE", harness_qa, True)
    assert unscoped_sys == "BASE\n\n" + WORKSPACE_HINT

    # 预览在 qa 为 Harness 时暴露订阅标识与并发上限，app.js 中区分 Harness 与未填 API 单价
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        cid, _ = _seed_two_lectures(library, m1_env.media)
        hw = "\n".join(
            f"{i}. 青霉素或头孢菌素对细菌细胞壁的作用表述第 {i} 题？\nA. 甲\nB. 乙\nC. 丙\nD. 丁"
            for i in range(1, 31)
        )
        att = save_attachment(m1_env.cfg.data_dir, cid, "30c.txt", hw.encode("utf-8"))
    cfg_h = m1_env.cfg.model_copy(update={
        "models": {**m1_env.cfg.models, "claude_local": harness_qa},
        "steps": {**m1_env.cfg.steps, "qa": "claude_local"},
    })
    prev = preview_homework(cfg_h, [att])
    assert prev["answer_is_harness"] is True and prev["answer_concurrency"] == 3
    assert prev["cost_low_usd"] is None and prev["answer_calls"] == 3

    app_js = (Path(__file__).resolve().parents[1] / "src" / "lecture_analyzer" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    assert "使用本机 Harness 订阅额度" in app_js and "未填模型单价，无法估算费用" in app_js

    # 100 题紧凑摘要全部保留到第 100 题
    items100 = [
        {"index": i, "label": str(i), "question": f"关于第 {i} 号病毒衣壳蛋白与复制周期的特点……",
         "basis": "course", "choice": "A", "answer_md": "抑制复制过程与酶活性"}
        for i in range(1, 101)
    ]
    turn = QATurn(id=1, course_id=1, lecture_id=None, thread=1, question="作答",
                  result={"questions": items100}, models=["opus"], created_at="2026-12-02T10:00:00")
    summary = _summarize_multi_turn(turn)
    assert "100." in summary and "省略" not in summary


def test_r8_reask_deduction_error_priority_and_partial_error_note(m1_env, monkeypatch):
    """一键重答按钮仅留在最新多题轮并自动扣除已解决题、失败题优先；部分批失败将脱敏原因写入 note 并在页内可见。"""
    from fastapi.testclient import TestClient

    # 1) 部分批失败保留脱敏报错原因进 result["note"]
    hw = "\n".join(
        f"{i}. 青霉素的作用机制简述及临床使用时的注意事项分别是什么第 {i} 题，请结合课程要点说明？"
        for i in range(1, 5)
    )
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        cid, _ = _seed_two_lectures(library, m1_env.media)
        att = save_attachment(m1_env.cfg.data_dir, cid, "4q.txt", hw.encode("utf-8"))
    provider = _BatchProvider(fail_answer_call=2)  # 第1批(1..3)成功，第2批(4)报错
    monkeypatch.setattr(qa_module, "create_provider", lambda _p: provider)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        res = answer_question(m1_env.cfg, library, library.course_by_id(cid), "请逐题作答",
                              report=lambda _: None, attachments=[att], workers=1)
    assert res["coverage"]["grounded"] == 3 and res["coverage"]["failed"] == 1
    assert "部分批次回答失败" in res["note"] and "LLMError" in res["note"]
    assert "sk-secret12345678" not in res["note"] and "[已脱敏]" in res["note"]

    # 2) 多轮重答扣除已解决题 + 最新多题轮展示 + error 优先排前
    t1_questions = [
        {"index": i, "label": str(i), "question": f"题目{i}", "shared": "", "is_choice": True,
         "kps": [], "answer_md": "课程中没有找到依据。", "supplement_md": "", "choice": "",
         "inferred_choice": "", "inferred_md": "",
         "basis": "none" if i <= 35 else ("error" if i <= 45 else "course"),
         "evidence": [], "citation_ok": i > 35}
        for i in range(1, 51)
    ]
    t2_questions = [
        {"index": i, "label": str(i), "question": f"题目{i}", "shared": "", "is_choice": True,
         "kps": [{"key": 1, "name": "青霉素"}], "answer_md": "选A [N1]", "supplement_md": "",
         "choice": "A", "inferred_choice": "", "inferred_md": "", "basis": "course",
         "evidence": ["N1"], "citation_ok": True}
        for i in [*range(36, 46), *range(1, 21)]  # 已解决全部 10 道 error 和 1..20 的 none（共 30 题）
    ]
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(cid)
        store = QAStore(library)
        turn1 = store.add(course, None, 1, "整卷", {
            "question": "整卷", "answer_md": "合并", "supplement_md": "", "found": True, "kps": [],
            "lectures": [], "scope": None, "evidence": {}, "attachments": [],
            "models": {"retrieve": "m", "answer": "m"}, "note": res["note"], "multi": True,
            "question_count": 50, "questions": t1_questions,
            "coverage": {"total": 50, "grounded": 5, "inferred": 0, "missing": 35, "failed": 10},
        }, ["m"])
        turn2 = store.add(course, None, 1, "重答", {
            "question": "重答", "answer_md": "合并2", "supplement_md": "", "found": True, "kps": [],
            "lectures": [], "scope": None, "evidence": {}, "attachments": [],
            "models": {"retrieve": "m", "answer": "m"}, "note": "", "multi": True, "reask": True,
            "question_count": 30, "questions": t2_questions,
            "coverage": {"total": 30, "grounded": 30, "inferred": 0, "missing": 0, "failed": 0},
        }, ["m"])

        # 另开一对话测试 error 排在 none 前面（1..35 为 none，36..45 为 error）
        store.add(course, None, 2, "报错优先测试", {
            "question": "报错优先", "answer_md": "合并", "supplement_md": "", "found": True, "kps": [],
            "lectures": [], "scope": None, "evidence": {}, "attachments": [],
            "models": {"retrieve": "m", "answer": "m"}, "note": "", "multi": True,
            "question_count": 50, "questions": t1_questions,
            "coverage": {"total": 50, "grounded": 5, "inferred": 0, "missing": 35, "failed": 10},
        }, ["m"])

    client = TestClient(create_app(m1_env.cfg), base_url="http://127.0.0.1")
    token = client.app.state.csrf_token
    html = client.get(f"/courses/{cid}/qa?thread=1").text
    assert "部分批次回答失败" in html  # note 已渲染到页面
    assert html.count('name="reask_mode" value="unsolved"') == 1  # 只放在最新一轮多题作业
    assert f'name="reask_turn" value="{turn2}"' in html
    assert "重答当前仍失败/未找到的 15 题" in html  # 50 里已解 35（初始 5 + turn2 30），只剩 21..35 共 15 题

    # 即使伪造或提交旧轮 reask_turn=turn1，服务端仍按当前未解决集合仅队列 21..35（15 题）
    r_deduct = client.post(
        f"/courses/{cid}/qa/reask",
        data={"csrf": token, "thread": 1, "reask_mode": "unsolved", "reask_turn": str(turn1)},
        follow_redirects=False,
    )
    assert r_deduct.status_code == 303
    r_prio = client.post(
        f"/courses/{cid}/qa/reask",
        data={"csrf": token, "thread": 2, "reask_mode": "unsolved"},
        follow_redirects=False,
    )
    assert r_prio.status_code == 303
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        jobs = JobStore(library).of_kind(library.course_by_id(cid), "qa")
        assert jobs[-2].params["reask_indices"] == list(range(21, 36))
        prio_indices = jobs[-1].params["reask_indices"]
        assert len(prio_indices) == 30
        assert prio_indices[:10] == list(range(36, 46))  # error 优先于 1..20 的 none


def test_r8_bare_range_followup_question_range_and_docx_lvltext(m1_env, monkeypatch):
    """裸范围「1-3 请重答」可追问（剂量与日期不误触发）；无附件 question_range 可用；DOCX 极端 lvlText 无残余。"""
    assert [(r.section, r.number) for r in _question_refs_in("1-3 请重答")] == [("", 1), ("", 2), ("", 3)]
    assert _question_refs_in("临床剂量 5-10 mg 怎么用") == []
    assert _question_refs_in("2026-12-02 上课重点是什么") == []

    # 无附件追问支持显式 question_range
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        cid, _ = _seed_two_lectures(library, m1_env.media)
    items = [
        {"index": i, "label": str(i), "question": f"第{i}题内容", "shared": "", "is_choice": False,
         "kps": [], "answer_md": "课程中没有找到依据。", "supplement_md": "", "choice": "",
         "inferred_choice": "", "inferred_md": "", "basis": "none", "evidence": [], "citation_ok": True}
        for i in range(1, 5)
    ]
    history = [QATurn(id=1, course_id=cid, lecture_id=None, thread=1, question="作业",
                      result={"multi": True, "questions": items}, models=["m"], created_at="2026-12-02T10:00:00")]
    provider = _BatchProvider()
    monkeypatch.setattr(qa_module, "create_provider", lambda _p: provider)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        res = answer_question(m1_env.cfg, library, library.course_by_id(cid), "请再查一下",
                              history=history, report=lambda _: None, question_range="2-3", workers=1)
    assert [q["index"] for q in res["questions"]] == [2, 3]

    # Word 极端 lvlText 清理
    for lvl, expected in [("%2.%1.", "1. "), ("%1-%3-%4", "1 "), ("(%9)", "1. "), ("（%9）", "1. ")]:
        tracker = _DocxNumberTracker({"1": {"0": ("decimal", lvl, 1), "1": ("decimal", lvl, 1)}})
        p = ET.Element(f"{_W_NS}p")
        ppr = ET.SubElement(p, f"{_W_NS}pPr")
        npr = ET.SubElement(ppr, f"{_W_NS}numPr")
        nid = ET.SubElement(npr, f"{_W_NS}numId")
        nid.set(f"{_W_NS}val", "1")
        ilvl = ET.SubElement(npr, f"{_W_NS}ilvl")
        ilvl.set(f"{_W_NS}val", "0")
        assert tracker.prefix(p, "题干") == expected


def test_r8_100_question_quick_key_bar_and_template_dom(m1_env):
    """100 道选择题渲染顶部答案速查条与锚点，讲次复选框只输出一份 template 而不在 100 卡中重复。"""
    from fastapi.testclient import TestClient

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        cid, lec_ids = _seed_two_lectures(library, m1_env.media)
        course = library.course_by_id(cid)
        qs = [
            {"index": i, "label": str(i), "question": f"单选题{i}", "shared": "", "is_choice": True,
             "kps": [{"key": 1, "name": "青霉素"}], "answer_md": "选A [N1]", "supplement_md": "",
             "choice": "A", "inferred_choice": "", "inferred_md": "", "basis": "course",
             "evidence": ["N1"], "citation_ok": True}
            for i in range(1, 101)
        ]
        tid = QAStore(library).add(course, None, 1, "100道单选", {
            "question": "100道单选", "answer_md": "合并", "supplement_md": "", "found": True,
            "kps": [], "lectures": [1, 2], "scope": None, "evidence": {}, "attachments": [],
            "models": {"retrieve": "m", "answer": "m"}, "note": "", "multi": True,
            "question_count": 100, "questions": qs,
            "coverage": {"total": 100, "grounded": 100, "inferred": 0, "missing": 0, "failed": 0},
        }, ["m"])

    client = TestClient(create_app(m1_env.cfg), base_url="http://127.0.0.1")
    html = client.get(f"/courses/{cid}/qa?thread=1").text
    assert html.count('class="qa-quick-chip') == 100
    assert f'#qa-t{tid}-q100' in html
    assert '<template data-qa-hint-tpl>' in html
    assert html.count('name="hint_lecture"') == len(lec_ids)  # 只在 template 中出现 1 次/讲


def test_r8_multi_evidence_rescues_orphan_rare_title_slide_without_cross_leak():
    """真实题干如「解热镇痛药物分几类…」时，能从全课件捞回未标注在 K27-K29 下的分类总览页，同时不被跨章「分类」误命中。"""
    from lecture_analyzer.library import PageRef
    from lecture_analyzer.pipeline.report_input import _PageIndex, _select_question_pages
    from lecture_analyzer.schemas import PageDigest

    digests = {
        PageRef(4, 3): PageDigest(page_no=3, title="一、高热产生原因", content_md="发热与体温调定点及药物作用机制。" * 3, terms=[]),
        PageRef(4, 4): PageDigest(page_no=4, title="二、NSAIDs作用机理", content_md="解热镇痛抗炎药物产生主要作用的过程与机制。" * 3, terms=[]),
        PageRef(4, 7): PageDigest(page_no=7, title="三、解热镇痛抗炎药物分类",
                                  content_md="1. 水杨酸盐类 2. 乙酰苯胺类 3. 芳基乙酸类 4. 芳基丙酸类 5. 1,2-苯并噻嗪类 6. 选择性COX-2抑制药",
                                  terms=[]),
        PageRef(4, 9): PageDigest(page_no=9, title="1、阿司匹林", content_md="解热镇痛抗炎、抗血栓。" * 3, terms=[]),
        PageRef(4, 16): PageDigest(page_no=16, title="解热镇痛药物使用歌诀", content_md="轻中骨性关节炎用对乙酰氨基酚。", terms=[]),
        PageRef(4, 49): PageDigest(page_no=49, title="抗抑郁药分类及代表药物口诀", content_md="三环类、SSRI 类代表药物分类总结。", terms=[]),
    }
    # 扩充背景页到 30 页以上，还原真实大课件下 rare_title <= 15 的 IDF 计算
    for pno in range(100, 140):
        digests[PageRef(9, pno)] = PageDigest(page_no=pno, title=f"第{pno}页概论",
                                              content_md="临床药物作用机制、过程、代表与使用方案简介。", terms=[])
    idx = _PageIndex(digests)
    owned = [PageRef(4, 3), PageRef(4, 4), PageRef(4, 9), PageRef(4, 16)]
    picked = _select_question_pages("解热镇痛药物分几类，每类药物在使用过程中，主要用于哪些疾病；", owned, idx)
    assert PageRef(4, 7) in picked
    assert PageRef(4, 49) not in picked

    owned_bp = [PageRef(4, 3)]
    picked_bp = _select_question_pages("简述抗高血压药物分类及代表药物，有哪些特点；", owned_bp, idx)
    assert PageRef(4, 49) not in picked_bp


def test_r8_retrieve_batch_error_does_not_fake_missing(m1_env, monkeypatch):
    """全批检索失败且词法兜底均空时应直接抛错；部分批失败且词法未命中的题应标为 error 而非「没有找到依据」。"""
    hw_fail = "\n".join(
        f"{i}. 关于某未收录冷门专题概念的理论推导第 {i} 题，请结合专业内容展开说明。"
        for i in range(1, 5)
    )
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        cid, _ = _seed_two_lectures(library, m1_env.media)
        att_all_fail = save_attachment(m1_env.cfg.data_dir, cid, "allfail.txt", hw_fail.encode("utf-8"))
        # 25 题：第 1 批(1..20)成功且命中 K1，第 2 批(21..25)检索报错且词法不命中
        hw_25 = "\n".join(
            f"{i}. {'青霉素的作用机制' if i <= 20 else '冷门未知酶系名称'}相关分析第 {i} 题，请作答。"
            for i in range(1, 26)
        )
        att_partial = save_attachment(m1_env.cfg.data_dir, cid, "partial.txt", hw_25.encode("utf-8"))

    class _RetFailProvider:
        def __init__(self, fail_calls: set[int]) -> None:
            self.profile = make_profile(name="fake", model="fake-m")
            self.fail_calls = fail_calls
            self.ret_idx = 0

        def generate_structured(self, parts, schema, system=None, max_tokens=None, effort=None):
            import re

            text = "\n".join(getattr(p, "text", "") for p in parts if hasattr(p, "text"))
            if schema.__name__ == "QARetrievalBatch":
                self.ret_idx += 1
                if self.ret_idx in self.fail_calls:
                    raise LLMError("429 RateLimitError")
                qs = [{"index": int(m.group(1)), "knowledge_points": ["K1"], "lectures": []}
                      for m in re.finditer(r"Q(\d+)：", text)]
                return type("R", (), {"output": schema.model_validate({"questions": qs}),
                                      "usage": Usage(10, 5), "model": "m",
                                      "used_profile": self.profile, "fallback_used": False})()
            idxs = [int(m.group(1)) for m in re.finditer(r"### 第 (\d+) 题", text)]
            return type("R", (), {"output": schema.model_validate({
                "answers": [{"index": i, "answer_md": f"答{i} [N1]", "choice": "", "basis": "course", "supplement_md": ""}
                            for i in idxs],
            }), "usage": Usage(10, 5), "model": "m", "used_profile": self.profile, "fallback_used": False})()

    p1 = _RetFailProvider({1})
    monkeypatch.setattr(qa_module, "create_provider", lambda _p: p1)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        with pytest.raises(LLMError, match="429 RateLimitError"):
            answer_question(m1_env.cfg, library, library.course_by_id(cid), "请逐题作答",
                            attachments=[att_all_fail], report=lambda _: None, workers=1)

    p2 = _RetFailProvider({2})
    monkeypatch.setattr(qa_module, "create_provider", lambda _p: p2)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        res = answer_question(m1_env.cfg, library, library.course_by_id(cid), "请逐题作答",
                              attachments=[att_partial], report=lambda _: None, workers=1)
    assert res["coverage"]["grounded"] == 20 and res["coverage"]["failed"] == 5 and res["coverage"]["missing"] == 0
    assert "部分批次检索失败" in res["note"] and "LLMError" in res["note"]


def test_r8_q28_q29_q30_shared_kp_and_body_strong_slide_rescue(m1_env):
    """复现真实病毒学 Q28/Q29/Q30：同知识点下高相关未标注定义页不能被 Q29/Q30 漏掉，且共享长页不得截断后续题关键定义。"""
    from lecture_analyzer.library import PageRef
    from lecture_analyzer.materials import MaterialStore
    from lecture_analyzer.pipeline import report_input
    from lecture_analyzer.pipeline.scoring import Scope, score_course
    from lecture_analyzer.schemas import PageDigest

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.add_course("病毒学复现", CourseSettings(subject="病毒学"))
        library.update_course(course.id, slides="provided", exam_plan="skipped")
        pad = "细胞培养与病毒感染实验过程、结构特点及临床研究方法。" * 6  # >= 45 页使常见背景词成为高频词，贴近真实课件
        slides = []
        for pno in range(1, 46):
            if pno == 2:
                slides.append(PageDigest(page_no=2, title="病毒侵入与感染周期", content_md="病毒粒子粘附细胞膜后进入宿主细胞并开始增殖过程。", terms=[]))
            elif pno == 3:
                slides.append(PageDigest(page_no=3, title="噬菌体增殖方式", content_md="噬菌体在细胞内合成核酸和蛋白后释放病毒粒子。", terms=[]))
            elif pno == 18:
                slides.append(PageDigest(
                    page_no=18,
                    title="一步增殖曲线的阶段及特征",
                    content_md=(
                        "一种使大量病毒同步感染宿主细胞并阻止新的感染后测定病毒产量的实验方法，"
                        "展示增殖曲线动态与各时间节点差异。" + "细节说明。" * 45 + " "
                        "隐蔽期(eclipse period)：从感染开始后到感染细胞内出现新病毒为止的期间；"
                        "潜伏期(latent period)：从感染开始后到细胞外出现病毒所需的时间；"
                        "成熟期(maturation period)：利用基因组生产新病毒粒子。" + "补充比较。" * 25 + " "
                        "潜伏期和隐蔽期差异：潜伏期比隐蔽期明显延长的情况是指产生的新病毒在细胞内长时间积累后才大量释放。"
                    ),
                    terms=[],
                ))
            else:
                slides.append(PageDigest(page_no=pno, title=f"第{pno}页辅助内容", content_md=f"第{pno}页：{pad}", terms=[]))
        material = MaterialStore(library).add(course, "slides", "slides.pdf", "test")
        MaterialStore(library).save_pages(material.id, slides)
        lec1 = library.add_lecture(course, 1, [m1_env.media], title="病毒增殖基础")
        library.replace_segments(lec1.id, [Segment(1000, 2000, "病毒增殖包含吸附进入和成熟释放阶段。")])
        library.save_notes(lec1.id, LectureNotes(
            title="病毒增殖", outline=["病毒增殖过程"],
            knowledge_points=[KnowledgePointNote(name="病毒的增殖过程", summary_md="吸附进入", slide_pages=[1, 2], segment_ids=[1], minutes=2.0)],
            examples=[], homework=[], signals=[],
        ), "fake", "fake", pages=[PageRef(material.id, 2), PageRef(material.id, 3)])
        lec5 = library.add_lecture(course, 5, [m1_env.media], title="一步增殖曲线")
        # 第5讲未将 page 18 标注进笔记（还原真实库里 ch5 第 18 页未挂进 K7 的情形）
        library.replace_segments(lec5.id, [Segment(1000, 2000, "细胞致病与宿主免疫。")])
        library.save_notes(lec5.id, LectureNotes(
            title="致病机制", outline=["致病机制"],
            knowledge_points=[KnowledgePointNote(name="病毒致病机制", summary_md="病毒感染宿主产生病变", slide_pages=[1], segment_ids=[1], minutes=2.0)],
            examples=[], homework=[], signals=[],
        ), "fake", "fake", pages=[PageRef(material.id, 1)])
        mem = CourseMemory(library)
        mem.apply(course, lec1.id, ResolvedIntegration(
            kps=[ResolvedKP(note_index=1, key=7, is_new=True, name="病毒的增殖过程", chapter="总论", aliases=[], role="first", minutes=2.0)],
            signal_keys=[], references=[],
        ))
        mem.apply(course, lec5.id, ResolvedIntegration(
            kps=[ResolvedKP(note_index=1, key=9, is_new=True, name="病毒致病机制", chapter="致病", aliases=[], role="first", minutes=2.0)],
            signal_keys=[], references=[],
        ))
        scoring = score_course(library, course, m1_env.cfg.scoring, Scope())
        q28 = "(单选题) 在病毒一步增殖曲线中，感染开始后细胞内尚检测不到新病毒粒子的阶段称为( ) A 隐蔽期 B 潜伏期 C 成熟期 D 释放期"
        q29 = "(单选题) 从病毒感染开始到细胞外首次检测到新病毒粒子之间的时间称为( ) A 吸附期 B 隐蔽期 C 潜伏期 D 组装期"
        q30 = "(单选题) 如果病毒在细胞内完成组装后暂时积累，随后才大量释放，那么潜伏期相对于隐蔽期通常会( ) A 明显缩短 B 明显延长 C 完全消失 D 必然等于零"
        q35 = "(单选题) 仅将病毒基因组或外源核酸导入细胞而不经过自然感染过程的实验操作称为( ) A 感染 B 组装 C 吸附 D 转染"
        evidence, pages_by_q = report_input.build_multi_evidence(
            library, course, scoring,
            [(28, q28, [7]), (29, q29, [7]), (30, q30, [7]), (35, q35, [7])],
            page_chars=400,
        )

        # 验证 1：批内同知识点下 Q28/Q29/Q30 全能拿到第 18 页，Q35 不被无关污染
        p18_id = evidence.page_ids[PageRef(material.id, 18)]
        assert p18_id in pages_by_q[28]
        assert p18_id in pages_by_q[29]
        assert p18_id in pages_by_q[30]
        assert p18_id not in pages_by_q.get(35, [])
        # 共享长页按多题关键词综合截取并适度放宽字数，不丢失后半页「细胞内长时间积累」
        assert "在细胞内长时间积累" in evidence.views[p18_id]["content"]

        # 验证 2：脱离 Q28 单独重答 Q29 或 Q30 时，_select_question_pages 自身也能捞回第 18 页
        digests = {PageRef(material.id, s.page_no): s for s in slides}
        idx = report_input._PageIndex(digests)
        owned = [PageRef(material.id, 2), PageRef(material.id, 3)]
        assert PageRef(material.id, 18) in report_input._select_question_pages(q29, owned, idx)
        assert PageRef(material.id, 18) in report_input._select_question_pages(q30, owned, idx)

        # 验证 3：仅有 4 个稀有 2-gram 命中的短题干，可通过同知识点 peer_refs 共享高相关页
        short_q = "潜伏期与隐蔽期病毒周期"
        assert PageRef(material.id, 18) not in report_input._select_question_pages(short_q, owned, idx)
        assert PageRef(material.id, 18) in report_input._select_question_pages(
            short_q, owned, idx, peer_refs=[PageRef(material.id, 18)],
        )


def test_r8_choice_answer_header_deduplicated_in_merge_export_and_web(m1_env, monkeypatch):
    """P2：模型正文开头已有「**答案：B**」时，合并摘要、MD/DOCX 导出和网页卡片不再重复加题头。"""
    from fastapi.testclient import TestClient
    from lecture_analyzer.pipeline.qa import has_choice_prefix
    from lecture_analyzer.pipeline.qa_export import render_qa_docx, render_qa_markdown

    assert has_choice_prefix("**答案：B**\n\n- 依据 [N1]", "B") is True
    assert has_choice_prefix("**答案**：B\n正文", "B") is True
    assert has_choice_prefix("**答案：AB**\n正文", "A") is False
    assert has_choice_prefix("只有解析 [N1]", "A") is False

    choices_text = (
        "1. 青霉素抑制细菌细胞壁合成的直接作用靶点与机制是（  ）\nA. 甲选项  B. 乙选项  C. 丙选项  D. 丁选项\n"
        "2. 急性心绞痛发作时舌下含服硝酸甘油发挥效应的核心机制是（  ）\nA. 甲选项  B. 乙选项  C. 丙选项  D. 丁选项\n"
        "3. 阿司匹林小剂量预防心脑血管血栓形成的主要药理作用机制是（  ）\nA. 甲选项  B. 乙选项  C. 丙选项  D. 丁选项\n"
    )
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        cid, _ = _seed_two_lectures(library, m1_env.media)
        att = save_attachment(m1_env.cfg.data_dir, cid, "choices.txt", choices_text.encode("utf-8"))

    def ans_fn(idxs, _txt):
        out = []
        for i in idxs:
            if i == 1:
                out.append({"index": 1, "answer_md": "**答案：B**\n\n- 核心依据 [N1]", "choice": "B", "basis": "course", "supplement_md": ""})
            else:
                out.append({"index": i, "answer_md": "- 只有核心依据 [N1]", "choice": "A", "basis": "course", "supplement_md": ""})
        return out

    prov = _BatchProvider(answer_fn=ans_fn)
    monkeypatch.setattr(qa_module, "create_provider", lambda _p: prov)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(cid)
        res = answer_question(m1_env.cfg, library, course, "逐题作答", attachments=[att], report=lambda _: None, workers=1)
        tid = QAStore(library).add(course, None, 1, "选择题去重", res, ["fake-ans"])

    # _merge_multi 不在第 1 题重复写两遍答案：B
    q1_section = res["answer_md"].split("### 第 2 题")[0]
    assert q1_section.count("答案：B") == 1
    assert "**答案：A**" in res["answer_md"]

    # Markdown 导出：第 1 题不出现 "**答案**：B\n\n**答案：B**"
    md_full = render_qa_markdown("药理", res, clean=False)
    q1_md = md_full.split("## 第 2 题")[0]
    assert "**答案**：B" not in q1_md and "**答案：B**" in q1_md
    assert "**答案**：A" in md_full

    # DOCX 导出：第 1 题只有正文里的 **答案：B**，无多余「答案：」前缀段落
    docx_bytes = render_qa_docx("药理", res, clean=True)
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        doc_xml = ET.fromstring(zf.read("word/document.xml"))
    paras = ["".join(el.itertext()) for el in doc_xml.iter(f"{_W_NS}p")]
    q1_end = next(idx for idx, p in enumerate(paras) if p.startswith("第 2 题"))
    q1_start = next(idx for idx, p in enumerate(paras) if p.startswith("第 1 题"))
    q1_paras = paras[q1_start:q1_end]
    assert sum(1 for p in q1_paras if "答案：B" in p) == 1
    assert any(p == "答案：A" for p in paras[q1_end:])

    # Web 渲染：第 1 题卡片不重复渲染 <p class="qa-choice">，第 2 题保留
    client = TestClient(create_app(m1_env.cfg), base_url="http://127.0.0.1")
    html = client.get(f"/courses/{cid}/qa?thread=1").text
    card1 = html.split(f'id="qa-t{tid}-q1"')[1].split("</article>")[0]
    card2 = html.split(f'id="qa-t{tid}-q2"')[1].split("</article>")[0]
    assert 'class="qa-choice"' not in card1 and "答案：B" in card1
    assert '<p class="qa-choice">答案：A</p>' in card2



