"""整门课重做时，某一讲的新笔记被拒、保留旧笔记：后面的讲照常处理，全部处理完再报告（全部离线）。"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from lecture_analyzer.asr.base import Segment
from lecture_analyzer.cli import app as cli_app
from lecture_analyzer.job_handlers import run_job
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.knowledge import CourseMemory
from lecture_analyzer.library import Library, error_text
from lecture_analyzer.llm import LLMError, QuotaExhaustedError, Usage
from lecture_analyzer.llm.harness import HarnessCancelled
from lecture_analyzer.parallel import ParallelStopped
from lecture_analyzer.pipeline import run as run_module
from lecture_analyzer.pipeline.exam_plan import AwaitingExamPlan
from lecture_analyzer.pipeline.run import (
    LecturesNotUpdated, NotesRejected, RunOptions, process_lectures, rebuild_course,
)
from lecture_analyzer.web import create_app

from .conftest import RoutingProvider, dialog
from .test_jobs import _run_inline
from .test_round4_speed import _draft_plan
from .test_web import _post

ALL = list(range(1, 101))
EXTRACT = RunOptions(force=frozenset({"extract"}))


def _notes(seq: int, tag: str, cited: list[int]) -> dict:
    """第 seq 讲的笔记：一个本讲独有的知识点，一个和相邻讲共有的知识点。"""
    return {
        "title": f"{tag}第{seq}讲", "outline": [], "examples": [], "homework": [],
        "knowledge_points": [
            {"name": name, "summary_md": f"{tag}要点{seq}", "slide_pages": [], "segment_ids": cited, "minutes": 5,
             "question_types": []}
            for name in (f"{tag}概念{seq}", f"共同概念{seq // 2}")
        ],
        "signals": [{"type": "emphasis", "knowledge_point": f"{tag}概念{seq}", "strength": 2, "quote": f"第{seq}讲第1句",
                     "meaning": "", "segment_ids": [1], "slide_pages": []}],
    }


def _integration(seq: int, text: str) -> dict:
    keys = re.findall(r"K(\d+)", text)
    return {
        "knowledge_points": [{"note_kp": i, "target": "new", "name": "", "chapter": f"章{seq % 2}", "role": "first",
                              "aliases": []} for i in (1, 2)],
        "signals": [{"signal": 1, "note_kp": 1}],
        "references": [{"note_kp": 1, "target": f"K{keys[0]}", "lecture_seq": seq - 1, "relation": "builds_on",
                        "explanation": f"联系{seq}", "segment_ids": [2]}] if keys and seq > 1 else [],
    }


@pytest.fixture
def course(m1_env, monkeypatch):
    """4 讲都处理完的一门课，每讲 100 句、每句 1 分钟约 100 字。

    course.replies[讲次] 指定重做时这一讲整理笔记的结果（字典或要抛出的异常），没指定的讲给出完整的新笔记。
    course.extracted 记录重做时整理过哪几讲。
    """
    state = SimpleNamespace(env=m1_env, replies={}, extracted=[], redo=False, db=m1_env.cfg.data_dir / "lecture.db")

    class Provider(RoutingProvider):
        def _complete(self, parts, *, system, schema, effort, max_tokens):
            text = "\n".join(part.text for part in parts)
            if schema.__name__ == "IntegrationResult":
                reply = _integration(int(re.search(r"请按要求输出第 (\d+) 讲", text)[1]), text)
            else:
                seq = int(re.search(r"第(\d+)讲第1句", text)[1])
                reply = _notes(seq, "新" if state.redo else "旧", ALL)
                if state.redo:
                    state.extracted.append(seq)
                    reply = state.replies.get(seq, reply)
            if isinstance(reply, BaseException):
                raise reply
            return json.dumps(reply, ensure_ascii=False), Usage(input_tokens=1, output_tokens=1)

    def transcribe(wav, hotwords=()):
        seq = seqs[int(re.search(r"lecture-(\d+)", str(wav))[1])]
        return [Segment(i * 60_000, (i + 1) * 60_000, f"第{seq}讲第{i + 1}句" + "课" * 95) for i in range(100)]

    monkeypatch.setattr(run_module, "create_provider",
                        lambda profile: Provider({}, profile.model_copy(update={"model": "fake-model"})))
    monkeypatch.setattr(m1_env.asr, "transcribe", transcribe)
    with Library(state.db) as library:
        library.delete_lecture(m1_env.lecture_id)
        target = library.course_by_id(m1_env.course_id)
        state.ids = {seq: library.add_lecture(target, seq, [m1_env.media]).id for seq in range(1, 5)}
        seqs = state.seqs = {lecture_id: seq for seq, lecture_id in state.ids.items()}
        m1_env.lecture_id = state.ids[1]  # 原来那一讲已删除，共用的辅助函数改用第 1 讲
        assert process_lectures(m1_env.cfg, library, target, None, RunOptions(), lambda _: None) == 4
    state.redo = True
    return state


def _redo(course, options: RunOptions = EXTRACT, seqs: list[int] | None = None) -> str:
    """重做整门课（或 seqs 这几讲），返回最后的报错（没有报错时为空串）；其他类型的异常照常抛出。"""
    with Library(course.db) as library:
        target = library.course_by_id(course.env.course_id)
        chosen = None if seqs is None else [library.lecture_by_id(course.ids[seq]) for seq in seqs]
        try:
            process_lectures(course.env.cfg, library, target, chosen, options, lambda _: None)
        except LecturesNotUpdated as exc:
            return str(exc)
    return ""


def _memory(course) -> tuple:
    """课程知识点体系、跨讲联系和各讲整合日志。"""
    with Library(course.db) as library:
        memory = CourseMemory(library)
        target = library.course_by_id(course.env.course_id)
        return (memory.tree(target), memory.course_references(target),
                [memory.log(lecture_id) for lecture_id in course.ids.values()])


def _states(course, step: str) -> list[str]:
    with Library(course.db) as library:
        return [library.lecture_by_id(lecture_id).step_state(step) for lecture_id in course.ids.values()]


def _expected_memory(course, rejected: list[int]) -> tuple:
    """对照：被拒的讲恰好产出和旧笔记一样的内容时，应该得到的课程记忆。"""
    course.replies = {seq: _notes(seq, "旧", ALL) for seq in rejected}
    assert _redo(course) == ""
    return _memory(course)


@pytest.mark.parametrize("rejected", [[1], [2], [2, 3]], ids=["第一讲", "中间一讲", "连续两讲"])
def test_later_lectures_continue_and_memory_matches_kept_notes(course, rejected):
    course.replies = {seq: _notes(seq, "坏", [1, 2, 3]) for seq in rejected}
    message = _redo(course)
    names = "、".join(map(str, rejected))
    assert message.startswith(
        f"第 {names} 讲没有更新，仍是原来的笔记；其余 {4 - len(rejected)} 讲已处理完成。"
        "想再重做这几讲，点「再试一次」就行，已经重做好的讲不会重来。"
    )
    assert all(f"第 {seq} 讲：这次整理漏掉了 03:00 之后的内容" in message for seq in rejected)
    assert "还没有重新分章" not in message
    assert course.extracted == [1, 2, 3, 4]
    assert _states(course, "extract") == ["failed" if seq in rejected else "done" for seq in course.ids]
    for step in ("validate", "integrate", "book"):
        assert _states(course, step) == ["done"] * 4
    with Library(course.db) as library:
        titles = [library.notes(lecture_id).title for lecture_id in course.ids.values()]
    assert titles == [f"{'旧' if seq in rejected else '新'}第{seq}讲" for seq in course.ids]
    assert _memory(course) == _expected_memory(course, rejected)


def test_rejected_last_lecture_says_memory_needs_rebuild(course):
    """最后一讲被拒：没有后面的讲带它整合，报告里要说明；按提示重建之后，课程记忆是完整的。"""
    course.replies = {4: _notes(4, "坏", [1, 2, 3])}
    message = _redo(course)
    assert message.startswith("第 4 讲没有更新，仍是原来的笔记；其余 3 讲已处理完成。")
    assert "第 4 讲的知识点还没有重新分章：在课程页点「重新分章」" in message
    assert _states(course, "integrate") == ["done", "done", "done", "stale"]
    with Library(course.db) as library:
        rebuild_course(course.env.cfg, library, library.course_by_id(course.env.course_id), report=lambda _: None)
    assert _memory(course) == _expected_memory(course, [4])


@pytest.mark.parametrize("state", ["failed", ""], ids=["上次整合失败", "还没整合"])
def test_rejected_last_lecture_not_integrated_before_is_also_reported(course, state):
    course.replies = {4: _notes(4, "坏", [1, 2, 3])}
    with Library(course.db) as library:
        library.set_step(course.ids[4], "integrate", state)
    assert "第 4 讲的知识点还没有重新分章" in _redo(course)
    assert _states(course, "integrate") == ["done", "done", "done", state]


def test_continue_redoes_only_rejected_lectures_and_retry_redoes_all(course):
    """核对提示里的说法：「接着处理」只重新整理被拒的讲，「重试」（同样的参数）整门重做。"""
    course.replies = {2: _notes(2, "坏", [1, 2, 3])}
    failed = _run_inline(course.env, "run", {"force": ["extract"]})
    course.replies, course.extracted = {}, []
    assert _run_inline(course.env, "run", {}).state == "done"
    assert course.extracted == [2]
    for step in ("extract", "validate", "integrate", "book"):
        assert _states(course, step) == ["done"] * 4
    after_continue = _memory(course)

    course.extracted = []
    assert _run_inline(course.env, "run", failed.params).state == "done"
    assert course.extracted == [1, 2, 3, 4]
    assert _memory(course) == after_continue


def test_continue_on_lecture_panel_redoes_only_that_lecture(course):
    course.replies = {2: _notes(2, "坏", [1, 2, 3])}
    _redo(course)
    course.replies, course.extracted = {}, []
    assert _run_inline(course.env, "run", {"lectures": [course.ids[2]]}).state == "done"
    assert course.extracted == [2]


def test_retry_hint_matches_what_retry_does(course):
    """重试只再做没更新的几讲；没有强制重做时，重试本来就只做没完成的，不提示。"""
    course.replies = {2: _notes(2, "坏", [1, 2, 3])}
    assert "其余 1 讲已处理完成。想再重做这几讲，点「再试一次」就行，已经重做好的讲不会重来。" in _redo(course, seqs=[2, 3])
    with Library(course.db) as library:
        library.reset_steps(course.ids[3], ["extract"])
    message = _redo(course, RunOptions())
    assert "其余 2 讲已处理完成。" in message and "重试」" not in message
    assert "点「重试」" not in _redo(course, seqs=[2])  # 没有别的讲处理完：不用提示怎么只重做这几讲


def test_lecture_page_run_leaves_unprocessed_lectures_alone(course):
    """讲次页「重做」里的「接着处理」只做那一讲；整门课一起处理会把没处理过的第 5 讲也做了。"""
    with Library(course.db) as library:
        fresh = library.add_lecture(library.course_by_id(course.env.course_id), 5, [course.env.media]).id
    course.seqs[fresh] = 5
    course.replies = {2: _notes(2, "坏", [1, 2, 3])}
    assert "第 2 讲没有更新" in _redo(course, seqs=[2, 3])
    course.replies, course.extracted = {}, []

    client = TestClient(create_app(course.env.cfg), base_url="http://127.0.0.1", follow_redirects=False)
    redo = dialog(client.get(f"/lectures/{course.ids[2]}").text, "manage").split('id="redo"', 1)[1].split("</form>", 1)[0]
    assert '<button class="btn line">开始重做</button>' in redo and 'name="force" value="" checked' in redo
    _post(client, f"/lectures/{course.ids[2]}/run", force="")  # 默认选项「接着处理」
    with Library(course.db) as library:
        job = JobStore(library).latest(1)[0]
    run_job(course.env.cfg, course.db, job.id)
    with Library(course.db) as library:
        assert JobStore(library).get(job.id).state == "done"
        assert course.extracted == [2] and library.lecture_by_id(fresh).status == {}

    assert _run_inline(course.env, "run", {}).state == "done"
    assert course.extracted == [2, 5]


class _Killed(BaseException):
    """模拟暂停时任务子进程被结束：不是 Exception，流程里没有机会收尾。"""


@pytest.mark.parametrize("force", [["extract"], []], ids=["强制重做", "没有强制重做"])
def test_resume_goes_on_where_it_stopped(course, force):
    """核对暂停说明里的说法：做到第 3 讲时暂停再继续，都从第 3 讲接着做。"""
    course.replies = {3: _Killed()}
    with Library(course.db) as library:
        for lecture_id in course.ids.values():
            if not force:
                library.reset_steps(lecture_id, ["extract", "validate", "integrate", "book"])
            else:
                library.set_step_extra(lecture_id, "extract", at="2000-01-01T00:00:00")  # 原来的笔记早就写好了
        job = JobStore(library).add(library.course_by_id(course.env.course_id), "run", {"force": force})
    with pytest.raises(_Killed):
        run_job(course.env.cfg, course.db, job.id)
    assert course.extracted == [1, 2, 3]
    course.replies, course.extracted = {}, []
    with Library(course.db) as library:
        assert JobStore(library).pause(job.id) and JobStore(library).resume(job.id)
    run_job(course.env.cfg, course.db, job.id)
    assert course.extracted == [3, 4]


def test_paused_job_texts_say_finished_lectures_are_kept(course):
    """任务页的说明和「关掉软件时暂停」的进度说明都照实说：点「继续」是接着做，做好的讲不会再做一遍。"""
    with Library(course.db) as library:
        store = JobStore(library)
        for lecture_id in course.ids.values():
            library.set_step_extra(lecture_id, "extract", at="2000-01-01T00:00:00")  # 原来的笔记早就写好了
        job = store.add(library.course_by_id(course.env.course_id), "run", {"force": ["extract"]})
        assert store.pause_interrupted() == 1 and "点「继续」接着做，做好的部分都留着" in store.get(job.id).progress
    page = TestClient(create_app(course.env.cfg), base_url="http://127.0.0.1").get(f"/jobs/{job.id}").text
    assert "还有 4 讲要从「写笔记」起重做：第 1、2、3、4 讲。" in page and "做完的讲也会再做一遍" not in page


def test_jobs_page_says_retry_only_redoes_the_rejected_lecture(course):
    course.replies = {2: _notes(2, "坏", [1, 2, 3])}
    _run_inline(course.env, "run", {"force": ["extract"]})
    page = TestClient(create_app(course.env.cfg), base_url="http://127.0.0.1").get("/jobs").text
    assert "全部再试一次（1）" in page and "想再重做这几讲，点「再试一次」就行，已经重做好的讲不会重来。" in page
    assert "第 1、3、4 讲已经重做好，不会重来。还有 1 讲要从「写笔记」起重做：第 2 讲。" in page


def test_notes_without_evidence_also_keep_old_notes_and_continue(course):
    course.replies = {2: _notes(2, "坏", [999]) | {"signals": []}}
    assert "第 2 讲：笔记没有知识点和例题，或没有引用课堂转写" in _redo(course)
    assert course.extracted == [1, 2, 3, 4]


def test_stops_when_downstream_of_kept_notes_was_cleared(course):
    """课件换过之后被拒：旧笔记还在，但校验和整合已清空，接着做会让课程记忆丢掉这一讲，必须立即停下。"""
    course.replies = {2: _notes(2, "坏", [1, 2, 3])}
    with Library(course.db) as library:
        library.set_step(course.ids[2], "slides", "done", "页变了", reset=["extract", "validate", "integrate", "book"])
    course.replies[1] = _notes(1, "坏", [1, 2, 3])
    with pytest.raises(NotesRejected, match="已保留原来的笔记") as info:
        _redo(course)
    assert course.extracted == [1, 2] and "另外，第 1 讲没有更新" in error_text(info.value)


def test_stops_when_transcript_was_redone(course):
    course.replies = {1: _notes(1, "坏", [999]) | {"signals": []}}
    with pytest.raises(NotesRejected):
        _redo(course, RunOptions(force=frozenset({"transcribe"})))
    assert course.extracted == [1]


KEPT_1 = "另外，第 1 讲没有更新，仍是原来的笔记（原因见这几讲的处理记录）。"


@pytest.mark.parametrize("make", [
    lambda: QuotaExhaustedError("额度用完", reset_at="Resets in 1h39m8s"), lambda: HarnessCancelled("已取消"),
    lambda: ParallelStopped("已暂停"), lambda: LLMError("网络中断"),
], ids=["额度用尽", "取消", "暂停", "网络错误"])
def test_other_errors_stop_immediately(course, make):
    """前面已有一讲被拒时也一样：其他错误立即停下，抛出的还是原来的异常，只在附注里补上没有更新的讲。"""
    error = make()
    text, reset_at = str(error), getattr(error, "reset_at", None)
    course.replies = {1: _notes(1, "坏", [1, 2, 3]), 2: error}
    with pytest.raises(type(error)) as info:
        _redo(course)
    assert info.value is error and course.extracted == [1, 2]
    assert str(error) == text and getattr(error, "reset_at", None) == reset_at
    assert error_text(error) == f"{text}\n{KEPT_1}"


def test_other_errors_have_no_note_without_rejected_lectures(course):
    course.replies = {2: LLMError("网络中断")}
    with pytest.raises(LLMError) as info:
        _redo(course)
    assert error_text(info.value) == "网络中断"


@pytest.mark.parametrize("command", ["job", "run", "plan"])
def test_quota_error_shows_rejected_lectures(course, command):
    """任务页和两处命令行：报的仍是额度用尽，并补上前面没有更新的讲。"""
    course.replies = {1: _notes(1, "坏", [1, 2, 3]), 2: QuotaExhaustedError("额度用完", reset_at="Resets in 1h")}
    if command == "job":
        job = _run_inline(course.env, "run", {"force": ["extract"]})
        assert job.state == "failed" and job.error == f"QuotaExhaustedError: 额度用完\n{KEPT_1}"
        return
    args = ["run", "药理学", "--force", "extract"]
    if command == "plan":
        _draft_plan(course.env)
        args = ["plan", "confirm", "药理学", "--renotes"]
    result = CliRunner().invoke(cli_app, [*args, "--config", str(course.env.cfg.source)])
    assert result.exit_code == 1 and "额度用完" in result.output
    assert KEPT_1 in re.sub(r"\n(?=\S)", "", result.output.replace("额度用完\n", ""))


def test_cancelled_job_is_not_marked_failed(course):
    course.replies = {1: _notes(1, "坏", [1, 2, 3]), 2: HarnessCancelled("已取消")}
    with pytest.raises(HarnessCancelled):
        _run_inline(course.env, "run", {"force": ["extract"]})
    with Library(course.db) as library:
        assert JobStore(library).latest(1)[0].state == "running"  # 状态由任务系统改，这里不能标成失败


def test_rejection_without_old_notes_stops_immediately(course):
    course.replies = {2: _notes(2, "坏", [999]) | {"signals": []}}
    with Library(course.db) as library:
        library.conn.execute("DELETE FROM lecture_note WHERE lecture_id = ?", (course.ids[2],))
        library.conn.commit()
    with pytest.raises(RuntimeError, match="请重试或换用其他模型") as info:
        _redo(course)
    assert not isinstance(info.value, NotesRejected) and course.extracted == [1, 2]


def test_awaiting_exam_plan_stops_immediately(course, monkeypatch):
    def gate(cfg, library, target, report):
        if course.extracted == [1, 2]:
            raise AwaitingExamPlan("等待确认")
        return target

    monkeypatch.setattr(run_module, "ensure_exam_plan", gate)
    course.replies = {1: _notes(1, "坏", [1, 2, 3])}
    job = _run_inline(course.env, "run", {"force": ["extract"]})
    assert job.state == "done" and job.result["awaiting_exam_plan"] is True  # 仍按「等待确认」结束，不算失败
    assert job.result["summary"] == f"等待确认\n{KEPT_1}"
    assert course.extracted == [1, 2]

    course.extracted.clear()
    result = CliRunner().invoke(cli_app, ["run", "药理学", "--force", "extract", "--config", str(course.env.cfg.source)])
    assert result.exit_code == 0 and "等待确认" in result.output and "第 1 讲没有更新" in result.output


def test_job_fails_at_the_end_and_names_lectures(course):
    course.replies = {2: _notes(2, "坏", [1, 2, 3])}
    job = _run_inline(course.env, "run", {"force": ["extract"]})
    assert job.state == "failed"
    assert "第 2 讲没有更新，仍是原来的笔记；其余 3 讲已处理完成" in job.error and "03:00 之后的内容" in job.error
    assert course.extracted == [1, 2, 3, 4]


@pytest.mark.parametrize("command", ["run", "plan"])
def test_cli_reports_without_traceback(course, command):
    """两处命令行：处理完全部讲后显示说明、退出码 1，不打印堆栈，也不说「完成」。"""
    course.replies = {2: _notes(2, "坏", [1, 2, 3])}
    args = ["run", "药理学", "--force", "extract"]
    if command == "plan":
        _draft_plan(course.env)
        args = ["plan", "confirm", "药理学", "--renotes"]
    result = CliRunner().invoke(cli_app, [*args, "--config", str(course.env.cfg.source)])
    output = re.sub(r"\s", "", result.output)
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit)
    assert "第2讲没有更新，仍是原来的笔记；其余3讲已处理完成" in output
    assert "已重新整理" not in output and "打开书架阅读" not in output
    assert course.extracted == [1, 2, 3, 4]
