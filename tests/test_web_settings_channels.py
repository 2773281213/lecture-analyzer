"""块 2a：设置页两套体系区块、渠道编辑/删除/迁移、自定义 ACP 与运行态清理。"""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lecture_analyzer.config import load_config
from lecture_analyzer.conversations import QAStore
from lecture_analyzer import config_edit
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.library import Library
from lecture_analyzer.llm.harness.discovery import ResolvedCommand
from lecture_analyzer.llm.harness.pool import ResetResult
from lecture_analyzer.llm.probe import CapabilityResult
from lecture_analyzer.web import create_app
from lecture_analyzer.web import settings_page, views

BASE = "http://127.0.0.1"


def _client_for(path: Path) -> TestClient:
    return TestClient(create_app(load_config(path)), base_url=BASE, follow_redirects=False)


def _post(client: TestClient, url: str, **fields):
    return client.post(url, data={"csrf": client.app.state.csrf_token, **fields}, follow_redirects=False)


def _post_json(client: TestClient, url: str, **fields):
    return client.post(
        url,
        data={"csrf": client.app.state.csrf_token, **fields},
        headers={"Accept": "application/json"},
        follow_redirects=False,
    )


def _append(path: Path, text: str) -> None:
    path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")


def _mock_dsh_codex(monkeypatch):
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness.discovery.resolve_harness_command",
        lambda kind, explicit="": (
            ResolvedCommand(Path("C:/mock/dsh.exe"), ("C:/mock/dsh.exe",))
            if kind == "deepseek-harness"
            else ResolvedCommand(Path("C:/mock/codex.exe"), ("C:/mock/codex.exe",))
            if kind == "codex"
            else None
        ),
    )


def _mock_agy(monkeypatch):
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness.discovery.resolve_harness_command",
        lambda kind, explicit="": (
            ResolvedCommand(Path("C:/mock/agy.cmd"), ("C:/mock/agy.cmd",), is_batch=True)
            if kind == "antigravity"
            else None
        ),
    )


def test_settings_renders_separate_api_and_harness_sections(example_config: Path):
    _append(example_config, """
[harnesses.dsh_test]
harness = "deepseek-harness"
model = "deepseek-flash"
""")
    page = _client_for(example_config).get("/settings").text
    assert "账号和工具" in page and "用自己的密钥" in page and "电脑上装好的工具" in page
    assert 'id="model-claude"' in page and 'id="harness-dsh_test"' in page
    assert 'id="model-dsh_test"' not in page  # Harness 渠道不出现在 API 区块
    harness_section = page.split('id="harnesses"', 1)[1].split('id="models"', 1)[0]
    assert 'name="base_url"' not in harness_section and 'name="key"' not in harness_section
    assert "用订阅额度" in harness_section


def test_settings_detected_harnesses_include_dsh_and_codex(example_config: Path, monkeypatch):
    _mock_dsh_codex(monkeypatch)
    page = _client_for(example_config).get("/settings").text
    assert 'id="add-harness-form"' in page
    assert "DeepSeek Harness" in page and "dsh.exe" in page
    assert "Codex" in page and "codex.exe" in page
    assert 'id="add-custom-acp-form"' in page and "自定义命令" in page


def test_add_custom_acp_validates_command_and_args(example_config: Path):
    client = _client_for(example_config)
    # 空 command
    res = _post(client, "/settings/harnesses/add-custom", command="", model="m", args="")
    assert "自定义 ACP 需要填写 command" in client.get(res.headers["location"]).text
    # .ps1 被拒
    res = _post(client, "/settings/harnesses/add-custom", command="run.ps1", model="m", args="")
    assert "不支持 .ps1" in client.get(res.headers["location"]).text
    # 引号未闭合
    res = _post(client, "/settings/harnesses/add-custom", command="gemini", model="m", args='--acp "oops')
    assert "启动参数引号未闭合" in client.get(res.headers["location"]).text
    # 合法：command + 带空格引号参数写入 [harnesses.*]
    res = _post(client, "/settings/harnesses/add-custom", command="gemini", model="default",
                args='--acp --foo "bar baz"')
    assert res.status_code == 303
    channel = load_config(example_config).channel("custom_acp")
    assert channel.harness_kind == "custom-acp" and channel.command == "gemini"
    assert channel.args == ["--acp", "--foo", "bar baz"] and channel.model == "default"


def test_save_harness_channel_fields_and_non_claude_warning(example_config: Path, monkeypatch):
    _mock_agy(monkeypatch)
    _append(example_config, """
[harnesses.agy_test]
harness = "antigravity"
model = "gemini-4-neon"
audio = true
""")
    client = _client_for(example_config)
    page = client.get("/settings").text
    assert "翻看课程文件的风险：高，文件工具不经权限确认、不受工作区目录限制" in page
    assert "安全提示：仅 Claude Code 具备 --restricted 工具沙箱" not in page
    res = _post(client, "/settings/harnesses/agy_test", model="gemini-4-carbon", fallback="claude",
                session_mode="stateless", workspace_access_present="1", workspace_access="1",
                audio_present="1", audio="1")
    assert res.status_code == 303
    channel = load_config(example_config).channel("agy_test")
    assert channel.model == "gemini-4-carbon" and channel.fallback == "claude"
    assert channel.session_mode == "stateless" and channel.workspace_access is True and channel.audio is True


def test_harness_probe_routes_test_capabilities_and_remote(example_config: Path, monkeypatch):
    _mock_agy(monkeypatch)
    _append(example_config, """
[harnesses.agy_test]
harness = "antigravity"
model = "gemini-4-neon"
audio = true
""")
    client = _client_for(example_config)

    monkeypatch.setattr(settings_page, "ping_detailed", lambda target: (True, "0.1s，输入 1 / 输出 1 token", None))
    tested = _post_json(client, "/settings/harnesses/agy_test/test")
    assert tested.json()["ok"] is True and "连接成功" in tested.json()["message"]

    monkeypatch.setattr(
        settings_page,
        "check_capabilities",
        lambda target: [CapabilityResult("vision", "看图", "ok", "支持")],
    )
    caps = _post_json(client, "/settings/harnesses/agy_test/capabilities")
    assert caps.json()["results"][0]["key"] == "vision"

    monkeypatch.setattr(settings_page, "list_remote_models", lambda target: ["gemini-4-carbon", "gemini-4-neon"])
    remote = _post_json(client, "/settings/harnesses/agy_test/remote")
    assert remote.json()["models"] == ["gemini-4-carbon", "gemini-4-neon"]


def test_legacy_harness_banner_and_explicit_migrate_route(example_config: Path):
    _append(example_config, """
[models.legacy_agy]
adapter = "harness"
model = "gemini-4-neon"
vision = true

[models.legacy_agy.options]
harness = "antigravity"
cleanup_conversation = true
""")
    client = _client_for(example_config)
    page = client.get("/settings").text
    assert "这几个工具还是旧写法" in page and "改成新写法" in page
    assert client.post("/settings/harnesses/migrate", data={}).status_code == 403
    res = _post(client, "/settings/harnesses/migrate")
    assert res.status_code == 303
    reloaded = load_config(example_config)
    assert "legacy_agy" in reloaded.harnesses and "legacy_agy" not in reloaded.models
    assert reloaded.channel("legacy_agy").cleanup_conversation is True
    assert "# " in example_config.read_text(encoding="utf-8")  # 注释保留


def test_delete_blocked_when_referenced_and_lists_all_refs(example_config: Path, tmp_path: Path):
    example_config.write_text(
        example_config.read_text(encoding="utf-8")
        .replace('extract = "claude"', 'extract = "victim"')
        .replace('llm_profile = "gemini"', 'llm_profile = "victim"'),
        encoding="utf-8",
    )
    _append(example_config, """
[models.victim]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"

[models.other]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"

[models.other.options]
fallback = "victim"
""")
    client = _client_for(example_config)
    with Library(load_config(example_config).data_dir / "lecture.db") as library:
        course = library.add_course("药理学", CourseSettings(subject="药理学"))
        library.update_course(course.id, asr="llm:victim")
    res = _post(client, "/settings/models/victim/delete")
    assert res.status_code == 303 and res.headers["location"] == "/settings#model-victim"
    page = client.get(res.headers["location"]).text
    assert "写笔记" in page and "录音转文字" in page
    assert "《药理学》的录音转文字" in page and "「other」的备用" in page
    assert "victim" in load_config(example_config).models  # 被引用且无替代者时保留原条目


def test_delete_with_compatible_replacement_rewrites_and_resets_runtime(example_config: Path, tmp_path: Path, monkeypatch):
    _mock_agy(monkeypatch)
    example_config.write_text(
        example_config.read_text(encoding="utf-8").replace('extract = "claude"', 'extract = "agy_victim"'),
        encoding="utf-8",
    )
    _append(example_config, """
[harnesses.agy_victim]
harness = "antigravity"
model = "gemini-4-neon"
audio = true

[models.replacement_noaudio]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
audio = false

[models.replacement]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
audio = true
""")
    cfg = load_config(example_config)
    with Library(cfg.data_dir / "lecture.db") as library:
        course = library.add_course("药理学", CourseSettings(subject="药理学"))
        library.update_course(course.id, asr="llm:agy_victim")
    client = _client_for(example_config)
    # 不兼容替代者（不支持听录音）被拒
    res = _post(client, "/settings/harnesses/agy_victim/delete", replacement="replacement_noaudio")
    assert "不支持音频输入" in client.get(res.headers["location"]).text
    assert "agy_victim" in load_config(example_config).harnesses

    calls: list[tuple] = []
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness.broker.reset_channel_harness",
        lambda data_dir, name: calls.append((data_dir, name)) or ResetResult(3, 0),
    )
    res = _post(client, "/settings/harnesses/agy_victim/delete", replacement="replacement")
    assert res.status_code == 303
    reloaded = load_config(example_config)
    assert "agy_victim" not in reloaded.harnesses and reloaded.steps["extract"] == "replacement"
    with Library(reloaded.data_dir / "lecture.db") as library:
        assert library.course_by_id(course.id).asr == "llm:replacement"
    assert len(calls) == 1 and calls[0][1] == "agy_victim"  # 运行态清理被调用一次


def test_delete_api_profile_never_deletes_keyring_secret(example_config: Path, memory_keyring):
    from lecture_analyzer.credentials import set_secret

    _append(example_config, """
[models.victim_api]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "VICTIM_API_KEY"
""")
    set_secret("VICTIM_API_KEY", "secret-value")
    client = _client_for(example_config)
    res = _post(client, "/settings/models/victim_api/delete")
    assert res.status_code == 303
    assert ("lecture-analyzer", "VICTIM_API_KEY") in memory_keyring.store
    assert memory_keyring.store[("lecture-analyzer", "VICTIM_API_KEY")] == "secret-value"
    assert "victim_api" not in load_config(example_config).models
    page = client.get(res.headers["location"]).text
    assert "密钥还留在 Windows 凭据管理器里" in page


def test_all_new_post_routes_require_csrf(example_config: Path):
    _append(example_config, """
[harnesses.agy_test]
harness = "antigravity"
model = "gemini-4-neon"
""")
    client = _client_for(example_config)
    routes = [
        "/settings/models/add",
        "/settings/models/claude/delete",
        "/settings/harnesses/add",
        "/settings/harnesses/add-custom",
        "/settings/harnesses/migrate",
        "/settings/harnesses/refresh",
        "/settings/harnesses/agy_test",
        "/settings/harnesses/agy_test/reset",
        "/settings/harnesses/agy_test/delete",
    ]
    for url in routes:
        assert client.post(url, data={"csrf": "bad"}).status_code == 403, url
        assert client.post(url, data={}).status_code == 403, url


def test_qa_context_shown_for_dsh_persistent_and_unready_bare_ref(example_config: Path, tmp_path: Path, monkeypatch):
    _mock_dsh_codex(monkeypatch)
    example_config.write_text(
        example_config.read_text(encoding="utf-8").replace('qa = "claude"', 'qa = "dsh_local"'),
        encoding="utf-8",
    )
    _append(example_config, """
[harnesses.dsh_local]
harness = "deepseek-harness"
model = "deepseek-flash"
session_mode = "persistent"
""")
    cfg = load_config(example_config)
    # 裸名 Harness 在 unready_models 中按 harness:<name> 规范化，不会误报未就绪
    ready = views.ready_profiles(cfg)
    assert "harness:dsh_local" in ready
    missing_names = {name for name, _ in views.unready_models(cfg, ready)}
    assert "dsh_local" not in missing_names and "harness:dsh_local" not in missing_names

    with Library(cfg.data_dir / "lecture.db") as library:
        course = library.add_course("药理学", CourseSettings(subject="药理学"))
        course_id = course.id
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness.broker.read_session_status",
        lambda data_dir, course_id, purpose: {"turn_count": 2, "last_context_tokens": 100},
    )
    client = _client_for(example_config)
    assert "data-harness-context" not in client.get(f"/courses/{course_id}/qa?thread=1").text  # 没处理过讲：没有提问框
    monkeypatch.setattr("lecture_analyzer.web.qa_page._ready_lectures", lambda library, course: {1})
    with Library(cfg.data_dir / "lecture.db") as library:
        QAStore(library).add(library.course_by_id(course_id), None, 1, "问", {
            "question": "问", "answer_md": "答", "found": True, "kps": [], "evidence": {}, "models": {}}, ["fake"])
    page = client.get(f"/courses/{course_id}/qa?thread=1").text
    assert 'data-harness-context' in page and "2 轮" in page


# ---------- 块 2b：全站 <optgroup> 分组下拉、课程页、示例配置与删除注释归属 ----------


def _legacy_agy_block(name: str = "legacy_agy", audio: str = "true") -> str:
    return f"""
[models.{name}]
adapter = "harness"
model = "gemini-4-neon"
vision = true
audio = {audio}
structured = "prompt"
supports_effort = true

[models.{name}.options]
harness = "antigravity"
cleanup_conversation = true
"""


def test_settings_selects_render_optgroups_and_canonical_selection(example_config: Path):
    example_config.write_text(
        example_config.read_text(encoding="utf-8")
        .replace('extract = "claude"', 'extract = "legacy_agy"')
        .replace('llm_profile = "gemini"', 'llm_profile = "legacy_agy"'),
        encoding="utf-8",
    )
    _append(example_config, _legacy_agy_block())
    client = _client_for(example_config)
    page = client.get("/settings").text
    assert '<optgroup label="自己的密钥">' in page and '<optgroup label="电脑上的工具">' in page
    # 旧配置裸名 legacy_agy 能规范成 harness:legacy_agy 选中（#steps 与 #asr 各一处）
    assert page.count('value="harness:legacy_agy" selected') >= 2
    # 保存 #steps 后落盘为 harness:<name>
    res = _post(client, "/settings/steps", extract="harness:legacy_agy")
    assert res.status_code == 303
    assert load_config(example_config).steps["extract"] == "harness:legacy_agy"


def test_course_form_renders_asr_optgroups_and_legacy_course_asr(example_config: Path):
    _append(example_config, _legacy_agy_block())
    cfg = load_config(example_config)
    with Library(cfg.data_dir / "lecture.db") as library:
        course = library.add_course("药理学", CourseSettings(subject="药理学"))
        library.update_course(course.id, asr="llm:legacy_agy")
        course_id = course.id
    client = _client_for(example_config)
    # 新建课程页包含大模型转写分组；编辑旧课程时 llm:legacy_agy 规范成 llm:harness:legacy_agy 回显
    new_page = client.get("/courses/new").text
    assert '<optgroup label="交给 AI，用密钥">' in new_page
    assert '<optgroup label="交给电脑上装的工具">' in new_page
    assert '<optgroup label="在这台电脑上转">' in new_page
    edit_page = client.get(f"/courses/{course_id}/settings").text
    assert 'value="llm:harness:legacy_agy" selected' in edit_page
    # 只打开不保存，旧课程记录不被改写
    with Library(load_config(example_config).data_dir / "lecture.db") as library:
        assert library.course_by_id(course_id).asr == "llm:legacy_agy"
    # 保存选中的规范写法不报 400，并落库为 llm:harness:<name>
    res = _post(client, f"/courses/{course_id}/settings", subject="药理学", teaching=["zh"],
                interpreted_to="", asr="llm:harness:legacy_agy", instructions="")
    assert res.status_code == 303
    with Library(load_config(example_config).data_dir / "lecture.db") as library:
        assert library.course_by_id(course_id).asr == "llm:harness:legacy_agy"


def test_course_form_rejects_zero_budget_asr_and_preserves_existing_invalid_value(tmp_path: Path):
    from lecture_analyzer.web import manage_courses

    path = tmp_path / "config.toml"
    path.write_text("""
[paths]
data_dir = "data"

[models.good]
adapter = "openai_compat"
model = "m"
base_url = "https://good.example/v1"
audio = true

[models.zero]
adapter = "openai_compat"
model = "m"
base_url = "https://zero.example/v1"
audio = true
max_context = 20000
max_output = 16000
""", encoding="utf-8")
    cfg = load_config(path)
    client = _client_for(path)
    choices = manage_courses.asr_choices(cfg)
    assert "llm:good" in choices
    assert "llm:zero" not in choices
    new_page = client.get("/courses/new").text
    assert 'value="llm:good"' in new_page
    assert 'value="llm:zero"' not in new_page

    # 新建课程指定零预算档案：400，SQLite 不新增课程
    bad_new = _post(client, "/courses", name="零预算课", subject="药理学", teaching=["zh"],
                    interpreted_to="", asr="llm:zero", instructions="")
    assert bad_new.status_code == 400 and "输入预算" in bad_new.text
    with Library(cfg.data_dir / "lecture.db") as library:
        assert not [c for c in library.courses() if c.name == "零预算课"]

    # 正常档案仍可保存（新建 + 编辑）
    good_new = _post(client, "/courses", name="正常课", subject="药理学", teaching=["zh"],
                     interpreted_to="", asr="llm:good", instructions="")
    assert good_new.status_code == 303
    with Library(cfg.data_dir / "lecture.db") as library:
        course = next(c for c in library.courses() if c.name == "正常课")
        course_id = course.id
        assert course.asr == "llm:good"
    good_edit = _post(client, f"/courses/{course_id}/settings", subject="临床药理学", teaching=["zh"],
                      interpreted_to="", asr="llm:good", instructions="")
    assert good_edit.status_code == 303
    with Library(cfg.data_dir / "lecture.db") as library:
        assert library.course_by_id(course_id).asr == "llm:good"

    # 编辑课程改成零预算档案：400，SQLite 保持原引用
    bad_edit = _post(client, f"/courses/{course_id}/settings", subject="临床药理学", teaching=["zh"],
                     interpreted_to="", asr="llm:zero", instructions="")
    assert bad_edit.status_code == 400 and "输入预算" in bad_edit.text
    with Library(cfg.data_dir / "lecture.db") as library:
        assert library.course_by_id(course_id).asr == "llm:good"

    # 当前值已经是不可用的零预算引用：编辑页保留明确选中占位；保存其他字段时原样保留
    with Library(cfg.data_dir / "lecture.db") as library:
        library.update_course(course_id, asr="llm:zero")
    edit_page = client.get(f"/courses/{course_id}/settings").text
    assert 'value="llm:zero" selected' in edit_page and "用不了" in edit_page
    preserved = _post(client, f"/courses/{course_id}/settings", subject="药理学", teaching=["zh"],
                      interpreted_to="", asr="llm:zero", instructions="")
    assert preserved.status_code == 303
    with Library(cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(course_id)
        assert course.asr == "llm:zero" and course.settings.subject == "药理学"


def test_course_form_uses_canonical_refs_when_api_and_harness_share_name(tmp_path: Path):
    from lecture_analyzer.web import manage_courses

    path = tmp_path / "config.toml"
    path.write_text("""
[paths]
data_dir = "data"

[models.dupe]
adapter = "openai_compat"
model = "api-model"
base_url = "https://dupe.example/v1"
audio = true

[harnesses.dupe]
harness = "antigravity"
model = "gemini-4-neon"
audio = true
""", encoding="utf-8")
    cfg = load_config(path)
    choices = manage_courses.asr_choices(cfg)
    assert "llm:model:dupe" in choices and "llm:harness:dupe" in choices
    assert "llm:dupe" not in choices
    client = _client_for(path)
    new_page = client.get("/courses/new").text
    assert 'value="llm:model:dupe"' in new_page
    assert 'value="llm:harness:dupe"' in new_page
    created = _post(client, "/courses", name="同名课", subject="药理学", teaching=["zh"],
                    interpreted_to="", asr="llm:model:dupe", instructions="")
    assert created.status_code == 303
    with Library(cfg.data_dir / "lecture.db") as library:
        course = next(c for c in library.courses() if c.name == "同名课")
        course_id = course.id
        assert course.asr == "llm:model:dupe"
    edited = _post(client, f"/courses/{course_id}/settings", subject="药理学", teaching=["zh"],
                   interpreted_to="", asr="llm:harness:dupe", instructions="")
    assert edited.status_code == 303
    with Library(cfg.data_dir / "lecture.db") as library:
        assert library.course_by_id(course_id).asr == "llm:harness:dupe"


def test_replacement_candidates_include_same_name_api_profile(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text("""
[models.dupe]
adapter = "openai_compat"
model = "api-model"
base_url = "https://dupe.example/v1"

[harnesses.dupe]
harness = "antigravity"
model = "gemini-4-neon"
""", encoding="utf-8")
    cfg = load_config(path)
    refs = {item["ref"] for item in config_edit.compatible_replacements(cfg, "harness:dupe")}
    assert "model:dupe" in refs
    from lecture_analyzer.web import settings_page as settings_page_module

    view = settings_page_module.settings_view(cfg)
    row = next(r for r in view["harness_profiles"] if r["name"] == "dupe")
    assert "model:dupe" in {item["ref"] for item in row["replacements"]}
    options = row["replacement_groups"].api + row["replacement_groups"].harness
    assert "model:dupe" in {opt["value"] for opt in options}


def test_example_config_parses_cleanly_and_has_harnesses_docs(example_config: Path):
    text = example_config.read_text(encoding="utf-8")
    assert load_config(example_config).models  # 示例配置零异常解析
    assert "[harnesses.claude_local]" in text and "[harnesses.dsh_deepseek]" in text
    assert "[harnesses.custom_acp]" in text and 'model = "deepseek-flash"' in text
    assert 'model = "deepseek-official/deepseek-flash"' in text or "deepseek-official/deepseek-flash" in text
    assert "[models.claude_local.options]" not in text and "[models.agy_gemini.options]" not in text
    assert 'adapter = "harness"' not in text


def test_dataflow_shows_dsh_and_custom_acp_hosts(example_config: Path):
    example_config.write_text(
        example_config.read_text(encoding="utf-8")
        .replace('qa_retrieve = "gemini"', 'qa_retrieve = "dsh_local"')
        .replace('qa = "claude"', 'qa = "custom_local"'),
        encoding="utf-8",
    )
    _append(example_config, """
[harnesses.dsh_local]
harness = "deepseek-harness"
model = "deepseek-flash"

[harnesses.custom_local]
harness = "custom-acp"
command = "gemini"
model = "gemini-4-neon"
""")
    cfg = load_config(example_config)
    client = _client_for(example_config)
    dataflow_section = client.get("/settings").text.split('id="dataflow"', 1)[1].split('id="listen"', 1)[0]
    assert "deepseek.com（本机 DeepSeek Harness 直连）" in dataflow_section
    assert "自定义 ACP 服务" in dataflow_section
    assert "DeepSeek（本机）" in dataflow_section and "custom_local（本机）" in dataflow_section
    # Harness 官方直连不标为第三方中转
    for row_text in ("DeepSeek（本机）", "custom_local（本机）"):
        cell = dataflow_section.split(row_text, 1)[1].split("</tr>", 1)[0]
        assert "中转站" not in cell


def test_delete_target_keeps_comment_attribution(tmp_path: Path):
    base = """# 顶部注释
[paths]
data_dir = "data"

# relay 档案说明
[models.relay]
adapter = "openai_compat"
model = "gpt-x"

# b 档案说明
[models.b]
adapter = "openai_compat"
model = "m"

# my_acp 说明
[harnesses.my_acp]
harness = "custom-acp"
command = "kimi"
model = "k2"

# 旧格式 agy 说明
[models.agy_old]
adapter = "harness"
model = "gemini-4-neon"
"""
    # 1) 同一超级表内删除 [models.b]：写给 b 的注释随 b 删除，写给下一张表（my_acp）的注释保留
    path = tmp_path / "same.toml"
    path.write_text(base, encoding="utf-8")
    config_edit.delete_target(load_config(path), "b")
    same = path.read_text(encoding="utf-8")
    assert "# b 档案说明" not in same and "# my_acp 说明" in same
    assert "# relay 档案说明" in same and same.index("# my_acp 说明") < same.index("[harnesses.my_acp]")

    # 2) 跨超级表删除 [harnesses.my_acp]：写给 my_acp 的注释删除，写给下一张表（agy_old）的注释保留在其上方
    path2 = tmp_path / "cross.toml"
    path2.write_text(base, encoding="utf-8")
    config_edit.delete_target(load_config(path2), "my_acp")
    cross = path2.read_text(encoding="utf-8")
    assert "# my_acp 说明" not in cross and "# 旧格式 agy 说明" in cross
    assert cross.index("# 旧格式 agy 说明") < cross.index("[models.agy_old]")
    assert "[harnesses.my_acp]" not in cross

    # 3) 被删表是最后一张表：写给它的注释随它删除，前面的注释不动
    path3 = tmp_path / "last.toml"
    path3.write_text(base, encoding="utf-8")
    config_edit.delete_target(load_config(path3), "agy_old")
    last = path3.read_text(encoding="utf-8")
    assert "# 旧格式 agy 说明" not in last and "# my_acp 说明" in last
    assert "[models.agy_old]" not in last and "[harnesses.my_acp]" in last


def test_profile_without_key_env_offers_suggestion_and_saves_key(example_config: Path, memory_keyring):
    """U-2：档案没有 api_key_env 时，卡片显示建议变量名与密钥框；保存后写 TOML 并存进凭据管理器。"""
    _append(example_config, """
[models.relay_nokey]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = ""
""")
    client = _client_for(example_config)

    def card(html: str, name: str) -> str:
        text = html[html.index(f'id="model-{name}"'):]
        return text[:text.index("</article>")]

    page = card(client.get("/settings").text, "relay_nokey")
    assert 'name="api_key_env"' in page and 'value="RELAY_NOKEY_API_KEY"' in page
    assert 'name="key"' in page
    assert "还没填密钥" in page

    # 变量名不合法：先校验后写盘，config.toml 一个字都不能变
    before = example_config.read_text(encoding="utf-8")
    bad = _post(client, "/settings/models/relay_nokey", model="changed", base_url="https://relay.example/v1",
                api_key_env="bad-name", key="sk-x")
    assert bad.status_code == 303
    assert "变量名不合法" in client.get(bad.headers["location"]).text
    assert example_config.read_text(encoding="utf-8") == before
    assert memory_keyring.store == {}

    res = _post(client, "/settings/models/relay_nokey", model="m", base_url="https://relay.example/v1",
                api_key_env="RELAY_NOKEY_API_KEY", key="sk-x")
    assert res.status_code == 303 and res.headers["location"] == "/settings#model-relay_nokey"
    saved = load_config(example_config)
    assert saved.profile("relay_nokey").api_key_env == "RELAY_NOKEY_API_KEY"
    assert memory_keyring.store[("lecture-analyzer", "RELAY_NOKEY_API_KEY")] == "sk-x"
    page = card(client.get("/settings").text, "relay_nokey")
    assert "填了密钥，没测过" in page and "缺少密钥" not in page
    assert "RELAY_NOKEY_API_KEY" in page and "已设置（凭据管理器）" in page


@pytest.mark.parametrize("extra", [{}, {"api_key_env": ""}, {"api_key_env": "   "}])
def test_save_profile_key_without_env_field_uses_suggested_name(example_config: Path, memory_keyring, extra):
    """U-2 回归：档案没有 api_key_env、POST 缺字段或留空但填了密钥，自动用建议变量名保存，不静默丢密钥。"""
    _append(example_config, """
[models.relay_missing_env]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = ""
""")
    client = _client_for(example_config)
    res = _post(client, "/settings/models/relay_missing_env", model="m", base_url="https://relay.example/v1",
                key="sk-keep-me", **extra)
    assert res.status_code == 303
    saved = load_config(example_config)
    assert saved.profile("relay_missing_env").api_key_env == "RELAY_MISSING_ENV_API_KEY"
    assert memory_keyring.store[("lecture-analyzer", "RELAY_MISSING_ENV_API_KEY")] == "sk-keep-me"
    page = client.get(res.headers["location"]).text
    assert "RELAY_MISSING_ENV_API_KEY" in page and "已设置（凭据管理器）" in page


def test_suggested_key_env_gets_suffix_when_name_collides(example_config: Path):
    """U-2：自动建议的变量名与已有档案重名时带 _2 后缀。"""
    _append(example_config, """
[models.dup_key]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = ""

[models.other_key]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "DUP_KEY_API_KEY"
""")
    page = _client_for(example_config).get("/settings").text
    card = page[page.index('id="model-dup_key"'):]
    card = card[:card.index("</article>")]
    assert 'name="api_key_env"' in card and 'value="DUP_KEY_API_KEY_2"' in card


def test_save_profile_does_not_replace_existing_key_env(example_config: Path, memory_keyring):
    """U-2：已有变量名的档案不在卡片上改名（改名会让凭据管理器里的旧密钥失效）。"""
    client = _client_for(example_config)
    res = _post(client, "/settings/models/deepseek", model="deepseek-chat", base_url="https://api.deepseek.com",
                api_key_env="EVIL_NEW_KEY", key="sk-new")
    assert res.status_code == 303
    saved = load_config(example_config)
    assert saved.profile("deepseek").api_key_env == "DEEPSEEK_API_KEY"
    assert ("lecture-analyzer", "DEEPSEEK_API_KEY") in memory_keyring.store
    assert ("lecture-analyzer", "EVIL_NEW_KEY") not in memory_keyring.store


def test_harness_status_refresh_updates_discovery_without_probing(example_config: Path, monkeypatch):
    """U-9：未找到不缓存（重新渲染即可看到新装的 CLI）；已找到的路径变了要点刷新才更新，且不探测登录/模型。"""
    from lecture_analyzer.llm.harness import discovery

    discovery.clear_discovery_cache()
    state: dict[str, str | None] = {"path": None}

    def fake_discover(spec, explicit):
        path = state["path"]
        if spec.kind == "deepseek-harness" and path:
            return ResolvedCommand(Path(path), (path,))
        return None

    monkeypatch.setattr(discovery, "_discover_uncached", fake_discover)
    for name in ("ping_detailed", "check_capabilities", "list_remote_models"):
        monkeypatch.setattr(settings_page, name, lambda *a, _n=name, **k: (_ for _ in ()).throw(
            AssertionError(f"刷新检测不应调用 {_n}")))
    try:
        client = _client_for(example_config)

        def status_line(page: str) -> str:
            text = page.split('data-harness-status>', 1)[1]
            return text.split("</p>", 1)[0]

        page = client.get("/settings").text
        status = status_line(page)
        assert "Claude Code 没找到" in status and "Antigravity 没找到" in status
        assert "DeepSeek Harness 没找到" in status and "Codex" in status and "没找到" in status
        assert "重新找一遍电脑上的工具" in page

        # 不点刷新，重新渲染页面就能看到新装的 CLI（未找到没有进缓存）
        state["path"] = "C:/tools/old-dsh.exe"
        page = client.get("/settings").text
        assert "DeepSeek Harness 找到了" in status_line(page)
        assert "old-dsh.exe" in page and 'id="add-harness-form"' in page

        # 已找到结果被缓存：路径变了也要点刷新才更新
        state["path"] = "C:/tools/new-dsh.exe"
        page = client.get("/settings").text
        assert "old-dsh.exe" in page and "new-dsh.exe" not in page
        res = _post(client, "/settings/harnesses/refresh")
        assert res.status_code == 303 and res.headers["location"] == "/settings#harnesses"
        page = client.get(res.headers["location"]).text
        assert "已重新找过一遍电脑上的工具" in page
        assert "new-dsh.exe" in page and "old-dsh.exe" not in page
    finally:
        discovery.clear_discovery_cache()


def test_harness_refresh_route_wins_over_channel_named_refresh(example_config: Path, monkeypatch):
    """U-9：/settings/harnesses/refresh 必须注册在 /settings/harnesses/{name} 之前。"""
    from lecture_analyzer.llm.harness import discovery

    _append(example_config, """
[harnesses.refresh]
harness = "custom-acp"
command = "gemini"
model = "m"
""")
    clear_calls = []
    original_clear = discovery.clear_discovery_cache

    def spy_clear():
        clear_calls.append(1)
        original_clear()

    monkeypatch.setattr(discovery, "clear_discovery_cache", spy_clear)
    client = _client_for(example_config)
    res = _post(client, "/settings/harnesses/refresh")
    assert res.status_code == 303 and res.headers["location"] == "/settings#harnesses"
    assert len(clear_calls) == 1
    assert load_config(example_config).channel("refresh").model == "m"  # 没被当成保存渠道的表单
    assert "已重新找过一遍电脑上的工具" in client.get(res.headers["location"]).text


def test_harness_reset_sessions_route_calls_cleanup(example_config: Path, monkeypatch):
    """U-9：卡片有带确认的「清空对话」按钮，路由调用统一清理函数并 flash 清理数量。"""
    _append(example_config, """
[harnesses.agy_reset]
harness = "antigravity"
model = "gemini-4-neon"
""")
    calls: list[tuple] = []
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness.broker.reset_channel_harness",
        lambda data_dir, name: calls.append((data_dir, name)) or ResetResult(4, 0),
    )
    client = _client_for(example_config)
    page = client.get("/settings").text
    card = page[page.index('id="harness-agy_reset"'):]
    card = card[:card.index("</article>")]
    assert 'action="/settings/harnesses/agy_reset/reset"' in card
    assert 'data-confirm="正在用它做的事会中断' in card
    assert "清空对话" in card
    res = _post(client, "/settings/harnesses/agy_reset/reset")
    assert res.status_code == 303
    data_dir = load_config(example_config).data_dir
    assert calls == [(data_dir, "agy_reset")]
    assert "已清空 4 段对话" in client.get(res.headers["location"]).text


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (ResetResult(2, 1), "清空了 2 段对话；还有 1 段正在用，等一会儿再试"),
        (ResetResult(0, 0, unconfirmed=True), "正在清空"),
    ],
)
def test_harness_reset_sessions_route_reports_busy_and_unconfirmed(
    example_config: Path, monkeypatch, result: ResetResult, expected: str,
):
    _append(example_config, """
[harnesses.agy_reset_busy]
harness = "antigravity"
model = "gemini-4-neon"
""")
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness.broker.reset_channel_harness",
        lambda data_dir, name: result,
    )
    client = _client_for(example_config)
    res = _post(client, "/settings/harnesses/agy_reset_busy/reset")
    assert res.status_code == 303
    assert expected in client.get(res.headers["location"]).text


def _harness_card(html: str, name: str) -> str:
    start = html.index(f'id="harness-{name}"')
    return html[start:html.index("</article>", start)]


def _append_harnesses(example_config: Path, blocks: list[str]) -> None:
    _append(example_config, "\n" + "\n".join(blocks))


def _isolated_env_note(example_config: Path, tmp_path: Path, monkeypatch, blocks: list[str]):
    from lecture_analyzer.llm.harness import discovery

    monkeypatch.setattr(discovery, "resolve_harness_command", lambda kind, explicit="": None)
    _append_harnesses(example_config, blocks)
    return _client_for(example_config)


def test_harness_isolation_controls_and_status_lines(example_config: Path, tmp_path: Path, monkeypatch):
    """U-11：Codex 隔离开关与预检状态；其他渠道只读显示隔离状态行。"""
    source = tmp_path / "codex_with_auth"
    source.mkdir()
    (source / "auth.json").write_text('{"token": "x"}', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(source))
    blocks = [
        """
[harnesses.codex_on]
harness = "codex"
model = "gpt-5"
isolate_user_config = true
ignore_user_config = true
""",
        """
[harnesses.codex_off]
harness = "codex"
model = "gpt-5"
ignore_user_config = true
""",
        """
[harnesses.cc]
harness = "claude-code"
model = "opus"
""",
        """
[harnesses.ag]
harness = "antigravity"
model = "gemini-4-neon"
""",
        """
[harnesses.ds]
harness = "deepseek-harness"
model = "deepseek-flash"
""",
        """
[harnesses.cu]
harness = "custom-acp"
command = "gemini"
model = "m"
""",
    ]
    client = _isolated_env_note(example_config, tmp_path, monkeypatch, blocks)
    page = client.get("/settings").text

    card_on = _harness_card(page, "codex_on")
    assert 'name="isolate_user_config_present"' in card_on
    assert 'name="isolate_user_config"' in card_on
    assert "不受你自己 Codex 设置的影响" in card_on
    assert "不受你自己 Codex 设置的影响（推荐）" not in card_on
    assert "会不会读到你自己的设置：已隔离（独立 CODEX_HOME）" in card_on
    assert "没能隔开你自己的设置" not in card_on

    card_off = _harness_card(page, "codex_off")
    assert "会不会读到你自己的设置：会读取你的 ~/.codex 配置和 AGENTS.md" in card_off

    assert "会不会读到你自己的设置：已隔离（--safe-mode、--strict-mcp-config）" in _harness_card(page, "cc")
    assert "会不会读到你自己的设置：部分隔离（--include-default-customizations=false，作用域待实测）" in _harness_card(page, "ag")
    assert "会不会读到你自己的设置：取决于工具本身" in _harness_card(page, "ds")
    assert "会不会读到你自己的设置：取决于工具本身" in _harness_card(page, "cu")
    assert 'name="isolate_user_config"' not in _harness_card(page, "ag")

    # 取消勾选保存：isolate=false，ignore_user_config 保持不变，页面显示风险提示
    res = _post(
        client, "/settings/harnesses/codex_on", model="gpt-5",
        isolate_user_config_present="1",
    )
    assert res.status_code == 303
    saved = load_config(example_config)
    assert saved.channel("codex_on").isolate_user_config is False
    assert saved.channel("codex_on").ignore_user_config is True
    assert "会读取你的 ~/.codex 配置和 AGENTS.md" in client.get(res.headers["location"]).text

    # 再勾选保存：恢复隔离并把 ignore_user_config 原样保留
    res2 = _post(
        client, "/settings/harnesses/codex_on", model="gpt-5",
        isolate_user_config_present="1", isolate_user_config="1",
    )
    assert res2.status_code == 303
    saved2 = load_config(example_config)
    assert saved2.channel("codex_on").isolate_user_config is True
    assert saved2.channel("codex_on").ignore_user_config is True
    assert "已隔离（独立 CODEX_HOME）" in client.get(res2.headers["location"]).text


def test_codex_isolation_preflight_failure_shows_not_effective_on_card(
    example_config: Path, tmp_path: Path, monkeypatch
):
    """U-11：开启隔离但源目录没有 auth.json，卡片显示「没能隔开你自己的设置」，不能显示「已隔离」。"""
    empty = tmp_path / "codex_empty"
    empty.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(empty))
    client = _isolated_env_note(example_config, tmp_path, monkeypatch, ["""
[harnesses.codex_bad]
harness = "codex"
model = "gpt-5"
isolate_user_config = true
"""])
    card = _harness_card(client.get("/settings").text, "codex_bad")
    assert "没能隔开你自己的设置" in card
    assert "codex login" in card
    assert "已隔离（独立 CODEX_HOME）" not in card


def test_codex_isolation_bad_source_config_shows_not_effective_on_card(
    example_config: Path, tmp_path: Path, monkeypatch
):
    """U-11/H-2：源 config.toml 损坏时预检返回原因，卡片显示「没能隔开你自己的设置」。"""
    source = tmp_path / "codex_bad_toml"
    source.mkdir()
    (source / "auth.json").write_text("{}", encoding="utf-8")
    (source / "config.toml").write_text("broken = [\n", encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(source))
    client = _isolated_env_note(example_config, tmp_path, monkeypatch, ["""
[harnesses.codex_bad_toml]
harness = "codex"
model = "gpt-5"
isolate_user_config = true
"""])
    card = _harness_card(client.get("/settings").text, "codex_bad_toml")
    assert "没能隔开你自己的设置" in card
    assert "请修复 config.toml" in card and "不受你自己 Codex 设置的影响" in card
    assert "已隔离（独立 CODEX_HOME）" not in card


def test_codex_isolation_ignore_user_config_bad_source_config_card_still_isolated(
    example_config: Path, tmp_path: Path, monkeypatch
):
    """H-2/U-11：ignore_user_config=true 时源 config.toml 损坏不触发预检失败。"""
    source = tmp_path / "codex_bad_ignored"
    source.mkdir()
    (source / "auth.json").write_text("{}", encoding="utf-8")
    (source / "config.toml").write_text("broken = [\n", encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(source))
    client = _isolated_env_note(example_config, tmp_path, monkeypatch, ["""
[harnesses.codex_ignore_bad]
harness = "codex"
model = "gpt-5"
isolate_user_config = true
ignore_user_config = true
"""])
    card = _harness_card(client.get("/settings").text, "codex_ignore_bad")
    assert "没能隔开你自己的设置" not in card
    assert "会不会读到你自己的设置：已隔离（独立 CODEX_HOME）" in card


def test_quick_steps_rejects_only_unknown_steps(example_config: Path, monkeypatch):
    """U-7：require_one=True 的快速配置对规范化后的步骤再次判空，全是未知步骤也报错且不写盘。"""
    _mock_dsh_codex(monkeypatch)
    client = _client_for(example_config)
    before = example_config.read_text(encoding="utf-8")
    res = _post(
        client, "/settings/steps/quick", profile="claude",
        steps_present="1", steps=["not_a_real_step", "another_unknown"],
    )
    assert res.status_code == 303
    page = client.get(res.headers["location"]).text
    assert 'data-kind="error"' in page and "先勾选至少一件事" in page
    assert example_config.read_text(encoding="utf-8") == before


def test_workspace_risk_grades_stateless_disabling_and_high_risk_confirm(
    example_config: Path, tmp_path: Path, monkeypatch
):
    """U-10：工作区风险分级、stateless 联动禁用 present 隐藏域、高风险仅新勾选确认。"""
    import re

    blocks = [
        """
[harnesses.cc]
harness = "claude-code"
model = "opus"
""",
        """
[harnesses.ag]
harness = "antigravity"
model = "gemini-4-neon"
workspace_access = true
""",
        """
[harnesses.ds]
harness = "deepseek-harness"
model = "deepseek-flash"
""",
        """
[harnesses.cu]
harness = "custom-acp"
command = "gemini"
model = "m"
""",
        """
[harnesses.cx]
harness = "codex"
model = "gpt-5"
""",
        """
[harnesses.ds_stateless]
harness = "deepseek-harness"
model = "deepseek-flash"
session_mode = "stateless"
workspace_access = true
""",
    ]
    client = _isolated_env_note(example_config, tmp_path, monkeypatch, blocks)
    page = client.get("/settings").text
    assert "翻看课程文件的风险：低，--restricted 只读沙箱，只能用 Read / Glob / Grep" in _harness_card(page, "cc")
    ag = _harness_card(page, "ag")
    assert "翻看课程文件的风险：高，文件工具不经权限确认、不受工作区目录限制" in ag
    for name in ("ds", "cu"):
        assert "翻看课程文件的风险：未验证，客户端会拒绝全部权限请求，但能否限制目录取决于工具本身" in _harness_card(page, name)
    assert "翻看课程文件的风险：" not in _harness_card(page, "cx")

    # 高风险 agy：复选框带切换标记与确认文案；保存表单本身不写死 data-confirm
    assert "data-workspace-toggle" in ag
    assert "data-workspace-confirm=" in ag and "文件工具" in ag
    save_form = re.search(r'<form[^>]*action="/settings/harnesses/ag"[^>]*>', ag)
    assert save_form is not None and "data-confirm" not in save_form.group(0)

    # stateless：提示可见，复选框和 present 隐藏域都由服务端禁用（不提交）
    stateless = _harness_card(page, "ds_stateless")
    assert re.search(r'<span[^>]*data-workspace-stateless-note>选了每次都是新对话，这一项不起作用</span>', stateless)
    assert re.search(r'<input type="hidden" name="workspace_access_present" value="1" disabled>', stateless)
    assert re.search(
        r'<input type="checkbox" name="workspace_access" value="1" checked disabled[^>]*>', stateless
    )
    persistent = _harness_card(page, "ds")
    assert re.search(r'<span[^>]*data-workspace-stateless-note hidden>选了每次都是新对话，这一项不起作用</span>', persistent)

    # 模拟 stateless 模式下复选框和 present 都没提交的保存请求：原 workspace_access=true 保持不变
    res = _post(
        client, "/settings/harnesses/ds_stateless", model="deepseek-flash",
        session_mode="stateless",
    )
    assert res.status_code == 303
    saved = load_config(example_config).channel("ds_stateless")
    assert saved.session_mode == "stateless" and saved.workspace_access is True


def test_add_harness_steps_checklist_writes_selected_and_skips_incompatible(
    example_config: Path, monkeypatch
):
    """U-7：一键添加 Harness 勾选 5 步；不兼容步骤跳过并提示；旧 apply_steps=1 仍映射 extract+qa。"""
    _mock_dsh_codex(monkeypatch)
    client = _client_for(example_config)
    page = client.get("/settings").text
    assert "data-steps-checklist" in page and 'name="steps_present"' in page
    assert "data-steps-all hidden" in page and "data-steps-none hidden" in page
    assert "本机冷启动约 2–5 秒/次" in page
    assert 'data-usable="' in page

    selected = ["extract", "integrate", "qa_retrieve", "qa", "report"]
    res = _post(
        client, "/settings/harnesses/add",
        harness="deepseek-harness", model="deepseek-flash", fallback="",
        steps_present="1", steps=selected,
    )
    assert res.status_code == 303
    cfg = load_config(example_config)
    assert cfg.steps["extract"] == "harness:dsh_deepseek"
    for step in selected:
        assert cfg.steps[step] == "harness:dsh_deepseek"
    # exam_plan 未显式写时由 load_config 跟随 extract，这里不做“未改”断言
    untouched = {"page_digest", "match", "review", "material"}
    assert all(cfg.steps[s] != "harness:dsh_deepseek" for s in untouched)

    # 勾选了能力不满足的 page_digest（dsh 不能看图）：跳过并在 flash 列出
    res2 = _post(
        client, "/settings/harnesses/add",
        harness="deepseek-harness", model="deepseek-flash",
        steps_present="1", steps=["page_digest", "extract"],
    )
    assert res2.status_code == 303
    flash_text = client.get(res2.headers["location"]).text
    assert "这几件它做不了，没有交给它" in flash_text and "识别课件和资料" in flash_text
    cfg2 = load_config(example_config)
    assert cfg2.channel("dsh_deepseek_2").model == "deepseek-flash"
    assert cfg2.steps["page_digest"] != "harness:dsh_deepseek_2"
    assert cfg2.steps["extract"] == "harness:dsh_deepseek_2"

    # 旧的 apply_steps=1（无 steps_present）仍然只切 extract + qa
    res3 = _post(
        client, "/settings/harnesses/add",
        harness="deepseek-harness", model="deepseek-flash", apply_steps="1",
    )
    assert res3.status_code == 303
    cfg3 = load_config(example_config)
    assert cfg3.steps["extract"] == "harness:dsh_deepseek_3"
    assert cfg3.steps["qa"] == "harness:dsh_deepseek_3"
    assert cfg3.steps["integrate"] != "harness:dsh_deepseek_3"

    # 带 steps_present 但一个都没勾：只新增渠道，不修改任何步骤映射
    before_steps = dict(load_config(example_config).steps)
    res4 = _post(
        client, "/settings/harnesses/add",
        harness="deepseek-harness", model="deepseek-flash", steps_present="1",
    )
    assert res4.status_code == 303
    page4 = client.get(res4.headers["location"]).text
    assert "已加上「dsh_deepseek_4」" in page4
    assert 'data-kind="error"' not in page4
    cfg4 = load_config(example_config)
    assert "dsh_deepseek_4" in cfg4.harnesses and cfg4.steps == before_steps


def test_add_harness_empty_steps_checklist_still_adds_without_mapping_changes(
    example_config: Path, monkeypatch
):
    """U-7：一键添加 Harness / 自定义 ACP 空勾选可继续建档，步骤映射保持不变；快速配置仍要求至少一项。"""
    _mock_dsh_codex(monkeypatch)
    client = _client_for(example_config)
    before = dict(load_config(example_config).steps)

    res = _post(
        client, "/settings/harnesses/add",
        harness="deepseek-harness", model="deepseek-flash", steps_present="1",
    )
    assert res.status_code == 303
    page = client.get(res.headers["location"]).text
    assert "已加上「dsh_deepseek」" in page and 'data-kind="error"' not in page
    cfg = load_config(example_config)
    assert "dsh_deepseek" in cfg.harnesses and cfg.steps == before

    res2 = _post(
        client, "/settings/harnesses/add-custom",
        command="gemini", model="m", args="", steps_present="1",
    )
    assert res2.status_code == 303
    page2 = client.get(res2.headers["location"]).text
    assert "已加上「custom_acp」" in page2 and 'data-kind="error"' not in page2
    cfg2 = load_config(example_config)
    assert "custom_acp" in cfg2.harnesses and cfg2.steps == before


def test_add_custom_acp_and_quick_steps_checklist(example_config: Path, monkeypatch):
    """U-7：自定义 ACP 勾选清单；单模型快速配置支持所选步骤/空提交拒绝/全部步骤不 400。"""
    _mock_dsh_codex(monkeypatch)
    client = _client_for(example_config)
    # 添加自定义 ACP 并勾取允许的步骤
    res = _post(
        client, "/settings/harnesses/add-custom",
        command="gemini", model="gemini-4-neon", args="--acp",
        steps_present="1", steps=["page_digest", "extract"],
    )
    assert res.status_code == 303
    cfg = load_config(example_config)
    assert cfg.steps["extract"] == "harness:custom_acp"
    assert cfg.steps["page_digest"] != "harness:custom_acp"  # custom-acp 预设不支持看图
    flash_text = client.get(res.headers["location"]).text
    assert "这几件它做不了，没有交给它" in flash_text

    # 快速配置不带 steps_present：保持旧行为（全部兼容步骤）
    res_old = _post(client, "/settings/steps/quick", profile="claude")
    assert res_old.status_code == 303
    assert all(value == "claude" for value in load_config(example_config).steps.values())

    # 带 steps_present 只改勾选的步骤
    res_subset = _post(
        client, "/settings/steps/quick", profile="claude",
        steps_present="1", steps=["extract", "qa_retrieve"],
    )
    assert res_subset.status_code == 303
    cfg_subset = load_config(example_config)
    assert cfg_subset.steps["extract"] == "claude" and cfg_subset.steps["qa_retrieve"] == "claude"

    # 带 steps_present 但空列表：错误提示、不写盘
    before = example_config.read_text(encoding="utf-8")
    res_empty = _post(client, "/settings/steps/quick", profile="deepseek", steps_present="1")
    assert res_empty.status_code == 303
    assert "先勾选至少一件事" in client.get(res_empty.headers["location"]).text
    assert example_config.read_text(encoding="utf-8") == before

    # 全选 10 个步骤（字段数接近上限）：不应 400；快速配置下拉 option 带 data-usable
    all_steps = ["page_digest", "match", "exam_plan", "extract", "integrate", "review",
                 "material", "report", "qa_retrieve", "qa"]
    res_all = _post(
        client, "/settings/steps/quick", profile="claude",
        steps_present="1", steps=all_steps,
    )
    assert res_all.status_code == 303
    cfg_all = load_config(example_config)
    assert all(value == "claude" for value in cfg_all.steps.values())
    page = client.get("/settings").text
    assert "data-usable=" in page
    assert "data-steps-checklist" in page
    assert 'data-need-checked="steps"' in page
    assert "data-confirm=\"把勾选的 {n} 件事都交给它" in page


def test_delete_target_inline_table_falls_back_to_plain_delete(tmp_path: Path):
    """手写的内联表没有独立表头，找不到注释归属节点时退回普通删除，而不是让整个删除失败。"""
    path = tmp_path / "inline.toml"
    path.write_text(
        '[paths]\ndata_dir = "data"\n\n'
        '[harnesses]\n'
        '# 内联写法的渠道\n'
        'inline_acp = { harness = "custom-acp", command = "kimi", model = "k2" }\n'
        'keep_acp = { harness = "custom-acp", command = "kimi", model = "k3" }\n',
        encoding="utf-8",
    )
    updated = config_edit.delete_target(load_config(path), "inline_acp")
    assert "inline_acp" not in updated.harnesses and "keep_acp" in updated.harnesses
    text = path.read_text(encoding="utf-8")
    assert "inline_acp" not in text and "keep_acp" in text



# ---------- 阶段二 U-1 / C-11：接入概览与字段来源 ----------

def test_access_overview_shows_counts_steps_and_check_problems(example_config: Path):
    _append(example_config, """
[models.broken_relay]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"

[models.broken_relay.options]
fallback = "missing_target"
""")
    # 再让一个步骤指向不存在的档案，确保概览里的「步骤覆盖」出现坏步骤链接
    example_config.write_text(
        example_config.read_text(encoding="utf-8").replace('extract = "claude"', 'extract = "missing_model"'),
        encoding="utf-8",
    )
    page = _client_for(example_config).get("/settings").text
    # 有事情做不了时，最上面写清几件、能点过去，分开选的那一块自动展开
    top = page.split('id="problems"', 1)[1].split('id="who"', 1)[0]
    assert "件事现在做不了" in top and 'href="#steps"' in top
    assert '<details class="fold" id="steps" open>' in page
    access = page.split('id="access"', 1)[1].split('class="note version"', 1)[0]
    assert "备用模型「missing_target」不存在" in access  # cfg.check() 的问题上屏
    assert 'class="problems plain-list"' in access and "档案" not in access and "渠道" not in access
    assert "<form" not in access and "<button" not in access


def test_access_overview_reports_no_problems_when_config_clean(tmp_path: Path):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("""
[paths]
data_dir = "data"

[models.a]
adapter = "openai_compat"
model = "m-ok"
base_url = "http://127.0.0.1:11434/v1"
vision = true

[steps]
page_digest = "a"
match = "a"
exam_plan = "a"
extract = "a"
integrate = "a"
review = "a"
material = "a"
report = "a"
qa_retrieve = "a"
qa = "a"
""", encoding="utf-8")
    page = _client_for(cfg_path).get("/settings").text
    assert 'id="access"' not in page and "条建议" not in page  # 没有问题就不出声
    assert "件事现在做不了" not in page


def test_profile_row_uses_field_sources_and_returns_paths(example_config: Path, monkeypatch):
    import os

    from lecture_analyzer.web import settings_page

    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    env = example_config.parent / ".env"
    env.write_text("GEMINI_MODEL=dotenv-model\n", encoding="utf-8")
    try:
        cfg = load_config(example_config)
        row = next(r for r in settings_page.settings_view(cfg)["profiles"] if r["name"] == "gemini")
        assert row["model"] == "dotenv-model"
        assert row["sources"]["model"].kind == "dotenv"
        assert row["model_place"] == ".env 的 GEMINI_MODEL"
        assert row["config_path"] == str(example_config.resolve())
        assert row["env_path"] == str(env.resolve())
    finally:
        os.environ.pop("GEMINI_MODEL", None)


def test_add_api_form_structured_options_match_accepted_modes(example_config: Path):
    """C-7：UI 结构化下拉框的可选值集合 = 加载/写入接受的 STRUCTURED_MODES。"""
    import re

    from lecture_analyzer.llm.base import STRUCTURED_MODES

    page = _client_for(example_config).get("/settings").text
    form = page.split('id="add-api-form"', 1)[1].split("</details>", 1)[0]
    select = form.split('name="structured"', 1)[1].split("</select>", 1)[0]
    values = re.findall(r'value="([^"]+)"', select)
    assert set(values) == set(STRUCTURED_MODES)


def test_profile_card_shows_system_env_still_in_effect(example_config: Path, monkeypatch):
    """C-11：.env 里置空但系统环境变量仍有值时，卡片提示「系统环境变量仍在生效」。"""
    import os

    from lecture_analyzer.web import settings_page

    monkeypatch.setenv("GEMINI_MODEL", "sys-model")
    env = example_config.parent / ".env"
    env.write_text("GEMINI_MODEL=\n", encoding="utf-8")
    try:
        cfg = load_config(example_config)
        row = next(r for r in settings_page.settings_view(cfg)["profiles"] if r["name"] == "gemini")
        assert row["model"] == "sys-model"
        assert row["sources"]["model"].kind == "system_env"
        assert "系统环境变量仍在生效" in row["system_env_hint"] and "GEMINI_MODEL" in row["system_env_hint"]
        page = _client_for(example_config).get("/settings").text
        card = page[page.index('id="model-gemini"'):]
        card = card[:card.index("</article>")]
        assert "系统环境变量仍在生效" in card and "GEMINI_MODEL" in card
    finally:
        os.environ.pop("GEMINI_MODEL", None)


def test_access_overview_shows_warning_level_issues(tmp_path: Path):
    """U-1/C-4：C-4 落地后概览改用 cfg.issues()，hint 级也上屏（旧 check() 不含 hint）。"""
    from lecture_analyzer.config import load_config

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("""
[paths]
data_dir = "data"

[models.m]
adapter = "anthropic"
model = "m"
vision = true
structured = "json_object"

[steps]
page_digest = "m"
match = "m"
exam_plan = "m"
extract = "m"
integrate = "m"
review = "m"
material = "m"
report = "m"
qa_retrieve = "m"
qa = "m"
""", encoding="utf-8")
    cfg = load_config(cfg_path)
    assert cfg.check() == []  # 只有 hint：旧 check() 为空
    hint = next(i for i in cfg.issues() if i.code == "cap.structured_alias")
    assert hint.level == "hint"
    page = _client_for(cfg_path).get("/settings").text
    access = page.split('id="access"', 1)[1].split('class="note version"', 1)[0]
    assert "1 条建议" in access and "「m」的 structured=json_object" in access  # 建议收着，写明是哪个账号
    assert "档案" not in access


def test_access_overview_issue_location_shows_step_for_duplicate_messages(tmp_path: Path):
    """两个步骤引用同一个被隔离档案时，消息可能相同，但界面必须显示各自步骤定位。"""
    from lecture_analyzer.config import load_config

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("""
[models.k]
adapter = "nope"
model = "m"

[steps]
extract = "k"
report = "k"
""", encoding="utf-8")
    cfg = load_config(cfg_path)
    steps = {i.field: i for i in cfg.issues() if i.code == "step.unresolved"}
    assert "steps.extract" in steps and "steps.report" in steps
    page = _client_for(cfg_path).get("/settings").text
    access = page.split('id="access"', 1)[1].split('class="note version"', 1)[0]
    assert "写笔记：" in access and "写考前报告：" in access


def test_access_overview_does_not_count_zero_budget_profile_as_usable_step(tmp_path: Path):
    from lecture_analyzer.config import load_config
    from lecture_analyzer.web import settings_page

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("""
[models.m]
adapter = "openai_compat"
model = "m"
base_url = "https://m.example/v1"
max_context = 20000
max_output = 16000

[steps]
qa = "m"
""", encoding="utf-8")
    cfg = load_config(cfg_path)
    view = settings_page.settings_view(cfg)
    assert view["access_summary"]["steps_ok"] == 0  # 零预算档案不能算作可用步骤
    assert view["access_summary"]["steps_bad"] >= 1
    assert any(i.code == "profile.input_budget" for i in view["access_summary"]["issues"])


# ---------- 3A 复核修复：命名空间引用、不可用目标、步骤占位 ----------


@pytest.mark.parametrize("api_dupe_valid", [True, False], ids=["valid-api-dupe", "isolated-api-dupe"])
def test_delete_harness_with_same_name_api_preserves_namespaced_refs(
    tmp_path: Path, api_dupe_valid: bool,
):
    """删除 harness:dupe 时 model:dupe 的步骤 / fallback / ASR / SQLite 引用都不被误改。"""
    api_block = (
        """
[models.dupe]
adapter = "openai_compat"
model = "m"
base_url = "https://dupe.example/v1"
audio = true
"""
        if api_dupe_valid
        else """
[models.dupe]
adapter = "nope"
model = "m"
"""
    )
    path = tmp_path / "config.toml"
    path.write_text(f"""
[paths]
data_dir = "data"
{api_block}
[models.keep]
adapter = "openai_compat"
model = "m"
base_url = "https://keep.example/v1"

[models.keep.options]
fallback = "model:dupe"

[harnesses.dupe]
harness = "codex"
model = "m"

[harnesses.hkeep]
harness = "codex"
model = "m"
fallback = "harness:dupe"

[harnesses.swap]
harness = "antigravity"
model = "gemini-4-neon"
audio = true

[steps]
extract = "model:dupe"
report = "harness:dupe"

[asr]
backend = "llm"
llm_profile = "model:dupe"
""", encoding="utf-8")
    cfg = load_config(path)
    with Library(cfg.data_dir / "lecture.db") as library:
        keep_course = library.add_course("保留模型引用", CourseSettings(subject="药理学"))
        library.update_course(keep_course.id, asr="llm:model:dupe")
        swap_course = library.add_course("改指 Harness 引用", CourseSettings(subject="药理学"))
        library.update_course(swap_course.id, asr="llm:harness:dupe")
    client = _client_for(path)
    # 同名 API 与 Harness 并存，/settings 仍应正常渲染（候选/引用检查不拿裸名重新解析）
    page = client.get("/settings")
    assert page.status_code == 200
    assert "harness:dupe" in page.text and "model:dupe" in page.text

    res = _post(client, "/settings/harnesses/dupe/delete", replacement="harness:swap")
    assert res.status_code == 303
    assert "harness:harness:" not in path.read_text(encoding="utf-8")
    reloaded = load_config(path)
    assert "dupe" not in reloaded.harnesses
    assert "dupe" in reloaded.models if api_dupe_valid else "dupe" in reloaded.isolated_models
    assert "dupe" not in reloaded.models if not api_dupe_valid else True
    # 显式 model:dupe 引用保持；harness:dupe 引用改指到 harness:swap（前缀只出现一次）
    assert reloaded.steps["extract"] == "model:dupe"
    assert reloaded.steps["report"] == "harness:swap"
    assert reloaded.profile("keep").options["fallback"] == "model:dupe"
    assert reloaded.harnesses["hkeep"].fallback == "harness:swap"
    assert reloaded.asr.llm_profile == "model:dupe"
    with Library(reloaded.data_dir / "lecture.db") as library:
        assert library.course_by_id(keep_course.id).asr == "llm:model:dupe"
        assert library.course_by_id(swap_course.id).asr == "llm:harness:swap"


class _StepSelects(HTMLParser):
    """收集页面各步骤 <select> 的选项与当前选中值。"""

    def __init__(self, names: set[str]) -> None:
        super().__init__(convert_charrefs=True)
        self.names = names
        self.selects: dict[str, list[dict]] = {}
        self._select: str | None = None
        self._option: dict | None = None

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        if tag == "select" and data.get("name") in self.names:
            self._select = data["name"]
            self.selects[self._select] = []
        elif tag == "option" and self._select is not None:
            self._option = {
                "value": data.get("value", ""),
                "selected": "selected" in data,
                "label": "",
            }

    def handle_data(self, data):
        if self._option is not None:
            self._option["label"] += data

    def handle_endtag(self, tag):
        if tag == "option" and self._select is not None and self._option is not None:
            self._option["label"] = self._option["label"].strip()
            self.selects[self._select].append(self._option)
            self._option = None
        elif tag == "select" and self._select is not None:
            self._select = None


def test_step_select_keeps_zero_current_value_and_saving_other_step_preserves_it(tmp_path: Path):
    from lecture_analyzer.web import settings_page

    path = tmp_path / "config.toml"
    path.write_text("""
[models.zero]
adapter = "openai_compat"
model = "m"
base_url = "https://zero.example/v1"
max_context = 20000
max_output = 16000

[models.good]
adapter = "openai_compat"
model = "m"
base_url = "https://good.example/v1"
vision = true

[steps]
page_digest = "good"
match = "good"
exam_plan = "good"
extract = "zero"
integrate = "good"
review = "good"
material = "good"
report = "good"
qa_retrieve = "good"
qa = "zero"
""", encoding="utf-8")
    client = _client_for(path)
    res = client.get("/settings")
    assert res.status_code == 200
    parser = _StepSelects(set(settings_page.config_edit.STEP_LABELS))
    parser.feed(res.text)
    assert set(parser.selects) == set(settings_page.config_edit.STEP_LABELS)
    qa_selected = next(opt for opt in parser.selects["qa"] if opt["selected"])
    assert qa_selected["value"] == "zero"
    assert "用不了" in qa_selected["label"] and "输入预算为 0" in qa_selected["label"]
    extract_selected = next(opt for opt in parser.selects["extract"] if opt["selected"])
    assert extract_selected["value"] == "zero"
    # 按页面上实际选中的值提交表单，只显式改 extract → good
    form = {step: next(opt["value"] for opt in options if opt["selected"])
            for step, options in parser.selects.items()}
    form["extract"] = "good"
    posted = _post(client, "/settings/steps", **form)
    assert posted.status_code == 303
    reloaded = load_config(path)
    assert reloaded.steps["extract"] == "good"
    assert reloaded.steps["qa"] == "zero"  # 未被修改的无效引用原样保留，不静默改指


def test_zero_budget_profile_cannot_be_replacement_asr_or_quick_target(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text("""
[paths]
data_dir = "data"

[models.victim]
adapter = "openai_compat"
model = "m"
base_url = "https://victim.example/v1"
audio = true

[models.zero]
adapter = "openai_compat"
model = "m"
base_url = "https://zero.example/v1"
audio = true
max_context = 20000
max_output = 16000

[models.good]
adapter = "openai_compat"
model = "m"
base_url = "https://good.example/v1"
audio = true

[steps]
qa = "victim"

[asr]
backend = "llm"
llm_profile = "victim"
""", encoding="utf-8")
    cfg = load_config(path)
    with Library(cfg.data_dir / "lecture.db") as library:
        course = library.add_course("药理学", CourseSettings(subject="药理学"))
        library.update_course(course.id, asr="llm:victim")
    # 候选筛选直接排除零预算档案
    refs = [item["ref"] for item in config_edit.compatible_replacements(cfg, "victim")]
    assert "zero" not in refs and "good" in refs

    client = _client_for(path)
    before = path.read_bytes()
    # 删除替代提交被拒绝，TOML 与 SQLite 均保持原值
    res = _post(client, "/settings/models/victim/delete", replacement="zero")
    assert res.status_code == 303
    assert "输入预算" in client.get(res.headers["location"]).text
    assert path.read_bytes() == before
    with Library(cfg.data_dir / "lecture.db") as library:
        assert library.course_by_id(course.id).asr == "llm:victim"
    # 转写设置被拒绝
    res_asr = _post(client, "/settings/asr", backend="llm", llm_profile="zero",
                    funasr_preset="sensevoice", qwen3_size="0.6b", device="cpu", model_dir="models")
    assert "输入预算" in client.get(res_asr.headers["location"]).text
    assert path.read_bytes() == before
    # 快速配置直接调用被拒绝
    with pytest.raises(ValueError, match="输入预算"):
        config_edit.apply_single_model(cfg, "zero", steps=["qa"])
    res_quick = _post(client, "/settings/steps/quick", profile="zero", steps_present="1", steps="qa")
    assert "输入预算" in client.get(res_quick.headers["location"]).text
    assert path.read_bytes() == before
