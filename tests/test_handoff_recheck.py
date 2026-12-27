"""交给 AI 整理：★ 依据核对、「课内没有讲清」检索验证与扫描词表回归测试。"""

from __future__ import annotations

import re
from dataclasses import replace

import pytest

from lecture_analyzer.handoff import importer
from lecture_analyzer.handoff.check import missing_tokens, report_lines
from lecture_analyzer.handoff.codexhost import CodexHostRunner
from lecture_analyzer.handoff.document import parse_document, search_terms
from lecture_analyzer.handoff.runners import LaunchRequest
from lecture_analyzer.handoff.sources import CourseSources, Hint, exam_talk
from lecture_analyzer.library import CheckedSignal, LibraryError
from lecture_analyzer.llm.base import QuotaExhaustedError
from lecture_analyzer.prompts import load_prompt

from .test_handoff import (  # noqa: F401 —— env、client 是夹具
    SENTENCES, Judge, _check, _export, _import, _kinds, _library, _with_sentences, client, env,
)
from .test_handoff_safety import _add_lecture, _hints, _signal, _states

METHOD = "# 标题\n### {title}\n- 内容 [[L3 S50]]\n- 考法：{method} [[L3 S60]]\n### 别的 [[H1]]\n- 会考 [[L3 S5]]\n"


def _issues(report, kind: str) -> list[tuple[int, str]]:
    return [(issue.line, issue.detail) for issue in report.issues if issue.kind == kind]


# ---------- 1. ★ 和「老师说…」 ----------


@pytest.mark.parametrize(("title", "method", "problem"), [
    ("★ 1. 经典剂量实验（第3章，老师说必考）", "老师说期末会出一样的题", "老师说的是延伸实验"),
    ("★ 3. 稳态浓度（第7章，老师说必考）", "老师说期末考试占60%", "只说了占分"),
    ("★ 4. 受体分类（第6章，老师说必考）", "老师说如果出题可能会给图选名称", "老师只说可能，标题写成必考"),
    ("★ 1. 不考的章节（老师说必考）", "老师说有几章是不考的", "说的是不考"),
])
def test_exam_style_line_is_judged_together_with_the_title(env, title, method, problem):
    _with_sentences(env, {5: SENTENCES[4], 25: "前文讲的实验", 60: "老师的原话"})
    text = METHOD.format(title=title, method=method)
    judge = Judge(claim_rules={method: {"ok": False, "topic": "另一件事", "problem": problem}})
    report = _check(env, text, judge)
    (line, detail), = _issues(report, "star")
    assert line == 2 and problem in detail and "另一件事" in detail and not report.passed
    asked, = judge.claim_batches
    assert "老师说必考" in asked and method in asked and "老师的原话" in asked and "前文讲的实验" in asked  # 标题、考法、前后文
    assert _check(env, text, Judge()).passed


def test_all_exam_style_lines_go_into_one_request(env):
    text = "# 标题\n" + "".join(f"### ★ {n}. 考点{n}\n- 考法：老师说会考 [[L3 S5]]\n" for n in range(1, 6)) + "### 别的 [[H1]]\n- 会考 [[L3 S5]]\n"
    judge = Judge()
    assert _check(env, text, judge).passed
    assert len(judge.claim_batches) == 1 and judge.claim_batches[0].count("## 考点 ") == 5


def test_exam_style_prompt_covers_the_known_tricks():
    prompt = load_prompt("handoff_check_claims")
    assert all(word in prompt for word in ("不考", "占分", "可能", "必考", "这个考点"))


def test_exam_style_line_without_an_answer_is_not_a_pass(env):
    class NoClaims(Judge):
        def _complete(self, parts, **kwargs):
            if parts[0].text.startswith("## 考点 "):
                raise QuotaExhaustedError("额度用尽")
            return super()._complete(parts, **kwargs)

    report = _check(env, METHOD.format(title="★ 甲", method="老师说会考").replace("S50", "S3").replace("S60", "S5"), NoClaims())
    assert (2, "没有判断 ★ 的依据说的是不是这个考点") in _issues(report, "unchecked") and not _issues(report, "star")


@pytest.mark.parametrize("extra", [
    "#### ★ 1.1 小考点\n- 内容 [[L3 S3]]\n", "#### 1.1 小考点（老师说必考）\n- 内容 [[L3 S3]]\n", "- ★ 小剂量 [[L3 S3]]\n",
])
@pytest.mark.parametrize("head", ["### ★ 考点A [[H1]]", "### 考点A [[H1]]"])
def test_star_belongs_on_the_topic_title_only(env, head, extra):
    """小标题、条目不能蹭上级考点的依据。"""
    report = _check(env, f"# 标题\n{head}\n- 会考 [[L3 S5]]\n{extra}", Judge())
    (line, detail), = _issues(report, "star")
    assert line == 4 and "###" in detail


@pytest.mark.parametrize("words", ["期末考", "期末大题", "考大题", "出大题", "会出题", "真题", "期中考"])
def test_more_title_words_count_as_claims(env, words):
    text = f"# 标题\n### 1. 宿主分类（{words}）{{mark}}\n- 会考 [[L3 S5]]\n### 别的 [[H1]]\n- 会考 [[L3 S5]]\n"
    assert [line for line, _ in _issues(_check(env, text.format(mark=""), Judge()), "star")] == [2]
    assert _check(env, text.format(mark=" [[H1]]"), Judge()).passed


@pytest.mark.parametrize("title", [
    "### 怎样列出题目的条件", "### 剂量（老师说不会出题）", "### 重大题材", "## 一、大题（考 2 题，备 6 个）", "## 期末考试的题型",
])
def test_ordinary_titles_are_not_claims(env, title):
    report = _check(env, f"# 标题\n{title}\n- 会考 [[L3 S5]]\n### 别的 [[H1]]\n- 会考 [[L3 S5]]\n", Judge())
    assert report.passed, _issues(report, "star")


@pytest.mark.parametrize(("answer", "star"), [
    ({"answered": False, "missed": [2]}, True),  # 漏掉的正是说会考的那句
    ({"answered": False, "missed": [99]}, True),
    ({"answered": True, "missed": [2]}, True),
    ({"answered": True, "missed": [1]}, False),
    ({"answered": True, "missed": []}, False),
])
def test_merged_hint_is_a_basis_only_through_the_sentence_about_the_exam(env, answer, star):
    _with_sentences(env, {5: "回去把第一题做了", 9: "期末会出原题"})
    with _library(env) as library:
        library.replace_signals(env.lecture_id, [CheckedSignal(_signal("homework", 3, "回去把第一题做了", [5]), True, "", [5])])
    hint, = [hint for hint in _hints(env) if hint.strong]
    assert [said.quote for said in hint.said] == ["回去把第一题做了", "期末会出原题"] and hint.says_tested
    report = _check(env, "# 标题\n### ★ 甲 [[H1]]\n- 内容 [[L3 S5]]\n", Judge(hint_rules={"甲": answer}))
    assert bool(_issues(report, "star")) is star


def test_weak_hint_that_mentions_the_exam_does_not_block_forever(env):
    """强度低、不要求回应，但原话说了会考：拿它标 ★ 也要问模型，不能永远停在「没有判断」。"""
    _with_sentences(env, {5: SENTENCES[4], 60: "期末", 61: "会出原"})
    with _library(env) as library:
        library.replace_signals(env.lecture_id, [CheckedSignal(_signal("exam_hint", 2, "期末会出原题", [60, 61]), True, "", [60, 61])])
    weak, = [hint for hint in _hints(env) if not hint.strong and hint.says_tested]
    text = f"# 标题\n### 别的 [[H1]]\n- 会考 [[L3 S5]]\n### ★ 甲 [[H{weak.number}]]\n- 内容 [[L3 S60]]\n"
    assert _check(env, text, Judge()).passed
    wrong = _check(env, text, Judge(hint_rules={"甲": {"answered": False, "topic": "别的事"}}))
    assert [line for line, _ in _issues(wrong, "star")] == [4]


def test_hint_records_from_older_packages_keep_their_basis():
    old = {"number": 1, "type": "exam_hint", "strength": 3, "seq": 1, "start": 5, "end": 5, "ms": 0, "quote": "这张图要会看", "meaning": "",
           "point": "", "valid": True, "strong": True, "said": [{"start": 5, "end": 5, "ms": 0, "quote": "这张图要会看", "meaning": ""}]}
    assert Hint.from_dict(old).says_tested and not Hint.from_dict({**old, "type": "homework"}).says_tested


# ---------- 2. 「课内没有讲清」 ----------


@pytest.mark.parametrize("text", [
    "曲线甲：课件未说明", "曲线甲：老师未说明对应的药物", "这一步课内未涉及", "课件中没有说明", "资料未记载", "课内不详", "课件中暂无相关说明",
    "课内未能确定", "转写中未出现", "图甲对应的药物没有写明", "图乙没有给出名称", "对应的药物：未说明", "课件与讲课都没有。",
    "没有在课件里写明原因", "老师没讲这一步", "课件和讲课都没有写明对应的药物", "课内没有讲清", "整门课都没有详细解释", "图中未标出药物名称",
    "课件里查不到这个数", "对应哪种药物，没有讲清",
])
def test_ways_to_say_the_course_does_not_cover_it(text):
    assert parse_document(f"# 标题\n- {text} [[L1 S1]]\n")[1].not_covered


@pytest.mark.parametrize("text", [
    "患者早期没有提到发烧症状", "文献中没有提到这种药物", "细胞没有给出明显的电生理反应", "该实验没有写明培养温度", "机制不详",
    "老师说这种反应没有明确的季节性", "老师说患者没有提到发烧", "老师指出病历没有记载接触史", "老师强调早期没有出现症状", "图甲中没有出现沉淀", "老师没有给出这道题的答案", "老师未公布答案",
    "课内提到的这种化合物没有手性", "老师没说会考", "该物质没有活性基团", "课件没有标准答案", "给药后未出现症状", "血药浓度不明确时再测一次",
])
def test_ordinary_sentences_do_not_need_search_words(text):
    assert not parse_document(f"# 标题\n- {text} [[L1 S1]]\n")[1].not_covered


def test_search_words_may_be_separated_by_slashes():
    expected = ["持续作用", "지속 작용", "steady state"]
    assert search_terms("[[搜过 持续作用 / 지속 작용 / steady state]]") == expected
    assert search_terms("[[M16 P12; 搜过 持续作用 | 지속 작용／steady state]]") == expected


NOT_COVERED = ("# 标题\n### 效应曲线 [[H1]]\n- 曲线甲：先快升后平稳 [[L3 S5]]\n"
               "- 曲线甲对应的药物：课内没有讲清 [[L3 S5]] [[搜过 持续作用；지속 작용]]\n")
ELSEWHERE = {5: SENTENCES[4], 68: "前面那张先快升的图", 70: "丙药后来进入 지속작용", 90: "持续作用需要维持给药"}


def test_search_hits_that_do_cover_it_block_the_import(env):
    """写了「曲线甲没有讲清」，别处其实讲到了，核对必须拦截。"""
    _with_sentences(env, ELSEWHERE)
    judge = Judge(search_rules={"曲线甲对应的药物": {"told": [1], "problem": "老师说丙药就是那张图"}})
    report = _check(env, NOT_COVERED, judge)
    (line, detail), = _issues(report, "told")
    assert line == 4 and "L3 S70" in detail and "老师说丙药就是那张图" in detail and "L3 S90" not in detail and not report.passed
    asked, = judge.search_batches
    assert "前面那张先快升的图" in asked and "曲线甲：先快升后平稳" in asked and "(2) " in asked  # 命中处的前后文、考点里的其他内容
    assert "L3 S70" in "\n".join(report_lines(report))
    assert _check(env, NOT_COVERED, Judge()).passed  # 模型看过，都没讲到


def test_all_searches_go_into_one_request_and_no_hit_needs_none(env):
    _with_sentences(env, ELSEWHERE)
    judge = Judge()
    more = "- 曲线乙对应的药物：课内没有讲清 [[L3 S5]] [[搜过 持续作用]]\n- 曲线丙：课件未说明 [[L3 S5]] [[搜过 不存在的词]]\n"
    assert _check(env, NOT_COVERED + more, judge).passed
    assert len(judge.search_batches) == 1 and judge.search_batches[0].count("## 说法 ") == 2


@pytest.mark.parametrize("told", [None, [99]])
def test_search_hits_nobody_judged_are_not_a_pass(env, told):
    _with_sentences(env, ELSEWHERE)
    provider = Judge(search_rules={"曲线甲": {"told": told}}) if told else None
    report = _check(env, NOT_COVERED, provider)
    assert any(line == 4 and "搜到" in detail for line, detail in _issues(report, "unchecked")) and not report.passed


def test_words_that_are_everywhere_must_be_narrowed(env):
    _with_sentences(env, {5: SENTENCES[4], **{n * 5: "持续作用" for n in range(2, 130)}}, total=700)
    judge = Judge()
    report = _check(env, NOT_COVERED, judge)
    (line, detail), = _issues(report, "unsearched")
    assert line == 4 and "换更具体的词" in detail and not judge.search_batches


def test_result_page_opens_the_search_hits(env, client):
    _with_sentences(env, ELSEWHERE)
    _, root = _export(env)
    page = client.get(f"/handoffs/results/{_import(env, root, NOT_COVERED).result.id}").text
    assert re.search(r"<details[^>]* open>\s*<summary>写了「课内没有讲清」", page)
    none = _import(env, root, NOT_COVERED.replace("持续作用；지속 작용", "不存在的词")).result
    assert re.search(r'<details class="fold">\s*<summary>写了「课内没有讲清」', client.get(f"/handoffs/results/{none.id}").text)


# ---------- 3. 扫描词表 ----------


@pytest.mark.parametrize("text", [
    "期末会出一样的题", "期末会出这道题", "期末会出类似的计算题", "期末出大题", "这个期末必出", "考试的时候会出这个", "考试的时候会问到这个",
    "考试就考这个", "期末会出一道计算题", "我出卷子的时候会放这道题", "卷子上会有这道题", "试卷里肯定有这个", "历年真题考过好几次",
    "往年真题里考过", "期末会让你画这个图",
    "이건 시험에서 물어볼 거예요.", "시험에서 꼭 물어봅니다.", "이 부분은 시험에서 나와요.", "시험 볼 때 이거 나와요.", "이 그림 그대로 냅니다.",
    "이 문제 똑같이 나옵니다.", "이거 그대로 나올 거예요.", "이건 문제로 나와요.", "이 부분을 문제로 냅니다.", "이거 단답형으로 낼게요.",
    "이 부분은 논술형으로 나옵니다.", "계산 문제로 나와요.", "기말에 이거 나와요.", "기말에 꼭 낼게요.", "이 부분은 시험에 들어가요.",
    "이건 시험에 포함됩니다.", "시험 때 이거 나와요.", "시험으로 낼게요.", "여기서 한 문제 나와요.",
    # 补充句式
    "往届也出过主观题。", "考试中也可能有类似问题的出现", "这次考试的时候肯定有计算题", "要是出考试题的话",
])
def test_more_ways_to_say_it_will_be_tested(text):
    assert exam_talk(text) == "direct" and _tested(text)


@pytest.mark.parametrize("text", [
    "这道题不用考", "这部分不纳入考试范围", "这一节不在考试范围内", "这块不算考试分",
    "시험에 안 들어가요.", "시험에서 제외됩니다.", "이거는 시험 안 봐요.",
])
def test_not_tested_must_be_answered_but_is_no_basis(text):
    assert exam_talk(text) == "direct" and not _tested(text)


def _tested(text: str) -> bool:
    return Hint.from_dict({"number": 1, "type": "scan", "strength": 3, "seq": 1, "start": 1, "end": 1, "ms": 0, "quote": text,
                           "meaning": "", "point": "", "valid": True}).says_tested


@pytest.mark.parametrize(("text", "level"), [
    ("可能会出现出血热症状", ""), ("临床试验结果如图所示", ""), ("임상 시험에서 나온 결과입니다", ""), ("임상 시험에 포함됩니다", ""),
    ("시험관에서 배양합니다", ""), ("공시험 값 0.5ml 들어갔다", ""), ("이 실험을 그대로 합니다", ""), ("这个问题不用考虑", ""),
    ("中间에 나와요", ""), ("我们出一个计算题来练习一下", ""),
    ("考试时间定在周五", "mention"), ("考试中出现错误", "mention"), ("시험에서 나온 결과", "mention"),
])
def test_new_words_do_not_catch_ordinary_sentences(text, level):
    assert exam_talk(text) == level


# ---------- 4. 其余 ----------


def test_a_hint_marked_on_several_topics_is_judged_for_each(env):
    text = "# 标题\n### 假考点A [[H1]]\n- 不相干 [[L3 S3]]\n### 真考点B [[H1]]\n- 会考的内容 [[L3 S5]]\n"
    judge = Judge(hint_rules={"假考点A": {"answered": False, "topic": "会考的那道题", "problem": "写的是别的"}})
    report = _check(env, text, judge)
    status = next(status for status in report.hints if status.hint.number == 1)
    assert status.state == "covered" and status.headings == ["真考点B"]
    (line, detail), = _issues(report, "hint_wrong")
    assert line == 2 and "写的是别的" in detail and not report.passed
    assert len(judge.hint_batches) == 1  # 分开问，但还是一个请求


def test_sentences_of_one_hint_may_be_answered_in_different_topics(env):
    _with_sentences(env, {5: "半衰期计算期末出论述题", 17: "代谢通路出简答题"})
    with _library(env) as library:
        library.replace_signals(env.lecture_id, [])
    text = "# 标题\n### 半衰期计算 [[H1]]\n- 甲 [[L3 S5]]\n### 代谢通路 [[H1]]\n- 乙 [[L3 S17]]\n"
    split = {"# 半衰期计算": {"answered": True, "missed": [2]}, "# 代谢通路": {"answered": True, "missed": [1]}}
    report = _check(env, text, Judge(hint_rules=split))
    assert report.passed and _states(report) == ["covered"]
    report = _check(env, text, Judge(hint_rules={**split, "# 代谢通路": {"answered": True, "missed": [2]}}))
    assert _states(report) == ["wrong"] and "代谢通路出简答题" in _issues(report, "hint_wrong")[0][1]


def test_marks_on_a_section_title_do_not_count(env):
    judge = Judge()
    report = _check(env, "# 标题\n## 论述题 [[H1]]\n### 甲\n- 会考 [[L3 S5]]\n", judge)
    assert _states(report) == ["missing"] and not report.passed and not judge.hint_batches
    assert _check(env, "# 标题\n## 需要留意的地方\n- 会考 [[L3 S5]] [[H1]]\n", Judge()).passed  # 直接写在大节下面的条目可以


def test_judge_sees_which_lecture_a_passage_is_from(env):
    _add_lecture(env, 9, "别的讲", ["普通内容"] * 5)
    judge = Judge()
    report = _check(env, f"# 标题\n### 甲 [[H1]]\n- 第9讲把剂量听错了 [[L9 S3; M{env.m} P1]]\n", judge)
    assert "第 9 讲】" in judge.batches[0] and "第1章 课件」】" in judge.batches[0]
    assert report.passed and "tokens" not in _kinds(report)
    header = next(line for line in judge.batches[0].splitlines() if "第1章 课件」】" in line)
    quoted = _check(env, env.good, Judge({"中剂量": {"evidence": [header]}}))
    assert "evidence" in _kinds(quoted)  # 程序加的抬头不是原文，不能当依据


def test_new_hint_without_a_position_is_not_hidden_by_one_at_the_start(env):
    _with_sentences(env, {1: "期末考这个图"})
    with _library(env) as library:
        library.replace_signals(env.lecture_id, [])
        sources = CourseSources(library, library.course_by_id(env.course_id))
        record = sources.hint_record(sources.hints())
        library.replace_signals(env.lecture_id, [CheckedSignal(_signal("exam_hint", 3, "另一张图也会考", []), True, "", [])])
        sources = CourseSources(library, library.course_by_id(env.course_id))
        assert [(hint.start, hint.quote) for hint in sources.added_hints(record)] == [(0, "另一张图也会考")]


def test_forced_word_lists_problems_that_belong_to_no_line(env):
    _, root = _export(env)
    (root / "成品.md").write_text(env.good, encoding="utf-8")
    text = importer.final_markdown(importer.run_import(env.cfg, root, judges=[], force=True).result)
    head = text.split("## ", 1)[0]
    assert "个标题没有核对" in head and "没有判断写的是不是老师说的这件事" in head and "H1" not in head


def test_codexhost_explains_a_missing_package(tmp_path):
    request = LaunchRequest(harness="claude-code", package=tmp_path / "没有了", title="t", opening="o")
    for call in (lambda: CodexHostRunner().start(request), lambda: CodexHostRunner().resume(request, {"thread_id": "x"}, "意见")):
        with pytest.raises(LibraryError):
            call()


@pytest.mark.parametrize(("text", "excerpt", "missing"), [
    ("4 种", "인터넷에서 찾았다", ["4"]), ("2 种", "막으로 둘러싸여 있다", ["2"]), ("3 种", "데이터셋", ["3"]),
    ("2 种", "둘은 다르다", []), ("3 种", "셋으로 나눈다", []), ("1 种", "하나입니다", []), ("4 种", "넷", []),
])
def test_korean_numbers_inside_other_words_do_not_count(text, excerpt, missing):
    assert missing_tokens(text, excerpt) == missing


@pytest.mark.parametrize("tail", ["$$\n[[L3 S5]] [[搜过 滴度；titer]]", "$$ [[L3 S5]]\n[[搜过 滴度；titer]]"])
def test_search_words_after_a_formula_are_kept(tail):
    entry = parse_document(f"# 标题\n$$\na = b\n{tail}\n")[1]
    assert entry.searched == ["滴度", "titer"] and [cite.label for cite in entry.cites] == ["L3 S5"]


# ---------- 5. 复查时改坏了没被发现的两处 ----------


def test_titles_nobody_judged_are_not_a_pass(env):
    class NoTitles(Judge):
        def _answer(self, label, text):
            return '{"verdicts": []}' if label == "标题" else super()._answer(label, text)

    report = _check(env, env.good, NoTitles())
    assert [issue.detail for issue in report.issues if issue.blocking] == ["有 3 个标题没有核对"] and not report.passed


def test_hints_that_moved_with_the_transcript_are_not_new(env):
    """前面插了 10 句，旧提示的句号整体后移；同样的话在后面又说了一遍，才算新的。"""
    _with_sentences(env, {20: "这个会考", 60: "期末出论述题"})
    with _library(env) as library:
        library.replace_signals(env.lecture_id, [])
        sources = CourseSources(library, library.course_by_id(env.course_id))
        record = sources.hint_record(sources.hints())
    _with_sentences(env, {30: "这个会考", 70: "期末出论述题"})
    with _library(env) as library:
        assert CourseSources(library, library.course_by_id(env.course_id)).added_hints(record) == []
    _with_sentences(env, {30: "这个会考", 70: "期末出论述题", 110: "这个会考"})
    with _library(env) as library:
        added = CourseSources(library, library.course_by_id(env.course_id)).added_hints(record)
    assert [hint.start for hint in added] == [110]


def test_changed_rules_drop_old_verdicts():
    from lecture_analyzer.handoff import check
    assert check.JUDGE_VERSION == "5"
