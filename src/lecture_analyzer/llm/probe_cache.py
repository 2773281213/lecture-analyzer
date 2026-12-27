"""C-9：能力探测结果的持久化缓存（全仓唯一一套，写在 harness_cache_root/probe_results.json）。

约束（方案 C-9 / D4）：
- 键与全站引用一致：API 档案用裸名（同名冲突时 model:<name>），Harness 用 harness:<name>，
  统一由 AppConfig.ref_for_target() 生成；
- 配置指纹包含探测版本与会影响探测结果的档案字段；API 密钥只以加盐 HMAC-SHA256 的摘要进入
  指纹，不保存明文，也不保存可直接比对的裸哈希；
- 盐文件与缓存放在同一个本机缓存目录；盐文件缺失或损坏时重新生成并清空整份缓存；
- Harness 的配置指纹不含 CLI 的 mtime / size；CLI 版本号只作为独立的展示字段记录，不触发失效；
- detail 落盘前经 doctor.redact_text 脱敏；
- 写入用同目录临时文件加 os.replace，模块级锁保护读改写，避免并发写坏文件；
- read() 返回 (record, is_stale)：没有记录时为 (None, False)，指纹或版本对不上时为 (record, True)。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..apphome import harness_cache_root
from ..config import (
    AppConfig,
    ConfigError,
    _ENV_LOCK,
    _env_value_and_origin,
    load_config,
    read_env_view,
    resolve_request_endpoint,
)
from ..llm.base import HarnessChannel, ModelProfile, effective_structured

_LOG = logging.getLogger(__name__)

PROBE_VERSION = 1
CACHE_FILENAME = "probe_results.json"
SALT_FILENAME = "probe_cache_salt"
_SALT_BYTES = 32
_OPTION_KEYS = (
    "stream",
    "include_usage",
    "max_tokens_param",
    "extra_body",
    "refusal_fallback",
)
_OPTION_DEFAULTS: dict[str, Any] = {
    "stream": False,
    "include_usage": True,
    "max_tokens_param": "max_tokens",
    "extra_body": None,
    "refusal_fallback": True,
}
_UNSET = object()

_LOCK = threading.RLock()


def cache_root(data_dir: Path) -> Path:
    return harness_cache_root(data_dir)


def normalized_cache_root(data_dir: Path) -> str:
    """用于快照对比的规范化缓存根目录（忽略大小写/分隔符/相对路径写法差异）。"""
    root = cache_root(data_dir)
    return os.path.normcase(os.path.normpath(str(root)))


def cache_path(data_dir: Path) -> Path:
    """探测结果缓存的完整路径（本机缓存目录，不在书库/同步盘内）。"""
    return cache_root(data_dir) / CACHE_FILENAME


def salt_path(data_dir: Path) -> Path:
    """密钥指纹用本机随机盐的路径（与缓存同目录）。"""
    return cache_root(data_dir) / SALT_FILENAME


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True)
    _atomic_write_bytes(path, (text + "\n").encode("utf-8"))


def _ensure_salt(data_dir: Path) -> tuple[bytes, bool]:
    """取本机盐；缺失/损坏时生成新盐并清掉整份旧缓存。返回（盐，是否刚重建）。调用方持锁。"""
    path = salt_path(data_dir)
    try:
        salt = path.read_bytes() if path.is_file() else b""
    except OSError:
        salt = b""
    if len(salt) >= _SALT_BYTES:
        return salt, False
    new_salt = secrets.token_bytes(_SALT_BYTES)
    _atomic_write_bytes(path, new_salt)
    # 盐变了，旧缓存里的密钥 HMAC 无法再与当前盐比对：整体清空
    try:
        cache_path(data_dir).unlink(missing_ok=True)
    except OSError:
        _LOG.debug("清空旧探测缓存失败", exc_info=True)
    return new_salt, True


def _read_records(data_dir: Path) -> dict[str, Any]:
    path = cache_path(data_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): value for key, value in data.items() if isinstance(value, dict)}


def _target_key(cfg: AppConfig, target: ModelProfile | HarnessChannel) -> str:
    return cfg.ref_for_target(target)


def _api_key_value(profile: ModelProfile) -> str:
    try:
        return profile.api_key() or ""
    except Exception:  # noqa: BLE001 —— 凭据管理器不可用时按空密钥处理，不让探测失败
        return ""


def _api_key_fingerprint(
    salt: bytes, profile: ModelProfile, secret: str | None = None
) -> str:
    value = _api_key_value(profile) if secret is None else secret
    digest = hmac.new(salt, value.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()
    return digest[:16]


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# SDK 在档案与环境变量都没给地址时使用的官方默认地址；快照要显式冻结它，避免构造期间环境变量变化。
_DEFAULT_BASE_URLS: dict[str, str] = {
    "openai_compat": "https://api.openai.com/v1/",
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com/",
}


def _effective_request_url(
    target: ModelProfile, *, missing: bool | None = None
) -> str:
    if missing is None:
        missing = bool(target.missing_base_url)
    if missing:
        return ""  # D-1 缺地址判定优先于 SDK 默认地址，绝不补成官方地址放行
    url = target.request_url().strip()
    if url:
        return url
    return _DEFAULT_BASE_URLS.get(target.adapter, "")


def _fingerprint_with_salt(
    target: ModelProfile | HarnessChannel,
    salt: bytes,
    *,
    secret: str | None = None,
) -> str:
    if isinstance(target, HarnessChannel):
        payload: dict[str, Any] = {
            "probe_version": PROBE_VERSION,
            "kind": "harness",
            "runtime": target.runtime_fingerprint(),
            "vision": bool(target.vision),
            "audio": bool(target.can_transcribe_audio),
        }
    else:
        options = target.options or {}
        payload = {
            "probe_version": PROBE_VERSION,
            "kind": "api",
            "adapter": target.adapter,
            "model": target.model,
            "request_url": _effective_request_url(target),
            "structured": effective_structured(target),
            "vision": bool(target.vision),
            "audio": bool(target.can_transcribe_audio),
            "supports_effort": bool(target.supports_effort),
            "options": {key: options.get(key, _OPTION_DEFAULTS[key]) for key in _OPTION_KEYS},
            "key": _api_key_fingerprint(salt, target, secret),
        }
    return hashlib.sha256(_canonical(payload).encode("utf-8", "surrogatepass")).hexdigest()


def fingerprint(
    cfg: AppConfig,
    target: ModelProfile | HarnessChannel | str,
    *,
    data_dir: Path | None = None,
    secret: str | None = None,
) -> str:
    """当前配置的探测指纹（不含 CLI 的 mtime/size，也不把密钥明文写进摘要。

    secret 仅由探测快照传入，用于把指纹绑定到实际请求使用的那份密钥。
    """
    if isinstance(target, str):
        target = cfg.resolve_target(target)
    dd = data_dir if data_dir is not None else cfg.data_dir
    with _LOCK:
        salt, _created = _ensure_salt(dd)
    return _fingerprint_with_salt(target, salt, secret=secret)


@dataclass(frozen=True)
class ProbeSnapshot:
    """一次探测请求开始时的完整快照：目标、固定凭据副本、预期指纹与脱敏密钥。"""

    target: ModelProfile | HarnessChannel
    request_target: ModelProfile | HarnessChannel
    fingerprint: str
    key: str
    secrets: tuple[str, ...] = ()
    data_dir: Path | None = None
    request_url: str = ""
    cache_root: str = ""

    def redact(self, text: Any) -> str:
        return _redact(text, self.secrets)


class ProbeSnapshotError(ConfigError):
    """目标已删除或配置无法读取，本次探测取消。"""


def _probe_secret_from_view(
    target: ModelProfile,
    env_view: Mapping[str, str],
    os_environ_view: Mapping[str, str],
) -> str:
    """纯函数：从同一次读取的 .env 视图与进程环境视图取快照密钥（凭据管理器优先）。"""
    name = target.api_key_env
    if not name:
        return ""
    from ..credentials import is_valid_name, stored

    if not is_valid_name(name):
        return ""
    try:
        saved = stored(name)
    except Exception:  # noqa: BLE001
        saved = None
    if saved:
        return str(saved)
    value, _origin = _env_value_and_origin(name, env_view, os_environ_view)
    return str(value or "")


def snapshot(
    cfg: AppConfig,
    target: ModelProfile | HarnessChannel | str,
    *,
    data_dir: Path | None = None,
) -> ProbeSnapshot:
    """固定本次探测快照（单次读取设计）。

    在 C-10 的 _ENV_LOCK 内：
    1) 一次性读取 .env 到 env_view，并用这份视图从磁盘重新加载当前配置；
    2) 按规范引用（命名空间+名称）从新配置解析目标，目标不存在则取消；
    3) 用纯函数 resolve_request_endpoint(target, env_view, os_environ_view) 一次得到
       请求地址、缺地址判定与来源；密钥也取自同一份视图；
    4) 构造探测副本并计算指纹。锁外不再回读配置/磁盘环境来补齐快照。
    """
    if isinstance(target, str):
        ref = target.strip()
        original_type: type[ModelProfile | HarnessChannel] | None = None
        original_name = ""
    else:
        original_type = type(target)
        original_name = target.name
        if isinstance(target, HarnessChannel):
            ref = f"harness:{target.name}"
        else:
            ref = f"model:{target.name}"
    if not ref:
        raise ProbeSnapshotError("没有指定模型档案或 Harness 渠道")
    with _ENV_LOCK:
        env_view: dict[str, str] = {}
        cfg_effective = cfg
        if cfg.source is not None:
            env_path = cfg.source.parent / ".env"
            try:
                env_view = read_env_view(env_path)
                cfg_effective = load_config(cfg.source, _env_view=env_view)
            except ConfigError as exc:
                raise ProbeSnapshotError(f"当前配置文件不可读，已取消：{exc}") from exc
            try:
                current = cfg_effective.resolve_target(ref)
            except ConfigError as exc:
                raise ProbeSnapshotError(f"配置里的目标已不存在：{exc}") from exc
        else:
            try:
                current = cfg_effective.resolve_target(ref)
            except ConfigError as exc:
                raise ProbeSnapshotError(f"配置里的目标已不存在：{exc}") from exc
        if current is None:
            raise ProbeSnapshotError(f"配置里的目标「{ref}」已不存在")
        if (
            original_type is not None
            and original_type is not type(current)
        ):
            # 同名目标若换了命名空间，不再当作同一目标探测
            raise ProbeSnapshotError(f"配置里的目标「{ref}」类型已改变")
        target = current
        os_environ_view = dict(os.environ)
        if isinstance(target, HarnessChannel):
            request_target: ModelProfile | HarnessChannel = target
            request_url = ""
            secret = ""
            secrets: tuple[str, ...] = ()
        else:
            request_url, missing, _source = resolve_request_endpoint(
                target, env_view, os_environ_view
            )
            secret = _probe_secret_from_view(target, env_view, os_environ_view)
            request_target = target.with_probe_snapshot(
                secret, request_url, missing_base_url=missing,
            )
            secrets = (secret,) if secret else ()
        dd = data_dir if data_dir is not None else cfg_effective.data_dir
        with _LOCK:
            salt, _created = _ensure_salt(dd)
        fp = _fingerprint_with_salt(request_target, salt, secret=secret)
        return ProbeSnapshot(
            target=target,
            request_target=request_target,
            fingerprint=fp,
            key=_target_key(cfg_effective, target),
            secrets=secrets,
            data_dir=dd,
            request_url=request_url,
            cache_root=normalized_cache_root(dd),
        )


def secrets_for(target: ModelProfile | HarnessChannel) -> list[str]:
    """当前密钥值（只存在内存，不落盘）；保留供独立调用方使用。"""
    if isinstance(target, HarnessChannel):
        return []
    key = _api_key_value(target)
    return [key] if key else []


def _redact(text: Any, secrets: Sequence[str]) -> str:
    from ..doctor import redact_text

    # 探测路径已知密钥按长度优先精确替换（含长度小于 4 的短密钥）；doctor 的通用规则保留作第二层。
    raw = str(text or "")
    for secret in sorted({str(item) for item in secrets if item}, key=len, reverse=True):
        raw = raw.replace(secret, "***")
    return redact_text(raw, secrets=secrets)


def redact_for_target(target: ModelProfile | HarnessChannel, text: Any) -> str:
    """按目标当前密钥做与探测快照同口径的脱敏（错误翻译、远程型号查询等共用）。"""
    return _redact(text, secrets_for(target))


def _plain_fix(value: Any, secrets: Sequence[str]) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        data = dict(value)
    elif hasattr(value, "__dataclass_fields__"):
        from dataclasses import asdict

        data = asdict(value)
    else:
        return None
    if "message" in data:
        data["message"] = _redact(data.get("message"), secrets)
    return data


def _normalize_ping(value: Any, secrets: Sequence[str]) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        status = str(value.get("status") or "")
        if not status:
            status = "ok" if value.get("ok") else "failed"
        return {"status": status, "detail": _redact(value.get("detail", value.get("message", "")), secrets)}
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return {"status": "ok" if value[0] else "failed", "detail": _redact(value[1], secrets)}
    return {"status": str(value), "detail": ""}


def _normalize_caps(value: Any, secrets: Sequence[str]) -> dict[str, Any] | None:
    if value is None:
        return {}
    entries: list[tuple[str, Any]] = []
    if isinstance(value, Mapping):
        entries = [(str(key), item) for key, item in value.items()]
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, Mapping):
                key = str(item.get("key") or "")
                if key:
                    entries.append((key, item))
            else:
                key = str(getattr(item, "key", "") or "")
                if key:
                    entries.append((key, item))
    caps: dict[str, Any] = {}
    for key, item in entries:
        if isinstance(item, Mapping):
            data = {
                "status": str(item.get("status") or ""),
                "detail": _redact(item.get("detail", ""), secrets),
            }
            if "effective_mode" in item:
                data["effective_mode"] = str(item.get("effective_mode") or "")
            fix = item.get("fix")
            if fix is not None:
                data["fix"] = _plain_fix(fix, secrets)
        else:
            data = {
                "status": str(getattr(item, "status", "") or ""),
                "detail": _redact(getattr(item, "detail", ""), secrets),
            }
            if hasattr(item, "effective_mode"):
                data["effective_mode"] = str(getattr(item, "effective_mode", "") or "")
            fix = getattr(item, "fix", None)
            if fix is not None:
                data["fix"] = _plain_fix(fix, secrets)
        caps[key] = data
    return caps


def _cli_version(target: ModelProfile | HarnessChannel) -> str:
    """探测写入时读取一次 CLI 版本（仅展示，不进指纹）；渲染页面时不再调用。"""
    if not isinstance(target, HarnessChannel):
        return ""
    try:
        resolved = target.harness_resolved()
        if resolved is None:
            return ""
        from .harness.discovery import probe_harness_version

        return probe_harness_version(resolved) or ""
    except Exception:  # noqa: BLE001 —— 版本只是展示信息
        return ""


def write(
    cfg: AppConfig,
    target: ModelProfile | HarnessChannel | str,
    record: Mapping[str, Any] | None = None,
    *,
    ping: Any = _UNSET,
    caps: Any = _UNSET,
    fix: Any = _UNSET,
    checked_at: str | None = None,
    cli_version: str | None = None,
    data_dir: Path | None = None,
    redact_secrets: Sequence[str] | None = None,
    expected_fingerprint: str | None = None,
    expected_key: str | None = None,
) -> dict[str, Any] | None:
    """写入一条探测结果并返回落盘记录；未传入的 ping/caps 保留同指纹旧值，指纹变了则丢弃旧值。

    ping 可以是 (ok, detail) 或 {'status','detail'}；caps 可以是 CapabilityResult 列表 / 字典；
    fix 可以是 Issue 或字典。所有 detail/message 落盘前都会脱敏。
    record 允许传入一条完整记录（只读取其中的 ping/caps/fix/checked_at/cli_version 字段）。
    expected_fingerprint 是探测快照开始时的指纹：在锁内重新核对当前配置/密钥，
    不一致时返回 None 且不写盘，避免请求结束后、落盘前发生轮换导致错误绑定。
    """
    if isinstance(target, str):
        target = cfg.resolve_target(target)
    if isinstance(record, Mapping):
        if ping is _UNSET and "ping" in record:
            ping = record.get("ping")
        if caps is _UNSET and "caps" in record:
            caps = record.get("caps")
        if fix is _UNSET and "fix" in record:
            fix = record.get("fix")
        if checked_at is None and record.get("checked_at"):
            checked_at = str(record.get("checked_at"))
        if cli_version is None and "cli_version" in record:
            cli_version = str(record.get("cli_version") or "")
    dd = data_dir if data_dir is not None else cfg.data_dir
    secrets = list(secrets_for(target))
    if redact_secrets:
        secrets.extend(str(value) for value in redact_secrets if value)
    secrets = list(dict.fromkeys(secrets))
    with _LOCK:
        salt, created = _ensure_salt(dd)
        records = {} if created else _read_records(dd)
        key = _target_key(cfg, target)
        fp = fingerprint(cfg, target, data_dir=dd)
        if expected_fingerprint is not None and fp != expected_fingerprint:
            return None
        if expected_key is not None and key != expected_key:
            return None
        previous = records.get(key)
        same = (
            isinstance(previous, dict)
            and previous.get("fingerprint") == fp
            and previous.get("probe_version") == PROBE_VERSION
        )
        prev = previous if same else {}
        record: dict[str, Any] = {
            "fingerprint": fp,
            "probe_version": PROBE_VERSION,
            "checked_at": checked_at or datetime.now().astimezone().isoformat(timespec="seconds"),
            "cli_version": (
                str(cli_version)
                if cli_version is not None
                else (_cli_version(target) or str(prev.get("cli_version") or ""))
            ),
            "ping": (
                _normalize_ping(prev.get("ping"), secrets)
                if ping is _UNSET
                else _normalize_ping(ping, secrets)
            ),
            "caps": (
                _normalize_caps(prev.get("caps"), secrets)
                if caps is _UNSET
                else _normalize_caps(caps, secrets)
            ),
            "fix": (
                _plain_fix(prev.get("fix"), secrets)
                if fix is _UNSET
                else _plain_fix(fix, secrets)
            ),
        }
        records[key] = record
        _atomic_write_json(cache_path(dd), records)
        return record


store = write


def write_ping(
    cfg: AppConfig,
    target: ModelProfile | HarnessChannel,
    ok: bool,
    detail: str,
    *,
    fix: Any = _UNSET,
    data_dir: Path | None = None,
    checked_at: str | None = None,
    redact_secrets: Sequence[str] | None = None,
    expected_fingerprint: str | None = None,
    expected_key: str | None = None,
) -> dict[str, Any] | None:
    # 最近一次连接测试失败：旧的能力通过结果不再代表当前可用，清掉 caps 以显示「连接失败」
    caps: Any = _UNSET if ok else {}
    return write(
        cfg,
        target,
        ping={"status": "ok" if ok else "failed", "detail": detail},
        caps=caps,
        fix=fix,
        data_dir=data_dir,
        checked_at=checked_at,
        redact_secrets=redact_secrets,
        expected_fingerprint=expected_fingerprint,
        expected_key=expected_key,
    )


def write_capabilities(
    cfg: AppConfig,
    target: ModelProfile | HarnessChannel,
    results: Any,
    *,
    fix: Any = _UNSET,
    data_dir: Path | None = None,
    checked_at: str | None = None,
    redact_secrets: Sequence[str] | None = None,
    expected_fingerprint: str | None = None,
    expected_key: str | None = None,
) -> dict[str, Any] | None:
    return write(
        cfg, target, caps=results, fix=fix, data_dir=data_dir, checked_at=checked_at,
        redact_secrets=redact_secrets, expected_fingerprint=expected_fingerprint,
        expected_key=expected_key,
    )


def capability_verified(record: Mapping[str, Any] | None) -> bool:
    """能力已验证：所有声明的能力都是 ok 或 skipped，且至少有一项为 ok（全部 skipped 不算）。"""
    if not isinstance(record, Mapping):
        return False
    caps = record.get("caps")
    if not isinstance(caps, Mapping):
        return False
    statuses = [
        str(item.get("status") or "")
        for item in caps.values()
        if isinstance(item, Mapping)
    ]
    if not statuses:
        return False
    return any(status == "ok" for status in statuses) and all(
        status in ("ok", "skipped") for status in statuses
    )


def capability_failed(record: Mapping[str, Any] | None) -> list[str]:
    """能力异常：返回失败、截断或无法下结论的能力键（用于状态分级）。"""
    if not isinstance(record, Mapping):
        return []
    caps = record.get("caps")
    if not isinstance(caps, Mapping):
        return []
    return [
        str(key)
        for key, item in caps.items()
        if isinstance(item, Mapping) and str(item.get("status") or "") in ("failed", "inconclusive")
    ]


def read(
    cfg: AppConfig,
    target: ModelProfile | HarnessChannel | str,
    *,
    data_dir: Path | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """读取某档案/渠道的探测记录，返回 (record, is_stale)。

    - 没有记录或盐文件刚重建（旧缓存已清空）时返回 (None, False)；
    - 指纹或 probe_version 对不上时返回 (record, True)，供页面显示「已过期」。
    """
    dd = data_dir if data_dir is not None else cfg.data_dir
    with _LOCK:
        try:
            _salt, created = _ensure_salt(dd)
        except OSError:  # 磁盘满了、文件夹写不进去：当作没检测过，设置页照样要能打开
            _LOG.warning("检测记录的文件写不进去，这次当作没有检测过", exc_info=True)
            return None, False
        if created:
            return None, False
        records = _read_records(dd)
        if isinstance(target, str):
            try:
                resolved = cfg.resolve_target(target)
            except ConfigError:
                return None, False
            key = _target_key(cfg, resolved)
            record = records.get(key)
        else:
            resolved = target
            key = _target_key(cfg, resolved)
            record = records.get(key)
        if not isinstance(record, dict):
            return None, False
        current = fingerprint(cfg, resolved, data_dir=dd)
        stale = (
            record.get("fingerprint") != current
            or record.get("probe_version") != PROBE_VERSION
        )
        return record, stale


def clear(data_dir: Path) -> None:
    """清空探测缓存（保留盐；测试和显式重置用）。"""
    with _LOCK:
        try:
            cache_path(data_dir).unlink(missing_ok=True)
        except OSError:
            _LOG.debug("清空探测缓存失败", exc_info=True)


__all__ = [
    "CACHE_FILENAME",
    "PROBE_VERSION",
    "SALT_FILENAME",
    "ProbeSnapshot",
    "ProbeSnapshotError",
    "cache_path",
    "cache_root",
    "capability_failed",
    "capability_verified",
    "clear",
    "fingerprint",
    "normalized_cache_root",
    "read",
    "redact_for_target",
    "salt_path",
    "secrets_for",
    "snapshot",
    "store",
    "write",
    "write_capabilities",
    "write_ping",
]
