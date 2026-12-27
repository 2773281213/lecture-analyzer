"""界面记住的事：存在书库的 ui_state.json 里；读坏了退回默认，两个页面同时存不会互相盖掉，提交地址都要带令牌。"""

from __future__ import annotations

import errno
import json
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from lecture_analyzer import state_file
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.library import Library
from lecture_analyzer.looks import LOOKS_FILE, load_looks, save_looks
from lecture_analyzer.ui_state import (
    MAX_TOKENS, STATE_FILE, CourseState, Theme, UiState, dismiss, forget_course, load_ui, put_off, save_cover, save_flag,
    save_place, save_sort,
)
from lecture_analyzer.web import book_cover

from .conftest import REPO_ROOT
from .test_pipeline_run import _run
from .test_shelf_page import _client, _post


def test_place_is_kept_per_course_and_view(tmp_path):
    assert load_ui(tmp_path) == UiState()
    save_place(tmp_path, 4, view="points", at="k-3", scope="key")
    save_place(tmp_path, 4, view="ai", at="abc")
    save_place(tmp_path, 5, view="types")
    state = load_ui(tmp_path)
    assert state.last_course == 5 and state.course(9) == CourseState()
    # 换一种排法，前一种看到哪还在；scope 传空表示换回默认范围
    assert replace(state.course(4), when={}) == CourseState("ai", {"points": "k-3", "ai": "abc"}, {"points": "key"})
    save_place(tmp_path, 4, view="points", scope="")
    assert replace(load_ui(tmp_path).course(4), when={}) == CourseState("points", {"points": "k-3", "ai": "abc"}, {})
    save_place(tmp_path, 4, at="k-9")  # 不说哪种排法，就是现在这种
    assert load_ui(tmp_path).course(4).at["points"] == "k-9"


def test_switches_sort_reminders_and_covers(tmp_path):
    save_flag(tmp_path, "recall", True)
    save_flag(tmp_path, "long", True)
    save_flag(tmp_path, "long", False)
    save_sort(tmp_path, "name")
    dismiss(tmp_path, ["plan:1:a", "plan:1:a", "x" * 500, ""])
    put_off(tmp_path, ["stop:4:1"])
    save_cover(tmp_path, 4, "virus")
    state = load_ui(tmp_path)
    assert state.flags == {"recall"} and state.sort == "name" and state.course(4).cover == "virus"
    assert state.dismissed == ("plan:1:a",) and state.later == ("stop:4:1",)
    with pytest.raises(ValueError):
        save_flag(tmp_path, "没有这个", True)
    dismiss(tmp_path, [f"t{n}" for n in range(MAX_TOKENS + 50)])
    assert len(load_ui(tmp_path).dismissed) == MAX_TOKENS  # 不会越存越大


@pytest.mark.parametrize("content", [
    "", "不是 JSON", "[]", '{"courses": 3, "flags": "long", "last_course": "4", "dismissed": {}, "sort": ["x"]}',
    '{"courses": {"x": {}, "4": 7}, "last_course": true, "flags": [1, "坏的"], "later": [1, null]}'])
def test_unknown_values_fall_back_to_defaults(tmp_path, content):
    (tmp_path / STATE_FILE).write_text(content, encoding="utf-8")
    assert load_ui(tmp_path) == UiState()
    assert save_place(tmp_path, 4, view="ai", at="q").course(4).view == "ai"  # 坏掉的文件能直接改好
    assert json.loads((tmp_path / STATE_FILE).read_text(encoding="utf-8"))["last_course"] == 4


def test_two_pages_saving_at_once_keep_both(tmp_path):
    threads = [threading.Thread(target=save_place, args=(tmp_path, n), kwargs={"view": "points", "at": f"k-{n}"}) for n in range(1, 13)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert {key: course.at["points"] for key, course in load_ui(tmp_path).courses.items()} == {n: f"k-{n}" for n in range(1, 13)}


def test_late_record_from_the_page_before_changes_nothing_newer(tmp_path):
    """刚翻了一个就换排法、换一门课：前一页离开时才发的记录后到，排法、上次看的课都不能改回去，看到哪还是补上。"""
    now = int(time.time() * 1000)
    save_place(tmp_path, 4, view="ai", at="a", when=now - 5000)
    save_place(tmp_path, 4, view="points", when=now - 1000)  # 换成按章节
    late = save_place(tmp_path, 4, view="ai", at="b", scope="exam", when=now - 1500)  # 换之前翻的那一下，现在才到
    assert late.course(4).view == "points" and late.course(4).at == {"ai": "b"} and late.course(4).scope == {"ai": "exam"}
    older = save_place(tmp_path, 4, view="ai", at="a", when=now - 4000)  # 同一种排法里更早的一条也不能盖掉新的
    assert older.course(4).at == {"ai": "b"}
    save_place(tmp_path, 5, view="types")  # 换一门课
    assert save_place(tmp_path, 4, view="points", at="k-1", when=now - 500).last_course == 5
    assert load_ui(tmp_path).course(4).at == {"ai": "b", "points": "k-1"}
    assert save_place(tmp_path, 4, view="ai").course(4).view == "ai" and load_ui(tmp_path).last_course == 4  # 真的又换回来当然算


def test_clock_set_back_does_not_freeze_the_place(tmp_path):
    """电脑的时钟往回调过：存着的时刻比现在还晚，不能让以后存的都当成旧的。页面报上来的时刻也不能晚过现在。"""
    ahead = int(time.time() * 1000) + 10 ** 9
    save_place(tmp_path, 4, view="ai", at="a", when=ahead)
    path = tmp_path / STATE_FILE
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["courses"]["4"]["when"]["ai"] < ahead
    stored["last_when"] = stored["courses"]["4"]["when"]["ai"] = ahead
    path.write_text(json.dumps(stored), encoding="utf-8")
    state = save_place(tmp_path, 5, view="points")
    assert state.last_course == 5 and save_place(tmp_path, 4, view="points").course(4).view == "points"


def test_late_record_over_the_web(m1_env):
    """真的走一遍：打开按题型以后，按章节那一页的记录才到。"""
    client, course = _client(m1_env), m1_env.course_id
    before = int(time.time() * 1000) - 3000
    client.get(f"/courses/{course}/review?mode=types&keep=1")
    assert _post(client, "/ui/place", course=course, view="points", at="k-1", when=before).status_code == 204
    state = load_ui(m1_env.cfg.data_dir).course(course)
    assert state.view == "types" and state.at["points"] == "k-1"
    assert _post(client, "/ui/place", course=course, view="points", at="k-1", when="乱写").status_code == 204  # 看不懂就当是现在
    assert load_ui(m1_env.cfg.data_dir).course(course).view == "points"
    assert "{ when: Date.now() }" in (REPO_ROOT / "src/lecture_analyzer/web/static/shell.js").read_text(encoding="utf-8")


def test_deleted_course_is_forgotten(m1_env):
    """书库会把删掉的编号给下一门新课用：新课不能接着旧课的位置和封面。"""
    data_dir, course_id = m1_env.cfg.data_dir, m1_env.course_id
    client = _client(m1_env)
    client.get("/")
    save_place(data_dir, course_id, view="points", at="k-1")
    assert load_ui(data_dir).course(course_id).cover
    with Library(data_dir / "lecture.db") as library:
        name = library.course_by_id(course_id).name
    assert _post(client, f"/courses/{course_id}/delete", confirm=name).status_code == 303
    assert load_ui(data_dir).course(course_id) == CourseState() and load_ui(data_dir).last_course == 0
    forget_course(data_dir, 99)  # 没有记过的也不出错


def test_requests_are_checked_and_need_the_token(m1_env):
    client, course = _client(m1_env), m1_env.course_id
    assert _post(client, "/ui/place", course=course, view="points", at="k-1", scope="all").status_code == 204
    assert _post(client, "/ui/flag", name="long", on="1").status_code == 204
    state = load_ui(m1_env.cfg.data_dir)
    assert state.course(course).at == {"points": "k-1"} and state.flags == {"long"} and state.last_course == course
    for url, fields, code in (
            ("/ui/place", {"course": 999, "view": "points"}, 404), ("/ui/place", {"course": course, "view": "没有"}, 400),
            ("/ui/place", {"course": course, "scope": "没有"}, 400), ("/ui/flag", {"name": "没有", "on": 1}, 400),
            ("/ui/cover", {"course": course, "cover": "没有"}, 400), ("/ui/sort", {"sort": "没有"}, 400)):
        assert _post(client, url, **fields).status_code == code, (url, fields)
    for url in ("place", "flag", "dismiss", "later", "cover", "sort"):
        assert client.post(f"/ui/{url}", data={"course": course}).status_code == 403, url  # 不带令牌的不收
    after = load_ui(m1_env.cfg.data_dir)
    assert (after.course(course).at, after.course(course).scope, after.flags, after.sort) == ({"points": "k-1"}, {"points": "all"}, {"long"}, "exam")


def test_page_scripts_do_not_keep_anything_in_local_storage():
    """桌面程序每次启动端口都不同，localStorage 会丢。只许读旧版本记在里面的字号，搬过来一次。"""
    static = book_cover.Path(book_cover.__file__).parent / "static"
    for path in static.glob("*.js"):
        if path.name == "report.js":  # 考前报告还是旧页面，「先遮住答案」重做时换成 lec.flag
            continue
        text = path.read_text(encoding="utf-8")
        assert "localStorage.setItem" not in text, path.name


# ---------- 封面和书名签 ----------


def test_cover_is_picked_once_and_stays(m1_env):
    client, data_dir = _client(m1_env), m1_env.cfg.data_dir
    with Library(data_dir / "lecture.db") as library:
        virus = library.add_course("病毒学", CourseSettings()).id
    client.get("/")
    first = {key: course.cover for key, course in load_ui(data_dir).courses.items()}
    assert first[virus] == "virus" and set(first.values()) <= set(book_cover.COVERS)
    with Library(data_dir / "lecture.db") as library:
        library.add_course("又一门", CourseSettings())
        library.move_course(virus, -1)
    client.get("/")
    later = {key: course.cover for key, course in load_ui(data_dir).courses.items()}
    assert {key: later[key] for key in first} == first and len(later) == 3
    assert _post(client, "/ui/cover", course=virus, cover="ferment").status_code == 204
    page = client.get(f"/courses/{virus}/settings").text
    assert '<body data-cover="ferment"' in page and 'name="cover" value="ferment" checked' in page


def test_changing_the_cover_does_not_reload_the_settings_page(m1_env, monkeypatch):
    """封面在后台存：同一页上刚改的课名、刚写的要求不能因为点了一张封面就没了；没有存上要让页面知道。"""
    client, course = _client(m1_env), m1_env.course_id
    page = client.get(f"/courses/{course}/settings").text
    form = page[page.index('action="/ui/cover"'):].split(">", 1)[0]
    assert "data-auto-submit" not in form  # 有这个就是点一下整页重新打开
    script = (REPO_ROOT / "src/lecture_analyzer/web/static/lesson.js").read_text(encoding="utf-8")
    assert "fetch(covers.action" in script and "封面没有换上" in script
    monkeypatch.setattr(state_file, "write", lambda path, stored: False)
    kept = load_ui(m1_env.cfg.data_dir).course(course).cover
    other = next(cover for cover in book_cover.COVERS if cover != kept)
    assert _post(client, "/ui/cover", course=course, cover=other).status_code == 503
    assert load_ui(m1_env.cfg.data_dir).course(course).cover == kept


# ---------- 读不了、写不进去 ----------


def _full_disk(monkeypatch):
    """磁盘满了：往旁边那个临时文件里写时报错，和真的一样只写进去半截。"""
    real = Path.write_text

    def write(self, *args, **kwargs):
        if self.name in (f"{STATE_FILE}.tmp", f"{LOOKS_FILE}.tmp"):
            real(self, "{", encoding="utf-8")
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write)


@pytest.mark.parametrize("before", [False, True])
def test_every_page_opens_when_the_place_cannot_be_saved(m1_env, monkeypatch, caplog, before):
    """记不住看到哪是小事，不能让整个软件打不开：第一次打开新版、磁盘正好满了，每一页都照常。"""
    _run(m1_env)
    client, course, data_dir = _client(m1_env), m1_env.course_id, m1_env.cfg.data_dir
    if before:
        save_place(data_dir, course, view="points", at="k-1")
    kept = load_ui(data_dir)
    _full_disk(monkeypatch)
    for url in ("/", "/?sort=name", "/settings", "/add", "/jobs", f"/courses/{course}", f"/courses/{course}/settings",
                f"/courses/{course}/qa", f"/lectures/{m1_env.lecture_id}", f"/courses/{course}/review",
                f"/courses/{course}/review?mode=types&keep=1", f"/courses/{course}/review?mode=points#k-1"):
        assert client.get(url).status_code == 200, url
    assert _post(client, "/ui/place", course=course, view="types", at="k-1").status_code == 204
    assert load_ui(data_dir) == kept and "没有存上" in caplog.text  # 原来那份还在，日志里有一条
    assert not (data_dir / f"{STATE_FILE}.tmp").exists()  # 半截的不留着占地方


def _held(monkeypatch, times: int):
    """文件被别的软件占住：前 times 次读都读不了。"""
    real, left = Path.read_text, [times]

    def read(self, *args, **kwargs):
        if self.name in (STATE_FILE, LOOKS_FILE) and left[0] > 0:
            left[0] -= 1
            raise PermissionError(errno.EACCES, "另一个程序正在使用此文件")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)


def test_a_file_held_for_a_moment_does_not_wipe_everything(tmp_path, monkeypatch):
    """记位置的文件被占住时正好翻了一页：等一等再读；还是读不了就这次不存，不能把空的写回去。"""
    monkeypatch.setattr(state_file, "WAITS", (0, 0))
    save_place(tmp_path, 4, view="ai", at="a")
    save_cover(tmp_path, 5, "virus")
    save_looks(tmp_path, size="large")
    before = load_ui(tmp_path)
    with monkeypatch.context() as moment:  # 占住一小会儿
        _held(moment, 2)
        after = save_place(tmp_path, 6, view="points", at="k-1")
        assert after.course(4).at == {"ai": "a"} and after.course(5).cover == "virus" and after.course(6).at == {"points": "k-1"}
        assert load_ui(tmp_path) == after != before
    with monkeypatch.context() as moment:  # 一直占着
        _held(moment, 99)
        assert load_ui(tmp_path) == UiState()  # 页面照默认的样子打开
        save_place(tmp_path, 4, view="points", at="k-9")
        assert save_cover(tmp_path, 4, "ferment") is False  # 用户自己选的，要跟他说没存上
        assert save_looks(tmp_path, font="") is None
    assert load_ui(tmp_path) == after and load_looks(tmp_path).size == "large"


def test_covers_are_not_picked_again_when_the_file_was_held(m1_env, monkeypatch):
    """刚才读不了，以为每门课都没有封面，替它们挑了：等存的时候又读得到了，不能换掉用户自己选的。"""
    data_dir, course_id = m1_env.cfg.data_dir, m1_env.course_id
    save_cover(data_dir, course_id, "ferment")
    with Library(data_dir / "lecture.db") as library:
        course = library.course_by_id(course_id)
    assert book_cover.cover_ids(data_dir, [course], UiState()) == {course_id: "ferment"}
    assert load_ui(data_dir).course(course_id).cover == "ferment"


def test_looks_that_cannot_be_saved_are_said_so(m1_env, monkeypatch):
    client, data_dir = _client(m1_env), m1_env.cfg.data_dir
    assert _post(client, "/looks", size="large").json()["size"] == "large"
    _full_disk(monkeypatch)
    assert _post(client, "/looks", size="small").status_code == 503  # 页面脚本看到不是 200，就说一声「没有存上」
    assert load_looks(data_dir).size == "large" and client.get("/").status_code == 200


@pytest.mark.parametrize(("name", "lines"), [
    ("学", ["学"]), ("病毒学", ["病毒学"]), ("产业微生物学", ["产业微生物学"]), ("C语言程序设计", ["C语言程序设计"]),
    ("English Literature", ["English", "Literature"]), ("Molecular Biology of the Cell", ["Molecular Biology", "of the Cell"]),
    ("马克思主义基本原理概论与中国特色社会主义实践课", ["马克思主义基本原理概论与", "中国特色社会主义实践课"]),
    ("Pneumonoultramicroscopic", ["Pneumonoultramicroscopic"])])
def test_long_names_take_two_columns_without_splitting_a_word(name, lines):
    found = book_cover.title_lines(name)
    assert "".join(found).replace(" ", "") == name.replace(" ", "")
    assert len(found) == len(lines) and (found == lines or not name.isascii())


def test_slip_escapes_the_name_and_keeps_short_latin_upright():
    assert "<i>C</i>语言" in book_cover.slip("C语言") and "高等数学<i>A2</i>" in book_cover.slip("高等数学A2")
    assert "<i>" not in book_cover.slip("DNA 导论")
    assert "<i>" not in book_cover.slip("Molecular Biology of the Cell")  # 夹在英文里的短词跟着横过来，不单独立起来
    assert "&lt;b&gt;" in book_cover.slip("<b>") and "<b>" not in book_cover.slip("<b>")


def test_the_theme_is_copied_for_the_window(m1_env, monkeypatch):
    """配色以 Cookie 为准，换的时候在书库里抄一份：桌面程序开窗口时还读不到 Cookie。"""
    client, data_dir = _client(m1_env), m1_env.cfg.data_dir
    client.get("/")
    assert load_ui(data_dir).theme == Theme()  # 没选过的不抄
    client.cookies.set("lec_theme", "paper")
    client.cookies.set("lec_day", "paper")
    client.cookies.set("lec_night", "aurora")
    client.cookies.set("lec_autodark", "0")
    assert _post(client, "/ui/theme").status_code == 204
    assert load_ui(data_dir).theme == Theme("aurora", "paper", "paper")
    client.cookies.set("lec_autodark", "1")
    client.get("/")  # 以前就选好的，或者刚才没抄上的，打开首页时补上
    assert load_ui(data_dir).theme == Theme("aurora", "paper")
    save_sort(data_dir, "name")
    assert load_ui(data_dir).theme == Theme("aurora", "paper")  # 存别的不会把它冲掉
    _full_disk(monkeypatch)
    client.cookies.set("lec_theme", "mono")
    client.cookies.set("lec_day", "mono")
    assert _post(client, "/ui/theme").status_code == 204 and client.get("/").status_code == 200
    assert 'data-day="mono"' in client.get("/").text  # 写不进去，配色照换
    assert load_ui(data_dir).theme == Theme("aurora", "paper")


@pytest.mark.parametrize("stored", ["纸墨", 3, [], {"night": 1, "day": None, "chosen": "x" * 500}])
def test_a_broken_theme_is_ignored(tmp_path, stored):
    (tmp_path / STATE_FILE).write_text(json.dumps({"theme": stored}), encoding="utf-8")
    assert load_ui(tmp_path).theme == Theme()
