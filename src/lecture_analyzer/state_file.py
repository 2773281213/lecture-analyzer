"""几个小 JSON 文件怎么读、怎么写：界面记住的事（ui_state.json）、外观（looks.json）。

记的都是「什么样子、看到哪」，丢了不要紧，但不能因为它让页面打不开，也不能因为一时读不到就把原来的盖掉：
- 文件被别的软件占住一小会儿（杀毒、网盘同步）很常见，等一等再读、再写；
- 一直读不了的，页面照默认的样子打开，这一次什么都不往里存；
- 写不进去的（磁盘满了、文件只读），记一条日志，原来那份还在。
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, TypeVar

log = logging.getLogger(__name__)

WAITS = (0.02, 0.1)  # 读不了、写不进时隔多久再试（秒）
T = TypeVar("T")


class Unreadable(Exception):
    """文件在，但现在读不了；和「没有这个文件」「内容坏了」不是一回事。"""


def read(path: Path) -> dict[str, Any]:
    """没有这个文件、内容坏了都当作空的；文件在却一直读不了时抛出 Unreadable。"""
    try:
        stored = json.loads(_patiently(lambda: path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    except OSError as error:
        log.warning("现在读不了，先按默认的样子显示：%s（%s）", path, error)
        raise Unreadable(str(path)) from error
    except ValueError:
        log.warning("内容坏了，当作没有存过：%s", path)
        return {}
    return stored if isinstance(stored, dict) else {}


def write(path: Path, stored: dict[str, Any]) -> bool:
    """先写到旁边再换过去，不会留下半截的文件；存上了返回 True，存不上只记日志。"""
    temporary = path.with_name(f"{path.name}.tmp")
    text = json.dumps(stored, ensure_ascii=False, indent=1)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _patiently(lambda: temporary.write_text(text, encoding="utf-8"))
        _patiently(lambda: temporary.replace(path))
        return True
    except OSError as error:
        log.warning("没有存上：%s（%s）", path, error)
        with suppress(OSError):  # 磁盘满时留下的半截
            temporary.unlink()
        return False


def _patiently(work: Callable[[], T]) -> T:
    """被占住时等一等再试；别的错误（没有这个文件、磁盘满了）等也没用，直接抛出。"""
    for wait in WAITS:
        try:
            return work()
        except PermissionError:
            time.sleep(wait)
    return work()
