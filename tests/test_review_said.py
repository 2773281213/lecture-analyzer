"""老师的话、印在纸上的颜色、一节课的打印：点得到、听得到、印得清。"""

from __future__ import annotations

import re

from fastapi.testclient import TestClient

from lecture_analyzer.library import Library
from lecture_analyzer.web import create_app

from .conftest import REPO_ROOT, dialog
from .test_pipeline_run import _run

STATIC = REPO_ROOT / "src" / "lecture_analyzer" / "web" / "static"


def _client(env):
    return TestClient(create_app(env.cfg), base_url="http://127.0.0.1", follow_redirects=False)


def test_hearing_a_sentence_takes_one_click_when_the_recording_is_here(m1_env):
    """录音在本机：老师的话下面直接有「看原话」「听这一句」两样；录音不在了，只剩「看原话」。"""
    _run(m1_env)
    client = _client(m1_env)
    url = f"/courses/{m1_env.course_id}/review?mode=points"
    page = client.get(url).text
    rows = re.findall(r'<div class="ask">(.*?)</div>', page, re.S)
    assert rows and all(row.count("data-quote") == 1 and row.count("data-play>听这一句</button>") == 1 for row in rows)
    assert page.count("听这一句") == len(rows)  # 点开以后不再写第二遍
    assert "<button" not in re.search(r'<button type="button" class="q".*?</button>', page, re.S)[0][10:]  # 按钮里不套按钮

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        for lecture in library.lectures(library.course_by_id(m1_env.course_id)):
            library.conn.execute("UPDATE lecture_part SET media_path = ? WHERE lecture_id = ?", ("Z:/不在了.mp3", lecture.id))
        library.conn.commit()
    gone = client.get(url).text
    assert "听这一句" not in gone and 'class="ask">' in gone and "<u>看" in gone


def test_lecture_page_prints_in_two_clicks(m1_env):
    """「管理这一讲」旁边直接有「打印」，打开的是同一个小窗；没有笔记时不露面。"""
    client = _client(m1_env)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        lecture = library.lectures(library.course_by_id(m1_env.course_id))[0].id
    side = lambda page: page.split('<div class="turn">', 1)[1].split("</div>", 1)[0]  # noqa: E731
    assert "打印" not in side(client.get(f"/lectures/{lecture}").text)
    _run(m1_env)
    page = client.get(f"/lectures/{lecture}").text
    assert "管理这一讲" in side(page) and 'data-dialog="export"' in side(page) and "存成 Word" in dialog(page, "export")


def test_paper_is_black_on_white_even_from_a_dark_window():
    """深色下直接打印：圆点不用封面的浅颜色，画线用深一点的黄；一节的大标题不孤零零留在页底。"""
    shell = (STATIC / "shell.css").read_text(encoding="utf-8")
    paper = shell[shell.rindex("@media print"):]
    assert "[data-cover] { --go: #222222;" in paper and "--mark-line: #d4a000" in paper
    review = (STATIC / "review.css").read_text(encoding="utf-8")
    assert ".part-head h2, .part-head h3 { break-after: avoid; }" in review[review.index("@media print"):]


def test_an_empty_course_says_so_once(m1_env):
    """一讲都没有的课：腰带上写了「还没有录音」，搁板上不再写一遍。"""
    _run(m1_env)
    client = _client(m1_env)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        old = library.course_by_id(m1_env.course_id)
        library.add_course("空的课", old.settings)
    home = client.get("/").text
    small = home[home.index('data-filter="空的课'):].split("</p>", 1)[0]
    assert small.count("还没有录音") == 1
