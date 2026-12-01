"""总复习 Web 视图层测试：视图上下文、mode=types 路由与按题型 Markdown 下载。"""

import re
from urllib.parse import quote

from fastapi.testclient import TestClient

from lecture_analyzer.library import Library
from lecture_analyzer.pipeline.review import ChapterView, EntryView
from lecture_analyzer.pipeline.review_types import TypeEntryView, TypeGroupView, TypeReviewBook
from lecture_analyzer.web import create_app
from lecture_analyzer.web import views

BASE = "http://127.0.0.1"


class _FakeJobStore:
    """不碰书库的假任务存储：总复习页只关心 active_jobs 列表。"""

    def __init__(self, library):
        self.library = library

    def active_jobs(self, course):
        return []


def _entry(key: int, priority: int, reviewed: bool = False) -> EntryView:
    return EntryView(
        key=key, name=f"知识点{key}", aliases=(), norm_name=f"知识点{key}", priority=priority,
        summary_md="", generated=False, reviewed=reviewed, sources=[], quotes=[], examples=[],
    )


def _chapter(name: str, state: str, entries: list[EntryView]) -> ChapterView:
    return ChapterView(chapter=name, overview_md="", entries=entries, state=state, generated_at="", model="")


def _course(env):
    with Library(env.cfg.data_dir / "lecture.db") as library:
        return library.course_by_id(env.course_id)


def test_review_view_reports_missing_and_stale_separately(m1_env, monkeypatch):
    """一章已生成、一章未生成时：generated 只看 ready，missing 与 pending_count 分开统计。"""
    course = _course(m1_env)
    chapters = [_chapter("第一章", "ready", [_entry(1, 3)]), _chapter("第二章", "missing", [])]
    monkeypatch.setattr(views, "review_book", lambda library, course: chapters)
    monkeypatch.setattr(views, "JobStore", _FakeJobStore)
    result = views.review_view(None, course, focus=False)
    assert result["generated"] is True
    assert result["ready_count"] == 1
    assert result["missing"] == ["第二章"]
    assert result["stale"] == []
    assert result["pending_count"] == 1


def test_review_view_focus_keeps_priority_2_and_3(m1_env, monkeypatch):
    """「只看重点」两种模式都按 priority >= 2 过滤：保留 3 和 2，排除 1 和 0。"""
    course = _course(m1_env)
    chapters = [_chapter("第一章", "ready", [_entry(1, 3), _entry(2, 2), _entry(3, 1), _entry(4, 0)])]
    monkeypatch.setattr(views, "review_book", lambda library, course: chapters)
    monkeypatch.setattr(views, "JobStore", _FakeJobStore)
    focused = views.review_view(None, course, focus=True)["chapters"][0].entries
    assert [entry.priority for entry in focused] == [3, 2]
    assert [entry.priority for entry in views.review_view(None, course, focus=False)["chapters"][0].entries] == [3, 2, 1, 0]


def test_review_view_mode_types_and_markdown_download(m1_env):
    """mode=types 页面 200、按题型 Markdown 返回 RFC 5987 文件名；无效 mode 回落到 points。"""
    client = TestClient(create_app(m1_env.cfg), base_url=BASE, follow_redirects=False)
    page = client.get(f"/courses/{m1_env.course_id}/review?mode=types")
    assert page.status_code == 200

    markdown = client.get(f"/courses/{m1_env.course_id}/review/markdown?mode=types")
    assert markdown.status_code == 200
    assert f"filename*=UTF-8''{quote('药理学-总复习-按题型.md')}" in markdown.headers["content-disposition"]
    assert "# 药理学 · 总复习（按题型）" in markdown.text

    assert client.get(f"/courses/{m1_env.course_id}/review?mode=foo").status_code == 200
    points = client.get(f"/courses/{m1_env.course_id}/review/markdown?mode=foo")
    assert points.status_code == 200
    assert f"filename*=UTF-8''{quote('药理学-总复习.md')}" in points.headers["content-disposition"]
    assert "# 药理学 · 总复习" in points.text
