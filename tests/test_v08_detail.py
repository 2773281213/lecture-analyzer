"""v0.8 详细化验收：要详细、不列易错点（速记也不列）。

对应「详细化方案」第 4 节，可自动跑的检查：
- 提示词：不再要求单列「易错点 / 易错提醒 / 易错/陷阱 / 易混/干扰」——这些词只允许出现在
  「不要单列……」这类禁止语句里；按章、按题型都按星级安排详略，不再压条数与字数；
- 模板与样式表：没有任何单列易错条目的标签或样式；
- 三个页面（总复习 / 考前报告 / 问答）与各种导出（.md）：上述四种说法 0 命中；
- 考前报告默认显示详细要点，速记只在速记视图与速记版下载里出现，两种正文都不列易错点。
"""

from __future__ import annotations

from pathlib import Path

from lecture_analyzer.pipeline import qa as qa_module
from lecture_analyzer.pipeline import review_types as review_types_module
from lecture_analyzer.pipeline.review_types import TYPE_FORMAT_GUIDES

from .conftest import REPO_ROOT
from .test_pipeline_run import _run
from .test_ui_v07 import _client, _seed_qa_turn, _seed_report

PROMPTS = REPO_ROOT / "src" / "lecture_analyzer" / "prompts"
# extract.md 的 common_mistake 只用来后台打分，不生成页面上任何「易错点」小节，按方案保持不动
PROMPTS_WITHOUT_INTERNAL = ("extract.md",)
WEB = REPO_ROOT / "src" / "lecture_analyzer" / "web"

# 学生看到的页面与导出里一律不出现的四种说法（外加「**易错」这种成条标签的写法）
FORBIDDEN = ("易错点", "易错提醒", "易错/陷阱", "易混/干扰", "**易错")
# 提示词里出现这些词时，所在行必须是否定/禁止语气
PROHIBITIONS = ("不要", "不得", "无需", "禁止")


def _unprohibited_hits(text: str, name: str) -> list[str]:
    """逐行找出「提到了易错/易混，却没有在禁止它」的地方。"""
    offenders: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if any(word in line for word in FORBIDDEN) and not any(mark in line for mark in PROHIBITIONS):
            offenders.append(f"{name}:{number}: {line.strip()}")
    return offenders


# ---------- 提示词 ----------


def test_prompt_files_only_forbid_mistake_sections():
    """提示词里不再要求单列易错条目：四种说法只出现在「不要单列……」这类禁止语句里。"""
    offenders: list[str] = []
    for path in sorted(PROMPTS.glob("*.md")):
        if path.name in PROMPTS_WITHOUT_INTERNAL:
            continue
        offenders += _unprohibited_hits(path.read_text(encoding="utf-8"), path.name)
    assert offenders == []


def test_code_prompt_strings_only_forbid_mistake_sections():
    """代码里拼出来的提示词（题型格式说明、问答风格说明）同样只禁止、不要求。"""
    offenders: list[str] = []
    for module in (review_types_module, qa_module):
        offenders += _unprohibited_hits(Path(module.__file__).read_text(encoding="utf-8"), Path(module.__file__).name)
    assert offenders == []


def test_review_prompts_are_detailed_without_hard_limits():
    """按章、按题型都写全写透：没有条数与字数硬上限，★★★ 明确要求详细展开。"""
    chapter = (PROMPTS / "review.md").read_text(encoding="utf-8")
    by_type = (PROMPTS / "review_by_type.md").read_text(encoding="utf-8")
    assert "不设条数和字数上限，把得分点写全写透" in chapter
    assert "★★★：先用 1 句给出**核心结论**，再按逻辑维度分条详细展开" in chapter
    assert "★：1–3 句简要概括定义与核心结论" in chapter
    for limit in ("硬性上限", "260 字", "≤45 字", "不超过 170 字"):
        assert limit not in chapter
    assert "★★★/★★ 按得分点写全写透" in by_type and "★ 写 1–3 句最关键的结论" in by_type
    for limit in ("条数与字数上限", "3–5 条", "≤45 字"):
        assert limit not in by_type
    # 题型格式指引：选择题不再有「易混/干扰」标签、简答题不再压字数
    assert "**易混/干扰**" not in TYPE_FORMAT_GUIDES["choice"] and "不限条数" in TYPE_FORMAT_GUIDES["choice"]
    assert "≤45 字" not in TYPE_FORMAT_GUIDES["short"]
    assert "不限条数" in TYPE_FORMAT_GUIDES["fill"]
    # 问答基调是详实，不是简洁
    single = (PROMPTS / "qa_answer.md").read_text(encoding="utf-8")
    batch = (PROMPTS / "qa_answer_batch.md").read_text(encoding="utf-8")
    assert "回答详实、有条理" in single and "回答简洁" not in single
    assert "回答详实标准" in batch and "回答简洁" not in batch


# ---------- 模板与样式表 ----------


def test_templates_and_styles_have_no_mistake_sections():
    """页面模板与样式表里没有任何单列易错/易混条目的文字、标签或样式。"""
    files = sorted((WEB / "templates").glob("*.html")) + sorted((WEB / "static").glob("*.css"))
    for path in files:
        text = path.read_text(encoding="utf-8")
        hits = [word for word in FORBIDDEN if word in text]
        assert hits == [], f"{path.name}: {hits}"


# ---------- 页面与导出 ----------


def _surfaces(env) -> dict[str, str]:
    """三个页面与各种导出的正文（报告里带着一份考前速记）。"""
    _run(env)
    report_id = _seed_report(env, brief_md="- 速记：小剂量抗血凝")
    _seed_qa_turn(env)
    client = _client(env)
    course = env.course_id
    urls = {
        "报告页": f"/reports/{report_id}",
        "报告速记页": f"/reports/{report_id}?view=brief",
        "报告导出": f"/reports/{report_id}/markdown",
        "报告速记导出": f"/reports/{report_id}/markdown?content=brief",
        "报告合集导出": f"/reports/{report_id}/markdown?content=both",
        "总复习页": f"/courses/{course}/review",
        "总复习页按题型": f"/courses/{course}/review?mode=types",
        "总复习导出": f"/courses/{course}/review/markdown",
        "问答页": f"/courses/{course}/qa?thread=1",
        "问答导出": f"/courses/{course}/qa/1/export.md",
    }
    surfaces: dict[str, str] = {}
    for name, url in urls.items():
        response = client.get(url)
        assert response.status_code == 200, f"{name}: {response.status_code}"
        surfaces[name] = response.text
    # 页面真的渲染出了正文（不是只有外壳的空白页）
    assert "考前报告" in surfaces["报告页"] and "阿司匹林的剂量分段" in surfaces["总复习页"]
    assert "阿司匹林的剂量怎么分" in surfaces["问答页"]
    return surfaces


def test_pages_and_exports_have_no_mistake_sections(m1_env):
    """总复习、考前报告、问答三个页面与各自导出的 .md 里都没有易错/易混条目。"""
    surfaces = _surfaces(m1_env)
    for name, text in surfaces.items():
        hits = [word for word in FORBIDDEN if word in text]
        assert hits == [], f"{name}: {hits}"


def test_report_page_shows_summary_and_brief_only_in_brief_view(m1_env):
    """报告默认页面与导出都是完整要点；速记只在速记视图与速记版下载里出现。"""
    _run(m1_env)
    report_id = _seed_report(m1_env, brief_md="- 速记：小剂量抗血凝")
    client = _client(m1_env)
    page = client.get(f"/reports/{report_id}").text
    markdown = client.get(f"/reports/{report_id}/markdown").text
    for text in (page, markdown):
        assert "完整要点内容" in text
        assert "速记：小剂量抗血凝" not in text
    brief = client.get(f"/reports/{report_id}?view=brief").text
    assert "速记：小剂量抗血凝" in brief and "完整要点内容" not in brief
    assert "展开完整要点" not in page
    assert "这版报告没有考前速记" not in page
    assert "report-full-summary" not in page
