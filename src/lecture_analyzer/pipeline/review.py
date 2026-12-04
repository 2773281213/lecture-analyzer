"""总复习：按章节调用模型，把各讲对同一组知识点的讲解合并成复习讲义。

- 模型只写复习要点，用编号引用依据（讲解 L讲次N序号、原话 Q、例题 E）；原话和出处由代码按编号从书库填入，
  只来自通过校验的考点信号；正文里的编号旁注和开头重复知识点名称的标题保存前去掉（页面不显示编号）；
- 重要程度由代码按考点信号和课程资料（往年真题、模拟题、复习提纲、考试通知）计算（"模型抽信号、代码打分"），
  不让模型打分；
- 每章按未裁剪的材料算一个指纹，材料没变的章节不重新生成，变了的标为待更新。
- 考前报告的知识点要点也取自这里（update_review_for：只更新排进报告的知识点所在的章节）。
"""

from __future__ import annotations

import hashlib
import math
import re
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Callable, Protocol, Sequence, TypeVar

from pydantic import BaseModel

from ..config import AppConfig
from ..exam_plans import ExamPlan, ExamPlanStore, normalize_type, plan_block
from ..knowledge import CourseMemory, HistorySignal, KnowledgePoint, LectureCache
from ..library import Course, Library
from ..llm import LLMError, LLMProvider, LLMResult, ModelProfile, TextPart, Usage, billed_profile, create_provider
from ..llm.base import Effort
from ..parallel import ParallelStopped, STOP_MESSAGE, run_ordered
from ..prompts import load_prompt
from ..render import ROLE_LABELS, SIGNAL_LABELS, group_by_chapter, quote_html, zh_aliases
from ..schemas import LectureNotes, ReviewChapter, WorkedExample
from ..textnorm import normalize_zh, strip_citations, strip_foreign_asides
from ..timecode import format_ms
from .extract import instructions_block
from .integrate import parse_key
from .materials import ITEM_TYPES, MaterialHit, material_hits
from .memory import Assembled, Item, Section, assemble, input_budget, snippet, trimmed_note
from .scoring import excluded, plan_types

STAR_TYPES = {"exam_hint", "scope_include"}
MATERIAL_STAR_KINDS = {"past_exam", "mock_exam", "review_outline"}  # 出现在这些资料里的知识点至少 3 星
_SOURCE = re.compile(r"^\s*L\s*(\d+)\s*N\s*(\d+)\s*$", re.I)
_NUMBER = re.compile(r"^\s*[A-Za-z]\s*(\d+)\s*$")
_TITLE_LINE = re.compile(r"\s*(?:#{1,6}[ \t]+(.+?)|\*\*([^*\n]+)\*\*)[ \t]*(?:\n|$)")  # 开头单独一行的标题或粗体
_PAREN = re.compile(r"[（(][^（）()]*[）)]")

REVIEW_STALE_DAYS = 7  # 超过这么多天没复习就温和提醒「该回顾了」；不开放配置

MAX_CHAPTER_KPS = 15  # 一章一次最多发给模型的知识点数；超过就按批次均分拆分
REVIEW_OUTPUT_RATIO = 0.45  # 结合 Claude Opus 真实样本校准（模式一 4 次加权 0.460、模式二 0.438，合并 0.448）
CLASSIFY_OUTPUT_RATIO = 0.18  # 归类只输出 1–3 个题型名短 JSON（实测 0.157，理论 0.14–0.20，留余量）

_T = TypeVar("_T")


def balanced_chunks(values: Sequence[_T], max_size: int) -> list[list[_T]]:
    """把超过单批上限的序列按最少批数尽量均分，避免出现极小尾批导致跨批风格与详略漂移。"""
    if not values:
        return []
    batches = math.ceil(len(values) / max_size)
    base, extra = divmod(len(values), batches)
    chunks: list[list[_T]] = []
    start = 0
    for index in range(batches):
        step = base + (1 if index < extra else 0)
        chunks.append(list(values[start:start + step]))
        start += step
    return chunks


def _format_chars(chars: int) -> str:
    """面向学生的字数展示：满万用「X.X 万字」，满千用「X.X 千字」，其余用「N 字」。"""
    if chars >= 10_000:
        return f"{chars / 10_000:.1f} 万字"
    if chars >= 1_000:
        return f"{chars / 1_000:.1f}".removesuffix(".0") + " 千字"
    return f"{chars} 字"


def round_estimate_cost(cost: float | None, calls: int) -> float | None:
    """与 renotes.py 一致保留两位小数；没填单价时为 None，有调用且大于 0 时至少显示 $0.01。"""
    if cost is None:
        return None
    if calls <= 0 or cost <= 0:
        return 0.0
    return max(round(cost, 2), 0.01)


def sections_char_count(sections: Sequence[Section]) -> int:
    """按未拼装的 sections 估算输入字符数（与 memory.assemble 的段头/正文长度一致），不触发裁剪也不读库。"""
    total = 0
    for section in sections:
        header = len(section.heading) + 4  # "## " + heading + "\n"
        texts = [item.full for item in section.items if item.full]
        body = sum(len(text) for text in texts) + len(texts) - 1 if texts else len(section.empty_text)
        total += header + body
    return total + max(len(sections) - 1, 0) * 2


@dataclass(frozen=True)
class ReviewEstimate:
    calls: int
    input_chars: int
    cost_usd: float | None
    classify_calls: int = 0
    uncertain_after_classify: bool = False  # 尚无归类结果时，归类后批次数未知

    def describe(self) -> str:
        """顶部全量生成横幅的一句话预估说明；没填单价时只显示调用次数和字数。"""
        size = f"输入约 {_format_chars(self.input_chars)}"
        if self.uncertain_after_classify:
            calls = self.classify_calls or max(self.calls, 1)
            detail = f"{size}，约 ${self.cost_usd:.2f}" if self.cost_usd is not None else size
            return f"预计先调用 {calls} 次自动归类（{detail}），归类后再按题型分批生成（仅供参考）"
        head = f"预计调用 {self.calls} 次"
        if self.classify_calls:
            head += f"（含 {self.classify_calls} 次自动归类）"
        if self.cost_usd is not None:
            return f"{head}、{size}（约 ${self.cost_usd:.2f}，仅供参考）"
        return f"{head}、{size}（仅供参考）"

    def brief(self) -> str:
        """单章 / 单题型按钮旁的简短预估文字。"""
        if self.calls <= 0:
            return ""
        text = f"约 {self.calls} 次调用"
        if self.cost_usd is not None:
            text += f" · 约 ${self.cost_usd:.2f}"
        return text

    def classify_brief(self) -> str:
        """「仅自动归类」次按钮括号里的简短文字。"""
        calls = self.classify_calls or max(self.calls, 1)
        if self.cost_usd is not None:
            return f"{calls} 次调用，约 ${self.cost_usd:.2f}"
        return f"{calls} 次调用"


class RefContainer(Protocol):
    """给模型输入记录编号引用的容器；ChapterInput 与模式二的 TypeGroupInput 都满足这三个字段。"""

    sources: dict[str, tuple[int, int]]
    quotes: dict[int, int]
    examples: dict[int, tuple[int, int]]


def review_age_days(reviewed_at: str, now: datetime | None = None) -> int | None:
    """距上次复习过了几天（按本地时区）。reviewed_at 是 library._now 写入的不带时区的本地时间；
    格式无法解析时返回 None（仍算已复习，只是不显示天数）。"""
    try:
        moment = datetime.fromisoformat(reviewed_at)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone().replace(tzinfo=None)
    return max(((now or datetime.now()) - moment).days, 0)


def review_state(
    kp: KnowledgePoint, reviewed: set[str], reviewed_times: dict[str, str] | None = None
) -> tuple[bool, int | None, bool]:
    """知识点的复习状态：是否已复习、距上次几天、是否超过 REVIEW_STALE_DAYS。

    课程页、总复习页和考前报告页共用这一处判断，避免同一知识点在不同页面得出不同结论。
    """
    stamps = [reviewed_times[name] for name in kp.norm_names if reviewed_times and name in reviewed_times]
    days = review_age_days(max(stamps)) if stamps else None
    return bool(kp.norm_names & reviewed), days, days is not None and days > REVIEW_STALE_DAYS


class StoredEntry(BaseModel):
    key: int
    summary_md: str
    sources: list[list[int]]  # [讲的编号, 笔记中第几个知识点]
    signals: list[int]  # 模型引用的原话（信号编号），按引用顺序
    examples: list[list[int]]  # [讲的编号, 第几道例题]
    generated: bool  # False 表示模型漏写、由代码补的


class StoredChapter(BaseModel):
    overview_md: str
    entries: list[StoredEntry]


def signal_priority(signal_type: str, strength: int) -> int:
    """单条考点信号的重要程度，和 kp_priority 的星级用同一套标准：
    3（★★★ 绝对重点）提示考试、考试范围，或强度 3 的强调；2（★★ 次重点）强调、易错；
    1 其他（推导、回顾、作业、课件外补充等）；0 老师明确说不考。"""
    if signal_type in STAR_TYPES or (signal_type == "emphasis" and strength >= 3):
        return 3
    if signal_type in {"emphasis", "common_mistake"}:
        return 2
    if signal_type == "scope_exclude":
        return 0
    return 1


def kp_priority(signals: Sequence[HistorySignal], lecture_count: int, hits: Sequence[MaterialHit] = ()) -> int:
    """重要程度：3 提示考试/考试范围、强度 3 的强调，或出现在往年真题、模拟题、复习提纲里；
    2 强调、易错或在 2 讲以上出现；1 其他；0 老师明确说不考或考试通知说不考（且没有说要考）。"""
    if excluded(signals, hits):
        return 0
    notice_types = {h.item.item_type for h in hits if h.material.kind == "notice"}
    in_materials = any(h.material.kind in MATERIAL_STAR_KINDS for h in hits)
    if (notice_types & STAR_TYPES or in_materials
            or any(signal_priority(s.type, s.strength) == 3 for s in signals)):
        return 3
    if (notice_types & {"emphasis", "common_mistake"} or lecture_count >= 2
            or any(signal_priority(s.type, s.strength) == 2 for s in signals)):
        return 2
    return 1


def kp_priority_of(material: CourseMaterial, kp: KnowledgePoint) -> int:
    """知识点在总复习输入里标注的重要程度：信号、出现讲次和资料命中一起由代码打分。"""
    return kp_priority(material.signals.get(kp.key, []), len({a.seq for a in kp.appearances}),
                       material.hits.get(kp.key, []))


def usable_question_types(types: Sequence[str], plan: ExamPlan | None = None) -> list[str]:
    """适合题型：去掉空白与「其他」；有已确认方案且方案里有有效题型时，归到方案里的题型名（认不出的去掉，按方案顺序）。"""
    filtered = [text for t in types if (text := t.strip()) and not (normalize_type(text) == "other" and text == "其他")]
    if plan is not None and any(not (item.key == "other" and item.name.strip() == "其他") for item in plan.question_types):
        return plan_types(plan, filtered)
    return list(dict.fromkeys(filtered))


def kp_line(material: CourseMaterial, kp: KnowledgePoint, priority: int) -> str:
    """知识点行：名称、别名、出现讲次、星级和资料命中；总复习按章节与按题型的输入共用。"""
    star = {3: "★★★", 2: "★★", 1: "★", 0: "不考"}[priority]
    line = f"- [K{kp.key}] {kp.name}" + (f"（又称：{'、'.join(kp.aliases)}）" if kp.aliases else "") + "｜" + \
        "、".join(f"第{a.seq}讲{ROLE_LABELS.get(a.role, a.role)}" for a in kp.appearances) + f"｜{star}"
    hits = material.hits.get(kp.key, [])
    if hits:
        line += f"｜资料命中 {len(hits)} 题"
    return line


# ---------- 材料 ----------


class CourseMaterial(LectureCache):
    """一门课写复习讲义所需的材料：在各讲笔记与转写的缓存之上，加课程知识点、已校验的信号和例题归属。"""

    def __init__(self, library: Library, course: Course) -> None:
        super().__init__(library)
        memory = CourseMemory(library)
        self.course = course
        self.tree = memory.tree(course)
        self.lecture_seqs = {lec.id: lec.seq for lec in library.lectures(course)}
        self.signals: dict[int, list[HistorySignal]] = {}
        for signal in memory.history_signals(course):
            self.signals.setdefault(signal.key, []).append(signal)
        self.examples = self._assign_examples(memory)
        self.hits = material_hits(library, course)

    def example(self, lecture_id: int, index: int) -> WorkedExample | None:
        notes = self.notes(lecture_id)
        return notes.examples[index - 1] if notes and 1 <= index <= len(notes.examples) else None

    def _assign_examples(self, memory: CourseMemory) -> dict[int, list[tuple[int, int]]]:
        """例题按句子编号归到离得最近的知识点：{K 编号: [(讲的编号, 第几道例题)]}。"""
        result: dict[int, list[tuple[int, int]]] = {}
        for lecture_id in sorted({a.lecture_id for kp in self.tree for a in kp.appearances}):
            notes = self.notes(lecture_id)
            if notes is None:
                continue
            keys = memory.kp_keys(lecture_id)
            for index, example in enumerate(notes.examples, start=1):
                note_index = nearest_kp(example.segment_ids, notes)
                if note_index in keys:
                    result.setdefault(keys[note_index], []).append((lecture_id, index))
        return result

    def fallback_summary(self, kp: KnowledgePoint) -> str:
        """模型没写时的要点：单讲直接用笔记原文，不加讲次前缀；多讲按讲次列出。"""
        parts = [(a.seq, note.summary_md.strip()) for a in kp.appearances
                 if (note := self.note_kp(a.lecture_id, a.note_index)) is not None and note.summary_md.strip()]
        if len(parts) == 1:
            return parts[0][1]
        return "\n\n".join(f"**第{seq}讲**\n\n{text}" for seq, text in parts)


def nearest_kp(segment_ids: Sequence[int], notes: LectureNotes) -> int | None:
    best, best_distance = None, None
    for index, kp in enumerate(notes.knowledge_points, start=1):
        distance = _distance(segment_ids, kp.segment_ids)
        if distance is not None and (best_distance is None or distance < best_distance):
            best, best_distance = index, distance
    return best


def _distance(a: Sequence[int], b: Sequence[int]) -> int | None:
    """两段句子编号区间的距离；重叠为 0，任一为空时无法比较。"""
    if not a or not b:
        return None
    if min(a) <= max(b) and min(b) <= max(a):
        return 0
    return min(abs(min(a) - max(b)), abs(min(b) - max(a)))


# ---------- 每章的输入 ----------


@dataclass
class ChapterInput:
    chapter: str
    points: list[KnowledgePoint]
    sections: list[Section]
    sources: dict[str, tuple[int, int]] = field(default_factory=dict)  # "L2N3" → (讲的编号, 第几个知识点)
    quotes: dict[int, int] = field(default_factory=dict)  # Q 编号 → 信号编号
    examples: dict[int, tuple[int, int]] = field(default_factory=dict)  # E 编号 → (讲的编号, 第几道例题)
    batches: list[ChapterInput] = field(default_factory=list)  # 知识点超过 MAX_CHAPTER_KPS 时预切好的子输入

    def fingerprint(self, system: str) -> str:
        """按未裁剪的材料计算，材料或提示词变了指纹就变。"""
        text = system + "\n".join(item.full for section in self.sections for item in section.items)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]

    def labels(self) -> set[str]:
        """给模型的编号（K、L、Q、E）。"""
        return ({f"K{kp.key}" for kp in self.points} | set(self.sources) | {f"Q{n}" for n in self.quotes}
                | {f"E{n}" for n in self.examples})


def chapter_inputs(material: CourseMaterial, plan: ExamPlan | None = None, *,
                   include_batches: bool = True) -> list[ChapterInput]:
    """每章组装一次模型输入；plan 由调用方读一次方案传入（未传时在这里读一次，不要每章读库）。

    include_batches=False 用于只读展示与费用预估：跳过超过 MAX_CHAPTER_KPS 时的子批预切，指纹不变。
    """
    if plan is None:
        plan = ExamPlanStore(material.library).active(material.course)
    return [_chapter_input(material, chapter, points, plan, include_batches=include_batches)
            for chapter, points in group_by_chapter(material.tree)]


def _chapter_input(material: CourseMaterial, chapter: str, points: Sequence[KnowledgePoint],
                   plan: ExamPlan | None = None, *, include_batches: bool = True) -> ChapterInput:
    """组装一章的输入；plan 由 chapter_inputs 或调用方解析后传入（None 表示没有方案）。

    知识点超过 MAX_CHAPTER_KPS 时按顺序预切成子输入放进 data.batches（子输入自己不再切），
    整章的 sections 和指纹仍按全部知识点计算。
    """
    data = ChapterInput(chapter, list(points), [])
    kp_items: list[Item] = []
    lecture_entries: list[Item] = []
    quote_entries: list[Item] = []
    example_entries: list[Item] = []
    for kp in points:
        priority = kp_priority_of(material, kp)
        line = kp_line(material, kp, priority)
        types = usable_question_types(material.kp_question_types(kp), plan)
        if types:  # 适合题型来自各讲笔记（按方案整理过的笔记才有）；没有时不附加
            line += "｜适合题型：" + "、".join(types)
        kp_items.append(Item(line, line))
        lecture_entries += lecture_items(material, kp, data, keep=priority)
        quote_entries += quote_items(material, kp, data)
        example_entries += example_items(material, kp, data)
    data.sections = [
        Section("本章知识点", kp_items),
        Section("各讲讲解", lecture_entries, trim_rank=3),
        Section("老师原话（已与录音转写核对）", quote_entries, trim_rank=2),
        Section("例题", example_entries, trim_rank=1),
    ]
    if include_batches and len(data.points) > MAX_CHAPTER_KPS:
        data.batches = [_chapter_input(material, chapter, chunk, plan)
                        for chunk in balanced_chunks(data.points, MAX_CHAPTER_KPS)]
    return data


def lecture_items(material: CourseMaterial, kp: KnowledgePoint, refs: RefContainer, *, keep: float = 0) -> list[Item]:
    """各讲对这个知识点的讲解，编号 L讲次N序号；keep 越大越晚裁剪，用来保护高星级知识点。"""
    items = []
    for a in kp.appearances:
        note = material.note_kp(a.lecture_id, a.note_index)
        if note is None:
            continue
        label = f"L{a.seq}N{a.note_index}"
        refs.sources[label] = (a.lecture_id, a.note_index)
        start = material.time(a.lecture_id, note.segment_ids)
        when = f" {format_ms(start)}" if start is not None else ""
        head = f"### [{label}] K{kp.key} {kp.name} · 第{a.seq}讲{when} · {ROLE_LABELS.get(a.role, a.role)}"
        items.append(Item(f"{head}\n{note.summary_md}", f"{head}\n{snippet(note.summary_md, 200)}", keep=keep))
    return items


def quote_items(material: CourseMaterial, kp: KnowledgePoint, refs: RefContainer) -> list[Item]:
    items = []
    for signal in material.signals.get(kp.key, []):
        number = len(refs.quotes) + 1
        refs.quotes[number] = signal.signal_id
        start = material.time(signal.lecture_id, signal.segment_ids)
        when = f" {format_ms(start)}" if start is not None else ""
        label = SIGNAL_LABELS.get(signal.type, signal.type)
        text = f"- [Q{number}] K{kp.key} · {label}·强度{signal.strength} · 第{signal.seq}讲{when}：「{signal.quote}」"
        items.append(Item(text, "", keep=signal.strength))
    return items


def example_items(material: CourseMaterial, kp: KnowledgePoint, refs: RefContainer) -> list[Item]:
    items = []
    seq_of = {a.lecture_id: a.seq for a in kp.appearances}
    for lecture_id, index in material.examples.get(kp.key, []):
        example = material.example(lecture_id, index)
        if example is None:
            continue
        number = len(refs.examples) + 1
        refs.examples[number] = (lecture_id, index)
        head = f"### [E{number}] K{kp.key} · 第{seq_of.get(lecture_id, '?')}讲 · {example.title}"
        items.append(Item(f"{head}\n{example.problem_md}\n解答：{snippet(example.solution_md, 400)}", head))
    return items


def material_items(material: CourseMaterial, kp: KnowledgePoint, materials: dict[int, int]) -> list[Item]:
    """知识点在课程资料里出现的题目，编号 M1、M2… 记入 materials（模式二的输入用）。"""
    items = []
    for hit in material.hits.get(kp.key, []):
        number = len(materials) + 1
        materials[number] = hit.item.id
        item_type = ITEM_TYPES.get(hit.item.item_type, "其他")
        label = hit.item.label or f"第 {hit.item.idx} 条"
        head = f"### [M{number}] K{kp.key} · 「{hit.material.title}」{label}（{item_type}）"
        items.append(Item(f"{head}\n{hit.item.content_md}", "", keep=1))
    return items


# ---------- 生成 ----------


def build_system_prompt(course: Course, exam_plan: str = "") -> str:
    """exam_plan 为已确认的考试方案（没有时为空，提示词不变）；它也进入各章的指纹，方案变了相关章节标为待更新。"""
    settings = course.settings
    return load_prompt(
        "review",
        subject=settings.subject,
        teaching=settings.teaching_description,
        note_language=settings.note_language_name,
        term_rule=settings.term_rule,
        instructions=instructions_block(course.instructions),
        exam_plan=exam_plan,
    )


def course_system_prompt(library: Library, course: Course) -> str:
    """按课程已确认的考试方案组装总复习的系统提示词。"""
    return build_system_prompt(course, plan_block(ExamPlanStore(library).active(course), "review"))


@dataclass
class PlannedChapter:
    input: ChapterInput
    fingerprint: str
    needed: bool  # 需要（重新）生成


def plan_review(library: Library, course: Course, regenerate_all: bool = False) -> list[PlannedChapter]:
    material = CourseMaterial(library, course)
    plan = ExamPlanStore(library).active(course)
    system = course_system_prompt(library, course)
    stored = CourseMemory(library).reviews(course.id)
    planned = []
    for chapter in chapter_inputs(material, plan):
        fingerprint = chapter.fingerprint(system)
        record = stored.get(chapter.chapter)
        planned.append(PlannedChapter(chapter, fingerprint,
                                      regenerate_all or record is None or record.fingerprint != fingerprint))
    return planned


def estimate_points_review(
    cfg: AppConfig, planned: Sequence[PlannedChapter], system: str, *,
    only_chapter: str | None = None, include_ready: bool = False,
) -> ReviewEstimate:
    """按已规划的章节直接估算调用次数、输入字数与费用（复用 ModelProfile.estimate_cost，不重读库）。"""
    profile = cfg.profile_for_step("review")
    per_call_cap = max(input_budget(profile, cfg.memory.review_budget) - len(system), 0)
    calls = 0
    chars = 0
    for item in planned:
        if only_chapter is not None and item.input.chapter != only_chapter:
            continue
        if not item.input.points or (not include_ready and not item.needed):
            continue
        batches = len(item.input.batches) if item.input.batches else math.ceil(len(item.input.points) / MAX_CHAPTER_KPS)
        sec_chars = sections_char_count(item.input.sections)
        calls += batches
        chars += batches * len(system) + min(sec_chars, batches * per_call_cap)
    in_tokens = math.ceil(chars * profile.tokens_per_char)
    out_tokens = math.ceil(in_tokens * REVIEW_OUTPUT_RATIO)
    cost = round_estimate_cost(profile.estimate_cost(Usage(in_tokens, out_tokens)), calls)
    return ReviewEstimate(calls=calls, input_chars=chars, cost_usd=cost)


@dataclass
class ReviewContext:
    library: Library
    provider: LLMProvider
    effort: Effort | None = None
    budget: int = 60_000
    report: Callable[[str], None] = lambda _: None  # 每章生成完的进度说明
    workers: int = 1  # 同时生成几章；1 表示串行
    # 每章在线程里单独建适配器（不在线程之间共用连接）；不给时共用 provider，方便直接构造
    provider_factory: Callable[[], LLMProvider] | None = None
    stop: Callable[[], bool] | None = None  # 任务被暂停或取消时返回真，不再提交新的章节


def review_context(cfg: AppConfig, library: Library, report: Callable[[str], None],
                   model: str | None = None, stop: Callable[[], bool] | None = None) -> ReviewContext:
    """按 [steps] review（或指定的模型档案）、推理强度和输入预算生成复习讲义（命令行、总复习任务和考前报告共用）。"""
    profile = cfg.profile_for_step("review", model)
    return ReviewContext(library, create_provider(profile), effort=cfg.effort_for_step("review"),
                         budget=cfg.memory.review_budget, report=report,
                         workers=max(cfg.memory.review_workers, 1),
                         provider_factory=lambda: create_provider(profile), stop=stop)


def update_review_for(cfg: AppConfig, library: Library, course: Course, keys: Sequence[int],
                      report: Callable[[str], None], generate: bool = True,
                      stop: Callable[[], bool] | None = None) -> dict[int, EntryView]:
    """先把这些知识点所在、需要（重新）生成的章节生成好（generate 为假时不生成），再返回它们的复习条目。

    传给 generate_review 的是完整的章节列表，只把相关章节标为需要生成——它会删掉列表里没有的章节。
    """
    wanted = set(keys)
    planned = plan_review(library, course)
    related = {p.input.chapter for p in planned if wanted & {kp.key for kp in p.input.points}}
    planned = [replace(p, needed=generate and p.needed and p.input.chapter in related) for p in planned]
    needed = sum(p.needed for p in planned)
    if needed:
        report(f"正在更新总复习里相关的 {needed} 章…")
        generate_review(review_context(cfg, library, report, stop=stop), course, planned)
    return {entry.key: entry for chapter in review_book(library, course, only_current=not generate)
            for entry in chapter.entries if entry.key in wanted}


def generate_review(ctx: ReviewContext, course: Course, planned: Sequence[PlannedChapter]) -> list[str]:
    """生成需要更新的章节，返回各章的处理说明；已经不存在的章节一并删除。

    各章互不依赖，可按 ctx.workers 同时生成：只有模型调用在线程里，落库、记账和进度都在本线程
    （书库连接不能跨线程）。完成一章就存一章，中途失败、暂停或取消时已生成的章节不丢、下次不重做。
    """
    memory = CourseMemory(ctx.library)
    system = course_system_prompt(ctx.library, course)
    notes: dict[int, str] = {}
    needed = [(index, item) for index, item in enumerate(planned) if item.needed]

    def write(pair: tuple[int, PlannedChapter],
              batch_stop: Callable[[], bool] | None) -> tuple[PlannedChapter, list[BatchResult]]:
        _index, item = pair
        name = item.input.chapter
        return item, call_batches(ctx, system, item.input.batches or [item.input], ReviewChapter,
                                  f"请为「{name}」这一章写复习讲义。",
                                  f"请继续为「{name}」这一章写复习讲义（本批只写输入里的知识点；格式、标题层级与星级详略必须严格遵循系统提示并与前面保持一致，不要因本批知识点较少而额外展开或自创标题，overview_md 留空字符串即可）。",
                                  stop=batch_stop)

    def done(index: int, outcome: tuple[PlannedChapter, list[BatchResult]]) -> None:
        item, results = outcome
        first, entries, used, trimmed = merge_batches(ctx, course, results, resolve_review,
                                                      [kp.key for kp in item.input.points], _blank_entry)
        memory.save_review(course.id, item.input.chapter, item.fingerprint,
                           StoredChapter(overview_md=first.overview_md, entries=entries).model_dump_json(), used)
        notes[index] = batch_note(item.input.chapter, entries, trimmed)
        ctx.report(notes[index])

    try:
        run_review_batches(ctx, course, needed, write, done)
    finally:
        memory.prune_reviews(course.id, [p.input.chapter for p in planned])
    return [notes[index] for index in sorted(notes)]


# ---------- 分批调用模型（按章节与按题型共用） ----------

BatchResult = tuple[Any, Assembled, LLMResult[Any]]  # (批输入, 组装好的输入, 模型结果)
_PRIOR_USAGES_ATTR = "_review_prior_usages"  # 中途失败或停止时，把已完成批次的用量带回主线程记账


def run_review_batches(
    ctx: ReviewContext, course: Course, items: Sequence[Any],
    worker: Callable[[Any, Callable[[], bool] | None], Any],
    on_done: Callable[[int, Any], None],
) -> None:
    """并发或串行调度分批生成任务：统一提供线程安全的批间停止检查与失败补记账（两种模式共用）。

    - 串行（workers <= 1 或仅 1 项）：worker 就在主线程执行，直接传 ctx.stop；
    - 并发（workers > 1 且多项）：主线程通过 run_ordered 的 poll 定期调用 ctx.stop 置位 stop_event，
      工作线程只读 stop_event.is_set，不跨线程碰 SQLite 连接。
    """
    concurrent = ctx.workers > 1 and len(items) > 1
    stop_event = threading.Event()
    batch_stop: Callable[[], bool] | None = (
        (stop_event.is_set if ctx.stop is not None else None) if concurrent else ctx.stop
    )

    def poll_stop() -> None:
        if ctx.stop is not None and not stop_event.is_set() and ctx.stop():
            stop_event.set()

    run_ordered(
        items,
        lambda item: worker(item, batch_stop),
        workers=ctx.workers,
        on_done=on_done,
        on_error=failed_usage_logger(ctx, course),
        stop=ctx.stop,
        poll=poll_stop if (concurrent and ctx.stop is not None) else None,
    )


def call_batches(ctx: ReviewContext, system: str, batches: Sequence[Any], schema: type[BaseModel],
                 first_ask: str, next_ask: str, *, stop: Callable[[], bool] | None = None) -> list[BatchResult]:
    """在线程里逐批调用模型：各批输入（带 sections）已在主线程组装好，这里只做纯计算和模型调用，不碰书库。

    每批前检查 stop（复用 parallel.ParallelStopped）；若中途被停止或某批报错，
    把此前已完成批次的 (计费档案, Usage) 附在异常上带回主线程，由 failed_usage_logger 补记账，不落半份讲义。
    """
    profile = ctx.provider.profile
    provider = ctx.provider if ctx.provider_factory is None else ctx.provider_factory()
    results: list[BatchResult] = []
    prior_usages: list[tuple[ModelProfile, Usage]] = []
    for position, batch in enumerate(batches):
        if stop is not None and stop():
            stopped = ParallelStopped(STOP_MESSAGE)
            if prior_usages:
                setattr(stopped, _PRIOR_USAGES_ATTR, prior_usages)
            raise stopped
        ask = first_ask if position == 0 else next_ask
        assembled = assemble(batch.sections, input_budget(profile, ctx.budget), profile,
                             fixed_chars=len(system) + len(ask))
        try:
            result = provider.generate_structured(
                [TextPart(assembled.text), TextPart(ask)], schema, system=system, effort=ctx.effort
            )
        except BaseException as exc:
            if prior_usages:
                setattr(exc, _PRIOR_USAGES_ATTR, prior_usages)
            raise
        prior_usages.append((billed_profile(result, profile), result.usage))
        results.append((batch, assembled, result))
    return results


def merge_batches(ctx: ReviewContext, course: Course, results: Sequence[BatchResult],
                  resolve: Callable[[Any, Any], Any], keys: Sequence[int],
                  blank: Callable[[int], Any]) -> tuple[Any, list[Any], ModelProfile, str]:
    """在主线程逐批解析并记账，按 keys 的顺序合并条目（每个知识点恰好一条，模型漏写的用 blank 补）。

    返回 (第 1 批的解析结果, 合并后的条目, 落库用的模型档案, 输入裁剪说明)。每批各自按实际接手的档案记账。
    """
    merged: dict[int, Any] = {}
    first, save_profile, trimmed = None, None, []
    for batch, assembled, result in results:
        stored = resolve(result.output, batch)
        first = stored if first is None else first
        merged.update({entry.key: entry for entry in stored.entries})
        used = billed_profile(result, ctx.provider.profile)  # 主模型拒答时由备用档案接手
        save_profile = save_profile or used
        ctx.library.log_call(None, "review", used, result.usage, course_id=course.id)
        if assembled.trimmed:
            trimmed.append(trimmed_note(assembled.trimmed))
    return first, [merged.get(key) or blank(key) for key in keys], save_profile, "".join(trimmed)


def batch_note(label: str, entries: Sequence[Any], trimmed: str) -> str:
    """一章或一种题型生成完的进度说明。"""
    missing = sum(not entry.generated for entry in entries)
    return f"{label}：{len(entries)} 个知识点" + (f"（{missing} 个由程序补全）" if missing else "") + trimmed


def failed_usage_logger(ctx: ReviewContext, course: Course) -> Callable[[int, BaseException], None]:
    """失败或中途停止时补记已完成批次与失败请求的用量（均在主线程记账）；0 用量由 log_call 跳过。"""
    def failed(_index: int, exc: BaseException) -> None:
        for used, usage in getattr(exc, _PRIOR_USAGES_ATTR, ()):
            if usage != Usage():
                ctx.library.log_call(None, "review", used, usage, course_id=course.id)
        if isinstance(exc, LLMError) and exc.usage != Usage():
            ctx.library.log_call(None, "review", ctx.provider.profile, exc.usage, course_id=course.id)
    return failed


def _blank_entry(key: int) -> StoredEntry:
    """模型漏写的知识点：由代码补位，展示时用各讲笔记原文。"""
    return StoredEntry(key=key, summary_md="", sources=[], signals=[], examples=[], generated=False)


def resolve_review(output: ReviewChapter, chapter: ChapterInput) -> StoredChapter:
    """只保留本章知识点的条目；编号引用换成书库里的位置，无效的丢弃；模型漏写的知识点由代码补上。"""
    names = {kp.key: kp.name for kp in chapter.points}
    labels = chapter.labels()
    entries: dict[int, StoredEntry] = {}
    for entry in output.entries:
        key = parse_key(entry.kp)
        if key not in names or key in entries:
            continue
        entries[key] = StoredEntry(
            key=key,
            summary_md=strip_repeated_title(clean_review_text(entry.summary_md, labels), names[key]),
            sources=[list(pos) for pos in dict.fromkeys(
                chapter.sources[label] for label in _labels(entry.sources) if label in chapter.sources
            )],
            signals=list(dict.fromkeys(chapter.quotes[n] for n in extract_numbers(entry.emphasis) if n in chapter.quotes)),
            examples=[list(ex) for ex in dict.fromkeys(
                chapter.examples[n] for n in extract_numbers(entry.examples) if n in chapter.examples
            )],
            generated=True,
        )
    ordered = [entries.get(kp.key) or _blank_entry(kp.key) for kp in chapter.points]
    return StoredChapter(overview_md=clean_review_text(output.overview_md, labels), entries=ordered)


def clean_review_text(text: str, labels: set[str]) -> str:
    """保存前去掉外语旁注和引用编号：提示词要求了，模型仍会漏。"""
    return strip_citations(strip_foreign_asides(text), labels).strip()


def strip_repeated_title(summary_md: str, name: str) -> str:
    """去掉要点开头重复知识点名称的标题，页面已经显示名称：标题就是名称（不看括号），或名称是「标题的……」
    （「**第V类：负极性单链RNA病毒**」对「第V类：负极性单链RNA病毒的增殖策略」）。
    小节标题保留：「### 1. 崩解」，「**噬菌体药物**」对「噬菌体药物与噬菌体裂解酶」。"""
    match = _TITLE_LINE.match(summary_md)
    if match is None:
        return summary_md
    title, wanted = (normalize_zh(_PAREN.sub("", text)) for text in (match.group(1) or match.group(2), name))
    repeated = bool(title) and (wanted == title or wanted.startswith(title + "的"))
    return summary_md[match.end():].lstrip() if repeated else summary_md


def _labels(values: Sequence[str]) -> list[str]:
    labels = []
    for value in values:
        match = _SOURCE.match(value or "")
        if match:
            labels.append(f"L{int(match.group(1))}N{int(match.group(2))}")
    return labels


def extract_numbers(values: Sequence[str]) -> list[int]:
    return [int(m.group(1)) for m in (_NUMBER.match(v or "") for v in values) if m]


# ---------- 展示（网页与 总复习.md 共用） ----------


@dataclass
class EntryView:
    key: int
    name: str
    aliases: tuple[str, ...]
    norm_name: str
    priority: int
    summary_md: str
    generated: bool
    reviewed: bool
    sources: list[dict[str, Any]]
    quotes: list[dict[str, Any]]
    examples: list[dict[str, Any]]
    materials: list[dict[str, Any]] = field(default_factory=list)  # 在课程资料里出现的题目或条目
    review_days: int | None = None  # 距上次复习几天；没有记录或时间无法解析时为空
    review_stale: bool = False  # 超过 REVIEW_STALE_DAYS 天没回顾
    question_types: list[str] = field(default_factory=list)  # 适合题型（按考试方案归并后）


@dataclass
class ChapterView:
    chapter: str
    overview_md: str
    entries: list[EntryView]
    state: str  # ready 已生成 / stale 待更新 / missing 还没有生成
    generated_at: str
    model: str


def review_book_with_plan(
    library: Library, course: Course, *, only_current: bool = False,
) -> tuple[list[ChapterView], list[PlannedChapter], str]:
    """一次构造整本书的展示讲义、章节规划与系统提示词，供总复习页同时渲染与算预估（避免重复读库）。"""
    material = CourseMaterial(library, course)
    plan = ExamPlanStore(library).active(course)
    system = course_system_prompt(library, course)
    stored = CourseMemory(library).reviews(course.id)
    reviewed = library.reviewed_names(course.id)
    reviewed_times = library.reviewed_times(course.id)
    views: list[ChapterView] = []
    planned: list[PlannedChapter] = []
    for chapter in chapter_inputs(material, plan, include_batches=False):
        fingerprint = chapter.fingerprint(system)
        record = stored.get(chapter.chapter)
        state = chapter_state(record, fingerprint)
        planned.append(PlannedChapter(chapter, fingerprint, state != "ready"))
        data = (StoredChapter.model_validate_json(record.result_json)
                if record and (not only_current or state == "ready") else None)
        by_key = {entry.key: entry for entry in data.entries} if data else {}
        entries = [_entry_view(material, kp, by_key.get(kp.key), reviewed, reviewed_times, plan)
                   for kp in chapter.points]
        entries.sort(key=lambda e: e.priority == 0)  # 老师说不考的排在最后，其余保持讲授顺序
        views.append(ChapterView(chapter.chapter, data.overview_md if data else "", entries, state,
                                 record.created_at if record else "", record.model if record else ""))
    return views, planned, system


def review_book(library: Library, course: Course, *, only_current: bool = False) -> list[ChapterView]:
    """整本书的复习讲义：已生成的章节用模型写的要点，没生成的用各讲笔记原文；重要程度和原话都由代码填入。

    only_current 为真时只使用与当前材料指纹一致的章节；过时的旧讲义当作没有生成，改用各讲笔记原文。
    考前报告更新总复习失败后的回退用这个模式，保证页面提示的「暂用各讲笔记原文」与实际内容一致。
    """
    chapters, _, _ = review_book_with_plan(library, course, only_current=only_current)
    return chapters


def chapter_state(record: Any, fingerprint: str) -> str:
    """复习记录相对当前材料指纹的状态（StoredReview 与 StoredTypeReview 通用）。"""
    if record is None:
        return "missing"
    return "ready" if record.fingerprint == fingerprint else "stale"


def _entry_view(
    material: CourseMaterial, kp: KnowledgePoint, entry: StoredEntry | None, reviewed: set[str],
    reviewed_times: dict[str, str] | None = None, plan: ExamPlan | None = None,
) -> EntryView:
    """模型写过的条目用它的要点和引用；没写过的用各讲笔记原文。原话总是列出这个知识点全部通过校验的信号。"""
    entry = entry if entry and entry.generated else None
    signals = material.signals.get(kp.key, [])
    hits = material.hits.get(kp.key, [])
    reviewed_state, days, review_stale = review_state(kp, reviewed, reviewed_times)
    return EntryView(
        key=kp.key, name=kp.name, aliases=kp.aliases, norm_name=normalize_zh(kp.name),
        priority=kp_priority_of(material, kp),
        summary_md=(entry.summary_md if entry else "") or material.fallback_summary(kp),
        generated=entry is not None, reviewed=reviewed_state,
        sources=[view for source in entry_sources(kp, entry.sources if entry else ())
                 if (view := source_view(material, kp, *source)) is not None],
        quotes=[quote_view(material, s) for s in ordered_quotes(signals, entry.signals if entry else [])],
        examples=example_views(material, kp, entry.examples if entry else ()),
        materials=[hit_view(hit, include_answer=True) for hit in hits],
        question_types=usable_question_types(material.kp_question_types(kp), plan),
        review_days=days,
        review_stale=review_stale,
    )


def hit_view(hit: MaterialHit, *, include_answer: bool = False) -> dict[str, Any]:
    """资料里的一条题目：「模拟题（样例）」一、3（名词解释，5 分）。复习页要拆开资料答案时才带 answer_md。"""
    item = hit.item
    extra = [ITEM_TYPES.get(item.item_type, "其他")] + ([f"{item.score:g} 分"] if item.score else [])
    view = {"material_id": hit.material.id, "title": hit.material.title, "kind": hit.material.kind_label,
            "label": item.label or f"第 {item.idx} 条", "type": "，".join(extra), "content_md": item.content_md,
            "pages": item.pages}
    if include_answer:
        view["answer_md"] = item.answer_md
    return view


def entry_sources(kp: KnowledgePoint, cited_sources: Sequence[Sequence[int]] = ()) -> list[tuple[int, int]]:
    """模型引用的讲解（按出现顺序去重）；没有引用时列出这个知识点出现过的每一讲。"""
    if cited_sources:
        return list(dict.fromkeys((source[0], source[1]) for source in cited_sources))
    return list(dict.fromkeys((a.lecture_id, a.note_index) for a in kp.appearances))


def example_views(material: CourseMaterial, kp: KnowledgePoint,
                  cited_examples: Sequence[Sequence[int]] = ()) -> list[dict[str, Any]]:
    """模型引用的例题在前（去重），再补上按句子编号归到这个知识点的其他例题。"""
    examples = list(dict.fromkeys((e[0], e[1]) for e in cited_examples))
    examples += [e for e in material.examples.get(kp.key, []) if e not in examples]
    views = (_example_view(material, kp, *example) for example in examples)
    return [view for view in views if view]


def ordered_quotes(signals: Sequence[HistorySignal], cited: Sequence[int]) -> list[HistorySignal]:
    """模型引用的原话按引用顺序排在前面，其余按强度从高到低。"""
    rank = {signal_id: position for position, signal_id in enumerate(dict.fromkeys(cited))}
    return sorted(signals, key=lambda s: (rank.get(s.signal_id, len(rank)), -s.strength, s.seq))


def source_view(material: CourseMaterial, kp: KnowledgePoint, lecture_id: int, note_index: int) -> dict[str, Any] | None:
    appearance = next((a for a in kp.appearances if a.lecture_id == lecture_id), None)
    # 跨知识点引用同章其他讲时，appearance 为 None，改从课程讲次表查真实讲次，避免渲染「第0讲」
    seq = appearance.seq if appearance else material.lecture_seqs.get(lecture_id, 0)
    if seq <= 0:
        return None
    note = material.note_kp(lecture_id, note_index)
    return {
        "seq": seq,
        "lecture_id": lecture_id,
        "role": ROLE_LABELS.get(appearance.role, "") if appearance else "",
        "t": material.time(lecture_id, note.segment_ids) if note else None,
    }


def quote_view(material: CourseMaterial, signal: HistorySignal) -> dict[str, Any]:
    return {"label": SIGNAL_LABELS.get(signal.type, signal.type), "type": signal.type, "strength": signal.strength,
            "quote": signal.quote, "meaning": signal.meaning, "seq": signal.seq, "lecture_id": signal.lecture_id,
            "t": material.time(signal.lecture_id, signal.segment_ids)}


def _example_view(material: CourseMaterial, kp: KnowledgePoint, lecture_id: int, index: int) -> dict[str, Any] | None:
    example = material.example(lecture_id, index)
    if example is None:
        return None
    seq = next((a.seq for a in kp.appearances if a.lecture_id == lecture_id), material.lecture_seqs.get(lecture_id, 0))
    if seq <= 0:
        return None
    return {"title": example.title, "problem_md": example.problem_md, "solution_md": example.solution_md,
            "seq": seq, "lecture_id": lecture_id, "t": material.time(lecture_id, example.segment_ids)}


def format_quote_line(quote: dict[str, Any]) -> str:
    when = f" {format_ms(quote['t'])}" if quote["t"] is not None else ""
    return f"- {quote['label']}（第{quote['seq']}讲{when}）：{quote_html(quote['quote'], quote.get('meaning', ''))}"


def render_review_markdown(course: Course, chapters: Sequence[ChapterView]) -> str:
    """总复习.md：按章节列出知识点、重要程度、复习要点、老师原话（附讲次和时间）、例题与资料正文。"""
    lines = [f"# {course.name} · 总复习", "",
             "重要程度：★★★ 老师提示考试或明确划重点，或出现在往年真题、模拟题、复习提纲里；★★ 强调、易错或多次讲到；"
             "★ 一般；（不考）老师或考试通知说不考。"]
    for chapter in chapters:
        lines += ["", f"## {chapter.chapter}"]
        if chapter.state != "ready":
            lines.append("> " + ("本章内容有更新，复习讲义待重新生成。" if chapter.state == "stale" else "本章还没有生成复习讲义，下面是各讲笔记原文。"))
        if chapter.overview_md:
            lines += ["", chapter.overview_md]
        for entry in chapter.entries:
            stars = "（不考）" if entry.priority == 0 else "★" * entry.priority
            shown = zh_aliases(entry.aliases)
            lines += ["", f"### {entry.name} {stars}", *([f"又称：{'、'.join(shown)}"] if shown else []), "",
                      entry.summary_md, *entry_detail_lines(entry)]
    return "\n".join(lines) + "\n"


def entry_detail_lines(entry: Any) -> list[str]:
    """.md 里一个知识点正文之后的部分：老师原话、例题与解答、课程资料题目（按章节与按题型两种总复习共用）。"""
    lines: list[str] = []
    if entry.quotes:
        lines += ["", *(format_quote_line(q) for q in entry.quotes)]
    for example in entry.examples:
        lines += ["", f"#### 例题：{example['title']}（第{example['seq']}讲）"]
        if example.get("problem_md"):
            lines += ["", example["problem_md"].strip()]
        if example.get("solution_md"):
            lines += ["", "**解答**", "", example["solution_md"].strip()]
    if entry.materials:
        lines.append("")
        for mat in entry.materials:
            lines.append(f"- 资料：「{mat['title']}」{mat['label']}（{mat['type']}）")
            content = (mat.get("content_md") or "").strip()
            if content:
                lines += [f"  > {row}" if row else "  >" for row in content.splitlines()]
    return lines
