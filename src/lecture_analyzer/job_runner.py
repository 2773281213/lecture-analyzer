"""后台任务执行器：每个任务一个子进程；重任务、轻任务各一条队列，各自按提交顺序一个个执行。

- 子进程是 `python -m lecture_analyzer.worker <配置文件> <任务编号>`：转写占满显卡甚至崩溃都不影响界面，
  每个任务结束后显存全部释放；
- 排队以任务表为准：提交时只唤醒队列，队列线程从表里取最早的排队任务；
- 取消：排队中的直接标为已取消；进行中的先标为已取消，再结束整个子进程树（含 ffmpeg 等）。
  "开始执行"和"取消"在同一把锁里完成，不会出现标了取消、进程却没被结束的情况；
- 暂停与取消一样结束子进程，只是标为已暂停；继续时改回排队中并唤醒队列，已完成的步骤不重做；
- 子进程没写结果就退出（崩溃、被结束）时标为失败，失败原因附上日志的最后几行；
  日志在 data/work/jobs/，只保留失败的任务的；
- 关闭书架时结束所有子进程，没做完的任务（含排队中的）标为已暂停；书架意外退出的，下次启动时同样标为已暂停。
  打开书架后点「全部继续」接着做（已完成的步骤、已识别的页不重做）；
- 清理失败：删除失败和已取消的任务记录及其日志；刚取消、进程还在结束中的这次不删；
  任务记录在别的书架程序里被清理掉时，子进程退出后照常收尾（只删日志）；
- 同一个书库同一时间只有一个执行器（锁文件 data/work/jobs/runner.lock，进程退出时系统自动释放）：
  例如开着桌面程序又运行 `lec serve`，后打开的只提交任务，由先打开的执行，也不会把先打开的那个正在执行的任务
  当成上次没执行完的；在后打开的书架里取消任务（只改任务表），执行器两秒内发现并结束进程。
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import traceback
from contextlib import suppress
from collections.abc import Callable
from pathlib import Path
from typing import IO

from .config import AppConfig
from .jobs import LANES, JobStore
from .library import Library, LibraryError
from .locks import lock_file, unlock_file
from .proc import NO_WINDOW, kill_tree

POLL_SECONDS = 2.0  # 队列线程没被唤醒时，隔这么久查一次任务表
CANCEL_POLL_SECONDS = 2.0  # 任务运行期间隔这么久看一次是否在别处被取消
LOG_TAIL_LINES = 8

Command = Callable[[int], list[str]]


def worker_command(cfg: AppConfig) -> Command:
    """子进程的命令行：用同一个 Python 运行 worker，并传入配置文件（子进程重新读取配置和密钥）。"""
    config = cfg.source or cfg.root / "config.toml"
    return lambda job_id: [sys.executable, "-m", "lecture_analyzer.worker", str(config), str(job_id)]


def log_path(data_dir: Path, job_id: int) -> Path:
    return data_dir / "work" / "jobs" / f"job-{job_id}.log"


class RunnerLock:
    """书库的执行器锁：拿到锁的进程负责执行这个书库的后台任务。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.file: IO[bytes] | None = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        file: IO[bytes] | None = None
        try:
            file = self.path.open("a+b")
            lock_file(file)
        except OSError:  # 别的进程拿着锁或文件暂时不可打开
            if file is not None:
                file.close()
            return False
        self.file = file
        return True

    def release(self) -> None:
        if self.file is None:
            return
        with suppress(OSError):
            unlock_file(self.file)
        self.file.close()
        self.file = None


def _tail(path: Path) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
    except OSError:
        return ""
    return ("：\n" + "\n".join(lines[-LOG_TAIL_LINES:])) if lines else ""


class JobRunner:
    def __init__(self, cfg: AppConfig, db_path: Path, command: Command | None = None) -> None:
        self.cfg = cfg
        self.db_path = db_path
        self.command = command or worker_command(cfg)
        self._lock = threading.Lock()
        self._processes: dict[int, subprocess.Popen[bytes]] = {}
        self._wake = {lane: threading.Event() for lane in LANES}
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._owner_lock = RunnerLock(log_path(cfg.data_dir, 0).with_name("runner.lock"))
        self.owner = False  # 是否由本进程执行这个书库的任务

    def start(self) -> None:
        """成为这个书库的执行器：先把上次没执行完的任务标为已暂停，再启动两条队列。
        别的书架程序已经在执行这个书库的任务时，本进程只提交任务。"""
        if not self.owner and not self.prepare_owner():
            return
        if not self._threads:
            self._threads = [threading.Thread(target=self._loop, args=(lane,), name=f"lec-jobs-{lane}", daemon=True)
                             for lane in LANES]
            for thread in self._threads:
                thread.start()

    def prepare_owner(self) -> bool:
        """只拿执行器锁并标记 owner，不启动队列线程（供宿主先启动共享 Broker 再启动任务队列）。"""
        if self.owner or not self._owner_lock.acquire():
            return False
        try:
            with Library(self.db_path) as library:
                JobStore(library).pause_interrupted()
        except BaseException:  # 书库打不开等：放开执行器锁，别的书架程序（或下次启动）还能接手
            self._owner_lock.release()
            raise
        self.owner = True
        return True

    def submit(self, job_id: int) -> None:
        """任务已经写进任务表（排队中）：唤醒队列。"""
        for event in self._wake.values():
            event.set()

    def cancel(self, job_id: int) -> bool:
        """取消排队中或进行中的任务；任务已经结束时返回 False。"""
        with self._lock:
            with Library(self.db_path) as library:
                if not JobStore(library).cancel(job_id):
                    return False
            process = self._processes.get(job_id)
        if process is not None:
            kill_tree(process)
            self._cancel_harness_turn(job_id)
        return True

    def pause(self, job_id: int) -> bool:
        """暂停排队中或进行中的任务（进行中的结束子进程）；其他状态返回 False。"""
        with self._lock:
            with Library(self.db_path) as library:
                if not JobStore(library).pause(job_id):
                    return False
            process = self._processes.get(job_id)
        if process is not None:
            kill_tree(process)
            self._cancel_harness_turn(job_id)
        return True

    def resume(self, job_id: int) -> bool:
        """已暂停的任务改回排队中并唤醒队列；不是暂停状态时返回 False。"""
        with Library(self.db_path) as library:
            if not JobStore(library).resume(job_id):
                return False
        self.submit(job_id)
        return True

    def pause_all(self) -> int:
        """暂停所有排队中和进行中的任务，返回暂停了几个。先暂停排队中的，免得结束进行中的任务后队列接着取下一个。"""
        with Library(self.db_path) as library:
            jobs = JobStore(library).active_jobs()
        jobs.sort(key=lambda job: job.state != "queued")
        return sum(self.pause(job.id) for job in jobs)

    def resume_all(self) -> int:
        """继续所有已暂停的任务，返回继续了几个。"""
        with Library(self.db_path) as library:
            jobs = JobStore(library).paused_jobs()
        return sum(self.resume(job.id) for job in jobs)

    def clear_failed(self) -> int:
        """删除失败和已取消的任务记录及其日志，返回删除了几个。

        刚取消、子进程还在结束中的任务这次不删（收尾时要读它的状态），下次再清理。"""
        with self._lock, Library(self.db_path) as library:
            store = JobStore(library)
            ids = [job.id for job in store.failed_jobs() if job.id not in self._processes]
            removed = store.remove(ids)
        for job_id in ids:
            with suppress(OSError):  # Windows：日志还被别的进程占用时删不掉，留给那边收尾
                log_path(self.cfg.data_dir, job_id).unlink(missing_ok=True)
        return removed

    def running(self) -> list[int]:
        with self._lock:
            return list(self._processes)

    def _cancel_harness_turn(self, job_id: int) -> None:
        """取消该任务在 Broker 里的在途 turn（Claude interrupt / agy session/cancel）；只在宿主内操作，失败不抛。"""
        try:
            from .llm.harness.broker import cancel_job as broker_cancel_job

            broker_cancel_job(job_id)
        except Exception:  # noqa: BLE001 —— 取消联动失败还有杀 worker 兜底，不能影响取消主流程
            pass

    def shutdown(self) -> None:
        """关闭书架：不再取新任务，没做完的任务标为已暂停，结束正在运行的子进程。
        只提交任务、不执行的书架程序关闭时不动任务表（任务由别的书架程序执行）。"""
        self._stop.set()
        for event in self._wake.values():
            event.set()
        with self._lock:
            processes = dict(self._processes)
            if self.owner:  # 先改状态再结束进程：收尾时看到已暂停，不会标为失败
                with Library(self.db_path) as library:
                    JobStore(library).pause_interrupted()
        for job_id, process in processes.items():
            kill_tree(process)
            self._cancel_harness_turn(job_id)
        current = threading.current_thread()
        for thread in self._threads:
            if thread is not current:
                thread.join(timeout=15)
        self._threads = []
        self._owner_lock.release()
        self.owner = False

    # ---------- 队列线程 ----------

    def _loop(self, lane: str) -> None:
        while not self._stop.is_set():
            try:
                job_id = self._next(lane)
                if job_id is None:
                    self._wake[lane].wait(POLL_SECONDS)
                    self._wake[lane].clear()
                    continue
                self._run(job_id)
            except Exception:  # 队列线程不能退出：打印错误，稍后再试
                traceback.print_exc()
                self._stop.wait(POLL_SECONDS)

    def _next(self, lane: str) -> int | None:
        with Library(self.db_path) as library:
            job = JobStore(library).next_queued(lane)
        return job.id if job else None

    def _run(self, job_id: int) -> None:
        log = log_path(self.cfg.data_dir, job_id)
        log.parent.mkdir(parents=True, exist_ok=True)
        process: subprocess.Popen[bytes] | None = None
        try:
            with log.open("wb") as output:
                process = self._launch(job_id, output)
                if process is None:
                    return
                code = self._wait(job_id, process)
            self._settle(job_id, code, log)
        except BaseException:
            if process is not None and process.poll() is None:
                kill_tree(process)
            raise
        finally:  # 收尾之后才移出：清理失败时不会删掉还在收尾的任务，running() 为空时状态都已写好
            if process is not None:
                with self._lock:
                    self._processes.pop(job_id, None)
            else:  # 没启动子进程（启动前已取消、书架正在关闭或启动失败）：日志是空的，失败原因已写进任务表
                with suppress(OSError):
                    log.unlink(missing_ok=True)

    def _launch(self, job_id: int, output: IO[bytes]) -> subprocess.Popen[bytes] | None:
        """标为进行中并启动子进程；任务已被取消、书架正在关闭时返回 None。"""
        with self._lock, Library(self.db_path) as library:
            store = JobStore(library)
            if self._stop.is_set() or not store.start(job_id):
                return None
            try:
                process = subprocess.Popen(
                    self.command(job_id), stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                    creationflags=NO_WINDOW, env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                )
            except OSError as exc:
                store.fail(job_id, f"无法启动任务进程：{exc}")
                return None
            self._processes[job_id] = process
            return process

    def _wait(self, job_id: int, process: subprocess.Popen[bytes]) -> int:
        """等子进程结束；任务在别的书架程序里被取消、暂停或删除时结束它。"""
        while True:
            try:
                return process.wait(timeout=CANCEL_POLL_SECONDS)
            except subprocess.TimeoutExpired:
                with Library(self.db_path) as library:
                    try:
                        stopped = JobStore(library).get(job_id).state in ("cancelled", "paused")
                    except LibraryError:  # 任务记录已被清理（例如课程被删除）
                        stopped = True
                if stopped:
                    kill_tree(process)
                    self._cancel_harness_turn(job_id)

    def _settle(self, job_id: int, code: int, log: Path) -> None:
        """子进程退出后：没写结果的（崩溃、被结束）标为失败；只保留失败任务的日志。"""
        with Library(self.db_path) as library:
            store = JobStore(library)
            try:
                if store.get(job_id).state == "running":
                    store.fail(job_id, f"任务进程意外退出（退出码 {code}）{_tail(log)}")
                state = store.get(job_id).state
            except LibraryError:  # 任务记录已在别的书架程序里被清理
                state = ""
        if state != "failed":
            log.unlink(missing_ok=True)
