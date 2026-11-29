"""书库数据库（SQLite）的在线热备与恢复。

书库使用 WAL 模式：直接复制 lecture.db 会漏掉尚未 checkpoint 的 -wal 文件内容，得到陈旧或不一致的副本。
这里统一用标准库的 sqlite3.Connection.backup()（在线备份 API），它按事务页复制，WAL 里尚未落盘的数据也会
一并写进备份文件；备份先写到同目录的临时文件，再用 os.replace 原子改名，不会留下半截文件。

- 备份放在 <书库数据目录>/backups/，文件名带时间戳；只滚动保留最近 KEEP_BACKUPS 份普通备份；
- 书架启动时（desktop / lec serve 都走 create_app）如果距上次备份超过 BACKUP_INTERVAL_HOURS 就备份一次，
  失败只记日志，不影响启动；
- 恢复前必须没有正在运行的书架或后台任务（由调用方用执行器锁检查），并先把当前数据库另存一份。
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

LOGGER = logging.getLogger(__name__)

BACKUP_DIRNAME = "backups"
KEEP_BACKUPS = 7  # 普通备份滚动保留的份数
BACKUP_INTERVAL_HOURS = 24  # 启动时距上次备份超过这么久就再备一次
BACKUP_PREFIX = "lecture"
RESTORE_PREFIX = "pre-restore"  # 恢复前另存的当前库；不参与滚动删除
DB_SUFFIX = ".db"
_STAMP_FORMAT = "%Y%m%d-%H%M%S"
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.db$")


class BackupError(RuntimeError):
    """备份或恢复失败；消息是给使用者看的说明。"""


@dataclass(frozen=True)
class BackupInfo:
    name: str
    path: Path
    created_at: datetime
    size: int
    raw: bool = False  # 当前库损坏/丢失时原样复制的副本（可能带 -wal/-shm，不能保证自洽）

    @property
    def created_text(self) -> str:
        return self.created_at.strftime("%Y-%m-%d %H:%M:%S")

    @property
    def size_text(self) -> str:
        return human_size(self.size)


def human_size(size: int) -> str:
    value = float(max(size, 0))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def backup_dir(data_dir: Path) -> Path:
    return data_dir / BACKUP_DIRNAME


def _name_time(name: str) -> datetime | None:
    """从文件名解析备份时间；不是本模块生成的名字时返回 None。"""
    match = re.match(rf"^(?:{BACKUP_PREFIX}|{RESTORE_PREFIX})-(\d{{8}}-\d{{6}})(?:-(?:\d+|raw))?\.db$", name)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), _STAMP_FORMAT)
    except ValueError:
        return None


def list_backups(data_dir: Path) -> list[BackupInfo]:
    """备份目录里的备份，最新在前；无法解析时间的 .db 文件（例如用户自己拷进来的）按修改时间排在后面。"""
    folder = backup_dir(data_dir)
    if not folder.is_dir():
        return []
    items: list[BackupInfo] = []
    for path in folder.iterdir():
        if not path.is_file() or path.suffix.lower() != DB_SUFFIX:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        created = _name_time(path.name)
        if created is None:
            created = datetime.fromtimestamp(stat.st_mtime)
        items.append(BackupInfo(path.name, path, created, stat.st_size))
    items.sort(key=lambda item: (item.created_at, item.name), reverse=True)
    return items


def _is_normal_backup(name: str) -> bool:
    """只把本模块生成的 lecture-YYYYmmdd-HHMMSS[-N].db 当作普通滚动备份，不动用户自己拷进来的副本。"""
    return name.startswith(BACKUP_PREFIX + "-") and _name_time(name) is not None


def last_backup(data_dir: Path) -> BackupInfo | None:
    """最近一次普通备份（不含恢复前另存的副本和用户手工副本）。"""
    return next((item for item in list_backups(data_dir) if _is_normal_backup(item.name)), None)


def due_for_backup(data_dir: Path, *, now: datetime | None = None, interval_hours: int = BACKUP_INTERVAL_HOURS) -> bool:
    latest = last_backup(data_dir)
    if latest is None:
        return True
    now = now or datetime.now()
    if latest.created_at > now + timedelta(hours=1):
        # 文件名时间在未来：多半是系统时钟回拨。不能因此永远不再备份。
        return True
    return now - latest.created_at >= timedelta(hours=interval_hours)


def _unique_path(folder: Path, name: str) -> Path:
    """同一秒内连续备份时在文件名后加 -1、-2……，避免覆盖。"""
    target = folder / name
    if not target.exists():
        return target
    stem = name[: -len(DB_SUFFIX)]
    index = 1
    while True:
        candidate = folder / f"{stem}-{index}{DB_SUFFIX}"
        if not candidate.exists():
            return candidate
        index += 1


def _check_database(path: Path) -> str:
    """对一个数据库做 quick_check，返回 "ok" 或错误说明。"""
    if not path.is_file():
        raise BackupError(f"找不到数据库文件：{path.name}")
    conn: sqlite3.Connection | None = None
    try:
        # 不用 file: URI：UNC 路径（\\server\share\...）会被 SQLite 当成非法 authority。
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA query_only = ON")
        rows = [str(row[0]) for row in conn.execute("PRAGMA quick_check").fetchall()]
    except sqlite3.Error as exc:
        raise BackupError(f"数据库无法读取：{path.name}（{exc}）") from exc
    finally:
        if conn is not None:
            conn.close()
    return "ok" if rows == ["ok"] else "；".join(rows)


def _copy_database(source_path: Path, target_path: Path) -> None:
    """用 SQLite 在线备份 API 复制数据库：WAL 中尚未 checkpoint 的数据也会包含在内。

    备份文件统一改成单文件（journal_mode=DELETE），避免留下同样需要一起拷贝的 -wal/-shm。
    """
    try:
        source = sqlite3.connect(source_path)
    except sqlite3.Error as exc:
        raise BackupError(f"打不开要备份的数据库：{source_path}（{exc}）") from exc
    try:
        dest = sqlite3.connect(target_path)
        try:
            with dest:
                source.backup(dest)
            dest.execute("PRAGMA journal_mode = DELETE")
        finally:
            dest.close()
    except sqlite3.Error as exc:
        raise BackupError(f"备份数据库失败：{exc}") from exc
    finally:
        source.close()


def _create_backup(
    db_path: Path,
    data_dir: Path,
    *,
    now: datetime | None = None,
    prefix: str = BACKUP_PREFIX,
    keep: int = KEEP_BACKUPS,
) -> BackupInfo:
    """在线备份书库数据库的实现；OSError 由 create_backup 统一包装。"""
    if not db_path.is_file():
        raise BackupError(f"找不到书库数据库：{db_path}")
    folder = backup_dir(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime(_STAMP_FORMAT)
    target = _unique_path(folder, f"{prefix}-{stamp}{DB_SUFFIX}")
    fd, temp_name = tempfile.mkstemp(prefix=".backup-", suffix=".tmp", dir=folder)
    os.close(fd)
    temp = Path(temp_name)
    try:
        _copy_database(db_path, temp)
        check = _check_database(temp)
        if check != "ok":
            raise BackupError(f"备份文件自检失败：{check}")
        os.replace(temp, target)
    finally:
        with suppress(OSError):
            temp.unlink(missing_ok=True)
    if prefix == BACKUP_PREFIX:
        prune_backups(data_dir, keep=keep, protect=target)
    stat = target.stat()
    return BackupInfo(target.name, target, datetime.strptime(stamp, _STAMP_FORMAT), stat.st_size)


def create_backup(
    db_path: Path,
    data_dir: Path,
    *,
    now: datetime | None = None,
    prefix: str = BACKUP_PREFIX,
    keep: int = KEEP_BACKUPS,
) -> BackupInfo:
    """在线备份书库数据库，返回备份信息；失败时抛 BackupError，不会留下临时文件。"""
    try:
        return _create_backup(db_path, data_dir, now=now, prefix=prefix, keep=keep)
    except BackupError:
        raise
    except OSError as exc:
        raise BackupError(f"备份失败：{exc}") from exc


def prune_backups(data_dir: Path, *, keep: int = KEEP_BACKUPS, protect: Path | None = None) -> list[str]:
    """只保留最近 keep 份普通备份（pre-restore 副本、用户手工副本和本次刚生成的不动），返回删掉的文件名。"""
    if keep < 1:
        return []
    normal = [item for item in list_backups(data_dir) if _is_normal_backup(item.name)]
    deletable = [item for item in normal if protect is None or item.path != protect]
    excess = len(normal) - keep
    removed: list[str] = []
    for item in reversed(deletable):  # 从最旧的开始删，刚生成的 protect 不在列表里
        if excess <= 0:
            break
        try:
            item.path.unlink()
        except OSError as exc:  # 删不掉就留着，不影响使用
            LOGGER.warning("旧的数据库备份删不掉：%s（%s）", item.path, exc)
            continue
        removed.append(item.name)
        excess -= 1
    return removed


def startup_backup(db_path: Path, data_dir: Path, *, now: datetime | None = None) -> BackupInfo | None:
    """书架启动时按间隔自动备份；距上次不足 BACKUP_INTERVAL_HOURS 或数据库还不存在时返回 None。"""
    if not db_path.is_file() or not due_for_backup(data_dir, now=now):
        return None
    return create_backup(db_path, data_dir, now=now)


def startup_backup_quietly(db_path: Path, data_dir: Path, *, now: datetime | None = None) -> BackupInfo | None:
    """自动备份的入口：任何失败都只写日志，绝不影响书架启动。"""
    try:
        return startup_backup(db_path, data_dir, now=now)
    except Exception as exc:  # noqa: BLE001 —— 备份是附加保障，坏掉也不能拦住启动
        LOGGER.warning("自动备份书库失败，本次照常启动：%s", exc, exc_info=True)
        return None


def find_backup(data_dir: Path, name: str) -> BackupInfo:
    """按名称（不含路径）找备份；只接受备份目录里的 .db 文件。"""
    clean = str(name).strip()
    if not _SAFE_NAME.match(clean):
        raise BackupError("备份名称不合法：请填写 `lec backup list` 里显示的文件名")
    path = backup_dir(data_dir) / clean
    if not path.is_file():
        raise BackupError(f"找不到备份：{clean}")
    try:
        stat = path.stat()
    except OSError as exc:
        raise BackupError(f"读取备份失败：{exc}") from exc
    created = _name_time(clean) or datetime.fromtimestamp(stat.st_mtime)
    return BackupInfo(clean, path, created, stat.st_size)


def archive_current(db_path: Path, data_dir: Path, *, now: datetime | None = None) -> BackupInfo:
    """恢复前把当前数据库另存一份（pre-restore-…），不参与滚动删除。"""
    return create_backup(db_path, data_dir, now=now, prefix=RESTORE_PREFIX)


def _raw_copy_current(db_path: Path, data_dir: Path, *, now: datetime | None = None) -> BackupInfo:
    """在线备份失败时的兜底：原样复制 db、-wal、-shm 三个文件（不保证自洽，只求留一份原件）。"""
    folder = backup_dir(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime(_STAMP_FORMAT)
    target = _unique_path(folder, f"{RESTORE_PREFIX}-{stamp}-raw{DB_SUFFIX}")
    shutil.copy2(db_path, target)
    for suffix in ("-wal", "-shm"):
        source = Path(str(db_path) + suffix)
        if source.is_file():
            shutil.copy2(source, Path(str(target) + suffix))
    stat = target.stat()
    return BackupInfo(target.name, target, datetime.strptime(stamp, _STAMP_FORMAT), stat.st_size, raw=True)


@dataclass(frozen=True)
class RestoreResult:
    backup: BackupInfo
    saved: BackupInfo | None  # 恢复前另存的当前库；当前库不存在时为 None
    note: str = ""

    # 兼容旧调用：之前 restore_backup 直接返回“恢复前另存的当前库”
    @property
    def name(self) -> str:
        item = self.saved or self.backup
        return item.name

    @property
    def path(self) -> Path:
        item = self.saved or self.backup
        return item.path

    @property
    def created_text(self) -> str:
        item = self.saved or self.backup
        return item.created_text

    @property
    def size_text(self) -> str:
        item = self.saved or self.backup
        return item.size_text

    @property
    def raw(self) -> bool:
        item = self.saved or self.backup
        return item.raw


def _archive_current_best_effort(
    db_path: Path, data_dir: Path, *, now: datetime | None = None
) -> tuple[BackupInfo | None, str]:
    """尽力另存当前库：先在线备份；失败再原样复制三个文件；都失败也不阻断恢复，只返回说明。"""
    if not db_path.is_file():
        return None, "当前数据库不存在，没有另存"
    try:
        return archive_current(db_path, data_dir, now=now), ""
    except (BackupError, OSError) as exc:
        try:
            return _raw_copy_current(db_path, data_dir, now=now), f"当前库在线备份失败（{exc}），已原样复制数据库文件"
        except OSError as raw_exc:
            return None, f"当前库另存失败（{exc}；原样复制也失败：{raw_exc}）"


def restore_backup(backup: BackupInfo, db_path: Path, data_dir: Path, *, now: datetime | None = None) -> RestoreResult:
    """用备份覆盖当前数据库。

    备份先经过 quick_check；当前库损坏或丢失也可以恢复。覆盖时先用备份 API 把备份写到同目录的临时文件，
    quick_check 通过后再删除旧库及 -wal/-shm、原子替换，避免把可能已损坏的当前库再打开一遍。
    调用方必须先确认没有正在运行的书架或后台任务（见 cli_backup.restore 的执行器锁检查）。
    """
    try:
        check = _check_database(backup.path)
    except BackupError as exc:
        raise BackupError(f"备份文件有问题，不能恢复：{exc}") from exc
    if check != "ok":
        raise BackupError(f"备份文件有问题，不能恢复：{check}")
    saved, note = _archive_current_best_effort(db_path, data_dir, now=now)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".restore-", suffix=".db", dir=db_path.parent)
    os.close(fd)
    temp = Path(temp_name)
    try:
        try:
            _copy_database(backup.path, temp)
            restored_check = _check_database(temp)
        except BackupError as exc:
            raise BackupError(f"备份文件复制后自检失败（备份文件可能损坏）：{exc}") from exc
        if restored_check != "ok":
            raise BackupError(f"备份文件复制后自检失败（备份文件可能损坏）：{restored_check}")
        try:
            os.replace(temp, db_path)
            for suffix in ("-wal", "-shm"):
                Path(str(db_path) + suffix).unlink(missing_ok=True)
        except OSError as exc:
            raise BackupError(
                f"当前数据库被占用，无法替换：{exc}；请确认书架和一切读取书库的程序都已关闭"
                + (f"。恢复前的数据库已另存为 {saved.name}" if saved else "")
            ) from exc
    finally:
        with suppress(OSError):
            temp.unlink(missing_ok=True)
    return RestoreResult(backup, saved, note)
