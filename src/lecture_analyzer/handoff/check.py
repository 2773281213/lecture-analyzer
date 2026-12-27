"""入库前的核对：每条内容有没有出处、出处存不存在、内容能不能在出处里找到依据，强考试提示有没有漏。

分三层，前两层是程序比对，第三层是另开一个不知道写作过程的模型逐条判断：
1. 出处：没标、写法认不出、讲次句号页号不存在、范围宽到等于没标，都算不通过；
2. 数字和外文缩写：不受翻译影响，直接比对（中文数字、上下标、公式写法先统一）。没找到只作提示，交给第 3 层
   特别核对——听写可能写成别的样子，单凭字面不能定错；
3. 语义：把条目和出处原文发给核对模型，只许依据所附原文判断，并逐字抄出依据；程序再核实抄的原句确实在出处里，
   核不上的不算通过。这样韩文原话、听写错字、改写润色都不会误报，模型凭印象说「有依据」也过不了。

核对模型另外回答四类问题（_Ask，同一类合成一个请求）：标了 [[H…]] 的考点，写的是不是老师说的那件事；标题里有没有
下面没讲到的事实；靠「考法：」标 ★ 的，老师说会考的是不是这个考点；说「课内没有讲清」、程序拿它写的词又搜到了的，
搜到的地方有没有讲到。带 ★ 或写了「老师说必考」的考点要有依据：标了老师明说会考的提示，或者写了一条带出处的「考法：」。
句号离得近不近只用来给「没标编号」的提示找候选，不当结论。

查不到的：原文本身讲错或听错；该写而没写的内容（强考试提示除外）；核对模型对「算不算增加了解释」的判断可能偏宽
或偏严。这些写在 docs/HANDOFF.md，也显示在结果页。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, Field
from rapidfuzz import fuzz

from ..docx_render import latex_to_readable
from ..llm.base import LLMError, LLMProvider, ModelUnavailableError, TextPart, Usage
from ..parallel import run_ordered
from ..pipeline.validate import FUZZY_THRESHOLD, MIN_FUZZY_CHARS
from ..prompts import load_prompt
from ..textnorm import normalize_zh
from .document import NO_ANSWER, Cite, Entry, is_label, parse_document, strip_marks
from .sources import CourseSources, Found, Hint, usable_terms

MAX_SENTENCES, MAX_PAGES = 80, 6  # 一处出处最多这么宽，再宽就起不到核对作用
EXCERPT_MARGIN = 2  # 给核对模型看的转写，前后各多带几句
BATCH_ITEMS, BATCH_CHARS = 12, 24_000
HINT_CHARS = 120_000  # 全部提示放在一个请求里问；实在太长才分开
JUDGE_WORKERS = 4
JUDGE_VERSION = "5"  # 核对提示词或判定口径变了就改，旧缓存作废
HINT_BEFORE, HINT_AFTER = 150, 80  # 没标编号时，出处落在原话前后这么多句以内的标题列为候选
HINT_CONTEXT = 40, 15  # 判断老师指的是哪件事，给模型看原话之前、之后这么多句
MAX_CANDIDATES = 3
SECTION_CHARS = 4000  # 一个考点写的内容，发给模型的最多这么长
MAX_FOUND = 60  # 每条「课内没有讲清」最多记下这么多处搜到的地方
MIN_REASON_CHARS = 6  # 「为什么没收录」除去套话至少这么多个汉字
SHOW_FOUND = 40  # 终端里每条最多列这么多处
MAX_ASK_FOUND = 100  # 搜到的超过这么多处，就是词太常见，要换更具体的
FOUND_MARGIN = 4  # 搜到的句子，给模型看前后各这么多句；课件给整页

# 问题的种类：（说明，是否挡住入库）
ISSUES: dict[str, tuple[str, bool]] = {
    "format": ("格式", True),
    "no_cite": ("没有出处", True),
    "bad_cite": ("出处不存在", True),
    "wide_cite": ("出处范围太宽", True),
    "unsupported": ("出处里找不到依据", True),
    "partial": ("部分内容没有依据", True),
    "conflict": ("与原文不符", True),
    "evidence": ("依据没核上", True),
    "title": ("标题里有下面没讲到的内容", True),
    "star": ("★ 或「老师说会考」没有依据", True),
    "unsearched": ("说课内没有，但没写搜过哪些词，或者词太宽", True),
    "told": ("说课内没有讲清，其实讲到了", True),
    "unchecked": ("没做语义核对", True),
    "hint_missing": ("强考试提示没有覆盖", True),
    "hint_wrong": ("标了提示编号，写的不是老师说的那件事", True),
    "hint_partly": ("考试提示只写了一部分", False),
    "tokens": ("数字或缩写在出处里没直接找到", False),
    "stale": ("书库内容在导出后变过", False),
    "choice": ("选题说明", False),
}
JudgeFactory = Callable[[], LLMProvider]  # 怎么建一个核对模型的连接；每个线程各建一个，不共用
NO_BASIS = ("no_cite", "bad_cite", "unsupported", "partial", "conflict", "evidence")
_LABEL_ADVICE = "这一条没有标出处。以冒号结尾的行，只有「题目：」「条件：」「现象：」这类固定写法不用标，其他的要标出处或并进下一行"
M = TypeVar("M", bound=BaseModel)


class Verdict(BaseModel):
    id: int
    verdict: Literal["supported", "partial", "unsupported", "conflict"]
    evidence: list[str]
    problem: str


class VerdictBatch(BaseModel):
    verdicts: list[Verdict]


class HintAnswer(BaseModel):
    id: int
    topic: str  # 老师指的是哪件事，用中文说；原话是外文时用户只看得懂这个
    answered: bool
    missed: list[int]  # 没有回应的原话序号
    lacking: list[str] = Field(default_factory=list)  # 老师一口气说了几项的，资料里没写的那几项；以前的回答里没有这一项
    problem: str


class HintAnswers(BaseModel):
    verdicts: list[HintAnswer]


class TitleAnswer(BaseModel):
    id: int
    ok: bool
    problem: str


class TitleAnswers(BaseModel):
    verdicts: list[TitleAnswer]


class ClaimAnswer(BaseModel):
    id: int
    topic: str  # 老师说会考的是哪件事
    ok: bool
    problem: str


class ClaimAnswers(BaseModel):
    verdicts: list[ClaimAnswer]


class SearchAnswer(BaseModel):
    id: int
    told: list[int]  # 搜到的地方里，哪几处讲到了
    problem: str


class SearchAnswers(BaseModel):
    verdicts: list[SearchAnswer]


@dataclass
class Issue:
    kind: str
    line: int
    heading: str
    text: str
    detail: str

    @property
    def label(self) -> str:
        return ISSUES[self.kind][0]

    @property
    def blocking(self) -> bool:
        return ISSUES[self.kind][1]


@dataclass
class HintStatus:
    """一条提示的着落。

    state：covered 模型看过，写的就是这件事；partly 写的是这件事，但老师说的几项没写全（只提醒，不挡入库）；
    wrong 标了编号但写的不是；unjudged 标了，还没判断；
    explained 说明了为什么不收录；missing 没有回应；reference 不要求回应、只供参考。
    """

    hint: Hint
    state: str
    note: str = ""
    headings: list[str] = field(default_factory=list)  # 编号标在哪几个考点上
    maybe: list[str] = field(default_factory=list)  # 没标编号，但引用了附近内容的考点
    topic: str = ""
    added: bool = False  # 导出交接包之后才有的，整理时看不到

    @property
    def label(self) -> str:
        return f"（导出之后新增）{self.hint.when}" if self.added else f"H{self.hint.number}（{self.hint.when}）"

    def to_dict(self) -> dict[str, Any]:
        hint = self.hint
        return {
            "state": self.state, "note": self.note, "headings": self.headings, "maybe": self.maybe, "topic": self.topic,
            "added": self.added, "number": hint.number, "type": hint.type, "strength": hint.strength,
            "strong": hint.strong, "seq": hint.seq, "start": hint.start, "end": hint.end, "ms": hint.ms,
            "when": hint.when, "quote": hint.quote, "meaning": hint.meaning, "point": hint.point,
            "said": [asdict(said) for said in hint.said],
        }


@dataclass
class Search:
    """一处「课内没有讲清」：搜过哪些词，全部课件和转写里命中了哪里。"""

    entry: Entry
    terms: list[str]
    found: list[Found]


@dataclass
class CheckReport:
    items: int = 0
    issues: list[Issue] = field(default_factory=list)
    hints: list[HintStatus] = field(default_factory=list)  # 全部提示；必须回应的看 required
    searches: list[Search] = field(default_factory=list)
    evidence: dict[int, list[str]] = field(default_factory=dict)  # 行号 → 核实过的课内原句
    unanswered: list[str] = field(default_factory=list)  # 成品里写明「老师未公布答案」的考点
    judge: str = ""  # 做语义核对的模型；空串表示没做
    judge_error: str = ""
    choices: dict[int, str] = field(default_factory=dict)  # 考点标题的行号 → 整理的 AI 写的选题理由，没有核对
    unread: list[str] = field(default_factory=list)  # 整理的 AI 自己写明没读完的材料

    @property
    def blocking(self) -> list[Issue]:
        return [issue for issue in self.issues if issue.blocking]

    @property
    def passed(self) -> bool:
        return not self.blocking

    @property
    def required(self) -> list[HintStatus]:
        return [status for status in self.hints if status.hint.strong]

    @property
    def no_basis(self) -> int:
        """找不到课内依据的条数（一条有几个问题只算一次）。"""
        return len({issue.line for issue in self.issues if issue.kind in NO_BASIS})

    def to_dict(self) -> dict[str, Any]:
        return {
            "items": self.items, "passed": self.passed, "no_basis": self.no_basis,
            "judge": self.judge, "judge_error": self.judge_error, "unanswered": self.unanswered,
            "issues": [{"kind": i.kind, "label": i.label, "blocking": i.blocking, "line": i.line,
                        "heading": i.heading, "text": i.text, "detail": i.detail} for i in self.issues],
            "hints": [status.to_dict() for status in self.hints],
            "searches": [{"line": s.entry.line, "heading": s.entry.heading, "text": s.entry.text, "terms": s.terms,
                          "total": len(s.found), "found": [{"cite": f.cite.label, "text": f.text}
                                                           for f in s.found[:MAX_FOUND]]} for s in self.searches],
            "evidence": {str(line): quotes for line, quotes in self.evidence.items()},
            "choices": {str(line): reason for line, reason in self.choices.items()},
            "unread": self.unread,
        }


def save_json(path: Path, data: Any) -> None:
    """先写临时文件再替换：中途断电、两个进程同时写，都不会留下半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(temp, path)
                return
            except PermissionError:  # Windows 上别的进程正好在读
                if attempt == 4:
                    raise
                time.sleep(0.05)
    finally:
        temp.unlink(missing_ok=True)


# ---------- 数字与外文缩写 ----------

_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9]*")
_CN_NUMBER = re.compile(r"[零〇一二两三四五六七八九十百千万]+(?:点[零〇一二三四五六七八九]+)?")
_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000, "万": 10_000}
_KO_ALONE = {"하나": 1, "둘": 2, "셋": 3, "넷": 4, "다섯": 5, "여섯": 6, "일곱": 7, "여덟": 8, "아홉": 9}
_KO_BEFORE = {"한": 1, "두": 2, "세": 3, "네": 4, **{word: value for word, value in _KO_ALONE.items() if value >= 5}}
# 「인터넷」里有「넷」：前面不能连着别的字，后面只能跟助词
_KO_WORD = re.compile(rf"(?<![가-힣])({'|'.join(_KO_ALONE)})(?:은|는|이|가|을|를|의|에|으?로|도|만|와|과|랑|씩|쯤|째|뿐|이고|이나"
                      r"|이라|이에요|예요|입니다|이다|다|밖에)?(?![가-힣])")
# 「한 두 세 네 열」单看可能是别的词（세포 细胞、열 发热），后面跟着量词才算数字
_KO_COUNTED = re.compile(rf"(?<![가-힣])(열)?\s*({'|'.join(_KO_BEFORE)})?\s*"
                         r"(?:가지|종류|개|번|명|단계|층|쌍|마리|시간|달|살|배|차례|조각|분절|그룹|줄|장|곳|권|부분|문제|형태)")


# 转成可读文字以后还剩下的公式命令（\frac、\text 这些），不是课里的缩写，不拿去查
_LATEX_COMMAND = re.compile(r"\\(?:begin|end)\{[a-z*]+\}|\\[A-Za-z]+")


def _cn_value(text: str) -> str:
    whole, _, decimal = text.partition("点")
    if not any(ch in _CN_UNIT for ch in whole):
        number = "".join(str(_CN_DIGIT[ch]) for ch in whole)  # 「一九五七」逐位读
    else:
        total, section, digit = 0, 0, 0
        for ch in whole:
            if ch in _CN_DIGIT:
                digit = _CN_DIGIT[ch]
            elif ch == "万":
                total, section, digit = (total + section + digit) * 10_000, 0, 0
            else:
                section += (digit or 1) * _CN_UNIT[ch]
                digit = 0
        number = str(total + section + digit)
    return _canonical(number + (f".{''.join(str(_CN_DIGIT[ch]) for ch in decimal)}" if decimal else ""))


def _canonical(number: str) -> str:
    whole, _, decimal = number.partition(".")
    decimal = decimal.rstrip("0")
    return (whole.lstrip("0") or "0") + (f".{decimal}" if decimal else "")


def _plain(text: str, formula: bool = False) -> str:
    """公式转可读文字，全角、上下标统一成普通字符，去掉千分位逗号；formula 表示整段都是公式。"""
    text = unicodedata.normalize("NFKC", latex_to_readable(text, is_block=formula))
    return re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)


def hard_tokens(text: str, formula: bool = False) -> tuple[list[str], list[str]]:
    """条目里要逐个核对的数字和外文词（两个字母以上，或字母带数字如 T2、E6）。"""
    plain = _LATEX_COMMAND.sub(" ", _plain(text, formula))
    words = [w for w in _LATIN.findall(plain) if len(w) >= 2]
    spans = [m.span() for m in _LATIN.finditer(plain)]
    numbers = [_canonical(m.group(0)) for m in _NUMBER.finditer(plain)
               if not any(a <= m.start() < b for a, b in spans)]
    return list(dict.fromkeys(numbers)), list(dict.fromkeys(words))


def _korean_numbers(text: str) -> set[str]:
    found = {str(_KO_ALONE[word]) for word in _KO_WORD.findall(text)}
    for ten, unit in _KO_COUNTED.findall(text):
        if ten or unit:
            found.add(str((10 if ten else 0) + _KO_BEFORE.get(unit, 0)))
    return found


def missing_tokens(text: str, excerpt: str, formula: bool = False) -> list[str]:
    """条目里有、出处原文里没直接出现的数字和外文词。"""
    source = _plain(excerpt)
    compact = "".join(ch for ch in source.lower() if ch.isalnum())
    known = {_canonical(n) for n in _NUMBER.findall(source)}
    known |= {_cn_value(n) for n in _CN_NUMBER.findall(source)}
    known |= _korean_numbers(source)
    words = {w.lower() for w in _LATIN.findall(source)}
    numbers, latin = hard_tokens(text, formula)
    missing = [n for n in numbers if n not in known]
    for word in latin:
        lower = word.lower()
        if lower in words or (len(lower) >= 3 and lower in compact):
            continue
        if len(lower) >= 5 and any(fuzz.ratio(lower, other) >= FUZZY_THRESHOLD for other in words):
            continue
        missing.append(word)
    return missing


# ---------- 语义核对 ----------

_STAR = re.compile(r"[★☆⭐]\ufe0f?")
_NUMBERING = re.compile(r"^\s*(?:第\s*[\d一二三四五六七八九十]+\s*[题组][、.．:：]?|[（(][\d一二三四五六七八九十]{1,3}[)）]"
                        r"|[\d一二三四五六七八九十]{1,3}(?:[、）)]|[.．](?!\d)))\s*")
_CHAPTER = re.compile(r"第\s*[\d一二三四五六七八九十、,，和与至–~-]+\s*[章讲]")
_TEACHER_SAID = re.compile(r"老师说[^，,；;（）()]*(?=[，,；;）)])")  # 跟着 ★ 加上或去掉的「（老师说必考）」
_LOOSE_COMMA = re.compile(r"(?<=[（(])[\s，,；;、·]+|[\s，,；;、·]+(?=[）)])")


def _bare(text: str) -> str:
    """去掉 ★ 和开头的编号：它们变了，内容没有变，不用重新核对。"""
    return _NUMBERING.sub("", _STAR.sub("", text).strip()).strip()


def _bare_title(text: str) -> str:
    """标题再去掉第几章、第几讲。"""
    return re.sub(r"[（(][）)]", "", _LOOSE_COMMA.sub("", _CHAPTER.sub("", _bare(text)))).strip()


def _context(heading: str) -> str:
    """核对一条内容时附带的所在标题：只说明在讲什么，老师怎么说的也去掉。"""
    return _bare_title(_TEACHER_SAID.sub("", heading))


def _digest(*parts: str) -> str:
    raw = json.dumps([JUDGE_VERSION, *parts], ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()


@dataclass
class _JudgeItem:
    entry: Entry
    excerpt: str
    missing: list[str]

    def key(self, model: str) -> str:
        return _digest(model, _context(self.entry.heading), _bare(self.entry.text), self.excerpt)

    def render(self, number: int) -> str:
        extra = f"\n请特别核对：{'、'.join(self.missing)}" if self.missing else ""
        return (f"## 资料 {number}\n所在标题：{_context(self.entry.heading) or '（无）'}\n"
                f"资料文字：{_bare(self.entry.text)}{extra}\n出处原文：\n{self.excerpt}")


@dataclass(frozen=True)
class _Ask:
    """问核对模型的一道题：hint 这个考点写的是不是提示说的事（ref 是提示编号和考点的行号），title 标题有没有多出事实，
    claim 「考法：」说的是不是这个考点，search 搜到的地方有没有讲到（后三种的 ref 是行号）。"""

    kind: str
    ref: tuple[int, ...]
    text: str

    def key(self, model: str) -> str:
        return _digest(model, self.kind, self.text)


@dataclass(frozen=True)
class _AskKind:
    label: str
    prompt: str
    answers: type[BaseModel]
    answer: type[BaseModel]
    batch: int  # 一个请求最多几道、多少字
    chars: int


_ASK_KINDS = {
    "hint": _AskKind("提示", "handoff_check_hints", HintAnswers, HintAnswer, 1000, HINT_CHARS),
    "claim": _AskKind("考点", "handoff_check_claims", ClaimAnswers, ClaimAnswer, 1000, HINT_CHARS),
    "search": _AskKind("说法", "handoff_check_searched", SearchAnswers, SearchAnswer, 1000, HINT_CHARS),
    "title": _AskKind("标题", "handoff_check_titles", TitleAnswers, TitleAnswer, 40, BATCH_CHARS),
}
Answers = dict[tuple[str, tuple[int, ...]], Any]


class JudgeCache:
    """核对结论的缓存：改了几条就只重判那几条。放在交接包之外，代理碰不到。"""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path is not None else {}
        except (OSError, ValueError):
            data = {}
        self.data: dict[str, Any] = data if isinstance(data, dict) else {}

    def get(self, key: str, schema: type[M] = Verdict) -> M | None:
        try:
            return schema.model_validate(self.data[key])
        except (KeyError, ValueError):
            return None

    def put(self, key: str, verdict: BaseModel) -> None:
        self.data[key] = verdict.model_dump()

    def save(self) -> None:
        if self.path is not None:
            save_json(self.path, self.data)


_ORIGIN = re.compile(r"(?m)^【出处：.*】$")  # 程序在每段原文前面加的抬头，不是原文
_LECTURE_NUMBER = re.compile(r"第\s*[\d、,，和与至–~-]+\s*讲")  # 「第 8 讲」看抬头就知道对不对，不用当数字核对


def verified_quotes(quotes: Sequence[str], excerpt: str) -> list[str]:
    """核对模型抄的依据里，确实出现在出处原文的那些。"""
    source = normalize_zh(re.sub(r"\[[SP]\d+\]", "", _ORIGIN.sub("", excerpt)))
    good = []
    for quote in quotes:
        text = normalize_zh(re.sub(r"\[[SP]\d+\]", "", quote))
        if len(text) >= MIN_FUZZY_CHARS and (text in source or fuzz.partial_ratio(text, source) >= FUZZY_THRESHOLD):
            good.append(" ".join(quote.split()))
    return good


T = TypeVar("T")


def _batches(items: Sequence[T], size_of: Callable[[T], int], most: int, chars: int) -> list[list[T]]:
    batches: list[list[T]] = []
    size = 0
    for item in items:
        length = size_of(item) + 100
        if not batches or len(batches[-1]) >= most or size + length > chars:
            batches.append([])
            size = 0
        batches[-1].append(item)
        size += length
    return batches


def _judge_batch(provider: LLMProvider, batch: Sequence[_JudgeItem]) -> tuple[dict[int, Verdict], Usage]:
    text = "\n\n".join(item.render(number) for number, item in enumerate(batch, start=1))
    result = provider.generate_structured([TextPart(text)], VerdictBatch, system=load_prompt("handoff_check"),
                                          effort="medium")
    return {v.id: v for v in result.output.verdicts if 1 <= v.id <= len(batch)}, result.usage


def _own_provider(factory: JudgeFactory) -> Callable[[], LLMProvider]:
    """每个线程各建一个连接，同一线程里重复用。"""
    own = threading.local()

    def get() -> LLMProvider:
        if not hasattr(own, "provider"):
            own.provider = factory()
        return own.provider

    return get


def judge_items(items: Sequence[_JudgeItem], factory: JudgeFactory, model: str, cache: JudgeCache,
                on_usage: Callable[[Usage], None], progress: Callable[[str], None]) -> dict[int, Verdict]:
    """逐条语义核对，返回 {行号: 结论}。漏判的、依据在原文里核不上的，再问一遍。"""
    provider = _own_provider(factory)
    done: dict[int, Verdict] = {}
    pending = []
    for item in items:
        cached = cache.get(item.key(model))
        if cached is None:
            pending.append(item)
        else:
            done[item.entry.line] = cached
    for attempt in range(2):
        batches = _batches(pending, lambda item: len(item.excerpt) + len(item.entry.text), BATCH_ITEMS, BATCH_CHARS)
        if not batches:
            break
        # 复查的是还没定下来的，数目从已经核对过的接着数，不会倒退
        progress(f"语义核对：已核对 {len(items) - len(pending)} / {len(items)} 条" + ("（复查）" if attempt else ""))
        again: list[_JudgeItem] = []
        settled: set[int] = set()

        def settle(index: int, outcome: tuple[dict[int, Verdict], Usage]) -> None:
            verdicts, usage = outcome
            on_usage(usage)
            for number, item in enumerate(batches[index], start=1):
                verdict = verdicts.get(number)
                if verdict is None:
                    again.append(item)
                    continue
                verdict = verdict.model_copy(update={"id": item.entry.line,
                                                     "evidence": verified_quotes(verdict.evidence, item.excerpt)})
                done[item.entry.line] = verdict
                if verdict.verdict == "supported" and not verdict.evidence:
                    again.append(item)
                else:
                    cache.put(item.key(model), verdict)
            settled.update(item.entry.line for item in batches[index])
            progress(f"语义核对：已核对 {len(items) - len(pending) + len(settled) - len(again)} / {len(items)} 条")

        try:
            run_ordered(batches, lambda batch: _judge_batch(provider(), batch), workers=JUDGE_WORKERS, on_done=settle)
        finally:
            cache.save()
        pending = again
    return done


def _cached_answers(asks: Sequence[_Ask], model: str, cache: JudgeCache) -> Answers:
    found = {(ask.kind, ask.ref): cache.get(ask.key(model), _ASK_KINDS[ask.kind].answer) for ask in asks}
    return {key: answer for key, answer in found.items() if answer is not None}


def judge_asks(asks: Sequence[_Ask], factory: JudgeFactory, model: str, cache: JudgeCache,
               on_usage: Callable[[Usage], None], progress: Callable[[str], None]) -> Answers:
    """逐条内容以外的核对，返回 {（种类, 编号）: 回答}；漏答的再问一遍。"""
    provider = _own_provider(factory)
    done = _cached_answers(asks, model, cache)

    def work(batch: Sequence[_Ask]) -> tuple[dict[int, BaseModel], Usage]:
        kind = _ASK_KINDS[batch[0].kind]
        text = "\n\n".join(f"## {kind.label} {number}\n{ask.text}" for number, ask in enumerate(batch, start=1))
        result = provider().generate_structured([TextPart(text)], kind.answers, system=load_prompt(kind.prompt),
                                                effort="medium")
        return {answer.id: answer for answer in result.output.verdicts}, result.usage

    def settle(index: int, outcome: tuple[dict[int, BaseModel], Usage]) -> None:
        answers, usage = outcome
        on_usage(usage)
        for number, ask in enumerate(batches[index], start=1):
            if (answer := answers.get(number)) is not None:
                done[ask.kind, ask.ref] = answer
                cache.put(ask.key(model), answer)

    for _ in range(2):
        batches = [batch for name, kind in _ASK_KINDS.items() for batch in _batches(
            [ask for ask in asks if ask.kind == name and (name, ask.ref) not in done], lambda ask: len(ask.text),
            kind.batch, kind.chars)]
        if not batches:
            break
        progress(f"核对考试提示、标题和「没有讲清」：{sum(map(len, batches))} 处")
        try:
            run_ordered(batches, work, workers=JUDGE_WORKERS, on_done=settle)
        finally:
            cache.save()
    return done


# ---------- 汇总 ----------


_SEE_POINT = re.compile(r"(?<!常)见(?:上面|下面|前面|后面|上文|下文)?的?第\s*[\d一二三四五六七八九十]+\s*[点条]")


def check_document(
    content: str, sources: CourseSources, hints: Sequence[Hint], *, explained: dict[int, str] | None = None,
    added: Sequence[Hint] = (), judges: Sequence[JudgeFactory] = (), cache: JudgeCache | None = None,
    on_usage: Callable[[LLMProvider, Usage], None] = lambda provider, usage: None,
    progress: Callable[[str], None] = lambda message: None,
) -> CheckReport:
    """核对一份成品。hints 是导出时固定下来的提示，added 是导出之后书库里新增的必答提示。

    judges 按先后试，前一个启动不了或型号不可用就换下一个；为空时不做语义核对，每条都记为「没做语义核对」。
    """
    entries = parse_document(content)
    reasons = {number: reason for number, reason in (explained or {}).items() if _says_why(reason)}
    vague = {number: reason for number, reason in (explained or {}).items() if number not in reasons}
    items = [entry for entry in entries if entry.kind == "item"]
    report = CheckReport(items=len(items))

    def add(kind: str, entry: Entry | None, detail: str) -> None:
        report.issues.append(Issue(kind, entry.line if entry else 0, entry.heading if entry else "",
                                   entry.text if entry else "", detail))

    if not entries or entries[0].kind != "heading" or entries[0].level != 1:
        add("format", None, "第一行要是「# 标题」")
    if not items:
        add("format", None, "没有任何带内容的条目")

    topics = _topics(entries)
    judged: list[_JudgeItem] = []
    valid: dict[int, list[Cite]] = {}  # 行号 → 存在、也不太宽的出处
    for entry in entries:
        if entry.unclosed:
            add("format", entry, "这个公式块或代码块没有结束（少了结尾的 $$ 或 ```），后面的内容都被当成了它的一部分")
        if entry.block == "code":
            add("format", entry, "不要用代码围栏，Word 里会留下反引号：公式用 $$ 写，文字分条写")
        if _SEE_POINT.search(entry.text):
            add("format", entry, "不写「见第几点」，把那里的内容直接写在这一条")
        for mark in entry.bad_marks:
            add("bad_cite", entry, f"认不出的出处写法「{mark}」，应写成 [[L3 S120-S135]] 或 [[M16 P12]]")
        good = valid[entry.line] = _valid_cites(entry, sources, add)
        _check_searched(entry, sources, report, add)
        if entry.kind != "item":
            continue
        if not entry.cites and not entry.bad_marks:
            add("no_cite", entry, _LABEL_ADVICE if entry.text.rstrip("* ").endswith(("：", ":")) else "这一条没有标出处")
        if not good:
            continue
        texts = [(cite, sources.excerpt(cite, EXCERPT_MARGIN)) for cite in good]
        missing = missing_tokens(_LECTURE_NUMBER.sub("", entry.text), "\n".join(text for _, text in texts),
                                 entry.block == "math")
        judged.append(_JudgeItem(entry, "\n".join(f"【出处：{sources.origin(cite)}】\n{text}" for cite, text in texts), missing))

    report.unanswered = _unanswered(entries)
    places = _marked_topics(topics)
    report.hints = _hint_states(entries, hints, places, reasons)
    claims = _exam_claims(topics, hints, valid, add)
    asks = _hint_asks(hints, places, claims, sources)
    asks += [_Ask("claim", (claim.head.line,), _claim_question(claim, valid, sources)) for claim in claims if claim.method]
    asks += [_Ask("search", (search.entry.line,), _search_question(search, topics, valid, sources))
             for search in report.searches if search.found]
    asks += [_Ask("title", (entry.line,), _title_question(entries, index)) for index, entry in enumerate(entries)
             if entry.kind == "heading"]
    verdicts, answers = _run_judge(judged, asks, judges, cache or JudgeCache(None), on_usage, progress, report)
    for item in judged:
        _settle_item(item, verdicts.get(item.entry.line), report, add)
    _settle_titles(entries, answers, report, add)
    _settle_claims(claims, answers, add)
    _settle_searches(report.searches, answers, sources, add)
    report.hints += [HintStatus(hint, "missing", added=True) for hint in added]
    for status in report.required:
        if status.state == "missing" and status.hint.number in vague:
            status.note = (f"未收录提示.md 里只写了「{vague[status.hint.number]}」：用户看不懂外文，"
                           "要用中文写明老师说了什么、为什么没收")
        _settle_hint(status, places.get(status.hint.number, []), answers, reasons, report, add)
    report.issues.sort(key=lambda issue: (not issue.blocking, issue.line))
    return report


def _valid_cites(entry: Entry, sources: CourseSources, add: Callable[[str, Entry, str], None]) -> list[Cite]:
    good = []
    for cite in entry.cites:
        problem = sources.problem(cite)
        width = cite.end - cite.start + 1
        if problem:
            add("bad_cite", entry, problem)
        elif width > (MAX_SENTENCES if cite.kind == "L" else MAX_PAGES):
            unit = f"{MAX_SENTENCES} 句" if cite.kind == "L" else f"{MAX_PAGES} 页"
            add("wide_cite", entry, f"{cite.label} 跨了 {width}，一处最多 {unit}，请缩到真正讲这一点的地方")
        else:
            good.append(cite)
    return good


def _check_searched(entry: Entry, sources: CourseSources, report: CheckReport,
                    add: Callable[[str, Entry, str], None]) -> None:
    """说「课内没有讲清」的，要写明搜过哪些词；程序照着把全部课件和转写搜一遍，搜到的交给模型看有没有讲到。"""
    terms = usable_terms(entry.searched)
    if terms:
        found = sources.search(terms, entry.cites)
        if len(found) <= MAX_ASK_FOUND:
            report.searches.append(Search(entry, terms, found))
        else:
            add("unsearched", entry, f"「{'；'.join(terms)}」搜到 {len(found)} 处，太多了，没法逐处核对：换更具体的词")
    elif entry.searched or (entry.not_covered and not (entry.kind == "heading" and entry.level <= 2)):  # 大标题只是分节
        add("unsearched", entry, "先用中文、韩文、英文的关键词把全部课件和转写搜一遍；确实都没有，再在行末写上搜过的词，"
                                 "如 [[搜过 关键阶段；핵심 단계；key stage]]（每个词至少两个字）")


def _unanswered(entries: Sequence[Entry]) -> list[str]:
    """写明「老师未公布答案」的考点。小标题只写着「题目」时，取上一级的考点标题。"""
    found = []
    above: list[Entry] = []
    for entry in entries:
        if entry.kind == "heading":
            above = [title for title in above if title.level < entry.level] + [entry]
            if entry.level <= 2:
                continue
        if NO_ANSWER not in entry.text:
            continue
        inner = [title for title in reversed(above) if title.level > 1]
        topics = [title.text for title in inner if title.level <= 3 and not is_label(title.text)]
        found.append(next(iter([*topics, *(title.text for title in [*inner, *above])]), f"第 {entry.line} 行"))
    return list(dict.fromkeys(found))


def _run_judge(judged: list[_JudgeItem], asks: list[_Ask], judges: Sequence[JudgeFactory], cache: JudgeCache,
               on_usage: Callable[[LLMProvider, Usage], None], progress: Callable[[str], None],
               report: CheckReport) -> tuple[dict[int, Verdict], Answers]:
    for position, factory in enumerate(judges):
        last = position + 1 == len(judges)
        report.judge = ""
        try:
            provider = factory()
        except LLMError as exc:  # 命令行没装等
            report.judge_error = str(exc)
            progress(f"核对用的模型启动不了：{exc}" + ("" if last else "；换下一个"))
            continue
        report.judge_error = ""
        model = report.judge = provider.profile.model

        def used(usage: Usage, provider: LLMProvider = provider) -> None:
            on_usage(provider, usage)

        try:
            verdicts = judge_items(judged, factory, model, cache, used, progress)
            return verdicts, judge_asks(asks, factory, model, cache, used, progress)
        except LLMError as exc:
            used(exc.usage)
            if isinstance(exc, ModelUnavailableError) and not last:
                progress(f"核对用的型号 {model} 不可用，换下一个")
                continue
            report.judge_error = str(exc)  # 额度用完、没登录等：照实记下没核对完，不当作通过
            return ({item.entry.line: found for item in judged if (found := cache.get(item.key(model))) is not None},
                    _cached_answers(asks, model, cache))
    return {}, {}


def _settle_item(item: _JudgeItem, verdict: Verdict | None, report: CheckReport,
                 add: Callable[[str, Entry, str], None]) -> None:
    entry = item.entry
    if item.missing:
        add("tokens", entry, "、".join(item.missing))
    if verdict is None:
        add("unchecked", entry, "核对模型没有给出结论" if report.judge else "这次没有调用核对模型")
        return
    if verdict.evidence:
        report.evidence[entry.line] = verdict.evidence
    if verdict.verdict != "supported":
        add(verdict.verdict, entry, verdict.problem or "核对模型没有说明原因")
    elif not verdict.evidence:
        add("evidence", entry, "核对模型说有依据，但它抄的原句在出处里找不到")


def _settle_titles(entries: Sequence[Entry], answers: Answers, report: CheckReport,
                   add: Callable[[str, Entry | None, str], None]) -> None:
    skipped = 0
    for entry in entries:
        if entry.kind != "heading":
            continue
        answer = answers.get(("title", (entry.line,)))
        if answer is None:
            skipped += 1
        elif not answer.ok:
            add("title", entry, answer.problem or "核对模型没有说明原因")
    if skipped:
        report.issues.append(Issue("unchecked", 0, "", "标题", f"有 {skipped} 个标题没有核对"))


def _settle_searches(searches: Sequence[Search], answers: Answers, sources: CourseSources,
                     add: Callable[[str, Entry, str], None]) -> None:
    """写了「课内没有讲清」、别处其实讲到了的，不能入库，并说出讲在哪里。"""
    for search in searches:
        if not search.found:
            continue
        answer = answers.get(("search", (search.entry.line,)))
        told = [search.found[n - 1].cite for n in answer.told if 1 <= n <= len(search.found)] if answer is not None else []
        if told:
            places = "；".join(f"{sources.where(cite)}，出处写 [[{cite.label}]]" for cite in dict.fromkeys(told))
            add("told", search.entry, f"{answer.problem.rstrip('。. ')}。讲到的地方：{places}。"
                                      "打开看，把讲到的内容写进来、标上那里的出处，去掉「没有讲清」")
        elif answer is None or answer.told:
            add("unchecked", search.entry, f"搜到 {len(search.found)} 处，没有判断那里有没有讲到")


# ---------- 发给模型的问题：标题、考试提示、搜到的地方 ----------


def _topics(entries: Sequence[Entry]) -> list[list[Entry]]:
    """按考点分开：### 标题和它下面的全部内容（连同小标题）是一份；大标题、大节标题和直接写在大节下面的，各自一份。"""
    topics: list[list[Entry]] = []
    level = 0  # 现在这个考点标题的级别，0 表示不在考点里
    for entry in entries:
        if entry.kind == "heading" and (not level or entry.level <= level):
            level = entry.level if entry.level > 2 else 0
            topics.append([entry])
        elif level:
            topics[-1].append(entry)
        else:
            topics.append([entry])
    return topics


def _under(entries: Sequence[Entry], index: int) -> list[Entry]:
    """一个标题下面的全部内容，包括小标题的，到下一个同级或更高的标题为止。"""
    level = entries[index].level
    end = next((n for n in range(index + 1, len(entries)) if entries[n].kind == "heading" and entries[n].level <= level),
               len(entries))
    return list(entries[index + 1:end])


def _written(entries: Sequence[Entry]) -> str:
    text = "\n".join(f"{'#' * entry.level} {_bare_title(entry.text)}" if entry.kind == "heading"
                     else f"- {_bare(entry.text)}" for entry in entries)
    return text if len(text) <= SECTION_CHARS else text[:SECTION_CHARS] + "\n（后面还有，太长没有列出）"


def _title_question(entries: Sequence[Entry], index: int) -> str:
    return (f"标题：{_bare_title(entries[index].text)}\n标题下面的内容：\n"
            f"{_written(_under(entries, index)) or '（下面没有内容）'}")


def _hint_question(hint: Hint, written: str, sources: CourseSources) -> str:
    lines = [f"老师的原话（第 {hint.seq} 讲）："]
    for number, said in enumerate(hint.said, start=1):
        where = f"[S{said.start}] " if said.start else ""
        lines.append(f"({number}) {where}「{said.quote}」" + (f" 大意：{said.meaning}" if said.meaning else ""))
    if hint.start:
        lines += ["原话前后的转写：", _around(Cite("L", hint.seq, hint.start, hint.end), sources)]
    if hint.point:
        lines.append(f"笔记里把它归在（可能不准）：{hint.point}")
    return "\n".join([*lines, "资料里标了这条提示的地方写的是：", written])


def _search_question(search: Search, topics: Sequence[list[Entry]], valid: dict[int, list[Cite]],
                     sources: CourseSources) -> str:
    entry = search.entry
    topic = next(topic for topic in topics if any(one is entry for one in topic))
    lines = [f"资料里的说法：{_bare(entry.text)}", f"所在考点：{_context(topic[0].heading) or '（无）'}"]
    if others := [one for one in topic[1:] if one is not entry]:
        lines += ["这个考点里的其他内容：", _written(others)]
    if cites := valid.get(entry.line):
        lines += ["这一条自己标的出处（已经看过，只用来弄清说的是什么）：", *(sources.excerpt(cite) for cite in cites)]
    lines.append("搜到的地方：")
    for number, found in enumerate(search.found, start=1):
        lines.append(f"({number}) {sources.origin(found.cite)}，{found.cite.label}\n{sources.excerpt(found.cite, FOUND_MARGIN)}")
    return "\n".join(lines)


def _marked_topics(topics: Sequence[list[Entry]]) -> dict[int, list[list[Entry]]]:
    """提示编号 → 标在了哪几个考点上。标在小标题、条目上的算它所在的考点；「# 」「## 」标题上的不算。"""
    places: dict[int, list[list[Entry]]] = {}
    for topic in topics:
        if topic[0].kind == "heading" and topic[0].level <= 2:
            continue
        for number in dict.fromkeys(number for entry in topic for number in entry.hints):
            places.setdefault(number, []).append(topic)
    return places


def _hint_states(entries: Sequence[Entry], hints: Sequence[Hint], places: dict[int, list[list[Entry]]],
                 explained: dict[int, str]) -> list[HintStatus]:
    statuses = []
    for hint in hints:
        headings = list(dict.fromkeys(_title_of(topic[0]) for topic in places.get(hint.number, [])))
        if not hint.strong:
            statuses.append(HintStatus(hint, "reference", headings=headings))
        elif headings:
            statuses.append(HintStatus(hint, "unjudged", headings=headings))
        elif hint.number in explained:
            statuses.append(HintStatus(hint, "explained", explained[hint.number]))
        else:
            statuses.append(HintStatus(hint, "missing", maybe=_nearby_titles(entries, hint)))
    return statuses


def _hint_asks(hints: Sequence[Hint], places: dict[int, list[list[Entry]]], claims: Sequence[_Claim],
               sources: CourseSources) -> list[_Ask]:
    """每条提示标在几个考点上就问几次，合起来问说明不了每一个都对。不要求回应的提示，只问拿它标 ★ 的考点。"""
    starred = {(hint.number, claim.head.line) for claim in claims for hint in claim.hints}
    return [_Ask("hint", (hint.number, topic[0].line), _hint_question(hint, _written(topic), sources))
            for hint in hints for topic in places.get(hint.number, [])
            if hint.strong or (hint.number, topic[0].line) in starred]


# ---------- ★ 和「老师说必考」的依据 ----------

_EXAM_CLAIM = re.compile(  # 标题里说这个考点会考的话
    r"老师[^，,；;。（）()]{0,8}?(?:说|讲|提|点名|预告|强调|透露|表示|指定)[^，,；;。（）()]{0,20}?(?:"
    r"(?<![思参])考(?![虑察古])|(?<![问课主])题|(?:会|要|必|可能|一定|肯定|期末|考试)出(?![血现芽来去口生])|给图|选(?:病毒|图|项))"
    r"|(?:必|会|要|常|一定|肯定|可能|容易)考(?![虑察试]|\s*[\d一二两三四五六七八九十]+\s*[道题个])|必出(?![血现])|原题")
_EXAM_WORDS = re.compile(r"(?:期末|期中)考|大题(?![材目])|(?:会|要|能|必|定|常|考试|期末|期中)出题|真题")  # 大节标题里是题型，不算
_NOT_CLAIM = re.compile(r"老师[^，,；;。（）()]{0,2}没[^，,；;。（）()]*|不(?:会|用|要)?(?:考|出题)"
                        r"|^老师预告的题(?=（|\(|$)")  # 最后一个是固定的分节名
_METHOD = re.compile(r"[*_\s]*考法[*_\s]*[:：][*_\s]*\S")
_CLAIM_ADVICE = ("去掉 ★ 和标题里「老师说必考」这类话；老师确实明说过会考的，在标题末尾标上那条提示的编号（老师原话.md 里写着"
                 "「可作 ★ 依据」的），或者在这个考点下写一条「- 考法：老师怎么说的」并标上出处")
_PLACE_ADVICE = "★ 和「老师说必考」这类话只能写在考点标题（###）上：去掉这里的；这一部分老师单独说过会考的，单列成一个考点"


@dataclass
class _Claim:
    """一个标题带 ★、或写了「老师说必考」的考点。"""

    topic: list[Entry]
    hints: list[Hint]  # 标了的提示里，老师明说会考、可以作依据的
    others: list[Hint]  # 标了、但老师没有明说会考的
    method: list[Entry]  # 标了出处的「考法：」

    @property
    def head(self) -> Entry:
        return self.topic[0]


def _exam_claims(topics: Sequence[list[Entry]], hints: Sequence[Hint], valid: dict[int, list[Cite]],
                 add: Callable[[str, Entry, str], None]) -> list[_Claim]:
    """要有依据的考点；写在考点标题以外的地方的直接报出来，不然小标题能蹭上级考点的依据。"""
    by_number = {hint.number: hint for hint in hints}
    claims: list[_Claim] = []
    for topic in topics:
        head = topic[0]
        for entry in topic:
            if _claims_exam(entry) and not (entry is head and entry.level == 3):
                add("star", entry, _PLACE_ADVICE)
        if head.level != 3 or not _claims_exam(head):
            continue
        marked = [by_number[number] for number in dict.fromkeys(number for entry in topic for number in entry.hints)
                  if number in by_number]
        claims.append(_Claim(
            topic, [hint for hint in marked if hint.says_tested], [hint for hint in marked if not hint.says_tested],
            [entry for entry in topic if entry.kind == "item" and _METHOD.match(entry.text) and valid.get(entry.line)]))
    return claims


def _claims_exam(entry: Entry) -> bool:
    if _STAR.search(entry.text) is not None:
        return entry.level != 1
    if entry.kind != "heading" or entry.level == 1:
        return False
    text = _NOT_CLAIM.sub(" ", _bare(entry.text))
    return _EXAM_CLAIM.search(text) is not None or (entry.level > 2 and _EXAM_WORDS.search(text) is not None)


def _claim_question(claim: _Claim, valid: dict[int, list[Cite]], sources: CourseSources) -> str:
    """「考法：」这几条连同标题、考点内容和老师原话前后的转写。"""
    lines = [f"考点标题：{_bare_title(claim.head.text)}", "考点里写的内容：",
             _written([entry for entry in claim.topic[1:] if entry not in claim.method]) or "（没有别的内容）"]
    for entry in claim.method:
        lines.append(f"资料写的依据：{_bare(entry.text)}")
        for cite in valid[entry.line]:
            lines += [f"依据的出处是{sources.origin(cite)} {cite.label}，连同前后的原文：", _around(cite, sources)]
    return "\n".join(lines)


def _around(cite: Cite, sources: CourseSources) -> str:
    """老师的原话连同之前、之后的转写，看得出指的是哪件事；课件给整页。"""
    if cite.kind != "L":
        return sources.excerpt(cite)
    before, after = HINT_CONTEXT
    last = min(cite.end + after, len(sources.lectures[cite.ref].segments))
    return sources.excerpt(Cite("L", cite.ref, max(cite.start - before, 1), last))


def _settle_claims(claims: Sequence[_Claim], answers: Answers, add: Callable[[str, Entry, str], None]) -> None:
    """提示、「考法：」有一样站得住就行。"""
    for claim in claims:
        line = claim.head.line
        by_hint = [(hint, answers.get(("hint", (hint.number, line)))) for hint in claim.hints]
        method = answers.get(("claim", (line,)))
        if method is not None and method.ok or any(
                hint.said[n - 1].says_tested for hint, answer in by_hint if answer is not None for n in _written_said(answer, hint)):
            continue
        if not by_hint and not claim.method:
            marks = "、".join(f"H{hint.number}" for hint in claim.others)
            add("star", claim.head, (f"标的 {marks} 里老师没有明说会考。" if marks else "") + _CLAIM_ADVICE)
        elif any(answer is None for _, answer in by_hint) or claim.method and method is None:
            add("unchecked", claim.head, "没有判断 ★ 的依据说的是不是这个考点")
        else:
            said = [f"H{hint.number} 说会考的是：{answer.topic.rstrip('。. ')}，不是这个考点" for hint, answer in by_hint]
            if method is not None:
                said.append(f"「考法：」站不住：{method.problem.rstrip('。. ')}（老师说的是：{method.topic.rstrip('。. ')}）")
            add("star", claim.head, f"{'；'.join(said)}。{_CLAIM_ADVICE}")


def _written_said(answer: HintAnswer, hint: Hint) -> set[int]:
    """这个考点写到了提示里的哪几句（从 1 编号）。"""
    return set(range(1, len(hint.said) + 1)) - set(answer.missed) if answer.answered else set()


def _lacking(answers: Sequence[HintAnswer], hint: Hint) -> list[str]:
    """老师一口气说了几项的，写到同一句的几个考点合起来还缺哪几项。同一项在两边的说法可能一长一短，互相包含就算同一项。"""
    named = [(_written_said(answer, hint), [item.strip() for item in answer.lacking if item.strip()]) for answer in answers]
    lacking = [item for index, (said, items) in enumerate(named) for item in items
               if all(any(item in one or one in item for one in others)
                      for other, (heard, others) in enumerate(named) if other != index and heard & said)]
    return [item for index, item in enumerate(lacking) if not any(item in one or one in item for one in lacking[:index])]


def _title_of(entry: Entry) -> str:
    return (entry.text if entry.kind == "heading" else entry.heading) or "（没有标题的部分）"


def _nearby_titles(entries: Sequence[Entry], hint: Hint) -> list[str]:
    """引用了同一讲、原话附近内容的考点，近的在前。只是候选：离得近不等于写的就是老师说的那件事。"""
    near: dict[str, int] = {}
    for entry in entries if hint.start else ():
        for cite in entry.cites:
            if cite.kind != "L" or cite.ref != hint.seq:
                continue
            distance = max(hint.start - cite.end, cite.start - hint.end, 0)
            if cite.end >= hint.start - HINT_BEFORE and cite.start <= hint.end + HINT_AFTER:
                title = _title_of(entry)
                near[title] = min(distance, near.get(title, distance))
    return sorted(near, key=lambda title: near[title])[:MAX_CANDIDATES]


def _settle_hint(status: HintStatus, topics: Sequence[list[Entry]], answers: Answers, explained: dict[int, str],
                 report: CheckReport, add: Callable[[str, Entry, str], None]) -> None:
    """按模型的回答定下一条必答提示的着落，没有着落的记成问题。标在几个考点上的，合起来每一句都写到才算。"""
    hint = status.hint
    judged = [(topic[0], answers.get(("hint", (hint.number, topic[0].line)))) for topic in topics]
    if status.state == "unjudged" and all(answer is not None for _, answer in judged):
        right = [(head, answer) for head, answer in judged if _written_said(answer, hint)]
        written = set().union(*(_written_said(answer, hint) for _, answer in right))
        missed = [said.quote for number, said in enumerate(hint.said, start=1) if number not in written]
        status.topic = (right or judged)[0][1].topic.rstrip("。. ")
        if not missed:
            lacking = "；".join(_lacking([answer for _, answer in right], hint))
            status.state, status.note = ("partly", f"缺：{lacking}") if lacking else ("covered", "")
            status.headings = list(dict.fromkeys(_title_of(head) for head, _ in right))
            for head, answer in judged:
                if not _written_said(answer, hint):
                    add("hint_wrong", head, f"标了 [[H{hint.number}]]，写的不是老师说的那件事（{status.topic}）。{answer.problem}"
                                            "去掉这里的编号")
        elif hint.number in explained:
            status.state, status.note = "explained", explained[hint.number]
        else:
            status.state = "wrong"
            problems = "".join(dict.fromkeys(answer.problem for _, answer in judged if answer.problem))
            status.note = problems + (f"（没有回应的原话：{'；'.join(missed)}）" if right else "")
    detail = {
        "missing": _missing_detail(status),
        "wrong": f"老师说的是：{status.topic or '（模型没有说明）'}。{status.note}",
        "partly": f"老师说的是：{status.topic or '（模型没有说明）'}。{status.note}。课内讲过的补进来，没有讲清的写明「课内没有讲清」",
        "unjudged": f"标在了「{'」「'.join(status.headings)}」，但没有判断写的是不是老师说的这件事",
    }.get(status.state)
    if detail is not None:
        kind = "unchecked" if status.state == "unjudged" else f"hint_{status.state}"
        report.issues.append(Issue(kind, 0, "", f"{status.label}：{hint.meaning or hint.quote}", detail))


def _missing_detail(status: HintStatus) -> str:
    if status.note:
        return status.note
    if status.added:
        return "这条提示是交给 AI 以后才有的（书库或识别规则变过），整理时看不到。建议在课程书架里重新「交给 AI 整理」一次"
    mark = f"[[H{status.hint.number}]]"
    if status.maybe:
        return (f"成品里没有标 {mark}。「{'」「'.join(status.maybe)}」引用了附近的内容，可能相关："
                f"先确认写的就是老师说的这件事，再把 {mark} 标在那个考点的标题末尾")
    return f"成品里没有回应这条提示。写进成品并在考点标题末尾标 {mark}，或在 未收录提示.md 里说明原因"


_EXPLAINED = re.compile(r"^\W*[Hh](\d{1,4})\W*\s*[:：]\s*(.+\S)\s*$")


def parse_explained(text: str) -> dict[int, str]:
    """未收录提示.md：每行「H12：没有写进成品的原因」。"""
    found = {}
    for line in text.splitlines():
        match = _EXPLAINED.match(line.strip())
        if match is not None:
            found[int(match.group(1))] = match.group(2)[:300]
    return found


_UNREAD = r"(?:没有?|未)读完"
_UNREAD_LINE = re.compile(rf"^\W*(?:{_UNREAD}\W*[:：]\W*(?P<what>.*\d.*)|(?P<whole>(?:第\s*[\d一二三四五六七八九十]+\s*讲|[LM]\d).*{_UNREAD}.*))$")


def parse_unread(text: str) -> list[str]:
    """未收录提示.md 里如实写明没读完的材料：每行「没读完：第 4 讲第 301 到 600 句，讲细胞培养」。"""
    matches = (_UNREAD_LINE.match(line.strip()) for line in text.splitlines())
    return [(match["what"] or match["whole"]).strip()[:300] for match in matches if match is not None]


def _says_why(reason: str) -> bool:
    """没收录的原因写得够不够清楚：只抄外文原话、只写「不是知识点」的不算。"""
    told = re.sub(r"不(?:是|算)(?:知识点|考点)|与考试无关", "", reason)
    return len(re.findall(r"[\u4e00-\u9fff]", told)) >= MIN_REASON_CHARS


def _title_key(text: str) -> str:
    """比较考点标题用：不看编号、★、第几章、「老师说…」和标点。"""
    return re.sub(r"[\W_]+", "", _context(text.lstrip("#-*•+> "))).casefold()


def _split_choice(line: str, titles: dict[str, list[Entry]]) -> tuple[list[Entry], str]:
    """「考点标题：理由」拆成（这个标题的考点，理由）；对不上时都为空。标题里也可能有冒号，先试最靠后的。"""
    for colon in reversed(list(re.finditer("[:：]", line))):
        if same := titles.get(_title_key(line[:colon.start()])):
            return same, line[colon.end():].strip("* ")
    return [], ""


def _match_choices(entries: Sequence[Entry], text: str) -> tuple[dict[int, str], list[str]]:
    """（考点标题的行号 → 理由，对不上的行）。"""
    titles: dict[str, list[Entry]] = {}
    for entry in entries:
        if entry.kind == "heading" and entry.level == 3:
            titles.setdefault(_title_key(entry.text), []).append(entry)
    choices: dict[int, str] = {}
    unknown = []
    for line in filter(None, map(str.strip, strip_marks(text).splitlines())):
        same, reason = _split_choice(line, titles)
        if reason:
            number = next((entry.line for entry in same if entry.line not in choices), same[0].line)  # 标题相同的依次对应
            choices[number] = f"{choices[number]} {reason}" if number in choices else reason
        elif not line.startswith("#"):
            unknown.append(line)
    return choices, unknown


def _essays(entries: Sequence[Entry]) -> list[Entry]:
    """论述题那一节的考点标题。"""
    found = []
    section = ""
    for entry in entries:
        if entry.kind == "heading" and entry.level <= 2:
            section = entry.text
        elif entry.kind == "heading" and entry.level == 3 and "论述" in section:
            found.append(entry)
    return found


def add_choices(report: CheckReport, content: str, text: str) -> None:
    """选题说明.md：每行「考点标题：为什么放在这种题型」，对到成品的考点标题上，记进报告。

    只是给用户看的说明，不核对；没写、对不上标题的只提示，不挡入库。
    """
    def tip(what: str, detail: str) -> None:
        report.issues.append(Issue("choice", 0, "", what, detail))

    if not text.strip():
        tip("没有 选题说明.md，或者读不了（要用 UTF-8 编码）", "结果页上看不到论述题为什么这样选，写好再入库一次就有")
        return
    entries = parse_document(content)
    report.choices, unknown = _match_choices(entries, text)
    if missing := [entry.text for entry in _essays(entries) if entry.line not in report.choices]:
        tip("；".join(missing), "这几道论述题在 选题说明.md 里没有理由，或者标题和成品里的不一致")
    if unknown:
        tip("；".join(unknown), "选题说明.md 里的这几行对不上成品里的考点标题，结果页上不会显示。要写成「考点标题：为什么放在这种题型」")


def report_lines(report: CheckReport) -> list[str]:
    """打印回终端给代理看的清单：先是必须处理的，再是要逐处看的搜索结果和提示。"""
    blocking = report.blocking
    lines = [f"共 {report.items} 条内容，{report.no_basis} 条找不到课内依据，需要处理 {len(blocking)} 处。"]
    if report.judge_error:
        lines.append(f"语义核对没有做完：{report.judge_error}")
    lines += _issue_lines("需要处理", blocking)
    if report.searches:
        lines += ["", "== 写了「课内没有讲清」的地方：下面是用你写的词搜到的原文 ==",
                  "模型认为讲到了的，已经列在「需要处理」里；其余的也请看一眼，讲到了就写进来、标上那里的出处。"]
        for search in report.searches:
            lines.append(f"- 第 {search.entry.line} 行 {search.entry.text}")
            lines.append(f"    搜过：{'；'.join(search.terms)}。" + (f"搜到 {len(search.found)} 处：" if search.found
                                                               else "全部课件和转写里都没有。"))
            lines += [f"    {found.cite.label}：{found.text}" for found in search.found[:SHOW_FOUND]]
            if len(search.found) > SHOW_FOUND:
                lines.append(f"    还有 {len(search.found) - SHOW_FOUND} 处没列出来：换更具体的词再搜，或自己在文件夹里搜")
    lines += _issue_lines("提示（不挡入库）", [issue for issue in report.issues if not issue.blocking])
    explained = [status for status in report.required if status.state == "explained"]
    if explained:
        lines += ["", "== 说明了原因、没有收录的强考试提示（会显示给用户） =="]
        lines += [f"- {s.label}{s.hint.meaning or s.hint.quote} —— {s.note}" for s in explained]
    if report.unread:
        lines += ["", "== 没有读完的材料（会显示给用户，读完了就从 未收录提示.md 里删掉） ==", *(f"- {what}" for what in report.unread)]
    return lines


def _issue_lines(title: str, issues: Sequence[Issue]) -> list[str]:
    if not issues:
        return []
    lines = ["", f"== {title} =="]
    for issue in issues:
        where = f"第 {issue.line} 行 " if issue.line else ""
        lines += [f"- [{issue.label}] {where}{issue.text}", f"    {issue.detail}"]
    return lines
