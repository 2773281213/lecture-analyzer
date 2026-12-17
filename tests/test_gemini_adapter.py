from types import SimpleNamespace

import pytest
from google.genai import types
from pydantic import BaseModel

from lecture_analyzer.llm import (
    AudioPart, ContentBlockedError, EmptyResponseError, LLMError, TextPart, TruncatedOutputError, Usage,
)
from lecture_analyzer.llm.gemini_adapter import GeminiProvider

from .conftest import make_profile


class Answer(BaseModel):
    answer: str


def _response(finish=types.FinishReason.STOP, candidates=True):
    usage = SimpleNamespace(
        prompt_token_count=100, candidates_token_count=10, thoughts_token_count=5, cached_content_token_count=20
    )
    return SimpleNamespace(
        candidates=[SimpleNamespace(finish_reason=finish)] if candidates else [],
        text='{"answer": "x"}',
        usage_metadata=usage,
        prompt_feedback=SimpleNamespace(block_reason="SAFETY"),
    )


def _provider(response=None, **profile_overrides):
    calls = []

    def generate_content(**kwargs):
        calls.append(kwargs)
        return response or _response()

    values = {"adapter": "gemini", "model": "gemini-test", "audio": True, "vision": True}
    values.update(profile_overrides)
    client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    return GeminiProvider(make_profile(**values), client=client), calls


def test_structured_request_config():
    provider, calls = _provider()
    result = provider.generate_structured([TextPart("问题")], Answer, system="系统", effort="high")
    config = calls[0]["config"]
    assert config.response_mime_type == "application/json"
    assert config.response_schema is Answer
    assert config.system_instruction == "系统"
    assert config.thinking_config is None  # 档案未声明 supports_effort
    assert result.output.answer == "x"


def test_thinking_level_sent_when_supported():
    provider, calls = _provider(supports_effort=True)
    provider.generate_text([TextPart("问题")], effort="medium")
    assert calls[0]["config"].thinking_config.thinking_level == types.ThinkingLevel.MEDIUM


def test_audio_part_is_inline_bytes():
    provider, calls = _provider()
    provider.generate_text([AudioPart(b"flac-bytes", "audio/flac")])
    part = calls[0]["contents"][0]
    assert part.inline_data.mime_type == "audio/flac" and part.inline_data.data == b"flac-bytes"


def test_usage_counts_thoughts_as_output():
    provider, _ = _provider()
    assert provider.generate_text([TextPart("问题")]).usage == Usage(100, 15, 20)


@pytest.mark.parametrize(
    ("response", "error", "pattern"),
    [
        (_response(finish=types.FinishReason.MAX_TOKENS), TruncatedOutputError, "截断"),
        (_response(finish=types.FinishReason.SAFETY), EmptyResponseError, "拦截了这次输出"),
        (_response(finish=types.FinishReason.PROHIBITED_CONTENT), EmptyResponseError, "拦截了这次输出"),
        (_response(finish=types.FinishReason.OTHER), LLMError, "未正常结束"),
        (_response(candidates=False), EmptyResponseError, "没有返回结果"),
    ],
)
def test_abnormal_finish_raises(response, error, pattern):
    provider, _ = _provider(response)
    with pytest.raises(error, match=pattern):
        provider.generate_text([TextPart("问题")])


def test_request_blocked_by_content_filter_is_reported_as_blocked():
    """原生接口在请求阶段拦下输入时也是 400；要和「返回了拦截说明」一样按拦截处理。"""
    from google.genai import errors as genai_errors

    def generate_content(**kwargs):
        raise genai_errors.APIError(
            400, {"error": {"message": "This request was blocked by Gemini's filters"}}, None
        )

    values = {"adapter": "gemini", "model": "gemini-test", "audio": True}
    client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    provider = GeminiProvider(make_profile(**values), client=client)
    with pytest.raises(ContentBlockedError, match="内容审核拦下") as info:
        provider.generate_text([TextPart("问题")])
    assert isinstance(info.value, EmptyResponseError)


def test_other_400_is_still_a_plain_llm_error():
    from google.genai import errors as genai_errors

    def generate_content(**kwargs):
        raise genai_errors.APIError(400, {"error": {"message": "model not found"}}, None)

    values = {"adapter": "gemini", "model": "gemini-test", "audio": True}
    client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    provider = GeminiProvider(make_profile(**values), client=client)
    with pytest.raises(LLMError, match="请求失败") as info:
        provider.generate_text([TextPart("问题")])
    assert not isinstance(info.value, ContentBlockedError)


@pytest.mark.parametrize(("structured", "schema_mode"), [
    ("native", "native"), ("json_schema", "native"),
    ("json_object", "object"), ("prompt", "prompt"),
])
def test_structured_effective_table_controls_response_config(structured, schema_mode):
    """C-7：Gemini 只有 native 发 response_schema；json_object 只发 mime_type 并把 schema 写进 system。"""
    provider, calls = _provider(structured=structured)
    provider.generate_structured([TextPart("问题")], Answer, system="系统")
    config = calls[0]["config"]
    if schema_mode == "native":
        assert config.response_schema is Answer
        assert config.response_mime_type == "application/json"
        assert config.system_instruction == "系统"
    elif schema_mode == "object":
        assert config.response_schema is None
        assert config.response_mime_type == "application/json"
        assert "系统" in config.system_instruction and "output_schema" in config.system_instruction
    else:
        assert config.response_schema is None
        assert config.response_mime_type is None
        assert "系统" in config.system_instruction and "output_schema" in config.system_instruction
