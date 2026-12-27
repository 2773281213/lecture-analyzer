"""桌面程序：用 pywebview（Windows 下是 WebView2）打开一个独立窗口，里面是本机的网页书架。

- 书库：按 LEC_CONFIG、当前目录的 config.toml、记下的书库文件夹查找（config.find_config_path）；都没有时先显示
  首次设置页：新建书库（默认"文档\\课程书架"）或选择已有的书库文件夹，新建的接着打开设置页填写模型和密钥；
- 网页服务只监听 127.0.0.1，端口由系统分配，在后台线程里运行；关窗后停止，后台任务随之结束（下次启动标为中断）；
- 原生的选文件、选文件夹对话框通过 JS 接口（DesktopApi）提供，网页里的 ui.js 调用；
- 同一时间只运行一个书架：再次启动时把已经打开的窗口切到前台；
- 命令行（AI 整理完入库时）可以留一张字条，让正开着这个书库的窗口跳到指定页面（open_request）；
- 关窗时还有没结束的后台任务，先确认；
- 没有 WebView2 运行时的电脑（少数 Windows 10），改用系统浏览器打开书架，并提示下载地址。
"""

from __future__ import annotations

import ctypes
import io
import json
import logging
import os
import socket
import sys
import threading
import time
import traceback
import webbrowser
from collections.abc import Callable, Sequence
from contextlib import suppress
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, TypeVar

from . import apphome
from .books import VIDEO_SUFFIXES
from .config import ConfigError, find_config_path, load_config
from .documents import SUPPORTED_SUFFIXES
from .ui_state import Theme, load_ui

WINDOW_TITLE = "课程书架"
APP_ID = "LectureAnalyzer.Desktop"  # Windows 任务栏分组和单实例互斥体用的名字
WEBVIEW2_URL = "https://developer.microsoft.com/microsoft-edge/webview2/"
WEBVIEW2_CLIENT = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"  # WebView2 运行时在 EdgeUpdate 里的编号
ICON = Path(__file__).parent / "web" / "static" / "app.ico"
AUDIO_SUFFIXES = {".m4a", ".mp3", ".wav", ".aac", ".flac", ".ogg", ".opus", ".wma"}
ARCHIVE_SUFFIXES = {".zip", ".rar", ".7z"}
SERVER_START_SECONDS = 30
SERVER_STOP_SECONDS = 35  # 覆盖 jobs.shutdown()（队列收尾 + 杀进程）与 harness_broker.stop() 清理 broker.json 的时间
T = TypeVar("T")


def _filter(label: str, suffixes: set[str]) -> tuple[str, str]:
    patterns = ";".join(f"*{suffix}" for suffix in sorted(suffixes))
    return f"{label} ({patterns})", "所有文件 (*.*)"


FILE_TYPES = {
    "media": _filter("录音和录像", AUDIO_SUFFIXES | VIDEO_SUFFIXES),
    "documents": _filter("课件和资料", SUPPORTED_SUFFIXES | ARCHIVE_SUFFIXES),
}


# ---------- Windows 的几个小功能（ctypes） ----------

MB_OK, MB_OKCANCEL = 0x0, 0x1
MB_ICONWARNING, MB_ICONINFORMATION = 0x30, 0x40
MB_DEFBUTTON2, MB_TOPMOST = 0x100, 0x40000
IDOK = 1
ERROR_ALREADY_EXISTS = 183
SW_RESTORE = 9
_mutex: Any = None  # 单实例互斥体，进程结束前一直持有


def ask(message: str) -> bool:
    """确定 / 取消对话框，默认按钮是"取消"。"""
    flags = MB_OKCANCEL | MB_ICONWARNING | MB_DEFBUTTON2 | MB_TOPMOST
    return ctypes.windll.user32.MessageBoxW(None, message, WINDOW_TITLE, flags) == IDOK


def inform(message: str) -> None:
    ctypes.windll.user32.MessageBoxW(None, message, WINDOW_TITLE, MB_OK | MB_ICONINFORMATION | MB_TOPMOST)


def already_running() -> bool:
    """同一时间只运行一个书架（命名互斥体）；已经在运行时把那个窗口切到前台。"""
    global _mutex
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    _mutex = kernel32.CreateMutexW(None, False, APP_ID)
    if ctypes.get_last_error() != ERROR_ALREADY_EXISTS:
        return False
    focus_window()
    return True


def focus_window() -> None:
    """把已经打开的书架窗口切到前台；找不到窗口时什么也不做。"""
    user32 = ctypes.windll.user32
    user32.FindWindowW.restype = ctypes.c_void_p
    window = user32.FindWindowW(None, WINDOW_TITLE)
    if window:
        user32.ShowWindow(ctypes.c_void_p(window), SW_RESTORE)
        user32.SetForegroundWindow(ctypes.c_void_p(window))


# ---------- 让正开着的书架跳到某一页（入库命令用） ----------

SYNCHRONIZE = 0x00100000
OPEN_REQUEST_SECONDS = 1.0  # 窗口隔这么久看一次有没有字条
OPEN_REQUEST_MAX_AGE = 60.0  # 太旧的字条不再理会（例如当时窗口正在关闭）


def shelf_running() -> bool:
    """有没有书架正开着（只看互斥体在不在，不去占用它）。"""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.OpenMutexW(SYNCHRONIZE, False, APP_ID)
    if not handle:
        return False
    kernel32.CloseHandle(handle)
    return True


def _state_path(name: str) -> Path:
    return apphome.settings_file().with_name(name)


def _read_state(name: str) -> dict[str, Any]:
    try:
        data = json.loads(_state_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(name: str, data: dict[str, Any]) -> None:
    path = _state_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def running_library() -> Path | None:
    """正开着的书架打开的是哪个书库（数据目录）；旧版程序不写这个记录，返回空。"""
    data = _read_state("desktop-instance.json")
    value = data.get("data_dir")
    pid = data.get("pid")
    from .llm.harness.job import pid_alive

    if not isinstance(value, str) or not isinstance(pid, int) or not pid_alive(pid):
        return None
    return Path(value)


def same_library(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.realpath(left)) == os.path.normcase(os.path.realpath(right))


def write_open_request(data_dir: Path, url_path: str) -> None:
    _write_state("desktop-open.json", {"data_dir": str(data_dir), "path": url_path, "at": time.time()})


def take_open_request(data_dir: Path) -> str:
    """取走给这个书库的字条，返回要打开的站内地址；没有、过期或是给别的书库的返回空串。"""
    data = _read_state("desktop-open.json")
    path, target, at = data.get("path"), data.get("data_dir"), data.get("at")
    if not isinstance(path, str) or not isinstance(target, str) or not same_library(Path(target), data_dir):
        return ""
    with suppress(OSError):
        _state_path("desktop-open.json").unlink()
    fresh = isinstance(at, (int, float)) and time.time() - at <= OPEN_REQUEST_MAX_AGE
    return path if fresh and is_site_path(path) else ""


def is_site_path(path: str) -> bool:
    """只接受站内地址（/ 开头），不打开外部网址。"""
    return path.startswith("/") and not path.startswith(("//", "/\\"))


def has_webview2() -> bool:
    """按微软文档的方法检查 WebView2 运行时：EdgeUpdate 里这个客户端的版本号 pv 存在且不是 0.0.0.0。"""
    import winreg

    places = (
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_CLIENT}"),
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_CLIENT}"),
        (winreg.HKEY_CURRENT_USER, rf"Software\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_CLIENT}"),
    )
    for root, path in places:
        try:
            with winreg.OpenKey(root, path) as key:
                version = str(winreg.QueryValueEx(key, "pv")[0])
        except OSError:
            continue
        if version and version != "0.0.0.0":
            return True
    return False


def _log_to_file() -> None:
    """用 pythonw 启动时没有控制台，输出写进 %APPDATA%\\LectureAnalyzer\\desktop.log，便于排查问题。

    日志按大小轮转（5 MB × 保留 3 份），避免长期使用后无限增长。
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    path = apphome.settings_file().with_name("desktop.log")
    path.parent.mkdir(parents=True, exist_ok=True)
    sys.stdout = sys.stderr = rotating_log_stream(path)


DESKTOP_LOG_MAX_BYTES = 5 * 1024 * 1024
DESKTOP_LOG_BACKUPS = 3


class _RotatingTextStream(io.TextIOBase):
    """把 print / traceback 的文字写进按大小轮转的日志文件（标准库 RotatingFileHandler）。

    后台任务线程和界面线程可能同时写；轮转失败（文件被别的句柄占用等）时重新打开文件继续追加，
    write 永远不向外抛异常——stdout/stderr 一旦坏掉，job_runner 的队列线程可能跟着退出。
    """

    def __init__(self, path: Path, *, max_bytes: int = DESKTOP_LOG_MAX_BYTES,
                 backup_count: int = DESKTOP_LOG_BACKUPS) -> None:
        super().__init__()
        self.path = path
        self.handler = RotatingFileHandler(path, maxBytes=max_bytes, backupCount=backup_count,
                                           encoding="utf-8", delay=False)
        self.handler.setFormatter(logging.Formatter("%(message)s"))
        self._lock = threading.Lock()

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        return False

    @property
    def encoding(self) -> str:  # type: ignore[override]
        return "utf-8"

    def _reopen(self) -> None:
        """轮转或写入失败后重新打开同一个文件（append），不改变已有内容。"""
        try:
            self.handler.stream.close()
        except (OSError, AttributeError):
            pass
        self.handler.stream = self.handler._open()

    def write(self, text: str) -> int:
        if not text:
            return 0
        with self._lock:
            try:
                stream = self.handler.stream
                if stream is None:
                    self._reopen()
                    stream = self.handler.stream
                over_limit = (self.handler.maxBytes > 0
                              and stream.tell() + len(text.encode("utf-8")) > self.handler.maxBytes)
                if over_limit:
                    try:
                        self.handler.doRollover()
                    except OSError:
                        self._reopen()
                    stream = self.handler.stream
                stream.write(text)
                stream.flush()
            except Exception:  # noqa: BLE001 —— 日志写入绝不能影响调用方
                try:
                    self._reopen()
                except Exception:  # noqa: BLE001
                    pass
        return len(text)

    def flush(self) -> None:
        with self._lock:
            try:
                stream = self.handler.stream
                if stream is not None:
                    stream.flush()
            except Exception:  # noqa: BLE001
                pass


def rotating_log_stream(path: Path, *, max_bytes: int = DESKTOP_LOG_MAX_BYTES,
                        backup_count: int = DESKTOP_LOG_BACKUPS) -> _RotatingTextStream:
    """按大小轮转的日志流（测试与 _log_to_file 共用）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    return _RotatingTextStream(path, max_bytes=max_bytes, backup_count=backup_count)


# ---------- 网页服务 ----------


class ServerThread:
    """在后台线程里运行网页服务（uvicorn）：只监听本机，端口由系统分配（直接交给 uvicorn 已绑定的套接字，没有抢端口的空档）。"""

    def __init__(self, app: Any) -> None:
        import uvicorn

        self.app = app
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.socket.getsockname()[1]}/"
        # Windows 默认的 ProactorEventLoop 在浏览器断开本机连接时会向 stderr 打印 WinError 10054；网页服务只处理 TCP，用 SelectorEventLoop
        self.server = uvicorn.Server(uvicorn.Config(app, log_level="warning", loop="asyncio:SelectorEventLoop"))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [self.socket]}, name="lec-web",
                                       daemon=True)

    def start(self) -> str:
        self.thread.start()
        deadline = time.monotonic() + SERVER_START_SECONDS
        while not self.server.started:
            if not self.thread.is_alive() or time.monotonic() > deadline:
                self.server.should_exit = True
                try:
                    self.socket.close()
                except OSError:
                    pass
                raise RuntimeError("书架的网页服务没能启动，详情见 desktop.log")
            time.sleep(0.05)
        return self.url

    def stop(self) -> None:
        """停止服务：先执行应用的关闭流程（结束后台任务进程），再退出线程。"""
        self.server.should_exit = True
        self.thread.join(timeout=SERVER_STOP_SECONDS)

    def active_jobs(self) -> int:
        from .jobs import JobStore
        from .library import Library

        with Library(self.app.state.cfg.data_dir / "lecture.db") as library:
            return len(JobStore(library).active_jobs())


# ---------- 网页能调用的本机功能 ----------


def _on_ui_thread(window: Any, call: Callable[[], T]) -> T:
    """pywebview 在后台 MTA 线程里调用 JS 接口；WinForms 的文件对话框必须在界面的 STA 线程里打开，否则偶发崩溃。"""
    native = getattr(window, "native", None)
    if native is None or not getattr(native, "InvokeRequired", False):
        return call()
    from System import Action  # type: ignore[import-not-found]

    result: list[T] = []
    failure: list[BaseException] = []

    def run() -> None:
        try:
            result.append(call())
        except BaseException as exc:  # noqa: BLE001
            failure.append(exc)

    native.Invoke(Action(run))
    if failure:
        raise failure[0]
    return result[0]


class DesktopApi:
    """网页通过 window.pywebview.api 调用的本机功能：选文件、打开文件夹、首次设置。

    下划线开头的属性不会暴露给网页（pywebview 的规则）。
    """

    def __init__(self, app: DesktopApp) -> None:
        self._app = app

    def pick(self, mode: str, types: str = "") -> list[str]:
        """选择文件（files 多个、file 一个）或文件夹（folder）；取消时返回空列表。"""
        import webview

        window = self._app.window
        if mode == "folder":
            chosen = _on_ui_thread(window, lambda: window.create_file_dialog(webview.FileDialog.FOLDER))
        elif mode in ("files", "file"):
            file_types = FILE_TYPES.get(types, ())
            chosen = _on_ui_thread(
                window, lambda: window.create_file_dialog(webview.FileDialog.OPEN, allow_multiple=mode == "files",
                                                          file_types=file_types)
            )
        else:
            return []
        return [str(path) for path in chosen or ()]

    def open_path(self, path: str) -> bool:
        """在资源管理器里打开文件夹。只接受已经存在的文件夹，不打开文件（免得运行程序）。"""
        folder = Path(str(path))
        if not folder.is_absolute() or not folder.is_dir():
            return False
        os.startfile(folder)  # noqa: S606 —— 打开的是文件夹
        return True

    # ---------- 首次设置 ----------

    def default_home(self) -> str:
        return str(apphome.default_home())

    def choose_home(self) -> str:
        chosen = self.pick("folder")
        return chosen[0] if chosen else ""

    def sync_warning(self, path: str) -> str:
        """首次设置页选择位置后即时检查是否在云同步文件夹；只返回提醒文字，不阻止。"""
        text = str(path).strip()
        return apphome.sync_warning(Path(text)) if text else ""

    def use_home(self, path: str, create: bool) -> dict[str, str]:
        """新建（create）或打开已有的书库文件夹，记下位置并打开书架；出错时返回 {"error": 说明}。"""
        text = str(path).strip()
        home = Path(text).expanduser() if text else None
        if home is None or not home.is_absolute():
            return {"error": "请选择或填写一个完整的文件夹位置"}
        if not create and not apphome.is_library_folder(home):
            return {"error": "这个文件夹里没有书库（找不到 config.toml）。要新建书库，请用上面的「新建书库」。"}
        try:
            config = apphome.create_home(home) if create else home / apphome.CONFIG_NAME
            apphome.remember_home(home)
            self._app.open_library(config, welcome=create)
        except (OSError, ValueError, RuntimeError) as exc:  # 文件夹不能写、配置有误、服务没能启动
            return {"error": str(exc)}
        return {"error": ""}


# ---------- 窗口 ----------

DEFAULT_WINDOW_SIZE = (1280, 860)
# 四栏工作台在 1080px 处收起左侧栏、960px 处把右栏降到 280px；最小宽度再留出
# 60px 导航 + 280px 详情栏后，正文仍有约 380px，表格和表单不会被挤坏。
MIN_WINDOW_SIZE = (720, 480)
WINDOW_WORK_AREA_RATIO = 0.9


def compute_window_geometry(
    work_area: tuple[int, int, int, int] | None,
    *,
    saved_size: tuple[int, int] | None = None,
    default_size: tuple[int, int] = DEFAULT_WINDOW_SIZE,
    min_size: tuple[int, int] = MIN_WINDOW_SIZE,
    ratio: float = WINDOW_WORK_AREA_RATIO,
) -> dict[str, int | None]:
    """按主屏工作区计算初始窗口尺寸与位置（纯函数，不碰真实窗口）。

    work_area 是（左、上、宽、高），已经扣掉任务栏。没有屏幕信息时返回原来的固定尺寸。
    第一次打开：宽高不超过工作区的 ratio（默认 90%），并在工作区里居中；
    记住过尺寸：尊重用户调整后的宽高，但仍夹在当前工作区之内（含最小尺寸）。
    """
    if work_area is None:
        return {
            "width": max(int(default_size[0]), 1), "height": max(int(default_size[1]), 1),
            "x": None, "y": None,
            "min_width": max(int(min_size[0]), 1), "min_height": max(int(min_size[1]), 1),
        }
    left, top, area_width, area_height = (int(value) for value in work_area)
    area_width, area_height = max(area_width, 1), max(area_height, 1)
    min_width = min(max(int(min_size[0]), 1), area_width)
    min_height = min(max(int(min_size[1]), 1), area_height)
    if saved_size is None:
        width = min(max(int(default_size[0]), 1), max(int(area_width * ratio), 1))
        height = min(max(int(default_size[1]), 1), max(int(area_height * ratio), 1))
    else:
        width = min(max(int(saved_size[0]), 1), area_width)
        height = min(max(int(saved_size[1]), 1), area_height)
    width, height = max(width, min_width), max(height, min_height)
    return {
        "width": width, "height": height,
        "x": left + (area_width - width) // 2,
        "y": top + (area_height - height) // 2,
        "min_width": min_width, "min_height": min_height,
    }


def logical_work_area(work_area: tuple[int, int, int, int], dpi_scale: float) -> tuple[int, int, int, int]:
    """把 DPI 感知进程拿到的物理像素工作区换算成逻辑像素（纯函数）。"""
    scale = float(dpi_scale) if dpi_scale and dpi_scale > 0 else 1.0
    left, top, width, height = (int(value) for value in work_area)
    if scale == 1.0:
        return (left, top, width, height)
    return (round(left / scale), round(top / scale), round(width / scale), round(height / scale))


def _screen_origin(screen: Any) -> tuple[int, int] | None:
    """屏幕左上角坐标：优先用整块屏幕的 Bounds（主屏通常是 0,0），没有再退回工作区 frame。"""
    try:
        return int(screen.x), int(screen.y)
    except (AttributeError, TypeError, ValueError):
        frame = getattr(screen, "frame", None)
        if frame is None:
            return None
        try:
            return int(frame.X), int(frame.Y)
        except (AttributeError, TypeError, ValueError):
            return None


def select_primary_screen(screens: Sequence[Any]) -> Any | None:
    """在 pywebview 的屏幕列表里找主屏：原点 (0,0) 的那块；找不到再退回第一块。"""
    screens = list(screens)
    for screen in screens:
        if _screen_origin(screen) == (0, 0):
            return screen
    return screens[0] if screens else None


def _work_area_from_pywebview() -> tuple[int, int, int, int] | None:
    """pywebview 的屏幕信息：Windows 上 Screen.frame 就是扣掉任务栏的工作区。"""
    import webview

    screens = webview.screens
    screen = select_primary_screen(screens)
    if screen is None:
        return None
    frame = getattr(screen, "frame", None)
    if frame is not None:
        try:
            return (int(frame.X), int(frame.Y), int(frame.Width), int(frame.Height))
        except AttributeError:
            return (int(frame.x), int(frame.y), int(frame.width), int(frame.height))
    return (int(screen.x), int(screen.y), int(screen.width), int(screen.height))


def _process_is_dpi_aware() -> bool:
    """当前进程是否已声明 DPI 感知（THREAD_DPI_AWARENESS_CONTEXT 的 0 表示不感知）。"""
    try:
        user32 = ctypes.windll.user32
        user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        context = user32.GetThreadDpiAwarenessContext()
        user32.GetAwarenessFromDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.GetAwarenessFromDpiAwarenessContext.restype = ctypes.c_int
        return int(user32.GetAwarenessFromDpiAwarenessContext(context)) != 0
    except (AttributeError, OSError, ValueError):
        return False


def _system_dpi_scale() -> float:
    """主屏 DPI / 96；取不到时按 1.0。"""
    try:
        user32 = ctypes.windll.user32
        user32.GetDpiForSystem.restype = ctypes.c_uint
        dpi = int(user32.GetDpiForSystem())
        return dpi / 96 if dpi > 0 else 1.0
    except (AttributeError, OSError, ValueError):
        return 1.0


def _work_area_from_windows() -> tuple[int, int, int, int] | None:
    """Windows API 兜底：SPI_GETWORKAREA 取主屏工作区；DPI 感知进程返回物理像素时换算成逻辑像素。"""
    if os.name != "nt":
        return None

    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                    ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    rect = RECT()
    user32 = ctypes.windll.user32
    user32.SystemParametersInfoW.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
    user32.SystemParametersInfoW.restype = ctypes.c_bool
    if not user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
        return None
    scale = _system_dpi_scale() if _process_is_dpi_aware() else 1.0
    return logical_work_area((rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top), scale)


def primary_work_area() -> tuple[int, int, int, int] | None:
    """主屏可用工作区：优先 pywebview，其次 Windows API，都拿不到时返回 None。"""
    for getter in (_work_area_from_pywebview, _work_area_from_windows):
        try:
            area = getter()
        except Exception:  # noqa: BLE001 —— 屏幕信息只是优化，任何异常都退回下一层
            continue
        if area is not None and int(area[2]) > 0 and int(area[3]) > 0:
            return tuple(int(value) for value in area)  # type: ignore[return-value]
    return None


def saved_window_size() -> tuple[int, int] | None:
    """上次关窗时记下的窗口尺寸（没有或数据不合理时返回 None）。"""
    data = apphome.read_settings()
    width, height = data.get("window_width"), data.get("window_height")
    if isinstance(width, int) and isinstance(height, int) and width > 100 and height > 100:
        return (width, height)
    return None


def saved_window_maximized() -> bool:
    """上次关窗时窗口是不是最大化的。"""
    return apphome.read_settings().get("window_maximized") is True


def remember_window_size(width: int, height: int, *, maximized: bool = False) -> None:
    """关窗时记下尺寸和最大化状态；读不出真实窗口或尺寸不合理时不写。"""
    if not (isinstance(width, int) and isinstance(height, int) and width > 100 and height > 100):
        return
    apphome.write_settings({
        **apphome.read_settings(), "window_width": width, "window_height": height,
        "window_maximized": bool(maximized),
    })


def window_size_looks_maximized(width: int, height: int) -> bool:
    """事件没触发时的兜底：窗口尺寸已经接近主屏工作区，按最大化处理，避免存下最大化尺寸。"""
    area = primary_work_area()
    if area is None:
        return False
    _, _, work_width, work_height = area
    return work_width > 0 and work_height > 0 and width >= work_width * 0.97 and height >= work_height * 0.97


def windows_is_dark() -> bool:
    """Windows「选择模式」里应用用的是不是深色；读不到（旧系统、不是 Windows）时按深色，和界面的默认一致。"""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except (ImportError, OSError):
        return True


# 六套配色首页的底色，和 shell.css 里的 --room 一致
ROOMS = {"night": "#19191B", "academy": "#131B18", "aurora": "#1A1822", "mono": "#E6E8EA", "paper": "#E6DFD3", "fluent": "#DBE3EC"}


def window_background(data_dir: Path | None = None) -> str:
    """网页画出来之前窗口的底色：和首页的底色一样，不会先闪一下别的颜色。

    用户选的配色在书库里抄了一份（web/themes.keep_theme）：跟着 Windows 换的，按现在的深浅用他给深色或浅色挑的那套；
    不跟着换的，一直是他点的那套。还没有书库、没选过、读不到时，用 Windows 深浅对应的默认那套。
    """
    dark = windows_is_dark()
    theme = load_ui(data_dir).theme if data_dir else Theme()
    return ROOMS.get(theme.chosen or (theme.night if dark else theme.day)) or ROOMS["night" if dark else "mono"]


def setup_page() -> str:
    """首次设置页（本地 HTML，样式与书架一致）。"""
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    web = Path(__file__).parent / "web"
    env = Environment(loader=FileSystemLoader(web / "templates"), autoescape=select_autoescape())
    style = "\n".join((web / "static" / name).read_text(encoding="utf-8") for name in ("shell.css", "pages.css"))
    default_home = apphome.default_home()
    return env.get_template("setup.html").render(
        style=style, default_home=str(default_home), sync_warning=apphome.sync_warning(default_home)
    )


class DesktopApp:
    def __init__(self) -> None:
        self.window: Any = None
        self.server: ServerThread | None = None
        self._maximized = False
        self._minimized = False
        self._closed = threading.Event()

    def start_server(self, config: Path) -> str:
        from .web import create_app

        if self.server is not None:  # 重复启动前先停掉旧服务，避免遗留后台线程和监听套接字
            self.server.stop()
            self.server = None
        server = ServerThread(create_app(load_config(config)))
        url = server.start()
        self.server = server
        try:  # 只是给命令行看的一张字条，写不进去（磁盘满了）也要能打开
            _write_state("desktop-instance.json",
                         {"pid": os.getpid(), "data_dir": str(server.app.state.cfg.data_dir)})
        except OSError:
            logging.getLogger(__name__).warning("没有记下现在开着哪个书库", exc_info=True)
        return url

    def _follow_open_requests(self) -> None:
        """后台线程：看到给这个书库的字条就跳过去（入库命令留的，见 handoff/shelf.py）。"""
        while not self._closed.wait(OPEN_REQUEST_SECONDS):
            server = self.server
            if server is None:
                continue
            path = take_open_request(server.app.state.cfg.data_dir)
            if path:
                self.window.load_url(server.url.rstrip("/") + path)

    def open_library(self, config: Path, welcome: bool) -> None:
        """首次设置完成：启动网页服务，窗口转到书架（新建的书库先到设置页）。

        延后一点再跳转：让 use_home 先把返回值送回首次设置页，免得页面已换掉、pywebview 找不到回调而报错。"""
        url = self.start_server(config) + ("settings?welcome=1" if welcome else "")
        timer = threading.Timer(0.05, self.window.load_url, args=(url,))
        timer.daemon = True
        timer.start()

    def _subscribe(self, name: str, handler: Any) -> None:
        """订阅窗口事件；测试替身或旧版 pywebview 没有这个事件时跳过。"""
        event = getattr(getattr(self.window, "events", None), name, None)
        if event is None:
            return
        try:
            event += handler
        except TypeError:
            return

    def _on_maximized(self) -> None:
        self._maximized = True
        self._minimized = False

    def _on_restored(self) -> None:
        self._maximized = False
        self._minimized = False

    def _on_minimized(self) -> None:
        self._minimized = True

    def _restore_maximized_if_needed(self) -> None:
        """窗口先按正常尺寸显示，再最大化；下一次启动仍能恢复原来的正常尺寸。"""
        if not self._maximized:
            return
        try:
            self.window.maximize()
        except (AttributeError, OSError):  # 测试替身或窗口已关闭
            return

    def _remember_window(self) -> None:
        """关窗前记下窗口尺寸；最大化/最小化时只更新状态，不覆盖正常尺寸。"""
        try:
            width, height = int(self.window.width), int(self.window.height)
            looks_maximized = (not self._minimized and window_size_looks_maximized(width, height))
            if self._maximized or self._minimized or looks_maximized:
                apphome.write_settings({
                    **apphome.read_settings(),
                    "window_maximized": bool(self._maximized or looks_maximized),
                })
                return
            remember_window_size(width, height, maximized=False)
        except (AttributeError, OSError, TypeError, ValueError):
            return

    def confirm_close(self) -> bool:
        """关窗前：还有没结束的后台任务时先确认；返回 False 表示不关。"""
        runner = self.server.app.state.jobs if self.server else None
        count = self.server.active_jobs() if runner is not None and runner.owner else 0  # 只有本进程执行的任务会暂停
        if not count:
            self._remember_window()
            return True
        if not ask(f"还有 {count} 件事没有做完。现在关上会停下，做好的都留着；下次打开，在「处理记录」里点「全部接着做」。"
                   "\n\n要关上吗？"):
            return False
        self._remember_window()
        return True

    def run(self, config: Path | None, open_path: str = "") -> None:
        import webview

        webview.settings["ALLOW_DOWNLOADS"] = True  # 考前报告的 Markdown 等可以下载
        geometry = compute_window_geometry(primary_work_area(), saved_size=saved_window_size())
        self._maximized = saved_window_maximized()
        self._minimized = False
        options: dict[str, Any] = {
            "js_api": DesktopApi(self), "width": geometry["width"], "height": geometry["height"],
            "min_size": (geometry["min_width"], geometry["min_height"]),
            "text_select": True, "zoomable": True, "background_color": window_background(),
        }
        if geometry["x"] is not None and geometry["y"] is not None:
            options["x"], options["y"] = geometry["x"], geometry["y"]
        if config is not None:
            url = self.start_server(config)
            if self.server is not None:
                options["background_color"] = window_background(self.server.app.state.cfg.data_dir)
            if open_path and is_site_path(open_path):
                url = url.rstrip("/") + open_path
            self.window = webview.create_window(WINDOW_TITLE, url, **options)
        else:
            self.window = webview.create_window(WINDOW_TITLE, html=setup_page(), **options)
        self.window.events.closing += self.confirm_close
        self._subscribe("maximized", self._on_maximized)
        self._subscribe("restored", self._on_restored)
        self._subscribe("minimized", self._on_minimized)
        if self._maximized:
            self._subscribe("shown", self._restore_maximized_if_needed)
        threading.Thread(target=self._follow_open_requests, name="lec-open-requests", daemon=True).start()
        storage = apphome.settings_file().parent / "webview"  # 固定目录：不用无痕临时目录，避免关窗时删目录竞态报错
        try:
            webview.start(icon=str(ICON) if ICON.is_file() else None, private_mode=False, storage_path=str(storage))
        finally:
            self._closed.set()
            if self.server is not None:
                self.server.stop()


def run_in_browser(config: Path | None) -> None:
    """没有 WebView2 时：用系统浏览器打开书架；关掉提示框即退出。"""
    if config is None:
        inform(f"第一次使用需要 Microsoft Edge WebView2 运行时，请先从下面的地址下载安装：\n{WEBVIEW2_URL}")
        return
    app = DesktopApp()
    url = app.start_server(config)
    webbrowser.open(url)
    inform(f"书架已在浏览器里打开：{url}\n\n这台电脑没有 WebView2 运行时，无法打开独立窗口（下载地址：{WEBVIEW2_URL}）。\n"
           "关闭这个提示框会退出书架。")
    if app.server is not None:
        app.server.stop()


def find_library(explicit: Path | None = None) -> Path | None:
    try:
        return find_config_path(explicit)
    except ConfigError:
        return None


def main(config: Path | None = None, open_path: str = "") -> None:
    if os.name == "nt":
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)  # 任务栏显示书架的图标
        if already_running():
            return
    # 单实例检测之后再打开日志：第二个实例不会抢占正在被跟踪的 desktop.log
    _log_to_file()
    try:
        if os.name == "nt" and not has_webview2():
            run_in_browser(find_library(config))
        else:
            DesktopApp().run(find_library(config), open_path)
    except Exception as exc:  # 程序边界：没有控制台，出错时弹出说明，详细信息写进 desktop.log
        traceback.print_exc()
        inform(f"书架没能启动：{exc}")


if __name__ == "__main__":
    main()
