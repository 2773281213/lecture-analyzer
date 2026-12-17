"""H-12 agy/Acp 工具调用硬拦截离线测试：白名单、通知取消、会话作废与原生会话清理。"""

from __future__ import annotations

import io
import json
import queue
import threading
import uuid
from pathlib import Path

import pytest

from lecture_analyzer.llm.base import AudioPart, HarnessChannel, TextPart
from lecture_analyzer.llm.harness import HarnessCancelled, HarnessRequest, HarnessToolCallError
from lecture_analyzer.llm.harness.acp import (
    AGY_SPEC,
    CUSTOM_ACP_SPEC,
    DSH_SPEC,
    ToolCallGuard,
    _AcpClient,
    _build_tool_guard,
    _tool_call_allowed,
)
from lecture_analyzer.llm.harness.acp_persistent import AcpPersistentSession
from lecture_analyzer.llm.harness.discovery import ResolvedCommand
from lecture_analyzer.llm.harness.guards import session_prefix_hash


def test_tool_call_policy_is_builtin_spec_value():
    # 实测 A-9/A-12/A-13 完成前，agy 保持 observe 止损，不启用 cancel
    assert AGY_SPEC.tool_call_policy == "observe"
    assert DSH_SPEC.tool_call_policy == "observe"
    assert CUSTOM_ACP_SPEC.tool_call_policy == "observe"
    assert "tool_call_policy" not in HarnessChannel.model_fields


def test_tool_call_whitelist_matrix(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    audio = tmp_path / "audio"
    audio.mkdir()
    inside_file = workspace / "notes.md"
    inside_file.write_text("x", encoding="utf-8")
    outside_file = tmp_path / "secret.txt"
    outside_file.write_text("x", encoding="utf-8")

    def update(kind: str, path: str | None = None, *, raw: dict | None = None, locations=None):
        data = {"sessionUpdate": "tool_call", "kind": kind, "title": "Read"}
        if path is not None:
            data["locations"] = [{"path": path}]
        if locations is not None:
            data["locations"] = locations
        if raw is not None:
            data["rawInput"] = raw
        return data

    none_guard = ToolCallGuard("none", (), tmp_path)
    assert _tool_call_allowed(update("think"), none_guard)[0] is True
    assert _tool_call_allowed(update("read", str(inside_file)), none_guard)[0] is False

    audio_guard = ToolCallGuard("audio", (audio,), tmp_path)
    assert _tool_call_allowed(update("read", str(audio / "audio_1.mp3")), audio_guard)[0] is True
    assert _tool_call_allowed(update("read", str(outside_file)), audio_guard)[0] is False
    assert _tool_call_allowed(update("search", str(audio / "a.wav")), audio_guard)[0] is False
    assert _tool_call_allowed(update("read"), audio_guard)[0] is False

    workspace_guard = ToolCallGuard("workspace", (workspace,), workspace)
    assert _tool_call_allowed(update("read", str(inside_file)), workspace_guard)[0] is True
    assert _tool_call_allowed(update("search", str(inside_file)), workspace_guard)[0] is True
    assert _tool_call_allowed(update("read", str(outside_file)), workspace_guard)[0] is False
    # 相对路径按会话 cwd 解析；逃出工作区仍拒绝
    assert _tool_call_allowed(update("read", "notes.md"), workspace_guard)[0] is True
    assert _tool_call_allowed(update("read", "../secret.txt"), workspace_guard)[0] is False
    # search 拿不到路径（locations 空、rawInput 无路径）默认拒绝
    assert _tool_call_allowed(update("search", locations=[]), workspace_guard)[0] is False
    assert _tool_call_allowed(update("search", raw={"query": "阿司匹林"}), workspace_guard)[0] is False
    # locations 缺失时从 rawInput 的路径参数回退
    assert _tool_call_allowed(update("read", raw={"file_path": str(inside_file)}), workspace_guard)[0] is True
    # 写文件在任何模式都不放行
    assert _tool_call_allowed(update("edit", str(inside_file)), workspace_guard)[0] is False


def test_build_tool_guard_uses_audio_directory_for_audio_turn(tmp_path: Path):
    profile = HarnessChannel(name="a", harness="antigravity", model="m")
    audio_request = HarnessRequest(
        profile=profile, parts=[AudioPart(b"wav", "audio/wav")], system=None, schema=None,
        effort=None, max_tokens=10,
    )
    guard = _build_tool_guard(audio_request, audio_dir=tmp_path / "a")
    assert guard.mode == "audio" and guard.roots == (tmp_path / "a",)
    text_request = HarnessRequest(
        profile=profile, parts=[TextPart("hi")], system=None, schema=None, effort=None, max_tokens=10
    )
    workspace_guard = _build_tool_guard(
        text_request, has_workspace=True, workspace_dir=tmp_path / "ws", cwd=tmp_path / "ws"
    )
    assert workspace_guard.mode == "workspace" and workspace_guard.roots == (tmp_path / "ws",)
    plain = _build_tool_guard(text_request)
    assert plain.mode == "none" and plain.roots == ()


def _bare_client(policy: str):
    client = object.__new__(_AcpClient)
    client.label = "Antigravity"
    client.tool_call_policy = policy
    client.cancel_method = "session/cancel"
    client.tool_call_violations = 0
    client.timeout_s = 2.0
    client.idle_s = 2.0
    client.warning_prefix = ""
    client._next_id = 0
    client._lines = queue.Queue()
    client.sent = []
    client.send = lambda payload, **kwargs: client.sent.append(payload)
    return client


def test_client_cancel_grace_handles_idle_shorter_than_grace_without_negative_timeout():
    """发送之后再取消，确保真正进入宽限期等待；idle_s 小于宽限期也不产生负数超时。"""
    client = _bare_client("observe")
    client.idle_s = 0.01
    cancelled = threading.Event()

    def send_then_cancel(payload, **kwargs):
        client.sent.append(payload)
        cancelled.set()

    client.send = send_then_cancel
    with pytest.raises(HarnessCancelled):
        client.call(
            "session/prompt", {"sessionId": "sid-1"}, timeout_s=1.0,
            cancel_event=cancelled, cancel_grace_s=0.05,
        )
    assert len(client.sent) == 1  # 确认已经发送，取消发生在发送之后而非发送前检查


def test_client_cancel_policy_sends_notification_without_id_and_raises(tmp_path: Path):
    client = _bare_client("cancel")
    path = tmp_path / "outside.txt"
    client._lines.put(json.dumps({
        "jsonrpc": "2.0", "method": "session/update",
        "params": {
            "sessionId": "sid-1",
            "update": {
                "sessionUpdate": "tool_call", "kind": "read", "title": "Read file",
                "locations": [{"path": str(path)}],
            },
        },
    }))
    guard = ToolCallGuard("none", (), tmp_path)
    with pytest.raises(HarnessToolCallError, match="纯分析模式下尝试调用工具「Read file」"):
        client.call("session/prompt", {"sessionId": "sid-1"}, collect_text=True, tool_guard=guard)
    request_payload, cancel_payload = client.sent
    assert request_payload["method"] == "session/prompt"
    assert cancel_payload == {
        "jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "sid-1"},
    }
    assert "id" not in cancel_payload  # H-11：cancel 是通知，不带 id


def test_tool_call_updates_merge_by_id_and_legal_increments_pass(tmp_path: Path):
    """合法调用先收到 tool_call、再收到只带 completed 的更新：合并后仍应放行，不能被误取消。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    note = workspace / "note.md"
    note.write_text("x", encoding="utf-8")
    client = _bare_client("cancel")  # 用 cancel 策略验证合法增量不会触发取消
    updates = [
        {
            "sessionUpdate": "tool_call", "toolCallId": "tc-read", "kind": "read",
            "title": "Read note", "locations": [{"path": str(note)}],
        },
        {"sessionUpdate": "tool_call_update", "toolCallId": "tc-read", "status": "completed"},
        {
            "sessionUpdate": "tool_call", "toolCallId": "tc-think", "kind": "think",
            "title": "Think",
        },
        {"sessionUpdate": "tool_call_update", "toolCallId": "tc-think", "status": "completed"},
    ]
    for update in updates:
        client._lines.put(json.dumps({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {"sessionId": "sid-1", "update": update},
        }))
    client._lines.put(json.dumps({
        "jsonrpc": "2.0", "id": 1, "result": {"stopReason": "end_turn", "usage": {}},
    }))
    guard = ToolCallGuard("workspace", (workspace,), workspace)
    resp, _chunks = client.call(
        "session/prompt", {"sessionId": "sid-1"}, collect_text=True, tool_guard=guard
    )
    assert resp["result"]["stopReason"] == "end_turn"
    assert len(client.sent) == 1  # 只有 session/prompt，没有 cancel
    assert client.tool_call_violations == 0


def test_observe_counts_same_violating_call_once_and_reports_on_update(tmp_path: Path, caplog):
    client = _bare_client("observe")
    for update in (
        {"sessionUpdate": "tool_call", "toolCallId": "tc-bad", "kind": "read",
         "title": "Read outside", "locations": [{"path": str(tmp_path / "outside.txt")}]},
        {"sessionUpdate": "tool_call_update", "toolCallId": "tc-bad", "status": "completed"},
    ):
        client._lines.put(json.dumps({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {"sessionId": "sid-1", "update": update},
        }))
    client._lines.put(json.dumps({
        "jsonrpc": "2.0", "id": 1, "result": {"stopReason": "end_turn", "usage": {}},
    }))
    guard = ToolCallGuard("none", (), tmp_path)
    with caplog.at_level("WARNING", logger="lecture_analyzer.llm.harness.acp"):
        client.call("session/prompt", {"sessionId": "sid-1"}, collect_text=True, tool_guard=guard)
    assert client.tool_call_violations == 1
    assert caplog.text.count("非预期工具调用") == 1


def test_client_observe_policy_logs_counts_and_continues(tmp_path: Path, caplog):
    client = _bare_client("observe")
    client._lines.put(json.dumps({
        "jsonrpc": "2.0", "method": "session/update",
        "params": {
            "sessionId": "sid-1",
            "update": {
                "sessionUpdate": "tool_call", "kind": "search", "title": "Search",
                "rawInput": {"query": "no path"},
            },
        },
    }))
    client._lines.put(json.dumps({
        "jsonrpc": "2.0", "method": "session/update",
        "params": {
            "sessionId": "sid-1",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "OK"},
            },
        },
    }))
    client._lines.put(json.dumps({
        "jsonrpc": "2.0", "id": 1, "result": {"stopReason": "end_turn", "usage": {}},
    }))
    guard = ToolCallGuard("workspace", (tmp_path,), tmp_path)
    with caplog.at_level("WARNING", logger="lecture_analyzer.llm.harness.acp"):
        resp, chunks = client.call(
            "session/prompt", {"sessionId": "sid-1"}, collect_text=True, tool_guard=guard
        )
    assert resp["result"]["stopReason"] == "end_turn"
    assert chunks[0].text == "OK"
    assert client.tool_call_violations == 1
    assert len(client.sent) == 1  # observe 不发 cancel
    assert "非预期工具调用" in caplog.text


def test_persistent_session_marks_rebuild_and_closes_on_tool_error():
    resolved = ResolvedCommand(Path("C:/mock/agy.exe"), ("C:/mock/agy.exe",))
    profile = HarnessChannel(name="agy", harness="antigravity", model="gemini-4-neon")
    session = AcpPersistentSession(AGY_SPEC, resolved, profile, {}, "sid")

    class FakeProc:
        def __init__(self):
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO()
            self.stderr = io.BytesIO()
            self.closed = False

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.closed = True

    class FailingClient:
        stderr_text = ""

        def call(self, *args, **kwargs):
            raise HarnessToolCallError("工具违规")

    session._proc = FakeProc()
    session._client = FailingClient()
    session.ready = True
    request = HarnessRequest(
        profile=profile, parts=[TextPart("hi")], system=None, schema=None, effort=None, max_tokens=10
    )
    with pytest.raises(HarnessToolCallError):
        session.turn(request)
    assert session._needs_rebuild is True
    assert session._proc is None


def test_pool_calls_cleanup_record_when_session_needs_rebuild(tmp_path: Path, monkeypatch):
    import lecture_analyzer.llm.harness.pool as pool_mod
    from lecture_analyzer.llm.harness.pool import HarnessPool
    from lecture_analyzer.llm.harness.sessions import SessionStore

    store = SessionStore(tmp_path / "cache")
    pool = HarnessPool(store)
    cleaned: list[dict] = []
    monkeypatch.setattr(pool, "_cleanup_record", lambda record: cleaned.append(record))

    class FakeProfile:
        harness_kind = "antigravity"
        name = "agy"
        model = "m"
        options: dict = {}

        def runtime_fingerprint(self, resolved_command=None) -> str:
            return "fake-fingerprint"

    profile = FakeProfile()

    class FakeProvider:
        _resolved = None

        def __init__(self):
            self.profile = profile

        def _clean_env(self):
            return {}

    class FakeSession:
        def __init__(self, *args, **kwargs):
            self.ready = True
            self.session_id = native_sid
            self._needs_rebuild = False

        def turn(self, request):
            self._needs_rebuild = True
            raise HarnessToolCallError("工具违规")

        def cancel(self):
            pass

        def force_close(self):
            pass

        def close(self):
            pass

    native_sid = str(uuid.uuid4())
    store.put(1, "qa:1", {
        "harness_kind": "antigravity",
        "profile_name": "agy",
        "model": "m",
        "schema_hash": "",
        "fingerprint": "fake-fingerprint",
        "prefix_hash": session_prefix_hash(None, None, False),
        "native_session_id": native_sid,
        "status": "ready",
    })
    monkeypatch.setattr(pool_mod, "AntigravityPersistentSession", FakeSession)
    request = HarnessRequest(profile=profile, parts=[], system=None, schema=None, effort=None, max_tokens=10)
    with pytest.raises(HarnessToolCallError):
        pool.complete(FakeProvider(), request, {"course_id": 1, "purpose": "qa:1"})
    assert len(cleaned) == 1
    assert cleaned[0]["native_session_id"] == native_sid
    assert store.get(1, "qa:1") is None
