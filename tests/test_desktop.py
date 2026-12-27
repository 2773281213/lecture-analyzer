"""桌面程序：网页调用的本机功能（用测试替身代替真实窗口）、首次设置、网页服务线程、关窗确认、WebView2 检查。"""

import asyncio
import socket
import struct
import sys
import threading
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
import webview
from webview.util import parse_file_type

from lecture_analyzer import apphome, desktop
from lecture_analyzer.config import load_config
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.library import Library
from lecture_analyzer.ui_state import STATE_FILE, Theme, save_theme
from lecture_analyzer.web import create_app
from lecture_analyzer.web.themes import DAY, NIGHT


class FakeWindow:
    """记下要求打开的文件对话框，返回预设的选择结果（None 表示取消）。"""

    def __init__(self, result=None, native=None):
        self.result = result
        self.native = native
        self.dialogs = []
        self.loaded_urls = []
        self.loaded_event = threading.Event()
        self.events = SimpleNamespace(closing=type("Event", (), {"__iadd__": lambda self, fn: self})())

    def create_file_dialog(self, dialog_type, directory="", allow_multiple=False, save_filename="", file_types=()):
        self.dialogs.append((int(dialog_type), allow_multiple, tuple(file_types)))
        return self.result

    def load_url(self, url):
        self.loaded_urls.append(url)
        self.loaded_event.set()


class FakeApp:
    def __init__(self, window=None, error=None):
        self.window = window
        self.error = error
        self.opened = []

    def open_library(self, config, welcome):
        if self.error:
            raise self.error
        self.opened.append((config, welcome))


def test_pick_uses_native_dialogs():
    window = FakeWindow(("D:\\录课\\第4讲-1.mp4", "D:\\录课\\第4讲-2.mp4"))
    api = desktop.DesktopApi(FakeApp(window))
    assert api.pick("files", "media") == ["D:\\录课\\第4讲-1.mp4", "D:\\录课\\第4讲-2.mp4"]
    assert api.pick("file", "documents") and api.pick("folder") and api.pick("everything") == []
    opening, folder = int(webview.FileDialog.OPEN), int(webview.FileDialog.FOLDER)
    assert [dialog[:2] for dialog in window.dialogs] == [(opening, True), (opening, False), (folder, False)]
    media, documents = window.dialogs[0][2][0], window.dialogs[1][2][0]
    assert "*.m4a" in media and "*.mp4" in media and "*.pptx" in documents and "*.rar" in documents
    for file_type in (*desktop.FILE_TYPES["media"], *desktop.FILE_TYPES["documents"]):
        parse_file_type(file_type)  # pywebview 认得这种写法
    window.result = None  # 取消
    assert api.pick("files", "media") == []


def test_pick_marshals_dialog_to_winforms_sta_thread(monkeypatch):
    invoked = []

    class FakeNative:
        InvokeRequired = True

        def Invoke(self, action):
            invoked.append(action)
            action()

    monkeypatch.setitem(sys.modules, "System", SimpleNamespace(Action=lambda fn: fn))
    window = FakeWindow(("F:\\课件\\第1章.pdf",), native=FakeNative())
    api = desktop.DesktopApi(FakeApp(window))
    assert api.pick("file", "documents") == ["F:\\课件\\第1章.pdf"]
    assert api.pick("folder") == ["F:\\课件\\第1章.pdf"]
    assert len(invoked) == 2


def test_open_path_only_opens_existing_folders(tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(desktop.os, "startfile", opened.append, raising=False)
    program = tmp_path / "程序.exe"
    program.write_bytes(b"MZ")
    api = desktop.DesktopApi(FakeApp())
    assert not api.open_path(str(program))  # 不打开文件，免得运行程序
    assert not api.open_path(str(tmp_path / "没有")) and not api.open_path("相对路径")
    assert api.open_path(str(tmp_path)) and opened == [tmp_path]


def test_first_run_creates_or_opens_a_library(tmp_path):
    app = FakeApp(FakeWindow())
    api = desktop.DesktopApi(app)
    assert api.default_home() == str(apphome.default_home())
    assert "完整的文件夹位置" in api.use_home("相对路径", True)["error"]
    assert "找不到 config.toml" in api.use_home(str(tmp_path / "空的"), False)["error"]
    home = tmp_path / "我的书库"
    assert api.use_home(f"  {home}  ", True) == {"error": ""}
    assert (home / "config.toml").is_file() and (home / "data").is_dir()
    assert apphome.saved_home() == home.resolve()
    assert api.use_home(str(home), False) == {"error": ""}
    assert app.opened == [(home / "config.toml", True), (home / "config.toml", False)]  # 新建的先到设置页
    failing = desktop.DesktopApi(FakeApp(FakeWindow(), error=RuntimeError("书架的网页服务没能启动")))
    assert failing.use_home(str(home), False) == {"error": "书架的网页服务没能启动"}


def test_open_library_defers_navigation_until_after_return_and_run_uses_persistent_storage(tmp_path, monkeypatch):
    app = desktop.DesktopApp()
    app.window = FakeWindow()
    monkeypatch.setattr(app, "start_server", lambda config: "http://127.0.0.1:19999/")
    app.open_library(tmp_path / "config.toml", welcome=True)
    assert app.window.loaded_urls == []  # 先让 use_home 返回给首次设置页，再异步跳转
    assert app.window.loaded_event.wait(timeout=2)
    assert app.window.loaded_urls == ["http://127.0.0.1:19999/settings?welcome=1"]

    started = {}
    monkeypatch.setattr(apphome, "settings_file", lambda: tmp_path / "appdata" / "settings.json")
    monkeypatch.setattr(webview, "create_window", lambda *args, **kwargs: FakeWindow())
    monkeypatch.setattr(webview, "start", lambda **kwargs: started.update(kwargs))
    desktop.DesktopApp().run(None)
    assert started["private_mode"] is False
    assert started["storage_path"] == str(tmp_path / "appdata" / "webview")


def test_setup_page_and_find_library(tmp_path, monkeypatch, example_config):
    html = desktop.setup_page()
    assert "就放这里，开始用" in html and "打开以前的书架" in html and "--page:" in html  # 样式直接嵌入
    assert str(apphome.default_home()) in html
    empty = tmp_path / "别处"
    empty.mkdir()
    monkeypatch.chdir(empty)
    assert desktop.find_library() is None  # 没有书库：先显示首次设置
    assert desktop.find_library(example_config) == example_config.resolve()


def test_server_thread_serves_and_close_asks_about_jobs(example_config, monkeypatch, capsys):
    cfg = load_config(example_config)
    app = desktop.DesktopApp()
    assert app.confirm_close()  # 还没打开书库
    server = desktop.ServerThread(create_app(cfg))
    assert server.server.config.get_loop_factory() is asyncio.SelectorEventLoop
    app.server = server
    url = server.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 不走系统代理
    with opener.open(url, timeout=10) as response:
        assert response.status == 200 and "课程书架" in response.read().decode("utf-8")
    # 模拟 WebView2 导航或关窗时强制 RST 断开本机连接，不应触发 Proactor 的 WinError 10054 噪音
    port = server.socket.getsockname()[1]
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        raw.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        raw.recv(64)
        raw.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh", 1, 0))
    assert app.confirm_close()  # 没有后台任务时直接关
    with Library(cfg.data_dir / "lecture.db") as library:
        JobStore(library).add(library.add_course("病毒学", CourseSettings()), "rebuild", {})
    questions = []
    monkeypatch.setattr(desktop, "ask", lambda message: questions.append(message) or False)
    assert not app.confirm_close() and "还有 1 件事没有做完" in questions[0] and "全部接着做" in questions[0]
    server.stop()
    assert not server.thread.is_alive()
    assert "ConnectionResetError" not in capsys.readouterr().err
    with Library(cfg.data_dir / "lecture.db") as library:
        store = JobStore(library)
        assert store.active_jobs() == [] and "软件关掉时还没做完" in store.paused_jobs()[0].progress  # 没做完的任务标为已暂停


@pytest.mark.parametrize(("versions", "expected"), [({}, False), ({"HKLM": "0.0.0.0"}, False),
                                                    ({"HKCU": "141.0.3537.71"}, True)])
def test_webview2_detection(monkeypatch, versions, expected):
    keys = {"HKLM": 1, "HKCU": 2}

    class Key:
        def __init__(self, name):
            self.name = name

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def open_key(root, path):
        name = "HKCU" if root == keys["HKCU"] else "HKLM"
        if name not in versions or "WOW6432Node" not in path and name == "HKLM":
            raise OSError("没有这个注册表项")
        return Key(name)

    fake = SimpleNamespace(HKEY_LOCAL_MACHINE=keys["HKLM"], HKEY_CURRENT_USER=keys["HKCU"], OpenKey=open_key,
                           QueryValueEx=lambda key, name: (versions[key.name], 1))
    monkeypatch.setitem(sys.modules, "winreg", fake)
    assert desktop.has_webview2() is expected


@pytest.mark.parametrize("theme", desktop.ROOMS)
def test_window_colours_are_the_ones_of_the_shelf(theme):
    """网页画出来之前的底色和首页的底色一样，不会先闪一下别的颜色。"""
    css = (Path(desktop.__file__).parent / "web" / "static" / "shell.css").read_text(encoding="utf-8")
    block = css.split(f'[data-theme="{theme}"] {{', 1)[1].split("}", 1)[0]
    assert f"--room: {desktop.ROOMS[theme].lower()};" in block
    assert set(desktop.ROOMS) == {*NIGHT, *DAY}


@pytest.mark.parametrize(("kept", "in_dark", "in_light"), [
    (None, "night", "mono"),  # 没选过：Windows 深浅对应的默认那套
    (Theme(night="aurora", day="paper"), "aurora", "paper"),  # 跟着 Windows 换：各用他挑的那套
    (Theme(night="night", day="paper", chosen="paper"), "paper", "paper"),  # 不跟着换：Windows 是深色也不先黑一下
    (Theme(night="academy", day="mono", chosen="academy"), "academy", "academy"),
    (Theme(night="以前有过的", day="", chosen=""), "night", "mono"),
])
def test_window_opens_with_the_theme_the_user_picked(tmp_path, monkeypatch, kept, in_dark, in_light):
    if kept:
        save_theme(tmp_path, kept)
    for dark, theme in ((True, in_dark), (False, in_light)):
        monkeypatch.setattr(desktop, "windows_is_dark", lambda dark=dark: dark)
        assert desktop.window_background(tmp_path) == desktop.ROOMS[theme]
        assert desktop.window_background() == desktop.ROOMS["night" if dark else "mono"]  # 首次设置，还没有书库
    (tmp_path / STATE_FILE).write_text("{坏了", encoding="utf-8")
    assert desktop.window_background(tmp_path) == desktop.ROOMS["mono"]


def test_the_window_is_created_with_that_colour(tmp_path, monkeypatch):
    save_theme(tmp_path, Theme(night="night", day="paper", chosen="paper"))
    app, made = desktop.DesktopApp(), {}

    def start_server(config):
        app.server = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(cfg=SimpleNamespace(data_dir=tmp_path))),
                                     stop=lambda: None)
        return "http://127.0.0.1:19999/"

    monkeypatch.setattr(app, "start_server", start_server)
    monkeypatch.setattr(desktop, "windows_is_dark", lambda: True)
    monkeypatch.setattr(apphome, "settings_file", lambda: tmp_path / "appdata" / "settings.json")
    monkeypatch.setattr(webview, "create_window", lambda *args, **options: made.update(options) or FakeWindow())
    monkeypatch.setattr(webview, "start", lambda **kwargs: None)
    app.run(tmp_path / "config.toml")
    assert made["background_color"] == desktop.ROOMS["paper"]
