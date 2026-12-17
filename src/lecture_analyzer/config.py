"""配置加载：config.toml（路径、转写、步骤分配、模型档案、本机 Harness 渠道）+ .env（密钥）。

两套体系：
- [models.<name>] 只放 API / 中转站档案（ModelProfile）；
- [harnesses.<name>] 放本机 Harness 工具（HarnessChannel）。
引用统一经 resolve_target 解析：支持 harness:<name>、model:<name> 与裸名；两套不得重名。
旧 v0.5.x 的 [models.x] adapter="harness" 只读兼容：内存里提升为 HarnessChannel（不写盘），
设置页提供显式一键迁移（见 config_edit.migrate_legacy_harnesses）。
"""

from __future__ import annotations

import logging
import os
import threading
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from dotenv import dotenv_values
from pydantic import BaseModel, Field, ValidationError

from .credentials import is_valid_name
from .llm.base import Effort, HarnessChannel, ModelProfile

_LOG = logging.getLogger(__name__)

CONFIG_ENV = "LEC_CONFIG"
DEFAULT_CONFIG_NAME = "config.toml"

# ---------- .env 热重载状态（C-10） ----------
# 注入状态按 .env 的规范路径（配置根目录）分别记录：多书库、切换书库时互不串。
# injected：上次由这份 .env 注入的键值；originals：每个键首次覆盖前的原值（None 表示原来没有）。
_ENV_LOCK = threading.RLock()
_ENV_STATE: dict[Path, dict[str, dict[str, Any]]] = {}
_ACTIVE_ENV_PATH: Path | None = None


def _revoke_env_record(env_path: Path) -> None:
    """撤销某份 .env 仍由程序持有的注入：当前值等于当初注入的值时恢复原值（原值 None 则 pop）。

    调用方必须已持有 _ENV_LOCK。当前值已被别处改过时不擅自动它。
    """
    record = _ENV_STATE.pop(env_path, None)
    if not record:
        return
    injected: dict[str, str] = record.get("injected") or {}
    originals: dict[str, str | None] = record.get("originals") or {}
    for key, value in injected.items():
        if os.environ.get(key) == value:
            original = originals.get(key)
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original


def _reset_env_state() -> None:
    """撤销仍由程序持有的注入，并清空 .env 注入记录与「当前 .env」（测试隔离用）。"""
    global _ACTIVE_ENV_PATH
    with _ENV_LOCK:
        for env_path in list(_ENV_STATE):
            _revoke_env_record(env_path)
        _ENV_STATE.clear()
        _ACTIVE_ENV_PATH = None

# 各步骤对模型能力的要求
STEP_REQUIREMENTS: dict[str, tuple[str, ...]] = {
    "page_digest": ("vision",),
}


class ConfigError(ValueError):
    """配置缺失或不一致。"""


class PathsConfig(BaseModel):
    data_dir: Path = Path("data")


class AsrConfig(BaseModel):
    backend: Literal["auto", "funasr", "qwen3", "llm"] = "auto"  # auto：按课程的授课语言选本地模型
    funasr_preset: str = "paraformer"
    qwen3_size: str = "1.7b"
    model_hub: Literal["modelscope", "huggingface"] = "modelscope"
    device: str = "auto"  # auto：有可用的 NVIDIA 显卡就用 cuda:0，否则用 CPU；也可以写死 cuda:0 / cpu
    model_dir: str = ""  # 本地模型的下载位置（相对配置文件所在目录）；不填用 ModelScope 默认的缓存目录
    llm_profile: str = "gemini"
    chunk_minutes: float = 10
    llm_workers: int = 3  # 大模型转写时同时转写几片；1 表示串行（中转站限流时调小）
    llm_alternates: list[str] = []  # 切到最短仍被拦截的片段依次换用的型号（同一档案、同一接口）
    fallback: str = "auto"  # 换型号、对半切之后仍被拦截的片段用什么补转：auto / none / 具体方案


class MemoryConfig(BaseModel):
    """课程记忆与总复习的输入预算（token）；实际预算还受所选模型的上下文上限约束。"""

    integrate_budget: int = 60_000
    recent_lectures: int = 2  # 整合时带入最近几讲的笔记摘要
    review_budget: int = 60_000
    review_workers: int = 2  # 总复习同时生成几章；1 表示串行（中转站限流时调小）


class MaterialsConfig(BaseModel):
    """课程资料（课件、教材、试题……）的处理。"""

    digest_workers: int = 4  # 逐页识别时同时发出的请求数
    digest_batch: int = 6  # 每次请求识别几页


class ScoringConfig(BaseModel):
    """考点打分的权重；signals、materials 只写要改的项，其余用默认值（见 pipeline/scoring.py）。"""

    signals: dict[str, float] = {}  # 课堂信号类型 → 权重（乘以强度）
    materials: dict[str, float] = {}  # 资料类型 → 权重（乘以分值系数）
    per_extra_lecture: float = 2  # 每多在一讲出现
    per_10_minutes: float = 1  # 每讲 10 分钟
    max_minutes_bonus: float = 3
    review_lecture: float = 3  # 在复习课里出现
    class_and_material: float = 3  # 课堂和资料里都出现
    max_score_factor: float = 2  # 题目分值系数的上限
    question_type_fit: float = 6  # 题型匹配：权重 × 知识点适合的各题型在考试方案里的分值占比之和（最多算 1）


class ExamPlanConfig(BaseModel):
    """考试方案（先于知识点分析）。分析来源讲的转写时只送和考试有关的部分：开头若干分钟，加上提到考试、题型、
    分值等关键词的句子前后各若干分钟。"""

    auto_confirm: bool = False  # 分析出方案后直接采用，不停下来等用户确认
    lead_minutes: float = 40
    window_minutes: float = 2
    budget: int = 40_000  # 分析请求的输入上限（token），还受模型上下文约束


class ReportConfig(BaseModel):
    """考前报告一律用中文写（M4 修订）；旧配置里的 language、disagreement_gap 两项读取时忽略。"""

    top_n: int = 15  # 每个模型排出前几个考点
    max_models: int = 4  # 一次报告最多用几个模型
    budget: int = 80_000  # 每次请求的输入上限（token），还受模型上下文约束


# 新增的步骤在 config.toml 里没写时的默认档案和推理强度，老配置不用改也能用；
# 课件匹配（match）没写时与页面识别（page_digest）用同一个档案，问答检索（qa_retrieve）没写时与课件匹配相同
DEFAULT_STEPS = {"integrate": "claude", "review": "claude", "material": "claude", "report": "claude", "qa": "claude"}
DEFAULT_EFFORT: dict[str, Effort] = {
    "integrate": "medium", "review": "medium", "match": "low", "material": "medium", "report": "high",
    "qa_retrieve": "low", "qa": "medium", "exam_plan": "medium",
}


class AppConfig(BaseModel):
    root: Path = Path(".")  # 配置文件所在目录，相对路径以它为基准
    source: Path | None = None  # 读取的配置文件（后台任务的子进程用它重新读取配置）
    paths: PathsConfig = PathsConfig()
    asr: AsrConfig = AsrConfig()
    memory: MemoryConfig = MemoryConfig()
    materials: MaterialsConfig = MaterialsConfig()
    scoring: ScoringConfig = ScoringConfig()
    report: ReportConfig = ReportConfig()
    exam_plan: ExamPlanConfig = ExamPlanConfig()
    models: dict[str, ModelProfile] = {}
    harnesses: dict[str, HarnessChannel] = {}
    legacy_harness_models: set[str] = Field(default_factory=set)  # 从旧 [models.x] adapter="harness" 提升而来
    steps: dict[str, str] = {}
    effort: dict[str, Effort] = {}

    @property
    def data_dir(self) -> Path:
        path = self.paths.data_dir
        return path if path.is_absolute() else (self.root / path).resolve()

    @property
    def model_dir(self) -> Path | None:
        if not self.asr.model_dir.strip():
            return None
        path = Path(self.asr.model_dir.strip())
        return path if path.is_absolute() else (self.root / path).resolve()

    def profile(self, name: str) -> ModelProfile:
        """取 API / 中转站档案（[models]）；本机 Harness 渠道请用 channel() 或 resolve_target()。"""
        try:
            return self.models[name]
        except KeyError:
            if name in self.harnesses:
                raise ConfigError(
                    f"「{name}」是本机 Harness 渠道，请引用为 harness:{name}"
                ) from None
            raise ConfigError(f"config.toml 里没有名为「{name}」的模型档案") from None

    def channel(self, name: str) -> HarnessChannel:
        """取本机 Harness 渠道（[harnesses]）。"""
        try:
            return self.harnesses[name]
        except KeyError:
            raise ConfigError(f"config.toml 里没有名为「{name}」的 Harness 渠道") from None

    def resolve_target(self, ref: str) -> ModelProfile | HarnessChannel:
        """把引用解析成模型档案或 Harness 渠道：支持 harness:<name>、model:<name> 与裸名。"""
        text = (ref or "").strip()
        if not text:
            raise ConfigError("没有指定模型档案或 Harness 渠道")
        target = _find_target(text, self.models, self.harnesses)
        if target is not None:
            return target
        if text.startswith("harness:"):
            raise ConfigError(f"config.toml 里没有名为「{text[len('harness:'):]}」的 Harness 渠道")
        if text.startswith("model:"):
            raise ConfigError(f"config.toml 里没有名为「{text[len('model:'):]}」的模型档案")
        if text in self.models and text in self.harnesses:
            raise ConfigError(
                f"「{text}」在 [models] 与 [harnesses] 里重名，请改写为 harness:{text} 或 model:{text}"
            )
        raise ConfigError(f"config.toml 里没有名为「{text}」的模型档案或 Harness 渠道")

    def _resolve_optional_target(self, ref: str) -> ModelProfile | HarnessChannel | None:
        text = (ref or "").strip()
        if not text:
            return None
        try:
            return self.resolve_target(text)
        except ConfigError:
            return None

    def profile_for_step(self, step: str, override: str | None = None) -> ModelProfile | HarnessChannel:
        """取某一步要用的目标（命令行 --model 优先），并检查能力是否满足；兼容旧调用名。"""
        return self.target_for_step(step, override)

    def target_for_step(self, step: str, override: str | None = None) -> ModelProfile | HarnessChannel:
        name = override or self.steps.get(step)
        if not name:
            raise ConfigError(f"[steps] 没有为「{step}」指定模型档案")
        target = self.resolve_target(name)
        missing = _missing_capabilities(step, target)
        if missing:
            raise ConfigError(f"步骤「{step}」需要模型能力 {', '.join(missing)}，档案「{name}」不具备")
        return target

    def effort_for_step(self, step: str) -> Effort | None:
        return self.effort.get(step)

    def check(self) -> list[str]:
        """不发请求，只检查配置本身的问题。"""
        problems: list[str] = []
        for name in sorted(set(self.models) & set(self.harnesses)):
            problems.append(
                f"「{name}」同时出现在 [models] 和 [harnesses]，请改写为 harness:{name} 或 model:{name}"
            )
        for step, name in self.steps.items():
            try:
                target = self.resolve_target(name)
            except ConfigError as exc:
                problems.append(str(exc))
                continue
            if not target.is_configured:
                problems.append(f"步骤「{step}」使用的档案「{name}」还没有填写 model")
            elif isinstance(target, ModelProfile) and target.missing_base_url:
                problems.append(f"步骤「{step}」使用的档案「{name}」是 OpenAI 兼容接口但还没有填写接口地址（/v1）")
            missing = _missing_capabilities(step, target)
            if missing:
                problems.append(f"步骤「{step}」需要 {', '.join(missing)}，档案「{name}」不具备")
        if self.asr.backend == "llm":
            target = self._resolve_optional_target(self.asr.llm_profile)
            if target is None:
                problems.append(f"[asr] llm_profile 指向的档案「{self.asr.llm_profile}」不存在")
            elif not target.can_transcribe_audio:
                problems.append(f"[asr] llm_profile 档案「{target.name}」不支持音频输入（audio = false）")
            elif isinstance(target, ModelProfile) and target.missing_base_url:
                problems.append(f"[asr] llm_profile 档案「{target.name}」还没有填写接口地址（/v1）")
        for name, profile in self.models.items():
            for field_name in ("api_key_env", "model_env", "base_url_env"):
                env_name = getattr(profile, field_name)
                if env_name and not is_valid_name(env_name):
                    problems.append(
                        f"档案「{name}」的 {field_name}（{env_name}）格式不合法：只能用大写字母、数字和下划线"
                    )
        for name, channel in self.harnesses.items():
            from .llm.harness.discovery import get_harness_spec, supported_harnesses

            if not channel.harness_kind or get_harness_spec(channel.harness_kind) is None:
                problems.append(
                    f"渠道「{name}」的 harness 无效（可选：{' / '.join(supported_harnesses())}）"
                )
            if channel.harness_command.lower().endswith(".ps1"):
                problems.append(f"渠道「{name}」的 command 不支持 .ps1，请改填 .exe 或 .cmd")
            if channel.harness_kind == "custom-acp" and not channel.harness_command:
                problems.append(f"渠道「{name}」的自定义 ACP 需要填写 command")
            if channel.max_concurrency < 1:
                problems.append(f"渠道「{name}」的 max_concurrency 必须是正整数")
        for name, profile in self.models.items():
            wanted = str(profile.options.get("fallback") or "").strip()
            if not wanted:
                continue
            target = self._resolve_optional_target(wanted)
            if target is None:
                problems.append(f"档案「{name}」的备用模型「{wanted}」不存在（拒答时不会自动换模型）")
            elif not target.is_configured:
                problems.append(f"档案「{name}」的备用模型「{wanted}」还没有填写 model（拒答时不会自动换模型）")
        for name, channel in self.harnesses.items():
            wanted = (channel.fallback or "").strip()
            if not wanted:
                continue
            target = self._resolve_optional_target(wanted)
            if target is None:
                problems.append(f"渠道「{name}」的备用模型「{wanted}」不存在（拒答时不会自动换模型）")
            elif not target.is_configured:
                problems.append(f"渠道「{name}」的备用模型「{wanted}」还没有填写 model（拒答时不会自动换模型）")
        return problems


def _missing_capabilities(step: str, target: ModelProfile | HarnessChannel) -> list[str]:
    return [cap for cap in STEP_REQUIREMENTS.get(step, ()) if not getattr(target, cap)]


def _find_target(
    ref: str,
    models: dict[str, ModelProfile],
    harnesses: dict[str, HarnessChannel],
) -> ModelProfile | HarnessChannel | None:
    """按 resolve_target 的规则查找目标；找不到或两套重名时返回 None（提示由调用方给出）。"""
    text = (ref or "").strip()
    if not text:
        return None
    if text.startswith("harness:"):
        return harnesses.get(text[len("harness:"):])
    if text.startswith("model:"):
        return models.get(text[len("model:"):])
    in_models = text in models
    in_harnesses = text in harnesses
    if in_harnesses and in_models:
        return None  # 重名：裸名歧义，必须写 harness: / model: 前缀（check() 会报出）
    if in_harnesses:
        return harnesses[text]
    if in_models:
        return models[text]
    return None


def find_config_path(explicit: Path | None = None) -> Path:
    """查找顺序：命令行参数 > 环境变量 LEC_CONFIG > 当前目录的 config.toml > 桌面程序选定的书库文件夹。"""
    from .apphome import saved_home

    env_value = os.environ.get(CONFIG_ENV)
    home = saved_home()
    candidates = (explicit, Path(env_value) if env_value else None, Path(DEFAULT_CONFIG_NAME),
                  home / DEFAULT_CONFIG_NAME if home else None)
    for candidate in candidates:
        if candidate is not None and candidate.is_file():
            return candidate.resolve()
    raise ConfigError("找不到配置文件：请把 config.example.toml 复制为 config.toml，或用 --config 指定；"
                      "安装版请先打开「课程书架」完成首次设置")


def load_env_file(path: Path) -> None:
    """读取 .env：填了值的项覆盖进程里已有的同名环境变量，空项忽略；并回收上次注入、这次删除或置空的项。

    注入状态按 .env 的规范路径分别记录（多书库、切换书库时互不串），全部读写在一把模块锁内完成：
    - 切换到另一份 .env（另一个配置根）时，先撤销上一个根仍由程序持有的注入（当前值等于当初注入的值
      才恢复原值，原值 None 则 pop），再注入新根的值：环境里同一时刻只保留当前配置根的注入；
    - 上次由这份 .env 注入、这次已删除或置空的键：当前值仍等于当初注入的值时，恢复首次覆盖前的原值
      （原值为 None 时直接 pop）；当前值已被别处改过时不擅自动它，只停止跟踪；
    - 注入新值（非空）并记录首次覆盖前的原值。
    项目配置优先：例如在 Claude Code 里运行时，它自己设置的 ANTHROPIC_BASE_URL（官方地址）
    不应盖过 .env 里的中转地址和中转密钥；而 .env 里留空的项也不应清掉已有的有效值。
    """
    global _ACTIVE_ENV_PATH
    env_path = Path(path).resolve()
    try:
        items = dict(dotenv_values(env_path))
    except UnicodeDecodeError as exc:
        raise ConfigError(f"环境变量文件 {env_path} 不是 UTF-8 编码，请用 UTF-8 另存：{exc}") from exc
    except OSError as exc:
        raise ConfigError(f"无法读取环境变量文件 {env_path}：{exc}") from exc
    with _ENV_LOCK:
        # 切换配置根：先撤销上一个根仍由程序持有的注入（当前值等于注入值才恢复原值，
        # 原值 None 则 pop），再注入新根的值；环境里同一时刻只保留当前配置根的注入。
        if _ACTIVE_ENV_PATH is not None and _ACTIVE_ENV_PATH != env_path:
            _revoke_env_record(_ACTIVE_ENV_PATH)
        record = _ENV_STATE.setdefault(env_path, {"injected": {}, "originals": {}})
        injected: dict[str, str] = record["injected"]
        originals: dict[str, str | None] = record["originals"]
        # 1) 回收：上次注入过、这次已删除或置空的键
        for key in list(injected):
            if items.get(key):
                continue
            if os.environ.get(key) == injected[key]:
                original = originals.get(key)
                if original is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = original
            injected.pop(key, None)
            originals.pop(key, None)
        # 2) 注入新值（空项忽略，也不清掉系统里已有的值）
        for key, value in items.items():
            if not value:
                continue
            if key not in originals:
                originals[key] = os.environ.get(key)
            os.environ[key] = value
            injected[key] = value
        if not injected:
            _ENV_STATE.pop(env_path, None)
        _ACTIVE_ENV_PATH = env_path


def env_origin(name: str, env_path: Path | None = None) -> str:
    """变量名的来源：'dotenv'（.env 有非空值）/ 'dotenv_empty'（.env 显式为空）/ 'system' / ''（未设置）。

    env_path 缺省用最近一次 load_env_file 的那份 .env（与其配置根目录一致）。
    """
    if not name:
        return ""
    target = Path(env_path).resolve() if env_path is not None else _ACTIVE_ENV_PATH
    in_dotenv = False
    dotenv_value: Any = None
    if target is not None:
        try:
            values = dotenv_values(target) if target.is_file() else {}
        except (OSError, UnicodeDecodeError):
            values = {}
        if name in values:
            in_dotenv = True
            dotenv_value = values.get(name)
    if in_dotenv:
        return "dotenv" if str(dotenv_value or "").strip() else "dotenv_empty"
    return "system" if os.environ.get(name, "").strip() else ""


@dataclass(frozen=True)
class Source:
    """一个字段的配置来源（C-11）：只含来源类型、变量名与界面文案，不包含值。"""

    kind: str  # credential / dotenv / system_env / toml / sdk_env / default / local_free / unset
    var: str = ""
    label: str = ""


_SDK_BASE_URL_VARS = {
    "anthropic": "ANTHROPIC_BASE_URL",
    "gemini": "GOOGLE_GEMINI_BASE_URL",
    "openai_compat": "OPENAI_BASE_URL",
}


def _env_field_source(name: str, env_path: Path | None) -> Source | None:
    """环境变量提供值（或 .env 显式清空）时返回来源；完全未设置返回 None。"""
    if not name:
        return None
    origin = env_origin(name, env_path)
    if origin == "dotenv":
        return Source("dotenv", name, f".env 的 {name}")
    if os.environ.get(name, "").strip():
        # .env 为空但系统环境变量有值（load_env_file 不覆盖空项）：系统值仍在生效
        return Source("system_env", name, f"系统环境变量 {name}")
    if origin == "dotenv_empty":
        return Source("dotenv", name, f".env 的 {name}（已清空）")
    return None


def field_sources(
    target: ModelProfile | HarnessChannel, env_path: Path | None = None
) -> dict[str, Source]:
    """C-11：显示 model / base_url / api_key 三个字段各来自哪里（只返回变量名与来源，不返回值）。"""
    if isinstance(target, HarnessChannel):
        return {
            "model": Source("toml", "", "config.toml") if target.model.strip() else Source("unset", "", "未设置"),
            "base_url": Source("unset", "", "本机 Harness 不需要接口地址"),
            "api_key": Source("unset", "", "本机 Harness 复用本地登录"),
        }
    profile = target

    model_source: Source | None = None
    if profile.model_env:
        model_source = _env_field_source(profile.model_env, env_path)
    if model_source is None:
        model_source = Source("toml", "", "config.toml") if profile.model.strip() else Source("unset", "", "未设置")

    url_source: Source | None = None
    if profile.base_url_env:
        url_source = _env_field_source(profile.base_url_env, env_path)
    if url_source is None:
        if (profile.base_url or "").strip():
            url_source = Source("toml", "", "config.toml")
        else:
            # SDK 自己读取的环境变量；口径与 request_url / endpoint_label 一致
            sdk_var = _SDK_BASE_URL_VARS.get(profile.adapter, "")
            sdk_source = _env_field_source(sdk_var, env_path) if sdk_var else None
            if sdk_source is not None and not sdk_source.label.endswith("（已清空）"):
                if sdk_source.kind == "system_env":
                    url_source = Source("sdk_env", sdk_var, f"系统环境变量 {sdk_var}（SDK 读取）")
                else:
                    url_source = Source("dotenv", sdk_var, f".env 的 {sdk_var}（SDK 读取）")
            elif profile.adapter == "anthropic":
                url_source = Source("default", "", "默认：Anthropic 官方")
            elif profile.adapter == "gemini":
                url_source = Source("default", "", "默认：Google 官方")
            elif profile.requires_explicit_base_url:
                url_source = Source("unset", "", "未填（需填中转 /v1 地址）")
            else:
                url_source = Source("default", "", "默认：OpenAI 官方 (api.openai.com)")

    key_var = profile.api_key_env
    if not key_var:
        key_source = (
            Source("local_free", "", "不需要密钥") if profile.allows_empty_api_key
            else Source("unset", "", "未设置密钥变量")
        )
    elif not is_valid_name(key_var):
        key_source = Source("unset", key_var, "变量名不合法")
    else:
        from .credentials import stored

        if stored(key_var):
            key_source = Source("credential", key_var, "凭据管理器")
        else:
            env_source = _env_field_source(key_var, env_path)
            if env_source is not None:
                key_source = env_source
            elif profile.allows_empty_api_key:
                if profile.is_local_endpoint:
                    key_source = Source("local_free", key_var, "本机免密（可选填）")
                else:
                    key_source = Source("local_free", key_var, "免密（allow_empty_key）")
            else:
                key_source = Source("unset", key_var, "未设置")

    return {"model": model_source, "base_url": url_source, "api_key": key_source}


def _apply_model_env(profile: ModelProfile, env_path: Path | None = None) -> ModelProfile:
    """model_env 三态（C-11）：环境有非空值就用它；.env 显式为空按空处理；变量未设置才沿用 config.toml。"""
    if not profile.model_env:
        return profile
    value = os.environ.get(profile.model_env, "").strip()
    if value:
        return profile.model_copy(update={"model": value})
    if env_origin(profile.model_env, env_path) == "dotenv_empty":
        return profile.model_copy(update={"model": ""})
    return profile


MAX_FALLBACK_DEPTH = 3  # 拒答自动轮换最多往下几层（防止档案互相指向对方）


def _with_fallback(
    target: ModelProfile | HarnessChannel,
    resolver: Callable[[str], ModelProfile | HarnessChannel | None],
    seen: frozenset[int],
    depth: int,
) -> ModelProfile | HarnessChannel:
    """把 options.fallback（或渠道的 fallback 字段）解析成目标对象，供 FallbackProvider 使用。

    引用写法与 resolve_target 一致（裸名 / harness:x / model:x）；名字写错、指向自己没有填型号的档案、
    或者几个档案互相指向时，就当没有备用档案（不报错，照常能跑）。seen 记的是目标对象 id，
    因此「x 指向 harness:x」这类不同写法指向同一个对象时同样能被识别为自指/环。
    """
    wanted = str((target.options or {}).get("fallback") or "").strip()
    if not wanted or depth >= MAX_FALLBACK_DEPTH:
        return target
    next_target = resolver(wanted)
    if next_target is None or not next_target.is_configured:
        return target
    if id(next_target) == id(target) or id(next_target) in seen:
        return target
    chained = _with_fallback(next_target, resolver, seen | {id(target)}, depth + 1)
    return target.model_copy(update={"fallback_profile": chained})


def _normalize_harness_values(values: dict) -> dict:
    """把 [harnesses.<name>] 的原始字段转成 HarnessChannel 构造参数（扁平字段，其余归入 extra_options）。

    没写 workspace_access 时按安全默认值：只有 claude-code（唯一具备工具级只读沙箱）默认开启。
    """
    known = {
        "harness", "model", "command", "args", "vision", "audio", "structured", "supports_effort",
        "max_context", "max_output", "tokens_per_char", "timeout_s", "session_mode", "workspace_access",
        "fallback", "fallback_on_quota", "pool_max_processes", "idle_timeout_s", "extract_session",
        "cleanup_conversation", "env", "max_concurrency", "max_retries", "ignore_user_config", "stream_idle_s",
        "isolate_user_config",
    }
    result = {key: value for key, value in values.items() if key in known}
    if "workspace_access" not in result:
        result["workspace_access"] = str(result.get("harness") or "").strip().lower() == "claude-code"
    extra = {key: value for key, value in values.items() if key not in known}
    if extra:
        result["extra_options"] = extra
    return result


def _promote_legacy_harness(name: str, values: dict) -> HarnessChannel:
    """旧 [models.x] adapter="harness" 档案在内存里提升为 HarnessChannel（不写盘）。

    旧格式不再实例化为 ModelProfile（ModelProfile 已是纯 API 类型），直接把能力字段与 options
    拍平成一个 dict，丢掉 API 字段后交给 _normalize_harness_values，与 [harnesses.*] 的解析
    共用同一份字段表，避免两处维护。
    """
    options = dict(values.get("options") or {})
    flat: dict[str, Any] = dict(options)
    flat["harness"] = str(options.get("harness") or "").strip().lower()
    flat.update({
        "model": values.get("model", ""),
        "vision": values.get("vision", False),
        "audio": values.get("audio", False),
        "structured": values.get("structured", "prompt"),
        "supports_effort": values.get("supports_effort", False),
        "max_context": values.get("max_context", 128_000),
        "max_output": values.get("max_output", 16_000),
        "tokens_per_char": values.get("tokens_per_char", 1.0),
        "timeout_s": values.get("timeout_s", 600.0),
    })
    for api_field in (
        "adapter", "api_key_env", "base_url_env", "model_env", "base_url",
        "price_in", "price_out", "price_cache_read",
    ):
        flat.pop(api_field, None)
    env = flat.get("env")
    if env is not None and not isinstance(env, dict):
        flat["env"] = {}
    return HarnessChannel(name=name, **_normalize_harness_values(flat))


def _log_structured_alias(label: str, target: ModelProfile | HarnessChannel) -> None:
    """C-7：档案写的 structured 是兼容别名（实际按另一种方式发送）时记一条告警日志。"""
    from .llm.base import effective_structured

    effective = effective_structured(target)
    if target.structured != effective:
        _LOG.warning(
            "%s 的 structured=%s 实际按 %s 发送（cap.structured_alias）：建议改为 %s",
            label, target.structured, effective, effective,
        )


def load_config(path: Path | None = None) -> AppConfig:
    config_path = find_config_path(path)
    load_env_file(config_path.parent / ".env")
    try:
        with config_path.open("rb") as f:
            raw = tomllib.load(f)
        models: dict[str, ModelProfile] = {}
        harnesses = {
            name: HarnessChannel(name=name, **_normalize_harness_values(values))
            for name, values in raw.get("harnesses", {}).items()
        }
        legacy: set[str] = set()
        for name, values in raw.get("models", {}).items():
            if str(values.get("adapter") or "") == "harness":
                # 旧格式不再滞留 cfg.models：直接提升为 HarnessChannel（不写盘）
                harnesses.setdefault(name, _promote_legacy_harness(name, values))
                legacy.add(name)
                continue
            models[name] = _apply_model_env(ModelProfile(name=name, **values), config_path.parent / ".env")
        # 登记所有档案声明过的变量名（仅变量名，不含值），供本机 Harness 子进程清洗环境时剥离中转配置。
        # 旧 [models.x] adapter="harness" 上的 model_env/base_url_env/api_key_env 也一并登记（虽然 API 字段被丢掉）。
        env_names = list(dict.fromkeys(
            str(values.get(field_name) or "")
            for values in raw.get("models", {}).values()
            for field_name in ("api_key_env", "base_url_env", "model_env")
            if str(values.get(field_name) or "")
        ))
        if env_names:
            from .llm.harness.process import register_configured_env_vars

            register_configured_env_vars(env_names)

        # 解析 fallback 全程只用提升后的原始对象，避免第一个字典推导重绑定 models 后，
        # 第二个推导解析到已经带 fallback_profile 的副本，导致环链多绕一层
        models_original = models
        harnesses_original = harnesses
        # C-7：别名（如 anthropic 写 json_schema）照常加载，先记日志告警；issues()/check() 的 hint 属于后续阶段
        for name, profile in models_original.items():
            _log_structured_alias(f"模型档案「{name}」", profile)
        for name, channel in harnesses_original.items():
            _log_structured_alias(f"渠道「{name}」", channel)

        def resolve_ref(text: str) -> ModelProfile | HarnessChannel | None:
            return _find_target(text, models_original, harnesses_original)

        models = {name: _with_fallback(profile, resolve_ref, frozenset(), 0) for name, profile in models_original.items()}
        harnesses = {
            name: _with_fallback(channel, resolve_ref, frozenset(), 0)
            for name, channel in harnesses_original.items()
        }
        steps = {**DEFAULT_STEPS, **raw.get("steps", {})}
        steps.setdefault("match", steps.get("page_digest", "gemini"))
        steps.setdefault("qa_retrieve", steps["match"])
        if "extract" in steps:  # 考试方案（exam_plan）没写时与整理笔记用同一个档案
            steps.setdefault("exam_plan", steps["extract"])
        return AppConfig(
            root=config_path.parent,
            source=config_path,
            paths=raw.get("paths", {}),
            asr=raw.get("asr", {}),
            memory=raw.get("memory", {}),
            materials=raw.get("materials", {}),
            scoring=raw.get("scoring", {}),
            report=raw.get("report", {}),
            exam_plan=raw.get("exam_plan", {}),
            models=models,
            harnesses=harnesses,
            legacy_harness_models=legacy,
            steps=steps,
            effort={**DEFAULT_EFFORT, **raw.get("effort", {})},
        )
    except UnicodeDecodeError as exc:
        raise ConfigError(f"配置文件 {config_path} 不是 UTF-8 编码，请用 UTF-8 另存：{exc}") from exc
    except (ValidationError, tomllib.TOMLDecodeError, OSError, TypeError, AttributeError) as exc:
        raise ConfigError(f"配置文件 {config_path} 有误：\n{exc}") from exc
