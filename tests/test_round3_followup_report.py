"""第三轮改进 · 第 1 项：考前报告的考点卡片复用总复习的「已复习」勾选。

覆盖：
- 能在当前课程记忆里对上知识点的考点才渲染勾选控件，对不上的旧考点不渲染；
- 勾选后报告页顶部的「已复习 X/N 个考点」跟着变（无脚本时服务端重算，脚本走同一个 JSON 接口）；
- 无脚本提交回到这份报告的同一个考点，而不是课程页。
"""

from __future__ import annotations

import re

from fastapi.testclient import TestClient

from lecture_analyzer.library import Library
from lecture_analyzer.reports import ReportStore

from .test_pipeline_run import _run
from .test_web_analysis import _client


def _seed_report(env, points: list[dict]) -> int:
    result = {"version": 2, "course": "药理学", "generated_at": "2026-12-05T09:00:00", "models": [],
              "warnings": [], "scope": {"lectures": [], "materials": []}, "points": points, "excluded": []}
    with Library(env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(env.course_id)
        return ReportStore(library).add(course, "考前报告", {}, result, ["fake"])


def _csrf(client: TestClient, path: str) -> str:
    return re.search(r'name="csrf"\s+value="([^"]+)"', client.get(path).text).group(1)


def test_report_point_card_has_review_toggle_and_progress_follows_it(m1_env):
    """报告卡片上有勾选控件，勾选后顶部进度跟着变、无脚本回跳到同一考点。"""
    _run(m1_env)
    report_id = _seed_report(m1_env, [
        {"rank": 1, "key": 1, "name": "阿司匹林的剂量分段", "priority": 3, "types": [], "summary_md": "要点"},
    ])
    client = _client(m1_env)
    page = client.get(f"/reports/{report_id}").text
    assert page.count('class="review-toggle no-print"') == 1
    assert 'name="back" value="report"' in page and f'name="report_id" value="{report_id}"' in page
    assert 'name="anchor" value="p-1"' in page
    assert "复习进度：已复习 0/1 个考点" in page and "data-report-progress" in page

    # 无脚本提交：回到这份报告的对应考点（不是课程页）
    csrf = _csrf(client, f"/reports/{report_id}")
    toggled = client.post(
        f"/courses/{m1_env.course_id}/reviewed",
        data={"csrf": csrf, "name": "阿司匹林的剂量分段", "key": "1", "reviewed": "1",
              "back": "report", "report_id": str(report_id), "anchor": "p-1"},
    )
    assert toggled.status_code == 303
    assert toggled.headers["location"] == f"/reports/{report_id}#p-1"
    after = client.get(f"/reports/{report_id}").text
    assert "复习进度：已复习 1/1 个考点" in after
    assert 'aria-pressed="true"' in after and 'data-stale="0"' in after

    # 无刷新勾选走的就是这个 JSON 接口：返回全课进度，脚本据此更新计数
    json_toggled = client.post(
        f"/courses/{m1_env.course_id}/reviewed",
        data={"csrf": csrf, "name": "阿司匹林的剂量分段", "key": "1", "reviewed": "0"},
        headers={"accept": "application/json"},
    )
    assert json_toggled.status_code == 200 and json_toggled.json()["reviewed"] is False
    assert json_toggled.json()["kp_reviewed"] == 0


def test_report_point_without_matching_knowledge_point_has_no_toggle(m1_env):
    """对不上当前课程知识点的旧考点没有可勾的对象：不渲染控件，进度只写总数。"""
    _run(m1_env)
    report_id = _seed_report(m1_env, [
        {"rank": 1, "key": 999, "name": "已删除的知识点", "priority": 2, "types": [], "summary_md": "要点"},
    ])
    page = _client(m1_env).get(f"/reports/{report_id}").text
    assert "review-toggle" not in page
    assert "共 1 个考点" in page and "data-report-progress" in page
