"""一讲页：页顶那一条提示、老师原话的位置、底部时间轴、「管理这一讲」，和「这段不是本课内容」的确认与撤销。"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from lecture_analyzer.asr.base import Segment
from lecture_analyzer.library import Library, PageRef
from lecture_analyzer.materials import MaterialStore
from lecture_analyzer.pipeline.coverage import library_coverage, long_gaps
from lecture_analyzer.web import lecture_page

from .conftest import REPO_ROOT, dialog
from .test_input_truncation import _notes, _save_incomplete
from .test_course_page import _client, _job
from .test_web import _post
from .test_web_manage import _db


def _page(client: TestClient, env, query: str = "") -> str:
    response = client.get(f"/lectures/{env.lecture_id}{query}")
    assert response.status_code == 200
    return response.text


def _notice(page: str) -> str:
    """页顶那一条提示；没有提示时只剩空壳。"""
    return re.split(r'<article|<section|</main>', page.split('<div id="notice"', 1)[1])[0]


def _lost(page: str) -> list[tuple[str, str]]:
    """播放条上的斜纹段：（样式名, 鼠标停上去写的字，不要前面的起止时间）。"""
    return [(name, title.split("，", 1)[-1]) for name, title in re.findall(r'<i class="(lost[^"]*)"[^>]*title="([^"]*)"', page)]


def _lines(env, lines: list[tuple[int, int, str]], points: list[int]) -> None:
    with Library(_db(env)) as library:
        library.replace_segments(env.lecture_id, [Segment(start, end, text) for start, end, text in lines])
        library.save_notes(env.lecture_id, _notes(points), "fake", "fake-model")


def _confirm(client: TestClient, env, **fields):
    return _post(client, f"/lectures/{env.lecture_id}/coverage/confirm", **fields)


# ---------- 正文 ----------


def test_quotes_sit_under_their_point_and_unverified_ones_are_marked(m1_env):
    page = _page(_client(m1_env), m1_env)
    note = page.split('id="kp-1"', 1)[1].split("</article>", 1)[0]
    assert '<p class="said"><span class="hl">这个期末一定会考</span></p>' in note  # 说到考试的涂黄
    assert "<span>说到考试</span>" in note
    good, bad = note.split("编造的一句话", 1)
    assert "这句没和录音核对上" not in good and '<span class="bad unchecked">这句没和录音核对上，听一下再信</span>' in bad
    for gone in ("●", "○", "校验", "未找到原话", 'class="lang"'):  # 强度圆点、校验一列、每句前的语言都去掉了
        assert gone not in page.split('<div class="notes"', 1)[1].split("</main>", 1)[0]
    timeline = page.split('id="timeline"', 1)[1].split("</div>", 1)[0]
    assert 'title="这个期末一定会考"' in timeline and "编造的一句话" not in timeline  # 没核对上的不往时间轴上标


def test_quotes_without_a_point_are_not_dropped(m1_env, monkeypatch):
    client = _client(m1_env)
    monkeypatch.setattr(lecture_page, "_signal_notes", lambda memory, lecture, notes, signals: [None] * len(signals))
    page = _page(client, m1_env)
    assert "<h2>老师还说过</h2>" in page and "这个期末一定会考" in page.split('id="other-quotes"', 1)[1]


def test_outline_is_kept_and_folded(m1_env):
    page = _page(_client(m1_env), m1_env)
    assert '<details class="fold outline" id="outline"><summary>大纲，2 条</summary>' in page
    assert page.index('id="outline"') > page.rindex('id="kp-')  # 折着放在笔记后面，一打开先看到正文


# ---------- 缺内容的几种提示 ----------


def test_missing_tail_offers_fill_look_and_confirm(m1_env):
    client = _client(m1_env)
    _save_incomplete(m1_env, points=[1])
    page = _page(client, m1_env)
    notice = _notice(page)
    assert "笔记缺 00:01 之后的一段" in notice and "笔记只写到这里，录音共 00:20" in notice
    assert 'name="force" value="extract"' in notice and '<button class="btn line">补上</button>' in notice and "btn go" not in notice
    assert "写好以前旧的照常能看" in notice.split('data-confirm="', 1)[1].split('"', 1)[0]  # 会把笔记重写一遍，先问一句
    assert re.search(r'data-t="1000" data-still data-view-to="said">先看老师的话</button>', notice)
    assert 'data-dialog="not-lesson">这段不是这门课的</button>' in notice
    assert _lost(page) == [("lost", "没写进笔记")]
    ask = dialog(page, "not-lesson")
    assert "下课忘了关录音" in ask and "录进了别的课" in ask and ask.count("required") == 2 and "checked" not in ask


def test_missing_middle_says_where(m1_env):
    client = _client(m1_env)
    _save_incomplete(m1_env, points=[1, 20])
    page = _page(client, m1_env)
    assert "笔记缺中间一段：00:01–00:19" in _notice(page) and "前后都写了" in _notice(page)
    assert 'name="end_ms" value="19000"' in dialog(page, "not-lesson")


@pytest.mark.parametrize(("points", "title"), [([], "还没有写出笔记"), ([999], "笔记里没有一句来自录音")])
def test_no_evidence_cannot_be_confirmed_away(m1_env, points, title):
    client = _client(m1_env)
    _save_incomplete(m1_env, points=points)
    page = _page(client, m1_env)
    assert title in _notice(page) and "重写笔记" in _notice(page)
    assert "不是这门课的" not in page and "先看老师的话</button>" not in _notice(page)
    assert _confirm(client, m1_env, start_ms="0", end_ms="", reason="left_on").status_code == 303
    assert "这一讲刚更新过，没有确认" in _page(client, m1_env)
    assert title in _notice(_page(client, m1_env))


def test_long_gap_below_threshold_only_shows_on_the_timeline(m1_env):
    client = _client(m1_env)
    lines = [(i * 60_000, (i + 1) * 60_000, "课" * (10 if 5 <= i < 17 else 200)) for i in range(30)]
    _lines(m1_env, lines, [*range(1, 6), *range(18, 31)])
    page = _page(client, m1_env)
    assert "strip-note" not in _notice(page) and "不是这门课的" not in page
    assert _lost(page) == [("lost", "没写进笔记")] and 'title="05:00–17:00，没写进笔记"' in page
    with Library(_db(m1_env)) as library:
        assert long_gaps(library, m1_env.lecture_id) == [(300_000, 1_020_000)]


def test_timeline_uses_the_longer_of_recording_and_transcript(m1_env):
    """有的讲最后一句比录音时长还晚：按大的那个画，黄点和斜纹不会画到外面。"""
    client = _client(m1_env)
    _lines(m1_env, [(i * 1000, (i + 1) * 1000, "课" * 200) for i in range(40)], list(range(1, 21)) + [21, 22, 23, 24, 25])
    page = _page(client, m1_env)
    assert 'data-total="40000"' in page and _lost(page) == [("lost", "没写进笔记")]
    left, width = map(float, re.search(r'class="lost" style="left: ([\d.]+)%; width: ([\d.]+)%"', page).groups())
    assert left == 62.5 and left + width == 100


# ---------- 这段不是本课内容 ----------


def test_confirming_silences_every_page_and_undo_brings_it_back(m1_env):
    client = _client(m1_env)
    _save_incomplete(m1_env, points=[1])
    done = _confirm(client, m1_env, start_ms="1000", end_ms="", reason="left_on")
    assert done.status_code == 303 and done.headers["location"] == f"/lectures/{m1_env.lecture_id}"
    page = _page(client, m1_env)
    assert "这一段以后不提醒了" in page and "strip-note" not in _notice(page)
    assert _lost(page) == [("lost off", "你确认过，不是这门课的")]
    course = client.get(f"/courses/{m1_env.course_id}").text
    assert "缺一段" not in course and 'data-state="gap"' not in course and "不是这门课的" not in course
    assert "缺一段" not in client.get("/").text

    record = dialog(page, "manage").split('id="processing"', 1)[1]
    assert "00:01 之后不是这门课的（下课忘了关录音）" in record
    number = re.search(r'name="record" value="(\d+)"', record).group(1)
    _post(client, f"/lectures/{m1_env.lecture_id}/coverage/undo", record=number)
    page = _page(client, m1_env)
    assert "已撤销，页顶会接着说" in page and ">补上</button>" in _notice(page)
    _post(client, f"/lectures/{m1_env.lecture_id}/coverage/undo", record=number)
    assert "这一条已经撤销过了，没有改动" in _page(client, m1_env)


def test_confirming_one_part_still_reports_another(m1_env):
    """只管确认的那一段：别处还有一大段没写进笔记时照样提示。"""
    client = _client(m1_env)
    _lines(m1_env, [(i * 1000, (i + 1) * 1000, "课" * 200) for i in range(50)], [1, 20, 21])
    assert "笔记缺 00:21 之后的一段" in _notice(_page(client, m1_env))
    _confirm(client, m1_env, start_ms="21000", end_ms="", reason="other_course")
    assert "笔记缺中间一段：00:01–00:19" in _notice(_page(client, m1_env))


def test_confirmation_expires_with_a_new_transcript(m1_env):
    client = _client(m1_env)
    _save_incomplete(m1_env, points=[1])
    _confirm(client, m1_env, start_ms="1000", end_ms="", reason="left_on")
    _save_incomplete(m1_env, points=[1], step_ms=1001)
    page = _page(client, m1_env)
    assert "笔记缺 00:01 之后的一段" in _notice(page) and "是你确认过的" not in page
    with Library(_db(m1_env)) as library:
        assert library_coverage(library, m1_env.lecture_id).incomplete


def test_confirm_refuses_a_stale_page_and_bad_input(m1_env):
    client = _client(m1_env)
    _save_incomplete(m1_env, points=[1])
    _confirm(client, m1_env, start_ms="500", end_ms="", reason="left_on")  # 页面打开以后笔记又变了
    page = _page(client, m1_env)
    assert "这一讲刚更新过，没有确认" in page and ">补上</button>" in _notice(page)
    assert _confirm(client, m1_env, start_ms="1000", end_ms="", reason="随便").status_code == 400
    assert _confirm(client, m1_env, start_ms="-1", end_ms="", reason="left_on").status_code == 400
    assert client.post(f"/lectures/{m1_env.lecture_id}/coverage/confirm", data={"start_ms": "1000"}).status_code == 403


# ---------- 其他情况的提示 ----------


def test_running_and_stopped_lectures_say_so(m1_env):
    client = _client(m1_env)
    _save_incomplete(m1_env, points=[1])
    job = _job(m1_env, "run", {"lectures": [m1_env.lecture_id], "force": ["extract"]}, "running",
               progress="第 3 讲 「整理笔记」")
    page = _page(client, m1_env)
    assert 'data-state="running"' in page and "正在写笔记，不用等它。第 4 步，共 7 步" in _notice(page)
    assert "<form" not in _notice(page)  # 正在做的时候不催
    with Library(_db(m1_env)) as library:
        library.conn.execute("DELETE FROM job WHERE id = ?", (job,))
        library.set_step(m1_env.lecture_id, "extract", "failed", "模拟失败")
    notice = _notice(_page(client, m1_env))
    assert "这一讲停下了" in notice and 'class="btn go">接着做' in notice and 'name="force"' not in notice


# ---------- 播放条 ----------


def test_player_sits_at_the_bottom_with_speed_and_follow(m1_env):
    page = _page(_client(m1_env), m1_env)
    bar = page.split('id="player-bar"', 1)[1]
    assert page.index('id="transcript"') < page.index('id="player-bar"') < page.index("</main>")
    for piece in ('id="player"', 'id="play"', 'data-rate="1.5"', 'id="follow-playback" checked', "跟着走", 'id="mute"'):
        assert piece in bar
    assert 'id="marked-only"' in page and "在老师的话里找" in page and "看画面" not in page
    said = page.split('id="transcript"', 1)[1].split("</ol>", 1)[0]
    assert 'tabindex="0"' in said and 'class="hl"' in said  # 点哪句放哪句；说到考试的那一句涂黄
    assert 'class="time" data-t="2000"' in page.split('id="kp-1"', 1)[1]  # 小标题旁边就能从那里放


def test_missing_recording_still_reads(m1_env):
    client = _client(m1_env)
    m1_env.media.unlink()
    page = _page(client, m1_env)
    assert 'id="player' not in page and 'id="play"' not in page and 'id="timeline"' not in page  # 用不了的不露面
    assert "can-play" not in page and 'data-t="2000" data-still data-view-to="said">看老师怎么说</button>' in page
    where = dialog(page, "manage").split('id="files"', 1)[1]
    assert "放回去就能听" in where and str(m1_env.media.resolve()) in where  # 原来在哪，管理里写着


# ---------- 管理这一讲 ----------


def test_manage_dialog_holds_every_former_section(m1_env):
    page = _page(_client(m1_env), m1_env)
    manage, url = dialog(page, "manage"), f"/lectures/{m1_env.lecture_id}"
    for action in ("edit", "run", "pages", "parts", "tags", "delete"):
        assert action == "pages" or f'action="{url}/{action}"' in manage
    for anchor in ("organize", "processing"):  # 旧网址里的锚点还在，脚本会打开弹窗
        assert f'id="{anchor}"' in manage
    redo = manage.split('id="redo"', 1)[1].split("</form>", 1)[0]
    assert re.findall(r'type="(\w+)" name="force"', redo) == ["radio"] * 9 and redo.count("checked") == 1
    assert str(m1_env.media.resolve()) in manage and "fake-model" in manage
    assert "课程记忆" not in page and "上架" not in page


def test_manual_slides_can_go_back_to_automatic(m1_env):
    client = _client(m1_env)
    with Library(_db(m1_env)) as library:
        store = MaterialStore(library)
        course = library.course_by_id(m1_env.course_id)
        material = store.add(course, "slides", "第一章.pdf", "第一章.pdf")
        store.set_lecture_pages(m1_env.lecture_id, [PageRef(material.id, 1)], "manual")
    manage = dialog(_page(client, m1_env), "manage")
    assert "这是你指定的" in manage and "改回自动找" in manage and 'name="mode" value="auto"' in manage


def test_tags_can_be_removed_from_the_dialog(m1_env):
    client = _client(m1_env)
    added = _post(client, f"/lectures/{m1_env.lecture_id}/tags", tag="期末重点")
    assert added.headers["location"].endswith("#organize")  # 回来时弹窗还开着
    page = _page(client, m1_env)
    assert '<span class="tag">期末重点</span>' in page and 'aria-label="去掉标签「期末重点」"' in dialog(page, "manage")
    _post(client, f"/lectures/{m1_env.lecture_id}/tags/remove", tag="期末重点")
    assert "期末重点</span>" not in _page(client, m1_env)


def test_opening_at_a_time_switches_to_what_was_said_first(m1_env):
    """?t= 打开时要先换到「老师的话」才滚得到那一句：换着看的脚本必须排在播放的脚本前面。"""
    page = _page(_client(m1_env), m1_env, "?t=2000")
    assert page.index("/static/lecture.js") < page.index("/static/reader.js")
    static = REPO_ROOT / "src/lecture_analyzer/web/static"
    assert '"lec:view"' in (static / "lecture.js").read_text(encoding="utf-8")
    assert 'new CustomEvent("lec:view", { detail: "said" })' in (static / "reader.js").read_text(encoding="utf-8")


def test_redo_asks_first_when_it_replaces_the_notes(m1_env):
    """重做会换掉现在的笔记：选了那几种，交之前先问一句；按钮不是实心的。"""
    redo = dialog(_page(_client(m1_env), m1_env), "manage").split('id="redo"', 1)[1].split("</form>", 1)[0]
    assert 'data-ask="重做会换掉现在的笔记，有时会变少。确定吗？"' in redo and "btn go" not in redo
    script = (REPO_ROOT / "src/lecture_analyzer/web/static/lesson.js").read_text(encoding="utf-8")
    assert "form.dataset.confirm = form.dataset.ask" in script
