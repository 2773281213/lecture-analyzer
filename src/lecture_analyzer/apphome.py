"""书库文件夹的位置（桌面程序和安装版的命令行用）。

书库文件夹里放 config.toml、.env 和 data/；选定的位置记在 %APPDATA%\\LectureAnalyzer\\settings.json。
开发环境照旧：命令行先按 --config、LEC_CONFIG、当前目录的 config.toml 查找，找不到才用这里记下的书库。
"""

from __future__ import annotations

import hashlib
import json
import os
from importlib import resources
from pathlib import Path
from typing import Any

import tomlkit

APP_NAME = "LectureAnalyzer"
CONFIG_NAME = "config.toml"
ENV_HEADER = "# 接口地址和型号（由「课程书架」的设置页维护）；密钥保存在 Windows 凭据管理器，不写在这里\n"

# 实时同步文件夹里的 SQLite WAL 可能被同步进程锁住或异步覆盖，导致数据库损坏。这里只做温和提醒，不阻止使用。
SYNC_ENV_NAMES = ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")
_SYNC_FOLDER_MARKERS = (
    ("onedrive", "OneDrive"),
    ("dropbox", "Dropbox"),
    ("icloud drive", "iCloud Drive"),
    ("iclouddrive", "iCloud Drive"),
    ("icloud", "iCloud Drive"),
    ("nutstore", "坚果云"),
    ("坚果云", "坚果云"),
    ("baidunetdisk", "百度网盘"),
    ("百度网盘", "百度网盘"),
    ("google drive", "Google Drive"),
    ("googledrive", "Google Drive"),
    ("synology drive", "Synology Drive"),
    ("synologydrive", "Synology Drive"),
    ("aliyundrive", "阿里云盘"),
    ("阿里云盘", "阿里云盘"),
    ("quark", "夸克网盘"),
    ("夸克网盘", "夸克网盘"),
    ("weiyun", "腾讯微云"),
    ("微云", "腾讯微云"),
    ("wps云盘", "WPS 云盘"),
)


def _normalized_path(path: Path) -> str:
    try:
        resolved = path.expanduser().resolve(strict=False)
    except OSError:
        resolved = path.expanduser().absolute()
    return os.path.normcase(os.path.normpath(str(resolved)))


def _under(path: str, root: str) -> bool:
    """规范化后的 path 是否等于 root 或位于其下（Windows 下大小写不敏感）。"""
    root = root.rstrip("\\/")
    return path == root or path.startswith(root + os.sep)


def _sync_marker(part: str) -> str | None:
    """目录名是否符合常见同步盘名称；只认完整名称或「OneDrive - 公司」这类后缀明确的写法。"""
    name = part.strip().casefold()
    for marker, label in _SYNC_FOLDER_MARKERS:
        if name == marker:
            return label
        for sep in (" - ", " (", "（"):
            if name.startswith(marker + sep):
                return label
    return None


def detect_sync_folder(path: Path) -> str | None:
    """判断书库是否位于云同步文件夹；是则返回服务名（如 OneDrive），否则返回 None。

    依据：OneDrive 环境变量（含个人版/商业版）指向的根目录，以及路径中常见的同步盘目录名。
    只用于提醒，不影响建库或打开书库。
    """
    target = _normalized_path(path)
    for name in SYNC_ENV_NAMES:
        value = os.environ.get(name, "").strip()
        if not value:
            continue
        root = Path(value)
        root_norm = _normalized_path(root)
        # 环境变量误设成盘符根目录时不要把所有路径都判成同步目录
        if Path(root_norm).parent != Path(root_norm) and _under(target, root_norm):
            return "OneDrive"

    for part in Path(target).parts:
        label = _sync_marker(part)
        if label:
            return label
    return None


def sync_warning(path: Path) -> str:
    """书库在同步文件夹时的温和提醒；不在时返回空串。"""
    service = detect_sync_folder(path)
    if not service:
        return ""
    return (
        f"书库位于 {service} 同步文件夹中。SQLite 的 WAL 文件在实时同步时可能被锁住或异步覆盖，"
        "有损坏数据库的风险；建议把书库换到不做同步的本地文件夹（如 D:\\课程书架），或暂停同步。"
    )


def harness_cache_root(data_dir: Path) -> Path:
    """本机 Harness 的缓存根目录：进程池状态（broker.json）、会话映射（sessions/）、课程工作区（workspaces/）。

    放在书库之外的本机缓存目录（Windows：%LOCALAPPDATA%\\LectureAnalyzer\\harness\\<书库 data 目录短哈希>；
    POSIX：$XDG_CACHE_HOME 或 ~/.cache/lecture-analyzer/harness/<哈希>），避免在云同步盘里反复写派生文件。
    哈希用规范化后的 data 目录路径，保证同一个书库在桌面端 / `lec serve` / `lec run` 里共享同一份 Broker 状态。
    """
    normalized = _normalized_path(data_dir)
    digest = hashlib.sha1(normalized.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / APP_NAME / "harness" / digest
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "lecture-analyzer" / "harness" / digest


def settings_file() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home())
    return Path(base) / APP_NAME / "settings.json"


def read_settings() -> dict[str, Any]:
    try:
        data = json.loads(settings_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_settings(data: dict[str, Any]) -> None:
    path = settings_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def is_library_folder(path: Path) -> bool:
    return (path / CONFIG_NAME).is_file()


def saved_home() -> Path | None:
    """记下的书库文件夹；没有记录或文件夹已不存在时返回 None。"""
    value = read_settings().get("home")
    path = Path(value) if isinstance(value, str) and value else None
    return path if path is not None and is_library_folder(path) else None


def default_home() -> Path:
    return Path.home() / "Documents" / "课程书架"


def remember_home(path: Path) -> Path:
    path = path.resolve()
    write_settings({**read_settings(), "home": str(path)})
    return path


def create_home(path: Path) -> Path:
    """新建书库文件夹：示例配置（本地模型下载到书库里的 models）、.env、data/。已有的文件不覆盖。返回配置文件。"""
    path.mkdir(parents=True, exist_ok=True)
    config = path / CONFIG_NAME
    if not config.exists():
        document = tomlkit.parse(example_config_text())
        document["asr"]["model_dir"] = "models"  # type: ignore[index]
        config.write_text(tomlkit.dumps(document), encoding="utf-8")
    env = path / ".env"
    if not env.exists():
        env.write_text(ENV_HEADER, encoding="utf-8")
    (path / "data").mkdir(exist_ok=True)
    return config


def example_config_text() -> str:
    """示例配置：安装版从包里读（打包时放进 wheel），开发环境从仓库根目录读。"""
    packaged = resources.files("lecture_analyzer").joinpath("config.example.toml")
    if packaged.is_file():
        return packaged.read_text(encoding="utf-8")
    return (Path(__file__).resolve().parents[2] / "config.example.toml").read_text(encoding="utf-8")
