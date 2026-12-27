import json

from fastapi.testclient import TestClient

from lecture_analyzer.job_handlers import run_job
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.knowledge import KnowledgePoint, KPAppearance
from lecture_analyzer.library import Library
from lecture_analyzer.materials import MaterialStore
from lecture_analyzer.pipeline import report as report_module
from lecture_analyzer.pipeline import review as review_module
from lecture_analyzer.reports import ReportStore
from lecture_analyzer.pipeline.ingest import import_materials
from lecture_analyzer.web import create_app
import lecture_analyzer.web.views as views_module

from .conftest import RoutingProvider, last_job_id
from .test_materials import _pdf
from .test_pipeline_run import _run
from .test_report import _prepare
from .test_web import BASE, _post


class InlineRunner:
    """测试里同步执行后台任务（不启动子进程，假模型才生效）。"""

    def __init__(self, cfg, db_path):
        self.cfg, self.db_path = cfg, db_path

    def start(self):
        pass

    def submit(self, job_id):
        run_job(self.cfg, self.db_path, job_id)

    def cancel(self, job_id):
        with Library(self.db_path) as library:
            return JobStore(library).cancel(job_id)

    def shutdown(self):
        pass


def _client(env) -> TestClient:
    app = create_app(env.cfg)
    app.state.jobs = InlineRunner(env.cfg, env.cfg.data_dir / "lecture.db")
    return TestClient(app, base_url=BASE, follow_redirects=False)


def _fake_report_models(monkeypatch):
    ranking = {"ranking": [{"kp": "K1", "reason": "老师说期末一定会考", "question_types": ["简答题"],
                            "evidence": ["Q1", "M1"]}]}
    review = {"overview_md": "总论", "entries": [{"kp": "K1", "summary_md": "先背三段剂量", "sources": [],
                                                 "emphasis": [], "examples": []}]}
    routes = {"KPRanking": [json.dumps(ranking, ensure_ascii=False)],
              "ReviewChapter": [json.dumps(review, ensure_ascii=False)]}
    fake = lambda profile: RoutingProvider(routes, profile.model_copy(update={"model": "fake-model"}))  # noqa: E731
    monkeypatch.setattr(report_module, "create_provider", fake)
    monkeypatch.setattr(review_module, "create_provider", fake)


def test_report_job_from_course_page(m1_env, monkeypatch):
    _prepare(m1_env, monkeypatch)
    _fake_report_models(monkeypatch)
    client = _client(m1_env)
    page = client.get(f"/courses/{m1_env.course_id}")
    assert "写一份考前报告" in page.text and "模拟题（样例）" in page.text and 'name="lecture" value="3"' in page.text

    response = client.post(f"/courses/{m1_env.course_id}/report",
                           data={"csrf": client.app.state.csrf_token, "lecture": "3", "model": "claude"})
    assert response.status_code == 303 and response.headers["location"] == f"/courses/{m1_env.course_id}#report"
    job_id = last_job_id(client)
    status = client.get(f"/api/jobs/{job_id}").json()
    assert status["state"] == "done" and status["url"].startswith("/reports/")
    assert ">看结果</a>" in client.get(f"/jobs/{job_id}").text

    report = client.get(status["url"])
    assert report.status_code == 200
    review_link = f'href="/courses/{m1_env.course_id}/review#k-1"'
    for text in (f'1. <a class="kp-link" {review_link}>阿司匹林的剂量分段</a>', "先背三段剂量", "可能考简答题",
                 "这份报告怎么来的", "data-print>直接打印</button>"):  # 知识点名称链接到总复习里的具体内容
        assert text in report.text
    for text in ("共识分", "参考分"):  # 不显示推断过程（模型名次、分数）
        assert text not in report.text
    # 老师原话只出现在「显示依据」打开的考点依据区里（带 data-evidence），不混进正文
    quote_at = report.text.index("这个期末一定会考")
    assert report.text.rindex('data-recall>', 0, quote_at) < report.text.rindex(
        '<div class="point-evidence" data-evidence>', 0, quote_at)
    download = client.get(status["url"] + "/markdown")
    assert download.status_code == 200 and "attachment" in download.headers["content-disposition"]
    assert "## 1. 阿司匹林的剂量分段" in download.text
    course_page = client.get(f"/courses/{m1_env.course_id}").text
    assert status["url"] in course_page and "再写一份" in course_page


def test_legacy_report_and_delete(m1_env):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        old = {"course": "药理学", "generated_at": "2026-10-15T18:22:17", "models": [], "warnings": [],
               "scope": {"lectures": [], "materials": []}, "priorities": [{"rank": 1, "name": "阿司匹林的剂量分段"}]}
        report_id = ReportStore(library).add(course, "考前报告 2026-10-15 18:22", {}, old, ["claude"])
    client = _client(m1_env)
    page = client.get(f"/reports/{report_id}").text
    assert "这是旧版报告" in page and "阿司匹林的剂量分段" in page  # M3 的旧报告只显示考点名称
    assert "这是旧版报告" in client.get(f"/reports/{report_id}/markdown").text
    deleted = _post(client, f"/reports/{report_id}/delete")
    assert deleted.status_code == 303 and deleted.headers["location"] == f"/courses/{m1_env.course_id}#analysis"
    assert "已删除「考前报告 2026-10-15 18:22」" in client.get(deleted.headers["location"]).text
    assert client.get(f"/reports/{report_id}").status_code == 404


def test_report_form_is_validated_before_queueing(m1_env, monkeypatch):
    _prepare(m1_env, monkeypatch)
    client = _client(m1_env)
    bad_model = _post(client, f"/courses/{m1_env.course_id}/report", model="不存在的档案")
    assert bad_model.status_code == 400 and "不存在的档案" in bad_model.text
    bad_lecture = _post(client, f"/courses/{m1_env.course_id}/report", lecture="9")
    assert bad_lecture.status_code == 400 and "没有第 9 讲" in bad_lecture.text
    assert client.post(f"/courses/{m1_env.course_id}/report", data={"lecture": "3"}).status_code == 403  # 没有令牌
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        assert JobStore(library).recent(library.course_by_id(m1_env.course_id)) == []


def test_failed_job_shows_error_and_review_job(m1_env, monkeypatch):
    _prepare(m1_env, monkeypatch)
    monkeypatch.setattr(report_module, "create_provider", lambda profile: (_ for _ in ()).throw(RuntimeError("断网")))
    client = _client(m1_env)
    failed = _post(client, f"/courses/{m1_env.course_id}/report")
    status = client.get(f"/api/jobs/{last_job_id(client)}").json()
    assert status["state"] == "failed" and "所有模型都没能给出排名" in status["error"]

    review = {"overview_md": "本章概览", "entries": [{"kp": "K1", "summary_md": "要点", "sources": [], "emphasis": [],
                                                    "examples": []}]}
    monkeypatch.setattr(review_module, "create_provider", lambda profile: RoutingProvider(
        {"ReviewChapter": [json.dumps(review, ensure_ascii=False)]}, profile.model_copy(update={"model": "fake"})))
    done = _post(client, f"/courses/{m1_env.course_id}/review/generate")
    status = client.get(f"/api/jobs/{last_job_id(client)}").json()
    assert status["state"] == "done" and status["url"] == f"/courses/{m1_env.course_id}/review"
    assert "本章概览" in client.get(status["url"]).text


def test_interrupted_jobs_are_failed_on_startup(m1_env):
    from lecture_analyzer.job_runner import JobRunner

    db = m1_env.cfg.data_dir / "lecture.db"
    with Library(db) as library:
        job = JobStore(library).add(library.course_by_id(m1_env.course_id), "review", {})
    with TestClient(create_app(m1_env.cfg), base_url=BASE):  # 启动时成为执行器，先把上次没执行完的任务标为已暂停
        pass
    with Library(db) as library:
        stored = JobStore(library).get(job.id)
    assert stored.state == "paused" and "软件关掉时还没做完" in stored.progress
    assert isinstance(create_app(m1_env.cfg).state.jobs, JobRunner)


def test_material_page_and_page_images(m1_env):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        material = import_materials(library, m1_env.cfg.data_dir, course, [_pdf(m1_env.tmp_path / "第二章.pdf", 2)],
                                    "slides", report=lambda _: None).materials[0]
        MaterialStore(library).set_lecture_pages(m1_env.lecture_id, [], "auto")
    client = _client(m1_env)
    page = client.get(f"/materials/{material.id}")
    assert page.status_code == 200 and "第二章" in page.text and "接着认完" in page.text  # 还没识别页面
    assert 'id="page-viewer"' in page.text and "课程记忆" not in page.text  # 图片在本页翻着看
    image = client.get(f"/materials/{material.id}/pages/1.png")
    assert image.status_code == 200 and image.content.startswith(b"\x89PNG")
    assert client.get(f"/materials/{material.id}/pages/3.png").status_code == 404
    assert client.get("/materials/999").status_code == 404
    assert "第二章" in client.get(f"/courses/{m1_env.course_id}").text


def test_jobs_api_and_cancel(m1_env):
    client = _client(m1_env)  # 先启动：启动时会把没结束的任务标为中断
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        job = JobStore(library).add(library.course_by_id(m1_env.course_id), "rebuild", {})
    listing = client.get("/api/jobs").json()
    assert listing["active"] == 1 and listing["jobs"][0]["label"] == "重新给考点分章" and listing["jobs"][0]["active"]
    assert client.post(f"/jobs/{job.id}/cancel", data={}).status_code == 403  # 没有令牌
    cancelled = _post(client, f"/jobs/{job.id}/cancel")
    assert cancelled.status_code == 303 and cancelled.headers["location"] == f"/jobs/{job.id}"
    status = client.get(f"/api/jobs/{job.id}").json()
    assert (status["state"], status["state_label"], status["active"]) == ("cancelled", "不做了", False)
    assert client.get("/api/jobs").json()["active"] == 0
    assert _post(client, "/jobs/999/cancel").status_code == 400


def test_job_pause_resume_retry_buttons(m1_env):
    """单个任务的暂停 / 继续 / 重试，以及任务页顶部的全部暂停 / 全部继续 / 全部重试。
    执行器不启动（只改任务表、不执行），看得清每一步的状态变化。"""
    from lecture_analyzer.job_runner import JobRunner

    db = m1_env.cfg.data_dir / "lecture.db"
    app = create_app(m1_env.cfg)
    app.state.jobs = JobRunner(m1_env.cfg, db, command=lambda job_id: ["unused"])
    client = TestClient(app, base_url=BASE, follow_redirects=False)
    with Library(db) as library:
        course = library.course_by_id(m1_env.course_id)
        store = JobStore(library)
        first = store.add(course, "rebuild", {})
        second = store.add(course, "process_material", {"materials": [1]})
        failed = store.add(course, "review", {"all": True})
        store.fail(failed.id, "模型请求失败")

    page = client.get("/jobs").text
    assert "全部停一下（2）" in page and "全部再试一次（1）" in page and "全部接着做" not in page
    assert f'action="/jobs/{first.id}/pause"' in page and f'action="/jobs/{failed.id}/retry"' in page

    paused = _post(client, f"/jobs/{first.id}/pause", back="jobs")
    assert paused.status_code == 303 and paused.headers["location"] == "/jobs"
    assert client.get(f"/api/jobs/{first.id}").json()["state_label"] == "停下了"
    job_page = client.get(f"/jobs/{first.id}").text
    assert f'action="/jobs/{first.id}/resume"' in job_page and f'action="/jobs/{first.id}/cancel"' in job_page
    assert _post(client, f"/jobs/{first.id}/resume").headers["location"] == f"/jobs/{first.id}"
    assert client.get(f"/api/jobs/{first.id}").json()["state"] == "queued"

    assert _post(client, "/jobs/pause-all").headers["location"] == "/jobs"
    page = client.get("/jobs").text
    assert "2 件都停下了" in page and "全部接着做（2）" in page and "全部停一下" not in page
    _post(client, "/jobs/resume-all")
    assert client.get("/api/jobs").json()["active"] == 2

    retried = _post(client, f"/jobs/{failed.id}/retry")
    with Library(db) as library:
        new = JobStore(library).latest(1)[0]
    assert retried.headers["location"] == f"/jobs/{new.id}"
    assert (new.kind, new.params, new.state) == ("review", {"all": True}, "queued")
    assert _post(client, f"/jobs/{failed.id}/retry").headers["location"] == f"/jobs/{new.id}"  # 同样的任务已在排队
    with Library(db) as library:
        assert JobStore(library).latest(1)[0].id == new.id  # 没有重复提交
    _post(client, "/jobs/retry-all")
    assert "没有要再试的" in client.get("/jobs").text
    assert _post(client, "/jobs/999/pause").status_code == 400


def test_report_page_shows_review_progress(m1_env):
    """报告页顶部显示复习进度；找不到 key 的旧知识不计入分母，分母与本报告考点数不一致时只写总数。"""
    _run(m1_env)
    points = [
        {"rank": 1, "key": 1, "name": "阿司匹林的剂量分段", "priority": 3, "types": [], "summary_md": "要点"},
        {"rank": 2, "key": 999, "name": "已删除的知识点", "priority": 2, "types": [], "summary_md": "要点"},
    ]
    result = {"version": 2, "course": "药理学", "generated_at": "2026-10-22T23:30:00", "models": [], "warnings": [],
              "scope": {"lectures": [], "materials": []}, "points": points, "excluded": []}
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        library.set_reviewed(course.id, "阿司匹林的剂量分段", True)
        report_id = ReportStore(library).add(course, "考前报告", {}, result, ["claude"])
    page = _client(m1_env).get(f"/reports/{report_id}").text
    assert "一共 2 个考点，看过 1 个" in page


def test_report_progress_checks_name_when_key_was_reused(m1_env, monkeypatch):
    """重建课程记忆后旧报告的 K 编号可能被别的知识点占用：名称对不上时按名称/别名重新找。"""
    _run(m1_env)
    first = KnowledgePoint(1, "阿司匹林的剂量分段", "总论", (), (KPAppearance(1, 1, 1, "first", 1),))
    reused = KnowledgePoint(2, "后来新建的知识点", "总论", (), (KPAppearance(1, 1, 1, "first", 1),))

    class FakeMemory:
        def __init__(self, library):
            pass

        def tree(self, course):
            return [first, reused]

    monkeypatch.setattr(views_module, "CourseMemory", FakeMemory)
    result = {"version": 2, "course": "药理学", "generated_at": "2026-10-22T23:30:00", "models": [], "warnings": [],
              "scope": {"lectures": [], "materials": []},
              "points": [{"rank": 1, "key": 2, "name": "阿司匹林的剂量分段", "priority": 3,
                          "types": [], "summary_md": "要点"}],
              "excluded": []}
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        library.set_reviewed(course.id, "阿司匹林的剂量分段", True)
        report_id = ReportStore(library).add(course, "考前报告", {}, result, ["claude"])
    page = _client(m1_env).get(f"/reports/{report_id}").text
    assert "一共 1 个考点，看过 1 个" in page


def test_old_plan_report_without_candidates_keeps_old_text(m1_env):
    """旧 version 3 报告没有 candidates 字段时，仍显示原来的空组说明，不误报「笔记没标注」。"""
    result = {
        "version": 3, "course": "药理学", "generated_at": "2026-10-22T23:30:00", "models": [], "warnings": [],
        "scope": {"lectures": [], "materials": []}, "points": [], "excluded": [],
        "plan_table": [{"name": "名词解释", "count": 5, "points_each": 4, "total_points": 20, "share": 1, "note": ""}],
        "plan_form": "", "answer_rules": [], "groups": [{"type": "名词解释", "ranks": []}],
    }
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        report_id = ReportStore(library).add(library.course_by_id(m1_env.course_id), "旧报告", {}, result, ["claude"])
    page = _client(m1_env).get(f"/reports/{report_id}").text
    assert "这种题没有排在前面的考点" in page
    assert "把范围选大一点" not in page
    markdown = _client(m1_env).get(f"/reports/{report_id}/markdown").text
    # 空题型组只在网页上说明：导出不写空 `## 名词解释` 标题，也不写空组提示句
    assert "## 名词解释" not in markdown
    assert "没有排进前列的考点" not in markdown


def test_report_shows_must_points_and_folds_the_rest(m1_env):
    """考前报告只展开 ★★★ 必考考点，其余考点和不考的知识点折叠在后面。"""
    def point(rank, key, name, priority):
        return {"rank": rank, "key": key, "name": name, "priority": priority, "types": ["简答题"],
                "summary_md": f"{name}的要点"}

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        result = {"version": 2, "course": "药理学", "generated_at": "2026-10-22T23:30:00", "models": [], "warnings": [],
                  "scope": {"lectures": [], "materials": []},
                  "points": [point(1, 1, "阿司匹林的剂量分段", 3), point(2, 2, "肝药酶诱导", 2), point(3, 3, "首过效应", 1)],
                  "excluded": [{"name": "药物经济学"}]}
        report_id = ReportStore(library).add(course, "考前报告 2026-10-22 23:30", {}, result, ["claude"])
    page = _client(m1_env).get(f"/reports/{report_id}").text
    folded = page.index('<details class="fold rest-points">')
    assert "最可能考的<small>1 个</small>" in page and page.index('id="p-1"') < folded
    assert folded < page.index('id="p-2"') and folded < page.index('id="p-3"') < page.index("药物经济学")
    assert f'href="/courses/{m1_env.course_id}/review#k-2">肝药酶诱导</a>' in page  # 折叠区里的名称同样是链接
    assert "<li>药物经济学</li>" in page  # 没有编号的（旧数据）不加链接
    assert "还有 2 个考点，和老师说不考的 1 个" in page

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:  # 没有必考考点时给出说明
        result["points"] = [point(1, 2, "肝药酶诱导", 2)]
        result["excluded"] = []
        report_id = ReportStore(library).add(library.course_by_id(m1_env.course_id), "考前报告 2", {}, result, ["claude"])
    page = _client(m1_env).get(f"/reports/{report_id}").text
    assert "老师没有特别强调" in page and "还有 1 个考点" in page


def test_review_types_job_and_export(m1_env, monkeypatch):
    """按题型总复习任务：mode=types 入队，生成后导出 总复习-按题型.md，book.json 带 review_by_type。"""
    _run(m1_env)
    classify = {"assignments": [{"kp": "K1", "question_types": ["简答题"]}]}
    group = {"strategy_md": "先解释机制，再分点作答", "entries": [
        {"kp": "K1", "answer_md": "**三段剂量**：小剂量抗血凝", "emphasis": [], "examples": []}]}
    monkeypatch.setattr(review_module, "create_provider", lambda profile: RoutingProvider(
        {"KPTypeClassification": [json.dumps(classify, ensure_ascii=False)],
         "TypeReviewGroup": [json.dumps(group, ensure_ascii=False)]},
        profile.model_copy(update={"model": "fake"})))
    client = _client(m1_env)
    submitted = _post(client, f"/courses/{m1_env.course_id}/review/generate", mode="types")
    assert submitted.status_code == 303
    assert submitted.headers["location"] == f"/courses/{m1_env.course_id}/review?mode=types"  # 回到原来那个视图
    job_id = last_job_id(client)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        assert JobStore(library).get(job_id).params == {"mode": "types", "all": False}
    status = client.get(f"/api/jobs/{job_id}").json()
    assert status["state"] == "done"
    assert status["url"] == f"/courses/{m1_env.course_id}/review?mode=types"

    folder = m1_env.cfg.data_dir / "books" / "药理学"
    markdown = (folder / "总复习-按题型.md").read_text(encoding="utf-8")
    assert "简答题" in markdown and "三段剂量" in markdown
    book = json.loads((folder / "book.json").read_text(encoding="utf-8"))
    assert "review_by_type" in book
    types = {row["question_type"]: row for row in book["review_by_type"]}
    assert types["简答题"]["state"] == "ready"
    assert types["简答题"]["entries"][0]["answer_md"] == "**三段剂量**：小剂量抗血凝"


def test_single_chapter_single_type_and_classify_only_jobs(m1_env, monkeypatch):
    """Web 提交单章、单题型、仅自动归类任务：校验参数、只更新目标范围并跳转到对应锚点/题型页签。"""
    from urllib.parse import quote
    from lecture_analyzer.knowledge import CourseMemory, ResolvedIntegration, ResolvedKP
    from lecture_analyzer.pipeline.review_types import StoredTypeGroup
    from lecture_analyzer.schemas import LectureNotes
    from .conftest import make_profile

    _run(m1_env)
    # 补充第二章知识点，构成两章课程（药理学总论、解热镇痛药）
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(m1_env.course_id)
        notes = library.notes(m1_env.lecture_id)
        notes.knowledge_points.append(
            LectureNotes.model_validate({
                "title": "t", "outline": ["o"], "examples": [], "homework": [], "signals": [],
                "knowledge_points": [{"name": "对乙酰氨基酚", "summary_md": "肝毒性要点", "slide_pages": [],
                                      "segment_ids": [1], "minutes": 5}],
            }).knowledge_points[0]
        )
        library.save_notes(m1_env.lecture_id, notes, "fake", "fake-model")
        CourseMemory(library).apply(course, m1_env.lecture_id, ResolvedIntegration(
            kps=[
                ResolvedKP(note_index=2, key=2, is_new=True, name="对乙酰氨基酚", chapter="解热镇痛药",
                           aliases=[], role="first", minutes=5),
            ],
            signal_keys=[], references=[],
        ))

    client = _client(m1_env)
    url = f"/courses/{m1_env.course_id}/review/generate"

    # 参数长度与存在性校验
    assert _post(client, url, chapter="不存在的章").status_code == 400
    assert _post(client, url, chapter="章" * 201).status_code == 400
    assert _post(client, url, mode="types", question_type="不存在题型").status_code == 400
    assert _post(client, url, mode="types", question_type="题" * 81).status_code == 400

    # 1) 仅自动归类（classify_only=1）：只写 review_type_map，不写 review_by_type
    classify_payload = {"assignments": [
        {"kp": "K1", "question_types": ["名词解释", "简答题"]},
        {"kp": "K2", "question_types": ["简答题"]},
    ]}
    monkeypatch.setattr(review_module, "create_provider", lambda profile: RoutingProvider(
        {"KPTypeClassification": [json.dumps(classify_payload, ensure_ascii=False)]},
        profile.model_copy(update={"model": "fake"}),
    ))
    cls_resp = _post(client, url, mode="types", classify_only="1")
    assert cls_resp.status_code == 303
    cls_job_id = last_job_id(client)
    cls_status = client.get(f"/api/jobs/{cls_job_id}").json()
    assert cls_status["state"] == "done" and cls_status["url"] == f"/courses/{m1_env.course_id}/review?mode=types"
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        mem = CourseMemory(library)
        assert JobStore(library).get(cls_job_id).params == {"all": False, "mode": "types", "classify_only": True}
        assert mem.type_map(m1_env.course_id) is not None
        assert mem.type_reviews(m1_env.course_id) == {}
        mem.save_type_review(m1_env.course_id, "简答题", "short", "keep-short-fp",
                             StoredTypeGroup(strategy_md="保留简答", entries=[]).model_dump_json(), make_profile())

    # 2) 单题型生成（question_type=名词解释）：只生成名词解释，保留简答题不动，回跳带 ?mode=types&type=名词解释
    type_payload = {"strategy_md": "名解答题策略", "entries": [
        {"kp": "K1", "answer_md": "名解答案", "emphasis": [], "examples": []},
    ]}
    monkeypatch.setattr(review_module, "create_provider", lambda profile: RoutingProvider(
        {"TypeReviewGroup": [json.dumps(type_payload, ensure_ascii=False)]},
        profile.model_copy(update={"model": "fake"}),
    ))
    type_resp = _post(client, url, mode="types", question_type="名词解释")
    assert type_resp.status_code == 303
    assert type_resp.headers["location"].endswith(f"/review?mode=types&type={quote('名词解释')}")
    type_job_id = last_job_id(client)
    type_status = client.get(f"/api/jobs/{type_job_id}").json()
    assert type_status["state"] == "done"
    assert type_status["url"] == f"/courses/{m1_env.course_id}/review?mode=types&type={quote('名词解释')}"
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        stored_types = CourseMemory(library).type_reviews(m1_env.course_id)
        assert set(stored_types) == {"名词解释", "简答题"}
        assert stored_types["简答题"].fingerprint == "keep-short-fp"

    # 3) 模式一单章生成与单章重写（all=1）：只更新指定章节，另一章指纹和内容完全不动，回跳带 #ch-2
    ch1_payload = {"overview_md": "第一章概览", "entries": [
        {"kp": "K1", "summary_md": "第一章原内容", "sources": [], "emphasis": [], "examples": []},
    ]}
    ch2_payload_v1 = {"overview_md": "第二章概览v1", "entries": [
        {"kp": "K2", "summary_md": "第二章v1", "sources": [], "emphasis": [], "examples": []},
    ]}
    ch2_payload_v2 = {"overview_md": "第二章概览v2", "entries": [
        {"kp": "K2", "summary_md": "第二章重写后v2", "sources": [], "emphasis": [], "examples": []},
    ]}
    chapter_provider = RoutingProvider(
        {"ReviewChapter": [
            json.dumps(ch1_payload, ensure_ascii=False),
            json.dumps(ch2_payload_v1, ensure_ascii=False),
            json.dumps(ch2_payload_v2, ensure_ascii=False),
        ]},
        make_profile(),
    )
    monkeypatch.setattr(review_module, "create_provider", lambda _profile: chapter_provider)
    assert _post(client, url, chapter="药理学总论").status_code == 303
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        reviews_1 = CourseMemory(library).reviews(m1_env.course_id)
        assert set(reviews_1) == {"药理学总论"}
        ch1_fp, ch1_json = reviews_1["药理学总论"].fingerprint, reviews_1["药理学总论"].result_json

    ch2_resp = _post(client, url, chapter="解热镇痛药")
    assert ch2_resp.headers["location"] == f"/courses/{m1_env.course_id}/review?mode=points"
    ch2_job_id = last_job_id(client)
    ch2_status = client.get(f"/api/jobs/{ch2_job_id}").json()
    assert ch2_status["state"] == "done" and ch2_status["url"] == f"/courses/{m1_env.course_id}/review#ch-2"

    # 第二章已是 ready，点「重写本章」（chapter=解热镇痛药 & all=1）：只重做第二章，第一章完全不变
    rewrite_resp = _post(client, url, chapter="解热镇痛药", all="1")
    assert rewrite_resp.status_code == 303
    rewrite_job_id = last_job_id(client)
    rewrite_status = client.get(f"/api/jobs/{rewrite_job_id}").json()
    assert rewrite_status["state"] == "done" and rewrite_status["url"] == f"/courses/{m1_env.course_id}/review#ch-2"
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        reviews_final = CourseMemory(library).reviews(m1_env.course_id)
        assert reviews_final["药理学总论"].fingerprint == ch1_fp
        assert reviews_final["药理学总论"].result_json == ch1_json
        assert "第二章重写后v2" in reviews_final["解热镇痛药"].result_json

    # 4) [6b] 已是最新且无资料重映射时，再提交普通生成不触发耗时的全课导出
    from lecture_analyzer import books as books_module
    exported: list[str] = []
    monkeypatch.setattr(books_module, "export_course", lambda *a, **kw: exported.append("called"))
    noop_m1 = _post(client, url, chapter="药理学总论")
    assert noop_m1.status_code == 303 and client.get(f"/api/jobs/{last_job_id(client)}").json()["state"] == "done"
    noop_m2 = _post(client, url, mode="types", question_type="名词解释")
    assert noop_m2.status_code == 303 and client.get(f"/api/jobs/{last_job_id(client)}").json()["state"] == "done"
    assert exported == []


