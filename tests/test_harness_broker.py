"""Harness Broker 第 1 阶段测试：进程内 Broker、令牌、broker.json、无状态经 Broker、不可达回退、Job Object。

全部离线：用假 CLI 脚本模拟 Claude Code，不依赖真实登录。Broker 与测试在同一进程内启动，
因此 monkeypatch 的 resolve_harness_command 对 Broker 处理线程同样生效。
"""

from __future__ import annotations

import json
import io
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from lecture_analyzer.apphome import harness_cache_root
from lecture_analyzer.asr.base import Segment
from lecture_analyzer.llm import (
    HarnessChannel,
    LLMError,
    ModelProfile,
    QuotaExhaustedError,
    RefusalError,
    TextPart,
    TruncatedOutputError,
    Usage,
)
from lecture_analyzer.llm.base import LLMResult
from lecture_analyzer.llm.harness import HarnessCancelled, HarnessRequest, HarnessResponse, broker, is_session_uuid, job
from lecture_analyzer.llm.harness.broker import (
    BROKER_JSON,
    HarnessBrokerClient,
    HarnessBrokerServer,
    start_temp_broker,
)
from lecture_analyzer.llm.harness.pool import HarnessPool
from lecture_analyzer.llm.harness.sessions import SessionStore
from lecture_analyzer.llm.harness_adapter import HarnessProvider
from lecture_analyzer.library import Library
from lecture_analyzer.pipeline.extract import extract_lecture
from lecture_analyzer.schemas import LectureNotes, PageDigest

from .test_harness_adapter import _CLAUDE_STUB, _SampleSchema, _write_py_stub


_AGY_MULTI_STUB = """
import json, os, pathlib, sys

state_dir = pathlib.Path(os.environ["STUB_STATE_DIR"])
memory = {}
current_model = "gemini-4-neon"
current_mode = "auto"
current_thought = "high"
cancel_handled = False


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()


def config_options():
    return [
        {"id": "mode", "currentValue": current_mode, "options": [{"value": "default"}, {"value": "auto"}]},
        {"id": "model", "currentValue": current_model, "options": [{"value": "gemini-4-neon"}, {"value": "claude-opus-5-5"}]},
        {"id": "thought_level", "currentValue": current_thought,
         "options": [{"value": "low"}, {"value": "medium"}, {"value": "high"}, {"value": "xhigh"}]},
    ]


while True:
    line = sys.stdin.readline()
    if not line:
        break
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {"promptCapabilities": {"image": True, "audio": False}}}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "550e8400-e29b-41d4-a716-446655440000", "configOptions": config_options()}})
    elif method == "session/resume":
        sid = params.get("sessionId")
        state_file = state_dir / f"{sid}.json"
        if state_file.is_file():
            memory.update(json.loads(state_file.read_text("utf-8")))
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid, "configOptions": config_options()}})
    elif method == "session/set_mode":
        current_mode = params.get("modeId")
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/set_model":
        current_model = params.get("modelId")
        send({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": config_options()}})
    elif method == "session/set_config_option":
        cid, val = params.get("configId"), params.get("value")
        if cid == "model":
            current_model = val
        elif cid == "thought_level":
            current_thought = val
        send({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": config_options()}})
    elif method == "session/prompt":
        sid = params.get("sessionId")
        mode = os.environ.get("STUB_MODE", "")
        prompt_text = "".join(p.get("text", "") for p in params.get("prompt") or [] if p.get("type") == "text")
        if mode == "cancelable" and not cancel_handled and "挂起" in prompt_text:
            # H-11：挂起本轮等 session/cancel。带 id 的 cancel 视为未知请求并报错（不结束本轮）；
            # 不带 id 的通知才以 stopReason=cancelled 收尾，进程保持存活供下一轮复用。
            pathlib.Path(os.environ["STUB_PID_FILE"]).write_text(str(os.getpid()), encoding="utf-8")
            while True:
                cancel_line = sys.stdin.readline()
                if not cancel_line:
                    sys.exit(0)
                cancel_msg = json.loads(cancel_line)
                if cancel_msg.get("method") != "session/cancel":
                    continue
                if "id" in cancel_msg:
                    send({"jsonrpc": "2.0", "id": cancel_msg["id"],
                          "error": {"code": -32601, "message": "session/cancel must be a notification"}})
                    continue
                cancel_handled = True
                send({"jsonrpc": "2.0", "id": rid,
                      "result": {"stopReason": "cancelled", "usage": {"inputTokens": 10, "outputTokens": 0}}})
                break
            continue
        if mode == "hang":
            pathlib.Path(os.environ["STUB_PID_FILE"]).write_text(str(os.getpid()), encoding="utf-8")
            import time
            time.sleep(60)
        if mode == "crash":
            pathlib.Path(os.environ["STUB_PID_FILE"]).write_text(str(os.getpid()), encoding="utf-8")
            sys.exit(7)
        parts = params.get("prompt") or []
        text = "".join(p.get("text", "") for p in parts if p.get("type") == "text")
        if "记住" in text:
            memory["fact"] = text.split("记住：", 1)[-1].split("。", 1)[0]
            answer = "OK"
        elif "我刚才说" in text or "动物" in text:
            answer = memory.get("fact", "不知道")
        else:
            answer = memory.get("fact", "收到")
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / f"{sid}.json").write_text(json.dumps(memory, ensure_ascii=False), encoding="utf-8")
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": json.dumps({"ok": True, "answer": answer}, ensure_ascii=False)}}}})
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 100, "cachedReadTokens": 20, "cachedWriteTokens": 5, "outputTokens": 18}}})
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
        break
"""


_CLAUDE_MULTI_STUB = """
import json, os, pathlib, sys

args = sys.argv[1:]
session_id = ""
if "--session-id" in args:
    session_id = args[args.index("--session-id") + 1]
if "--resume" in args:
    session_id = args[args.index("--resume") + 1]
state_dir = pathlib.Path(os.environ["STUB_STATE_DIR"])
state_file = state_dir / f"{session_id}.json"
memory = {}
if "--resume" in args and state_file.is_file():
    memory = json.loads(state_file.read_text("utf-8"))
structured = "--json-schema" in args

dump = os.environ.get("STUB_DUMP")
if dump:
    sys_file = args[args.index("--system-prompt-file") + 1] if "--system-prompt-file" in args else ""
    pathlib.Path(dump).write_text(json.dumps({
        "args": args,
        "system_text": pathlib.Path(sys_file).read_text("utf-8") if sys_file and pathlib.Path(sys_file).is_file() else "",
    }, ensure_ascii=False), encoding="utf-8")


def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()


if "--resume" in args and os.environ.get("STUB_LOST_RESUME") == "1":
    emit({"type": "result", "subtype": "error", "is_error": True, "result": "no conversation found"})
    sys.exit(1)


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    stdin_log = os.environ.get("STUB_STDIN_LOG")
    if stdin_log:
        with pathlib.Path(stdin_log).open("a", encoding="utf-8") as fh:
            fh.write(line + "\\n")
    msg = json.loads(line)
    text = "".join(b.get("text", "") for b in msg.get("message", {}).get("content", []) if b.get("type") == "text")
    if "boom" in text:
        sys.stderr.write("BOOM-STDERR\\n")
        sys.stderr.flush()
    if "记住" in text:
        memory["fact"] = text.split("记住：", 1)[-1].split("。", 1)[0]
        answer = "OK"
    elif "我刚才说" in text or "动物" in text:
        answer = memory.get("fact", "不知道")
    else:
        answer = memory.get("fact", "收到")
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(memory, ensure_ascii=False), encoding="utf-8")
    emit({"type": "system", "subtype": "init", "tools": [], "session_id": session_id})
    if structured:
        payload = {"ok": True, "answer": answer}
        if os.environ.get("STUB_STRUCTURED_JSON"):
            payload = json.loads(os.environ["STUB_STRUCTURED_JSON"])
        emit({"type": "result", "subtype": "success", "is_error": False, "stop_reason": "tool_use",
              "structured_output": payload,
              "usage": {"input_tokens": 5, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 2, "output_tokens": 3}})
    else:
        emit({"type": "result", "subtype": "success", "is_error": False, "stop_reason": "end_turn", "result": answer,
              "usage": {"input_tokens": 5, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 2, "output_tokens": 3}})
"""


@pytest.fixture(autouse=True)
def _clean_broker_env():
    yield
    broker.clear_broker_env()


def _claude_profile(stub_mode: str = "text", extra_env: dict[str, str] | None = None) -> HarnessChannel:
    return HarnessChannel(
        name="claude_local",
        harness="claude-code",
        model="opus",
        vision=True,
        structured="json_schema",
        supports_effort=True,
        env={"STUB_MODE": stub_mode, **(extra_env or {})},
    )


def _patch_claude_stub(tmp_path: Path, monkeypatch):
    _, resolved = _write_py_stub(tmp_path, "fake_claude.py", _CLAUDE_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "claude-code" else None,
    )


# ---------- 1. 缓存根派生 ----------


def test_harness_cache_root_is_stable_and_outside_data_dir(tmp_path: Path):
    data = tmp_path / "books" / "我的书库"
    root = harness_cache_root(data)
    assert root == harness_cache_root(data)
    assert root != harness_cache_root(tmp_path / "other")
    assert "LectureAnalyzer" in str(root) or "lecture-analyzer" in str(root)


# ---------- 2. 令牌与 broker.json 生命周期 ----------


def test_broker_requires_token_and_writes_global_json_when_owner(tmp_path: Path):
    data_dir = tmp_path / "data"
    server = HarnessBrokerServer(data_dir, write_global=True)
    server.start()
    try:
        good = HarnessBrokerClient(server.url, server.token)
        assert good.health() is True
        assert HarnessBrokerClient(server.url, "wrong-token").health() is False

        req = urllib.request.Request(server.url + "/v1/health")
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req, timeout=5)
        assert exc.value.code == 401

        info_path = harness_cache_root(data_dir) / BROKER_JSON
        assert info_path.is_file()
        info = json.loads(info_path.read_text(encoding="utf-8"))
        assert info["pid"] == os.getpid() and info["url"] == server.url
    finally:
        server.stop()
    assert not (harness_cache_root(data_dir) / BROKER_JSON).exists()


def test_temp_broker_does_not_write_global_json(tmp_path: Path):
    data_dir = tmp_path / "data"
    with start_temp_broker(data_dir):
        assert broker.client_from_env() is not None
        assert not (harness_cache_root(data_dir) / BROKER_JSON).exists()
    assert broker.client_from_env() is None


# ---------- 3. 无状态调用经 Broker 往返（含业务错误还原） ----------


def test_stateless_roundtrip_via_broker(tmp_path: Path, monkeypatch):
    _patch_claude_stub(tmp_path, monkeypatch)
    with start_temp_broker(tmp_path / "data"):
        provider = HarnessProvider(_claude_profile("text"))
        result = provider.generate_text([TextPart("hi")])
    assert result.output == "MARKER_OK"
    assert result.usage == Usage(input_tokens=60, output_tokens=7, cache_read_tokens=30)


def test_broker_relays_business_errors_without_fallback(tmp_path: Path, monkeypatch):
    _patch_claude_stub(tmp_path, monkeypatch)
    with start_temp_broker(tmp_path / "data"):
        with pytest.raises(QuotaExhaustedError) as quota:
            HarnessProvider(_claude_profile("quota")).generate_text([TextPart("hi")])
        assert quota.value.reset_at != ""
        with pytest.raises(RefusalError) as refusal:
            HarnessProvider(_claude_profile("refusal")).generate_text([TextPart("hi")])
        assert refusal.value.category == "bio"
        with pytest.raises(TruncatedOutputError) as trunc:
            HarnessProvider(_claude_profile("max_tokens")).generate_text([TextPart("hi")])
        # H-9：经 Broker 往返后异常类型不丢，过「能设置上限」的渠道仍提示调大 max_output
        assert "调大档案「claude_local」的 max_output" in str(trunc.value)


def test_transient_error_retries_through_broker(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("lecture_analyzer.llm.base.RETRY_DELAYS", (0.01,))
    _patch_claude_stub(tmp_path, monkeypatch)
    retry_file = tmp_path / "retry.flag"
    with start_temp_broker(tmp_path / "data"):
        provider = HarnessProvider(_claude_profile("transient_once", {"STUB_RETRY_FILE": str(retry_file)}))
        result = provider.generate_text([TextPart("hi")])
    assert result.output == "RECOVERED"


# ---------- 4. Broker 不可达时回退直连 ----------


def test_provider_falls_back_to_direct_driver_when_broker_unreachable(tmp_path: Path, monkeypatch, caplog):
    _patch_claude_stub(tmp_path, monkeypatch)
    broker.set_broker_env("http://127.0.0.1:1", "dead-token")
    provider = HarnessProvider(_claude_profile("text"))
    with caplog.at_level("WARNING", logger="lecture_analyzer.llm.harness_adapter"):
        result = provider.generate_text([TextPart("hi")])
    assert result.output == "MARKER_OK"
    assert "回退直连无状态驱动" in caplog.text


# ---------- 5. 持久会话（Claude Code）多轮 + 恢复 ----------


def _claude_persistent_profile(stub_state_dir: Path) -> HarnessChannel:
    return HarnessChannel(
        name="claude_local",
        harness="claude-code",
        model="opus",
        vision=True,
        structured="json_schema",
        supports_effort=True,
        env={"STUB_STATE_DIR": str(stub_state_dir)},
    )


def _patch_claude_multi_stub(tmp_path: Path, monkeypatch):
    _, resolved = _write_py_stub(tmp_path, "fake_claude_multi.py", _CLAUDE_MULTI_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "claude-code" else None,
    )


def test_claude_persistent_qa_multiturn_and_resume(tmp_path: Path, monkeypatch):
    _patch_claude_multi_stub(tmp_path, monkeypatch)
    state_dir = tmp_path / "states"
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(_claude_persistent_profile(state_dir))
        with broker.harness_scope(7, "qa:1"):
            first = provider.generate_structured(
                [TextPart("记住：我是一只红色的狐狸")], _SampleSchema, system="只输出 JSON"
            )
        assert first.output == _SampleSchema(ok=True, answer="OK")

        # 映射已落盘且可 resume
        record = server._store.get(7, "qa:1")
        assert record and record["status"] == "ready" and record["native_session_id"]

        # 模拟空闲回收/进程崩溃：关闭常驻进程后，下一轮应经 --resume 恢复并仍记得
        server._pool.close_all()
        with broker.harness_scope(7, "qa:1"):
            second = provider.generate_structured(
                [TextPart("我刚才说我是什么动物？")], _SampleSchema, system="只输出 JSON"
            )
        assert second.output == _SampleSchema(ok=True, answer="我是一只红色的狐狸")


def test_claude_persistent_ack_advances_last_seen(tmp_path: Path, monkeypatch):
    _patch_claude_multi_stub(tmp_path, monkeypatch)
    state_dir = tmp_path / "states"
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(_claude_persistent_profile(state_dir))
        with broker.harness_scope(7, "qa:1"):
            provider.generate_structured([TextPart("记住：我是一只红色的狐狸")], _SampleSchema)
        ack = broker.pop_last_ack()
        assert ack and ack["course_id"] == 7 and ack["purpose"] == "qa:1"
        client = HarnessBrokerClient(server.url, server.token)
        assert client.ack_session(7, "qa:1", ack["request_id"], 11) is True
        assert client.session_last_seen(7, "qa:1") == 11
        # 过期的 ack 不推进
        assert client.ack_session(7, "qa:1", "stale-request-id", 12) is False
        assert client.session_last_seen(7, "qa:1") == 11


def _agy_persistent_profile(stub_state_dir: Path) -> HarnessChannel:
    return HarnessChannel(
        name="agy_claude",
        harness="antigravity",
        model="gemini-4-neon",
        vision=True,
        structured="prompt",
        supports_effort=True,
        env={"STUB_STATE_DIR": str(stub_state_dir)},
    )


def test_agy_persistent_qa_multiturn_and_resume(tmp_path: Path, monkeypatch):
    _, resolved = _write_py_stub(tmp_path, "fake_agy_multi.py", _AGY_MULTI_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "antigravity" else None,
    )
    state_dir = tmp_path / "states"
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(_agy_persistent_profile(state_dir))
        with broker.harness_scope(7, "qa:1"):
            first = provider.generate_structured(
                [TextPart("记住：我是一只红色的狐狸")], _SampleSchema, system="只返回 JSON"
            )
        assert first.output == _SampleSchema(ok=True, answer="OK")
        record = server._store.get(7, "qa:1")
        assert record and record["status"] == "ready" and record["native_session_id"] == "550e8400-e29b-41d4-a716-446655440000"

        server._pool.close_all()
        with broker.harness_scope(7, "qa:1"):
            second = provider.generate_structured(
                [TextPart("我刚才说我是什么动物？")], _SampleSchema, system="只返回 JSON"
            )
        assert second.output == _SampleSchema(ok=True, answer="我是一只红色的狐狸")


# ---------- 6. 工作区导出与 Claude 只读工具 ----------


def test_workspace_sync_is_stable_and_idempotent(m1_env):
    from lecture_analyzer.llm.harness.workspace import sync_course_workspace

    root = sync_course_workspace(m1_env.cfg.data_dir, m1_env.course_id)
    assert root is not None and (root / "INDEX.md").is_file()
    assert (root / "_sync.json").is_file()
    assert (root / "lectures").is_dir()
    # 内容没变时再次同步不重建
    assert sync_course_workspace(m1_env.cfg.data_dir, m1_env.course_id) == root


def test_claude_persistent_workspace_uses_readonly_tools(m1_env, tmp_path, monkeypatch):
    from lecture_analyzer.llm.harness.workspace import sync_course_workspace

    _patch_claude_multi_stub(tmp_path, monkeypatch)
    root = sync_course_workspace(m1_env.cfg.data_dir, m1_env.course_id)
    dump = tmp_path / "args.json"
    profile = HarnessChannel(
        name="claude_local",
        harness="claude-code",
        model="opus",
        vision=True,
        structured="json_schema",
        supports_effort=True,
        workspace_access=True,
        env={"STUB_STATE_DIR": str(tmp_path / "states"), "STUB_DUMP": str(dump)},
    )
    with start_temp_broker(m1_env.cfg.data_dir):
        provider = HarnessProvider(profile)
        with broker.harness_scope(m1_env.course_id, "qa:1"):
            provider.generate_structured([TextPart("记住：我是一只红色的狐狸")], _SampleSchema)
    captured = json.loads(dump.read_text(encoding="utf-8"))
    args = captured["args"]
    assert "--restricted" in args
    assert args[args.index("--tools") + 1] == "Read,Glob,Grep"
    assert "Write" in args[args.index("--disallowedTools") + 1]


# ---------- 7. Job Object（Windows） ----------


@pytest.mark.skipif(os.name != "nt", reason="仅 Windows 验证 Job Object")
def test_job_object_kills_children_when_closed():
    job.close_harness_job()
    job.create_harness_job()
    try:
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        assert job._JOBS_HANDLE is not None  # noqa: SLF001 —— 确认 Job 创建成功
        job.assign_harness_child(child)
        time.sleep(0.3)
        assert child.poll() is None  # 关 Job 前子进程确实还活着
        job.close_harness_job()
        child.wait(timeout=10)
        assert child.poll() is not None  # 关 Job 后子进程被系统收割（Windows 终止进程 exit code 为 0）
    finally:
        job.close_harness_job()


# ---------- 8. 审阅修复轮回归（dsh-fix-round 第 1–14 条） ----------


def test_session_store_update_preserves_last_seen_and_ack_atomic(tmp_path: Path):
    store = SessionStore(tmp_path)
    store.put(1, "qa:1", {"course_id": 1, "purpose": "qa:1", "last_seen_turn_id": 5, "last_request_id": "a"})
    store.update(1, "qa:1", {"last_request_id": "b", "turn_count": 2})
    record = store.get(1, "qa:1")
    assert record["last_seen_turn_id"] == 5  # update 合并保留未改动字段
    assert record["last_request_id"] == "b"
    assert store.ack_last_seen(1, "qa:1", "b", 9) is True
    assert store.get(1, "qa:1")["last_seen_turn_id"] == 9
    assert store.ack_last_seen(1, "qa:1", "stale-request", 10) is False  # 过期 ack 不推进
    assert store.get(1, "qa:1")["last_seen_turn_id"] == 9


def test_client_timeout_raises_llm_error_but_connection_failure_falls_back(monkeypatch):
    import urllib.error

    from lecture_analyzer.llm.harness import broker as broker_mod

    profile = HarnessChannel(name="claude_local", harness="claude-code", model="opus", timeout_s=10)

    # 已连上 Broker 后的读超时：报 LLMError（业务超时），绝不误判为不可达回退
    captured: dict[str, float] = {}

    def fake_read_timeout(req, timeout):
        captured["timeout"] = timeout
        raise TimeoutError("read timed out")

    monkeypatch.setattr(broker_mod.urllib.request, "urlopen", fake_read_timeout)
    client = HarnessBrokerClient("http://127.0.0.1:1", "tok", timeout_s=10)
    with pytest.raises(LLMError, match="响应超时"):
        client.complete(profile, [TextPart("hi")], system=None, schema=None, effort=None, max_tokens=100)
    assert captured["timeout"] == 40  # 客户端超时 = 服务端 timeout_s + 30

    # 连接阶段失败：报 BrokerUnavailable，供调用方回退直连
    def fake_refused(req, timeout):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(broker_mod.urllib.request, "urlopen", fake_refused)
    with pytest.raises(broker_mod.BrokerUnavailable):
        client.complete(profile, [TextPart("hi")], system=None, schema=None, effort=None, max_tokens=100)


def test_agy_workspace_access_default_off_explicit_on(m1_env):
    server = HarnessBrokerServer(m1_env.cfg.data_dir, write_global=False)
    agy = HarnessChannel(name="agy", harness="antigravity", model="gemini-4-neon", vision=True,
                         structured="prompt")
    assert server.workspace_for(agy, {"course_id": m1_env.course_id, "purpose": "qa:1"}) is None
    agy_on = agy.model_copy(update={"workspace_access": True})
    root = server.workspace_for(agy_on, {"course_id": m1_env.course_id, "purpose": "qa:1"})
    assert root is not None and (root / "INDEX.md").is_file()
    assert server.workspace_for(agy_on, {"course_id": m1_env.course_id, "purpose": "extract:1"}) is None


def test_pool_lru_eviction_no_deadlock(tmp_path: Path, monkeypatch):
    _patch_claude_multi_stub(tmp_path, monkeypatch)
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True,
        pool_max_processes=1,
        env={"STUB_STATE_DIR": str(tmp_path / "states")},
    )
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(profile)
        with broker.harness_scope(1, "qa:1"):
            first = provider.generate_structured([TextPart("记住：红色")], _SampleSchema)
        assert first.output == _SampleSchema(ok=True, answer="OK")
        # 满员（上限 1）：第二个会话触发 LRU 回收第一个空闲会话——回归曾经的不可重入锁自锁
        with broker.harness_scope(2, "qa:1"):
            second = provider.generate_structured([TextPart("记住：蓝色")], _SampleSchema)
        assert second.output == _SampleSchema(ok=True, answer="OK")
        claude_keys = [k for k in server._pool._sessions if k[2] == "claude-code"]
        assert len(claude_keys) == 1 and claude_keys[0][0] == 2


def test_pool_idle_timeout_closes_and_resumes(tmp_path: Path, monkeypatch):
    _patch_claude_multi_stub(tmp_path, monkeypatch)
    dump = tmp_path / "args.json"
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True,
        idle_timeout_s=10,
        env={"STUB_STATE_DIR": str(tmp_path / "states"), "STUB_DUMP": str(dump)},
    )
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(profile)
        with broker.harness_scope(7, "qa:1"):
            provider.generate_structured([TextPart("记住：红色")], _SampleSchema)
        key = next(k for k in server._pool._sessions if k[0] == 7)
        server._pool._last_used[key] = time.monotonic() - 60  # 模拟空闲超过 idle_timeout_s
        with broker.harness_scope(7, "qa:1"):
            second = provider.generate_structured([TextPart("我刚才说什么？")], _SampleSchema)
        assert second.output == _SampleSchema(ok=True, answer="红色")  # --resume 恢复了第一轮记忆
        args = json.loads(dump.read_text(encoding="utf-8"))["args"]
        assert "--resume" in args


def test_claude_persistent_stderr_cleared_between_turns(tmp_path: Path, monkeypatch):
    _patch_claude_multi_stub(tmp_path, monkeypatch)
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True,
        env={"STUB_STATE_DIR": str(tmp_path / "states")},
    )
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(profile)
        with broker.harness_scope(7, "qa:1"):
            provider.generate_structured([TextPart("boom 记住：红色")], _SampleSchema)
        with broker.harness_scope(7, "qa:1"):
            provider.generate_structured([TextPart("我刚才说什么？")], _SampleSchema)
        key = next(k for k in server._pool._sessions if k[0] == 7)
        session = server._pool._sessions[key]
        deadline = time.time() + 5
        while time.time() < deadline and "BOOM" in session._stderr.text():
            time.sleep(0.05)
        assert "BOOM" not in session._stderr.text()  # 第二轮只归因本轮错误，不带第一轮 stderr


def test_claude_resume_failure_invalidates_and_recreates(tmp_path: Path, monkeypatch):
    _patch_claude_multi_stub(tmp_path, monkeypatch)
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True,
        env={"STUB_STATE_DIR": str(tmp_path / "states")},
    )
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(profile)
        with broker.harness_scope(7, "qa:1"):
            provider.generate_structured([TextPart("记住：红色")], _SampleSchema)
        first_sid = server._store.get(7, "qa:1")["native_session_id"]
        server._pool.close_all()
        monkeypatch.setenv("STUB_LOST_RESUME", "1")
        try:
            with broker.harness_scope(7, "qa:1"):
                second = provider.generate_structured([TextPart("我刚才说什么？")], _SampleSchema)
        finally:
            monkeypatch.delenv("STUB_LOST_RESUME", raising=False)
        assert second.output == _SampleSchema(ok=True, answer="不知道")  # 会话已丢，重建后无记忆但不死循环
        record = server._store.get(7, "qa:1")
        assert record["status"] == "ready" and record["native_session_id"] != first_sid


def test_transient_error_retried_once_not_multiplied(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("lecture_analyzer.llm.base.RETRY_DELAYS", (0.01,))
    counter = tmp_path / "count.txt"
    stub = """
import os, pathlib, sys
counter = pathlib.Path(os.environ["STUB_COUNT"])
if counter.is_file():
    counter.write_text(counter.read_text("utf-8") + "x", encoding="utf-8")
else:
    counter.write_text("x", encoding="utf-8")
sys.stderr.write("HTTP 503 Service Unavailable\\n")
sys.exit(1)
"""
    _, resolved = _write_py_stub(tmp_path, "fake_transient.py", stub)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "claude-code" else None,
    )
    profile = HarnessChannel(name="claude_local", harness="claude-code", model="opus",
                             max_retries=1,
                             env={"STUB_COUNT": str(counter)})
    with start_temp_broker(tmp_path / "data"):
        with pytest.raises(LLMError, match="重试 1 次仍失败"):
            HarnessProvider(profile).generate_text([TextPart("hi")])
    assert counter.read_text(encoding="utf-8") == "xx"  # 只保留一层重试：1 次调用 + 1 次重试


def test_claude_persistent_prompt_structured_falls_back_to_prompt_injection(tmp_path: Path, monkeypatch):
    stub = """
import json, os, pathlib, sys
args = sys.argv[1:]
session_id = ""
if "--session-id" in args:
    session_id = args[args.index("--session-id") + 1]
if "--resume" in args:
    session_id = args[args.index("--resume") + 1]
dump = os.environ.get("STUB_DUMP")
if dump:
    sys_file = args[args.index("--system-prompt-file") + 1] if "--system-prompt-file" in args else ""
    pathlib.Path(dump).write_text(json.dumps({
        "args": args,
        "system_text": pathlib.Path(sys_file).read_text("utf-8") if sys_file and pathlib.Path(sys_file).is_file() else "",
    }, ensure_ascii=False), encoding="utf-8")
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    text = "".join(b.get("text", "") for b in msg.get("message", {}).get("content", []) if b.get("type") == "text")
    answer = "红色" if "记住" in text else "收到"
    print(json.dumps({"type": "system", "subtype": "init", "tools": [], "session_id": session_id}))
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "stop_reason": "end_turn",
                      "result": json.dumps({"ok": True, "answer": answer}, ensure_ascii=False),
                      "usage": {"input_tokens": 5, "output_tokens": 3}}))
    sys.stdout.flush()
"""
    _, resolved = _write_py_stub(tmp_path, "fake_claude_prompt.py", stub)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "claude-code" else None,
    )
    dump = tmp_path / "args.json"
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="prompt", supports_effort=True, stream_idle_s=5,
        env={"STUB_STATE_DIR": str(tmp_path / "states"), "STUB_DUMP": str(dump)},
    )
    with start_temp_broker(tmp_path / "data"):
        provider = HarnessProvider(profile)
        with broker.harness_scope(7, "qa:1"):
            result = provider.generate_structured([TextPart("记住：红色")], _SampleSchema)
    assert result.output == _SampleSchema(ok=True, answer="红色")
    captured = json.loads(dump.read_text(encoding="utf-8"))
    assert "--json-schema" not in captured["args"]  # structured="prompt" 降级为提示词注入
    assert "JSON Schema" in captured["system_text"]


def test_extract_courseware_sent_once_per_session(tmp_path: Path, monkeypatch):
    """extract 分窗：会话里已发过本讲课件则不再重发；新建/重建会话（映射里没标志）才重发。"""
    from lecture_analyzer.course import CourseSettings
    from lecture_analyzer.llm.harness import broker as broker_mod
    from lecture_analyzer.pipeline import extract as extract_mod

    class FakeCoursewareClient:
        def __init__(self) -> None:
            self.sent: set[int] = set()

        def courseware_sent(self, course_id: int, purpose: str, lecture_id: int) -> bool:
            return lecture_id in self.sent

        def mark_courseware_sent(self, course_id: int, purpose: str, request_id: str, lecture_id: int) -> bool:
            self.sent.add(lecture_id)
            return True

    class FakeProvider:
        def __init__(self, profile: ModelProfile) -> None:
            self.profile = profile
            self.calls: list[list] = []

        def generate_structured(self, parts, schema, *, system=None, effort=None):
            self.calls.append(parts)
            notes = LectureNotes(title="t", outline=[], knowledge_points=[], examples=[], homework=[], signals=[])
            return LLMResult(notes, Usage(), "fake", self.profile)

    profile = HarnessChannel(name="claude_local", harness="claude-code", model="opus", vision=True,
                             structured="json_schema", supports_effort=True)
    provider = FakeProvider(profile)
    client = FakeCoursewareClient()
    tracker = (client, 7, "extract:1", 1)
    monkeypatch.setattr(extract_mod, "_courseware_tracker", lambda p, lid: tracker)
    monkeypatch.setattr(broker_mod, "pop_last_ack",
                        lambda: {"course_id": 7, "purpose": "extract:1", "request_id": "r1"})
    segments = [Segment(0, 1000, "红色")]
    digests = [PageDigest(page_no=1, title="页", content_md="内容", terms=[])]
    settings = CourseSettings(subject="药理学")

    with broker_mod.harness_scope(7, "extract:1"):
        first = extract_lecture(provider, segments, digests, settings, lecture_id=1)
    with broker_mod.harness_scope(7, "extract:1"):
        second = extract_lecture(provider, segments, digests, settings, lecture_id=1)
    assert first.windows == 1 and second.windows == 1
    assert provider.calls[0][0].text.startswith("## 课件")  # 第一窗重发课件
    assert not provider.calls[1][0].text.startswith("## 课件")  # 会话里已有，不再重发
    assert provider.calls[1][0].text.startswith("## 课堂转写")


def test_workspace_safe_reuses_library_safe_name():
    from lecture_analyzer.llm.harness.workspace import _safe

    assert _safe("CON") == "_CON"  # Windows 保留名
    assert _safe("a\x00b") == "a_b"  # 控制字符被过滤
    assert _safe("尾随点.") == "尾随点"  # 末尾点/空格被去掉
    assert _safe("   ") == "未命名"


@pytest.mark.skipif(os.name != "nt", reason="仅 Windows 验证 Win32 BOOL 返回值处理")
def test_assign_harness_child_logs_when_win32_returns_false(monkeypatch, caplog):
    class FakeKernel32:
        def AssignProcessToJobObject(self, handle, proc_handle):
            return 0

    class FakeProc:
        _handle = 123
        pid = 999

        def poll(self):
            return None

    monkeypatch.setattr(job, "_JOBS_HANDLE", 1)
    monkeypatch.setattr(job, "_kernel32", lambda: FakeKernel32())
    with caplog.at_level("WARNING", logger="lecture_analyzer.llm.harness.job"):
        job.assign_harness_child(FakeProc())  # type: ignore[arg-type]
    assert "挂入 Job Object 失败" in caplog.text


def test_agy_persistent_timeout_and_crash_close_proc(tmp_path: Path, monkeypatch):
    _, resolved = _write_py_stub(tmp_path, "fake_agy_multi.py", _AGY_MULTI_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "antigravity" else None,
    )

    def run_mode(mode: str, match: str) -> Path:
        pid_file = tmp_path / f"{mode}.pid"
        profile = HarnessChannel(
            name="agy", harness="antigravity", model="gemini-4-neon", vision=True,
            structured="prompt", supports_effort=True, timeout_s=1.0,
            env={"STUB_STATE_DIR": str(tmp_path / "states"), "STUB_MODE": mode,
                 "STUB_PID_FILE": str(pid_file)},
        )
        with start_temp_broker(tmp_path / "data"):
            provider = HarnessProvider(profile)
            with broker.harness_scope(7, "qa:1"):
                with pytest.raises(LLMError, match=match):
                    provider.generate_structured([TextPart("记住：红色")], _SampleSchema)
        return pid_file

    hang_pid = run_mode("hang", "超时")
    assert hang_pid.is_file()
    deadline = time.time() + 10
    while time.time() < deadline and job.pid_alive(int(hang_pid.read_text(encoding="utf-8"))):
        time.sleep(0.2)
    assert not job.pid_alive(int(hang_pid.read_text(encoding="utf-8")))  # 超时后进程被关闭，无残留

    crash_pid = run_mode("crash", "调用失败|意外退出")
    assert not job.pid_alive(int(crash_pid.read_text(encoding="utf-8")))


_CLAUDE_INTERRUPT_STUB = """
import json, os, pathlib, sys, time

args = sys.argv[1:]
session_id = ""
if "--session-id" in args:
    session_id = args[args.index("--session-id") + 1]
if "--resume" in args:
    session_id = args[args.index("--resume") + 1]
state_dir = pathlib.Path(os.environ["STUB_STATE_DIR"])
state_file = state_dir / f"{session_id}.json"
memory = {}
if "--resume" in args and state_file.is_file():
    memory = json.loads(state_file.read_text("utf-8"))
structured = "--json-schema" in args


def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()


def answer_for(text):
    if "记住" in text:
        memory["fact"] = text.split("记住：", 1)[-1].split("。", 1)[0]
        return "OK"
    if "我刚才说" in text or "动物" in text:
        return memory.get("fact", "不知道")
    return "收到"


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    if msg.get("type") == "control_request" and msg.get("request", {}).get("subtype") == "interrupt":
        log = os.environ.get("STUB_LOG")
        if log:
            with open(log, "a", encoding="utf-8") as handle:
                handle.write("INTERRUPT\\n")
        emit({"type": "control_response", "request_id": msg["request_id"],
              "response": {"subtype": "success"}})
        emit({"type": "result", "subtype": "error_during_execution", "is_error": True,
              "terminal_reason": "aborted_streaming", "result": "",
              "usage": {"input_tokens": 5, "output_tokens": 0}})
        continue
    text = "".join(b.get("text", "") for b in msg.get("message", {}).get("content", []) if b.get("type") == "text")
    log = os.environ.get("STUB_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(text + "\\n")
    if "慢" in text:
        time.sleep(1.0)  # 模拟长任务；interrupt 已排在 stdin 里
        extra = sys.stdin.readline()
        while extra and not extra.strip():
            extra = sys.stdin.readline()
        if log:
            with open(log, "a", encoding="utf-8") as handle:
                handle.write("EXTRA:" + repr(extra) + "\\n")
        if extra.strip():
            ctrl = json.loads(extra)
            if ctrl.get("type") == "control_request":
                emit({"type": "control_response", "request_id": ctrl["request_id"],
                      "response": {"subtype": "success"}})
                emit({"type": "result", "subtype": "error_during_execution", "is_error": True,
                      "terminal_reason": "aborted_streaming", "result": "",
                      "usage": {"input_tokens": 5, "output_tokens": 0}})
                continue
    answer = answer_for(text)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(memory, ensure_ascii=False), encoding="utf-8")
    emit({"type": "system", "subtype": "init", "tools": [], "session_id": session_id})
    if structured:
        emit({"type": "result", "subtype": "success", "is_error": False, "stop_reason": "tool_use",
              "structured_output": {"ok": True, "answer": answer},
              "usage": {"input_tokens": 5, "output_tokens": 3}})
    else:
        emit({"type": "result", "subtype": "success", "is_error": False, "stop_reason": "end_turn",
              "result": answer, "usage": {"input_tokens": 5, "output_tokens": 3}})
"""


def test_cancel_interrupts_inflight_turn_and_keeps_session(tmp_path: Path, monkeypatch):
    """取消联动：Claude 用 control_request interrupt 打断在途 turn，aborted_streaming 不销毁进程，下一轮仍记得。"""
    _, resolved = _write_py_stub(tmp_path, "fake_claude_interrupt.py", _CLAUDE_INTERRUPT_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "claude-code" else None,
    )
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True, stream_idle_s=10,
        env={"STUB_STATE_DIR": str(tmp_path / "states"),
             "STUB_LOG": str(tmp_path / "stub.log")},
    )
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(profile)
        with broker.harness_scope(7, "qa:1"):
            provider.generate_structured([TextPart("记住：红色")], _SampleSchema)

        result_holder: dict[str, Exception] = {}

        def slow_call() -> None:
            try:
                with broker.harness_scope(7, "qa:1"):
                    provider.generate_structured([TextPart("慢 我刚才说什么？")], _SampleSchema)
                    result_holder["done"] = True
            except Exception as exc:  # noqa: BLE001 —— 期望收到取消类错误
                result_holder["exc"] = exc

        thread = threading.Thread(target=slow_call)
        thread.start()
        # 等慢请求真正进入 Broker 的在途登记表，避免取消先于登记
        deadline = time.time() + 5
        while time.time() < deadline:
            with server._pool._inflight_lock:
                inflight = bool(server._pool._scope_requests.get((7, "qa:1")))
            if inflight:
                break
            time.sleep(0.05)
        cancelled = server.cancel_scope(7, "qa:1")
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert cancelled >= 1
        assert isinstance(result_holder.get("exc"), LLMError)
        assert "取消" in str(result_holder["exc"])

        # 进程保持存活且会话未丢：下一轮仍记得第一轮
        with broker.harness_scope(7, "qa:1"):
            third = provider.generate_structured([TextPart("我刚才说什么？")], _SampleSchema)
        assert third.output == _SampleSchema(ok=True, answer="红色")


def test_reset_scope_clears_mapping_and_native_session(tmp_path: Path, monkeypatch):
    _patch_claude_multi_stub(tmp_path, monkeypatch)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-cfg"))
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True,
        env={"STUB_STATE_DIR": str(tmp_path / "states")},
    )
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(profile)
        with broker.harness_scope(7, "qa:1"):
            provider.generate_structured([TextPart("记住：红色")], _SampleSchema)
        assert server._store.get(7, "qa:1") is not None
        client = HarnessBrokerClient(server.url, server.token)
        assert client.reset_scope(7, "qa:1") == 1
        assert server._store.get(7, "qa:1") is None
        assert not any(k[0] == 7 and k[1] == "qa:1" for k in server._pool._sessions)


def test_courseware_client_endpoints(tmp_path: Path):
    with start_temp_broker(tmp_path / "data") as server:
        server._store.put(7, "extract:1", {"course_id": 7, "purpose": "extract:1", "last_request_id": "r1"})
        client = HarnessBrokerClient(server.url, server.token)
        assert client.courseware_sent(7, "extract:1", 1) is False
        assert client.mark_courseware_sent(7, "extract:1", "r1", 1) is True
        assert client.courseware_sent(7, "extract:1", 1) is True
        assert client.mark_courseware_sent(7, "extract:1", "stale", 2) is False


# ---------- 9. 第二次审阅修复回归（A0 + A.1/A.2） ----------


def test_is_session_uuid_strict():
    assert is_session_uuid("550e8400-e29b-41d4-a716-446655440000") is True
    assert is_session_uuid("550E8400-E29B-41D4-A716-446655440000") is True
    for bad in ("", "sid-001", "../..", "--yes", "550e8400-e29b-41d4-a716-44665544000", 123, None):
        assert is_session_uuid(bad) is False


def test_delete_claude_session_validates_and_removes_sibling_dir(tmp_path: Path, monkeypatch):
    from lecture_analyzer.llm.harness import cleanup

    projects = tmp_path / "projects" / "abc"
    sid = "550e8400-e29b-41d4-a716-446655440000"
    (projects / f"{sid}.jsonl").parent.mkdir(parents=True)
    (projects / f"{sid}.jsonl").write_text("{}", encoding="utf-8")
    sibling = projects / sid
    sibling.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert cleanup.delete_claude_session(sid) == 3  # jsonl + 同级 <uuid>/ 目录 + 已空的 project 目录
    assert not (projects / f"{sid}.jsonl").exists() and not sibling.exists() and not projects.exists()
    assert cleanup.delete_claude_session("../..") == 0  # 非 UUID 拒绝


def test_pool_invalid_native_session_id_rebuilds(tmp_path: Path, monkeypatch):
    _patch_claude_multi_stub(tmp_path, monkeypatch)
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True,
        env={"STUB_STATE_DIR": str(tmp_path / "states")},
    )
    with start_temp_broker(tmp_path / "data") as server:
        # 预置一条被篡改的映射：native_session_id 不是 UUID
        server._store.put(7, "qa:1", {
            "course_id": 7, "purpose": "qa:1", "harness_kind": "claude-code",
            "profile_name": "claude_local", "model": "opus", "schema_name": "_SampleSchema",
            "native_session_id": "../..", "status": "ready",
        })
        provider = HarnessProvider(profile)
        with broker.harness_scope(7, "qa:1"):
            result = provider.generate_structured([TextPart("记住：红色")], _SampleSchema)
        assert result.output == _SampleSchema(ok=True, answer="OK")
        record = server._store.get(7, "qa:1")
        assert is_session_uuid(record["native_session_id"])  # 重建后是合法 UUID


def test_reset_scope_epoch_blocks_stale_writeback(tmp_path: Path, monkeypatch):
    import lecture_analyzer.llm.harness.pool as pool_mod

    store = SessionStore(tmp_path)
    pool = HarnessPool(store)
    sid = str(uuid.uuid4())
    store.put(1, "qa:1", {
        "course_id": 1, "purpose": "qa:1", "harness_kind": "claude-code",
        "profile_name": "claude_local", "model": "opus", "schema_name": "",
        "native_session_id": sid, "status": "ready",
    })
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    class FakeProfile:
        harness_kind = "claude-code"
        name = "claude_local"
        model = "opus"
        options: dict = {}

    class FakeProvider:
        profile = FakeProfile()
        _resolved = None

        def _clean_env(self):
            return {}

    class FakeSession:
        def __init__(self, *args, **kwargs) -> None:
            self.ready = True
            self.session_id = str(uuid.uuid4())

        def set_turn_params(self, *args) -> None:
            pass

        def turn(self, request):
            pool.reset_scope(1, "qa:1")  # 模拟 turn 执行期间发生重置
            return HarnessResponse("ok", Usage())

        def cancel(self) -> None:
            pass

        def force_close(self) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr(pool_mod, "ClaudePersistentSession", FakeSession)
    response, ack = pool.complete(
        FakeProvider(),
        HarnessRequest(profile=FakeProfile(), parts=[], system=None, schema=None, effort=None, max_tokens=100),
        {"course_id": 1, "purpose": "qa:1"},
    )
    assert response.text == "ok"
    assert store.get(1, "qa:1") is None  # 重置后旧轮不得回写僵尸映射


def test_pool_reset_course_sessions_drops_unpersisted(tmp_path: Path, monkeypatch):
    _patch_claude_multi_stub(tmp_path, monkeypatch)
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True,
        env={"STUB_STATE_DIR": str(tmp_path / "states")},
    )
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(profile)
        with broker.harness_scope(7, "qa:1"):
            provider.generate_structured([TextPart("记住：红色")], _SampleSchema)
        assert any(k[0] == 7 for k in server._pool._sessions)
        server._pool.reset_course_sessions(7)
        assert not any(k[0] == 7 for k in server._pool._sessions)


def test_discover_broker_env_rechecks_stale_env(tmp_path: Path):
    broker.set_broker_env("http://127.0.0.1:1", "dead-token")
    assert broker.discover_broker_env(tmp_path) is False
    assert broker.client_from_env() is None  # 失效的旧环境变量已被清掉


def test_broker_get_bad_int_returns_400(tmp_path: Path):
    with start_temp_broker(tmp_path / "data") as server:
        req = urllib.request.Request(
            server.url + "/v1/sessions/last_seen?course_id=abc&purpose=x",
            headers={"Authorization": f"Bearer {server.token}"}, method="GET",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req, timeout=5)
        assert exc.value.code == 400


def test_agy_cancel_grace_kills_proc(tmp_path: Path, monkeypatch):
    _, resolved = _write_py_stub(tmp_path, "fake_agy_multi.py", _AGY_MULTI_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "antigravity" else None,
    )
    pid_file = tmp_path / "agy-cancel.pid"
    profile = HarnessChannel(
        name="agy", harness="antigravity", model="gemini-4-neon", vision=True,
        structured="prompt", supports_effort=True, timeout_s=30,
        env={"STUB_STATE_DIR": str(tmp_path / "states"), "STUB_MODE": "hang",
             "STUB_PID_FILE": str(pid_file)},
    )
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(profile)
        holder: dict[str, Exception] = {}

        def slow_call() -> None:
            try:
                with broker.harness_scope(7, "qa:1"):
                    provider.generate_structured([TextPart("记住：红色")], _SampleSchema)
            except Exception as exc:  # noqa: BLE001
                holder["exc"] = exc

        thread = threading.Thread(target=slow_call)
        thread.start()
        deadline = time.time() + 10
        while time.time() < deadline:
            with server._pool._inflight_lock:
                inflight = bool(server._pool._scope_requests.get((7, "qa:1")))
            if inflight:
                break
            time.sleep(0.05)
        assert server.cancel_scope(7, "qa:1") >= 1
        thread.join(timeout=15)
        assert not thread.is_alive()
        assert isinstance(holder.get("exc"), LLMError)
        assert "取消" in str(holder["exc"])
        assert pid_file.is_file()
        pid = int(pid_file.read_text(encoding="utf-8"))
        deadline = time.time() + 10
        while time.time() < deadline and job.pid_alive(pid):
            time.sleep(0.2)
        assert not job.pid_alive(pid)  # session/cancel 5 秒无响应后强杀进程


def test_agy_cancel_is_notification_and_keeps_session_proc(tmp_path: Path, monkeypatch):
    """H-11：session/cancel 以不带 id 的通知发送；已就绪的常驻会话进程保持存活，下一轮还能复用。"""
    _, resolved = _write_py_stub(tmp_path, "fake_agy_multi.py", _AGY_MULTI_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "antigravity" else None,
    )
    pid_file = tmp_path / "agy-cancel.pid"
    profile = HarnessChannel(
        name="agy", harness="antigravity", model="gemini-4-neon", vision=True,
        structured="prompt", supports_effort=True, timeout_s=30,
        env={"STUB_STATE_DIR": str(tmp_path / "states"), "STUB_MODE": "cancelable",
             "STUB_PID_FILE": str(pid_file)},
    )
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(profile)
        # 第一轮先正常完成，让常驻会话进入 ready 状态（取消已就绪会话才保留进程）
        with broker.harness_scope(7, "qa:1"):
            first = provider.generate_structured([TextPart("记住：红色")], _SampleSchema)
        assert first.output == _SampleSchema(ok=True, answer="OK")

        holder: dict[str, Exception] = {}

        def slow_call() -> None:
            try:
                with broker.harness_scope(7, "qa:1"):
                    provider.generate_structured([TextPart("请挂起本轮")], _SampleSchema)
            except Exception as exc:  # noqa: BLE001
                holder["exc"] = exc

        thread = threading.Thread(target=slow_call)
        thread.start()
        deadline = time.time() + 10
        while time.time() < deadline:
            with server._pool._inflight_lock:
                inflight = bool(server._pool._scope_requests.get((7, "qa:1")))
            if inflight and pid_file.is_file():
                break
            time.sleep(0.05)
        assert pid_file.is_file() and server.cancel_scope(7, "qa:1") >= 1
        thread.join(timeout=15)
        assert not thread.is_alive()
        assert isinstance(holder.get("exc"), HarnessCancelled) and "取消" in str(holder["exc"])
        pid = int(pid_file.read_text(encoding="utf-8"))
        assert job.pid_alive(pid)  # 通知被正确收尾，没有走 5 秒宽限强杀进程
        # 同一轮之后不重建进程也能继续问答，且原生会话里的记忆仍在
        with broker.harness_scope(7, "qa:1"):
            third = provider.generate_structured([TextPart("我刚才说什么？")], _SampleSchema)
        assert third.output == _SampleSchema(ok=True, answer="红色")
        assert job.pid_alive(pid)


def test_qa_retrieve_propagates_harness_cancelled(m1_env, monkeypatch):
    from lecture_analyzer.pipeline import qa as qa_mod

    class FakeKP:
        key = 1
        name = "阿司匹林"
        chapter = ""
        aliases: list = []
        appearances: list = []
        norm_names = ["阿司匹林"]

    class FakeScoring:
        def by_key(self):
            return {}

    monkeypatch.setattr(qa_mod, "_scoped_tree", lambda ctx: [FakeKP()])
    monkeypatch.setattr(qa_mod, "score_course", lambda *a, **kw: FakeScoring())
    monkeypatch.setattr(
        qa_mod, "create_provider",
        lambda profile: (_ for _ in ()).throw(HarnessCancelled("请求被取消")),
    )
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        with pytest.raises(HarnessCancelled):
            qa_mod.answer_question(m1_env.cfg, library, course, "阿司匹林的剂量怎么分？", report=lambda _: None)


# ---------- 10. 第 4 轮：interrupt 竞态 + 首轮未完成强杀重建 ----------


def _make_claude_session() -> Any:
    from lecture_analyzer.llm.harness.claude_persistent import ClaudePersistentSession
    from lecture_analyzer.llm.harness.discovery import ResolvedCommand

    resolved = ResolvedCommand(Path(sys.executable), (sys.executable,), is_batch=False)
    profile = HarnessChannel(name="claude_local", harness="claude-code", model="opus", vision=True,
                             structured="json_schema", supports_effort=True, stream_idle_s=5)
    return ClaudePersistentSession(resolved, profile, {}, None, "", "550e8400-e29b-41d4-a716-446655440000")


def _claude_request(profile: HarnessChannel) -> HarnessRequest:
    return HarnessRequest(profile=profile, parts=[TextPart("hi")], system=None, schema=None,
                          effort=None, max_tokens=100)


def test_claude_cancel_before_start_raises_without_starting():
    session = _make_claude_session()
    session.cancel()  # 取消先于 turn：不得起进程，直接取消本轮
    with pytest.raises(HarnessCancelled):
        session.turn(_claude_request(session._profile))
    assert session._proc is None


def test_claude_cancel_writes_interrupt_once_proc_ready():
    session = _make_claude_session()

    class FakeProc:
        def __init__(self) -> None:
            self.stdin = io.BytesIO()

        def poll(self):
            return None

    session._proc = FakeProc()
    session.cancel()  # 进程已就绪：cancel 立即写 control_request
    session._proc.stdin.seek(0)
    data = session._proc.stdin.read().decode("utf-8")
    assert "control_request" in data and '"subtype": "interrupt"' in data


def test_claude_close_proc_not_ready_marks_rebuild_and_cleans(tmp_path: Path, monkeypatch):
    from lecture_analyzer.llm.harness import cleanup

    session = _make_claude_session()
    calls: list[str] = []
    monkeypatch.setattr(cleanup, "delete_claude_session", lambda sid: calls.append(sid) or 0)
    session.ready = False
    session._close_proc()
    assert session._needs_rebuild is True
    assert calls == [session.session_id]


def test_pool_drops_unready_session_on_rebuild(tmp_path: Path, monkeypatch):
    import lecture_analyzer.llm.harness.pool as pool_mod

    store = SessionStore(tmp_path)
    pool = HarnessPool(store)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    class FakeProfile:
        harness_kind = "claude-code"
        name = "claude_local"
        model = "opus"
        options: dict = {}

    class FakeProvider:
        profile = FakeProfile()
        _resolved = None

        def _clean_env(self):
            return {}

    class FakeSession:
        def __init__(self, *args, **kwargs) -> None:
            self.ready = False
            self.session_id = str(uuid.uuid4())
            self._needs_rebuild = True

        def set_turn_params(self, *args) -> None:
            pass

        def turn(self, request):
            raise LLMError("首轮未完成即被强杀")

        def cancel(self) -> None:
            pass

        def force_close(self) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr(pool_mod, "ClaudePersistentSession", FakeSession)
    with pytest.raises(LLMError):
        pool.complete(
            FakeProvider(),
            HarnessRequest(profile=FakeProfile(), parts=[], system=None, schema=None, effort=None,
                           max_tokens=100),
            {"course_id": 1, "purpose": "qa:1"},
        )
    assert store.get(1, "qa:1") is None
    assert not any(k[0] == 1 for k in pool._sessions)


def test_claude_persistent_injects_system_update_on_live_turn(tmp_path: Path, monkeypatch):
    from lecture_analyzer.llm.harness.claude_persistent import ClaudePersistentSession

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude_cfg"))
    log_path = tmp_path / "stdin_log.jsonl"
    stub_body = """
import json, os, sys
sys.stdin.reconfigure(encoding="utf-8")
args = sys.argv[1:]
sid = args[args.index("--session-id") + 1] if "--session-id" in args else args[args.index("--resume") + 1]
log_path = os.environ["STUB_STDIN_LOG"]
def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(msg, ensure_ascii=False) + "\\n")
    if msg.get("type") == "control_request":
        continue
    emit({"type": "system", "subtype": "init", "tools": [], "session_id": sid})
    emit({"type": "result", "subtype": "success", "is_error": False, "stop_reason": "end_turn",
          "result": "OK", "usage": {"input_tokens": 5, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 1, "output_tokens": 2}})
"""
    _, resolved = _write_py_stub(tmp_path, "claude_sys_stub.py", stub_body)
    profile = _claude_profile("text", {"STUB_STDIN_LOG": str(log_path)})
    session = ClaudePersistentSession(
        resolved, profile, env={"STUB_STDIN_LOG": str(log_path)},
        schema=None, schema_json="", session_id=str(uuid.uuid4()), workspace_dir=None,
    )
    try:
        session.set_turn_params("系统V1", None, 100)
        session.turn(HarnessRequest(profile=profile, parts=[TextPart("第一问")], system="系统V1", schema=None, effort=None, max_tokens=100))
        pid1 = session._proc.pid
        session.set_turn_params("系统V2", None, 100)
        session.turn(HarnessRequest(profile=profile, parts=[TextPart("第二问")], system="系统V2", schema=None, effort=None, max_tokens=100))
        pid2 = session._proc.pid
        assert pid1 == pid2
    finally:
        session.close()

    rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 2
    first_texts = "".join(b.get("text", "") for b in rows[0]["message"]["content"] if b.get("type") == "text")
    second_texts = "".join(b.get("text", "") for b in rows[1]["message"]["content"] if b.get("type") == "text")
    assert "<system_instructions_update>" not in first_texts
    assert "<system_instructions_update>" in second_texts and "系统V2" in second_texts


def test_qa_persistent_harness_switches_mutable_rules_per_turn(m1_env, monkeypatch):
    from lecture_analyzer.knowledge import CourseMemory, ResolvedIntegration, ResolvedKP
    from lecture_analyzer.pipeline import qa as qa_module
    from lecture_analyzer.schemas import KnowledgePointNote, LectureNotes

    calls: list[dict[str, Any]] = []

    class RecordingProvider:
        def generate_structured(self, parts, schema, *, system=None, effort=None):
            text = "\n".join(getattr(part, "text", "") for part in parts)
            calls.append({"text": text, "schema": schema, "system": system or ""})
            if schema.__name__ == "QARetrieval":
                out = schema(knowledge_points=[], lectures=[])
            else:
                out = schema(found=True, answer_md="回答内容", supplement_md="")
            return LLMResult(output=out, usage=Usage(input_tokens=10, output_tokens=5), model="opus")

    monkeypatch.setattr(qa_module, "create_provider", lambda _profile: RecordingProvider())
    harness_qa = HarnessChannel(
        name="claude_local",
        harness="claude-code",
        model="opus",
        vision=True,
        structured="json_schema",
        supports_effort=True,
        session_mode="persistent",
        workspace_access=False,
    )
    cfg = m1_env.cfg.model_copy(update={
        "harnesses": {**m1_env.cfg.harnesses, "claude_local": harness_qa},
        "steps": {**m1_env.cfg.steps, "qa": "harness:claude_local"},
    })
    with Library(cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        library.replace_segments(m1_env.lecture_id, [Segment(0, 1000, "阿司匹林药理作用。")])
        library.save_notes(
            m1_env.lecture_id,
            LectureNotes(
                title="量效关系",
                outline=["阿司匹林"],
                knowledge_points=[KnowledgePointNote(name="阿司匹林", summary_md="要点", slide_pages=[], segment_ids=[1], minutes=1.0)],
                examples=[], homework=[], signals=[],
            ),
            "fake", "fake",
        )
        CourseMemory(library).apply(course, m1_env.lecture_id, ResolvedIntegration(
            kps=[ResolvedKP(note_index=1, key=1, is_new=True, name="阿司匹林", chapter="总论", aliases=[], role="first", minutes=1.0)],
            signal_keys=[], references=[],
        ))

    tok = qa_module._QA_THREAD.set(1)
    try:
        with Library(cfg.data_dir / "lecture.db") as library:
            course = library.course_by_id(m1_env.course_id)
            # 第 1 轮：默认风格、关闭引导、允许补充
            qa_module.answer_question(cfg, library, course, "第1问", report=lambda _: None)
            # 第 2 轮：同会话切换为精简 + 仅用课程内容 + 引导思考
            qa_module.answer_question(
                cfg, library, course, "第2问", report=lambda _: None,
                tutor=True, course_only=True, answer_style="concise",
            )
    finally:
        qa_module._QA_THREAD.reset(tok)

    ans_calls = [c for c in calls if c["schema"].__name__ == "QAAnswer"]
    assert len(ans_calls) == 2
    sys1, ask1 = ans_calls[0]["system"], ans_calls[0]["text"]
    sys2, ask2 = ans_calls[1]["system"], ans_calls[1]["text"]
    # 可变规则不锁进持久会话 system，而是随每轮 user 消息下发最新覆盖
    assert qa_module.STYLE_INSTRUCTIONS["concise"] not in sys2
    assert qa_module.COURSE_ONLY_INSTRUCTIONS not in sys2
    assert qa_module.TUTOR_INSTRUCTIONS not in sys2
    assert "引导思考：关闭" in ask1 and "【回答风格：默认】" in ask1
    assert qa_module.STYLE_INSTRUCTIONS["concise"] in ask2
    assert qa_module.COURSE_ONLY_INSTRUCTIONS in ask2
    assert qa_module.TUTOR_INSTRUCTIONS in ask2

    # 原有 API 档案行为不变：样式与规则仍在 system 中
    calls.clear()
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        qa_module.answer_question(
            m1_env.cfg, library, course, "API提问", report=lambda _: None,
            course_only=True, answer_style="concise",
        )
    api_ans = next(c for c in calls if c["schema"].__name__ == "QAAnswer")
    assert qa_module.STYLE_INSTRUCTIONS["concise"] in api_ans["system"]
    assert qa_module.COURSE_ONLY_INSTRUCTIONS in api_ans["system"]


def test_agy_persistent_first_turn_fail_cleans_orphan_and_syncs_effort_on_reuse(tmp_path: Path, monkeypatch):
    from lecture_analyzer.llm.harness import cleanup as cleanup_mod
    from lecture_analyzer.llm.harness import pool as pool_mod

    log_path = tmp_path / "agy_events.jsonl"
    sid_bad = str(uuid.uuid4())
    sid_good = str(uuid.uuid4())
    stub_body = f"""
import json, os, pathlib, sys
sys.stdin.reconfigure(encoding="utf-8")
log_path = pathlib.Path({json.dumps(str(log_path))})
fail_flag = pathlib.Path({json.dumps(str(tmp_path / "fail_first.flag"))})
def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()
sid = ""
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    method = req.get("method")
    rid = req.get("id")
    params = req.get("params") or {{}}
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"method": method, "params": params}}, ensure_ascii=False) + "\\n")
    if method == "initialize":
        emit({{"jsonrpc": "2.0", "id": rid, "result": {{"protocolVersion": 1}}}})
    elif method == "session/new":
        if fail_flag.exists():
            sid = {json.dumps(sid_bad)}
        else:
            sid = {json.dumps(sid_good)}
        emit({{"jsonrpc": "2.0", "id": rid, "result": {{
            "sessionId": sid,
            "configOptions": [
                {{"id": "mode", "currentValue": "default", "options": [{{"value": "default"}}]}},
                {{"id": "model", "currentValue": "gemini-4-neon", "options": [{{"value": "gemini-4-neon"}}]}},
                {{"id": "thought_level", "currentValue": "low", "options": [{{"value": "low"}}, {{"value": "high"}}]}},
            ],
        }}}})
    elif method == "session/set_config_option":
        emit({{"jsonrpc": "2.0", "id": rid, "result": {{}}}})
    elif method == "session/prompt":
        if fail_flag.exists():
            fail_flag.unlink()
            emit({{"jsonrpc": "2.0", "id": rid, "result": {{"stopReason": "refusal", "usage": {{"inputTokens": 3, "outputTokens": 1}}}}}})
            continue
        emit({{"jsonrpc": "2.0", "method": "session/update", "params": {{
            "sessionId": sid, "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "OK"}}}}
        }}}})
        emit({{"jsonrpc": "2.0", "id": rid, "result": {{"stopReason": "end_turn", "usage": {{"inputTokens": 5, "outputTokens": 2}}}}}})
"""
    (tmp_path / "fail_first.flag").write_text("1", encoding="utf-8")
    _, resolved = _write_py_stub(tmp_path, "fake_agy_v051.py", stub_body)
    cleaned: list[str] = []
    monkeypatch.setattr(cleanup_mod, "clean_agy_session", lambda sid: cleaned.append(sid))

    store = SessionStore(tmp_path / "cache")
    pool = HarnessPool(store)
    profile = HarnessChannel(
        name="agy_gemini", harness="antigravity", model="gemini-4-neon", vision=True, structured="prompt",
        supports_effort=True, cleanup_conversation=True,
    )

    class FakeProvider:
        def __init__(self):
            self.profile = profile
            self._resolved = resolved

        def _clean_env(self):
            return {}

    provider = FakeProvider()
    # 1) 首轮拒绝/失败：应设置 _needs_rebuild、清理未完成孤儿会话 id，并清掉池中占位与映射
    with pytest.raises(LLMError):
        pool.complete(
            provider,
            HarnessRequest(profile=profile, parts=[TextPart("第1问")], system=None, schema=None, effort="low", max_tokens=100),
            {"course_id": 1, "purpose": "qa:1"},
        )
    assert cleaned == [sid_bad]
    assert store.get(1, "qa:1") is None
    assert not pool._sessions

    # 2) 重建成功，同进程复用并在第 3 轮动态同步 thought_level=high
    resp2, _ = pool.complete(
        provider,
        HarnessRequest(profile=profile, parts=[TextPart("第2问")], system=None, schema=None, effort="low", max_tokens=100),
        {"course_id": 1, "purpose": "qa:1"},
    )
    assert resp2.text == "OK"
    session_obj = next(iter(pool._sessions.values()))
    pid_first = session_obj._proc.pid
    resp3, _ = pool.complete(
        provider,
        HarnessRequest(profile=profile, parts=[TextPart("第3问")], system=None, schema=None, effort="high", max_tokens=100),
        {"course_id": 1, "purpose": "qa:1"},
    )
    assert resp3.text == "OK"
    assert session_obj._proc.pid == pid_first
    pool.close_all()

    events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    thought_updates = [
        ev["params"] for ev in events
        if ev["method"] == "session/set_config_option" and ev["params"].get("configId") == "thought_level"
    ]
    assert any(p.get("value") == "high" for p in thought_updates)


def test_reset_course_sessions_epoch_and_secondary_broker_reconnect(tmp_path: Path, monkeypatch):
    from lecture_analyzer.llm.harness import pool as pool_mod

    # 1) reset_course_sessions 推进 _scope_epoch，阻塞尚未落盘的首轮即使后返回也不能写回僵尸映射
    store = SessionStore(tmp_path / "cache1")
    pool = HarnessPool(store)
    started = threading.Event()
    proceed = threading.Event()

    class BlockingSession:
        def __init__(self, *args, **kwargs):
            self.ready = False
            self.session_id = str(uuid.uuid4())
            self._needs_rebuild = False

        def set_turn_params(self, *args):
            pass

        def turn(self, req):
            started.set()
            proceed.wait(timeout=5)
            self.ready = True
            return HarnessResponse(text="LATE", usage=Usage(input_tokens=10, output_tokens=5))

        def cancel(self):
            pass

        def force_close(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(pool_mod, "ClaudePersistentSession", BlockingSession)
    prof = HarnessChannel(name="claude_local", harness="claude-code", model="opus")

    class Provider:
        profile = prof
        _resolved = None

        def _clean_env(self):
            return {}

    holder: list[Any] = []

    def worker():
        holder.append(pool.complete(
            Provider(),
            HarnessRequest(profile=prof, parts=[TextPart("hi")], system=None, schema=None, effort=None, max_tokens=100),
            {"course_id": 7, "purpose": "qa:1"},
        ))

    t = threading.Thread(target=worker)
    t.start()
    assert started.wait(timeout=3)
    assert pool.reset_course_sessions(7) == 1
    proceed.set()
    t.join(timeout=5)
    assert len(holder) == 1
    assert store.get(7, "qa:1") is None

    # 2) 非 owner 从属进程环境变量过期时，reset_scope_harness 经 discover_broker_env 重连宿主后再清本地
    data_dir = tmp_path / "sec_data"
    srv = HarnessBrokerServer(data_dir, write_global=True)
    srv.start()
    try:
        broker.clear_current_broker(srv)
        srv._store.put(9, "qa:1", {"native_session_id": str(uuid.uuid4()), "harness_kind": "claude-code"})
        broker.set_broker_env("http://127.0.0.1:1", "dead-token")
        cleaned = broker.reset_scope_harness(data_dir, 9, "qa:1")
        assert cleaned == 1
        assert srv._store.get(9, "qa:1") is None
    finally:
        srv.stop()


def test_broker_observability_endpoints_require_auth_and_redact(tmp_path: Path):
    data_dir = tmp_path / "obs_data"
    srv = HarnessBrokerServer(data_dir, write_global=False)
    srv.start()
    try:
        for path in ("/v1/pool/status", "/v1/sessions/status?course_id=1&purpose=qa:1"):
            req = urllib.request.Request(srv.url + path)
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(req, timeout=5)
            assert exc.value.code == 401

        sid = str(uuid.uuid4())
        srv._store.put(1, "qa:1", {"native_session_id": sid, "turn_count": 3, "last_context_tokens": 4567})
        srv._pool._sessions[(1, "qa:1", "claude-code", "claude_local", "opus", "")] = object()
        srv._pool._sessions[(1, "qa:2", "claude-code", "claude_local", "opus", "")] = object()
        srv._pool._busy.add((1, "qa:1", "claude-code", "claude_local", "opus", ""))

        client = HarnessBrokerClient(srv.url, srv.token)
        pools = client.pool_status()
        assert pools == {"claude-code": {"active": 1, "idle": 1, "total": 2}}
        sess = client.session_status(1, "qa:1")
        assert sess == {"turn_count": 3, "last_context_tokens": 4567}
        raw_pool = json.dumps(pools, ensure_ascii=False)
        raw_sess = json.dumps(sess, ensure_ascii=False)
        assert srv.token not in raw_pool and sid not in raw_sess and str(tmp_path) not in raw_pool + raw_sess
    finally:
        srv._pool._sessions.clear()
        srv._pool._busy.clear()
        srv.stop()



def test_workspace_only_mounted_for_qa_not_extract(m1_env, tmp_path: Path, monkeypatch):
    from lecture_analyzer.course import CourseSettings
    from lecture_analyzer.llm.harness import workspace as ws_mod

    sync_calls = 0
    orig_sync = ws_mod.sync_course_workspace

    def spy_sync(*args, **kwargs):
        nonlocal sync_calls
        sync_calls += 1
        return orig_sync(*args, **kwargs)

    monkeypatch.setattr(ws_mod, "sync_course_workspace", spy_sync)

    server = HarnessBrokerServer(m1_env.cfg.data_dir, write_global=False)
    claude_ws = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True,
        workspace_access=True,
    )
    assert server.workspace_for(claude_ws, {"course_id": m1_env.course_id, "purpose": "extract:1"}) is None
    assert server.workspace_for(claude_ws, {"course_id": m1_env.course_id, "purpose": ""}) is None
    assert sync_calls == 0

    qa_root = server.workspace_for(claude_ws, {"course_id": m1_env.course_id, "purpose": "qa:1"})
    assert qa_root is not None and (qa_root / "INDEX.md").is_file()
    assert sync_calls == 1

    # 端到端验证：extract_lecture 启动 Claude 参数无工作区工具；qa:1 挂载 --restricted 与 Read,Glob,Grep
    _patch_claude_multi_stub(tmp_path, monkeypatch)
    extract_dump = tmp_path / "extract_dump.json"
    qa_dump = tmp_path / "qa_dump.json"
    notes_json = json.dumps({
        "title": "第一讲：导论",
        "outline": ["一、引言"],
        "knowledge_points": [],
        "examples": [],
        "homework": [],
        "signals": [],
    }, ensure_ascii=False)
    with start_temp_broker(m1_env.cfg.data_dir):
        extract_prof = HarnessChannel(
            name="claude_extract", harness="claude-code", model="opus", vision=True,
            structured="json_schema", supports_effort=True,
            workspace_access=True,
            env={
                "STUB_STATE_DIR": str(tmp_path / "states_ex"),
                "STUB_DUMP": str(extract_dump),
                "STUB_STRUCTURED_JSON": notes_json,
            },
        )
        with broker.harness_scope(m1_env.course_id, f"extract:{m1_env.lecture_id}"):
            res = extract_lecture(
                HarnessProvider(extract_prof),
                [Segment(0, 1000, "阿司匹林小剂量抑制血小板聚集。")],
                [],
                CourseSettings(),
                lecture_id=m1_env.lecture_id,
            )
        assert res.output.title == "第一讲：导论"
        ex_args = json.loads(extract_dump.read_text("utf-8"))["args"]
        ex_tools_idx = ex_args.index("--tools")
        assert ex_args[ex_tools_idx + 1] == ""
        assert "--restricted" not in ex_args and "Read,Glob,Grep" not in ex_args

        qa_prof = HarnessChannel(
            name="claude_qa", harness="claude-code", model="opus", vision=True,
            structured="json_schema", supports_effort=True,
            workspace_access=True,
            env={
                "STUB_STATE_DIR": str(tmp_path / "states_qa"),
                "STUB_DUMP": str(qa_dump),
            },
        )
        with broker.harness_scope(m1_env.course_id, "qa:1"):
            qa_res = HarnessProvider(qa_prof).generate_structured([TextPart("问")], _SampleSchema)
        assert qa_res.output == _SampleSchema(ok=True, answer="收到")
        qa_args = json.loads(qa_dump.read_text("utf-8"))["args"]
        qa_tools_idx = qa_args.index("--tools")
        assert qa_args[qa_tools_idx + 1] == "Read,Glob,Grep"
        assert "--restricted" in qa_args


@pytest.mark.parametrize(
    ("session_mode", "purpose", "workspace_access", "sync_ok"),
    [
        (mode, purpose, access, ok)
        for mode in ("stateless", "persistent")
        for purpose in ("qa:1", "extract:1")
        for access in (True, False)
        for ok in (True, False)
    ],
)
def test_workspace_prompt_rule_matrix(
    tmp_path: Path, monkeypatch, session_mode: str, purpose: str, workspace_access: bool, sync_ok: bool
):
    """H-8 验证矩阵：prompt 里有工作区规则，当且仅当工作区真的挂载且 cwd 就是该工作区。"""
    from lecture_analyzer.llm.harness import workspace as ws_mod
    from lecture_analyzer.llm.harness.acp import AGY_SPEC, _build_prompt_blocks
    from lecture_analyzer.llm.harness.acp_persistent import AcpPersistentSession
    from lecture_analyzer.llm.harness.discovery import ResolvedCommand
    from lecture_analyzer.llm.harness.guards import harness_guard

    root = tmp_path / "workspace"
    root.mkdir()

    def fake_sync(data_dir, course_id):
        if not sync_ok:
            raise RuntimeError("工作区同步失败")
        return root

    monkeypatch.setattr(ws_mod, "sync_course_workspace", fake_sync)
    server = HarnessBrokerServer(tmp_path / "data", write_global=False)
    channel = HarnessChannel(
        name="agy", harness="antigravity", model="gemini-4-neon",
        session_mode=session_mode, workspace_access=workspace_access,
    )
    mounted = server.workspace_for(channel, {"course_id": 7, "purpose": purpose})
    resolved = ResolvedCommand(root / "agy.exe", (str(root / "agy.exe"),))
    session = AcpPersistentSession(AGY_SPEC, resolved, channel, {}, "sid", workspace_dir=mounted)
    # 常驻 ACP 驱动按 _has_workspace 选择规则；无状态驱动恒为 False（其 cwd 总是临时目录）
    has_workspace = channel.uses_persistent_session and session._has_workspace()
    request = HarnessRequest(
        profile=channel, parts=[TextPart("hi")], system=None, schema=None, effort=None, max_tokens=100
    )
    blocks = _build_prompt_blocks(request, has_workspace=has_workspace)
    prompt_text = "\n".join(str(block.get("text", "")) for block in blocks if block.get("type") == "text")
    assert (harness_guard("workspace") in prompt_text) is has_workspace
    assert (harness_guard("none") in prompt_text) is (not has_workspace)
    assert (session._cwd() == str(root)) is has_workspace


def test_broker_workspace_sync_failure_strips_workspace_hints(tmp_path: Path, monkeypatch):
    """H-8 竞态：QA 预检成功后 Broker 侧同步失败，传给常驻会话的系统提示与问题里不得残留工作区提示。"""
    _patch_claude_multi_stub(tmp_path, monkeypatch)
    from lecture_analyzer.llm.harness import workspace as ws_mod
    from lecture_analyzer.llm.harness.workspace import (
        WORKSPACE_CANDIDATES_NOTE, WORKSPACE_HINT, wrap_workspace_hint,
    )

    def fail_sync(*args, **kwargs):
        raise RuntimeError("工作区同步失败")

    monkeypatch.setattr(ws_mod, "sync_course_workspace", fail_sync)
    dump = tmp_path / "dump.json"
    stdin_log = tmp_path / "stdin.log"
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="prompt", supports_effort=True, session_mode="persistent", workspace_access=True,
        env={"STUB_STATE_DIR": str(tmp_path / "states"), "STUB_DUMP": str(dump),
             "STUB_STDIN_LOG": str(stdin_log)},
    )
    ask = "学生的问题：阿司匹林" + wrap_workspace_hint(
        WORKSPACE_CANDIDATES_NOTE + "`lectures/01_测试/转写.txt`"
    )
    with start_temp_broker(tmp_path / "data"):
        provider = HarnessProvider(profile)
        with broker.harness_scope(7, "qa:1"):
            result = provider.generate_text([TextPart(ask)], system="BASE系统提示" + wrap_workspace_hint(WORKSPACE_HINT))
        assert result.output == "收到"
    captured = json.loads(dump.read_text(encoding="utf-8"))
    from lecture_analyzer.llm.harness.guards import harness_guard

    assert captured["system_text"].strip() == f"{harness_guard('none')}\n\nBASE系统提示"
    stdin_text = stdin_log.read_text(encoding="utf-8")
    assert WORKSPACE_CANDIDATES_NOTE not in stdin_text
    assert "本会话可在课程工作区中按需查阅资料" not in stdin_text
    assert "阿司匹林" in stdin_text


def test_broker_stateless_path_strips_workspace_hints(tmp_path: Path, monkeypatch):
    """H-8：Broker 无状态路径（未挂载工作区）也要剥离带标记的工作区系统提示和候选文件提示。"""
    _patch_claude_stub(tmp_path, monkeypatch)
    from lecture_analyzer.llm.harness.workspace import (
        WORKSPACE_CANDIDATES_NOTE, WORKSPACE_HINT, wrap_workspace_hint,
    )

    dump = tmp_path / "dump.json"
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="prompt", supports_effort=True, session_mode="stateless", workspace_access=True,
        env={"STUB_MODE": "text", "STUB_DUMP": str(dump)},
    )
    ask = "学生的问题：阿司匹林" + wrap_workspace_hint(WORKSPACE_CANDIDATES_NOTE + "`lectures/01_测试/转写.txt`")
    with start_temp_broker(tmp_path / "data"):
        provider = HarnessProvider(profile)
        with broker.harness_scope(7, "qa:1"):
            result = provider.generate_text(
                [TextPart(ask)], system="BASE无状态提示" + wrap_workspace_hint(WORKSPACE_HINT)
            )
        assert result.output == "MARKER_OK"
    captured = json.loads(dump.read_text(encoding="utf-8"))
    from lecture_analyzer.llm.harness.guards import harness_guard

    assert captured["system_text"].strip() == f"{harness_guard('none')}\n\nBASE无状态提示"
    stdin_text = "\n".join(
        block.get("text", "")
        for block in captured["stdin"]["message"]["content"]
        if block.get("type") == "text"
    )
    assert WORKSPACE_CANDIDATES_NOTE not in stdin_text
    assert "本会话可在课程工作区中按需查阅资料" not in stdin_text
    assert "学生的问题：阿司匹林" in stdin_text


def test_broker_mounted_workspace_unwraps_hints_before_driver(tmp_path: Path, monkeypatch):
    """H-8：工作区真实挂载时，驱动收到的系统提示和问题不含专用标记，但提示内容仍在。"""
    _patch_claude_multi_stub(tmp_path, monkeypatch)
    from lecture_analyzer.llm.harness import workspace as ws_mod
    from lecture_analyzer.llm.harness.workspace import (
        WORKSPACE_CANDIDATES_NOTE, WORKSPACE_HINT, WORKSPACE_HINT_BEGIN, WORKSPACE_HINT_END,
        wrap_workspace_hint,
    )

    ws_root = tmp_path / "workspace"
    ws_root.mkdir()
    monkeypatch.setattr(ws_mod, "sync_course_workspace", lambda data_dir, cid: ws_root)
    dump = tmp_path / "dump.json"
    stdin_log = tmp_path / "stdin.log"
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="prompt", supports_effort=True, session_mode="persistent", workspace_access=True,
        env={"STUB_STATE_DIR": str(tmp_path / "states"), "STUB_DUMP": str(dump),
             "STUB_STDIN_LOG": str(stdin_log)},
    )
    ask = "学生的问题：阿司匹林" + wrap_workspace_hint(
        WORKSPACE_CANDIDATES_NOTE + "`lectures/01_测试/转写.txt`"
    )
    with start_temp_broker(tmp_path / "data"):
        provider = HarnessProvider(profile)
        with broker.harness_scope(7, "qa:1"):
            result = provider.generate_text(
                [TextPart(ask)], system="BASE已挂载系统提示" + wrap_workspace_hint(WORKSPACE_HINT)
            )
        assert result.output == "收到"
    captured = json.loads(dump.read_text(encoding="utf-8"))
    system_text = captured["system_text"]
    assert "BASE已挂载系统提示" in system_text and WORKSPACE_HINT.strip() in system_text
    assert WORKSPACE_HINT_BEGIN not in system_text and WORKSPACE_HINT_END not in system_text
    stdin_text = stdin_log.read_text(encoding="utf-8")
    assert WORKSPACE_CANDIDATES_NOTE in stdin_text and "`lectures/01_测试/转写.txt`" in stdin_text
    assert WORKSPACE_HINT_BEGIN not in stdin_text and WORKSPACE_HINT_END not in stdin_text
    assert "学生的问题：阿司匹林" in stdin_text


def test_claude_persistent_cancel_during_start_before_stdin(tmp_path: Path, monkeypatch):
    from lecture_analyzer.llm.harness import claude_persistent as cp_mod
    from lecture_analyzer.llm.harness.claude_persistent import ClaudePersistentSession

    _, resolved = _write_py_stub(tmp_path, "fake_claude_multi.py", _CLAUDE_MULTI_STUB)
    stdin_log = tmp_path / "stdin.log"
    profile = _claude_persistent_profile(tmp_path / "states")
    env = {
        "STUB_STATE_DIR": str(tmp_path / "states"),
        "STUB_STDIN_LOG": str(stdin_log),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    }
    session = ClaudePersistentSession(resolved, profile, env, None, "", str(uuid.uuid4()))

    orig_popen = cp_mod.popen_command

    def cancel_inside_popen(*args, **kwargs):
        proc = orig_popen(*args, **kwargs)
        # 模拟 _start() 已拉起子进程、尚未赋值 self._proc / 未写 prompt 时取消到达
        session.cancel()
        return proc

    monkeypatch.setattr(cp_mod, "popen_command", cancel_inside_popen)
    started = time.monotonic()
    with pytest.raises(HarnessCancelled):
        session.turn(HarnessRequest(profile=profile, parts=[TextPart("这轮不应写进 stdin")],
                                    system=None, schema=None, effort=None, max_tokens=100))
    elapsed = time.monotonic() - started
    assert elapsed < 2.0  # 绝不落入 5s interrupt 宽限兜底
    assert not stdin_log.exists() or "这轮不应写进 stdin" not in stdin_log.read_text("utf-8")
    assert not stdin_log.exists() or stdin_log.read_text("utf-8") == ""
    assert session._proc is None and session._needs_rebuild is True

    # 下一轮恢复正常 popen_command 后可直接重建并成功对话
    monkeypatch.setattr(cp_mod, "popen_command", orig_popen)
    resp = session.turn(HarnessRequest(profile=profile, parts=[TextPart("记住：蓝色海豚")],
                                       system=None, schema=None, effort=None, max_tokens=100))
    assert resp.text == "OK" and session.ready is True
    session.close()
