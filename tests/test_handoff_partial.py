"""交给 AI 整理：提示只写了一部分、材料没读完两类提醒的回归测试。"""

from __future__ import annotations

import re
import json

import pytest

from lecture_analyzer.handoff.check import HintAnswer, JudgeCache, parse_unread, report_lines
from lecture_analyzer.prompts import load_prompt

from .conftest import dialog
from .test_handoff import Judge, _check, _export, _import, _library, client, env  # noqa: F401 —— env、client 是夹具
from .test_handoff_recheck import _issues
from .test_handoff_safety import _states

ONE = "# 标题\n### 反应曲线 [[H1]]\n- 甲 [[L3 S5]]\n"
TWO = ONE + "### 酶动力学 [[H1]]\n- 乙 [[L3 S6]]\n"


def _partly(*lacking: str) -> dict:
    return {"topic": "五种反应曲线都可能考", "lacking": list(lacking)}


def test_partly_written_hint_is_reported_but_does_not_block(env, client):
    _, root = _export(env)
    outcome = _import(env, root, ONE, Judge(hint_rules={"反应曲线": _partly("曲线丙的产物", "曲线戊的产物")}))
    report = outcome.report
    assert report.passed and outcome.result is not None
    assert _states(report) == ["partly"] and report.required[0].headings == ["反应曲线"]
    printed = "\n".join(report_lines(report))
    assert "只写了一部分" in printed and "曲线丙的产物；曲线戊的产物" in printed
    assert "需要处理 0 处" in printed
    page = client.get(f"/handoffs/results/{outcome.result.id}").text
    said = dialog(page, "checked")
    assert re.search(r"只写了一部分</span>.*?写在：<a[^>]*>反应曲线</a>", said) and "缺：曲线丙的产物；曲线戊的产物" in said
    assert "写进去了" not in said and '<p class="note caution">只写了一部分：缺：曲线丙的产物' in page  # 正文里也写清缺哪几项


def test_fully_written_hint_is_still_covered(env):
    assert _states(_check(env, ONE, Judge())) == ["covered"]
    assert _states(_check(env, ONE, Judge(hint_rules={"反应曲线": _partly(" ", "")}))) == ["covered"]


@pytest.mark.parametrize(("first", "second", "state", "lacking"), [
    (["曲线丙", "曲线戊"], ["曲线甲", "曲线乙"], "covered", ""),  # 分写在两个考点里，合起来是全的
    (["曲线丙", "曲线戊"], [], "covered", ""),
    (["曲线丙", "曲线戊"], ["曲线戊的产物", "曲线甲"], "partly", "缺：曲线戊"),
])
def test_items_spread_over_several_topics_are_counted_together(env, first, second, state, lacking):
    report = _check(env, TWO, Judge(hint_rules={"# 反应曲线": _partly(*first), "# 酶动力学": _partly(*second)}))
    assert _states(report) == [state] and report.passed
    assert report.required[0].note == lacking


def test_items_of_another_sentence_do_not_hide_what_is_lacking(env):
    """合并的两句分写在两个考点里：第二句写全了，不等于第一句也写全了。"""
    from .test_handoff import _with_sentences

    _with_sentences(env, {5: "五种反应曲线期末都可能考", 17: "酶促反应出简答题"})
    with _library(env) as library:
        library.replace_signals(env.lecture_id, [])
    text = "# 标题\n### 反应曲线 [[H1]]\n- 甲 [[L3 S5]]\n### 酶促反应 [[H1]]\n- 乙 [[L3 S17]]\n"
    report = _check(env, text, Judge(hint_rules={
        "# 反应曲线": {**_partly("曲线丙"), "missed": [2]}, "# 酶促反应": {"missed": [1]}}))
    assert _states(report) == ["partly"] and "曲线丙" in _issues(report, "hint_partly")[0][1]


def test_old_cached_answers_still_work(env, tmp_path):
    """以前存下的回答里没有「缺哪几项」：照常读出来，不重新问。"""
    old = {"id": 1, "topic": "会考的那道题", "answered": True, "missed": [], "problem": ""}
    assert HintAnswer.model_validate(old).lacking == []
    path = tmp_path / "cache.json"
    _check(env, ONE, Judge(), cache=JudgeCache(path))
    data = json.loads(path.read_text(encoding="utf-8"))
    for answer in data.values():
        answer.pop("lacking", None)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    judge = Judge()
    report = _check(env, ONE, judge, cache=JudgeCache(path))
    assert _states(report) == ["covered"] and not judge.hint_batches and not judge.batches


def test_prompt_asks_for_lacking_items_only_when_several_are_named():
    prompt = load_prompt("handoff_check_hints")
    assert "lacking" in prompt and "空列表" in prompt and "不要硬拆" in prompt


# ---------- 没读完的材料 ----------


@pytest.mark.parametrize(("line", "said"), [
    ("没读完：第 4 讲第 301 到 600 句，讲细胞培养", "第 4 讲第 301 到 600 句，讲细胞培养"),
    ("- **没有读完**：M43 第 20 到 35 页", "M43 第 20 到 35 页"),
    ("- 第 9 讲第 326 句以后没读完", "第 9 讲第 326 句以后没读完"),
    ("H12：老师说考试时间定了，这一段没读完", None),
    ("全部读完，没有没读完的", None),
    ("没读完：无", None),
    ("# 没读完的材料", None),
])
def test_unread_lines(line, said):
    assert parse_unread(f"H1：老师说了考试时间\n{line}\n") == ([said] if said else [])


def test_unread_material_is_shown_but_does_not_block(env, client):
    _, root = _export(env)
    (root / "未收录提示.md").write_text("没读完：第 3 讲第 6 到 7 句，讲抗炎\n", encoding="utf-8")
    outcome = _import(env, root, ONE, Judge())
    assert outcome.report.passed and outcome.report.unread == ["第 3 讲第 6 到 7 句，讲抗炎"]
    assert "没有读完的材料" in "\n".join(report_lines(outcome.report))
    page = client.get(f"/handoffs/results/{outcome.result.id}").text
    assert "没有逐句读完的" in dialog(page, "checked") and "第 3 讲第 6 到 7 句，讲抗炎" in page and "有几段没有逐句读" in page
    old = {key: value for key, value in outcome.result.check.items() if key != "unread"}  # 以前入库的没有这一项
    with _library(env) as library:
        library.conn.execute("UPDATE handoff_result SET check_json = ? WHERE id = ?", (json.dumps(old), outcome.result.id))
        library.conn.commit()
    page = client.get(f"/handoffs/results/{outcome.result.id}")
    assert page.status_code == 200 and "没有逐句读" not in page.text


def test_task_asks_to_read_every_lecture_in_parts_and_admit_gaps(env):
    _, root = _export(env)
    task = (root / "任务.md").read_text(encoding="utf-8")
    assert "分段读完" in task and "没读完：第 4 讲" in task
