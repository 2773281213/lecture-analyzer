"""第三轮第 1 批 B1-8 测试：api_key_env 格式校验防 /settings 500，AppMutex 与打包安全加固核验。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from lecture_analyzer.config import load_config
from lecture_analyzer.credentials import is_valid_name, secret_source, stored
from lecture_analyzer.desktop import APP_ID
from lecture_analyzer.web import create_app

from .conftest import REPO_ROOT


def test_d9_invalid_api_key_env_does_not_crash_settings_page(example_config: Path):
    """D-9 回归：config.toml 中含非法 api_key_env/model_env 时，/settings 正常返回 200 且 cfg.check() 给出提示。"""
    raw = example_config.read_text(encoding="utf-8")
    raw += (
        '\n[models.custom_bad]\nadapter = "openai_compat"\nmodel = "m"\n'
        'base_url = "https://relay.example/v1"\napi_key_env = "bad-key-name"\nmodel_env = "bad-model"\n'
    )
    example_config.write_text(raw, encoding="utf-8")

    assert not is_valid_name("bad-key-name")
    assert stored("bad-key-name") is None
    assert secret_source("bad-key-name") == "invalid"

    cfg = load_config(example_config)
    client = TestClient(create_app(cfg), base_url="http://127.0.0.1", raise_server_exceptions=False)
    resp = client.get("/settings")
    assert resp.status_code == 200
    assert "custom_bad" in resp.text and "变量名不合法" in resp.text

    problems = cfg.check()
    assert any("bad-key-name" in p for p in problems)
    assert any("bad-model" in p for p in problems)


def test_e3_packaging_mutex_launcher_and_release_sha256():
    """E-3：验证 installer.iss 的 AppMutex 与 desktop.APP_ID 完全一致，启动脚本与 7-Zip SHA-256 校验已到位。"""
    iss = (REPO_ROOT / "packaging" / "installer.iss").read_text(encoding="utf-8")
    assert f"AppMutex={APP_ID}" in iss

    launcher = (REPO_ROOT / "packaging" / "launcher.cs").read_text(encoding="utf-8")
    assert "-E -s -X utf8 -m lecture_analyzer.desktop" in launcher

    lec_cmd = (REPO_ROOT / "packaging" / "lec.cmd").read_text(encoding="utf-8")
    assert "-E -s -X utf8 -m lecture_analyzer.cli" in lec_cmd

    release_yml = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "e7eb0b7ed5efa4e087b7b17f191797f7af5b7f442d1290c66f3a21777005ef57" in release_yml
    assert "Get-FileHash" in release_yml

    ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "uv build --wheel" in ci_yml
