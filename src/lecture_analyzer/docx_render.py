"""纯标准库的 Word（.docx）构建与 LaTeX 转可读文本，供问答、总复习、考前报告共用。

- 只依赖标准库 zipfile + xml.etree.ElementTree，不引入第三方包；
- 版式故意做得很薄：标题、段落、加粗、列表、引用、表格；正文统一来自各视图自己的
  Markdown（`render_*_markdown`），所以 Word 与 Markdown 单源、纯净度自然一致；
- 公式一律转成可读文本（`$10^{-3}$` → `10⁻³`、`$3'$` → `3'`），不把 `$` 与命令名留给读者；
  认不出的命令原样保留，不静默丢符号；带小数点、字母的上标（`10^{6.23}`、`2^n`）和下标（`K_s`、`\\mu_{max}`）
  写成 Word 的上标、下标格式；
- 页面设置、行距、页码对所有导出生效；`compact=True` 是另一套紧凑版式，给「交给 AI 整理」的成品用；
- 字体和字号跟着「外观」里的设置（DocxStyle，由 looks.py 给出）：老师原话用字符样式 Said，单独一种字体；
  韩文不管选了什么字体都单独指定韩文字体，否则在没有字体替换的电脑上会变成方框。
"""

from __future__ import annotations

import copy
import io
import re
import zipfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from xml.etree import ElementTree as ET

from .fonts import Font

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W = f"{{{_W_NS}}}"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_ILLEGAL_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffe\uffff]")
_BOLD_PART = re.compile(r"(\*\*[^*\n]+?\*\*)")
_INLINE_CODE = re.compile(r"`([^`\n]*)`")
_DOCX_TEXT_WIDTH = 9026  # A4 纵向、左右各 2.54cm 页边距时的正文宽度（twips）
# 回答与复习正文里常见的 Markdown 行（导出与网页渲染共用同一套识别）
_HEADING_LINE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_TABLE_SEP_LINE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")
_HRULE_LINE = re.compile(r"^\s*[-*_]{3,}\s*$")
_QUOTE_LINE = re.compile(r"^>\s?(.*)$")
_BULLET_LINE = re.compile(r"^[-*•]\s+")
# 「关键词：内容」开头的关键词（连同冒号）；半角冒号后面是数字时多半是比例、时间，不算
_KEYWORD = re.compile(r"^[^：:。；;\n]{1,40}?(?:：|:(?=[\s\u4e00-\u9fff]))")

_HANGUL = r"[\u1100-\u11ff\u3130-\u318f\ua960-\ua97f\uac00-\ud7ff]"
_HANGUL_SPAN = re.compile(rf"({_HANGUL}+(?:[ \u00a0]+{_HANGUL}+)*)")
KOREAN_FONT = "Malgun Gothic"  # Windows 自带的韩文字体
SAID_LATIN, SAID_FONT = "Times New Roman", "宋体"  # 老师原话默认的字体
# 核对版里摘课内原句的地方（表格里接在这一格末尾）；可能有几句，用「 / 」隔开，原句里面还可能套着「」
_SAID_LEAD = re.compile(r"(?<=课内原文：)")
_SAID_QUOTE = re.compile(r"(「.+?」)(?= / |[（）；]|$)")

_CONTENT_TYPES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
  <Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
  <Override PartName="/word/footer1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>
  <Override PartName="/word/numbering.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/>
</Types>"""

_ROOT_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>"""

_DOC_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer" Target="footer1.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering" Target="numbering.xml"/>
</Relationships>"""

# 页脚：居中的页码
_FOOTER_XML = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:ftr xmlns:w="{_W_NS}">
  <w:p>
    <w:pPr><w:spacing w:before="0" w:after="0" w:line="240" w:lineRule="auto"/><w:jc w:val="center"/></w:pPr>
    <w:fldSimple w:instr=" PAGE "><w:r><w:t>1</w:t></w:r></w:fldSimple>
  </w:p>
</w:ftr>"""

# 紧凑版式的项目符号，两级。用 Word 自己的列表，不手写「• 」：折行能对齐，用户在 Word 里接着改也会自动续圆点
_NUMBERING_XML = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:numbering xmlns:w="{_W_NS}">
  <w:abstractNum w:abstractNumId="0">
    <w:multiLevelType w:val="hybridMultilevel"/>
    <w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="bullet"/><w:lvlText w:val="•"/><w:lvlJc w:val="left"/>
      <w:pPr><w:ind w:left="280" w:hanging="280"/></w:pPr></w:lvl>
    <w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="bullet"/><w:lvlText w:val="•"/><w:lvlJc w:val="left"/>
      <w:pPr><w:ind w:left="640" w:hanging="280"/></w:pPr></w:lvl>
  </w:abstractNum>
  <w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>
</w:numbering>"""


@dataclass(frozen=True)
class _Layout:
    """一套版式。字号单位是半磅，间距和页边距是 twips，行距 240 为单倍。"""

    latin_font: str
    body_font: str
    heading_font: str
    heading_color: str
    title_align: str
    size: int
    line: int
    after: int
    margin_top: int
    margin_side: int
    headings: tuple[tuple[int, int, int], ...]  # 一到三级标题的（字号, 段前, 段后）


_NORMAL = _Layout(
    latin_font="Calibri", body_font="微软雅黑", heading_font="微软雅黑", heading_color="auto", title_align="left",
    size=21, line=276, after=100, margin_top=1440, margin_side=1440,
    headings=((32, 200, 120), (26, 200, 80), (23, 140, 60)))
# 照用户认可的考点整理样本：宋体小五、1.2 倍行距、窄边距，标题用深蓝黑体
_COMPACT = _Layout(
    latin_font="Times New Roman", body_font="宋体", heading_font="黑体", heading_color="1F3864", title_align="center",
    size=18, line=288, after=0, margin_top=1020, margin_side=1134,
    headings=((28, 0, 80), (22, 200, 40), (18, 140, 30)))


@dataclass(frozen=True)
class DocxStyle:
    """用户在「外观」里选的字体和字号；全部留空就是各版式自己的默认。"""

    font: Font | None = None  # 正文和标题
    said: Font | None = None  # 老师原话
    scale: float = 1.0  # 字号跟着界面放大多少
    body_size: int | None = None  # 下载时另选的正文字号（半磅），选了就不看 scale


_PLAIN = DocxStyle()


def _styled(layout: _Layout, style: DocxStyle) -> _Layout:
    """把用户选的字体、字号套到版式上。只有字母的字体只用在字母和数字上，汉字仍用版式默认的字体。"""
    ratio = style.body_size / layout.size if style.body_size else style.scale
    if ratio != 1:
        layout = replace(layout, size=round(layout.size * ratio), headings=tuple(
            (round(size * ratio), before, after) for size, before, after in layout.headings))
    if style.font is None:
        return layout
    layout = replace(layout, latin_font=xml_name(style.font.name))
    return replace(layout, body_font=layout.latin_font, heading_font=layout.latin_font) if style.font.chinese else layout


def xml_name(name: str) -> str:
    """字体名写进 XML 属性前转义（fonts.usable_name 已经挡掉了特殊字符，这里是第二道）。"""
    return xml_safe(name).replace("&", "&amp;").replace("<", "&lt;").replace('"', "&quot;")


def _said_fonts(said: Font | None) -> tuple[str, str]:
    """老师原话的（字母, 汉字）字体。"""
    if said is None:
        return SAID_LATIN, SAID_FONT
    return xml_name(said.name), xml_name(said.name) if said.chinese else SAID_FONT


def _styles_xml(layout: _Layout, said: Font | None = None) -> str:
    """按版式生成 styles.xml；标题都设「与下段同页」，不会单独落在页尾。"""
    headings = "".join(f"""
  <w:style w:type="paragraph" w:styleId="Heading{level}">
    <w:name w:val="heading {level}"/>
    <w:pPr>
      <w:keepNext/><w:keepLines/><w:spacing w:before="{before}" w:after="{after}"/>
      <w:jc w:val="{layout.title_align if level == 1 else 'left'}"/>
    </w:pPr>
    <w:rPr>
      <w:rFonts w:ascii="{layout.latin_font}" w:hAnsi="{layout.latin_font}" w:eastAsia="{layout.heading_font}"/>
      <w:b/><w:color w:val="{layout.heading_color}"/><w:sz w:val="{size}"/><w:szCs w:val="{size}"/>
    </w:rPr>
  </w:style>""" for level, (size, before, after) in enumerate(layout.headings, start=1))
    said_latin, said_font = _said_fonts(said)
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="{_W_NS}">
  <w:docDefaults>
    <w:rPrDefault><w:rPr>
      <w:rFonts w:ascii="{layout.latin_font}" w:hAnsi="{layout.latin_font}" w:eastAsia="{layout.body_font}"/>
      <w:sz w:val="{layout.size}"/><w:szCs w:val="{layout.size}"/>
    </w:rPr></w:rPrDefault>
    <w:pPrDefault><w:pPr><w:spacing w:after="{layout.after}" w:line="{layout.line}" w:lineRule="auto"/></w:pPr></w:pPrDefault>
  </w:docDefaults>{headings}
  <w:style w:type="character" w:customStyle="1" w:styleId="Said">
    <w:name w:val="老师原话"/>
    <w:rPr><w:rFonts w:ascii="{said_latin}" w:hAnsi="{said_latin}" w:eastAsia="{said_font}"/></w:rPr>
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
    "implies": "⇒", "Longrightarrow": "⇒", "iff": "⇔", "Leftrightarrow": "⇔", "longrightarrow": "→",
    "leftrightarrow": "↔", "rightleftharpoons": "⇌", "int": "∫", "infty": "∞", "circ": "°",
    "uparrow": "↑", "downarrow": "↓", "dashrightarrow": "⇢",
    "in": "∈", "notin": "∉", "subset": "⊂", "cup": "∪", "cap": "∩", "dots": "…", "ldots": "…", "cdots": "…",
    "prime": "′", "bullet": "•", "ell": "ℓ", "degree": "°", "bigcirc": "○", "square": "□", "textasciitilde": "~",
    "partial": "∂", "sum": "∑", "prod": "∏", "propto": "∝", "equiv": "≡", "perp": "⊥", "angle": "∠",
}
_FUNCTIONS = {"log", "ln", "lg", "exp", "max", "min", "sin", "cos", "tan", "cot", "lim", "det"}
_SYMBOLS = {**_GREEK, **_OPERATORS}
_COMMAND = re.compile(r"\\([a-zA-Z]+)")
_UNWRAP = ("text", "underbrace", "overbrace", "textrm", "mathrm", "mathbf", "mathit", "operatorname", "textbf", "textit")
_SPACING = (("\\,", ""), ("\\;", " "), ("\\:", " "), ("\\ ", " "), ("\\quad", " "), ("\\qquad", " "))
_ESCAPES = (("\\%", "%"), ("\\&", "&"), ("\\_", "_"), ("\\#", "#"), ("\\{", "{"), ("\\}", "}"),
            ("\\$", "$"))
_SUPERSCRIPT = {"0": "⁰", "1": "¹", "2": "²", "3": "³", "4": "⁴", "5": "⁵", "6": "⁶", "7": "⁷",
                "8": "⁸", "9": "⁹", "+": "⁺", "-": "⁻", "=": "⁼", "(": "⁽", ")": "⁾"}
_SUBSCRIPT = {"0": "₀", "1": "₁", "2": "₂", "3": "₃", "4": "₄", "5": "₅", "6": "₆", "7": "₇",
              "8": "₈", "9": "₉"}
_PLAIN_DIGITS = {ord(sign): digit for digit, sign in _SUBSCRIPT.items()}  # 下标里再套下标（P_{O_2}）时写普通数字，免得小得看不清
# 上标、下标里有小数点、字母这些没有对应字符的内容时，先用控制符包住（\x01 上标、\x03 下标），写进 Word 时再变成
# 真正的上标、下标。正文进来时已经由 xml_safe 去掉了控制字符，不会和原文撞上
_SCRIPTED = re.compile("([\x01\x03])(.*?)\x02", re.DOTALL)
_SCRIPT_SIGN = {"\x01": "^", "\x03": "_"}
_SCRIPT_ALIGN = {"\x01": "superscript", "\x03": "subscript"}
# 单个字母头上的记号（平均值、稳态值）写成组合字符：`\tilde{S}` → S̃
_ACCENTS = {"tilde": "\u0303", "bar": "\u0304", "overline": "\u0304", "hat": "\u0302", "dot": "\u0307", "vec": "\u20d7"}
_ACCENT = re.compile(r"\\(" + "|".join(_ACCENTS) + r")(?:\s*\{\s*([A-Za-z])\s*\}|\s+([A-Za-z])(?![A-Za-z]))")
_LABELLED_ARROW = re.compile(r"\\x(rightarrow|leftarrow|leftrightarrow|rightleftharpoons)\s*(?:\[[^\]]*\])?\{([^{}]*)\}")  # 箭头上写着条件或酶
_BARE_EXPONENT = re.compile(r"[-−+]?\d+(?:\.\d+)?")  # 数字的指数没写花括号：10^6.23、10^-3
# 没写在 $ 里的乘方：底数是数字、指数是数字或单个字母才算；已经转好的上标和行内代码跳过
_PLAIN_POWER = re.compile(
    rf"{_SCRIPTED.pattern}|`[^`\n]*`"
    rf"|(?<=\d)\^(?:\{{(?P<group>[^{{}}\n]+)\}}|(?P<bare>{_BARE_EXPONENT.pattern}|[A-Za-z](?![A-Za-z0-9])))",
    re.DOTALL)
# 运算符只有一边有空格：另一边的空格是 LaTeX 命令后面必须留的（240\times 3），或者被命令吃掉了
_LOPSIDED = re.compile(r"(?<=\S)([ \t]*)([×·÷±∓~≈≠≥≤≫≪→←⇒⇐↔⇌∝≡])([ \t]*)(?=\S)")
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
    """分子或分母里出现加减号 / 空格 / 斜杠、或者是几个括号相乘，且整体没有括号时补一层括号，避免歧义。"""
    if part.startswith("("):
        depth = 0
        for position, char in enumerate(part):
            depth += {"(": 1, ")": -1}.get(char, 0)
            if depth == 0:  # 开头那个括号在这里收尾：正好是末尾才算整体有括号，(a+b)(c+d) 不算
                return position != len(part) - 1
    return any(char in part for char in "+- ") or "/" in part


# ---------- 分式和旁边的因子相乘 ----------
#
# 分式展开成 a/b 之后，紧挨着的因子会和它连成一串：\frac{1}{x}\frac{dx}{dt} → 1/xdx/dt，2 和 1/3 → 21/3。
# 所以展开之前先在 LaTeX 里补上 \cdot。

_FRAC = re.compile(r"\\frac(?![a-zA-Z])")
_GAP = r"(?:[ \t~]|\\[,;:! ]|\\q?quad(?![a-zA-Z]))*"  # 不含换行：换了行的多半是另一个式子
_UNIT_AFTER = re.compile(  # 分式后面的文字、单位（\text{mL}、\mu L）：空一格，不当因子
    rf"{_GAP}\\(?:{'|'.join(_UNWRAP)}|mu\s*(?:[gLlmM](?![a-zA-Z])|\\(?:text|mathrm)))(?![a-zA-Z])")
_FACTOR_AFTER = re.compile(
    rf"{_GAP}(?:[A-Za-z0-9(\[]|\\(?:{'|'.join([*_GREEK, *_FUNCTIONS, 'sqrt', 'left', 'sum', 'int', 'prod'])})(?![a-zA-Z]))")
_GAP_BEFORE = re.compile(rf"{_GAP}$")
_SCRIPTS_BEFORE = re.compile(r"(?:\s*[_^]\s*(?:\{[^{}]*\}|\\[a-zA-Z]+|[^\s{}\\]))+$")
_COMMAND_BEFORE = re.compile(r"\\([a-zA-Z]+)$")
_DERIVATIVE = re.compile(r"\s*(?:d|\\partial|\\mathrm\{d\})\s*(?:\^.*)?")  # 分子只有 d：d/dt 是求导，不是因子
_OPERATOR_LETTERS = {"Delta", "Sigma"}


def _factor_before(text: str) -> bool:
    """分式前面紧挨着的是不是一个因子；函数名、求和积分号、运算符、文字说明都不是。"""
    text = _SCRIPTS_BEFORE.sub("", text)
    command = _COMMAND_BEFORE.search(text)
    if command is not None:
        return command.group(1) in _GREEK and command.group(1) not in _OPERATOR_LETTERS
    last = text.rstrip("}")[-1:]
    return last in {")", "]"} or (last.isascii() and last.isalnum())


def _mark_products(text: str) -> str:
    """给分式和相邻的因子之间补上乘号；带分数（2 又 1/3）和单位只空一格。"""
    marks: dict[int, str] = {}
    ends: dict[int, bool] = {}  # 已经读过的分式在哪里结束 → 它是不是求导记号
    for match in _FRAC.finditer(text):
        first, after = _read_group(text, match.end())
        second, end = _read_group(text, after)
        if first is None or second is None:
            continue
        start = _GAP_BEFORE.search(text[:match.start()]).start()
        if start in ends:
            marks[match.start()] = r"\ " if ends[start] else r" \cdot "
        elif text[:start][-1:].isdigit() and first.isdigit() and second.isdigit():
            marks[match.start()] = r"\ "
        elif _factor_before(text[:start]):
            marks[match.start()] = r" \cdot "
        ends[end] = _DERIVATIVE.fullmatch(first) is not None
        if _UNIT_AFTER.match(text, end) or (ends[end] and _FACTOR_AFTER.match(text, end)):
            marks[end] = r"\ "
        elif _FACTOR_AFTER.match(text, end):
            marks[end] = r" \cdot "
    for position in sorted(marks, reverse=True):
        text = text[:position] + marks[position] + text[position:]
    return text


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
        # 空花括号（模型偶发的 `\text{}`）不能按下标取首字符；同类嵌套（`\text{a \text{b}}`）递归剥干净
        _append_part(out, _unwrap(content, command))
        index = after
    return "".join(out)


def _superscript(inner: str) -> str:
    """上标的内容：全是数字和正负号时用上标字符，其余包上记号，写进 Word 时变成真正的上标。"""
    if not inner:
        return "^"
    if all(sign in _SUPERSCRIPT for sign in inner):
        return "".join(_SUPERSCRIPT[sign] for sign in inner)
    return f"\x01{_flat(inner)}\x02"


def _subscript(inner: str) -> str:
    """下标的内容：全是数字时用下标字符，其余包上记号，写进 Word 时变成真正的下标。"""
    if not inner:
        return "_"
    if all(sign in _SUBSCRIPT for sign in inner):
        return "".join(_SUBSCRIPT[sign] for sign in inner)
    return f"\x03{_flat(inner).translate(_PLAIN_DIGITS)}\x02"


def _flat(text: str) -> str:
    """把上标、下标记号写回 `^`、`_`。"""
    return _SCRIPTED.sub(lambda match: _SCRIPT_SIGN[match[1]] + match[2], text)


def _convert_scripts(text: str) -> str:
    """上下标转 Unicode（内容全为数字/符号时）；含字母、小数点的包上记号。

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
        bare = _BARE_EXPONENT.match(text, index + 1) if char == "^" and text[index - 1:index].isdigit() else None
        content, after = (bare.group(), bare.end()) if bare is not None else _read_group(text, index + 1)
        if content is None:
            out.append(char)
            index += 1
            continue
        inner = content.strip()
        if char == "^" and inner and not inner.strip("′"):  # 撇号自己就在上面，不用再抬高
            out.append(inner)
        elif char == "^" and inner in ("circ", "°"):
            out.append("°")
        elif char == "^":
            out.append(_superscript(_convert_scripts(inner)))
        else:
            out.append(_subscript(_convert_scripts(inner)))
        index = after
    return "".join(out)


def _clean_math(expr: str) -> str:
    """一段公式（已去掉 `$` 定界）转成可读文本。"""
    text = _mark_products(expr.replace("\\text{--}", "–").replace("\\text{---}", "—"))
    for command in _UNWRAP:
        text = _unwrap(text, command)
    text = _ACCENT.sub(lambda match: (match[2] or match[3]) + _ACCENTS[match[1]], text)
    text = _LABELLED_ARROW.sub(lambda match: f" —{match[2].strip()} {_OPERATORS[match[1]]} " if match[2].strip() else f" {_OPERATORS[match[1]]} ", text)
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
    text = _MULTI_SPACE.sub(" ", text).strip()
    return _LOPSIDED.sub(lambda match: match[0] if bool(match[1]) == bool(match[3]) else match[1] + match[2] + match[1], text)


def latex_to_readable(text: str, *, is_block: bool = False) -> str:
    """把一段含 `$...$` / `$$...$$` 的文字转成可读文本；`is_block=True` 时整段当作公式处理。"""
    return _flat(_read_math(text, is_block=is_block))


def _word_text(text: str, *, is_block: bool = False) -> str:
    """写进 Word 的文字：同 latex_to_readable，但保留上标、下标记号（add_run 会用到），没写 `$` 的 10^6.23 也转。"""
    def power(match: re.Match[str]) -> str:
        inner = match["group"] or match["bare"]
        return _superscript(inner.strip()) if inner else match[0]

    return _PLAIN_POWER.sub(power, _read_math(text, is_block=is_block))


def _read_math(text: str, *, is_block: bool) -> str:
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
    ET.register_namespace("r", _R_NS)
    document = ET.Element(f"{_W}document")
    body = ET.SubElement(document, f"{_W}body")
    return document, body


def _add_page_setup(document: ET.Element, layout: _Layout) -> None:
    """在正文末尾写页面设置：A4、页边距、页码。

    缺了这一段，Word 会套用默认的行网格，微软雅黑的每一行都被撑到两格高；docGrid 不写 type 就是不用网格。
    """
    body = document.find(f"{_W}body")
    if body is None or body.find(f"{_W}sectPr") is not None:
        return
    section = ET.SubElement(body, f"{_W}sectPr")
    ET.SubElement(section, f"{_W}footerReference", {f"{_W}type": "default", f"{{{_R_NS}}}id": "rId2"})
    ET.SubElement(section, f"{_W}pgSz", {f"{_W}w": "11906", f"{_W}h": "16838"})
    margins = {"top": layout.margin_top, "right": layout.margin_side, "bottom": layout.margin_top,
               "left": layout.margin_side, "header": 720, "footer": 560, "gutter": 0}
    ET.SubElement(section, f"{_W}pgMar", {f"{_W}{side}": str(value) for side, value in margins.items()})
    ET.SubElement(section, f"{_W}docGrid", {f"{_W}linePitch": "312"})


def _korean_fonts(document: ET.Element, style: DocxStyle) -> None:
    """把韩文单独拆成一段文字，指定韩文字体；用户选的字体自己有韩文时用它的。"""
    for parent in list(document.iter()):
        for run in [child for child in parent if child.tag == f"{_W}r"]:
            if not any(_HANGUL_SPAN.search(node.text or "") for node in run.iter(f"{_W}t")):
                continue
            is_said = run.find(f"{_W}rPr/{_W}rStyle") is not None
            chosen = style.said if is_said else style.font
            font = chosen.name if chosen is not None and chosen.korean else KOREAN_FONT
            position = list(parent).index(run)
            parent.remove(run)
            for offset, piece in enumerate(_split_korean(run, font)):
                parent.insert(position + offset, piece)


def _split_korean(run: ET.Element, font: str) -> Iterator[ET.Element]:
    props = run.find(f"{_W}rPr")
    for node in run:
        if node.tag == f"{_W}rPr":
            continue
        # 单数位是韩文；换行（w:br）和不含韩文的文字原样留着
        for index, text in enumerate(_HANGUL_SPAN.split(node.text or "") if node.tag == f"{_W}t" else [None]):
            if text == "":
                continue
            piece = ET.Element(f"{_W}r")
            rpr = copy.deepcopy(props) if props is not None else ET.Element(f"{_W}rPr")
            if index % 2:
                # 字体要排在字符样式后面、其他属性前面，语言排在最后（OOXML 规定了先后）
                fonts = ET.Element(f"{_W}rFonts", {f"{_W}{side}": font for side in ("ascii", "hAnsi", "eastAsia")}
                                   | {f"{_W}hint": "eastAsia"})
                rpr.insert(1 if rpr.find(f"{_W}rStyle") is not None else 0, fonts)
                ET.SubElement(rpr, f"{_W}lang", {f"{_W}eastAsia": "ko-KR"})
            if len(rpr):
                piece.append(rpr)
            if text is None:
                piece.append(node)
            else:
                _add_text(piece, text)
            yield piece


def pack_docx(document: ET.Element, *, compact: bool = False, style: DocxStyle = _PLAIN) -> bytes:
    """把 document 打成最小的 .docx 包（Content_Types、rels、styles、footer、numbering、document）。"""
    layout = _styled(_COMPACT if compact else _NORMAL, style)
    _add_page_setup(document, layout)
    _korean_fonts(document, style)
    doc_xml = ET.tostring(document, encoding="utf-8", xml_declaration=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _CONTENT_TYPES_XML.encode("utf-8"))
        archive.writestr("_rels/.rels", _ROOT_RELS_XML.encode("utf-8"))
        archive.writestr("word/_rels/document.xml.rels", _DOC_RELS_XML.encode("utf-8"))
        archive.writestr("word/styles.xml", _styles_xml(layout, style.said).encode("utf-8"))
        archive.writestr("word/footer1.xml", _FOOTER_XML.encode("utf-8"))
        archive.writestr("word/numbering.xml", _NUMBERING_XML.encode("utf-8"))
        archive.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


def add_run(parent: ET.Element, text: str, *, bold: bool = False, said: bool = False) -> None:
    """写一段文字，包着上标、下标记号的部分单独成一个 run。"""
    pieces = _SCRIPTED.split(text)  # 三个一组：普通文字、记号、上标或下标的内容
    for index in range(0, len(pieces), 3):
        if pieces[index] or len(pieces) == 1:
            _add_plain_run(parent, pieces[index], bold=bold, said=said)
        if index + 2 < len(pieces):
            _add_plain_run(parent, pieces[index + 2], bold=bold, align=_SCRIPT_ALIGN[pieces[index + 1]], said=said)


def _add_plain_run(parent: ET.Element, text: str, *, bold: bool, align: str = "", said: bool = False) -> None:
    """换行一律写成 <w:br/>，不把原始换行塞进 <w:t>（Word 会把换行折叠成空格）。"""
    run = ET.SubElement(parent, f"{_W}r")
    if bold or align or said:
        rpr = ET.SubElement(run, f"{_W}rPr")
        if said:
            ET.SubElement(rpr, f"{_W}rStyle", {f"{_W}val": "Said"})
        if bold:
            ET.SubElement(rpr, f"{_W}b")
        if align:
            ET.SubElement(rpr, f"{_W}vertAlign", {f"{_W}val": align})
    for index, line in enumerate(xml_safe(text).split("\n")):
        if index:
            ET.SubElement(run, f"{_W}br")
        if line:
            _add_text(run, line)


def _add_text(run: ET.Element, text: str) -> None:
    node = ET.SubElement(run, f"{_W}t")
    if text.startswith(" ") or text.endswith(" "):
        node.set(_XML_SPACE, "preserve")
    node.text = text


def add_paragraph(
    body: ET.Element, text: str = "", *, style: str = "", bold_prefix: str = "", indent: int = 0, said: bool = False,
) -> ET.Element:
    """写一个段落：**加粗** 转加粗 run、行内代码去反引号，正文里的公式转可读文本。

    said：这一段里「」括着的是老师原话，用原话的字体；「课内原文：」开头的行自动这样处理。
    """
    paragraph = ET.SubElement(body, f"{_W}p")
    if style or indent:
        ppr = ET.SubElement(paragraph, f"{_W}pPr")
        if style:
            ET.SubElement(ppr, f"{_W}pStyle", {f"{_W}val": style})
        if indent:
            ET.SubElement(ppr, f"{_W}ind", {f"{_W}left": str(indent)})
    if bold_prefix:
        add_run(paragraph, _word_text(bold_prefix), bold=True)
    lead, *rest = [text] if said else _SAID_LEAD.split(text, maxsplit=1)
    # 双数位是普通文字，单数位是原话
    pieces = _SAID_QUOTE.split(lead) if said else [lead, "", *_SAID_QUOTE.split(rest[0])] if rest else [lead]
    for index, piece in enumerate(pieces):
        plain = _INLINE_CODE.sub(r"\1", _word_text(piece))
        for part in _BOLD_PART.split(plain):
            if not part:
                continue
            if part.startswith("**") and part.endswith("**") and len(part) > 4:
                add_run(paragraph, part[2:-2], bold=True, said=index % 2 == 1)
            else:
                add_run(paragraph, part, bold=False, said=index % 2 == 1)
    return paragraph


def _paragraph_props(paragraph: ET.Element) -> ET.Element:
    """取段落的 pPr；没有就在最前面补一个。"""
    ppr = paragraph.find(f"{_W}pPr")
    if ppr is None:
        ppr = ET.Element(f"{_W}pPr")
        paragraph.insert(0, ppr)
    return ppr


def _bold_keyword(text: str) -> str:
    """把「关键词：内容」的关键词连同冒号标成加粗；已经带星号、或冒号落在公式和行内代码里的原样返回。"""
    match = _KEYWORD.match(text)
    if match is None:
        return text
    keyword = match.group()
    if "*" in keyword or keyword.replace("$$", "$").count("$") % 2 or keyword.count("`") % 2:
        return text
    return f"**{keyword}**{text[match.end():]}"


def _add_compact_item(body: ET.Element, text: str, *, nested: bool) -> None:
    """紧凑版式的一条：真正的项目符号，关键词加粗。"""
    ppr = _paragraph_props(add_paragraph(body, _bold_keyword(text)))
    numbering = ET.SubElement(ppr, f"{_W}numPr")
    ET.SubElement(numbering, f"{_W}ilvl", {f"{_W}val": "1" if nested else "0"})
    ET.SubElement(numbering, f"{_W}numId", {f"{_W}val": "1"})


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
                add_run(ET.SubElement(tc, f"{_W}p"), _word_text(cell_text), bold=True)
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


def add_markdown_blocks(
    body: ET.Element, md_text: str, *, base_heading: int = 3, compact: bool = False,
) -> None:
    """把常见 Markdown（标题、列表、引用、表格、分隔线、加粗、行内代码、公式）写成 Word 段落与表格。

    base_heading 是最低标题级别：问答正文传 3（#### 及以下写成加粗段落），
    总复习与考前报告传 1（`#` 课程名 → Heading1，`##` → Heading2，`###` → Heading3，`####` → 加粗段落）。
    compact 时列表用项目符号、关键词加粗，要和 pack_docx(compact=True) 一起用。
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
                add_run(add_paragraph(body, indent=360), _word_text(body_expr, is_block=True))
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
                paragraph = add_paragraph(body, "", bold_prefix=title)
                ET.SubElement(_paragraph_props(paragraph), f"{_W}keepNext")  # 小标题不单独落在页尾
            i += 1
            continue
        quote = _QUOTE_LINE.match(line)
        if quote is not None:
            add_paragraph(body, quote.group(1).strip(), indent=720 if leading >= 2 else 360)
            i += 1
            continue
        bullet = _BULLET_LINE.match(line)
        indent = 360 if leading >= 2 else 0
        if bullet is not None and compact:
            _add_compact_item(body, line[bullet.end():].strip(), nested=indent > 0)
        elif bullet is not None:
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


def markdown_to_docx(md_text: str, *, compact: bool = False, style: DocxStyle = _PLAIN) -> bytes:
    """把一份 Markdown（总复习、考前报告、AI 整理的成品）整份转成 .docx 字节流；compact 用紧凑版式。"""
    document, body = new_document()
    add_markdown_blocks(body, md_text, base_heading=1, compact=compact)
    return pack_docx(document, compact=compact, style=style)
