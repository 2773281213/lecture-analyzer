"""看重点「按章节」「按题型」的内容，和软件自己写的讲义写到哪了；AI 整理好的在 ai_page。

怎么排成一页一页在 cards.py。讲义、题型可以更新是可做可不做的事，变成「更多」里的一条（review_offer），不压在正文上面。
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from ..config import AppConfig, ConfigError
from ..exam_plans import ExamPlanStore, has_allocation_rules, plan_has_unconfirmed_edits
from ..jobs import JobStore
from ..knowledge import CourseMemory, KnowledgePoint, LectureCache
from ..library import Course, Library
from ..pipeline.allocation import UNCONFIRMED_NOTICE
from ..pipeline.integrate import match_signal_note
from ..pipeline.review import (
    ChapterView, CourseMaterial, EntryView, PlannedChapter, ReviewEstimate, estimate_points_review,
    review_book_with_plan,
)
from ..pipeline.review_types import (
    PlannedTypeGroup, TypeAssignmentPlan, TypeEntryView, TypeGroupView, TypeReviewBook, answers_notice,
    estimate_classify, estimate_type_review, judgement_notice, type_review_book_with_plan,
)
from ..render import SIGNAL_LABELS
from ..textnorm import demote_headings
from .chapters import chapter_groups
from .offers import Offer
from .views import is_reviewed

MODES = ("ai", "points", "types")
STRESSED = 2  # 「强调过」：按章节默认看到这一档
LEVELS = (4, 3, STRESSED, 0)  # 说会考、划重点、强调过、全部
# 「先遮住答案」时盖在答案上的话，按题型不同
RECALL_LABELS = {
    "term": "想一想定义，再看答案", "choice": "想一想关键结论，和相近的概念差在哪，再看答案",
    "fill": "想一想要背的关键词和数值，再看答案", "judge": "想一想限定条件，再看答案",
    "short": "想一想分几点答，再看答案", "essay": "想一想答题提纲，再看答案",
    "calculation": "想一想公式和步骤，再看答案", "case": "想一想诊断和处理要点，再看答案",
}


@dataclass
class Item:
    """一个考点，还没排成页（见 cards.Card）。"""

    entry: EntryView | TypeEntryView
    number: int
    anchor: str
    unchecked: list[dict[str, Any]] = field(default_factory=list)  # 没和录音核对上的原话
    intro: ChapterView | None = None  # 讲义里这一小章的导语，放在这一章第一条的前面

    @property
    def keys(self) -> tuple[int, ...]:
        """这一条是哪几个知识点：合成的大题不止一个，勾「看过了」和改放题型都要带上全部。"""
        return getattr(self.entry, "keys", ()) or (self.entry.key,)


@dataclass
class Section:
    """按章节是一章，按题型是一种题型。"""

    anchor: str
    label: str
    name: str
    items: list[Item]
    group: TypeGroupView | None = None


@dataclass
class Notice:
    """讲义或题型可以更新：现在怎么样、更新了会怎样。action 是提交地址。"""

    title: str
    text: str
    button: str
    action: str


def pick_mode(mode: str, question_type: str, focus: bool) -> str:
    """地址里写明了看哪种排法的照它；没写的返回空，由 points.pick_view 按上次用的定。"""
    if mode in MODES:
        return mode
    return "types" if question_type else "points" if focus or mode else ""


def review_view(library: Library, course: Course, focus: bool = False, mode: str = "points",
                selected_type: str = "", cfg: AppConfig | None = None) -> dict[str, Any]:
    active = [job for job in JobStore(library).active_jobs(course) if job.kind == "review"]
    view = _types(library, course, cfg) if mode == "types" else _points(library, course, cfg)
    sections: list[Section] = view["sections"]
    items = [item for section in sections for item in section.items]
    counts = _tier_counts(items)
    start = STRESSED if focus or mode != "types" else 0
    wanted = next((x.anchor for x in sections if x.group is not None and x.group.question_type == selected_type), "")
    return {
        "course": course, "mode": mode, "counts": counts, "total": len(items), "writing": active,
        "start": start if counts[start] else 0, "open_at": wanted, "demote_headings": demote_headings,
        **view,
    }


def _tier_counts(items: Sequence[Item]) -> dict[int, int]:
    return {level: sum(item.entry.level >= level for item in items) for level in LEVELS}


def doing(view: dict[str, Any]) -> str:
    """软件正在给这种排法写什么；没有在写的返回空。"""
    if not view["writing"]:
        return ""
    params = view["writing"][0].params
    return ("正在分题型" if params.get("classify_only") else "正在写按题型的答案" if params.get("mode") == "types" else "正在写讲义")


def review_offer(course: Course, view: dict[str, Any], dismissed: Sequence[str]) -> Offer | None:
    """讲义、题型可以更新：放进「更多」最下面的可做可不做。正在写的时候不说；点过不用提醒的，等下次又变了才再说。"""
    notice: Notice | None = view["notice"]
    if notice is None or view["writing"]:
        return None
    mode = view["mode"]
    book = view.get("book")
    state = [*view["stale"], *view["missing"], str(book.unclassified_pending if book else ""), str(book.needs_judgement if book else "")]
    stamp = hashlib.md5("|".join(state).encode(), usedforsecurity=False).hexdigest()[:10]
    token = f"review:{course.id}:{mode}:{stamp}"
    if token in dismissed:
        return None
    return Offer(notice.title, notice.text + "现在照样能看，不做也行。", notice.button, notice.action, (token,), (("mode", mode),),
                 "写新的会换掉旧的那几份。确定吗？" if view["stale"] else "")


# ---------- 按章节 ----------


def _points(library: Library, course: Course, cfg: AppConfig | None) -> dict[str, Any]:
    chapters, planned, system = review_book_with_plan(library, course)
    memory = CourseMemory(library)
    tree = memory.tree(course)
    stale = [chapter.chapter for chapter in chapters if chapter.state == "stale"]
    missing = [chapter.chapter for chapter in chapters if chapter.state == "missing"]
    all_ready = bool(chapters) and not stale and not missing
    estimate, per_chapter = _points_estimates(cfg, planned, system, all_ready)
    notice = Notice(f"有 {len(stale)} 章讲义写好以后，笔记又更新过", "现在看到的还是旧讲义，后来新加的考点先用笔记原文。更新后换成新的。"
                    + (f"{estimate.describe()}。" if estimate is not None else ""),
                    f"更新这 {len(stale)} 章" if not missing else "更新讲义",
                    action=f"/courses/{course.id}/review/generate") if stale else None
    return {
        "sections": _chapter_sections(library, course, tree, chapters), "notice": notice,
        "seen": _seen(library, course, tree), "chapters": chapters, "stale": stale, "missing": missing,
        "written": len(chapters) - len(missing), "estimate": estimate, "estimates": per_chapter,
        "has_stored": len(chapters) > len(missing) or bool(memory.reviews(course.id)),
    }


def _chapter_sections(library: Library, course: Course, tree: Sequence[KnowledgePoint],
                      chapters: Sequence[ChapterView]) -> list[Section]:
    """按课件的大章分组；讲义仍是一小章一份，导语放在那一小章第一条的前面。"""
    entries = {entry.key: entry for chapter in chapters for entry in chapter.entries}
    intros = {chapter.chapter: chapter for chapter in chapters if chapter.overview_md}
    unchecked = unchecked_quotes(library, tree)
    small = {kp.key: kp.chapter for kp in tree}
    sections = []
    for group in chapter_groups(library, course, tree):
        items = [Item(entries[kp.key], number, f"k-{kp.key}", unchecked.get(kp.key, []),
                      intros.pop(small[kp.key], None))
                 for number, kp in enumerate((kp for kp in group.points if kp.key in entries), start=1)]
        if items:
            sections.append(Section(f"ch-{len(sections) + 1}", f"第 {group.label} 章" if group.label else "", group.name, items))
    # 讲义里有、分组里没有的（知识点刚重新分过章）：按讲义自己的章接在后面，不能悄悄少几条
    placed = {item.entry.key for section in sections for item in section.items}
    for chapter in chapters:
        rest = [entry for entry in chapter.entries if entry.key not in placed]
        if rest:
            sections.append(Section(f"ch-{len(sections) + 1}", "", chapter.chapter, [
                Item(entry, number, f"k-{entry.key}", intro=intros.pop(chapter.chapter, None))
                for number, entry in enumerate(rest, start=1)]))
    return sections


def _seen(library: Library, course: Course, tree: Sequence[KnowledgePoint]) -> list[int]:
    """看过的知识点编号；页面据此填答题卡，合成的大题要每个组成都看过才算。"""
    reviewed = library.reviewed_names(course.id)
    return [kp.key for kp in tree if is_reviewed(kp, reviewed)]


def unchecked_quotes(library: Library, tree: Sequence[KnowledgePoint]) -> dict[int, list[dict[str, Any]]]:
    """笔记里摘的、但在听写里没核对上的原话：照样列出来标明，不参与分档，也不送给模型。"""
    data = LectureCache(library)
    memory = CourseMemory(library)
    found: dict[int, list[dict[str, Any]]] = {}
    seqs = {a.lecture_id: a.seq for kp in tree for a in kp.appearances}
    for lecture_id, seq in sorted(seqs.items(), key=lambda pair: pair[1]):
        bad = [checked for checked in library.signals(lecture_id) if not checked.valid]
        notes = data.notes(lecture_id) if bad else None
        if notes is None:
            continue
        keys = memory.kp_keys(lecture_id)
        for signal in (checked.signal for checked in bad):
            key = keys.get(match_signal_note(signal, notes) or 0)
            if key is not None:
                found.setdefault(key, []).append({
                    "label": SIGNAL_LABELS.get(signal.type, signal.type), "type": signal.type, "strength": 0,
                    "quote": signal.quote, "meaning": signal.meaning, "seq": seq, "lecture_id": lecture_id,
                    "t": data.time(lecture_id, signal.segment_ids), "unchecked": True})
    return found


def _points_estimates(
    cfg: AppConfig | None, planned: Sequence[PlannedChapter], system: str, all_ready: bool,
) -> tuple[ReviewEstimate | None, dict[str, str]]:
    """按章节模式的顶部全量预估与各单章简短预估（直接复用 review_book_with_plan 的规划，不重复读库）。"""
    if cfg is None or not planned:
        return None, {}
    try:
        top = estimate_points_review(cfg, planned, system, include_ready=all_ready)
        per_chapter = {
            item.input.chapter: brief
            for item in planned
            if item.input.points and (brief := estimate_points_review(cfg, [item], system, include_ready=True).brief())
        }
        return (top if top.calls > 0 else None), per_chapter
    except ConfigError:
        return None, {}


# ---------- 按题型 ----------


def _types(library: Library, course: Course, cfg: AppConfig | None) -> dict[str, Any]:
    book, material, assign_plan, planned = type_review_book_with_plan(library, course)
    memory = CourseMemory(library)
    tree = memory.tree(course)
    unchecked = unchecked_quotes(library, tree)
    groups = [group for group in book.groups if group.entries or group.extra_entries]
    sections = []
    for index, group in enumerate(groups, start=1):
        items = [Item(entry, number, f"t-{index}-k-{entry.key}",
                      [quote for key in entry.keys or (entry.key,) for quote in unchecked.get(key, ())])
                 for number, entry in enumerate(group.entries, start=1)]
        sections.append(Section(f"t-{index}", "", group.question_type, items, group))
    written = [group for group in groups if group.entries]
    stale = [group.question_type for group in written if group.state == "stale"]
    missing = [group.question_type for group in written if group.state == "missing"]
    all_ready = bool(groups) and not (stale or missing or book.unclassified_pending or book.needs_judgement)
    estimate, classify, per_type = _type_estimates(cfg, course, material, assign_plan, planned, book, groups, all_ready)
    stored = memory.type_reviews(course.id)
    return {
        "sections": sections, "book": book, "groups": groups, "stale": stale, "missing": missing,
        "seen": _seen(library, course, tree), "written": len(written) - len(missing),
        "notice": _types_notice(course, book, stale, missing, len(written), estimate),
        "tips": _types_tips(library, course, book), "type_names": [target.name for target in assign_plan.targets] if assign_plan else [],
        "estimate": estimate, "classify_estimate": classify, "estimates": per_type,
        "has_stored": bool(stored),
        # 写过答案、但现在没有知识点归它的题型：只能删，没有东西可重写
        "leftover": sorted(set(stored) - {group.question_type for group in written}),
        "has_type_map": book.classified > 0 or memory.type_map(course.id) is not None,
    }


def _types_notice(course: Course, book: TypeReviewBook, stale: Sequence[str], missing: Sequence[str], total: int,
                  estimate: ReviewEstimate | None) -> Notice | None:
    rest = answers_notice(len(stale), len(missing))
    wait = f"{estimate.describe()}。" if estimate is not None else ""
    action = f"/courses/{course.id}/review/generate"
    if book.needs_judgement:
        return Notice(judgement_notice(book), "现在按笔记里的标注分，老师强调过的容易都进论述题。更新时会先通读全课判断一次，"
                      "整理好的内容在那之前照常能看。" + wait, "判断题型并写答案", action=action)
    if book.unclassified_pending:
        everything = book.unclassified_pending >= book.points
        return Notice(judgement_notice(book),
                      ("现在" if everything else "其他的") + "沿用上次的判断，更新时会先通读全课重新判断一次。"
                      + (rest + "。" if rest else "") + wait, "更新题型和答案", action=action)
    if not rest:
        return None
    title = "这些答案还没写" if len(missing) == total else "这些答案旧了" if not missing else "答案要更新"
    count = len(stale) + len(missing)
    return Notice(title, rest + "。" + wait, f"{'写' if len(missing) == count else '更新'} {count} 种题型", action=action)


def _types_tips(library: Library, course: Course, book: TypeReviewBook) -> list[str]:
    """题型表本身的提醒：不挡着看，写成一行小字。"""
    stored = ExamPlanStore(library).get(course)
    plan = stored.plan if stored is not None else None
    paused = (UNCONFIRMED_NOTICE
              if has_allocation_rules(plan) and plan_has_unconfirmed_edits(library, course) else "")
    tips = [paused]
    reasons = [reason for reason in book.rule_reasons if reason != paused]
    if reasons:
        tips.append(f"考试里填的规则没用上：{'；'.join(reasons)}")
    if book.generic:
        tips.append("还没填考什么题型，先按常见的选择、填空、名词解释、简答、论述、计算来分。填好以后会按你们的题型重新分。")
    elif book.single_type_hint:
        tips.append(f"「考试」里只填了「{book.groups[0].question_type}」一种题型，还有别的题型的话补上去。")
    return [tip for tip in tips if tip]


def _type_estimates(
    cfg: AppConfig | None, course: Course, material: CourseMaterial, assign_plan: TypeAssignmentPlan,
    planned: Sequence[PlannedTypeGroup], book: TypeReviewBook, groups: Sequence[TypeGroupView], all_ready: bool,
) -> tuple[ReviewEstimate | None, ReviewEstimate | None, dict[str, str]]:
    """全部更新、只分题型、逐个题型各要调用几次模型（复用已算好的材料，不重复读库）。"""
    if cfg is None or material is None or assign_plan is None or not material.tree:
        return None, None, {}
    try:
        top = estimate_type_review(cfg, course, planned, assign_plan, material, include_ready=all_ready)
        classify = estimate_classify(cfg, course, assign_plan, material) if book.unclassified_pending else None
        per_type = {group.question_type: estimate_type_review(
            cfg, course, planned, assign_plan, material, only_type=group.question_type, include_ready=True).brief()
            for group in groups if group.entries}
    except ConfigError:
        return None, None, {}
    return (top if top.calls else None), (classify if classify and classify.calls else None), per_type
