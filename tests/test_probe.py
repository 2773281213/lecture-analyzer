"""C-8 语义探针离线测试：看图色带、听音 482、结构化隐藏字段、截断与降档建议。"""

from __future__ import annotations

import random
from types import SimpleNamespace

import pytest

from lecture_analyzer.llm import probe as probe_module
from lecture_analyzer.llm.base import AudioPart, ImagePart, TruncatedOutputError, Usage
from lecture_analyzer.llm.probe import (
    _audio_reply_matches,
    _band_png,
    _random_band_sequence,
    _spoken_numbers,
    _vision_reply_matches,
    check_capabilities,
    ping,
)

from .conftest import make_profile


class FakeSemanticProvider:
    def __init__(self, *, vision="same", audio="四八二", structured="good", truncated=None):
        self.vision = vision
        self.audio = audio
        self.structured = structured
        self.truncated = truncated
        self.calls = []

    def generate_text(self, parts, *, effort=None, max_tokens=0, system=None):
        kind = "text"
        if any(isinstance(part, ImagePart) for part in parts):
            kind = "vision"
        elif any(isinstance(part, AudioPart) for part in parts):
            kind = "audio"
        self.calls.append({"kind": kind, "parts": parts, "effort": effort, "max_tokens": max_tokens})
        if self.truncated == kind:
            raise TruncatedOutputError("输出达到上限被截断")
        if kind == "vision":
            if callable(self.vision):
                reply = self.vision(parts)
            elif self.vision == "same":
                reply = getattr(self, "expected_sequence", "RGB")
            else:
                reply = self.vision
        elif kind == "audio":
            reply = self.audio
        else:
            reply = "OK"
        return SimpleNamespace(text=reply, usage=Usage(1, 1))

    def generate_structured(self, parts, schema, *, effort=None, max_tokens=0, retry_invalid=True):
        self.calls.append({"kind": "structured", "parts": parts, "effort": effort, "schema": schema})
        if self.truncated == "structured":
            raise TruncatedOutputError("输出达到上限被截断")
        if isinstance(self.structured, Exception):
            raise self.structured
        output = self.structured
        if output == "good":
            output = schema(sum_7f=42, sky_k2="blue")
        return SimpleNamespace(output=output, usage=Usage(1, 1))


def _fix_provider(monkeypatch, provider):
    monkeypatch.setattr(probe_module, "create_provider", lambda profile: provider)


def test_vision_band_sequence_has_24_permutations_and_parsing_avoids_echo():
    seen = {_random_band_sequence(random.Random(seed)) for seed in range(200)}
    assert len(seen) == 24
    assert all(len(seq) == 3 and len(set(seq)) == 3 and set(seq) <= set("RGBY") for seq in seen)
    png = _band_png("GYB")
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) < 2000

    assert _vision_reply_matches("GYB", "GYB")
    # 允许复述后把答案放在回复末尾；末尾空白或标点也接受
    assert _vision_reply_matches("规则是 R、G、B、Y 四选三。答案：GYB", "GYB")
    assert _vision_reply_matches("答案：GYB。", "GYB")
    assert _vision_reply_matches("“GYB”", "GYB")
    assert _vision_reply_matches("先复述规则 R/G/B/Y。最终：GYB。", "GYB")
    assert _vision_reply_matches("GYB！", "GYB")
    assert not _vision_reply_matches("规则 R/G/B/Y，答案 RGB", "GYB")
    # 色序不在末尾、或答案后继续解释/补充，不接受
    assert not _vision_reply_matches("先猜 GYB，最终不确定", "GYB")
    assert not _vision_reply_matches("GYB 是错的，应该是 RGB", "GYB")
    # 否定答案不通过（含中英文引号/括号与英文否定句）
    assert not _vision_reply_matches("不是 GYB", "GYB")
    assert not _vision_reply_matches("答案不是“GYB”。", "GYB")
    assert not _vision_reply_matches('The answer is not "GYB".', "GYB")
    assert not _vision_reply_matches("答案并非（GYB）。", "GYB")
    assert not _vision_reply_matches("not GYB", "GYB")
    # 色序前必须是 ASCII 单词边界，粘连字母不算
    assert not _vision_reply_matches("BADGYB", "GYB")
    assert not _vision_reply_matches("xGYB", "GYB")
    # 纠正后的末尾肯定答案仍可通过
    assert _vision_reply_matches("不是 RGB，是 GYB", "GYB")
    assert not _vision_reply_matches("OK", "GYB")


def test_audio_sample_and_chinese_number_parsing():
    from lecture_analyzer.llm.probe import PROBE_AUDIO_PATH

    assert PROBE_AUDIO_PATH.is_file() and PROBE_AUDIO_PATH.name == "probe_482.wav"
    data = PROBE_AUDIO_PATH.read_bytes()
    assert data.startswith(b"RIFF") and len(data) > 1000
    assert _audio_reply_matches("482")
    assert _audio_reply_matches("四八二")
    assert _audio_reply_matches("回答是四、八、二")
    assert _audio_reply_matches("四百八十二")
    assert not _audio_reply_matches("OK")
    assert "482" in _spoken_numbers("四八二")
    # 提示词里不出现结构化字段名
    import inspect

    source = inspect.getsource(probe_module.check_capabilities)
    prompt_area = source[source.index("请计算 17 + 25"):]
    prompt_area = prompt_area[:prompt_area.index("按要求的 JSON 结构")]
    assert "sum_7f" not in prompt_area and "sky_k2" not in prompt_area


@pytest.mark.parametrize(("reply", "expected_numbers", "matched"), [
    # 必须通过
    ("4 8 2", ["482"], True),
    ("4、8、2", ["482"], True),
    ("4, 8, 2", ["482"], True),
    ("4-8-2", ["482"], True),
    ("482", ["482"], True),
    ("四八二", ["482"], True),
    ("四 八 二", ["482"], True),
    ("I heard 4 8 2.", ["482"], True),
    ("4 8 2（482）", ["482", "482"], True),
    ("482。", ["482"], True),
    ("数字是 482", ["482"], True),
    ("482（三个数字）", ["482", "3"], True),
    ("数字是 4 8 2", ["482"], True),
    ("4 8 2（三个数字）", ["482", "3"], True),
    ("答案：4 8 2，共三位", ["482", "3"], True),
    ("我听到了 4、8、2 三个数字。", ["482", "3"], True),
    ("4、8、2，一共三个数字。", ["482", "1", "3"], True),
    ("4 8 2，三个数字。", ["482", "3"], True),
    ("4 8 2 三位数", ["482", "3"], True),
    ("三个数字：4 8 2", ["3", "482"], True),
    ("听到 4、8、2 这三个数", ["482", "3"], True),
    # 必须拒绝（含小数、多位数分组与中阿混排数字序列）
    ("4.8 2", ["4", "8", "2"], False),
    ("4 8.2", ["4", "8", "2"], False),
    ("4 8 2.50", ["4", "8", "2", "50"], False),
    ("12.4 8 2", ["12", "4", "8", "2"], False),
    ("12 4 8 2", ["12", "4", "8", "2"], False),
    ("4 8 2 10", ["4", "8", "2", "10"], False),
    ("4、8、2、零", ["4", "8", "2", "0"], False),
    ("零、4、8、2", ["0", "4", "8", "2"], False),
    ("4 8 2 十", ["4", "8", "2", "10"], False),
    ("零4 8 2", ["0", "4", "8", "2"], False),
    ("4 8 2三", ["4", "8", "2", "3"], False),
    ("1 4 8 2", ["1482"], False),
    ("48 2", ["48", "2"], False),
    ("4 82", ["4", "82"], False),
    ("4 8", ["48"], False),
    ("4 8 3", ["483"], False),
    ("8 2 4", ["824"], False),
])
def test_spoken_numbers_and_audio_reply_matches_separated_digits(reply, expected_numbers, matched):
    """听音频探针按完整序列拼接单个阿拉伯数字，小数与含多位数分组的序列整段不拼。"""
    assert _spoken_numbers(reply) == expected_numbers
    assert _audio_reply_matches(reply) is matched


def test_ping_success_is_connectivity_and_ok_only_adds_hint(monkeypatch):
    """D5 调整：请求成功且回复非空即连接通过；独立 OK 只用于附加提示，不用子串误判。"""
    profile = make_profile(supports_effort=True)

    # 回复“好的。”也是有效连通结果，不再判失败，但提示未按要求回复 OK
    _fix_provider(monkeypatch, SimpleNamespace(
        generate_text=lambda parts, **kw: SimpleNamespace(text="好的。", usage=Usage(1, 2))
    ))
    ok, detail = ping(profile)
    assert ok is True and "输入 1" in detail
    assert "已连通，但模型没有按要求只回复 OK" in detail

    # 独立 OK（大小写不敏感）不附提示
    _fix_provider(monkeypatch, SimpleNamespace(
        generate_text=lambda parts, **kw: SimpleNamespace(text="oK", usage=Usage(1, 2))
    ))
    ok, detail = ping(profile)
    assert ok is True and "没有按要求" not in detail

    # 子串误判反例：invalid token / book 不视为独立 OK
    for reply in ("invalid token", "book", "token 错误"):
        _fix_provider(monkeypatch, SimpleNamespace(
            generate_text=lambda parts, _reply=reply, **kw: SimpleNamespace(text=_reply, usage=Usage(1, 1))
        ))
        ok, detail = ping(profile)
        assert ok is True and "没有按要求" in detail, reply

    # 空回复仍不是有效连通结果
    _fix_provider(monkeypatch, SimpleNamespace(
        generate_text=lambda parts, **kw: SimpleNamespace(text="   ", usage=Usage(1, 1))
    ))
    ok, detail = ping(profile)
    assert ok is False and "回复为空" in detail


def test_check_capabilities_semantic_success_and_failure(monkeypatch):
    profile = make_profile(
        vision=True, audio=True, structured="json_schema", supports_effort=True,
        options={"stream": True},
    )
    expected = _random_band_sequence(random.Random(7))
    provider = FakeSemanticProvider(vision=lambda parts: f"先复述 R/G/B/Y，答案 {expected}")
    _fix_provider(monkeypatch, provider)
    results = check_capabilities(profile, rng=random.Random(7))
    assert [r.status for r in results] == ["ok", "ok", "ok"]
    assert results[2].effective_mode == "json_schema"
    # 三个探针都传 effort=low
    assert [call["effort"] for call in provider.calls] == ["low", "low", "low"]

    # 固定回复 OK：看图、听音都判失败，且失败详情写随机猜测基线 1/24
    provider_ok = FakeSemanticProvider(vision="OK", audio="OK")
    _fix_provider(monkeypatch, provider_ok)
    failed = check_capabilities(profile, rng=random.Random(7))
    assert [r.status for r in failed] == ["failed", "failed", "ok"]
    assert "随机猜测基线为 1/24" in failed[0].detail


def test_audio_missing_sample_marks_transport_only(monkeypatch, tmp_path):
    profile = make_profile(audio=True, structured="prompt")
    provider = FakeSemanticProvider(audio="OK")
    _fix_provider(monkeypatch, provider)
    monkeypatch.setattr(probe_module, "PROBE_AUDIO_PATH", tmp_path / "missing.wav")
    results = check_capabilities(profile)
    audio = next(r for r in results if r.key == "audio")
    assert audio.status == "transport_only" and "仅验证了传输" in audio.detail


@pytest.mark.parametrize(("adapter", "structured", "suggested"), [
    ("openai_compat", "json_schema", "json_object"),
    ("openai_compat", "json_object", "prompt"),
    ("gemini", "native", "json_object"),
    ("gemini", "json_object", "prompt"),
    ("anthropic", "native", "prompt"),
    ("claude-code", "native", "prompt"),
    ("codex", "native", "prompt"),
])
def test_structured_failure_suggests_one_step_down(monkeypatch, adapter, structured, suggested):
    if adapter in ("claude-code", "codex"):
        from lecture_analyzer.llm.base import HarnessChannel

        profile = HarnessChannel(
            name="h", harness=adapter, model="m", vision=True, audio=False,
            structured=structured, supports_effort=True,
        )
    else:
        profile = make_profile(
            adapter=adapter, structured=structured, vision=True, supports_effort=False,
        )
    bad = SimpleNamespace(sum_7f=0, sky_k2="red")
    provider = FakeSemanticProvider(vision="OK", structured=bad)
    _fix_provider(monkeypatch, provider)
    results = check_capabilities(profile)
    got = next(r for r in results if r.key == "structured")
    assert got.status == "failed"
    assert got.fix is not None and got.fix.suggested == suggested
    assert got.fix.field == "structured" and got.fix.level == "hint"
    assert got.fix in [r.fix for r in results if r.fix is not None]


def test_structured_failure_at_prompt_has_no_fix_and_invalid_output_is_failed(monkeypatch):
    profile = make_profile(structured="prompt", vision=False, audio=False)
    results = check_capabilities(profile)
    assert [r.status for r in results] == ["skipped", "skipped", "skipped"]

    profile2 = make_profile(structured="json_schema")
    provider = FakeSemanticProvider(structured=ValueError('{"answer": 42}'))
    _fix_provider(monkeypatch, provider)
    results2 = check_capabilities(profile2)
    got = next(r for r in results2 if r.key == "structured")
    assert got.status == "failed" and got.fix.suggested == "json_object"


def test_truncated_output_is_inconclusive(monkeypatch):
    profile = make_profile(
        vision=True, audio=True, structured="json_schema", supports_effort=True,
    )
    provider = FakeSemanticProvider(truncated="structured")
    _fix_provider(monkeypatch, provider)
    results = check_capabilities(profile, rng=random.Random(3))
    got = next(r for r in results if r.key == "structured")
    assert got.status == "inconclusive" and got.fix is None
    assert "截断" in got.detail
