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
from typing import Any

from ..base import HarnessChannel, LLMError
from . import HarnessRequest, HarnessResponse, HarnessSessionLost, harness_slot, is_session_uuid
from .acp_persistent import AcpPersistentSession
from .antigravity_persistent import AntigravityPersistentSession
from .claude_persistent import ClaudePersistentSession
from .sessions import SessionStore

_LOG = logging.getLogger(__name__)


def _schema_json(schema: Any) -> str:
    if schema is None:
        return ""
    return json.dumps(schema.model_json_schema(), ensure_ascii=False, separators=(",", ":"))


def _schema_name(schema: Any) -> str:
    return schema.__name__ if schema is not None else ""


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
        self._job_requests: dict[int, set[str]] = {}
        self._scope_requests: dict[tuple[int | None, str], set[str]] = {}
        # 作用域重置纪元：reset_scope 时 +1；在途旧轮完成后发现纪元已变则丢弃映射回写，防止僵尸映射
        self._scope_epoch: dict[tuple[int | None, str], int] = {}

    # ---- 键与会话对象 ----

    def key_for(self, course_id: int | None, purpose: str, profile: HarnessChannel, schema: Any) -> tuple[Any, ...]:
        return (
            course_id, purpose, profile.harness_kind, profile.name, profile.model, _schema_name(schema),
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
                           course_id: int | None, purpose: str) -> None:
        with self._inflight_lock:
            self._inflight_sessions[request_id] = session
            if job_id is not None:
                self._job_requests.setdefault(job_id, set()).add(request_id)
            self._scope_requests.setdefault((course_id, purpose), set()).add(request_id)

    def _unregister_inflight(self, request_id: str, job_id: int | None,
                             course_id: int | None, purpose: str) -> None:
        with self._inflight_lock:
            self._inflight_sessions.pop(request_id, None)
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
        """对一批在途 turn 发中断；返回实际打断的数量。session.cancel() 是无锁的（不阻塞在途 turn）。"""
        cancelled = 0
        for request_id in request_ids:
            with self._inflight_lock:
                session = self._inflight_sessions.get(request_id)
            if session is None:
                continue
            try:
                session.cancel()
                cancelled += 1
            except Exception:  # noqa: BLE001 —— 打断失败仍有 kill_tree / 超时兜底
                _LOG.debug("取消常驻会话在途 turn 失败", exc_info=True)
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

    def reset_scope(self, course_id: int | None, purpose: str) -> int:
        """重置一个会话作用域：先取消在途 turn，再清映射、摘除池中会话并清理登记过的原生会话。

        注意：关闭进程（session.close 会等在途 turn 的会话锁）必须在 self._lock 之外做，
        否则重置会冻结整个进程池；先摘除 + 中断/强杀，再在锁外关闭。
        """
        self.cancel_scope(course_id, purpose)
        # 纪元 +1：在途旧轮结束后据此丢弃映射回写，防止把已删除会话写成僵尸映射
        with self._lock:
            self._scope_epoch[(course_id, purpose)] = self._scope_epoch.get((course_id, purpose), 0) + 1
            keys = [k for k in self._sessions if k[0] == course_id and k[1] == purpose]
            sessions = []
            for key in keys:
                session = self._sessions.pop(key, None)
                self._last_used.pop(key, None)
                self._busy.discard(key)
                if session is not None:
                    sessions.append(session)
        record = self._store.delete(course_id, purpose)
        for session in sessions:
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
        if record is not None:
            self._cleanup_record(record)
            return 1
        return 0

    def reset_channel(self, channel_name: str) -> int:
        """删除渠道时按配置名清运行态：取消在途 turn、关闭池中进程、删映射与登记过的原生会话。"""
        with self._inflight_lock:
            request_ids = {
                request_id for request_id, session in self._inflight_sessions.items()
                if str(getattr(getattr(session, "_profile", None), "name", "") or "") == channel_name
            }
        self._cancel_requests(request_ids)
        with self._lock:
            keys = [key for key in self._sessions if key[3] == channel_name]
            sessions = []
            for key in keys:
                # 同步推进纪元：被摘除作用域的在途首轮收尾时不得回写僵尸映射（与 reset_scope 一致）
                self._scope_epoch[(key[0], key[1])] = self._scope_epoch.get((key[0], key[1]), 0) + 1
                session = self._sessions.pop(key, None)
                self._last_used.pop(key, None)
                self._busy.discard(key)
                if session is not None:
                    sessions.append(session)
        for session in sessions:
            try:
                session.cancel()
            except Exception:  # noqa: BLE001
                pass
            try:
                session.force_close()
            except Exception:  # noqa: BLE001
                pass
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass
        cleaned = 0
        for record in list(self._store.all()):
            if str(record.get("profile_name")) == channel_name:
                course_id = record.get("course_id")
                purpose = record.get("purpose")
                if isinstance(course_id, int) and isinstance(purpose, str):
                    self._store.delete(course_id, purpose)
                self._cleanup_record(record)
                cleaned += 1
        return cleaned

    def reset_course_sessions(self, course_id: int) -> int:
        """摘除并关闭一门课尚未落盘的活动会话（重置课程/删课时调用）；返回摘除了几个会话。"""
        with self._lock:
            keys = [k for k in self._sessions if k[0] == course_id]
            sessions = []
            for key in keys:
                # 同步推进纪元：防止尚未落盘的在途首轮在课程重置后写回僵尸映射
                self._scope_epoch[(key[0], key[1])] = self._scope_epoch.get((key[0], key[1]), 0) + 1
                session = self._sessions.pop(key, None)
                self._last_used.pop(key, None)
                self._busy.discard(key)
                if session is not None:
                    sessions.append(session)
        for session in sessions:
            try:
                session.cancel()
            except Exception:  # noqa: BLE001
                pass
            try:
                session.force_close()
            except Exception:  # noqa: BLE001
                pass
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass
        return len(sessions)

    # ---- 执行一轮 ----

    def complete(
        self,
        provider: Any,
        request: HarnessRequest,
        scope: dict[str, Any],
        workspace_dir: Any = None,
        job_id: int | None = None,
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

        key = self.key_for(course_id, purpose, provider.profile, request.schema)
        schema_name = _schema_name(request.schema)
        limit = max(int(provider.profile.options.get("pool_max_processes", 4)), 1)
        idle_timeout = max(float(provider.profile.options.get("idle_timeout_s", 600)), 10)

        for attempt in (0, 1):
            record = self._store.get(course_id, purpose)
            if record and (
                record.get("harness_kind") != kind
                or record.get("profile_name") != provider.profile.name
                or record.get("model") != provider.profile.model
                or record.get("schema_name") != schema_name
            ):
                with self._lock:
                    self._drop_locked(key)
                self._store.delete(course_id, purpose)
                record = None
            # 映射 JSON 在本机可写目录：native_session_id 被篡改时不得拼进 --resume / session/resume，作废映射重建
            if record and record.get("native_session_id") and not is_session_uuid(str(record["native_session_id"])):
                _LOG.warning("会话映射里的 native_session_id 不是合法 UUID（%r），作废重建", record.get("native_session_id"))
                self._store.delete(course_id, purpose)
                with self._lock:
                    self._drop_locked(key)
                record = None

            with self._lock:
                now = time.monotonic()
                # 清扫同 harness 里所有空闲超时的会话（不只是当前 key），避免闲置进程占着池子不清
                for stale in [
                    k for k in self._sessions
                    if k[2] == kind and k not in self._busy and k in self._last_used
                    and now - self._last_used[k] > idle_timeout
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
                resumed = bool(session.ready and record and record.get("status") == "ready")

            epoch = self._scope_epoch.get((course_id, purpose), 0)
            request_id = str(uuid.uuid4())
            lock = self._session_lock(key)
            with self._lock:
                self._busy.add(key)
            try:
                with lock:
                    if kind == "claude-code":
                        session.set_turn_params(request.system, request.effort, request.max_tokens)
                    max_conc = max(int(provider.profile.options.get("max_concurrency", 2)), 1)
                    self._register_inflight(request_id, session, job_id, course_id, purpose)
                    try:
                        with harness_slot(kind, max_conc):
                            response = session.turn(request)
                    finally:
                        self._unregister_inflight(request_id, job_id, course_id, purpose)
                    with self._lock:
                        epoch_changed = self._scope_epoch.get((course_id, purpose), 0) != epoch
                    if epoch_changed:
                        # 作用域在本轮执行期间被重置过：不得把已删除会话回写成僵尸映射
                        _LOG.info("作用域 %s/%s 已重置，丢弃本轮映射回写", course_id, purpose)
                    else:
                        previous = self._store.get(course_id, purpose) or {}
                        fields = {
                            "course_id": course_id,
                            "purpose": purpose,
                            "harness_kind": kind,
                            "profile_name": provider.profile.name,
                            "model": provider.profile.model,
                            "schema_name": schema_name,
                            "native_session_id": session.session_id,
                            "status": "ready" if session.ready else "new",
                            "turn_count": int(previous.get("turn_count", 0)) + 1,
                            "last_context_tokens": response.usage.input_tokens,
                            "last_request_id": request_id,
                        }
                        # 新建（非 resume）的会话没有看过任何课件：清掉上次遗留的“已发课件”标志，确保重建后重发课件
                        if not resumed:
                            fields["courseware_sent_lectures"] = []
                        # 保留 last_seen_turn_id 等未改动字段（update 内部合并，避免读改写丢字段）
                        self._store.update(course_id, purpose, fields)
            except HarnessSessionLost:
                self._store.delete(course_id, purpose)
                with self._lock:
                    self._drop_locked(key)
                if attempt == 0:
                    _LOG.info("原生会话丢失（%s/%s），作废映射并本轮重建一次", course_id, purpose)
                    continue
                raise
            except Exception:
                # 首轮没成功就被强杀/超时/退出（ready=False 且进程已关）：换新 UUID 重建，
                # 避免下次用原 uuid 重试报 Session already in use
                if getattr(session, "_needs_rebuild", False):
                    self._store.delete(course_id, purpose)
                    with self._lock:
                        self._drop_locked(key)
                    _LOG.info("Harness 会话首轮未完成即被关闭（%s/%s），作废重建", course_id, purpose)
                raise
            finally:
                with self._lock:
                    self._busy.discard(key)
                    self._last_used[key] = time.monotonic()

            ack = {"course_id": course_id, "purpose": purpose, "request_id": request_id}
            return response, ack
        raise LLMError("持久会话执行失败")  # 不可达：循环必然在 attempt 1 后抛出
