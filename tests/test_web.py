from fastapi.testclient import TestClient

from lecture_analyzer.course import CourseSettings
from lecture_analyzer.library import Library
from lecture_analyzer.pipeline.run import LectureRunner
from lecture_analyzer.web import create_app
from lecture_analyzer.web.app import render_markdown

BASE = "http://127.0.0.1"


def _processed_client(env) -> TestClient:
    with Library(env.cfg.data_dir / "lecture.db") as library:
        LectureRunner(env.cfg, library, library.lecture_by_id(env.lecture_id), report=lambda _: None).run()
    return TestClient(create_app(env.cfg), base_url=BASE, follow_redirects=False)


def _post(client: TestClient, url: str, **fields):
    token = client.app.state.csrf_token
    return client.post(url, data={"csrf": token, **fields})


def test_shelf_shows_course_books(m1_env):
    page = _processed_client(m1_env).get("/")
    assert page.status_code == 200
    assert "药理学" in page.text and "1 讲" in page.text and "已上架 1" in page.text
    assert f'href="/courses/{m1_env.course_id}"' in page.text and "复习 0/1 个知识点" in page.text


def test_course_page_lists_lectures_and_knowledge_points(m1_env):
    page = _processed_client(m1_env).get(f"/courses/{m1_env.course_id}")
    assert page.status_code == 200
    assert "第 3 讲" in page.text and "量效关系" in page.text
    assert "药理学总论" in page.text and "阿司匹林的剂量分段" in page.text
    assert f'href="/lectures/{m1_env.lecture_id}?t=2000"' in page.text  # 知识点出处第 3 句从 2 秒开始
    assert f'href="/courses/{m1_env.course_id}/review"' in page.text


def test_lecture_page_has_notes_memory_player_and_forms(m1_env):
    client = _processed_client(m1_env)
    page = client.get(f"/lectures/{m1_env.lecture_id}")
    assert page.status_code == 200
    assert "阿司匹林的剂量分段" in page.text and 'data-t="2000"' in page.text
    assert f'src="/media/{m1_env.lecture_id}/1"' in page.text and 'id="parts-data"' in page.text
    assert "首次讲" in page.text and "K1 阿司匹林的剂量分段" in page.text
    assert "未找到原话" in page.text and "通过" in page.text
    assert client.app.state.csrf_token in page.text  # 表单带着令牌


def test_multi_part_lecture_plays_as_one(m1_env):
    # M4 验收：多节的讲像被分成了几段——原生控件只显示当前这一节，转写里插着「第 N 节」
    client = _processed_client(m1_env)
    assert 'id="player-controls"' not in client.get(f"/lectures/{m1_env.lecture_id}").text  # 一节：原生控件就是整讲
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        library.set_part_duration(m1_env.lecture_id, 1, 2_688_512)
        library.add_part(m1_env.lecture_id, m1_env.media)
        unknown = client.get(f"/lectures/{m1_env.lecture_id}").text
        library.set_part_duration(m1_env.lecture_id, 2, 2_678_720)
    assert 'id="player-controls"' not in unknown  # 还有节的时长未知（抽音频之前）：保留原生控件逐节播放
    page = client.get(f"/lectures/{m1_env.lecture_id}").text
    assert 'id="player-controls"' in page and 'max="5367232"' in page and "/ 1:29:27" in page  # 整讲一条进度条
    assert '"offset": 2688512' in page and "第 2 节" not in page  # 第 2 节接在整讲时间轴上，转写不插分节线
    assert 'class="pc-full"' not in page  # 音频没有全屏


def test_old_book_link_redirects(m1_env):
    response = _processed_client(m1_env).get(f"/books/{m1_env.lecture_id}")
    assert response.status_code == 301 and response.headers["location"] == f"/lectures/{m1_env.lecture_id}"


def test_media_parts_support_range_requests(m1_env):
    client = _processed_client(m1_env)
    response = client.get(f"/media/{m1_env.lecture_id}/1", headers={"Range": "bytes=0-99"})
    assert response.status_code == 206 and len(response.content) == 100
    assert client.get(f"/media/{m1_env.lecture_id}/2").status_code == 404


def test_media_never_served_as_html(m1_env):
    evil = m1_env.tmp_path / "evil.html"
    evil.write_text("<script>alert(1)</script>", encoding="utf-8")
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        library.add_part(m1_env.lecture_id, evil)
    client = TestClient(create_app(m1_env.cfg), base_url=BASE)
    response = client.get(f"/media/{m1_env.lecture_id}/2")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["x-content-type-options"] == "nosniff"
    audio = client.get(f"/media/{m1_env.lecture_id}/1")
    assert audio.status_code == 200 and audio.headers["content-type"].startswith("audio/")
    assert audio.headers["x-content-type-options"] == "nosniff"
    svg = m1_env.tmp_path / "evil.svg"
    svg.write_text("<svg onload=alert(1)></svg>", encoding="utf-8")
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        library.add_part(m1_env.lecture_id, svg)
    svg_response = client.get(f"/media/{m1_env.lecture_id}/3")
    assert svg_response.status_code == 200
    assert svg_response.headers["content-type"] == "application/octet-stream"
    assert svg_response.headers["x-content-type-options"] == "nosniff"


def test_unknown_pages_are_404(m1_env):
    client = _processed_client(m1_env)
    assert client.get("/lectures/999").status_code == 404
    assert client.get("/courses/999").status_code == 404
    assert client.get("/media/999/1").status_code == 404


def test_missing_media_file_is_404(m1_env):
    client = _processed_client(m1_env)
    m1_env.media.unlink()
    assert client.get(f"/media/{m1_env.lecture_id}/1").status_code == 404


def test_json_api(m1_env):
    client = _processed_client(m1_env)
    lecture = client.get(f"/api/lectures/{m1_env.lecture_id}").json()
    assert lecture["schema_version"] == 3 and lecture["notes"]["title"] == "量效关系"
    book = client.get(f"/api/courses/{m1_env.course_id}").json()
    assert book["course"]["name"] == "药理学" and book["knowledge_points"][0]["key"] == 1


def test_api_errors_are_json(m1_env):
    client = TestClient(create_app(m1_env.cfg), base_url=BASE)
    for url, message in (("/api/jobs/999999", "没有这个任务"),
                         ("/api/courses/999999", "没有这门课"),
                         ("/api/lectures/999999", "没有这一讲")):
        response = client.get(url)
        assert response.status_code == 404
        assert response.headers["content-type"].startswith("application/json")
        assert response.json()["error"] == message
    method_not_allowed = client.post("/api/jobs")
    assert method_not_allowed.status_code == 405 and "GET" in method_not_allowed.headers["allow"]
    page = client.get("/courses/999999")
    assert page.status_code == 404 and "text/html" in page.headers["content-type"]


def test_foreign_host_is_rejected(m1_env):
    """防 DNS rebinding：Host 不是本机时拒绝，连只读页面也不给。"""
    _processed_client(m1_env)
    evil = TestClient(create_app(m1_env.cfg), base_url="http://attacker.example")
    assert evil.get("/").status_code == 400
    assert TestClient(create_app(m1_env.cfg), base_url="http://localhost:8765").get("/").status_code == 200


def test_writes_require_token_and_small_body(m1_env):
    client = _processed_client(m1_env)
    url = f"/lectures/{m1_env.lecture_id}/tags"
    assert client.post(url, data={"tag": "期末重点"}).status_code == 403
    assert client.post(url, data={"tag": "期末重点", "csrf": "猜的令牌"}).status_code == 403
    assert _post(client, url, tag="期末重点", padding="x" * 5000).status_code == 413
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        assert library.tags(m1_env.lecture_id) == []


def test_tags_can_be_added_and_removed(m1_env):
    client = _processed_client(m1_env)
    added = _post(client, f"/lectures/{m1_env.lecture_id}/tags", tag="期末重点")
    assert added.status_code == 303 and added.headers["location"] == f"/lectures/{m1_env.lecture_id}#organize"
    course_page = client.get(f"/courses/{m1_env.course_id}?tag=期末重点")
    assert "量效关系" in course_page.text
    assert "没有带这个标签的讲" in client.get(f"/courses/{m1_env.course_id}?tag=已复习").text
    bad = _post(client, f"/lectures/{m1_env.lecture_id}/tags", tag="x" * 30)
    assert bad.status_code == 400 and "标签" in bad.text
    _post(client, f"/lectures/{m1_env.lecture_id}/tags/remove", tag="期末重点")
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        assert library.tags(m1_env.lecture_id) == []


def test_review_progress_toggle(m1_env):
    client = _processed_client(m1_env)
    url = f"/courses/{m1_env.course_id}/reviewed"
    response = _post(client, url, name="阿司匹林的剂量分段", key="1", reviewed="1")
    assert response.status_code == 303 and response.headers["location"] == f"/courses/{m1_env.course_id}#k-1"
    assert "复习 1/1 个知识点" in client.get("/").text
    _post(client, url, name="阿司匹林的剂量分段", key="1", reviewed="0", back="review")
    assert "复习 0/1 个知识点" in client.get("/").text
    assert _post(client, url, name="", key="1", reviewed="1").status_code == 400


def test_course_order_and_lecture_move(m1_env):
    client = _processed_client(m1_env)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        other = library.add_course("病毒学", CourseSettings(subject="药理学"))
    assert _post(client, f"/courses/{other.id}/position", direction="up").status_code == 303
    page = client.get("/").text
    assert page.index(f'href="/courses/{other.id}"') < page.index(f'href="/courses/{m1_env.course_id}"')
    assert _post(client, f"/courses/{other.id}/position", direction="sideways").status_code == 400

    moved = _post(client, f"/lectures/{m1_env.lecture_id}/move", course_id=str(other.id), seq="")
    assert moved.status_code == 303
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        lecture = library.lecture_by_id(m1_env.lecture_id)
        assert lecture.course_id == other.id and lecture.seq == 3
        assert lecture.step_state("integrate") == "" and lecture.step_state("extract") == "done"  # 学科相同，只需重新整合
    assert (m1_env.cfg.data_dir / "books" / "病毒学" / "第03讲" / "lecture.json").is_file()
    assert not (m1_env.cfg.data_dir / "books" / "药理学" / "第03讲").exists()
    assert _post(client, f"/lectures/{m1_env.lecture_id}/move", course_id="abc").status_code == 400


def test_html_csp_and_pdf_attachment_without_csp(m1_env):
    from lecture_analyzer.qa_attachments import save_attachment
    from lecture_analyzer.web.app import CONTENT_SECURITY_POLICY

    client = TestClient(create_app(m1_env.cfg), base_url=BASE)
    page = client.get("/")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert page.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    attachment = save_attachment(
        m1_env.cfg.data_dir, m1_env.course_id, "资料.pdf", b"%PDF-1.4\n%%EOF\n"
    )
    pdf = client.get(f"/courses/{m1_env.course_id}/qa/attachments/{attachment.id}")
    assert pdf.status_code == 200 and pdf.headers["content-type"].startswith("application/pdf")
    assert "content-security-policy" not in pdf.headers
    static = client.get("/static/app.js")
    assert static.status_code == 200


def test_markdown_protects_math_and_blocks_raw_html():
    html = str(render_markdown("公式 $a*b*c$ 和 **重点**\n\n<script>alert(1)</script>"))
    assert "$a*b*c$" in html and "<strong>重点</strong>" in html
    assert "<script>" not in html and "&lt;script&gt;" in html


def test_markdown_bold_next_to_cjk_after_punctuation():
    html = str(render_markdown("최종 목적지가 **장(소장·대장)**인 바이러스, **육량체(hexamer)**가 생긴다"))
    assert "<strong>장(소장·대장)</strong>인" in html and "<strong>육량체(hexamer)</strong>가" in html
    assert "**" not in html


def test_markdown_bold_fix_does_not_unescape_html():
    html = str(render_markdown("**<b>x</b>(y)**가"))
    assert "<b>" not in html


def test_markdown_keeps_plain_numbers():
    """公式占位符不能和正文里的数字混淆。"""
    html = str(render_markdown("小于 75 mg 时 $x_1$，大于 300 mg 时 $x_2$"))
    assert "75 mg" in html and "300 mg" in html and "$x_1$" in html and "$x_2$" in html


def test_markdown_leaves_code_and_attributes_alone():
    html = str(render_markdown("price `$1` and `$2`"))
    assert "<code>$1</code>" in html and "<code>$2</code>" in html
    assert "<code>$x</code> costs $5" in str(render_markdown("`$x` costs $5"))
    html = str(render_markdown("`foo **bar** baz`"))
    assert "<code>foo **bar** baz</code>" in html and "<strong>" not in html
    html = str(render_markdown("```python\ndef f(**kw): return g(**kw)\n```"))
    assert "def f(**kw): return g(**kw)" in html and "<strong>" not in html
    assert 'href="https://example.com/**a**"' in str(render_markdown("[link](https://example.com/**a**)"))
    assert 'title="t **b** c"' in str(render_markdown('![alt](/a.png "t **b** c")'))
    html = str(render_markdown("| 指标 | 公式 |\n|---|---|\n| 灵敏度 | $P(+|D)$ |"))
    assert "<td>$P(+|D)$</td>" in html
    assert "<strong>장($x$)</strong>인" in str(render_markdown("**장($x$)**인"))
    # 行首三反引号行内代码不能被当成围栏起点，避免把后续公式吞进代码块
    html = str(render_markdown("```foo``` and $a*b + c*d$\n\n```py\ny = 1\n```"))
    assert "<em>" not in html and "$a*b + c*d$" in html
    html = str(render_markdown("```a``` $x*y + z*w$\n```b```"))
    assert "<em>" not in html and "$x*y + z*w$" in html
    # 结束围栏比开栏更长（CommonMark 合法）：不能把后续正文和公式吞进代码块
    longer_close = "```python\nx = 1\n````\n\n公式 $a*b + c*d$，说明（english note）\n\n```py\ny = 2\n```\n"
    html = str(render_markdown(longer_close))
    assert "<em>" not in html and "$a*b + c*d$" in html


def test_markdown_image_src_whitelist_inline_and_reference():
    allowed = [
        ("/static/page.png", '<img src="/static/page.png"'),
        ("data:image/png;base64,AAAA", '<img src="data:image/png;base64,AAAA"'),
        ("data:image/webp;base64,BBBB", '<img src="data:image/webp;base64,BBBB"'),
    ]
    blocked = [
        "http://evil.example/x.png", "https://evil.example/x.png", "//evil.example/x.png",
        "data:image/svg+xml;base64,AAAA", "a.png",
    ]
    for src, expected in allowed:
        html = str(render_markdown(f"![示意图]({src})"))
        assert expected in html
    for src in blocked:
        html = str(render_markdown(f"![外链图]({src})"))
        assert "<img" not in html and "外链图" in html

    # 「/\」开头在浏览器里等同协议相对地址：白名单本身就要拒绝，不依赖 markdown-it 先编码反斜杠。
    from lecture_analyzer.web.rendering import _image_src_allowed

    assert not _image_src_allowed("/\\evil.example/x.png")
    assert not _image_src_allowed("//evil.example/x.png")
    assert _image_src_allowed("/static/page.png")

    # 引用式图片与行内图片共用 image 渲染规则，同样走白名单。
    safe_ref = str(render_markdown("![站点图][pic]\n\n[pic]: /static/ref.png"))
    assert '<img src="/static/ref.png"' in safe_ref
    unsafe_ref = str(render_markdown("![远程图][pic]\n\n[pic]: https://evil.example/ref.png"))
    assert "<img" not in unsafe_ref and "远程图" in unsafe_ref


def test_markdown_placeholder_cannot_collide():
    html = str(render_markdown("a \ue0000\ue001 and $x^2$"))
    assert "a \ue0000\ue001 and" in html and html.count("$x^2$") == 1
    # 实体解码出来的私用区字符同样不能命中占位符
    assert str(render_markdown("a &#xE000;0&#xE001; and $x^2$")).count("$x^2$") == 1


def test_empty_library_shows_help(example_config):
    from lecture_analyzer.config import load_config

    page = TestClient(create_app(load_config(example_config)), base_url=BASE).get("/")
    assert page.status_code == 200 and "书架还是空的" in page.text


def test_review_shows_must_points_and_folds_the_rest(m1_env, monkeypatch):
    """总复习每章只展开 ★★★ 必考知识点，其余折叠在章末；目录里非必考的条目淡化显示。"""
    from dataclasses import replace

    from lecture_analyzer.web import views

    real = views.review_book_with_plan

    def with_minor_point(library, course):
        chapters, planned, system = real(library, course)
        first = chapters[0]
        second = replace(first.entries[0], key=98, name="次重点概念", priority=2)
        minor = replace(first.entries[0], key=99, name="肝药酶诱导", priority=1)
        return [replace(first, entries=[*first.entries, second, minor]), *chapters[1:]], planned, system

    monkeypatch.setattr(views, "review_book_with_plan", with_minor_point)
    page = _processed_client(m1_env).get(f"/courses/{m1_env.course_id}/review").text
    folded = page.index('<details class="rest-points">')
    assert page.index('id="k-1"') < folded and page.index('id="k-98"') < folded  # 默认展开 ★★ 及以上
    assert folded < page.index('id="k-99"')
    assert "其余 1 个一般知识点（★" in page and 'class="toc-rest"><a href="#k-99"' in page
    focus = _processed_client(m1_env).get(f"/courses/{m1_env.course_id}/review?focus=1").text
    assert "次重点概念" in focus and "肝药酶诱导" not in focus and "rest-points" not in focus  # 只看重点保留 ★★


def test_course_knowledge_shows_must_points_and_folds_the_rest(m1_env, monkeypatch):
    """课程页的知识点体系每章只展开 ★★★ 必考知识点，其余折叠；整章没有必考知识点时也只显示折叠区。"""
    from dataclasses import replace

    from lecture_analyzer.web import views

    real = views._kp_chapters

    def with_minor_points(library, course):
        chapters = real(library, course)
        name, rows = chapters[0]
        first = rows[0]
        minor = replace(first, kp=replace(first.kp, key=99, name="肝药酶诱导"), priority=1)
        other = replace(first, kp=replace(first.kp, key=98, name="药物相互作用概述"), priority=2)
        return [(name, [*rows, minor]), ("附：其他", [other]), *chapters[1:]]

    monkeypatch.setattr(views, "_kp_chapters", with_minor_points)
    page = _processed_client(m1_env).get(f"/courses/{m1_env.course_id}").text
    folded = page.index('<details class="rest-points">')
    assert page.index('id="k-1"') < folded < page.index('id="k-99"')
    assert "本章其余 1 个知识点（★★ 及以下）" in page
    assert "本章没有必考知识点：1 个知识点（★★ 及以下）" in page
    assert page.rindex('<details class="rest-points">') < page.index('id="k-98"')


def test_knowledge_point_names_link_to_their_content(m1_env):
    """课程页、讲的页面上的知识点名称都链接到总复习里这个知识点的条目（要点、原话、例题、资料）。"""
    client = _processed_client(m1_env)
    target = f'href="/courses/{m1_env.course_id}/review#k-1"'
    course = client.get(f"/courses/{m1_env.course_id}").text
    assert f'<a class="kp-name" {target}>阿司匹林的剂量分段</a>' in course
    lecture = client.get(f"/lectures/{m1_env.lecture_id}").text
    assert f'<a class="kp-link" {target}>阿司匹林的剂量分段</a>' in lecture  # 讲内笔记的标题
    assert f'<a {target}>K1 阿司匹林的剂量分段</a>' in lecture
    assert f"/courses/{m1_env.course_id}#k-" not in course + lecture  # 不再指向只有名称的课程页条目
    review = client.get(f"/courses/{m1_env.course_id}/review").text
    assert 'id="k-1"' in review and "先背三段剂量" not in course  # 链接目标确实有内容


def test_course_page_shows_dual_review_mode_status(m1_env, monkeypatch):
    """课程页展示两种总复习的已生成状态与入口，且只读轻量键集合，不调用重型讲义构建。"""
    from lecture_analyzer.knowledge import CourseMemory
    from lecture_analyzer.web import views

    client = _processed_client(m1_env)
    monkeypatch.setattr(views, "review_book_with_plan",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("不应调用 review_book_with_plan")))
    monkeypatch.setattr(views, "type_review_book_with_plan",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("不应调用 type_review_book_with_plan")))

    empty_page = client.get(f"/courses/{m1_env.course_id}").text
    assert 'id="review-modes"' in empty_page
    assert "重点知识点：已生成 0/1 章" in empty_page
    assert "按题型复习：未生成" in empty_page
    assert f'href="/courses/{m1_env.course_id}/review"' in empty_page and "打开重点知识点" in empty_page
    assert f'href="/courses/{m1_env.course_id}/review?mode=types"' in empty_page and "打开按题型复习" in empty_page
    assert "进入总复习页可查看费用预估，并支持单章 / 单题型试看生成。" in empty_page
    assert f'action="/courses/{m1_env.course_id}/review/generate"' not in empty_page

    profile = m1_env.cfg.profile_for_step("review")
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        memory = CourseMemory(library)
        memory.save_review(m1_env.course_id, "药理学总论", "fp-1", '{"entries": []}', profile)
        memory.save_review(m1_env.course_id, "已删除旧章", "fp-old", '{"entries": []}', profile)
        memory.save_type_review(m1_env.course_id, "名词解释", "term", "fp-t1", '{"entries": []}', profile)
        memory.save_type_review(m1_env.course_id, "简答题", "short", "fp-t2", '{"entries": []}', profile)

    ready_page = client.get(f"/courses/{m1_env.course_id}").text
    assert "重点知识点：已生成 1/1 章" in ready_page
    assert "按题型复习：已生成 2 种题型" in ready_page
    assert "按题型复习：未生成" not in ready_page


def test_course_page_review_badge_shared_status_and_independent_plan_note_hints(m1_env):
    """11/R12：入口标记按章节/主项题型/待归类汇总，区分待更新/可升级；从未生成的 missing 不显示红标。"""
    import json
    import re
    from lecture_analyzer.exam_plans import ExamPlan, ExamPlanStore
    from lecture_analyzer.knowledge import CourseMemory
    from lecture_analyzer.pipeline.review import CourseMaterial, CURRENT_REVIEW_FORMAT_VERSION, plan_review
    from lecture_analyzer.pipeline.review_types import (
        StoredTypeAssignments, StoredTypeGroup, build_assignment_plan, plan_type_review_with_allocation,
    )
    from lecture_analyzer.web.views import review_status_summary

    client = _processed_client(m1_env)
    page = client.get(f"/courses/{m1_env.course_id}").text

    def badge(text: str) -> str:
        match = re.search(r"</svg>总复习(?: <span class=\"chip state-stale\">([^<]+)</span>)?</a>", text)
        return match.group(1) if match and match.group(1) else ""

    assert badge(page) == ""  # 从未生成（missing）不算待更新/待生成，不挂红标
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        store = ExamPlanStore(library)
        store.save_draft(course, ExamPlan(exam_form="闭卷"), "m")
        course, _ = store.confirm(library.course_by_id(course.id))
        memory = CourseMemory(library)
        profile = m1_env.cfg.profile_for_step("review")
        assign_plan = build_assignment_plan(library, course, CourseMaterial(library, course))
        memory.save_type_map(course.id, assign_plan.classify_fp,
                             StoredTypeAssignments(assignments={1: ["简答题"]}).model_dump_json(), profile)
        chapters = plan_review(library, course)
        planned, _ = plan_type_review_with_allocation(library, course, include_batches=False)
        primary = next(item for item in planned if item.input.primary)
        chapter_fp = chapters[0].fingerprint
        chapter_json = json.dumps({"overview_md": "", "entries": [],
                                   "format_version": CURRENT_REVIEW_FORMAT_VERSION}, ensure_ascii=False)
        type_json = StoredTypeGroup(strategy_md="", entries=[], format_version=CURRENT_REVIEW_FORMAT_VERSION).model_dump_json()

        def save_chapter_ready():
            memory.save_review(course.id, chapters[0].input.chapter, chapter_fp, chapter_json, profile)

        def save_ready():
            save_chapter_ready()
            memory.save_type_review(course.id, primary.input.target.name, primary.input.target.key,
                                    primary.fingerprint, type_json, profile)

        # R12：只用按章节模式并已全部生成，另一模式从未生成（missing）时不显示红标
        save_chapter_ready()
        summary = review_status_summary(library, course)
        assert summary.chapter["ready"] == 1 and summary.types["missing"] > 0
        assert summary.label == ""
        save_ready()
        assert review_status_summary(library, course).label == ""
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert badge(page) == ""

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        memory = CourseMemory(library)
        profile = m1_env.cfg.profile_for_step("review")
        # 仅主项题型 stale：入口应报待更新
        memory.save_type_review(course.id, primary.input.target.name, primary.input.target.key,
                                "old-fp", type_json, profile)
        assert review_status_summary(library, course).label == "待更新"
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert badge(page) == "待更新"

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        memory = CourseMemory(library)
        profile = m1_env.cfg.profile_for_step("review")
        # 题型恢复 ready，仅章节 stale：入口仍报待更新
        memory.save_type_review(course.id, primary.input.target.name, primary.input.target.key,
                                primary.fingerprint, type_json, profile)
        memory.save_review(course.id, chapters[0].input.chapter, "old-fp", chapter_json, profile)
        assert review_status_summary(library, course).label == "待更新"
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert badge(page) == "待更新"

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        memory = CourseMemory(library)
        profile = m1_env.cfg.profile_for_step("review")
        # 章节只是旧格式：可升级，不算待更新/待生成
        old_format = json.dumps({"overview_md": "", "entries": [], "format_version": 1}, ensure_ascii=False)
        memory.save_review(course.id, chapters[0].input.chapter, chapter_fp, old_format, profile)
        assert review_status_summary(library, course).label == "可升级"
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert badge(page) == "可升级"

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        memory = CourseMemory(library)
        profile = m1_env.cfg.profile_for_step("review")
        memory.save_review(course.id, chapters[0].input.chapter, chapter_fp, chapter_json, profile)
        # 未确认的方案规则修改与旧笔记各自独立提示，不混进入口标记
        store = ExamPlanStore(library)
        store.save_edit(course, ExamPlan(exam_form="闭卷", single_type_per_kp=True))
        library.set_step_extra(m1_env.lecture_id, "extract", plan_fp="old-note-plan")
        assert review_status_summary(library, course).label == ""
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert badge(page) == ""
    assert "当前有未确认的修改" in page and "的笔记按旧版考试方案整理" in page


