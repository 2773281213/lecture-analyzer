"""网页里的管理操作：新建和修改课程、删除课程、添加讲、课件关卡、管理一讲、导入和删除资料、任务页。"""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lecture_analyzer.books import export_course
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.jobs import JobStore, organizing
from lecture_analyzer.library import Library, LibraryError
from lecture_analyzer.locks import lecture_lock, material_lock
from lecture_analyzer.materials import MaterialStore
from lecture_analyzer.pipeline.organize import rename_course
from lecture_analyzer.web import create_app, views

from .test_locks import held_elsewhere
from .test_materials import _pdf
from .test_pipeline_run import _run
from .test_web import BASE, _post
from .test_web_analysis import _client


class RecordingRunner:
    """只记下提交的任务，不执行（检查提交了哪些任务、顺序对不对）。"""

    def __init__(self) -> None:
        self.submitted: list[int] = []

    def start(self) -> None:
        pass

    def submit(self, job_id: int) -> None:
        self.submitted.append(job_id)

    def cancel(self, job_id: int) -> bool:
        return False

    def shutdown(self) -> None:
        pass


def _recording_client(env) -> TestClient:
    app = create_app(env.cfg)
    app.state.jobs = RecordingRunner()
    return TestClient(app, base_url=BASE, follow_redirects=False)


def _db(env) -> Path:
    return env.cfg.data_dir / "lecture.db"


def _jobs(env) -> list:
    with Library(_db(env)) as library:
        return list(reversed(JobStore(library).latest()))


def test_create_edit_and_delete_course(m1_env):
    client = _client(m1_env)
    form = client.get("/courses/new").text
    assert "新开一门课" in form and 'name="teaching" value="ko"' in form and 'name="teaching" value="en"' in form
    assert "一律用中文" in form and 'name="note_language"' not in form  # 笔记语言固定中文，不再是选项
    created = _post(client, "/courses", name="病毒学", subject="病毒学", teaching=["ko"], interpreted_to="zh",
                    asr="", slides="none", instructions="老师常考名词解释")
    assert created.status_code == 303
    page = client.get(created.headers["location"]).text
    assert "还没有录音" in page and "加录音" in page  # 课程页不再复述设置，设置页回显填的内容
    settings = client.get(created.headers["location"].split("#")[0] + "/settings").text
    assert 'name="teaching" value="ko" checked' in settings and '<option value="zh" selected>翻译成中文</option>' in settings
    assert "老师常考名词解释" in settings
    mixed = _post(client, "/courses", name="生物学", teaching=["ko", "en"], teaching_other="fr", asr="")
    settings = client.get(mixed.headers["location"].split("#")[0] + "/settings").text
    assert mixed.status_code == 303 and 'value="ko" checked' in settings and 'value="en" checked' in settings
    assert 'name="teaching_other" maxlength="60" value="fr"' in settings
    bad = _post(client, "/courses", name="微生物", teaching_other="韩语", asr="")
    assert bad.status_code == 400 and "语言代码格式不对" in bad.text
    none = _post(client, "/courses", name="微生物", asr="")
    assert none.status_code == 400 and "至少要有一种授课语言" in none.text
    duplicate = _post(client, "/courses", name="病毒学", teaching=["zh"], asr="")
    assert duplicate.status_code == 400 and "已存在" in duplicate.text
    assert _post(client, "/courses", name="生理学", teaching=["zh"], asr="qwen9").status_code == 400
    english = _post(client, "/courses", name="英语课", teaching=["en"], asr="funasr:paraformer")
    assert english.status_code == 400 and "本地 Paraformer 不支持英语" in english.text

    _run(m1_env)  # 药理学第 3 讲已处理：改学科后要从「整理笔记」起重做
    course_id = m1_env.course_id
    saved = _post(client, f"/courses/{course_id}/settings", subject="临床药理学", teaching=["zh"], interpreted_to="",
                  asr="", instructions="")
    assert saved.headers["location"] == f"/courses/{course_id}/settings?saved=extract"
    settings_page = client.get(saved.headers["location"]).text
    assert "整理过的想用上，要重做一遍" in settings_page and 'name="force" value="extract"' in settings_page
    assert 'name="teaching" value="zh" checked' in settings_page
    same = _post(client, f"/courses/{course_id}/settings", subject="临床药理学", teaching=["zh"], interpreted_to="",
                 asr="", instructions="")
    assert same.headers["location"].endswith("saved=none")

    wrong = _post(client, f"/courses/{course_id}/delete", confirm="药理")
    assert wrong.status_code == 400 and "完整的课名" in wrong.text
    deleted = _post(client, f"/courses/{course_id}/delete", confirm="药理学")
    assert deleted.status_code == 303 and deleted.headers["location"] == "/"
    shelf = client.get("/").text
    assert "删掉了「药理学」" in shelf and "/courses/{}".format(course_id) not in shelf
    assert m1_env.media.is_file()  # 原始音视频不动


def test_rename_course_moves_its_exported_folder(m1_env):
    """改课名：导出的文件夹一起改名；和别的课重名、名字里只差大小写时不会弄丢东西。"""
    client, course_id = _client(m1_env), m1_env.course_id
    _run(m1_env)
    books = m1_env.cfg.data_dir / "books"
    assert (books / "药理学").is_dir()

    def rename(name: str):
        return _post(client, f"/courses/{course_id}/settings", name=name, subject="药理学", teaching=["zh"], interpreted_to="",
                     asr="", instructions="")

    assert rename("临床药理学").status_code == 303
    assert not (books / "药理学").exists() and list((books / "临床药理学").rglob("*.md"))
    assert "临床药理学" in client.get("/").text and client.get(f"/courses/{course_id}").status_code == 200
    _post(client, "/courses", name="病毒学", teaching=["zh"], asr="")
    clash = rename("病毒学")
    assert clash.status_code == 400 and "已存在" in clash.text
    assert (books / "临床药理学").is_dir()  # 没改成，文件夹也搬回来
    assert rename("").status_code == 303 and "临床药理学" in client.get("/").text  # 没填名字的不改


def test_name_waits_while_recordings_are_being_organized(m1_env):
    """正在整理录音时课名先不让改，写明为什么；别的设置照样能存。排着队的、停下的不挡。"""
    client, course_id = _client(m1_env), m1_env.course_id
    url = f"/courses/{course_id}/settings"
    with Library(_db(m1_env)) as library:
        store, course = JobStore(library), library.course_by_id(course_id)
        job = store.add(course, "run", {}).id
        assert not organizing(library, course) and "做完就能改" not in client.get(url).text
        store.start(job)
        page = client.get(url).text
        name = re.search(r'<input name="name"[^>]*>', page)[0]
        assert " disabled" in name and "正在整理录音，做完就能改。" in page
        # 打开设置以后才开始整理的：课名不改，刚写的要求照样存上
        fields = {"subject": "药理学", "teaching": ["zh"], "interpreted_to": "", "asr": ""}
        assert _post(client, url, name="临床药理学", instructions="多写例子", **fields).status_code == 303
        now = library.course_by_id(course_id)
        assert (now.name, now.instructions) == ("药理学", "多写例子") and "课名没有改" in client.get(url).text
        with pytest.raises(LibraryError, match="做完就能改"):
            rename_course(library, m1_env.cfg.data_dir, now, "临床药理学")
        store.finish(job, {})
        assert client.get("/api/jobs").json()["jobs"][0]["course"] == course_id  # 页面脚本靠它知道是哪门课做完了
    assert _post(client, url, name="临床药理学", instructions="", **fields).status_code == 303
    assert "临床药理学" in client.get("/").text


def test_export_uses_the_name_the_course_has_now(m1_env):
    """任务拿着的是开始那一刻的课名：中途改过名，也只导出到新名字的文件夹，不会又多出一个旧的。"""
    _run(m1_env)
    books = m1_env.cfg.data_dir / "books"
    with Library(_db(m1_env)) as library:
        before = library.course_by_id(m1_env.course_id)
        rename_course(library, m1_env.cfg.data_dir, before, "临床药理学")
        folders = export_course(library, m1_env.cfg.data_dir, before)
        assert not (books / "药理学").exists() and all(books / "临床药理学" in folder.parents for folder in folders.values())
        assert rename_course(library, m1_env.cfg.data_dir, library.course_by_id(before.id), "药理学").name == "药理学"  # 还改得回去


def test_add_recording_to_a_new_course(m1_env, tmp_path):
    """加录音时新开一门课：录音找不到时不留下一门空的课；几个文件先核对分讲。"""
    client = _client(m1_env)
    lost = _post(client, "/add", course="new", name="细胞生物学", teaching=["ko"], paths=str(tmp_path / "没有.m4a"), seq="1")
    assert lost.status_code == 400 and "细胞生物学" not in client.get("/").text
    nameless = _post(client, "/add", course="new", name="", paths=str(m1_env.media), seq="1")
    assert nameless.status_code == 400 and "先写上课名" in nameless.text
    added = _post(client, "/add", course="new", name="细胞生物学", teaching=["ko"], interpreted_to="zh", paths=str(m1_env.media), seq="1")
    with Library(_db(m1_env)) as library:
        course = library.course("细胞生物学")
        assert course.settings.languages == ["ko"] and course.settings.interpreted_to == "zh" and course.settings.subject == "细胞生物学"
        assert [lecture.seq for lecture in library.lectures(course)] == [1]
    assert added.headers["location"] == f"/courses/{course.id}#chapters"
    two = [tmp_path / "第1讲.m4a", tmp_path / "第2讲.m4a"]
    for path in two:
        path.write_bytes(b"fake")
    preview = _post(client, "/add", course="new", name="遗传学", teaching=["zh"], paths="\n".join(map(str, two)), split="1", run="1")
    assert preview.status_code == 200 and "看看分得对不对" in preview.text and "加进去 2 讲" in preview.text


def test_add_lecture_and_slides_gate(m1_env, tmp_path):
    with Library(_db(m1_env)) as library:
        library.update_course(m1_env.course_id, slides="unset")
    media = [tmp_path / "第4讲-1.mp4", tmp_path / "第4讲-2.mp4"]
    for path in media:
        path.write_bytes(b"fake")
    client = _recording_client(m1_env)
    form = {"paths": f'"{media[0]}"\n{media[1]}\n', "seq": "", "kind": "review", "title": "", "date": "2026-10-16",
            "run": "1"}
    added = _post(client, f"/courses/{m1_env.course_id}/lectures", **form)
    location = added.headers["location"]
    assert location.startswith(f"/courses/{m1_env.course_id}?")  # 从哪一页交的就回哪一页
    assert added.status_code == 303 and "?gate=1&lecture=" in location  # 还没选择是否提供课件：先弹出选择框
    with Library(_db(m1_env)) as library:
        lecture = library.lecture(library.course_by_id(m1_env.course_id), 4)  # 不填讲次时接在最后
    assert [Path(p.media_path) for p in lecture.parts] == media and lecture.kind == "review"
    gate_page = client.get(location).text
    assert 'id="slides-ask" data-open' in gate_page and f'name="lecture" value="{lecture.id}"' in gate_page
    assert _jobs(m1_env) == []  # 选择之前不提交任务

    chosen = _post(client, f"/courses/{m1_env.course_id}/slides", then_run="1", lecture=str(lecture.id), force="")
    jobs = _jobs(m1_env)
    assert chosen.headers["location"] == f"/courses/{m1_env.course_id}#chapters"  # 回到讲次，不跳去任务页
    assert jobs[0].kind == "run" and jobs[0].params == {"lectures": [lecture.id], "force": []}
    with Library(_db(m1_env)) as library:
        assert library.course_by_id(m1_env.course_id).slides == "none"

    relative = _post(client, f"/courses/{m1_env.course_id}/lectures", paths="第5讲.mp4", seq="5")
    assert relative.status_code == 400 and "完整路径" in relative.text
    missing = _post(client, f"/courses/{m1_env.course_id}/lectures", paths=str(tmp_path / "没有.mp4"), seq="5")
    assert missing.status_code == 400 and "找不到" in missing.text
    taken = _post(client, f"/courses/{m1_env.course_id}/lectures", paths=str(media[0]), seq="4")
    assert taken.status_code == 400 and "已有第 4 讲" in taken.text


def test_import_slides_from_gate_then_run(m1_env, tmp_path):
    with Library(_db(m1_env)) as library:
        library.update_course(m1_env.course_id, slides="unset")
    pdf = _pdf(tmp_path / "第三章.pdf", 2)
    client = _recording_client(m1_env)
    response = _post(client, f"/courses/{m1_env.course_id}/materials", paths=str(pdf), kind="slides", process="1",
                     then_run="1", lecture=str(m1_env.lecture_id), force="extract")
    assert response.headers["location"] == f"/courses/{m1_env.course_id}#chapters"
    imported, run = _jobs(m1_env)
    assert imported.kind == "import_material" and imported.params["paths"] == [str(pdf.resolve())]
    assert run.kind == "run" and run.params == {"lectures": [m1_env.lecture_id], "force": ["extract"]}
    assert client.app.state.jobs.submitted == [imported.id, run.id]  # 同一条队列，先导入再处理
    jobs_page = client.get("/jobs").text
    assert "导入课件" in jobs_page and "从「写笔记」起重做第 3 讲" in jobs_page and "不做了" in jobs_page
    assert _post(client, f"/courses/{m1_env.course_id}/materials", paths=str(pdf), kind="unknown").status_code == 400


def test_run_buttons_and_lecture_management(m1_env, tmp_path):
    client = _client(m1_env)
    lecture_id = m1_env.lecture_id
    started = _post(client, f"/lectures/{lecture_id}/run", force="")
    assert started.status_code == 303
    job = _jobs(m1_env)[-1]
    assert job.state == "done" and job.result["url"] == f"/lectures/{lecture_id}"
    page = client.get(f"/lectures/{lecture_id}").text
    assert "就这一讲问一个问题" in page and "管理这一讲" in page and 'value="validate"' in page
    bad_step = _post(client, f"/lectures/{lecture_id}/run", force="everything")
    assert bad_step.status_code == 400 and "未知的步骤" in bad_step.text
    # 课程页也能从某一步起重做全部讲（M4 修订：病毒学 4 讲按新规则从「整理笔记」起重做）
    settings_page = client.get(f"/courses/{m1_env.course_id}/settings").text
    redo_all = settings_page.split('id="redo-all"', 1)[1].split("</form>", 1)[0]
    assert "重做全部 1 讲" in redo_all and 'name="force"' in redo_all and "会换掉现在的笔记" in redo_all.split('data-ask="', 1)[1]
    redo = _post(client, f"/courses/{m1_env.course_id}/run", force="extract")
    assert redo.status_code == 303 and redo.headers["location"] == f"/courses/{m1_env.course_id}#chapters"
    job = _jobs(m1_env)[-1]
    assert job.params == {"lectures": [], "force": ["extract"]} and job.state == "done"
    assert job.result["summary"] == "处理了 1 讲"  # 已处理过的讲也重做了

    edited = _post(client, f"/lectures/{lecture_id}/edit", title="量效关系（修订）", kind="normal", date="2026-10-01")
    assert edited.status_code == 303
    bad_date = _post(client, f"/lectures/{lecture_id}/edit", title="x", kind="normal", date="10/01")
    assert bad_date.status_code == 400
    extra = tmp_path / "补录.wav"
    extra.write_bytes(b"fake")
    _post(client, f"/lectures/{lecture_id}/parts", paths=str(extra))
    with Library(_db(m1_env)) as library:
        lecture = library.lecture_by_id(lecture_id)
        assert lecture.title == "量效关系（修订）" and lecture.date == "2026-10-01" and len(lecture.parts) == 2
        assert lecture.step_state("media") == ""  # 追加一节后要重新抽取音频
        store = MaterialStore(library)
        material = store.add(library.course_by_id(m1_env.course_id), "slides", "第二章", "第二章.pdf")
        store.set_file(material.id, f"materials/{material.id}/x.pdf", 10)
    pinned = _post(client, f"/lectures/{lecture_id}/pages", material=str(material.id), pages="3-5")
    assert pinned.status_code == 303 and "已改用你指定的课件页" in client.get(f"/lectures/{lecture_id}").text
    with Library(_db(m1_env)) as library:
        assert [p.ref.page_no for p in MaterialStore(library).lecture_pages(lecture_id)] == [3, 4, 5]
    out_of_range = _post(client, f"/lectures/{lecture_id}/pages", material=str(material.id), pages="9-12")
    assert out_of_range.status_code == 400 and "超出范围" in out_of_range.text
    _post(client, f"/lectures/{lecture_id}/pages", mode="auto")
    with Library(_db(m1_env)) as library:
        assert MaterialStore(library).lecture_pages(lecture_id) == []

    not_confirmed = _post(client, f"/lectures/{lecture_id}/delete")
    assert not_confirmed.status_code == 400
    deleted = _post(client, f"/lectures/{lecture_id}/delete", confirm="1")
    assert deleted.headers["location"] == f"/courses/{m1_env.course_id}"
    assert "删掉了第 3 讲" in client.get(deleted.headers["location"]).text
    assert client.get(f"/lectures/{lecture_id}").status_code == 404


def test_manage_lecture_while_jobs_run(m1_env, tmp_path):
    """别的讲在后台处理时，这一讲照常能追加节、删除；这一讲自己正在处理时页面说明原因，提交也被拒绝。"""
    client = _client(m1_env)
    lecture_id = m1_env.lecture_id
    extra = tmp_path / "补录.wav"
    extra.write_bytes(b"fake")
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        fourth = library.add_lecture(course, 4, [m1_env.media])
        store = JobStore(library)
        other = store.add(course, "run", {"lectures": [fourth.id], "force": []})
        store.start(other.id)  # 第 4 讲正在整理
        only = store.add(course, "run", {"lectures": [lecture_id], "force": []})
    with held_elsewhere(lecture_lock(m1_env.cfg.data_dir, fourth.id)):
        page = client.get(f"/lectures/{lecture_id}").text
        assert "这一讲正在处理" not in page and '<button class="btn danger">删掉第 3 讲' in page
        assert _post(client, f"/lectures/{lecture_id}/parts", paths=str(extra)).status_code == 303
        busy = client.get(f"/lectures/{fourth.id}").text
        assert "这一讲正在整理，做完" in busy and '<button class="btn danger" disabled>删掉第 4 讲' in busy
        refused = _post(client, f"/lectures/{fourth.id}/parts", paths=str(extra))
        assert refused.status_code == 400 and "第 4 讲正在整理" in refused.text
        refused = _post(client, f"/lectures/{fourth.id}/delete", confirm="1")
        assert refused.status_code == 400 and "第 4 讲正在整理" in refused.text
        deleted = _post(client, f"/lectures/{lecture_id}/delete", confirm="1")
        assert deleted.status_code == 303
        flashed = client.get(deleted.headers["location"]).text
        assert "删掉了第 3 讲" in flashed and "只整理这一讲的 1 件事也不做了" in flashed
    with Library(_db(m1_env)) as library:
        assert JobStore(library).get(other.id).state == "running" and len(library.lecture_by_id(fourth.id).parts) == 1


def test_delete_material_while_other_jobs_run(m1_env, tmp_path):
    """这门课有别的任务没结束时也能删除资料；点名用到这份资料的任务没结束时不行。"""
    client = _client(m1_env)
    pdf = _pdf(tmp_path / "模拟题.pdf", 1)
    imported = _post(client, f"/courses/{m1_env.course_id}/materials", paths=str(pdf), kind="mock_exam", title="期中模拟")
    job = _jobs(m1_env)[-1]
    assert imported.headers["location"] == f"/courses/{m1_env.course_id}#materials" and job.state == "done", job.error
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        material = MaterialStore(library).list(course)[0]
        assert material.title == "期中模拟" and material.step_state("digest") == ""  # 没勾选立即识别
        store = JobStore(library)
        busy = store.add(course, "rebuild", {})  # 与这份资料无关
        store.pause(store.add(course, "run", {"lectures": [m1_env.lecture_id], "force": []}).id)
        report = store.add(course, "report", {"lectures": [], "materials": [material.id], "models": []})
    course_page = client.get(f"/courses/{m1_env.course_id}").text
    assert "认到第 0 页，共 1 页" in course_page and "1 份还没认完字" in course_page
    watched = re.search(r'id="main"[^>]*data-watch="([^"]*)"', course_page).group(1).split()
    assert str(busy.id) in watched and "接着认字" not in course_page  # 有任务在做：等它做完，不再交一个
    detail = client.get(f"/materials/{material.id}").text
    assert f'action="/materials/{material.id}/delete"' not in detail and "「写考前报告」正用着它，做完" in detail
    refused = _post(client, f"/materials/{material.id}/delete")
    assert refused.status_code == 400 and "还有别的事要用（「写考前报告」）" in refused.text
    with Library(_db(m1_env)) as library:
        JobStore(library).cancel(report.id)
    assert f'action="/materials/{material.id}/delete"' in client.get(f"/materials/{material.id}").text
    removed = _post(client, f"/materials/{material.id}/delete")
    assert removed.headers["location"] == f"/courses/{m1_env.course_id}#materials"
    assert "删掉了「期中模拟」" in client.get(removed.headers["location"]).text
    assert pdf.is_file()  # 原文件不受影响
    with Library(_db(m1_env)) as library:
        assert JobStore(library).get(busy.id).state == "queued"  # 别的任务不受影响


def test_delete_several_materials_from_course_page(m1_env):
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        store = MaterialStore(library)
        materials = [store.add(course, "slides", f"第{n}章", f"第{n}章.pdf") for n in (1, 2, 3)]
        foreign = store.add(library.add_course("病毒学", CourseSettings()), "slides", "别的课", "别的课.pdf")
    client = _client(m1_env)
    url = f"/courses/{m1_env.course_id}/materials/delete"
    page = client.get(f"/courses/{m1_env.course_id}").text
    assert f'action="{url}"' in page and "data-check-all" in page
    assert f'name="material" value="{materials[0].id}"' in page
    assert _post(client, url).status_code == 400  # 一个都没勾
    mixed = _post(client, url, material=[str(materials[0].id), str(foreign.id)])
    assert mixed.status_code == 400 and "不属于这门课" in mixed.text
    removed = _post(client, url, material=[str(materials[0].id), str(materials[1].id)])
    assert removed.headers["location"] == f"/courses/{m1_env.course_id}#materials"
    assert "删掉了 2 份" in client.get(removed.headers["location"]).text
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        assert [m.id for m in MaterialStore(library).list(course)] == [materials[2].id]
        JobStore(library).pause(JobStore(library).add(course, "rebuild", {}).id)  # 与资料无关的任务不挡住删除
    assert f'action="{url}"' in client.get(f"/courses/{m1_env.course_id}").text
    with held_elsewhere(material_lock(m1_env.cfg.data_dir, materials[2].id)):  # 后台正在识别这一份
        detail = client.get(f"/materials/{materials[2].id}").text
        assert f'action="/materials/{materials[2].id}/delete"' not in detail and "正在认这份资料" in detail
        refused = _post(client, url, material=[str(materials[2].id)])
        assert refused.status_code == 400 and "正在识别" in refused.text
    assert _post(client, url, material=[str(materials[2].id)]).status_code == 303


def test_same_source_materials_are_marked(m1_env):
    """同一类型、同一来源导入了几份的资料（以前重试导入会重复）：标出来，能一键勾选，留识别完的那份。"""
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        store = MaterialStore(library)
        first = store.add(course, "slides", "第一章", r"D:\课件\第一章.pdf")
        store.set_step(first.id, "pages", "done")
        copy = store.add(course, "slides", "第一章", r"D:\课件\第一章.pdf")
        for step in ("pages", "digest"):
            store.set_step(copy.id, step, "done")
        broken = store.add(course, "slides", "第一章", r"D:\课件\第一章.pdf")  # 导入被中断：没拆完页
        textbook = store.add(course, "textbook", "第一章", r"D:\课件\第一章.pdf")  # 类型不同，不算重复
        assert views.same_source(store.list(course)) == {first.id: copy.id, broken.id: copy.id}
    page = _client(m1_env).get(f"/courses/{m1_env.course_id}").text
    assert page.count("和另一份重复") == 2 and "勾上重复的 2 份" in page
    assert page.count("data-duplicate") == 2 and f'value="{textbook.id}" aria-label' in page


def test_unready_models_are_announced(example_config, monkeypatch):
    """步骤用的模型没填型号或缺少密钥：提交任务的页面先提示（以前要等任务处理到那一步才失败）。"""
    from lecture_analyzer.config import load_config

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")  # claude 就绪；gemini 没填型号
    cfg = load_config(example_config)
    unready = dict(views.unready_models(cfg, views.ready_profiles(cfg)))
    assert "claude" not in unready and unready["gemini"][0] == "识别课件和资料"
    llm_asr = cfg.model_copy(update={"asr": cfg.asr.model_copy(update={"backend": "llm"})})
    assert dict(views.unready_models(llm_asr, ["claude"]))["gemini"][0] == "录音转文字"  # 大模型转写也检查
    page = TestClient(create_app(cfg), base_url=BASE).get("/jobs").text
    assert "有的 AI 用不了" in page and "Gemini（自己的密钥）：还没填型号" in page and 'href="/settings#who"' in page
    monkeypatch.setattr(views, "ready_profiles", lambda cfg: list(cfg.models))
    assert "有的 AI 用不了" not in TestClient(create_app(cfg), base_url=BASE).get("/jobs").text


def test_unready_reason_is_the_real_one(monkeypatch):
    """没找到程序、缺型号、没填密钥、缺地址各说各的：本机工具没有密钥可填，不能叫人去找密钥。"""
    from lecture_analyzer.config import AppConfig
    from lecture_analyzer.web.course_page import unready_todo
    from lecture_analyzer.web.model_select import named_unready

    monkeypatch.delenv("NO_SUCH_KEY", raising=False)
    api = {"adapter": "openai_compat", "model": "m", "api_key_env": "NO_SUCH_KEY", "base_url": "https://example.invalid/v1"}
    cfg = AppConfig(
        models={"nokey": {**api, "name": "nokey"}, "nomodel": {**api, "name": "nomodel", "model": ""},
                "nourl": {**api, "name": "nourl", "base_url": None}},
        harnesses={"tool": {"name": "tool", "harness": "antigravity", "model": "x", "command": "C:/no-such-dir/none.exe"}},
        steps={"extract": "nokey", "match": "nomodel", "review": "nourl", "qa": "harness:tool"})
    found = {item.name: item.reason for item in named_unready(cfg, views.unready_models(cfg, views.ready_profiles(cfg)))}
    assert found["nokey"] == "还没填密钥" and found["nomodel"] == "还没填型号" and found["nourl"] == "还没填地址"
    assert found["Gemini（本机）"].startswith("电脑上没找到 Antigravity")
    tool = [item for item in named_unready(cfg, views.unready_models(cfg, [])) if item.name == "Gemini（本机）"]
    text = unready_todo([], tool).text
    assert "电脑上没找到 Antigravity" in text and "型号" not in text and "密钥" not in text


def test_jobs_page_lists_every_job_and_clears_failed(m1_env):
    client = TestClient(create_app(m1_env.cfg), base_url=BASE, follow_redirects=False)  # 真正的执行器，不启动队列
    with Library(_db(m1_env)) as library:
        store = JobStore(library)
        course = library.course_by_id(m1_env.course_id)
        jobs = [store.add(course, "rebuild", {"from_seq": n}) for n in range(1, 61)]
        for job in jobs[:55]:
            store.fail(job.id, "缺少密钥")
    page = client.get("/jobs").text
    assert f'id="job-{jobs[0].id}"' in page and "删掉这些记录（55）" in page  # 最早的任务也列出来（以前只显示 50 个）
    cleared = _post(client, "/jobs/clear-failed")
    assert cleared.headers["location"] == "/jobs"
    page = client.get("/jobs").text
    assert "删掉了 55 条没做成的记录" in page and "删掉这些记录" not in page
    remaining = {job.id for job in _jobs(m1_env)}
    assert remaining >= {job.id for job in jobs[55:]} and remaining.isdisjoint(job.id for job in jobs[:55])


def test_path_fields_have_unique_ids(m1_env):
    """原生选文件按钮按 id 找要填的框：同一页上的几个路径框 id 不能重复。"""
    import re

    with Library(_db(m1_env)) as library:
        library.update_course(m1_env.course_id, slides="unset")
    client = _client(m1_env)
    for url in (f"/courses/{m1_env.course_id}?gate=1&lecture={m1_env.lecture_id}", f"/lectures/{m1_env.lecture_id}"):
        ids = re.findall(r'<textarea [^>]*id="(field-[^"]+)"', client.get(url).text)
        targets = re.findall(r'data-target="(field-[^"]+)"', client.get(url).text)
        assert ids and len(ids) == len(set(ids)) and set(targets) <= set(ids), (url, ids)
