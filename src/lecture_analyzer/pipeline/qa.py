"""按课程连续问答：先找出相关知识点，再由代码整理证据，最后由模型依据证据回答并用编号注明出处。

1. 检索（[steps] qa_retrieve，默认与课件匹配同一档案）：输入课程知识点目录（含别名、出现的讲、对应的资料题目）、
   各讲大纲和最近几轮对话，输出相关知识点（最多 8 个）和讲次。提问和笔记可以是不同语言，由模型按含义判断。
2. 证据（代码）：沿用考前报告的编号——原话 Q、资料题目 M、课件页 P、例题 E，另加笔记要点 N 和转写片段 T
   （知识点开始讲的地方，带时间）。限定某一讲时只用这一讲的内容，不用资料题目。
3. 回答（[steps] qa，默认 Claude）：一律用中文回答（用外语提问也一样），只写证据编号；代码去掉不存在的编号，
   结果里只保留回答引用的证据，网页按编号显示出处（原话跳到录音的时间点、课件页弹出页面图片）。
4. 附件：学生随问题上传的图片、PDF、Word、PPT、文本，在代码里展开成 F 编号的文字和页面图片，
   和课程证据一起交给模型；附件只是问题材料，不是老师讲的内容。
"""

from __future__ import annotations

import contextvars
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..asr.base import Segment
from ..config import AppConfig, ConfigError
from ..conversations import QATurn, remembered
from ..exam_plans import QUESTION_TYPES, ExamPlan, ExamPlanStore, normalize_plan_types, normalize_type, plan_block
from ..knowledge import CourseMemory, KnowledgePoint, LectureCache
from ..library import Course, Lecture, Library, LibraryError
from ..llm import (
    HarnessChannel,
    ImagePart,
    LLMError,
    ModelProfile,
    Part,
    TextPart,
    Usage,
    billed_profile,
    create_provider,
    fallback_metadata,
)
from ..llm.harness import DEFAULT_MAX_CONCURRENCY, HarnessCancelled
from ..llm.harness.guards import session_prefix_hash
from ..llm.harness.workspace import (
    SCOPED_WORKSPACE_HINT,
    WORKSPACE_CANDIDATES_NOTE,
    WORKSPACE_HINT,
    sanitize_workspace_hints,
    wrap_workspace_hint,
)
from ..parallel import STOP_MESSAGE, ParallelStopped, run_ordered
from ..prompts import load_prompt
from ..qa_attachments import AttachmentContent, StoredAttachment, read_attachments
from ..schemas import PageDigestBatch, QAAnswer, QAAnswerBatch, QARetrieval, QARetrievalBatch
from ..textnorm import normalize_zh, split_code, strip_foreign_asides
from ..timecode import format_ms
from .extract import instructions_block
from .integrate import parse_key
from .materials import MaterialHit, material_hits
from .memory import Item, Section, assemble, input_budget, snippet, trimmed_note
from .qa_questions import (
    IMAGE_PLACEHOLDER,
    Question,
    _section_prefix,
    detect_homework,
    detect_topic_outline,
    split_homework_questions,
    topic_title,
)
from .report import normalize_id
from .report_input import Evidence, build_evidence, build_multi_evidence, evidence_items, evidence_sections
from .review import kp_priority
from .review_types import resolve_target_types
from .scoring import KPScore, Scope, Scoring, score_course

Report = Callable[[str], None]
MAX_KPS = 8
MAX_LECTURES = 3
MAX_APPEARANCES = 3  # 每个知识点最多取几讲的笔记和转写
HISTORY_TURNS = 3  # 追问时带上最近几轮对话
HISTORY_ANSWER_CHARS = 600  # 追问时每轮回答的摘要长度；引导思考优先取完整答案
MULTI_MISSED_CHARS = 4800  # 漏轮为逐题多题结果时，紧凑摘要的字符上限（足够覆盖约 100 道客观题）
EXCERPT_CHARS = 800  # 转写片段的长度
QA_BUDGET = 40_000  # 每次请求的输入上限（token），还受模型上下文约束
MAX_QUESTION_CHARS = 2000
# 当前处理的 QA 对话编号（job_handlers._qa 设置；answer_question 签名保持不变，避免破坏既有调用/测试桩）
_QA_THREAD: contextvars.ContextVar[int | None] = contextvars.ContextVar("lec_qa_thread", default=None)
# 多题作业：题目边界、分批和证据配额。单题路径不使用这些常量。
RETRIEVE_BATCH = 20
ANSWER_BATCH_FREE = 3
ANSWER_BATCH_CHOICE = 10
MAX_KPS_PER_QUESTION = 4
MAX_KPS_BATCH = 40
PAGE_TEXT_CHARS = 400  # 问答里每个课件页给模型看的正文长度
PAGE_TEXT_CHARS_MULTI = 400
MULTI_MAX_APPEARANCES_FREE = 2
MULTI_MAX_APPEARANCES_CHOICE = 1
MULTI_NOTE_CHARS = 450
MULTI_EXCERPT_CHARS = 600
# 问答页「引导思考」开启时追加在回答提示词末尾的指令；关闭时提示词完全不变
TUTOR_INSTRUCTIONS = """这是一次「引导思考」练习：不要一上来就给完整答案。请在 answer_md 里按顺序做到：
1. 先用一两个问题和一个提示，引导学生自己回忆相关知识点和解题方向；
2. 再点出解题思路的关键一步；
3. 最后单独一行写「---完整答案---」，在其后给出完整答案，供学生自己核对（网页会把这一段折叠起来）。
仍然遵守上面的证据编号和全中文要求；found、supplement_md 的用法不变。"""
# 启用课程工作区时追加：模型可只读查阅工作区，但引用格式与证据编号约束不变
COURSE_ONLY_INSTRUCTIONS = """【只用课程内容】学生要求所有内容必须来自课程记忆：不要使用通用知识或推断；supplement_md 必须为空；
课程内容里没有依据时直接说明「课程中没有找到依据」，不要编造。"""
# 复习要点清单（学生把一份「1. …2. …」的要点表当附件，并要求总结/整理知识点）：
# 逐条检索、逐条作答，但措辞按「条」而不是「题」；某条没检索到依据时只说这一条没找到，
# 不能断言整门课没讲过——检索范围有限，而要点表里的条目常常散在各讲里。
TOPIC_NOT_FOUND_TEXT = "这一条在本次给出的证据里没有找到依据"
TOPIC_RETRIEVE_RULE = """这是一份学生自己整理的复习要点清单，不是作业题：输入里每条以 T 开头编号（如 T3 是第 3 条），questions 里的 index 填那个整数；每一条都是一个知识点，逐条判断回答它需要哪些课程知识点（可以复用同一个知识点），不要因为它不是问句就留空；只有确实与这门课无关的条目才留空。"""
TOPIC_ANSWER_RULE = """【逐条整理要点】这是一份学生自己整理的复习要点清单（不是作业题），输入里每条以「### 第 N 条」开头，answers 里的 index 仍填那个整数 N：
- 每条只答这一条要点本身：先一句话给出结论，再按需用 2–3 个短要点展开；不合并条目、不调整顺序、不补没列出来的条目；
- 每条独立成段，不要写「课程中没有找到依据」这种对整门课的判断：只在给定的证据里找不到这一条的依据时写「这一条在本次给出的证据里没有找到依据」，并说明它可能只是这次没检索到；
- 需要分组时用不超过 8 个字的加粗短语单独成行，不要写 #、##、### 标题；
- 证据编号写在句末，只用该条「本条可引用编号」里的编号。"""
TOPIC_COURSE_ONLY_INSTRUCTIONS = """【只用课程内容】学生要求所有内容必须来自课程记忆：不要使用通用知识或推断；supplement_md 必须为空；
某一条在给定证据里没有依据时只说明「这一条在本次给出的证据里没有找到依据」，不要断言整门课没讲过，也不要编造。"""

ANSWER_STYLES = ("default", "concise", "detailed")
ANSWER_STYLE_LABELS = {"concise": "简练标准答案", "detailed": "详细讲解"}
STYLE_INSTRUCTIONS: dict[str, str] = {
    "concise": (
        "【回答风格：简练标准答案】直接给出得分要点与结论，不写客套和铺垫；"
        "选择题只写选项和 1–2 句核心依据；名词解释用 1–2 句给完整定义；"
        "简答与论述用编号分点直出关键词与核心机制，便于背诵和整理作业。"
    ),
    "detailed": (
        "【回答风格：详细讲解】先给清晰结论，再结合课程证据展开作用机制、分类对比与临床联系；"
        "选择题除说明正确项依据外，对课程里提过的干扰项简述排除理由。"
    ),
}
# 逐题作答的题型格式说明：与总复习（review_types.TYPE_FORMAT_GUIDES 是「整理复习要点」）分开维护，
# 因为学生要的是「回答这一道具体的题」，不是按题型整理整章复习材料（第八轮曾直接复用，导致选择题每题输出表格与多级小标题）。
QA_TYPE_FORMAT_GUIDES: dict[str, str] = {
    "choice": "首行写「**答案：X**」（多选写全部正确字母），紧跟 1–2 句紧扣本题课程证据的核心依据；"
              "不画表格、不写多级小标题、不逐项展开未问到的干扰项或延伸考点。",
    "judge": "首行写「**答案：对**」或「**答案：错**」，紧跟 1–2 句课程依据（判错时点明错在哪），不画表格。",
    "fill": "直接按空序给出准确填空内容（**加粗**填空词），后附 1 句课程依据。",
    "term": "用 1–2 句给完整标准定义（本质属性 + 核心特征、机制或意义），**加粗**必答关键词；"
            "有易混区别时补 1 句，不写成多点简答清单。",
    "short": "紧扣题干各小问编号分点（一般 3–6 点），每点先写**加粗**踩分关键词再用 1 句话说明；"
             "只答题目问到的内容，不堆砌未问到的延伸章节。",
    "essay": "按「**总述** → **分述**（按题干维度分点） → **小结**」组织，层次清楚、紧扣课程机制与老师强调点。",
    "calculation": "先写核心公式（LaTeX）与已知量代入，再按步骤算出结果并标明单位。",
    "case": "按「判断或诊断依据 → 机制分析 → 首选处理或用药及依据 → 禁忌与注意事项」分点作答。",
    "other": "紧扣题干问题分点给出课程依据与核心要点，不展开题干未问的无关内容。",
}
# 只有用户主动选「详细讲解」时才展开干扰项排除与易混对比
QA_TYPE_FORMAT_GUIDES_DETAILED: dict[str, str] = {
    "choice": "首行写「**答案：X**」，先给 1–2 句核心课程依据，再对课程里提过的易混概念或关键干扰项用 2–3 条短要点排除，无需强行画表。",
    "judge": "首行写「**答案：对**」或「**答案：错**」，给出课程依据，并讲清判断所依据的关键限定条件。",
}
DEFAULT_ATTACHMENT_QUESTION = "请依据课程内容回答附件中的问题"
MAX_OCR_PAGES = 12
OCR_BATCH_PAGES = 6
_COURSE_ONLY_PATTERN = re.compile(
    r"不得联网|不要联网|只用课程内容|仅用课程内容|必须从课程记忆|所有内容必须从课程|严格依照老师讲过的|"
    r"严格按(?:老师讲的|课件|课程)|只按(?:老师讲的|课件|课程)"
)
_CONCISE_STYLE_PATTERN = re.compile(
    r"简练|简洁的标准答案|标准答案|要点版|背诵版|直接给答案|简洁一点|简洁版|简明一点|简明扼要|只要要点"
)
_DETAILED_STYLE_PATTERN = re.compile(r"详细一点|详细讲解|详细说明|详细回答|展开讲|讲详细")
_SUBSET_ASK_PATTERN = re.compile(r"(?:只|仅|先)(?:需要)?(?:答|回答|做|看|检查|重答)")
_TUTOR_MARKER = re.compile(r"^\s*(?:\*\*)?[-—]{2,}\s*完整答案\s*[-—]{2,}(?:\*\*)?[:：]?\s*$",
                           re.MULTILINE)


def workspace_enabled(profile: ModelProfile | HarnessChannel) -> bool:
    """该档案在单题问答里是否启用只读课程工作区（HarnessChannel.mounts_workspace 的兼容入口）。"""
    return isinstance(profile, HarnessChannel) and profile.mounts_workspace("qa:")


def qa_system_with_workspace(
    system: str, profile: ModelProfile | HarnessChannel, workspace_mounted: bool, *,
    lecture_seq: int | None = None,
) -> str:
    """仅在问答的工作区确实挂载时追加工作区查阅说明；限定某一讲时收紧目录范围。

    第三个参数是 _workspace_mounted() 的结论，不再由档案开关单独推断（无 thread、Broker 不可达、
    同步失败或没走持久会话时都不会挂载）。
    """
    if workspace_mounted:
        hint = SCOPED_WORKSPACE_HINT.format(seq=lecture_seq) if lecture_seq is not None else WORKSPACE_HINT
        return system + wrap_workspace_hint(hint)
    return system


def _uses_persistent_qa_harness(profile: ModelProfile | HarnessChannel, has_thread: bool) -> bool:
    """问答是否走持久 Harness 会话：与 Broker 同一口径（HarnessChannel.uses_persistent_session）。"""
    return has_thread and isinstance(profile, HarnessChannel) and profile.uses_persistent_session


def _qa_turn_rules(tutor: bool, course_only: bool, answer_style: str) -> str:
    """持久会话每轮可变规则：放进本轮 user 消息，覆盖同一会话前面轮次的风格/开关快照。"""
    lines = ["【本轮作答要求（以本轮为准，覆盖此前同对话轮次的风格与开关）】"]
    lines.append(
        TUTOR_INSTRUCTIONS if tutor
        else "引导思考：关闭，直接给出完整答案（不要输出「---完整答案---」分段）。"
    )
    lines.append(
        COURSE_ONLY_INSTRUCTIONS if course_only
        else "课外补充：允许在需要时把课程内容之外的补充说明写进 supplement_md。"
    )
    lines.append(
        STYLE_INSTRUCTIONS[answer_style] if answer_style in STYLE_INSTRUCTIONS
        else "【回答风格：默认】正常结合课程证据与机制解释，不做特殊精简或额外展开要求。"
    )
    return "\n".join(lines)
# 只匹配本系统使用的证据与知识点编号前缀（Q/M/P/E/N/T/F/K），避免误删 [H1]、[B12] 等学科术语
_CITATION = re.compile(r"\[\s*([QMPENTFKqmpentfk]\s*\d+(?:\s*[,，、]\s*[QMPENTFKqmpentfk]\s*\d+)*)\s*\]")
_SEPARATORS = re.compile(r"[,，、]")
# 私用区哨兵：标出「整组引用被删掉」的位置，随后据此清掉它前面的多余空格（避免纯净版满篇「 。」「 ：」）
_STRIP_MARK = "\uE002"
# 表格单元格与行尾的收尾符：被删引用后面可能还跟着空格再是竖线/换行
_TERMINATOR = r"[ \t]*(?:[，。；：、！？）》」】｜|]|\n|$)"
_STRAY_SPACE = re.compile(r"[ \t]*\uE002+(?=" + _TERMINATOR + r")")
# 悬空引导词：只在被删引用的紧邻位置去掉「见 / 参见 / 详见」（「重组与重排的区别见 [N7]。」→「……的区别。」）。
# 后面必须是句末标点、竖线（表格分隔）或行尾；绝不对全篇做盲替换。
DANGLING_LEAD_PREFIXES = "常可多少罕意显易未预看听遇偏浅起所再会相鲜习屡仅亦得洞成偶不初频均皆"
# 单字「见」前面是成词前缀时，它是词的一部分（常见、可见、意见、罕见、偶见、不见、初见、频见、均见、皆见……），
# 不能当成悬空引导词；成词形态（详见 / 参见 / 另见）里的「见」永远是引导词，照常整个去掉。
# 网页渲染（web/rendering.py）用同一份前缀表。
_DANGLING_LEAD = re.compile(
    r"(?:详见|参见|另见|(?<![" + DANGLING_LEAD_PREFIXES + r"])见)[ \t]*\uE002+(?=" + _TERMINATOR + r")")
# 哨兵两侧都是汉字（左侧是汉字或标点）时直接合并、不留空格（「30～100 代 [N14] 基本一致」→「30～100 代基本一致」）；
# 中英/数字混排处照旧保留原有的一个空格（「约 250 bp」不动）
_MARK_BETWEEN_HANZI = re.compile(
    r"(?<=[\u4e00-\u9fff，。；：、！？）》」】])[ \t]*\uE002+[ \t]*(?=[\u4e00-\u9fff])")
# 哨兵两侧不是汉字（中英/数字混排）时：原来有空格就压成一个空格（不凭空造空格），没有就直接去掉
_STRIP_MARK_GAP = re.compile(r"([ \t]*)\uE002+([ \t]*)")
# 连排引用组：相邻的 [N1] 直接相接，或夹一个顿号/逗号或一段空格（「[N1][N1]」「[N1]、[N1]」「[N1] [N1]」都算同一组）
_CITE_RUN = re.compile(
    r"\[[QMPENTFK]\d+\](?:(?:[ \t]*[,，、][ \t]*|[ \t]+)?\[[QMPENTFK]\d+\])*"
)
# 组内逐片匹配：分隔符或一个引用编号（分隔符要保留，只删重复/超出上限的那个编号及其分隔符）
_CITE_RUN_PIECE = re.compile(r"([ \t]*[,，、][ \t]*|[ \t]+)|\[([QMPENTFK]\d+)\]")
MAX_CITE_RUN_IDS = 2  # 一组连排里最多保留的编号个数：正文里挤成一团看不出重点，只留最核心的 1–2 个


@dataclass
class QAContext:
    cfg: AppConfig
    library: Library
    course: Course
    question: str
    lecture: Lecture | None  # 限定某一讲；None 表示整门课
    history: Sequence[QATurn]  # 这段对话之前的几轮（用于检索与无会话模式的回答上下文）
    attachments: Sequence[AttachmentContent] = ()  # 学生随问题上传的附件（已展开成文字和图片）
    course_only: bool = False  # 只用课程内容，不补充通用知识
    course_only_source: str = ""  # checkbox / question
    answer_style: str = "default"  # default / concise / detailed
    answer_style_source: str = ""  # select / question
    # 完整对话：追问查题号用，也用于本机 Harness 持久会话的漏轮补齐；给模型看的仍是最近几轮
    full_history: Sequence[QATurn] = ()
    thread: int | None = None  # 对话编号；None 表示按无状态/无会话处理
    answer_fallback: dict[str, str] | None = None  # 回答阶段主档案触发拒答/额度回落时的实际备用信息

    @property
    def lectures(self) -> list[Lecture]:
        return [self.lecture] if self.lecture else self.library.lectures(self.course)


def _resolve_answer_style(explicit: str, question: str) -> tuple[str, str]:
    """决定回答风格和来源：显式选择优先；默认时只对明确短语自动识别，单题无短语保持 default。"""
    if explicit in STYLE_INSTRUCTIONS:
        return explicit, "select"
    if _CONCISE_STYLE_PATTERN.search(question):
        return "concise", "question"
    if _DETAILED_STYLE_PATTERN.search(question):
        return "detailed", "question"
    return "default", ""


def _load_homework_attachments(
    cfg: AppConfig, attachments: Sequence[StoredAttachment], report: Report, *, allow_expand: bool = True,
) -> tuple[list[AttachmentContent], list[Question], list[int]]:
    """读取附件并识别多题作业；被 12 页/2 万字截断且识出多题时，用 40 页/6 万字重读一次。"""
    work_root = cfg.data_dir / "qa_attachments" / "_work"
    contents = read_attachments(attachments, work_root, report)
    detected, consumed = detect_homework([content.text for content in contents])
    if detected and allow_expand and any(content.truncated for content in contents):
        try:
            expanded = read_attachments(attachments, work_root, report, max_pages=40, max_text_chars=60_000)
            expanded_detected, expanded_consumed = detect_homework([content.text for content in expanded])
            if expanded_detected:
                return expanded, expanded_detected, expanded_consumed
        except LibraryError as exc:  # 重读失败时保留原来的截断内容，页面仍会提示只展开了一部分
            report(f"附件重读失败，仍使用展开的一部分：{exc}")
    return contents, detected, consumed


def _is_scanned_content(content: AttachmentContent) -> bool:
    return not content.has_text and bool(content.images or content.truncated)


def _scanned_contents(contents: Sequence[AttachmentContent]) -> list[AttachmentContent]:
    """纯图/扫描件附件：还有页面图片，或因前面附件用完图片额度而被截断且没有文字。"""
    return [content for content in contents if _is_scanned_content(content)]


def _scanned_pages(contents: Sequence[AttachmentContent]) -> int:
    return sum(content.page_count for content in _scanned_contents(contents))


def _collect_ocr_pages(
    contents: Sequence[AttachmentContent],
) -> tuple[list[tuple[int, int, bytes]], set[int]]:
    """收集纯图/扫描件的页面图片（最多 MAX_OCR_PAGES 页），超限的附件标为截断。"""
    pages: list[tuple[int, int, bytes]] = []
    truncated_indices: set[int] = set()
    for att_idx, content in enumerate(contents):
        if content.has_text or not content.images:
            continue
        if content.page_count > len(content.images):
            truncated_indices.add(att_idx)
        for page_no, png in content.images:
            if len(pages) >= MAX_OCR_PAGES:
                truncated_indices.add(att_idx)
                break
            pages.append((att_idx, page_no, png))
    return pages, truncated_indices


def _run_ocr_batches(
    ctx: QAContext, profile: ModelProfile, pages: Sequence[tuple[int, int, bytes]],
    report: Report, stop: Callable[[], bool] | None,
) -> dict[tuple[int, int], str]:
    """按批调用看图档案把页面图片转写为纯文字 Markdown，用量记入 qa_ocr。"""
    subject = ctx.course.settings.subject or ctx.course.name
    system = load_prompt("qa_ocr_homework", subject=subject)
    effort = ctx.cfg.effort_for_step("page_digest")
    provider = create_provider(profile)
    texts: dict[tuple[int, int], str] = {}
    total_batches = math.ceil(len(pages) / OCR_BATCH_PAGES)
    for batch_idx, start in enumerate(range(0, len(pages), OCR_BATCH_PAGES), start=1):
        if stop is not None and stop():
            raise ParallelStopped(STOP_MESSAGE)
        batch = pages[start:start + OCR_BATCH_PAGES]
        report(f"正在识别扫描件/图片题目（{batch_idx}/{total_batches} 批）…")
        parts: list[Part] = []
        for local_no, (_att_idx, _page_no, png) in enumerate(batch, start=1):
            parts.append(TextPart(f"=== 第 {local_no} 页 ==="))
            parts.append(ImagePart(png, "image/png"))
        parts.append(TextPart(f"请逐页转写以上 {len(batch)} 页的题目原文，不要作答。"))
        try:
            result = provider.generate_structured(parts, PageDigestBatch, system=system, effort=effort)
        except LLMError as exc:
            if exc.usage != Usage():
                ctx.library.log_call(None, "qa_ocr", profile, exc.usage, course_id=ctx.course.id)
            raise
        used = billed_profile(result, profile)
        ctx.library.log_call(None, "qa_ocr", used, result.usage, course_id=ctx.course.id)
        by_local = {page.page_no: page.content_md.strip() for page in result.output.pages}
        for local_no, (att_idx, page_no, _png) in enumerate(batch, start=1):
            texts[(att_idx, page_no)] = by_local.get(local_no, "")
    return texts


def _ocr_homework_attachments(
    ctx: QAContext, attachments: Sequence[StoredAttachment], contents: Sequence[AttachmentContent],
    report: Report, *, stop: Callable[[], bool] | None = None,
) -> tuple[list[AttachmentContent], list[Question], list[int], str]:
    """扫描件/多图按需转文字拆题：单张图一律不识别；失败或不足 3 题无损退回单题路径。"""
    if _scanned_pages(contents) < 2:
        return list(contents), [], [], ""
    ocr_profile = _profile_safe(ctx.cfg, "page_digest")
    if ocr_profile is None or not ocr_profile.vision:
        return list(contents), [], [], "未配置支持看图的页面识别档案，已改按单题看图回答。"
    scanned_indices = [idx for idx, content in enumerate(contents) if _is_scanned_content(content)]
    working = list(contents)
    if any(contents[idx].page_count > len(contents[idx].images) for idx in scanned_indices):
        try:
            # 只对扫描件重读放宽上限，不让前面有字附件占光识别用的图片额度
            refreshed = read_attachments(
                [attachments[idx] for idx in scanned_indices],
                ctx.cfg.data_dir / "qa_attachments" / "_work", report,
                max_pages=MAX_OCR_PAGES, max_image_pages=MAX_OCR_PAGES,
            )
        except LibraryError:
            pass
        else:
            for idx, content in zip(scanned_indices, refreshed):
                working[idx] = content
    pages, truncated_indices = _collect_ocr_pages(working)
    if len(pages) < 2:
        return list(contents), [], [], ""
    try:
        texts = _run_ocr_batches(ctx, ocr_profile, pages, report, stop)
    except HarnessCancelled:
        raise  # 任务被取消：不能当作识别失败降级继续
    except LLMError as exc:
        report(f"图片题目识别失败，改按单题看图回答：{exc}")
        # 降级回单题路径时用默认图片上限的内容，不把放宽到 12 张的版本交给单题检索/回答
        return list(contents), [], [], "图片题目识别暂时失败，已改按单题看图回答。"
    rebuilt: list[AttachmentContent] = []
    for att_idx, content in enumerate(working):
        if content.has_text or not content.images:
            rebuilt.append(content)
            continue
        chunks = []
        for page_no, _png in content.images:
            page_text = texts.get((att_idx, page_no), "").strip()
            if not page_text:
                continue
            chunks.append(f"【第 {page_no} 页】\n{page_text}" if len(content.images) > 1 else page_text)
        joined = "\n\n".join(chunks)
        rebuilt.append(AttachmentContent(
            content.attachment, joined, content.page_count, list(content.images),
            has_text=bool(joined), truncated=content.truncated or (att_idx in truncated_indices),
        ))
    detected, consumed = detect_homework([c.text for c in rebuilt])
    if detected:
        return rebuilt, detected, consumed, ""
    # 不足 3 题退回单题时保留已识别出的文字，但图片仍按原默认上限裁剪，避免突破 MAX_IMAGE_PAGES
    fallback = [
        AttachmentContent(
            cur.attachment, cur.text or orig.text, cur.page_count, list(orig.images),
            has_text=cur.has_text, truncated=cur.truncated or orig.truncated,
        )
        for cur, orig in zip(rebuilt, contents)
    ]
    return fallback, [], [], "已识别图片文字，但未识别出至少 3 道编号题目，已改按单题回答。"


def answer_question(
    cfg: AppConfig, library: Library, course: Course, question: str, lecture: Lecture | None = None,
    history: Sequence[QATurn] = (), report: Report = print, attachments: Sequence[StoredAttachment] = (),
    tutor: bool = False, course_only: bool = False, multi: bool | None = None,
    stop: Callable[[], bool] | None = None, workers: int | None = None,
    answer_style: str = "default", question_range: str = "", ocr_multi: bool = False,
    reask_indices: Sequence[int] = (),
) -> dict[str, Any]:
    """回答一个问题，返回要存进问答记录的结果（回答、补充、用到的知识点和证据、模型）。

    多题作业在附件里识别到至少 3 道编号题目时走逐题分支；单题路径仍是一次检索、一次回答。
    reask_indices 是页内重答指定的题目全局序号：有值时按序号确定地取回原题，不再解析追问文字。
    """
    ctx = QAContext(cfg, library, course, _checked_question(question), lecture, remembered(history)[-HISTORY_TURNS:],
                    thread=_QA_THREAD.get())
    ctx.full_history = list(history)
    if lecture is not None and lecture.course_id != course.id:
        raise LibraryError(f"第 {lecture.seq} 讲不属于「{course.name}」")
    tree = _scoped_tree(ctx)
    if not tree:
        where = f"第 {lecture.seq} 讲" if lecture else f"「{course.name}」"
        raise LibraryError(f"{where}还没有整理好的内容，先处理这一讲再提问")
    detected: list[Question] = []
    consumed: list[int] = []
    ocr_used = False
    ocr_note = ""
    if attachments:
        ctx.attachments, detected, consumed = _load_homework_attachments(
            cfg, attachments, report, allow_expand=(multi is not False))
        if not detected and ocr_multi and multi is not False:
            ctx.attachments, detected, consumed, ocr_note = _ocr_homework_attachments(
                ctx, attachments, ctx.attachments, report, stop=stop)
            ocr_used = bool(detected)
        # 只有回答步骤必须能看纯图片/扫描件附件；检索档案不支持看图时在 _retrieve 中降级跳过图片、只用文字
        _require_attachment_vision(ctx.attachments, cfg.profile_for_step("qa"), "问答")
    asked_course_only = bool(_COURSE_ONLY_PATTERN.search(ctx.question))
    if course_only or asked_course_only:
        ctx.course_only = True
        # 显式勾选优先：勾了又写「不得联网」时仍按 checkbox 来源，下一轮才不会被意外取消
        ctx.course_only_source = "checkbox" if course_only else "question"
    else:
        ctx.course_only_source = ""
    ctx.answer_style, ctx.answer_style_source = _resolve_answer_style(answer_style, ctx.question)
    # 本轮带了新附件：先识别附件里的题目；识别出多道题就按新作业处理，优先于按题号追问
    if detected and multi is not False:
        selected, subset_note, filtered_from = _filter_detected_questions(detected, ctx.question, question_range)
        extra = [content for index, content in enumerate(ctx.attachments) if index not in consumed]
        return _answer_multi(
            ctx, tree, selected, report, tutor=tutor, reask=False, followup_note=subset_note,
            extra_attachments=extra, question_images=_placeholder_images(ctx, consumed, selected),
            stop=stop, workers=workers, filtered_from=filtered_from, ocr_multi=ocr_used,
        )
    # 附件是一份「1. …2. …」的复习要点清单，且学生要求总结/整理知识点：逐条检索、逐条作答。
    # 这类附件没有作业页头和选项，按作业题识别会被判掉，落到单题路径后一次只能取 8 个知识点，
    # 26 条要点里大半会被判成「课程中没有找到依据」；逐条走多题链路才每条都单独检索。
    if ctx.attachments and multi is not False:
        topics, topic_consumed = detect_topic_outline(
            [content.text for content in ctx.attachments], ctx.question)
        if topics:
            selected, subset_note, filtered_from = _filter_detected_questions(
                topics, ctx.question, question_range)
            extra = [content for index, content in enumerate(ctx.attachments) if index not in topic_consumed]
            return _answer_multi(
                ctx, tree, selected, report, tutor=tutor, reask=False, followup_note=subset_note,
                extra_attachments=extra,
                question_images=_placeholder_images(ctx, topic_consumed, selected),
                stop=stop, workers=workers, topic_outline=True, filtered_from=filtered_from,
            )
    # 没有新的多题附件时，才按题号追问上一轮的作业
    followup, followup_note = _followup_questions(ctx, reask_indices, question_range=question_range)
    if followup and multi is not False:
        return _answer_multi(
            ctx, tree, followup, report, tutor=tutor, reask=True, followup_note=followup_note,
            extra_attachments=list(ctx.attachments), stop=stop, workers=workers,
            topic_outline=_topic_mode(followup),
        )
    detected_question = split_homework_questions(ctx.question, require_header=True) if multi is not False else []
    if multi is True and not detected_question:
        raise LibraryError("没有从附件里识别出多道编号题目，请把题目分成多行，或直接在问题里粘贴")
    if detected_question:
        selected, subset_note, filtered_from = _filter_detected_questions(
            detected_question, ctx.question, question_range)
        return _answer_multi(
            ctx, tree, selected, report, tutor=tutor, reask=False, followup_note=subset_note,
            extra_attachments=list(ctx.attachments), stop=stop, workers=workers, filtered_from=filtered_from,
        )
    keys, seqs, retrieve_model, retrieval_fallback = _retrieve(ctx, tree, report)
    evidence, kps = _collect(ctx, keys, seqs, page_chars=PAGE_TEXT_CHARS, page_question=ctx.question)
    answer, answer_model, note = _answer(ctx, evidence, kps, seqs, report, tutor, course_only=ctx.course_only)
    combined_note = "；".join(part for part in (ocr_note, note) if part)
    text, cited = clean_citations(strip_foreign_asides(answer.answer_md), set(evidence.views))
    answer_md, final_answer_md = split_tutor_answer(text) if tutor else (text, "")
    # 补充内容不应引用本课证据，但保留本次证据中不存在的 [M1]/[T1] 等学科术语（只去掉本次实际证据编号及 K 编号）
    supplement_strip = set(evidence.views) | {f"K{kp.key}" for kp in kps}
    supplement_md = clean_citations(
        strip_foreign_asides(answer.supplement_md), set(), strip_only=supplement_strip
    )[0].strip()
    if ctx.course_only:
        supplement_md = ""
    result = {
        "question": ctx.question,
        "answer_md": answer_md.strip(),
        "supplement_md": supplement_md,
        "found": answer.found,
        "kps": [{"key": kp.key, "name": kp.name} for kp in kps],
        "lectures": seqs,
        "scope": {"lecture_id": lecture.id, "seq": lecture.seq} if lecture else None,
        "evidence": {eid: evidence.views[eid] for eid in cited},
        "attachments": _attachment_views(ctx),
        "models": {"retrieve": retrieve_model, "answer": answer_model},
        "note": combined_note,
    }
    if ctx.answer_fallback:
        result["fallback"] = ctx.answer_fallback
    if retrieval_fallback:
        result["retrieval_fallback"] = True
    if tutor:
        result["tutor"] = True
        result["final_answer_md"] = final_answer_md
    if ctx.course_only:
        result["course_only"] = True
        if ctx.course_only_source:
            result["course_only_source"] = ctx.course_only_source
    if ctx.answer_style != "default":
        result["answer_style"] = ctx.answer_style
        if ctx.answer_style_source:
            result["answer_style_source"] = ctx.answer_style_source
    if answer.found and not cited:
        # 模型声称找到了依据，却没有任何可核对的编号：保留回答，但让页面明确提示，不伪装成有依据。
        result["citation_ok"] = False
    return result


def split_tutor_answer(text: str) -> tuple[str, str]:
    """把引导思考的回答拆成「引导部分」和「完整答案」；没有约定标记时整段都算引导部分。"""
    match = _TUTOR_MARKER.search(text)
    if match is None:
        return text, ""
    return text[:match.start()].strip(), text[match.end():].strip()


def _checked_question(question: str) -> str:
    text = question.strip()
    if not text:
        raise LibraryError("问题不能为空")
    if len(text) > MAX_QUESTION_CHARS:
        raise LibraryError(f"问题最多 {MAX_QUESTION_CHARS} 字")
    return text


def _attachment_views(ctx: QAContext) -> list[dict[str, Any]]:
    """结果里记录附件信息；只有被截断时才写 truncated，旧记录和未截断附件保持原结构。"""
    views = []
    for content in ctx.attachments:
        view = {**content.attachment.summary(), "pages": content.page_count}
        if content.truncated:
            view["truncated"] = True
        views.append(view)
    return views


def _cn_number(text: str) -> int:
    """中文数字转整数，支持 0..999（一百二十、一百零五、二百、两、十二）。"""
    text = text.strip()
    if text.isdigit():
        return int(text)
    digits = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    if "百" in text:
        left, right = text.split("百", 1)
        hundreds = digits.get(left, 1) if left else 1
        rest = right.lstrip("零〇")
        if not rest:
            return hundreds * 100
        return hundreds * 100 + _cn_below_hundred(rest)
    return _cn_below_hundred(text)


def _cn_below_hundred(text: str) -> int:
    digits = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    if not text:
        return 0
    if "十" in text:
        tens, ones = text.split("十", 1)
        tens_value = digits.get(tens, 1) if tens else 1
        ones_value = digits.get(ones, 0) if ones else 0
        return tens_value * 10 + ones_value
    return digits.get(text, 0)


_NUM = r"(?:\d{1,3}|[一二两三四五六七八九十百零〇]+)"
_RANGE_SEP = r"(?:[-–—~～]|到|至)"
_LIST_SEP = r"(?:[、,，]|和|与|及)"
_SECTION_REF_RES = (
    re.compile(rf"([一二三四五六七八九十]+)\s*[、.．]\s*第?\s*({_NUM})\s*题"),
    re.compile(rf"(第\s*[一二三四五六七八九十\d]+\s*(?:部分|大题|节))\s*[、.．：:，,\s]*第?\s*({_NUM})\s*题"),
)
_UNIT_FOLLOW = r"(?:\s*(?:mg|ug|μg|g|kg|ml|l|mmol|mol|iu|u|mmhg|%|％|度|分|秒|小时|h|min|天|周|月|年|岁|次|例|讲|章|页|组|项|类|个))"
_NUMBER_SPEC_RES = (
    re.compile(rf"第\s*({_NUM}(?:\s*(?:{_RANGE_SEP}|{_LIST_SEP})\s*第?\s*{_NUM})*)\s*题"),
    re.compile(rf"(?<![\d第])(\d{{1,3}}(?:\s*(?:{_RANGE_SEP}|[、,，])\s*\d{{1,3}})+)\s*题"),
    # 裸范围如「1-3 请重答」：排除年份日期、小数、连缀编号和计量单位
    re.compile(
        rf"(?<![\d第.\-])(?!19\d\d[-–—]|20\d\d[-–—])(\d{{1,3}}\s*(?:[-–—~～]|到|至)\s*\d{{1,3}})"
        rf"(?!\s*[-–—~～.\d])(?!{_UNIT_FOLLOW})",
        re.IGNORECASE,
    ),
)


@dataclass(frozen=True)
class _QuestionRef:
    section: str  # 显式节号（如「二」「第一部分」）；纯数字题号时为 ""
    number: int


def _expand_number_spec(spec: str) -> list[int]:
    """把「1、5」「3、5-7、10」这样的题号串展开成整数列表。"""
    numbers: list[int] = []
    for part in re.split(_LIST_SEP, spec):
        part = part.strip()
        if not part:
            continue
        pieces = re.split(_RANGE_SEP, part)
        if len(pieces) == 2:
            low, high = _cn_number(pieces[0]), _cn_number(pieces[1])
            if 0 < low <= high <= 300 and high - low <= 100:
                numbers.extend(range(low, high + 1))
            continue
        number = _cn_number(part)
        if 0 < number <= 300:
            numbers.append(number)
    return numbers


def _question_refs_in(question: str) -> list[_QuestionRef]:
    """解析问题里的题号：列举、范围、中文数字和显式节号。"""
    refs: list[_QuestionRef] = []
    text = question
    matches: list[re.Match[str]] = []
    for pattern in _SECTION_REF_RES:
        for match in pattern.finditer(text):
            section = re.sub(r"\s+", "", match.group(1))
            refs.append(_QuestionRef(section, _cn_number(match.group(2))))
            matches.append(match)
    for match in sorted(matches, key=lambda item: item.start(), reverse=True):
        text = text[:match.start()] + " " * (match.end() - match.start()) + text[match.end():]
    for pattern in _NUMBER_SPEC_RES:
        for match in pattern.finditer(text):
            refs.extend(_QuestionRef("", number) for number in _expand_number_spec(match.group(1)))
    unique: list[_QuestionRef] = []
    for ref in refs:
        if ref.number > 0 and ref not in unique:
            unique.append(ref)
    return unique


def _question_numbers_in(question: str) -> list[int]:
    """问题里明确提到的题号；支持第 9 题、第九题、9、10 题、9-12 题。"""
    return sorted({ref.number for ref in _question_refs_in(question)})


_ATTACHMENT_PREFIX = re.compile(r"^\d+-")


def label_base(label: object) -> str:
    """题目显示编号去掉多附件时的「2-」附件前缀（「2-一、1」→「一、1」，「2-1」→「1」）。"""
    return _ATTACHMENT_PREFIX.sub("", str(label or ""))


def _label_matches_section(label: object, section: str, number: int) -> bool:
    text = label_base(label)  # 多附件作业的 label 带「2-」前缀，按原始显示编号比较
    return text in (f"{section}、{number}", f"{section} {number}") or (
        text.startswith(f"{section}、") and text[len(section) + 1:] == str(number)
    )


def _label_matches_number(label: object, number: int) -> bool:
    text = str(label or "")
    base = label_base(text)
    return (text == str(number) or base == str(number)
            or text.endswith((f"、{number}", f" {number}", f"-{number}"))
            or base.endswith((f"、{number}", f" {number}")))


def _section_of_label(label: str) -> str:
    """显示编号里的节号；兼容带附件前缀的「2-一、1」，没有节号时返回空串。"""
    base = label_base(label)
    return base.split("、")[0] if "、" in base else ""


def _followup_note(number: int, chosen_label: str, other_section: str) -> str:
    example = other_section or _section_of_label(chosen_label)
    if not example:
        # 多附件无节重号（如「1-3」与「2-3」）：「2-3」在追问里会被当成 2..3 范围，引导用户点卡片按钮重答
        return (
            f"多份附件均有第 {number} 题，已按全文顺序定位到第 {number} 题（{chosen_label}）；"
            f"如需重答其他附件对应的题目，请展开对应题卡片点击「重答这道题」。"
        )
    return (
        f"本次作业分节重新编号，已按全文顺序定位到第 {number} 题（{chosen_label}）；"
        f"如需其他节的第 {number} 题，请写明如「{example}、第 {number} 题」。"
    )


_RANGE_LIST_SEP = re.compile(r"[,，、;；]|和|与|及")
_RANGE_SPACE = re.compile(rf"\s*({_RANGE_SEP})\s*")  # 范围符号两侧的空格不影响切分：「1 - 5」＝「1-5」
_CN_SECTION_ONLY = re.compile(r"^[一二三四五六七八九十]+$")
_RANGE_PART_ONLY = re.compile(r"^第\s*[一二三四五六七八九十\d]+\s*(?:部分|大题|节)$")
_RANGE_SECTION = re.compile(
    rf"^(?:(?P<cn>[一二三四五六七八九十]+)\s*[、.．]\s*"
    rf"|(?P<part>第\s*[一二三四五六七八九十\d]+\s*(?:部分|大题|节))\s*[、.．：:，,\s]*)"
    rf"(?P<rest>.*)$",
    re.DOTALL,
)


def _parse_range_refs(spec: str) -> list[_QuestionRef]:
    """解析范围输入框里的题号：1-10、15、第 9 题、二、1-3、二、1、3、第一部分、2 都支持。

    先按列表分隔符切分（范围符号两侧允许空格），后续题号继承最近一次显式节号；
    题号本身复用 `_expand_number_spec`，不另写一套解析。
    """
    text = _RANGE_SPACE.sub(r"\1", spec.strip())
    if not text:
        return []
    parts = [part.strip() for part in _RANGE_LIST_SEP.split(text)]
    parts = [part for part in parts if part]
    refs: list[_QuestionRef] = []
    section = ""
    for position, segment in enumerate(parts):
        # 纯节号（「二」「第一部分」）：后面还有题号时才当节标题，否则当作中文题号
        if position < len(parts) - 1 and (_CN_SECTION_ONLY.match(segment)
                                          or _RANGE_PART_ONLY.match(segment)):
            section = re.sub(r"\s+", "", segment)
            continue
        match = _RANGE_SECTION.match(segment)
        if match is not None:
            section = re.sub(r"\s+", "", match.group("cn") or match.group("part") or "")
            segment = match.group("rest").strip()
            if not segment:
                continue
        segment = re.sub(r"[第题]", "", segment).strip()
        refs.extend(_QuestionRef(section, number) for number in _expand_number_spec(segment))
    unique: list[_QuestionRef] = []
    for ref in refs:
        if ref.number > 0 and ref not in unique:
            unique.append(ref)
    return unique


def _select_questions_by_refs(
    questions: Sequence[Question], refs: Sequence[_QuestionRef],
) -> tuple[list[Question], str]:
    """按解析出的题号引用从题目列表筛选，多节重号时按全局序号定位并生成说明。"""
    by_index = {question.index: question for question in questions}
    selected: list[Question] = []
    note = ""
    for ref in refs:
        if ref.section:
            selected.extend(
                q for q in questions if _label_matches_section(q.label, ref.section, ref.number)
            )
            continue
        matches = [q for q in questions if _label_matches_number(q.label, ref.number)]
        if len(matches) == 1:
            selected.append(matches[0])
        elif len(matches) > 1:
            chosen = by_index.get(ref.number)
            if chosen is not None:
                selected.append(chosen)
                chosen_label = str(chosen.label or ref.number)
                other_section = next(
                    (_section_of_label(q.label) for q in matches
                     if q.label != chosen_label and _section_of_label(q.label)),
                    "",
                )
                note = _followup_note(ref.number, chosen_label, other_section)
        elif ref.number in by_index:
            selected.append(by_index[ref.number])
    unique: list[Question] = []
    seen: set[int] = set()
    for question in selected:
        if question.index not in seen:
            seen.add(question.index)
            unique.append(question)
    return unique, note


def _filter_detected_questions(
    detected: Sequence[Question], question: str, question_range: str,
) -> tuple[list[Question], str, int | None]:
    """新作业按范围过滤：显式 range 优先；未填 range 时只在问题明确写「只答第 X 题」时截取子集。"""
    spec = question_range.strip()
    if spec:
        refs = _parse_range_refs(spec)
        selected, note = _select_questions_by_refs(detected, refs) if refs else ([], "")
        if not selected:
            raise LibraryError("指定的题号范围没有匹配到附件里的题目，请检查题号（例如 1-10、15 或 二、3）")
        filtered_from = len(detected) if len(selected) < len(detected) else None
        return selected, note, filtered_from
    if _SUBSET_ASK_PATTERN.search(question):
        refs = _question_refs_in(question)
        if refs:
            selected, note = _select_questions_by_refs(detected, refs)
            if selected and len(selected) < len(detected):
                return selected, note, len(detected)
    return list(detected), "", None


def _profile_safe(cfg: AppConfig, step: str) -> ModelProfile | None:
    try:
        return cfg.profile_for_step(step)
    except ConfigError:
        return None


def _estimate_multi_cost(
    retrieve_profile: ModelProfile | None, answer_profile: ModelProfile | None,
    retrieve_calls: int, batches: Sequence[Sequence[Question]], *, answer_style: str = "default",
) -> tuple[float | None, float | None, str]:
    """按经验 token 区间估算多题费用（美元），并说明这一步钱花在哪里。

    cost_scope 取值：harness_only（检索与回答都走本机订阅额度）、all（两步都是已填单价的 API）、
    api_only（一步 Harness + 一步已填单价的 API，只算 API 那一步）、unpriced（有 API 档案没填单价）。
    输出 token 按 R9-1 收紧后的选择题规模估算，并随回答风格缩放。
    """
    if retrieve_profile is None or answer_profile is None:
        return None, None, "unpriced"
    choice_batches = sum(1 for batch in batches if batch and batch[0].is_choice)
    free_batches = len(batches) - choice_batches
    scale = 0.7 if answer_style == "concise" else (1.5 if answer_style == "detailed" else 1.0)
    a_low = answer_profile.estimate_cost(Usage(
        10_000 * choice_batches + 12_000 * free_batches,
        int((800 * choice_batches + 2_200 * free_batches) * scale)))
    a_high = answer_profile.estimate_cost(Usage(
        16_000 * choice_batches + 18_000 * free_batches,
        int((1_600 * choice_batches + 3_600 * free_batches) * scale)))
    r_low = retrieve_profile.estimate_cost(Usage(12_000 * retrieve_calls, 500 * retrieve_calls))
    r_high = retrieve_profile.estimate_cost(Usage(18_000 * retrieve_calls, 1_200 * retrieve_calls))
    retrieve_harness = retrieve_profile.is_harness
    answer_harness = answer_profile.is_harness
    api_low = [value for value, harness in ((r_low, retrieve_harness), (a_low, answer_harness)) if not harness]
    api_high = [value for value, harness in ((r_high, retrieve_harness), (a_high, answer_harness)) if not harness]
    if any(value is None for value in [*api_low, *api_high]):
        return None, None, "unpriced"
    low = round(sum(value for value in api_low if value is not None), 2)
    high = round(sum(value for value in api_high if value is not None), 2)
    if retrieve_harness and answer_harness:
        return None, None, "harness_only"
    return low, high, "api_only" if (retrieve_harness or answer_harness) else "all"


def _harness_conc(profile: ModelProfile | None) -> int | None:
    if profile is None or not profile.is_harness:
        return None
    raw = profile.options.get("max_concurrency", DEFAULT_MAX_CONCURRENCY)
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_MAX_CONCURRENCY


def preview_homework(
    cfg: AppConfig, attachments: Sequence[StoredAttachment], question_range: str = "",
    answer_style: str = "default", question: str = "",
) -> dict[str, Any]:
    """提交前只读预览：本机拆题、计算预计调用批次数与粗略费用，不调用任何模型。"""
    if not attachments:
        return {"mode": "single", "question_count": 0}
    contents, detected, _consumed = _load_homework_attachments(cfg, attachments, lambda _msg: None)
    topics, _topic_consumed = detect_topic_outline([content.text for content in contents], question)
    topic_outline = bool(topics) and not detected
    if topic_outline:
        detected = topics
    retrieve_profile = _profile_safe(cfg, "qa_retrieve")
    answer_profile = _profile_safe(cfg, "qa")
    truncated = any(content.truncated for content in contents)
    retrieve_is_harness = bool(retrieve_profile and retrieve_profile.is_harness)
    answer_is_harness = bool(answer_profile and answer_profile.is_harness)
    answer_concurrency = _harness_conc(answer_profile)
    if detected:
        range_error = ""
        selected = list(detected)
        if question_range.strip():
            refs = _parse_range_refs(question_range)
            picked, _note = _select_questions_by_refs(detected, refs) if refs else ([], "")
            if picked:
                selected = picked
            else:
                range_error = "指定的题号范围没有匹配到题目（例如 1-10、15 或 二、3）"
        batches = _answer_batches(selected)
        retrieve_calls = math.ceil(len(selected) / RETRIEVE_BATCH)
        choice_count = sum(1 for question in selected if question.is_choice)
        low_usd, high_usd, cost_scope = _estimate_multi_cost(
            retrieve_profile, answer_profile, retrieve_calls, batches, answer_style=answer_style)
        return {
            "mode": "multi",
            "topic_outline": topic_outline,
            "question_count": len(detected),
            "selected_count": len(selected),
            "choice_count": choice_count,
            "free_count": len(selected) - choice_count,
            "retrieve_calls": retrieve_calls,
            "answer_calls": len(batches),
            "retrieve_model": retrieve_profile.model if retrieve_profile else "",
            "answer_model": answer_profile.model if answer_profile else "",
            "retrieve_is_harness": retrieve_is_harness,
            "answer_is_harness": answer_is_harness,
            "answer_concurrency": answer_concurrency,
            "cost_low_usd": low_usd,
            "cost_high_usd": high_usd,
            "cost_scope": cost_scope,
            "truncated": truncated,
            "range_error": range_error,
        }
    scanned_pages = _scanned_pages(contents)
    if scanned_pages >= 2:
        ocr_profile = _profile_safe(cfg, "page_digest")
        ocr_pages = min(scanned_pages, MAX_OCR_PAGES)
        return {
            "mode": "scanned",
            "question_count": 0,
            "scanned_pages": scanned_pages,
            "ocr_pages": ocr_pages,
            "ocr_calls": math.ceil(ocr_pages / 6),
            "ocr_model": ocr_profile.model if ocr_profile else "",
            "ocr_available": bool(ocr_profile and ocr_profile.vision),
            "truncated": truncated or scanned_pages > MAX_OCR_PAGES,
        }
    return {
        "mode": "single",
        "question_count": 0,
        "retrieve_calls": 1,
        "answer_calls": 1,
        "retrieve_is_harness": retrieve_is_harness,
        "answer_is_harness": answer_is_harness,
        "answer_concurrency": answer_concurrency,
        "truncated": truncated,
    }


def current_homework_items(results: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """收集当前作业的题目：倒序看到最近一条「非追问的多题轮」就止步，较新的轮次优先。

    只答部分题（本轮不到 3 题）时同样要止步，否则追问会越过本轮捞到旧作业的题。
    页内重答也复用这里，保证「当前作业」的定义只有一处。
    """
    merged: dict[int, dict[str, Any]] = {}
    for result in reversed(list(results)):
        saved = result.get("questions")
        if not isinstance(saved, list) or not saved:
            continue
        for item in saved:
            if not isinstance(item, dict):
                continue
            try:
                index = int(item.get("index"))
            except (TypeError, ValueError):
                continue
            merged.setdefault(index, item)  # 较新的轮次优先
        if not result.get("reask"):
            break
    return [merged[index] for index in sorted(merged)]


def _followup_questions(
    ctx: QAContext, indices: Sequence[int] = (), *, question_range: str = "",
) -> tuple[list[Question], str]:
    """追问提到题号时，从完整历史里的多题记录取回这些题。

    倒序遍历完整对话（不受给模型看的最近 3 轮限制），在最近一条非追问的多题记录处止步，
    避免跨过新上传的作业去捞旧作业的题。indices 是页内重答传下来的全局序号：命中时
    直接按序号定位，不再依赖自然语言解析；未传 indices 时优先看显式 question_range，
    再退回解析追问里的自然语言题号。多节重号时按全局序号定位并写 followup_note。
    """
    targets = list(dict.fromkeys(int(value) for value in indices))
    spec = question_range.strip()
    if targets:
        refs: list[_QuestionRef] = []
    elif spec:
        refs = _parse_range_refs(spec)
        if not refs:
            return [], ""
    else:
        refs = _question_refs_in(ctx.question)
        if not refs:
            return [], ""
    items = current_homework_items(turn.result for turn in ctx.full_history)
    merged = {int(item["index"]): item for item in items}
    selected: list[dict[str, Any]] = []
    note = ""
    if targets:
        selected.extend(merged[index] for index in targets if index in merged)
    for ref in refs:
        if ref.section:
            matches = [item for item in merged.values()
                       if _label_matches_section(item.get("label"), ref.section, ref.number)]
            selected.extend(matches)
            continue
        matches = [item for item in merged.values() if _label_matches_number(item.get("label"), ref.number)]
        if len(matches) == 1:
            selected.append(matches[0])
        elif len(matches) > 1:
            by_global = merged.get(ref.number)
            if by_global is not None:
                selected.append(by_global)
                chosen_label = str(by_global.get("label") or ref.number)
                other_section = next(
                    (_section_of_label(str(item.get("label") or "")) for item in matches
                     if str(item.get("label")) != chosen_label and _section_of_label(str(item.get("label") or ""))),
                    "",
                )
                note = _followup_note(ref.number, chosen_label, other_section)
        elif ref.number in merged:
            selected.append(merged[ref.number])
    unique: list[dict[str, Any]] = []
    seen: set[int] = set()
    for item in selected:
        index = int(item["index"])
        if index not in seen:
            seen.add(index)
            unique.append(item)
    questions = [
        Question(index=int(item["index"]), text=str(item.get("question", "")),
                 is_choice=bool(item.get("is_choice", False)), label=str(item.get("label") or ""),
                 shared=str(item.get("shared") or ""), question_type=str(item.get("question_type") or ""),
                 topic=bool(item.get("topic", False)))
        for item in unique
    ]
    return questions, note


def _normalize_ref(text: str) -> str:
    """归一化证据编号（Q/M/P/E/N/T/F）或知识点编号（K），复用 report.normalize_id 与 integrate.parse_key。"""
    eid = normalize_id(text)
    if eid:
        return eid
    key = parse_key(text)
    return f"K{key}" if key is not None else ""


def _merge_cite_run(match: re.Match[str]) -> str:
    """合并一组连排引用里的重复编号，并只保留前 MAX_CITE_RUN_IDS 个。

    「[N1][T1][N1]」→「[N1][T1]」；「[N1]、[N1]」与「[N1] [N1]」→「[N1]」（重复的那个编号连它前面的分隔符一起删）；
    组里超过 2 个时后面的编号直接去掉（它们若在别处仍被引用，证据照样由别处保留）。
    """
    out: list[str] = []
    kept: list[str] = []
    separator = ""
    for piece in _CITE_RUN_PIECE.finditer(match.group(0)):
        if piece.group(1) is not None:  # 分隔符：先记下，等确定后面的编号要保留时才写出来
            separator = piece.group(1)
            continue
        eid = piece.group(2)
        if eid in kept or len(kept) >= MAX_CITE_RUN_IDS:
            continue
        out.append(f"{separator}[{eid}]")
        kept.append(eid)
        separator = ""
    return "".join(out)


def clean_citations(
    text: str, valid: set[str], *, strip_only: set[str] | None = None
) -> tuple[str, list[str]]:
    """只保留存在的证据编号，统一写成 [N2][T1] 的形式；代码段原样保护。返回（处理后的文字，引用过的编号）。

    strip_only 不为空时，仅删除落在该集合里的编号（用于补充说明，避免误删 [M1]/[T1] 等学科术语）。

    整组引用被删干净时先写入私用区哨兵，随后连同它前面的空格一起清掉：
    「即气道肌张力的问题 [N1][T1]。」→「即气道肌张力的问题。」；行尾引用则连行尾空格一起去掉。
    哨兵位置上还做两处局部清理（只在这一个位置，不碰正文其它空格与词）：悬空的「见 / 参见 / 详见」整词去掉，
    两侧都是汉字时不留空格。

    清完之后再收一遍连排组：相邻的重复编号只留一个，一组里最多留 2 个（正文里连堆编号看不出重点）。
    被去掉的编号仍计入返回的引用列表——只要模型标过，它引用的证据就不会因为展示层去重而丢失。
    """
    cited: list[str] = []

    def replace(match: re.Match[str]) -> str:
        raw_parts = _SEPARATORS.split(match.group(1))
        normalized = [_normalize_ref(part) for part in raw_parts]
        if strip_only is not None:
            if not any(eid in strip_only for eid in normalized):
                return match.group(0)
            kept = [part.strip() for part, eid in zip(raw_parts, normalized) if eid not in strip_only]
            return f"[{', '.join(kept)}]" if kept else _STRIP_MARK
        kept_ids = [eid for eid in normalized if eid in valid]
        cited.extend(kept_ids)
        return "".join(f"[{eid}]" for eid in kept_ids) if kept_ids else _STRIP_MARK

    pieces: list[str] = []
    for part, is_code in split_code(text):
        if is_code:
            pieces.append(part)
            continue
        cleaned = _CITATION.sub(replace, part)
        if _STRIP_MARK in cleaned:
            cleaned = _DANGLING_LEAD.sub("", cleaned)
            cleaned = _MARK_BETWEEN_HANZI.sub("", cleaned)
            cleaned = _STRAY_SPACE.sub("", cleaned)
            # 剩下的哨兵：左侧原本有空格就压成一个空格，否则直接去掉（不凭空造空格）
            cleaned = _STRIP_MARK_GAP.sub(lambda match: " " if match.group(1) else "", cleaned)
        pieces.append(_CITE_RUN.sub(_merge_cite_run, cleaned))
    return "".join(pieces), list(dict.fromkeys(cited))


# ---------- 检索 ----------


def _scoped_tree(ctx: QAContext) -> list[KnowledgePoint]:
    tree = CourseMemory(ctx.library).tree(ctx.course)
    if ctx.lecture is None:
        return tree
    return [kp for kp in tree if any(a.lecture_id == ctx.lecture.id for a in kp.appearances)]


def _retrieve(ctx: QAContext, tree: list[KnowledgePoint], report: Report) -> tuple[list[int], list[int], str, bool]:
    """返回（相关知识点的 K 编号，针对整讲提问时的讲次，模型型号，是否走了词法兜底）。

    只保留范围内存在的编号；检索调用失败时用问题里的知识点名称兜底，其余异常照常抛出。
    """
    profile = ctx.cfg.profile_for_step("qa_retrieve")
    system = _prompt(ctx, "qa_retrieve")
    ask = f"学生的问题：{ctx.question}"
    hits = {} if ctx.lecture else material_hits(ctx.library, ctx.course)
    scope = Scope(frozenset({ctx.lecture.id}), frozenset()) if ctx.lecture else Scope()
    scored = score_course(ctx.library, ctx.course, ctx.cfg.scoring, scope).by_key()
    sections = [
        Section("提问范围", [Item(_scope_text(ctx))]),
        Section("最近几轮对话", _history_items(ctx.history, HISTORY_ANSWER_CHARS), trim_rank=2),
    ]
    attachment_items = _attachment_items(ctx.attachments, full=False, vision=profile.vision)
    if attachment_items:
        sections.append(Section("学生上传的附件", attachment_items, trim_rank=3))
    sections += [
        _catalog_section(ctx, tree, hits, scored),
        Section("各讲大纲", [Item(line) for line in _outlines(ctx, ctx.lectures)], trim_rank=1),
    ]
    assembled = assemble(sections, _attachment_budget(profile, ctx.attachments), profile,
                         fixed_chars=len(system) + len(ask))
    report("正在查找和问题相关的知识点…")
    try:
        result = create_provider(profile).generate_structured(
            _request_parts(assembled.text, ask, ctx.attachments, profile.vision), QARetrieval, system=system,
            effort=ctx.cfg.effort_for_step("qa_retrieve"),
        )
    except HarnessCancelled:
        raise  # 被取消/重置：不得按检索失败做词法兜底，直接向上传播
    except LLMError as exc:
        if exc.usage != Usage():
            ctx.library.log_call(None, "qa_retrieve", profile, exc.usage, course_id=ctx.course.id)
        keys = _lexical_fallback(tree, ctx.question, scored)
        if not keys:  # 没有任何词法命中时不硬凑：保留原来的失败，让用户重新提问
            raise
        report(f"检索模型不可用（{type(exc).__name__}: {exc}），改用问题中的知识点名称查找")
        in_scope = {lecture.seq for lecture in ctx.lectures}
        seqs = [seq for seq in sorted(_lecture_seqs_in_question(ctx.question)) if seq in in_scope]
        return keys, seqs[:MAX_LECTURES], profile.model, True
    used = billed_profile(result, profile)  # 主模型拒答时由备用档案接手
    ctx.library.log_call(None, "qa_retrieve", used, result.usage, course_id=ctx.course.id)
    valid = {kp.key for kp in tree}
    parsed = dict.fromkeys(parse_key(text) for text in result.output.knowledge_points)
    keys = [key for key in parsed if key is not None and key in valid]
    in_scope = {lecture.seq for lecture in ctx.lectures}
    seqs = [seq for seq in dict.fromkeys(result.output.lectures) if seq in in_scope]
    return keys[:MAX_KPS], seqs[:MAX_LECTURES], used.model, False


def _lecture_seqs_in_question(question: str) -> set[int]:
    """问题里明确写出的讲次，如「第 3 讲」「第八讲」；供目录排序和检索兜底共用。"""
    return {
        _cn_number(value)
        for value in re.findall(r"第\s*(\d{1,3}|[一二三四五六七八九十百]+)\s*讲", question)
        if _cn_number(value) > 0
    }


def _lexical_fallback(
    tree: Sequence[KnowledgePoint], question: str, scored: dict[int, KPScore], limit: int = MAX_KPS,
) -> list[int]:
    """按问题中的知识点名称/别名找候选，按参考分、最早讲次、K 编号排序。"""
    normalized = normalize_zh(question)
    candidates = [kp for kp in tree if _lexically_hits(kp, normalized)]

    def sort_key(kp: KnowledgePoint) -> tuple[float, int, int]:
        item = scored.get(kp.key)
        score = item.score if item is not None else 0.0
        return (-score, min((a.seq for a in kp.appearances), default=10**6), kp.key)

    return [kp.key for kp in sorted(candidates, key=sort_key)[:limit]]


def _catalog_line(kp: KnowledgePoint, hits: Sequence[MaterialHit]) -> str:
    parts = [f"[K{kp.key}] {kp.name}", *([kp.chapter] if kp.chapter else [])]
    if kp.aliases:
        parts.append("别名：" + "、".join(kp.aliases))
    seqs = sorted({a.seq for a in kp.appearances})
    parts.append("第 " + "、".join(map(str, seqs)) + " 讲" if seqs else "课上没讲到")
    if hits:
        parts.append("资料：" + "、".join(f"「{h.material.title}」{h.item.label or f'第 {h.item.idx} 条'}"
                                          for h in hits[:3]))
    return "｜".join(parts)


def _catalog_section(
    ctx: QAContext, tree: Sequence[KnowledgePoint], hits: dict[int, list[MaterialHit]],
    scored: dict[int, KPScore], question_text: str | None = None,
) -> Section:
    """课程知识点目录；超出预算时按重要程度逐条裁掉，并在末尾注明漏列了多少个。

    目录里有 30 讲大课的全部知识点，必须可裁。词法命中、资料命中、星级高、属于提问讲次的知识点
    排在后面裁（keep 值越大越晚裁），其余按目录原顺序裁。预算够时每条都保留，输入与以前逐字一致。
    多题检索传入本批题目，让与题目词面相关的知识点不被裁掉。
    """
    text = ctx.question if question_text is None else question_text
    question = normalize_zh(text)
    lecture_seqs = _lecture_seqs_in_question(text)
    items = []
    for kp in tree:
        score = scored.get(kp.key)
        keep = 0
        if score is not None:
            keep += 10 * kp_priority(score.signals, len({a.seq for a in kp.appearances}), score.hits)
        if hits.get(kp.key):
            keep += 100
        if _lexically_hits(kp, question):
            keep += 100
        if ctx.lecture is not None and any(a.lecture_id == ctx.lecture.id for a in kp.appearances):
            keep += 20
        elif lecture_seqs and any(a.seq in lecture_seqs for a in kp.appearances):
            keep += 20
        chapter = normalize_zh(kp.chapter)
        if chapter and chapter in question:
            keep += 20
        items.append(Item(_catalog_line(kp, hits.get(kp.key, [])), short="", keep=keep))
    return Section("课程知识点", items, trim_rank=4, trim_note="（另有 {count} 个知识点未列出）")


def _lexically_hits(kp: KnowledgePoint, question: str) -> bool:
    """问题与知识点名称/别名是否有足够长的公共片段；只用于决定大目录的裁剪顺序。"""
    for name in kp.norm_names:
        if len(name) < 2:
            continue
        if name in question:
            return True
        # 中文没有空格，按连续片段找：至少 4 个字相同才算命中，避免「的」「剂量」这类过宽的匹配
        for size in range(min(len(name), 12), 3, -1):
            if any(name[start:start + size] in question for start in range(len(name) - size + 1)):
                return True
    return False


def _scope_text(ctx: QAContext) -> str:
    if ctx.lecture is None:
        return f"整门课（共 {len(ctx.lectures)} 讲）"
    return f"只限第 {ctx.lecture.seq} 讲「{ctx.lecture.title or '未命名'}」"


def _history_items(history: Sequence[QATurn], answer_chars: int) -> list[Item]:
    items = []
    for turn in history:
        kps = "、".join(f"K{kp['key']}" for kp in turn.result.get("kps", []))
        # 引导思考的完整答案单独存放在 final_answer_md；追问时它比引导语更有用，旧记录没有这一项时用 answer_md。
        answer = turn.result.get("final_answer_md") or turn.result.get("answer_md", "")
        text = f"问：{turn.question}\n答：{snippet(answer, answer_chars)}"
        items.append(Item(text + (f"\n涉及知识点：{kps}" if kps else ""), f"问：{turn.question}"))
    return items


def _summarize_multi_turn(turn: QATurn, limit: int = MULTI_MISSED_CHARS) -> str:
    """把漏掉的逐题多题轮压成「每题一行」紧凑摘要，供后续持久会话追问使用。"""
    questions = turn.result.get("questions") or []
    header = f"问：{snippet(turn.question, 100)}\n逐题结果摘要："
    compact = len(questions) > 40
    q_cap, a_cap = (16, 20) if compact else (28, 45)
    lines: list[str] = []
    used_chars = len(header)
    for item in questions:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or item.get("index") or "")
        q_head = snippet(str(item.get("question") or "").replace("\n", " "), q_cap)
        basis = str(item.get("basis") or "")
        if basis == "course":
            choice = str(item.get("choice") or "")
            ans = snippet(str(item.get("answer_md") or "").replace("\n", " "), a_cap)
            verdict = f"选{choice}（{ans}）" if choice else ans
        elif basis == "inference":
            choice = str(item.get("inferred_choice") or "")
            inf = snippet(str(item.get("inferred_md") or item.get("answer_md") or "").replace("\n", " "), a_cap)
            verdict = f"[推断]选{choice}（{inf}）" if choice else f"[推断]{inf}"
        elif basis == "error":
            verdict = "回答失败"
        else:
            verdict = "未找到依据"
        line = f"{label}. {q_head} → {verdict}"
        if used_chars + len(line) + 1 > limit:
            remaining = len(questions) - len(lines)
            if remaining > 0:
                lines.append(f"……（其余 {remaining} 题省略）")
            break
        lines.append(line)
        used_chars += len(line) + 1
    return "\n".join([header, *lines])


def _missed_history_items(missed: Sequence[QATurn]) -> list[Item]:
    items: list[Item] = []
    for turn in missed:
        questions = turn.result.get("questions")
        if isinstance(questions, list) and questions:
            items.append(Item(_summarize_multi_turn(turn), f"问：{turn.question}"))
        else:
            items.extend(_history_items([turn], HISTORY_ANSWER_CHARS))
    return items


def _missed_turns(
    ctx: QAContext, profile: ModelProfile | HarnessChannel | None = None, prefix_hash: str | None = None
) -> tuple[int | None, list[QATurn]]:
    """持久会话的漏轮补齐：返回（原生会话已看到的最后轮次，需前置注入的漏轮）。

    只有本次请求会续用记录所属的那个持久会话时才按 last_seen 补漏轮：档案名、harness 种类、
    模型、运行时指纹（C-12）、前缀哈希由 Broker 逐项比对，任一不一致都返回 None，
    调用方按「原生会话没见过历史」注入完整历史。当前档案不是持久 Harness 时根本不查询 Broker。
    无 thread（测试/兼容旧调用）、无 Broker、无会话映射时返回 (None, [])。
    """
    if ctx.thread is None or profile is None or not _uses_persistent_qa_harness(profile, True):
        return None, []
    from ..llm.harness.broker import BrokerUnavailable, client_from_env

    client = client_from_env()
    if client is None:
        return None, []
    try:
        fingerprint = profile.runtime_fingerprint()
    except Exception:  # noqa: BLE001 —— 身份算不出来就按「确认不了是同一会话」处理，注入完整历史
        return None, []
    try:
        last_seen = client.session_last_seen(
            ctx.course.id, f"qa:{ctx.thread}", prefix_hash, fingerprint,
            profile.name, profile.harness_kind, profile.model,
        )
    except BrokerUnavailable:
        return None, []
    if last_seen is None:
        return None, []
    missed = [turn for turn in remembered(ctx.full_history) if turn.id > last_seen]
    return last_seen, list(missed[-HISTORY_TURNS:])


def _outlines(ctx: QAContext, lectures: Sequence[Lecture]) -> list[str]:
    cache = LectureCache(ctx.library)
    lines = []
    for lecture in lectures:
        notes = cache.notes(lecture.id)
        title = lecture.title or (notes.title if notes else "")
        outline = "；".join(notes.outline) if notes else "（还没有笔记）"
        lines.append(f"第 {lecture.seq} 讲「{title}」：{snippet(outline, 400)}")
    return lines


# ---------- 证据 ----------


class _LectureEvidence:
    """笔记要点 N 和转写片段 T：同一讲同一个知识点只编一次号，再被引用时只关联。"""

    def __init__(self, evidence: Evidence, cache: LectureCache, excerpt_chars: int = EXCERPT_CHARS) -> None:
        self.evidence = evidence
        self.cache = cache
        self.excerpt_chars = excerpt_chars
        self.numbers: dict[tuple[str, int, int], str] = {}

    def add(self, key: int, lecture_id: int, seq: int, note_index: int, excerpt: bool) -> None:
        note = self.cache.note_kp(lecture_id, note_index)
        if note is None:
            return
        segments = self.cache.segments(lecture_id)
        self._add("N", key, (lecture_id, note_index), lambda: {
            "label": f"第{seq}讲笔记", "name": note.name, "summary_md": note.summary_md, "seq": seq,
            "lecture_id": lecture_id, "note_index": note_index, "t": self.cache.time(lecture_id, note.segment_ids)})
        ids = [i for i in note.segment_ids if 1 <= i <= len(segments)]
        if excerpt and ids:
            text, start = transcript_excerpt(segments, min(ids), self.excerpt_chars)
            self._add("T", key, (lecture_id, note_index), lambda: {
                "label": f"第{seq}讲 {format_ms(start)}", "text": text, "seq": seq, "lecture_id": lecture_id,
                "t": start})

    def _add(self, prefix: str, key: int, where: tuple[int, int], view: Callable[[], dict[str, Any]]) -> None:
        number = self.numbers.get((prefix, *where))
        if number is None:
            self.numbers[(prefix, *where)] = self.evidence.add(prefix, key, view())
        else:
            self.evidence.link(key, number)


def transcript_excerpt(segments: Sequence[Segment], first_id: int, limit: int = EXCERPT_CHARS) -> tuple[str, int]:
    """从第 first_id 句（从 1 起）的前一句开始连续取句子，到 limit 字为止；返回（文字，开始时间）。"""
    start = max(first_id - 2, 0)
    lines: list[str] = []
    total = 0
    for segment in segments[start:]:
        if lines and total + len(segment.text) > limit:
            break
        lines.append(segment.text)
        total += len(segment.text)
    return " ".join(lines), segments[start].start_ms


def _collect(
    ctx: QAContext, keys: Sequence[int], seqs: Sequence[int], *,
    page_chars: int = 0, page_question: str = "", page_fallback: bool = False,
    max_appearances: int = MAX_APPEARANCES, excerpt_chars: int = EXCERPT_CHARS,
) -> tuple[Evidence, list[KnowledgePoint]]:
    """相关知识点的证据（Q、M、P、E、N、T），以及针对整讲提问时这几讲各知识点的笔记要点。"""
    scope = Scope(frozenset({ctx.lecture.id}), frozenset()) if ctx.lecture else Scope()
    by_key = score_course(ctx.library, ctx.course, ctx.cfg.scoring, scope).by_key()
    items = [by_key[key] for key in keys if key in by_key]
    picked = Scoring([item for item in items if not item.excluded], [item for item in items if item.excluded])
    evidence = build_evidence(
        ctx.library, ctx.course, picked, scope, page_chars=page_chars, page_question=page_question,
        page_fallback=page_fallback,
    )
    _add_attachment_views(evidence, ctx)
    lecture_evidence = _LectureEvidence(evidence, LectureCache(ctx.library), excerpt_chars)
    for item in items:
        for appearance in item.kp.appearances[:max_appearances]:
            lecture_evidence.add(item.kp.key, appearance.lecture_id, appearance.seq, appearance.note_index, True)
    memory = CourseMemory(ctx.library)
    for lecture in (lecture for lecture in ctx.lectures if lecture.seq in seqs):
        # 笔记里第几个知识点 → K 编号；还没整合进课程记忆的知识点不用
        for index, key in sorted(memory.kp_keys(lecture.id).items()):
            lecture_evidence.add(key, lecture.id, lecture.seq, index, False)
    return evidence, [item.kp for item in items]


def _question_query(question: Question) -> str:
    # 复习要点：用这一条自己的文字去选课件页与题目证据，不用「按这个总结知识点」这类通用问题
    if question.topic:
        return question.text
    return f"{question.shared}\n{question.text}" if question.shared else question.text


def _topic_mode(questions: Sequence[Question]) -> bool:
    """这一批是不是复习要点清单（逐条整理知识点）：只要有一条不是要点就按作业题处理。"""
    return bool(questions) and all(question.topic for question in questions)



def _collect_multi(
    ctx: QAContext, questions: Sequence[Question], keys_by_q: dict[int, list[int]], *,
    hint_seqs: set[int] | None = None,
) -> tuple[Evidence, dict[int, list[str]], dict[int, list[str]], list[KnowledgePoint]]:
    """多题证据：按题选课件页 + 每题知识点的笔记/转写；讲次线索的 N 只在追问兜底时并入。

    返回（证据，每题可引用的 P 编号，追问讲次兜底时每题额外的 N 编号，本卷涉及的知识点）。
    """
    scope = Scope(frozenset({ctx.lecture.id}), frozenset()) if ctx.lecture else Scope()
    all_keys = list(dict.fromkeys(key for question in questions for key in keys_by_q[question.index]))
    # 只给本次题目实际涉及的知识点建证据，追问 1 题时不把全课 98 个知识点的 Q/M/E 都读一遍
    scoring_all = score_course(ctx.library, ctx.course, ctx.cfg.scoring, scope)
    by_key = {item.kp.key: item for item in [*scoring_all.ranked, *scoring_all.excluded]}
    items = [by_key[key] for key in all_keys if key in by_key]
    scoring = Scoring([item for item in items if not item.excluded], [item for item in items if item.excluded])
    by_kp = {item.kp.key: item.kp for item in items}
    queries = [(question.index, _question_query(question), keys_by_q[question.index]) for question in questions]
    evidence, pages_by_q = build_multi_evidence(
        ctx.library, ctx.course, scoring, queries, page_chars=PAGE_TEXT_CHARS_MULTI, scope=scope)
    _add_attachment_views(evidence, ctx)
    lecture_evidence = _LectureEvidence(evidence, LectureCache(ctx.library), MULTI_EXCERPT_CHARS)
    free_keys = {key for question in questions if not question.is_choice for key in keys_by_q[question.index]}
    for key in all_keys:
        knowledge = by_kp.get(key)
        if knowledge is None:
            continue
        limit = MULTI_MAX_APPEARANCES_FREE if key in free_keys else MULTI_MAX_APPEARANCES_CHOICE
        for appearance in knowledge.appearances[:limit]:
            lecture_evidence.add(key, appearance.lecture_id, appearance.seq, appearance.note_index, True)
    extra_ids = _lecture_note_fallback(ctx, questions, keys_by_q, by_kp, evidence, lecture_evidence, hint_seqs or set())
    kps = [by_kp[key] for key in all_keys if key in by_kp]
    return evidence, pages_by_q, extra_ids, kps


def _lecture_note_fallback(
    ctx: QAContext, questions: Sequence[Question], keys_by_q: dict[int, list[int]],
    by_kp: dict[int, KnowledgePoint], evidence: Evidence, lecture_evidence: _LectureEvidence,
    hint_seqs: set[int],
) -> dict[int, list[str]]:
    """追问点名某几讲、却一个该讲知识点都没选中时，把这几讲的笔记 N 并入该题可引用编号。"""
    if not hint_seqs:
        return {}
    needed = [
        question for question in questions
        if not any(
            appearance.seq in hint_seqs
            for key in keys_by_q[question.index]
            for appearance in (by_kp[key].appearances if key in by_kp else [])
        )
    ]
    if not needed:  # 所有题都已命中线索讲次：不读库、不建多余的 N
        return {}
    memory = CourseMemory(ctx.library)
    hint_keys: list[int] = []
    for lecture in (lecture for lecture in ctx.lectures if lecture.seq in hint_seqs):
        for note_index, key in sorted(memory.kp_keys(lecture.id).items()):
            lecture_evidence.add(key, lecture.id, lecture.seq, note_index, False)
            hint_keys.append(key)
    if not hint_keys:
        return {}
    hint_ids = list(dict.fromkeys(
        number for key in hint_keys for number in evidence.of(key, "N")
        if evidence.views[number].get("seq") in hint_seqs
    ))
    if not hint_ids:
        return {}
    return {question.index: list(hint_ids) for question in needed}


# ---------- 多题作业 ----------


def _batch_list(items: Sequence[Question], size: int) -> list[list[Question]]:
    return [list(items[start:start + size]) for start in range(0, len(items), size)]


def _cap_batch_keys(keys_by_q: dict[int, list[int]], batch: Sequence[Question]) -> None:
    """每个检索批内按轮询 + 去重 K 计数裁剪：先每题保第 1 个，再第 2 个……

    同一知识点被同批多题共用时只占一个名额；额度用完后只停止加新知识点，不会把某道题清空。
    """
    kept: dict[int, list[int]] = {question.index: [] for question in batch}
    used: set[int] = set()
    for depth in range(MAX_KPS_PER_QUESTION):
        for question in batch:
            keys = keys_by_q.get(question.index, [])
            if depth >= len(keys):
                continue
            key = keys[depth]
            if key in used or len(used) < MAX_KPS_BATCH:
                kept[question.index].append(key)
                used.add(key)
    for question in batch:
        keys_by_q[question.index] = kept[question.index]


def _retrieval_hint_section(
    ctx: QAContext, tree: Sequence[KnowledgePoint], hits: dict[int, list[MaterialHit]],
) -> Section | None:
    """学生追问里点名「第八讲」时，把这几讲的知识点单列出来，让检索模型优先勾选。"""
    seqs = sorted(seq for seq in _lecture_seqs_in_question(ctx.question) if seq <= 999)
    if not seqs:
        return None
    items = [
        Item(_catalog_line(kp, hits.get(kp.key, [])), short="")
        for kp in tree if any(appearance.seq in seqs for appearance in kp.appearances)
    ]
    if not items:
        return None
    return Section(f"学生提示的第 {'、'.join(map(str, seqs))} 讲知识点", items)


def _shared_section(batch: Sequence[Question]) -> Section | None:
    """多题作业的共用材料（病例、阅读材料）随每批题目一起发给模型。"""
    texts = list(dict.fromkeys(question.shared for question in batch if question.shared))
    if not texts:
        return None
    return Section("共用材料（适用于以下各题）", [Item("\n\n".join(texts))])


@dataclass
class _PreparedRetrieve:
    """主线程组装好的一批检索输入；worker 只拿它调用模型，不碰书库。"""

    batch: list[Question]
    profile: ModelProfile
    system: str
    parts: list[Part]
    effort: Any
    trimmed: dict[str, int]


@dataclass
class _RetrieveTask:
    batch: list[Question]
    profile: ModelProfile
    result: Any = None
    error: BaseException | None = None
    note: str = ""


def _retrieve_worker(item: _PreparedRetrieve) -> _RetrieveTask:
    """线程里只调模型；LLMError 装进 Task 带回主线程，不中断其他批。"""
    try:
        provider = create_provider(item.profile)
        result = provider.generate_structured(
            item.parts, QARetrievalBatch, system=item.system, effort=item.effort)
    except HarnessCancelled:
        raise  # 任务被取消：照常抛出，不当作单批失败继续其他批
    except LLMError as exc:
        return _RetrieveTask(item.batch, item.profile, error=exc)
    return _RetrieveTask(item.batch, item.profile, result=result, note=trimmed_note(item.trimmed))


def _prepare_retrieve(
    ctx: QAContext, tree: list[KnowledgePoint], batch: Sequence[Question],
    *, profile: ModelProfile, hits: dict[int, list[MaterialHit]], scored: dict[int, KPScore],
    outlines: Sequence[Item], hint: Section | None, attachments: Sequence[AttachmentContent],
    attachment_numbers: Sequence[int], exam_plan_block: str | None = None,
) -> _PreparedRetrieve:
    """主线程组装一批检索输入：提示词、目录、大纲、附件都在这里取完。"""
    topics = _topic_mode(batch)
    batch_text = "\n".join(f"{'T' if topics else 'Q'}{question.index}：{question.text}" for question in batch)
    # 共用材料（病例、阅读材料）也参与目录裁剪和知识点匹配；追问里的「第八讲」等线索优先保留目录条目
    shared_text = "\n".join(dict.fromkeys(question.shared for question in batch if question.shared))
    query_text = "\n".join(part for part in (ctx.question, shared_text, batch_text) if part)
    system = _prompt_batch(
        ctx, "qa_retrieve_batch", count=len(batch), exam_plan_block=exam_plan_block,
        topic_rule=TOPIC_RETRIEVE_RULE if topics else "",
    )
    ask = (f"学生的问题：{ctx.question}\n请为以上 {len(batch)} 条复习要点分别选择知识点。" if topics
           else f"学生的问题：{ctx.question}\n请为以上 {len(batch)} 道题分别选择知识点。")
    # 静态课程目录与大纲放在变化的本批题目之前，对支持自动前缀缓存的接口更友好
    sections = [
        Section("提问范围", [Item(_scope_text(ctx))]),
        _catalog_section(ctx, tree, hits, scored, question_text=query_text),
        Section("各讲大纲", list(outlines), trim_rank=1),
        Section("最近几轮对话", _history_items(ctx.history, HISTORY_ANSWER_CHARS), trim_rank=2),
    ]
    shared = _shared_section(batch)
    if shared is not None:
        sections.append(shared)
    lecture_hints = sorted(_lecture_seqs_in_question(ctx.question))
    if _question_numbers_in(ctx.question) or lecture_hints:
        text = ctx.question
        if lecture_hints:
            text += (f"（学生指出答案在第 {'、'.join(map(str, lecture_hints))} 讲，"
                     "请优先在这些讲出现过的知识点中查找，但不做硬性限定）")
        sections.append(Section("学生补充要求", [Item(text)], trim_rank=2))
    if hint is not None:
        sections.append(hint)
    if attachments:
        sections.append(Section("学生上传的补充附件",
                                _attachment_items(attachments, full=False, vision=profile.vision,
                                                  numbers=attachment_numbers),
                                trim_rank=3))
    sections.append(Section("本批复习要点" if topics else "本批题目", [Item(batch_text)]))
    assembled = assemble(sections, _attachment_budget(profile, attachments), profile,
                         fixed_chars=len(system) + len(ask))
    return _PreparedRetrieve(
        list(batch), profile, system,
        _request_parts(assembled.text, ask, attachments, profile.vision, numbers=attachment_numbers),
        ctx.cfg.effort_for_step("qa_retrieve"), assembled.trimmed)


def _retrieve_batch(
    ctx: QAContext, tree: list[KnowledgePoint], questions: Sequence[Question], report: Report,
    *, attachments_for: Callable[[Sequence[Question]], Sequence[AttachmentContent]] | None = None,
    stop: Callable[[], bool] | None = None, workers: int | None = None,
    failed_questions: set[int] | None = None, failed_notes: list[str] | None = None,
) -> tuple[dict[int, list[int]], list[int], str, bool]:
    """逐题检索：每批返回 {题号: [K 编号]}，以及模型给出的讲次线索。

    检索成功但某题返回空列表时尊重模型的判断（交给回答阶段标「课程中没有找到依据」），
    只有检索调用抛 LLMError 时才对该批逐题做词法兜底并标记 retrieval_fallback；
    若某批检索失败且词法兜底也未命中，记入 failed_questions，避免把报错伪装成「没有找到依据」。
    """
    profile = ctx.cfg.profile_for_step("qa_retrieve")
    hits = {} if ctx.lecture else material_hits(ctx.library, ctx.course)
    scope = Scope(frozenset({ctx.lecture.id}), frozenset()) if ctx.lecture else Scope()
    scored = score_course(ctx.library, ctx.course, ctx.cfg.scoring, scope).by_key()
    outlines = [Item(line) for line in _outlines(ctx, ctx.lectures)]
    exam_plan_block = plan_block(_active_qa_plan(ctx), "qa")
    hint = _retrieval_hint_section(ctx, tree, hits)
    batches = _batch_list(questions, RETRIEVE_BATCH)
    prepared = []
    for batch in batches:
        batch_attachments = list(attachments_for(batch)) if attachments_for is not None else []
        prepared.append(_prepare_retrieve(
            ctx, tree, batch, profile=profile, hits=hits, scored=scored,
            outlines=outlines, hint=hint, attachments=batch_attachments,
            attachment_numbers=_attachment_numbers(ctx, batch_attachments),
            exam_plan_block=exam_plan_block,
        ))
    keys_by_q: dict[int, list[int]] = {question.index: [] for question in questions}
    lecture_seqs: set[int] = set()
    valid = {knowledge.key for knowledge in tree}
    in_scope = {lecture.seq for lecture in ctx.lectures}
    state = {"fallback": False, "model": profile.model, "completed": 0, "succeeded": 0}
    errors_by_batch: dict[int, BaseException] = {}

    def finish(index: int, task: _RetrieveTask) -> None:
        state["completed"] += 1
        report(f"已完成逐题检索（{state['completed']}/{len(prepared)} 批）…")
        if task.error is not None:
            if isinstance(task.error, LLMError) and task.error.usage != Usage():
                ctx.library.log_call(None, "qa_retrieve", task.profile, task.error.usage, course_id=ctx.course.id)
            state["fallback"] = True
            errors_by_batch[index] = task.error
            for question in task.batch:
                keys_by_q[question.index] = _lexical_fallback(
                    tree, _question_query(question), scored, MAX_KPS_PER_QUESTION)
            _cap_batch_keys(keys_by_q, task.batch)
            if failed_questions is not None:
                for question in task.batch:
                    if not keys_by_q[question.index]:
                        failed_questions.add(question.index)
            return
        state["succeeded"] += 1
        used = billed_profile(task.result, task.profile)
        ctx.library.log_call(None, "qa_retrieve", used, task.result.usage, course_id=ctx.course.id)
        state["model"] = used.model
        by_index = {item.index: item for item in task.result.output.questions}
        for question in task.batch:
            parsed = by_index.get(question.index)
            keys: list[int] = []
            if parsed is not None:
                keys = [key for key in dict.fromkeys(parse_key(text) for text in parsed.knowledge_points)
                        if key is not None and key in valid][:MAX_KPS_PER_QUESTION]
                lecture_seqs.update(seq for seq in parsed.lectures if seq in in_scope)
            keys_by_q[question.index] = keys
        _cap_batch_keys(keys_by_q, task.batch)

    if prepared:
        report(f"正在逐题检索（共 {len(prepared)} 批）…")
        run_ordered(prepared, _retrieve_worker, workers=workers if workers is not None else 2,
                    on_done=finish, stop=stop)
        if state["succeeded"] == 0 and errors_by_batch and not any(keys_by_q.values()):
            first = errors_by_batch[min(errors_by_batch)]
            raise first
        if errors_by_batch and failed_notes is not None:
            reasons = list(dict.fromkeys(_short_error_note(errors_by_batch[i]) for i in sorted(errors_by_batch)))
            failed_notes.append(f"部分批次检索失败（未命中词法兜底的题已标为失败可点重答）：{'；'.join(reasons[:3])}")
    return keys_by_q, sorted(lecture_seqs)[:MAX_LECTURES], str(state["model"]), bool(state["fallback"])


def _answer_multi(
    ctx: QAContext, tree: Sequence[KnowledgePoint], questions: Sequence[Question], report: Report,
    *, tutor: bool = False, reask: bool = False, followup_note: str = "",
    extra_attachments: Sequence[AttachmentContent] = (),
    question_images: dict[int, AttachmentContent] | None = None,
    stop: Callable[[], bool] | None = None, workers: int | None = None,
    filtered_from: int | None = None, ocr_multi: bool = False, topic_outline: bool = False,
) -> dict[str, Any]:
    """多题作业：一次建全局证据，按题型分批回答，逐题校验后合并。

    extra_attachments 是没被拆成题目的补充附件（追问截图、参考表等），会按单题方式进入
    检索和回答输入；已拆成题目的作业附件不重复发送，只有纯图占位题所在页的图片按题附带。
    各批回答互不依赖：读库、组装输入在主线程，线程里只调模型，记账和进度在 on_done。
    topic_outline=True 表示这是复习要点清单（逐条整理知识点）：题目文字本身就是要查的要点。
    """
    images = question_images or {}

    def batch_files(batch: Sequence[Question]) -> list[AttachmentContent]:
        return _unique_attachment_contents([
            *extra_attachments,
            *(images[question.index] for question in batch if question.index in images),
        ])

    retrieve_failed_q: set[int] = set()
    retrieve_notes: list[str] = []
    keys_by_q, lecture_seqs, retrieve_model, retrieval_fallback = _retrieve_batch(
        ctx, list(tree), questions, report, attachments_for=batch_files,
        stop=stop, workers=workers, failed_questions=retrieve_failed_q, failed_notes=retrieve_notes)
    all_keys = list(dict.fromkeys(key for question in questions for key in keys_by_q[question.index]))
    seqs = sorted(set(lecture_seqs) | (_lecture_seqs_in_question(ctx.question) if reask else set()))
    if ctx.lecture is not None:
        seqs = [ctx.lecture.seq]
    seqs = seqs[:MAX_LECTURES]
    hint_seqs = set(_lecture_seqs_in_question(ctx.question)) if reask else set()
    # 即使检索全空，讲次线索、补充附件、纯图题图片和复习要点清单也要建出可引用证据：
    # 复习要点按条检索，一条都选不中知识点时仍要用全课程件兜底选页，否则「课件上写着」的条目会变成没有依据
    if all_keys or hint_seqs or extra_attachments or images or topic_outline:
        evidence, pages_by_q, extra_ids_by_q, kps = _collect_multi(
            ctx, questions, keys_by_q, hint_seqs=hint_seqs)
    else:
        evidence, pages_by_q, extra_ids_by_q, kps = Evidence(), {}, {}, []
    kps_by_key = {kp.key: kp for kp in kps}

    def answerable(question: Question) -> bool:
        # 有课件页证据（P 编号）的题也要作答：只按课件正文就能答的题，不能因为没选中知识点就提前判成「没有依据」
        return bool(
            keys_by_q[question.index]
            or pages_by_q.get(question.index)
            or extra_ids_by_q.get(question.index)
            or extra_attachments
            or question.index in images
        )

    pre_missing = {
        question.index: (_error_item(question) if question.index in retrieve_failed_q else _missing_item(question))
        for question in questions if not answerable(question)
    }
    answerable_questions = [question for question in questions if answerable(question)]
    batches = _answer_batches(answerable_questions)
    answer_outlines = [Item(line) for line in _outlines(ctx, [x for x in ctx.lectures if x.seq in seqs])]
    active_plan = _active_qa_plan(ctx)
    answer_exam_plan = plan_block(active_plan, "qa_multi")
    prepared = [
        _prepare_answer(
            ctx, evidence, batch, keys_by_q, kps_by_key, pages_by_q, extra_ids_by_q, seqs,
            course_only=ctx.course_only, attachments=batch_files(batch),
            attachment_numbers=_attachment_numbers(ctx, batch_files(batch)),
            outlines=answer_outlines, exam_plan_block=answer_exam_plan,
            type_guidance=_batch_type_guidance(active_plan, batch, ctx.answer_style),
        )
        for batch in batches
    ]
    items: list[dict[str, Any]] = []
    state = {"failed": 0, "succeeded": 0, "completed": 0}
    notes_by_index: dict[int, str] = {}
    errors_by_index: dict[int, Exception] = {}
    models_by_index: dict[int, str] = {}
    fallbacks_by_index: dict[int, dict[str, str]] = {}

    def finish(index: int, task: _AnswerTask) -> None:
        state["completed"] += 1
        report(f"已完成逐题回答（{state['completed']}/{len(prepared)} 批）…")
        if task.error is not None:
            if isinstance(task.error, LLMError) and task.error.usage != Usage():
                ctx.library.log_call(None, "qa", task.profile, task.error.usage, course_id=ctx.course.id)
            state["failed"] += len(task.batch)
            errors_by_index[index] = task.error if isinstance(task.error, Exception) else LLMError(str(task.error))
            items.extend(_error_item(question) for question in task.batch)
            return
        used = billed_profile(task.result, task.profile)
        ctx.library.log_call(None, "qa", used, task.result.usage, course_id=ctx.course.id)
        state["succeeded"] += 1
        models_by_index[index] = used.model
        meta = fallback_metadata(task.result, task.profile)
        if meta is not None:
            fallbacks_by_index[index] = meta
        if task.note:
            notes_by_index[index] = task.note
        by_index = {answer.index: answer for answer in task.result.output.answers}
        for question in task.batch:
            raw = by_index.get(question.index)
            if raw is None:  # 模型漏题：补「没有找到依据」并标记，不占用失败批次数
                state["failed"] += 1
                items.append(_missing_item(question, degraded=True))
                continue
            items.append(_validate_item(ctx, question, raw, evidence, keys_by_q, pages_by_q, extra_ids_by_q))

    if prepared:
        report(f"正在逐题回答（共 {len(prepared)} 批）…")
        # 多题回答保持无作用域的无状态并发（与 master 一致），不进入单题 QA 的持久会话；
        # run_ordered 会复制调用者上下文，job_id 等取消上下文仍会随任务进入工作线程。
        run_ordered(prepared, _answer_worker, workers=workers if workers is not None else 3,
                    on_done=finish, stop=stop)
    items.extend(pre_missing.values())
    if prepared and state["succeeded"] == 0:
        first = errors_by_index[min(errors_by_index)] if errors_by_index else LLMError("逐题回答全部失败，请稍后重新提问")
        raise first
    notes = [*retrieve_notes, *(notes_by_index[index] for index in sorted(notes_by_index))]
    if errors_by_index:
        reasons = list(dict.fromkeys(_short_error_note(errors_by_index[idx]) for idx in sorted(errors_by_index)))
        notes.append(f"部分批次回答失败（已标为失败可点重答）：{'；'.join(reasons[:3])}")
    answer_model = models_by_index[min(models_by_index)] if models_by_index else ctx.cfg.profile_for_step("qa").model
    answer_fallback = None
    if fallbacks_by_index:
        ordered_fb = [fallbacks_by_index[i] for i in sorted(fallbacks_by_index)]
        answer_fallback = next((fb for fb in ordered_fb if fb.get("reason") == "quota"), ordered_fb[0])
    return _merge_multi(
        ctx, questions, items, evidence, kps, keys_by_q, seqs, retrieve_model, answer_model, notes,
        retrieval_fallback, tutor=tutor, reask=reask, followup_note=followup_note,
        filtered_from=filtered_from, ocr_multi=ocr_multi, answer_fallback=answer_fallback,
        topic_outline=topic_outline,
    )


def _answer_batches(questions: Sequence[Question]) -> list[list[Question]]:
    """按题型分组：连续的选择题 10 题一批、自由回答题 3 题一批，保持题目原顺序。"""
    batches: list[list[Question]] = []
    current: list[Question] = []
    kind = ""
    for question in questions:
        question_kind = "choice" if question.is_choice else "free"
        limit = ANSWER_BATCH_CHOICE if question.is_choice else ANSWER_BATCH_FREE
        if current and (question_kind != kind or len(current) >= limit):
            batches.append(current)
            current = []
        current.append(question)
        kind = question_kind
    if current:
        batches.append(current)
    return batches


def _question_course_ids(
    index: int, keys_by_q: dict[int, list[int]], evidence: Evidence,
    pages_by_q: dict[int, list[str]], extra_ids_by_q: dict[int, list[str]],
) -> list[str]:
    """一道题可引用的课程证据编号：输入里给模型看的和代码校验用的必须是同一份。"""
    numbers: list[str] = []
    for key in keys_by_q.get(index, []):
        numbers.extend(evidence.of(key))
    numbers.extend(pages_by_q.get(index, []))
    numbers.extend(extra_ids_by_q.get(index, []))
    return list(dict.fromkeys(numbers))


def _question_block(
    question: Question, ids: Sequence[str], keys_by_q: dict[int, list[int]],
    kps_by_key: dict[int, KnowledgePoint], attachment_ids: Sequence[str],
) -> Item:
    """回答输入里的「每题一个小块」：题干、本题知识点、本题可引用编号（复习要点按「条」）。"""
    unit = "条" if question.topic else "题"
    title = f"### 第 {question.index} {unit}"
    if question.label and question.label != str(question.index):
        title += f"（原编号：{question.label}）" if question.topic else f"（原题号：{question.label}）"
    kps = "、".join(
        f"K{key} {kps_by_key[key].name}" if key in kps_by_key else f"K{key}"
        for key in keys_by_q.get(question.index, [])
    ) or "（没有找到相关知识点）"
    allowed = "".join(f"[{number}]" for number in ids) or "（无）"
    lines = [title]
    if question.question_type:
        lines.append(f"题型：{QUESTION_TYPES.get(question.question_type, question.question_type)}")
    lines += [
        f"{'要点' if question.topic else '题干'}：{question.text}",
        f"本{unit}知识点：{kps}",
        f"本{unit}可引用编号：{allowed}",
    ]
    if attachment_ids:
        lines.append("本轮补充附件（不算课程依据）：" + "".join(f"[{number}]" for number in attachment_ids))
    return Item("\n".join(lines))



@dataclass
class _PreparedAnswer:
    """主线程组装好的一批回答输入；worker 只拿它调用模型。"""

    batch: list[Question]
    profile: ModelProfile
    system: str
    parts: list[Part]
    effort: Any
    trimmed: dict[str, int]


@dataclass
class _AnswerTask:
    batch: list[Question]
    profile: ModelProfile
    result: Any = None
    error: BaseException | None = None
    note: str = ""


def _answer_worker(item: _PreparedAnswer) -> _AnswerTask:
    """线程里只调模型；LLMError 装进 Task 带回主线程，其他异常照常抛出。"""
    try:
        provider = create_provider(item.profile)
        result = provider.generate_structured(
            item.parts, QAAnswerBatch, system=item.system, effort=item.effort)
    except HarnessCancelled:
        raise  # 任务被取消：照常抛出，不当作单批失败继续其他批
    except LLMError as exc:
        return _AnswerTask(item.batch, item.profile, error=exc)
    return _AnswerTask(item.batch, item.profile, result=result, note=trimmed_note(item.trimmed))


def _short_error_note(exc: BaseException) -> str:
    """把部分批次失败原因压缩成脱敏的简短说明，避免堆栈或长报错刷屏。"""
    msg = re.sub(r"\s+", " ", str(exc)).strip()
    msg = re.sub(r"Bearer\s+\S+|sk-[A-Za-z0-9_-]{8,}", "[已脱敏]", msg, flags=re.IGNORECASE)
    label = type(exc).__name__
    short = snippet(msg, 80) if msg else ""
    return f"{label}（{short}）" if short else label


def _prepare_answer(
    ctx: QAContext, evidence: Evidence, questions: Sequence[Question], keys_by_q: dict[int, list[int]],
    kps_by_key: dict[int, KnowledgePoint], pages_by_q: dict[int, list[str]],
    extra_ids_by_q: dict[int, list[str]], seqs: Sequence[int], *, course_only: bool,
    attachments: Sequence[AttachmentContent] = (), attachment_numbers: Sequence[int] | None = None,
    outlines: Sequence[Item] | None = None, exam_plan_block: str | None = None,
    type_guidance: str = "",
) -> _PreparedAnswer:
    """主线程组装一批回答输入：本批题目、本题可引用编号、证据正文都在这里取完。"""
    profile = ctx.cfg.profile_for_step("qa")
    topics = _topic_mode(questions)
    style_text = STYLE_INSTRUCTIONS.get(ctx.answer_style, "")
    course_only_rule = ""
    if course_only:
        # 复习要点：没有依据时只说这一条没检索到，不说整门课没有
        course_only_rule = (TOPIC_COURSE_ONLY_INSTRUCTIONS if topics else COURSE_ONLY_INSTRUCTIONS) + "\n"
    system = _prompt_batch(
        ctx, "qa_answer_batch", count=len(questions),
        course_only_rule=course_only_rule,
        style_rule=(style_text + "\n") if style_text else "",
        exam_plan_block=exam_plan_block,
        topic_rule=TOPIC_ANSWER_RULE if topics else "",
    )
    ids_by_q = {
        question.index: _question_course_ids(
            question.index, keys_by_q, evidence, pages_by_q, extra_ids_by_q)
        for question in questions
    }
    numbers = list(attachment_numbers) if attachment_numbers is not None else list(range(1, len(attachments) + 1))
    attachment_ids = [f"F{number}" for number in numbers]
    batch_ids = {number for ids in ids_by_q.values() for number in ids} | set(attachment_ids)
    batch_kps = [kps_by_key[key] for question in questions for key in keys_by_q.get(question.index, [])
                 if key in kps_by_key]
    batch_kps = list({kp.key: kp for kp in batch_kps}.values())
    ask = (f"学生的问题：{ctx.question}\n请逐条整理本批 {len(questions)} 条复习要点的知识点。" if topics
           else f"学生的问题：{ctx.question}\n请逐题回答本批 {len(questions)} 道题。")
    sections = [
        Section("提问范围", [Item(_scope_text(ctx))]),
        Section("之前的对话", _history_items(ctx.history, HISTORY_ANSWER_CHARS), trim_rank=2),
    ]
    shared = _shared_section(questions)
    if shared is not None:
        sections.append(shared)
    if attachments:
        sections.append(Section("学生上传的补充附件",
                                _attachment_items(attachments, full=True, vision=profile.vision, numbers=numbers),
                                trim_rank=5))
    if type_guidance:
        sections.append(Section("本批题型作答要求", [Item(type_guidance)]))
    sections += [
        Section(
            "本批复习要点（每条只能引用各自「本条可引用编号」中的证据）" if topics
            else "本批题目（每题只能引用各自「本题可引用编号」中的证据）",
            [_question_block(question, ids_by_q[question.index], keys_by_q, kps_by_key, attachment_ids)
             for question in questions]),
        Section("相关知识点", [Item(_kp_line(kp), short="") for kp in batch_kps], trim_rank=4,
                empty_text="（没有找到相关的知识点）", trim_note="（另有 {count} 个相关知识点未列出）"),
        Section("各讲大纲", list(outlines) if outlines is not None else [
            Item(line) for line in _outlines(ctx, [x for x in ctx.lectures if x.seq in seqs])]),
        Section("笔记要点", evidence_items(evidence, "N", lambda view: _note_text(view, MULTI_NOTE_CHARS), batch_ids),
                trim_rank=3),
        Section("转写片段（老师讲课的原文）", evidence_items(evidence, "T", _excerpt_text, batch_ids), trim_rank=1),
        *evidence_sections(evidence, page_trim_rank=4, only=batch_ids),
    ]
    assembled = assemble(sections, _attachment_budget(profile, attachments), profile,
                         fixed_chars=len(system) + len(ask))
    return _PreparedAnswer(
        list(questions), profile, system,
        _request_parts(assembled.text, ask, attachments, profile.vision, numbers=numbers),
        ctx.cfg.effort_for_step("qa"), assembled.trimmed)


_JUDGE_WORD = re.compile(r"判断")
# 「课程中没有找到依据」的固定说法：无依据题的 answer_md 统一成这一句，其余说明移入推断区
_NOT_FOUND_TEXT = "课程中没有找到依据"
# 回答开头的 Markdown 标记（空白、** / > / # / 列表符号、1. 之类编号），剥掉后才判断是不是「没有找到依据」开头
_MD_LEADING = re.compile(r"^(?:[\s>*#_`~+\-•·]+|\d{1,3}[.、)）]\s*)*")
_HEADING_LINE = re.compile(r"^[ \t]{0,3}(#{1,6})[ \t]*(.+?)[ \t]*#*[ \t]*$", re.MULTILINE)


def _not_found_line(question: Question) -> str:
    """没有证据时写给学生的那一句：作业题说这门课没有依据；复习要点只说这一条这次没检索到。"""
    if question.topic:
        return f"{TOPIC_NOT_FOUND_TEXT}（可能只是这次没检索到，可以在这一条上点「重答」并提示讲次）。"
    return f"{_NOT_FOUND_TEXT}。"


def _topic_md(text: str) -> str:
    """复习要点正文：模型若写了 Markdown 标题，压成整行加粗，避免标题层级与页面卡片打架。"""
    if not text or "#" not in text:
        return text
    return "".join(
        part if is_code else _HEADING_LINE.sub(lambda match: f"**{match.group(2).strip()}**", part)
        for part, is_code in split_code(text)
    )


def _leading_not_found(text: str) -> str | None:
    """回答是否以「课程中没有找到依据」开头：是则返回这句话之后的说明，否则返回 None。

    只认开头（前面允许有空白与 Markdown 标记）；正文中间出现这句话时不动，避免把真实回答内容删掉。
    句号后面的闭合 `**` 等标记要一起剥掉，否则推断区会留下孤立的 `**`。
    """
    stripped = _MD_LEADING.sub("", str(text or "")).lstrip()
    marker = next((hint for hint in (_NOT_FOUND_TEXT, TOPIC_NOT_FOUND_TEXT) if stripped.startswith(hint)), None)
    if marker is None:
        return None
    remainder = stripped[len(marker):]
    for _ in range(4):  # 交替剥标点与 Markdown 标记，直到不再变化
        cleaned = _MD_LEADING.sub("", remainder).lstrip("。：:，,；;").strip()
        if cleaned == remainder:
            break
        remainder = cleaned
    return remainder


def _normalize_choice(raw: str, question: Question) -> str:
    """规范化选项：多选题保留去重排序的 A–H 字母串，判断题统一成「对」「错」。"""
    text = raw.strip()
    if not text:
        return ""
    if re.fullmatch(r"对|正确|√|true", text, re.IGNORECASE):
        return "对"
    if re.fullmatch(r"错|错误|×|false", text, re.IGNORECASE):
        return "错"
    if (question.question_type == "judge" or _JUDGE_WORD.search(question.text)) and text.upper() in ("T", "F"):
        return "对" if text.upper() == "T" else "错"
    return "".join(sorted({ch for ch in text.upper() if ch in "ABCDEFGH"}))


def has_choice_prefix(text: str, choice: str) -> bool:
    """判断回答正文首行是否已写出同一选项答案（如「**答案：B**」「### 答案：C」「**答案：A（隐蔽期）**」），避免导出/网页重复题头。"""
    clean = str(choice or "").strip()
    if not text or not clean:
        return False
    lines = text.lstrip().splitlines()
    if not lines:
        return False
    return bool(re.match(
        rf"^(?:#{{1,6}}\s*)?(?:\*{{1,2}})?(?:标准|正确|参考)?答案(?:\*{{1,2}})?\s*[:：]\s*(?:\*{{1,2}})?"
        rf"{re.escape(clean)}(?:\*{{1,2}})?(?:[\s，。,.;；、:：（(\-—]|$)",
        lines[0].strip(),
        re.IGNORECASE,
    ))


def _validate_item(
    ctx: QAContext, question: Question, raw: Any, evidence: Evidence, keys_by_q: dict[int, list[int]],
    pages_by_q: dict[int, list[str]], extra_ids_by_q: dict[int, list[str]],
) -> dict[str, Any]:
    """逐题校验：basis=course 必须有本题课程证据；无依据时把选项和文字移到推断区。"""
    course_ids = set(_question_course_ids(question.index, keys_by_q, evidence, pages_by_q, extra_ids_by_q))
    attachment_ids = {number for number in evidence.views if number.startswith("F")}
    answer_text, cited = clean_citations(strip_foreign_asides(raw.answer_md), course_ids | attachment_ids)
    basis = raw.basis
    choice = _normalize_choice(raw.choice, question)
    all_ids = set(evidence.views) | {
        f"K{key}" for keys in keys_by_q.values() for key in keys
    }
    supplement = strip_foreign_asides(
        clean_citations(raw.supplement_md, set(), strip_only=all_ids)[0]).strip()
    inferred_md = ""
    inferred_choice = ""
    citation_ok = True
    degraded = False
    if basis == "course" and (not answer_text.strip() or not (set(cited) & course_ids)):
        basis = "none"
        citation_ok = False
        degraded = True
    if basis == "inference" and ctx.course_only:
        basis = "none"
    # 模型写成「课程中没有找到依据。材料只讲了…」却标成 inference 时归回 none：
    # 同一个课程里同样没依据的题不能一道标「推断」一道标「未找到」（真实产物 Q8 就是这样）。
    # 只有这句话就在开头（允许前面有空白或 ** / > / 编号等标记）才算，正文中间的这句话不动，
    # 否则会把真实回答内容整段替换掉。
    moved_md = ""
    if basis == "inference":
        remainder = _leading_not_found(answer_text)
        if remainder is not None:
            basis = "none"
            moved_md = clean_citations(remainder, set(), strip_only=all_ids)[0].strip() if remainder else ""
            answer_text = "课程中没有找到依据。"
    if basis == "none":
        cleaned = clean_citations(answer_text, set(), strip_only=all_ids)[0].strip()
        if moved_md:
            inferred_md = moved_md
        elif cleaned and _NOT_FOUND_TEXT not in cleaned and TOPIC_NOT_FOUND_TEXT not in cleaned:
            inferred_md = cleaned
        answer_text = _not_found_line(question)
        inferred_choice = choice
        choice = ""
    elif basis == "inference":
        answer_text = clean_citations(answer_text, set(), strip_only=all_ids)[0].strip()
        inferred_choice = choice
        choice = ""
    else:  # course：课程依据足够，不需要通用知识补充
        supplement = ""
    if ctx.course_only:
        inferred_md = ""
        inferred_choice = ""
        supplement = ""
    if question.topic:  # 复习要点：标题压成加粗行，逐条卡片的小节层级才一致
        answer_text = _topic_md(answer_text)
        inferred_md = _topic_md(inferred_md)
    kept = [eid for eid in dict.fromkeys(cited) if basis == "course"]
    item: dict[str, Any] = {
        "index": question.index,
        "question": question.text,
        "label": question.label,
        "shared": question.shared,
        "topic": question.topic,
        "is_choice": question.is_choice,
        "kps": [],  # _merge_multi 按 keys_by_q 统一填写
        "answer_md": answer_text.strip(),
        "supplement_md": supplement,
        "choice": choice,
        "inferred_choice": inferred_choice,
        "inferred_md": inferred_md,
        "basis": basis,
        "evidence": kept,
        "citation_ok": citation_ok,
        "degraded": degraded,
    }
    if question.question_type:
        item["question_type"] = question.question_type
    return item


def _missing_item(question: Question, *, degraded: bool = False) -> dict[str, Any]:
    item: dict[str, Any] = {
        "index": question.index, "question": question.text, "label": question.label,
        "shared": question.shared, "topic": question.topic, "is_choice": question.is_choice, "kps": [],
        "answer_md": _not_found_line(question), "supplement_md": "", "choice": "", "inferred_choice": "",
        "inferred_md": "", "basis": "none", "evidence": [], "citation_ok": not degraded,
        "degraded": degraded,
    }
    if question.question_type:
        item["question_type"] = question.question_type
    return item


def _error_item(question: Question) -> dict[str, Any]:
    item: dict[str, Any] = {
        "index": question.index, "question": question.text, "label": question.label,
        "shared": question.shared, "topic": question.topic, "is_choice": question.is_choice, "kps": [],
        "answer_md": "这道题回答失败，可以稍后重新提问。", "supplement_md": "", "choice": "",
        "inferred_choice": "", "inferred_md": "", "basis": "error", "evidence": [], "citation_ok": False,
        "degraded": False,
    }
    if question.question_type:
        item["question_type"] = question.question_type
    return item


def _item_heading(item: dict[str, Any]) -> str:
    if item.get("topic"):
        # 复习要点：标题就是这一条的编号与名字（原文太长时截断），不占用正文层级
        return f"### {item.get('label') or item['index']}. {topic_title(str(item.get('question') or ''))}"
    heading = f"### 第 {item['index']} 题"
    label = str(item.get("label") or "")
    if label and label != str(item["index"]):
        heading += f"（{label}）"
    return heading


def _merge_multi(
    ctx: QAContext, questions: Sequence[Question], items: list[dict[str, Any]], evidence: Evidence,
    kps: Sequence[KnowledgePoint], keys_by_q: dict[int, list[int]], seqs: Sequence[int], retrieve_model: str,
    answer_model: str, notes: Sequence[str], retrieval_fallback: bool, *, tutor: bool, reask: bool,
    followup_note: str, filtered_from: int | None = None, ocr_multi: bool = False,
    answer_fallback: dict[str, str] | None = None, topic_outline: bool = False,
) -> dict[str, Any]:
    """把逐题结果合并成完整 answer_md、逐题 questions[] 和 coverage。"""
    kps_by_key = {kp.key: kp for kp in kps}
    by_index = {item["index"]: item for item in items}
    for item in items:
        item["kps"] = [
            {"key": key, "name": kps_by_key[key].name}
            for key in keys_by_q.get(item["index"], []) if key in kps_by_key
        ]
    ordered = [by_index[question.index] for question in questions if question.index in by_index]
    grounded = sum(1 for item in ordered if item["basis"] == "course")
    inferred = sum(1 for item in ordered if item["basis"] == "inference")
    missing = sum(1 for item in ordered if item["basis"] == "none")
    failed = sum(1 for item in ordered if item["basis"] == "error")
    # 统计行（「共 N 题：课程有依据 x 题…」）不再拼进正文：页面卡片与导出都有 coverage 行，正文只留题目本身
    lines: list[str] = []
    supplement_parts: list[str] = []
    for item in ordered:
        lines.append(f"\n{_item_heading(item)}")
        if not item.get("topic"):  # 复习要点的小标题已经是这一条本身，不再重复一行「题目」
            lines.append(f"**题目**：{item['question']}")
        if item["basis"] == "course":
            if item.get("choice") and not has_choice_prefix(item["answer_md"], str(item["choice"])):
                lines.append(f"**答案：{item['choice']}**")
            lines.append(item["answer_md"])
        elif item["basis"] == "inference":
            lines.append("【推断，不是老师讲的】")
            lines.append(item["answer_md"])
            if item.get("inferred_choice"):
                lines.append(f"**推断选项：{item['inferred_choice']}**")
            if item["supplement_md"]:
                lines.append(item["supplement_md"])
                supplement_parts.append(f"{_item_heading(item)}\n{item['answer_md']}\n{item['supplement_md']}")
        elif item["basis"] == "error":
            lines.append(item["answer_md"])
        else:
            lines.append(item["answer_md"])  # 无依据：作业题是「课程中没有找到依据。」，复习要点只说这一条没检索到
        # 推断区：无依据题的推断选项与说明统一放进「推断，不是老师讲的」汇总
        infer_chunks: list[str] = []
        if item["basis"] == "none" and item.get("inferred_choice"):
            infer_chunks.append(f"推断选项：{item['inferred_choice']}")
        if item.get("inferred_md"):
            infer_chunks.append(item["inferred_md"])
        elif item["basis"] == "none" and item.get("supplement_md"):
            infer_chunks.append(item["supplement_md"])
        if infer_chunks:
            supplement_parts.append(f"{_item_heading(item)}（推断，不是老师讲的）\n" + "\n".join(infer_chunks))
    cited = list(dict.fromkeys(eid for item in ordered for eid in item["evidence"]))
    result: dict[str, Any] = {
        "question": ctx.question,
        "answer_md": "\n".join(lines).strip(),
        "supplement_md": "" if ctx.course_only else "\n\n".join(supplement_parts).strip(),
        "found": grounded > 0,
        "kps": [{"key": kp.key, "name": kp.name} for kp in kps],
        "lectures": list(seqs),
        "scope": {"lecture_id": ctx.lecture.id, "seq": ctx.lecture.seq} if ctx.lecture else None,
        "evidence": {eid: evidence.views[eid] for eid in cited if eid in evidence.views},
        "attachments": _attachment_views(ctx),
        "models": {"retrieve": retrieve_model, "answer": answer_model},
        "note": "；".join(dict.fromkeys(note for note in notes if note)),
        "multi": True,
        "question_count": len(questions),
        "questions": ordered,
        "coverage": {"total": len(questions), "grounded": grounded, "inferred": inferred,
                     "missing": missing, "failed": failed},
    }
    if topic_outline:  # 复习要点清单：页面与导出按「条」显示，不当作业题
        result["topic_outline"] = True
    if retrieval_fallback:
        result["retrieval_fallback"] = True
    if answer_fallback:
        result["fallback"] = answer_fallback
    if tutor:
        result["tutor_skipped"] = True  # 逐题作答暂不支持引导思考：不写 tutor，页面明确告知
    if reask:
        result["reask"] = True
    if followup_note:
        result["followup_note"] = followup_note
    if ctx.course_only:
        result["course_only"] = True
        if ctx.course_only_source:
            result["course_only_source"] = ctx.course_only_source
    if ctx.answer_style != "default":
        result["answer_style"] = ctx.answer_style
        if ctx.answer_style_source:
            result["answer_style_source"] = ctx.answer_style_source
    if filtered_from:
        result["filtered_from"] = filtered_from
    if ocr_multi:
        result["ocr_multi"] = True
    if any(item.get("degraded") for item in ordered):
        result["citation_ok"] = False
    return result


_QUERY_FILLERS = re.compile(
    r"什么时候|在哪里|为什么|怎么样|如何|什么|哪些|多少|哪里|是否|能否|可以|请问|解释|说明|介绍|比较|区别|关系|"
    r"课程|老师|讲到|提到|有关|关于|以及|还是|或者|但是|因为|所以|哪里|"
    r"[的了吗呢在是有和与及从把对用中里这那第几讲]"
)
_CJK_SPAN = re.compile(r"[\u4e00-\u9fff]{2,}")
_LATIN_TERM = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,}")


def _workspace_keywords(question: str) -> list[tuple[str, int]]:
    """从问题里提取代码侧检索关键词与权重（不调模型）；英文词按小写、中文段拆去停用词并补 2 字切片。"""
    tokens: dict[str, int] = {}
    for term in _LATIN_TERM.findall(question):
        key = term.casefold()
        if not key.isdigit():
            tokens[key] = max(tokens.get(key, 0), len(key) + 2)
    cleaned = _QUERY_FILLERS.sub(" ", question)
    for span in _CJK_SPAN.findall(cleaned):
        tokens[span] = max(tokens.get(span, 0), len(span) * 2)
        if len(span) >= 4:
            for idx in range(len(span) - 1):
                sub = span[idx:idx + 2]
                tokens.setdefault(sub, 2)
    ordered = sorted(tokens.items(), key=lambda item: (-item[1], -len(item[0]), item[0]))
    return ordered[:16]


def _workspace_mounted(ctx: QAContext, profile: ModelProfile | HarnessChannel) -> Path | None:
    """问答的工作区是否真的挂载：只有常驻问答、Broker 可达且同步出目录时才算。

    条件与 broker.workspace_for 同口径；Broker 在检查之后才退出属于窄竞态，回退直连的驱动按 none 模式生成 guard。
    """
    if ctx.thread is None or not isinstance(profile, HarnessChannel) or not profile.mounts_workspace("qa:"):
        return None
    from ..llm.harness.broker import client_from_env

    if client_from_env() is None:
        return None  # 没有 Broker 就是无状态直连，不会挂载工作区
    from ..llm.harness.workspace import sync_course_workspace

    try:
        root = sync_course_workspace(ctx.cfg.data_dir, ctx.course.id)
    except Exception:  # noqa: BLE001 —— 工作区只是增强，失败不能拖垮问答
        return None
    return root if root is not None and root.is_dir() else None


def _workspace_candidates(ctx: QAContext, root: Path, *, limit: int = 3) -> list[str]:
    """扫描课程工作区里的 lectures/*/转写.txt 与 materials/*/pages.md，返回命中关键词的前几个相对路径。

    root 由 _workspace_mounted 传入（已同步成功）；这里不再自己同步。
    """
    tokens = _workspace_keywords(ctx.question)
    if not tokens:
        return []
    if not root.is_dir():
        return []
    files: list[Path] = []
    if ctx.lecture is not None:
        prefix = f"{ctx.lecture.seq:02d}_"
        files.extend(sorted(root.glob(f"lectures/{prefix}*/转写.txt")))
    else:
        files.extend(sorted(root.glob("lectures/*/转写.txt")))
        files.extend(sorted(root.glob("materials/*/pages.md")))
    scored_files: list[tuple[int, int, str]] = []
    for path in files:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace").casefold()
        except OSError:
            continue
        hit_count = 0
        weight_sum = 0
        for token, weight in tokens:
            if token in text:
                hit_count += 1
                weight_sum += weight
        if hit_count > 0:
            scored_files.append((weight_sum, hit_count, path.relative_to(root).as_posix()))
    scored_files.sort(key=lambda item: (-item[0], -item[1], item[2]))
    return [rel for _, _, rel in scored_files[:limit]]


def _answer(
    ctx: QAContext, evidence: Evidence, kps: Sequence[KnowledgePoint], seqs: Sequence[int], report: Report,
    tutor: bool = False, course_only: bool = False,
) -> tuple[QAAnswer, str, str]:
    """返回（回答，模型型号，输入被精简时的说明）。"""
    profile = ctx.cfg.profile_for_step("qa")
    system = _prompt(ctx, "qa_answer")
    workspace_root = _workspace_mounted(ctx, profile)
    system = qa_system_with_workspace(
        system, profile, workspace_root is not None,
        lecture_seq=ctx.lecture.seq if ctx.lecture else None,
    )
    has_thread = ctx.thread is not None
    persistent_qa = _uses_persistent_qa_harness(profile, has_thread)
    if not persistent_qa:
        if tutor:  # 只在功能开启时追加；关闭时提示词与原来逐字一致
            system = system + "\n\n" + TUTOR_INSTRUCTIONS
        if course_only:  # 只在开启时追加；关闭时提示词逐字不变
            system = system + "\n\n" + COURSE_ONLY_INSTRUCTIONS
        if ctx.answer_style in STYLE_INSTRUCTIONS:  # 默认风格时不追加，单题提示词逐字不变
            system = system + "\n\n" + STYLE_INSTRUCTIONS[ctx.answer_style]
    ask = f"学生的问题：{ctx.question}"
    if persistent_qa:
        ask = ask + "\n\n" + _qa_turn_rules(tutor, course_only, ctx.answer_style)
    if workspace_root is not None:
        candidates = _workspace_candidates(ctx, workspace_root)
        if candidates:
            ask = (
                ask
                + wrap_workspace_hint(
                    WORKSPACE_CANDIDATES_NOTE + "、".join(f"`{rel}`" for rel in candidates)
                )
            )
    # H-6：与 Broker 里 pool 算前缀哈希用同一份 system（工作区标记按最终是否挂载处理）
    hash_system = sanitize_workspace_hints(system, (), mounted=workspace_root is not None)[0]
    prefix_hash = session_prefix_hash(hash_system, QAAnswer, workspace_root is not None)
    last_seen, missed = _missed_turns(ctx, profile, prefix_hash)
    history_full = Section("之前的对话", _history_items(ctx.history, HISTORY_ANSWER_CHARS), trim_rank=2)
    if last_seen is not None:
        # 原生会话已记住 ≤last_seen 的轮次，只需补注入它没见过的轮次（如回落到 API 档案作答的轮次）
        history_sections = (
            [Section("本会话未覆盖的对话记录", _missed_history_items(missed), trim_rank=2)] if missed else []
        )
    else:
        history_sections = [history_full]
    attachment_items = _attachment_items(ctx.attachments, full=True, vision=profile.vision)
    trailing_sections: list[Section] = []
    if attachment_items:
        # 预算紧张时排在所有课程证据之后最后才裁剪，避免长附件直接撑爆上下文
        trailing_sections.append(Section("学生上传的附件", attachment_items, trim_rank=5))
    trailing_sections += [
        Section("相关知识点", [Item(_kp_line(kp), short="") for kp in kps], trim_rank=4,
                empty_text="（没有找到相关的知识点）", trim_note="（另有 {count} 个相关知识点未列出）"),
        Section("各讲大纲", [Item(line) for line in _outlines(ctx, [x for x in ctx.lectures if x.seq in seqs])]),
        Section("笔记要点", evidence_items(evidence, "N", _note_text), trim_rank=3),
        Section("转写片段（老师讲课的原文）", evidence_items(evidence, "T", _excerpt_text), trim_rank=1),
        *evidence_sections(evidence, page_trim_rank=3),
    ]

    def _assemble_with(history: list[Section]):
        return assemble(
            [Section("提问范围", [Item(_scope_text(ctx))]), *history, *trailing_sections],
            _attachment_budget(profile, ctx.attachments), profile, fixed_chars=len(system) + len(ask),
        )

    assembled = _assemble_with(history_sections)
    # 持久 Harness 回落到 API 或直连无状态驱动时，需要一份带完整最近历史的输入（评审修复 1）
    stateless_parts: list[Part] | None = None
    stateless_assembled = None
    if last_seen is not None:
        stateless_assembled = _assemble_with([history_full])
        stateless_parts = _request_parts(stateless_assembled.text, ask, ctx.attachments, profile.vision)
    report(f"{profile.model} 正在回答…")
    from contextlib import nullcontext

    from ..llm.harness.broker import harness_scope

    scope_ctx = harness_scope(ctx.course.id, f"qa:{ctx.thread}") if ctx.thread is not None else nullcontext()
    generate_kwargs = {"stateless_parts": stateless_parts} if stateless_parts is not None else {}
    try:
        with scope_ctx:
            result = create_provider(profile).generate_structured(
                _request_parts(assembled.text, ask, ctx.attachments, profile.vision), QAAnswer, system=system,
                effort=ctx.cfg.effort_for_step("qa"), **generate_kwargs,
            )
    except LLMError as exc:
        if exc.usage != Usage():
            ctx.library.log_call(None, "qa", profile, exc.usage, course_id=ctx.course.id)
        raise
    used = billed_profile(result, profile)
    ctx.answer_fallback = fallback_metadata(result, profile)
    ctx.library.log_call(None, "qa", used, result.usage, course_id=ctx.course.id)
    used_assembled = stateless_assembled if (result.fallback_used and stateless_assembled is not None) else assembled
    return result.output, used.model, trimmed_note(used_assembled.trimmed)


# ---------- 附件 ----------


def _attachment_label(index: int, content: AttachmentContent) -> str:
    item = content.attachment
    pages = f"，{content.page_count} 页" if content.page_count > 1 else ""
    return f"[F{index}] 附件「{item.name}」（{item.size_text}{pages}）"


def _attachment_items(
    contents: Sequence[AttachmentContent], *, full: bool, vision: bool, numbers: Sequence[int] | None = None,
) -> list[Item]:
    """附件给模型看的文字。附件是学生自己提供的，不随课程证据一起裁剪。"""
    items: list[Item] = []
    indices = list(numbers) if numbers is not None else list(range(1, len(contents) + 1))
    for content, number in zip(contents, indices):
        label = _attachment_label(number, content)
        body = content.text or ("（图片附件，内容见随附页面图片）" if content.images else "（没有可读取的文字）")
        if content.images and not content.has_text:
            body = "（图片附件，内容见随附页面图片）" if vision else "（图片附件；当前模型不能读取图片内容）"
        elif content.images:
            body += (f"\n（另有 {len(content.images)} 页图片随附）" if vision
                     else f"\n（另有 {len(content.images)} 页图片，当前模型不能读取）")
        if content.truncated:
            body += "\n（附件较长，这里只展开了前面一部分）"
        text = f"{label}：\n{body}"
        items.append(Item(text, f"{label}：{snippet(body, 1200 if not full else 600)}"))
    return items


def _unique_attachment_contents(contents: Sequence[AttachmentContent]) -> list[AttachmentContent]:
    """同一附件同一张图在单批里只发一次（按附件编号与图片编号去重，并合并同附件图片）。"""
    unique: list[AttachmentContent] = []
    seen_images: set[tuple[str, int]] = set()
    by_empty_text: dict[str, int] = {}
    for content in contents:
        att_id = content.attachment.id
        fresh_images: list[tuple[int, bytes]] = []
        for page_no, data in content.images:
            if (att_id, page_no) not in seen_images:
                seen_images.add((att_id, page_no))
                fresh_images.append((page_no, data))
        if content.text:
            unique.append(AttachmentContent(
                content.attachment, content.text, content.page_count, fresh_images,
                has_text=content.has_text, truncated=content.truncated,
            ))
            continue
        if not fresh_images:
            continue
        if att_id in by_empty_text:
            slot = by_empty_text[att_id]
            existing = unique[slot]
            merged = [*existing.images, *fresh_images]
            unique[slot] = AttachmentContent(
                existing.attachment, "", len(merged), merged,
                has_text=existing.has_text, truncated=existing.truncated or content.truncated,
            )
        else:
            by_empty_text[att_id] = len(unique)
            unique.append(AttachmentContent(
                content.attachment, "", len(fresh_images), fresh_images,
                has_text=content.has_text, truncated=content.truncated,
            ))
    return unique


def _attachment_numbers(ctx: QAContext, contents: Sequence[AttachmentContent]) -> list[int]:
    """附件在本次提问里的 F 编号（按 ctx.attachments 的原始顺序；纯图题页图按附件 id 对上）。"""
    numbers: list[int] = []
    for content in contents:
        for index, saved in enumerate(ctx.attachments, start=1):
            if saved is content or saved.attachment.id == content.attachment.id:
                numbers.append(index)
                break
    return numbers


def _page_texts(text: str, page_count: int = 1) -> dict[int, str]:
    """把 PDF 展开文字按「【第 N 页】」切回页码，供纯图题找回它所在页的图片。

    单页 PDF 没有页标记，整段就是第 1 页；否则纯图题会永远配不到图。
    """
    parts = re.split(r"【第\s*(\d+)\s*页】", text)
    pages: dict[int, str] = {}
    for index in range(1, len(parts), 2):
        pages[int(parts[index])] = parts[index + 1] if index + 1 < len(parts) else ""
    if not pages and text.strip():
        return {1: text}
    return pages


def _page_of_label(question: Question, pages: dict[int, str]) -> int | None:
    label = question.label or ""
    section = _section_of_label(label)
    number = label.split("、")[-1]
    number_pattern = re.compile(
        rf"^\s*(?:{re.escape(number)}\s*[、.．)）]|第\s*{re.escape(number)}\s*题)", re.MULTILINE)
    labelled_pattern = (re.compile(
        rf"{re.escape(section)}\s*[、.．]\s*{re.escape(number)}\s*[、.．)）]") if section else None)
    current = ""
    for page_no in sorted(pages):
        text = pages[page_no]
        for line in text.splitlines():
            found = _section_prefix(line.strip())
            if found is not None:
                current = found[0]
            elif section and re.match(rf"^\s*{re.escape(section)}\s*[、.．]", line):
                # 页面正文可能直接以「一、1、…」开头，不一定是完整节标题
                current = section
        if section:
            if current == section and (number_pattern.search(text) or labelled_pattern.search(text)):
                return page_no
        elif number_pattern.search(text):
            return page_no
    return None


_IMAGE_MARKER = re.compile(r"【图\s*(\d+)】")


def _placeholder_images(
    ctx: QAContext, consumed: Sequence[int], questions: Sequence[Question],
) -> dict[int, AttachmentContent]:
    """题目自带的图片：纯图占位题按所在页取图，题干里有「【图 N】」的题按图片编号取图。

    只把这道题要用的图片随该题所在的检索批、回答批发送，不把整份作业附件重复发给各批模型；
    `_unique_attachment_contents` 再按附件与图片编号去重。
    """
    placeholders = [question for question in questions if question.text == IMAGE_PLACEHOLDER]
    images: dict[int, AttachmentContent] = {}
    for index in consumed:
        content = ctx.attachments[index]
        if not content.images:
            continue
        pages = _page_texts(content.text, content.page_count)
        available = dict(content.images)
        for question in questions:
            if question.index in images:
                continue
            if question.text == IMAGE_PLACEHOLDER:
                page_no = _page_of_label(question, pages)
                if page_no is None and len(placeholders) == 1 and len(content.images) == 1:
                    page_no = content.images[0][0]
                wanted = [page_no] if page_no is not None else []
            else:  # 图文混排：同时从共用材料和本题题干提取图片标记，只认这份附件自己的图
                source = "\n".join(part for part in (question.shared, question.text) if part)
                wanted = [number for number in (int(value) for value in _IMAGE_MARKER.findall(source))
                          if f"【图 {number}】" in content.text]
            picked = [(number, available[number]) for number in dict.fromkeys(wanted) if number in available]
            if picked:
                images[question.index] = AttachmentContent(
                    content.attachment, text="", page_count=len(picked), images=picked, has_text=True)
    return images


def _attachment_budget(profile: ModelProfile, contents: Sequence[AttachmentContent]) -> int:
    """图片也占上下文；按每页约 1200 token 预留，避免文字刚好塞满时超限。不支持看图时不传图片，不扣图片预算。"""
    images = sum(len(content.images) for content in contents) if profile.vision else 0
    return max(input_budget(profile, QA_BUDGET) - images * 1200, 5_000)


def _request_parts(
    text: str, ask: str, contents: Sequence[AttachmentContent], vision: bool,
    numbers: Sequence[int] | None = None,
) -> list[Part]:
    """文本在前，附件图片居中，问题在最后。"""
    parts: list[Part] = [TextPart(text)]
    indices = list(numbers) if numbers is not None else list(range(1, len(contents) + 1))
    if vision:
        for number, content in zip(indices, contents):
            for page_no, data in content.images:
                parts.append(TextPart(f"附件 F{number}「{content.attachment.name}」第 {page_no} 页的图片："))
                parts.append(ImagePart(data, "image/png"))
    parts.append(TextPart(ask))
    return parts


def _require_attachment_vision(
    contents: Sequence[AttachmentContent], profile: ModelProfile, step_label: str = "问答"
) -> None:
    """图片/扫描件没有文字时，回答模型必须能看图，否则给出能照做的说明。"""
    if profile.vision:
        return
    names = [content.attachment.name for content in contents if content.images and not content.has_text]
    if names:
        shown = "、".join(f"「{name}」" for name in names[:3])
        raise LibraryError(
            f"附件{shown}是图片或扫描件，但{step_label}用的模型档案「{profile.name}」不支持图片输入。"
            "请在设置里把问答相关步骤换成能看图的模型，或把图片里的文字直接发出来。"
        )


def _add_attachment_views(evidence: Evidence, ctx: QAContext) -> None:
    """把 F1、F2… 作为证据编号，回答引用附件时网页上可以点开原文件。"""
    for index, content in enumerate(ctx.attachments, start=1):
        item = content.attachment
        evidence.views[f"F{index}"] = {
            "id": f"F{index}", "course_id": ctx.course.id, "token": item.id, "name": item.name,
            "size": item.size, "size_text": item.size_text, "mime": item.mime,
            "is_image": item.is_image, "pages": content.page_count,
        }


def _kp_line(kp: KnowledgePoint) -> str:
    seqs = "、".join(str(seq) for seq in sorted({a.seq for a in kp.appearances}))
    chapter = f"｜{kp.chapter}" if kp.chapter else ""
    return f"[K{kp.key}] {kp.name}{chapter}｜" + (f"第 {seqs} 讲" if seqs else "课上没讲到（只在资料里）")


def _note_text(view: dict[str, Any], limit: int = 600) -> str:
    return f"{view['label']}「{view['name']}」：{snippet(view['summary_md'], limit)}"


def _excerpt_text(view: dict[str, Any]) -> str:
    return f"{view['label']}：{view['text']}"


def _active_qa_plan(ctx: QAContext) -> ExamPlan | None:
    """获取已确认的考试方案并把题型归一到正式名称（见 normalize_plan_types；不修改总复习/方案表）。"""
    plan = ExamPlanStore(ctx.library).active(ctx.course)
    if plan is None:
        return None
    return normalize_plan_types(plan)


def _batch_type_guidance(
    plan: ExamPlan | None, questions: Sequence[Question], answer_style: str = "default",
) -> str:
    """按本批实际出现的题型生成作答要求：方案名与方案规则复用 review_types，格式说明用逐题专用版本。"""
    codes = list(dict.fromkeys(q.question_type for q in questions if q.question_type))
    if not codes:
        return ""
    has_plan = plan is not None and not plan.is_empty
    targets = resolve_target_types(plan)[0] if has_plan else []
    by_key: dict[str, list[Any]] = {}
    for target in targets:
        by_key.setdefault(target.key, []).append(target)
    detailed = answer_style == "detailed"
    lines: list[str] = []
    for code in codes:
        label = QUESTION_TYPES.get(code, code)
        if detailed:
            guide = QA_TYPE_FORMAT_GUIDES_DETAILED.get(code, QA_TYPE_FORMAT_GUIDES.get(code, ""))
        else:
            guide = QA_TYPE_FORMAT_GUIDES.get(code, "")
        matched = by_key.get(code, [])
        scheme_names = list(dict.fromkeys(t.name for t in matched if t.name != label))
        rules = list(dict.fromkeys(r for t in matched for r in t.rules))
        if has_plan and not matched and plan is not None:
            rules = list(dict.fromkeys(
                r.text.strip() for r in plan.answer_rules
                if r.text.strip() and r.question_type.strip() and normalize_type(r.question_type) == code
            ))
        header = label + (f"（对应考试方案：{'、'.join(scheme_names)}）" if scheme_names else "")
        parts = [guide]
        if rules:
            parts.append("方案答题要求：" + "；".join(rules))
        body = "；".join(p for p in parts if p)
        if body:
            lines.append(f"- {header}：{body}")
    return "\n".join(lines)


def _prompt(ctx: QAContext, name: str) -> str:
    settings = ctx.course.settings
    return load_prompt(name, subject=settings.subject or ctx.course.name, teaching=settings.teaching_description,
                       note_language=settings.note_language_name, term_rule=settings.term_rule,
                       instructions=instructions_block(ctx.course.instructions),
                       exam_plan=plan_block(_active_qa_plan(ctx), "qa"))


def _prompt_batch(
    ctx: QAContext, name: str, *, count: int, course_only_rule: str = "",
    style_rule: str = "", exam_plan_block: str | None = None, topic_rule: str = "",
) -> str:
    """多题提示词：额外传入本批题数、只用课程内容与回答风格规则；额外占位符对不用的模板无害。

    exam_plan_block 由调用方在批次循环外算好，避免每批重复查考试方案。
    topic_rule 只在复习要点清单（逐条整理知识点）时非空，作业题批次传入空串，提示词保持原样。
    """
    settings = ctx.course.settings
    exam_plan = exam_plan_block if exam_plan_block is not None else plan_block(_active_qa_plan(ctx), "qa_multi")
    return load_prompt(name, subject=settings.subject or ctx.course.name, teaching=settings.teaching_description,
                       note_language=settings.note_language_name, term_rule=settings.term_rule,
                       instructions=instructions_block(ctx.course.instructions),
                       exam_plan=exam_plan, topic_rule=topic_rule,
                       count=str(count), course_only_rule=course_only_rule, style_rule=style_rule)
