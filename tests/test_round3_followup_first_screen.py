"""第三轮改进 · 第 8 项：未生成的按题型页首屏不再被提示与规则挤满。

覆盖：未生成横幅压成紧凑单行内联条；长的「通用答题要求」默认收进可折叠的 `<details>`；
规则内容仍在页面里（打印前由 app.js 展开），导出走独立渲染不受影响。
"""

from __future__ import annotations

from pathlib import Path

from lecture_analyzer.pipeline.review_types import TypeGroupView, TypeReviewBook

from .test_review_web import _page, _type_entry

WEB = Path(__file__).resolve().parents[1] / "src" / "lecture_analyzer" / "web"


def _book(groups: list[TypeGroupView]) -> TypeReviewBook:
    return TypeReviewBook(groups=groups, generic=False, classified=0, unclassified_pending=0, single_type_hint=False)


def test_ungenerated_types_page_compacts_banner_and_rules(m1_env, monkeypatch):
    """未生成提示压成紧凑单行条、通用答题要求默认折叠，首屏留给第一张卡片。"""
    group = TypeGroupView(question_type="简答题", type_key="short", plan_row=None, rules=(), strategy_md="",
                          entries=[_type_entry(1, 3)], extra_entries=[], state="missing", generated_at="",
                          model="", global_rules=("答案要分点写。", "先写结论再写依据。"))
    page = _page(m1_env, monkeypatch,
                 f"/courses/{m1_env.course_id}/review?mode=types&type=%E7%AE%80%E7%AD%94%E9%A2%98",
                 type_review_book_with_plan=lambda library, course: (_book([group]), None, None, []))
    assert "notice form-actions notice-compact no-print" in page
    assert "按题型复习还没有生成" in page
    assert '<details class="type-strategy">' in page and "<summary>通用答题要求（2 条）</summary>" in page
    assert "<strong>通用答题要求</strong>" not in page
    # 折叠不等于删掉：规则内容仍在页面里（打印时由 app.js 展开），导出也不受影响
    assert "答案要分点写。" in page
    assert "details.type-strategy" in (WEB / "static" / "app.js").read_text(encoding="utf-8")
    assert ".type-strategy::details-content" in (WEB / "static" / "style.css").read_text(encoding="utf-8")
