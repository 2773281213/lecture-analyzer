"""说法：界面上不再出现的旧词、按钮和状态用同一套字、课件页码合并着写。"""

from __future__ import annotations

import re

from lecture_analyzer.job_words import plain
from lecture_analyzer.jobs import STATE_LABELS
from lecture_analyzer.render import pages_label
from lecture_analyzer.web.jobs_page import _STATES

from .conftest import REPO_ROOT

WEB = REPO_ROOT / "src" / "lecture_analyzer" / "web"


def _shown(name):
    return re.sub(r"\{#.*?#\}", "", (WEB / "templates" / name).read_text(encoding="utf-8"), flags=re.S)


def test_state_and_button_use_the_same_words():
    """按钮叫「停一下」「不做了」「再试一次」，处理记录里就写「停下了」「不做了」「没做成」；脚本更新进度时也一样。"""
    assert STATE_LABELS == {"queued": "排着队", "running": "正在做", "paused": "停下了", "done": "做完了",
                            "failed": "没做成", "cancelled": "不做了"}
    assert {**_STATES, "done": STATE_LABELS["done"]} == STATE_LABELS
    script = (WEB / "static" / "jobs.js").read_text(encoding="utf-8")
    assert 'queued: "排着队", running: "正在做"' in script
    assert "取消了" not in _shown("jobs.html") + _shown("qa.html") and '"不做了"' in _shown("_job.html")
    assert plain("核对有 2 处没有通过，没有入库") == "核对有 2 处没有通过，没有存进书架"  # 以前写进记录里的，显示时换


def test_pages_say_what_a_student_understands():
    """首次打开、设置、问问题这些页上，配置文件名、token 数、内部叫法都不露面。"""
    assert "config.toml" not in re.sub(r"<script.*?</script>", "", _shown("setup.html"), flags=re.S)
    assert "单位是 token" not in _shown("settings.html") + _shown("course_form.html") and "SECURITY.md" not in _shown("settings.html")
    assert "last_context_tokens" not in _shown("qa.html") and "看做过的事" not in _shown("settings.html")
    assert "}}课件</a>" in _shown("material.html") and "总复习" not in _shown("_review_handout.html")


def test_lecture_word_merges_slide_pages():
    """一个考点对应十页课件：课件名写一遍，连着的页合成一段，标题不再撑成五行。"""
    labels = [f"植物生理 第10章 第 {page} 页" for page in range(57, 67)] + ["讲义 第 3 页"]
    assert pages_label(range(1, 11), labels) == "植物生理 第10章，第 57–66 页"
    assert pages_label([1], labels) == "植物生理 第10章，第 57 页"
    assert pages_label([1, 2, 4, 6, 7, 11], labels) == "植物生理 第10章，第 57–58、60、62–63 页；讲义，第 3 页"
    assert pages_label([1, 99], labels) == "植物生理 第10章，第 57 页；P99" and pages_label([]) == "无"
