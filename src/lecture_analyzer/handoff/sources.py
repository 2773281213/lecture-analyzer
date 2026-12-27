"""一门课的原始来源：老师讲课的逐句转写、课件逐页文字，以及老师说过的考试提示。

导出交接包和入库核对都从这里取，保证两边的句号、页号和提示编号是同一套。核对只读书库里的原文，
不读交接包里的文件（代理可以改那些文件）。
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any

from ..asr.base import Segment
from ..library import Course, Library
from ..materials import MaterialStore
from ..timecode import format_ms
from .document import Cite

SCAN, SCAN_EMPHASIS = "scan", "scan_emphasis"  # 程序从转写里直接扫描出来的：直接考情、强调
# 老师原话.md 里的排列次序：必须回应的在最前（见 hints），其余先看说要考、留作业的，再看范围和强调
SIGNAL_ORDER = ("exam_hint", "homework", "scope_include", "scope_exclude", "emphasis", "common_mistake", SCAN_EMPHASIS)
STRONG_TYPES = ("exam_hint", "homework")  # 强度 3 的这两类要逐条对照成品
STRONG = 3
MAX_QUOTE_CHARS = 400
CLUSTER_GAP = 15  # 同一讲相距这么多句以内的考试提示合并成一条
REVIEW_TITLE = "复习"  # 标题里有这两个字的是总复习课：老师强调的内容也要逐条回应
REVIEW_GAP = 3  # 总复习课一句一个考点，离得近也多半是两件事，只合并紧挨着的
MUST_LIMIT = 25  # 加上总复习课的强调之后，一门课超过这么多条，就只取其中强度 3 的
KNOWN_MARGIN = 2  # 判断提示是不是导出之后才有的：离旧提示这么近的句子算同一处
MIN_TERM_CHARS = 2  # 搜索词至少这么长，一个字搜不出东西
SNIPPET_CHARS = 60  # 课件里搜到的词，前后各带这么多字

# ---------- 从转写里直接找老师说到考试的话 ----------
#
# 笔记模型挑的考点信号可能漏掉部分口头考试提示，所以再按词表直接扫一遍。分三级：
# direct 直接考情（会考、原题、指定题型、不考、范围），必须逐条回应；emphasis 强调、必背、易错，只展示；
# mention 只是提到考试、复习、作业，单独列一个文件。emphasis 存在一定误报，除总复习课外不强制回应。

DIRECT, EMPHASIS, MENTION = "direct", "emphasis", "mention"


def _any(*patterns: str) -> re.Pattern[str]:
    return re.compile("|".join(patterns), re.IGNORECASE)


# 匹配之前先把这些词换成空格（直接删掉会让前后两个字粘成新词），同一句里别的考试说法照常认：
# 韩语「시험」也指试验、检测；说的不是这次考试的；中文带「考」字、与考试无关的（「考考察」是口吃）。
_NOT_EXAM = _any(
    r"임상\s*(?:[123一二三삼이일]상\s*)?시험", r"배양\s*시험", r"시험\s*관(?![련계])", r"시험\s*실(?![수력])", r"시험적",
    r"생물학적인?\s*시험", r"시험\s*단계", r"시험하는\s*[것거]", r"시험한\s*(?:거|결과)", r"시험을\s*거치",
    r"(?:효능|독성|안정성)\s*시험", r"공\s*시험", r"시험에\s*나온\s*(?:결과|수치|데이터)",
    r"기말고사\s*다\s*끝났", r"저\s*출제관한테", "考+[虑察研]", "参考")
# 「시험에」和「나오다／내다」之间允许插几个字；动词前面要断开，免得「시험에 내용이」「끝내고」也算
_KO_IN_EXAM = (
    r"(?:시험(?:에서(?!\s*나온\s*(?:결과|수치|데이터))|에(?!서|\s*대[한해])(?:도|는|만)?|으로|\s*때|\s*볼\s*때)"
    r"|(?:기말|학기말)에(?:도|는|만)?)\s*(?:[^.?!。！？]{0,14}\s)?"
    r"(?:나[오올온옵옴와왔갈갑가간]|낼|냅니|냈|낸다|내(?:겠|요|지|는|려|고|셨|서|기)"
    r"|물어[봐보볼봤]|물어봅|들어가|포함[되돼됩]|제외[되돼됩]|빠[져지질])")
_KO_SET = r"(?:낼|냅니|내[요겠]|나[오올온옵와왔])"  # 「그대로」「문제로」后面跟着「出」
# 「计算题」不在这里：课堂上常说「出一个计算题来练习」，只在「考…计算题」和期末、考试的上下文里认
_ZH_TYPES = "主观题|客观题|论述题|简答题|选择题|填空题|名词解释|大题|问答题|画图题|识图题|判断题"
_NOT_KAO = "(?![虑察试研古核上过砸])"  # 「考」后面跟着这些字，说的不是考试
_NOT_CHU = "(?![血现芽来去口生])"  # 「出」后面跟着这些字，说的不是出题
_DIRECT = _any(
    r"(기말|학기말|중간)\s*(고사|시험)", r"시험\s*문제", r"출제", r"주관식", r"객관식", r"서술형", r"단답형", r"논술형", r"약술형",
    r"에세이\s*문제", rf"(똑같이|그대로)\s*{_KO_SET}", rf"문제(?:로)?\s*{_KO_SET}", _KO_IN_EXAM,
    r"나중에\s*시험에도", r"시험\s*(볼\s*때|보려면|시간에).*(외워|암기|답을\s*써|그대로|똑같이|정리)", r"시험\s*안\s*봐",
    r"(시험|문제)\s*미리\s*공", r"꼭\s*알아둬야\s*되는\s*문제", r"시험\s*범위", r"시험\s*나오면",
    r"\b(final\s+exam|midterm\s+exam|on\s+the\s+exam|will\s+be\s+tested|essay\s+question|exam\s+question)\b")
_DIRECT_ZH = _any(
    "必考", f"必出{_NOT_CHU}", f"(?:一定|肯定)(?:会|要)?(?:考{_NOT_KAO}|出{_NOT_CHU})", "原题", "一模一样", "[往历]年真题",
    r"(?:期末|期中)(?:考试|考题)?[^。；;？！?!]*?(?:考|出(?![现来去血芽])|让(?:你们|大家|你)|主观题|论述|简答|选择|填空|计算|大题|画图|范围|重点|分)",
    rf"(?:{_ZH_TYPES})[^。；;？！?!]*?(?:考|出(?![现来去血芽])|准备|放进|放到)",
    rf"(?:考|出)(?:一道|一个|两道|几道|成|个|过)?(?:{_ZH_TYPES})", "考(?:一道|一个|两道|几道)?计算题",
    f"会考{_NOT_KAO}", "要考(?:到|这个|的|哪|什么|这类)", f"[这那][^，。；,;]{{0,6}}要考{_NOT_KAO}",
    r"(?:考试|考卷|试卷|卷子)(?:里|中|上|时|的时候)?(?:一定|肯定|可能|经常|常常|也|就|都|还|是|会|要)*"
    rf"(?:考{_NOT_KAO}|出(?![现来去结成门发血])|有(?![点些])|问|让(?:你们|大家|你)|放)",
    "出(?:考|考试|卷子|试卷)?题|出卷子", "不(?:用|会|要)?考(?![试虑察研])", "不(?:纳入|在|算)[^。；;，,]{0,6}考试(?:范围|分)",
    "不(公布|讲)答案", "自己想.*答案", "提前公布.*(题|考)")
_NOT_TESTED = _any(  # 直接考情里也收「不考」：要回应，但不能当「会考」的依据
    "不(?:会|用|要)?考(?![试虑察研])", "不(?:纳入|在|算)[^。；;，,]{0,6}考试(?:范围|分)",
    r"시험에(?:는|도|만|서)?\s*안\s*(?:나|낼|냅|내|들어가)", r"시험\s*안\s*봐",
    r"시험에(?:서)?[^.?!。！？]{0,14}(?:(?:나오|내|들어가)지\s*(?:않|안)|제외[되돼됩]|빠[져지질])")
_EMPHASIS = _any(
    r"(꼭|반드시|무조건)\s*(알아|외워|기억|암기|숙지)", r"(꼭|반드시)\s+[^.?!。！？]{0,20}(기억하|알아두|외워야|암기해)",
    r"별표", r"(제가|내가)\s*좋아하는\s*문제", r"시험\s*(공부|때|보기|어떻게)", r"다시\s*한번\s*강조", r"제일\s*중요한",
    r"가장\s*중요한\s*(건|것|포인트|특징)", r"차이점을\s*(분명히|꼭|반드시)\s*알아",
    r"\b(must\s+memorize|key\s+point|very\s+important\s+for\s+exam)\b")
_EMPHASIS_ZH = _any(
    "(一定|必须|务必)(要)?(背|记住|掌握|全部背|记下来|牢记)", "全部背", "划重点", "考试(的|一个)?重点", "重要(的)?考点",
    "重点(内容|需要|留意)", "常考", "容易考", "可能会考", "易错点", "最容易错", "不要(搞混|弄混|选错)")
_MENTION = _any(
    "考试", "考题", "考点", "期末", "期中", _ZH_TYPES, "复习", "作业", "시험", "기말", "중간고사", "숙제", "과제", "복습",
    r"\bexam", r"\bquiz", r"\bmidterm", r"\bhomework")


def exam_talk(text: str) -> str:
    """一句转写说到考试的程度：direct / emphasis / mention，无关时为空串。"""
    text = _NOT_EXAM.sub(" ", text)
    if _DIRECT.search(text) or _DIRECT_ZH.search(text):
        return DIRECT
    if _EMPHASIS.search(text) or _EMPHASIS_ZH.search(text):
        return EMPHASIS
    return MENTION if _MENTION.search(text) else ""


def cluster(spans: Sequence[tuple[int, int]], gap: int = CLUSTER_GAP) -> list[tuple[int, int]]:
    """把相距 gap 句以内的几处（起, 止）合并。"""
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start - merged[-1][1] <= gap:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


@dataclass(frozen=True)
class LectureSource:
    seq: int
    lecture_id: int
    title: str
    segments: list[Segment]


@dataclass(frozen=True)
class MaterialSource:
    id: int
    title: str
    kind: str
    pages: dict[int, str]


@dataclass(frozen=True)
class Said:
    """提示里的一句原话。几处合并成一条提示时逐句保留，每一句说到的事都要有回应。"""

    start: int  # 没有句号时为 0
    end: int
    ms: int | None
    quote: str
    meaning: str = ""
    hinted: bool = False  # 笔记模型判定的强度 3 的考试提示：词表认不出，也算明说会考

    @property
    def says_tested(self) -> bool:
        return self.hinted or exam_talk(_NOT_TESTED.sub(" ", self.quote)) == DIRECT

    def covers(self, known: set[int]) -> bool:
        return self.start > 0 and any(n in known for n in range(self.start, self.end + 1))


@dataclass(frozen=True)
class Hint:
    """老师说过的一句与考试有关的话；number 是交接包里的 H 编号。"""

    number: int
    type: str
    strength: int
    seq: int
    start: int  # 原话所在的句号；没有句号时为 0
    end: int
    ms: int | None
    quote: str
    meaning: str
    point: str
    valid: bool  # 原话在转写里核对到了
    near: tuple[int, int] = (0, 0)  # 所属知识点在这一讲的句子范围
    strong: bool = False  # 必须逐条回应：旧的强信号、从转写扫描到的直接考情、总复习课里强调的内容
    said: tuple[Said, ...] = ()

    @property
    def when(self) -> str:
        return f"第 {self.seq} 讲" + (f" {format_ms(self.ms)}" if self.ms is not None else "")

    @property
    def says_tested(self) -> bool:
        """老师明说这里会考、会出题，可以作 ★ 的依据；只是强调、留作业、说不考的不算。"""
        return self.valid and any(said.says_tested for said in self.said)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Hint:
        hinted = data["type"] == "exam_hint" and data["strength"] >= STRONG  # 以前的清单没有逐句记
        hint = cls(**{**data, "near": tuple(data.get("near") or (0, 0)),
                      "said": tuple(Said(**{"hinted": hinted, **said}) for said in data.get("said") or [])})
        return hint if hint.said else replace(
            hint, said=(Said(hint.start, hint.end, hint.ms, hint.quote, hint.meaning, hinted),))


@dataclass(frozen=True)
class Found:
    """搜到的一处：相邻几句转写，或一页课件。"""

    cite: Cite
    text: str


class CourseSources:
    def __init__(self, library: Library, course: Course) -> None:
        self.library = library
        self.course = course
        self.lectures = {
            lecture.seq: LectureSource(lecture.seq, lecture.id, lecture.title or "未命名",
                                       library.segments(lecture.id))
            for lecture in library.lectures(course)
        }
        store = MaterialStore(library)
        self.materials = {
            material.id: MaterialSource(material.id, material.title, material.kind_label,
                                        {page.page_no: page.content_md or "" for page in store.pages(material.id)})
            for material in store.list(course)
        }

    # ---------- 出处 ----------

    def problem(self, cite: Cite) -> str:
        """出处不存在时的说明；存在时为空串。"""
        if cite.end < cite.start:
            return f"{cite.label} 的起止写反了"
        if cite.kind == "L":
            lecture = self.lectures.get(cite.ref)
            if lecture is None:
                return f"没有第 {cite.ref} 讲"
            count = len(lecture.segments)
            if not 1 <= cite.start <= cite.end <= count:
                return f"第 {cite.ref} 讲只有 S1–S{count}" if count else f"第 {cite.ref} 讲没有转写"
            return ""
        material = self.materials.get(cite.ref)
        if material is None:
            return f"没有编号为 M{cite.ref} 的课件或资料"
        missing = [n for n in range(cite.start, cite.end + 1) if n not in material.pages][:5]
        return f"「{material.title}」没有第 {'、'.join(map(str, missing))} 页" if missing else ""

    def excerpt(self, cite: Cite, margin: int = 0) -> str:
        """出处对应的原文；margin 为转写前后各多取几句（课件整页取，不需要）。"""
        if self.problem(cite):
            return ""
        if cite.kind == "L":
            segments = self.lectures[cite.ref].segments
            first, last = max(cite.start - margin, 1), min(cite.end + margin, len(segments))
            return "\n".join(f"[S{n}] {segments[n - 1].text}" for n in range(first, last + 1))
        pages = self.materials[cite.ref].pages
        return "\n".join(f"[P{n}] {pages[n]}" for n in range(cite.start, cite.end + 1))

    def origin(self, cite: Cite) -> str:
        """哪一讲、哪份课件。"""
        return f"第 {cite.ref} 讲" if cite.kind == "L" else f"课件「{self.materials[cite.ref].title}」"

    def where(self, cite: Cite) -> str:
        """给人看的出处：第 3 讲 00:42:10（S120–S125）、「课件名」第 12 页。"""
        if self.problem(cite):
            return cite.label
        if cite.kind == "L":
            when = format_ms(self.lectures[cite.ref].segments[cite.start - 1].start_ms)
            tail = f"–S{cite.end}" if cite.end != cite.start else ""
            return f"第 {cite.ref} 讲 {when}（S{cite.start}{tail}）"
        pages = f"{cite.start}–{cite.end}" if cite.end != cite.start else f"{cite.start}"
        return f"「{self.materials[cite.ref].title}」第 {pages} 页"

    def search(self, terms: Sequence[str], skip: Sequence[Cite] = ()) -> list[Found]:
        """在全部课件和转写里搜这些词（不分大小写和空格）；skip 里的出处已经标在那一条上，不再列。"""
        pattern = _term_pattern(terms)
        if pattern is None:
            return []
        found = []
        for material in self.materials.values():
            for number, page in sorted(material.pages.items()):
                text = unicodedata.normalize("NFKC", page)
                match = pattern.search(text)
                if match is not None and not _cited(skip, "M", material.id, number):
                    piece = text[max(match.start() - SNIPPET_CHARS, 0):match.end() + SNIPPET_CHARS]
                    found.append(Found(Cite("M", material.id, number, number), " ".join(piece.split())))
        for lecture in self.lectures.values():
            hits = [n for n, segment in enumerate(lecture.segments, start=1)
                    if pattern.search(unicodedata.normalize("NFKC", segment.text))
                    and not _cited(skip, "L", lecture.seq, n)]
            for start, end in cluster([(n, n) for n in hits], gap=REVIEW_GAP):
                text = " / ".join(lecture.segments[n - 1].text.strip() for n in hits if start <= n <= end)
                found.append(Found(Cite("L", lecture.seq, start, end), text[:MAX_QUOTE_CHARS]))
        return found

    # ---------- 老师的考试提示 ----------

    def hints(self) -> list[Hint]:
        """老师说过的与考试有关的话，编号后导出；必须回应的排在最前，其余按类型、强度、讲次排。"""
        must: list[Hint] = []
        others: list[Hint] = []
        stressed: list[tuple[Hint, list[Hint]]] = []  # 总复习课里强调的：合并后的一条，和它原来的几条
        for lecture in self.lectures.values():
            found, rest = self._lecture_hints(lecture)
            if REVIEW_TITLE in lecture.title:
                extra, rest = self._review_hints(lecture, rest)
                stressed += extra
            must += found
            others += rest
        if len(must) + len(stressed) > MUST_LIMIT:
            others += [hint for merged, parts in stressed if merged.strength < STRONG for hint in parts]
            stressed = [(merged, parts) for merged, parts in stressed if merged.strength >= STRONG]
        must += [merged for merged, _ in stressed]
        must.sort(key=lambda hint: (hint.seq, hint.start))
        others.sort(key=lambda hint: (SIGNAL_ORDER.index(hint.type), -hint.strength, hint.seq, hint.start))
        return [replace(hint, number=number) for number, hint in enumerate([*must, *others], start=1)]

    def _lecture_hints(self, lecture: LectureSource) -> tuple[list[Hint], list[Hint]]:
        """一讲的（必须回应的，其他）。必须回应的 = 旧的强信号 ∪ 扫描到的直接考情，相距 15 句以内合并成一条。"""
        notes = self.library.notes(lecture.lecture_id)
        ranges = [(kp.name, (min(ids), max(ids))) for kp in (notes.knowledge_points if notes else [])
                  if (ids := [i for i in kp.segment_ids if i > 0])]
        signals = self._signal_hints(lecture, dict(ranges))
        levels = [exam_talk(segment.text) for segment in lecture.segments]
        direct = [n for n, level in enumerate(levels, start=1) if level == DIRECT]
        strong = [index for index, hint in enumerate(signals) if hint.valid and hint.type in STRONG_TYPES
                  and hint.strength >= STRONG]
        spans = cluster([(signals[i].start, signals[i].end) for i in strong if signals[i].start] + [(n, n) for n in direct])
        merged = {index for index in strong if not signals[index].start}  # 没记下句号的，合并不了，单独成一条
        must = [replace(signals[index], strong=True) for index in sorted(merged)]
        for start, end in spans:
            inside = [index for index, hint in enumerate(signals) if hint.type in STRONG_TYPES and hint.valid
                      and hint.start and _close(hint, start, end)]
            merged.update(inside)
            said = [signals[index] for index in sorted(inside, key=lambda i: -signals[i].strength)]
            must.append(self._merged(lecture, start, end, said, [n for n in direct if start <= n <= end], ranges))
        rest = [hint for index, hint in enumerate(signals) if index not in merged]
        covered = spans + [(hint.start, hint.end) for hint in rest if hint.start
                           and hint.type in ("emphasis", "common_mistake")]
        margin = REVIEW_GAP if REVIEW_TITLE in lecture.title else CLUSTER_GAP
        stressed = [n for n, level in enumerate(levels, start=1) if level == EMPHASIS
                    and not any(first - margin <= n <= last + margin for first, last in covered)]
        for start, end in cluster([(n, n) for n in stressed], gap=margin):
            hits = [n for n in stressed if start <= n <= end]
            rest.append(self._scanned(lecture, start, end, SCAN_EMPHASIS, hits, ranges))
        return must, rest

    def _review_hints(self, lecture: LectureSource, rest: list[Hint]) -> tuple[list[tuple[Hint, list[Hint]]], list[Hint]]:
        """总复习课里老师强调的（说不考的除外），以及剩下的。"""
        chosen = [hint for hint in rest if hint.type != "scope_exclude" and hint.valid and hint.start]
        found = []
        for start, end in cluster([(hint.start, hint.end) for hint in chosen], gap=REVIEW_GAP):
            parts = sorted((hint for hint in chosen if start <= hint.start and hint.end <= end),
                           key=lambda hint: (-hint.strength, SIGNAL_ORDER.index(hint.type)))
            merged = self._merged(lecture, start, end, parts, [], [])
            found.append((replace(merged, strength=parts[0].strength), parts))
        return found, [hint for hint in rest if hint not in chosen]

    def _signal_hints(self, lecture: LectureSource, ranges: dict[str, tuple[int, int]]) -> list[Hint]:
        """笔记里的考点信号；回顾、例题这类与考试无关的不列。编号之后统一给。"""
        found = []
        for checked in self.library.signals(lecture.lecture_id):
            signal = checked.signal
            if signal.type not in SIGNAL_ORDER:
                continue
            ids = [i for i in checked.segment_ids if 1 <= i <= len(lecture.segments)]
            start, end = min(ids, default=0), max(ids, default=0)
            ms = lecture.segments[start - 1].start_ms if ids else None
            found.append(Hint(
                number=0, type=signal.type, strength=signal.strength, seq=lecture.seq, start=start, end=end, ms=ms,
                quote=signal.quote, meaning=signal.meaning, point=signal.knowledge_point, valid=checked.valid,
                near=ranges.get(signal.knowledge_point, (0, 0)),
                said=(Said(start, end, ms, signal.quote, signal.meaning,
                           signal.type == "exam_hint" and signal.strength >= STRONG),),
            ))
        return found

    def _scanned(self, lecture: LectureSource, start: int, end: int, kind: str, hits: list[int],
                 ranges: list[tuple[str, tuple[int, int]]]) -> Hint:
        point, near = next(((name, span) for name, span in ranges if span[0] <= start <= span[1]), ("", (0, 0)))
        said = tuple(Said(n, n, lecture.segments[n - 1].start_ms, lecture.segments[n - 1].text.strip()) for n in hits)
        return Hint(number=0, type=kind, strength=STRONG if kind == SCAN else 1, seq=lecture.seq, start=start, end=end,
                    ms=lecture.segments[start - 1].start_ms, quote=_joined(said), meaning="", point=point,
                    valid=True, near=near, said=said)

    def _merged(self, lecture: LectureSource, start: int, end: int, said: list[Hint], hits: list[int],
                ranges: list[tuple[str, tuple[int, int]]]) -> Hint:
        """合并成一条：有旧信号的用旧信号的原话、意思和知识点，扫描到的句子补在后面。"""
        base = self._scanned(lecture, start, end, SCAN, hits, ranges)
        if not said:
            return replace(base, strong=True)
        kinds = [hint.type for hint in said if hint.strength == said[0].strength]  # 同样强的里面有考试提示就按考试提示算
        quotes = _without_repeats([one for hint in said for one in hint.said] + list(base.said))
        spans = [hint.near for hint in said if hint.near != (0, 0)]
        return replace(
            base, type="exam_hint" if "exam_hint" in kinds else kinds[0], strong=True, quote=_joined(quotes), said=quotes,
            meaning=" / ".join(dict.fromkeys(hint.meaning for hint in said if hint.meaning)),
            point=said[0].point or base.point,
            near=(min(s[0] for s in spans), max(s[1] for s in spans)) if spans else base.near,
        )

    # ---------- 交出去之后有没有多出提示 ----------

    def hint_record(self, hints: Sequence[Hint]) -> dict[str, Any]:
        """导出时固定下来的提示清单，另存在交接包外面；同时记下各讲转写的指纹和提示附近的句子，入库时好比对。"""
        near = _known_sentences(hints)
        return {
            "fingerprint": self.fingerprint(), "hints": [hint.to_dict() for hint in hints],
            "lectures": {str(seq): _digest(lecture) for seq, lecture in self.lectures.items()},
            "near": {str(seq): [lecture.segments[n - 1].text for n in sorted(near.get(seq, ()))
                                if 1 <= n <= len(lecture.segments)] for seq, lecture in self.lectures.items()},
        }

    def added_hints(self, record: dict[str, Any]) -> list[Hint]:
        """现在的书库里有、导出时没有的必答提示（多半是之后又导入了一讲）；编号为 0，整理的 AI 没见过。

        转写没变的讲按句号比；变过的讲句号对不上，按句子文字比，同样的话多说了一遍也算新的。
        """
        old = [hint for hint in map(Hint.from_dict, record.get("hints") or []) if hint.strong]
        same = record.get("fingerprint") == self.fingerprint()
        digests, near = record.get("lectures") or {}, record.get("near") or {}
        before = _known_sentences(old)
        added = []
        for seq, hints in _by_lecture(hint for hint in self.hints() if hint.strong).items():
            lecture = self.lectures[seq]
            unchanged = same or digests.get(str(seq)) == _digest(lecture)
            if unchanged:
                known = before.get(seq, set())
            else:
                texts = near.get(str(seq)) or [said.quote for hint in old if hint.seq == seq for said in hint.said]
                known = _matching_sentences(lecture, hints, Counter(map(str.strip, texts)))
            quotes = {said.quote for hint in old if hint.seq == seq for said in hint.said}
            for hint in hints:
                fresh = tuple(said for said in hint.said if not said.covers(known) and said.quote not in (
                    quotes if not said.start else ()))
                if fresh:
                    added.append(replace(hint, number=0, said=fresh, quote=_joined(fresh), start=fresh[0].start,
                                         end=fresh[-1].end, ms=fresh[0].ms,
                                         meaning=" / ".join(said.meaning for said in fresh if said.meaning)))
        return added

    def mentions(self) -> dict[int, list[int]]:
        """只是提到考试、复习、作业的句子：{讲次: [句号]}。直接考情和强调已经在 hints 里。"""
        found = {seq: [n for n, segment in enumerate(lecture.segments, start=1) if exam_talk(segment.text) == MENTION]
                 for seq, lecture in self.lectures.items()}
        return {seq: numbers for seq, numbers in found.items() if numbers}

    def fingerprint(self) -> str:
        """原文指纹：导出之后书库的转写或课件变了，句号页号可能对不上，入库时要提醒。"""
        payload = {
            "lectures": [[seq, [s.text for s in lec.segments]] for seq, lec in sorted(self.lectures.items())],
            "materials": [[mid, sorted(mat.pages.items())] for mid, mat in sorted(self.materials.items())],
        }
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()


def _joined(said: Iterable[Said]) -> str:
    return " / ".join(one.quote for one in said)[:MAX_QUOTE_CHARS]


def _without_repeats(said: list[Said]) -> tuple[Said, ...]:
    """同一处的同一句话只留一次：笔记摘的原话已经在扫描到的整句里时留整句，意思跟过去。按先后排。

    不同地方说了同样的话（「这个会考」）是两件事，都留着。
    """
    kept: list[Said] = []
    for one in sorted(said, key=lambda item: -len(item.quote)):  # 长的在前，短的才找得到包含它的
        host = next((n for n, other in enumerate(kept) if one.quote in other.quote
                     and one.start <= other.end and other.start <= one.end), None)
        if host is None:
            kept.append(one)
        else:
            kept[host] = replace(kept[host], meaning=kept[host].meaning or one.meaning,
                                 hinted=kept[host].hinted or one.hinted)
    return tuple(sorted(kept, key=lambda item: item.start))


def _by_lecture(hints: Iterable[Hint]) -> dict[int, list[Hint]]:
    grouped: dict[int, list[Hint]] = {}
    for hint in hints:
        grouped.setdefault(hint.seq, []).append(hint)
    return grouped


def _known_sentences(hints: Iterable[Hint]) -> dict[int, set[int]]:
    """各讲里，这些必答提示说到的句子（前后各放宽几句）。"""
    known: dict[int, set[int]] = {}
    for hint in hints:
        for said in hint.said if hint.strong else ():
            if said.start:
                known.setdefault(hint.seq, set()).update(range(said.start - KNOWN_MARGIN, said.end + KNOWN_MARGIN + 1))
    return known


def _matching_sentences(lecture: LectureSource, hints: Sequence[Hint], pool: Counter[str]) -> set[int]:
    """转写变过的一讲里，哪些句子导出时就有；同样的话出现几次就只认几次。"""
    known = set()
    for number in sorted({n for hint in hints for said in hint.said for n in range(max(said.start, 1), said.end + 1)}):
        text = lecture.segments[number - 1].text.strip()
        if pool[text] > 0:
            pool[text] -= 1
            known.add(number)
    return known


def _digest(lecture: LectureSource) -> str:
    return hashlib.sha256("\n".join(s.text for s in lecture.segments).encode("utf-8", "surrogatepass")).hexdigest()


def usable_terms(terms: Sequence[str]) -> list[str]:
    """太短的词（一个字）搜不出东西，不算。"""
    return [term for term in terms if len("".join(term.split())) >= MIN_TERM_CHARS]


def _term_pattern(terms: Sequence[str]) -> re.Pattern[str] | None:
    """任意一个词的匹配式：词里词外的空格都不计较；英文词要从词头开始，三个字母以内的还要是整个词。"""
    patterns = []
    for term in usable_terms(terms):
        plain = "".join(unicodedata.normalize("NFKC", term).split())
        body = r"\s*".join(map(re.escape, plain))
        latin = plain.isascii() and plain[0].isalnum()
        whole = latin and len(plain) <= 3
        patterns.append((r"(?<![A-Za-z0-9])" if latin else "") + body + (r"(?![A-Za-z0-9])" if whole else ""))
    return _any(*patterns) if patterns else None


def _cited(cites: Sequence[Cite], kind: str, ref: int, number: int) -> bool:
    return any(cite.kind == kind and cite.ref == ref and cite.start <= number <= cite.end for cite in cites)


def _close(hint: Hint, start: int, end: int) -> bool:
    return hint.start <= end + CLUSTER_GAP and hint.end >= start - CLUSTER_GAP
