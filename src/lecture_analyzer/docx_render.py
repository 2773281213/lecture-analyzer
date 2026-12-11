"""纯标准库的 Word（.docx）构建与 LaTeX 转可读文本，供问答、总复习、考前报告共用。

- 只依赖标准库 zipfile + xml.etree.ElementTree，不引入第三方包；
- 版式故意做得很薄：标题、段落、加粗、列表、引用、表格；正文统一来自各视图自己的
  Markdown（`render_*_markdown`），所以 Word 与 Markdown 单源、纯净度自然一致；
- 公式一律转成可读文本（`$10^{-3}$` → `10⁻³`、`$3'$` → `3'`），不把 `$` 与命令名留给读者；
  认不出的命令原样保留，不静默丢符号。
"""

from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Sequence
from xml.etree import ElementTree as ET

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W = f"{{{_W_NS}}}"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_ILLEGAL_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffe\uffff]")
_BOLD_PART = re.compile(r"(\*\*[^*\n]+?\*\*)")
_INLINE_CODE = re.compile(r"`([^`\n]*)`")
_DOCX_TEXT_WIDTH = 9360  # A4 纵向、左右各 2.54cm 页边距时的正文宽度（twips）
# 回答与复习正文里常见的 Markdown 行（导出与网页渲染共用同一套识别）
_HEADING_LINE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_TABLE_SEP_LINE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")
_HRULE_LINE = re.compile(r"^\s*[-*_]{3,}\s*$")
_QUOTE_LINE = re.compile(r"^>\s?(.*)$")
_BULLET_LINE = re.compile(r"^[-*•]\s+")

_CONTENT_TYPES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
  <Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
</Types>"""

_ROOT_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>"""

_DOC_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""

_STYLES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:docDefaults>
    <w:rPrDefault><w:rPr>
      <w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="微软雅黑"/>
      <w:sz w:val="21"/><w:szCs w:val="21"/>
    </w:rPr></w:rPrDefault>
    <w:pPrDefault><w:pPr><w:spacing w:after="100" w:line="276" w:lineRule="auto"/></w:pPr></w:pPrDefault>
  </w:docDefaults>
  <w:style w:type="paragraph" w:styleId="Heading1">
    <w:name w:val="heading 1"/>
    <w:pPr><w:spacing w:before="200" w:after="120"/></w:pPr>
    <w:rPr><w:b/><w:sz w:val="32"/><w:szCs w:val="32"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading2">
    <w:name w:val="heading 2"/>
    <w:pPr><w:spacing w:before="200" w:after="80"/></w:pPr>
    <w:rPr><w:b/><w:sz w:val="26"/><w:szCs w:val="26"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading3">
    <w:name w:val="heading 3"/>
    <w:pPr><w:spacing w:before="140" w:after="60"/></w:pPr>
    <w:rPr><w:b/><w:sz w:val="23"/><w:szCs w:val="23"/></w:rPr>
  </w:style>
</w:styles>"""


def xml_safe(text: str) -> str:
    """去掉 XML 1.0 非法控制字符，避免生成的 .docx 被 Word 报损坏。"""
    return _ILLEGAL_XML.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))


# ---------- LaTeX → 可读文本 ----------

# 行内定界沿用 Pandoc 的规矩（开 $ 后不能是空白或 $，闭 $ 前不能是空白、后面不能是数字），
# 这样 `$50 降到 $20` 这种价格不会被当成公式
_INLINE_MATH = re.compile(r"(?<!\$)\$(?![\s$])(?:[^\n$]*?\S|[^\n$\s])(?<!\s)\$(?![\d$])")
# 兜底：跨了空格、但内容里带 LaTeX 命令的定界对（几乎不可能是价格）
_INLINE_MATH_CMD = re.compile(r"\$([^$\n]*\\[a-zA-Z][^$\n]*)\$")

_GREEK = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "Delta": "Δ", "epsilon": "ε",
    "varepsilon": "ε", "zeta": "ζ", "eta": "η", "theta": "θ", "kappa": "κ", "lambda": "λ",
    "mu": "μ", "nu": "ν", "xi": "ξ", "pi": "π", "rho": "ρ", "sigma": "σ", "Sigma": "Σ",
    "tau": "τ", "phi": "φ", "chi": "χ", "psi": "ψ", "omega": "ω", "Omega": "Ω",
}
_OPERATORS = {
    "times": "×", "cdot": "·", "div": "÷", "pm": "±", "mp": "∓", "sim": "~", "approx": "≈",
    "neq": "≠", "ne": "≠", "ge": "≥", "geq": "≥", "le": "≤", "leq": "≤", "gg": "≫", "ll": "≪",
    "rightarrow": "→", "to": "→", "leftarrow": "←", "Rightarrow": "⇒", "Leftarrow": "⇐",
    "leftrightarrow": "↔", "rightleftharpoons": "⇌", "int": "∫", "infty": "∞", "circ": "°",
    "uparrow": "↑", "downarrow": "↓",
    "partial": "∂", "sum": "∑", "prod": "∏", "propto": "∝", "equiv": "≡", "perp": "⊥", "angle": "∠",
}
_FUNCTIONS = {"log", "ln", "lg", "exp", "max", "min", "sin", "cos", "tan", "cot", "lim", "det"}
_SYMBOLS = {**_GREEK, **_OPERATORS}
_COMMAND = re.compile(r"\\([a-zA-Z]+)")
_UNWRAP = ("text", "textrm", "mathrm", "mathbf", "mathit", "operatorname", "textbf", "textit")
_SPACING = (("\\,", ""), ("\\;", " "), ("\\:", " "), ("\\ ", " "), ("\\quad", " "), ("\\qquad", " "))
_ESCAPES = (("\\%", "%"), ("\\&", "&"), ("\\_", "_"), ("\\#", "#"), ("\\{", "{"), ("\\}", "}"),
            ("\\$", "$"))
_SUPERSCRIPT = {"0": "⁰", "1": "¹", "2": "²", "3": "³", "4": "⁴", "5": "⁵", "6": "⁶", "7": "⁷",
                "8": "⁸", "9": "⁹", "+": "⁺", "-": "⁻", "=": "⁼", "(": "⁽", ")": "⁾"}
_SUBSCRIPT = {"0": "₀", "1": "₁", "2": "₂", "3": "₃", "4": "₄", "5": "₅", "6": "₆", "7": "₇",
              "8": "₈", "9": "₉"}
_EMPTY_BRACES = re.compile(r"\{\s*\}")
_COMMAND_TAIL = re.compile(r"\\[a-zA-Z]+$")
# 剥掉 `\text{...}` / 展开 `\frac` 后用来隔开前一个命令词的占位符（收完命令后立刻处理掉）：
# 不隔开的话 `\mu` + `m` 会粘成 `\mum`，`\cdot` + `L` 会粘成 `\cdotL`，`\ln` + `x` 会粘成 `\lnx`，
# 随后再也认不出来，整条命令就原样漏进 Word。
_UNWRAP_SEP = "\ue000"
_SEP_BETWEEN_LETTERS = re.compile(r"(?<=[A-Za-z])\ue000(?=[A-Za-z])")
_MULTI_SPACE = re.compile(r"[ \t]{2,}")
_GREEK_GLUE = re.compile(r"(?<=[\u0370-\u03ff])\s+(?=[A-Za-z])")
_PAREN_SPACE = re.compile(r"\(\s+")
_PAREN_SPACE_END = re.compile(r"\s+\)")
_BLOCK_MATH_INLINE = re.compile(r"\$\$(.+?)\$\$")


def _read_group(text: str, index: int) -> tuple[str | None, int]:
    """从 index 起读一个 `{...}`（支持嵌套）或单个字符；返回（内容, 下一个下标）。"""
    if index >= len(text):
        return None, index
    if text[index] != "{":
        return text[index], index + 1
    depth = 0
    for position in range(index, len(text)):
        char = text[position]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[index + 1:position], position + 1
    return None, index  # 括号没闭合：当认不出，交给调用方原样保留


def _needs_parens(part: str) -> bool:
    """分子或分母里出现加减号 / 空格 / 斜杠且整体没有括号时补一层括号，避免歧义。"""
    if part.startswith("(") and part.endswith(")"):
        return False
    return any(char in part for char in "+- ") or "/" in part


def _append_part(out: list[str], part: str) -> None:
    """接上展开结果；前文以命令词结尾而结果以字母开头时先隔开（`\\ln` + `x` 不能粘成 `\\lnx`）。"""
    if part[:1].isalpha() and _COMMAND_TAIL.search("".join(out)):
        out.append(_UNWRAP_SEP)
    out.append(part)


def _drop_sep(text: str) -> str:
    """收掉占位符：两侧都是字母时换成一个半角空格（`ln` + `x` → `ln x`），否则直接删（`μ` + `m` → `μm`）。"""
    return _SEP_BETWEEN_LETTERS.sub(" ", text).replace(_UNWRAP_SEP, "")


def _expand(text: str, command: str, *, two_args: bool) -> str:
    """展开 `\\frac{A}{B}`（two_args）或 `\\sqrt{X}`；参数读不出来时原样保留。"""
    out: list[str] = []
    index = 0
    token = "\\" + command
    while index < len(text):
        is_command = text.startswith(token, index) and not (
            index + len(token) < len(text) and text[index + len(token)].isalpha())
        if not is_command:
            out.append(text[index])
            index += 1
            continue
        first, after = _read_group(text, index + len(token))
        if first is None:
            out.append(text[index])
            index += 1
            continue
        first = _expand(first.strip(), command, two_args=two_args)
        if not two_args:
            _append_part(out, f"√({first})" if _needs_parens(first) or len(first) > 1 else f"√{first}")
            index = after
            continue
        second, after_second = _read_group(text, after)
        if second is None:
            out.append(text[index])
            index += 1
            continue
        second = _expand(second.strip(), command, two_args=two_args)
        numerator = f"({first})" if _needs_parens(first) else first
        denominator = f"({second})" if _needs_parens(second) else second
        _append_part(out, f"{numerator}/{denominator}")
        index = after_second
    return "".join(out)


def _unwrap(text: str, command: str) -> str:
    """剥掉 `\\text{...}` 这类只起排版作用的命令，保留内容（可嵌套、可重复出现）。

    命令词要整词匹配（和 `_expand` 一致）：`\\textbf{ATP}` 里的 `\\text` 后面紧跟字母，
    不算命中，否则会被截成 `bf{ATP}`。剥出来的内容若接在前一个命令词后面又恰好以字母开头，
    先插一个占位符隔开，交给 `_clean_math` 收完命令再删掉。
    """
    token = "\\" + command
    out: list[str] = []
    index = 0
    while index < len(text):
        is_command = text.startswith(token, index) and not (
            index + len(token) < len(text) and text[index + len(token)].isalpha())
        if not is_command:
            out.append(text[index])
            index += 1
            continue
        content, after = _read_group(text, index + len(token))
        if content is None:
            out.append(text[index])
            index += 1
            continue
        if content[0].isalpha() and _COMMAND_TAIL.search("".join(out)):
            out.append(_UNWRAP_SEP)
        out.append(content)
        index = after
    return "".join(out)


def _convert_scripts(text: str) -> str:
    """上下标转 Unicode（内容全为数字/符号时）或去掉花括号保留 `^`/`_`（含字母，规避雅黑缺字）。

    前面带反斜杠的 `^` / `_` 是转义出来的字面量（`$IC\\_50$`），不当下标处理。
    """
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char not in "^_" or (index > 0 and text[index - 1] == "\\"):
            out.append(char)
            index += 1
            continue
        content, after = _read_group(text, index + 1)
        if content is None:
            out.append(char)
            index += 1
            continue
        inner = content.strip()
        if char == "^" and inner in ("circ", "°"):
            out.append("°")
        elif char == "^":
            if inner and all(sign in _SUPERSCRIPT for sign in inner):
                out.append("".join(_SUPERSCRIPT[sign] for sign in inner))
            else:
                out.append("^" + inner)
        else:
            if inner and all(sign in _SUBSCRIPT for sign in inner):
                out.append("".join(_SUBSCRIPT[sign] for sign in inner))
            else:
                out.append("_" + inner)
        index = after
    return "".join(out)


def _clean_math(expr: str) -> str:
    """一段公式（已去掉 `$` 定界）转成可读文本。"""
    text = expr.replace("\\text{--}", "–").replace("\\text{---}", "—")
    for command in _UNWRAP:
        text = _unwrap(text, command)
    text = _expand(text, "frac", two_args=True)
    text = _expand(text, "sqrt", two_args=False)
    text = re.sub(r"\\left(?![a-zA-Z])", "", text)
    text = re.sub(r"\\right(?![a-zA-Z])", "", text)
    for source, target in _SPACING:
        text = text.replace(source, target)

    def command(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in _SYMBOLS:
            return _SYMBOLS[name]
        if name in _FUNCTIONS:
            return name
        return match.group(0)  # 认不出的命令原样保留，不静默丢符号

    text = _COMMAND.sub(command, text)
    text = _drop_sep(text)
    text = _convert_scripts(text)
    # 反转义放在上下标之后：`\_` 得留到那时才是字面量下划线，否则会被当成下标起点
    for source, target in _ESCAPES:
        text = text.replace(source, target)
    text = _EMPTY_BRACES.sub("", text)
    text = _GREEK_GLUE.sub("", text)  # `\mu m` → `μm`：希腊字母后面的半角空格是排版空格
    text = _PAREN_SPACE.sub("(", text)
    text = _PAREN_SPACE_END.sub(")", text)
    return _MULTI_SPACE.sub(" ", text).strip()


def latex_to_readable(text: str, *, is_block: bool = False) -> str:
    """把一段含 `$...$` / `$$...$$` 的文字转成可读文本；`is_block=True` 时整段当作公式处理。"""
    if not text:
        return text
    if is_block:
        return _clean_math(text)
    result = _BLOCK_MATH_INLINE.sub(lambda match: _clean_math(match.group(1)), text)
    result = _INLINE_MATH.sub(lambda match: _clean_math(match.group(0)[1:-1]), result)
    return _INLINE_MATH_CMD.sub(lambda match: _clean_math(match.group(1)), result)


# ---------- OOXML 构建 ----------


def new_document() -> tuple[ET.Element, ET.Element]:
    """新建一份空文档，返回（document, body）。"""
    ET.register_namespace("w", _W_NS)
    document = ET.Element(f"{_W}document")
    body = ET.SubElement(document, f"{_W}body")
    return document, body


def pack_docx(document: ET.Element) -> bytes:
    """把 document 打成最小的 .docx 包（Content_Types、rels、styles、document）。"""
    doc_xml = ET.tostring(document, encoding="utf-8", xml_declaration=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _CONTENT_TYPES_XML.encode("utf-8"))
        archive.writestr("_rels/.rels", _ROOT_RELS_XML.encode("utf-8"))
        archive.writestr("word/_rels/document.xml.rels", _DOC_RELS_XML.encode("utf-8"))
        archive.writestr("word/styles.xml", _STYLES_XML.encode("utf-8"))
        archive.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


def add_run(parent: ET.Element, text: str, *, bold: bool = False) -> None:
    """写一段文字：换行一律写成 <w:br/>，不把原始换行塞进 <w:t>（Word 会把换行折叠成空格）。"""
    run = ET.SubElement(parent, f"{_W}r")
    if bold:
        rpr = ET.SubElement(run, f"{_W}rPr")
        ET.SubElement(rpr, f"{_W}b")
    for index, line in enumerate(xml_safe(text).split("\n")):
        if index:
            ET.SubElement(run, f"{_W}br")
        if not line:
            continue
        node = ET.SubElement(run, f"{_W}t")
        if line.startswith(" ") or line.endswith(" "):
            node.set(_XML_SPACE, "preserve")
        node.text = line


def add_paragraph(
    body: ET.Element, text: str = "", *, style: str = "", bold_prefix: str = "", indent: int = 0,
) -> ET.Element:
    """写一个段落：**加粗** 转加粗 run、行内代码去反引号，正文里的公式转可读文本。"""
    paragraph = ET.SubElement(body, f"{_W}p")
    if style or indent:
        ppr = ET.SubElement(paragraph, f"{_W}pPr")
        if style:
            ET.SubElement(ppr, f"{_W}pStyle", {f"{_W}val": style})
        if indent:
            ET.SubElement(ppr, f"{_W}ind", {f"{_W}left": str(indent)})
    if bold_prefix:
        add_run(paragraph, latex_to_readable(bold_prefix), bold=True)
    if text:
        plain = _INLINE_CODE.sub(r"\1", latex_to_readable(text))
        for part in _BOLD_PART.split(plain):
            if not part:
                continue
            if part.startswith("**") and part.endswith("**") and len(part) > 4:
                add_run(paragraph, part[2:-2], bold=True)
            else:
                add_run(paragraph, part, bold=False)
    return paragraph


def _table_cells(line: str) -> list[str]:
    """把一行 Markdown 表格按 | 切成单元格（去掉首尾竖线）。"""
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        text = text[:-1]
    return [cell.strip() for cell in text.split("|")]


def add_table(body: ET.Element, headers: Sequence[str], rows: Sequence[Sequence[str]]) -> None:
    """写一张标准 OOXML 表格：表头加粗、单元格支持 **加粗**，列宽均分正文宽度。"""
    cols = max(len(headers), 1)
    cell_width = _DOCX_TEXT_WIDTH // cols
    tbl = ET.SubElement(body, f"{_W}tbl")
    tbl_pr = ET.SubElement(tbl, f"{_W}tblPr")
    borders = ET.SubElement(tbl_pr, f"{_W}tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        ET.SubElement(borders, f"{_W}{side}",
                      {f"{_W}val": "single", f"{_W}sz": "4", f"{_W}space": "0", f"{_W}color": "CCCCCC"})
    # ECMA-376 的 CT_Tbl 要求 tblPr 之后必须有 tblGrid，每列一个 gridCol
    grid = ET.SubElement(tbl, f"{_W}tblGrid")
    for _ in range(cols):
        ET.SubElement(grid, f"{_W}gridCol", {f"{_W}w": str(cell_width)})

    def add_row(cells: Sequence[str], *, header: bool = False) -> None:
        tr = ET.SubElement(tbl, f"{_W}tr")
        for cell_text in cells:
            tc = ET.SubElement(tr, f"{_W}tc")
            if header:
                add_run(ET.SubElement(tc, f"{_W}p"), latex_to_readable(cell_text), bold=True)
            else:
                add_paragraph(tc, cell_text)

    add_row(list(headers)[:cols], header=True)
    for row in rows:
        add_row([*(list(row) + [""] * cols)[:cols]])


def _heading_style(level: int) -> str:
    """标题级别 → 段落样式；四级及以下没有定义 Heading4，调用方写成整段加粗。"""
    if level <= 1:
        return "Heading1"
    if level == 2:
        return "Heading2"
    if level == 3:
        return "Heading3"
    return ""


def add_markdown_blocks(body: ET.Element, md_text: str, *, base_heading: int = 3) -> None:
    """把常见 Markdown（标题、列表、引用、表格、分隔线、加粗、行内代码、公式）写成 Word 段落与表格。

    base_heading 是最低标题级别：问答正文传 3（#### 及以下写成加粗段落），
    总复习与考前报告传 1（`#` 课程名 → Heading1，`##` → Heading2，`###` → Heading3，`####` → 加粗段落）。
    """
    lines = xml_safe(md_text).splitlines()
    i = 0
    while i < len(lines):
        raw_line = lines[i]
        line = raw_line.strip()
        if not line:
            i += 1
            continue
        # 块级公式：单行 $$…$$ 或 $$\n…\n$$
        if line.startswith("$$"):
            body_expr, i = _take_block_math(lines, i)
            if body_expr:
                # 块公式已经是纯文本，直接写 run：再经 add_paragraph 走一遍行内解析会把
                # 里面的 `$`、`**`、反引号再吞一次
                add_run(add_paragraph(body, indent=360), latex_to_readable(body_expr, is_block=True))
            continue
        # 表格：本行含 |，下一行是 | --- | 分隔行
        if "|" in line and i + 1 < len(lines) and _TABLE_SEP_LINE.match(lines[i + 1].strip()):
            headers = _table_cells(line)
            i += 2
            rows: list[list[str]] = []
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                rows.append(_table_cells(lines[i]))
                i += 1
            if headers:
                add_table(body, headers, rows)
            continue
        if _HRULE_LINE.match(line):
            i += 1
            continue
        leading = len(raw_line) - len(raw_line.lstrip(" \t"))
        heading = _HEADING_LINE.match(line)
        if heading is not None:
            level = max(len(heading.group(1)), base_heading)
            title = heading.group(2).strip()
            style = _heading_style(level)
            if style:
                add_paragraph(body, title, style=style)
            else:  # 四级及以下：整段加粗，不当纯文本漏出 ####
                add_paragraph(body, "", bold_prefix=title)
            i += 1
            continue
        quote = _QUOTE_LINE.match(line)
        if quote is not None:
            add_paragraph(body, quote.group(1).strip(), indent=720 if leading >= 2 else 360)
            i += 1
            continue
        bullet = _BULLET_LINE.match(line)
        indent = 360 if leading >= 2 else 0
        if bullet is not None:
            add_paragraph(body, "• " + line[bullet.end():].strip(), indent=indent)
        else:
            add_paragraph(body, line, indent=indent)
        i += 1


def _take_block_math(lines: Sequence[str], start: int) -> tuple[str, int]:
    """从 start 行开始取一段 `$$…$$` 的内容；返回（公式正文, 下一行下标）。"""
    first = lines[start].strip()[2:]
    # 单行 `$$…$$`；`$$$$` 只是空块，按空公式处理，不能落到下面的多行分支把后文一起吞掉
    if first.rstrip().endswith("$$") and len(first.rstrip()) >= 2:
        return first.rstrip()[:-2].strip(), start + 1
    parts = [first] if first else []
    index = start + 1
    while index < len(lines):
        current = lines[index].strip()
        if current.endswith("$$"):
            parts.append(current[:-2])
            return "\n".join(part for part in parts if part).strip(), index + 1
        parts.append(current)
        index += 1
    return "\n".join(part for part in parts if part).strip(), index


def markdown_to_docx(md_text: str) -> bytes:
    """把一份 Markdown（总复习、考前报告的导出正文）整份转成 .docx 字节流。"""
    document, body = new_document()
    add_markdown_blocks(body, md_text, base_heading=1)
    return pack_docx(document)
