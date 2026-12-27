"""公共 Word 构建层：LaTeX 转可读文本与 markdown_to_docx 的结构断言（纯离线，无第三方依赖）。"""

from __future__ import annotations

import io
import zipfile
from xml.etree import ElementTree as ET

import pytest

from lecture_analyzer.docx_render import DOCX_MIME, latex_to_readable, markdown_to_docx

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def docx_text(payload: bytes) -> str:
    """解开 .docx，按段落把 <w:t> 文字拼回纯文本（测试用，也只依赖标准库）。"""
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        assert archive.testzip() is None
        xml = archive.read("word/document.xml")
    root = ET.fromstring(xml)
    lines = []
    for paragraph in root.iter(f"{W}p"):
        lines.append("".join(node.text or "" for node in paragraph.iter(f"{W}t")))
    return "\n".join(lines)


def _content_types(payload: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        return archive.read("[Content_Types].xml").decode("utf-8")


# ---------- LaTeX → 可读文本 ----------


def test_latex_handles_the_formulas_actually_seen_in_course_notes():
    """课程里实测的高频写法：\\text、\\mathrm、\\frac、上下标、\\sim、\\mu、\\times 等都转成可读文本。"""
    assert latex_to_readable("长读长约 $3\\text{ Gb}$") == "长读长约 3 Gb"
    assert latex_to_readable("$3.2 \\times 10^9\\text{ bp}$") == "3.2 × 10⁹ bp"
    assert latex_to_readable("浓度 $10^{-3}$ mol/L") == "浓度 10⁻³ mol/L"
    assert latex_to_readable("$3',5'$-磷酸二酯键") == "3',5'-磷酸二酯键"
    assert latex_to_readable("$C_6H_{12}O_6$ 与 $N_0$") == "C₆H₁₂O₆ 与 N₀"
    assert latex_to_readable("$Z = \\frac{P - \\mu}{\\sigma}$") == "Z = (P - μ)/σ"
    assert latex_to_readable("$\\frac{dx}{dt}$ 与 $\\sqrt{x}$ 与 $\\sqrt{a+b}$") == "dx/dt 与 √x 与 √(a+b)"
    assert latex_to_readable("$250 \\sim 300$ bp，约 $100\\;\\mu m$") == "250 ~ 300 bp，约 100 μm"
    assert latex_to_readable("$\\log_{10} N \\ge 3$") == "log₁₀ N ≥ 3"


def test_latex_keeps_unknown_commands_and_never_mangles_prices():
    """认不出的命令原样保留（不静默丢符号）；价格里的 $ 不是公式定界符，不能被当成公式。"""
    assert latex_to_readable("未知 $\\foo{bar}$ 兜底") == "未知 \\foo{bar} 兜底"
    assert latex_to_readable("从 $50 降到 $20") == "从 $50 降到 $20"
    assert latex_to_readable("$H^+$ 与 $37^\\circ C$") == "H⁺ 与 37° C"
    assert latex_to_readable("$r \\in [r_0, r_t]$，$C_1, \\dots$") == "r ∈ [r₀, r_t]，C₁, …"
    assert latex_to_readable("$14^{\\prime\\prime}$") == "14′′"
    assert latex_to_readable("$A \\xrightleftharpoons{\\text{酶}} B$") == "A —酶 ⇌ B"


def test_latex_block_mode_strips_delimiters():
    """块级公式传 is_block=True：整段当公式处理，不要求 $ 定界符。"""
    assert latex_to_readable("\\frac{a}{b} + \\sqrt{x+1}", is_block=True) == "a/b + √(x+1)"
    assert latex_to_readable("$$x^2$$") == "x²"  # 行内出现的 $$…$$ 也去掉定界符


# ---------- markdown_to_docx ----------


def test_markdown_to_docx_keeps_structure_and_leaves_no_delimiters():
    """标题分三级、四级写加粗段落、表格带 tblGrid、引用与缩进保留，正文零 `$` 与零 `####`。"""
    markdown = "\n".join([
        "# 基因组学 · 总复习", "",
        "## 高通量测序技术", "",
        "### 第三代测序技术的基本原理 ★★★", "",
        "又称：三代测序、单分子测序", "",
        "长读长约 $3\\text{ Gb}$，浓度 $10^{-3}$ mol/L。", "",
        "#### 例题：读长对比", "",
        "| 平台 | 读长 |", "| --- | --- |", "| PacBio | $250 \\sim 300$ bp |", "",
        "> 相关练习题干", "",
        "  > 缩进一层的引用", "",
        "$$\\frac{总长}{读长}$$", "",
        "## 不考的知识点", "", "- SMRT 酶学改进",
    ])
    payload = markdown_to_docx(markdown)
    text = docx_text(payload)
    assert "基因组学 · 总复习" in text and "高通量测序技术" in text
    assert "第三代测序技术的基本原理 ★★★" in text
    assert "例题：读长对比" in text and "####" not in text
    assert "长读长约 3 Gb" in text and "10⁻³" in text
    assert "250 ~ 300 bp" in text and "总长/读长" in text
    assert "$" not in text and "####" not in text
    assert "不考的知识点" in text and "SMRT 酶学改进" in text

    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        document = archive.read("word/document.xml").decode("utf-8")
    assert 'w:val="Heading1"' in document and 'w:val="Heading2"' in document and 'w:val="Heading3"' in document
    assert "<w:tblGrid>" in document and "<w:gridCol" in document
    assert 'w:left="360"' in document and 'w:left="720"' in document  # 普通引用与缩进引用各一层
    assert DOCX_MIME.endswith("wordprocessingml.document")
    assert "wordprocessingml.document.main+xml" in _content_types(payload)


# ---------- 回归：命令词边界、单位粘连、转义下划线、块级公式 ----------


def test_latex_keeps_command_words_apart_from_units():
    """\\textbf/\\textit 不能被当成 \\text；剥出来的内容也不能粘到前一个命令上。

    这两种写法在医学、生物讲义里遍地都是（$\\mu\\text{m}$、$37^\\circ\\text{C}$、
    $\\textrm{mol}\\cdot\\textrm{L}^{-1}$），粘成 `\\mum` 之后就再也认不出来了。
    """
    assert latex_to_readable("直径约 $\\mu\\text{m}$") == "直径约 μm"
    assert latex_to_readable("$37^\\circ\\text{C}$ 培养 24 h") == "37°C 培养 24 h"
    assert latex_to_readable("$\\textbf{ATP}$ 供能，$\\textit{E. coli}$ 污染") == "ATP 供能，E. coli 污染"
    assert latex_to_readable("$\\textrm{mol}\\cdot\\textrm{L}^{-1}$") == "mol·L⁻¹"
    assert latex_to_readable("$\\mathrm{mRNA}$ 与 $\\text{ Gb}$") == "mRNA 与 Gb"
    # 函数名直接接 \frac 时同理：\ln + x 既不能粘成 \lnx，也不该连成 lnx
    assert latex_to_readable("$\\ln\\frac{x_t}{x_0}=\\mu t$") == "ln x_t/x₀=μt"
    assert latex_to_readable("$\\log\\frac{N_n}{N_0}$ 与 $3.32\\log N$") == "log N_n/N₀ 与 3.32log N"
    assert latex_to_readable("$\\uparrow$ 与 $\\downarrow$ 表示升降") == "↑ 与 ↓ 表示升降"


@pytest.mark.parametrize(("latex", "readable"), [
    (r"\frac{1}{x}\frac{dx}{dt}", "1/x · dx/dt"),  # 以前连成 1/xdx/dt
    (r"\mu = \frac{1}{X} \, \frac{\mathrm{d}X}{\mathrm{d}t}", "μ = 1/X · dX/dt"),
    (r"\frac{x_t}{x_0}\frac{N^{2}}{K_{s}}\frac{a}{b}", "x_t/x₀ · N²/K_s · a/b"),
    (r"\frac{\mu}{\sigma}\frac{\alpha}{\beta}", "μ/σ · α/β"),
    (r"\frac{(a+b)}{c}\frac{d}{(e+f)}", "(a+b)/c · d/(e+f)"),
    (r"\left(\frac{a}{b}\right)\frac{c}{d}", "(a/b) · c/d"),
    (r"\frac{\frac{a}{b}\frac{c}{d}}{e}", "(a/b · c/d)/e"),
    (r"\mu_{\max}\frac{S}{K_s+S}X", "μ_max · S/(K_s+S) · X"),
    (r"x^2\frac{1}{y}(z+1)", "x² · 1/y · (z+1)"),
    (r"\frac{50}{0.1}10^{6}", "50/0.1 · 10⁶"),
    (r"\frac{1}{t}\ln\frac{x}{x_0}", "1/t · ln x/x₀"),
    (r"\frac{g}{\frac{a+b}{c+d}} = \frac{1}{(a+b)(c+d)}", "g/((a+b)/(c+d)) = 1/((a+b)(c+d))"),
])
def test_fractions_next_to_a_factor_are_shown_as_a_product(latex, readable):
    assert latex_to_readable(latex, is_block=True) == readable == latex_to_readable(f"${latex}$")


@pytest.mark.parametrize(("latex", "readable"), [
    (r"\frac{a}{b}\cdot\frac{c}{d} + \frac{e}{f}", "a/b·c/d + e/f"),  # 已经写了运算符
    (r"\frac{50}{0.1}\text{ PFU/mL}", "50/0.1 PFU/mL"),  # 单位、说明文字
    (r"\frac{100}{10}\,\mu\text{m}", "100/10 μm"),
    (r"2\frac{1}{3}", "2 1/3"),  # 带分数
    (r"\frac{d}{dt}\frac{x}{V}", "d/dt x/V"),  # 求导
    (r"\int\frac{dx}{x} = \Delta\frac{a}{b}", "∫dx/x = Δa/b"),
    ("a = \\frac{b}{c}\nd = \\frac{e}{f}", "a = b/c\nd = e/f"),  # 两行是两个式子
])
def test_fractions_that_are_not_multiplied_get_no_product_sign(latex, readable):
    assert latex_to_readable(latex, is_block=True) == readable


def test_latex_escaped_underscore_stays_literal():
    """转义下划线是字面量：$IC\\_50$ 保留下划线写法，不能被当成下标转成「IC₅0」。"""
    assert latex_to_readable("$IC\\_50$ 的半数抑制浓度") == "IC_50 的半数抑制浓度"
    assert latex_to_readable("$\\text{a\\_1}$ 亚基") == "a_1 亚基"
    assert latex_to_readable("$C_{ss}$ 与 $q_s$") == "C_ss 与 q_s"


def test_block_math_keeps_escaped_dollar():
    """块级公式里的转义美元符按字面量留下，不再被行内解析二次吞掉文字。"""
    text = docx_text(markdown_to_docx("# 课程 · 总复习\n\n$$\\text{单价} \\$5 \\times 3$$\n"))
    assert "单价 $5 × 3" in text


def test_empty_block_math_does_not_swallow_the_rest_of_the_document():
    """空块 `$$$$` 只当空公式跳过：后面的标题与正文照常渲染，公式照常转成可读文本。"""
    payload = markdown_to_docx("# 课程 · 总复习\n\n$$$$\n\n## 后面一章\n\n浓度 $10^{-3}$ mol/L\n")
    text = docx_text(payload)
    assert "后面一章" in text and "浓度 10⁻³ mol/L" in text
    assert "$" not in text
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        document = archive.read("word/document.xml").decode("utf-8")
    assert 'w:val="Heading2"' in document  # 空块没有把后面的 `## 后面一章` 一起吞掉


def test_empty_and_nested_unwrap_commands():
    r"""模型偶发的空排版命令不能让导出报错；同类嵌套的 \text 要一层层剥干净。"""
    assert latex_to_readable(r"$\text{}x$") == "x"
    assert "\\" not in latex_to_readable(r"前文 $\mathrm{}$ 后文")
    assert latex_to_readable(r"$\text{a \text{b}}$") == "a b"
    payload = markdown_to_docx("# 课程 · 总复习\n\n浓度 $\\text{}10^{-3}\\mathrm{}$ mol/L\n")
    text = docx_text(payload)
    assert "浓度 10⁻³ mol/L" in text and "\\" not in text
