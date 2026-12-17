import os
from pathlib import Path

import pytest

from lecture_analyzer.config import ConfigError, find_config_path, load_config

from .conftest import make_profile


def test_example_config_loads(example_config: Path):
    cfg = load_config(example_config)
    assert set(cfg.models) >= {"claude", "gemini", "gpt", "deepseek", "qwen", "kimi", "glm"}
    claude = cfg.profile("claude")
    assert claude.model == "claude-opus-5-5" and claude.vision and claude.structured == "native"
    assert claude.options["refusal_fallback"] is True
    assert cfg.profile("gpt").options["max_tokens_param"] == "max_completion_tokens"
    assert cfg.data_dir == (example_config.parent / "data").resolve()
    assert cfg.effort_for_step("report") == "high"


def test_check_reports_unconfigured_step_model(example_config: Path):
    problems = load_config(example_config).check()
    assert any("page_digest" in p and "gemini" in p for p in problems)


def test_profile_for_step_enforces_capabilities(example_config: Path):
    cfg = load_config(example_config)
    assert cfg.profile_for_step("page_digest", override="claude").name == "claude"
    with pytest.raises(ConfigError, match="vision"):
        cfg.profile_for_step("page_digest", override="deepseek")
    with pytest.raises(ConfigError, match="没有名为"):
        cfg.profile_for_step("extract", override="不存在")


def test_missing_config_raises(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LEC_CONFIG", raising=False)
    with pytest.raises(ConfigError, match="config.example.toml"):
        find_config_path()


def _write_config(tmp_path: Path, text: str, name: str = "config.toml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


TWO_MODELS = """
[models.claude]
adapter = "anthropic"
model = "claude-x"

[models.claude.options]
fallback = "gpt"

[models.gpt]
adapter = "openai_compat"
model = "gpt-x"
"""


def test_fallback_profile_is_resolved(tmp_path: Path):
    """档案写了 options.fallback 时，解析成档案对象交给 FallbackProvider（拒答自动轮换）。"""
    cfg = load_config(_write_config(tmp_path, TWO_MODELS))
    claude = cfg.profile("claude")
    assert claude.fallback_profile is not None and claude.fallback_profile.name == "gpt"
    assert cfg.profile("gpt").fallback_profile is None
    assert cfg.check() == [] or not any("备用模型" in p for p in cfg.check())


def test_fallback_to_unknown_profile_is_ignored(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, """
[models.claude]
adapter = "anthropic"
model = "claude-x"

[models.claude.options]
fallback = "不存在"
"""))
    assert cfg.profile("claude").fallback_profile is None
    assert any("备用模型「不存在」不存在" in p for p in cfg.check())


def test_fallback_to_unconfigured_profile_is_ignored(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, """
[models.claude]
adapter = "anthropic"
model = "claude-x"

[models.claude.options]
fallback = "gpt"

[models.gpt]
adapter = "openai_compat"
model = ""
"""))
    assert cfg.profile("claude").fallback_profile is None
    assert any("还没有填写 model" in p and "备用模型" in p for p in cfg.check())


def test_fallback_cycle_stops(tmp_path: Path):
    """两个档案互相指向对方时不能无限递归。"""
    cfg = load_config(_write_config(tmp_path, """
[models.a]
adapter = "openai_compat"
model = "a"

[models.a.options]
fallback = "b"

[models.b]
adapter = "openai_compat"
model = "b"

[models.b.options]
fallback = "a"
"""))
    chain = 0
    profile = cfg.profile("a")
    while profile.fallback_profile is not None:
        chain += 1
        profile = profile.fallback_profile
        assert chain <= 3
    assert chain == 1



def test_config_found_via_env(example_config: Path, monkeypatch, tmp_path: Path):
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.chdir(other)
    monkeypatch.setenv("LEC_CONFIG", str(example_config))
    assert find_config_path() == example_config.resolve()


def test_invalid_profile_reported(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text('[models.bad]\nadapter = "nope"\nmodel = "x"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="有误"):
        load_config(path)


def test_dotenv_values_take_precedence_but_blanks_do_not_clobber(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LEC_TEST_BASE", "https://api.anthropic.com")  # 例如运行环境里已有的官方地址
    monkeypatch.setenv("LEC_TEST_KEEP", "existing-value")
    (tmp_path / ".env").write_text(
        "LEC_TEST_BASE=https://relay.example/\nLEC_TEST_KEEP=\n# 注释行\n", encoding="utf-8"
    )
    path = tmp_path / "config.toml"
    path.write_text(
        '[models.m]\nadapter = "anthropic"\nmodel = "x"\nbase_url_env = "LEC_TEST_BASE"\n', encoding="utf-8"
    )
    cfg = load_config(path)
    assert cfg.profile("m").resolved_base_url() == "https://relay.example/"
    assert os.environ["LEC_TEST_KEEP"] == "existing-value"


def test_model_from_env_overrides_config(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("LEC_TEST_MODEL", raising=False)
    monkeypatch.delenv("LEC_TEST_EMPTY_MODEL", raising=False)
    (tmp_path / ".env").write_text("LEC_TEST_MODEL=relay-model-x\nLEC_TEST_EMPTY_MODEL=\n", encoding="utf-8")
    path = tmp_path / "config.toml"
    path.write_text(
        '[models.a]\nadapter = "anthropic"\nmodel = "default-a"\nmodel_env = "LEC_TEST_MODEL"\n'
        '[models.b]\nadapter = "gemini"\nmodel = "default-b"\nmodel_env = "LEC_TEST_EMPTY_MODEL"\n',
        encoding="utf-8",
    )
    try:
        cfg = load_config(path)
        assert cfg.profile("a").model == "relay-model-x"  # .env 填了型号：覆盖
        # C-11/D17：.env 里显式留空按「明确清空」处理，不回落 config.toml 里的旧值
        assert cfg.profile("b").model == ""
        # 变量从 .env 里删掉（未设置）时才回落到 config.toml
        (tmp_path / ".env").write_text("LEC_TEST_MODEL=relay-model-x\n", encoding="utf-8")
        assert load_config(path).profile("b").model == "default-b"
    finally:
        os.environ.pop("LEC_TEST_MODEL", None)
        os.environ.pop("LEC_TEST_EMPTY_MODEL", None)


def test_dotenv_next_to_config_is_loaded(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("LEC_TEST_DOTENV_KEY", raising=False)
    (tmp_path / ".env").write_text("LEC_TEST_DOTENV_KEY=secret-value\n", encoding="utf-8")
    path = tmp_path / "config.toml"
    path.write_text(
        '[models.m]\nadapter = "openai_compat"\nmodel = "x"\napi_key_env = "LEC_TEST_DOTENV_KEY"\n',
        encoding="utf-8",
    )
    try:
        assert load_config(path).profile("m").api_key() == "secret-value"
    finally:
        os.environ.pop("LEC_TEST_DOTENV_KEY", None)


# ---------- 阶段二 C-10 / C-11：.env 热重载、字段来源、三态清空 ----------

def test_env_file_reload_restores_original_and_pops_missing(tmp_path: Path, monkeypatch):
    from lecture_analyzer.config import load_env_file

    monkeypatch.delenv("LEC_RELOAD_A", raising=False)
    monkeypatch.setenv("LEC_RELOAD_B", "orig-b")
    env = tmp_path / ".env"
    env.write_text("LEC_RELOAD_A=1\nLEC_RELOAD_B=2\n", encoding="utf-8")
    try:
        load_env_file(env)
        assert os.environ["LEC_RELOAD_A"] == "1" and os.environ["LEC_RELOAD_B"] == "2"
        env.write_text("LEC_RELOAD_A=\n", encoding="utf-8")  # A 置空、B 删除
        load_env_file(env)
        assert "LEC_RELOAD_A" not in os.environ  # 原值 None → pop
        assert os.environ["LEC_RELOAD_B"] == "orig-b"  # 恢复原值
    finally:
        os.environ.pop("LEC_RELOAD_A", None)
        os.environ.pop("LEC_RELOAD_B", None)


def test_env_root_switch_revokes_previous_root_and_restores_on_switch_back(tmp_path: Path, monkeypatch):
    """评审修复 2：A→B→A 切换，B 没有同名变量时，A 注入的值在 B 加载后必须从环境里撤销。"""
    from lecture_analyzer.config import load_env_file

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    env_a, env_b = root_a / ".env", root_b / ".env"
    monkeypatch.delenv("LEC_ROOT_KEY", raising=False)
    env_a.write_text("LEC_ROOT_KEY=from-a\n", encoding="utf-8")
    env_b.write_text("OTHER_KEY=1\n", encoding="utf-8")
    try:
        load_env_file(env_a)
        assert os.environ["LEC_ROOT_KEY"] == "from-a"
        load_env_file(env_b)
        assert "LEC_ROOT_KEY" not in os.environ  # B 没有同名变量：A 的值已撤销
        load_env_file(env_a)
        assert os.environ["LEC_ROOT_KEY"] == "from-a"
        # B 也有同名变量时，环境里只保留当前根的值；清空 B 后不会恢复成 A 的值
        env_b.write_text("LEC_ROOT_KEY=from-b\n", encoding="utf-8")
        load_env_file(env_b)
        assert os.environ["LEC_ROOT_KEY"] == "from-b"
        env_b.write_text("", encoding="utf-8")
        load_env_file(env_b)
        assert "LEC_ROOT_KEY" not in os.environ
    finally:
        os.environ.pop("LEC_ROOT_KEY", None)


def test_env_root_switch_revokes_to_system_original_value(tmp_path: Path, monkeypatch):
    """评审修复 2：系统原本有值时，A 注入覆盖它；切到 B 撤销 A 的注入后恢复系统原值。"""
    from lecture_analyzer.config import load_env_file

    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    env_a, env_b = root_a / ".env", root_b / ".env"
    monkeypatch.setenv("LEC_SWITCH_SYS", "system-orig")
    env_a.write_text("LEC_SWITCH_SYS=from-a\n", encoding="utf-8")
    env_b.write_text("OTHER_KEY=1\n", encoding="utf-8")
    try:
        load_env_file(env_a)
        assert os.environ["LEC_SWITCH_SYS"] == "from-a"
        load_env_file(env_b)
        assert os.environ["LEC_SWITCH_SYS"] == "system-orig"  # 恢复系统原值
        load_env_file(env_a)
        assert os.environ["LEC_SWITCH_SYS"] == "from-a"
        load_env_file(env_b)
        assert os.environ["LEC_SWITCH_SYS"] == "system-orig"
    finally:
        os.environ.pop("LEC_SWITCH_SYS", None)


def test_env_reload_leaves_value_changed_elsewhere_alone(tmp_path: Path, monkeypatch):
    from lecture_analyzer.config import load_env_file

    monkeypatch.delenv("LEC_MANUAL_KEY", raising=False)
    env = tmp_path / ".env"
    env.write_text("LEC_MANUAL_KEY=from-dotenv\n", encoding="utf-8")
    try:
        load_env_file(env)
        os.environ["LEC_MANUAL_KEY"] = "changed-outside"
        env.write_text("", encoding="utf-8")
        load_env_file(env)
        assert os.environ["LEC_MANUAL_KEY"] == "changed-outside"  # 已被别处改过：不擅自恢复原值
    finally:
        os.environ.pop("LEC_MANUAL_KEY", None)


def test_sync_cfg_from_disk_detects_dotenv_content_change_same_size_and_mtime(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    from lecture_analyzer.web.app import _cfg_signature, sync_cfg_from_disk

    monkeypatch.delenv("LEC_ENV_SIG_MODEL", raising=False)
    env_file = tmp_path / ".env"
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        '[models.m]\nadapter = "gemini"\nmodel = "toml-model"\nmodel_env = "LEC_ENV_SIG_MODEL"\n',
        encoding="utf-8",
    )
    env_file.write_text("LEC_ENV_SIG_MODEL=model-a\n", encoding="utf-8")
    try:
        cfg = load_config(cfg_path)
        assert cfg.profile("m").model == "model-a"
        app = SimpleNamespace(state=SimpleNamespace(cfg=cfg, cfg_signature=_cfg_signature(cfg)))
        before = env_file.stat()
        old_sig = _cfg_signature(cfg)
        env_file.write_text("LEC_ENV_SIG_MODEL=model-b\n", encoding="utf-8")  # 同尺寸，内容不同
        os.utime(env_file, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = env_file.stat()
        assert after.st_size == before.st_size and after.st_mtime_ns == before.st_mtime_ns
        assert _cfg_signature(cfg) != old_sig
        reloaded = sync_cfg_from_disk(app)
        assert reloaded.profile("m").model == "model-b"
        assert app.state.cfg.profile("m").model == "model-b"
    finally:
        os.environ.pop("LEC_ENV_SIG_MODEL", None)


def test_field_sources_report_credential_dotenv_system_sdk_toml_default(
    tmp_path: Path, monkeypatch, memory_keyring
):
    from lecture_analyzer.config import field_sources, load_env_file
    from lecture_analyzer.credentials import set_secret

    env_file = tmp_path / ".env"
    monkeypatch.delenv("LEC_FS_MODEL", raising=False)
    monkeypatch.delenv("LEC_FS_URL", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.delenv("GOOGLE_GEMINI_BASE_URL", raising=False)
    try:
        env_file.write_text("LEC_FS_MODEL=dotenv-model\n", encoding="utf-8")
        load_env_file(env_file)
        monkeypatch.setenv("LEC_FS_URL", "https://sys.example/v1")
        set_secret("LEC_FS_KEY", "secret")
        profile = make_profile(
            name="p", adapter="anthropic", model="toml-model", model_env="LEC_FS_MODEL",
            base_url="https://toml.example", base_url_env="LEC_FS_URL", api_key_env="LEC_FS_KEY",
        )
        sources = field_sources(profile, env_file)
        assert (sources["model"].kind, sources["model"].var) == ("dotenv", "LEC_FS_MODEL")
        assert (sources["base_url"].kind, sources["base_url"].var) == ("system_env", "LEC_FS_URL")
        assert (sources["api_key"].kind, sources["api_key"].var) == ("credential", "LEC_FS_KEY")

        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://sdk.example")
        profile2 = make_profile(name="p2", adapter="anthropic", model="toml-model", api_key_env="LEC_FS_MISSING")
        sources2 = field_sources(profile2, env_file)
        assert sources2["model"].kind == "toml"
        assert (sources2["base_url"].kind, sources2["base_url"].var) == ("sdk_env", "ANTHROPIC_BASE_URL")
        assert sources2["api_key"].kind == "unset"

        monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
        profile3 = make_profile(name="p3", adapter="anthropic", model="m")
        assert field_sources(profile3, env_file)["base_url"].kind == "default"
        profile4 = make_profile(name="p4", adapter="openai_compat", model="m",
                                base_url="http://127.0.0.1:11434/v1")
        local = field_sources(profile4, env_file)["api_key"]
        assert local.kind == "local_free" and local.label == "不需要密钥"
    finally:
        os.environ.pop("LEC_FS_MODEL", None)


def test_profile_model_env_clear_removes_toml_old_value_and_stays_empty(tmp_path: Path, monkeypatch):
    from lecture_analyzer import config_edit

    monkeypatch.delenv("LEC_CLEAR_MODEL", raising=False)
    (tmp_path / ".env").write_text("LEC_CLEAR_MODEL=env-model\n", encoding="utf-8")
    path = tmp_path / "config.toml"
    path.write_text(
        '[models.m]\nadapter = "anthropic"\nmodel = "old-model"\nmodel_env = "LEC_CLEAR_MODEL"\n',
        encoding="utf-8",
    )
    try:
        cfg = load_config(path)
        assert cfg.profile("m").model == "env-model"
        updated = config_edit.set_profile(cfg, "m", "", "")
        assert updated.profile("m").model == ""
        assert "old-model" not in path.read_text(encoding="utf-8")  # TOML 里的旧值已删除
        assert "LEC_CLEAR_MODEL=\n" in (tmp_path / ".env").read_text(encoding="utf-8")
        assert load_config(path).profile("m").model == ""  # 重新加载不会弹回
        # 变量从 .env 删除（未设置）时才回落到 TOML 的值
        path.write_text(
            '[models.m]\nadapter = "anthropic"\nmodel = "toml-model"\nmodel_env = "LEC_CLEAR_MODEL"\n',
            encoding="utf-8",
        )
        (tmp_path / ".env").write_text("", encoding="utf-8")
        assert load_config(path).profile("m").model == "toml-model"
    finally:
        os.environ.pop("LEC_CLEAR_MODEL", None)


def test_dotenv_empty_base_url_env_does_not_fall_back_to_toml(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("LEC_EMPTY_URL", raising=False)
    path = tmp_path / "config.toml"
    path.write_text(
        '[models.m]\nadapter = "anthropic"\nmodel = "x"\nbase_url = "https://toml.example"\n'
        'base_url_env = "LEC_EMPTY_URL"\n',
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("LEC_EMPTY_URL=\n", encoding="utf-8")
    try:
        assert load_config(path).profile("m").resolved_base_url() is None  # 显式为空按空处理
        (tmp_path / ".env").write_text("", encoding="utf-8")
        assert load_config(path).profile("m").resolved_base_url() == "https://toml.example"  # 未设置才回落
    finally:
        os.environ.pop("LEC_EMPTY_URL", None)
