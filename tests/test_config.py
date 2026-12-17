import os
import shutil
from pathlib import Path

import pytest

from lecture_analyzer.config import ConfigError, fallback_chain, find_config_path, load_config

from .conftest import REPO_ROOT, make_profile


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


def test_invalid_profile_isolated_and_reported(tmp_path: Path):
    """C-3：单个档案校验失败时只隔离这个档案，不让整份配置加载失败（profile_unusable）。"""
    path = tmp_path / "config.toml"
    path.write_text('[models.bad]\nadapter = "nope"\nmodel = "x"\n', encoding="utf-8")
    cfg = load_config(path)
    assert "bad" not in cfg.models
    invalid = [issue for issue in cfg.issues() if issue.code == "config.invalid_profile"]
    assert len(invalid) == 1 and invalid[0].level == "profile_unusable"
    assert invalid[0].target == "bad" and "adapter" in invalid[0].message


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
        assert cfg.profile("b").model == "default-b"  # .env 空值等同于未设置，沿用 config.toml
        # 变量从 .env 里删掉（未设置）时同样回落到 config.toml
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

        # 老式 .env 的空 *_API_KEY= 不覆盖本机免密状态，也不显示成「已清空」。
        monkeypatch.delenv("LEC_FS_EMPTY_KEY", raising=False)
        env_file.write_text("LEC_FS_MODEL=dotenv-model\nLEC_FS_EMPTY_KEY=\n", encoding="utf-8")
        profile5 = make_profile(
            name="p5", adapter="openai_compat", model="m",
            base_url="http://127.0.0.1:11434/v1", api_key_env="LEC_FS_EMPTY_KEY",
        )
        empty_key = field_sources(profile5, env_file)["api_key"]
        assert empty_key.kind == "local_free" and "已清空" not in empty_key.label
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
        # 变量在 .env 里删除或留空都回落到 TOML 的值
        path.write_text(
            '[models.m]\nadapter = "anthropic"\nmodel = "toml-model"\nmodel_env = "LEC_CLEAR_MODEL"\n',
            encoding="utf-8",
        )
        (tmp_path / ".env").write_text("", encoding="utf-8")
        assert load_config(path).profile("m").model == "toml-model"
        (tmp_path / ".env").write_text("LEC_CLEAR_MODEL=\n", encoding="utf-8")
        assert load_config(path).profile("m").model == "toml-model"
    finally:
        os.environ.pop("LEC_CLEAR_MODEL", None)


def test_dotenv_empty_base_url_env_falls_back_to_toml(tmp_path: Path, monkeypatch):
    """老式 .env 里留空的变量等同于未设置，config.toml 的中转地址仍生效。"""
    monkeypatch.delenv("LEC_EMPTY_URL", raising=False)
    path = tmp_path / "config.toml"
    path.write_text(
        '[models.m]\nadapter = "anthropic"\nmodel = "x"\nbase_url = "https://toml.example"\n'
        'base_url_env = "LEC_EMPTY_URL"\n',
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("LEC_EMPTY_URL=\n", encoding="utf-8")
    try:
        assert load_config(path).profile("m").resolved_base_url() == "https://toml.example"
        (tmp_path / ".env").write_text("", encoding="utf-8")
        assert load_config(path).profile("m").resolved_base_url() == "https://toml.example"
    finally:
        os.environ.pop("LEC_EMPTY_URL", None)


def test_example_env_blank_values_keep_example_config(tmp_path: Path, monkeypatch):
    """按 README 直接复制 config.example.toml 与 .env.example：空键不能让示例型号失效。"""
    monkeypatch.delenv("CLAUDE_MODEL", raising=False)
    shutil.copy(REPO_ROOT / "config.example.toml", tmp_path / "config.toml")
    shutil.copy(REPO_ROOT / ".env.example", tmp_path / ".env")
    cfg = load_config(tmp_path / "config.toml")
    assert cfg.profile("claude").model == "claude-opus-5-5"


# ---------- 阶段三 C-3：宽容加载（剥离未知键、拼写建议、单档案隔离） ----------

def test_load_strips_unknown_fields_with_hints_and_isolates_bad_profile(tmp_path: Path):
    path = _write_config(tmp_path, """
[paths]
data_dir = "data"

[models.good]
adapter = "openai_compat"
model = "m"
base_url = "https://good.example/v1"

[models.gemini]
adapter = "openai_compat"
model = "g"
base_url = "https://gemini.example/v1"
max_context = 200000
max_output = 16000
max_ouput = 5

[models.gemini.options]
stream = true
max_token_param = "max_tokens"

[models.bad]
adapter = "openai_compat"
model = "b"
max_output = -1

[harnesses.h]
harness = "codex"
model = "m"
max_concurrncy = 2

[steps]
extrat = "good"
""")
    cfg = load_config(path)  # 不因未知键 / 单个坏档案而整份失败
    assert "bad" not in cfg.models and {"good", "gemini"} <= set(cfg.models)
    # 未知键被剥离，合法字段照常生效（拼错的 max_ouput 不会覆盖 max_output）
    gemini = cfg.profile("gemini")
    assert gemini.max_output == 16000 and gemini.options == {"stream": True}
    assert "max_ouput" not in gemini.model_dump()
    channel = cfg.channel("h")
    assert channel.max_concurrency == 2 and "extra_options" not in type(channel).model_fields
    assert "extrat" not in cfg.steps

    issues = cfg.issues()
    unknown = {issue.field: issue for issue in issues if issue.code == "config.unknown_field"}
    assert set(unknown) == {
        "models.gemini.max_ouput",
        "models.gemini.options.max_token_param",
        "harnesses.h.max_concurrncy",
    }
    assert all(issue.level == "hint" for issue in unknown.values())
    assert "max_output" in unknown["models.gemini.max_ouput"].message
    assert unknown["models.gemini.options.max_token_param"].suggested == "max_tokens_param"
    assert unknown["harnesses.h.max_concurrncy"].suggested == "max_concurrency"
    step_hint = next(issue for issue in issues if issue.code == "config.unknown_step")
    assert step_hint.field == "steps.extrat" and step_hint.suggested == "extract"
    invalid = [issue for issue in issues if issue.code == "config.invalid_profile"]
    assert len(invalid) == 1 and invalid[0].level == "profile_unusable"
    assert invalid[0].target == "bad" and "max_output" in invalid[0].message


def test_load_deprecated_fields_hint_or_ignore(tmp_path: Path):
    """C-3：[report] 旧键静默忽略；[models.x] 顶层 allow_empty_key 给 hint，不自动迁移。"""
    path = _write_config(tmp_path, """
[report]
language = "en"
disagreement_gap = 0.2
top_n = 12

[models.m]
adapter = "openai_compat"
model = "m"
base_url = "https://m.example/v1"
allow_empty_key = true

[models.m.options]
stream = true
""")
    cfg = load_config(path)
    issues = cfg.issues()
    assert not any(issue.field.startswith("report.") for issue in issues)
    deprecated = [issue for issue in issues if issue.code == "config.deprecated_field"]
    assert len(deprecated) == 1 and deprecated[0].level == "hint"
    assert deprecated[0].field == "models.m.allow_empty_key"
    assert "options" in deprecated[0].message
    profile = cfg.profile("m")
    assert profile.options == {"stream": True}  # 没有自动迁移 allow_empty_key
    assert cfg.report.top_n == 12


# ---------- 阶段三 C-4：Issue 三级、数值与跨字段约束 ----------

def _codes(cfg, code: str):
    return [issue for issue in cfg.issues() if issue.code == code]


def test_issue_input_budget_hard_and_small_hint(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, """
[models.big]
adapter = "openai_compat"
model = "m"
max_context = 20000
max_output = 16000

[models.tight]
adapter = "openai_compat"
model = "m"
max_context = 25000
max_output = 16000
"""))
    hard = [i for i in _codes(cfg, "profile.input_budget") if i.target == "big"]
    assert len(hard) == 1 and hard[0].level == "profile_unusable" and hard[0].field == "max_output"
    small = [i for i in _codes(cfg, "profile.input_budget_small") if i.target == "tight"]
    assert len(small) == 1 and small[0].level == "hint"
    # hint 不进 check()，硬拦截进 check()
    assert small[0].message not in cfg.check()
    assert any("输入预算" in message for message in cfg.check())


def test_check_keeps_old_semantics_and_skips_hints():
    from lecture_analyzer.config import AppConfig

    hints_only = AppConfig(models={"m": make_profile(adapter="anthropic", audio=True)})
    assert hints_only.issues() and all(issue.level == "hint" for issue in hints_only.issues())
    assert hints_only.check() == []

    hard = AppConfig(models={"m": make_profile(max_context=20_000, max_output=16_000)})
    assert hard.check() == [issue.message for issue in hard.issues() if issue.level != "hint"]
    assert any("输入预算" in message for message in hard.check())


def test_check_output_matches_old_messages_on_example_config(example_config: Path):
    """阶段二 check() 的固定输出快照：文案与顺序不依赖 issues() 实现。"""
    cfg = load_config(example_config)
    assert cfg.check() == [
        "步骤「page_digest」使用的档案「gemini」还没有填写 model",
        "步骤「match」使用的档案「gemini」还没有填写 model",
        "步骤「qa_retrieve」使用的档案「gemini」还没有填写 model",
        "档案「claude」的备用模型「gpt」还没有填写 model（拒答时不会自动换模型）",
    ]
    # 现有示例配置没有触发新的 hint 规则
    assert not [issue for issue in cfg.issues() if issue.level == "hint"]


def test_stream_idle_and_ignored_stream_option_hints(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, """
[models.m]
adapter = "openai_compat"
model = "m"
base_url = "https://m.example/v1"
timeout_s = 600

[models.m.options]
stream_idle_s = 900

[models.a]
adapter = "anthropic"
model = "m"

[models.a.options]
stream = true

[models.g]
adapter = "gemini"
model = "m"

[models.g.options]
stream = true
"""))
    idle = _codes(cfg, "profile.stream_idle")
    assert [i.target for i in idle] == ["m"] and idle[0].field == "options.stream_idle_s"
    assert idle[0].level == "hint" and "timeout_s" in idle[0].message
    ignored = _codes(cfg, "config.option_ignored")
    assert {(i.target, i.field, i.level) for i in ignored} == {
        ("a", "options.stream", "hint"), ("g", "options.stream", "hint"),
    }


def test_audio_hints_and_asr_reference_unusable(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, """
[asr]
backend = "llm"
llm_profile = "a"

[models.a]
adapter = "anthropic"
model = "m"
audio = true
"""))
    assert cfg.profile("a").can_transcribe_audio is False
    hints = _codes(cfg, "cap.audio_unsupported")
    assert len(hints) == 1 and hints[0].level == "hint" and hints[0].target == "a" and hints[0].field == "audio"
    bad = _codes(cfg, "asr.no_audio")
    assert len(bad) == 1 and bad[0].level == "profile_unusable" and bad[0].target == "a"
    assert any("不支持音频输入" in message for message in cfg.check())
    # 显式 audio=true 但适配器不能发送音频：不能再误报 audio = false
    assert "audio = false" not in bad[0].message and "当前接入方式" in bad[0].message

    cfg2 = load_config(_write_config(tmp_path, """
[asr]
backend = "llm"
llm_profile = "harness:h"

[harnesses.h]
harness = "codex"
model = "m"
audio = true
""", name="config2.toml"))
    assert cfg2.channel("h").can_transcribe_audio is False
    assert any(i.code == "cap.audio_unsupported" and i.target == "harness:h" for i in cfg2.issues())
    assert any(i.code == "asr.no_audio" and i.level == "profile_unusable" for i in cfg2.issues())


def test_antigravity_claude_audio_hint(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, """
[harnesses.h]
harness = "antigravity"
model = "claude-opus-5-5"
audio = true
"""))
    hints = _codes(cfg, "cap.audio_unsupported")
    assert len(hints) == 1 and hints[0].level == "hint" and hints[0].target == "harness:h"
    # 没有实测结论前只报兼容性提示，不断言一定不生效
    assert "Claude" in hints[0].message and "兼容" in hints[0].message
    assert "不会生效" not in hints[0].message
    # 规则表只要求 hint（与 antigravity Gemini 的旧兼容口径一致）
    assert cfg.channel("h").can_transcribe_audio is True


@pytest.mark.parametrize(("body", "code", "target", "field"), [
    ("""
[harnesses.h]
harness = "custom-acp"
command = "myacp"
model = "m"
supports_effort = true
""", "cap.effort_unsupported", "harness:h", "supports_effort"),
    ("""
[harnesses.h]
harness = "codex"
model = "m"
session_mode = "persistent"
""", "cap.session_mode_ignored", "harness:h", "session_mode"),
    ("""
[harnesses.h]
harness = "claude-code"
model = "m"
session_mode = "stateless"
workspace_access = true
""", "cap.workspace_ignored", "harness:h", "workspace_access"),
    ("""
[harnesses.h]
harness = "antigravity"
model = "gemini-4-neon"
workspace_access = true
""", "cap.workspace_risk", "harness:h", "workspace_access"),
])
def test_harness_cross_field_hints(tmp_path: Path, body: str, code: str, target: str, field: str):
    cfg = load_config(_write_config(tmp_path, body))
    matched = _codes(cfg, code)
    assert len(matched) == 1 and matched[0].level == "hint"
    assert (matched[0].target, matched[0].field) == (target, field)
    # 提示不影响 check() 的旧语义
    assert matched[0].message not in cfg.check()


def test_codex_session_mode_hint_only_when_explicitly_persistent(tmp_path: Path):
    """codex 没写 session_mode 时不报 hint；显式写 persistent 才提示实际按 stateless 运行。"""
    cfg = load_config(_write_config(tmp_path, """
[harnesses.h]
harness = "codex"
model = "m"
"""))
    assert not [i for i in cfg.issues() if i.code == "cap.session_mode_ignored"]
    cfg2 = load_config(_write_config(tmp_path, """
[harnesses.h]
harness = "codex"
model = "m"
session_mode = "persistent"
""", name="config2.toml"))
    hints = [i for i in cfg2.issues() if i.code == "cap.session_mode_ignored"]
    assert len(hints) == 1 and hints[0].level == "hint"


def test_harness_stream_idle_hint(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, """
[harnesses.h]
harness = "claude-code"
model = "m"
timeout_s = 300
stream_idle_s = 900
"""))
    hints = _codes(cfg, "profile.stream_idle")
    assert len(hints) == 1 and hints[0].target == "harness:h" and hints[0].field == "stream_idle_s"


@pytest.mark.parametrize(("adapter", "structured", "effective"), [
    ("anthropic", "json_object", "native"),
    ("anthropic", "json_schema", "native"),
    ("openai_compat", "native", "json_schema"),
    ("gemini", "json_schema", "native"),
])
def test_structured_alias_is_hint_with_suggested_value(adapter: str, structured: str, effective: str):
    from lecture_analyzer.config import AppConfig

    cfg = AppConfig(models={"m": make_profile(adapter=adapter, structured=structured)})
    hints = _codes(cfg, "cap.structured_alias")
    assert len(hints) == 1 and hints[0].level == "hint" and hints[0].field == "structured"
    assert hints[0].suggested == effective and effective in hints[0].message
    assert cfg.check() == []


def test_valid_profiles_have_positive_input_budget():
    from lecture_analyzer.config import AppConfig
    from lecture_analyzer.pipeline.memory import input_budget

    cfg = AppConfig(models={
        "good": make_profile(name="good", adapter="anthropic"),
        "too_big": make_profile(name="too_big", max_context=20_000, max_output=16_000),
    })
    bad = {issue.target for issue in cfg.issues() if issue.level == "profile_unusable"}
    assert bad == {"too_big"}
    assert input_budget(cfg.profile("good")) > 0


def test_zero_budget_profile_is_blocked_at_execution_selection_without_blocking_others():
    """零预算档案不能进入执行路径；无关的坏档案不阻断正常步骤。"""
    from lecture_analyzer.config import AppConfig

    bad_profile = make_profile(name="too_big", adapter="anthropic", max_context=20_000, max_output=16_000)
    good_profile = make_profile(name="good", adapter="anthropic", base_url="https://good.example")
    cfg = AppConfig(models={"too_big": bad_profile, "good": good_profile}, steps={"qa": "too_big"})
    with pytest.raises(ConfigError, match="输入预算"):
        cfg.profile_for_step("qa")
    cfg2 = AppConfig(
        models={"too_big": bad_profile, "good": good_profile},
        steps={"qa": "good"},
    )
    assert cfg2.profile_for_step("qa").name == "good"
    assert any("输入预算" in message for message in cfg2.check())  # 坏档案仍在检查结果里，但不挡 good


# ---------- 阶段三 C-5：fallback 链校验 ----------

def _model_block(name: str, fallback: str = "", vision: bool = False) -> str:
    text = f"""
[models.{name}]
adapter = "openai_compat"
model = "m"
base_url = "https://{name}.example/v1"
vision = {str(vision).lower()}
"""
    if fallback:
        text += f'\n[models.{name}.options]\nfallback = "{fallback}"\n'
    return text


def test_fallback_self_cycle_is_hint_with_full_path(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, _model_block("a", "a")))
    chain, issues = fallback_chain(cfg, "a")
    assert [target.name for target in chain] == ["a"]
    cycle = [issue for issue in issues if issue.code == "fallback.cycle"]
    assert len(cycle) == 1 and cycle[0].level == "hint" and "a → a" in cycle[0].message
    assert any(i.code == "fallback.cycle" and i.level == "hint" for i in cfg.issues())
    assert not any("成环" in message for message in cfg.check())


def test_fallback_two_node_cycle_reports_path_from_each_side(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, _model_block("a", "b") + _model_block("b", "a")))
    _, from_a = fallback_chain(cfg, "a")
    _, from_b = fallback_chain(cfg, "b")
    assert any(i.code == "fallback.cycle" and "a → b → a" in i.message for i in from_a)
    assert any(i.code == "fallback.cycle" and "b → a → b" in i.message for i in from_b)
    # 运行时在成环处安全截断：a 实际只用到 b 这一层
    effective = fallback_chain(cfg, "a")[0]
    assert [target.name for target in effective] == ["a", "b"]
    assert effective[0].fallback_profile is not None and effective[0].fallback_profile.fallback_profile is None


def test_fallback_depth_over_limit_is_hint_and_effective_chain_stops_at_three(tmp_path: Path):
    text = "".join(
        _model_block(name, nxt) for name, nxt in (("a", "b"), ("b", "c"), ("c", "d"), ("d", "e"))
    ) + _model_block("e")
    cfg = load_config(_write_config(tmp_path, text))
    chain, issues = fallback_chain(cfg, "a")
    assert [target.name for target in chain] == ["a", "b", "c", "d"]  # 第 4 层备用 e 不生效
    depth = [issue for issue in issues if issue.code == "fallback.depth"]
    assert len(depth) == 1 and depth[0].level == "hint"
    assert "第 4 层起不会生效" in depth[0].message and "a → b → c → d → e" in depth[0].message
    assert any(i.code == "fallback.depth" and i.level == "hint" for i in cfg.issues())
    assert not any("第 4 层起不会生效" in message for message in cfg.check())


def test_fallback_layer_missing_step_capability_is_hint(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, """
[steps]
page_digest = "a"

[models.a]
adapter = "openai_compat"
model = "m"
base_url = "https://a.example/v1"
vision = true

[models.a.options]
fallback = "b"

[models.b]
adapter = "openai_compat"
model = "m"
base_url = "https://b.example/v1"
"""))
    hints = [issue for issue in cfg.issues() if issue.code == "fallback.capability"]
    assert len(hints) == 1 and hints[0].level == "hint"
    assert hints[0].target == "a" and hints[0].field == "options.fallback"
    assert "page_digest" in hints[0].message and "b" in hints[0].message
    assert "看图" in hints[0].message and "回落会直接失败" in hints[0].message
    assert hints[0].message not in cfg.check()
    chain, _ = fallback_chain(cfg, "a")
    assert [target.name for target in chain] == ["a", "b"]


def test_fallback_chain_asr_audio_and_missing_target(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, """
[asr]
backend = "llm"
llm_profile = "a"

[models.a]
adapter = "gemini"
model = "m"
audio = true

[models.a.options]
fallback = "b"

[models.b]
adapter = "anthropic"
model = "m"

[models.c]
adapter = "openai_compat"
model = "m"
base_url = "https://c.example/v1"

[models.c.options]
fallback = "missing"
"""))
    audio_hint = [i for i in cfg.issues() if i.code == "fallback.capability" and i.target == "a"]
    assert len(audio_hint) == 1 and audio_hint[0].level == "hint"
    assert "不支持听音频" in audio_hint[0].message and "回落会直接失败" in audio_hint[0].message
    missing = [i for i in cfg.issues() if i.code == "fallback.missing" and i.target == "c"]
    assert len(missing) == 1 and missing[0].level == "profile_unusable"
    assert "备用模型「missing」不存在" in missing[0].message
    assert missing[0].message in cfg.check()


def test_check_does_not_duplicate_fallback_messages_along_chain(tmp_path: Path):
    """A→B→missing：B 的缺失提示只报一次（issues() 合并备用链时不重复旧 check 文案）。"""
    cfg = load_config(_write_config(
        tmp_path, _model_block("a", "b") + _model_block("b", "missing")
    ))
    missing = [i for i in cfg.issues() if i.code == "fallback.missing"]
    assert len(missing) == 1 and missing[0].target == "b"
    assert sum("备用模型「missing」不存在" in message for message in cfg.check()) == 1
    # fallback_chain 本身仍会沿链检查并报告缺失（供步骤矩阵使用）
    chain, chain_issues = fallback_chain(cfg, "a")
    assert [target.name for target in chain] == ["a", "b"]
    assert any(i.code == "fallback.missing" and i.target == "b" for i in chain_issues)


# ---------- 3A 评审修复回归 ----------

def test_internal_toml_fields_are_stripped_and_hinted_on_load(tmp_path: Path):
    from lecture_analyzer.config import validate_strict

    path = _write_config(tmp_path, """
[models.a]
adapter = "openai_compat"
model = "m"
base_url = "https://a.example/v1"
name = "other"
fallback_profile = "ghost"

[models.legacy]
adapter = "harness"
model = "m"

[models.legacy.options]
harness = "codex"
name = "inner"
fallback_profile = "ghost"

[harnesses.h]
harness = "codex"
model = "m"
name = "other"
fallback_profile = "ghost"
""")
    cfg = load_config(path)  # 不因内部字段整份失败；加载时剥离并给 hint
    assert cfg.profile("a").name == "a" and cfg.profile("a").fallback_profile is None
    assert cfg.channel("h").name == "h" and cfg.channel("h").fallback_profile is None
    assert cfg.channel("legacy").name == "legacy"
    fields = {i.field for i in cfg.issues() if i.code == "config.unknown_field"}
    assert {
        "models.a.name", "models.a.fallback_profile",
        "models.legacy.options.name", "models.legacy.options.fallback_profile",
        "harnesses.h.name", "harnesses.h.fallback_profile",
    } <= fields

    # 严格写入（无 before）：内部字段不属于 TOML 白名单，新增/修改一律拒绝
    for section, name, values in (
        ("models", "a", {"adapter": "openai_compat", "model": "m", "base_url": "https://a.example/v1", "name": "other"}),
        ("models", "a", {"adapter": "openai_compat", "model": "m", "base_url": "https://a.example/v1", "fallback_profile": "ghost"}),
        ("models", "old", {"adapter": "harness", "model": "m", "options": {"harness": "codex", "name": "inner"}}),
        ("models", "old", {"adapter": "harness", "model": "m", "options": {"harness": "codex", "fallback_profile": "ghost"}}),
        ("harnesses", "h", {"harness": "codex", "model": "m", "name": "other"}),
        ("harnesses", "h", {"harness": "codex", "model": "m", "fallback_profile": "ghost"}),
    ):
        with pytest.raises(ConfigError, match="未知字段"):
            validate_strict({section: {name: values}}, {(section, name)})


def test_isolated_profile_keeps_name_table_and_key_reservations(tmp_path: Path):
    from lecture_analyzer import config_edit

    path = _write_config(tmp_path, """
[models.q]
adapter = "nope"
model = "m"
api_key_env = "RESERVED_KEY"

[models.dupe]
adapter = "nope"
model = "m"

[harnesses.dupe]
harness = "codex"
model = "m"

[steps]
qa = "q"
""")
    cfg = load_config(path)
    assert "q" not in cfg.models and "q" in cfg.declared_models and "q" in cfg.isolated_models
    # 被隔离档案可查回原始诊断（直接解析和执行前选目标都给原始错误）
    with pytest.raises(ConfigError, match="配置无效"):
        cfg.resolve_target("q")
    with pytest.raises(ConfigError, match="配置无效"):
        cfg.profile_for_step("qa")
    step_issue = next(i for i in cfg.issues() if i.code == "step.unresolved" and i.field == "steps.qa")
    assert step_issue.target == "q" and "配置无效" in step_issue.message

    # 禁止同名新增合并进坏表
    with pytest.raises(ConfigError, match="已经存在"):
        config_edit.add_api_profile(cfg, "q", "openai_compat", "m2")
    # 被隔离档案占用的密钥变量名仍参与重名检查
    assert "RESERVED_KEY" in config_edit.key_names(cfg)
    assert config_edit.suggest_api_key_env(cfg, "new", preferred="RESERVED_KEY") == "RESERVED_KEY_2"

    # 裸名因两个命名空间都有声明而歧义；显式 harness: 前缀可用
    with pytest.raises(ConfigError, match="重名"):
        cfg.resolve_target("dupe")
    assert cfg.resolve_target("harness:dupe").name == "dupe"
    # 裸名删除当前可见的有效 Harness：成功且不得误删同名隔离 API 表（显式前缀删除同样支持）
    config_edit.delete_target(cfg, "dupe")
    text = path.read_text(encoding="utf-8")
    assert "[models.dupe]" in text and "[harnesses.dupe]" not in text


def test_fallback_to_isolated_profile_reports_original_diagnostic(tmp_path: Path, caplog):
    cfg = load_config(_write_config(tmp_path, """
[steps]
qa = "a"

[models.q]
adapter = "nope"
model = "m"

[models.a]
adapter = "anthropic"
model = "m"

[models.a.options]
fallback = "q"
"""))
    missing = [i for i in cfg.issues() if i.code == "fallback.missing"]
    assert len(missing) == 1 and "配置无效" in missing[0].message and "adapter" in missing[0].message
    with caplog.at_level("WARNING", logger="lecture_analyzer.config"):
        cfg.profile_for_step("qa")
    warnings = [r.getMessage() for r in caplog.records if r.name == "lecture_analyzer.config"]
    assert len(warnings) == 1 and "配置无效" in warnings[0]


def test_add_harness_profile_skips_name_declared_by_isolated_api_profile(tmp_path: Path):
    from lecture_analyzer import config_edit

    path = _write_config(tmp_path, """
[models.codex_local]
adapter = "nope"
model = "m"
""")
    cfg = load_config(path)
    updated, new_name = config_edit.add_harness_profile(cfg, "codex")
    assert new_name == "codex_local_2"
    assert new_name in updated.harnesses and "codex_local" in updated.isolated_models


def test_fallback_five_node_cycle_reports_full_cycle_even_beyond_depth(tmp_path: Path):
    text = "".join(
        _model_block(name, nxt)
        for name, nxt in (("a", "b"), ("b", "c"), ("c", "d"), ("d", "e"), ("e", "a"))
    )
    cfg = load_config(_write_config(tmp_path, text))
    chain, issues = fallback_chain(cfg, "a")
    assert [target.name for target in chain] == ["a", "b", "c", "d"]  # 执行链仍只保留三个备用
    cycles = [issue for issue in issues if issue.code == "fallback.cycle"]
    assert len(cycles) == 1 and "a → b → c → d → e → a" in cycles[0].message
    assert any(i.code == "fallback.depth" for i in issues)
    # issues() 里必须出现成环诊断，不能只有超深提示
    assert any(i.code == "fallback.cycle" and "a → b → c → d → e → a" in i.message for i in cfg.issues())


def test_legacy_harness_fallback_cycle_is_visible_to_loader(tmp_path: Path):
    """旧 [models.x] adapter="harness" 的 options.fallback 与 API 档案混编成环时，加载/链诊断能识别。"""
    path = _write_config(tmp_path, """
[models.api]
adapter = "openai_compat"
model = "m"
base_url = "https://api.example/v1"

[models.api.options]
fallback = "harness:old"

[models.old]
adapter = "harness"
model = "m"

[models.old.options]
harness = "codex"
fallback = "api"

[models.self_old]
adapter = "harness"
model = "m"

[models.self_old.options]
harness = "codex"
fallback = "harness:self_old"
""")
    cfg = load_config(path)
    assert cfg.profile("api").fallback_profile.name == "old"
    _, issues = fallback_chain(cfg, "api")
    assert any(i.code == "fallback.cycle" and "api → harness:old → api" in i.message for i in issues)
    _, self_issues = fallback_chain(cfg, "harness:self_old")
    assert any(i.code == "fallback.cycle" and "harness:self_old → harness:self_old" in i.message
               for i in self_issues)
    # 运行时安全截断，不会无限递归
    assert cfg.profile("api").fallback_profile is not None
    assert cfg.profile("api").fallback_profile.fallback_profile is None


def test_fallback_to_zero_budget_profile_is_excluded_and_reported():
    from lecture_analyzer.config import AppConfig

    cfg = AppConfig(
        models={
            "a": make_profile(name="a", adapter="anthropic", options={"fallback": "big"}),
            "big": make_profile(name="big", adapter="anthropic", max_context=20_000, max_output=16_000),
        },
        steps={"qa": "a"},
    )
    chain, issues = fallback_chain(cfg, "a")
    assert [target.name for target in chain] == ["a"]
    assert any(i.code == "fallback.invalid" and i.level == "profile_unusable" for i in issues)
    assert cfg.profile("a").fallback_profile is None
    # 主档案仍可执行（只警告备用失效，不阻断无关/正常任务）
    assert cfg.profile_for_step("qa").name == "a"


def test_broken_fallback_warns_once_when_task_selects_target(tmp_path: Path, caplog):
    cfg = load_config(_write_config(tmp_path, """
[steps]
qa = "a"

[models.a]
adapter = "anthropic"
model = "m"
vision = true

[models.a.options]
fallback = "missing"
"""))
    with caplog.at_level("WARNING", logger="lecture_analyzer.config"):
        assert cfg.profile_for_step("qa").name == "a"
        assert cfg.profile_for_step("qa").name == "a"
    warnings = [record.getMessage() for record in caplog.records if record.name == "lecture_analyzer.config"]
    assert len(warnings) == 1 and "missing" in warnings[0]
