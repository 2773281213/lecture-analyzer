"""本地大模型最小适配（L1～L4）：Ollama / LM Studio 等本机 OpenAI 兼容服务。

- A：本机回环地址免密放行、D-1 防护不变，设置页 / 课程与任务页 / lec models / lec doctor 的「就绪」与实际调用一致；
- B：options.extra_body 透传、options.include_usage = false；
- C：只剥离响应开头已经闭合的 <think>…</think>，没闭合时报错并走纠错重试；
- D：用标准库 ThreadingHTTPServer 在 127.0.0.1 随机端口模拟 Ollama，走真实的 openai SDK 网络栈（探活、列型号、
  流式、结构化输出），不访问任何外网；
- E：config.example.toml 的注释态 [models.ollama] 范例可以直接取消注释使用，长讲按本地模型的上下文分段。
"""

from __future__ import annotations

import json
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel
from rich.console import Console
from typer.testing import CliRunner

from lecture_analyzer import cli, cli_common, cli_materials, config_edit, dataflow, doctor
from lecture_analyzer.cli import app as cli_app
from lecture_analyzer.config import load_config
from lecture_analyzer.credentials import set_secret
from lecture_analyzer.llm import LLMError, ModelProfile, StructuredOutputError, TextPart, Usage, create_provider
from lecture_analyzer.llm import base as llm_base
from lecture_analyzer.llm.base import extract_json_text
from lecture_analyzer.llm.openai_compat import OpenAICompatProvider
from lecture_analyzer.llm.probe import check_capabilities, list_remote_models, ping
from lecture_analyzer.pipeline.memory import input_budget, plan_windows
from lecture_analyzer.web import create_app, settings_page, views

from .conftest import REPO_ROOT, FakeProvider, make_profile
from .test_openai_compat import StubCompletions, _chunk, _completion, _Stream
from .test_web import BASE

KEY_ENV = "LEC_TEST_LOCAL_KEY"
LOCAL_URL = "http://127.0.0.1:11434/v1"
EXTRA_BODY = {"options": {"num_ctx": 32768}, "keep_alive": "1m"}
THINK_REPLY = '<think>先打个草稿：{"wrong": 1}，再想想格式</think>\n{"ok": true}'


class _Ok(BaseModel):
    ok: bool


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """不受开发机上的密钥、接口地址和代理设置影响。"""
    for name in (KEY_ENV, "OPENAI_API_KEY", "DASHSCOPE_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_BASE_URL",
                 "GOOGLE_GEMINI_BASE_URL", "GEMINI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    # httpx 会读取代理环境变量和 Windows 系统代理，且不会自动绕过 127.0.0.1；测试里明确直连本机桩服务
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")


@pytest.fixture
def wide_console(monkeypatch):
    """rich 在非终端下默认只有 80 列，表格会换行，放宽以便按行断言。"""
    console = Console(width=240)
    for module in (cli, cli_common, cli_materials):
        monkeypatch.setattr(module, "console", console)


# ---------- A：本机免密、D-1 防护与全站就绪判断一致 ----------


@pytest.mark.parametrize("url", [LOCAL_URL, "http://localhost:1234/v1", "http://[::1]:11434/v1",
                                 "http://LocalHost:8080/v1"])
@pytest.mark.parametrize("key_env", ["", "OPENAI_API_KEY", KEY_ENV])
def test_local_loopback_profile_works_without_api_key(url, key_env):
    profile = make_profile(base_url=url, api_key_env=key_env)
    assert profile.is_local_endpoint and profile.allows_empty_api_key and profile.has_usable_auth
    assert profile.required_api_key() == "local"
    assert OpenAICompatProvider(profile)._client.api_key == "local"  # openai SDK 要求非空密钥，用占位串


def test_local_endpoint_from_openai_base_url_env(monkeypatch):
    """档案没填地址、OPENAI_BASE_URL 指向本机：openai SDK 会请求本机，同样免密。"""
    monkeypatch.setenv("OPENAI_BASE_URL", LOCAL_URL)
    gpt = make_profile(name="gpt", api_key_env="OPENAI_API_KEY", base_url_env="OPENAI_BASE_URL")
    shared = make_profile(name="shared", api_key_env=KEY_ENV)
    for profile in (gpt, shared):
        assert profile.request_url() == LOCAL_URL
        assert profile.is_local_endpoint and profile.required_api_key() == "local"


def test_local_profile_prefers_configured_real_key_when_present(monkeypatch):
    """本机鉴权网关（LiteLLM、OneAPI、SSH 隧道）配了真实密钥时照常发送真实密钥。"""
    profile = make_profile(base_url="http://127.0.0.1:4000/v1", api_key_env=KEY_ENV)
    monkeypatch.setenv(KEY_ENV, "sk-env-gateway")
    assert profile.required_api_key() == "sk-env-gateway"
    set_secret(KEY_ENV, "sk-credential-gateway")  # 凭据管理器里的优先
    assert profile.required_api_key() == "sk-credential-gateway"
    assert OpenAICompatProvider(profile)._client.api_key == "sk-credential-gateway"


@pytest.mark.parametrize("url", ["https://api.deepseek.com", "https://relay.example/v1", "http://192.168.1.20:8000/v1",
                                 "http://10.0.0.8:11434/v1", "http://127.0.0.1.evil.example/v1",
                                 "http://localhost.example/v1"])
def test_non_local_profile_still_enforces_api_key(url):
    profile = make_profile(base_url=url, api_key_env=KEY_ENV)
    assert not profile.is_local_endpoint and not profile.allows_empty_api_key and not profile.has_usable_auth
    with pytest.raises(LLMError, match="缺少密钥"):
        profile.required_api_key()
    with pytest.raises(LLMError, match="缺少密钥"):
        OpenAICompatProvider(profile)


def test_lan_server_needs_explicit_opt_in_and_is_not_labelled_local():
    """局域网其他机器上的无鉴权服务：必须显式 allow_empty_key = true，不能只靠留空密钥变量。"""
    url = "http://192.168.1.20:8000/v1"
    implicit = make_profile(base_url=url, api_key_env="")
    assert not implicit.is_local_endpoint and not implicit.allows_empty_api_key
    with pytest.raises(LLMError, match="缺少密钥"):
        implicit.required_api_key()

    for profile in (make_profile(base_url=url, api_key_env=KEY_ENV, options={"allow_empty_key": True}),
                    make_profile(base_url=url, api_key_env="", options={"allow_empty_key": True})):
        assert not profile.is_local_endpoint and profile.allows_empty_api_key
        assert profile.required_api_key() == "local"
        assert dataflow.is_relay(profile) and not dataflow.is_local(profile)  # 数据去向如实标出内网地址


def test_d1_guard_unchanged_without_base_url():
    """D-1：档案没填地址、也没有 OPENAI_BASE_URL 时请求会发往 api.openai.com，绝不放行占位密钥。"""
    no_key_env = make_profile(api_key_env="")
    assert no_key_env.missing_base_url and not no_key_env.allows_empty_api_key
    with pytest.raises(LLMError, match="缺少密钥"):
        OpenAICompatProvider(no_key_env)

    opted_in = make_profile(api_key_env=KEY_ENV, options={"allow_empty_key": True})
    assert opted_in.missing_base_url and not opted_in.allows_empty_api_key

    official = make_profile(api_key_env="OPENAI_API_KEY", options={"allow_empty_key": True})
    assert not official.missing_base_url and not official.allows_empty_api_key  # 官方接口一定要密钥
    with pytest.raises(LLMError, match="缺少密钥"):
        official.required_api_key()

    explicit_official = make_profile(api_key_env="", base_url="https://api.openai.com/v1")
    assert not explicit_official.allows_empty_api_key  # 显式省略密钥也不能把占位符发往官方
    with pytest.raises(LLMError, match="缺少密钥"):
        explicit_official.required_api_key()

    # 其他接入方式不受影响：指向本机也照常要密钥
    claude = make_profile(adapter="anthropic", base_url="http://127.0.0.1:8080", api_key_env=KEY_ENV)
    assert not claude.allows_empty_api_key
    with pytest.raises(LLMError, match="缺少密钥"):
        create_provider(claude)


def test_invalid_key_env_name_is_not_silently_bypassed():
    """密钥变量名不合法是配置错误：本机地址也不放行，设置页与实际调用一致。"""
    profile = make_profile(base_url=LOCAL_URL, api_key_env="bad-name")
    assert profile.is_local_endpoint and not profile.allows_empty_api_key and not profile.has_usable_auth
    row = settings_page._profile_row("bad", profile)
    assert row["key_invalid"] and not row["ready"]
    with pytest.raises(LLMError, match="缺少密钥"):
        profile.required_api_key()


# ---------- A2：发布前安全边界核查 ----------


@pytest.mark.parametrize("url", ["http://127.0.0.1.evil.com/v1", "http://localhost.example.org/v1"])
@pytest.mark.parametrize("key_env", ["", "OPENAI_API_KEY", KEY_ENV])
def test_public_lookalike_hosts_never_bypass_api_key(url, key_env):
    """主机名后缀相似不等于本机：无论密钥变量怎么填，都不能被自动免密。"""
    profile = make_profile(base_url=url, api_key_env=key_env)
    assert not profile.is_local_endpoint
    assert not profile.allows_empty_api_key
    assert not profile.has_usable_auth
    with pytest.raises(LLMError, match="缺少密钥"):
        profile.required_api_key()
    with pytest.raises(LLMError, match="缺少密钥"):
        OpenAICompatProvider(profile)


@pytest.mark.parametrize("url, local", [
    ("http://LOCALHOST:11434/v1", True),
    ("http://[::1]:11434/v1", True),
    # userinfo 不改变真正的主机：目标仍是本机 127.0.0.1，按回环地址处理。
    ("http://user@127.0.0.1/v1", True),
    # 0.0.0.0 是监听通配地址，不保证客户端连接本机；127.0.0.2 与 IPv4 映射地址也不在最小精确白名单里。
    ("http://0.0.0.0:11434/v1", False),
    ("http://127.0.0.2/v1", False),
    ("http://[::ffff:127.0.0.1]/v1", False),
])
def test_loopback_allowlist_is_exact_and_conservative(url, local):
    """只放行明确的三个回环主机名；边界写法宁可多要一次密钥。"""
    profile = make_profile(base_url=url, api_key_env="")
    assert profile.is_local_endpoint is local
    assert profile.allows_empty_api_key is local
    if local:
        assert profile.required_api_key() == "local"
        assert OpenAICompatProvider(profile)._client.api_key == "local"
    else:
        assert not profile.has_usable_auth
        with pytest.raises(LLMError, match="缺少密钥"):
            profile.required_api_key()
        with pytest.raises(LLMError, match="缺少密钥"):
            OpenAICompatProvider(profile)


def test_openai_base_url_env_local_is_keyless_but_external_is_not(monkeypatch):
    """没有档案地址时，OPENAI_BASE_URL 指向本机可免密；指向外部地址必须照常要密钥。"""
    profile = make_profile(api_key_env="")
    monkeypatch.setenv("OPENAI_BASE_URL", LOCAL_URL)
    assert profile.request_url() == LOCAL_URL and profile.is_local_endpoint
    assert profile.allows_empty_api_key and profile.has_usable_auth
    assert profile.required_api_key() == "local"

    monkeypatch.setenv("OPENAI_BASE_URL", "https://relay.example/v1")
    assert profile.request_url() == "https://relay.example/v1" and not profile.is_local_endpoint
    assert not profile.allows_empty_api_key and not profile.has_usable_auth
    with pytest.raises(LLMError, match="缺少密钥"):
        profile.required_api_key()
    with pytest.raises(LLMError, match="缺少密钥"):
        OpenAICompatProvider(profile)


def test_d1_guard_survives_external_openai_base_url(monkeypatch):
    """D-1：即使用环境变量把默认请求地址改成官方/外部，也不能拿占位密钥发出去。"""
    for key_env in ("", "OPENAI_API_KEY", KEY_ENV):
        for url, missing in (("https://api.openai.com/v1", True), ("https://relay.example/v1", False)):
            monkeypatch.setenv("OPENAI_BASE_URL", url)
            profile = make_profile(api_key_env=key_env)
            # D-1 只约束「密钥不是 OPENAI_API_KEY」的档案；OpenAI 自己的密钥可以走官方地址。
            assert profile.missing_base_url is (missing and key_env != "OPENAI_API_KEY")
            assert not profile.allows_empty_api_key
            assert not profile.has_usable_auth
            with pytest.raises(LLMError, match="缺少密钥"):
                profile.required_api_key()
            with pytest.raises(LLMError, match="缺少密钥"):
                OpenAICompatProvider(profile)


def test_d1_blocks_non_openai_key_even_if_openai_base_url_points_official(monkeypatch):
    """D-1 的真实密钥分支：环境变量指向官方且密钥不是 OPENAI_API_KEY 时，必须在发请求前拦截。"""
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv(KEY_ENV, "sk-not-an-openai-key")
    profile = make_profile(api_key_env=KEY_ENV)
    assert profile.missing_base_url
    assert not profile.allows_empty_api_key
    assert profile.has_usable_auth  # 有真实密钥，但地址仍是错的
    with pytest.raises(LLMError, match="未填写接口地址"):
        OpenAICompatProvider(profile)


def test_d1_explicit_official_base_url_in_profile_still_allowed(monkeypatch):
    """档案里显式填写的官方地址视为用户明确指定，不受 D-1 新分支影响。"""
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv(KEY_ENV, "sk-not-an-openai-key")
    profile = make_profile(base_url="https://api.openai.com/v1", api_key_env=KEY_ENV)
    assert not profile.missing_base_url
    provider = OpenAICompatProvider(profile)
    assert str(provider._client.base_url).rstrip("/") == "https://api.openai.com/v1"


@pytest.mark.parametrize("adapter, env_name", [("anthropic", "ANTHROPIC_BASE_URL"), ("gemini", "GOOGLE_GEMINI_BASE_URL")])
@pytest.mark.parametrize("via_env", [False, True])
def test_non_openai_adapters_never_inherit_local_key_exemption(adapter, env_name, via_env, monkeypatch):
    """anthropic / gemini 即使地址在本机，也仍按各自 SDK 的鉴权规则要求密钥。"""
    local_url = "http://127.0.0.1:8080"
    if via_env:
        monkeypatch.setenv(env_name, local_url)
        profile = make_profile(adapter=adapter, api_key_env="")
    else:
        profile = make_profile(adapter=adapter, base_url=local_url, api_key_env="")
    assert profile.request_url() == local_url and profile.is_local_endpoint
    assert not profile.allows_empty_api_key and not profile.has_usable_auth
    with pytest.raises(LLMError, match="缺少密钥"):
        profile.required_api_key()
    with pytest.raises(LLMError, match="缺少密钥"):
        create_provider(profile)


def _append_boundary_profile(config_path: Path, url: str) -> None:
    with config_path.open("a", encoding="utf-8") as handle:
        handle.write(
            "\n[models.boundary]\n"
            'adapter = "openai_compat"\n'
            'model = "boundary-model"\n'
            f'base_url = "{url}"\n'
            'api_key_env = ""\n'
        )


@pytest.mark.parametrize("url, local", [
    (LOCAL_URL, True),
    ("https://relay.example/v1", False),
])
def test_security_boundary_is_consistent_across_readiness_surfaces(example_config, wide_console, url, local):
    """同一档案在设置页 / 课程任务页 / CLI / doctor / dataflow 与真实调用上的结论一致。"""
    _append_boundary_profile(example_config, url)
    cfg = load_config(example_config)
    cfg.steps["extract"] = "boundary"
    profile = cfg.profile("boundary")

    # 设置页数据
    row = next(item for item in settings_page.settings_view(cfg)["profiles"] if item["name"] == "boundary")
    assert row["ready"] is local
    assert row["key_source"] == ("不需要密钥" if local else "未设置密钥变量")

    # 课程页 / 任务页
    ready = views.ready_profiles(cfg)
    assert ("boundary" in ready) is local

    # lec models
    result = CliRunner().invoke(cli_app, ["models", "--config", str(example_config)])
    assert result.exit_code == 0, result.output
    host = urlsplit(url).hostname or url
    line = next(text for text in result.output.splitlines() if host in text)
    assert ("就绪" in line) is local and (("缺少密钥" in line) is not local)

    # lec doctor
    detail = doctor._profile_check(cfg, online=False).detail
    expected = "boundary：就绪（boundary-model）" if local else "boundary：缺少密钥"
    assert expected in detail

    # dataflow：本机/中转站标记如实，且与 ModelProfile 共用同一定义
    flow = next(item for item in dataflow.data_flow_rows(cfg) if item.step == "extract")
    assert flow.local is local
    assert flow.relay is (not local)
    assert dataflow.is_local(profile) is local

    # 真正的调用路径
    if local:
        assert profile.required_api_key() == "local"
        assert create_provider(profile)._client.api_key == "local"
    else:
        with pytest.raises(LLMError, match="缺少密钥"):
            profile.required_api_key()
        with pytest.raises(LLMError, match="缺少密钥"):
            create_provider(profile)


OLLAMA_PROFILE_TOML = """
[models.ollama]
adapter = "openai_compat"
model = "qwen3:14b"
base_url = "http://127.0.0.1:11434/v1"
api_key_env = ""
structured = "json_object"
max_context = 32768
max_output = 8000
"""


def _local_cfg(config_path: Path, scenario: str):
    """explicit_empty_key：新加一个不设密钥的本机档案；existing_profile_local_url：在设置页把 qwen 的地址改成本机。"""
    if scenario == "explicit_empty_key":
        with config_path.open("a", encoding="utf-8") as handle:
            handle.write(OLLAMA_PROFILE_TOML)
        return load_config(config_path), "ollama"
    return config_edit.set_profile(load_config(config_path), "qwen", "qwen3:14b", LOCAL_URL), "qwen"


@pytest.mark.parametrize("scenario", ["explicit_empty_key", "existing_profile_local_url"])
def test_readiness_converges_across_settings_views_cli_and_doctor(example_config, wide_console, scenario):
    cfg, name = _local_cfg(example_config, scenario)
    profile = cfg.profile(name)
    assert profile.required_api_key() == "local"  # 实际调用：不再报「缺少密钥」

    # 设置页：数据与页面
    row = next(item for item in settings_page.settings_view(cfg)["profiles"] if item["name"] == name)
    assert row["ready"] and not row["key_invalid"]
    if scenario == "explicit_empty_key":
        assert row["key_source"] == "不需要密钥"
    html = TestClient(create_app(cfg), base_url=BASE).get("/settings").text
    card = html[html.index(f'id="model-{name}"'):]
    card = card[:card.index("</article>")]
    assert "本机免密·未验证" in card and "缺少密钥" not in card
    if scenario == "existing_profile_local_url":
        assert "本机免密（可选填）" in card and 'name="key"' in card  # 保留密钥框，鉴权网关可以按需填写

    # 课程页 / 任务页的「还没就绪」提示
    cfg.steps["extract"] = name
    ready = views.ready_profiles(cfg)
    assert name in ready and name not in dict(views.unready_models(cfg, ready))

    # lec models
    result = CliRunner().invoke(cli_app, ["models", "--config", str(example_config)])
    assert result.exit_code == 0, result.output
    line = next(text for text in result.output.splitlines() if "127.0.0.1:11434" in text)
    assert "就绪" in line and "缺少密钥" not in line

    # lec doctor
    assert f"{name}：就绪（qwen3:14b）" in doctor._profile_check(cfg, online=False).detail


def test_dataflow_shares_loopback_definition_with_profile(monkeypatch):
    assert dataflow.LOCAL_HOSTS is llm_base.LOCAL_HOSTS
    cases = [("http://[::1]:11434/v1", True), ("http://LocalHost:1234/v1", True),
             ("http://192.168.1.20:8000/v1", False), ("https://api.deepseek.com", False)]
    for url, local in cases:
        profile = make_profile(base_url=url, api_key_env=KEY_ENV)
        assert dataflow.is_local(profile) == profile.is_local_endpoint == local
    monkeypatch.setenv("OPENAI_BASE_URL", LOCAL_URL)
    shared = make_profile(api_key_env=KEY_ENV)
    assert dataflow.is_local(shared) and shared.is_local_endpoint and not dataflow.is_relay(shared)


# ---------- B：extra_body 透传与 include_usage 开关 ----------


def _stub_provider(*responses, **overrides):
    completions = StubCompletions(*responses)
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return OpenAICompatProvider(make_profile(**overrides), client=client), completions


def test_openai_compat_forwards_extra_body_and_rejects_non_dict():
    provider, completions = _stub_provider(_completion('{"ok": true}'), structured="json_object",
                                           options={"extra_body": EXTRA_BODY})
    assert provider.generate_structured([TextPart("问题")], _Ok).output.ok
    kwargs = completions.calls[0][1]
    assert kwargs["extra_body"] == EXTRA_BODY and kwargs["response_format"] == {"type": "json_object"}
    assert kwargs["extra_body"] is not provider.profile.options["extra_body"]  # 浅拷贝，不让 SDK 改到档案

    provider, completions = _stub_provider(_Stream([_chunk("OK", finish="stop")]),
                                           options={"stream": True, "extra_body": EXTRA_BODY})
    provider.generate_text([TextPart("问题")])
    kwargs = completions.calls[0][1]
    assert kwargs["stream"] is True and kwargs["extra_body"] == EXTRA_BODY

    for options in ({}, {"extra_body": {}}):  # 不填或空表时不带 extra_body
        provider, completions = _stub_provider(_completion('{"ok": true}'), options=options)
        provider.generate_text([TextPart("问题")])
        assert "extra_body" not in completions.calls[0][1]

    from pydantic import ValidationError

    for bad in ("num_ctx=32768", ["num_ctx", 32768], 32768):
        # C-2：ApiOptions 在构造档案时就拒绝非表 extra_body（加载/保存当场暴露）
        with pytest.raises(ValidationError):
            make_profile(options={"extra_body": bad})
        # 绕过校验的旧对象（model_copy）仍由适配器兜底给出清晰报错，不把坏参数发给 SDK
        completions = StubCompletions(_completion('{"ok": true}'))
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        provider = OpenAICompatProvider(
            make_profile().model_copy(update={"options": {"extra_body": bad}}), client=client
        )
        with pytest.raises(LLMError, match=r"options\.extra_body 必须是表"):
            provider.generate_text([TextPart("问题")])
        assert completions.calls == []  # 配置不对时不发请求


def test_openai_compat_stream_can_disable_include_usage():
    usage = SimpleNamespace(prompt_tokens=5, completion_tokens=2, prompt_tokens_details=None)
    provider, completions = _stub_provider(_Stream([_chunk("OK", finish="stop"), _chunk(usage=usage)]),
                                           options={"stream": True})
    assert provider.generate_text([TextPart("问题")]).usage == Usage(5, 2, 0)
    assert completions.calls[0][1]["stream_options"] == {"include_usage": True}  # 默认行为不变

    provider, completions = _stub_provider(_Stream([_chunk("O"), _chunk("K", finish="stop")]),
                                           options={"stream": True, "include_usage": False})
    result = provider.generate_text([TextPart("问题")])
    kwargs = completions.calls[0][1]
    assert kwargs["stream"] is True and "stream_options" not in kwargs
    assert result.output == "OK" and result.usage == Usage(0, 0, 0)


# ---------- C：<think>…</think> 思考块 ----------


def test_extract_json_text_strips_leading_think_blocks_with_draft_json():
    text = '<think>\n先拟草稿 {"ok": false, "draft": 1}\n</think>\n```json\n{"ok": true}\n```'
    assert json.loads(extract_json_text(text)) == {"ok": True}
    several = ' \n<think>第一段 {"ok": false}</think>\n<THINK data-step="2">第二段 {"draft": 2}</Think>{"ok": true}'
    assert json.loads(extract_json_text(several)) == {"ok": True}
    assert llm_base.strip_thinking('<think>想一想</think>\n{"ok": true}') == '{"ok": true}'
    assert llm_base.strip_thinking('{"ok": true}') == '{"ok": true}'


def test_extract_json_text_preserves_literal_think_tags_inside_json_strings():
    literal = '{"note": "大模型输出 <think>推理</think> 后给出答案"}'
    assert extract_json_text(literal) == literal
    assert extract_json_text('<think>先想一想 {"x": 1}</think>' + literal) == literal
    # 思考块不在开头时不动，仍由原有的扫描取出 JSON
    assert extract_json_text('{"ok": true}\n<think>事后补充</think>') == '{"ok": true}'


def test_strip_thinking_handles_bom_whitespace_case_and_multiple_blocks():
    """真实模型输出可能带 UTF-8 BOM；BOM 不是 Python 的 \\s，必须显式处理。"""
    text = ('\ufeff  \n<THINK data-step="1">草稿 {"ok": false}</tHiNk>\n'
            '\ufeff<Think>第二段 {"draft": 2}</THINK>\n\ufeff```json\n{"ok": true}\n```')
    assert json.loads(extract_json_text(text)) == {"ok": True}
    cleaned = llm_base.strip_thinking(text)
    assert not cleaned.startswith(("\ufeff", " ", "\n")) and cleaned.startswith("```json")

    with pytest.raises(ValueError, match="未结束的 <think> 思考块"):
        extract_json_text('\ufeff <think>思考未结束 {"ok": false}')
    with pytest.raises(ValueError, match="未结束的 <think> 思考块"):
        extract_json_text('<think>第一段</think>\n\ufeff<THINK>第二段还没想完 {"ok": false}')


def test_unclosed_think_block_raises_clear_error_and_triggers_retry():
    with pytest.raises(ValueError, match="未结束的 <think> 思考块"):
        extract_json_text('<think>思考未结束 {"ok": false}')
    with pytest.raises(ValueError, match="未结束的 <think> 思考块"):
        extract_json_text('<think>第一段</think>\n<think>第二段还没想完 {"ok": false}')

    provider = FakeProvider(['<think>思考未结束 {"ok": false}', '{"ok": true}'])
    result = provider.generate_structured([TextPart("问题")], _Ok)
    assert result.output.ok is True and len(provider.calls) == 2
    assert "未结束的 <think> 思考块" in provider.calls[1]["parts"][-1].text  # 纠错提示说明了原因

    provider = FakeProvider(["<think>还在想", "<think>还在想"])
    with pytest.raises(StructuredOutputError, match="未结束的 <think> 思考块"):
        provider.generate_structured([TextPart("问题")], _Ok)
    assert len(provider.calls) == 2  # 原有上限就是两次，不应因为思考块多出第三次请求


# ---------- D：127.0.0.1 上的假 Ollama，走真实的 openai SDK ----------


class FakeOllama:
    """在 127.0.0.1 随机端口上模拟 Ollama 的 OpenAI 兼容接口：/v1/models 与 /v1/chat/completions（含 SSE 流式）。"""

    MODELS = ("qwen3:14b", "qwen2.5:7b")
    USAGE = {"prompt_tokens": 12, "completion_tokens": 7, "total_tokens": 19}

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.reject_stream_options = True  # 模拟旧版 llama.cpp / 极简网关：请求里带 stream_options 就返回 400
        self.requests: list[dict[str, Any]] = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(self))
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def chats(self) -> list[dict[str, Any]]:
        return [request for request in self.requests if request["path"] == "/v1/chat/completions"]


def _handler_for(fake: FakeOllama) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 —— 不往测试输出里打访问日志
            pass

        def _record(self, body: Any) -> None:
            fake.requests.append({"method": self.command, "path": self.path.rstrip("/"),
                                  "auth": self.headers.get("Authorization"), "body": body})

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _event(self, payload: dict[str, Any]) -> None:
            self.wfile.write(b"data: " + json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n\n")
            self.wfile.flush()

        def do_GET(self) -> None:  # noqa: N802
            self._record(None)
            if self.path.rstrip("/") != "/v1/models":
                self._send_json(404, {"error": {"message": "not found"}})
                return
            self._send_json(200, {"object": "list", "data": [
                {"id": name, "object": "model", "created": 0, "owned_by": "library"} for name in fake.MODELS]})

        def do_POST(self) -> None:  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            self._record(body)
            reply = fake.reply
            # C-8：能力探针是语义探针，按请求内容返回正确结果；其他请求仍用 THINK_REPLY
            messages_text = json.dumps(body.get("messages") or [], ensure_ascii=False)
            if "17 + 25" in messages_text:
                reply = '{"sum_7f": 42, "sky_k2": "blue"}'
            elif "image_url" in messages_text:
                reply = "RGB"
            elif "input_audio" in messages_text:
                reply = "四八二"
            if self.path.rstrip("/") != "/v1/chat/completions":
                self._send_json(404, {"error": {"message": "not found"}})
            elif not body.get("stream"):
                self._send_json(200, {
                    "id": "chatcmpl-local", "object": "chat.completion", "created": 0, "model": body["model"],
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": reply},
                                 "finish_reason": "stop"}],
                    "usage": fake.USAGE,
                })
            elif "stream_options" in body and fake.reject_stream_options:
                self._send_json(400, {"error": {"message": "unknown field: stream_options",
                                                "type": "invalid_request_error"}})
            else:
                self._stream(body, reply)

        def _stream(self, body: dict[str, Any], reply: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            base = {"id": "chatcmpl-local", "object": "chat.completion.chunk", "created": 0, "model": body["model"]}
            pieces = [reply[i:i + 6] for i in range(0, len(reply), 6)]
            for index, piece in enumerate(pieces):
                delta = {"role": "assistant", "content": piece} if index == 0 else {"content": piece}
                self._event({**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]})
            self._event({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            if (body.get("stream_options") or {}).get("include_usage"):
                self._event({**base, "choices": [], "usage": fake.USAGE})
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    return Handler


@pytest.fixture
def fake_ollama():
    fake = FakeOllama(THINK_REPLY)
    fake.thread.start()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()
    fake.thread.join(timeout=5)


def _ollama_profile(url: str, **overrides: Any) -> ModelProfile:
    """与 config.example.toml 注释范例同款的本机档案（超时调短，测试失败时不久等）。"""
    values: dict[str, Any] = {
        "name": "ollama", "model": "qwen3:14b", "base_url": url, "api_key_env": "", "structured": "json_object",
        "max_context": 32768, "max_output": 8000, "timeout_s": 30,
        "options": {"stream": True, "stream_idle_s": 30, "max_retries": 0, "include_usage": False,
                    "extra_body": EXTRA_BODY},
    }
    values.update(overrides)
    return make_profile(**values)


@pytest.mark.parametrize("key_env", ["", KEY_ENV])
def test_local_server_lists_models_without_api_key(fake_ollama, key_env):
    assert list_remote_models(_ollama_profile(fake_ollama.url, api_key_env=key_env)) == sorted(FakeOllama.MODELS)
    assert fake_ollama.requests[-1]["path"] == "/v1/models"
    assert fake_ollama.requests[-1]["auth"] == "Bearer local"


def test_local_server_stream_extra_body_and_think_pass_in_one_request_each(fake_ollama):
    profile = _ollama_profile(fake_ollama.url)
    ok, detail = ping(profile)
    assert ok, detail
    assert [(item.key, item.status) for item in check_capabilities(profile)] == [
        ("vision", "skipped"), ("audio", "skipped"), ("structured", "ok")]
    result = create_provider(profile).generate_structured([TextPart('请只输出 {"ok": true}')], _Ok)
    assert result.output.ok is True and result.usage == Usage(0, 0, 0)  # 关掉 include_usage 后没有用量

    chats = fake_ollama.chats()
    assert len(chats) == 3  # 探活、能力检测、正式请求各一次：思考块没有触发纠错重试
    for request in chats:
        body = request["body"]
        assert request["auth"] == "Bearer local"
        assert body["stream"] is True and "stream_options" not in body
        assert body["options"] == {"num_ctx": 32768} and body["keep_alive"] == "1m"
    assert chats[1]["body"]["response_format"] == {"type": "json_object"}


def test_local_server_rejecting_stream_options_needs_include_usage_off(fake_ollama):
    profile = _ollama_profile(fake_ollama.url, options={"stream": True, "max_retries": 0})
    with pytest.raises(LLMError, match="400"):
        create_provider(profile).generate_text([TextPart("你好")])
    assert fake_ollama.requests[-1]["body"]["stream_options"] == {"include_usage": True}

    fake_ollama.reject_stream_options = False  # 服务端支持 stream_options 时照常拿到用量
    assert create_provider(profile).generate_text([TextPart("你好")]).usage == Usage(12, 7, 0)


def test_local_server_non_stream_structured_forwards_extra_body(fake_ollama):
    profile = _ollama_profile(fake_ollama.url, options={"max_retries": 0, "extra_body": EXTRA_BODY})
    result = create_provider(profile).generate_structured([TextPart("问题")], _Ok)
    assert result.output.ok is True and result.usage == Usage(12, 7, 0)
    body = fake_ollama.chats()[-1]["body"]
    assert not body.get("stream") and body["options"] == {"num_ctx": 32768} and body["keep_alive"] == "1m"


def test_settings_page_probes_work_against_local_server(example_config, fake_ollama):
    """示例 qwen 显式 streaming：旧网关拒绝 stream_options 时测试失败；关掉 include_usage 后恢复。"""
    cfg = config_edit.set_profile(load_config(example_config), "qwen", "qwen3:14b", fake_ollama.url)
    client = TestClient(create_app(cfg), base_url=BASE)
    data = {"csrf": client.app.state.csrf_token}
    headers = {"Accept": "application/json"}

    remote = client.post("/settings/models/qwen/remote", data=data, headers=headers).json()
    assert remote == {"ok": True, "models": sorted(FakeOllama.MODELS), "fix": None}

    # 旧版 llama.cpp / 极简网关收到 stream_options 返回 400：设置页测试连接应如实失败
    failed = client.post("/settings/models/qwen/test", data=data, headers=headers).json()
    assert failed["ok"] is False
    assert "stream_options" in str(failed) or "400" in str(failed)
    assert any((request.get("body") or {}).get("stream_options") for request in fake_ollama.chats())

    # 在设置里关掉 include_usage 后恢复：测试连接、检测能力、获取可用型号都能用
    cfg2 = config_edit.update_config(cfg, {("models", "qwen", "options", "include_usage"): False})
    client2 = TestClient(create_app(cfg2), base_url=BASE)
    data2 = {"csrf": client2.app.state.csrf_token}
    tested = client2.post("/settings/models/qwen/test", data=data2, headers=headers).json()
    assert tested["ok"] is True, tested
    capabilities = client2.post("/settings/models/qwen/capabilities", data=data2, headers=headers).json()
    assert [item["status"] for item in capabilities["results"]] == ["skipped", "skipped", "ok"]
    assert {request["auth"] for request in fake_ollama.requests} == {"Bearer local"}


# ---------- E：配置范例与长讲分段 ----------


def _uncommented_ollama_block() -> str:
    """取出 config.example.toml 里注释态的 [models.ollama] 范例，去掉每行开头的「# 」。"""
    lines = (REPO_ROOT / "config.example.toml").read_text(encoding="utf-8").splitlines()
    start = lines.index("# [models.ollama]")
    block: list[str] = []
    for line in lines[start:]:
        if not line.startswith("#"):
            break
        block.append(line[2:] if line.startswith("# ") else line[1:])
    return "\n".join(block)


def test_example_config_ollama_block_is_commented_and_valid(example_config):
    assert "ollama" not in load_config(example_config).models  # 默认不启用
    raw = tomllib.loads(_uncommented_ollama_block())["models"]["ollama"]
    profile = ModelProfile(name="ollama", **raw)
    assert profile.adapter == "openai_compat" and profile.base_url == LOCAL_URL
    assert profile.is_local_endpoint and profile.required_api_key() == "local"
    assert profile.options["extra_body"]["options"]["num_ctx"] == profile.max_context
    assert profile.options["extra_body"]["keep_alive"] and profile.options["stream"] is True
    assert profile.timeout_s >= 600 and profile.stream_idle_s >= 300


def test_readme_documents_local_models_honestly():
    """README 要如实写清 7B～14B 与 32B 级本地模型分别适合哪些步骤，避免小模型跑全流程后归咎软件。"""
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    section = readme[readme.index("## 新增模型"):]
    section = section[:section.index("\n## ", 1)]
    assert "Ollama" in section and "LM Studio" in section
    assert "127.0.0.1:11434" in section and "不需要密钥" in section
    assert "7B–14B" in section and "32B" in section
    assert "match" in section and "qa_retrieve" in section and "extract" in section and "integrate" in section
    assert "100% 不出本机" in section and "digest_batch" in section


def test_long_lecture_is_windowed_for_local_context():
    """32K 上下文的本地档案：90 分钟长讲的转写自动分成多段，不会整块塞给本地模型。"""
    profile = make_profile(max_context=32768, max_output=8000)
    sentence = "同学们注意这个受体的作用机制非常重要我们来看第三种情况。"
    lengths = [len(sentence) + 1] * 900  # 约 2.5 万字，相当于 90 分钟的中文授课
    fixed = 3000
    windows = plan_windows(lengths, [0], fixed, profile)
    assert len(windows) > 1
    assert windows[0].start == 0 and windows[-1].end == len(lengths)
    assert all(left.end == right.start for left, right in zip(windows, windows[1:]))
    for window in windows:
        tokens = sum(lengths[window.start:window.end]) * profile.tokens_per_char + fixed
        assert tokens <= input_budget(profile)
