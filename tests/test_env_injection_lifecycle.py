"""网页首次写入 .env 后的原值登记、外部清空/删除回收与探测安全（R4-1）。

全部离线：模型构造器用本地替身，只检查传入的 base_url / api_key，不发出网络请求。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from lecture_analyzer import config_edit
from lecture_analyzer.config import field_sources, load_config
from lecture_analyzer.llm import probe_cache
from lecture_analyzer.llm.base import LLMError
from lecture_analyzer.llm.probe import _probe_profile

ADDR_ENV = "LEC_LIFECYCLE_ADDR"
KEY_ENV = "LEC_LIFECYCLE_KEY"
OLD_ADDR = "https://old-a.example/v1"
TOML_ADDR = "https://toml-b.example/v1"
SYSTEM_ADDR = "https://system-s.example/v1"


def _write_config(path: Path, *, toml_base_url: str = "") -> None:
    extra = f'base_url = "{toml_base_url}"\n' if toml_base_url else ""
    path.write_text(
        '[paths]\ndata_dir = "data"\n\n'
        '[models.relay]\nadapter = "openai_compat"\nmodel = "m"\n'
        f'{extra}base_url_env = "{ADDR_ENV}"\napi_key_env = "{KEY_ENV}"\n'
        'structured = "prompt"\n',
        encoding="utf-8",
    )


def _probe_client(cfg, monkeypatch):
    """走配置快照与实际客户端构造路径，返回 (snapshot, 构造参数或 None)。"""
    from lecture_analyzer.llm import openai_compat
    from lecture_analyzer.llm.openai_compat import OpenAICompatProvider

    snapshot = probe_cache.snapshot(cfg, cfg.profile("relay"))
    target = _probe_profile(snapshot.request_target)
    constructed: list[dict] = []

    def fake_openai(**kwargs):
        constructed.append(kwargs)
        return object()

    monkeypatch.setattr(openai_compat.openai, "OpenAI", fake_openai)
    if target.missing_base_url:
        with pytest.raises(LLMError, match="未填写接口地址"):
            OpenAICompatProvider(target)
        assert constructed == []
        return snapshot, None
    OpenAICompatProvider(target)
    return snapshot, constructed[-1]


@pytest.mark.parametrize("external_edit", ["blank", "delete"])
@pytest.mark.parametrize("case", ["no_toml", "toml_b", "system_original"])
def test_first_web_save_then_external_clear_restores_correct_address(
    tmp_path: Path, monkeypatch, external_edit: str, case: str
):
    monkeypatch.delenv(ADDR_ENV, raising=False)
    monkeypatch.delenv(KEY_ENV, raising=False)
    for sdk_var in ("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "GOOGLE_GEMINI_BASE_URL"):
        monkeypatch.delenv(sdk_var, raising=False)
    if case == "system_original":
        monkeypatch.setenv(ADDR_ENV, SYSTEM_ADDR)
    config_path = tmp_path / "config.toml"
    env_path = tmp_path / ".env"
    _write_config(config_path)
    env_path.write_text(f"{KEY_ENV}=key-A\n", encoding="utf-8")

    try:
        cfg = load_config(config_path)
        # 网页首次保存地址 A：写入 .env 时不能把 A 记成系统原值。
        config_edit.set_profile(cfg, "relay", "m", OLD_ADDR)
        assert f"{ADDR_ENV}={OLD_ADDR}" in env_path.read_text(encoding="utf-8")
        saved = load_config(config_path)
        saved_profile = saved.profile("relay")
        assert saved_profile.request_url().rstrip("/") == OLD_ADDR
        assert field_sources(saved_profile, env_path)["base_url"].kind == "dotenv"
        _, saved_client = _probe_client(saved, monkeypatch)
        assert saved_client is not None
        assert str(saved_client["base_url"]).rstrip("/") == OLD_ADDR
        assert saved_client["api_key"] == "key-A"
        external = f"{KEY_ENV}=key-B\n"
        external += f"{ADDR_ENV}=\n" if external_edit == "blank" else ""
        env_path.write_text(external, encoding="utf-8")
        if case == "toml_b":
            _write_config(config_path, toml_base_url=TOML_ADDR)
        reloaded = load_config(config_path)
        snapshot, client = _probe_client(reloaded, monkeypatch)
    finally:
        monkeypatch.delenv(ADDR_ENV, raising=False)
        monkeypatch.delenv(KEY_ENV, raising=False)

    if case == "no_toml":
        assert snapshot.request_target.missing_base_url is True
        assert client is None
        return
    expected_url = TOML_ADDR if case == "toml_b" else SYSTEM_ADDR
    assert client is not None
    assert str(client["base_url"]).rstrip("/") == expected_url.rstrip("/")
    assert client["api_key"] == "key-B"
    assert OLD_ADDR not in str(client["base_url"])
