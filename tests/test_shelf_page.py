"""首页（谁最大、写的个数、停下来和正在做的怎么说）、书脊和「更多」、考试日期、听原话的数据。"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lecture_analyzer.asr.base import Segment
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.exam_plans import ExamPlanStore
from lecture_analyzer.jobs import Job
from lecture_analyzer.knowledge import HistorySignal, KnowledgePoint, KPAppearance
from lecture_analyzer.library import Library, LibraryError
from lecture_analyzer.pipeline.exam_dates import told_exam_dates
from lecture_analyzer.pipeline.review import will_be_tested
from lecture_analyzer.ui_state import CourseState, load_ui, save_place
from lecture_analyzer.user_marks import exam_date, set_exam_date
from lecture_analyzer.web import create_app, points, shelf_page, spine
from lecture_analyzer.web.chapters import chapter_groups, deck_title
from lecture_analyzer.web.points import course_points, reading
from lecture_analyzer.web.review_page import review_view

from .test_web_ui import _processed_client

TODAY = date(2026, 12, 23)


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(spine, "today", lambda: TODAY)
    monkeypatch.setattr(shelf_page, "today", lambda: TODAY)


def _library(env) -> Library:
    return Library(env.cfg.data_dir / "lecture.db")


def _client(env) -> TestClient:
    return TestClient(create_app(env.cfg), base_url="http://127.0.0.1", follow_redirects=False)


def _post(client, url, **fields):
    return client.post(url, data={"csrf": client.app.state.csrf_token, **fields})


def _set_exam(env, days: int | None, course_id: int | None = None) -> None:
    with _library(env) as library:
        set_exam_date(library, course_id or env.course_id, None if days is None else TODAY + timedelta(days=days))


def _main(page: str) -> str:
    return page[page.index("<main"):page.index("</main>")]


# ---------- 首页 ----------


def _big(page: str) -> str:
    """最大那本：从它开始到其他课之前。"""
    main = _main(page)
    return main[main.index('class="stand first'):].split('<div class="rest', 1)[0]


def _solid(page: str) -> list[str]:
    return re.findall(r'<(?:a|button) class="btn go"[^>]*>(.+?)</', _main(page))


def test_only_course_is_the_big_one_and_opens_at_the_next_point(m1_env):
    page = _processed_client(m1_env).get("/").text
    big = _big(page)
    url = f"/courses/{m1_env.course_id}/review?mode=points&amp;keep=1#k-1"  # keep：接着看是当真看，不是临时看一眼
    assert "从这个开始，一共 1 个重点" in big and "阿司匹林的剂量分段" in big
    assert big.split('class="say"', 1)[0].count(f'href="{url}"') == 2  # 封面和实心按钮去同一个地方
    assert _solid(page) == ["开始看"] and "哪天考试？填一下" in big and 'data-dialog="exam-day"' in big
    assert 'class="rest' not in page


def test_numbers_are_the_ones_on_the_review_page(m1_env):
    """首页写的个数、看过几个，就是点进去那种排法、那个范围的个数；翻的先后也一样。"""
    client = _processed_client(m1_env)
    with _library(m1_env) as library:
        course = library.course_by_id(m1_env.course_id)
        for mode in ("points", "types"):
            view = review_view(library, course, mode=mode)
            items = [item for section in view["sections"] for item in section.items]
            points = course_points(library, course, mode)
            assert [p.anchor for p in points] == [item.anchor for item in items] and (items or mode == "types")
            assert [p.level for p in points] == [item.entry.level for item in items]
    _post(client, f"/courses/{m1_env.course_id}/reviewed", name="阿司匹林的剂量分段", key="1", reviewed="1")
    big = _big(client.get("/").text)
    assert "1 个重点都看过了" in big and "再看一遍" in big and '<i class="on"></i>' in big


def test_next_point_follows_where_the_user_left_off(m1_env, monkeypatch):
    from lecture_analyzer.web import points
    rows = [points.Point(f"k-{n}", f"k-{n}", f"考点{n}", "1" if n < 4 else "2", level, n == 2)
            for n, level in enumerate((4, 2, 3, 1, 0, 2), start=1)]
    monkeypatch.setattr(points, "course_points", lambda *args: rows)
    with _library(m1_env) as library:
        course = library.course_by_id(m1_env.course_id)

        def read(at: str = "", scope: str = "", view: str = "points"):
            return reading(library, course, CourseState(view, {view: at} if at else {}, {view: scope} if scope else {}))

        found = read()
        assert ([p.id for p in found.points], found.scope) == (["k-1", "k-2", "k-3", "k-6"], "key")  # 按章节默认只看重点和强调过的
        assert found.total == 4 and found.seen == 1 and found.last is None and found.next.id == "k-1"
        assert read("k-3").next.id == "k-3" and read("k-3").last.id == "k-3"  # 上次那个还没看完，接着看它
        assert read("k-2").next.id == "k-3"  # 看完了，往后找
        assert [p.id for p in read(scope="all").points] == ["k-1", "k-2", "k-3", "k-4", "k-6"]  # 老师说不考的不放
        assert [p.id for p in read(scope="exam").points] == ["k-1"]
        assert read(view="types").scope == "all"


@pytest.mark.parametrize(("days", "note"), [(0, "今天考试"), (1, "明天考试"), (2, "后天考试"), (7, "7 天后考试"), (8, ""), (-1, "")])
def test_slip_of_paper_only_when_the_exam_is_near(m1_env, days, note):
    client = _processed_client(m1_env)
    _set_exam(m1_env, days)
    big = _big(client.get("/").text)
    assert re.findall(r'class="tab-note">(.+?)<', big) == ([note] if note else [])
    day = TODAY + timedelta(days=days)
    assert (f"{day.month} 月 {day.day} 日考试" in big) == (days >= 0)
    assert ("老师说会考的有 1 个没看" in big) == (days >= 0)


def test_teacher_quote_is_shown_only_when_the_next_point_has_one(m1_env):
    client = _processed_client(m1_env)
    with _library(m1_env) as library:
        signal = next(s.signal for s in library.signals(m1_env.lecture_id) if s.signal.type == "exam_hint")
    say = _tag(client.get("/").text, r'<a class="say".*?</a>')
    assert (signal.meaning or signal.quote) in say and "药理学老师，第 3 讲上说的" in say and "#k-1" in say
    _post(client, f"/courses/{m1_env.course_id}/reviewed", name="阿司匹林的剂量分段", key="1", reviewed="1")
    assert 'class="say"' not in client.get("/").text  # 没有下一个，就空着，不拿别的来凑


def test_exam_points_left_are_listed_when_the_next_one_has_no_quote(m1_env, monkeypatch):
    """下一个没有老师的话时，右上角说会考的还剩几个；个数和看重点「老师说会考的」那个范围里数出来的一样。"""
    client = _processed_client(m1_env)
    rows = [points.Point(f"k-{n}", f"k-{n}", f"考点{n}", "1", level, n == 3) for n, level in enumerate((2, 4, 4, 4, 1, 4, 4), start=1)]
    monkeypatch.setattr(points, "course_points", lambda *args: rows)
    page = client.get("/").text
    say = _tag(page, r'<a class="say left".*?</a>')
    assert f'href="/courses/{m1_env.course_id}/review?mode=points&amp;scope=exam"' in say.replace("&scope", "&amp;scope")
    assert '<span class="hl">老师说会考的</span>，还有 4 个没看' in say and say.count('class="hl"') == 1  # 只涂这几个字，名字不涂
    assert re.findall(r"<li>(.+?)</li>", say) == ["考点2", "考点4", "考点6"]  # 最多三个
    with _library(m1_env) as library:
        course = library.course_by_id(m1_env.course_id)
        inside = reading(library, course, CourseState("points", {}, {"points": "exam"}))
    assert inside.total - inside.seen == 4
    # 一个都没有、都看过了，才空着
    rows[:] = [points.Point(p.id, p.anchor, p.name, p.section, p.level, p.level == 4) for p in rows]
    assert 'class="say' not in client.get("/").text


def test_review_link_can_ask_for_one_range_without_changing_the_choice(m1_env):
    client = _processed_client(m1_env)
    save_place(m1_env.cfg.data_dir, m1_env.course_id, view="points", scope="all")
    url = f"/courses/{m1_env.course_id}/review"
    assert 'data-scope="exam"' in _main(client.get(f"{url}?mode=points&scope=exam").text)[:600]
    assert load_ui(m1_env.cfg.data_dir).course(m1_env.course_id).scope == {"points": "all"}
    assert 'data-scope="all"' in _main(client.get(f"{url}?mode=points&scope=乱写的").text)[:600]


def test_who_is_the_big_one(m1_env):
    """停下来等人的 → 考试最近的 → 上次看的 → 最近有动静的。"""
    client = _processed_client(m1_env)
    ids = _add_courses(m1_env, "乙", "丙")

    def big() -> str:
        return re.search(r"/courses/(\d+)/exam-date", client.get("/").text)[1]

    data_dir = m1_env.cfg.data_dir
    assert big() == str(m1_env.course_id)
    save_place(data_dir, ids["乙"], view="points")
    assert big() == str(ids["乙"])
    _set_exam(m1_env, 30, ids["丙"])
    assert big() == str(ids["丙"])
    with _library(m1_env) as library:
        library.conn.execute(
            "INSERT INTO job (course_id, kind, params, state, progress, error, created_at, updated_at)"
            " VALUES (?, 'import_material', '{}', 'failed', '', 'ConnectError: 连不上', '1', '2')", (m1_env.course_id,))
        library.conn.commit()
    page = client.get("/").text
    assert big() == str(m1_env.course_id) and "stand first waits" in page and len(_solid(page)) == 1
    assert "先看做好的" in page and "先不管它" in page and 'name="back" value="shelf"' in page and 'class="say"' not in page
    token = re.search(r'name="token" value="(stop:[^"]+)"', page)[1]
    assert _post(client, "/ui/later", token=token).headers["location"] == "/"
    page = client.get("/").text
    assert big() == str(ids["丙"]) and "点开看看怎么办" in page  # 小书上仍说停下了
    with _library(m1_env) as library:  # 接着做以后又停下，是另一次，要再说
        library.conn.execute("UPDATE job SET updated_at = '3'")
        library.conn.commit()
    assert big() == str(m1_env.course_id)


def test_work_in_progress_is_told_without_a_button(m1_env):
    client = _processed_client(m1_env)
    other = _add_courses(m1_env, "乙")["乙"]
    save_place(m1_env.cfg.data_dir, other, view="points")
    with _library(m1_env) as library:
        library.conn.execute(
            "INSERT INTO job (course_id, kind, params, state, progress, created_at, updated_at)"
            " VALUES (?, 'run', '{}', 'running', '第 3 讲 · 「整理笔记」', '', '')", (m1_env.course_id,))
        library.conn.commit()
    page = _main(client.get("/").text)
    small = page[page.index('<div class="rest'):]
    assert "正在写第 3 讲的笔记" in small and "不用等它" in small and '<i class="busy"></i>' in small and "<button" not in small


def test_talk_about_exam_arrangements_is_not_a_hint():
    signal = HistorySignal(1, 1, 1, "exam_hint", 3, "期末占六成", [1])
    assert will_be_tested(signal.type, signal.strength, "垂直感染") and not will_be_tested(signal.type, signal.strength, "课程考核与整体框架")
    assert not will_be_tested("exam_hint", 2, "垂直感染")
    assert not will_be_tested("emphasis", 3, "垂直感染")


def _add_courses(env, *names: str) -> dict[str, int]:
    with _library(env) as library:
        return {name: library.add_course(name, CourseSettings()).id for name in names}


def _order(page: str) -> list[str]:
    """小书的先后；最大那本不算。"""
    return re.findall(r'data-filter="(.+?) [^"]*">', _main(page).split('id="found"', 1)[0])


def test_order_of_the_other_books(m1_env):
    ids = _add_courses(m1_env, "乙", "丙", "丁", "戊")
    _set_exam(m1_env, 20, ids["丁"])
    _set_exam(m1_env, 10, ids["丙"])
    _set_exam(m1_env, -3, ids["乙"])  # 考完的和没填的一样排在后面
    client = _client(m1_env)
    assert "/courses/%d/exam-date" % ids["丙"] in client.get("/").text  # 最近考的那本最大，不在下面排
    assert _order(client.get("/").text) == ["丁", "药理学", "乙", "戊"]
    assert _order(client.get("/?sort=custom").text) == ["药理学", "乙", "丁", "戊"]
    assert load_ui(m1_env.cfg.data_dir).sort == "custom"  # 以前的地址照样能用，而且记住了
    assert _order(client.get("/?sort=没有这种").text) == ["药理学", "乙", "丁", "戊"]
    # 排法在设置里换；选了「自己排」才能一本一本挪
    page = client.get("/settings").text
    assert page.count('name="direction" value="up"') == 5 and 'action="/ui/sort"' in page
    assert _post(client, f"/courses/{ids['乙']}/position", direction="up").headers["location"] == "/settings#shelf"
    assert _order(client.get("/").text)[:2] == ["乙", "药理学"]
    assert _post(client, "/ui/sort", sort="exam").headers["location"] == "/settings#shelf"
    assert 'name="direction"' not in client.get("/settings").text
    assert _order(client.get("/").text)[0] == "丁"


@pytest.mark.parametrize(("more", "beside", "tiers"), [(0, 0, []), (1, 1, []), (3, 3, []), (4, 2, [2]), (9, 2, [4, 3])])
def test_shelves_hold_the_right_number_of_books(m1_env, more, beside, tiers):
    _add_courses(m1_env, *(f"课{n}" for n in range(more)))
    main = _main(_client(m1_env).get("/").text).split('id="found"', 1)[0]
    assert main.count('class="stand first') == 1
    rows = re.split(r'<section class="tier">', main)
    assert rows[0].count("data-filter") == beside and [row.count("data-filter") for row in rows[1:]] == tiers


def test_find_a_course_appears_only_with_many_courses(m1_env):
    client = _client(m1_env)
    _add_courses(m1_env, *(f"课{n}" for n in range(7)))
    assert 'id="course-filter"' not in client.get("/").text  # 8 门
    _add_courses(m1_env, "第九门")
    page = client.get("/").text
    assert 'id="course-filter"' in page and page.split('id="found"', 1)[1].count("data-filter") == 9


def test_empty_shelf_and_new_course_have_one_thing_to_do(m1_env):
    course_id = _add_courses(m1_env, "新课")["新课"]
    client = _client(m1_env)
    _set_exam(m1_env, 1, course_id)  # 还没有考点的课快考了，也不能打不开
    page = client.get("/").text
    assert "明天考试" in page and "还没有录音" in page and _solid(page) == ["加录音"]
    assert f'href="/add?course={course_id}"' in page
    with _library(m1_env) as library:
        for course in library.courses():
            library.delete_course(course.id)
    page = client.get("/").text
    assert _solid(page) == ["开第一门课"] and 'href="/courses/new"' in page and "书架还是空的" in page


def test_add_recording_goes_to_the_course_in_use(m1_env):
    client, other = _client(m1_env), _add_courses(m1_env, "乙")["乙"]
    def picked(url: str) -> str:
        return re.search(r'name="course" value="(\w+)"[^>]* checked', client.get(url).text).group(1)

    assert picked("/add") == str(m1_env.course_id)
    save_place(m1_env.cfg.data_dir, other)
    assert picked("/add") == str(other)
    assert picked(f"/add?course={m1_env.course_id}") == str(m1_env.course_id)
    page = client.get("/add").text
    assert f'data-one="/courses/{other}/lectures" data-many="/courses/{other}/lectures/batch/preview"' in page and "新开一门课" in page


def test_a_course_without_recordings_still_leads_to_its_own_pages(m1_env):
    """没有录音的课，书架上点它是去加录音；它的课件、设置、删除也要去得了。有录音的课不写这一句。"""
    empty = _add_courses(m1_env, "新课")["新课"]
    client = _client(m1_env)
    page = client.get(f"/add?course={empty}").text
    line = re.search(rf'<p[^>]*data-only-for="{empty}"[^>]*>.*?</p>', page).group(0)
    assert " hidden" not in line and f'href="/courses/{empty}"' in line and page.count("data-only-for") == 1
    assert re.search(rf'data-only-for="{empty}" hidden', client.get(f"/add?course={m1_env.course_id}").text)
    course = client.get(f"/courses/{empty}").text
    assert f'href="/courses/{empty}#materials"' in course and f'href="/courses/{empty}/settings"' in course
    assert f'action="/courses/{empty}/delete"' in client.get(f"/courses/{empty}/settings").text


def test_a_course_can_be_opened_without_a_recording(m1_env):
    """书架上已经有课时，也能先开一门还没有录音的课：加录音那一页选「新开一门课」，下面有一句能点过去。"""
    page = _client(m1_env).get("/add").text
    fresh = page.split('<div class="new-book" data-new-book', 1)[1].split("\n    </div>", 1)[0]
    assert 'href="/courses/new"' in fresh and "手边没有录音" in fresh


def test_new_course_asks_two_things_and_follows_the_recent_one(m1_env):
    """新开一门课只问课名和老师说什么话；最近那门课有现场翻译的，新课也带上，并在折着的那行上写明。"""
    client = _client(m1_env)
    with _library(m1_env) as library:
        korean = library.add_course("发酵学", CourseSettings(subject="发酵", teaching="ko", interpreted_to="zh")).id
        english = library.add_course("Biology", CourseSettings(subject="生物", teaching="en")).id
    save_place(m1_env.cfg.data_dir, korean)
    for url in ("/courses/new", "/add"):
        page = _main(client.get(url).text)
        shown, folded = page.split('<details class="fold extra">')
        assert 'name="name"' in shown and re.findall(r'name="teaching" value="(\w+)" checked', shown) == ["ko"], url
        for name in ("interpreted_to", "instructions", "subject", "slides", "asr"):
            assert f'name="{name}"' not in shown, (url, name)
        assert "补几句说明，不填也行" in folded and "和发酵学一样：韩语，现场翻译成中文</small>" in folded
        assert '<option value="zh" selected>翻译成中文</option>' in folded
    save_place(m1_env.cfg.data_dir, english)
    page = client.get("/courses/new").text
    assert 'data-like="和 Biology 一样：" ></small>' in page and "一样：英语" not in page  # 没有翻译就不多说
    # 没写学科就用课名，不能都记成医学
    assert _post(client, "/courses", name="细胞生物学", teaching="ko", interpreted_to="zh", asr="", slides="unset").status_code == 303
    with _library(m1_env) as library:
        made = next(course for course in library.courses() if course.name == "细胞生物学")
    assert (made.settings.subject, made.settings.languages, made.settings.interpreted_to) == ("细胞生物学", ["ko"], "zh")


# ---------- 考试日期 ----------


def test_save_change_and_clear_exam_date(m1_env):
    client = _client(m1_env)
    url = f"/courses/{m1_env.course_id}/exam-date"
    response = _post(client, url, exam_date="2026-12-24")
    assert response.status_code == 303 and response.headers["location"] == "/"
    assert "药理学：12 月 24 日考试，明天考" in client.get("/").text
    response = _post(client, url, exam_date="2026-12-30", back="course")
    assert response.headers["location"] == f"/courses/{m1_env.course_id}#exam-plan"
    with _library(m1_env) as library:
        assert exam_date(library, m1_env.course_id) == date(2026, 12, 30)
    _post(client, url, exam_date="")
    with _library(m1_env) as library:
        assert exam_date(library, m1_env.course_id) is None


def test_exam_date_on_the_course_page_is_saved_in_the_background(m1_env):
    """课程页填日期不刷新：下面改了一半的分数还在。回的是页面上要换的几处字，和重新打开看到的一样。"""
    client, url = _client(m1_env), f"/courses/{m1_env.course_id}"
    token = client.app.state.csrf_token

    def save(day: str) -> dict:
        return client.post(f"{url}/exam-date", data={"csrf": token, "back": "course", "exam_date": day}, headers={"Accept": "application/json"}).json()

    now = save("2026-12-30")
    assert now == {"value": "2026-12-30", "day": "12 月 30 日", "left": "还有 7 天", "menu": "12 月 30 日考", "note": "还有 7 天",
                   "message": "药理学：12 月 30 日考试，还有 7 天"}
    page = client.get(url).text
    day = page[page.index('class="exam-day"'):].split("</section>", 1)[0]
    assert f'<p class="big">{now["day"]}<span>{now["left"]}</span></p>' in day and "改日期" in day and 'role="status" hidden' in page  # 提示已经说过了，不再弹一次
    assert now["menu"] in page and 'data-clear-date>' in page
    gone = save("")
    page = client.get(url).text
    assert gone["value"] == "" and gone["menu"] == "还没填日期" and gone["menu"] in page
    day = page[page.index('class="exam-day"'):].split("</section>", 1)[0]
    assert '<p class="big" hidden>' in day and '<p class="note">还没填' in day and "data-clear-date hidden>" in page
    script = (Path(spine.__file__).parent / "static" / "lesson.js").read_text(encoding="utf-8")
    assert "fetch(day.action" in script and "考试日期没有存上" in script


def test_bad_exam_date_requests_are_refused(m1_env):
    client = _client(m1_env)
    url = f"/courses/{m1_env.course_id}/exam-date"
    assert _post(client, url, exam_date="12月24号").status_code == 400
    assert _post(client, "/courses/999/exam-date", exam_date="2026-12-24").status_code == 400
    assert client.post(url, data={"exam_date": "2026-12-24"}).status_code == 403
    with _library(m1_env) as library:
        assert exam_date(library, m1_env.course_id) is None


def test_exam_date_does_not_make_notes_stale(m1_env):
    client = _processed_client(m1_env)
    before = client.get(f"/courses/{m1_env.course_id}").text
    with _library(m1_env) as library:
        plan = ExamPlanStore(library).get(library.course_by_id(m1_env.course_id))
    _post(client, f"/courses/{m1_env.course_id}/exam-date", exam_date="2026-12-24")
    with _library(m1_env) as library:
        assert ExamPlanStore(library).get(library.course_by_id(m1_env.course_id)) == plan
    client.get("/")  # 取走「已保存」的提示
    assert ("按旧" in client.get(f"/courses/{m1_env.course_id}").text) == ("按旧" in before)


def test_told_exam_dates(tmp_path):
    with Library(tmp_path / "lecture.db") as library:
        course = library.add_course("病毒学", CourseSettings())
        lecture = library.add_lecture(course, 12, [tmp_path / "a.m4a"])
        library.replace_segments(lecture.id, [
            Segment(0, 1, "考试时间定了，就是六月十八号。", "zh"), Segment(1, 2, "六月十八号交作业。", "zh"),
            Segment(2, 3, "期末考试很简单。", "zh"), Segment(3, 4, "기말 시험은 6월 18일입니다.", "ko"),
            Segment(4, 5, "这个考试考一个月。", "zh")])
        found = told_exam_dates(library, course)
        assert [(item.seq, item.start_ms) for item in found] == [(12, 0), (12, 3)]
        other = library.add_course("别的课", CourseSettings())
        assert told_exam_dates(library, other) == []


# ---------- 顶栏 ----------


def _tag(page: str, pattern: str) -> str:
    return re.search(pattern, page)[0]


def test_spine_switches_books_and_marks_the_current_place(m1_env):
    client = _processed_client(m1_env)
    other = _add_courses(m1_env, "发酵学")["发酵学"]
    _set_exam(m1_env, 1, other)
    course = f"/courses/{m1_env.course_id}"
    for url, at in ((course, "每节课"), (f"/lectures/{m1_env.lecture_id}", "每节课"), (f"{course}/review", "看重点"),
                    (f"{course}/qa", "问问题"), (f"{course}/settings", "更多")):
        page = client.get(url).text
        spine_html = page[page.index('<nav class="spine"'):page.index("</nav>")]
        assert re.findall(r'aria-current="(?:page|true)">(.+?)</', spine_html) == [at], url
        for link in ("/review", "", "/qa"):
            assert f'href="{course}{link}"' in spine_html
        assert 'data-cover="' in page and '<div class="app">' in page
        swap = page[page.index('id="flap-swap"'):].split("</dialog>", 1)[0]
        assert f'href="/courses/{other}/review"' in swap and "明天考" in swap
    for url in ("/", "/settings", "/jobs"):
        page = client.get(url).text
        assert 'class="spine"' not in page and 'id="flap-more"' not in page and 'id="flap-looks"' in page, url
    assert client.get("/settings").text.count('<a class="back" href="/">') == 1


def test_only_book_has_nothing_to_switch_to(m1_env):
    page = _client(m1_env).get(f"/courses/{m1_env.course_id}").text
    assert 'id="flap-swap"' not in page and 'data-dialog="flap-swap"' not in page


def test_more_has_everything_about_the_course_on_every_page(m1_env):
    client = _processed_client(m1_env)
    course = f"/courses/{m1_env.course_id}"
    for url in (course, f"{course}/review", f"{course}/qa", f"/lectures/{m1_env.lecture_id}"):
        more = client.get(url).text.split('id="flap-more"', 1)[1].split("</dialog>", 1)[0]
        for link in (f"{course}#exam-plan", f"{course}#materials", f"/add?course={m1_env.course_id}", f"{course}/review?mode=ai#change",
                     f"{course}/settings", "/settings", "/jobs"):
            assert f'href="{link}"' in more, (url, link)
        assert "还没填日期" in more and ("可做可不做" in more) == ("/review" in url)  # 看重点里有软件自己写的讲义
        assert "btn go" not in more  # 「更多」里没有实心按钮
    _set_exam(m1_env, 3)
    assert "12 月 26 日考" in client.get(course).text


def test_optional_work_is_told_in_more_and_can_be_dismissed(m1_env, monkeypatch):
    """可做可不做的：只在「更多」里说，写清楚做了会怎样；点了「以后不用提醒」就不再说，别的讲有了同样的事仍会说。"""
    from lecture_analyzer.web import offers
    client = _processed_client(m1_env)
    with _library(m1_env) as library:
        first = library.lecture_by_id(m1_env.lecture_id)
    lectures = [first]
    monkeypatch.setattr(offers, "stale_note_lectures", lambda *args: lectures)
    url = f"/courses/{m1_env.course_id}"
    more = client.get(f"{url}/qa").text.split('id="flap-more"', 1)[1].split("</dialog>", 1)[0]
    assert "可做可不做" in more and "第 3 讲可以重写笔记" in more and "不重写也行" in more and "重写会换掉现在的笔记" in more
    form = more.split(f'action="{url}/exam-plan/renotes"', 1)[1].split("</form>", 1)[0]
    assert 'data-confirm="重写会换掉现在的笔记，有时会变少。确定吗？"' in form and f'name="lecture" value="{first.id}"' in form
    assert "可以重写" not in _main(client.get("/").text)  # 首页一个字不提
    tokens = re.findall(r'name="token" value="([^"]+)"', more)
    assert _post(client, "/ui/dismiss", token=tokens[0], course=m1_env.course_id).status_code == 204
    assert "可以重写" not in client.get(f"{url}/qa").text
    from dataclasses import replace
    lectures.append(replace(first, id=77, seq=4))
    page = client.get(f"{url}/qa").text
    assert "第 4 讲可以重写笔记" in page and "第 3、4 讲" not in page


def _job(kind: str, progress: str, state: str = "running") -> Job:
    return Job(1, 1, kind, {}, state, progress, {}, "", "", "")


@pytest.mark.parametrize(("jobs", "text"), [
    ([], ""),
    ([_job("run", "第 5 讲 · 开始「整理笔记」…")], "正在写第 5 讲的笔记"),
    ([_job("run", "第 5 讲 · 转写（2/4）：12 / 40 段")], "正在把第 5 讲转成文字"),
    ([_job("run", "")], "正在整理录音"),
    ([_job("handoff_import", "语义核对：已核对 37 / 243 条")], "正在核对 AI 整理好的资料，37 / 243"),
    ([_job("handoff_import", "已核对 37 / 243 条")], "正在核对 AI 整理好的资料，37 / 243"),
    ([_job("qa", "", "queued"), _job("review", "")], "正在写讲义（还有 1 件）"),
    ([_job("qa", "", "queued"), _job("review", "", "queued")], "2 件事在排队"),
])
def test_now_text(jobs, text):
    assert spine.now_text(jobs) == text


def test_every_page_says_what_is_running(m1_env):
    client = _processed_client(m1_env)
    assert re.search(r'id="now"[^>]* hidden>', client.get("/").text)
    with _library(m1_env) as library:
        library.conn.execute(
            "INSERT INTO job (course_id, kind, params, state, progress, created_at, updated_at)"
            " VALUES (?, 'handoff_import', ?, 'running', '已核对 3 / 9 条', '', '')", (m1_env.course_id, json.dumps({})))
        library.conn.commit()
    for url in (f"/courses/{m1_env.course_id}", f"/lectures/{m1_env.lecture_id}", "/settings", "/jobs"):
        tag = _tag(client.get(url).text, r'<a class="now".*?</a>')
        assert "正在核对 AI 整理好的资料，3 / 9" in tag and 'href="/jobs#job-' in tag and "hidden>" not in tag, url
    assert re.search(r'id="now"[^>]* hidden>', client.get("/").text)  # 首页上，课的事写在书上，右上角不再说一遍
    assert client.get("/api/jobs").json()["now"] == "正在核对 AI 整理好的资料，3 / 9"


# ---------- 听原话 ----------


def test_lines_around_a_moment(m1_env):
    with _library(m1_env) as library:
        library.replace_segments(m1_env.lecture_id, [Segment(n * 1000, n * 1000 + 900, f"第{n}句", "zh") for n in range(20)])
        lecture = library.lecture_by_id(m1_env.lecture_id)
    client = _client(m1_env)
    data = client.get(f"/api/lectures/{m1_env.lecture_id}/around?t=10500").json()
    assert [line[1] for line in data["lines"]] == [f"第{n}句" for n in range(6, 15)]
    assert [line[1] for line in data["lines"] if line[2]] == ["第10句"] and data["seq"] == lecture.seq
    assert data["media"] == {"url": f"/media/{m1_env.lecture_id}/1", "start": 10.5}
    assert client.get(f"/api/lectures/{m1_env.lecture_id}/around?t=0").json()["lines"][0][2] is True
    assert client.get("/api/lectures/999/around").status_code == 404


def test_lines_without_the_recording_file(m1_env, tmp_path):
    with _library(m1_env) as library:
        course = library.course_by_id(m1_env.course_id)
        lecture = library.add_lecture(course, 9, [tmp_path / "被移走.m4a"])
    data = _client(m1_env).get(f"/api/lectures/{lecture.id}/around?t=0").json()
    assert data["media"] is None and data["lines"] == []


# ---------- 大章 ----------


def test_deck_title():
    assert deck_title("ch3-病毒培养") == (3, "病毒培养") and deck_title("第 12 章 肝炎病毒") == (12, "肝炎病毒")
    assert deck_title("总复习课件") is None


def _groups(monkeypatch, tmp_path, decks: dict[int, tuple[int, str]], refs: dict[int, list[int]]):
    """refs：考点编号 → 引用了哪几份课件。"""
    from types import SimpleNamespace

    from lecture_analyzer.web import chapters

    tree = [KnowledgePoint(key, f"点{key}", "甲" if key <= 3 else "乙", (), (KPAppearance(1, 1, key, "main", 1.0),))
            for key in range(1, 6)]
    monkeypatch.setattr(chapters, "_slide_refs", lambda data, kp: [SimpleNamespace(material_id=m) for m in refs.get(kp.key, [])])
    monkeypatch.setattr(chapters, "MaterialStore", lambda library: SimpleNamespace(
        list=lambda course: [SimpleNamespace(id=k, title=f"ch{number}-{name}") for k, (number, name) in decks.items()]))
    with Library(tmp_path / "lecture.db") as library:
        course = library.add_course("病毒学", CourseSettings())
        return [(g.label, g.name, [kp.key for kp in g.points]) for g in chapter_groups(library, course, tree)]


def test_small_chapters_are_merged_into_slide_chapters(monkeypatch, tmp_path):
    decks = {7: (2, "分类"), 8: (1, "介绍")}
    assert _groups(monkeypatch, tmp_path, decks, {1: [7], 2: [7, 7, 8], 4: [8]}) == [
        ("1", "介绍", [4, 5]), ("2", "分类", [1, 2, 3])]  # 没写页码的 3 和 5 跟着同一小章走


def test_small_chapters_stay_when_too_few_match(monkeypatch, tmp_path):
    assert _groups(monkeypatch, tmp_path, {7: (2, "分类")}, {1: [7], 2: [7]}) == [
        ("", "甲", [1, 2, 3]), ("", "乙", [4, 5])]


def test_unknown_course_is_refused(tmp_path):
    with Library(tmp_path / "lecture.db") as library, pytest.raises(LibraryError):
        set_exam_date(library, 1, TODAY)
