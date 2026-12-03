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

    def path_for(self, course_id: int | None, purpose: str) -> Path:
        label = f"{course_id or 0}__{_short(purpose)}"
        return self.root / f"{label}.json"

    def _read(self, path: Path) -> dict[str, Any] | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def get(self, course_id: int | None, purpose: str) -> dict[str, Any] | None:
        with self._lock:
            return self._read(self.path_for(course_id, purpose))

    def put(self, course_id: int | None, purpose: str, record: dict[str, Any]) -> dict[str, Any]:
        """写入（创建或更新）一条映射；revision 自增，返回落盘后的完整记录。"""
        with self._lock:
            previous = self._read(self.path_for(course_id, purpose))
            revision = int((previous or {}).get("revision", 0)) + 1
            now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            stored = {
                "version": _RECORD_VERSION,
                "revision": revision,
                "created_at": (previous or {}).get("created_at", now),
                "updated_at": now,
                **record,
            }
            path = self.path_for(course_id, purpose)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
            tmp.write_text(json.dumps(stored, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, path)
            return stored

    def update(self, course_id: int | None, purpose: str, fields: dict[str, Any]) -> dict[str, Any]:
        """合并更新：保留未改动字段（尤其 last_seen_turn_id），避免读改写竞态。"""
        with self._lock:
            previous = self._read(self.path_for(course_id, purpose)) or {}
            merged = {
                key: value for key, value in previous.items()
                if key not in _META_KEYS
            }
            merged.update(fields)
            return self.put(course_id, purpose, merged)

    def delete(self, course_id: int | None, purpose: str) -> dict[str, Any] | None:
        """删除一条映射并返回删除前的记录（供调用方清理登记过的原生会话）。"""
        with self._lock:
            previous = self._read(self.path_for(course_id, purpose))
            try:
                self.path_for(course_id, purpose).unlink(missing_ok=True)
            except OSError:
                pass
            return previous

    def ack_last_seen(self, course_id: int | None, purpose: str, request_id: str, turn_id: int) -> bool:
        """原子推进 last_seen_turn_id：只有 request_id 与映射里最后一次原生成功轮次一致才推进。

        读改写全程持锁，避免与 pool.complete 的映射更新交叉导致旧 ack 覆盖新记录。
        """
        with self._lock:
            path = self.path_for(course_id, purpose)
            previous = self._read(path) or {}
            if previous.get("last_request_id") != request_id:
                return False
            fields = {key: value for key, value in previous.items() if key not in _META_KEYS}
            fields["last_seen_turn_id"] = turn_id
            self.put(course_id, purpose, fields)
            return True

    def courseware_sent(self, course_id: int | None, purpose: str, lecture_id: int) -> bool:
        """该会话是否已经给原生会话发过本讲课件（用于 extract 分窗：第 2 窗起不重发）。"""
        record = self.get(course_id, purpose)
        return isinstance(record, dict) and lecture_id in (record.get("courseware_sent_lectures") or [])

    def mark_courseware_sent(self, course_id: int | None, purpose: str, request_id: str, lecture_id: int) -> bool:
        """标记“本轮已把本讲课件发进原生会话”；只有 request_id 仍是最新一轮才生效（防止旧窗口误标）。"""
        with self._lock:
            path = self.path_for(course_id, purpose)
            previous = self._read(path) or {}
            if previous.get("last_request_id") != request_id:
                return False
            fields = {key: value for key, value in previous.items() if key not in _META_KEYS}
            sent = [int(item) for item in (previous.get("courseware_sent_lectures") or [])]
            if lecture_id not in sent:
                sent.append(lecture_id)
            fields["courseware_sent_lectures"] = sent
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
