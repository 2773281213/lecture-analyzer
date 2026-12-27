"""第四轮/第五轮第 2 组“稳定性止血”：外语专有名词、问答目录预算、云同步提醒、模型能力检测。"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lecture_analyzer import apphome, desktop
from lecture_analyzer.cli_common import load_cfg
from lecture_analyzer.knowledge import KPAppearance, KnowledgePoint
from lecture_analyzer.library import Library
from lecture_analyzer.llm import AudioPart, ImagePart, LLMError, LLMProvider, Usage
from lecture_analyzer.llm import probe as probe_module
from lecture_analyzer.llm.probe import CapabilityResult, check_capabilities
from lecture_analyzer.pipeline import qa as qa_module
from lecture_analyzer.pipeline.memory import Item, Section
from lecture_analyzer.pipeline.qa import answer_question
from lecture_analyzer.pipeline.report_input import Evidence
from lecture_analyzer.pipeline.review import ChapterInput
from lecture_analyzer.textnorm import strip_foreign_asides
from lecture_analyzer.web import create_app, settings_page

from .conftest import make_profile
from .test_pipeline_run import _run
from .test_qa import _fake_models, _inputs
from .test_web import _post

SMALL_RETRIEVAL = "\n".join([
    "## 提问范围",
    "整门课（共 1 讲）",
    "",
    "## 最近几轮对话",
    "（无）",
    "",
    "## 课程知识点",
    "[K1] 阿司匹林的剂量分段｜药理学总论｜第 3 讲",
    "",
    "## 各讲大纲",
    "第 3 讲「量效关系」：回顾受体；阿司匹林的三段剂量",
])
SMALL_ANSWER = "\n".join([
    "## 提问范围",
    "整门课（共 1 讲）",
    "",
    "## 之前的对话",
    "（无）",
    "",
    "## 相关知识点",
    "[K1] 阿司匹林的剂量分段｜药理学总论｜第 3 讲",
    "",
    "## 各讲大纲",
    "（无）",
    "",
    "## 笔记要点",
    "[N1] K1 · 第3讲笔记「阿司匹林的剂量分段」：小于 $75$ mg：**抗血凝**",
    "",
    "## 转写片段（老师讲课的原文）",
    "[T1] K1 · 第3讲 00:01：这个期末一定会考， 大家记住阿司匹林的三段剂量。",
    "",
    "## 老师原话（已与录音转写核对）",
    "[Q1] K1 · 提示考试·强度3 · 第3讲 00:01：「这个期末一定会考」",
    "",
    "## 资料里的题目",
    "（无）",
    "",
    "## 课件页",
    "（无）",
    "",
    "## 课堂例题",
    "（无）",
])


def _add_many_knowledge_points(env, count: int = 500) -> None:
    """直接往书库里放大量知识点，复现大课问答目录超过 40K 预算。"""
    filler = "细胞信号传导与受体调控机制的长名称" * 2
    with Library(env.cfg.data_dir / "lecture.db") as library:
        course_id = env.course_id
        lecture_id = env.lecture_id
        for index in range(count):
            key = 1000 + index
            name = f"第{index:04d}个知识点：{filler}"
            if index == count - 2:
                name = "特殊命中词：高频考点"
            aliases = json.dumps([f"别名{index}：{filler}"], ensure_ascii=False)
            cursor = library.conn.execute(
                "INSERT INTO knowledge_point(course_id, key, name, chapter, aliases) VALUES (?, ?, ?, ?, ?)",
                (course_id, key, name, "第十章 细胞信号转导与调控", aliases),
            )
            library.conn.execute(
                "INSERT INTO kp_lecture(kp_id, lecture_id, note_index, role, minutes) VALUES (?, ?, ?, 'first', 1)",
                (cursor.lastrowid, lecture_id, 1000 + index),
            )
            if index == count - 2:
                signal = library.conn.execute(
                    "INSERT INTO signal(lecture_id, type, knowledge_point, strength, quote, segment_ids, "
                    "slide_pages, valid, match_method, meaning) "
                    "VALUES (?, 'exam_hint', ?, 3, '这个期末一定会考', '[2]', '[]', 1, 'exact', '')",
                    (lecture_id, name),
                )
                library.conn.execute("INSERT INTO kp_signal(signal_id, kp_id) VALUES (?, ?)",
                                     (signal.lastrowid, cursor.lastrowid))
        library.conn.commit()


def test_foreign_asides_keep_proper_nouns():
    """S-1：括号中的外语专有名词保留，普通外语单词和短语仍删除。"""
    cases = {
        # 保留：单个首字母大写的专有名词、大小写混排、连字符复合词、原有缩写
        "系统（Linux）": "系统（Linux）",
        "容器（Docker）": "容器（Docker）",
        "激活函数（Softmax）": "激活函数（Softmax）",
        "基因（Gag）": "基因（Gag）",
        "蛋白（Ras）": "蛋白（Ras）",
        "框架（PyTorch）": "框架（PyTorch）",
        "生存分析（Kaplan-Meier）": "生存分析（Kaplan-Meier）",
        "病毒（HIV）": "病毒（HIV）",
        "遗传物质（DNA）": "遗传物质（DNA）",
        # 删除：普通单词、普通短语、带引出词的普通单词
        "受体（receptor）": "受体",
        "膜（cell membrane）": "膜",
        "现象（Receptor desensitization）": "现象",
        "受体（又称 receptor）": "受体",
        "过程（英文：apoptosis）": "过程",
        # 语言标签明确表示外语译名，即使首字母大写也删除
        "细胞凋亡（英文：Apoptosis）": "细胞凋亡",
        "（英语：Receptor）": "",
        "（原文：Docker）": "",
        "（韩文：Seoul）": "",
        # 非语言前缀仍按专有名词规则判断
        "系统（又称 Linux）": "系统（又称 Linux）",
        "病毒（简称 HIV）": "病毒（简称 HIV）",
        # 中外文混排按现有逐项逻辑处理：专有名词留下，普通外语词去掉
        "（又称受体、Docker、virus）": "（又称受体、Docker）",
    }
    assert {text: strip_foreign_asides(text) for text in cases} == cases


def test_saved_review_fingerprint_does_not_change():
    """S-1：textnorm 只影响以后新保存的输出，已存总复习数据的章节指纹不变。

    这个指纹是在本次改动前的代码上算出的固定值；输入包含括号里的专有名词（Prion），
    证明清洗规则变化不会反过来改变总复习章节目录的指纹输入。
    """
    kp = KnowledgePoint(1, "朊病毒（Prion）", "总论", ("prion",),
                        (KPAppearance(1, 1, 1, "first", 5),))
    sections = [
        Section("本章知识点", [Item("- [K1] 朊病毒（Prion）")]),
        Section("各讲讲解", [Item("第1讲：朊病毒（Prion）没有核酸", "第1讲：朊病毒")]),
    ]
    assert ChapterInput("总论", [kp], sections).fingerprint("复习系统提示词") == "1888ef3148e06ec8"


def test_qa_small_course_input_is_unchanged(m1_env, monkeypatch):
    """S-2：不超预算时，检索和回答的输入与改动前逐字一致。"""
    _run(m1_env)
    created = _fake_models(
        monkeypatch, {"knowledge_points": ["K1"], "lectures": []},
        {"found": True, "answer_md": "小于 75 mg 抗血凝 [N1]", "supplement_md": ""},
    )
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        answer_question(m1_env.cfg, library, course, "三段剂量分别是什么？", None, report=lambda _: None)
    retrieval, answer = _inputs(created)
    assert retrieval == SMALL_RETRIEVAL
    assert answer == SMALL_ANSWER


def _clear_sync_env(monkeypatch) -> None:
    for name in apphome.SYNC_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    ("path", "env", "expected"),
    [
        (r"D:\OneDrive\课程书架", {"OneDrive": r"D:\OneDrive"}, "OneDrive"),
        (r"C:\Users\学生\Cloud\课程书架", {"OneDriveConsumer": r"C:\Users\学生\Cloud"}, "OneDrive"),
        (r"C:\Users\学生\Work\课程书架", {"OneDriveCommercial": r"C:\Users\学生\Work"}, "OneDrive"),
        (r"C:\Users\学生\OneDrive\Documents\课程书架", {}, "OneDrive"),
        (r"C:\Users\学生\OneDrive - Contoso\课程书架", {}, "OneDrive"),
        (r"C:\Users\学生\Dropbox (Personal)\课程书架", {}, "Dropbox"),
        (r"C:\Users\学生\iCloudDrive\课程书架", {}, "iCloud Drive"),
        (r"C:\Users\学生\坚果云\课程书架", {}, "坚果云"),
        (r"D:\BaiduNetdisk\课程书架", {}, "百度网盘"),
        (r"D:\课程书架", {}, None),
        (r"C:\Users\学生\OneDrive备份\课程书架", {}, None),
    ],
)
def test_detect_sync_folder(path, env, expected, monkeypatch):
    """S-3：环境变量与常见同步盘目录名都要能判断；普通目录和只是名字相似的目录不误报。"""
    _clear_sync_env(monkeypatch)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert apphome.detect_sync_folder(Path(path)) == expected


def test_detect_sync_folder_is_case_insensitive_and_uses_all_onedrive_envs(monkeypatch):
    _clear_sync_env(monkeypatch)
    monkeypatch.setenv("OneDriveCommercial", r"C:\Users\学生\CorpOneDrive")
    assert apphome.detect_sync_folder(Path(r"c:\users\学生\corponedrive\Docs\课程书架")) == "OneDrive"
    monkeypatch.setenv("OneDrive", r"D:\个人OneDrive")
    assert apphome.detect_sync_folder(Path(r"d:\个人onedrive\课程书架")) == "OneDrive"
    assert apphome.detect_sync_folder(Path(r"D:\个人OneDrive2\课程书架")) is None


def test_setup_and_settings_show_sync_warning(tmp_path, monkeypatch):
    _clear_sync_env(monkeypatch)
    home = tmp_path / "OneDrive" / "Documents" / "课程书架"
    monkeypatch.setenv("OneDrive", str(tmp_path / "OneDrive"))
    monkeypatch.setattr(apphome, "default_home", lambda: home)
    html = desktop.setup_page()
    assert "同步文件夹" in html and "WAL" in html and "暂停同步" in html
    assert 'id="sync-warning"' in html


def test_settings_page_shows_sync_warning(m1_env, monkeypatch):
    _clear_sync_env(monkeypatch)
    monkeypatch.setenv("OneDrive", str(m1_env.cfg.root))
    page = TestClient(create_app(m1_env.cfg), base_url="http://127.0.0.1").get("/settings").text
    assert "同步文件夹" in page and "WAL" in page


def test_cli_startup_warns_for_sync_library(example_config, monkeypatch, capsys):
    _clear_sync_env(monkeypatch)
    monkeypatch.setenv("OneDrive", str(example_config.parent))
    load_cfg(example_config)
    output = capsys.readouterr().out
    assert "同步文件夹" in output and "WAL" in output


class _CapabilityProvider(LLMProvider):
    """按请求内容返回结果的假 provider，记录实际发出的多模态/结构化请求。"""

    def __init__(self, profile, fail_audio: bool = False) -> None:
        super().__init__(profile)
        self.fail_audio = fail_audio
        self.calls: list[dict] = []

    def _complete(self, parts, *, system, schema, effort, max_tokens):
        self.calls.append({"parts": list(parts), "schema": schema, "effort": effort, "max_tokens": max_tokens})
        if self.fail_audio and any(isinstance(part, AudioPart) for part in parts):
            raise LLMError("HTTP 400: input_audio is not supported")
        if schema is not None:
            return '{"sum_7f": 42, "sky_k2": "blue"}', Usage(input_tokens=3, output_tokens=2)
        if any(isinstance(part, ImagePart) for part in parts):
            return "RGB", Usage(input_tokens=3, output_tokens=2)
        if any(isinstance(part, AudioPart) for part in parts):
            return "四八二", Usage(input_tokens=3, output_tokens=2)
        return "OK", Usage(input_tokens=3, output_tokens=1)


def test_check_capabilities_uses_probe_profile_and_declared_paths(monkeypatch):
    """S-4：vision/audio/structured 各走现有适配器请求路径，使用短超时、不重试、不用备用模型。"""
    profile = make_profile(vision=True, audio=True, structured="json_schema", timeout_s=600,
                           options={"max_retries": 3, "stream": True},
                           fallback_profile=make_profile(name="backup", model="backup-model"))
    seen = {}

    def fake_create(direct):
        seen["profile"] = direct
        seen["provider"] = _CapabilityProvider(direct)
        return seen["provider"]

    monkeypatch.setattr(probe_module, "create_provider", fake_create)
    monkeypatch.setattr(probe_module, "_random_band_sequence", lambda rng=None: "RGB")
    results = check_capabilities(profile)
    assert [result.status for result in results] == ["ok", "ok", "ok"]
    assert seen["profile"].fallback_profile is None
    assert seen["profile"].timeout_s == 60
    assert seen["profile"].options["max_retries"] == 0
    provider = seen["provider"]
    assert any(isinstance(part, ImagePart) for part in provider.calls[0]["parts"])
    assert any(isinstance(part, AudioPart) for part in provider.calls[1]["parts"])
    assert provider.calls[2]["schema"].__name__ == "_ProbeStructured"


def test_check_capabilities_reports_undeclared_and_failures(monkeypatch):
    nothing = make_profile(vision=False, audio=False, structured="prompt")
    monkeypatch.setattr(probe_module, "create_provider", lambda profile: (_ for _ in ()).throw(AssertionError()))
    results = check_capabilities(nothing)
    assert [(result.status, result.detail) for result in results] == [
        ("skipped", "未声明"), ("skipped", "未声明"), ("skipped", "未声明")]

    declared = make_profile(vision=True, audio=True, structured="json_object")
    monkeypatch.setattr(probe_module, "create_provider", lambda profile: _CapabilityProvider(profile, fail_audio=True))
    monkeypatch.setattr(probe_module, "_random_band_sequence", lambda rng=None: "RGB")
    results = check_capabilities(declared)
    assert results[0].status == "ok"
    assert results[1].status == "failed" and "input_audio" in results[1].detail
    assert results[2].status == "ok"


def test_probe_media_is_generated_and_small():
    png = probe_module._tiny_png()
    wav = probe_module._silent_wav()
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) < 1000
    assert wav.startswith(b"RIFF") and len(wav) < 10_000


def test_settings_capability_check_endpoint_json_and_nojs(m1_env, monkeypatch):
    client = TestClient(create_app(m1_env.cfg), base_url="http://127.0.0.1")
    # 保存 gemini 档案会经 config_edit.set_env() 写进程环境；测试内显式保存并恢复
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_BASE_URL", raising=False)
    _post(client, "/settings/models/gemini", model="fake-model", base_url="https://relay.example")
    results = [
        CapabilityResult("vision", "看图", "ok", "支持"),
        CapabilityResult("audio", "听录音", "failed", "HTTP 400: unsupported"),
        CapabilityResult("structured", "结构化输出", "skipped", "未声明"),
    ]
    monkeypatch.setattr(settings_page, "check_capabilities", lambda profile: results)
    token = client.app.state.csrf_token
    response = client.post("/settings/models/gemini/capabilities", data={"csrf": token},
                           headers={"Accept": "application/json"})
    payload = response.json()
    assert response.status_code == 200 and payload["ok"] is True
    assert [item["status"] for item in payload["results"]] == ["ok", "failed", "skipped"]
    assert payload["message"] == "「gemini」测下来：看图：支持；听录音：不支持；结构化输出：没勾选，没测"
    assert payload["results"][1]["detail"] == "HTTP 400: unsupported"
    assert "HTTP 400: unsupported" not in payload["message"]

    page = _post(client, "/settings/models/gemini/capabilities").text
    assert "测下来" in page and "看图：支持" in page and "没勾选，没测" in page
    assert "测看图和听录音" in page


def test_qa_catalog_over_budget_does_not_fail(m1_env, monkeypatch):
    """S-2：30 讲级课程的知识点目录超过 40K 时不能把问答直接打崩。

    这条测试在修复前会在 assemble 处抛 BudgetError；现在应正常完成检索，并说明漏列了多少个知识点。
    """
    _run(m1_env)
    _add_many_knowledge_points(m1_env)
    created = _fake_models(
        monkeypatch, {"knowledge_points": [], "lectures": []},
        {"found": False, "answer_md": "没有找到。", "supplement_md": ""},
    )
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        result = answer_question(m1_env.cfg, library, course, "特殊命中词讲的是什么？", report=lambda _: None)
    retrieval, _ = _inputs(created)
    assert result["found"] is False
    # 词法命中的知识点排在后面裁，不能被裁掉
    assert "特殊命中词：高频考点" in retrieval
    match = re.search(r"另有 (\d+) 个知识点未列出", retrieval)
    assert match and int(match.group(1)) > 0
    assert "## 课程知识点" in retrieval


def test_qa_answer_related_knowledge_points_can_trim(m1_env, monkeypatch):
    """S-2：回答阶段的「相关知识点」也能裁剪，并说明漏列数量。"""
    _run(m1_env)
    created = _fake_models(
        monkeypatch, {"knowledge_points": [], "lectures": []},
        {"found": False, "answer_md": "没有找到。", "supplement_md": ""},
    )
    long_name = "相关知识点名称与机制说明" * 4
    kps = [KnowledgePoint(2000 + index, f"第{index:03d}个{long_name}", "", (), ()) for index in range(500)]
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        ctx = qa_module.QAContext(m1_env.cfg, library, course, "问题", None, ())
        qa_module._answer(ctx, Evidence(), kps, [], report=lambda _: None)
    answer_input = [call["parts"][0].text for provider in created for call in provider.calls
                    if call["schema"] is not None and call["schema"].__name__ == "QAAnswer"][0]
    assert re.search(r"另有 \d+ 个相关知识点未列出", answer_input)
