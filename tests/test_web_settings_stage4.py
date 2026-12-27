"""阶段四 U-6 / U-8 / U-12 设置页离线测试：接入进度、步骤矩阵、报错锚点与无 JS 降级。"""

from __future__ import annotations

import math
from pathlib import Path

import httpx2
import openai
from fastapi.testclient import TestClient

from lecture_analyzer.config import ConfigError, load_config
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.library import Library
from lecture_analyzer.llm import probe as probe_module
from lecture_analyzer.llm.base import ModelProfile, TruncatedOutputError
from lecture_analyzer.llm.error_hints import Issue
from lecture_analyzer.llm.probe import CapabilityResult
from lecture_analyzer.pipeline.memory import max_transcript_tokens, plan_windows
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


def _row(html: str, step: str) -> str:
    start = html.index(f'data-step-row="{step}"')
    text = html[start:]
    return text[:text.index("data-step-row=", 1)] if "data-step-row=" in text[1:] else text[:text.index("</form>")]


def _api_error(status: int, message: str):
    request = httpx2.Request("POST", "https://relay.example/v1/chat/completions")
    payload = {"error": {"message": message}}
    response = httpx2.Response(status, request=request, json=payload)
    return openai.APIStatusError("request failed", response=response, body=payload)


# ---------- U-6 接入进度 ----------


def test_unreferenced_card_shows_access_progress_and_disappears_after_assignment(
    example_config: Path, monkeypatch, memory_keyring
):
    _append(example_config, """
[models.new_relay]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "NEW_RELAY_KEY"
vision = false
""")
    memory_keyring.store[("lecture-analyzer", "NEW_RELAY_KEY")] = "sk-new"
    client = _client_for(example_config)
    card = _card(client.get("/settings").text, "model-new_relay")
    assert 'class="unused"' in card and "还没有事情交给它做" in card and "测一下能不能用" in card
    assert 'data-fetch-remote="new_relay"' in card
    assert 'data-test-profile="new_relay"' in card
    assert 'data-check-capabilities="new_relay"' in card
    assert "交给它做…" in card and "没有在用" in card
    assert 'action="/settings/steps/quick"' in card

    # 完成状态来自 U-4 的状态与 probe_cache：测试连接成功后进度里的 chip 同步为能连上
    monkeypatch.setattr(settings_page, "ping_detailed", lambda target: (True, "0.1s，输入 1 / 输出 1 token", None))
    tested = _post_json(client, "/settings/models/new_relay/test")
    assert tested.json()["ok"] is True
    card = _card(client.get("/settings").text, "model-new_relay")
    assert 'class="unused"' in card and "已经测过" in card and "能连上" in card

    # 分配到步骤后不再显示接入进度
    res = _post(client, "/settings/steps/quick", profile="new_relay", steps_present="1", steps="qa")
    assert res.status_code == 303
    card = _card(client.get("/settings").text, "model-new_relay")
    assert 'class="unused"' not in card


def test_access_progress_hidden_when_only_referenced_by_course_transcript(example_config: Path, memory_keyring):
    _append(example_config, """
[models.course_only]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "COURSE_ONLY_KEY"
audio = true
""")
    memory_keyring.store[("lecture-analyzer", "COURSE_ONLY_KEY")] = "sk-course"
    client = _client_for(example_config)
    assert 'class="unused"' in _card(client.get("/settings").text, "model-course_only")
    with Library(load_config(example_config).data_dir / "lecture.db") as library:
        course = library.add_course("药理学", CourseSettings(subject="药理学"))
        library.update_course(course.id, asr="llm:course_only")
    card = _card(client.get("/settings").text, "model-course_only")
    assert 'class="unused"' not in card


# ---------- U-8 步骤映射矩阵与 memory.py 分段公式 ----------


def test_step_matrix_columns_status_fallback_and_hints(tmp_path: Path, memory_keyring):
    path = tmp_path / "config.toml"
    path.write_text("""
[models.digest]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "DIGEST_KEY"
vision = true
max_context = 128000
max_output = 8000
tokens_per_char = 1.0

[models.digest.options]
stream = true
fallback = "backup_novision"

[models.backup_novision]
adapter = "openai_compat"
model = "b"
base_url = "https://relay.example/v1"
api_key_env = "BACKUP_KEY"
vision = false

[models.backup_novision.options]
stream = true

[models.broken]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "BROKEN_KEY"

[models.broken.options]
stream = true
fallback = "ghost"

[harnesses.slow_h]
harness = "codex"
model = "m"

[steps]
page_digest = "digest"
extract = "digest"
qa = "broken"
qa_retrieve = "harness:slow_h"
""", encoding="utf-8")
    memory_keyring.store[("lecture-analyzer", "DIGEST_KEY")] = "sk-digest"
    memory_keyring.store[("lecture-analyzer", "BROKEN_KEY")] = "sk-broken"
    html = _client_for(path).get("/settings").text

    steps_section = html.split('id="steps"', 1)[1].split('id="accounts"', 1)[0]
    assert steps_section.count("data-step-row=") == 10 and "不行时换" in steps_section  # 一件事一行，备用的写在下面
    assert 'name="effort"' not in steps_section  # 不加 effort 下拉

    digest_row = _row(steps_section, "page_digest")
    assert "要能看图" in digest_row and "填了密钥，没测过" in digest_row
    assert "→ backup_novision（不会看图，用不上）" in digest_row

    extract_row = _row(steps_section, "extract")
    assert "一段大约写 1.9 万字" in extract_row and "更长的课会分几段整理" in extract_row

    qa_row = _row(steps_section, "qa")
    assert "→ ghost（不存在，用不上）" in qa_row

    slow_row = _row(steps_section, "qa_retrieve")
    assert "每次要多等 2–5 秒" in slow_row

    # 原有慢 Harness 汇总提示保留
    assert 'id="slow-harness-steps-warning"' in steps_section
    # 单模型快速配置与步骤保存表单共存
    assert 'id="quick-single-model"' in html
    assert 'action="/settings/steps"' in steps_section


def test_max_transcript_tokens_matches_plan_windows_boundary():
    profile = ModelProfile(
        name="digest", adapter="openai_compat", model="m",
        max_context=128_000, max_output=8_000, tokens_per_char=1.0,
    )
    limit = math.floor(max_transcript_tokens(profile) / profile.tokens_per_char)
    assert limit == 18_571
    assert len(plan_windows([1] * limit, [0], 0, profile)) == 1
    assert len(plan_windows([1] * (limit + 1), [0], 0, profile)) == 2

    dense = profile.model_copy(update={"tokens_per_char": 0.85})
    dense_limit = math.floor(max_transcript_tokens(dense) / dense.tokens_per_char)
    assert len(plan_windows([1] * dense_limit, [0], 0, dense)) == 1
    assert len(plan_windows([1] * (dense_limit + 1), [0], 0, dense)) == 2


# ---------- U-12 报错文案与字段锚点 ----------


def test_probe_test_and_capabilities_return_fix_payload_and_flash_link(
    example_config: Path, monkeypatch, memory_keyring
):
    _append(example_config, """
[models.fix_test]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "FIX_TEST_KEY"
vision = true
structured = "json_schema"
""")
    memory_keyring.store[("lecture-analyzer", "FIX_TEST_KEY")] = "sk-fix"
    client = _client_for(example_config)
    auth_issue = Issue(
        level="hint", code="http.auth", target="fix_test", field="api_key_env",
        message="密钥被服务拒绝了（当前来源：凭据管理器）。", suggested=None,
    )
    monkeypatch.setattr(settings_page, "ping_detailed", lambda target: (False, "401 Incorrect API key", auth_issue))
    body = _post_json(client, "/settings/models/fix_test/test").json()
    assert body["status"]["label"] == "连不上"
    assert body["fix"] == {
        "text": "密钥被服务拒绝了（当前来源：凭据管理器）。",
        "href": "#model-fix_test-f-key",
        "label": "密钥",
        "suggested": None,
    }
    assert "401 Incorrect API key" in body["detail"]
    assert body["message"] == "「fix_test」（m）连不上：密钥被服务拒绝了（当前来源：凭据管理器）。"
    assert "401 Incorrect API key" not in body["message"]

    # 无 JS：flash 消息带同一字段的链接，并带 ?open=adv；原始错误不放进 flash 文案
    nojs = _post(client, "/settings/models/fix_test/test")
    assert nojs.status_code == 303
    page = client.get(nojs.headers["location"]).text
    assert "密钥被服务拒绝了" in page
    assert "401 Incorrect API key" not in page
    assert 'href="/settings?open=adv#model-fix_test-f-key"' in page
    assert "去改：密钥" in page

    # 无 JS 打开 ?open=adv 时，服务端把高级区 details 渲染成 open
    page_open = client.get("/settings?open=adv").text
    assert '<details class="fold card-advanced" id="model-fix_test-adv" open>' in page_open

    structured_issue = Issue(
        level="hint", code="param.structured", target="fix_test", field="structured",
        message="服务不支持当前的结构化方式（json_schema），建议改为 json_object。",
        suggested="json_object",
    )
    monkeypatch.setattr(
        settings_page, "check_capabilities",
        lambda target: [
            CapabilityResult(
                "structured", "结构化输出", "failed", "response_format not supported",
                effective_mode="json_schema", fix=structured_issue,
            ),
        ],
    )
    caps = _post_json(client, "/settings/models/fix_test/capabilities").json()
    assert caps["fix"] == {
        "text": structured_issue.message,
        "href": "#model-fix_test-f-structured",
        "label": "更多选项 › 结构化输出",
        "suggested": "json_object",
    }
    assert "json_object" in str(caps["results"][0]["fix"])
    assert caps["message"] == "「fix_test」测下来：结构化输出：不支持"
    assert caps["results"][0]["detail"] == "response_format not supported"
    nojs_caps = _post(client, "/settings/models/fix_test/capabilities")
    page_caps = client.get(nojs_caps.headers["location"]).text
    assert "response_format not supported" not in page_caps
    assert 'href="/settings?open=adv#model-fix_test-f-structured"' in page_caps
    assert "去改：更多选项 › 结构化输出" in page_caps


def test_remote_fix_uses_base_url_anchor_and_nojs_link(example_config: Path, monkeypatch, memory_keyring):
    _append(example_config, """
[models.fix_remote]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example"
api_key_env = "FIX_REMOTE_KEY"
""")
    memory_keyring.store[("lecture-analyzer", "FIX_REMOTE_KEY")] = "sk-remote"
    client = _client_for(example_config)
    monkeypatch.setattr(
        settings_page, "list_remote_models",
        lambda target: (_ for _ in ()).throw(_api_error(404, "The requested URL /chat/completions does not exist")),
    )
    body = _post_json(client, "/settings/models/fix_remote/remote").json()
    assert body["ok"] is False
    assert body["fix"]["href"] == "#model-fix_remote-f-base_url"
    assert body["fix"]["suggested"] == "https://relay.example/v1"
    assert "/v1" in body["fix"]["text"]
    assert body["error"].startswith("没查到「fix_remote」的可用型号：")
    assert "The requested URL" not in body["error"]
    assert "The requested URL" in body["detail"] and len(body["detail"]) <= 201

    # 无 JS flash 只放友好文案，原始错误放在折叠详情（由前端 renderFix 渲染）
    nojs = _post(client, "/settings/models/fix_remote/remote")
    page = client.get(nojs.headers["location"]).text
    assert 'href="/settings?open=adv#model-fix_remote-f-base_url"' in page
    assert "去改：接口地址" in page

    # ConfigError 等同一条「先脱敏、后截断」路径，且 HTTP 层仍返回截断后的 detail
    secret = "sk-" + ("leakchunk0123456789abcdefghijklmnopqrstuvwxyz" * 8) + "-end"
    memory_keyring.store[("lecture-analyzer", "FIX_REMOTE_KEY")] = secret
    monkeypatch.setattr(
        settings_page, "list_remote_models",
        lambda target: (_ for _ in ()).throw(ConfigError("x" * 100 + secret + " tail")),
    )
    bad = _post_json(client, "/settings/models/fix_remote/remote").json()
    assert bad["error"] == "没查到「fix_remote」的可用型号"
    assert secret not in bad["detail"] and "leakchunk" not in bad["detail"]
    assert len(bad["detail"]) <= 201


def test_harness_truncated_output_fix_maps_to_max_output_anchor(example_config: Path, monkeypatch):
    _append(example_config, """
[harnesses.fix_h]
harness = "codex"
model = "m"
""")
    client = _client_for(example_config)
    monkeypatch.setattr(
        probe_module, "create_provider",
        lambda target: (_ for _ in ()).throw(TruncatedOutputError("本机 Codex 的输出被 CLI 自身的上限截断")),
    )
    body = _post_json(client, "/settings/harnesses/fix_h/test").json()
    assert body["ok"] is False
    assert body["fix"]["href"] == "#harness-fix_h-f-max_output"
    assert "CLI" in body["fix"]["text"]
    assert "max_output" in body["fix"]["text"]


def test_save_address_warns_without_rewriting_url(example_config: Path):
    client = _client_for(example_config)
    saved = _post(client, "/settings/models/deepseek", model="m", base_url="https://relay.example")
    assert saved.status_code == 303
    assert load_config(example_config).profile("deepseek").base_url == "https://relay.example"
    page = client.get(saved.headers["location"]).text
    assert "接口地址里没有 /v1" in page
    assert 'href="/settings#model-deepseek-f-base_url"' in page
    assert "去改：接口地址" in page
    assert any(
        issue.code == "base_url.missing_version" and issue.target == "deepseek"
        for issue in load_config(example_config).issues()
    )

    saved_bad = _post(
        client, "/settings/models/deepseek", model="m",
        base_url="https://relay.example/chat/completions",
    )
    assert saved_bad.status_code == 303
    assert load_config(example_config).profile("deepseek").base_url == "https://relay.example/chat/completions"
    page_bad = client.get(saved_bad.headers["location"]).text
    assert "/chat/completions" in page_bad and "去掉这个后缀" in page_bad
    assert any(
        issue.code == "base_url.chat_completions_suffix" and issue.level == "profile_unusable"
        for issue in load_config(example_config).issues()
    )


def test_anthropic_refusal_fallback_field_and_presence_compatibility(example_config: Path):
    _append(example_config, """
[models.anth]
adapter = "anthropic"
model = "m"
api_key_env = "ANTH_KEY"
""")
    client = _client_for(example_config)
    card = _card(client.get("/settings").text, "model-anth")
    assert 'id="model-anth-f-refusal_fallback"' in card
    assert 'name="refusal_fallback_present"' in card

    common = {
        "advanced_present": "1", "model": "m", "base_url": "", "structured": "native",
        "vision": "0", "supports_effort": "0", "max_output": "16000",
        "max_context": "128000", "timeout_s": "600", "fallback": "",
    }
    res = _post(client, "/settings/models/anth", **common, refusal_fallback_present="1")
    assert res.status_code == 303
    assert load_config(example_config).profile("anth").options["refusal_fallback"] is False
    res = _post(client, "/settings/models/anth", **common, refusal_fallback_present="1", refusal_fallback="1")
    assert res.status_code == 303
    assert load_config(example_config).profile("anth").options["refusal_fallback"] is True


def test_fix_without_suggestion_uses_max_output_anchor_and_never_renders_none(
    example_config: Path, monkeypatch, memory_keyring
):
    _append(example_config, """
[models.fix_none]
adapter = "openai_compat"
model = "m"
base_url = "https://relay.example/v1"
api_key_env = "FIX_NONE_KEY"
""")
    memory_keyring.store[("lecture-analyzer", "FIX_NONE_KEY")] = "sk-fix-none"
    client = _client_for(example_config)
    message = "输出上限超过了服务允许的值，请调小 max_output（具体上限见下方原始错误）。"
    issue = Issue(
        level="hint", code="param.max_output", target="fix_none", field="max_output",
        message=message, suggested=None,
    )
    monkeypatch.setattr(
        settings_page, "ping_detailed",
        lambda target: (False, "400 max_tokens exceeds the limit 16384", issue),
    )
    body = _post_json(client, "/settings/models/fix_none/test").json()
    assert body["fix"] == {
        "text": message,
        "href": "#model-fix_none-f-max_output",
        "label": "更多选项 › 输出上限",
        "suggested": None,
    }
    assert body["message"] == f"「fix_none」（m）连不上：{message}"
    assert "None" not in body["message"]

    nojs = _post(client, "/settings/models/fix_none/test")
    page = client.get(nojs.headers["location"]).text
    assert "请调小 max_output" in page
    assert 'href="/settings?open=adv#model-fix_none-f-max_output"' in page
    assert "建议值：None" not in page and "建议改为 None" not in page
    source = (Path(settings_page.__file__).parent / "static" / "settings.js").read_text(encoding="utf-8")
    assert "fix.suggested !== null" in source


def test_app_js_has_generic_reveal_and_render_fix_hooks():
    source = (Path(settings_page.__file__).parent / "static" / "settings.js").read_text(encoding="utf-8")
    # 带 # 打开折叠内容的那段各页共用，在 ui.js；设置页写了 data-reveal 才有
    shared = (Path(settings_page.__file__).parent / "static" / "ui.js").read_text(encoding="utf-8")
    assert "function reveal()" in shared and 'target.closest("details:not([open])")' in shared
    assert "is-field-error" in shared
    assert "function renderFix(card, fix, detail)" in source
    assert "data-fix-box" in source


def _flash_box(html: str) -> str:
    start = html.index('class="toast"')
    text = html[start:]
    return text[:text.index("</div>")]


def test_nojs_ping_without_issue_includes_brief_reason_in_flash(
    example_config: Path, monkeypatch, memory_keyring
):
    """未填 base_url 的 openai_compat 档案在无 JS 测试连接时，flash 带上简短原因并去掉异常前缀。"""
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    _append(example_config, """
[models.no_url_nojs]
adapter = "openai_compat"
model = "m"
api_key_env = "NO_URL_NOJS_KEY"
""")
    memory_keyring.store[("lecture-analyzer", "NO_URL_NOJS_KEY")] = "sk-third-party"
    monkeypatch.setattr(
        "lecture_analyzer.llm.openai_compat.openai.OpenAI",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("不应构造客户端")),
    )
    client = _client_for(example_config)

    # 无 JS 表单提交：flash 包含去掉 LLMError: 前缀后的具体原因
    nojs = _post(client, "/settings/models/no_url_nojs/test")
    assert nojs.status_code == 303
    flash_html = _flash_box(client.get(nojs.headers["location"]).text)
    assert "「no_url_nojs」（m）连不上：" in flash_html
    assert "未填写接口地址" in flash_html
    assert "LLMError:" not in flash_html

    # JSON 响应保持 U-12 约定：原始错误只在 detail，不放进 message
    payload = _post_json(client, "/settings/models/no_url_nojs/test").json()
    assert payload["ok"] is False
    assert "未填写接口地址" in payload["detail"]
    assert "未填写接口地址" not in payload["message"]

    # 超长 detail 在无 JS flash 里截断到 120 字并去前缀
    long_reason = "原因" * 80
    monkeypatch.setattr(
        settings_page, "ping_detailed",
        lambda target: (False, f"RuntimeError: {long_reason}", None),
    )
    nojs_long = _post(client, "/settings/models/no_url_nojs/test")
    flash_long = _flash_box(client.get(nojs_long.headers["location"]).text)
    assert "RuntimeError:" not in flash_long
    assert ("原因" * 60 + "……") in flash_long
    assert ("原因" * 61) not in flash_long
