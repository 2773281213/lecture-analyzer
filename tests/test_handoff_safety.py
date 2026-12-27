"""交给 AI 整理：核对、防漏查与联网拦截安全测试。"""

from __future__ import annotations

import io
import json
import multiprocessing
import os
import re
import sqlite3
import subprocess
import zipfile
from pathlib import Path

import pytest

from lecture_analyzer.asr.base import Segment
from lecture_analyzer.cli_handoff import export_result
from lecture_analyzer.handoff import check as check_module
from lecture_analyzer.handoff import codexhost, importer, runners, service
from lecture_analyzer.handoff.check import JudgeCache, check_document, missing_tokens, parse_explained, report_lines
from lecture_analyzer.handoff.document import clean_markdown, parse_document
from lecture_analyzer.handoff.package import (
    AGY_SETTINGS, META_FILE, cache_path, hints_path, package_dir, read_meta, report_path,
)
from lecture_analyzer.handoff.sources import CourseSources, exam_talk
from lecture_analyzer.handoff.store import ABANDONED, IMPORTED, HandoffStore
from lecture_analyzer.library import CheckedSignal, Library, LibraryError
from lecture_analyzer.library_schema import MIGRATIONS, SCHEMA_VERSION
from lecture_analyzer.llm.base import LLMError, QuotaExhaustedError
from lecture_analyzer.pipeline.organize import delete_course
from lecture_analyzer.prompts import load_prompt
from lecture_analyzer.schemas import Signal

from .conftest import dialog, make_profile
from .test_handoff import (  # noqa: F401 —— env、client、fake_codexhost 是夹具
    SENTENCES, Judge, _check, _codexhost_handoff, _export, _import, _kinds, _library, _post, _with_sentences, client, env,
    fake_codexhost, windows_only,
)

EXTENDED, CLASSIC = "两种药物联合给药后，效应如何变化", "经典量效实验证明低剂量具有抗血小板作用"


def _states(report) -> list[str]:
    return [status.state for status in report.hints if status.hint.strong]


def _add_lecture(env, seq: int, title: str, sentences: list[str], signals: list[Signal] = ()) -> int:
    with _library(env) as library:
        lecture = library.add_lecture(library.course_by_id(env.course_id), seq, [env.tmp / f"{seq}.wav"], title=title)
        library.replace_segments(lecture.id, [Segment(n * 1000, n * 1000 + 900, text)
                                              for n, text in enumerate(sentences)])
        library.replace_signals(lecture.id, [CheckedSignal(s, True, "window", s.segment_ids) for s in signals])
    return lecture.id


def _signal(kind: str, strength: int, quote: str, ids: list[int], meaning: str = "") -> Signal:
    return Signal(type=kind, knowledge_point="", strength=strength, quote=quote, meaning=meaning, segment_ids=ids,
                  slide_pages=[])


def _hints(env) -> list:
    with _library(env) as library:
        return CourseSources(library, library.course_by_id(env.course_id)).hints()


# ---------- 1. 提示有没有写到，由模型看内容判断 ----------


def test_citing_the_same_passage_without_the_mark_is_not_an_answer(env):
    judge = Judge()
    report = _check(env, "# 标题\n### 剂量\n- 别的内容 [[L3 S1-S7]]\n", judge)
    assert _states(report) == ["missing"] and not report.passed and not judge.hint_batches
    detail = next(issue.detail for issue in report.issues if issue.kind == "hint_missing")
    assert "「剂量」" in detail and "可能相关" in detail and "[[H1]]" in detail


def test_unmarked_suggestion_comes_from_the_same_lecture_only(env):
    """改坏过：不比较第几讲。"""
    _add_lecture(env, 4, "别的讲", ["普通内容"] * 10)
    report = _check(env, "# 标题\n### 别的讲的考点\n- 内容 [[L4 S5]]\n", Judge())
    assert _states(report) == ["missing"]
    assert "别的讲的考点" not in "".join(issue.detail for issue in report.issues)


def test_marked_topic_about_something_else_blocks_the_import(env):
    """防止相近实验互相冒充：编号标在经典实验上，出处也在附近，但老师说会考的是延伸实验。"""
    _with_sentences(env, {90: CLASSIC, 98: EXTENDED, 100: "이 실험은 시험에 그대로 낼게요", 5: "普通内容"})
    judge = Judge(hint_rules={CLASSIC: {"answered": False, "topic": "联合给药的延伸实验", "problem": "写的是经典实验"}})
    _, root = _export(env)
    number = next(hint.number for hint in _hints(env) if hint.strong and hint.start == 100)
    outcome = _import(env, root, f"# 标题\n### 剂量基础 [[H{number}]]\n- {CLASSIC} [[L3 S90]]\n"
                                 f"### 考点 [[H{3 - number}]]\n- 内容 [[L3 S5]]\n", judge)
    assert outcome.result is None and "hint_wrong" in _kinds(outcome.report)
    asked = judge.hint_batches[0]
    assert "이 실험은 시험에 그대로 낼게요" in asked and EXTENDED in asked and CLASSIC in asked  # 原话、前后文、写的内容
    text = "\n".join(report_lines(outcome.report))
    assert "联合给药的延伸实验" in text and "写的是经典实验" in text


def test_merged_hint_needs_every_sentence_answered(env):
    _with_sentences(env, {5: "半衰期计算期末出论述题", 17: "代谢通路出简答题"})
    hint = next(hint for hint in _hints(env) if hint.strong)
    assert (hint.start, hint.end) == (5, 17) and [said.start for said in hint.said][-1] == 17
    second = len(hint.said)
    judge = Judge(hint_rules={"半衰期": {"answered": True, "missed": [second]}})
    report = _check(env, "# 标题\n### 半衰期计算 [[H1]]\n- 半衰期计算 [[L3 S5]]\n", judge)
    assert "(1) " in judge.hint_batches[0] and f"({second}) " in judge.hint_batches[0]
    assert _states(report) == ["wrong"] and not report.passed
    assert "代谢通路出简答题" in next(issue.detail for issue in report.issues if issue.kind == "hint_wrong")


def test_marks_on_the_document_title_do_not_count(env):
    judge = Judge()
    report = _check(env, "# 标题 [[H1]]\n- 会考 [[L3 S5]]\n", judge)
    assert _states(report) == ["missing"] and not report.passed and not judge.hint_batches


def test_without_the_model_nothing_is_called_written(env, client):
    report = _check(env, env.good)
    assert _states(report) == ["unjudged"] and not report.passed
    _, root = _export(env)
    (root / "成品.md").write_text(env.good, encoding="utf-8")
    result = importer.run_import(env.cfg, root, judges=[], force=True).result
    page = client.get(f"/handoffs/results/{result.id}").text
    assert "没核对</span>" in dialog(page, "checked") and "写进去了" not in page


def test_running_out_of_quota_on_the_hints_is_not_a_pass(env):
    class NoHints(Judge):
        def _complete(self, parts, **kwargs):
            if parts[0].text.startswith("## 提示 "):
                raise QuotaExhaustedError("额度用尽")
            return super()._complete(parts, **kwargs)

    report = _check(env, env.good, NoHints())
    assert _states(report) == ["unjudged"] and not report.passed and "额度用尽" in report.judge_error


def test_all_hints_go_into_one_request_and_are_cached(env, tmp_path):
    _with_sentences(env, {5: SENTENCES[4], 60: "시험에 나올 거예요.", 100: "这个会考"})
    text = "# 标题\n### 甲 [[H1]]\n- 甲内容 [[L3 S5]]\n### 乙 [[H2]]\n- 乙内容 [[L3 S60]]\n### 丙 [[H3]]\n- 丙内容 [[L3 S99]]\n"
    path = tmp_path / "cache.json"
    first, second = Judge(), Judge()
    assert _check(env, text, first, cache=JudgeCache(path)).passed
    assert len(first.hint_batches) == 1 and first.hint_batches[0].count("## 提示 ") == 3
    _check(env, text.replace("乙内容", "乙的新内容"), second, cache=JudgeCache(path))
    assert len(second.hint_batches) == 1 and second.hint_batches[0].count("## 提示 ") == 1  # 只重问改过的那条


def test_old_signal_without_a_position_must_be_answered_too(env):
    with _library(env) as library:
        library.replace_signals(env.lecture_id, [CheckedSignal(_signal("exam_hint", 3, "期末考这个图", []), True, "", [])])
    hints = _hints(env)
    assert [(hint.number, hint.strong, hint.start) for hint in hints][:2] == [(1, True, 0), (2, True, 5)]
    missing = _check(env, "# 标题\n### 考点 [[H2]]\n- 内容 [[L3 S1-S3]]\n", Judge())
    assert _states(missing) == ["missing", "covered"]  # 引用开头几句不会碰巧算回应
    assert _check(env, "# 标题\n### 考点 [[H1]] [[H2]]\n- 内容 [[L3 S7]]\n", Judge()).passed


def test_strong_homework_is_still_required(env):
    """改坏过：作业类强信号不再必答。"""
    with _library(env) as library:
        library.replace_segments(env.lecture_id, [Segment(n, n + 1, "普通内容") for n in range(50)])
        library.replace_signals(env.lecture_id, [CheckedSignal(_signal("homework", 3, "回去想想为什么", [20]), True, "", [20])])
    assert [(hint.type, hint.strong) for hint in _hints(env)] == [("homework", True)]


# ---------- 2. 不核对的行收紧 ----------


@pytest.mark.parametrize("line", [
    "老师未公布答案：由低剂量决定抗血小板效应",
    "课内没有讲清，但其实是环氧化酶",
    "- 老师未公布答案（推测呈甲类效应，因受体亲和力更高）",
    "效应由剂量决定，速度由吸收途径决定：",
    "- 答案是高剂量决定抗炎效应故呈乙类现象：",
    "- 小剂量：",
])
def test_lines_that_used_to_skip_the_check(env, line):
    entry = parse_document(f"# 标题\n{line}\n")[1]
    assert entry.kind == "item"
    assert "no_cite" in _kinds(_check(env, f"# 标题\n### 考点 [[H1]]\n- 内容 [[L3 S5]]\n{line}\n", Judge()))


@pytest.mark.parametrize("line", ["老师未公布答案", "- **老师未公布答案。**", "（老师未公布答案）", "题目：", "**条件：**",
                                  "- 现象:", "问题 2：", "老师给出的条件和现象：", "计算步骤："])
def test_plain_labels_and_status_lines_need_no_source(line):
    assert parse_document(f"# 标题\n{line}\n")[1].kind == "note"


def test_table_header_is_checked_against_the_sources_of_its_rows(env):
    judge = Judge({"经肾排泄": {"verdict": "unsupported", "evidence": [], "problem": "原文没有讲"}})
    text = ("# 标题\n### 考点 [[H1]]\n| 甲药经肾排泄 | 乙药经胆汁排泄 |\n| --- | --- |\n| 小剂量 | 抗血小板 [[L3 S3]] |\n")
    report = _check(env, text, judge)
    assert [(issue.kind, issue.line) for issue in report.issues if issue.blocking] == [("unsupported", 3)]
    plain = text.replace("甲药经肾排泄", "剂量").replace("乙药经胆汁排泄", "作用")
    assert _check(env, plain, Judge()).passed  # 正常的表头不用另标出处


def test_fact_in_a_heading_is_caught(env):
    judge = Judge(title_rules={"标题：甲药也可经胆汁排泄": {"ok": False, "problem": "下面没有讲到胆汁排泄"}})
    report = _check(env, "# 标题\n### ★ 甲药也可经胆汁排泄 [[H1]]\n- 会考 [[L3 S5]]\n", judge)
    assert [(issue.kind, issue.line, issue.detail) for issue in report.issues] == [("title", 2, "下面没有讲到胆汁排泄")]
    assert not report.passed and "- 会考" in judge.title_batches[0]
    assert _check(env, env.good, Judge()).passed


# ---------- 3. 「课内没有讲清」要能查 ----------

UNCLEAR = "# 标题\n### 效应曲线 [[H1]]\n- 曲线甲：先快速上升后趋于平稳 [[L3 S5]]\n- 曲线甲对应的药物课内没有讲清{mark} [[L3 S5]]\n"


def test_saying_the_course_does_not_cover_it_needs_search_words(env):
    report = _check(env, UNCLEAR.format(mark=""), Judge())
    assert [(issue.kind, issue.line) for issue in report.issues] == [("unsearched", 4)] and not report.passed
    assert "[[搜过 " in report.issues[0].detail
    assert "unsearched" in _kinds(_check(env, "# 标题\n### 效应曲线 [[H1]]\n- 会考 [[L3 S5]]\n课内没有讲清\n", Judge()))
    assert "unsearched" in _kinds(_check(env, UNCLEAR.format(mark=" [[搜过 ]] [[搜过 图]]"), Judge()))  # 一个字搜不出东西


@pytest.mark.parametrize(("text", "claimed"), [
    ("图乙：课件和讲课都没有写明对应的药物", True), ("图甲没有给出名称", True), ("课上没有讲这一步", True),
    ("老师未公布答案", False), ("老师没有给出答案", False), ("该化合物：没有手性中心的结构", False), ("没有活性", False),
])
def test_which_sentences_claim_the_course_does_not_cover_it(text, claimed):
    assert parse_document(f"# 标题\n- {text} [[L1 S1]]\n")[1].not_covered is claimed


def test_search_hits_are_listed_for_the_agent_and_the_user(env, client):
    _with_sentences(env, {5: SENTENCES[4], 70: "丙药先快升后平稳，对应 지속 작용 就是这个图", 90: "Steady  state 的例子"})
    _, root = _export(env)
    text = UNCLEAR.format(mark=" [[搜过 持续作用；지속 작용；steady state；mg]]")
    outcome = _import(env, root, text)
    assert outcome.report.passed  # 搜到了不挡入库，但要逐处看
    listed = "\n".join(report_lines(outcome.report))
    assert "L3 S70" in listed and "丙药先快升" in listed and "L3 S90" in listed and f"M{env.m} P1" in listed
    found = outcome.result.check["searches"][0]
    assert found["terms"] == ["持续作用", "지속 작용", "steady state", "mg"] and found["total"] == 3
    page = client.get(f"/handoffs/results/{outcome.result.id}").text
    assert "丙药先快升" in page and "搜过" in page
    assert "搜过" not in clean_markdown(text) and "搜过" not in importer.final_markdown(outcome.result)


def test_search_matches_words_not_letters_inside_other_words(env):
    _with_sentences(env, {5: SENTENCES[4], 30: "start 不是", 31: "RT 是逆转录酶", 40: "普通内容"})
    with _library(env) as library:
        sources = CourseSources(library, library.course_by_id(env.course_id))
        assert [found.cite.label for found in sources.search(["RT"])] == ["L3 S31"]
        assert sources.search(["不存在的词"]) == []


# ---------- 4. 扫描词表 ----------


@pytest.mark.parametrize(("text", "level"), [
    ("시험에 나옵니다", "direct"), ("시험에 나와요", "direct"), ("시험에 나온다", "direct"), ("시험에 낼게요", "direct"),
    ("이 부분은 시험에 꼭 나와요.", "direct"), ("시험에 잘 나와요.", "direct"), ("시험에 나왔어요", "direct"),
    ("이번 시험에 나와요, 이거.", "direct"), ("시험에 이거 냅니다", "direct"), ("시험에 꼭 내겠습니다", "direct"),
    ("시험에 자주 나오는 정도가 아니라 꼭 나오는 내용", "direct"),
    ("임상시험 얘기인데 시험에 꼭 나옵니다", "direct"), ("시험관 그림은 시험에 꼭 나옵니다", "direct"),
    ("독성 시험은 시험에 꼭 나옵니다", "direct"), ("임상 시험 내용은 시험에 꼭 나와요.", "direct"),
    ("임상 시험 1~3상 必考。", "direct"), ("배양 시험은 중간 시험에 나와요", "direct"),
    ("这个会考", "direct"), ("这个会考。", "direct"), ("考试会出", "direct"), ("考试会考这个", "direct"),
    # 不是在说考试
    ("임상 시험에 나온 결과", ""), ("시험관에서 배양한다.", ""), ("독성 시험 결과", ""),
    ("시험에서 나온 결과", "mention"), ("시험에 내용이 많다", "mention"),
    ("这个会考虑", ""), ("老师会考察", ""), ("这里需要考考察一下机理", ""), ("这部分作为参考资料", ""),
    ("考试出现", "mention"), ("明天会考试", "mention"),
])
def test_exam_talk_examples_from_the_reviews(text, level):
    assert exam_talk(text) == level


def test_teachers_stress_in_a_review_lecture_must_be_answered(env):
    sentences = ["普通内容"] * 60
    sentences[39] = "一定要记住这个"  # 程序扫描到的强调
    lecture = _add_lecture(env, 9, "药理学总复习", sentences, [
        _signal("emphasis", 3, "推导步骤很重要", [26]), _signal("exam_hint", 2, "课后题也有类似推导", [26]),
        _signal("common_mistake", 2, "这两种机制容易混淆", [50]), _signal("scope_exclude", 1, "简单了解一下就行", [55])])
    must = [(hint.seq, hint.start, hint.type) for hint in _hints(env) if hint.strong]
    assert must == [(3, 5, "exam_hint"), (9, 26, "emphasis"), (9, 40, "scan_emphasis"), (9, 50, "common_mistake")]
    merged = next(hint for hint in _hints(env) if hint.start == 26)
    assert {said.quote for said in merged.said} == {"推导步骤很重要", "课后题也有类似推导"}
    with _library(env) as library:  # 标题里没有「复习」就只展示
        library.conn.execute("UPDATE lecture SET title = '第九讲' WHERE id = ?", (lecture,))
        library.conn.commit()
    assert [hint.seq for hint in _hints(env) if hint.strong] == [3]


def test_too_many_hints_keep_only_the_strongest_from_the_review_lecture(env):
    signals = [_signal("emphasis", 3 if n < 2 else 2, f"第 {n} 个重点", [10 + n * 10]) for n in range(30)]
    _add_lecture(env, 9, "总复习", ["普通内容"] * 400, signals)
    hints = _hints(env)
    assert [(hint.seq, hint.start) for hint in hints if hint.strong] == [(3, 5), (9, 10), (9, 20)]
    assert sum(hint.type == "emphasis" and hint.seq == 9 for hint in hints) == 30  # 其余仍然展示，不丢


# ---------- 5. 必答清单不能过时，也不能被改 ----------


def test_agent_cannot_shorten_the_list_of_required_hints(env):
    handoff_id, root = _export(env)
    assert hints_path(env.cfg.data_dir, handoff_id).is_file() and "hints" not in read_meta(root)
    path = root / META_FILE
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "hints": []}, ensure_ascii=False), encoding="utf-8")
    outcome = _import(env, root, "# 标题\n### 别的\n- 内容 [[L3 S7]]\n")
    assert _states(outcome.report) == ["missing"] and outcome.result is None


def test_hints_from_a_lecture_added_after_export_block_the_import(env):
    _, root = _export(env)
    _add_lecture(env, 12, "总复习", ["普通内容", "期末会出一道论述题，原题就是这个"])
    outcome = _import(env, root, env.good)
    assert outcome.result is None
    issue = next(issue for issue in outcome.report.issues if issue.kind == "hint_missing")
    assert "导出之后新增" in issue.text and "原题就是这个" in issue.text and "重新" in issue.detail
    assert [status.added for status in outcome.report.hints if status.hint.strong] == [False, True]


def test_new_hint_next_to_an_old_one_or_with_the_same_words_is_still_new(env):
    _, root = _export(env)
    with _library(env) as library:
        library.replace_segments(env.lecture_id, [Segment(n, n + 1, text) for n, text in enumerate(
            [*SENTENCES, "普通内容", "这道计算题也会考"])])
    outcome = _import(env, root, env.good)
    fresh = [status for status in outcome.report.hints if status.added]
    assert [status.hint.quote for status in fresh] == ["这道计算题也会考"]  # 与旧提示相距不到 15 句，会并成一条，也要列出来
    with _library(env) as library:
        library.replace_segments(env.lecture_id, [Segment(n, n + 1, text) for n, text in enumerate(
            [*SENTENCES, *["普通内容"] * 30, SENTENCES[4]])])
    assert sum(status.added for status in _import(env, root, env.good).report.hints) == 1


def test_unrelated_changes_do_not_invent_new_hints(env):
    _, root = _export(env)
    with _library(env) as library:
        library.replace_segments(env.lecture_id, [Segment(n, n + 1, text) for n, text in enumerate(["新开头", *SENTENCES])])
        library.replace_signals(env.lecture_id, [CheckedSignal(
            _signal("exam_hint", 3, "답은 이야기 안 해요", [6]), True, "window", [6])])
    report = _import(env, root, env.good, check_only=True).report
    assert not any(status.added for status in report.hints) and "stale" in _kinds(report)


def test_packages_exported_before_this_change_still_work(env):
    handoff_id, root = _export(env)
    path = root / META_FILE
    old = {**json.loads(path.read_text(encoding="utf-8")),
           "hints": [{key: value for key, value in hint.to_dict().items() if key != "said"} for hint in _hints(env)]}
    hints_path(env.cfg.data_dir, handoff_id).unlink()
    path.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
    assert _import(env, root, env.good).report.passed
    path.write_text(json.dumps({**old, "hints": []}, ensure_ascii=False), encoding="utf-8")  # 清空也没用：入库时会重算
    assert not _import(env, root, env.good, check_only=True).report.passed


# ---------- 6. 联网拦截 ----------


@windows_only
@pytest.mark.parametrize("keep", [True, False])
def test_web_search_hook_works_with_and_without_the_inherited_variable(env, monkeypatch, keep):
    _, root = _export(env)
    command = json.loads((root / ".agents" / "hooks.json").read_text(encoding="utf-8"))[
        "offline-guard"]["PreToolUse"][0]["hooks"][0]["command"]
    environ = {name: value for name, value in os.environ.items() if name.upper() != "NODEFAULTCURRENTDIRECTORYINEXEPATH"}
    if keep:
        environ["NoDefaultCurrentDirectoryInExePath"] = "1"
    done = subprocess.run(["cmd.exe", "/d", "/c", command], cwd=root / ".agents", env=environ, capture_output=True, check=True)
    assert json.loads(done.stdout.decode("ascii"))["decision"] == "deny"


def test_codexhost_does_not_pass_the_variable_on(monkeypatch):
    monkeypatch.setenv("NoDefaultCurrentDirectoryInExePath", "1")
    assert "NODEFAULTCURRENTDIRECTORYINEXEPATH" not in {name.upper() for name in codexhost.external_env()}


def test_agy_settings_also_deny_mcp(env):
    """改坏过：去掉 mcp(*) 没有测试发现。"""
    _, root = _export(env)
    assert "mcp(*)" in json.loads((root / AGY_SETTINGS).read_text(encoding="utf-8"))["permissions"]["deny"]


def test_page_says_antigravity_will_not_ask(env, client, monkeypatch):
    from lecture_analyzer.web import handoff_page

    monkeypatch.setattr(handoff_page, "resolve_harness_command", lambda kind, path="": ("agy",))
    page = client.get(f"/courses/{env.course_id}/review?mode=ai").text
    assert "写文件、运行命令都不会逐条问你" in page.split('value="antigravity"', 1)[1].split("</label>", 1)[0]


# ---------- 7. 其余 ----------


def test_folder_names_avoid_characters_cmd_would_interpret(env):
    with _library(env) as library:
        library.conn.execute("UPDATE course SET name = 'A&B^C%D!E' WHERE id = ?", (env.course_id,))
        library.conn.execute("UPDATE lecture SET title = 'R&D 100%' WHERE course_id = ?", (env.course_id,))
        library.conn.commit()
    handoff_id, root = _export(env)
    assert root.name == f"A_B_C_D_E-{handoff_id}"
    assert not any(set(path.name) & set("&^%!") for path in root.rglob("*"))


@windows_only
def test_import_command_runs_when_the_course_name_has_an_ampersand(env):
    with _library(env) as library:
        library.conn.execute("UPDATE course SET name = '病毒 & 免疫 (2)' WHERE id = ?", (env.course_id,))
        library.conn.commit()
    _, root = _export(env)
    (root / "成品.md").write_text(env.good, encoding="utf-8")
    done = subprocess.run(["cmd.exe", "/d", "/c", str(root / "入库.cmd"), "--no-model-check", "--check"],
                          capture_output=True, check=False)
    assert done.returncode == 2 and "没做语义核对" in done.stdout.decode("utf-8", errors="replace")


def _result_after_switch(env, client) -> tuple[int, str]:
    _post(client, f"/courses/{env.course_id}/handoffs", runner="native", harness="claude-code")
    with _library(env) as library:
        handoff = HandoffStore(library).list(library.course_by_id(env.course_id))[0]
    result = _import(env, Path(handoff.package_dir), env.good).result
    return handoff.id, f"/handoffs/results/{result.id}"


def test_buttons_follow_the_current_tool_and_disappear_after_abandoning(env, client):
    handoff_id, url = _result_after_switch(env, client)
    page = client.get(url).text
    assert "回到 Claude Code 接着改" in page
    assert f"/handoffs/{handoff_id}/switch" in page and f"/handoffs/{handoff_id}/import" in page  # 入库后还能换工具、手动导入
    assert _post(client, f"/handoffs/{handoff_id}/switch", runner="native", harness="antigravity").status_code == 303
    page = client.get(url).text
    assert "回到 Antigravity 接着改" in page and "第 1 版，Claude Code 在" in page  # 这一版当时是谁整理的不变
    _post(client, f"/handoffs/{handoff_id}/abandon")
    page = client.get(url).text
    assert "接着改</button>" not in page and f"/handoffs/{handoff_id}/import" not in page and f"/handoffs/{handoff_id}/switch" not in page


@windows_only
def test_missing_package_is_explained_not_a_server_error(env, fake_codexhost):
    import shutil

    handoff = _codexhost_handoff(env)
    shutil.rmtree(handoff.package_dir)
    with _library(env) as library:
        with pytest.raises(runners.RunnerError, match="整理用的文件夹不见了"):
            service.reopen(library, handoff, "再短一点")
        with pytest.raises(runners.RunnerError, match="整理用的文件夹不见了"):
            service.switch(env.cfg, library, handoff, runner="codexhost", harness="grok")


def test_missing_package_shows_on_the_review_page(env, client, monkeypatch):
    import shutil

    _post(client, f"/courses/{env.course_id}/handoffs", runner="native", harness="claude-code")
    with _library(env) as library:
        handoff = HandoffStore(library).list(library.course_by_id(env.course_id))[0]
        shutil.rmtree(handoff.package_dir)
        assert "整理用的文件夹不见了" in service.status(library, handoff, runners.NativeRunner()).message
    assert "整理用的文件夹不见了" in client.get(f"/courses/{env.course_id}/review?mode=ai").text


def test_judge_that_cannot_start_falls_back_to_the_next(env):
    def broken():
        raise LLMError("命令行没装")

    with _library(env) as library:
        sources = CourseSources(library, library.course_by_id(env.course_id))
        report = check_document(env.good, sources, sources.hints(), judges=[broken, Judge])
        assert report.passed and report.judge == "judge" and not report.judge_error
        report = check_document(env.good, sources, sources.hints(), judges=[broken])
        assert not report.passed and "命令行没装" in report.judge_error


@pytest.mark.parametrize(("text", "expected"), [
    ("### ★ 联合给药延伸实验 [[H1]]\n#### 题目\n- 会考 [[L3 S5]]\n老师未公布答案\n", ["★ 联合给药延伸实验"]),
    ("### 延伸实验 [[H1]]\n- 会考 [[L3 S5]]\n老师未公布答案\n", ["延伸实验"]),
    ("## 题目\n- 会考 [[L3 S5; H1]]\n老师未公布答案\n", ["题目"]),
    ("- 会考 [[L3 S5; H1]]\n老师未公布答案\n", ["标题"]),
])
def test_unanswered_question_shows_the_topic(env, text, expected):
    assert _check(env, "# 标题\n" + text, Judge()).unanswered == expected


def test_failed_launch_leaves_no_folder_behind(env, monkeypatch, client):
    def fail(request):
        raise runners.RunnerError("窗口打不开")

    monkeypatch.setattr(client.stub, "start", fail)
    with _library(env) as library:
        course = library.course_by_id(env.course_id)
        with pytest.raises(runners.RunnerError, match="窗口打不开"):
            service.hand_off(env.cfg, library, course)
        assert HandoffStore(library).list(course) == []
        root = package_dir(env.cfg.data_dir, course, 1)
        assert not root.exists() and not hints_path(env.cfg.data_dir, 1).exists()


def test_choosing_nobody_says_so(env):
    with _library(env) as library, pytest.raises(runners.RunnerError, match="请选择交给谁"):
        service.hand_off(env.cfg, library, library.course_by_id(env.course_id), harness=" ", launch=False)


class Interrupting(Judge):
    """核对进行到一半时，用户在课程书架里做了别的事。"""

    def __init__(self, action) -> None:
        super().__init__()
        self.action = action

    def _complete(self, parts, **kwargs):
        action, self.action = self.action, None
        if action is not None:
            action()
        return super()._complete(parts, **kwargs)


def test_abandoning_during_the_check_does_not_import(env):
    handoff_id, root = _export(env)

    def abandon():
        with _library(env) as library:
            service.abandon(library, HandoffStore(library).get(handoff_id))

    with pytest.raises(LibraryError, match="放弃"):
        _import(env, root, env.good, Interrupting(abandon))
    with _library(env) as library:
        store = HandoffStore(library)
        assert store.get(handoff_id).state == ABANDONED and store.results(library.course_by_id(env.course_id)) == []


def test_deleting_the_course_during_the_check_is_explained(env):
    handoff_id, root = _export(env)

    def delete():
        with _library(env) as library:
            delete_course(library, env.cfg.data_dir, library.course_by_id(env.course_id))

    with pytest.raises(LibraryError, match="这门课已经删除"):
        _import(env, root, env.good, Interrupting(delete))
    assert not report_path(env.cfg.data_dir, handoff_id).exists()  # 删课时清掉的文件不能又写回来


def test_unreadable_explanations_are_reported(env):
    _, root = _export(env)
    (root / "未收录提示.md").write_bytes("H1：只是考试安排".encode("gbk"))
    with pytest.raises(LibraryError, match="未收录提示.md.*UTF-8"):
        _import(env, root, "# 标题\n- 内容 [[L3 S7]]\n")


def _open_old_library(path: str, barrier, results) -> None:
    barrier.wait()
    try:
        with Library(Path(path)) as library:
            results.put(library.conn.execute("PRAGMA user_version").fetchone()[0])
    except Exception as exc:  # noqa: BLE001 —— 子进程里的任何错误都要带回来
        results.put(repr(exc))


def test_several_processes_can_upgrade_an_old_library_together(tmp_path):
    context = multiprocessing.get_context("spawn")
    path = tmp_path / "lecture.db"
    conn = sqlite3.connect(path)
    for version in range(1, 7):
        conn.executescript(MIGRATIONS[version])
    conn.execute("CREATE TABLE filler (x)")  # 备份要花一点时间，才容易撞上
    conn.executemany("INSERT INTO filler VALUES (?)", [("x" * 1000,) for _ in range(20_000)])
    conn.commit()
    conn.close()
    barrier, results = context.Barrier(4), context.Queue()
    workers = [context.Process(target=_open_old_library, args=(str(path), barrier, results)) for _ in range(4)]
    for worker in workers:
        worker.start()
    assert [results.get(timeout=60) for _ in workers] == [SCHEMA_VERSION] * 4
    for worker in workers:
        worker.join(30)
    backup = sqlite3.connect(tmp_path / "lecture.db.bak-v6")
    assert backup.execute("PRAGMA user_version").fetchone()[0] == 6
    assert backup.execute("SELECT COUNT(*) FROM filler").fetchone()[0] == 20_000
    backup.close()


def test_store_writes_take_the_write_lock_first(env, monkeypatch):
    from lecture_analyzer.handoff.document import document_title

    handoff_id, _ = _export(env)
    with _library(env) as library:
        statements: list[str] = []
        library.conn.set_trace_callback(statements.append)
        store = HandoffStore(library)
        store.add_result(store.get(handoff_id), document_title(env.good, ""), env.good, {}, forced=False)
        store.set_state(handoff_id, IMPORTED)
        begins = [text for text in statements if text.startswith("BEGIN")]
        assert len(begins) == 2 and all(text == "BEGIN IMMEDIATE" for text in begins)


def test_report_and_cache_are_never_half_written(env, monkeypatch):
    handoff_id, root = _export(env)
    _import(env, root, env.good, check_only=True)
    paths = [report_path(env.cfg.data_dir, handoff_id), cache_path(env.cfg.data_dir, handoff_id)]
    before = [path.read_text(encoding="utf-8") for path in paths]

    def crash(*args):
        raise RuntimeError("断电")

    monkeypatch.setattr(check_module.os, "replace", crash)
    with pytest.raises(RuntimeError):
        _import(env, root, env.good + "- 新的一条 [[L3 S6]]\n", check_only=True)
    assert [path.read_text(encoding="utf-8") for path in paths] == before


@pytest.mark.parametrize(("text", "excerpt", "missing"), [
    ("共 3 种", "세포가 있습니다", ["3"]),  # 「세포」是细胞，不是三
    ("分 1 类、4 类", "또한 네트워크", ["1", "4"]),
    ("共 3 种、2 个", "세 가지, 두 개", []),
    ("共 10 种、12 类", "열 가지, 열두 종류", []),
    ("高热 10 度", "열이 납니다", ["10"]),
])
def test_small_korean_numbers_need_a_counting_word(text, excerpt, missing):
    assert missing_tokens(text, excerpt) == missing


def test_cache_ignores_stars_numbers_and_chapters_but_not_sources(env, tmp_path):
    path = tmp_path / "cache.json"
    text = "# 标题\n### ★ 3. 剂量（第 2 章） [[H1]]\n- 会考 [[L3 S5]]\n- 小剂量 [[L3 S3]]\n"
    _check(env, text, Judge(), cache=JudgeCache(path))
    again = Judge()
    _check(env, text.replace("★ 3. 剂量（第 2 章）", "12. 剂量（第 4 章）"), again, cache=JudgeCache(path))
    assert not again.batches and not again.hint_batches and not again.title_batches
    marked = Judge()  # 加上 ★ 和「老师说必考」：内容不重判，只重看标题和提示
    _check(env, text.replace("★ 3. 剂量（第 2 章）", "★ 1. 剂量（第2章，老师说必考）"), marked, cache=JudgeCache(path))
    assert not marked.batches and "标题：剂量（老师说必考）" in marked.title_batches[0]
    moved = Judge()  # 改坏过：出处换了也用旧结论
    _check(env, text.replace("- 小剂量 [[L3 S3]]", "- 小剂量 [[L3 S7]]"), moved, cache=JudgeCache(path))
    assert len(moved.batches) == 1 and moved.batches[0].count("## 资料 ") == 1
    other = Judge()  # 改坏过：换了型号也用旧结论
    other.profile = make_profile(model="another")
    _check(env, text, other, cache=JudgeCache(path))
    assert other.batches[0].count("## 资料 ") == 2 and other.hint_batches


def test_new_question_wording_drops_old_verdicts(env, tmp_path, monkeypatch):
    path = tmp_path / "cache.json"
    _check(env, env.good, Judge(), cache=JudgeCache(path))
    monkeypatch.setattr(check_module, "JUDGE_VERSION", "下一版")
    again = Judge()
    _check(env, env.good, again, cache=JudgeCache(path))
    assert again.batches and again.hint_batches and again.title_batches


# ---------- 8. 强制入库的版本也标出没通过的条目 ----------


def test_forced_version_marks_what_failed_in_the_plain_word(env, client):
    _, root = _export(env)
    bad = env.good.replace(" [[H1]]", "") + "- 编出来的内容\n| 甲 | 乙 |\n| --- | --- |\n| 丙 | 丁 |\n"
    result = _import(env, root, bad, force=True).result
    text = importer.final_markdown(result)
    lines = text.splitlines()
    assert "未通过核对" in lines[lines.index("- 编出来的内容") + 1]
    assert "未通过核对" in next(line for line in lines if line.startswith("| 丙"))
    assert "未通过核对" not in lines[lines.index("- 小剂量：低于 75 mg 时抗血小板。") + 1]
    top = "\n".join(lines[:8])
    assert "不要直接背" in top and "第 3 讲 00:40：这道题考试会出一样的" in top and "[[" not in text
    good = _import(env, root, env.good).result
    assert importer.final_markdown(good) == clean_markdown(env.good)  # 通过的版本一个字都不加


# ---------- 9. 结果记录 ----------


def test_result_record_has_everything_to_play_the_quote(env):
    _, root = _export(env)
    result = _import(env, root, env.good).result
    required, other = result.check["hints"]
    assert {key: required[key] for key in ("seq", "ms", "start", "end", "type", "strong", "state")} == {
        "seq": 3, "ms": 40_000, "start": 5, "end": 5, "type": "exam_hint", "strong": True, "state": "covered"}
    assert required["said"][0]["ms"] == 40_000 and "똑같이 낼게요" in required["said"][0]["quote"]
    assert (other["type"], other["strong"], other["state"]) == ("emphasis", False, "reference")


# ---------- 10. 改坏了也没发现的几处 ----------


def test_too_many_slides_in_one_source(env):
    from lecture_analyzer.materials import MaterialStore
    from lecture_analyzer.schemas import PageDigest

    with _library(env) as library:
        material = MaterialStore(library).add(library.course_by_id(env.course_id), "slides", "长课件", "长.pdf")
        library.replace_pages("material", material.id, [
            PageDigest(page_no=n, title="", content_md="课件上的内容", terms=[]) for n in range(1, 20)])
    report = _check(env, f"# 标题\n### 考点 [[H1]]\n- 会考 [[L3 S5]]\n- 六页的内容 [[M{material.id} P1-P6]]\n- 七页 [[M{material.id} P1-P7]]\n", Judge())
    assert [(issue.kind, issue.line) for issue in report.issues] == [("wide_cite", 5)]


def test_only_two_neighbouring_sentences_are_shown_to_the_judge(env):
    _with_sentences(env, {5: SENTENCES[4], 57: "太远的前文", 58: "前两句", 62: "后两句", 63: "太远的后文"})
    judge = Judge()
    _check(env, "# 标题\n### 考点 [[H1]]\n- 内容 [[L3 S60]]\n", judge)
    asked = judge.batches[0]
    assert "前两句" in asked and "后两句" in asked and "太远" not in asked


def test_package_from_another_library_is_refused(env):
    _, root = _export(env)
    path = root / META_FILE
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "course_id": 99}), encoding="utf-8")
    with pytest.raises(LibraryError, match="对不上"):
        _import(env, root, env.good)


def test_explained_hint_is_shown_with_its_reason(env):
    report = _check(env, "# 标题\n- 内容 [[L3 S7]]\n", Judge(), explained=parse_explained("H1：只说了考试安排"))
    assert _states(report) == ["explained"] and report.passed
    assert re.search(r"H1（第 3 讲 00:40）.*只说了考试安排", "\n".join(report_lines(report)))


# ---------- 11. ★ 和「老师说必考」要有依据 ----------

STAR = "# 标题\n### {title}\n- 内容 [[L3 S5]]\n{extra}"


def _stars(env, title: str, extra: str = "", judge: Judge | None = None) -> list[str]:
    report = _check(env, STAR.format(title=title, extra=extra), judge or Judge())
    return [issue.kind for issue in report.issues if issue.kind in ("star", "unchecked")]


@pytest.mark.parametrize("title", [
    "★ 1. 剂量（第2章）", "1. 剂量（第2章，老师说必考）", "1. 剂量（老师说会出）", "剂量（老师说期末出论述题）", "剂量（老师说会出原题）",
    "剂量（老师说可能给图选名称）", "剂量（老师点名要考）", "剂量（老师明确说过一定会考）", "剂量（必考）", "⭐ 剂量", "剂量（常考）",
    "剂量（老师说会出原题，不公布答案）",
])
def test_claims_of_being_tested_need_a_basis(env, title):
    assert _stars(env, title) == ["star"]
    assert _stars(env, f"{title} [[H1]]") == []  # H1 是老师说「시험에 똑같이 낼게요」
    assert _stars(env, title, "- 考法：老师说会出一样的题 [[L3 S5]]\n") == []


@pytest.mark.parametrize("title", [
    "1. 剂量（第2章）", "剂量（老师反复强调要区分）", "剂量（老师没说会考）", "剂量（老师说不考）", "老师提出的三个条件", "老师讲的代谢反应",
    "老师讲的选择性抑制", "老师讲过的思考方法", "老师提的问题", "需要考虑的因素", "细胞的分泌",
])
def test_other_titles_need_no_basis(env, title):
    assert _stars(env, title) == []


def test_section_titles_are_not_claims_but_grouping_does_not_help(env):
    fine = ("# 药理学必考考点\n## 老师预告的题（未公布答案）\n### 1. 甲（第1章）\n- 内容 [[L3 S5]]\n"
            "## 一、论述题（考 2 题，备 6 个）\n### 1. 乙（第1章）\n- 内容 [[L3 S5]]\n## 简答题（要考 10 题）\n- 内容 [[L3 S5]]\n")
    assert "star" not in _kinds(_check(env, fine, Judge()))
    report = _check(env, "# 标题\n## 老师说必考的\n### 1. 甲\n- 内容 [[L3 S5]]\n### 2. 乙 [[H1]]\n- 内容 [[L3 S5]]\n", Judge())
    assert [issue.line for issue in report.issues if issue.kind == "star"] == [2]


def test_teacher_only_stressing_or_giving_homework_is_no_basis(env):
    """总复习课里强调的、留的作业也要逐条回应，但老师没说会考，不能拿来标 ★。"""
    sentences = ["普通内容"] * 40
    sentences[38] = "这个不考，大家放心"
    _add_lecture(env, 9, "总复习", sentences, [
        _signal("emphasis", 3, "推导步骤很重要", [10]), _signal("homework", 3, "回去整理一下", [20])])
    hints = {hint.start: hint for hint in _hints(env) if hint.strong and hint.seq == 9}
    assert set(hints) == {10, 20, 39} and not any(hint.says_tested for hint in hints.values())
    for hint in hints.values():
        report = _check(env, f"# 标题\n### ★ 考点 [[H{hint.number}]]\n- 内容 [[L9 S{hint.start}]]\n", Judge())
        detail = next(issue.detail for issue in report.issues if issue.kind == "star")
        assert f"H{hint.number}" in detail and "没有明说会考" in detail and "去掉 ★" in detail and "考法：" in detail
    _, root = _export(env)
    text = (root / "老师原话.md").read_text(encoding="utf-8")
    assert [line.split(" ")[1] for line in text.splitlines() if line.startswith("### ") and "可作 ★ 依据" in line] == ["H1"]


def test_homework_said_together_with_an_exam_statement_is_a_basis(env):
    _with_sentences(env, {5: "回去把这道题做了", 6: "期末会出原题"})
    with _library(env) as library:
        library.replace_signals(env.lecture_id, [CheckedSignal(_signal("homework", 3, "回去把这道题做了", [5]), True, "", [5])])
    hint, = [hint for hint in _hints(env) if hint.strong]
    assert hint.type == "homework" and hint.says_tested


def test_the_basis_must_be_about_this_topic(env):
    """同一条提示到处标，不能让每个考点都带 ★：标在几处时，带 ★ 的逐个问模型。"""
    text = ("# 标题\n### ★ 甲考点 [[H1]]\n- 会考的内容 [[L3 S5]]\n### ★ 乙考点 [[H1]]\n- 不相干的内容 [[L3 S3]]\n"
            "### 丙考点 [[H1]]\n- 其他 [[L3 S4]]\n")

    class PerTopic(Judge):
        def _answer(self, label, block):
            if label == "提示" and "乙考点" in block and "甲考点" not in block.rsplit("写的是：", 1)[-1]:
                self.asked[label][0]["乙考点"] = {"answered": False, "topic": "联合给药的实验"}
            return super()._answer(label, block)

    report = _check(env, text, PerTopic())
    assert _states(report) == ["covered"]
    assert [(issue.line, "联合给药的实验" in issue.detail) for issue in report.issues if issue.kind == "star"] == [(4, True)]


def test_star_marked_with_a_wrong_hint_is_not_excused_by_an_explanation(env):
    judge = Judge(hint_rules={"内容": {"answered": False, "topic": "另一件事", "problem": "不是"}})
    report = _check(env, STAR.format(title="★ 剂量 [[H1]]", extra=""), judge, explained={1: "只是考试安排"})
    assert _states(report) == ["explained"] and _kinds(report) == ["star"]


def test_marks_on_the_document_title_are_no_basis(env):
    report = _check(env, "# 标题 [[H1]]\n- ★ 会考 [[L3 S5]]\n### 剂量 [[H1]]\n- 会考 [[L3 S5]]\n", Judge())
    assert [issue.line for issue in report.issues if issue.kind == "star"] == [2]


def test_exam_style_line_must_be_cited_and_judged(env):
    assert _stars(env, "★ 剂量", "- 考法：老师说会考\n") == ["star"]  # 没标出处
    assert _stars(env, "★ 剂量", "- **考法：** 老师说会考 [[L3 S5]]\n") == []
    judge = Judge({"考法": {"verdict": "unsupported", "evidence": [], "problem": "老师只是强调"}})
    report = _check(env, STAR.format(title="★ 剂量 [[H1]]", extra="- 考法：老师说会考 [[L3 S6]]\n"), judge)
    assert "unsupported" in _kinds(report) and "考法" in load_prompt("handoff_check")


def test_star_without_the_model_is_not_a_pass(env):
    report = _check(env, STAR.format(title="★ 剂量 [[H1]]", extra=""))
    assert "star" not in _kinds(report) and not report.passed


# ---------- 12. 任务说明允许的写法不误拦，禁止的拦住 ----------


def test_every_form_the_task_allows_passes(env):
    """照任务说明手写的小成品：编号、第几章、★ 和老师说法、计算题、需要留意、搜过、未公布答案、公式、表格。"""
    text = f"""# 药理学考前资料

## 老师预告的题（未公布答案）

### ★ 1. 甲题（第1章，老师说会出一样的题）[[H1]]

- 题目：给出现象，写出结论 [[L3 S5]]

**条件：**

- 剂量低于 75 mg [[L3 S3]]

现象：

1. 先抗血小板 → 再解热镇痛 [[L3 S3-S4]]

老师未公布答案

## 选择题（考 20 题，备 1 组）

### ★ 1. 剂量（第1章，老师说可能给图选剂量）

- 考法：老师说会出一样的题 [[L3 S5]]

| 剂量 | 作用 |
| --- | --- |
| 小 | 抗血小板 [[L3 S3]] |

## 计算题

### 1. 剂量换算（第1章）

- 公式：剂量 = 浓度 × 体积 [[M{env.m} P2]]
- 例题的算式如下：

$$
\\frac{{300}}{{600}} \\times 10^{{-6}}\\ \\text{{HBV}}
$$ [[M{env.m} P1-P2]]

## 需要留意的地方

- 单位：疑似听写错误，课件与讲课不一致 [[L3 S4; M{env.m} P1]]
- 图甲对应哪种药：课内没有讲清 [[L3 S5]] [[搜过 阿司匹林；아스피린；aspirin]]
"""
    report = _check(env, text, Judge())
    assert report.passed and not report.issues, [(issue.kind, issue.line, issue.detail) for issue in report.issues]
    assert report.unanswered == ["★ 1. 甲题（第1章，老师说会出一样的题）"]


@pytest.mark.parametrize("line", ["- 理由见第 2 点 [[L3 S5]]", "- 详见上面的第三条。[[L3 S5]]", "```\na = 1\n``` [[L3 S5]]", "~~~\na = 1\n~~~\n[[L3 S5]]"])
def test_forbidden_forms_block_the_import(env, line):
    report = _check(env, f"# 标题\n### 考点 [[H1]]\n- 会考 [[L3 S5]]\n{line}\n", Judge())
    assert [issue.kind for issue in report.issues if issue.blocking] == ["format"]


def test_ordinary_sentences_are_not_taken_for_references(env):
    report = _check(env, "# 标题\n### 考点 [[H1]]\n- 常见第二点误差来自移液 [[L3 S5]]\n- 图见第 12 页 [[L3 S5]]\n", Judge())
    assert report.passed


@pytest.mark.parametrize("blank", ["", "\n", "\n\n"])
def test_formula_and_its_lead_in_may_be_separated_by_blank_lines(blank):
    entries = parse_document(f"# 标题\n- 算式如下：\n{blank}$$\nx = 1\n$$ [[L1 S2]]\n- 甲 [[L1 S3]]\n{blank}$$\ny = 2\n$$\n")
    assert [[c.label for c in e.cites] for e in entries[1:]] == [["L1 S2"], ["L1 S2"], ["L1 S3"], ["L1 S3"]]


def test_formula_commands_are_not_reported_as_foreign_words(env):
    report = _check(env, f"# 标题\n### 考点 [[H1]]\n- 会考 [[L3 S5]]\n$$\n\\frac{{1}}{{10^{{6}}}} \\times \\text{{HBV}}\n$$ [[M{env.m} P2]]\n",
                    Judge())
    assert [issue.detail for issue in report.issues if issue.kind == "tokens"] == ["1、106"]  # 只剩数字


@pytest.mark.parametrize("reason", ["不是知识点", "이건 시험에 나와요", "不算考点。", "H12 不是知识点，与考试无关"])
def test_reasons_that_say_nothing_do_not_excuse_a_hint(env, reason):
    report = _check(env, "# 标题\n- 内容 [[L3 S7]]\n", Judge(), explained={1: reason})
    assert _states(report) == ["missing"] and not report.passed
    assert "用中文写明老师说了什么" in next(issue.detail for issue in report.issues if issue.kind == "hint_missing")


def test_both_exports_use_the_compact_layout(env, client):
    """网页和命令行导出的成品、核对版都用紧凑版式（宋体小五，见 test_docx_layout）。"""
    _, root = _export(env)
    result = _import(env, root, env.good, Judge()).result
    export_result(result.id, out=env.tmp / "导出", config=env.config)
    files = [path.read_bytes() for path in sorted((env.tmp / "导出").glob("*.docx"))]
    files += [client.get(f"/handoffs/results/{result.id}/docx{query}").content for query in ("", "?checked=1")]
    assert len(files) == 4
    for payload in files:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            assert '<w:sz w:val="18"/>' in archive.read("word/styles.xml").decode("utf-8")
