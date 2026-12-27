"""复习页：档次、大章分组、按题型一页放全、老师原话、合成的大题、打开时先看哪个视图。"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from lecture_analyzer.library import Library
from lecture_analyzer.pipeline.review import EntryView, render_review_markdown, study_level, will_be_tested
from lecture_analyzer.pipeline.review_types import TypeEntryView
from lecture_analyzer.web import review_page
from tests.test_web import _processed_client


def _entry(key: int, priority: int, **extra) -> EntryView:
    return EntryView(key=key, name=extra.pop("name", f"知识点{key}"), aliases=(), norm_name=f"知识点{key}",
                     priority=priority, summary_md="要点", generated=False, reviewed=False, sources=[],
                     quotes=extra.pop("quotes", []), examples=[], **extra)


def _hint(strength: int = 3, **extra) -> dict:
    return {"label": "考试提示", "type": "exam_hint", "strength": strength, "quote": "这个一定考", "meaning": "",
            "seq": 1, "lecture_id": 1, "t": 61_000, **extra}


@pytest.fixture
def client(m1_env):
    return _processed_client(m1_env)


@pytest.mark.parametrize(("priority", "said", "in_review", "level"), [
    (3, True, False, 4), (3, False, False, 3), (1, False, True, 2), (3, False, True, 3), (1, False, False, 1),
    (0, True, True, 0),  # 老师说不考的，复习课提到也不往上提
])
def test_level_puts_told_first_and_lifts_review_lectures(priority, said, in_review, level):
    assert study_level(priority, said, in_review) == level


def test_talk_about_exam_arrangements_and_unchecked_quotes_are_not_told():
    assert will_be_tested("exam_hint", 3, "垂直感染") and not will_be_tested("exam_hint", 3, "课程考核与整体框架")
    assert _entry(1, 3, quotes=[_hint()]).level == 4
    assert _entry(1, 3, quotes=[_hint(unchecked=True)]).level == 3
    assert _entry(1, 3, quotes=[_hint()], name="考试安排").level == 3


def test_export_marks_told_points_with_the_quote_only_for_them():
    from lecture_analyzer.pipeline.review import ChapterView
    chapter = ChapterView("第一章", "", [_entry(1, 3, quotes=[_hint()]), _entry(2, 3, quotes=[_hint(2)])], "missing", "", "")

    class _Course:
        name = "病毒学"

    text = render_review_markdown(_Course(), [chapter])
    assert "### 知识点1 【老师说会考】" in text and "### 知识点2 ★★★" in text
    assert text.count("课内原文：「这个一定考」（第1讲 01:01）") == 1


@pytest.mark.parametrize(("args", "mode"), [
    (("", "", False), ""), (("points", "", False), "points"), (("ai", "", False), "ai"),
    (("", "论述题", False), "types"), (("", "", True), "points"), (("foo", "", False), "points"),
])
def test_the_address_decides_only_when_it_says_so(args, mode):
    """地址里没写看哪种排法时返回空，由上次用的那种定（points.pick_view）。"""
    assert review_page.pick_mode(*args) == mode


def test_points_page_starts_at_stressed_and_keeps_everything_on_the_page(client, m1_env):
    page = client.get(f"/courses/{m1_env.course_id}/review").text
    assert 'data-mode="points"' in page and 'id="k-1"' in page
    assert 'data-scope="key"' in page.split('id="main"')[1].split(">", 1)[0]  # 默认只看重点和强调过的
    shown = re.sub(r'<div class="finish".*?</div></div>|<dialog.*?</dialog>', "", page.split('id="main"')[1], flags=re.S)
    assert shown.count('class="btn go"') == 1  # 弹框和翻到底那一页以外，一屏只有一个实心按钮
    for word in ("课程记忆", "上架", "渠道", "harness", "交接包"):
        assert word not in re.sub(r"<script.*?</script>", "", page, flags=re.S)


def test_merged_question_carries_every_member(m1_env):
    entry = TypeEntryView(key=1, name="大题", aliases=(), norm_name="大题", priority=2, answer_md="", generated=False,
                          reviewed=False, sources=[], quotes=[], examples=[], members=("甲", "乙"), keys=(1, 5))
    assert review_page.Item(entry, 1, "t-1-k-1").keys == (1, 5)
    assert review_page.Item(_entry(3, 1), 1, "k-3").keys == (3,)


def test_unchecked_quotes_are_listed_but_do_not_count(client, m1_env):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        library.conn.execute("UPDATE signal SET valid = 0")
        library.conn.commit()
        view = review_page.review_view(library, course)
    items = [item for section in view["sections"] for item in section.items]
    assert any(item.unchecked for item in items) and all(q["unchecked"] for item in items for q in item.unchecked)
    assert view["counts"][4] == 0


def test_move_goes_back_next_to_where_it_was(client, m1_env):
    page = client.get(f"/courses/{m1_env.course_id}/review?mode=types").text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    url = f"/courses/{m1_env.course_id}/review/move"
    good = client.post(url, data={"csrf": csrf, "kp": "1", "to": "", "type": "简答题", "anchor": "k-2"})
    bad = client.post(url, data={"csrf": csrf, "kp": "1", "to": "", "type": "简答题", "anchor": "x\"y"})
    assert good.headers["location"].endswith("#k-2") and "#" not in bad.headers["location"]


def test_actions_on_the_chapter_view_come_back_to_it(client, m1_env, monkeypatch):
    """有 AI 整理成品的课不写 mode 会打开成品页：在「按章节」里写讲义、删讲义，都要回到「按章节」。"""
    course = f"/courses/{m1_env.course_id}"
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get(f"{course}/review?mode=points").text).group(1)
    monkeypatch.setattr(client.app.state.jobs, "submit", lambda job_id: None)
    for action, data in (("delete", {}), ("delete", {"chapter": "药理学总论"}), ("generate", {})):
        response = client.post(f"{course}/review/{action}", data={"csrf": csrf, "mode": "points", **data},
                               follow_redirects=False)
        assert response.headers["location"].startswith(f"{course}/review?mode=points"), action


def test_nothing_is_ticked_when_no_point_is_shown():
    """翻到底、换了范围以后没有正在看的考点：X、O、空格都不起作用；范围一换，先停在看得见的那一个（真浏览器里走过）。"""
    script = (Path(review_page.__file__).with_name("static") / "review.js").read_text(encoding="utf-8")
    keys = script[script.index("document.addEventListener(\"keydown\""):]
    assert keys.index("else if (!walk[at]) return;") < keys.index('key === "x"') < keys.index('key === "o") hearQuote()')
    assert "at = here >= 0 ? here : Math.max(0, walk.findIndex((card) => !isSeen(card)));" in script


def test_a_failed_job_is_not_announced_as_written():
    script = (Path(review_page.__file__).with_name("static") / "review.js").read_text(encoding="utf-8")
    assert 'failed: "没有写成"' in script and 'bad ? ENDINGS[bad.state] : "写完了"' in script


@pytest.mark.parametrize(("params", "title"), [
    ({}, "正在写讲义"), ({"mode": "types"}, "正在写按题型的答案"),
    ({"mode": "types", "classify_only": True}, "正在分题型"),
])
def test_running_job_says_what_it_is_doing(client, m1_env, params, title):
    from lecture_analyzer.jobs import JobStore

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        JobStore(library).add(course, "review", params)
        view = review_page.review_view(library, course)
        assert review_page.doing(view) == title
        assert review_page.review_offer(course, view, ()) is None  # 正在写的时候不劝更新
    page = client.get(f"/courses/{m1_env.course_id}/review?mode=points").text
    assert f"<b>{title}，不用等它。</b>" in page and "data-writing=" in page
