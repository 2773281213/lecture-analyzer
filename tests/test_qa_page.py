"""提问页的新版式：一屏一个实心按钮、之前问过的列表、更多里的几项、再问一次、忘掉前面的对话。"""

import json
import re
from pathlib import Path

import pytest

from lecture_analyzer.conversations import QAStore, remembered
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.library import Library
from lecture_analyzer.pipeline import qa as qa_module

from .conftest import RoutingProvider, dialog
from .test_pipeline_run import _run
from .test_web import _post
from .test_web_analysis import _client

STATIC = Path(__file__).resolve().parents[1] / "src" / "lecture_analyzer" / "web" / "static"


def _answer(**extra) -> dict:
    return {"question": "问", "answer_md": "答案正文。", "supplement_md": "", "found": True, "kps": [], "lectures": [],
            "scope": None, "evidence": {}, "attachments": [], "models": {"answer": "fake"}, "note": "", **extra}


def _add(env, thread: int, question: str, **extra) -> int:
    with Library(env.cfg.data_dir / "lecture.db") as library:
        return QAStore(library).add(library.course_by_id(env.course_id), None, thread, question, _answer(**extra), ["fake"])


def _main(page: str) -> str:
    return page.split('id="main"', 1)[1].split("</main>", 1)[0]


@pytest.fixture
def qa(m1_env):
    _run(m1_env)
    return m1_env, _client(m1_env), f"/courses/{m1_env.course_id}/qa"


def test_page_uses_the_new_base_and_one_solid_button(qa):
    env, client, url = qa
    _add(env, 1, "第一个问题？")
    for address in (url, f"{url}?thread=1"):
        page = client.get(address).text
        assert '<html class="ui"' in page and "/static/qa.js" in page and "/static/app.js" not in page
        assert len(re.findall(r'class="btn go"', _main(page))) == 1
        assert "加图片或文件" in page and "显示依据" not in page


def test_past_questions_are_listed_and_managed_inside(qa):
    """问过的一行一段，点进去就能看出处、存下来、删掉；列表里不堆这些按钮。"""
    env, client, url = qa
    _add(env, 1, "第一段问的？")
    _add(env, 2, "第二段问的？")
    page = _main(client.get(url).text)
    assert ">问过的</h2>" in page and page.index("第二段问的？") < page.index("第一段问的？")  # 最近的在前
    assert "/delete" not in page
    for thread in (1, 2):
        assert f'href="{url}?thread={thread}"' in page
        head = _main(client.get(f"{url}?thread={thread}").text).split("</header>", 1)[0]
        assert f'action="{url}/{thread}/delete"' in head and "看出处" in head  # 标题下面就能删
        assert 'data-dialog="export"' in head
        card = dialog(client.get(f"{url}?thread={thread}").text, "export")
        assert f'action="{url}/{thread}/export.docx"' in card and f'formaction="{url}/{thread}/export.md"' in card
        assert f'<a class="back" href="{url}">' in head  # 回到问过的那一页


def test_more_menu_holds_preview_and_forget(qa):
    env, client, url = qa
    new = _main(client.get(url).text)
    menu = new.split('id="ask-options" hidden>', 1)[1].split("</form>", 1)[0]
    assert "先看会带哪些内容" in menu and "让它忘掉前面的对话" not in menu  # 新对话没有可忘的
    assert 'name="tutor"' in menu and 'name="course_only"' in menu and 'name="answer_style"' in menu
    _add(env, 1, "第一个问题？")
    old = _main(client.get(f"{url}?thread=1").text)
    menu = old.split('id="ask-options" hidden>', 1)[1].split("</form>", 1)[0]
    assert 'form="qa-reset">让它忘掉前面的对话' in menu
    assert f'<form id="qa-reset" method="post" action="{url}/1/reset"' in old


def test_lecture_scope_from_the_address(qa):
    env, client, url = qa
    assert f'<option value="{env.lecture_id}" selected' in client.get(f"{url}?lecture={env.lecture_id}").text


def test_ask_again_carries_the_same_choices(qa):
    env, client, url = qa
    turn = _add(env, 1, "剂量怎么分？", tutor=True, course_only=True, course_only_source="checkbox",
                answer_style="concise", answer_style_source="select")
    card = client.get(f"{url}?thread=1").text.split(f'id="qa-{turn}"', 1)[1].split("</article>", 1)[0]
    form = card.split(f'<form method="post" action="{url}"', 1)[1].split("</form>", 1)[0]
    for name, value in (("question", "剂量怎么分？"), ("thread", "1"), ("tutor", "1"), ("course_only", "1"),
                        ("answer_style", "concise")):
        assert f'name="{name}" value="{value}"' in form
    assert ">再问一次</button>" in form


def test_forget_really_leaves_out_earlier_turns(qa, monkeypatch):
    """「让它忘掉前面的对话」不是只清工具那边的记录：下次提问真的不带上前面的问答，问答本身都还在。"""
    env, client, url = qa
    answer = json.dumps({"found": True, "answer_md": "答案。[N1]", "supplement_md": ""}, ensure_ascii=False)
    routes = {"QARetrieval": [json.dumps({"knowledge_points": ["K1"], "lectures": []})] * 2, "QAAnswer": [answer] * 2}
    providers = []

    def create(profile):
        providers.append(RoutingProvider(routes, profile.model_copy(update={"model": "fake"})))
        return providers[-1]

    monkeypatch.setattr(qa_module, "create_provider", create)
    _add(env, 1, "上一个问题独有的字样")
    _post(client, url, question="接着问一", thread="1", lecture="")
    assert "上一个问题独有的字样" in str([call for p in providers for call in p.calls])
    done = _post(client, f"{url}/1/reset")
    page = client.get(done.headers["location"]).text
    assert "上一个问题独有的字样" in page and "它不记得上面的问答" in page and "问过的都还在" in page
    providers.clear()
    _post(client, url, question="接着问二", thread="1", lecture="")
    sent = str([call for p in providers for call in p.calls])
    assert "接着问二" in sent and "上一个问题独有的字样" not in sent and "接着问一" not in sent


def test_remembered_starts_after_the_last_mark(m1_env):
    for question, extra in (("甲", {"forgotten": True}), ("乙", {}), ("丙", {"forgotten": True}), ("丁", {})):
        _add(m1_env, 1, question, **extra)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        store, course = QAStore(library), library.course_by_id(m1_env.course_id)
        assert [turn.question for turn in remembered(store.thread(course, 1))] == ["丁"]
        store.forget_before(course, 1)
        assert remembered(store.thread(course, 1)) == [] and len(store.thread(course, 1)) == 4
        store.forget_before(course, 99)  # 还没有问答的对话：什么都不用记


def test_running_and_failed_questions_say_what_happened(qa):
    env, client, url = qa
    with Library(env.cfg.data_dir / "lecture.db") as library:
        course, store = library.course_by_id(env.course_id), JobStore(library)
        for thread, state, error in ((1, "running", ""), (2, "failed", "QuotaExhausted: 额度已用尽（重置时间 23:22）")):
            job = store.add(course, "qa", {"thread": thread, "question": f"问题{thread}"})
            library.conn.execute("UPDATE job SET state = ?, error = ? WHERE id = ?", (state, error, job.id))
        library.conn.commit()
    listed = _main(client.get(url).text)
    assert "正在答" in listed and "没有答成" in listed
    assert "data-qa-job=" in client.get(f"{url}?thread=1").text
    failed = _main(client.get(f"{url}?thread=2").text)
    assert "额度用完了" in failed and "QuotaExhausted" not in failed and "看细节" in failed


def test_script_takes_files_from_picker_drop_and_paste():
    script = (STATIC / "qa.js").read_text(encoding="utf-8")
    for event in ('addEventListener("drop"', 'addEventListener("paste"', "[data-attach-pick]", '"lec:jobs"', "[data-qa-look]"):
        assert event in script
    assert "Harness" not in script and "档案" not in script  # 预览里不说内部词
