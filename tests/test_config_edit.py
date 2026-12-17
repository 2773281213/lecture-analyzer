"""config_edit 单测：阶段 1A 的 U-2 密钥变量名推导（唯一推导函数）。"""

from __future__ import annotations

import pytest


def test_suggest_api_key_env_rules(example_config):
    """U-2/C-6：预设名优先、重名加后缀、首字符非法加 LEC_、截断到 64 字且保留后缀。"""
    from lecture_analyzer import config_edit
    from lecture_analyzer.config import load_config
    from lecture_analyzer.credentials import is_valid_name

    from .conftest import make_profile

    cfg = load_config(example_config)
    assert config_edit.suggest_api_key_env(cfg, "my-relay") == "MY_RELAY_API_KEY"
    assert config_edit.suggest_api_key_env(cfg, "anything", preferred="BRAND_NEW_KEY") == "BRAND_NEW_KEY"
    # example 配置里已有档案使用 DEEPSEEK_API_KEY
    assert config_edit.suggest_api_key_env(cfg, "other", preferred="DEEPSEEK_API_KEY") == "DEEPSEEK_API_KEY_2"
    assert config_edit.suggest_api_key_env(cfg, "other", preferred="deepseek_api_key") == "DEEPSEEK_API_KEY_2"
    assert config_edit.suggest_api_key_env(cfg, "123") == "LEC_123_API_KEY"
    weird = config_edit.suggest_api_key_env(cfg, "药理学")
    assert weird.startswith("LEC_") and is_valid_name(weird)

    long_name = config_edit.suggest_api_key_env(cfg, "x", preferred="A" * 70)
    assert long_name == "A" * 64 and is_valid_name(long_name)

    models = dict(cfg.models)
    models.update({
        "dup_a": make_profile(name="dup_a", api_key_env="MY_RELAY_API_KEY"),
        "dup_b": make_profile(name="dup_b", api_key_env="MY_RELAY_API_KEY_2"),
        "long_a": make_profile(name="long_a", api_key_env="A" * 64),
    })
    cfg2 = cfg.model_copy(update={"models": models})
    assert config_edit.suggest_api_key_env(cfg2, "my-relay") == "MY_RELAY_API_KEY_3"
    truncated = config_edit.suggest_api_key_env(cfg2, "x", preferred="A" * 70)
    assert truncated == "A" * 62 + "_2" and len(truncated) == 64 and is_valid_name(truncated)


def test_stage2_harness_presets_use_native_and_load_without_alias_warning(tmp_path, caplog):
    """C-7/D14：claude-code、codex 一键添加预设写 native，新渠道加载不带别名告警。"""
    from lecture_analyzer import config_edit
    from lecture_analyzer.config import load_config
    from lecture_analyzer.llm.base import effective_structured

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('[paths]\ndata_dir = "data"\n', encoding="utf-8")
    base = load_config(cfg_path)
    for kind in ("claude-code", "codex"):
        preset = config_edit.harness_preset(kind)
        assert preset["structured"] == "native"
        added, name = config_edit.add_harness_profile(base, kind)
        channel = added.channel(name)
        assert channel.structured == effective_structured(channel) == "native"
        caplog.clear()
        with caplog.at_level("WARNING", logger="lecture_analyzer.config"):
            reloaded = load_config(cfg_path)
        assert reloaded.channel(name).structured == "native"
        assert "cap.structured_alias" not in caplog.text


@pytest.mark.parametrize(("adapter", "expected"), [
    ("anthropic", "native"), ("gemini", "native"), ("openai_compat", "prompt"),
])
def test_add_api_profile_without_structured_uses_adapter_default(tmp_path, adapter, expected):
    """C-7/D14：structured 不传就不写键，由 ModelProfile 按 adapter 给缺省值；别名照常可写。"""
    from lecture_analyzer import config_edit
    from lecture_analyzer.config import load_config

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('[paths]\ndata_dir = "data"\n', encoding="utf-8")
    cfg = config_edit.add_api_profile(load_config(cfg_path), "new_one", adapter, "m")
    assert cfg.profile("new_one").structured == expected
    assert "structured" not in cfg_path.read_text(encoding="utf-8")
    cfg2 = config_edit.add_api_profile(cfg, "alias_one", adapter, "m", structured="json_object")
    assert cfg2.profile("alias_one").structured == "json_object"
    with pytest.raises(config_edit.ConfigError):
        config_edit.add_api_profile(cfg2, "bad_one", adapter, "m", structured="bogus")


def test_alias_structured_logs_warning_on_load(tmp_path, caplog):
    """C-7：别名照常加载，加载时先记一条 cap.structured_alias 告警日志（issues 属于阶段三）。"""
    from lecture_analyzer.config import load_config

    path = tmp_path / "config.toml"
    path.write_text(
        '[models.m]\nadapter = "anthropic"\nmodel = "x"\nstructured = "json_object"\n', encoding="utf-8"
    )
    with caplog.at_level("WARNING", logger="lecture_analyzer.config"):
        cfg = load_config(path)
    assert cfg.profile("m").structured == "json_object"
    assert "cap.structured_alias" in caplog.text and "json_object" in caplog.text
