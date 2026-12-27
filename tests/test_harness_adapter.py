"""本机 Harness 直连适配器单元测试（完全离线，使用假可执行文件与录制输出，不依赖真实登录）。"""

from __future__ import annotations

import json
import os
import sys
import textwrap
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel
from rich.console import Console
from typer.testing import CliRunner

from lecture_analyzer import cli, cli_common, dataflow, doctor
from lecture_analyzer.cli import app as cli_app
from lecture_analyzer.config import load_config
from lecture_analyzer.llm import (
    AudioPart,
    ContentBlockedError,
    FallbackProvider,
    HarnessChannel,
    ImagePart,
    LLMError,
    QuotaExhaustedError,
    RefusalError,
    TextPart,
    TruncatedOutputError,
    Usage,
)
from lecture_analyzer.llm.harness import HarnessCancelled, HarnessTransientError, broker, discovery, harness_slot, job
from lecture_analyzer.llm.harness.discovery import ResolvedCommand, clear_discovery_cache, resolve_harness_command
from lecture_analyzer.llm.harness.process import build_clean_env, clear_configured_env_vars, run_cli_process
from lecture_analyzer.llm.harness_adapter import HarnessProvider
from lecture_analyzer.llm.probe import _tiny_png
from lecture_analyzer.web import create_app

from .conftest import REPO_ROOT, FakeProvider, make_profile
from .test_web import BASE


class _SampleSchema(BaseModel):
    ok: bool
    answer: str


@pytest.fixture(autouse=True)
def _reset_harness_state(monkeypatch):
    clear_discovery_cache()
    clear_configured_env_vars()
    yield
    clear_discovery_cache()
    clear_configured_env_vars()


def _write_py_stub(folder: Path, name: str, body: str) -> tuple[Path, ResolvedCommand]:
    """创建 Python 假 CLI 脚本并返回可直接执行（不经 cmd.exe）的 ResolvedCommand。"""
    script = folder / name
    script.write_text(textwrap.dedent(body), encoding="utf-8")
    return script, ResolvedCommand(script, (sys.executable, str(script)), is_batch=False)


def _write_cmd_wrapper(folder: Path, name: str, py_script: Path) -> Path:
    """创建 Windows .cmd（或 POSIX shell）包装脚本，验证真实命令行启动与中文/空格路径。

    Windows 下与 npm 生成的 shim 一样用 `%~dp0` 引用同目录脚本：cmd.exe 按控制台 OEM 代码页（中文系统为 GBK）
    读取批处理文件内容，脚本正文里若硬编码 UTF-8 中文路径会被读成乱码，这是批处理文件本身的编码限制，
    与启动方式无关；`%~dp0` 在运行期展开，正文保持纯 ASCII。
    """
    if os.name == "nt":
        wrapper = folder / f"{name}.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "%~dp0{py_script.name}" %*\r\n', encoding="ascii")
    else:
        wrapper = folder / name
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{py_script}" "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
    return wrapper


# ---------- 1. 可执行文件发现与 Windows shim 解析 ----------


def test_discovery_explicit_command_does_not_fallback(tmp_path: Path, monkeypatch):
    fake_exe = tmp_path / "claude.exe"
    fake_exe.write_bytes(b"")
    monkeypatch.setattr("shutil.which", lambda name: str(fake_exe) if name == "claude" else None)

    missing = str(tmp_path / "does-not-exist.exe")
    assert resolve_harness_command("claude-code", missing, use_cache=False) is None
    found = resolve_harness_command("claude-code", str(fake_exe), use_cache=False)
    assert found is not None and found.executable == fake_exe
    assert resolve_harness_command("unknown-harness", use_cache=False) is None


def test_discovery_rejects_ps1_and_rewrites_npm_cmd_shims(tmp_path: Path, monkeypatch):
    if os.name != "nt":
        pytest.skip("仅测试 Windows npm .cmd shim 改写")

    ps1 = tmp_path / "claude.ps1"
    ps1.write_text("", encoding="utf-8")
    assert resolve_harness_command("claude-code", str(ps1), use_cache=False) is None

    # claude.cmd → 包内原生 claude.exe
    claude_cmd = tmp_path / "claude.cmd"
    claude_cmd.write_text("", encoding="utf-8")
    claude_native = tmp_path / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
    claude_native.parent.mkdir(parents=True)
    claude_native.write_bytes(b"")
    resolved_claude = resolve_harness_command("claude-code", str(claude_cmd), use_cache=False)
    assert resolved_claude is not None
    assert resolved_claude.executable == claude_native and not resolved_claude.is_batch

    # codex.cmd → 平台包内原生 codex.exe
    codex_cmd = tmp_path / "codex.cmd"
    codex_cmd.write_text("", encoding="utf-8")
    codex_native = (
        tmp_path / "node_modules" / "@openai" / "codex" / "node_modules" / "@openai"
        / "codex-win32-x64" / "vendor" / "x86_64-pc-windows-msvc" / "codex" / "codex.exe"
    )
    codex_native.parent.mkdir(parents=True)
    codex_native.write_bytes(b"")
    resolved_codex = resolve_harness_command("codex", str(codex_cmd), use_cache=False)
    assert resolved_codex is not None
    assert resolved_codex.executable == codex_native and not resolved_codex.is_batch


def test_discovery_uses_in_process_cache(tmp_path: Path, monkeypatch):
    calls = 0
    fake_exe = tmp_path / "agy.exe"
    fake_exe.write_bytes(b"")

    def fake_uncached(spec, cmd):
        nonlocal calls
        calls += 1
        return ResolvedCommand(fake_exe, (str(fake_exe),))

    monkeypatch.setattr(discovery, "_discover_uncached", fake_uncached)
    assert resolve_harness_command("antigravity") is not None
    assert resolve_harness_command("antigravity") is not None
    assert calls == 1
    clear_discovery_cache()
    assert resolve_harness_command("antigravity") is not None
    assert calls == 2


def test_discovery_does_not_cache_missing_cli(tmp_path: Path, monkeypatch):
    """U-9/D21③：未找到不缓存，装好 CLI 后重新渲染页面就能看到；找到的结果仍缓存。"""
    calls: list[str] = []
    first = ResolvedCommand(tmp_path / "agy.exe", (str(tmp_path / "agy.exe"),))
    second = ResolvedCommand(tmp_path / "agy-new.exe", (str(tmp_path / "agy-new.exe"),))
    state: dict[str, Any] = {"result": None}

    def fake_uncached(spec, cmd):
        calls.append("discover")
        return state["result"]

    monkeypatch.setattr(discovery, "_discover_uncached", fake_uncached)
    assert resolve_harness_command("antigravity") is None
    state["result"] = first
    assert resolve_harness_command("antigravity") == first  # 不需要清缓存就重新解析到
    assert calls == ["discover", "discover"]
    state["result"] = second
    assert resolve_harness_command("antigravity") == first  # 找到的结果已缓存
    assert calls == ["discover", "discover"]


# ---------- 2. 环境隔离与中文/空格路径 ----------


def test_clean_env_strips_relay_and_host_vars_but_keeps_login_and_proxy(tmp_path: Path):
    base = {
        "PATH": str(tmp_path),
        "ANTHROPIC_BASE_URL": "https://relay.invalid",
        "ANTHROPIC_API_KEY": "sk-relay",
        "OPENAI_BASE_URL": "https://relay.invalid/v1",
        "OPENAI_API_KEY": "sk-openai-relay",
        "GEMINI_API_KEY": "gm-relay",
        "GOOGLE_GEMINI_BASE_URL": "https://relay.invalid",
        "CLAUDE_MODEL": "relay-model",
        "GPT_MODEL": "relay-gpt",
        "CODEXHOST_THREAD_ID": "t-123",
        "CLAUDECODE": "1",
        "CUSTOM_RELAY_KEY": "secret-val",
        "CODEX_HOME": r"C:\Users\demo\.codex",
        "CLAUDE_CONFIG_DIR": r"C:\Users\demo\.claude",
        "HTTPS_PROXY": "http://127.0.0.1:7890",
        "HTTP_PROXY": "http://127.0.0.1:7890",
        "NO_PROXY": "localhost,127.0.0.1",
        "SSL_CERT_FILE": r"C:\certs\ca.pem",
        "NODE_EXTRA_CA_CERTS": r"C:\certs\extra.pem",
    }
    env = build_clean_env(
        base_env=base,
        extra_strip_vars=("CUSTOM_RELAY_KEY",),
        extra_env={"HTTPS_PROXY": "http://127.0.0.1:9999", "MY_CUSTOM": "ok"},
    )
    for forbidden in (
        "ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_KEY",
        "GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL", "CLAUDE_MODEL", "GPT_MODEL",
        "CODEXHOST_THREAD_ID", "CLAUDECODE", "CUSTOM_RELAY_KEY",
    ):
        assert forbidden not in env
    assert env["CODEX_HOME"] == r"C:\Users\demo\.codex"
    assert env["CLAUDE_CONFIG_DIR"] == r"C:\Users\demo\.claude"
    assert env["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:9999"  # options.env 最后叠加
    assert env["SSL_CERT_FILE"] == r"C:\certs\ca.pem"
    assert env["NODE_EXTRA_CA_CERTS"] == r"C:\certs\extra.pem"
    assert env["MY_CUSTOM"] == "ok"
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert env["NO_COLOR"] == "1"


def test_clean_env_strips_broker_vars_but_worker_inherits_them():
    broker.set_broker_env("http://127.0.0.1:1", "secret-token")
    try:
        clean = build_clean_env()
        # Harness CLI 子进程不得继承 Broker 令牌
        assert "LEC_HARNESS_BROKER_URL" not in clean
        assert "LEC_HARNESS_BROKER_TOKEN" not in clean
        # worker 子进程由 job_runner 以 env={**os.environ, ...} 启动，仍保留 Broker 变量供其回连
        assert os.environ.get("LEC_HARNESS_BROKER_URL") == "http://127.0.0.1:1"
        assert os.environ.get("LEC_HARNESS_BROKER_TOKEN") == "secret-token"
    finally:
        broker.clear_broker_env()


def test_complete_entry_clears_stale_ack(tmp_path: Path, monkeypatch):
    """generate_structured 首轮校验失败、第二轮走本地回落时，不能残留首轮 ack 推进 last_seen_turn_id。"""
    broker._LAST_ACK.value = {"course_id": 7, "purpose": "qa:1", "request_id": "stale"}
    provider = _claude_provider(tmp_path, monkeypatch, stub_mode="text")
    provider._complete([TextPart("hi")], system=None, schema=None, effort=None, max_tokens=100)
    assert broker.pop_last_ack() is None


def test_qa_workspace_hint_only_when_workspace_mounted():
    """qa_system_with_workspace 的第三个参数是「工作区是否真的挂载」，不再由档案开关单独推断。"""
    from lecture_analyzer.llm.harness.workspace import wrap_workspace_hint
    from lecture_analyzer.pipeline.qa import WORKSPACE_HINT, qa_system_with_workspace

    claude = HarnessChannel(name="c", harness="claude-code", model="opus", workspace_access=True)
    base = "SYS"
    expected = base + wrap_workspace_hint(WORKSPACE_HINT)
    assert qa_system_with_workspace(base, claude, True) == expected
    assert qa_system_with_workspace(base, claude, False) == base  # 没挂载（无 thread/无 Broker/同步失败等）不追加
    assert qa_system_with_workspace(base, make_profile(name="api", adapter="anthropic", model="x"), True) == expected
    scoped = qa_system_with_workspace(base, claude, True, lecture_seq=4)
    assert "lectures/04_*/" in scoped


def test_strip_workspace_hints_only_removes_marked_suffix():
    """H-8：只处理文本末尾的专用标记段；原文里的提示文案或已有标记对及后续内容完整保留。"""
    from lecture_analyzer.llm.harness.workspace import (
        SCOPED_WORKSPACE_HINT, WORKSPACE_CANDIDATES_NOTE, WORKSPACE_HINT,
        sanitize_workspace_hints, strip_workspace_hints, unwrap_workspace_hints, wrap_workspace_hint,
    )

    user_system = (
        "用户系统提示开头\n\n" + WORKSPACE_HINT + "用户系统提示后续原文\n\n"
        + SCOPED_WORKSPACE_HINT.format(seq=4) + "用户系统提示结尾原文"
    )
    user_question = (
        "用户问题开头\n\n" + WORKSPACE_CANDIDATES_NOTE + "`lectures/01_测试/转写.txt`\n用户问题后续原文"
    )
    system, parts = strip_workspace_hints(user_system, [TextPart(user_question)])
    assert system == user_system and [part.text for part in parts] == [user_question]
    system_u, parts_u = unwrap_workspace_hints(user_system, [TextPart(user_question)])
    assert system_u == user_system and [part.text for part in parts_u] == [user_question]

    # 原文先有一对完整标记和后续文字，再追加 QA 段：strip/unwrap 都只动最后一段
    original_system = "user" + wrap_workspace_hint(WORKSPACE_HINT) + "后续系统原文"
    qa_system = original_system + wrap_workspace_hint(WORKSPACE_HINT)
    original_question = "问题" + wrap_workspace_hint(WORKSPACE_CANDIDATES_NOTE + "`old.md`") + "问题后续原文"
    qa_question = original_question + wrap_workspace_hint(WORKSPACE_CANDIDATES_NOTE + "`new.md`")
    trailing = TextPart("后面的其他 part 原文")
    stripped_system, stripped_parts = strip_workspace_hints(
        qa_system, [TextPart(qa_question), trailing]
    )
    assert stripped_system == original_system
    assert [part.text for part in stripped_parts] == [original_question, trailing.text]
    assert stripped_parts[1] is trailing  # 其他 part 原样不变（同一对象）
    unwrapped_system, unwrapped_parts = unwrap_workspace_hints(
        qa_system, [TextPart(qa_question), trailing]
    )
    assert unwrapped_system == original_system + "\n\n" + WORKSPACE_HINT
    assert [part.text for part in unwrapped_parts] == [
        original_question + "\n\n" + WORKSPACE_CANDIDATES_NOTE + "`new.md`", trailing.text,
    ]
    assert unwrapped_parts[1] is trailing

    # 统一入口：挂载 = unwrap，未挂载 = strip
    assert sanitize_workspace_hints(qa_system, [TextPart(qa_question)], mounted=True)[0] == unwrapped_system
    assert sanitize_workspace_hints(qa_system, [TextPart(qa_question)], mounted=False)[0] == original_system

    # 真实附加段带标记时精确剥离/还原，原文（即使本身含提示文案）保持不变
    base_system = "用户系统提示\n\n" + WORKSPACE_HINT + "原文末尾"
    base_question = "用户问题\n\n" + WORKSPACE_CANDIDATES_NOTE + "原文末尾"
    marked_system = base_system + wrap_workspace_hint(WORKSPACE_HINT)
    marked_question = base_question + wrap_workspace_hint(WORKSPACE_CANDIDATES_NOTE + "`materials/x/pages.md`")
    system2, parts2 = strip_workspace_hints(marked_system, [TextPart(marked_question)])
    assert system2 == base_system and [part.text for part in parts2] == [base_question]
    system3, parts3 = unwrap_workspace_hints(marked_system, [TextPart(marked_question)])
    assert system3 == base_system + "\n\n" + WORKSPACE_HINT
    assert [part.text for part in parts3] == [base_question + "\n\n" + WORKSPACE_CANDIDATES_NOTE + "`materials/x/pages.md`"]


def test_acp_prompt_workspace_guard_only_when_has_workspace():
    """H-8：ACP 的工作区规则由驱动显式传入 has_workspace 决定，不再只看档案里的 workspace_access。"""
    from lecture_analyzer.llm.harness import HarnessRequest
    from lecture_analyzer.llm.harness.acp import _build_prompt_blocks
    from lecture_analyzer.llm.harness.guards import harness_guard

    profile = HarnessChannel(name="a", harness="antigravity", model="m", workspace_access=True)
    request = HarnessRequest(profile=profile, parts=[TextPart("hi")], system=None, schema=None, effort=None,
                             max_tokens=100)

    def prompt_text(has_workspace: bool) -> str:
        blocks = _build_prompt_blocks(request, has_workspace=has_workspace)
        return "\n".join(str(block.get("text", "")) for block in blocks if block.get("type") == "text")

    with_guard = prompt_text(True)
    without_guard = prompt_text(False)
    workspace_guard = harness_guard("workspace")
    none_guard = harness_guard("none")
    assert workspace_guard in with_guard and workspace_guard not in without_guard
    assert none_guard in without_guard and none_guard not in with_guard


def test_persistent_acp_workspace_flag_matches_cwd(tmp_path: Path):
    """H-8：常驻 ACP 提示里的工作区规则与 _cwd() 使用同一个判断；目录不存在时退回临时目录。"""
    from lecture_analyzer.llm.harness.acp import AGY_SPEC
    from lecture_analyzer.llm.harness.acp_persistent import AcpPersistentSession

    channel = HarnessChannel(name="a", harness="antigravity", model="m", workspace_access=True)
    resolved = ResolvedCommand(tmp_path / "agy.exe", (str(tmp_path / "agy.exe"),))
    workspace = tmp_path / "workspace"
    session = AcpPersistentSession(AGY_SPEC, resolved, channel, {}, "sid", workspace_dir=workspace)
    assert session._has_workspace() is False and session._cwd() == "."
    workspace.mkdir()
    assert session._has_workspace() is True and session._cwd() == str(workspace)


def test_doctor_bundle_never_leaks_broker_token(tmp_path: Path):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("[paths]\ndata_dir = \"data\"\n", encoding="utf-8")
    token = "BROKER-TOKEN-9f8e7d6c5b4a3f2e"
    broker.set_broker_env("http://127.0.0.1:1", token)
    try:
        report = doctor.run_doctor(cfg_path)
        zip_data = doctor.bundle_bytes(report)
        assert token.encode("utf-8") not in zip_data
    finally:
        broker.clear_broker_env()


def test_cmd_shim_handles_chinese_and_spaces_in_paths(tmp_path: Path):
    folder = tmp_path / "中文 目录"
    folder.mkdir()
    py_script = folder / "echo_arg.py"
    py_script.write_text(
        "import sys, json; print(json.dumps({'argv': sys.argv[1:], 'stdin': sys.stdin.read()}, ensure_ascii=False))\n",
        encoding="utf-8",
    )
    wrapper = _write_cmd_wrapper(folder, "测试 包装", py_script)
    resolved = ResolvedCommand(wrapper, (str(wrapper),), is_batch=(os.name == "nt"))
    # 覆盖 cmd.exe 元字符：% 变量展开、引号、管道/重定向、延迟展开、空参数与结尾反斜杠都必须原样到达
    args = ["--flag", "中文 参数 值", "50%", "%PATH%", 'a"b', "x&y", "p|q", "c^d", "!x!", "(1) <2>",
            'model_instructions_file="C:/a b/指令.md"', "", "tail\\"]
    res = run_cli_process(
        resolved,
        args,
        cwd=folder,
        env=build_clean_env(),
        stdin_text="你好，课程录音分析",
        timeout_s=15,
    )
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["argv"] == args
    assert data["stdin"] == "你好，课程录音分析"


# ---------- 3. Claude Code 驱动测试 ----------


_CLAUDE_STUB = """
import json, os, pathlib, sys

args = sys.argv[1:]
mode = os.environ.get("STUB_MODE", "text")
raw_stdin = sys.stdin.read()

# 记录入参与环境供断言
dump = os.environ.get("STUB_DUMP")
if dump:
    sys_file = args[args.index("--system-prompt-file") + 1] if "--system-prompt-file" in args else ""
    pathlib.Path(dump).write_text(json.dumps({
        "args": args,
        "system_text": pathlib.Path(sys_file).read_text("utf-8") if sys_file and pathlib.Path(sys_file).is_file() else "",
        "stdin": json.loads(raw_stdin) if raw_stdin.strip() else None,
        "env_anthropic_base": os.environ.get("ANTHROPIC_BASE_URL"),
        "env_max_out": os.environ.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS"),
        "env_proxy": os.environ.get("HTTPS_PROXY"),
    }, ensure_ascii=False), encoding="utf-8")

if mode == "text":
    stub_text = os.environ.get("STUB_TEXT", "MARKER_OK")
    print(json.dumps({"type": "system", "subtype": "init", "tools": [], "mcp_servers": []}))
    print(json.dumps({
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "text", "text": stub_text}], "stop_reason": "end_turn"},
    }))
    print(json.dumps({
        "type": "result", "subtype": "success", "is_error": False, "stop_reason": "end_turn",
        "result": stub_text,
        "usage": {"input_tokens": 10, "cache_creation_input_tokens": 20, "cache_read_input_tokens": 30, "output_tokens": 7},
    }))
elif mode == "structured":
    print(json.dumps({
        "type": "result", "subtype": "success", "is_error": False, "stop_reason": "tool_use",
        "structured_output": {"ok": True, "answer": "红色"},
        "usage": {"input_tokens": 50, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 10, "output_tokens": 12},
    }))
elif mode == "refusal":
    print(json.dumps({
        "type": "assistant",
        "message": {"role": "assistant", "content": [], "stop_reason": "refusal", "stop_details": {"category": "bio"}},
    }))
    print(json.dumps({
        "type": "result", "subtype": "success", "is_error": False, "stop_reason": "refusal",
        "usage": {"input_tokens": 15, "output_tokens": 0},
    }))
elif mode == "max_tokens":
    print(json.dumps({
        "type": "result", "subtype": "error_max_tokens", "is_error": False, "stop_reason": "max_tokens",
        "result": '{"ok": true, "ans',
        "usage": {"input_tokens": 100, "output_tokens": 2048},
    }))
elif mode == "quota":
    print(json.dumps({
        "type": "rate_limit_event",
        "rate_limit_info": {"status": "rejected", "resetsAt": 1796150400, "rateLimitType": "five_hour"},
    }))
    print(json.dumps({
        "type": "result", "subtype": "error", "is_error": True,
        "result": "You've hit your limit",
        "usage": {"input_tokens": 3, "output_tokens": 0},
    }))
    sys.exit(1)
elif mode == "auth":
    sys.stderr.write("Not logged in · Please run claude auth login\\n")
    sys.exit(1)
elif mode == "transient_once":
    marker = pathlib.Path(os.environ["STUB_RETRY_FILE"])
    if not marker.exists():
        marker.write_text("1", encoding="utf-8")
        sys.stderr.write("HTTP 503 Service Unavailable\\n")
        sys.exit(1)
    print(json.dumps({
        "type": "result", "subtype": "success", "is_error": False, "stop_reason": "end_turn",
        "result": "RECOVERED",
        "usage": {"input_tokens": 5, "output_tokens": 2},
    }))
"""


def _claude_provider(tmp_path: Path, monkeypatch, *, stub_mode: str = "text", extra_env: dict[str, str] | None = None, **overrides) -> HarnessProvider:
    _, resolved = _write_py_stub(tmp_path, "fake_claude.py", _CLAUDE_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "claude-code" else None,
    )
    opts = {"harness": "claude-code", "env": {"STUB_MODE": stub_mode, **(extra_env or {})}}
    if "options" in overrides:
        opts.update(overrides.pop("options"))
    profile = HarnessChannel(
        name="claude_local",
        model="opus",
        vision=True,
        audio=False,
        structured="json_schema",
        supports_effort=True,
        max_output=4096,
        **opts,
        **overrides,
    )
    return HarnessProvider(profile)


def test_claude_driver_locks_argv_env_isolation_long_prompt_and_image(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    dump_file = tmp_path / "dump.json"

    provider = _claude_provider(tmp_path, monkeypatch, stub_mode="structured", extra_env={"STUB_DUMP": str(dump_file)})
    long_text = "课程转写内容" * 20_000  # 12 万字，远超 Windows 32KB 命令行上限
    result = provider.generate_structured(
        [TextPart(long_text), ImagePart(_tiny_png(), "image/png")],
        _SampleSchema,
        system="请携带自定义系统指令",
        effort="high",
        max_tokens=3000,
    )
    assert result.output == _SampleSchema(ok=True, answer="红色")
    assert result.usage == Usage(input_tokens=60, output_tokens=12, cache_read_tokens=10)

    captured = json.loads(dump_file.read_text("utf-8"))
    argv = captured["args"]
    # 锁定核心隔离与协议参数，严禁传入 --bare
    assert "--bare" not in argv
    for flag in ("-p", "--safe-mode", "--strict-mcp-config", "--disable-slash-commands",
                 "--no-session-persistence", "--system-prompt-file", "--json-schema"):
        assert flag in argv
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--permission-prompts") + 1] == "none"
    assert argv[argv.index("--effort") + 1] == "high"
    from lecture_analyzer.llm.harness.guards import HEADER, harness_guard

    assert captured["system_text"].startswith(HEADER)
    assert captured["system_text"].startswith(harness_guard("none", "StructuredOutput"))
    assert captured["system_text"].endswith("请携带自定义系统指令")
    assert "请携带自定义系统指令" in captured["system_text"]
    assert captured["env_anthropic_base"] is None
    assert captured["env_proxy"] == "http://127.0.0.1:7890"
    assert captured["env_max_out"] == "3000"
    content = captured["stdin"]["message"]["content"]
    assert content[0]["type"] == "text" and len(content[0]["text"]) == len(long_text)
    assert content[1]["type"] == "image" and content[1]["source"]["media_type"] == "image/png"


def test_claude_driver_text_usage_and_errors(tmp_path: Path, monkeypatch):
    # 纯文本 + cache_creation/cache_read 合并记账
    p_text = _claude_provider(tmp_path, monkeypatch, stub_mode="text")
    res = p_text.generate_text([TextPart("hi")], system="sys", effort="low")
    assert res.output == "MARKER_OK"
    assert res.usage == Usage(input_tokens=60, output_tokens=7, cache_read_tokens=30)

    # 音频直接被基类拒绝
    with pytest.raises(LLMError, match="audio = false"):
        p_text.generate_text([AudioPart(b"abc", "audio/mp3")])

    # list_remote_models 明确不支持
    with pytest.raises(NotImplementedError):
        p_text.list_remote_models()

    # 拒答
    p_refusal = _claude_provider(tmp_path, monkeypatch, stub_mode="refusal")
    with pytest.raises(RefusalError) as exc_info:
        p_refusal.generate_text([TextPart("hi")])
    assert exc_info.value.category == "bio" and exc_info.value.usage.input_tokens == 15

    # max_tokens 截断：Claude 能设置输出上限，文案提示调大 max_output
    p_trunc = _claude_provider(tmp_path, monkeypatch, stub_mode="max_tokens")
    with pytest.raises(TruncatedOutputError, match="被截断") as trunc_info:
        p_trunc.generate_structured([TextPart("hi")], _SampleSchema)
    assert "调大档案「claude_local」的 max_output" in str(trunc_info.value)
    assert "调低本步骤的 effort" in str(trunc_info.value)

    # 订阅额度耗尽（未配备用模型时提示配置 fallback）
    p_quota = _claude_provider(tmp_path, monkeypatch, stub_mode="quota")
    with pytest.raises(QuotaExhaustedError, match="options.fallback") as qinfo:
        p_quota.generate_text([TextPart("hi")])
    assert qinfo.value.reset_at != ""

    # 未登录
    p_auth = _claude_provider(tmp_path, monkeypatch, stub_mode="auth")
    with pytest.raises(LLMError, match="claude auth login"):
        p_auth.generate_text([TextPart("hi")])


def test_claude_driver_retries_transient_error(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("lecture_analyzer.llm.base.RETRY_DELAYS", (0.01,))
    retry_file = tmp_path / "retry.flag"
    provider = _claude_provider(
        tmp_path, monkeypatch, stub_mode="transient_once", extra_env={"STUB_RETRY_FILE": str(retry_file)}
    )
    res = provider.generate_text([TextPart("hi")])
    assert res.output == "RECOVERED"


# ---------- 4. Antigravity ACP 驱动测试 ----------


_AGY_STUB = """
import json, os, pathlib, sys

args = sys.argv[1:]
mode = os.environ.get("STUB_MODE", "ok")
log_path = os.environ.get("STUB_LOG")

def log(entry):
    if log_path:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\\n")

if args and args[0] == "models":
    print("Fetching available models...")
    print("gemini-4-neon-high\\tGemini 4 Neon (High)")
    print("gemini-4-neon-low\\tGemini 4 Neon (Low)")
    print("claude-opus-5-5-high\\tClaude Opus 5.5 (High)")
    print("claude-opus-5-5-low\\tClaude Opus 5.5 (Low)")
    print("solo-model-medium\\tSolo Model (Medium)")
    sys.exit(0)

if args and args[0] == "conversations":
    log({"cleanup_args": args})
    sys.exit(0)

log({"acp_args": args})
current_model = "gemini-4-neon"
current_mode = "auto"
SID = "550e8400-e29b-41d4-a716-446655440000"

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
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
        log({"session_new": params})
        if mode == "session_new_error":
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "init session failed"}})
            continue
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "sessionId": SID,
            "configOptions": [
                {"id": "mode", "currentValue": current_mode, "options": [{"value": "default"}, {"value": "auto"}]},
                {"id": "model", "currentValue": current_model, "options": [{"value": "gemini-4-neon"}, {"value": "claude-opus-5-5"}]},
                {"id": "thought_level", "currentValue": "high", "options": [{"value": "low"}, {"value": "medium"}, {"value": "high"}, {"value": "xhigh"}]},
            ],
        }})
    elif method == "session/set_mode":
        current_mode = params.get("modeId")
        log({"set_mode": current_mode})
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/set_model":
        if mode == "set_model_error":
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}})
            continue
        current_model = params.get("modelId")
        log({"set_model": current_model})
        thoughts = [{"value": "low"}, {"value": "medium"}, {"value": "high"}] if current_model == "claude-opus-5-5" else [{"value": "low"}, {"value": "medium"}, {"value": "high"}, {"value": "xhigh"}]
        send({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": [
            {"id": "model", "currentValue": current_model, "options": [{"value": "gemini-4-neon"}, {"value": "claude-opus-5-5"}]},
            {"id": "thought_level", "currentValue": "medium", "options": thoughts},
        ]}})
    elif method == "session/set_config_option":
        cid, val = params.get("configId"), params.get("value")
        log({"set_config": [cid, val]})
        if cid == "model":
            current_model = val
        thoughts = [{"value": "low"}, {"value": "medium"}, {"value": "high"}] if current_model == "claude-opus-5-5" else [{"value": "low"}, {"value": "medium"}, {"value": "high"}, {"value": "xhigh"}]
        send({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": [
            {"id": "model", "currentValue": current_model, "options": [{"value": "gemini-4-neon"}, {"value": "claude-opus-5-5"}]},
            {"id": "thought_level", "currentValue": val if cid == "thought_level" else "medium", "options": thoughts},
        ]}})
    elif method == "session/prompt":
        log({"prompt_parts": [{"type": p.get("type"), "len": len(p.get("text", p.get("data", "")))} for p in params.get("prompt", [])],
             "prompt_text": "".join(p.get("text", "") for p in params.get("prompt", []) if p.get("type") == "text")})
        if mode in ("permission_and_ok", "set_model_error"):
            # 模拟服务端发权限申请和提问请求，验证客户端自动拒绝
            send({"jsonrpc": "2.0", "id": 500, "method": "session/request_permission", "params": {"tool": "run_command"}})
            perm_resp = json.loads(sys.stdin.readline())
            log({"perm_resp": perm_resp})
            send({"jsonrpc": "2.0", "id": 501, "method": "elicitation/create", "params": {"question": "confirm?"}})
            elic_resp = json.loads(sys.stdin.readline())
            log({"elic_resp": elic_resp})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": SID, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": '{"ok": true, '}}}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": SID, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": '"answer": "蓝"}'}}}})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 100, "cachedReadTokens": 20, "cachedWriteTokens": 5, "outputTokens": 18}}})
        elif mode == "max_tokens":
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": SID, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "partial"}}}})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "max_tokens", "usage": {"inputTokens": 10, "outputTokens": 50}}})
        elif mode == "refusal":
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "refusal", "usage": {"inputTokens": 10, "outputTokens": 0}}})
        elif mode == "quota_rpc_error":
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "Quota exceeded. Resets in 3 hours"}})
        elif mode == "warning_chunk":
            partial = os.environ.get("STUB_PARTIAL_TEXT", "")
            if partial:
                send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": SID, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": partial}}}})
            warn_text = os.environ.get("STUB_WARNING", "")
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": SID, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": warn_text}}}})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 100995, "outputTokens": 0, "cachedReadTokens": 0, "cachedWriteTokens": 0}}})
        elif mode == "warning_sequence":
            chunks = json.loads(os.environ.get("STUB_CHUNKS", "[]"))
            for chunk in chunks:
                send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": SID, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": chunk}}}})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 10, "outputTokens": 1}}})
        elif mode == "prompt_timeout":
            import time
            time.sleep(5)
        elif mode == "audio_check":
            import re
            texts = [p.get("text", "") for p in params.get("prompt", []) if p.get("type") == "text"]
            joined = chr(10).join(texts)
            m = re.search(r"\\[音频附件 1（([^）]+)）：([^\\]]+)\\]", joined)
            audio_path = m.group(2) if m else ""
            exists_now = os.path.isfile(audio_path) if audio_path else False
            size_now = os.path.getsize(audio_path) if exists_now else -1
            log({"audio_path": audio_path, "audio_mime": m.group(1) if m else "", "exists_now": exists_now, "size_now": size_now, "has_read_file_guard": "read_file" in joined})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": SID, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": '{"ok": true, "answer": "音频已读"}'}}}})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 42, "outputTokens": 9}}})
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
        break
"""


def _agy_provider(tmp_path: Path, monkeypatch, *, stub_mode: str = "permission_and_ok", model: str = "claude-opus-5-5", log_path: Path | None = None, cleanup: bool = True, extra_env: dict[str, str] | None = None, timeout_s: float = 600.0, workspace_access: bool = False) -> HarnessProvider:
    _, resolved = _write_py_stub(tmp_path, "fake_agy.py", _AGY_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "antigravity" else None,
    )
    env_map = {"STUB_MODE": stub_mode, **(extra_env or {})}
    if log_path is not None:
        env_map["STUB_LOG"] = str(log_path)
    profile = HarnessChannel(
        name="agy_claude",
        harness="antigravity",
        model=model,
        vision=True,
        structured="prompt",
        supports_effort=True,
        timeout_s=timeout_s,
        cleanup_conversation=cleanup,
        workspace_access=workspace_access,
        env=env_map,
    )
    return HarnessProvider(profile)


def test_stateless_agy_never_injects_workspace_guard(tmp_path: Path, monkeypatch):
    """H-8：无状态 ACP 的 cwd 永远是空临时目录，即使勾了 workspace_access 也不得注入工作区规则。"""
    from lecture_analyzer.llm.harness.guards import harness_guard

    log_path = tmp_path / "agy.jsonl"
    provider = _agy_provider(tmp_path, monkeypatch, stub_mode="permission_and_ok", log_path=log_path,
                             cleanup=False, workspace_access=True)
    provider.generate_text([TextPart("hi")])
    records = [json.loads(line) for line in log_path.read_text("utf-8").splitlines()]
    prompt_text = next(r["prompt_text"] for r in records if "prompt_text" in r)
    assert harness_guard("workspace") not in prompt_text
    assert harness_guard("none") in prompt_text
    assert "本会话带只读课程工作区" not in prompt_text
    assert "不调用任何工具" in prompt_text


def test_agy_acp_full_handshake_permission_reject_effort_clamp_and_cleanup(tmp_path: Path, monkeypatch):
    log_path = tmp_path / "agy.jsonl"
    provider = _agy_provider(tmp_path, monkeypatch, model="claude-opus-5-5", log_path=log_path, cleanup=True)
    result = provider.generate_structured(
        [TextPart("看图答题"), ImagePart(_tiny_png(), "image/png")],
        _SampleSchema,
        system="只返回 JSON",
        effort="max",  # claude-opus-5-5 仅支持 low/medium/high，应自动夹紧为 high
    )
    assert result.output == _SampleSchema(ok=True, answer="蓝")
    assert result.usage == Usage(input_tokens=125, output_tokens=18, cache_read_tokens=20)

    records = [json.loads(line) for line in log_path.read_text("utf-8").splitlines()]
    assert any("--sandbox" in r.get("acp_args", []) and "--include-default-customizations=false" in r.get("acp_args", []) for r in records)
    assert any(r.get("set_mode") == "default" for r in records)
    assert any(r.get("set_model") == "claude-opus-5-5" for r in records)  # 优先 session/set_model
    assert any(r.get("set_config") == ["thought_level", "high"] for r in records)
    # 权限和提问请求均被客户端拒绝
    assert any(r.get("perm_resp", {}).get("result") == {"outcome": {"outcome": "cancelled"}} for r in records)
    assert any(r.get("elic_resp", {}).get("result") == {"action": "cancel"} for r in records)
    # 临时会话清理被调用
    assert any(r.get("cleanup_args") == ["conversations", "clean", "--yes", "550e8400-e29b-41d4-a716-446655440000"] for r in records)


def test_agy_set_model_falls_back_to_set_config_option(tmp_path: Path, monkeypatch):
    log_path = tmp_path / "agy.jsonl"
    provider = _agy_provider(tmp_path, monkeypatch, stub_mode="set_model_error", model="claude-opus-5-5",
                             log_path=log_path, cleanup=False)
    result = provider.generate_structured(
        [TextPart("看图答题"), ImagePart(_tiny_png(), "image/png")], _SampleSchema, system="只返回 JSON"
    )
    assert result.output == _SampleSchema(ok=True, answer="蓝")
    records = [json.loads(line) for line in log_path.read_text("utf-8").splitlines()]
    assert not any("set_model" in r for r in records)  # set_model 未成功
    assert any(r.get("set_config") == ["model", "claude-opus-5-5"] for r in records)  # 回退 set_config_option


def test_agy_models_parsing_and_error_mapping(tmp_path: Path, monkeypatch):
    provider = _agy_provider(tmp_path, monkeypatch, cleanup=False)
    assert provider.list_remote_models() == ["claude-opus-5-5", "gemini-4-neon", "solo-model-medium"]

    with pytest.raises(TruncatedOutputError) as agy_trunc:
        _agy_provider(tmp_path, monkeypatch, stub_mode="max_tokens", cleanup=False).generate_text([TextPart("hi")])
    # ACP 不接受本程序设置的输出上限：文案不能叫用户「调大」
    assert "调大" not in str(agy_trunc.value) and "CLI 自身的上限截断" in str(agy_trunc.value)
    with pytest.raises(RefusalError):
        _agy_provider(tmp_path, monkeypatch, stub_mode="refusal", cleanup=False).generate_text([TextPart("hi")])
    with pytest.raises(QuotaExhaustedError, match="重置时间"):
        _agy_provider(tmp_path, monkeypatch, stub_mode="quota_rpc_error", cleanup=False).generate_text([TextPart("hi")])


@pytest.mark.parametrize(
    ("warning_text", "expected_exc", "expected_reset"),
    [
        (
            "\n⚠ agent executor error: generating and executing: A response attempt was blocked by content safety filters\nOutput retries exhausted after 4 attempts\n",
            ContentBlockedError,
            "",
        ),
        (
            "⚠ RESOURCE_EXHAUSTED (code 429): Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 4h11m54s.",
            QuotaExhaustedError,
            "Resets in 4h11m54s",
        ),
        (
            "⚠ RESOURCE_EXHAUSTED (code 429): Third-party quota reached. Please switch to Gemini models or upgrade your subscription to increase your limits. Resets in 47h40m26s.",
            QuotaExhaustedError,
            "Resets in 47h40m26s",
        ),
    ],
)
@pytest.mark.parametrize("partial_text", ["", "部分正文片段\n"])
def test_agy_executor_error_warning_chunks_are_classified_and_not_returned_as_answer(
    tmp_path: Path, monkeypatch, warning_text: str, expected_exc: type[LLMError], expected_reset: str, partial_text: str
):
    provider = _agy_provider(
        tmp_path,
        monkeypatch,
        stub_mode="warning_chunk",
        cleanup=False,
        extra_env={"STUB_WARNING": warning_text, "STUB_PARTIAL_TEXT": partial_text},
    )
    with pytest.raises(expected_exc) as exc_info:
        provider.generate_text([TextPart("hi")])
    assert exc_info.value.usage == Usage(input_tokens=100995, output_tokens=0, cache_read_tokens=0)
    if expected_reset:
        assert isinstance(exc_info.value, QuotaExhaustedError)
        assert exc_info.value.reset_at == expected_reset


def test_agy_informational_warning_chunk_is_ignored_and_logged(tmp_path: Path, monkeypatch, caplog):
    provider = _agy_provider(
        tmp_path,
        monkeypatch,
        stub_mode="warning_chunk",
        cleanup=False,
        extra_env={
            "STUB_WARNING": "  ⚠ 提示：当前已启用精简上下文模式\n",
            "STUB_PARTIAL_TEXT": "正常回答",
        },
    )
    with caplog.at_level("DEBUG", logger="lecture_analyzer.llm.harness.antigravity"):
        res = provider.generate_text([TextPart("hi")])
    assert res.output == "正常回答"
    assert "⚠" not in res.output
    assert "Antigravity ACP 执行器提示" in caplog.text


def test_agy_warning_sequence_keeps_body_and_classifies_only_candidates(tmp_path: Path, monkeypatch, caplog):
    """H-10：按原始分块边界区分执行器错误、信息提示与正文，不吞正文里的 ⚠ 提醒。"""

    def run(chunks: list[str]) -> str:
        provider = _agy_provider(
            tmp_path,
            monkeypatch,
            stub_mode="warning_sequence",
            cleanup=False,
            extra_env={"STUB_CHUNKS": json.dumps(chunks, ensure_ascii=False)},
        )
        return provider.generate_text([TextPart("hi")]).output

    # 首块正文看起来像 ⚠ 提示，但不是执行器错误或已知信息提示：保留
    assert run(["⚠ 注意：青霉素禁忌", "后续正文"]) == "⚠ 注意：青霉素禁忌后续正文"
    assert run(["⚠ 注意：HTTP error 404 表示资源不存在", "正文"]) == "⚠ 注意：HTTP error 404 表示资源不存在正文"
    # JSON 字符串跨块出现 ⚠：不当作执行器消息，整段保留
    assert run(['{"note": "', '⚠ HTTP error 404"}']) == '{"note": "⚠ HTTP error 404"}'

    # 单独的 RESOURCE_EXHAUSTED 且正文为空：判为额度错误
    with pytest.raises(QuotaExhaustedError):
        run(["⚠ RESOURCE_EXHAUSTED (code 429)"])

    # 开头的信息性提示移除并记日志，后面正文照常返回
    with caplog.at_level("DEBUG", logger="lecture_analyzer.llm.harness.antigravity"):
        assert run(["⚠ Model fallback to backup model", '{"ok": true}']) == '{"ok": true}'
    assert "ACP 执行器提示" in caplog.text

    # 开头执行器错误但正文非空且错误不是最后一块：只记日志，答案照常有效
    caplog.clear()
    with caplog.at_level("WARNING", logger="lecture_analyzer.llm.harness.antigravity"):
        assert run(["⚠ RESOURCE_EXHAUSTED (code 429)", "正常回答"]) == "正常回答"
    assert "未判失败" in caplog.text

    # 错误是最后一块（前面正文以换行结束）：仍判失败
    with pytest.raises(QuotaExhaustedError):
        run(["前面的正文\n", "⚠ RESOURCE_EXHAUSTED (code 429)"])


def test_agy_cleans_up_conversation_on_failure_after_session_created(tmp_path: Path, monkeypatch):
    # 1. 拒答 / 执行器错误 / RPC 错误 / 超时均在拿到 sessionId 后触发清理
    for idx, (mode, exc_cls, timeout_s) in enumerate([
        ("refusal", RefusalError, 600.0),
        ("quota_rpc_error", QuotaExhaustedError, 600.0),
        ("warning_chunk", ContentBlockedError, 600.0),
        ("prompt_timeout", LLMError, 1.5),  # 留足握手余量，确保超时发生在已建会话之后
    ]):
        log_path = tmp_path / f"fail_{idx}.jsonl"
        extra = {"STUB_WARNING": "⚠ agent executor error: blocked by content safety filters"} if mode == "warning_chunk" else {}
        provider = _agy_provider(
            tmp_path,
            monkeypatch,
            stub_mode=mode,
            log_path=log_path,
            cleanup=True,
            extra_env=extra,
            timeout_s=timeout_s,
        )
        with pytest.raises(exc_cls):
            provider.generate_text([TextPart("hi")])
        records = [json.loads(line) for line in log_path.read_text("utf-8").splitlines()]
        assert any(r.get("cleanup_args") == ["conversations", "clean", "--yes", "550e8400-e29b-41d4-a716-446655440000"] for r in records), mode

    # 2. cleanup_conversation=False 时失败不清理
    no_clean_log = tmp_path / "no_clean.jsonl"
    with pytest.raises(RefusalError):
        _agy_provider(tmp_path, monkeypatch, stub_mode="refusal", log_path=no_clean_log, cleanup=False).generate_text([TextPart("hi")])
    records = [json.loads(line) for line in no_clean_log.read_text("utf-8").splitlines()]
    assert not any("cleanup_args" in r for r in records)

    # 3. 尚未拿到 sessionId 就失败（session/new 报错）不触发清理
    pre_session_log = tmp_path / "pre_session.jsonl"
    with pytest.raises(LLMError):
        _agy_provider(tmp_path, monkeypatch, stub_mode="session_new_error", log_path=pre_session_log, cleanup=True).generate_text([TextPart("hi")])
    records = [json.loads(line) for line in pre_session_log.read_text("utf-8").splitlines()]
    assert not any("cleanup_args" in r for r in records)


# ---------- 5. Codex 驱动测试 ----------


_CODEX_STUB = """
import json, os, pathlib, sys

args = sys.argv[1:]
mode = os.environ.get("STUB_MODE", "ok")

if args[:2] == ["debug", "models"]:
    dump = os.environ.get("STUB_DUMP")
    if dump:
        codex_home = os.environ.get("CODEX_HOME") or ""
        home_path = pathlib.Path(codex_home) if codex_home else None
        files = sorted(p.name for p in home_path.iterdir()) if home_path and home_path.is_dir() else []
        pathlib.Path(dump).write_text(json.dumps({
            "args": args,
            "codex_home": codex_home,
            "codex_home_files": files,
        }, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"models": [
        {"slug": "gpt-6.2-sol", "visibility": "list"},
        {"slug": "gpt-6-astra", "visibility": "list"},
        {"slug": "internal-hidden", "visibility": "hide"},
    ]}))
    sys.exit(0)

raw_stdin = sys.stdin.read()
dump = os.environ.get("STUB_DUMP")
if dump:
    img_paths = [args[i + 1] for i, a in enumerate(args) if a == "-i"]
    schema_path = args[args.index("--output-schema") + 1] if "--output-schema" in args else ""
    instr_path = ""
    for i, a in enumerate(args):
        if a == "-c" and args[i + 1].startswith("model_instructions_file="):
            instr_path = args[i + 1].split("=", 1)[1].strip('"')
    codex_home = os.environ.get("CODEX_HOME") or ""
    home_path = pathlib.Path(codex_home) if codex_home else None
    home_files = sorted(p.name for p in home_path.iterdir()) if home_path and home_path.is_dir() else []
    home_config = ""
    if home_path and (home_path / "config.toml").is_file():
        home_config = (home_path / "config.toml").read_text("utf-8")
    pathlib.Path(dump).write_text(json.dumps({
        "args": args,
        "stdin": raw_stdin,
        "images_exist": [pathlib.Path(p).is_file() for p in img_paths],
        "image_paths": img_paths,
        "schema_text": pathlib.Path(schema_path).read_text("utf-8") if schema_path else "",
        "instr_text": pathlib.Path(instr_path).read_text("utf-8") if instr_path else "",
        "codex_home": codex_home,
        "codex_home_files": home_files,
        "codex_config": home_config,
    }, ensure_ascii=False), encoding="utf-8")
    if os.environ.get("STUB_MUTATE_AUTH") and home_path and (home_path / "auth.json").is_file():
        (home_path / "auth.json").write_text('{"mutated": true}', encoding="utf-8")

if mode == "ok":
    print(json.dumps({"type": "thread.started", "thread_id": "t-1"}))
    print(json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": '{"ok": true, "answer": "codex"}'}}))
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 80, "cached_input_tokens": 20, "output_tokens": 11}}))
elif mode == "incomplete":
    print(json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": '{"ok":'}}))
    print(json.dumps({"type": "turn.completed", "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "usage": {"input_tokens": 80, "output_tokens": 500}}))
elif mode == "content_filter":
    print(json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": '{"ok":'}}))
    print(json.dumps({"type": "turn.completed", "status": "incomplete", "incomplete_details": {"reason": "content_filter"}, "usage": {"input_tokens": 80, "output_tokens": 5}}))
elif mode == "quota":
    print(json.dumps({"type": "turn.failed", "error": {"message": "usage_limit_reached: resets at 2026-12-02 04:00"}}))
    sys.exit(1)
elif mode == "auth":
    print(json.dumps({"type": "turn.failed", "error": {"message": "unexpected status 401 Unauthorized: invalid_api_key"}}))
    sys.exit(1)
"""


def _codex_provider(tmp_path: Path, monkeypatch, *, stub_mode: str = "ok", extra_opts: dict[str, Any] | None = None, extra_env: dict[str, str] | None = None) -> HarnessProvider:
    _, resolved = _write_py_stub(tmp_path, "fake_codex.py", _CODEX_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "codex" else None,
    )
    opts = {"harness": "codex", "env": {"STUB_MODE": stub_mode, **(extra_env or {})}, **(extra_opts or {})}
    profile = HarnessChannel(
        name="codex_local",
        model="gpt-6.2-sol",
        vision=True,
        structured="json_schema",
        supports_effort=True,
        **opts,
    )
    return HarnessProvider(profile)


def test_codex_driver_stdin_schema_image_cleanup_and_models(tmp_path: Path, monkeypatch):
    dump_file = tmp_path / "codex_dump.json"
    provider = _codex_provider(tmp_path, monkeypatch, extra_env={"STUB_DUMP": str(dump_file)})

    res = provider.generate_structured(
        [TextPart("分析题目"), ImagePart(_tiny_png(), "image/png")],
        _SampleSchema,
        system="严格输出 JSON",
        effort="xhigh",
    )
    assert res.output == _SampleSchema(ok=True, answer="codex")
    assert res.usage == Usage(input_tokens=80, output_tokens=11, cache_read_tokens=20)

    captured = json.loads(dump_file.read_text("utf-8"))
    assert captured["images_exist"] == [True]
    # 临时目录应在调用后自动销毁，不残留临时图片文件
    assert all(not Path(p).exists() for p in captured["image_paths"])
    assert "--ignore-user-config" not in captured["args"]
    assert "--ephemeral" in captured["args"]
    assert 'model_reasoning_effort="xhigh"' in captured["args"]
    assert "严格输出 JSON" in captured["instr_text"]
    assert "[附图 1]" in captured["stdin"]
    schema = json.loads(captured["schema_text"])
    assert schema.get("additionalProperties") is False

    # list_remote_models 仅返回 visibility == "list"
    assert provider.list_remote_models() == ["gpt-6-astra", "gpt-6.2-sol"]

    # 错误与截断映射
    with pytest.raises(TruncatedOutputError) as codex_trunc:
        _codex_provider(tmp_path, monkeypatch, stub_mode="incomplete").generate_text([TextPart("hi")])
    assert "调大" not in str(codex_trunc.value) and "CLI 自身的上限截断" in str(codex_trunc.value)
    with pytest.raises(QuotaExhaustedError, match="重置时间"):
        _codex_provider(tmp_path, monkeypatch, stub_mode="quota").generate_text([TextPart("hi")])
    with pytest.raises(LLMError, match="codex login"):
        _codex_provider(tmp_path, monkeypatch, stub_mode="auth").generate_text([TextPart("hi")])


def _codex_isolation_source(tmp_path: Path) -> Path:
    source = tmp_path / "source_codex"
    source.mkdir()
    (source / "auth.json").write_text('{"token": "source-secret"}', encoding="utf-8")
    (source / "config.toml").write_text(
        'model_provider = "base"\n'
        'profile = "work"\n\n'
        "[model_providers.base]\n"
        'name = "Base"\n\n'
        "[model_providers.work]\n"
        'name = "Work"\n\n'
        "[mcp_servers.fast]\n"
        'command = "node"\n\n'
        "[profiles.work]\n"
        'model_provider = "work"\n',
        encoding="utf-8",
    )
    (source / "AGENTS.md").write_text("用户全局工具指南", encoding="utf-8")
    return source


def test_codex_isolation_private_home_only_auth_and_providers(tmp_path: Path, monkeypatch):
    """H-2：独立 CODEX_HOME 只复制 auth.json 与 provider 两段，不回写源 auth，不带 MCP/AGENTS。"""
    import tomlkit

    source = _codex_isolation_source(tmp_path)
    auth = source / "auth.json"
    before_text = auth.read_text(encoding="utf-8")
    before_mtime = auth.stat().st_mtime_ns
    dump = tmp_path / "codex_dump.json"
    provider = _codex_provider(
        tmp_path,
        monkeypatch,
        extra_opts={"isolate_user_config": True},
        extra_env={
            "CODEX_HOME": str(source),
            "STUB_DUMP": str(dump),
            "STUB_MUTATE_AUTH": "1",
        },
    )
    result = provider.generate_structured([TextPart("hi")], _SampleSchema, system="系统说明")
    assert result.output == _SampleSchema(ok=True, answer="codex")

    captured = json.loads(dump.read_text("utf-8"))
    assert captured["codex_home"] != str(source)
    assert captured["codex_home_files"] == ["auth.json", "config.toml"]
    assert "AGENTS.md" not in captured["codex_home_files"]
    doc = tomlkit.parse(captured["codex_config"])
    assert doc["model_provider"] == "work"  # profiles.work.model_provider 被提到顶层
    assert "base" in doc["model_providers"] and "work" in doc["model_providers"]
    assert "mcp_servers" not in doc and "profiles" not in doc and "profile" not in doc
    assert "--ignore-user-config" not in captured["args"]
    # 副本被 stub 改写后，源文件内容与 mtime 都不变（不回写）
    assert auth.read_text(encoding="utf-8") == before_text
    assert auth.stat().st_mtime_ns == before_mtime
    # 指令文件首段是公共 HEADER
    from lecture_analyzer.llm.harness.guards import HEADER

    assert captured["instr_text"].startswith(HEADER)


def test_codex_isolation_missing_auth_errors_without_starting_cli(tmp_path: Path, monkeypatch):
    """H-2：开启隔离但源目录没有 auth.json 时明确报错，不回落未隔离，也不启动子进程。"""
    from lecture_analyzer.llm.harness.codex import codex_isolation_problem

    source = tmp_path / "codex_no_auth"
    source.mkdir()
    (source / "config.toml").write_text("", encoding="utf-8")
    dump = tmp_path / "codex_dump.json"
    provider = _codex_provider(
        tmp_path,
        monkeypatch,
        extra_opts={"isolate_user_config": True},
        extra_env={"CODEX_HOME": str(source), "STUB_DUMP": str(dump)},
    )
    problem = codex_isolation_problem(provider.profile)
    assert problem is not None and "codex login" in problem
    assert "隔离本机 Codex 配置" in problem
    with pytest.raises(LLMError, match="codex login"):
        provider.generate_text([TextPart("hi")])
    assert not dump.exists()


def test_codex_isolation_disabled_keeps_source_home_and_ignore_flag(tmp_path: Path, monkeypatch):
    """H-2：未开启隔离时保持原行为（沿用源 CODEX_HOME，ignore_user_config 仍传 --ignore-user-config）。"""
    source = _codex_isolation_source(tmp_path)
    dump = tmp_path / "codex_dump.json"
    provider = _codex_provider(
        tmp_path,
        monkeypatch,
        extra_opts={"ignore_user_config": True},
        extra_env={"CODEX_HOME": str(source), "STUB_DUMP": str(dump)},
    )
    provider.generate_text([TextPart("hi")])
    captured = json.loads(dump.read_text("utf-8"))
    assert captured["codex_home"] == str(source)
    assert "--ignore-user-config" in captured["args"]


def test_codex_isolation_with_ignore_user_config_skips_provider_copy(tmp_path: Path, monkeypatch):
    """H-2：隔离开启时 ignore_user_config 只表示不抄 provider，且不再传会被生效配置无视的 --ignore-user-config。"""
    import tomlkit

    source = _codex_isolation_source(tmp_path)
    dump = tmp_path / "codex_dump.json"
    provider = _codex_provider(
        tmp_path,
        monkeypatch,
        extra_opts={"isolate_user_config": True, "ignore_user_config": True},
        extra_env={"CODEX_HOME": str(source), "STUB_DUMP": str(dump)},
    )
    provider.generate_text([TextPart("hi")])
    captured = json.loads(dump.read_text("utf-8"))
    assert captured["codex_home"] != str(source)
    assert "--ignore-user-config" not in captured["args"]
    doc = tomlkit.parse(captured["codex_config"])
    assert "model_provider" not in doc and "model_providers" not in doc


def test_codex_isolation_malformed_config_errors_without_starting_cli(tmp_path: Path, monkeypatch):
    """H-2：源 config.toml 存在但解析失败时明确报错，不静默降级；列表查询同样预检。"""
    from lecture_analyzer.llm.harness.codex import codex_isolation_problem

    source = tmp_path / "codex_bad_toml"
    source.mkdir()
    (source / "auth.json").write_text('{"token": "x"}', encoding="utf-8")
    config = source / "config.toml"
    config.write_text("model_provider = [broken\n", encoding="utf-8")
    dump = tmp_path / "codex_dump.json"
    provider = _codex_provider(
        tmp_path,
        monkeypatch,
        extra_opts={"isolate_user_config": True},
        extra_env={"CODEX_HOME": str(source), "STUB_DUMP": str(dump)},
    )
    problem = codex_isolation_problem(provider.profile)
    assert problem is not None
    assert str(config) in problem
    assert "请修复 config.toml，或在卡片上关闭『隔离本机 Codex 配置』" in problem

    with pytest.raises(LLMError) as info:
        provider.generate_text([TextPart("hi")])
    message = str(info.value)
    assert str(config) in message and "请修复 config.toml" in message
    assert "隔离本机 Codex 配置" in message
    assert not dump.exists()  # 子进程没有启动

    with pytest.raises(LLMError, match="config.toml"):
        provider.list_remote_models()
    assert not dump.exists()


def test_codex_isolation_ignore_user_config_skips_malformed_source_config(
    tmp_path: Path, monkeypatch
):
    """H-2：ignore_user_config=true 不拷贝 provider，源 config.toml 损坏不影响隔离调用。"""
    import tomlkit

    from lecture_analyzer.llm.harness.codex import codex_isolation_problem

    source = tmp_path / "codex_bad_ignored"
    source.mkdir()
    (source / "auth.json").write_text('{"token": "x"}', encoding="utf-8")
    (source / "config.toml").write_text("broken = [\n", encoding="utf-8")
    dump = tmp_path / "codex_dump.json"
    provider = _codex_provider(
        tmp_path,
        monkeypatch,
        extra_opts={"isolate_user_config": True, "ignore_user_config": True},
        extra_env={"CODEX_HOME": str(source), "STUB_DUMP": str(dump)},
    )
    assert codex_isolation_problem(provider.profile) is None

    result = provider.generate_text([TextPart("hi")])
    assert "codex" in result.output
    captured = json.loads(dump.read_text("utf-8"))
    assert captured["codex_home"] != str(source)
    assert captured["codex_home_files"] == ["auth.json", "config.toml"]
    assert "--ignore-user-config" not in captured["args"]
    doc = tomlkit.parse(captured["codex_config"])
    assert "model_provider" not in doc and "model_providers" not in doc


def test_codex_list_models_uses_isolated_temp_home(tmp_path: Path, monkeypatch):
    """H-2：isolate_user_config=true 时 list_models() 也使用共享逻辑构造的临时 CODEX_HOME。"""
    source = _codex_isolation_source(tmp_path)
    dump = tmp_path / "models_dump.json"
    provider = _codex_provider(
        tmp_path,
        monkeypatch,
        extra_opts={"isolate_user_config": True},
        extra_env={"CODEX_HOME": str(source), "STUB_DUMP": str(dump)},
    )
    assert provider.list_remote_models() == ["gpt-6-astra", "gpt-6.2-sol"]
    captured = json.loads(dump.read_text("utf-8"))
    assert captured["args"] == ["debug", "models"]
    assert captured["codex_home"] != str(source)
    home_path = Path(captured["codex_home"])
    assert home_path.name == "codex-home"
    assert not home_path.exists()  # 临时目录已清理
    assert captured["codex_home_files"] == ["auth.json", "config.toml"]


# ---------- 6. 超时强杀进程树 & 进程内并发信号量 ----------


def test_codex_incomplete_content_filter_is_not_reported_as_truncation(tmp_path: Path, monkeypatch):
    """H-9/D7：incomplete 但原因不是输出上限时，交给统一分类，不报成 max_output 问题。"""
    with pytest.raises(LLMError) as info:
        _codex_provider(tmp_path, monkeypatch, stub_mode="content_filter").generate_text([TextPart("hi")])
    assert not isinstance(info.value, TruncatedOutputError)
    message = str(info.value)
    assert "content_filter" in message
    assert "max_output" not in message and "调大" not in message and "输出上限" not in message


def test_timeout_kills_entire_process_tree(tmp_path: Path, monkeypatch):
    pid_file = tmp_path / "grandchild.pid"
    stub_code = f"""
import pathlib, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding="utf-8")
time.sleep(60)
"""
    _, resolved = _write_py_stub(tmp_path, "hang_tree.py", stub_code)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved,
    )
    profile = HarnessChannel(
        name="hang",
        harness="claude-code",
        model="opus",
        timeout_s=1.0,
        max_retries=0,
    )
    with pytest.raises(LLMError, match="超时"):
        HarnessProvider(profile).generate_text([TextPart("hi")])

    assert pid_file.is_file()
    grandchild_pid = int(pid_file.read_text("utf-8").strip())
    # Windows 上 taskkill /T 结束孙进程是异步的，负载高时 0.3 秒不一定够：轮询最多 5 秒确认孙进程已终止
    if os.name == "nt":
        import subprocess
        deadline = time.monotonic() + 5.0
        # 不解码：tasklist 的话按当时控制台的代码页写，不一定是 GBK，解不出来 stdout 就是 None；编号只有数字，直接找
        gone = str(grandchild_pid).encode()
        while True:
            out = subprocess.run(["tasklist", "/FI", f"PID eq {grandchild_pid}"], capture_output=True).stdout
            if gone not in out or time.monotonic() >= deadline:
                break
            time.sleep(0.2)
        assert gone not in out


# 不读输入的子进程自己要活 8 秒；4 秒以内停下来就说明没有被它堵住。
# 计时里含起一个 Python 的时间，机器忙的时候光这一步就要一秒多，线定到 1.5 秒会误报；放宽到 4 秒，真堵住了还是要等满 8 秒，抓得出来。
CHILD_SECONDS, SOON = 8, 4


def _slow_stdin_sleeper(tmp_path: Path, name: str):
    pid_file = tmp_path / f"{name}.pid"
    stub_code = f"""
import os, pathlib, time
pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
time.sleep({CHILD_SECONDS})
"""
    _, resolved = _write_py_stub(tmp_path, f"{name}.py", stub_code)
    return resolved, pid_file


def test_run_cli_process_large_stdin_timeout_not_blocked(tmp_path: Path):
    """256 KiB 输入、子进程不读 stdin：超时仍由 watchdog 及时终止并释放并发槽。"""
    import subprocess

    kind = "large_stdin_timeout_test"
    resolved, pid_file = _slow_stdin_sleeper(tmp_path, "large_timeout")
    workload = "x" * (256 * 1024)
    started = time.monotonic()
    with harness_slot(kind, 1, timeout_s=1):
        with pytest.raises(subprocess.TimeoutExpired):
            run_cli_process(
                resolved, [], cwd=tmp_path, env=build_clean_env(),
                stdin_text=workload, timeout_s=0.5,
            )
    elapsed = time.monotonic() - started
    pid = int(pid_file.read_text(encoding="utf-8"))
    assert 0.35 <= elapsed < SOON
    assert not job.pid_alive(pid)
    with harness_slot(kind, 1, timeout_s=0.5):
        pass


def test_run_cli_process_large_stdin_cancel_not_blocked(tmp_path: Path):
    """256 KiB 输入、子进程不读 stdin：取消不被同步写阻塞，进程退出且并发槽释放。"""
    from lecture_analyzer.llm.harness import job as harness_job

    kind = "large_stdin_cancel_test"
    resolved, pid_file = _slow_stdin_sleeper(tmp_path, "large_cancel")
    workload = "x" * (256 * 1024)
    cancel = threading.Event()
    holder: dict[str, object] = {}

    def run() -> None:
        try:
            with harness_slot(kind, 1, timeout_s=1):
                holder["result"] = run_cli_process(
                    resolved, [], cwd=tmp_path, env=build_clean_env(),
                    stdin_text=workload, timeout_s=30, cancel=cancel,
                )
        except BaseException as exc:  # noqa: BLE001 - 由断言检查异常类型
            holder["exc"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not pid_file.is_file():
        time.sleep(0.05)
    assert pid_file.is_file()
    pid = int(pid_file.read_text(encoding="utf-8"))
    started = time.monotonic()
    cancel.set()
    thread.join(timeout=SOON + 1)
    elapsed = time.monotonic() - started
    assert not thread.is_alive()
    assert elapsed < SOON
    assert isinstance(holder.get("exc"), HarnessCancelled)
    assert not harness_job.pid_alive(pid)
    with harness_slot(kind, 1, timeout_s=0.5):
        pass


def test_acp_send_large_input_timeout_and_cancel_not_blocked(tmp_path: Path):
    """ACP 同步写大输入时同样由 watchdog 在超时/取消时结束进程树。"""
    import subprocess

    from lecture_analyzer.llm.harness.acp import _AcpClient
    from lecture_analyzer.llm.harness.process import popen_command
    from lecture_analyzer.proc import kill_tree

    def new_client(name: str):
        resolved, pid_file = _slow_stdin_sleeper(tmp_path, name)
        proc = popen_command(
            resolved, [], cwd=tmp_path, env=build_clean_env(), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        client = _AcpClient(proc, timeout_s=30, idle_s=30, label="stub")
        return proc, client, pid_file

    payload = {"jsonrpc": "2.0", "id": 1, "method": "session/prompt",
               "params": {"prompt": "x" * (256 * 1024)}}
    proc, client, pid_file = new_client("acp_large_timeout")
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            client.send(payload, deadline=time.monotonic() + 0.5)
        assert time.monotonic() - started < SOON
        assert not job.pid_alive(int(pid_file.read_text(encoding="utf-8")))
    finally:
        kill_tree(proc)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()

    proc, client, pid_file = new_client("acp_large_cancel")
    cancel = threading.Event()
    holder: dict[str, object] = {}

    def send() -> None:
        try:
            client.send(payload, deadline=time.monotonic() + 30, cancel=cancel)
        except BaseException as exc:  # noqa: BLE001
            holder["exc"] = exc

    thread = threading.Thread(target=send)
    try:
        thread.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not pid_file.is_file():
            time.sleep(0.05)
        assert pid_file.is_file()
        start = time.monotonic()
        cancel.set()
        thread.join(timeout=SOON + 1)
        assert not thread.is_alive()
        assert time.monotonic() - start < SOON
        assert isinstance(holder.get("exc"), HarnessCancelled)
        assert not job.pid_alive(int(pid_file.read_text(encoding="utf-8")))
    finally:
        cancel.set()
        kill_tree(proc)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


def _stdout_holding_descendant(tmp_path: Path, name: str):
    """父进程拉起继承 stdout/stderr 的后代后立即退出；后代持有管道约 9 秒（明显超过 7 秒的验收上限）。"""
    pid_file = tmp_path / f"{name}.pid"
    stub_code = f"""
import os, pathlib, subprocess, sys, time
if "--hold" in sys.argv:
    pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
    time.sleep(9)
    sys.exit(0)
subprocess.Popen([sys.executable, __file__, "--hold"], stdout=sys.stdout, stderr=sys.stderr,
                 stdin=subprocess.DEVNULL)
sys.exit(0)
"""
    _, resolved = _write_py_stub(tmp_path, f"{name}.py", stub_code)
    return resolved, pid_file


def test_run_cli_process_timeout_survives_parent_exit_with_descendant_holding_stdout(tmp_path: Path):
    """直接子进程先退出、后代仍持有 stdout 管道时，超时仍在有界回收时间内返回。"""
    import subprocess

    kind = "descendant_stdout_timeout_test"
    resolved, pid_file = _stdout_holding_descendant(tmp_path, "descendant_timeout")
    started = time.monotonic()
    try:
        with harness_slot(kind, 1, timeout_s=2):
            with pytest.raises(subprocess.TimeoutExpired):
                run_cli_process(
                    resolved, [], cwd=tmp_path, env=build_clean_env(), timeout_s=1.0,
                )
        elapsed = time.monotonic() - started
        assert elapsed < 7.0  # 1 秒截止时间 + 有界回收（join 5 秒）内
        with harness_slot(kind, 1, timeout_s=0.5):
            pass
    finally:
        deadline = time.monotonic() + 12
        pid = int(pid_file.read_text(encoding="utf-8")) if pid_file.is_file() else 0
        while pid and time.monotonic() < deadline and job.pid_alive(pid):
            time.sleep(0.1)


def test_run_cli_process_cancel_survives_parent_exit_with_descendant_holding_stdout(tmp_path: Path):
    """第 1 秒取消时，即使直接子进程已退出、后代仍持有管道，也在有界回收时间内抛 HarnessCancelled。"""
    kind = "descendant_stdout_cancel_test"
    resolved, pid_file = _stdout_holding_descendant(tmp_path, "descendant_cancel")
    cancel = threading.Event()
    holder: dict[str, object] = {}

    def run() -> None:
        try:
            with harness_slot(kind, 1, timeout_s=2):
                holder["result"] = run_cli_process(
                    resolved, [], cwd=tmp_path, env=build_clean_env(),
                    timeout_s=30, cancel=cancel,
                )
        except BaseException as exc:  # noqa: BLE001
            holder["exc"] = exc

    thread = threading.Thread(target=run)
    try:
        started = time.monotonic()
        thread.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not pid_file.is_file():
            time.sleep(0.02)
        assert pid_file.is_file()
        remaining = 1.0 - (time.monotonic() - started)
        if remaining > 0:
            time.sleep(remaining)
        cancel.set()
        thread.join(timeout=6)
        elapsed = time.monotonic() - started
        assert not thread.is_alive()
        assert elapsed < 7.0
        assert isinstance(holder.get("exc"), HarnessCancelled)
        with harness_slot(kind, 1, timeout_s=0.5):
            pass
    finally:
        cancel.set()
        thread.join(timeout=1)
        deadline = time.monotonic() + 12
        pid = int(pid_file.read_text(encoding="utf-8")) if pid_file.is_file() else 0
        while pid and time.monotonic() < deadline and job.pid_alive(pid):
            time.sleep(0.1)


def test_run_cli_process_normal_exit_vs_cancel_has_no_mixed_state(tmp_path: Path):
    """正常退出与取消同时发生时，结果只能是正常完成或 HarnessCancelled，不能是退出码 0 再报超时/取消。"""
    pid_file = tmp_path / "fast_exit.pid"
    stub_code = f"""
import os, pathlib, sys
pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
sys.stdout.write("OK\\n")
sys.stdout.flush()
"""
    _, resolved = _write_py_stub(tmp_path, "fast_exit.py", stub_code)
    cancel = threading.Event()
    holder: dict[str, object] = {}

    def run() -> None:
        try:
            holder["result"] = run_cli_process(
                resolved, [], cwd=tmp_path, env=build_clean_env(), timeout_s=5, cancel=cancel,
            )
        except BaseException as exc:  # noqa: BLE001
            holder["exc"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not pid_file.is_file():
        time.sleep(0.005)
    cancel.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    if "exc" in holder:
        assert isinstance(holder["exc"], HarnessCancelled)
    else:
        result = holder.get("result")
        assert result is not None and result.returncode == 0
        assert "OK" in result.stdout


def test_run_cli_process_cancel_kills_process(tmp_path: Path):
    """取消事件置位后，一次性 CLI 子进程在短时间内被终止并抛出可识别的 HarnessCancelled。"""
    from lecture_analyzer.llm.harness import job as harness_job

    pid_file = tmp_path / "hang.pid"
    stub_code = f"""
import os, pathlib, time
pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(60)
"""
    _, resolved = _write_py_stub(tmp_path, "hang_cancel.py", stub_code)
    cancel = threading.Event()
    holder: dict[str, object] = {}

    def run() -> None:
        try:
            holder["result"] = run_cli_process(
                resolved, [], cwd=tmp_path, env=build_clean_env(), timeout_s=30, cancel=cancel,
            )
        except BaseException as exc:  # noqa: BLE001 —— 由断言检查异常类型
            holder["exc"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not pid_file.is_file():
        time.sleep(0.05)
    assert pid_file.is_file()
    pid = int(pid_file.read_text(encoding="utf-8"))
    cancel.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert isinstance(holder.get("exc"), HarnessCancelled)
    assert not harness_job.pid_alive(pid)


def test_harness_slot_queue_timeout_is_transient():
    """并发槽被占满时，排队到请求截止时间抛可重试的瞬态错误。"""
    kind = "slot_timeout_test"
    with harness_slot(kind, 1, timeout_s=1):
        with pytest.raises(HarnessTransientError, match="并发已满"):
            with harness_slot(kind, 1, timeout_s=0.05):
                pass
    with harness_slot(kind, 1, timeout_s=1):
        pass  # 释放后下一次仍能获得槽


def test_complete_once_queue_budget_honors_cap(monkeypatch):
    """无状态路径的并发槽排队预算同样取 min(timeout_s, 300)。"""
    import lecture_analyzer.llm.harness_adapter as adapter_mod

    profile = HarnessChannel(
        name="c", harness="claude-code", model="opus", structured="json_schema",
        timeout_s=5.0, max_concurrency=1,
    )
    provider = _bare_harness_provider(profile)
    provider._resolved = None  # type: ignore[attr-defined]
    provider._clean_env = lambda: {}  # type: ignore[method-assign]
    monkeypatch.setattr(adapter_mod, "HARNESS_QUEUE_TIMEOUT_CAP_S", 0.05)
    with harness_slot("claude-code", 1, timeout_s=1):
        started = time.monotonic()
        with pytest.raises(HarnessTransientError, match="并发已满"):
            provider._complete_once(
                [TextPart("hi")], system=None, schema=None, effort=None, max_tokens=100
            )
        assert time.monotonic() - started < 1.0


def test_harness_slot_queue_cancel_raises_cancelled_not_transient():
    """并发槽排队期间收到取消：立刻抛 HarnessCancelled，不能被 retry_transient 当作瞬态错误重试。"""
    from lecture_analyzer.llm.base import retry_transient

    kind = "slot_cancel_test"
    cancelled = threading.Event()
    result: dict[str, BaseException] = {}

    def waiter() -> None:
        try:
            with harness_slot(kind, 1, deadline=time.monotonic() + 5, cancel=cancelled):
                pass
        except BaseException as exc:  # noqa: BLE001 - 测试记录线程异常
            result["exc"] = exc

    with harness_slot(kind, 1, timeout_s=1):
        thread = threading.Thread(target=waiter)
        thread.start()
        time.sleep(0.05)
        cancelled.set()
        thread.join(timeout=SOON + 1)
        assert not thread.is_alive()
    assert isinstance(result.get("exc"), HarnessCancelled)
    # 再验证 retry_transient 只捕获 HarnessTransientError，取消异常会原样穿透，不产生新请求。
    calls = 0

    def fail_cancelled():
        nonlocal calls
        calls += 1
        raise HarnessCancelled("已取消")

    with pytest.raises(HarnessCancelled):
        retry_transient(fail_cancelled, (HarnessTransientError,), "test", max_retries=2)
    assert calls == 1
    with harness_slot(kind, 1, timeout_s=1):
        pass


def test_max_concurrency_limits_parallel_cli_calls(tmp_path: Path, monkeypatch):
    # 每个子进程写自己的时间戳文件：Windows 上多进程以 "a" 模式追加同一文件不是原子的，行会互相覆盖
    state_dir = tmp_path / "conc"
    state_dir.mkdir()
    stub_code = f"""
import json, os, pathlib, time
start = time.perf_counter()
time.sleep(0.25)
end = time.perf_counter()
pathlib.Path({str(state_dir)!r}, f"{{os.getpid()}}.log").write_text(f"{{start:.6f}} {{end:.6f}}", encoding="utf-8")
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "stop_reason": "end_turn", "result": "OK", "usage": {{"input_tokens": 1, "output_tokens": 1}}}}))
"""
    _, resolved = _write_py_stub(tmp_path, "conc_claude.py", stub_code)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved,
    )
    profile = HarnessChannel(
        name="conc_test",
        harness="claude-code",
        model="opus",
        max_concurrency=2,
    )
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda i: HarnessProvider(profile).generate_text([TextPart(f"q{i}")]), range(4)))
    assert all(r.output == "OK" for r in results)

    events = []
    for log in state_dir.glob("*.log"):
        start, end = map(float, log.read_text("utf-8").split())
        events += [(start, 1), (end, -1)]
    assert len(events) == 8
    events.sort(key=lambda item: (item[0], item[1]))
    running = peak = 0
    for _, delta in events:
        running += delta
        peak = max(peak, running)
    assert peak <= 2


# ---------- 7. 配额回落（FallbackProvider）与非 Harness 零回归 ----------


def test_fallback_on_quota_for_harness_vs_non_harness():
    # FakeProvider 每次成功调用固定记 Usage(10, 5)
    backup = FakeProvider(["备用正文"], profile=make_profile(name="api_backup", adapter="anthropic", model="claude-backup"))

    # Harness 渠道默认开启 fallback_on_quota：遇到 QuotaExhaustedError 自动切到备用模型并合并用量
    harness_profile = HarnessChannel(name="claude_local", harness="claude-code", model="opus")
    assert harness_profile.fallback_on_quota is True
    primary_harness = FakeProvider([QuotaExhaustedError("额度用尽", Usage(5, 0), "2026-12-02 05:00")], profile=harness_profile)
    result = FallbackProvider(primary_harness, backup).generate_text([TextPart("hi")])
    assert result.output == "备用正文" and result.fallback_used is True
    assert result.used_profile is backup.profile
    assert result.usage == Usage(15, 5)

    # Harness 渠道显式关闭 fallback_on_quota：额度用尽直接报给用户
    off_profile = harness_profile.model_copy(update={"fallback_on_quota": False})
    primary_off = FakeProvider([QuotaExhaustedError("额度用尽")], profile=off_profile)
    with pytest.raises(QuotaExhaustedError):
        FallbackProvider(primary_off, backup).generate_text([TextPart("hi")])

    # 非 Harness 档案默认 fallback_on_quota = False：遇到 QuotaExhaustedError 不切换，保持原有行为
    api_profile = make_profile(name="api_primary", adapter="anthropic", model="claude-main")
    assert api_profile.fallback_on_quota is False
    primary_api = FakeProvider([QuotaExhaustedError("额度用尽", Usage(5, 0))], profile=api_profile)
    with pytest.raises(QuotaExhaustedError):
        FallbackProvider(primary_api, backup).generate_text([TextPart("hi")])

    # 非 Harness 档案拒答回落与原来完全一致（结构化路径也覆盖）
    backup2 = FakeProvider(['{"ok": true, "answer": "x"}'], profile=backup.profile)
    primary_refuse = FakeProvider([RefusalError("拒答", Usage(3, 0))], profile=api_profile)
    structured = FallbackProvider(primary_refuse, backup2).generate_structured([TextPart("hi")], _SampleSchema)
    assert structured.output == _SampleSchema(ok=True, answer="x") and structured.usage == Usage(13, 5)


# ---------- 8. 全站集成：配置模板、CLI、Doctor 脱敏、Dataflow、设置页 ----------


def test_config_example_uncommented_harness_profiles_load_cleanly(tmp_path: Path):
    example = (REPO_ROOT / "config.example.toml").read_text(encoding="utf-8")
    assert ("[harnesses.claude_local]" in example and "[harnesses.agy_gemini]" in example
            and "[harnesses.codex_local]" in example and "[harnesses.dsh_deepseek]" in example)
    # 去掉 Harness 段落的注释并试读，确认范例语法和字段校验完全有效
    marker = "# [harnesses.claude_local]"
    head, tail = example.split(marker, 1)
    uncommented = "\n".join(line[2:] if line.startswith("# ") else ("" if line == "#" else line)
                            for line in (marker + tail).splitlines())
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(head + uncommented + "\n", encoding="utf-8")
    cfg = load_config(cfg_path)
    assert cfg.channel("claude_local").harness_kind == "claude-code"
    assert cfg.channel("agy_gemini").harness_kind == "antigravity"
    assert cfg.channel("codex_local").harness_kind == "codex"
    assert cfg.channel("dsh_deepseek").harness_kind == "deepseek-harness"
    # 范例本身的 API 档案没填型号（原有提示），新增档案只允许多出「备用模型还没填型号」这类提示，不能有 harness 字段错误
    base_path = tmp_path / "base.toml"
    base_path.write_text(example, encoding="utf-8")
    base_problems = set(load_config(base_path).check())
    extra = [p for p in cfg.check() if p not in base_problems]
    assert extra and all("的备用模型" in p for p in extra), extra


def test_cli_doctor_bundle_redaction_dataflow_and_settings_page(tmp_path: Path, monkeypatch):
    # 把假可执行文件放进用户主目录路径特征下，验证诊断包绝不泄露用户名或主目录
    fake_exe = tmp_path / "claude.exe"
    fake_exe.write_bytes(b"")
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f"""
[paths]
data_dir = "data"

[steps]
page_digest = "agy_gemini"
extract = "claude_local"

[models.claude_local]
adapter = "harness"
model = "opus"
vision = true
structured = "json_schema"
supports_effort = true

[models.claude_local.options]
harness = "claude-code"
command = {json.dumps(str(fake_exe))}

[models.agy_gemini]
adapter = "harness"
model = "gemini-4-neon"
vision = true
structured = "prompt"
supports_effort = true

[models.agy_gemini.options]
harness = "antigravity"
command = {json.dumps(str(tmp_path / "missing-agy.exe"))}
""",
        encoding="utf-8",
    )

    cfg = load_config(cfg_path)
    p_claude = cfg.channel("claude_local")
    p_agy = cfg.channel("agy_gemini")

    # 1. HarnessChannel 与 endpoint_label 不含路径或用户名
    assert p_claude.has_usable_auth is True
    assert p_claude.endpoint_label() == "电脑上的 Claude Code（claude.exe）"
    assert str(tmp_path) not in p_claude.endpoint_label()
    assert p_agy.has_usable_auth is False
    assert p_agy.auth_issue() == "未找到本机 CLI（Antigravity）"

    # 2. Dataflow 透明展示直连官方且非 local、非 relay
    assert dataflow.endpoint_host(p_claude) == "anthropic.com（本机 Claude Code 直连）"
    assert dataflow.endpoint_host(p_agy) == "googleapis.com（本机 Antigravity 直连）"
    assert not dataflow.is_relay(p_claude) and not dataflow.is_local(p_claude)

    # 3. lec models 输出准确区分「就绪」与「未找到本机 CLI」（而非「缺少密钥」）
    monkeypatch.setattr(cli, "console", Console(width=240))
    monkeypatch.setattr(cli_common, "console", Console(width=240))
    out = CliRunner().invoke(cli_app, ["models", "--config", str(cfg_path)])
    assert out.exit_code == 0, out.output
    assert "电脑上的 Claude Code（claude.exe）" in out.output
    assert "未找到本机 CLI（Antigravity）" in out.output
    assert "缺少密钥" not in out.output

    # 4. lec doctor + 诊断包脱敏不触发 BundleError
    report = doctor.run_doctor(cfg_path)
    zip_data = doctor.bundle_bytes(report)
    assert len(zip_data) > 200

    # 5. 设置页：Harness 卡片隐藏地址与密钥输入框、不显示 Gemini API 切换器、支持直接保存型号
    client = TestClient(create_app(cfg), base_url=BASE)
    page = client.get("/settings")
    assert page.status_code == 200
    html = page.text
    assert "用订阅额度" in html
    assert "claude.exe" in html
    assert "claude auth login" in html
    assert "电脑上没找到 Antigravity" in html
    harness_section = html.split('id="harnesses"', 1)[1].split('id="models"', 1)[0]
    assert 'name="base_url"' not in harness_section
    assert 'name="key"' not in harness_section
    assert "/settings/models/agy_gemini/access" not in html  # harness 渠道不显示中转/官方切换

    csrf = client.app.state.csrf_token
    saved = client.post(
        "/settings/harnesses/claude_local",
        data={"csrf": csrf, "model": "sonnet"},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert load_config(cfg_path).channel("claude_local").model == "sonnet"


def test_discovery_finds_fnm_volta_and_nvm_for_claude_and_antigravity(tmp_path: Path, monkeypatch):
    if os.name != "nt":
        pytest.skip("仅验证 Windows Node 版本管理器路径发现")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr("shutil.which", lambda _name: None)
    for var in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "FNM_DIR", "VOLTA_HOME", "NVM_SYMLINK"):
        monkeypatch.setenv(var, str(tmp_path / f"empty_{var.lower()}"))

    # 1) <fnm>：倒序选最高版本，且 claude.cmd 自动改写为原生 claude.exe
    fnm_root = tmp_path / "fnm"
    old_install = fnm_root / "node-versions" / "v20.11.0" / "installation"
    new_install = fnm_root / "node-versions" / "v22.14.0" / "installation"
    for folder in (old_install, new_install):
        folder.mkdir(parents=True)
        (folder / "claude.cmd").write_text("@echo off\r\n", encoding="ascii")
        (folder / "agy.cmd").write_text("@echo off\r\n", encoding="ascii")
        native = folder / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        native.parent.mkdir(parents=True)
        native.write_bytes(b"")
    monkeypatch.setenv("FNM_DIR", str(fnm_root))

    resolved_claude = resolve_harness_command("claude-code", use_cache=False)
    resolved_agy = resolve_harness_command("antigravity", use_cache=False)
    expected_claude_exe = new_install / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
    assert resolved_claude == ResolvedCommand(expected_claude_exe, (str(expected_claude_exe),), is_batch=False)
    assert resolved_agy == ResolvedCommand(new_install / "agy.cmd", (str(new_install / "agy.cmd"),), is_batch=True)

    # 2) ${VOLTA_HOME}/bin
    monkeypatch.delenv("FNM_DIR")
    volta = tmp_path / "volta"
    (volta / "bin").mkdir(parents=True)
    (volta / "bin" / "claude.exe").write_bytes(b"")
    (volta / "bin" / "agy.cmd").write_text("@echo off\r\n", encoding="ascii")
    monkeypatch.setenv("VOLTA_HOME", str(volta))
    assert resolve_harness_command("claude-code", use_cache=False).executable == volta / "bin" / "claude.exe"
    assert resolve_harness_command("antigravity", use_cache=False).executable == volta / "bin" / "agy.cmd"

    # 3) ${NVM_SYMLINK}
    monkeypatch.delenv("VOLTA_HOME")
    nvm = tmp_path / "nvm_symlink"
    nvm.mkdir()
    (nvm / "claude.exe").write_bytes(b"")
    (nvm / "agy.cmd").write_text("@echo off\r\n", encoding="ascii")
    monkeypatch.setenv("NVM_SYMLINK", str(nvm))
    assert resolve_harness_command("claude-code", use_cache=False).executable == nvm / "claude.exe"
    assert resolve_harness_command("antigravity", use_cache=False).executable == nvm / "agy.cmd"


def test_doctor_harness_check_and_broker_token_redaction(tmp_path: Path):
    import io
    import uuid
    import zipfile

    from lecture_analyzer.apphome import harness_cache_root
    from lecture_analyzer.llm.harness.broker import BROKER_JSON, HarnessBrokerServer
    from lecture_analyzer.llm.harness.sessions import SessionStore

    fake_exe = tmp_path / "claude.exe"
    fake_exe.write_bytes(b"")
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f"""
[paths]
data_dir = "data"

[models.claude_local]
adapter = "harness"
model = "opus"

[models.claude_local.options]
harness = "claude-code"
command = {json.dumps(str(fake_exe))}
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    cache_root = harness_cache_root(cfg.data_dir)
    cache_root.mkdir(parents=True, exist_ok=True)

    # 1) 残留 broker.json + 含异常 UUID 的持久会话记录：检查需提示注意，且令牌绝不泄露进报告/诊断包
    secret_tok = "broker-secret-dead-token-987654"
    (cache_root / BROKER_JSON).write_text(
        json.dumps({"url": "http://127.0.0.1:1", "token": secret_tok, "pid": 99999999}),
        encoding="utf-8",
    )
    store = SessionStore(cache_root)
    store.put(1, "qa:1", {"native_session_id": str(uuid.uuid4()), "harness": "claude-code", "last_seen_turn_id": 0})
    store.put(2, "qa:bad", {"native_session_id": "../bad-id", "harness": "claude-code", "last_seen_turn_id": 0})

    report_stale = doctor.run_doctor(cfg_path)
    check_stale = next(c for c in report_stale.checks if c.key == "harness")
    assert check_stale.status == doctor.STATUS_NOTE
    assert "残留 broker.json" in check_stale.detail
    assert "持久会话记录 2 个（其中 1 条 ID 异常" in check_stale.detail
    text_stale = doctor.format_report(report_stale)
    assert secret_tok not in text_stale
    with zipfile.ZipFile(io.BytesIO(doctor.bundle_bytes(report_stale)), "r") as zf:
        for name in zf.namelist():
            assert secret_tok not in zf.read(name).decode("utf-8", errors="replace")

    # 2) 运行中的全局 Broker：状态为运行中（带 PID），同样绝不泄露令牌
    (cache_root / BROKER_JSON).unlink(missing_ok=True)
    server = HarnessBrokerServer(cfg.data_dir, write_global=True)
    server.start()
    try:
        report_live = doctor.run_doctor(cfg_path)
        check_live = next(c for c in report_live.checks if c.key == "harness")
        assert "共享 Broker 运行中" in check_live.detail and str(os.getpid()) in check_live.detail
        assert server.token not in doctor.format_report(report_live)
        with zipfile.ZipFile(io.BytesIO(doctor.bundle_bytes(report_live)), "r") as zf:
            for name in zf.namelist():
                assert server.token not in zf.read(name).decode("utf-8", errors="replace")
    finally:
        server.stop()


def test_settings_add_harness_profile_flow_and_desktop_stop_timeout(example_config: Path, monkeypatch):
    from lecture_analyzer import desktop

    assert desktop.SERVER_STOP_SECONDS >= 35
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness.discovery.resolve_harness_command",
        lambda kind, explicit="": (
            ResolvedCommand(Path("C:/mock/claude.exe"), ("C:/mock/claude.exe",))
            if kind == "claude-code"
            else ResolvedCommand(Path("C:/mock/agy.cmd"), ("C:/mock/agy.cmd",), is_batch=True)
            if kind == "antigravity"
            else None
        ),
    )
    cfg = load_config(example_config)
    client = TestClient(create_app(cfg), base_url=BASE)
    page = client.get("/settings")
    assert page.status_code == 200
    assert 'id="add-harness-form"' in page.text
    assert "电脑上装好的工具" in page.text
    assert "claude.exe" in page.text and "agy.cmd" in page.text

    # 缺少 CSRF 返回 403
    no_csrf = client.post("/settings/models/add-harness", data={"harness": "claude-code"}, follow_redirects=False)
    assert no_csrf.status_code == 403

    csrf = client.app.state.csrf_token
    # 添加 Claude Code 并勾选应用到 extract / qa，同时验证注释保留
    res1 = client.post(
        "/settings/models/add-harness",
        data={"csrf": csrf, "harness": "claude-code", "model": "sonnet", "fallback": "claude", "apply_steps": "1"},
        follow_redirects=False,
    )
    assert res1.status_code == 303
    updated = load_config(example_config)
    p1 = updated.channel("claude_local")
    assert p1.adapter == "harness" and p1.harness_kind == "claude-code" and p1.model == "sonnet"
    assert p1.workspace_access is True and p1.fallback == "claude"
    assert updated.steps["extract"] == "harness:claude_local" and updated.steps["qa"] == "harness:claude_local"
    assert "# " in example_config.read_text(encoding="utf-8")

    # 同类型再添加时自动加序号 _2
    res2 = client.post(
        "/settings/models/add-harness",
        data={"csrf": csrf, "harness": "claude-code", "model": "opus"},
        follow_redirects=False,
    )
    assert res2.status_code == 303
    updated2 = load_config(example_config)
    assert updated2.channel("claude_local_2").model == "opus"

    # 添加 Antigravity：强制关闭 workspace_access，开启 cleanup_conversation，未勾应用则不动 steps
    res3 = client.post(
        "/settings/models/add-harness",
        data={"csrf": csrf, "harness": "antigravity", "model": "gemini-4-neon"},
        follow_redirects=False,
    )
    assert res3.status_code == 303
    updated3 = load_config(example_config)
    p_agy = updated3.channel("agy_gemini")
    assert p_agy.harness_kind == "antigravity"
    assert p_agy.workspace_access is False
    assert p_agy.cleanup_conversation is True
    assert updated3.steps["qa"] == "harness:claude_local"


def test_qa_and_settings_observability_and_slow_step_warning(tmp_path: Path, monkeypatch):
    import uuid

    from lecture_analyzer.apphome import harness_cache_root
    from lecture_analyzer.course import CourseSettings
    from lecture_analyzer.library import Library
    from lecture_analyzer.llm.harness.sessions import SessionStore

    fake_exe = tmp_path / "claude.exe"
    fake_exe.write_bytes(b"")
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f"""
[paths]
data_dir = "data"

[steps]
page_digest = "api_fast"
match = "api_fast"
qa_retrieve = "api_fast"
qa = "api_fast"

[models.api_fast]
adapter = "openai_compat"
model = "gpt-4o-mini"
vision = true
base_url = "https://api.example.com/v1"
api_key_env = ""
allow_empty_key = true

[models.claude_local]
adapter = "harness"
model = "opus"
vision = true

[models.claude_local.options]
harness = "claude-code"
command = {json.dumps(str(fake_exe))}
session_mode = "persistent"
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    with Library(cfg.data_dir / "lecture.db") as library:
        course = library.add_course("观测测试课", CourseSettings())

    cache_root = harness_cache_root(cfg.data_dir)
    SessionStore(cache_root).put(
        course.id, "qa:1", {"native_session_id": str(uuid.uuid4()), "turn_count": 4, "last_context_tokens": 2890}
    )

    # 1) 非 Harness QA + 无 Broker：QA 页不显示上下文信息，设置页不显示池统计与慢步骤提示
    c1 = TestClient(create_app(cfg), base_url=BASE)
    qa_api_html = c1.get(f"/courses/{course.id}/qa?thread=1").text
    assert "data-harness-context" not in qa_api_html
    assert "现在开着：" not in c1.get("/settings").text
    assert "slow-harness-steps-warning" not in c1.get("/settings").text

    # 2) Harness QA + 无 Broker：回退只读 SessionStore 展示上下文统计
    cfg_harness = cfg.model_copy(update={"steps": {**cfg.steps, "qa": "claude_local"}})
    # 提问框里才写它记着几轮：当作有处理好的讲
    monkeypatch.setattr("lecture_analyzer.web.qa_page._ready_lectures", lambda library, course: {1})
    c2 = TestClient(create_app(cfg_harness), base_url=BASE)
    qa_off_html = c2.get(f"/courses/{course.id}/qa?thread=1").text
    assert "现在记着前面 4 轮对话" in qa_off_html

    # 3) Broker 存活 + 将慢步骤设为 Harness：设置页展示当前池统计与慢步骤提示，且不泄露令牌
    cfg_slow = cfg.model_copy(
        update={"steps": {**cfg.steps, "page_digest": "claude_local", "qa_retrieve": "claude_local", "qa": "claude_local"}}
    )
    app = create_app(cfg_slow)
    with TestClient(app, base_url=BASE) as live:
        hb = live.app.state.harness_broker
        hb._pool._sessions[(course.id, "qa:1", "claude-code", "claude_local", "opus", "")] = object()
        hb._pool._sessions[(course.id, "qa:2", "claude-code", "claude_local", "opus", "")] = object()
        hb._pool._busy.add((course.id, "qa:1", "claude-code", "claude_local", "opus", ""))
        try:
            settings_html = live.get("/settings").text
            qa_live_html = live.get(f"/courses/{course.id}/qa?thread=1").text
        finally:
            hb._pool._sessions.clear()
            hb._pool._busy.clear()
        assert "Claude Code 现在开着：1 个在忙，1 个空着" in settings_html
        assert "slow-harness-steps-warning" in settings_html and "2–5 秒" in settings_html
        assert "现在记着前面 4 轮对话" in qa_live_html
        assert hb.token not in settings_html and hb.token not in qa_live_html



def test_cli_unknown_option_gives_version_upgrade_hint_and_redacts_doctor(tmp_path: Path, monkeypatch):
    import io
    import uuid
    import zipfile

    from lecture_analyzer.llm.harness import HarnessRequest, classify_cli_error
    from lecture_analyzer.llm.harness.claude_persistent import ClaudePersistentSession
    from lecture_analyzer.llm.harness.discovery import probe_harness_version

    # 既响应 --version，又在会话模式输出未知参数错误并退出
    stub_body = """
    import sys
    if "--version" in sys.argv:
        print("2.1.318 (Claude Code)")
        sys.exit(0)
    sys.stderr.write("error: unknown option '--restricted'\\n")
    sys.stderr.flush()
    sys.exit(1)
    """
    _, resolved = _write_py_stub(tmp_path, "fake_claude_ver.py", stub_body)
    profile = HarnessChannel(
        name="claude_local", harness="claude-code", model="opus", vision=True,
        structured="json_schema", supports_effort=True,
        workspace_access=True, command=str(resolved.executable),
    )
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "claude-code" else None,
    )
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness.discovery.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "claude-code" else None,
    )
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "claude-code" else None,
    )

    # 1) classify_cli_error 对 unknown option 附带版本与降级建议
    err = classify_cli_error(profile, "error: unknown option '--restricted'")
    assert isinstance(err, LLMError)
    msg = str(err)
    assert "CLI 版本可能不兼容" in msg and "2.1.318 (Claude Code)" in msg
    assert "workspace_access = false" in msg and "API 档案" in msg

    # 2) ClaudePersistentSession 在进程因未知参数提前退出时同样抛出归一化提示
    sess = ClaudePersistentSession(resolved, profile, dict(os.environ), None, "", str(uuid.uuid4()))
    with pytest.raises(LLMError, match="CLI 版本可能不兼容"):
        sess.turn(HarnessRequest(profile=profile, parts=[TextPart("hi")], system=None, schema=None,
                                 effort=None, max_tokens=64))
    sess.close()

    # 3) doctor --online 在 Harness 探活失败时附上 CLI 版本与登录命令提示；system.txt 带脱敏版本信息
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f"""
[paths]
data_dir = "data"

[models.claude_local]
adapter = "harness"
model = "opus"

[models.claude_local.options]
harness = "claude-code"
command = {json.dumps(str(resolved.executable))}
""",
        encoding="utf-8",
    )
    monkeypatch.setattr("lecture_analyzer.llm.probe.ping", lambda _profile: (False, "not logged in"))
    report = doctor.run_doctor(cfg_path, online=True)
    prof_check = next(c for c in report.checks if c.key == "profiles")
    assert "CLI 版本：2.1.318 (Claude Code)" in prof_check.detail
    assert "claude auth login" in prof_check.detail

    with zipfile.ZipFile(io.BytesIO(doctor.bundle_bytes(report)), "r") as zf:
        sys_txt = zf.read("system.txt").decode("utf-8")
    assert "本机 Harness CLI：" in sys_txt
    assert "Claude Code（fake_claude_ver.py）：2.1.318 (Claude Code)" in sys_txt
    assert str(tmp_path) not in sys_txt

    # 4) probe_harness_version 若含路径/用户名，system.txt 必须脱敏
    monkeypatch.setattr(
        discovery,
        "probe_harness_version",
        lambda _resolved, env=None, *, timeout_s=2.0: f"3.0.0 at {tmp_path}/bin/claude.exe tok=sk-secret1234567890",
    )
    report2 = doctor.run_doctor(cfg_path, online=False)
    with zipfile.ZipFile(io.BytesIO(doctor.bundle_bytes(report2)), "r") as zf:
        sys_txt2 = zf.read("system.txt").decode("utf-8")
    assert str(tmp_path) not in sys_txt2 and "sk-secret1234567890" not in sys_txt2
    assert "claude.exe" in sys_txt2
    # probe_harness_version 直接测试真实返回值与缓存命中
    monkeypatch.undo()
    clear_discovery_cache()
    assert probe_harness_version(resolved) == "2.1.318 (Claude Code)"


def test_agy_audio_input_broker_roundtrip_and_cleanup(tmp_path: Path, monkeypatch):
    from lecture_analyzer.llm.harness import broker as broker_mod

    # 1) Broker AudioPart 编解码往返
    encoded = broker_mod._parts_payload([AudioPart(b"ID3fake-mp3", "audio/mp3"), TextPart("转写")])
    decoded = broker_mod._parts_from_payload(encoded)
    assert isinstance(decoded[0], AudioPart)
    assert decoded[0].data == b"ID3fake-mp3" and decoded[0].mime_type == "audio/mp3"
    assert isinstance(decoded[1], TextPart) and decoded[1].text == "转写"

    # 2) Antigravity 无状态驱动：AudioPart 落盘临时文件、prompt 放行 read_file、默认 thought_level=low、调用后清理
    log_path = tmp_path / "agy_audio.jsonl"
    _, resolved = _write_py_stub(tmp_path, "fake_agy_audio.py", _AGY_STUB)
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "antigravity" else None,
    )
    profile = HarnessChannel(
        name="agy_gemini",
        harness="antigravity",
        model="gemini-4-neon",
        vision=True,
        audio=True,
        structured="prompt",
        supports_effort=True,
        cleanup_conversation=False,
        env={"STUB_MODE": "audio_check", "STUB_LOG": str(log_path)},
    )
    provider = HarnessProvider(profile)
    res = provider.generate_structured([AudioPart(b"RIFF1234WAVE", "audio/wav"), TextPart("请转写")], _SampleSchema)
    assert res.output == _SampleSchema(ok=True, answer="音频已读")
    records = [json.loads(line) for line in log_path.read_text("utf-8").splitlines()]
    assert any(r.get("set_config") == ["thought_level", "low"] for r in records)
    audio_rec = next(r for r in records if "audio_path" in r)
    assert audio_rec["exists_now"] is True
    assert audio_rec["size_now"] == len(b"RIFF1234WAVE")
    assert audio_rec["audio_mime"] == "audio/wav"
    assert audio_rec["audio_path"].endswith(".wav")
    assert audio_rec["has_read_file_guard"] is True
    assert not Path(audio_rec["audio_path"]).exists()  # 结束后临时音频文件已清理


def test_multi_profile_llm_asr_selection_and_external_config_sync(example_config: Path, monkeypatch):
    from types import SimpleNamespace

    from lecture_analyzer.asr import create_backend
    from lecture_analyzer.llm.probe import check_capabilities

    for env_key in ("GPT_MODEL", "OPENAI_BASE_URL", "GEMINI_MODEL", "GEMINI_BASE_URL"):
        monkeypatch.setenv(env_key, "")  # 先登记到 monkeypatch，确保测试里 set_env 写入的变量在 teardown 时自动清理
        monkeypatch.delenv(env_key, raising=False)

    monkeypatch.setattr(
        "lecture_analyzer.llm.harness.discovery.resolve_harness_command",
        lambda kind, explicit="": (
            ResolvedCommand(Path("C:/mock/agy.cmd"), ("C:/mock/agy.cmd",), is_batch=True)
            if kind == "antigravity"
            else None
        ),
    )
    # 模拟从 v0.5.0/v0.5.1 升级：config.toml 里已有 agy_gemini 但旧配置写着 audio = false
    raw = example_config.read_text(encoding="utf-8") + """
[models.agy_gemini]
adapter = "harness"
model = "gemini-4-neon"
vision = true
audio = false
structured = "prompt"
supports_effort = true

[models.agy_gemini.options]
harness = "antigravity"
cleanup_conversation = true
"""
    example_config.write_text(raw, encoding="utf-8")
    cfg = load_config(example_config)
    # 类型纯化：旧格式 agy_gemini 只提升进 cfg.harnesses，不再滞留 cfg.models
    assert "agy_gemini" not in cfg.models and "agy_gemini" in cfg.harnesses
    assert cfg.channel("agy_gemini").can_transcribe_audio is True
    client = TestClient(create_app(cfg), base_url=BASE)
    csrf = client.app.state.csrf_token

    # 1) 设置页与新建课程页均应同时列出 gemini 与 agy_gemini（多选可用）
    settings_html = client.get("/settings").text
    assert 'value="gemini"' in settings_html and 'value="harness:agy_gemini"' in settings_html
    course_html = client.get("/courses/new").text
    assert 'value="llm:gemini"' in course_html and 'value="llm:harness:agy_gemini"' in course_html

    # 2) 在设置页把大模型转写切到 agy_gemini，自动升级 config.toml 里的 audio = true
    res = client.post("/settings/asr", data={"csrf": csrf, "backend": "llm", "llm_profile": "agy_gemini"},
                      follow_redirects=False)
    assert res.status_code == 303
    reloaded = load_config(example_config)
    assert reloaded.asr.llm_profile == "harness:agy_gemini"
    assert reloaded.channel("agy_gemini").audio is True
    assert not any("[asr]" in problem for problem in reloaded.check())

    # 3) 通过网页勾选 gpt 的「支持听录音」，保存后 gpt 也出现在大模型转写选项中；deepseek 未勾选仍被拒绝
    res_gpt = client.post(
        "/settings/models/gpt",
        data={"csrf": csrf, "model": "gpt-4o-audio", "base_url": "https://relay.example/v1",
              "audio_present": "1", "audio": "1"},
        follow_redirects=False,
    )
    assert res_gpt.status_code == 303
    settings_html2 = client.get("/settings").text
    assert 'value="gpt"' in settings_html2
    assert "gpt" in load_config(example_config).models and load_config(example_config).profile("gpt").audio is True

    # 4) 新增 Antigravity 档案：Gemini 默认 audio=True，Claude 默认 audio=False
    res_add_gem = client.post("/settings/models/add-harness",
                              data={"csrf": csrf, "harness": "antigravity", "model": "gemini-4-carbon"},
                              follow_redirects=False)
    assert res_add_gem.status_code == 303
    res_add_claude = client.post("/settings/models/add-harness",
                                 data={"csrf": csrf, "harness": "antigravity", "model": "claude-opus-5-5"},
                                 follow_redirects=False)
    assert res_add_claude.status_code == 303
    after_add = load_config(example_config)
    assert after_add.channel("agy_gemini_2").audio is True
    assert after_add.channel("agy_gemini_3").audio is False
    assert after_add.channel("agy_gemini_3").can_transcribe_audio is False

    # 5) 外部直接修改 config.toml 后，刷新设置页能自动同步磁盘上的新配置
    ext_text = example_config.read_text(encoding="utf-8").replace(
        'llm_profile = "harness:agy_gemini"', 'llm_profile = "harness:agy_gemini_2"'
    )
    example_config.write_text(ext_text, encoding="utf-8")
    client.get("/settings")
    assert client.app.state.cfg.asr.llm_profile == "harness:agy_gemini_2"
    settings_html3 = client.get("/settings").text
    assert 'value="harness:agy_gemini_2" selected' in settings_html3

    # 6) create_backend 与 check_capabilities 兼容旧配置（audio=False 的 agy_gemini 仍可创建转写器并探测音频）
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness_adapter.resolve_harness_command",
        lambda kind, explicit="": ResolvedCommand(Path("C:/mock/agy.cmd"), ("C:/mock/agy.cmd",), is_batch=True)
        if kind == "antigravity" else None,
    )
    legacy_cfg = load_config(example_config)
    legacy_profile = legacy_cfg.channel("agy_gemini").model_copy(update={"audio": False})
    legacy_cfg = legacy_cfg.model_copy(update={"harnesses": {**legacy_cfg.harnesses, "agy_gemini": legacy_profile}})
    backend = create_backend(legacy_cfg, "llm:agy_gemini", work_dir=example_config.parent / "asr_work")
    assert backend.name == "llm:agy_gemini" and backend.provider.profile.audio is True

    seen_audio: list[bool] = []

    class _FakeProbeProvider:
        def __init__(self, profile):
            self.profile = profile

        def generate_text(self, parts, **_kwargs):
            if any(isinstance(p, AudioPart) for p in parts):
                seen_audio.append(self.profile.audio)
                return SimpleNamespace(output="四八二", usage=Usage())
            return SimpleNamespace(output="OK", usage=Usage())

    monkeypatch.setattr("lecture_analyzer.llm.probe.create_provider", _FakeProbeProvider)
    cap_results = check_capabilities(legacy_profile)
    assert any(r.key == "audio" and r.status == "ok" for r in cap_results)
    assert seen_audio == [True]

# ---------- 阶段二 H-7：持久会话纠错只发修复提示 ----------

def _bare_harness_provider(profile: HarnessChannel) -> HarnessProvider:
    provider = object.__new__(HarnessProvider)
    provider.target = profile
    provider.profile = profile
    return provider


def test_repair_uses_persistent_short_hint_only_when_last_ack_exists():
    profile = HarnessChannel(name="c", harness="claude-code", model="opus", structured="json_schema")
    provider = _bare_harness_provider(profile)
    calls: list[list] = []

    def fake_complete(parts, **kwargs):
        calls.append(list(parts))
        if len(calls) == 1:
            broker._LAST_ACK.value = {"course_id": 7, "purpose": "qa:1", "request_id": "r1"}
            return "不是 JSON", Usage()
        return '{"ok": true, "answer": "x"}', Usage()

    provider._complete = fake_complete  # type: ignore[method-assign]
    try:
        result = provider.generate_structured([TextPart("很长的转写：" + "资料" * 500)], _SampleSchema)
    finally:
        broker.clear_last_ack()
        import lecture_analyzer.llm.harness_adapter as harness_adapter_mod

        harness_adapter_mod._REPAIR_FALLBACK.value = None
    assert result.output == _SampleSchema(ok=True, answer="x")
    assert len(calls) == 2
    assert len(calls[1]) == 1 and isinstance(calls[1][0], TextPart)
    assert "很长的转写" not in calls[1][0].text
    assert "你上一条回复没有通过 _SampleSchema 校验" in calls[1][0].text
    assert "不要重新分析资料" in calls[1][0].text


def test_repair_without_ack_resends_original_parts_with_stateless_hint():
    profile = HarnessChannel(name="c", harness="claude-code", model="opus", structured="json_schema")
    provider = _bare_harness_provider(profile)
    broker.clear_last_ack()
    calls: list[list] = []

    def fake_complete(parts, **kwargs):
        calls.append(list(parts))
        if len(calls) == 1:
            return "不是 JSON", Usage()
        return '{"ok": true, "answer": "x"}', Usage()

    provider._complete = fake_complete  # type: ignore[method-assign]
    provider.generate_structured([TextPart("转写原文")], _SampleSchema)
    assert len(calls[1]) == 2 and calls[1][0].text == "转写原文"
    assert "请重新完成同样的任务" in calls[1][1].text


def test_repair_falls_back_to_full_parts_when_broker_unavailable(monkeypatch):
    from lecture_analyzer.llm.harness.broker import BrokerUnavailable

    profile = HarnessChannel(name="c", harness="claude-code", model="opus", structured="json_schema")
    provider = _bare_harness_provider(profile)
    broker.clear_last_ack()

    class FlakyClient:
        def __init__(self) -> None:
            self.calls = 0

        def complete(self, profile, parts, **kwargs):
            self.calls += 1
            if self.calls == 1:
                broker._LAST_ACK.value = {"course_id": 7, "purpose": "qa:1", "request_id": "r1"}
                return "不是 JSON", Usage()
            raise BrokerUnavailable("Broker 中途退出")

    client = FlakyClient()
    monkeypatch.setattr(broker, "client_from_env", lambda timeout_s=None: client)
    local_calls: list[list] = []

    def fake_local(parts, **kwargs):
        local_calls.append(list(parts))
        return '{"ok": true, "answer": "x"}', Usage()

    provider._complete_local = fake_local  # type: ignore[method-assign]
    try:
        result = provider.generate_structured([TextPart("转写原文")], _SampleSchema)
    finally:
        broker.clear_last_ack()
    assert result.output == _SampleSchema(ok=True, answer="x")
    assert len(local_calls) == 1 and len(local_calls[0]) == 2
    assert local_calls[0][0].text == "转写原文"
    assert "请重新完成同样的任务" in local_calls[0][1].text
    assert "你上一条回复" not in local_calls[0][1].text


def test_repair_falls_back_to_full_parts_when_broker_env_missing(monkeypatch):
    """H-7：第二次调用连 Broker 环境变量都没有时，无状态直连也要拿到完整版纠错输入。"""
    from pydantic import ValidationError

    profile = HarnessChannel(name="c", harness="claude-code", model="opus", structured="json_schema")
    provider = _bare_harness_provider(profile)
    broker._LAST_ACK.value = {"course_id": 7, "purpose": "qa:1", "request_id": "r1"}
    try:
        try:
            _SampleSchema.model_validate({})
        except ValidationError as exc:
            short = provider._repair_parts([TextPart("转写原文")], exc, _SampleSchema)
        assert len(short) == 1
        broker.clear_last_ack()
        captured: list[list] = []
        monkeypatch.setattr(broker, "client_from_env", lambda timeout_s=None: None)

        def fake_local(parts, **kwargs):
            captured.append(list(parts))
            return '{"ok": true, "answer": "x"}', Usage()

        provider._complete_local = fake_local  # type: ignore[method-assign]
        provider._complete(short, system=None, schema=_SampleSchema, effort=None, max_tokens=100)
        assert len(captured) == 1 and len(captured[0]) == 2
        assert captured[0][0].text == "转写原文"
        assert "请重新完成同样的任务" in captured[0][1].text
    finally:
        broker.clear_last_ack()


def test_harness_provider_stateless_parts_for_direct_and_stateless_not_persistent(monkeypatch):
    """评审修复 1：HarnessProvider 在持久会话走 parts；直连/非持久才改用无状态完整历史版。"""
    from lecture_analyzer.llm.harness.broker import BrokerUnavailable

    profile = HarnessChannel(name="c", harness="claude-code", model="opus", structured="json_schema")
    provider = _bare_harness_provider(profile)
    slim = [TextPart("省略历史的版本")]
    full = [TextPart("完整历史版本")]
    broker.clear_last_ack()

    class DeadClient:
        def complete(self, *args, **kwargs):
            raise BrokerUnavailable("Broker 不可用")

    captured: list[list] = []

    def fake_local(parts, **kwargs):
        captured.append(list(parts))
        return '{"ok": true, "answer": "x"}', Usage()

    monkeypatch.setattr(broker, "client_from_env", lambda timeout_s=None: DeadClient())
    provider._complete_local = fake_local  # type: ignore[method-assign]
    provider.generate_structured(slim, _SampleSchema, stateless_parts=full)
    assert captured and captured[0][0].text == "完整历史版本"

    seen: list[list] = []
    seen_alt: list[list | None] = []

    class OkClient:
        def complete(self, profile_arg, parts, *, system=None, schema=None, effort=None, max_tokens=None,
                     scope=None, stateless_parts=None):
            seen.append(list(parts))
            seen_alt.append(list(stateless_parts) if stateless_parts is not None else None)
            return '{"ok": true, "answer": "x"}', Usage()

    monkeypatch.setattr(broker, "client_from_env", lambda timeout_s=None: OkClient())
    provider2 = _bare_harness_provider(profile)
    with broker.harness_scope(7, "qa:1"):
        provider2.generate_structured(slim, _SampleSchema, stateless_parts=full)
    assert seen[-1][0].text == "省略历史的版本"  # 持久会话仍用 parts
    assert seen_alt[-1] and seen_alt[-1][0].text == "完整历史版本"  # 重建时可换用完整输入

    provider3 = _bare_harness_provider(profile)
    provider3.generate_structured(slim, _SampleSchema, stateless_parts=full)  # 无用途：不会走持久会话
    assert seen[-1][0].text == "完整历史版本"
    assert seen_alt[-1] is None


def test_repair_full_parts_use_stateless_history_when_provided():
    """评审修复 1：有完整历史版时，持久纠错留作回退的完整版以它为基础。"""
    from pydantic import ValidationError

    profile = HarnessChannel(name="c", harness="claude-code", model="opus", structured="json_schema")
    provider = _bare_harness_provider(profile)
    import lecture_analyzer.llm.harness_adapter as harness_adapter_mod
    from lecture_analyzer.llm import base as base_mod

    broker._LAST_ACK.value = {"course_id": 7, "purpose": "qa:1", "request_id": "r1"}
    try:
        token = base_mod._STATELESS_PARTS.set([TextPart("完整历史版本")])
        try:
            try:
                _SampleSchema.model_validate({})
            except ValidationError as exc:
                short = provider._repair_parts([TextPart("省略历史的版本")], exc, _SampleSchema)
        finally:
            base_mod._STATELESS_PARTS.reset(token)
        assert len(short) == 1
        _short, full = harness_adapter_mod._REPAIR_FALLBACK.value
        assert [part.text for part in full][0] == "完整历史版本"
        assert "请重新完成同样的任务" in full[-1].text
    finally:
        broker.clear_last_ack()
        harness_adapter_mod._REPAIR_FALLBACK.value = None
