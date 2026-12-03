"""在设置页里改设置（命令行用户也可以直接改文件）：

- config.toml 用 tomlkit 修改，保留注释和顺序；新内容先写进同一目录的临时文件试读一遍，没问题才替换原文件；
- 型号、接口地址写进 .env（档案设置了 model_env / base_url_env 时，.env 的值优先于 config.toml）；
  改 .env 只动对应的那一行，其余行和注释原样保留，并同步当前进程的环境变量；
- 密钥存进 Windows 凭据管理器（credentials.py），.env 里同名的旧值清空，免得两处不一致。

只开放设置页上的这些项，取值都先校验再写入。
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Any

import tomlkit
from dotenv import dotenv_values

from .asr import ASR_BACKENDS
from .config import AppConfig, ConfigError, load_config
from .credentials import check_name, set_secret
from .llm import ModelProfile

STEP_LABELS = {
    "page_digest": "课件和资料逐页识别（需要能看图）", "match": "课件匹配到各讲", "exam_plan": "分析考试方案",
    "extract": "整理笔记", "integrate": "整合课程记忆", "review": "总复习讲义", "material": "资料拆题", "report": "考前报告",
    "qa_retrieve": "问答：查找相关知识点", "qa": "问答：回答",
}
_DEVICE = re.compile(r"^(auto|cpu|cuda(:\d{1,2})?)$")
_UNSAFE = re.compile(r"[\x00-\x1f\x7f]")
_NEEDS_QUOTES = re.compile(r"[\s#'\"\\]")
MAX_VALUE_CHARS = 500
MAX_DIGEST_WORKERS = 16


def clean_value(value: str) -> str:
    text = value.strip()
    if len(text) > MAX_VALUE_CHARS or _UNSAFE.search(text):
        raise ConfigError("取值过长或含有控制字符")
    return text


# ---------- config.toml ----------


def config_file(cfg: AppConfig) -> Path:
    if cfg.source is None:
        raise ConfigError("不知道配置文件的位置，无法修改")
    return cfg.source


def _save_document(cfg: AppConfig, doc: Any) -> AppConfig:
    """把改好的 tomlkit 文档原子写回 config.toml，先写临时文件试读，成功后再替换。"""
    path = config_file(cfg)
    fd, temp = tempfile.mkstemp(prefix=".config-", suffix=".toml", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as file:
            file.write(tomlkit.dumps(doc))
        load_config(Path(temp))  # 试读：配置有误时抛出 ConfigError，原文件不动
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)
    return load_config(path)


def update_config(cfg: AppConfig, changes: dict[tuple[str, ...], Any]) -> AppConfig:
    """按 {(表, …, 键): 值} 修改 config.toml（值为 None 表示删掉这一项），返回重新读取的配置。"""
    path = config_file(cfg)
    doc = tomlkit.parse(path.read_text(encoding="utf-8"))
    for keys, value in changes.items():
        table: Any = doc
        for key in keys[:-1]:
            if key not in table:
                table[key] = tomlkit.table()
            table = table[key]
        if value is None:
            table.pop(keys[-1], None)
        else:
            table[keys[-1]] = value
    return _save_document(cfg, doc)


def set_steps(cfg: AppConfig, steps: dict[str, str]) -> AppConfig:
    """各步骤用哪个模型档案；档案必须存在并具备这一步需要的能力。"""
    for step, name in steps.items():
        if step not in STEP_LABELS:
            raise ConfigError(f"未知的步骤：{step}")
        cfg.profile_for_step(step, name)
    return update_config(cfg, {("steps", step): name for step, name in steps.items()})


def apply_single_model(
    cfg: AppConfig, name: str, *, include_asr: bool = False
) -> tuple[AppConfig, list[str], list[str]]:
    """单模型快速配置：把所有能力兼容的步骤一键切换到指定档案，保留 config.toml 原有注释。

    返回（新配置，已更新的步骤键列表，因能力不满足而跳过的步骤键列表）。
    """
    profile = cfg.profile(name)
    if not profile.is_configured:
        raise ConfigError(f"模型档案「{name}」还没有填写型号，无法一键套用")
    if profile.missing_base_url:
        raise ConfigError(f"模型档案「{name}」还没有填写接口地址（/v1），请先填写并保存")
    changes: dict[tuple[str, ...], Any] = {}
    applied: list[str] = []
    skipped: list[str] = []
    for step in STEP_LABELS:
        try:
            cfg.profile_for_step(step, name)
        except ConfigError:
            skipped.append(step)
            continue
        changes[("steps", step)] = name
        applied.append(step)
    if include_asr and profile.can_transcribe_audio:
        changes[("asr", "backend")] = "llm"
        changes[("asr", "llm_profile")] = name
        if not profile.audio:
            changes[("models", name, "audio")] = True
    return update_config(cfg, changes), applied, skipped


def set_asr(cfg: AppConfig, values: dict[str, str]) -> AppConfig:
    """转写方案、本地模型的预设和型号、设备、模型位置、大模型转写用的档案。"""
    from .asr.funasr_backend import PRESETS
    from .asr.models import QWEN3_REPOS

    choices = {"backend": ASR_BACKENDS, "funasr_preset": PRESETS, "qwen3_size": QWEN3_REPOS}
    changes: dict[tuple[str, ...], Any] = {}
    for key, raw in values.items():
        value = clean_value(raw)
        if key in choices and value not in choices[key]:
            raise ConfigError(f"[asr] {key} 的取值不对：{value}")
        if key == "device" and not _DEVICE.match(value):
            raise ConfigError("设备只能是 auto、cpu 或 cuda:0 这样的写法")
        if key == "llm_profile":
            target_profile = cfg.profile(value)
            if not target_profile.can_transcribe_audio:
                raise ConfigError(f"模型档案「{value}」不支持音频输入，不能用来转写")
            if not target_profile.audio:
                changes[("models", value, "audio")] = True
        if key not in (*choices, "device", "llm_profile", "model_dir"):
            raise ConfigError(f"不能在这里修改 [asr] {key}")
        changes[("asr", key)] = value
    return update_config(cfg, changes)


def set_general(cfg: AppConfig, digest_workers: int) -> AppConfig:
    if not 1 <= digest_workers <= MAX_DIGEST_WORKERS:
        raise ConfigError(f"逐页识别的并发数要在 1–{MAX_DIGEST_WORKERS} 之间")
    return update_config(cfg, {("materials", "digest_workers"): digest_workers})


def _validate_base_url(url: str) -> str:
    value = clean_value(url)
    if value and not re.match(r"^https?://[^\s/]+", value):
        raise ConfigError("接口地址要以 http:// 或 https:// 开头")
    return value


_HARNESS_PRESETS: dict[str, dict[str, Any]] = {
    "claude-code": {
        "base_name": "claude_local",
        "default_model": "opus",
        "vision": True,
        "audio": False,
        "structured": "json_schema",
        "supports_effort": True,
        "max_context": 1_000_000,
        "max_output": 64_000,
        "tokens_per_char": 1.2,
        "workspace_access": True,
    },
    "antigravity": {
        "base_name": "agy_gemini",
        "default_model": "gemini-4-neon",
        "vision": True,
        "audio": True,
        "structured": "prompt",
        "supports_effort": True,
        "max_context": 1_000_000,
        "max_output": 32_768,
        "tokens_per_char": 0.85,
        # agy 文件读写不经权限回调且不受工作区限制，默认绝不开启工作区访问
        "workspace_access": False,
    },
}


def harness_preset(kind: str) -> dict[str, Any]:
    """返回内置支持的本机 Harness 默认档案参数。"""
    if kind not in _HARNESS_PRESETS:
        raise ConfigError(f"不支持的本机 Harness：{kind or '空'}")
    return _HARNESS_PRESETS[kind]


def _next_profile_name(cfg: AppConfig, base: str) -> str:
    if base not in cfg.models:
        return base
    index = 2
    while f"{base}_{index}" in cfg.models:
        index += 1
    return f"{base}_{index}"


def add_harness_profile(
    cfg: AppConfig,
    kind: str,
    model: str = "",
    fallback: str = "",
    *,
    apply_steps: bool = False,
) -> tuple[AppConfig, str]:
    """往 config.toml 原子添加一个本机 Harness 档案（保留注释，重名自动加序号）；返回（新配置，档案名）。"""
    preset = harness_preset(kind)
    chosen_model = clean_value(model) or str(preset["default_model"])
    chosen_fallback = clean_value(fallback)
    if chosen_fallback:
        if chosen_fallback not in cfg.models:
            raise ConfigError(f"备用档案「{chosen_fallback}」不存在")
        if cfg.profile(chosen_fallback).is_harness:
            raise ConfigError("备用档案请填写原有的 API / 中转档案")
    audio_cap = bool(preset["audio"])
    if kind == "antigravity" and "claude" in chosen_model.lower():
        audio_cap = False
    name = _next_profile_name(cfg, str(preset["base_name"]))
    changes: dict[tuple[str, ...], Any] = {
        ("models", name, "adapter"): "harness",
        ("models", name, "model"): chosen_model,
        ("models", name, "vision"): preset["vision"],
        ("models", name, "audio"): audio_cap,
        ("models", name, "structured"): preset["structured"],
        ("models", name, "supports_effort"): preset["supports_effort"],
        ("models", name, "max_context"): preset["max_context"],
        ("models", name, "max_output"): preset["max_output"],
        ("models", name, "tokens_per_char"): preset["tokens_per_char"],
        ("models", name, "options", "harness"): kind,
        ("models", name, "options", "max_concurrency"): 2,
        ("models", name, "options", "session_mode"): "persistent",
        ("models", name, "options", "workspace_access"): preset["workspace_access"],
        ("models", name, "options", "fallback_on_quota"): True,
    }
    if kind == "antigravity":
        changes[("models", name, "options", "cleanup_conversation")] = True
    if chosen_fallback:
        changes[("models", name, "options", "fallback")] = chosen_fallback
    if apply_steps:
        changes[("steps", "extract")] = name
        changes[("steps", "qa")] = name
    return update_config(cfg, changes), name


def set_profile(
    cfg: AppConfig, name: str, model: str, url: str, *, audio: bool | None = None
) -> AppConfig:
    """同时保存档案的型号、接口地址与音频能力：全部校验通过后才落盘，避免半写入。"""
    profile = cfg.profile(name)
    model_value = clean_value(model)
    if profile.is_harness:
        toml_changes: dict[tuple[str, ...], Any] = {}
        if profile.model_env:
            check_name(profile.model_env)
            set_env(cfg, profile.model_env, model_value)
        else:
            toml_changes[("models", name, "model")] = model_value
        if audio is not None and profile.supports_audio_transport:
            toml_changes[("models", name, "audio")] = bool(audio)
        elif profile.harness_kind == "antigravity":
            toml_changes[("models", name, "audio")] = bool(model_value) and "claude" not in model_value.lower()
        if toml_changes:
            return update_config(cfg, toml_changes)
        return load_config(config_file(cfg))
    url_value = _validate_base_url(url)
    if profile.model_env:
        check_name(profile.model_env)
    if profile.base_url_env:
        check_name(profile.base_url_env)
    toml_changes = {}
    if profile.model_env:
        set_env(cfg, profile.model_env, model_value)
    else:
        toml_changes[("models", name, "model")] = model_value
    if profile.base_url_env:
        set_env(cfg, profile.base_url_env, url_value)
    else:
        toml_changes[("models", name, "base_url")] = url_value or None
    if audio is not None and profile.supports_audio_transport:
        toml_changes[("models", name, "audio")] = bool(audio)
    if toml_changes:
        return update_config(cfg, toml_changes)
    return load_config(config_file(cfg))


def set_profile_model(cfg: AppConfig, name: str, model: str) -> AppConfig:
    """型号：档案设置了 model_env 时写进 .env（优先于 config.toml），否则写进 config.toml。"""
    profile = cfg.profile(name)
    value = clean_value(model)
    if profile.model_env:
        set_env(cfg, profile.model_env, value)
        return load_config(config_file(cfg))
    return update_config(cfg, {("models", name, "model"): value})


def set_profile_base_url(cfg: AppConfig, name: str, url: str) -> AppConfig:
    """接口地址：留空时按适配器默认行为处理（非 OpenAI 兼容档案需填写 /v1）。设了 base_url_env 写 .env，否则写 config.toml。"""
    profile = cfg.profile(name)
    value = _validate_base_url(url)
    if profile.base_url_env:
        set_env(cfg, profile.base_url_env, value)
        return load_config(config_file(cfg))
    return update_config(cfg, {("models", name, "base_url"): value or None})


GEMINI_ACCESS_MODES = {
    "relay": {"adapter": "openai_compat", "structured": "json_object"},  # 中转站：OpenAI 兼容 /v1
    "official": {"adapter": "gemini", "structured": "native"},  # Google 官方直连：原生 /v1beta
}


def is_gemini_profile(profile: ModelProfile) -> bool:
    """是不是 Gemini 类 API 档案（名称/型号/地址里带 gemini 或 googleapis，或已经在用原生适配器）。"""
    if profile.is_harness:
        return False
    text = " ".join((profile.name, profile.model, profile.base_url or "")).lower()
    return profile.adapter == "gemini" or "gemini" in text or "googleapis.com" in text


def _options_insert_stream(options: Any) -> None:
    """在 options 表开头插入默认 stream=true；插在表尾的注释（属于下一个表）之前。"""
    stream = tomlkit.item(True)
    stream.comment("流式请求：中转站前面有 Cloudflare 时，长请求不会因 120 秒等待上限返回 524")
    if isinstance(options, tomlkit.items.InlineTable):
        options["stream"] = stream
        return
    body = getattr(getattr(options, "value", None), "_body", None)
    if isinstance(body, list):
        body[:] = [(key, value) for key, value in body if not (key is None and type(value).__name__ == "Null")]
        body.insert(0, (tomlkit.key("stream"), stream))
        return
    options["stream"] = stream


def set_gemini_access(cfg: AppConfig, name: str, mode: str) -> AppConfig:
    """切换 Gemini 类档案的接入方式，保留 config.toml 的注释和顺序。

    - relay：adapter=openai_compat、structured=json_object；只在 options 里没有 stream 时补
      stream=true（带示例注释），用户自己设置的 stream 值不覆盖；
    - official：adapter=gemini、structured=native；只删中转站默认的 options.stream=true，
      stream=false 的用户设置保留。options 表和其中被注释掉的自定义项都不删除；
    - 已经是目标 adapter 且 structured 也一致时直接返回，不写盘（重复点“切换”是幂等的）。
    其他档案和 config.example.toml 的默认值都不动。
    """
    if mode not in GEMINI_ACCESS_MODES:
        raise ConfigError("接入方式只能是 relay（中转站）或 official（Google 官方直连）")
    profile = cfg.profile(name)
    if not is_gemini_profile(profile):
        raise ConfigError(f"「{name}」不是 Gemini 类档案，不能切换接入方式")
    values = GEMINI_ACCESS_MODES[mode]
    if profile.adapter == values["adapter"]:
        if profile.structured == values["structured"]:
            return cfg  # 已经是这个接入方式：不覆盖用户选项
    path = config_file(cfg)
    doc = tomlkit.parse(path.read_text(encoding="utf-8"))
    models = doc.get("models")
    table = models.get(name) if models is not None else None
    if table is None:
        raise ConfigError(f"config.toml 里没有 [models.{name}]")
    table["adapter"] = values["adapter"]
    table["structured"] = values["structured"]
    options = table.get("options")
    if mode == "official":
        if options is not None:
            stream = options.get("stream")
            if stream is not None and bool(getattr(stream, "value", stream)):
                options.pop("stream", None)
        # 空的 [models.gemini.options] 也保留：里面可能有用户写的注释或被注释掉的备用项
    elif options is None or options.get("stream") is None:
        if options is None:
            options = tomlkit.table()
            table["options"] = options
        _options_insert_stream(options)
    return _save_document(cfg, doc)


# ---------- .env 与密钥 ----------


def env_file(cfg: AppConfig) -> Path:
    return cfg.root / ".env"


def set_env(cfg: AppConfig, name: str, value: str) -> None:
    """修改 .env 里的一项（没有就追加；值为空表示清空），其余行原样保留，并同步当前进程的环境变量。"""
    check_name(name)
    value = clean_value(value)
    path = env_file(cfg)
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(name)}\s*=")
    matches = [index for index, line in enumerate(lines) if pattern.match(line)]
    line = f"{name}={_quoted(value)}"
    if matches:  # 改第一行，重复的其余几行去掉
        first = matches[0]
        lines = [line if index == first else text for index, text in enumerate(lines) if index not in matches[1:]]
    else:
        lines.append(line)
    # 原子替换 .env，避免写入中断或并发读取看到半截内容
    fd, temp = tempfile.mkstemp(prefix=".env-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as file:
            file.write("\n".join(lines) + "\n")
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)
    if value:
        os.environ[name] = value
    else:
        os.environ.pop(name, None)


def _quoted(value: str) -> str:
    """含空格、#、引号时按 python-dotenv 的规则加双引号，否则原样写。"""
    if not _NEEDS_QUOTES.search(value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def key_names(cfg: AppConfig) -> list[str]:
    return sorted({profile.api_key_env for profile in cfg.models.values() if profile.api_key_env})


def env_keys(cfg: AppConfig) -> list[str]:
    """.env 里填了值的密钥（只返回变量名）。"""
    values = dotenv_values(env_file(cfg)) if env_file(cfg).is_file() else {}
    return [name for name in key_names(cfg) if (values.get(name) or "").strip()]


def save_key(cfg: AppConfig, name: str, value: str) -> None:
    """密钥存进凭据管理器；.env 里同名的旧值清空。"""
    if name not in key_names(cfg):
        raise ConfigError(f"没有哪个模型档案使用密钥 {name}")
    set_secret(name, value)
    if name in env_keys(cfg):
        set_env(cfg, name, "")


def move_env_keys(cfg: AppConfig) -> list[str]:
    """把 .env 里各档案的密钥移到凭据管理器，返回移了哪些（变量名）。由使用者在设置页点击执行。"""
    values = dotenv_values(env_file(cfg))
    moved = []
    for name in env_keys(cfg):
        set_secret(name, str(values[name]))
        set_env(cfg, name, "")
        moved.append(name)
    return moved
