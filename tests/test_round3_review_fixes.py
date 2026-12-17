"""第三轮第 1 批统筹方审阅发现（R1–R13 及额外 A–D）的回归测试。"""

from __future__ import annotations

import json
import re
import subprocess
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from keyring.errors import KeyringError
from rich.console import Console
from typer.testing import CliRunner

from lecture_analyzer import archive, cli, cli_common, cli_materials
from lecture_analyzer.archive import ArchiveError
from lecture_analyzer.asr.base import Segment
from lecture_analyzer.cli import app as cli_app
from lecture_analyzer.config import load_config
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.job_runner import log_path
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.knowledge import CourseMemory, LectureCache
from lecture_analyzer.library import Library, LibraryError, downstream_steps
from lecture_analyzer.library_schema import SCHEMA_VERSION
from lecture_analyzer.llm import ImagePart, LLMError, ModelProfile, Usage
from lecture_analyzer.llm.openai_compat import OpenAICompatProvider
from lecture_analyzer.pipeline import integrate as integrate_module
from lecture_analyzer.pipeline import qa as qa_module
from lecture_analyzer.pipeline.exam_plan import KEYWORDS, transcript_excerpt
from lecture_analyzer.pipeline.integrate import (
    IntegrateContext, integrate_through, plan_rebuild, rebuild, restore_prefix,
)
from lecture_analyzer.pipeline.memory import Section, assemble, input_budget
from lecture_analyzer.pipeline.qa import answer_question, clean_citations
from lecture_analyzer.pipeline.validate import validate_signals
from lecture_analyzer.qa_attachments import save_attachment
from lecture_analyzer.schemas import LectureNotes
from lecture_analyzer.web import create_app, views

from .conftest import REPO_ROOT, RoutingProvider, make_profile
from .test_pipeline_run import _run
from .test_web import _post
from .test_web_analysis import _client


def _notes(*names: str) -> LectureNotes:
    return LectureNotes(
        title=names[0],
        outline=list(names),
        examples=[],
        homework=[],
        signals=[],
        knowledge_points=[
            {"name": n, "summary_md": f"{n}要点", "slide_pages": [], "segment_ids": [1], "minutes": 5}
            for n in names
        ],
    )


def _int_json(*names: str) -> str:
    return json.dumps({
        "knowledge_points": [
            {"note_kp": i, "target": "new", "name": n, "chapter": "总论", "role": "first", "aliases": []}
            for i, n in enumerate(names, 1)
        ],
        "signals": [],
        "references": [],
    }, ensure_ascii=False)


def _int_ctx(lib: Library, *answers: str) -> IntegrateContext:
    return IntegrateContext(
        lib, CourseMemory(lib), RoutingProvider({"IntegrationResult": list(answers)}, make_profile())
    )


# ---------- R1：过时 L2 整合日志不得重放 ----------


def test_r1_stale_prefix_lecture_after_add_part_does_not_replay_old_log(tmp_path: Path):
    """R1 场景 1：integrate=stale 的讲被追加节清空状态后，重建课程记忆不得重放其旧前缀下的 L2 日志。"""
    segs = [Segment(0, 1000, "原话")]
    with Library(tmp_path / "lecture.db") as lib:
        course = lib.add_course("药理", CourseSettings(subject="药理学"))
        ids = {}
        for seq in (1, 2, 3, 4):
            lec = lib.add_lecture(course, seq, [tmp_path / f"{seq}.wav"])
            lib.replace_segments(lec.id, segs)
            n = _notes(f"概念{seq}")
            lib.save_notes(lec.id, n, "fake", "fake-model")
            lib.replace_signals(lec.id, validate_signals(n.signals, segs))
            lib.set_step(lec.id, "extract", "done")
            lib.set_step(lec.id, "validate", "done")
            ids[seq] = lec.id
        integrate_through(
            _int_ctx(lib, *(_int_json(f"概念{s}") for s in (1, 2, 3, 4))),
            course,
            lib.lecture_by_id(ids[4]),
        )

        # 第 2 讲更新笔记并重新整合，第 3、4 讲变为 stale
        new2 = _notes("新A", "新B")
        lib.save_notes(ids[2], new2, "fake", "fake-model")
        lib.replace_signals(ids[2], validate_signals(new2.signals, segs))
        lib.reset_steps(ids[2], ["integrate"])
        integrate_through(_int_ctx(lib, _int_json("新A", "新B")), course, lib.lecture_by_id(ids[2]))
        assert lib.lecture_by_id(ids[3]).step_state("integrate") == "stale"

        # 给 stale 的第 3 讲追加节：不得保留 log_current 标记
        lib.add_part(ids[3], tmp_path / "3-2.wav")
        assert lib.lecture_by_id(ids[3]).step_state("integrate") == ""
        assert views.lecture_state(lib.lecture_by_id(ids[3])) == ("pending", "待处理")

        # 重建课程记忆：第 3 讲旧日志应被丢弃、不可重放，K3「新B」不得错并「概念3」
        assert [lec.seq for lec in plan_rebuild(lib, CourseMemory(lib), course, None)] == [4]
        outcome = rebuild(_int_ctx(lib, _int_json("概念4")), course)
        assert outcome is not None
        assert outcome.replayed == 2
        assert [lec.seq for lec in outcome.integrated] == [4]
        assert CourseMemory(lib).log(ids[3]) is None

        tree = {kp.name: kp for kp in CourseMemory(lib).tree(course)}
        assert "概念3" not in tree["新B"].aliases
        assert sorted({a.seq for a in tree["新B"].appearances}) == [2]
        assert sorted(tree) == ["新A", "新B", "概念1", "概念4"]


def test_r1_failed_or_paused_new_notes_after_add_part_does_not_replay_old_log(tmp_path: Path):
    """R1 场景 2：重跑 extract 写出新笔记后 integrate 失败或尚未跑就追加节，后续整合不得重放旧笔记的日志。"""
    segs = [Segment(0, 1000, "原话")]
    assert SCHEMA_VERSION >= 5  # R1 修复不引入额外迁移（v6 起新增按题型总复习表）

    for fail_integrate in (True, False):
        sub = tmp_path / ("failed" if fail_integrate else "paused")
        sub.mkdir()
        with Library(sub / "lecture.db") as lib:
            course = lib.add_course("药理", CourseSettings(subject="药理学"))
            ids = {}
            for seq in (1, 2, 3):
                lec = lib.add_lecture(course, seq, [sub / f"{seq}.wav"])
                lib.replace_segments(lec.id, segs)
                n = _notes(f"旧概念{seq}")
                lib.save_notes(lec.id, n, "fake", "fake-model")
                lib.replace_signals(lec.id, validate_signals(n.signals, segs))
                lib.set_step(lec.id, "extract", "done")
                lib.set_step(lec.id, "validate", "done")
                ids[seq] = lec.id
            integrate_through(
                _int_ctx(lib, _int_json("旧概念1"), _int_json("旧概念2")),
                course,
                lib.lecture_by_id(ids[2]),
            )

            # 第 1 讲写出新笔记并校验，但 integrate 失败（或暂停未执行）
            new1 = _notes("新知识点A", "新知识点B")
            lib.save_notes(ids[1], new1, "fake", "fake-model")
            lib.set_step(ids[1], "extract", "done", reset=downstream_steps("extract"))
            lib.replace_signals(ids[1], validate_signals(new1.signals, segs))
            lib.set_step(ids[1], "validate", "done", reset=downstream_steps("validate"))
            if fail_integrate:
                lib.set_step(ids[1], "integrate", "failed", "LLMError: 中转站超时")

            # 给第 1 讲追加节
            lib.add_part(ids[1], sub / "1-2.wav")
            assert lib.lecture_by_id(ids[1]).step_state("integrate") == ""
            assert views.lecture_state(lib.lecture_by_id(ids[1])) == ("pending", "待处理")

            # 处理第 3 讲：第 1 讲旧日志不得重放，且应置 pending 使第 2、3 讲重新整合
            outcome = integrate_through(
                _int_ctx(lib, _int_json("旧概念2"), _int_json("旧概念3")),
                course,
                lib.lecture_by_id(ids[3]),
            )
            assert outcome.replayed == 0
            assert [lec.seq for lec in outcome.integrated] == [2, 3]
            assert CourseMemory(lib).log(ids[1]) is None
            names = [kp.name for kp in CourseMemory(lib).tree(course)]
            assert "旧概念1" not in names
            assert names == ["旧概念2", "旧概念3"]


def test_r1_restore_prefix_rejects_stale_snapshot(tmp_path: Path):
    """R1：restore_prefix 同样不得重放非 done 状态的旧整合日志。"""
    segs = [Segment(0, 1000, "原话")]
    with Library(tmp_path / "lecture.db") as lib:
        course = lib.add_course("药理", CourseSettings(subject="药理学"))
        ids = {}
        for seq in (1, 2, 3):
            lec = lib.add_lecture(course, seq, [tmp_path / f"{seq}.wav"])
            lib.replace_segments(lec.id, segs)
            n = _notes(f"概念{seq}")
            lib.save_notes(lec.id, n, "fake", "fake-model")
            lib.replace_signals(lec.id, validate_signals(n.signals, segs))
            lib.set_step(lec.id, "extract", "done")
            lib.set_step(lec.id, "validate", "done")
            ids[seq] = lec.id
        integrate_through(
            _int_ctx(lib, _int_json("概念1"), _int_json("概念2"), _int_json("概念3")),
            course,
            lib.lecture_by_id(ids[3]),
        )
        lib.set_step(ids[1], "integrate", "stale", "待更新")
        lib.add_part(ids[1], tmp_path / "1-2.wav")

        stale = restore_prefix(lib, CourseMemory(lib), course, before_seq=3)
        assert CourseMemory(lib).log(ids[1]) is None
        assert CourseMemory(lib).tree(course) == []
        assert [lec.seq for lec in stale] == [2, 3]


# ---------- R2：解压预算作用域为单个顶层压缩包及其嵌套内容 ----------


def test_r2_multiple_top_level_and_folder_archives_have_independent_budgets(tmp_path: Path, monkeypatch):
    """R2 回归：一次导入多个顶层压缩包或含多个压缩包的文件夹，各顶层压缩包独立计算预算。"""
    folder = tmp_path / "资料"
    folder.mkdir()
    zips: list[Path] = []
    for n in range(3):
        z = folder / f"扫描第{n + 1}套.zip"
        with zipfile.ZipFile(z, "w") as zf:
            for i in range(8):
                zf.writestr(f"第{n + 1}套/{i:02d}.jpg", b"\xff\xd8\xff" + b"0" * 100)
        zips.append(z)

    # 单包 8 文件 / ~824B 远低于上限 15 文件 / 2000B，但 3 个包合计 24 文件 / ~2472B 超过单包上限
    monkeypatch.setattr(archive, "MAX_FILES", 15)
    monkeypatch.setattr(archive, "MAX_TOTAL_BYTES", 2000)

    res_multi = archive.expand(zips, tmp_path / "st-multi")
    assert len(res_multi.documents) == 3

    res_folder = archive.expand([folder], tmp_path / "st-folder")
    assert len(res_folder.documents) == 3


# ---------- R3：考试方案多语关键词收窄与开头段保底 ----------


def test_r3_everyday_foreign_words_ignored_and_lead_preserved():
    """R3 回归：日常外语词不再误命中 KEYWORDS；且即使关键词高频出现，开头段也不因合并被整段裁掉。"""
    # 歧义大的日常词不应命中
    for everyday in (
        "So these data points give us the final value of the score function.",
        "What is the grade of this tumor?",
        "이 부분은 중간에 다시 설명하겠습니다",
        "오늘 과제와 출석 및 성적을 확인하세요",
        "この単位とテストと記述に注意してください",
    ):
        assert KEYWORDS.search(everyday) is None, f"日常词不应命中：{everyday}"

    # 明确考试复合词应命中
    for exam_phrase in (
        "The final exam will be closed-book.",
        "The midterm exam has multiple-choice questions.",
        "중간고사 및 기말고사 배점을 안내합니다.",
        "期末試験と中間試験の配点について説明します。",
    ):
        assert KEYWORDS.search(exam_phrase) is not None, f"考试复合词应命中：{exam_phrase}"

    # 复现韩语 90 分钟课（claude, tokens_per_char=1.2, budget=40000）
    ko_segs = []
    for i in range(1080):
        ms = i * 5000
        if i == 3:
            text = "기말 시험은 오픈북이고 객관식 이십 문항입니다 잘 기억하세요"
        elif i % 36 == 0 and i > 0:
            text = "이 부분은 중간에 다시 한 번 정리하고 넘어가겠습니다 여러분"
        else:
            text = "다음 식을 보면 이 값이 어떻게 변하는지 알 수 있습니다 그렇죠"
        ko_segs.append(Segment(ms, ms + 5000, text))
    claude = ModelProfile(
        name="claude", adapter="anthropic", model="c", max_context=1_000_000, max_output=64_000, tokens_per_char=1.2,
    )
    ko_items = transcript_excerpt(ko_segs, 40, 2)
    ko_assembled = assemble(
        [Section("课堂转写摘录", ko_items, trim_rank=1, empty_text="（没有）")],
        input_budget(claude, 40_000),
        claude,
        fixed_chars=3000,
    )
    assert "기말 시험" in ko_assembled.text

    # 复现英语 90 分钟课（gemini, tokens_per_char=0.85, budget=40000）
    en_segs = []
    for i in range(900):
        ms = i * 6000
        if i == 5:
            text = "The midterm exam is closed book and worth thirty percent of your grade."
        elif i % 30 == 0 and i > 0:
            text = "So these data points give us the final value of the score function we computed."
        else:
            text = "Now let us look at the next derivation of this estimator and its variance carefully."
        en_segs.append(Segment(ms, ms + 6000, text))
    gemini = ModelProfile(
        name="gemini", adapter="openai_compat", model="g", max_context=1_000_000, max_output=32_768,
        tokens_per_char=0.85,
    )
    en_items = transcript_excerpt(en_segs, 40, 2)
    en_assembled = assemble(
        [Section("课堂转写摘录", en_items, trim_rank=1, empty_text="（没有）")],
        input_budget(gemini, 40_000),
        gemini,
        fixed_chars=3000,
    )
    assert "midterm exam" in en_assembled.text

    # 结构保底：即使 90 分钟课里真关键词（final exam）每 3 分钟出现一次，开头段单独成块，绝不被整段裁掉
    dense_segs = []
    for i in range(900):
        ms = i * 6000
        if i == 5:
            text = "The midterm exam is closed book and worth thirty percent of your grade."
        elif i % 30 == 0 and i > 0:
            text = "Remember this formula will appear on the final exam next month definitely."
        else:
            text = "Now let us look at the next derivation of this estimator and its variance carefully."
        dense_segs.append(Segment(ms, ms + 6000, text))
    dense_items = transcript_excerpt(dense_segs, 40, 2)
    assert len(dense_items) >= 2  # 开头段不能和后面的窗口连成一整块
    dense_assembled = assemble(
        [Section("课堂转写摘录", dense_items, trim_rank=1, empty_text="（没有）")],
        input_budget(gemini, 40_000),
        gemini,
        fixed_chars=3000,
    )
    assert "midterm exam" in dense_assembled.text


# ---------- R4：supplement_md 去掉 K 编号 ----------


def test_r4_clean_citations_strip_only_removes_k_ids(m1_env, monkeypatch):
    """R4 回归：supplement_md 的 strip_only 必须能去掉 [K3]、[N2, K7] 等知识点编号，同时保留术语。"""
    cleaned, _ = clean_citations(
        "受体脱敏见 [K3]；另见 [N2, K7] 和 [k 3]；[H1] 受体；[M1]。",
        set(),
        strip_only={"N2", "K3", "K7"},
    )
    # 复核修复：整组引用被删干净时连同前面的空格一起去掉；悬空引导词与两侧都是汉字的空格一并清理
    assert cleaned == "受体脱敏；另见和；[H1] 受体；[M1]。"

    _run(m1_env)
    routes = {
        "QARetrieval": [json.dumps({"knowledge_points": ["K1"], "lectures": []})],
        "QAAnswer": [json.dumps({
            "found": True,
            "answer_md": "抗血凝 [N1]。",
            "supplement_md": "详见 [K1] 与 [N1, K1]，以及 [H1] 受体和 [M1] 巨噬细胞。",
        }, ensure_ascii=False)],
    }
    monkeypatch.setattr(
        qa_module,
        "create_provider",
        lambda p: RoutingProvider(routes, p.model_copy(update={"model": "fake"})),
    )
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        res = answer_question(m1_env.cfg, library, course, "阿司匹林是什么？", report=lambda _: None)
    assert "[K1]" not in res["supplement_md"] and "[N1]" not in res["supplement_md"]
    assert "[H1]" in res["supplement_md"] and "[M1]" in res["supplement_md"]


# ---------- R5 & R13：D-1 规则简化与 OPENAI_BASE_URL 行为 ----------


def test_r5_simplified_d1_rule_and_openai_base_url_env(monkeypatch):
    """R5 回归：设置了 OPENAI_BASE_URL 时放行并标注来源；未设且无地址时仅 OPENAI_API_KEY 放行，其余拦截并如实报错。"""
    monkeypatch.delenv("GEMINI_BASE_URL", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "sk-gem-test")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-test")
    monkeypatch.setenv("BAILIAN_KEY", "sk-qwen-test")
    monkeypatch.setenv("MARKET_GPT_KEY", "sk-market-test")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-test")

    gemini = make_profile(
        name="gemini", adapter="openai_compat", model="gemini-2.5-pro",
        api_key_env="GEMINI_API_KEY", base_url=None, base_url_env="GEMINI_BASE_URL",
    )
    gemini_via_openai_env = make_profile(
        name="gemini", adapter="openai_compat", model="gemini-2.5-pro",
        api_key_env="GEMINI_API_KEY", base_url=None, base_url_env="OPENAI_BASE_URL",
    )
    deepseek = make_profile(
        name="deepseek", adapter="openai_compat", model="deepseek-chat",
        api_key_env="DEEPSEEK_API_KEY", base_url=None,
    )
    bailian = make_profile(
        name="bailian", adapter="openai_compat", model="qwen3-max",
        api_key_env="BAILIAN_KEY", base_url=None,
    )
    market = make_profile(
        name="mk", adapter="openai_compat", model="gpt-4o",
        api_key_env="MARKET_GPT_KEY", base_url="https://relay.example/v1",
    )
    gpt = make_profile(
        name="gpt", adapter="openai_compat", model="gpt-5",
        api_key_env="OPENAI_API_KEY", base_url=None, base_url_env="OPENAI_BASE_URL",
    )

    # 1. 进程设置了 OPENAI_BASE_URL：留空档案一律放行，endpoint_label 标明来自 OPENAI_BASE_URL
    monkeypatch.setenv("OPENAI_BASE_URL", "https://relay.example/v1")
    for prof in (gemini, deepseek, bailian):
        assert not prof.missing_base_url
        assert prof.endpoint_label() == "https://relay.example/v1（来自 OPENAI_BASE_URL）"
        provider = OpenAICompatProvider(prof)
        assert str(provider._client.base_url).rstrip("/") == "https://relay.example/v1"

    # 2. 进程未设置 OPENAI_BASE_URL：仅 OPENAI_API_KEY 放行，其余非 OpenAI 密钥全部拦截（含漏拦的两种情况）
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    assert not gpt.missing_base_url
    assert gpt.endpoint_label() == "OpenAI 官方 (api.openai.com)"
    assert OpenAICompatProvider(gpt)._client is not None

    assert not market.missing_base_url
    assert OpenAICompatProvider(market)._client is not None

    for prof, key_name in (
        (gemini, "GEMINI_API_KEY"),
        (gemini_via_openai_env, "GEMINI_API_KEY"),
        (deepseek, "DEEPSEEK_API_KEY"),
        (bailian, "BAILIAN_KEY"),
    ):
        assert prof.missing_base_url
        with pytest.raises(LLMError) as exc_info:
            OpenAICompatProvider(prof)
        msg = str(exc_info.value)
        assert key_name in msg and "api.openai.com" in msg


def test_r13_cli_models_with_host_openai_base_url(example_config: Path, monkeypatch):
    """R13 回归：宿主设置了 OPENAI_BASE_URL 时，lec models 如实标注来自 OPENAI_BASE_URL，不把 gemini 标成缺少地址。"""
    monkeypatch.delenv("GEMINI_BASE_URL", raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://proxy.example/v1")
    console = Console(width=240)
    for module in (cli, cli_common, cli_materials):
        monkeypatch.setattr(module, "console", console)

    result = CliRunner().invoke(cli_app, ["models", "--config", str(example_config)])
    assert result.exit_code == 0, result.output
    gemini_line = next(line for line in result.output.splitlines() if "gemini" in line and "openai_compat" in line)
    assert "https://proxy.example/v1" in gemini_line and "OPENAI_BASE_URL" in gemini_line


# ---------- R6：单模型快速配置确认框 ----------


def test_r6_quick_single_model_form_has_confirm_with_step_count(m1_env):
    """R6 回归：单模型快速配置表单必须带 data-confirm，并写明会覆盖几个步骤。"""
    client = _client(m1_env)
    html = client.get("/settings").text
    match = re.search(r'<form[^>]*id="quick-single-model"[^>]*>', html)
    assert match is not None
    tag = match.group(0)
    confirm = re.search(r'data-confirm="([^"]+)"', tag)
    assert confirm is not None, "单模型快速配置表单缺少 data-confirm"
    assert re.search(r"(?:\d+|\{n\})\s*个步骤", confirm.group(1)), f"确认文案应写明覆盖几个步骤：{confirm.group(1)}"


# ---------- R7 & R8：CSS [hidden] 规则不被 .line / .pill 覆盖 ----------


def test_r7_r8_css_hidden_rule_protects_line_and_pill():
    """R7 / R8 回归：style.css 必须确保 [hidden] 能隐藏 display:grid 的 .line 与 display:inline-flex 的 .pill。"""
    css = (REPO_ROOT / "src" / "lecture_analyzer" / "web" / "static" / "style.css").read_text(encoding="utf-8")
    has_global = bool(re.search(r"\[hidden\]\s*\{[^}]*display\s*:\s*none\s*!important", css))
    has_specific = (
        bool(re.search(r"\.line\[hidden\]\s*\{[^}]*display\s*:\s*none", css))
        and bool(re.search(r"\.(?:pill|remote-model-item)\[hidden\]\s*\{[^}]*display\s*:\s*none", css))
    )
    assert has_global or has_specific


# ---------- R9：删除对话时日志被占用不 500，且附件必须清理 ----------


def test_r9_delete_thread_with_locked_log_returns_303_and_cleans_attachments(m1_env, monkeypatch):
    """R9 回归：Windows 上日志文件被占用时删除问答对话不返回 500，且已用附件仍被清理。"""
    _run(m1_env)
    routes = {"QARetrieval": [LLMError("上游限流")]}
    monkeypatch.setattr(
        qa_module,
        "create_provider",
        lambda p: RoutingProvider(routes, p.model_copy(update={"model": "fake"})),
    )
    client = _client(m1_env)
    cid = m1_env.course_id
    token = client.app.state.csrf_token
    up = client.post(
        f"/courses/{cid}/qa/attachments?name=a.txt",
        content=b"hello attachment",
        headers={"X-CSRF": token, "Content-Type": "application/octet-stream"},
    )
    assert up.status_code == 200
    att_id = up.json()["attachment"]["id"]
    _post(client, f"/courses/{cid}/qa", question="首问失败", attachment=att_id)

    db = m1_env.cfg.data_dir / "lecture.db"
    with Library(db) as library:
        jobs = JobStore(library).of_kind(library.course_by_id(cid), "qa")
    assert len(jobs) == 1
    lp = log_path(m1_env.cfg.data_dir, jobs[0].id)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.write_text("error log", encoding="utf-8")

    # 占住日志文件句柄（Windows 上 unlink 会抛 PermissionError）
    with lp.open("ab"):
        c2 = TestClient(client.app, base_url="http://127.0.0.1", follow_redirects=False, raise_server_exceptions=False)
        resp = _post(c2, f"/courses/{cid}/qa/1/delete")
    assert resp.status_code == 303

    att_dir = m1_env.cfg.data_dir / "qa_attachments"
    remaining = [p for p in att_dir.rglob("*") if p.is_file()]
    assert remaining == []


# ---------- R10：设置页合并保存避免半写入与内存不同步 ----------


def test_r10_save_profile_validates_key_before_write_and_syncs_memory_on_keyring_error(
    example_config: Path, memory_keyring, monkeypatch
):
    """R10 回归：非法密钥变量名在写盘前拦截不半写入；凭据管理器写入失败时刷新内存配置并明确提示。"""
    raw = example_config.read_text(encoding="utf-8")
    raw += (
        '\n[models.custom_bad]\nadapter = "openai_compat"\nmodel = "old-model"\n'
        'base_url = "https://relay.example/v1"\napi_key_env = "bad-key-name"\n'
    )
    example_config.write_text(raw, encoding="utf-8")
    cfg = load_config(example_config)
    client = TestClient(create_app(cfg), base_url="http://127.0.0.1", follow_redirects=False)

    # 场景 1：非法密钥变量名——不得先写磁盘再报错
    resp = _post(
        client, "/settings/models/custom_bad",
        model="new-model", base_url="https://relay2.example/v1", key="sk-test",
    )
    assert resp.status_code == 303
    disk = load_config(example_config).profile("custom_bad")
    mem = client.app.state.cfg.profile("custom_bad")
    assert disk.model == "old-model" and disk.base_url == "https://relay.example/v1"
    assert mem.model == "old-model" and mem.base_url == "https://relay.example/v1"
    page = client.get("/settings").text
    assert "变量名不合法" in page

    # 场景 2：变量名合法但凭据管理器写入抛 KeyringError——磁盘与内存必须同步，且提示型号和地址已保存、密钥失败
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_BASE_URL", raising=False)

    def broken_set(*args, **kwargs):
        raise KeyringError("凭据库被锁定")

    monkeypatch.setattr(memory_keyring, "set_password", broken_set)
    resp2 = _post(
        client, "/settings/models/gemini",
        model="gemini-2.5-pro", base_url="https://relay3.example/v1", key="sk-good",
    )
    assert resp2.status_code == 303
    assert load_config(example_config).profile("gemini").model == "gemini-2.5-pro"
    assert client.app.state.cfg.profile("gemini").model == "gemini-2.5-pro"
    assert client.app.state.cfg.profile("gemini").resolved_base_url() == "https://relay3.example/v1"
    page2 = client.get("/settings").text
    assert "型号和接口地址" in page2 and "密钥保存失败" in page2


# ---------- R11：已暂停任务的已耗时停止在 updated_at ----------


def test_r11_paused_job_elapsed_stops_at_updated_at(m1_env):
    """R11 回归：已暂停任务在服务端按 updated_at 算耗时、输出 data-finished，前端不再启动递增定时器。"""
    db = m1_env.cfg.data_dir / "lecture.db"
    created = (datetime.now() - timedelta(days=2)).isoformat(timespec="seconds")
    paused_at = (datetime.now() - timedelta(days=2) + timedelta(minutes=3)).isoformat(timespec="seconds")
    with Library(db) as library:
        course = library.course_by_id(m1_env.course_id)
        store = JobStore(library)
        job = store.add(course, "run", {"lectures": [m1_env.lecture_id], "force": []})
        store.start(job.id)
        store.pause(job.id)
        library.conn.execute("UPDATE job SET created_at=?, updated_at=? WHERE id=?", (created, paused_at, job.id))
        library.conn.commit()

    html = _client(m1_env).get(f"/jobs/{job.id}").text
    m = re.search(r'<span id="job-elapsed"([^>]*)>([^<]*)</span>', html)
    assert m is not None
    attrs, text = m.group(1), m.group(2)
    assert f'data-finished="{paused_at}"' in attrs
    assert text == "3 分 0 秒"

    app_js = (REPO_ROOT / "src" / "lecture_analyzer" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    assert "FINISHED.includes(box.dataset.state)" in app_js.split("function watchJobPage", 1)[1].split("async function poll", 1)[0]


# ---------- R12：打包启动器与 lec.cmd 清空 PYTHONPATH / PYTHONHOME ----------


def test_r12_launcher_and_lec_cmd_clear_python_env_vars():
    """R12 回归：launcher.cs 和 lec.cmd 必须清除 PYTHONPATH 与 PYTHONHOME，确保 worker 子进程不受宿主污染。"""
    launcher = (REPO_ROOT / "packaging" / "launcher.cs").read_text(encoding="utf-8")
    assert 'EnvironmentVariables.Remove("PYTHONPATH")' in launcher
    assert 'EnvironmentVariables.Remove("PYTHONHOME")' in launcher

    lec_cmd = (REPO_ROOT / "packaging" / "lec.cmd").read_text(encoding="utf-8")
    assert 'set "PYTHONPATH="' in lec_cmd
    assert 'set "PYTHONHOME="' in lec_cmd
    assert lec_cmd.index("setlocal") < lec_cmd.index('set "PYTHONPATH="')
    assert lec_cmd.index("setlocal") < lec_cmd.index('set "PYTHONHOME="')


# ---------- 额外 A：price_cache_read = 0 恢复原语义（按 price_in 计费） ----------


def test_extra_a_price_cache_read_zero_falls_back_to_price_in():
    """额外 A 回归：price_cache_read = 0 或未填表示未知，缓存命中 token 按 price_in 计费。"""
    usage = Usage(input_tokens=1_000_000, output_tokens=0, cache_read_tokens=500_000)
    zero_cache = make_profile(price_in=4.0, price_out=20.0, price_cache_read=0.0)
    default_cache = make_profile(price_in=4.0, price_out=20.0)
    priced_cache = make_profile(price_in=4.0, price_out=20.0, price_cache_read=0.2)

    assert zero_cache.estimate_cost(usage) == pytest.approx(1_000_000 * 4.0 / 1e6)
    assert default_cache.estimate_cost(usage) == pytest.approx(1_000_000 * 4.0 / 1e6)
    assert priced_cache.estimate_cost(usage) == pytest.approx((500_000 * 4.0 + 500_000 * 0.2) / 1e6)


# ---------- 额外 B：qa_retrieve 无视觉能力时降级跳过图片，qa 无视觉能力时才报错 ----------


def test_extra_b_qa_retrieve_without_vision_degrades_while_qa_requires_vision(m1_env, monkeypatch):
    """额外 B 回归：纯图片附件在 qa_retrieve 无视觉、qa 有视觉时降级放行；qa 无视觉时报错。"""
    import pymupdf

    _run(m1_env)
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 32, 32), False)
    pix.clear_with(255)
    att = save_attachment(m1_env.cfg.data_dir, m1_env.course_id, "题图.png", pix.tobytes("png"))

    created: list[RoutingProvider] = []
    routes = {
        "QARetrieval": [json.dumps({"knowledge_points": ["K1"], "lectures": []})],
        "QAAnswer": [json.dumps({"found": True, "answer_md": "见 [N1][F1]", "supplement_md": ""}, ensure_ascii=False)],
    }

    def fake_provider(profile):
        p = RoutingProvider(routes, profile.model_copy(update={"model": f"fake-{profile.name}"}))
        created.append(p)
        return p

    monkeypatch.setattr(qa_module, "create_provider", fake_provider)

    # 1. qa_retrieve 无视觉、qa 有视觉：检索不传 ImagePart，回答正常收到 ImagePart
    m1_env.cfg.models["gemini"] = m1_env.cfg.models["gemini"].model_copy(update={"vision": False})
    m1_env.cfg.models["claude"] = m1_env.cfg.models["claude"].model_copy(update={"vision": True})
    m1_env.cfg.steps["qa_retrieve"] = "gemini"
    m1_env.cfg.steps["qa"] = "claude"

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        res = answer_question(
            m1_env.cfg, library, course, "图里这道题怎么做？", report=lambda _: None, attachments=[att],
        )
    assert res["found"] is True
    calls = [c for p in created for c in p.calls]
    ret_call = next(c for c in calls if c["schema"].__name__ == "QARetrieval")
    ans_call = next(c for c in calls if c["schema"].__name__ == "QAAnswer")
    assert not any(isinstance(part, ImagePart) for part in ret_call["parts"])
    assert sum(isinstance(part, ImagePart) for part in ans_call["parts"]) == 1

    # 2. 回答档案也不支持看图时才报错
    m1_env.cfg.models["claude"] = m1_env.cfg.models["claude"].model_copy(update={"vision": False})
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        with pytest.raises(LibraryError, match="不支持图片输入"):
            answer_question(
                m1_env.cfg, library, course, "图里这道题怎么做？", report=lambda _: None, attachments=[att],
            )


# ---------- 额外 D：AJAX 测试连接与获取型号在服务端返回非 JSON（如 403 HTML）时给出易懂提示 ----------


def test_extra_d_ajax_probe_and_remote_handle_non_json_response(m1_env):
    """额外 D 回归：CSRF 过期返回 403 HTML 等非 JSON 时，前端给出易懂中文提示而非 JSON 解析报错。"""
    client = _client(m1_env)
    for url in ("/settings/models/claude/test", "/settings/models/claude/remote"):
        resp = client.post(url, data={}, headers={"Accept": "application/json"})
        assert resp.status_code == 403
        assert "application/json" not in resp.headers.get("content-type", "").lower()

    app_js = (REPO_ROOT / "src" / "lecture_analyzer" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    # 两个 AJAX 提交处理器都应走统一的 readJsonResponse，不得裸调 resp.json()，并对 403 非 JSON 提示页面已过期
    remote_block = app_js.split('form[data-fetch-remote]', 1)[1].split('form[data-test-profile]', 1)[0]
    test_block = app_js.split('form[data-test-profile]', 1)[1].split('form.review-toggle', 1)[0]
    assert "const data = await resp.json()" not in remote_block
    assert "const data = await resp.json()" not in test_block
    assert "readJsonResponse(resp" in remote_block and "readJsonResponse(resp" in test_block
    assert "页面已过期，请刷新后重试" in app_js
