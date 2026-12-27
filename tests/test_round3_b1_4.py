"""第三轮第 1 批 B1-4 测试：总复习渲染修复与指纹不变性、下载接口（MD/SRT/总复习/book.json）、打印净化、字体非阻塞与 KaTeX 宏。"""

from __future__ import annotations

import json
import re
from urllib.parse import quote

from lecture_analyzer.asr.base import Segment
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.knowledge import CourseMemory
from lecture_analyzer.library import Library
from lecture_analyzer.pipeline.integrate import IntegrateContext, integrate_through
from lecture_analyzer.pipeline.review import (
    CourseMaterial,
    chapter_inputs,
    course_system_prompt,
    render_review_markdown,
    resolve_review,
    review_book,
)
from lecture_analyzer.pipeline.validate import validate_signals
from lecture_analyzer.schemas import LectureNotes, ReviewChapter

from .conftest import REPO_ROOT, RoutingProvider, dialog, make_profile
from .test_pipeline_run import _run
from .test_web_analysis import _client


def _setup_two_lectures_same_chapter(tmp_path):
    """构造同章两讲：K1 在第 1 讲，K2 与例题在第 2 讲，用于验证跨 KP 引用无第0讲、去重、例题正文与指纹不变性。"""
    library = Library(tmp_path / "lecture.db")
    course = library.add_course("药理B14", CourseSettings(subject="药理学"))
    l1 = library.add_lecture(course, 1, [tmp_path / "1.wav"])
    l2 = library.add_lecture(course, 2, [tmp_path / "2.wav"])
    n1 = LectureNotes(
        title="第一讲", outline=["概念一"], examples=[], homework=[],
        knowledge_points=[{"name": "概念一", "summary_md": "概念一要点", "slide_pages": [], "segment_ids": [1], "minutes": 5}],
        signals=[{"type": "emphasis", "knowledge_point": "概念一", "strength": 2, "quote": "重点一", "segment_ids": [1], "slide_pages": []}],
    )
    n2 = LectureNotes(
        title="第二讲", outline=["概念二"],
        examples=[{
            "title": "剂量计算例题", "problem_md": "已知半衰期 4 小时，求给药间隔。",
            "solution_md": "按公式计算得 4 小时。", "segment_ids": [1], "slide_pages": [],
        }],
        homework=[],
        knowledge_points=[{"name": "概念二", "summary_md": "概念二要点", "slide_pages": [], "segment_ids": [1], "minutes": 5}],
        signals=[],
    )
    for lec, notes in ((l1, n1), (l2, n2)):
        segs = [Segment(0, 2000, "重点一")]
        library.replace_segments(lec.id, segs)
        library.save_notes(lec.id, notes, "fake", "fake")
        library.replace_signals(lec.id, validate_signals(notes.signals, segs))
        library.set_step(lec.id, "extract", "done")
        library.set_step(lec.id, "validate", "done")
    ints = [
        json.dumps({"knowledge_points": [{"note_kp": 1, "target": "new", "name": "概念一", "chapter": "总论", "role": "first", "aliases": []}], "signals": [{"signal": 1, "note_kp": 1}], "references": []}, ensure_ascii=False),
        json.dumps({"knowledge_points": [{"note_kp": 1, "target": "new", "name": "概念二", "chapter": "总论", "role": "first", "aliases": []}], "signals": [], "references": []}, ensure_ascii=False),
    ]
    integrate_through(IntegrateContext(library, CourseMemory(library), RoutingProvider({"IntegrationResult": ints}, make_profile())), course, library.lecture_by_id(l2.id))
    return library, course, l1, l2


def test_b1_4_review_fingerprint_unchanged_before_and_after(tmp_path):
    """硬性约束：同一份输入 + 同一份提示词算出的章节指纹稳定；材料指纹与提示词文本解耦，改提示词不会变脏。"""
    library, course, _, _ = _setup_two_lectures_same_chapter(tmp_path)
    with library:
        ch = chapter_inputs(CourseMaterial(library, course))[0]
        fp = ch.fingerprint(course_system_prompt(library, course))
        # v0.8 基线更新：prompts/review.md 补了「每条一个子维度、1–3 句讲透」的软节奏规则
        assert fp == "f34483ba0e127c78"
        # 存库用的是材料指纹：不含内置提示词模板正文，所以上面的提示词升级不会把它标成待更新
        material_fp = ch.material_fingerprint(course)
        assert material_fp == "21e80ff23b11f020" and material_fp != fp


def test_b1_4_review_no_lecture_zero_no_duplicate_refs_and_includes_example_body(tmp_path):
    """D-10 / A-4 回归：总复习跨 KP 引用不出现第0讲、自动去重，且总复习.md 包含例题题干与解答正文、无空行粘连。

    v0.7.0 起导出不带依据：老师原话不再出现在 .md 里（页面上仍可选展示），例题正文照旧保留。
    """
    library, course, l1, l2 = _setup_two_lectures_same_chapter(tmp_path)
    with library:
        material = CourseMaterial(library, course)
        ch = chapter_inputs(material)[0]
        output = ReviewChapter.model_validate({
            "overview_md": "本章导语",
            "entries": [{
                "kp": "K1",
                "summary_md": "综合要点正文",
                "sources": ["L1N1", "L1N1", "L2N1"],
                "emphasis": ["Q1", "Q1"],
                "examples": ["E1", "E1"],
            }],
        })
        stored = resolve_review(output, ch)
        fp = ch.material_fingerprint(course)
        CourseMemory(library).save_review(course.id, ch.chapter, fp, stored.model_dump_json(), make_profile())

        chapters = review_book(library, course)
        k1 = next(e for e in chapters[0].entries if e.key == 1)
        assert [s["seq"] for s in k1.sources] == [1, 2]
        assert len(k1.examples) == 1 and k1.examples[0]["seq"] == 2
        assert [q["quote"] for q in k1.quotes] == ["重点一"]  # 原话仍在数据模型里，页面可选展示

        md = render_review_markdown(course, chapters)
        assert "第0讲" not in md
        assert "已知半衰期 4 小时，求给药间隔。" in md
        assert "按公式计算得 4 小时。" in md
        assert "#### 例题：剂量计算例题" in md and "（第2讲）" not in md  # 例题标题不再带讲次
        assert "- 强调" not in md and "重点一" not in md  # 导出不含老师原话


def test_b1_4_download_endpoints_rfc5987_and_404(m1_env):
    """A-4 / B-3：单讲笔记 .md、转写 .srt、总复习 .md 与 book.json 下载接口均返回 RFC 5987 中文附件头，缺失返回 404。"""
    client = _client(m1_env)
    # 尚未处理前：笔记与转写下载返回 404；不存在的课程/讲返回 404
    assert client.get(f"/lectures/{m1_env.lecture_id}/markdown").status_code == 404
    assert client.get(f"/lectures/{m1_env.lecture_id}/srt").status_code == 404
    assert client.get("/lectures/999999/markdown").status_code == 404
    assert client.get("/lectures/999999/srt").status_code == 404
    assert client.get("/courses/999999/review/markdown").status_code == 404

    _run(m1_env)

    # 1. 单讲笔记 .md
    md_resp = client.get(f"/lectures/{m1_env.lecture_id}/markdown")
    assert md_resp.status_code == 200
    assert md_resp.headers["content-type"].startswith("text/markdown")
    assert f"filename*=UTF-8''{quote('药理学-第03讲-笔记.md')}" in md_resp.headers["content-disposition"]
    assert "阿司匹林的剂量分段" in md_resp.text

    # 2. 单讲转写 .srt
    srt_resp = client.get(f"/lectures/{m1_env.lecture_id}/srt")
    assert srt_resp.status_code == 200
    assert f"filename*=UTF-8''{quote('药理学-第03讲-转写.srt')}" in srt_resp.headers["content-disposition"]
    assert "00:00:00,000 --> 00:00:01,000\n上节课讲了受体。" in srt_resp.text
    assert "00:00:01,000 --> 00:00:02,000\n这个期末一定会考，" in srt_resp.text

    # 3. 总复习 .md
    rev_resp = client.get(f"/courses/{m1_env.course_id}/review/markdown")
    assert rev_resp.status_code == 200
    assert f"filename*=UTF-8''{quote('药理学-总复习.md')}" in rev_resp.headers["content-disposition"]
    assert "# 药理学 · 总复习" in rev_resp.text and "阿司匹林的剂量分段" in rev_resp.text

    # 4. book.json 下载模式附带下载头，默认接口仍返回纯 JSON
    api_resp = client.get(f"/api/courses/{m1_env.course_id}")
    assert api_resp.status_code == 200 and "content-disposition" not in api_resp.headers
    dl_resp = client.get(f"/api/courses/{m1_env.course_id}?download=1")
    assert dl_resp.status_code == 200
    assert f"filename*=UTF-8''{quote('药理学-book.json')}" in dl_resp.headers["content-disposition"]
    assert dl_resp.json()["course"]["name"] == "药理学"


def test_b1_4_non_blocking_fonts_katex_macro_and_print_purification(m1_env):
    """C-7 / C-8：Q4 离线内置后无外链字体与 CDN，各公式页使用本地 KaTeX 宏，阅读页/总复习具备下载打印入口与 .no-print 净化。"""
    _run(m1_env)
    client = _client(m1_env)

    lec_html = client.get(f"/lectures/{m1_env.lecture_id}").text
    # 已彻底移除 Google Fonts 与 jsDelivr 外链，改用本地离线字体与 KaTeX
    assert "fonts.googleapis.com" not in lec_html
    assert "fonts.gstatic.com" not in lec_html
    assert "cdn.jsdelivr.net" not in lec_html
    assert "/static/vendor/fonts/fonts.css?v=" in lec_html
    assert "/static/vendor/katex/katex.min.css?v=" in lec_html
    # 下载、打印按钮与打印净化类
    assert f'/lectures/{m1_env.lecture_id}/markdown' in lec_html
    assert f'/lectures/{m1_env.lecture_id}/srt' in lec_html
    manage = dialog(lec_html, "manage")  # 管理的几块都收进弹框，打印时整个不印
    # 打印和看重点是同一个小窗，「管理这一讲」里只有打开它的那一行
    card = dialog(lec_html, "export")
    assert 'data-dialog="export"' in manage and "data-print>直接打印</button>" in card and "data-print>" not in manage
    assert f'action="/lectures/{m1_env.lecture_id}/docx"' in card and "存成 Word</button>" in card
    word = client.get(f"/lectures/{m1_env.lecture_id}/docx?size=12")
    assert word.status_code == 200 and word.content[:2] == b"PK" and ".docx" in word.headers["content-disposition"]
    assert 'id="organize"' in manage and 'id="processing"' in manage

    rev_html = client.get(f"/courses/{m1_env.course_id}/review").text
    assert f'/courses/{m1_env.course_id}/review/markdown' in rev_html
    # 看重点：打印在顶上那个按钮的小窗里，脚本在 review.js；「标成看过」不进打印
    assert "data-print>直接打印</button>" in dialog(rev_html, "export")
    static = REPO_ROOT / "src" / "lecture_analyzer" / "web" / "static"
    assert "window.print()" in (static / "ui.js").read_text(encoding="utf-8")
    assert all("lec.printing(" in (static / name).read_text(encoding="utf-8") for name in ("review.js", "lecture.js"))
    review = (static / "review.css").read_text(encoding="utf-8").split("@media print")[-1]
    assert ".mark," in review[:review.index("display: none !important")]
    # 公用的：书脊、抽屉、小窗、提示条、听原话的小窗不印；一节课的：左边那条、播放条、时间按钮、标题旁边的按钮不印
    shell, lesson = ((static / name).read_text(encoding="utf-8").split("@media print") for name in ("shell.css", "lesson.css"))
    hidden = shell[1][:shell[1].index("display: none !important")]
    assert all(name in hidden for name in (".spine", ".flap", ".card", ".toast", ".dock", ".no-print"))
    assert re.search(r"\.side, \.player, #notice,[^{}]*\.time,[^{}]*\{ display: none !important; \}", lesson[-1])
    assert "/static/vendor/katex/katex.min.css?v=" in rev_html
