"""第三轮改进 · 第 4 项：总复习的页内筛选（全部｜重点｜未复习）与搜索。

覆盖：
- 范围只有一套控件（旧的「全部｜只看重点」服务端链接不再重复出现），卡片带星级供页内过滤；
- ?focus=1 仍可作深链入口，页面落在「重点」并给出同模式的完整页地址；
- 纯前端实现：筛选绑在 app.js，命中折叠区时自动展开、清空筛选后收回。
"""

from __future__ import annotations

from pathlib import Path

from .test_pipeline_run import _run
from .test_web_analysis import _client

WEB = Path(__file__).resolve().parents[1] / "src" / "lecture_analyzer" / "web"


def test_review_page_has_single_range_control_with_search(m1_env):
    """范围只有一套控件：全部｜重点｜未复习 + 搜索框；不再有第二套「只看重点」链接。"""
    _run(m1_env)
    client = _client(m1_env)
    page = client.get(f"/courses/{m1_env.course_id}/review").text
    assert page.count('aria-label="显示范围"') == 1
    assert "data-review-filter" in page
    for scope in ("all", "focus", "unreviewed"):
        assert f'data-review-scope="{scope}"' in page
    assert "data-review-search" in page and "data-review-empty" in page
    assert "只看重点" not in page
    # 卡片带上星级，页内「重点」过滤才有依据
    assert "data-kp-priority" in page

    app_js = (WEB / "static" / "app.js").read_text(encoding="utf-8")
    assert "applyReviewFilter" in app_js and "data-review-search" in app_js
    assert "details.rest-points" in app_js and "dataset.filterOpened" in app_js  # 自动展开后能收回
    # 整块都不剩时隐藏那一章/那个题型，连折叠区一起收起（不留点开是空的框）
    assert "block.hidden = !Array.prototype.some" in app_js
    assert "box.hidden = !hasMatch" in app_js
    assert "details.rest-points[hidden]" in (WEB / "static" / "style.css").read_text(encoding="utf-8")


def test_review_focus_deep_link_offers_full_page(m1_env):
    """?focus=1 只是深链入口：页面落在「重点」，并给出同模式的完整页地址，点「全部」不会困在裁剪视图。"""
    _run(m1_env)
    page = _client(m1_env).get(f"/courses/{m1_env.course_id}/review?focus=1").text
    assert 'data-server-focus="1"' in page
    assert f'data-full-url="/courses/{m1_env.course_id}/review?mode=points"' in page
    assert 'aria-pressed="true" data-review-scope="focus"' in page
    # 模式切换不再把 ?focus=1 带下去（否则用户会被锁在服务端裁剪后的视图里）
    assert "review?mode=types&focus=1" not in page and "review?mode=points&focus=1" not in page
