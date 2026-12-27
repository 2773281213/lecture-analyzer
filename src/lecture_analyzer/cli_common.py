"""命令行各模块共用的工具：控制台输出、读取配置、打开书库、把使用者能处理的错误显示成说明。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.console import Console
from rich.markup import escape

from .archive import ArchiveError
from .asr.base import ASRError
from .backup import BackupError
from .config import AppConfig, ConfigError, load_config
from .course import SettingsError
from .documents import DocumentError
from .library import Library, LibraryError, error_text
from .llm import LLMError
from .media import MediaError
from .pipeline.memory import BudgetError

console = Console()

# 这些错误都是使用者能看懂、能处理的，直接显示说明，不打印堆栈
FRIENDLY_ERRORS = (
    ConfigError, LibraryError, SettingsError, LLMError, ASRError, MediaError, DocumentError, BudgetError,
    ArchiveError, BackupError,
)

ConfigOption = Annotated[
    Optional[Path],
    typer.Option("--config", "-c", help="配置文件路径，默认按 LEC_CONFIG、当前目录 config.toml、桌面书库依次查找"),
]


def load_cfg(config: Path | None) -> AppConfig:
    try:
        cfg = load_config(config)
    except ConfigError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from exc
    from .apphome import sync_warning

    # 数据目录可能被 [paths] 指到别处；数据库真正所在的目录优先检查，其次才是书库根目录
    warning = sync_warning(cfg.data_dir) or sync_warning(cfg.root)
    if warning:
        console.print(f"[yellow]注意：{escape(warning)}[/yellow]")
    # 命令行场景先尝试复用已存活的 Harness Broker（桌面端/`lec serve` 已开着时共享同一个进程池）
    from .llm.harness.broker import discover_broker_env

    discover_broker_env(cfg.data_dir)
    return cfg


@contextmanager
def friendly_errors() -> Iterator[None]:
    try:
        yield
    except FRIENDLY_ERRORS as exc:
        console.print(f"[red]{escape(error_text(exc))}[/red]")
        raise typer.Exit(1) from exc


def open_library(cfg: AppConfig) -> Library:
    return Library(cfg.data_dir / "lecture.db")


def progress(message: str) -> None:
    console.print(f"[dim]{datetime.now():%H:%M:%S}[/dim] {escape(message)}")
