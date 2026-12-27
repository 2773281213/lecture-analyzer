"""成品 Markdown 的解析与渲染：出处标记、强考试提示标记，以及不带出处的成品版、带出处的核对版。

约定（写在交接包的 任务.md 里）：
- 每条内容自成一行，行末用 [[…]] 标出处：[[L3 S120-S135]] 是第 3 讲第 120–135 句，[[M16 P12]] 是编号 16 的
  课件第 12 页；多个出处用分号隔开：[[L3 S120-S135; M16 P12]]；
- [[H7]] 表示这个考点或这一条回应了 老师原话.md 里的 H7；标在「# 」「## 」标题上不算；
- [[搜过 关键阶段；핵심 단계；key stage]] 跟在「课内没有讲清」这类说法后面，写明搜过哪些词，也可以用 / 或 | 分隔；
- 标题、「题目：」这类固定的标签行、整行就是「老师未公布答案」的状态说明不需要出处；表头没标出处时，
  用它下面各行的出处；
- 公式块（$$）和代码块整体算一条，出处标在结尾那行后面、下一行，或者上一条（中间可以空行）；上一条以冒号
  结尾、自己没标出处时，用公式的出处。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

MARK = re.compile(r"\[\[([^\[\]\n]{1,600})\]\]")
_MARK_WITH_SPACE = re.compile(r"[ \t]*\[\[[^\[\]\n]{1,600}\]\]")
SEARCHED = "搜过"
_SPLIT = re.compile(r"[;；,，、]")
_SPLIT_TERMS = re.compile(r"[;；,，、/／|]")
_RANGE = r"(\d{1,6})(?:\s*(?:-|–|—|~|～|至|到)\s*(?:[LM]\d+\s*)?[SPsp]?\s*(\d{1,6}))?"
_LECTURE = re.compile(rf"[Ll]\s*(\d{{1,4}})\s*[:：#]?\s*[Ss]\s*{_RANGE}")
_PAGE = re.compile(rf"[Mm]\s*(\d{{1,6}})\s*[:：#]?\s*[Pp]\s*{_RANGE}")
_MORE = re.compile(rf"([SsPp])\s*{_RANGE}")  # 「L3 S10-S12, S20」里省略了讲次的后续部分
_HINT = re.compile(r"[Hh]\s*(\d{1,4})")
_HEADING = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_TABLE_SEP = re.compile(r"^\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?$")
_FENCE = re.compile(r"^(`{3,}|~{3,})")
_BULLET = re.compile(r"^(?:[-*•+]|\d{1,3}[.、)）])\s+")
NO_ANSWER = "老师未公布答案"
STATUS_NOTES = (NO_ANSWER, "课内没有讲清", "课内未讲清")  # 固定的状态说明，不是知识点；多一个字就按正文核对
# 只有这些词能单独成一行当标签，不用标出处；换成别的话就可能夹带内容（「病征由 RNA 决定：」）
_LABEL_WORDS = ("题目|题干|例题|练习|条件|已知|已知条件|现象|实验现象|问题|设问|要求|公式|步骤|计算步骤|解题步骤|解|解答|"
                "要点|答题要点|易错点|注意|说明|定义|特点|特征|区别|相同点|不同点|共同点|优点|缺点|举例|例子")
_LABEL = re.compile(rf"(?:老师(?:给出|给|提供)的)?(?:{_LABEL_WORDS})(?:[和与及、](?:{_LABEL_WORDS}))*[\d一二三四五六七八九十]{{0,2}}[:：]")
# 说课内没有讲：核对只看这一条自己的出处，查不出别处其实讲过，所以要写明搜过哪些词。主语是课件、老师、转写这些才算，
# 「患者早期没有提到发烧」是正常的知识；没有主语的，只认「……没有写明。」这样说到这里就结束的
_COURSE = r"(?:课件|讲课|讲义|老师|教授|转写|录音|课内|课上|课堂|整门课|这门课|资料|教材|板书|幻灯片|PPT|原文)"
_FIGURE = r"(?:图|表格|题目|题干|例题)"
_SAYS = r"说|强调|指出|认为|提醒|举例|讲(?![课到])"  # 「老师说这种病毒没有明确的季节性」：后面是老师讲的内容
_NO = r"(?:没有?|未)"
_WROTE = r"(?:讲清|讲明|讲到|写明|写清|说明|注明|标明|标出|标注|给出|提供|交代)"
_TOLD = (rf"(?:{_WROTE}|讲(?!课)|写(?!成)|说(?![会要必考法错])|提到|提及|提过|涉及|记载|记录|介绍|解释|明确(?!的)|给(?![药予患])"
         r"|出现(?=\s*(?:$|[。；;，,）)]|这|该|相关)))")
_NOT_THIS = r"(?![^。；;，,]{0,10}(?:答案|结论|考))"  # 「老师没有给出答案」有另外的写法，「没说会考」说的是考情
_END = r"(?=\s*(?:$|[。；;，,）)]))"
_NOT_COVERED = re.compile("|".join((
    rf"{_COURSE}(?:(?!{_SAYS})[^。；;，,：:]){{0,14}}(?:{_NO}[^。；;，,]{{0,4}}{_TOLD}{_NOT_THIS}|(?:没有|均无|都无){_END}"
    r"|不详|未详|不明确|不清楚|[查找]不到|没有?找到|未找到|[未无不]能?法?确定|暂?无(?:相关|具体|明确)*(?:说明|记载|记录|介绍|描述))",
    rf"{_FIGURE}[^。；;，,：:]{{0,12}}{_NO}[^。；;，,]{{0,2}}(?:{_WROTE}|提到|提及|明确(?!的)){_NOT_THIS}",
    rf"{_NO}在{_COURSE}[^。；;，,]{{0,6}}{_TOLD}{_NOT_THIS}",
    rf"{_NO}(?:讲清|讲明|讲到|写明|写清|注明|标明){_END}",
    rf"[：:]\s*(?:{_NO}(?:{_WROTE}|提到|提及|涉及|记载)|暂无(?:相关)?(?:说明|记载|资料)){_END}")), re.MULTILINE)


@dataclass(frozen=True)
class Cite:
    """一处出处：kind 为 L（第几讲的第几句）或 M（哪份资料的第几页），首尾都包含。"""

    kind: str
    ref: int
    start: int
    end: int

    @property
    def label(self) -> str:
        unit = "S" if self.kind == "L" else "P"
        tail = f"-{unit}{self.end}" if self.end != self.start else ""
        return f"{self.kind}{self.ref} {unit}{self.start}{tail}"


@dataclass(frozen=True)
class _Block:
    """跨行的公式块或代码块；first、last 是从 0 开始的行下标，包含首尾定界行。"""

    kind: str  # math / code
    first: int
    last: int
    closed: bool


@dataclass
class Entry:
    line: int  # 从 1 开始的行号
    kind: str  # heading / item（要有出处的内容）/ note（标签、状态说明）
    text: str  # 去掉标记后的文字
    raw: str
    level: int = 0
    heading: str = ""  # 所在的最近一级标题
    cites: list[Cite] = field(default_factory=list)
    hints: list[int] = field(default_factory=list)
    bad_marks: list[str] = field(default_factory=list)
    end: int = 0  # 最后一行的行号；单行内容与 line 相同
    unclosed: bool = False  # 公式块或代码块没有结束标记
    searched: list[str] = field(default_factory=list)  # [[搜过 …]] 里写的词
    block: str = ""  # 公式块 math、代码块 code；单行内容为空

    def __post_init__(self) -> None:
        self.end = self.end or self.line

    @property
    def not_covered(self) -> bool:
        """这一条说了课内没有讲到、没有讲清。"""
        return _NOT_COVERED.search(self.text) is not None


def parse_marks(text: str) -> tuple[list[Cite], list[int], list[str]]:
    """读出一行里的全部标记：（出处，考试提示编号，认不出的写法）。"""
    cites: list[Cite] = []
    hints: list[int] = []
    bad: list[str] = []
    for mark in MARK.finditer(text):
        previous: Cite | None = None
        for piece in filter(None, (part.strip() for part in _SPLIT.split(mark.group(1)))):
            if piece.startswith(SEARCHED):  # 后面都是搜过的词，见 search_terms
                break
            hint = _HINT.fullmatch(piece)
            if hint is not None:
                hints.append(int(hint.group(1)))
                continue
            cite = _parse_cite(piece, previous)
            if cite is None:
                bad.append(piece)
                continue
            cites.append(cite)
            previous = cite
    return list(dict.fromkeys(cites)), list(dict.fromkeys(hints)), bad


def search_terms(text: str) -> list[str]:
    """[[搜过 关键阶段；핵심 단계]] 里的词。"""
    terms: list[str] = []
    for mark in MARK.finditer(text):
        pieces = [part.strip() for part in _SPLIT_TERMS.split(mark.group(1))]
        first = next((n for n, piece in enumerate(pieces) if piece.startswith(SEARCHED)), None)
        if first is not None:
            terms += [pieces[first].removeprefix(SEARCHED).lstrip(" :：\t"), *pieces[first + 1:]]
    return list(dict.fromkeys(filter(None, terms)))


def _parse_cite(piece: str, previous: Cite | None) -> Cite | None:
    for kind, pattern in (("L", _LECTURE), ("M", _PAGE)):
        match = pattern.fullmatch(piece)
        if match is not None:
            start = int(match.group(2))
            return Cite(kind, int(match.group(1)), start, int(match.group(3) or start))
    match = _MORE.fullmatch(piece)
    if match is not None and previous is not None and (match.group(1).upper() == "S") == (previous.kind == "L"):
        start = int(match.group(2))
        return Cite(previous.kind, previous.ref, start, int(match.group(3) or start))
    return None


def strip_marks(text: str) -> str:
    return _MARK_WITH_SPACE.sub("", text)


def _split_lines(content: str) -> list[str]:
    return content.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _find_blocks(lines: list[str]) -> dict[int, _Block]:
    """找出公式块和代码块，按起始行下标索引。行内成对的 $$…$$ 不算，除非整行就是一个公式。"""
    blocks: dict[int, _Block] = {}
    index = 0
    while index < len(lines):
        text = strip_marks(lines[index]).strip()
        fence = _FENCE.match(text)
        if fence is not None:
            mark = fence.group(1)
            last = next((n for n in range(index + 1, len(lines)) if _closes_fence(lines[n], mark)), None)
            blocks[index] = _Block("code", index, last if last is not None else len(lines) - 1, last is not None)
        elif text.count("$$") % 2:
            last = next((n for n in range(index + 1, len(lines)) if strip_marks(lines[n]).count("$$") % 2), None)
            blocks[index] = _Block("math", index, last if last is not None else len(lines) - 1, last is not None)
        elif text.count("$$") == 2 and text.startswith("$$") and text.endswith("$$"):
            blocks[index] = _Block("math", index, index, True)
        index = blocks[index].last + 1 if index in blocks else index + 1
    return blocks


def _closes_fence(line: str, mark: str) -> bool:
    text = strip_marks(line).strip()
    return len(text) >= len(mark) and set(text) == {mark[0]}


def _block_entry(block: _Block, lines: list[str], heading: str, previous: Entry | None) -> Entry:
    """一个块算一条。出处依次看：首尾两行、块后只写了标记的那一行、上一条。"""
    edges = [lines[block.first]] if block.first == block.last else [lines[block.first], lines[block.last]]
    if block.kind == "code":
        inner = lines[block.first + 1:block.last if block.closed else block.last + 1]
        edges = edges[1:] if block.closed else []
    else:
        inner = [strip_marks(lines[n]) if n in (block.first, block.last) else lines[n]
                 for n in range(block.first, block.last + 1)]
    text = "\n".join(line.replace("$$", "").strip() if block.kind == "math" else line.rstrip() for line in inner)
    text = "\n".join(line for line in text.split("\n") if line.strip())
    cites, hints, bad = parse_marks("\n".join(edges))
    end = block.last
    after = lines[end + 1] if end + 1 < len(lines) else ""
    if MARK.search(after) and not strip_marks(after).strip() and (not cites or search_terms(after)):
        end += 1
        edges.append(after)
        cites, hints, bad = parse_marks("\n".join(edges))
    if not cites and not bad and previous is not None and _next_to(previous, lines, block.first):
        cites = list(previous.cites)
    return Entry(block.first + 1, "item", _BULLET.sub("", text), lines[block.first], 0, heading, cites, hints, bad,
                 end=end + 1, unclosed=not block.closed, searched=search_terms("\n".join(edges)), block=block.kind)


def _next_to(previous: Entry, lines: list[str], index: int) -> bool:
    """上一条和下标 index 这一行之间没有别的内容，最多隔着空行。"""
    return not any(line.strip() for line in lines[previous.end:index])


def parse_document(content: str) -> list[Entry]:
    """逐行解析成品；空行、分隔线和表格的分隔行不返回，公式块和代码块各算一条。"""
    lines = _split_lines(content)
    blocks = _find_blocks(lines)
    entries: list[Entry] = []
    heading = ""
    index = -1
    while (index := index + 1) < len(lines):
        if index in blocks:
            previous = entries[-1] if entries else None
            entry = _block_entry(blocks[index], lines, heading, previous)
            if previous is not None and previous.kind == "item" and _next_to(previous, lines, index) \
                    and not previous.cites and not previous.bad_marks and previous.text.endswith(("：", ":")):
                previous.cites = list(entry.cites)  # 「滴度按下式计算：」这样的引导行，用公式的出处核对
            entries.append(entry)
            index = entry.end - 1
            continue
        raw = lines[index]
        stripped = raw.strip()
        if not stripped or _TABLE_SEP.match(stripped) or re.fullmatch(r"[-*_]{3,}", stripped):
            continue
        cites, hints, bad = parse_marks(stripped)
        searched = search_terms(stripped)
        clean = strip_marks(stripped).strip()
        title = _HEADING.match(clean)
        if title is not None:
            heading = title.group(2)
            entries.append(Entry(index + 1, "heading", heading, raw, len(title.group(1)), heading, cites, hints, bad,
                                 searched=searched))
            continue
        following = lines[index + 1].strip() if index + 1 < len(lines) else ""
        table_head = "|" in stripped and bool(following) and "|" in following and bool(_TABLE_SEP.match(following))
        text = _BULLET.sub("", clean.lstrip("> ").strip()).strip()
        if table_head and not cites and not bad:
            cites = _row_cites(lines[index + 2:])
        kind = "note" if not cites and _is_note(text) else "item"
        if text:
            entries.append(Entry(index + 1, kind, text, raw, 0, heading, cites, hints, bad, searched=searched))
    return entries


def _row_cites(lines: list[str]) -> list[Cite]:
    """表头下面各行的出处合在一起：表头自己没标时，用它们核对。"""
    found: list[Cite] = []
    for line in lines:
        if not line.strip() or "|" not in line:
            break
        found += parse_marks(line)[0]
    return list(dict.fromkeys(found))


def _is_note(text: str) -> bool:
    plain = re.sub(r"[*_\s]", "", text)
    return plain.strip("（）()。.！!；;") in STATUS_NOTES or _LABEL.fullmatch(plain) is not None


def is_label(text: str) -> bool:
    """标题只是「题目」「条件」这类词，本身说明不了是哪个考点。"""
    return _LABEL.fullmatch(re.sub(r"[*_\s:：]", "", text) + "：") is not None


def document_title(content: str, default: str) -> str:
    entry = next((e for e in parse_document(content) if e.kind == "heading"), None)
    return entry.text[:120] if entry is not None and entry.level == 1 else default


def _strip_lines(content: str) -> list[str]:
    """逐行去掉标记；公式块、代码块内部原样保留（a[[0]] 这类写法不是标记）。"""
    lines = _split_lines(content)
    inside = {n for block in _find_blocks(lines).values() for n in range(block.first + 1, block.last)}
    return [line if n in inside else strip_marks(line).rstrip() for n, line in enumerate(lines)]


def clean_markdown(content: str, keep: Callable[[int], bool] | None = None) -> str:
    """成品版：去掉全部出处与提示标记，其余原样。keep(第几行) 为假的行不要，不给就全要。"""
    return "\n".join(line for number, line in enumerate(_strip_lines(content), start=1)
                     if keep is None or keep(number)).strip() + "\n"


def annotated_markdown(content: str, detail: Callable[[Entry], list[str]], preface: list[str],
                       keep: Callable[[int], bool] | None = None) -> str:
    """核对版：每条内容下面用引用行列出处、课内原文和核对结果；开头是核对概况。keep 见 clean_markdown。"""
    by_line = {entry.end: entry for entry in parse_document(content)}
    out: list[str] = []
    placed = False
    for number, line in enumerate(_strip_lines(content), start=1):
        if keep is not None and not keep(number):
            continue
        out.append(line)
        entry = by_line.get(number)
        if entry is None:
            continue
        if entry.raw.lstrip().startswith("|"):  # 表格行之间插不进说明，出处直接接在这一行最后一格里
            notes = "；".join(detail(entry))
            if notes:
                out[-1] = re.sub(r"\s*\|\s*$", "", out[-1]) + f"（{notes}） |"
        else:
            out += [f"  > {line}" for line in detail(entry)]
        if entry.kind == "heading" and entry.level == 1 and not placed:
            out += ["", *preface, ""]
            placed = True
    if not placed:
        out = [*preface, "", *out]
    return "\n".join(out).strip() + "\n"
