"""第四轮第 1 批第 1 组：学习效果速赢（L-1 主动回忆与答案拆分、L-2 上半复习时间、L-4 引导思考）。"""

import json
import re
from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from lecture_analyzer.conversations import QAStore
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.knowledge import CourseMemory
from lecture_analyzer.library import Library
from lecture_analyzer.materials import MaterialStore, NewItem
from lecture_analyzer.pipeline import qa as qa_module
from lecture_analyzer.pipeline.materials import memory_fingerprint
from lecture_analyzer.pipeline.qa import TUTOR_INSTRUCTIONS, answer_question, split_tutor_answer
from lecture_analyzer.pipeline.report import build_plan, generate_report, save_report
from lecture_analyzer.pipeline.review import REVIEW_STALE_DAYS, review_age_days, review_book
from lecture_analyzer.schemas import WorkedExample
from lecture_analyzer.textnorm import normalize_zh
from lecture_analyzer.web import create_app
from lecture_analyzer.web.views import course_progress

from .conftest import REPO_ROOT, RoutingProvider
from .test_pipeline_run import _run
from .test_report import REVIEW, _fake_models, _prepare
from .test_web_analysis import InlineRunner

BASE = "http://127.0.0.1"


def _client(env) -> TestClient:
    return TestClient(create_app(env.cfg), base_url=BASE)


def _add_example_and_material(env) -> int:
    """给唯一的知识点加一道例题，并加一份带答案、已对应到 K1 的模拟题。"""
    with Library(env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(env.course_id)
        lecture = library.lecture_by_id(env.lecture_id)
        notes = library.notes(lecture.id)
        notes.examples = [WorkedExample(title="剂量计算", problem_md="题干：60 kg 病人首剂多少？",
                                        solution_md="解答：按 10 mg/kg 计算。", segment_ids=[3], slide_pages=[])]
        library.save_notes(lecture.id, notes, "fake", "fake-model")
        store = MaterialStore(library)
        material = store.add(course, "mock_exam", "模拟题（样例）", "mock.pdf")
        store.replace_items(material.id, [NewItem(
            label="一、1", item_type="名词解释", content_md="题干：什么是首过效应？", score=5,
            answer_md="答案：药物首次经过肝脏被代谢。", pages=[1])])
        item = store.items(material.id)[0]
        store.set_item_kps(material.id, {item.id: [1]})
        store.set_step(material.id, "kp_map", "done",
                       fingerprint=memory_fingerprint(CourseMemory(library).tree(course)))
        return material.id


def test_review_splits_example_and_material_answers(m1_env):
    """L-1：例题题干先显示，解答放进嵌套的「看解答」；资料答案同样单独折叠。"""
    _run(m1_env)
    _add_example_and_material(m1_env)

    page = _client(m1_env).get(f"/courses/{m1_env.course_id}/review").text
    assert "例题：剂量计算" in page and "题干：60 kg 病人首剂多少？" in page
    assert "<summary>看解答</summary>" in page and "解答：按 10 mg/kg 计算。" in page
    assert page.index("题干：60 kg") < page.index("<summary>看解答</summary>")  # 先看到题干，再看解答入口
    assert "：「模拟题（样例）」一、1" in page and "<summary>看答案</summary>" in page
    assert "答案：药物首次经过肝脏被代谢。" in page
    assert page.index("<summary>看答案</summary>") < page.index("答案：药物首次经过肝脏被代谢。")


def test_review_and_report_have_recall_mode(m1_env, monkeypatch):
    """L-1：总复习与考前报告都有默认关闭的自测模式开关与可遮盖的要点标记。"""
    _prepare(m1_env, monkeypatch)
    _fake_models(monkeypatch, {
        "KPRanking": [json.dumps({"ranking": [{"kp": "K1", "reason": "期末会考", "question_types": ["简答题"],
                                               "evidence": ["Q1"]}]}, ensure_ascii=False)],
        "ReviewChapter": [json.dumps(REVIEW, ensure_ascii=False)],
    })
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        plan = build_plan(m1_env.cfg, library, course)
        report_id, _ = save_report(library, m1_env.cfg.data_dir, plan,
                                   generate_report(m1_env.cfg, library, plan, report=lambda _: None))

    client = _client(m1_env)
    page = client.get(f"/reports/{report_id}").text
    assert 'data-recall-toggle aria-pressed="false">遮住答案</button>' in page and "data-recall>" in page
    assert "data-peek>再遮住</button>" in page and "想一想</b>" in page
    assert ' recalling"' not in page and "localStorage" not in page
    # 开没开和看重点共用界面状态里的 recall：直接写在页面上，打开时不会先闪出答案
    assert _flag(client, page, "recall").status_code < 400
    assert 'class="wrap report recalling" data-report' in client.get(f"/reports/{report_id}").text
    _flag(client, page, "recall", on="0")
    # 看重点里在「更多」：默认不开，每个考点有一个「看答案」的按钮；再开一次就全部重新遮住
    review_page = client.get(f"/courses/{m1_env.course_id}/review").text
    assert 'data-flag="recall"></label>' in review_page and "遮住答案，自己先想" in review_page
    assert review_page.count("data-peek>看答案</button>") == review_page.count('<article class="leaves') >= 1
    script = (REPO_ROOT / "src/lecture_analyzer/web/static/review.js").read_text(encoding="utf-8")
    assert 'if (name === "recall") $$(".leaves.peek", spread)' in script


def _flag(client, page, name, on="1"):
    csrf = re.search(r'data-csrf="([^"]+)"', page).group(1)
    return client.post("/ui/flag", data={"csrf": csrf, "name": name, "on": on}, headers={"Origin": "http://127.0.0.1"})


def test_recall_rehide_is_print_safe_and_qa_page_free(m1_env):
    """自测重测入口只在总复习与考前报告：提问页不加开关；「看答案」「再遮住」都不打印，印出来的正文不遮。"""
    _run(m1_env)
    client = _client(m1_env)
    qa_page = client.get(f"/courses/{m1_env.course_id}/qa").text
    assert "data-recall-toggle" not in qa_page and "data-peek" not in qa_page

    css = (REPO_ROOT / "src" / "lecture_analyzer" / "web" / "static" / "pages.css").read_text(encoding="utf-8")
    printed = css.split("@media print {", 1)[1]
    assert ".recalling .report-point:not(.peek) .veil { display: none; }" in printed
    assert ".recalling .report-point:not(.peek) [data-recall] { display: block; }" in printed
    point = (REPO_ROOT / "src/lecture_analyzer/web/templates/_report_point.html").read_text(encoding="utf-8")
    assert 'class="veil no-print"' in point and "recover no-print" in point


def test_reviewed_times_drive_stale_hint(m1_env):
    """L-2 上半：看过的那一个写着几天前看过；界面不催，考前报告里仍提醒。"""
    _run(m1_env)
    name = normalize_zh("阿司匹林的剂量分段")
    old = (datetime.now() - timedelta(days=10)).isoformat(timespec="seconds")
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        library.set_reviewed(course.id, name, True)
        library.conn.execute("UPDATE kp_review SET reviewed_at = ? WHERE course_id = ? AND name_norm = ?",
                             (old, course.id, name))
        library.conn.commit()
        assert library.reviewed_names(course.id) == {name}  # 原方法保持不变
        assert library.reviewed_times(course.id) == {name: old}
        entry = next(e for chapter in review_book(library, course) for e in chapter.entries if e.key == 1)
        assert entry.reviewed and entry.review_days == 10 and entry.review_stale

    assert review_age_days(old) == 10
    assert review_age_days("不是时间") is None
    client = _client(m1_env)
    page = client.get(f"/courses/{m1_env.course_id}/review").text
    assert 'data-seen="1"' in page and 'data-days="10"' in page
    assert "10 天前看过了</span>" in page
    course_page = client.get(f"/courses/{m1_env.course_id}").text
    assert "看过 1 个，共 1 个" in course_page and REVIEW_STALE_DAYS == 7
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        assert course_progress(library, library.course_by_id(m1_env.course_id))["kp_stale"] == 1


def _qa_models(monkeypatch, answer_md: str) -> list[RoutingProvider]:
    routes = {"QARetrieval": [json.dumps({"knowledge_points": ["K1"], "lectures": []}, ensure_ascii=False)],
              "QAAnswer": [json.dumps({"found": True, "answer_md": answer_md, "supplement_md": ""},
                                      ensure_ascii=False)]}
    created: list[RoutingProvider] = []

    def fake(profile):
        provider = RoutingProvider(routes, profile.model_copy(update={"model": "fake-model"}))
        created.append(provider)
        return provider

    monkeypatch.setattr(qa_module, "create_provider", fake)
    return created


def _answer_system(created: list[RoutingProvider]) -> str:
    return [call["system"] for provider in created for call in provider.calls
            if call["schema"].__name__ == "QAAnswer"][-1]


def test_tutor_instructions_only_appended_when_enabled(m1_env, monkeypatch):
    """L-4：关闭时回答提示词与现在逐字一致；开启时只在末尾追加引导指令，并把完整答案拆出来。"""
    _run(m1_env)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        ctx = qa_module.QAContext(m1_env.cfg, library, course, "问题", None, ())
        expected = qa_module._prompt(ctx, "qa_answer")

        created = _qa_models(monkeypatch, "三段剂量 [N1]")
        result = answer_question(m1_env.cfg, library, course, "剂量怎么分？", report=lambda _: None)
        assert _answer_system(created) == expected  # 默认提示词逐字不变
        assert TUTOR_INSTRUCTIONS not in _answer_system(created)
        assert "tutor" not in result and "final_answer_md" not in result

        created = _qa_models(monkeypatch, "先回忆一下剂量分段。\n\n---完整答案---\n\n完整答案 [N1]")
        result = answer_question(m1_env.cfg, library, course, "剂量怎么分？", report=lambda _: None, tutor=True)
        assert _answer_system(created) == expected + "\n\n" + TUTOR_INSTRUCTIONS
        assert result["tutor"] is True
        assert result["answer_md"] == "先回忆一下剂量分段。"
        assert result["final_answer_md"] == "完整答案 [N1]"

    assert split_tutor_answer("没有标记的回答") == ("没有标记的回答", "")
    assert split_tutor_answer("引导\n**---完整答案---**：\n解答") == ("引导", "解答")


def test_qa_tutor_flag_saved_per_thread(m1_env, monkeypatch):
    """L-4：引导思考随提问存进任务参数和问答记录，回答页标明本轮模式，下一问沿用。"""
    _run(m1_env)
    _qa_models(monkeypatch, "先想一想。\n---完整答案---\n完整答案 [N1]")
    app = create_app(m1_env.cfg)
    app.state.jobs = InlineRunner(m1_env.cfg, m1_env.cfg.data_dir / "lecture.db")
    client = TestClient(app, base_url=BASE, follow_redirects=False)
    response = client.post(f"/courses/{m1_env.course_id}/qa", data={
        "csrf": app.state.csrf_token, "question": "剂量怎么分？", "lecture": str(m1_env.lecture_id), "tutor": "1",
    })
    assert response.status_code == 303
    location = response.headers["location"]
    page = client.get(location).text
    assert "先引导我想" in page and "看完整答案" in page and "qa-final-answer" in page
    assert 'name="tutor" value="1" checked' in page  # 对话里的下一问沿用这一选择

    thread = int(location.split("thread=")[1].split("#")[0])
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        assert QAStore(library).thread(course, thread)[-1].result["tutor"] is True
        assert JobStore(library).of_kind(course, "qa")[-1].params["tutor"] is True

    new_page = client.get(f"/courses/{m1_env.course_id}/qa").text
    assert 'name="tutor" value="1" checked' not in new_page  # 新对话默认关闭
