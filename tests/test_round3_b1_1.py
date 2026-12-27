"""第三轮第 1 批 B1-1 测试：D-1 防密钥误发与端点如实显示、欢迎页顺序、单模型快速配置、页内获取可用型号。"""

from __future__ import annotations

from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

from lecture_analyzer import cli, cli_common, cli_materials
from lecture_analyzer.cli import app
from lecture_analyzer.config import load_config
from lecture_analyzer.llm import LLMError
from lecture_analyzer.llm.openai_compat import OpenAICompatProvider
from lecture_analyzer.web import settings_page

from .conftest import make_profile
from .test_web import _post
from .test_web_analysis import _client


# ---------- D-1：openai_compat 非 OpenAI 档案空 base_url 防误发与如实展示 ----------


def test_d1_non_openai_compat_with_empty_base_url_raises_before_request(monkeypatch):
    """D-1 回归：gemini / deepseek 等非 OpenAI 的 openai_compat 档案未填 base_url 时，必须在发请求前抛 LLMError。"""
    monkeypatch.setenv("GEMINI_API_KEY", "fake-google-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-ds-key")
    monkeypatch.delenv("GEMINI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

    gemini = make_profile(
        name="gemini",
        adapter="openai_compat",
        model="gemini-2.5-flash",
        api_key_env="GEMINI_API_KEY",
        base_url=None,
        base_url_env="GEMINI_BASE_URL",
    )
    with pytest.raises(LLMError, match="接口地址|/v1"):
        OpenAICompatProvider(gemini)

    deepseek = make_profile(
        name="deepseek",
        adapter="openai_compat",
        model="deepseek-chat",
        api_key_env="DEEPSEEK_API_KEY",
        base_url=None,
    )
    with pytest.raises(LLMError, match="接口地址|/v1"):
        OpenAICompatProvider(deepseek)


def test_d1_gpt_and_openai_base_url_remain_usable(monkeypatch):
    """D-1 不误伤：直连 OpenAI 的 gpt 档案、以及使用 OPENAI_BASE_URL 的配置行为保持不变。"""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-test")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

    gpt = make_profile(
        name="gpt",
        adapter="openai_compat",
        model="gpt-4o",
        api_key_env="OPENAI_API_KEY",
        base_url=None,
        base_url_env="OPENAI_BASE_URL",
    )
    assert not gpt.requires_explicit_base_url
    assert not gpt.missing_base_url
    assert "api.openai.com" in gpt.endpoint_label()
    provider = OpenAICompatProvider(gpt)
    assert provider._client is not None

    # 通过 OPENAI_BASE_URL 使用留空地址的兼容档案时放行，endpoint_label 注明来自 OPENAI_BASE_URL
    monkeypatch.setenv("OPENAI_BASE_URL", "https://my-proxy.example/v1")
    monkeypatch.setenv("CUSTOM_KEY", "sk-custom")
    custom = make_profile(
        name="my-proxy",
        adapter="openai_compat",
        model="gemini-2.5-flash",
        api_key_env="CUSTOM_KEY",
        base_url=None,
    )
    assert not custom.missing_base_url
    assert custom.endpoint_label() == "https://my-proxy.example/v1（来自 OPENAI_BASE_URL）"
    assert OpenAICompatProvider(custom)._client is not None


def test_d1_cli_models_does_not_label_gemini_as_official(example_config: Path, monkeypatch):
    """D-1 回归：lec models 中未填地址的 gemini 不能显示为「官方」，gpt 如实显示 OpenAI 官方。"""
    monkeypatch.delenv("GEMINI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    console = Console(width=220)
    for module in (cli, cli_common, cli_materials):
        monkeypatch.setattr(module, "console", console)

    result = CliRunner().invoke(app, ["models", "--config", str(example_config)])
    assert result.exit_code == 0, result.output
    gemini_line = next(line for line in result.output.splitlines() if "gemini" in line and "openai_compat" in line)
    gpt_line = next(line for line in result.output.splitlines() if "gpt" in line and "openai_compat" in line)
    assert "官方" not in gemini_line
    assert "/v1" in gemini_line
    assert "api.openai.com" in gpt_line


def test_d1_settings_page_does_not_say_direct_official_for_gemini(m1_env, monkeypatch):
    """D-1 回归：设置页对 gemini / gpt 按适配器如实显示地址提示，不写「留空直连官方接口」。"""
    monkeypatch.delenv("GEMINI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    client = _client(m1_env)
    html = client.get("/settings").text

    g_start = html.index('id="model-gemini"')
    g_card = html[g_start:html.index("</article>", g_start)]
    assert "留空直连官方接口" not in g_card
    assert "/v1" in g_card

    gpt_start = html.index('id="model-gpt"')
    gpt_card = html[gpt_start:html.index("</article>", gpt_start)]
    assert "api.openai.com" in gpt_card


# ---------- C-1 / B-1：欢迎页顺序、单表单保存、单模型快速配置、页内获取可用型号 ----------


def test_welcome_page_puts_guide_first_and_opens_add_account(m1_env):
    """第一次用时引导在最上面、「加一个」展开着；平时没有引导、收着。"""
    client = _client(m1_env)
    welcome_html = client.get("/settings?welcome=1").text
    assert welcome_html.index('id="welcome-guide"') < welcome_html.index('id="models"') < welcome_html.index('id="appearance"')

    normal_html = client.get("/settings").text
    assert '<details class="fold" id="add-account" open>' in welcome_html
    assert 'id="welcome-guide"' not in normal_html and '<details class="fold" id="add-account">' in normal_html


def test_single_form_can_save_model_url_and_key_together(m1_env, memory_keyring, monkeypatch):
    """同一表单支持同时保存型号、地址与密钥；留空密钥框时保留旧密钥。"""
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_BASE_URL", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    client = _client(m1_env)

    resp = _post(
        client, "/settings/models/gemini",
        model="gemini-2.5-pro", base_url="https://relay.example/v1", key="secret-once",
    )
    assert resp.status_code == 303
    assert memory_keyring.store == {("lecture-analyzer", "GEMINI_API_KEY"): "secret-once"}
    assert client.app.state.cfg.profile("gemini").model == "gemini-2.5-pro"

    # 再次保存但不填密钥：旧密钥不变
    _post(client, "/settings/models/gemini", model="gemini-2.5-flash", base_url="https://relay.example/v1", key="")
    assert memory_keyring.store == {("lecture-analyzer", "GEMINI_API_KEY"): "secret-once"}
    assert client.app.state.cfg.profile("gemini").model == "gemini-2.5-flash"


def test_quick_single_model_applies_compatible_steps_and_keeps_comments(m1_env, monkeypatch):
    """单模型快速配置一键套用全部兼容步骤，保留 config.toml 注释，能力不满足的步骤跳过并提示。"""
    monkeypatch.delenv("CLAUDE_MODEL", raising=False)
    client = _client(m1_env)
    # claude 支持 vision，能覆盖全部 10 个步骤
    resp = _post(client, "/settings/steps/quick", profile="claude")
    assert resp.status_code == 303
    cfg = load_config(m1_env.cfg.root / "config.toml")
    assert all(val == "claude" for val in cfg.steps.values())
    raw_toml = (m1_env.cfg.root / "config.toml").read_text(encoding="utf-8")
    assert "# 每一步用哪个模型档案" in raw_toml and "# 考前报告" in raw_toml

    # deepseek 不支持 vision：保存型号后快速套用应跳过 page_digest 并提示
    _post(client, "/settings/models/deepseek", model="deepseek-chat", base_url="https://api.deepseek.com")
    resp2 = _post(client, "/settings/steps/quick", profile="deepseek")
    page = client.get(resp2.headers["location"]).text
    assert "没有交给它" in page and "识别课件和资料" in page
    cfg2 = load_config(m1_env.cfg.root / "config.toml")
    assert cfg2.steps["extract"] == "deepseek" and cfg2.steps["page_digest"] == "claude"


def test_fetch_remote_models_json_and_form_fallback(m1_env, monkeypatch):
    """页内获取可用型号接口同时支持 AJAX JSON 和无 JS 表单降级，并透传未保存的 base_url。"""
    seen: list[str | None] = []

    def fake_list(profile):
        seen.append(profile.resolved_base_url())
        return ["gemini-2.5-flash", "gemini-2.5-pro"]

    monkeypatch.setattr(settings_page, "list_remote_models", fake_list)
    client = _client(m1_env)
    csrf = client.app.state.csrf_token

    # AJAX JSON 请求
    resp = client.post(
        "/settings/models/gemini/remote",
        data={"csrf": csrf, "base_url": "https://preview.example/v1"},
        headers={"Accept": "application/json"},
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "models": ["gemini-2.5-flash", "gemini-2.5-pro"], "fix": None}
    assert seen[-1] == "https://preview.example/v1"

    # 无 JS 降级表单提交
    resp_html = _post(client, "/settings/models/gemini/remote", base_url="https://preview.example/v1")
    assert resp_html.status_code == 303
    assert "gemini-2.5-flash" in client.get(resp_html.headers["location"]).text
