from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from lecture_analyzer.llm import ImagePart, LLMError, RefusalError, TextPart, TruncatedOutputError, Usage
from lecture_analyzer.llm.anthropic_adapter import FALLBACK_BETA, AnthropicProvider

from .conftest import make_profile


class Answer(BaseModel):
    answer: str


def _message(stop_reason="end_turn", text='{"answer": "x"}'):
    return SimpleNamespace(
        stop_reason=stop_reason,
        stop_details=SimpleNamespace(category="cyber"),
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
        usage=SimpleNamespace(
            input_tokens=100, output_tokens=20, cache_read_input_tokens=50, cache_creation_input_tokens=10
        ),
    )


class StubStream:
    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self.message


class StubMessages:
    def __init__(self, message):
        self.message = message
        self.calls = []

    def stream(self, **kwargs):
        self.calls.append(kwargs)
        return StubStream(self.message)


def _provider(message=None, **profile_overrides):
    message = message or _message()
    client = SimpleNamespace(messages=StubMessages(message), beta=SimpleNamespace(messages=StubMessages(message)))
    values = {"adapter": "anthropic", "model": "claude-opus-5-5", "vision": True, "supports_effort": True}
    values.update(profile_overrides)
    return AnthropicProvider(make_profile(**values), client=client), client


def test_refusal_fallback_enabled_by_default():
    provider, client = _provider()
    provider.generate_text([TextPart("你好")])
    kwargs = client.beta.messages.calls[0]
    assert kwargs["betas"] == [FALLBACK_BETA] and kwargs["fallbacks"] == "default"
    assert client.messages.calls == []


def test_refusal_fallback_can_be_disabled():
    provider, client = _provider(options={"refusal_fallback": False})
    provider.generate_text([TextPart("你好")])
    assert "betas" not in client.messages.calls[0]


def test_refusal_fallback_skipped_for_relay():
    provider, client = _provider(base_url="https://relay.example/")
    provider.generate_text([TextPart("你好")])
    assert "fallbacks" not in client.messages.calls[0] and client.beta.messages.calls == []


def test_refusal_fallback_skipped_when_env_points_to_relay(monkeypatch):
    """C-13：档案 base_url 留空、仅由 ANTHROPIC_BASE_URL 指向中转站时，实际请求地址也算中转。"""
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://relay.example/")
    provider, client = _provider()
    provider.generate_text([TextPart("你好")])
    assert client.beta.messages.calls == []
    kwargs = client.messages.calls[0]
    assert "betas" not in kwargs and "fallbacks" not in kwargs


def test_refusal_fallback_enabled_for_official_env(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com/")
    provider, client = _provider()
    provider.generate_text([TextPart("你好")])
    assert client.beta.messages.calls[0]["betas"] == [FALLBACK_BETA]
    assert client.messages.calls == []


def test_schema_and_effort_go_into_output_config():
    provider, client = _provider()
    result = provider.generate_structured([TextPart("问题")], Answer, system="系统", effort="medium")
    kwargs = client.beta.messages.calls[0]
    assert kwargs["system"] == "系统"
    assert kwargs["output_config"]["effort"] == "medium"
    assert kwargs["output_config"]["format"]["type"] == "json_schema"
    assert "answer" in kwargs["output_config"]["format"]["schema"]["properties"]
    assert result.output.answer == "x"


def test_usage_includes_cached_input():
    provider, _ = _provider()
    assert provider.generate_text([TextPart("你好")]).usage == Usage(160, 20, 50)


def test_image_becomes_base64_block():
    provider, client = _provider()
    provider.generate_text([ImagePart(b"abc", "image/png")])
    block = client.beta.messages.calls[0]["messages"][0]["content"][0]
    assert block["source"] == {"type": "base64", "media_type": "image/png", "data": "YWJj"}


@pytest.mark.parametrize(("stop_reason", "error_type", "pattern"), [
    ("refusal", RefusalError, "拒绝"),
    ("max_tokens", TruncatedOutputError, "截断"),
])
def test_abnormal_stop_raises(stop_reason, error_type, pattern):
    provider, _ = _provider(_message(stop_reason=stop_reason))
    with pytest.raises(error_type, match=pattern) as info:
        provider.generate_text([TextPart("你好")])
    assert info.value.usage.output_tokens == 20


def test_refusal_is_a_refusal_error_with_category():
    """拒答要单独分类：FallbackProvider 靠它决定换下一个模型（实测病毒学第 4 讲 category=bio）。"""
    from lecture_analyzer.llm import RefusalError

    provider, _ = _provider(_message(stop_reason="refusal"))
    with pytest.raises(RefusalError, match="拒绝") as info:
        provider.generate_text([TextPart("你好")])
    assert info.value.category == "cyber"  # _message() 的 stop_details
    assert info.value.usage.output_tokens == 20


def test_refusal_without_fallback_configured_explains_what_to_do():
    provider, _ = _provider(_message(stop_reason="refusal"))
    with pytest.raises(LLMError) as info:
        provider.generate_text([TextPart("你好")])
    assert "options.fallback" in str(info.value)

    provider, _ = _provider(_message(stop_reason="refusal"), fallback_profile=make_profile(name="gpt"))
    with pytest.raises(LLMError) as info:
        provider.generate_text([TextPart("你好")])
    assert "options.fallback" not in str(info.value)  # 已经配了备用模型，不用再提示



def test_stream_interrupted_is_retried_and_api_errors_are_reported(monkeypatch):
    import anthropic
    import httpx

    from lecture_analyzer.llm import base

    monkeypatch.setattr(base, "RETRY_DELAYS", (0, 0))
    request = httpx.Request("POST", "https://relay.example/v1/messages")

    class Flaky(StubMessages):
        def __init__(self, message, failures):
            super().__init__(message)
            self.failures = failures

        def stream(self, **kwargs):
            self.calls.append(kwargs)
            if self.failures:
                raise self.failures.pop(0)
            return StubStream(self.message)

    dropped = anthropic.APIConnectionError(request=request)
    import httpx2

    # SDK 用 httpx2 发请求（M4 验收：按 httpx 的异常类判断漏掉了这个断线）
    cut_off = httpx2.RemoteProtocolError("peer closed connection without sending complete message body")
    flaky = Flaky(_message(), [dropped, cut_off])
    client = SimpleNamespace(messages=flaky, beta=SimpleNamespace(messages=flaky))
    provider = AnthropicProvider(make_profile(adapter="anthropic", model="claude-opus-5-5", base_url="https://relay.example"),
                                 client=client)
    assert provider.generate_structured([TextPart("问题")], Answer).output.answer == "x" and len(flaky.calls) == 3

    overloaded = anthropic.OverloadedError("Overloaded", response=httpx.Response(529, request=request), body=None)
    flaky.failures = [overloaded]  # 服务端过载：等一会儿重发
    flaky.calls.clear()
    assert provider.generate_text([TextPart("问题")]).output and len(flaky.calls) == 2

    invalid = anthropic.BadRequestError("Bad request", response=httpx.Response(400, request=request), body=None)
    flaky.failures = [invalid]
    flaky.calls.clear()
    with pytest.raises(LLMError, match="请求失败：BadRequestError"):
        provider.generate_text([TextPart("问题")])
    assert len(flaky.calls) == 1


def test_relay_refusal_from_anthropic_endpoint_is_refusal():
    """中转站的 Anthropic 接口同样可能把拒答透传成 400「claude refusal (bio)」：要认成 RefusalError 才能换模型。"""
    import anthropic
    import httpx

    from lecture_analyzer.llm import RefusalError

    request = httpx.Request("POST", "https://relay.example/v1/messages")
    body = {"error": {"message": "claude refusal (bio)", "type": "invalid_request_error"}}
    refused = anthropic.BadRequestError(f"Error code: 400 - {body}", response=httpx.Response(400, request=request),
                                        body=body)

    class Refusing(StubMessages):
        def stream(self, **kwargs):
            self.calls.append(kwargs)
            raise refused

    messages = Refusing(_message())
    client = SimpleNamespace(messages=messages, beta=SimpleNamespace(messages=messages))
    provider = AnthropicProvider(make_profile(adapter="anthropic", model="claude-opus-5-5", base_url="https://relay.example"),
                                 client=client)
    with pytest.raises(RefusalError) as info:
        provider.generate_text([TextPart("问题")])
    assert info.value.category == "bio" and len(messages.calls) == 1


@pytest.mark.parametrize(("structured", "native"), [
    ("native", True), ("json_schema", True), ("json_object", True), ("prompt", False),
])
def test_structured_effective_table_controls_output_format(structured, native):
    """C-7：Anthropic 只有生效值为 native 才发 output_config.format；prompt 把 schema 写进 system。"""
    provider, client = _provider(structured=structured)
    provider.generate_structured([TextPart("问题")], Answer, system="系统")
    kwargs = client.beta.messages.calls[0]
    if native:
        assert kwargs["output_config"]["format"]["type"] == "json_schema"
        assert kwargs["system"] == "系统"
    else:
        assert "format" not in kwargs.get("output_config", {})
        assert "系统" in kwargs["system"] and "output_schema" in kwargs["system"]
