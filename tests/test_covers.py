"""十种封面：图案、颜色、给新课挑哪一种。"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections import Counter
from itertools import combinations
from pathlib import Path

import pytest

from lecture_analyzer.course import CourseSettings
from lecture_analyzer.library import Library
from lecture_analyzer.web.covers import COVERS, pick

from .test_shelf_page import _client

STATIC = Path(__file__).resolve().parents[1] / "src" / "lecture_analyzer" / "web" / "static"
SVG = (STATIC / "covers.svg").read_text("utf-8")
CSS = re.sub(r"/\*.*?\*/", "", (STATIC / "covers.css").read_text("utf-8"), flags=re.S)
NS = "{http://www.w3.org/2000/svg}"
SYMBOLS = {symbol.get("id"): symbol for symbol in ET.fromstring(SVG)}

INKS = {"cover", "deep", "ink-1", "ink-2", "ink-3", "ink-4"}
BUTTON = {"go", "go-on", "go-press"}
# 六种配色的书页底色（--page、--raise）
PAPER = {
    "dark": ("#232325", "#2f2f32", "#1b2622", "#26332e", "#24222e", "#312e3e"),
    "light": ("#fbfbfc", "#ffffff", "#fdfaf4", "#fffefb", "#f7fafd", "#ffffff"),
}


def _rules() -> dict[str, dict[str, str]]:
    """选择器 → 变量；逗号并列的拆开。"""
    rules: dict[str, dict[str, str]] = {}
    for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", CSS):
        for selector in selectors.split(","):
            rules.setdefault(" ".join(selector.split()), {}).update(re.findall(r"--([\w-]+):\s*(#[0-9a-f]{6})\s*;", body))
    return rules


RULES = _rules()


def _colors(cover: str, tone: str = "dark") -> dict[str, str]:
    colors = dict(RULES[f'[data-cover="{cover}"]'])
    if tone == "light":
        colors |= RULES[f'[data-tone="light"] [data-cover="{cover}"]']
    return colors


def _luminance(color: str) -> float:
    channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    red, green, blue = (c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4 for c in channels)
    return .2126 * red + .7152 * green + .0722 * blue


def _contrast(one: str, two: str) -> float:
    low, high = sorted((_luminance(one), _luminance(two)))
    return (high + .05) / (low + .05)


# ---------- 图案 ----------


def test_every_cover_has_a_drawing():
    assert len(COVERS) == 10
    assert set(SYMBOLS) == {f"cover-{cover}" for cover in COVERS}
    for name, symbol in SYMBOLS.items():
        assert symbol.tag == f"{NS}symbol" and symbol.get("viewBox") == "0 0 500 500", name
        assert len(symbol.findall(".//*")) > 20, f"{name} 几乎是空的"


def test_drawings_stay_small():
    assert len(SVG.encode()) <= 250_000
    for line in SVG.splitlines():
        assert len(line.encode()) <= 40_000, line[:40]


def test_drawings_only_use_the_cover_colors():
    allowed = {"none"} | {f"var(--{name})" for name in ("cover", "ink-1", "ink-2", "ink-3", "ink-4", "shine")}
    for name, symbol in SYMBOLS.items():
        used = {node.get(key) for node in symbol.iter() for key in ("fill", "stroke")} - {None}
        for value in used:
            parts = re.fullmatch(r"color-mix\(in okl(?:ab|ch),(var\(--[\w-]+\)) \d+%,(var\(--[\w-]+\))\)", value)
            assert set(parts.groups() if parts else (value,)) <= allowed, f"{name}：{value}"
        assert "var(--ink-1)" in "".join(used) and "var(--ink-2)" in "".join(used), f"{name} 少了主色或点睛"
    # 没写 fill 的图形是黑的，也算写死
    for name, symbol in SYMBOLS.items():
        assert not list(_unpainted(symbol, False)), name
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b(?!cover)|rgba?\(|hsla?\(", re.sub(r"<!--.*?-->", "", SVG, flags=re.S))


def _unpainted(node: ET.Element, painted: bool):
    painted = painted or node.get("fill") is not None
    if node.tag in {f"{NS}{shape}" for shape in ("path", "circle", "rect", "ellipse")} and not painted:
        yield node
    for child in node:
        yield from _unpainted(child, painted)


def test_drawings_are_plain_shapes():
    """没有脚本、外链、嵌进来的图片和样式。"""
    tags = {node.tag.removeprefix(NS) for symbol in SYMBOLS.values() for node in symbol.iter()}
    assert tags <= {"symbol", "g", "path", "circle", "rect", "ellipse"}
    attributes = {key for symbol in SYMBOLS.values() for node in symbol.iter() for key in node.keys()}
    assert not [key for key in attributes if "href" in key or key.startswith("on") or key in {"style", "class"}]
    assert "url(" not in SVG and "url(" not in CSS and "@import" not in CSS


# ---------- 颜色 ----------


@pytest.mark.parametrize("cover", COVERS)
def test_every_cover_has_its_colors(cover):
    assert set(RULES[f'[data-cover="{cover}"]']) == INKS | BUTTON
    # 配色写在 <html> 上，封面编号可能在里面，也可能就在同一个元素上
    for selector in (f'[data-tone="light"] [data-cover="{cover}"]', f'[data-tone="light"][data-cover="{cover}"]'):
        assert set(RULES[selector]) == BUTTON
    assert RULES["[data-cover]"] == {"shine": "#ffffff"}


@pytest.mark.parametrize("tone", PAPER)
@pytest.mark.parametrize("cover", COVERS)
def test_colors_are_readable(cover, tone):
    colors = _colors(cover, tone)
    for name in ("cover", "deep"):
        assert _contrast("#ffffff", colors[name]) >= 4.5, f"白字在 --{name} 上"
    for name in ("go", "go-press"):
        assert _contrast(colors["go-on"], colors[name]) >= 4.5, f"按钮上的字在 --{name} 上"
    for paper in PAPER[tone]:
        assert _contrast(colors["go"], paper) >= 3, f"--go 在 {paper} 上"


def _lab(color: str) -> tuple[float, float, float]:
    channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = (c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4 for c in channels)
    x, y, z = (.4124 * r + .3576 * g + .1805 * b) / .9505, .2126 * r + .7152 * g + .0722 * b, (.0193 * r + .1192 * g + .9505 * b) / 1.089
    fx, fy, fz = (t ** (1 / 3) if t > .008856 else 7.787 * t + 16 / 116 for t in (x, y, z))
    return 116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)


def test_covers_are_told_apart_by_color():
    for one, two in combinations(COVERS, 2):
        a, b = _lab(_colors(one)["cover"]), _lab(_colors(two)["cover"])
        distance = sum((x - y) ** 2 for x, y in zip(a, b, strict=True)) ** .5
        assert distance >= 18, f"{one} 和 {two} 的封面颜色太像"


# ---------- 给新课挑封面 ----------


@pytest.mark.parametrize(("name", "cover"), [
    ("病毒学", "virus"), ("发酵学", "ferment"), ("产业微生物学", "industry"), ("植物学", "leaf"), ("有机化学", "lattice"),
    ("大学物理", "wave"), ("自然地理学", "contour"), ("机械原理", "gear"), ("中国文学史", "pages"), ("天文学", "planet"),
    # 对上好几种时，看后面的词
    ("植物病毒学", "virus"), ("食品微生物学", "industry"), ("食品化学", "lattice"), ("微生物工程", "industry"), ("生物工程", "ferment"),
    ("分子生物学", "lattice"), ("普通生物学", "leaf"), ("生物统计学", "planet"), ("量子力学", "wave"), ("材料力学", "gear"),
    # 外文课名，大小写和全角不影响
    ("Virology", "virus"), ("INDUSTRIAL MICROBIOLOGY", "industry"), ("Ｂｉｏｃｈｅｍｉｓｔｒｙ", "lattice"),
    ("바이러스학", "virus"), ("산업미생물학", "industry"), ("발효공학", "ferment"), ("면역학", "virus"),
])
def test_pick_matches_the_course_name(name, cover):
    assert pick(name, []) == cover


def test_pick_prefers_a_free_cover_over_repeating_one():
    first = pick("植物病毒学", [])
    assert (first, pick("植物病毒学", [first])) == ("virus", "leaf")  # 也对得上的另一种
    third = pick("植物病毒学", ["virus", "leaf"])
    assert third not in {"virus", "leaf"}  # 都用过了，书架上还有没用过的，不重复


def test_pick_goes_back_to_the_match_when_all_are_taken():
    assert pick("病毒学", list(COVERS)) == "virus"
    assert pick("病毒学", [*COVERS, "virus"]) != "virus"


@pytest.mark.parametrize("name", ["", "   ", "体育", "病毒学"])
def test_pick_spreads_out_over_many_courses(name):
    """名字空着、对不上、全都同名，三十几门课也用得均匀，挨着的几门不撞。"""
    used: list[str] = []
    for _ in range(34):
        used.append(pick(name, used))
    assert set(used[:10]) == set(COVERS)
    count = Counter(used)
    assert max(count.values()) - min(count.values()) <= 1
    if name != "病毒学":
        for index, cover in enumerate(used):
            assert cover not in used[max(0, index - 5):index]


def test_pick_ignores_unknown_covers_and_keeps_its_input():
    used = ["virus", "以前有过的", "", "virus"]
    assert pick("病毒学", used) != "virus"
    assert pick("体育", ["以前有过的"]) == pick("体育", [])
    assert used == ["virus", "以前有过的", "", "virus"]
    assert pick("体育", used) == pick("体育", tuple(used))


def test_cover_names_are_for_people():
    names = [cover.name for cover in COVERS.values()]
    assert len(set(names)) == 10 and all(re.fullmatch(r"[一-鿿]{2,5}", name) for name in names)
    for cover in COVERS.values():
        assert all(word == word.casefold() for word in cover.words)


# ---------- 写进页面 ----------


def test_pages_bring_their_drawings_along(m1_env):
    """图案跟着页面一起来，不另外去取：每次启动端口都不同，缓存用不上，书会先是一块纯色。同一种只写一次。"""
    client, course = _client(m1_env), f"/courses/{m1_env.course_id}"
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        for name in ("植物生理学", "有机化学", "线性代数"):
            library.add_course(name, CourseSettings())
    for url in ("/", "/add", course, f"{course}/review", f"{course}/settings", f"{course}/qa", "/settings"):
        page = client.get(url).text
        used, drawn = re.findall(r'<use href="([^"]+)"', page), re.findall(r'<symbol id="([^"]+)"', page)
        assert {f"#{name}" for name in drawn} == set(used) and len(drawn) == len(set(drawn)), url
        assert "covers.svg" not in page
        assert bool(used) == (url != "/settings"), url
    assert len(set(re.findall(r'<symbol id="([^"]+)"', client.get(f"{course}/settings").text))) == 10  # 换封面时十种都在
    first = client.get("/").text
    assert first.index("<symbol ") < first.index('class="obi"')  # 大书的图案就在大书里，和它一起画出来
