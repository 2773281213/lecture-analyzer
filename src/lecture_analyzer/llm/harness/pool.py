"""常驻会话池：Broker 内维护各 Harness 的常驻会话进程，按 (course_id, purpose) 路由。

- 同一会话同一时刻只跑一轮（per-session 锁）；
- 跨会话的推理并发沿用 harness_slot 按 harness_kind 限流；
- pool_max_processes 限制每个 harness 的常驻进程数，满员按 LRU 回收空闲进程；idle_timeout_s 到期也回收；
- 会话键含 harness/profile/model/schema：任一变化即作废旧映射、新建原生会话；
- 原生会话在服务端丢失（HarnessSessionLost）时作废映射并本轮重建一次。
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..base import HarnessChannel, LLMError
from . import (
    HARNESS_QUEUE_TIMEOUT_CAP_S,
    HarnessCancelled,
    HarnessRequest,
    HarnessResponse,
    HarnessSessionLost,
    HarnessTransientError,
    harness_slot,
    is_session_uuid,
)
from .acp_persistent import AcpPersistentSession
from .antigravity_persistent import AntigravityPersistentSession
from .claude_persistent import ClaudePersistentSession
from .guards import schema_content_hash, session_prefix_hash
from .sessions import SessionStore

_LOG = logging.getLogger(__name__)
# 一次重置/一批重置共享的总等待时限（秒）：所有作用域共用，明显小于 Broker 客户端 HTTP 超时（30 秒）
_SCOPE_RESET_TIMEOUT_S = 10.0
_POLL_SECONDS = 0.1  # 作用域锁/并发槽等待时检查取消事件的间隔


class ResetResult:
    """重置结果：cleaned=已重置数，busy=忙碌未重置数，unconfirmed=Broker 已受理但响应未确认。"""

    __slots__ = ("cleaned", "busy", "unconfirmed")

    def __init__(self, cleaned: int = 0, busy: int = 0, *, unconfirmed: bool = False) -> None:
        self.cleaned = int(cleaned)
        self.busy = int(busy)
        self.unconfirmed = bool(unconfirmed)

    def __iter__(self):
        yield self.cleaned
        yield self.busy

    def __eq__(self, other: object) -> bool:
        if isinstance(other, ResetResult):
            return (self.cleaned, self.busy, self.unconfirmed) == (
                other.cleaned, other.busy, other.unconfirmed,
            )
        if isinstance(other, tuple):
            if len(other) == 2:
                return (self.cleaned, self.busy) == other
            if len(other) == 3:
                return (self.cleaned, self.busy, self.unconfirmed) == other
        return NotImplemented

    def __repr__(self) -> str:
        return f"ResetResult(cleaned={self.cleaned}, busy={self.busy}, unconfirmed={self.unconfirmed})"


def _schema_json(schema: Any) -> str:
    if schema is None:
        return ""
    return json.dumps(schema.model_json_schema(), ensure_ascii=False, separators=(",", ":"))


def _schema_name(schema: Any) -> str:
    return schema.__name__ if schema is not None else ""


def _workspace_mode(workspace_dir: Any) -> bool:
    """本轮是否真的把课程工作区挂成了 cwd（与驱动 _has_workspace 同口径）。"""
    if workspace_dir is None:
        return False
    try:
        return Path(workspace_dir).is_dir()
    except (TypeError, OSError):
        return False


# 条件删除用的身份键：记录仍与旧快照在这些字段上全部一致才允许删除。
# 含纪元（scope_epoch）与最近一次 request_id：新身份或新纪元/新一轮写下的映射不会被旧失效流程删掉。
_RECORD_IDENTITY_KEYS = (
    "harness_kind", "profile_name", "model", "schema_hash", "fingerprint", "prefix_hash",
    "native_session_id", "scope_epoch", "last_request_id",
)


def _record_identity(record: dict[str, Any] | None) -> dict[str, Any]:
    source = record or {}
    return {key: source.get(key) for key in _RECORD_IDENTITY_KEYS}


class _RequestCancel:
    """持久请求的统一取消目标：排队阶段只置位 Event，真正进入 turn 后才转发 session.cancel()。"""

    __slots__ = ("event", "_session", "_running", "_lock")

    def __init__(self) -> None:
        self.event = threading.Event()
        self._session: Any = None
        self._running = False
        self._lock = threading.Lock()

    def attach(self, session: Any) -> None:
        """登记本轮（可能重建后）的会话；此时还未进入 turn，取消只置位排队事件。"""
        with self._lock:
            self._session = session
            self._running = False

    def begin_turn(self) -> bool:
        """在拿到并发槽、即将调用 session.turn 前登记运行态；已取消则返回 False。"""
        with self._lock:
            if self.event.is_set():
                return False
            self._running = True
            return True

    def end_turn(self) -> None:
        """turn 已结束：之后到达的取消不再转发给这个会话，避免污染下一轮。"""
        with self._lock:
            self._running = False

    def cancel(self) -> None:
        """取消请求；只有 turn 正在运行才转发 session.cancel()，排队阶段仅置位事件。"""
        self.event.set()
        with self._lock:
            session = self._session if self._running else None
        if session is not None:
            session.cancel()


class HarnessPool:
    def __init__(self, store: SessionStore) -> None:
        self._store = store
        self._lock = threading.Lock()
        self._sessions: dict[tuple[Any, ...], Any] = {}
        self._session_locks: dict[tuple[Any, ...], threading.Lock] = {}
        self._last_used: dict[tuple[Any, ...], float] = {}
        self._busy: set[tuple[Any, ...]] = set()
        # 在途 turn 登记表：request_id → session，以及按 job_id / 会话作用域的反向索引，
        # 供取消联动（JobRunner.cancel → 取消该 job 的在途 turn）与重置（先取消在途再清映射）使用。
        self._inflight_lock = threading.Lock()
        self._inflight_sessions: dict[str, Any] = {}
        self._inflight_identities: dict[str, tuple[str, str]] = {}
        self._inflight_scopes: dict[str, tuple[int | None, str]] = {}
        self._job_requests: dict[int, set[str]] = {}
        self._scope_requests: dict[tuple[int | None, str], set[str]] = {}
        # 每个 (课程, 用途) 最近一次选会话时的身份（kind/档案/型号/schema 哈希/运行时指纹/前缀哈希）：
        # 作为 Store 条件写入之外的第二道防线（同作用域已由作用域锁串行）
        self._scope_identity: dict[tuple[int | None, str], tuple[Any, ...]] = {}
        # 作用域锁：同一 (课程, 用途) 的「读映射→选/建会话→turn→回写/删除」整段串行。
        # 锁顺序固定：作用域锁 → 池锁 → 会话锁 → Store 锁；引用计数归零时移除。
        self._scope_cond = threading.Condition(self._lock)
        self._scope_locks: dict[tuple[int | None, str], threading.Lock] = {}
        self._scope_lock_refs: dict[tuple[int | None, str], int] = {}
        self._scope_reset_intents: dict[tuple[int | None, str], int] = {}

    @property
    def _scope_epoch(self) -> dict[tuple[int | None, str], int]:
        """兼容测试/诊断读取：作用域纪元由 SessionStore 与映射读写共用同一把锁维护。"""
        return self._store._scope_epochs  # noqa: SLF001 —— 只读视图

    # ---- 键与会话对象 ----

    def key_for(
        self, course_id: int | None, purpose: str, profile: HarnessChannel, schema: Any,
        resolved_command: str | None = None, fingerprint: str | None = None,
    ) -> tuple[Any, ...]:
        """池键 = (课程, 用途, kind, 名称, 型号, schema 内容哈希, 运行时指纹)；按请求变化的 effort 不进键。"""
        fp = fingerprint if fingerprint is not None else profile.runtime_fingerprint(resolved_command)
        return (
            course_id, purpose, profile.harness_kind, profile.name, profile.model,
            schema_content_hash(schema), fp,
        )

    def _session_lock(self, key: tuple[Any, ...]) -> threading.Lock:
        with self._lock:
            lock = self._session_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[key] = lock
            return lock

    def _close_session(self, session: Any) -> None:
        try:
            session.close()
        except Exception:  # noqa: BLE001
            _LOG.debug("关闭常驻会话失败", exc_info=True)

    def _drop_locked(self, key: tuple[Any, ...]) -> None:
        session = self._sessions.pop(key, None)
        self._last_used.pop(key, None)
        self._busy.discard(key)
        if session is not None:
            self._close_session(session)

    def drop(self, course_id: int | None, purpose: str, profile: HarnessChannel, schema: Any) -> None:
        with self._lock:
            self._drop_locked(self.key_for(course_id, purpose, profile, schema))

    def _evict_lru_locked(self, kind: str, limit: int) -> None:
        """满员时回收同 harness 里最久未用的空闲会话。

        按“总存活会话数（含排队/忙碌）”判断是否满员——忙碌的不回收但计入上限，
        否则排队中的会话不计入会把常驻进程数顶过 pool_max_processes。
        注意：调用方必须已持有 self._lock（pool.Lock 不可重入，方法内不得再取锁）。
        """
        alive = [key for key in self._sessions if key[2] == kind]
        if len(alive) < limit:
            return
        idle = [key for key in alive if key not in self._busy and key in self._last_used]
        while len(alive) >= limit and idle:
            lru = min(idle, key=lambda key: self._last_used[key])
            idle.remove(lru)
            alive.remove(lru)
            _LOG.debug("Harness 常驻进程池满（%s ≥ %d），LRU 回收 %r", len(alive) + 1, limit, lru)
            self._drop_locked(lru)

    def close_all(self) -> None:
        """宿主退出：先无锁打断所有进程（避免被在途 turn 阻塞），再加锁清空会话表。"""
        with self._lock:
            sessions = list(self._sessions.items())
        for _key, session in sessions:
            try:
                session.force_close()
            except Exception:  # noqa: BLE001
                _LOG.debug("打断常驻会话失败", exc_info=True)
        with self._lock:
            for key in list(self._sessions):
                self._drop_locked(key)

    def pool_stats(self) -> dict[str, dict[str, int]]:
        """返回各 Harness 当前存活进程统计（仅计数，不含路径或会话 ID）。"""
        counts: dict[str, dict[str, int]] = {}
        with self._lock:
            for key in self._sessions:
                kind = str(key[2])
                bucket = counts.setdefault(kind, {"active": 0, "idle": 0, "total": 0})
                if key in self._busy:
                    bucket["active"] += 1
                else:
                    bucket["idle"] += 1
                bucket["total"] += 1
        return counts

    def session_status(self, course_id: int, purpose: str) -> dict[str, Any] | None:
        """读取指定作用域的上下文统计（仅返回轮数与最近输入 token，不回传原生 ID 或路径）。"""
        record = self._store.get(course_id, purpose)
        if not isinstance(record, dict):
            return None
        return {
            "turn_count": int(record.get("turn_count") or 0),
            "last_context_tokens": int(record.get("last_context_tokens") or 0),
        }

    # ---- 取消与重置 ----

    def _register_inflight(self, request_id: str, session: Any, job_id: int | None,
                           course_id: int | None, purpose: str,
                           profile_name: str = "", harness_kind: str = "") -> None:
        with self._inflight_lock:
            self._inflight_sessions[request_id] = session
            self._inflight_identities[request_id] = (str(profile_name), str(harness_kind))
            self._inflight_scopes[request_id] = (course_id, purpose)
            if job_id is not None:
                self._job_requests.setdefault(job_id, set()).add(request_id)
            self._scope_requests.setdefault((course_id, purpose), set()).add(request_id)

    def _unregister_inflight(self, request_id: str, job_id: int | None,
                             course_id: int | None, purpose: str) -> None:
        with self._inflight_lock:
            self._inflight_sessions.pop(request_id, None)
            self._inflight_identities.pop(request_id, None)
            self._inflight_scopes.pop(request_id, None)
            if job_id is not None:
                ids = self._job_requests.get(job_id)
                if ids is not None:
                    ids.discard(request_id)
                    if not ids:
                        self._job_requests.pop(job_id, None)
            ids = self._scope_requests.get((course_id, purpose))
            if ids is not None:
                ids.discard(request_id)
                if not ids:
                    self._scope_requests.pop((course_id, purpose), None)

    def _cancel_requests(self, request_ids: set[str]) -> int:
        """对一批在途请求发中断；返回实际打断的数量。

        常驻会话调用 session.cancel()（无锁，不阻塞在途 turn）；Broker 无状态路径登记的是
        threading.Event，取消时直接置位，由子进程轮询后结束 CLI。两种目标共用同一套 job/作用域索引。
        """
        cancelled = 0
        for request_id in request_ids:
            with self._inflight_lock:
                target = self._inflight_sessions.get(request_id)
            if target is None:
                continue
            try:
                if isinstance(target, threading.Event):
                    if not target.is_set():
                        target.set()
                        cancelled += 1
                else:
                    target.cancel()
                    cancelled += 1
            except Exception:  # noqa: BLE001 —— 打断失败仍有 kill_tree / 超时兜底
                _LOG.debug("取消在途请求失败", exc_info=True)
        return cancelled

    def cancel_job(self, job_id: int) -> int:
        """取消某个后台任务的在途 turn（JobRunner.cancel/pause/shutdown 调用）。"""
        with self._inflight_lock:
            request_ids = set(self._job_requests.get(job_id, ()))
        return self._cancel_requests(request_ids)

    def cancel_scope(self, course_id: int | None, purpose: str) -> int:
        """取消某个会话作用域（课程/用途）的在途 turn。"""
        with self._inflight_lock:
            request_ids = set(self._scope_requests.get((course_id, purpose), ()))
        return self._cancel_requests(request_ids)

    def _cleanup_record(self, record: dict[str, Any]) -> None:
        """按映射里登记过的原生会话做作废清理（只删登记过的 UUID，找不到/失败只记日志）。"""
        kind = record.get("harness_kind")
        session_id = record.get("native_session_id")
        if not isinstance(kind, str) or not session_id:
            return
        from . import cleanup

        try:
            cleanup.clean_native_session(kind, str(session_id))
        except Exception:  # noqa: BLE001 —— 清理只是收尾，绝不能让重置失败
            _LOG.debug("作废清理原生会话 %s（%s）失败", session_id, kind, exc_info=True)

    # ---- 作用域锁 / 纪元 / 阻塞重置（评审修复：同一 (课程, 用途) 整段串行） ----

    def _scope_lock_drop_ref_locked(self, key: tuple[int | None, str]) -> None:
        refs = self._scope_lock_refs.get(key, 0) - 1
        if refs <= 0:
            self._scope_lock_refs.pop(key, None)
            self._scope_locks.pop(key, None)
        else:
            self._scope_lock_refs[key] = refs

    def _acquire_scope_lock(
        self,
        course_id: int | None,
        purpose: str,
        *,
        timeout: float | None = None,
        wait_for_reset: bool = True,
        cancel: threading.Event | None = None,
    ) -> threading.Lock | None:
        """取 (课程, 用途) 作用域锁。普通请求会给排队中的重置让路（wait_for_reset=True）。

        timeout 是本次请求的总排队截止时间；给出 cancel 时短间隔轮询，取消后立即抛 HarnessCancelled。
        """
        key = (course_id, purpose)
        deadline = None if timeout is None else time.monotonic() + timeout

        def check_cancel() -> None:
            if cancel is not None and cancel.is_set():
                raise HarnessCancelled("等待会话上下文排队时请求已取消")

        while True:
            check_cancel()
            if deadline is None and cancel is None:
                self._scope_cond.acquire()
            else:
                if deadline is None:
                    wait = _POLL_SECONDS
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    wait = min(_POLL_SECONDS, remaining) if cancel is not None else remaining
                if not self._scope_cond.acquire(timeout=wait):
                    continue
            try:
                if wait_for_reset:
                    while self._scope_reset_intents.get(key, 0) > 0:
                        check_cancel()
                        if deadline is None:
                            self._scope_cond.wait(timeout=_POLL_SECONDS if cancel is not None else None)
                            continue
                        remain = deadline - time.monotonic()
                        if remain <= 0:
                            return None
                        self._scope_cond.wait(timeout=min(_POLL_SECONDS, remain) if cancel is not None else remain)
                lock = self._scope_locks.get(key)
                if lock is None:
                    lock = threading.Lock()
                    self._scope_locks[key] = lock
                self._scope_lock_refs[key] = self._scope_lock_refs.get(key, 0) + 1
            finally:
                self._scope_cond.release()
            try:
                while True:
                    check_cancel()
                    if deadline is None and cancel is None:
                        acquired = lock.acquire()
                    elif deadline is None:
                        acquired = lock.acquire(timeout=_POLL_SECONDS)
                    else:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            with self._scope_cond:
                                self._scope_lock_drop_ref_locked(key)
                            return None
                        acquired = lock.acquire(
                            timeout=min(_POLL_SECONDS, remaining) if cancel is not None else remaining
                        )
                    if acquired:
                        break
            except BaseException:
                # 还没拿到锁就异常退出（包括排队取消）：归还提前加上的引用并唤醒重置等待者。
                with self._scope_cond:
                    self._scope_lock_drop_ref_locked(key)
                    self._scope_cond.notify_all()
                raise
            with self._scope_cond:
                if cancel is not None and cancel.is_set():
                    lock.release()
                    self._scope_lock_drop_ref_locked(key)
                    self._scope_cond.notify_all()
                    raise HarnessCancelled("等待会话上下文排队时请求已取消")
                # 等锁期间有重置排队：释放锁并回到等待，把优先权让给重置
                if wait_for_reset and self._scope_reset_intents.get(key, 0) > 0:
                    lock.release()
                    self._scope_lock_drop_ref_locked(key)
                    self._scope_cond.notify_all()
                    continue
            return lock

    def _release_scope_lock(self, course_id: int | None, purpose: str, lock: threading.Lock) -> None:
        key = (course_id, purpose)
        lock.release()
        with self._scope_cond:
            self._scope_lock_drop_ref_locked(key)
            self._scope_cond.notify_all()

    def _acquire_pool_lock_until(self, deadline: float) -> bool:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        return self._lock.acquire(timeout=remaining)

    def _begin_reset_intent(
        self, course_id: int | None, purpose: str, *, deadline: float | None = None,
    ) -> bool:
        key = (course_id, purpose)
        if deadline is None:
            acquired = self._scope_cond.acquire()
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            acquired = self._scope_cond.acquire(timeout=remaining)
        if not acquired:
            return False
        try:
            self._scope_reset_intents[key] = self._scope_reset_intents.get(key, 0) + 1
            self._scope_cond.notify_all()
        finally:
            self._scope_cond.release()
        return True

    def _end_reset_intent(self, course_id: int | None, purpose: str) -> None:
        key = (course_id, purpose)
        with self._scope_cond:
            left = self._scope_reset_intents.get(key, 0) - 1
            if left <= 0:
                self._scope_reset_intents.pop(key, None)
            else:
                self._scope_reset_intents[key] = left
            self._scope_cond.notify_all()

    def _pop_scope_sessions_locked(
        self, course_id: int | None, purpose: str, *, channel: str | None = None,
    ) -> list[Any]:
        """摘除某作用域（可限定渠道名）的池中会话；调用方持 self._lock。"""
        keys = [
            k for k in self._sessions
            if k[0] == course_id and k[1] == purpose and (channel is None or k[3] == channel)
        ]
        sessions: list[Any] = []
        for key in keys:
            session = self._sessions.pop(key, None)
            self._last_used.pop(key, None)
            self._busy.discard(key)
            if session is not None:
                sessions.append(session)
        return sessions

    def _close_sessions(self, sessions: list[Any], *, cancel: bool = True) -> None:
        for session in sessions:
            if cancel:
                try:
                    session.cancel()  # 兜底再打断一次在途 turn
                except Exception:  # noqa: BLE001
                    pass
            try:
                session.force_close()
            except Exception:  # noqa: BLE001
                _LOG.debug("强杀常驻会话失败", exc_info=True)
            try:
                session.close()
            except Exception:  # noqa: BLE001
                _LOG.debug("关闭常驻会话失败", exc_info=True)

    def _apply_reset_under_lock(
        self,
        course_id: int | None,
        purpose: str,
        *,
        channel_name: str | None = None,
        channel_kinds: set[str] | None = None,
        deadline: float | None = None,
    ) -> int | None:
        """持有作用域锁时执行清理；返回 None=超时未清理，0=跳过/失败，1=清理了映射或会话。"""
        if deadline is None:
            self._lock.acquire()
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._lock.acquire(timeout=remaining):
                return None
            if time.monotonic() >= deadline:
                self._lock.release()
                return None
        try:
            record = self._store.get(course_id, purpose)
            if channel_name is not None:
                skipped = record is not None and (
                    str(record.get("profile_name") or "") != channel_name
                    or (channel_kinds and str(record.get("harness_kind") or "") not in channel_kinds)
                )
                snapshot: dict[str, Any] | None = None
                if record is not None and not skipped:
                    _epoch, snapshot = self._store.take_record_on_epoch_bump(course_id, purpose)
                sessions = self._pop_scope_sessions_locked(course_id, purpose, channel=channel_name)
                if skipped:
                    cleaned = 0  # 已切换到其他渠道：不推进纪元、不删除；仅摘除本渠道残留会话
                else:
                    if snapshot is None and record is None and sessions:
                        self._store.bump_scope_epoch(course_id, purpose)
                    cleaned = (1 if snapshot is not None else 0) if record is not None else (1 if sessions else 0)
            else:
                record = self._store.get(course_id, purpose)
                _epoch, snapshot = self._store.take_record_on_epoch_bump(course_id, purpose)
                sessions = self._pop_scope_sessions_locked(course_id, purpose)
                cleaned = (1 if snapshot is not None else 0) if record is not None else (1 if sessions else 0)
        finally:
            self._lock.release()
        self._close_sessions(sessions)
        if snapshot is not None:
            self._cleanup_record(snapshot)
        return cleaned

    def _attempt_reset_scopes(
        self,
        scopes: list[tuple[int | None, str]],
        *,
        deadline: float,
        channel_name: str | None = None,
        channel_kinds: set[str] | None = None,
    ) -> ResetResult:
        """在统一截止时间前逐个作用域取锁并清理；拿不到锁的作用域记为忙碌且不做任何修改。"""
        cleaned = 0
        busy = 0
        for course_id, purpose in sorted(scopes, key=lambda item: (str(item[0]), item[1])):
            if deadline - time.monotonic() <= 0:
                busy += 1
                continue
            if not self._begin_reset_intent(course_id, purpose, deadline=deadline):
                busy += 1
                continue
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    busy += 1
                    continue
                lock = self._acquire_scope_lock(
                    course_id, purpose, timeout=remaining, wait_for_reset=False,
                )
                if lock is None:
                    busy += 1
                    continue
                try:
                    applied = self._apply_reset_under_lock(
                        course_id, purpose, channel_name=channel_name,
                        channel_kinds=channel_kinds, deadline=deadline,
                    )
                    if applied is None:
                        busy += 1
                    else:
                        cleaned += applied
                finally:
                    self._release_scope_lock(course_id, purpose, lock)
            finally:
                self._end_reset_intent(course_id, purpose)
        return ResetResult(cleaned, busy)

    def reset_scope(self, course_id: int | None, purpose: str) -> ResetResult:
        """重置一个会话作用域：先取消其全部在途 turn，再在总时限内取作用域锁清理。

        拿不到锁时什么都不改（不推进纪元、不删映射），返回忙计数。
        """
        deadline = time.monotonic() + _SCOPE_RESET_TIMEOUT_S
        self.cancel_scope(course_id, purpose)
        result = self._attempt_reset_scopes([(course_id, purpose)], deadline=deadline)
        if result.busy:
            _LOG.warning("重置会话作用域 %s/%s：作用域正忙，未重置", course_id, purpose)
        return result

    def reset_channel(self, channel_name: str) -> ResetResult:
        """删除渠道时按配置名清运行态：只取消/清理属于该渠道（档案名 + harness 种类）的作用域与在途请求。

        已切换到其他渠道的作用域在拿到锁后重新读取并跳过，不推进纪元、不删除；整批共用一个总时限。
        """
        deadline = time.monotonic() + _SCOPE_RESET_TIMEOUT_S
        records = [
            record for record in self._store.all()
            if str(record.get("profile_name") or "") == channel_name
        ]
        if not self._acquire_pool_lock_until(deadline):
            _LOG.warning("重置渠道 %s：等待全局池锁超时，未重置", channel_name)
            return ResetResult(0, 1)
        try:
            keys = [key for key in self._sessions if key[3] == channel_name]
        finally:
            self._lock.release()
        scopes: list[tuple[int | None, str]] = []
        seen: set[tuple[int | None, str]] = set()
        kinds: set[str] = set()

        def add_scope(course_id: Any, purpose: Any) -> None:
            if isinstance(course_id, int) and isinstance(purpose, str) and purpose \
                    and (course_id, purpose) not in seen:
                seen.add((course_id, purpose))
                scopes.append((course_id, purpose))

        for record in records:
            add_scope(record.get("course_id"), record.get("purpose"))
            kind = record.get("harness_kind")
            if isinstance(kind, str) and kind:
                kinds.add(kind)
        for key in keys:
            add_scope(key[0], key[1])
            if isinstance(key[2], str) and key[2]:
                kinds.add(key[2])
        with self._inflight_lock:
            matches = {
                request_id: (
                    identity,
                    self._inflight_scopes.get(request_id, (None, "")),
                )
                for request_id, identity in self._inflight_identities.items()
                if identity[0] == channel_name
            }
            for identity, scope in matches.values():
                if identity[1]:
                    kinds.add(identity[1])
                add_scope(scope[0], scope[1])
            request_ids = {
                request_id for request_id, (identity, _scope) in matches.items()
                if not kinds or identity[1] in kinds
            }
        if request_ids:
            self._cancel_requests(request_ids)
        result = self._attempt_reset_scopes(
            scopes, deadline=deadline, channel_name=channel_name, channel_kinds=kinds or None,
        )
        if result.busy:
            _LOG.warning("重置渠道 %s：%d 个作用域正忙，未重置", channel_name, result.busy)
        return result

    def reset_course_sessions(self, course_id: int) -> ResetResult:
        """重置一门课的全部 Harness 作用域（映射、会话与登记过的原生会话）；整批共用一个总时限。"""
        deadline = time.monotonic() + _SCOPE_RESET_TIMEOUT_S
        records = [
            record for record in self._store.all()
            if str(record.get("course_id")) == str(course_id)
        ]
        if not self._acquire_pool_lock_until(deadline):
            _LOG.warning("重置课程 %s：等待全局池锁超时，未重置", course_id)
            return ResetResult(0, 1)
        try:
            keys = [key for key in self._sessions if str(key[0]) == str(course_id)]
        finally:
            self._lock.release()
        scopes: list[tuple[int | None, str]] = []
        seen: set[tuple[int | None, str]] = set()

        def add_scope(cid: Any, purpose: Any) -> None:
            if isinstance(cid, int) and isinstance(purpose, str) and purpose and (cid, purpose) not in seen:
                seen.add((cid, purpose))
                scopes.append((cid, purpose))

        for record in records:
            cid = record.get("course_id")
            add_scope(cid if isinstance(cid, int) else course_id, record.get("purpose"))
        for key in keys:
            add_scope(key[0], key[1])
        with self._inflight_lock:
            request_ids = set()
            for request_id, (cid, purpose) in self._inflight_scopes.items():
                if cid == course_id:
                    request_ids.add(request_id)
                    add_scope(cid, purpose)
        if request_ids:
            self._cancel_requests(request_ids)
        result = self._attempt_reset_scopes(scopes, deadline=deadline)
        if result.busy:
            _LOG.warning("重置课程 %s：%d 个作用域正忙，未重置", course_id, result.busy)
        return result

    # ---- 执行一轮 ----

    def complete(
        self,
        provider: Any,
        request: HarnessRequest,
        scope: dict[str, Any],
        workspace_dir: Any = None,
        job_id: int | None = None,
    ) -> tuple[HarnessResponse, dict[str, Any]]:
        """执行一轮持久会话调用（同一 (课程, 用途) 在作用域锁内整段串行）。

        锁顺序：作用域锁 → 池锁 → 会话锁 → Store 锁；退出时只释放作用域锁。
        """
        course_id = scope.get("course_id")
        purpose = scope.get("purpose")
        if not isinstance(course_id, int) or not purpose:
            raise LLMError("持久会话缺少 course_id 或 purpose")
        profile = provider.profile
        timeout_s = max(float(getattr(profile, "timeout_s", 600.0)), 0.0)
        queue_budget = min(timeout_s, HARNESS_QUEUE_TIMEOUT_CAP_S)
        queue_deadline = time.monotonic() + queue_budget
        request_id = str(uuid.uuid4())
        canceller = _RequestCancel()
        # 排队阶段也登记在途请求：job_id / 作用域取消可以立即打断作用域锁或并发槽等待。
        self._register_inflight(
            request_id, canceller, job_id, course_id, purpose,
            profile_name=profile.name, harness_kind=profile.harness_kind,
        )
        try:
            scope_lock = self._acquire_scope_lock(
                course_id, purpose, timeout=queue_budget, cancel=canceller.event
            )
            if scope_lock is None:
                raise HarnessTransientError(
                    f"会话上下文正忙（{course_id}/{purpose}），等待到请求排队截止时间"
                    f"（{queue_budget:g} 秒）仍未轮到，请稍后重试"
                )
            try:
                return self._complete_locked(
                    provider, request, scope, workspace_dir=workspace_dir, job_id=job_id,
                    queue_deadline=queue_deadline, request_id=request_id, canceller=canceller,
                )
            finally:
                self._release_scope_lock(course_id, purpose, scope_lock)
        finally:
            self._unregister_inflight(request_id, job_id, course_id, purpose)

    def _complete_locked(
        self,
        provider: Any,
        request: HarnessRequest,
        scope: dict[str, Any],
        workspace_dir: Any = None,
        job_id: int | None = None,
        *,
        queue_deadline: float,
        request_id: str,
        canceller: _RequestCancel,
    ) -> tuple[HarnessResponse, dict[str, Any]]:
        """执行一轮持久会话调用；返回（响应，供 worker 回写 last_seen_turn_id 的 ack 信息）。"""
        kind = provider.profile.harness_kind
        course_id = scope.get("course_id")
        purpose = scope.get("purpose")
        if not isinstance(course_id, int) or not purpose:
            raise LLMError("持久会话缺少 course_id 或 purpose")
        from .acp import get_acp_spec

        if kind not in ("claude-code", "antigravity") and get_acp_spec(kind) is None:
            raise LLMError(f"本机 Harness「{kind}」尚未支持持久会话")

        resolved = getattr(provider, "_resolved", None)
        resolved_command = str(getattr(resolved, "executable", "") or "") or None
        profile = provider.profile
        schema_hash = schema_content_hash(request.schema)
        fingerprint = profile.runtime_fingerprint(resolved_command)
        key = self.key_for(course_id, purpose, profile, request.schema, resolved_command, fingerprint)
        prefix_hash = session_prefix_hash(request.system, request.schema, _workspace_mode(workspace_dir))
        schema_name = _schema_name(request.schema)
        # 写入条件：记录若已存在，身份字段必须仍属于本次会话；更早纪元留下的旧记录可被当前纪元替换
        write_identity = {
            "harness_kind": kind, "profile_name": profile.name, "model": profile.model,
            "schema_hash": schema_hash, "fingerprint": fingerprint, "prefix_hash": prefix_hash,
        }
        limit = max(int(provider.profile.options.get("pool_max_processes", 4)), 1)
        idle_timeout = max(float(provider.profile.options.get("idle_timeout_s", 600)), 10)

        def bump_epoch_locked() -> None:
            """推进作用域纪元（调用方持 self._lock；Store 锁内完成纪元推进）：会话身份切换后，旧身份的在途轮次不得再回写映射。"""
            self._store.bump_scope_epoch(course_id, purpose)

        def discard_record(current: dict[str, Any] | None) -> None:
            """作废一条映射：推进纪元 → 关进程 → 清理登记过的原生会话 → 条件删除旧记录（顺序与 H-6 一致）。

            同一个 (课程, 用途) 下空闲的旧进程（键里的指纹/schema 变了，旧键与新键不同）先一并关掉，
            避免清理原生会话时旧进程还开着。推进纪元后，旧身份下仍在途的轮次写回会被 Store 的条件写入拒绝；
            这里的删除也只在记录仍是 current 这份旧身份时才生效，清理期间新写下的映射保持不动。
            """
            with self._lock:
                bump_epoch_locked()
                self._drop_locked(key)
                for other in [
                    k for k in self._sessions
                    if k[0] == course_id and k[1] == purpose and k not in self._busy
                ]:
                    self._drop_locked(other)
            if current:
                self._cleanup_record(current)
                self._store.delete_if(course_id, purpose, expected_identity=_record_identity(current))

        for attempt in (0, 1):
            record = self._store.get(course_id, purpose)
            # 旧纪元的映射（如超时重置已推进纪元）不得再用于恢复 UUID / 继承进度
            if record is not None:
                rec_epoch = record.get("scope_epoch")
                current_epoch = self._store.scope_epoch(course_id, purpose)
                if (isinstance(rec_epoch, int) and rec_epoch != current_epoch) or (
                    rec_epoch is None and current_epoch > 0
                ):
                    discard_record(record)
                    record = None
            if record and (
                record.get("harness_kind") != kind
                or record.get("profile_name") != profile.name
                or record.get("model") != profile.model
                or record.get("schema_hash") != schema_hash
                or record.get("fingerprint") != fingerprint
            ):
                # 旧记录没有 schema_hash / fingerprint 也按不一致处理：升级后各会话重建一次
                discard_record(record)
                record = None
            elif record and record.get("prefix_hash") != prefix_hash:
                # H-5/H-6：前缀哈希（guard、工作区模式、schema 内容、课程 system）变了就新建原生会话
                discard_record(record)
                record = None
            # 映射 JSON 在本机可写目录：native_session_id 被篡改时不得拼进 --resume / session/resume，作废映射重建
            if record and record.get("native_session_id") and not is_session_uuid(str(record["native_session_id"])):
                _LOG.warning("会话映射里的 native_session_id 不是合法 UUID（%r），作废重建", record.get("native_session_id"))
                with self._lock:
                    bump_epoch_locked()
                    self._drop_locked(key)
                self._store.delete_if(course_id, purpose, expected_identity=_record_identity(record))
                record = None

            with self._lock:
                # 评审修复 3：同一 (课程, 用途) 的会话身份切换（含记录尚不存在的并发首轮）推进纪元，
                # 旧身份的在途轮完成后看到纪元已变就跳过映射回写
                identity_now = (kind, profile.name, profile.model, schema_hash, fingerprint, prefix_hash)
                previous_identity = self._scope_identity.get((course_id, purpose))
                if previous_identity is not None and previous_identity != identity_now:
                    bump_epoch_locked()
                self._scope_identity[(course_id, purpose)] = identity_now
                now = time.monotonic()
                # 清扫同 harness 里所有空闲超时的会话（不只是当前 key），避免闲置进程占着池子不清
                for stale in [
                    k for k in self._sessions
                    if k[2] == kind and k not in self._busy and k in self._last_used
                    and now - self._last_used[k] > idle_timeout
                ]:
                    self._drop_locked(stale)
                # C-12：同一渠道当前空闲、但运行时指纹已过期的旧进程，顺便回收
                for stale in [
                    k for k in self._sessions
                    if k[2] == kind and k not in self._busy and len(k) > 3
                    and k[3] == profile.name and (len(k) <= 6 or k[6] != fingerprint)
                ]:
                    self._drop_locked(stale)
                session = self._sessions.get(key)
                if session is None:
                    # 已持有 self._lock，使用 _evict_lru_locked 避免不可重入锁自锁（修复线程栈实测死锁）
                    self._evict_lru_locked(kind, limit)
                    native_session_id = (
                        str(record["native_session_id"])
                        if record and record.get("status") == "ready" and record.get("native_session_id")
                        else str(uuid.uuid4())
                    )
                    ready = bool(record and record.get("status") == "ready" and record.get("native_session_id"))
                    if kind == "claude-code":
                        session = ClaudePersistentSession(
                            provider._resolved, provider.profile, provider._clean_env(),
                            request.schema, _schema_json(request.schema), native_session_id,
                            workspace_dir=workspace_dir,
                        )
                    elif kind == "antigravity":
                        session = AntigravityPersistentSession(
                            provider._resolved, provider.profile, provider._clean_env(),
                            native_session_id, workspace_dir=workspace_dir,
                        )
                    else:
                        session = AcpPersistentSession(
                            get_acp_spec(kind), provider._resolved, provider.profile,
                            provider._clean_env(), native_session_id, workspace_dir=workspace_dir,
                        )
                    session.ready = ready
                    self._sessions[key] = session
                    self._last_used[key] = time.monotonic()
                # 作用域纪元与忙碌标记在选会话的同一把锁内记下；本轮成功回写时由 Store 在同一把锁内
                # 再校验「当前纪元仍等于它、记录身份仍属于本会话」，期间若有身份切换/重置就放弃写入。
                epoch = self._store.scope_epoch(course_id, purpose)
                if record is not None:
                    rec_epoch = record.get("scope_epoch")
                    if (isinstance(rec_epoch, int) and rec_epoch != epoch) or (
                        rec_epoch is None and epoch > 0
                    ):
                        # 选会话瞬间纪元已变（超时重置等）：不复用旧记录，新建 UUID
                        record = None
                resumed = bool(session.ready and record and record.get("status") == "ready")
                self._busy.add(key)

            lock = self._session_lock(key)
            try:
                canceller.attach(session)
                # 本轮取消唯一来源是池的 _RequestCancel.event，贯穿会话与 ACP 客户端。
                turn_request = replace(request, cancel=canceller.event)
                # 会话丢失/身份切换后会新建原生会话：改用带完整课件（或完整历史）的输入。
                if not resumed and request.stateless_parts is not None:
                    turn_request = replace(
                        turn_request, parts=request.stateless_parts, stateless_parts=None
                    )
                with lock:
                    if canceller.event.is_set():
                        raise HarnessCancelled("持久会话请求在启动前已取消")
                    if kind == "claude-code":
                        session.set_turn_params(turn_request.system, turn_request.effort, turn_request.max_tokens)
                    max_conc = max(int(provider.profile.options.get("max_concurrency", 2)), 1)
                    with harness_slot(
                        kind, max_conc, deadline=queue_deadline, cancel=canceller.event
                    ):
                        if not canceller.begin_turn():
                            raise HarnessCancelled("持久会话请求在启动前已取消")
                        try:
                            response = session.turn(turn_request)
                        finally:
                            canceller.end_turn()
                    # 评审修复：写入与「纪元/记录身份」校验在 SessionStore 同一把锁内完成。
                    # 旧轮即便刚选完会话、或刚通过过一次校验，也不能覆盖新身份随后写下的映射。
                    static_fields = {
                        "course_id": course_id,
                        "purpose": purpose,
                        "harness_kind": kind,
                        "profile_name": profile.name,
                        "model": profile.model,
                        "schema_name": schema_name,
                        "schema_hash": schema_hash,
                        "fingerprint": fingerprint,
                        # 前缀哈希只在本轮成功后写（H-5）：失败/取消不更新，下一次仍按旧记录判断
                        "prefix_hash": prefix_hash,
                        "native_session_id": session.session_id,
                        "status": "ready" if session.ready else "new",
                        "last_context_tokens": response.usage.input_tokens,
                        "last_request_id": request_id,
                    }

                    def build_fields(previous: dict[str, Any] | None) -> dict[str, Any]:
                        prev = previous or {}
                        fields = {**static_fields, "turn_count": int(prev.get("turn_count", 0)) + 1}
                        # 新建（非 resume）的会话没有看过任何课件：清掉上次遗留的“已发课件”标志，确保重建后重发课件
                        if not resumed:
                            fields["courseware_sent_lectures"] = []
                            fields["courseware_fingerprints"] = {}
                        return fields

                    # 保留 last_seen_turn_id 等未改动字段（条件更新内部基于最新记录合并，避免读改写丢字段）
                    written = self._store.update_if(
                        course_id, purpose, build_fields,
                        expected_epoch=epoch, expected_identity=write_identity,
                    )
                    if written is None:
                        _LOG.info("作用域 %s/%s 的会话身份/纪元已变化，丢弃本轮映射回写", course_id, purpose)
            except HarnessSessionLost:
                with self._lock:
                    bump_epoch_locked()
                    self._drop_locked(key)
                if record:
                    # 只删仍是本轮开始时那份旧身份的记录；期间新身份写下的映射保持不动
                    self._store.delete_if(course_id, purpose, expected_identity=_record_identity(record))
                if attempt == 0:
                    _LOG.info("原生会话丢失（%s/%s），作废映射并本轮重建一次", course_id, purpose)
                    continue
                raise
            except Exception:
                # 首轮没成功就被强杀/超时/退出（ready=False 且进程已关）：换新 UUID 重建，
                # 避免下次用原 uuid 重试报 Session already in use
                if getattr(session, "_needs_rebuild", False):
                    with self._lock:
                        bump_epoch_locked()
                        self._drop_locked(key)
                    if record:
                        # D13：已 ready 的会话被作废时 _close_proc 不清理原生会话，这里显式补上避免泄漏
                        self._cleanup_record(record)
                        self._store.delete_if(course_id, purpose, expected_identity=_record_identity(record))
                    _LOG.info("Harness 会话首轮未完成即被关闭（%s/%s），作废重建", course_id, purpose)
                raise
            finally:
                with self._lock:
                    self._busy.discard(key)
                    self._last_used[key] = time.monotonic()

            ack = {
                "course_id": course_id, "purpose": purpose, "request_id": request_id,
                "profile_name": profile.name, "harness_kind": kind, "model": profile.model,
                "runtime_fingerprint": fingerprint, "prefix_hash": prefix_hash,
            }
            return response, ack
        raise LLMError("持久会话执行失败")  # 不可达：循环必然在 attempt 1 后抛出
