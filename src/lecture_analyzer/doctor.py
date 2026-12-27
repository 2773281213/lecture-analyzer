"""`lec doctor`：只读的环境体检与脱敏诊断包。

检查项都只在本机进行，默认不联网（`--online` 才复用设置页的探活与能力检测）。诊断包里的文本先经过
`redact_*` 系列纯函数脱敏：密钥与令牌、用户主目录、课程素材路径、中转站地址；生成后完全由用户决定是否分享。
"""

from __future__ import annotations

import io
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from importlib import util as importlib_util
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

from dotenv import dotenv_values

from . import __version__, apphome, archive, backup, community
from .config import AppConfig, ConfigError, load_config
from .library_schema import SCHEMA_VERSION

STATUS_OK = "ok"
STATUS_NOTE = "note"
STATUS_PROBLEM = "problem"
STATUS_LABELS = {STATUS_OK: "正常", STATUS_NOTE: "注意", STATUS_PROBLEM: "问题"}

BUNDLE_README = """课程书架 · 诊断包

这个压缩包由 `lec doctor --bundle`（或设置页的「导出诊断包」）在本机生成，不会自动发送给任何人。
分享到 GitHub Issue 之前，请先自己打开检查一遍，确认没有不想公开的内容。

包含哪些内容：
- doctor.txt：环境体检报告（Python、ffmpeg、7-Zip、配置、模型档案、磁盘、云同步、本地语音识别、数据库）；
- config.redacted.toml：脱敏后的 config.toml；
- env.keys.txt：.env 里出现的键名，不含任何值；
- logs/：最近几个后台任务日志的末尾（只保留失败任务会留下日志）；
- desktop.log.tail.txt：桌面程序日志的末尾（如果存在）；
- system.txt：版本与平台信息；
- database.txt：数据库 schema 版本与各表行数（不含任何正文）。

已经做了哪些脱敏：
- 密钥、令牌按常见格式（sk-、AIza、Bearer、Basic、不带 Bearer 的 Authorization、JSON/dict 里的 api_key、
  URL 或查询串中的 key=/token= 等）以及进程环境、.env 和凭据管理器里的各档案密钥值替换为 ***；
- 用户主目录替换为 ~（包括单反斜杠、双反斜杠和正斜杠的写法），课程目录与素材的绝对路径（包括主目录下的
  子路径、含空格路径、UNC 路径和 WindowsPath(...) 形式）只保留最后一段名称；
- 接口地址只保留协议与主机名，去掉路径、查询参数和账号信息（如 https://用户:密码@主机/v1?key=... 只留下协议和主机）。

生成后还会逐个文件做一次兜底扫描：当前用户名（USERNAME 和主目录最后一段）、主目录的各种写法和实际密钥值
如果仍有残留，会拒绝生成诊断包并提示原因。

诊断包不含录音、课件原文件、笔记与问答正文；但日志里可能仍有课程名、讲次标题等文字，请在分享前自行检查。
"""

SECRET_KEYS = {"api_key", "apikey", "key", "token", "access_token", "secret", "password", "passwd", "authorization"}
PATH_KEYS = {"data_dir", "model_dir"}
LOCAL_ASR_MODULES = {
    "numpy": "numpy",
    "torch": "PyTorch",
    "funasr": "FunASR",
    "transformers": "Transformers（Qwen3-ASR）",
    "modelscope": "ModelScope（模型下载）",
}
JOB_LOG_COUNT = 5
JOB_LOG_TAIL_LINES = 120
DESKTOP_LOG_TAIL_LINES = 200
MAX_TAIL_CHARS = 60_000
FREE_SPACE_NOTE_BYTES = 2 * 1024**3
FREE_SPACE_PROBLEM_BYTES = 500 * 1024**2
BACKUP_STALE_DAYS = 7


@dataclass(frozen=True)
class Check:
    key: str
    title: str
    status: str
    detail: str


@dataclass(frozen=True)
class DoctorReport:
    checks: tuple[Check, ...]
    cfg: AppConfig | None
    config_path: Path | None
    config_error: str = ""
    generated_at: datetime = field(default_factory=datetime.now)
    extra_secrets: tuple[str, ...] = ()

    @property
    def problems(self) -> int:
        return sum(1 for check in self.checks if check.status == STATUS_PROBLEM)

    @property
    def notes(self) -> int:
        return sum(1 for check in self.checks if check.status == STATUS_NOTE)


def running_from_source() -> bool:
    """包目录旁边有 pyproject.toml 时按源码运行；安装版在 site-packages 里。"""
    import lecture_analyzer

    package = Path(lecture_analyzer.__file__).resolve()
    return (package.parents[2] / "pyproject.toml").is_file() if len(package.parents) > 2 else False


def _python_check() -> Check:
    version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    mode = "源码运行" if running_from_source() else "安装版"
    status = STATUS_OK if sys.version_info >= (3, 12) else STATUS_NOTE
    return Check("python", "Python 与运行方式", status, f"Python {version}（{mode}）")


def _ffmpeg_check() -> Check:
    from . import media

    try:
        exe = media.ffmpeg_exe()
    except Exception as exc:  # noqa: BLE001 —— 缺依赖、路径损坏都算同一类问题
        return Check("ffmpeg", "ffmpeg", STATUS_PROBLEM, f"找不到 ffmpeg：{exc}")
    if not Path(exe).is_file():
        return Check("ffmpeg", "ffmpeg", STATUS_PROBLEM, f"ffmpeg 文件不存在：{Path(exe).name}")
    try:
        result = subprocess.run([exe, "-version"], capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as exc:
        return Check("ffmpeg", "ffmpeg", STATUS_PROBLEM, f"ffmpeg 无法运行：{exc}")
    if result.returncode != 0:
        return Check("ffmpeg", "ffmpeg", STATUS_PROBLEM, f"ffmpeg 运行失败（退出码 {result.returncode}）")
    first = (result.stdout or "").splitlines()[0] if result.stdout else "版本未知"
    return Check("ffmpeg", "ffmpeg", STATUS_OK, f"可用（{Path(exe).name}，{first[:80]}）")


def _seven_zip_check() -> Check:
    command = archive.find_tool(".7z")
    if command is None:
        return Check("seven_zip", "7-Zip", STATUS_NOTE,
                     "没有找到 7-Zip 或 WinRAR：rar、7z 压缩包需要先手动解压（zip 不受影响）")
    return Check("seven_zip", "7-Zip", STATUS_OK, f"可用（{Path(command[0]).name}）")


def _config_check(cfg: AppConfig | None, error: str) -> Check:
    if cfg is None:
        return Check("config", "配置文件", STATUS_PROBLEM, error or "读不到 config.toml")
    problems = cfg.check()
    if problems:
        return Check("config", "配置文件", STATUS_NOTE, "；".join(problems))
    return Check("config", "配置文件", STATUS_OK, f"能正常加载：{cfg.source or cfg.root / 'config.toml'}")


def _profile_check(cfg: AppConfig | None, *, online: bool) -> Check:
    if cfg is None:
        return Check("profiles", "模型档案", STATUS_NOTE, "配置文件读不到，跳过模型档案检查")
    entries: list[tuple[str, Any]] = [
        *[(name, profile) for name, profile in cfg.models.items()],
        *[(f"harness:{name}", channel) for name, channel in cfg.harnesses.items()],
    ]
    if not entries:
        return Check("profiles", "模型档案", STATUS_PROBLEM, "config.toml 里没有模型档案或本机 Harness 渠道")
    lines: list[str] = []
    bad = 0
    ready: list = []
    for name, profile in entries:
        if not profile.is_configured:
            lines.append(f"{name}：没有填写型号")
            bad += 1
        elif profile.missing_base_url:
            lines.append(f"{name}：缺少接口地址")
            bad += 1
        elif not profile.has_usable_auth:
            lines.append(f"{name}：{profile.auth_issue() or '缺少密钥'}")
            bad += 1
        elif profile.is_harness:
            lines.append(f"{name}：就绪（{profile.model}，{profile.endpoint_label()}）")
            ready.append(profile)
        else:
            lines.append(f"{name}：就绪（{profile.model}）")
            ready.append(profile)
    if online and ready:
        from .llm.harness.discovery import get_harness_spec, probe_harness_version
        from .llm.probe import check_capabilities, ping, short_error

        for profile in ready:
            try:
                ok, text = ping(profile)
            except Exception as exc:  # noqa: BLE001 —— 网络与鉴权错误统一显示摘要
                ok, text = False, short_error(exc)
            if not ok and profile.is_harness:
                spec = get_harness_spec(profile.harness_kind)
                resolved = profile.harness_resolved()
                ver = probe_harness_version(resolved) if resolved is not None else ""
                extra_hints: list[str] = []
                if ver:
                    extra_hints.append(f"CLI 版本：{ver}")
                if spec is not None and spec.login_hint not in text:
                    extra_hints.append(f"若未登录请先运行 `{spec.login_hint}`")
                if extra_hints:
                    text = f"{text}；{'，'.join(extra_hints)}"
            lines.append(f"{profile.name} 探活：{'可用' if ok else '失败'}（{text}）")
            if not ok:
                bad += 1
                continue
            results = check_capabilities(profile)
            failed = [result for result in results if result.status == "failed"]
            if failed:
                bad += 1
                lines.append(f"{profile.name} 能力：{'；'.join(f'{r.label} {r.detail}' for r in failed)}")
    status = STATUS_PROBLEM if bad and bad >= len(entries) else STATUS_NOTE if bad else STATUS_OK
    return Check("profiles", "模型档案", status, "；".join(lines))


def _writable(path: Path) -> str:
    """目录能否写入；能写返回空串，否则返回原因。"""
    try:
        path.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".doctor-", dir=path)
        os.close(fd)
        Path(name).unlink(missing_ok=True)
    except OSError as exc:
        return str(exc)
    return ""


def _storage_check(cfg: AppConfig | None) -> Check:
    if cfg is None:
        return Check("storage", "书库与磁盘空间", STATUS_NOTE, "配置文件读不到，跳过目录检查")
    reasons = [(label, _writable(path)) for label, path in (("书库", cfg.root), ("数据目录", cfg.data_dir))]
    unwritable = [f"{label}不能写（{reason}）" for label, reason in reasons if reason]
    if unwritable:
        return Check("storage", "书库与磁盘空间", STATUS_PROBLEM, "；".join(unwritable))
    try:
        usage = shutil.disk_usage(cfg.data_dir if cfg.data_dir.exists() else cfg.root)
    except OSError as exc:
        return Check("storage", "书库与磁盘空间", STATUS_NOTE, f"目录可写，但读不到剩余空间：{exc}")
    free = usage.free
    size = backup.human_size(free)
    if free < FREE_SPACE_PROBLEM_BYTES:
        return Check("storage", "书库与磁盘空间", STATUS_PROBLEM, f"书库和数据目录可写，但剩余空间只有 {size}")
    if free < FREE_SPACE_NOTE_BYTES:
        return Check("storage", "书库与磁盘空间", STATUS_NOTE, f"书库和数据目录可写；剩余空间偏少（{size}）")
    return Check("storage", "书库与磁盘空间", STATUS_OK, f"书库和数据目录可写；剩余 {size}")


def _sync_check(cfg: AppConfig | None) -> Check:
    if cfg is None:
        return Check("sync", "云同步文件夹", STATUS_NOTE, "配置文件读不到，跳过检查")
    warning = apphome.sync_warning(cfg.data_dir) or apphome.sync_warning(cfg.root)
    if warning:
        return Check("sync", "云同步文件夹", STATUS_NOTE, warning)
    return Check("sync", "云同步文件夹", STATUS_OK, "书库不在云同步文件夹")


def _local_asr_check(cfg: AppConfig | None) -> Check:
    missing = [label for module, label in LOCAL_ASR_MODULES.items() if importlib_util.find_spec(module) is None]
    backend = (cfg.asr.backend if cfg else "auto").strip()
    local_default = not backend.startswith("llm")
    if not missing:
        return Check("local_asr", "本地语音识别", STATUS_OK, "依赖齐全（" + "、".join(LOCAL_ASR_MODULES.values()) + "）")
    detail = "缺少 " + "、".join(missing)
    if cfg is None:
        return Check("local_asr", "本地语音识别", STATUS_NOTE, detail)
    if local_default:
        return Check("local_asr", "本地语音识别", STATUS_PROBLEM,
                     f"{detail}：本地转写不可用，请运行 `uv sync --extra asr`，或在设置页改用大模型转写")
    return Check("local_asr", "本地语音识别", STATUS_NOTE,
                 f"{detail}；当前默认用大模型转写，不影响使用")


def _database_check(cfg: AppConfig | None, now: datetime | None) -> Check:
    if cfg is None:
        return Check("database", "数据库与备份", STATUS_NOTE, "配置文件读不到，跳过数据库检查")
    db_path = cfg.data_dir / "lecture.db"
    latest = backup.last_backup(cfg.data_dir)
    backup_text = (f"最近备份：{latest.created_text}（{latest.size_text}）" if latest
                   else "还没有备份（下次打开书架会自动备份，也可以运行 `lec backup now`）")
    if not db_path.is_file():
        return Check("database", "数据库与备份", STATUS_NOTE, f"还没有书库数据库；{backup_text}")
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA query_only = ON")
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        check = str(conn.execute("PRAGMA quick_check").fetchone()[0])
    except (sqlite3.Error, TypeError) as exc:
        return Check("database", "数据库与备份", STATUS_PROBLEM, f"数据库打不开：{exc}；{backup_text}")
    finally:
        if conn is not None:
            conn.close()
    if check != "ok":
        return Check("database", "数据库与备份", STATUS_PROBLEM, f"数据库完整性检查未通过：{check}；{backup_text}")
    parts = [f"schema 版本 {version}（当前程序 {SCHEMA_VERSION}）"]
    status = STATUS_OK
    if version > SCHEMA_VERSION:
        status = STATUS_PROBLEM
        parts.append("数据库版本高于当前程序，请升级后再打开")
    elif version < SCHEMA_VERSION:
        status = STATUS_NOTE
        parts.append("下次打开会先备份再自动升级")
    parts.append(backup_text)
    if latest is None:
        status = status if status == STATUS_PROBLEM else STATUS_NOTE
    elif (now or datetime.now()) - latest.created_at > timedelta(days=BACKUP_STALE_DAYS):
        status = status if status == STATUS_PROBLEM else STATUS_NOTE
        parts.append(f"备份已超过 {BACKUP_STALE_DAYS} 天，建议运行 `lec backup now`")
    return Check("database", "数据库与备份", status, "；".join(parts))


def _notes_completeness_check(cfg: AppConfig | None) -> Check:
    """只读检查已有笔记是否完整，列出不完整的讲。"""
    if cfg is None:
        return Check("notes", "笔记完整性", STATUS_NOTE, "配置文件读不到，跳过笔记完整性检查")
    db_path = cfg.data_dir / "lecture.db"
    if not db_path.is_file():
        return Check("notes", "笔记完整性", STATUS_OK, "还没有书库数据库")

    from .library import Library
    from .pipeline.coverage import library_coverage

    class _ReadOnlyLibrary:
        """借书库的读取方法用：Library 自己打开时会建表、升级，检查不能动书库。"""
        notes, segments = Library.notes, Library.segments

        def __init__(self, conn: sqlite3.Connection) -> None:
            self.conn = conn

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        rows = conn.execute(
            "SELECT l.id, l.seq, c.name AS course_name"
            " FROM lecture l JOIN course c ON c.id = l.course_id"
            " ORDER BY c.position, c.id, l.seq"
        ).fetchall()
        view = _ReadOnlyLibrary(conn)
        incomplete, unreadable = [], []
        for row in rows:
            label = f"{row['course_name']} 第 {row['seq']} 讲"
            try:
                coverage = library_coverage(view, int(row["id"]))  # type: ignore[arg-type]
            except ValueError:  # 单条笔记损坏：记下来，继续检查后面的讲
                unreadable.append(label)
                continue
            if coverage is not None and coverage.incomplete:
                incomplete.append(label)
    except sqlite3.Error as exc:
        return Check("notes", "笔记完整性", STATUS_NOTE, f"数据库读取失败：{exc}")
    finally:
        if conn is not None:
            conn.close()
    problems = [
        f"{title}：" + "、".join(labels)
        for title, labels in (("不完整的讲", incomplete), ("笔记读取失败的讲", unreadable)) if labels
    ]
    if problems:
        return Check("notes", "笔记完整性", STATUS_NOTE, "；".join(problems))
    return Check("notes", "笔记完整性", STATUS_OK, "没有不完整的笔记")


def _harness_check(cfg: AppConfig | None) -> Check:
    """只读检查本机 Harness 缓存目录可写性、broker.json 存活状态与持久会话数量（绝不输出令牌）。"""
    if cfg is None:
        return Check("harness", "本机 Harness 进程池", STATUS_NOTE, "配置文件读不到，跳过本机 Harness 检查")
    import json

    from .llm.harness import is_session_uuid, job
    from .llm.harness.broker import BROKER_JSON, HarnessBrokerClient
    from .llm.harness.sessions import SessionStore

    root = apphome.harness_cache_root(cfg.data_dir)
    has_harness = bool(cfg.harnesses)
    if has_harness or root.exists():
        unwritable = _writable(root)
    else:
        ancestor = root
        while not ancestor.exists() and ancestor.parent != ancestor:
            ancestor = ancestor.parent
        unwritable = _writable(ancestor)
    if unwritable:
        return Check("harness", "本机 Harness 进程池", STATUS_PROBLEM, f"缓存目录不可写（{unwritable}）")

    status = STATUS_OK
    parts: list[str] = ["缓存目录可写" if (has_harness or root.exists()) else "未使用（缓存父目录可写）"]

    broker_path = root / BROKER_JSON
    if broker_path.is_file():
        alive = False
        pid_text = ""
        try:
            data = json.loads(broker_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            url = str(data.get("url") or "")
            token = str(data.get("token") or "")
            pid = data.get("pid")
            try:
                pid_ok = pid is None or job.pid_alive(int(pid))
            except (TypeError, ValueError):
                pid_ok = False
            if url and token and pid_ok and HarnessBrokerClient(url, token).health(timeout_s=0.5):
                alive = True
                if pid is not None:
                    pid_text = f"（PID {pid}）"
        if alive:
            parts.append(f"共享 Broker 运行中{pid_text}")
        else:
            parts.append("发现残留 broker.json（进程已退出，下次启动会自动清理）")
            status = STATUS_NOTE
    else:
        parts.append("共享 Broker 未运行")

    records = SessionStore(root).all()
    invalid = sum(
        1 for record in records
        if record.get("native_session_id") and not is_session_uuid(str(record["native_session_id"]))
    )
    session_note = f"持久会话记录 {len(records)} 个"
    if invalid:
        session_note += f"（其中 {invalid} 条 ID 异常，下次将自动重建）"
        status = STATUS_NOTE
    parts.append(session_note)
    return Check("harness", "本机 Harness 进程池", status, "；".join(parts))


def run_doctor(config_path: Path | None = None, *, online: bool = False, now: datetime | None = None) -> DoctorReport:
    """依次执行全部只读检查；配置文件读不到时仍返回其余检查的结果。"""
    # 先快照进程环境中已有的密钥值，避免 load_config 读取 .env 覆盖同名变量后漏掉旧值
    pre_secrets = tuple(sorted(_env_mapping_secrets(os.environ)))
    cfg: AppConfig | None = None
    error = ""
    try:
        cfg = load_config(config_path)
    except UnicodeDecodeError as exc:
        error = f"config.toml 或 .env 不是 UTF-8 编码，请用 UTF-8 另存：{exc}"
    except (ConfigError, OSError, ValueError) as exc:
        error = str(exc)
    resolved = cfg.source if cfg is not None else (Path(config_path) if config_path else None)
    checks = (
        _python_check(),
        _ffmpeg_check(),
        _seven_zip_check(),
        _config_check(cfg, error),
        _profile_check(cfg, online=online),
        _storage_check(cfg),
        _harness_check(cfg),
        _sync_check(cfg),
        _local_asr_check(cfg),
        _database_check(cfg, now),
        _notes_completeness_check(cfg),
    )
    return DoctorReport(checks, cfg, resolved, error, extra_secrets=pre_secrets)


def format_report(report: DoctorReport) -> str:
    lines = [
        f"lecture-analyzer 环境体检（v{__version__}）",
        f"生成时间：{report.generated_at.strftime('%Y-%m-%d %H:%M:%S')}",
        f"结果：{report.problems} 个问题，{report.notes} 项注意",
        "",
    ]
    for check in report.checks:
        lines.append(f"[{STATUS_LABELS[check.status]}] {check.title}：{check.detail}")
    lines.extend(["", "本报告只在本机生成，不会自动发送；分享前请先检查其中有没有敏感信息。"])
    return "\n".join(lines) + "\n"


# ---------- 脱敏（纯函数） ----------

_TOKEN_PATTERNS = (
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/\-]+=*"),
    re.compile(r"(?i)\bBasic\s+[A-Za-z0-9+/]+=*"),
    re.compile(r"\bsk-[A-Za-z0-9][A-Za-z0-9_-]{7,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|github_pat)_[A-Za-z0-9_]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)
_SECRET_KEY = r"(api[_-]?key|x-api-key|access[_-]?token|token|secret|password|passwd|authorization)"
# JSON / dict 写法："api_key": "…"、{'api_key': '…'}；值里允许空格（Authorization: Basic …）
_QUOTED_SECRET_ASSIGN = re.compile(
    rf"(?i)([\"']?)\b{_SECRET_KEY}\b\1(\s*[:=]\s*)([\"'])(.*?)\4"
)
# 不带引号的 Authorization 头：值可能带自定义方案名与空格（如 Authorization: Token xxx）
_UNQUOTED_AUTH_HEADER = re.compile(r"(?i)([\"']?)\b(authorization)\b\1(\s*[:=]\s*)(?![\s\"'])([^\r\n,'\"}}]+)")
# 不带引号的写法：api_key=…、x-api-key: …、token: …
_UNQUOTED_SECRET_ASSIGN = re.compile(
    rf"(?i)([\"']?)\b{_SECRET_KEY}\b\1(\s*[:=]\s*)(?![\s\"'])([^\s,&'\"}}]+)"
)
# 相对路径或残余查询串里的 ?key=… / &token=…（不依赖完整 scheme://）
_QUERY_SECRET = re.compile(r"(?i)([?&](?:key|api[_-]?key|access[_-]?token|token|secret)=)([^&\s'\"<>]+)")
_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s'\"<>，。；、）】]+")
# 单/双引号包裹的完整单条路径（含空格、双反斜杠、正斜杠、主目录 ~、反斜杠或正斜杠 UNC）
_QUOTED_PATH = re.compile(
    r"(?i)([\"'])"
    r"("
    r"(?:[A-Z]:[\\/]+|\\{2,8}[^\\/'\"\r\n]+[\\/]+|(?<![:\w])/{2}[^/'\"\r\n]+/+|~[\\/]+|/(?:home|Users|mnt|media|tmp)/)"
    r"[^:'\"\r\n]*"
    r")"
    r"\1"
)
_PATH_SEG = r"[^\s\\/:*?\"'<>|，。；：、！？（）()\[\]{},;]+"
_WIN_PATH = re.compile(rf"(?i)(?<![\w~])[A-Z]:[\\/]+(?:{_PATH_SEG}[\\/]+)*{_PATH_SEG}")
_UNC_PATH = re.compile(rf"(?<![:\w])(?:\\{{2,8}}|/{{2}}){_PATH_SEG}(?:[\\/]+{_PATH_SEG})+")
_POSIX_PATH = re.compile(rf"(?<![\w~:/])/(?:home|Users|mnt|media|tmp)/(?:{_PATH_SEG}/)*{_PATH_SEG}")
_HOME_PATH = re.compile(rf"~[\\/]+(?:{_PATH_SEG}[\\/]+)*{_PATH_SEG}")
_CONFIG_LINE = re.compile(r"^(\s*)([A-Za-z0-9_.-]+)(\s*=\s*)(.*)$")
_RAW_API_KEY_ENV = re.compile(r"(?i)\bapi_key_env\s*=\s*[\"']([A-Za-z0-9_]+)[\"']")
_DEFAULT_KEY_ENVS = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "DEEPSEEK_API_KEY",
    "DASHSCOPE_API_KEY",
    "MOONSHOT_API_KEY",
    "ZHIPU_API_KEY",
    "ZHIPUAI_API_KEY",
)


class BundleError(RuntimeError):
    """诊断包里仍有没脱敏干净的敏感信息，拒绝生成。"""


def _redact_url(match: re.Match[str]) -> str:
    raw = match.group(0)
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    if not parts.scheme:
        return raw
    if not parts.hostname:
        return f"{parts.scheme}://***"
    return f"{parts.scheme}://{parts.hostname}"


def _file_name(path: str) -> str:
    value = path.strip().rstrip("\\/")
    if not value:
        return path
    name = re.split(r"[\\/]+", value)[-1]
    return name or value


def redact_urls(text: str) -> str:
    """接口地址只保留协议与主机名（去掉账号、端口、路径和查询参数）。"""
    return _URL.sub(_redact_url, text)


def _home_variants() -> set[str]:
    home = str(Path.home())
    return {
        home,
        home.replace("\\", "\\\\"),
        home.replace("\\", "\\\\\\\\"),
        home.replace("\\", "/"),
        os.path.expanduser("~"),
    }


def redact_home(text: str) -> str:
    """把用户主目录替换成 ~（含双反斜杠、正斜杠和 C:\\Users\\<名字> 的写法）。"""
    variants = _home_variants()
    for variant in sorted((item for item in variants if item and item != "~"), key=len, reverse=True):
        text = re.sub(re.escape(variant), "~", text, flags=re.IGNORECASE)
    text = re.sub(r"(?i)(?<![\w])[A-Z]:[\\/]+Users[\\/]+[^\\/\s\"'<>]+", "~", text)
    text = re.sub(r"(?i)(?<![\w])/(?:home|Users)/[^/\s\"'<>]+", "~", text)
    # 双反斜杠/正斜杠形式的剩余分隔符统一成 ~/，便于下一步只留文件名
    return re.sub(r"~[\\/]+", "~/", text)


def redact_paths(text: str) -> str:
    """绝对路径与主目录下子路径只保留最后一段名称（含带空格引号路径、UNC、正斜杠、双反斜杠和同行多个路径）。"""
    text = _QUOTED_PATH.sub(lambda m: f"{m.group(1)}{_file_name(m.group(2))}{m.group(1)}", text)
    text = _WIN_PATH.sub(lambda match: _file_name(match.group(0)), text)
    text = _UNC_PATH.sub(lambda match: _file_name(match.group(0)), text)
    text = _POSIX_PATH.sub(lambda match: _file_name(match.group(0)), text)
    return _HOME_PATH.sub(lambda match: _file_name(match.group(0)), text)


def _mask_assignments(text: str) -> str:
    def quoted(match: re.Match[str]) -> str:
        quote, key, sep, value_quote, _ = match.groups()
        return f"{quote}{key}{quote}{sep}{value_quote}***{value_quote}"

    def unquoted(match: re.Match[str]) -> str:
        quote, key, sep, _ = match.groups()
        return f"{quote}{key}{quote}{sep}***"

    text = _QUOTED_SECRET_ASSIGN.sub(quoted, text)
    text = _UNQUOTED_AUTH_HEADER.sub(unquoted, text)
    text = _UNQUOTED_SECRET_ASSIGN.sub(unquoted, text)
    return _QUERY_SECRET.sub(r"\1***", text)


def redact_text(text: str, *, secrets: Iterable[str] = (), mask_assignments: bool = True,
                reduce_paths: bool = True) -> str:
    """按顺序脱敏密钥、接口地址、主目录和绝对路径；是纯函数，不改动传入的字符串。"""
    for secret in sorted((value for value in secrets if value and len(value) >= 4), key=len, reverse=True):
        text = text.replace(secret, "***")
    for pattern in _TOKEN_PATTERNS:
        text = pattern.sub("***", text)
    if mask_assignments:
        text = _mask_assignments(text)
    text = redact_urls(text)
    text = redact_home(text)
    return redact_paths(text) if reduce_paths else text


def _sensitive_usernames() -> set[str]:
    """当前用户名：USERNAME 环境变量和主目录最后一段（去重，太短的忽略）。"""
    names = {os.environ.get("USERNAME", "").strip(), Path.home().name.strip()}
    return {name for name in names if len(name) >= 2}


def _sensitive_homes() -> set[str]:
    return {item for item in _home_variants() if item and item != "~"}


def scrub_residual(text: str, *, secrets: Iterable[str] = (), usernames: Iterable[str] = (),
                   reduce_paths: bool = True) -> str:
    """兜底扫描用：再跑一遍脱敏，并把用户名按字面替换（大小写不敏感）。"""
    text = redact_text(text, secrets=secrets, reduce_paths=reduce_paths)
    for name in sorted((value for value in usernames if value and len(value) >= 2), key=len, reverse=True):
        text = re.sub(re.escape(name), "***", text, flags=re.IGNORECASE)
    return text


def residual_sensitive(text: str, *, secrets: Iterable[str], usernames: Iterable[str],
                       homes: Iterable[str]) -> list[str]:
    """返回仍残留在 text 里的敏感标记（用于生成诊断包前的最后一道检查）。"""
    lowered = text.casefold()
    found: list[str] = []
    for name in usernames:
        if name and len(name) >= 2 and name.casefold() in lowered:
            found.append(f"用户名 {name}")
    for home in homes:
        if home and home.casefold() in lowered:
            found.append("用户主目录")
    for secret in secrets:
        if secret and len(secret) >= 4 and secret in text:
            found.append("密钥值")
    return sorted(set(found))


_SECRET_ENV_NAME = re.compile(r"(?i)(?:^|_)(?:api[_-]?key|key|access[_-]?token|token|secret|password|passwd|ak|sk)$")


def _env_mapping_secrets(mapping) -> set[str]:
    from . import credentials

    found: set[str] = set()
    for key, value in mapping.items():
        if not key or not _SECRET_ENV_NAME.search(key):
            continue
        if value and len(str(value).strip()) >= 6:
            found.add(str(value).strip())
        stored_val = credentials.stored(key)
        if stored_val and len(stored_val.strip()) >= 6:
            found.add(stored_val.strip())
    return found


def _known_secrets(cfg: AppConfig | None, config_path: Path | None = None) -> set[str]:
    """从凭据管理器、进程环境和 .env 收集各档案与密钥项的实际值（只在内存中比对，不写入文件）。"""
    from . import credentials

    values: set[str] = _env_mapping_secrets(os.environ)
    env_names: set[str] = set(_DEFAULT_KEY_ENVS)
    if cfg is not None:
        for profile in cfg.models.values():
            if not profile.api_key_env:
                continue
            env_names.add(profile.api_key_env)
            try:
                value = profile.api_key()
            except Exception:  # noqa: BLE001 —— 凭据管理器不可用时按没有处理
                value = None
            if value:
                values.add(value)
    source_path = config_path or (cfg.source if cfg is not None else None)
    if source_path is not None and source_path.is_file():
        try:
            raw_conf = source_path.read_text(encoding="utf-8", errors="replace")
            env_names.update(_RAW_API_KEY_ENV.findall(raw_conf))
        except OSError:
            pass
    for env_name in env_names:
        from_store = credentials.stored(env_name)
        if from_store:
            values.add(from_store)
        from_env = os.environ.get(env_name, "").strip()
        if from_env:
            values.add(from_env)
    root_dir = cfg.root if cfg is not None else (source_path.parent if source_path is not None else None)
    env_path = root_dir / ".env" if root_dir is not None else None
    if env_path is not None and env_path.is_file():
        try:
            for key, value in dotenv_values(env_path).items():
                if value and (key in env_names or re.search(r"(?i)(key|token|secret|password|ak|sk)", key)):
                    values.add(str(value))
        except (OSError, UnicodeDecodeError):
            pass
    if cfg is not None:
        import json

        broker_path = apphome.harness_cache_root(cfg.data_dir) / "broker.json"
        if broker_path.is_file():
            try:
                token = str((json.loads(broker_path.read_text(encoding="utf-8")) or {}).get("token") or "").strip()
                if len(token) >= 4:
                    values.add(token)
            except (OSError, ValueError, AttributeError):
                pass
    return values


def redact_config_text(text: str, cfg: AppConfig | None, *, config_path: Path | None = None) -> str:
    """脱敏 config.toml：密钥类键替换为 ***、接口地址只留协议与主机、绝对路径只保留最后一段名称。"""
    secrets = _known_secrets(cfg, config_path)
    lines: list[str] = []
    for line in text.splitlines():
        match = _CONFIG_LINE.match(line)
        if match:
            indent, key, equals, value = match.groups()
            lowered = key.casefold()
            if lowered == "base_url":
                value = redact_urls(value)
            elif lowered in SECRET_KEYS:
                value = '"***"'
            elif lowered in PATH_KEYS:
                value = _redact_config_path(value)
            line = f"{indent}{key}{equals}{value}"
        lines.append(line)
    return redact_text("\n".join(lines), secrets=secrets, reduce_paths=True) + "\n"


def env_key_names(cfg: AppConfig | None, config_path: Path | None = None) -> list[str]:
    """.env 里出现的键名（只返回名字，不返回值）。"""
    root_dir = cfg.root if cfg is not None else (config_path.parent if config_path is not None else None)
    if root_dir is None:
        return []
    path = root_dir / ".env"
    if not path.is_file():
        return []
    try:
        return sorted(dotenv_values(path).keys())
    except (OSError, UnicodeDecodeError):
        return []


def tail_text(path: Path, *, lines: int, max_chars: int = MAX_TAIL_CHARS) -> str:
    """取文本文件末尾若干行；文件不存在时返回空串。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    tail = "\n".join(text.splitlines()[-lines:])
    return tail[-max_chars:]


def job_log_tails(data_dir: Path, *, count: int = JOB_LOG_COUNT) -> list[tuple[str, str]]:
    """最近几个后台任务日志的末尾；日志目录里只保留失败任务的日志。"""
    folder = data_dir / "work" / "jobs"
    if not folder.is_dir():
        return []
    files = sorted((path for path in folder.glob("*.log") if path.is_file()),
                   key=lambda path: path.stat().st_mtime, reverse=True)
    return [(path.name, tail_text(path, lines=JOB_LOG_TAIL_LINES)) for path in files[:count]]


def desktop_log_path() -> Path:
    return apphome.settings_file().with_name("desktop.log")


def _harness_cli_versions(cfg: AppConfig | None) -> list[str]:
    """收集本机 Harness CLI 版本信息（只显示工具名、文件名与 --version 输出，绝不含完整路径或令牌）。"""
    from .llm.harness.discovery import (
        get_harness_spec,
        probe_harness_version,
        resolve_harness_command,
        supported_harnesses,
    )

    entries: list[tuple[str, str, str]] = []
    seen: set[tuple[str, Path]] = set()
    for kind in supported_harnesses():
        spec = get_harness_spec(kind)
        resolved = resolve_harness_command(kind)
        if spec is None or resolved is None:
            continue
        seen.add((kind, resolved.executable))
        ver = probe_harness_version(resolved)
        entries.append((spec.display_name, resolved.filename, ver))
    if cfg is not None:
        for name, channel in cfg.harnesses.items():
            resolved = channel.harness_resolved()
            if resolved is None or (channel.harness_kind, resolved.executable) in seen:
                continue
            seen.add((channel.harness_kind, resolved.executable))
            spec = get_harness_spec(channel.harness_kind)
            label = spec.display_name if spec else (channel.harness_kind or channel.name)
            entries.append((label, resolved.filename, probe_harness_version(resolved)))
    if not entries:
        return []
    lines = ["本机 Harness CLI："]
    for label, filename, ver in entries:
        safe_ver = redact_text(ver, reduce_paths=True) if ver else "未能获取版本号"
        lines.append(f"- {label}（{filename}）：{safe_ver}")
    return lines


def system_info(cfg: AppConfig | None = None) -> str:
    return "\n".join([
        f"版本：{__version__}",
        f"运行方式：{'源码运行' if running_from_source() else '安装版'}",
        f"Python：{platform.python_version()}",
        f"平台：{platform.platform()}",
        f"架构：{platform.machine()}",
        *_harness_cli_versions(cfg),
    ]) + "\n"


def database_summary(cfg: AppConfig | None) -> str:
    """数据库 schema 版本与各表行数（不含任何正文）。"""
    if cfg is None:
        return "配置文件读不到，无法统计数据库。\n"
    db_path = cfg.data_dir / "lecture.db"
    if not db_path.is_file():
        return "还没有书库数据库。\n"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA query_only = ON")
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        tables = [str(row[0]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )]
        lines = [f"schema 版本：{version}（当前程序 {SCHEMA_VERSION}）", "各表行数："]
        for table in tables:
            quoted = '"' + table.replace('"', '""') + '"'
            count = int(conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0])
            lines.append(f"- {table}: {count}")
    except (sqlite3.Error, TypeError) as exc:
        return f"读取数据库统计失败：{exc}\n"
    finally:
        if conn is not None:
            conn.close()
    return "\n".join(lines) + "\n"


def _redact_config_path(value: str) -> str:
    """config.toml 里的路径：绝对路径（含主目录下的课程/书库目录）只保留最后一段名称，相对路径保持原样。"""
    return redact_paths(redact_home(value))


def _bundle_text(text: str, cfg: AppConfig | None, *, config_path: Path | None = None,
                 secrets: set[str] | None = None, reduce_paths: bool = True) -> str:
    """诊断包每个文本文件写盘前的兜底扫描：再脱敏一次，仍有残留就拒绝生成。"""
    resolved_secrets = secrets if secrets is not None else _known_secrets(cfg, config_path)
    usernames = _sensitive_usernames()
    cleaned = scrub_residual(text, secrets=resolved_secrets, usernames=usernames, reduce_paths=reduce_paths)
    residual = residual_sensitive(cleaned, secrets=resolved_secrets, usernames=usernames, homes=_sensitive_homes())
    if residual:
        raise BundleError(
            "诊断包中仍检测到敏感信息（" + "、".join(residual) + "），已停止生成；"
            "请先检查任务日志和 desktop.log，删除敏感内容后再试"
        )
    return cleaned


def _write_bundle(report: DoctorReport, fileobj: io.BufferedIOBase, *, now: datetime | None = None) -> None:
    cfg = report.cfg
    config_path = report.config_path
    secrets = _known_secrets(cfg, config_path) | set(report.extra_secrets)
    stamp = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    with zipfile.ZipFile(fileobj, "w", zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("doctor.txt", _bundle_text(format_report(report), cfg, config_path=config_path, secrets=secrets))
        config_text = ""
        if config_path is not None and config_path.is_file():
            try:
                config_text = config_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                config_text = f"# 读取 config.toml 失败：{exc}\n"
        if config_text:
            config_text = redact_config_text(config_text, cfg, config_path=config_path)
        else:
            config_text = "# 没有找到 config.toml\n"
        bundle.writestr("config.redacted.toml", _bundle_text(config_text, cfg, config_path=config_path, secrets=secrets))
        keys = env_key_names(cfg, config_path)
        bundle.writestr(
            "env.keys.txt",
            _bundle_text("".join(f"{name}\n" for name in keys) or "（.env 里没有键）\n",
                         cfg, config_path=config_path, secrets=secrets),
        )
        if cfg is not None:
            for name, text in job_log_tails(cfg.data_dir):
                bundle.writestr(f"logs/{name}", _bundle_text(text, cfg, config_path=config_path, secrets=secrets))
        desktop = tail_text(desktop_log_path(), lines=DESKTOP_LOG_TAIL_LINES)
        bundle.writestr(
            "desktop.log.tail.txt",
            _bundle_text(desktop or "（没有 desktop.log）\n", cfg, config_path=config_path, secrets=secrets),
        )
        bundle.writestr("system.txt", _bundle_text(system_info(cfg), cfg, config_path=config_path, secrets=secrets))
        bundle.writestr(
            "database.txt", _bundle_text(database_summary(cfg), cfg, config_path=config_path, secrets=secrets)
        )
        bundle.writestr("README.txt", _bundle_text(
            BUNDLE_README + f"\n生成时间：{stamp}\n项目地址：{community.REPOSITORY_URL}\n",
            cfg, config_path=config_path, secrets=secrets,
        ))


def bundle_bytes(report: DoctorReport, *, now: datetime | None = None) -> bytes:
    buffer = io.BytesIO()
    _write_bundle(report, buffer, now=now)  # type: ignore[arg-type]
    return buffer.getvalue()


def write_bundle(report: DoctorReport, target: Path, *, now: datetime | None = None) -> Path:
    """把诊断包写到 target（先写临时文件再原子改名）；父目录不存在时自动创建。"""
    target = Path(target)
    if target.suffix.lower() != ".zip":
        target = target.with_suffix(target.suffix + ".zip") if target.suffix else target.with_suffix(".zip")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".doctor-", suffix=".zip", dir=target.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as file:
            _write_bundle(report, file, now=now)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    return target
