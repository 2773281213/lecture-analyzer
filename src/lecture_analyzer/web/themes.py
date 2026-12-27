"""界面配色：六套，晚上用的三套、白天用的三套，各挑一套；布局完全相同。字体和字号见 looks.py。

样式表里每套是一组 CSS 变量，由 <html> 上的 data-theme（六个编号）和 data-tone（dark / light）决定。
选择记在 Cookie 里，由页面脚本写入、这里读出，服务端渲染时直接带上，打开页面不会先闪一下别的颜色。
Cookie 只认主机不认端口：桌面程序每次启动端口不同，选择也能记住（WebView2 用固定的存储目录）。

- lec_theme：最近一次点的那一套，不跟着 Windows 换时就一直用它；
- lec_night、lec_day：晚上、白天各用哪一套。没有记过时从 lec_theme 接过来（以前只有这一个）；
- lec_autodark：跟着 Windows 变深变浅，默认开；
- lec_evidence：考前报告、提问两页是否显示出处（老师原话、出处清单、生成信息），默认关；
- lec_report_view：考前报告看详细要点还是考前速记（`full` / `brief`），由报告页的「详细｜速记」写入，默认详细。
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request

from ..ui_state import Theme, save_theme

# 编号不能改：用户的选择按编号记着。同一组里排在最前面的是默认
THEMES: list[dict[str, Any]] = [
    {"id": "night", "name": "夜读", "dark": True},
    {"id": "academy", "name": "书院", "dark": True},
    {"id": "aurora", "name": "极光", "dark": True},
    {"id": "mono", "name": "素白", "dark": False},
    {"id": "paper", "name": "纸墨", "dark": False},
    {"id": "fluent", "name": "云母", "dark": False},
]
NIGHT = [theme["id"] for theme in THEMES if theme["dark"]]
DAY = [theme["id"] for theme in THEMES if not theme["dark"]]


def ui_prefs(request: Request) -> dict[str, Any]:
    """这次请求的界面偏好（来自 Cookie，取值不认识时用默认值）。

    theme 是服务端先写上的那一套；跟着 Windows 换时，页面开头的脚本会按现在的深浅换成 night 或 day。
    """
    cookies = request.cookies
    chosen = cookies.get("lec_theme", "")
    night = _pick(NIGHT, cookies.get("lec_night", ""), chosen)
    day = _pick(DAY, cookies.get("lec_day", ""), chosen)
    follow = cookies.get("lec_autodark", "1") != "0" or chosen not in NIGHT + DAY
    theme = night if follow else chosen
    return {
        "theme": theme, "tone": "dark" if theme in NIGHT else "light", "night": night, "day": day, "follow": follow,
        "evidence": cookies.get("lec_evidence") == "1",
        "report_view": "brief" if cookies.get("lec_report_view") == "brief" else "full",
    }


def keep_theme(request: Request) -> None:
    """把这次请求带来的配色在书库里抄一份，下次开窗口时底色就用它（desktop.window_background）。

    没选过的不抄；和上次一样就不写文件，写不进去也不要紧，只是下次打开会先闪一下。
    """
    if "lec_theme" in request.cookies:
        prefs = ui_prefs(request)
        save_theme(request.app.state.cfg.data_dir, Theme(prefs["night"], prefs["day"], "" if prefs["follow"] else prefs["theme"]))


def _pick(options: list[str], *wanted: str) -> str:
    return next((theme for theme in wanted if theme in options), options[0])
