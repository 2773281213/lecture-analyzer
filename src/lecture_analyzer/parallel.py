"""有限并发：只把耗时的模型调用放进线程，写库、记账和进度留在提交任务的线程里。

沿用逐页识别（pipeline/ingest.py）的做法：ThreadPoolExecutor + as_completed，完成一项就交出结果，
不另起一套调度。书库连接是 sqlite3.connect 的默认参数（check_same_thread=True，见 library.py），
不能跨线程使用；所以这里只负责调度，worker 里只做模型调用、读写缓存文件这类不碰书库的事，
结果由 on_done 在调用方线程逐项处理（落库、log_call、进度汇报）。

- 结果按提交顺序返回，与串行版本一致（完成顺序可以不同）；
- 某一项失败后不再提交新任务，已经开始的项照常完成并交给 on_done（已完成的不丢），最后抛出最早的错误；
- stop 返回真（任务被暂停或取消）时同样不再提交新任务，等在跑的项结束后抛 ParallelStopped；
- poll 在等待期间由主线程定期调用：给“线程里每请求一次、主线程及时记账”的场景用（如大模型转写）；
- 调度循环里出现任何异常（含 Ctrl+C 的 KeyboardInterrupt、on_done / on_submit / stop / poll 抛错）时，
  不再提交新任务，对已经在跑的 future 逐个等完并尽力调用 on_done / on_error；回调里的二次异常只打印，
  不掩盖原始异常，最后重新抛出原始异常；
- 并发度小于 2 时退回逐个执行，行为与改动前完全一样。
"""

from __future__ import annotations

import contextvars
import traceback
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import TypeVar

T = TypeVar("T")
R = TypeVar("R")

STOP_MESSAGE = "任务已暂停或取消，不再提交新的请求"
POLL_SECONDS = 0.1  # 等并发请求时多久回主线程一次（处理线程里攒下的用量等）


class ParallelStopped(RuntimeError):
    """收到暂停或取消信号：已完成的项都已交给 on_done，之后不再提交新任务。"""


def run_ordered(
    items: Sequence[T],
    worker: Callable[[T], R],
    *,
    workers: int,
    on_submit: Callable[[int], None] | None = None,
    on_done: Callable[[int, R], None] | None = None,
    on_error: Callable[[int, BaseException], None] | None = None,
    stop: Callable[[], bool] | None = None,
    poll: Callable[[], None] | None = None,
) -> list[R]:
    """用有限的线程执行互不依赖的任务，按提交顺序返回结果。

    worker 只做模型调用；on_submit、on_done、on_error、poll 都在调用方线程调用，可以安全地写书库。
    on_error 在错误交给调用方之前先调用，便于把失败请求已消耗的用量记进账。
    """
    total = len(items)
    limit = max(int(workers), 1)

    def poll_now() -> None:
        if poll is not None:
            poll()

    if limit <= 1 or total <= 1:
        results: list[R] = []
        for index, item in enumerate(items):
            if stop is not None and stop():
                poll_now()
                raise ParallelStopped(STOP_MESSAGE)
            if on_submit is not None:
                on_submit(index)
            try:
                result = worker(item)
            except BaseException as exc:
                poll_now()
                if on_error is not None:
                    on_error(index, exc)
                raise
            poll_now()
            if on_done is not None:
                on_done(index, result)
            results.append(result)
        poll_now()
        return results

    done_results: dict[int, R] = {}
    errors: dict[int, BaseException] = {}
    next_index = 0
    stopped = False
    callback_error: BaseException | None = None

    def take(future: Future[R], index: int) -> None:
        """交付一项：工作线程的异常交给 on_error，成功交给 on_done；回调异常向外抛。"""
        try:
            result = future.result()
        except BaseException as exc:
            errors[index] = exc
            if on_error is not None:
                on_error(index, exc)
            return
        done_results[index] = result
        if on_done is not None:
            on_done(index, result)

    def submit_ready(pool: ThreadPoolExecutor, futures: dict[Future[R], int]) -> None:
        nonlocal next_index, stopped
        while next_index < total and len(futures) < limit and not errors:
            if stop is not None and stop():
                stopped = True
                return
            index = next_index
            next_index += 1
            if on_submit is not None:
                on_submit(index)
            # 线程池不自动继承 ContextVar：复制提交者上下文，让 job_id / 取消作用域等跟随任务进线程。
            context = contextvars.copy_context()
            futures[pool.submit(context.run, worker, items[index])] = index

    def drain(futures: dict[Future[R], int]) -> BaseException | None:
        """调度循环异常后：不再提交，把剩下的 future 逐个等完并尽力交付。

        回调里的二次异常只打印（有原始异常时不能掩盖它），返回第一个回调异常供无原始异常时抛出。
        """
        first: BaseException | None = None
        while futures:
            try:
                finished, _ = wait(futures, return_when=FIRST_COMPLETED, timeout=POLL_SECONDS)
            except BaseException as exc:  # 又一次 Ctrl+C 等：记下来，继续把在跑的项等完
                if first is None:
                    first = exc
                traceback.print_exc()
                continue
            try:
                poll_now()
            except BaseException as exc:
                if first is None:
                    first = exc
                traceback.print_exc()
            for future in finished:
                index = futures.pop(future)
                try:
                    take(future, index)
                except BaseException as exc:
                    if first is None:
                        first = exc
                    traceback.print_exc()
        return first

    with ThreadPoolExecutor(max_workers=min(limit, total)) as pool:
        futures: dict[Future[R], int] = {}
        try:
            submit_ready(pool, futures)
            while futures:
                finished, _ = wait(futures, return_when=FIRST_COMPLETED, timeout=POLL_SECONDS)
                poll_now()
                for future in finished:
                    index = futures.pop(future)
                    take(future, index)  # 回调异常在这里抛出，交给下面的 except
                submit_ready(pool, futures)
        except BaseException as exc:  # 包括 KeyboardInterrupt；不再提交，等已经开始的项
            if callback_error is None:
                callback_error = exc
        finally:
            # 无论正常还是异常退出，剩下的 future 都要交付；已有原始异常时回调异常只打印
            remaining_error = drain(futures)
            if remaining_error is not None and callback_error is None:
                callback_error = remaining_error
            try:
                poll_now()
            except BaseException as exc:
                if callback_error is None:
                    callback_error = exc
                traceback.print_exc()
    if callback_error is not None:
        raise callback_error
    if errors:
        raise errors[min(errors)]
    if stopped:
        raise ParallelStopped(STOP_MESSAGE)
    return [done_results[index] for index in sorted(done_results)]
