"""Gemini 适配器：使用 Google 官方 google-genai SDK。"""

from __future__ import annotations

from typing import Any, Sequence

import httpx
import httpx2
from google import genai
from google.genai import errors, types
from pydantic import BaseModel

from .base import (
    AudioPart,
    ContentBlockedError,
    Effort,
    EmptyResponseError,
    ImagePart,
    LLMError,
    LLMProvider,
    ModelProfile,
    Part,
    TextPart,
    TruncatedOutputError,
    Usage,
    _system_with_schema,
    effective_structured,
    looks_content_blocked,
    retry_transient,
)

# 与 Anthropic / OpenAI 适配器统一：网络断线与服务端繁忙只由 retry_transient 做一层重试
TRANSIENT_ERRORS = (httpx.TransportError, httpx2.TransportError)

# 统一的 effort 档位映射到 Gemini 的思考级别（仅在档案声明 supports_effort 时发送）
_THINKING_LEVEL = {
    "low": types.ThinkingLevel.LOW,
    "medium": types.ThinkingLevel.MEDIUM,
    "high": types.ThinkingLevel.HIGH,
    "xhigh": types.ThinkingLevel.HIGH,
    "max": types.ThinkingLevel.HIGH,
}

_NORMAL_FINISH = {None, types.FinishReason.STOP, types.FinishReason.FINISH_REASON_UNSPECIFIED}
# 这些结束原因表示内容被审核拦截：同一输入重试通常仍会被拦，交给调用方换个办法（如切小再试）
_BLOCKED_FINISH = {
    types.FinishReason.SAFETY,
    types.FinishReason.RECITATION,
    types.FinishReason.BLOCKLIST,
    types.FinishReason.PROHIBITED_CONTENT,
    types.FinishReason.SPII,
}


class GeminiProvider(LLMProvider):
    def __init__(self, profile: ModelProfile, client: Any | None = None) -> None:
        super().__init__(profile)
        http_options = types.HttpOptions(
            base_url=profile.resolved_base_url(),
            timeout=int(profile.timeout_s * 1000),
            retry_options=types.HttpRetryOptions(attempts=1),  # 关闭 SDK 自带重试，统一由 retry_transient 处理
        )
        self._client = client or genai.Client(api_key=profile.required_api_key(), http_options=http_options)

    def _complete(
        self,
        parts: Sequence[Part],
        *,
        system: str | None,
        schema: type[BaseModel] | None,
        effort: Effort | None,
        max_tokens: int,
    ) -> tuple[str, Usage]:
        config: dict[str, Any] = {"max_output_tokens": max_tokens}
        mode = effective_structured(self.profile) if schema is not None else "prompt"
        system_text = _system_with_schema(system, schema, mode)
        if system_text:
            config["system_instruction"] = system_text
        if schema is not None and mode == "native":
            config["response_mime_type"] = "application/json"
            config["response_schema"] = schema
        elif schema is not None and mode == "json_object":
            # 只约束输出合法 JSON；schema 已由 _system_with_schema 写进 system_instruction
            config["response_mime_type"] = "application/json"
        if effort and self.profile.supports_effort:
            config["thinking_config"] = types.ThinkingConfig(thinking_level=_THINKING_LEVEL[effort])

        try:
            response = retry_transient(
                lambda: self._client.models.generate_content(
                    model=self.profile.model,
                    contents=[_to_part(p) for p in parts],
                    config=types.GenerateContentConfig(**config),
                ),
                TRANSIENT_ERRORS,
                self.profile.name,
                max_retries=self.profile.options.get("max_retries"),
            )
        except errors.APIError as exc:
            detail = str(exc)
            if getattr(exc, "code", None) == 400 and looks_content_blocked(detail):
                raise ContentBlockedError(
                    f"模型档案「{self.profile.name}」的这次输入被上游的内容审核拦下（HTTP 400），没有产生结果："
                    f"{detail[:260]}"
                ) from exc
            raise LLMError(f"模型档案「{self.profile.name}」请求失败：{type(exc).__name__}: {detail[:300]}") from exc
        usage = _to_usage(response.usage_metadata)
        if not response.candidates:
            feedback = getattr(response, "prompt_feedback", None)
            reason = getattr(feedback, "block_reason", None) or "未知"
            raise EmptyResponseError(f"Gemini 没有返回结果（拦截原因：{reason}）", usage)
        finish = response.candidates[0].finish_reason
        if finish == types.FinishReason.MAX_TOKENS:
            raise TruncatedOutputError(
                f"输出达到 max_output_tokens（{max_tokens}）被截断，请调大模型档案「{self.profile.name}」的 max_output",
                usage,
            )
        if finish in _BLOCKED_FINISH:
            raise EmptyResponseError(f"Gemini 拦截了这次输出（finish_reason：{finish}）", usage)
        if finish not in _NORMAL_FINISH:
            raise LLMError(f"Gemini 未正常结束（finish_reason：{finish}）", usage)
        return response.text or "", usage

    def list_remote_models(self) -> list[str]:
        names = []
        for model in self._client.models.list():
            if "generateContent" in (model.supported_actions or []):
                names.append((model.name or "").removeprefix("models/"))
        return names


def _to_part(part: Part) -> types.Part:
    if isinstance(part, TextPart):
        return types.Part.from_text(text=part.text)
    if isinstance(part, (ImagePart, AudioPart)):
        return types.Part.from_bytes(data=part.data, mime_type=part.mime_type)
    raise LLMError(f"Gemini 适配器不支持 {type(part).__name__}")


def _to_usage(meta: Any) -> Usage:
    if meta is None:
        return Usage()
    output = (meta.candidates_token_count or 0) + (meta.thoughts_token_count or 0)
    return Usage(
        input_tokens=meta.prompt_token_count or 0,
        output_tokens=output,
        cache_read_tokens=meta.cached_content_token_count or 0,
    )
