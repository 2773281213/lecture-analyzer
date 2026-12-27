"""界面外壳和主题：Cookie 里的界面偏好、每一页同一条顶栏、六种主题。"""

import re
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from lecture_analyzer.library import Library
from lecture_analyzer.pipeline.integrate import match_signal_note
from lecture_analyzer.pipeline.run import LectureRunner
from lecture_analyzer.schemas import LectureNotes, Signal
from lecture_analyzer.web import create_app
from lecture_analyzer.web.themes import THEMES, ui_prefs

BASE = "http://127.0.0.1"


def _processed_client(env) -> TestClient:
    """先处理完这一讲（假转写、假模型），再给一个带界面的客户端。"""
    with Library(env.cfg.data_dir / "lecture.db") as library:
        LectureRunner(env.cfg, library, library.lecture_by_id(env.lecture_id), report=lambda _: None).run()
    return TestClient(create_app(env.cfg), base_url=BASE, follow_redirects=False)


def _request(**cookies: str) -> SimpleNamespace:
    """界面偏好只读 request.cookies，用这个假请求就够了。"""
    return SimpleNamespace(cookies=dict(cookies))


def _signal(name: str) -> Signal:
    """一条考点信号，只有知识点名称和匹配结果有关。"""
    return Signal(type="exam_hint", knowledge_point=name, strength=2, quote="原话", segment_ids=[1], slide_pages=[])


def _html_tag(page: str) -> str:
    """<html ...> 开始标签：主题、跟随系统深色、毛玻璃这些开关都在它上面。"""
    start = page.index("<html")
    return page[start:page.index(">", start) + 1]


def test_ui_prefs_defaults_when_no_cookie():
    """没有任何 Cookie 时：跟着 Windows 换，晚上用夜读，白天用素白。"""
    prefs = ui_prefs(_request())
    assert prefs["follow"] is True and (prefs["night"], prefs["day"]) == ("night", "mono")
    assert (prefs["theme"], prefs["tone"]) == ("night", "dark")


@pytest.mark.parametrize(("old", "night", "day"), [
    ("paper", "night", "paper"), ("fluent", "night", "fluent"), ("mono", "night", "mono"),
    ("night", "night", "mono"), ("academy", "academy", "mono"), ("aurora", "aurora", "mono"), ("neon", "night", "mono")])
def test_old_choice_is_carried_over(old, night, day):
    """以前只记一套（lec_theme）：是晚上用的就接到晚上，是白天用的就接到白天，另一边用默认；不认识的当没选过。"""
    prefs = ui_prefs(_request(lec_theme=old))
    assert (prefs["night"], prefs["day"]) == (night, day)
    # 以前关掉了跟随的，照旧停在选的那一套
    fixed = ui_prefs(_request(lec_theme=old, lec_autodark="0"))
    assert fixed["theme"] == (old if old != "neon" else "night") and fixed["follow"] is (old == "neon")
    assert fixed["tone"] == ("dark" if fixed["theme"] in ("night", "academy", "aurora") else "light")


def test_night_and_day_are_remembered_separately():
    prefs = ui_prefs(_request(lec_theme="paper", lec_night="aurora", lec_day="fluent"))
    assert (prefs["night"], prefs["day"]) == ("aurora", "fluent")
    crossed = ui_prefs(_request(lec_night="paper", lec_day="night"))  # 放错了边的不认
    assert (crossed["night"], crossed["day"]) == ("night", "mono")


def test_ui_prefs_zero_cookies_turn_switches_off():
    """lec_autodark 写 "0" 就是不跟着 Windows 换。"""
    assert ui_prefs(_request(lec_theme="paper", lec_autodark="0"))["follow"] is False


def test_shell_renders_theme_from_cookie(m1_env):
    """配色在服务端就渲染在 <html> 上（打开页面不会先闪一下默认配色），不认识的值回落到默认。"""
    client = _processed_client(m1_env)
    client.cookies.set("lec_autodark", "0")
    client.cookies.set("lec_theme", "paper")
    assert 'data-theme="paper" data-tone="light"' in _html_tag(client.get("/").text)
    client.cookies.set("lec_theme", "neon")  # 不认识的主题
    assert 'data-theme="night" data-tone="dark"' in _html_tag(client.get("/").text)


def test_shell_follows_windows_by_default_and_can_turn_it_off(m1_env):
    """默认跟着 Windows 换（有 data-follow，两套都写在标签上，页面开头的脚本当场挑），lec_autodark=0 时没有。"""
    client = _processed_client(m1_env)
    client.cookies.set("lec_theme", "paper")
    page = client.get("/").text
    assert " data-follow" in _html_tag(page) and 'data-night="night" data-day="paper"' in _html_tag(page)
    assert page.index("lecApplyTheme") < page.index("<link rel=\"stylesheet\"")  # 样式表之前就定好，不会闪
    client.cookies.set("lec_autodark", "0")
    assert " data-follow" not in _html_tag(client.get("/").text)





def test_looks_lists_every_theme_and_marks_one_for_night_and_one_for_day(m1_env):
    """外观里晚上三种、白天三种，各亮着一种；换字体、字号也在这里。"""
    page = _processed_client(m1_env).get("/").text
    looks = page.split('id="flap-looks"', 1)[1].split("</dialog>", 1)[0]
    for theme in THEMES:
        kind = "night" if theme["dark"] else "day"
        assert f'data-set-theme="{theme["id"]}" data-kind="{kind}"' in looks
    assert re.findall(r'data-set-theme="(\w+)" data-kind="\w+" aria-pressed="true"', looks) == ["night", "mono"]
    assert looks.count("data-set-size=") == 6 and looks.count("data-font-target=") == 2 and 'data-pref="follow" checked' in looks


def test_main_pages_all_render_inside_the_shell(m1_env):
    """课内每一页左边是书脊，课外每一页上面有「书架」，都能打开外观；以前的顶栏、侧栏不在了；出错页也不能报 500。"""
    client = _processed_client(m1_env)
    course_id, lecture_id = m1_env.course_id, m1_env.lecture_id
    urls = [
        "/",
        f"/courses/{course_id}",
        f"/lectures/{lecture_id}",
        f"/courses/{course_id}/review",
        f"/courses/{course_id}/qa",
        f"/courses/{course_id}/settings",
        "/courses/new",
        "/jobs",
        "/settings",
    ]
    for url in urls:
        page = client.get(url)
        assert page.status_code == 200, url
        inside = f"/{course_id}" in url or "/lectures/" in url
        assert page.text.count('<nav class="spine"') == inside and page.text.count('id="flap-more"') == inside, url
        assert page.text.count('class="bare-top"') == (not inside and url != "/"), url
        assert page.text.count('id="flap-looks"') == 1 and page.text.count('id="main"') == 1, url
        assert '<header class="bar">' not in page.text and 'class="rail' not in page.text, url
    missing = client.get("/courses/999")
    assert missing.status_code == 404 and 'class="bare-top"' in missing.text


def test_course_page_lists_one_row_per_lecture(m1_env):
    """课程页：每讲一行，点标题进那一讲；都好的不出声，没有提示条也没有「正在做第几步」。"""
    page = _processed_client(m1_env).get(f"/courses/{m1_env.course_id}").text
    assert page.count('<li id="lec-') == 1
    row = page[page.index(f'id="lec-{m1_env.lecture_id}"'):page.index("</li>", page.index(f'id="lec-{m1_env.lecture_id}"'))]
    assert 'data-state="ok"' in row and f'<a href="/lectures/{m1_env.lecture_id}">' in row
    assert 'class="state' not in row and "strip-note" not in page[page.index('data-live="todo"'):page.index('data-live="lecs"')]


def test_lecture_page_has_timeline_transcript_and_toc(m1_env):
    """一节课：底下播放条、一格一格的考点，老师的话和「跟着走」；左边是小标题和上一讲、下一讲。"""
    page = _processed_client(m1_env).get(f"/lectures/{m1_env.lecture_id}").text
    assert 'id="timeline"' in page and "data-total=" in page
    assert 'class="band" data-kp="1"' in page
    assert 'id="transcript"' in page and 'id="follow-playback"' in page
    assert 'href="#kp-1"' in page
    assert '<p class="note">第 3 讲' in page
    turn = page.split('<div class="turn">', 1)[1].split("</div>", 1)[0]
    assert "上一讲" not in turn and "下一讲" not in turn and "管理这一讲" in turn  # 只有一讲：前后都没有


def test_settings_page_previews_every_theme(m1_env):
    """外观只在抽屉里改，六种主题都在；设置页的「外观」一类打开那个抽屉。"""
    page = _processed_client(m1_env).get("/settings").text
    assert 'id="appearance"' in page
    assert page.count('data-set-theme="') == len(THEMES) and 'data-dialog="flap-looks"' in page.split('id="appearance"', 1)[1]


def test_pages_have_no_side_column_whatever_the_old_cookie_says(m1_env):
    """新底座没有侧栏：旧版记下的 lec_side 不再有作用，也不会留下空出来的一栏。"""
    client = _processed_client(m1_env)
    page = f"/courses/{m1_env.course_id}/qa"
    before = client.get(page).text
    client.cookies.set("lec_side", "0")
    assert client.get(page).text == before
    assert "side-toggle" not in before


def test_quotes_come_before_the_notes_text(m1_env):
    """最上面是收着的大纲；每个知识点先是老师原话，再是笔记正文（夹具的整合结果把所有信号都归到第 1 个知识点）。"""
    page = _processed_client(m1_env).get(f"/lectures/{m1_env.lecture_id}").text
    note = page.split('id="kp-1"', 1)[1].split("</article>", 1)[0]
    assert page.index('id="outline"') > page.index('id="kp-1"')
    assert note.count('<div class="quote">') == 2 and note.rindex('<div class="quote">') < note.index('<div class="prose">')


def test_match_signal_note_by_name():
    """信号写的知识点名称按名称匹配到本讲第几个知识点：完全相同、略有出入都能对上，毫不相干返回 None。"""
    notes = LectureNotes.model_validate({
        "title": "药理学",
        "outline": ["阿司匹林的剂量分段", "受体激动药"],
        "knowledge_points": [
            {"name": "阿司匹林的剂量分段", "summary_md": "小于 75 mg 抗血凝", "slide_pages": [], "segment_ids": [3],
             "minutes": 1.5},
            {"name": "受体激动药", "summary_md": "剂量与效应", "slide_pages": [], "segment_ids": [1], "minutes": 2},
        ],
        "examples": [],
        "homework": [],
        "signals": [],
    })
    assert match_signal_note(_signal("受体激动药"), notes) == 2
    assert match_signal_note(_signal("受体激动药有哪些"), notes) == 2
    assert match_signal_note(_signal("病毒命名与分类"), notes) is None


def test_signal_priority_levels():
    """单条信号的重要程度和知识点的星级同一套标准：提示考试、考试范围、强度 3 的强调是 3，
    强调、易错是 2，说不考是 0，其余（推导、回顾、例题等）是 1。"""
    from lecture_analyzer.pipeline.review import signal_priority

    assert signal_priority("exam_hint", 3) == 3
    assert signal_priority("exam_hint", 1) == 3
    assert signal_priority("scope_include", 2) == 3
    assert signal_priority("emphasis", 3) == 3
    assert signal_priority("emphasis", 2) == 2
    assert signal_priority("emphasis", 1) == 2
    assert signal_priority("common_mistake", 1) == 2
    assert signal_priority("scope_exclude", 3) == 0
    assert signal_priority("worked_example", 2) == 1
    assert signal_priority("recap", 1) == 1
    assert signal_priority("derivation", 3) == 1


def test_lecture_page_shows_only_key_signals_and_examples(m1_env, monkeypatch):
    """一讲页只列老师强调过、说到考试的话和例题：一般的不列，只在处理记录里提一句还有几条。"""
    from dataclasses import replace

    client = _processed_client(m1_env)
    page = client.get(f"/lectures/{m1_env.lecture_id}").text
    # 夹具的两条信号（提示考试强度 3、强调强度 1）都是重点：都列出来，没有隐藏的条数
    assert page.count('<div class="quote">') == 2 and "没有列在笔记里" not in page

    # 再补一条回顾信号和一条例题信号：回顾的不显示，例题的照常显示
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        original = library.signals(m1_env.lecture_id)
    recap_quote, example_quote = "回顾一下上节课讲的内容", "比如这道题：求半衰期"
    recap = replace(original[0], signal=original[0].signal.model_copy(
        update={"type": "recap", "quote": recap_quote}))
    example = replace(original[0], signal=original[0].signal.model_copy(
        update={"type": "worked_example", "quote": example_quote}))
    stored_signals = Library.signals

    def with_extra(self, lecture_id: int):
        found = stored_signals(self, lecture_id)
        return found + [recap, example] if lecture_id == m1_env.lecture_id else found

    monkeypatch.setattr(Library, "signals", with_extra)
    page = client.get(f"/lectures/{m1_env.lecture_id}").text
    assert "这类一般的话有 1 条，没有列在笔记里" in page  # 只有回顾这一条没显示
    assert example_quote in page and page.count('<div class="quote">') == 3  # 两条重点 + 一条例题
    assert recap_quote not in page  # 回顾那条哪儿都不显示
