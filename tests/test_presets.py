"""llm/presets.py 与 C-6 预设同源测试（全部离线，不读网络）。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from lecture_analyzer.llm import TextPart, presets
from lecture_analyzer.llm.base import ModelProfile
from lecture_analyzer.llm.openai_compat import OpenAICompatProvider

# 中转类预设必须由用户填地址；测试用示例地址
_RELAY_BASE_URLS = {
    "relay_openai": "https://relay.example/v1",
    "anthropic_relay": "https://relay.example",
    "gemini_relay": "https://relay.example/v1",
}


def _completion(text: str = "ok"):
    return SimpleNamespace(
        choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=text, refusal=None))],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
    )


class _FakeStream:
    def __init__(self, chunk) -> None:
        self.chunk = chunk

    def __enter__(self):
        return [self.chunk]

    def __exit__(self, *args):
        return False


class _FakeCompletions:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("stream"):
            chunk = SimpleNamespace(
                choices=[SimpleNamespace(
                    index=0,
                    delta=SimpleNamespace(content="ok", refusal=None),
                    finish_reason="stop",
                )],
                usage=None,
            )
            return _FakeStream(chunk)
        return _completion()


def test_api_preset_table_core_fields():
    table = presets.API_PRESETS
    assert table["deepseek"].base_url == "https://api.deepseek.com"
    assert table["deepseek"].api_key_env == "DEEPSEEK_API_KEY"
    assert table["qwen"].base_url.endswith("/compatible-mode/v1")
    assert table["qwen"].api_key_env == "DASHSCOPE_API_KEY"
    assert table["kimi"].base_url == "https://api.moonshot.cn/v1"
    assert table["kimi"].api_key_env == "MOONSHOT_API_KEY"
    assert table["glm"].base_url.endswith("/api/paas/v4/")  # 官方要求保留末尾斜杠
    assert table["glm"].api_key_env == "ZHIPUAI_API_KEY"
    assert table["openrouter"].base_url == "https://openrouter.ai/api/v1"
    assert table["openrouter"].api_key_env == "OPENROUTER_API_KEY"
    assert table["anthropic_official"].adapter == "anthropic"
    assert table["anthropic_official"].structured == "native"
    assert table["anthropic_official"].api_key_env == "ANTHROPIC_API_KEY"
    assert table["anthropic_relay"].adapter == "anthropic"
    assert table["anthropic_relay"].api_key_env == ""  # 按档案名推导
    assert table["gemini_official"].adapter == "gemini"
    assert table["gemini_official"].structured == "native"
    assert table["gemini_official"].api_key_env == "GEMINI_API_KEY"
    assert table["gemini_relay"].adapter == "openai_compat"
    assert table["gemini_relay"].api_key_env == "GEMINI_API_KEY"
    assert table["relay_openai"].base_url_required
    assert table["relay_openai"].api_key_env == ""
    # 远程 openai_compat 预设与本地预设都显式 stream=true；anthropic/gemini 官方不写 options.stream
    for preset_id in ("deepseek", "qwen", "kimi", "glm", "openrouter", "relay_openai",
                      "gemini_relay", "openai_official", "ollama", "lmstudio"):
        assert table[preset_id].stream is True
        assert table[preset_id].max_tokens_param in ("max_tokens", "max_completion_tokens")
    for preset_id in ("anthropic_official", "anthropic_relay", "gemini_official"):
        assert table[preset_id].stream is None


def test_conservative_presets_and_domestic_models_are_documented():
    # 各服务没有统一上限 / 通用预设覆盖多型号：标保守值，写明可按型号调高的范围
    for preset_id in ("qwen", "glm", "openrouter", "relay_openai", "ollama", "lmstudio"):
        preset = presets.API_PRESETS[preset_id]
        assert preset.conservative_max_output is True
        assert presets.CONSERVATIVE_MAX_OUTPUT_NOTE in preset.note

    deepseek = presets.API_PRESETS["deepseek"]
    assert deepseek.max_output == 393_216 and deepseek.conservative_max_output is False
    assert "deepseek-flash" in deepseek.note and "deepseek-v4-pro" in deepseek.note
    assert "deepseek-chat" in deepseek.note and "deepseek-reasoner" in deepseek.note

    qwen = presets.API_PRESETS["qwen"]
    assert qwen.max_output == 8_000 and qwen.max_tokens_param == "max_tokens"
    assert "qwen-plus" in qwen.note and "32768" in qwen.note
    assert "qwen3.7-plus" in qwen.note and "qwen3.8-flash" in qwen.note and "131072" in qwen.note

    kimi = presets.API_PRESETS["kimi"]
    assert kimi.max_output == 131_072 and kimi.conservative_max_output is False
    assert kimi.max_tokens_param == "max_completion_tokens"
    assert "max_completion_tokens" in kimi.note

    glm = presets.API_PRESETS["glm"]
    assert (glm.max_context, glm.max_output) == (128_000, 8_000)
    assert glm.max_tokens_param == "max_tokens"
    assert "glm-4.6" in glm.note and "131072" in glm.note and "4095" in glm.note

    for preset_id in ("openrouter", "relay_openai"):
        assert presets.API_PRESETS[preset_id].max_output == 16_000
        assert "经验值" in presets.API_PRESETS[preset_id].note


@pytest.mark.parametrize("preset_id", list(presets.API_PRESETS))
def test_every_api_preset_materializes_into_profile_with_no_issues(preset_id: str):
    from lecture_analyzer.config import AppConfig

    preset = presets.API_PRESETS[preset_id]
    data = presets.materialize(preset, base_url=_RELAY_BASE_URLS.get(preset_id, ""))
    assert "preset" not in data  # D15：不持久化 preset 字段
    if preset.adapter == "openai_compat":
        assert data["options"]["stream"] is True
    profile = ModelProfile(name=preset_id, model="m", **data)
    cfg = AppConfig(models={preset_id: profile})
    assert cfg.issues() == []


@pytest.mark.parametrize(
    ("preset_id", "param_name", "expected"),
    [
        ("deepseek", "max_tokens", 393_216),
        ("qwen", "max_tokens", 8_000),
        ("kimi", "max_completion_tokens", 131_072),
        ("glm", "max_tokens", 8_000),
        ("openrouter", "max_tokens", 16_000),
        ("relay_openai", "max_tokens", 16_000),
        ("gemini_relay", "max_tokens", 32_768),
        ("openai_official", "max_completion_tokens", 32_000),
        ("ollama", "max_tokens", 8_000),
        ("lmstudio", "max_tokens", 8_000),
    ],
)
def test_formal_openai_compat_request_uses_expected_token_param(
    preset_id: str, param_name: str, expected: int,
):
    """正式请求（generate_text，不是探活的 2048）按型号发送正确上限与参数名。"""
    preset = presets.API_PRESETS[preset_id]
    data = presets.materialize(preset, base_url=_RELAY_BASE_URLS.get(preset_id, ""))
    profile = ModelProfile(name=preset_id, model="m", **data)
    completions = _FakeCompletions()
    provider = OpenAICompatProvider(profile, client=SimpleNamespace(chat=SimpleNamespace(completions=completions)))
    provider.generate_text([TextPart("正式请求")])
    kwargs = completions.calls[0]
    assert kwargs[param_name] == expected
    other = "max_tokens" if param_name != "max_tokens" else "max_completion_tokens"
    assert other not in kwargs


@pytest.mark.parametrize("preset_id", list(_RELAY_BASE_URLS))
def test_relay_presets_require_base_url(preset_id: str):
    with pytest.raises(ValueError, match="接口地址"):
        presets.materialize(presets.API_PRESETS[preset_id])


def test_materialize_uses_suggest_api_key_env(example_config: Path):
    from lecture_analyzer import config_edit
    from lecture_analyzer.config import load_config

    cfg = load_config(example_config)
    # 示例配置已经有档案使用 DEEPSEEK_API_KEY → 预设名优先，重名加后缀
    deepseek = presets.API_PRESETS["deepseek"]
    assert presets.materialize(deepseek, cfg=cfg, name="ds")["api_key_env"] == "DEEPSEEK_API_KEY_2"
    assert presets.materialize(deepseek, cfg=cfg, name="ds", api_key_env="MY_KEY")["api_key_env"] == "MY_KEY"
    # 通用中转按档案名推导，复用同一个 suggest_api_key_env
    relay = presets.API_PRESETS["relay_openai"]
    data = presets.materialize(relay, cfg=cfg, name="my-relay", base_url="https://relay.example/v1")
    assert data["api_key_env"] == "MY_RELAY_API_KEY" == config_edit.suggest_api_key_env(cfg, "my-relay")
    # 本机免密预设不生成变量名
    for preset_id in ("ollama", "lmstudio"):
        assert "api_key_env" not in presets.materialize(presets.API_PRESETS[preset_id], cfg=cfg, name=preset_id)


def test_materialize_openai_official_with_renamed_key_keeps_official_base_url(example_config: Path):
    """已有 gpt 占用 OPENAI_API_KEY 时，新 OpenAI 官方档案变量名加后缀并显式写官方地址，避免缺地址。"""
    from lecture_analyzer.config import AppConfig, load_config

    cfg = load_config(example_config)
    data = presets.materialize(presets.API_PRESETS["openai_official"], cfg=cfg, name="gpt2")
    assert data["api_key_env"] == "OPENAI_API_KEY_2"
    assert data["base_url"] == "https://api.openai.com/v1"
    profile = ModelProfile(name="gpt2", model="gpt-5", **data)
    assert profile.missing_base_url is False
    cfg2 = AppConfig(models={"gpt2": profile}, steps={"qa": "gpt2"})
    assert not [i for i in cfg2.issues() if i.code == "step.missing_base_url"]


def test_materialize_relay_to_localhost_has_no_key_env(example_config: Path):
    """通用中转最终地址指向本机回环时不生成密钥变量名（按最终地址判断免密）。"""
    from lecture_analyzer.config import load_config

    cfg = load_config(example_config)
    data = presets.materialize(
        presets.API_PRESETS["relay_openai"], cfg=cfg, name="localrelay",
        base_url="http://127.0.0.1:9999/v1",
    )
    assert "api_key_env" not in data


def test_materialize_options_are_deep_copied():
    """Ollama 的嵌套 extra_body 不能在同一次预设的多次 materialize 之间共享。"""
    ollama = presets.API_PRESETS["ollama"]
    first = presets.materialize(ollama, base_url="http://127.0.0.1:11434/v1")
    first["options"]["extra_body"]["options"]["num_ctx"] = 1
    assert ollama.options[-1][1]["options"]["num_ctx"] == 32768
    second = presets.materialize(ollama, base_url="http://127.0.0.1:11434/v1")
    assert second["options"]["extra_body"]["options"]["num_ctx"] == 32768


def test_example_config_same_source_as_presets(example_config: Path):
    from lecture_analyzer.config import load_config

    cfg = load_config(example_config)
    mapping = {
        "deepseek": "deepseek", "qwen": "qwen", "kimi": "kimi", "glm": "glm",
        "openai_official": "gpt",
    }
    fields = (
        "adapter", "base_url", "api_key_env", "structured", "supports_effort", "vision", "audio",
        "max_context", "max_output", "tokens_per_char", "timeout_s", "options",
    )
    for preset_id, profile_name in mapping.items():
        expected = ModelProfile(name=profile_name, **presets.materialize(presets.API_PRESETS[preset_id]))
        actual = cfg.profile(profile_name)
        for field in fields:
            assert getattr(actual, field) == getattr(expected, field), f"{preset_id}.{field}"
    # 示例的 claude / gemini 另外带了地址环境变量、价格或 fallback 等个性化设置；
    # 预设决定的那部分取值保持一致（gemini 的地址由 base_url_env 提供，单独跳过 base_url）。
    subset = ("adapter", "api_key_env", "structured", "supports_effort", "vision", "audio",
              "max_context", "max_output", "tokens_per_char", "timeout_s")
    claude_expected = ModelProfile(**presets.materialize(presets.API_PRESETS["anthropic_official"]))
    for field in subset:
        assert getattr(cfg.profile("claude"), field) == getattr(claude_expected, field), f"claude.{field}"
    gemini_expected = ModelProfile(
        **presets.materialize(presets.API_PRESETS["gemini_relay"], base_url="https://relay.example/v1")
    )
    for field in (*subset, "options"):
        assert getattr(cfg.profile("gemini"), field) == getattr(gemini_expected, field), f"gemini.{field}"


def test_commented_ollama_example_matches_preset(example_config: Path):
    """示例配置里注释态的 Ollama 块也与预设同源（取消注释即可用）。"""
    import tomllib

    text = example_config.read_text(encoding="utf-8")
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "# [models.ollama]")
    block: list[str] = []
    for line in lines[start:]:
        if not line.startswith("#"):
            break
        block.append(line[1:].lstrip())
    raw = tomllib.loads("\n".join(block))
    values = raw["models"]["ollama"]
    options = values.pop("options", {})
    profile = ModelProfile(name="ollama", **values, options=options)
    expected = ModelProfile(name="ollama", model="qwen3:14b", **presets.materialize(presets.API_PRESETS["ollama"]))
    for field in ("adapter", "base_url", "api_key_env", "structured", "max_context", "max_output",
                  "timeout_s", "options"):
        assert getattr(profile, field) == getattr(expected, field), field


def test_loading_never_reads_or_persists_presets(tmp_path: Path):
    from lecture_analyzer.config import load_config

    path = tmp_path / "config.toml"
    path.write_text("""
[models.deepseek]
adapter = "openai_compat"
model = "m"
base_url = "https://api.deepseek.com"
api_key_env = "DEEPSEEK_API_KEY"
""", encoding="utf-8")
    cfg = load_config(path)
    profile = cfg.profile("deepseek")
    # 加载不读预设：不补 stream / max_tokens_param，旧值（默认值）不被预设覆盖
    assert profile.options == {}
    assert profile.max_output == 16_000 and profile.max_context == 128_000
    assert not hasattr(profile, "preset")
    assert not hasattr(cfg, "preset")

    # 已写进配置的用户值（含国产预设相关字段）加载时不得被预设覆盖
    path.write_text("""
[models.qwen]
adapter = "openai_compat"
model = "qwen-plus"
base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
max_context = 64000
max_output = 4096

[models.qwen.options]
max_tokens_param = "max_tokens"
""", encoding="utf-8")
    user = load_config(path).profile("qwen")
    assert (user.max_context, user.max_output) == (64_000, 4_096)
    assert user.options["max_tokens_param"] == "max_tokens"

    # TOML 里手写 preset 只会被当作未知键剥离并出 hint，不进入档案
    path.write_text("""
[models.deepseek]
adapter = "openai_compat"
model = "m"
base_url = "https://api.deepseek.com"
api_key_env = "DEEPSEEK_API_KEY"
preset = "deepseek"
""", encoding="utf-8")
    reloaded = load_config(path)
    assert "preset" not in reloaded.profile("deepseek").model_dump()
    hints = [i for i in reloaded.issues() if i.code == "config.unknown_field"]
    assert len(hints) == 1 and hints[0].field == "models.deepseek.preset"
    assert reloaded.profile("deepseek").options == {}


def test_harness_presets_moved_and_config_edit_delegates():
    from lecture_analyzer import config_edit

    for kind in ("claude-code", "antigravity", "deepseek-harness", "codex", "custom-acp"):
        raw = config_edit.harness_preset(kind)
        preset = presets.harness_preset(kind)
        assert raw == preset.as_dict()
        assert raw["base_name"] == preset.base_name
        assert "kind" not in raw
    with pytest.raises(config_edit.ConfigError, match="不支持的本机 Harness"):
        config_edit.harness_preset("bogus")
    with pytest.raises(KeyError):
        presets.harness_preset("bogus")
