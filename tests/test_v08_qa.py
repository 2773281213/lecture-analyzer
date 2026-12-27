"""下一版 WP-B：提问（Q1–Q3）。

覆盖：
- 纯净导出（.md 与 .docx）去掉孤立编号、悬空「见」与汉字间残余空格，同时不误伤「可见其作用」「约 250 bp」；
- 页面把紧邻句末的悬空「见 [N7]」整串包进 data-evidence；
- 连排引用一组最多保留 2 个编号；
- 多题 Markdown 导出不再写「时间：…」；
- 全员有课程依据时不渲染筛选条；技术提示与时间戳行归依据；多题卡片带 qa-turn-multi；
- 单轮对话不再重复「只导出这一问」，两轮对话保留；
- 提问框的主机名归依据，通用隐私提醒保留；
- 问答提示词收敛引用密度、去课堂元话语与复读节。
"""

from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path

from lecture_analyzer import dataflow
from lecture_analyzer.conversations import QAStore
from lecture_analyzer.library import Library
from lecture_analyzer.pipeline import qa as qa_module
from lecture_analyzer.pipeline.qa import MAX_CITE_RUN_IDS, clean_citations
from lecture_analyzer.pipeline.qa_export import _strip_citations, render_qa_docx, render_qa_markdown
from lecture_analyzer.web.rendering import cite_links, mark_subheads, render_markdown

from .test_pipeline_run import _run
from .test_web_analysis import _client

PROMPTS = Path(__file__).resolve().parents[1] / "src" / "lecture_analyzer" / "prompts"


def _note_view(eid: str, name: str) -> dict:
    return {"id": eid, "label": "第3讲笔记", "name": name, "summary_md": "要点", "seq": 3,
            "lecture_id": 3, "note_index": 1, "t": None}


def _virus_text_data() -> dict:
    """病毒学旧回答的真实写法：去引用后会留下悬空「见」和汉字间空格。"""
    return {
        "question": "病毒重组与重排的区别？",
        "answer_md": "重组与重排的区别见 [N7]。30～100 代 [N14] 基本一致，可见其作用；约 250 bp 的片段按 [N2] 计。",
        "supplement_md": "", "found": True, "kps": [], "lectures": [3], "scope": None,
        "evidence": {"N7": _note_view("N7", "重组"), "N14": _note_view("N14", "传代"),
                     "N2": _note_view("N2", "片段长度")},
        "attachments": [], "models": {"retrieve": "m", "answer": "m"}, "note": "",
    }


# ---------- Q1：残余引用、残字与多余空格 ----------


def test_clean_export_drops_dangling_lead_and_hanzi_space():
    """纯净版：悬空「见」和汉字间空格只在被删引用的位置清理，正文里的「可见其作用」「约 250 bp」原样保留。"""
    data = _virus_text_data()
    cleaned = _strip_citations(data["answer_md"], data["evidence"])
    assert "[N7]" not in cleaned and "区别见" not in cleaned and "区别 。" not in cleaned
    assert "代基本一致" in cleaned
    assert "可见其作用" in cleaned and "约 250 bp" in cleaned

    markdown = render_qa_markdown("病毒学", data, clean=True)
    for junk in ("[N7]", "[N14]", "区别见", "代 基本", "时间："):
        assert junk not in markdown
    assert "可见其作用" in markdown and "约 250 bp" in markdown

    with zipfile.ZipFile(io.BytesIO(render_qa_docx("病毒学", data, clean=True))) as archive:
        xml = archive.read("word/document.xml").decode("utf-8")
    for junk in ("[N7]", "[N14]", "区别见", "代 基本"):
        assert junk not in xml
    assert "可见其作用" in xml and "约 250 bp" in xml


def test_clean_export_strips_isolated_ids_when_evidence_is_empty():
    """evidence 为空时正文里的孤立编号照样剥掉（旧数据只留编号、没有出处清单）。"""
    assert _strip_citations("结论 [N1] 成立。", {}) == "结论成立。"
    assert _strip_citations("结论见 [Q5]。", {}) == "结论。"  # 悬空引导词一起清掉


def test_compound_words_keep_their_jian_character():
    """「常见 / 可见 / 多见 / 意见」里的「见」是词的一部分：纯净导出与网页都不能当成悬空引导词删掉；
    真正的悬空引导词（区别见 / 详见 / 另见）照旧去掉。"""
    evidence = {eid: _note_view(eid, eid) for eid in ("N1", "N2", "N3", "N7")}
    for raw in ("此突变在临床上很常见 [N1]。", "电镜下清晰可见 [N1]。",
                "多见 [N1]，很常见。", "意见 [N2]。"):
        cleaned = _strip_citations(raw, evidence)
        assert "见" in cleaned
        html = str(cite_links(render_markdown(raw), evidence))
        visible = re.sub(r"<[^>]+>", "", re.sub(r'<span class="cite-group" data-evidence>.*?</span>', "", html))
        assert visible.strip() == cleaned.strip()  # 网页与导出结果一致，字都在

    assert _strip_citations("重组与重排的区别见 [N7]。", evidence) == "重组与重排的区别。"
    assert _strip_citations("详见 [N3]。", evidence) == "。"
    assert _strip_citations("另见 [N3]。", evidence) == "。"
    for raw, lead in (("重组与重排的区别见 [N7]。", "见"), ("详见 [N3]。", "详见"), ("另见 [N3]。", "另见")):
        html = str(cite_links(render_markdown(raw), evidence))
        assert f'data-evidence>{lead} <a class="cite"' in html


def test_page_wraps_dangling_lead_into_evidence_group():
    """页面渲染把紧邻句末的「见 [N7]」整串包进 cite-group：关掉依据后不会只剩一个「见」字。"""
    evidence = {"N7": _note_view("N7", "重组")}
    html = str(cite_links(render_markdown("重组与重排的区别见 [N7]。"), evidence))
    assert 'data-evidence>见 <a class="cite" href="/lectures/3"' in html
    assert "区别见" not in html and "N7" not in html  # 编号换成第几讲
    assert re.search(r">第 \d+ 讲[^<]*</a></span>。", html)


def test_ou_jian_and_bu_jian_keep_their_jian_character():
    """「偶见」「不见」也是成词：「正常组织中偶见 [N1]。」不能只剩「偶」，「消失不见 [N1]。」不能只剩「不」。

    审查员实测的这两句同时覆盖导出（.md / Word 共用的 _strip_citations）与网页（cite_links）；
    同族的「初见 / 频见 / 均见 / 皆见」一并按成词处理。
    """
    evidence = {eid: _note_view(eid, eid) for eid in ("N1", "N2", "N3", "N4", "N5", "N6")}
    cases = (("正常组织中偶见 [N1]。", "正常组织中偶见。"),
             ("核仁在分裂期消失不见 [N2]。", "核仁在分裂期消失不见。"),
             ("切片里初见 [N3] 该结构。", "切片里初见该结构。"),
             ("该现象频见 [N4] 于儿童。", "该现象频见于儿童。"),
             ("两组的峰均见 [N5]。", "两组的峰均见。"),
             ("三种情况皆见 [N6]。", "三种情况皆见。"))
    for raw, expected in cases:
        cleaned = _strip_citations(raw, evidence)
        assert cleaned == expected  # 导出：一个「见」都不少
        html = str(cite_links(render_markdown(raw), evidence))
        visible = re.sub(r"<[^>]+>", "", re.sub(r'<span class="cite-group" data-evidence>.*?</span>', "", html))
        assert visible.strip() == expected  # 网页关掉依据后同样保「见」

    markdown = render_qa_markdown("组织学", {**_virus_text_data(), "answer_md": "正常组织中偶见 [N1]。",
                                             "evidence": {"N1": _note_view("N1", "偶见")}}, clean=True)
    assert "正常组织中偶见。" in markdown
    with zipfile.ZipFile(io.BytesIO(render_qa_docx(
            "组织学", {**_virus_text_data(), "answer_md": "正常组织中偶见 [N1]。",
                      "evidence": {"N1": _note_view("N1", "偶见")}}, clean=True))) as archive:
        assert "正常组织中偶见。" in archive.read("word/document.xml").decode("utf-8")


def test_page_hides_hanzi_space_after_citation_but_keeps_ascii_space():
    """中文夹缝里的引用尾随空格随 cite-group 一起隐藏；引用后是英文/数字时空格必须保留。"""
    evidence = {"N14": _note_view("N14", "传代"), "N1": _note_view("N1", "片段长度")}
    html = str(cite_links(render_markdown("30～100 代 [N14] 基本一致；约 250 [N1] bp。"), evidence))
    visible = re.sub(r"<[^>]+>", "", re.sub(r'<span class="cite-group" data-evidence>.*?</span>', "", html))
    assert "代基本一致" in visible and "代 基本" not in visible
    assert "约 250 bp" in visible


def test_mark_subheads_only_marks_standalone_bold_paragraphs():
    """只有「整段就是一个短加粗短语」才标成小节标题；核心结论、列表、引用都不命中。"""
    html = mark_subheads(render_markdown(
        "**一、高频必背定义**\n\n**核心结论**：先看结论\n\n- **列表里的加粗**\n\n> **引用里的加粗**\n"))
    assert '<p class="subhead" role="heading" aria-level="4"><strong>一、高频必背定义</strong></p>' in html
    assert html.count('class="subhead"') == 1
    assert "<strong>核心结论</strong>：先看结论" in html
    assert "<li><strong>列表里的加粗</strong></li>" in html
    assert "<blockquote>" in html and 'class="subhead"' not in html.split("<blockquote>")[1]


def test_clean_export_drops_all_empty_evidence_column():
    """旧回答里专设的「依据」列只写编号：剥掉编号后整列为空，连这一列一起去掉；有解析文字的列保留。"""
    evidence = {"N6": {}, "T6": {}, "N10": {}}
    table = ("| 知识点 | 题号 | 依据 |\n| --- | --- | --- |\n"
             "| 突变 | 11-D | [N6][T6] |\n| 装配 | 23-D | [N10] |\n")
    cleaned = _strip_citations(table, evidence)
    assert "依据" not in cleaned and "| 知识点 | 题号 |" in cleaned
    assert "突变" in cleaned and "装配" in cleaned

    kept = _strip_citations("| 知识点 | 依据 |\n| --- | --- |\n| 突变 | 点突变逐步积累 [N6] |\n", evidence)
    assert "| 依据 |" in kept and "点突变逐步积累" in kept


def test_clean_export_drops_evidence_column_left_with_only_separators():
    """依据列里编号之间夹着顿号（「[N1]、[N2]」）时，剥掉编号后剩下的「、」也要清掉，这一列才能整列消失。"""
    evidence = {"N1": {}, "N2": {}}
    cleaned = _strip_citations("| 知识点 | 依据 |\n| --- | --- |\n| DNA | [N1]、[N2] |\n", evidence)
    assert "依据" not in cleaned and "、" not in cleaned
    assert "知识点" in cleaned and "DNA" in cleaned


def test_page_marks_evidence_column_written_with_text_sources():
    """依据列里只有文字出处（〔第 3 讲 00:01〕）时，这一列也要挂上 data-evidence：关掉依据时整列一起隐藏。"""
    evidence = _virus_text_data()["evidence"]
    html = str(cite_links(render_markdown("| 知识点 | 依据 |\n| --- | --- |\n| DNA | 〔第 3 讲 00:01〕 |\n"),
                          evidence))
    assert "<th data-evidence>依据</th>" in html
    assert '<td data-evidence><span class="cite-group cite-text" data-evidence>〔第 3 讲 00:01〕</span></td>' in html


def test_evidence_only_table_column_follows_evidence_toggle(m1_env):
    """旧回答表格里只放编号的「依据」列：表头和各单元格一起挂 data-evidence（依据关时不剩空表头）；
    带解析文字的「依据」列照常显示。"""
    answer = ("| 知识点 | 题号 | 依据 |\n| --- | --- | --- |\n| 重组 | 19-D | [N7] |\n| 装配 | 23-D | |\n"
              "\n"
              "| 知识点 | 依据 |\n| --- | --- |\n| 突变 | 点突变逐步积累 [N7] |\n")
    _run(m1_env)
    _add_turn(m1_env, 1, "分级", _single_result("分级", answer))
    page = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa?thread=1").text

    assert "<th data-evidence>依据</th>" in page  # 整列都是编号：连表头一起隐藏
    assert page.count("<td data-evidence>") == 2
    assert "<th>依据</th>" in page  # 有解析文字的那张表不动
    assert "点突变逐步积累" in page


def test_cite_run_keeps_at_most_two_ids():
    """一组连排最多留 2 个编号；被截掉的编号仍算引用过，证据不丢。"""
    assert MAX_CITE_RUN_IDS == 2
    valid = {"N1", "N2", "T1", "P1"}
    text, cited = clean_citations("机制 [N1][N2][T1][P1]", valid)
    assert text == "机制 [N1][N2]"
    assert cited == ["N1", "N2", "T1", "P1"]
    assert clean_citations("[N1][N2]", valid)[0] == "[N1][N2]"


def test_multi_question_export_has_no_timestamp():
    """逐题作答的 Markdown 导出不再写「时间：…」，与单题及 .docx 一致。"""
    data = {
        "question": "作业", "answer_md": "", "multi": True, "found": True, "kps": [], "lectures": [],
        "scope": None, "attachments": [], "models": {"retrieve": "m", "answer": "m"}, "note": "",
        "evidence": {}, "created_at": "2026-12-03T11:22:59",
        "coverage": {"total": 1, "grounded": 1, "inferred": 0, "missing": 0, "failed": 0},
        "questions": [{"index": 1, "label": "1", "question": "第1题", "basis": "course", "answer_md": "答案1",
                       "choice": None}],
    }
    markdown = render_qa_markdown("病毒学", data, clean=True)
    assert "时间：" not in markdown and "2026-12-03" not in markdown
    assert "答案1" in markdown


# ---------- Q2：页面依据收口与降噪 ----------


def _single_result(question: str, answer: str, *, note: str = "", retrieval_fallback: bool = False) -> dict:
    return {
        "question": question, "answer_md": answer, "supplement_md": "", "found": True, "kps": [],
        "lectures": [], "scope": None, "evidence": {"N7": _note_view("N7", "重组")},
        "attachments": [], "models": {"retrieve": "fake-retrieve", "answer": "fake-answer"},
        "note": note, "retrieval_fallback": retrieval_fallback,
    }


def _multi_result(*, grounded: int, total: int) -> dict:
    questions = [{"index": index, "label": str(index), "question": f"第{index}题",
                  "basis": "course" if index <= grounded else "none",
                  "answer_md": f"答案{index}", "choice": None} for index in range(1, total + 1)]
    return {
        "question": "作业", "answer_md": "", "multi": True, "found": True, "kps": [], "lectures": [],
        "scope": None, "attachments": [], "models": {"retrieve": "fake-retrieve", "answer": "fake-answer"},
        "note": "", "evidence": {},
        "coverage": {"total": total, "grounded": grounded, "inferred": 0, "missing": total - grounded,
                     "failed": 0},
        "questions": questions,
    }


def _add_turn(env, thread: int, question: str, result: dict) -> int:
    with Library(env.cfg.data_dir / "lecture.db") as library:
        return QAStore(library).add(library.course_by_id(env.course_id), None, thread, question, result, ["fake"])


def test_all_grounded_multi_has_no_filter_bar_but_mixed_does(m1_env):
    """全员有课程依据时整条筛选条不渲染；存在未找到的题时才出现（并带 qa-turn-multi 类名）。"""
    _run(m1_env)
    _add_turn(m1_env, 1, "作业", _multi_result(grounded=4, total=4))
    _add_turn(m1_env, 2, "作业", _multi_result(grounded=0, total=4))
    client = _client(m1_env)

    grounded = client.get(f"/courses/{m1_env.course_id}/qa?thread=1").text
    assert "data-qa-filters" not in grounded and "课里有 " not in grounded
    assert "一共 4 题" in grounded
    assert 'class="qa-turn qa-turn-multi"' in grounded

    mixed = client.get(f"/courses/{m1_env.course_id}/qa?thread=2").text
    assert "data-qa-filters" in mixed and "没找到 4</button>" in mixed


def test_qa_technical_notes_and_timestamp_row_are_evidence(m1_env):
    """技术提示、时间戳行、模型名都归依据：带 data-evidence 且 no-print；悬空「见」整串进依据组。"""
    _run(m1_env)
    _add_turn(m1_env, 1, "重组与重排的区别？",
              _single_result("重组与重排的区别？", "重组与重排的区别见 [N7]。",
                             note="输入超出预算，已精简：转写片段 4 条", retrieval_fallback=True))
    page = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa?thread=1").text

    assert 'class="note no-print" data-evidence>找内容的 AI 用不了' in page
    assert 'class="note qa-note no-print" data-evidence>内容太多，这些只看了一部分或没有看：老师的话 4 条' in page
    assert '<p class="note no-print" data-evidence>答这一问的是 fake-answer</p>' in page  # 最底下那一行：哪个 AI 答的
    assert '<span class="cite-group" data-evidence>见 <a class="cite"' in page


def test_single_turn_hides_per_turn_export_but_two_turns_keep_it(m1_env):
    """单轮对话的顶栏导出就是这一轮，卡片里不再重复「只导出这一问」；两轮对话才按轮给入口。"""
    _run(m1_env)
    _add_turn(m1_env, 1, "重组与重排的区别？", _single_result("重组与重排的区别？", "重组与重排不同。"))
    client = _client(m1_env)
    single = client.get(f"/courses/{m1_env.course_id}/qa?thread=1").text
    assert "只存这一问" not in single and 'name="turn"' not in single

    _add_turn(m1_env, 2, "第一个问题？", _single_result("第一个问题？", "答案一。"))
    _add_turn(m1_env, 2, "接着问？", _single_result("接着问？", "答案二。"))
    two = client.get(f"/courses/{m1_env.course_id}/qa?thread=2").text
    assert "只印或只存这一问" in two and '<select name="turn"' in two and '<option value="0">全部</option>' in two


def test_ask_form_keeps_host_name_as_evidence(m1_env, monkeypatch):
    """提问框保留通用隐私提醒，具体主机名随「显示依据」开关显示；主机名单独成句、不再套一层括号。"""
    _run(m1_env)
    monkeypatch.setattr(dataflow, "qa_hosts", lambda cfg: ["gemini.googleapis.com"])
    page = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa").text
    assert "截图前先遮住姓名和学号" in page
    assert '<p class="note" data-evidence>找内容和回答都由 gemini.googleapis.com 处理。</p>' in page

    # 两个主机时也写成完整短句；本机 Harness 的主机名本身带括号，不能出现「（…（…））」这种嵌套
    monkeypatch.setattr(dataflow, "qa_hosts",
                        lambda cfg: ["relay.example.com", "googleapis.com（本机 Antigravity 直连）"])
    page = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa").text
    assert "找内容由 relay.example.com 处理" in page
    assert "回答由 googleapis.com（本机 Antigravity 直连）" in page
    assert "（googleapis.com（" not in page


# ---------- Q3：提示词 ----------


def test_answer_prompt_limits_citations_and_bans_class_meta_talk():
    """单题提示词：每处只标 1 个核心编号、禁课堂元话语与复读节、概念逐条加粗、不设依据列。"""
    prompt = (PROMPTS / "qa_answer.md").read_text(encoding="utf-8")
    assert "每段或每条要点的末尾，每处只标 1 个最核心的编号" in prompt
    assert "不要把多个编号连排堆在一起" in prompt and "不写「[N2][Q5]」这种同源连堆" in prompt
    assert "不要写「老师明确提示」「课上红标」「按课程考试方案」" in prompt
    assert "不要单列「易错点」「易错提醒」小节或条目" in prompt
    assert "每条只写 1 个概念" in prompt and "核心得分词用 **加粗**" in prompt
    assert "表格里不要单设「依据」列" in prompt
    # 结构要求与字段说明保持不动
    assert "先用一两句话给出结论" in prompt and "正文不要使用 #、##、### 标题" in prompt
    assert "found：" in prompt and "supplement_md：" in prompt and "[F1]" in prompt


def test_batch_prompt_shares_citation_and_meta_talk_rules():
    """逐题提示词同样收敛引用与元话语，被旧测试锁定的 choice / basis 措辞保持不动。"""
    prompt = (PROMPTS / "qa_answer_batch.md").read_text(encoding="utf-8")
    assert "每处只标 1 个最核心的编号" in prompt and "不写「[N2][Q5]」这种同源连堆" in prompt
    assert "不要写「老师明确提示」「课上红标」「按课程考试方案」" in prompt
    assert "每条只写 1 个概念" in prompt and "表格里不要单设「依据」列" in prompt
    assert "推断出的选项只能配 basis=inference" in prompt
    assert "也可以照常填在 choice" in prompt
    assert "也不要猜选择题选项" not in prompt


def test_clean_citations_module_constant_matches_prompt_contract():
    """代码里的连排上限与提示词要求一致：一组最多 2 个编号。"""
    assert qa_module.MAX_CITE_RUN_IDS == 2
