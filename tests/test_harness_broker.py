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
from lecture_analyzer.llm.harness import (
    HarnessCancelled,
    HarnessRequest,
    HarnessResponse,
    HarnessSessionLost,
    HarnessTransientError,
    broker,
    is_session_uuid,
    job,
)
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

from .conftest import make_profile
from .test_harness_adapter import _CLAUDE_STUB, _SampleSchema, _write_py_stub


def _courseware_session_fields(profile: HarnessChannel, prefix_hash: str, runtime_fingerprint: str) -> dict[str, str]:
    """课件标记绑定的完整会话身份字段，测试里的会话记录与查询共用同一份。"""
    return {
        "profile_name": profile.name,
        "harness_kind": profile.harness_kind,
        "model": profile.model,
        "fingerprint": runtime_fingerprint,
        "prefix_hash": prefix_hash,
    }


_AGY_MULTI_STUB = """
import json, os, pathlib, sys, time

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
        log_path = os.environ.get("STUB_LOG")
        if log_path:
            with pathlib.Path(log_path).open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"sessionId": sid, "texts": [p.get("text", "") for p in params.get("prompt") or []]}, ensure_ascii=False) + "\\n")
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
                delay = float(os.environ.get("STUB_CANCEL_DELAY_S", "0") or "0")
                if delay > 0:
                    time.sleep(delay)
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

sys_file = args[args.index("--system-prompt-file") + 1] if "--system-prompt-file" in args else ""
system_text = pathlib.Path(sys_file).read_text("utf-8") if sys_file and pathlib.Path(sys_file).is_file() else ""
dump = os.environ.get("STUB_DUMP")
if dump:
    pathlib.Path(dump).write_text(json.dumps({
        "args": args,
        "system_text": system_text,
    }, ensure_ascii=False), encoding="utf-8")
argv_log = os.environ.get("STUB_ARGV_LOG")
if argv_log:
    with pathlib.Path(argv_log).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "args": args,
            "system_text": system_text,
            "max_output": os.environ.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS"),
        }, ensure_ascii=False) + "\\n")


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
    assert captured["timeout"] == 50  # 排队预算 10 + 执行 10 + 30 秒余量

    long_profile = HarnessChannel(name="claude_long", harness="claude-code", model="opus", timeout_s=600)
    client_long = HarnessBrokerClient("http://127.0.0.1:1", "tok", timeout_s=600)
    with pytest.raises(LLMError, match="响应超时"):
        client_long.complete(long_profile, [TextPart("hi")], system=None, schema=None, effort=None, max_tokens=100)
    assert captured["timeout"] == 930  # 排队预算封顶 300 + 执行 600 + 30 秒余量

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
            self.sent: dict[int, str] = {}
            self.queries: list[tuple[int, str, int, str, str]] = []

        def courseware_sent(self, course_id: int, purpose: str, lecture_id: int, prefix_hash: str = "",
                            fingerprint: str = "", **identity: Any) -> bool:
            self.queries.append((course_id, purpose, lecture_id, prefix_hash, fingerprint))
            return self.sent.get(lecture_id) == fingerprint and identity.get("profile_name") == profile.name

        def mark_courseware_sent(self, course_id: int, purpose: str, request_id: str, lecture_id: int,
                                 fingerprint: str = "", **identity: Any) -> bool:
            self.sent[lecture_id] = fingerprint
            return True

    class FakeProvider:
        def __init__(self, profile: ModelProfile) -> None:
            self.profile = profile
            self.calls: list[list] = []

        def generate_structured(self, parts, schema, *, system=None, effort=None, stateless_parts=None):
            self.calls.append(parts)
            notes = LectureNotes(title="t", outline=[], knowledge_points=[], examples=[], homework=[], signals=[])
            return LLMResult(notes, Usage(), "fake", self.profile)

    profile = HarnessChannel(name="claude_local", harness="claude-code", model="opus", vision=True,
                             structured="json_schema", supports_effort=True)
    provider = FakeProvider(profile)
    client = FakeCoursewareClient()
    tracker = extract_mod._CoursewareSession(
        client=client, course_id=7, purpose="extract:1", lecture_id=1,
        prefix_hash="prefix-hash", content_fingerprint="slides-fingerprint",
        runtime_fingerprint="runtime-fingerprint", profile_name=profile.name,
        harness_kind=profile.harness_kind, model=profile.model,
    )
    monkeypatch.setattr(extract_mod, "_courseware_tracker",
                        lambda p, lid, prefix_hash="", fingerprint="": tracker)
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
    assert client.queries[0][3] == "prefix-hash"  # H-6：课件查询带本轮会话前缀哈希
    assert client.queries[0][4] == "slides-fingerprint"  # 内容指纹一致才认为发过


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


@pytest.mark.parametrize("cancel_by", ["job", "scope"])
def test_stateless_broker_cancel_kills_cli_process(tmp_path: Path, monkeypatch, cancel_by: str):
    """Broker 无状态路径也能取消：job 索引与作用域索引都把在途 Event 置位，CLI 子进程被终止。"""
    pid_file = tmp_path / f"stateless-{cancel_by}.pid"
    stub_code = f"""
import os, pathlib, time
pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(60)
"""
    _, resolved = _write_py_stub(tmp_path, f"hang_stateless_{cancel_by}.py", stub_code)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "claude-code" else None,
    )
    profile = HarnessChannel(
        name="claude_stateless", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True, session_mode="stateless",
        timeout_s=30, env={"STUB_PID_FILE": str(pid_file)},
    )
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(profile)
        holder: dict[str, Exception] = {}

        def slow_call() -> None:
            token = broker.set_job_id(42)
            try:
                with broker.harness_scope(7, "qa:1"):
                    provider.generate_structured([TextPart("hi")], _SampleSchema)
            except Exception as exc:  # noqa: BLE001 —— 期望收到取消类错误
                holder["exc"] = exc
            finally:
                broker.JOB_VAR.reset(token)

        thread = threading.Thread(target=slow_call)
        thread.start()
        try:
            deadline = time.time() + 10
            while time.time() < deadline:
                with server._pool._inflight_lock:
                    inflight = bool(server._pool._scope_requests.get((7, "qa:1")))
                if inflight and pid_file.is_file():
                    break
                time.sleep(0.05)
            assert pid_file.is_file()
            pid = int(pid_file.read_text(encoding="utf-8"))
            if cancel_by == "job":
                with server._pool._inflight_lock:
                    assert server._pool._job_requests.get(42)
                cancelled = server._pool.cancel_job(42)
            else:
                cancelled = server.cancel_scope(7, "qa:1")
            thread.join(timeout=5)
            assert not thread.is_alive()
            assert cancelled >= 1
            assert isinstance(holder.get("exc"), LLMError)
            assert "取消" in str(holder["exc"])
            deadline = time.time() + 5
            while time.time() < deadline and job.pid_alive(pid):
                time.sleep(0.1)
            assert not job.pid_alive(pid)
        finally:
            if thread.is_alive():
                server._pool.cancel_job(42)
                server.cancel_scope(7, "qa:1")
                thread.join(timeout=5)


def test_run_ordered_propagates_job_id_and_cancels_broker_cli(tmp_path: Path, monkeypatch):
    """run_ordered 的工作线程继承调用者 job_id；取消整个 job 后，Broker 无状态 CLI 子进程全部结束。"""
    from lecture_analyzer.parallel import run_ordered

    pid_dir = tmp_path / "pids"
    pid_dir.mkdir()
    stub_code = """
import os, pathlib, time
pathlib.Path(os.environ["STUB_PID_DIR"], f"{os.getpid()}.pid").write_text(str(os.getpid()), encoding="utf-8")
time.sleep(60)
"""
    _, resolved = _write_py_stub(tmp_path, "hang_run_ordered.py", stub_code)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "claude-code" else None,
    )
    profile = HarnessChannel(
        name="claude_stateless", harness="claude-code", model="opus", vision=True,
        structured="prompt", session_mode="stateless", timeout_s=30,
        env={"STUB_PID_DIR": str(pid_dir)},
    )
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(profile)
        outcome: dict[str, Any] = {}

        def run() -> None:
            token = broker.set_job_id(42)
            try:
                outcome["result"] = run_ordered(
                    [1, 2], lambda index: provider.generate_text([TextPart(f"slow {index}")]), workers=2
                )
            except BaseException as exc:  # noqa: BLE001 - 测试记录 worker 线程结果
                outcome["exc"] = exc
            finally:
                broker.JOB_VAR.reset(token)

        runner = threading.Thread(target=run)
        runner.start()
        try:
            deadline = time.time() + 10
            while time.time() < deadline:
                with server._pool._inflight_lock:
                    job_requests = set(server._pool._job_requests.get(42, ()))
                if len(job_requests) >= 2 and len(list(pid_dir.glob("*.pid"))) >= 2:
                    break
                time.sleep(0.05)
            with server._pool._inflight_lock:
                assert server._pool._job_requests.get(42), "run_ordered 工作线程没有把 job_id 传到 Broker"
            pids: list[int] = []
            deadline = time.time() + 5
            while time.time() < deadline:
                pids = []
                for path in pid_dir.glob("*.pid"):
                    value = path.read_text(encoding="utf-8").strip()
                    if value:
                        pids.append(int(value))
                if len(pids) == 2:
                    break
                time.sleep(0.05)
            assert len(pids) == 2
            assert server._pool.cancel_job(42) >= 2
            runner.join(timeout=5)
            assert not runner.is_alive()
            assert isinstance(outcome.get("exc"), HarnessCancelled)
            deadline = time.time() + 5
            while time.time() < deadline and any(job.pid_alive(pid) for pid in pids):
                time.sleep(0.1)
            assert not any(job.pid_alive(pid) for pid in pids)
        finally:
            if runner.is_alive():
                server._pool.cancel_job(42)
                runner.join(timeout=5)


def test_slow_stateless_calls_queue_in_single_slot_and_all_succeed(tmp_path: Path, monkeypatch):
    """max_concurrency=1、3 个并发无状态请求：后两个在并发槽排队，最终都成功而不是排队失败。"""
    from concurrent.futures import ThreadPoolExecutor

    timing_dir = tmp_path / "timing"
    timing_dir.mkdir()
    stub_code = """
import json, os, pathlib, time
start = time.perf_counter()
time.sleep(float(os.environ["STUB_SLEEP_S"]))
end = time.perf_counter()
pathlib.Path(os.environ["STUB_TIMING_DIR"], f"{os.getpid()}.txt").write_text(f"{start} {end}", encoding="utf-8")
print(json.dumps({
    "type": "result", "subtype": "success", "is_error": False, "stop_reason": "end_turn",
    "result": "OK", "usage": {"input_tokens": 1, "output_tokens": 1},
}))
"""
    _, resolved = _write_py_stub(tmp_path, "slow_stateless_claude.py", stub_code)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "claude-code" else None,
    )
    profile = HarnessChannel(
        name="claude_slow", harness="claude-code", model="opus", vision=True,
        structured="prompt", session_mode="stateless", max_concurrency=1, timeout_s=2.0,
        env={"STUB_SLEEP_S": "0.45", "STUB_TIMING_DIR": str(timing_dir)},
    )
    with start_temp_broker(tmp_path / "data"):
        provider = HarnessProvider(profile)
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda index: provider.generate_text([TextPart(f"q{index}")]), range(3)))
    assert [result.output for result in results] == ["OK", "OK", "OK"]
    intervals = sorted(
        tuple(float(value) for value in path.read_text(encoding="utf-8").split())
        for path in timing_dir.glob("*.txt")
    )
    assert len(intervals) == 3
    assert all(end - start >= 0.4 for start, end in intervals)
    # 并发槽上限为 1：三个 CLI 的实际执行区间不得重叠，说明后两个确实排队后执行。
    for (_, previous_end), (next_start, _) in zip(intervals, intervals[1:]):
        assert previous_end <= next_start + 0.02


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
        assert client.reset_scope(7, "qa:1") == (1, 0)
        assert server._store.get(7, "qa:1") is None
        assert not any(k[0] == 7 and k[1] == "qa:1" for k in server._pool._sessions)


def test_courseware_client_endpoints(tmp_path: Path):
    identity = {"profile_name": "claude_local", "harness_kind": "claude-code", "model": "opus",
                "runtime_fingerprint": "runtime-1", "prefix_hash": "prefix-1"}
    with start_temp_broker(tmp_path / "data") as server:
        server._store.put(7, "extract:1", {
            "course_id": 7, "purpose": "extract:1", "last_request_id": "r1",
            "profile_name": "claude_local", "harness_kind": "claude-code", "model": "opus",
            "fingerprint": "runtime-1", "prefix_hash": "prefix-1",
        })
        client = HarnessBrokerClient(server.url, server.token)
        assert client.courseware_sent(7, "extract:1", 1, **identity) is False
        assert client.mark_courseware_sent(7, "extract:1", "r1", 1, "fp1", **identity) is True
        assert client.courseware_sent(7, "extract:1", 1, fingerprint="fp1", **identity) is True
        assert client.courseware_sent(7, "extract:1", 1, fingerprint="fp2", **identity) is False  # 课件内容变了
        # 任一完整会话身份字段不一致都不能复用旧标记
        for key, value in {
            "profile_name": "other", "harness_kind": "antigravity", "model": "sonnet",
            "runtime_fingerprint": "runtime-2", "prefix_hash": "prefix-2",
        }.items():
            assert client.courseware_sent(
                7, "extract:1", 1, fingerprint="fp1", **{**identity, key: value}
            ) is False
            assert client.mark_courseware_sent(
                7, "extract:1", "r1", 2, "fp1", **{**identity, key: value}
            ) is False
        assert client.mark_courseware_sent(7, "extract:1", "stale", 2, "fp2", **identity) is False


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


def test_reset_scope_busy_returns_busy_and_changes_nothing(tmp_path: Path, monkeypatch):
    """作用域忙时重置：返回忙、不推进纪元、不删映射；在途轮结束后映射保留，下一轮正常。"""
    import lecture_analyzer.llm.harness.pool as pool_mod
    from lecture_analyzer.llm.harness import cleanup

    monkeypatch.setattr(pool_mod, "_SCOPE_RESET_TIMEOUT_S", 0.05)
    monkeypatch.setattr(cleanup, "clean_native_session", lambda kind, sid: None)
    store = SessionStore(tmp_path / "cache")
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", structured="json_schema",
        workspace_access=False,
    )
    old_sid = str(uuid.uuid4())
    store.put(3, "qa:1", _pool_record(profile, sid=old_sid, system="S"))
    pool = HarnessPool(store)
    started = threading.Event()
    release = threading.Event()
    turns = {"count": 0}

    def turn_fn(session, request):
        turns["count"] += 1
        if turns["count"] == 1:
            started.set()
            assert release.wait(timeout=5)
        session.ready = True
        return HarnessResponse("ok", Usage())

    _install_fake_persistent_sessions(monkeypatch, pool_mod, turn_fn=turn_fn)
    turn_result: dict[str, Any] = {}

    def run_turn() -> None:
        turn_result["response"] = pool.complete(
            _persistent_provider(profile), _persistent_request(profile), {"course_id": 3, "purpose": "qa:1"},
        )

    turn_thread = threading.Thread(target=run_turn)
    turn_thread.start()
    assert started.wait(timeout=5)  # 本轮持作用域锁停在 turn 中

    reset_result: dict[str, Any] = {}
    reset_thread = threading.Thread(
        target=lambda: reset_result.setdefault("result", pool.reset_scope(3, "qa:1"))
    )
    reset_thread.start()
    reset_thread.join(timeout=5)
    assert not reset_thread.is_alive()
    assert reset_result["result"] == (0, 1)  # 等不到作用域锁：记为忙碌未重置
    busy_record = store.get(3, "qa:1")
    assert busy_record is not None
    assert busy_record["native_session_id"] == old_sid
    assert busy_record["turn_count"] == 5 and busy_record["last_seen_turn_id"] == 42
    assert store.scope_epoch(3, "qa:1") == 0  # 不推进纪元
    assert not pool._scope_reset_intents and not hasattr(pool, "_pending_scope_resets")

    release.set()
    turn_thread.join(timeout=5)
    assert not turn_thread.is_alive() and "response" in turn_result
    after = store.get(3, "qa:1")
    assert after is not None and after["scope_epoch"] == 0 and after["last_seen_turn_id"] == 42

    # 下一轮正常执行，不需要重建会话
    next_response, _ack = pool.complete(
        _persistent_provider(profile), _persistent_request(profile), {"course_id": 3, "purpose": "qa:1"},
    )
    assert next_response.text == "ok"
    final = store.get(3, "qa:1")
    assert final is not None and final["turn_count"] == 7
    assert (3, "qa:1") not in pool._scope_locks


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
        assert server._pool.reset_course_sessions(7) == (1, 0)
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


def test_stateless_acp_cancel_returns_immediately_and_kills_proc(tmp_path: Path, monkeypatch):
    """无状态 ACP 不发 session/cancel：取消后不等 5 秒宽限，立即抛 HarnessCancelled 并结束子进程。"""
    _, resolved = _write_py_stub(tmp_path, "fake_agy_stateless.py", _AGY_MULTI_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "antigravity" else None,
    )
    pid_file = tmp_path / "agy-stateless-cancel.pid"
    profile = HarnessChannel(
        name="agy_stateless", harness="antigravity", model="gemini-4-neon", vision=True,
        structured="prompt", supports_effort=True, session_mode="stateless", timeout_s=30,
        env={"STUB_STATE_DIR": str(tmp_path / "states"), "STUB_MODE": "hang",
             "STUB_PID_FILE": str(pid_file)},
    )
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(profile)
        holder: dict[str, Exception] = {}

        def slow_call() -> None:
            token = broker.set_job_id(43)
            try:
                provider.generate_structured([TextPart("记住：红色")], _SampleSchema)
            except Exception as exc:  # noqa: BLE001 - 期望收到取消类错误
                holder["exc"] = exc
            finally:
                broker.JOB_VAR.reset(token)

        thread = threading.Thread(target=slow_call)
        thread.start()
        deadline = time.time() + 10
        while time.time() < deadline:
            with server._pool._inflight_lock:
                inflight = bool(server._pool._job_requests.get(43))
            if inflight and pid_file.is_file():
                break
            time.sleep(0.05)
        assert pid_file.is_file()
        pid = int(pid_file.read_text(encoding="utf-8"))
        started = time.monotonic()
        assert server._pool.cancel_job(43) >= 1
        thread.join(timeout=3)
        elapsed = time.monotonic() - started
        assert not thread.is_alive()
        assert elapsed < 3
        assert isinstance(holder.get("exc"), HarnessCancelled) and "取消" in str(holder["exc"])
        deadline = time.time() + 5
        while time.time() < deadline and job.pid_alive(pid):
            time.sleep(0.1)
        assert not job.pid_alive(pid)


def test_persistent_acp_cancel_during_initialize_does_not_send_prompt(tmp_path: Path, monkeypatch):
    """常驻 ACP 在 initialize 握手期间取消：立即终止本轮，不发送 session/prompt，也不写成功映射。"""
    marker = tmp_path / "handshake.ready"
    method_log = tmp_path / "handshake.methods"
    stub = f"""
import json, os, pathlib, sys

marker = pathlib.Path({str(marker)!r})
method_log = pathlib.Path({str(method_log)!r})
for line in sys.stdin:
    if not line.strip():
        continue
    msg = json.loads(line)
    method = str(msg.get("method") or "")
    with method_log.open("a", encoding="utf-8") as fh:
        fh.write(method + "\\n")
    if method == "initialize":
        marker.write_text(str(os.getpid()), encoding="utf-8")
    # 故意不回应握手 RPC；开始取消后主线程关闭 stdin，本轮 stub 退出。
"""
    _, resolved = _write_py_stub(tmp_path, "fake_agy_handshake_hang.py", stub)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "antigravity" else None,
    )
    profile = HarnessChannel(
        name="agy_handshake", harness="antigravity", model="gemini-4-neon", vision=True,
        structured="prompt", supports_effort=True, session_mode="persistent", timeout_s=30,
    )
    holder: dict[str, Exception] = {}
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(profile)

        def run() -> None:
            try:
                with broker.harness_scope(7, "qa:1"):
                    provider.generate_structured([TextPart("hi")], _SampleSchema, system="只返回 JSON")
            except Exception as exc:  # noqa: BLE001 - 期望 HarnessCancelled
                holder["exc"] = exc

        thread = threading.Thread(target=run)
        thread.start()
        try:
            deadline = time.time() + 10
            while time.time() < deadline and not marker.is_file():
                time.sleep(0.05)
            assert marker.is_file(), "initialize 没有发出"
            assert server.cancel_scope(7, "qa:1") >= 1
            thread.join(timeout=5)
            assert not thread.is_alive()
            assert isinstance(holder.get("exc"), HarnessCancelled)
            methods = method_log.read_text(encoding="utf-8").splitlines()
            assert "initialize" in methods
            assert "session/prompt" not in methods
            assert server._store.get(7, "qa:1") is None
        finally:
            if thread.is_alive():
                server.cancel_scope(7, "qa:1")
                thread.join(timeout=5)


def test_agy_persistent_session_refreshes_timeout_and_idle_on_reuse(tmp_path: Path, monkeypatch):
    """复用常驻 ACP 会话时每轮按当前档案刷新 timeout_s/stream_idle_s，缩短和延长都生效。"""
    _, resolved = _write_py_stub(tmp_path, "fake_agy_multi_timeout.py", _AGY_MULTI_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "antigravity" else None,
    )
    base = _agy_persistent_profile(tmp_path / "states")
    with start_temp_broker(tmp_path / "data") as server:
        session_obj = None
        pid_first = None
        for timeout_s, idle_s in ((6.0, 5.0), (1.0, 0.8), (10.0, 9.0)):
            profile = base.model_copy(update={
                "timeout_s": timeout_s, "stream_idle_override": idle_s,
            })
            with broker.harness_scope(7, "qa:1"):
                result = HarnessProvider(profile).generate_structured(
                    [TextPart("hi")], _SampleSchema, system="只返回 JSON"
                )
            assert result.output.ok is True
            session_obj = next(iter(server._pool._sessions.values()))
            if pid_first is None:
                pid_first = session_obj._proc.pid
            assert session_obj._proc.pid == pid_first
            assert session_obj._profile.timeout_s == timeout_s
            assert session_obj._profile.stream_idle_s == idle_s
            assert session_obj._client.timeout_s == timeout_s
            assert session_obj._client.idle_s == idle_s


def test_persistent_acp_cancel_after_begin_turn_before_turn_does_not_send_prompt(
    tmp_path: Path, monkeypatch
):
    """窗口 A：begin_turn() 之后、turn() 之前取消，请求事件不能被 turn() 清掉。"""
    from lecture_analyzer.llm.harness.acp_persistent import AcpPersistentSession

    _, resolved = _write_py_stub(tmp_path, "fake_agy_window_a.py", _AGY_MULTI_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "antigravity" else None,
    )
    log_path = tmp_path / "window_a_prompts.jsonl"
    base = _agy_persistent_profile(tmp_path / "states")
    profile = base.model_copy(update={"env": {**base.env, "STUB_LOG": str(log_path)}})
    entered = threading.Event()
    release = threading.Event()
    original_turn = AcpPersistentSession.turn

    def delayed_turn(self, request):
        entered.set()
        assert release.wait(5)
        return original_turn(self, request)

    monkeypatch.setattr(AcpPersistentSession, "turn", delayed_turn)
    holder: dict[str, Exception] = {}
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(profile)

        def run() -> None:
            try:
                with broker.harness_scope(8, "qa:1"):
                    provider.generate_structured([TextPart("hi")], _SampleSchema, system="只返回 JSON")
            except Exception as exc:  # noqa: BLE001
                holder["exc"] = exc

        thread = threading.Thread(target=run)
        thread.start()
        try:
            assert entered.wait(10)
            assert server.cancel_scope(8, "qa:1") >= 1
            release.set()
            thread.join(timeout=5)
            assert not thread.is_alive()
            assert isinstance(holder.get("exc"), HarnessCancelled)
            assert not log_path.exists() or log_path.stat().st_size == 0  # 专属日志只记录收到的 prompt
            assert server._store.get(8, "qa:1") is None
        finally:
            release.set()
            if thread.is_alive():
                server.cancel_scope(8, "qa:1")
                thread.join(timeout=5)


def test_persistent_acp_cancel_after_precheck_before_send_lock_does_not_send_prompt(
    tmp_path: Path, monkeypatch
):
    """窗口 B：call() 检查取消后、真正拿发送锁前取消，锁内复查必须阻止写入 prompt。"""
    from lecture_analyzer.llm.harness.acp import _AcpClient

    _, resolved = _write_py_stub(tmp_path, "fake_agy_window_b.py", _AGY_MULTI_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "antigravity" else None,
    )
    log_path = tmp_path / "window_b_prompts.jsonl"
    base = _agy_persistent_profile(tmp_path / "states")
    profile = base.model_copy(update={"env": {**base.env, "STUB_LOG": str(log_path)}})
    entered = threading.Event()
    release = threading.Event()
    original_send = _AcpClient.send

    def send_barrier(self, payload, **kwargs):
        if payload.get("method") == "session/prompt":
            entered.set()
            assert release.wait(5)
        return original_send(self, payload, **kwargs)

    monkeypatch.setattr(_AcpClient, "send", send_barrier)
    holder: dict[str, Exception] = {}
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(profile)

        def run() -> None:
            try:
                with broker.harness_scope(8, "qa:1"):
                    provider.generate_structured([TextPart("hi")], _SampleSchema, system="只返回 JSON")
            except Exception as exc:  # noqa: BLE001
                holder["exc"] = exc

        thread = threading.Thread(target=run)
        thread.start()
        try:
            assert entered.wait(10)
            assert server.cancel_scope(8, "qa:1") >= 1
            release.set()
            thread.join(timeout=5)
            assert not thread.is_alive()
            assert isinstance(holder.get("exc"), HarnessCancelled)
            assert not log_path.exists() or log_path.stat().st_size == 0  # 专属日志只记录收到的 prompt
            assert server._store.get(8, "qa:1") is None
        finally:
            release.set()
            if thread.is_alive():
                server.cancel_scope(8, "qa:1")
                thread.join(timeout=5)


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
        deadline = time.time() + 30
        while time.time() < deadline:
            with server._pool._inflight_lock:
                inflight = bool(server._pool._scope_requests.get((7, "qa:1")))
            # 等 session/prompt 已真正发出再取消，验证的是已发 prompt 的 5 秒宽限路径。
            if inflight and pid_file.is_file():
                break
            time.sleep(0.05)
        assert pid_file.is_file()
        assert server.cancel_scope(7, "qa:1") >= 1
        # 正常约 10 秒：等回应 5 秒，关掉输入后再等 5 秒，然后强杀。上限只防卡死，留足余量，
        # 但连同下面的 10 秒要短于假程序自己睡醒的 60 秒，这样进程没了只能是被强杀的。
        thread.join(timeout=45)
        assert not thread.is_alive()
        assert isinstance(holder.get("exc"), HarnessCancelled) and "取消" in str(holder["exc"])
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


def test_agy_cancel_grace_waits_for_delayed_cancel_response_and_keeps_session(tmp_path: Path, monkeypatch):
    """取消后 stub 约 1 秒才返回 stopReason=cancelled：5 秒宽限期必须覆盖等待并保留可复用进程。"""
    _, resolved = _write_py_stub(tmp_path, "fake_agy_multi.py", _AGY_MULTI_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "antigravity" else None,
    )
    pid_file = tmp_path / "agy-delayed-cancel.pid"
    base = _agy_persistent_profile(tmp_path / "states")
    profile = base.model_copy(update={"env": {
        **base.env,
        "STUB_MODE": "cancelable",
        "STUB_PID_FILE": str(pid_file),
        "STUB_CANCEL_DELAY_S": "1.0",
    }})
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(profile)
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
        assert pid_file.is_file()
        started = time.monotonic()
        assert server.cancel_scope(7, "qa:1") >= 1
        thread.join(timeout=5)
        elapsed = time.monotonic() - started
        assert not thread.is_alive()
        assert elapsed >= 0.7  # 确实等到延迟取消响应，而不是 0 秒宽限立即强杀
        assert isinstance(holder.get("exc"), HarnessCancelled)
        pid = int(pid_file.read_text(encoding="utf-8"))
        assert job.pid_alive(pid)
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

        def runtime_fingerprint(self, resolved_command=None) -> str:
            return "fake-fingerprint"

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


def test_claude_persistent_never_injects_system_update_on_live_turn(tmp_path: Path, monkeypatch):
    """H-6/D1：同一原生会话里 system 不再变化（变化由池新建会话处理），不再往 user 消息插更新块。"""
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
    # D1：不再把 system 更新伪装成 user 消息；池会因前缀哈希变化新建原生会话
    assert "<system_instructions_update>" not in second_texts
    assert "系统V2" not in second_texts and "第二问" in second_texts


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
            proceed.wait(timeout=2)
            self.ready = True
            return HarnessResponse(text="LATE", usage=Usage(input_tokens=10, output_tokens=5))

        def cancel(self):
            proceed.set()  # 重置先取消在途轮次，本轮结束后作用域锁才能交给重置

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
    assert pool.reset_course_sessions(7) == (1, 0)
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
        assert cleaned == (1, 0)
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

# ---------- 阶段二：H-5/H-6/C-12 会话身份与上下文一致性 ----------

def test_session_prefix_hash_inputs():
    import hashlib
    from lecture_analyzer.llm.harness.guards import (
        harness_guard, schema_content_hash, session_prefix_hash,
    )

    class A(BaseModel):
        answer: str

    class B(BaseModel):
        answer: str
        extra: int = 0

    # 规范序列化：按键排序的 JSON Schema 取 sha256
    expected_hash = hashlib.sha256(json.dumps(
        A.model_json_schema(), ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8", "surrogatepass")).hexdigest()
    assert schema_content_hash(A) == expected_hash
    assert schema_content_hash(A) != schema_content_hash(B)  # 同名 schema 加字段后不同
    base = session_prefix_hash("系统", A, False)
    assert len(base) == 16
    assert base == session_prefix_hash("  系统  ", A, False)  # 课程 system 去首尾空白
    assert base != session_prefix_hash("系统二", A, False)
    assert base != session_prefix_hash("系统", A, True)  # 实际工作区模式
    assert base != session_prefix_hash("系统", B, False)
    expected = hashlib.sha256(json.dumps(
        [harness_guard("none"), False, schema_content_hash(A), "系统"],
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8", "surrogatepass")).hexdigest()[:16]
    assert base == expected  # guard 用会话级模式，不含 StructuredOutput 放行句


def test_agy_persistent_prefix_only_once_then_reminder_even_after_resume(tmp_path: Path, monkeypatch):
    from lecture_analyzer.llm.harness import cleanup
    from lecture_analyzer.llm.harness.guards import harness_guard, turn_reminder

    _, resolved = _write_py_stub(tmp_path, "fake_agy_prefix.py", _AGY_MULTI_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "antigravity" else None,
    )
    cleaned: list[tuple[str, str]] = []
    monkeypatch.setattr(cleanup, "clean_native_session", lambda kind, sid: cleaned.append((kind, sid)))
    log = tmp_path / "agy_log.jsonl"
    profile = _agy_persistent_profile(tmp_path / "states")
    profile = profile.model_copy(update={"env": {**profile.env, "STUB_LOG": str(log)}})
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(profile)
        with broker.harness_scope(7, "qa:1"):
            provider.generate_text([TextPart("第一问")], system="课程系统A")
            provider.generate_text([TextPart("第二问")], system="课程系统A")
        server._pool.close_all()
        with broker.harness_scope(7, "qa:1"):
            provider.generate_text([TextPart("第三问")], system="课程系统A")
        # 修改 system：前缀哈希变化 → 新建原生会话，首块重新发完整初始化规则块
        server._pool.close_all()
        with broker.harness_scope(7, "qa:1"):
            provider.generate_text([TextPart("第四问")], system="课程系统B")
    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(entries) == 4
    first_text, second_text, third_text, fourth_text = ("\n".join(entry["texts"]) for entry in entries)
    assert "<system_instructions>" in first_text and "课程系统A" in first_text
    assert harness_guard("none") in first_text
    for text in (second_text, third_text):
        assert "<system_instructions>" not in text and "课程系统A" not in text
        assert harness_guard("none") not in text
        assert turn_reminder("none") in text  # 已就绪（含 resume 恢复后）只发一行提醒
    assert "<system_instructions>" in fourth_text and "课程系统B" in fourth_text
    assert harness_guard("none") in fourth_text and turn_reminder("none") not in fourth_text
    assert cleaned and cleaned[-1][0] == "antigravity"


def test_claude_persistent_prefix_change_rebuilds_and_same_prefix_resumes(tmp_path: Path, monkeypatch):
    from lecture_analyzer.llm.harness import cleanup

    _patch_claude_multi_stub(tmp_path, monkeypatch)
    argv_log = tmp_path / "argv.jsonl"
    stdin_log = tmp_path / "stdin.jsonl"
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True,
        env={"STUB_STATE_DIR": str(tmp_path / "states"), "STUB_ARGV_LOG": str(argv_log),
             "STUB_STDIN_LOG": str(stdin_log)},
    )
    cleaned: list[str] = []
    monkeypatch.setattr(cleanup, "delete_claude_session", lambda sid: cleaned.append(sid))
    with start_temp_broker(tmp_path / "data") as server:
        provider = HarnessProvider(profile)
        with broker.harness_scope(7, "qa:1"):
            first = provider.generate_structured([TextPart("记住：红色")], _SampleSchema, system="系统一")
        assert first.output == _SampleSchema(ok=True, answer="OK")
        sid1 = server._store.get(7, "qa:1")["native_session_id"]
        # 杀进程后 system 不变：走 --resume，不新建原生会话
        server._pool.close_all()
        with broker.harness_scope(7, "qa:1"):
            second = provider.generate_structured([TextPart("我刚才说什么？")], _SampleSchema, system="系统一")
        assert second.output == _SampleSchema(ok=True, answer="红色")
        assert server._store.get(7, "qa:1")["native_session_id"] == sid1
        # 再杀进程并修改 system：前缀哈希变化 → 新原生会话，旧原生会话被清理
        server._pool.close_all()
        with broker.harness_scope(7, "qa:1"):
            provider.generate_structured([TextPart("我刚才说什么？")], _SampleSchema, system="系统二")
        rec3 = server._store.get(7, "qa:1")
        assert rec3["native_session_id"] != sid1
        assert sid1 in cleaned
    starts = [json.loads(line) for line in argv_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(starts) == 3
    args1, args2, args3 = (item["args"] for item in starts)
    assert "--session-id" in args1 and "--resume" not in args1
    assert "--resume" in args2 and sid1 in args2
    assert "--session-id" in args3 and "--resume" not in args3
    assert "系统二" in starts[2]["system_text"] and "系统一" not in starts[2]["system_text"]
    assert "<system_instructions_update>" not in stdin_log.read_text(encoding="utf-8")


def test_claude_persistent_effort_or_output_limit_restarts_with_resume(tmp_path: Path, monkeypatch):
    from lecture_analyzer.llm.harness.claude_persistent import ClaudePersistentSession
    from lecture_analyzer.llm.harness.process import build_clean_env

    _, resolved = _write_py_stub(tmp_path, "fake_claude_effort.py", _CLAUDE_MULTI_STUB)
    argv_log = tmp_path / "argv.jsonl"
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True,
        env={"STUB_STATE_DIR": str(tmp_path / "states"), "STUB_ARGV_LOG": str(argv_log)},
    )
    # 与生产路径 HarnessPool 一致，用 build_clean_env 补齐 UTF-8 与基础系统环境，避免英文 Windows(cp1252) 乱码崩溃
    env = build_clean_env(extra_env=profile.env)
    session = ClaudePersistentSession(
        resolved, profile, env, _SampleSchema,
        json.dumps(_SampleSchema.model_json_schema(), ensure_ascii=False), str(uuid.uuid4()),
    )

    def turn(effort: str, max_tokens: int, text: str) -> HarnessResponse:
        session.set_turn_params("系统", effort, max_tokens)
        return session.turn(HarnessRequest(profile=profile, parts=[TextPart(text)], system="系统",
                                           schema=_SampleSchema, effort=effort, max_tokens=max_tokens))

    try:
        first = turn("low", 100, "记住：红色")
        assert json.loads(first.text)["answer"] == "OK"
        pid1 = session._proc.pid
        turn("low", 100, "第一问")  # 参数没变：同进程续跑
        assert session._proc.pid == pid1
        recalled = turn("high", 100, "我刚才说什么？")  # effort 变化：关闭后用 --resume 重启
        assert json.loads(recalled.text)["answer"] == "红色"
        pid2 = session._proc.pid
        assert pid2 != pid1 and session.ready is True
        turn("high", 200, "第二问")  # 输出上限变化：同样重启
        assert session._proc.pid != pid2
    finally:
        session.close()
    starts = [json.loads(line) for line in argv_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(starts) == 3
    sid = starts[0]["args"][starts[0]["args"].index("--session-id") + 1]
    for item in starts[1:]:
        assert "--resume" in item["args"] and sid in item["args"]
    assert starts[1]["args"][starts[1]["args"].index("--effort") + 1] == "high"
    assert starts[2]["max_output"] == "200"
    assert starts[0]["max_output"] == "100"


def test_pool_key_uses_schema_content_and_runtime_fingerprint(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    import lecture_analyzer.llm.harness.pool as pool_mod
    from lecture_analyzer.llm.harness import cleanup
    from lecture_analyzer.llm.harness.guards import schema_content_hash, session_prefix_hash

    class A(BaseModel):
        answer: str

    class B(BaseModel):
        answer: str
        extra: int = 0

    store = SessionStore(tmp_path / "cache")
    pool = HarnessPool(store)
    created: list[Any] = []
    monkeypatch.setattr(cleanup, "clean_native_session", lambda kind, sid: None)

    class FakeSession:
        def __init__(self, *args, **kwargs) -> None:
            self.ready = False
            self.session_id = str(uuid.uuid4())
            self._needs_rebuild = False
            self.closed = 0
            created.append(self)

        def set_turn_params(self, *args) -> None:
            pass

        def turn(self, request):
            self.ready = True
            return HarnessResponse("ok", Usage())

        def cancel(self) -> None:
            pass

        def force_close(self) -> None:
            pass

        def close(self) -> None:
            self.closed += 1

    monkeypatch.setattr(pool_mod, "ClaudePersistentSession", FakeSession)
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", structured="json_schema",
        env={"SECRET_TOKEN": "s3cr3t-value"},
    )
    provider = SimpleNamespace(profile=profile, _resolved=None, _clean_env=lambda: {})

    def call(prof, schema, system: str = "S"):
        provider.profile = prof
        return pool.complete(
            provider,
            HarnessRequest(profile=prof, parts=[TextPart("hi")], system=system, schema=schema,
                           effort=None, max_tokens=100),
            {"course_id": 3, "purpose": "qa:1"},
        )

    call(profile, A)
    rec1 = store.get(3, "qa:1")
    assert rec1["schema_hash"] == schema_content_hash(A)
    assert rec1["fingerprint"] == profile.runtime_fingerprint(None)
    assert rec1["prefix_hash"] == session_prefix_hash("S", A, False)
    first_session = created[0]
    # 只改调度字段 max_concurrency：会话复用，不重建
    call(profile.model_copy(update={"max_concurrency": 9}), A)
    assert len(created) == 1 and store.get(3, "qa:1")["fingerprint"] == rec1["fingerprint"]
    # 同名 schema 加字段：池键不同、新会话、映射替换、旧空闲会话关闭
    call(profile, B)
    assert len(created) == 2 and first_session.closed >= 1
    rec2 = store.get(3, "qa:1")
    assert rec2["schema_hash"] == schema_content_hash(B) != rec1["schema_hash"]
    assert rec2["native_session_id"] != rec1["native_session_id"]
    # 改 workspace_access（运行时指纹）：新会话、映射替换、旧空闲会话关闭
    second_session = created[1]
    call(profile.model_copy(update={"workspace_access": True}), B)
    assert len(created) == 3 and second_session.closed >= 1
    rec3 = store.get(3, "qa:1")
    assert rec3["fingerprint"] != rec2["fingerprint"]
    # 改 env 值：指纹变化，映射文件里不落盘 env 原值
    call(profile.model_copy(update={"env": {"SECRET_TOKEN": "different-secret-value"}}), B)
    assert len(created) == 4
    files_text = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "cache" / "sessions").glob("*.json"))
    assert "different-secret-value" not in files_text and "s3cr3t-value" not in files_text


def test_session_progress_and_courseware_are_prefix_hash_scoped(tmp_path: Path):
    identity = {"profile_name": "claude_local", "harness_kind": "claude-code", "model": "opus",
                "runtime_fingerprint": "runtime-1", "prefix_hash": "old-prefix"}
    with start_temp_broker(tmp_path / "data") as server:
        server._store.put(7, "extract:1", {
            "course_id": 7, "purpose": "extract:1", "last_request_id": "r1", "last_seen_turn_id": 5,
            "courseware_sent_lectures": [1], "courseware_fingerprints": {"1": "slides-1"},
            "profile_name": "claude_local", "harness_kind": "claude-code", "model": "opus",
            "fingerprint": "runtime-1", "prefix_hash": "old-prefix",
        })
        client = HarnessBrokerClient(server.url, server.token)
        assert client.courseware_sent(7, "extract:1", 1, fingerprint="slides-1", **identity) is True
        assert client.session_last_seen(7, "extract:1") == 5
        # 记录里没有 prefix_hash / 哈希不一致：视为「没发过课件」「没见过历史」
        new_identity = {**identity, "prefix_hash": "new-prefix"}
        assert client.courseware_sent(7, "extract:1", 1, fingerprint="slides-1", **new_identity) is False
        assert client.session_last_seen(7, "extract:1", "new-prefix") is None
        server._store.update(7, "extract:1", {"prefix_hash": "new-prefix"})
        assert client.courseware_sent(7, "extract:1", 1, fingerprint="slides-1", **new_identity) is True
        assert client.session_last_seen(7, "extract:1", "new-prefix") == 5
        assert client.session_last_seen(7, "extract:1", "old-prefix") is None


def test_extract_resends_courseware_when_session_prefix_changed(tmp_path: Path):
    from lecture_analyzer.course import CourseSettings
    from lecture_analyzer.llm.harness import broker as broker_mod
    from lecture_analyzer.llm.harness.guards import session_prefix_hash
    from lecture_analyzer.pipeline import extract as extract_mod

    settings = CourseSettings(subject="药理学")
    system = extract_mod.build_system_prompt(settings)
    current = session_prefix_hash(system, LectureNotes, False)
    slides = "## 课件\n" + extract_mod.render_slides(
        [PageDigest(page_no=1, title="页", content_md="内容", terms=[])]
    )
    current_fp = extract_mod._slides_fingerprint(slides)
    profile = HarnessChannel(name="claude_local", harness="claude-code", model="opus", vision=True,
                             structured="json_schema")
    runtime = profile.runtime_fingerprint()
    calls: list[list] = []

    class FakeProvider:
        def __init__(self) -> None:
            self.profile = profile

        def generate_structured(self, parts, schema, *, system=None, effort=None, stateless_parts=None):
            calls.append(parts)
            notes = LectureNotes(title="t", outline=[], knowledge_points=[], examples=[], homework=[], signals=[])
            return LLMResult(notes, Usage(), "fake", profile)

    def run() -> None:
        with broker_mod.harness_scope(7, "extract:1"):
            extract_mod.extract_lecture(
                FakeProvider(), [Segment(0, 1000, "红色")],
                [PageDigest(page_no=1, title="页", content_md="内容", terms=[])], settings, lecture_id=1,
            )

    with start_temp_broker(tmp_path / "data") as server:
        # 前缀与课件内容指纹都一致：会话里已有本讲课件 → 第一窗不再重发
        server._store.put(7, "extract:1", {
            "course_id": 7, "purpose": "extract:1", "last_request_id": "r0",
            **_courseware_session_fields(profile, current, runtime),
            "courseware_sent_lectures": [1], "courseware_fingerprints": {"1": current_fp},
        })
        run()
        assert calls[0][0].text.startswith("## 课堂转写")
        calls.clear()
        # 前缀不一致（会话已按新 system 重建）→ 第一窗重新发课件
        server._store.put(7, "extract:1", {
            "course_id": 7, "purpose": "extract:1", "last_request_id": "r0",
            **_courseware_session_fields(profile, "old-prefix-hash", runtime),
            "courseware_sent_lectures": [1], "courseware_fingerprints": {"1": current_fp},
        })
        run()
    assert calls[0][0].text.startswith("## 课件")


def test_extract_resends_courseware_when_content_changed(tmp_path: Path):
    """持久会话里课件内容变了（指纹不一致）→ 即使前缀相同，第一窗也要重发课件。"""
    from lecture_analyzer.course import CourseSettings
    from lecture_analyzer.llm.harness import broker as broker_mod
    from lecture_analyzer.llm.harness.guards import session_prefix_hash
    from lecture_analyzer.pipeline import extract as extract_mod

    settings = CourseSettings(subject="药理学")
    system = extract_mod.build_system_prompt(settings)
    current = session_prefix_hash(system, LectureNotes, False)
    old_digest = PageDigest(page_no=1, title="页", content_md="旧内容", terms=[])
    new_digest = PageDigest(page_no=1, title="页", content_md="新内容", terms=[])
    old_fp = extract_mod._slides_fingerprint("## 课件\n" + extract_mod.render_slides([old_digest]))
    new_fp = extract_mod._slides_fingerprint("## 课件\n" + extract_mod.render_slides([new_digest]))
    assert old_fp != new_fp
    profile = HarnessChannel(name="claude_local", harness="claude-code", model="opus", vision=True,
                             structured="json_schema")
    runtime = profile.runtime_fingerprint()
    calls: list[list] = []

    class FakeProvider:
        def __init__(self) -> None:
            self.profile = profile

        def generate_structured(self, parts, schema, *, system=None, effort=None, stateless_parts=None):
            calls.append(parts)
            notes = LectureNotes(title="t", outline=[], knowledge_points=[], examples=[], homework=[], signals=[])
            return LLMResult(notes, Usage(), "fake", profile)

    def run() -> None:
        with broker_mod.harness_scope(7, "extract:1"):
            extract_mod.extract_lecture(FakeProvider(), [Segment(0, 1000, "红色")], [new_digest], settings,
                                        lecture_id=1)

    with start_temp_broker(tmp_path / "data") as server:
        # 上次发的是旧课件：内容指纹不匹配 → 重发
        server._store.put(7, "extract:1", {
            "course_id": 7, "purpose": "extract:1", "last_request_id": "r0",
            **_courseware_session_fields(profile, current, runtime),
            "courseware_sent_lectures": [1], "courseware_fingerprints": {"1": old_fp},
        })
        run()
        assert calls[0][0].text.startswith("## 课件")
        calls.clear()
        # 已发的是当前这份课件：不再重发
        server._store.put(7, "extract:1", {
            "course_id": 7, "purpose": "extract:1", "last_request_id": "r0",
            **_courseware_session_fields(profile, current, runtime),
            "courseware_sent_lectures": [1], "courseware_fingerprints": {"1": new_fp},
        })
        run()
    assert calls[0][0].text.startswith("## 课堂转写")


def test_extract_resends_courseware_after_profile_identity_change(tmp_path: Path):
    """同一课程/用途切到另一个档案（名称、型号、Harness、运行时指纹任一变化）：旧课件标记不复用。"""
    from lecture_analyzer.course import CourseSettings
    from lecture_analyzer.llm.harness import broker as broker_mod
    from lecture_analyzer.llm.harness.guards import session_prefix_hash
    from lecture_analyzer.pipeline import extract as extract_mod

    settings = CourseSettings(subject="药理学")
    system = extract_mod.build_system_prompt(settings)
    prefix = session_prefix_hash(system, LectureNotes, False)
    old_profile = HarnessChannel(name="claude_old", harness="claude-code", model="opus", vision=True,
                                 structured="json_schema")
    profile = HarnessChannel(name="claude_new", harness="claude-code", model="sonnet", vision=True,
                             structured="json_schema", env={"CAMPAIGN": "new"})
    slides_fp = extract_mod._slides_fingerprint(
        "## 课件\n" + extract_mod.render_slides(
            [PageDigest(page_no=1, title="页", content_md="内容", terms=[])]
        )
    )
    calls: list[list] = []

    class FakeProvider:
        def __init__(self) -> None:
            self.profile = profile

        def generate_structured(self, parts, schema, *, system=None, effort=None, stateless_parts=None):
            calls.append(parts)
            notes = LectureNotes(title="t", outline=[], knowledge_points=[], examples=[], homework=[], signals=[])
            return LLMResult(notes, Usage(), "fake", profile)

    with start_temp_broker(tmp_path / "data") as server:
        # 旧档案确实发过同一份课件，但档案名、型号、运行时指纹都换了。
        server._store.put(7, "extract:1", {
            "course_id": 7, "purpose": "extract:1", "last_request_id": "r0",
            **_courseware_session_fields(old_profile, prefix, old_profile.runtime_fingerprint()),
            "courseware_sent_lectures": [1], "courseware_fingerprints": {"1": slides_fp},
        })
        with broker_mod.harness_scope(7, "extract:1"):
            extract_mod.extract_lecture(
                FakeProvider(), [Segment(0, 1000, "红色")],
                [PageDigest(page_no=1, title="页", content_md="内容", terms=[])], settings, lecture_id=1,
            )
    assert calls[0][0].text.startswith("## 课件")


def test_api_extract_windows_all_start_with_courseware():
    """API 档案是天然无状态：小上下文分成多段时，每一段都要重新带课件（不能只发第一段）。"""
    from lecture_analyzer.course import CourseSettings
    from lecture_analyzer.pipeline import extract as extract_mod

    profile = make_profile(max_context=12_000, max_output=4_000, tokens_per_char=1.0)
    calls: list[list] = []

    class ApiProvider:
        def __init__(self) -> None:
            self.profile = profile

        def generate_structured(self, parts, schema, *, system=None, effort=None, stateless_parts=None):
            calls.append(parts)
            notes = LectureNotes(title="t", outline=[], knowledge_points=[], examples=[], homework=[], signals=[])
            return LLMResult(notes, Usage(), "fake", profile)

    segments = [Segment(i * 1000, i * 1000 + 500, "这是一段很长的课堂讲解内容" * 12) for i in range(60)]
    result = extract_mod.extract_lecture(
        ApiProvider(), segments, [PageDigest(page_no=1, title="页", content_md="课件内容", terms=[])],
        CourseSettings(subject="药理学"),
    )
    assert result.windows > 1
    assert len(calls) == result.windows
    assert all(parts[0].text.startswith("## 课件") for parts in calls)


def test_persistent_extract_omits_courseware_after_first_window_only_with_ack(tmp_path: Path, monkeypatch):
    """持久会话第一窗成功后，后续窗才省略课件并说明；没有续用会话（无 ack）时每窗都带。"""
    from lecture_analyzer.course import CourseSettings
    from lecture_analyzer.llm.harness import broker as broker_mod
    from lecture_analyzer.pipeline import extract as extract_mod

    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True, max_context=12_000, max_output=4_000,
        tokens_per_char=1.0,
    )
    calls: list[list] = []

    class FakeProvider:
        def __init__(self) -> None:
            self.profile = profile

        def generate_structured(self, parts, schema, *, system=None, effort=None, stateless_parts=None):
            calls.append(parts)
            notes = LectureNotes(title="t", outline=[], knowledge_points=[], examples=[], homework=[], signals=[])
            return LLMResult(notes, Usage(), "fake", profile)

    class FakeCoursewareClient:
        def __init__(self) -> None:
            self.sent: dict[int, str] = {}

        def courseware_sent(self, course_id, purpose, lecture_id, prefix_hash="", fingerprint="", **identity):
            return self.sent.get(lecture_id) == fingerprint and identity.get("profile_name") == profile.name

        def mark_courseware_sent(self, course_id, purpose, request_id, lecture_id, fingerprint="", **identity):
            self.sent[lecture_id] = fingerprint
            return True

    client = FakeCoursewareClient()
    tracker = extract_mod._CoursewareSession(
        client=client, course_id=7, purpose="extract:1", lecture_id=1,
        prefix_hash="prefix-hash", content_fingerprint="slides-fingerprint",
        runtime_fingerprint="runtime-fingerprint", profile_name=profile.name,
        harness_kind=profile.harness_kind, model=profile.model,
    )
    monkeypatch.setattr(extract_mod, "_courseware_tracker",
                        lambda p, lid, prefix_hash="", fingerprint="": tracker)
    monkeypatch.setattr(broker_mod, "pop_last_ack",
                        lambda: {"course_id": 7, "purpose": "extract:1", "request_id": "r1"})
    segments = [Segment(i * 1000, i * 1000 + 500, "这是一段很长的课堂讲解内容" * 12) for i in range(60)]
    with broker_mod.harness_scope(7, "extract:1"):
        result = extract_mod.extract_lecture(
            FakeProvider(), segments, [PageDigest(page_no=1, title="页", content_md="课件内容", terms=[])],
            CourseSettings(subject="药理学"), lecture_id=1,
        )
    assert result.windows > 1
    assert calls[0][0].text.startswith("## 课件")
    assert all(not parts[0].text.startswith("## 课件") for parts in calls[1:])
    assert all("本讲课件已在本会话第 1 段发送" in parts[-1].text for parts in calls[1:])


def test_persistent_extract_without_ack_keeps_courseware_every_window(tmp_path: Path, monkeypatch):
    """持久路径没有 ack（本轮没有续用同一原生会话）时，后续窗口仍带课件。"""
    from lecture_analyzer.course import CourseSettings
    from lecture_analyzer.llm.harness import broker as broker_mod
    from lecture_analyzer.pipeline import extract as extract_mod

    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True, max_context=12_000, max_output=4_000,
        tokens_per_char=1.0,
    )
    calls: list[list] = []

    class FakeProvider:
        def __init__(self) -> None:
            self.profile = profile

        def generate_structured(self, parts, schema, *, system=None, effort=None, stateless_parts=None):
            calls.append(parts)
            notes = LectureNotes(title="t", outline=[], knowledge_points=[], examples=[], homework=[], signals=[])
            return LLMResult(notes, Usage(), "fake", profile)

    class FakeCoursewareClient:
        def courseware_sent(self, *args, **kwargs):
            return False

        def mark_courseware_sent(self, *args, **kwargs):
            raise AssertionError("没有 ack 时不应写入课件标记")

    tracker = extract_mod._CoursewareSession(
        client=FakeCoursewareClient(), course_id=7, purpose="extract:1", lecture_id=1,
        prefix_hash="prefix-hash", content_fingerprint="slides-fingerprint",
        runtime_fingerprint="runtime-fingerprint", profile_name=profile.name,
        harness_kind=profile.harness_kind, model=profile.model,
    )
    monkeypatch.setattr(extract_mod, "_courseware_tracker", lambda *args, **kwargs: tracker)
    monkeypatch.setattr(broker_mod, "pop_last_ack", lambda: None)
    segments = [Segment(i * 1000, i * 1000 + 500, "这是一段很长的课堂讲解内容" * 12) for i in range(60)]
    with broker_mod.harness_scope(7, "extract:1"):
        result = extract_mod.extract_lecture(
            FakeProvider(), segments, [PageDigest(page_no=1, title="页", content_md="课件内容", terms=[])],
            CourseSettings(subject="药理学"), lecture_id=1,
        )
    assert result.windows > 1
    assert all(parts[0].text.startswith("## 课件") for parts in calls)
    assert all("本讲课件已在本会话第 1 段发送" not in parts[-1].text for parts in calls)


def test_persistent_fallback_ack_does_not_mark_primary_courseware(tmp_path: Path, monkeypatch):
    """主档案拒答、持久备用模型的 ack 带另一份身份：不得把课件标记写到主档案的会话上。"""
    from lecture_analyzer.course import CourseSettings
    from lecture_analyzer.llm.harness import broker as broker_mod
    from lecture_analyzer.llm.harness.guards import session_prefix_hash
    from lecture_analyzer.pipeline import extract as extract_mod

    profile = HarnessChannel(
        name="claude_primary", harness="claude-code", model="opus", vision=True,
        structured="json_schema", max_context=12_000, max_output=4_000, tokens_per_char=1.0,
    )
    backup = HarnessChannel(
        name="claude_backup", harness="claude-code", model="sonnet", vision=True,
        structured="json_schema",
    )
    settings = CourseSettings(subject="药理学")
    system = extract_mod.build_system_prompt(settings)
    prefix = session_prefix_hash(system, LectureNotes, False)
    slides_fp = extract_mod._slides_fingerprint(
        "## 课件\n" + extract_mod.render_slides(
            [PageDigest(page_no=1, title="页", content_md="课件内容", terms=[])]
        )
    )
    calls: list[list] = []

    class FakeProvider:
        def __init__(self) -> None:
            self.profile = profile

        def generate_structured(self, parts, schema, *, system=None, effort=None, stateless_parts=None):
            calls.append(parts)
            notes = LectureNotes(title="t", outline=[], knowledge_points=[], examples=[], homework=[], signals=[])
            return LLMResult(
                notes, Usage(), backup.model, used_profile=backup,
                fallback_used=True, fallback_reason="refusal",
            )

    ack_id = "fallback-ack-r2"
    with start_temp_broker(tmp_path / "data") as server:
        server._store.put(7, "extract:1", {
            "course_id": 7, "purpose": "extract:1", "last_request_id": ack_id,
            **_courseware_session_fields(profile, prefix, profile.runtime_fingerprint()),
        })
        client = HarnessBrokerClient(server.url, server.token)
        tracker = extract_mod._CoursewareSession(
            client=client, course_id=7, purpose="extract:1", lecture_id=1,
            prefix_hash=prefix, content_fingerprint=slides_fp,
            runtime_fingerprint=profile.runtime_fingerprint(), profile_name=profile.name,
            harness_kind=profile.harness_kind, model=profile.model,
        )
        monkeypatch.setattr(extract_mod, "_courseware_tracker", lambda *args, **kwargs: tracker)
        monkeypatch.setattr(broker_mod, "pop_last_ack", lambda: {
            "course_id": 7, "purpose": "extract:1", "request_id": ack_id,
            "profile_name": backup.name, "harness_kind": backup.harness_kind,
            "model": backup.model, "runtime_fingerprint": backup.runtime_fingerprint(),
            "prefix_hash": prefix,
        })
        segments = [Segment(i * 1000, i * 1000 + 500, "这是一段很长的课堂讲解内容" * 12) for i in range(60)]
        with broker_mod.harness_scope(7, "extract:1"):
            result = extract_mod.extract_lecture(
                FakeProvider(), segments,
                [PageDigest(page_no=1, title="页", content_md="课件内容", terms=[])],
                settings, lecture_id=1,
            )
        record = server._store.get(7, "extract:1")
    assert result.windows > 1
    assert calls[0][0].text.startswith("## 课件")
    assert all(parts[0].text.startswith("## 课件") for parts in calls[1:])
    assert record and not record.get("courseware_sent_lectures") and not record.get("courseware_fingerprints")


def test_broker_session_lost_rebuild_retries_with_full_stateless_parts(tmp_path: Path, monkeypatch):
    """Broker 持久会话丢失并重建后，同一轮重试改用调用方随请求带来的完整输入（带课件）。"""
    import lecture_analyzer.llm.harness.pool as pool_mod

    _, resolved = _write_py_stub(tmp_path, "fake_claude.py", _CLAUDE_MULTI_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "claude-code" else None,
    )
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", structured="json_schema",
    )
    record = _pool_record(
        profile, fingerprint=profile.runtime_fingerprint(str(resolved.executable)),
    )
    turns: list[list[TextPart]] = []

    def turn_fn(session, request):
        turns.append(list(request.parts))
        if len(turns) == 1:
            raise HarnessSessionLost("原生会话已过期")
        session.ready = True
        return HarnessResponse("ok", Usage())

    created = _install_fake_persistent_sessions(monkeypatch, pool_mod, turn_fn=turn_fn)
    with start_temp_broker(tmp_path / "data") as server:
        server._store.put(3, "qa:1", record)
        client = HarnessBrokerClient(server.url, server.token)
        response, _usage = client.complete(
            profile, [TextPart("SLIM_WITHOUT_COURSEWARE")],
            system="S", schema=_SampleSchema, effort=None, max_tokens=100,
            scope={"course_id": 3, "purpose": "qa:1"},
            stateless_parts=[TextPart("FULL_WITH_COURSEWARE")],
        )
    assert response == "ok"
    assert len(created) == 2  # 旧会话丢失后新建了一次
    assert [parts[0].text for parts in turns] == ["SLIM_WITHOUT_COURSEWARE", "FULL_WITH_COURSEWARE"]


def test_persistent_repair_round_sends_only_short_hint_payload(tmp_path: Path, monkeypatch):
    """H-7 stub 回放：持久会话第二轮纠错只发修复提示，payload 小于 2KB、不含原转写。"""
    from lecture_analyzer.llm.base import StructuredOutputError

    _patch_claude_multi_stub(tmp_path, monkeypatch)
    stdin_log = tmp_path / "stdin.log"
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True,
        env={"STUB_STATE_DIR": str(tmp_path / "states"),
             "STUB_STRUCTURED_JSON": '{"wrong": 1}',
             "STUB_STDIN_LOG": str(stdin_log)},
    )
    with start_temp_broker(tmp_path / "data"):
        provider = HarnessProvider(profile)
        with broker.harness_scope(7, "qa:1"):
            with pytest.raises(StructuredOutputError):
                provider.generate_structured(
                    [TextPart("记住：红色。很长的转写" + "资料" * 2000)], _SampleSchema, system="系统"
                )
    lines = stdin_log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    second = json.loads(lines[1])
    text = "".join(block.get("text", "") for block in second["message"]["content"] if block.get("type") == "text")
    assert len(lines[1].encode("utf-8")) < 2048
    assert "很长的转写" not in text
    assert "你上一条回复没有通过 _SampleSchema 校验" in text


def test_session_last_seen_checks_all_identity_fields(tmp_path: Path):
    """评审修复 1：session_last_seen 同时校验档案名、harness、型号、运行时指纹、前缀哈希。"""
    with start_temp_broker(tmp_path / "data") as server:
        server._store.put(7, "qa:1", {
            "course_id": 7, "purpose": "qa:1", "last_seen_turn_id": 5,
            "prefix_hash": "p", "fingerprint": "f", "profile_name": "claude_local",
            "harness_kind": "claude-code", "model": "opus",
        })
        client = HarnessBrokerClient(server.url, server.token)
        assert client.session_last_seen(7, "qa:1", "p", "f", "claude_local", "claude-code", "opus") == 5
        for args in (
            (7, "qa:1", "p", "other-f", "claude_local", "claude-code", "opus"),
            (7, "qa:1", "p", "f", "other_profile", "claude-code", "opus"),
            (7, "qa:1", "p", "f", "claude_local", "antigravity", "opus"),
            (7, "qa:1", "p", "f", "claude_local", "claude-code", "other-model"),
            (7, "qa:1", "other-p", "f", "claude_local", "claude-code", "opus"),
        ):
            assert client.session_last_seen(*args) is None


def test_pool_scope_queue_timeout_is_transient(tmp_path: Path):
    """同一会话作用域已被占用时，等待到请求的排队截止时间（等于 timeout_s）抛可重试瞬态错误。"""
    from types import SimpleNamespace

    pool = HarnessPool(SessionStore(tmp_path / "cache"))
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", structured="json_schema", timeout_s=0.05
    )
    request = HarnessRequest(profile=profile, parts=[TextPart("hi")], system="S", schema=_SampleSchema,
                             effort=None, max_tokens=100)
    held = pool._acquire_scope_lock(3, "qa:1", wait_for_reset=False)
    assert held is not None
    try:
        with pytest.raises(HarnessTransientError, match="会话上下文正忙"):
            pool.complete(SimpleNamespace(profile=profile), request, {"course_id": 3, "purpose": "qa:1"})
    finally:
        pool._release_scope_lock(3, "qa:1", held)


def test_pool_scope_queue_budget_honors_cap(tmp_path: Path, monkeypatch):
    """排队预算取 min(timeout_s, 300)；把上限调小后，长 timeout 也按上限及时返回瞬态错误。"""
    import lecture_analyzer.llm.harness.pool as pool_mod
    from types import SimpleNamespace

    monkeypatch.setattr(pool_mod, "HARNESS_QUEUE_TIMEOUT_CAP_S", 0.05)
    pool = HarnessPool(SessionStore(tmp_path / "cache"))
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", structured="json_schema", timeout_s=5
    )
    request = HarnessRequest(profile=profile, parts=[TextPart("hi")], system="S", schema=_SampleSchema,
                             effort=None, max_tokens=100)
    held = pool._acquire_scope_lock(3, "qa:1", wait_for_reset=False)
    assert held is not None
    try:
        started = time.monotonic()
        with pytest.raises(HarnessTransientError, match="会话上下文正忙"):
            pool.complete(SimpleNamespace(profile=profile), request, {"course_id": 3, "purpose": "qa:1"})
        assert time.monotonic() - started < 1.0
    finally:
        pool._release_scope_lock(3, "qa:1", held)


def test_pool_scope_queue_cancel_raises_cancelled(tmp_path: Path):
    """同一会话作用域排队期间按 job_id 取消：立即抛 HarnessCancelled，不等待也不留下在途登记。"""
    from types import SimpleNamespace

    pool = HarnessPool(SessionStore(tmp_path / "cache"))
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", structured="json_schema", timeout_s=30
    )
    request = HarnessRequest(profile=profile, parts=[TextPart("hi")], system="S", schema=_SampleSchema,
                             effort=None, max_tokens=100)
    held = pool._acquire_scope_lock(3, "qa:1", wait_for_reset=False)
    assert held is not None
    result: dict[str, BaseException] = {}

    def waiter() -> None:
        try:
            pool.complete(
                SimpleNamespace(profile=profile), request, {"course_id": 3, "purpose": "qa:1"}, job_id=42
            )
        except BaseException as exc:  # noqa: BLE001 - 测试记录线程异常
            result["exc"] = exc

    try:
        thread = threading.Thread(target=waiter)
        thread.start()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with pool._inflight_lock:
                registered = 42 in pool._job_requests
            with pool._scope_cond:
                refs = pool._scope_lock_refs.get((3, "qa:1"), 0)
            if registered and refs >= 2:  # 持有者 1 + 排队请求提前加的 1
                break
            time.sleep(0.01)
        assert refs == 2
        assert pool.cancel_job(42) == 1
        thread.join(timeout=2)
        assert not thread.is_alive()
        assert isinstance(result.get("exc"), HarnessCancelled)
        with pool._inflight_lock:
            assert 42 not in pool._job_requests
            assert not pool._scope_requests.get((3, "qa:1"))
    finally:
        pool._release_scope_lock(3, "qa:1", held)
    # 排队取消也要归还提前加上的作用域引用，释放持有者后锁表不残留。
    assert not pool._scope_lock_refs
    assert not pool._scope_locks


def test_pool_identity_switch_serializes_same_scope(tmp_path: Path, monkeypatch):
    """作用域锁：同一 (课程, 用途) 身份不同的请求串行；旧轮释放后新身份再作废旧映射并写新映射。"""
    import lecture_analyzer.llm.harness.pool as pool_mod
    from lecture_analyzer.llm.harness import cleanup
    from types import SimpleNamespace

    store = SessionStore(tmp_path / "cache")
    pool = HarnessPool(store)
    started = threading.Event()
    proceed = threading.Event()
    created: list[Any] = []
    monkeypatch.setattr(cleanup, "clean_native_session", lambda kind, sid: None)

    class FakeSession:
        def __init__(self, *args, **kwargs) -> None:
            self.profile = args[1]
            self.ready = False
            self.session_id = str(uuid.uuid4())
            self._needs_rebuild = False
            created.append(self)

        def set_turn_params(self, *args) -> None:
            pass

        def turn(self, request):
            if not self.profile.workspace_access:  # 旧身份：卡住，等主线程检查新请求仍被阻塞
                started.set()
                assert proceed.wait(timeout=10)
            self.ready = True
            return HarnessResponse("ok", Usage())

        def cancel(self) -> None:
            pass

        def force_close(self) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr(pool_mod, "ClaudePersistentSession", FakeSession)
    old_profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", structured="json_schema",
        workspace_access=False,
    )
    new_profile = old_profile.model_copy(update={"workspace_access": True})

    def provider_for(profile):
        return SimpleNamespace(profile=profile, _resolved=None, _clean_env=lambda: {})

    def request_for(profile):
        return HarnessRequest(profile=profile, parts=[TextPart("hi")], system="S", schema=_SampleSchema,
                              effort=None, max_tokens=100)

    old_result: dict[str, Any] = {}
    new_done = threading.Event()

    def run_old() -> None:
        old_result["response"] = pool.complete(provider_for(old_profile), request_for(old_profile),
                                               {"course_id": 3, "purpose": "qa:1"})

    def run_new() -> None:
        pool.complete(provider_for(new_profile), request_for(new_profile), {"course_id": 3, "purpose": "qa:1"})
        new_done.set()

    old_thread = threading.Thread(target=run_old)
    old_thread.start()
    assert started.wait(timeout=5)
    new_thread = threading.Thread(target=run_new)
    new_thread.start()
    # 旧轮仍持作用域锁：新身份请求必须排队，不能并发改映射
    assert not new_done.wait(timeout=0.2)
    proceed.set()
    old_thread.join(timeout=10)
    new_thread.join(timeout=10)
    assert not old_thread.is_alive() and not new_thread.is_alive()
    assert new_done.is_set() and "response" in old_result
    final = store.get(3, "qa:1")
    assert final is not None
    assert final["fingerprint"] == new_profile.runtime_fingerprint()
    assert final["native_session_id"] == created[1].session_id
    assert final["native_session_id"] != created[0].session_id


def test_claude_persistent_later_turns_append_one_line_reminder(tmp_path: Path, monkeypatch):
    """评审修复 4：Claude 持久会话后续轮次在 user 消息末尾加一行提醒，首轮仍只有完整 system 前缀。"""
    from lecture_analyzer.llm.harness.claude_persistent import ClaudePersistentSession
    from lecture_analyzer.llm.harness.guards import harness_guard, turn_reminder
    from lecture_analyzer.llm.harness.process import build_clean_env

    _, resolved = _write_py_stub(tmp_path, "fake_claude_reminder.py", _CLAUDE_MULTI_STUB)
    stdin_log = tmp_path / "stdin.jsonl"
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True,
        env={"STUB_STATE_DIR": str(tmp_path / "states"), "STUB_STDIN_LOG": str(stdin_log)},
    )
    env = build_clean_env(extra_env={
        "STUB_STATE_DIR": str(tmp_path / "states"), "STUB_STDIN_LOG": str(stdin_log),
    })
    session = ClaudePersistentSession(
        resolved, profile, env, _SampleSchema,
        json.dumps(_SampleSchema.model_json_schema(), ensure_ascii=False), str(uuid.uuid4()),
    )

    def turn(text: str) -> None:
        session.set_turn_params("系统", None, 100)
        session.turn(HarnessRequest(profile=profile, parts=[TextPart(text)], system="系统",
                                    schema=_SampleSchema, effort=None, max_tokens=100))

    try:
        turn("第一问")
        turn("第二问")
    finally:
        session.close()
    entries = [json.loads(line) for line in stdin_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(entries) == 2

    def user_text(entry: dict) -> str:
        return "\n".join(
            block.get("text", "")
            for block in entry["message"]["content"]
            if block.get("type") == "text"
        )

    reminder = turn_reminder("none", _SampleSchema)
    first_text, second_text = user_text(entries[0]), user_text(entries[1])
    assert "第一问" in first_text and reminder not in first_text
    assert "第二问" in second_text and reminder in second_text  # 后续轮次追加一行提醒
    assert "<system_instructions>" not in second_text
    assert harness_guard("none") not in second_text and "系统" not in second_text  # 不重复完整前缀


def _persistent_identity(profile: HarnessChannel, *, system: str = "S") -> dict[str, Any]:
    from lecture_analyzer.llm.harness.guards import schema_content_hash, session_prefix_hash

    return {
        "harness_kind": profile.harness_kind,
        "profile_name": profile.name,
        "model": profile.model,
        "schema_hash": schema_content_hash(_SampleSchema),
        "fingerprint": profile.runtime_fingerprint(None),
        "prefix_hash": session_prefix_hash(system, _SampleSchema, False),
    }


def _pool_record(profile: HarnessChannel, *, sid: str | None = None, system: str = "S", **extra: Any) -> dict[str, Any]:
    record = {
        "course_id": 3,
        "purpose": "qa:1",
        "status": "ready",
        "native_session_id": sid or str(uuid.uuid4()),
        "turn_count": 5,
        "last_request_id": "old-request",
        "last_seen_turn_id": 42,
        "courseware_sent_lectures": [1],
        "scope_epoch": 0,
        **_persistent_identity(profile, system=system),
    }
    record.update(extra)
    return record


def _persistent_provider(profile: HarnessChannel) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(profile=profile, _resolved=None, _clean_env=lambda: {})


def _persistent_request(profile: HarnessChannel, *, system: str = "S") -> HarnessRequest:
    return HarnessRequest(
        profile=profile, parts=[TextPart("hi")], system=system, schema=_SampleSchema,
        effort=None, max_tokens=100,
    )


def _install_fake_persistent_sessions(
    monkeypatch, pool_mod, *, turn_fn=None, cancel_fn=None, session_id_fn=None,
) -> list[Any]:
    created: list[Any] = []

    class FakeSession:
        def __init__(self, *args, **kwargs) -> None:
            self.profile = args[1]
            self.ready = False
            self.native_session_id = args[5] if len(args) > 5 else str(uuid.uuid4())
            self.session_id = session_id_fn(self.native_session_id) if session_id_fn else self.native_session_id
            self._needs_rebuild = False
            self.closed = 0
            created.append(self)

        def set_turn_params(self, *args) -> None:
            pass

        def turn(self, request):
            if turn_fn is not None:
                result = turn_fn(self, request)
                if result is not None:
                    return result
            self.ready = True
            return HarnessResponse("ok", Usage())

        def cancel(self) -> None:
            if cancel_fn is not None:
                cancel_fn(self)

        def force_close(self) -> None:
            pass

        def close(self) -> None:
            self.closed += 1

    monkeypatch.setattr(pool_mod, "ClaudePersistentSession", FakeSession)
    return created


def test_pool_stale_writeback_is_rejected_when_new_identity_writes_first(tmp_path: Path):
    """第二道防线：新身份先写纪元 1 的映射后，旧纪元/旧身份的写回在 Store 条件写入处被拒绝。"""
    store = SessionStore(tmp_path / "cache")
    old_profile = HarnessChannel(
        name="old_chan", harness="claude-code", model="opus", structured="json_schema",
    )
    new_profile = old_profile.model_copy(update={"name": "new_chan"})
    old_identity = _persistent_identity(old_profile)
    new_identity = _persistent_identity(new_profile)

    assert store.bump_scope_epoch(3, "qa:1")[0] == 1
    new_sid = str(uuid.uuid4())
    assert store.update_if(
        3, "qa:1",
        {**new_identity, "native_session_id": new_sid, "turn_count": 1},
        expected_epoch=1, expected_identity=new_identity,
    ) is not None

    # 旧轮捕获了纪元 0 / 旧身份，在新身份之后才到达写入点：两种绑定都拒绝
    assert store.update_if(
        3, "qa:1",
        lambda _prev: {**old_identity, "native_session_id": str(uuid.uuid4()), "turn_count": 1},
        expected_epoch=0, expected_identity=old_identity,
    ) is None
    assert store.update_if(
        3, "qa:1",
        lambda _prev: {**old_identity, "native_session_id": str(uuid.uuid4()), "turn_count": 1},
        expected_epoch=1, expected_identity=old_identity,
    ) is None
    final = store.get(3, "qa:1")
    assert final is not None
    assert final["native_session_id"] == new_sid
    assert final["profile_name"] == new_profile.name
    assert final["turn_count"] == 1


def test_scope_reset_concurrent_same_identity_gets_new_uuid_without_old_progress(tmp_path: Path, monkeypatch):
    """reset_scope 持作用域锁清理期间，同身份并发请求必须等待，之后取得新 UUID 且不继承旧进度。"""
    import lecture_analyzer.llm.harness.pool as pool_mod
    from lecture_analyzer.llm.harness import cleanup

    store = SessionStore(tmp_path / "cache")
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", structured="json_schema",
        workspace_access=False,
    )
    old_sid = str(uuid.uuid4())
    store.put(3, "qa:1", _pool_record(profile, sid=old_sid, system="S"))
    pool = HarnessPool(store)
    cleanup_started = threading.Event()
    proceed = threading.Event()
    cleaned: list[str] = []

    def slow_cleanup(kind: str, sid: str) -> None:
        cleaned.append(sid)
        if sid == old_sid:
            cleanup_started.set()
            assert proceed.wait(timeout=5)

    monkeypatch.setattr(cleanup, "clean_native_session", slow_cleanup)
    created = _install_fake_persistent_sessions(monkeypatch, pool_mod)

    reset_result: dict[str, Any] = {}
    reset_thread = threading.Thread(target=lambda: reset_result.setdefault("result", pool.reset_scope(3, "qa:1")))
    reset_thread.start()
    assert cleanup_started.wait(timeout=5)  # reset 已摘除旧映射，正在锁内清理原生会话

    done = threading.Event()

    def run_request() -> None:
        pool.complete(_persistent_provider(profile), _persistent_request(profile), {"course_id": 3, "purpose": "qa:1"})
        done.set()

    request_thread = threading.Thread(target=run_request)
    request_thread.start()
    assert not done.wait(timeout=0.1)  # 同身份请求等作用域锁，不能恢复旧 UUID / 旧进度
    assert store.get(3, "qa:1") is None  # 推进纪元时映射已原子摘除

    proceed.set()
    reset_thread.join(timeout=5)
    request_thread.join(timeout=5)
    assert not reset_thread.is_alive() and not request_thread.is_alive()
    assert reset_result["result"].cleaned == 1 and reset_result["result"].busy == 0 and done.is_set()
    final = store.get(3, "qa:1")
    assert final is not None
    assert final["native_session_id"] == created[0].session_id != old_sid
    assert final["turn_count"] == 1
    assert final.get("last_seen_turn_id") is None
    assert final.get("courseware_sent_lectures") == []
    assert final["scope_epoch"] == store.scope_epoch(3, "qa:1") and final["scope_epoch"] >= 1
    assert cleaned == [old_sid]


def test_session_store_conditional_update_and_delete_guard_epoch_and_identity(tmp_path: Path):
    """评审修复：Store 条件更新/删除在同一把锁内校验纪元与旧身份，跨重启从记录恢复纪元下限。"""
    store = SessionStore(tmp_path / "cache")
    store.put(1, "qa:1", {
        "course_id": 1, "purpose": "qa:1", "profile_name": "p", "fingerprint": "f", "scope_epoch": 2,
    })
    assert store.scope_epoch(1, "qa:1") == 2
    # 重启后的新 Store 从记录里的 scope_epoch 恢复纪元下限
    reopened = SessionStore(tmp_path / "cache")
    assert reopened.get(1, "qa:1") is not None
    assert reopened.scope_epoch(1, "qa:1") == 2

    # 旧纪元（期望 epoch 1，当前 2）被拒绝
    assert store.update_if(1, "qa:1", {"x": 1}, expected_epoch=1,
                           expected_identity={"profile_name": "p"}) is None
    # 当前纪元但记录身份不符被拒绝
    assert store.update_if(1, "qa:1", {"x": 1}, expected_epoch=2,
                           expected_identity={"profile_name": "other"}) is None
    written = store.update_if(
        1, "qa:1", lambda prev: {"x": 1, "turn_count": int(prev.get("turn_count", 0)) + 1},
        expected_epoch=2, expected_identity={"profile_name": "p"},
    )
    assert written is not None and written["x"] == 1 and written["turn_count"] == 1
    assert written["scope_epoch"] == 2
    # 删除条件不符（身份不同 / 纪元快照不同）都保持记录
    assert store.delete_if(1, "qa:1", expected_identity={"profile_name": "other", "scope_epoch": 2}) is None
    assert store.delete_if(1, "qa:1", expected_identity={"profile_name": "p", "scope_epoch": 1}) is None
    deleted = store.delete_if(1, "qa:1", expected_identity={"profile_name": "p", "scope_epoch": 2})
    assert deleted is not None and deleted["x"] == 1
    assert store.get(1, "qa:1") is None


@pytest.mark.parametrize("change", ["profile", "system"])
def test_scope_lock_discard_record_clears_old_progress(tmp_path: Path, monkeypatch, change: str):
    """discard_record 换档案 / 仅换 system：清理期间持有作用域锁，同身份新请求等待，之后只拿到新 UUID 与新进度。"""
    import lecture_analyzer.llm.harness.pool as pool_mod
    from lecture_analyzer.llm.harness import cleanup

    store = SessionStore(tmp_path / "cache")
    old_profile = HarnessChannel(
        name="old_chan", harness="claude-code", model="opus", structured="json_schema",
        workspace_access=False,
    )
    if change == "profile":
        new_profile = HarnessChannel(
            name="new_chan", harness="claude-code", model="opus", structured="json_schema",
            workspace_access=False,
        )
        old_system = new_system = "S"
    else:
        new_profile = old_profile
        old_system, new_system = "S_old", "S_new"
    old_sid = str(uuid.uuid4())
    store.put(3, "qa:1", _pool_record(old_profile, sid=old_sid, system=old_system))
    pool = HarnessPool(store)
    cleanup_started = threading.Event()
    proceed = threading.Event()
    cleaned: list[str] = []

    def slow_cleanup(kind: str, sid: str) -> None:
        cleaned.append(sid)
        if sid == old_sid:
            cleanup_started.set()
            assert proceed.wait(timeout=5)

    monkeypatch.setattr(cleanup, "clean_native_session", slow_cleanup)
    created = _install_fake_persistent_sessions(monkeypatch, pool_mod)

    first_done = threading.Event()

    def run_first() -> None:
        pool.complete(
            _persistent_provider(new_profile), _persistent_request(new_profile, system=new_system),
            {"course_id": 3, "purpose": "qa:1"},
        )
        first_done.set()

    first = threading.Thread(target=run_first)
    first.start()
    assert cleanup_started.wait(timeout=5)  # discard_record 持作用域锁阻塞在原生会话清理
    second_done = threading.Event()

    def run_second() -> None:
        pool.complete(
            _persistent_provider(new_profile), _persistent_request(new_profile, system=new_system),
            {"course_id": 3, "purpose": "qa:1"},
        )
        second_done.set()

    second = threading.Thread(target=run_second)
    second.start()
    assert not second_done.wait(timeout=0.1)  # 同身份请求不能趁清理窗口并发进入

    proceed.set()
    first.join(timeout=5)
    second.join(timeout=5)
    assert not first.is_alive() and not second.is_alive()
    assert first_done.is_set() and second_done.is_set()
    assert len(created) == 1  # 第二个请求复用第一个请求的新会话，未重新建
    final = store.get(3, "qa:1")
    assert final is not None
    expected_identity = _persistent_identity(new_profile, system=new_system)
    assert final["profile_name"] == expected_identity["profile_name"]
    assert final["prefix_hash"] == expected_identity["prefix_hash"]
    assert final["native_session_id"] == created[0].session_id != old_sid
    assert final["turn_count"] == 2
    assert final.get("last_seen_turn_id") is None
    assert final.get("courseware_sent_lectures") == []
    assert cleaned == [old_sid]


@pytest.mark.parametrize("failure_mode", ["session_lost", "needs_rebuild"])
@pytest.mark.parametrize("gate_new_write", [False, True])
def test_scope_lock_serializes_old_turn_failure_with_new_identity(
    tmp_path: Path, monkeypatch, failure_mode: str, gate_new_write: bool,
):
    """旧轮抛 HarnessSessionLost 或 _needs_rebuild 时，新身份请求被作用域锁排在后面：
    既不能先写完映射，也不能提前到达写入入口；旧轮重建/重试结束后新身份才写入自己的映射。"""
    import lecture_analyzer.llm.harness.pool as pool_mod
    from lecture_analyzer.llm.harness import cleanup

    store = SessionStore(tmp_path / "cache")
    old_profile = HarnessChannel(
        name="old_chan", harness="claude-code", model="opus", structured="json_schema",
        workspace_access=False,
    )
    new_profile = HarnessChannel(
        name="new_chan", harness="claude-code", model="opus", structured="json_schema",
        workspace_access=False,
    )
    pool = HarnessPool(store)
    cleaned: list[str] = []
    monkeypatch.setattr(cleanup, "clean_native_session", lambda kind, sid: cleaned.append(sid))
    old_blocked = threading.Event()
    release_old = threading.Event()
    old_turns = {"count": 0}

    def turn_fn(session, request):
        if session.profile.name == old_profile.name:
            old_turns["count"] += 1
            if old_turns["count"] == 1:
                old_blocked.set()
                assert release_old.wait(timeout=5)
                if failure_mode == "session_lost":
                    raise HarnessSessionLost("gone")
                session._needs_rebuild = True
                raise LLMError("needs rebuild")
        session.ready = True
        return HarnessResponse("ok", Usage())

    created = _install_fake_persistent_sessions(monkeypatch, pool_mod, turn_fn=turn_fn)
    new_at_write = threading.Event()
    release_new = threading.Event()
    if gate_new_write:
        real_update_if = store.update_if

        def gated_update_if(course_id, purpose, fields, **kwargs):
            identity = kwargs.get("expected_identity") or {}
            if identity.get("profile_name") == new_profile.name and not new_at_write.is_set():
                new_at_write.set()  # 新身份已到达写入入口，暂停在这里
                assert release_new.wait(timeout=5)
            return real_update_if(course_id, purpose, fields, **kwargs)

        monkeypatch.setattr(store, "update_if", gated_update_if)

    old_result: dict[str, Any] = {}

    def run_old() -> None:
        try:
            old_result["response"] = pool.complete(
                _persistent_provider(old_profile), _persistent_request(old_profile),
                {"course_id": 3, "purpose": "qa:1"},
            )
        except Exception as exc:  # noqa: BLE001
            old_result["exc"] = exc

    old_thread = threading.Thread(target=run_old)
    old_thread.start()
    assert old_blocked.wait(timeout=5)
    new_done = threading.Event()

    def run_new() -> None:
        pool.complete(
            _persistent_provider(new_profile), _persistent_request(new_profile),
            {"course_id": 3, "purpose": "qa:1"},
        )
        new_done.set()

    new_thread = threading.Thread(target=run_new)
    new_thread.start()
    assert not new_done.wait(timeout=0.1)  # 旧轮未结束，新身份不能先写完
    if gate_new_write:
        assert not new_at_write.wait(timeout=0.1)  # 也不能提前走到写入点

    release_old.set()
    old_thread.join(timeout=5)
    assert not old_thread.is_alive()
    if failure_mode == "session_lost":
        assert "response" in old_result and "exc" not in old_result
    else:
        assert isinstance(old_result.get("exc"), LLMError)
    if gate_new_write:
        assert new_at_write.wait(timeout=5)  # 旧轮异常处理/重试释放锁后，新身份才进入写入
        assert not new_done.is_set()
        release_new.set()
    assert new_done.wait(timeout=5)
    new_thread.join(timeout=5)
    assert not new_thread.is_alive()

    final = store.get(3, "qa:1")
    assert final is not None
    assert final["profile_name"] == new_profile.name
    new_sessions = [session for session in created if session.profile.name == new_profile.name]
    assert len(new_sessions) == 1
    assert final["native_session_id"] == new_sessions[0].session_id
    assert final["native_session_id"] not in cleaned
    assert final["turn_count"] == 1
    assert final.get("last_seen_turn_id") is None
    assert (3, "qa:1") not in pool._scope_locks  # 引用归零后作用域锁已清理


def test_reset_channel_deletes_record_completed_after_enumeration(tmp_path: Path, monkeypatch):
    """reset_channel 枚举之后、推进纪元之前旧轮刚好完成更新映射，重置仍以推进瞬间的记录为快照并计入成功。"""
    import lecture_analyzer.llm.harness.pool as pool_mod
    from lecture_analyzer.llm.harness import cleanup

    store = SessionStore(tmp_path / "cache")
    profile = HarnessChannel(
        name="chan_a", harness="claude-code", model="opus", structured="json_schema",
        workspace_access=False,
    )
    pool = HarnessPool(store)
    cleaned: list[str] = []
    monkeypatch.setattr(cleanup, "clean_native_session", lambda kind, sid: cleaned.append(sid))
    second_started = threading.Event()
    release_second = threading.Event()
    turns = {"count": 0}

    def turn_fn(session, request):
        turns["count"] += 1
        session.ready = True
        if turns["count"] == 2:
            second_started.set()
            assert release_second.wait(timeout=5)
        return HarnessResponse("ok", Usage())

    created = _install_fake_persistent_sessions(monkeypatch, pool_mod, turn_fn=turn_fn)

    pool.complete(
        _persistent_provider(profile), _persistent_request(profile), {"course_id": 3, "purpose": "qa:1"},
    )
    sid = created[0].session_id
    old_record = store.get(3, "qa:1")
    assert old_record is not None and old_record["turn_count"] == 1

    second_thread = threading.Thread(
        target=lambda: pool.complete(
            _persistent_provider(profile), _persistent_request(profile), {"course_id": 3, "purpose": "qa:1"},
        )
    )
    second_thread.start()
    assert second_started.wait(timeout=5)  # 第二轮持作用域锁停在 turn 中

    reset_probe = threading.Event()
    real_attempt = pool._attempt_reset_scopes

    def probe_attempt(scopes, **kwargs):
        reset_probe.set()  # reset_channel 已完成记录与池会话枚举、取消目标渠道在途
        return real_attempt(scopes, **kwargs)

    monkeypatch.setattr(pool, "_attempt_reset_scopes", probe_attempt)
    reset_result: dict[str, Any] = {}
    reset_thread = threading.Thread(
        target=lambda: reset_result.setdefault("result", pool.reset_channel("chan_a"))
    )
    reset_thread.start()
    assert reset_probe.wait(timeout=5)
    assert reset_thread.is_alive()  # 正在等旧轮释放作用域锁

    release_second.set()  # 旧轮在枚举之后、推进纪元之前完成并更新 last_request_id / turn_count
    second_thread.join(timeout=5)
    reset_thread.join(timeout=5)
    assert not second_thread.is_alive() and not reset_thread.is_alive()
    assert reset_result["result"] == (1, 0)
    assert store.get(3, "qa:1") is None
    assert not any(k[0] == 3 and k[1] == "qa:1" for k in pool._sessions)
    assert cleaned == [sid]
    assert store.scope_epoch(3, "qa:1") == 1
    assert (3, "qa:1") not in pool._scope_locks


def test_reset_channel_keeps_mapping_switched_to_other_channel(tmp_path: Path, monkeypatch):
    """枚举时还是目标渠道的作用域，若在重置拿到锁前切到其他渠道，保持该渠道映射与会话不动。"""
    from lecture_analyzer.llm.harness import cleanup

    store = SessionStore(tmp_path / "cache")
    profile_a = HarnessChannel(
        name="chan_a", harness="claude-code", model="opus", structured="json_schema",
        workspace_access=False,
    )
    profile_b = HarnessChannel(
        name="chan_b", harness="claude-code", model="opus", structured="json_schema",
        workspace_access=False,
    )
    store.put(3, "qa:1", _pool_record(profile_a, sid=str(uuid.uuid4())))
    pool = HarnessPool(store)
    cleaned: list[str] = []
    monkeypatch.setattr(cleanup, "clean_native_session", lambda kind, sid: cleaned.append(sid))

    class StubSession:
        def __init__(self) -> None:
            self.closed = 0

        def cancel(self) -> None:
            pass

        def force_close(self) -> None:
            pass

        def close(self) -> None:
            self.closed += 1

    session_a = StubSession()
    session_b = StubSession()
    key_a = pool.key_for(3, "qa:1", profile_a, _SampleSchema)
    key_b = pool.key_for(3, "qa:1", profile_b, _SampleSchema)
    pool._sessions[key_a] = session_a
    pool._sessions[key_b] = session_b

    held = pool._acquire_scope_lock(3, "qa:1", wait_for_reset=False)
    assert held is not None
    enumerated = threading.Event()
    real_attempt = pool._attempt_reset_scopes

    def probe_attempt(scopes, **kwargs):
        enumerated.set()  # 枚举完成，准备等待作用域锁
        return real_attempt(scopes, **kwargs)

    monkeypatch.setattr(pool, "_attempt_reset_scopes", probe_attempt)
    reset_result: dict[str, Any] = {}
    reset_thread = threading.Thread(
        target=lambda: reset_result.setdefault("result", pool.reset_channel("chan_a"))
    )
    reset_thread.start()
    assert enumerated.wait(timeout=5)
    assert reset_thread.is_alive()

    # 持有作用域锁期间，映射切到另一个渠道（模拟枚举后被新渠道请求替换）
    new_sid = str(uuid.uuid4())
    store.put(3, "qa:1", _pool_record(profile_b, sid=new_sid))
    pool._release_scope_lock(3, "qa:1", held)
    reset_thread.join(timeout=5)
    assert not reset_thread.is_alive()

    assert reset_result["result"] == (0, 0)
    final = store.get(3, "qa:1")
    assert final is not None and final["profile_name"] == "chan_b"
    assert final["native_session_id"] == new_sid
    assert session_b.closed == 0 and key_b in pool._sessions
    assert session_a.closed == 1 and key_a not in pool._sessions
    assert cleaned == []
    assert store.scope_epoch(3, "qa:1") == 0
    assert (3, "qa:1") not in pool._scope_locks


@pytest.mark.parametrize("busy_timeout", [False, True])
def test_reset_channel_does_not_cancel_running_other_channel(
    tmp_path: Path, monkeypatch, busy_timeout: bool,
):
    """B 正在执行时重置 A：B 不被取消；正常时重置拿到锁后发现已切到 B 就跳过，超时记为忙，两种都不改纪元/映射。"""
    import lecture_analyzer.llm.harness.pool as pool_mod
    from lecture_analyzer.llm.harness import cleanup

    monkeypatch.setattr(pool_mod, "_SCOPE_RESET_TIMEOUT_S", 0.2 if busy_timeout else 1.0)
    monkeypatch.setattr(cleanup, "clean_native_session", lambda kind, sid: None)
    store = SessionStore(tmp_path / "cache")
    profile_a = HarnessChannel(
        name="chan_a", harness="claude-code", model="opus", structured="json_schema",
        workspace_access=False,
    )
    profile_b = HarnessChannel(
        name="chan_b", harness="claude-code", model="opus", structured="json_schema",
        workspace_access=False,
    )
    store.put(3, "qa:1", _pool_record(profile_a, sid=str(uuid.uuid4()), system="S"))
    pool = HarnessPool(store)
    b_started = threading.Event()
    release_b = threading.Event()
    cancelled: list[str] = []

    def turn_fn(session, request):
        if session.profile.name == profile_b.name:
            b_started.set()
            assert release_b.wait(timeout=5)
        session.ready = True
        return HarnessResponse("ok", Usage())

    created = _install_fake_persistent_sessions(
        monkeypatch, pool_mod, turn_fn=turn_fn,
        cancel_fn=lambda session: cancelled.append(session.profile.name),
    )
    enumerated = threading.Event()
    allow_reset = threading.Event()
    real_attempt = pool._attempt_reset_scopes

    def probe_attempt(scopes, **kwargs):
        enumerated.set()
        assert allow_reset.wait(timeout=5)
        return real_attempt(scopes, **kwargs)

    monkeypatch.setattr(pool, "_attempt_reset_scopes", probe_attempt)
    reset_result: dict[str, Any] = {}
    reset_thread = threading.Thread(
        target=lambda: reset_result.setdefault("result", pool.reset_channel("chan_a"))
    )
    reset_thread.start()
    assert enumerated.wait(timeout=5)  # 枚举时映射仍属于 chan_a
    assert store.get(3, "qa:1") is not None

    b_result: dict[str, Any] = {}

    def run_b() -> None:
        try:
            b_result["response"] = pool.complete(
                _persistent_provider(profile_b), _persistent_request(profile_b),
                {"course_id": 3, "purpose": "qa:1"},
            )
        except Exception as exc:  # noqa: BLE001
            b_result["exception"] = exc

    b_thread = threading.Thread(target=run_b)
    b_thread.start()
    assert b_started.wait(timeout=5)  # B 已持作用域锁停在 turn 中
    epoch_before_reset = store.scope_epoch(3, "qa:1")
    assert epoch_before_reset == 1  # B 覆盖旧 A 映射时推进过一次
    allow_reset.set()
    if busy_timeout:
        reset_thread.join(timeout=5)
        assert not reset_thread.is_alive()
        assert reset_result["result"] == (0, 1)  # 等不到锁：忙碌未重置
        assert store.scope_epoch(3, "qa:1") == epoch_before_reset
        assert cancelled == []  # B 未被取消
        release_b.set()
    else:
        release_b.set()
    b_thread.join(timeout=5)
    reset_thread.join(timeout=5)
    assert not b_result.get("exception") and "response" in b_result
    assert not b_thread.is_alive() and not reset_thread.is_alive()
    if not busy_timeout:
        assert reset_result["result"] == (0, 0)  # 拿到锁后已属于 B：跳过
    assert cancelled == []
    final = store.get(3, "qa:1")
    assert final is not None and final["profile_name"] == "chan_b"
    b_sessions = [session for session in created if session.profile.name == profile_b.name]
    assert len(b_sessions) == 1 and final["native_session_id"] == b_sessions[0].session_id
    assert final["turn_count"] == 1
    assert store.scope_epoch(3, "qa:1") == epoch_before_reset


def test_reset_channel_cancels_only_target_channel_inflight(tmp_path: Path, monkeypatch):
    """reset_channel(A) 精确按在途登记的渠道身份取消：只取消 A 的在途轮，不取消另一作用域的 B。"""
    import lecture_analyzer.llm.harness.pool as pool_mod
    from lecture_analyzer.llm.harness import cleanup

    monkeypatch.setattr(cleanup, "clean_native_session", lambda kind, sid: None)
    store = SessionStore(tmp_path / "cache")
    profile_a = HarnessChannel(
        name="chan_a", harness="claude-code", model="opus", structured="json_schema",
        workspace_access=False,
    )
    profile_b = HarnessChannel(
        name="chan_b", harness="claude-code", model="opus", structured="json_schema",
        workspace_access=False,
    )
    store.put(3, "qa:1", _pool_record(profile_a, sid=str(uuid.uuid4()), system="S"))
    store.put(4, "qa:1", _pool_record(profile_b, sid=str(uuid.uuid4()), system="S"))
    pool = HarnessPool(store)
    a_started = threading.Event()
    b_started = threading.Event()
    release_a = threading.Event()
    release_b = threading.Event()
    cancelled: list[str] = []

    def turn_fn(session, request):
        if session.profile.name == profile_a.name:
            a_started.set()
            assert release_a.wait(timeout=5)
        elif session.profile.name == profile_b.name:
            b_started.set()
            assert release_b.wait(timeout=5)
        session.ready = True
        return HarnessResponse("ok", Usage())

    def cancel_fn(session) -> None:
        cancelled.append(session.profile.name)
        if session.profile.name == profile_a.name:
            release_a.set()

    _install_fake_persistent_sessions(monkeypatch, pool_mod, turn_fn=turn_fn, cancel_fn=cancel_fn)
    a_result: dict[str, Any] = {}
    b_result: dict[str, Any] = {}

    def run(profile, course_id, holder):
        try:
            holder["response"] = pool.complete(
                _persistent_provider(profile), _persistent_request(profile),
                {"course_id": course_id, "purpose": "qa:1"},
            )
        except Exception as exc:  # noqa: BLE001
            holder["exception"] = exc

    a_thread = threading.Thread(target=run, args=(profile_a, 3, a_result))
    b_thread = threading.Thread(target=run, args=(profile_b, 4, b_result))
    a_thread.start()
    assert a_started.wait(timeout=5)
    b_thread.start()
    assert b_started.wait(timeout=5)

    result = pool.reset_channel("chan_a")  # 取消 A 后等 A 释放锁并清理；B 仍在途
    assert result.cleaned == 1 and result.busy == 0
    assert "chan_a" in cancelled and "chan_b" not in cancelled
    assert store.get(3, "qa:1") is None
    assert store.scope_epoch(4, "qa:1") == 0
    assert b_thread.is_alive()  # B 没被取消，仍在自己作用域的 turn 中

    release_b.set()
    a_thread.join(timeout=5)
    b_thread.join(timeout=5)
    assert not a_thread.is_alive() and not b_thread.is_alive()
    assert "response" in a_result and "exception" not in b_result and "response" in b_result
    final_b = store.get(4, "qa:1")
    assert final_b is not None and final_b["profile_name"] == "chan_b"
    assert final_b["turn_count"] == 6
    assert store.scope_epoch(4, "qa:1") == 0


def test_batch_reset_shared_deadline_and_processed_scope_usable(tmp_path: Path, monkeypatch):
    """批量重置共用一个总时限；先处理完的作用域立即撤销重置意图并可马上开始下一轮。"""
    import lecture_analyzer.llm.harness.pool as pool_mod
    from lecture_analyzer.llm.harness import cleanup

    monkeypatch.setattr(pool_mod, "_SCOPE_RESET_TIMEOUT_S", 0.4)
    monkeypatch.setattr(cleanup, "clean_native_session", lambda kind, sid: None)
    store = SessionStore(tmp_path / "cache")
    profile = HarnessChannel(
        name="chan_a", harness="claude-code", model="opus", structured="json_schema",
        workspace_access=False,
    )
    for cid in (3, 4, 5):
        store.put(cid, "qa:1", _pool_record(profile, sid=str(uuid.uuid4()), system="S", course_id=cid))
    pool = HarnessPool(store)
    _install_fake_persistent_sessions(monkeypatch, pool_mod)
    held4 = pool._acquire_scope_lock(4, "qa:1", wait_for_reset=False)
    held5 = pool._acquire_scope_lock(5, "qa:1", wait_for_reset=False)
    assert held4 is not None and held5 is not None

    first_done = threading.Event()
    real_apply = pool._apply_reset_under_lock

    def probe_apply(course_id, purpose, **kwargs):
        cleaned = real_apply(course_id, purpose, **kwargs)
        if course_id == 3:
            first_done.set()
        return cleaned

    monkeypatch.setattr(pool, "_apply_reset_under_lock", probe_apply)
    reset_result: dict[str, Any] = {}
    reset_start = time.monotonic()
    reset_thread = threading.Thread(
        target=lambda: reset_result.setdefault("result", pool.reset_channel("chan_a"))
    )
    reset_thread.start()
    assert first_done.wait(timeout=5)  # 作用域 3 已处理完，批次还在等阻塞的作用域 4/5

    request_done = threading.Event()

    def run_request() -> None:
        pool.complete(
            _persistent_provider(profile), _persistent_request(profile),
            {"course_id": 3, "purpose": "qa:1"},
        )
        request_done.set()

    request_thread = threading.Thread(target=run_request)
    request_thread.start()
    try:
        assert request_done.wait(timeout=0.3)  # 已处理的作用域立即可用
        assert reset_thread.is_alive()
        reset_thread.join(timeout=5)  # 作用域 4/5 仍被占用，共用总时限后记忙碌
    finally:
        pool._release_scope_lock(4, "qa:1", held4)
        pool._release_scope_lock(5, "qa:1", held5)
    request_thread.join(timeout=5)
    elapsed = time.monotonic() - reset_start
    assert not reset_thread.is_alive() and not request_thread.is_alive()
    assert reset_result["result"] == (1, 2)  # 仅作用域 3 重置；4/5 共用总时限记忙碌
    assert elapsed < 0.75  # 不是每个阻塞作用域各等 0.4 秒
    final3 = store.get(3, "qa:1")
    assert final3 is not None and final3["turn_count"] == 1
    assert final3["scope_epoch"] == store.scope_epoch(3, "qa:1") == 1
    for cid in (4, 5):
        record = store.get(cid, "qa:1")
        assert record is not None and record["turn_count"] == 5 and record["last_seen_turn_id"] == 42
        assert store.scope_epoch(cid, "qa:1") == 0
    assert (3, "qa:1") not in pool._scope_locks
    assert (4, "qa:1") not in pool._scope_locks and (5, "qa:1") not in pool._scope_locks


@pytest.mark.parametrize("mode", ["scope", "channel"])
def test_reset_deadline_includes_global_pool_lock_wait(tmp_path: Path, monkeypatch, mode: str):
    """另一门课慢关闭占住全局池锁时，目标重置的总时限包含等池锁，超时返回 busy 且不改目标映射/纪元。"""
    import lecture_analyzer.llm.harness.pool as pool_mod
    from lecture_analyzer.llm.harness import cleanup

    monkeypatch.setattr(pool_mod, "_SCOPE_RESET_TIMEOUT_S", 0.05)
    monkeypatch.setattr(cleanup, "clean_native_session", lambda kind, sid: None)
    store = SessionStore(tmp_path / "cache")
    profile = HarnessChannel(
        name="chan_a", harness="claude-code", model="opus", structured="json_schema",
        workspace_access=False,
    )
    other_profile = HarnessChannel(
        name="other", harness="claude-code", model="opus", structured="json_schema",
        workspace_access=False,
    )
    sid = str(uuid.uuid4())
    store.put(3, "qa:1", _pool_record(profile, sid=sid, system="S"))
    pool = HarnessPool(store)
    close_started = threading.Event()
    release_close = threading.Event()

    class SlowCloseSession:
        def cancel(self) -> None:
            pass

        def force_close(self) -> None:
            pass

        def close(self) -> None:
            close_started.set()
            release_close.wait(timeout=1.0)

    other_key = pool.key_for(1, "qa:1", other_profile, _SampleSchema)
    pool._sessions[other_key] = SlowCloseSession()
    drop_thread = threading.Thread(target=lambda: pool.drop(1, "qa:1", other_profile, _SampleSchema))
    drop_thread.start()
    assert close_started.wait(timeout=5)  # 另一门课的会话 close 持着全局池锁

    started = time.monotonic()
    try:
        result = pool.reset_scope(3, "qa:1") if mode == "scope" else pool.reset_channel("chan_a")
    finally:
        release_close.set()
        drop_thread.join(timeout=5)
    elapsed = time.monotonic() - started
    assert result == (0, 1)  # 全局池锁等待计入总时限：记忙碌，未清理
    assert elapsed < 0.3
    record = store.get(3, "qa:1")
    assert record is not None and record["native_session_id"] == sid and record["turn_count"] == 5
    assert store.scope_epoch(3, "qa:1") == 0
    assert not pool._scope_reset_intents
    assert (3, "qa:1") not in pool._scope_locks


def test_reset_harness_timeout_does_not_fallback_local_cleanup(tmp_path: Path, monkeypatch):
    """Broker 已连上但响应超时：返回未确认，不回退本地锁外清理。"""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    monkeypatch.setattr(broker, "_SESSION_ACTION_TIMEOUT_S", 0.1)
    data_dir = tmp_path / "timeout_data"
    store = SessionStore(harness_cache_root(data_dir))
    store.put(9, "qa:1", {"course_id": 9, "purpose": "qa:1", "profile_name": "p"})
    release = threading.Event()

    class SlowHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            release.wait(timeout=5)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok": true}')
            except OSError:
                pass

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    broker.set_broker_env(f"http://127.0.0.1:{httpd.server_address[1]}", "tok")
    try:
        result = broker.reset_scope_harness(data_dir, 9, "qa:1")
    finally:
        release.set()
        httpd.shutdown()
        httpd.server_close()
        server_thread.join(timeout=5)
        broker.clear_broker_env()
    assert result.unconfirmed is True and result == (0, 0, True)
    assert store.path_for(9, "qa:1").is_file()  # 没有走本地清理


def test_reset_harness_connection_refused_falls_back_local(tmp_path: Path, monkeypatch):
    """Broker 连不上（连接被拒绝/未运行）：仍允许本地清理。"""
    from lecture_analyzer.llm.harness import cleanup

    monkeypatch.setattr(cleanup, "clean_native_session", lambda kind, sid: None)
    data_dir = tmp_path / "refused_data"
    store = SessionStore(harness_cache_root(data_dir))
    store.put(9, "qa:1", {"course_id": 9, "purpose": "qa:1", "profile_name": "p"})

    def refuse(*args, **kwargs):
        raise urllib.error.URLError(ConnectionRefusedError("connection refused"))

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    broker.set_broker_env("http://127.0.0.1:1", "tok")
    try:
        result = broker.reset_scope_harness(data_dir, 9, "qa:1")
    finally:
        broker.clear_broker_env()
    assert result == (1, 0) and result.unconfirmed is False
    assert store.get(9, "qa:1") is None


def test_reset_harness_post_disconnect_does_not_fallback_local(tmp_path: Path, monkeypatch):
    """假 Broker 收完 POST 后直接断开：请求可能已送达，返回未确认且不在锁外删除映射。"""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    data_dir = tmp_path / "drop_data"
    store = SessionStore(harness_cache_root(data_dir))
    store.put(9, "qa:1", {"course_id": 9, "purpose": "qa:1", "profile_name": "p"})

    class DropHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self.close_connection = True
            try:
                self.connection.close()
            except OSError:
                pass

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), DropHandler)
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    broker.set_broker_env(f"http://127.0.0.1:{httpd.server_address[1]}", "tok")
    try:
        result = broker.reset_scope_harness(data_dir, 9, "qa:1")
    finally:
        httpd.shutdown()
        httpd.server_close()
        server_thread.join(timeout=5)
        broker.clear_broker_env()
    assert result.unconfirmed is True and result == (0, 0, True)
    assert store.path_for(9, "qa:1").is_file()


def test_reset_harness_discovery_health_503_does_not_fallback_local(tmp_path: Path, monkeypatch):
    """发现阶段健康检查有响应但返回 503：返回未确认，不做本地清理。"""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    data_dir = tmp_path / "health_data"
    root = harness_cache_root(data_dir)
    store = SessionStore(root)
    store.put(9, "qa:1", {"course_id": 9, "purpose": "qa:1", "profile_name": "p"})

    class UnhealthyHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), UnhealthyHandler)
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    (root / broker.BROKER_JSON).write_text(
        json.dumps({"url": url, "token": "tok", "pid": os.getpid(), "version": 1}),
        encoding="utf-8",
    )
    broker.clear_broker_env()
    try:
        result = broker.reset_scope_harness(data_dir, 9, "qa:1")
    finally:
        httpd.shutdown()
        httpd.server_close()
        server_thread.join(timeout=5)
        broker.clear_broker_env()
    assert result.unconfirmed is True and result == (0, 0, True)
    assert store.path_for(9, "qa:1").is_file()


@pytest.mark.parametrize(
    "body",
    [
        b"not-json",
        b"[]",
        b'{"ok": false}',
        b'{"ok": true}',
        b'{"ok": true, "cleaned": "1"}',
        b'{"ok": true, "cleaned": -1}',
        b'{"ok": true, "cleaned": true}',
        b'{"ok": true, "cleaned": 1, "busy": -1}',
        b'{"ok": true, "cleaned": 1, "busy": "0"}',
    ],
)
def test_reset_response_validation_marks_unconfirmed(body: bytes, monkeypatch):
    """无效结构、ok=false、非法计数统一转成 unconfirmed，不抛 ValueError 也不误报成功。"""
    client = HarnessBrokerClient("http://127.0.0.1:1", "tok")

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return body

    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: FakeResponse())
    with pytest.raises(broker.BrokerRequestUnconfirmed):
        client.reset_scope(1, "qa:1")


def test_reset_response_truncated_and_legacy_missing_busy(tmp_path: Path, monkeypatch):
    """截断响应（IncompleteRead）转 unconfirmed；旧版成功响应缺 busy 兼容为 0。"""
    import http.client

    client = HarnessBrokerClient("http://127.0.0.1:1", "tok")

    class TruncatedResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            raise http.client.IncompleteRead(b'{"ok": true, ', 100)

    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: TruncatedResponse())
    with pytest.raises(broker.BrokerRequestUnconfirmed):
        client.reset_scope(1, "qa:1")

    class LegacyResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return b'{"ok": true, "cleaned": 2}'

    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: LegacyResponse())
    result = client.reset_scope(1, "qa:1")
    assert result == (2, 0) and result.unconfirmed is False


def test_reset_invalid_response_does_not_fallback_local(tmp_path: Path, monkeypatch):
    """响应结构不对时 Broker 路径返回 unconfirmed，不触发本地删除。"""
    data_dir = tmp_path / "invalid_resp_data"
    store = SessionStore(harness_cache_root(data_dir))
    store.put(9, "qa:1", {"course_id": 9, "purpose": "qa:1", "profile_name": "p"})

    class BadResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return b"[]"

    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: BadResponse())
    broker.set_broker_env("http://127.0.0.1:1", "tok")
    try:
        result = broker.reset_scope_harness(data_dir, 9, "qa:1")
    finally:
        broker.clear_broker_env()
    assert result.unconfirmed is True and result == (0, 0, True)
    assert store.path_for(9, "qa:1").is_file()


def test_manual_course_reset_keeps_workspace(tmp_path: Path, monkeypatch):
    """手动重置课程/对话不删除可重建的课程工作区（本地 Broker 与本地降级两条路径都保留）。"""
    from lecture_analyzer.llm.harness.workspace import workspace_dir

    data_dir = tmp_path / "data"
    root = workspace_dir(data_dir, 7)
    root.mkdir(parents=True)
    marker = root / "INDEX.md"
    marker.write_text("workspace-cache", encoding="utf-8")
    monkeypatch.delenv(broker.BROKER_URL_ENV, raising=False)
    monkeypatch.delenv(broker.BROKER_TOKEN_ENV, raising=False)
    with start_temp_broker(data_dir):
        local_result = broker.reset_course_harness(data_dir, 7)
        assert local_result == (0, 0)
        assert marker.read_text(encoding="utf-8") == "workspace-cache"
        scope_result = broker.reset_scope_harness(data_dir, 7, "qa:1")
        assert scope_result == (0, 0)
        assert marker.read_text(encoding="utf-8") == "workspace-cache"
    # 无 Broker 的本地降级路径同样保留工作区
    fallback_result = broker.reset_course_harness(data_dir, 7)
    assert fallback_result == (0, 0)
    assert marker.read_text(encoding="utf-8") == "workspace-cache"


def test_delete_course_removes_workspace(tmp_path: Path, monkeypatch):
    """只有删除课程才删除课程工作区。"""
    from lecture_analyzer.course import CourseSettings
    from lecture_analyzer.library import Library
    from lecture_analyzer.llm.harness.workspace import workspace_dir
    from lecture_analyzer.pipeline.organize import delete_course

    monkeypatch.delenv(broker.BROKER_URL_ENV, raising=False)
    monkeypatch.delenv(broker.BROKER_TOKEN_ENV, raising=False)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    with Library(data_dir / "lecture.db") as library:
        course = library.add_course("药理学", CourseSettings(subject="药理学"))
        root = workspace_dir(data_dir, course.id)
        root.mkdir(parents=True)
        (root / "INDEX.md").write_text("workspace-cache", encoding="utf-8")
        delete_course(library, data_dir, course)
    assert not root.exists()


def test_delete_if_permission_error_reports_failure(tmp_path: Path, monkeypatch):
    """delete_if / 重置流程遇到 unlink PermissionError 时如实报告失败，不能把未删掉的映射计入成功数量。"""
    store = SessionStore(tmp_path / "cache")
    store.put(1, "qa:1", {"course_id": 1, "purpose": "qa:1", "profile_name": "p", "scope_epoch": 0})
    target = store.path_for(1, "qa:1")
    real_unlink = Path.unlink

    def deny_unlink(self, *args, **kwargs):
        if self == target:
            raise PermissionError("locked")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny_unlink)
    assert store.delete_if(
        1, "qa:1", expected_identity={"profile_name": "p", "scope_epoch": 0},
    ) is None
    assert store.get(1, "qa:1") is not None

    pool = HarnessPool(store)
    assert pool.reset_scope(1, "qa:1") == (0, 0)  # 删除失败不得计入成功数量、也不算忙碌
    assert store.get(1, "qa:1") is not None


def test_broker_send_json_ignores_client_disconnect_and_propagates_other_errors(caplog):
    """客户端已断开时 _send_json 忽略 ConnectionResetError/BrokenPipeError 并记 debug，其他异常照常抛出。"""
    class FailingWfile:
        def __init__(self, exc: BaseException, *, fail_on: int = 1) -> None:
            self._exc = exc
            self._fail_on = fail_on
            self.calls = 0

        def write(self, data: bytes) -> int:
            self.calls += 1
            if self.calls >= self._fail_on:
                raise self._exc
            return len(data)

    def make_handler(exc: BaseException, *, fail_on: int = 1) -> broker._BrokerHandler:
        handler = broker._BrokerHandler.__new__(broker._BrokerHandler)
        handler.request_version = "HTTP/1.1"
        handler.requestline = "POST /v1/complete HTTP/1.1"
        handler.client_address = ("127.0.0.1", 0)
        handler.wfile = FailingWfile(exc, fail_on=fail_on)
        return handler

    with caplog.at_level("DEBUG", logger="lecture_analyzer.llm.harness.broker"):
        # 在 end_headers() 阶段与正文回写阶段都覆盖断连异常
        make_handler(ConnectionResetError("peer reset"), fail_on=1)._send_json(200, {"ok": True})
        make_handler(BrokenPipeError("broken pipe"), fail_on=2)._send_json(200, {"ok": True})
    assert "客户端已断开" in caplog.text

    with pytest.raises(RuntimeError, match="unexpected write error"):
        make_handler(RuntimeError("unexpected write error"))._send_json(200, {"ok": True})
