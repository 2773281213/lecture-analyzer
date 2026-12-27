"""设置页的六类：旧地址里的锚点还能到、没起作用的配置写清楚、账号叫什么、现在谁在用。"""
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lecture_analyzer.config import load_config
from lecture_analyzer.web import create_app
from lecture_analyzer.web.model_select import target_titles
from lecture_analyzer.web.settings_page import ignored_settings

BASE = "http://127.0.0.1:8765"
CONFIG = """
[models.claude]
adapter = "anthropic"
model = "claude-opus-5-5"
api_key_env = "ANTHROPIC_API_KEY"
vision = true

[models.qwen]
adapter = "openai_compat"
model = ""
base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
api_key_env = "QWEN_KEY"

[harnesses.agy_gemini]
harness = "antigravity"
model = "gemini-pro"
vision = true
audio = true

[harnesses.claude_local]
harness = "claude-code"
model = "opus"

[harnesses.claude_local_2]
harness = "claude-code"
model = "opus"

[steps]
page_digest = "agy_gemini"
match = "agy_gemini"
exam_plan = "agy_gemini"
extract = "agy_gemini"
integrate = "agy_gemini"
review = "agy_gemini"
material = "agy_gemini"
report = "agy_gemini"
qa_retrieve = "agy_gemini"
qa = "agy_gemini"

[jobs]
heavy_workers = 6
light_workers = 2

[materials]
digest_worker = 3
"""


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LEC_CREDENTIALS", "off")
    path = tmp_path / "config.toml"
    path.write_text(CONFIG, encoding="utf-8")
    return load_config(path)


@pytest.fixture
def page(cfg) -> str:
    return TestClient(create_app(cfg), base_url=BASE).get("/settings").text


def test_one_line_per_thing_closed_at_first_and_one_solid_button(page):
    """一打开是一行一件事：右边写着现在是什么，表单都收着，同时只开一件；实心按钮只有一个，在点开的那一件里。"""
    main = page.split('id="main"', 1)[1]
    rows = re.findall(r'<details class="one[^"]*" id="([\w-]+)" name="setting"( open)?>', main)
    assert [name for name, _ in rows] == [
        "who", "listen", "accounts", "dataflow", "shelf", "costs", "backups", "where", "support", "general", "access"]
    assert not any(opened for _, opened in rows)
    assert [re.sub("<.*?>", "", title) for title in re.findall(r'<h2 class="sec".*?</h2>', main)] == [
        "谁来帮你整理", "书架", "备份和求助", "少用的"]
    assert len(re.findall(r'class="btn go"', main.split('id="flap-looks"', 1)[0])) == 1
    assert "课程书架 v0." in main


def test_harmless_reminders_wait_in_the_last_group(page):
    """配置里没起作用的几项不影响使用：不摆在最上面，收在「少用的」里。"""
    main = page.split('id="main"', 1)[1]
    assert "没有起作用" not in main.split(">少用的</h2>", 1)[0]
    assert "不影响使用" in main.split(">少用的</h2>", 1)[1]


@pytest.mark.parametrize("old", [
    "access", "dataflow", "models", "harnesses", "steps", "asr", "general", "costs", "backups", "support",
    "appearance", "add-api-form", "add-custom-acp-form", "who", "accounts", "listen", "shelf", "cost", "help", "ignored",
])
def test_old_anchors_still_exist_once(page, old):
    assert page.count(f'id="{old}"') == 1
    assert "data-reveal" in page  # 折叠着的由脚本展开


def test_settings_page_has_no_inner_words(page):
    text = re.sub(r"<(script|style|svg)\b.*?</\1>", "", page, flags=re.S)
    for word in ("渠道", "档案", "本机 Harness", "课程记忆", "转写方案", "诊断包", "探测"):
        assert word not in re.sub(r"<[^>]+>", "", text), word


def test_ignored_settings_say_which_and_why(cfg, page):
    found = {item["name"]: item["why"] for item in ignored_settings(cfg)}
    assert "一次只做一件" in found["jobs.heavy_workers = 6"]
    assert "jobs.light_workers = 2" in found
    assert "digest_workers" in found["materials.digest_worker = 3"]  # 写错的给出可能想写的
    assert "配置文件里有 3 项没有起作用" in page and "jobs.heavy_workers = 6" in page


def test_nothing_ignored_says_nothing(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG.split("[jobs]")[0], encoding="utf-8")
    page = TestClient(create_app(load_config(path)), base_url=BASE).get("/settings").text
    assert "没有起作用" not in page


def test_who_gets_my_content_uses_the_same_names(page):
    """「我的内容会发给谁」和别处用一样的叫法，不出现配置里的名字。"""
    table = page.split('id="dataflow"', 1)[1].split("</details>", 1)[0]
    assert "<td>Gemini（本机）</td>" in table and "agy_gemini" not in table


def test_accounts_have_plain_names_and_say_who_uses_them(cfg, page):
    titles = target_titles(cfg)
    assert titles["harness:agy_gemini"] == "Gemini（本机）"
    assert titles["claude"] == "Claude（自己的密钥）"
    assert titles["harness:claude_local"] == "Claude（本机，claude_local）"  # 两个重名，带上配置里的名字
    row = page.split('id="harness-agy_gemini"', 1)[1].split("</summary>", 1)[0]
    assert "10 件事在用" in row
    assert "没有在用" in page.split('id="model-claude"', 1)[1].split("</summary>", 1)[0]


def test_blank_accounts_are_folded_together(page):
    blank = page.split('id="blank-accounts"', 1)[1].split("</summary>", 1)[0]
    assert "还没填的 1 个：千问（自己的密钥）" in blank
    assert page.index('id="blank-accounts"') < page.index('id="model-qwen"')


def test_hand_over_all_defaults_to_the_one_in_use(page):
    form = page.split('id="quick-single-model"', 1)[1].split("</select>", 1)[0]
    assert re.search(r'value="harness:agy_gemini"[^>]* selected', form)
