"""第十二轮：复习要点清单（一长串短编号条目 + 总结意图）逐条检索、逐条作答。

现场故障（真实课程「发酵」的一次问答）：学生把一份「1. …2. …」共 26 条的复习要点 docx
贴在附件里、勾了「只用课程内容」、问题写「按照这个总结知识点」。这份附件没有作业页头
（作业 / 题量 / 共 N 题）也没有选项，条目又短（中位数不到 12 字），既进不了多题作业，
也没有任何一个知识点的名称能覆盖整份清单，最后落到单题路径：一次只取 8 个知识点，
26 条里 11 条被判成「课程中没有找到依据」，其中 9 条其实在笔记或课件里讲得很清楚。

这里的用例锁住修好之后的行为：
- 有总结/整理意图 + ≥5 条短条目 → 逐条检索、逐条作答，顺序与原编号不变；
- 同样的编号没有这个意图、作业页头/选项、病例小问 → 一律保持原来的单题/作业路径；
- 只有课件上有依据的条目要能作答（旧页码映射失效时走全课件兜底选页）；
- 某一条真的没有依据时只说这一条这次没检索到，不说整门课没讲过；
- 每条一张卡、标题短且一致；模型自己写的 Markdown 标题压成加粗行，不打乱层级。

课件、录音、模型全部是假的，不读写任何真实课程数据。
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path

from lecture_analyzer.asr.base import Segment
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.knowledge import CourseMemory, ResolvedIntegration, ResolvedKP
from lecture_analyzer.library import Library, PageRef
from lecture_analyzer.llm import Usage
from lecture_analyzer.materials import MaterialStore
from lecture_analyzer.pipeline import qa as qa_module
from lecture_analyzer.pipeline.qa import answer_question, preview_homework
from lecture_analyzer.pipeline.qa_questions import (
    detect_homework,
    detect_topic_outline,
    topic_title,
)
from lecture_analyzer.pipeline.qa_export import render_qa_markdown
from lecture_analyzer.qa_attachments import StoredAttachment
from lecture_analyzer.schemas import KnowledgePointNote, LectureNotes, PageDigest

from .conftest import FakeProvider, make_profile

# 8 页课件：第 5 页的标题正好是第 5 条要点，第 4 页对应第 4 条；这两条故意不给知识点，
# 只能靠课件选页拿到依据（对应现场「新课件导入后旧页码全失效」）。
TOPIC_PAGES = {
    1: ("发酵的概念", "发酵是指利用微生物在厌氧或好氧条件下代谢生成目标产物的过程。"),
    2: ("发酵的类型", "按供氧分好氧发酵与厌氧发酵；按产物分酒精发酵、乳酸发酵、柠檬酸发酵。"),
    3: ("发酵动力学", "发酵动力学研究菌体生长、产物生成与底物消耗的速率关系，常用比生长速率 μ 表示。"),
    4: ("固定化细胞", "固定化细胞把细胞包埋在海藻酸钠等载体中，可重复使用并提高产物得率。"),
    5: ("柠檬酸发酵的菌种", "柠檬酸发酵常用黑曲霉，能在高糖、低 pH 条件下积累柠檬酸。"),
    6: ("发酵罐", "机械搅拌通风发酵罐由罐体、搅拌器、挡板、空气分布器组成。"),
    7: ("补料分批发酵", "补料分批发酵在培养过程中分批补加营养物，解除底物抑制。"),
    8: ("灭菌与染菌", "培养基灭菌常用湿热灭菌，染菌后需排查空气过滤与管路死角。"),
}

# 26 条短要点：与现场附件同形（纯编号 + 短语，中位数远小于 12 字）。
TOPIC_ITEMS = [
    "发酵的概念", "发酵的类型", "发酵动力学", "固定化细胞", "柠檬酸发酵的菌种",
    "抗菌肽的实验设计", "发酵培养基的配制", "灭菌与染菌", "发酵罐的结构",
    "补料分批发酵", "发酵过程的溶氧控制", "发酵过程的 pH 控制", "温度对发酵的影响",
    "发酵尾气的分析", "菌体浓度的测定", "产物提取的膜分离", "发酵的放大",
    "连续发酵", "分批发酵", "高密度培养", "代谢流分析", "发酵的染菌判断",
    "发酵的补料策略", "发酵的比生长速率", "发酵的产物抑制", "发酵的下游处理",
]

# 检索模型对每条要点选中的知识点：第 4、5 条故意留空（只有课件上有），第 6 条课程里确实没有。
TOPIC_KEYS = {index: [((index - 1) % 3) + 1] for index in range(1, len(TOPIC_ITEMS) + 1)}
TOPIC_KEYS[4] = []
TOPIC_KEYS[5] = []
TOPIC_KEYS[6] = []

LECTURE_KPS = [(1, "发酵的概念"), (2, "发酵的类型"), (3, "发酵动力学")]

TOPIC_INTENT = "按照这个总结知识点，只用课程内容"


def _seed_topic_course(library: Library, media: Path):
    """一门「发酵工程」课：8 页课件 + 一讲 3 个知识点，笔记里记的课件页已经不存在（旧页码）。"""
    course = library.add_course("发酵工程", CourseSettings(subject="发酵工程"))
    library.update_course(course.id, slides="provided", exam_plan="skipped")
    store = MaterialStore(library)
    material = store.add(course, "slides", "发酵工程课件.pptx", "test")
    store.save_pages(material.id, [
        PageDigest(page_no=page_no, title=title, content_md=f"{title}：{content}", terms=[])
        for page_no, (title, content) in TOPIC_PAGES.items()
    ])
    lecture = library.add_lecture(course, 1, [media], title="发酵工程总论")
    library.replace_segments(lecture.id, [
        Segment(0, 1000, "今天讲发酵。"),
        Segment(1000, 2000, "发酵是指在厌氧或好氧条件下利用微生物生成目标产物。"),
        Segment(2000, 3000, "发酵按供氧分为好氧发酵和厌氧发酵。"),
        Segment(3000, 4000, "发酵动力学研究菌体生长与产物生成的速率关系。"),
    ])
    notes = [
        KnowledgePointNote(
            name=name, summary_md=f"{name}：{TOPIC_PAGES[key][1]}", slide_pages=[1],
            segment_ids=[key + 1], minutes=2.0,
        )
        for key, name in LECTURE_KPS
    ]
    library.save_notes(lecture.id, LectureNotes(
        title="发酵工程总论", outline=[name for _, name in LECTURE_KPS], knowledge_points=notes,
        examples=[], homework=[], signals=[],
    ), "fake", "fake", pages=[PageRef(material.id, 99)])  # 旧页码：现在这份课件没有第 99 页
    CourseMemory(library).apply(course, lecture.id, ResolvedIntegration(
        kps=[ResolvedKP(note_index=i, key=key, is_new=True, name=name, chapter="发酵工程",
                        aliases=[], role="first", minutes=2.0)
             for i, (key, name) in enumerate(LECTURE_KPS, start=1)],
        signal_keys=[], references=[],
    ))
    return course


def _attachment(path: Path, course_id: int, text: str, name: str = "复习要点.txt") -> StoredAttachment:
    path.write_text(text, encoding="utf-8")
    return StoredAttachment(id="b" * 24, course_id=course_id, name=name, size=path.stat().st_size,
                            mime="text/plain", suffix=".txt", path=path, created_at="2026-12-13T00:00:00")


def _numbered(items) -> str:
    return "\n".join(f"{index}. {item}" for index, item in enumerate(items, start=1))


class TopicProvider(FakeProvider):
    """假的逐条模型：按 T/Q 编号回知识点，按「第 N 条 / 第 N 题」逐条作答并引用本条可引用的编号。"""

    def __init__(self, keys: dict[int, list[int]], *, headings: dict[int, str] | None = None):
        super().__init__([], make_profile(name="fake"))
        self.keys = keys
        self.headings = headings or {}
        self.retrieve_calls = 0
        self.answer_calls = 0
        self.lock = threading.Lock()

    def _complete(self, parts, *, system, schema, effort, max_tokens):
        self.calls.append({"parts": list(parts), "system": system, "schema": schema})
        text = parts[0].text
        if schema is not None and schema.__name__ == "QARetrievalBatch":
            self.retrieve_calls += 1
            indexes = [int(value) for value in re.findall(r"^[TQ](\d+)：", text, re.M)]
            return json.dumps({"questions": [
                {"index": index, "knowledge_points": [f"K{key}" for key in self.keys.get(index, [])],
                 "lectures": []}
                for index in indexes
            ]}, ensure_ascii=False), Usage(input_tokens=10, output_tokens=5)
        if schema is not None and schema.__name__ == "QAAnswerBatch":
            self.answer_calls += 1
            answers = []
            for block in re.split(r"(?=^### 第 \d+ [条题])", text, flags=re.M):
                match = re.search(r"^### 第 (\d+) [条题]", block, re.M)
                if match is None:
                    continue
                index = int(match.group(1))
                allowed = re.findall(
                    r"\[([QMPENT]\d+)\]", re.split(r"本[条题]可引用编号：", block)[-1].split("\n", 1)[0])
                cite = next((eid for eid in allowed if eid.startswith("P")), allowed[0] if allowed else "")
                heading = self.headings.get(index, "")
                if cite:
                    body = f"{heading}**结论**：这一条的定义与要点 [{cite}]"
                    answers.append({"index": index, "answer_md": body, "choice": "",
                                    "basis": "course", "supplement_md": ""})
                else:
                    answers.append({"index": index, "answer_md": "这一条在本次给出的证据里没有找到依据。",
                                    "choice": "", "basis": "none", "supplement_md": ""})
            return json.dumps({"answers": answers}, ensure_ascii=False), Usage(input_tokens=10, output_tokens=5)
        raise AssertionError(f"未预期的 schema: {schema}")


def _run(m1_env, monkeypatch, provider, question: str, attachment=None, course_id=None, workers: int = 1):
    monkeypatch.setattr(qa_module, "create_provider", lambda _profile: provider)
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = library.course_by_id(course_id or m1_env.course_id)
        attachments = [attachment] if attachment is not None else []
        return answer_question(m1_env.cfg, library, course, question, report=lambda _: None,
                               attachments=attachments, workers=workers)


# ---------- 识别规则 ----------


def test_short_numbered_topics_detected_with_intent_and_order_kept():
    topics, consumed = detect_topic_outline([_numbered(TOPIC_ITEMS)], TOPIC_INTENT)
    assert consumed == [0]
    assert len(topics) == 26
    assert all(question.topic for question in topics)
    assert [question.index for question in topics] == list(range(1, 27))
    assert [question.label for question in topics] == [str(n) for n in range(1, 27)]
    assert [question.text for question in topics] == TOPIC_ITEMS  # 顺序与原文一致


def test_short_numbered_list_without_summary_intent_is_not_topics():
    # 同样的「1. …2. …」但没有总结/整理意图：不能拆成 26 条要点（否则一句「这是哪一条」会被拆散）
    assert detect_topic_outline([_numbered(TOPIC_ITEMS)], "这个附件里的第一条是什么意思") == ([], [])
    assert detect_topic_outline([_numbered(TOPIC_ITEMS)], "") == ([], [])


def test_homework_header_and_options_are_never_topics():
    homework = "一、单选题\n1、下列属于厌氧发酵的是\nA. 酒精发酵\nB. 醋酸发酵\nC. 柠檬酸发酵\nD. 青霉素发酵\n" * 3
    assert detect_topic_outline([homework], TOPIC_INTENT) == ([], [])
    long_questions = "\n".join(
        f"{index}. 请简述发酵第 {index} 阶段中微生物在不同供氧条件下的代谢途径与产物积累规律。"
        for index in range(1, 9)
    )
    assert detect_topic_outline([long_questions], TOPIC_INTENT) == ([], [])  # 条目太长：是作业题


def test_case_subquestions_are_not_split_as_topics():
    case = "\n".join([
        "患者男，45 岁，发热三天，血培养提示革兰阴性菌感染，已使用广谱抗生素。",
        "1. 诊断是什么",
        "2. 机制如何",
        "3. 治疗选什么药",
        "4. 如何调整剂量",
        "5. 禁忌有哪些",
        "6. 疗程多长",
    ])
    assert detect_topic_outline([case], "帮我总结这份病例的要点") == ([], [])


def test_topic_title_is_shortened_for_cards():
    assert topic_title("发酵的概念") == "发酵的概念"
    long_item = "柠檬酸发酵的菌种选择与黑曲霉在高糖低 pH 条件下的代谢调控机制"
    assert len(topic_title(long_item)) == 24 and topic_title(long_item).endswith("…")


# ---------- 逐条链路 ----------


def test_topic_route_runs_per_item_retrieval_and_keeps_order(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_topic_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "复习要点.txt", course.id, _numbered(TOPIC_ITEMS))
    provider = TopicProvider(TOPIC_KEYS)
    result = _run(m1_env, monkeypatch, provider, TOPIC_INTENT, attachment, course_id=course.id)

    assert result.get("topic_outline") is True and result["multi"] is True
    assert result["question_count"] == 26
    assert [item["question"] for item in result["questions"]] == TOPIC_ITEMS
    assert [item["label"] for item in result["questions"]] == [str(n) for n in range(1, 27)]
    # 逐条检索：26 条按 RETRIEVE_BATCH=20 分成两批，每条都单独回填知识点
    assert provider.retrieve_calls == 2
    assert provider.answer_calls >= 1
    first = result["questions"][0]
    assert [kp["key"] for kp in first["kps"]] == [1]
    # 每条要点都在回答输入里有自己的小块，题号不再是「第 N 题」
    answer_inputs = [call["parts"][0].text for call in provider.calls
                     if call["schema"].__name__ == "QAAnswerBatch"]
    assert answer_inputs and all("本条可引用编号：" in text for text in answer_inputs)
    assert "### 第 1 条" in answer_inputs[0]
    joined = "\n".join(answer_inputs)
    assert "### 第 20 条" in joined and "### 第 26 条" in joined
    assert "### 第 1 题" not in joined


def test_topic_preview_requires_intent_and_estimates_per_item_batches(m1_env):
    attachment = _attachment(m1_env.tmp_path / "复习要点.txt", m1_env.course_id, _numbered(TOPIC_ITEMS))

    preview = preview_homework(m1_env.cfg, [attachment], question=TOPIC_INTENT)
    assert preview["mode"] == "multi" and preview["topic_outline"] is True
    assert preview["question_count"] == 26
    assert preview["retrieve_calls"] == 2
    assert preview["answer_calls"] == 9  # 自由回答仍按每批 3 条控制上下文长度

    without_intent = preview_homework(m1_env.cfg, [attachment], question="")
    assert without_intent["mode"] == "single"
    assert without_intent["question_count"] == 0


def test_slide_only_topics_are_answerable_after_page_mapping_staled(m1_env, monkeypatch):
    """第 4、5 条没有选中任何知识点（笔记里记的课件页也已失效），但当前课件上有依据 → 必须能答。"""
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_topic_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "复习要点.txt", course.id, _numbered(TOPIC_ITEMS))
    provider = TopicProvider(TOPIC_KEYS)
    result = _run(m1_env, monkeypatch, provider, TOPIC_INTENT, attachment, course_id=course.id)
    items = {item["index"]: item for item in result["questions"]}
    expected = {4: "海藻酸钠", 5: "黑曲霉"}  # 选页用的是这一条自己的文字，不是「按这个总结知识点」
    for index, term in expected.items():
        item = items[index]
        assert item["kps"] == []
        assert item["basis"] == "course", f"第 {index} 条只有课件依据，不应被判未找到"
        first_page = next(eid for eid in item["evidence"] if eid.startswith("P"))
        assert term in (result["evidence"][first_page].get("content") or "")
    # 旧页码（第 99 页）不能被当成证据：所有 P 证据都得有正文
    page_views = [view for eid, view in result["evidence"].items() if eid.startswith("P")]
    assert page_views and all((view.get("content") or "").strip() for view in page_views)
    assert not any(view.get("page_no") == 99 for view in page_views)


def test_topic_without_any_evidence_states_only_this_item_missing(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_topic_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "复习要点.txt", course.id, _numbered(TOPIC_ITEMS))
    provider = TopicProvider(TOPIC_KEYS)
    result = _run(m1_env, monkeypatch, provider, TOPIC_INTENT, attachment, course_id=course.id)
    item = next(item for item in result["questions"] if item["index"] == 6)
    assert item["basis"] == "none"
    assert "这一条在本次给出的证据里没有找到依据" in item["answer_md"]
    assert "课程中没有找到依据" not in item["answer_md"]
    # 不能把整门课判成没有：其余条目照样有依据
    assert result["coverage"]["grounded"] >= 20
    body = result["answer_md"]
    assert "这一条在本次给出的证据里没有找到依据" in body


def test_topic_answer_headings_are_consistent_and_flattened(m1_env, monkeypatch):
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_topic_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "复习要点.txt", course.id, _numbered(TOPIC_ITEMS))
    # 第 2 条：模型自己写了三级标题（网页里会比正文还小，必须压成加粗行）
    provider = TopicProvider(TOPIC_KEYS, headings={2: "### 一、概念与分类\n"})
    result = _run(m1_env, monkeypatch, provider, TOPIC_INTENT, attachment, course_id=course.id)
    body = result["answer_md"]
    headings = re.findall(r"^### (.+)$", body, re.M)
    assert len(headings) == 26  # 每条一个小节，不多不少
    assert headings[0].startswith("1. 发酵的概念")
    assert headings[5].startswith("6. 抗菌肽的实验设计")
    assert all(len(heading) <= len("1. ") + 24 for heading in headings)
    assert "**题目**：" not in body  # 要点标题已经带着这一条本身，不再重复一行题目
    assert "### 一、概念与分类" not in body
    assert "**一、概念与分类**" in body


def test_topic_export_and_page_render_item_cards(m1_env, monkeypatch):
    from lecture_analyzer.conversations import QAStore
    from .test_web_analysis import _client

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_topic_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "复习要点.txt", course.id, _numbered(TOPIC_ITEMS))
        provider = TopicProvider(TOPIC_KEYS)
        result = _run(m1_env, monkeypatch, provider, TOPIC_INTENT, attachment, course_id=course.id)
        QAStore(library).add(course, None, 1, TOPIC_INTENT, result, ["fake"])

    markdown = render_qa_markdown("发酵工程", result, clean=True)
    assert "复习要点逐条整理" in markdown
    assert "共 26 条" in markdown
    assert "## 1. 发酵的概念" in markdown
    assert "第 1 题" not in markdown
    assert "**题目**：" not in markdown

    page = _client(m1_env).get(f"/courses/{course.id}/qa?thread=1").text
    assert "一条一条整理，26 条" in page
    assert "一共 26 条" in page
    assert "5" in page and "柠檬酸发酵的菌种" in page
    assert "这一条课里没找到" in page
    assert "看这一条的原文" not in page  # 标题里写全了的，不再放一个「看原文」


def test_ordinary_homework_still_uses_homework_route(m1_env, monkeypatch):
    """同样的意图词 + 真正的作业附件：仍然按作业题逐题作答，不会被当成复习要点。"""
    homework_text = "制药工程平时作业\n" + "\n".join([
        "1、简述发酵工程中好氧发酵与厌氧发酵的区别及各自代表产物；",
        "2、论述发酵动力学中比生长速率与产物生成速率的关系；",
        "3、说明固定化细胞与固定化酶的区别及各自的优缺点；",
        "4、发酵过程中如何控制溶氧与 pH，写出关键参数；",
        "5、简述发酵培养基灭菌的常用方法与操作要点；",
        "6、分析发酵染菌的常见原因与排查步骤；",
    ])
    homework, _consumed = detect_homework([homework_text])
    assert homework and all(not question.topic for question in homework)
    assert detect_topic_outline([homework_text], TOPIC_INTENT) == ([], [])

    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        course = _seed_topic_course(library, m1_env.media)
        attachment = _attachment(m1_env.tmp_path / "作业.txt", course.id, homework_text, name="作业.txt")
    provider = TopicProvider({index: [((index - 1) % 3) + 1] for index in range(1, 7)})
    result = _run(m1_env, monkeypatch, provider, TOPIC_INTENT, attachment, course_id=course.id)
    assert result.get("topic_outline") is None  # 走的是作业多题路径
    assert "### 第 1 题" in next(call["parts"][0].text for call in provider.calls
                               if call["schema"].__name__ == "QAAnswerBatch")


# ---------- 复核过的既有行为（这两条只锁现状，不改） ----------


def test_evidence_trim_order_stays_as_designed_in_round6():
    """证据预算裁剪顺序复核（ROUND6 §C4 已记录为取舍，不是缺陷）：

    memory.assemble 按 trim_rank 从小到大先裁，`evidence_sections` 里 Q=4 / M=3 / E=2，
    多题分支传 page_trim_rank=4，也就是「课件正文优先于转写保留」。这里锁住这个口径，
    以后若想反转让课件让位给转写，必须先改这条测试并在设计文档里写清代价。
    """
    from lecture_analyzer.pipeline.report_input import Evidence, evidence_sections

    ranks = {section.heading: section.trim_rank for section in evidence_sections(Evidence(), page_trim_rank=4)}
    assert ranks["老师原话（已与录音转写核对）"] == 4
    assert ranks["资料里的题目"] == 3
    assert ranks["课件页"] == 4
    assert ranks["课堂例题"] == 2


def test_only_square_bracket_ids_are_treated_as_evidence():
    """引用编号只认 [N1] 这种方括号写法（复核结论：不是缺陷，是既定口径）。

    浏览器里还有〔第 3 讲 12:34〕这类文字出处与 [K12] 考点编号：前者原样留在正文里、
    不计入证据编号；后者删掉，因为它不是可核对的出处。所以模型若只写这两种，
    basis 仍会判成「没有依据」——这条测试把该口径固定下来，改动它会改变「有依据」的判定。
    """
    from lecture_analyzer.pipeline.qa import clean_citations

    text, cited = clean_citations("依据见〔第 3 讲 12:34〕与 [N1]，另见 [K12]。", {"N1"})
    assert cited == ["N1"]
    assert "〔第 3 讲 12:34〕" in text
    assert "[K12]" not in text and "[N1]" in text
