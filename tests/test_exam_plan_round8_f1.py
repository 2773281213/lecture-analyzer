"""修复轮 8 F1：提交的章节清单必须覆盖当前每一章（不再区分有没有旧绑定）。"""

from __future__ import annotations

import re

from fastapi.testclient import TestClient

from lecture_analyzer.config import AppConfig, PathsConfig
from lecture_analyzer.exam_plans import ExamPlan, ExamPlanStore, PlanChapterWeight, PlanScope
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.web import create_app

from .test_exam_plan import _PlanFormParser
from .test_review_types import _chapter_course, _confirm
from .test_web import BASE, _post


def test_f1_first_binding_stale_form_missing_chapter_rejected(tmp_path):
    """首次绑定无旧绑定：提交漏掉当前存在的章节也必须 400，不再静默划入 rest。"""
    chapters = [f"第{i}章" for i in range(1, 7)]
    names = [f"知识点{i}" for i in range(1, 7)]
    library, course, memory, _ = _chapter_course(tmp_path, [
        (key, name, chapter, ["简答题"]) for key, (name, chapter) in enumerate(zip(names, chapters), 1)
    ])
    plan = ExamPlan(exam_form="闭卷", question_types=[], chapter_weights=[
        PlanChapterWeight(label="前六章", chapter_range="1-6", chapters=[], percent=50),
        PlanChapterWeight(label="其余章节", chapter_range="rest", percent=50),
    ])
    course = _confirm(library, course, plan)
    cfg = AppConfig(root=tmp_path, paths=PathsConfig(data_dir=tmp_path))
    client = TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)
    url = f"/courses/{course.id}/exam-plan/save"

    def snapshot():
        return dict(library.conn.execute("SELECT * FROM exam_plan WHERE course_id=?", (course.id,)).fetchone())

    fields = _PlanFormParser().parse(client.get(f"/courses/{course.id}").text)
    assert fields["ch_name"] == chapters
    # 提交漏掉第 6 章的旧页（只带前 5 章行）
    stale = {key: list(values) for key, values in fields.items()}
    stale["ch_name"] = chapters[:5]
    stale["ch_group"] = fields["ch_group"][:5]
    for action in ("save", "confirm"):
        before = snapshot()
        response = _post(client, url, action=action, **stale)
        assert response.status_code == 400, response.text
        assert "课程章节已更新，请刷新页面后重新核对分组" in response.text
        assert snapshot() == before
    # 完整 6 章表单确认成功，首组绑定 6 章
    response = _post(client, url, action="confirm", **fields)
    assert response.status_code == 303, response.text
    saved = ExamPlanStore(library).get(library.course_by_id(course.id)).plan
    assert saved.chapter_weights[0].chapters == chapters
    library.close()


def test_f1_fill_rules_page_warns_and_disables_during_rebuild(tmp_path):
    """S1 首次绑定时机 1：重建中打开 ?fill_rules=1，也要显示警告并禁用两个保存按钮。"""
    chapters = [f"第{i}章" for i in range(1, 7)]
    names = [f"知识点{i}" for i in range(1, 7)]
    library, course, memory, _ = _chapter_course(tmp_path, [
        (key, name, chapter, ["简答题"]) for key, (name, chapter) in enumerate(zip(names, chapters), 1)
    ])
    plan = ExamPlan(exam_form="闭卷", scope=[
        PlanScope(kind="focus", text="分值分布前六章出50%后面50%"),
        PlanScope(kind="focus", text="同个知识点只可能出一种题目"),
    ])
    course = _confirm(library, course, plan)
    cfg = AppConfig(root=tmp_path, paths=PathsConfig(data_dir=tmp_path))
    client = TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)
    job = JobStore(library).add(course, "rebuild", {"from_seq": None})
    page = client.get(f"/courses/{course.id}?fill_rules=1").text
    assert "课程记忆正在重建或尚未整合完，完成后再核对章节分组" in page
    assert re.search(r'name="action" value="confirm"[^>]*disabled', page)
    assert re.search(r'name="action" value="save"[^>]*disabled', page)
    JobStore(library).cancel(job.id)
    library.close()
