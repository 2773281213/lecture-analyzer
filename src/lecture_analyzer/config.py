"""配置加载：config.toml（路径、转写、步骤分配、模型档案、本机 Harness 渠道）+ .env（密钥）。

两套体系：
- [models.<name>] 只放 API / 中转站档案（ModelProfile）；
- [harnesses.<name>] 放本机 Harness 工具（HarnessChannel）。
引用统一经 resolve_target 解析：支持 harness:<name>、model:<name> 与裸名；两套不得重名。
旧 v0.5.x 的 [models.x] adapter="harness" 只读兼容：内存里提升为 HarnessChannel（不写盘），
设置页提供显式一键迁移（见 config_edit.migrate_legacy_harnesses）。
"""

from __future__ import annotations

import difflib
import logging
import os
import threading
import tomllib
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError

from .credentials import is_valid_name
from .llm.base import ApiOptions, Effort, HarnessChannel, ModelProfile, effective_structured
from .llm.error_hints import Issue, diagnose_base_url
from .pipeline.memory import SAFETY_TOKENS

_LOG = logging.getLogger(__name__)

CONFIG_ENV = "LEC_CONFIG"
DEFAULT_CONFIG_NAME = "config.toml"

# ---------- .env 热重载状态（C-10） ----------
# 注入状态按 .env 的规范路径（配置根目录）分别记录：多书库、切换书库时互不串。
# injected：上次由这份 .env 注入的键值；originals：每个键首次覆盖前的原值（None 表示原来没有）。
_ENV_LOCK = threading.RLock()
_ENV_STATE: dict[Path, dict[str, dict[str, Any]]] = {}
_ACTIVE_ENV_PATH: Path | None = None
_ENV_REVISION = 0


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
    global _ACTIVE_ENV_PATH, _ENV_REVISION
    with _ENV_LOCK:
        for env_path in list(_ENV_STATE):
            _revoke_env_record(env_path)
        _ENV_STATE.clear()
        _ACTIVE_ENV_PATH = None
        _ENV_REVISION += 1


def env_revision() -> int:
    """.env 注入状态修订号；探测快照采集期间变化则重采，避免混用两次热重载的密钥/地址。"""
    with _ENV_LOCK:
        return _ENV_REVISION

# 各步骤对模型能力的要求；步骤键的单一来源（dataflow.STEP_ORDER 与 config_edit.STEP_LABELS 使用同一顺序）
STEP_ORDER: tuple[str, ...] = (
    "page_digest", "match", "exam_plan", "extract", "integrate", "review", "material",
    "report", "qa_retrieve", "qa",
)
STEP_REQUIREMENTS: dict[str, tuple[str, ...]] = {
    "page_digest": ("vision",),
}


class ConfigError(ValueError):
    """配置缺失或不一致。"""


class _StrictConfig(BaseModel):
    """所有配置表的基础：未知键一律拒绝（加载时先由 load_config 剥离并给出 hint）。"""

    model_config = ConfigDict(extra="forbid")


class PathsConfig(_StrictConfig):
    data_dir: Path = Path("data")


class AsrConfig(_StrictConfig):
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


class MemoryConfig(_StrictConfig):
    """课程记忆与总复习的输入预算（token）；实际预算还受所选模型的上下文上限约束。"""

    integrate_budget: int = 60_000
    recent_lectures: int = 2  # 整合时带入最近几讲的笔记摘要
    review_budget: int = 60_000
    review_workers: int = 2  # 总复习同时生成几章；1 表示串行（中转站限流时调小）


class MaterialsConfig(_StrictConfig):
    """课程资料（课件、教材、试题……）的处理。"""

    digest_workers: int = 4  # 逐页识别时同时发出的请求数
    digest_batch: int = 6  # 每次请求识别几页


class ScoringConfig(_StrictConfig):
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


class ExamPlanConfig(_StrictConfig):
    """考试方案（先于知识点分析）。分析来源讲的转写时只送和考试有关的部分：开头若干分钟，加上提到考试、题型、
    分值等关键词的句子前后各若干分钟。"""

    auto_confirm: bool = False  # 分析出方案后直接采用，不停下来等用户确认
    lead_minutes: float = 40
    window_minutes: float = 2
    budget: int = 40_000  # 分析请求的输入上限（token），还受模型上下文约束


class ReportConfig(_StrictConfig):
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


class AppConfig(_StrictConfig):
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
    # C-3/C-4：加载阶段产生的 hint / profile_unusable（未知键、被隔离的档案等），由 issues() 合并输出
    load_issues: list[Issue] = Field(default_factory=list)
    # C-3 评审：被隔离档案仍占用名称、命名空间、密钥变量名，并可查回原始诊断
    declared_models: set[str] = Field(default_factory=set)  # 有效模型命名空间（含被隔离的 API 档案）
    declared_harnesses: set[str] = Field(default_factory=set)  # 有效 Harness 命名空间（含旧格式与隔离档案）
    isolated_models: dict[str, Issue] = Field(default_factory=dict)
    isolated_harnesses: dict[str, Issue] = Field(default_factory=dict)
    reserved_api_key_envs: set[str] = Field(default_factory=set)  # 被隔离/无效档案声明过的密钥变量名
    _warned_broken_fallbacks: set[str] = PrivateAttr(default_factory=set)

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

    @property
    def _model_names(self) -> set[str]:
        """模型命名空间：有效字典 + 加载时声明的被隔离档案（评审：隔离后仍占名）。"""
        return set(self.declared_models) | set(self.models)

    @property
    def _harness_names(self) -> set[str]:
        return set(self.declared_harnesses) | set(self.harnesses)

    def profile(self, name: str) -> ModelProfile:
        """取 API / 中转站档案（[models]）；本机 Harness 渠道请用 channel() 或 resolve_target()。"""
        try:
            return self.models[name]
        except KeyError:
            if name in self.isolated_models:
                raise ConfigError(self.isolated_models[name].message) from None
            if name in self._harness_names:
                if name in self.isolated_harnesses:
                    raise ConfigError(self.isolated_harnesses[name].message) from None
                raise ConfigError(
                    f"「{name}」是本机 Harness 渠道，请引用为 harness:{name}"
                ) from None
            raise ConfigError(f"config.toml 里没有名为「{name}」的模型档案") from None

    def channel(self, name: str) -> HarnessChannel:
        """取本机 Harness 渠道（[harnesses]）。"""
        try:
            return self.harnesses[name]
        except KeyError:
            if name in self.isolated_harnesses:
                raise ConfigError(self.isolated_harnesses[name].message) from None
            raise ConfigError(f"config.toml 里没有名为「{name}」的 Harness 渠道") from None

    def resolve_target(self, ref: str) -> ModelProfile | HarnessChannel:
        """把引用解析成模型档案或 Harness 渠道：支持 harness:<name>、model:<name> 与裸名。"""
        text = (ref or "").strip()
        if not text:
            raise ConfigError("没有指定模型档案或 Harness 渠道")
        model_names = self._model_names
        harness_names = self._harness_names
        target = _find_target(
            text, self.models, self.harnesses,
            declared_models=model_names, declared_harnesses=harness_names,
        )
        if target is not None:
            return target
        if text.startswith("harness:"):
            name = text[len("harness:"):]
            isolated = self.isolated_harnesses.get(name)
            if isolated is not None:
                raise ConfigError(isolated.message)
            raise ConfigError(f"config.toml 里没有名为「{name}」的 Harness 渠道")
        if text.startswith("model:"):
            name = text[len("model:"):]
            isolated = self.isolated_models.get(name)
            if isolated is not None:
                raise ConfigError(isolated.message)
            raise ConfigError(f"config.toml 里没有名为「{name}」的模型档案")
        in_models = text in model_names
        in_harnesses = text in harness_names
        if in_models and in_harnesses:
            raise ConfigError(
                f"「{text}」在 [models] 与 [harnesses] 里重名，请改写为 harness:{text} 或 model:{text}"
            )
        isolated = (
            self.isolated_harnesses.get(text) if in_harnesses
            else self.isolated_models.get(text) if in_models else None
        )
        if isolated is not None:
            raise ConfigError(isolated.message)
        raise ConfigError(f"config.toml 里没有名为「{text}」的模型档案或 Harness 渠道")

    def _isolated_ref_issue(self, ref: str) -> Issue | None:
        """引用若指向被隔离档案，返回它的原始诊断（找不到/重名则返回 None）。"""
        text = (ref or "").strip()
        if text.startswith("harness:"):
            return self.isolated_harnesses.get(text[len("harness:"):])
        if text.startswith("model:"):
            return self.isolated_models.get(text[len("model:"):])
        in_models = text in self._model_names
        in_harnesses = text in self._harness_names
        if in_models and in_harnesses:
            return None
        if in_harnesses:
            return self.isolated_harnesses.get(text)
        if in_models:
            return self.isolated_models.get(text)
        return None

    def _resolve_optional_target(self, ref: str) -> ModelProfile | HarnessChannel | None:
        text = (ref or "").strip()
        if not text:
            return None
        try:
            return self.resolve_target(text)
        except ConfigError:
            return None

    def ref_for_target(self, target: ModelProfile | HarnessChannel) -> str:
        """把已取得的目标对象生成无歧义引用：Harness 写 harness:x；API 同名占用时写 model:x。"""
        if isinstance(target, HarnessChannel):
            return f"harness:{target.name}"
        return f"model:{target.name}" if target.name in self._harness_names else target.name

    def ensure_target_usable(self, target: ModelProfile | HarnessChannel, *, ref: str = "") -> None:
        """实际选用目标前检查硬性不可用原因（零/负预算、/chat/completions 地址等；被隔离已由 resolve 报原始诊断）。"""
        issue = _target_budget_issue(target)
        if issue is not None:
            raise ConfigError(issue.message)
        if isinstance(target, ModelProfile):
            for url_issue in diagnose_base_url(target.adapter, target.request_url()):
                if url_issue.level == "profile_unusable":
                    raise ConfigError(url_issue.message)
        if ref and _fallback_ref(target):
            self._warn_broken_fallback(ref)

    def _warn_broken_fallback(self, ref: str) -> None:
        """相关任务里对失效备用链只记一次警告（不影响无关的坏档案与正常任务）。"""
        broken = [i for i in fallback_chain(self, ref)[1] if i.level == "profile_unusable"]
        if not broken:
            return
        message = broken[0].message
        key = f"{ref}|{message}"
        if key in self._warned_broken_fallbacks:
            return
        self._warned_broken_fallbacks.add(key)
        _LOG.warning("%s", message)

    def profile_for_step(self, step: str, override: str | None = None) -> ModelProfile | HarnessChannel:
        """取某一步要用的目标（命令行 --model 优先），并检查能力是否满足；兼容旧调用名。"""
        return self.target_for_step(step, override)

    def target_for_step(self, step: str, override: str | None = None) -> ModelProfile | HarnessChannel:
        name = override or self.steps.get(step)
        if not name:
            raise ConfigError(f"[steps] 没有为「{step}」指定模型档案")
        target = self.resolve_target(name)
        self.ensure_target_usable(target, ref=name)
        missing = _missing_capabilities(step, target)
        if missing:
            raise ConfigError(f"步骤「{step}」需要模型能力 {', '.join(missing)}，档案「{name}」不具备")
        return target

    def effort_for_step(self, step: str) -> Effort | None:
        return self.effort.get(step)

    def issues(self) -> list[Issue]:
        """C-4：返回当前配置的全部问题（加载期 hint、步骤/引用不可用、数值与跨字段建议）。

        级别：parse_error（解析失败时 load_config 直接抛错）、profile_unusable（档案或步骤引用不可用）、
        hint（建议修改，不影响使用）。check() 只取非 hint 的 message，保持旧调用语义不变。
        """
        found: list[Issue] = list(self.load_issues)
        for name in sorted(self._model_names & self._harness_names):
            found.append(Issue(
                "profile_unusable", "config.duplicate_name", name, "name",
                f"「{name}」同时出现在 [models] 和 [harnesses]，请改写为 harness:{name} 或 model:{name}",
            ))
        for step, name in self.steps.items():
            try:
                target = self.resolve_target(name)
            except ConfigError as exc:
                found.append(Issue("profile_unusable", "step.unresolved", name, f"steps.{step}", str(exc)))
                continue
            if not target.is_configured:
                found.append(Issue(
                    "profile_unusable", "step.unconfigured", name, "model",
                    f"步骤「{step}」使用的档案「{name}」还没有填写 model",
                ))
            elif isinstance(target, ModelProfile) and target.missing_base_url:
                found.append(Issue(
                    "profile_unusable", "step.missing_base_url", name, "base_url",
                    f"步骤「{step}」使用的档案「{name}」是 OpenAI 兼容接口但还没有填写接口地址（/v1）",
                ))
            missing = _missing_capabilities(step, target)
            if missing:
                found.append(Issue(
                    "profile_unusable", "step.missing_capability", name, "",
                    f"步骤「{step}」需要 {', '.join(missing)}，档案「{name}」不具备",
                ))
        if self.asr.backend == "llm":
            try:
                target = self.resolve_target(self.asr.llm_profile)
                asr_resolve_error = None
            except ConfigError as exc:
                target = None
                asr_resolve_error = str(exc)
            if target is None:
                message = (
                    asr_resolve_error
                    if asr_resolve_error and "没有名为" not in asr_resolve_error and "重名" not in asr_resolve_error
                    else f"[asr] llm_profile 指向的档案「{self.asr.llm_profile}」不存在"
                )
                found.append(Issue(
                    "profile_unusable", "asr.unresolved", self.asr.llm_profile, "llm_profile", message,
                ))
            elif not target.can_transcribe_audio:
                detail = "当前接入方式不能发送音频" if target.audio else "audio = false"
                found.append(Issue(
                    "profile_unusable", "asr.no_audio", _target_ref(target), "audio",
                    f"[asr] llm_profile 档案「{target.name}」不支持音频输入（{detail}）",
                ))
            elif isinstance(target, ModelProfile) and target.missing_base_url:
                found.append(Issue(
                    "profile_unusable", "asr.missing_base_url", _target_ref(target), "base_url",
                    f"[asr] llm_profile 档案「{target.name}」还没有填写接口地址（/v1）",
                ))
        for name, profile in self.models.items():
            for field_name in ("api_key_env", "model_env", "base_url_env"):
                env_name = getattr(profile, field_name)
                if env_name and not is_valid_name(env_name):
                    found.append(Issue(
                        "profile_unusable", "profile.invalid_env_name", name, field_name,
                        f"档案「{name}」的 {field_name}（{env_name}）格式不合法：只能用大写字母、数字和下划线",
                    ))
        for name, channel in self.harnesses.items():
            from .llm.harness.discovery import get_harness_spec, supported_harnesses

            ref = _target_ref(channel)
            if not channel.harness_kind or get_harness_spec(channel.harness_kind) is None:
                found.append(Issue(
                    "profile_unusable", "harness.invalid_harness", ref, "harness",
                    f"渠道「{name}」的 harness 无效（可选：{' / '.join(supported_harnesses())}）",
                ))
            if channel.harness_command.lower().endswith(".ps1"):
                found.append(Issue(
                    "profile_unusable", "harness.ps1_command", ref, "command",
                    f"渠道「{name}」的 command 不支持 .ps1，请改填 .exe 或 .cmd",
                ))
            if channel.harness_kind == "custom-acp" and not channel.harness_command:
                found.append(Issue(
                    "profile_unusable", "harness.missing_command", ref, "command",
                    f"渠道「{name}」的自定义 ACP 需要填写 command",
                ))
            if channel.max_concurrency < 1:
                found.append(Issue(
                    "profile_unusable", "harness.max_concurrency", ref, "max_concurrency",
                    f"渠道「{name}」的 max_concurrency 必须是正整数",
                ))
        # 备用档案缺失/未填型号：保持旧 check() 的遍历顺序与文案（profile_unusable）
        for name, profile in self.models.items():
            wanted = str(profile.options.get("fallback") or "").strip()
            if not wanted:
                continue
            target = self._resolve_optional_target(wanted)
            if target is None:
                isolated = self._isolated_ref_issue(wanted)
                message = (
                    f"档案「{name}」的备用模型「{wanted}」当前不可用：{isolated.message}"
                    "（拒答时不会自动换模型）"
                    if isolated is not None
                    else f"档案「{name}」的备用模型「{wanted}」不存在（拒答时不会自动换模型）"
                )
                found.append(Issue(
                    "profile_unusable", "fallback.missing", name, "options.fallback", message,
                ))
            elif not target.is_configured:
                found.append(Issue(
                    "profile_unusable", "fallback.unconfigured", name, "options.fallback",
                    f"档案「{name}」的备用模型「{wanted}」还没有填写 model（拒答时不会自动换模型）",
                ))
        for name, channel in self.harnesses.items():
            wanted = (channel.fallback or "").strip()
            if not wanted:
                continue
            target = self._resolve_optional_target(wanted)
            if target is None:
                isolated = self._isolated_ref_issue(wanted)
                message = (
                    f"渠道「{name}」的备用模型「{wanted}」当前不可用：{isolated.message}"
                    "（拒答时不会自动换模型）"
                    if isolated is not None
                    else f"渠道「{name}」的备用模型「{wanted}」不存在（拒答时不会自动换模型）"
                )
                found.append(Issue(
                    "profile_unusable", "fallback.missing", _target_ref(channel), "fallback", message,
                ))
            elif not target.is_configured:
                found.append(Issue(
                    "profile_unusable", "fallback.unconfigured", _target_ref(channel), "fallback",
                    f"渠道「{name}」的备用模型「{wanted}」还没有填写 model（拒答时不会自动换模型）",
                ))
        # 备用链的成环 / 层数 / 能力（hint）；缺失与未填型号已在上面的旧规则里报过，跳过并去重
        seen_fallback: set[tuple[str, str, str, str, str]] = set()
        for ref in (*(f"model:{name}" for name in self.models), *(f"harness:{name}" for name in self.harnesses)):
            for issue in fallback_chain(self, ref)[1]:
                if issue.code in ("fallback.missing", "fallback.unconfigured", "fallback.invalid"):
                    continue
                key = (issue.level, issue.code, issue.target, issue.field, issue.message)
                if key in seen_fallback:
                    continue
                seen_fallback.add(key)
                found.append(issue)
        # 数值与跨字段约束：≤0 已由 Field(gt=0) 在加载时单档案隔离，其余规则都在这里给出
        for target in (*self.models.values(), *self.harnesses.values()):
            ref = _target_ref(target)
            owner = _target_owner(target)
            budget = target.max_context - target.max_output - SAFETY_TOKENS
            budget_issue = _target_budget_issue(target)
            if budget_issue is not None:
                found.append(budget_issue)
            elif budget < 16_000:
                found.append(Issue(
                    "hint", "profile.input_budget_small", ref, "max_output",
                    f"{owner}的输入预算只有 {budget} token（小于 16000，长课会被切得过碎）",
                ))
            idle = target.stream_idle_s
            if idle > target.timeout_s:
                idle_field = "options.stream_idle_s" if isinstance(target, ModelProfile) else "stream_idle_s"
                found.append(Issue(
                    "hint", "profile.stream_idle", ref, idle_field,
                    f"{owner}的 stream_idle_s（{idle:g} 秒）大于 timeout_s（{target.timeout_s:g} 秒），"
                    "流式请求会在总超时处先被中止",
                ))
            if isinstance(target, ModelProfile):
                if target.adapter == "anthropic" and target.audio:
                    found.append(Issue(
                        "hint", "cap.audio_unsupported", ref, "audio",
                        f"档案「{target.name}」使用 Anthropic 接口，不能发送音频：audio = true 不会生效，请取消勾选",
                    ))
                if target.adapter in ("anthropic", "gemini") and "stream" in target.options:
                    found.append(Issue(
                        "hint", "config.option_ignored", ref, "options.stream",
                        f"档案「{target.name}」使用 {target.adapter} 适配器，options.stream 不生效",
                    ))
                # C-14：地址静态诊断只给提示/建议，不改写地址；例外表按域名匹配，不依赖预设来源
                for issue in diagnose_base_url(target.adapter, target.request_url()):
                    found.append(replace(issue, target=ref))
                # C-14：远程 OpenAI 兼容档案未开 stream 时提示（隐式默认值仍是 False，不改现有行为）
                if (
                    target.adapter == "openai_compat"
                    and not bool(target.options.get("stream", False))
                    and not target.is_local_endpoint
                ):
                    found.append(Issue(
                        "hint", "profile.stream_disabled", ref, "options.stream",
                        f"档案「{target.name}」是远程 OpenAI 兼容接口但未开启 stream："
                        "长请求可能因中转网关等待超时返回 524，建议开启 options.stream = true",
                        suggested=True,
                    ))
            else:
                kind = target.harness_kind
                if kind != "antigravity" and target.audio:
                    found.append(Issue(
                        "hint", "cap.audio_unsupported", ref, "audio",
                        f"渠道「{target.name}」（{kind or '未填写 harness'}）不能发送音频：audio = true 不会生效",
                    ))
                elif kind == "antigravity" and target.audio and "claude" in target.model.lower():
                    found.append(Issue(
                        "hint", "cap.audio_unsupported", ref, "audio",
                        f"渠道「{target.name}」使用 Antigravity 的 Claude 型号：audio = true 是兼容性写法，"
                        "是否支持听音频待实测，建议确认或改回 audio = false",
                    ))
                if target.supports_effort and kind == "custom-acp":
                    found.append(Issue(
                        "hint", "cap.effort_unsupported", ref, "supports_effort",
                        f"渠道「{target.name}」（custom-acp）不支持思考档位：supports_effort = true 不会生效",
                    ))
                if (kind == "codex" and target.session_mode == "persistent"
                        and "session_mode" in target.model_fields_set):
                    found.append(Issue(
                        "hint", "cap.session_mode_ignored", ref, "session_mode",
                        f"渠道「{target.name}」是 codex，实际按 stateless 运行：session_mode = persistent 不会生效",
                    ))
                if target.workspace_access and not target.uses_persistent_session:
                    found.append(Issue(
                        "hint", "cap.workspace_ignored", ref, "workspace_access",
                        f"渠道「{target.name}」不走常驻会话，workspace_access = true 不会生效（仅常驻会话的单题问答生效）",
                    ))
                if target.workspace_access and kind != "claude-code":
                    found.append(Issue(
                        "hint", "cap.workspace_risk", ref, "workspace_access",
                        f"渠道「{target.name}」（{kind or '未填写 harness'}）开启工作区访问有风险："
                        "文件工具可能不经权限确认或不受目录限制，只有 claude-code 有只读工具沙箱",
                    ))
            effective = effective_structured(target)
            if target.structured != effective:
                owner_label = "模型档案" if isinstance(target, ModelProfile) else "渠道"
                found.append(Issue(
                    "hint", "cap.structured_alias", ref, "structured",
                    f"{owner_label}「{target.name}」的 structured={target.structured} 实际按 {effective} 发送，"
                    f"建议改为 {effective}",
                    suggested=effective,
                ))
        return found

    def check(self) -> list[str]:
        """不发请求，只检查配置本身的问题（保持旧调用语义：issues() 里非 hint 的 message）。"""
        return [issue.message for issue in self.issues() if issue.level != "hint"]


def _missing_capabilities(step: str, target: ModelProfile | HarnessChannel) -> list[str]:
    return [cap for cap in STEP_REQUIREMENTS.get(step, ()) if not getattr(target, cap)]


def _find_target(
    ref: str,
    models: dict[str, ModelProfile],
    harnesses: dict[str, HarnessChannel],
    *,
    declared_models: Collection[str] | None = None,
    declared_harnesses: Collection[str] | None = None,
) -> ModelProfile | HarnessChannel | None:
    """按 resolve_target 的规则查找目标；找不到或两套重名时返回 None（提示由调用方给出）。

    declared_* 包含被隔离、未进入有效字典的声明名：它们仍占用命名空间（裸名歧义、不可当作不存在）。
    """
    text = (ref or "").strip()
    if not text:
        return None
    if text.startswith("harness:"):
        return harnesses.get(text[len("harness:"):])
    if text.startswith("model:"):
        return models.get(text[len("model:"):])
    model_names = set(models) if declared_models is None else (set(models) | set(declared_models))
    harness_names = (
        set(harnesses) if declared_harnesses is None else (set(harnesses) | set(declared_harnesses))
    )
    in_models = text in model_names
    in_harnesses = text in harness_names
    if in_harnesses and in_models:
        return None  # 重名：裸名歧义，必须写 harness: / model: 前缀（check() 会报出）
    if in_harnesses:
        return harnesses.get(text)
    if in_models:
        return models.get(text)
    return None


def _target_ref(target: ModelProfile | HarnessChannel) -> str:
    """Issue 里的档案引用：API 档案用裸名，Harness 渠道用 harness:<name>。"""
    return f"harness:{target.name}" if isinstance(target, HarnessChannel) else target.name


def _target_owner(target: ModelProfile | HarnessChannel) -> str:
    """提示文案里的档案称呼：档案「x」/ 渠道「x」。"""
    return f"渠道「{target.name}」" if isinstance(target, HarnessChannel) else f"档案「{target.name}」"


def _target_budget_issue(target: ModelProfile | HarnessChannel) -> Issue | None:
    """硬性不可用原因：上下文减输出上限与余量后没有输入预算（issues() 与执行前检查共用）。"""
    budget = target.max_context - target.max_output - SAFETY_TOKENS
    if budget > 0:
        return None
    return Issue(
        "profile_unusable", "profile.input_budget", _target_ref(target), "max_output",
        f"{_target_owner(target)}的输入预算为 {budget}（max_context − max_output − {SAFETY_TOKENS}），"
        "没有可用的输入预算：请调大 max_context 或调小 max_output",
    )


def _fallback_field(target: ModelProfile | HarnessChannel) -> str:
    return "fallback" if isinstance(target, HarnessChannel) else "options.fallback"


def _fallback_ref(target: ModelProfile | HarnessChannel) -> str:
    if isinstance(target, HarnessChannel):
        return (target.fallback or "").strip()
    return str((target.options or {}).get("fallback") or "").strip()


_CAPABILITY_LABELS = {"vision": "看图", "audio": "听音频"}


def _capability_labels(caps: Collection[str]) -> str:
    return "、".join(_CAPABILITY_LABELS.get(cap, cap) for cap in caps)


def fallback_chain(cfg: AppConfig, ref: str) -> tuple[list[ModelProfile | HarnessChannel], list[Issue]]:
    """C-5：解析 ref 的备用链，返回（实际会生效的目标链，问题列表）。

    首项是 ref 本身；之后按 options.fallback（Harness 顶层 fallback）逐层追加，执行链最多
    MAX_FALLBACK_DEPTH 个备用节点。引用写法与 resolve_target 一致（裸名 / harness:x / model:x）：
    - 目标不存在或没填型号：保持旧 check() 的 profile_unusable 文案；
    - 自指或成环：诊断遍历一直走到重复节点/终点，给出完整路径（即使环在第 4 层之后）；
    - 超过 MAX_FALLBACK_DEPTH 层：hint，提示第 MAX_FALLBACK_DEPTH+1 层起不会生效；
    - 能力匹配：沿实际生效链逐层检查 cfg.steps 中实际使用 ref 的各步骤要求，以及 [asr].llm_profile 的音频要求。
    纯函数：不修改 cfg，不发请求；issues() 与页面步骤矩阵共用。
    """
    declared_models = cfg._model_names
    declared_harnesses = cfg._harness_names

    def resolve(text: str) -> ModelProfile | HarnessChannel | None:
        return _find_target(
            text, cfg.models, cfg.harnesses,
            declared_models=declared_models, declared_harnesses=declared_harnesses,
        )

    primary = resolve(ref)
    if primary is None:
        return [], []
    chain: list[ModelProfile | HarnessChannel] = [primary]
    issues: list[Issue] = []
    diag_path = [_target_ref(primary)]
    diag_seen = {id(primary)}

    # ref 被哪些步骤/转写实际使用：能力检查只针对这些用途（按每个实际使用的步骤）
    step_uses: list[tuple[str, tuple[str, ...]]] = []
    for step, step_ref in cfg.steps.items():
        if resolve(step_ref) is primary:
            requirements = STEP_REQUIREMENTS.get(step, ())
            if requirements:
                step_uses.append((step, requirements))
    asr_uses = cfg.asr.backend == "llm" and resolve(cfg.asr.llm_profile) is primary

    current = primary
    depth = 0  # 已进入执行链的备用节点数（primary 不算）
    depth_reported = False
    while True:
        wanted = _fallback_ref(current)
        if not wanted:
            break
        owner = _target_owner(current)
        field = _fallback_field(current)
        current_ref = _target_ref(current)
        next_target = resolve(wanted)
        if next_target is None:
            isolated = cfg._isolated_ref_issue(wanted)
            issues.append(Issue(
                "profile_unusable", "fallback.missing", current_ref, field,
                f"{owner}的备用模型「{wanted}」当前不可用：{isolated.message}（拒答时不会自动换模型）"
                if isolated is not None
                else f"{owner}的备用模型「{wanted}」不存在（拒答时不会自动换模型）",
            ))
            break
        if not next_target.is_configured:
            issues.append(Issue(
                "profile_unusable", "fallback.unconfigured", current_ref, field,
                f"{owner}的备用模型「{wanted}」还没有填写 model（拒答时不会自动换模型）",
            ))
            break
        if _target_budget_issue(next_target) is not None:
            issues.append(Issue(
                "profile_unusable", "fallback.invalid", current_ref, field,
                f"{owner}的备用模型「{wanted}」当前不可用（输入预算不足），拒答时不会自动换模型",
            ))
            break
        next_ref = _target_ref(next_target)
        diag_path.append(next_ref)
        if id(next_target) in diag_seen:
            issues.append(Issue(
                "hint", "fallback.cycle", _target_ref(primary), _fallback_field(primary),
                f"{_target_owner(primary)}的备用链成环：{' → '.join(diag_path)}"
                "（运行时会在成环处截断，后面的备用档案不会生效）",
            ))
            break
        diag_seen.add(id(next_target))
        if depth >= MAX_FALLBACK_DEPTH:
            if not depth_reported:
                depth_reported = True
                issues.append(Issue(
                    "hint", "fallback.depth", _target_ref(primary), _fallback_field(primary),
                    f"{_target_owner(primary)}的备用链超过 {MAX_FALLBACK_DEPTH} 层："
                    f"第 {MAX_FALLBACK_DEPTH + 1} 层起不会生效（{' → '.join(diag_path)}）",
                ))
            # 诊断继续沿链走，才能发现第 4 层之后的成环 / 终点；执行链不再追加
            current = next_target
            continue
        chain.append(next_target)
        depth += 1
        for step, requirements in step_uses:
            missing = [cap for cap in requirements if not getattr(next_target, cap, False)]
            if missing:
                issues.append(Issue(
                    "hint", "fallback.capability", current_ref, field,
                    f"步骤「{step}」回落到「{next_ref}」时缺少{_capability_labels(missing)}能力，回落会直接失败",
                ))
        if asr_uses and not next_target.can_transcribe_audio:
            issues.append(Issue(
                "hint", "fallback.capability", current_ref, field,
                f"[asr] llm_profile 回落到「{next_ref}」时不支持听音频，回落会直接失败",
            ))
        current = next_target
    return chain, issues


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


def read_env_view(path: Path) -> dict[str, str]:
    """一次性读取 .env 键值到内存（不修改 os.environ）；缺失文件返回空表。"""
    env_path = Path(path).resolve()
    try:
        items = dict(dotenv_values(env_path))
    except UnicodeDecodeError as exc:
        raise ConfigError(f"环境变量文件 {env_path} 不是 UTF-8 编码，请用 UTF-8 另存：{exc}") from exc
    except OSError as exc:
        raise ConfigError(f"无法读取环境变量文件 {env_path}：{exc}") from exc
    return {str(key): "" if value is None else str(value) for key, value in items.items()}


def _apply_env_items(env_path: Path, items: Mapping[str, str]) -> None:
    """把已读出的 .env 键值应用到进程环境（C-10 注入/回收规则）；调用方持 _ENV_LOCK。"""
    global _ACTIVE_ENV_PATH, _ENV_REVISION
    env_path = Path(env_path).resolve()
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
        _ENV_REVISION += 1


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
    env_path = Path(path).resolve()
    items = read_env_view(env_path)
    _apply_env_items(env_path, items)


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


_DEFAULT_REQUEST_URLS: dict[str, str] = {
    "openai_compat": "https://api.openai.com/v1/",
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com/",
}
_DEFAULT_REQUEST_LABELS: dict[str, str] = {
    "openai_compat": "默认：OpenAI 官方 (api.openai.com)",
    "anthropic": "默认：Anthropic 官方",
    "gemini": "默认：Google 官方",
}


def _env_value_and_origin(
    name: str,
    env_view: Mapping[str, Any],
    os_environ_view: Mapping[str, Any],
) -> tuple[str, str]:
    """纯函数：按 C-10 注入结果返回 (生效值, 来源 kind)。

    .env 非空值覆盖系统环境变量；.env 显式为空且系统变量为空时算 dotenv_empty；
    .env 空项不覆盖已有的系统变量。
    """
    if not name:
        return "", ""
    env_has = name in env_view
    env_raw = env_view.get(name) if env_has else None
    env_text = "" if env_raw is None else str(env_raw)
    if env_has and env_text:
        return env_text, ("dotenv" if env_text.strip() else "dotenv_empty")
    system_text = str(os_environ_view.get(name, "") or "")
    if system_text.strip():
        return system_text, "system"
    if env_has:
        return env_text, ("dotenv" if env_text.strip() else "dotenv_empty")
    return "", ""


def resolve_request_endpoint(
    target: ModelProfile | HarnessChannel,
    env_view: Mapping[str, Any],
    os_environ_view: Mapping[str, Any],
) -> tuple[str, bool, Source]:
    """纯函数：一次解析实际请求地址、缺地址判定与来源（不再读磁盘/环境变量）。"""
    if isinstance(target, HarnessChannel):
        return "", False, Source("unset", "", "本机 Harness 不需要接口地址")

    resolved_url = ""
    url_source: Source | None = None
    if target.base_url_env:
        env_val, env_origin_kind = _env_value_and_origin(
            target.base_url_env, env_view, os_environ_view
        )
        if env_val.strip():
            resolved_url = env_val.strip()
            if env_origin_kind == "dotenv":
                url_source = Source(
                    "dotenv", target.base_url_env, f".env 的 {target.base_url_env}"
                )
            else:
                url_source = Source(
                    "system_env", target.base_url_env,
                    f"系统环境变量 {target.base_url_env}",
                )
        elif env_origin_kind == "dotenv_empty":
            url_source = Source(
                "dotenv", target.base_url_env,
                f".env 的 {target.base_url_env}（已清空）",
            )
        elif (target.base_url or "").strip():
            resolved_url = (target.base_url or "").strip()
            url_source = Source("toml", "", "config.toml")
    elif (target.base_url or "").strip():
        resolved_url = (target.base_url or "").strip()
        url_source = Source("toml", "", "config.toml")

    sdk_var = _SDK_BASE_URL_VARS.get(target.adapter, "")
    sdk_url = ""
    sdk_source: Source | None = None
    if sdk_var:
        sdk_val, sdk_origin_kind = _env_value_and_origin(
            sdk_var, env_view, os_environ_view
        )
        if sdk_val.strip():
            sdk_url = sdk_val.strip()
            if sdk_origin_kind == "dotenv":
                sdk_source = Source("dotenv", sdk_var, f".env 的 {sdk_var}（SDK 读取）")
            else:
                sdk_source = Source("sdk_env", sdk_var, f"系统环境变量 {sdk_var}（SDK 读取）")

    requires_explicit = (
        target.adapter == "openai_compat"
        and target.api_key_env.strip() != "OPENAI_API_KEY"
    )
    missing = False
    if requires_explicit:
        if not resolved_url:
            if not sdk_url:
                missing = True
            else:
                try:
                    host = (urlsplit(sdk_url).hostname or "").casefold().rstrip(".")
                except ValueError:
                    host = ""
                missing = host == "api.openai.com"
        # 档案里生效的显式地址（base_url 或 base_url_env 非空）始终按用户明确指定放行；
        # 已被 .env 显式清空的历史 TOML base_url 不算有效显式地址。

    if missing:
        if url_source is not None and url_source.label.endswith("（已清空）"):
            source = url_source
        else:
            source = Source("unset", target.base_url_env or "", "未填写接口地址")
        return "", True, source

    if resolved_url:
        return resolved_url, False, url_source or Source("toml", "", "config.toml")
    if sdk_url:
        return sdk_url, False, sdk_source or Source("sdk_env", sdk_var, sdk_var)
    if target.adapter == "openai_compat" and target.requires_explicit_base_url:
        return "", False, Source("unset", "", "未填（需填中转 /v1 地址）")
    default_url = _DEFAULT_REQUEST_URLS.get(target.adapter, "")
    return default_url, False, Source(
        "default", "", _DEFAULT_REQUEST_LABELS.get(target.adapter, "默认地址")
    )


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


def _apply_model_env(
    profile: ModelProfile,
    env_path: Path | None = None,
    *,
    env_view: Mapping[str, str] | None = None,
) -> ModelProfile:
    """model_env 三态（C-11）：环境有非空值就用它；.env 显式为空按空处理；变量未设置才沿用 config.toml。"""
    if not profile.model_env:
        return profile
    value = os.environ.get(profile.model_env, "").strip()
    if value:
        return profile.model_copy(update={"model": value})
    if env_view is not None:
        origin = _env_value_and_origin(profile.model_env, env_view, os.environ)[1]
    else:
        origin = env_origin(profile.model_env, env_path)
    if origin == "dotenv_empty":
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
    if (next_target is None or not next_target.is_configured
            or _target_budget_issue(next_target) is not None):
        return target
    if id(next_target) == id(target) or id(next_target) in seen:
        return target
    chained = _with_fallback(next_target, resolver, seen | {id(target)}, depth + 1)
    return target.model_copy(update={"fallback_profile": chained})


def _field_names(model_cls: type[BaseModel]) -> set[str]:
    """模型可接受的字段名（含别名，如 Harness 的 stream_idle_s）。"""
    names = set(model_cls.model_fields)
    for field in model_cls.model_fields.values():
        if field.alias:
            names.add(field.alias)
    return names


# TOML 不接受的内部运行字段：name 由表名注入，fallback_profile 由加载时的备用链解析生成
_TOML_INTERNAL_FIELDS = frozenset({"name", "fallback_profile"})


def _toml_field_names(model_cls: type[BaseModel]) -> set[str]:
    """TOML 可写字段集合：在模型字段表基础上排除内部字段（Broker 序列化仍用完整模型）。"""
    return _field_names(model_cls) - _TOML_INTERNAL_FIELDS


def _suggest_field(key: str, choices: Collection[str]) -> str:
    """给拼错的字段名找一个最接近的合法字段（difflib 近似匹配）。"""
    matches = difflib.get_close_matches(str(key), sorted(choices), n=1, cutoff=0.6)
    return matches[0] if matches else ""


def _unknown_field_issue(
    key: str, names: Collection[str], *, target: str, field: str,
) -> Issue:
    """未知字段 hint（加载与严格写入放行旧键共用同一文案）。"""
    suggestion = _suggest_field(str(key), names)
    if suggestion:
        message = f"未知字段 {key}，是否想写 {suggestion}？"
    else:
        message = f"未知字段 {key}（已忽略）"
    return Issue(
        "hint", "config.unknown_field", target, field, message, suggested=suggestion or None,
    )


def _split_unknown(
    raw: Mapping[str, Any],
    model_cls: type[BaseModel],
    path: str,
    issues: list[Issue],
    *,
    target: str = "",
    ignore: Collection[str] = (),
    allowed: Collection[str] | None = None,
) -> dict[str, Any]:
    """C-3 加载侧预检：按 model_cls 的字段表剥离未知键，每个未知键记一条 hint（带拼写建议）。

    ignore 里的键静默丢弃（例如 [report] 已废弃的 language / disagreement_gap）；
    allowed 可覆盖合法字段集合（顶层配置节只允许 AppConfig 里对应 TOML 的那几节）。
    """
    names = set(allowed) if allowed is not None else _toml_field_names(model_cls)
    cleaned: dict[str, Any] = {}
    for key, value in raw.items():
        if key in ignore:
            continue
        if key in names:
            cleaned[key] = value
            continue
        field = f"{path}.{key}" if path else str(key)
        issues.append(_unknown_field_issue(str(key), names, target=target, field=field))
    return cleaned


def _unknown_step_issue(section: str, key: str) -> Issue:
    suggestion = _suggest_field(str(key), STEP_ORDER)
    if suggestion:
        message = f"[{section}] 里的未知步骤 {key}，是否想写 {suggestion}？"
    else:
        message = f"[{section}] 里的未知步骤 {key}（已忽略）"
    return Issue(
        "hint", "config.unknown_step", "", f"{section}.{key}", message, suggested=suggestion or None,
    )


def _split_step_table(values: Any, section: str, issues: list[Issue]) -> dict[str, Any]:
    """[steps] / [effort]：只保留步骤表里的键，未知键记 hint 并忽略。"""
    if not isinstance(values, Mapping):
        raise TypeError(f"[{section}] 不是表")
    kept: dict[str, Any] = {}
    for key, value in values.items():
        if key in STEP_ORDER:
            kept[str(key)] = value
        else:
            issues.append(_unknown_step_issue(section, str(key)))
    return kept


def _first_validation_error(exc: ValidationError) -> tuple[str, str]:
    """取 pydantic ValidationError 的第一条错误：（字段路径, 原因）。"""
    errors = exc.errors()
    if not errors:
        return "", str(exc)
    first = errors[0]
    loc = ".".join(str(part) for part in first.get("loc", ()))
    return loc, str(first.get("msg", "")) or str(exc)


def _invalid_profile_issue(
    section: str, name: str, exc: ValidationError, *, legacy_harness: bool = False,
) -> Issue:
    """C-3 单档案隔离：一条 profile_unusable，写明原因与出错字段。"""
    loc, reason = _first_validation_error(exc)
    prefix = f"{section}.{name}"
    field = f"{prefix}.{loc}" if loc else prefix
    is_harness = section == "harnesses" or legacy_harness
    target = f"harness:{name}" if is_harness else name
    owner = "渠道" if is_harness else "档案"
    detail = f"{loc}：{reason}" if loc else reason
    return Issue(
        "profile_unusable", "config.invalid_profile", target, field,
        f"{owner}「{name}」配置无效，已忽略：{detail or '配置格式不正确'}",
    )


def _deprecated_allow_empty_key_issue(
    section: str, name: str, value: Any, *, target: str,
) -> Issue:
    """[models.x] 顶层 allow_empty_key 已废弃：给 hint 提示移到 options 下，不自动迁移（C-15）。"""
    return Issue(
        "hint", "config.deprecated_field", target, f"{section}.{name}.allow_empty_key",
        f"档案「{name}」顶层的 allow_empty_key 已废弃，请移到 options 下"
        f"（options.allow_empty_key = {str(bool(value)).lower()}）",
        suggested="options.allow_empty_key",
    )


def _normalize_harness_values(values: Mapping[str, Any]) -> dict[str, Any]:
    """把 [harnesses.<name>] 的原始字段转成 HarnessChannel 构造参数（只保留本表字段）。

    未知键已由 load_config / validate_strict 处理（extra_options 已删除）；
    没写 workspace_access 时按安全默认值：只有 claude-code（唯一具备工具级只读沙箱）默认开启。
    """
    known = _toml_field_names(HarnessChannel)
    result = {key: value for key, value in values.items() if key in known}
    if "workspace_access" not in result:
        result["workspace_access"] = str(result.get("harness") or "").strip().lower() == "claude-code"
    return result


def _promote_legacy_harness(name: str, values: Mapping[str, Any]) -> HarnessChannel:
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
    return HarnessChannel(name=name, **_normalize_harness_values(flat))


# 配置 TOML 允许的顶层小节（AppConfig 的 root / source / load_issues 等内部字段不算配置字段）
_SECTION_MODELS: dict[str, type[BaseModel]] = {
    "paths": PathsConfig,
    "asr": AsrConfig,
    "memory": MemoryConfig,
    "materials": MaterialsConfig,
    "scoring": ScoringConfig,
    "report": ReportConfig,
    "exam_plan": ExamPlanConfig,
}
_CONFIG_TOP_LEVEL = frozenset({*_SECTION_MODELS, "models", "harnesses", "steps", "effort"})
# C-3：[report] 的这两个旧键静默忽略（不产生 hint，也不挡保存）
_DEPRECATED_REPORT_FIELDS = frozenset({"language", "disagreement_gap"})


def load_config(
    path: Path | None = None, *, _env_view: Mapping[str, str] | None = None
) -> AppConfig:
    if _env_view is None:
        config_path = find_config_path(path)
    else:
        # C-9 快照专用：严格绑定用户给出的配置文件，禁止 find_config_path 回退到
        # LEC_CONFIG / 当前目录 / 桌面保存的其他书库，避免 A 的 .env 套到 B 的配置上。
        if path is None:
            raise ConfigError("当前配置文件不可读，已取消")
        config_path = Path(path)
        if not config_path.is_file():
            raise ConfigError(f"当前配置文件不可读，已取消：{config_path}")
        config_path = config_path.resolve()
    env_path = config_path.parent / ".env"
    loaded_env_view: dict[str, str] | None = None
    if _env_view is None:
        load_env_file(env_path)
    else:
        loaded_env_view = {
            str(key): "" if value is None else str(value)
            for key, value in _env_view.items()
        }
        _apply_env_items(env_path, loaded_env_view)
    try:
        with config_path.open("rb") as f:
            raw = tomllib.load(f)
    except UnicodeDecodeError as exc:
        raise ConfigError(f"配置文件 {config_path} 不是 UTF-8 编码，请用 UTF-8 另存：{exc}") from exc
    except (tomllib.TOMLDecodeError, OSError) as exc:
        # TOML 语法错误 / 读不到文件：整份加载失败（parse_error，维持现状）
        raise ConfigError(f"配置文件 {config_path} 有误：\n{exc}") from exc
    try:
        issues: list[Issue] = []
        # 1) 顶层与各小节先剥离未知键并记 hint（宽容加载）
        raw = _split_unknown(raw, AppConfig, "", issues, allowed=_CONFIG_TOP_LEVEL)
        for section, model_cls in _SECTION_MODELS.items():
            values = raw.get(section, {})
            if not isinstance(values, Mapping):
                raise TypeError(f"[{section}] 不是表")
            ignored = _DEPRECATED_REPORT_FIELDS if section == "report" else ()
            raw[section] = _split_unknown(values, model_cls, section, issues, ignore=ignored)
        raw["steps"] = _split_step_table(raw.get("steps", {}), "steps", issues)
        raw["effort"] = _split_step_table(raw.get("effort", {}), "effort", issues)

        models_raw = raw.get("models", {})
        harnesses_raw = raw.get("harnesses", {})
        if not isinstance(models_raw, Mapping):
            raise TypeError("[models] 不是表")
        if not isinstance(harnesses_raw, Mapping):
            raise TypeError("[harnesses] 不是表")

        models: dict[str, ModelProfile] = {}
        harnesses: dict[str, HarnessChannel] = {}
        legacy: set[str] = set()
        # 评审修复：隔离档案仍保留名称、命名空间、密钥变量名与原始诊断
        declared_models: set[str] = set()
        declared_harnesses: set[str] = set()
        isolated_models: dict[str, Issue] = {}
        isolated_harnesses: dict[str, Issue] = {}
        reserved_api_key_envs: set[str] = {
            str(values.get("api_key_env") or "")
            for values in models_raw.values()
            if isinstance(values, Mapping) and str(values.get("api_key_env") or "")
        }

        # 2) [harnesses.*]：[harnesses] 顶层未知键先剥离，再按单档案隔离
        for name, values in harnesses_raw.items():
            declared_harnesses.add(str(name))
            target = f"harness:{name}"
            if not isinstance(values, Mapping):
                issue = Issue(
                    "profile_unusable", "config.invalid_profile", target, f"harnesses.{name}",
                    f"渠道「{name}」配置无效，已忽略：不是表",
                )
                issues.append(issue)
                isolated_harnesses[str(name)] = issue
                continue
            cleaned = _split_unknown(values, HarnessChannel, f"harnesses.{name}", issues, target=target)
            try:
                harnesses[name] = HarnessChannel(name=name, **_normalize_harness_values(cleaned))
            except ValidationError as exc:
                issue = _invalid_profile_issue("harnesses", name, exc)
                issues.append(issue)
                isolated_harnesses[str(name)] = issue

        # 3) [models.*]：API 档案严格校验并单档案隔离；旧 adapter="harness" 提升为渠道
        for name, values in models_raw.items():
            if not isinstance(values, Mapping):
                issue = Issue(
                    "profile_unusable", "config.invalid_profile", name, f"models.{name}",
                    f"档案「{name}」配置无效，已忽略：不是表",
                )
                issues.append(issue)
                declared_models.add(str(name))
                isolated_models[str(name)] = issue
                continue
            work = dict(values)
            is_legacy = str(work.get("adapter") or "") == "harness"
            if is_legacy:
                declared_harnesses.add(str(name))
            else:
                declared_models.add(str(name))
            target = f"harness:{name}" if is_legacy else name
            if "allow_empty_key" in work:
                value = work.pop("allow_empty_key")
                issues.append(_deprecated_allow_empty_key_issue("models", name, value, target=target))
            if is_legacy:
                work = _split_unknown(work, ModelProfile, f"models.{name}", issues, target=target)
                options = work.get("options")
                if options is not None and not isinstance(options, Mapping):
                    issue = Issue(
                        "profile_unusable", "config.invalid_profile", target, f"models.{name}.options",
                        f"渠道「{name}」配置无效，已忽略：options 必须是表（dict）",
                    )
                    issues.append(issue)
                    isolated_harnesses[str(name)] = issue
                    continue
                if isinstance(options, Mapping):
                    work["options"] = _split_unknown(
                        options, HarnessChannel, f"models.{name}.options", issues, target=target,
                    )
                try:
                    promoted = _promote_legacy_harness(name, work)
                    # U-5：只登记真正生效的旧表来源；新旧同名并存时新 [harnesses] 优先，
                    # 旧表照常校验但不计入 legacy_harness_models，保存高级字段也只写生效的新表。
                    if name not in harnesses:
                        harnesses[name] = promoted
                        legacy.add(name)
                except ValidationError as exc:
                    issue = _invalid_profile_issue("models", name, exc, legacy_harness=True)
                    issues.append(issue)
                    isolated_harnesses[str(name)] = issue
                continue
            work = _split_unknown(work, ModelProfile, f"models.{name}", issues, target=name)
            options = work.get("options")
            if isinstance(options, Mapping):
                work["options"] = _split_unknown(
                    options, ApiOptions, f"models.{name}.options", issues, target=name,
                )
            try:
                models[name] = _apply_model_env(
                    ModelProfile(name=name, **work), env_path, env_view=loaded_env_view
                )
            except ValidationError as exc:
                issue = _invalid_profile_issue("models", name, exc)
                issues.append(issue)
                isolated_models[str(name)] = issue

        # 登记所有档案声明过的变量名（仅变量名，不含值），供本机 Harness 子进程清洗环境时剥离中转配置。
        # 旧 [models.x] adapter="harness" 上的 model_env/base_url_env/api_key_env 也一并登记（虽然 API 字段被丢掉）。
        env_names = list(dict.fromkeys(
            str(values.get(field_name) or "")
            for values in models_raw.values()
            if isinstance(values, Mapping)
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

        def resolve_ref(text: str) -> ModelProfile | HarnessChannel | None:
            return _find_target(
                text, models_original, harnesses_original,
                declared_models=declared_models, declared_harnesses=declared_harnesses,
            )

        models = {
            name: _with_fallback(profile, resolve_ref, frozenset(), 0)
            for name, profile in models_original.items()
        }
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
            load_issues=issues,
            declared_models=declared_models,
            declared_harnesses=declared_harnesses,
            isolated_models=isolated_models,
            isolated_harnesses=isolated_harnesses,
            reserved_api_key_envs=reserved_api_key_envs,
        )
    except ValidationError as exc:
        loc, reason = _first_validation_error(exc)
        detail = f"{loc}：{reason}" if loc else reason
        raise ConfigError(f"配置文件 {config_path} 有误：\n{detail}") from exc
    except (tomllib.TOMLDecodeError, OSError, TypeError, AttributeError) as exc:
        raise ConfigError(f"配置文件 {config_path} 有误：\n{exc}") from exc


# ---------- C-3 写入侧严格校验 ----------


def _plain(value: Any) -> Any:
    """把 tomlkit 文档（Mapping / 数组）转成普通 dict/list，便于按与 load_config 相同的规则校验。"""
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _same_typed(a: Any, b: Any) -> bool:
    """比较值和类型都未变（bool 与 int、int 与 float 视为不同）。"""
    if type(a) is not type(b):
        return False
    if isinstance(a, Mapping):
        return set(a) == set(b) and all(_same_typed(a[key], b[key]) for key in a)
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(_same_typed(x, y) for x, y in zip(a, b))
    return a == b


def _before_at(before: Mapping[str, Any] | None, path: tuple[str, ...]) -> Mapping[str, Any] | None:
    """取写入前基准文档里同一路径的表；不存在或不是表返回 None。"""
    if not isinstance(before, Mapping):
        return None
    current: Any = before
    for part in path:
        if not isinstance(current, Mapping) or part not in current:
            return None
        current = current[part]
    return current if isinstance(current, Mapping) else None


def _strict_clean_unknown(
    values: Mapping[str, Any],
    model_cls: type[BaseModel],
    label: str,
    *,
    before_values: Mapping[str, Any] | None,
    path_prefix: str,
    target: str,
    hints: list[Issue],
    ignore: Collection[str] = (),
) -> dict[str, Any]:
    """严格校验副本里处理未知键：只有写入前同路径、值/类型都没变的旧未知键放行并记 hint。

    放行仅发生在校验副本（返回的 cleaned），原始 TOML 文档不删除任何键；新增、修改、移动
    的未知键仍然拒绝。TOML 内部字段（name / fallback_profile）同样不在合法字段表里。
    """
    names = _toml_field_names(model_cls)
    cleaned: dict[str, Any] = {}
    for key, value in values.items():
        if key in ignore:
            continue
        if key in names:
            cleaned[key] = value
            continue
        if isinstance(before_values, Mapping) and key in before_values and _same_typed(before_values[key], value):
            field = f"{path_prefix}.{key}" if path_prefix else str(key)
            hints.append(_unknown_field_issue(str(key), names, target=target, field=field))
            continue
        suggestion = _suggest_field(str(key), names)
        hint = f"，是否想写 {suggestion}？" if suggestion else ""
        raise ConfigError(f"{label} 的未知字段 {key}{hint}")
    return cleaned


def _raise_strict_validation(label: str, exc: ValidationError) -> None:
    loc, reason = _first_validation_error(exc)
    where = f"{label} 的 {loc}" if loc else label
    raise ConfigError(f"{where}：{reason}") from exc


def _strict_validate_steps(
    values: Any,
    *,
    before_values: Mapping[str, Any] | None = None,
    hints: list[Issue] | None = None,
) -> None:
    if not isinstance(values, Mapping):
        raise ConfigError("[steps] 不是表")
    for key, value in values.items():
        if key not in STEP_ORDER:
            if (isinstance(before_values, Mapping) and key in before_values
                    and _same_typed(before_values[key], value)):
                if hints is not None:
                    hints.append(_unknown_step_issue("steps", str(key)))
                continue
            suggestion = _suggest_field(str(key), STEP_ORDER)
            hint = f"，是否想写 {suggestion}？" if suggestion else ""
            raise ConfigError(f"[steps] 的未知步骤 {key}{hint}")
        if not isinstance(value, str):
            raise ConfigError(f"[steps] 的 {key} 必须是字符串")


def _strict_validate_effort(
    values: Any,
    *,
    before_values: Mapping[str, Any] | None = None,
    hints: list[Issue] | None = None,
) -> None:
    if not isinstance(values, Mapping):
        raise ConfigError("[effort] 不是表")
    allowed = ("low", "medium", "high", "xhigh", "max")
    for key, value in values.items():
        if key not in STEP_ORDER:
            if (isinstance(before_values, Mapping) and key in before_values
                    and _same_typed(before_values[key], value)):
                if hints is not None:
                    hints.append(_unknown_step_issue("effort", str(key)))
                continue
            raise ConfigError(f"[effort] 的未知步骤 {key}")
        if value not in allowed:
            raise ConfigError(f"[effort] 的 {key} 取值不对：{value}（可选 {' / '.join(allowed)}）")


def _strict_fallback_cycle(
    raw: Mapping[str, Any],
    paths: Collection[tuple[str, str]],
) -> None:
    """写入时拒绝自指和成环：从本次涉及的档案出发沿备用链走一遍，遇到已访问节点就报完整路径。

    统一新旧 Harness 的引用读取：新 [harnesses.x] 读顶层 fallback；旧 [models.x]
    adapter="harness" 的备用引用在 options.fallback（与加载提升后的读取一致）。
    """
    models_raw = raw.get("models") or {}
    harnesses_raw = raw.get("harnesses") or {}
    if not isinstance(models_raw, Mapping) or not isinstance(harnesses_raw, Mapping):
        return
    models: dict[str, Mapping[str, Any]] = {}
    # harnesses[name] = (原始表, 是否旧格式 models 提升)；新格式优先（与加载 setdefault 一致）
    harnesses: dict[str, tuple[Mapping[str, Any], bool]] = {}
    for name, values in harnesses_raw.items():
        if isinstance(values, Mapping):
            harnesses[str(name)] = (values, False)
    for name, values in models_raw.items():
        if not isinstance(values, Mapping):
            continue
        if str(values.get("adapter") or "") == "harness":
            harnesses.setdefault(str(name), (values, True))  # 旧格式在内存里按 Harness 渠道解析
        else:
            models[str(name)] = values

    def resolve(ref: str) -> tuple[str, str] | None:
        text = (ref or "").strip()
        if not text:
            return None
        if text.startswith("harness:"):
            name = text[len("harness:"):]
            return ("harness", name) if name in harnesses else None
        if text.startswith("model:"):
            name = text[len("model:"):]
            return ("model", name) if name in models else None
        in_models, in_harnesses = text in models, text in harnesses
        if in_models and in_harnesses:
            return None
        if in_harnesses:
            return ("harness", text)
        if in_models:
            return ("model", text)
        return None

    def fallback_ref(node: tuple[str, str]) -> str:
        section, name = node
        if section == "harness":
            values, is_legacy = harnesses[name]
            if is_legacy:
                options = values.get("options")
                return str(options.get("fallback") or "").strip() if isinstance(options, Mapping) else ""
            return str(values.get("fallback") or "").strip()
        options = models[name].get("options")
        if not isinstance(options, Mapping):
            return ""
        return str(options.get("fallback") or "").strip()

    def label(node: tuple[str, str]) -> str:
        section, name = node
        return f"harness:{name}" if section == "harness" else name

    for section, name in paths:
        if section == "models":
            node = ("model", name) if name in models else (("harness", name) if name in harnesses else None)
        else:
            node = ("harness", name) if name in harnesses else None
        if node is None:
            continue  # 本次删除了这张表：不校验
        seen = {node}
        path = [label(node)]
        current = node
        while True:
            wanted = fallback_ref(current)
            if not wanted:
                break
            next_node = resolve(wanted)
            if next_node is None:
                break
            path.append(label(next_node))
            if next_node in seen:
                raise ConfigError(f"备用链成环：{' → '.join(path)}（请修改备用档案引用）")
            seen.add(next_node)
            current = next_node


def validate_strict(
    doc: Mapping[str, Any],
    touched: Collection[tuple[str, ...]] | None = None,
    *,
    before: Mapping[str, Any] | None = None,
) -> list[Issue]:
    """C-3 写入侧：只严格校验本次写入涉及的表；未知键、枚举、数值不合法抛 ConfigError。

    touched 是表路径集合：("models", 档案名) / ("harnesses", 渠道名) / ("steps",) / ("effort",) /
    ("asr",) 等；None 表示校验整份文档（并检查实际顶层键与非法表结构）。其他表里残留的旧问题
    只由 load_config 的 issues() 报告，不挡本次保存。已知废弃键只返回 hint（不挡保存）：
    [models.x] 顶层 allow_empty_key；[report] 的 language / disagreement_gap 静默忽略。
    before 是写入前的原始 TOML：被触及表里同路径、值/类型均未变的旧未知键只在本次校验副本中
    剥离并记 hint，原文档保留；新增/修改/移动的非法键仍拒绝。不传 before 时维持整表严格校验。
    备用链的自指/成环在这里拒绝。
    """
    raw = _plain(doc)
    if not isinstance(raw, Mapping):
        raise ConfigError("配置文档格式不正确")
    before_raw = _plain(before) if before is not None else None
    if before_raw is not None and not isinstance(before_raw, Mapping):
        before_raw = None
    hints: list[Issue] = []
    normalized: set[tuple[str, ...]] = set()
    full = touched is None
    if full:
        unknown_top = sorted(str(key) for key in raw if key not in _CONFIG_TOP_LEVEL)
        if unknown_top:
            raise ConfigError(f"未知配置节：{'、'.join(unknown_top)}")
        normalized = {
            ("steps",), ("effort",), *((section,) for section in _SECTION_MODELS),
            ("models",), ("harnesses",),
        }
    else:
        for path in touched:
            if isinstance(path, str):  # 也接受 "models.gemini" / "steps" 这样的点号路径
                parts = tuple(part for part in path.split(".") if part)
            else:
                parts = tuple(str(part) for part in path)
            if not parts:
                continue
            if parts[0] in ("models", "harnesses") and len(parts) >= 2:
                normalized.add((parts[0], parts[1]))
            else:
                normalized.add((parts[0],))

    touched_sections = {path[0] for path in normalized}
    unknown_sections = touched_sections - _CONFIG_TOP_LEVEL
    if unknown_sections:
        raise ConfigError(f"未知配置节：{'、'.join(sorted(unknown_sections))}")

    # 区分「本次删除整张表」与「非法表结构」：键存在但不是表必须拒绝
    for section in ("models", "harnesses"):
        if section in touched_sections and section in raw and not isinstance(raw[section], Mapping):
            raise ConfigError(f"[{section}] 不是表")

    # 展开整节写入（"models" / "harnesses"）
    profile_paths: list[tuple[str, str]] = [
        (path[0], path[1]) for path in normalized if len(path) == 2
    ]
    for section in ("models", "harnesses"):
        if (section,) not in normalized:
            continue
        table = raw.get(section, {})
        if isinstance(table, Mapping):
            profile_paths.extend((section, str(name)) for name in table)

    # 1) 单档案严格校验
    for section, name in sorted(set(profile_paths)):
        table = raw.get(section)
        if not isinstance(table, Mapping) or name not in table:
            continue  # 本次删除了这张表
        values = table[name]
        label = f"[{section}.{name}]"
        if not isinstance(values, Mapping):
            raise ConfigError(f"{label} 不是表")
        values = dict(values)
        before_profile = _before_at(before_raw, (section, name))
        if section == "models":
            is_legacy = str(values.get("adapter") or "") == "harness"
            target = f"harness:{name}" if is_legacy else name
            if "allow_empty_key" in values:
                value = values.pop("allow_empty_key")
                hints.append(_deprecated_allow_empty_key_issue("models", name, value, target=target))
            cleaned = _strict_clean_unknown(
                values, ModelProfile, label,
                before_values=before_profile, path_prefix=f"models.{name}",
                target=target, hints=hints,
            )
            options = cleaned.get("options")
            if options is not None and not isinstance(options, Mapping):
                raise ConfigError(f"{label} 的 options 必须是表（dict）")
            if is_legacy:
                if options is not None:
                    before_options = _before_at(before_raw, ("models", name, "options"))
                    cleaned["options"] = _strict_clean_unknown(
                        options, HarnessChannel, f"{label} 的 options",
                        before_values=before_options, path_prefix=f"models.{name}.options",
                        target=target, hints=hints,
                    )
                try:
                    _promote_legacy_harness(name, cleaned)
                except ValidationError as exc:
                    _raise_strict_validation(label, exc)
            else:
                if options is not None:
                    before_options = _before_at(before_raw, ("models", name, "options"))
                    cleaned["options"] = _strict_clean_unknown(
                        options, ApiOptions, f"{label} 的 options",
                        before_values=before_options, path_prefix=f"models.{name}.options",
                        target=name, hints=hints,
                    )
                try:
                    ModelProfile.model_validate({"name": name, **cleaned})
                except ValidationError as exc:
                    _raise_strict_validation(label, exc)
        else:
            target = f"harness:{name}"
            cleaned = _strict_clean_unknown(
                values, HarnessChannel, label,
                before_values=before_profile, path_prefix=f"harnesses.{name}",
                target=target, hints=hints,
            )
            try:
                HarnessChannel(name=name, **_normalize_harness_values(cleaned))
            except ValidationError as exc:
                _raise_strict_validation(label, exc)

    # 2) 普通小节（只校验本次涉及的）
    for section, model_cls in _SECTION_MODELS.items():
        if section not in touched_sections:
            continue
        values = raw.get(section, {})
        if not isinstance(values, Mapping):
            raise ConfigError(f"[{section}] 不是表")
        ignored = _DEPRECATED_REPORT_FIELDS if section == "report" else ()
        before_values = _before_at(before_raw, (section,))
        filtered = _strict_clean_unknown(
            values, model_cls, f"[{section}]",
            before_values=before_values, path_prefix=section,
            target="", hints=hints, ignore=ignored,
        )
        try:
            model_cls.model_validate(filtered)
        except ValidationError as exc:
            _raise_strict_validation(f"[{section}]", exc)

    # 3) [steps] / [effort]
    if "steps" in touched_sections:
        _strict_validate_steps(
            raw.get("steps", {}),
            before_values=_before_at(before_raw, ("steps",)), hints=hints,
        )
    if "effort" in touched_sections:
        _strict_validate_effort(
            raw.get("effort", {}),
            before_values=_before_at(before_raw, ("effort",)), hints=hints,
        )

    # 4) 备用链：本次涉及的档案不能自指或成环（含旧格式 Harness 的 options.fallback）
    _strict_fallback_cycle(raw, profile_paths)
    return hints