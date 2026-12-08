"""第 7 轮工作包 3（问答后端）：引用密度约束、默认纯净导出、排版净化。

覆盖：
- 导出接口默认纯净版、`?clean=0` 取带出处版、`?clean=1` 仍纯净，默认文件名不再标「-纯净版」；
- `clean_citations` 合并相邻重复编号、连排超过 3 个截断、不存在编号照旧处理、代码块不受影响；
- 纯净版标题去「（课程有依据）」、推断题保留标注、连续空行压缩、空括号清理、统计行简写；
- `evidence_summary` 按证据类型计数；
- 提示词里的新引用规则与禁止标题规则；
- 多题合并的 answer_md 不再写「共 N 题：…」统计行。
"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from urllib.parse import unquote

from lecture_analyzer.conversations import QAStore
from lecture_analyzer.library import Library
from lecture_analyzer.pipeline import qa as qa_module
from lecture_analyzer.pipeline.qa import clean_citations
from lecture_analyzer.pipeline.qa_export import render_qa_docx, render_qa_markdown
from lecture_analyzer.web.qa_page import evidence_summary

from .test_qa_multi import DynamicMultiProvider, _attachment, _run_answer, _seed_course
from .test_web_analysis import _client

PROMPTS = Path(__file__).resolve().parents[1] / "src" / "lecture_analyzer" / "prompts"


# ---------- 导出接口默认纯净版 ----------


def _export_fixture() -> dict:
    """一轮 3 题的问答结果：有依据题（带 [N1]/[T1]）、推断题、未找到题各一道。"""
    return {
        "question": "整卷作业", "answer_md": "", "supplement_md": "", "found": True,
        "kps": [], "lectures": [], "scope": None,
        "evidence": {
            "N1": {"id": "N1", "label": "第3讲笔记", "name": "阿司匹林", "summary_md": "抗血凝",
                   "seq": 3, "lecture_id": 3, "note_index": 1, "t": 1000},
            "T1": {"id": "T1", "label": "第3讲转写", "name": "阿司匹林", "text": "记住三段剂量",
                   "seq": 3, "lecture_id": 3, "t": 1000},
        },
        "attachments": [], "models": {"retrieve": "m", "answer": "m"}, "note": "",
        "multi": True, "question_count": 3,
        "questions": [
            {"index": 1, "label": "1", "question": "阿司匹林小剂量作用？", "shared": "",
             "is_choice": True, "kps": [], "answer_md": "抑制血小板聚集 [N1][T1]",
             "supplement_md": "", "choice": "B", "inferred_choice": "", "inferred_md": "",
             "basis": "course", "evidence": ["N1", "T1"], "citation_ok": True},
            {"index": 2, "label": "2", "question": "课外延伸题？", "shared": "",
             "is_choice": False, "kps": [], "answer_md": "结合通用知识推断的方向",
             "supplement_md": "", "choice": "", "inferred_choice": "", "inferred_md": "",
             "basis": "inference", "evidence": [], "citation_ok": True},
            {"index": 3, "label": "3", "question": "课程没讲的题？", "shared": "",
             "is_choice": False, "kps": [], "answer_md": "课程中没有找到依据。",
             "supplement_md": "", "choice": "", "inferred_choice": "", "inferred_md": "",
             "basis": "none", "evidence": [], "citation_ok": True},
        ],
        "coverage": {"total": 3, "grounded": 1, "inferred": 1, "missing": 1, "failed": 0},
    }


def test_v07_export_routes_default_to_clean(m1_env):
    """默认 export.md / export.docx 不带任何依据；`?clean=0` 返回带出处版，`?clean=1` 仍纯净。"""
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        QAStore(library).add(course, None, 1, "整卷作业", _export_fixture(), ["m"])
    client = _client(m1_env)

    md = client.get(f"/courses/{course.id}/qa/1/export.md")
    assert md.status_code == 200
    assert "[N1]" not in md.text and "[T1]" not in md.text
    assert "参考出处" not in md.text and "（课程有依据）" not in md.text
    assert "抑制血小板聚集" in md.text  # 正文还在，只是不带编号
    filename = unquote(md.headers["content-disposition"])
    assert "问答-1.md" in filename and "-纯净版" not in filename

    full = client.get(f"/courses/{course.id}/qa/1/export.md?clean=0")
    assert full.status_code == 200
    assert "[N1]" in full.text and "## 参考出处" in full.text and "（课程有依据）" in full.text
    full_name = unquote(full.headers["content-disposition"])
    assert "-带出处" in full_name and "问答-1" in full_name

    again = client.get(f"/courses/{course.id}/qa/1/export.md?clean=1")
    assert again.status_code == 200 and "[N1]" not in again.text and "参考出处" not in again.text

    docx_clean = client.get(f"/courses/{course.id}/qa/1/export.docx")
    assert docx_clean.status_code == 200 and docx_clean.content[:2] == b"PK"
    with zipfile.ZipFile(io.BytesIO(docx_clean.content)) as zf:
        assert zf.testzip() is None
        xml_clean = zf.read("word/document.xml").decode("utf-8")
    assert "[N1]" not in xml_clean and "参考出处" not in xml_clean
    assert "（课程有依据）" not in xml_clean
    assert "-纯净版" not in unquote(docx_clean.headers["content-disposition"])

    docx_full = client.get(f"/courses/{course.id}/qa/1/export.docx?clean=0")
    with zipfile.ZipFile(io.BytesIO(docx_full.content)) as zf:
        xml_full = zf.read("word/document.xml").decode("utf-8")
    assert "[N1]" in xml_full and "参考出处" in xml_full and "（课程有依据）" in xml_full


# ---------- clean_citations：合并重复与截断连排 ----------


def test_v07_clean_citations_merges_adjacent_duplicates():
    """相邻的同一个编号只留一个（连排和顿号分隔两种写法都算）。"""
    assert clean_citations("首选硝酸甘油 [N1][T1][N1]", {"N1", "T1"})[0] == "首选硝酸甘油 [N1][T1]"
    assert clean_citations("首选硝酸甘油 [N1]、[N1]", {"N1"})[0] == "首选硝酸甘油 [N1]"
    assert clean_citations("[N1]、[T1]、[N1]", {"N1", "T1"})[0] == "[N1]、[T1]"
    # 组内重复不会让其它位置的引用串味
    assert clean_citations("[N1][N1] 正文 [T1]", {"N1", "T1"})[0] == "[N1] 正文 [T1]"


def test_v07_clean_citations_caps_long_run_keeps_evidence():
    """一组连排超过 3 个只留前 3 个；被截掉的编号仍算引用过，证据不丢。"""
    valid = {"N1", "N2", "T1", "P1", "Q1"}
    text, cited = clean_citations("发病机制 [N1][N2][T1][P1][Q1]", valid)
    assert text == "发病机制 [N1][N2][T1]"
    assert cited == ["N1", "N2", "T1", "P1", "Q1"]
    # 恰好 3 个时不动
    assert clean_citations("[N1][N2][T1]", valid)[0] == "[N1][N2][T1]"


def test_v07_clean_citations_keeps_unknown_ids_behavior_and_code_blocks():
    """不存在的编号照旧删掉（并清掉悬空空格）；代码块里的编号一个都不动。"""
    assert clean_citations("正文 [N9][N1]", {"N1"})[0] == "正文 [N1]"
    assert clean_citations("正文 [N9]。", {"N1"})[0] == "正文。"
    code = "正文 [N1][N1]\n```\n[N1][N1][N1]\n```"
    assert clean_citations(code, {"N1"})[0] == "正文 [N1]\n```\n[N1][N1][N1]\n```"


# ---------- 纯净版排版净化 ----------


def test_v07_clean_markdown_titles_blank_lines_and_empty_parens():
    """纯净版：有依据的题不标「（课程有依据）」、推断题保留标注、空行压缩、空括号清理。"""
    data = _export_fixture()
    data["questions"][0]["answer_md"] = "首选硝酸甘油（[N1]）\n\n\n\n- 扩张冠状动脉 [N1]"
    clean_md = render_qa_markdown("药理", data, clean=True)
    assert "（课程有依据）" not in clean_md and "## 第 1 题" in clean_md
    assert "推断（不是老师讲的）" in clean_md  # 推断题照常标注
    assert "课程中没有找到依据" in clean_md  # 未找到题照常标注
    assert "\n\n\n" not in clean_md  # 连续空行压成两个
    assert "（）" not in clean_md and "()" not in clean_md
    assert "首选硝酸甘油\n" in clean_md and "扩张冠状动脉" in clean_md

    full_md = render_qa_markdown("药理", data, clean=False)
    assert "（课程有依据）" in full_md and "[N1]" in full_md


def test_v07_clean_coverage_line_shrinks_when_all_grounded():
    """多题统计行：纯净版里全部有依据时简写为「共 N 题」。"""
    data = _export_fixture()
    data["questions"] = [data["questions"][0], {**data["questions"][0], "index": 2, "label": "2"}]
    data["coverage"] = {"total": 2, "grounded": 2, "inferred": 0, "missing": 0, "failed": 0}
    clean_md = render_qa_markdown("药理", data, clean=True)
    assert "\n共 2 题\n" in clean_md and "课程有依据 2 题" not in clean_md
    full_md = render_qa_markdown("药理", data, clean=False)
    assert "共 2 题：课程有依据 2 题" in full_md


# ---------- evidence_summary ----------


def test_v07_evidence_summary_counts_by_kind():
    """出处汇总按编号首字母统计类型，只列非零类型；没有证据时返回空串。"""
    assert evidence_summary({}) == ""
    assert evidence_summary({"N1": {}, "N2": {}, "N3": {}, "N4": {}, "N5": {},
                             "Q1": {}, "Q2": {}, "Q3": {},
                             "P1": {}, "P2": {}, "P3": {}, "P4": {}}) == "出处（12）：笔记 5 · 原话 3 · 课件 4"
    assert evidence_summary({"T1": {}, "Q1": {}}) == "出处（2）：转写 1 · 原话 1"
    # 七类都按固定顺序出现：N 笔记、T 转写、Q 原话、M 资料题、P 课件、E 例题、F 附件
    assert evidence_summary({"F1": {}, "E1": {}, "M1": {}, "N1": {}}) == "出处（4）：笔记 1 · 资料题 1 · 例题 1 · 附件 1"


# ---------- 提示词 ----------


def test_v07_answer_prompt_citation_rule_and_no_headings():
    """单题提示词：每段/每条末尾最多 1–2 个核心编号、禁止 #/##/### 标题与免责套话。"""
    prompt = (PROMPTS / "qa_answer.md").read_text(encoding="utf-8")
    assert "每段或每条要点的末尾" in prompt
    assert "最多标 1–2 个最核心的编号" in prompt
    assert "不要在句子中间频繁插编号" in prompt
    assert "不要把多个编号连排堆在一起" in prompt
    assert "同一条要点里不要重复同一个编号" in prompt
    assert "正文不要使用 #、##、### 标题" in prompt
    assert "不超过 3 列的短表" in prompt and "表格单元格里不要放依据编号" in prompt
    assert "具体如下：" in prompt and "免责声明" in prompt  # 明确禁止这两类套话
    assert "先用一两句话给出结论" in prompt  # 结论先行
    # 证据类型说明与 found/supplement 字段要求不能动
    assert "[F1]" in prompt and "found：" in prompt and "supplement_md：" in prompt


def test_v07_batch_prompt_citation_rule_and_locked_wording():
    """逐题提示词：同样的引用密度与标题规则；被锁定的 choice/basis 措辞保持不动。"""
    prompt = (PROMPTS / "qa_answer_batch.md").read_text(encoding="utf-8")
    assert "每段或每条要点的末尾" in prompt
    assert "最多标 1–2 个最核心的编号" in prompt
    assert "不要把多个编号连排堆在一起" in prompt
    assert "同一条里不要重复同一个编号" in prompt
    assert "禁止使用 #、##、### 标题" in prompt
    assert "表格单元格里不要放依据编号" in prompt
    # 红线：qa_answer_batch.md 里被 tests/test_qa_round9.py 锁定的措辞
    assert "推断出的选项只能配 basis=inference" in prompt
    assert "也可以照常填在 choice" in prompt
    assert "也不要猜选择题选项" not in prompt


# ---------- 多题合并的正文不再写统计行 ----------


def test_v07_multi_answer_md_has_no_stats_line(m1_env, monkeypatch):
    """多题合并的 answer_md 不再以「共 N 题：…」开头：页面与导出各自有 coverage 行。"""
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_course(library, m1_env.media)
        lines = ["作业", "一. 单选题（共3题，100分）",
                 "1. 急性心绞痛发作期首选速效药物是？\nA. 阿托品\nB. 硝酸甘油\nC. 青霉素\nD. 咖啡因",
                 "2. 支气管哮喘长期控制首选药物是？\nA. 吸入糖皮质激素\nB. 咖啡因\nC. 阿托品\nD. 吗啡",
                 "3. 骨质疏松基础治疗常用哪类药物？\nA. 钙剂与维生素D\nB. 阿司匹林\nC. 氯丙嗪\nD. 地西泮"]
        attachment = _attachment(m1_env.tmp_path / "choice3.txt", course.id, "\n".join(lines))
    provider = DynamicMultiProvider({1: [44], 2: [51], 3: [67]})
    result = _run_answer(m1_env, monkeypatch, provider, "回答这些选择题", attachment, course_id=course.id)
    assert result["multi"] and result["question_count"] == 3
    assert result["answer_md"].startswith("### 第 1 题")
    assert "共 3 题" not in result["answer_md"] and "课程有依据" not in result["answer_md"]
    assert result["coverage"] == {"total": 3, "grounded": 3, "inferred": 0, "missing": 0, "failed": 0}
    # 统计仍在 coverage 行里（纯净导出的标题行固定为「共 3 题」）
    markdown = render_qa_markdown("药理", result, clean=True)
    assert "\n共 3 题\n" in markdown
