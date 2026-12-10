"""v0.8 总复习：考试方案「其他」脏行、空题型组导出、依据边界、不考条目归底与提示词骨架。"""

from __future__ import annotations

from lecture_analyzer.course import CourseSettings
from lecture_analyzer.exam_plans import ExamPlan, PlanQuestionType
from lecture_analyzer.library import Library
from lecture_analyzer.pipeline.review_types import (
    TypeEntryView, TypeGroupView, TypeReviewBook, render_type_review_markdown, resolve_target_types,
)
from lecture_analyzer.web.exam_plan_page import parse_plan

DB = "lecture.db"


class _Form:
    """方案表格的最小输入：只有 get / getlist，和 Starlette 的 FormData 用法一致。"""

    def __init__(self, values: dict[str, str | list[str]]) -> None:
        self.values = values

    def get(self, key: str, default: str = "") -> str:
        value = self.values.get(key, default)
        return value if isinstance(value, str) else default

    def getlist(self, key: str) -> list[str]:
        value = self.values.get(key, [])
        return [value] if isinstance(value, str) else list(value)


def _genome_plan() -> ExamPlan:
    """基因组学真实方案的脏数据：3 条下拉框改过的「其他」行 + 简答题 + 计算题。"""
    return ExamPlan(question_types=[
        PlanQuestionType(name="其他", key="term", count=5, points_each=4),
        PlanQuestionType(name="其他", key="fill", count=10, points_each=2),
        PlanQuestionType(name="其他", key="choice", count=20, points_each=1),
        PlanQuestionType(name="简答题", key="short", count=4, points_each=10),
        PlanQuestionType(name="计算题", key="calculation", count=2, points_each=10),
    ]).computed()


def test_resolve_target_types_restores_other_rows_with_real_keys():
    """「其他」只是没改过的名称：按题型代码还原成正式题型名，不再漏出一个叫「其他」的页签。"""
    targets, generic = resolve_target_types(_genome_plan())
    assert not generic
    assert [t.name for t in targets] == ["名词解释", "填空题", "选择题", "简答题", "计算题"]
    assert [t.key for t in targets] == ["term", "fill", "choice", "short", "calculation"]
    assert targets[0].plan_row["name"] == "名词解释" and targets[0].plan_row["count"] == 5


def test_saved_plan_row_named_other_gets_real_type_name():
    """表格里名称还写着「其他」、下拉框已选具体题型时，保存的题型名改成该题型，不再留下「其他」。"""
    form = _Form({
        "qt_ref": ["", "", ""], "qt_name": ["其他", "其他", "其他"],
        "qt_key": ["other", "term", "short"], "qt_count": ["", "5", "4"],
        "qt_points": ["", "4", "10"], "qt_total": ["", "", ""], "qt_note": ["", "", ""],
    })
    plan = parse_plan(form, ExamPlan())
    # 第一行名称是「其他」、代码也是 other 且什么都没填：空白占位行直接丢弃
    assert [(item.name, item.key, item.count) for item in plan.question_types] == [
        ("名词解释", "term", 5), ("简答题", "short", 4)]


def _entry(key: int, priority: int) -> TypeEntryView:
    return TypeEntryView(key=key, name=f"知识点{key}", aliases=(), norm_name=f"知识点{key}", priority=priority,
                         answer_md=f"知识点{key}的答题要点", generated=True, reviewed=False, sources=[], quotes=[],
                         examples=[])


def _group(name: str, key: str, entries: list[TypeEntryView]) -> TypeGroupView:
    return TypeGroupView(question_type=name, type_key=key, plan_row=None, rules=(), strategy_md="",
                         entries=entries, extra_entries=[], state="ready", generated_at="", model="")


def test_type_export_skips_empty_groups_and_other_heading(tmp_path):
    """导出不出现空 `## 其他`，也不给 0 条目的题型留空标题；有内容的题型照常导出。"""
    library = Library(tmp_path / DB)
    course = library.add_course("基因组学", CourseSettings(subject="基因组学"))
    with library:
        book = TypeReviewBook(
            groups=[_group("其他", "other", []), _group("计算题", "calculation", []),
                    _group("简答题", "short", [_entry(5, 3)])],
            generic=False, classified=0, unclassified_pending=0, single_type_hint=False,
        )
        markdown = render_type_review_markdown(course, book)
    assert "## 其他" not in markdown and "## 计算题" not in markdown
    assert "## 简答题" in markdown and "知识点5的答题要点" in markdown
