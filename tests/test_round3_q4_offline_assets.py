"""第三轮 Q3 / Q4 测试：离线内置 KaTeX 0.16.11 与西文可变字体、零外部资源请求、MIME 类型、静态版本号与许可证声明。"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

from fastapi.testclient import TestClient

from lecture_analyzer.desktop import setup_page
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.library import Library
from lecture_analyzer.materials import MaterialStore
from lecture_analyzer.pipeline.ingest import import_materials
from lecture_analyzer.reports import ReportStore
from lecture_analyzer.web import app as web_app

from .conftest import REPO_ROOT
from .test_materials import _pdf
from .test_pipeline_run import _run
from .test_web_analysis import _client

VENDOR_DIR = REPO_ROOT / "src" / "lecture_analyzer" / "web" / "static" / "vendor"

# 经 npmmirror 与 npmjs 双源核验 SHA-512/SHA-1 后解包得到的全部 31 个 vendor 文件 SHA-256 常量
EXPECTED_VENDOR_SHA256: dict[str, str] = {
    # Fontsource @fontsource-variable/inter@5.3.0 与 @fontsource-variable/jetbrains-mono@5.3.0 + 本地 fonts.css
    "fonts/LICENSE-Inter.txt": "3b0a5fca3d17942cde889069889dedbbbd075e9b599968c82a95f4d944e9b345",
    "fonts/LICENSE-JetBrainsMono.txt": "403581b69dac5cff4079205e01c6b467e56af449ecbd7247693ddb1baafa005b",
    "fonts/fonts.css": "30bdc48b087a03d02b56a9da9cae3ce5322ab8777eb258f3b2846444c7409360",
    "fonts/inter-latin-ext-wght-normal.woff2": "34b9c504cab7a73e37b746343a449132e56cf7b5481af2cb81dc74dcff25c956",
    "fonts/inter-latin-wght-normal.woff2": "3100e775e8616cd2611beecfa23a4263d7037586789b43f035236a2e6fbd4c62",
    "fonts/jetbrains-mono-latin-ext-wght-normal.woff2": "79bfdab9ba467e26eea4122e6f2567e188dd8a09a8c730d501fc487c4ab99c6e",
    "fonts/jetbrains-mono-latin-wght-normal.woff2": "18be452724bfdc236c074ca94a249a7f41a86752c7d04ab258ce9ed5651f6a7e",
    # KaTeX 0.16.11（仅含核心 JS/CSS、auto-render、LICENSE 与 20 个 woff2 字体）
    "katex/LICENSE": "766ccc1f306c885aa45542a9846bbd0a505b27a0374f146778171c2254ce18e3",
    "katex/contrib/auto-render.min.js": "7b57d427ac6270677daf8d8380ded2cc73336f9149a167b8e1fe0d6ef66604ae",
    "katex/fonts/KaTeX_AMS-Regular.woff2": "0cdd387c9590a1a9f9794560022dbb59654a7d86f187aa0c81495ad42d3a7308",
    "katex/fonts/KaTeX_Caligraphic-Bold.woff2": "de7701e42cf1f4cf0b766c03fb27977207eee2f4fd5d76fa82188406da43ea4c",
    "katex/fonts/KaTeX_Caligraphic-Regular.woff2": "5d53e70ad607c2352162dec9e0923fb54ecdafaccbf604cd8dcf7d00facb989b",
    "katex/fonts/KaTeX_Fraktur-Bold.woff2": "74444efd593c005e3f4573b44524704c0af0a937fe911cca9e94068d0d140d3f",
    "katex/fonts/KaTeX_Fraktur-Regular.woff2": "51814d270d06ff0255dba0799994fa4d8c84d11f09951d47595f4abb1f3602dc",
    "katex/fonts/KaTeX_Main-Bold.woff2": "0f60d1b897938ec918c8ce073092411baf9438f6739465693ff18b0f9d20b021",
    "katex/fonts/KaTeX_Main-BoldItalic.woff2": "99cd42a3c072d918f2f44984a807cf7aa16e13545fd0875fc07c6c65f99e715b",
    "katex/fonts/KaTeX_Main-Italic.woff2": "97479ca6cce906abc961ecac96faa5f9ca2e61b8e7670d475826bcdee9a7c267",
    "katex/fonts/KaTeX_Main-Regular.woff2": "c2342cd8b869e01752a9321dc17213fc40d4d04c79688c1d43f2cf316abd7866",
    "katex/fonts/KaTeX_Math-BoldItalic.woff2": "dc47344dbb6cb5b655c8460d561f4df5f501b90c804ad3c6cec65fe322351ab1",
    "katex/fonts/KaTeX_Math-Italic.woff2": "7af58c5ec8f132a2ddde9027c6d7814decce4d3b822a11192a42a20e2e973264",
    "katex/fonts/KaTeX_SansSerif-Bold.woff2": "e99ae51144bf1232efcc1bfe5add36262c6866b0faab24fa75740e1b98577a62",
    "katex/fonts/KaTeX_SansSerif-Italic.woff2": "00b26ac825e2095056396e0553b8ac26d3f8ad158c3826e28b4c45b385c4714a",
    "katex/fonts/KaTeX_SansSerif-Regular.woff2": "68e8c73ef42afd3ccec58bf0fba302cce448938e7fc020a5e31f8a952eee1342",
    "katex/fonts/KaTeX_Script-Regular.woff2": "036d4e95149b69ff9bcc0cd55771efeb25ffa3947293e69acd78d5ac328c684b",
    "katex/fonts/KaTeX_Size1-Regular.woff2": "6b47c40166b6dbe21a5dfca7718413f2147fd2399be1ba605d8ad39cedf25dfe",
    "katex/fonts/KaTeX_Size2-Regular.woff2": "d04c54219f9eaec6d4d4fd42dfb28785975a4794d6b2fc71e566b9cd6db842dd",
    "katex/fonts/KaTeX_Size3-Regular.woff2": "73d591271b1604960cb10bb90fee021670af7297017e0e98480b332d11f51995",
    "katex/fonts/KaTeX_Size4-Regular.woff2": "a4af7d414440a1c1790825cfb700cf9cf43b0f2c4b04f0ebc523011ad9853ec0",
    "katex/fonts/KaTeX_Typewriter-Regular.woff2": "71d517d67827787cfabdf186914cc3358eda539e37931941f2b2fd4a21f68c0b",
    "katex/katex.min.css": "717bc9ae7853b61f0f76455dddf0ecd4f527a783f42de2ac24684899c1c46258",
    "katex/katex.min.js": "e6bfe5deebd4c7ccd272055bab63bd3ab2c73b907b6e6a22d352740a81381fd4",
}

EXPECTED_KATEX_SRI_SHA384: dict[str, str] = {
    "katex/katex.min.js": "sha384-7zkQWkzuo3B5mTepMUcHkMB5jZaolc2xDwL6VFqjFALcbeS9Ggm/Yr2r3Dy4lfFg",
    "katex/katex.min.css": "sha384-nB0miv6/jRmo5UMMR1wu3Gz6NLsoTkbqJghGIsx//Rlm+ZU03BU6SQNC66uf4l5+",
    "katex/contrib/auto-render.min.js": "sha384-43gviWU0YVjaDtb/GhzOouOXtZMP/7XUzwPTstBeZFe/+rCMvRwr4yROQP43s0Xk",
}

FORBIDDEN_HOSTS = (
    "fonts.googleapis.com",
    "fonts.gstatic.com",
    "cdn.jsdelivr.net",
)

# 提取 HTML 中所有会发起外部资源加载的属性值（link/script/img/source/audio/video/iframe/embed/object）
RESOURCE_ATTRS: dict[str, tuple[str, ...]] = {
    "link": ("href",),
    "script": ("src",),
    "img": ("src", "srcset"),
    "source": ("src", "srcset"),
    "audio": ("src",),
    "video": ("src", "poster"),
    "iframe": ("src",),
    "embed": ("src",),
    "object": ("data",),
}


class _ResourceURLCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.urls: list[tuple[str, str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        wanted = RESOURCE_ATTRS.get(tag.lower())
        if not wanted:
            return
        for name, value in attrs:
            if name.lower() in wanted and value:
                self.urls.append((tag.lower(), name.lower(), value.strip()))


def _assert_no_external_resources(html: str, page_label: str) -> None:
    """断言页面 HTML 中无任何 CDN / Google Fonts 及外部 http(s) 或协议相对资源链接。"""
    for host in FORBIDDEN_HOSTS:
        assert host not in html, f"{page_label} 仍包含被禁止的外部域名 {host}"

    collector = _ResourceURLCollector()
    collector.feed(html)
    for tag, attr, value in collector.urls:
        lower = value.lower()
        assert not lower.startswith(("http://", "https://", "//")), (
            f"{page_label} 的 <{tag} {attr}> 存在外部资源链接：{value}"
        )

    # 同样拦截 <style> 或内联样式中的外部 url(...) / @import
    assert not re.search(r"url\(\s*['\"]?(?:https?:)?//", html, re.IGNORECASE), (
        f"{page_label} 的样式中存在外部 url(...)"
    )
    assert not re.search(r"@import\s+[^;]*(?:https?:)?//", html, re.IGNORECASE), (
        f"{page_label} 的样式中存在外部 @import"
    )


def test_q3_legacy_upload_script_removed():
    """Q3：遗留脚本 packaging/upload_release_asset.py 已删除。"""
    assert not (REPO_ROOT / "packaging" / "upload_release_asset.py").exists()


def test_q4_all_vendor_files_exist_and_match_verified_sha256():
    """Q4：vendor 目录下全部 31 个文件齐全（不多不少），且 SHA-256 与上游校验值完全一致。"""
    actual_files = sorted(
        p.relative_to(VENDOR_DIR).as_posix()
        for p in VENDOR_DIR.rglob("*")
        if p.is_file()
    )
    assert actual_files == sorted(EXPECTED_VENDOR_SHA256.keys())

    for rel, expected_sha256 in EXPECTED_VENDOR_SHA256.items():
        raw = (VENDOR_DIR / rel).read_bytes()
        actual_sha256 = hashlib.sha256(raw).hexdigest()
        assert actual_sha256 == expected_sha256, f"{rel} 的 SHA-256 不匹配"

    for rel, expected_sri in EXPECTED_KATEX_SRI_SHA384.items():
        raw = (VENDOR_DIR / rel).read_bytes()
        actual_sri = "sha384-" + base64.b64encode(hashlib.sha384(raw).digest()).decode("ascii")
        assert actual_sri == expected_sri, f"{rel} 的 SHA-384 SRI 不匹配"

    # 校验 fonts.css 引用的所有本地 woff2 均存在，且仅限定 latin / latin-ext
    fonts_css = (VENDOR_DIR / "fonts" / "fonts.css").read_text(encoding="utf-8")
    referenced = re.findall(r'url\("\./([^"]+)"\)', fonts_css)
    assert sorted(referenced) == [
        "inter-latin-ext-wght-normal.woff2",
        "inter-latin-wght-normal.woff2",
        "jetbrains-mono-latin-ext-wght-normal.woff2",
        "jetbrains-mono-latin-wght-normal.woff2",
    ]
    for name in referenced:
        assert (VENDOR_DIR / "fonts" / name).is_file()
    assert 'font-family: "Inter"' in fonts_css
    assert 'font-family: "JetBrains Mono"' in fonts_css

    # 校验全部本地样式表均无外部 http(s) url(...) 或 @import，且六套主题字体回退栈包含所需字体
    for css_path in (
        VENDOR_DIR / "fonts" / "fonts.css",
        VENDOR_DIR / "katex" / "katex.min.css",
        *sorted((REPO_ROOT / "src" / "lecture_analyzer" / "web" / "static").glob("*.css")),
    ):
        css_text = css_path.read_text(encoding="utf-8")
        assert not re.search(r"url\(\s*['\"]?(?:https?:)?//", css_text, re.IGNORECASE), f"{css_path.name} 含外部 url"
        assert not re.search(r"@import\s+[^;]*(?:https?:)?//", css_text, re.IGNORECASE), f"{css_path.name} 含外部 @import"

    # 界面字体和老师原话的字体都定在 shell.css 开头：中文、西文、韩文各有自带的和系统的两层
    shell_css = (REPO_ROOT / "src" / "lecture_analyzer" / "web" / "static" / "shell.css").read_text(encoding="utf-8")
    face, said = (re.search(rf"--{name}: ([^;]+);", shell_css).group(1) for name in ("font-ui", "font-said"))
    for font_name in ('"Inter"', '"Noto Sans SC"', '"Noto Sans KR"', '"Microsoft YaHei UI"', '"Malgun Gothic"'):
        assert font_name in face, f"--font-ui 缺少预期字体回退 {font_name}"
    for font_name in ('"Noto Serif SC"', '"Songti SC"', '"SimSun"', '"Malgun Gothic"'):
        assert font_name in said, f"--font-said 缺少预期字体回退 {font_name}"


def test_q4_all_pages_have_zero_external_resource_links(m1_env):
    """Q4：渲染书架、课程、讲阅读页、总复习、考前报告、问答、资料、设置、任务、错误页与 setup 页，零外部资源链接。"""
    _run(m1_env)
    db = m1_env.cfg.data_dir / "lecture.db"
    with Library(db) as library:
        course = library.course_by_id(m1_env.course_id)
        material = import_materials(
            library,
            m1_env.cfg.data_dir,
            course,
            [_pdf(m1_env.tmp_path / "离线课件.pdf", 1)],
            "slides",
            report=lambda _: None,
        ).materials[0]
        MaterialStore(library).set_lecture_pages(m1_env.lecture_id, [], "auto")
        report_id = ReportStore(library).add(
            course,
            "考前报告 2026-11-26 22:00",
            {},
            {
                "version": 2,
                "course": course.name,
                "generated_at": "2026-11-26T22:00:00",
                "models": ["claude"],
                "warnings": [],
                "scope": {"lectures": [3], "materials": []},
                "points": [
                    {
                        "rank": 1,
                        "key": 1,
                        "name": "阿司匹林的剂量分段",
                        "priority": 3,
                        "types": ["简答题"],
                        "summary_md": "公式 $E = mc^2$",
                    }
                ],
                "excluded": [],
            },
            ["claude"],
        )
        job = JobStore(library).add(course, "review", {})

    client = _client(m1_env)
    pages_200 = [
        ("书架", "/"),
        ("新建课程", "/courses/new"),
        ("课程", f"/courses/{m1_env.course_id}"),
        ("课程设置", f"/courses/{m1_env.course_id}/settings"),
        ("讲阅读页", f"/lectures/{m1_env.lecture_id}"),
        ("总复习", f"/courses/{m1_env.course_id}/review"),
        ("总复习·按题型", f"/courses/{m1_env.course_id}/review?mode=types"),
        ("总复习·AI 整理", f"/courses/{m1_env.course_id}/review?mode=ai"),
        ("考前报告", f"/reports/{report_id}"),
        ("问答", f"/courses/{m1_env.course_id}/qa"),
        ("资料", f"/materials/{material.id}"),
        ("设置", "/settings"),
        ("首次欢迎设置", "/settings?welcome=1"),
        ("任务列表", "/jobs"),
        ("任务详情", f"/jobs/{job.id}"),
    ]

    katex_pages = {"讲阅读页", "总复习", "考前报告", "问答", "资料"}

    for label, path in pages_200:
        resp = client.get(path)
        assert resp.status_code == 200, f"{label} ({path}) 返回 {resp.status_code}"
        html = resp.text
        _assert_no_external_resources(html, f"{label} ({path})")
        # 所有页面都先引入本地 fonts.css，再引入 covers.css、shell.css 和自己那份；重做前的 style.css、app.js 已经删掉，谁都不能再引
        assert "/static/vendor/fonts/fonts.css?v=" in html, f"{label} 缺少本地 fonts.css"
        order = [html.index(f"/static/{name}?v=") for name in ("vendor/fonts/fonts.css", "covers.css", "shell.css")]
        own = re.findall(r'<link rel="stylesheet" href="/static/((?:shelf|review|lesson|pages)\.css)\?v=', html)
        assert len(own) == 1 and html.index(f"/static/{own[0]}") > order[-1], f"{label} 应该只引用自己那份样式"
        assert order == sorted(order) and '<html class="ui"' in html and "/static/shell.js?v=" in html, label
        for name in set(re.findall(r"/static/([^?\"']+)\?v=", html)):
            assert (REPO_ROOT / "src" / "lecture_analyzer" / "web" / "static" / name).is_file(), f"{label} 引用了不存在的 {name}"

        if label in katex_pages:
            css_pos = html.index("/static/vendor/katex/katex.min.css?v=")
            katex_js = "/static/vendor/katex/katex.min.js?v="
            if label == "总复习":  # 新版式：review.js 自己画公式，排在 KaTeX 后面
                auto = html.index("/static/vendor/katex/contrib/auto-render.min.js?v=")
                assert css_pos < html.index(katex_js) < auto < html.index("/static/review.js?v=")
                assert len(re.findall(r'<script defer src="/static/(?:vendor/katex/|review\.js)', html)) == 3
                continue
            reader_pos = html.index("/static/reader.js?v=")
            katex_pos = html.index(katex_js)
            auto_pos = html.index("/static/vendor/katex/contrib/auto-render.min.js?v=")
            assert css_pos < reader_pos < katex_pos < auto_pos, f"{label} 的 KaTeX 资源顺序错误"
            assert re.search(
                r'<script\s+defer\s+src="/static/vendor/katex/katex\.min\.js\?v=[^"]+"></script>',
                html,
            )
            assert re.search(
                r'<script\s+defer\s+src="/static/vendor/katex/contrib/auto-render\.min\.js\?v=[^"]+"\s+onload="renderMath\(\)"></script>',
                html,
            )

    # 错误页（404）也基于 layout.html，同样不得有外部资源链接
    err_resp = client.get("/courses/999999")
    assert err_resp.status_code == 404
    _assert_no_external_resources(err_resp.text, "错误页 (/courses/999999)")

    # 桌面首次设置页 setup.html（无 HTTP 服务，直接内联 shell.css 和 pages.css）：不得有任何外链或相对/本地 URL 坏链
    setup_html = setup_page()
    _assert_no_external_resources(setup_html, "setup.html")
    assert "/static/" not in setup_html
    assert "url(" not in setup_html


def test_q4_vendor_static_routes_return_200_and_correct_content_type(m1_env):
    """Q4：所有 /static/vendor/... 文件返回 200，且 woff2/css/js 的 Content-Type 正确。"""
    client = _client(m1_env)
    for rel in sorted(EXPECTED_VENDOR_SHA256):
        resp = client.get(f"/static/vendor/{rel}")
        assert resp.status_code == 200, f"/static/vendor/{rel} 返回 {resp.status_code}"
        assert resp.content == (VENDOR_DIR / rel).read_bytes()
        ctype = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if rel.endswith(".woff2"):
            assert ctype == "font/woff2", f"{rel} 的 Content-Type 应为 font/woff2，实际为 {ctype}"
        elif rel.endswith(".css"):
            assert ctype == "text/css", f"{rel} 的 Content-Type 应为 text/css，实际为 {ctype}"
        elif rel.endswith(".js"):
            assert ctype in ("text/javascript", "application/javascript"), (
                f"{rel} 的 Content-Type 异常：{ctype}"
            )


def test_q4_static_version_tracks_vendor_subdirs_and_computes_once_on_startup(tmp_path: Path, example_config: Path, monkeypatch):
    """Q4：_static_version() 递归感知 vendor 子目录变更，且应用启动时仅计算一次。"""
    static_root = tmp_path / "static"
    katex_file = static_root / "vendor" / "katex" / "katex.min.js"
    font_file = static_root / "vendor" / "fonts" / "inter-latin-wght-normal.woff2"
    style_file = static_root / "shell.css"
    for p in (katex_file, font_file, style_file):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"v1")

    base_ns = 1_700_000_000_000_000_000
    for p in (katex_file, font_file, style_file):
        os.utime(p, ns=(base_ns, base_ns))
    v1 = web_app._static_version(static_root)

    # 仅更新 vendor/katex 子目录文件的修改时间，版本号必须刷新
    os.utime(katex_file, ns=(base_ns + 1_000_000, base_ns + 1_000_000))
    v2 = web_app._static_version(static_root)
    assert v2 != v1

    # 仅更新 vendor/fonts 子目录文件的修改时间，版本号必须再次刷新
    os.utime(font_file, ns=(base_ns + 2_000_000, base_ns + 2_000_000))
    v3 = web_app._static_version(static_root)
    assert v3 != v2

    # 应用启动时只调用一次 _static_version，不随请求重复遍历磁盘
    calls = 0
    original = web_app._static_version

    def counted(static_dir: Path | None = None) -> str:
        nonlocal calls
        calls += 1
        return original(static_dir)

    monkeypatch.setattr(web_app, "_static_version", counted)
    from lecture_analyzer.config import load_config

    app = web_app.create_app(load_config(example_config))
    assert calls == 1
    client = TestClient(app, base_url="http://127.0.0.1")
    assert client.get("/").status_code == 200
    assert client.get("/settings").status_code == 200
    assert client.get("/jobs").status_code == 200
    assert calls == 1


def test_q4_notices_include_katex_and_fonts_licenses(tmp_path: Path):
    """Q4：packaging/notices.py 生成的 THIRD-PARTY-NOTICES.txt 包含 KaTeX、Inter 与 JetBrains Mono 许可声明。"""
    out = tmp_path / "THIRD-PARTY-NOTICES.txt"
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "packaging" / "notices.py"), str(out)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    text = out.read_text(encoding="utf-8")
    assert "KaTeX 0.16.11（MIT License）" in text
    assert "Inter 字体（@fontsource-variable/inter 5.3.0；SIL Open Font License 1.1）" in text
    assert "JetBrains Mono 字体（@fontsource-variable/jetbrains-mono 5.3.0；SIL Open Font License 1.1）" in text
    assert (VENDOR_DIR / "katex" / "LICENSE").is_file()
    assert (VENDOR_DIR / "fonts" / "LICENSE-Inter.txt").is_file()
    assert (VENDOR_DIR / "fonts" / "LICENSE-JetBrainsMono.txt").is_file()
