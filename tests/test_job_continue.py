"""重做到一半停下（进程被杀、暂停、额度用完、出错）之后接着做：重做完的讲跳过，做到一半的那一讲从没做完的步骤接着来。"""

from __future__ import annotations

import html
import json
import re

import pytest
from fastapi.testclient import TestClient

from lecture_analyzer.job_handlers import run_job
from lecture_analyzer.job_runner import JobRunner, log_path
from lecture_analyzer.jobs import Job, JobStore
from lecture_analyzer.library import LECTURE_STEPS, Library
from lecture_analyzer.llm.base import QuotaExhaustedError
from lecture_analyzer.pipeline.run import LectureRunner
from lecture_analyzer.web import create_app

from .test_rejected_notes import course  # noqa: F401 —— 4 讲都处理完的一门课
from .test_web import _post

NOTES = ("extract", "validate", "integrate", "book")  # 重写笔记要走的步骤


class _Killed(BaseException):
    """任务进程被结束：不是 Exception，流程里没有机会收尾。"""


class _Redo:
    """交一个重做任务，在指定的地方打断；ran 记下真正做了的（第几讲，哪一步）。"""

    def __init__(self, course, monkeypatch) -> None:  # noqa: F811
        self.course, self.cfg, self.db = course, course.env.cfg, course.db
        self.ran: list[tuple[int, str]] = []
        self.stop_at: tuple[int, str] | None = None
        self.error: BaseException = _Killed()
        self.runner = JobRunner(self.cfg, self.db)
        self.runner.submit = lambda job_id: None  # 只改状态，由测试自己执行
        self.client = TestClient(create_app(self.cfg), base_url="http://127.0.0.1", follow_redirects=False)
        self.client.app.state.jobs = self.runner
        for step in LECTURE_STEPS:
            monkeypatch.setattr(LectureRunner, f"_step_{step}", self._watched(step, getattr(LectureRunner, f"_step_{step}")))
        self.set_times("2000-01-01T00:00:00")  # 原来那一遍是很早以前做的

    def _watched(self, step, original):
        def run(runner):
            here = (runner.lecture.seq, step)
            if here == self.stop_at:
                raise self.error
            self.ran.append(here)
            return original(runner)
        return run

    def set_times(self, at: str | None, seqs=(1, 2, 3, 4)) -> None:
        """改写这几讲各步的完成时间；None 是没记下时间的旧书库。"""
        with Library(self.db) as library:
            for seq in seqs:
                status = library.lecture_by_id(self.course.ids[seq]).status
                for info in status.values():
                    info.pop("at", None) if at is None else info.update(at=at)
                library.conn.execute("UPDATE lecture SET status = ? WHERE id = ?", (json.dumps(status), self.course.ids[seq]))
            library.conn.commit()

    def add(self, force="extract", seqs=(1, 2, 3, 4)) -> int:
        with Library(self.db) as library:
            params = {"lectures": [self.course.ids[seq] for seq in seqs], "force": [force]}
            return JobStore(library).add(library.course_by_id(self.course.env.course_id), "run", params).id

    def run(self, job: int, stop_at=None, error: BaseException | None = None) -> Job:
        """执行这个任务，返回执行完的样子；ran 只留这一次做的。"""
        self.ran, self.stop_at, self.error = [], stop_at, error or _Killed()
        try:
            run_job(self.cfg, self.db, job)
        except _Killed:
            pass
        return self.job(job)

    def job(self, job: int) -> Job:
        with Library(self.db) as library:
            return JobStore(library).get(job)

    def set_later(self, job: int) -> None:
        """把这个任务的提交时间改到以后：之前做好的步骤，都早于它的提交时间。"""
        with Library(self.db) as library:
            library.conn.execute("UPDATE job SET created_at = '2099-01-01T00:00:00' WHERE id = ?", (job,))
            library.conn.commit()

    def newest(self) -> int:
        with Library(self.db) as library:
            return JobStore(library).latest(1)[0].id

    def reopen(self) -> None:
        """关机后重新打开：没做完的任务标为已暂停。"""
        with Library(self.db) as library:
            JobStore(library).pause_interrupted()

    def retry(self, job: int) -> int:
        assert _post(self.client, f"/jobs/{job}/retry").status_code == 303
        return self.newest()

    def page(self, url: str) -> str:
        response = self.client.get(url)
        assert response.status_code == 200
        return html.unescape(response.text)


@pytest.fixture
def redo(course, monkeypatch) -> _Redo:  # noqa: F811
    return _Redo(course, monkeypatch)


def _steps(*lectures: tuple[int, tuple[str, ...]]) -> list[tuple[int, str]]:
    return [(seq, step) for seq, steps in lectures for step in steps]


# ---------- 四种停下 ----------


@pytest.mark.parametrize("step", NOTES)
def test_killed_halfway_goes_on_from_the_unfinished_step(redo, step):
    job = redo.add()
    assert redo.run(job, (3, step)).state == "running"  # 进程没了，什么都没来得及写
    redo.reopen()
    assert redo.runner.resume(job)
    done = redo.run(job)
    assert redo.ran == _steps((3, NOTES[NOTES.index(step):]), (4, NOTES))
    assert done.state == "done" and done.result["summary"] == "接着做完了 2 讲，之前做好的 2 讲没有重来"


def test_paused_goes_on_from_the_unfinished_step(redo):
    job = redo.add("all")
    redo.run(job, (3, "slides"))
    assert redo.runner.pause(job)
    assert _post(redo.client, f"/jobs/{job}/resume").status_code == 303
    assert redo.run(job).state == "done"
    assert redo.ran == _steps((3, LECTURE_STEPS[2:]), (4, LECTURE_STEPS))


def test_quota_exhausted_then_retry_skips_finished_lectures(redo):
    job = redo.add()
    failed = redo.run(job, (3, "extract"), QuotaExhaustedError("额度用尽"))
    assert failed.state == "failed" and "额度" in failed.error
    again = redo.retry(job)
    assert again != job and redo.run(again).state == "done"
    assert redo.ran == _steps((3, NOTES), (4, NOTES))


def test_error_then_retry_goes_on_from_the_unfinished_step(redo):
    job = redo.add("transcribe")
    assert redo.run(job, (3, "validate"), RuntimeError("连不上")).state == "failed"
    assert redo.run(redo.retry(job)).state == "done"
    assert redo.ran == _steps((3, NOTES[1:]), (4, LECTURE_STEPS[1:]))


def test_worker_killed_by_shutdown_counts_as_failed_and_still_goes_on(redo):
    """关机时任务进程先被系统结束、软件还来得及收尾：标成失败，重试也只做剩下的。"""
    job = redo.add()
    redo.run(job, (3, "validate"))
    log = log_path(redo.cfg.data_dir, job)
    log.parent.mkdir(parents=True, exist_ok=True)
    redo.runner._settle(job, 1, log)
    assert "意外退出" in redo.job(job).error
    redo.run(redo.retry(job))
    assert redo.ran == _steps((3, NOTES[1:]), (4, NOTES))


def test_course_page_button_goes_on_from_the_unfinished_step(redo):
    job = redo.add()
    redo.run(job, (3, "integrate"), RuntimeError("连不上"))
    page = redo.page(f"/courses/{redo.course.env.course_id}")
    todo = page[page.index('data-live="todo"'):page.index('data-live="lecs"')]
    assert "接着做剩下的 2 讲" in todo
    fields: dict[str, list[str]] = {}
    for name, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', todo):
        if name != "csrf":
            fields.setdefault(name, []).append(value)
    assert _post(redo.client, f"/courses/{redo.course.env.course_id}/run", **fields).status_code == 303
    assert redo.run(redo.newest()).state == "done"
    assert redo.ran == _steps((3, NOTES[2:]), (4, NOTES))


# ---------- 停了不止一次、重新点重做 ----------


def test_stopped_again_after_going_on(redo):
    """重试的那次又停下：第一次、第二次做好的都算数。"""
    first = redo.add()
    redo.run(first, (2, "validate"), RuntimeError("连不上"))
    second = redo.retry(first)
    redo.run(second, (4, "extract"))
    redo.set_later(second)
    redo.reopen()
    assert redo.runner.resume(second)
    redo.run(second, (4, "book"), QuotaExhaustedError("额度用尽"))
    assert redo.ran == _steps((4, NOTES[:-1]))
    third = redo.retry(second)
    redo.set_later(third)
    redo.run(third)
    assert redo.ran == [(4, "book")]
    with Library(redo.db) as library:  # 前两次没做成的后来都做完了：「全部重试」不再交一遍
        assert JobStore(library).retry_candidates() == []


def test_asking_to_redo_again_redoes_everything(redo):
    job = redo.add()
    redo.run(job, (3, "extract"))
    redo.reopen()
    course_id = redo.course.env.course_id
    ids = [str(value) for value in redo.course.ids.values()]
    assert _post(redo.client, f"/courses/{course_id}/run", lecture=ids, force="extract").status_code == 303
    fresh = redo.newest()
    assert fresh != job and redo.run(fresh).state == "done"
    assert redo.ran == _steps(*((seq, NOTES) for seq in (1, 2, 3, 4)))
    redo.runner.resume(job)  # 停着的那一个再接着做：都重做过了，不再写一遍
    assert redo.run(job).result["unchanged"] and redo.ran == []


def test_lecture_whose_recording_was_missing_is_tried_again(redo):
    """录音不在、没有重做的讲：录音放回来后点重试，要真的去做它。"""
    media = redo.course.env.media
    away = media.with_suffix(".away")
    job = redo.add("all")
    media.rename(away)
    assert "没有重做" in redo.run(job).error and redo.ran == []
    away.rename(media)
    assert redo.run(redo.retry(job)).state == "done"
    assert redo.ran == _steps(*((seq, LECTURE_STEPS) for seq in (1, 2, 3, 4)))


def test_lecture_the_user_kept_is_not_redone(redo):
    """停下以后用户说「不重做了，保留原来的」的讲，接着做时不碰它，旁边也写明。"""
    job = redo.add("all")
    redo.run(job, (3, "media"), RuntimeError("读不出来"))
    assert _post(redo.client, f"/lectures/{redo.course.ids[3]}/keep").status_code == 303
    for text in _said(redo, job):
        assert "第 1、2 讲已经重做好，不会重来。第 3 讲从「给考点分章」接着做。还有 1 讲要从头重做：第 4 讲。" in text
    again = redo.retry(job)
    redo.run(again, (4, "media"), RuntimeError("读不出来"))
    assert redo.ran == _steps((3, NOTES[2:]))  # 前面的讲更新过，只补分章和成册
    for text in _said(redo, again):
        assert "第 1、2 讲已经重做好，不会重来。第 3 讲保留原来的，不重做。还有 1 讲要从头重做：第 4 讲。" in text


def test_course_page_leaves_other_unfinished_lectures_for_later(redo):
    """以前另有一讲只差最后几步：接着做这次的重做时不带上它，免得它跟着从头重写笔记。"""
    with Library(redo.db) as library:
        library.set_step(redo.course.ids[1], "integrate", "failed", "连不上")
    job = redo.add(seqs=[3, 4])
    redo.run(job, (3, "extract"), RuntimeError("额度用尽"))
    page = redo.page(f"/courses/{redo.course.env.course_id}")
    todo = page[page.index('data-live="todo"'):page.index('data-live="lecs"')]
    assert "停在第 3 讲" in todo and "接着做剩下的 2 讲" in todo
    assert re.findall(r'name="lecture" value="(\d+)"', todo) == [str(redo.course.ids[seq]) for seq in (3, 4)]


def test_going_on_must_name_a_redo_of_this_course(redo):
    job = redo.add()
    run = f"/courses/{redo.course.env.course_id}/run"
    ids = [str(redo.course.ids[4])]
    assert _post(redo.client, run, lecture=ids, force="all", job=str(job)).status_code == 400
    assert _post(redo.client, run, lecture=ids, force="extract", job="x").status_code == 400
    assert redo.newest() == job


def test_recording_already_reread_is_not_needed_any_more(redo):
    """从头重做，声音已经重新取出来了：原来的录音这时不在也能接着做。"""
    job = redo.add("all", seqs=[3])
    redo.run(job, (3, "extract"), RuntimeError("连不上"))
    redo.course.env.media.unlink()
    assert redo.run(redo.retry(job)).state == "done"
    assert redo.ran == _steps((3, NOTES))


# ---------- 按钮旁边的话 ----------


def _said(redo: _Redo, job: int) -> list[str]:
    """处理记录里那一条，和单独一页，写在按钮旁边的话。"""
    row = next(part for part in redo.page("/jobs").split("<li class=")[1:] if f'id="job-{job}"' in part)
    return [row.split("</li>", 1)[0], redo.page(f"/jobs/{job}")]


@pytest.mark.parametrize("how", ["暂停", "出错"])
def test_words_beside_the_button_match_what_happens(redo, how):
    job = redo.add()
    if how == "暂停":
        redo.run(job, (3, "validate"))
        redo.reopen()
    else:
        redo.run(job, (3, "validate"), RuntimeError("连不上"))
    for text in _said(redo, job):
        assert "第 1、2 讲已经重做好，不会重来。" in text
        assert "第 3 讲从「核对老师的话」接着做。" in text
        assert "还有 1 讲要从「写笔记」起重做：第 4 讲。" in text


def test_old_library_without_times_says_how_many_come_again(redo):
    """旧书库里没记下时间的：看不出重做过没有，按没做算，写明会重来几讲，也真的重来几讲。"""
    job = redo.add()
    redo.run(job, (3, "validate"))
    redo.set_times(None, seqs=(1, 2))
    redo.reopen()
    for text in _said(redo, job):
        assert "还有 3 讲要从「写笔记」起重做：第 1、2、4 讲。" in text and "已经重做好" not in text
    todo = redo.page(f"/courses/{redo.course.env.course_id}")
    assert "还有 3 讲要从「写笔记」起重做：第 1、2、4 讲。" in todo
    assert redo.runner.resume(job) and redo.run(job).state == "done"
    assert [seq for seq, step in redo.ran if step == "extract"] == [1, 2, 4]


def test_jobs_page_no_longer_says_everything_is_redone(redo):
    job = redo.add()
    redo.run(job, (3, "extract"), RuntimeError("连不上"))
    page = redo.page("/jobs")
    assert "全部再试一次（1）" in page and "做完的讲也会再做一遍" not in page
    assert "做好的讲不会重来" in page
