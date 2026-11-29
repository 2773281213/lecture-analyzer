"""`lec backup`：查看、立即备份和恢复书库数据库（备份逻辑见 backup.py）。"""

from __future__ import annotations

import sqlite3
from typing import Annotated

import typer
from rich.markup import escape
from rich.table import Table

from . import backup
from .cli_common import ConfigOption, console, friendly_errors, load_cfg
from .config import AppConfig
from .job_runner import RunnerLock, log_path

backup_app = typer.Typer(help="备份与恢复书库数据库", no_args_is_help=True)


def _db_path(cfg: AppConfig):
    return cfg.data_dir / "lecture.db"


@backup_app.command("list")
def list_backups(config: ConfigOption = None) -> None:
    """列出备份（最新在前）。"""
    cfg = load_cfg(config)
    items = backup.list_backups(cfg.data_dir)
    if not items:
        console.print(f"还没有备份。运行 `lec backup now` 立即备份，或下次打开书架时自动备份。"
                      f"（备份目录：{escape(str(backup.backup_dir(cfg.data_dir)))}）")
        return
    table = Table(title=f"数据库备份（{backup.backup_dir(cfg.data_dir)}）")
    for column in ("名称", "时间", "大小", "说明"):
        table.add_column(column)
    for item in items:
        note = "恢复前另存" if item.name.startswith(backup.RESTORE_PREFIX + "-") else ""
        table.add_row(escape(item.name), item.created_text, item.size_text, note)
    console.print(table)
    console.print(f"最近一次备份：{items[0].created_text}；普通备份保留最近 {backup.KEEP_BACKUPS} 份。"
                  f"恢复用 `lec backup restore <名称>`（恢复前请关闭书架）。")


@backup_app.command("now")
def backup_now(config: ConfigOption = None) -> None:
    """立即做一次在线备份（不影响正在使用的书架）。"""
    cfg = load_cfg(config)
    with friendly_errors():
        info = backup.create_backup(_db_path(cfg), cfg.data_dir)
    console.print(f"[green]已备份[/green]：{escape(info.name)}（{info.size_text}），"
                  f"保存在 {escape(str(info.path.parent))}")


@backup_app.command("restore")
def restore(
    name: Annotated[str, typer.Argument(help="备份文件名，见 `lec backup list`")],
    yes: Annotated[bool, typer.Option("--yes", "-y", help="不再确认")] = False,
    config: ConfigOption = None,
) -> None:
    """用备份覆盖当前书库数据库：要求书架和后台任务都已停止，并会先把当前数据库另存一份。"""
    cfg = load_cfg(config)
    with friendly_errors():
        info = backup.find_backup(cfg.data_dir, name)
        # 交互确认放在拿锁之前：确认期间不要让书架误以为执行器还在，也不要持锁等用户输入。
        if not yes and not typer.confirm(
            f"用备份 {info.name}（{info.created_text}）覆盖当前书库？当前数据库会尽力另存一份，"
            "但当前库在备份之后新增的课程、笔记和问答不会出现在恢复结果里"
        ):
            raise typer.Exit(1)
        # 确认后立刻拿执行器锁并复查任务，中间不再等待输入。
        lock = RunnerLock(log_path(cfg.data_dir, 0).with_name("runner.lock"))
        if not lock.acquire():
            console.print("[red]书架或后台任务正在运行：请先关闭书架，等后台任务停止后再恢复[/red]")
            raise typer.Exit(1)
        try:
            running = _unfinished_jobs(cfg)
            if running:
                console.print(f"[red]{escape(running)}[/red]")
                raise typer.Exit(1)
            saved = backup.restore_backup(info, _db_path(cfg), cfg.data_dir)
        finally:
            lock.release()
    console.print(f"[green]已恢复[/green]：{escape(info.name)}")
    if saved.saved is not None:
        console.print(f"恢复前的数据库已另存为 {escape(saved.saved.name)}（在 {escape(str(saved.saved.path.parent))}）。"
                      + ("（原样复制）" if saved.saved.raw else "")
                      + "如果恢复错了，可以再执行 `lec backup restore " + escape(saved.saved.name) + "`。")
        if saved.note:
            console.print(f"[yellow]注意：{escape(saved.note)}[/yellow]")
    elif saved.note:
        console.print(f"[yellow]注意：{escape(saved.note)}[/yellow]")


def _unfinished_jobs(cfg: AppConfig) -> str:
    """任务表里还有未结束的任务时，返回拒绝原因。"""
    db_path = cfg.data_dir / "lecture.db"
    if not db_path.is_file():
        return ""
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA query_only = ON")
        count = conn.execute(
            "SELECT COUNT(*) FROM job WHERE state IN ('queued', 'running', 'paused')"
        ).fetchone()[0]
    except sqlite3.DatabaseError as exc:
        # 当前库损坏或被截断为空文件（正是最需要恢复的场景）时读不到任务表：允许继续，由 restore_backup 另存并覆盖；
        # 其他打不开的情况（被占用、权限、路径不可达等）仍拒绝，避免误覆盖正在使用的书库。
        message = str(exc).lower()
        if ("malformed" in message or "not a database" in message
                or "file is not a database" in message or "no such table: job" in message):
            return ""
        return f"打不开任务表，无法确认没有后台任务：{exc}；请先关闭书架后再试"
    except sqlite3.Error as exc:
        return f"打不开任务表，无法确认没有后台任务：{exc}；请先关闭书架后再试"
    finally:
        if conn is not None:
            conn.close()
    return f"还有 {count} 个后台任务没结束：请先在书架里等它们完成或取消，再恢复" if count else ""
