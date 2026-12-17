import pytest
from pydantic import BaseModel

from lecture_analyzer.llm import AudioPart, ImagePart, LLMError, StructuredOutputError, TextPart, Usage
from lecture_analyzer.llm.base import extract_json_text, looks_content_blocked, reset_clause, schema_instruction

from .conftest import FakeProvider, make_profile


class Answer(BaseModel):
    answer: str
    score: int


def test_extract_json_text_strips_code_fence_and_noise():
    text = '好的，结果如下：\n```json\n{"answer": "x", "score": 1}\n```\n以上。'
    assert extract_json_text(text) == '{"answer": "x", "score": 1}'


def test_extract_json_text_without_json_raises():
    with pytest.raises(ValueError):
        extract_json_text("没有任何结构")


def test_schema_instruction_mentions_json_and_fields():
    text = schema_instruction(Answer)
    assert "JSON" in text and "answer" in text and "score" in text


@pytest.mark.parametrize(
    "text",
    [
        # Gemini（药理学第 8 讲实测原文）
        "This request was blocked by Gemini's filters. They can occasionally trigger by mistake on safe "
        "coding, security, or biology-related queries. Please try rephrasing your prompt.",
        # Azure OpenAI
        "The response was filtered due to the prompt triggering Azure OpenAI's content management policy",
        # OpenAI
        "Your request was rejected as a result of our safety system",
        "content_filter",
        "PROHIBITED_CONTENT",
        # 国内中转站常见的中文说法
        "该内容未通过内容审核",
    ],
)
def test_content_filter_messages_are_recognized(text):
    assert looks_content_blocked(text)


@pytest.mark.parametrize(
    "text",
    [
        "Error code: 400 - model 'gemini-9' not found",
        "Error code: 400 - max_tokens must be positive",
        "Error code: 401 - invalid api key",
        "",
    ],
)
def test_other_errors_are_not_mistaken_for_content_filters(text):
    assert not looks_content_blocked(text)


def test_generate_structured_success():
    provider = FakeProvider(['{"answer": "x", "score": 2}'])
    result = provider.generate_structured([TextPart("问题")], Answer, system="系统", effort="low")
    assert result.output == Answer(answer="x", score=2)
    assert result.usage == Usage(10, 5)
    assert provider.calls[0]["schema"] is Answer
    assert provider.calls[0]["max_tokens"] == provider.profile.max_output


def test_generate_structured_retries_once_with_error_hint():
    provider = FakeProvider(['{"answer": "x"}', '{"answer": "x", "score": 3}'])
    result = provider.generate_structured([TextPart("问题")], Answer)
    assert result.output.score == 3
    assert result.usage == Usage(20, 10)
    retry_parts = provider.calls[1]["parts"]
    assert len(retry_parts) == 2 and "没有通过 Answer 校验" in retry_parts[-1].text
    assert "请重新完成同样的任务" in retry_parts[-1].text


def test_generate_structured_gives_up_after_two_failures():
    provider = FakeProvider(["不是 JSON", '{"answer": 1}'])
    with pytest.raises(StructuredOutputError) as info:
        provider.generate_structured([TextPart("问题")], Answer)
    assert info.value.usage == Usage(20, 10)


def test_validation_error_raised_inside_adapter_is_retried():
    provider = FakeProvider([ValueError("SDK 自带校验失败"), '{"answer": "y", "score": 1}'])
    assert provider.generate_structured([TextPart("问题")], Answer).output.answer == "y"


def test_llm_error_is_not_retried():
    provider = FakeProvider([LLMError("输出被截断"), '{"answer": "y", "score": 1}'])
    with pytest.raises(LLMError, match="截断"):
        provider.generate_structured([TextPart("问题")], Answer)
    assert len(provider.calls) == 1


def test_image_rejected_without_vision():
    provider = FakeProvider(["{}"], make_profile(vision=False))
    with pytest.raises(LLMError, match="不支持图片"):
        provider.generate_text([ImagePart(b"png")])


def test_audio_rejected_without_audio():
    provider = FakeProvider(["{}"], make_profile(audio=False))
    with pytest.raises(LLMError, match="不支持音频"):
        provider.generate_text([AudioPart(b"flac")])


def test_audio_rejected_when_adapter_cannot_transport_even_if_audio_true():
    """Anthropic 显式写 audio=true：按 can_transcribe_audio 拦截，但错误不再误称 audio=false。"""
    provider = FakeProvider(["{}"], make_profile(adapter="anthropic", audio=True))
    with pytest.raises(LLMError, match="当前接入方式不能发送音频") as info:
        provider.generate_text([AudioPart(b"mp3")])
    assert "audio = false" not in str(info.value)


def test_unconfigured_profile_rejected():
    with pytest.raises(LLMError, match="没有填写 model"):
        FakeProvider([], make_profile(model=""))


def test_estimate_cost_counts_cache_reads_at_cache_price():
    profile = make_profile(price_in=4.0, price_out=20.0, price_cache_read=0.2)
    cost = profile.estimate_cost(Usage(input_tokens=1_000_000, output_tokens=100_000, cache_read_tokens=500_000))
    assert cost == pytest.approx(500_000 * 4.0 / 1e6 + 500_000 * 0.2 / 1e6 + 100_000 * 20.0 / 1e6)


def test_estimate_cost_without_prices_is_none():
    assert make_profile().estimate_cost(Usage(100, 100)) is None


def test_base_url_from_env_overrides_profile(monkeypatch):
    profile = make_profile(base_url="https://official.example/v1", base_url_env="LEC_TEST_BASE_URL")
    monkeypatch.setenv("LEC_TEST_BASE_URL", " https://relay.example/v1 ")
    assert profile.resolved_base_url() == "https://relay.example/v1"
    monkeypatch.setenv("LEC_TEST_BASE_URL", "")  # 变量留空时退回档案里的地址
    assert profile.resolved_base_url() == "https://official.example/v1"
    assert make_profile().resolved_base_url() is None  # 都没有则直连官方


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Resets in 22h57m17s", "预计 22h57m17s 后恢复"),  # agy 429 原文
        ("resets at 3pm", "预计 3pm 恢复"),
        ("try again in 5 minutes", "预计 5 minutes 后恢复"),
        ("try again after 15:00", "预计 15:00 后恢复"),
        ("2026-12-03 04:00", "预计 2026-12-03 04:00 恢复"),  # Claude rate_limit_event 的时间
        ("", ""),
    ],
)
def test_reset_clause_renders_chinese(raw, expected):
    """额度预计恢复时间在界面与任务摘要里统一转成中文说法，不再混入英文短语。"""
    assert reset_clause(raw) == expected



def test_structured_defaults_by_adapter_and_effective_table():
    from lecture_analyzer.llm.base import (
        STRUCTURED_EFFECTIVE, STRUCTURED_MODES, HarnessChannel, effective_structured, structured_choices,
    )

    assert make_profile(adapter="gemini").structured == "native"
    assert make_profile(adapter="anthropic").structured == "native"
    assert make_profile(adapter="openai_compat").structured == "prompt"
    assert make_profile(adapter="anthropic", structured="json_object").structured == "json_object"
    assert effective_structured(make_profile(adapter="anthropic", structured="json_object")) == "native"
    assert effective_structured(make_profile(adapter="gemini", structured="json_schema")) == "native"
    assert effective_structured(make_profile(adapter="gemini", structured="json_object")) == "json_object"
    assert effective_structured(make_profile(adapter="openai_compat", structured="native")) == "json_schema"
    claude = HarnessChannel(name="c", harness="claude-code", model="opus", structured="json_object")
    assert effective_structured(claude) == "prompt"
    assert effective_structured(
        HarnessChannel(name="a", harness="antigravity", model="m", structured="native")
    ) == "prompt"
    for kind in (*STRUCTURED_EFFECTIVE, "antigravity"):
        choices = structured_choices(kind)
        values = {opt["value"] for group in choices for opt in group["options"]}
        assert values == set(STRUCTURED_MODES)  # 下拉框可选值集合 = 加载/写入接受集合
    anthropic_groups = structured_choices("anthropic")
    assert anthropic_groups[0]["options"][0]["value"] == "native"  # 推荐值在前
    alias_group = next(
        group for group in anthropic_groups
        if group["options"] and group["options"][0]["value"] == "json_schema"
    )
    assert alias_group["label"] == "兼容写法（等同 native，会提示）"


# ---------- 阶段三 C-2：三层字段模型、枚举与 options 校验 ----------

def test_target_models_share_common_base_and_forbid_extra_fields():
    from pydantic import ValidationError

    from lecture_analyzer.llm.base import HarnessChannel, ModelProfile, _TargetBase

    assert issubclass(ModelProfile, _TargetBase) and issubclass(HarnessChannel, _TargetBase)
    # 公共字段只在公共基类声明一次，两个子类都继承
    for field in ("name", "model", "vision", "audio", "structured", "supports_effort",
                  "max_context", "max_output", "tokens_per_char", "timeout_s", "fallback_profile"):
        assert field in _TargetBase.model_fields
    with pytest.raises(ValidationError):
        make_profile(foo=1)
    with pytest.raises(ValidationError):
        HarnessChannel(name="c", harness="codex", foo=1)
    with pytest.raises(ValidationError):
        HarnessChannel(name="c", harness="codex", stream_idle_s=0)
    with pytest.raises(ValidationError):
        make_profile(max_output=0)
    # Harness 的 env、max_concurrency 等顶层字段仍由 HarnessChannel 自己接受（D8：ApiOptions 不管这些）
    channel = HarnessChannel(name="c", harness="codex", env={"A": "B"}, max_concurrency=4, max_retries=1)
    assert channel.env == {"A": "B"} and channel.max_concurrency == 4 and channel.max_retries == 1


def test_api_options_are_validated_and_written_defaults_are_kept():
    """D19：options 保持 dict，exclude_unset=True 回填；显式写默认值与没写必须区分。"""
    from pydantic import ValidationError

    for bad in ({"max_token_param": "x"}, {"max_tokens_param": "max_new_tokens"},
                {"stream_idle_s": 0}, {"stream_idle_s": -1}, {"extra_body": "not-a-table"}):
        with pytest.raises(ValidationError):
            make_profile(options=bad)
    explicit = make_profile(options={"stream": False, "include_usage": True})
    implicit = make_profile()
    assert explicit.options == {"stream": False, "include_usage": True}  # 显式写的默认值保留
    assert implicit.options == {}  # 没写的键不补
    assert explicit.stream_idle_s == implicit.stream_idle_s == 300.0


def test_session_mode_and_extract_session_are_literals():
    from pydantic import ValidationError

    from lecture_analyzer.llm.base import HarnessChannel

    with pytest.raises(ValidationError):
        HarnessChannel(name="c", harness="claude-code", session_mode="warm")
    with pytest.raises(ValidationError):
        HarnessChannel(name="c", harness="claude-code", extract_session="course_all")
    channel = HarnessChannel(
        name="c", harness="claude-code", session_mode="stateless", extract_session="course"
    )
    assert channel.session_mode == "stateless" and channel.extract_session == "course"


def test_can_transcribe_audio_checks_audio_transport():
    """C-4：anthropic 写 audio=true 也不算能转写；非 antigravity 的 Harness 同样按不支持处理。"""
    from lecture_analyzer.llm.base import HarnessChannel

    assert make_profile(adapter="anthropic", audio=True).can_transcribe_audio is False
    assert make_profile(adapter="openai_compat", audio=True).can_transcribe_audio is True
    assert make_profile(adapter="gemini", audio=True).can_transcribe_audio is True
    plain = HarnessChannel(name="c", harness="claude-code", audio=True)
    assert plain.can_transcribe_audio is False
    antigravity = HarnessChannel(name="a", harness="antigravity", model="gemini-4-neon", audio=True)
    assert antigravity.can_transcribe_audio is True
