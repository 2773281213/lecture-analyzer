"""课程页与复习页共用的总复习状态汇总（章节 + 主项题型 + 待归类）。

课程页入口标记只看这个汇总，不再把「方案未确认」或「笔记按旧方案整理」混进来；
后两者在课程页的考试方案卡片和笔记提示里各自独立显示。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..library import Course, Library
from .review import PlannedChapter, plan_review
from .review_types import PlannedTypeGroup, TypeReviewStatus, type_review_status

STATES = ("missing", "stale", "upgradable", "ready")


@dataclass(frozen=True)
class ReviewStatusSummary:
    chapter: dict[str, int]
    types: dict[str, int]
    pending_classify: int
    no_suitable: int
    rule_reasons: tuple[str, ...] = ()

    @property
    def has_type_content(self) -> bool:
        return self.types["stale"] > 0 or self.types["upgradable"] > 0 or self.types["ready"] > 0

    @property
    def needs_update(self) -> bool:
        # 待归类只有在已有按题型讲义时才算「待更新」；首次生成前仍属于待生成
        return (self.chapter["stale"] > 0 or self.types["stale"] > 0
                or (self.pending_classify > 0 and self.has_type_content))

    @property
    def needs_generate(self) -> bool:
        return self.chapter["missing"] > 0 or self.types["missing"] > 0

    @property
    def upgradable(self) -> bool:
        return self.chapter["upgradable"] > 0 or self.types["upgradable"] > 0

    @property
    def label(self) -> str:
        if self.needs_update:
            return "待更新"
        if self.needs_generate:
            return "待生成"
        if self.upgradable:
            return "可升级"
        return ""


def summarize_review_status(
    chapter_planned: list[PlannedChapter], type_status: TypeReviewStatus,
) -> ReviewStatusSummary:
    """从章节规划与按题型状态汇总；只有主项非空的题型计入生成/更新/可升级。"""
    chapters = {state: 0 for state in STATES}
    for item in chapter_planned:
        if item.state in chapters:
            chapters[item.state] += 1
    types = {state: 0 for state in STATES}
    for item in type_status.planned:
        if not item.input.primary:
            continue
        if item.state in types:
            types[item.state] += 1
    return ReviewStatusSummary(
        chapter=chapters, types=types, pending_classify=type_status.pending_classify,
        no_suitable=type_status.no_suitable, rule_reasons=type_status.rule_reasons,
    )


def review_status_summary(library: Library, course: Course) -> ReviewStatusSummary:
    """课程页用的轻量入口：只算规划与状态，不构造章节/题型讲义正文。"""
    return summarize_review_status(plan_review(library, course), type_review_status(library, course))
