"""题型综合判断：「重不重要」由程序算，「适合什么题型」由模型通读全课判断一次，再按名额取舍。

- 判断：模型一次看完全课，给出每个知识点的首选 / 备选题型、老师点名的题型，以及能写成大题的内容
  （可以由几个拆碎的知识点合成一道）；结果存进 review_type_map，version=2；
- 取舍：老师点名的先进论述，其余按重要程度和适合程度各一半排，取到名额为止（allocation.pick_essays），
  剩下的知识点回到各自的首选题型，由 allocation.allocate 按名额、章节比例等规则分配；
- 用户改放的题型存在 review_type_override，永远优先，重新判断也不会改回去。

version=1 是旧版逐条归类的结果：只读不写，还没有综合判断的课照旧显示（见 review_types）。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence, Set
from dataclasses import dataclass, field
from typing import Protocol

from pydantic import BaseModel

from ..exam_plans import normalize_type
from ..knowledge import CourseMemory, HistorySignal, KnowledgePoint, StoredTypeMap
from ..library import Course, Lecture, Library
from ..prompts import load_prompt
from ..render import group_by_chapter
from ..schemas import KPTypeAssign, KPTypeClassification
from ..textnorm import normalize_zh
from .allocation import AllocPoint, Allocation, AllocRules, EssayCandidate, TypeSlots, allocate, pick_essays, type_slots
from .extract import instructions_block
from .integrate import parse_key
from .memory import Item, Section, snippet
from .review import CourseMaterial, course_material_text, kp_priority, kp_priority_of
from .scoring import (
    Importance, TeachingFacts, excluded, importance, scope_conflict, shared_statement, time_marks,
)

JUDGEMENT_VERSION = 2
ESSAY_KINDS = ("过程或机制", "分类体系", "实验推理", "多方面比较")  # 只有这几类内容能写满一道大题
FULL_ESSAY_ASPECTS = 4  # 能分开写的方面不到这么多，就不算「能写满一道大题」
MAX_TYPE_ASSIGNMENTS = 2  # 每个知识点最多归入几种题型：首选和备选
HINT_SHORT_COUNT = 3  # 同一章有这么多条重要的简答题时，提示可能能合成一道论述
HINT_IMPORTANCE = 5.0

_TYPE_WORDS = re.compile(r"主观|客观|论述|简答|问答|选择|填空|判断题|计算题|名词解释|画图|画出|大题|小题|写出|选出")
_FINAL_REVIEW = re.compile(r"总复习|复习课|期末复习|考前复习|^复习")

_ESSAY_RULES = """- 只有四类内容能写成大题，kind 写它属于哪一类：「过程或机制」（完整的前后步骤或因果）、「分类体系」（按统一标准分成几类，各类能对照着写）、「实验推理」（设计、结果到结论）、「多方面比较」（两种以上的东西逐项对比）。把一个对象的结构、分类、用途、疾病等逐项介绍一遍不属于这四类，kind 写「其他」，fit 填 2。
- 先在 aspects 里列出答题时能分别展开写的方面，再定 fit：有四个以上方面、每个方面都有实质内容、合起来围绕同一个问题，才填 3；只有两三个方面，或者几条内容只是凑在一起、没有前后步骤或并列关系，填 2；只是辨析两个概念（A 和 B 有什么不同）是典型的简答题，最多填 2。其余一律不列；单个事实、数字、名词、对应关系不列，老师再强调也不列。
- 课程知识点常常切得很碎。请逐章检查：几个知识点讲的是同一过程的前后几步、同一现象的几种类型、证明同一个结论的几个实验、同一问题的几个方面时，单看每条只够简答，合起来才是一道大题，就合成一条，kps 写全组成它的知识点（一般 2–8 个）。一个知识点本身就够写满时只写它一个。
- 复习课的汇总条怎么归并知识点可以参考：老师放在一起讲、要求区分的几条，往往就是一道大题。老师已经点名出客观题、简答题的知识点不要合进来。
- 合成的大题要能用一个具体的题目问出来，不要把整章硬拼成一条；同一个知识点只能出现在一条里。
- title 写这道题的主题，用名词短语，不带编号；named 只在老师原话点名这部分出论述或主观大题时填 true；reason 写为什么能写成大题。
- 按适合程度从高到低列，最多 20 条；没有就输出空列表。"""
_NO_ESSAY_RULES = "- 这门课的考试没有论述题，essays 输出空列表。"


class TargetLike(Protocol):
    """只用到目标题型的名称和代码（review_types.TargetType）。"""

    name: str
    key: str
    plan_row: dict | None


class StoredEssayTopic(BaseModel):
    title: str
    keys: list[int]
    fit: int
    named: bool = False
    reason: str = ""


class StoredTypeAssignments(BaseModel):
    """题型判断的存储格式（存进 review_type_map.result_json）；旧版记录没有 version，读出来是 1。"""

    assignments: dict[int, list[str]]
    version: int = 1
    names: dict[int, str] = {}  # 判断时的知识点名称：课程记忆重建后 K 编号会复用，靠它核对
    named: dict[int, str] = {}  # 老师点名的题型
    reasons: dict[int, str] = {}
    essays: list[StoredEssayTopic] = []
    recaps: dict[int, list[int]] = {}  # 复习汇总条 → 它复习到的知识点


# ---------- 事实与重要程度 ----------


def is_final_review(lecture: Lecture) -> bool:
    return lecture.kind == "review" or bool(_FINAL_REVIEW.search(lecture.title or ""))


class CourseFacts:
    """整门课算重要程度要用的事实：谁在总复习课又讲到、在几讲里出现、讲了多久。"""

    def __init__(self, material: CourseMaterial) -> None:
        library, course = material.library, material.course
        self.material = material
        self.points = [kp for kp in material.tree if not _plainly_excluded(material, kp)]
        self._final = {lecture.id for lecture in library.lectures(course) if is_final_review(lecture)}
        self._mentions: dict[int, set[int]] = {}  # K 编号 → 回头提到它的讲
        for ref in CourseMemory(library).course_references(course):
            self._mentions.setdefault(ref.key, set()).add(ref.lecture_id)
        self._with_slides = {a.lecture_id for kp in material.tree for a in kp.appearances
                             if (note := material.note_kp(a.lecture_id, a.note_index)) and note.slide_pages}
        self._marks = time_marks([self.of([kp]) for kp in self.points])

    def of(self, kps: Sequence[KnowledgePoint], recapped: Set[int] = frozenset()) -> TeachingFacts:
        """recapped 是复习汇总条讲到的知识点（由模型对应）：书库里的跨讲联系常常只连到其中一两条。

        几个知识点合成的大题：讲次按其中讲得最多的一条算（分在几讲里讲完不等于反复出现），时长相加。
        """
        material = self.material
        each = [{a.lecture_id for a in kp.appearances} | self._mentions.get(kp.key, set())
                | (self._final if kp.key in recapped else set()) for kp in kps]
        lectures = max(each, key=len, default=set())
        notes = [note for kp in kps for a in kp.appearances
                 if (note := material.note_kp(a.lecture_id, a.note_index)) is not None]
        return TeachingFacts(
            signals=tuple(s for kp in kps for s in material.signals.get(kp.key, ())),
            hits=tuple(h for kp in kps for h in material.hits.get(kp.key, ())),
            seqs=frozenset(material.lecture_seqs.get(lecture_id, 0) for lecture_id in lectures),
            in_final_review=any(item & self._final for item in each),
            minutes=sum(a.minutes for kp in kps for a in kp.appearances),
            pages=sum(len(note.slide_pages) for note in notes),
        )

    def _has_speech(self, kps: Sequence[KnowledgePoint]) -> bool:
        """笔记里标了对应的录音句子（讲得很短时分钟数会记成 0）。"""
        return any(note.segment_ids for kp in kps for a in kp.appearances
                   if (note := self.material.note_kp(a.lecture_id, a.note_index)) is not None)

    def importance(self, kps: Sequence[KnowledgePoint], recapped: Set[int] = frozenset()) -> Importance:
        material = self.material
        statement = shared_statement([
            (kp.name, sum(a.minutes for a in kp.appearances), material.signals.get(kp.key, ()),
             material.hits.get(kp.key, ())) for kp in kps]) if len(kps) > 1 else None
        return importance(self.of(kps, recapped), self._marks, statement)

    def only_in_final_review(self, kp: KnowledgePoint) -> bool:
        return bool(kp.appearances) and all(a.lecture_id in self._final for a in kp.appearances)

    def flags(self, kps: Sequence[KnowledgePoint]) -> tuple[str, ...]:
        """要提醒用户自己看一眼的情况：说法有冲突、没有录音、没有课件。"""
        facts = self.of(kps)
        lectures = {a.lecture_id for kp in kps for a in kp.appearances}
        found = ["说法有冲突"] if scope_conflict(facts.signals, facts.hits) else []
        if lectures and facts.minutes <= 0 and not self._has_speech(kps):
            found.append("没有录音")
        elif lectures and not facts.pages and lectures <= self._with_slides:
            found.append("没有课件")
        return tuple(found)


def course_facts(material: CourseMaterial) -> CourseFacts:
    """同一份材料只算一次。"""
    facts = getattr(material, "_course_facts", None)
    if facts is None:
        facts = material._course_facts = CourseFacts(material)
    return facts


def _plainly_excluded(material: CourseMaterial, kp: KnowledgePoint) -> bool:
    """老师明说不考的去掉；同一处又着重强调的不算（留下并标出冲突）。"""
    signals, hits = material.signals.get(kp.key, ()), material.hits.get(kp.key, ())
    return excluded(signals, hits) and not scope_conflict(signals, hits)


def shown_priority(material: CourseMaterial, kps: Sequence[KnowledgePoint]) -> int:
    """星级：几个知识点取最高；说法有冲突的按「要考」的那部分说法算，不显示成不考。"""
    def one(kp: KnowledgePoint) -> int:
        signals, hits = material.signals.get(kp.key, []), material.hits.get(kp.key, [])
        if scope_conflict(signals, hits):
            return kp_priority([s for s in signals if s.type != "scope_exclude"],
                               len({a.seq for a in kp.appearances}),
                               [h for h in hits if h.item.item_type != "scope_exclude"])
        return kp_priority_of(material, kp)

    return max(one(kp) for kp in kps)


# ---------- 模型判断：输入、提示词、解析 ----------


def match_target(text: str, targets: Sequence[TargetLike]) -> TargetLike | None:
    """题型写法 → 目标题型：先按名称精确匹配，再按归一化题型代码匹配；「其他」认不出。"""
    text = text.strip()
    if not text or text == "其他":
        return None
    exact = next((t for t in targets if t.name == text), None)
    return exact or next((t for t in targets if t.key != "other" and normalize_type(text) == t.key), None)


def _quotes_for_model(signals: Sequence[HistorySignal]) -> list[HistorySignal]:
    """给模型看的老师原话：提到题型的，加上最强的一句「要考」；一般的强调不给，免得把强调当成大题。"""
    exam = [s for s in signals if s.type in {"exam_hint", "scope_include", "homework"}]
    strongest = max(exam, key=lambda s: s.strength, default=None)
    typed = [s for s in signals if s is not strongest and _TYPE_WORDS.search(s.quote + s.meaning)]
    return ([strongest] if strongest else []) + typed[:2]


def _judgement_item(facts: CourseFacts, kp: KnowledgePoint) -> Item:
    material = facts.material
    minutes = sum(a.minutes for a in kp.appearances)
    about = [f"讲了约 {minutes:.0f} 分钟" if minutes > 0 else "没有录音"]
    recap = facts.only_in_final_review(kp)
    if recap:
        about.append("只在复习课出现")
    if material.examples.get(kp.key):
        about.append("含例题")
    head = f"[K{kp.key}] {kp.name}｜{'、'.join(about)}"
    quotes = "".join(f"｜老师原话：「{snippet(s.meaning or s.quote, 90)}」"
                     for s in _quotes_for_model(material.signals.get(kp.key, ())))
    summary = material.fallback_summary(kp)
    # 复习汇总条要给够篇幅，模型才看得出它复习到了哪些知识点
    return Item(f"{head}｜{snippet(summary, 800 if recap else 160)}{quotes}", f"{head}｜{snippet(summary, 40)}{quotes}")


def judgement_sections(material: CourseMaterial) -> list[Section]:
    """全课知识点按章列给模型；超出预算时先缩短摘要，不丢知识点。"""
    facts = course_facts(material)
    wanted = {kp.key for kp in facts.points}
    return [
        Section(chapter or "未分章节", items, trim_rank=1, trim_note="（有 {count} 个知识点的摘要已缩短）")
        for chapter, points in group_by_chapter(material.tree)
        if (items := [_judgement_item(facts, kp) for kp in points if kp.key in wanted])
    ]


def judgement_fingerprint(course: Course, targets: Sequence[TargetLike], sections: Sequence[Section]) -> str:
    """材料或考试题型变了就要重新判断；提示词措辞调整不算。"""
    text = "\n".join([f"v{JUDGEMENT_VERSION}", course_material_text(course), "、".join(t.name for t in targets),
                      *(item.full for section in sections for item in section.items)])
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _split_targets(targets: Sequence[TargetLike]) -> tuple[list[str], list[str]]:
    """(论述题型名, 其他题型名)。"""
    return [t.name for t in targets if t.key == "essay"], [t.name for t in targets if t.key != "essay"]


def judgement_system_prompt(course: Course, targets: Sequence[TargetLike]) -> str:
    essay, small = _split_targets(targets)
    return load_prompt(
        "review_classify",
        subject=course.settings.subject,
        teaching=course.settings.teaching_description,
        instructions=instructions_block(course.instructions),
        small_types="、".join(small) or "（没有其他题型，写空列表）",
        target_types="、".join(t.name for t in targets),
        essay_rules=_ESSAY_RULES if essay else _NO_ESSAY_RULES,
    )


def _small_types(item: KPTypeAssign | None, note_types: Sequence[str], targets: Sequence[TargetLike]) -> list[str]:
    """一个知识点的首选和备选（不含论述题）。模型漏写的沿用笔记标注；只写了论述题的给第一种能写要点的题型。"""
    _, small = _split_targets(targets)
    raw = note_types if item is None else item.question_types
    matched = [target.name for name in raw if (target := match_target(name, targets)) is not None]
    kept = list(dict.fromkeys(name for name in matched if name in small))[:MAX_TYPE_ASSIGNMENTS]
    if kept or not matched or not small:
        return kept
    return [next((t.name for t in targets if t.key == "short"), small[0])]


def resolve_judgement(
    output: KPTypeClassification, material: CourseMaterial, targets: Sequence[TargetLike],
    note_types: dict[int, list[str]],
) -> StoredTypeAssignments:
    """核对模型的判断：去掉不存在的编号和题型，一个知识点只进一道大题，点名的说法要有原话。"""
    points = {kp.key: kp for kp in course_facts(material).points}
    quoted = {key for key in points if _quotes_for_model(material.signals.get(key, ()))}
    essay, _ = _split_targets(targets)
    items: dict[int, KPTypeAssign] = {}
    for item in output.assignments:
        key = parse_key(item.kp)
        if key in points:
            items.setdefault(key, item)
    skipped = {key for key, item in items.items() if item.not_point}
    assignments = {key: [] if key in skipped else _small_types(items.get(key), note_types.get(key, []), targets)
                   for key in points}
    named = {key: target.name for key, item in items.items() if key in quoted and key not in skipped
             and (target := match_target(item.named_type, targets)) is not None}
    essays: list[StoredEssayTopic] = []
    used: set[int] = set()
    for topic in output.essays if essay else ():
        keys = [key for key in dict.fromkeys(parse_key(label) for label in topic.kps)
                if key in points and key not in used and key not in skipped]
        if not keys or topic.fit < 2:
            continue
        used.update(keys)
        aspects = {text.strip() for text in topic.aspects if text.strip()}
        full = topic.fit >= 3 and topic.kind.strip() in ESSAY_KINDS and len(aspects) >= FULL_ESSAY_ASPECTS
        essays.append(StoredEssayTopic(
            title=topic.title.strip() or points[keys[0]].name, keys=keys, fit=3 if full else 2,
            named=(topic.named and bool(quoted & set(keys))) or any(named.get(key) in essay for key in keys),
            reason=topic.reason.strip()))
    # 老师点名出论述、模型却没列进大题清单的，照老师说的单独成题
    essays += [StoredEssayTopic(title=points[key].name, keys=[key], fit=2, named=True, reason=items[key].reason.strip())
               for key, name in named.items() if name in essay and key not in used]
    recaps = {key: covers for item in output.recaps
              if (key := parse_key(item.kp)) in points and course_facts(material).only_in_final_review(points[key])
              and (covers := sorted({k for k in map(parse_key, item.covers) if k in points and k != key}))}
    return StoredTypeAssignments(
        recaps=recaps, version=JUDGEMENT_VERSION, assignments=assignments, names={key: kp.name for key, kp in points.items()},
        named=named, reasons={key: item.reason.strip() for key, item in items.items() if item.reason.strip()},
        essays=essays)


def load_judgement(stored: StoredTypeMap | None) -> StoredTypeAssignments | None:
    """读出综合判断的结果；没有判断过、或只有旧版归类时为 None。"""
    if stored is None:
        return None
    try:
        data = StoredTypeAssignments.model_validate_json(stored.result_json)
    except ValueError:
        return None
    return data if data.version >= JUDGEMENT_VERSION else None


def judged_keys(judgement: StoredTypeAssignments, points: Sequence[KnowledgePoint]) -> set[int]:
    """判断结果还对得上的知识点：编号和名称都一致。"""
    return {kp.key for kp in points
            if kp.key in judgement.assignments and normalize_zh(judgement.names.get(kp.key, "")) in kp.norm_names}


# ---------- 取舍 ----------


@dataclass
class TypeSelection:
    """综合判断后的全课分配，以及页面要用的说明。"""

    allocation: Allocation
    points: dict[int, KnowledgePoint]  # 编号 → 条目；合成的大题用代表编号，名称是大题题目
    members: dict[int, tuple[KnowledgePoint, ...]]  # 合成的大题由哪几个知识点组成（只列两个以上的）
    reasons: dict[int, str]
    importance: dict[int, Importance]
    flags: dict[int, tuple[str, ...]]
    moved: set[int]  # 用户改放过的
    essay_names: tuple[str, ...]
    hints: tuple[str, ...] = ()


@dataclass
class _Topic:
    title: str
    kps: list[KnowledgePoint]
    fit: int
    lock: int
    named: bool = False
    reason: str = ""
    type_name: str = ""  # 用户指定的论述题型
    importance: Importance = field(default_factory=Importance)
    source: int = -1  # 判断结果里的第几道大题；用户单独改放进来的为 -1

    @property
    def key(self) -> int:
        return self.kps[0].key

    def point(self) -> KnowledgePoint:
        if len(self.kps) == 1:
            return self.kps[0]
        appearances = sorted(dict.fromkeys(a for kp in self.kps for a in kp.appearances),
                             key=lambda a: (a.seq, a.note_index))
        return KnowledgePoint(self.key, self.title, self.kps[0].chapter, (), tuple(appearances))

    def explain(self) -> str:
        """「老师点名出过主观题，总复习又讲了一遍；完整的实验推理」。"""
        if self.lock == 2:
            return "你改放到这里的"
        brief = self.importance.brief
        if self.named:
            brief = "，".join(filter(None, ["老师点名出过大题", brief]))
        return "；".join(filter(None, [brief, self.reason]))


def override_names(kp: KnowledgePoint, taken: Set[str]) -> list[str]:
    """改放记录按哪些名称认：自己的名称在前，再是别名；别名正好是另一个知识点的名称（taken）时不算。"""
    aliases = [name for name in map(normalize_zh, kp.aliases) if name not in taken]
    return list(dict.fromkeys([normalize_zh(kp.name), *aliases]))


def user_types(library: Library, course: Course, points: Sequence[KnowledgePoint],
               valid: set[str]) -> dict[int, str]:
    """用户改放的题型，按知识点名称（含别名）对上现在的编号；方案里已经没有的题型不算。"""
    stored = CourseMemory(library).type_overrides(course.id)
    taken = {normalize_zh(kp.name) for kp in points}
    result: dict[int, str] = {}
    for kp in points if stored else ():
        for name in override_names(kp, taken):
            if stored.get(name) in valid:
                result[kp.key] = stored[name]
                break
    return result


def _essay_topics(judgement: StoredTypeAssignments, usable: dict[int, KnowledgePoint], moved: dict[int, str],
                  essay_names: Sequence[str]) -> list[_Topic]:
    """可能的论述题：用户改放进来的 + 模型列出的大题（去掉用户改放到别处、老师点名出别的题型的知识点）。"""
    elsewhere = {key for key, name in judgement.named.items() if name not in essay_names}
    wanted = {key: name for key, name in moved.items() if name in essay_names}
    topics: list[_Topic] = []
    for index, item in enumerate(judgement.essays):
        keys = [key for key in item.keys if key in usable]
        if keys and all(key in wanted for key in keys):
            topics.append(_Topic(item.title, [usable[k] for k in keys], item.fit, 2, item.named, item.reason,
                                 wanted[keys[0]], source=index))
            for key in keys:
                del wanted[key]
        elif rest := [usable[key] for key in keys if key not in moved and key not in elsewhere]:
            topics.append(_Topic(item.title, rest, item.fit, int(item.named), item.named, item.reason, source=index))
    return topics + [_Topic(usable[key].name, [usable[key]], 3, 2, type_name=name) for key, name in wanted.items()]


def _pick_topics(topics: Sequence[_Topic], facts: CourseFacts, recapped: Set[int], slots: int,
                 chapters: int) -> list[_Topic]:
    by_key = {topic.key: topic for topic in topics}
    for topic in topics:
        topic.importance = facts.importance(topic.kps, recapped)
    picked = pick_essays([
        EssayCandidate(tuple(kp.key for kp in topic.kps), topic.kps[0].chapter, topic.importance.total, topic.fit,
                       topic.lock) for topic in topics], slots, chapters=chapters)
    return [by_key[item.keys[0]] for item in picked]


def _place_topics(picked: Sequence[_Topic], essay_names: Sequence[str], slots: dict[str, TypeSlots]) -> dict[int, str]:
    """每道论述放进哪个论述题型（方案里一般只有一种）：先放满前一种。"""
    room = {name: slots[name].slots for name in essay_names}
    placed: dict[int, str] = {}
    for topic in picked:
        name = topic.type_name or next((n for n in essay_names if room[n] > 0), essay_names[0])
        room[name] -= 1
        placed[topic.key] = name
    return placed


def _first_seq(kp: KnowledgePoint) -> int:
    return min((a.seq for a in kp.appearances), default=10**6)


def _move_topics(picked: Sequence[_Topic], placed: dict[int, str], topics: Sequence[_Topic], facts: CourseFacts,
                 recapped: Set[int]) -> tuple[list[_Topic], dict[int, str]]:
    """在选好的大题上套用用户的改放：改放进来的加在最前，改放走的拿掉，剩下的还在原来的题型。"""
    was = {topic.source: (index, placed[topic.key]) for index, topic in enumerate(picked)}
    added = [topic for topic in topics if topic.lock == 2]
    kept = sorted((topic for topic in topics if topic.lock < 2 and topic.source in was), key=lambda t: was[t.source][0])
    for topic in (*added, *kept):
        topic.importance = facts.importance(topic.kps, recapped)
    return [*added, *kept], ({topic.key: topic.type_name for topic in added}
                             | {topic.key: was[topic.source][1] for topic in kept})


def _alloc_points(material: CourseMaterial, facts: CourseFacts, judgement: StoredTypeAssignments,
                  usable: dict[int, KnowledgePoint], moved: dict[int, str], picked: Sequence[_Topic],
                  placed: dict[int, str], recapped: Set[int], essay_names: Sequence[str],
                  small: Sequence[str]) -> tuple[list[AllocPoint], dict[int, Importance]]:
    """选中的大题和其余知识点，整理成分配器的输入；第二项是每一条的重要程度。"""
    in_essay = {kp.key for topic in picked for kp in topic.kps}

    levels = {topic.key: topic.importance for topic in picked}
    alloc: list[AllocPoint] = [
        AllocPoint(topic.key, topic.kps[0].chapter or "未分章节", 1, float(len(picked) - index),
                   _first_seq(topic.kps[0]), (placed[topic.key],), lock=3, pinned=topic.lock == 2)
        for index, topic in enumerate(picked)]
    considered = {kp.key for kp in facts.points}
    for kp in material.tree:
        if kp.key in in_essay:
            continue
        levels[kp.key] = facts.importance([kp], recapped)
        choice = moved.get(kp.key) or judgement.named.get(kp.key, "")
        cands = [name for name in judgement.assignments.get(kp.key, []) if name in small]
        if choice in small:
            cands = [choice]
        elif not small:
            cands = list(essay_names)  # 方案只有论述题：没选上的列在「其余候选」里
        alloc.append(AllocPoint(
            kp.key, kp.chapter or "未分章节", int(kp.key in considered), levels[kp.key].total, _first_seq(kp),
            tuple(cands) if kp.key in usable else (), pending=kp.key not in usable,
            lock=(2 if kp.key in moved else 1) if choice in small else 0, pinned=kp.key in moved))
    return alloc, levels


def select_types(material: CourseMaterial, targets: Sequence[TargetLike], judgement: StoredTypeAssignments,
                 rules: AllocRules, chapters: Sequence[str]) -> TypeSelection:
    """按判断结果、名额和用户改放，给全课分配题型（不调模型）。

    先按没有改放过的样子选好，再只动用户改放的那几条：它们不占名额，也不会带得别的题跟着换。"""
    facts = course_facts(material)
    valid = {t.name for t in targets}
    essay_names, small = _split_targets(targets)
    slots = type_slots([(t.name, t.key, t.plan_row) for t in targets])
    known = judged_keys(judgement, facts.points)
    moved = user_types(material.library, material.course, facts.points, valid)
    usable = {kp.key: kp for kp in facts.points if kp.key in known or kp.key in moved}

    recapped = {key for summary, covers in judgement.recaps.items() if summary in known for key in covers}
    picked = _pick_topics(_essay_topics(judgement, usable, {}, essay_names) if essay_names else [], facts, recapped,
                          sum(slots[n].slots for n in essay_names), len(set(chapters)))
    placed = _place_topics(picked, essay_names, slots)
    # 论述题只放选中的大题，不够格就少备
    capacity = {name: sum(1 for t in placed.values() if t == name) if name in essay_names else item.slots
                for name, item in slots.items()}
    names = [t.name for t in targets]
    alloc, levels = _alloc_points(material, facts, judgement, usable, {}, picked, placed, recapped, essay_names, small)
    allocation = allocate(alloc, chapters, names, rules, type_limits=capacity)
    if moved:
        chosen = [(key, name) for name in small for key in allocation.primary[name] if key not in moved]
        spare = {topic.source for topic in picked if topic.key not in allocation.primary[placed[topic.key]]}
        picked, placed = _move_topics(picked, placed, _essay_topics(judgement, usable, moved, essay_names)
                                      if essay_names else [], facts, recapped)
        chosen += [(topic.key, placed[topic.key]) for topic in picked if topic.lock < 2 and topic.source not in spare]
        alloc, levels = _alloc_points(material, facts, judgement, usable, moved, picked, placed, recapped,
                                      essay_names, small)
        allocation = allocate(alloc, chapters, names, rules, type_limits=capacity, chosen=chosen)
    for topic in picked:
        for kp in topic.kps:  # 合成的大题：每个组成知识点都归论述题
            if topic.key in allocation.owner:
                allocation.owner[kp.key] = allocation.owner[topic.key]

    reasons = {key: text for key, text in judgement.reasons.items() if key in usable}
    reasons |= {key: "你改放到这里的" for key in moved}
    reasons |= {key: f"老师点名出{name}" for key, name in judgement.named.items() if name in small and key not in moved}
    reasons |= {topic.key: topic.explain() for topic in picked}
    entries = {**{kp.key: kp for kp in material.tree}, **{topic.key: topic.point() for topic in picked}}
    groups = {topic.key: topic.kps for topic in picked}
    selection = TypeSelection(
        allocation=allocation, points=entries,
        members={key: tuple(kps) for key, kps in groups.items() if len(kps) > 1},
        reasons=reasons, importance=levels,
        flags={key: facts.flags(groups.get(key, [kp])) for key, kp in entries.items() if key in usable},
        moved=set(moved), essay_names=tuple(essay_names))
    selection.hints = _merge_hints(selection, targets) if essay_names else ()
    return selection


def _merge_hints(selection: TypeSelection, targets: Sequence[TargetLike]) -> tuple[str, ...]:
    """同一章有三条以上重要的简答题：可能是一道大题被拆碎了，提醒用户看一眼。"""
    by_chapter: dict[str, list[str]] = {}
    for target in targets:
        if target.key != "short":
            continue
        for key in selection.allocation.primary.get(target.name, []):
            if selection.importance[key].total >= HINT_IMPORTANCE:
                kp = selection.points[key]
                by_chapter.setdefault(kp.chapter or "未分章节", []).append(kp.name)
    return tuple(f"「{chapter}」有 {len(names)} 条重要的简答题，可能能合成一道论述：{'、'.join(names)}"
                 for chapter, names in by_chapter.items() if len(names) >= HINT_SHORT_COUNT)
