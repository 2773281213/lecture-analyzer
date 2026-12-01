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


def _page(env, monkeypatch, path: str, **patches) -> str:
    """打开总复习页面；patches 替换 views 里的数据来源（review_book / type_review_book）。"""
    for name, value in patches.items():
        monkeypatch.setattr(views, name, value)
    client = TestClient(create_app(env.cfg), base_url=BASE, follow_redirects=False)
    response = client.get(path)
    assert response.status_code == 200
    return response.text


def _ids(page: str) -> list[str]:
    return re.findall(r'\sid="([^"]+)"', page)


def test_partial_missing_chapters_still_show_generate_button_and_chip(m1_env, monkeypatch):
    """以前只要有一章生成过，生成按钮就消失；现在部分章节未生成时仍能生成剩余章节，并标出「未生成」。"""
    chapters = [_chapter("第一章", "ready", [_entry(1, 3)]), _chapter("第二章", "missing", [_entry(2, 2)])]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                 review_book=lambda library, course: chapters)
    assert f'action="/courses/{m1_env.course_id}/review/generate"' in page
    assert "生成剩余 / 更新章节" in page and "还有 1 章未生成：第二章" in page
    assert '<span class="chip state-pending">未生成</span>' in page


def test_all_ready_chapters_show_regenerate_all_button(m1_env, monkeypatch):
    chapters = [_chapter("第一章", "ready", [_entry(1, 3)])]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review",
                 review_book=lambda library, course: chapters)
    assert 'name="all" value="1"' in page and "全部 1 章复习讲义已是最新" in page
    assert "生成剩余 / 更新章节" not in page


def _type_entry(key: int, priority: int) -> TypeEntryView:
    return TypeEntryView(key=key, name=f"知识点{key}", aliases=(), norm_name=f"知识点{key}", priority=priority,
                         answer_md=f"知识点{key}的答题要点", generated=True, reviewed=False, sources=[], quotes=[],
                         examples=[])


def _group(name: str, key: str, entries: list[TypeEntryView], extra: list[TypeEntryView] = ()) -> TypeGroupView:
    return TypeGroupView(question_type=name, type_key=key, plan_row=None, rules=(), strategy_md="先写定义再写要点",
                         entries=entries, extra_entries=list(extra), state="ready", generated_at="", model="")


def test_mode_types_page_unique_ids_recall_and_generic_notice(m1_env, monkeypatch):
    """同一知识点出现在两个题型（以及另一题型的折叠区）时，页面 id 仍唯一；自测遮挡和通用题型提示都在。"""
    book = TypeReviewBook(
        groups=[_group("名词解释", "term", [_type_entry(1, 3)]),
                _group("简答题", "short", [_type_entry(1, 3), _type_entry(2, 2)], extra=[_type_entry(3, 1)])],
        generic=True, classified=2, unclassified_pending=0, single_type_hint=False,
    )
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=types",
                 type_review_book=lambda library, course: book)
    ids = _ids(page)
    assert len(ids) == len(set(ids))
    assert 'id="t-1-k-1"' in page and 'id="t-2-k-1"' in page and 'id="t-2-extra-k-3"' in page
    assert 'id="k-1"' not in page  # 按题型卡片不占用「重点知识点」模式的锚点
    assert page.count('data-kp-key="1"') == 2  # 勾选一处时脚本按它同步所有卡片
    assert '<div class="prose" data-recall>' in page and "知识点1的答题要点" in page
    assert f'href="/courses/{m1_env.course_id}/review#k-1">原知识点</a>' in page
    assert "按通用题型" in page and "其中 2 个知识点由模型自动归类" in page
    assert '<input type="hidden" name="mode" value="types">' in page  # 已复习开关与生成表单都回到按题型模式
