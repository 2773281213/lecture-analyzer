"""第三轮改进 · 第 4 项：总复习的页内筛选（全部｜重点｜未复习）与搜索。

覆盖：
- 范围只有一套控件，都在目录里，考点带档次供页内过滤；
- ?focus=1 仍可作深链入口，这一次只看重点，不改记住的范围；
- 纯前端实现：review.js 换范围、找词，不重新请求。
"""

from __future__ import annotations

import re
from pathlib import Path

from lecture_analyzer.ui_state import load_ui

from .test_pipeline_run import _run
from .test_web_analysis import _client

WEB = Path(__file__).resolve().parents[1] / "src" / "lecture_analyzer" / "web"


def test_review_page_has_single_range_control_with_search(m1_env):
    """范围只有一套控件，都在目录里：全部、会考的、重点、没看过的，加上找一个词；选了以后翻也只在这里面翻。"""
    _run(m1_env)
    client = _client(m1_env)
    page = client.get(f"/courses/{m1_env.course_id}/review").text
    toc = page[page.index('id="toc"'):page.index("</main>")]
    assert page.count('type="search"') == 1 + page.count("data-font-find") and 'id="find"' in toc
    assert 'data-scope="all"' in toc and 'data-scope="unseen"' in toc and 'id="toc-none"' in toc
    assert re.search(r'<article class="leaves[^>]* data-level="\d"', page)  # 每个考点带档次，页内筛选才有依据

    script = (WEB / "static" / "review.js").read_text(encoding="utf-8")
    # 上一个、下一个、数字、翻到底，都只算 walk 这一串
    assert "at = Math.min(walk.length, Math.max(0, to));" in script and "const left = walk.filter((card) => !isSeen(card));" in script
    # 整节都不剩时连标题一起隐藏；一个都没找到时说一句话，不留空白
    assert "rows.every((row) => row.hidden)" in script and "没有找到「" in script


def test_review_focus_deep_link_offers_full_page(m1_env):
    """?focus=1 只管这一次：打开时只看重点，全部内容仍在页面里，点「看全部」就都有，也不改记住的范围。"""
    _run(m1_env)
    client = _client(m1_env)
    page = client.get(f"/courses/{m1_env.course_id}/review?focus=1").text
    full = client.get(f"/courses/{m1_env.course_id}/review?mode=points").text
    assert 'data-mode="points"' in page and 'data-scope="key" data-start=' in page
    assert 'id="widen"' in page and 'data-scope="all"' in page
    assert re.findall(r'data-key="\d+"', page) == re.findall(r'data-key="\d+"', full) != []
    assert not load_ui(m1_env.cfg.data_dir).course(m1_env.course_id).scope
    # 切换视图不再把 ?focus=1 带下去
    assert "review?mode=types&focus=1" not in page and "review?mode=points&focus=1" not in page
