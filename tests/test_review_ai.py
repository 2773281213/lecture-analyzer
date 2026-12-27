"""复习页「AI 整理」视图：成品按结构渲染、看过了、出处原句、每种状态该按哪个按钮。"""

from __future__ import annotations

import html
import json
import re
import shutil
import time

import pytest

from lecture_analyzer.course import CourseSettings
from lecture_analyzer.handoff import importer, runners
from lecture_analyzer.handoff.check import missing_tokens
from lecture_analyzer.handoff.document import strip_marks
from lecture_analyzer.handoff.sources import CourseSources
from lecture_analyzer.handoff.store import HandoffStore
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.ui_state import load_ui, save_place
from lecture_analyzer.web.ai_doc import build_doc, split_title

from .conftest import dialog
from .test_handoff import _export, _import, _library, _post, client, env  # noqa: F401

STYLES = r"""# 各种写法

开头的一段说明。

## 论述题（考 2 道，备 6 个）

### ★ 1. 剂量分段（第5、6章，老师说必考，要全部背下来）[[H1]]
- **小剂量**：里面有 **加粗**。 [[L3 S5]]
  - 下一级的条目 [[L3 S5]]

#### 对比
宿主 | 能不能
--- | ---
易感 | 能 [[L3 S5]]

1. 先吸附 [[L3 S5]]
老师未公布答案
后面接着的一段话。 [[L3 S5]]

### 感染复数（MOI）
- 没找到：课内没有讲清 [[搜过 慢性感染；만성 감염]]
- 出处写错的一条，a < b。 [[L3 S999]]

# 又一个一级标题
$$
\\frac{a}{b}
= c
$$
[[L3 S5]]

## 需要留意的地方
- 老师先说 1500，后来改成 780。 [[L3 S5]]
""".replace("\\\\", "\\")


def _bare(text):
    return "".join(ch for ch in html.unescape(re.sub(r"<[^>]+>", "", text)) if ch.isalnum())


def _step(page):
    found = re.search(r'data-step="(\w+)"', page)
    return found.group(1) if found else ""


def _solid(page):
    """页面上（弹框以外）的实心按钮。"""
    outside = re.sub(r'<dialog.*?</dialog>|<div class="finish".*?</div></div>', "", page, flags=re.S)
    if 'id="step"' in outside:  # 说哪几条没通过的整页盖在正文上面，正文里的那个按钮看不到
        outside = outside[outside.index('id="step"'):]
    return [html.unescape(text) for text in re.findall(r'<(?:button|a)[^>]*class="btn go"[^>]*>([^<]*)<', outside)]


def test_every_line_of_the_product_is_on_the_page(env):  # noqa: F811
    check = {"issues": [{"kind": "bad_cite", "label": "出处不存在", "blocking": True, "detail": "第 3 讲只有 S1–S100",
                         "line": STYLES.split("\n").index("- 出处写错的一条，a < b。 [[L3 S999]]") + 1, "text": "出处写错的一条"}]}
    with _library(env) as library:
        doc = build_doc("各种写法", STYLES, check, CourseSources(library, library.course_by_id(env.course_id)))
    blocks = [*doc.intro, *(b for s in doc.sections for b in [*s.body, *(b for t in s.topics for b in t.blocks)])]
    shown = "".join("老师未公布答案" if "no_answer" in block else str(block["html"]) for block in blocks)
    titles = "".join(f"{s.title}{s.note}" + "".join(t.name + t.chapter + t.said for t in s.topics) for s in doc.sections)
    for line in STYLES.split("\n")[1:]:
        text = _bare(re.sub(r"^\s*(?:\d+\.|#+)\s", "", strip_marks(line)).replace("★ 1.", "").split("（")[0].replace("<", ""))
        assert text in _bare(shown.replace("&lt;", "")) + _bare(titles), line
    first, second = doc.topics
    assert (first.name, first.said, first.chapter, first.level) == ("剂量分段", "老师说必考，要全部背下来", "第5、6章", 4)
    assert second.name == "感染复数（MOI）" and second.level == 1 and second.bad == 1
    assert "[[" not in shown and shown.count("<table>") == 1 and "<h4>对比</h4>" in shown
    assert re.search(r'<li>[^<]*<strong>小剂量</strong>.*?<ul>\s*<li>下一级的条目', shown, re.S)
    assert "搜过：慢性感染、만성 감염" in shown
    assert re.search(r'<li class="bad">出处写错的一条.*?<b>出处不存在。</b>第 3 讲一共 100 句，这条出处超出了范围', shown)
    assert [section.title for section in doc.sections] == ["论述题", "又一个一级标题", "需要留意的地方"]
    assert doc.sections[0].note == "考 2 道，备 6 个" and doc.sections[-1].watch


def test_reasons_are_said_in_plain_words_but_the_ai_gets_the_original(env, client):  # noqa: F811
    """页面、下载的文件里不出现 S1–S7、[[L3 …]]；发回给 AI 改的清单照原样写，它要照着改。"""
    handoff_id, root = _export(env)
    _import(env, root, env.good + "- 句号越界 [[L3 S6-S99]]\n- 写法不对 [[第三讲]]\n- 没有这份 [[M999 P1]]\n- 起止反了 [[L3 S5-S2]]\n"
            "- 课内没有讲清：这个\n")
    page = html.unescape(client.get(f"/handoffs/{handoff_id}/check").text)
    assert "第 3 讲一共 7 句，这条出处超出了范围" in page and "这条出处的写法不对" in page
    assert "找不到这条出处指的那份课件或资料" in page and "开头和结尾写反了" in page and "没有写明搜过哪些词" in page
    shown = re.sub(r"<svg.*?</svg>|<[^>]+>", " ", page, flags=re.S)
    assert re.findall(r".{0,30}(?:\[\[|\bS\d+[–-]S?\d+|\bM\d{2,}).{0,20}", shown) == []
    _post(client, f"/handoffs/{handoff_id}/reopen", fix="1")
    listed = (root / "没通过的条目.md").read_text(encoding="utf-8")
    assert "第 3 讲只有 S1–S7" in listed and "应写成 [[L3 S120-S135]] 或 [[M16 P12]]" in listed and "没有编号为 M999" in listed
    forced = _import(env, root, None, force=True).result
    word = html.unescape(client.get(f"/handoffs/results/{forced.id}/markdown").text)
    assert "第 3 讲一共 7 句" in word and "S1–S7" not in word and "[[" not in word


@pytest.mark.parametrize(("raw", "shown"), [
    ("L3 S1-S150 跨了 150，一处最多 40 句，请缩到真正讲这一点的地方", "第 3 讲的这条出处一次引了 150 句，太长了，最多 40 句"),
    ("M16 P1-P30 跨了 30，一处最多 5 页，请缩到真正讲这一点的地方", "课件的这条出处一次引了 30 页，太长了，最多 5 页"),
    ("成品里没有回应这条提示。写进成品并在考点标题末尾标 [[H7]]，或在 未收录提示.md 里说明原因", "成品里没有回应这条提示"),
    ("成品里没有标 [[H7]]。「甲」引用了附近的内容，可能相关：先确认写的就是老师说的这件事，再把 [[H7]] 标在那个考点的标题末尾",
     "成品里没有写明回应了这条提示。「甲」引用了附近的内容，可能相关，要看一眼"),
    ("标了 [[H7]]，写的不是老师说的那件事（剂量）。没写剂量。去掉这里的编号", "写的不是老师说的那件事（剂量）。没写剂量。"),
    ("讲过。讲到的地方：第 3 讲 00:42:10（S120–S125），出处写 [[L3 S120-S125]]。打开看", "讲过。讲到的地方：第 3 讲 00:42:10。打开看"),
    ("核对模型没有给出结论", "核对模型没有给出结论"),
])
def test_plain_detail(raw, shown):
    assert importer.plain_detail(raw) == shown


@pytest.mark.parametrize(("text", "parts"), [
    ("### 3. 一步增殖曲线".lstrip("# "), ("一步增殖曲线", "", "", False)),
    ("1. ★ 宿主细胞（老师说必考）（第 5 章）", ("宿主细胞", "老师说必考", "第 5 章", True)),
    ("★ 1. 光合作用暗反应（第5、6、7章，老师让大家整理以备考试）", ("光合作用暗反应", "老师让大家整理以备考试", "第5、6、7章", True)),
    ("细胞病变效应（CPE）（第8章）", ("细胞病变效应（CPE）", "", "第8章", False)),
])
def test_title_is_split_into_its_parts(text, parts):
    assert split_title(text) == parts


def test_seen_is_kept_by_topic_name_and_apart_from_the_points(env, client):  # noqa: F811
    _, root = _export(env)
    _import(env, root, env.good)
    base = f"/courses/{env.course_id}"
    page = client.get(f"{base}/review").text  # 有整理好的就先看它
    key, name = re.search(r'data-keys="(\w+)" data-key="\w+" data-name="([^"]+)"', page).groups()
    assert 'data-seen=""' in page
    assert client.post(f"{base}/handoffs/seen", data={"name": name, "reviewed": "1"}).status_code == 403
    assert _post(client, f"{base}/handoffs/seen", name=name, reviewed="1").json() == {"ok": True, "reviewed": True}
    assert f'data-seen="{key}"' in client.get(f"{base}/review").text
    _import(env, root, env.good + "\n- 再加一条 [[L3 S5]]\n")  # 换一版，名字没变就还算看过
    assert f'data-seen="{key}"' in client.get(f"{base}/review").text
    assert 'data-seen=""' in client.get(f"{base}/review?mode=points").text
    _post(client, f"{base}/handoffs/seen", name=name, reviewed="0")
    assert 'data-seen=""' in client.get(f"{base}/review?mode=ai").text


def test_cite_shows_the_sentences_from_the_course(env, client):  # noqa: F811
    url = f"/api/courses/{env.course_id}/cite"
    with _library(env) as library:
        sources = CourseSources(library, library.course_by_id(env.course_id))
        lecture, (material, title) = sources.lectures[3], next((m.id, m.title) for m in sources.materials.values() if m.pages)
        sentence, page = lecture.segments[4], min(sources.materials[material].pages)
    places = client.get(url, params={"at": f"L3 S5-S6;M{material} P{page}", "quote": sentence.text}).json()["places"]
    assert [place["title"] for place in places][1] == f"课件「{title}」第 {page} 页" and places[1]["html"]
    assert places[0]["lecture_id"] == lecture.lecture_id and places[0]["lines"][0] == [sentence.start_ms, sentence.text, True]
    assert client.get(url, params={"at": "L3 S9999"}).status_code == 404


def test_buttons_for_each_step(env, client, monkeypatch):  # noqa: F811
    review = f"/courses/{env.course_id}/review?mode=ai"
    assert _solid(client.get(review).text) == ["开始"]  # 脚本按选的工具写成「打开 Claude Code 开始」
    handoff_id, root = _export(env)
    page = client.get(review).text
    assert (_step(page), _solid(page)) == ("waiting", ["先按章节看"]) and "默认选中的是退出" in page
    assert "继续上次的" in dialog(page, "handoff")

    (root / "成品.md").write_text(env.good, encoding="utf-8")
    page = client.get(review).text
    assert (_step(page), _solid(page)) == ("ready", ["核对，存进书架"])
    assert client.get(f"/api/handoffs/{handoff_id}/status").json()["step"] == "ready"

    with _library(env) as library:
        store = JobStore(library)
        job = store.add(library.course_by_id(env.course_id), "handoff_import", {"handoff": handoff_id, "force": False})
        library.conn.execute("UPDATE job SET state = 'running' WHERE id = ?", (job.id,))
        library.conn.commit()
    page = client.get(review).text
    assert (_step(page), _solid(page)) == ("checking", ["先按章节看"]) and f'data-checking="{job.id}"' in page
    monkeypatch.setattr(client.app.state.jobs, "cancel", lambda job_id: True)
    assert _post(client, f"/jobs/{job.id}/cancel", back="handoff").headers["location"] == f"/handoffs/{handoff_id}/check"
    with _library(env) as library:
        library.conn.execute("DELETE FROM job")
        library.conn.commit()

    assert _import(env, root, env.good + "- 没标出处\n").result is None
    page = client.get(review).text
    assert (_step(page), _solid(page)) == ("failed", ["回到 Claude Code 改这 1 条"]) and '<li class="bad">没标出处' in page
    time.sleep(0.02)
    (root / "成品.md").write_text(env.good + "- 又改过，还没标出处\n", encoding="utf-8")
    assert _step(client.get(review).text) == "ready"  # 改过以后，上次的核对结果就不算了

    result = _import(env, root, env.good).result
    page = client.get(review).text
    assert (_step(page), _solid(page)) == ("", ["看完了，下一个"]) and f'action="/handoffs/results/{result.id}/docx"' in page
    (root / "成品.md").write_text(env.good + "\n改了\n", encoding="utf-8")
    page = client.get(review).text
    assert _step(page) == "" and "Claude Code 又改过这份资料，还没存进书架" in page  # 看着的这份不打断，只在顶上说一行
    assert _step(client.get(f"/handoffs/{handoff_id}/check").text) == "changed"


def test_check_that_ran_out_of_quota_asks_to_go_on(env, client):  # noqa: F811
    handoff_id, root = _export(env)
    _import(env, root, env.good + "- 没标出处\n")
    path = importer.report_path(env.cfg.data_dir, handoff_id)
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "judge_error": "额度用完了"}), encoding="utf-8")
    page = client.get(f"/handoffs/{handoff_id}/check").text
    assert _solid(page) == ["接着核对"] and "额度用完了" in page and "做过的不会重来" in page


def _entry(client, env):  # noqa: F811
    """按章节里顶上那一行：标题、按钮、整段的文字。"""
    page = client.get(f"/courses/{env.course_id}/review?mode=points").text
    text = page.split(" data-entry>", 1)[1].split("</a></div>", 1)[0]
    return re.search(r"<b>(.*?)</b>", text)[1], text.rsplit(">", 1)[1], text


def test_other_views_say_how_far_the_ai_has_come(env, client):  # noqa: F811
    """写好了、没通过、没核对完、文件夹不见了，和「正在整理」不能是同一句话：不然一直等下去。"""
    handoff_id, root = _export(env)
    title, button, _ = _entry(client, env)
    assert "正在 Claude Code 里写这份资料" in title and button == "看进展"

    (root / "成品.md").write_text(env.good + "- 没标出处\n", encoding="utf-8")
    title, button, text = _entry(client, env)
    assert "写好了，还没存进书架" in title and button == "去核对" and "不用等它" not in text

    _import(env, root, env.good + "- 没标出处\n")
    title, button, _ = _entry(client, env)
    assert "有 1 条没通过核对，还没存进书架" in title and button == "去处理"

    path = importer.report_path(env.cfg.data_dir, handoff_id)
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "judge_error": "额度用完了"}), encoding="utf-8")
    title, button, _ = _entry(client, env)
    assert "核对没有做完，还没存进书架" in title and button == "去接着核对"

    with _library(env) as library:
        job = JobStore(library).add(library.course_by_id(env.course_id), "handoff_import", {"handoff": handoff_id})
    title, button, _ = _entry(client, env)
    assert title.startswith("正在核对") and button == "看进展"
    with _library(env) as library:
        library.conn.execute("DELETE FROM job WHERE id = ?", (job.id,))
        library.conn.commit()

    shutil.rmtree(root)
    title, button, _ = _entry(client, env)
    assert "文件夹不见了" in title and button == "去处理"


def test_giving_up_or_deleting_the_only_one_says_what_is_lost(env, client):  # noqa: F811
    handoff_id, root = _export(env)
    url = f"/courses/{env.course_id}/review?mode=ai"
    assert "不会存进书架" not in dialog(client.get(url).text, "abandon")  # 还没写出来，没有什么可丢的
    (root / "成品.md").write_text(env.good, encoding="utf-8")
    words = dialog(client.get(url).text, "abandon")
    assert "写好的这份不会存进书架" in words and "重新整理" in words

    first = _import(env, root, env.good).result
    assert "这是唯一的一版" in dialog(client.get(url).text, "del")
    second = _import(env, root, env.good + "\n").result
    assert "只删这一版，其他版本" in dialog(client.get(url).text, "del")
    toasts = []
    for result in (second, first):
        location = _post(client, f"/handoffs/results/{result.id}/delete").headers["location"]
        toasts.append(client.get(location).text.split('id="toast"', 1)[1].split("</div>", 1)[0])
    assert "还有 1 版，不受影响" in toasts[0] and "现在没有 AI 整理好的资料了" in toasts[1] and "不受影响" not in toasts[1]


def test_an_old_version_says_it_is_not_the_newest(env, client):  # noqa: F811
    """看的是旧的一版：顶上写明白，旁边能看最新的；只是翻出来看看，不改上次看到哪。"""
    _, root = _export(env)
    first = _import(env, root, env.good).result
    page = client.get(f"/handoffs/results/{first.id}").text
    assert "不是最新的" not in page and 'data-look="1"' not in page
    data_dir = env.cfg.data_dir
    assert load_ui(data_dir).course(env.course_id).view == "ai"  # 第一次有 AI 整理好的，打开了就先看它
    second = _import(env, root, env.good + "\n").result
    save_place(data_dir, env.course_id, view="ai", at="abc")
    page = client.get(f"/handoffs/results/{first.id}").text
    top = page[page.index('class="lines-top"'):].split("</div>\n  </div>", 1)[0]
    assert f"这是第 {first.version} 版，不是最新的。" in top and f'href="/courses/{env.course_id}/review?mode=ai">看最新的</a>' in top
    assert 'data-look="1"' in page and 'id="back-to"' not in page  # 「看最新的」就是回到刚才看的，不用两个按钮
    assert load_ui(data_dir).course(env.course_id).at == {"ai": "abc"}
    newest = client.get(f"/courses/{env.course_id}/review?mode=ai").text
    assert "不是最新的" not in newest and 'data-look="1"' not in newest
    # 平时按章节看的，从处理记录点开最新一版：也只是看一眼，能回去
    save_place(data_dir, env.course_id, view="points", at="k-1")
    page = client.get(f"/handoffs/results/{second.id}").text
    assert 'data-look="1"' in page and f'href="/courses/{env.course_id}/review?mode=points&amp;keep=1#k-1"' in page
    assert load_ui(data_dir).course(env.course_id).view == "points"


def test_course_without_recordings_is_told_to_add_them_first(env, client):  # noqa: F811
    with _library(env) as library:
        empty = library.add_course("天文学", CourseSettings()).id
    page = client.get(f"/courses/{empty}/review?mode=ai").text
    main = page[page.index("<main"):page.index("</main>")]
    assert "先加录音，整理好以后才能让 AI 整理。" in main and "0 讲" not in main
    assert f'<a class="btn go" href="/add?course={empty}">加录音</a>' in main and "<form" not in main
    assert "的录音和全部课件" in client.get(f"/courses/{env.course_id}/review?mode=ai").text


def test_giving_up_a_written_one_does_not_claim_to_be_waiting(env, client):  # noqa: F811
    handoff_id, root = _export(env)
    (root / "成品.md").write_text(env.good, encoding="utf-8")
    location = _post(client, f"/handoffs/{handoff_id}/abandon").headers["location"]
    assert "写好的那份没有存进书架" in client.get(location).text


def test_going_back_brings_the_list_along(env, client):  # noqa: F811
    handoff_id, root = _export(env)
    _import(env, root, env.good + "- 没标出处\n")
    _post(client, f"/handoffs/{handoff_id}/reopen")
    assert client.stub.resumed == [""] and not (root / "没通过的条目.md").exists()
    _post(client, f"/handoffs/{handoff_id}/reopen", fix="1")
    assert "有 1 条没有通过，清单在 没通过的条目.md" in client.stub.resumed[-1]
    listed = (root / "没通过的条目.md").read_text(encoding="utf-8")
    assert "没有出处" in listed and "没标出处" in listed and "行，在「" in listed


def test_signed_out_is_said_in_the_panel(env, client, monkeypatch):  # noqa: F811
    def signed_out(harness):
        raise runners.SignedOut("Claude Code 还没有登录：请打开终端运行 claude auth login", "claude auth login")

    monkeypatch.setattr(client.stub, "preflight", signed_out)
    answer = _post(client, f"/courses/{env.course_id}/handoffs", runner="native", harness="claude-code",
                   question_types="论述题 9 道", requirements="分条写")
    panel = answer.text.split('<form class="panel"', 1)[1].split("</form>", 1)[0]  # 就在这一页上，填过的都还在
    assert answer.status_code == 200 and 'data-copy="claude auth login"' in panel
    assert "<b>Claude Code 还没有登录</b>" in panel and 'data-recheck="claude-code"' in panel
    assert 'value="论述题 9 道"' in panel and "分条写</textarea>" in panel
    with _library(env) as library:
        assert HandoffStore(library).list(library.course_by_id(env.course_id)) == []


def test_old_records_without_the_newer_fields_still_open(env, client):  # noqa: F811
    _, root = _export(env)
    result = _import(env, root, env.good).result
    for check in ({}, {"items": 3, "passed": True, "issues": [], "hints": [{"state": "covered", "number": 1, "quote": "原话"}]}):
        with _library(env) as library:
            library.conn.execute("UPDATE handoff_result SET check_json = ? WHERE id = ?", (json.dumps(check), result.id))
            library.conn.commit()
        assert client.get(f"/handoffs/results/{result.id}").status_code == 200


def test_failed_checks_are_labelled_in_plain_words(env):  # noqa: F811
    """清单里给 AI 看的说法不出现在页面上；没列进对照表的照原样。"""
    line = STYLES.split("\n").index("- 出处写错的一条，a < b。 [[L3 S999]]") + 1
    issues = [{"kind": "hint_missing", "label": "强考试提示没有覆盖", "blocking": True, "line": 0, "text": "提示", "detail": "成品里没有写"},
              {"kind": "unsupported", "label": "出处里找不到依据", "blocking": True, "line": line, "text": "一条", "detail": "没有这句"},
              {"kind": "bad_cite", "label": "出处不存在", "blocking": True, "line": line, "text": "一条", "detail": "没有这句"}]
    with _library(env) as library:
        doc = build_doc("资料", STYLES, {"issues": issues}, CourseSources(library, library.course_by_id(env.course_id)))
    assert [issue["label"] for issue in doc.issues] == ["老师说会考的漏了", "出处里没有这个内容", "出处不存在"]
    assert doc.lost[0]["detail"] == "资料里没有写"
    assert "<b>出处里没有这个内容。</b>" in "".join(str(block.get("html", "")) for topic in doc.topics for block in topic.blocks)


def test_formula_commands_are_not_looked_up():
    formula = r"\begin{aligned} \text{滴度} &= \frac{780}{0.2} \\ &= x \end{aligned}"
    assert missing_tokens(formula, "780 除以 0.2", formula=True) == []
    assert missing_tokens(r"$\text{MOI} = \frac{a}{b}$", "没有") == ["MOI"]
