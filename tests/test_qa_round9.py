"""第九轮：逐题题型指引解耦、导出渲染（表格/标题/分隔线）、超星断行归一化、
推断口径与速查表、单题孤儿页补漏、页内重答闭环、预览费用与新短语、大题量网页交互。"""

from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from lecture_analyzer.asr.base import Segment
from lecture_analyzer.conversations import QAStore, QATurn
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.knowledge import CourseMemory, ResolvedIntegration, ResolvedKP
from lecture_analyzer.library import Library, PageRef
from lecture_analyzer.llm import Usage
from lecture_analyzer.materials import MaterialStore
from lecture_analyzer.pipeline import qa as qa_module
from lecture_analyzer.pipeline.qa import (
    QA_TYPE_FORMAT_GUIDES,
    QA_TYPE_FORMAT_GUIDES_DETAILED,
    _answer_batches,
    _batch_type_guidance,
    answer_question,
    clean_citations,
    has_choice_prefix,
    preview_homework,
)
from lecture_analyzer.pipeline.qa_export import (
    choice_quick_entries,
    demote_headings,
    render_qa_docx,
    render_qa_markdown,
    strip_inference_prefix,
)
from lecture_analyzer.pipeline.qa_questions import Question, split_homework_questions
from lecture_analyzer.qa_attachments import save_attachment
from lecture_analyzer.schemas import KnowledgePointNote, LectureNotes, PageDigest
from lecture_analyzer.web import create_app

from .conftest import make_profile

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W = f"{{{_W_NS}}}"


def _seed_lectures(library: Library, media: Path, *, name: str = "药理与微生物") -> tuple[int, list[int]]:
    """建一门带 2 讲 2 个知识点的课程（与第八轮同一套最小素材）。"""
    course = library.add_course(name, CourseSettings(subject="药理学"))
    library.update_course(course.id, slides="none", exam_plan="skipped")
    lec1 = library.add_lecture(course, 1, [media], title="抗菌药物概论")
    lec2 = library.add_lecture(course, 2, [media], title="心血管药理")
    mem = CourseMemory(library)
    for lec, key, name, body in [
        (lec1, 1, "青霉素作用机制", "抑制细菌细胞壁肽聚糖粘肽交联，导致细菌破裂死亡。"),
        (lec2, 2, "硝酸甘油与心绞痛", "扩张静脉降低前负荷，急性发作舌下含服迅速缓解。"),
    ]:
        library.replace_segments(lec.id, [Segment(1000, 2000, f"{name}：{body}")])
        note = KnowledgePointNote(name=name, summary_md=body, slide_pages=[], segment_ids=[1], minutes=2.0)
        library.save_notes(lec.id, LectureNotes(
            title=lec.title, outline=[name], knowledge_points=[note], examples=[], homework=[], signals=[],
        ), "fake", "fake", pages=[])
        mem.apply(course, lec.id, ResolvedIntegration(
            kps=[ResolvedKP(note_index=1, key=key, is_new=True, name=name, chapter="药理",
                            aliases=[], role="first", minutes=2.0)],
            signal_keys=[], references=[],
        ))
    return course.id, [lec1.id, lec2.id]


class _BatchProvider:
    """多题分支的测试替身：检索按输入题号返回 K1，回答照题号回写。"""

    def __init__(self, answer_fn=None) -> None:
        self.profile = make_profile(name="fake", model="fake-model")
        self.calls: list[dict] = []
        self.answer_fn = answer_fn

    def generate_structured(self, parts, schema, system=None, max_tokens=None, effort=None):
        text = "\n".join(getattr(p, "text", "") for p in parts if hasattr(p, "text"))
        self.calls.append({"schema": schema, "system": system or "", "text": text})
        if schema.__name__ == "QARetrievalBatch":
            indexes = [int(value) for value in re.findall(r"^Q(\d+)：", text, re.M)]
            return type("R", (), {
                "output": schema.model_validate({"questions": [
                    {"index": index, "knowledge_points": ["K1"], "lectures": []} for index in indexes]}),
                "usage": Usage(100, 30), "model": "fake-ret",
                "used_profile": self.profile, "fallback_used": False,
            })()
        if schema.__name__ == "QAAnswerBatch":
            indexes = [int(value) for value in re.findall(r"### 第 (\d+) 题", text)]
            answers = self.answer_fn(indexes, text) if self.answer_fn else [
                {"index": index, "answer_md": f"答{index} [N1]", "choice": "",
                 "basis": "course", "supplement_md": ""} for index in indexes]
            return type("R", (), {
                "output": schema.model_validate({"answers": answers}),
                "usage": Usage(200, 60), "model": "fake-ans",
                "used_profile": self.profile, "fallback_used": False,
            })()
        raise AssertionError(f"unexpected schema: {schema.__name__}")


def _choice_homework(count: int = 4) -> str:
    rows = [f"一、单选题（每题 2 分）"]
    for index in range(1, count + 1):
        rows.append(f"{index}. 青霉素与头孢菌素类药物的作用特点第 {index} 题？")
        rows.append("A. 抑制细胞壁合成  B. 抑制蛋白质合成  C. 抑制核酸合成  D. 破坏细胞膜")
    return "\n".join(rows)


# ---------- R9-1 ----------


def test_r9_1_qa_type_guides_concise_vs_detailed_and_choice_prefix(m1_env, monkeypatch):
    """逐题作答的题型格式说明与总复习分开维护：默认/简练不画表，只有详细讲解才展开干扰项排除。"""
    questions = [
        Question(index=1, text="题干", is_choice=True, question_type="choice"),
        Question(index=2, text="题干", is_choice=True, question_type="judge"),
        Question(index=3, text="题干", is_choice=False, question_type="fill"),
        Question(index=4, text="题干", is_choice=False, question_type="term"),
    ]
    default_guide = _batch_type_guidance(None, questions)
    concise_guide = _batch_type_guidance(None, questions, "concise")
    detailed_guide = _batch_type_guidance(None, questions, "detailed")
    assert QA_TYPE_FORMAT_GUIDES["choice"] in default_guide
    assert QA_TYPE_FORMAT_GUIDES["choice"] in concise_guide  # 拍板 #1：默认与简练都收紧
    assert "不画表格" in default_guide and "1–2 句" in default_guide
    assert "1–2 句给完整标准定义" in default_guide
    for banned in ("★★★", "一律舍弃", "2–3 列简表", "列出高频考点结论"):
        assert banned not in default_guide
        assert banned not in concise_guide
    assert QA_TYPE_FORMAT_GUIDES_DETAILED["choice"] in detailed_guide
    assert "短要点排除" in detailed_guide and "不画表格" not in detailed_guide

    # 选择题题头去重：括号补充、顿号补充、正确答案/参考答法、带 # 的行首都要认出来
    for text, choice in [
        ("**答案：A（隐蔽期）** 因为……", "A"),
        ("**答案：A、病毒血症** 因为……", "A"),
        ("正确答案：B\n解析……", "B"),
        ("### 答案：C", "C"),
    ]:
        assert has_choice_prefix(text, choice) is True
    assert has_choice_prefix("**答案：AB**", "A") is False  # 多选不能当成单选 A 已写
    assert has_choice_prefix("**答案：AB**", "AB") is True

    # 端到端：默认与详细两档注入到回答输入里的「本批题型作答要求」各不相同
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        cid, _ = _seed_lectures(library, m1_env.media)
        attachment = save_attachment(m1_env.cfg.data_dir, cid, "choice.txt", _choice_homework().encode("utf-8"))
    texts: dict[str, str] = {}
    for style in ("default", "detailed"):
        provider = _BatchProvider()
        monkeypatch.setattr(qa_module, "create_provider", lambda _p, p=provider: p)
        with Library(m1_env.cfg.data_dir / "lecture.db") as library:
            result = answer_question(
                m1_env.cfg, library, library.course_by_id(cid), "请逐题作答", report=lambda _: None,
                attachments=[attachment], workers=1, answer_style=style,
            )
        assert result["question_count"] == 4 and all(q["question_type"] == "choice" for q in result["questions"])
        calls = [call for call in provider.calls if call["schema"].__name__ == "QAAnswerBatch"]
        assert calls
        texts[style] = calls[0]["text"]
    assert "本批题型作答要求" in texts["default"]
    assert QA_TYPE_FORMAT_GUIDES["choice"] in texts["default"]
    assert QA_TYPE_FORMAT_GUIDES_DETAILED["choice"] in texts["detailed"]
    assert QA_TYPE_FORMAT_GUIDES["choice"] not in texts["detailed"]


# ---------- R9-2 ----------


def _unexpected_h2(markdown: str) -> list[str]:
    """导出 Markdown 里不属于导出格式本身的二级标题（题号、速查表、出处、完整答案、补充）。"""
    known = ("## 答案速查表", "## 共用材料", "## 参考出处", "## 完整答案", "## 课程内容之外的补充")
    return [
        line for line in markdown.splitlines()
        if line.startswith("## ") and not line.startswith("### ")
        and not re.match(r"^## 第 \d+ 题", line) and not line.startswith(known)
    ]


def _docx_parts(payload: bytes) -> tuple[list[tuple[str, str]], ET.Element, str | None]:
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        bad = archive.testzip()
        root = ET.fromstring(archive.read("word/document.xml"))
    paragraphs: list[tuple[str, str]] = []
    for node in root.iter(f"{_W}p"):
        style = ""
        ppr = node.find(f"{_W}pPr")
        if ppr is not None:
            style_node = ppr.find(f"{_W}pStyle")
            if style_node is not None:
                style = style_node.attrib.get(f"{_W}val", "")
        paragraphs.append((style, "".join(node.itertext())))
    return paragraphs, root, bad


def _rich_result() -> dict:
    body = (
        "**答案：B** 因为细胞壁。见 [N1][T1]。\n"
        "## 一、误升标题\n"
        "| 分型 | 主要机制 |\n"
        "| --- | --- |\n"
        "| 典型心绞痛 | 冠脉供血不足 [N1] |\n"
        "#### 1. 直接发病过程\n"
        "---\n"
        "> 引用一句\n"
        "  - 二级缩进要点 `code`\n"
        "行尾引用 [N2]\n"
    )
    return {
        "question": "整卷", "answer_md": "合并", "supplement_md": "", "found": True, "kps": [],
        "lectures": [1], "scope": None, "attachments": [],
        "models": {"retrieve": "m", "answer": "m"},
        "evidence": {"N1": {"id": "N1", "label": "笔记", "name": "青霉素", "summary_md": "要点", "seq": 1},
                     "N2": {"id": "N2", "label": "笔记", "name": "青霉素", "summary_md": "要点", "seq": 1},
                     "T1": {"id": "T1", "label": "转写", "text": "老师原话", "seq": 1}},
        "multi": True, "question_count": 1,
        "questions": [{
            "index": 1, "label": "1", "question": "选择题？", "shared": "", "is_choice": True,
            "kps": [], "answer_md": body, "choice": "B", "inferred_choice": "", "inferred_md": "",
            "supplement_md": "以下是通用知识，不是老师讲的：补充一句。\n## 补充小标题",
            "basis": "course", "evidence": ["N1", "T1"], "citation_ok": True,
        }],
        "coverage": {"total": 1, "grounded": 1, "inferred": 0, "missing": 0, "failed": 0},
    }


def test_r9_2_clean_citations_no_stray_space_and_docx_tables_headings():
    """纯净导出不留悬空空格；Word 里 Markdown 表格/四级标题/分隔线/引用/缩进都渲染成真格式。"""
    assert clean_citations("即气道肌张力的问题 [N1][T1]。", set(), strip_only={"N1", "T1"})[0] == "即气道肌张力的问题。"
    assert clean_citations("并富集 [N20][P26]\n下一行", set(), strip_only={"N20", "P26"})[0] == "并富集\n下一行"
    assert clean_citations("分类按病因 [P4]：", set(), strip_only={"P4"})[0] == "分类按病因："
    assert clean_citations("正文 [N1]，后句", set(), strip_only={"N1"})[0] == "正文，后句"
    # 复核修复：被删引用两侧都是汉字时直接合并（不再留下「另见  和」「……见 」这类半截话）
    assert clean_citations("另见 [K4] 和", set(), strip_only={"K4"})[0] == "另见和"
    assert clean_citations("，[K4] 和", set(), strip_only={"K4"})[0] == "，和"  # 左侧本来没空格就不凭空加
    # 原有行为不变：不误删 [M1]/[T1] 等学科术语，[M5] 前的空格压成一个
    assert clean_citations("见 [n1]、[T2，Q3] 和 [K4] [M 5][x]", {"N1", "T2", "M5"})[0] == "见 [N1]、[T2] 和 [M5][x]"

    assert strip_inference_prefix("以下是通用知识，不是老师讲的：补充一句。") == "补充一句。"
    assert strip_inference_prefix("以下为课程内容之外的通用知识，非老师讲的：补充。") == "补充。"
    assert strip_inference_prefix("以下三点是通用说明：不动。") == "以下三点是通用说明：不动。"
    assert strip_inference_prefix("以下为课程重点：不动。") == "以下为课程重点：不动。"
    assert demote_headings("## 一、分类\n正文\n```\n# 代码里的井号\n```", 3) == (
        "### 一、分类\n正文\n```\n# 代码里的井号\n```")

    data = _rich_result()
    markdown = render_qa_markdown("药理", data, clean=True)
    assert " 。" not in markdown and " ，" not in markdown and " ：" not in markdown
    assert not [line for line in markdown.splitlines() if line != line.rstrip()]
    assert _unexpected_h2(markdown) == []  # 正文标题已降级，不与题号同级
    assert "### 一、误升标题" in markdown
    assert markdown.count("不是老师讲的") == 1  # 外层提示框只有一处

    payload = render_qa_docx("药理", data, clean=False)
    paragraphs, root, bad = _docx_parts(payload)
    assert bad is None
    assert root.find(f".//{_W}tbl") is not None and root.find(f".//{_W}tblGrid") is not None
    assert len(list(root.iter(f"{_W}gridCol"))) == 2
    texts = [text for _style, text in paragraphs]
    assert texts.count("分型") == 1 and "典型心绞痛" in texts
    assert any("冠脉供血不足" in text for text in texts)
    assert not [text for text in texts if "| --- |" in text or text.strip() == "---"]
    assert not [text for text in texts if text.startswith("####")]
    assert "1. 直接发病过程" in texts  # 四级标题变成整段加粗的普通段落
    assert "引用一句" in texts
    assert any("二级缩进要点 code" in text for text in texts) and "`" not in "".join(texts)
    headings2 = [text for style, text in paragraphs if style == "Heading2"]
    assert headings2 == ["第 1 题（课程有依据）", "参考出处"]
    assert [style for style, text in paragraphs if text == "1. 直接发病过程"] == [""]


def test_r9_2_old_record_without_new_fields_still_exports():
    """旧问答记录（没有 inferred_choice / question_type 等可选字段）照常降级显示与导出。"""
    old = {
        "question": "老问题", "answer_md": "## 一、老标题\n正文 [N1]。", "supplement_md": "",
        "found": True, "kps": [], "lectures": [], "scope": None, "evidence": {"N1": {"id": "N1", "label": "笔记", "name": "x", "summary_md": "y"}},
        "attachments": [], "models": {"retrieve": "m", "answer": "m"},
    }
    markdown = render_qa_markdown("药理", old, clean=True)
    assert "### 一、老标题" in markdown and _unexpected_h2(markdown) == []
    payload = render_qa_docx("药理", old, clean=True)
    paragraphs, root, bad = _docx_parts(payload)
    assert bad is None and root.find(f".//{_W}tbl") is None
    assert [style for style, text in paragraphs if text == "一、老标题"] == ["Heading3"]


# ---------- R9-4 ----------


def _five_choice_result(m1_env, monkeypatch, *, course_only: bool = False) -> dict:
    """模拟真实产物：Q1「写着没找到依据却标 inference」、Q2 推断+选项、Q3 纯推断、Q4 有依据、Q5 未找到。"""
    homework = _choice_homework(count=5)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        cid, _ = _seed_lectures(library, m1_env.media, name="药理推断" + ("（严）" if course_only else ""))
        attachment = save_attachment(m1_env.cfg.data_dir, cid, "five.txt", homework.encode("utf-8"))
    answers = {
        1: {"answer_md": "课程中没有找到依据。材料只讲了细胞壁与转肽酶 [N1]", "choice": "B", "supplement_md": "一般应选B"},
        2: {"answer_md": "结合通用知识推断：应选有细胞壁的那个选项", "choice": "A", "supplement_md": ""},
        3: {"answer_md": "依据课程背景只能判断大致方向", "choice": "", "supplement_md": ""},
        4: {"answer_md": "**答案：C** 抑制细胞壁合成 [N1]", "choice": "C", "supplement_md": ""},
        5: {"answer_md": "课程中没有找到依据。", "choice": "", "supplement_md": ""},
    }

    def build(indexes, _text):
        rows = []
        for index in indexes:
            row = dict(answers[index])
            row["index"] = index
            row["basis"] = "course" if index == 4 else ("none" if index == 5 else "inference")
            rows.append(row)
        return rows

    provider = _BatchProvider(answer_fn=build)
    monkeypatch.setattr(qa_module, "create_provider", lambda _p: provider)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        return answer_question(
            m1_env.cfg, library, library.course_by_id(cid), "请逐题作答", report=lambda _: None,
            attachments=[attachment], workers=1, course_only=course_only,
        )


def test_r9_4_inference_status_quick_key_and_unsolved_consistency(m1_env, monkeypatch):
    """推断/无依据口径统一：写着「课程中没有找到依据」的伪 inference 归回 none，速查表不再把推断标成「—」。"""
    from lecture_analyzer.web.qa_page import _unsolved_current_items

    result = _five_choice_result(m1_env, monkeypatch)
    items = {item["index"]: item for item in result["questions"]}
    # Q1：模型写着没找到依据却标 inference → 归回 none，选项转入 inferred_choice，余下说明进推断区
    assert items[1]["basis"] == "none" and items[1]["choice"] == ""
    assert items[1]["answer_md"] == "课程中没有找到依据。"
    assert items[1]["inferred_choice"] == "B"
    assert items[1]["inferred_md"] and "材料只讲了细胞壁" in items[1]["inferred_md"]
    assert "[N1]" not in items[1]["inferred_md"]
    # Q2：真推断 + 选项 → 选项只在推断区，正文里给出「推断选项」
    assert items[2]["basis"] == "inference" and items[2]["choice"] == ""
    assert items[2]["inferred_choice"] == "A"
    assert "**推断选项：A**" in result["answer_md"]
    # Q3：纯推断没有选项 → 速查表显示「推断」而不是「—」
    assert items[3]["basis"] == "inference" and items[3]["inferred_choice"] == ""
    assert items[4]["choice"] == "C" and items[5]["basis"] == "none"

    entries = {entry["label"]: entry for entry in choice_quick_entries(result["questions"])}
    assert entries["1"]["answer"] == "B（推断）" and entries["1"]["basis"] == "inference"
    assert entries["2"]["answer"] == "A（推断）" and entries["2"]["basis"] == "inference"
    assert entries["3"]["answer"] == "推断" and entries["3"]["basis"] == "inference"
    assert entries["4"]["answer"] == "C" and entries["4"]["basis"] == "course"
    assert entries["5"]["answer"] == "—" and entries["5"]["basis"] == "none"
    assert "推断选项：B" in result["supplement_md"]

    # 拍板 #3：一键重答只覆盖 error 与 none，不把真正的推断题算进去
    turns = [QATurn(id=1, course_id=1, lecture_id=None, thread=1, question="整卷",
                    result={"multi": True, "questions": result["questions"]}, models=["m"],
                    created_at="2026-12-04T10:00:00")]
    unsolved = _unsolved_current_items(turns)
    assert [int(item["index"]) for item in unsolved] == [1, 5]

    # course_only：推断全部归回 none，推断区与补充都被清空
    strict = _five_choice_result(m1_env, monkeypatch, course_only=True)
    strict_items = {item["index"]: item for item in strict["questions"]}
    for index in (1, 2, 3):
        assert strict_items[index]["basis"] == "none"
        assert strict_items[index]["inferred_choice"] == ""
        assert strict_items[index]["inferred_md"] == ""
        assert strict_items[index]["supplement_md"] == ""
    assert strict["supplement_md"] == ""


# ---------- R9-5 ----------


def _seed_page_course(library: Library, media: Path, *, noise: int = 300, name: str = "药理补漏"):
    """一讲一个知识点的药理学课程：标注页是 3/4/9/16，第 7 页分类总览页没有标注在任何知识点下。"""
    course = library.add_course(name, CourseSettings(subject="药理学"))
    library.update_course(course.id, slides="provided", exam_plan="skipped")
    store = MaterialStore(library)
    material = store.add(course, "slides", "药理课件.pdf", "test")
    pages = {
        3: ("一、高热产生原因", "发热与体温调定点及解热镇痛药物的作用机制。" * 3),
        4: ("二、NSAIDs作用机理", "解热镇痛抗炎药物产生主要作用的过程与机制。" * 3),
        7: ("三、解热镇痛抗炎药物分类",
            "三、解热镇痛抗炎药物分类：1. 水杨酸盐类 2. 乙酰苯胺类 3. 芳基乙酸类 4. 芳基丙酸类 "
            "5. 1,2-苯并噻嗪类 6. 选择性COX-2抑制药"),
        9: ("1、阿司匹林", "解热镇痛抗炎、抗血栓作用与不良反应。" * 3),
        16: ("解热镇痛药物使用歌诀", "轻中骨性关节炎用对乙酰氨基酚。"),
    }
    digests = [PageDigest(page_no=no, title=title, content_md=content, terms=[])
               for no, (title, content) in pages.items()]
    for index in range(noise):
        digests.append(PageDigest(page_no=100 + index, title=f"第{100 + index}页概论",
                                  content_md="临床药物作用机制与使用方案的说明文字。", terms=[]))
    store.save_pages(material.id, digests)
    lecture = library.add_lecture(course, 1, [media], title="解热镇痛药")
    library.replace_segments(lecture.id, [Segment(0, 900, "解热镇痛药物分几类，每类代表药有哪些。")])
    snapshot = [PageRef(material.id, no) for no in (3, 4, 9, 16)]
    note = KnowledgePointNote(name="解热镇痛抗炎药", summary_md="解热镇痛抗炎药物按结构分为六类。",
                              slide_pages=[1, 2, 3, 4], segment_ids=[1], minutes=2.0)
    library.save_notes(lecture.id, LectureNotes(
        title=lecture.title, outline=["解热镇痛抗炎药"], knowledge_points=[note],
        examples=[], homework=[], signals=[],
    ), "fake", "fake", pages=snapshot)
    CourseMemory(library).apply(course, lecture.id, ResolvedIntegration(
        kps=[ResolvedKP(note_index=1, key=1, is_new=True, name="解热镇痛抗炎药", chapter="药理",
                        aliases=[], role="first", minutes=2.0)],
        signal_keys=[], references=[],
    ))
    return course


def test_r9_5_excerpt_boundary_domain_grams_and_single_orphan_rescue(m1_env, monkeypatch):
    """截取不切碎公式、滑窗不被泛词拉偏；单题提问能捞回未标注的分类总览页，大课件下不误召，考前报告零影响。"""
    from lecture_analyzer.pipeline import report_input as report_input_module
    from lecture_analyzer.pipeline.report_input import build_evidence
    from lecture_analyzer.pipeline.scoring import score_course

    grams_of = report_input_module._fallback_grams
    formula_page = (
        "前言说明。" * 120
        + "$$\\text{下丘脑前部前列腺素合成}$$"
        + "后面还有大段说明。" * 120
    )
    excerpt = report_input_module._excerpt_with_grams(formula_page, grams_of("下丘脑前部前列腺素合成"), 400)
    assert "\\text{下丘脑前部前列腺素合成}" in excerpt and not excerpt.startswith("ext{")
    assert excerpt.count("$") % 2 == 0  # 公式两侧的 $$ 都还在

    aging_page = (
        "原代培养细胞的来源与优缺点说明。" * 60
        + "培养衰老与传代：MRC-5 细胞传至 30 代后出现衰老特征，增殖能力明显下降。"
        + "补充说明。" * 60
    )
    aging = report_input_module._excerpt_with_grams(aging_page, grams_of("细胞培养衰老与传代关系"), 400)
    assert "衰老" in aging

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_page_course(library, m1_env.media)
        scoring = score_course(library, course, m1_env.cfg.scoring)
        single = build_evidence(library, course, scoring, page_chars=400,
                                page_question="解热镇痛药物分几类，每类药物主要用于哪些疾病")
        noise_miss = build_evidence(library, course, scoring, page_chars=400,
                                    page_question="临床药物如何使用，请说明")

    page_nos = [view["page_no"] for number, view in single.views.items() if number.startswith("P")]
    assert 7 in page_nos  # 未被任何知识点标注的分类总览页被补回来
    assert len(page_nos) == 5  # 只多补 1 页，其余仍是知识点标注页
    assert all("content" in view for number, view in single.views.items() if number.startswith("P"))
    rescued = next(number for number, view in single.views.items()
                   if number.startswith("P") and view["page_no"] == 7)
    assert rescued in single.of(1)  # 挂在知识点下，模型才能把它当本题课程依据
    assert all(view["page_no"] != 7 for number, view in noise_miss.views.items() if number.startswith("P"))

    # 考前报告（page_chars == 0）路径完全不变：绝不读取课件页正文
    def refuse(_self, _refs):
        raise AssertionError("page_chars == 0 时不应读取课件页正文")

    monkeypatch.setattr(MaterialStore, "page_digests", refuse)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        report_course = library.course_by_id(course.id)
        report_evidence = build_evidence(library, report_course,
                                         score_course(library, report_course, m1_env.cfg.scoring))
    assert report_evidence.views == {} or all(
        "content" not in view for view in report_evidence.views.values())


# ---------- R9-6 ----------


def _items(count: int, *, labels: list[str] | None = None, basis: str = "none") -> list[dict]:
    return [
        {"index": i, "label": (labels[i - 1] if labels else str(i)), "question": f"题目{i}", "shared": "",
         "is_choice": True, "kps": [], "answer_md": "课程中没有找到依据。", "supplement_md": "",
         "choice": "", "inferred_choice": "", "inferred_md": "", "basis": basis, "evidence": [],
         "citation_ok": True}
        for i in range(1, count + 1)
    ]


def _result_for(questions: list[dict]) -> dict:
    return {
        "question": "整卷", "answer_md": "合并", "supplement_md": "", "found": True, "kps": [],
        "lectures": [], "scope": None, "evidence": {}, "attachments": [],
        "models": {"retrieve": "m", "answer": "m"}, "note": "", "multi": True,
        "question_count": len(questions), "questions": questions,
        "coverage": {"total": len(questions), "grounded": 0, "inferred": 0,
                     "missing": len(questions), "failed": 0},
    }


def test_r9_6_failed_reask_retry_preserves_indices_and_old_homework_hides_reask(m1_env):
    """失败重试保留 reask_indices、卡片重答按 reask_index 精确定位、旧作业不再渲染重答、重答沿用原讲次。"""
    from fastapi.testclient import TestClient

    from lecture_analyzer.jobs import JobStore

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        cid, lec_ids = _seed_lectures(library, m1_env.media)
        course = library.course_by_id(cid)
        store = QAStore(library)
        # 第 1 段对话：双附件重号 1-1..1-4 与 2-1..2-5，共 9 题
        double = _items(9, labels=["1-1", "1-2", "1-3", "1-4", "2-1", "2-2", "2-3", "2-4", "2-5"])
        store.add(course, None, 1, "双附件作业", _result_for(double), ["m"])
        job = JobStore(library).add(course, "qa", {
            "thread": 1, "question": "第 5 题，请再仔细查找课程笔记和课件后重新作答", "lecture_id": None,
            "attachments": [], "reask_indices": [5],
        })
        JobStore(library).fail(job.id, "回答失败")
        library.conn.execute("UPDATE job SET updated_at = ? WHERE id = ?", ("2099-01-01T00:00:00", job.id))
        library.conn.commit()
        # 第 2 段对话：两轮作业，第 1 轮 5 题、第 2 轮 4 题
        store.add(course, None, 2, "旧作业", _result_for(_items(5, labels=["1-1", "1-2", "1-3", "1-4", "1-5"])), ["m"])
        store.add(course, None, 2, "新作业", _result_for(_items(4, labels=["2-1", "2-2", "2-3", "2-4"])), ["m"])
        # 第 3 段对话：限定第 1 讲的作业
        store.add(course, lec_ids[0], 3, "单讲作业", _result_for(_items(3)), ["m"])

    client = TestClient(create_app(m1_env.cfg), base_url="http://127.0.0.1")
    token = client.app.state.csrf_token

    # ① 失败任务卡片带出 reask_index，重试后保留同一序号；伪造不存在的序号报 400
    html = client.get(f"/courses/{cid}/qa?thread=1").text
    assert 'name="reask_index" value="5"' in html
    ok = client.post(f"/courses/{cid}/qa", data={
        "csrf": token, "thread": "1", "question": "第 5 题，请再仔细查找课程笔记和课件后重新作答",
        "reask_index": "5",
    }, follow_redirects=False)
    assert ok.status_code == 303
    bad = client.post(f"/courses/{cid}/qa", data={
        "csrf": token, "thread": "1", "question": "第 9 题重试", "reask_index": "99",
    }, follow_redirects=False)
    assert bad.status_code == 400
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        jobs = JobStore(library).of_kind(library.course_by_id(cid), "qa")
        assert jobs[-1].params["reask_indices"] == [5]

    # ② 只有当前作业（第 2 轮）渲染重答，且 reask_index 优先于 label 精确定位
    html = client.get(f"/courses/{cid}/qa?thread=2").text
    assert html.count('class="fold qa-reask no-print"') == 4
    assert html.count("data-qa-hint-tpl") == 1
    r = client.post(f"/courses/{cid}/qa/reask", data={
        "csrf": token, "thread": "2", "reask_index": "4", "reask_label": "1", "note": "",
    }, follow_redirects=False)
    assert r.status_code == 303
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        jobs = JobStore(library).of_kind(library.course_by_id(cid), "qa")
        assert jobs[-1].params["reask_indices"] == [4]

    # ③ 限定单讲的作业重答时保留原讲次；勾了提示讲次则放开为整门课
    r = client.post(f"/courses/{cid}/qa/reask", data={
        "csrf": token, "thread": "3", "reask_index": "1", "note": "",
    }, follow_redirects=False)
    assert r.status_code == 303
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        jobs = JobStore(library).of_kind(library.course_by_id(cid), "qa")
        assert jobs[-1].params["lecture_id"] == lec_ids[0]
    r = client.post(f"/courses/{cid}/qa/reask", data={
        "csrf": token, "thread": "3", "reask_index": "1", "note": "", "hint_lecture": str(lec_ids[1]),
    }, follow_redirects=False)
    assert r.status_code == 303
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        jobs = JobStore(library).of_kind(library.course_by_id(cid), "qa")
        assert jobs[-1].params["lecture_id"] is None



# ---------- R9-7 ----------


def _api_profile(name: str = "ans", *, priced: bool = True):
    values = {"name": name, "adapter": "openai_compat", "model": "gpt-4o"}
    if priced:
        values.update({"price_in": 2.5, "price_out": 10.0})
    return make_profile(**values)


def _harness_profile(name: str = "local") -> object:
    from lecture_analyzer.llm import HarnessChannel

    return HarnessChannel(name=name, harness="claude-code", model="opus", max_concurrency=3)


def _cfg_steps(m1_env, retrieve, answer):
    """按两套体系放置检索/作答目标：本机 Harness 进 [harnesses] 并写 harness:<键>，API 档案进 [models]。"""
    from lecture_analyzer.llm import HarnessChannel

    models: dict = {}
    harnesses: dict = {}
    refs: dict[str, str] = {}
    for key, target in (("ret", retrieve), ("ans", answer)):
        if isinstance(target, HarnessChannel):
            harnesses[key] = target
            refs[key] = f"harness:{key}"
        else:
            models[key] = target
            refs[key] = key
    return m1_env.cfg.model_copy(update={
        "models": models,
        "harnesses": harnesses,
        "steps": {**m1_env.cfg.steps, "qa_retrieve": refs["ret"], "qa": refs["ans"]},
    })


def test_r9_7_preview_mixed_harness_api_style_and_phrases(m1_env):
    """预览要分清「本机 Harness 订阅额度」与「按美元计费的 API」，估算随回答风格联动，自然语言短语识别要准。"""
    from lecture_analyzer.pipeline.qa import (
        _CONCISE_STYLE_PATTERN, _COURSE_ONLY_PATTERN, _estimate_multi_cost, _resolve_answer_style,
    )

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        cid, _ = _seed_lectures(library, m1_env.media)
        attachment = save_attachment(m1_env.cfg.data_dir, cid, "pharm.txt",
                                     "制药工程平时作业\n".encode("utf-8") + _choice_homework(10).encode("utf-8"))
    api = _api_profile()
    harness = _harness_profile()

    preview = preview_homework(_cfg_steps(m1_env, harness, api), [attachment])
    assert preview["mode"] == "multi"
    assert preview["cost_scope"] == "api_only" and preview["cost_high_usd"] > 0
    assert preview["retrieve_is_harness"] is True and preview["answer_is_harness"] is False
    # 旧字段保持不变，前端老逻辑照常能读
    assert {"cost_low_usd", "cost_high_usd", "retrieve_is_harness", "answer_is_harness", "answer_concurrency"} <= set(preview)

    assert preview_homework(_cfg_steps(m1_env, api, harness), [attachment])["cost_scope"] == "api_only"
    both_harness = preview_homework(_cfg_steps(m1_env, harness, harness), [attachment])
    assert both_harness["cost_scope"] == "harness_only" and both_harness["cost_low_usd"] is None
    unpriced = preview_homework(_cfg_steps(m1_env, _api_profile(priced=False), harness), [attachment])
    assert unpriced["cost_scope"] == "unpriced" and unpriced["cost_high_usd"] is None
    assert preview_homework(_cfg_steps(m1_env, api, api), [attachment])["cost_scope"] == "all"

    question = Question(index=1, text="题干", is_choice=True, question_type="choice")
    batches = [[question] * 5, [question] * 5]
    _, concise_high, _ = _estimate_multi_cost(api, api, 1, batches, answer_style="concise")
    _, default_high, _ = _estimate_multi_cost(api, api, 1, batches)
    _, detailed_high, _ = _estimate_multi_cost(api, api, 1, batches, answer_style="detailed")
    assert concise_high < default_high < detailed_high

    assert _COURSE_ONLY_PATTERN.search("严格按课件作答")
    assert _COURSE_ONLY_PATTERN.search("只按老师讲的回答")
    assert not _COURSE_ONLY_PATTERN.search("这种设计很简洁")
    assert _CONCISE_STYLE_PATTERN.search("请简洁一点")
    assert _CONCISE_STYLE_PATTERN.search("简明扼要即可")
    assert not _CONCISE_STYLE_PATTERN.search("这种设计很简洁")
    assert _resolve_answer_style("", "请简洁一点作答") == ("concise", "question")


# ---------- R9-8 ----------


def test_r9_8_web_stem_snippet_copy_key_and_turn_clean_docx(m1_env):
    """100 题选择题页面：卡片折叠栏带题干摘要、速查条能一键复制、单轮导出补上纯净 Word。"""
    from fastapi.testclient import TestClient

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        cid, lec_ids = _seed_lectures(library, m1_env.media)
        course = library.course_by_id(cid)
        questions = [
            {"index": i, "label": str(i), "question": f"单选题第{i}题：青霉素的作用机制是什么，请选择最恰当的一项。",
             "shared": "", "is_choice": True, "kps": [{"key": 1, "name": "青霉素"}],
             "answer_md": "**答案：A** 抑制细胞壁合成 [N1]", "supplement_md": "", "choice": "A",
             "inferred_choice": "", "inferred_md": "", "basis": "course", "evidence": ["N1"], "citation_ok": True}
            for i in range(1, 101)
        ]
        tid = QAStore(library).add(course, None, 1, "100道单选", {
            **_result_for(questions),
            "evidence": {"N1": {"id": "N1", "label": "笔记", "name": "青霉素", "summary_md": "要点",
                                "seq": 1, "lecture_id": lec_ids[0], "t": 0}},
            "coverage": {"total": 100, "grounded": 100, "inferred": 0, "missing": 0, "failed": 0},
        }, ["m"])

    client = TestClient(create_app(m1_env.cfg), base_url="http://127.0.0.1")
    html = client.get(f"/courses/{cid}/qa?thread=1").text
    assert '<p class="qa-q">' in html and "单选题第1题" in html  # 短的题直接写出来，不用点开
    assert "data-qa-copy-key" in html and "复制全部答案" in html
    assert 'data-qa-key-item="1.A"' in html and 'data-qa-key-item="100.A"' in html
    # 页面上的导出入口只剩顶栏纯净版：不出现带 clean 参数的链接（默认就是干净的）；
    # 单轮对话的顶栏导出就是这一轮，卡片里不再重复「仅导出本轮」
    assert "export.docx" in html and f"?turn={tid}" not in html and "clean=1" not in html

    resp = client.get(f"/courses/{cid}/qa/1/export.docx?turn={tid}&clean=1")
    assert resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        assert archive.testzip() is None
        xml = archive.read("word/document.xml").decode("utf-8")
    assert "[N1]" not in xml and "抑制细胞壁合成" in xml


# ---------- 第九轮复核修复 ----------


def test_r9_fix1_display_formula_boundary_keeps_dollars():
    """独立公式 `$$…$$` 也要整块保留：起点落在公式内部时退回 `$$`；退不了就保持原起点，绝不切碎公式。"""
    from lecture_analyzer.pipeline import report_input as report_input_module

    text = "前言说明。" * 60 + "$$\n\\text{下丘脑前部前列腺素合成}\n$$" + "后面还有大段说明。" * 60
    open_at = text.index("$$")
    inside = text.index("\\text")
    assert report_input_module._formula_bounds(text, inside) == (open_at, text.index("$$", open_at + 2))
    # ① 起点落在公式内部：退回公式开头的 `$$`
    assert report_input_module._safe_excerpt_start(text, inside, 200, [inside]) == open_at
    # ② 守卫不允许往回退（右侧边缘还有命中）：保持原起点，不动到半截位置
    assert report_input_module._safe_excerpt_start(
        text, inside, 400, [inside, inside + 399]) == inside
    # ③ 行内公式 $…$ 同样处理
    single = "前言说明。" * 60 + "$\\text{NaCl}$" + "后面还有大段说明。" * 60
    assert report_input_module._safe_excerpt_start(
        single, single.index("NaCl"), 200, [single.index("NaCl")]) == single.index("$")

    # 端到端：截取结果里 `$$` 成对出现，且不以公式内部内容开头
    grams_of = report_input_module._fallback_grams
    inside_excerpt = report_input_module._excerpt_with_grams(
        text, grams_of("下丘脑前部前列腺素合成"), 400)
    assert inside_excerpt.count("$$") == 2 and "\\text{下丘脑前部前列腺素合成}" in inside_excerpt
    assert inside_excerpt.index("$$") < inside_excerpt.index("\\text")
    assert not inside_excerpt.startswith("\\text")


def test_r9_fix2_letter_lists_are_not_choice_questions():
    """「A、B、C、D、E五型肝炎病毒…」这类字母列举不能判成选择题；真正的同行/两列选项照旧识别。"""
    from lecture_analyzer.pipeline.qa_questions import _has_inline_options

    for stem in (
        "A、B、C、D、E五型肝炎病毒的传播途径有何不同？",
        "比较A、B、C三类抗心律失常药的作用特点。",
        "简述HBV的A、B、C、D基因型的地区分布。",
        "甲型（A）、乙型（B）、丙型（C）流感病毒的区别",
        "维生素B1 缺乏会出现哪些表现，A型和B型血型有何区别？",
    ):
        assert _has_inline_options(stem) is False
        assert split_homework_questions("作业\n1、" + stem + "\n2、" + stem + "\n3、" + stem) == [] or all(
            not question.is_choice and question.question_type != "choice"
            for question in split_homework_questions("作业\n1、" + stem + "\n2、" + stem + "\n3、" + stem))

    assert _has_inline_options("题干？ A. 细胞壁 B. 蛋白质 C. 核酸 D. 细胞膜") is True
    assert _has_inline_options("A. 细胞壁  B. 蛋白质\nC. 核酸  D. 细胞膜") is True
    assert _has_inline_options("（A）潜伏期 （B）隐蔽期 （C）成熟期 （D）释放期") is True
    assert _has_inline_options("(A) xx (B) yy (C) zz") is True
    inline = "\n".join(
        f"{index}. 关于抗菌药物作用机制的单选题第 {index} 题，请选择最恰当的一项。"
        " A. 细胞壁 B. 蛋白质 C. 核酸 D. 细胞膜" for index in range(1, 11))
    inline_questions = split_homework_questions(inline)
    assert len(inline_questions) == 10 and all(q.question_type == "choice" for q in inline_questions)
    assert len(_answer_batches(inline_questions)) == 1


def test_r9_fix3_not_found_prefix_only_at_start(m1_env, monkeypatch):
    """「课程中没有找到依据」只在这个位置开头时才把题归回 none；出现在正文中间时保持 inference 且不丢内容。"""
    from lecture_analyzer.pipeline.qa import _leading_not_found

    assert _leading_not_found("课程中没有找到依据。材料只讲了细胞培养 [N1]") == "材料只讲了细胞培养 [N1]"
    assert _leading_not_found("**课程中没有找到依据**：只提到细胞壁") == "只提到细胞壁"
    # 句号后面的闭合 ** 也要一起剥掉，推断区不能留下孤立的 **
    assert _leading_not_found("**课程中没有找到依据。**材料只讲了X") == "材料只讲了X"
    assert _leading_not_found("课件讲了 X；关于 Y，课程中没有找到依据，按通用知识推断应选 B") is None
    assert _leading_not_found("根据通用知识推断：应选 A") is None

    homework = _choice_homework(count=4)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        cid, _ = _seed_lectures(library, m1_env.media)
        attachment = save_attachment(m1_env.cfg.data_dir, cid, "four.txt", homework.encode("utf-8"))
    answers = {
        1: {"answer_md": "课件讲了细胞壁与转肽酶 [N1]；关于过敏机制，课程中没有找到依据，按通用知识推断应选 B",
            "choice": "B", "supplement_md": ""},
        2: {"answer_md": "课程中没有找到依据。材料只讲了细胞壁 [N1]", "choice": "A", "supplement_md": ""},
        3: {"answer_md": "**答案：C** 抑制细胞壁合成 [N1]", "choice": "C", "supplement_md": ""},
        4: {"answer_md": "课程中没有找到依据。", "choice": "", "supplement_md": ""},
    }

    def build(indexes, _text):
        rows = []
        for index in indexes:
            row = dict(answers[index])
            row["index"] = index
            row["basis"] = "course" if index == 3 else ("none" if index == 4 else "inference")
            rows.append(row)
        return rows

    provider = _BatchProvider(answer_fn=build)
    monkeypatch.setattr(qa_module, "create_provider", lambda _p: provider)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        result = answer_question(m1_env.cfg, library, library.course_by_id(cid), "请逐题作答",
                                 report=lambda _: None, attachments=[attachment], workers=1)
    items = {item["index"]: item for item in result["questions"]}
    # 中间出现这句话：保持推断，正文里两段内容都还在
    assert items[1]["basis"] == "inference"
    assert "课件讲了细胞壁与转肽酶" in items[1]["answer_md"]
    assert "按通用知识推断应选 B" in items[1]["answer_md"]
    assert items[1]["inferred_choice"] == "B"
    # 开头就是这句话：归回 none，后面的说明进推断区
    assert items[2]["basis"] == "none" and items[2]["answer_md"] == "课程中没有找到依据。"
    assert items[2]["inferred_choice"] == "A"
    assert "材料只讲了细胞壁" in items[2]["inferred_md"]
    assert items[3]["basis"] == "course" and items[4]["basis"] == "none"


def test_r9_fix4_answer_batch_prompt_basis_wording():
    """逐题提示词里 choice 与 basis 两行不能互相矛盾。"""
    prompt = (Path(__file__).resolve().parents[1] / "src" / "lecture_analyzer" / "prompts"
              / "qa_answer_batch.md").read_text(encoding="utf-8")
    assert "也不要猜选择题选项" not in prompt
    assert "推断出的选项只能配 basis=inference" in prompt
    assert "也可以照常填在 choice" in prompt


# ---------- R9-3 ----------


def test_r9_3_chaoxing_option_normalization_and_inline_choice_without_header():
    """超星 PDF 的跨行括号与孤立选项字母行要归一化；无节标题的同行选项作业也要判成客观题一批答完。"""
    chaoxing = "\n".join(
        [f"作业", "一. 单选题（共 4 题）"]
        + [line for index in range(1, 5) for line in (
            f"{index}. (单选题) 第{index}题的题干内容，请选择最恰当的一项。( )".replace("( )", "(\n)"),
            "A", "选项甲", "B", "选项乙", "C", "选项丙", "D", "选项丁",
        )]
    )
    questions = split_homework_questions(chaoxing)
    assert len(questions) == 4 and all(q.is_choice and q.question_type == "choice" for q in questions)
    assert not any("(\n)" in q.text for q in questions)
    assert "（ ）" in questions[0].text
    assert all("A. 选项甲" in q.text and "D. 选项丁" in q.text for q in questions)
    assert [q.index for q in questions] == [1, 2, 3, 4] and [q.label for q in questions] == ["1", "2", "3", "4"]
    assert len(_answer_batches(questions)) == 1

    inline = "\n".join(
        [f"{index}. 关于抗菌药物作用机制的单选题第 {index} 题，请选择最恰当的一项。"
         + ("判断下列表述是否正确" if index == 7 else "")
         + " A. 细胞壁 B. 蛋白质 C. 核酸 D. 细胞膜"
         for index in range(1, 11)]
    )
    inline_questions = split_homework_questions(inline)
    assert len(inline_questions) == 10
    assert all(q.is_choice and q.question_type == "choice" for q in inline_questions)
    assert len(_answer_batches(inline_questions)) == 1  # 10 题一批，而不是退化成 3 题/批

    essay = "\n".join([
        "制药工程平时作业（第四章 药理学基础与临床用药复习）",
        "1、简述维生素B1在体内的作用特点与临床用途，以及缺乏时的典型表现。",
        "2、简述A型和B型血型在输血中的配合原则与注意事项，并说明原因。",
        "3、从血压形成因素考虑，简述抗高血压药物分类及代表药物与选用原则。",
        "4、简述镇静催眠药物主要药理学作用与临床应用，并说明常见不良反应。",
    ])
    essay_questions = split_homework_questions(essay)
    assert len(essay_questions) == 4 and not any(q.is_choice for q in essay_questions)
    assert all(q.question_type != "choice" for q in essay_questions)
