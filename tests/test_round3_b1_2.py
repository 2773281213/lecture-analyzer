"""第三轮第 1 批 B1-2 测试：探活 60s 短超时且无长退避、异步测试连接、无刷新勾选复习与别名取消卡死修复。"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import openai

from lecture_analyzer.knowledge import CourseMemory, ResolvedIntegration, ResolvedKP
from lecture_analyzer.library import Library
from lecture_analyzer.llm import openai_compat, probe
from lecture_analyzer.textnorm import normalize_zh
from lecture_analyzer.web import settings_page, views

from .conftest import make_profile
from .test_pipeline_run import _run
from .test_web import _post
from .test_web_analysis import _client


def test_c2_ping_uses_60s_timeout_and_skips_retry_backoff(monkeypatch):
    """C-2 回归：ping() 应强制使用 60s 短超时并关闭长退避重试，连接错误或 503 时只请求 1 次立即返回。"""
    seen_profiles = []
    calls = []

    class FailingCompletions:
        def __init__(self, exc):
            self.exc = exc

        def create(self, **kwargs):
            calls.append(kwargs)
            raise self.exc

    def run_with(exc):
        seen_profiles.clear()
        calls.clear()

        def fake_create_provider(profile):
            seen_profiles.append(profile)
            client = SimpleNamespace(chat=SimpleNamespace(completions=FailingCompletions(exc)))
            return openai_compat.OpenAICompatProvider(profile, client=client)

        monkeypatch.setattr(probe, "create_provider", fake_create_provider)
        long_profile = make_profile(timeout_s=600.0, options={"stream_idle_s": 300.0})
        return probe.ping(long_profile)

    # 连接错误
    ok, _ = run_with(openai.APIConnectionError(request=httpx.Request("POST", "https://relay.example/v1")))
    assert not ok
    assert seen_profiles[0].timeout_s == 60.0
    assert seen_profiles[0].stream_idle_s == 60.0
    assert len(calls) == 1

    # 503 服务端繁忙
    req = httpx.Request("POST", "https://relay.example/v1")
    resp = httpx.Response(503, request=req)
    ok503, _ = run_with(openai.InternalServerError("503 No capacity", response=resp, body=None))
    assert not ok503
    assert len(calls) == 1


def test_c2_settings_test_profile_supports_ajax_json_and_form_fallback(m1_env, monkeypatch):
    """设置页测试连接支持 AJAX JSON 返回与无 JS 表单降级，且都需要 CSRF 令牌。"""
    monkeypatch.setattr(settings_page, "ping_detailed", lambda profile: (True, "0.4s，输入 5 / 输出 1 token", None))
    client = _client(m1_env)
    csrf = client.app.state.csrf_token

    # AJAX JSON
    resp = client.post(
        "/settings/models/claude/test",
        data={"csrf": csrf},
        headers={"Accept": "application/json"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True and "连接成功" in body["message"] and "0.4s" in body["detail"]

    # 缺少 CSRF 令牌被拒绝
    bad_csrf = client.post("/settings/models/claude/test", data={}, headers={"Accept": "application/json"})
    assert bad_csrf.status_code == 403

    # 无 JS 表单降级
    resp_html = _post(client, "/settings/models/claude/test")
    assert resp_html.status_code == 303
    assert "连接成功：0.4s" in client.get(resp_html.headers["location"]).text


def test_c3_reviewed_toggle_supports_ajax_json_and_form_fallback(m1_env):
    """C-3：勾选/取消「已复习」在带 Accept: application/json 时返回 JSON 进度，无 JS 时保持 303 重定向。"""
    _run(m1_env)
    client = _client(m1_env)
    csrf = client.app.state.csrf_token
    url = f"/courses/{m1_env.course_id}/reviewed"

    # AJAX 勾选
    resp = client.post(
        url,
        data={"csrf": csrf, "name": "阿司匹林的剂量分段", "key": "1", "reviewed": "1", "back": "review"},
        headers={"Accept": "application/json"},
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "ok": True, "key": 1, "reviewed": True,
        "kp_total": 1, "kp_reviewed": 1, "key_total": 1, "key_reviewed": 1, "kp_stale": 0,
    }

    # AJAX 取消
    resp2 = client.post(
        url,
        data={"csrf": csrf, "name": "阿司匹林的剂量分段", "key": "1", "reviewed": "0", "back": "review"},
        headers={"Accept": "application/json"},
    )
    assert resp2.status_code == 200
    assert resp2.json() == {
        "ok": True, "key": 1, "reviewed": False,
        "kp_total": 1, "kp_reviewed": 0, "key_total": 1, "key_reviewed": 0, "kp_stale": 0,
    }

    # 无 JS 降级
    resp_html = _post(client, url, name="阿司匹林的剂量分段", key="1", reviewed="1", back="review")
    assert resp_html.status_code == 303
    assert resp_html.headers["location"] == f"/courses/{m1_env.course_id}/review#k-1"


def test_d6_4_unreview_clears_old_alias_after_rebuild(m1_env):
    """D-6(④) 回归：KP 重建改名后旧名落入别名，取消已复习必须清掉全部别名，不能卡死。"""
    _run(m1_env)
    db = m1_env.cfg.data_dir / "lecture.db"
    with Library(db) as library:
        course = library.course_by_id(m1_env.course_id)
        library.set_reviewed(course.id, normalize_zh("旧知识点名称"), True)
        memory = CourseMemory(library)
        memory.reset(course.id)
        memory.apply(
            course,
            m1_env.lecture_id,
            ResolvedIntegration(
                kps=[ResolvedKP(
                    note_index=1, key=1, is_new=True, name="新知识点名称", chapter="总论",
                    aliases=["旧知识点名称"], role="first", minutes=2.0,
                )],
                signal_keys=[],
                references=[],
            ),
        )
        kp = memory.tree(course)[0]
        assert views.is_reviewed(kp, library.reviewed_names(course.id))

    client = _client(m1_env)
    resp = _post(client, f"/courses/{m1_env.course_id}/reviewed", name="新知识点名称", key="1", reviewed="0")
    assert resp.status_code == 303

    with Library(db) as library:
        course = library.course_by_id(m1_env.course_id)
        kp = CourseMemory(library).tree(course)[0]
        assert not views.is_reviewed(kp, library.reviewed_names(course.id))
