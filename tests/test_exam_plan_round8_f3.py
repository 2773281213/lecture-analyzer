"""修复轮 8 F3：记忆不完整时删光分组后解除两个保存按钮的禁用。"""

from __future__ import annotations

import re

from fastapi.testclient import TestClient

from lecture_analyzer.config import AppConfig, PathsConfig
from lecture_analyzer.exam_plans import ExamPlan, PlanChapterWeight
from lecture_analyzer.web import create_app

from .conftest import REPO_ROOT
from .test_review_types import _chapter_course, _confirm
from .test_web import BASE


def test_f3_deleting_all_groups_re_enables_save_buttons(tmp_path):
    """记忆不完整时按钮静态禁用，但删光全部分组行后 JS 应恢复可用。"""
    chapters = [f"第{i}章" for i in range(1, 4)]
    names = [f"知识点{i}" for i in range(1, 4)]
    library, course, memory, _ = _chapter_course(tmp_path, [
        (key, name, chapter, ["简答题"]) for key, (name, chapter) in enumerate(zip(names, chapters), 1)
    ])
    lecture = library.lectures(course)[0]
    plan = ExamPlan(exam_form="闭卷", question_types=[], chapter_weights=[
        PlanChapterWeight(label="首组", chapter_range="1-3", chapters=list(chapters), percent=50),
        PlanChapterWeight(label="其余章节", chapter_range="rest", percent=50),
    ])
    course = _confirm(library, course, plan)
    # 让记忆处于不完整（integrate failed），页面按钮被禁用
    library.set_step(lecture.id, "validate", "done")
    library.set_step(lecture.id, "integrate", "failed", "整合失败")
    cfg = AppConfig(root=tmp_path, paths=PathsConfig(data_dir=tmp_path))
    client = TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)
    page = client.get(f"/courses/{course.id}").text
    assert 'data-memory-incomplete="1"' in page
    assert re.search(r'name="action" value="confirm"[^>]*disabled', page)
    assert re.search(r'name="action" value="save"[^>]*disabled', page)
    # 前端脚本：删光非空分组名后恢复按钮；重新有非空组名时再次禁用
    script = (REPO_ROOT / "src/lecture_analyzer/web/static/lesson.js").read_text(encoding="utf-8")
    assert "refreshSaveButtons" in script
    assert 'querySelectorAll(\'input[name="cw_name"]\')' in script
    library.close()
