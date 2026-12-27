"""这台电脑上装了哪些字体（Windows 用 GDI 枚举，只读；别的系统返回空列表，外观里就只有默认字体可选）。

列表里去掉不能拿来排正文的：竖排字体（名字以 @ 开头）、点阵和笔画字体、符号和图标字体。
每个字体记下有没有汉字、有没有韩文：选的字体缺韩文时，界面靠字体回退，Word 里要单独指定韩文字体。
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass

log = logging.getLogger(__name__)

_SYMBOL_CHARSET, _DEFAULT_CHARSET, _RASTER = 2, 1, 1
_TRUETYPE = 4
_OUTLINE_FLAGS = 0x10000 | 0x20000 | 0x40000  # 多字符集、PostScript 轮廓、TrueType 轮廓的 OpenType
_MISSING_GLYPH = 0xFFFF
# 有拉丁字母、也不报符号字符集，但字形全是图标的几种
_ICON_FONTS = ("mdl2 assets", "fluent icons", "webdings", "wingdings", "marlett", "symbol", "emoji", "mt extra",
               "icon", "bookshelf", "ms outlook", "ms reference specialty")


@dataclass(frozen=True)
class Font:
    name: str
    chinese: bool  # 有汉字
    korean: bool  # 有韩文


_lock = threading.Lock()
_cache: tuple[Font, ...] | None = None


def installed_fonts(*, refresh: bool = False) -> tuple[Font, ...]:
    """本机能用来排正文的字体，按名字排列；一次运行只枚举一遍，打开字体列表时用 refresh 重新读。"""
    global _cache
    with _lock:
        if _cache is None or refresh:
            try:
                _cache = _enumerate() if sys.platform == "win32" else ()
            except OSError:  # 读不到字体列表时只是没有别的字体可选，界面照常打开
                log.warning("读取系统字体列表失败", exc_info=True)
                _cache = _cache or ()
        return _cache


def find_font(name: str) -> Font | None:
    """按名字找一个装着的字体，不分大小写；没装或名字不认识返回 None。"""
    wanted = name.strip().casefold()
    return next((font for font in installed_fonts() if font.name.casefold() == wanted), None) if wanted else None


def usable_name(name: str) -> bool:
    """名字能不能列出来：去掉竖排、图标字体，和带引号、尖括号、控制字符这类会搅乱样式和 Word 的名字。"""
    lowered = name.casefold()
    return (bool(name.strip()) and not name.startswith("@") and name.isprintable()
            and not any(char in name for char in "\"'\\<>&;{}")
            and not any(word in lowered for word in _ICON_FONTS))


def _enumerate() -> tuple[Font, ...]:
    from ctypes import wintypes

    class LogFont(ctypes.Structure):
        _fields_ = [("height", wintypes.LONG), ("width", wintypes.LONG), ("escapement", wintypes.LONG),
                    ("orientation", wintypes.LONG), ("weight", wintypes.LONG), ("italic", ctypes.c_byte),
                    ("underline", ctypes.c_byte), ("strike", ctypes.c_byte), ("charset", ctypes.c_ubyte),
                    ("precision", ctypes.c_byte), ("clip", ctypes.c_byte), ("quality", ctypes.c_byte),
                    ("pitch", ctypes.c_byte), ("face", ctypes.c_wchar * 32)]

    class TextMetric(ctypes.Structure):  # NEWTEXTMETRIC：只用到末尾的 flags，前面的字段占位
        _fields_ = [("numbers", wintypes.LONG * 11), ("chars", ctypes.c_wchar * 4), ("bytes", ctypes.c_ubyte * 5),
                    ("flags", wintypes.DWORD)]

    gdi32, user32 = ctypes.WinDLL("gdi32", use_last_error=True), ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.POINTER(LogFont), ctypes.POINTER(TextMetric),
                                       wintypes.DWORD, wintypes.LPARAM)
    user32.GetDC.argtypes, user32.GetDC.restype = [wintypes.HWND], wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    gdi32.EnumFontFamiliesExW.argtypes = [wintypes.HDC, ctypes.POINTER(LogFont), callback_type, wintypes.LPARAM,
                                          wintypes.DWORD]
    gdi32.CreateFontIndirectW.argtypes, gdi32.CreateFontIndirectW.restype = [ctypes.POINTER(LogFont)], wintypes.HGDIOBJ
    gdi32.SelectObject.argtypes, gdi32.SelectObject.restype = [wintypes.HDC, wintypes.HGDIOBJ], wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.GetGlyphIndicesW.argtypes = [wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.WORD),
                                       wintypes.DWORD]
    gdi32.GetGlyphIndicesW.restype = wintypes.DWORD

    faces: dict[str, bool] = {}  # 名字 → 是不是符号字体

    def collect(font: ctypes._Pointer, metric: ctypes._Pointer, kind: int, _: int) -> int:
        outline = kind & _TRUETYPE or metric.contents.flags & _OUTLINE_FLAGS
        name = font.contents.face
        if outline and not kind & _RASTER and usable_name(name):
            faces[name] = faces.get(name, False) or font.contents.charset == _SYMBOL_CHARSET
        return 1

    def has_glyphs(dc: int, name: str, text: str) -> list[bool]:
        """逐字查这个字体自己有没有字形（不算系统的字体链接）。"""
        wanted = LogFont(face=name, charset=_DEFAULT_CHARSET)
        handle = gdi32.CreateFontIndirectW(ctypes.byref(wanted))
        previous = gdi32.SelectObject(dc, handle)
        try:
            found = (wintypes.WORD * len(text))()
            if gdi32.GetGlyphIndicesW(dc, text, len(text), found, 1) == 0xFFFFFFFF:
                return [False] * len(text)
            return [index != _MISSING_GLYPH for index in found]
        finally:
            gdi32.SelectObject(dc, previous)
            gdi32.DeleteObject(handle)

    dc = user32.GetDC(None)
    if not dc:
        raise OSError("取不到屏幕设备")
    try:
        query = LogFont(charset=_DEFAULT_CHARSET)
        gdi32.EnumFontFamiliesExW(dc, ctypes.byref(query), callback_type(collect), 0, 0)
        return _fonts([name for name, symbol in faces.items() if not symbol],
                      lambda name, text: has_glyphs(dc, name, text))
    finally:
        user32.ReleaseDC(None, dc)


def _fonts(names: Sequence[str], has_glyphs: Callable[[str, str], list[bool]]) -> tuple[Font, ...]:
    fonts = []
    for name in sorted(names, key=str.casefold):
        letter, *han, ga, hik = has_glyphs(name, "a课讲가힣")
        if letter or all(han):  # 连字母和汉字都没有的，多半是别的文字或图案专用的字体
            fonts.append(Font(name, chinese=all(han), korean=ga and hik))
    return tuple(fonts)
