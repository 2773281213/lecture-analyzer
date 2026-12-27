"""「外观」里的字体和字号：保存、本机字体列表，以及给各下载接口用的 Word 字体设置。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..docx_render import DocxStyle
from ..fonts import Font, installed_fonts
from ..looks import COMMON_FONTS, Looks, load_looks, said_stack, save_looks, ui_stack
from .forms import read_form

router = APIRouter()


def looks_of(request: Request) -> Looks:
    return load_looks(request.app.state.cfg.data_dir)


def word_style(request: Request, size: str = "") -> DocxStyle:
    """这次下载 Word 用的字体和字号；size 是下载时另选的正文磅数。"""
    return looks_of(request).word(size)


@router.get("/api/fonts")
def fonts() -> dict[str, list[dict[str, str]]]:
    """能选的字体，分三组：常用的、其他有汉字的、只有字母和数字的（汉字仍用默认字体显示）。

    每次打开列表都重新读一遍，刚装上的字体不用重开软件。
    """
    found = {font.name: font for font in installed_fonts(refresh=True)}
    common = [(label, name) for label, names in COMMON_FONTS.items()
              for name in [next((n for n in names if n in found), "")] if name]
    listed = {name for _, name in common}
    rest = [font for name, font in found.items() if name not in listed]
    return {
        "common": [_option(found[name], label) for label, name in common],
        "chinese": [_option(font) for font in rest if font.chinese],
        "latin": [_option(font) for font in rest if not font.chinese],
    }


def _option(font: Font, label: str = "") -> dict[str, str]:
    return {"name": font.name, "label": label or font.name, "ui": ui_stack(font), "said": said_stack(font)}


@router.post("/looks")
async def save(request: Request) -> JSONResponse:
    """保存字体或字号，只改表单里带了的那几项；返回保存后的结果，页面据此显示。"""
    form = await read_form(request)
    looks = save_looks(request.app.state.cfg.data_dir, font=form.get("font"), said=form.get("said"),
                       size=form.get("size"))
    if looks is None:  # 页面据此说一声「没有存上」
        return JSONResponse({"error": "没有存上，可能是磁盘满了"}, status_code=503)
    return JSONResponse(view(looks))


def view(looks: Looks) -> dict[str, Any]:
    return {"font": looks.font.name if looks.font else "", "said": looks.said.name if looks.said else "",
            "size": looks.size}
