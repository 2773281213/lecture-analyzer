"""交给 AI 整理：交接包、出处核对、入库、拉起 harness、CodexHost 接入、网页入口。

假的 claude / agy / codexhost 都是临时目录里的小脚本，不启动真实程序、不开窗口、不连真实服务。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from lecture_analyzer import desktop
from lecture_analyzer.asr.base import Segment
from lecture_analyzer.config import load_config
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.handoff import codexhost, importer, runners, service, shelf
from lecture_analyzer.handoff.check import (
    JudgeCache, check_document, hard_tokens, missing_tokens, parse_explained, report_lines, verified_quotes,
)
from lecture_analyzer.handoff.document import Cite, annotated_markdown, clean_markdown, parse_document, parse_marks
from lecture_analyzer.handoff.package import META_FILE, build_package, package_dir, read_meta
from lecture_analyzer.handoff.sources import CourseSources, exam_talk
from lecture_analyzer.handoff.store import ABANDONED, IMPORTED, WAITING, HandoffStore
from lecture_analyzer.job_handlers import run_job
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.library import CheckedSignal, Library, LibraryError, PageRef
from lecture_analyzer.library_schema import MIGRATIONS, SCHEMA_VERSION
from lecture_analyzer.llm.base import HarnessChannel, LLMProvider, ModelUnavailableError, QuotaExhaustedError, Usage
from lecture_analyzer.materials import MaterialStore
from lecture_analyzer.pipeline.organize import delete_course
from lecture_analyzer.prompts import load_prompt
from lecture_analyzer.schemas import LectureNotes, PageDigest, Signal
from lecture_analyzer.web import create_app

from .conftest import dialog, make_profile

windows_only = pytest.mark.skipif(os.name != "nt", reason="只在 Windows 上打开窗口和运行 .cmd")

SENTENCES = [
    "上节课讲了受体。",
    "今天讲阿司匹林的剂量。",
    "아스피린은 75 mg 미만에서 항혈소판 작용을 합니다。",
    "三百毫克到六百毫克是解热镇痛。",
    "이 문제는 시험에 똑같이 낼게요. 답은 이야기 안 해요.",
    "大剂量用来抗炎，每天三到四克。",
    "下课。",
]
GOOD = """# 药理学考前资料
## 一、论述题（考 1 题，备 1 个）
### ★ 阿司匹林的剂量分段 [[H1]]
- 小剂量：低于 75 mg 时抗血小板。 [[L3 S3]]
- 中剂量：300–600 mg 解热镇痛。 [[L3 S4; M{m} P1]]
"""


@pytest.fixture
def env(example_config: Path, tmp_path: Path, monkeypatch):
    """一门课：第 3 讲 7 句转写（中韩混合）、1 份 2 页课件、1 条强考试提示。书库和交接包的路径都带空格、中文和全角括号。"""
    cache = tmp_path / "本机 缓存（测试）"
    cache.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(cache))
    home = tmp_path / "我的 书库"
    home.mkdir()
    config = home / "config.toml"
    config.write_bytes(example_config.read_bytes())
    monkeypatch.setattr(importer, "check_judges", lambda *args: [])
    monkeypatch.setattr(service, "harness_channel", lambda cfg, kind: SimpleNamespace(model="cfg-model"))
    cfg = load_config(config)
    with Library(cfg.data_dir / "lecture.db") as library:
        course = library.add_course("药理学（上）", CourseSettings(subject="药理学"))
        library.update_course(course.id, slides="none", exam_plan="skipped")
        lecture = library.add_lecture(course, 3, [tmp_path / "a.wav"], title="量效关系")
        library.replace_segments(lecture.id, [Segment(i * 10_000, i * 10_000 + 9_000, text)
                                              for i, text in enumerate(SENTENCES)])
        signals = [
            Signal(type="exam_hint", knowledge_point="阿司匹林", strength=3, quote="이 문제는 시험에 똑같이 낼게요",
                   meaning="这道题考试会出一样的", segment_ids=[5], slide_pages=[]),
            Signal(type="emphasis", knowledge_point="阿司匹林", strength=2, quote="大剂量用来抗炎", meaning="",
                   segment_ids=[6], slide_pages=[]),
        ]
        library.save_notes(lecture.id, LectureNotes.model_validate({
            "title": "量效关系", "outline": [], "examples": [], "homework": [],
            "knowledge_points": [{"name": "阿司匹林", "summary_md": "剂量分段", "slide_pages": [],
                                  "segment_ids": [2, 3, 4, 5, 6], "minutes": 1.0}],
            "signals": [signal.model_dump() for signal in signals]}), "fake", "fake")
        library.replace_signals(lecture.id, [CheckedSignal(s, True, "window", s.segment_ids) for s in signals])
        material = MaterialStore(library).add(course, "slides", "第1章 课件", "第1章.pdf")
        library.replace_pages("material", material.id, [
            PageDigest(page_no=1, title="剂量", content_md="解热镇痛：300~600 mg", terms=[]),
            PageDigest(page_no=2, title="公式", content_md="滴度为 $10^{-6}$，HBV 与 T2 噬菌体", terms=[]),
        ])
    return SimpleNamespace(cfg=cfg, config=config, course_id=course.id, lecture_id=lecture.id, m=material.id,
                           good=GOOD.format(m=material.id), tmp=tmp_path)


CHECK_JUDGES = importer.check_judges  # 夹具会换掉它，留一份真的


def _agy_channel() -> HarnessChannel:
    return HarnessChannel(name="agy", harness="antigravity", model="gemini-4-neon")


def _library(env) -> Library:
    return Library(env.cfg.data_dir / "lecture.db")


def _export(env, **params) -> tuple[int, Path]:
    """只导出、不拉起窗口。"""
    with _library(env) as library:
        handoff = service.hand_off(env.cfg, library, library.course_by_id(env.course_id), params=params, launch=False)
    return handoff.id, Path(handoff.package_dir)


def _export_for(env, harness: str) -> tuple[int, Path]:
    with _library(env) as library:
        handoff = service.hand_off(env.cfg, library, library.course_by_id(env.course_id), harness=harness,
                                   launch=False)
    return handoff.id, Path(handoff.package_dir)


class Judge(LLMProvider):
    """假的核对模型：按 rules 里的关键词给结论，默认「有依据」并抄出处第一句。

    考试提示、标题、「考法：」、搜到的地方另有几套问题，默认都答没有问题；hint_rules 等按关键词改。
    """

    def __init__(self, rules: dict[str, dict] | None = None, error: Exception | None = None, *,
                 hint_rules: dict[str, dict] | None = None, title_rules: dict[str, dict] | None = None,
                 claim_rules: dict[str, dict] | None = None, search_rules: dict[str, dict] | None = None) -> None:
        super().__init__(make_profile(model="judge"))
        self.rules, self.error, self.batches = rules or {}, error, []
        self.asked = {"提示": (hint_rules or {}, []), "标题": (title_rules or {}, []),
                      "考点": (claim_rules or {}, []), "说法": (search_rules or {}, [])}

    @property
    def hint_batches(self) -> list[str]:
        return self.asked["提示"][1]

    @property
    def title_batches(self) -> list[str]:
        return self.asked["标题"][1]

    @property
    def claim_batches(self) -> list[str]:
        return self.asked["考点"][1]

    @property
    def search_batches(self) -> list[str]:
        return self.asked["说法"][1]

    def _answer(self, label: str, text: str) -> str:
        rules, batches = self.asked[label]
        batches.append(text)
        answers = []
        for block in re.split(rf"(?m)^## {label} (?=\d+$)", text)[1:]:
            number = int(block.split("\n", 1)[0])
            answer = {"id": number, "problem": "", **{
                "提示": {"topic": "老师说的那件事", "answered": True, "missed": []}, "标题": {"ok": True},
                "考点": {"topic": "老师说的那件事", "ok": True}, "说法": {"told": []}}[label]}
            for word, change in rules.items():
                if word in block:
                    answer.update(change)
            answers.append(answer)
        return json.dumps({"verdicts": answers}, ensure_ascii=False)

    def _complete(self, parts, *, system, schema, effort, max_tokens):
        if self.error is not None:
            raise self.error
        text = parts[0].text
        for label in self.asked:
            if text.startswith(f"## {label} "):
                return self._answer(label, text), Usage(input_tokens=10, output_tokens=5)
        self.batches.append(text)
        verdicts = []
        for block in re.split(r"(?m)^## 资料 ", text)[1:]:
            number = int(block.split("\n", 1)[0])
            excerpt = block.split("出处原文：\n", 1)[1].strip()
            first = next(line for line in excerpt.split("\n") if not line.startswith("【出处："))
            verdict = {"id": number, "verdict": "supported", "evidence": [first], "problem": ""}
            for word, change in self.rules.items():
                if word in block.split("出处原文：")[0]:
                    verdict.update(change)
            verdicts.append(verdict)
        return json.dumps({"verdicts": verdicts}, ensure_ascii=False), Usage(input_tokens=10, output_tokens=5)


def _check(env, content: str, provider=None, **kwargs):
    with _library(env) as library:
        sources = CourseSources(library, library.course_by_id(env.course_id))
        return check_document(content, sources, sources.hints(),
                              judges=[lambda: provider] if provider is not None else [], **kwargs)


def _check_with_factory(env, content: str, create):
    with _library(env) as library:
        sources = CourseSources(library, library.course_by_id(env.course_id))
        return check_document(content, sources, sources.hints(), judges=[create])


def _kinds(report) -> list[str]:
    return [issue.kind for issue in report.issues]


# ---------- 成品格式 ----------


def test_marks_accept_common_spellings_and_report_unknown_ones():
    cites, hints, bad = parse_marks("内容 [[L3 S120-S135; M16 P12，P14]] [[H7]] [[l3:s4~9]] [[第3讲]]")
    assert cites == [Cite("L", 3, 120, 135), Cite("M", 16, 12, 12), Cite("M", 16, 14, 14), Cite("L", 3, 4, 9)]
    assert hints == [7] and bad == ["第3讲"]


def test_only_content_lines_need_a_source():
    text = ("# 标题\n\n### 考点 [[H1]]\n**题目：**\n- 内容一 [[L1 S1]]\n  - 内容二\n老师未公布答案\n"
            "| 项 | 值 |\n| --- | --- |\n| 甲 | 乙 |\n---\n")
    entries = parse_document(text)
    assert [(e.kind, e.text) for e in entries] == [
        ("heading", "标题"), ("heading", "考点"), ("note", "**题目：**"), ("item", "内容一"), ("item", "内容二"),
        ("note", "老师未公布答案"), ("item", "| 项 | 值 |"), ("item", "| 甲 | 乙 |")]
    assert entries[1].hints == [1] and entries[3].heading == "考点" and entries[3].line == 5


def test_status_note_cannot_smuggle_an_answer():
    entries = parse_document("# 题\n- 老师未公布答案，但根据现象可以推出该剂量的作用机制与代谢途径\n")
    assert entries[1].kind == "item"  # 夹带了内容，照样要出处


def test_clean_version_has_no_marks_and_checked_version_lists_them():
    text = "# 标题\n- 内容 [[L1 S1]]\n| 甲 | 乙 [[L1 S2]] |\n"
    assert clean_markdown(text) == "# 标题\n- 内容\n| 甲 | 乙 |\n"
    checked = annotated_markdown(text, lambda e: [f"出处：{c.label}" for c in e.cites], ["> 概况"])
    assert "[[" not in checked and "> 概况" in checked
    assert "- 内容\n  > 出处：L1 S1" in checked and "| 甲 | 乙（出处：L1 S2） |" in checked


# ---------- 数字与缩写 ----------


@pytest.mark.parametrize(("text", "excerpt", "missing"), [
    ("低于 75 mg，³²P 标记，1957 年", "칠십오… 75 mg, 32P 표지, 一九五七 年", []),
    ("解热镇痛 300–600 mg", "三百毫克到六百毫克 mg", []),
    ("滴度 10⁻⁶", "滴度为 $10^{-6}$", []),
    ("共 6 类", "여섯 가지가 있습니다", []),
    ("HBV 有 3 种颗粒", "B형 간염 바이러스 입자", ["3", "HBV"]),
    ("85% 在沉淀", "百分之七十五", ["85"]),
    ("Hershey 实验", "Hershy 实验", []),  # 拼写差一个字母按听写误差放过
])
def test_missing_tokens_ignore_notation_differences(text, excerpt, missing):
    assert missing_tokens(text, excerpt) == missing


def test_hard_tokens_keep_alphanumeric_names_whole():
    assert hard_tokens("T2 噬菌体与 E6、p53，共 12 个") == (["12"], ["T2", "E6", "p53"])


def test_verified_quotes_reject_fabricated_evidence():
    excerpt = "[S3] 아스피린은 75 mg 미만에서 항혈소판 작용을 합니다。\n[S4] 三百毫克"
    assert verified_quotes(["아스피린은 75 mg 미만에서", "모델이 지어낸 문장입니다 정말로"], excerpt) == ["아스피린은 75 mg 미만에서"]


# ---------- 核对 ----------


def test_good_document_passes_and_covers_the_exam_hint(env):
    judge = Judge()
    report = _check(env, env.good, judge)
    assert report.passed and report.items == 2 and report.no_basis == 0 and report.judge == "judge"
    assert [status.state for status in report.required] == ["covered"]
    assert report.evidence and "低于 75 mg" in judge.batches[0] and "아스피린" in judge.batches[0]


def test_source_problems_block_import(env):
    text = (f"# 标题\n- 没标出处的话\n- 讲次不存在 [[L9 S1]]\n- 句号越界 [[L3 S6-S99]]\n"
            f"- 页号不存在 [[M{env.m} P7]]\n- 写法不对 [[第三讲]]\n- 正常 [[L3 S5; H1]]\n")
    report = _check(env, text, Judge())
    assert _kinds(report) == ["no_cite", "bad_cite", "bad_cite", "bad_cite", "bad_cite"]
    assert not report.passed and report.no_basis == 5
    joined = "\n".join(report_lines(report))
    assert "没有第 9 讲" in joined and "第 3 讲只有 S1–S7" in joined and "第 2 行" in joined


def test_too_wide_source_is_rejected(env):
    with _library(env) as library:
        library.replace_segments(env.lecture_id, [Segment(i, i + 1, "话") for i in range(200)])
    report = _check(env, "# 标题\n- 什么都算有出处 [[L3 S1-S150]]\n", Judge())
    assert "wide_cite" in _kinds(report)


def test_semantic_verdicts_and_unverifiable_evidence(env):
    judge = Judge({
        "抗炎": {"verdict": "partial", "problem": "「每天三次」没有依据"},
        "外部知识": {"verdict": "unsupported", "evidence": [], "problem": "原文没有讲"},
        "相反": {"verdict": "conflict", "problem": "原文是 75"},
        "编的依据": {"evidence": ["原文里根本没有的一句话"]},
    })
    text = ("# 标题\n- 抗炎每天三次 [[L3 S6]]\n- 外部知识 [[L3 S7]]\n- 相反 [[L3 S3]]\n- 编的依据 [[L3 S1]]\n"
            "- 正常 [[L3 S5; H1]]\n")
    report = _check(env, text, judge)
    assert [(i.kind, i.line) for i in report.issues] == [("partial", 2), ("unsupported", 3), ("conflict", 4),
                                                         ("evidence", 5)]
    assert len(judge.batches) == 2  # 只有依据核不上的那条复查了一遍
    assert report.no_basis == 4


def test_missing_number_is_passed_to_the_judge_and_only_hints(env):
    judge = Judge()
    report = _check(env, "# 标题\n- 剂量是 999 mg [[L3 S3-S5; H1]]\n", judge)
    assert "请特别核对：999" in judge.batches[0]
    assert _kinds(report) == ["tokens"] and report.passed


def test_judge_cache_only_rechecks_changed_lines(env, tmp_path):
    path = tmp_path / "cache.json"
    first = Judge()
    _check(env, env.good, first, cache=JudgeCache(path))
    second = Judge()
    _check(env, env.good + "- 大剂量抗炎 [[L3 S6]]\n", second, cache=JudgeCache(path))
    assert len(second.batches) == 1 and second.batches[0].count("## 资料 ") == 1


def test_no_judge_or_quota_error_never_counts_as_passed(env):
    assert set(_kinds(_check(env, env.good))) == {"unchecked"}
    report = _check(env, env.good, Judge(error=QuotaExhaustedError("额度用尽")))
    assert not report.passed and "额度用尽" in report.judge_error and "额度用尽" in "\n".join(report_lines(report))


def test_exam_hint_states(env):
    with _library(env) as library:
        library.replace_segments(env.lecture_id, [Segment(i, i + 1, text) for i, text in enumerate(
            SENTENCES + ["无关的话"] * 400)])
    missing = _check(env, "# 标题\n- 大剂量抗炎 [[L3 S300]]\n", Judge())
    assert [s.state for s in missing.required] == ["missing"] and "hint_missing" in _kinds(missing)
    far = _check(env, "# 标题\n### 考点 [[H1]]\n- 大剂量抗炎 [[L3 S300]]\n", Judge())
    assert [s.state for s in far.required] == ["covered"] and far.passed  # 离得远近不当结论，由模型看内容判断
    explained = _check(env, "# 标题\n- 大剂量抗炎 [[L3 S300]]\n", Judge(),
                       explained=parse_explained("- H1：只说了考试安排，不是知识点\n"))
    assert explained.passed and explained.hints[0].note == "只说了考试安排，不是知识点"


def test_exam_hints_say_which_topic_they_went_into(env):
    def headings(text: str) -> tuple[str, list[str]]:
        status = _check(env, "# 标题\n" + text, Judge()).hints[0]
        return status.state, status.headings

    with _library(env) as library:
        library.replace_segments(env.lecture_id, [Segment(i, i + 1, text) for i, text in enumerate(
            SENTENCES + ["无关的话"] * 400)])
    # 标在考点标题上、内容在小标题下：写考点的名字；另一处碰巧引用了同一段，不算
    nested = "### ★ 剂量 [[H1]]\n#### 小剂量\n- 低剂量 [[L3 S3]]\n### 其他\n- 会考 [[L3 S5]]\n"
    assert headings(nested) == ("covered", ["★ 剂量"])
    assert headings("### 剂量\n- 会考 [[L3 S5]]\n### 抗炎\n- 会考 [[L3 S4-S6]]\n") == ("missing", [])  # 没标编号的不算
    assert headings("### 剂量\n- 大剂量抗炎 [[L3 S300; H1]]\n") == ("covered", ["剂量"])
    bare = _check(env, "- 会考 [[L3 S5; H1]]\n", Judge()).hints[0]
    assert (bare.state, bare.headings) == ("covered", ["（没有标题的部分）"])  # 前面没有标题也不能误报成没有覆盖


# ---------- 交接包 ----------


def test_package_is_readable_and_self_contained(env):
    handoff_id, root = _export(env, question_types="论述题 1 道", requirements="分条写")
    task = (root / "任务.md").read_text(encoding="utf-8")
    assert "论述题 1 道" in task and "分条写" in task and "老师未公布答案" in task and "不联网" in task
    assert "./入库.cmd --check" in task and "{{" not in task
    assert "题数的 2 到 3 倍" in task and "3 到 6 条" in task and "不要用代码围栏" in task  # 篇幅和写法的默认要求
    assert "用中文写明老师说了什么、为什么没收" in task
    chunk = next((root / "讲课转写").rglob("*.md"))
    assert chunk.name == "S0001-S0007_00h00m-00h01m.md"
    assert "[S5][00:40] 이 문제는 시험에 똑같이 낼게요" in chunk.read_text(encoding="utf-8")
    pages = next((root / "课件").rglob("*.md")).read_text(encoding="utf-8")
    assert f"## M{env.m} P2" in pages
    said = (root / "老师原话.md").read_text(encoding="utf-8")
    assert "H1 · 强度 3 · 第 3 讲 00:40（S5）" in said and "必须回应" in said and "[S4]" in said
    stressed = (root / "老师强调的内容.md").read_text(encoding="utf-8")
    assert "大剂量用来抗炎" in stressed and "[S5]" in stressed and "[S7]" in stressed and "[S4]" not in stressed  # 前后各一句
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert not (root / "参考_已有总复习").exists() and "已有总复习" not in readme + task  # 旧总复习会误导，不放进来
    assert not list(root.rglob("*.db")) and read_meta(root)["handoff_id"] == handoff_id


def test_notes_are_only_an_index(env):
    with _library(env) as library:
        library.save_notes(env.lecture_id, LectureNotes.model_validate({
            "title": "量效关系", "outline": [], "signals": [], "homework": ["思考：为什么大剂量抗炎"],
            "examples": [{"title": "剂量换算例题", "problem_md": "题目正文", "solution_md": "解答正文", "segment_ids": [4],
                          "slide_pages": []}],
            "knowledge_points": [{"name": "阿司匹林", "slide_pages": [2, 9], "segment_ids": [2, 3, 6], "minutes": 1.0,
                                  "summary_md": "- **剂量分段**：分三段；课外扩展内容\n- 第二条正文"}]}), "fake", "fake",
            pages=[PageRef(env.m, 2), PageRef(env.m, 1)])
    _, root = _export(env)
    index = next((root / "笔记").glob("*.md")).read_text(encoding="utf-8")
    assert f"- 阿司匹林｜剂量分段：分三段｜S2–S6；M{env.m} P1" in index  # 笔记里的第 2 页换成真实页号
    assert "- 剂量换算例题｜S4" in index and "- 思考：为什么大剂量抗炎" in index and "只用来定位" in index
    assert not any(word in index for word in ("课外扩展", "第二条正文", "题目正文", "解答正文"))


def test_slide_pages_point_to_their_images_only_when_present(env):
    from lecture_analyzer.pipeline.ingest import material_dir

    with _library(env) as library:
        library.conn.execute("UPDATE material SET page_count = 2 WHERE id = ?", (env.m,))
        library.conn.commit()
    image = material_dir(env.cfg.data_dir, env.m) / "pages" / "1.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"png")
    _, root = _export(env)
    first, second = next((root / "课件").rglob("*.md")).read_text(encoding="utf-8").split(f"## M{env.m} P2")
    assert f"原图：{image.resolve()}" in first and "原图：" not in second


# ---------- 从转写里直接找考试提示 ----------


@pytest.mark.parametrize(("text", "level"), [
    ("서술형 주관식 문제를 한 문제 낼게요.", "direct"),
    ("시험에 나올 거예요.", "direct"),
    ("이 내용은 시험에도 자주 나올지 몰라요.", "direct"),
    ("这是期末考试必考的一个重点。", "direct"),
    ("课件里最后两章是不考的。", "direct"),
    ("我又不考试，只是顺手整理一下。", "mention"),  # 「不考试」不是「不考」
    ("这一点我们不考虑。", ""),
    ("임상 시험 단계에서 확인합니다.", ""),  # 临床试验，不是考试
    ("시험관에서 배양한다.", ""),
    ("임상 시험 내용은 기말 시험에 낼게요", "direct"),  # 同一句里另有明确的考试说法
    ("이것은 꼭 기억하세요.", "emphasis"),
    ("大家一定要记住这个步骤", "emphasis"),
    ("大家好好复习。", "mention"),
    ("绿茶不发酵。", ""),
])
def test_exam_talk_levels(text, level):
    assert exam_talk(text) == level


def _with_sentences(env, sentences: dict[int, str], total: int = 120) -> list:
    with _library(env) as library:
        library.replace_segments(env.lecture_id, [Segment(n * 1000, n * 1000 + 900, sentences.get(n, "普通内容"))
                                                  for n in range(1, total + 1)])
        return CourseSources(library, library.course_by_id(env.course_id)).hints()


def test_must_answer_hints_are_old_signals_plus_scanned_ones(env):
    hints = _with_sentences(env, {5: SENTENCES[4], 12: "期末会出一道论述题", 40: "시험에 나올 거예요.", 80: "一定要记住这个"})
    must = [hint for hint in hints if hint.strong]
    # 旧信号在第 5 句，相距 15 句以内的扫描命中并进来；第 40 句是旧信号漏掉的
    assert [(hint.number, hint.type, hint.start, hint.end) for hint in must] == [(1, "exam_hint", 5, 12), (2, "scan", 40, 40)]
    assert "论述题" in must[0].quote and must[0].meaning == "这道题考试会出一样的"
    assert must[0].quote.count("똑같이 낼게요") == 1  # 旧信号的原话就在扫描到的那一句里，不写两遍
    stressed = [hint for hint in hints if hint.type == "scan_emphasis"]
    assert [hint.start for hint in stressed] == [80] and not stressed[0].strong  # 强调只展示，不强制


def test_scanned_hint_must_be_answered_before_import(env):
    _with_sentences(env, {5: SENTENCES[4], 100: "시험에 나올 거예요."})
    text = "# 标题\n### 考点 [[H1]]\n- 内容 [[L3 S5]]\n"
    report = _check(env, text, Judge())
    assert [status.state for status in report.required] == ["covered", "missing"] and not report.passed
    explained = _check(env, text, Judge(), explained={2: "说的不是这门课的考试"})
    assert explained.passed


def test_long_transcripts_are_split(env):
    with _library(env) as library:
        library.replace_segments(env.lecture_id, [Segment(i * 1000, i * 1000 + 900, "话") for i in range(650)])
    _, root = _export(env)
    names = sorted(path.name.split("_")[0] for path in (root / "讲课转写").rglob("*.md"))
    assert names == ["S0001-S0300", "S0301-S0600", "S0601-S0650"]


def test_empty_course_is_refused_and_leaves_no_record(env):
    with _library(env) as library:
        empty = library.add_course("空课", CourseSettings(subject=""))
        with pytest.raises(LibraryError, match="还没有转写"):
            service.hand_off(env.cfg, library, empty, launch=False)
        assert HandoffStore(library).list(empty) == []


# ---------- 入库 ----------


def _import(env, root: Path, content: str | None, judge: Judge | None = None, **kwargs):
    if content is not None:
        (root / "成品.md").write_text(content, encoding="utf-8")
    return importer.run_import(env.cfg, root, judges=[lambda: judge or Judge()], **kwargs)


def test_import_pass_fail_force_and_versions(env):
    handoff_id, root = _export(env)
    with pytest.raises(LibraryError, match="还没有 成品.md"):
        _import(env, root, None)
    bad = env.good + "- 没标出处\n"
    failed = _import(env, root, bad)
    assert failed.result is None and not failed.report.passed
    assert importer.last_report(env.cfg.data_dir, handoff_id)["passed"] is False
    with _library(env) as library:
        assert HandoffStore(library).get(handoff_id).state == WAITING
    forced = _import(env, root, bad, force=True).result
    assert forced.version == 1 and forced.forced and forced.check["no_basis"] == 1
    checked = _import(env, root, env.good, check_only=True)
    assert checked.report.passed and checked.result is None
    good = _import(env, root, env.good).result
    assert good.version == 2 and not good.forced and good.title == "药理学考前资料"
    with _library(env) as library:
        store = HandoffStore(library)
        assert [r.version for r in store.results(library.course_by_id(env.course_id))] == [2, 1]
        assert store.get(handoff_id).state == IMPORTED
        assert library.notes(env.lecture_id).title == "量效关系"  # 笔记没有被动过
        usage = library.conn.execute("SELECT COUNT(*) FROM llm_call WHERE step = 'handoff_check'").fetchone()[0]
        assert usage > 0


def test_import_warns_when_library_changed_after_export(env):
    _, root = _export(env)
    with _library(env) as library:
        library.replace_segments(env.lecture_id, [Segment(i, i + 1, text) for i, text in enumerate(SENTENCES + ["新"])])
    assert "stale" in _kinds(_import(env, root, env.good).report)


def test_abandoned_handoff_cannot_import(env):
    handoff_id, root = _export(env)
    with _library(env) as library:
        service.abandon(library, HandoffStore(library).get(handoff_id))
        assert HandoffStore(library).get(handoff_id).state == ABANDONED
    with pytest.raises(LibraryError, match="已在课程书架里放弃"):
        _import(env, root, env.good)


def test_checked_version_shows_sources_and_failures(env):
    _, root = _export(env)
    result = _import(env, root, env.good + "- 没标出处\n", force=True).result
    with _library(env) as library:
        text = importer.checked_markdown(result, CourseSources(library, library.course_by_id(env.course_id)))
    assert "出处：第 3 讲 00:20（S3）" in text and "「第1章 课件」第 1 页" in text and "课内原文：「" in text
    assert "未通过核对（没有出处）" in text and "1 条找不到课内依据" in text
    assert "S3" not in importer.final_markdown(result)


@windows_only
def test_import_command_runs_from_a_path_with_spaces_and_chinese(env, monkeypatch):
    """真的运行 入库.cmd：交接包、书库路径都带空格和中文，参数原样传进去，退出码和输出都对。"""
    # Python 也放在带空格和中文的路径下（用目录联接指到正在用的虚拟环境，相当于装在那里）
    linked = env.tmp / "程序 目录" / "venv"
    linked.parent.mkdir()
    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(linked), sys.prefix], check=True, capture_output=True)
    monkeypatch.setattr(sys, "executable", str(linked / "Scripts" / "pythonw.exe"))
    _, root = _export(env)
    assert " " in str(env.config) and "药理学（上）" in str(root)
    assert (root / ".python-path").read_text(encoding="utf-8").strip() == str(linked / "Scripts" / "python.exe")
    (root / "成品.md").write_text(env.good, encoding="utf-8")

    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["cmd.exe", "/d", "/c", str(root / "入库.cmd"), "--no-model-check", "--no-open", *args],
                              cwd=env.tmp, capture_output=True, check=False)

    failed, forced = run(), run("--force")
    out = failed.stdout.decode("utf-8", errors="replace")
    assert failed.returncode == 2 and not failed.stderr, out + failed.stderr.decode("utf-8", errors="replace")
    assert "没有入库" in out and "没做语义核对" in out
    assert forced.returncode == 0 and "已入库：《药理学考前资料》第 1 版" in forced.stdout.decode("utf-8")
    linked.rmdir()  # 只删联接，不动真正的虚拟环境


# ---------- 直接打开窗口 ----------

RECORDER = """import json, os, sys
from pathlib import Path
if sys.argv[2:4] in (["auth", "status"], ["login", "--status"]):  # 查登录状态：不算启动
    print(os.environ.get("FAKE_LOGIN_TEXT", ""))
    sys.exit(int(os.environ.get("FAKE_LOGIN_CODE", "0")))
Path(sys.argv[1]).write_text(json.dumps({"args": sys.argv[2:], "cwd": os.getcwd(), "env": dict(os.environ)}), encoding="utf-8")
"""


@pytest.fixture
def fake_cli(tmp_path: Path, monkeypatch):
    """假的 claude / agy：放在带空格和中文的目录里，把收到的参数、工作目录、环境记下来。"""
    folder = tmp_path / "假 程序"
    folder.mkdir()
    (folder / "record.py").write_text(RECORDER, encoding="utf-8")
    log = tmp_path / "launched.json"
    for name in ("claude", "agy"):
        (folder / f"{name}.cmd").write_text(
            f'@chcp 65001 >nul\r\n@"{sys.executable}" "%~dp0record.py" "{log}" %*\r\n', encoding="utf-8")
    monkeypatch.setattr(runners, "resolve_harness_command", lambda kind, command: runners.ResolvedCommand(
        path := folder / f"{'claude' if kind == 'claude-code' else 'agy'}.cmd", (str(path),), True))

    commands: list[str] = []

    def quiet_console(command: str, cwd: Path, environment) -> None:
        """与真实打开时同一条命令行，只是不开窗口、运行完就退出。"""
        commands.append(command)
        subprocess.run(command.replace(" /k ", " /c ", 1), cwd=cwd, env=dict(environment), check=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)

    monkeypatch.setattr(runners, "open_console", quiet_console)

    def seen() -> dict:
        return json.loads(log.read_text(encoding="utf-8"))

    seen.commands = commands
    return seen


@windows_only
def test_native_claude_window_gets_folder_prompt_and_no_web_tools(env, fake_cli, monkeypatch):
    monkeypatch.setenv("CODEXHOST_THREAD_ID", "parent")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "outer")
    with _library(env) as library:
        handoff = service.hand_off(env.cfg, library, library.course_by_id(env.course_id),
                                   params={"model": "opus", "effort": "high"})
    seen = fake_cli()
    args = seen["args"]
    assert Path(seen["cwd"]) == Path(handoff.package_dir) and "药理学（上）" in seen["cwd"]
    assert args[-1] == runners.OPENING and args[args.index("--session-id") + 1] == handoff.session["session_id"]
    assert args[args.index("--disallowedTools") + 1] == "WebFetch,WebSearch"
    assert "Bash(./入库.cmd:*)" in args[args.index("--allowedTools") + 1]
    assert args[args.index("--model") + 1] == "opus" and args[args.index("--effort") + 1] == "high"
    names = {name.upper() for name in seen["env"]}
    assert not names & {"CODEXHOST_THREAD_ID", "CLAUDE_CODE_SESSION_ID", "NO_COLOR", "TERM"}


@windows_only
def test_native_agy_window_is_trusted_offline_and_starts_by_itself(env, fake_cli):
    with _library(env) as library:
        handoff = service.hand_off(env.cfg, library, library.course_by_id(env.course_id), harness="antigravity",
                                   params={"effort": "high"})
    settings = Path(handoff.package_dir) / ".agy-session.json"
    assert fake_cli()["args"] == ["--mode", "accept-edits", "--model", "cfg-model", "--effort", "high",
                                  "--settings", str(settings), "--prompt-interactive", runners.OPENING]
    command = fake_cli.commands[-1]
    assert command.startswith('cmd.exe /d /s /k "chcp 65001 >nul & "') and "信任" not in command  # 不再提示信任
    saved = json.loads(settings.read_text(encoding="utf-8"))
    assert saved["trustedWorkspaces"] == [str(Path(handoff.package_dir).resolve())]
    assert " " in saved["trustedWorkspaces"][0] and "（" in saved["trustedWorkspaces"][0]
    assert saved["enableTerminalSandbox"] is False and saved["toolPermission"] == "always-proceed"
    assert "read_url(*)" in saved["permissions"]["deny"] and r"\b(curl|wget" in saved["permissions"]["deny"][-1]


@windows_only
def test_agy_web_search_hook_answers_deny(env, monkeypatch):
    """用拉起窗口时的环境，真的在 .agents 目录里运行拦截脚本：输出必须是能解析的「拒绝」。"""
    monkeypatch.setenv("NoDefaultCurrentDirectoryInExePath", "1")  # 从 Claude Code 会话里启动书架时会带着它
    _, root = _export(env)
    hook = json.loads((root / ".agents" / "hooks.json").read_text(encoding="utf-8"))["offline-guard"]["PreToolUse"][0]
    assert re.fullmatch(hook["matcher"], "search_web") and re.fullmatch(hook["matcher"], "browser_click")
    done = subprocess.run(["cmd.exe", "/d", "/c", hook["hooks"][0]["command"]], cwd=root / ".agents",
                          env=runners.window_env(Path(sys.executable)), capture_output=True, check=True)
    assert json.loads(done.stdout.decode("ascii"))["decision"] == "deny"


@windows_only
def test_claude_window_still_shows_the_trust_hint(env, fake_cli):
    with _library(env) as library:
        service.hand_off(env.cfg, library, library.course_by_id(env.course_id))
    assert f"echo {runners.TRUST_HINT} & " in fake_cli.commands[-1]


@windows_only
@pytest.mark.parametrize(("harness", "text", "code", "advice"), [
    ("claude-code", '{"loggedIn": false}', "1", "claude auth login"),
    ("antigravity", "Not signed in.", "1", "agy login"),
])
def test_signed_out_is_reported_before_exporting(env, fake_cli, monkeypatch, harness, text, code, advice):
    monkeypatch.setenv("FAKE_LOGIN_TEXT", text)
    monkeypatch.setenv("FAKE_LOGIN_CODE", code)
    with _library(env) as library:
        course = library.course_by_id(env.course_id)
        with pytest.raises(runners.RunnerError, match=advice):
            service.hand_off(env.cfg, library, course, harness=harness)
        assert HandoffStore(library).list(course) == [] and fake_cli.commands == []


@windows_only
@pytest.mark.parametrize(("harness", "text", "code"), [
    ("claude-code", "error: unknown command 'status'", "1"),  # 旧版没有这个命令
    ("claude-code", '{"loggedIn": true}', "0"),
    ("antigravity", "crash", "3"),
])
def test_failed_login_check_does_not_block(env, fake_cli, monkeypatch, harness, text, code):
    monkeypatch.setenv("FAKE_LOGIN_TEXT", text)
    monkeypatch.setenv("FAKE_LOGIN_CODE", code)
    with _library(env) as library:
        service.hand_off(env.cfg, library, library.course_by_id(env.course_id), harness=harness)
    assert len(fake_cli.commands) == 1


def test_login_check_timeout_does_not_block(monkeypatch, tmp_path):
    def stuck(*args, **kwargs):
        raise subprocess.TimeoutExpired("claude", 10)

    monkeypatch.setattr(runners, "run_cli_process", stuck)
    resolved = runners.ResolvedCommand(tmp_path / "claude.exe", ("claude.exe",))
    assert runners.signed_out(resolved, "claude-code") is False


@windows_only
def test_reopen_continues_the_same_conversation(env, fake_cli, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    with _library(env) as library:
        store = HandoffStore(library)
        handoff = service.hand_off(env.cfg, library, library.course_by_id(env.course_id))
        fresh = service.reopen(library, handoff)  # 第一轮之前窗口就关了：重新开始，换新的会话编号
        assert "--session-id" in fake_cli()["args"] and fresh.session != handoff.session
        saved = tmp_path / "claude" / "projects" / "x" / f"{fresh.session['session_id']}.jsonl"
        saved.parent.mkdir(parents=True)
        saved.write_text("{}", encoding="utf-8")
        service.reopen(library, store.get(handoff.id))
        assert fake_cli()["args"][-2:] == ["--resume", fresh.session["session_id"]]


def test_missing_cli_gives_advice_and_leaves_no_record(env, monkeypatch):
    monkeypatch.setattr(runners, "resolve_harness_command", lambda kind, command: None)
    with _library(env) as library:
        course = library.course_by_id(env.course_id)
        with pytest.raises(runners.RunnerError, match="请先安装"):
            service.hand_off(env.cfg, library, course)
        assert HandoffStore(library).list(course) == []


def test_command_line_rejects_unsafe_values(env):
    request = runners.LaunchRequest(Path("."), "t", "claude-code", model='opus" & del')
    with pytest.raises(runners.RunnerError, match="不允许的字符"):
        runners.claude_arguments(request, "x", resume=False, message="")


# ---------- CodexHost ----------

FAKE_CODEXHOST = r'''
import json, os, sys
from pathlib import Path
state = Path(os.environ["FAKE_CH"])
data = json.loads(state.read_text(encoding="utf-8"))
args = sys.argv[1:]
task = None
for flag in ("--task-file", "--message-file"):
    if flag in args:
        task = Path(args[args.index(flag) + 1]).read_text(encoding="utf-8")
data.setdefault("calls", []).append({"args": args, "task": task,
    "inherited": sorted(k for k in os.environ if k.startswith("CODEXHOST_"))})
state.write_text(json.dumps(data), encoding="utf-8")
if args[:1] == ["status"]:
    print("Host: " + data.get("host", "running") + "; version 0.56.1\nWeb: running; version 0.56.1; http://127.0.0.1:4400/\nAutostart: off")
    sys.exit(0)
reply = data["replies"].get(" ".join(args[:2]))
if reply is None or "error" in reply:
    sys.stderr.write(json.dumps(reply or {"error": {"code": "UNKNOWN", "message": "?"}}, ensure_ascii=False))
    sys.exit(1)
sys.stdout.buffer.write(json.dumps(reply, ensure_ascii=False).encode("utf-8"))
'''


@pytest.fixture
def fake_codexhost(tmp_path: Path, monkeypatch):
    folder = tmp_path / "Codex 主机"
    folder.mkdir()
    (folder / "fake.py").write_text(FAKE_CODEXHOST, encoding="utf-8")
    cli = folder / "codexhost.cmd"
    cli.write_text(f'@"{sys.executable}" -X utf8 "%~dp0fake.py" %*\r\n', encoding="utf-8")
    state = tmp_path / "codexhost.json"
    monkeypatch.setenv("FAKE_CH", str(state))
    monkeypatch.setenv("CODEXHOST_CLI_PATH", str(cli))
    monkeypatch.setenv("CODEXHOST_THREAD_ID", "outer-thread")
    monkeypatch.setenv("CODEXHOST_RUNTIME_TOKEN", "secret")
    opened: list[str] = []
    monkeypatch.setattr(codexhost, "open_link", opened.append)

    def replies(**changes):
        base = {"harness list": {"harnesses": ["claude-code", "grok"]},
                "delegate start": {"threadId": "t-1", "status": "running"}, "thread send": {"accepted": True},
                "thread cancel": {"cancelled": True}}
        host = changes.pop("host", "running")
        base.update({key.replace("_", " "): value for key, value in changes.items()})
        state.write_text(json.dumps({"replies": base, "host": host}), encoding="utf-8")

    replies()
    environ = {name: os.environ[name] for name in (
        "FAKE_CH", "CODEXHOST_CLI_PATH", "CODEXHOST_THREAD_ID", "CODEXHOST_RUNTIME_TOKEN", "APPDATA", "LOCALAPPDATA")}
    return SimpleNamespace(replies=replies, opened=opened, environ=environ,
                           calls=lambda: [
                               call for call in json.loads(state.read_text(encoding="utf-8")).get("calls", [])
                               if call["args"][:1] != ["status"]])


def _codexhost_handoff(env, **params):
    with _library(env) as library:
        return service.hand_off(env.cfg, library, library.course_by_id(env.course_id), runner="codexhost",
                                harness="grok", params=params)


@windows_only
def test_codexhost_start_acts_as_an_external_client(env, fake_codexhost):
    handoff = _codexhost_handoff(env, model="grok-4", effort="effort=high")
    call = fake_codexhost.calls()[0]
    args = call["args"]
    assert args[:4] == ["delegate", "start", "--harness", "grok"]
    assert args[args.index("--cwd") + 1] == handoff.package_dir and "--thinking=effort=high" in args
    assert args[args.index("--model") + 1] == "grok-4" and call["task"].strip() == runners.OPENING
    assert not {"CODEXHOST_THREAD_ID", "CODEXHOST_RUNTIME_TOKEN", "CODEXHOST_CLI_PATH"} & set(call["inherited"])  # 不带继承来的身份
    assert handoff.session == {"thread_id": "t-1", "link": "codex://threads/t-1"}
    assert fake_codexhost.opened == ["codex://threads/t-1"]


def _status(env, handoff):
    with _library(env) as library:
        return service.status(library, handoff)


@windows_only
def test_codexhost_completed_without_product_is_not_success(env, fake_codexhost):
    handoff = _codexhost_handoff(env)
    fake_codexhost.replies(thread_read={"status": "completed", "pendingQuestions": [],
                                        "result": {"availability": "available", "text": "You've hit your limit"}})
    info = _status(env, handoff)
    assert info.state == runners.STOPPED and not info.product
    assert "不算完成" in info.message and "You've hit your limit" in info.message
    (Path(handoff.package_dir) / "成品.md").write_text(env.good, encoding="utf-8")
    assert "成品文件已经写出来了" in _status(env, handoff).message


@windows_only
def test_codexhost_questions_running_and_unreachable(env, fake_codexhost):
    handoff = _codexhost_handoff(env)
    fake_codexhost.replies(thread_read={"status": "running", "pendingQuestions": [
        {"interactionId": "q", "kind": "requestUserInput", "request": {"questions": [{"question": "选哪种题型？"}]}}]})
    info = _status(env, handoff)
    assert info.state == runners.NEEDS_INPUT and info.questions == ["选哪种题型？"]
    fake_codexhost.replies(thread_read={"status": "running", "pendingQuestions": [], "progress": [{"text": "在读第 3 讲"}]})
    assert "在读第 3 讲" in _status(env, handoff).message
    fake_codexhost.replies(thread_read={"error": {"code": "RUNTIME_UNREACHABLE", "message": "x"}})
    info = _status(env, handoff)
    assert info.state == runners.UNKNOWN and "请先打开 CodexHost" in info.message and info.link


@windows_only
def test_codexhost_follow_up_busy_and_cancel(env, fake_codexhost):
    handoff = _codexhost_handoff(env)
    with _library(env) as library:
        service.reopen(library, handoff, "把第 2 点写短一些")
        assert fake_codexhost.calls()[-1]["task"].strip() == "把第 2 点写短一些"
        fake_codexhost.replies(thread_send={"error": {"code": "THREAD_BUSY", "message": "busy"}})
        with pytest.raises(runners.RunnerError, match="没有送出去"):
            service.reopen(library, handoff, "再改一下")
        assert service.abandon(library, handoff) == ""
    assert fake_codexhost.calls()[-1]["args"][:3] == ["thread", "cancel", "t-1"]


@windows_only
def test_codexhost_models_come_from_inspect(env, fake_codexhost):
    fake_codexhost.replies(harness_inspect={"harnessId": "grok", "inspection": {"status": "ready", "catalog": {
        "models": [{"ref": {"id": "g4"}, "label": "Grok", "resolvedModelLabel": "grok-4",
                    "supportedThinkingOptionIds": ["low"]}],
        "thinkingOptions": [{"id": "low", "label": "Low"}]}}})
    assert codexhost.list_harnesses() == ["claude-code", "grok"]
    assert codexhost.inspect_harness("grok") == {
        "ready": True, "message": "", "models": [{"id": "g4", "label": "Grok（grok-4）", "thinking": ["low"]}],
        "thinking": [{"id": "low", "label": "Low"}]}
    fake_codexhost.replies(harness_inspect={"inspection": {"status": "unavailable"}}, harness_list={"harnesses": []})
    assert "现在不可用" in codexhost.inspect_harness("grok")["message"]
    with pytest.raises(runners.RunnerError, match="没有可用的 harness"):
        codexhost.list_harnesses()


def test_codexhost_cli_lookup_order_and_missing_advice(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEXHOST_CLI_PATH", raising=False)
    monkeypatch.setattr(codexhost.shutil, "which", lambda name: None)
    with pytest.raises(runners.RunnerError, match="直接打开窗口"):
        codexhost.list_harnesses()
    saved = tmp_path / "codexhost.exe"
    saved.write_bytes(b"")
    codexhost.save_cli_path(f'"{saved}"')
    assert codexhost.find_cli() == saved
    preferred = tmp_path / "other.exe"
    preferred.write_bytes(b"")
    monkeypatch.setenv("CODEXHOST_CLI_PATH", str(preferred))
    assert codexhost.find_cli() == preferred


# ---------- 拉起书架 ----------


@windows_only
def test_result_opens_in_running_shelf_or_starts_it(tmp_path, monkeypatch):
    mine, other = tmp_path / "书库 data", tmp_path / "别的书库"
    calls: list[str] = []
    monkeypatch.setattr(shelf, "focus_window", lambda: calls.append("focus"))
    monkeypatch.setattr(shelf, "start_shelf", lambda config, url: calls.append(f"start {url}"))
    state = {"running": False, "library": None}
    monkeypatch.setattr(shelf, "shelf_running", lambda: state["running"])
    monkeypatch.setattr(shelf, "running_library", lambda: state["library"])
    config = tmp_path / "config.toml"

    assert shelf.open_result(config, mine, "/handoffs/results/1") == shelf.STARTED
    state.update(running=True, library=mine)
    assert shelf.open_result(config, mine, "/handoffs/results/2") == shelf.OPENED
    assert desktop.take_open_request(mine) == "/handoffs/results/2" and desktop.take_open_request(mine) == ""
    for library in (other, None):  # 开着别的书库、旧版程序：不切换、不留字条
        state["library"] = library
        assert shelf.open_result(config, mine, "/handoffs/results/3") == shelf.OTHER_LIBRARY
    assert desktop.take_open_request(mine) == ""
    assert calls == ["start /handoffs/results/1", "focus"]


@windows_only
def test_shelf_start_command_keeps_config_path_and_page(tmp_path, monkeypatch):
    seen: list = []
    monkeypatch.setattr(shelf, "spawn_detached", lambda command, **kwargs: seen.append((command, kwargs)))
    config = tmp_path / "我的 书库" / "config.toml"
    shelf.start_shelf(config, "/handoffs/results/5")
    command, options = seen[0]
    assert command[-5:] == ["desktop", "--config", str(config), "--open", "/handoffs/results/5"]
    assert options["cwd"] == config.parent


def test_open_request_ignores_other_libraries_old_notes_and_external_urls(tmp_path, monkeypatch):
    mine = tmp_path / "a"
    desktop.write_open_request(tmp_path / "b", "/x")
    assert desktop.take_open_request(mine) == ""
    desktop.write_open_request(mine, "//evil.example/x")
    assert desktop.take_open_request(mine) == ""
    desktop.write_open_request(mine, "/x")
    later = time.time() + desktop.OPEN_REQUEST_MAX_AGE + 1
    monkeypatch.setattr(desktop.time, "time", lambda: later)
    assert desktop.take_open_request(mine) == ""


def test_running_window_follows_the_request(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop, "OPEN_REQUEST_SECONDS", 0.01)
    app = desktop.DesktopApp()
    loaded: list[str] = []

    def load(url: str) -> None:
        loaded.append(url)
        app._closed.set()

    app.window = SimpleNamespace(load_url=load)
    app.server = SimpleNamespace(url="http://127.0.0.1:5/", app=SimpleNamespace(
        state=SimpleNamespace(cfg=SimpleNamespace(data_dir=tmp_path))))
    desktop.write_open_request(tmp_path, "/handoffs/results/9")
    app._follow_open_requests()
    assert loaded == ["http://127.0.0.1:5/handoffs/results/9"]


# ---------- 网页 ----------


class StubRunner:
    def __init__(self) -> None:
        self.started, self.resumed, self.cancelled = [], [], []

    def preflight(self, harness):
        pass

    def start(self, request):
        self.started.append(request)
        return {"session_id": "s"}

    def resume(self, request, session, message=""):
        self.resumed.append(message)
        return session

    def status(self, request, session):
        return runners.RunnerStatus(runners.WAITING, "等待")

    def cancel(self, session):
        self.cancelled.append(session)


@pytest.fixture
def client(env, monkeypatch):
    stub = StubRunner()
    monkeypatch.setattr(service, "create_runner", lambda kind: stub)
    client = TestClient(create_app(env.cfg), base_url="http://127.0.0.1", follow_redirects=False)
    client.stub = stub
    return client


def _post(client, url, **fields):
    return client.post(url, data={"csrf": client.app.state.csrf_token, **fields})


def test_web_flow_from_handing_off_to_deleting_the_result(env, client, monkeypatch):
    review = f"/courses/{env.course_id}/review"
    more = client.get(review).text.split('id="flap-more"', 1)[1]
    assert f'href="{review}?mode=ai#change"' in more and "让 AI 整理一份" in more
    assert "让 AI 整理一份</h2>" in client.get(f"{review}?mode=ai").text
    response = _post(client, f"/courses/{env.course_id}/handoffs", runner="native", harness="claude-code",
                     question_types="论述题 1 道", requirements="分条写")
    assert response.status_code == 303 and response.headers["location"] == f"{review}?mode=ai"
    request = client.stub.started[0]
    assert request.harness == "claude-code" and "论述题 1 道" in (request.package / "任务.md").read_text(encoding="utf-8")
    assert "正在 Claude Code 里写这份资料，" in client.get(review).text
    page = client.get(f"{review}?mode=ai").text
    assert "Claude Code 正在写</h2>" in page and "重新打开窗口" in page and "默认选中的是退出" in page
    assert "核对，存进书架" not in page  # 还没有成品
    with _library(env) as library:
        handoff = HandoffStore(library).list(library.course_by_id(env.course_id))[0]
    assert _post(client, f"/handoffs/{handoff.id}/import").status_code == 400  # 还没有成品
    assert _post(client, f"/handoffs/{handoff.id}/reopen").status_code == 303 and client.stub.resumed == [""]

    root = Path(handoff.package_dir)
    (root / "成品.md").write_text(env.good + "- 没标出处\n", encoding="utf-8")
    monkeypatch.setattr(importer, "check_judges", lambda *args: [Judge])
    submitted: list[int] = []
    monkeypatch.setattr(client.app.state.jobs, "submit", submitted.append)
    _post(client, f"/handoffs/{handoff.id}/import")
    run_job(env.cfg, env.cfg.data_dir / "lecture.db", submitted[-1])
    with _library(env) as library:
        assert JobStore(library).get(submitted[-1]).result["url"] == f"/handoffs/{handoff.id}/check"
    listing = client.get(f"/handoffs/{handoff.id}/check").text
    assert "有 1 条没通过核对，还没存进书架" in listing and "没标出处" in listing and "直接存进书架" in dialog(listing, "force")
    assert "回到 Claude Code 改这 1 条" in listing and "阿司匹林的剂量分段" in listing  # 没入库也能看到正文
    _post(client, f"/handoffs/{handoff.id}/import", force="1")
    run_job(env.cfg, env.cfg.data_dir / "lecture.db", submitted[-1])
    with _library(env) as library:
        url = JobStore(library).get(submitted[-1]).result["url"]
    page = client.get(url).text
    assert "有 1 条没通过核对。" in page and "是按你的要求存的" in dialog(page, "checked") and "阿司匹林的剂量分段" in page and "[[" not in page
    word = client.get(f"{url}/docx")
    assert word.status_code == 200 and word.content[:2] == b"PK"
    assert "[[" not in client.get(f"{url}/markdown").text
    assert "出处：第 3 讲" in client.get(f"{url}/markdown?checked=1").text
    assert "有 1 条没通过核对" in client.get(review).text
    assert _post(client, f"{url}/delete").status_code == 303 and client.get(url).status_code == 404


def _panel(page: str) -> str:
    """让 AI 整理一份的整页：没交成时，原因和填过的都还在这里。"""
    return page.split('<form class="panel"', 1)[1].split("</form>", 1)[0]


def test_web_abandon_and_validation(env, client):
    base = f"/courses/{env.course_id}/handoffs"
    assert _post(client, base, runner="other").status_code == 400
    assert "直接打开窗口不支持「grok」" in _panel(_post(client, base, runner="native", harness="grok").text)
    assert client.post(base, data={"runner": "native"}).status_code == 403  # 没带令牌
    _post(client, base, runner="native", harness="claude-code")
    with _library(env) as library:
        handoff = HandoffStore(library).list(library.course_by_id(env.course_id))[0]
    _post(client, f"/handoffs/{handoff.id}/abandon")
    assert client.stub.cancelled == [{"session_id": "s"}]
    assert "还没存进书架" not in client.get(f"/courses/{env.course_id}/review").text


def test_web_reports_codexhost_problems_without_breaking_the_page(env, client, monkeypatch):
    monkeypatch.delenv("CODEXHOST_CLI_PATH", raising=False)
    monkeypatch.setattr(codexhost.shutil, "which", lambda name: None)
    response = client.get("/api/codexhost/harnesses")
    assert response.status_code == 503 and response.json()["need_path"] is True
    assert client.get(f"/courses/{env.course_id}/review").status_code == 200


# ---------- 重复交接、换工具接着做、未公布答案 ----------


@windows_only
def test_codexhost_not_running_is_reported_before_exporting(env, fake_codexhost):
    fake_codexhost.replies(host="stopped")
    with pytest.raises(runners.RunnerError, match="没有在运行"):
        _codexhost_handoff(env)
    assert fake_codexhost.calls() == []


def test_second_handoff_asks_first(env, client):
    base = f"/courses/{env.course_id}/handoffs"
    _post(client, base, runner="native", harness="claude-code")
    asked = _post(client, base, runner="native", harness="claude-code", requirements="分条写 & 短一些")
    assert asked.status_code == 200 and "继续上次的" in dialog(asked.text, "handoff") and "另做一份" in asked.text
    assert "分条写 &amp; 短一些</textarea>" in asked.text and "data-open-now" in asked.text and 'name="new" value="1"' in asked.text
    assert len(client.stub.started) == 1
    _post(client, base, runner="native", harness="claude-code", requirements="分条写 & 短一些", new="1")
    assert len(client.stub.started) == 2
    with _library(env) as library, pytest.raises(service.AlreadyWaiting, match="--new"):
        service.hand_off(env.cfg, library, library.course_by_id(env.course_id), launch=False)


@windows_only
def test_switching_tools_keeps_the_folder_and_the_history(env, fake_cli):
    with _library(env) as library:
        store = HandoffStore(library)
        handoff = service.hand_off(env.cfg, library, library.course_by_id(env.course_id))
        root = Path(handoff.package_dir)
        first = _import(env, root, env.good).result
        (root / "草稿.md").write_text("做到一半", encoding="utf-8")
        moved = service.switch(env.cfg, library, store.get(handoff.id), runner="native", harness="antigravity")
        seen = fake_cli()
        assert Path(seen["cwd"]) == root and seen["args"][-1] == runners.TAKE_OVER and "已有的 成品.md" in seen["args"][-1]
        assert (root / "草稿.md").is_file() and moved.harness == "antigravity" and moved.state == WAITING
        second = _import(env, root, env.good).result
        assert (second.version, second.harness) == (2, "antigravity")
        assert store.result(first.id).harness == "claude-code"  # 旧版本仍记着当时是谁整理的


def test_failed_switch_changes_nothing(env, client, monkeypatch):
    _post(client, f"/courses/{env.course_id}/handoffs", runner="native", harness="claude-code")
    monkeypatch.setattr(client.stub, "preflight", lambda harness: (_ for _ in ()).throw(runners.RunnerError("没有登录")))
    said = dialog(_post(client, "/handoffs/1/switch", runner="native", harness="antigravity").text, "switch")
    assert "没有登录" in said and "data-open-now" in said  # 在弹框里说，不跳出错页
    with _library(env) as library:
        assert HandoffStore(library).get(1).harness == "claude-code"


def test_unanswered_question_is_marked_for_the_user(env, client):
    _, root = _export(env)
    text = env.good + "## 老师预告的题（未公布答案）\n### 剂量题\n- 题目：考试会出一样的 [[L3 S5]]\n老师未公布答案\n"
    result = _import(env, root, text).result
    assert result.check["unanswered"] == ["剂量题"]
    page = client.get(f"/handoffs/results/{result.id}").text
    assert '<div class="no-answer">' in page and "不是漏写" in page
    said = dialog(page, "checked")
    assert "<h3>老师没有公布答案，要自己准备</h3><p>剂量题</p>" in said
    # 是给人看说明的：没有实心按钮，打开时焦点停在小窗自己身上，一按回车不会打开别的软件
    assert "btn go" not in said and 'tabindex="-1" autofocus' in said.split(">", 1)[0]
    assert "答案要自己准备" in client.get(f"/handoffs/results/{result.id}/markdown?checked=1").text
    judge_prompt = load_prompt("handoff_check")
    assert "没有公布答案的题" in judge_prompt and "判 unsupported" in judge_prompt


def test_result_page_explains_korean_only_hints_in_chinese(env, client):
    """扫描到的提示只有韩文原话：页面写出写进了哪个考点；没收录的写整理的 AI 用中文说明的话。"""
    _with_sentences(env, {5: SENTENCES[4], 40: "시험에 나올 거예요.", 80: "기말고사 범위예요."})
    _, root = _export(env)
    text = "# 标题\n### ★ 剂量分段 [[H1]]\n- 内容 [[L3 S5]]\n### 给药途径 [[H2]]\n- 内容 [[L3 S41]]\n"
    (root / "未收录提示.md").write_text("H3：老师说了期末的范围；只是考试安排，不是知识点\n", encoding="utf-8")
    result = _import(env, root, text).result
    assert [(hint["state"], hint["headings"]) for hint in result.check["hints"] if hint["strong"]] == [
        ("covered", ["★ 剂量分段"]), ("covered", ["给药途径"]), ("explained", [])]
    page = client.get(f"/handoffs/results/{result.id}").text
    said = dialog(page, "checked")
    assert re.search(r"写进去了</span>.*?시험에 나올 거예요\..*?写在：<a[^>]*>给药途径</a>", said)
    assert re.search(r"没有收</span>.*?老师说了期末的范围；只是考试安排，不是知识点", said)
    old = {**result.check, "hints": [{key: value for key, value in hint.items() if key in (
        "state", "note", "number", "quote", "meaning", "when", "point")}
                                     for hint in result.check["hints"]]}  # 以前入库的没有记这么多
    with _library(env) as library:
        library.conn.execute("UPDATE handoff_result SET check_json = ? WHERE id = ?", (json.dumps(old), result.id))
        library.conn.commit()
    assert client.get(f"/handoffs/results/{result.id}").status_code == 200


# ---------- 数据库升级、删除课程 ----------


def test_old_library_upgrades_and_keeps_data(tmp_path):
    path = tmp_path / "lecture.db"
    conn = sqlite3.connect(path)
    for version in range(1, 7):
        conn.executescript(MIGRATIONS[version])
    conn.execute("INSERT INTO course (id, name, subject, teaching, note_language, created_at)"
                 " VALUES (1, '旧课', '', 'zh', 'zh', '2026-01-01')")
    conn.commit()
    conn.close()
    with Library(path) as library:
        assert library.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        course = library.course("旧课")
        assert HandoffStore(library).list(course) == [] and HandoffStore(library).results(course) == []
    assert (tmp_path / "lecture.db.bak-v6").is_file()


def test_deleting_course_removes_packages(env):
    handoff_id, root = _export(env)
    with _library(env) as library:
        course = library.course_by_id(env.course_id)
        assert root == package_dir(env.cfg.data_dir, course, handoff_id) and (root / META_FILE).is_file()
        delete_course(library, env.cfg.data_dir, course)
    assert not root.exists()


def test_rebuilding_package_replaces_old_files(env):
    handoff_id, root = _export(env)
    (root / "草稿.md").write_text("x", encoding="utf-8")
    with _library(env) as library:
        build_package(library, env.cfg.data_dir, library.course_by_id(env.course_id), handoff_id, config=env.config)
    assert not (root / "草稿.md").exists() and (root / "任务.md").is_file()


# ---------- 回归：续接对话、拉起窗口、公式块、分层提示与核对模型 ----------


def _agy_history(tmp_path: Path, monkeypatch, handoff, conversation: str) -> None:
    """假的 agy 对话索引：记着这个交接包最近一次对话的编号。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    cache = tmp_path / ".gemini" / "antigravity-cli" / "cache" / "last_conversations.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({handoff.package_dir: conversation}), encoding="utf-8")


@windows_only
def test_bug1_reopening_agy_continues_the_conversation_and_keeps_the_message(env, fake_cli, monkeypatch, tmp_path):
    conversation = "11111111-2222-4333-8444-555555555555"
    with _library(env) as library:
        handoff = service.hand_off(env.cfg, library, library.course_by_id(env.course_id), harness="antigravity")
        _agy_history(tmp_path, monkeypatch, handoff, "")
        service.reopen(library, handoff, "把第 2 点写短")  # 第一轮之前就关了窗口：重新开始，意见不能丢
        args = fake_cli()["args"]
        assert "--conversation" not in args and "--continue" not in args
        assert args[-2] == "--prompt-interactive" and args[-1].startswith(runners.OPENING) and "把第 2 点写短" in args[-1]
        _agy_history(tmp_path, monkeypatch, handoff, conversation)
        service.reopen(library, HandoffStore(library).get(handoff.id), "把第 3 点写短")
    args = fake_cli()["args"]
    assert args[args.index("--conversation") + 1] == conversation
    assert args[-2:] == ["--prompt-interactive", "把第 3 点写短"]


@windows_only
def test_bug2_codexhost_window_opens_even_if_links_are_not_registered(env, fake_codexhost, monkeypatch):
    monkeypatch.undo()  # 换掉夹具里的 open_link 替身，走真正的打开逻辑
    for name, value in fake_codexhost.environ.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(codexhost, "link_registered", lambda: False, raising=False)
    launched: list = []
    monkeypatch.setattr(codexhost, "spawn_detached", lambda command, **kwargs: launched.append((command, kwargs)),
                        raising=False)

    def no_program(link: str) -> None:
        raise OSError("没有关联的程序")

    monkeypatch.setattr(codexhost.os, "startfile", no_program)
    handoff = _codexhost_handoff(env)
    assert launched and launched[0][0][-1] == "app" and "CODEXHOST_THREAD_ID" not in launched[0][1]["env"]
    fake_codexhost.replies(thread_read={"status": "running", "pendingQuestions": []})
    assert _status(env, handoff).web == "http://127.0.0.1:4400/"


@windows_only
def test_bug3_claude_window_carries_the_rules_itself(env, fake_cli):
    with _library(env) as library:
        handoff = service.hand_off(env.cfg, library, library.course_by_id(env.course_id))
    args = fake_cli()["args"]
    assert "--safe-mode" in args  # 不加载 CLAUDE.md，所以硬性要求要另外带上
    rules = args[args.index("--append-system-prompt") + 1]
    assert "课件" in rules and "不联网" in rules and "老师未公布答案" in rules
    local = json.loads((Path(handoff.package_dir) / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
    assert "Bash(./入库.cmd *)" in local["permissions"]["allow"] and "WebSearch" in local["permissions"]["deny"]


def test_bug4_formula_and_code_blocks_count_as_one_item():
    text = ("# 标题\n- 滴度按下式计算：\n$$\nOTR = k_L a (C^* - C_L)\n$$ [[L1 S2]]\n"
            "- 引导行自己有出处 [[L1 S3]]\n```\na[[0]] = 1\n\n第二行\n```\n"
            "$$x = 1$$\n[[L1 S4]]\n- 之后照常 [[L1 S5]]\n")
    items = [(e.line, e.text, [c.label for c in e.cites]) for e in parse_document(text) if e.kind == "item"]
    assert items == [
        (2, "滴度按下式计算：", ["L1 S2"]),  # 引导行跟着公式的出处核对
        (3, "OTR = k_L a (C^* - C_L)", ["L1 S2"]),
        (6, "引导行自己有出处", ["L1 S3"]),
        (7, "a[[0]] = 1\n第二行", ["L1 S3"]),
        (12, "x = 1", ["L1 S4"]),
        (14, "之后照常", ["L1 S5"]),
    ]
    clean = clean_markdown(text)
    assert "a[[0]] = 1" in clean and "[[L1" not in clean and clean.count("$$") == 4


def test_bug4_unclosed_block_cannot_hide_the_rest_of_the_document(env):
    report = _check(env, "# 标题 [[H1]]\n- 正常 [[L3 S5]]\n$$\nx = 1\n- 没有出处的内容\n", Judge())
    assert "format" in _kinds(report) and "没有结束" in "".join(issue.detail for issue in report.issues)


def test_bug5_subheadings_inherit_the_hint_of_their_parent(env):
    with _library(env) as library:
        library.replace_segments(env.lecture_id, [Segment(i, i + 1, text) for i, text in enumerate(
            SENTENCES + ["无关的话"] * 400)])
    text = ("# 标题\n### 考点 [[H1]]\n#### 现象\n- 小剂量 [[L3 S60]]\n#### 说明\n- 中剂量 [[L3 S61]]\n"
            "### 别的考点\n- 无关 [[L3 S300]]\n")
    judge = Judge()
    assert [s.state for s in _check(env, text, judge).required] == ["covered"]
    written = judge.hint_batches[0].split("资料里标了这条提示的地方写的是：")[1]
    assert "小剂量" in written and "中剂量" in written and "无关" not in written  # 同级标题的内容不算


def test_bug6_agy_check_uses_a_cheap_model_and_falls_back(env, monkeypatch):
    monkeypatch.setattr(importer, "harness_channel", lambda cfg, kind: _agy_channel())
    created: list[str] = []

    def create(target):
        created.append(target.model)
        judge = Judge(error=ModelUnavailableError("型号不可用") if target.model == "gemini-4-hydrogen" else None)
        judge.profile = make_profile(model=target.model)
        return judge

    monkeypatch.setattr(importer, "create_provider", create)
    monkeypatch.setattr(importer, "check_judges", CHECK_JUDGES)
    _, root = _export_for(env, "antigravity")
    (root / "成品.md").write_text(env.good, encoding="utf-8")
    report = importer.run_import(env.cfg, root, check_only=True).report
    assert created[0] == "gemini-4-hydrogen" and created[-1] == "gemini-4-neon"
    assert report.passed and report.judge == "gemini-4-neon"


def test_bug6_every_checking_thread_has_its_own_connection(env, monkeypatch):
    from lecture_analyzer.handoff import check as check_module

    monkeypatch.setattr(check_module, "BATCH_ITEMS", 1)
    used: dict[int, set[int]] = {}

    class Slow(Judge):
        def _complete(self, parts, **kwargs):
            used.setdefault(id(self), set()).add(threading.get_ident())
            time.sleep(0.05)
            return super()._complete(parts, **kwargs)

    keep: list[Slow] = []  # 留住引用，避免 id 被复用

    def create() -> Slow:
        keep.append(Slow())
        return keep[-1]

    text = "# 标题 [[H1]]\n" + "".join(f"- 第 {i} 条 [[L3 S5]]\n" for i in range(8))
    report = _check_with_factory(env, text, create)
    assert "unchecked" not in _kinds(report)
    assert len(used) > 1 and all(len(threads) == 1 for threads in used.values())


def test_bug6_wrong_checker_name_is_reported_before_handing_off(env):
    with _library(env) as library:
        course = library.course_by_id(env.course_id)
        with pytest.raises(LibraryError, match="没有这个档案"):
            service.hand_off(env.cfg, library, course, params={"checker": "没有这个档案"}, launch=False)
        assert HandoffStore(library).list(course) == []
