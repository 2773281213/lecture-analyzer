"""第二轮包 1（后端修复）：空「其他」报告降级、连排引用对称去重、工作区出处写法、纯净导出与单题多轮导出。

覆盖：
- 旧报告只剩空白「其他」行时 `visible_groups` 返回空列表、导出降级为无分组清单，答题要求照常输出；
  有有效方案的报告不受影响；
- `clean_citations` 认空格分隔的连排引用（去重、只留前 3 个）；
- 两个工作区提示常量改用「〔第 X 讲 HH:MM〕」「〔《资料名》第 P 页〕」六角括号写法；
- 纯净导出同时去掉引用编号与文字出处，不留孤立的「、」「，」与空括号，填空题的全角空括号保留；
- 单题多轮对话默认导出整段、`?clean=0` 给合并后的参考出处、`?turn=` 只导一轮；
- 单题一轮的导出结果与改动前逐字一致。
"""

from __future__ import annotations

import io
import zipfile

from lecture_analyzer.conversations import QAStore
from lecture_analyzer.library import Library
from lecture_analyzer.pipeline.qa import SCOPED_WORKSPACE_HINT, WORKSPACE_HINT, clean_citations
from lecture_analyzer.pipeline.qa_export import _strip_citations, merge_thread_questions, render_qa_markdown
from lecture_analyzer.pipeline.report_render import render_report_markdown, visible_groups

from .test_qa_multi import _seed_course
from .test_web_analysis import _client

# ---------- 报告：只剩空白「其他」行的旧报告降级为无分组 ----------


def _blank_other_report(**extra) -> dict:
    """真实旧报告的样子（发酵学 /reports/1）：方案里 3 条空白「其他」行，另有一个 5 个考点的「其他」组。"""
    result = {
        "version": 3, "course": "发酵学", "generated_at": "2026-12-01T10:00:00",
        "models": [{"profile": "agy_gemini", "model": "gemini-4-neon", "error": "", "note": ""}],
        "scope": {"lectures": [], "materials": []}, "warnings": [],
        "plan_form": "", "answer_rules": [{"type": "简答题", "text": "按要点编号作答"}],
        "plan_table": [{"name": "其他", "count": 0, "points_each": 0, "total_points": 0, "share": 0, "note": ""}
                       for _ in range(3)],
        "groups": [{"type": "其他", "ranks": [1, 2, 3, 4, 5]}],
        "points": [{"rank": index, "key": index, "name": f"考点{index}", "chapter": "总论", "priority": 2,
                    "types": ["其他"], "summary_md": "完整要点", "lectures": [1], "brief_md": f"- 速记{index}"}
                   for index in range(1, 6)],
        "excluded": [],
    }
    result.update(extra)
    return result


def test_blank_other_report_degrades_to_ungrouped_export():
    """只剩空白「其他」行的旧报告：不按题型分组，导出走无分组「## 1.」清单，答题要求仍然输出。"""
    result = _blank_other_report()
    assert visible_groups(result) == []
    markdown = render_report_markdown("考前报告", result)
    assert "## 其他" not in markdown and "其他 · 5 个考点" not in markdown
    assert "## 1. 考点1 ★★" in markdown and "## 5. 考点5 ★★" in markdown
    assert "### 1." not in markdown  # 没有按组内重新编号
    # 不分组时「其他」只会来自旧方案的空白占位题型，没有信息量，不写；真实题型照常写「可能题型：」
    assert "可能题型：其他" not in markdown and "可能题型" not in markdown
    mixed = _blank_other_report(points=[{"rank": 1, "key": 1, "name": "考点1", "chapter": "总论", "priority": 2,
                                         "types": ["其他", "简答题"], "summary_md": "完整要点", "lectures": [1],
                                         "brief_md": "- 速记1"}])
    assert "可能题型：简答题" in render_report_markdown("考前报告", mixed)
    assert "**答题要求**" in markdown and "［简答题］按要点编号作答" in markdown
    assert "- 速记1" in markdown


def test_plan_report_still_groups_normally():
    """有有效方案行的报告不受影响：「其他」空白行进过滤、其余题型照常分组。"""
    result = _blank_other_report(
        plan_form="闭卷笔试",
        plan_table=[{"name": "其他", "count": 0, "points_each": 0, "total_points": 0, "share": 0, "note": ""},
                    {"name": "简答题", "count": 4, "points_each": 10, "total_points": 40, "share": 1.0,
                     "note": ""}],
        groups=[{"type": "其他", "ranks": []}, {"type": "简答题", "ranks": [1, 2]}],
        points=[{"rank": index, "key": index, "name": f"考点{index}", "chapter": "总论", "priority": 3,
                 "types": ["简答题"], "summary_md": "完整要点", "lectures": [1], "brief_md": f"- 速记{index}"}
                for index in (1, 2)],
    )
    assert [group["type"] for group in visible_groups(result)] == ["简答题"]
    markdown = render_report_markdown("考前报告", result)
    assert "## 简答题（4 题 × 10 分 = 40 分，占 100%）" in markdown
    assert "### 1. 考点1 ★★★" in markdown and "### 2. 考点2 ★★★" in markdown
    assert "## 其他" not in markdown and "| 其他 |" not in markdown


# ---------- 问答：连排引用认空格分隔 ----------


def test_clean_citations_space_separated_runs():
    """空格分隔和顿号分隔一样：重复编号只留一个，一组超过 3 个只留前 3 个，被截掉的仍算引用过。"""
    assert clean_citations("[N1] [N1]", {"N1"})[0] == "[N1]"
    text, cited = clean_citations("机制 [N1] [T1] [Q1] [P1]", {"N1", "T1", "Q1", "P1"})
    assert text == "机制 [N1] [T1] [Q1]"
    assert cited == ["N1", "T1", "Q1", "P1"]
    # 恰好 3 个时保持原样（空格分隔形态不被改写）
    assert clean_citations("[N1] [T1] [Q1]", {"N1", "T1", "Q1"})[0] == "[N1] [T1] [Q1]"
    # 引用之间的普通文字不会把两组串成一组
    assert clean_citations("[N1] 和 [T1] [T1]", {"N1", "T1"})[0] == "[N1] 和 [T1]"


# ---------- 问答：工作区文字出处改用六角括号 ----------


def test_workspace_hints_use_corner_bracket_sources():
    """两个提示常量要求用「〔第 X 讲 HH:MM〕」注明出处，不再要求旧的圆括号写法；锁定措辞保留。"""
    assert "〔第 X 讲 HH:MM〕" in WORKSPACE_HINT and "〔《资料名》第 P 页〕" in WORKSPACE_HINT
    assert "（第 X 讲 HH:MM）" not in WORKSPACE_HINT and "（《资料名》第 P 页）" not in WORKSPACE_HINT
    assert "只写在句末" in WORKSPACE_HINT and "不要写进标题和表格单元格" in WORKSPACE_HINT

    assert "〔第 {seq} 讲 HH:MM〕" in SCOPED_WORKSPACE_HINT
    assert "〔第 4 讲 HH:MM〕" in SCOPED_WORKSPACE_HINT.format(seq=4)
    assert "（第 {seq} 讲 HH:MM）" not in SCOPED_WORKSPACE_HINT
    assert "只写在句末" in SCOPED_WORKSPACE_HINT
    # 被 tests/test_qa_round8.py 锁定的两处措辞原样保留
    scoped = SCOPED_WORKSPACE_HINT.format(seq=4)
    assert "lectures/04_*/" in scoped
    assert "严禁查阅其他讲次文件夹、`INDEX.md` 或 `materials/`" in scoped


# ---------- 问答导出：纯净版去掉引用编号与文字出处 ----------


def _single_question_data() -> dict:
    return {
        "question": "作用机制？",
        "answer_md": ("见（[N1]、[T2]）。依据 [N1]，[T2]。结论〔第 3 讲 12:34〕。"
                      "旧写法（第 3 讲 12:34）。填空（\u3000）"),
        "supplement_md": "", "found": True, "kps": [], "lectures": [3], "scope": None,
        "evidence": {
            "N1": {"id": "N1", "label": "第3讲笔记", "name": "阿司匹林", "summary_md": "抗血凝",
                   "seq": 3, "lecture_id": 3, "note_index": 1, "t": None},
            "T2": {"id": "T2", "label": "第3讲转写", "name": "阿司匹林", "text": "原文", "seq": 3,
                   "lecture_id": 3, "t": None},
        },
        "attachments": [], "models": {"retrieve": "m", "answer": "m"}, "note": "",
    }


def test_clean_export_strips_citations_and_text_sources():
    """纯净版连排引用与文字出处都清干净，不留孤立的「、」「，」与空括号；填空题的全角空括号保留。"""
    data = _single_question_data()
    cleaned = _strip_citations(data["answer_md"], data["evidence"])
    assert cleaned == "见。依据。结论。旧写法。填空（\u3000）"

    markdown = render_qa_markdown("药理", data, clean=True)
    assert "[N1]" not in markdown and "[T2]" not in markdown
    assert "〔第 3 讲" not in markdown and "（第 3 讲" not in markdown
    for orphan in ("、。", "，。", "（）", "()", "（、）"):
        assert orphan not in markdown

    # 带出处版保持原样：编号、新旧两种文字出处都在
    full = render_qa_markdown("药理", data, clean=False)
    assert "[N1]" in full and "[T2]" in full
    assert "〔第 3 讲 12:34〕" in full and "（第 3 讲 12:34）" in full and "填空（\u3000）" in full


# ---------- 问答导出：单题多轮整段导出 ----------


def _single_turn_result(question: str, answer: str, evidence_id: str, seq: int, lecture_id: int) -> dict:
    return {
        "question": question, "answer_md": answer, "supplement_md": "", "found": True,
        "kps": [], "lectures": [seq], "scope": None,
        "evidence": {evidence_id: {"id": evidence_id, "label": f"第{seq}讲笔记", "name": "阿司匹林",
                                   "summary_md": "抗血凝", "seq": seq, "lecture_id": lecture_id,
                                   "note_index": 1, "t": None}},
        "attachments": [], "models": {"retrieve": "m", "answer": "m"}, "note": "",
    }


def _seed_two_round_thread(env) -> tuple[int, int, int, int]:
    """建一门课与一段两轮单题问答（两轮都引用 N1 但指向不同讲，导出时第二轮应重编为 N2）。"""
    with Library(env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, env.media)
        lectures = {lecture.seq: lecture for lecture in library.lectures(course)}
        store = QAStore(library)
        first = store.add(course, None, 1, "小剂量阿司匹林的作用？",
                          _single_turn_result("小剂量阿司匹林的作用？", "抑制血小板聚集 [N1]", "N1", 3,
                                              lectures[3].id), ["m"])
        second = store.add(course, None, 1, "大剂量阿司匹林的作用？",
                           _single_turn_result("大剂量阿司匹林的作用？", "解热镇痛 [N1]", "N1", 8,
                                               lectures[8].id), ["m"])
    return course.id, first, second, 1


def test_two_round_single_thread_exports_every_round(m1_env):
    """单题两轮对话：默认 export.md / export.docx 同时包含两轮问答且不带引用；clean=0 给合并后的参考出处。"""
    course_id, first_id, _second_id, thread = _seed_two_round_thread(m1_env)
    client = _client(m1_env)

    md = client.get(f"/courses/{course_id}/qa/{thread}/export.md")
    assert md.status_code == 200
    assert "## 第 1 问：小剂量阿司匹林的作用？" in md.text
    assert "## 第 2 问：大剂量阿司匹林的作用？" in md.text
    assert "抑制血小板聚集" in md.text and "解热镇痛" in md.text
    assert "[N1]" not in md.text and "[N2]" not in md.text and "参考出处" not in md.text

    docx_clean = client.get(f"/courses/{course_id}/qa/{thread}/export.docx")
    assert docx_clean.status_code == 200 and docx_clean.content[:2] == b"PK"
    with zipfile.ZipFile(io.BytesIO(docx_clean.content)) as archive:
        assert archive.testzip() is None
        xml_clean = archive.read("word/document.xml").decode("utf-8")
    assert "第 1 问：小剂量阿司匹林的作用？" in xml_clean
    assert "第 2 问：大剂量阿司匹林的作用？" in xml_clean
    assert "抑制血小板聚集" in xml_clean and "解热镇痛" in xml_clean
    assert "[N1]" not in xml_clean and "参考出处" not in xml_clean

    full = client.get(f"/courses/{course_id}/qa/{thread}/export.md?clean=0")
    assert full.status_code == 200
    assert "## 第 1 问" in full.text and "## 第 2 问" in full.text
    assert "## 参考出处" in full.text and "**[N1]**" in full.text and "**[N2]**" in full.text
    assert "解热镇痛 [N2]" in full.text  # 第二轮冲突的编号已重编

    with zipfile.ZipFile(io.BytesIO(client.get(
            f"/courses/{course_id}/qa/{thread}/export.docx?clean=0").content)) as archive:
        xml_full = archive.read("word/document.xml").decode("utf-8")
    assert "参考出处" in xml_full and "[N1]" in xml_full and "[N2]" in xml_full

    only_first = client.get(f"/courses/{course_id}/qa/{thread}/export.md?turn={first_id}")
    assert only_first.status_code == 200
    assert "小剂量阿司匹林的作用" in only_first.text and "抑制血小板聚集" in only_first.text
    assert "大剂量" not in only_first.text and "## 第 2 问" not in only_first.text


def test_single_round_single_thread_export_is_unchanged(m1_env):
    """只有一轮的单题对话：导出数据与改动前完全一致（扁平结构、无 turns），Markdown 逐字相同。"""
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        lecture = {item.seq: item for item in library.lectures(course)}[3]
        store = QAStore(library)
        store.add(course, None, 1, "作用机制？",
                  _single_turn_result("作用机制？", "抑制血小板聚集 [N1]", "N1", 3, lecture.id), ["m"])
        turn = store.thread(course, 1)[0]

    merged = merge_thread_questions([turn])
    assert merged == {**turn.result, "question": "作用机制？", "created_at": turn.created_at, "merged_reasks": 0}
    assert "turns" not in merged

    assert render_qa_markdown("药理", merged, clean=False) == (
        "# 药理 · 问答记录\n\n**问题**：作用机制？\n\n抑制血小板聚集 [N1]\n\n"
        "## 参考出处\n\n- **[N1]** 笔记「阿司匹林」（第3讲）\n"
    )
    cleaned = render_qa_markdown("药理", merged, clean=True)
    assert "[N1]" not in cleaned and "参考出处" not in cleaned and "抑制血小板聚集" in cleaned
