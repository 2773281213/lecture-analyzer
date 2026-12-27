"""后台任务：任务表的状态变化、子进程执行器（两条队列、取消、崩溃、关闭），以及各类任务的处理。"""

import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from lecture_analyzer.config import load_config
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.job_handlers import run_job
from lecture_analyzer.job_runner import JobRunner, log_path
from lecture_analyzer.jobs import Job, JobStore, ensure_idle
from lecture_analyzer.library import Library, LibraryError
from lecture_analyzer.pipeline import ingest
from lecture_analyzer.pipeline.organize import delete_course

from .conftest import LECTURE_NOTES, FakeProvider, integration_json
from .test_materials import _answer, _digest_json, _pdf

STUB = Path(__file__).with_name("job_stub.py")


def wait_for(check, timeout: float = 30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError("等待超时")


# ---------- 任务表 ----------


def test_job_states_only_move_forward(tmp_path):
    with Library(tmp_path / "lecture.db") as library:
        course = library.add_course("病毒学", CourseSettings())
        store = JobStore(library)
        heavy = store.add(course, "run", {"lectures": [1], "force": []})
        light = store.add(course, "report", {"models": ["claude"]})
        models = store.add(None, "download_models", {"spec": "funasr:paraformer"})
        assert store.active(course, "run", {"force": [], "lectures": [1]}).id == heavy.id  # 参数顺序不影响
        assert store.active(course, "run", {"lectures": [2], "force": []}) is None
        assert store.active(None, "download_models", {"spec": "funasr:paraformer"}).id == models.id
        assert store.next_queued("heavy").id == heavy.id and store.next_queued("light").id == light.id
        assert store.start(heavy.id) and not store.start(heavy.id)
        assert store.next_queued("heavy").id == models.id
        assert store.cancel(heavy.id) and not store.cancel(heavy.id)
        store.report(heavy.id, "取消后的进度")
        assert not store.finish(heavy.id, {"url": "/x"})  # 取消之后子进程写回的进度和结果都不生效
        job = store.get(heavy.id)
        assert (job.state, job.progress, job.result) == ("cancelled", "开始…", {})  # 保留取消前的进度
        assert [j.id for j in store.active_jobs(course)] == [light.id]
        with pytest.raises(LibraryError, match="还有事没做完"):
            ensure_idle(library, course, "删除课程")
        with pytest.raises(LibraryError, match="还有事没做完"):
            delete_course(library, tmp_path, course)
        with pytest.raises(LibraryError, match="未知的任务类型"):
            store.add(course, "everything", {})
        assert store.pause_interrupted() == 2 and store.active_jobs() == []  # 书架关闭时没做完的：已暂停
        job = store.get(light.id)
        assert job.state == "paused" and "软件关掉时还没做完" in job.progress and job.error == ""
        with pytest.raises(LibraryError, match="还有事没做完"):
            ensure_idle(library, course, "删除课程")  # 暂停的任务仍算没结束
        for job in store.paused_jobs():
            store.cancel(job.id)
        ensure_idle(library, course, "删除课程")


def test_pause_resume_and_retry_candidates(tmp_path):
    with Library(tmp_path / "lecture.db") as library:
        course = library.add_course("病毒学", CourseSettings())
        store = JobStore(library)
        queued = store.add(course, "run", {"lectures": [1]})
        running = store.add(course, "process_material", {"materials": [1]})
        assert store.start(running.id)
        store.report(running.id, "识别第 3 页")
        assert store.pause(queued.id) and store.pause(running.id) and not store.pause(running.id)
        job = store.get(running.id)
        assert (job.state, job.progress, job.paused, job.finished) == ("paused", "识别第 3 页", True, False)
        store.report(running.id, "暂停后的进度")
        assert not store.finish(running.id, {"url": "/x"})  # 暂停之后子进程写回的进度和结果都不生效
        assert store.get(running.id).progress == "识别第 3 页"
        assert store.next_queued("heavy") is None and store.active_jobs() == []
        assert [j.id for j in store.paused_jobs()] == [queued.id, running.id]
        with pytest.raises(LibraryError, match="还有事没做完"):
            ensure_idle(library, course, "删除课程")
        assert store.pause_interrupted() == 0 and store.get(queued.id).state == "paused"  # 重启后保持暂停
        assert store.resume(running.id) and not store.resume(running.id)
        assert store.next_queued("heavy").id == running.id  # 按原来的编号排队
        assert store.cancel(queued.id)  # 暂停的任务也可以取消

        # 全部重试：同样的任务只看最新的一个
        old = store.add(course, "rebuild", {})
        store.fail(old.id, "第一次失败")
        newer = store.add(course, "rebuild", {})
        store.fail(newer.id, "第二次失败")
        solved = store.add(course, "review", {"all": False})
        store.cancel(solved.id)
        store.finish(store.add(course, "review", {"all": False}).id, {})  # 后来重新提交，已经完成
        models = store.add(None, "download_models", {"spec": "funasr:paraformer"})
        store.fail(models.id, "网络错误")
        assert [j.id for j in store.retry_candidates()] == [queued.id, newer.id, models.id]
        assert store.get(newer.id).retryable and not store.get(running.id).retryable


def test_clear_failed_records_and_unlimited_list(tmp_path):
    """清理只删失败和已取消的任务记录；任务页的列表不限条数。"""
    with Library(tmp_path / "lecture.db") as library:
        course = library.add_course("病毒学", CourseSettings())
        store = JobStore(library)
        jobs = [store.add(course, "run", {"lectures": [n]}) for n in range(1, 61)]
        assert len(store.latest()) == 60 and [j.id for j in store.latest(2)] == [jobs[-1].id, jobs[-2].id]
        failed, cancelled, paused, done = jobs[:4]
        store.fail(failed.id, "缺少密钥")
        store.cancel(cancelled.id)
        store.pause(paused.id)
        store.start(done.id)
        store.finish(done.id, {})
        assert [j.id for j in store.failed_jobs()] == [failed.id, cancelled.id]
        assert store.remove([failed.id, cancelled.id, paused.id, done.id, jobs[4].id]) == 2  # 其他状态的不删
        assert store.failed_jobs() == [] and store.retry_candidates() == [] and len(store.latest()) == 58
        with pytest.raises(LibraryError, match="没有编号为"):
            store.get(failed.id)


def test_settle_after_job_was_cleared_elsewhere(example_config: Path):
    """任务记录在别的书架程序里被清理掉：子进程退出后照常收尾，删掉日志，不报错。"""
    cfg = load_config(example_config)
    db = cfg.data_dir / "lecture.db"
    with Library(db) as library:
        store = JobStore(library)
        job = store.add(library.add_course("病毒学", CourseSettings()), "run", {})
        store.cancel(job.id)
        assert store.remove([job.id]) == 1
    log = log_path(cfg.data_dir, job.id)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("任务输出", encoding="utf-8")
    JobRunner(cfg, db)._settle(job.id, 1, log)  # 不启动队列，只做收尾
    assert not log.exists()


# ---------- 子进程执行器 ----------


@pytest.fixture
def runner_env(example_config: Path):
    cfg = load_config(example_config)
    db = cfg.data_dir / "lecture.db"
    with Library(db) as library:
        course = library.add_course("病毒学", CourseSettings())
    runner = JobRunner(cfg, db, command=lambda job_id: [sys.executable, str(STUB), str(db), str(job_id)])
    runner.start()
    yield SimpleNamespace(cfg=cfg, db=db, course_id=course.id, runner=runner)
    runner.shutdown()


def _submit(env, kind: str, **params) -> int:
    with Library(env.db) as library:
        job = JobStore(library).add(library.course_by_id(env.course_id), kind, params)
    env.runner.submit(job.id)
    return job.id


def _job(env, job_id: int) -> Job:
    with Library(env.db) as library:
        return JobStore(library).get(job_id)


def _finished(env, job_id: int) -> Job | None:
    job = _job(env, job_id)
    return job if job.finished else None


def test_light_lane_is_not_blocked_and_heavy_lane_keeps_order(runner_env):
    first = _submit(runner_env, "run", sleep=6)
    second = _submit(runner_env, "rebuild")  # 同一条队列，排在 first 后面
    light = _submit(runner_env, "review")
    wait_for(lambda: _job(runner_env, light).state == "done")
    assert _job(runner_env, first).state == "running" and _job(runner_env, second).state == "queued"
    wait_for(lambda: _job(runner_env, second).state == "done")
    done = _job(runner_env, first)
    assert done.state == "done" and done.result == {"url": "/done"}
    assert not log_path(runner_env.cfg.data_dir, first).exists()  # 成功的任务不留日志


def test_cancel_running_job_kills_its_process(runner_env):
    job_id = _submit(runner_env, "run", sleep=60)
    wait_for(lambda: _job(runner_env, job_id).progress == "子进程已启动")
    process = runner_env.runner._processes[job_id]
    started = time.monotonic()
    assert runner_env.runner.cancel(job_id)
    assert process.poll() is not None and time.monotonic() - started < 15
    assert _job(runner_env, job_id).state == "cancelled"
    wait_for(lambda: not runner_env.runner.running())
    assert not runner_env.runner.cancel(job_id)  # 已经结束


def test_cancelled_queued_job_never_starts(runner_env):
    blocker = _submit(runner_env, "run", sleep=2)
    queued = _submit(runner_env, "rebuild", outcome="crash")
    assert runner_env.runner.cancel(queued)
    wait_for(lambda: _finished(runner_env, blocker))
    time.sleep(1)  # 给队列线程时间取下一个任务
    job = _job(runner_env, queued)
    assert (job.state, job.progress, job.error) == ("cancelled", "", "")


def test_crashed_worker_is_marked_failed_with_log_tail(runner_env):
    job_id = _submit(runner_env, "review", outcome="crash")
    job = wait_for(lambda: _finished(runner_env, job_id))
    assert job.state == "failed" and "退出码 3" in job.error and "模拟崩溃" in job.error
    assert log_path(runner_env.cfg.data_dir, job_id).is_file()  # 失败的任务保留日志
    failed = _submit(runner_env, "review", outcome="fail")
    assert wait_for(lambda: _finished(runner_env, failed)).error == "模拟失败"


def test_shutdown_pauses_unfinished_jobs(runner_env):
    """关闭书架：结束子进程，进行中和排队中的任务都标为已暂停（下次打开点「继续」），不标为失败。"""
    job_id = _submit(runner_env, "run", sleep=60)
    queued = _submit(runner_env, "rebuild")  # 同一条队列，排在后面
    wait_for(lambda: _job(runner_env, job_id).progress == "子进程已启动")
    process = runner_env.runner._processes[job_id]
    runner_env.runner.shutdown()
    assert process.poll() is not None
    for job in (_job(runner_env, job_id), _job(runner_env, queued)):
        assert job.state == "paused" and "软件关掉时还没做完" in job.progress and job.error == ""


def test_real_worker_process(example_config: Path):
    """真实的 python -m lecture_analyzer.worker：一个能完成的任务和一个被课件关卡挡住的任务。"""
    cfg = load_config(example_config)
    db = cfg.data_dir / "lecture.db"
    runner = JobRunner(cfg, db)
    runner.start()  # 先成为执行器（启动时会把表里没结束的任务当成上次留下的），再提交任务
    with Library(db) as library:
        store = JobStore(library)
        ready = library.add_course("病毒学", CourseSettings())
        library.update_course(ready.id, slides="none")
        blocked = library.add_course("药理学", CourseSettings())
        jobs = [store.add(ready, "run", {}), store.add(blocked, "run", {})]
    runner.submit(jobs[0].id)
    try:
        env = SimpleNamespace(db=db)
        done, failed = (wait_for(lambda job=job: _finished(env, job.id), timeout=90) for job in jobs)
    finally:
        runner.shutdown()
    assert done.state == "done" and done.result["summary"] == "每一讲都已经做好，没有改动" and done.result["unchanged"]
    assert failed.state == "failed" and "是否提供课件" in failed.error


# ---------- 各类任务的处理（在当前进程里执行，假模型才生效） ----------


def _run_inline(env, kind: str, params: dict, course_id: int | None = None) -> Job:
    db = env.cfg.data_dir / "lecture.db"
    with Library(db) as library:
        course = library.course_by_id(course_id or env.course_id)
        job = JobStore(library).add(course, kind, params)
    run_job(env.cfg, db, job.id)
    with Library(db) as library:
        return JobStore(library).get(job.id)


def test_run_and_rebuild_jobs(m1_env, monkeypatch):
    seen: list[str] = []
    original = JobStore.report
    monkeypatch.setattr(JobStore, "report", lambda self, job_id, message: (seen.append(message),
                                                                            original(self, job_id, message)))
    job = _run_inline(m1_env, "run", {"lectures": [m1_env.lecture_id]})
    assert job.state == "done", job.error
    assert job.result == {"url": f"/lectures/{m1_env.lecture_id}", "summary": "处理了 1 讲"}
    assert "第 3 讲 · 开始「转写」…" in seen and "第 3 讲 · 整合课程记忆：第 3 讲…" in seen
    assert _run_inline(m1_env, "run", {}).result["summary"] == "每一讲都已经做好，没有改动"

    assert _run_inline(m1_env, "rebuild", {}).result["summary"] == "考点分章已经是最新的，没有改动"
    m1_env.routes["IntegrationResult"] = [integration_json(LECTURE_NOTES, chapter="药理学总论")]
    rebuilt = _run_inline(m1_env, "rebuild", {"from_seq": 3})
    assert rebuilt.result["summary"] == "1 讲的考点重新分好了章"
    forced = _run_inline(m1_env, "run", {"lectures": [m1_env.lecture_id], "force": ["validate"]})
    assert forced.state == "done" and m1_env.asr.calls == 1  # 只重跑校验及其后的步骤，不重新转写


def test_material_and_model_jobs(m1_env, monkeypatch):
    pdf = _pdf(m1_env.tmp_path / "第二章.pdf", 2)
    imported = _run_inline(m1_env, "import_material", {"paths": [str(pdf)], "kind": "slides", "process": False})
    assert imported.state == "done", imported.error
    assert imported.result["url"].startswith("/materials/") and imported.result["summary"] == "导入了 1 份资料"
    retried = _run_inline(m1_env, "import_material", {"paths": [str(pdf)], "kind": "slides", "process": False})
    assert retried.result["summary"] == "导入了 0 份资料，1 份之前已导入、沿用原来的"  # 重试不重复导入
    assert retried.result["url"] == imported.result["url"]
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        assert library.course_by_id(m1_env.course_id).slides == "provided"  # 导入课件即视为提供课件
    missing = _run_inline(m1_env, "import_material", {"paths": [str(m1_env.tmp_path / "没有.pdf")], "kind": "slides"})
    assert missing.state == "failed" and "没有找到可以导入的文档" in missing.error
    def fake_provider(profile):  # 逐页识别
        provider = FakeProvider([], profile.model_copy(update={"model": "fake-model"}))
        provider._complete = lambda parts, **kw: _answer(parts, {(1, 2): _digest_json([1, 2])})
        return provider

    monkeypatch.setattr(ingest, "create_provider", fake_provider)
    processed = _run_inline(m1_env, "process_material", {"materials": []})  # 继续处理所有没处理完的资料
    assert processed.state == "done", processed.error
    assert processed.result["url"] == f"/courses/{m1_env.course_id}#materials"

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        job = JobStore(library).add(None, "download_models", {"spec": "llm:gemini"})
    run_job(m1_env.cfg, m1_env.cfg.data_dir / "lecture.db", job.id)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        downloaded = JobStore(library).get(job.id)
    assert downloaded.state == "done" and downloaded.result["summary"] == "模型都已下载"


def test_one_runner_per_library(runner_env):
    """同一个书库只有一个执行器：后打开的只提交任务，由先打开的执行；在后打开的那里取消，执行器结束进程。"""
    second = JobRunner(runner_env.cfg, runner_env.db,
                       command=lambda job_id: [sys.executable, str(STUB), str(runner_env.db), str(job_id)])
    second.start()
    try:
        assert runner_env.runner.owner and not second.owner and second.running() == []
        with Library(runner_env.db) as library:
            job = JobStore(library).add(library.course_by_id(runner_env.course_id), "run", {"sleep": 60})
        second.submit(job.id)  # 只唤醒自己（没有队列线程），由第一个执行器从任务表里取走
        wait_for(lambda: _job(runner_env, job.id).progress == "子进程已启动")
        process = runner_env.runner._processes[job.id]
        assert second.cancel(job.id)  # 只改任务表
        wait_for(lambda: process.poll() is not None, timeout=15)
        assert _job(runner_env, job.id).state == "cancelled"
    finally:
        second.shutdown()
    runner_env.runner.shutdown()
    third = JobRunner(runner_env.cfg, runner_env.db)
    third.start()  # 先打开的关掉之后，锁就释放了
    assert third.owner
    third.shutdown()


def test_pause_running_job_kills_process_and_resume_runs_it_again(runner_env):
    job_id = _submit(runner_env, "run", sleep=60)
    wait_for(lambda: _job(runner_env, job_id).progress == "子进程已启动")
    process = runner_env.runner._processes[job_id]
    assert runner_env.runner.pause(job_id) and not runner_env.runner.pause(job_id)
    assert process.poll() is not None
    wait_for(lambda: not runner_env.runner.running())
    assert _job(runner_env, job_id).state == "paused"  # 子进程被结束后不会被标为失败
    assert not log_path(runner_env.cfg.data_dir, job_id).exists()
    with Library(runner_env.db) as library:  # 继续前改成很快完成的参数（真实任务靠"已完成的步骤不重做"接着做）
        library.conn.execute("UPDATE job SET params = '{}' WHERE id = ?", (job_id,))
        library.conn.commit()
    assert runner_env.runner.resume(job_id) and not runner_env.runner.resume(job_id)
    assert wait_for(lambda: _finished(runner_env, job_id)).state == "done"


def test_pause_all_and_resume_all(runner_env):
    running = _submit(runner_env, "run", sleep=60)
    queued = _submit(runner_env, "rebuild")
    wait_for(lambda: _job(runner_env, running).progress == "子进程已启动")
    assert runner_env.runner.pause_all() == 2
    wait_for(lambda: not runner_env.runner.running())
    time.sleep(1)  # 暂停后队列不会接着取下一个
    assert {_job(runner_env, i).state for i in (running, queued)} == {"paused"}
    assert runner_env.runner.pause_all() == 0
    runner_env.runner.cancel(running)
    assert runner_env.runner.resume_all() == 1
    assert wait_for(lambda: _finished(runner_env, queued)).state == "done"
    assert runner_env.runner.resume_all() == 0


def test_clear_failed_removes_logs_but_not_jobs_still_stopping(runner_env):
    crashed = _submit(runner_env, "review", outcome="crash")
    wait_for(lambda: _finished(runner_env, crashed))
    wait_for(lambda: not runner_env.runner.running())
    log = log_path(runner_env.cfg.data_dir, crashed)
    assert log.is_file()
    stopping = _submit(runner_env, "run", sleep=60)
    wait_for(lambda: _job(runner_env, stopping).progress == "子进程已启动")
    with Library(runner_env.db) as library:
        assert JobStore(library).cancel(stopping)  # 只改任务表（如在另一个书架程序里取消），进程还没结束
    assert runner_env.runner.clear_failed() == 1  # 还在结束进程、收尾的任务这次不删
    assert not log.exists() and _job(runner_env, stopping).state == "cancelled"
    wait_for(lambda: not runner_env.runner.running(), timeout=15)
    assert runner_env.runner.clear_failed() == 1 and runner_env.runner.clear_failed() == 0


def test_job_paused_elsewhere_is_stopped(runner_env):
    """在另一个书架程序里暂停（只改了任务表）：执行器发现后结束子进程。"""
    job_id = _submit(runner_env, "run", sleep=60)
    wait_for(lambda: _job(runner_env, job_id).progress == "子进程已启动")
    with Library(runner_env.db) as library:
        assert JobStore(library).pause(job_id)
    wait_for(lambda: not runner_env.runner.running(), timeout=15)
    assert _job(runner_env, job_id).state == "paused"


def test_library_open_retries_transient_disk_io_only(tmp_path: Path, monkeypatch):
    import sqlite3

    from lecture_analyzer import library as lib_mod

    monkeypatch.setattr(lib_mod, "_OPEN_RETRY_DELAYS", (0.0, 0.0, 0.0))
    real_migrate = lib_mod.migrate
    db = tmp_path / "lecture.db"

    # 1) 瞬时 disk I/O error：重试后恢复成功
    calls = 0

    def flaky_once(conn, backups):
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise sqlite3.OperationalError("disk I/O error")
        return real_migrate(conn, backups)

    monkeypatch.setattr(lib_mod, "migrate", flaky_once)
    with Library(db) as library:
        assert library.courses() == []
    assert calls == 3

    # 2) 真实损坏 / 非数据库错误：绝不重试，第 1 次立即抛出
    for permanent_msg in ("database disk image is malformed", "file is not a database"):
        perm_calls = 0

        def always_corrupt(conn, backups, *, msg=permanent_msg):
            nonlocal perm_calls
            perm_calls += 1
            raise sqlite3.OperationalError(msg)

        monkeypatch.setattr(lib_mod, "migrate", always_corrupt)
        with pytest.raises(sqlite3.OperationalError, match=permanent_msg):
            Library(db)
        assert perm_calls == 1

    # 3) 瞬时错误耗尽全部重试：抛出原错误
    exhausted_calls = 0

    def always_transient(conn, backups):
        nonlocal exhausted_calls
        exhausted_calls += 1
        raise sqlite3.OperationalError("locking protocol")

    monkeypatch.setattr(lib_mod, "migrate", always_transient)
    with pytest.raises(sqlite3.OperationalError, match="locking protocol"):
        Library(db)
    assert exhausted_calls == 1 + len(lib_mod._OPEN_RETRY_DELAYS)
