"""v0.6.0 模型接入重构（块 1）：Harness 渠道解析、删除/迁移、ACP 规格与运行态清理的单测。

全部离线：ACP 交互一律用假客户端 / 假进程模拟，不调用真实模型。
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lecture_analyzer.config import AppConfig, ConfigError, load_config
from lecture_analyzer.config_edit import (
    ChannelInUseError,
    add_harness_profile,
    delete_target,
    migrate_legacy_harnesses,
)
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.library import Library
from lecture_analyzer.llm import (
    FallbackProvider,
    HarnessChannel,
    ModelProfile,
    QuotaExhaustedError,
    TextPart,
    Usage,
)
from lecture_analyzer.llm.harness import HarnessRequest, broker
from lecture_analyzer.llm.harness.acp import (
    AGY_SPEC,
    CUSTOM_ACP_SPEC,
    DSH_SPEC,
    AcpDriver,
    _option_values,
    _plan_model_switch,
    _split_group_model_and_effort,
)
from lecture_analyzer.llm.harness.discovery import ResolvedCommand, resolve_harness_command
from lecture_analyzer.llm.harness.pool import HarnessPool
from lecture_analyzer.llm.harness.sessions import SessionStore
from lecture_analyzer.llm.probe import _probe_profile

from .conftest import FakeProvider, make_profile


def _write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


# ---------- 1. 配置解析 ----------


def test_harnesses_table_parsed_as_channel(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, """
[harnesses.dsh]
harness = "deepseek-harness"
model = "deepseek-official/deepseek-flash"
args = ["--foo", "bar"]
vision = false
audio = false
structured = "prompt"
supports_effort = true
max_context = 128000
max_output = 16000
tokens_per_char = 1.0
session_mode = "persistent"
workspace_access = false
fallback = "api"
fallback_on_quota = true
pool_max_processes = 4
idle_timeout_s = 600
extract_session = "lecture"
cleanup_conversation = false
max_concurrency = 3

[harnesses.dsh.env]
STUB = "x"
"""))
    assert cfg.models == {}
    with pytest.raises(ConfigError, match="Harness 渠道"):
        cfg.profile("dsh")
    channel = cfg.channel("dsh")
    assert isinstance(channel, HarnessChannel)
    assert channel.harness_kind == "deepseek-harness"
    assert channel.model == "deepseek-official/deepseek-flash"
    assert channel.args == ["--foo", "bar"] and channel.env == {"STUB": "x"}
    assert cfg.resolve_target("harness:dsh") is channel
    assert cfg.resolve_target("dsh") is channel


def test_isolate_user_config_is_known_harness_field(tmp_path: Path):
    """H-2/C-2：isolate_user_config 进入 HarnessChannel 字段表与 options；旧 extra_options 收纳袋已删除。"""
    from lecture_analyzer.llm.base import HarnessChannel

    cfg = load_config(_write_config(tmp_path, """
[harnesses.codex]
harness = "codex"
model = "m"
isolate_user_config = true
ignore_user_config = true
"""))
    channel = cfg.channel("codex")
    assert channel.isolate_user_config is True and channel.ignore_user_config is True
    assert channel.options["isolate_user_config"] is True
    assert "extra_options" not in HarnessChannel.model_fields


def test_workspace_access_defaults_only_claude_code(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, """
[harnesses.claude_local]
harness = "claude-code"
model = "opus"

[harnesses.agy]
harness = "antigravity"
model = "gemini-4-neon"

[harnesses.agy_on]
harness = "antigravity"
model = "gemini-4-neon"
workspace_access = true

[harnesses.claude_off]
harness = "claude-code"
model = "opus"
workspace_access = false
"""))
    assert cfg.channel("claude_local").workspace_access is True
    assert cfg.channel("agy").workspace_access is False
    assert cfg.channel("agy_on").workspace_access is True
    assert cfg.channel("claude_off").workspace_access is False


def _full_harness_channel() -> HarnessChannel:
    """所有字段都取非默认值的渠道，用于检查序列化往返不丢字段。"""
    return HarnessChannel(
        name="c", harness="claude-code", model="opus", command="C:/bin/claude.exe", args=["--x"],
        vision=True, audio=True, structured="json_schema", supports_effort=True,
        max_context=200_000, max_output=32_000, tokens_per_char=1.2, timeout_s=900.0,
        session_mode="stateless", workspace_access=True, fallback="api", fallback_on_quota=False,
        pool_max_processes=7, idle_timeout_s=123.0, extract_session="course",
        cleanup_conversation=False, env={"A": "B"}, max_concurrency=3, max_retries=2,
        ignore_user_config=True, isolate_user_config=True, stream_idle_s=900.0,
    )


@pytest.mark.parametrize(
    "field", [name for name in HarnessChannel.model_fields if name != "fallback_profile"]
)
def test_harness_channel_roundtrip_keeps_every_field(field: str):
    """C-1：Broker 客户端 model_dump 按字段名发送，服务端 model_validate 必须接受字段名与别名两种写法。"""
    sample = _full_harness_channel()
    restored = HarnessChannel.model_validate(
        json.loads(json.dumps(sample.model_dump(exclude={"fallback_profile"}), ensure_ascii=False))
    )
    assert getattr(restored, field) == getattr(sample, field)


def test_harness_channel_roundtrip_keeps_stream_idle_s_override():
    """复现 C-1：stream_idle_s=900 往返后不能变回默认的 300。"""
    restored = HarnessChannel.model_validate(
        _full_harness_channel().model_dump(exclude={"fallback_profile"})
    )
    assert restored.stream_idle_override == 900.0 and restored.stream_idle_s == 900.0


@pytest.mark.parametrize(("session_mode", "purpose"), [
    (mode, purpose) for mode in ("stateless", "persistent") for purpose in ("qa:1", "extract:1", "")
])
@pytest.mark.parametrize("workspace_access", [True, False])
def test_mounts_workspace_matrix(session_mode: str, purpose: str, workspace_access: bool):
    """H-8：只有常驻会话、qa: 用途且开启 workspace_access 才挂载课程工作区。"""
    channel = HarnessChannel(
        name="c", harness="claude-code", model="opus",
        session_mode=session_mode, workspace_access=workspace_access,
    )
    expected = session_mode == "persistent" and purpose.startswith("qa:") and workspace_access
    assert channel.mounts_workspace(purpose) is expected


def test_legacy_harness_model_promoted_in_memory_without_writing_disk(tmp_path: Path):
    cfg_path = _write_config(tmp_path, """
[models.claude_local]
adapter = "harness"
model = "opus"
vision = true
structured = "json_schema"
supports_effort = true

[models.claude_local.options]
harness = "claude-code"
session_mode = "persistent"

[models.agy_gemini]
adapter = "harness"
model = "gemini-4-neon"
vision = true
audio = true
structured = "prompt"
supports_effort = true

[models.agy_gemini.options]
harness = "antigravity"
""")
    before = cfg_path.read_bytes()
    before_mtime = cfg_path.stat().st_mtime_ns
    cfg = load_config(cfg_path)
    assert cfg_path.read_bytes() == before
    assert cfg_path.stat().st_mtime_ns == before_mtime

    claude = cfg.channel("claude_local")
    assert isinstance(claude, HarnessChannel) and claude.harness_kind == "claude-code"
    assert claude.workspace_access is True  # 旧格式没写 workspace_access，claude-code 默认开启
    assert claude.session_mode == "persistent"
    agy = cfg.channel("agy_gemini")
    assert agy.harness_kind == "antigravity" and agy.workspace_access is False
    assert cfg.legacy_harness_models == {"claude_local", "agy_gemini"}
    # 类型纯化：旧条目只出现在 cfg.harnesses，不再滞留 cfg.models
    assert "claude_local" not in cfg.models and "agy_gemini" not in cfg.models
    assert cfg.resolve_target("claude_local") is claude


def test_resolve_target_bare_prefixed_and_errors():
    model = ModelProfile(name="m", adapter="openai_compat", model="gpt")
    channel = HarnessChannel(name="h", harness="claude-code", model="opus")
    cfg = AppConfig(models={"m": model}, harnesses={"h": channel})
    assert cfg.resolve_target("m") is model
    assert cfg.resolve_target("model:m") is model
    assert cfg.resolve_target("h") is channel
    assert cfg.resolve_target("harness:h") is channel
    with pytest.raises(ConfigError, match="没有名为「nope」"):
        cfg.resolve_target("nope")
    with pytest.raises(ConfigError, match="没有指定模型档案或 Harness 渠道"):
        cfg.resolve_target("")
    with pytest.raises(ConfigError, match="没有名为「nope」的 Harness 渠道"):
        cfg.resolve_target("harness:nope")

    dup = AppConfig(models={"x": model}, harnesses={"x": HarnessChannel(name="x", harness="claude-code", model="opus")})
    with pytest.raises(ConfigError, match="重名"):
        dup.resolve_target("x")
    assert dup.resolve_target("model:x") is dup.models["x"]
    assert dup.resolve_target("harness:x") is dup.harnesses["x"]


def test_models_and_harnesses_same_name_reported_by_check(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, """
[models.x]
adapter = "openai_compat"
model = "gpt"

[harnesses.x]
harness = "claude-code"
model = "opus"
"""))
    assert any("同时出现在 [models] 和 [harnesses]" in problem for problem in cfg.check())
    with pytest.raises(ConfigError, match="重名"):
        cfg.resolve_target("x")


def test_course_asr_llm_harness_prefix_resolves(tmp_path: Path, monkeypatch):
    from lecture_analyzer.asr import create_backend

    cfg = load_config(_write_config(tmp_path, """
[harnesses.agy]
harness = "antigravity"
model = "gemini-4-neon"
audio = true
"""))
    seen: list[HarnessChannel] = []
    monkeypatch.setattr(
        "lecture_analyzer.llm.create_provider",
        lambda profile: (seen.append(profile), SimpleNamespace(profile=profile))[1],
    )
    backend_prefixed = create_backend(cfg, "llm:harness:agy", work_dir=tmp_path / "w1")
    backend_bare = create_backend(cfg, "llm:agy", work_dir=tmp_path / "w2")
    assert backend_prefixed.providers[0].profile is backend_bare.providers[0].profile
    assert backend_prefixed.providers[0].profile is cfg.channel("agy")


def test_cross_system_fallback_chain(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, """
[models.api]
adapter = "openai_compat"
model = "gpt-x"

[models.api.options]
fallback = "harness:local"

[harnesses.local]
harness = "claude-code"
model = "opus"
fallback = "api"
"""))
    api = cfg.profile("api")
    local = cfg.channel("local")
    assert isinstance(api.fallback_profile, HarnessChannel)
    assert api.fallback_profile.name == "local"
    assert isinstance(local.fallback_profile, ModelProfile)
    assert local.fallback_profile.name == "api"
    # 链不会绕回自己
    assert api.fallback_profile.fallback_profile is None
    assert local.fallback_profile.fallback_profile is None


def test_fallback_with_harness_prefix_resolves_at_runtime(tmp_path: Path):
    """设置页写入 fallback = "harness:x" 后，运行时也必须真的解析出 fallback_profile 回落。"""
    cfg = load_config(_write_config(tmp_path, """
[models.api]
adapter = "openai_compat"
model = "gpt-x"

[models.api.options]
fallback = "harness:local"

[harnesses.local]
harness = "claude-code"
model = "opus"
"""))
    api = cfg.profile("api")
    assert isinstance(api.fallback_profile, HarnessChannel)
    assert api.fallback_profile.name == "local"
    assert api.fallback_profile.is_configured
    assert cfg.resolve_target("harness:local") is cfg.channel("local")


def test_custom_acp_without_command_not_discovered_and_reported(tmp_path: Path, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr("shutil.which", lambda name: calls.append(name) or None)
    assert resolve_harness_command("custom-acp", "", use_cache=False) is None
    assert calls == []  # 没填 command 时不做任何 PATH 搜索

    exe = tmp_path / "acp.exe"
    exe.write_bytes(b"")
    found = resolve_harness_command("custom-acp", str(exe), use_cache=False)
    assert found is not None and found.executable == exe

    cfg = load_config(_write_config(tmp_path, '[harnesses.c]\nharness = "custom-acp"\n'))
    assert any("自定义 ACP 需要填写 command" in problem for problem in cfg.check())


def test_copilot_shim_filtered(tmp_path: Path):
    shim = tmp_path / "copilot-shim" / "copilot.exe"
    shim.parent.mkdir(parents=True)
    shim.write_bytes(b"")
    assert resolve_harness_command("custom-acp", str(shim), use_cache=False) is None


def test_vscode_copilot_exe_filtered(tmp_path: Path):
    # VS Code 安装目录下的 copilot.exe 同样是安装引导桩：路径里带 "vs code"，文件名为 copilot.exe
    shim = tmp_path / "Microsoft VS Code" / "resources" / "app" / "extensions" / "copilot.exe"
    shim.parent.mkdir(parents=True)
    shim.write_bytes(b"")
    assert resolve_harness_command("custom-acp", str(shim), use_cache=False) is None

    # 其它目录下同名的普通可执行文件不受影响
    normal = tmp_path / "myacp" / "copilot.exe"
    normal.parent.mkdir(parents=True)
    normal.write_bytes(b"")
    assert resolve_harness_command("custom-acp", str(normal), use_cache=False) is not None


def test_add_custom_acp_requires_command(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, '[paths]\ndata_dir = "data"\n'))
    with pytest.raises(ConfigError, match="自定义 ACP 需要填写 command"):
        add_harness_profile(cfg, "custom-acp")
    with pytest.raises(ConfigError, match="args 必须是列表"):
        add_harness_profile(cfg, "custom-acp", command="myacp", args="--foo")  # type: ignore[arg-type]

    updated, name = add_harness_profile(cfg, "custom-acp", command="myacp", args=["--foo", "bar"])
    channel = updated.channel(name)
    assert channel.command == "myacp" and channel.args == ["--foo", "bar"]
    assert not any("自定义 ACP 需要填写 command" in problem for problem in updated.check())


# ---------- 2. 迁移 / 删除 ----------


def test_migrate_legacy_harnesses_flattens_and_keeps_comments(tmp_path: Path):
    cfg_path = _write_config(tmp_path, """
# 顶层注释
[models.old]
adapter = "harness"
model = "opus"
vision = true

[models.old.options]
# 选项说明
harness = "claude-code"
session_mode = "persistent"

[models.old.options.env]
# env 说明
STUB = "x"

[steps]
extract = "old"

[models.other]
adapter = "anthropic"
model = "claude-x"
""")
    cfg = load_config(cfg_path)
    updated, moved = migrate_legacy_harnesses(cfg)
    assert moved == ["old"]
    text = cfg_path.read_text(encoding="utf-8")
    assert "[harnesses.old]" in text and "[models.old]" not in text
    assert "[models.old.options]" not in text and "[harnesses.old.env]" in text
    assert "adapter = \"harness\"" not in text
    assert 'extract = "old"' in text  # 裸名引用不改写
    for comment in ("# 顶层注释", "# 选项说明", "# env 说明"):
        assert comment in text
    channel = updated.channel("old")
    assert channel.harness_kind == "claude-code" and channel.model == "opus"
    assert channel.env == {"STUB": "x"} and channel.session_mode == "persistent"
    assert updated.steps["extract"] == "old"


def test_migrate_legacy_harnesses_atomic_on_write_failure(tmp_path: Path, monkeypatch):
    cfg_path = _write_config(tmp_path, """
[models.old]
adapter = "harness"
model = "opus"

[models.old.options]
harness = "claude-code"
""")
    cfg = load_config(cfg_path)
    before = cfg_path.read_bytes()

    def boom_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom_replace)
    with pytest.raises(OSError, match="disk full"):
        migrate_legacy_harnesses(cfg)
    assert cfg_path.read_bytes() == before


def test_migrate_legacy_harness_split_by_other_table(tmp_path: Path):
    """真实冒烟复现：同一个旧档案被 [steps] 拆成两段（[models.x] 在前、[models.x.options] 与 .env 在后），
    迁移后必须是干净的扁平 [harnesses.x] + [harnesses.x.env]，不残留 adapter / options。"""
    cfg_path = _write_config(tmp_path, """# v0.5.x 旧配置
[paths]
data_dir = "data"

[models.agy_gemini]
adapter = "harness"
model = "gemini-4-hydrogen"  # 旧格式行尾注释
audio = true

[steps]
qa = "agy_gemini"

# 写在 [steps] 之后的旧格式表（不连续）
[models.agy_gemini.options]
harness = "antigravity"
cleanup_conversation = true

[models.agy_gemini.options.env]
LEC_SMOKE_FLAG = "1"
""")
    migrated, moved = migrate_legacy_harnesses(load_config(cfg_path))
    text = cfg_path.read_text(encoding="utf-8")
    assert moved == ["agy_gemini"]
    assert "adapter" not in text and "options" not in text and "[models." not in text
    assert "[harnesses.agy_gemini]" in text and "[harnesses.agy_gemini.env]" in text
    assert "# 旧格式行尾注释" in text
    channel = migrated.channel("agy_gemini")
    assert channel.harness == "antigravity" and channel.cleanup_conversation is True
    assert channel.env == {"LEC_SMOKE_FLAG": "1"} and "extra_options" not in HarnessChannel.model_fields
    assert migrated.legacy_harness_models == set() and migrated.steps["qa"] == "agy_gemini"
    assert isinstance(migrated.resolve_target("agy_gemini"), HarnessChannel)


def test_delete_blocked_lists_all_references(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, """
[paths]
data_dir = "data"

[steps]
page_digest = "harness:x"

[asr]
backend = "llm"
llm_profile = "harness:x"

[models.api]
adapter = "openai_compat"
model = "gpt"

[models.api.options]
fallback = "harness:x"

[harnesses.x]
harness = "claude-code"
model = "opus"

[harnesses.other]
harness = "antigravity"
model = "gemini-4-neon"
fallback = "x"
"""))
    with Library(cfg.data_dir / "lecture.db") as library:
        library.add_course("测试课", CourseSettings(), asr="llm:harness:x")
        with pytest.raises(ChannelInUseError) as exc_info:
            delete_target(cfg, "x", library=library)
    message = str(exc_info.value)
    for fragment in (
        "步骤「课件和资料逐页识别」",
        "全局大模型转写 [asr].llm_profile",
        "档案「api」的 fallback",
        "渠道「other」的 fallback",
        "课程「测试课」的转写方案（llm:harness:x）",
    ):
        assert fragment in message


def test_delete_with_replacement_rewrites_refs_and_checks_capabilities(tmp_path: Path):
    # 1) 替代者能力不够时被拒绝，文件不变
    cfg = load_config(_write_config(tmp_path, """
[steps]
page_digest = "harness:x"

[asr]
backend = "llm"
llm_profile = "harness:x"

[harnesses.x]
harness = "claude-code"
model = "opus"
vision = true

[harnesses.repl]
harness = "claude-code"
model = "opus"
vision = false
audio = false
"""))
    before = tmp_path.joinpath("config.toml").read_text(encoding="utf-8")
    with pytest.raises(ConfigError, match="vision"):
        delete_target(cfg, "x", replacement="repl")
    assert tmp_path.joinpath("config.toml").read_text(encoding="utf-8") == before

    # 2) 替代者缺音频，课程级 llm 转写引用时也要拒绝
    cfg2 = load_config(_write_config(tmp_path, """
[paths]
data_dir = "data"

[harnesses.x]
harness = "claude-code"
model = "opus"

[harnesses.repl]
harness = "claude-code"
model = "opus"
vision = true
audio = false
"""))
    with Library(cfg2.data_dir / "lecture.db") as library:
        library.add_course("音频课", CourseSettings(), asr="llm:harness:x")
        with pytest.raises(ConfigError, match="不能接替课程「音频课」"):
            delete_target(cfg2, "x", replacement="repl", library=library)

    # 3) 能力兼容的替代者：课程先改指、配置引用全部改指、被删渠道移除
    cfg3 = load_config(_write_config(tmp_path, """
[paths]
data_dir = "data"

[steps]
page_digest = "harness:x"
extract = "harness:x"

[asr]
backend = "llm"
llm_profile = "harness:x"

[models.api]
adapter = "openai_compat"
model = "gpt"

[models.api.options]
fallback = "harness:x"

[harnesses.x]
harness = "claude-code"
model = "opus"
vision = true

[harnesses.repl2]
harness = "antigravity"
model = "gemini-4-neon"
vision = true
audio = true

[harnesses.other]
harness = "antigravity"
model = "gemini-4-neon"
fallback = "x"
"""))
    with Library(cfg3.data_dir / "lecture.db") as library:
        library.add_course("课程甲", CourseSettings(), asr="llm:harness:x")
        updated = delete_target(cfg3, "x", replacement="repl2", library=library)
        assert library.courses()[0].asr == "llm:harness:repl2"

    assert updated.steps["page_digest"] == "harness:repl2"
    assert updated.steps["extract"] == "harness:repl2"
    assert updated.asr.llm_profile == "harness:repl2"
    assert updated.profile("api").options["fallback"] == "harness:repl2"
    assert updated.channel("other").fallback == "harness:repl2"
    with pytest.raises(ConfigError, match="Harness 渠道"):
        updated.channel("x")
    assert "[harnesses.x]" not in tmp_path.joinpath("config.toml").read_text(encoding="utf-8")


def test_delete_unreferenced_channel_removes_table_keeps_comments(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, """
# 全局注释
[models.api]  # api 表头
adapter = "openai_compat"
model = "gpt"

[harnesses.x]
harness = "claude-code"
model = "opus"
"""))
    updated = delete_target(cfg, "x")
    with pytest.raises(ConfigError, match="Harness 渠道"):
        updated.channel("x")
    text = tmp_path.joinpath("config.toml").read_text(encoding="utf-8")
    assert "[harnesses.x]" not in text
    assert "# 全局注释" in text and "# api 表头" in text and "[models.api]" in text


def test_delete_api_profile_keeps_credentials(tmp_path: Path, monkeypatch):
    import lecture_analyzer.credentials as credentials

    def boom(name: str) -> None:
        raise AssertionError("删除 API 档案绝不应删除凭据管理器里的密钥")

    monkeypatch.setattr(credentials, "delete_secret", boom)
    cfg = load_config(_write_config(tmp_path, """
[models.api]
adapter = "anthropic"
model = "claude-x"
api_key_env = "LEC_TEST_KEY"
"""))
    updated = delete_target(cfg, "api")
    assert "api" not in updated.models
    assert "[models.api]" not in tmp_path.joinpath("config.toml").read_text(encoding="utf-8")


def test_executor_error_hint_is_narrowed_to_specific_phrases():
    """H-10：裸 quota / exhausted / error / 404 不再判为执行器错误。"""
    from lecture_analyzer.llm.harness.acp import _is_executor_error_warning

    for text in ("⚠ quota", "⚠ exhausted", "⚠ HTTP error 404", "⚠ 注意：青霉素禁忌"):
        assert _is_executor_error_warning(text) is False
    for text in (
        "⚠ RESOURCE_EXHAUSTED (code 429)",
        "⚠ individual quota reached",
        "⚠ quota exceeded",
        "⚠ insufficient balance",
    ):
        assert _is_executor_error_warning(text) is True


def test_split_executor_warnings_preserves_original_chunk_boundaries():
    """H-10：纯函数按原始分块三分类，候选之外的 ⚠ 块一律算正文。"""
    from lecture_analyzer.llm.harness.acp import AcpChunk, split_executor_warnings

    body, errors, infos = split_executor_warnings([
        AcpChunk("⚠ 注意：青霉素禁忌", True),
        AcpChunk("正文尾巴", False),
    ])
    assert body == "⚠ 注意：青霉素禁忌正文尾巴" and not errors and not infos

    body, errors, infos = split_executor_warnings([
        AcpChunk('{"note": "', False),
        AcpChunk('⚠ HTTP error 404"}', True),
    ])
    assert body == '{"note": "⚠ HTTP error 404"}' and not errors and not infos

    body, errors, infos = split_executor_warnings([
        AcpChunk("⚠ Model fallback to backup", True),
        AcpChunk('{"ok": true}', False),
    ])
    assert body == '{"ok": true}' and len(infos) == 1 and not errors

    body, errors, infos = split_executor_warnings([
        AcpChunk("正文\n", False),
        AcpChunk("⚠ RESOURCE_EXHAUSTED (code 429)", True),
    ])
    assert body == "正文\n" and len(errors) == 1 and not infos

    # 既有信息提示语义：正文后紧跟的提示块（即使正文未以换行结尾）被移除
    body, errors, infos = split_executor_warnings([
        AcpChunk("正常回答", False),
        AcpChunk("  ⚠ 提示：当前已启用精简上下文模式\n", True),
    ])
    assert body == "正常回答" and len(infos) == 1 and not errors

    # 正文中间的 ⚠ 块不走候选，不参与分类
    body, errors, infos = split_executor_warnings([
        AcpChunk("开头", False),
        AcpChunk("⚠ RESOURCE_EXHAUSTED (code 429)", True),
        AcpChunk("结尾", False),
    ])
    assert body == "开头⚠ RESOURCE_EXHAUSTED (code 429)结尾" and not errors and not infos


# ---------- 3. ACP 规格（DSH 分组 / custom-acp / 配额） ----------


class _FakeStream:
    def close(self) -> None:
        pass


class _FakeProc:
    pid = 999999

    def __init__(self) -> None:
        self.stdin = _FakeStream()
        self.stdout = _FakeStream()
        self.stderr = _FakeStream()

    def poll(self) -> int:
        return 0

    def wait(self, timeout: float | None = None) -> int:
        return 0


class _RecordingClient:
    instances: list["_RecordingClient"] = []
    prompt_result: dict[str, Any] = {"result": {"stopReason": "end_turn", "usage": {}}}
    prompt_text = "OK"

    def __init__(self, proc: Any, *, timeout_s: float, idle_s: float, label: str,
                 warning_prefix: str = "", tool_call_policy: str = "observe",
                 cancel_method: str = "session/cancel", cancel_event: Any = None,
                 cancel_grace_s: float = 5.0) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.stderr_text = ""
        self.instances.append(self)

    def send(self, payload: dict[str, Any]) -> None:
        pass

    def call(
        self,
        method: str,
        params: dict[str, Any],
        *,
        collect_text: bool = False,
        warnings_out: list[str] | None = None,
        timeout_s: float | None = None,
        cancel_event: Any = None,
        cancel_grace_s: float = 5.0,
        tool_guard: Any = None,
    ) -> tuple[dict[str, Any], str]:
        self.calls.append((method, params))
        if method == "initialize":
            return {"result": {"protocolVersion": 1, "agentCapabilities": {}}}, ""
        if method == "session/new":
            return {"result": {
                "sessionId": "550e8400-e29b-41d4-a716-446655440000",
                "configOptions": [
                    {"id": "mode", "currentValue": "default", "options": [{"value": "default"}]},
                    {"id": "model", "currentValue": "deepseek-chat",
                     "options": [{"value": json.dumps(["deepseek-account", "deepseek-flash"])},
                                 {"value": json.dumps(["deepseek-official", "deepseek-chat"])}]},
                    {"id": "reasoning_effort", "currentValue": "low",
                     "options": [{"value": "low"}, {"value": "medium"}, {"value": "high"}]},
                ],
            }}, ""
        if method == "session/set_model":
            return {"result": {"configOptions": []}}, ""
        if method == "session/set_config_option":
            return {"result": {"configOptions": []}}, ""
        if method == "session/prompt":
            return self.prompt_result, self.prompt_text
        return {"result": {}}, ""


def _patch_acp_turn(monkeypatch):
    import lecture_analyzer.llm.harness.acp as acp_mod

    captured: dict[str, list[str]] = {}

    def fake_popen(resolved, args, cwd, env, stdin, stdout, stderr):
        captured["args"] = list(args)
        return _FakeProc()

    monkeypatch.setattr(acp_mod, "popen_command", fake_popen)
    monkeypatch.setattr(acp_mod, "_AcpClient", _RecordingClient)
    return captured


def _acp_request(model: str, *, harness: str = "deepseek-harness", args: list[str] | None = None) -> HarnessRequest:
    channel = HarnessChannel(name="dsh", harness=harness, model=model, supports_effort=True, args=args or [])
    return HarnessRequest(profile=channel, parts=[TextPart("hi")], system=None, schema=None,
                          effort=None, max_tokens=100)


def test_dsh_model_group_value_default_and_explicit(tmp_path: Path, monkeypatch):
    import lecture_analyzer.llm.harness.acp as acp_mod

    captured = _patch_acp_turn(monkeypatch)
    resolved = ResolvedCommand(Path("fake-dsh"), ("fake-dsh",))

    def model_value(instance: _RecordingClient) -> str:
        for method, params in instance.calls:
            if method == "session/set_config_option" and params.get("configId") == "model":
                return str(params["value"])
        raise AssertionError("没有调用 session/set_config_option 设置 model")

    # 只写型号：用规格里的默认分组 deepseek-account，档位后缀只作用在型号部分
    _RecordingClient.instances.clear()
    _RecordingClient.prompt_result = {"result": {"stopReason": "end_turn", "usage": {}}}
    _RecordingClient.prompt_text = "OK"
    response = AcpDriver(DSH_SPEC).complete(resolved, _acp_request("deepseek-flash-low"), {})
    assert response.text == "OK" and captured["args"] == ["--profile", "acp"]
    assert model_value(_RecordingClient.instances[0]) == json.dumps(
        ["deepseek-account", "deepseek-flash"], ensure_ascii=False
    )

    # 分组/型号 + 档位后缀：显式分组 deepseek-official
    _RecordingClient.instances.clear()
    AcpDriver(DSH_SPEC).complete(resolved, _acp_request("deepseek-official/deepseek-flash-high"), {})
    # 服务端可选值里没有这一项时退回紧凑 JSON（dsh 的写法，逗号后没有空格）
    assert model_value(_RecordingClient.instances[0]) == '["deepseek-official","deepseek-flash"]'

    # 解析辅助函数
    group, model, effort = _split_group_model_and_effort(
        "deepseek-official/deepseek-flash-low", {"deepseek-flash"}, DSH_SPEC.model_group
    )
    assert group == ("deepseek-official",) and model == "deepseek-flash" and effort == "low"

    # deepseek-harness 预设默认值
    base = load_config(_write_config(tmp_path, '[paths]\ndata_dir = "data"\n'))
    added, name = add_harness_profile(base, "deepseek-harness")
    assert added.channel(name).model == "deepseek-flash"
    assert added.channel(name).workspace_access is False


def test_dsh_group_model_effort_suffix_split():
    config_options = [
        {
            "id": "model",
            "currentValue": json.dumps(["deepseek-account", "deepseek-chat"]),
            "options": [
                {"value": json.dumps(["deepseek-account", "deepseek-flash"])},
                {"value": json.dumps(["deepseek-official", "deepseek-chat"])},
            ],
        }
    ]
    current, available = _option_values(config_options, "model")
    assert current == "deepseek-chat"
    assert available == ["deepseek-flash", "deepseek-chat"]
    group, model, effort = _split_group_model_and_effort(
        "deepseek-official/deepseek-flash-low", set(available), DSH_SPEC.model_group
    )
    assert group == ("deepseek-official",) and model == "deepseek-flash" and effort == "low"


def test_dsh_real_nested_options_and_exact_value(monkeypatch):
    """按真实 dsh 0.2.x 的 configOptions（{group, options:[...]} 嵌套、值为无空格的 JSON 串）解析与设值。"""
    from lecture_analyzer.llm.harness.acp import _group_option_value, _set_session_model

    real_options = [{
        "id": "model", "type": "select",
        "currentValue": '["deepseek-official","deepseek-v4-flash"]',
        "options": [
            {"group": "deepseek-official", "options": [
                {"value": '["deepseek-official","deepseek-v4-flash"]', "name": "deepseek-v4-flash"},
                {"value": '["deepseek-official","deepseek-flash"]', "name": "DeepSeek-V4.1-Flash"},
            ]},
            {"group": "deepseek-account", "options": [
                {"value": '["deepseek-account","deepseek-flash"]', "name": "DeepSeek-V4.1-Flash"},
            ]},
            {"group": "workbuddy", "options": [
                {"value": '["workbuddy","cn:deepseek-v4.1-flash"]', "name": "CNDeepseek-V4.1-Flash"},
            ]},
        ],
    }]
    current, available = _option_values(real_options, "model")
    assert current == "deepseek-v4-flash"
    assert available == ["deepseek-v4-flash", "deepseek-flash", "deepseek-flash", "cn:deepseek-v4.1-flash"]
    # 原样取服务端字符串（无空格），而不是 json.dumps 默认带空格的写法
    assert _group_option_value(real_options, "model", ["deepseek-account", "deepseek-flash"]) == (
        '["deepseek-account","deepseek-flash"]'
    )
    assert _group_option_value(real_options, "model", ["workbuddy", "cn:deepseek-v4.1-flash"]) == (
        '["workbuddy","cn:deepseek-v4.1-flash"]'
    )
    # 选项里没有时退回紧凑 JSON
    assert _group_option_value(real_options, "model", ["x", "y"]) == '["x","y"]'
    target, group, effort, needs = _plan_model_switch(DSH_SPEC, "workbuddy/cn:deepseek-v4.1-flash", real_options)
    assert (target, group, effort, needs) == ("cn:deepseek-v4.1-flash", ("workbuddy",), None, True)

    sent: list[dict[str, Any]] = []

    class _Client:
        stderr_text = ""

        def call(self, method, params, **_kwargs):
            sent.append(params)
            return {"result": {}}, ""

    _set_session_model(_Client(), SimpleNamespace(name="dsh"), "sid", "deepseek-flash", DSH_SPEC,
                       model_group=("deepseek-account",), config_options=real_options)
    assert sent[-1]["value"] == '["deepseek-account","deepseek-flash"]'


def test_rpc_invalid_params_not_misclassified_as_login():
    """-32602 参数错误只按 RPC 报错归类：stderr 里其他账户的 HTTP 401 噪音不能把它误判成「未登录」。"""
    from lecture_analyzer.llm.harness.acp import _check_rpc_error

    channel = HarnessChannel(name="dsh", harness="deepseek-harness", model="deepseek-flash")
    noisy_stderr = "[llm-deepseek-api-key] model listing failed (https://api.deepseek.com/models answered HTTP 401)"
    with pytest.raises(Exception) as info:
        _check_rpc_error(
            {"error": {"code": -32602, "message": "Invalid params: unknown model option: [\"a\", \"b\"]"}},
            channel, noisy_stderr,
        )
    assert "未登录" not in str(info.value) and "unknown model option" in str(info.value)
    # 其它错误码：RPC 报错本身归不到具体类别时，仍带上 stderr 一起归类（保持 agy 从 stderr 识别未登录的既有行为）
    with pytest.raises(Exception) as info2:
        _check_rpc_error({"error": {"code": -32603, "message": "Internal error"}}, channel, "HTTP 401 Unauthorized")
    assert "未登录" in str(info2.value)
    # 真实冒烟复现：dsh 余额不足（-32603）+ stderr 里其他账户的 401 噪音 → 必须归为额度用尽，才能触发回落
    with pytest.raises(QuotaExhaustedError):
        _check_rpc_error(
            {"error": {"code": -32603,
                       "message": "Internal error: turn failed: Insufficient Balance (request_id: 873737b0)"}},
            channel, noisy_stderr,
        )


def test_dsh_switches_when_only_group_differs():
    """型号名相同、只换分组（deepseek-account → deepseek-official）时也必须切换；分组和型号都一致时不重复切换。"""

    def options(current: Any) -> list[dict[str, Any]]:
        return [{
            "id": "model",
            "currentValue": current,
            "options": [
                {"value": json.dumps(["deepseek-account", "deepseek-flash"])},
                {"value": json.dumps(["deepseek-official", "deepseek-flash"])},
            ],
        }]

    on_account = options(json.dumps(["deepseek-account", "deepseek-flash"]))
    target, group, effort, needs = _plan_model_switch(DSH_SPEC, "deepseek-official/deepseek-flash-high", on_account)
    assert (target, group, effort, needs) == ("deepseek-flash", ("deepseek-official",), "high", True)
    # 只写型号时用默认分组 deepseek-account，与当前一致，不需要切换
    assert _plan_model_switch(DSH_SPEC, "deepseek-flash", on_account)[3] is False
    # currentValue 直接是列表（而非 JSON 串）时同样按分组比较
    assert _plan_model_switch(DSH_SPEC, "deepseek-flash", options(["deepseek-account", "deepseek-flash"]))[3] is False
    # 当前值无法识别为分组时宁可切换一次
    assert _plan_model_switch(DSH_SPEC, "deepseek-flash", options("deepseek-flash"))[3] is True
    # 非分组渠道（agy）仍按型号名比较，行为不变
    agy_options = [{"id": "model", "currentValue": "gemini-4-neon", "options": [{"value": "gemini-4-neon"}]}]
    assert _plan_model_switch(AGY_SPEC, "gemini-4-neon", agy_options)[3] is False
    assert _plan_model_switch(AGY_SPEC, "gemini-4-carbon", agy_options)[3] is True


def test_uses_persistent_session_single_rule_for_all_callers():
    """Broker、问答流水线、问答页共用 HarnessChannel.uses_persistent_session：claude 与各 ACP 渠道按 session_mode，codex 不走。"""
    from lecture_analyzer.pipeline.qa import _uses_persistent_qa_harness

    def channel(kind: str, mode: str = "persistent") -> HarnessChannel:
        return HarnessChannel(name=f"c_{kind}", harness=kind, model="m", session_mode=mode, command="x")

    for kind in ("claude-code", "antigravity", "deepseek-harness", "custom-acp"):
        assert channel(kind).uses_persistent_session is True, kind
        assert channel(kind, "stateless").uses_persistent_session is False, kind
        assert _uses_persistent_qa_harness(channel(kind), True) is True, kind
        assert _uses_persistent_qa_harness(channel(kind), False) is False, kind
    assert channel("codex").uses_persistent_session is False
    assert _uses_persistent_qa_harness(channel("codex"), True) is False
    # API 档案永远不走持久 Harness 会话
    api = ModelProfile(name="relay", adapter="openai_compat", model="gpt-x", base_url="https://relay.example.com/v1")
    assert _uses_persistent_qa_harness(api, True) is False


def test_custom_acp_uses_channel_args(tmp_path: Path, monkeypatch):
    captured = _patch_acp_turn(monkeypatch)
    resolved = ResolvedCommand(Path("fake-acp"), ("fake-acp",))
    _RecordingClient.instances.clear()
    _RecordingClient.prompt_result = {"result": {"stopReason": "end_turn", "usage": {}}}
    _RecordingClient.prompt_text = "OK"

    request = _acp_request("custom-model", harness="custom-acp", args=["--flag", "值"])
    response = AcpDriver(CUSTOM_ACP_SPEC).complete(resolved, request, {})
    assert response.text == "OK"
    assert captured["args"] == ["--flag", "值"]


def test_insufficient_balance_classified_as_quota_and_falls_back(tmp_path: Path, monkeypatch):
    captured = _patch_acp_turn(monkeypatch)
    resolved = ResolvedCommand(Path("fake-dsh"), ("fake-dsh",))
    _RecordingClient.instances.clear()
    _RecordingClient.prompt_result = {
        "error": {"code": -32603, "message": "Insufficient Balance"},
    }
    _RecordingClient.prompt_text = ""
    with pytest.raises(QuotaExhaustedError) as exc_info:
        AcpDriver(DSH_SPEC).complete(resolved, _acp_request("deepseek-flash"), {})
    assert "订阅额度用尽" in str(exc_info.value)

    # FallbackProvider 按 HarnessChannel 默认 fallback_on_quota=True 切到备用
    dsh = HarnessChannel(name="dsh_deepseek", harness="deepseek-harness", model="deepseek-flash")
    primary = FakeProvider([QuotaExhaustedError("额度用尽", Usage(5, 0))], profile=dsh)
    backup = FakeProvider(["备用正文"], profile=make_profile(name="api_backup", adapter="anthropic", model="claude-backup"))
    result = FallbackProvider(primary, backup).generate_text([TextPart("hi")])
    assert result.output == "备用正文" and result.fallback_used is True
    assert result.fallback_reason == "quota"


def test_non_agy_acp_keeps_warning_prefixed_text(tmp_path: Path, monkeypatch):
    import lecture_analyzer.llm.harness.acp as acp_mod

    captured = _patch_acp_turn(monkeypatch)
    resolved = ResolvedCommand(Path("fake-dsh"), ("fake-dsh",))
    _RecordingClient.instances.clear()
    _RecordingClient.prompt_result = {"result": {"stopReason": "end_turn", "usage": {}}}
    _RecordingClient.prompt_text = "⚠ 这是正文开头"

    response = AcpDriver(DSH_SPEC).complete(resolved, _acp_request("deepseek-flash"), {})
    assert response.text == "⚠ 这是正文开头"


def test_probe_profile_shortens_harness_channel():
    channel = HarnessChannel(
        name="dsh", harness="deepseek-harness", model="deepseek-flash",
        timeout_s=600.0, max_retries=3, stream_idle_override=300.0,
    )
    probe = _probe_profile(channel)
    assert isinstance(probe, HarnessChannel)
    assert probe.fallback_profile is None
    assert probe.timeout_s <= 60
    assert probe.max_retries == 0
    assert probe.stream_idle_override is not None and probe.stream_idle_override <= 60


# ---------- 4. 运行态清理 ----------


def test_reset_channel_local_cleans_only_that_channel(tmp_path: Path, monkeypatch):
    from lecture_analyzer.apphome import harness_cache_root
    from lecture_analyzer.llm.harness import cleanup

    data_dir = tmp_path / "data"
    store = SessionStore(harness_cache_root(data_dir))
    sid_a = str(uuid.uuid4())
    sid_b = str(uuid.uuid4())
    store.put(1, "qa:1", {"course_id": 1, "purpose": "qa:1", "profile_name": "chan_a",
                          "harness_kind": "claude-code", "native_session_id": sid_a})
    store.put(2, "qa:1", {"course_id": 2, "purpose": "qa:1", "profile_name": "chan_b",
                          "harness_kind": "antigravity", "native_session_id": sid_b})

    cleaned: list[tuple[Any, str]] = []
    monkeypatch.setattr(cleanup, "clean_native_session", lambda kind, sid: cleaned.append((kind, sid)))
    assert broker._reset_channel_local(data_dir, "chan_a") == (1, 0)
    assert cleaned == [("claude-code", sid_a)]
    assert store.get(1, "qa:1") is None
    assert store.get(2, "qa:1") is not None


def test_pool_reset_channel_cancels_and_closes_sessions(tmp_path: Path, monkeypatch):
    from lecture_analyzer.llm.harness import cleanup

    store = SessionStore(tmp_path)
    pool = HarnessPool(store)
    events: list[tuple[str, str]] = []

    class FakeSession:
        def __init__(self, name: str) -> None:
            self._profile = SimpleNamespace(name=name)

        def cancel(self) -> None:
            events.append(("cancel", self._profile.name))

        def force_close(self) -> None:
            events.append(("force_close", self._profile.name))

        def close(self) -> None:
            events.append(("close", self._profile.name))

    session_a = FakeSession("chan_a")
    session_b = FakeSession("chan_b")
    key_a = (1, "qa:1", "claude-code", "chan_a", "opus", "")
    key_b = (2, "qa:1", "claude-code", "chan_b", "opus", "")
    pool._sessions[key_a] = session_a
    pool._sessions[key_b] = session_b
    pool._busy.add(key_a)
    pool._busy.add(key_b)
    pool._inflight_sessions["r1"] = session_a
    pool._inflight_sessions["r2"] = session_b
    pool._scope_requests[(1, "qa:1")] = {"r1"}
    pool._scope_requests[(2, "qa:1")] = {"r2"}

    sid = str(uuid.uuid4())
    store.put(1, "qa:1", {"course_id": 1, "purpose": "qa:1", "profile_name": "chan_a",
                          "harness_kind": "claude-code", "native_session_id": sid})
    store.put(2, "qa:1", {"course_id": 2, "purpose": "qa:1", "profile_name": "chan_b",
                          "harness_kind": "antigravity", "native_session_id": sid})
    monkeypatch.setattr(cleanup, "clean_native_session", lambda kind, sid: None)

    assert pool.reset_channel("chan_a") == (1, 0)
    assert {"cancel", "force_close", "close"} <= {event for event, name in events if name == "chan_a"}
    assert not any(name == "chan_b" for _, name in events)
    assert store.get(1, "qa:1") is None and store.get(2, "qa:1") is not None
    assert key_a not in pool._sessions and key_b in pool._sessions
    assert pool._scope_epoch[(1, "qa:1")] == 1  # 被摘除作用域的纪元已推进，防僵尸映射回写


def test_runtime_fingerprint_fields_and_exclusions(monkeypatch):
    """C-12/D9：运行时指纹含影响会话语义的字段，不含调度字段/视觉音频/超时；env 不泄原值。"""
    from types import SimpleNamespace

    from lecture_analyzer.llm.base import HarnessChannel

    profile = HarnessChannel(
        name="c", harness="claude-code", model="opus", command="C:/x/claude.exe",
        args=["--a"], env={"A": "1", "B": "secret-value"}, structured="native",
        supports_effort=True, max_context=1000, max_output=100, tokens_per_char=1.2,
        workspace_access=True, isolate_user_config=True, ignore_user_config=True,
        session_mode="persistent", extract_session="lecture",
    )
    resolved = "C:/x/claude.exe"
    fp = profile.runtime_fingerprint(resolved)
    assert len(fp) == 64 and "secret-value" not in fp
    # 生效 structured 相同（claude-code 的 native 与 json_schema 同效）→ 指纹不变
    assert profile.model_copy(update={"structured": "json_schema"}).runtime_fingerprint(resolved) == fp
    # 调度字段、超时、视觉/音频开关不进指纹
    for update in ({"max_concurrency": 9}, {"timeout_s": 1.0}, {"pool_max_processes": 9},
                   {"idle_timeout_s": 1.0}, {"cleanup_conversation": False}, {"fallback": "x"},
                   {"fallback_on_quota": False}, {"vision": False}, {"audio": True},
                   {"max_retries": 3}, {"stream_idle_override": 9.0}):
        assert profile.model_copy(update=update).runtime_fingerprint(resolved) == fp, update
    # 影响常驻进程/原生会话语义的字段都改变指纹
    for update in ({"model": "sonnet"}, {"harness": "codex"}, {"args": ["--b"]},
                   {"env": {"A": "2", "B": "secret-value"}},
                   {"env": {"A": "1", "B": "secret-value", "C": "3"}},
                   {"workspace_access": False}, {"isolate_user_config": False},
                   {"ignore_user_config": False}, {"session_mode": "stateless"},
                   {"structured": "prompt"}, {"max_context": 2000}, {"max_output": 200},
                   {"tokens_per_char": 1.5}, {"supports_effort": False}, {"extract_session": "course"}):
        assert profile.model_copy(update=update).runtime_fingerprint(resolved) != fp, update
    # 解析后的命令路径从参数传入时生效；不传时取 harness_resolved()
    assert profile.runtime_fingerprint("C:/other/claude.exe") != fp
    monkeypatch.setattr(HarnessChannel, "harness_resolved", lambda self: SimpleNamespace(executable=resolved))
    assert profile.runtime_fingerprint() == fp
    monkeypatch.setattr(
        HarnessChannel, "harness_resolved", lambda self: SimpleNamespace(executable="C:/other/claude.exe")
    )
    assert profile.runtime_fingerprint() != fp

def test_legacy_harness_options_env_and_concurrency_still_load(tmp_path: Path):
    """C-2：旧 [models.x] adapter=harness 的 options 含 env、max_concurrency 时照常提升为 HarnessChannel。"""
    cfg = load_config(_write_config(tmp_path, """
[models.legacy_local]
adapter = "harness"
model = "opus"
structured = "native"
supports_effort = true

[models.legacy_local.options]
harness = "claude-code"
session_mode = "stateless"
workspace_access = false
env = { LEC_FLAG = "1" }
max_concurrency = 5
max_retries = 2
"""))
    channel = cfg.channel("legacy_local")
    assert channel.harness_kind == "claude-code"
    assert channel.session_mode == "stateless" and channel.workspace_access is False
    assert channel.env == {"LEC_FLAG": "1"} and channel.max_concurrency == 5 and channel.max_retries == 2
    assert "legacy_local" in cfg.legacy_harness_models and "legacy_local" not in cfg.models
    assert not [issue for issue in cfg.issues() if issue.level == "profile_unusable" and "legacy_local" in issue.message]
