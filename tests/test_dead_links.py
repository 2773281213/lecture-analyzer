"""文件已经不在的课件图片和附件：照样列出来、说明不在了，不给点开是 404 的链接。"""

from __future__ import annotations

import json

from lecture_analyzer.library import Library, PageRef
from lecture_analyzer.pipeline.ingest import import_materials, page_file
from lecture_analyzer.qa_attachments import discard_attachment, save_attachment
from lecture_analyzer.web.rendering import cite_links, render_markdown

from .test_pipeline_run import _run
from .test_web_analysis import _client, _pdf

GONE = "课件图片已经不在书库里"


def test_lecture_page_only_links_pages_whose_picture_is_there(m1_env, monkeypatch):
    _run(m1_env)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        material = import_materials(library, m1_env.cfg.data_dir, library.course_by_id(m1_env.course_id),
                                    [_pdf(m1_env.tmp_path / "第二章.pdf", 2)], "slides", report=lambda _: None).materials[0]
        notes = json.loads(library.conn.execute("SELECT notes_json FROM lecture_note").fetchone()[0])
        notes["knowledge_points"][0]["slide_pages"] = [1, 2]
        library.conn.execute("UPDATE lecture_note SET notes_json = ?", (json.dumps(notes),))
        library.conn.commit()
    refs = [PageRef(material.id, 1), PageRef(material.id, 2)]
    monkeypatch.setattr(Library, "note_pages", lambda self, lecture_id: refs)
    client = _client(m1_env)
    url = f"/materials/{material.id}/pages/"

    page = client.get(f"/lectures/{m1_env.lecture_id}").text
    assert f'href="{url}1.png"' in page and ">看课件 2 页</a>" in page and GONE not in page
    page_file(m1_env.cfg.data_dir, material.id, 1).unlink()
    page = client.get(f"/lectures/{m1_env.lecture_id}").text
    assert f"{url}1.png" not in page and f'href="{url}2.png"' in page and "另外 1 页的图片已经不在书库里" in page
    page_file(m1_env.cfg.data_dir, material.id, 2).unlink()
    page = client.get(f"/lectures/{m1_env.lecture_id}").text
    assert url not in page and GONE in page


def test_answer_does_not_link_missing_pictures_and_attachments(m1_env):
    _run(m1_env)
    data_dir = m1_env.cfg.data_dir
    kept = save_attachment(data_dir, m1_env.course_id, "作业.txt", b"1").summary()
    lost = save_attachment(data_dir, m1_env.course_id, "旧作业.txt", b"2").summary()
    evidence = {"P1": {"id": "P1", "material_id": 77, "page_no": 3, "label": "「第二章」第 3 页", "title": ""},
                "F1": {"id": "F1", "course_id": m1_env.course_id, "token": lost["id"], "name": "旧作业.txt", "size_text": "1 B"}}
    result = {"found": True, "answer_md": "见 [P1]，题目在 [F1]", "evidence": evidence, "attachments": [dict(kept, truncated=True), dict(lost, truncated=True)],
              "kps": [], "models": {"answer": "fake"}}
    with Library(data_dir / "lecture.db") as library:
        library.conn.execute(
            "INSERT INTO qa (course_id, thread, question, result_json, models, created_at) VALUES (?, 1, '问', ?, '{}', '2026-12-25T10:00:00')",
            (m1_env.course_id, json.dumps(result, ensure_ascii=False)))
        library.conn.commit()
    discard_attachment(data_dir, m1_env.course_id, lost["id"])
    page = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa?thread=1").text
    assert "/materials/77/pages/3.png" not in page and GONE in page
    assert f'attachments/{lost["id"]}' not in page and "这个文件已经不在书库里" in page and "旧作业.txt" in page
    assert page.count("只展开了一部分") == 2  # 文件在不在都要说清这次只看了一部分
    assert f'href="/courses/{m1_env.course_id}/qa/attachments/{kept["id"]}"' in page


def test_citation_of_a_missing_page_still_says_which_page():
    view = {"id": "P1", "material_id": 3, "page_no": 7, "label": "「第二章」第 7 页", "title": "", "gone": True}
    linked = str(cite_links(render_markdown("见 [P1]"), {"P1": view}))
    assert "<a" not in linked and ">课件第 7 页</span>" in linked and GONE in linked
