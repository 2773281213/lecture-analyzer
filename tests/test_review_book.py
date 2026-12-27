"""看重点：一次看一个的那一页。三种排法共用一份模板；和首页说的是同一批、同一个；范围、老师的话、可做可不做。"""

from __future__ import annotations

import html
import re
from types import SimpleNamespace

import pytest

from lecture_analyzer.library import Library
from lecture_analyzer.ui_state import CourseState, dismiss, load_ui, save_place
from lecture_analyzer.web import points, review_page
from lecture_analyzer.web.cards import Part, _said, chapter_parts, make_sheet, slots_note
from lecture_analyzer.web.points import Point, read_on

from .conftest import REPO_ROOT, dialog, notice
from .test_pipeline_run import _run
from .test_review_web import _chapter, _entry, _group, _page, _type_entry
from .test_web_analysis import _client

STATIC = REPO_ROOT / "src/lecture_analyzer/web/static"


def _points(*specs: tuple[int, bool]) -> list[Point]:
    return [Point(f"k-{i}", f"k-{i}", f"考点{i}", "ch-1", level, seen) for i, (level, seen) in enumerate(specs, start=1)]


@pytest.mark.parametrize("view", ["points", "types"])
def test_home_and_this_page_count_the_same_points(m1_env, view):
    """首页的个数、「下一个」和这一页从同一处算出来：点了接着看，打开的就是首页写的那一个。"""
    _run(m1_env)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        content = review_page.review_view(library, course, mode=view)
        sheet = make_sheet(view, chapter_parts(library, course, content), CourseState(view=view))
        home = points.reading(library, course, CourseState(view=view))
        everything = points.course_points(library, course, view)
    assert [(card.id, card.anchor, card.level, card.seen) for card in sheet.cards] == [
        (point.id, point.anchor, point.level, point.seen) for point in everything]
    assert (sheet.reading.scope, sheet.reading.total, sheet.reading.seen) == (home.scope, home.total, home.seen)
    assert sheet.start == (home.next.anchor if home.next else sheet.start)


def test_the_last_way_of_looking_comes_back(m1_env):
    """地址里没写看哪种排法时，照上次用的；带范围的一次性链接不改记住的范围。"""
    _run(m1_env)
    client, url = _client(m1_env), f"/courses/{m1_env.course_id}/review"
    assert 'data-mode="points"' in client.get(url).text
    client.get(f"{url}?mode=types&keep=1")  # 目录里换排法的链接带 keep
    assert 'data-mode="types"' in client.get(url).text
    save_place(m1_env.cfg.data_dir, m1_env.course_id, view="points", scope="all")
    assert 'data-mode="points" data-home="' in client.get(url).text and 'data-scope="all"' in client.get(url).text.split('id="main"')[1][:400]
    client.get(f"{url}?focus=1")
    assert load_ui(m1_env.cfg.data_dir).course(m1_env.course_id).scope["points"] == "all"


def _reading_page(page: str) -> str:
    """看重点那一页开头的标记和顶上一条。"""
    return page[page.index('<main class="page review"'):page.index('id="track"')]


def test_links_from_other_pages_only_take_a_look(m1_env):
    """从考试、问答、报告、首页右上角点进来只是看一眼：上次用的排法、范围、看到哪一个都不改，还能一下回到刚才看的。"""
    _run(m1_env)
    client, data_dir, url = _client(m1_env), m1_env.cfg.data_dir, f"/courses/{m1_env.course_id}/review"
    looked = [f"{url}?mode=points", f"{url}?mode=points&scope=exam", f"{url}?focus=1", f"{url}?type=简答题"]
    assert 'id="back-to"' not in client.get(looked[0]).text  # 这门课还没看过，没有「刚才」
    save_place(data_dir, m1_env.course_id, view="types", at="简答题-k-1", scope="all")
    before = load_ui(data_dir).course(m1_env.course_id)
    save_place(data_dir, 999, view="points")  # 上次看的是别的课
    for link in looked[:3]:
        page = _reading_page(client.get(link).text)
        assert 'data-look="1"' in page and "回到刚才看的" in page, link
        back = html.unescape(re.search(r'id="back-to" href="([^"]+)"', page)[1])
        assert back.startswith(f"{url}?mode=types&keep=1#") and back.endswith("-k-1")  # 原来的排法、原来那一个
    client.get(looked[3])
    after = load_ui(data_dir)
    assert after.course(m1_env.course_id) == before and after.last_course == m1_env.course_id  # 上次看的是哪门课照样更新
    # 书脊上的「看重点」、目录里换排法、首页接着看：都是当真看
    assert "data-look" not in _reading_page(client.get(url.replace("/review", "/review?mode=points&keep=1")).text)
    assert load_ui(data_dir).course(m1_env.course_id).view == "points"
    assert "data-look" not in _reading_page(client.get(url).text)
    assert f'{url}?mode=types&keep=1"' in html.unescape(client.get(url).text)


def test_unseen_only_does_not_lose_the_place_on_the_shelf(m1_env, monkeypatch):
    """按章节选了「没看过的」，停在一个不是重点的考点上：首页「接下来」就是它，点进去也还是它。"""
    _run(m1_env)
    rows = _points((3, True), (3, False), (1, False), (1, False), (3, False))
    monkeypatch.setattr(points, "course_points", lambda *args: rows)
    save_place(m1_env.cfg.data_dir, m1_env.course_id, view="points", scope="unseen", at="k-4")
    page = _client(m1_env).get("/").text
    assert "/review?mode=points&keep=1#k-4" in html.unescape(page) and "上次看到" in page
    state = load_ui(m1_env.cfg.data_dir).course(m1_env.course_id)
    assert read_on("points", state, rows).next.id == "k-4"
    # 那一个看完了：两边都从它往后找，不回到前面跳过的
    rows[3] = Point("k-4", "k-4", "考点4", "ch-1", 1, True)
    assert read_on("points", state, rows).next.id == "k-5"
    assert "/review?mode=points&keep=1#k-5" in html.unescape(_client(m1_env).get("/").text)


def test_same_point_in_two_question_types_keeps_its_own_place():
    """按题型时同一个考点会出现在两种题型里：停在后一处，再打开还是后一处；以前只记了编号的认第一处。"""
    rows = [Point(points.type_point_id(name, key), f"t-{n}-k-{key}", f"考点{key}", f"t-{n}", 2, False)
            for n, name, key in ((1, "选择题", 9), (1, "选择题", 12), (2, "简答题", 9), (2, "简答题", 3))]

    def last(at: str) -> str:
        found = read_on("types", CourseState(at={"types": at}), rows).last
        return found.anchor if found else ""

    assert last("简答题-k-9") == "t-2-k-9" and last("选择题-k-9") == "t-1-k-9"
    assert last("k-9") == "t-1-k-9" and last("k-3") == "t-2-k-3"  # 旧的记录
    assert last("论述题-k-3") == "t-2-k-3"  # 记过以后改放到别的题型了
    assert last("k-99") == "" and last("") == ""
    # 只按整个编号认，k-2 不能认成 k-12
    assert last("k-2") == ""


def test_an_empty_scope_falls_back_to_everything():
    """选的范围里一个都没有了（都看过了、换了一版内容）：看全部，不能打开是空的，首页也不能说没有考点。"""
    allseen = _points((4, True), (1, True))
    reading = read_on("ai", CourseState(scope={"ai": "unseen"}), allseen)
    assert (reading.scope, reading.total, reading.seen, reading.next) == ("all", 2, 2, None)
    assert read_on("ai", CourseState(scope={"ai": "exam"}), _points((1, False))).scope == "all"
    assert read_on("ai", CourseState(scope={"ai": "exam"}), allseen).scope == "exam"
    sheet = make_sheet("points", [Part("ch-1", "第一章")], CourseState())
    assert sheet.start == "" and sheet.total == 0


def test_opens_where_it_stopped_then_moves_on(m1_env, monkeypatch):
    """上次那个还没看完就接着看它；看完了从它后面找第一个没看的。"""
    state = CourseState(at={"points": "k-2"}, scope={"points": "all"})
    assert read_on("points", state, _points((3, False), (3, False), (3, False))).next.id == "k-2"
    assert read_on("points", state, _points((3, False), (3, True), (3, False))).next.id == "k-3"
    assert read_on("points", state, _points((3, False), (3, True), (3, True))).next.id == "k-1"
    chapters = [_chapter("第一章", "ready", [_entry(1, 3), _entry(2, 3)])]
    save_place(m1_env.cfg.data_dir, m1_env.course_id, view="points", at="k-2")
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review", review_book_with_plan=lambda library, course: (chapters, [], ""))
    assert 'data-start="k-2"' in page
    shown = re.findall(r'<article class="leaves([^"]*)" id="([^"]+)"', page)
    assert [name for classes, name in shown if " open" in classes] == ["k-2"]  # 脚本还没到时先露出来的也是它


def test_teacher_words_only_mark_what_was_said_about_the_exam():
    """荧光笔只给说到考试的话，强调和易错画线，别的不上色；没和录音核对上的不上色，照旧写明。"""
    def said(kind, **more):
        return _said({"type": kind, "strength": 3, "quote": "원문", "meaning": "中文", "seq": 3, "lecture_id": 7, "t": 5, **more}, "考点", {7})

    assert [said(kind).kind for kind in ("exam_hint", "scope_include", "emphasis", "common_mistake", "recap")] == ["hl", "hl", "ul", "ul", ""]
    assert said("exam_hint", unchecked=True).kind == "" and said("exam_hint").local
    only = said("emphasis", meaning="")
    assert (only.text, only.orig) == ("원문", "")  # 没有中文意思时，外面就是课堂原话
    parts = (REPO_ROOT / "src/lecture_analyzer/web/templates/_review_parts.html").read_text(encoding="utf-8")
    assert "这句没和录音核对上，听一下再信" in parts


def test_type_heading_says_how_many_are_asked_and_prepared():
    def group(count, estimated, entries=3, points=None):
        return SimpleNamespace(plan_row={"total_points": points}, entries=[1] * entries, slots=SimpleNamespace(count=count, estimated=estimated))

    assert slots_note(group(2, False)) == "考 2 道，备 3 个"
    assert slots_note(group(2, True, points=40.0)) == "40 分，大约考 2 道，备 3 个"
    assert slots_note(group(0, True)) == "备 3 个" and slots_note(group(2, False, 0)) == "没有专门备"


def test_made_up_question_marks_all_its_points_and_can_be_moved(m1_env, monkeypatch):
    """合成的大题：看过了带上全部组成，改放也一起改；由哪几个组成写在正文下面。"""
    from dataclasses import replace

    from lecture_analyzer.pipeline.review_types import TypeReviewBook

    essay = replace(_type_entry(1, 3), keys=(1, 5), members=("甲", "乙"), reason="老师说会出大题")
    book = TypeReviewBook(groups=[_group("论述题", "essay", [essay, _type_entry(2, 2)])], generic=False, classified=2,
                          unclassified_pending=0, single_type_hint=False)
    targets = SimpleNamespace(targets=[SimpleNamespace(name="论述题"), SimpleNamespace(name="简答题")])
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=types",
                 type_review_book_with_plan=lambda library, course: (book, None, targets, []))
    card = page.split('id="t-1-k-1"', 1)[1].split("</article>", 1)[0]
    assert 'data-keys="1 5"' in card and "这道大题由 2 个考点合成" in card and "<li>甲</li><li>乙</li>" in card
    move = card.split('action="/courses/%d/review/move"' % m1_env.course_id, 1)[1].split("</form>", 1)[0]
    assert re.findall(r'name="kp" value="(\d+)"', move) == ["1", "5"] and 'value="k-2"' in move and ">简答题</button>" in move
    assert "放错题型了？改放到" in card and "为什么选它：老师说会出大题" in card


def test_updating_the_handout_is_only_offered_in_more(m1_env, monkeypatch):
    """讲义旧了是可做可不做：只在「更多」最下面说；点过以后不用提醒，就不再说，又变了才再说一次。"""
    def page_with(*stale):
        chapters = [_chapter(name, "stale" if name in stale else "ready", [_entry(i, 3)]) for i, name in enumerate(("第一章", "第二章"), start=1)]
        return _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=points",
                     review_book_with_plan=lambda library, course: (chapters, [], ""))

    page = page_with("第一章")
    offer = notice(page)
    assert "更新这 1 章" in offer and "现在照样能看，不做也行" in offer and "data-confirm=" in offer
    assert offer not in page.split('id="flap-more"', 1)[0]
    token = html.unescape(re.search(r'name="token" value="([^"]+)"', offer)[1])
    dismiss(m1_env.cfg.data_dir, [token])
    assert not notice(page_with("第一章"))
    assert "更新这 2 章" in notice(page_with("第一章", "第二章"))


def test_printing_leaves_nothing_out():
    """打印：一条不少、白底黑字，老师的话、★、留空的横格、没通过核对的标红都在；按钮和出处不印。"""
    css = (STATIC / "review.css").read_text(encoding="utf-8").split("@media print")[-1]
    hidden = css[css.index(".review::after"):css.index("display: none !important")]
    for part in (".quotes", ".body", ".no-answer", ".why-bad", ".lost", ".weight"):
        assert part not in hidden, part
    assert 'content: "★ "' in css and ".paged .recall .leaves:not(.peek) .body" in css
    # 直接按 Ctrl+P 也先走一遍各页自己的那一步：看重点把公式排好，一节课把折着的解答打开
    review, lecture, shared = ((STATIC / name).read_text(encoding="utf-8") for name in ("review.js", "lecture.js", "ui.js"))
    assert 'window.addEventListener("beforeprint", prepare);' in shared and "return show(picked);" in shared
    assert "window.lec.printing(spread, printing, forWord);" in review and "if (inside.has(card)) prepare(card);" in review
    assert "window.lec.printing(notes," in lecture and "fold.open = true" in lecture
    lesson = (STATIC / "lesson.css").read_text(encoding="utf-8").split("@media print")[-1]
    assert ".not-printed, .no-said .quotes" in lesson and "var(--print-size" in lesson


def test_handout_keeps_every_action(m1_env, monkeypatch):
    chapters = [_chapter("第一章", "ready", [_entry(1, 3)])]
    page = _page(m1_env, monkeypatch, f"/courses/{m1_env.course_id}/review?mode=points",
                 review_book_with_plan=lambda library, course: (chapters, [], ""))
    box, url = dialog(page, "handout"), f"/courses/{m1_env.course_id}/review"
    for wanted in (f'action="{url}/generate"', f'action="{url}/delete"', 'data-dialog="export">打印，或存成 Word</button>',
                   ">重写这一章</button>", ">全部重写</button>"):
        assert wanted in box, wanted
    assert 'data-dialog="handout"' in page.split('id="flap-more"', 1)[1].split("</dialog>", 1)[0]
