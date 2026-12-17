"""config_edit 单测：阶段 1A 的 U-2 密钥变量名推导（唯一推导函数）。"""

from __future__ import annotations

import pytest

from lecture_analyzer.config import ConfigError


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


def test_alias_structured_reported_as_hint_on_load(tmp_path, caplog):
    """C-4：别名照常加载，issues() 里给 cap.structured_alias hint（替代阶段二的加载日志告警）。"""
    from lecture_analyzer.config import load_config

    path = tmp_path / "config.toml"
    path.write_text(
        '[models.m]\nadapter = "anthropic"\nmodel = "x"\nstructured = "json_object"\n', encoding="utf-8"
    )
    with caplog.at_level("WARNING", logger="lecture_analyzer.config"):
        cfg = load_config(path)
    assert cfg.profile("m").structured == "json_object"
    hints = [issue for issue in cfg.issues() if issue.code == "cap.structured_alias"]
    assert len(hints) == 1 and hints[0].level == "hint"
    assert "json_object" in hints[0].message and "native" in hints[0].message
    assert hints[0].suggested == "native" and hints[0].field == "structured"


# ---------- 阶段三 C-3 / C-4 / C-5：严格写入、废弃键、成环拒绝、anthropic 音频 ----------


def _strict_config(tmp_path):
    from lecture_analyzer.config import load_config

    path = tmp_path / "config.toml"
    path.write_text("""
[paths]
data_dir = "data"

[models.good]
adapter = "openai_compat"
model = "m"
base_url = "https://good.example/v1"

[models.old]
adapter = "openai_compat"
model = "m2"
base_url = "https://old.example/v1"
max_ouput = 5

[harnesses.h]
harness = "codex"
model = "m"
""", encoding="utf-8")
    return path, load_config(path)


def test_update_config_rejects_bad_key_and_keeps_original(tmp_path):
    from lecture_analyzer import config_edit

    path, cfg = _strict_config(tmp_path)
    before = path.read_bytes()
    with pytest.raises(ConfigError, match="max_ouput"):
        config_edit.update_config(cfg, {("models", "good", "max_ouput"): 5})
    with pytest.raises(ConfigError, match="structured"):
        config_edit.update_config(cfg, {("models", "good", "structured"): "bogus"})
    with pytest.raises(ConfigError, match="max_output"):
        config_edit.update_config(cfg, {("models", "good", "max_output"): 0})
    with pytest.raises(ConfigError, match="max_token_param"):
        config_edit.update_config(cfg, {("models", "good", "options", "max_token_param"): "x"})
    with pytest.raises(ConfigError, match="bogus"):
        config_edit.update_config(cfg, {("harnesses", "h", "bogus"): 1})
    assert path.read_bytes() == before  # 每次拒绝都不动原文件


def test_old_typo_in_other_table_does_not_block_unrelated_save(tmp_path):
    from lecture_analyzer import config_edit
    from lecture_analyzer.config import load_config

    path, cfg = _strict_config(tmp_path)
    # old 表里的旧拼写 max_ouput 只进 issues()，不挡 good 表的保存
    assert any(i.code == "config.unknown_field" and i.field == "models.old.max_ouput" for i in cfg.issues())
    updated = config_edit.update_config(cfg, {("models", "good", "options", "stream"): True})
    assert updated.profile("good").options == {"stream": True}
    assert "max_ouput = 5" in path.read_text(encoding="utf-8")
    # 重新加载仍是宽容的：旧拼写继续只出 hint
    reloaded = load_config(path)
    assert any(i.code == "config.unknown_field" and i.field == "models.old.max_ouput" for i in reloaded.issues())


def test_strict_write_partial_validation_only_touches_changed_tables(tmp_path):
    """D8：写入只严格校验本次写入涉及的表，其他表的旧问题不挡保存。"""
    from lecture_analyzer import config_edit
    from lecture_analyzer.config import validate_strict

    path, cfg = _strict_config(tmp_path)
    # 改 [steps] 时不校验 [models.old] 的旧拼写
    updated = config_edit.update_config(cfg, {("steps", "extract"): "good"})
    assert updated.steps["extract"] == "good"
    assert "max_ouput = 5" in path.read_text(encoding="utf-8")

    # 直接测 validate_strict：只校验传入的表；坏表被拒绝
    import tomlkit

    doc = tomlkit.parse(path.read_text(encoding="utf-8"))
    with pytest.raises(ConfigError, match="max_ouput"):
        validate_strict(doc, {("models", "old")})
    assert validate_strict(doc, {("models", "good")}) == []


def test_deprecated_fields_do_not_block_save(tmp_path):
    from lecture_analyzer import config_edit
    from lecture_analyzer.config import load_config, validate_strict

    path = tmp_path / "config.toml"
    path.write_text("""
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
""", encoding="utf-8")
    cfg = load_config(path)
    # 已知废弃键只出 hint（不挡保存）
    hints = validate_strict({"models": {"m": {"adapter": "openai_compat", "model": "m", "allow_empty_key": True}}},
                            {("models", "m")})
    assert len(hints) == 1 and hints[0].code == "config.deprecated_field"
    # [report] 的两个旧键静默忽略，不挡保存
    assert validate_strict({"report": {"language": "en", "disagreement_gap": 0.2, "top_n": 12}}, {("report",)}) == []
    updated = config_edit.update_config(cfg, {("report", "top_n"): 20, ("models", "m", "model"): "m2"})
    assert updated.report.top_n == 20 and updated.profile("m").model == "m2"
    # allow_empty_key 仍在 TOML 顶层（不自动迁移），重新加载仍然只出 hint
    assert "allow_empty_key = true" in path.read_text(encoding="utf-8")
    assert any(i.code == "config.deprecated_field" for i in load_config(path).issues())


def test_write_rejects_fallback_self_and_cycle_for_harness(tmp_path):
    from lecture_analyzer import config_edit

    path = tmp_path / "config.toml"
    path.write_text("""
[harnesses.a]
harness = "claude-code"
model = "m"

[harnesses.b]
harness = "claude-code"
model = "m"
fallback = "harness:a"
""", encoding="utf-8")
    from lecture_analyzer.config import load_config

    cfg = load_config(path)
    before = path.read_bytes()
    with pytest.raises(ConfigError, match="不能指向自己"):
        config_edit.set_harness_channel(cfg, "a", "m", fallback="harness:a")
    with pytest.raises(ConfigError, match="成环"):
        config_edit.set_harness_channel(cfg, "a", "m", fallback="harness:b")
    assert path.read_bytes() == before


def test_write_rejects_fallback_self_and_cycle_for_api_profile(tmp_path):
    from lecture_analyzer import config_edit
    from lecture_analyzer.config import load_config

    path = tmp_path / "config.toml"
    path.write_text("""
[models.a]
adapter = "openai_compat"
model = "m"
base_url = "https://a.example/v1"

[models.b]
adapter = "openai_compat"
model = "m"
base_url = "https://b.example/v1"

[models.b.options]
fallback = "a"
""", encoding="utf-8")
    cfg = load_config(path)
    before = path.read_bytes()
    with pytest.raises(ConfigError, match="成环"):
        config_edit.update_config(cfg, {("models", "a", "options", "fallback"): "b"})
    assert path.read_bytes() == before
    with pytest.raises(ConfigError, match="a → a"):
        config_edit.update_config(cfg, {("models", "a", "options", "fallback"): "a"})
    assert path.read_bytes() == before


def test_add_api_profile_rejects_anthropic_audio(tmp_path):
    from lecture_analyzer import config_edit
    from lecture_analyzer.config import load_config

    path = tmp_path / "config.toml"
    path.write_text('[paths]\ndata_dir = "data"\n', encoding="utf-8")
    cfg = load_config(path)
    with pytest.raises(ConfigError, match="音频"):
        config_edit.add_api_profile(cfg, "a", "anthropic", "m", audio=True)
    assert "a" not in load_config(path).models
    # 其他 adapter 仍可勾选音频
    added = config_edit.add_api_profile(cfg, "g", "gemini", "m", audio=True)
    assert added.profile("g").audio is True


def test_update_config_touched_harness_numeric_and_enum(tmp_path):
    from lecture_analyzer import config_edit

    _, cfg = _strict_config(tmp_path)
    with pytest.raises(ConfigError, match="session_mode"):
        config_edit.update_config(cfg, {("harnesses", "h", "session_mode"): "warm"})
    with pytest.raises(ConfigError, match="max_output"):
        config_edit.update_config(cfg, {("harnesses", "h", "max_output"): 0})


# ---------- 3A 评审修复回归 ----------

def test_old_unknown_key_in_touched_table_is_kept_and_modified_key_rejected(tmp_path):
    from lecture_analyzer import config_edit
    from lecture_analyzer.config import load_config

    path, cfg = _strict_config(tmp_path)
    before = path.read_text(encoding="utf-8")
    # 同一张表里旧拼写 max_ouput 未变：合法修改 model 放行，原文与旧键保留，重新加载仍有 hint
    updated = config_edit.update_config(cfg, {("models", "old", "model"): "m3"})
    assert updated.profile("old").model == "m3"
    text = path.read_text(encoding="utf-8")
    assert "max_ouput = 5" in text and "max_ouput = 5" in before
    assert any(i.code == "config.unknown_field" and i.field == "models.old.max_ouput"
               for i in load_config(path).issues())
    # 修改旧错键的值仍然拒绝且不改原文件
    snapshot = path.read_bytes()
    with pytest.raises(ConfigError, match="max_ouput"):
        config_edit.update_config(cfg, {("models", "old", "max_ouput"): 6})
    assert path.read_bytes() == snapshot
    # 新增非法键仍然拒绝
    with pytest.raises(ConfigError, match="new_bad"):
        config_edit.update_config(cfg, {("models", "old", "new_bad"): 1})


def test_validate_strict_before_allows_unchanged_old_unknowns_across_tables():
    """覆盖档案顶层、options、Harness、普通小节、steps 与 effort；返回 hint 且不改原文。"""
    from lecture_analyzer.config import validate_strict

    before = {
        "asr": {"backend": "auto", "old_asr_key": 1},
        "paths": {"data_dir": "data", "old_path_key": "x"},
        "steps": {"extract": "a", "old_step": "a"},
        "effort": {"extract": "medium", "old_effort": "low"},
        "harnesses": {"h": {"harness": "codex", "model": "m", "old_harness_key": 2}},
        "models": {
            "a": {
                "adapter": "openai_compat", "model": "m", "base_url": "https://a.example/v1",
                "old_model_key": 3,
                "options": {"stream": True, "old_option_key": 4},
            },
        },
    }
    doc = {
        "asr": {"backend": "qwen3", "old_asr_key": 1},
        "paths": {"data_dir": "data2", "old_path_key": "x"},
        "steps": {"extract": "a", "old_step": "a"},
        "effort": {"extract": "low", "old_effort": "low"},
        "harnesses": {"h": {"harness": "codex", "model": "m2", "old_harness_key": 2}},
        "models": {
            "a": {
                "adapter": "openai_compat", "model": "m2", "base_url": "https://a.example/v1",
                "old_model_key": 3,
                "options": {"stream": False, "old_option_key": 4},
            },
        },
    }
    touched = [
        ("asr",), ("paths",), ("steps",), ("effort",), ("harnesses", "h"), ("models", "a"),
    ]
    hints = validate_strict(doc, touched, before=before)
    fields = {issue.field for issue in hints}
    assert {
        "asr.old_asr_key", "paths.old_path_key", "steps.old_step", "effort.old_effort",
        "harnesses.h.old_harness_key", "models.a.old_model_key", "models.a.options.old_option_key",
    } <= fields
    assert all(issue.level == "hint" for issue in hints)
    # doc 原对象不自动删未知键
    assert doc["models"]["a"]["old_model_key"] == 3 and doc["steps"]["old_step"] == "a"

    # 修改 where 旧未知键的值或新增未知键均拒绝
    changed = {**doc, "steps": {"extract": "a", "old_step": "other"}}
    with pytest.raises(ConfigError, match="old_step"):
        validate_strict(changed, [("steps",)], before=before)
    added = {**doc, "asr": {**doc["asr"], "brand_new": 1}}
    with pytest.raises(ConfigError, match="brand_new"):
        validate_strict(added, [("asr",)], before=before)
    # 同路径旧未知键类型改变（int → bool）同样拒绝
    type_changed = {**doc, "asr": {**doc["asr"], "old_asr_key": True}}
    with pytest.raises(ConfigError, match="old_asr_key"):
        validate_strict(type_changed, [("asr",)], before=before)


def test_validate_strict_full_document_and_known_field_values(example_config):
    import tomllib

    from lecture_analyzer.config import validate_strict

    # 整份校验：空文档、完整示例配置都可用；顶层非法键与非法表结构拒绝
    assert validate_strict({}) == []
    with example_config.open("rb") as file:
        assert validate_strict(tomllib.load(file)) == []
    with pytest.raises(ConfigError, match="未知配置节"):
        validate_strict({"bogus": {}})
    with pytest.raises(ConfigError, match="models"):
        validate_strict({"models": 4}, {("models",)})
    with pytest.raises(ConfigError, match="harnesses"):
        validate_strict({"harnesses": []}, {("harnesses",)})

    # 显式非法枚举（false / 空串）不再被 adapter 默认值吞掉
    for structured in (False, ""):
        with pytest.raises(ConfigError, match="structured"):
            validate_strict(
                {"models": {"a": {"adapter": "openai_compat", "model": "m",
                                  "base_url": "https://a.example/v1", "structured": structured}}},
                {("models", "a")},
            )
    # max_concurrency=0 严格拒绝；max_retries=0 合法保留
    with pytest.raises(ConfigError, match="max_concurrency"):
        validate_strict({"harnesses": {"h": {"harness": "codex", "model": "m", "max_concurrency": 0}}},
                        {("harnesses", "h")})
    with pytest.raises(ConfigError, match="max_concurrency"):
        validate_strict({"models": {"legacy": {"adapter": "harness", "model": "m",
                                               "options": {"harness": "codex", "max_concurrency": 0}}}},
                        {("models", "legacy")})
    assert validate_strict(
        {"harnesses": {"h": {"harness": "codex", "model": "m", "max_retries": 0}}},
        {("harnesses", "h")},
    ) == []
    # 旧 Harness 非表 env 不再被悄悄改成空字典
    with pytest.raises(ConfigError, match="env"):
        validate_strict(
            {"models": {"legacy": {"adapter": "harness", "model": "m",
                                   "options": {"harness": "codex", "env": "bad"}}}},
            {("models", "legacy")},
        )


def test_set_profile_preflight_blocks_env_write_when_candidate_toml_invalid(tmp_path, monkeypatch):
    from lecture_analyzer import config_edit
    from lecture_analyzer.config import load_config

    monkeypatch.setenv("LEC_MODEL_EDIT", "__original__")
    path = tmp_path / "config.toml"
    path.write_text("""
[models.m]
adapter = "openai_compat"
model = "old"
base_url = "https://m.example/v1"
model_env = "LEC_MODEL_EDIT"

[models.m.options]
fallback = "m"
""", encoding="utf-8")
    env_path = tmp_path / ".env"
    env_path.write_text("LEC_MODEL_EDIT=old-from-dotenv\n", encoding="utf-8")
    cfg = load_config(path)
    before_config = path.read_bytes()
    before_env = env_path.read_bytes()
    # 清空 model 会触发 TOML 改动；候选文档有自环，应在写 .env 之前被严格预检拒绝
    with pytest.raises(ConfigError, match="成环"):
        config_edit.set_profile(cfg, "m", "", "https://m.example/v1")
    assert path.read_bytes() == before_config
    assert env_path.read_bytes() == before_env
    assert "old-from-dotenv" in env_path.read_text(encoding="utf-8")


def test_delete_target_preflight_blocks_cycle_before_sqlite_update(tmp_path):
    from types import SimpleNamespace

    from lecture_analyzer import config_edit
    from lecture_analyzer.config import load_config

    class FakeLibrary:
        def __init__(self):
            self.courses_list = [SimpleNamespace(id="c1", name="课程", asr="llm:gone")]
            self.updated = []

        def courses(self):
            return list(self.courses_list)

        def update_course(self, course_id, **fields):
            self.updated.append((course_id, fields))

    path = tmp_path / "config.toml"
    path.write_text("""
[models.gone]
adapter = "openai_compat"
model = "m"
base_url = "https://gone.example/v1"

[models.p]
adapter = "openai_compat"
model = "m"
base_url = "https://p.example/v1"

[models.p.options]
fallback = "gone"

[models.r]
adapter = "openai_compat"
model = "m"
base_url = "https://r.example/v1"
audio = true

[models.r.options]
fallback = "p"
""", encoding="utf-8")
    cfg = load_config(path)
    library = FakeLibrary()
    before = path.read_bytes()
    # 删除 gone 并让 p 的 fallback 改指 r 会形成 p → r → p：预检拒绝，SQLite 引用保持不变
    with pytest.raises(ConfigError, match="成环"):
        config_edit.delete_target(cfg, "gone", replacement="r", library=library)
    assert path.read_bytes() == before
    assert library.updated == []
    assert library.courses_list[0].asr == "llm:gone"


def test_write_rejects_mixed_legacy_harness_fallback_cycles(tmp_path):
    from lecture_analyzer import config_edit
    from lecture_analyzer.config import load_config

    # 旧格式自环
    path = tmp_path / "config1.toml"
    path.write_text("""
[models.old]
adapter = "harness"
model = "m"

[models.old.options]
harness = "codex"
""", encoding="utf-8")
    cfg = load_config(path)
    with pytest.raises(ConfigError, match="成环"):
        config_edit.update_config(cfg, {("models", "old", "options", "fallback"): "harness:old"})

    # API a → 旧格式 harness:b → a
    path2 = tmp_path / "config2.toml"
    path2.write_text("""
[models.a]
adapter = "openai_compat"
model = "m"
base_url = "https://a.example/v1"

[models.b]
adapter = "harness"
model = "m"

[models.b.options]
harness = "codex"
fallback = "a"
""", encoding="utf-8")
    cfg2 = load_config(path2)
    with pytest.raises(ConfigError, match="成环"):
        config_edit.update_config(cfg2, {("models", "a", "options", "fallback"): "harness:b"})

    # 新格式 Harness h → 旧格式 harness:old → h
    path3 = tmp_path / "config3.toml"
    path3.write_text("""
[harnesses.h]
harness = "codex"
model = "m"

[models.old]
adapter = "harness"
model = "m"

[models.old.options]
harness = "codex"
fallback = "harness:h"
""", encoding="utf-8")
    cfg3 = load_config(path3)
    with pytest.raises(ConfigError, match="成环"):
        config_edit.update_config(cfg3, {("harnesses", "h", "fallback"): "harness:old"})


def test_replacement_ref_does_not_double_harness_prefix(tmp_path):
    from lecture_analyzer import config_edit
    from lecture_analyzer.config import load_config

    path = tmp_path / "config.toml"
    path.write_text("""
[harnesses.swap]
harness = "antigravity"
model = "gemini-4-neon"
""", encoding="utf-8")
    cfg = load_config(path)
    assert config_edit._replacement_ref(cfg, "harness:swap") == "harness:swap"
    assert config_edit._replacement_ref(cfg, "swap") == "harness:swap"


def test_set_profile_rolls_back_env_file_and_process_separately(tmp_path, monkeypatch):
    """保存失败时：原先不存在的 .env 被删除；只存在于系统环境的值不被写进 .env。"""
    import os

    from lecture_analyzer import config_edit
    from lecture_analyzer.config import load_config

    # 1) .env 原先不存在、进程也没有该变量：回滚后 .env 仍不存在，进程键被移除
    monkeypatch.delenv("LEC_RB_NEW", raising=False)
    d1 = tmp_path / "noenv"
    d1.mkdir()
    path = d1 / "config.toml"
    path.write_text("""
[models.m]
adapter = "openai_compat"
model = "old"
base_url = "https://old.example/v1"
model_env = "LEC_RB_NEW"
""", encoding="utf-8")
    cfg = load_config(path)
    before_bytes = path.read_bytes()
    original_update = config_edit.update_config

    def fail_update(*args, **kwargs):
        raise ConfigError("模拟 TOML 保存失败")

    monkeypatch.setattr(config_edit, "update_config", fail_update)
    with pytest.raises(ConfigError, match="模拟 TOML 保存失败"):
        config_edit.set_profile(cfg, "m", "new", "https://new.example/v1")
    assert not (d1 / ".env").exists()
    assert "LEC_RB_NEW" not in os.environ
    assert path.read_bytes() == before_bytes

    # 2) .env 原先存在但无该键；系统环境已有值：回滚后 .env 原样、进程值仍是系统值
    monkeypatch.setattr(config_edit, "update_config", original_update)
    monkeypatch.setenv("LEC_RB_SYS", "from-system")
    d2 = tmp_path / "sysenv"
    d2.mkdir()
    path2 = d2 / "config.toml"
    path2.write_text("""
[models.m]
adapter = "openai_compat"
model = "old"
base_url = "https://old.example/v1"
model_env = "LEC_RB_SYS"
""", encoding="utf-8")
    env_path = d2 / ".env"
    env_path.write_text("OTHER=1\n", encoding="utf-8")
    cfg2 = load_config(path2)
    before_config2 = path2.read_bytes()
    before_env2 = env_path.read_bytes()
    monkeypatch.setattr(config_edit, "update_config", fail_update)
    with pytest.raises(ConfigError, match="模拟 TOML 保存失败"):
        config_edit.set_profile(cfg2, "m", "new", "https://new.example/v1")
    assert path2.read_bytes() == before_config2
    assert env_path.read_bytes() == before_env2
    assert os.environ["LEC_RB_SYS"] == "from-system"
    assert "LEC_RB_SYS" not in env_path.read_text(encoding="utf-8")
