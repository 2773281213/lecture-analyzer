"""块 2a：设置页两套体系区块、渠道编辑/删除/迁移、自定义 ACP 与运行态清理。"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lecture_analyzer.config import load_config
from lecture_analyzer import config_edit
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.library import Library
from lecture_analyzer.llm.harness.discovery import ResolvedCommand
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
    assert "API / 中转站模型" in page and "本机 Harness 工具" in page
    assert 'id="model-claude"' in page and 'id="harness-dsh_test"' in page
    assert 'id="model-dsh_test"' not in page  # Harness 渠道不出现在 API 区块
    harness_section = page.split('id="harnesses"', 1)[1].split('id="steps"', 1)[0]
    assert 'name="base_url"' not in harness_section and 'name="key"' not in harness_section
    assert "本机 Harness（复用本地登录）" in harness_section


def test_settings_detected_harnesses_include_dsh_and_codex(example_config: Path, monkeypatch):
    _mock_dsh_codex(monkeypatch)
    page = _client_for(example_config).get("/settings").text
    assert 'id="add-harness-form"' in page
    assert "DeepSeek Harness" in page and "dsh.exe" in page
    assert "Codex" in page and "codex.exe" in page
    assert 'id="add-custom-acp-form"' in page and "添加自定义 ACP 工具" in page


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
    assert "安全提示：仅 Claude Code 具备 --restricted 工具沙箱" in page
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

    monkeypatch.setattr(settings_page, "ping", lambda target: (True, "0.1s，输入 1 / 输出 1 token"))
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
    assert "检测到旧版配置格式的本机 Harness 档案" in page and "一键迁移到新配置格式" in page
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
    assert "步骤「整理笔记」" in page and "全局大模型转写 [asr].llm_profile" in page
    assert "课程「药理学」的转写方案" in page and "档案「other」的 fallback" in page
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
    # 不兼容替代者（不支持听音频）被拒
    res = _post(client, "/settings/harnesses/agy_victim/delete", replacement="replacement_noaudio")
    assert "不支持音频输入" in client.get(res.headers["location"]).text
    assert "agy_victim" in load_config(example_config).harnesses

    calls: list[tuple] = []
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness.broker.reset_channel_harness",
        lambda data_dir, name: calls.append((data_dir, name)) or 3,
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
    assert "密钥未自动删除" in page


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
    assert '<optgroup label="API / 中转站">' in page and '<optgroup label="本机 Harness">' in page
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
    assert '<optgroup label="大模型转写 · API / 中转站">' in new_page
    assert '<optgroup label="大模型转写 · 本机 Harness">' in new_page
    assert '<optgroup label="本地语音识别">' in new_page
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
    dataflow_section = client.get("/settings").text.split('id="dataflow"', 1)[1].split('id="models"', 1)[0]
    assert "deepseek.com（本机 DeepSeek Harness 直连）" in dataflow_section
    assert "自定义 ACP 服务" in dataflow_section
    assert "dsh_local（本机 Harness）" in dataflow_section and "custom_local（本机 Harness）" in dataflow_section
    # Harness 官方直连不标为第三方中转
    for row_text in ("dsh_local（本机 Harness）", "custom_local（本机 Harness）"):
        cell = dataflow_section.split(row_text, 1)[1].split("</tr>", 1)[0]
        assert "第三方中转" not in cell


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
    assert "缺少密钥" in page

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
    assert "就绪" in page and "缺少密钥" not in page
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
    for name in ("ping", "check_capabilities", "list_remote_models"):
        monkeypatch.setattr(settings_page, name, lambda *a, _n=name, **k: (_ for _ in ()).throw(
            AssertionError(f"刷新检测不应调用 {_n}")))
    try:
        client = _client_for(example_config)

        def status_line(page: str) -> str:
            text = page.split('data-harness-status>', 1)[1]
            return text.split("</p>", 1)[0]

        page = client.get("/settings").text
        status = status_line(page)
        assert "Claude Code 未检测到" in status and "Antigravity 未检测到" in status
        assert "DeepSeek Harness 未检测到" in status and "Codex" in status and "未检测到" in status
        assert "刷新本机 CLI 检测" in page

        # 不点刷新，重新渲染页面就能看到新装的 CLI（未找到没有进缓存）
        state["path"] = "C:/tools/old-dsh.exe"
        page = client.get("/settings").text
        assert "DeepSeek Harness 检测到" in status_line(page)
        assert "old-dsh.exe" in page and 'id="add-harness-form"' in page

        # 已找到结果被缓存：路径变了也要点刷新才更新
        state["path"] = "C:/tools/new-dsh.exe"
        page = client.get("/settings").text
        assert "old-dsh.exe" in page and "new-dsh.exe" not in page
        res = _post(client, "/settings/harnesses/refresh")
        assert res.status_code == 303 and res.headers["location"] == "/settings#harnesses"
        page = client.get(res.headers["location"]).text
        assert "已刷新本机 CLI 检测" in page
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
    assert "已刷新本机 CLI 检测" in client.get(res.headers["location"]).text


def test_harness_reset_sessions_route_calls_cleanup(example_config: Path, monkeypatch):
    """U-9：卡片有带确认的「重置会话」按钮，路由调用统一清理函数并 flash 清理数量。"""
    _append(example_config, """
[harnesses.agy_reset]
harness = "antigravity"
model = "gemini-4-neon"
""")
    calls: list[tuple] = []
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness.broker.reset_channel_harness",
        lambda data_dir, name: calls.append((data_dir, name)) or 4,
    )
    client = _client_for(example_config)
    page = client.get("/settings").text
    card = page[page.index('id="harness-agy_reset"'):]
    card = card[:card.index("</article>")]
    assert 'action="/settings/harnesses/agy_reset/reset"' in card
    assert 'data-confirm="会中断这个渠道正在进行的问答或整理' in card
    assert "重置会话" in card
    res = _post(client, "/settings/harnesses/agy_reset/reset")
    assert res.status_code == 303
    data_dir = load_config(example_config).data_dir
    assert calls == [(data_dir, "agy_reset")]
    assert "已清理 4 个关联会话" in client.get(res.headers["location"]).text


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

