"""命令行：交给本机 AI 整理考前资料（`lec handoff …`）。

start 导出交接包并拉起 Claude Code / Antigravity 的窗口（或经 CodexHost 派会话）；import 由交接包里的「入库.cmd」
调用，核对成品并存回书库。
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.markup import escape

from .cli_common import ConfigOption, console, friendly_errors, load_cfg, open_library, progress
from .docx_render import markdown_to_docx
from .looks import load_looks
from .library import safe_name

handoff_app = typer.Typer(help="交给本机 AI（Claude Code / Antigravity / CodexHost）整理考前资料", no_args_is_help=True)
CHECK_FAILED = 2  # 核对没通过、没有入库


@handoff_app.command("start")
def start(
    course: Annotated[str, typer.Argument(help="课程名")],
    to: Annotated[str, typer.Option("--to", help="交给谁：claude-code / antigravity，或 CodexHost 列出的 harness")] = "claude-code",
    via: Annotated[str, typer.Option("--via", help="native 直接打开窗口；codexhost 经 CodexHost 派会话")] = "native",
    types: Annotated[str, typer.Option("--types", help="题型和题数，如「论述 2，简答 10，选择 20」")] = "",
    note: Annotated[str, typer.Option("--note", help="特别要求")] = "",
    model: Annotated[str, typer.Option("--model", help="型号；不填用设置里这一家的（CodexHost 用那边的默认）")] = "",
    effort: Annotated[str, typer.Option("--effort", help="思考强度；不填用那边的默认")] = "",
    checker: Annotated[str, typer.Option("--checker", help="做语义核对的模型档案；不填自动选")] = "",
    launch: Annotated[bool, typer.Option("--launch/--no-launch", help="只导出交接包、不拉起窗口")] = True,
    new: Annotated[bool, typer.Option("--new", help="已有一份在等结果时，另做一份")] = False,
    config: ConfigOption = None,
) -> None:
    """导出交接包，交给选定的 AI。"""
    from .handoff.service import hand_off

    cfg = load_cfg(config)
    params = {"question_types": types, "requirements": note, "model": model, "effort": effort, "checker": checker}
    with friendly_errors(), open_library(cfg) as library:
        handoff = hand_off(cfg, library, library.course(course), runner=via, harness=to, params=params, launch=launch,
                           new=new)
    console.print(f"[green]交接 #{handoff.id}[/green] {'已交给 ' + escape(to) if launch else '已导出（没有拉起窗口）'}")
    typer.echo(f"交接包：{handoff.package_dir}")
    if handoff.session.get("link"):
        typer.echo(f"CodexHost 会话：{handoff.session['link']}")


@handoff_app.command("list")
def list_handoffs(course: Annotated[str, typer.Argument(help="课程名")], config: ConfigOption = None) -> None:
    """列出一门课的交接记录和入库的成品。"""
    from .handoff.store import HandoffStore

    cfg = load_cfg(config)
    with friendly_errors(), open_library(cfg) as library:
        target = library.course(course)
        store = HandoffStore(library)
        for handoff in store.list(target):
            typer.echo(f"交接 #{handoff.id}  {handoff.harness}（{handoff.runner}）  {handoff.state_label}  {handoff.created_at}")
        for result in store.results(target):
            state = "核对通过" if result.check.get("passed") else "核对未通过，按要求入库"
            typer.echo(f"成品 #{result.id}  交接 #{result.handoff_id} 第 {result.version} 版  {result.title}  {state}  {result.created_at}")


@handoff_app.command("status")
def show_status(handoff_id: Annotated[int, typer.Argument(help="交接编号")], config: ConfigOption = None) -> None:
    """查看一次交接现在的情况。"""
    from .handoff.service import status
    from .handoff.store import HandoffStore

    cfg = load_cfg(config)
    with friendly_errors(), open_library(cfg) as library:
        info = status(library, HandoffStore(library).get(handoff_id))
    typer.echo(f"{info.state}：{info.message}")
    for question in info.questions:
        typer.echo(f"  它问：{question}")
    if info.link:
        typer.echo(f"  会话：{info.link}")
    if info.web:
        typer.echo(f"  这台电脑打不开会话链接，可以在 CodexHost 里找到它，或打开网页：{info.web}")


@handoff_app.command("reopen")
def reopen_handoff(
    handoff_id: Annotated[int, typer.Argument(help="交接编号")],
    message: Annotated[str, typer.Option("--message", "-m", help="顺带提一条意见")] = "",
    config: ConfigOption = None,
) -> None:
    """重新打开上次的会话，可以顺带提一条意见。"""
    from .handoff.service import reopen
    from .handoff.store import HandoffStore

    cfg = load_cfg(config)
    with friendly_errors(), open_library(cfg) as library:
        reopen(library, HandoffStore(library).get(handoff_id), message)
    console.print("[green]已重新打开[/green]")


@handoff_app.command("switch")
def switch_handoff(
    handoff_id: Annotated[int, typer.Argument(help="交接编号")],
    to: Annotated[str, typer.Option("--to", help="换成谁：claude-code / antigravity，或 CodexHost 列出的 harness")],
    via: Annotated[str, typer.Option("--via", help="native 直接打开窗口；codexhost 经 CodexHost 派会话")] = "native",
    model: Annotated[str, typer.Option("--model", help="型号；不填用设置里这一家的")] = "",
    effort: Annotated[str, typer.Option("--effort", help="思考强度")] = "",
    config: ConfigOption = None,
) -> None:
    """换一个工具接着做（例如额度用完）：同一个交接包，让它先看已有的草稿。"""
    from .handoff.service import switch
    from .handoff.store import HandoffStore

    cfg = load_cfg(config)
    with friendly_errors(), open_library(cfg) as library:
        switch(cfg, library, HandoffStore(library).get(handoff_id), runner=via, harness=to, model=model, effort=effort)
    console.print(f"[green]已换成 {escape(to)} 接着做[/green]")


@handoff_app.command("abandon")
def abandon_handoff(handoff_id: Annotated[int, typer.Argument(help="交接编号")], config: ConfigOption = None) -> None:
    """放弃一次交接：不再等结果，已入库的版本保留。"""
    from .handoff.service import abandon
    from .handoff.store import HandoffStore

    cfg = load_cfg(config)
    with friendly_errors(), open_library(cfg) as library:
        warning = abandon(library, HandoffStore(library).get(handoff_id))
    console.print(f"[yellow]{escape(warning)}[/yellow]" if warning else "[green]已放弃[/green]")


@handoff_app.command("import")
def import_result(
    package: Annotated[Path, typer.Argument(help="交接包文件夹")],
    check_only: Annotated[bool, typer.Option("--check", help="只核对，不入库")] = False,
    force: Annotated[bool, typer.Option("--force", help="核对没通过也入库（用户明确要求时用）")] = False,
    model_check: Annotated[bool, typer.Option("--model-check/--no-model-check", help="是否让模型做语义核对")] = True,
    open_shelf: Annotated[bool, typer.Option("--open/--no-open", help="入库后打开课程书架的结果页")] = True,
) -> None:
    """核对交接包里的成品并存回课程书架（交接包里的「入库.cmd」就是这条命令）。"""
    from .handoff.check import report_lines
    from .handoff.importer import run_import
    from .handoff.package import read_meta
    from .handoff.shelf import MESSAGES, open_result

    package = package.resolve()
    with friendly_errors():
        meta = read_meta(package)
    cfg = load_cfg(Path(str(meta["config"])))
    with friendly_errors():
        outcome = run_import(cfg, package, check_only=check_only, force=force, model_check=model_check,
                             progress=progress)
    for line in report_lines(outcome.report):
        typer.echo(line)
    typer.echo("")
    result = outcome.result
    if result is None:
        if outcome.report.passed:
            typer.echo("核对通过。这次只核对，没有入库；用户满意后运行不带 --check 的命令入库。")
            return
        typer.echo("没有入库。请按上面的清单改 成品.md，再运行一次；"
                   "用户看过清单、仍然明确要求入库时，加 --force。")
        raise typer.Exit(CHECK_FAILED)
    typer.echo(f"已入库：《{result.title}》第 {result.version} 版"
               + ("（核对没有全部通过，结果页会标出来）" if result.forced else "，核对通过") + "。")
    if open_shelf:
        typer.echo(MESSAGES[open_result(cfg.source or cfg.root / "config.toml", cfg.data_dir,
                                        f"/handoffs/results/{result.id}")])


@handoff_app.command("export")
def export_result(
    result_id: Annotated[int, typer.Argument(help="成品编号（见 lec handoff list）")],
    out: Annotated[Optional[Path], typer.Option("--out", help="保存到哪个文件夹；默认当前文件夹")] = None,
    config: ConfigOption = None,
) -> None:
    """导出一份成品的 Word 和带出处的核对版。"""
    from .handoff.importer import checked_markdown, final_markdown
    from .handoff.sources import CourseSources
    from .handoff.store import HandoffStore

    cfg = load_cfg(config)
    folder = out or Path.cwd()
    with friendly_errors(), open_library(cfg) as library:
        result = HandoffStore(library).result(result_id)
        checked = checked_markdown(result, CourseSources(library, library.course_by_id(result.course_id)))
    folder.mkdir(parents=True, exist_ok=True)
    stem = f"{safe_name(result.title)}-第{result.version}版"
    style = load_looks(cfg.data_dir).word()  # 和网页上下载的一样，跟着「外观」里的字体字号
    for name, markdown in ((stem, final_markdown(result)), (f"{stem}-核对版", checked)):
        path = folder / f"{name}.docx"
        path.write_bytes(markdown_to_docx(markdown, compact=True, style=style))
        typer.echo(f"已导出：{path}")
