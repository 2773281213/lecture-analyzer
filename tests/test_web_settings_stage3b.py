"""阶段三 U-3 / U-4 / U-5 设置页离线测试：预设建档、状态分级与高级字段。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from lecture_analyzer import config_edit
from lecture_analyzer.config import load_config
from lecture_analyzer.llm import probe_cache
from lecture_analyzer.llm.harness.discovery import ResolvedCommand
from lecture_analyzer.llm.probe import CapabilityResult
from lecture_analyzer.web import create_app, settings_page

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


def _card(html: str, anchor: str) -> str:
    start = html.index(f'id="{anchor}"')
    text = html[start:]
    return text[:text.index("</article>")]


def _api_advanced(**overrides):
    values = {
        "advanced_present": "1",
        "structured": "json_object",
        "vision": "0",
        "supports_effort": "0",
        "max_output": "32000",
        "max_context": "128000",
        "timeout_s": "600",
        "fallback": "",
        "include_usage": "1",
        "max_tokens_param": "max_tokens",
    }
    values.update(overrides)
    return values


# ---------- U-3 添加表单 ----------


def test_add_api_form_has_preset_select_and_preset_placeholders(example_config: Path):
    html = _client_for(example_config).get("/settings").text
    start = html.index('id="add-api-form"')
    form = html[start:html.index("</details>", start)]
    assert '<details class="form-card" id="add-api-form">' in html and "<dialog" not in form
    assert 'name="preset"' in form and 'value="deepseek"' in form and "自定义" in form
    assert 'name="adapter"' in form and 'value=""' in form and "（按预设）" in form
    assert 'name="structured"' in form and form.count("（按预设）") >= 2
    assert 'name="key"' in form and 'name="model"' in form
    # model 可以留空：不带 required
    model_input = form[form.index('name="model"'):]
    model_input = model_input[:model_input.index(">")]
    assert "required" not in model_input
    # 默认结构化输出不再选中 json_object
    assert '<option value="json_object" selected' not in form


def test_add_api_preset_nojs_creates_profile_and_saves_key(example_config: Path, memory_keyring):
    client = _client_for(example_config)
    res = _post(
        client, "/settings/models/add",
        preset="deepseek", name="ds", key="sk-ds",
    )
    assert res.status_code == 303 and res.headers["location"] == "/settings#model-ds"
    cfg = load_config(example_config)
    profile = cfg.profile("ds")
    assert profile.adapter == "openai_compat"
    assert profile.structured == "json_object"
    assert profile.options["stream"] is True
    assert profile.max_output == 393_216 and profile.max_context == 1_000_000
    # 示例配置已有 deepseek 使用 DEEPSEEK_API_KEY → 自动加后缀；TOML 不保存 preset
    assert profile.api_key_env == "DEEPSEEK_API_KEY_2"
    text = example_config.read_text(encoding="utf-8")
    ds_block = text.split("[models.ds]", 1)[1].split("\n[", 1)[0]
    assert "preset =" not in ds_block and "preset=" not in ds_block
    assert memory_keyring.store[("lecture-analyzer", "DEEPSEEK_API_KEY_2")] == "sk-ds"


def test_add_api_preset_explicit_values_override_preset(example_config: Path):
    client = _client_for(example_config)
    res = _post(
        client, "/settings/models/add",
        preset="deepseek", name="ds2", adapter="openai_compat", model="custom-model",
        base_url="https://my-relay.example/v1", structured="prompt",
    )
    assert res.status_code == 303
    profile = load_config(example_config).profile("ds2")
    assert profile.model == "custom-model"
    assert profile.base_url == "https://my-relay.example/v1"
    assert profile.structured == "prompt"  # 显式覆盖预设 json_object
    assert profile.options["stream"] is True  # 未显式覆盖的仍取预设
    assert profile.api_key_env == "DEEPSEEK_API_KEY_2"


def test_add_api_custom_auto_generates_key_env_and_rejects_bad_input(example_config: Path, memory_keyring):
    client = _client_for(example_config)
    res = _post(
        client, "/settings/models/add",
        preset="", name="my-relay", adapter="openai_compat",
        base_url="https://relay.example/v1", key="sk-relay",
    )
    assert res.status_code == 303
    saved = load_config(example_config)
    assert saved.profile("my-relay").api_key_env == "MY_RELAY_API_KEY"
    assert "structured" not in example_config.read_text(encoding="utf-8").split("[models.my-relay]")[1].split("[")[0]
    assert memory_keyring.store[("lecture-analyzer", "MY_RELAY_API_KEY")] == "sk-relay"

    before = example_config.read_bytes()
    bad = _post(client, "/settings/models/add", preset="nope", name="x", adapter="openai_compat")
    assert bad.status_code == 303
    assert "未知的预设" in client.get(bad.headers["location"]).text
    dup = _post(client, "/settings/models/add", preset="deepseek", name="deepseek")
    assert dup.status_code == 303 and "已经存在" in client.get(dup.headers["location"]).text
    assert example_config.read_bytes() == before


# ---------- U-4 状态分级与探测缓存 ----------


def test_status_connection_capabilities_stale_and_all_skipped(example_config: Path, monkeypatch, memory_keyring):
    _append(example_config, """
[models.status_test]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "STATUS_TEST_KEY"
vision = true
""")
    memory_keyring.store[("lecture-analyzer", "STATUS_TEST_KEY")] = "sk-status"
    client = _client_for(example_config)
    monkeypatch.setattr(settings_page, "ping_detailed", lambda target: (True, "0.2s，输入 1 / 输出 1 token", None))
    resp = _post_json(client, "/settings/models/status_test/test")
    body = resp.json()
    assert body["ok"] is True and body["status"]["label"] == "连接通过"
    page = client.get("/settings").text
    card = _card(page, "model-status_test")
    chip = card[card.index("data-status-chip"):]
    chip_text = chip[:chip.index(">")]
    chip = chip[chip.index(">") + 1:chip.index("</span>")]
    assert "连接通过" in chip and "0.2s" not in chip  # 耗时在 title，不塞进 chip 文案
    assert "0.2s" in chip_text and "指纹：" in chip_text
    rec, stale = probe_cache.read(load_config(example_config), "status_test")
    assert rec is not None and stale is False

    # 能力全部 skipped：不算能力已验证，原连接状态不变
    monkeypatch.setattr(
        settings_page, "check_capabilities",
        lambda target: [
            CapabilityResult("vision", "看图", "skipped", "未声明"),
            CapabilityResult("audio", "听音频", "skipped", "未声明"),
            CapabilityResult("structured", "结构化输出", "skipped", "未声明"),
        ],
    )
    caps = _post_json(client, "/settings/models/status_test/capabilities").json()
    assert caps["status"]["label"] == "连接通过"
    page = _card(client.get("/settings").text, "model-status_test")
    assert "能力已验证" not in page and "连接通过" in page

    # 部分失败 → 能力异常
    monkeypatch.setattr(
        settings_page, "check_capabilities",
        lambda target: [
            CapabilityResult("vision", "看图", "failed", "颜色不对"),
            CapabilityResult("audio", "听音频", "skipped", "未声明"),
            CapabilityResult("structured", "结构化输出", "skipped", "未声明"),
        ],
    )
    caps = _post_json(client, "/settings/models/status_test/capabilities").json()
    assert caps["status"]["label"].startswith("能力异常：") and "看图" in caps["status"]["label"]
    assert "能力异常：看图" in client.get("/settings").text

    # 改型号后记录仍在但显示已过期
    saved = _post(client, "/settings/models/status_test", model="m2", base_url="https://relay.example/v1")
    assert saved.status_code == 303
    page = _card(client.get("/settings").text, "model-status_test")
    assert "已过期：配置已改，请重新测试" in page


def test_status_capabilities_verified_and_probe_detail_redacted(example_config: Path, monkeypatch):
    _append(example_config, """
[models.redact_test]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "REDACT_TEST_KEY"
vision = true
""")
    monkeypatch.setenv("REDACT_TEST_KEY", "very-secret-redact-value")
    client = _client_for(example_config)
    monkeypatch.setattr(
        settings_page, "ping_detailed",
        lambda target: (False, "401 密钥 very-secret-redact-value 被拒绝", None),
    )
    resp = _post_json(client, "/settings/models/redact_test/test")
    assert resp.json()["status"]["label"] == "连接失败"
    text = probe_cache.cache_path(load_config(example_config).data_dir).read_text(encoding="utf-8")
    assert "very-secret-redact-value" not in text

    monkeypatch.setattr(
        settings_page, "check_capabilities",
        lambda target: [
            CapabilityResult("vision", "看图", "ok", "支持"),
            CapabilityResult("audio", "听音频", "skipped", "未声明"),
            CapabilityResult("structured", "结构化输出", "ok", "支持"),
        ],
    )
    caps = _post_json(client, "/settings/models/redact_test/capabilities").json()
    assert caps["status"]["label"] == "能力已验证"
    assert "能力已验证" in client.get("/settings").text


def test_harness_status_prerequisite_and_connection_does_not_imply_login(example_config: Path, monkeypatch):
    monkeypatch.setattr(
        "lecture_analyzer.llm.harness.discovery.resolve_harness_command",
        lambda kind, explicit="": (
            ResolvedCommand(Path("C:/mock/agy.cmd"), ("C:/mock/agy.cmd",), is_batch=True)
            if kind == "antigravity" else None
        ),
    )
    _append(example_config, """
[harnesses.agy_status]
harness = "antigravity"
model = "gemini-4-neon"
""")
    client = _client_for(example_config)
    card = _card(client.get("/settings").text, "harness-agy_status")
    assert "已找到 CLI·登录状态未知" in card

    monkeypatch.setattr(settings_page, "ping_detailed", lambda target: (True, "0.1s，输入 1 / 输出 1 token", None))
    resp = _post_json(client, "/settings/harnesses/agy_status/test").json()
    assert resp["status"]["label"] == "连接通过"
    card = _card(client.get("/settings").text, "harness-agy_status")
    assert "连接通过" in card and "已登录" not in card


# ---------- U-5 高级字段、来源与表驱动写入 ----------


def test_advanced_fields_template_and_sources(example_config: Path):
    _append(example_config, """
[models.adv_legacy]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "ADV1_KEY"

[models.adv_legacy.options]
stream = true
include_usage = false

[models.old_legacy]
adapter = "harness"
model = "m"
vision = true

[models.old_legacy.options]
harness = "codex"
""")
    html = _client_for(example_config).get("/settings").text
    ok_card = _card(html, "model-claude")
    assert 'class="card-advanced" id="model-claude-adv"' in ok_card
    assert 'name="advanced_present" value="1"' in ok_card
    for field in ("structured", "vision", "supports_effort", "max_output", "max_context",
                  "timeout_s", "fallback", "api_key_env"):
        assert f'id="model-claude-f-{field}"' in ok_card, field
    # OpenAI 兼容卡片包含 stream / include_usage / max_tokens_param（stream 关闭也渲染 include_usage）
    card = _card(html, "model-adv_legacy")
    assert 'name="stream"' in card and 'name="include_usage"' in card and 'name="max_tokens_param"' in card
    assert "来源 [options]" in card and "来源 config.toml" in card and "来源 默认" in card
    # 非 OpenAI 兼容不渲染 max_tokens_param
    assert 'name="max_tokens_param"' not in ok_card

    harness_card = _card(html, "harness-old_legacy")
    assert 'id="harness-old_legacy-f-max_concurrency"' in harness_card
    assert 'id="harness-old_legacy-f-fallback_on_quota"' in harness_card
    # 旧格式渠道卡片不显示来源标签
    assert "src-tag" not in harness_card


def test_save_advanced_fields_gating_and_openai_compat_include_usage(example_config: Path):
    _append(example_config, """
[models.adv_save]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "ADV_SAVE_KEY"

[models.adv_save.options]
stream = true
include_usage = true
""")
    client = _client_for(example_config)
    before = example_config.read_bytes()

    # 不带 advanced_present 的旧表单：高级字段一个都不改
    res = _post(client, "/settings/models/adv_save", model="m2", base_url="https://relay.example/v1",
                stream="1", max_output="1")
    assert res.status_code == 303
    profile = load_config(example_config).profile("adv_save")
    assert profile.model == "m2" and profile.options["stream"] is True and profile.max_output == 16_000

    # 带 advanced_present=1：stream 未勾选 → 写 false；include_usage 始终渲染并保持 true
    values = _api_advanced(stream=None, include_usage="1", max_output="32000",
                           vision="1", supports_effort="1")
    values = {key: value for key, value in values.items() if value is not None}
    res = _post(client, "/settings/models/adv_save", model="m2",
                base_url="https://relay.example/v1", **values)
    assert res.status_code == 303
    profile = load_config(example_config).profile("adv_save")
    assert profile.options["stream"] is False
    assert profile.options["include_usage"] is True
    assert profile.max_output == 32_000 and profile.vision is True and profile.supports_effort is True

    # include_usage 不提交（未勾选）时写 false；stream 关闭时仍可单独保存
    res = _post(client, "/settings/models/adv_save", model="m2",
                base_url="https://relay.example/v1",
                **{k: v for k, v in values.items() if k != "include_usage"})
    assert res.status_code == 303
    assert load_config(example_config).profile("adv_save").options["include_usage"] is False


def test_advanced_numeric_error_alias_noop_and_non_openai_ignored(example_config: Path):
    _append(example_config, """
[models.adv_bad]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "ADV_BAD_KEY"

[models.alias_anth]
adapter = "anthropic"
model = "m"
structured = "json_object"
""")
    client = _client_for(example_config)
    before = example_config.read_bytes()
    res = _post(client, "/settings/models/adv_bad", model="m", base_url="https://relay.example/v1",
                **_api_advanced(max_output="abc"))
    assert res.status_code == 303
    assert "max_output" in client.get(res.headers["location"]).text
    assert example_config.read_bytes() == before

    # 非 openai_compat 提交的 max_tokens_param 被忽略，不写盘也不报错
    before = example_config.read_bytes()
    res = _post(client, "/settings/models/alias_anth", model="m", base_url="",
                advanced_present="1", structured="json_object", max_tokens_param="max_completion_tokens")
    assert res.status_code == 303
    assert example_config.read_bytes() == before  # 别名未改动 → TOML 完全不变

    # 超过 20 个字段的表单不再 400
    many = {f"extra{i}": "x" for i in range(25)}
    res = _post(client, "/settings/models/adv_bad", model="m",
                base_url="https://relay.example/v1", **_api_advanced(**many))
    assert res.status_code == 303


def test_claude_code_and_codex_structured_editable_and_acp_readonly(example_config: Path):
    _append(example_config, """
[harnesses.cc_edit]
harness = "claude-code"
model = "opus"

[harnesses.codex_edit]
harness = "codex"
model = "gpt"

[harnesses.acp_edit]
harness = "deepseek-harness"
model = "deepseek-flash"
""")
    client = _client_for(example_config)
    page = client.get("/settings").text
    assert 'name="structured"' in _card(page, "harness-cc_edit")
    assert 'name="structured"' in _card(page, "harness-codex_edit")
    acp_card = _card(page, "harness-acp_edit")
    assert 'name="structured"' not in acp_card and "只读" in acp_card

    res = _post(client, "/settings/harnesses/cc_edit", model="opus", fallback="", session_mode="persistent",
                advanced_present="1", structured="prompt", vision="1", supports_effort="1",
                max_output="64000", max_context="1000000", timeout_s="600")
    assert res.status_code == 303
    channel = load_config(example_config).channel("cc_edit")
    assert channel.structured == "prompt" and channel.vision is True and channel.max_output == 64_000

    before = example_config.read_bytes()
    res = _post(client, "/settings/harnesses/acp_edit", model="deepseek-flash", fallback="",
                session_mode="persistent", advanced_present="1", structured="native",
                max_output="16000", max_context="128000", timeout_s="600",
                fallback_on_quota="1", max_concurrency="2")
    assert res.status_code == 303
    assert example_config.read_bytes() == before  # ACP 的 structured 不可写，其余同值


def test_advanced_fallback_self_and_cycle_rejected_without_write(example_config: Path):
    _append(example_config, """
[models.fb_a]
adapter = "openai_compat"
model = "m"
base_url = "https://a.example/v1"
api_key_env = "FB_A_KEY"

[models.fb_b]
adapter = "openai_compat"
model = "m"
base_url = "https://b.example/v1"
api_key_env = "FB_B_KEY"

[models.fb_b.options]
fallback = "fb_a"
""")
    client = _client_for(example_config)
    before = example_config.read_bytes()
    res = _post(client, "/settings/models/fb_a", model="m", base_url="https://a.example/v1",
                **_api_advanced(fallback="fb_a"))
    assert res.status_code == 303
    assert "不能指向自己" in client.get(res.headers["location"]).text
    assert example_config.read_bytes() == before

    res = _post(client, "/settings/models/fb_a", model="m", base_url="https://a.example/v1",
                **_api_advanced(fallback="fb_b"))
    assert res.status_code == 303
    assert "成环" in client.get(res.headers["location"]).text
    assert example_config.read_bytes() == before


def test_add_api_preset_uses_presence_fields_so_canceled_capabilities_override(
    example_config: Path,
):
    """U-3 评审：区分明确取消、无 JS 未操作、旧客户端显式值与新表单勾选四种提交组合。"""
    client = _client_for(example_config)
    page = client.get("/settings").text
    # presence 隐藏域默认 disabled，由 JS 在预设联动或用户勾选框后启用
    assert 'name="vision_present" value="1" disabled' in page
    assert 'name="audio_present" value="1" disabled' in page
    app_js = Path(settings_page.__file__).parent / "static" / "app.js"
    js = app_js.read_text(encoding="utf-8")
    assert "enablePresetPresence" in js and "data-preset-presence" in js

    # 1) 新表单明确取消勾选：presence 提交且没有勾选值 → 覆盖 gemini_official 预设默认 true
    res = _post(
        client, "/settings/models/add",
        preset="gemini_official", name="gem_canceled", vision_present="1", audio_present="1",
    )
    assert res.status_code == 303
    profile = load_config(example_config).profile("gem_canceled")
    assert profile.vision is False and profile.audio is False

    # 2) 无 JS 表单：presence 隐藏域 disabled 不随表单提交，能力复选框未操作 → 沿用预设 true/true
    res = _post(client, "/settings/models/add", preset="gemini_official", name="gem_default")
    assert res.status_code == 303
    profile = load_config(example_config).profile("gem_default")
    assert profile.vision is True and profile.audio is True

    # 3) 旧客户端：没有 presence，但显式提交 vision=1/audio=1 → 显式值优先
    res = _post(
        client, "/settings/models/add",
        preset="gemini_official", name="gem_legacy_checked", vision="1", audio="1",
    )
    assert res.status_code == 303
    profile = load_config(example_config).profile("gem_legacy_checked")
    assert profile.vision is True and profile.audio is True

    # 4) 新表单勾选：presence 提交且 vision=1/audio=1 → true/true
    res = _post(
        client, "/settings/models/add",
        preset="gemini_official", name="gem_checked",
        vision_present="1", audio_present="1", vision="1", audio="1",
    )
    assert res.status_code == 303
    profile = load_config(example_config).profile("gem_checked")
    assert profile.vision is True and profile.audio is True


def test_legacy_harness_advanced_save_writes_original_models_table(example_config: Path):
    """U-5 评审阻断：旧 [models.x] adapter='harness' 保存高级字段不得新建遮蔽的 [harnesses.x]。"""
    _append(example_config, """
[models.old_agy]
adapter = "harness"
model = "gemini-4-neon"
vision = false
audio = false
structured = "prompt"
supports_effort = false
max_output = 16000

[models.old_agy.options]
harness = "antigravity"
max_concurrency = 2
cleanup_conversation = false
""")
    cfg = load_config(example_config)
    assert cfg.channel("old_agy").harness_kind == "antigravity"
    client = _client_for(example_config)
    res = _post(
        client, "/settings/harnesses/old_agy",
        model="gemini-4-neon", fallback="", session_mode="persistent",
        audio_present="1", workspace_access_present="1",
        advanced_present="1",
        vision="0", supports_effort="0", max_output="32000", max_context="128000",
        timeout_s="600", fallback_on_quota="1", max_concurrency="3",
    )
    assert res.status_code == 303
    text = example_config.read_text(encoding="utf-8")
    assert "[harnesses.old_agy]" not in text
    reloaded = load_config(example_config)
    channel = reloaded.channel("old_agy")
    assert channel.harness_kind == "antigravity" and channel.model == "gemini-4-neon"
    assert channel.max_output == 32_000 and channel.max_concurrency == 3
    # 仍留在旧 [models.old_agy] 表
    assert "old_agy" in reloaded.legacy_harness_models


def test_same_name_new_and_legacy_harness_writes_effective_new_table(example_config: Path):
    """U-5：新旧同名并存时写生效的新表，旧 [models.x] 原文保留且不登记为 legacy。"""
    import tomllib

    _append(example_config, """
[models.same_h]
adapter = "harness"
model = "m-old"
max_output = 16000

[models.same_h.options]
harness = "antigravity"
max_concurrency = 2

[harnesses.same_h]
harness = "codex"
model = "m-new"
max_output = 20000
""")
    cfg = load_config(example_config)
    assert "same_h" not in cfg.legacy_harness_models
    effective = cfg.channel("same_h")
    assert effective.model == "m-new" and effective.max_output == 20_000

    updated = config_edit.set_harness_channel(
        cfg, "same_h", model="m-new", advanced_values={"max_output": "32000"},
    )
    assert updated.channel("same_h").max_output == 32_000
    raw = tomllib.loads(example_config.read_text(encoding="utf-8"))
    assert raw["models"]["same_h"]["max_output"] == 16_000  # 被遮蔽旧表原文保留
    assert raw["harnesses"]["same_h"]["max_output"] == 32_000
    reloaded = load_config(example_config)
    assert "same_h" not in reloaded.legacy_harness_models
    assert reloaded.channel("same_h").max_output == 32_000


def test_probe_discards_result_when_key_rotates_mid_request(
    example_config: Path, monkeypatch
):
    """C-9 评审阻断：请求期间密钥变化，不能把旧请求结果写到新密钥指纹下。"""
    import os

    _append(example_config, """
[models.rotate_key]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "ROTATE_PROBE_KEY"
""")
    monkeypatch.setenv("ROTATE_PROBE_KEY", "old-secret-key")
    client = _client_for(example_config)

    def rotating_ping(target):
        os.environ["ROTATE_PROBE_KEY"] = "new-secret-key"
        return False, "401 旧密钥 old-secret-key 被拒绝", None

    monkeypatch.setattr(settings_page, "ping_detailed", rotating_ping)
    resp = _post_json(client, "/settings/models/rotate_key/test").json()
    # 本次结果被丢弃：没有新记录，状态也不会按旧请求写成连接失败
    cfg = load_config(example_config)
    record, stale = probe_cache.read(cfg, "rotate_key")
    assert record is None and stale is False
    assert resp["status"]["label"] != "连接失败"
    cache = probe_cache.cache_path(cfg.data_dir)
    assert not cache.exists() or "old-secret-key" not in cache.read_text(encoding="utf-8")


def test_probe_snapshot_binds_key_and_redacts_ping_and_capability_responses(
    example_config: Path, monkeypatch
):
    """C-9：快照密钥用于适配器，响应/缓存/修复提示统一脱敏，覆盖 A→B→A 回放。"""
    import json
    import os

    from lecture_analyzer.llm.error_hints import Issue

    _append(example_config, """
[models.sec_probe]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "SEC_PROBE_KEY"
vision = true
structured = "json_schema"
""")
    monkeypatch.setenv("SEC_PROBE_KEY", "secret-A")
    client = _client_for(example_config)

    def fake_ping(target):
        assert target.api_key() == "secret-A"  # 快照副本固定请求密钥
        os.environ["SEC_PROBE_KEY"] = "secret-B"
        assert target.api_key() == "secret-A"
        os.environ["SEC_PROBE_KEY"] = "secret-A"  # A→B→A
        return False, "401 token secret-A rejected", None

    monkeypatch.setattr(settings_page, "ping_detailed", fake_ping)
    ping_resp = _post_json(client, "/settings/models/sec_probe/test").json()
    assert ping_resp["discarded"] is False and ping_resp["status"]["label"] == "连接失败"
    assert "secret-A" not in json.dumps(ping_resp, ensure_ascii=False)
    cfg = load_config(example_config)
    cache = probe_cache.cache_path(cfg.data_dir)
    assert "secret-A" not in cache.read_text(encoding="utf-8")
    assert probe_cache.read(cfg, "sec_probe")[1] is False

    def fake_caps(target):
        assert target.api_key() == "secret-A"
        os.environ["SEC_PROBE_KEY"] = "secret-B"
        os.environ["SEC_PROBE_KEY"] = "secret-A"
        return [CapabilityResult(
            "structured", "结构化输出", "failed", "401 secret-A",
            effective_mode="json_schema",
            fix=Issue(level="hint", code="cap.fix", target="sec_probe", message="修复 secret-A"),
        )]

    monkeypatch.setattr(settings_page, "check_capabilities", fake_caps)
    caps_resp = _post_json(client, "/settings/models/sec_probe/capabilities").json()
    serialized = json.dumps(caps_resp, ensure_ascii=False)
    assert caps_resp["ok"] is True and "secret-A" not in serialized
    assert "secret-A" not in str(caps_resp["fix"])
    assert "secret-A" not in cache.read_text(encoding="utf-8")


def test_probe_write_rechecks_expected_fingerprint_after_request_ping_and_caps(
    example_config: Path, monkeypatch
):
    """C-9：请求返回后、实际写入前换密钥，锁内预期指纹核对失败并丢弃。"""
    import os

    _append(example_config, """
[models.prewrite]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "PREWRITE_KEY"
vision = true
structured = "json_schema"
""")
    monkeypatch.setenv("PREWRITE_KEY", "pre-A")
    client = _client_for(example_config)
    monkeypatch.setattr(settings_page, "ping_detailed", lambda target: (True, "ok pre-A", None))

    real_write_ping = probe_cache.write_ping

    def rotating_write_ping(*args, **kwargs):
        os.environ["PREWRITE_KEY"] = "pre-B"
        return real_write_ping(*args, **kwargs)

    monkeypatch.setattr(probe_cache, "write_ping", rotating_write_ping)
    ping_resp = _post_json(client, "/settings/models/prewrite/test").json()
    assert ping_resp["discarded"] is True and "配置已改变" in ping_resp["message"]
    assert "pre-A" not in str(ping_resp)
    cfg = load_config(example_config)
    assert probe_cache.read(cfg, "prewrite") == (None, False)

    monkeypatch.setenv("PREWRITE_KEY", "pre-A")
    monkeypatch.setattr(probe_cache, "write_ping", real_write_ping)
    monkeypatch.setattr(
        settings_page, "check_capabilities",
        lambda target: [CapabilityResult("structured", "结构化输出", "ok", "支持")],
    )
    real_write_caps = probe_cache.write_capabilities

    def rotating_write_caps(*args, **kwargs):
        os.environ["PREWRITE_KEY"] = "pre-B"
        return real_write_caps(*args, **kwargs)

    monkeypatch.setattr(probe_cache, "write_capabilities", rotating_write_caps)
    caps_resp = _post_json(client, "/settings/models/prewrite/capabilities").json()
    assert caps_resp["discarded"] is True and "配置已改变" in caps_resp["message"]
    assert caps_resp["results"] == []
    assert "pre-A" not in str(caps_resp)


def test_probe_discards_when_config_replaced_during_request_and_preserves_newer_record(
    example_config: Path, monkeypatch
):
    """U-4：m1 请求返回时配置已切到 m2 且已有 m2 记录，不能覆盖 m2。"""
    from lecture_analyzer.web.app import set_app_cfg

    _append(example_config, """
[models.race_cfg]
adapter = "openai_compat"
model = "race-m1"
base_url = "https://relay.example/v1"
api_key_env = "RACE_CFG_KEY"
""")
    monkeypatch.setenv("RACE_CFG_KEY", "race-secret")
    client = _client_for(example_config)

    def ping_then_replace(target):
        assert target.model == "race-m1"
        text = example_config.read_text(encoding="utf-8").replace("race-m1", "race-m2")
        example_config.write_text(text, encoding="utf-8")
        cfg2 = load_config(example_config)
        set_app_cfg(client.app, cfg2)
        probe_cache.write_ping(cfg2, cfg2.profile("race_cfg"), True, "m2 ok")
        return False, "老请求 m1 失败 race-secret", None

    monkeypatch.setattr(settings_page, "ping_detailed", ping_then_replace)
    resp = _post_json(client, "/settings/models/race_cfg/test").json()
    assert resp["discarded"] is True
    assert "配置已改变" in resp["message"]
    assert "race-secret" not in str(resp)
    assert resp["status"]["label"] == "连接通过"  # 当前 m2 记录状态
    cfg2 = load_config(example_config)
    record, stale = probe_cache.read(cfg2, cfg2.profile("race_cfg"))
    assert record is not None and stale is False
    assert record["ping"]["detail"] == "m2 ok"


def test_probe_discards_when_target_deleted_during_request(
    example_config: Path, monkeypatch
):
    """U-4：请求期间目标被删除，丢弃结果并显示配置已改。"""
    from lecture_analyzer.web.app import set_app_cfg

    block = """
[models.deleted_probe]
adapter = "openai_compat"
model = "del-m1"
base_url = "https://relay.example/v1"
api_key_env = "DEL_PROBE_KEY"
"""
    _append(example_config, block)
    monkeypatch.setenv("DEL_PROBE_KEY", "del-secret")
    client = _client_for(example_config)

    def ping_then_delete(target):
        text = example_config.read_text(encoding="utf-8").replace(block, "")
        example_config.write_text(text, encoding="utf-8")
        set_app_cfg(client.app, load_config(example_config))
        return True, "del-secret old success", None

    monkeypatch.setattr(settings_page, "ping_detailed", ping_then_delete)
    resp = _post_json(client, "/settings/models/deleted_probe/test").json()
    assert resp["discarded"] is True and "配置已改变" in resp["message"]
    assert "del-secret" not in str(resp)
    assert resp["status"]["label"] == "已过期：配置已改，请重新测试"


def _run_snapshot_hot_reload_case(
    example_config: Path, monkeypatch, profile_name: str, route: str, vision: bool
) -> None:
    env_path = example_config.parent / ".env"
    key_env = f"{profile_name.upper()}_KEY"
    addr_env = f"{profile_name.upper()}_ADDR"
    env_path.write_text(
        f"{key_env}=key-A\n{addr_env}=https://a.example/v1\n", encoding="utf-8"
    )
    _append(example_config, f"""
[models.{profile_name}]
adapter = "openai_compat"
model = "m"
base_url_env = "{addr_env}"
api_key_env = "{key_env}"
vision = {str(vision).lower()}
structured = "prompt"
""")
    client = _client_for(example_config)
    from lecture_analyzer.llm.base import ModelProfile
    from lecture_analyzer.web.app import sync_cfg_from_disk

    original_api_key = ModelProfile.api_key
    fired = {"value": False}

    def api_key_then_reload(self):
        value = original_api_key(self)
        if (
            not fired["value"]
            and self.name == profile_name
            and not getattr(self, "_probe_api_key_overridden", False)
        ):
            fired["value"] = True
            env_path.write_text(
                f"{key_env}=key-B\n{addr_env}=https://b.example/v1\n", encoding="utf-8"
            )
            sync_cfg_from_disk(client.app)  # 真实 .env 热重载插入在密钥读取之后
        return value

    monkeypatch.setattr(ModelProfile, "api_key", api_key_then_reload)
    captured: list[dict] = []

    def fake_openai(**kwargs):
        captured.append(kwargs)
        raise RuntimeError("离线停在客户端构造处")

    monkeypatch.setattr("lecture_analyzer.llm.openai_compat.openai.OpenAI", fake_openai)
    resp = _post_json(client, route).json()
    assert fired["value"] is True
    assert captured, resp
    kwargs = captured[0]
    pair = (kwargs.get("api_key"), str(kwargs.get("base_url") or "").rstrip("/"))
    # 绝不允许 A 密钥 + B 地址或 B 密钥 + A 地址的混合配置进入客户端
    assert pair in {
        ("key-A", "https://a.example/v1"),
        ("key-B", "https://b.example/v1"),
    }, pair


def test_snapshot_hot_reload_between_key_and_address_ping(
    example_config: Path, monkeypatch
):
    """C-9：读密钥后插入真实 .env 热重载，ping 快照也必须是完整 A 或完整 B。"""
    _run_snapshot_hot_reload_case(
        example_config, monkeypatch, "snap_hot_ping", "/settings/models/snap_hot_ping/test", False,
    )


def test_snapshot_hot_reload_between_key_and_address_capabilities(
    example_config: Path, monkeypatch
):
    """C-9：读密钥后插入真实 .env 热重载，capabilities 快照也必须是完整 A 或完整 B。"""
    _run_snapshot_hot_reload_case(
        example_config, monkeypatch, "snap_hot_caps",
        "/settings/models/snap_hot_caps/capabilities", True,
    )


def _run_snapshot_lock_wait_reload_case(
    example_config: Path, monkeypatch, profile_name: str, route: str, vision: bool
) -> None:
    """探测等待 _ENV_LOCK 时，另一线程在锁内完成 TOML 地址与 .env 密钥 A→B 热重载。"""
    import threading
    import time

    from lecture_analyzer import config as config_module
    from lecture_analyzer.llm import probe_cache as probe_cache_module
    from lecture_analyzer.web.app import sync_cfg_from_disk

    env_path = example_config.parent / ".env"
    key_env = f"{profile_name.upper()}_KEY"
    url_a = f"https://{profile_name}-a.example/v1"
    url_b = f"https://{profile_name}-b.example/v1"
    env_path.write_text(f"{key_env}=key-A\n", encoding="utf-8")
    _append(example_config, f"""
[models.{profile_name}]
adapter = "openai_compat"
model = "m"
base_url = "{url_a}"
api_key_env = "{key_env}"
vision = {str(vision).lower()}
structured = "prompt"
""")
    client = _client_for(example_config)
    captured: list[dict] = []

    def fake_openai(**kwargs):
        captured.append(kwargs)
        raise RuntimeError("离线停在客户端构造处")

    monkeypatch.setattr("lecture_analyzer.llm.openai_compat.openai.OpenAI", fake_openai)

    lock_held = threading.Event()
    probe_about_to_snapshot = threading.Event()
    reload_error: list[BaseException] = []

    def reloader() -> None:
        try:
            with config_module._ENV_LOCK:
                lock_held.set()
                assert probe_about_to_snapshot.wait(5)
                time.sleep(0.15)  # 让探测线程在 _ENV_LOCK 上等待
                text = example_config.read_text(encoding="utf-8")
                example_config.write_text(text.replace(url_a, url_b), encoding="utf-8")
                env_path.write_text(f"{key_env}=key-B\n", encoding="utf-8")
                sync_cfg_from_disk(client.app)
        except BaseException as exc:  # noqa: BLE001
            reload_error.append(exc)

    def probe_worker() -> None:
        try:
            _post_json(client, route)
        except BaseException as exc:  # noqa: BLE001
            reload_error.append(exc)

    original_snapshot = probe_cache_module.snapshot

    def hooked_snapshot(cfg, target, **kwargs):
        probe_about_to_snapshot.set()
        return original_snapshot(cfg, target, **kwargs)

    monkeypatch.setattr(probe_cache_module, "snapshot", hooked_snapshot)
    reload_thread = threading.Thread(target=reloader)
    reload_thread.start()
    assert lock_held.wait(5)
    probe_thread = threading.Thread(target=probe_worker)
    probe_thread.start()
    assert probe_about_to_snapshot.wait(5)
    time.sleep(0.15)
    assert probe_thread.is_alive()  # 探测正在等待配置锁释放
    reload_thread.join(10)
    probe_thread.join(10)
    assert not reload_thread.is_alive() and not probe_thread.is_alive()
    assert not reload_error, reload_error
    assert captured, "探测应当走到客户端构造处"
    pair = (captured[0].get("api_key"), str(captured[0].get("base_url") or "").rstrip("/"))
    assert pair == ("key-B", url_b), pair


def test_snapshot_waiting_for_lock_sees_full_b_reload_ping(
    example_config: Path, monkeypatch
):
    """C-9：探测等待 _ENV_LOCK 期间另一线程完成 TOML 地址 + .env 密钥热重载，ping 只能用完整 B。"""
    _run_snapshot_lock_wait_reload_case(
        example_config, monkeypatch, "lock_wait_ping",
        "/settings/models/lock_wait_ping/test", False,
    )


def test_snapshot_waiting_for_lock_sees_full_b_reload_capabilities(
    example_config: Path, monkeypatch
):
    """C-9：探测等待 _ENV_LOCK 期间另一线程完成 TOML 地址 + .env 密钥热重载，capabilities 只能用完整 B。"""
    _run_snapshot_lock_wait_reload_case(
        example_config, monkeypatch, "lock_wait_caps",
        "/settings/models/lock_wait_caps/capabilities", True,
    )


def test_external_env_edit_to_dotenv_empty_blocks_default_openai(
    example_config: Path, monkeypatch
):
    """C-9/D-1：外部把 .env 地址从未设置改为显式清空且不调用 load_env_file，两个入口都不得走官方地址。"""
    from lecture_analyzer import config as config_module

    profile = "ext_empty_guard"
    addr_env = "EXT_EMPTY_GUARD_ADDR"
    key_env = "EXT_EMPTY_GUARD_KEY"
    monkeypatch.delenv(addr_env, raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    env_path = example_config.parent / ".env"
    env_path.write_text(f"{key_env}=sk-third-party\n", encoding="utf-8")
    _append(example_config, f"""
[models.{profile}]
adapter = "openai_compat"
model = "m"
base_url = "https://old-relay.example/v1"
base_url_env = "{addr_env}"
api_key_env = "{key_env}"
vision = true
structured = "prompt"
""")
    client = _client_for(example_config)
    constructed: list[dict] = []

    def fake_openai(**kwargs):
        constructed.append(kwargs)
        return object()

    monkeypatch.setattr("lecture_analyzer.llm.openai_compat.openai.OpenAI", fake_openai)
    revision_before = config_module.env_revision()
    # 外部编辑 .env：地址变量从未出现变为显式空项；不调用 load_env_file，修订号不变
    env_path.write_text(f"{key_env}=sk-third-party\n{addr_env}=\n", encoding="utf-8")
    assert config_module.env_revision() == revision_before

    ping_payload = _post_json(client, f"/settings/models/{profile}/test").json()
    assert constructed == []
    assert "未填写接口地址" in ping_payload["detail"]
    assert "未填写接口地址" not in ping_payload["message"]
    caps_payload = _post_json(client, f"/settings/models/{profile}/capabilities").json()
    assert constructed == []
    vision_result = next(item for item in caps_payload["results"] if item["key"] == "vision")
    assert "未填写接口地址" in vision_result["detail"]


def test_snapshot_missing_config_does_not_fallback_to_other_library(
    example_config: Path, monkeypatch
):
    """C-9：当前书库 config.toml 消失时，快照严格绑定原路径，不得回退到其他书库并混用密钥。"""
    profile = "leak_moved"
    key_env = "MOVED_LIB_KEY"
    env_path = example_config.parent / ".env"
    env_path.write_text(f"{key_env}=key-A\n", encoding="utf-8")
    _append(example_config, f"""
[models.{profile}]
adapter = "openai_compat"
model = "m"
base_url = "https://a.example/v1"
api_key_env = "{key_env}"
vision = true
structured = "prompt"
""")
    client = _client_for(example_config)
    # 另一个可发现的同名书库 B：同名档案、同名密钥变量
    lib_b = example_config.parent / "lib_b"
    lib_b.mkdir()
    b_config = lib_b / "config.toml"
    b_config.write_text(f"""
[paths]
data_dir = "data"

[models.{profile}]
adapter = "openai_compat"
model = "m"
base_url = "https://b.example/v1"
api_key_env = "{key_env}"
vision = true
structured = "prompt"
""", encoding="utf-8")
    (lib_b / ".env").write_text(f"{key_env}=key-B\n", encoding="utf-8")
    monkeypatch.setenv("LEC_CONFIG", str(b_config))

    constructed: list[dict] = []

    def fake_openai(**kwargs):
        constructed.append(kwargs)
        return object()

    monkeypatch.setattr("lecture_analyzer.llm.openai_compat.openai.OpenAI", fake_openai)
    example_config.unlink()  # 书库 A 的配置文件被移走，.env 仍在

    ping_path = f"/settings/models/{profile}/test"
    caps_path = f"/settings/models/{profile}/capabilities"
    ping_payload = _post_json(client, ping_path).json()
    assert constructed == []
    assert ping_payload["discarded"] is True
    assert "当前配置文件不可读，已取消" in ping_payload["message"]
    caps_payload = _post_json(client, caps_path).json()
    assert constructed == []
    assert caps_payload["discarded"] is True
    assert "当前配置文件不可读，已取消" in caps_payload["message"]

    # 普通 load_config() 的查找回退行为保持不变
    fallback = load_config(example_config)
    assert fallback.profile(profile).base_url == "https://b.example/v1"


def test_stale_toml_base_url_does_not_allow_sdk_official_env(
    example_config: Path, monkeypatch
):
    """C-9/D-1：旧 TOML 中转地址被 .env 清空后，全局 OPENAI_BASE_URL 指官方仍须拦截第三方密钥。"""
    profile = "stale_toml_guard"
    addr_env = "STALE_TOML_ADDR"
    key_env = "STALE_TOML_KEY"
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv(key_env, "sk-third-party")
    monkeypatch.delenv(addr_env, raising=False)
    (example_config.parent / ".env").write_text(
        f"{addr_env}=\n{key_env}=sk-third-party\n", encoding="utf-8"
    )
    _append(example_config, f"""
[models.{profile}]
adapter = "openai_compat"
model = "m"
base_url = "https://old-relay.example/v1"
base_url_env = "{addr_env}"
api_key_env = "{key_env}"
vision = true
structured = "prompt"
""")
    cfg = load_config(example_config)
    profile_obj = cfg.profile(profile)
    assert profile_obj.missing_base_url is True

    constructed: list[dict] = []

    def fake_openai(**kwargs):
        constructed.append(kwargs)
        return object()

    monkeypatch.setattr("lecture_analyzer.llm.openai_compat.openai.OpenAI", fake_openai)
    client = _client_for(example_config)
    ping_payload = _post_json(client, f"/settings/models/{profile}/test").json()
    assert constructed == []
    assert "未填写接口地址" in ping_payload["detail"]
    assert "未填写接口地址" not in ping_payload["message"]
    caps_payload = _post_json(client, f"/settings/models/{profile}/capabilities").json()
    assert constructed == []
    vision_result = next(item for item in caps_payload["results"] if item["key"] == "vision")
    assert "未填写接口地址" in vision_result["detail"]


def test_snapshot_missing_base_url_guard_blocks_before_client_construction(
    example_config: Path, monkeypatch
):
    """C-9/D-1：旧中转地址 + base_url_env 显式清空 + 第三方密钥，补齐默认地址前先冻结缺地址判定。"""
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("RELAY_OLD_ADDR", raising=False)
    monkeypatch.setenv("THIRD_PARTY_KEY", "sk-third-party")
    (example_config.parent / ".env").write_text(
        "RELAY_OLD_ADDR=\nTHIRD_PARTY_KEY=sk-third-party\n", encoding="utf-8"
    )
    _append(example_config, """
[models.legacy_missing_base]
adapter = "openai_compat"
model = "m"
base_url = "https://old-relay.example/v1"
base_url_env = "RELAY_OLD_ADDR"
api_key_env = "THIRD_PARTY_KEY"
vision = true
structured = "prompt"

[models.official_key_ok]
adapter = "openai_compat"
model = "m"
api_key_env = "OPENAI_API_KEY"
structured = "prompt"

[models.explicit_official]
adapter = "openai_compat"
model = "m"
base_url = "https://api.openai.com/v1"
api_key_env = "THIRD_PARTY_KEY"
structured = "prompt"
""")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-official")
    cfg = load_config(example_config)
    legacy = cfg.profile("legacy_missing_base")
    assert legacy.request_url() == "" and legacy.missing_base_url is True
    snap_legacy = probe_cache.snapshot(cfg, legacy)
    assert snap_legacy.request_url == ""
    assert snap_legacy.request_target.missing_base_url is True

    constructed: list[dict] = []

    def fake_openai(**kwargs):
        constructed.append(kwargs)
        return object()

    monkeypatch.setattr("lecture_analyzer.llm.openai_compat.openai.OpenAI", fake_openai)
    client = _client_for(example_config)
    ping_payload = _post_json(client, "/settings/models/legacy_missing_base/test").json()
    assert constructed == []
    assert "未填写接口地址" in ping_payload["detail"]
    assert "未填写接口地址" not in ping_payload["message"]
    caps_payload = _post_json(
        client, "/settings/models/legacy_missing_base/capabilities"
    ).json()
    assert constructed == []
    vision_result = next(item for item in caps_payload["results"] if item["key"] == "vision")
    assert "未填写接口地址" in vision_result["detail"]

    # 正常「OPENAI_API_KEY + 无地址」走官方默认地址，行为保持
    official = cfg.profile("official_key_ok")
    assert official.missing_base_url is False
    snap_official = probe_cache.snapshot(cfg, official)
    assert snap_official.request_url == "https://api.openai.com/v1/"
    assert snap_official.request_target.missing_base_url is False

    # 用户显式填写官方地址，行为保持
    explicit = cfg.profile("explicit_official")
    assert explicit.missing_base_url is False
    snap_explicit = probe_cache.snapshot(cfg, explicit)
    assert snap_explicit.request_url == "https://api.openai.com/v1"
    assert snap_explicit.request_target.missing_base_url is False

    from lecture_analyzer.llm.probe import _probe_profile
    from lecture_analyzer.llm.openai_compat import OpenAICompatProvider

    OpenAICompatProvider(_probe_profile(snap_official.request_target))
    OpenAICompatProvider(_probe_profile(snap_explicit.request_target))
    assert [str(item["base_url"]).rstrip("/") for item in constructed] == [
        "https://api.openai.com/v1", "https://api.openai.com/v1",
    ]


def test_actual_probe_truncation_redacts_long_short_and_boundary_secrets(
    example_config: Path, monkeypatch
):
    """C-9：实际 ping/check_capabilities 内先按快照密钥脱敏再截断（含短密钥与边界）。"""
    import os
    from types import SimpleNamespace

    from lecture_analyzer.llm import probe as probe_module
    from lecture_analyzer.llm.base import ImagePart, Usage

    long_secret = "ZZ-" + ("leakchunk0123456789abcdefghijklmnopqrstuvwxyz" * 4) + "-ENDZZ"
    assert len(long_secret) > 153
    fragments = (long_secret[:24], long_secret[80:104], long_secret[-24:])
    for name, vision in (("leak_exc", False), ("leak_ping", False),
                         ("leak_vision", True), ("leak_short", False)):
        _append(example_config, f"""
[models.{name}]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "{name.upper()}_KEY"
vision = {str(vision).lower()}
structured = "prompt"
""")

    class LeakProvider:
        def __init__(self, *, exc=None, reply="", vision_reply=""):
            self.exc = exc
            self.reply = reply
            self.vision_reply = vision_reply

        def generate_text(self, parts, **_kwargs):
            if self.exc is not None:
                raise self.exc
            for part in parts:
                if isinstance(part, ImagePart):
                    return SimpleNamespace(text=self.vision_reply, usage=Usage(1, 1))
            return SimpleNamespace(text=self.reply, usage=Usage(1, 1))

    client = _client_for(example_config)

    def run_and_check(profile: str, url: str, secret: str, fake_provider):
        monkeypatch.setenv(f"{profile.upper()}_KEY", secret)
        monkeypatch.setattr(probe_module, "create_provider", lambda target: fake_provider)
        json_resp = _post_json(client, url)
        json_text = json_resp.text
        flash_resp = _post(client, url)
        assert flash_resp.status_code == 303
        flash_message = client.app.state.flash["message"] if client.app.state.flash else ""
        page = client.get(flash_resp.headers["location"]).text
        cfg = load_config(example_config)
        cache = probe_cache.cache_path(cfg.data_dir)
        cache_text = cache.read_text(encoding="utf-8") if cache.exists() else ""
        for text in (json_text, flash_message, page, cache_text):
            if secret is long_secret:
                assert secret not in text
                for fragment in fragments:
                    assert fragment not in text, (fragment, text[:200])
            else:
                assert secret not in text, (secret, text[:200])

    # 1) 异常信息回显长密钥，short_error 的 200 字符边界落在密钥中
    monkeypatch.setenv("LEAK_EXC_KEY", long_secret)
    exc = RuntimeError("x" * 120 + long_secret + " tail")
    run_and_check("leak_exc", "/settings/models/leak_exc/test", long_secret,
                  LeakProvider(exc=exc))

    # 2) ping 回复回显长密钥，100 字符摘要边界落在密钥中
    monkeypatch.setenv("LEAK_PING_KEY", long_secret)
    run_and_check("leak_ping", "/settings/models/leak_ping/test", long_secret,
                  LeakProvider(reply="y" * 60 + long_secret + " tail"))

    # 3) 能力检测的看图回复回显长密钥，80 字符摘要边界落在密钥中
    monkeypatch.setenv("LEAK_VISION_KEY", long_secret)
    run_and_check("leak_vision", "/settings/models/leak_vision/capabilities", long_secret,
                  LeakProvider(vision_reply="z" * 40 + long_secret + " tail"))

    # 4) 3 字符短密钥也必须替换（doctor 的通用规则会跳过 <4）
    monkeypatch.setenv("LEAK_SHORT_KEY", "Z9x")
    run_and_check("leak_short", "/settings/models/leak_short/test", "Z9x",
                  LeakProvider(exc=RuntimeError("401 bad Z9x token")))


def test_capability_js_discarded_applies_status_clears_results(tmp_path: Path):
    """U-4：能力检测 JS 对 discarded=true 应用当前状态、清空旧结果并显示配置已改变。"""
    import json
    import shutil
    import subprocess
    import pytest

    if not shutil.which("node"):
        pytest.skip("node 不在 PATH")
    source = (Path(settings_page.__file__).parent / "static" / "app.js").read_text(encoding="utf-8")
    read_start = source.index("  async function readJsonResponse(")
    read_end = source.index("  // U-4：测试连接", read_start)
    read_fn = source[read_start:read_end]
    apply_start = source.index("  function applyStatus(card, status) {", read_start)
    apply_end = source.index("  // U-3/U-5：", apply_start)
    apply_fn = source[apply_start:apply_end]
    handler_start = source.index("  // 设置页：逐项检测模型声明的能力", apply_end)
    handler_end = source.index("  }, true);", handler_start) + len("  }, true);")
    handler = source[handler_start:handler_end]
    script = f"""
const state = {{
  statusText: "旧状态", statusClasses: [],
  chipText: "能力已验证", chipClass: "chip state-ok", chipTitle: "old",
  boxHidden: false, boxChildren: ["old-row"],
  buttonDisabled: false, buttonText: "检测能力",
}};
const chip = {{
  get textContent() {{ return state.chipText; }},
  set textContent(v) {{ state.chipText = v; }},
  get className() {{ return state.chipClass; }},
  set className(v) {{ state.chipClass = v; }},
  get title() {{ return state.chipTitle; }},
  set title(v) {{ state.chipTitle = v; }},
  removeAttribute() {{ state.chipTitle = ""; }},
}};
const box = {{
  get hidden() {{ return state.boxHidden; }},
  set hidden(v) {{ state.boxHidden = v; }},
  replaceChildren() {{ state.boxChildren = []; }},
  appendChild(el) {{ state.boxChildren.push(el); }},
}};
const status = {{
  get textContent() {{ return state.statusText; }},
  set textContent(v) {{ state.statusText = v; }},
  classList: {{
    add(c) {{ if (!state.statusClasses.includes(c)) state.statusClasses.push(c); }},
    remove() {{ state.statusClasses = state.statusClasses.filter(c => ![...arguments].includes(c)); }},
  }},
}};
const button = {{ textContent: "检测能力", dataset: {{ busy: "检测中…" }}, disabled: false }};
const csrf = {{ value: "token" }};
const card = {{ querySelector(sel) {{
  if (sel === "[data-status-chip]") return chip;
  if (sel === "[data-capability-box]") return box;
  if (sel === "[data-probe-status]") return status;
  return null;
}} }};
const form = {{
  action: "/settings/models/x/capabilities",
  closest(sel) {{ return sel === "[data-profile-card]" ? card : null; }},
  querySelector(sel) {{
    if (sel === "button") return button;
    if (sel === 'input[name="csrf"]') return csrf;
    return null;
  }},
}};
const event = {{
  target: {{ closest(sel) {{ return sel === "form[data-check-capabilities]" ? form : null; }} }},
  preventDefault() {{ state.prevented = true; }},
  stopPropagation() {{ state.stopped = true; }},
}};
let submitHandler = null;
const document = {{ addEventListener(type, cb) {{ if (type === "submit") submitHandler = cb; }} }};
const fetch = async function () {{
  return {{
    ok: true, status: 200,
    headers: {{ get: () => "application/json" }},
    json: async () => ({{
      ok: false, discarded: true, message: "「x」配置已改变，本次结果未保存", results: [],
      status: {{ label: "连接通过", cls: "state-ok", title: "已按当前记录计算" }},
    }}),
  }};
}};
{read_fn}
{apply_fn}
{handler}
(async () => {{
  if (!submitHandler) throw new Error("submit handler not registered");
  await submitHandler(event);
  console.log(JSON.stringify({{
    statusText: status.textContent, statusClasses: status.classList ? [] : [],
    chipText: chip.textContent, chipClass: chip.className, chipTitle: chip.title,
    boxHidden: box.hidden, boxChildren: box.children || state.boxChildren,
    buttonDisabled: button.disabled, buttonText: button.textContent,
  }}));
}})().catch((err) => {{ console.error(err); process.exit(1); }});
"""
    script_path = tmp_path / "check_discarded.js"
    script_path.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        ["node", str(script_path)], capture_output=True, text=True, encoding="utf-8", timeout=30
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["chipText"] == "连接通过" and "state-ok" in result["chipClass"]
    assert "配置已改变" in result["statusText"]
    assert result["boxHidden"] is True and result["boxChildren"] == []
    assert result["buttonDisabled"] is False and result["buttonText"] == "检测能力"


def _switch_library(path: Path, new_dir: str) -> None:
    import re

    text = path.read_text(encoding="utf-8")
    text = re.sub(r'(?m)^data_dir\s*=\s*"[^"]*"', f'data_dir = "{new_dir}"', text, count=1)
    path.write_text(text, encoding="utf-8")


def test_probe_discards_when_cache_root_changes_during_ping(
    example_config: Path, monkeypatch
):
    """C-9/U-4：书库 data_dir 切换后缓存根目录不同，ping 旧请求丢弃并显示当前书库状态。"""
    from lecture_analyzer.web.app import set_app_cfg

    _append(example_config, """
[models.switch_lib_ping]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "SWITCH_LIB_KEY"
""")
    monkeypatch.setenv("SWITCH_LIB_KEY", "switch-secret")
    client = _client_for(example_config)
    cfg_a = client.app.state.cfg

    def ping_then_switch(target):
        _switch_library(example_config, "data_b")
        cfg_b = load_config(example_config)
        set_app_cfg(client.app, cfg_b)
        probe_cache.write_ping(cfg_b, cfg_b.profile("switch_lib_ping"), True, "B cache ok")
        return False, "A cache failure switch-secret", None

    monkeypatch.setattr(settings_page, "ping_detailed", ping_then_switch)
    resp = _post_json(client, "/settings/models/switch_lib_ping/test").json()
    assert resp["discarded"] is True and "配置已改变" in resp["message"]
    assert resp["status"]["label"] == "连接通过"  # 当前书库 B 的记录
    assert probe_cache.read(cfg_a, cfg_a.profile("switch_lib_ping")) == (None, False)
    cfg_b = load_config(example_config)
    record_b, stale_b = probe_cache.read(cfg_b, cfg_b.profile("switch_lib_ping"))
    assert record_b is not None and stale_b is False and record_b["ping"]["detail"] == "B cache ok"


def test_probe_discards_when_cache_root_changes_during_capabilities(
    example_config: Path, monkeypatch
):
    """C-9/U-4：书库切换后 capabilities 旧请求丢弃，状态取当前书库的记录。"""
    from lecture_analyzer.web.app import set_app_cfg

    _append(example_config, """
[models.switch_lib_caps]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "SWITCH_LIB_KEY"
""")
    monkeypatch.setenv("SWITCH_LIB_KEY", "switch-secret")
    client = _client_for(example_config)
    cfg_a = client.app.state.cfg

    def caps_then_switch(target):
        _switch_library(example_config, "data_b")
        cfg_b = load_config(example_config)
        set_app_cfg(client.app, cfg_b)
        probe_cache.write_capabilities(
            cfg_b, cfg_b.profile("switch_lib_caps"),
            [CapabilityResult("structured", "结构化输出", "ok", "支持")],
        )
        return [CapabilityResult("structured", "结构化输出", "failed", "A failure switch-secret")]

    monkeypatch.setattr(settings_page, "check_capabilities", caps_then_switch)
    resp = _post_json(client, "/settings/models/switch_lib_caps/capabilities").json()
    assert resp["discarded"] is True and "配置已改变" in resp["message"]
    assert resp["results"] == []
    assert resp["status"]["label"] == "能力已验证"  # 当前书库 B 的记录
    assert probe_cache.read(cfg_a, cfg_a.profile("switch_lib_caps")) == (None, False)
    cfg_b = load_config(example_config)
    record_b, stale_b = probe_cache.read(cfg_b, cfg_b.profile("switch_lib_caps"))
    assert record_b is not None and stale_b is False
    assert record_b["caps"]["structured"]["detail"] == "支持"


def test_all_skipped_capabilities_does_not_overwrite_stale_record(
    example_config: Path, monkeypatch
):
    """C-9/U-4 应修：全部 skipped 不刷新检查时间/指纹，也不抹掉已有的过期记录。"""
    _append(example_config, """
[models.skip_stale]
adapter = "openai_compat"
model = "m1"
base_url = "https://relay.example/v1"
api_key_env = "SKIP_STALE_KEY"
""")
    monkeypatch.setenv("SKIP_STALE_KEY", "sk-skip-stale")
    client = _client_for(example_config)
    monkeypatch.setattr(settings_page, "ping_detailed", lambda target: (True, "0.1s，输入 1 / 输出 1 token", None))
    assert _post_json(client, "/settings/models/skip_stale/test").json()["ok"] is True

    # 改型号使旧记录过期
    saved = _post(client, "/settings/models/skip_stale", model="m2",
                  base_url="https://relay.example/v1")
    assert saved.status_code == 303
    cfg_before = load_config(example_config)
    cache = probe_cache.cache_path(cfg_before.data_dir)
    before = cache.read_text(encoding="utf-8")
    assert "已过期" in _card(client.get("/settings").text, "model-skip_stale")

    monkeypatch.setattr(
        settings_page, "check_capabilities",
        lambda target: [
            CapabilityResult("vision", "看图", "skipped", "未声明"),
            CapabilityResult("audio", "听音频", "skipped", "未声明"),
            CapabilityResult("structured", "结构化输出", "skipped", "未声明"),
        ],
    )
    result = _post_json(client, "/settings/models/skip_stale/capabilities").json()
    assert cache.read_text(encoding="utf-8") == before
    assert result["status"]["label"] == "已过期：配置已改，请重新测试"
    assert "已过期：配置已改，请重新测试" in _card(
        client.get("/settings").text, "model-skip_stale"
    )


def test_set_target_fields_only_writes_changed_fields(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text("""
[paths]
data_dir = "data"

[models.a]
adapter = "openai_compat"
model = "m"
base_url = "https://a.example/v1"
api_key_env = "A_KEY"

[models.a.options]
stream = true
include_usage = true
""", encoding="utf-8")
    cfg = load_config(path)
    before = path.read_text(encoding="utf-8")
    updated = config_edit.set_target_fields(cfg, "a", {"max_output": "32000"})
    assert updated.profile("a").max_output == 32_000
    after = path.read_text(encoding="utf-8")
    changed = [line for line in after.splitlines() if line not in before.splitlines()]
    assert changed == ["max_output = 32000"] or changed == ["max_output = 32_000"]
