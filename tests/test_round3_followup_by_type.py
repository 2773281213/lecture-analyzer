"""第三轮改进 · 第 7 项：按题型按「常见设问方式与踩分顺序」组织，和按章拉开差异。

覆盖：按题型的提示词与 `TYPE_FORMAT_GUIDES["short"]` 都写成「练答题」（设问方式 → 踩分顺序），
不再平铺讲义；仍然不单列易错点、不压篇幅。
"""

from __future__ import annotations

from pathlib import Path

from lecture_analyzer.pipeline.review_types import TYPE_FORMAT_GUIDES

PROMPTS = Path(__file__).resolve().parents[1] / "src" / "lecture_analyzer" / "prompts"
WEB = Path(__file__).resolve().parents[1] / "src" / "lecture_analyzer" / "web"


def test_by_type_prompt_separates_practice_from_recitation():
    """按题型强调「常见设问方式与踩分顺序」（练答题），与按章的「背知识」拉开差异，且不写回易错点。"""
    by_type = (PROMPTS / "review_by_type.md").read_text(encoding="utf-8")
    assert "先按本题型常见设问方式与踩分顺序组织" in by_type
    assert "可附 1 句常见问法提示" in by_type and "不要平铺讲义" in by_type
    assert "练答题" in by_type and "不是背知识" in by_type
    assert "不要单列「易错点」" in by_type
    assert "不要刻意压缩字数" in by_type  # 篇幅没被压回去


def test_short_type_guide_organizes_by_question_forms_and_scoring_order():
    """简答题的题型格式说明改成按设问方式与踩分顺序组织，可附 1 句常见问法，仍不设篇幅上限。"""
    short = TYPE_FORMAT_GUIDES["short"]
    assert "常见设问方式与踩分顺序" in short
    assert "常见问法" in short
    assert "二级小点" in short and "不要单列「易错点」" in short
    assert "不设条数和字数上限" in short
    assert "≤" not in short
    # 页面上「按题型 = 本题型的答题内容」这句说明仍在
    assert "本题型的答题内容" in (WEB / "templates" / "review.html").read_text(encoding="utf-8")
