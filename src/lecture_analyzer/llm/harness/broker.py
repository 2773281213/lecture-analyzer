"""本机 Harness 进程池 Broker：执行器宿主进程内的回环 HTTP 服务 + 环境变量发现 + 客户端。

职责（第 1 阶段）：
- 只监听 127.0.0.1:0，所有接口校验 Bearer 令牌；
- 持有执行器锁（JobRunner owner）的宿主写全局 broker.json；`lec run` 的临时 Broker 只经环境变量传给自己的调用；
- Broker 可达时，worker 的全部 harness 调用（含无状态一次性调用）都发到这里执行；不可达时 worker 回退直连无状态驱动；
- 常驻 Harness 子进程挂在 Win32 Job Object 下（job.py），宿主崩溃时系统自动收割，不残留进程。

后续阶段会在这里叠加：常驻会话池、session/resume、按 (course,purpose) 的映射与互斥、取消联动。
"""

from __future__ import annotations

import contextvars
import errno
import http.client
import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ...apphome import harness_cache_root
from ..base import (
    AudioPart,
    ContentBlockedError,
    EmptyResponseError,
    HarnessChannel,
    ImagePart,
    InputTooLargeError,
    LLMError,
    ModelProfile,
    ModelUnavailableError,
    QuotaExhaustedError,
    RefusalError,
    TextPart,
    TruncatedOutputError,
    Usage,
)
from . import (
    HARNESS_QUEUE_TIMEOUT_CAP_S,
    HarnessCancelled,
    HarnessRequest,
    HarnessToolCallError,
    HarnessTransientError,
)
from .pool import HarnessPool, ResetResult
from .sessions import SessionStore

_LOG = logging.getLogger(__name__)

BROKER_URL_ENV = "LEC_HARNESS_BROKER_URL"
BROKER_TOKEN_ENV = "LEC_HARNESS_BROKER_TOKEN"
BROKER_JSON = "broker.json"
PROTOCOL_VERSION = 1
_MAX_BODY = 256 * 1024 * 1024  # 批量课件图等大请求的上限
_SESSION_ACTION_TIMEOUT_S = 30.0  # 会话管理 HTTP 请求超时（明显大于服务端重置总时限 10 秒）

# 当前进程内的 Broker 实例（宿主进程里的 HTTP 服务线程）
_CURRENT_LOCK = threading.Lock()
_CURRENT: HarnessBrokerServer | None = None  # type: ignore[name-defined]  # 见文件末尾类定义

# 线程本地标志：Broker 处理线程里为 True，防止 HarnessProvider 再次把自己当客户端递归调用
_SERVING = threading.local()

# 线程本地：最近一次经 Broker 成功执行的持久会话轮次的 ack 信息（worker 落库成功后用它回写 last_seen_turn_id）
_LAST_ACK = threading.local()

# 调用作用域（课程/用途），由 pipeline 用 harness_scope() 设置；第 2 阶段启用
SCOPE_VAR: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "lec_harness_scope", default=None
)

# 当前 worker 正在处理的后台任务编号（worker.py 启动时设置），随 complete 请求带给 Broker 用于取消联动
JOB_VAR: contextvars.ContextVar[int | None] = contextvars.ContextVar("lec_harness_job", default=None)


def set_job_id(job_id: int | None) -> contextvars.Token:
    """worker 进程启动时登记任务编号；返回用于恢复的 Token。"""
    return JOB_VAR.set(job_id)


def current_job_id() -> int | None:
    return JOB_VAR.get()


def cancel_job(job_id: int) -> int:
    """取消某个后台任务在本地 Broker 里的在途 turn；没有本地 Broker（或没有在途 turn）时返回 0。"""
    broker = current_broker()
    if broker is None:
        return 0
    return broker._pool.cancel_job(job_id)


class BrokerUnavailable(RuntimeError):
    """Broker 连接失败 / 未启动 / 令牌失效：调用方应回退直连无状态驱动，不得当作业务错误。"""


class BrokerRequestUnconfirmed(RuntimeError):
    """已连上 Broker 但等待重置响应超时：请求可能已受理，不得回退本地锁外清理。"""


def _is_connection_refused(exc: BaseException) -> bool:
    """只把明确未建立连接的拒绝/不可达归为可本地降级；半途断连不算。"""
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ConnectionRefusedError):
            return True
        if isinstance(current, OSError) and getattr(current, "errno", None) == errno.ECONNREFUSED:
            return True
        for attr in ("reason", "__cause__", "__context__"):
            nested = getattr(current, attr, None)
            if isinstance(nested, BaseException):
                stack.append(nested)
        for arg in getattr(current, "args", ()) or ():
            if isinstance(arg, BaseException):
                stack.append(arg)
    return False


def set_broker_env(url: str, token: str) -> None:
    os.environ[BROKER_URL_ENV] = url
    os.environ[BROKER_TOKEN_ENV] = token


def clear_broker_env() -> None:
    os.environ.pop(BROKER_URL_ENV, None)
    os.environ.pop(BROKER_TOKEN_ENV, None)


def set_current_broker(broker: HarnessBrokerServer) -> None:  # type: ignore[name-defined]
    global _CURRENT
    with _CURRENT_LOCK:
        _CURRENT = broker


def clear_current_broker(broker: HarnessBrokerServer) -> None:  # type: ignore[name-defined]
    global _CURRENT
    with _CURRENT_LOCK:
        if _CURRENT is broker:
            _CURRENT = None


def current_broker() -> HarnessBrokerServer | None:  # type: ignore[name-defined]
    with _CURRENT_LOCK:
        return _CURRENT


def am_i_serving() -> bool:
    """是否正在 Broker 处理线程内（避免 HarnessProvider 经客户端递归调用本进程的 Broker）。"""
    return bool(getattr(_SERVING, "in_broker", False))


@contextmanager
def harness_scope(course_id: int | None, purpose: str | None) -> Any:
    """设置当前 harness 调用的作用域（课程/用途）；第 2 阶段用于路由到对应持久会话。"""
    token = SCOPE_VAR.set({"course_id": course_id, "purpose": purpose})
    try:
        yield
    finally:
        SCOPE_VAR.reset(token)


def default_scope(profile: ModelProfile | HarnessChannel) -> dict[str, Any]:
    """当前调用的作用域；第 1 阶段 pipeline 还未设置 course/purpose，一律按无状态处理。"""
    scope = SCOPE_VAR.get()
    return {
        "course_id": scope.get("course_id") if scope else None,
        "purpose": scope.get("purpose") if scope else None,
        "session_mode": str(profile.options.get("session_mode", "persistent")),
    }


# ---------- 错误与用量的 JSON 序列化（Broker ↔ 客户端） ----------


def clear_last_ack() -> None:
    _LAST_ACK.value = None


def peek_last_ack() -> dict[str, Any] | None:
    """只读查看本轮最近一次 Broker 持久会话的 ack（H-7 纠错判断用，不弹出、不推进）。"""
    value = getattr(_LAST_ACK, "value", None)
    if isinstance(value, dict) and value.get("request_id"):
        return value
    return None


def pop_last_ack() -> dict[str, Any] | None:
    value = getattr(_LAST_ACK, "value", None)
    _LAST_ACK.value = None
    return value


def usage_payload(usage: Usage) -> dict[str, int]:
    return {
        "input_tokens": int(usage.input_tokens),
        "output_tokens": int(usage.output_tokens),
        "cache_read_tokens": int(usage.cache_read_tokens),
    }


def error_payload(exc: BaseException) -> dict[str, Any]:
    usage = getattr(exc, "usage", None) or Usage()
    payload: dict[str, Any] = {
        "type": type(exc).__name__,
        "message": str(exc),
        "usage": usage_payload(usage),
    }
    if isinstance(exc, QuotaExhaustedError):
        payload["reset_at"] = exc.reset_at
    if isinstance(exc, RefusalError):
        payload["category"] = exc.category
    if isinstance(exc, HarnessTransientError):
        payload["status_code"] = exc.status_code
    return payload


_ERROR_TYPES = {
    "LLMError": LLMError,
    "QuotaExhaustedError": QuotaExhaustedError,
    "RefusalError": RefusalError,
    "ContentBlockedError": ContentBlockedError,
    "EmptyResponseError": EmptyResponseError,
    "TruncatedOutputError": TruncatedOutputError,
    "InputTooLargeError": InputTooLargeError,
    "ModelUnavailableError": ModelUnavailableError,
    "HarnessTransientError": HarnessTransientError,
    "HarnessCancelled": HarnessCancelled,
    "HarnessToolCallError": HarnessToolCallError,
}


def raise_error(payload: dict[str, Any]) -> None:
    """把 Broker 回传的错误还原成原有异常类型，让 FallbackProvider / retry_transient 照常工作。"""
    usage = Usage(**dict(payload.get("usage") or {}))
    typ = str(payload.get("type") or "LLMError")
    cls = _ERROR_TYPES.get(typ, LLMError)
    message = str(payload.get("message") or "")
    if cls is QuotaExhaustedError:
        raise cls(message, usage, str(payload.get("reset_at") or ""))
    if cls is RefusalError:
        raise cls(message, usage, str(payload.get("category") or ""))
    if cls is HarnessTransientError:
        raise cls(message, payload.get("status_code"))
    raise cls(message, usage)


def _schema_qualname(schema: Any) -> str:
    return f"{schema.__module__}.{schema.__qualname__}"


def _resolve_schema(qualname: str | None) -> Any:
    if not qualname:
        return None
    module_name, _, class_name = qualname.rpartition(".")
    import importlib

    try:
        module = importlib.import_module(module_name)
        return getattr(module, class_name)
    except (ImportError, AttributeError) as exc:
        raise LLMError(f"Broker 无法加载结构化输出模型 {qualname}：{exc}") from exc


def _parts_payload(parts: Any) -> list[dict[str, Any]]:
    import base64

    payload: list[dict[str, Any]] = []
    for part in parts:
        if isinstance(part, TextPart):
            payload.append({"type": "text", "text": part.text})
        elif isinstance(part, ImagePart):
            payload.append({
                "type": "image",
                "mime_type": part.mime_type,
                "data": base64.standard_b64encode(part.data).decode("ascii"),
            })
        elif isinstance(part, AudioPart):
            payload.append({
                "type": "audio",
                "mime_type": part.mime_type,
                "data": base64.standard_b64encode(part.data).decode("ascii"),
            })
        else:
            raise LLMError(f"本机 Harness 不支持 {type(part).__name__} 输入")
    return payload


def _parts_from_payload(payload: list[dict[str, Any]]) -> list[Any]:
    import base64

    parts: list[Any] = []
    for item in payload or []:
        kind = str(item.get("type") or "")
        if kind == "text":
            parts.append(TextPart(str(item.get("text") or "")))
        elif kind == "image":
            parts.append(ImagePart(base64.standard_b64decode(item.get("data") or ""),
                                   str(item.get("mime_type") or "image/png")))
        elif kind == "audio":
            parts.append(AudioPart(base64.standard_b64decode(item.get("data") or ""),
                                   str(item.get("mime_type") or "audio/mp3")))
        else:
            raise LLMError(f"Broker 收到不支持的输入块类型：{kind or '（空）'}")
    return parts


# ---------- 客户端 ----------


class HarnessBrokerClient:
    """worker 侧客户端：把 harness 调用转发给 Broker 执行。"""

    def __init__(self, url: str, token: str, timeout_s: float | None = None) -> None:
        self.url = url.rstrip("/")
        self.token = token
        self.timeout_s = timeout_s

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json; charset=utf-8",
        }

    def health_status(self, timeout_s: float = 2.0) -> str:
        """健康检查结果：ok / unreachable（明确未连上）/ timeout（无响应）/ bad（有响应但状态或内容不对）。"""
        req = urllib.request.Request(self.url + "/v1/health", headers=self._headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                status = int(resp.status)
                raw = resp.read()
        except urllib.error.HTTPError:
            return "bad"
        except TimeoutError:
            return "timeout"
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                return "timeout"
            if _is_connection_refused(exc):
                return "unreachable"
            return "bad"
        except (ConnectionError, OSError) as exc:
            return "unreachable" if _is_connection_refused(exc) else "bad"
        except http.client.HTTPException:
            return "bad"
        if status != 200:
            return "bad"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return "bad"
        if not isinstance(data, dict) or data.get("ok") is not True:
            return "bad"
        return "ok"

    def health(self, timeout_s: float = 2.0) -> bool:
        return self.health_status(timeout_s=timeout_s) == "ok"

    def complete(
        self,
        profile: ModelProfile | HarnessChannel,
        parts: Any,
        *,
        system: str | None,
        schema: Any,
        effort: Any,
        max_tokens: int,
        scope: dict[str, Any] | None = None,
        stateless_parts: Any = None,
    ) -> tuple[str, Usage]:
        payload = {
            "target_type": "harness" if isinstance(profile, HarnessChannel) else "model",
            "profile": profile.model_dump(exclude={"fallback_profile"}),
            "schema_qualname": _schema_qualname(schema) if schema is not None else None,
            "parts": _parts_payload(parts),
            "system": system,
            "effort": effort,
            "max_tokens": max_tokens,
            "scope": scope or default_scope(profile),
            "job_id": current_job_id(),
        }
        if stateless_parts is not None:
            payload["stateless_parts"] = _parts_payload(stateless_parts)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.url + "/v1/complete", data=body, headers=self._headers(), method="POST"
        )
        # 作用域锁与并发槽共享排队预算，最多 300 秒；执行再留一个 timeout_s，外加 30 秒余量。
        timeout_s = self.timeout_s or profile.timeout_s
        queue_budget = min(timeout_s, HARNESS_QUEUE_TIMEOUT_CAP_S)
        client_timeout = queue_budget + timeout_s + 30
        try:
            with urllib.request.urlopen(req, timeout=client_timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403, 404):
                raise BrokerUnavailable(f"Broker 拒绝访问（HTTP {exc.code}）") from exc
            raw = exc.read()
        except TimeoutError as exc:
            raise LLMError(f"本机 Harness Broker 响应超时：{exc}", Usage()) from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise LLMError(f"本机 Harness Broker 响应超时：{exc.reason}", Usage()) from exc
            raise BrokerUnavailable(f"无法连接本机 Harness Broker：{exc}") from exc
        except (ConnectionError, OSError) as exc:
            raise BrokerUnavailable(f"无法连接本机 Harness Broker：{exc}") from exc
        try:
            result = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise BrokerUnavailable("Broker 返回了无法解析的响应") from exc
        if not isinstance(result, dict):
            raise BrokerUnavailable("Broker 返回了无法解析的响应")
        if result.get("ok"):
            usage = Usage(**dict(result.get("usage") or {}))
            ack = result.get("ack")
            if isinstance(ack, dict):
                _LAST_ACK.value = ack
            return str(result.get("text") or ""), usage
        err = result.get("error") or {"type": "LLMError", "message": "Broker 未知错误"}
        if isinstance(err, dict) and "不支持的输入块类型：audio" in str(err.get("message") or ""):
            raise BrokerUnavailable("运行中的旧版 Broker 尚未支持音频输入，回退直连驱动")
        raise_error(err)

    def _get_json(
        self, path: str, params: dict[str, Any] | None = None, *, timeout_s: float = 10.0, error_label: str = "本机 Harness Broker"
    ) -> dict[str, Any]:
        target = self.url + path + (("?" + urllib.parse.urlencode(params)) if params else "")
        req = urllib.request.Request(target, headers=self._headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise BrokerUnavailable(f"无法连接{error_label}：{exc}") from exc
        if not isinstance(data, dict):
            raise BrokerUnavailable("Broker 返回了无法解析的响应")
        return data

    def pool_status(self) -> dict[str, dict[str, int]]:
        data = self._get_json("/v1/pool/status", timeout_s=2.0, error_label="共享 Broker 池状态")
        pools = data.get("pools")
        return dict(pools) if isinstance(pools, dict) else {}

    def session_status(self, course_id: int, purpose: str) -> dict[str, Any] | None:
        data = self._get_json(
            "/v1/sessions/status", {"course_id": course_id, "purpose": purpose},
            timeout_s=2.0, error_label="会话上下文状态",
        )
        session = data.get("session")
        return dict(session) if isinstance(session, dict) else None

    def session_last_seen(
        self, course_id: int, purpose: str, prefix_hash: str | None = None,
        fingerprint: str | None = None, profile_name: str | None = None,
        harness_kind: str | None = None, model: str | None = None,
    ) -> int | None:
        """查询原生会话已看到的最后轮次；调用方给了身份字段时，服务端逐项比对映射记录。"""
        params: dict[str, Any] = {"course_id": course_id, "purpose": purpose}
        for key, value in (
            ("prefix_hash", prefix_hash), ("fingerprint", fingerprint),
            ("profile_name", profile_name), ("harness_kind", harness_kind), ("model", model),
        ):
            if value is not None:
                params[key] = value
        data = self._get_json(
            "/v1/sessions/last_seen", params,
            timeout_s=10.0, error_label="会话进度",
        )
        return data.get("last_seen_turn_id")

    def ack_session(self, course_id: int, purpose: str, request_id: str, turn_id: int) -> bool:
        """回写 last_seen_turn_id；失败只返回 False（下次调用会重新补齐漏轮），不影响问答结果。"""
        payload = {
            "course_id": course_id,
            "purpose": purpose,
            "request_id": request_id,
            "turn_id": turn_id,
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.url + "/v1/sessions/ack", data=body, headers=self._headers(), method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return bool(isinstance(data, dict) and data.get("ok"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return False

    def _post_session_action(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.url + path, data=body, headers=self._headers(), method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=_SESSION_ACTION_TIMEOUT_S) as resp:
                raw = resp.read()
        except TimeoutError as exc:
            raise BrokerRequestUnconfirmed(f"Broker 已受理但响应超时：{exc}") from exc
        except urllib.error.HTTPError as exc:
            raise BrokerRequestUnconfirmed(f"Broker 返回 HTTP {exc.code}，请求未确认") from exc
        except urllib.error.URLError as exc:
            if _is_connection_refused(exc):
                raise BrokerUnavailable(f"无法连接本机 Harness Broker：{exc}") from exc
            raise BrokerRequestUnconfirmed(f"Broker 请求可能已送达但未确认：{exc}") from exc
        except (ConnectionError, OSError) as exc:
            if _is_connection_refused(exc):
                raise BrokerUnavailable(f"无法连接本机 Harness Broker：{exc}") from exc
            raise BrokerRequestUnconfirmed(f"Broker 请求可能已送达但未确认：{exc}") from exc
        except http.client.HTTPException as exc:
            raise BrokerRequestUnconfirmed(f"Broker 响应不完整，请求未确认：{exc}") from exc
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise BrokerRequestUnconfirmed(f"Broker 响应无法解析，请求未确认：{exc}") from exc
        return data if isinstance(data, dict) else {"ok": False}

    def cancel_scope(self, course_id: int | None, purpose: str) -> bool:
        """取消指定会话作用域的在途 turn（不删映射、不删原生会话）。"""
        data = self._post_session_action(
            "/v1/sessions/cancel", {"course_id": course_id, "purpose": purpose}
        )
        return bool(data.get("ok"))

    @staticmethod
    def _reset_result(data: dict[str, Any]) -> ResetResult:
        if not isinstance(data, dict) or data.get("ok") is not True:
            raise BrokerRequestUnconfirmed("Broker 重置响应未确认（ok 不为 true）")
        cleaned = data.get("cleaned")
        if type(cleaned) is not int or cleaned < 0:
            raise BrokerRequestUnconfirmed(f"Broker 重置响应 cleaned 无效：{cleaned!r}")
        busy = data.get("busy", 0)  # 兼容缺少 busy 字段的旧版成功响应
        if type(busy) is not int or busy < 0:
            raise BrokerRequestUnconfirmed(f"Broker 重置响应 busy 无效：{busy!r}")
        return ResetResult(cleaned, busy)

    def reset_scope(self, course_id: int | None, purpose: str) -> ResetResult:
        """重置指定会话作用域：返回已重置数/忙碌未重置数。"""
        data = self._post_session_action(
            "/v1/sessions/reset", {"course_id": course_id, "purpose": purpose}
        )
        return self._reset_result(data)

    def reset_course(self, course_id: int) -> ResetResult:
        """重置一门课的全部 Harness 上下文（映射 + 原生会话 + 工作区）。"""
        data = self._post_session_action("/v1/sessions/reset_course", {"course_id": course_id})
        return self._reset_result(data)

    def reset_channel(self, channel_name: str) -> ResetResult:
        """删除渠道：按 channel_name 清理在途 turn、进程、映射与登记过的原生会话。"""
        data = self._post_session_action("/v1/sessions/reset-channel", {"channel_name": channel_name})
        return self._reset_result(data)

    def courseware_sent(
        self, course_id: int, purpose: str, lecture_id: int, prefix_hash: str | None = None,
        fingerprint: str | None = None, *, runtime_fingerprint: str | None = None,
        profile_name: str | None = None, harness_kind: str | None = None, model: str | None = None,
    ) -> bool:
        params: dict[str, Any] = {"course_id": course_id, "purpose": purpose, "lecture_id": lecture_id}
        for key, value in {
            "prefix_hash": prefix_hash, "fingerprint": fingerprint,
            "runtime_fingerprint": runtime_fingerprint, "profile_name": profile_name,
            "harness_kind": harness_kind, "model": model,
        }.items():
            if value is not None:
                params[key] = value
        query = urllib.parse.urlencode(params)
        req = urllib.request.Request(
            self.url + "/v1/sessions/courseware?" + query, headers=self._headers(), method="GET"
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return bool(isinstance(data, dict) and data.get("sent"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return False

    def mark_courseware_sent(
        self, course_id: int, purpose: str, request_id: str, lecture_id: int, fingerprint: str | None = None, *,
        prefix_hash: str | None = None, runtime_fingerprint: str | None = None,
        profile_name: str | None = None, harness_kind: str | None = None, model: str | None = None,
    ) -> bool:
        payload = {"course_id": course_id, "purpose": purpose, "request_id": request_id,
                   "lecture_id": lecture_id}
        for key, value in {
            "fingerprint": fingerprint, "prefix_hash": prefix_hash,
            "runtime_fingerprint": runtime_fingerprint, "profile_name": profile_name,
            "harness_kind": harness_kind, "model": model,
        }.items():
            if value is not None:
                payload[key] = value
        data = self._post_session_action("/v1/sessions/courseware", payload)
        return bool(data.get("ok"))


# ---------- 服务端 ----------


class _BrokerHandler(BaseHTTPRequestHandler):
    server_version = "LecHarnessBroker/1"

    @property
    def broker(self) -> HarnessBrokerServer:  # type: ignore[name-defined]
        return self.server.broker  # type: ignore[attr-defined]

    def _authenticated(self) -> bool:
        header = self.headers.get("Authorization", "")
        token = header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else ""
        return bool(token) and secrets.compare_digest(token, self.broker.token)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionResetError, BrokenPipeError) as exc:
            # worker 被取消退出后连接已断开，回写响应时忽略断连异常，避免打印无害堆栈
            self.close_connection = True
            _LOG.debug("Broker 回写响应时客户端已断开：%s", exc)

    def do_GET(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        if path == "/v1/health":
            if not self._authenticated():
                self._send_json(401, {"ok": False, "error": "令牌无效"})
                return
            self._send_json(200, {"ok": True, "pid": os.getpid(), "version": PROTOCOL_VERSION})
            return
        if path == "/v1/pool/status":
            if not self._authenticated():
                self._send_json(401, {"ok": False, "error": "令牌无效"})
                return
            self._send_json(200, {"ok": True, "pools": self.broker._pool.pool_stats()})
            return
        if path == "/v1/sessions/status":
            self._handle_session_status()
            return
        if path == "/v1/sessions/last_seen":
            self._handle_last_seen()
            return
        if path == "/v1/sessions/courseware":
            self._handle_courseware_get()
            return
        self._send_json(404, {"ok": False, "error": "没有这个接口"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/v1/complete":
            self._handle_complete()
            return
        if self.path == "/v1/sessions/ack":
            self._handle_ack()
            return
        if self.path == "/v1/sessions/cancel":
            self._handle_cancel()
            return
        if self.path == "/v1/sessions/reset":
            self._handle_reset()
            return
        if self.path == "/v1/sessions/reset_course":
            self._handle_reset_course()
            return
        if self.path == "/v1/sessions/reset-channel":
            self._handle_reset_channel()
            return
        if self.path == "/v1/sessions/courseware":
            self._handle_courseware_mark()
            return
        self._send_json(404, {"ok": False, "error": "没有这个接口"})

    def _read_json_body(self) -> dict[str, Any] | None:
        raw_length = self.headers.get("Content-Length")
        if not raw_length or not raw_length.isdigit() or int(raw_length) > _MAX_BODY:
            self._send_json(400, {"ok": False, "error": "请求体缺失或过大"})
            return None
        try:
            payload = json.loads(self.rfile.read(int(raw_length)).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"ok": False, "error": "请求体不是合法 JSON"})
            return None
        if not isinstance(payload, dict):
            self._send_json(400, {"ok": False, "error": "请求体必须是 JSON 对象"})
            return None
        return payload

    def _handle_complete(self) -> None:
        if not self._authenticated():
            self._send_json(401, {"ok": False, "error": "令牌无效"})
            return
        payload = self._read_json_body()
        if payload is None:
            return
        _SERVING.in_broker = True
        try:
            result = self.broker.handle_complete(payload)
        finally:
            _SERVING.in_broker = False
        self._send_json(200, result)

    def _handle_ack(self) -> None:
        if not self._authenticated():
            self._send_json(401, {"ok": False, "error": "令牌无效"})
            return
        payload = self._read_json_body()
        if payload is None:
            return
        self._send_json(200, self.broker.handle_ack(payload))

    def _parse_course_purpose_query(self) -> tuple[int, str] | None:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        try:
            course_id = int(query.get("course_id", ["0"])[0] or 0)
        except ValueError:
            self._send_json(400, {"ok": False, "error": "course_id 必须是整数"})
            return None
        return course_id, query.get("purpose", [""])[0]

    def _handle_session_status(self) -> None:
        if not self._authenticated():
            self._send_json(401, {"ok": False, "error": "令牌无效"})
            return
        parsed = self._parse_course_purpose_query()
        if parsed is None:
            return
        course_id, purpose = parsed
        self._send_json(200, {"ok": True, "session": self.broker._pool.session_status(course_id, purpose)})

    def _handle_last_seen(self) -> None:
        if not self._authenticated():
            self._send_json(401, {"ok": False, "error": "令牌无效"})
            return
        parsed = self._parse_course_purpose_query()
        if parsed is None:
            return
        course_id, purpose = parsed
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        # H-6 / 评审修复：调用方带了会话身份字段时，任一字段与记录不一致都按「没见过历史」处理
        expected = {
            key: query.get(key, [""])[0]
            for key in ("prefix_hash", "fingerprint", "profile_name", "harness_kind", "model")
        }
        expected = {key: value for key, value in expected.items() if value}
        record = self.broker._store.get(course_id, purpose)
        if expected and (
            not record or any(record.get(key) != value for key, value in expected.items())
        ):
            self._send_json(200, {"ok": True, "last_seen_turn_id": None})
            return
        self._send_json(200, {"ok": True, "last_seen_turn_id": record.get("last_seen_turn_id") if record else None})

    def _session_scope_from(self, payload: dict[str, Any]) -> tuple[int | None, str] | None:
        course_id = payload.get("course_id")
        purpose = payload.get("purpose")
        if not isinstance(purpose, str) or not purpose:
            return None
        if course_id is not None and not isinstance(course_id, int):
            return None
        return course_id, purpose

    def _handle_cancel(self) -> None:
        if not self._authenticated():
            self._send_json(401, {"ok": False, "error": "令牌无效"})
            return
        payload = self._read_json_body()
        if payload is None:
            return
        scope = self._session_scope_from(payload)
        if scope is None:
            self._send_json(400, {"ok": False, "error": "参数不完整"})
            return
        cancelled = self.broker.cancel_scope(scope[0], scope[1])
        self._send_json(200, {"ok": True, "cancelled": cancelled})

    def _handle_reset(self) -> None:
        if not self._authenticated():
            self._send_json(401, {"ok": False, "error": "令牌无效"})
            return
        payload = self._read_json_body()
        if payload is None:
            return
        scope = self._session_scope_from(payload)
        if scope is None:
            self._send_json(400, {"ok": False, "error": "参数不完整"})
            return
        result = self.broker.reset_scope(scope[0], scope[1])
        self._send_json(200, {"ok": True, "cleaned": result.cleaned, "busy": result.busy})

    def _handle_reset_course(self) -> None:
        if not self._authenticated():
            self._send_json(401, {"ok": False, "error": "令牌无效"})
            return
        payload = self._read_json_body()
        if payload is None:
            return
        course_id = payload.get("course_id")
        if not isinstance(course_id, int):
            self._send_json(400, {"ok": False, "error": "参数不完整"})
            return
        result = self.broker.reset_course(course_id)
        self._send_json(200, {"ok": True, "cleaned": result.cleaned, "busy": result.busy})

    def _handle_reset_channel(self) -> None:
        if not self._authenticated():
            self._send_json(401, {"ok": False, "error": "令牌无效"})
            return
        payload = self._read_json_body()
        if payload is None:
            return
        channel_name = payload.get("channel_name")
        if not isinstance(channel_name, str) or not channel_name:
            self._send_json(400, {"ok": False, "error": "参数不完整"})
            return
        result = self.broker.reset_channel(channel_name)
        self._send_json(200, {"ok": True, "cleaned": result.cleaned, "busy": result.busy})

    def _handle_courseware_get(self) -> None:
        if not self._authenticated():
            self._send_json(401, {"ok": False, "error": "令牌无效"})
            return
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        try:
            course_id = int(query.get("course_id", ["0"])[0] or 0)
            lecture_id = int(query.get("lecture_id", ["0"])[0] or 0)
        except ValueError:
            self._send_json(400, {"ok": False, "error": "course_id / lecture_id 必须是整数"})
            return
        purpose = query.get("purpose", [""])[0]
        prefix_hash = query.get("prefix_hash", [""])[0] or None
        fingerprint = query.get("fingerprint", [""])[0] or None
        sent = self.broker._store.courseware_sent(
            course_id, purpose, lecture_id, fingerprint,
            prefix_hash=prefix_hash,
            runtime_fingerprint=query.get("runtime_fingerprint", [""])[0] or None,
            profile_name=query.get("profile_name", [""])[0] or None,
            harness_kind=query.get("harness_kind", [""])[0] or None,
            model=query.get("model", [""])[0] or None,
        )
        self._send_json(200, {"ok": True, "sent": sent})

    def _handle_courseware_mark(self) -> None:
        if not self._authenticated():
            self._send_json(401, {"ok": False, "error": "令牌无效"})
            return
        payload = self._read_json_body()
        if payload is None:
            return
        course_id = payload.get("course_id")
        purpose = payload.get("purpose")
        request_id = payload.get("request_id")
        lecture_id = payload.get("lecture_id")
        fingerprint = payload.get("fingerprint")
        if not isinstance(course_id, int) or not isinstance(purpose, str) or not request_id \
                or not isinstance(lecture_id, int) or (fingerprint is not None and not isinstance(fingerprint, str)):
            self._send_json(400, {"ok": False, "error": "参数不完整"})
            return
        marked = self.broker._store.mark_courseware_sent(
            course_id, purpose, request_id, lecture_id, fingerprint,
            prefix_hash=payload.get("prefix_hash"),
            runtime_fingerprint=payload.get("runtime_fingerprint"),
            profile_name=payload.get("profile_name"),
            harness_kind=payload.get("harness_kind"),
            model=payload.get("model"),
        )
        self._send_json(200, {"ok": marked})

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        _LOG.debug("Broker HTTP %s", format % args)


class HarnessBrokerServer:
    """宿主进程内的 Broker：回环 HTTP + 令牌 + broker.json（可选）+ Job Object。"""

    def __init__(self, data_dir: Path, *, write_global: bool) -> None:
        self.data_dir = data_dir
        self.root = harness_cache_root(data_dir)
        self.write_global = write_global
        self.token = secrets.token_urlsafe(32)
        self.pid = os.getpid()
        self.url = ""
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._store = SessionStore(self.root)
        self._pool = HarnessPool(self._store)

    # ---- 生命周期 ----

    def start(self) -> None:
        from . import job

        job.create_harness_job()
        self.root.mkdir(parents=True, exist_ok=True)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _BrokerHandler)
        httpd.broker = self  # type: ignore[attr-defined]
        self._httpd = httpd
        self.url = f"http://127.0.0.1:{httpd.server_address[1]}"
        self._thread = threading.Thread(target=httpd.serve_forever, name="lec-harness-broker", daemon=True)
        self._thread.start()
        set_current_broker(self)
        set_broker_env(self.url, self.token)
        if self.write_global:
            self._write_broker_json()

    def stop(self) -> None:
        from . import job

        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        # 先正常关闭常驻会话进程，再靠 Job Object 兜底收割残留
        self._pool.close_all()
        if self.write_global:
            self._remove_broker_json_if_mine()
        clear_current_broker(self)
        clear_broker_env()
        job.close_harness_job()

    def _write_broker_json(self) -> None:
        data = {
            "url": self.url,
            "token": self.token,
            "pid": self.pid,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "version": PROTOCOL_VERSION,
        }
        path = self.root / BROKER_JSON
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)

    def _remove_broker_json_if_mine(self) -> None:
        path = self.root / BROKER_JSON
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict) and data.get("pid") == self.pid:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    # ---- 处理请求 ----

    def workspace_for(self, profile: ModelProfile | HarnessChannel, scope: dict[str, Any]) -> Any:
        """为单题问答持久会话（purpose='qa:*'）准备只读课程工作区；extract 等非问答步骤或未启用时返回 None。

        是否挂载统一由 HarnessChannel.mounts_workspace 判定（常驻会话 + qa: + workspace_access）；
        默认 Claude Code 开启、其余渠道关闭（agy 等 ACP 的文件读写不经权限回调且不受 cwd 限制），
        用户显式 workspace_access = true 时允许，风险由设置页/配置注释说明。
        """
        purpose = str(scope.get("purpose") or "")
        if not isinstance(profile, HarnessChannel) or not profile.mounts_workspace(purpose):
            return None
        course_id = scope.get("course_id")
        if not isinstance(course_id, int):
            return None
        from .workspace import sync_course_workspace

        try:
            return sync_course_workspace(self.data_dir, course_id)
        except Exception:  # noqa: BLE001 —— 工作区只是增强，失败不能拖垮问答/整理笔记
            _LOG.warning("同步课程工作区失败（course_id=%s）", course_id, exc_info=True)
            return None

    def handle_complete(self, payload: dict[str, Any]) -> dict[str, Any]:
        from ..harness_adapter import HarnessProvider

        profile_data = payload.get("profile")
        if not isinstance(profile_data, dict):
            return {"ok": False, "error": {"type": "LLMError", "message": "请求缺少 profile"}}
        if payload.get("target_type") != "harness":
            # 类型纯化后 Broker 只服务 HarnessChannel；ModelProfile 误传入直接给显式错误，不再兜底走 ModelProfile
            return {"ok": False, "error": {"type": "LLMError",
                                            "message": "本机 Harness Broker 只接受 HarnessChannel 渠道；ModelProfile 请使用 API 适配器"}}
        try:
            profile = HarnessChannel.model_validate(profile_data)
            provider = HarnessProvider(profile)
            schema = _resolve_schema(payload.get("schema_qualname"))
            parts = _parts_from_payload(payload.get("parts"))
            alt_payload = payload.get("stateless_parts")
            stateless_parts = _parts_from_payload(alt_payload) if alt_payload is not None else None
            max_tokens = int(payload.get("max_tokens") or profile.max_output)
            scope = payload.get("scope") or default_scope(profile)
            use_persistent = bool(scope.get("purpose")) and profile.uses_persistent_session
            workspace_dir = self.workspace_for(profile, scope) if use_persistent else None
            # 按最终是否真的挂载统一处理 QA 预检追加的工作区提示：挂载去掉标记保留内容，未挂载整段删除
            mounted = workspace_dir is not None and workspace_dir.is_dir()
            from .workspace import sanitize_workspace_hints

            system_text, parts = sanitize_workspace_hints(
                payload.get("system"), parts, mounted=mounted
            )
            if stateless_parts is not None:
                _, stateless_parts = sanitize_workspace_hints(
                    payload.get("system"), stateless_parts, mounted=mounted
                )
            request = HarnessRequest(
                profile=profile,
                parts=parts,
                system=system_text,
                schema=schema,
                effort=payload.get("effort"),
                max_tokens=max_tokens,
                stateless_parts=stateless_parts,
            )
            if use_persistent:
                job_id = payload.get("job_id")
                response, ack = self._pool.complete(
                    provider, request, scope, workspace_dir=workspace_dir,
                    job_id=int(job_id) if isinstance(job_id, int) else None,
                )
                return {
                    "ok": True,
                    "text": response.text,
                    "usage": usage_payload(response.usage),
                    "ack": ack,
                }
            # 无状态路径服务端不重试：瞬态错误由客户端 _complete_via_broker 统一重试，避免双层乘积。
            # 同时登记到池的在途表（复用 job/作用域索引），让 cancel_job、cancel_scope 与重置能置位取消事件。
            request_id = str(uuid.uuid4())
            cancel = threading.Event()
            job_id = payload.get("job_id")
            job_id = int(job_id) if isinstance(job_id, int) else None
            course_id = scope.get("course_id")
            course_id = course_id if isinstance(course_id, int) else None
            purpose = scope.get("purpose")
            purpose = purpose if isinstance(purpose, str) else ""
            self._pool._register_inflight(
                request_id, cancel, job_id, course_id, purpose,
                profile_name=profile.name, harness_kind=profile.harness_kind,
            )
            try:
                if cancel.is_set():
                    raise HarnessCancelled("Broker 无状态请求在启动前已取消")
                text, usage = provider._complete_once(
                    parts,
                    system=system_text,
                    schema=schema,
                    effort=payload.get("effort"),
                    max_tokens=max_tokens,
                    cancel=cancel,
                )
            finally:
                self._pool._unregister_inflight(request_id, job_id, course_id, purpose)
            return {"ok": True, "text": text, "usage": usage_payload(usage)}
        except Exception as exc:  # noqa: BLE001 —— 业务异常原样序列化回传给调用方
            return {"ok": False, "error": error_payload(exc)}

    def handle_ack(self, payload: dict[str, Any]) -> dict[str, Any]:
        """worker 在 QAStore.add 落库成功后回写 last_seen_turn_id。

        只有 request_id 与映射里最后一次原生成功轮次一致才推进，防止旧调用/回落轮次错误推进。
        """
        course_id = payload.get("course_id")
        purpose = payload.get("purpose")
        request_id = payload.get("request_id")
        turn_id = payload.get("turn_id")
        if not isinstance(course_id, int) or not purpose or not request_id or not isinstance(turn_id, int):
            return {"ok": False, "error": "参数不完整"}
        advanced = self._store.ack_last_seen(course_id, purpose, request_id, turn_id)
        return {"ok": advanced}

    def cancel_scope(self, course_id: int | None, purpose: str) -> int:
        """取消指定会话作用域的在途 turn（保留映射与原生会话，供取消联动使用）。"""
        return self._pool.cancel_scope(course_id, purpose)

    def reset_scope(self, course_id: int | None, purpose: str) -> ResetResult:
        """重置一个会话作用域：取消在途 → 清映射 → 清理登记过的原生会话。"""
        return self._pool.reset_scope(course_id, purpose)

    def reset_course(self, course_id: int) -> ResetResult:
        """重置一门课的全部 Harness 上下文（映射、池会话与登记过的原生会话）；不删除可重建的课程工作区。"""
        return self._pool.reset_course_sessions(course_id)

    def reset_channel(self, channel_name: str) -> ResetResult:
        """删除渠道：按 channel_name 清运行态（在途 turn、池进程、映射与登记过的原生会话）。"""
        return self._pool.reset_channel(channel_name)


# ---------- 宿主入口辅助 ----------


def _pid_alive(pid: int) -> bool:
    from . import job

    return job.pid_alive(pid)


def read_broker_info(data_dir: Path) -> dict[str, Any] | None:
    """读取全局 broker.json；pid 不存活或字段缺失时返回 None（调用方还要带令牌健康检查）。"""
    path = harness_cache_root(data_dir) / BROKER_JSON
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("url") or not data.get("token"):
        return None
    pid = data.get("pid")
    if pid is not None and not _pid_alive(int(pid)):
        return None
    return data


def broker_is_alive(data_dir: Path) -> bool:
    """判定是否有可复用的存活 Broker：pid 存活 + 带令牌的健康接口（防 Windows PID 复用误判）。"""
    info = read_broker_info(data_dir)
    if not info:
        return False
    try:
        return HarnessBrokerClient(str(info["url"]), str(info["token"])).health()
    except Exception:  # noqa: BLE001
        return False


def _discover_broker_status(data_dir: Path) -> str:
    """发现可用 Broker：ok / none（未发现或连不上）/ unconfirmed（有响应但健康检查异常）。"""
    url = os.environ.get(BROKER_URL_ENV)
    token = os.environ.get(BROKER_TOKEN_ENV)
    if url and token:
        status = HarnessBrokerClient(url, token).health_status()
        if status == "ok":
            return "ok"
        if status == "bad":
            return "unconfirmed"
        # 已失效的旧环境变量（拒绝/超时）：清掉，继续从磁盘 broker.json 发现
        clear_broker_env()
    info = read_broker_info(data_dir)
    if not info:
        return "none"
    status = HarnessBrokerClient(str(info["url"]), str(info["token"])).health_status()
    if status == "ok":
        set_broker_env(str(info["url"]), str(info["token"]))
        return "ok"
    if status in ("timeout", "bad"):
        return "unconfirmed"
    return "none"


def discover_broker_env(data_dir: Path) -> bool:
    """若环境变量已指向存活 Broker，或磁盘上有存活 Broker，则把 url/token 写入环境变量。

    HarnessProvider 只读环境变量，因此 worker 无需知道书库路径；宿主进程在启动时调用本函数即可。
    已有环境变量也做一次带令牌的健康检查（防止 Windows PID 复用/陈旧 env 指向已死 Broker）。
    """
    return _discover_broker_status(data_dir) == "ok"


@contextmanager
def start_shared_broker(data_dir: Path):
    """执行器宿主（JobRunner owner）启动共享 Broker 并写全局 broker.json。"""
    broker = HarnessBrokerServer(data_dir, write_global=True)
    broker.start()
    try:
        yield broker
    finally:
        broker.stop()


@contextmanager
def start_temp_broker(data_dir: Path):
    """`lec run` 等无执行器锁场景的临时 Broker：不写全局 broker.json，只经环境变量传递给本进程调用。"""
    broker = HarnessBrokerServer(data_dir, write_global=False)
    broker.start()
    try:
        yield broker
    finally:
        broker.stop()


@contextmanager
def cli_broker(data_dir: Path):
    """`lec run` 等纯命令行场景：优先复用存活 Broker，否则临时拉起（退出时关闭）。

    临时 Broker 不写全局 broker.json，因此不会覆盖桌面端/`lec serve` 正在使用的共享 Broker。
    """
    if client_from_env() is not None:
        yield None
        return
    if discover_broker_env(data_dir):
        yield None
        return
    with start_temp_broker(data_dir):
        yield None


def client_from_env(timeout_s: float | None = None) -> HarnessBrokerClient | None:
    """按环境变量构造客户端；变量缺失时返回 None。"""
    url = os.environ.get(BROKER_URL_ENV)
    token = os.environ.get(BROKER_TOKEN_ENV)
    if not url or not token:
        return None
    return HarnessBrokerClient(url, token, timeout_s=timeout_s)


def _reset_course_local(data_dir: Path, course_id: int) -> ResetResult:
    """没有可用 Broker 时的本地清理（例如纯 CLI 场景）：清映射并清理登记过的原生会话，不动工作区。"""
    root = harness_cache_root(data_dir)
    store = SessionStore(root)
    records = [record for record in store.all() if str(record.get("course_id")) == str(course_id)]
    from . import cleanup

    for record in records:
        kind = record.get("harness_kind")
        session_id = record.get("native_session_id")
        purpose = record.get("purpose")
        if isinstance(purpose, str):
            store.delete(course_id, purpose)
        if isinstance(session_id, str) and session_id:
            try:
                cleanup.clean_native_session(kind, session_id)
            except Exception:  # noqa: BLE001
                _LOG.debug("本地作废清理原生会话 %s 失败", session_id, exc_info=True)
    return ResetResult(len(records), 0)


def _reset_scope_local(data_dir: Path, course_id: int | None, purpose: str) -> ResetResult:
    """没有可用 Broker 时的本地清理：只清这一个会话作用域的映射与登记过的原生会话。"""
    store = SessionStore(harness_cache_root(data_dir))
    if course_id is None:
        return ResetResult(0, 0)
    record = store.delete(course_id, purpose)
    if record is None:
        return ResetResult(0, 0)
    from . import cleanup

    kind = record.get("harness_kind")
    session_id = record.get("native_session_id")
    if isinstance(session_id, str) and session_id:
        try:
            cleanup.clean_native_session(kind, session_id)
        except Exception:  # noqa: BLE001
            _LOG.debug("本地作废清理原生会话 %s 失败", session_id, exc_info=True)
    return ResetResult(1, 0)


def _local_broker_for(data_dir: Path) -> HarnessBrokerServer | None:
    broker = current_broker()
    if broker is not None and broker.root == harness_cache_root(data_dir):
        return broker
    return None


def _readonly_client(data_dir: Path) -> HarnessBrokerClient | None:
    """面向网页只读状态展示的客户端：只探活、不改进程环境变量，也不向外泄露 url/token。"""
    env_client = client_from_env(timeout_s=1.5)
    if env_client is not None and env_client.health(timeout_s=1.0):
        return env_client
    info = read_broker_info(data_dir)
    if not info:
        return None
    candidate = HarnessBrokerClient(str(info["url"]), str(info["token"]), timeout_s=1.5)
    return candidate if candidate.health(timeout_s=1.0) else None


def read_pool_stats(data_dir: Path) -> dict[str, dict[str, int]] | None:
    """读取存活 Broker 进程池活跃/空闲计数；无存活 Broker 时返回 None。"""
    local = _local_broker_for(data_dir)
    if local is not None:
        return local._pool.pool_stats()
    client = _readonly_client(data_dir)
    if client is None:
        return None
    try:
        return client.pool_status()
    except BrokerUnavailable:
        return None


def read_session_status(data_dir: Path, course_id: int, purpose: str) -> dict[str, Any] | None:
    """读取指定会话上下文统计；Broker 存活优先走池查询，否则直接只读 SessionStore。"""
    local = _local_broker_for(data_dir)
    if local is not None:
        return local._pool.session_status(course_id, purpose)
    client = _readonly_client(data_dir)
    if client is not None:
        try:
            return client.session_status(course_id, purpose)
        except BrokerUnavailable:
            pass
    record = SessionStore(harness_cache_root(data_dir)).get(course_id, purpose)
    if not isinstance(record, dict):
        return None
    return {
        "turn_count": int(record.get("turn_count") or 0),
        "last_context_tokens": int(record.get("last_context_tokens") or 0),
    }


def _reset_via_broker(
    data_dir: Path,
    local_action: Any,
    client_action: Any,
    local_fallback: Any,
    warn_label: str,
) -> ResetResult:
    local = _local_broker_for(data_dir)
    if local is not None:
        return local_action(local)
    client = client_from_env()
    if client is not None:
        try:
            return client_action(client)
        except BrokerRequestUnconfirmed as exc:
            _LOG.warning("Broker 已受理%s但响应超时，结果未确认：%s", warn_label, exc)
            return ResetResult(0, 0, unconfirmed=True)
        except BrokerUnavailable:
            clear_broker_env()
    # 非 owner 从属网页进程在宿主重启 Broker 后，先从最新 broker.json 重连再决定是否本地降级
    status = _discover_broker_status(data_dir)
    if status == "ok":
        reconnected = client_from_env()
        if reconnected is not None:
            try:
                return client_action(reconnected)
            except BrokerRequestUnconfirmed as exc:
                _LOG.warning("Broker 已受理%s但响应超时，结果未确认：%s", warn_label, exc)
                return ResetResult(0, 0, unconfirmed=True)
            except BrokerUnavailable:
                clear_broker_env()
    elif status == "unconfirmed":
        _LOG.warning("发现 Broker 阶段健康检查异常，%s结果未确认", warn_label)
        return ResetResult(0, 0, unconfirmed=True)
    _LOG.warning("共享 Broker 不可达，回退本地清理%s", warn_label)
    return local_fallback()


def reset_scope_harness(data_dir: Path, course_id: int | None, purpose: str) -> ResetResult:
    """重置一个会话作用域：优先本地 Broker，其次共享 Broker HTTP（失效先重连）；连不上才回退本地清文件。"""
    return _reset_via_broker(
        data_dir,
        lambda broker: broker.reset_scope(course_id, purpose),
        lambda client: client.reset_scope(course_id, purpose),
        lambda: _reset_scope_local(data_dir, course_id, purpose),
        f"会话作用域 {course_id}/{purpose}",
    )


def reset_course_harness(data_dir: Path, course_id: int) -> ResetResult:
    """重置一门课的全部 Harness 上下文（删课程/重置本课上下文时调用）；HTTP 失效先重连再本地降级。"""
    return _reset_via_broker(
        data_dir,
        lambda broker: broker.reset_course(course_id),
        lambda client: client.reset_course(course_id),
        lambda: _reset_course_local(data_dir, course_id),
        f"课程 {course_id} 的 Harness 上下文",
    )


def _reset_channel_local(data_dir: Path, channel_name: str) -> ResetResult:
    """没有可用 Broker 时的本地按渠道清理：删映射并清理登记过的原生会话。"""
    store = SessionStore(harness_cache_root(data_dir))
    cleaned = 0
    from . import cleanup

    for record in list(store.all()):
        if str(record.get("profile_name") or "") != channel_name:
            continue
        course_id = record.get("course_id")
        purpose = record.get("purpose")
        session_id = record.get("native_session_id")
        kind = record.get("harness_kind")
        if isinstance(course_id, int) and isinstance(purpose, str):
            store.delete(course_id, purpose)
        if isinstance(session_id, str) and session_id:
            try:
                cleanup.clean_native_session(kind, session_id)
            except Exception:  # noqa: BLE001
                _LOG.debug("本地按渠道清理原生会话 %s 失败", session_id, exc_info=True)
        cleaned += 1
    return ResetResult(cleaned, 0)


def reset_channel_harness(data_dir: Path, channel_name: str) -> ResetResult:
    """删除本机 Harness 渠道时清理运行态：优先本地 Broker，其次共享 Broker HTTP；连不上才回退本地清文件。"""
    return _reset_via_broker(
        data_dir,
        lambda broker: broker.reset_channel(channel_name),
        lambda client: client.reset_channel(channel_name),
        lambda: _reset_channel_local(data_dir, channel_name),
        f"渠道 {channel_name} 的 Harness 上下文",
    )
