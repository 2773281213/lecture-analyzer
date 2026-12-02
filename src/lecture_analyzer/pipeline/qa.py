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
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from ..asr.base import Segment
from ..config import AppConfig
from ..conversations import QATurn
from ..exam_plans import ExamPlanStore, plan_block
from ..knowledge import CourseMemory, KnowledgePoint, LectureCache
from ..library import Course, Lecture, Library, LibraryError
from ..llm import ImagePart, LLMError, ModelProfile, Part, TextPart, Usage, billed_profile, create_provider
from ..llm.harness import HarnessCancelled
from ..prompts import load_prompt
from ..qa_attachments import AttachmentContent, StoredAttachment, read_attachments
from ..schemas import QAAnswer, QARetrieval
from ..textnorm import normalize_zh, split_code, strip_foreign_asides
from ..timecode import format_ms
from .extract import instructions_block
from .integrate import parse_key
from .materials import MaterialHit, material_hits
from .memory import Item, Section, assemble, input_budget, snippet, trimmed_note
from .report import normalize_id
from .report_input import Evidence, build_evidence, evidence_items, evidence_sections
from .review import kp_priority
from .scoring import KPScore, Scope, Scoring, score_course

Report = Callable[[str], None]
MAX_KPS = 8
MAX_LECTURES = 3
MAX_APPEARANCES = 3  # 每个知识点最多取几讲的笔记和转写
HISTORY_TURNS = 3  # 追问时带上最近几轮对话
HISTORY_ANSWER_CHARS = 600  # 追问时每轮回答的摘要长度；引导思考优先取完整答案
EXCERPT_CHARS = 800  # 转写片段的长度
QA_BUDGET = 40_000  # 每次请求的输入上限（token），还受模型上下文约束
MAX_QUESTION_CHARS = 2000
# 当前处理的 QA 对话编号（job_handlers._qa 设置；answer_question 签名保持不变，避免破坏既有调用/测试桩）
_QA_THREAD: contextvars.ContextVar[int | None] = contextvars.ContextVar("lec_qa_thread", default=None)
# 问答页「引导思考」开启时追加在回答提示词末尾的指令；关闭时提示词完全不变
TUTOR_INSTRUCTIONS = """这是一次「引导思考」练习：不要一上来就给完整答案。请在 answer_md 里按顺序做到：
1. 先用一两个问题和一个提示，引导学生自己回忆相关知识点和解题方向；
2. 再点出解题思路的关键一步；
3. 最后单独一行写「---完整答案---」，在其后给出完整答案，供学生自己核对（网页会把这一段折叠起来）。
仍然遵守上面的证据编号和全中文要求；found、supplement_md 的用法不变。"""
# 启用课程工作区时追加：模型可只读查阅工作区，但引用格式与证据编号约束不变
WORKSPACE_HINT = """本会话可在课程工作区中按需查阅资料：工作区根目录的 INDEX.md 是导览，lectures/ 下每讲有 笔记.md 与 转写.txt（[S编号][时间]），materials/ 下有页面文字、拆出的题目与页面图片。可以用 Read / Glob / Grep 查阅这些文件。
重要：如果输入里没有直接答案，**必须**先用 Grep/Read 在工作区检索问题里的关键词或专有名词，把查到的原文写进 answer_md 并按下面格式注明出处；在检索之前不得回答「课程内容里没有提到」。只有确实检索不到时才说明「课程内容里没有提到」。
从工作区自行查到的内容，请用「（第 X 讲 HH:MM）」或「（《资料名》第 P 页）」文字注明，不要新造输入里没有的证据编号。
"""
_TUTOR_MARKER = re.compile(r"^\s*(?:\*\*)?[-—]{2,}\s*完整答案\s*[-—]{2,}(?:\*\*)?[:：]?\s*$",
                           re.MULTILINE)


def workspace_enabled(profile: ModelProfile) -> bool:
    """该档案是否会给持久会话带只读课程工作区（与 broker.workspace_for 同一口径：Claude 默认开、agy 默认关）。"""
    return profile.is_harness and bool(
        profile.options.get("workspace_access", profile.harness_kind == "claude-code")
    )


def qa_system_with_workspace(system: str, profile: ModelProfile, has_thread: bool) -> str:
    """仅在「问答确实走了持久会话（有 thread）且档案启用了工作区」时追加工作区查阅说明；否则提示词逐字不变。"""
    if has_thread and workspace_enabled(profile):
        return system + "\n\n" + WORKSPACE_HINT
    return system
# 只匹配本系统使用的证据与知识点编号前缀（Q/M/P/E/N/T/F/K），避免误删 [H1]、[B12] 等学科术语
_CITATION = re.compile(r"\[\s*([QMPENTFKqmpentfk]\s*\d+(?:\s*[,，、]\s*[QMPENTFKqmpentfk]\s*\d+)*)\s*\]")
_SEPARATORS = re.compile(r"[,，、]")


@dataclass
class QAContext:
    cfg: AppConfig
    library: Library
    course: Course
    question: str
    lecture: Lecture | None  # 限定某一讲；None 表示整门课
    history: Sequence[QATurn]  # 这段对话之前的几轮（用于检索与无会话模式的回答上下文）
    attachments: Sequence[AttachmentContent] = ()  # 学生随问题上传的附件（已展开成文字和图片）
    full_history: Sequence[QATurn] = ()  # 这段对话之前的全部轮次（用于持久会话的漏轮补齐）
    thread: int | None = None  # 对话编号；None 表示按无状态/无会话处理

    @property
    def lectures(self) -> list[Lecture]:
        return [self.lecture] if self.lecture else self.library.lectures(self.course)


def answer_question(
    cfg: AppConfig, library: Library, course: Course, question: str, lecture: Lecture | None = None,
    history: Sequence[QATurn] = (), report: Report = print, attachments: Sequence[StoredAttachment] = (),
    tutor: bool = False,
) -> dict[str, Any]:
    """回答一个问题，返回要存进问答记录的结果（回答、补充、用到的知识点和证据、模型）。"""
    ctx = QAContext(cfg, library, course, _checked_question(question), lecture, history[-HISTORY_TURNS:],
                    full_history=history, thread=_QA_THREAD.get())
    if lecture is not None and lecture.course_id != course.id:
        raise LibraryError(f"第 {lecture.seq} 讲不属于「{course.name}」")
    tree = _scoped_tree(ctx)
    if not tree:
        where = f"第 {lecture.seq} 讲" if lecture else f"「{course.name}」"
        raise LibraryError(f"{where}还没有整合进课程记忆的内容，先处理这一讲再提问")
    if attachments:
        ctx.attachments = read_attachments(attachments, cfg.data_dir / "qa_attachments" / "_work", report)
        # 只有回答步骤必须能看纯图片/扫描件附件；检索档案不支持看图时在 _retrieve 中降级跳过图片、只用文字
        _require_attachment_vision(ctx.attachments, cfg.profile_for_step("qa"), "问答")
    keys, seqs, retrieve_model, retrieval_fallback = _retrieve(ctx, tree, report)
    evidence, kps = _collect(ctx, keys, seqs)
    answer, answer_model, note = _answer(ctx, evidence, kps, seqs, report, tutor)
    text, cited = clean_citations(strip_foreign_asides(answer.answer_md), set(evidence.views))
    answer_md, final_answer_md = split_tutor_answer(text) if tutor else (text, "")
    # 补充内容不应引用本课证据，但保留本次证据中不存在的 [M1]/[T1] 等学科术语（只去掉本次实际证据编号及 K 编号）
    supplement_strip = set(evidence.views) | {f"K{kp.key}" for kp in kps}
    result = {
        "question": ctx.question,
        "answer_md": answer_md.strip(),
        "supplement_md": clean_citations(
            strip_foreign_asides(answer.supplement_md), set(), strip_only=supplement_strip
        )[0].strip(),
        "found": answer.found,
        "kps": [{"key": kp.key, "name": kp.name} for kp in kps],
        "lectures": seqs,
        "scope": {"lecture_id": lecture.id, "seq": lecture.seq} if lecture else None,
        "evidence": {eid: evidence.views[eid] for eid in cited},
        "attachments": [{**content.attachment.summary(), "pages": content.page_count}
                        for content in ctx.attachments],
        "models": {"retrieve": retrieve_model, "answer": answer_model},
        "note": note,
    }
    if retrieval_fallback:
        result["retrieval_fallback"] = True
    if tutor:
        result["tutor"] = True
        result["final_answer_md"] = final_answer_md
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


def _normalize_ref(text: str) -> str:
    """归一化证据编号（Q/M/P/E/N/T/F）或知识点编号（K），复用 report.normalize_id 与 integrate.parse_key。"""
    eid = normalize_id(text)
    if eid:
        return eid
    key = parse_key(text)
    return f"K{key}" if key is not None else ""


def clean_citations(
    text: str, valid: set[str], *, strip_only: set[str] | None = None
) -> tuple[str, list[str]]:
    """只保留存在的证据编号，统一写成 [N2][T1] 的形式；代码段原样保护。返回（处理后的文字，引用过的编号）。

    strip_only 不为空时，仅删除落在该集合里的编号（用于补充说明，避免误删 [M1]/[T1] 等学科术语）。
    """
    cited: list[str] = []

    def replace(match: re.Match[str]) -> str:
        raw_parts = _SEPARATORS.split(match.group(1))
        normalized = [_normalize_ref(part) for part in raw_parts]
        if strip_only is not None:
            if not any(eid in strip_only for eid in normalized):
                return match.group(0)
            kept = [part.strip() for part, eid in zip(raw_parts, normalized) if eid not in strip_only]
            return f"[{', '.join(kept)}]" if kept else ""
        kept_ids = [eid for eid in normalized if eid in valid]
        cited.extend(kept_ids)
        return "".join(f"[{eid}]" for eid in kept_ids)

    pieces = [part if is_code else _CITATION.sub(replace, part) for part, is_code in split_code(text)]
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
    """问题里明确写出的讲次，如「第 3 讲」；供目录排序和检索兜底共用。"""
    return {int(value) for value in re.findall(r"第\s*(\d+)\s*讲", question)}


def _lexical_fallback(tree: Sequence[KnowledgePoint], question: str, scored: dict[int, KPScore]) -> list[int]:
    """检索模型不可用时，按问题中的知识点名称/别名找候选，按参考分、最早讲次、K 编号排序。

    只使用调用方已经算好的 scored，不重复打分；问题里没有词法命中时返回空列表。
    """
    normalized = normalize_zh(question)
    candidates = [kp for kp in tree if _lexically_hits(kp, normalized)]

    def sort_key(kp: KnowledgePoint) -> tuple[float, int, int]:
        item = scored.get(kp.key)
        score = item.score if item is not None else 0.0
        return (-score, min((a.seq for a in kp.appearances), default=10**6), kp.key)

    return [kp.key for kp in sorted(candidates, key=sort_key)[:MAX_KPS]]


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
    scored: dict[int, KPScore],
) -> Section:
    """课程知识点目录；超出预算时按重要程度逐条裁掉，并在末尾注明漏列了多少个。

    目录里有 30 讲大课的全部知识点，必须可裁。词法命中、资料命中、星级高、属于提问讲次的知识点
    排在后面裁（keep 值越大越晚裁），其余按目录原顺序裁。预算够时每条都保留，输入与以前逐字一致。
    """
    question = normalize_zh(ctx.question)
    lecture_seqs = _lecture_seqs_in_question(ctx.question)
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


def _missed_turns(ctx: QAContext) -> tuple[int | None, list[QATurn]]:
    """持久会话的漏轮补齐：返回（原生会话已看到的最后轮次，需前置注入的漏轮）。

    无 thread（测试/兼容旧调用）、无 Broker、无会话映射时返回 (None, [])，调用方按老逻辑注入最近几轮。
    """
    if ctx.thread is None:
        return None, []
    from ..llm.harness.broker import BrokerUnavailable, client_from_env

    client = client_from_env()
    if client is None:
        return None, []
    try:
        last_seen = client.session_last_seen(ctx.course.id, f"qa:{ctx.thread}")
    except BrokerUnavailable:
        return None, []
    if last_seen is None:
        return None, []
    missed = [turn for turn in ctx.full_history if turn.id > last_seen]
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

    def __init__(self, evidence: Evidence, cache: LectureCache) -> None:
        self.evidence = evidence
        self.cache = cache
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
            text, start = transcript_excerpt(segments, min(ids))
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


def _collect(ctx: QAContext, keys: Sequence[int], seqs: Sequence[int]) -> tuple[Evidence, list[KnowledgePoint]]:
    """相关知识点的证据（Q、M、P、E、N、T），以及针对整讲提问时这几讲各知识点的笔记要点。"""
    scope = Scope(frozenset({ctx.lecture.id}), frozenset()) if ctx.lecture else Scope()
    by_key = score_course(ctx.library, ctx.course, ctx.cfg.scoring, scope).by_key()
    items = [by_key[key] for key in keys if key in by_key]
    picked = Scoring([item for item in items if not item.excluded], [item for item in items if item.excluded])
    evidence = build_evidence(ctx.library, ctx.course, picked, scope)
    _add_attachment_views(evidence, ctx)
    lecture_evidence = _LectureEvidence(evidence, LectureCache(ctx.library))
    for item in items:
        for appearance in item.kp.appearances[:MAX_APPEARANCES]:
            lecture_evidence.add(item.kp.key, appearance.lecture_id, appearance.seq, appearance.note_index, True)
    memory = CourseMemory(ctx.library)
    for lecture in (lecture for lecture in ctx.lectures if lecture.seq in seqs):
        # 笔记里第几个知识点 → K 编号；还没整合进课程记忆的知识点不用
        for index, key in sorted(memory.kp_keys(lecture.id).items()):
            lecture_evidence.add(key, lecture.id, lecture.seq, index, False)
    return evidence, [item.kp for item in items]


# ---------- 回答 ----------


def _answer(
    ctx: QAContext, evidence: Evidence, kps: Sequence[KnowledgePoint], seqs: Sequence[int], report: Report,
    tutor: bool = False,
) -> tuple[QAAnswer, str, str]:
    """返回（回答，模型型号，输入被精简时的说明）。"""
    profile = ctx.cfg.profile_for_step("qa")
    system = _prompt(ctx, "qa_answer")
    system = qa_system_with_workspace(system, profile, ctx.thread is not None)
    if tutor:  # 只在功能开启时追加；关闭时提示词与原来逐字一致
        system = system + "\n\n" + TUTOR_INSTRUCTIONS
    ask = f"学生的问题：{ctx.question}"
    sections = [Section("提问范围", [Item(_scope_text(ctx))])]
    last_seen, missed = _missed_turns(ctx)
    if last_seen is not None:
        # 原生会话已记住 ≤last_seen 的轮次，只需补注入它没见过的轮次（如回落到 API 档案作答的轮次）
        if missed:
            sections.append(Section("本会话未覆盖的对话记录", _history_items(missed, HISTORY_ANSWER_CHARS), trim_rank=2))
    else:
        sections.append(Section("之前的对话", _history_items(ctx.history, HISTORY_ANSWER_CHARS), trim_rank=2))
    attachment_items = _attachment_items(ctx.attachments, full=True, vision=profile.vision)
    if attachment_items:
        # 预算紧张时排在所有课程证据之后最后才裁剪，避免长附件直接撑爆上下文
        sections.append(Section("学生上传的附件", attachment_items, trim_rank=5))
    sections += [
        Section("相关知识点", [Item(_kp_line(kp), short="") for kp in kps], trim_rank=4,
                empty_text="（没有找到相关的知识点）", trim_note="（另有 {count} 个相关知识点未列出）"),
        Section("各讲大纲", [Item(line) for line in _outlines(ctx, [x for x in ctx.lectures if x.seq in seqs])]),
        Section("笔记要点", evidence_items(evidence, "N", _note_text), trim_rank=3),
        Section("转写片段（老师讲课的原文）", evidence_items(evidence, "T", _excerpt_text), trim_rank=1),
        *evidence_sections(evidence),
    ]
    assembled = assemble(sections, _attachment_budget(profile, ctx.attachments), profile,
                         fixed_chars=len(system) + len(ask))
    report(f"{profile.model} 正在回答…")
    from contextlib import nullcontext

    from ..llm.harness.broker import harness_scope

    scope_ctx = harness_scope(ctx.course.id, f"qa:{ctx.thread}") if ctx.thread is not None else nullcontext()
    try:
        with scope_ctx:
            result = create_provider(profile).generate_structured(
                _request_parts(assembled.text, ask, ctx.attachments, profile.vision), QAAnswer, system=system,
                effort=ctx.cfg.effort_for_step("qa"),
            )
    except LLMError as exc:
        if exc.usage != Usage():
            ctx.library.log_call(None, "qa", profile, exc.usage, course_id=ctx.course.id)
        raise
    used = billed_profile(result, profile)
    ctx.library.log_call(None, "qa", used, result.usage, course_id=ctx.course.id)
    return result.output, used.model, trimmed_note(assembled.trimmed)


# ---------- 附件 ----------


def _attachment_label(index: int, content: AttachmentContent) -> str:
    item = content.attachment
    pages = f"，{content.page_count} 页" if content.page_count > 1 else ""
    return f"[F{index}] 附件「{item.name}」（{item.size_text}{pages}）"


def _attachment_items(contents: Sequence[AttachmentContent], *, full: bool, vision: bool) -> list[Item]:
    """附件给模型看的文字。附件是学生自己提供的，不随课程证据一起裁剪。"""
    items: list[Item] = []
    for index, content in enumerate(contents, start=1):
        label = _attachment_label(index, content)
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


def _attachment_budget(profile: ModelProfile, contents: Sequence[AttachmentContent]) -> int:
    """图片也占上下文；按每页约 1200 token 预留，避免文字刚好塞满时超限。不支持看图时不传图片，不扣图片预算。"""
    images = sum(len(content.images) for content in contents) if profile.vision else 0
    return max(input_budget(profile, QA_BUDGET) - images * 1200, 5_000)


def _request_parts(text: str, ask: str, contents: Sequence[AttachmentContent], vision: bool) -> list[Part]:
    """文本在前，附件图片居中，问题在最后。"""
    parts: list[Part] = [TextPart(text)]
    if vision:
        for index, content in enumerate(contents, start=1):
            for page_no, data in content.images:
                parts.append(TextPart(f"附件 F{index}「{content.attachment.name}」第 {page_no} 页的图片："))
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


def _note_text(view: dict[str, Any]) -> str:
    return f"{view['label']}「{view['name']}」：{snippet(view['summary_md'], 600)}"


def _excerpt_text(view: dict[str, Any]) -> str:
    return f"{view['label']}：{view['text']}"


def _prompt(ctx: QAContext, name: str) -> str:
    settings = ctx.course.settings
    return load_prompt(name, subject=settings.subject or ctx.course.name, teaching=settings.teaching_description,
                       note_language=settings.note_language_name, term_rule=settings.term_rule,
                       instructions=instructions_block(ctx.course.instructions),
                       exam_plan=plan_block(ExamPlanStore(ctx.library).active(ctx.course), "qa"))
