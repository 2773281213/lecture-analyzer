"""考试方案的分析与关卡：先弄清这门课怎么考，再分析知识点。

- 来源：用户提供的考试说明（最可信）、考试通知 / 复习提纲资料的条目、往年试题的题型统计（只作参考），
  以及来源讲（默认讲次最小的一讲）转写里和考试有关的部分——开头若干分钟，加上提到考试、题型、分值等
  关键词的句子前后各若干分钟。按预算组装，长讲也只调用一次模型。
- 模型只整理、不计算：题型的合计分值和占比由代码算（exam_plans.ExamPlan.computed）；课堂出处的原话
  与转写核对（与考点信号同一套规则），核对不上的保留并标出，由用户确认时判断。
- 关卡（ensure_exam_plan）：一讲要整理笔记时，考试方案必须已确认或已跳过。还没有方案时先分析，
  然后停下等用户在课程页确认（配置 auto_confirm 时直接采用）；停下不算失败，确认后接着处理。
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from ..asr.base import Segment
from ..config import AppConfig
from ..exam_plans import (
    MAX_ITEMS, MAX_TEXT, MAX_TYPES, ExamPlan, ExamPlanStore, PlanChapterWeight, PlanComponent, PlanEvidence,
    PlanQuestionType, PlanRule, PlanScope, canonical_percent, maybe_rebase_notes_on_allocation_change,
    normalize_type, stamp_notes_plan,
)
from ..library import Course, Lecture, Library, LibraryError
from ..llm import LLMError, TextPart, Usage, billed_profile, create_provider
from ..materials import MaterialStore
from ..prompts import load_prompt
from ..schemas import ExamPlanOutput
from ..textnorm import normalize_zh
from .extract import instructions_block, transcript_lines
from .memory import Item, Section, assemble, input_budget, snippet, trimmed_note
from .validate import TranscriptIndex, check_quote

Report = Callable[[str], None]
PLAN_MATERIAL_KINDS = ("notice", "review_outline")
# 和考试安排有关的说法（覆盖中/英/韩/日常见说法；「重点」「题目」及日常高频词不算，外语用复合词避免误命中）
KEYWORDS = re.compile(
    r"考试|考核|考查|期末|期中|题型|分值|满分|总分|卷面|闭卷|开卷|平时成绩|平时分|总评|及格|出题|考题|试卷|"
    r"名词解释|简答|论述|病例分析|案例分析|选择题|填空题|判断题|计算题|答题|得分|扣分|不考|要考|必考|"
    r"占比|分布|总论|各论|前.{0,3}章|知识点.{0,10}题型|只出一种|"
    r"\b(?:final[- ]exam|midterm[- ]exam|exams?|quiz(?:zes)?|grading|syllabus|open[- ]book|closed[- ]book|"
    r"multiple[- ]choice|short[- ]answer|essay[- ]questions?|true[- /]false|fill[- ]in[- ]the[- ]blank)\b|"
    r"중간고사|기말고사|중간\s*시험|기말\s*시험|시험|배점|만점|총점|객관식|주관식|서술형|단답형|논술|오픈북|클로즈드북|"
    r"期末試験|中間試験|定期試験|筆記試験|口頭試験|配点|満点|選択問題|論述問題|小論文|持ち込み",
    re.IGNORECASE,
)
ITEM_CHARS = 400  # 资料条目每条最多带多少字
MAX_WINDOW_CHARS = 10_000  # 后续关键词窗口合并后的单块字数上限，防止连成超长整块在超预算时被整体裁掉


class AwaitingExamPlan(LibraryError):
    """考试方案还没确认：停在整理笔记之前（不算失败），用户在课程页确认后接着处理。"""


@dataclass
class PlanAnalysis:
    course: Course
    plan: ExamPlan
    usage: Usage
    model: str
    summary: str


# ---------- 来源 ----------


def default_source(library: Library, course: Course, lecture_id: int | None = None) -> Lecture | None:
    """分析用的来源讲：指定的讲，否则讲次最小的一讲（开课第一讲通常会交代怎么考）。"""
    lectures = library.lectures(course)
    if lecture_id is not None:
        chosen = next((lecture for lecture in lectures if lecture.id == lecture_id), None)
        if chosen is not None:
            return chosen
    return lectures[0] if lectures else None


def transcript_excerpt(segments: Sequence[Segment], lead_minutes: float, window_minutes: float) -> list[Item]:
    """转写里和考试有关的部分：开头 lead_minutes 分钟单独一段，再加上其后关键词句子前后 window_minutes 分钟的各段。

    开头段不与后续关键词窗口合并，保证超预算时只裁窗口段而不会把开头段一并丢掉；
    后续相邻、重叠的窗口段合并并在超过长度上限时切分，按相关程度（关键词个数，开头一段最优先）决定裁剪顺序。
    """
    if not segments:
        return []
    lead_ms, window_ms = lead_minutes * 60_000, window_minutes * 60_000
    origin = segments[0].start_ms
    hits = [i for i, seg in enumerate(segments) if KEYWORDS.search(seg.text)]
    lead_block = [i for i, seg in enumerate(segments) if seg.start_ms - origin < lead_ms]
    lead_set = set(lead_block)
    extra: set[int] = set()
    for i in hits:
        center = segments[i].start_ms
        extra.update(
            j for j, seg in enumerate(segments) if j not in lead_set and abs(seg.start_ms - center) <= window_ms
        )
    lines = transcript_lines(segments)
    hit_set = set(hits)
    items: list[Item] = []
    if lead_block:
        text = "\n".join(lines[i] for i in lead_block)
        relevance = sum(i in hit_set for i in lead_block)
        items.append(Item(text + "\n……", "", keep=1_000 + relevance))  # 开头一段单独成条、最后才裁

    extra_blocks: list[list[int]] = []
    block_chars = 0
    for i in sorted(extra):
        line_len = len(lines[i]) + 1
        if extra_blocks and i == extra_blocks[-1][-1] + 1 and block_chars + line_len <= MAX_WINDOW_CHARS:
            extra_blocks[-1].append(i)
            block_chars += line_len
        else:
            extra_blocks.append([i])
            block_chars = line_len
    for block in extra_blocks:
        text = "\n".join(lines[i] for i in block)
        relevance = sum(i in hit_set for i in block)
        items.append(Item(text + "\n……", "", keep=relevance))
    return items


def material_items(library: Library, course: Course) -> tuple[list[str], list[str]]:
    """考试通知、复习提纲的条目（已拆成条目的资料）；返回（条目文字，还没拆成条目的资料名）。"""
    store = MaterialStore(library)
    lines: list[str] = []
    pending: list[str] = []
    for material in store.list(course, PLAN_MATERIAL_KINDS):
        items = store.items(material.id)
        if not items:
            pending.append(material.title)
            continue
        for item in items:
            label = item.label or f"第 {item.idx} 条"
            score = f"（{item.score:g} 分）" if item.score else ""
            lines.append(f"「{material.title}」{label}{score}：{snippet(item.content_md, ITEM_CHARS)}")
    return lines, pending


def type_stat_lines(library: Library, course: Course) -> list[str]:
    from .report_input import type_stats  # 报告模块依赖较多，用到时再导入

    return [f"{s['type']}：共 {s['count']} 题" + (f"，合计 {s['score']:g} 分" if s["score"] else "")
            for s in type_stats(library, course, None)]


# ---------- 分析 ----------


def build_system_prompt(course: Course) -> str:
    settings = course.settings
    return load_prompt("exam_plan", subject=settings.subject, teaching=settings.teaching_description,
                       note_language=settings.note_language_name,
                       instructions=instructions_block(course.instructions))


def analyze_exam_plan(
    cfg: AppConfig, library: Library, course: Course, lecture_id: int | None = None, user_text: str | None = None,
    report: Report = print,
) -> PlanAnalysis:
    """分析考试方案并保存为待确认（草稿）。lecture_id、user_text 不给时沿用上次保存的。"""
    store = ExamPlanStore(library)
    stored = store.get(course)
    text = user_text if user_text is not None else (stored.user_text if stored else "")
    source = default_source(library, course, lecture_id or (stored.source_lecture_id if stored else None))
    store.save_inputs(course, source.id if source else None, text)
    segments = library.segments(source.id) if source else []
    materials, pending = material_items(library, course)
    stats = type_stat_lines(library, course)
    if not (text.strip() or segments or materials or stats):
        where = f"第 {source.seq} 讲还没有转写，" if source else "还没有添加任何一讲，"
        raise AwaitingExamPlan(f"「{course.name}」还没有可以分析考试方案的内容：{where}可以先处理这一讲，"
                               "或在课程页填写老师的考试说明，也可以跳过考试方案")

    profile = cfg.profile_for_step("exam_plan")
    system = build_system_prompt(course)
    excerpt = transcript_excerpt(segments, cfg.exam_plan.lead_minutes, cfg.exam_plan.window_minutes)
    sections = [
        Section("用户提供的考试说明", [Item(text.strip())] if text.strip() else [], empty_text="（没有提供）"),
        Section("考试通知、复习提纲的条目", [Item(line, "", keep=1) for line in materials], trim_rank=2,
                empty_text="（没有）"),
        Section("往年真题、模拟题、习题的题型统计（只作参考）", [Item(line) for line in stats], empty_text="（没有）"),
        Section(f"课堂转写摘录（第 {source.seq} 讲）" if source and segments else "课堂转写摘录", excerpt,
                trim_rank=1, empty_text="（没有）"),
    ]
    assembled = assemble(sections, input_budget(profile, cfg.exam_plan.budget), profile, fixed_chars=len(system))
    report(f"分析考试方案（{profile.model}）：" + "、".join(
        name for name, present in (("考试说明", text.strip()), ("资料条目", materials), ("往年题型", stats),
                                   (f"第 {source.seq} 讲的转写" if source else "", segments)) if present))
    try:
        result = create_provider(profile).generate_structured(
            [TextPart(assembled.text), TextPart("请整理这门课的考试方案。")], ExamPlanOutput, system=system,
            effort=cfg.effort_for_step("exam_plan"),
        )
    except LLMError as exc:
        if exc.usage != Usage():
            library.log_call(None, "exam_plan", profile, exc.usage, course_id=course.id)
        raise
    used = billed_profile(result, profile)  # 主模型拒答时由备用档案接手
    library.log_call(None, "exam_plan", used, result.usage, course_id=course.id)
    plan = _preserve_chapter_bindings(to_plan(result.output, source, segments), stored.plan if stored else None).computed()
    course = store.save_draft(course, plan, used.model)
    unverified = sum(not e.verified for e in plan_evidences(plan))
    notes = [f"题型 {len(plan.question_types)} 种、答题要求 {len(plan.answer_rules)} 条、考试范围 {len(plan.scope)} 条"]
    if unverified:
        notes.append(f"{unverified} 条课堂原话没能在转写里核对上，请确认时留意")
    if plan.is_empty:
        notes.append("来源里没有找到考试安排的说法，可以在课程页填写或跳过")
    if pending:
        notes.append("这些资料还没拆成条目，没有参与分析：" + "、".join(pending))
    if assembled.trimmed:
        notes.append(trimmed_note(assembled.trimmed))
    return PlanAnalysis(course, plan, result.usage, used.model, "；".join(notes))


def _model_percent(value: object) -> tuple[float, str]:
    """模型给的占比：合法返回 (数值, "")；越界/非有限/正数舍入为 0 返回 (0, 原值)，阻止自动补余数并提示填写。"""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0, str(value)
    if not math.isfinite(number):
        raw = "NaN" if math.isnan(number) else ("Inf" if number > 0 else "-Inf")
        return 0.0, raw
    if number < 0 or number > 100:
        return 0.0, repr(number)
    if number > 0 and canonical_percent(number) == 0.0:
        # 规范化会丢掉的极小非零值按显式无效处理，不能当成用户/模型省略了占比
        return 0.0, repr(number)
    return number, ""


def to_plan(output: ExamPlanOutput, source: Lecture | None, segments: Sequence[Segment]) -> ExamPlan:
    """模型输出 → 方案：截断过长的内容，课堂出处的原话与转写核对（核对上时出处改成原话实际所在的句子）。"""
    index = TranscriptIndex(segments) if segments else None

    def evidence(kind: str, quote: str, segment_ids: Sequence[int]) -> PlanEvidence:
        quote = quote.strip()[:MAX_TEXT]
        if kind != "lecture":
            return PlanEvidence(source=kind, quote=quote)  # type: ignore[arg-type]
        if index is None or source is None:
            return PlanEvidence(source="lecture", quote=quote, verified=False)
        method, ids = check_quote(quote, segment_ids, index)
        if method in ("window", "fuzzy"):  # 编号可能偏了一两句：只在当前窗口内精确找实际句子，不误跳到前面重复句
            ids = index.locate_in_window(normalize_zh(quote), ids) or ids
        valid_ids = [i for i in ids if 1 <= i <= len(segments)]
        start = segments[valid_ids[0] - 1].start_ms if valid_ids else None
        return PlanEvidence(source="lecture", quote=quote, lecture_id=source.id, seq=source.seq,
                            segment_ids=valid_ids, t=start, verified=bool(method))

    types: list[PlanQuestionType] = []
    for item in output.question_types:
        name = item.type.strip()[:40]
        if not name or any(t.name == name for t in types):
            continue
        types.append(PlanQuestionType(
            name=name, key=normalize_type(name), count=max(item.count, 0), points_each=max(item.points_each, 0),
            total_points=max(item.total_points, 0), note=item.note.strip()[:MAX_TEXT],
            evidence=evidence(item.source, item.quote, item.segment_ids)))
    return ExamPlan(
        exam_form=output.exam_form.strip()[:60],
        duration_minutes=max(output.duration_minutes, 0),
        total_points=max(output.total_points, 0),
        components=[PlanComponent(name=c.name.strip()[:40], percent=max(c.percent, 0),
                                  evidence=evidence(c.source, c.quote, c.segment_ids))
                    for c in output.components if c.name.strip()][:MAX_ITEMS],
        question_types=types[:MAX_TYPES],
        answer_rules=[PlanRule(text=r.text.strip()[:MAX_TEXT], question_type=r.question_type.strip()[:40],
                               evidence=evidence(r.source, r.quote, r.segment_ids))
                      for r in output.answer_rules if r.text.strip()][:MAX_ITEMS],
        scope=[PlanScope(kind=s.kind, text=s.text.strip()[:MAX_TEXT], evidence=evidence(s.source, s.quote, s.segment_ids))
               for s in output.scope if s.text.strip()][:MAX_ITEMS],
        chapter_weights=[PlanChapterWeight(
            label=w.label.strip()[:40], chapter_range=w.chapter_range.strip()[:10],
            percent=_model_percent(w.percent)[0], percent_error=_model_percent(w.percent)[1],
            evidence=evidence(w.source, w.quote, w.segment_ids),
        ) for w in output.chapter_weights if w.label.strip()][:MAX_ITEMS],
        single_type_per_kp=bool(output.single_type_per_kp),
        min_per_chapter=1 if output.min_per_chapter >= 1 else 0,
        not_mentioned=[x.strip()[:20] for x in output.not_mentioned if x.strip()][:10],
    )


def _preserve_chapter_bindings(plan: ExamPlan, old: ExamPlan | None) -> ExamPlan:
    """重新分析时：新结果的组若与旧组 label/chapter_range 相同，沿用旧绑定 chapters（rest 组始终清空）。"""
    if old is None or not plan.chapter_weights or not old.chapter_weights:
        return plan
    old_bindings = {(w.label, w.chapter_range): list(w.chapters) for w in old.chapter_weights}
    weights = []
    for weight in plan.chapter_weights:
        if weight.chapter_range == "rest":
            weights.append(weight.model_copy(update={"chapters": []}))
        elif (weight.label, weight.chapter_range) in old_bindings:
            weights.append(weight.model_copy(update={"chapters": old_bindings[(weight.label, weight.chapter_range)]}))
        else:
            weights.append(weight)
    return plan.model_copy(update={"chapter_weights": weights})


def plan_evidences(plan: ExamPlan) -> list[PlanEvidence]:
    return [x.evidence for group in (plan.components, plan.question_types, plan.answer_rules, plan.scope,
                                     plan.chapter_weights) for x in group]


# ---------- 关卡 ----------


def ensure_exam_plan(cfg: AppConfig, library: Library, course: Course, report: Report = print) -> Course:
    """整理笔记前：方案已确认或已跳过时放行；还没有方案时先分析；待确认时停下（auto_confirm 时直接采用）。"""
    course = library.course_by_id(course.id)
    if course.exam_plan in ("confirmed", "skipped"):
        return course
    store = ExamPlanStore(library)
    if course.exam_plan == "unset":
        stored = store.get(course)
        source = default_source(library, course, stored.source_lecture_id if stored else None)
        has_text = bool(stored and stored.user_text.strip())
        has_materials = bool(material_items(library, course)[0])
        if source is not None and not library.segments(source.id) and not has_text and not has_materials:
            raise AwaitingExamPlan(
                f"整理笔记前要先确定「{course.name}」的考试方案（怎么考、题型分值、答题要求），它要从第 {source.seq} 讲"
                f"分析，但第 {source.seq} 讲还没有转写：请先处理第 {source.seq} 讲，或在课程页填写老师的考试说明、"
                "换一讲作为来源，也可以跳过考试方案")
        analysis = analyze_exam_plan(cfg, library, course, report=report)
        report(f"考试方案：{analysis.summary}")
        course = analysis.course
    if cfg.exam_plan.auto_confirm:
        stored = store.get(course)
        previous = stored.confirmed_fingerprint if stored else ""
        old_plan = stored.plan if stored else None
        noted = library.noted_lecture_count(course.id)
        course, changed = store.confirm(course)
        if changed and noted:  # 自动采用时按默认选项处理：已有笔记保持不变，页面会提示按旧方案整理
            stamp_notes_plan(library, course, previous)
            confirmed = store.get(course)
            maybe_rebase_notes_on_allocation_change(
                library, course, old_plan, previous, confirmed.plan if confirmed else None,
                confirmed.confirmed_fingerprint if confirmed else previous)
        report("已按配置自动采用考试方案（auto_confirm）")
        return course
    raise AwaitingExamPlan(f"已分析出「{course.name}」的考试方案，请到课程页核对、修改并确认，确认后接着整理笔记"
                           "（之后的知识点分析会以它为依据）")
