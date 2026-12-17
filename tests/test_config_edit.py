"""config_edit 单测：阶段 1A 的 U-2 密钥变量名推导（唯一推导函数）。"""

from __future__ import annotations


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
