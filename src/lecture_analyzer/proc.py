"""外部命令（ffmpeg、7-Zip、taskkill 等）的公共开关。

桌面程序本身没有控制台（pythonw / 窗口程序）：子进程不带 CREATE_NO_WINDOW 时，Windows 会给它单独开一个
控制台窗口，在屏幕上闪一下。转写时每一片音频都要调一次 ffmpeg 转 mp3、被拦截时还要切小再转，一个任务能闪
几十次，所以所有外部命令一律带上这个开关。其他平台取 0，等于不加。
"""

from __future__ import annotations

import os
import subprocess
from typing import Any

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def kill_tree(process: subprocess.Popen[Any]) -> None:
    """结束子进程及它启动的整棵子进程树（ffmpeg、解压程序、本机 Harness CLI 等）。"""
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            capture_output=True,
            check=False,
            creationflags=NO_WINDOW,
        )
    else:
        process.kill()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
