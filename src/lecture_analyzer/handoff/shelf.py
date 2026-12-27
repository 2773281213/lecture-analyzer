"""入库之后把课程书架切到前台并打开结果页；书架没开就启动。

同一时间只有一个书架窗口（desktop.already_running 的命名互斥体），所以分三种情况：
- 没开：启动桌面程序，直接落在结果页；
- 开着，而且打开的就是这个书库：留一张「要打开哪一页」的字条（open_request），窗口自己会读到并跳转，再切到前台；
- 开着别的书库（或旧版程序，看不出开的是哪个）：不去动它，只告诉用户在哪里能看到。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from ..desktop import focus_window, running_library, same_library, shelf_running, write_open_request
from ..llm.harness.process import build_clean_env

OPENED, STARTED, OTHER_LIBRARY, UNSUPPORTED = "opened", "started", "other_library", "unsupported"
MESSAGES = {
    OPENED: "已在课程书架里打开结果页。",
    STARTED: "正在启动课程书架并打开结果页。",
    OTHER_LIBRARY: "课程书架正开着，但打开的不是这个书库（或版本较旧，看不出来），没有去切换它；"
                   "打开这个书库后，在这门课的「复习」页能看到结果。",
    UNSUPPORTED: "已存进书库，打开课程书架后在这门课的「复习」页查看。",
}


def open_result(config: Path, data_dir: Path, url_path: str) -> str:
    """返回实际做了什么（MESSAGES 的键）。"""
    if os.name != "nt":
        return UNSUPPORTED
    if shelf_running():
        current = running_library()
        if current is None or not same_library(current, data_dir):
            return OTHER_LIBRARY
        write_open_request(data_dir, url_path)
        focus_window()
        return OPENED
    start_shelf(config, url_path)
    return STARTED


def start_shelf(config: Path, url_path: str) -> None:
    """用同一个 Python 启动桌面程序，与当前终端脱开（关掉 harness 窗口不影响书架）。"""
    python = Path(sys.executable)
    windowless = python.with_name("pythonw.exe")
    spawn_detached(
        [str(windowless if windowless.is_file() else python), "-E", "-s", "-X", "utf8", "-m",
         "lecture_analyzer.cli", "desktop", "--config", str(config), "--open", url_path],
        cwd=config.parent, env=build_clean_env(),
        flags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
    )


def spawn_detached(command: list[str] | str, *, cwd: Path, env: dict[str, str], flags: int) -> None:
    """启动一个不随当前进程结束的程序。先试着脱离所在的作业对象，不允许时照常启动。"""
    for extra in (subprocess.CREATE_BREAKAWAY_FROM_JOB, 0):
        try:
            subprocess.Popen(command, cwd=str(cwd), env=env, stdin=None if flags & subprocess.CREATE_NEW_CONSOLE
                             else subprocess.DEVNULL, close_fds=True, creationflags=flags | extra)
            return
        except PermissionError:
            if not extra:
                raise
