"""处理记录：做过什么、结果怎样照实写，没做完的在最上面，能按的按钮一个不少。"""

from __future__ import annotations

import re
from datetime import date, timedelta

import pytest

from fastapi.testclient import TestClient

from lecture_analyzer.job_words import plain
from lecture_analyzer.jobs import Job
from lecture_analyzer.library import Library
from lecture_analyzer.web import create_app, jobs_page

BASE = "http://127.0.0.1"
TODAY = date(2026, 12, 25)


@pytest.fixture
def env(m1_env, monkeypatch):
    monkeypatch.setattr(jobs_page, "today", lambda: TODAY)
    return m1_env


def _put(env, kind="run", state="done", day=TODAY, params="{}", **fields) -> int:
    values = {"progress": "", "result": "{}", "error": "", **fields}
    at = f"{day.isoformat()}T09:05:00"
    with Library(env.cfg.data_dir / "lecture.db") as library:
        cursor = library.conn.execute(
            "INSERT INTO job (course_id, kind, params, state, progress, result, error, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (env.course_id, kind, params, state, values["progress"], values["result"], values["error"], at, at))
        library.conn.commit()
        return cursor.lastrowid


def _page(env, url="/jobs") -> str:
    response = TestClient(create_app(env.cfg), base_url=BASE).get(url)
    assert response.status_code == 200
    return response.text


def _row(page: str, job: int) -> str:
    return next(part for part in page.split("<li class=")[1:] if f'id="job-{job}"' in part).split("</li>", 1)[0]


def test_days_newest_first_and_unfinished_on_top(env):
    old = _put(env, day=TODAY - timedelta(days=400))
    before = _put(env, day=TODAY - timedelta(days=1))
    paused = _put(env, state="paused", day=TODAY - timedelta(days=30), progress="第 1 讲 · 写笔记")
    now = _put(env)
    page = _page(env)
    heads = re.findall(r'<h2 class="sec">([^<]+)</h2>', page.split('id="main"', 1)[1])
    assert heads == ["还没做完", "今天，12 月 25 日", "昨天，12 月 24 日", "2025 年 11 月 20 日"]
    order = [int(found) for found in re.findall(r'<details id="job-(\d+)"', page)]
    assert order == [paused, now, before, old]
    assert '<span class="when">11/25</span>' in _row(page, paused) and '<span class="when">09:05</span>' in _row(page, before)


def test_each_result_is_said_as_it_is(env):
    done = _put(env, result='{"summary": "处理了 2 讲", "url": "/courses/1"}')
    same = _put(env, result='{"summary": "每一讲都已经做好，没有改动", "unchanged": true}')
    failed = _put(env, state="failed", error="QuotaExhausted: 额度已用尽（重置时间 23:22）")
    cancelled = _put(env, state="cancelled")
    wait = _put(env, result='{"summary": "等你确认", "awaiting_exam_plan": true}')
    page = _page(env)
    assert "data-job-state" not in _row(page, done) and "处理了 2 讲" in _row(page, done) and ">看结果</a>" in _row(page, done)
    assert 'data-log-row="none"' in _row(page, same) and ">没有改动</span>" in _row(page, same)
    assert "额度用完了，预计 23:22 恢复" in _row(page, failed) and ">没做成</span>" in _row(page, failed)
    assert "QuotaExhausted" in _row(page, failed)  # 原话在细节里
    assert ">不做了</span>" in _row(page, cancelled) and f'action="/jobs/{cancelled}/retry"' in _row(page, cancelled)
    assert "停下等确认" in _row(page, wait)
    for label, count in (("全部", 5), ("没做成", 2), ("没有改动", 1), ("做完了", 2)):
        assert re.search(rf">{label} {count}</button>", page), label
    assert ">正在做 " not in page and ">停下的 " not in page  # 没有的不列


def test_refused_import_and_notes_are_not_quiet(env):
    refused = _put(env, "handoff_import", params='{"handoff": 1}', result='{"summary": "核对有 3 处没有通过，没有入库"}')
    noted = _put(env, "report", result='{"url": "/reports/1", "warnings": ["有 1 份资料没读到"]}')
    page = _page(env)
    assert ">没通过核对</span>" in _row(page, refused) and "删掉这些记录" not in page  # 没有能删、能重试的
    assert "做完了，有 1 处要留意" in _row(page, noted) and "有 1 份资料没读到" in _row(page, noted)


def test_title_says_which_lectures(env):
    seqs = {7: 3, 9: 1}

    def title(job_kind, **params):
        return jobs_page.job_title(Job(1, 1, job_kind, params, "done", "", {}, "", "", ""), seqs)

    assert title("run", lectures=[7, 9]) == "整理第 1、3 讲" and title("run") == "整理整门课"
    assert title("run", lectures=[7], force=["extract"]) == "从「写笔记」起重做第 3 讲"
    assert title("run", lectures=[7], force=["all"]) == "重做第 3 讲" and title("run", lectures=[5]) == "整理后来删掉的讲"
    assert title("import_material", kind="past_exam") == "导入往年真题"
    assert title("qa", question="第一行\n第二行") == "问：第一行 第二行"


def test_running_row_can_be_paused_and_topbar_points_at_it(env):
    job = _put(env, state="running", progress="第 1 讲 · 写笔记")
    page = _page(env)
    row = _row(page, job)
    assert f'data-job="{job}"' in row and ">停一下</button>" in row and ">不做了</button>" in row
    assert f'id="now" href="/jobs#job-{job}"' in page and "data-reveal" in page


def test_topbar_points_at_the_stopped_one(env):
    job = _put(env, state="paused")
    assert f'href="/jobs#job-{job}"' in _page(env, "/").split('id="now"', 1)[1].split(">", 1)[0]


def test_single_page_keeps_notes_and_result(env):
    job = _put(env, "report", result='{"url": "/reports/1", "warnings": ["有 1 份资料没读到"]}')
    page = _page(env, f"/jobs/{job}")
    assert "有 1 份资料没读到" in page and 'href="/reports/1">看结果</a>' in page and "写考前报告" in page
    assert page.split('id="main"', 1)[1].split('id="flap-looks"', 1)[0].count("btn go") == 1


def test_old_rebuild_words_are_translated():
    assert plain("重放 5 讲、重新整合 6 讲，已重新导出") == "重新分了 6 讲的考点"


def test_no_old_words(env):
    _put(env, state="failed", error="ConfigError: 没有填写型号")
    page = _page(env).split('id="main"', 1)[1]
    for word in ("后台任务", "转写", "失败"):
        assert word not in page, word
