"""课程页的六种状态（各只给一个按钮）、旧了的提示、提交后回原页、继续时只做剩下的讲，以及去掉旧书库里写死的说法。"""

from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient

from lecture_analyzer.exam_plans import ExamPlan, ExamPlanStore, PlanQuestionType
from lecture_analyzer.job_runner import JobRunner
from lecture_analyzer.job_words import outcome, plain, remaining, state_label, stop_reason, unchanged
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.library import LECTURE_STEPS, Library
from lecture_analyzer.materials import MaterialStore
from lecture_analyzer.reports import ReportStore
from lecture_analyzer.web import create_app
from lecture_analyzer.web.offers import Offer

from .test_input_truncation import _notes, _save_incomplete
from .test_web import BASE, _post, _processed_client
from .test_web_manage import RecordingRunner, _db, _jobs

OLD_ADVICE = "已和前 2 讲对上；第 3、4 讲的课程记忆待更新：在课程页点「重建课程记忆」（命令行：`lec rebuild 药理学`）"


def _client(env) -> TestClient:
    """第 3 讲已经处理好；提交的任务只记下来，不真的执行。"""
    client = _processed_client(env)
    client.app.state.jobs = RecordingRunner()
    return client


def _add_lectures(env, *seqs: int) -> list[int]:
    """再加几讲，各步都标成做完（没有听写和笔记，只看状态）。"""
    with Library(_db(env)) as library:
        course = library.course_by_id(env.course_id)
        ids = [library.add_lecture(course, seq, [env.media]).id for seq in seqs]
        for lecture_id in ids:
            for step in LECTURE_STEPS:
                library.set_step(lecture_id, step, "done")
    return ids


def _job(env, kind: str, params: dict, state: str, *, progress: str = "", error: str = "", result: str = "{}",
         created: str = "2030-01-01T00:00:00") -> int:
    """直接写一条任务；提交时间默认晚于各讲做完的时间，要重做的步骤就还没做。"""
    with Library(_db(env)) as library:
        job = JobStore(library).add(library.course_by_id(env.course_id), kind, params)
        library.conn.execute("UPDATE job SET state = ?, progress = ?, error = ?, result = ?, created_at = ? WHERE id = ?",
                             (state, progress, error, result, created, job.id))
        library.conn.commit()
    return job.id


def _page(client: TestClient, env) -> str:
    response = client.get(f"/courses/{env.course_id}")
    assert response.status_code == 200
    return response.text


def _todo(page: str) -> str:
    """上面那条提示的内容；里面最多一个按钮。"""
    text = page[page.index('data-live="todo"'):page.index('data-live="lecs"')]
    assert len(re.findall(r'class="btn (?:go|line)', text)) <= 1
    assert _solid(page) <= 1  # 一页最多一个实心按钮
    return text


def _solid(page: str) -> int:
    """「每节课」这一页上有几个实心按钮。"""
    return page[page.index('id="chapters"'):page.index('id="exam-plan"')].count('class="btn go"')


def _form(todo: str) -> tuple[str, dict[str, list[str]]]:
    """提示条的表单：（提交地址，除了令牌以外的字段）。"""
    fields: dict[str, list[str]] = {}
    for name, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', todo):
        if name != "csrf":
            fields.setdefault(name, []).append(value)
    return re.search(r'<form class="btns" method="post" action="([^"]+)"', todo).group(1), fields


def _row(page: str, lecture_id: int) -> str:
    start = page.index(f'id="lec-{lecture_id}"')
    return page[start:page.index("</li>", start)]


# ---------- 六种状态 ----------


def test_all_good_stays_silent(m1_env):
    page = _page(_client(m1_env), m1_env)
    assert "strip-note" not in _todo(page) and 'class="state' not in _row(page, m1_env.lecture_id)  # 页顶、那一行都不出声
    assert "都整理好了。" in page
    assert f'<a class="btn go" href="/lectures/{m1_env.lecture_id}">从第 3 讲看起</a>' in page and _solid(page) == 1
    settings = _client(m1_env).get(f"/courses/{m1_env.course_id}/settings").text
    assert re.search(r'<button class="do" disabled><span>重新给考点分章</span><small>已经是最新的，不用重新分', settings)


def test_the_solid_button_goes_on_with_the_last_opened_lecture(m1_env):
    """打开过哪一讲就接着看哪一讲；还不能看的讲不会被当成「接着看」。"""
    client = _client(m1_env)
    fourth, = _add_lectures(m1_env, 4)
    with Library(_db(m1_env)) as library:
        fifth = library.add_lecture(library.course_by_id(m1_env.course_id), 5, [m1_env.media]).id
    client.get(f"/lectures/{fourth}")
    page = _page(client, m1_env)
    assert f'<a class="btn go" href="/lectures/{fourth}">接着看第 4 讲</a>' in page and "上次看到这一讲" in _row(page, fourth)
    client.get(f"/lectures/{fifth}")  # 刚加进来，点开什么都没有
    page = _page(client, m1_env)
    assert "从第 3 讲看起" in page and "上次看到这一讲" not in page
    assert "还没整理" in _row(page, fifth) and "开始整理" in _row(page, fifth) and _solid(page) == 1


def test_find_shows_up_when_there_are_many_and_tags_once_there_is_one(m1_env):
    """「找一讲」讲数多了才有；标签贴过一个就能按它看，不然贴了没处用。"""
    client = _client(m1_env)
    assert '<div class="finder"' not in _page(client, m1_env)
    with Library(_db(m1_env)) as library:
        library.add_tag(m1_env.lecture_id, "重点")
    page = _page(client, m1_env)
    assert "data-find-lecture" not in page and "?tag=" in page.split('<nav class="tags"', 1)[1].split("</nav>", 1)[0]
    _add_lectures(m1_env, *range(4, 24))
    page = _page(client, m1_env)
    assert "data-find-lecture" in page and '<nav class="tags"' in page


def test_busy_says_which_lecture_and_that_nobody_has_to_wait(m1_env):
    client = _client(m1_env)
    other, = _add_lectures(m1_env, 4)
    job = _job(m1_env, "run", {"lectures": [m1_env.lecture_id, other], "force": ["extract"]}, "running",
               progress="第 3 讲 · 开始「整理笔记」…")
    page = _page(client, m1_env)
    todo = _todo(page)
    assert "正在写第 3 讲的笔记，不用等它" in todo and "这次共 2 讲，第 1 个" in todo
    assert "<form" not in todo and "btn" not in todo and _solid(page) == 1  # 正在做的不给按钮，照样能接着看
    assert f'"/jobs/{job}/pause"' in client.get("/jobs").text  # 想停下来，到处理记录里
    assert 'data-state="running"' in _row(page, m1_env.lecture_id) and "第 4 步，共 7 步" in _row(page, m1_env.lecture_id)
    assert 'data-state="queued"' in _row(page, other) and "排着队" in _row(page, other)


def test_stopped_says_where_and_why_and_only_does_the_rest(m1_env):
    client = _client(m1_env)
    fourth, fifth = _add_lectures(m1_env, 4, 5)
    job = _job(m1_env, "run", {"lectures": [m1_env.lecture_id, fourth, fifth], "force": []}, "failed",
               error="QuotaExhausted: 额度用尽（23:22 恢复）")
    with Library(_db(m1_env)) as library:
        library.set_step(fourth, "extract", "failed", "QuotaExhausted: 额度用尽（23:22 恢复）")
        library.reset_steps(fifth, ["extract", "validate", "integrate", "book"])
        assert [x.id for x in remaining(library, JobStore(library).get(job))] == [fourth, fifth]
    page = _page(client, m1_env)
    todo = _todo(page)
    assert "停在第 4 讲：额度用完了，23:22 恢复" in todo and "第 3 讲已经做好。做好的部分都留着" in todo
    assert "接着做剩下的 2 讲" in todo and "看详细原因" in todo
    url, fields = _form(todo)
    assert (url, fields) == (f"/courses/{m1_env.course_id}/run", {"force": [""], "lecture": [str(fourth), str(fifth)]})
    assert "停在这里：额度用完了" in _row(page, fourth)
    assert "strip-note stop" in todo and 'class="btn go">接着做剩下的 2 讲' in todo  # 等人动手的，实心按钮让给它
    assert _post(client, url, **fields).headers["location"] == f"/courses/{m1_env.course_id}#chapters"
    assert _jobs(m1_env)[-1].params == {"lectures": [fourth, fifth], "force": []}


def test_paused_offers_resume_and_comes_back(m1_env):
    client = _client(m1_env)
    client.app.state.jobs = JobRunner(m1_env.cfg, _db(m1_env))
    client.app.state.jobs.submit = lambda job_id: None  # 只改状态，不真的执行
    job = _job(m1_env, "run", {"lectures": [m1_env.lecture_id], "force": ["extract"]}, "paused")
    todo = _todo(_page(client, m1_env))
    url, fields = _form(todo)
    assert "停下了：你点了「停一下」" in todo and ">接着做</button>" in todo and url == f"/jobs/{job}/resume"
    assert _post(client, url, **fields).headers["location"] == f"/courses/{m1_env.course_id}#chapters"
    with Library(_db(m1_env)) as library:
        assert JobStore(library).get(job).state == "queued"


def test_incomplete_notes_button_only_sends_incomplete_lectures(m1_env):
    client = _client(m1_env)
    other, = _add_lectures(m1_env, 4)
    _save_incomplete(m1_env, points=[1])
    page = _page(client, m1_env)
    assert "strip-note" not in _todo(page) and "其中 1 讲的笔记缺一段" in page  # 只有一讲：在那一行里说，页顶不重复
    row = _row(page, m1_env.lecture_id)
    assert "缺 " in row and ">补上</button>" in row and 'class="btn line"' in row
    assert "要把这一讲的笔记重写一遍" in row.split("data-confirm=", 1)[1]  # 会换掉现在的笔记，先问一句
    url = re.search(r'<form method="post" action="([^"]+)"', row).group(1)
    fields = {name: [value] for name, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', row) if name != "csrf"}
    assert fields == {"force": ["extract"], "lecture": [str(m1_env.lecture_id)]}
    assert 'data-state="gap"' not in _row(page, other)
    done = _post(client, url, **fields)
    assert done.headers["location"] == f"/courses/{m1_env.course_id}#chapters"
    assert _jobs(m1_env)[-1].params == {"lectures": [m1_env.lecture_id], "force": ["extract"]}


def test_several_incomplete_lectures_can_be_filled_together(m1_env):
    client = _client(m1_env)
    fourth, fifth = _add_lectures(m1_env, 4, 5)
    _save_incomplete(m1_env, points=[1])
    with Library(_db(m1_env)) as library:
        library.replace_segments(fourth, library.segments(m1_env.lecture_id))
        library.save_notes(fourth, _notes([1]), "fake", "fake-model")
    page = _page(client, m1_env)
    todo = _todo(page)
    assert "2 讲的笔记缺一段" in todo and '<button class="btn line">都补上</button>' in todo and "strip-note stop" not in todo
    assert _form(todo)[1] == {"force": ["extract"], "lecture": [str(m1_env.lecture_id), str(fourth)]}  # 第 5 讲没有问题，不带上
    assert "要把这 2 讲的笔记重写一遍" in todo and _solid(page) == 1


def test_waiting_for_exam_plan_is_never_called_done(m1_env):
    client = _client(m1_env)
    job = _job(m1_env, "run", {"lectures": [], "force": []}, "done", progress="完成",
               result='{"awaiting_exam_plan": true, "summary": "找到了考试说明，等你确认"}')
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        ExamPlanStore(library).save_draft(course, ExamPlan(exam_form="闭卷"), "m")
        assert state_label(JobStore(library).get(job)) == "停下等确认"
    page = _page(client, m1_env)
    todo = _todo(page)
    assert "先确认怎么考" in todo and '<a class="btn go" href="#exam-plan">去确认</a>' in todo
    ask = page[page.index('id="exam-plan"'):page.index('id="materials"')]  # 走进去就是一件事：对不对
    assert "老师是这样说的，对吗？" in ask and ask.count('class="btn go"') - ask.count("<dialog") == 1
    assert '<button class="btn go" form="plan-form" name="action" value="confirm">就是这样</button>' in ask
    listed = client.get("/api/jobs").json()["jobs"][0]
    assert listed["state_label"] == "停下等确认" and "先确认怎么考" in listed["outcome"]
    for url in ("/jobs", f"/jobs/{job}"):
        assert "停下等确认" in client.get(url).text, url
    shelf = client.get("/").text  # 等人确认的，首页上占最大的位置，按钮直接去确认
    assert "stand first waits" in shelf and "先确认怎么考" in shelf
    assert f'class="btn go" href="/courses/{m1_env.course_id}#exam-plan">去确认' in shelf


def test_course_without_slides_choice_asks_first(m1_env):
    client = _client(m1_env)
    with Library(_db(m1_env)) as library:
        library.update_course(m1_env.course_id, slides="unset")
    page = _page(client, m1_env)
    assert "这门课有课件吗？" in _todo(page) and 'data-dialog="slides-ask"' in _todo(page)
    assert '<dialog class="card" id="slides-ask"' in page and 'id="slides-ask" data-open' not in page  # 点了才弹


# ---------- 旧了 ----------


def _change_slides(env) -> None:
    """换过课件：资料里有课件，匹配课件那一步被清掉。"""
    with Library(_db(env)) as library:
        course = library.course_by_id(env.course_id)
        library.update_course(course.id, slides="provided")
        MaterialStore(library).add(course, "slides", "新课件", "new.pdf")
        library.reset_steps(env.lecture_id, ["slides"])


def _change_plan(env) -> None:
    with Library(_db(env)) as library:
        store = ExamPlanStore(library)
        plan = ExamPlan(question_types=[PlanQuestionType(name="简答题", key="short", count=4, points_each=10)]).computed()
        store.save_draft(library.course_by_id(env.course_id), plan, "m")
        store.confirm(library.course_by_id(env.course_id))
        library.set_step_extra(env.lecture_id, "extract", plan_fp="旧的")


def test_changed_slides_are_only_offered_under_more(m1_env):
    client = _client(m1_env)
    _change_slides(m1_env)
    page = _page(client, m1_env)
    assert "strip-note" not in _todo(page) and 'class="state' not in _row(page, m1_env.lecture_id)  # 不做也行的，不占页面
    assert "都整理好了。" in page and _solid(page) == 1
    lecture = client.get(f"/lectures/{m1_env.lecture_id}").text
    assert "strip-note" not in lecture.split('id="notice"', 1)[1].split('class="notes"', 1)[0]
    assert "课件换过，这一讲里的页码还是旧课件的" in _offer(lecture)
    assert "课件换过" not in client.get("/").text  # 照样能看，首页不提，只在「更多」里说
    offer = _offer(page)
    assert "第 3 讲可以重写笔记" in offer and "课件换过，这一讲里的页码还是旧课件的" in offer
    assert _offer_form(offer) == (f"/courses/{m1_env.course_id}/run", {"force": ["slides"], "lecture": [str(m1_env.lecture_id)]})


def _offer(page: str) -> str:
    """「更多」最下面可做可不做的那一组。"""
    return page.split('id="flap-more"', 1)[1].split("<div data-offers>", 1)[1].split("</dialog>", 1)[0]


def _offer_form(offer: str) -> tuple[str, dict[str, list[str]]]:
    """第一条里做那件事的表单；做之前都要先问一句。"""
    form = offer.split("<form", 1)[1].split("</form>", 1)[0]
    assert 'data-confirm="重写会换掉现在的笔记' in form
    fields: dict[str, list[str]] = {}
    for name, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form):
        if name != "csrf":
            fields.setdefault(name, []).append(value)
    return re.search(r'action="([^"]+)"', form)[1], fields


def test_changed_plan_is_only_offered_under_more(m1_env):
    client = _client(m1_env)
    _change_plan(m1_env)
    page = _page(client, m1_env)
    assert "strip-note" not in _todo(page) and 'class="state' not in _row(page, m1_env.lecture_id)
    assert "考试分值改过，这一讲还是按旧分值写的" in _offer(client.get(f"/lectures/{m1_env.lecture_id}").text)
    assert "分值改过" not in client.get("/").text  # 照样能看，首页不提，只在「更多」里说
    assert "考试分值改过，这一讲还是按旧分值写的" in _offer(page)
    assert _offer_form(_offer(page)) == (f"/courses/{m1_env.course_id}/exam-plan/renotes", {"lecture": [str(m1_env.lecture_id)]})
    assert "重写会换掉现在的笔记，有时会变少" in _offer(page) and "btn go" not in _offer(page)  # 绝不是实心按钮
    _change_slides(m1_env)  # 两样都旧：先说课件，更新课件时笔记会按新分值一起重写
    page = _page(client, m1_env)
    assert "课件换过" in _offer(page) and "分值改过" not in _offer(page)


def test_rebuild_is_offered_only_when_needed(m1_env):
    client = _client(m1_env)
    url = f"/courses/{m1_env.course_id}/rebuild"
    refused = _post(client, url)
    assert refused.headers["location"] == f"/courses/{m1_env.course_id}#chapters" and _jobs(m1_env) == []
    assert "考点的分章已经是最新的，没有改动" in _page(client, m1_env)
    with Library(_db(m1_env)) as library:
        library.set_step(m1_env.lecture_id, "integrate", "stale", OLD_ADVICE)
    page = _page(client, m1_env)
    assert "可以重新分一次章" in _offer(page) and f'action="{url}"' in _offer(page) and "strip-note" not in _todo(page)
    settings = client.get(f"/courses/{m1_env.course_id}/settings").text
    assert "已经是最新的，不用重新分" not in settings and f'action="{url}"' in settings and "重建课程记忆" not in page + settings
    lecture = client.get(f"/lectures/{m1_env.lecture_id}").text
    assert "可以重新分一次章" in _offer(lecture) and "重建课程记忆" not in lecture and "课程记忆待更新" not in lecture
    back = _post(client, url, back_lecture=str(m1_env.lecture_id))
    assert back.headers["location"] == f"/lectures/{m1_env.lecture_id}" and _jobs(m1_env)[-1].kind == "rebuild"
    assert "可以重新分一次章" not in client.get(f"/lectures/{m1_env.lecture_id}").text  # 已经在排队了，不再说


def test_old_report_says_what_changed(m1_env):
    client = _client(m1_env)
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        table = [{"name": "简答题", "count": 4, "points_each": 10.0, "total_points": 40.0}]
        report = ReportStore(library).add(course, "考前报告", {"lectures": [3]},
                                          {"version": 3, "points": [], "groups": [], "plan_table": table, "models": [],
                                           "scope": {"lectures": [3], "materials": []}, "generated_at": "2026-12-01T00:00:00"}, ["m"])
    _change_plan(m1_env)  # 分值和报告里的一样：不算旧
    assert "重写这份考前报告" not in client.get(f"/reports/{report}").text and "内容旧了" not in _page(client, m1_env)
    with Library(_db(m1_env)) as library:
        library.conn.execute("UPDATE report SET created_at = '2020-01-01T00:00:00', result_json = replace(result_json, '40.0', '20.0')")
        library.conn.commit()
    text = client.get(f"/reports/{report}").text
    assert "重写这份考前报告" in text and "写好以后有 1 讲笔记更新过，题型分值改过。" in text  # 不是要紧事，只在「更多」里说
    page = _page(client, m1_env)
    assert "之后有 1 讲笔记更新过，题型分值改过，内容旧了" in page and "内容旧了，重新写一份" in page


# ---------- 提交后回到原来那一页 ----------


@pytest.mark.parametrize("url, fields, back", [
    ("/courses/{c}/run", {"force": "extract"}, "/courses/{c}#chapters"),
    ("/courses/{c}/rebuild", {"from_seq": "3"}, "/courses/{c}#chapters"),
    ("/courses/{c}/materials/process", {}, "/courses/{c}#materials"),
    ("/courses/{c}/exam-plan/analyze", {"lecture": "{l}"}, "/courses/{c}#exam-plan"),
    ("/courses/{c}/report", {}, "/courses/{c}#report"),
    ("/courses/{c}/review/generate", {"chapter": "药理学总论"}, "/courses/{c}/review?mode=points"),
    ("/courses/{c}/review/generate", {"mode": "types"}, "/courses/{c}/review?mode=types"),
    ("/lectures/{l}/run", {"force": "extract"}, "/lectures/{l}"),
])
def test_submitting_returns_to_the_same_page(m1_env, url, fields, back):
    client = _client(m1_env)

    def fill(text: str) -> str:
        return text.format(c=m1_env.course_id, l=m1_env.lecture_id)

    response = _post(client, fill(url), **{key: fill(value) for key, value in fields.items()})
    assert response.status_code == 303 and response.headers["location"] == fill(back)
    assert len(_jobs(m1_env)) == 1


def test_job_buttons_return_to_the_course_only_when_asked(m1_env):
    client = _client(m1_env)
    client.app.state.jobs = JobRunner(m1_env.cfg, _db(m1_env))
    job = _job(m1_env, "import_material", {}, "failed", error="连接超时")
    client.app.state.jobs.submit = lambda job_id: None
    retried = _post(client, f"/jobs/{job}/retry", back="course")
    assert retried.headers["location"] == f"/courses/{m1_env.course_id}#materials"  # 资料的任务回资料那一页
    assert _post(client, f"/jobs/{job}/cancel").headers["location"] == f"/jobs/{job}"
    assert _post(client, f"/jobs/{job}/cancel", back="//evil").headers["location"] == f"/jobs/{job}"


# ---------- 继续时只做剩下的讲 ----------


def test_resume_redoes_only_unfinished_lectures(m1_env):
    """真的跑一遍、看每一步做没做的在 test_job_continue.py；这里只看哪几讲算没做完。"""
    _client(m1_env)
    fourth, fifth = _add_lectures(m1_env, 4, 5)
    job = _job(m1_env, "run", {"lectures": [m1_env.lecture_id, fourth, fifth], "force": ["extract"]}, "paused")
    runner = JobRunner(m1_env.cfg, _db(m1_env))
    runner.submit = lambda job_id: None
    with Library(_db(m1_env)) as library:
        status = library.lecture_by_id(fourth).status  # 第 4 讲在任务提交以后重写过笔记
        status["extract"]["at"] = "2030-01-01T00:05:00"
        library.conn.execute("UPDATE lecture SET status = ? WHERE id = ?", (json.dumps(status), fourth))
        library.conn.commit()
    assert runner.resume(job)
    with Library(_db(m1_env)) as library:
        resumed = JobStore(library).get(job)
        assert resumed.params == {"lectures": [m1_env.lecture_id, fourth, fifth], "force": ["extract"],
                                  "since": "2030-01-01T00:00:00"}
        assert [x.id for x in remaining(library, resumed)] == [m1_env.lecture_id, fifth]
        library.conn.execute("UPDATE job SET state = 'paused', params = ?, created_at = '2000-01-01T00:00:00' WHERE id = ?",
                             (json.dumps({"lectures": [fourth], "force": ["extract"]}), job))
        library.conn.commit()
        assert remaining(library, JobStore(library).get(job)) == []  # 全都做过了
    assert runner.resume(job) and not runner.resume(job)  # 没暂停的不能继续


# ---------- 旧锚点、旧说法 ----------


def test_old_anchors_have_a_place_to_go(m1_env):
    page = _page(_client(m1_env), m1_env)
    script = page[page.index("var hash = location.hash"):page.index("dataset.panel")]
    for anchor in ("exam-plan", "analysis", "report", "materials", "import-material"):
        assert f'"{anchor}"' in script and f'id="{anchor}"' in page, anchor
    for old, new in (("knowledge", 'url + "/review"'), ("review-modes", 'url + "/review"'),
                     ("add-lecture", f'"/add?course={m1_env.course_id}"'), ("course-costs", 'url + "/settings#costs"')):
        assert f'"{old}": {new}' in script, old  # 搬走了的，直接转过去
    assert 'id="chapters"' in page and 'id="costs"' in _client(m1_env).get(f"/courses/{m1_env.course_id}/settings").text


def test_old_library_advice_is_not_shown(m1_env):
    assert plain(OLD_ADVICE) == "已和前 2 讲对上"
    assert plain("第 2 讲没有更新，仍是原来的笔记；其余 3 讲已处理完成。只想重做这几讲，请在课程页点「接着做」；"
                 "点「重试」会把整门课重做一遍。第 2 讲：漏了") == "第 2 讲没有更新，仍是原来的笔记；其余 3 讲已处理完成。第 2 讲：漏了"
    assert "再做一遍" not in plain("书架程序关闭时还没做完，已暂停：点「继续」会按原来的选项执行（选了「从某一步起重做」或"
                                   "「全部重做」的，做完的讲也会再做一遍；其他任务接着做，已完成的步骤不会重做）")
    assert plain("前面的讲有更新，课程记忆待更新：在课程页点「重建课程记忆」（命令行：`lec rebuild 病毒学`）") == ""
    assert plain("第 3 讲 · 整合课程记忆：第 3 讲…") == "第 3 讲 · 给考点分章：第 3 讲…"
    client = _client(m1_env)
    with Library(_db(m1_env)) as library:
        library.set_step(m1_env.lecture_id, "integrate", "done", OLD_ADVICE)
    job = _job(m1_env, "rebuild", {}, "done", progress="完成", result='{"summary": "课程记忆已是最新，不需要重建"}')
    for url in (f"/lectures/{m1_env.lecture_id}", f"/courses/{m1_env.course_id}", "/jobs", f"/jobs/{job}"):
        text = client.get(url).text
        assert "重建课程记忆" not in text and "不需要重建" not in text, url
    assert "没有改动" in client.get(f"/jobs/{job}").text


def test_unchanged_and_failed_outcomes_are_told_as_they_are(m1_env):
    with Library(_db(m1_env)) as library:
        store = JobStore(library)
        old = store.get(_job(m1_env, "run", {}, "done", result='{"summary": "所有讲都已处理完成"}'))
        failed = store.get(_job(m1_env, "report", {}, "failed", error="ConnectionError: 网络不通"))
        assert unchanged(old) and state_label(old) == "没有改动"
        assert outcome(failed).endswith("停下了：连不上 AI，看看网络。做好的部分都留着")
    assert stop_reason("QuotaExhausted: 额度用尽").short == "额度用完了"
    # 找不到模型程序：说清是哪个工具、去哪儿改；录音课件被移动还是原来的说法
    lost = stop_reason("LLMError: 找不到本机 Antigravity CLI：请先安装并在终端完成登录，或在 config.toml 指定 command").short
    assert "没找到 Antigravity" in lost and "设置 › 管账号和工具" in lost and "移动" not in lost
    assert "没找到 agy_gemini" in stop_reason("LLMError: 本机 Harness 渠道「agy_gemini」指定的本机 CLI 不存在或不可执行：C:/x.exe").short
    assert "没找到 Claude Code" in stop_reason("未找到本机 CLI（Claude Code）").short
    assert stop_reason("FileNotFoundError: D:/录课/1.mp4 不存在").short == "找不到要用的文件，可能被移动过"
    assert stop_reason("").short == "出错了" and stop_reason("ValueError: 坏了").short == "坏了"


def test_tag_filter_keeps_the_prompt_about_the_whole_course(m1_env):
    """按标签筛选只少列几讲，上面那条提示说的仍是整门课。"""
    client = _client(m1_env)
    _add_lectures(m1_env, 4)
    _save_incomplete(m1_env, points=[1])
    with Library(_db(m1_env)) as library:
        other = library.lecture(library.course_by_id(m1_env.course_id), 4)
        library.add_tag(other.id, "重点")
    page = client.get(f"/courses/{m1_env.course_id}?tag=重点").text
    assert page.count('<li id="lec-') == 1 and f'id="lec-{other.id}"' in page
    assert "一共 2 讲" in page and "其中 1 讲的笔记缺一段" in page


def test_more_shows_one_optional_thing_and_folds_the_rest(m1_env, monkeypatch):
    """可做可不做超过一条时只露第一条，其余折成「还有几件」：窗口 860 高时「更多」不用滚。"""
    client = _client(m1_env)
    offers = [Offer(f"第 {n} 件", "不做也行。", "做", "/x", (f"t{n}",)) for n in (1, 2, 3)]
    for count in (0, 1, 3):
        monkeypatch.setattr("lecture_analyzer.web.spine.course_offers", lambda *a, _n=count, **k: offers[:_n])
        box = _offer(_page(client, m1_env))
        assert box.count("data-offer>") == count and ("<h3>可做可不做</h3>" in box) == bool(count)
        assert ("还有 2 件可做可不做</summary>" in box) == ("<details" in box) == (count == 3)
    assert box.index("第 1 件") < box.index("<details") < box.index("第 2 件") < box.index("第 3 件")
