"""C-9 探测结果缓存离线测试：指纹失效、加盐 HMAC、脱敏、盐丢失与能力判定。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lecture_analyzer import config_edit
from lecture_analyzer.config import load_config
from lecture_analyzer.llm import probe_cache
from lecture_analyzer.llm.base import HarnessChannel
from lecture_analyzer.llm.harness.discovery import ResolvedCommand


def _write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text('[paths]\ndata_dir = "data"\n' + text, encoding="utf-8")
    return path


def _record(png_seq: str = "RGB") -> dict:
    return {"key": "vision", "label": "看图", "status": "ok", "detail": "支持"}


def test_probe_cache_key_uses_ref_for_target_and_roundtrips(tmp_path: Path):
    path = _write_config(tmp_path, """
[models.p]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "LEC_PROBE_KEY"

[harnesses.h]
harness = "codex"
model = "m"
""")
    cfg = load_config(path)
    target = cfg.profile("p")
    record = probe_cache.write_ping(cfg, target, True, "0.2s，输入 1 / 输出 1 token")
    assert record["ping"]["status"] == "ok"
    loaded, stale = probe_cache.read(cfg, target)
    assert loaded is not None and stale is False and loaded["fingerprint"] == record["fingerprint"]
    raw = json.loads(probe_cache.cache_path(cfg.data_dir).read_text(encoding="utf-8"))
    assert set(raw) == {"p"}  # API 档案用裸名

    channel = cfg.channel("h")
    probe_cache.write_ping(cfg, channel, False, "未登录")
    loaded_h, stale_h = probe_cache.read(cfg, channel)
    assert loaded_h["ping"]["status"] == "failed" and stale_h is False
    raw = json.loads(probe_cache.cache_path(cfg.data_dir).read_text(encoding="utf-8"))
    assert "harness:h" in raw


def test_fingerprint_invalidates_on_model_url_and_key_but_not_missing_read(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LEC_PROBE_ADDR", "https://a.example/v1")
    monkeypatch.setenv("LEC_PROBE_KEY", "secret-one-123")
    path = _write_config(tmp_path, """
[models.p]
adapter = "openai_compat"
model = "m1"
base_url_env = "LEC_PROBE_ADDR"
api_key_env = "LEC_PROBE_KEY"
""")
    cfg = load_config(path)
    probe_cache.write_ping(cfg, cfg.profile("p"), True, "ok")
    assert probe_cache.read(cfg, cfg.profile("p"))[1] is False

    # 没写记录时返回 (None, False)
    assert probe_cache.read(cfg, "missing") == (None, False)

    # .env/环境地址变化 → 指纹失效
    monkeypatch.setenv("LEC_PROBE_ADDR", "https://b.example/v1")
    assert probe_cache.read(cfg, cfg.profile("p"))[1] is True
    monkeypatch.setenv("LEC_PROBE_ADDR", "https://a.example/v1")

    # 密钥值变化 → 加盐 HMAC 指纹失效
    monkeypatch.setenv("LEC_PROBE_KEY", "secret-two-456")
    assert probe_cache.read(cfg, cfg.profile("p"))[1] is True
    monkeypatch.setenv("LEC_PROBE_KEY", "secret-one-123")
    assert probe_cache.read(cfg, cfg.profile("p"))[1] is False

    # 型号变化 → 指纹失效
    updated = config_edit.set_profile(cfg, "p", "m2", "")
    assert probe_cache.read(updated, updated.profile("p"))[1] is True


def test_probe_version_change_invalidates_and_salt_loss_clears_cache(tmp_path: Path, monkeypatch):
    path = _write_config(tmp_path, """
[models.p]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "LEC_PROBE_KEY"
""")
    cfg = load_config(path)
    probe_cache.write_ping(cfg, cfg.profile("p"), True, "ok")
    assert probe_cache.read(cfg, cfg.profile("p"))[1] is False

    monkeypatch.setattr(probe_cache, "PROBE_VERSION", 999)
    record, stale = probe_cache.read(cfg, cfg.profile("p"))
    assert record is not None and stale is True
    monkeypatch.setattr(probe_cache, "PROBE_VERSION", 1)

    # 删除盐：重新生成并清空整份缓存
    probe_cache.salt_path(cfg.data_dir).unlink()
    assert probe_cache.read(cfg, cfg.profile("p")) == (None, False)
    assert not probe_cache.cache_path(cfg.data_dir).exists()
    assert probe_cache.salt_path(cfg.data_dir).is_file()


def test_detail_redacts_secret_and_hmac_not_plaintext(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LEC_PROBE_KEY", "super-secret-token-xyz")
    path = _write_config(tmp_path, """
[models.p]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "LEC_PROBE_KEY"
""")
    cfg = load_config(path)
    probe_cache.write_ping(
        cfg, cfg.profile("p"), False,
        "401 密钥 super-secret-token-xyz 被拒（https://relay.example/v1）",
    )
    text = probe_cache.cache_path(cfg.data_dir).read_text(encoding="utf-8")
    assert "super-secret-token-xyz" not in text
    record, stale = probe_cache.read(cfg, cfg.profile("p"))
    assert stale is False and "***" in record["ping"]["detail"]
    # 指纹是加盐 HMAC 摘要，文件中不含裸密钥，也不含未加盐 sha256
    import hashlib

    raw_sha = hashlib.sha256(b"super-secret-token-xyz").hexdigest()
    assert raw_sha not in text
    assert record["fingerprint"] not in (raw_sha, raw_sha[:16])


def test_detail_redacts_request_time_secret_even_after_key_changes(tmp_path: Path, monkeypatch):
    """脱敏覆盖本次请求使用的旧密钥值，而不只看写入时当前密钥。"""
    monkeypatch.setenv("LEC_PROBE_KEY", "new-current-secret")
    path = _write_config(tmp_path, """
[models.p]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "LEC_PROBE_KEY"
""")
    cfg = load_config(path)
    old_secret = "old-request-secret"
    probe_cache.write_ping(
        cfg, cfg.profile("p"), False, f"401 旧密钥 {old_secret} 被拒",
        redact_secrets=[old_secret],
    )
    text = probe_cache.cache_path(cfg.data_dir).read_text(encoding="utf-8")
    assert old_secret not in text and "new-current-secret" not in text


def test_snapshot_binds_request_key_and_write_rechecks_expected_fingerprint(
    tmp_path: Path, monkeypatch
):
    """C-9：快照把实际请求密钥、指纹、脱敏值绑定；写入前在锁内核对预期指纹。"""
    monkeypatch.setenv("LEC_PROBE_KEY", "key-A")
    path = _write_config(tmp_path, """
[models.p]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "LEC_PROBE_KEY"
""")
    cfg = load_config(path)
    target = cfg.profile("p")
    snap = probe_cache.snapshot(cfg, target)
    assert snap.request_target.api_key() == "key-A"
    assert snap.secrets == ("key-A",)
    assert snap.key == "p"

    # 请求期间密钥变为 B：适配器持有的快照副本仍用 A，当前配置指纹变 B
    monkeypatch.setenv("LEC_PROBE_KEY", "key-B")
    assert target.api_key() == "key-B"
    assert snap.request_target.api_key() == "key-A"
    assert probe_cache.fingerprint(cfg, target, data_dir=snap.data_dir) != snap.fingerprint
    assert probe_cache.write_ping(
        cfg, target, True, "ok", data_dir=snap.data_dir, redact_secrets=snap.secrets,
        expected_fingerprint=snap.fingerprint,
    ) is None
    assert probe_cache.read(cfg, target) == (None, False)

    # A→B→A：当前指纹回到快照，允许写入；旧快照密钥 A 仍被脱敏
    monkeypatch.setenv("LEC_PROBE_KEY", "key-A")
    record = probe_cache.write_ping(
        cfg, target, False, "401 key-A 被拒",
        data_dir=snap.data_dir, redact_secrets=snap.secrets,
        expected_fingerprint=snap.fingerprint,
    )
    assert record is not None and record["fingerprint"] == snap.fingerprint
    text = probe_cache.cache_path(cfg.data_dir).read_text(encoding="utf-8")
    assert "key-A" not in text and "***" in text
    assert probe_cache.read(cfg, target)[1] is False


def test_snapshot_binds_base_url_env_with_key_and_revalidates_aba(
    tmp_path: Path, monkeypatch
):
    """C-9：base_url_env 与密钥一并冻结进快照；同时变化或 A→B→A 时指纹/客户端一致。"""
    monkeypatch.setenv("LEC_SNAP_ADDR", "https://a.example/v1")
    monkeypatch.setenv("LEC_SNAP_KEY", "key-A")
    path = _write_config(tmp_path, """
[models.p]
adapter = "openai_compat"
model = "m"
base_url_env = "LEC_SNAP_ADDR"
api_key_env = "LEC_SNAP_KEY"
""")
    cfg = load_config(path)
    target = cfg.profile("p")
    snap = probe_cache.snapshot(cfg, target)
    assert snap.request_url == "https://a.example/v1"
    assert snap.request_target.resolved_base_url() == "https://a.example/v1"
    assert snap.request_target.api_key() == "key-A"
    assert probe_cache.fingerprint(cfg, target) == snap.fingerprint

    # 地址与密钥同时切到 B：快照副本仍固定 A；当前配置指纹失效
    monkeypatch.setenv("LEC_SNAP_ADDR", "https://b.example/v1")
    monkeypatch.setenv("LEC_SNAP_KEY", "key-B")
    assert target.request_url() == "https://b.example/v1"
    assert snap.request_target.resolved_base_url() == "https://a.example/v1"
    assert snap.request_target.api_key() == "key-A"
    assert probe_cache.fingerprint(cfg, target) != snap.fingerprint
    assert probe_cache.write_ping(
        cfg, target, True, "ok", data_dir=snap.data_dir,
        expected_fingerprint=snap.fingerprint,
    ) is None

    # A→B→A：当前配置回到快照，预期指纹重新匹配
    monkeypatch.setenv("LEC_SNAP_ADDR", "https://a.example/v1")
    monkeypatch.setenv("LEC_SNAP_KEY", "key-A")
    assert probe_cache.fingerprint(cfg, target) == snap.fingerprint


@pytest.mark.parametrize(
    ("adapter", "env_name", "url_a", "url_b"),
    [
        ("openai_compat", "OPENAI_BASE_URL", "https://a.example/v1", "https://b.example/v1"),
        ("anthropic", "ANTHROPIC_BASE_URL", "https://a.example/", "https://b.example/"),
        ("gemini", "GOOGLE_GEMINI_BASE_URL", "https://a.example/", "https://b.example/"),
    ],
)
def test_snapshot_freezes_sdk_base_url_for_actual_adapter_constructor(
    tmp_path: Path, monkeypatch, adapter: str, env_name: str, url_a: str, url_b: str
):
    """C-9：SDK 地址环境变量 + 密钥同时变化时，实际适配器构造参数仍用快照 A。"""
    monkeypatch.setenv(env_name, url_a)
    monkeypatch.setenv("LEC_SNAP_KEY", "key-A")
    path = _write_config(tmp_path, f"""
[models.p]
adapter = "{adapter}"
model = "m"
api_key_env = "LEC_SNAP_KEY"
""")
    cfg = load_config(path)
    target = cfg.profile("p")
    snap = probe_cache.snapshot(cfg, target)
    assert snap.request_target.resolved_base_url() == url_a

    # 请求期间同时切到 B；适配器必须用快照里的 A 地址和 A 密钥构造
    monkeypatch.setenv(env_name, url_b)
    monkeypatch.setenv("LEC_SNAP_KEY", "key-B")
    from lecture_analyzer.llm.probe import _probe_profile

    direct = _probe_profile(snap.request_target)
    if adapter == "openai_compat":
        from lecture_analyzer.llm.openai_compat import OpenAICompatProvider
        captured: dict = {}

        def fake_openai(**kwargs):
            captured.update(kwargs)
            return object()

        monkeypatch.setattr("lecture_analyzer.llm.openai_compat.openai.OpenAI", fake_openai)
        OpenAICompatProvider(direct)
        assert captured["api_key"] == "key-A"
        assert str(captured["base_url"]).rstrip("/") == url_a.rstrip("/")
    elif adapter == "anthropic":
        from lecture_analyzer.llm.anthropic_adapter import AnthropicProvider
        captured = {}

        def fake_anthropic(**kwargs):
            captured.update(kwargs)
            return object()

        monkeypatch.setattr("lecture_analyzer.llm.anthropic_adapter.anthropic.Anthropic", fake_anthropic)
        AnthropicProvider(direct)
        assert captured["api_key"] == "key-A"
        assert str(captured["base_url"]).rstrip("/") == url_a.rstrip("/")
    else:
        from lecture_analyzer.llm.gemini_adapter import GeminiProvider
        captured = {}

        def fake_genai_client(**kwargs):
            captured.update(kwargs)
            return object()

        monkeypatch.setattr("lecture_analyzer.llm.gemini_adapter.genai.Client", fake_genai_client)
        GeminiProvider(direct)
        assert captured["api_key"] == "key-A"
        assert str(captured["http_options"].base_url).rstrip("/") == url_a.rstrip("/")

    # A→B→A：地址与密钥恢复 A 后当前指纹重新等于快照
    monkeypatch.setenv(env_name, url_a)
    monkeypatch.setenv("LEC_SNAP_KEY", "key-A")
    assert probe_cache.fingerprint(cfg, target) == snap.fingerprint


def test_capability_verified_requires_at_least_one_ok_and_no_failures():
    assert probe_cache.capability_verified(None) is False
    assert probe_cache.capability_verified({"caps": {}}) is False
    assert probe_cache.capability_verified({"caps": {
        "vision": {"status": "skipped"}, "audio": {"status": "skipped"},
        "structured": {"status": "skipped"},
    }}) is False
    assert probe_cache.capability_verified({"caps": {
        "vision": {"status": "ok"}, "audio": {"status": "skipped"},
        "structured": {"status": "ok"},
    }}) is True
    assert probe_cache.capability_verified({"caps": {
        "vision": {"status": "ok"}, "audio": {"status": "failed"},
    }}) is False
    assert probe_cache.capability_failed({"caps": {
        "vision": {"status": "ok"}, "audio": {"status": "failed"},
    }}) == ["audio"]


def test_harness_fingerprint_ignores_cli_mtime_size_and_version(tmp_path: Path, monkeypatch):
    exe = tmp_path / "codex.exe"
    exe.write_bytes(b"v1")
    resolved = ResolvedCommand(exe, (str(exe),))
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness.discovery.resolve_harness_command",
        lambda kind, explicit="": resolved,
    )
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness.discovery.probe_harness_version", lambda resolved: "codex 1.0"
    )
    channel = HarnessChannel(name="h", harness="codex", model="m", command=str(exe))
    cfg = load_config(_write_config(tmp_path, ""))
    cfg = cfg.model_copy(update={"harnesses": {"h": channel}})
    probe_cache.write_ping(cfg, channel, True, "ok")
    record, stale = probe_cache.read(cfg, channel)
    assert stale is False and record["cli_version"] == "codex 1.0"

    # touch / 改大小不改变指纹；CLI 版本变化也不让记录失效
    exe.write_bytes(b"v2-longer")
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness.discovery.probe_harness_version", lambda resolved: "codex 2.0"
    )
    record2, stale2 = probe_cache.read(cfg, channel)
    assert stale2 is False and record2["cli_version"] == "codex 1.0"  # read 不运行 --version

    # 解析后的命令路径变化 → 指纹失效
    exe2 = tmp_path / "codex2.exe"
    exe2.write_bytes(b"v1")
    resolved2 = ResolvedCommand(exe2, (str(exe2),))
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness.discovery.resolve_harness_command",
        lambda kind, explicit="": resolved2,
    )
    assert probe_cache.read(cfg, channel)[1] is True
