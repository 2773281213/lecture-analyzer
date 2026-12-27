"""外观里的字体和字号：本机字体列表、保存与读坏时退回默认、导出的 Word 跟着变。"""

from __future__ import annotations

import io
import json
import re
import sys
import zipfile
from xml.etree import ElementTree as ET

import pytest
from fastapi.testclient import TestClient

from lecture_analyzer import fonts
from lecture_analyzer.docx_render import DocxStyle, markdown_to_docx
from lecture_analyzer.fonts import Font, find_font, installed_fonts, usable_name
from lecture_analyzer.looks import LOOKS_FILE, SIZES, Looks, load_looks, save_looks
from lecture_analyzer.pipeline.qa_export import render_qa_docx
from lecture_analyzer.web import create_app

from .conftest import REPO_ROOT

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
KAITI, YAHEI = Font("楷体", chinese=True, korean=False), Font("微软雅黑", chinese=True, korean=False)
GEORGIA, HAMLET = Font("Georgia", chinese=False, korean=False), Font("思源韩文", chinese=True, korean=True)
FONTS = (GEORGIA, KAITI, YAHEI, HAMLET)


@pytest.fixture(autouse=True)
def fake_fonts(monkeypatch):
    """装了哪些字体因电脑而异，测试里固定成这几种。"""
    monkeypatch.setattr(fonts, "_cache", FONTS)
    monkeypatch.setattr(fonts, "_enumerate", lambda: FONTS)


@pytest.fixture
def client(m1_env):
    return TestClient(create_app(m1_env.cfg), base_url="http://127.0.0.1", follow_redirects=False)


def _post(client, **fields):
    return client.post("/looks", data={"csrf": client.app.state.csrf_token, **fields})


# ---------- 本机字体 ----------


def test_fonts_that_cannot_be_used_are_left_out():
    for bad in ("@宋体", "Segoe MDL2 Assets", "Segoe Fluent Icons", "Wingdings 2", "Segoe UI Symbol", "Segoe UI Emoji",
                "", " ", '坏"字体', "a;b", "x</style>", "换\n行"):
        assert not usable_name(bad), bad
    assert usable_name("宋体") and usable_name("Times New Roman") and usable_name("方正姚体")


def test_font_coverage_is_taken_from_glyphs():
    glyphs = {"全有": "a课讲가힣", "没韩文": "a课讲", "只有字母": "a", "别的文字": ""}
    found = fonts._fonts(list(glyphs), lambda name, text: [char in glyphs[name] for char in text])
    assert {font.name: (font.chinese, font.korean) for font in found} == {
        "全有": (True, True), "没韩文": (True, False), "只有字母": (False, False)}


@pytest.mark.skipif(sys.platform != "win32", reason="用 Windows 的 GDI 枚举")
def test_enumeration_on_this_computer(monkeypatch):
    monkeypatch.undo()
    names = {font.name: font for font in installed_fonts(refresh=True)}
    assert names and all(usable_name(name) for name in names)
    assert not names["Arial"].chinese
    simsun = names.get("宋体") or names.get("SimSun")
    assert simsun is None or (simsun.chinese and not simsun.korean)


def test_enumeration_failure_leaves_defaults(monkeypatch):
    def broken():
        raise OSError("读不到")

    monkeypatch.setattr(fonts, "_cache", None)
    monkeypatch.setattr(fonts, "_enumerate", broken)
    assert installed_fonts() == () and find_font("宋体") is None


# ---------- 保存和读取 ----------


def test_saved_looks_survive_a_restart(tmp_path):
    assert load_looks(tmp_path) == Looks() and not load_looks(tmp_path).size_saved
    save_looks(tmp_path, font="楷体")
    assert not load_looks(tmp_path).size_saved  # 只换了字体，旧版本记在浏览器里的字号还要搬过来
    save_looks(tmp_path, said="微软雅黑")
    save_looks(tmp_path, size="large")
    assert load_looks(tmp_path) == Looks(font=KAITI, said=YAHEI, size="large") and load_looks(tmp_path).size_saved
    save_looks(tmp_path, font="")
    assert load_looks(tmp_path) == Looks(said=YAHEI, size="large")


@pytest.mark.parametrize("content", [
    "", "不是 JSON", "[]", '{"font": 3, "said": null, "size": ["large"]}',
    '{"font": "没装的字体", "said": "x\\"; } body { display: none", "size": "巨大"}'])
def test_unknown_values_fall_back_to_defaults(tmp_path, content):
    (tmp_path / LOOKS_FILE).write_text(content, encoding="utf-8")
    looks = load_looks(tmp_path)
    assert looks == Looks() and looks.css == "" and looks.scale == 1
    assert save_looks(tmp_path, size="max").size == "max"  # 坏掉的文件能直接改好


def test_css_keeps_korean_fallback():
    css = Looks(font=KAITI, said=YAHEI).css
    face, title, said = css.split("; ")
    assert face.startswith('--font-ui: "楷体", ') and said.startswith('--font-said: "微软雅黑", ')
    assert title == face.replace("--font-ui", "--font-book")  # 大标题跟着换；书名签用的 --font-slip 不换
    assert "Malgun Gothic" in face and "Malgun Gothic" in said


def test_sizes_keep_their_proportions_and_match_the_stylesheet():
    """六档的比例不变，标准档在界面上是 16px；样式表里的比例和这里的一致，打印、Word 才跟界面一样变。"""
    scales = {key: scale for key, (_, scale) in SIZES.items()}
    assert scales == {"small": 13 / 14, "standard": 1, "medium": 15 / 14, "large": 16 / 14, "xlarge": 18 / 14, "max": 20 / 14}
    css = (REPO_ROOT / "src/lecture_analyzer/web/static/shell.css").read_text(encoding="utf-8")
    assert "html { --zoom: 1; font-size: calc(16px * var(--zoom)); }" in css
    found = re.findall(r'html\[data-font-size="(\w+)"\] \{ --zoom: calc\((\d+) / (\d+)\); \}', css)
    assert {key: int(a) / int(b) for key, a, b in found} == {key: scale for key, scale in scales.items() if key != "standard"}


# ---------- 网页接口 ----------


def test_choice_is_saved_and_rendered_on_every_page(client, m1_env):
    assert _post(client, font="楷体", said="微软雅黑").json() == {"font": "楷体", "said": "微软雅黑", "size": "standard"}
    assert _post(client, size="max").json()["size"] == "max"
    stored = json.loads((m1_env.cfg.data_dir / LOOKS_FILE).read_text(encoding="utf-8"))
    assert stored == {"font": "楷体", "said": "微软雅黑", "size": "max"}
    for url in ("/", f"/courses/{m1_env.course_id}", "/settings", "/courses/999"):
        html = client.get(url).text
        tag = html[html.index("<html"):html.index(">", html.index("<html"))]
        assert "&#34;楷体&#34;" in tag and "&#34;微软雅黑&#34;" in tag and 'data-font-size="max"' in tag, url


def test_unknown_font_from_the_page_means_default(client):
    assert _post(client, font="没装的字体", size="巨大").json() == {"font": "", "said": "", "size": "standard"}
    assert client.post("/looks", data={"font": "楷体"}).status_code == 403  # 不带令牌的请求不收


def test_font_list_is_grouped(client):
    groups = client.get("/api/fonts").json()
    assert [item["name"] for item in groups["common"]] == ["微软雅黑", "楷体"]  # 没装等线和宋体，不列
    assert [item["name"] for item in groups["chinese"]] == ["思源韩文"]
    assert [item["name"] for item in groups["latin"]] == ["Georgia"]
    assert groups["common"][0]["ui"].startswith('"微软雅黑", ')


# ---------- Word ----------


def _xml(payload: bytes, name: str) -> ET.Element:
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        return ET.fromstring(archive.read(f"word/{name}.xml"))


def _style_fonts(payload: bytes, style: str = "") -> dict[str, str]:
    styles = _xml(payload, "styles")
    path = f".//{W}rPrDefault//{W}rFonts" if not style else f".//{W}style[@{W}styleId='{style}']//{W}rFonts"
    return {key.removeprefix(W): value for key, value in styles.find(path).attrib.items()}


def _pieces(payload: bytes) -> list[tuple[str, str, str]]:
    """（文字, 字符样式, 单独指定的汉字字体）"""
    found = []
    for run in _xml(payload, "document").iter(f"{W}r"):
        style, font = run.find(f"{W}rPr/{W}rStyle"), run.find(f"{W}rPr/{W}rFonts")
        found.append(("".join(node.text or "" for node in run.iter(f"{W}t")),
                      "" if style is None else style.get(f"{W}val"), "" if font is None else font.get(f"{W}eastAsia")))
    return found


@pytest.mark.parametrize("compact", [False, True])
def test_word_uses_chosen_fonts(compact):
    payload = markdown_to_docx("# 标题\n\n正文\n", compact=compact, style=DocxStyle(font=KAITI, said=YAHEI))
    for style in ("", "Heading1", "Heading3"):
        assert _style_fonts(payload, style) == {"ascii": "楷体", "hAnsi": "楷体", "eastAsia": "楷体"}
    assert _style_fonts(payload, "Said")["eastAsia"] == "微软雅黑"


def test_latin_only_font_keeps_chinese_font_in_word():
    payload = markdown_to_docx("正文 ATP\n", style=DocxStyle(font=GEORGIA, said=GEORGIA))
    assert _style_fonts(payload) == {"ascii": "Georgia", "hAnsi": "Georgia", "eastAsia": "微软雅黑"}
    assert _style_fonts(payload, "Said") == {"ascii": "Georgia", "hAnsi": "Georgia", "eastAsia": "宋体"}


def test_teacher_words_have_their_own_font_in_checked_word():
    markdown = "- 效价：能起作用的最小量\n  > 出处：第 3 讲\n  > 课内原文：「最小「剂量」就是效价」 / 「얼마나 필요한가」\n"
    pieces = _pieces(markdown_to_docx(markdown, compact=True))
    assert ("「最小「剂量」就是效价」", "Said", "") in pieces
    assert ("얼마나 필요한가", "Said", "Malgun Gothic") in pieces
    assert all(style == "" for text, style, _ in pieces if "出处" in text or "课内原文" in text)
    table = "| 名称 | 说明 |\n| --- | --- |\n| 效价 | 最小量（出处：第 3 讲；课内原文：「最小剂量」；另查） |\n"
    assert ("「最小剂量」", "Said", "") in _pieces(markdown_to_docx(table, compact=True))


def test_teacher_words_in_qa_word():
    data = {"question": "效价是什么", "answer_md": "最小量[Q1]", "evidence": {
        "Q1": {"id": "Q1", "quote": "能起作用的最小量", "label": "提示考试", "seq": 3, "t": 1000},
        "N1": {"id": "N1", "name": "效价", "seq": 3, "t": None}}}
    pieces = _pieces(render_qa_docx("药理学", data, clean=False))
    assert ("「能起作用的最小量」", "Said", "") in pieces
    assert not any(style for text, style, _ in pieces if "笔记" in text)


def test_korean_gets_a_korean_font_in_word():
    markdown = "# 한국어 자막\n\n先看**중화 항체**，再看 2^n 倍 ELISA 검사 결과。\n\n| 원어 | 中文 |\n| --- | --- |\n| 바이러스 | 病毒 |\n"
    payload = markdown_to_docx(markdown)
    pieces = _pieces(payload)
    assert [text for text, _, font in pieces if font == "Malgun Gothic"] == [
        "한국어 자막", "중화 항체", "검사 결과", "원어", "바이러스"]
    assert "".join(text for text, _, _ in pieces) == "한국어 자막先看중화 항체，再看 2n 倍 ELISA 검사 결과。원어中文바이러스病毒"
    bold = [run for run in _xml(payload, "document").iter(f"{W}r") if run.find(f"{W}rPr/{W}b") is not None]
    assert {"中文", "중화 항체"} <= {"".join(node.text for node in run.iter(f"{W}t")) for run in bold}  # 拆开后仍是粗体
    # 选的字体自己有韩文时用它的，不再换
    assert {font for _, _, font in _pieces(markdown_to_docx(markdown, style=DocxStyle(font=HAMLET))) if font} == {"思源韩文"}


def _sizes(payload: bytes) -> list[int]:
    return [int(node.get(f"{W}val")) for node in _xml(payload, "styles").iter(f"{W}sz")]


@pytest.mark.parametrize(("size", "normal", "compact"), [
    ("small", [20, 30, 24, 21], [17, 26, 20, 17]), ("standard", [21, 32, 26, 23], [18, 28, 22, 18]),
    ("medium", [22, 34, 28, 25], [19, 30, 24, 19]), ("large", [24, 37, 30, 26], [21, 32, 25, 21]),
    ("xlarge", [27, 41, 33, 30], [23, 36, 28, 23]), ("max", [30, 46, 37, 33], [26, 40, 31, 26])])
def test_word_sizes_did_not_change_with_the_bigger_screen_font(size, normal, compact):
    """界面的标准档从 14px 改成了 16px，Word 的字号要和改之前完全一样（数字是改之前导出来量的）。"""
    markdown, style = "# 标题\n\n正文\n", Looks(size=size).word()
    assert _sizes(markdown_to_docx(markdown, style=style)) == normal
    assert _sizes(markdown_to_docx(markdown, compact=True, style=style)) == compact


def test_word_size_follows_the_setting_and_can_be_chosen_per_download():
    markdown = "# 标题\n\n正文\n"
    assert _sizes(markdown_to_docx(markdown)) == [21, 32, 26, 23]
    assert _sizes(markdown_to_docx(markdown, style=Looks(size="large").word())) == [24, 37, 30, 26]
    assert _sizes(markdown_to_docx(markdown, style=Looks(size="max").word("10.5"))) == [21, 32, 26, 23]
    assert _sizes(markdown_to_docx(markdown, compact=True, style=Looks().word("12")))[0] == 24
    assert Looks().word("999999") == Looks().word("abc") == Looks().word()


def test_downloads_read_the_saved_looks(client, m1_env):
    from .test_web_ui import _processed_client

    _processed_client(m1_env)
    _post(client, font="楷体", size="large")
    url = f"/courses/{m1_env.course_id}/review/docx"
    payload = client.get(url).content
    assert _style_fonts(payload)["eastAsia"] == "楷体" and _sizes(payload)[0] == 24
    assert _sizes(client.get(f"{url}?size=14").content)[0] == 28
