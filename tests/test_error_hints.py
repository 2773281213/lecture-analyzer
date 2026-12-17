"""阶段四 C-14 / C-16 离线测试：地址静态诊断、错误翻译规则与 ping_detailed。"""

from __future__ import annotations

from pathlib import Path

import anthropic
import httpx2
import openai
import pytest

from lecture_analyzer.config import load_config
from lecture_analyzer.llm import probe as probe_module
from lecture_analyzer.llm.base import (
    HarnessChannel,
    LLMError,
    ModelProfile,
    QuotaExhaustedError,
    TruncatedOutputError,
)
from lecture_analyzer.llm.error_hints import (
    RULES,
    diagnose,
    diagnose_base_url,
    structured_fallback,
)
from lecture_analyzer.llm.probe import ping, ping_detailed

from .conftest import make_profile


def _openai_error(status: int, message: str):
    request = httpx2.Request("POST", "https://relay.example/v1/chat/completions")
    payload = {"error": {"message": message}}
    response = httpx2.Response(status, request=request, json=payload)
    return openai.APIStatusError("request failed", response=response, body=payload)


def _anthropic_error(status: int, message: str):
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    payload = {"error": {"message": message}}
    response = httpx2.Response(status, request=request, json=payload)
    return anthropic.APIStatusError("request failed", response=response, body=payload)


def _profile(**overrides) -> ModelProfile:
    values = {
        "name": "p",
        "adapter": "openai_compat",
        "model": "m",
        "base_url": "https://relay.example/v1",
        "api_key_env": "TEST_KEY",
        "options": {"stream": True},
    }
    values.update(overrides)
    return ModelProfile(**values)


# ---------- C-14 地址静态诊断 ----------


@pytest.mark.parametrize(
    ("adapter", "url", "level", "code", "suggested"),
    [
        ("openai_compat", "https://relay.example/chat/completions", "profile_unusable",
         "base_url.chat_completions_suffix", "https://relay.example"),
        ("openai_compat", "https://relay.example", "hint", "base_url.missing_version",
         "https://relay.example/v1"),
        ("openai_compat", "https://api.deepseek.com", None, None, None),
        ("openai_compat", "https://open.bigmodel.cn/api/paas/v4/", None, None, None),
        ("openai_compat", "https://open.bigmodel.cn", None, None, None),
        ("anthropic", "https://relay.example/v1", "hint",
         "base_url.anthropic_v1_suffix", "https://relay.example"),
        ("anthropic", "https://relay.example", None, None, None),
        ("gemini", "https://relay.example/v1beta", "hint",
         "base_url.gemini_version_suffix", ""),
        ("gemini", "https://relay.example/v1", "hint",
         "base_url.gemini_version_suffix", ""),
        ("gemini", "https://relay.example/openai", "hint",
         "base_url.gemini_version_suffix", ""),
        ("gemini", "https://generativelanguage.googleapis.com", None, None, None),
        ("gemini", "https://relay.example", "hint", "base_url.gemini_official_host", ""),
        ("openai_compat", "", None, None, None),
    ],
)
def test_diagnose_base_url_table(adapter, url, level, code, suggested):
    issues = diagnose_base_url(adapter, url)
    if level is None:
        assert issues == []
        return
    assert len(issues) == 1
    issue = issues[0]
    assert (issue.level, issue.code, issue.field, issue.suggested) == (level, code, "base_url", suggested)
    assert issue.message


def test_issues_include_base_url_hint_and_remote_stream_hint(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text("""
[models.remote]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example"
api_key_env = "REMOTE_KEY"

[models.local]
adapter = "openai_compat"
model = "m"
base_url = "http://127.0.0.1:1234/v1"
api_key_env = "LOCAL_KEY"

[models.streamed]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "STREAMED_KEY"

[models.streamed.options]
stream = true
""", encoding="utf-8")
    cfg = load_config(path)
    issues = cfg.issues()
    missing = [i for i in issues if i.code == "base_url.missing_version"]
    assert [i.target for i in missing] == ["remote"]
    assert missing[0].field == "base_url" and missing[0].suggested == "https://relay.example/v1"
    stream_hints = [i for i in issues if i.code == "profile.stream_disabled"]
    assert [i.target for i in stream_hints] == ["remote"]
    assert all(i.field == "options.stream" and i.suggested is True for i in stream_hints)
    assert not [i for i in stream_hints if i.target in ("local", "streamed")]


def test_stream_default_for_openai_compat_stays_false():
    profile = make_profile()
    assert profile.options.get("stream", False) is False


def test_chat_completions_suffix_is_rejected_by_ensure_target_usable():
    from lecture_analyzer.config import AppConfig, ConfigError

    profile = _profile(base_url="https://relay.example/v1/chat/completions")
    cfg = AppConfig(models={"p": profile}, steps={"qa": "p"})
    with pytest.raises(ConfigError, match="chat/completions"):
        cfg.ensure_target_usable(profile)
    with pytest.raises(ConfigError, match="chat/completions"):
        cfg.target_for_step("qa")
    # issues() 仍以 profile_unusable 标出该地址
    issue = next(i for i in cfg.issues() if i.code == "base_url.chat_completions_suffix")
    assert issue.level == "profile_unusable" and issue.target == "p"

    # Anthropic /v1 已降为 hint，不影响执行前检查
    anthropic = make_profile(
        name="anth", adapter="anthropic", model="m", base_url="https://relay.example/v1",
    )
    assert diagnose_base_url("anthropic", anthropic.base_url)[0].level == "hint"
    cfg.ensure_target_usable(anthropic)


def test_issues_gemini_official_mode_reports_sdk_env_host(monkeypatch):
    from lecture_analyzer.config import AppConfig

    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", "https://relay.example")
    profile = make_profile(name="g", adapter="gemini", model="m", structured="native")
    cfg = AppConfig(models={"g": profile})
    issues = [i for i in cfg.issues() if i.code == "base_url.gemini_official_host"]
    assert len(issues) == 1 and issues[0].target == "g" and issues[0].field == "base_url"
    assert "relay.example" in issues[0].message


# ---------- C-16 错误翻译 ----------


@pytest.mark.parametrize(
    ("status", "message", "code", "field", "suggested", "profile_overrides"),
    [
        (401, "Incorrect API key provided", "http.auth", "api_key_env", None, {}),
        (403, "model not available in your region", "http.forbidden", "", None, {}),
        (404, "The model `m` does not exist", "http.model_not_found", "model", None, {}),
        (404, "The requested URL /chat/completions does not exist", "http.not_found_url",
         "base_url", "https://relay.example/v1", {"base_url": "https://relay.example"}),
        (400, "Unsupported parameter: 'max_tokens' is not supported with this model. "
              "Use 'max_completion_tokens' instead.", "param.max_tokens_param",
         "options.max_tokens_param", "max_completion_tokens", {}),
        (400, "This model does not support max_tokens; use max_completion_tokens instead.",
         "param.max_tokens_param", "options.max_tokens_param", "max_completion_tokens", {}),
        (400, "Unknown parameter: 'max_completion_tokens'", "param.max_tokens_param",
         "options.max_tokens_param", "max_tokens",
         {"options": {"stream": True, "max_tokens_param": "max_completion_tokens"}}),
        (400, "max_tokens is too large: 32000 > 16384", "param.max_output",
         "max_output", None, {}),
        (400, "max tokens 32000 exceeds the limit 16384", "param.max_output",
         "max_output", None, {}),
        (400, "response_format json_schema is not supported", "param.structured",
         "structured", "json_object", {"structured": "json_schema"}),
        (400, "response_format json_object is not supported", "param.structured",
         "structured", "prompt", {"structured": "json_object"}),
        (400, "reasoning_effort is not supported", "param.effort",
         "supports_effort", False, {"supports_effort": True}),
        (400, "stream_options is not supported", "param.include_usage",
         "options.include_usage", False, {}),
        (429, "insufficient_quota", "http.quota", "", None, {}),
        (429, "rate limit exceeded", "http.rate_limit", "", None, {}),
        (524, "origin timeout", "http.524", "options.stream", True, {"options": {}}),
        (524, "origin timeout", "http.524_stream", "", None, {}),
    ],
)
def test_diagnose_http_and_param_rules(status, message, code, field, suggested, profile_overrides):
    issue = diagnose(_openai_error(status, message), _profile(**profile_overrides))
    assert issue is not None
    assert (issue.code, issue.field, issue.suggested) == (code, field, suggested)
    assert issue.level == "hint" and issue.message and issue.target == "p"


def test_diagnose_anthropic_beta_and_quota_statuses():
    anthropic_profile = _profile(adapter="anthropic", base_url="https://api.anthropic.com",
                                 options={"refusal_fallback": True})
    issue = diagnose(_anthropic_error(400, "betas and fallbacks are not supported"), anthropic_profile)
    assert issue is not None and issue.code == "param.beta"
    assert issue.field == "options.refusal_fallback" and issue.suggested is False

    quota = diagnose(_openai_error(402, "insufficient balance"), _profile())
    assert quota is not None and quota.code == "http.quota"
    rate = diagnose(_openai_error(429, "too many requests"), _profile())
    assert rate is not None and rate.code == "http.rate_limit"
    assert "重试" not in rate.message and "并发" not in rate.message


_OUTPUT_LIMIT_MESSAGES = (
    "max_tokens is too large: 32000 > 16384",
    "max tokens 32000 exceeds the limit 16384",
    "max_tokens must be at most 4096, model context limit is 8192 tokens",
    "max_tokens exceeds limit; retry after at most 500 milliseconds",
    "max_tokens exceeds limit; retry limit 512 requests per minute",
    "max_tokens exceeds limit; retry at most 3 times",
    "max_tokens exceeds limit; retry limit 60 seconds",
    "max_tokens exceeds limit; retry after > 60 seconds",
    "max_tokens must be less than or equal to 16384",
    "max_tokens at most 16384",
    "max_tokens maximum allowed value of 16384",
    "max_tokens > 16384",
    "max_tokens exceeds the limit 16384; retry after 60 seconds",
)


@pytest.mark.parametrize("message", _OUTPUT_LIMIT_MESSAGES)
def test_output_limit_rule_never_suggests_number(message):
    issue = diagnose(_openai_error(400, message), _profile())
    assert issue is not None
    assert (issue.code, issue.field, issue.suggested) == ("param.max_output", "max_output", None)
    assert issue.message == "输出上限超过了服务允许的值，请调小 max_output（具体上限见下方原始错误）。"


def test_output_limit_rule_ignores_messages_without_output_keyword():
    for message in (
        "retry after at most 500 milliseconds",
        "retry limit 512 requests per minute",
        "retry at most 3 times",
        "retry after > 60 seconds",
    ):
        assert diagnose(_openai_error(400, message), _profile()) is None


def test_diagnose_does_not_misclassify_schema_format_or_plain_billing_429():
    schema = diagnose(
        _openai_error(400, "response_format.json_schema.required: expected an array"),
        _profile(structured="json_schema"),
    )
    assert schema is None
    usage = diagnose(
        _openai_error(400, "stream_options.include_usage must be a boolean"), _profile()
    )
    assert usage is None
    effort = diagnose(
        _openai_error(400, "reasoning_effort must be low or high"), _profile()
    )
    assert effort is None

    billing = diagnose(
        _openai_error(429, "Billing endpoint temporarily unavailable"), _profile()
    )
    assert billing is not None and billing.code == "http.rate_limit"
    assert "重试" not in billing.message and "并发" not in billing.message


def test_diagnose_reads_status_from_cause_chain():
    raw = _openai_error(401, "Incorrect API key provided")
    wrapped = LLMError("模型档案「p」请求失败")
    wrapped.__cause__ = raw
    issue = diagnose(wrapped, _profile())
    assert issue is not None and issue.code == "http.auth"
    assert issue.field == "api_key_env"


def test_diagnose_redacts_secret_before_truncating(monkeypatch):
    secret = "ZZ-" + ("leakchunk0123456789abcdefghijklmnopqrstuvwxyz" * 4) + "-ENDZZ"
    monkeypatch.setenv("TEST_KEY", secret)
    profile = _profile()
    issue = diagnose(_openai_error(401, f"Incorrect API key provided: {secret}"), profile)
    assert issue is not None and issue.code == "http.auth"
    assert secret not in issue.message and "leakchunk" not in issue.message

    class LeakProvider:
        def generate_text(self, parts, **kwargs):
            raise _openai_error(401, f"Incorrect API key provided: {secret}")

    monkeypatch.setattr(probe_module, "create_provider", lambda target: LeakProvider())
    ok, detail, detailed_issue = ping_detailed(profile)
    assert ok is False and detailed_issue is not None and detailed_issue.code == "http.auth"
    assert secret not in detail and "leakchunk" not in detail
    short = ping(profile)
    assert isinstance(short, tuple) and len(short) == 2
    assert secret not in short[1] and "leakchunk" not in short[1]


def test_ping_detailed_returns_three_tuple_and_ping_keeps_two(monkeypatch):
    class OkProvider:
        def generate_text(self, parts, **kwargs):
            from types import SimpleNamespace
            from lecture_analyzer.llm.base import Usage

            return SimpleNamespace(text="OK", usage=Usage(1, 2))

    profile = _profile()
    monkeypatch.setattr(probe_module, "create_provider", lambda target: OkProvider())
    result = ping_detailed(profile)
    assert len(result) == 3 and result[0] is True and result[2] is None
    short = ping(profile)
    assert isinstance(short, tuple) and len(short) == 2 and short[0] is True


def test_diagnose_harness_type_and_classified_text_rules():
    codex = HarnessChannel(name="h", harness="codex", model="m")
    truncated = diagnose(TruncatedOutputError("被截断"), codex)
    assert truncated is not None and truncated.code == "output.truncated"
    assert truncated.field == "max_output" and "CLI" in truncated.message

    claude = HarnessChannel(name="c", harness="claude-code", model="m", max_output=8000)
    native = diagnose(TruncatedOutputError("被截断"), claude)
    assert native is not None and "调大 max_output" in native.message

    quota = diagnose(QuotaExhaustedError("额度用尽", reset_at="2h"), codex)
    assert quota is not None and quota.code == "harness.quota"
    assert quota.field == "fallback" and "2h" in quota.message

    not_logged = diagnose(
        LLMError("本机 Codex 未登录或登录已失效，请先在终端运行 `codex login` 完成登录后重试：401"),
        codex,
    )
    assert not_logged is not None and not_logged.code == "harness.not_logged"
    assert not_logged.field == "" and "codex login" in not_logged.message

    incompatible = diagnose(
        LLMError("本机 Codex CLI 版本可能不兼容（当前版本：1.0）：参数被拒绝（unknown option）"),
        codex,
    )
    assert incompatible is not None and incompatible.code == "harness.cli_incompatible"
    assert incompatible.field == ""


def test_structured_fallback_and_rule_fields_are_mapped():
    assert structured_fallback(_profile(structured="json_schema")) == "json_object"
    assert structured_fallback(_profile(structured="json_object")) == "prompt"
    assert structured_fallback(_profile(structured="prompt")) is None
    assert structured_fallback(_profile(adapter="anthropic", structured="native")) == "prompt"

    from lecture_analyzer.web.settings_page import _FIELD_ANCHORS

    for rule in RULES:
        if rule.field:
            assert rule.field in _FIELD_ANCHORS, rule.code
