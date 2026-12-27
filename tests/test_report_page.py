"""考前报告、资料、出错页换到新底座以后：功能都还在，旧样式旧脚本不再引用。"""

from __future__ import annotations

from .conftest import REPO_ROOT
from .test_pipeline_run import _run
from .test_ui_v07 import _client, _seed_report

TEMPLATES = REPO_ROOT / "src" / "lecture_analyzer" / "web" / "templates"


def test_no_page_uses_the_old_base():
    assert [path.name for path in TEMPLATES.glob("*.html") if 'extends "base.html"' in path.read_text(encoding="utf-8")] == []


def test_report_keeps_every_control_on_the_new_base(m1_env):
    _run(m1_env)
    page = _client(m1_env).get(f"/reports/{_seed_report(m1_env, brief_md='- 速记')}").text
    assert '<html class="ui"' in page and "/static/report.js" in page
    assert "/static/app.js" not in page and "/static/style.css" not in page
    for control in ("data-recall-toggle", "data-peek", "data-evidence-toggle", 'data-dialog="export"',
                    "data-review-filter", 'data-dialog="report-toc"', '<dialog class="flap" tabindex="-1" id="report-toc"', "删掉这份报告",
                    'class="review-toggle'):
        assert control in page, control
    main = page.split('<main class="page flow"', 1)[1].split("</main>", 1)[0]
    assert "btn go" not in main and "btn main" not in main  # 这一页没有非按不可的事


def test_error_page_offers_a_way_back(m1_env):
    missing = _client(m1_env).get("/courses/999999")
    assert missing.status_code == 404 and '<html class="ui"' in missing.text
    assert "回到刚才那一页" in missing.text and '<a class="btn plain" href="/">回到书架</a>' in missing.text
