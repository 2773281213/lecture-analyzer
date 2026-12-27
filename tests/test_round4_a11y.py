"""第四/五轮第 4 组：可访问性与上手（A11Y-1/2/3、J-3、J-5）。

对比度测试的算法（WCAG 2.1）：
- 半透明背景先按 alpha 合成到主题的 --bg 上：c = fg * a + bg * (1 - a)，得到实际看到的颜色；
- 再按相对亮度 L = 0.2126R + 0.7152G + 0.0722B（各通道先做 sRGB 线性化）计算
  对比度 (L_light + 0.05) / (L_dark + 0.05)。
"""

from __future__ import annotations

import html
import re
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from lecture_analyzer import config_edit, desktop, lecture_batch
from lecture_analyzer.cli import app as cli_app
from lecture_analyzer.asr.base import Segment
from lecture_analyzer.config import load_config
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.library import Library, LibraryError
from lecture_analyzer.render import render_srt, render_vtt
from lecture_analyzer.web import create_app
from lecture_analyzer.web.covers import COVERS
from lecture_analyzer.web.themes import NIGHT, THEMES

from .conftest import REPO_ROOT
from .test_pipeline_run import _run
from .test_web import BASE, _post

SHELL_CSS = (REPO_ROOT / "src/lecture_analyzer/web/static/shell.css").read_text(encoding="utf-8")
SHELL_JS = (REPO_ROOT / "src/lecture_analyzer/web/static/shell.js").read_text(encoding="utf-8")
COVERS_CSS = (REPO_ROOT / "src/lecture_analyzer/web/static/covers.css").read_text(encoding="utf-8")
ALL_CSS = "\n".join(path.read_text(encoding="utf-8") for path in sorted((REPO_ROOT / "src/lecture_analyzer/web/static").glob("*.css")))
LECTURE_TEMPLATE = (REPO_ROOT / "src/lecture_analyzer/web/templates/lecture.html").read_text(encoding="utf-8")
LAYOUT_TEMPLATE = (REPO_ROOT / "src/lecture_analyzer/web/templates/layout.html").read_text(encoding="utf-8")
HEAD_TEMPLATE = (REPO_ROOT / "src/lecture_analyzer/web/templates/_head.html").read_text(encoding="utf-8")
READER_JS = (REPO_ROOT / "src/lecture_analyzer/web/static/reader.js").read_text(encoding="utf-8")


class RecordingRunner:
    """只记下提交的任务，不执行（网页接口测试用）。"""

    def __init__(self) -> None:
        self.submitted: list[int] = []

    def start(self) -> None:
        pass

    def submit(self, job_id: int) -> None:
        self.submitted.append(job_id)

    def cancel(self, job_id: int) -> bool:
        return False

    def shutdown(self) -> None:
        pass


def _client(env) -> TestClient:
    app = create_app(env.cfg)
    app.state.jobs = RecordingRunner()
    return TestClient(app, base_url=BASE, follow_redirects=False)


# ---------- A11Y-1：桌面窗口按工作区自适应 ----------


@pytest.mark.parametrize(
    ("work_area", "saved", "expected"),
    [
        # 1920×1080、任务栏 48px；默认 1280×860 不超出 90%
        ((0, 0, 1920, 1040), None, (1280, 860, 320, 90, 720, 480)),
        # 1080p @150%：逻辑工作区 1280×672，窗口必须收进工作区
        ((0, 0, 1280, 672), None, (1152, 604, 64, 34, 720, 480)),
        # 1366×768 @125%：逻辑工作区 1092×614
        ((0, 0, 1092, 614), None, (982, 552, 55, 31, 720, 480)),
        # 记住的尺寸比默认小：尊重它，仍然居中
        ((0, 0, 1920, 1040), (1100, 700), (1100, 700, 410, 170, 720, 480)),
        # 记住的尺寸超出当前工作区：夹到工作区内
        ((0, 0, 1280, 672), (1800, 1000), (1280, 672, 0, 0, 720, 480)),
        # 记住的尺寸小于最小尺寸：按最小尺寸
        ((0, 0, 1920, 1040), (600, 400), (720, 480, 600, 280, 720, 480)),
        # 工作区比最小尺寸还小：最小尺寸也不超出工作区
        ((0, 0, 640, 480), None, (640, 480, 0, 0, 640, 480)),
    ],
)
def test_compute_window_geometry(work_area, saved, expected):
    geometry = desktop.compute_window_geometry(work_area, saved_size=saved)
    assert (geometry["width"], geometry["height"], geometry["x"], geometry["y"],
            geometry["min_width"], geometry["min_height"]) == expected


def test_compute_window_geometry_without_screen_info_uses_fixed_default():
    geometry = desktop.compute_window_geometry(None)
    assert (geometry["width"], geometry["height"]) == (1280, 860)
    assert (geometry["min_width"], geometry["min_height"]) == (720, 480)
    assert geometry["x"] is None and geometry["y"] is None


@pytest.mark.parametrize(
    ("physical", "scale", "expected"),
    [
        ((0, 0, 1920, 1032), 1.5, (0, 0, 1280, 688)),
        ((0, 0, 1366, 728), 1.25, (0, 0, 1093, 582)),
        ((0, 0, 1280, 720), 1.0, (0, 0, 1280, 720)),
        ((-1920, 0, 1920, 1032), 1.5, (-1280, 0, 1280, 688)),
    ],
)
def test_logical_work_area_converts_dpi_scaled_pixels(physical, scale, expected):
    assert desktop.logical_work_area(physical, scale) == expected


def test_primary_work_area_falls_back_from_pywebview_to_windows(monkeypatch):
    calls = []

    def no_webview():
        calls.append("webview")
        raise RuntimeError("取不到 pywebview 的屏幕信息")

    def windows():
        calls.append("windows")
        return (0, 0, 1280, 672)

    monkeypatch.setattr(desktop, "_work_area_from_pywebview", no_webview)
    monkeypatch.setattr(desktop, "_work_area_from_windows", windows)
    assert desktop.primary_work_area() == (0, 0, 1280, 672)
    assert calls == ["webview", "windows"]

    monkeypatch.setattr(desktop, "_work_area_from_windows", lambda: (0, 0, 0, 0))
    assert desktop.primary_work_area() is None


def test_remember_window_size_round_trip(tmp_path, monkeypatch):
    settings = tmp_path / "appdata" / "settings.json"
    monkeypatch.setattr(desktop.apphome, "settings_file", lambda: settings)
    desktop.remember_window_size(1000, 700, maximized=True)
    assert desktop.saved_window_size() == (1000, 700) and desktop.saved_window_maximized()
    desktop.remember_window_size(0, 100)  # 不合理的尺寸不写
    assert desktop.saved_window_size() == (1000, 700) and desktop.saved_window_maximized()


# ---------- A11Y-2：主题对比度、字号与键盘可达性 ----------


def _declarations(body: str) -> dict[str, str]:
    return {f"--{key}": " ".join(value.split()) for key, value in re.findall(r"--([\w-]+)\s*:\s*([^;]+);", body)}


def _variables(theme: str, cover: str = "") -> dict[str, str]:
    """某套配色、翻开某本书时每个变量是什么：六套配色和默认值在 shell.css，封面在 covers.css。

    页面上这几样正好都写在一个属性上（data-theme、data-tone、data-cover），按样式表里的先后往上盖就行。
    """
    tone = "dark" if theme in NIGHT else "light"
    found: dict[str, str] = {}
    for css in (SHELL_CSS, COVERS_CSS):
        text = re.sub(r"/\*.*?\*/", "", css, flags=re.S).rsplit("@media print {\n", 1)[0]  # 打印时的变量不算
        for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", text):
            for part in (x.strip() for x in selector.rsplit(";", 1)[-1].split(",")):
                needs = dict(re.findall(r'\[data-(theme|tone|cover)(?:="(\w+)")?\]', part))
                bare = re.sub(r'\[data-(?:theme|tone|cover)(?:="\w+")?\]|:root|:scope', "", part).strip()
                if not bare and all(value in ("", have) and (name != "cover" or have) for name, value in needs.items()
                                    for have in [{"theme": theme, "tone": tone, "cover": cover}[name]]):
                    found.update(_declarations(body))
                    break
    return found


def _resolve(variables: dict[str, str], value: str, under: tuple[int, int, int] | None = None) -> tuple[int, int, int]:
    """把 var()、color-mix()、带透明度的颜色算成最后看到的颜色；under 是垫在底下的。"""
    for _ in range(9):
        value = re.sub(r"var\((--[\w-]+)\)", lambda found: variables[found.group(1)], value)
    if mixed := re.fullmatch(r"color-mix\(in srgb, (.+?) ([\d.]+)%, (.+)\)", value):
        one, two, part = _resolve(variables, mixed.group(1)), _resolve(variables, mixed.group(3)), float(mixed.group(2)) / 100
        return tuple(round(x * part + y * (1 - part)) for x, y in zip(one, two))  # type: ignore[return-value]
    if found := re.fullmatch(r"rgb\((\d+) (\d+) (\d+) / ([\d.]+)\)", value):
        value = f"rgba({found[1]}, {found[2]}, {found[3]}, {float(found[4])})"
    color = _parse_color(value)
    assert color[3] == 255 or under is not None, value
    return _flatten(color, under or (0, 0, 0))


def _parse_color(value: str) -> tuple[int, int, int, int]:
    text = value.strip().lower()
    if text == "transparent":
        return (0, 0, 0, 0)
    if text.startswith("#"):
        digits = text[1:]
        if len(digits) == 3:
            return tuple(int(ch * 2, 16) for ch in digits) + (255,)  # type: ignore[return-value]
        if len(digits) == 6:
            return tuple(int(digits[i:i + 2], 16) for i in (0, 2, 4)) + (255,)
        if len(digits) == 8:
            return tuple(int(digits[i:i + 2], 16) for i in (0, 2, 4, 6))
    found = re.fullmatch(r"rgba?\(([^)]+)\)", text)
    if found:
        parts = [part.strip() for part in found.group(1).split(",")]
        assert len(parts) in (3, 4), value
        channels = [int(float(part)) for part in parts[:3]]
        alpha = round(float(parts[3]) * 255) if len(parts) == 4 else 255
        return (*channels, alpha)
    raise AssertionError(f"看不懂的颜色：{value}")


def _flatten(color: tuple[int, int, int, int], background: tuple[int, int, int]) -> tuple[int, int, int]:
    alpha = color[3] / 255
    return tuple(round(color[i] * alpha + background[i] * (1 - alpha)) for i in range(3))


def _luminance(color: tuple[int, int, int]) -> float:
    def linear(value: int) -> float:
        channel = value / 255
        return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4

    red, green, blue = (linear(value) for value in color)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast(foreground: tuple[int, int, int], background: tuple[int, int, int]) -> float:
    one, two = _luminance(foreground), _luminance(background)
    lighter, darker = max(one, two), min(one, two)
    return (lighter + 0.05) / (darker + 0.05)


THEME_IDS = [theme["id"] for theme in THEMES]


def _color_pairs() -> dict[tuple[str, str], str]:
    """所有样式表里，同一条规则同时写了文字颜色和底色的，都要够清楚：{(文字变量, 底色变量): 选择器}。"""
    pairs: dict[tuple[str, str], str] = {}
    for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", re.sub(r"/\*.*?\*/", "", ALL_CSS, flags=re.S)):
        text = re.search(r"(?<![\w-])color:\s*var\((--[\w-]+)\)", body)
        ground = re.search(r"background(?:-color)?:\s*var\((--[\w-]+)\)\s*(?:!important\s*)?(?:;|$)", body)
        if text and ground and selector.strip() != "button.check":  # 没勾上时对勾就是看不见的
            pairs[text.group(1), ground.group(1)] = selector.strip()
    assert len(pairs) >= 8
    return pairs


# 文字和它会落在哪些底色上。书页、屋里、搁板、垫起来的一块、输入框；封面和腰带；书名签；荧光笔；提示条
GROUNDS = ("--room", "--page", "--raise", "--hover", "--field", "--plank")
TEXT_ON = {
    "--text": GROUNDS, "--text-2": GROUNDS, "--text-3": GROUNDS, "--bad": ("--page", "--hover", "--raise"),
    "--go-on": ("--go", "--go-press"), "--page": ("--text",), "--on-cover": ("--cover", "--deep"),
    "--slip-on": ("--slip",), "--mark-on": ("--mark", "--mark-edge"),
    "--go": ("--page", "--hover"),  # 抽屉里「开着」这种字
}


@pytest.mark.parametrize("theme", THEME_IDS)
@pytest.mark.parametrize("cover", ["", *COVERS])
def test_every_text_is_readable_in_every_theme_and_book(theme, cover):
    """六套配色 × 每本书的颜色（和课外的页面）× 文字和底色的每一对，都不低于 WCAG AA 的 4.5:1。"""
    variables = _variables(theme, cover)
    pairs = {(text, ground): "明细" for text, grounds in TEXT_ON.items() for ground in grounds} | _color_pairs()
    checked = 0
    for (text, ground), where in pairs.items():
        if not cover and {text, ground} & {"--cover", "--deep"}:
            continue
        background = _resolve(variables, f"var({ground})")
        ratio = _contrast(_resolve(variables, f"var({text})"), background)
        assert ratio >= 4.5, f"{theme} 的 {text} 在 {ground} 上（{where}）只有 {ratio:.2f}:1"
        checked += 1
    assert checked >= 28
    if cover:  # 腰带上的小字是半透明的白
        soft = re.search(r"\.obi \.where \{[^}]*color: ([^;]+);", ALL_CSS).group(1)
        deep = _resolve(variables, "var(--deep)")
        assert _contrast(_resolve(variables, soft, deep), deep) >= 4.5


@pytest.mark.parametrize("theme", THEME_IDS)
def test_things_to_click_have_a_visible_edge(theme):
    """描边按钮、输入框、开关的边，和旁边的底色至少 3:1。"""
    variables = _variables(theme)
    for ground in ("--page", "--room", "--hover", "--field"):
        ratio = _contrast(_resolve(variables, "var(--edge)"), _resolve(variables, f"var({ground})"))
        assert ratio >= 3, f"{theme} 的描边在 {ground} 上只有 {ratio:.2f}:1"


def test_links_are_underlined():
    """能点的文字要看得出来：不靠颜色，一律有下划线；后面的样式不能再把线去掉。"""
    assert re.search(r"p a:not\(\[class\]\), \.link \{ text-decoration: underline;", SHELL_CSS)
    # 折着的那一行、听原话的时间也一样
    assert re.search(r"\.fold > summary \{[^}]*text-decoration: underline", SHELL_CSS)
    assert re.search(r"\.dock :is\(\.time, \.place a\) \{[^}]*text-decoration: underline", SHELL_CSS)
    for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", re.sub(r"/\*.*?\*/", "", ALL_CSS, flags=re.S)):
        if re.search(r"text-decoration(?:-line)?:\s*none", body):
            assert not re.search(r"(?:\.link|\.time|\.plain)(?![\w-])(?!\))", selector), selector


@pytest.mark.parametrize("theme", THEME_IDS)
@pytest.mark.parametrize("cover", ["", *COVERS])
def test_cells_differ_without_colour(theme, cover):
    """不靠颜色也分得出：细格子里看过的和没看过的，深浅差得开（哪套配色、哪本书都是）。"""
    variables = _variables(theme, cover)
    seen, unseen = (_resolve(variables, f"var({name})") for name in ("--go", "--line"))
    assert _contrast(seen, unseen) >= 3, f"{_contrast(seen, unseen):.2f}"
    assert ".cells i.on { background: var(--cell-on, var(--go)); }" in SHELL_CSS and "background: var(--cell, var(--line))" in SHELL_CSS


def test_contrast_helper_composites_translucent_backgrounds():
    background = _flatten(_parse_color("rgba(255, 255, 255, .5)"), (0, 0, 0))
    assert background == (128, 128, 128)
    assert _contrast((0, 0, 0), background) > 5


def test_font_size_preference_and_reduced_motion_are_wired(m1_env):
    from lecture_analyzer.looks import SIZES

    # 样式表里的档位和 looks.SIZES 一致，见 test_looks
    assert "font-size: calc(16px * var(--zoom))" in SHELL_CSS and "html:root[data-theme]" in SHELL_CSS
    assert "@media (prefers-reduced-motion: reduce)" in SHELL_CSS
    assert "data-font-size" in HEAD_TEMPLATE  # 服务端直接写在 <html> 上，页面不会先按标准字号画一遍
    client = _client(m1_env)
    for url in ("/", "/settings"):
        page = client.get(url).text
        for level in SIZES:
            assert f'data-set-size="{level}"' in page
    assert "lec_font_size" in SHELL_JS and "localStorage" in SHELL_JS  # 旧版本记在浏览器里的字号搬过来一次


def test_skip_link_and_transcript_keyboard_access():
    assert 'class="skip" href="#main"' in LAYOUT_TEMPLATE
    templates = REPO_ROOT / "src/lecture_analyzer/web/templates"
    pages = [path for path in templates.glob("*.html") if '{% extends "layout.html" %}' in path.read_text(encoding="utf-8")]
    assert len(pages) >= 14
    for path in pages:  # 每一页的正文都接得住「跳到正文」
        assert re.search(r'<main [^>]*id="main"[^>]*tabindex="-1"', path.read_text(encoding="utf-8")), path.name
    assert re.search(r'<li class="ln[^>]*data-t="\{\{ s.start_ms \}\}"\{% if playable %\} tabindex="0"', LECTURE_TEMPLATE)
    assert "Enter" in READER_JS and "#transcript .ln" in READER_JS


# ---------- A11Y-3：WebVTT 字幕 ----------


def test_render_vtt_format_escaping_and_blank_lines():
    text = render_vtt([Segment(0, 1000, "a < b & c > d"), Segment(1000, 2500, "下一句")])
    assert text.startswith("WEBVTT\n\n")
    assert "1\n00:00:00.000 --> 00:00:01.000\na &lt; b &amp; c &gt; d" in text
    assert "2\n00:00:01.000 --> 00:00:02.500\n下一句" in text
    assert "," not in text.split("\n")[3]  # 时间码用点，不用逗号
    assert "\n\n2\n" in text


def test_render_vtt_offsets_and_clips_to_part():
    segments = [Segment(0, 1000, "第一节"), Segment(20_000, 21_000, "第二节")]
    text = render_vtt(segments, offset_ms=20_000, duration_ms=5_000)
    assert "00:00:00.000 --> 00:00:01.000\n第二节" in text
    assert "第一节" not in text


def test_vtt_endpoint_and_rfc5987_filename(m1_env):
    _run(m1_env)
    client = _client(m1_env)
    response = client.get(f"/lectures/{m1_env.lecture_id}/vtt")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/vtt")
    assert "filename*=UTF-8''" + quote("药理学-第03讲-转写.vtt") in response.headers["content-disposition"]
    assert response.text.startswith("WEBVTT\n\n")
    assert "00:00:00.000 --> 00:00:01.000" in response.text

    assert client.get("/lectures/999999/vtt").status_code == 404
    assert client.get(f"/lectures/{m1_env.lecture_id}/vtt?part=2").status_code == 404
    assert client.get(f"/lectures/{m1_env.lecture_id}/vtt?part=0").status_code == 404


def test_vtt_part_offsets_and_player_track(m1_env):
    _run(m1_env)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        library.set_part_duration(m1_env.lecture_id, 1, 2_000)
        library.add_part(m1_env.lecture_id, m1_env.media)
        library.set_part_duration(m1_env.lecture_id, 2, 5_000)
        library.replace_segments(m1_env.lecture_id, [Segment(0, 1_000, "第一节"), Segment(2_500, 3_000, "第二节")])
    client = _client(m1_env)
    response = client.get(f"/lectures/{m1_env.lecture_id}/vtt?part=2")
    assert response.status_code == 200
    assert "00:00:00.500 --> 00:00:01.000\n第二节" in response.text
    assert "第一节" not in response.text
    assert "filename*=UTF-8''" + quote("药理学-第03讲-第2节-转写.vtt") in response.headers["content-disposition"]

    # 音频讲不挂字幕；视频讲挂默认字幕轨
    assert "<track" not in client.get(f"/lectures/{m1_env.lecture_id}").text.split('id="player"', 1)[1].split(">", 1)[0]
    video = m1_env.tmp_path / "第9讲.mp4"
    video.write_bytes(b"fake")
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        lecture = library.add_lecture(library.course_by_id(m1_env.course_id), 9, [video])
        library.set_part_duration(lecture.id, 1, 2_000)
        library.replace_segments(lecture.id, [Segment(0, 1_000, "第一句")])
    page = client.get(f"/lectures/{lecture.id}").text
    assert '<track kind="subtitles" srclang="zh" label="老师的话" default' in page
    assert f'/lectures/{lecture.id}/vtt?part=1' in page


def test_picture_is_folded_until_asked_for():
    """播放器挪到页面底部的一条，不用再收起；录像画面默认收着，点「看画面」才占地方。"""
    assert 'id="show-screen" aria-expanded="false" aria-controls="screen"' in LECTURE_TEMPLATE
    assert '<div class="screen" id="screen" hidden>' in LECTURE_TEMPLATE
    assert 'setAttribute("aria-expanded"' in READER_JS
    assert "vttBase" in READER_JS and "?part=" in READER_JS  # 多节切换时同步字幕


# ---------- J-3：批量添加多讲 ----------


def test_plan_batch_lectures_groups_common_part_names():
    rows = lecture_batch.plan_batch_lectures(
        [Path("第3讲-2.mp4"), Path("第3讲-1.mp4"), Path("第4讲.mp4")], next_seq=5)
    assert [(row.seq, [path.name for path in row.files]) for row in rows] == [
        (3, ["第3讲-1.mp4", "第3讲-2.mp4"]),
        (4, ["第4讲.mp4"]),
    ]


def test_plan_batch_lectures_handles_number_and_l_prefixes():
    rows = lecture_batch.plan_batch_lectures(
        [Path("3-2.mp4"), Path("3-1.mp4"), Path("1.mp4"), Path("L05_part2.mp4"), Path("L05_part1.mp4")],
        next_seq=1)
    assert [(row.seq, [path.name for path in row.files]) for row in rows] == [
        (1, ["1.mp4"]),
        (3, ["3-1.mp4", "3-2.mp4"]),
        (5, ["L05_part1.mp4", "L05_part2.mp4"]),
    ]


def test_plan_batch_lectures_natural_order_chinese_numbers_and_conflicts():
    rows = lecture_batch.plan_batch_lectures(
        [Path("第10讲.mp4"), Path("第三讲-2.mp4"), Path("第三讲-1.mp4")], next_seq=7, existing_seqs={3})
    assert [(row.seq, [path.name for path in row.files], row.conflict) for row in rows] == [
        (3, ["第三讲-1.mp4", "第三讲-2.mp4"], True),
        (10, ["第10讲.mp4"], False),
    ]


def test_plan_batch_lectures_uses_parent_folder_as_lecture():
    rows = lecture_batch.plan_batch_lectures(
        [Path("第3讲") / "2.mp4", Path("第3讲") / "1.mp4", Path("杂项") / "a.mp4"], next_seq=1)
    assert [(row.seq, [path.name for path in row.files]) for row in rows] == [
        (3, ["1.mp4", "2.mp4"]),
        (4, ["a.mp4"]),
    ]


def test_plan_batch_lectures_plain_files_keep_natural_order():
    rows = lecture_batch.plan_batch_lectures([Path("b.mkv"), Path("a.mp4"), Path("c.wav")], next_seq=3)
    assert [(row.seq, [path.name for path in row.files]) for row in rows] == [
        (3, ["a.mp4"]), (4, ["b.mkv"]), (5, ["c.wav"]),
    ]


def test_batch_preview_and_confirm_create_grouped_lectures(m1_env, tmp_path):
    media = [tmp_path / "第4讲-1.mp4", tmp_path / "第4讲-2.mp4", tmp_path / "第5讲.mp4"]
    for path in media:
        path.write_bytes(b"fake")
    client = _client(m1_env)
    preview = _post(client, f"/courses/{m1_env.course_id}/lectures/batch/preview",
                    paths="\n".join(str(path) for path in media), kind="normal", run="0")
    assert preview.status_code == 200
    assert "<h1>看看分得对不对</h1>" in preview.text and "加进去 2 讲" in preview.text
    assert 'name="seq0" value="4"' in preview.text and 'name="seq1" value="5"' in preview.text
    assert "第4讲-1.mp4" in preview.text and "第4讲-2.mp4" in preview.text
    assert preview.text.count('name="files0"') == 2 and preview.text.count('name="files1"') == 1
    assert 'name="include0"' in preview.text and 'name="include1"' in preview.text

    created = _post(
        client, f"/courses/{m1_env.course_id}/lectures/batch", row_count="2", kind="normal", date="", run="0",
        include0="1", seq0="4", title0="", files0=[str(media[0]), str(media[1])],
        include1="1", seq1="5", title1="第五讲标题", files1=[str(media[2])],
    )
    assert created.status_code == 303
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        lectures = library.lectures(library.course_by_id(m1_env.course_id))
    by_seq = {lecture.seq: lecture for lecture in lectures}
    assert [Path(part.media_path).name for part in by_seq[4].parts] == ["第4讲-1.mp4", "第4讲-2.mp4"]
    assert [Path(part.media_path).name for part in by_seq[5].parts] == ["第5讲.mp4"]
    assert by_seq[5].title == "第五讲标题"


def test_batch_preview_marks_conflict_and_confirm_refuses(m1_env, tmp_path):
    media = tmp_path / "第3讲-1.mp4"
    media.write_bytes(b"fake")
    client = _client(m1_env)
    preview = _post(client, f"/courses/{m1_env.course_id}/lectures/batch/preview",
                    paths=str(media), kind="normal", run="0")
    assert preview.status_code == 200 and "已存在第 3 讲" in preview.text

    refused = _post(client, f"/courses/{m1_env.course_id}/lectures/batch", row_count="1", kind="normal", date="", run="0",
                    include0="1", seq0="3", title0="", files0=[str(media)])
    assert refused.status_code == 400 and "已有第 3 讲" in refused.text
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        assert not any(Path(part.media_path).name == media.name
                       for lecture in library.lectures(library.course_by_id(m1_env.course_id))
                       for part in lecture.parts)


# ---------- J-5：设置页切换 Gemini 接入方式 ----------


def test_gemini_access_switch_preserves_comments_and_is_idempotent(example_config):
    cfg = load_config(example_config)
    original = example_config.read_text(encoding="utf-8")
    assert 'adapter = "openai_compat"' in original and "[models.gemini.options]" in original

    official, _cleared = config_edit.set_gemini_access(cfg, "gemini", "official")
    official_text = example_config.read_text(encoding="utf-8")
    assert 'adapter = "gemini"' in official_text and 'structured = "native"' in official_text
    assert "[models.gemini.options]" in official_text  # 只删 stream，保留表（可能还有用户注释）
    assert "stream" not in official.profile("gemini").options
    assert "# 用 `lec models --remote gemini` 查到型号后填写" in official_text  # 注释保留
    assert official.profile("gemini").adapter == "gemini"
    assert official.profile("gpt").adapter == "openai_compat"  # 其他档案不受影响

    relay, _cleared = config_edit.set_gemini_access(official, "gemini", "relay")
    relay_text = example_config.read_text(encoding="utf-8")
    assert 'adapter = "openai_compat"' in relay_text and 'structured = "json_object"' in relay_text
    assert "[models.gemini.options]" in relay_text and "stream = true" in relay_text
    assert "# 流式请求：中转站前面有 Cloudflare 时" in relay_text  # 注释也恢复
    assert relay.profile("gemini").options.get("stream") is True

    official_again, _cleared = config_edit.set_gemini_access(relay, "gemini", "official")
    assert example_config.read_text(encoding="utf-8") == official_text
    config_edit.set_gemini_access(official_again, "gemini", "relay")
    assert example_config.read_text(encoding="utf-8") == relay_text
    with pytest.raises(ValueError):
        config_edit.set_gemini_access(official, "deepseek", "official")


def test_gemini_official_clears_address_binding_but_keeps_dotenv(example_config, monkeypatch):
    """C-13：切回官方时删档案的 base_url / base_url_env，解除地址绑定；.env 的值不动。"""
    import tomllib

    env_file = example_config.parent / ".env"
    env_file.write_text("GEMINI_BASE_URL=https://relay.example/v1\n", encoding="utf-8")
    monkeypatch.setenv("GEMINI_BASE_URL", "https://relay.example/v1")
    monkeypatch.delenv("GOOGLE_GEMINI_BASE_URL", raising=False)
    cfg = load_config(example_config)
    updated, cleared = config_edit.set_gemini_access(cfg, "gemini", "official")
    assert cleared == "https://relay.example/v1"
    gemini = tomllib.loads(example_config.read_text(encoding="utf-8"))["models"]["gemini"]
    assert gemini["adapter"] == "gemini" and gemini["structured"] == "native"
    assert "base_url" not in gemini and "base_url_env" not in gemini
    assert env_file.read_text(encoding="utf-8") == "GEMINI_BASE_URL=https://relay.example/v1\n"
    assert updated.profile("gemini").resolved_base_url() is None
    assert load_config(example_config).profile("gemini").resolved_base_url() is None


def test_gemini_official_route_warns_when_sdk_env_still_points_to_relay(example_config, monkeypatch):
    """C-13/D18：档案地址清了但 GOOGLE_GEMINI_BASE_URL 仍指向中转时，flash 明确提示且 request_url 仍是该地址。"""
    monkeypatch.setenv("GEMINI_BASE_URL", "https://relay.example/v1")
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", "https://sdk-relay.example/")
    client = TestClient(create_app(load_config(example_config)), base_url=BASE, follow_redirects=False)
    res = _post(client, "/settings/models/gemini/access", mode="official")
    assert res.status_code == 303
    page = client.get(res.headers["location"]).text
    assert "已清除中转地址 https://relay.example/v1" in page
    assert "GOOGLE_GEMINI_BASE_URL 仍指向 https://sdk-relay.example/" in page
    assert "直接连官方不起作用" in page
    reloaded = load_config(example_config).profile("gemini")
    assert reloaded.resolved_base_url() is None
    assert reloaded.request_url() == "https://sdk-relay.example/"


def test_settings_page_offers_gemini_access_mode(m1_env):
    client = _client(m1_env)
    page = client.get("/settings").text
    assert "官方还是中转站" in page
    assert "中转站（OpenAI 兼容 /v1）" in page and "Google 官方直连" in page
    response = _post(client, "/settings/models/gemini/access", mode="official")
    assert response.status_code == 303
    page = client.get(response.headers["location"]).text
    assert "已改成" in page and "要重新测一下能不能用" in page
    assert load_config(m1_env.cfg.root / "config.toml").profile("gemini").adapter == "gemini"
    bad = _post(client, "/settings/models/gemini/access", mode="unknown")
    assert bad.status_code == 400


def test_cli_lecture_add_without_seq_uses_next_number(example_config, tmp_path):
    runner = CliRunner()
    config = ["--config", str(example_config)]
    assert runner.invoke(cli_app, ["course", "add", "病毒学", *config]).exit_code == 0
    first = tmp_path / "1.mp4"
    second = tmp_path / "2.mp4"
    for path in (first, second):
        path.write_bytes(b"fake")
    added = runner.invoke(cli_app, ["lecture", "add", "病毒学", "--media", str(first), *config])
    assert added.exit_code == 0 and "第 1 讲" in added.output
    again = runner.invoke(cli_app, ["lecture", "add", "病毒学", "--media", str(second), *config])
    assert again.exit_code == 0 and "第 2 讲" in again.output


def test_batch_confirm_can_skip_unchecked_rows(m1_env, tmp_path):
    media = [tmp_path / "第6讲.mp4", tmp_path / "第7讲.mp4"]
    for path in media:
        path.write_bytes(b"fake")
    client = _client(m1_env)
    created = _post(client, f"/courses/{m1_env.course_id}/lectures/batch", row_count="2", kind="normal", date="", run="0",
                    include1="1", seq0="6", title0="", files0=[str(media[0])],
                    seq1="7", title1="", files1=[str(media[1])])
    assert created.status_code == 303
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        seqs = {lecture.seq for lecture in library.lectures(library.course_by_id(m1_env.course_id))}
    assert 6 not in seqs and 7 in seqs


# ---------- 统筹方审阅后的回归（H1~H14） ----------


def test_transcript_keydown_only_enter_keeps_global_space_shortcut():
    """H1/H9：句子上只处理 Enter；空格留给原有的播放/暂停快捷键。"""
    assert 'if (event.key !== "Enter") return;' in READER_JS
    assert 'event.key !== "Enter" && event.key !== " "' not in READER_JS
    assert 'event.code === "Space" || event.key === " "' in READER_JS


def test_track_switch_sets_mode_before_src_and_respects_user_choice():
    """H2：先设 mode 再换 src；用户关掉字幕后换节不强制打开。"""
    assert "subtitlesOff" in READER_JS
    assert 'textTrack.mode = "hidden"' in READER_JS
    assert READER_JS.index('textTrack.mode = "hidden"') < READER_JS.index('track.src =')
    assert 'textTrack.mode = subtitlesOff ? "disabled" : "showing"' in READER_JS


def test_plan_batch_lectures_does_not_group_date_names():
    """H3：09-01 / 9.8 / 26-09-01 这类日期不能当成“讲-节”。"""
    cases = [
        [Path("09-01.mp4"), Path("09-08.mp4"), Path("09-15.mp4"), Path("10-13.mp4")],
        [Path("9.1.mp4"), Path("9.8.mp4"), Path("9.15.mp4")],
        [Path("26-09-01.mp4"), Path("26-09-08.mp4")],
    ]
    for paths in cases:
        rows = lecture_batch.plan_batch_lectures(paths, next_seq=1)
        assert len(rows) == len(paths)
        assert [row.seq for row in rows] == list(range(1, len(paths) + 1))
        assert all(len(row.files) == 1 and row.lecture_no is None and not row.conflict for row in rows)


def test_plan_batch_lectures_requires_consecutive_parts_from_one():
    """H3：只有 1..N 连续节号才归为一讲的多节。"""
    grouped = lecture_batch.plan_batch_lectures([Path("3-2.mp4"), Path("3-1.mp4")], next_seq=1)
    assert len(grouped) == 1 and [path.name for path in grouped[0].files] == ["3-1.mp4", "3-2.mp4"]

    broken = lecture_batch.plan_batch_lectures([Path("3-2.mp4"), Path("3-3.mp4")], next_seq=1)
    assert [(row.seq, [path.name for path in row.files], row.lecture_no) for row in broken] == [
        (1, ["3-2.mp4"], None), (2, ["3-3.mp4"], None),
    ]
    single = lecture_batch.plan_batch_lectures([Path("3-2.mp4")], next_seq=1)
    assert len(single) == 1 and single[0].seq == 1 and single[0].lecture_no is None

    folder = lecture_batch.plan_batch_lectures(
        [Path("09-01") / "1.mp4", Path("09-01") / "2.mp4"], next_seq=1)
    assert len(folder) == 2 and all(row.lecture_no is None for row in folder)


def test_plan_batch_lectures_treats_nonpositive_numbers_as_unnumbered():
    """H4：第 0 讲 / Lecture 0 不能和第 1 讲撞成同一个 seq。"""
    rows = lecture_batch.plan_batch_lectures(
        [Path("第0讲 课程介绍.mp4"), Path("第1讲.mp4"), Path("第2讲.mp4")], next_seq=1)
    assert [(row.seq, [path.name for path in row.files]) for row in rows] == [
        (1, ["第1讲.mp4"]), (2, ["第2讲.mp4"]), (3, ["第0讲 课程介绍.mp4"]),
    ]
    assert not any(row.conflict for row in rows)
    cs50 = lecture_batch.plan_batch_lectures([Path("Lecture 0.mp4"), Path("Lecture 1.mp4")], next_seq=1)
    assert [(row.seq, [path.name for path in row.files]) for row in cs50] == [
        (1, ["Lecture 1.mp4"]), (2, ["Lecture 0.mp4"]),
    ]


def test_plan_batch_lectures_orders_chinese_part_suffixes():
    """H5：上/中/下、前/后要映射成 1/2/3、1/2。"""
    rows = lecture_batch.plan_batch_lectures(
        [Path("第3讲（下）.mp4"), Path("第3讲（上）.mp4"), Path("第3讲（中）.mp4")], next_seq=1)
    assert len(rows) == 1 and [path.name for path in rows[0].files] == [
        "第3讲（上）.mp4", "第3讲（中）.mp4", "第3讲（下）.mp4",
    ]
    two = lecture_batch.plan_batch_lectures([Path("第4讲（后）.mp4"), Path("第4讲（前）.mp4")], next_seq=1)
    assert len(two) == 1 and [path.name for path in two[0].files] == ["第4讲（前）.mp4", "第4讲（后）.mp4"]


def test_library_add_lectures_rolls_back_whole_batch(tmp_path):
    """H6：批量写入是同一个事务，第二行失败时第一行也不能留下。"""
    first, second = tmp_path / "a.mp4", tmp_path / "b.mp4"
    first.write_bytes(b"fake")
    second.write_bytes(b"fake")
    with Library(tmp_path / "lecture.db") as library:
        course = library.add_course("批量", CourseSettings())
        with pytest.raises(LibraryError):
            library.add_lectures(course, [
                (5, [first], "", "", "normal"),
                (5, [second], "", "", "normal"),
            ])
        assert [lecture.seq for lecture in library.lectures(course)] == []


def test_batch_confirm_rejects_too_large_seq_without_partial_write(m1_env, tmp_path):
    """H6：讲次上限在写库前校验，超范围不会留下半批数据。"""
    first, second = tmp_path / "x1.mp4", tmp_path / "x2.mp4"
    first.write_bytes(b"fake")
    second.write_bytes(b"fake")
    client = _client(m1_env)
    response = _post(client, f"/courses/{m1_env.course_id}/lectures/batch", row_count="2", kind="normal", date="", run="0",
                     include0="1", seq0="10000", title0="", files0=[str(first)],
                     include1="1", seq1="10001", title1="", files1=[str(second)])
    assert response.status_code == 400 and "9999" in response.text
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        assert {lecture.seq for lecture in library.lectures(library.course_by_id(m1_env.course_id))} == {3}


def test_pasted_paths_keep_working_with_explorer_quotes(m1_env, tmp_path):
    """H7：在浏览器里打开时，粘贴资源管理器「复制文件地址」带引号的路径，一样认得。"""
    media = tmp_path / "第9讲.mp4"
    media.write_bytes(b"x")
    response = _post(_client(m1_env), f"/courses/{m1_env.course_id}/lectures/batch/preview", paths=f'"{media}"')
    assert response.status_code == 200 and str(media) in html.unescape(response.text)


def test_render_vtt_collapses_internal_blank_lines_without_changing_srt():
    """H8：VTT 折叠句子内部空行；SRT 输出保持原样。"""
    segment = Segment(0, 1000, "第一行\n\n第二行")
    vtt = render_vtt([segment])
    assert "第一行\n第二行" in vtt and "\n\n第二行" not in vtt
    assert "第一行\n\n第二行" in render_srt([segment])


def test_remember_window_preserves_normal_size_when_maximized(tmp_path, monkeypatch):
    """H10：最大化时只记 maximized=True，不覆盖正常尺寸。"""
    settings = tmp_path / "settings.json"
    monkeypatch.setattr(desktop.apphome, "settings_file", lambda: settings)
    desktop.apphome.write_settings({"home": r"D:\课程书架", "window_width": 1000, "window_height": 700,
                                    "window_maximized": False})
    app = desktop.DesktopApp()
    app.window = SimpleNamespace(width=1936, height=1056)
    app._maximized = True
    app._remember_window()
    saved = desktop.apphome.read_settings()
    assert (saved["window_width"], saved["window_height"], saved["window_maximized"]) == (1000, 700, True)

    # 事件没触发时，尺寸接近工作区也要按最大化处理，不能把最大化尺寸写成正常尺寸
    monkeypatch.setattr(desktop, "primary_work_area", lambda: (0, 0, 1920, 1040))
    app._maximized = False
    app.window = SimpleNamespace(width=1936, height=1056)
    app._remember_window()
    saved = desktop.apphome.read_settings()
    assert (saved["window_width"], saved["window_height"], saved["window_maximized"]) == (1000, 700, True)


def test_maximize_events_update_state_and_startup_uses_normal_size(monkeypatch, tmp_path):
    """H10：订阅 maximized/restored 事件；启动先按正常尺寸创建，再最大化。"""
    class FakeEvent:
        def __init__(self):
            self.handlers = []

        def __iadd__(self, handler):
            self.handlers.append(handler)
            return self

    class FakeWindow:
        def __init__(self):
            self.events = SimpleNamespace(
                closing=FakeEvent(), maximized=FakeEvent(), restored=FakeEvent(),
                minimized=FakeEvent(), shown=FakeEvent(),
            )
            self.maximize_calls = 0

        def maximize(self):
            self.maximize_calls += 1

    import webview
    created = {}
    window = FakeWindow()

    def fake_create(*args, **kwargs):
        created.update(kwargs)
        return window

    monkeypatch.setattr(desktop, "primary_work_area", lambda: (0, 0, 1920, 1040))
    monkeypatch.setattr(desktop, "saved_window_size", lambda: (1000, 700))
    monkeypatch.setattr(desktop, "saved_window_maximized", lambda: True)
    monkeypatch.setattr(webview, "create_window", fake_create)
    monkeypatch.setattr(webview, "start", lambda **kwargs: None)
    desktop.DesktopApp().run(None)
    assert created["width"] == 1000 and created["height"] == 700
    assert created.get("maximized", False) is False
    assert window.events.shown.handlers  # 窗口显示后再执行最大化
    window.events.shown.handlers[0]()
    assert window.maximize_calls == 1
    app = desktop.DesktopApp()
    app._on_maximized()
    assert app._maximized and not app._minimized
    app._on_restored()
    assert not app._maximized and not app._minimized


def test_primary_screen_selection_prefers_origin():
    """H14：多显示器时主屏是原点 (0,0) 的那块，而不是 screens[0]。"""
    secondary = SimpleNamespace(x=1920, y=0)
    primary = SimpleNamespace(x=0, y=0)
    assert desktop.select_primary_screen([secondary, primary]) is primary
    assert desktop.select_primary_screen([secondary]) is secondary


def test_gemini_access_keeps_options_table_and_trivia(example_config):
    """H12：official 只删 stream 键，保留空表、注释掉的自定义项和相邻注释。"""
    text = example_config.read_text(encoding="utf-8")
    text = text.replace("[models.gpt]\n", "# ---------- 下面是 GPT 档案 ----------\n[models.gpt]\n", 1)
    text = re.sub(r"stream = true[^\n]*\n",
                  'stream = true  # 我的流式设置\n# fallback = "gpt"  # 想兜底时去掉井号\n', text, count=1)
    example_config.write_text(text, encoding="utf-8")
    cfg = load_config(example_config)
    config_edit.set_gemini_access(cfg, "gemini", "official")
    after = example_config.read_text(encoding="utf-8")
    assert "[models.gemini.options]" in after  # 表保留（即使是空表）
    assert '# fallback = "gpt"' in after
    assert "# ---------- 下面是 GPT 档案 ----------" in after
    loaded = load_config(example_config)
    assert "stream" not in loaded.profile("gemini").options
    assert loaded.profile("gpt").adapter == "openai_compat"


def test_gemini_relay_switch_does_not_overwrite_user_stream(example_config):
    """H13：已经是中转站时再点中转站是幂等的，不覆盖用户设置的 stream=false。"""
    text = example_config.read_text(encoding="utf-8")
    text = re.sub(r"stream = true[^\n]*\n",
                  "stream = false  # 我的中转站不支持流式，别打开\n", text, count=1)
    example_config.write_text(text, encoding="utf-8")
    before = example_config.read_text(encoding="utf-8")
    cfg = load_config(example_config)
    config_edit.set_gemini_access(cfg, "gemini", "relay")
    assert example_config.read_text(encoding="utf-8") == before
    assert load_config(example_config).profile("gemini").options.get("stream") is False

    # 用户显式关掉 stream 后切 official 再切回 relay，也不能被改回 true
    official, _cleared = config_edit.set_gemini_access(load_config(example_config), "gemini", "official")
    assert official.profile("gemini").options.get("stream") is False
    config_edit.set_gemini_access(official, "gemini", "relay")
    assert load_config(example_config).profile("gemini").options.get("stream") is False
