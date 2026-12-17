"""模型接入预设（C-6）：产品知识放在代码里，只在创建档案时一次性写入 config.toml。

三条规则（与方案 C-6 / D15 一致）：
1. 只在创建档案时使用预设；load_config 从不导入本模块，也不读预设；
2. 创建时用户在向导里填的值优先于预设值；
3. 迁移和升级都不会把预设值补进已有档案。档案不保存 preset 字段：用户改了地址后标签会失真，
   地址诊断的例外表按域名匹配（C-14）。

国产预设的 max_output 按各家官方文档核对（2026-12 查阅）：
- DeepSeek（deepseek-flash / deepseek-v4-pro）：上下文 1M，最大输出 384K（393216）；
- 通义千问通用预设：8,000 保守值（qwen-plus 可调 32768；qwen3.7-plus / qwen3.8-flash 可调 131072）；
- Kimi（K3 系列）：上下文 1M，max_completion_tokens 最大 1048576、默认 131072；预设取官方默认 131072，
  并改用新参数名 max_completion_tokens（max_tokens 已弃用）；
- 智谱 GLM 通用预设：8,000 保守值、上下文 128K（glm-4.6 / 4.7 / 5.4 输出可调 131072；旧的
  glm-4-plus / air / flash 只有 4095，glm-4.5 上下文也是 128K）。
查不到统一上限的远程服务（OpenRouter、通用中转）和本机模型（Ollama / LM Studio）用经验/保守值，
在 note 与 conservative_max_output 里标明「保守值，长课会多分段」，列入实测清单。

密钥变量名只由 config_edit.suggest_api_key_env() 推导（本模块通过 materialize(cfg=...) 延迟调用它），
不另写一套命名规则。
"""

from __future__ import annotations

import copy
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlsplit

from .base import LOCAL_HOSTS

# 保守 max_output 的界面标注（U-3/C-6）；预设的 note 里也写明
CONSERVATIVE_MAX_OUTPUT_NOTE = "保守值，长课会多分段"


@dataclass(frozen=True)
class ApiPreset:
    """API / 中转站预设：创建档案时由 materialize() 展开成完整的 config.toml 字段。"""

    id: str
    label: str
    adapter: str  # anthropic / gemini / openai_compat
    base_url: str = ""
    api_key_env: str = ""  # 预设的密钥变量名（优先）；空表示按档案名推导（suggest_api_key_env）
    structured: str = "prompt"
    stream: bool | None = None  # True/False 写入 options.stream；None 表示适配器不使用/不写这个选项
    max_tokens_param: str | None = None  # 仅 openai_compat 写入 options.max_tokens_param
    supports_effort: bool = False
    vision: bool = False
    audio: bool = False
    max_context: int = 128_000
    max_output: int = 8_000
    tokens_per_char: float = 1.0
    timeout_s: float = 600.0
    options: tuple[tuple[str, Any], ...] = ()  # 除 stream / max_tokens_param 外的默认 options
    base_url_required: bool = False  # 通用中转 / Anthropic 中转：地址必填，由用户填写
    keyless: bool = False  # 本机回环地址免密：不生成密钥变量名
    conservative_max_output: bool = False  # max_output 是保守值，界面标注 CONSERVATIVE_MAX_OUTPUT_NOTE
    note: str = ""  # 预设说明（来源、手动勾选项、地址要求）


@dataclass(frozen=True)
class HarnessPreset:
    """本机 Harness 预设（原 config_edit._HARNESS_PRESETS 整体搬来）。"""

    kind: str
    base_name: str
    default_model: str = ""
    vision: bool = False
    audio: bool = False
    structured: str = "prompt"
    supports_effort: bool = False
    max_context: int = 128_000
    max_output: int = 16_000
    tokens_per_char: float = 1.0
    session_mode: str = "persistent"
    workspace_access: bool = False
    cleanup_conversation: bool = True

    def as_dict(self) -> dict[str, Any]:
        """转成旧接口 harness_preset(kind) 的字典（不含 kind 本身），保持现有调用方不变。"""
        data = asdict(self)
        data.pop("kind", None)
        return data


API_PRESETS: dict[str, ApiPreset] = {
    "deepseek": ApiPreset(
        id="deepseek", label="DeepSeek 官方", adapter="openai_compat",
        base_url="https://api.deepseek.com", api_key_env="DEEPSEEK_API_KEY",
        structured="json_object", stream=True, max_tokens_param="max_tokens",
        supports_effort=False, vision=False, audio=False,
        max_context=1_000_000, max_output=393_216,
        note="按 DeepSeek 官方文档（2026-12）：上下文 1M，最大输出 384K；"
             "仅适用于 deepseek-flash / deepseek-v4-pro（旧名 deepseek-chat / deepseek-reasoner 已于 2026-07 停用）",
    ),
    "qwen": ApiPreset(
        id="qwen", label="通义千问 / 百炼", adapter="openai_compat",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key_env="DASHSCOPE_API_KEY",
        structured="json_object", stream=True, max_tokens_param="max_tokens",
        supports_effort=False, vision=False, audio=False,
        max_context=1_000_000, max_output=8_000, tokens_per_char=1.0,
        conservative_max_output=True,
        note="通用保守值，长课会多分段：qwen-plus 可调到 32768；qwen3.7-plus / qwen3.8-flash 可调到 131072；"
             "选用 VL 视觉型号时手动勾选看图",
    ),
    "kimi": ApiPreset(
        id="kimi", label="Kimi / Moonshot", adapter="openai_compat",
        base_url="https://api.moonshot.cn/v1", api_key_env="MOONSHOT_API_KEY",
        structured="json_object", stream=True, max_tokens_param="max_completion_tokens",
        supports_effort=False, vision=False, audio=False,
        max_context=1_048_576, max_output=131_072,
        note="按 Kimi K3 系列官方文档（2026-12）：上下文 1M，max_completion_tokens 默认 131072、"
             "最大 1048576；预设取官方默认 131072（取 1M 会让输入预算为负）；沿用新参数名 max_completion_tokens",
    ),
    "glm": ApiPreset(
        id="glm", label="智谱 GLM", adapter="openai_compat",
        base_url="https://open.bigmodel.cn/api/paas/v4/", api_key_env="ZHIPUAI_API_KEY",
        structured="json_object", stream=True, max_tokens_param="max_tokens",
        supports_effort=False, vision=False, audio=False,
        max_context=128_000, max_output=8_000,
        conservative_max_output=True,
        note="通用保守值，长课会多分段：glm-4.6 / 4.7 / 5.4 可调到 131072；"
             "旧的 glm-4-plus / air / flash 只有 4095；官方要求地址保留末尾斜杠",
    ),
    "openrouter": ApiPreset(
        id="openrouter", label="OpenRouter", adapter="openai_compat",
        base_url="https://openrouter.ai/api/v1", api_key_env="OPENROUTER_API_KEY",
        structured="json_object", stream=True, max_tokens_param="max_tokens",
        supports_effort=False, vision=False, audio=False,
        max_context=128_000, max_output=16_000, conservative_max_output=True,
        note="各上游型号上限不同，16000 为经验值（保守值，长课会多分段）；"
             "看图/听音与 reasoning_effort 是否支持按所选型号核对/手动勾选",
    ),
    "relay_openai": ApiPreset(
        id="relay_openai", label="通用中转（OpenAI 兼容）", adapter="openai_compat",
        base_url="", api_key_env="",
        structured="json_object", stream=True, max_tokens_param="max_tokens",
        supports_effort=False, vision=False, audio=False,
        max_context=128_000, max_output=16_000, base_url_required=True,
        conservative_max_output=True,
        note="接口地址必填，以 /v1 结尾；密钥变量名按档案名推导；16000 为经验值（保守值，长课会多分段）",
    ),
    "anthropic_official": ApiPreset(
        id="anthropic_official", label="Anthropic 官方", adapter="anthropic",
        base_url="", api_key_env="ANTHROPIC_API_KEY",
        structured="native", stream=None, max_tokens_param=None,
        supports_effort=True, vision=True, audio=False,
        max_context=1_000_000, max_output=64_000, tokens_per_char=1.2,
        note="地址留空直连官方；Anthropic 接口不能发送音频",
    ),
    "anthropic_relay": ApiPreset(
        id="anthropic_relay", label="Anthropic 中转", adapter="anthropic",
        base_url="", api_key_env="",
        structured="native", stream=None, max_tokens_param=None,
        supports_effort=True, vision=True, audio=False,
        max_context=1_000_000, max_output=64_000, tokens_per_char=1.2,
        base_url_required=True,
        note="接口地址必填：站点根地址，不带 /v1；密钥变量名按档案名推导；"
             "中转是否支持 output_config 与 effort 需实测，不支持时把 structured 改为 prompt",
    ),
    "gemini_official": ApiPreset(
        id="gemini_official", label="Gemini 官方", adapter="gemini",
        base_url="", api_key_env="GEMINI_API_KEY",
        structured="native", stream=None, max_tokens_param=None,
        supports_effort=False, vision=True, audio=True,
        max_context=1_000_000, max_output=32_768, tokens_per_char=0.85,
        note="地址留空直连 Google 官方；适配器不使用 options.stream",
    ),
    "gemini_relay": ApiPreset(
        id="gemini_relay", label="Gemini 中转（OpenAI 兼容）", adapter="openai_compat",
        base_url="", api_key_env="GEMINI_API_KEY",
        structured="json_object", stream=True, max_tokens_param="max_tokens",
        supports_effort=False, vision=True, audio=True,
        max_context=1_000_000, max_output=32_768, tokens_per_char=0.85,
        base_url_required=True,
        note="接口地址必填，以 /v1 结尾（多数中转不提供 Gemini 原生 /v1beta）",
    ),
    "openai_official": ApiPreset(
        id="openai_official", label="OpenAI 官方", adapter="openai_compat",
        base_url="", api_key_env="OPENAI_API_KEY",
        structured="json_schema", stream=True, max_tokens_param="max_completion_tokens",
        supports_effort=True, vision=True, audio=False,
        max_context=128_000, max_output=32_000,
        note="地址留空直连 OpenAI 官方；新模型使用 max_completion_tokens",
    ),
    "ollama": ApiPreset(
        id="ollama", label="Ollama（本机）", adapter="openai_compat",
        base_url="http://127.0.0.1:11434/v1", api_key_env="",
        structured="json_object", stream=True, max_tokens_param="max_tokens",
        supports_effort=False, vision=False, audio=False,
        max_context=32_768, max_output=8_000, timeout_s=1_200.0,
        options=(("stream_idle_s", 600), ("max_retries", 0),
                 ("extra_body", {"options": {"num_ctx": 32768}, "keep_alive": "1m"})),
        keyless=True, conservative_max_output=True,
        note="本机回环免密，不生成密钥变量名；8000 为保守值，长课会多分段；"
             "extra_body 控制 num_ctx 与显存释放",
    ),
    "lmstudio": ApiPreset(
        id="lmstudio", label="LM Studio（本机）", adapter="openai_compat",
        base_url="http://127.0.0.1:1234/v1", api_key_env="",
        structured="json_object", stream=True, max_tokens_param="max_tokens",
        supports_effort=False, vision=False, audio=False,
        max_context=32_768, max_output=8_000, timeout_s=1_200.0,
        options=(("stream_idle_s", 600), ("max_retries", 0)),
        keyless=True, conservative_max_output=True,
        note="本机回环免密，不生成密钥变量名；8000 为保守值，长课会多分段；"
             "型号填 LM Studio 当前加载的模型名",
    ),
}


def api_preset(preset_id: str) -> ApiPreset:
    """按预设 id 取 API 预设；不存在时抛 KeyError（调用方转成界面文案）。"""
    return API_PRESETS[preset_id]


def _is_local_url(url: str) -> bool:
    """最终地址是否指向本机回环（与 ModelProfile.is_local_endpoint 的 LOCAL_HOSTS 口径一致）。"""
    if not url:
        return False
    try:
        host = (urlsplit(url).hostname or "").casefold()
    except ValueError:
        return False
    return host in LOCAL_HOSTS


def is_local_url(url: str) -> bool:
    """对外暴露同一判定，供 config_edit 在未走预设建档时也遵守「本机地址不生成密钥变量名」。"""
    return _is_local_url(url)


def materialize(
    preset: ApiPreset,
    *,
    name: str = "",
    base_url: str = "",
    api_key_env: str | None = None,
    cfg: Any = None,
) -> dict[str, Any]:
    """把 API 预设展开成创建档案时一次性写入的字段（不含 preset 字段；加载时不再读预设）。

    用户传入的 base_url / api_key_env 优先于预设。api_key_env 为 None 且传入 cfg 时，复用
    config_edit.suggest_api_key_env(cfg, name, preferred=预设变量名) 推导（预设名优先、重名加后缀、
    截断到 64 字、首字符非字母加 LEC_）；本机免密预设或最终地址指向本机回环时不生成变量名。
    OpenAI 官方预设若因重名得到非标准变量名（不是 OPENAI_API_KEY），显式写入官方地址，
    否则 openai_compat 的防误发检查会认为缺少接口地址。
    """
    url = (base_url or "").strip() or preset.base_url
    if preset.base_url_required and not url:
        raise ValueError(f"预设「{preset.label}」需要填写接口地址")
    if api_key_env is not None:
        key = (api_key_env or "").strip()
    elif preset.keyless or _is_local_url(url):
        key = ""  # 本机回环免密（U-2：本机地址不生成变量名）
    elif cfg is not None:
        from ..config_edit import suggest_api_key_env  # 延迟导入：config_edit 反向引用本模块的 Harness 预设

        key = suggest_api_key_env(cfg, name or preset.id, preferred=preset.api_key_env)
    else:
        key = preset.api_key_env
    if (preset.id == "openai_official" and not url and key
            and key != preset.api_key_env):
        # 明确选择 OpenAI 官方预设：重名变量名不是 OPENAI_API_KEY 时保留官方地址，避免被防误发检查拦下
        url = "https://api.openai.com/v1"
    data: dict[str, Any] = {
        "adapter": preset.adapter,
        "vision": preset.vision,
        "audio": preset.audio,
        "structured": preset.structured,
        "supports_effort": preset.supports_effort,
        "max_context": preset.max_context,
        "max_output": preset.max_output,
        "tokens_per_char": preset.tokens_per_char,
    }
    if preset.timeout_s != 600.0:
        data["timeout_s"] = preset.timeout_s
    if url:
        data["base_url"] = url
    if key:
        data["api_key_env"] = key
    options: dict[str, Any] = {}
    if preset.stream is not None:
        options["stream"] = preset.stream
    if preset.adapter == "openai_compat" and preset.max_tokens_param:
        options["max_tokens_param"] = preset.max_tokens_param
    for option_key, option_value in preset.options:
        options[option_key] = copy.deepcopy(option_value)
    if options:
        data["options"] = options
    return data


HARNESS_PRESETS: dict[str, HarnessPreset] = {
    "claude-code": HarnessPreset(
        kind="claude-code", base_name="claude_local", default_model="opus",
        vision=True, audio=False,
        structured="native",  # C-7/D14：Claude Code 原生 --json-schema，一键添加不带别名告警
        supports_effort=True, max_context=1_000_000, max_output=64_000,
        tokens_per_char=1.2, session_mode="persistent",
        workspace_access=True,  # 唯一具备 --restricted 工具级沙箱的渠道
    ),
    "antigravity": HarnessPreset(
        kind="antigravity", base_name="agy_gemini", default_model="gemini-4-neon",
        vision=True, audio=True, structured="prompt", supports_effort=True,
        max_context=1_000_000, max_output=32_768, tokens_per_char=0.85,
        session_mode="persistent",
        # agy 文件读写不经权限回调且不受工作区限制，默认绝不开启工作区访问
        workspace_access=False, cleanup_conversation=True,
    ),
    "deepseek-harness": HarnessPreset(
        kind="deepseek-harness", base_name="dsh_deepseek", default_model="deepseek-flash",
        vision=False, audio=False, structured="prompt", supports_effort=True,
        max_context=128_000, max_output=16_000, tokens_per_char=1.0,
        session_mode="persistent",
        workspace_access=False,  # 默认关闭，客户端拒绝所有 session/request_permission
        cleanup_conversation=False,
    ),
    "codex": HarnessPreset(
        kind="codex", base_name="codex_local", default_model="gpt-6.2-sol",
        vision=True, audio=False,
        structured="native",  # C-7/D14：Codex 原生 --output-schema，一键添加不带别名告警
        supports_effort=True, max_context=256_000, max_output=32_000,
        tokens_per_char=1.2,
        session_mode="stateless",  # codex exec 无状态只读，实验性
        workspace_access=False,
    ),
    "custom-acp": HarnessPreset(
        kind="custom-acp", base_name="custom_acp", default_model="",
        vision=False, audio=False, structured="prompt", supports_effort=False,
        max_context=128_000, max_output=16_000, tokens_per_char=1.0,
        session_mode="persistent", workspace_access=False, cleanup_conversation=False,
    ),
}
_HARNESS_PRESETS = HARNESS_PRESETS


def harness_preset(kind: str) -> HarnessPreset:
    """按 harness 种类取内置预设；不存在时抛 KeyError。"""
    return HARNESS_PRESETS[kind]
