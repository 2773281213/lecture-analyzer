"""第三轮改进 · 第 8 项：未生成的按题型页首屏不再被提示与规则挤满。

覆盖：未生成横幅压成紧凑单行内联条；长的「通用答题要求」默认收进可折叠的 `<details>`；
规则内容仍在页面里（打印前由 review.js 展开），导出走独立渲染不受影响。
"""

from __future__ import annotations

from pathlib import Path

from lecture_analyzer.pipeline.review_types import TypeGroupView, TypeReviewBook

from .conftest import notice
from .test_review_web import _page, _type_entry

WEB = Path(__file__).resolve().parents[1] / "src" / "lecture_analyzer" / "web"


def _book(groups: list[TypeGroupView]) -> TypeReviewBook:
    return TypeReviewBook(groups=groups, generic=False, classified=0, unclassified_pending=0, single_type_hint=False)


def test_ungenerated_types_page_compacts_banner_and_rules(m1_env, monkeypatch):
    """没写答案时正文上面什么都不压：写答案在「更多」里说一次，答题要求在目录里折着，第一屏留给第一个考点。"""
    group = TypeGroupView(question_type="简答题", type_key="short", plan_row=None, rules=(), strategy_md="",
                          entries=[_type_entry(1, 3)], extra_entries=[], state="missing", generated_at="",
                          model="", global_rules=("答案要分点写。", "先写结论再写依据。"))
    page = _page(m1_env, monkeypatch,
                 f"/courses/{m1_env.course_id}/review?mode=types&type=%E7%AE%80%E7%AD%94%E9%A2%98",
                 type_review_book_with_plan=lambda library, course: (_book([group]), None, None, []))
    assert "这些答案还没写" in notice(page) and "写 1 种题型" in notice(page) and page.count("这些答案还没写") == 1
    assert "data-notice" not in page and 'class="top-line' not in page
    assert '<details class="fold" data-from="rules"><summary>看一看</summary>' in page and "各种题型都适用" in page
    assert "答案还没写，先看笔记里的要点。" in page  # 目录里这种题型下面说明
    # 折着不等于删掉：内容仍在页面里，一长页和打印时直接排出来，导出也不受影响
    assert "答案要分点写。" in page
    css = (WEB / "static" / "review.css").read_text(encoding="utf-8").split("@media print")[-1]
    assert ":is(.part-head, .leaves, .part[data-only-text]):not(.not-printed) { display: block; }" in css
