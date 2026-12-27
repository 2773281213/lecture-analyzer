"""统一的模型接口：流程代码只依赖这里的类型，不直接接触任何厂商 SDK。

新增一种接入方式时，继承 LLMProvider 并实现 `_complete`，再到 registry.py 注册即可；
同一接入方式下的新模型（如新的国产模型）只需在 config.toml 里加一个模型档案。
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import os
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Generic, Literal, Sequence, TypeVar
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, field_validator, model_validator

AdapterType = Literal["anthropic", "gemini", "openai_compat"]
HarnessKind = Literal["claude-code", "antigravity", "deepseek-harness", "codex", "custom-acp", "acp"]
StructuredMode = Literal["native", "json_schema", "json_object", "prompt"]
Effort = Literal["low", "medium", "high", "xhigh", "max"]
# C-2：会话模式与 extract 会话范围的合法取值（不再接受任意字符串）
SessionMode = Literal["persistent", "stateless"]
ExtractSession = Literal["lecture", "course"]

# C-7：加载、写入、下拉框接受同一组 structured 取值（别名照常加载，生效时按下面的表折算）
STRUCTURED_MODES: tuple[str, ...] = ("native", "json_schema", "json_object", "prompt")
# C-7 生效表：行是接入方式，列是档案里写的 structured 值，值是实际发送方式。
# prompt 表示只用提示词；json_object 表示只约束合法 JSON 并把 schema 写进 system；
# native / json_schema 表示把 schema 交给服务端原生参数（各适配器按自己支持的那一种发）。
STRUCTURED_EFFECTIVE: dict[str, dict[str, str]] = {
    "openai_compat": {"native": "json_schema", "json_schema": "json_schema",
                      "json_object": "json_object", "prompt": "prompt"},
    "anthropic": {"native": "native", "json_schema": "native",
                  "json_object": "native", "prompt": "prompt"},
    "gemini": {"native": "native", "json_schema": "native",
               "json_object": "json_object", "prompt": "prompt"},
    "claude-code": {"native": "native", "json_schema": "native",
                    "json_object": "prompt", "prompt": "prompt"},
    "codex": {"native": "native", "json_schema": "native",
              "json_object": "prompt", "prompt": "prompt"},
    "acp": {"native": "prompt", "json_schema": "prompt",
            "json_object": "prompt", "prompt": "prompt"},
}
# D14：档案没写 structured 时按 adapter 给缺省值（老配置不退化，test_gemini_adapter 依赖它）
_STRUCTURED_DEFAULTS = {"anthropic": "native", "gemini": "native", "openai_compat": "prompt"}
_STRUCTURED_CHOICE_LABELS = {
    "native": "native（厂商原生）",
    "json_schema": "json_schema",
    "json_object": "json_object",
    "prompt": "prompt（提示词约束）",
}


def _safe_summary(value: str) -> str:
    """不可逆摘要（C-12 指纹用）：只用于判断 env 值是否变化，不用于还原或比对明文。"""
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:16]


# QA 等调用方在 generate_structured 期间提供的「无状态路径完整历史版输入」。
# HarnessProvider 在 Broker 回退直连、或本次请求不会走持久会话时改用它；持久会话仍用 parts。
_STATELESS_PARTS: contextvars.ContextVar[Sequence[Part] | None] = contextvars.ContextVar(
    "lec_stateless_parts", default=None
)

# 本机回环地址：这些主机上的 OpenAI 兼容服务默认不需要密钥（局域网地址不在此列，需显式允许）
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


@dataclass(frozen=True)
class TextPart:
    text: str


@dataclass(frozen=True)
class ImagePart:
    data: bytes
    mime_type: str = "image/png"


@dataclass(frozen=True)
class AudioPart:
    data: bytes
    mime_type: str = "audio/mp3"


Part = TextPart | ImagePart | AudioPart


@dataclass
class Usage:
    """一次调用的 token 用量。input_tokens 含缓存命中部分，cache_read_tokens 是其中的子集。"""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.cache_read_tokens + other.cache_read_tokens,
        )


class _TargetBase(BaseModel):
    """C-2 公共层：API 档案与 Harness 渠道共用的字段和校验规则。

    三层模型：本类是公共字段；ModelProfile 加 API 专属字段（adapter、地址、密钥、options 等）；
    HarnessChannel 加渠道专属字段（harness、command、顶层会话/并发/隔离等）。三张表都开启
    extra="forbid"（加载时先由 config.load_config 剥离未知键，写入时由 validate_strict 严格拒绝）。
    populate_by_name=True 保留 C-1 的别名往返：stream_idle_s 与 stream_idle_override 两种写法都接受。
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str = ""
    model: str = ""
    vision: bool = False
    audio: bool = False
    structured: StructuredMode = "prompt"
    supports_effort: bool = False
    max_context: int = Field(128_000, gt=0)
    max_output: int = Field(16_000, gt=0)
    tokens_per_char: float = Field(1.0, gt=0)
    timeout_s: float = Field(600.0, gt=0)
    # 主模型拒答时自动改用这个档案重跑同一次请求（config.toml 里写 options.fallback = "档案名"）；
    # 由 load_config 解析成档案对象，可以是多级链条，见 llm/fallback.py；跨体系可回落到本机 Harness 渠道
    fallback_profile: "ModelProfile | HarnessChannel | None" = None

    @property
    def prompt_byte_limit(self) -> int:
        """单条请求可用的文本字节上限；0 表示未知或没有这个限制。"""
        return 0


class ApiOptions(BaseModel):
    """C-2/D8：API 档案 options 的白名单，只约束 ModelProfile.options（不约束 Harness 顶层字段）。

    取值来自全仓实际读取过的 options 键。默认值只用于类型校验；回填时用 exclude_unset=True，
    保留「键不存在」和「显式写了默认值」的区别（D19）。
    """

    model_config = ConfigDict(extra="forbid")

    stream: bool = False
    include_usage: bool = True
    max_tokens_param: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    stream_idle_s: float = Field(default=300.0, gt=0)
    max_retries: int | None = Field(default=None, ge=0)
    extra_body: dict[str, Any] | None = None
    fallback: str = ""
    fallback_on_quota: bool = False
    refusal_fallback: bool = True
    allow_empty_key: bool = False


class ModelProfile(_TargetBase):
    """模型档案：一个可调用模型的连接信息与能力声明，来自 config.toml 的 [models.<名称>]。"""

    adapter: AdapterType
    model_env: str = ""  # 从该环境变量（.env）读取型号，优先于 model；中转站共用一个地址时靠它区分模型
    api_key_env: str = ""
    base_url: str | None = None
    base_url_env: str = ""  # 从该环境变量（.env）读取接口地址，优先于 base_url；用于中转站
    price_in: float = 0.0  # 美元 / 百万输入 token
    price_out: float = 0.0  # 美元 / 百万输出 token
    price_cache_read: float = 0.0  # 美元 / 百万缓存命中 token；0 或未填表示未知，沿用 price_in
    options: dict[str, Any] = {}  # 适配器专属选项（先用 ApiOptions 校验并只回填显式写出的键）
    # C-9：探测快照把本次实际使用的密钥与请求地址固定在副本里，不进入配置序列化，也不回写盘。
    _probe_api_key_overridden: bool = PrivateAttr(default=False)
    _probe_api_key: str | None = PrivateAttr(default=None)
    _probe_base_url_overridden: bool = PrivateAttr(default=False)
    _probe_base_url: str | None = PrivateAttr(default=None)
    _probe_missing_base_url: bool | None = PrivateAttr(default=None)

    @field_validator("options", mode="before")
    @classmethod
    def _check_options(cls, value: Any) -> dict[str, Any]:
        """用 ApiOptions 严格校验 options，再用 exclude_unset=True 回填，保留「键不存在」语义。"""
        if not isinstance(value, Mapping):
            raise ValueError("options 必须是表（dict）")
        return ApiOptions.model_validate(value).model_dump(exclude_unset=True)

    @model_validator(mode="after")
    def _structured_default_by_adapter(self) -> "ModelProfile":
        """D14：输入里确实没有 structured 时才按 adapter 给缺省值；model_fields_set 保留「没写」信息。

        放在 after 阶段用 object.__setattr__ 填入，不把缺省值算作显式写入，来源标签才能区分
        「默认」与 config.toml；显式写的值（含空串/false）仍由字段校验处理。
        """
        if "structured" not in self.model_fields_set:
            default = _STRUCTURED_DEFAULTS.get(str(self.adapter or ""))
            if default:
                object.__setattr__(self, "structured", default)
        return self

    @property
    def is_configured(self) -> bool:
        return bool(self.model.strip())

    def api_key(self) -> str | None:
        """密钥：Windows 凭据管理器里保存的优先，没有时用环境变量（含 .env）。"""
        if self._probe_api_key_overridden:
            return self._probe_api_key
        if not self.api_key_env:
            return None
        from ..credentials import get_secret  # 延迟导入：只在真正需要密钥时加载 keyring

        return get_secret(self.api_key_env)

    def with_probe_api_key(self, value: str | None) -> "ModelProfile":
        """返回绑定本次探测快照密钥的副本（C-9：请求内容与指纹、脱敏共用同一份凭据）。"""
        copy = self.model_copy()
        copy._probe_api_key_overridden = True
        copy._probe_api_key = value or None
        return copy

    def with_probe_snapshot(
        self, value: str | None, base_url: str | None, *, missing_base_url: bool | None = None
    ) -> "ModelProfile":
        """返回同时绑定快照密钥、实际请求地址与缺地址判定的副本。"""
        copy = self.with_probe_api_key(value)
        copy._probe_base_url_overridden = True
        copy._probe_base_url = base_url or None
        copy._probe_missing_base_url = missing_base_url
        return copy

    @property
    def stream_idle_s(self) -> float:
        """流式请求多久收不到任何数据就当作连接卡住（作为读取超时）。"""
        return float(self.options.get("stream_idle_s", min(self.timeout_s, STREAM_IDLE_SECONDS)))

    def required_api_key(self) -> str:
        """取密钥，没有时说明去哪里填（各家 SDK 自己的报错只说缺凭据，看不出该去哪里填）。

        本机回环地址（以及显式允许空密钥的档案）没有密钥时返回占位串：openai SDK 要求 api_key 非空，
        但本地 Ollama / LM Studio 并不校验它；用户配了真实密钥时仍然优先使用真实密钥。
        """
        key = self.api_key()
        if key:
            return key
        if self.allows_empty_api_key:
            return "local"
        where = f"命令行：在 .env 里设置 {self.api_key_env}" if self.api_key_env else "config.toml 里这个档案没有设置 api_key_env"
        raise LLMError(f"模型档案「{self.name}」缺少密钥：请在设置页填写（{where}）")

    def resolved_base_url(self) -> str | None:
        """实际使用的接口地址：环境变量有非空值就用它，否则用档案里的 base_url，都没有时由适配器决定默认地址。

        .env 里的空值等同于未设置，继续沿用 config.toml 的 base_url。
        """
        if self._probe_base_url_overridden:
            return self._probe_base_url
        if self.base_url_env:
            value = os.environ.get(self.base_url_env, "").strip()
            if value:
                return value
        return self.base_url or None

    def request_url(self) -> str:
        """档案实际请求的接口地址（含各 SDK 在档案没填地址时会自己读取的环境变量）。"""
        if self._probe_missing_base_url is True:
            return ""
        url = (self.resolved_base_url() or "").strip()
        if url:
            return url
        if self.adapter == "anthropic":
            return os.environ.get("ANTHROPIC_BASE_URL", "").strip()
        if self.adapter == "gemini":
            return os.environ.get("GOOGLE_GEMINI_BASE_URL", "").strip()
        if self.adapter == "openai_compat":
            return os.environ.get("OPENAI_BASE_URL", "").strip()
        return ""

    @property
    def requires_explicit_base_url(self) -> bool:
        """该档案是否禁止在无接口地址且未设 OPENAI_BASE_URL 时回退到 OpenAI 官方 api.openai.com。

        规则：仅对 adapter == "openai_compat" 生效。openai SDK 在 base_url=None 时会读进程环境变量
        OPENAI_BASE_URL；只有档案无 base_url 且 OPENAI_BASE_URL 也为空时请求才会真的发往 api.openai.com，
        此时仅 api_key_env == "OPENAI_API_KEY" 允许放行，其余非 OpenAI 密钥必须显式提供接口地址。
        """
        return self.adapter == "openai_compat" and self.api_key_env.strip() != "OPENAI_API_KEY"

    @property
    def missing_base_url(self) -> bool:
        """请求将真的发往 api.openai.com（openai_compat、档案没有显式 base_url）但密钥不是 OPENAI_API_KEY，
        因此缺少必须填写的接口地址。

        两种情况都要拦住：一是档案和 OPENAI_BASE_URL 都没给地址，SDK 会回退到官方；二是进程环境变量
        OPENAI_BASE_URL 本身就指向 api.openai.com。后者虽然“解析出了地址”，但不是用户为这个档案显式填的，
        仍可能把别家的密钥发给 OpenAI。显式写在档案 base_url 里的官方地址不受此限（用户明确知道自己填了什么）。
        """
        if self._probe_missing_base_url is not None:
            # C-9：快照补齐 SDK 默认地址前先冻结原档案的缺地址判定，避免绕过 D-1 防误发保护。
            return self._probe_missing_base_url
        if not self.requires_explicit_base_url:
            return False
        if self.resolved_base_url():
            # 档案里生效的显式地址（base_url / base_url_env 非空）按用户明确指定放行。
            return False
        sdk_url = os.environ.get("OPENAI_BASE_URL", "").strip()
        if not sdk_url:
            return True
        try:
            host = (urlsplit(sdk_url).hostname or "").casefold().rstrip(".")
        except ValueError:
            host = ""
        return host == "api.openai.com"

    def _endpoint_host(self) -> str:
        """实际请求地址的主机名（小写）；地址写坏时返回空串。"""
        try:
            return (urlsplit(self.request_url()).hostname or "").casefold()
        except ValueError:
            return ""

    @property
    def is_local_endpoint(self) -> bool:
        """实际请求是否发往本机回环地址（localhost / 127.0.0.1 / ::1，不把局域网地址算作本机）。"""
        return self._endpoint_host() in LOCAL_HOSTS

    @property
    def allows_empty_api_key(self) -> bool:
        """没有密钥时是否仍可调用。

        只有实际主机名精确等于回环白名单（localhost / 127.0.0.1 / ::1）时才自动免密；
        其他地址一律要真实密钥，局域网无鉴权服务必须额外显式设置 options.allow_empty_key = true。
        只对 OpenAI 兼容适配器生效，且必须先有可用的接口地址：档案漏填地址时请求会发往
        api.openai.com，此时绝不放行，守住 D-1 防护。密钥变量名不合法属于配置错误，同样不放行。
        """
        if self.adapter != "openai_compat" or self.missing_base_url:
            return False
        if self.api_key_env.strip():
            from ..credentials import is_valid_name  # 延迟导入：只在需要判断密钥变量时加载

            if not is_valid_name(self.api_key_env):
                return False
        if self.is_local_endpoint:
            return True
        host = self._endpoint_host()
        if not host:
            return False
        # OpenAI 官方接口一定要真实密钥：不能把占位符发到公网（含把 OPENAI_BASE_URL 指到官方的情况）。
        # 末尾的点不影响 DNS 指向同一个官方主机，这里一并按官方处理。
        if host.rstrip(".") == "api.openai.com":
            return False
        # 非回环地址即使 api_key_env 留空也不自动免密；只有用户显式声明才放行（局域网无鉴权服务）。
        return bool(self.options.get("allow_empty_key", False))

    @property
    def is_harness(self) -> bool:
        """轻量类型判别：ModelProfile 永远是纯 API 档案；本机 Harness 渠道一律用 HarnessChannel 表达。"""
        return False

    @property
    def supports_audio_transport(self) -> bool:
        """底层适配器是否支持发送音频（不代表当前型号一定支持听音频）。"""
        return self.adapter in ("gemini", "openai_compat")

    @property
    def can_transcribe_audio(self) -> bool:
        """是否可用于大模型转写：显式声明 audio = true，且底层适配器能发送音频（C-4）。"""
        return bool(self.audio) and self.supports_audio_transport

    @property
    def fallback_on_quota(self) -> bool:
        """遇到订阅额度用尽（QuotaExhaustedError）时是否回落备用档案；API 档案默认关闭。"""
        return bool(self.options.get("fallback_on_quota", False))

    def auth_issue(self) -> str | None:
        """就绪检查未通过时的简短说明；就绪时返回 None。"""
        if bool(self.api_key()) or self.allows_empty_api_key:
            return None
        return f"缺少密钥 {self.api_key_env}" if self.api_key_env else "缺少密钥"

    @property
    def has_usable_auth(self) -> bool:
        """界面与命令行判断「就绪」时用的统一口径：有真实密钥或允许空密钥。"""
        return bool(self.api_key()) or self.allows_empty_api_key

    def endpoint_label(self) -> str:
        """面向界面的接口地址说明（如实反映实际请求去向，避免把 openai_compat 留空误标为「官方」）。"""
        url = self.resolved_base_url()
        if url:
            return url
        if self.adapter == "anthropic":
            env_anthropic = os.environ.get("ANTHROPIC_BASE_URL", "").strip()
            return f"{env_anthropic}（来自 ANTHROPIC_BASE_URL）" if env_anthropic else "Anthropic 官方"
        if self.adapter == "gemini":
            env_gemini = os.environ.get("GOOGLE_GEMINI_BASE_URL", "").strip()
            return f"{env_gemini}（来自 GOOGLE_GEMINI_BASE_URL）" if env_gemini else "Google 官方"
        env_openai = os.environ.get("OPENAI_BASE_URL", "").strip()
        if env_openai:
            return f"{env_openai}（来自 OPENAI_BASE_URL）"
        if self.requires_explicit_base_url:
            return "未填（需填中转 /v1 地址）"
        return "OpenAI 官方 (api.openai.com)"

    def base_url_hint(self) -> str:
        """设置页接口地址输入框的占位提示，按适配器如实说明留空行为。"""
        if self.adapter == "anthropic":
            return "留空直连 Anthropic 官方；走中转站时填站点根地址"
        if self.adapter == "gemini":
            return "留空直连 Google 官方；走中转站时填站点根地址"
        if os.environ.get("OPENAI_BASE_URL", "").strip():
            return "留空将沿用环境变量 OPENAI_BASE_URL；也可单独填写本档案的 /v1 地址"
        if self.requires_explicit_base_url:
            return "必填：填写中转站或服务商的 /v1 地址（留空无法使用）"
        return "留空将发往 OpenAI 官方 api.openai.com；走中转站时填 /v1 地址"

    def estimate_cost(self, usage: Usage) -> float | None:
        """按档案里的单价估算费用（美元）；没填单价时返回 None。"""
        if not (self.price_in or self.price_out):
            return None
        uncached = max(usage.input_tokens - usage.cache_read_tokens, 0)
        # 0 或未填表示未知，沿用 price_in（与 config.example.toml「不清楚可以先填 0」一致）
        cache_price = self.price_cache_read or self.price_in
        return (
            uncached * self.price_in
            + usage.cache_read_tokens * cache_price
            + usage.output_tokens * self.price_out
        ) / 1_000_000


class HarnessChannel(_TargetBase):
    """本机 Harness 渠道：来自 config.toml 的 [harnesses.<名称>]，字段扁平化，不复用 [models] 的密钥/地址体系。

    与 ModelProfile 的对齐接口（name / model / vision / audio / structured / supports_effort /
    max_context / max_output / tokens_per_char / is_configured / estimate_cost 等）保证流水线、
    计费与 FallbackProvider 可以统一处理两类目标；本机行为（发现 CLI、登录提示、工作区）只在这里实现。
    公共字段由 _TargetBase 提供，本类只声明 Harness 专属字段。
    """

    # 别名（stream_idle_s）和字段名（stream_idle_override）都能校验（populate_by_name 继承自公共基类）：
    # Broker 用 model_dump 按字段名传回，服务端只认别名的旧配置会把它静默丢掉（900 往返后变成 300）。
    harness: str = ""  # claude-code / antigravity / deepseek-harness / codex / custom-acp / acp
    command: str = ""  # 显式可执行文件（发现不到 CLI 时覆盖）
    args: list[str] = []  # custom-acp 等追加的启动参数
    session_mode: SessionMode = "persistent"  # persistent / stateless
    workspace_access: bool = False  # 仅作用于单题问答（qa:*）；非 claude-code 默认关闭
    fallback: str = ""  # 拒答/额度用尽时回落的 API 档案或 Harness 渠道
    fallback_on_quota: bool = True
    pool_max_processes: int = 4
    idle_timeout_s: float = 600.0
    extract_session: ExtractSession = "lecture"  # extract 按讲（lecture）或整门课（course）共享会话
    cleanup_conversation: bool = True
    env: dict[str, str] = {}
    max_concurrency: int = Field(2, ge=1)
    max_retries: int | None = Field(default=None, ge=0)
    ignore_user_config: bool = False  # 仅 codex：屏蔽 ~/.codex/config.toml（与隔离共存）
    isolate_user_config: bool = False  # 仅 codex：每次调用使用独立 CODEX_HOME，只复用登录与 provider
    stream_idle_override: float | None = Field(default=None, alias="stream_idle_s", gt=0)

    @property
    def adapter(self) -> str:
        """兼容外围展示：本机渠道的接入方式统称 harness。"""
        return "harness"

    @property
    def is_harness(self) -> bool:
        return True

    @property
    def harness_kind(self) -> str:
        return self.harness.strip().lower()

    @property
    def uses_persistent_session(self) -> bool:
        """是否走常驻持久会话（Broker、问答流水线、问答页共用同一口径）。

        claude-code 与各 ACP 渠道（规格表里登记过的）支持持久会话，按 session_mode 决定；
        codex 等无状态驱动一律不走持久会话。
        """
        if self.session_mode != "persistent":
            return False
        from .harness.acp import get_acp_spec

        return self.harness_kind == "claude-code" or get_acp_spec(self.harness_kind) is not None

    @property
    def prompt_byte_limit(self) -> int:
        """ACP 渠道的单条消息上限；API 与其他 Harness 没有登记限制时返回 0。"""
        from .harness.acp import get_acp_spec

        spec = get_acp_spec(self.harness_kind)
        return spec.max_prompt_bytes if spec is not None else 0

    def mounts_workspace(self, purpose: str) -> bool:
        """该渠道在这个用途下是否真的会挂载课程工作区（与 Broker.workspace_for 同一口径）。

        只有常驻会话、purpose 以 qa: 开头、且显式开启 workspace_access 才挂载；
        extract 等非问答步骤和无状态调用即使勾了工作区也不会挂。
        """
        return (
            self.uses_persistent_session
            and (purpose or "").startswith("qa:")
            and bool(self.workspace_access)
        )

    def runtime_fingerprint(self, resolved_command: str | None = None) -> str:
        """C-12 渠道运行时指纹：只含影响常驻进程/原生会话语义的字段，不含调度字段与按请求变化的 effort。

        命令路径取「解析后的可执行文件」；env 只记录键名与值的不可逆摘要，不把原值写进指纹或映射文件。
        这里的 structured 是 C-7 的生效值（别名折算后），所以只改写法、不改发送方式的配置不会重建会话。
        """
        if resolved_command is None:
            resolved = self.harness_resolved()
            resolved_command = str(resolved.executable) if resolved is not None else ""
        env_digest = {
            str(key): _safe_summary(str(value))
            for key, value in sorted((self.env or {}).items(), key=lambda item: str(item[0]))
        }
        payload = {
            "adapter": "harness",
            "harness": self.harness_kind,
            "model": self.model,
            "command": str(resolved_command or ""),
            "args": [str(item) for item in (self.args or [])],
            "env": env_digest,
            "isolate_user_config": bool(self.isolate_user_config),
            "ignore_user_config": bool(self.ignore_user_config),
            "workspace_access": bool(self.workspace_access),
            "session_mode": self.session_mode,
            "structured": effective_structured(self),
            "max_context": self.max_context,
            "tokens_per_char": self.tokens_per_char,
            "max_output": self.max_output,
            "supports_effort": bool(self.supports_effort),
            "extract_session": self.extract_session,
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()

    @property
    def harness_command(self) -> str:
        return self.command.strip()

    @property
    def api_key_env(self) -> str:
        return ""

    @property
    def base_url_env(self) -> str:
        return ""

    @property
    def model_env(self) -> str:
        return ""

    @property
    def is_configured(self) -> bool:
        return bool(self.model.strip())

    @property
    def stream_idle_s(self) -> float:
        if self.stream_idle_override is not None:
            return float(self.stream_idle_override)
        return float(min(self.timeout_s, STREAM_IDLE_SECONDS))

    @property
    def missing_base_url(self) -> bool:
        return False

    @property
    def requires_explicit_base_url(self) -> bool:
        return False

    @property
    def is_local_endpoint(self) -> bool:
        return False

    @property
    def allows_empty_api_key(self) -> bool:
        return False

    @property
    def options(self) -> dict[str, Any]:
        """旧驱动与配置编辑代码经 options.* 读取的兼容视图，值全部来自本表的扁平字段。"""
        return {
            "harness": self.harness,
            "command": self.command,
            "args": self.args,
            "session_mode": self.session_mode,
            "workspace_access": self.workspace_access,
            "fallback": self.fallback,
            "fallback_on_quota": self.fallback_on_quota,
            "pool_max_processes": self.pool_max_processes,
            "idle_timeout_s": self.idle_timeout_s,
            "extract_session": self.extract_session,
            "cleanup_conversation": self.cleanup_conversation,
            "env": self.env,
            "max_concurrency": self.max_concurrency,
            "max_retries": self.max_retries,
            "ignore_user_config": self.ignore_user_config,
            "isolate_user_config": self.isolate_user_config,
            "stream_idle_s": self.stream_idle_override,
        }

    def request_url(self) -> str:
        return ""

    def harness_resolved(self) -> Any:
        """离线查找本机 Harness 可执行文件（带进程内缓存）；命令指向 .ps1 时返回 None。"""
        if not self.harness_kind or self.harness_command.lower().endswith(".ps1"):
            return None
        from .harness.discovery import resolve_harness_command

        return resolve_harness_command(self.harness_kind, self.harness_command)

    def auth_issue(self) -> str | None:
        """就绪检查未通过时的简短说明；就绪时返回 None。"""
        from .harness.discovery import get_harness_spec

        if not self.harness_kind:
            return "未填写 harness"
        spec = get_harness_spec(self.harness_kind)
        if spec is None:
            return f"未知的 Harness：{self.harness_kind}"
        if self.harness_command.lower().endswith(".ps1"):
            return "command 不支持 .ps1，请改填 .exe 或 .cmd"
        if self.harness_resolved() is None:
            return f"未找到本机 CLI（{spec.display_name}）"
        return None

    @property
    def has_usable_auth(self) -> bool:
        return self.auth_issue() is None

    def endpoint_label(self) -> str:
        """面向界面的去向说明（不含用户主目录与用户名）。"""
        from .harness.discovery import get_harness_spec

        spec = get_harness_spec(self.harness_kind)
        if spec is None:
            return f"电脑上的工具（不认识：{self.harness_kind or '空'}）"
        resolved = self.harness_resolved()
        if resolved is None:
            return f"电脑上的 {spec.display_name}（没找到）"
        return f"电脑上的 {spec.display_name}（{resolved.filename}）"

    def base_url_hint(self) -> str:
        return "用已经登录的账号，不用填地址"

    @property
    def supports_audio_transport(self) -> bool:
        """底层驱动是否支持发送音频（Antigravity 经 read_file 听音频）。"""
        return self.harness_kind == "antigravity"

    @property
    def is_antigravity_gemini(self) -> bool:
        """是否为本机 Antigravity 的 Gemini 渠道（非 Claude 型号，可经 read_file 听音频）。"""
        if self.harness_kind != "antigravity":
            return False
        model = self.model.strip().lower()
        return bool(model) and "claude" not in model

    @property
    def can_transcribe_audio(self) -> bool:
        """是否可用于大模型转写：底层驱动支持音频，且显式声明 audio = true 或为 Antigravity Gemini。

        C-4：非 antigravity 渠道即使写了 audio = true 也不能发送音频（按不支持处理）。
        """
        return self.supports_audio_transport and (bool(self.audio) or self.is_antigravity_gemini)

    def estimate_cost(self, usage: Usage) -> float | None:
        """本机订阅额度没有单价，费用统计返回 None（界面显示「未填单价」）。"""
        return None


Target = ModelProfile | HarnessChannel


def _structured_kind(kind: str) -> str:
    """把 adapter / harness 种类折成 C-7 生效表的行名（未单列的 ACP 渠道统一走 acp 行）。"""
    key = (kind or "").strip().lower()
    return key if key in STRUCTURED_EFFECTIVE else "acp"


def effective_structured(target: ModelProfile | HarnessChannel) -> str:
    """C-7：档案的 structured 实际按什么方式发送（native / json_schema / json_object / prompt）。"""
    kind = target.harness_kind if isinstance(target, HarnessChannel) else target.adapter
    table = STRUCTURED_EFFECTIVE[_structured_kind(kind)]
    mode = target.structured if target.structured in table else "prompt"
    return table[mode]


def structured_choices(kind: str) -> list[dict[str, Any]]:
    """供设置页结构化下拉框渲染：推荐值在前，别名归入「兼容写法（等同 X，会提示）」分组。

    所有取值的集合始终等于加载/写入接受的 STRUCTURED_MODES（别名照常可选，只是会提示）。
    """
    table = STRUCTURED_EFFECTIVE[_structured_kind(kind)]
    groups: list[dict[str, Any]] = [{
        "label": "推荐",
        "options": [
            {"value": mode, "label": _STRUCTURED_CHOICE_LABELS[mode]}
            for mode in STRUCTURED_MODES if table[mode] == mode
        ],
    }]
    aliases: dict[str, list[str]] = {}
    for mode in STRUCTURED_MODES:
        if table[mode] != mode:
            aliases.setdefault(table[mode], []).append(mode)
    for effective, modes in aliases.items():
        groups.append({
            "label": f"兼容写法（等同 {effective}，会提示）",
            "options": [
                {"value": mode, "label": f"{_STRUCTURED_CHOICE_LABELS[mode]}（实际按 {effective} 发送）"}
                for mode in modes
            ],
        })
    return groups


def _system_with_schema(system: str | None, schema: type[BaseModel] | None, mode: str) -> str:
    """C-7：生效模式不把 schema 交给服务端参数时（prompt / json_object），把 schema 说明拼进 system。"""
    text = system or ""
    if schema is not None and mode in ("prompt", "json_object"):
        text = f"{text}\n\n{schema_instruction(schema)}".strip()
    return text


OutT = TypeVar("OutT")
SchemaT = TypeVar("SchemaT", bound=BaseModel)


@dataclass
class LLMResult(Generic[OutT]):
    output: OutT
    usage: Usage
    model: str
    # 实际作答的档案：主模型拒答或额度用尽、由备用档案接手时是备用档案，正常情况就是主档案本身
    used_profile: ModelProfile | HarnessChannel | None = None
    fallback_used: bool = False  # 这份结果是备用档案给的（主模型拒答或额度用尽）
    fallback_reason: str = ""  # "quota" / "refusal"
    fallback_reset_at: str = ""  # QuotaExhaustedError 携带的预计恢复时间（若有）


def billed_profile(result: LLMResult[Any], intended: ModelProfile | HarnessChannel) -> ModelProfile | HarnessChannel:
    """记账和展示用的档案：正常是本来指定的档案，换过模型时是实际作答的备用档案。"""
    if result.fallback_used and result.used_profile is not None:
        return result.used_profile
    return intended


def fallback_metadata(result: LLMResult[Any], intended: ModelProfile | HarnessChannel) -> dict[str, str] | None:
    """若结果由备用档案接手，返回界面和任务摘要用的结构化回落信息。"""
    if not result.fallback_used:
        return None
    used = billed_profile(result, intended)
    info: dict[str, str] = {"from": intended.name, "to": used.name, "model": used.model}
    if result.fallback_reason:
        info["reason"] = result.fallback_reason
    if result.fallback_reset_at:
        info["reset_at"] = result.fallback_reset_at
    return info


# 各家 CLI 的额度重置提示多为英文短语（"Resets in 22h57m17s" / "try again at 3pm"），界面里转成中文说法
_RESET_RELATIVE = re.compile(r"^\s*(?:resets?|try again)\s+in\s+(.+?)\s*$", re.IGNORECASE)
_RESET_AFTER = re.compile(r"^\s*try again after\s+(.+?)\s*$", re.IGNORECASE)
_RESET_ABSOLUTE = re.compile(r"^\s*(?:resets?|try again)\s+at\s+(.+?)\s*$", re.IGNORECASE)


def reset_clause(reset_at: str) -> str:
    """把额度预计恢复时间转成中文短句（如「预计 22h57m17s 后恢复」）；没有时返回空串。"""
    text = (reset_at or "").strip()
    if not text:
        return ""
    relative = _RESET_RELATIVE.match(text) or _RESET_AFTER.match(text)
    if relative:
        return f"预计 {relative.group(1)} 后恢复"
    absolute = _RESET_ABSOLUTE.match(text)
    return f"预计 {absolute.group(1) if absolute else text} 恢复"


class LLMError(RuntimeError):
    """模型调用失败：拒答、输出被截断、能力不支持等。usage 记录失败前已消耗的用量。"""

    def __init__(self, message: str, usage: Usage | None = None) -> None:
        super().__init__(message)
        self.usage = usage or Usage()


class StructuredOutputError(LLMError):
    """结构化输出连续两次没有通过校验。"""


class TruncatedOutputError(LLMError):
    """模型输出达到上限被截断（API 适配器的 max_tokens / stop_reason，或 Harness CLI 的截断信号）。

    错误翻译和探针按这个类型判断，不再用正则匹配文案；usage 记录截断前已消耗的用量。
    """


class InputTooLargeError(LLMError):
    """单条请求的文本超过 ACP 服务端能完整接收的字节上限。"""


class ModelUnavailableError(LLMError):
    """所选型号已下线或 ACP 服务端不再接受它。"""


class EmptyResponseError(LLMError):
    """模型没有返回可用的结果（空结果，或中转站代替结果返回的拦截说明），多半是上游的内容审核拦截了这次输入
    （同一输入重试通常仍被拦截）。"""


class ContentBlockedError(EmptyResponseError):
    """上游的内容审核在请求阶段就拒绝了这次输入（HTTP 400 / INVALID_ARGUMENT，流式请求时表现为数据块里的拒绝），
    一个 token 的结果都没有产生。

    和「返回了拦截说明」是同一种情况，处理方法也一样：原样重试仍会被拦，要换办法——转写时把音频切小再试。
    实测（Gemini 3.8 Flash + 药理学第 8 讲）：10 分钟的片段返回 400「blocked by Gemini's filters」，
    对半切成两个 5 分钟仍有一半被拦，再切成四个 2.5 分钟就全部转写成功。
    """


class RefusalError(EmptyResponseError):
    """模型按自己的安全策略拒绝作答（Anthropic 的 stop_reason: refusal、OpenAI 系的 content_filter / refusal），
    没有可用的结果。

    和「输入被上游过滤」不是一回事：这类拒答往往换个模型就能做（实测病毒学第 4 讲的知识点整理，
    Claude 以 category=bio 拒绝，同样输入 Gemini 一次通过），所以档案配了 `options.fallback` 时由
    FallbackProvider 自动换下一个档案重跑。category 是厂商给的原因分类，没有时为空串。
    """

    def __init__(self, message: str, usage: Usage | None = None, category: str = "") -> None:
        super().__init__(message, usage)
        self.category = category


class QuotaExhaustedError(LLMError):
    """本机 Harness 订阅额度（如 5 小时/周配额）或账号配额已用尽，短时间内重试无意义。

    档案开启 options.fallback_on_quota（本机 Harness 默认开启）并配了 options.fallback 时，
    由 FallbackProvider 自动回落到备用档案（如 API/中转档案）继续完成任务。
    """

    def __init__(self, message: str, usage: Usage | None = None, reset_at: str = "") -> None:
        super().__init__(message, usage)
        self.reset_at = reset_at


# 各家在请求阶段被内容审核拦下时的说法（中转站多把上游原文透传过来）：命中就当内容拦截，不当成普通的请求错误，
# 否则转写会因为一片被拦而整个任务失败。措辞按各家文档和实测整理，认不出的一律按普通 400 处理。
_FILTER_HINTS = re.compile(
    r"blocked by .{0,30}filters?"
    r"|content[_ ]?filter"
    r"|content management polic"
    r"|responsible ai"
    r"|prohibited[_ ]?content"
    r"|inappropriate content"
    r"|safety system|safety polic"
    r"|usage polic"
    r"|内容(审核|安全|过滤)"
    r"|(敏感|违规|不当)[^。，,]{0,8}内容",
    re.IGNORECASE,
)


def looks_content_blocked(text: str) -> bool:
    """这段错误说明是不是「被内容审核拦下了这次输入」。"""
    return bool(_FILTER_HINTS.search(text))


# 中转站透传的模型安全拒答说法（实测 Claude 经中转站抛 APIError「claude refusal (bio)」）；
# 仅匹配明确拒答措辞，不把网络层的 connection refused、鉴权、限流、模型不存在等普通错误误判为拒答。
_REFUSAL_HINTS = re.compile(
    r"\brefusal\b"
    r"|(?:model|claude|assistant|request|output|response|safety)[^.\n]{0,20}\brefused\b"
    r"|\brefused\s+to\s+(?:answer|respond|comply|generate|fulfill|process)\b",
    re.IGNORECASE,
)
_REFUSAL_CATEGORY = re.compile(
    r"\brefusal\b\s*\(\s*([a-z0-9_-]{1,32})\s*\)"
    r"|\bcategory\b\s*[\"']?\s*[:=]\s*[\"']?([a-z0-9_-]{1,32})",
    re.IGNORECASE,
)


def refusal_from_error(
    detail: str,
    profile: ModelProfile | None = None,
    usage: Usage | None = None,
) -> RefusalError | None:
    """识别中转站透传的拒答报错并构造 RefusalError；与内容审核拦截冲突时内容拦截优先，其余返回 None。"""
    if not detail or looks_content_blocked(detail) or not _REFUSAL_HINTS.search(detail):
        return None
    match = _REFUSAL_CATEGORY.search(detail)
    category = next((group.lower() for group in match.groups() if group), "") if match else ""
    reason = f"（category={category}）" if category else ""
    hint = (
        ""
        if profile is not None and profile.fallback_profile is not None
        else "，可以在模型档案里配置 options.fallback 换一个模型重试"
    )
    prefix = f"模型档案「{profile.name}」的" if profile is not None and profile.name else ""
    return RefusalError(f"{prefix}模型以安全原因拒答{reason}{hint}：{detail[:260]}", usage, category)


RETRY_DELAYS = (5.0, 20.0, 60.0)  # 临时错误重试前等待的秒数（共重试三次）
# 服务端暂时不可用：请求超时、冲突、限流、内部错误、网关错误、容量不足、过载（与 SDK 自带重试的范围相同）。
# 中转站号池容量不足（503 No capacity available）往往要等几十秒才恢复（M4 验收实测），SDK 的快速重试不够
BUSY_STATUS = frozenset({408, 409, 429, 500, 502, 503, 504, 529})
# 流式请求多久收不到任何数据就当作连接卡住（档案选项 stream_idle_s 可调）。M4 验收：中转站接受了请求却一直
# 不返回，每次都等满 600 秒超时，加上 SDK 和外层的重试，一个转写片段卡了一小时
STREAM_IDLE_SECONDS = 300.0
CallT = TypeVar("CallT")


def retry_transient(
    call: Callable[[], CallT],
    connection_errors: tuple[type[BaseException], ...],
    name: str,
    *,
    max_retries: int | None = None,
) -> CallT:
    """临时错误等一会儿重发，重试几次仍失败时转成 LLMError；其他异常照常抛出。

    临时错误指 connection_errors 里的连接错误（含超时、流式读到一半断开），以及状态码在 BUSY_STATUS 里的接口错误
    （各家 SDK 的接口错误都带 status_code）。重试只在这里做一层：适配器创建客户端时关掉 SDK 自带的重试，
    否则两层相乘，卡住的请求要等很久才报错。max_retries=0 时不重试，立即返回错误（用于探活）。
    """
    selected = RETRY_DELAYS if max_retries is None else RETRY_DELAYS[: max(0, int(max_retries))]
    delays = list(selected)
    while True:
        try:
            return call()
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            if status is None:
                status = getattr(exc, "code", None)  # google-genai 的 APIError 用 code 表示状态码
            if not (isinstance(exc, connection_errors) or status in BUSY_STATUS):
                raise
            if not delays:
                tried = f"，重试 {len(selected)} 次仍失败，请稍后重新提交" if selected else ""
                raise LLMError(
                    f"模型档案「{name}」暂时不可用（连接中断或服务端繁忙）{tried}："
                    f"{type(exc).__name__}: {str(exc)[:300]}"
                ) from exc
            time.sleep(delays.pop(0))


def schema_instruction(schema: type[BaseModel]) -> str:
    """给不支持原生结构化输出的模型用：把 JSON Schema 写进提示词。"""
    schema_json = json.dumps(
        schema.model_json_schema(), ensure_ascii=False, separators=(",", ":")
    )
    return (
        "输出格式：只输出一个 JSON 对象，以 { 开头、以 } 结尾；"
        "不加代码块标记，JSON 前后不要有任何文字。\n"
        "字段名、类型和必填项以下面的 JSON Schema 为准，不要添加 Schema 里没有的字段。\n"
        "字符串里的英文双引号、反斜杠和换行要按 JSON 规则转义，"
        "例如 LaTeX 的 \\frac 写成 \\\\frac。\n"
        "<output_schema>\n"
        f"{schema_json}\n"
        "</output_schema>"
    )


_OBJECT_START = re.compile(r'\{[ \t\r\n]*"')  # JSON 对象开头：{ 后（可有空白）紧跟键名；说明文字里的 {1}、{完成} 不算
_DECODER = json.JSONDecoder()
# 只匹配响应最开头、已经闭合的思考块（允许前导空白、UTF-8 BOM 和连续多个块）；
# 正文 JSON 字符串里的 <think> 字面量不受影响。BOM 不算 Python 的 \s，必须显式放进字符类。
_LEADING_THINK = re.compile(r"^[\s\ufeff]*(?:<think\b[^>]*>[\s\S]*?</think>[\s\ufeff]*)+", re.IGNORECASE)
_THINK_OPEN = re.compile(r"^[\s\ufeff]*<think\b", re.IGNORECASE)
_THINK_UNCLOSED = (
    "模型输出停留在未结束的 <think> 思考块中，尚未生成 JSON 结果；请调大 max_output 或关闭思考模式"
)


def strip_thinking(text: str) -> str:
    """剥离响应开头已经闭合的 <think>…</think> 思考块；未闭合时明确报错，交给纠错重试。

    只处理开头：计算机课程可能在 JSON 字符串里讲到 <think> 标签，全局替换会破坏合法内容。
    模型在思考阶段耗尽输出、没有开始写答案时，绝不从思考草稿里抓取半成品 JSON。
    """
    stripped = _LEADING_THINK.sub("", text)
    if _THINK_OPEN.match(stripped):
        raise ValueError(_THINK_UNCLOSED)
    return stripped


def extract_json_text(text: str) -> str:
    """取出模型输出中的 JSON 对象文本，兼容 ```json 代码块和前后多余文字（含前后文字里的花括号）。

    先剥离开头已经闭合的 <think> 思考块；思考块里常出现草稿 JSON，不跳过会误取半成品。
    从第一个像对象开头的位置完整解析一个对象；解析不了（多半是输出被截断）时退回“第一个 { 到最后一个 }”，
    让校验照常报出截断位置，修正提示与重试不变。
    不逐个 `{` 位置循环尝试、也不优先取 ```json 代码块：合法输出正文里含 "```json\\n{}\\n```" 时会被误判成内层对象，
    深层嵌套还会抛 RecursionError 绕过重试。
    """
    text = strip_thinking(text)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("输出中找不到 JSON 对象")
    match = _OBJECT_START.search(text, start)
    if match is not None:
        try:
            _, stop = _DECODER.raw_decode(text, match.start())
        except (ValueError, RecursionError):  # 截断、不合法，或嵌套过深（json 扫描器抛 RecursionError）
            pass
        else:
            return text[match.start() : stop]
    return text[start : end + 1]


def parse_structured(text: str, schema: type[SchemaT]) -> SchemaT:
    return schema.model_validate_json(extract_json_text(text))


def _format_validation_error(error: Exception) -> str:
    """把校验失败压成最多 8 行、1200 字的短说明；不回显模型原始输入值。"""
    if isinstance(error, ValidationError):
        lines: list[str] = []
        for item in error.errors(include_input=False, include_url=False)[:8]:
            loc = ".".join(str(part) for part in (item.get("loc") or ())) or "（根）"
            msg = str(item.get("msg") or "校验失败")
            lines.append(f"- {loc}: {msg}")
        detail = "\n".join(lines)
    else:
        detail = str(error)[:300]
    return detail[:1200]


def _repair_hint(error: Exception, schema: type[BaseModel] | None = None) -> str:
    schema_name = schema.__name__ if schema is not None else "JSON"
    return (
        f"上一次输出没有通过 {schema_name} 校验，问题如下：\n"
        f"{_format_validation_error(error)}\n"
        "请重新完成同样的任务，输出完整、合法的 JSON 对象，并避开上述问题。"
    )


def _repair_hint_persistent(error: Exception, schema: type[BaseModel] | None = None) -> str:
    """持久会话版纠错提示：只让模型修正上一轮 JSON，不重发资料（H-7 使用）。"""
    schema_name = schema.__name__ if schema is not None else "JSON"
    return (
        f"你上一条回复没有通过 {schema_name} 校验，问题如下：\n"
        f"{_format_validation_error(error)}\n"
        "请只修正这些问题，重新输出完整的 JSON 对象。"
        "内容沿用上一条，不要重新分析资料，不要道歉或解释，不加代码块标记。"
    )


class LLMProvider(ABC):
    """所有模型适配器的基类。子类只需实现 `_complete`，校验与重试在这里统一处理。"""

    def __init__(self, profile: ModelProfile | HarnessChannel) -> None:
        if not profile.is_configured:
            raise LLMError(f"模型档案「{profile.name}」没有填写 model")
        # target 是统一的新称呼；profile 保留为只读别名，兼容外围计费/能力读取代码（API 适配器零修改）
        self.target = profile
        self.profile = profile

    @abstractmethod
    def _complete(
        self,
        parts: Sequence[Part],
        *,
        system: str | None,
        schema: type[BaseModel] | None,
        effort: Effort | None,
        max_tokens: int,
    ) -> tuple[str, Usage]:
        """调用一次模型，返回原始文本和用量；schema 不为空时，输出应是符合该结构的 JSON。"""

    def list_remote_models(self) -> list[str]:
        """列出服务端可用的模型名，方便填写配置。"""
        raise NotImplementedError(f"{type(self).__name__} 不支持列出模型")

    def generate_text(
        self,
        parts: Sequence[Part],
        *,
        system: str | None = None,
        effort: Effort | None = None,
        max_tokens: int | None = None,
    ) -> LLMResult[str]:
        self._check_parts(parts)
        text, usage = self._complete(
            parts, system=system, schema=None, effort=effort,
            max_tokens=max_tokens or self.profile.max_output,
        )
        return LLMResult(text, usage, self.profile.model, self.profile)

    def _repair_parts(
        self, parts: Sequence[Part], error: Exception, schema: type[BaseModel] | None = None
    ) -> Sequence[Part]:
        """H-7：结构化校验失败后第二次调用要附带的输入。默认（无状态）重发原资料 + 无状态版修复提示。"""
        return [*parts, TextPart(_repair_hint(error, schema))]

    def generate_structured(
        self,
        parts: Sequence[Part],
        schema: type[SchemaT],
        *,
        system: str | None = None,
        effort: Effort | None = None,
        max_tokens: int | None = None,
        retry_invalid: bool = True,
        stateless_parts: Sequence[Part] | None = None,
    ) -> LLMResult[SchemaT]:
        """要求模型输出符合 schema 的 JSON；retry_invalid 为真时校验失败附错误信息重试一次。

        探活类请求传 retry_invalid=False，确保一次请求就能判断服务端是否支持结构化输出。
        stateless_parts 是「无状态路径」用的完整历史版输入：持久 Harness 仍用 parts，
        API 等无状态适配器以及回退直连的 Harness 改用它（见 FallbackProvider / HarnessProvider）。
        """
        self._check_parts(parts)
        if stateless_parts is not None:
            self._check_parts(stateless_parts)
        limit = max_tokens or self.profile.max_output
        usage = Usage()
        # API 档案天然无状态：有完整历史版就直接用它；HarnessProvider 自己按持久/直连选择
        base_parts = (
            stateless_parts
            if stateless_parts is not None and not isinstance(self.profile, HarnessChannel)
            else parts
        )
        attempt_parts: Sequence[Part] = base_parts
        failure: ValueError | None = None
        token = _STATELESS_PARTS.set(stateless_parts)
        try:
            for _ in range(2 if retry_invalid else 1):
                try:
                    text, call_usage = self._complete(
                        attempt_parts, system=system, schema=schema, effort=effort, max_tokens=limit
                    )
                    usage = usage + call_usage
                    return LLMResult(parse_structured(text, schema), usage, self.profile.model, self.profile)
                except LLMError as exc:
                    # 第二次重试抛出 LLMError 时，把前面已消耗的用量合并进异常，防止漏记账
                    if usage != Usage():
                        exc.usage = usage + exc.usage
                    raise
                except ValueError as error:  # 含 pydantic.ValidationError
                    failure = error
                    attempt_parts = self._repair_parts(base_parts, error, schema)
        finally:
            _STATELESS_PARTS.reset(token)
        raise StructuredOutputError(
            f"模型档案「{self.profile.name}」两次输出都不符合 {schema.__name__}：{failure}", usage
        ) from failure

    def _check_parts(self, parts: Sequence[Part]) -> None:
        if not self.profile.vision and any(isinstance(p, ImagePart) for p in parts):
            raise LLMError(f"模型档案「{self.profile.name}」不支持图片输入（vision = false）")
        if not self.profile.can_transcribe_audio and any(isinstance(p, AudioPart) for p in parts):
            if self.profile.audio:
                detail = "当前接入方式不能发送音频"
            else:
                detail = "audio = false"
            raise LLMError(f"模型档案「{self.profile.name}」不支持音频输入（{detail}）")


# C-2：公共基类的 fallback_profile 前向引用到两个子类，两个子类都定义完成后再解析。
_TargetBase.model_rebuild()
ModelProfile.model_rebuild()
HarnessChannel.model_rebuild()
