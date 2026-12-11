"""第三轮改进 · 第 6 项：详细版提示词的节奏规则（软约束）。

覆盖：按章与按题型的提示词都补了「每条只讲一个子维度、尽量 1–3 句讲透、超过 3 句就拆」的节奏规则，
并且没有把字数硬上限写回去（原来的「写全写透、不设条数」基调不变）。
"""

from __future__ import annotations

from pathlib import Path

PROMPTS = Path(__file__).resolve().parents[1] / "src" / "lecture_analyzer" / "prompts"


def test_review_prompts_add_rhythm_rule_without_hard_limits():
    """节奏规则是分段建议：两条提示词都写清「超过 3 句怎么拆」，且不出现字数硬上限。"""
    chapter = (PROMPTS / "review.md").read_text(encoding="utf-8")
    by_type = (PROMPTS / "review_by_type.md").read_text(encoding="utf-8")
    assert "每条要点只讲一个子维度" in chapter
    assert "每条只讲一个子维度" in by_type
    for text in (chapter, by_type):
        assert "1–3 句讲透" in text
        assert "超过 3 句" in text and "拆成下一条或二级小点" in text
    assert "这是分段节奏，不是字数上限" in chapter
    for limit in ("≤45 字", "260 字", "不超过 170 字"):
        assert limit not in chapter and limit not in by_type
    # 写全写透的基调不变，节奏规则不能变成压缩指令
    assert "★★★/★★ 按得分点写全写透" in by_type
    assert "不设条数和字数上限，把得分点写全写透" in chapter
