"""录音不在原处：要用录音的重做不开始、不动原来的状态，写出完整路径；已经卡住的能走出来。"""

from __future__ import annotations

import html
import re
from datetime import datetime

import pytest

from lecture_analyzer.job_words import remaining
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.library import LECTURE_STEPS, Library, LibraryError
from lecture_analyzer.pipeline.run import LecturesNotUpdated, RunOptions, process_lectures
from lecture_analyzer.recordings import RecordingMissing

from .conftest import make_wav
from .test_course_page import _add_lectures, _client, _form, _job, _page, _row, _todo
from .test_web import _post
from .test_web_manage import _db, _jobs


def _toast(client: TestClient, response) -> str:
    """提交以后跳回来的那一页上弹出的话。"""
    text = client.get(response.headers["location"]).text.split('id="toast"', 1)[1].split("</div>", 1)[0]
    return html.unescape(re.sub(r"<[^>]+>", "", text.split(">", 1)[1]))


def _status(env, lecture_id: int) -> dict:
    with Library(_db(env)) as library:
        return library.lecture_by_id(lecture_id).status


def _lose(env) -> None:
    """录音挪走了，中间文件也清理掉了（用户的书库就是这样）。"""
    env.media.unlink()
    for wav in env.cfg.data_dir.glob("work/lecture-*/parts/*.wav"):
        wav.unlink()


def _stuck(env, step: str = "media") -> None:
    """0.11.0 之前点过「全部从头来」留下的样子：只有这一步没做成，别的都还在。"""
    with Library(_db(env)) as library:
        library.set_step(env.lecture_id, step, "failed", f"MediaError: 找不到文件：{env.media}")


# ---------- 点「开始」的时候 ----------


@pytest.mark.parametrize("force", ["all", "media", "transcribe"])
def test_one_lecture_does_not_start_without_its_recording(m1_env, force):
    client = _client(m1_env)
    _lose(m1_env)
    before = _status(m1_env, m1_env.lecture_id)
    page = _post(client, f"/lectures/{m1_env.lecture_id}/run", force=force)
    assert _jobs(m1_env) == [] and _status(m1_env, m1_env.lecture_id) == before
    toast = _toast(client, page)
    assert "没有开始" in toast and str(m1_env.media) in toast and "只想重写笔记不需要录音" in toast


@pytest.mark.parametrize("force", ["", "extract", "slides", "validate", "integrate", "book"])
def test_other_redos_do_not_need_the_recording(m1_env, force):
    client = _client(m1_env)
    _lose(m1_env)
    _post(client, f"/lectures/{m1_env.lecture_id}/run", force=force)
    assert [job.params["force"] for job in _jobs(m1_env)] == [[force] if force else []]


def test_recording_in_place_starts_as_before(m1_env):
    client = _client(m1_env)
    _post(client, f"/lectures/{m1_env.lecture_id}/run", force="all")
    assert [job.params for job in _jobs(m1_env)] == [{"lectures": [m1_env.lecture_id], "force": ["all"]}]


def test_kept_audio_is_enough_to_transcribe_again(m1_env):
    """声音已经取出来过、中间文件还在：重新听写用不到原来的录音。"""
    client = _client(m1_env)
    m1_env.media.unlink()
    _post(client, f"/lectures/{m1_env.lecture_id}/run", force="transcribe")
    assert len(_jobs(m1_env)) == 1


def test_whole_course_does_what_it_can_and_lists_the_rest(m1_env):
    client = _client(m1_env)
    fourth, fifth = _add_lectures(m1_env, 4, 5)
    with Library(_db(m1_env)) as library:
        here = make_wav(m1_env.tmp_path / "还在.wav")
        library.conn.execute("UPDATE lecture_part SET media_path = ? WHERE lecture_id = ?", (str(here), fourth))
        library.conn.commit()
    _lose(m1_env)
    page = _post(client, f"/courses/{m1_env.course_id}/run", force="all")
    assert [job.params for job in _jobs(m1_env)] == [{"lectures": [fourth], "force": ["all"]}]
    toast = _toast(client, page)
    assert "第 4 讲开始从头重做" in toast and "第 3、5 讲没有开始" in toast and str(m1_env.media) in toast


def test_whole_course_with_nothing_left_to_do_does_not_start(m1_env):
    client = _client(m1_env)
    _add_lectures(m1_env, 4)
    _lose(m1_env)
    page = _post(client, f"/courses/{m1_env.course_id}/run", force="all")
    assert _jobs(m1_env) == []
    assert "第 3、4 讲没有开始" in _toast(client, page)


def test_after_choosing_slides_the_same_check_applies(m1_env):
    client = _client(m1_env)
    with Library(_db(m1_env)) as library:
        library.update_course(m1_env.course_id, slides="unset")
    _lose(m1_env)
    page = _post(client, f"/courses/{m1_env.course_id}/slides", then_run="1", lecture=str(m1_env.lecture_id), force="all")
    assert _jobs(m1_env) == []
    assert str(m1_env.media) in _toast(client, page)


def test_adding_a_part_is_refused_when_earlier_recordings_are_gone(m1_env):
    """接一段会让整讲重新处理：前面的录音不在了就接不上，原来做好的不能因此变成没做完。"""
    client = _client(m1_env)
    extra = make_wav(m1_env.tmp_path / "第二节.wav")
    _lose(m1_env)
    before = _status(m1_env, m1_env.lecture_id)
    page = _post(client, f"/lectures/{m1_env.lecture_id}/parts", paths=str(extra))
    assert _status(m1_env, m1_env.lecture_id) == before
    toast = _toast(client, page)
    assert "没有接上" in toast and str(m1_env.media) in toast


# ---------- 任务里（排队时录音才不见的、重试、命令行） ----------


def test_job_keeps_finished_lectures_and_goes_on(m1_env):
    _client(m1_env)
    _lose(m1_env)
    before = _status(m1_env, m1_env.lecture_id)
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        library.add_lecture(course, 4, [make_wav(m1_env.tmp_path / "第四讲.wav")])
        with pytest.raises(LecturesNotUpdated) as caught:
            process_lectures(m1_env.cfg, library, course, None, RunOptions(force=frozenset(LECTURE_STEPS)), print)
        after = library.lecture_by_id(m1_env.lecture_id).status
        assert {step: info["state"] for step, info in after.items()} == {k: v["state"] for k, v in before.items()}
        assert library.lecture(course, 4).step_state("media") == "done"
    assert "第 3 讲没有重做" in str(caught.value) and str(m1_env.media) in str(caught.value)


def test_unprocessed_lecture_says_which_recording_and_stays_unprocessed(m1_env):
    m1_env.media.unlink()
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        with pytest.raises(RecordingMissing, match="药理学3.wav"):
            process_lectures(m1_env.cfg, library, course, None, RunOptions(), print)
        assert library.lecture_by_id(m1_env.lecture_id).status == {}


# ---------- 已经卡在这一步的 ----------


@pytest.mark.parametrize("step", ["media", "transcribe"])
def test_stuck_lecture_can_keep_what_it_had(m1_env, step):
    client = _client(m1_env)
    _lose(m1_env)
    _stuck(m1_env, step)
    job_id = _job(m1_env, "run", {"lectures": [m1_env.lecture_id], "force": ["all"]}, "failed", error="找不到文件",
         created=datetime.now().isoformat(timespec="seconds"))
    url = f"/lectures/{m1_env.lecture_id}"
    notice = client.get(url).text.split('id="notice"', 1)[1].split("</form>", 1)[0]
    assert str(m1_env.media) in html.unescape(notice)
    assert f'action="{url}/keep"' in notice and "不重做了，保留原来的" in notice

    _post(client, f"{url}/keep")
    with Library(_db(m1_env)) as library:
        lecture = library.lecture_by_id(m1_env.lecture_id)
        assert all(lecture.step_state(name) in ("done", "skipped") for name in LECTURE_STEPS)
        assert remaining(library, JobStore(library).get(job_id)) == []
        assert library.notes_time(lecture.id) >= lecture.status["transcribe"]["at"]  # 旧笔记还是对着这份听写写的
    page = _page(client, m1_env)
    assert "停在第" not in page and "停下了" not in page and 'data-state="ok"' in _row(page, m1_env.lecture_id)


def test_stuck_course_can_drop_the_redo(m1_env):
    client = _client(m1_env)
    others = _add_lectures(m1_env, 4, 5)
    with Library(_db(m1_env)) as library:  # 都是以前做好的，这次还没轮到
        for lecture_id in others:
            for step in LECTURE_STEPS:
                library.set_step_extra(lecture_id, step, at="2020-01-01T00:00:00")
    _lose(m1_env)
    _stuck(m1_env)
    _job(m1_env, "run", {"lectures": [], "force": ["all"]}, "failed", error="找不到文件",
         created=datetime.now().isoformat(timespec="seconds"))
    todo = _todo(_page(client, m1_env))
    assert str(m1_env.media) in html.unescape(todo) and "不重做了，保留原来的" in todo
    action, fields = _form(todo)
    assert action == f"/courses/{m1_env.course_id}/keep"
    assert fields["lecture"] == [str(x) for x in (m1_env.lecture_id, *others)]
    client.post(action, data={**fields, "csrf": client.app.state.csrf_token}, follow_redirects=False)
    page = _page(client, m1_env)
    assert "停在第" not in page and "停下了" not in page


def test_recording_back_in_place_offers_to_go_on(m1_env):
    client = _client(m1_env)
    _stuck(m1_env)
    page = client.get(f"/lectures/{m1_env.lecture_id}").text
    notice = page.split('id="notice"', 1)[1].split('class="outline"', 1)[0]
    assert "接着做" in notice and "不重做了，保留原来的" in notice
    assert f'action="/lectures/{m1_env.lecture_id}/run"' in notice


def test_keep_is_refused_when_there_is_nothing_to_go_back_to(m1_env):
    client = _client(m1_env)
    fresh = None
    with Library(_db(m1_env)) as library:
        fresh = library.add_lecture(library.course_by_id(m1_env.course_id), 9, [m1_env.media]).id
        library.set_step(fresh, "media", "failed", f"MediaError: 找不到文件：{m1_env.media}")
    m1_env.media.unlink()
    page = client.get(f"/lectures/{fresh}").text
    notice = html.unescape(page.split('id="notice"', 1)[1].split("</form>", 1)[0])
    assert str(m1_env.media) in notice and "保留原来的" not in notice
    _post(client, f"/lectures/{fresh}/keep")
    assert _status(m1_env, fresh)["media"]["state"] == "failed"


def test_moving_to_a_course_in_another_language_needs_the_recording(m1_env):
    from lecture_analyzer.course import CourseSettings
    from lecture_analyzer.pipeline.organize import move_lecture

    _client(m1_env)
    _lose(m1_env)
    before = _status(m1_env, m1_env.lecture_id)
    with Library(_db(m1_env)) as library:
        target = library.add_course("外教课", CourseSettings(subject="药理学", teaching="en"))
        with pytest.raises(LibraryError, match="药理学3.wav"):
            move_lecture(library, m1_env.cfg.data_dir, library.lecture_by_id(m1_env.lecture_id), target)
        assert library.lecture_by_id(m1_env.lecture_id).status == before
