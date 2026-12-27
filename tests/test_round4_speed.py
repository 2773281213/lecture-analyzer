"""第四轮第 3 组：提速（C-2 有限并发）与改考试方案时二选一（C-5）。

并发测试都用固定输入、带随机延迟的假模型：串行与并发的输出必须逐字一致，完成顺序可以不同。
"""

from __future__ import annotations

import _thread
import hashlib
import json
import math
import random
import re
import sqlite3
import threading
import time
import wave
from array import array
from pathlib import Path
from typing import Any, Sequence

import pytest
from typer.testing import CliRunner

from lecture_analyzer.asr import llm_backend
from lecture_analyzer.asr.llm_backend import LLMTranscriber
from lecture_analyzer.cli import app as cli_app
from lecture_analyzer.config import load_config
from lecture_analyzer.exam_plans import (
    ExamPlan, ExamPlanStore, lecture_notes_stale, stale_note_lectures,
)
from lecture_analyzer.job_handlers import run_job
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.library import Library
from lecture_analyzer.llm import LLMError, LLMProvider, ModelProfile, Part, Usage
from lecture_analyzer.parallel import ParallelStopped, run_ordered

from .conftest import make_profile
from .test_exam_plan import PLAN_OUTPUT, _client, _db, _plan_form, _run as _run_env, _with_plan_route
from .test_integrate import course_env  # noqa: F401 —— 复用整合测试的课程
from .test_report import REVIEW
from .test_web import _post
from .test_review import _integrated

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------- 线程安全的假模型：随机延迟，记录同时进行的请求数 ----------


class Concurrency:
    """跨多个假模型统计同时在跑的请求数（报告一次会建多个 provider）。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.current = 0
        self.peak = 0

    def enter(self) -> None:
        with self.lock:
            self.current += 1
            self.peak = max(self.peak, self.current)

    def leave(self) -> None:
        with self.lock:
            self.current -= 1


class TimedProvider(LLMProvider):
    """按请求内容作答的假模型；每次调用前随机等一会儿，用来打乱完成顺序。"""

    def __init__(self, handler, *, delay: tuple[float, float] = (0.02, 0.12), seed: int = 0,
                 profile: ModelProfile | None = None, concurrency: Concurrency | None = None) -> None:
        super().__init__(profile or make_profile(audio=True))
        self.handler = handler
        self.delay = delay
        self._random = random.Random(seed)
        self._lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []
        self.threads: set[str] = set()
        self.attempts = 0
        self.concurrency = concurrency or Concurrency()

    @property
    def max_in_flight(self) -> int:
        return self.concurrency.peak

    def _complete(self, parts: Sequence[Part], *, system: str | None, schema, effort, max_tokens
                  ) -> tuple[str, Usage]:
        with self._lock:
            self.attempts += 1
            attempt = self.attempts
            self.calls.append({"parts": list(parts), "system": system, "schema": schema})
            self.threads.add(threading.current_thread().name)
            delay = self._random.uniform(*self.delay)
        self.concurrency.enter()
        try:
            time.sleep(delay)
            return self.handler(parts, system, schema, attempt), Usage(input_tokens=10, output_tokens=5)
        finally:
            self.concurrency.leave()


# ---------- 通用调度 ----------


def test_run_ordered_keeps_submission_order_and_stops_submitting():
    submitted: list[int] = []
    done: list[int] = []

    def worker(index: int) -> int:
        time.sleep(0.01 * (5 - index))  # 后面的先完成
        return index * 10

    result = run_ordered(list(range(5)), worker, workers=3, on_done=lambda index, value: done.append(index),
                         on_submit=submitted.append)
    assert result == [0, 10, 20, 30, 40] and sorted(done) == [0, 1, 2, 3, 4]
    assert submitted == [0, 1, 2, 3, 4]  # 提交顺序不变

    calls: list[int] = []
    reached_first = threading.Event()

    def stopping() -> bool:
        return reached_first.is_set()

    both_started = threading.Barrier(2)

    def held(index: int) -> int:
        """两项都开始以后第一项才做完，第二项等到「停下」之后才做完：先后由事件定，不受电脑忙不忙影响。"""
        calls.append(index)
        if index < 2:
            both_started.wait(30)
        if index == 1:
            reached_first.wait(30)
        return index

    with pytest.raises(ParallelStopped):
        run_ordered(list(range(6)), held, workers=2, stop=stopping,
                    on_done=lambda index, value: reached_first.set() if index == 0 else None)
    assert sorted(calls) == [0, 1]  # 第一项完成前只提交了两个（并发度 2），之后不再提交


# ---------- 大模型转写切片 ----------


def _transcript_handler(parts: Sequence[Part], system: str | None, schema, attempt: int) -> str:
    """按音频内容生成固定的句子：同一片音频在串行、并发两次运行里得到同一段文字。"""
    payload = getattr(parts[0], "data", b"")
    digest = hashlib.sha1(payload).hexdigest()[:8]
    return json.dumps({"lines": [{"start": "00:00", "end": "00:00.500", "lang": "zh", "text": f"片{digest}"}]},
                      ensure_ascii=False)


def _chirp_wav(path: Path, seconds: int = 4) -> Path:
    """每秒换一个频率的 16kHz 单声道 wav：每片音频内容都不同，假模型据此给出固定的句子。"""
    rate = 16000
    samples = array("h")
    for index in range(rate * seconds):
        moment = index / rate
        samples.append(int(0.3 * 32767 * math.sin(2 * math.pi * (300 + 100 * int(moment)) * moment)))
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    return path


def _transcribe(wav: Path, work: Path, provider: LLMProvider, *, workers: int, on_usage=None) -> LLMTranscriber:
    transcriber = LLMTranscriber(provider, work, chunk_minutes=1 / 60, workers=workers)  # 1 秒一片
    transcriber.on_usage = on_usage
    return transcriber


def test_transcribe_pieces_concurrently_and_join_in_time_order(tmp_path: Path):
    wav = _chirp_wav(tmp_path / "lecture.wav", seconds=4)
    serial = _transcribe(wav, tmp_path / "serial", TimedProvider(_transcript_handler, seed=1), workers=1)
    expected = serial.transcribe(wav)

    used_threads: list[str] = []
    provider = TimedProvider(_transcript_handler, seed=2)
    concurrent = _transcribe(wav, tmp_path / "concurrent", provider, workers=3,
                             on_usage=lambda profile, usage: used_threads.append(threading.current_thread().name))
    actual = concurrent.transcribe(wav)

    assert actual == expected  # 按时间顺序拼接，与串行逐字一致
    assert len({segment.text for segment in actual}) == 4
    assert provider.max_in_flight == 3  # 确实同时发出了三个请求
    assert provider.threads and threading.main_thread().name not in provider.threads  # 模型调用在线程里
    assert used_threads and set(used_threads) == {threading.main_thread().name}  # 记账回调留在主线程
    assert concurrent.usage == serial.usage and concurrent.usage.input_tokens == 40


def test_failed_piece_keeps_finished_caches_and_resumes_only_missing(tmp_path: Path):
    wav = _chirp_wav(tmp_path / "lecture.wav", seconds=4)
    work = tmp_path / "work"

    def fail_second(parts, system, schema, attempt):
        if attempt == 2:
            raise LLMError("中转站断开")
        return _transcript_handler(parts, system, schema, attempt)

    first = _transcribe(wav, work, TimedProvider(fail_second, delay=(0.0, 0.0), seed=3), workers=2)
    with pytest.raises(LLMError, match="中转站断开"):
        first.transcribe(wav)
    cached = list(work.rglob("*.json"))
    assert cached and first.usage.input_tokens > 0  # 失败前已消耗的用量照样记账

    second_provider = TimedProvider(_transcript_handler, delay=(0.0, 0.0), seed=4)
    second = _transcribe(wav, work, second_provider, workers=2)
    segments = second.transcribe(wav)
    assert [segment.start_ms for segment in segments] == sorted(segment.start_ms for segment in segments)
    assert len(segments) == 4
    assert second_provider.attempts == 4 - len(cached)  # 已经有缓存的片不再请求


# ---------- 总复习章节 ----------


def _chapter_handler(parts: Sequence[Part], system: str | None, schema, attempt: int) -> str:
    ask = parts[-1].text
    chapter = ask.split("「")[1].split("」")[0]
    return json.dumps({"overview_md": f"{chapter}一章", "entries": []}, ensure_ascii=False)


def _clear_reviews(library, course_id: int) -> None:
    library.conn.execute("DELETE FROM review_chapter WHERE course_id = ?", (course_id,))
    library.conn.commit()


def test_review_chapters_generate_concurrently_with_identical_results(course_env):
    from lecture_analyzer.knowledge import CourseMemory
    from lecture_analyzer.pipeline.review import ReviewContext, generate_review, plan_review

    library, course, _ids = _integrated(course_env)
    planned = plan_review(library, course)
    assert [item.input.chapter for item in planned] == ["命名", "分类", "形态"]

    serial_provider = TimedProvider(_chapter_handler, delay=(0.0, 0.0), seed=5)
    serial_notes = generate_review(ReviewContext(library, serial_provider), course, planned)
    serial_json = {name: record.result_json for name, record in CourseMemory(library).reviews(course.id).items()}

    _clear_reviews(library, course.id)
    log_threads: list[str] = []
    original = library.log_call

    def spy(*args, **kwargs):
        log_threads.append(threading.current_thread().name)
        return original(*args, **kwargs)

    library.log_call = spy  # type: ignore[method-assign]
    try:
        provider = TimedProvider(_chapter_handler, seed=6)
        notes = generate_review(ReviewContext(library, provider, workers=2), course, planned)
    finally:
        library.log_call = original  # type: ignore[method-assign]

    concurrent_json = {name: record.result_json for name, record in CourseMemory(library).reviews(course.id).items()}
    assert notes == serial_notes
    assert [note.split("：")[0] for note in notes] == ["命名", "分类", "形态"]
    assert concurrent_json == serial_json  # 章节内容与串行逐字一致
    assert provider.max_in_flight == 2
    assert log_threads and set(log_threads) == {threading.main_thread().name}  # 落库与记账都在主线程


def test_review_failure_is_isolated_and_resumes(course_env):
    from lecture_analyzer.knowledge import CourseMemory
    from lecture_analyzer.pipeline.review import ReviewContext, generate_review, plan_review

    library, course, _ids = _integrated(course_env)
    planned = plan_review(library, course)

    def fail_classification(parts, system, schema, attempt):
        if "「分类」" in parts[-1].text:
            raise LLMError("这一章被拒答")
        return _chapter_handler(parts, system, schema, attempt)

    with pytest.raises(LLMError, match="这一章被拒答"):
        generate_review(ReviewContext(library, TimedProvider(fail_classification), course, workers=3), course,
                        planned)
    saved = CourseMemory(library).reviews(course.id)
    assert set(saved) == {"命名", "形态"}  # 其他已完成章节照常落库

    provider = TimedProvider(_chapter_handler, delay=(0.0, 0.0), seed=7)
    generate_review(ReviewContext(library, provider, workers=2), course, plan_review(library, course))
    assert provider.attempts == 1 and "「分类」" in provider.calls[0]["parts"][-1].text
    assert set(CourseMemory(library).reviews(course.id)) == {"命名", "分类", "形态"}


def test_review_stops_submitting_after_pause(course_env):
    from lecture_analyzer.knowledge import CourseMemory
    from lecture_analyzer.pipeline.review import ReviewContext, generate_review, plan_review

    library, course, _ids = _integrated(course_env)
    planned = plan_review(library, course)
    finished = threading.Event()

    def stop() -> bool:
        return finished.is_set()

    def after_first_chapter(_text: str) -> None:
        finished.set()

    ctx = ReviewContext(library, TimedProvider(_chapter_handler, delay=(0.0, 0.0), seed=8),
                        report=after_first_chapter, workers=1, stop=stop)
    with pytest.raises(ParallelStopped):
        generate_review(ctx, course, planned)
    assert set(CourseMemory(library).reviews(course.id)) == {"命名"}  # 已完成的一章保留，后面的不再提交


# ---------- 多模型报告 ----------


def test_report_runs_models_concurrently_and_keeps_model_order(m1_env, monkeypatch):
    from lecture_analyzer.library import Library
    from lecture_analyzer.pipeline import report as report_module
    from lecture_analyzer.pipeline import review as review_module
    from lecture_analyzer.pipeline.report import build_plan, generate_report

    from .test_report import _prepare

    _prepare(m1_env, monkeypatch)
    ranking = {"ranking": [{"kp": "K1", "reason": "老师说会考", "question_types": [], "evidence": ["Q1"]}]}
    concurrency = Concurrency()

    def handler(parts, system, schema, attempt):
        if getattr(schema, "__name__", "") == "KPRanking":
            return json.dumps(ranking, ensure_ascii=False)
        return json.dumps(REVIEW, ensure_ascii=False)

    def factory(profile):
        return TimedProvider(handler, delay=(0.05, 0.2), seed=profile.name, concurrency=concurrency,
                             profile=profile.model_copy(update={"model": f"fake-{profile.name}"}))

    monkeypatch.setattr(report_module, "create_provider", factory)
    monkeypatch.setattr(review_module, "create_provider", factory)
    names = ["claude", "gemini", "gpt", "deepseek"]
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        plan = build_plan(m1_env.cfg, library, course, profiles=names)
        serial = generate_report(m1_env.cfg, library, plan, report=lambda _: None, workers=1)
        parallel = generate_report(m1_env.cfg, library, plan, report=lambda _: None)
    assert [row["profile"] for row in parallel["models"]] == names  # 报告里的模型顺序不变
    assert parallel["models"] == serial["models"] and parallel["points"] == serial["points"]
    assert 2 <= concurrency.peak <= 3  # 同时排名，但最多 3 个


# ---------- 配置 ----------


def test_parallel_config_defaults_and_backward_compatibility(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text('[paths]\ndata_dir = "data"\n', encoding="utf-8")  # 旧配置：没有这两个新项
    old = load_config(path)
    assert (old.asr.llm_workers, old.memory.review_workers) == (3, 2)

    path.write_text('[paths]\ndata_dir = "data"\n[asr]\nllm_workers = 1\n[memory]\nreview_workers = 1\n',
                    encoding="utf-8")
    configured = load_config(path)
    assert (configured.asr.llm_workers, configured.memory.review_workers) == (1, 1)

    example = (REPO_ROOT / "config.example.toml").read_text(encoding="utf-8")
    assert "llm_workers = 3" in example and "设成 1 就恢复串行" in example
    assert "review_workers = 2" in example and "设成 1 就恢复串行" in example







# ---------- C-5：改考试方案时二选一 ----------


def _draft_plan(env):
    """存一份待确认的方案（模拟后来补充考法）。"""
    from lecture_analyzer.pipeline.exam_plan import to_plan
    from lecture_analyzer.schemas import ExamPlanOutput

    _with_plan_route(env)
    with Library(_db(env)) as library:
        course = library.course_by_id(env.course_id)
        lecture = library.lecture_by_id(env.lecture_id)
        plan = to_plan(ExamPlanOutput.model_validate(PLAN_OUTPUT), lecture, library.segments(lecture.id)).computed()
        ExamPlanStore(library).save_draft(course, plan, "m")


def _seed_notes_then_draft(env):
    """先按「跳过考试方案」整理一讲笔记，再存一份待确认的方案（模拟后来补充考法）。"""
    _run_env(env)
    _draft_plan(env)


def _note_row(env):
    with Library(_db(env)) as library:
        return library.conn.execute("SELECT notes_json, created_at FROM lecture_note WHERE lecture_id = ?",
                                    (env.lecture_id,)).fetchone()


def _active_fingerprint(env) -> str:
    with Library(_db(env)) as library:
        return ExamPlanStore(library).active(library.course_by_id(env.course_id)).fingerprint()


def _lecture_notes_calls(env) -> int:
    return sum(1 for provider in env.provider_calls for call in provider.calls
               if call["schema"] is not None and call["schema"].__name__ == "LectureNotes")


def test_estimate_renotes_uses_model_prices_and_is_labelled(m1_env):
    from lecture_analyzer.pipeline.renotes import estimate_renotes

    _run_env(m1_env)
    with Library(_db(m1_env)) as library:
        estimate = estimate_renotes(m1_env.cfg, library, library.course_by_id(m1_env.course_id))
    assert estimate.lectures == 1 and estimate.input_tokens > 0 and estimate.minutes >= 1
    assert estimate.cost_usd is not None and estimate.cost_usd >= 0
    assert "费用约 $" in estimate.describe() and "耗时约" in estimate.describe()
    assert "仅供参考" in estimate.describe()


def test_confirm_keeps_notes_by_default_and_offers_rewrite(m1_env):
    # 首次补充方案（前几讲按「跳过考试方案」整理，后来才补录考法）也走同样的二选一
    _seed_notes_then_draft(m1_env)
    client = _client(m1_env)
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert "讲笔记不会变，照样能看。" in page and "写好的笔记也重写一遍" in page
    assert "费用约 $" in page and "耗时约" in page and "仅供参考" in page

    before = _note_row(m1_env)
    confirmed = _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="confirm", **_plan_form())
    assert confirmed.headers["location"] == f"/courses/{m1_env.course_id}#exam-plan"
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        lecture = library.lecture_by_id(m1_env.lecture_id)
        assert course.exam_plan == "confirmed"
        assert lecture.step_state("extract") == "done"  # 没有重置整理笔记
        assert all(lecture.step_state(step) == "done" for step in ("validate", "integrate", "book"))
        assert (lecture.status.get("extract") or {}).get("plan_fp") == ""  # 笔记是「没有方案」时整理的
        assert JobStore(library).latest(5) == []  # 没有提交重新整理任务
    assert _note_row(m1_env) == before  # 笔记逐字未变
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert "第 3 讲可以重写笔记" in page and "考试分值改过，这一讲还是按旧分值写的" in page and "重写这一讲" in page
    lecture_page = client.get(f"/lectures/{m1_env.lecture_id}").text
    assert "考试分值改过，这一讲还是按旧分值写的" in lecture_page and "重写这一讲" in lecture_page


def test_modifying_an_existing_plan_keeps_notes_until_user_rewrites(m1_env):
    _seed_notes_then_draft(m1_env)
    client = _client(m1_env)
    _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="confirm", **_plan_form())
    before = _note_row(m1_env)

    changed = _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="confirm",
                    **_plan_form(exam_form="开卷"))
    assert changed.headers["location"] == f"/courses/{m1_env.course_id}#exam-plan"  # 默认不重新整理
    assert _note_row(m1_env) == before
    with Library(_db(m1_env)) as library:  # 打分按新方案（题型匹配的分值占比）；旧笔记仍标为旧方案
        lecture = library.lecture_by_id(m1_env.lecture_id)
        assert lecture_notes_stale(library, library.course_by_id(m1_env.course_id), lecture)

    token = client.app.state.csrf_token
    job_response = client.post(f"/courses/{m1_env.course_id}/exam-plan/renotes",
                               data={"csrf": token, "lecture": str(m1_env.lecture_id)})
    assert job_response.status_code == 303
    with Library(_db(m1_env)) as library:
        job = JobStore(library).latest(1)[0]
    assert job.kind == "run" and job.params == {"lectures": [m1_env.lecture_id], "force": ["extract"]}


def test_confirm_renotes_reextracts_all_notes(m1_env):
    _seed_notes_then_draft(m1_env)
    before_calls = _lecture_notes_calls(m1_env)
    client = _client(m1_env)
    confirmed = _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="confirm", renotes="all",
                      **_plan_form())
    with Library(_db(m1_env)) as library:
        job = JobStore(library).latest(1)[0]
    assert confirmed.headers["location"] == f"/courses/{m1_env.course_id}#chapters"
    assert job.kind == "run" and job.params == {"lectures": [], "force": ["extract"]}

    run_job(m1_env.cfg, _db(m1_env), job.id)
    assert _lecture_notes_calls(m1_env) > before_calls  # 真的重新整理了笔记
    with Library(_db(m1_env)) as library:
        lecture = library.lecture_by_id(m1_env.lecture_id)
        assert lecture.step_state("extract") == "done"
        assert lecture.status["extract"]["plan_fp"] == _active_fingerprint(m1_env)
        assert all(lecture.step_state(step) == "done" for step in ("validate", "integrate", "book"))


def test_cli_plan_confirm_has_renotes_switch(m1_env):
    _seed_notes_then_draft(m1_env)
    runner = CliRunner()
    config = ["--config", str(m1_env.cfg.source)]
    first = runner.invoke(cli_app, ["plan", "confirm", "药理学", *config])
    assert first.exit_code == 0 and "笔记保持不变" in first.output
    with Library(_db(m1_env)) as library:
        assert library.lecture_by_id(m1_env.lecture_id).status["extract"]["plan_fp"] == ""

    with Library(_db(m1_env)) as library:  # 改方案后再确认，这次明确要求重新整理
        ExamPlanStore(library).save_edit(library.course_by_id(m1_env.course_id),
                                         ExamPlan.model_validate({"exam_form": "开卷"}))
    before_calls = _lecture_notes_calls(m1_env)
    again = runner.invoke(cli_app, ["plan", "confirm", "药理学", "--renotes", *config])
    assert again.exit_code == 0 and "已重新整理" in again.output
    assert _lecture_notes_calls(m1_env) > before_calls
    with Library(_db(m1_env)) as library:
        assert library.lecture_by_id(m1_env.lecture_id).status["extract"]["plan_fp"] == _active_fingerprint(m1_env)





def test_keep_option_marks_review_chapters_stale(m1_env, monkeypatch):
    """只更新打分与总复习：已有笔记不动，总复习里受方案影响的章节标记为待更新。"""
    from lecture_analyzer.pipeline.review import generate_review, plan_review, review_book, review_context

    from .test_report import _fake_models

    _run_env(m1_env)
    _fake_models(monkeypatch, {"ReviewChapter": [json.dumps(REVIEW, ensure_ascii=False)]})
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        generate_review(review_context(m1_env.cfg, library, lambda _: None), course, plan_review(library, course))
        assert all(chapter.state == "ready" for chapter in review_book(library, course))

    _draft_plan(m1_env)
    client = _client(m1_env)
    _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="confirm", **_plan_form())
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        states = {chapter.chapter: chapter.state for chapter in review_book(library, course)}
    assert states and set(states.values()) == {"stale"}  # 方案变了：总复习待更新，不用重新整理笔记




# ---------- 统筹方审阅后的回归测试（G1–G8） ----------


class _Killed(BaseException):
    """模拟任务被暂停：taskkill /F 结束整个子进程，之后什么都不会再执行。"""


def _report_rows(db) -> int:
    conn = sqlite3.connect(db)  # 另开连接：看进程被结束前书库里实际已经提交的记录
    try:
        return conn.execute("SELECT COUNT(*) FROM llm_call WHERE step = 'report'").fetchone()[0]
    finally:
        conn.close()


def _report_factory(monkeypatch, delays, finished=None):
    from lecture_analyzer.pipeline import report as report_module
    from lecture_analyzer.pipeline import review as review_module

    def factory(profile):
        def handler(parts, system, schema, attempt):
            if getattr(schema, "__name__", "") == "KPRanking":
                if finished is not None:
                    finished.append(profile.name)
                return json.dumps({"ranking": [{"kp": "K1", "reason": "老师说会考", "question_types": [],
                                                "evidence": ["Q1"]}]}, ensure_ascii=False)
            return json.dumps(REVIEW, ensure_ascii=False)

        delay = delays.get(profile.name, 0.0)
        return TimedProvider(handler, delay=(delay, delay),
                             profile=profile.model_copy(update={"model": f"fake-{profile.name}"}))

    monkeypatch.setattr(report_module, "create_provider", factory)
    monkeypatch.setattr(review_module, "create_provider", factory)


def test_g1_report_bills_each_model_before_next_finishes(m1_env, monkeypatch):
    from .test_report import _prepare
    from lecture_analyzer.pipeline.report import build_plan, generate_report

    _prepare(m1_env, monkeypatch)
    _report_factory(monkeypatch, {"claude": 0.0, "gemini": 0.5})
    db = _db(m1_env)
    seen: dict[str, int] = {}
    original = TimedProvider._complete

    def spy(self, parts, **kwargs):
        schema = kwargs.get("schema")
        if self.profile.name == "gemini" and schema is not None and schema.__name__ == "KPRanking":
            time.sleep(0.2)  # claude 早已完成
            seen["rows"] = _report_rows(db)
        return original(self, parts, **kwargs)

    monkeypatch.setattr(TimedProvider, "_complete", spy)
    with Library(db) as library:
        course = library.course_by_id(m1_env.course_id)
        plan = build_plan(m1_env.cfg, library, course, profiles=["claude", "gemini"])
        generate_report(m1_env.cfg, library, plan, report=lambda _: None, workers=3)
    assert seen["rows"] >= 1  # 慢模型还在跑时，快模型的用量已经写库


def test_g1_report_bills_completed_models_when_stopped(m1_env, monkeypatch):
    from .test_report import _prepare
    from lecture_analyzer.pipeline.report import build_plan, generate_report

    _prepare(m1_env, monkeypatch)
    finished: list[str] = []
    _report_factory(monkeypatch, {name: 0.05 for name in ("claude", "gemini", "gpt", "deepseek")}, finished)
    db = _db(m1_env)
    with Library(db) as library:
        course = library.course_by_id(m1_env.course_id)
        plan = build_plan(m1_env.cfg, library, course, profiles=["claude", "gemini", "gpt", "deepseek"])
        with pytest.raises(ParallelStopped):
            generate_report(m1_env.cfg, library, plan, report=lambda _: None,
                            stop=lambda: len(finished) > 0)
    assert len(finished) == 3 and _report_rows(db) == 3  # 已完成的 3 个模型都已记账


def _killed_piece_provider(state: dict, *, kill: bool) -> TimedProvider:
    """被拦截一次、对半切；kill 时在第二个半片请求前抛出 BaseException（模拟进程被结束）。"""
    lock = threading.Lock()

    def handler(parts, system, schema, attempt):
        size = len(parts[0].data)
        with lock:
            blocked = size > 20000 and not state["blocked_once"]
            if blocked:
                state["blocked_once"] = True
        text = "[听不清]" if blocked else f"ok{size}-{attempt}"
        return json.dumps({"lines": [{"start": "00:00", "end": "00:01", "lang": "zh", "text": text}]},
                          ensure_ascii=False)

    provider = TimedProvider(handler, delay=(0.0, 0.0))
    original = provider._complete

    def complete(parts, **kwargs):
        if kill and len(parts[0].data) <= 20000:  # 被拦截那一片的半片
            with lock:
                state["halves"] += 1
                if state["halves"] == 2:  # 第二个半片请求时进程被结束
                    raise _Killed()
        result = original(parts, **kwargs)
        with lock:
            state["completed"] += 1
        return result

    provider._complete = complete  # type: ignore[method-assign]
    return provider


def test_g2_transcribe_bills_each_request_before_writing_cache(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(llm_backend, "MIN_PIECE_SECONDS", 1)
    wav = _chirp_wav(tmp_path / "lecture.wav", seconds=8)  # 两片 4 秒
    work = tmp_path / "work"
    state = {"blocked_once": False, "halves": 0, "completed": 0}
    logged: list[str] = []
    first = LLMTranscriber(_killed_piece_provider(state, kill=True), work, chunk_minutes=4 / 60, workers=2)
    first.on_usage = lambda profile, usage: logged.append(threading.current_thread().name)
    with pytest.raises(_Killed):
        first.transcribe(wav)
    assert len(logged) == state["completed"]  # 每个已完成的请求都已记账
    assert set(logged) == {threading.main_thread().name}
    cached = list(work.rglob("*.json"))
    assert len(cached) <= len(logged)  # 有缓存的结果一定已经记过账

    state2 = {"blocked_once": True, "halves": 0, "completed": 0}
    second = LLMTranscriber(_killed_piece_provider(state2, kill=False), work, chunk_minutes=4 / 60, workers=2)
    second.on_usage = lambda profile, usage: logged.append(threading.current_thread().name)
    second.transcribe(wav)
    assert len(logged) == state["completed"] + state2["completed"]  # 续跑后也没有漏账


def test_g3_run_ordered_delivers_inflight_results_after_callback_error():
    finished, delivered, failed = [], [], []

    def worker(index):
        time.sleep(0.05 if index != 2 else 0.3)
        finished.append(index)
        if index == 1:
            raise RuntimeError("worker failed")
        return index

    def on_done(index, result):
        delivered.append(index)
        if index == 0:
            raise RuntimeError("database is locked")

    with pytest.raises(RuntimeError, match="database is locked"):
        run_ordered([0, 1, 2], worker, workers=3, on_done=on_done,
                    on_error=lambda index, exc: failed.append(index))
    assert sorted(finished) == [0, 1, 2]
    assert sorted(delivered) == [0, 2]  # 回调抛错后，其余在跑的结果仍然交付
    assert failed == [1]  # 工作线程的失败也交给 on_error


def test_g3_ctrl_c_during_parallel_transcribe_still_bills(tmp_path: Path):
    wav = _chirp_wav(tmp_path / "lecture.wav", seconds=3)
    work = tmp_path / "work"
    completed: list[int] = []
    lock = threading.Lock()

    def handler(parts, system, schema, attempt):
        return json.dumps({"lines": [{"start": "00:00", "end": "00:00.5", "lang": "zh", "text": f"t{attempt}"}]})

    provider = TimedProvider(handler, delay=(0.0, 0.0))
    original = provider._complete

    def complete(parts, **kwargs):
        with lock:
            number = len(completed)
            completed.append(number)
        if number == 0:
            _thread.interrupt_main()  # 用户按 Ctrl+C
        else:
            time.sleep(0.3)
        return original(parts, **kwargs)

    provider._complete = complete  # type: ignore[method-assign]
    logged: list[int] = []
    transcriber = LLMTranscriber(provider, work, chunk_minutes=1 / 60, workers=3)
    transcriber.on_usage = lambda profile, usage: logged.append(1)
    with pytest.raises(KeyboardInterrupt):
        transcriber.transcribe(wav)
    assert len(completed) == 3 and len(logged) == 3  # 在跑的片完成并记账
    assert len(list(work.rglob("*.json"))) == 3  # 缓存都在记账之后写入


def test_g4_choice_is_shown_for_confirmed_unchanged_plan(m1_env):
    _seed_notes_then_draft(m1_env)
    client = _client(m1_env)
    _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="confirm", **_plan_form())
    page = client.get(f"/courses/{m1_env.course_id}").text
    # 默认不重写：要重写得自己去勾，勾了存的时候再问一句
    tick = re.search(r'<input type="checkbox" name="renotes" value="all"[^>]*>', page).group(0)
    assert "checked" not in tick and "重写会换掉现在的笔记" in tick
    assert "照样能看" in page and "写好的笔记也重写一遍" in page and "费用约 $" in page


def test_g5_cli_renotes_runs_when_plan_unchanged(m1_env):
    _seed_notes_then_draft(m1_env)
    runner = CliRunner()
    config = ["--config", str(m1_env.cfg.source)]
    assert runner.invoke(cli_app, ["plan", "confirm", "药理学", *config]).exit_code == 0
    before = _lecture_notes_calls(m1_env)
    again = runner.invoke(cli_app, ["plan", "confirm", "药理学", "--renotes", *config])
    assert again.exit_code == 0 and "已重新整理" in again.output
    assert _lecture_notes_calls(m1_env) > before
    with Library(_db(m1_env)) as library:
        assert library.lecture_by_id(m1_env.lecture_id).status["extract"]["plan_fp"] == _active_fingerprint(m1_env)


def test_g5_cli_renotes_without_slides_explains(m1_env):
    _seed_notes_then_draft(m1_env)
    runner = CliRunner()
    config = ["--config", str(m1_env.cfg.source)]
    assert runner.invoke(cli_app, ["plan", "confirm", "药理学", *config]).exit_code == 0
    with Library(_db(m1_env)) as library:
        library.update_course(m1_env.course_id, slides="unset")
    result = runner.invoke(cli_app, ["plan", "confirm", "药理学", "--renotes", *config])
    assert result.exit_code != 0 and "课件" in result.output
    assert _lecture_notes_calls(m1_env) == 1  # 没有提交模型调用


def test_g6_renotes_all_runs_even_when_fingerprint_is_unchanged(m1_env):
    _seed_notes_then_draft(m1_env)
    client = _client(m1_env)
    _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="confirm", **_plan_form())
    _post(client, f"/courses/{m1_env.course_id}/exam-plan/skip")
    assert "写好的笔记也重写一遍" in client.get(f"/courses/{m1_env.course_id}").text

    confirmed = _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="confirm", renotes="all",
                      **_plan_form())
    assert confirmed.headers["location"] == f"/courses/{m1_env.course_id}#chapters"
    with Library(_db(m1_env)) as library:
        job = JobStore(library).latest(1)[0]
    assert job.kind == "run" and job.params["force"] == ["extract"]
    assert job.params["lectures"] == [m1_env.lecture_id]


def test_g6_web_renotes_all_without_slides_explains(m1_env):
    _seed_notes_then_draft(m1_env)
    client = _client(m1_env)
    _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="confirm", **_plan_form())
    with Library(_db(m1_env)) as library:
        library.update_course(m1_env.course_id, slides="unset")
    with Library(_db(m1_env)) as library:
        before = len(JobStore(library).latest(5))
    response = _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="confirm", renotes="all",
                     **_plan_form())
    assert response.headers["location"] == f"/courses/{m1_env.course_id}#exam-plan"
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert "这门课还没有选有没有课件，所以没有重写笔记" in page
    with Library(_db(m1_env)) as library:
        assert len(JobStore(library).latest(5)) == before


def test_g7_unconfirmed_edit_does_not_mark_notes_stale_and_entry_refuses(m1_env):
    _seed_notes_then_draft(m1_env)
    client = _client(m1_env)
    _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="confirm", **_plan_form())
    with Library(_db(m1_env)) as library:  # 模拟笔记已经按当前已确认方案整理
        course = library.course_by_id(m1_env.course_id)
        confirmed = ExamPlanStore(library).get(course).confirmed_fingerprint
        library.set_step_extra(m1_env.lecture_id, "extract", plan_fp=confirmed)
    _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="save", **_plan_form(exam_form="开卷"))
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        lecture = library.lecture_by_id(m1_env.lecture_id)
        assert not lecture_notes_stale(library, course, lecture)
        assert stale_note_lectures(library, course) == []
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert "还是按旧的" not in page

    token = client.app.state.csrf_token
    response = client.post(f"/courses/{m1_env.course_id}/exam-plan/renotes",
                           data={"csrf": token, "lecture": str(m1_env.lecture_id)})
    assert response.status_code == 303 and "/jobs/" not in response.headers["location"]
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert "题型和分值改过，还没存好。先在「考试」里点「存好」" in page


def test_g8_failed_reextract_keeps_note_plan_fingerprint(m1_env):
    _seed_notes_then_draft(m1_env)
    client = _client(m1_env)
    _post(client, f"/courses/{m1_env.course_id}/exam-plan/save", action="confirm", **_plan_form())
    token = client.app.state.csrf_token
    response = client.post(f"/courses/{m1_env.course_id}/exam-plan/renotes",
                           data={"csrf": token, "lecture": str(m1_env.lecture_id)})
    assert response.status_code == 303
    with Library(_db(m1_env)) as library:
        job = JobStore(library).latest(1)[0]
    m1_env.routes["LectureNotes"] = [LLMError("上游 500")]
    run_job(m1_env.cfg, _db(m1_env), job.id)
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        lecture = library.lecture_by_id(m1_env.lecture_id)
        assert lecture.step_state("extract") == "failed"
        assert (lecture.status.get("extract") or {}).get("plan_fp") == ""  # 原来的标记没丢
        assert lecture_notes_stale(library, course, lecture)
    assert "停在第 3 讲" in client.get(f"/courses/{m1_env.course_id}").text  # 重写没做成：说停在哪，不当成写好了




