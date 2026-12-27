"""字体和字号：只设一次，界面、打印和导出的 Word 都用它。

存在书库的数据目录里（looks.json），不存在 Cookie 里：命令行导出 Word 时也读得到，用浏览器打开和用桌面程序打开是同一份。
配色、跟随深色仍在 Cookie 里（web/themes.py），它们和 Word 无关。

读出来的值一律当作不可信：文件坏了、字体卸载了、字号不认识，都退回默认，不报错；怎么读写见 state_file.py。
字体名只认本机确实装着的那些（fonts.find_font），写进样式和 Word 的都是系统给的名字，不是文件里的字符串。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import state_file
from .docx_render import DocxStyle
from .fonts import Font, find_font

LOOKS_FILE = "looks.json"
DEFAULT_SIZE = "standard"
# 字号档位：编号 →（名称, 相对标准档放大多少）。编号不能改；比例和 shell.css 里的 --zoom 一致。
# 标准档在界面上是 16px，在 Word 里是五号，两边各有各的起点，只共用这个比例
SIZES: dict[str, tuple[str, float]] = {
    "small": ("小", 13 / 14), "standard": ("标准", 1.0), "medium": ("稍大", 15 / 14), "large": ("大", 16 / 14),
    "xlarge": ("特大", 18 / 14), "max": ("最大", 20 / 14),
}
# 下载 Word 时能另选的正文字号：磅 → 名称
WORD_SIZES: dict[str, str] = {"9": "小五", "10.5": "五号", "12": "小四", "14": "四号", "16": "三号"}

# 选的字体里没有的字（最常见的是韩文）依次往后找；顺序和样式表里的默认字体一致
UI_FALLBACK = '"Noto Sans SC", "Inter", "Microsoft YaHei UI", "Microsoft YaHei", "Noto Sans KR", "Malgun Gothic", sans-serif'
SAID_FALLBACK = '"Noto Serif SC", "Source Han Serif SC", "Songti SC", "SimSun", "Noto Serif KR", "Batang", "Malgun Gothic", serif'
# 列在最前面的常用字体：名称 → 系统里可能叫什么（中文系统给中文名，英文系统给英文名）
COMMON_FONTS: dict[str, tuple[str, ...]] = {
    "微软雅黑": ("微软雅黑", "Microsoft YaHei"), "等线": ("等线", "DengXian"),
    "宋体": ("宋体", "SimSun"), "楷体": ("楷体", "KaiTi"),
}

_lock = threading.Lock()


@dataclass(frozen=True)
class Looks:
    font: Font | None = None  # 界面和正文的字体；None 是默认
    said: Font | None = None  # 老师原话的字体；None 是默认（宋体）
    size: str = DEFAULT_SIZE
    # 有没有存过字号。没存过时页面会把旧版本记在浏览器里的字号搬过来
    size_saved: bool = field(default=False, compare=False)

    @property
    def scale(self) -> float:
        """相对标准字号放大多少：打印和 Word 按同样的比例。"""
        return SIZES[self.size][1]

    @property
    def css(self) -> str:
        """写在 <html style> 上的变量；默认字体不写，留给样式表。选了字体，大标题也跟着换，书名签不换。"""
        rules = []
        if self.font is not None:
            stack = ui_stack(self.font)
            rules += [f"--font-ui: {stack}", f"--font-book: {stack}"]
        if self.said is not None:
            rules.append(f"--font-said: {said_stack(self.said)}")
        return "; ".join(rules)

    def word(self, size: str = "") -> DocxStyle:
        """导出 Word 用的字体和字号；size 是下载时另选的正文磅数，不认识的当没选。"""
        return DocxStyle(font=self.font, said=self.said, scale=self.scale,
                         body_size=round(float(size) * 2) if size in WORD_SIZES else None)


def ui_stack(font: Font) -> str:
    return f'"{font.name}", {UI_FALLBACK}'


def said_stack(font: Font) -> str:
    return f'"{font.name}", {SAID_FALLBACK}'


def load_looks(data_dir: Path) -> Looks:
    try:
        return _parse(state_file.read(data_dir / LOOKS_FILE))
    except state_file.Unreadable:
        return Looks()


def _parse(stored: dict[str, object]) -> Looks:
    size = stored.get("size")
    return Looks(font=_font(stored.get("font")), said=_font(stored.get("said")),
                 size=size if isinstance(size, str) and size in SIZES else DEFAULT_SIZE, size_saved="size" in stored)


def save_looks(data_dir: Path, *, font: str | None = None, said: str | None = None, size: str | None = None) -> Looks | None:
    """改其中几项并保存，没传的不动。字体传空字符串表示换回默认；没装的字体、不认识的字号按默认处理。

    没有存上（磁盘满了、文件被占住）返回 None；现在读不了原来那份时也不存，免得把没改的几项冲掉。
    """
    path = data_dir / LOOKS_FILE
    with _lock:
        try:
            current = _parse(state_file.read(path))
        except state_file.Unreadable:
            return None
        if font is not None:
            current = replace(current, font=find_font(font))
        if said is not None:
            current = replace(current, said=find_font(said))
        stored = {"font": current.font.name if current.font else "", "said": current.said.name if current.said else ""}
        if size is not None:
            current = replace(current, size=size if size in SIZES else DEFAULT_SIZE, size_saved=True)
        if current.size_saved:
            stored["size"] = current.size
        return current if state_file.write(path, stored) else None


def _font(name: object) -> Font | None:
    return find_font(name) if isinstance(name, str) else None
