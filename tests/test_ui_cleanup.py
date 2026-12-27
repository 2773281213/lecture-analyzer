"""界面重做收尾：旧底座的文件不再出现、每个提交入口在页面上都有去处、几处走查时改过的地方。"""

from __future__ import annotations

import re
from types import SimpleNamespace

from fastapi.testclient import TestClient

from lecture_analyzer.config import HarnessChannel
from lecture_analyzer.job_words import plain
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.library import Library
from lecture_analyzer.llm.probe import check_capabilities, ping_detailed
from lecture_analyzer.pipeline.memory import trimmed_note
from lecture_analyzer.web import create_app

from .conftest import REPO_ROOT
from .test_pipeline_run import _run
from .test_ui_v07 import _client
from .test_web import _post

WEB = REPO_ROOT / "src" / "lecture_analyzer" / "web"

# 页面上没有单独按钮的提交地址，和原因
WITHOUT_FORM = {
    "/settings/models/add-harness": "旧地址，和 /settings/harnesses/add 同一个处理",
    "/settings/models/{name}/key": "密钥框和型号一起保存",
}


def _sources() -> str:
    files = [*sorted((WEB / "templates").glob("*.html")), *sorted((WEB / "static").glob("*.js"))]
    return "\n".join(path.read_text(encoding="utf-8") for path in files)


def test_old_base_is_gone_and_nothing_mentions_it():
    for name in ("templates/base.html", "templates/_nav.html", "templates/_shell.html", "static/style.css", "static/app.js"):
        assert not (WEB / name).exists(), name
    text = _sources() + "\n".join(path.read_text(encoding="utf-8") for path in WEB.glob("*.py"))
    for word in ("base.html", "_nav.html", "style.css", "app.js", "lec_side", "side-toggle", "shell-bar", "data-bar-tab", "data-glass"):
        assert word not in text, word


def test_replaced_pages_leave_nothing_behind():
    """换下来的样式表、片段和「旧页面」那条路不再回来；样式里用到的变量都有地方定义，定义了的都有人用。"""
    gone = ("static/ui.css", "templates/_forms.html", "templates/_review_toggle.html", "templates/_recall_head.html",
            "templates/_recall_toggle.html", "templates/_priority.html")
    for name in gone:
        assert not (WEB / name).exists(), name
    styles = {path.name: path.read_text(encoding="utf-8") for path in (WEB / "static").glob("*.css")}
    assert set(styles) == {"covers.css", "shell.css", "shelf.css", "review.css", "lesson.css", "pages.css"}
    css = "\n".join(styles.values()) + (WEB / "static" / "covers.svg").read_text(encoding="utf-8")
    source = _sources() + "\n".join(path.read_text(encoding="utf-8") for path in WEB.glob("*.py"))
    for word in (*gone, "ui.css", "set old", 'class="old"', "(.old)", "csrf_field", "models_notice", "data-print-page"):
        assert word.rsplit("/", 1)[-1] not in source + css, word
    defined = set(re.findall(r"(--[\w-]+)\s*:", css + source)) | set(re.findall(r"[\"'](--[\w-]+)[\"']", source))
    used = set(re.findall(r"var\((--[\w-]+)", css + source))
    assert used - defined == set() and set(re.findall(r"(--[\w-]+)\s*:", css)) - used == set()


def test_every_template_and_macro_is_used():
    """没有页面引用的模板、没有人叫的宏要删掉，不留着让人猜还用不用。"""
    templates = {path.name: path.read_text(encoding="utf-8") for path in (WEB / "templates").glob("*.html")}
    python = "\n".join(path.read_text(encoding="utf-8") for path in (WEB.parent).rglob("*.py"))
    for name, text in templates.items():
        others = python + "\n".join(body for other, body in templates.items() if other != name)
        assert f'"{name}"' in others, f"{name} 没人引用"
    everything = "\n".join(templates.values())
    for name, text in templates.items():
        for macro in re.findall(r"\{%-? macro (\w+)", text):
            assert len(re.findall(rf"\b{macro}\b", everything)) > 1, f"{name} 里的 {macro} 没人用"


def test_every_post_route_has_a_place_in_the_interface():
    """后端每个提交地址，模板或脚本里都要有写到它的地方：漏掉一个就是一项功能没了入口。"""
    routes = set()
    for path in WEB.glob("*.py"):
        routes |= set(re.findall(r'@(?:app|router)\.(?:post|delete|put)\("([^"]+)"', path.read_text(encoding="utf-8")))
    assert len(routes) >= 85
    # 模板里 {{ url }} 是 /courses/编号 或 /lectures/编号，比到最后一段固定的地址就够了
    # 可做可不做的那几条，地址写在 offers.py 里，由 part.offer 变成按钮
    offers = (WEB / "offers.py").read_text(encoding="utf-8")
    text = re.sub(r"\{\{ [\w.]+ \}\}|%d|%s", "*", _sources() + offers)
    text = re.sub(r"' ~ [\w.]+ ~ '", "*", text)
    missing = []
    for route in sorted(routes - set(WITHOUT_FORM)):
        tail = re.sub(r"\{\w+\}", "*", route)
        tail = re.sub(r"^/(courses|lectures)/\*(?=/)", "", tail)
        if route.startswith("/jobs/"):  # 处理记录的按钮共用一个宏，只传最后一段
            tail = f'"{route.rsplit("/", 1)[1]}"'
        if tail not in text:
            missing.append(route)
    assert missing == []


def test_wrong_address_shows_a_chinese_page(m1_env):
    client = _client(m1_env)
    page = client.get("/courses/abc")
    assert page.status_code == 404 and "这个地址不对" in page.text and "回到书架" in page.text
    api = client.get("/api/courses/abc")
    assert api.status_code == 422 and "这个地址不对" in api.json()["error"]


def test_ai_view_without_a_document_leads_back_to_the_chapters(m1_env):
    """还没让 AI 整理过：这一页就是挑工具的面板，随时能去按章节看；带着考点编号来的，直接去按章节里的那一个。"""
    _run(m1_env)
    url = f"/courses/{m1_env.course_id}/review"
    page = _client(m1_env).get(f"{url}?mode=ai").text
    assert f'<a class="btn plain" href="{url}?mode=points">先按章节看</a>' in page
    assert f'action="/courses/{m1_env.course_id}/handoffs"' in page and "data-go-label" in page
    assert f'location.replace("{url}?mode=points" + location.hash)' in page


def test_lecture_page_says_the_same_as_the_course_page_when_models_are_missing(m1_env, monkeypatch):
    """模型还用不了就开始不了：一讲页不再给「开始处理」，和课程页一样指到设置。"""
    monkeypatch.setattr("lecture_analyzer.web.lecture_page.unready_models", lambda cfg, ready: [("claude", ["写笔记"])])
    page = _client(m1_env).get(f"/lectures/{m1_env.lecture_id}").text
    notice = page.split('id="notice"', 1)[1].split("</div>\n", 1)[0] + page.split('id="notice"', 1)[1][:900]
    assert "AI 还不能用，整理不了录音" in notice and "「Claude（自己的密钥）」用不了：还没填密钥" in notice and 'href="/settings#models"' in notice and "开始整理" not in notice


def test_missing_tool_is_explained_and_never_reported_as_unsupported():
    """电脑上没有那个工具时：测一下要说清找不到谁、怎么办；看图、听录音是「没测成」，不能写成「不支持」。"""
    channel = HarnessChannel(name="tool", harness="claude-code", model="opus", vision=True,
                             command="C:/no-such-dir/none.exe")
    ok, _, issue = ping_detailed(channel)
    assert not ok and issue is not None and issue.code == "harness.cli_missing"
    assert "电脑上没找到 Claude Code" in issue.message and "重新找一遍" in issue.message
    vision = next(item for item in check_capabilities(channel) if item.key == "vision")
    assert vision.status == "inconclusive"


def test_adding_an_account_without_a_provider_says_what_to_choose(m1_env):
    client = _client(m1_env)
    _post(client, "/settings/models/add", name="mine", model="m", base_url="http://127.0.0.1:1/v1")
    toast = client.get("/settings").text.split('id="toast"', 1)[1].split("</div>", 1)[0]
    assert "先选服务商" in toast and "adapter" not in toast


def test_bundle_button_comes_back_after_the_download(m1_env):
    """打包出错记录只是存一个文件，页面不会换：过一会儿按钮要能再点。"""
    page = _client(m1_env).get("/settings").text
    form = page.split('action="/settings/diagnostics/bundle"', 1)[1].split("</form>", 1)[0]
    assert "data-download" in form.split(">", 1)[0] and 'data-busy="正在打包…"' in form
    assert 'form.hasAttribute("data-download")' in (WEB / "static" / "shell.js").read_text(encoding="utf-8")


def test_review_buttons_say_only_what_they_do(m1_env):
    """按钮上不写要调用几次模型；要等多久写在说明里。"""
    from lecture_analyzer.pipeline.review import ReviewEstimate
    from lecture_analyzer.pipeline.review_types import TypeReviewBook
    from lecture_analyzer.web.review_page import _types_notice

    course = SimpleNamespace(id=1)
    book = TypeReviewBook(groups=[], generic=False, classified=0, unclassified_pending=9, single_type_hint=False, points=9)
    notice = _types_notice(course, book, ["选择题"], [], 3, ReviewEstimate(calls=4, input_chars=1, cost_usd=None))
    assert notice.button == "更新题型和答案" and notice.text.endswith("大约分 4 步，要几分钟。")
    css = (WEB / "static" / "shell.css").read_text(encoding="utf-8")
    assert ".strip-note { display: flex; flex-wrap: wrap;" in css  # 放不下时按钮落到下一行


def test_a_click_never_mistakes_the_page_itself_for_a_button():
    """脚本用 closest("[data-…]") 找点的是哪个按钮。同一个属性要是也写在外面的大盒子上，点盒子里哪儿都算点了它：
    看重点的 <main> 上有 data-scope，目录里点什么都会把范围洗回去。所以认按钮的属性，大盒子上不许有。"""
    boxes = {}
    for page in sorted((WEB / "templates").glob("*.html")):
        text = re.sub(r"\{#.*?#\}", "", page.read_text(encoding="utf-8"), flags=re.S)
        for tag, inside in re.findall(r"<(html|body|main|dialog|header|footer|aside|article)\b((?:\{%.*?%\}|\{\{.*?\}\}|[^>])*)>", text, re.S):
            for name in re.findall(r"\b(data-[a-z-]+)", inside):
                boxes.setdefault(name, f"{page.name} 的 <{tag}>")
    assert {"data-scope", "data-course"} <= set(boxes)  # 确实读到了那几个大盒子
    wrong = [f"{script.name} 的 closest(\"[{name}]\") 会误中 {boxes[name]}"
             for script in sorted((WEB / "static").glob("*.js"))
             for name in re.findall(r"(?:target|at)\.closest\([\"']\[(data-[a-z-]+)\][\"']\)", script.read_text(encoding="utf-8"))
             if name in boxes]
    assert wrong == []
    assert 'closest("button[data-scope]")' in (WEB / "static" / "review.js").read_text(encoding="utf-8")


def test_space_shows_the_answer_after_a_drawer_closes():
    """遮住答案是在「更多」里打开的：抽屉关上以后焦点要回到书页，按空格才是「看答案」，不是把抽屉又打开。"""
    script = (WEB / "static" / "review.js").read_text(encoding="utf-8")
    closing = script[script.index('document.addEventListener("close"'):][:700]
    assert "flags.recall" in closing and "spread.focus(" in closing and closing.rstrip().count("}, true);") == 1
    assert "(flags.recall ? spread : button).focus(" in script  # 目录关上也一样


def test_small_window_with_the_biggest_font_keeps_the_way_out():
    """720×480、最大字号：顶条两段字不叠，书脊最下面的「外观」和首页的实心按钮都在第一屏里。
    真的量在 实现截图/改agy/脚本/must.py，这里守住让它成立的几条写法。"""
    review, shell, shelf = ((WEB / "static" / name).read_text(encoding="utf-8") for name in ("review.css", "shell.css", "shelf.css"))
    assert ".strip :is(.where, .nth) { flex: 0 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; }" in review
    assert ".nth .wide, #widen span { display: none; }" in review
    short = shell[shell.index("@container app (max-height: 30rem)"):][:900]
    assert "min-height: 44px" in short and "position: sticky; bottom: 0" in short
    # 大书的高度不许写死下限：每一处 --bh 都要受窗口剩下的高度（--fit）约束
    heights = re.findall(r"--bh: ([^;]+);", shelf)
    assert len(heights) >= 4 and all("var(--fit)" in height for height in heights)
    assert ".top { flex-wrap: nowrap; }" in shelf  # 顶上折成两行，也会把按钮挤下去


def test_progress_in_the_strip_never_breaks_inside_a_number():
    """大字号配宽字体：「第 3 个，共 111 个」「看过 9 个」各是一整块，放不下时整块让位，不从中间断开。"""
    css = (WEB / "static" / "review.css").read_text(encoding="utf-8")
    assert ".strip :is(.where, .nth, .tally) { white-space: nowrap; }" in css


def test_stopped_icon_does_not_spin():
    css = (WEB / "static" / "shell.css").read_text(encoding="utf-8")
    rule = css.split(".now.stop i {", 1)[1].split("}", 1)[0]
    assert "animation: none" in rule


def test_materials_page_shows_what_is_being_imported(m1_env, tmp_path):
    """点了「加进来」以后，课件页里说清楚哪几份在排队或正在导入，空表单收起来，免得再导一次。"""
    client = _client(m1_env)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.add_course("新课", library.course_by_id(m1_env.course_id).settings)
        page = client.get(f"/courses/{course.id}").text
        form = page.split('id="import-material"', 1)[1].split(">", 1)[0]
        assert "hidden" not in form and 'role="status"><div><b>' not in page
        job = JobStore(library).add(course, "import_material",
                                    {"paths": [str(tmp_path / "ch1.pdf"), str(tmp_path / "真题.docx")], "kind": "slides"})
        page = client.get(f"/courses/{course.id}").text
        assert "「ch1.pdf」、「真题.docx」排着队，还没开始" in page
        assert "hidden" in page.split('id="import-material"', 1)[1].split(">", 1)[0]
        library.conn.execute("UPDATE job SET state='running' WHERE id=?", (job.id,))
        library.conn.commit()
        assert "正在加「ch1.pdf」、「真题.docx」" in client.get(f"/courses/{course.id}").text


def test_lecture_page_stacks_by_font_size_not_pixels():
    """一节课什么时候从左右两栏变成上下排，看窗口有多少个字宽，不看像素；笔记和老师的话一次只看一样。"""
    assert "container: page / inline-size" in (WEB / "static" / "shell.css").read_text(encoding="utf-8")
    css = (WEB / "static" / "lesson.css").read_text(encoding="utf-8")
    assert '.lesson[data-view="notes"] [data-for="said"]' in css
    narrow = css.split("@container page (max-width: 54rem) {", 1)[1].split("\n}\n", 1)[0]
    assert ".lesson { grid-template-columns: minmax(0, 1fr)" in narrow and "position: static" in narrow
    assert "px)" not in "".join(line for line in css.splitlines() if line.startswith("@container"))


def test_words_users_do_not_know_are_gone():
    source = _sources()
    assert "由 {{ check.judge }}" not in source and "整理的 AI 的说明" not in source
    assert "预算" not in trimmed_note({"转写片段（老师讲课的原文）": 4}) and "老师的话 4 条" in trimmed_note({"转写片段（老师讲课的原文）": 4})
    assert plain("；输入超出预算，已精简：转写片段 4 条") == trimmed_note({"转写片段": 4})


def test_new_course_with_no_usable_model_has_one_solid_button(m1_env):
    cfg = m1_env.cfg
    broken = cfg.model_copy(update={"models": {name: item.model_copy(update={"model": ""}) for name, item in cfg.models.items()}})
    with Library(cfg.data_dir / "lecture.db") as library:
        course = library.add_course("新课", library.course_by_id(m1_env.course_id).settings)
    client = TestClient(create_app(broken), base_url="http://127.0.0.1")
    page = client.get(f"/courses/{course.id}").text
    chapters = page.split('data-live="todo"', 1)[1].split("</form>", 1)[0]
    assert "去设置" in chapters and page.split('id="chapters"', 1)[1].split('id="exam-plan"', 1)[0].count("btn go") == 1
