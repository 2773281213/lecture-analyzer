"""文字出处（工作区查到内容时模型写的「〔第 3 讲 12:34〕」等）的识别与去除。"""

import pytest

from lecture_analyzer.textnorm import TEXT_SOURCE, strip_text_sources


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("气道阻力剧增〔第 3 讲 12:34〕。", "气道阻力剧增。"),
        ("首选硝酸甘油 〔《药理学课件》第 5 页〕，", "首选硝酸甘油，"),
        ("旧写法（第3讲 1:02:03）结尾", "旧写法结尾"),
        ("旧写法 (第 12 讲 05:09)。", "旧写法。"),
        ("旧写法（《资料》第 12 页）", "旧写法"),
    ],
)
def test_strip_text_sources_removes_source_marks_and_leading_space(raw: str, want: str) -> None:
    assert strip_text_sources(raw) == want


@pytest.mark.parametrize(
    "text",
    [
        "普通括号（不考）保留，（第 3 讲）也保留",
        "剂量（5 mg）与时间（12:30 服药）不是出处",
        "书名号《药理学》单独出现不是出处",
    ],
)
def test_strip_text_sources_keeps_ordinary_brackets(text: str) -> None:
    assert strip_text_sources(text) == text
    assert TEXT_SOURCE.search(text) is None


def test_strip_text_sources_leaves_code_untouched() -> None:
    text = "代码 `〔第 1 讲 00:01〕` 不动，正文〔第 1 讲 00:01〕去掉"
    assert strip_text_sources(text) == "代码 `〔第 1 讲 00:01〕` 不动，正文去掉"


def test_strip_text_sources_empty() -> None:
    assert strip_text_sources("") == ""
