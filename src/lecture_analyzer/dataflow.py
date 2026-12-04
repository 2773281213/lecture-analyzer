"""「数据会发往哪里」：按当前配置的步骤与模型档案，列出每个联网步骤发送什么、发到哪个服务商。

纯函数，不发任何请求；设置页用它渲染透明说明卡片，问答页用它显示问答模型的地址。
判断是否中转站：档案填了接口地址、且主机名不是已知的官方地址时，按第三方中转服务提示。
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from .config import AppConfig, ConfigError
from .llm import HarnessChannel, ModelProfile
from .llm.base import LOCAL_HOSTS

# 各步骤会发送的内容（简短中文，供设置页直接展示）
STEP_CONTENT = {
    "page_digest": "课件和资料的整页图片，以及识别出的文字",
    "match": "课件页文字和相关讲的转写片段",
    "exam_plan": "来源讲开头一段及提到考试的转写、你填写的考试说明、考试通知或提纲条目",
    "extract": "这一讲的转写全文、课件页文字和老师原话的上下文",
    "integrate": "本讲笔记、课程知识点、相关老师原话和本讲转写中的回顾句",
    "review": "课程笔记、知识点、老师原话、例题和考试方案",
    "material": "资料页面的文字，必要时含页面图片",
    "report": "知识点、老师原话、资料题目、课件页和课堂例题",
    "qa_retrieve": "问题、最近几轮对话、提问附件和课程知识点目录",
    "qa": "问题、最近几轮对话、相关笔记与转写片段、老师原话、课件页和提问附件",
}
# 设置页按这个顺序列步骤（与 config_edit.STEP_LABELS 的步骤键一致）
STEP_ORDER = ("page_digest", "match", "exam_plan", "extract", "integrate", "review", "material", "report",
              "qa_retrieve", "qa")

# 已知的官方接口主机（填这些地址时不算中转站）；不在表里的自定义地址按第三方服务提示
OFFICIAL_HOSTS = {
    "api.anthropic.com",
    "generativelanguage.googleapis.com",
    "aiplatform.googleapis.com",
    "api.openai.com",
    "api.deepseek.com",
    "api.moonshot.cn",
    "dashscope.aliyuncs.com",
    "open.bigmodel.cn",
    "ark.cn-beijing.volces.com",
    "api.minimax.chat",
    "qianfan.baidubce.com",
    "api.hunyuan.cloud.tencent.com",
}


@dataclass(frozen=True)
class DataFlowFallback:
    name: str
    endpoint: str
    relay: bool
    local: bool = False


@dataclass(frozen=True)
class DataFlowRow:
    step: str
    label: str
    content: str
    profile: str
    endpoint: str  # 主机名（官方档案也给出官方主机名）
    relay: bool
    local: bool = False
    fallbacks: tuple[DataFlowFallback, ...] = ()


def request_url(profile: ModelProfile | HarnessChannel) -> str:
    """档案实际请求的接口地址（含各 SDK 会读取的 base_url 环境变量）。"""
    return profile.request_url()


def endpoint_host(profile: ModelProfile | HarnessChannel) -> str:
    """档案实际请求的主机名；没有填地址时按适配器给出官方主机名。

    本机 Harness 档案的数据由本机 CLI 直接发给官方服务（不经中转站），这里显示官方主机名并注明本机直连。
    注意：agy 的会话工作区只是普通目录 + 提示词约束，不是权限沙箱（见 config.example.toml 与设置页说明）。
    """
    if profile.is_harness:
        from .llm.harness.discovery import get_harness_spec

        spec = get_harness_spec(profile.harness_kind)
        return spec.official_host if spec else f"本机 Harness（{profile.harness_kind or '未配置'}）"
    url = request_url(profile)
    if url:
        try:
            host = urlsplit(url).hostname
        except ValueError:
            host = None
        if host:
            return host
        return url
    if profile.adapter == "anthropic":
        return "api.anthropic.com"
    if profile.adapter == "gemini":
        return "generativelanguage.googleapis.com"
    return "api.openai.com"


def is_local(profile: ModelProfile | HarnessChannel) -> bool:
    """档案是否指向本机服务地址（例如 Ollama / LM Studio；本机转发网关也可能继续外发）。"""
    return profile.is_local_endpoint


def is_relay(profile: ModelProfile | HarnessChannel) -> bool:
    """档案是否使用第三方中转服务：填了接口地址且主机名不在已知官方地址里。"""
    if not request_url(profile) or is_local(profile):
        return False
    host = endpoint_host(profile).casefold()
    return host not in OFFICIAL_HOSTS


def relay_host(profile: ModelProfile | HarnessChannel) -> str:
    """中转站主机名；官方直连时返回空串。"""
    return endpoint_host(profile) if is_relay(profile) else ""


def profile_fallbacks(profile: ModelProfile | HarnessChannel) -> tuple[DataFlowFallback, ...]:
    """拒答时依次改用的备用档案（options.fallback 链）；防止档案互相指向时死循环。"""
    result: list[DataFlowFallback] = []
    seen = {profile.name}
    current = profile.fallback_profile
    while current is not None and current.name not in seen:
        seen.add(current.name)
        if not current.is_configured:
            endpoint, relay, local = "未配置（没填型号）", False, False
        elif current.missing_base_url:
            endpoint, relay, local = "未填写接口地址", False, False
        else:
            endpoint, relay, local = endpoint_host(current), is_relay(current), is_local(current)
        result.append(DataFlowFallback(current.name, endpoint, relay, local))
        current = current.fallback_profile
    return tuple(result)


def step_labels() -> dict[str, str]:
    """步骤键 → 简短中文名（避免和设置页的完整标签重复维护）。"""
    from .config_edit import STEP_LABELS

    return {step: STEP_LABELS.get(step, step).split("（")[0] for step in STEP_ORDER}


def _resolve_profile(cfg: AppConfig, ref: str) -> ModelProfile | HarnessChannel | None:
    text = (ref or "").strip()
    if not text:
        return None
    try:
        return cfg.resolve_target(text)
    except ConfigError:
        return None


def _profile_label(ref: str, profile: ModelProfile | HarnessChannel) -> str:
    """「模型档案」列的友好展示：Harness 渠道显示 agy_gemini（本机 Harness），API 档案保持原引用串。"""
    if isinstance(profile, HarnessChannel):
        return f"{profile.name}（本机 Harness）"
    return ref


def data_flow_rows(cfg: AppConfig) -> list[DataFlowRow]:
    """按当前 [steps] 配置生成数据去向列表；指向不存在档案的步骤也列出来，标明「未配置」。"""
    labels = step_labels()
    rows: list[DataFlowRow] = []
    for step in STEP_ORDER:
        name = cfg.steps.get(step, "")
        profile = _resolve_profile(cfg, name)
        if profile is None:
            rows.append(DataFlowRow(step, labels[step], STEP_CONTENT[step],
                                    name or "未配置", "未配置", False))
            continue
        if not profile.is_configured:
            endpoint, relay = "未配置（没填型号）", False
        elif profile.missing_base_url:
            endpoint, relay = "未填写接口地址", False
        else:
            endpoint, relay = endpoint_host(profile), is_relay(profile)
        rows.append(DataFlowRow(step, labels[step], STEP_CONTENT[step], _profile_label(name, profile),
                                endpoint, relay, is_local(profile), profile_fallbacks(profile)))
    return rows


def _asr_row_for(cfg: AppConfig, spec: str, label: str) -> DataFlowRow | None:
    """按一个转写方案（全局或课程级）生成一行；不是大模型转写时返回 None。"""
    kind, _, arg = spec.partition(":")
    if kind != "llm":
        return None
    name = (arg or cfg.asr.llm_profile).strip()
    profile = _resolve_profile(cfg, name)
    if profile is None:
        return DataFlowRow("asr", label, "录音切片（MP3）", name or "未配置", "未配置", False)
    if not profile.is_configured:
        return DataFlowRow("asr", label, "录音切片（MP3）", _profile_label(name, profile),
                           "未配置（没填型号）", False, False, profile_fallbacks(profile))
    if profile.missing_base_url:
        return DataFlowRow("asr", label, "录音切片（MP3）", _profile_label(name, profile),
                           "未填写接口地址", False, False, profile_fallbacks(profile))
    return DataFlowRow("asr", label, "录音切片（MP3）", _profile_label(name, profile), endpoint_host(profile),
                       is_relay(profile), is_local(profile), profile_fallbacks(profile))


def asr_row(cfg: AppConfig) -> DataFlowRow | None:
    """全局转写方案：大模型转写会把录音切片发出去；本地转写返回 None。"""
    return _asr_row_for(cfg, (cfg.asr.backend or "auto").strip(), "录音转写")


def course_asr_rows(cfg: AppConfig, courses) -> list[DataFlowRow]:
    """课程单独设置成大模型转写时，逐个列出（课程页的「这门课的转写方案」优先于全局设置）。"""
    rows: list[DataFlowRow] = []
    for course in courses:
        spec = (getattr(course, "asr", None) or "").strip()
        row = _asr_row_for(cfg, spec, f"录音转写（课程：{course.name}）")
        if row is not None:
            rows.append(row)
    return rows


def local_asr_row(cfg: AppConfig, courses=()) -> DataFlowRow | None:
    """全局和所有课程都用本地转写时，说明「在本机处理，不外发」。"""
    if (cfg.asr.backend or "auto").strip().startswith("llm"):
        return None
    if any((getattr(course, "asr", None) or "").strip().startswith("llm") for course in courses):
        return None
    return DataFlowRow("asr", "录音转写", "在本机处理，不外发", "本地语音识别", "", False)


def qa_hosts(cfg: AppConfig) -> list[str]:
    """问答检索和回答两个步骤实际使用的主机名（去重，保持顺序）；没有配置或缺接口地址时跳过。"""
    hosts: list[str] = []
    for step in ("qa_retrieve", "qa"):
        name = cfg.steps.get(step, "")
        profile = _resolve_profile(cfg, name)
        if profile is None or not profile.is_configured or profile.missing_base_url:
            continue
        host = endpoint_host(profile)
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def qa_host(cfg: AppConfig) -> str:
    """兼容旧调用：问答步骤的主机名（回答档案优先）。"""
    hosts = qa_hosts(cfg)
    return hosts[-1] if hosts else ""
