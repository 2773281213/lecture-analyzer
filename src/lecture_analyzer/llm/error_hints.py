"""配置与运行错误的统一 Issue 结构，以及地址诊断与错误翻译规则（C-4 / C-14 / C-16）。

这里只放不依赖具体页面、也不读写配置的纯诊断逻辑：
- diagnose_base_url(adapter, url)：对接口地址做静态诊断，只给建议、不改写地址；
- diagnose(exc, target)：把异常翻译成带字段与建议值的 Issue，供探针和设置页使用；
- structured_fallback(target)：结构化失败时按当前生效模式降一档（C-8 与本模块共用）。

web 层不再另建规则表：只把 Issue.field 映射到卡片控件锚点，并展示 Issue 的建议值。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Literal
from urllib.parse import urlsplit

from .base import (
    HarnessChannel,
    InputTooLargeError,
    ModelProfile,
    ModelUnavailableError,
    QuotaExhaustedError,
    TruncatedOutputError,
    effective_structured,
    reset_clause,
)

IssueLevel = Literal["parse_error", "profile_unusable", "hint"]
Target = ModelProfile | HarnessChannel


@dataclass(frozen=True)
class Issue:
    """一条配置/运行问题。

    - parse_error：config.toml 无法解析，整份加载失败（load_config 仍抛 ConfigError）；
    - profile_unusable：某个档案或步骤引用不可用，message 写明原因与受影响的步骤；
    - hint：建议修改，不影响使用。

    target 是档案引用（API 档案用裸名，Harness 用 harness:<name>，全局问题留空）；field 是要改的
    字段路径（与表单 name 一致，如 options.stream）；suggested 是建议值，None 表示没有建议值。
    """

    level: IssueLevel
    code: str
    target: str = ""
    field: str = ""
    message: str = ""
    suggested: Any = None


# ---------- C-14 地址静态诊断 ----------

# 这些官方域名本来就不需要 /v1 段（与 llm/presets.py 的预设一致，只按域名匹配，不依赖档案里的预设来源）
_VERSIONLESS_EXEMPT_HOSTS = frozenset({"api.deepseek.com", "open.bigmodel.cn"})
_GEMINI_OFFICIAL_HOST = "generativelanguage.googleapis.com"
_OPENAI_CHAT_SUFFIX = re.compile(r"/chat/completions/?$", re.IGNORECASE)
_ANTHROPIC_V1_SUFFIX = re.compile(r"/v1/?$", re.IGNORECASE)
_GEMINI_UNSUPPORTED_PATH = re.compile(r"/(?:v1beta|v1|openai)(?:/|$)", re.IGNORECASE)
_VERSION_SEGMENT = re.compile(r"/v\d+(?:/|$)", re.IGNORECASE)


def _split_url(url: str) -> tuple[str, str]:
    """返回 (主机名, 路径)；地址写坏时按字符串处理，不抛异常。"""
    text = (url or "").strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return "", text
    return (parts.hostname or "").casefold().rstrip("."), parts.path or ""


def diagnose_base_url(adapter: str, url: str) -> list[Issue]:
    """C-14：对接口地址做静态诊断，返回 Issue 列表（只给建议，不修改传入的地址）。

    - openai_compat 以 /chat/completions 结尾 → profile_unusable（执行前由 ensure_target_usable 拒绝）；
    - openai_compat 没有 /v+数字 段且域名不在例外表 → hint（补 /v1）；
    - anthropic 以 /v1 结尾 → hint（SDK 会拼成 /v1/v1/messages，但只提示，不改写）；
    - gemini 地址里含 /v1、/v1beta 或 /openai → hint；
    - gemini 官方模式但实际请求主机不是官方主机 → hint。
    """
    text = (url or "").strip()
    if not text:
        return []
    host, path = _split_url(text)
    if adapter == "openai_compat":
        if _OPENAI_CHAT_SUFFIX.search(text):
            stripped = _OPENAI_CHAT_SUFFIX.sub("", text).rstrip("/") or text
            return [Issue(
                "profile_unusable", "base_url.chat_completions_suffix", field="base_url",
                message="接口地址以 /chat/completions 结尾，SDK 会再拼一次；请去掉这个后缀。",
                suggested=stripped,
            )]
        if not _VERSION_SEGMENT.search(path) and host not in _VERSIONLESS_EXEMPT_HOSTS:
            base = text.rstrip("/")
            return [Issue(
                "hint", "base_url.missing_version", field="base_url",
                message="接口地址里没有 /v1 段，多数 OpenAI 兼容服务需要补上 /v1；少数服务（如 DeepSeek）可不带。",
                suggested=f"{base}/v1",
            )]
        return []
    if adapter == "anthropic":
        if _ANTHROPIC_V1_SUFFIX.search(text):
            stripped = _ANTHROPIC_V1_SUFFIX.sub("", text).rstrip("/") or text
            return [Issue(
                "hint", "base_url.anthropic_v1_suffix", field="base_url",
                message="Anthropic 地址以 /v1 结尾，SDK 会拼成 /v1/v1/messages；建议去掉这个后缀。",
                suggested=stripped,
            )]
        return []
    if adapter == "gemini":
        if _GEMINI_UNSUPPORTED_PATH.search(path):
            return [Issue(
                "hint", "base_url.gemini_version_suffix", field="base_url",
                message="Gemini 原生接口的地址里不要包含 /v1、/v1beta 或 /openai："
                        "官方直连建议留空，原生中转建议填站点根地址。",
                suggested="",
            )]
        if host and host != _GEMINI_OFFICIAL_HOST:
            return [Issue(
                "hint", "base_url.gemini_official_host", field="base_url",
                message=f"当前是 Gemini 官方模式，但实际请求地址的主机是 {host}；"
                        "请清空地址或 SDK 环境变量，或切回中转。",
                suggested="",
            )]
        return []
    return []


# ---------- C-8 / C-16 共用的结构化降档 ----------

_STRUCTURED_ORDER: dict[str, tuple[str, ...]] = {
    "openai_compat": ("json_schema", "json_object", "prompt"),
    "gemini": ("native", "json_object", "prompt"),
    "anthropic": ("native", "prompt"),
    "claude-code": ("native", "prompt"),
    "codex": ("native", "prompt"),
    "acp": ("prompt",),
}


def structured_fallback(target: Target) -> str | None:
    """按当前生效的结构化模式往下一档给建议；已经是 prompt 或未知模式时返回 None。"""
    mode = effective_structured(target)
    kind = target.harness_kind if isinstance(target, HarnessChannel) else target.adapter
    order = _STRUCTURED_ORDER.get(kind, _STRUCTURED_ORDER["acp"])
    if mode not in order:
        return None
    index = order.index(mode)
    return order[index + 1] if index + 1 < len(order) else None


# ---------- C-16 错误翻译规则表 ----------

_AUTH_TEXT = re.compile(r"invalid[_ ]?api[_ ]?key|invalid_api_key|incorrect api key", re.IGNORECASE)
_MODEL_NOT_FOUND_TEXT = re.compile(
    r"model_not_found"
    r"|(?:model|模型)[^\n]{0,80}(?:does not exist|not found|不存在|无可用渠道)"
    r"|(?:does not exist|not found)[^\n]{0,40}(?:model|模型)",
    re.IGNORECASE,
)
_TOKEN_PARAM_TEXT = re.compile(
    r"(?:max[ _]tokens|max[ _]completion[ _]tokens)[^\n]{0,120}"
    r"(?:unsupported|not supported|unknown|unrecognized|unexpected|invalid parameter|"
    r"not allowed|deprecated|does not support|use [^\n]{0,60} instead|不支持|未知参数|参数错误)"
    r"|(?:unsupported|unknown|unrecognized|unexpected|invalid|does not support|not support|不支持)"
    r"[^\n]{0,40}(?:parameter|field|argument)?[^\n]{0,20}"
    r"(?:max[ _]tokens|max[ _]completion[ _]tokens)",
    re.IGNORECASE,
)
_MAX_OUTPUT_TEXT = re.compile(
    r"(?:max[ _]tokens|max[ _]completion[ _]tokens|max[ _]output[ _]tokens|max_output|max output)"
    r"[^\n]{0,100}"
    r"(?:exceed|too (?:large|long|big)|greater than|larger than|maximum|at most|<=|"
    r"must be (?:less|smaller)|limit|上限|超出|超过|>\s*\d)",
    re.IGNORECASE,
)
_UNSUPPORTED_SEMANTICS = (
    r"(?:unsupported|not supported|does not support|do not support|"
    r"unknown\s+(?:parameter|field|argument)|unrecognized|unexpected|"
    r"not allowed|disallowed|not permitted|invalid\s+(?:parameter|argument|field|option)|"
    r"不支持|未知参数|未识别|无法识别|不允许|参数错误)"
)
_STRUCTURED_TEXT = re.compile(
    r"(?=.*(?:response_format|json_schema|response format))"
    r"(?=.*" + _UNSUPPORTED_SEMANTICS + r")",
    re.IGNORECASE | re.DOTALL,
)
_EFFORT_TEXT = re.compile(
    r"(?=.*(?:reasoning_effort|thinking(?:_level)?|思考档位))"
    r"(?=.*" + _UNSUPPORTED_SEMANTICS + r")",
    re.IGNORECASE | re.DOTALL,
)
_INCLUDE_USAGE_TEXT = re.compile(
    r"(?=.*(?:stream_options|include_usage))"
    r"(?=.*" + _UNSUPPORTED_SEMANTICS + r")",
    re.IGNORECASE | re.DOTALL,
)
_BETA_TEXT = re.compile(
    r"(?=.*(?:\bbetas?\b|\bfallbacks?\b))"
    r"(?=.*" + _UNSUPPORTED_SEMANTICS + r")",
    re.IGNORECASE | re.DOTALL,
)
_QUOTA_TEXT = re.compile(
    r"insufficient[_ ]?(?:quota|balance|credit|credits|funds)"
    r"|quota (?:has been )?(?:exceeded|exhausted)"
    r"|exceeded (?:your )?(?:current )?quota"
    r"|out of (?:credits|quota|usage)"
    r"|(?:credit )?balance (?:is )?too low"
    r"|余额不足|额度不足|额度已用尽|余额已用尽|欠费",
    re.IGNORECASE,
)
_HARNESS_CLI_MISSING_TEXT = re.compile(r"指定的本机 CLI 不存在|(?:找不到|未找到)本机[^，。]*CLI")
_HARNESS_NOT_LOGGED_TEXT = re.compile(r"未登录或登录已失效")
_HARNESS_CLI_INCOMPATIBLE_TEXT = re.compile(r"CLI 版本可能不兼容|参数被拒绝")
@dataclass(frozen=True)
class HintRule:
    """一条错误翻译规则：按顺序匹配，第一条命中即返回。"""

    code: str
    exc_types: tuple[type[BaseException], ...] = ()  # 按异常类型匹配，如 TruncatedOutputError、QuotaExhaustedError
    statuses: frozenset[int] = frozenset()  # 空集表示不限状态码
    pattern: re.Pattern[str] | None = None  # 匹配脱敏后的 str(exc) + body 原文
    applies: Callable[[Target], bool] | None = None
    field: str = ""
    template: str = ""
    suggest: Callable[[Target], Any] | None = None


def _is_model(target: Target) -> bool:
    return isinstance(target, ModelProfile)


def _is_harness(target: Target) -> bool:
    return isinstance(target, HarnessChannel)


def _is_anthropic(target: Target) -> bool:
    return isinstance(target, ModelProfile) and target.adapter == "anthropic"


def _is_openai_compat(target: Target) -> bool:
    return isinstance(target, ModelProfile) and target.adapter == "openai_compat"


def _is_openai_without_stream(target: Target) -> bool:
    return _is_openai_compat(target) and not bool(target.options.get("stream", False))


def _is_openai_with_stream(target: Target) -> bool:
    return _is_openai_compat(target) and bool(target.options.get("stream", False))


def _other_token_param(target: Target) -> str:
    if not isinstance(target, ModelProfile):
        return "max_completion_tokens"
    current = str(target.options.get("max_tokens_param", "max_tokens"))
    return "max_completion_tokens" if current == "max_tokens" else "max_tokens"


def _base_url_diagnosis(target: Target) -> Issue | None:
    if not isinstance(target, ModelProfile):
        return None
    issues = diagnose_base_url(target.adapter, target.request_url())
    return issues[0] if issues else None


def _suggest_base_url(target: Target) -> Any:
    issue = _base_url_diagnosis(target)
    return issue.suggested if issue is not None else None


def _harness_spec(target: Target) -> tuple[str, str]:
    """返回 (展示名, 登录命令)。"""
    kind = target.harness_kind if isinstance(target, HarnessChannel) else ""
    if kind:
        try:
            from .harness.discovery import get_harness_spec

            spec = get_harness_spec(kind)
        except Exception:  # noqa: BLE001 —— 规则表不能因 CLI 发现失败而抛错
            spec = None
        if spec is not None:
            return spec.display_name, spec.login_hint
    return (kind or target.name), "对应 CLI"


def _key_source(target: Target) -> str:
    if not isinstance(target, ModelProfile):
        return "用这台电脑上登录好的工具"
    try:
        from ..config import field_sources

        label = field_sources(target)["api_key"].label
        if label:
            return label
    except Exception:  # noqa: BLE001 —— 仅用于文案，读不到来源时退回变量名
        pass
    return target.api_key_env or "未设置"


def _is_native_output_limit(target: Target) -> bool:
    if not isinstance(target, HarnessChannel):
        return False
    from .harness import _NATIVE_OUTPUT_LIMIT

    return target.harness_kind in _NATIVE_OUTPUT_LIMIT


# 这几种是根本没测成（没装、没登录、额度用完、连不上），不能说成「不支持」
NOT_TESTED_CODES = frozenset({
    "harness.cli_missing", "harness.not_logged", "harness.cli_incompatible", "harness.quota",
    "harness.model_unavailable", "http.auth", "http.forbidden", "http.model_not_found",
    "http.not_found_url", "http.quota", "http.rate_limit",
})
RULES: tuple[HintRule, ...] = (
    HintRule(
        code="output.truncated",
        exc_types=(TruncatedOutputError,),
        field="max_output",
    ),
    HintRule(
        code="harness.model_unavailable",
        exc_types=(ModelUnavailableError,),
        applies=_is_harness,
        field="model",
    ),
    HintRule(
        code="harness.input_too_large",
        exc_types=(InputTooLargeError,),
        applies=_is_harness,
    ),
    HintRule(
        code="harness.quota",
        exc_types=(QuotaExhaustedError,),
        applies=_is_harness,
        field="fallback",
    ),
    HintRule(
        code="harness.cli_missing",
        pattern=_HARNESS_CLI_MISSING_TEXT,
        applies=_is_harness,
    ),
    HintRule(
        code="harness.not_logged",
        pattern=_HARNESS_NOT_LOGGED_TEXT,
        applies=_is_harness,
    ),
    HintRule(
        code="harness.cli_incompatible",
        pattern=_HARNESS_CLI_INCOMPATIBLE_TEXT,
        applies=_is_harness,
    ),
    HintRule(
        code="http.auth",
        statuses=frozenset({401}),
        applies=_is_model,
        field="api_key_env",
    ),
    HintRule(
        code="http.auth",
        pattern=_AUTH_TEXT,
        applies=_is_model,
        field="api_key_env",
    ),
    HintRule(
        code="http.forbidden",
        statuses=frozenset({403}),
        applies=_is_model,
    ),
    HintRule(
        code="http.model_not_found",
        statuses=frozenset({400, 404}),
        pattern=_MODEL_NOT_FOUND_TEXT,
        applies=_is_model,
        field="model",
    ),
    HintRule(
        code="http.not_found_url",
        statuses=frozenset({404}),
        applies=_is_model,
        field="base_url",
        suggest=_suggest_base_url,
    ),
    HintRule(
        code="param.max_tokens_param",
        statuses=frozenset({400, 422}),
        pattern=_TOKEN_PARAM_TEXT,
        applies=_is_openai_compat,
        field="options.max_tokens_param",
        suggest=_other_token_param,
    ),
    HintRule(
        code="param.max_output",
        statuses=frozenset({400, 422}),
        pattern=_MAX_OUTPUT_TEXT,
        applies=_is_model,
        field="max_output",
    ),
    HintRule(
        code="param.structured",
        statuses=frozenset({400, 422}),
        pattern=_STRUCTURED_TEXT,
        applies=_is_model,
        field="structured",
        suggest=structured_fallback,
    ),
    HintRule(
        code="param.effort",
        statuses=frozenset({400, 422}),
        pattern=_EFFORT_TEXT,
        applies=_is_model,
        field="supports_effort",
        suggest=lambda _target: False,
    ),
    HintRule(
        code="param.include_usage",
        statuses=frozenset({400, 422}),
        pattern=_INCLUDE_USAGE_TEXT,
        applies=_is_openai_compat,
        field="options.include_usage",
        suggest=lambda _target: False,
    ),
    HintRule(
        code="param.beta",
        statuses=frozenset({400, 422}),
        pattern=_BETA_TEXT,
        applies=_is_anthropic,
        field="options.refusal_fallback",
        suggest=lambda _target: False,
    ),
    HintRule(
        code="http.quota",
        statuses=frozenset({402, 429}),
        pattern=_QUOTA_TEXT,
        applies=_is_model,
    ),
    HintRule(
        code="http.rate_limit",
        statuses=frozenset({429}),
        applies=_is_model,
    ),
    HintRule(
        code="http.524",
        statuses=frozenset({524}),
        applies=_is_openai_without_stream,
        field="options.stream",
        suggest=lambda _target: True,
    ),
    HintRule(
        code="http.524_stream",
        statuses=frozenset({524}),
        applies=_is_openai_with_stream,
    ),
)


def _chain(exc: BaseException) -> list[BaseException]:
    """异常链（自身 → __cause__/__context__），按对象身份去重，避免环。"""
    nodes: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        nodes.append(current)
        current = current.__cause__ or current.__context__
    return nodes


def _status_codes(nodes: list[BaseException]) -> set[int]:
    codes: set[int] = set()
    for node in nodes:
        for attr in ("status_code", "code", "status"):
            value = getattr(node, attr, None)
            if isinstance(value, int) and not isinstance(value, bool):
                codes.add(value)
        response = getattr(node, "response", None)
        code = getattr(response, "status_code", None)
        if isinstance(code, int) and not isinstance(code, bool):
            codes.add(code)
    return codes


def _body_text(body: Any) -> str:
    if body is None:
        return ""
    if isinstance(body, str):
        return body
    try:
        return json.dumps(body, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(body)


def _raw_error_text(nodes: list[BaseException]) -> str:
    parts: list[str] = []
    for node in nodes:
        parts.append(str(node))
        body = getattr(node, "body", None)
        if body is not None:
            parts.append(_body_text(body))
        response = getattr(node, "response", None)
        if response is not None:
            try:
                response_text = getattr(response, "text", "")
            except Exception:  # noqa: BLE001 —— 响应体未读取时取不到，忽略
                response_text = ""
            if isinstance(response_text, str) and response_text.strip():
                parts.append(response_text)
    return "\n".join(part for part in parts if part)


def _safe_error_text(target: Target, exc: BaseException) -> str:
    """错误原文先脱敏，再用于匹配和截断展示（复用 C-9 探测快照的脱敏函数）。"""
    raw = _raw_error_text(_chain(exc))
    try:
        from .probe_cache import redact_for_target

        return redact_for_target(target, raw)
    except Exception:  # noqa: BLE001 —— 脱敏失败时退回 doctor 的通用脱敏
        from ..doctor import redact_text

        return redact_text(raw)


def _rule_matches(
    rule: HintRule, target: Target, text: str, nodes: list[BaseException], codes: set[int]
) -> bool:
    if rule.exc_types and not any(isinstance(node, rule.exc_types) for node in nodes):
        return False
    if rule.statuses and not (codes & rule.statuses):
        return False
    if rule.pattern is not None and not rule.pattern.search(text):
        return False
    if rule.applies is not None and not rule.applies(target):
        return False
    return True


def _suggest_for(rule: HintRule, target: Target) -> Any:
    if rule.suggest is not None:
        return rule.suggest(target)
    return None


class _SafeContext(dict):
    def __missing__(self, key: str) -> str:
        return ""


def _message_for(
    rule: HintRule, target: Target, exc: BaseException, suggested: Any
) -> str:
    cli, login_hint = _harness_spec(target)
    key_source = _key_source(target)
    if rule.code == "output.truncated":
        if isinstance(target, ModelProfile):
            return "输出达到上限被截断，请调大 max_output。"
        if _is_native_output_limit(target):
            return "输出达到上限被截断，请调大 max_output，或调低本步骤的 effort。"
        return (
            f"本机 {cli} 自身的输出上限把结果截断了，这个 CLI 不受 max_output 控制。"
            "整理笔记可调小 max_output 以多分段；其他步骤建议改用自己密钥的模型。"
        )
    if rule.code == "harness.quota":
        reset_at = str(getattr(exc, "reset_at", "") or "")
        reset_hint = reset_clause(reset_at) or "额度恢复时间以服务端为准"
        return (
            f"本机 {cli} 的订阅额度用完了（{reset_hint}）。"
            "请配置备用模型，并开启 fallback_on_quota。"
        )
    if rule.code == "harness.model_unavailable":
        return "当前型号已不可用，请到设置页的 model 字段换一个型号。"
    if rule.code == "harness.input_too_large":
        return "单条消息超过这个工具能接受的长度：请减少资料，或换用没有这个限制的模型。"
    if rule.code == "harness.cli_missing":
        return (
            f"电脑上没找到 {cli}。装好以后点「重新找一遍电脑上的工具」；"
            "自己填过命令位置的，看看那个位置对不对。"
        )
    if rule.code == "harness.not_logged":
        return (
            f"本机 {cli} 没有登录，或登录已失效。"
            f"请在终端运行 `{login_hint}`，再点「测一下能不能用」。"
        )
    if rule.code == "harness.cli_incompatible":
        return (
            f"本机 {cli} 的 CLI 版本可能不兼容或参数被拒绝。请先点「重新找一遍电脑上的工具」；"
            "若开启了只读工作区，可在卡片上关闭 workspace_access，或改用自己密钥的模型。"
        )
    if rule.code == "http.auth":
        return f"密钥被服务拒绝了（当前来源：{key_source}）。请核对密钥是否与接口地址配套。"
    if rule.code == "http.forbidden":
        return (
            f"服务返回 403（当前密钥来源：{key_source}）。"
            "可能是账号没有该型号权限、地区限制或中转站拦截，不代表一定是密钥错误。"
        )
    if rule.code == "http.model_not_found":
        return "服务端找不到这个型号；请点「查可用型号」重新选择。"
    if rule.code == "http.not_found_url":
        diagnosis = _base_url_diagnosis(target)
        if diagnosis is not None:
            return f"接口地址可能不对（HTTP 404）。{diagnosis.message}"
        return "接口地址可能不对（HTTP 404），请核对 base_url 是否包含 /v1 或正确的路径。"
    if rule.code == "param.max_tokens_param":
        current = (
            str(target.options.get("max_tokens_param", "max_tokens"))
            if isinstance(target, ModelProfile) else "max_tokens"
        )
        return (
            f"这个型号不支持当前的输出上限参数名（{current}），"
            f"建议改为 {_other_token_param(target)}。"
        )
    if rule.code == "param.max_output":
        return "输出上限超过了服务允许的值，请调小 max_output（具体上限见下方原始错误）。"
    if rule.code == "param.structured":
        mode = effective_structured(target)
        if suggested:
            return f"服务不支持当前的结构化方式（{mode}），建议改为 {suggested}。"
        return f"服务不支持当前的结构化方式（{mode}），请改用 prompt 或检查服务是否支持 response_format。"
    if rule.code == "param.effort":
        return "这个型号不接受思考档位参数，建议取消勾选 supports_effort。"
    if rule.code == "param.include_usage":
        return "服务不认识流式用量统计参数，建议关闭 options.include_usage。"
    if rule.code == "param.beta":
        return "Anthropic 中转或服务不接受 beta / fallback 参数，建议关闭 options.refusal_fallback。"
    if rule.code == "http.quota":
        return "账户余额或额度不足，请充值；或配置备用模型并开启 fallback_on_quota。"
    if rule.code == "http.rate_limit":
        return "本次请求被服务限流，请稍后再试。"
    if rule.code == "http.524":
        return "中转网关等太久断开了，长请求需要打开流式输出（options.stream = true）。"
    if rule.code == "http.524_stream":
        return "首包前思考太久，中转网关仍然断开；建议调低本步骤的 effort 或换中转站。"
    context = _SafeContext(
        name=target.name,
        cli=cli,
        login_hint=login_hint,
        key_source=key_source,
        suggested=suggested,
    )
    return rule.template.format_map(context)


def _issue_target(target: Target) -> str:
    return f"harness:{target.name}" if isinstance(target, HarnessChannel) else target.name


def diagnose(exc: BaseException, target: Target) -> Issue | None:
    """把异常翻译成 Issue（一律 hint）；匹配不上返回 None。

    匹配顺序：先按异常类型，再沿 __cause__ 取 status_code / code 并匹配脱敏后的错误原文；
    Issue.message 中的错误原文与动态内容均先脱敏，再进入展示。
    """
    if not isinstance(target, (ModelProfile, HarnessChannel)):
        return None
    nodes = _chain(exc)
    text = _safe_error_text(target, exc)
    codes = _status_codes(nodes)
    for rule in RULES:
        if not _rule_matches(rule, target, text, nodes, codes):
            continue
        suggested = _suggest_for(rule, target)
        message = _message_for(rule, target, exc, suggested)
        return Issue(
            level="hint",
            code=rule.code,
            target=_issue_target(target),
            field=rule.field,
            message=message,
            suggested=suggested,
        )
    return None


__all__ = [
    "HintRule",
    "Issue",
    "IssueLevel",
    "NOT_TESTED_CODES",
    "RULES",
    "Target",
    "diagnose",
    "diagnose_base_url",
    "structured_fallback",
]
