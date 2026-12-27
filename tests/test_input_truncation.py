"""输入截断、残缺笔记与相关展示的回归测试（全部离线）。"""

from __future__ import annotations

import json
import math
import re
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Sequence

import pytest

from lecture_analyzer import doctor
from lecture_analyzer.asr.base import Segment
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.knowledge import CourseMemory
from lecture_analyzer.library import Library, PageRef
from lecture_analyzer.llm import (
    HarnessChannel,
    InputTooLargeError,
    LLMError,
    LLMProvider,
    ModelUnavailableError,
    TextPart,
    Usage,
)
from lecture_analyzer.llm.base import _STATELESS_PARTS
from lecture_analyzer.llm.error_hints import diagnose
from lecture_analyzer.llm.harness import HarnessRequest, broker
from lecture_analyzer.llm.harness.acp import AGY_SPEC, _build_prompt_blocks, _check_prompt_size, _set_session_model
from lecture_analyzer.llm.harness.acp_persistent import AcpPersistentSession
from lecture_analyzer.llm.harness.discovery import ResolvedCommand
from lecture_analyzer.llm.harness.pool import ResetResult
from lecture_analyzer.llm.harness_adapter import HarnessProvider
from lecture_analyzer.materials import Material, MaterialStore
from lecture_analyzer.pipeline import extract as extract_mod
from lecture_analyzer.pipeline import memory as memory_module
from lecture_analyzer.pipeline.coverage import gap_text, library_coverage, notes_coverage
from lecture_analyzer.pipeline.extract import extract_lecture, render_slides, slides_byte_limit
from lecture_analyzer.pipeline.integrate import mark_stale
from lecture_analyzer.pipeline.memory import (
    PROMPT_RESERVE_BYTES,
    BudgetError,
    Item,
    Section,
    _assemble_tokens,
    assemble,
    merge_notes,
    plan_windows,
    prompt_byte_budget,
)
from lecture_analyzer.pipeline.renotes import estimate_renotes
from lecture_analyzer.pipeline.run import LectureRunner, RunOptions
from lecture_analyzer.pipeline.slides import MatchFile, build_input, match_lecture
from lecture_analyzer.schemas import LectureNotes, PageDigest, Signal, SlideMatch
from lecture_analyzer.user_marks import confirm_off_topic
from lecture_analyzer.web.course_page import lecture_rows

from .conftest import FakeProvider, integration_json, make_profile
from .test_jobs import _run_inline
from .test_web import _processed_client


def _write_stub(folder: Path, name: str, body: str) -> ResolvedCommand:
    script = folder / name
    script.write_text(textwrap.dedent(body), encoding="utf-8")
    return ResolvedCommand(script, (sys.executable, str(script)), is_batch=False)


_ACP_STUB = r"""
import json, os, sys

log_path = os.environ.get("STUB_LOG")
unknown = os.environ.get("STUB_UNKNOWN_MODEL") == "1"
SID = "550e8400-e29b-41d4-a716-446655440000"

def log(entry):
    if log_path:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def options():
    return [
        {"id": "mode", "currentValue": "default", "options": [{"value": "default"}]},
        {"id": "model", "currentValue": "gemini-4-neon",
         "options": [{"value": "gemini-4-neon"}, {"value": "claude-opus-5-5"}]},
        {"id": "thought_level", "currentValue": "low",
         "options": [{"value": "low"}, {"value": "medium"}, {"value": "high"}]},
    ]

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": SID, "configOptions": options()}})
    elif method in ("session/set_model", "session/set_config_option"):
        log({"method": method})
        if unknown:
            send({"jsonrpc": "2.0", "id": rid,
                  "error": {"code": -32602, "message": "Unknown model ID"}})
        else:
            send({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": options()}})
    elif method == "session/prompt":
        texts = [p.get("text", "") for p in params.get("prompt", []) if p.get("type") == "text"]
        log({"method": method, "bytes": sum(len(t.encode("utf-8")) for t in texts)})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": SID,
            "update": {"sessionUpdate": "agent_message_chunk",
                       "content": {"type": "text", "text": "OK"}},
        }})
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "stopReason": "end_turn", "usage": {"inputTokens": 10, "outputTokens": 1},
        }})
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
        break
"""


def _agy_provider(tmp_path: Path, monkeypatch, *, log_path: Path | None = None,
                  model: str = "gemini-4-neon", unknown: bool = False) -> HarnessProvider:
    import lecture_analyzer.llm.harness_adapter as adapter

    resolved = _write_stub(tmp_path, "fake_acp.py", _ACP_STUB)
    monkeypatch.setattr(
        adapter, "resolve_harness_command",
        lambda kind, explicit="": resolved if kind == "antigravity" else None,
    )
    env = {"STUB_UNKNOWN_MODEL": "1" if unknown else "0"}
    if log_path is not None:
        env["STUB_LOG"] = str(log_path)
    channel = HarnessChannel(
        name="agy_test", harness="antigravity", model=model, cleanup_conversation=False,
        env=env, timeout_s=30.0,
    )
    return HarnessProvider(channel)


def test_acp_prompt_limit_checked_before_write_and_broker_keeps_error_type(tmp_path, monkeypatch):
    log_path = tmp_path / "acp.jsonl"
    provider = _agy_provider(tmp_path, monkeypatch, log_path=log_path)
    provider.generate_text([TextPart("a" * 170_000)])
    entries = [json.loads(line) for line in log_path.read_text("utf-8").splitlines()]
    prompts = [entry for entry in entries if entry.get("method") == "session/prompt"]
    assert len(prompts) == 1 and prompts[0]["bytes"] <= 180_000

    before = len(prompts)
    with pytest.raises(InputTooLargeError, match="请减少资料或换用没有这个限制的模型"):
        provider.generate_text([TextPart("a" * 190_000)])
    entries = [json.loads(line) for line in log_path.read_text("utf-8").splitlines()]
    assert len([e for e in entries if e.get("method") == "session/prompt"]) == before

    payload = broker.error_payload(InputTooLargeError("太大", Usage(input_tokens=3)))
    with pytest.raises(InputTooLargeError):
        broker.raise_error(payload)


def test_acp_persistent_checks_limit_before_write(tmp_path, monkeypatch):
    log_path = tmp_path / "acp.jsonl"
    channel = HarnessChannel(
        name="agy_test", harness="antigravity", model="gemini-4-neon",
        cleanup_conversation=False, env={"STUB_LOG": str(log_path)}, timeout_s=30.0,
    )
    resolved = _write_stub(tmp_path, "fake_acp2.py", _ACP_STUB)
    session = AcpPersistentSession(AGY_SPEC, resolved, channel, {"STUB_LOG": str(log_path)}, "sid")
    request = HarnessRequest(
        profile=channel, parts=[TextPart("a" * 190_000)], system=None, schema=None,
        effort=None, max_tokens=10,
    )
    with pytest.raises(InputTooLargeError):
        _check_prompt_size(AGY_SPEC, _build_prompt_blocks(request))
    with pytest.raises(InputTooLargeError):
        session.turn(request)
    entries = (
        [json.loads(line) for line in log_path.read_text("utf-8").splitlines()]
        if log_path.is_file() else []
    )
    assert not any(entry.get("method") == "session/prompt" for entry in entries)
    assert channel.prompt_byte_limit == 180_000


def test_prompt_limit_counts_utf8_bytes_not_characters():
    """7 万个汉字约 210 KB：字数远低于 18 万，按字节必须拦下。"""
    _check_prompt_size(AGY_SPEC, [{"type": "text", "text": "汉" * 60_000}])  # 正好 180_000 字节
    with pytest.raises(InputTooLargeError):
        _check_prompt_size(AGY_SPEC, [{"type": "text", "text": "汉" * 70_000}])


def test_plan_windows_respects_byte_budget_and_keeps_contiguous_coverage():
    class Profile:
        tokens_per_char = 0.1
        max_context = 1_000_000
        max_output = 100_000
        prompt_byte_limit = 25_000

    profile = Profile()
    lengths = [20] * 500
    line_bytes = [20] * 500
    windows = plan_windows(
        lengths, [0], 0, profile, line_bytes=line_bytes, fixed_bytes=1_000,
    )
    assert windows[0].start == 0 and windows[-1].end == 500
    assert all(a.end == b.start for a, b in zip(windows, windows[1:]))
    assert all(
        1_000 + sum(line_bytes[w.start:w.end]) <= prompt_byte_budget(profile)
        for w in windows
    )
    assert prompt_byte_budget(profile) == 25_000 - PROMPT_RESERVE_BYTES

    unlimited = SimpleNamespace(
        tokens_per_char=0.1, max_context=1_000_000, max_output=100_000,
        prompt_byte_limit=0,
    )
    assert plan_windows(lengths, [0], 0, unlimited) == plan_windows(
        lengths, [0], 0, unlimited, line_bytes=line_bytes, fixed_bytes=10_000_000,
    )
    assert prompt_byte_budget(SimpleNamespace()) == 0


def test_assemble_byte_limit_and_unlimited_unchanged():
    sections = [
        Section("必带", [Item("本讲" * 100, "本讲" * 100)]),
        Section("证据", [Item("旧" * 1200, "旧" * 300, keep=1), Item("新" * 1200, "新" * 300, keep=2)],
                trim_rank=1),
    ]

    class Profile:
        name = "p"
        tokens_per_char = 1.0
        prompt_byte_limit = 25_000

    profile = Profile()
    result = assemble(sections, 100_000, profile)
    assert len(result.text.encode("utf-8")) + 3 * 100 <= prompt_byte_budget(profile)
    assert result.trimmed

    unlimited = SimpleNamespace(name="u", tokens_per_char=1.0, prompt_byte_limit=0)
    assert assemble(sections, 100_000, unlimited, 100) == _assemble_tokens(
        sections, 100_000, unlimited, 100,
    )
    with pytest.raises(BudgetError, match="单条消息上限"):
        assemble(sections, 100_000, Profile(), fixed_chars=10_000)


def test_assemble_counts_fixed_text_as_utf8_bytes():
    """固定内容 1200 个汉字按 3600 字节算：加上正文后按字数放得下、按字节放不下，要裁剪。"""
    sections = [Section("必带", [Item("本" * 200, "本" * 200)]),
                Section("证据", [Item("据" * 400, "", keep=1)], trim_rank=1)]
    profile = SimpleNamespace(name="p", tokens_per_char=1.0, prompt_byte_limit=PROMPT_RESERVE_BYTES + 5_000)
    full = assemble(sections, 100_000, profile)
    assert not full.trimmed and 1_200 + len(full.text.encode("utf-8")) <= 5_000 < 3_600 + len(full.text.encode("utf-8"))
    result = assemble(sections, 100_000, profile, fixed_chars=1_200)
    assert result.trimmed and 3_600 + len(result.text.encode("utf-8")) <= 5_000


@pytest.mark.parametrize(("mandatory", "removable_items"), [
    ("a" * 65_536, 200),  # 必留英文 + 约 600 KB 可裁中文
    ("必" * 40_000, 20),  # 必留部分占总量一半以上：预算取中间值时放不下必留内容，要往大找
], ids=["必留较少", "必留过半"])
def test_assemble_finds_largest_budget_under_real_agy_limit(monkeypatch, mandatory, removable_items):
    sections = [
        Section("必留", [Item(mandatory, mandatory)]),
        Section("可裁", [Item("中" * 1000, "", keep=i) for i in range(removable_items)], trim_rank=1),
    ]
    profile = SimpleNamespace(name="agy", tokens_per_char=0.85, prompt_byte_limit=AGY_SPEC.max_prompt_bytes)
    original = memory_module._assemble_tokens
    calls = 0

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(memory_module, "_assemble_tokens", counted)
    result = assemble(sections, 963_000, profile)
    size = len(result.text.encode("utf-8"))
    assert mandatory in result.text
    # 放得下，而且没有多裁：再加一条 1000 字的内容就会超限
    assert size <= prompt_byte_budget(profile) < size + 3_100
    assert calls <= 25


def _slide(n: int, *, content: str = "内容", title: str | None = None) -> PageDigest:
    return PageDigest(page_no=n, title=title or f"标题{n}", content_md=content, terms=[])


def test_render_slides_legacy_unchanged_and_byte_invariants():
    digests = [_slide(n, content=f"内容{n}") for n in range(1, 51)]
    expected = "\n\n".join(
        f"[P{d.page_no}] {d.title}\n{d.content_md}" for d in digests
    )
    assert render_slides(digests) == expected

    many = [
        _slide(
            n, title=("植物生理学光合作用长标题" * 8) + str(n),
            content=("课件正文讲代谢途径和光反应参数" * 30) + str(n),
        )
        for n in range(1, 675)
    ]
    sources = [f"植物生理课件 第{n}页" for n in range(1, 675)]
    out = render_slides(many, sources, byte_limit=60_000)
    assert len(out.encode("utf-8")) <= 60_000
    assert "页数过多" in out and "[P1]" in out
    small = render_slides(many, sources, byte_limit=8_000)
    assert len(small.encode("utf-8")) <= 8_000 and "已省略" in small

    huge = [_slide(1, title="一个超长页", content="长" * 100_000)]
    one = render_slides(huge, byte_limit=5_000)
    assert len(one.encode("utf-8")) <= 5_000 and "[P1]" in one


def test_render_slides_respects_small_custom_limit():
    out = render_slides([_slide(n, content="内" * 500) for n in range(1, 51)], limit=5_000)
    assert 4_500 < out.count("内") <= 5_000 and "[P50]" in out


class _RecordingProvider(LLMProvider):
    def __init__(self, profile, response: str) -> None:
        super().__init__(profile)
        self.response = response
        self.records = []

    def _complete(self, parts, *, system, schema, effort, max_tokens):
        alt = _STATELESS_PARTS.get()
        self.records.append((system, list(parts), list(alt) if alt is not None else None))
        return self.response, Usage(input_tokens=10, output_tokens=5)


def _agy_channel() -> HarnessChannel:
    """与真实使用的配置一致：上下文很大，token 不会先触发分窗，起作用的只能是单条消息的字节上限。"""
    return HarnessChannel(name="agy_gemini", harness="antigravity", model="gemini-4-neon", structured="prompt",
                          max_context=1_000_000, max_output=32_768, tokens_per_char=0.85)


def _request_bytes(channel: HarnessChannel, system: str | None, parts, schema) -> int:
    """按 ACP 实际拼出的消息块计字节（含系统提示词和输出结构说明）。"""
    request = HarnessRequest(profile=channel, parts=parts, system=system, schema=schema, effort=None, max_tokens=1)
    return sum(len(block["text"].encode("utf-8")) for block in _build_prompt_blocks(request) if block["type"] == "text")


def _many_slides(count: int = 674) -> list[PageDigest]:
    return [_slide(n, title=("植物生理学光合作用长标题" * 8) + str(n),
                   content=("课件正文讲代谢途径和光反应参数" * 20) + str(n)) for n in range(1, count + 1)]


def _sent_segments(provider: _RecordingProvider) -> set[int]:
    return {int(n) for _, parts, _ in provider.records for part in parts
            for n in re.findall(r"^\[S(\d+)\]", part.text, re.M)}


def test_extract_lecture_with_many_slides_and_segments_never_exceeds_acp_limit():
    """674 页课件加约 220 KB 转写：token 预算整讲放得下，只有字节上限会让它分窗、截短课件。"""
    channel = _agy_channel()
    segments = _segments(700, 100)
    lengths = [len(line) + 1 for line in extract_mod.transcript_lines(segments)]
    assert len(plan_windows(lengths, [0], extract_mod.SLIDES_CHARS, channel)) == 1  # 不看字节时不会分窗
    provider = _RecordingProvider(channel, json.dumps(_note_payload(points=[700]), ensure_ascii=False))

    result = extract_lecture(provider, segments, _many_slides(), CourseSettings(subject="产业微生物学"))
    assert result.windows == len(provider.records) > 1
    for system, parts, _ in provider.records:
        assert _request_bytes(channel, system, parts, LectureNotes) <= 180_000
    assert _sent_segments(provider) == set(range(1, 701))


def test_extract_windows_count_courseware_bytes():
    """转写单独放得下一条消息，加上课件就放不下：分窗必须把课件字节算进去。"""
    channel = _agy_channel()
    segments = _segments(470, 100)
    response = json.dumps(_note_payload(points=[470]), ensure_ascii=False)
    settings = CourseSettings(subject="产业微生物学")
    assert extract_lecture(_RecordingProvider(channel, response), segments, [], settings).windows == 1

    provider = _RecordingProvider(channel, response)
    assert extract_lecture(provider, segments, _many_slides(), settings).windows == 2
    for system, parts, _ in provider.records:
        assert _request_bytes(channel, system, parts, LectureNotes) <= 180_000


def _sent_requests(profile, segments, digests, *, starts=(), sources=(),
                   settings=CourseSettings(subject="产业微生物学")) -> list[tuple[str, str, int]]:
    """整理一讲实际发出的每条请求：（系统提示词, 课件内容, 整条消息字节数）。"""
    provider = _RecordingProvider(profile, json.dumps(_note_payload(points=[1]), ensure_ascii=False))
    extract_lecture(provider, segments, digests, settings, starts=starts, sources=sources)
    return [(system, parts[0].text.removeprefix("## 课件\n"), _request_bytes(_agy_channel(), system, parts, LectureNotes))
            for system, parts, _ in provider.records]


def test_unused_request_space_goes_to_courseware():
    """转写只占一小半：课件不再停在 35%，用上整条消息剩下的空间，仍不超限、不多分段。"""
    channel = _agy_channel()
    digests = [_slide(n, content="课" * 500) for n in range(1, 101)]
    (_, slides, size), = _sent_requests(channel, _segments(200, 100), digests)
    assert len(slides.encode("utf-8")) > 1.5 * slides_byte_limit(channel)
    assert 160_000 <= size <= 180_000


def test_uneven_windows_share_courseware_sized_by_longest_window():
    """两段长短悬殊：课件只有一份，按长的那一段算，长的那段也不会被撑到再分。"""
    channel = _agy_channel()
    digests = [_slide(n, content="课" * 500) for n in range(1, 101)]
    requests = _sent_requests(channel, _segments(340, 100), digests, starts=[0, 230])
    assert len(requests) == 2 and len({slides for _, slides, _ in requests}) == 1
    assert len(requests[0][1].encode("utf-8")) > 1.2 * slides_byte_limit(channel)
    assert 160_000 <= max(size for _, _, size in requests) <= 180_000


@pytest.mark.parametrize("token_budget", [42_000, 24_000], ids=["会多分一段", "放不下"])
def test_courseware_falls_back_when_larger_one_needs_more_windows(token_budget):
    """字节还有空余，但放宽课件后 token 不够：不能因此多分段，退回 35% 的结果。"""
    channel = _agy_channel().model_copy(update={"max_context": token_budget + 32_768 + 4_000})
    digests = [_slide(n, content="课" * 500) for n in range(1, 101)]
    segments = _segments(200, 100)
    reserved = render_slides(digests, byte_limit=slides_byte_limit(channel))
    requests = _sent_requests(channel, segments, digests)
    assert {slides for _, slides, _ in requests} == {reserved}
    lines = extract_mod.transcript_lines(segments)
    assert len(requests) == len(extract_mod._plan_lecture(channel, requests[0][0], reserved, lines, []))


def test_courseware_unchanged_without_byte_limit():
    digests = [_slide(n, content="课" * 500) for n in range(1, 101)]
    profile = make_profile(max_context=1_000_000, max_output=32_768)
    (_, slides, _), = _sent_requests(profile, _segments(200, 100), digests)
    assert slides == render_slides(digests) and "课" * 500 in slides


def test_renotes_estimate_uses_courseware_actually_sent(m1_env, monkeypatch):
    """重新整理的费用预估和实际发送用同一份课件（按字节截短、又用上空余之后的）。"""
    channel = _harness_channel(m1_env, monkeypatch, max_context=1_000_000, max_output=32_768, tokens_per_char=1.0)
    digests = [_slide(n, content="课" * 500) for n in range(1, 101)]
    segments = _segments(200, 100)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        store = MaterialStore(library)
        material = store.add(course, "slides", "课件", "课件.pdf")
        store.set_file(material.id, f"materials/{material.id}/x.pdf", 100)
        store.save_pages(material.id, digests)
        refs = [PageRef(material.id, n) for n in range(1, 101)]
        library.replace_segments(m1_env.lecture_id, segments)
        library.save_notes(m1_env.lecture_id, _notes([1]), "fake", "fake-model", refs)
        tokens = estimate_renotes(m1_env.cfg, library, course).input_tokens
        (system, slides, _), = _sent_requests(channel, segments, digests, sources=store.page_labels(refs),
                                              settings=course.settings)
    assert len(slides.encode("utf-8")) > 1.5 * slides_byte_limit(channel)
    chars = len(system) + len(slides) + len(extract_mod.render_transcript(segments))
    assert tokens == chars + math.ceil(chars / 2)  # 整理笔记 + 整合（约为一半）


def test_stateless_parts_carry_courseware_within_limit(monkeypatch):
    """持久会话后面的窗口省略课件；回落到无状态时用的完整版必须带课件，而且同样不超限。"""
    monkeypatch.setattr(extract_mod, "_courseware_tracker", lambda *a, **k: object())
    monkeypatch.setattr(extract_mod, "_courseware_already_sent", lambda tracker: False)
    monkeypatch.setattr(extract_mod, "_mark_courseware_sent", lambda tracker: True)
    channel = _agy_channel()
    segments = _segments(900, 100)
    provider = _RecordingProvider(channel, json.dumps(_note_payload(points=[900]), ensure_ascii=False))
    extract_lecture(provider, segments, _many_slides(), CourseSettings(subject="产业微生物学"))

    slides = provider.records[0][1][0].text
    assert slides.startswith("## 课件\n") and "[P1]" in slides and provider.records[0][2] is None
    assert len(provider.records) > 1
    for system, parts, stateless in provider.records[1:]:
        assert not any(part.text.startswith("## 课件") for part in parts)
        assert stateless[0].text == slides and stateless[1].text == parts[0].text
        assert _request_bytes(channel, system, stateless, LectureNotes) <= 180_000


def test_match_directory_respects_byte_limit():
    """匹配课件的目录：token 预算内但字节超限时，也要去掉最不相关的文件。"""
    files = [
        MatchFile(number, Material(id=number, course_id=1, kind="slides", title=f"课件{number}", path="", source="",
                                   position=number, page_count=400),
                  [_slide(n, title="微" * 60) for n in range(1, 401)])
        for number in range(1, 5)
    ]
    channel = _agy_channel()
    segments = _segments(700, 100)
    unlimited = SimpleNamespace(max_context=1_000_000, max_output=32_768, tokens_per_char=0.85, prompt_byte_limit=0)
    kept, _ = build_input(files, segments, SimpleNamespace(profile=unlimited))
    assert len(kept) == 4  # 只看 token 时四份都放得下

    provider = _RecordingProvider(channel, json.dumps({"ranges": [], "note": ""}))
    result = match_lecture(provider, files, segments, CourseSettings(subject="产业微生物学"))
    assert 0 < result.dropped_files < 4
    (system, parts, _), = provider.records
    assert _request_bytes(channel, system, parts, SlideMatch) <= 180_000


def _segments(count: int, chars: int, step_ms: int = 1000) -> list[Segment]:
    return [Segment(i * step_ms, (i + 1) * step_ms, "课" * chars) for i in range(count)]


def _note_payload(*, points: list[int], signals: Sequence[int] = (), examples: Sequence[int] = ()) -> dict:
    """points、signals、examples 里每个数字生成一条引用这一句的知识点、考点信号、例题。"""
    return {
        "title": "课堂",
        "outline": [],
        "knowledge_points": [
            {"name": f"知识点{index}", "summary_md": "要点", "slide_pages": [],
             "segment_ids": [sid], "minutes": 1, "question_types": []}
            for index, sid in enumerate(points, start=1)
        ],
        "examples": [
            {"title": f"例{index}", "problem_md": "题目", "solution_md": "解答", "segment_ids": [sid], "slide_pages": []}
            for index, sid in enumerate(examples, start=1)
        ],
        "homework": [],
        "signals": [
            {"type": "exam_hint", "knowledge_point": "X", "strength": 3, "quote": "最后总结", "meaning": "",
             "segment_ids": [sid], "slide_pages": []}
            for sid in signals
        ],
    }


def _notes(points: list[int], **kwargs) -> LectureNotes:
    return LectureNotes.model_validate(_note_payload(points=points, **kwargs))


@pytest.mark.parametrize(("notes", "no_evidence"), [
    (_notes([]), True),
    (_notes([], signals=[40]), True),  # 只有考点信号，没有知识点和例题
    (_notes([999]), True),  # 引用的句子不存在
    (_notes([], examples=[999]), True),
    (_notes([], examples=[20]), False),  # 习题课只有例题
    (_notes([20]), False),
], ids=["空笔记", "只有信号", "无效引用", "例题无效引用", "只有例题", "只有知识点"])
def test_no_evidence_needs_content_and_valid_citation(notes, no_evidence):
    coverage = notes_coverage(notes, _segments(40, 60))
    assert coverage.no_evidence is no_evidence and coverage.incomplete is no_evidence
    assert notes_coverage(notes, _segments(10, 60)).incomplete is False  # 转写太短：没有内容也正常


@pytest.mark.parametrize(("cited", "gap_chars", "text", "incomplete"), [
    (range(1, 56), 4500, "55:00 之后的内容", True),
    (range(46, 101), 4500, "00:00–45:00 的内容", True),  # 第一段全空、第二段正常
    ([*range(1, 13), *range(71, 101)], 5800, "0:12:00–1:10:00 的内容", True),
    ([*range(1, 11), *range(31, 61), *range(76, 101)], 2000, "10:00–30:00 的内容", False),  # 取最长的一段，不累加
    (range(10, 101, 10), 900, "00:00–09:00 的内容", False),  # 引用稀疏但均匀
    (range(1, 71), 3000, "1:10:00 之后的内容", True),
    (range(1, 72), 2900, "1:11:00 之后的内容", False),  # 占 29%，但不到 3000 字
    (range(1, 101), 0, "", False),
], ids=["结尾", "开头", "中间", "两小段", "稀疏", "刚到字数", "字数不够", "全部引用"])
def test_incomplete_looks_at_longest_uncited_run(cited, gap_chars, text, incomplete):
    coverage = notes_coverage(_notes(list(cited)), _segments(100, 100, step_ms=60_000))
    assert (coverage.gap_chars, gap_text(coverage), coverage.incomplete) == (gap_chars, text, incomplete)


def test_incomplete_needs_gap_ratio_and_long_lecture_time_text():
    segments = _segments(400, 100)
    assert notes_coverage(_notes(list(range(1, 341))), segments).incomplete is False  # 6000 字，正好 15%
    assert notes_coverage(_notes(list(range(1, 340))), segments).incomplete is True
    late = [Segment(0, 1000, "开头"), Segment(7_009_000, 7_010_000, "结尾")]
    assert gap_text(notes_coverage(_notes([1]), late)) == "1:56:49 之后的内容"


@pytest.mark.parametrize("empty", range(4))
def test_one_empty_window_out_of_four_is_incomplete(empty):
    """分 4 段整理，其中任意一段返回空、其余三段全部引用：必须判为不完整。"""
    segments = _segments(1500, 100)
    bounds = [(n * 375 + 1, n * 375 + 376) for n in range(4)]
    replies = [json.dumps(_note_payload(points=[] if n == empty else list(range(*bounds[n]))), ensure_ascii=False)
               for n in range(4)]
    result = extract_lecture(FakeProvider(replies, _agy_channel()), segments, [], CourseSettings(subject="产业微生物学"))
    assert result.windows == 4
    coverage = notes_coverage(result.output, segments)
    assert coverage.incomplete and not coverage.no_evidence
    assert (coverage.gap_chars, coverage.gap_start_ms) == (37_500, (bounds[empty][0] - 1) * 1000)


def test_library_coverage_matches_notes_coverage_without_reading_transcript(m1_env, monkeypatch):
    segments = _segments(100, 100, step_ms=60_000)
    samples = [_notes([]), _notes([999]), _notes([], examples=[50]), _notes(list(range(1, 56))),
               _notes(list(range(46, 101))), _notes([*range(1, 13), *range(71, 101)]), _notes(list(range(1, 101)))]
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        assert library_coverage(library, m1_env.lecture_id) is None
        library.replace_segments(m1_env.lecture_id, segments)
        monkeypatch.setattr(Library, "segments", lambda *args: pytest.fail("不应读取转写正文"))
        for sample in samples:
            library.save_notes(m1_env.lecture_id, sample, "fake", "fake-model")
            assert library_coverage(library, m1_env.lecture_id) == notes_coverage(sample, segments)


def _extract_again(env, new: list[int], old: list[int] | LectureNotes | None = None, *, state: str = "done",
                   retranscribed: bool = False) -> tuple[str, LectureNotes | None]:
    """100 句、每句 1 分钟 100 字的一讲：已有旧笔记 old（或它引用的句子），再整理出引用 new 的新笔记。

    返回（步骤说明或报错, 书库里最后的笔记）。retranscribed 表示旧笔记生成之后又重新转写过。
    """
    env.routes["LectureNotes"] = [json.dumps(_note_payload(points=new), ensure_ascii=False)]
    with Library(env.cfg.data_dir / "lecture.db") as library:
        library.replace_segments(env.lecture_id, _segments(100, 100, step_ms=60_000))
        library.set_step(env.lecture_id, "transcribe", "done", "100 句")
        if old is not None:
            library.save_notes(env.lecture_id, old if isinstance(old, LectureNotes) else _notes(old), "fake", "fake-model")
        if retranscribed:
            library.conn.execute("UPDATE lecture_note SET created_at = '2026-01-01T00:00:00'")
            library.conn.commit()
        library.set_step(env.lecture_id, "extract", state)
        try:
            detail = LectureRunner(env.cfg, library, library.lecture_by_id(env.lecture_id))._step_extract()[1]
        except RuntimeError as exc:
            detail = f"失败：{exc}"
        return detail, library.notes(env.lecture_id)


COMPLETE, TO_70, TO_3 = list(range(1, 101)), list(range(1, 71)), [1, 2, 3]


def test_notes_without_content_are_rejected(m1_env):
    detail, notes = _extract_again(m1_env, [])
    assert detail.startswith("失败：笔记没有知识点和例题，或没有引用课堂转写") and "已保留" not in detail
    assert notes is None
    detail, notes = _extract_again(m1_env, [], COMPLETE)
    assert "已保留原来的笔记" in detail and notes == _notes(COMPLETE)


@pytest.mark.parametrize("state", ["done", "failed", ""])
@pytest.mark.parametrize("old", [COMPLETE, TO_70], ids=["旧笔记完整", "旧笔记到70%"])
def test_worse_result_keeps_old_notes(m1_env, old, state):
    """整理步骤的状态不影响判断：例如课件重新匹配后，这一步的状态会被清空，但转写没变。"""
    detail, notes = _extract_again(m1_env, TO_3, old, state=state)
    assert detail == ("失败：这次整理漏掉了 03:00 之后的内容，比原来的笔记漏得更多；"
                      "已保留原来的笔记，请重试或换用其他模型")
    assert notes == _notes(old)


@pytest.mark.parametrize(("new", "old", "retranscribed", "missing"), [
    (TO_70, TO_3, False, "1:10:00 之后的内容"),  # 比旧的好
    (TO_70, TO_70, False, "1:10:00 之后的内容"),  # 一样
    (TO_3, COMPLETE, True, "03:00 之后的内容"),  # 重新转写过：旧笔记对不上，不比较
    (TO_3, None, False, "03:00 之后的内容"),
    (TO_70, _notes([], signals=COMPLETE), False, "1:10:00 之后的内容"),  # 旧笔记只有考点信号：没有依据，不值得保留
], ids=["更完整", "一样", "重新转写过", "没有旧笔记", "旧笔记只有信号"])
def test_incomplete_result_is_saved_with_notice(m1_env, new, old, retranscribed, missing):
    detail, notes = _extract_again(m1_env, new, old, retranscribed=retranscribed)
    assert f"；注意：{missing}没有整理进笔记" in detail
    assert notes == _notes(new)


def test_broken_old_notes_are_replaced_by_rerun(m1_env):
    """旧笔记 JSON 损坏：点「重新整理笔记」能换成新的并一直做完，模型只调用整理、整合各一次。"""
    client = _processed_client(m1_env)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        good = library.notes(m1_env.lecture_id)
        library.conn.execute("UPDATE lecture_note SET notes_json = '{坏'")
        library.conn.commit()
        before = sum(len(provider.calls) for provider in m1_env.provider_calls)
        LectureRunner(m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id),
                      RunOptions(force=frozenset({"extract"}))).run()
        assert sum(len(provider.calls) for provider in m1_env.provider_calls) == before + 2
        lecture = library.lecture_by_id(m1_env.lecture_id)
        assert library.notes(m1_env.lecture_id) == good and lecture.title == good.title
        assert lecture.step_state("book") == "done"
    assert "都整理好了" in client.get(f"/courses/{m1_env.course_id}").text


def test_old_notes_are_read_before_calling_model(m1_env, monkeypatch):
    """读旧笔记出错时还没有调用模型，不会白花一次用量。"""
    def fail(*_args):
        raise OSError("书库读取失败")

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        library.replace_segments(m1_env.lecture_id, _segments(3, 10))
        monkeypatch.setattr(Library, "notes", fail)
        with pytest.raises(OSError):
            LectureRunner(m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id))._step_extract()
    assert not any(provider.calls for provider in m1_env.provider_calls)


def test_exercise_lecture_with_only_examples_runs_through(m1_env, monkeypatch):
    """习题课只有例题、没有知识点：整讲流程能走完，不判失败，也不提示不完整。"""
    payload = _note_payload(points=[], examples=list(range(5, 41, 5)))
    m1_env.routes["LectureNotes"] = [json.dumps(payload, ensure_ascii=False)]
    m1_env.routes["IntegrationResult"] = [integration_json(payload)]
    monkeypatch.setattr(m1_env.asr, "transcribe", lambda wav, hotwords=(): _segments(40, 100))
    client = _processed_client(m1_env)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        lecture = library.lecture_by_id(m1_env.lecture_id)
        assert lecture.step_state("book") == "done" and "注意" not in lecture.status["extract"]["detail"]
        assert lecture.step_state("validate") == "done"
        assert lecture.status["validate"]["detail"] == "没有考点信号，无需校验"
    shelf = client.get("/").text
    assert "1 讲都整理好了" in shelf and "没有单独的考点" in shelf and "看每节课" in shelf


def _harness_channel(env, monkeypatch, **overrides) -> HarnessChannel:
    channel = HarnessChannel(
        name="agy_test", harness="antigravity", model="gemini-4-neon", **overrides,
    )
    monkeypatch.setattr(
        type(env.cfg), "profile_for_step",
        lambda self, step, override=None: channel,
    )
    return channel


def test_step_extract_resets_persistent_session_per_lecture_and_on_forced_course(m1_env, monkeypatch):
    processed = _run_inline(m1_env, "run", {})
    assert processed.result["summary"] == "处理了 1 讲"
    calls: list[tuple] = []
    broker_module = __import__("lecture_analyzer.llm.harness.broker", fromlist=["x"])
    monkeypatch.setattr(
        broker_module, "reset_scope_harness",
        lambda data_dir, course_id, purpose: calls.append((data_dir, course_id, purpose)) or ResetResult(1, 0),
    )

    channel = _harness_channel(m1_env, monkeypatch)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        runner = LectureRunner(m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id))
        runner._step_extract()
        runner._step_extract()
    assert calls == [
        (m1_env.cfg.data_dir, m1_env.course_id, f"extract:{m1_env.lecture_id}"),
        (m1_env.cfg.data_dir, m1_env.course_id, f"extract:{m1_env.lecture_id}"),
    ]

    calls.clear()
    channel.extract_session = "course"
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        runner = LectureRunner(m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id))
        runner._step_extract()
        assert calls == []
        runner = LectureRunner(
            m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id),
            RunOptions(force=frozenset({"extract"})),
        )
        runner._step_extract()
    assert calls == [(m1_env.cfg.data_dir, m1_env.course_id, f"extract-course:{m1_env.course_id}")]

    channel.extract_session = "lecture"
    before = sum(len(provider.calls) for provider in m1_env.provider_calls)
    for reset_result in (ResetResult(0, 0, unconfirmed=True), ResetResult(0, 1)):
        monkeypatch.setattr(
            broker_module, "reset_scope_harness", lambda *args, result=reset_result: result,
        )
        with Library(m1_env.cfg.data_dir / "lecture.db") as library:
            runner = LectureRunner(m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id))
            with pytest.raises(RuntimeError, match="稍后重试"):
                runner._step_extract()
    assert sum(len(provider.calls) for provider in m1_env.provider_calls) == before


def test_empty_run_is_not_counted_and_single_or_multiple_summary(m1_env):
    done = _run_inline(m1_env, "run", {"lectures": [m1_env.lecture_id]})
    assert done.result["summary"] == "处理了 1 讲"
    noop = _run_inline(m1_env, "run", {"lectures": [m1_env.lecture_id]})
    assert noop.state == "done"
    assert noop.result["summary"] == "这一讲都已经做好，没有改动；要重写笔记，请用「重做」" and noop.result["unchanged"]

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        other = library.add_lecture(course, 4, [m1_env.media])
    _run_inline(m1_env, "run", {"lectures": [m1_env.lecture_id, other.id]})
    multi = _run_inline(m1_env, "run", {"lectures": [m1_env.lecture_id, other.id]})
    assert multi.result["summary"].startswith("这些讲都已经做好，没有改动；")


def test_model_unavailable_in_stateless_and_persistent_paths(tmp_path, monkeypatch):
    log_path = tmp_path / "model.jsonl"
    provider = _agy_provider(tmp_path, monkeypatch, log_path=log_path, model="retired-model", unknown=True)
    with pytest.raises(ModelUnavailableError) as stateless:
        provider.generate_text([TextPart("hi")])
    assert "retired-model" in str(stateless.value)
    assert "gemini-4-neon" in str(stateless.value) and "claude-opus-5-5" in str(stateless.value)
    assert "请到设置页换一个型号" in str(stateless.value)

    channel = HarnessChannel(
        name="agy_test", harness="antigravity", model="retired-model",
        cleanup_conversation=False,
        env={"STUB_LOG": str(log_path), "STUB_UNKNOWN_MODEL": "1"}, timeout_s=30.0,
    )
    resolved = _write_stub(tmp_path, "fake_model.py", _ACP_STUB)
    session = AcpPersistentSession(
        AGY_SPEC, resolved, channel, {"STUB_LOG": str(log_path), "STUB_UNKNOWN_MODEL": "1"}, "sid",
    )
    request = HarnessRequest(
        profile=channel, parts=[TextPart("hi")], system=None, schema=None,
        effort=None, max_tokens=10,
    )
    with pytest.raises(ModelUnavailableError, match="请到设置页换一个型号") as persistent:
        session.turn(request)
    assert "retired-model" in str(persistent.value)
    payload = broker.error_payload(ModelUnavailableError("下线"))
    with pytest.raises(ModelUnavailableError):
        broker.raise_error(payload)


class _ModelClient:
    """只应答设置型号的假客户端：errors 里有报错的方法返回这个报错，其余成功。"""

    stderr_text = ""

    def __init__(self, errors: dict[str, str]) -> None:
        self.errors = errors
        self.methods: list[str] = []

    def call(self, method, params, **_kwargs):
        self.methods.append(method)
        if method in self.errors:
            return {"error": {"code": -32602, "message": self.errors[method]}}, ""
        return {"result": {"configOptions": [{"id": "model", "currentValue": "new-model"}]}}, ""


def _switch_model(client: _ModelClient):
    options = [{"id": "model", "currentValue": "gemini-4-neon", "options": [{"value": "gemini-4-neon"}]}]
    channel = HarnessChannel(name="agy", harness="antigravity", model="new-model")
    return _set_session_model(client, channel, "sid", "new-model", AGY_SPEC, config_options=options)


def test_unknown_model_from_set_model_still_tries_config_option():
    client = _ModelClient({"session/set_model": "Unknown model ID"})
    assert _switch_model(client) == [{"id": "model", "currentValue": "new-model"}]
    assert client.methods == ["session/set_model", "session/set_config_option"]


@pytest.mark.parametrize(("first", "second", "unavailable"), [
    ("Unknown model ID", "Internal failure", True),
    ("Method not found", "Unknown model ID", True),
    ("Method not found", "Internal failure", False),
])
def test_model_unavailable_when_either_attempt_reports_unknown_model(first, second, unavailable):
    client = _ModelClient({"session/set_model": first, "session/set_config_option": second})
    with pytest.raises(LLMError) as info:
        _switch_model(client)
    assert client.methods == ["session/set_model", "session/set_config_option"]
    assert isinstance(info.value, ModelUnavailableError) is unavailable
    if unavailable:
        assert "new-model" in str(info.value) and "当前可选型号：gemini-4-neon" in str(info.value)
    else:
        assert second in str(info.value)


def test_error_hints_cover_new_harness_errors():
    channel = HarnessChannel(name="agy", harness="antigravity", model="m")
    unavailable = diagnose(ModelUnavailableError("Unknown model ID"), channel)
    assert unavailable is not None and unavailable.field == "model"
    too_large = diagnose(InputTooLargeError("单条消息过大"), channel)
    assert too_large is not None and "能接受的长度" in too_large.message


def test_merge_notes_deduplicates_quotes_but_keeps_distinct_empty_quotes():
    signal = lambda **kw: Signal(
        type=kw.get("type", "exam_hint"), knowledge_point=kw.get("kp", "A"),
        strength=3, quote=kw.get("quote", ""), meaning="", segment_ids=kw.get("ids", [1]),
        slide_pages=kw.get("pages", []),
    )
    first = LectureNotes.model_validate({
        "title": "一", "outline": [], "knowledge_points": [], "examples": [], "homework": [],
        "signals": [
            signal(quote="一定会考。").model_dump(),
            signal(quote="", type="skipped_slide", pages=[1]).model_dump(),
        ],
    })
    second = LectureNotes.model_validate({
        "title": "二", "outline": [], "knowledge_points": [], "examples": [], "homework": [],
        "signals": [
            signal(quote="一定会考！").model_dump(),
            signal(quote="", type="skipped_slide", pages=[2]).model_dump(),
            signal(quote="", type="skipped_slide", pages=[1]).model_dump(),
        ],
    })
    merged = merge_notes([first, second])
    assert len(merged.signals) == 3
    assert [s.slide_pages for s in merged.signals[1:]] == [[1], [2]]
    assert merge_notes([first]) is first


def _save_incomplete(m1_env, *, points: list[int], step_ms: int = 1000) -> None:
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        library.replace_segments(m1_env.lecture_id, _segments(20, 200, step_ms))
        library.save_notes(m1_env.lecture_id, _notes(points), "fake", "fake-model")


def test_web_and_doctor_show_incomplete_notes(m1_env, monkeypatch):
    client = _processed_client(m1_env)
    assert "缺一段" not in client.get("/").text and "缺一段" not in client.get(f"/courses/{m1_env.course_id}").text
    assert "strip-note" not in client.get(f"/lectures/{m1_env.lecture_id}").text.split('id="notice"', 1)[1].split('class="notes"', 1)[0]

    _save_incomplete(m1_env, points=[1])
    assert "缺一段" not in client.get("/").text  # 能看就先看，缺一段只在「每节课」和那一讲里说
    course = client.get(f"/courses/{m1_env.course_id}").text
    assert "其中 1 讲的笔记缺一段" in course and ">补上</button>" in course and 'data-state="gap"' in course
    assert 'name="force" value="extract"' in course
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        assert _row_states(library, m1_env.course_id) == ["gap"]
    lecture_page = client.get(f"/lectures/{m1_env.lecture_id}").text
    assert "<b>笔记缺 00:01 之后的一段</b>" in lecture_page and ">补上</button>" in lecture_page

    _save_incomplete(m1_env, points=[])
    lecture_page = client.get(f"/lectures/{m1_env.lecture_id}").text
    assert "<b>还没有写出笔记</b>" in lecture_page and "重写笔记" in lecture_page
    assert "<b>笔记缺" not in lecture_page

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        library.reset_steps(m1_env.lecture_id, ["extract"])
    lecture_page = client.get(f"/lectures/{m1_env.lecture_id}").text
    # 测试配置里的模型都没有密钥：开始不了，和课程页一样指到设置；填好了才给「接着做」
    assert "还没有写出笔记" not in lecture_page and "<b>AI 还不能用，整理不了录音</b>" in lecture_page
    with monkeypatch.context() as patch:
        patch.setattr("lecture_analyzer.web.lecture_page.unready_models", lambda cfg, ready: [])
        assert "接着做" in client.get(f"/lectures/{m1_env.lecture_id}").text
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        library.set_step(m1_env.lecture_id, "extract", "failed", "模拟失败")
    lecture_page = client.get(f"/lectures/{m1_env.lecture_id}").text
    assert "这一讲停下了：模拟失败" in lecture_page and "接着做" in lecture_page

    report = doctor.run_doctor(m1_env.cfg.source)
    check = next(item for item in report.checks if item.key == "notes")
    assert check.title == "笔记完整性" and check.status == doctor.STATUS_NOTE
    assert "药理学 第 3 讲" in check.detail


def test_doctor_still_works_after_a_part_is_confirmed_off_topic(m1_env):
    """确认过「这段不是这门课的」以后，检查照样能跑完，那一段也不算缺；设置里的「打包出错记录」用的就是它。"""
    client = _processed_client(m1_env)
    _save_incomplete(m1_env, points=[1])
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        confirm_off_topic(library, m1_env.lecture_id, 1000, None, "left_on")
    check = next(item for item in doctor.run_doctor(m1_env.cfg.source).checks if item.key == "notes")
    assert check.status == doctor.STATUS_OK and check.detail == "没有不完整的笔记"
    token = client.get("/settings").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    response = client.post("/settings/diagnostics/bundle", data={"csrf": token})
    assert response.status_code == 200 and response.headers["content-type"].startswith("application/zip")


def test_incomplete_notice_is_kept_when_missing_part_starts_at_zero(m1_env):
    """只引用了第一句、第二句在第 1 秒内开始：时间是 00:00，提示也不能消失。"""
    client = _processed_client(m1_env)
    _save_incomplete(m1_env, points=[1], step_ms=400)
    page = client.get(f"/lectures/{m1_env.lecture_id}").text
    assert "<b>笔记缺 00:00 之后的一段</b>" in page


def test_incomplete_takes_priority_over_stale_memory(m1_env):
    """修好前面的讲之后，后面的讲变成待更新：不能盖住「笔记不完整」，按钮也必须是重新整理。"""
    client = _processed_client(m1_env)
    _save_incomplete(m1_env, points=[1])
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        assert mark_stale(library, course, library.lecture_by_id(m1_env.lecture_id))
        lecture = library.lecture_by_id(m1_env.lecture_id)
        assert lecture.step_state("integrate") == "stale" and lecture.step_state("book") == "done"
        assert _row_states(library, m1_env.course_id) == ["gap"]
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert "其中 1 讲的笔记缺一段" in page and ">补上</button>" in page
    assert "重新分章</button>" not in page and "接着做" not in page  # 这两个都不会补齐笔记；「更多」里也不提重新分章

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:  # 再加一讲笔记完整、只是待更新的
        other = library.add_lecture(library.course_by_id(m1_env.course_id), 4, [m1_env.media])
        library.set_step(other.id, "integrate", "stale")
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert "1 讲的笔记缺一段" in page and page.count('data-state="gap"') == 1
    shelf = client.get("/").text  # 都不挡着看，首页一个字不提
    assert "缺一段" not in shelf and "重新分章" not in shelf


def _row_states(library, course_id):
    """每节课里各讲现在算什么状态（页面上的 data-state）。"""
    course = library.course_by_id(course_id)
    lectures = library.lectures(course)
    return [row.state for row in lecture_rows(library, course, lectures, [], [], [], lectures)]


def test_incomplete_state_depends_on_step_progress(m1_env):
    _processed_client(m1_env)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        def state() -> str:
            return _row_states(library, m1_env.course_id)[0]

        library.reset_steps(m1_env.lecture_id, ["book"])
        library.set_step(m1_env.lecture_id, "integrate", "stale")  # 整合过、还没上架就变成待更新
        assert state() == "old"  # 笔记是全的，只是可以重新分章
        library.reset_steps(m1_env.lecture_id, ["validate", "integrate"])  # 刚重新整理完，后面的步骤还在跑
        assert state() == "todo"
        library.set_step(m1_env.lecture_id, "validate", "failed")
        assert state() == "stopped"


def test_shelf_and_course_open_when_note_json_is_broken(m1_env):
    """算完整性时读到损坏的笔记，按不完整显示，不能让书架页和课程页打不开。"""
    client = _processed_client(m1_env)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        library.conn.execute("UPDATE lecture_note SET notes_json = '{坏'")
        library.conn.commit()
    assert client.get("/").status_code == 200
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:  # 知识点列表另外会读笔记，这里只看讲次状态
        CourseMemory(library).reset(m1_env.course_id)
    page = client.get(f"/courses/{m1_env.course_id}")
    assert page.status_code == 200 and 'data-state="gap"' in page.text and "还没有写出笔记" in page.text


def test_doctor_keeps_checking_after_one_unreadable_note(m1_env):
    _processed_client(m1_env)
    _save_incomplete(m1_env, points=[1])
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        broken = library.add_lecture(course, seq=1, media=[Path("broken.wav")])
        library.conn.execute(
            "INSERT INTO lecture_note (lecture_id, notes_json, model_profile, model, created_at)"
            " VALUES (?, '{坏', 'fake', 'fake', '2026-01-01')", (broken.id,),
        )
        library.conn.commit()
    check = next(item for item in doctor.run_doctor(m1_env.cfg.source).checks if item.key == "notes")
    assert check.status == doctor.STATUS_NOTE
    assert "不完整的讲：药理学 第 3 讲" in check.detail
    assert "笔记读取失败的讲：药理学 第 1 讲" in check.detail
