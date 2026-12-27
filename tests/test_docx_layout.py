"""Word 导出的版式：页面设置、页码、标题与下段同页，以及 AI 整理成品用的紧凑版式；附任务说明的关键要求。"""

from __future__ import annotations

import io
import zipfile
from xml.etree import ElementTree as ET

import pytest

from lecture_analyzer.docx_render import markdown_to_docx
from lecture_analyzer.handoff.document import clean_markdown
from lecture_analyzer.pipeline.qa_export import render_qa_docx
from lecture_analyzer.prompts import load_prompt

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def _part(payload: bytes, name: str) -> ET.Element:
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        return ET.fromstring(archive.read(name))


def _paragraphs(payload: bytes) -> list[ET.Element]:
    return list(_part(payload, "word/document.xml").iter(f"{W}p"))


def _runs(paragraph: ET.Element) -> list[tuple[str, bool]]:
    return [("".join(node.text or "" for node in run.iter(f"{W}t")), run.find(f"{W}rPr/{W}b") is not None)
            for run in paragraph.iter(f"{W}r")]


def _item(text: str) -> list[tuple[str, bool]]:
    return _runs(_paragraphs(markdown_to_docx(f"- {text}\n", compact=True))[0])


def _qa_docx() -> bytes:
    return render_qa_docx("病毒学", {"question": "问题", "questions": [], "evidence": {}})


@pytest.mark.parametrize("payload", [
    markdown_to_docx("# 课程 · 总复习\n\n正文\n"),
    markdown_to_docx("# 成品\n\n- 关键词：内容\n", compact=True),
    _qa_docx(),
], ids=["普通", "紧凑", "问答"])
def test_every_export_has_a4_page_setup_and_page_number(payload):
    """缺了页面设置，Word 会套用默认行网格把行距撑大；docGrid 不能带 type。"""
    body = _part(payload, "word/document.xml").find(f"{W}body")
    section = body[-1]
    assert section.tag == f"{W}sectPr" and len(body.findall(f"{W}sectPr")) == 1
    size = section.find(f"{W}pgSz")
    assert (size.get(f"{W}w"), size.get(f"{W}h")) == ("11906", "16838")
    assert f"{W}type" not in section.find(f"{W}docGrid").attrib
    target = section.find(f"{W}footerReference").get(f"{R}id")
    links = {link.get("Id"): link.get("Target") for link in _part(payload, "word/_rels/document.xml.rels")}
    field = next(_part(payload, f"word/{links[target]}").iter(f"{W}fldSimple"))
    assert field.get(f"{W}instr").strip() == "PAGE"
    declared = {node.get("PartName") for node in _part(payload, "[Content_Types].xml")}
    assert {f"/word/{name}" for name in links.values()} <= declared


@pytest.mark.parametrize("compact", [False, True])
def test_headings_stay_with_the_next_paragraph(compact):
    payload = markdown_to_docx("# 标题\n\n#### 四级小标题\n\n正文\n", compact=compact)
    styles = [style for style in _part(payload, "word/styles.xml").findall(f"{W}style")
              if style.get(f"{W}type") == "paragraph"]
    assert len(styles) == 3 and all(style.find(f"{W}pPr/{W}keepNext") is not None for style in styles)
    small, text = _paragraphs(payload)[1:3]
    assert small.find(f"{W}pPr/{W}keepNext") is not None and text.find(f"{W}pPr/{W}keepNext") is None


def test_tables_fit_the_page():
    """表格总宽不能超过正文宽度，否则右边会伸出页边距。"""
    payload = markdown_to_docx("| 甲 | 乙 | 丙 |\n| --- | --- | --- |\n| 1 | 2 | 3 |\n")
    document = _part(payload, "word/document.xml")
    margins = next(document.iter(f"{W}pgMar"))
    usable = 11906 - int(margins.get(f"{W}left")) - int(margins.get(f"{W}right"))
    assert sum(int(column.get(f"{W}w")) for column in document.iter(f"{W}gridCol")) <= usable


def test_compact_uses_real_bullets_and_smaller_type():
    markdown = "# 标题\n\n- 第一条：内容\n  - 下一层\n"
    normal, compact = markdown_to_docx(markdown), markdown_to_docx(markdown, compact=True)
    levels = [node.get(f"{W}val") for node in _part(compact, "word/document.xml").iter(f"{W}ilvl")]
    assert levels == ["0", "1"] and "•" not in "".join(text for p in _paragraphs(compact) for text, _ in _runs(p))
    sizes = [int(_part(payload, "word/styles.xml").find(f"{W}docDefaults//{W}sz").get(f"{W}val"))
             for payload in (compact, normal)]
    assert sizes == [18, 21]
    # 其他导出保持原样：圆点写在文字里，关键词不自动加粗
    assert _runs(_paragraphs(normal)[1]) == [("• 第一条：内容", False)]


@pytest.mark.parametrize(("text", "keyword"), [
    ("细胞病变效应（CPE）的四种表现：① 细胞破坏", "细胞病变效应（CPE）的四种表现："),
    ("方法一，抗原变异：流感病毒", "方法一，抗原变异："),
    ("PCR: 每个循环", "PCR:"),
    ("$10^{6}$ 稀释：说明", "10⁶ 稀释："),
])
def test_compact_bolds_the_keyword(text, keyword):
    runs = _item(text)
    assert runs[0] == (keyword, True) and not runs[1][1]


@pytest.mark.parametrize("text", [
    "多数包膜来自细胞膜。疱疹病毒：来自核膜",  # 冒号在第二句里
    "按 1:10 稀释",
    "$$50 \\times 10^{6}：5$$",  # 冒号在公式里
    "没有冒号的一条",
])
def test_compact_leaves_other_lines_plain(text):
    assert not any(bold for _, bold in _item(text))


def test_compact_keeps_bold_written_by_hand():
    assert _item("**关键词**：内容") == [("关键词", True), ("：内容", False)]


def test_task_tells_how_to_say_something_is_missing():
    """「课内没有讲清」要先搜、再标出搜过的词；这个标记不出现在成品里。"""
    task = load_prompt("handoff_task", course="植物生理学", command="./入库.cmd", max_sentences="30", max_pages="3",
                       question_types="", requirements="")
    line = "- 某图对应哪种机制：课内没有讲清 [[M16 P12]] [[搜过 关键阶段；핵심 단계；key stage]]"
    assert line in task and "{{" not in task
    assert clean_markdown(line) == "- 某图对应哪种机制：课内没有讲清\n"
    assert "## 计算题" in task and "## 需要留意的地方" in task and "★ 只给老师明说会考的考点" in task


# ---------- 上标、乘号 ----------


def _scripts(markdown: str) -> list[tuple[str, bool]]:
    """第一段的文字，按是不是 Word 上标分开；相邻的普通文字并在一起。"""
    parts: list[tuple[str, bool]] = []
    for run in _paragraphs(markdown_to_docx(markdown))[0].iter(f"{W}r"):
        text = "".join(node.text or "" for node in run.iter(f"{W}t"))
        align = run.find(f"{W}rPr/{W}vertAlign")
        raised = align is not None and align.get(f"{W}val") == "superscript"
        if parts and not raised and not parts[-1][1]:
            parts[-1] = (parts[-1][0] + text, False)
        else:
            parts.append((text, raised))
    return parts


@pytest.mark.parametrize(("text", "expected"), [
    ("滴度 $$10^{6.23}\\ LD_{50}/mL$$", [("滴度 10", False), ("6.23", True), (" LD₅₀/mL", False)]),
    ("拷贝数 $2^{n}$ 个", [("拷贝数 2", False), ("n", True), (" 个", False)]),
    ("$2^n$ 个", [("2", False), ("n", True), (" 个", False)]),
    ("$10^{-4.61}$", [("10", False), ("-4.61", True)]),
    ("$10^-4.61$", [("10", False), ("-4.61", True)]),
    ("$N_0e^{-kt}$", [("N₀e", False), ("-kt", True)]),
    ("$2^{n^2}$", [("2", False), ("n²", True)]),
    # 没有写 $ 的，底数是数字才算
    ("滴度 10^6.23 LD", [("滴度 10", False), ("6.23", True), (" LD", False)]),
    ("稀释到 10^{-4.61}，", [("稀释到 10", False), ("-4.61", True), ("，", False)]),
    ("2^n 个拷贝，10^n 倍", [("2", False), ("n", True), (" 个拷贝，10", False), ("n", True), (" 倍", False)]),
    ("**滴度 10^6.23**：高", [("滴度 10", False), ("6.23", True), ("：高", False)]),
    # 只有数字和正负号的照旧用上标字符
    ("$10^{-3}$ 与 10^6 与 $10^12$", [("10⁻³ 与 10⁶ 与 10¹²", False)]),
])
def test_superscripts_with_letters_and_decimals_are_real_superscripts(text, expected):
    assert _scripts(text) == expected
    assert _scripts(f"## {text}") == expected


def _lowered(markdown: str) -> str:
    """第一段的文字，Word 下标的部分用〔〕括出来。"""
    out = ""
    for run in _paragraphs(markdown_to_docx(markdown))[0].iter(f"{W}r"):
        text = "".join(node.text or "" for node in run.iter(f"{W}t"))
        align = run.find(f"{W}rPr/{W}vertAlign")
        out += f"〔{text}〕" if align is not None and align.get(f"{W}val") == "subscript" else text
    return out


@pytest.mark.parametrize(("text", "expected"), [
    ("$K_s$ 与 $\\mu_{\\max}$", "K〔s〕 与 μ〔max〕"),
    ("$Y_{x/s}(S_0 - S)$", "Y〔x/s〕(S₀ - S)"),
    ("$\\log P_{O_2}$", "log P〔O2〕"),
    ("$\\tilde{S} = \\frac{D K_s}{\\mu_{max} - D}$", "S\u0303 = (D K〔s〕)/(μ〔max〕 - D)"),
    ("$C_6H_{12}O_6$", "C₆H₁₂O₆"),  # 只有数字的照旧用下标字符
    ("变量 snake_case 与 `K_s`", "变量 snake_case 与 K_s"),  # 没写在公式里的不动
])
def test_subscripts_with_letters_are_real_subscripts(text, expected):
    assert _lowered(text) == expected
    assert _lowered(f"## {text}") == expected


@pytest.mark.parametrize(("text", "expected"), [
    ("$a \\implies b$", "a ⇒ b"), ("$a \\iff b$", "a ⇔ b"), ("$\\bar{X}$", "X\u0304"),
    ("$A \\xrightarrow{\\text{酶}} B$", "A —酶 → B"),
])
def test_arrows_and_marks_in_formulas_are_readable(text, expected):
    assert _lowered(text) == expected


@pytest.mark.parametrize("text", [
    "表情 ^_^ 和 Ctrl^C", "a^b 是异或", "输入 ^ 键", "3 ^ 2", "2^name", "`10^6.23` 是代码", "脚注2^", "x^y^z",
])
def test_ordinary_carets_are_left_alone(text):
    assert _scripts(text) == [(text.replace("`", ""), False)]


def test_superscripts_in_block_formulas_and_tables():
    assert _scripts("$$\nN=2^{n}\n$$") == [("N=2", False), ("n", True)]
    payload = markdown_to_docx("| $2^{n}$ | 乙 |\n| --- | --- |\n| 10^6.23 | 1 |\n")
    raised = [run for run in _part(payload, "word/document.xml").iter(f"{W}r") if run.find(f"{W}rPr/{W}vertAlign") is not None]
    assert ["".join(node.text for node in run.iter(f"{W}t")) for run in raised] == ["n", "6.23"]


@pytest.mark.parametrize(("formula", "expected"), [
    (r"240\times 3+12\times 5", "240×3+12×5"),
    (r"240 \times 3", "240 × 3"),
    (r"50\div(10^{-6}\times 0.1)=5\times 10^{8}", "50÷(10⁻⁶×0.1)=5×10⁸"),
    (r"2^{30}\approx 10^{9}", "2³⁰≈10⁹"),
    (r"300\sim 600", "300~600"),
    (r"\ge 5", "≥ 5"),
])
def test_spaces_around_operators_are_the_same_on_both_sides(formula, expected):
    assert _scripts(f"${formula}$") == [(expected, False)]
