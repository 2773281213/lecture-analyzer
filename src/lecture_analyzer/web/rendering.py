"""模型输出渲染成 HTML：Markdown（禁用原始 HTML，公式交给浏览器端的 KaTeX），以及问答回答里的出处编号。"""

from __future__ import annotations

import html
import re
import secrets
from datetime import date
from typing import Any

from markdown_it import MarkdownIt
from markupsafe import Markup, escape

from ..pipeline.qa import DANGLING_LEAD_PREFIXES
from ..pipeline.report_render import evidence_text
from ..textnorm import MATH, TEXT_SOURCE, split_code
from ..timecode import format_ms

_MARKDOWN = MarkdownIt("commonmark", {"html": False, "breaks": True}).enable("table")
_IMAGE_DATA = re.compile(r"^data:image/(?:png|jpeg|jpg|gif|webp);base64,", re.IGNORECASE)
_ORIGINAL_RENDER_IMAGE = _MARKDOWN.renderer.image


def _image_src_allowed(src: str) -> bool:
    """只放行站内绝对路径与指定图片 MIME 的 data URI；外链和协议相对地址都不生成 img。

    「/\\」开头在浏览器里等同协议相对地址；markdown-it 目前会先把反斜杠编码成 %5C，
    这里仍显式拒绝，不依赖上游的编码细节。
    """
    if src.startswith(("//", "/\\")):
        return False
    return src.startswith("/") or bool(_IMAGE_DATA.match(src))


def _render_image(tokens: Any, idx: int, options: Any, env: Any) -> str:
    """覆写 markdown-it 的 image 规则（行内图与引用式图都经过这里）；不安全地址降级为转义后的 alt 文本。"""
    token = tokens[idx]
    src = token.attrGet("src") or ""
    if _image_src_allowed(src):
        return _ORIGINAL_RENDER_IMAGE(tokens, idx, options, env)
    return html.escape(token.content or "")


_MARKDOWN.renderer.rules["image"] = _render_image
_OPEN, _CLOSE = chr(0xE000), chr(0xE001)  # 私用区字符
# 占位符是私用区字符包住「每次调用随机的 nonce + 公式编号」。正文里自带同样的字符（包括 &#xE000; 这类
# 实体经 markdown-it 解码出来的）没有这次调用的 nonce，不会被当成占位符替换。
_PLACEHOLDER = re.compile(_OPEN + r"([0-9a-f]{8})(\d+)" + _CLOSE)
# CommonMark 规定 `)**` 后紧跟文字时不算加粗结束，中文、韩文里很常见（如 **장(소장·대장)**인），渲染后补上
_LEFTOVER_BOLD = re.compile(r"\*\*([^*<>\n]+?)\*\*")
_TAG = re.compile(r"(<[^>]*>)")
_CITATION = re.compile(r"\[([QMPENTF]\d+)\]")
# 一串相邻的出处编号：编号之间可以只有空格/制表符，也可以用顿号或逗号隔开（[N1]、[T2] / [N1]，[T2]），
# 整串外面还可以带一层只包着这些编号的括号（（[N1]、[T2]）、([N1])）。
# 括号按「成对」匹配：只有左右括号都在时才当成括号组，不会留下孤立的「（」或「）」。
_CITE_ITEM = r"\[[QMPENTF]\d+\]"
_CITE_JOIN = r"(?:[ \t]*[、，,][ \t]*|[ \t]*)"
_CITE_BODY = rf"{_CITE_ITEM}(?:{_CITE_JOIN}{_CITE_ITEM})*"
_CITE_RUN = re.compile(
    rf"(?P<lead>[ \t]*)(?:"
    rf"(?P<open>[（(])[ \t]*(?P<inner>{_CITE_BODY})(?P<tail>[ \t]*)(?P<close>[）)])"
    rf"|(?P<plain>{_CITE_BODY})"
    rf")(?P<after>[ \t]+)?"
)
# 中文夹缝里的引用组：隐藏后不能留下「代 基本」中间那个空格。左侧是汉字/全角收尾标点、右侧是汉字时才吞。
_CJK_PUNCT_TAIL = "。！？；，、）】》”…"
_TABLE = re.compile(r"(<table>.*?</table>)", re.S)
_TABLE_ROW = re.compile(r"<tr\b[^>]*>.*?</tr>", re.S)
_TABLE_CELL = re.compile(r"<t([hd])\b([^>]*)>(.*?)</t\1>", re.S)
_TAG_INNER = re.compile(r"<[^>]+>")
# 一个单元格里只有整串被隐藏的引用（或干脆是空的）：旧回答表格里专设的「依据」列就是这样。
# 文字出处（〔第 1 讲 00:01〕）也包成 cite-group cite-text，只写文字出处的依据列同样整列隐藏。
_PURE_CITES = re.compile(
    r'(?:\s*<span class="cite-group(?: cite-text)?" data-evidence>.*?</span>)+\s*', re.S)
# 表格里专设的依据列，单元格只写编号：与 qa_export 的导出清洗同一套表头口径
_EVIDENCE_HEADERS = {"依据", "出处", "引用", "来源"}
_CITE_GROUP_OPEN = '<span class="cite-group" data-evidence>'
# 悬空引导词「见 [N7]。」：编号被隐藏后只剩一个「见」。它紧挨着句末标点、竖线或行尾时，把「见」一起塞进
# 这一串引用的 cite-group；「可见其作用」「常见于儿童」后面不是引用编号，不会匹配。「见」前面是成词前缀
# （常见、可见、意见……）时不算悬空引导词，前缀表与导出清洗（pipeline/qa.py）共用同一份。
_DANGLING_LEAD_GROUP = re.compile(
    r"((?:详见|参见|另见|(?<![" + DANGLING_LEAD_PREFIXES + r"])见))[ \t]*("
    + re.escape(_CITE_GROUP_OPEN) + r".*?</span>)"
    r"(?=[ \t]*(?:[，。；：、！？）》」】｜]|\n|$))"
)


def _fix_leftover_bold(html: str) -> str:
    """给渲染结果补上加粗；只看代码之外的文字，标签属性（href、title）和代码内容都不动。"""
    parts = _TAG.split(html)
    depth = 0
    for index, part in enumerate(parts):
        if index % 2:
            if part.startswith("<code"):
                depth += 1
            elif part.startswith("</code"):
                depth = max(0, depth - 1)
        elif depth == 0:
            parts[index] = _LEFTOVER_BOLD.sub(r"<strong>\1</strong>", part)
    return "".join(parts)


def render_markdown(text: str | None) -> Markup:
    """Markdown 转 HTML；公式先替换成占位符，避免其中的 * 和 _ 被当成强调，渲染后再转义放回。
    代码段（围栏代码块、行内代码）原样保留，其中的 $ 不当公式、** 也不补加粗。
    表格外面套一层 .table-wrap：宽表格在窄窗口里横向滚动，不撑破卡片。
    已知限制：链接地址里的 $（如 [a](https://e.com/$x$)）仍会被占位符破坏；转义的 \\$ 仍不被识别。"""
    spans: list[str] = []
    nonce = secrets.token_hex(4)

    def stash(match: re.Match[str]) -> str:
        spans.append(match.group(0))
        return f"{_OPEN}{nonce}{len(spans) - 1}{_CLOSE}"  # 不含冒号等行内终止符，公式多时渲染不会变慢

    def restore(match: re.Match[str]) -> str:
        index = int(match.group(2))
        if match.group(1) == nonce and index < len(spans):
            return str(escape(spans[index]))
        return match.group(0)

    source = text or ""
    pieces = [part if is_code else MATH.sub(stash, part) for part, is_code in split_code(source)]
    # 先补加粗、后恢复公式：公式里的 ** 不会被当成加粗
    html = _fix_leftover_bold(_MARKDOWN.render("".join(pieces)))
    return Markup(_TABLE.sub(r'<div class="table-wrap">\1</div>', _PLACEHOLDER.sub(restore, html)))


_SUBHEAD_P = re.compile(r"<p><strong>([^<]+)</strong></p>")
_SUBHEAD_BLOCK = re.compile(r"</?(?:ul|ol|li|table|thead|tbody|tr|td|th|blockquote)\b[^>]*>", re.I)


def _apply_subheads(segment: str) -> str:
    def repl(match: re.Match[str]) -> str:
        label = re.sub(r"\s+", "", match.group(1))
        # 判定要严：整段只有一个 strong、去掉空白不超过 24 字、结尾不是句末标点。
        if not label or len(label) > 24 or label[-1] in "。！？；":
            return match.group(0)
        return f'<p class="subhead" role="heading" aria-level="4"><strong>{match.group(1)}</strong></p>'
    return _SUBHEAD_P.sub(repl, segment)


def mark_subheads(html: Markup) -> Markup:
    """把「整段只有一个加粗短语」的段落标成小节标题（如「**一、高频必背定义**」）。

    只在 .prose 的顶层段落生效：列表、表格、引用里的加粗不动；「**核心结论**：…」这种
    后面还跟着正文的段落也不命中。调用方只把它接在答案/要点正文的 `| md` 之后，不改进
    `md` 本身，讲次阅读页和导出都不受影响。"""
    text = str(html)
    parts: list[str] = []
    cursor = 0
    depth = 0
    for token in _SUBHEAD_BLOCK.finditer(text):
        segment = text[cursor:token.start()]
        parts.append(_apply_subheads(segment) if depth == 0 else segment)
        parts.append(token.group(0))
        depth += -1 if token.group(0).startswith("</") else 1
        cursor = token.end()
    tail = text[cursor:]
    parts.append(_apply_subheads(tail) if depth == 0 else tail)
    return Markup("".join(parts))


def kp_url(course_id: int, key: int) -> str:
    """知识点的具体内容：总复习里这个知识点的条目（要点、老师原话、例题、相关资料；没生成总复习时是各讲笔记原文）。
    折叠区里的条目打开页面时自动展开（ui.js 的 reveal）。"""
    return f"/courses/{course_id}/review#k-{key}"


PAGE_GONE = "课件图片已经不在书库里"
FILE_GONE = "这个文件已经不在书库里"


def cite_label(view: dict[str, Any]) -> str:
    """正文里一个出处写成什么：第几讲几分、第几页课件；编号只有写答案的 AI 认得，不给人看。"""
    kind = view["id"][0]
    if kind == "P":
        return f"课件第 {view['page_no']} 页"
    if kind == "M":
        return str(view.get("label") or "资料里的题")
    if kind == "F":
        return "你带的文件"
    return f"第 {view['seq']} 讲" + (f" {format_ms(view['t'])}" if view.get("t") is not None else "")


def evidence_url(view: dict[str, Any]) -> str:
    """出处的链接：原话、转写、笔记、例题跳到录音的时间点；课件页是页面图片；资料题目打开资料页。
    图片或附件的文件已经不在（gone，见 qa_page.mark_gone）时为空，不给点开是 404 的链接。"""
    if view.get("gone"):
        return ""
    kind = view["id"][0]
    if kind == "P":
        return f"/materials/{view['material_id']}/pages/{view['page_no']}.png"
    if kind == "M":
        return f"/materials/{view['material_id']}"
    if kind == "F":
        return f"/courses/{view['course_id']}/qa/attachments/{view['token']}"
    time = f"?t={view['t']}" if view.get("t") is not None else ""
    return f"/lectures/{view['lecture_id']}{time}"


def _wrap_text_sources(html_fragment: str) -> str:
    """把正文里的文字出处（〔第 3 讲 12:34〕、〔《资料名》第 5 页〕，以及旧的（第 3 讲 12:34））连同
    前导空格包进 <span class="cite-group cite-text" data-evidence>：它和 [N1] 一样属于依据，关掉「显示依据」
    时一起隐藏。只看代码之外的文字节点（<code> 里不动），标签属性不碰。"""
    parts = _TAG.split(html_fragment)
    depth = 0
    for index, part in enumerate(parts):
        if index % 2:
            if part.startswith("<code"):
                depth += 1
            elif part.startswith("</code"):
                depth = max(0, depth - 1)
        elif depth == 0:
            parts[index] = TEXT_SOURCE.sub(
                lambda match: f'<span class="cite-group cite-text" data-evidence>{match.group(0)}</span>', part)
    return "".join(parts)


def _wrap_dangling_lead(fragment: str) -> str:
    """把紧邻句末标点/竖线/行尾的「见 [N7]」里的「见」挪进 cite-group：关掉依据时不会只剩一个「见」。"""
    return _DANGLING_LEAD_GROUP.sub(
        lambda match: f"{_CITE_GROUP_OPEN}{match.group(1)}{match.group(2)[len(_CITE_GROUP_OPEN):]}", fragment)


def _cell_is_pure_citations(content: str) -> bool:
    """单元格里只有被隐藏的引用（或干脆是空的）：这种列整列都是依据。"""
    text = content.strip()
    return not text or _PURE_CITES.fullmatch(text) is not None


def _mark_evidence_columns(html: str) -> str:
    """旧回答在表格里专设的「依据」列只放引用编号：给这一列的表头和各单元格加 data-evidence，
    关掉依据时整列一起隐藏，不会只剩一个「依据」表头和一片空格（口径与导出删列一致）。"""
    def fix_table(table: str) -> str:
        row_matches = list(_TABLE_ROW.finditer(table))
        rows = [list(_TABLE_CELL.finditer(row.group(0))) for row in row_matches]
        if len(rows) < 2 or len({len(cells) for cells in rows}) != 1 or len(rows[0]) < 2:
            return table
        evidence = {index for index, cell in enumerate(rows[0])
                    if _TAG_INNER.sub("", cell.group(3)).strip() in _EVIDENCE_HEADERS
                    and all(_cell_is_pure_citations(cells[index].group(3)) for cells in rows[1:])}
        if not evidence:
            return table
        out: list[str] = []
        cursor = 0
        for row, cells in zip(row_matches, rows):
            source = row.group(0)
            inner: list[str] = []
            inner_cursor = 0
            for index, cell in enumerate(cells):
                if index not in evidence or "data-evidence" in cell.group(2):
                    continue
                tag, attrs, content = cell.group(1), cell.group(2), cell.group(3)
                inner += [source[inner_cursor:cell.start()],
                          f"<t{tag}{attrs} data-evidence>{content}</t{tag}>"]
                inner_cursor = cell.end()
            inner.append(source[inner_cursor:])
            out += [table[cursor:row.start()], "".join(inner)]
            cursor = row.end()
        out.append(table[cursor:])
        return "".join(out)
    return _TABLE.sub(lambda match: fix_table(match.group(1)), html)


def _cite_title(view: dict[str, Any]) -> Markup:
    return escape(evidence_text(view).replace("转写片段", "老师的话").replace("附件「", "你带的文件「"))


def cite_links(html: Markup, evidence: dict[str, dict[str, Any]]) -> Markup:
    """把回答里的 [N1]、[T2]… 换成出处链接。只替换代码之外的文字部分，不动标签、属性和 <code> 内容
    （markdown-it 的输出里文字中的 < > 都已转义，按标签切分是可靠的）；不在 evidence 里的编号原样保留。

    前导空格或制表符和相邻的一串有效编号一起包进 <span class="cite-group" data-evidence>：
    关掉「显示依据」时整串（连同空格、编号之间的顿号/逗号、只包着这一串的外层括号）一起隐藏，
    正文里不会留下悬空空格，也不会留下孤立的「、」「，」或「（）」。

    文字出处（〔第 3 讲 12:34〕等）在这之后再包一层 cite-text，同样随依据开关隐藏。
    紧邻句末标点的悬空「见 [N7]」也一起进组，隐藏后不会留下孤零零的「见」字。"""

    def link(citation: str, view: dict[str, Any]) -> str:
        url = evidence_url(view)
        if not url:
            gone = PAGE_GONE if view["id"][0] == "P" else FILE_GONE
            return f'<span class="cite gone" title="{_cite_title(view)}（{gone}）">{escape(cite_label(view))}</span>'
        css = "cite page-link" if view["id"][0] == "P" else "cite"
        return (f'<a class="{css}" href="{escape(url)}" title="{_cite_title(view)}">'
                f"{escape(cite_label(view))}</a>")

    def wrap_run(match: re.Match[str]) -> str:
        """一段相邻编号：有效的挨着包成一组，遇到无效编号就先断开（它原样留在组外）。"""
        lead = match.group("lead") or ""
        opened = match.group("open") or ""
        body = match.group("inner") if opened else match.group("plain")
        close = match.group("close") or ""
        tail = match.group("tail") or ""
        after = match.group("after") or ""
        found = list(_CITATION.finditer(body))
        views = [evidence.get(item.group(1)) for item in found]
        before = match.string[match.start() - 1] if match.start() > 0 else ""
        following = match.string[match.end():match.end() + 1]
        # 中文夹缝：左侧汉字/全角收尾标点，右侧汉字，且整串编号都有效才把尾随空格一起藏掉。
        keep_after = bool(after) and bool(found) and all(view is not None for view in views) and (
            before in _CJK_PUNCT_TAIL or "\u4e00" <= before <= "\u9fff"
        ) and "\u4e00" <= following <= "\u9fff"
        outside_after = "" if keep_after else after
        if opened and found and all(view is not None for view in views):
            # 整串（含外层括号与分隔符）一起隐藏：关掉依据时不会留下孤立的「（」「）」或「、」「，」
            pieces: list[str] = []
            cursor = 0
            for item, view in zip(found, views):
                pieces.append(body[cursor:item.start()])
                pieces.append(link(item.group(1), view))
                cursor = item.end()
            pieces.append(body[cursor:])
            inner = "".join(pieces)
            return f'<span class="cite-group" data-evidence>{lead}{opened}{inner}{tail}{close}{after if keep_after else ""}</span>{outside_after}'
        # 没有外层括号，或有编号不在依据里：按编号逐段成组，括号与无效编号原样留在组外
        pieces: list[str] = []
        group: list[str] = []
        pending = lead + opened  # 前导空格与左括号跟着紧挨着的那一项走（有效就进组，无效就留在组外）
        cursor = 0
        for item, view in zip(found, views):
            space = pending + body[cursor:item.start()]
            pending = ""
            cursor = item.end()
            if view is None:
                if group:
                    pieces.append(f'<span class="cite-group" data-evidence>{"".join(group)}</span>')
                    group = []
                pieces.append(space + item.group(0))
            else:
                group.append(space + link(item.group(1), view))
        if group:
            suffix = after if keep_after else ""
            pieces.append(f'<span class="cite-group" data-evidence>{"".join(group)}{suffix}</span>')
        pieces.append(body[cursor:] + tail + close + outside_after)
        return "".join(pieces)

    parts = _TAG.split(str(html))
    depth = 0
    for index, part in enumerate(parts):
        if index % 2:
            if part.startswith("<code"):
                depth += 1
            elif part.startswith("</code"):
                depth = max(0, depth - 1)
        elif depth == 0:
            parts[index] = _wrap_text_sources(_wrap_dangling_lead(_CITE_RUN.sub(wrap_run, part)))
    return Markup(_mark_evidence_columns("".join(parts)))


def cn_date(day: date) -> str:
    return f"{day.month} 月 {day.day} 日"


def cn_iso(text: str) -> str:
    """2026-10-16 写成 10 月 16 日；不是日期的照原样。"""
    try:
        return cn_date(date.fromisoformat(text))
    except ValueError:
        return text


def duration(ms: int | None) -> str:
    """一段时长的说法：31 小时 31 分、45 分钟。"""
    minutes = round((ms or 0) / 60000)
    if minutes < 60:
        return f"{minutes} 分钟"
    return f"{minutes // 60} 小时" + (f" {minutes % 60} 分" if minutes % 60 else "")
