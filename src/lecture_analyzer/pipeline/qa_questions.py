"""识别作业附件里的多道编号题目，供问答的多题分支使用。

题目编号只在按顺序递增时才算新题；遇到「一、单选题」「二、简答题」「第一部分」等节标题时
允许从 1 重新开始，也允许跨节连续编号，并保留「二、3」这样的显示编号。题内小问（1）（2）、
小数（2.5、0.9%）和题块里的数字都留在题干里。第一题之前的说明性文字作为共用材料，附在
每道题的检索和回答输入里。

同一套拆题结果还有第二种用法：学生把一份「1. …2. …」的复习要点清单当附件、并明确要求
「总结/整理知识点」时，这些短条目是**知识点条目**而不是作业题（`detect_topic_outline`）。
两者共用拆题状态机，但进入条件相反：作业题要够长、像问句、可能有选项；要点清单要短、
条数多、基本不是问句，而且问题里必须有总结/复习/知识点的意图，否则一律按原来的单题路径。

拆题是纯代码、不调模型：先把超星分页导航这类「全局递增数字链」清掉，再用一个小状态机
按行解析。状态机的每一步都拆成独立的小函数，避免一个巨型循环里同时维护六七种状态。
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, replace

from ..exam_plans import normalize_type

# 超星作业页每页重复的页头；整行匹配，避免误删题干里的「作业」二字。
# 注意不删「一. 单选题」——它交给节标题处理，否则会丢掉节前缀和题型继承。
_PAGE_HEADER = re.compile(
    r"^\s*(?:作业|暂时保存|提交|选择题专项练习|题量\s*[:：].*|"
    r"满分\s*[:：].*|作答时间\s*[:：].*)\s*$"
)
_PAGE_MARKER = re.compile(r"^\s*【第\s*\d+\s*页】\s*$")
_PURE_NUMBER = re.compile(r"^\s*(\d{1,3})\s*$")
_MARKERS = (
    ("cn", re.compile(r"^\s*第\s*(\d{1,3})\s*题\s*[：:、.．]?\s*")),
    ("dun", re.compile(r"^\s*(\d{1,3})\s*、\s*")),
    # (?!\d) 放在 \s* 之前：拒绝 2.5 / 0.9%，但接纳「2. 58岁男性…」
    ("dot", re.compile(r"^\s*(\d{1,3})\s*[.．](?!\d)\s*")),
    ("paren", re.compile(r"^\s*(\d{1,3})\s*[)）]\s*")),
)
# A. xxx / A、xxx / A xxx / 独占一行的 A（超星 PDF 的选项形态）
_OPTION = re.compile(r"^\s*[A-H](?:\s*[、.．：:)]\s*|\s+\S|\s*$)")
_CHOICE_HINT = re.compile(r"单选题|多选题|选择题|判断题")
_CHOICE_WORD_HINT = re.compile(r"单选|多选|选择题")  # 不含「判断题」：判断题的题干里也常出现这两个字
_HEADER_SIGNAL = re.compile(r"作业|题量\s*[:：]|共\s*\d+\s*题|单选题|选择题")
_SECTION_CN = re.compile(r"^\s*([一二三四五六七八九十]+)\s*[、.．]\s*([^\n]{0,45})$")
_SECTION_PART = re.compile(
    r"^\s*(第\s*[一二三四五六七八九十\d]+\s*(?:部分|大题))\s*[：:、.．]?\s*([^\n]{0,30})$"
)
_SECTION_HINT = re.compile(r"题|单选|多选|选择|简答|名词|论述|判断|填空|计算|案例|分析|部分")
_SENTENCE_PUNCT = re.compile(r"[？?。；;！!：:]")
_PREAMBLE_HINT = re.compile(r"作业要求|答题要求|注意事项|考试要求|评分标准")
_QUESTION_WORDS = re.compile(r"[？?]|简述|论述|说明|分析|计算|列举|比较|试述|如何|哪些|什么|为什么")
# 问题框里出现这些说法时，即使带「作业」二字，也按一道题处理
_SINGLE_QUESTION_HINT = re.compile(r"作业里的?一[道个]题|这道.{0,6}题|下面这道|这一道题|这道病例")
_QUESTION_TYPE_STEM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("term", re.compile(r"名词解释|解释下列名词|解释概念|术语解释")),
    ("case", re.compile(r"病例分析|临床分析|病案分析")),
    ("essay", re.compile(r"论述|试述|分析论述")),
    ("short", re.compile(r"简述|简答")),
    ("calculation", re.compile(r"计算[一下其该]?|求.{1,10}(?:浓度|半衰期|清除率|剂量)")),
)
_JUDGE_STEM_HINT = re.compile(r"判断|是非|正误")
_CASE_SHARED_HINT = re.compile(r"患者|病例|男[，,\s]*\d+\s*岁|女[，,\s]*\d+\s*岁")
IMAGE_PLACEHOLDER = "（题目为图片，见附件）"
# 超星 PDF 常见的断行：括号跨行「(\n)」与孤立选项字母行「A\n选项文本」
_PAREN_OPEN_TAIL = re.compile(r"[（(]\s*$")
_PAREN_CLOSE_ONLY = re.compile(r"^[）)][。.;；?？:：]?$")
_STANDALONE_OPTION = re.compile(r"^[A-H]$")
_OPTION_HEAD = re.compile(r"^[A-H](?:\s*[、.．：:)]|\s*$)")
# 同一行或两列排布的选项（无节标题的作业）：A. xx  B. yy，也认「（A）潜伏期 （B）隐蔽期」这种括号写法。
# 标点后必须跟着真正的选项正文：不能紧接着另一个「字母 + 选项标点」，也不能以列举分隔符开头，
# 否则「A、B、C、D、E五型肝炎病毒…」「甲型（A）、乙型（B）…」这类字母列举会被误判成选择题。
_INLINE_OPTION = re.compile(
    r"(?<![A-Za-z0-9])([A-H])\s*[.．、)）]\s*(?![A-H]\s*[.．、)）])(?![、，,；;。])\S")


@dataclass(frozen=True)
class Question:
    """一道作业题。

    index 是全文按顺序的全局序号（内部用，从 1 起）；label 是原始显示编号（如「3」「二、3」）；
    shared 是第一题之前的共用材料（病例、阅读材料等），每道题都带同一份；
    question_type 是题型代码（与 exam_plans.QUESTION_TYPES 一致），不确定时为空串；
    topic=True 表示这是复习要点清单里的一条知识点（不是作业题），见 detect_topic_outline。
    """

    index: int
    text: str
    is_choice: bool
    label: str = ""
    shared: str = ""
    question_type: str = ""
    topic: bool = False


@dataclass(frozen=True)
class _Run:
    """一段连续递增的纯数字行（超星分页导航的候选）。"""

    start: int
    end: int
    numbers: list[int]


@dataclass(frozen=True)
class _Marker:
    number: int
    style: str
    rest: str


@dataclass
class _Block:
    number: int
    style: str
    body: list[str]
    section: str
    section_title: str


def _clean_lines(text: str) -> list[str]:
    """去掉分页标记和真正的网页控件页头，再清理导航式数字链。"""
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip()
        if not line or _PAGE_MARKER.match(line) or _PAGE_HEADER.match(line):
            continue
        lines.append(line)
    return _drop_navigation_chains(lines)


def _number_runs(lines: list[str]) -> list[_Run]:
    """找出所有「连续、公差 +1、至少 4 行」的纯数字段。"""
    runs: list[_Run] = []
    index = 0
    while index < len(lines):
        if not _PURE_NUMBER.match(lines[index]):
            index += 1
            continue
        end = index
        numbers: list[int] = []
        while end < len(lines) and _PURE_NUMBER.match(lines[end]):
            numbers.append(int(_PURE_NUMBER.match(lines[end]).group(1)))  # type: ignore[union-attr]
            end += 1
        increasing = all(right == left + 1 for left, right in zip(numbers, numbers[1:]))
        if len(numbers) >= 4 and increasing and 1 <= numbers[0] <= 300:
            runs.append(_Run(index, end - 1, numbers))
        index = end
    return runs


def _chain_runs(runs: list[_Run]) -> set[int]:
    """跨段拼接成 1..N 的长链（超星 5 列交错导航）；整条链上的行全部删掉。"""
    groups: list[list[_Run]] = []
    group: list[_Run] = []
    for run in runs:
        if run.numbers[0] == 1:
            if group:
                groups.append(group)
            group = [run]
        elif group and run.numbers[0] == group[-1].numbers[-1] + 1:
            group.append(run)
        else:
            if group:
                groups.append(group)
            group = []
    if group:
        groups.append(group)
    dropped: set[int] = set()
    for chain in groups:
        total = sum(len(run.numbers) for run in chain)
        if len(chain) >= 2 and total >= 10 and chain[0].numbers[0] == 1:
            for run in chain:
                dropped.update(range(run.start, run.end + 1))
    return dropped


def _leading_run(runs: list[_Run], lines: list[str]) -> set[int]:
    """第一题之前的孤立页首长导航段（1 开头、至少 5 行）。"""
    first_marker = next((i for i, line in enumerate(lines) if _question_marker(line)), len(lines))
    for run in runs:
        if run.numbers[0] == 1 and len(run.numbers) >= 5 and run.start < first_marker:
            return set(range(run.start, run.end + 1))
    return set()


def _drop_navigation_chains(lines: list[str]) -> list[str]:
    """只删导航式数字列，题块里的表格数据（1、80、2、40 或 1、2、3、4）原样保留。"""
    runs = _number_runs(lines)
    dropped = _chain_runs(runs) | _leading_run(runs, lines)
    return [line for index, line in enumerate(lines) if index not in dropped]


def _question_marker(line: str) -> _Marker | None:
    for style, pattern in _MARKERS:
        match = pattern.match(line)
        if match is None:
            continue
        number = int(match.group(1))
        if 1 <= number <= 300:
            return _Marker(number, style, line[match.end():].strip())
    return None


def _section_prefix(line: str) -> tuple[str, str] | None:
    """节标题返回（节 key，显示前缀）；「一、单选题」「第二部分」都算。"""
    match = _SECTION_CN.match(line)
    if match is not None:
        title = match.group(2).strip()
        if title == "" or (_SECTION_HINT.search(title) and not re.search(r"[？?。！!]", title)):
            return match.group(1), line
    match = _SECTION_PART.match(line)
    if match is not None:
        title = match.group(2).strip()
        # 「第一部分 呼吸系统」这类按系统分部的试卷标题不一定含题型词：只要不是句子就认
        if title == "" or not _SENTENCE_PUNCT.search(title):
            prefix = re.sub(r"\s+", "", match.group(1))
            return prefix, line
    return None


def _topic_divider(line: str) -> bool:
    """像「六、动物细胞与细胞培养」这样的章节过渡短标题（不是正式节标题）。"""
    if _section_prefix(line) is not None:
        return False
    match = _SECTION_CN.match(line)
    if match is None:
        return False
    title = match.group(2).strip()
    return bool(title) and len(title) <= 18 and not _SENTENCE_PUNCT.search(title)


def _next_marker(lines: list[str], start: int) -> _Marker | None:
    for line in lines[start:start + 40]:
        marker = _question_marker(line)
        if marker is not None:
            return marker
    return None


def _accept_next(number: int, last_number: int, lines: list[str], start: int) -> bool:
    """正常 +1，或 +2/+3 且后面确实还有下一题（中间漏号但不吞后续题）。"""
    if number == last_number + 1:
        return True
    if not last_number + 2 <= number <= last_number + 3:
        return False
    for line in lines[start:start + 120]:
        marker = _question_marker(line)
        if marker is None:
            continue
        if marker.number == number + 1:
            return True
        if marker.number == last_number + 1:
            return False
    return False


def _looks_like_question_text(body: list[str]) -> bool:
    return bool(_QUESTION_WORDS.search("\n".join(body)))


def _section_label(prefix: str, number: int) -> str:
    return f"{prefix}、{number}" if prefix else str(number)


def _option_lines(text: str) -> int:
    """题块里独占一行的 A–H 选项行数。"""
    return sum(1 for line in text.splitlines() if _OPTION.match(line))


def _normalize_question_body(lines: list[str]) -> list[str]:
    """清理超星 PDF 的断行：括号跨行「(\\n)」合回「（ ）」、孤立选项字母行与下一行合并成「A. 选项」。

    只动题干正文的分行方式，不改题号、label、index 和题目顺序。
    """
    merged: list[str] = []
    for line in lines:
        text = line.strip()
        if not text:
            continue
        if merged and _PAREN_OPEN_TAIL.search(merged[-1]) and _PAREN_CLOSE_ONLY.match(text):
            merged[-1] = _PAREN_OPEN_TAIL.sub("（ ）", merged[-1]) + text[1:]
            continue
        merged.append(text)
    if sum(1 for line in merged if _STANDALONE_OPTION.match(line)) < 2:
        return merged
    result: list[str] = []
    position = 0
    while position < len(merged):
        current = merged[position]
        letter = _STANDALONE_OPTION.match(current)
        following = merged[position + 1] if position + 1 < len(merged) else None
        if letter is not None and following is not None and not _OPTION_HEAD.match(following):
            result.append(f"{letter.group(0)}. {following}")
            position += 2
            continue
        result.append(current)
        position += 1
    return result


def _has_inline_options(text: str) -> bool:
    """选项排在同一行或两列排布（无「一、选择题」节标题的作业也算客观题）。

    只认「带选项标点 + 真实选项正文」的 A–H：排除「维生素B1」「A型血」这类没有标点的写法，
    也排除「A、B、C、D、E五型肝炎病毒…」这种字母列举（标点后紧跟下一个字母标记，没有正文）。
    """
    rows = 0
    for line in text.splitlines():
        stripped = line.strip()
        letters = {match.group(1) for match in _INLINE_OPTION.finditer(stripped)}
        if len(letters) >= 3 and {"A", "B"} <= letters:
            return True
        if _INLINE_OPTION.match(stripped):
            rows += 1
    return rows >= 2


def _infer_question_type(section_title: str, body: str, is_choice: bool, shared: str) -> str:
    """识别题型代码（优先用节标题，其次看高确定性的题干线索，不确定留空）。"""
    if section_title:
        code = normalize_type(section_title)
        if code != "other":
            return code
    if is_choice:
        # 有 2 行以上 A–H 选项、同行/两列排布的选项、或题干写明单选/多选/选择题时是选择题；
        # 只有选项不足 2 行且没有这些字样时，才按「判断/是非/正误」当判断题
        if _option_lines(body) >= 2 or _has_inline_options(body) or _CHOICE_WORD_HINT.search(body):
            return "choice"
        return "judge" if _JUDGE_STEM_HINT.search(body) else "choice"
    for code, pattern in _QUESTION_TYPE_STEM_PATTERNS:
        if pattern.search(body):
            return code
    if len(shared) >= 100 and _CASE_SHARED_HINT.search(shared):
        return "case"
    return ""


def _to_question(block: _Block, index: int, shared: str, restarted: bool) -> Question:
    body = "\n".join(_normalize_question_body(block.body)).strip()
    if not body:
        body = IMAGE_PLACEHOLDER
    label = _section_label(block.section, block.number) if restarted else str(block.number)
    section_code = normalize_type(block.section_title) if block.section_title else "other"
    is_choice = (
        _looks_like_choice(body)
        or section_code in ("choice", "judge")
        or bool(re.search(r"单选|多选|选择|判断|是非|正误", block.section_title))
    )
    return Question(
        index=index,
        text=body,
        is_choice=is_choice,
        label=label,
        shared=shared,
        question_type=_infer_question_type(block.section_title, body, is_choice, shared),
    )


def _looks_like_choice(text: str) -> bool:
    return bool(_CHOICE_HINT.search(text)) or _option_lines(text) >= 2 or _has_inline_options(text)


class _Parser:
    """按行推进的拆题状态机：节标题、题号、题内子列表、作业要求各自有明确入口。"""

    def __init__(self, lines: list[str]) -> None:
        self.lines = lines
        self.blocks: list[_Block] = []
        self.before_first: list[str] = []
        self.current: _Block | None = None
        self.pending_section: tuple[str, str] | None = None
        self.section = ""
        self.section_title = ""
        self.section_style: str | None = None
        self.sublist_style: str | None = None
        self.sublist_last = 0
        self.last_number = 0
        self.has_started = False
        self.has_restarted = False
        self.preamble_hint = False

    def parse(self) -> tuple[list[_Block], list[str], bool]:
        for index, line in enumerate(self.lines):
            self._feed(index, line)
        self._finish()
        return self.blocks, self.before_first, self.has_restarted

    def _feed(self, index: int, line: str) -> None:
        section = _section_prefix(line)
        if section is not None:
            self._on_section(section, line)
            return
        if self.has_started and _topic_divider(line) and self._next_is_increasing(index):
            self._finish()
            return
        marker = _question_marker(line)
        if marker is not None:
            self._on_marker(index, line, marker)
            return
        self._on_text(line)

    def _on_section(self, section: tuple[str, str], line: str) -> None:
        if self.preamble_hint and self._is_preamble_list():
            self._clear_preamble()
        else:
            self._finish()
        self.pending_section = section
        self.sublist_style = None

    def _next_is_increasing(self, index: int) -> bool:
        marker = _next_marker(self.lines, index + 1)
        if marker is None:
            return False
        return self.last_number + 1 <= marker.number <= self.last_number + 3

    def _on_marker(self, index: int, line: str, marker: _Marker) -> None:
        if marker.number == 1 and self._is_preamble_list():
            self._clear_preamble()
        if self._in_sublist(marker):
            self.current.body.append(line)  # type: ignore[union-attr]
            self.sublist_last = marker.number
            return
        if self.pending_section is not None and self._start_pending(index, marker):
            return
        if not self.has_started:
            self._start_before_first(line, marker)
            return
        if _accept_next(marker.number, self.last_number, self.lines, index + 1):
            self._finish()
            self.sublist_style = None
            self._start(marker)
            return
        self._keep_body_marker(line, marker)

    def _start_before_first(self, line: str, marker: _Marker) -> None:
        if marker.number == 1:
            self.section_style = marker.style
            self._start(marker)
        else:
            self.before_first.append(line)

    def _start_pending(self, index: int, marker: _Marker) -> bool:
        section, title = self.pending_section
        if marker.number == 1:
            if self.has_started:
                self.has_restarted = True
            self.pending_section = None
            self.section, self.section_title = section, title
            self.section_style = marker.style
            self._start(marker)
            return True
        if self.has_started and _accept_next(marker.number, self.last_number, self.lines, index + 1):
            self.pending_section = None
            self.section, self.section_title = "", title  # 跨节连续编号：继承题型名，不加节前缀
            self.section_style = marker.style
            self._start(marker)
            return True
        return False

    def _keep_body_marker(self, line: str, marker: _Marker) -> None:
        if self.current is None:
            return
        if marker.number == 1 and self.section_style and marker.style != self.section_style:
            self.sublist_style = marker.style
            self.sublist_last = 1
        self.current.body.append(line)

    def _in_sublist(self, marker: _Marker) -> bool:
        return (
            self.current is not None
            and self.sublist_style == marker.style
            and marker.style != self.section_style
            and marker.number == self.sublist_last + 1
        )

    def _on_text(self, line: str) -> None:
        if not self.has_started:
            self.before_first.append(line)
            self.preamble_hint = self.preamble_hint or bool(_PREAMBLE_HINT.search(line))
        elif self.current is not None:
            self.current.body.append(line)

    def _start(self, marker: _Marker) -> None:
        self.current = _Block(marker.number, marker.style, [marker.rest] if marker.rest else [],
                              self.section, self.section_title)
        self.last_number = marker.number
        self.has_started = True
        if self.section_style is None:
            self.section_style = marker.style

    def _finish(self) -> None:
        if self.current is not None:
            self.blocks.append(self.current)
            self.current = None

    def _clear_preamble(self) -> None:
        self.blocks = []
        self.current = None
        self.has_started = False
        self.last_number = 0
        self.preamble_hint = False

    def _is_preamble_list(self) -> bool:
        """已收的块全是短要求句（「独立完成」「字迹工整」），不是真题。"""
        if not self.preamble_hint or self.section or not (self.blocks or self.current):
            return False
        all_blocks = [*self.blocks, *([self.current] if self.current else [])]
        if len(all_blocks) > 6:
            return False
        return all(
            len("\n".join(block.body)) < 80 and not _looks_like_question_text(block.body)
            for block in all_blocks
        )


def _shared_text(lines: list[str]) -> str:
    """第一题之前的材料；去掉作业/题量等页头和「作业要求」标题。"""
    kept = [
        line for line in lines
        if not _PAGE_HEADER.match(line) and not _PREAMBLE_HINT.search(line)
    ]
    text = "\n".join(kept).strip()
    if len(text) < 20:  # 只有「制药工程平时作业」这类标题时不算材料
        return ""
    return text[:800]


def _case_like(questions: list[Question], shared: str) -> bool:
    """一道病例分析题：很长的共用材料 + 2–4 个很短的非选择题小问。"""
    if not 2 <= len(questions) <= 4 or len(shared) < 100:
        return False
    if any(question.is_choice for question in questions):
        return False
    if any("、" in question.label for question in questions):
        return False
    tail = shared[-60:]
    if re.search(r"回答下列|回答以下|请回答|问题如下|试分析", tail):
        return True
    average = sum(len(question.text) for question in questions) / len(questions)
    return average < 55 and len(shared) > average * 2


def _split(
    text: str, *, minimum: int, max_questions: int, require_header: bool,
) -> list[Question]:
    """拆题并应用进入多题模式的判定表。"""
    if not text or len(text.strip()) < 120:
        return []
    if require_header and _SINGLE_QUESTION_HINT.search(text):
        return []
    header_signal = bool(_HEADER_SIGNAL.search(text))
    if require_header and not header_signal:
        return []
    blocks, before_first, restarted = _Parser(_clean_lines(text)).parse()
    shared = _shared_text(before_first)
    questions = [
        _to_question(block, position, shared, restarted)
        for position, block in enumerate(blocks, start=1)
    ]
    if len(questions) < minimum or len(questions) > max_questions:
        return []
    if _case_like(questions, shared):
        return []
    if not header_signal and not any(question.is_choice for question in questions):
        # 没有作业标题也没有选项：至少 2 道有实际文字的题、题长中位数 >= 12 字，
        # 放行无页头的 4 题作业和含纯图题的作业，挡住短小的病例小问。
        valid = [len(question.text) for question in questions if question.text != IMAGE_PLACEHOLDER]
        if len(valid) < 2 or statistics.median(valid) < 12:
            return []
    return questions


def split_homework_questions(
    text: str, *, max_questions: int = 200, require_header: bool = False,
) -> list[Question]:
    """把作业文本切成题目列表；不满足多题条件时返回空列表。

    require_header=True 用于问题输入框：必须有「作业/题量/共 N 题/单选题」等标题，
    并排除「这是作业里的一道题」这类单题指代，避免把一道题里的 1. 2. 3. 小问误判成作业。
    """
    return _split(text, minimum=3, max_questions=max_questions, require_header=require_header)


def combine_questions(texts: list[str]) -> list[Question]:
    """多份附件按顺序合并；每份保留自己的显示编号，全局序号重新连续编号。"""
    combined: list[Question] = []
    for attachment_no, text in enumerate(texts, start=1):
        found = _split(text, minimum=1, max_questions=200, require_header=False)
        for question in found:
            label = question.label
            if len(texts) > 1:
                label = f"{attachment_no}-{label}"
            combined.append(Question(
                index=len(combined) + 1, text=question.text, is_choice=question.is_choice,
                label=label, shared=question.shared, question_type=question.question_type,
            ))
    return combined if len(combined) >= 3 else []


def detect_homework(attachment_texts: list[str]) -> tuple[list[Question], list[int]]:
    """逐份附件识别题目；返回（合并后的题目，被拆成题目的附件下标）。

    单份附件先按 ≥3 题识别独立作业；不足 3 题的附件视为补充材料（如「参考要点」），
    不会被吞成作业题。只有所有附件单份都不足 3 题时，才把各自 ≥2 题的附件合并。
    """
    texts = list(attachment_texts)
    if not any(text.strip() for text in texts):
        return [], []
    independent = [
        (index, _split(text, minimum=3, max_questions=200, require_header=False))
        for index, text in enumerate(texts)
    ]
    found = _combine_detected([(index, questions) for index, questions in independent if questions], len(texts))
    if found:
        return found, [index for index, questions in independent if questions]
    parts = [
        (index, _split(text, minimum=2, max_questions=200, require_header=False))
        for index, text in enumerate(texts)
    ]
    found = _combine_detected([(index, questions) for index, questions in parts if questions], len(texts))
    if found:
        return found, [index for index, questions in parts if questions]
    return [], []


def _combine_detected(items: list[tuple[int, list[Question]]], text_count: int) -> list[Question]:
    """把逐份附件拆出的题目合并成全局连续编号；多份附件时显示编号带附件前缀。"""
    found: list[Question] = []
    for index, questions in items:
        for question in questions:
            label = f"{index + 1}-{question.label}" if text_count > 1 else question.label
            found.append(Question(
                index=len(found) + 1, text=question.text, is_choice=question.is_choice,
                label=label, shared=question.shared, question_type=question.question_type,
            ))
    return found if len(found) >= 3 else []


def detect_questions(attachment_texts: list[str], question: str) -> list[Question]:
    """先看附件，再看问题框；只有识别到至少 3 题时才进入多题模式。"""
    found, _consumed = detect_homework(attachment_texts)
    if found:
        return found
    return split_homework_questions(question, require_header=True)


# ---------- 复习要点清单（短条目，不是作业题） ----------

# 学生要「总结/整理知识点」时才把短条目当要点清单；只写「1. …2. …」而没有这个意图时，
# 仍按原来的单题路径处理（一条一条改作业的提问不能因为格式像清单就被拆成 26 道题）。
_TOPIC_INTENT = re.compile(
    r"总结|小结|归纳|概括|复习|整理|梳理|提纲|框架|知识点|考点|重点|串讲|回顾|清单|要点"
)
TOPIC_MIN_ITEMS = 5  # 少于这个条数按补充材料处理，不逐条检索
TOPIC_MAX_ITEMS = 200
TOPIC_ITEM_CHARS = 60  # 单条上限：作业题一般比这长
TOPIC_ITEM_MEDIAN = 40  # 单条长度中位数上限
TOPIC_ITEM_SHORT_SHARE = 0.8  # 至少这么多条不超过 TOPIC_ITEM_CHARS
TOPIC_QUESTION_SHARE = 0.5  # 带问句/设问词的条目占比上限：超过就是一份题库，不是要点清单
TOPIC_TITLE_CHARS = 24  # 网页卡片与导出标题里保留的字数


def topic_title(text: str, limit: int = TOPIC_TITLE_CHARS) -> str:
    """复习要点条目在标题里显示的文字：压成一行并截断，避免长标题撑破卡片层级。"""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _topic_like(items: list[Question], shared: str) -> bool:
    """条目是否像「复习要点清单」：条数多、每条短、基本不是问句、没有选项、不是病例小问。"""
    if not TOPIC_MIN_ITEMS <= len(items) <= TOPIC_MAX_ITEMS:
        return False
    if any(item.is_choice for item in items):
        return False
    if _case_like(items, shared):
        return False
    sizes = [len(" ".join(item.text.split())) for item in items]
    if statistics.median(sizes) > TOPIC_ITEM_MEDIAN:
        return False
    short = sum(1 for size in sizes if size <= TOPIC_ITEM_CHARS)
    if short / len(sizes) < TOPIC_ITEM_SHORT_SHARE:
        return False
    asks = sum(
        1 for item in items
        if _QUESTION_WORDS.search(item.text) or item.text.rstrip().endswith(("？", "?"))
    )
    return asks / len(items) < TOPIC_QUESTION_SHARE


def _topic_items(text: str) -> list[Question]:
    """一份附件里的要点条目；不像要点清单时返回空列表（作业页头、选项、长题干都会挡掉）。"""
    if not text or len(text.strip()) < 60 or _HEADER_SIGNAL.search(text) or _looks_like_choice(text):
        return []
    blocks, before_first, restarted = _Parser(_clean_lines(text)).parse()
    shared = _shared_text(before_first)
    items = [
        replace(_to_question(block, position, shared, restarted), topic=True)
        for position, block in enumerate(blocks, start=1)
    ]
    return items if _topic_like(items, shared) else []


def detect_topic_outline(
    attachment_texts: list[str], question: str,
) -> tuple[list[Question], list[int]]:
    """把「总结/整理这份要点」类附件识别成复习要点清单条目；返回（条目，被拆成条目的附件下标）。

    只在问题里有总结/复习/知识点这类意图时才识别：同样的「1. …2. …」在没有这个意图时
    一律返回空列表，走原来的单题路径，避免把真正的多题作业或题内小问误拆。
    条目按原文顺序编号，显示编号沿用附件里的原编号（多份附件时带附件前缀）。
    """
    if not _TOPIC_INTENT.search(str(question or "")):
        return [], []
    texts = list(attachment_texts)
    found: list[Question] = []
    consumed: list[int] = []
    for index, text in enumerate(texts):
        items = _topic_items(text)
        if not items:
            continue
        consumed.append(index)
        prefix = f"{index + 1}-" if len(texts) > 1 else ""
        for item in items:
            found.append(replace(item, index=len(found) + 1, label=f"{prefix}{item.label}"))
    if len(found) < TOPIC_MIN_ITEMS:
        return [], []
    return found, consumed
