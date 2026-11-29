"""`lec doctor`：只读环境体检，可选导出脱敏诊断包。"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.markup import escape
from rich.table import Table

from .cli_common import ConfigOption, console
from .doctor import STATUS_LABELS, STATUS_NOTE, STATUS_OK, STATUS_PROBLEM, BundleError, run_doctor, write_bundle

_STATUS_STYLE = {STATUS_OK: "green", STATUS_NOTE: "yellow", STATUS_PROBLEM: "red"}


def doctor_command(
    config: ConfigOption = None,
    online: Annotated[bool, typer.Option("--online", help="联网探活并检测各档案的能力（默认不联网）")] = False,
    bundle: Annotated[Optional[Path], typer.Option("--bundle", help="把体检报告和脱敏诊断信息写成 zip 文件")] = None,
) -> None:
    """只读检查运行环境、配置、模型档案、书库与备份；发现问题时给出说明。"""
    report = run_doctor(config, online=online)
    table = Table(title=f"环境体检（{report.problems} 个问题，{report.notes} 项注意）")
    table.add_column("检查项")
    table.add_column("结果")
    table.add_column("说明", overflow="fold")
    for check in report.checks:
        style = _STATUS_STYLE.get(check.status, "")
        table.add_row(check.title, f"[{style}]{STATUS_LABELS[check.status]}[/{style}]", escape(check.detail))
    console.print(table)
    if bundle is not None:
        try:
            path = write_bundle(report, bundle)
        except (BundleError, OSError) as exc:
            console.print(f"[red]诊断包生成失败：{escape(str(exc))}[/red]")
            raise typer.Exit(1) from exc
        console.print(f"[green]诊断包已生成[/green]：{escape(str(path))}（分享前请先自己检查其中内容）")
    if report.problems:
        raise typer.Exit(1)
