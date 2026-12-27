import re

from fastapi.testclient import TestClient

from lecture_analyzer.web import review_page
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.library import Library
from lecture_analyzer.pipeline.run import LectureRunner
from lecture_analyzer.web import create_app
from lecture_analyzer.web.app import render_markdown

from .conftest import dialog, notice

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
    assert "药理学" in page.text and "1 讲" in page.text and "从这个开始，一共 1 个重点" in page.text
    assert f'href="/courses/{m1_env.course_id}/review?mode=points&amp;keep=1#k-1"' in page.text


def test_course_page_lists_lectures_and_review_page_lists_knowledge_points(m1_env):
    """讲次在课程页，知识点挪到复习页：每个知识点带出处，点了从那一句开始听。"""
    client = _processed_client(m1_env)
    page = client.get(f"/courses/{m1_env.course_id}")
    assert page.status_code == 200
    assert "第 3 讲" in page.text and "量效关系" in page.text
    assert f'href="/courses/{m1_env.course_id}/review"' in page.text
    review = client.get(f"/courses/{m1_env.course_id}/review").text
    assert "药理学总论" in review and "阿司匹林的剂量分段" in review
    assert f'href="/lectures/{m1_env.lecture_id}?t=2000"' in review  # 知识点出处第 3 句从 2 秒开始


def test_lecture_page_has_notes_memory_player_and_forms(m1_env):
    client = _processed_client(m1_env)
    page = client.get(f"/lectures/{m1_env.lecture_id}")
    assert page.status_code == 200
    assert "阿司匹林的剂量分段" in page.text and 'data-t="2000"' in page.text
    assert f'src="/media/{m1_env.lecture_id}/1"' in page.text and 'id="parts-data"' in page.text
    assert page.text.count("这句没和录音核对上") == 1  # 两句原话，编造的那一句标出来
    assert client.app.state.csrf_token in page.text  # 表单带着令牌


def test_multi_part_lecture_plays_as_one(m1_env):
    # M4 验收：多节的讲像被分成了几段——原生控件只显示当前这一节，转写里插着「第 N 节」
    client = _processed_client(m1_env)
    assert 'id="timeline"' in client.get(f"/lectures/{m1_env.lecture_id}").text  # 一节也用同一条时间轴
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        spoken = library.segments(m1_env.lecture_id)
        library.replace_segments(m1_env.lecture_id, [])  # 刚添加、还没听写
        library.set_part_duration(m1_env.lecture_id, 1, 2_688_512)
        library.add_part(m1_env.lecture_id, m1_env.media)
        unknown = client.get(f"/lectures/{m1_env.lecture_id}").text
        library.set_part_duration(m1_env.lecture_id, 2, 2_678_720)
        library.replace_segments(m1_env.lecture_id, spoken)
    assert 'id="timeline"' not in unknown and " controls></audio>" in unknown  # 还有节的时长未知：用浏览器自带的播放条逐节放
    page = client.get(f"/lectures/{m1_env.lecture_id}").text
    assert " controls></audio>" not in page and 'aria-valuemax="5367232"' in page and "/ 1:29:27" in page  # 整讲一条时间轴
    assert '"offset": 2688512' in page and "第 2 节" not in page  # 第 2 节接在整讲时间轴上，转写不插分节线
    assert 'id="full-screen"' not in page and "看画面" not in page  # 音频没有画面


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
    for url, message in (("/api/jobs/999999", "没有这件事"),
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
    assert "没有带「已复习」标签的讲" in client.get(f"/courses/{m1_env.course_id}?tag=已复习").text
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
    assert "1 个重点都看过了" in client.get("/").text
    _post(client, url, name="阿司匹林的剂量分段", key="1", reviewed="0", back="review")
    assert "从这个开始，一共 1 个重点" in client.get("/").text
    assert _post(client, url, name="", key="1", reviewed="1").status_code == 400


def test_course_order_and_lecture_move(m1_env):
    client = _processed_client(m1_env)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        other = library.add_course("病毒学", CourseSettings(subject="药理学"))
    assert _post(client, f"/courses/{other.id}/position", direction="up").status_code == 303
    swap = client.get(f"/courses/{other.id}").text.split('id="flap-swap"', 1)[1]
    assert swap.index(f'href="/courses/{other.id}/review"') < swap.index(f'href="/courses/{m1_env.course_id}/review"')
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
    static = client.get("/static/ui.js")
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
    assert page.status_code == 200 and "书架还是空的" in page.text and 'href="/courses/new"' in page.text


def test_review_starts_at_stressed_and_folds_the_rest(m1_env, monkeypatch):
    """按章节打开时只看重点和强调过的（★★ 及以上）；讲过一次的也在页面里，选「全部」或带 #k-编号来都看得到。"""
    from dataclasses import replace

    real = review_page.review_book_with_plan

    def with_minor_point(library, course):
        chapters, planned, system = real(library, course)
        first = chapters[0]
        second = replace(first.entries[0], key=98, name="次重点概念", priority=2, quotes=[])
        minor = replace(first.entries[0], key=99, name="肝药酶诱导", priority=1, quotes=[])
        return [replace(first, entries=[*first.entries, second, minor]), *chapters[1:]], planned, system

    monkeypatch.setattr(review_page, "review_book_with_plan", with_minor_point)
    for query in ("", "?focus=1"):
        page = _processed_client(m1_env).get(f"/courses/{m1_env.course_id}/review{query}").text
        assert 'data-scope="key" data-start="k-1"' in page
        assert "重点和强调过的 <span data-n>2</span>" in page and "全部 <span data-n>3</span>" in page
        levels = dict(re.findall(r'<article class="leaves[^"]*" id="(k-\d+)"[^>]*data-level="(\d)"', page))
        assert levels == {"k-1": "4", "k-98": "2", "k-99": "1"}
        assert '<li data-for="k-99"><a href="#k-99">' in page  # 目录里也有它


def test_course_page_counts_seen_points_and_leaves_the_list_to_review(m1_env, monkeypatch):
    """每讲那一行写看过几个、共几个；考点本身不列在每节课里，旧锚点转到看重点。"""
    from dataclasses import replace

    from lecture_analyzer.web import course_page

    real = course_page.kp_states

    def with_minor_points(library, course):
        states = real(library, course)
        kp, stats, state = states[0]
        minor = (replace(kp, key=99, name="肝药酶诱导"), stats, replace(state, priority=1, reviewed=True))
        other = (replace(kp, key=98, name="药物相互作用概述"), stats, replace(state, priority=2))
        return [*states, minor, other]

    monkeypatch.setattr(course_page, "kp_states", with_minor_points)
    client = _processed_client(m1_env)
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert "看过 1 个，共 3 个</span>" in page
    assert 'id="k-1"' not in page and "肝药酶诱导" not in page
    assert r"if (/^k-\d+$/.test(hash)) location.replace(url" in page and f'url = "/courses/{m1_env.course_id}"' in page
    assert 'id="k-1"' in client.get(f"/courses/{m1_env.course_id}/review").text  # 转过去以后确实有这个位置


def test_knowledge_point_names_link_to_their_content(m1_env):
    """课程页的考试那一页、讲的页面上的知识点名称都链接到总复习里这个知识点的条目（要点、原话、例题、资料）。"""
    client = _processed_client(m1_env)
    target = f'href="/courses/{m1_env.course_id}/review#k-1"'
    course = client.get(f"/courses/{m1_env.course_id}").text
    assert f'<a class="link" {target}>阿司匹林的剂量分段</a>' in course  # 「老师说到考试的话」后面跟着讲的是哪个知识点
    lecture = client.get(f"/lectures/{m1_env.lecture_id}").text
    note = lecture.split('id="kp-1"', 1)[1].split("</article>", 1)[0]
    assert "<h2>阿司匹林的剂量分段</h2>" in note and f'<a class="link" {target}>在看重点里看</a>' in note  # 每个知识点下面
    assert f"/courses/{m1_env.course_id}#k-" not in course + lecture  # 不再指向只有名称的课程页条目
    review = client.get(f"/courses/{m1_env.course_id}/review").text
    assert 'id="k-1"' in review and "先背三段剂量" not in course  # 链接目标确实有内容


def test_review_pages_show_what_is_generated_and_course_page_stays_light(m1_env, monkeypatch):
    """两种总复习生成到哪了都在复习页看；课程页不为此构建讲义（重型函数一次都不调用）。"""
    from lecture_analyzer.knowledge import CourseMemory
    from lecture_analyzer.pipeline.review import StoredChapter
    from lecture_analyzer.pipeline.review_types import StoredTypeGroup
    from lecture_analyzer.pipeline import review as review_module, review_types as types_module

    client = _processed_client(m1_env)

    def course_page_without_heavy_work() -> str:
        with monkeypatch.context() as patch:
            for module, name in ((review_module, "review_book_with_plan"), (review_page, "review_book_with_plan"),
                                 (types_module, "type_review_book_with_plan"), (review_page, "type_review_book_with_plan")):
                patch.setattr(module, name, lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("不应构建讲义")))
            return client.get(f"/courses/{m1_env.course_id}").text

    review_url = f"/courses/{m1_env.course_id}/review"
    course = course_page_without_heavy_work()
    assert f'href="{review_url}"' in course and f'action="{review_url}/generate"' not in course
    points, types = client.get(f"{review_url}?mode=points").text, client.get(f"{review_url}?mode=types").text
    assert "<td>还没写</td>" in dialog(points, "handout") and ">写这一章</button>" in dialog(points, "handout")
    assert "review/delete" not in points and "review/delete" not in types
    assert "考点还没分到题型里" in types and 'form="write-all">分好题型并写答案</button>' in types
    assert 'id="write-all"' in dialog(types, "handout")

    profile = m1_env.cfg.profile_for_step("review")
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        memory = CourseMemory(library)
        chapter = StoredChapter(overview_md="", entries=[]).model_dump_json()
        memory.save_review(m1_env.course_id, "药理学总论", "fp-1", chapter, profile)
        memory.save_review(m1_env.course_id, "已删除旧章", "fp-old", chapter, profile)
        memory.save_type_review(m1_env.course_id, "名词解释", "term", "fp-t1",
                                StoredTypeGroup(strategy_md="", entries=[]).model_dump_json(), profile)

    course = course_page_without_heavy_work()
    assert "删除残留的讲义" not in course  # 有知识点的课，讲义在复习页里管
    points, types = client.get(f"{review_url}?mode=points").text, client.get(f"{review_url}?mode=types").text
    assert "<td>还没写</td>" not in points and ">更新这一章</button>" in dialog(points, "handout")
    assert "章讲义写好以后，笔记又更新过" in notice(points) and "更新这 1 章" in notice(points)
    assert "删掉全部按题型的答案" in dialog(types, "handout")


def test_review_page_chapter_and_type_states_do_not_mix_with_plan_and_note_hints(m1_env):
    """11/R12：章节和题型的状态各算各的：还没写、旧了、旧格式、最新；方案改动和旧笔记另外提示，不混进来。"""
    import json
    from lecture_analyzer.exam_plans import ExamPlan, ExamPlanStore
    from lecture_analyzer.knowledge import CourseMemory
    from lecture_analyzer.pipeline.review import CourseMaterial, CURRENT_REVIEW_FORMAT_VERSION, plan_review
    from lecture_analyzer.pipeline.review_types import (
        StoredTypeAssignments, StoredTypeGroup, build_assignment_plan, plan_type_review_with_allocation,
    )

    client = _processed_client(m1_env)

    def marks() -> tuple[str, str]:
        """「讲义」表格里这一章、第一种题型的状态。"""
        url = f"/courses/{m1_env.course_id}/review?mode=points"
        found = [re.search(r"<tbody>.*?</td><td>([^<]*)</td>", dialog(client.get(address).text, "handout"), re.S)
                 for address in (url, url.replace("points", "types"))]
        return tuple(match.group(1) if match else "" for match in found)

    missing, stale, ready = "还没写", "旧了，笔记更新过", "最新"
    assert marks()[0] == missing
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

        # R12：只写了按章节的，按题型从没写过：各说各的
        save_chapter_ready()
        assert marks() == (ready, missing)
        save_ready()
    assert marks() == (ready, ready)

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        memory = CourseMemory(library)
        profile = m1_env.cfg.profile_for_step("review")
        # 只是某个题型旧了，不赖到章节头上
        memory.save_type_review(course.id, primary.input.target.name, primary.input.target.key,
                                "old-fp", type_json, profile)
    assert marks() == (ready, stale)

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        memory = CourseMemory(library)
        profile = m1_env.cfg.profile_for_step("review")
        # 题型恢复最新，只有章节旧了
        memory.save_type_review(course.id, primary.input.target.name, primary.input.target.key,
                                primary.fingerprint, type_json, profile)
        memory.save_review(course.id, chapters[0].input.chapter, "old-fp", chapter_json, profile)
    assert marks() == (stale, ready)

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        memory = CourseMemory(library)
        profile = m1_env.cfg.profile_for_step("review")
        # 章节只是旧格式：可升级，不算待更新/待生成
        old_format = json.dumps({"overview_md": "", "entries": [], "format_version": 1}, ensure_ascii=False)
        memory.save_review(course.id, chapters[0].input.chapter, chapter_fp, old_format, profile)
    assert marks() == ("最新（以前的格式，可以重写）", ready)
    assert not notice(client.get(f"/courses/{m1_env.course_id}/review?mode=points").text)  # 只是格式旧：不劝更新

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        memory = CourseMemory(library)
        profile = m1_env.cfg.profile_for_step("review")
        memory.save_review(course.id, chapters[0].input.chapter, chapter_fp, chapter_json, profile)
        # 未确认的方案规则修改与旧笔记各自独立提示，不混进入口标记
        store = ExamPlanStore(library)
        store.save_edit(course, ExamPlan(exam_form="闭卷", single_type_per_kp=True))
        library.set_step_extra(m1_env.lecture_id, "extract", plan_fp="old-note-plan")
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert "改过以后还没存好" in page and "考试分值改过，这一讲还是按旧分值写的" in page


