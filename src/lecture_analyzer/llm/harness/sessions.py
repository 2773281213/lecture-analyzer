"""Harness 会话映射的 JSON 存储：每个会话一个文件，原子替换写入，revision 单调递增。

映射是"可丢失的缓存"：文件丢了只是新开一个原生会话，不会影响书库。只有 Broker 进程会读写这里
（执行器锁保证同一书库只有一个 Broker），所以并发互斥由 Broker 内存锁负责，这里只保证文件不写坏。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

_RECORD_VERSION = 1
_META_KEYS = ("version", "revision", "created_at", "updated_at")


def _short(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8", "surrogatepass")).hexdigest()[:16]


class SessionStore:
    """按 (course_id, purpose) 定位映射文件；键里的 harness/profile/model/schema 都写在记录里。

    读写都由同一把锁串行化；临时文件用随机名，避免并发写同一路径碰撞。
    """

    def __init__(self, root: Path) -> None:
        self.root = root / "sessions"
        self._lock = threading.RLock()
        # 作用域纪元（评审修复）：与映射读写/删除在同一把锁内维护；映射里的 scope_epoch 字段
        # 让重启后从磁盘恢复纪元下限，也用于条件删除时区分「旧纪元写下的记录」与「新纪元的新映射」。
        self._scope_epochs: dict[tuple[int | None, str], int] = {}

    def path_for(self, course_id: int | None, purpose: str) -> Path:
        label = f"{course_id or 0}__{_short(purpose)}"
        return self.root / f"{label}.json"

    def _read(self, path: Path) -> dict[str, Any] | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _read_for(self, course_id: int | None, purpose: str) -> dict[str, Any] | None:
        """读记录并把记录里的 scope_epoch 作为当前作用域纪元的下限（调用方持锁）。"""
        record = self._read(self.path_for(course_id, purpose))
        if isinstance(record, dict):
            recorded = record.get("scope_epoch")
            if isinstance(recorded, int):
                key = (course_id, purpose)
                if recorded > self._scope_epochs.get(key, 0):
                    self._scope_epochs[key] = recorded
        return record

    def _write_locked(
        self, path: Path, record: Mapping[str, Any], previous: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """把 record 落盘为完整映射（调用方持锁）：revision 自增，保留 created_at。"""
        revision = int((previous or {}).get("revision", 0)) + 1
        now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        stored = {
            "version": _RECORD_VERSION,
            "revision": revision,
            "created_at": (previous or {}).get("created_at", now),
            "updated_at": now,
            **record,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(json.dumps(stored, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
        return stored

    def get(self, course_id: int | None, purpose: str) -> dict[str, Any] | None:
        with self._lock:
            return self._read_for(course_id, purpose)

    def put(self, course_id: int | None, purpose: str, record: dict[str, Any]) -> dict[str, Any]:
        """写入（创建或更新）一条映射；revision 自增，返回落盘后的完整记录。"""
        with self._lock:
            path = self.path_for(course_id, purpose)
            previous = self._read_for(course_id, purpose)
            stored = self._write_locked(path, record, previous)
            recorded = stored.get("scope_epoch")
            if isinstance(recorded, int) and recorded > self._scope_epochs.get((course_id, purpose), 0):
                self._scope_epochs[(course_id, purpose)] = recorded
            return stored

    def update(self, course_id: int | None, purpose: str, fields: dict[str, Any]) -> dict[str, Any]:
        """合并更新：保留未改动字段（尤其 last_seen_turn_id），避免读改写竞态。"""
        with self._lock:
            path = self.path_for(course_id, purpose)
            previous = self._read_for(course_id, purpose) or {}
            merged = {
                key: value for key, value in previous.items()
                if key not in _META_KEYS
            }
            merged.update(fields)
            return self._write_locked(path, merged, previous)

    # ---- 作用域纪元与条件更新/删除（评审修复：校验与写入/删除在同一把锁内原子完成） ----

    def scope_epoch(self, course_id: int | None, purpose: str) -> int:
        """当前作用域纪元（内存值；get/update/delete 等读取路径会把记录里的 scope_epoch 作为下限恢复）。"""
        with self._lock:
            return self._scope_epochs.get((course_id, purpose), 0)

    def bump_scope_epoch(
        self, course_id: int | None, purpose: str,
    ) -> tuple[int, dict[str, Any] | None]:
        """推进作用域纪元，并返回推进瞬间的当前记录（同一把锁内完成，供重置后条件清理）。"""
        with self._lock:
            key = (course_id, purpose)
            previous = self._read_for(course_id, purpose)
            value = self._scope_epochs.get(key, 0) + 1
            self._scope_epochs[key] = value
            return value, previous

    def take_record_on_epoch_bump(
        self, course_id: int | None, purpose: str,
    ) -> tuple[int, dict[str, Any] | None]:
        """重置用：推进纪元并原子地取走（删除）当前映射，返回（新纪元，被删除的记录）。

        推进纪元与删除在同一把锁内完成，旧映射立即对恢复和历史查询（last_seen/课件）失效；
        删除失败时不返回旧记录，由调用方按「未清理」处理。
        """
        with self._lock:
            key = (course_id, purpose)
            previous = self._read_for(course_id, purpose)
            value = self._scope_epochs.get(key, 0) + 1
            self._scope_epochs[key] = value
            if previous is None:
                return value, None
            path = self.path_for(course_id, purpose)
            try:
                path.unlink(missing_ok=True)
            except OSError:
                return value, None
            return value, previous

    def update_if(
        self,
        course_id: int | None,
        purpose: str,
        fields: Mapping[str, Any] | Callable[[dict[str, Any] | None], Mapping[str, Any]],
        *,
        expected_epoch: int | None = None,
        expected_identity: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """条件更新：在同一把锁内校验作用域纪元与记录身份，通过后才合并写入。

        - expected_epoch 给出时：当前作用域纪元必须仍等于它；记录里的 scope_epoch 不得更新于它；
          fields 可以是 callable(previous)->dict，用于基于最新记录计算 turn_count 等派生字段。
        - expected_identity 给出时：已有记录的身份字段必须全部相符；更早纪元（scope_epoch 更小）
          留下的旧身份记录可被当前纪元替换，当前纪元中身份不符的记录保持不动并放弃写入。
        - 条件不满足返回 None（不落盘）；成功返回落盘后的完整记录。
        """
        with self._lock:
            key = (course_id, purpose)
            if expected_epoch is not None and self._scope_epochs.get(key, 0) != expected_epoch:
                return None
            path = self.path_for(course_id, purpose)
            previous = self._read_for(course_id, purpose)
            prev = previous or {}
            prev_epoch = prev.get("scope_epoch")
            if expected_epoch is not None and isinstance(prev_epoch, int) and prev_epoch > expected_epoch:
                return None
            identity_ok = previous is None or expected_identity is None
            if previous is not None and expected_identity is not None:
                identity_ok = all(prev.get(k) == v for k, v in expected_identity.items())
            stale_epoch = (
                isinstance(prev_epoch, int)
                and expected_epoch is not None
                and prev_epoch < expected_epoch
            )
            if previous is not None and expected_identity is not None and not identity_ok and not stale_epoch:
                return None
            # 新建（无旧记录）或替换更早纪元/不在当前身份的旧记录时整条重写：
            # 不继承旧 last_seen_turn_id / turn_count / 课件标志等进度（只保留 revision/created_at 元数据）
            fresh = previous is None or stale_epoch or (expected_identity is not None and not identity_ok)
            built = fields(None if fresh else previous) if callable(fields) else fields
            merged = {} if fresh else {key_: value for key_, value in prev.items() if key_ not in _META_KEYS}
            merged.update(built)
            if expected_epoch is not None:
                merged["scope_epoch"] = expected_epoch
            return self._write_locked(path, merged, previous)

    def delete_if(
        self,
        course_id: int | None,
        purpose: str,
        *,
        expected_identity: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """条件删除：记录仍与期望旧身份一致才删，返回被删记录；已被新身份/新纪元覆盖则返回 None。"""
        with self._lock:
            path = self.path_for(course_id, purpose)
            previous = self._read_for(course_id, purpose)
            if previous is None:
                return None
            if expected_identity is not None:
                if not all(previous.get(k) == v for k, v in expected_identity.items()):
                    return None
            try:
                path.unlink(missing_ok=True)
            except OSError:
                return None  # 删除失败如实报告：记录仍在磁盘上，不能计入成功数量
            return previous

    def delete(self, course_id: int | None, purpose: str) -> dict[str, Any] | None:
        """删除一条映射并返回删除前的记录（供调用方清理登记过的原生会话）。"""
        with self._lock:
            path = self.path_for(course_id, purpose)
            previous = self._read_for(course_id, purpose)
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return previous

    def ack_last_seen(self, course_id: int | None, purpose: str, request_id: str, turn_id: int) -> bool:
        """原子推进 last_seen_turn_id：只有 request_id 与映射里最后一次原生成功轮次一致才推进。

        读改写全程持锁，避免与 pool.complete 的映射更新交叉导致旧 ack 覆盖新记录。
        """
        with self._lock:
            previous = self._read_for(course_id, purpose) or {}
            if previous.get("last_request_id") != request_id:
                return False
            fields = {key: value for key, value in previous.items() if key not in _META_KEYS}
            fields["last_seen_turn_id"] = turn_id
            self.put(course_id, purpose, fields)
            return True

    @staticmethod
    def _session_identity_matches(
        record: dict[str, Any] | None, *, profile_name: str | None, harness_kind: str | None,
        model: str | None, runtime_fingerprint: str | None, prefix_hash: str | None,
    ) -> bool:
        """课件标记只对同一个持久会话身份有效：档案、Harness、型号、运行时指纹、前缀哈希都一致。"""
        expected = {
            "profile_name": profile_name,
            "harness_kind": harness_kind,
            "model": model,
            "fingerprint": runtime_fingerprint,
            "prefix_hash": prefix_hash,
        }
        if not isinstance(record, dict) or any(not isinstance(value, str) or not value for value in expected.values()):
            return False
        return all(record.get(key) == value for key, value in expected.items())

    def courseware_sent(
        self, course_id: int | None, purpose: str, lecture_id: int, fingerprint: str | None = None, *,
        prefix_hash: str | None = None, runtime_fingerprint: str | None = None,
        profile_name: str | None = None, harness_kind: str | None = None, model: str | None = None,
    ) -> bool:
        """该会话是否已经给同一个原生会话发过本讲课件（用于 extract 分窗：第 2 窗起不重发）。

        课件标记绑定完整会话身份和课件内容指纹：任一字段变化都按「没发过」处理，宁可重发。
        """
        record = self.get(course_id, purpose)
        if not isinstance(record, dict) or lecture_id not in (record.get("courseware_sent_lectures") or []):
            return False
        if not self._session_identity_matches(
            record, profile_name=profile_name, harness_kind=harness_kind, model=model,
            runtime_fingerprint=runtime_fingerprint, prefix_hash=prefix_hash,
        ):
            return False
        if not isinstance(fingerprint, str) or not fingerprint:
            return False
        fingerprints = record.get("courseware_fingerprints")
        return isinstance(fingerprints, dict) and fingerprints.get(str(lecture_id)) == fingerprint

    def mark_courseware_sent(
        self, course_id: int | None, purpose: str, request_id: str, lecture_id: int,
        fingerprint: str | None = None, *, prefix_hash: str | None = None,
        runtime_fingerprint: str | None = None, profile_name: str | None = None,
        harness_kind: str | None = None, model: str | None = None,
    ) -> bool:
        """标记“本轮已把本讲课件发进同一个原生会话”。

        request_id 必须仍是该会话最新一轮，且完整会话身份与课件指纹都要匹配（防止旧窗口、
        身份切换后的旧 ack 或备用档案的 ack 误写到当前持久会话）。
        """
        with self._lock:
            previous = self._read_for(course_id, purpose) or {}
            if previous.get("last_request_id") != request_id or not isinstance(fingerprint, str) or not fingerprint:
                return False
            if not self._session_identity_matches(
                previous, profile_name=profile_name, harness_kind=harness_kind, model=model,
                runtime_fingerprint=runtime_fingerprint, prefix_hash=prefix_hash,
            ):
                return False
            fields = {key: value for key, value in previous.items() if key not in _META_KEYS}
            sent = [int(item) for item in (previous.get("courseware_sent_lectures") or [])]
            if lecture_id not in sent:
                sent.append(lecture_id)
            fields["courseware_sent_lectures"] = sent
            fingerprints = dict(previous.get("courseware_fingerprints") or {})
            fingerprints[str(lecture_id)] = fingerprint
            fields["courseware_fingerprints"] = fingerprints
            self.put(course_id, purpose, fields)
            return True

    def all(self) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        if not self.root.is_dir():
            return records
        with self._lock:
            for path in sorted(self.root.glob("*.json")):
                data = self._read(path)
                if isinstance(data, dict):
                    records.append(data)
        return records

    def remove_course(self, course_id: int) -> list[dict[str, Any]]:
        """删除一门课的全部映射，返回被删记录（供清理原生会话）。"""
        removed = [record for record in self.all() if str(record.get("course_id")) == str(course_id)]
        for record in removed:
            purpose = record.get("purpose")
            if isinstance(purpose, str):
                self.delete(course_id, purpose)
        return removed
