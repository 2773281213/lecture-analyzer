"""「只印一部分」存成 Word：选了哪一节、哪些，存下来的就只有那一部分，文件名写明；整份的不受影响。"""

from __future__ import annotations

import re
from types import SimpleNamespace
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from lecture_analyzer.pipeline.review_types import render_type_review_markdown
from lecture_analyzer.web import app, create_app, part_export
from lecture_analyzer.web.ai_doc import build_doc
from lecture_analyzer.web.review_page import Item, Section

from .conftest import REPO_ROOT
from .test_handoff import _export, _import, client, env  # noqa: F401
from .test_pipeline_run import _run
from .test_v08_review import _two_type_book
from .test_docx_render import docx_text

BASE = "http://127.0.0.1"
STATIC = REPO_ROOT / "src" / "lecture_analyzer" / "web" / "static"
TWO = """# 病毒学考前资料
开头的话。

## 选择题（考 20 道，备 2 组）
这一节讲什么。
### ★ 1. 会考的（老师说必考）
- 会考的正文
### 2. 没说的
- 没说的正文

## 简答题
### 3. 另一节的
- 另一节的正文

## 需要留意的地方
- 前后说法不一样。
"""


def _name(response):
    return unquote(response.headers["content-disposition"]).rsplit("''", 1)[1]


def _kept(chosen, part):
    keep = part_export._kept_lines(build_doc("病毒学考前资料", TWO, {}, SimpleNamespace(lectures={})), chosen, part)
    return None if keep is None else [line for n, line in enumerate(TWO.split("\n"), start=1) if line and keep(n)]


def test_ai_material_keeps_only_the_chosen_lines():
    """按行挑：留下选中的考点，和它那一节的标题、开头；别的一行不带，留下的一字不改。"""
    exam = _kept({"q-1"}, "")
    assert exam == ["## 选择题（考 20 道，备 2 组）", "这一节讲什么。", "### ★ 1. 会考的（老师说必考）", "- 会考的正文"]
    assert _kept(None, "s-2") == ["## 简答题", "### 3. 另一节的", "- 另一节的正文"]
    assert _kept(None, "s-3") == ["## 需要留意的地方", "- 前后说法不一样。"]  # 只有几句话的一节也能单独存
    assert _kept(None, "s-0") == ["开头的话。"]
    assert _kept({"q-1"}, "s-2") is None and _kept(set(), "") is None


def test_ai_material_part_goes_into_word(client, env):  # noqa: F811
    _, root = _export(env)
    result = _import(env, root, env.good + "### 没说过要考的\n- 小剂量：低于 75 mg 时抗血小板。 [[L3 S3]]\n", force=True).result
    base = f"/handoffs/results/{result.id}"
    whole = client.get(f"{base}/markdown")
    assert "没说过要考的" in whole.text and _name(whole).endswith("-第1版.md")
    assert client.get(f"{base}/markdown?which=all&part=&said=1").content == whole.content  # 什么都没选，就是整份

    part = client.get(f"{base}/docx?which=exam")
    text = docx_text(part.content)
    assert _name(part) == "药理学（上）-老师说会考的.docx" and "阿司匹林的剂量分段" in text and "没说过要考的" not in text
    checked = client.get(f"{base}/markdown?which=exam&checked=1")
    assert _name(checked) == "药理学（上）-老师说会考的-核对版.md" and "出处：" in checked.text and "没说过要考的" not in checked.text
    assert client.get(f"{base}/docx?part=s-99").status_code == 404


def test_chapters_part_goes_into_word(m1_env):
    """按章节：选一章、只要会考的，都只存那一部分；不要老师的原话时也不写。"""
    _run(m1_env)
    client = TestClient(create_app(m1_env.cfg), base_url=BASE, follow_redirects=False)  # noqa: F811
    base = f"/courses/{m1_env.course_id}/review"
    whole = client.get(f"{base}/markdown?mode=points")
    assert client.get(f"{base}/markdown?mode=points&which=all&part=&said=1").content == whole.content
    points = lambda text: re.findall(r"^### (.+?) [★【（]", text, re.M)  # noqa: E731
    exam = client.get(f"{base}/markdown?mode=points&which=exam")
    assert _name(exam).endswith("-老师说会考的.md") and exam.text.split("\n")[0].endswith(" · 老师说会考的")
    levels = dict(re.findall(r'data-name="([^"]+)"[^>]*data-level="(\d)"', client.get(f"{base}?mode=points").text))
    assert len(points(exam.text)) == sum(level == "4" for level in levels.values()) > 0
    assert "课内原文" in exam.text and "课内原文" not in client.get(f"{base}/markdown?which=exam&said=0").text

    options = re.findall(r'<option value="(ch-\d+)" data-part="\1">([^<]+)', client.get(f"{base}?mode=points").text)
    parts = [client.get(f"{base}/markdown?part={value}") for value, _ in options]
    assert [_name(part).split("-", 1)[1] for part in parts] == [f"{title}.md" for _, title in options]
    assert sorted(name for part in parts for name in points(part.text)) == sorted(points(whole.text))  # 一章一章存齐了，不多不少
    assert client.get(f"{base}/docx?part=ch-99").status_code == 404
    assert client.get(f"{base}/docx?which=乱写的").status_code == 200


def test_types_part_drops_the_other_groups(monkeypatch):
    """按题型：选一种题型、只要会考的，别的题型和「其余候选」都不带。"""
    book = _two_type_book()
    sections = [Section(f"t-{i}", "", group.question_type, [Item(e, n, "") for n, e in enumerate(group.entries, 1)], group)
                for i, group in enumerate(book.groups, start=1)]
    monkeypatch.setattr(part_export, "review_view", lambda library, course, mode: {"sections": sections, "seen": []})
    monkeypatch.setattr(part_export, "type_review_book", lambda library, course: book)

    class Course:
        name = "基因组学"

    text, stem = part_export.review_part(None, Course, "types", "all", "简答题", True)
    assert stem == "基因组学-简答题" and "三星简答" in text and "两星名解" not in text and "候选简答" in text
    text, stem = part_export.review_part(None, Course, "types", "key", "", True)
    assert stem == "基因组学-重点和强调过的" and "三星简答" in text and "一星简答" not in text and "候选简答" not in text
    assert render_type_review_markdown(Course, book).startswith("# 基因组学 · 总复习（按题型）")
    with pytest.raises(app.HTTPException):
        part_export.review_part(None, Course, "types", "exam", "名词解释", True)


def test_solid_button_never_saves_something_else():
    """存不了那一部分的（一节课、考前报告），实心按钮换成「直接打印」；什么都没有的当场说，不去取。"""
    script = (STATIC / "ui.js").read_text(encoding="utf-8")
    assert 'able ? "存成 Word" : "存整份 Word"' in script and "[[word, able], [direct, !able]]" in script
    assert "const empty = answer === null;" in script and "button.disabled = empty;" in script  # 提示写在小窗里，不弹在它后面
    review = (STATIC / "review.js").read_text(encoding="utf-8")
    assert "return words || cardsFor(picked).length ? true : null;" in review
