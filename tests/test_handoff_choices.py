"""交给 AI 整理：分题型综合判断要求与选题说明。"""

from __future__ import annotations

import json
import re
import zipfile
from io import BytesIO

import pytest

from lecture_analyzer.handoff import importer, runners
from lecture_analyzer.handoff.check import CheckReport, add_choices, report_lines

from .test_handoff import _export, _import, _library, client, env  # noqa: F401 —— env、client 是夹具

PRODUCT = """# 药理学考前资料
## 论述题（考 1 题，备 2 个）
### ★ 1. 阿司匹林：剂量分段（第1章，老师说会出一样的题）[[H1]]
题目：
- 小剂量：低于 75 mg 时抗血小板。 [[L3 S3]]
### 2. 解热镇痛的机制（第1章）
- 中剂量：300–600 mg 解热镇痛。 [[L3 S4]]
## 简答题（考 1 题，备 1 个）
### 1. 大剂量的用途（第1章）
- 大剂量用来抗炎。 [[L3 S6]]
"""
CHOICES = """# 选题说明

- **阿司匹林：剂量分段**：老师说会出一样的题，三段能写满：一道大题 [[H1]]
2. 解热镇痛的机制（第1章）: 完整的机制
★ 大剂量的用途：老师说会考，但两三点就能答完
"""
NOTE = "（AI 归类说明）"


def _with_choices(env, product: str = PRODUCT, choices: str | None = CHOICES, **kwargs):  # noqa: F811
    _, root = _export(env)
    if choices is not None:
        (root / "选题说明.md").write_text(choices, encoding="utf-8")
    return _import(env, root, product, **kwargs)


def _tips(report: CheckReport) -> list[str]:
    assert not any(issue.blocking for issue in report.issues if issue.kind == "choice")
    return [issue.text for issue in report.issues if issue.kind == "choice"]


def _matched(product: str, choices: str) -> tuple[dict[int, str], list[str]]:
    report = CheckReport()
    add_choices(report, product, choices)
    return report.choices, _tips(report)


def test_task_separates_importance_from_question_type(env):  # noqa: F811
    _, root = _export(env, question_types="论述题 2 道")
    task = (root / "任务.md").read_text(encoding="utf-8")
    step = re.search(r"(?ms)^4\. .*?(?=^5\. )", task).group()
    order = ["老师明确说会考的（一个不漏）", "总复习课又讲的、几讲里反复出现的", "老师强调要区分、要记住的", "课上花时间多的"]
    assert [step.index(part) for part in order] == sorted(step.index(part) for part in order)
    assert "两件事，分开判断" in step and "照老师说的" in step and "合成一道论述题" in step and "不凑数" in step
    assert "**老师强调只说明重要，不说明是论述题。**" in step
    assert all(kind in step for kind in ("完整的过程或机制", "成体系的分类", "实验推理", "多方面比较"))
    assert "`选题说明.md`" in task and "论述题每道都写；老师明说会考、但没放论述的也写" in task
    assert "为什么放论述，请用户看看要不要换" in re.search(r"(?m)^8\. .*$", task).group()


def test_reasons_are_saved_with_the_result_and_shown_only_on_the_page(env, client):  # noqa: F811
    outcome = _with_choices(env)
    assert outcome.report.passed and not _tips(outcome.report)
    result = outcome.result
    with _library(env) as library:
        saved = json.loads(library.conn.execute("SELECT check_json FROM handoff_result WHERE id = ?", (result.id,)).fetchone()[0])
    assert saved["choices"] == {"3": "老师说会出一样的题，三段能写满：一道大题", "6": "完整的机制", "9": "老师说会考，但两三点就能答完"}

    url = f"/handoffs/results/{result.id}"
    page = client.get(url).text
    shown = re.findall(r'<h2 class="t[^>]*>([^<]*)</h2>(?:(?!</article>).)*?<p class="why">为什么放在这种题型：([^<]*)</p>', page, re.S)
    assert shown == [
        ("阿司匹林：剂量分段", "老师说会出一样的题，三段能写满：一道大题" + NOTE),
        ("解热镇痛的机制", "完整的机制" + NOTE), ("大剂量的用途", "老师说会考，但两三点就能答完" + NOTE)]
    assert "<p>题目：</p>" in page  # 说明不并进正文里

    for query in ("", "?checked=1"):
        with zipfile.ZipFile(BytesIO(client.get(f"{url}/docx{query}").content)) as word:
            xml = word.read("word/document.xml").decode("utf-8")
        for text in (re.sub(r"<[^>]+>", "", xml), client.get(f"{url}/markdown{query}").text):
            assert "解热镇痛的机制" in text and "为什么放在这种题型" not in text and "完整的机制" not in text


def test_forced_result_shows_the_failure_and_the_reason(env, client):  # noqa: F811
    product = PRODUCT.replace("（第1章，老师说会出一样的题）[[H1]]", "").replace("★ ", "") + "- 没标出处\n"
    result = _with_choices(env, product, force=True).result
    page = client.get(f"/handoffs/results/{result.id}").text
    assert result.forced and "没通过核对。</b>标红的就是" in page and "是按你的要求存的" in page
    assert re.search(r'<li class="bad">没标出处.*?<b>没有出处。</b>', page)  # 标在那一条上
    assert "未通过核对（没有出处）" in importer.final_markdown(result)  # 下载的 Word 和 Markdown 也标
    assert "完整的机制" + NOTE in page
    assert "完整的机制" not in importer.final_markdown(result)


@pytest.mark.parametrize("content", [None, b"  \n", "解热镇痛的机制：完整的机制".encode("gbk")])
def test_missing_or_unreadable_file_only_gives_a_tip(env, client, content):  # noqa: F811
    _, root = _export(env)
    if content is not None:
        (root / "选题说明.md").write_bytes(content)
    outcome = _import(env, root, PRODUCT)
    assert outcome.report.passed and outcome.result.check["choices"] == {}
    tip, = _tips(outcome.report)
    assert "没有 选题说明.md" in tip and "没有 选题说明.md" in "\n".join(report_lines(outcome.report))
    page = client.get(f"/handoffs/results/{outcome.result.id}").text
    assert "没有 选题说明.md" in page and "为什么放在这种题型：" not in page


def test_results_imported_before_this_still_open(env, client):  # noqa: F811
    result = _with_choices(env).result
    old = {key: value for key, value in result.check.items() if key != "choices"}
    with _library(env) as library:
        library.conn.execute("UPDATE handoff_result SET check_json = ? WHERE id = ?", (json.dumps(old), result.id))
        library.conn.commit()
    page = client.get(f"/handoffs/results/{result.id}")
    assert page.status_code == 200 and "为什么放在这种题型：" not in page.text


def test_essays_without_a_reason_and_unknown_titles_are_pointed_out():
    choices, tips = _matched(PRODUCT, "解热镇痛的机制：完整的机制\n阿司匹林的剂量：能写满\n大剂量的用途：\n只是一句话")
    assert choices == {6: "完整的机制"}
    essays, unknown = tips
    assert "阿司匹林：剂量分段" in essays and "解热镇痛" not in essays and "大剂量的用途" not in essays  # 简答题不要求写
    assert unknown == "阿司匹林的剂量：能写满；大剂量的用途：；只是一句话"


def test_colons_and_repeated_titles_find_the_right_topic():
    product = "# 标题\n## 论述题\n### 1. 分类\n### 2. 分类：七类\n### 3. 病毒的结构（第2章）\n## 简答题\n### 1. 病毒的结构（第5章）\n"
    choices, tips = _matched(product, "分类：七类：成体系\n分类：能写满\n病毒的结构：多方面比较\n病毒的结构：两三点\n分类：总复习讲过")
    assert choices == {3: "能写满 总复习讲过", 4: "成体系", 5: "多方面比较", 7: "两三点"} and not tips


def test_next_tool_is_told_to_read_the_reasons_too():
    assert "选题说明.md" in runners.TAKE_OVER
