"""问答导出：把单题或逐题作答结果渲染成 Markdown 与纯标准库 Word（.docx）。

- 支持单轮导出，也支持合并导出「最近一次整卷 + 后续追问重答」的最新完整作业；
- 跨轮合并时自动重编冲突的证据编号，保证出处一一对应、不互相覆盖；
- 选择题 ≥3 题时顶部生成答案速查表；默认导出纯净版（去掉 [N1] 引用编号、出处清单与状态标注），
  显式 `clean=False` 才带出处；
- Word 导出仅使用标准库 zipfile + xml.etree.ElementTree，不引入第三方依赖，公式保留可读文字。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any
from xml.etree import ElementTree as ET

from ..conversations import QATurn
from ..docx_render import DocxStyle, add_markdown_blocks, add_paragraph, add_table, new_document, pack_docx
from ..textnorm import demote_headings, strip_text_sources
from .qa import clean_citations, has_choice_prefix
from .qa_questions import topic_title
from .report_render import evidence_text

_CITE_ID = re.compile(r"\[([QMPENTF]\d+)\]")
# 表格分隔行：Markdown 纯净版删空依据列时要用（Word 侧的同名规则在 docx_render 里）
_TABLE_SEP_LINE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")
# 中文标点前不该有的悬空空格（纯净版导出统一去掉，含历史记录里已存在的）
_STRAY_PUNCT_SPACE = re.compile(r"[ \t]+(?=[，。；：、！？）》」】])")
# 删编号后残留的空括号（括号里只剩半角空白；全角空格留给填空题干，不删）
_EMPTY_PARENS = re.compile(r"[（(][ \t]*[）)]")
# 连排引用整组删掉后只剩分隔符的括号（「见（[N1]、[T2]）」→「见（、）」）：连括号一起去掉
_ORPHAN_SEP_PARENS = re.compile(r"[（(][ \t]*(?:[、，,；;][ \t]*)+[）)]")
# 只剩分隔符的位置（「依据 [N1]，[T2]。」→「依据 ，。」）：分隔符后面紧跟另一个分隔符、句末标点、右括号
# 或表格竖线（「| DNA | [N1]、[N2] |」）时去掉它，整列才会变空、被当作空依据列删掉
_ORPHAN_SEP = re.compile(r"[、，,；;](?=[、，,；;。！？：）)】]|[ \t]*[｜|]|$)")
# 连续 3 个以上换行（两个以上空行）压成 2 个：纯净版里列表与标题之间常被模型塞满空行
_BLANK_LINES = re.compile(r"\n{3,}")
# 旧回答在表格里专设的依据列（「| 依据 |」）：单元格里只写编号，剥掉编号后整列为空，纯净版连这一列一起去掉
_EVIDENCE_HEADERS = {"依据", "出处", "引用", "来源"}

_BASIS_LABELS = {
    "course": "课程有依据",
    "inference": "推断（不是老师讲的）",
    "none": "课程中没有找到依据",
    "error": "回答失败",
}


# 模型在推断区里重复写的「以下为通用知识，不是老师讲的：」声明；外层已有提示框时只保留外层。
_REDUNDANT_INFERENCE_PREFIX = re.compile(r"^以下(?:为|是)?[^：\n]{0,20}(?:不是|非)老师[^：\n]{0,8}[：:]\s*")


def strip_inference_prefix(text: str) -> str:
    """去掉重复的「以下为通用知识，不是老师讲的：」开头声明；不含「不是/非老师」字样的句子不动。"""
    result = str(text or "").lstrip()
    for _ in range(2):  # 最多剥两层，避免模型叠了两句
        stripped = _REDUNDANT_INFERENCE_PREFIX.sub("", result, count=1)
        if stripped == result:
            break
        result = stripped.lstrip()
    return result


def _next_evidence_id(prefix: str, evidence: dict[str, dict[str, Any]]) -> str:
    used = [int(eid[1:]) for eid in evidence if eid.startswith(prefix) and eid[1:].isdigit()]
    return f"{prefix}{(max(used, default=0) + 1)}"


def _rewrite_citations(text: str, mapping: dict[str, str]) -> str:
    if not mapping or not text:
        return text
    return _CITE_ID.sub(lambda m: f"[{mapping.get(m.group(1), m.group(1))}]", text)


def _merge_turn_evidence(turn: QATurn, merged_evidence: dict[str, dict[str, Any]]) -> dict[str, str]:
    """把一轮的证据并入合并表：编号没被占用（或内容相同）就沿用，冲突时按同一前缀顺延重编。

    返回该轮原编号→导出编号的映射，供 _rewrite_citations 改写正文里的引用。
    """
    remap: dict[str, str] = {}
    for eid, view in (turn.result.get("evidence") or {}).items():
        if not isinstance(view, dict) or not eid:
            continue
        existing = merged_evidence.get(eid)
        if existing is None or existing == view:
            merged_evidence[eid] = dict(view)
            remap[eid] = eid
        else:
            new_id = _next_evidence_id(eid[0], merged_evidence)
            merged_evidence[new_id] = {**view, "id": new_id}
            remap[eid] = new_id
    return remap


def _overlay_turn(
    by_index: dict[int, dict[str, Any]],
    order: list[int],
    merged_evidence: dict[str, dict[str, Any]],
    turn: QATurn,
) -> None:
    """把一轮追问的逐题结果覆盖到基底作业上，并为冲突的证据编号重新编号。"""
    remap = _merge_turn_evidence(turn, merged_evidence)
    for raw in turn.result.get("questions") or []:
        if not isinstance(raw, dict):
            continue
        try:
            index = int(raw["index"])
        except (KeyError, TypeError, ValueError):
            continue
        item = dict(raw)
        item["answer_md"] = _rewrite_citations(str(item.get("answer_md") or ""), remap)
        item["evidence"] = [remap.get(eid, eid) for eid in (item.get("evidence") or [])]
        if index not in by_index:
            order.append(index)
        by_index[index] = item


def _merge_single_turns(turns: Sequence[QATurn]) -> dict[str, Any]:
    """单题多轮：每一轮都是独立的一次问答，整段导出时逐轮保留，证据合并后统一重编。

    只有一轮的对话不走这里（返回值保持改动前的扁平结构，导出逐字不变）。
    """
    merged_evidence: dict[str, dict[str, Any]] = {}
    merged_turns: list[dict[str, Any]] = []
    for turn in turns:
        remap = _merge_turn_evidence(turn, merged_evidence)
        item = {
            **turn.result,
            "turn_id": turn.id,
            "question": turn.question,
            "created_at": turn.created_at,
            "answer_md": _rewrite_citations(str(turn.result.get("answer_md") or ""), remap),
        }
        if turn.result.get("final_answer_md"):
            item["final_answer_md"] = _rewrite_citations(str(turn.result["final_answer_md"]), remap)
        # 该轮的证据也按导出编号重写，避免同一份数据里留着两套编号
        item["evidence"] = {remap[eid]: merged_evidence[remap[eid]]
                            for eid in (turn.result.get("evidence") or {}) if eid in remap}
        merged_turns.append(item)
    return {
        "question": turns[-1].question,
        "created_at": turns[-1].created_at,
        "turns": merged_turns,
        "evidence": merged_evidence,
        "merged_reasks": 0,
    }


def merge_thread_questions(turns: Sequence[QATurn], turn_id: int | None = None) -> dict[str, Any]:
    """构建导出用的结果字典：指定 turn_id 导出单轮；否则合并最近一次整卷与后续重答。

    单题对话没有逐题作业：只有一轮时导出该轮（与改动前完全一致），多轮时整段导出（turns 列表）。
    """
    if not turns:
        raise ValueError("对话没有可导出的记录")
    if turn_id is not None:
        target = next((t for t in turns if t.id == turn_id), None)
        if target is None:
            raise ValueError(f"对话里没有编号为 {turn_id} 的问答")
        return {**target.result, "question": target.question, "created_at": target.created_at, "merged_reasks": 0}
    multi_positions = [i for i, t in enumerate(turns) if t.result.get("questions")]
    if not multi_positions:
        if len(turns) > 1:
            return _merge_single_turns(turns)
        last = turns[-1]
        return {**last.result, "question": last.question, "created_at": last.created_at, "merged_reasks": 0}
    # 找到最近一次非追问整卷作基底（没有非追问整卷时取最早的多题轮）
    base_pos = next(
        (i for i in reversed(multi_positions) if not turns[i].result.get("reask")),
        multi_positions[0],
    )
    base = turns[base_pos]
    by_index: dict[int, dict[str, Any]] = {}
    order: list[int] = []
    merged_evidence = {k: dict(v) for k, v in (base.result.get("evidence") or {}).items() if isinstance(v, dict)}
    for item in base.result.get("questions") or []:
        if isinstance(item, dict) and "index" in item:
            idx = int(item["index"])
            by_index[idx] = dict(item)
            order.append(idx)
    merged_reasks = 0
    for turn in turns[base_pos + 1:]:
        if not turn.result.get("questions"):
            continue
        if not turn.result.get("reask"):
            break
        _overlay_turn(by_index, order, merged_evidence, turn)
        merged_reasks += 1
    questions = [by_index[idx] for idx in order if idx in by_index]
    cited = list(dict.fromkeys(eid for item in questions for eid in (item.get("evidence") or [])))
    coverage = {
        "total": len(questions),
        "grounded": sum(1 for q in questions if q.get("basis") == "course"),
        "inferred": sum(1 for q in questions if q.get("basis") == "inference"),
        "missing": sum(1 for q in questions if q.get("basis") not in ("course", "inference", "error")),
        "failed": sum(1 for q in questions if q.get("basis") == "error"),
    }
    return {
        **base.result,
        "question": base.question,
        "created_at": turns[-1].created_at,
        "questions": questions,
        "question_count": len(questions),
        "coverage": coverage,
        "evidence": {eid: merged_evidence[eid] for eid in cited if eid in merged_evidence},
        "merged_reasks": merged_reasks,
    }


def _strip_citations(text: str, evidence: dict[str, Any]) -> str:
    """纯净版：去掉证据编号，再去掉文字出处（「〔第 3 讲 12:34〕」等），并清掉留下的孤立分隔符、空括号
    与整列为空的「依据」列。"""
    if not text:
        return ""
    valid_ids = set(evidence)
    # 没有 evidence 时也按通用编号正则剥掉孤立编号：旧回答里 evidence 为空、正文却仍带 [N1] 的情况
    cleaned = clean_citations(text, set(), strip_only=valid_ids or None)[0].strip()
    cleaned = strip_text_sources(cleaned)
    cleaned = _ORPHAN_SEP_PARENS.sub("", cleaned)
    while True:  # 叠在一起的分隔符要清到不再变化（「甲、，。乙」→「甲。乙」）
        shrunk = _ORPHAN_SEP.sub("", cleaned)
        if shrunk == cleaned:
            break
        cleaned = shrunk
    cleaned = _STRAY_PUNCT_SPACE.sub("", cleaned)
    # 删掉编号后可能只剩一对空括号（模型爱写「（[N1]）」）：连括号一起去掉，别让纯净版满篇「（）」
    return _drop_empty_evidence_columns(_EMPTY_PARENS.sub("", cleaned))


def _drop_empty_evidence_columns(text: str) -> str:
    """表格里专设的「依据」列剥掉编号后整列变空：连表头和这一列一起去掉（只动整列为空的列）。"""
    if "|" not in text:
        return text
    result: list[str] = []
    block: list[str] = []

    def flush() -> None:
        if block:
            result.extend(_drop_columns(block) if len(block) >= 2 and _TABLE_SEP_LINE.match(block[1].strip())
                          else block)
            block.clear()

    for line in text.split("\n"):
        if line.strip().startswith("|"):
            block.append(line)
        else:
            flush()
            result.append(line)
    flush()
    return "\n".join(result)


def _drop_columns(block: Sequence[str]) -> list[str]:
    """一个 Markdown 表格块：整列都空、且表头是依据类字样的列去掉；表头对齐的行、列数不一致的表不动。"""
    rows = [line.strip().strip("|").split("|") for line in block]
    width = len(rows[0])
    if width < 2 or any(len(row) != width for row in rows):
        return block
    keep = [index for index, head in enumerate(rows[0])
            if not (head.strip() in _EVIDENCE_HEADERS
                    and all(row[index].strip() == "" for row in rows[2:]))]
    if len(keep) == width:
        return block
    return ["|" + "|".join(row[index] for index in keep) + "|" for row in rows]


def _item_title(item: dict[str, Any]) -> str:
    if item.get("topic"):  # 复习要点：标题用原编号 + 这一条的名字，不写成「第 N 题」
        label = str(item.get("label") or item.get("index") or "")
        return f"{label}. {topic_title(str(item.get('question') or ''), limit=40)}"
    index = item.get("index", "")
    label = str(item.get("label") or "")
    extra = f"（{label}）" if label and label != str(index) else ""
    return f"第 {index} 题{extra}"


def choice_quick_entries(questions: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """选择题答案速查条目（网页速查条与导出速查表共用）；客观题少于 3 道时返回空。"""
    choice_items = [
        q for q in questions
        if isinstance(q, dict) and (q.get("is_choice") or q.get("choice") or q.get("inferred_choice"))
    ]
    if len(choice_items) < 3:
        return []
    entries: list[dict[str, Any]] = []
    for item in choice_items:
        label = str(item.get("label") or item.get("index", ""))
        raw_basis = str(item.get("basis") or "none")
        if raw_basis == "course" and item.get("choice"):
            ans = str(item["choice"])
            state = "course"
        elif item.get("inferred_choice"):
            ans = f"{item['inferred_choice']}（推断）"
            state = "inference"
        elif raw_basis == "inference":
            ans = "推断"
            state = "inference"
        elif raw_basis == "error":
            ans = "失败"
            state = "error"
        else:
            ans = "—"
            state = "none"
        entries.append({"index": item.get("index", ""), "label": label, "answer": ans, "basis": state})
    return entries


def _choice_key_rows(questions: Sequence[dict[str, Any]]) -> list[tuple[str, str]]:
    """选择题答案速查条目：(显示题号, 选项或状态)；客观题少于 3 道时返回空。"""
    return [(entry["label"], entry["answer"]) for entry in choice_quick_entries(questions)]


def _coverage_line(data: dict[str, Any], *, clean: bool = False) -> str:
    cov = data.get("coverage") or {}
    unit = "条" if data.get("topic_outline") else "题"  # 复习要点按「条」计数
    total = cov.get("total", len(data.get("questions") or []))
    grounded = cov.get("grounded", 0)
    parts = [
        f"共 {total} {unit}",
        f"课程有依据 {grounded} {unit}",
        f"推断 {cov.get('inferred', 0)} {unit}",
        f"未找到 {cov.get('missing', 0)} {unit}",
    ]
    if cov.get("failed"):
        parts.append(f"回答失败 {cov['failed']} {unit}")
    if clean and not any(cov.get(key) for key in ("inferred", "missing", "failed")):
        line = parts[0]  # 全部题都有课程依据：纯净版不再逐项罗列，只写题数
    else:
        line = "：".join([parts[0], "，".join(parts[1:])])
    if data.get("merged_reasks"):
        line += f"（已合并 {data['merged_reasks']} 轮后续重答结果）"
    return line


def _tidy_markdown(text: str) -> str:
    """纯净版收尾：连续 3 个以上换行压成 2 个（带出处版保持原样）。"""
    return _BLANK_LINES.sub("\n\n", text)


def _status_label(item: dict[str, Any], *, clean: bool) -> str:
    """题目标题后的状态标注：纯净版里有课程依据的题不再标注（正文里已经能看出有依据）。"""
    basis = str(item.get("basis") or "none")
    if clean and basis == "course":
        return ""
    if basis == "none" and item.get("topic"):  # 复习要点：只说这一条没检索到，不说整门课没有
        return "（这一条在本次给出的证据里没有找到依据）"
    return f"（{_BASIS_LABELS.get(basis, '课程中没有找到依据')}）"


def _answer_body(item: dict[str, Any], evidence: dict[str, Any], *, clean: bool) -> str:
    text = str(item.get("answer_md") or "").strip()
    return _strip_citations(text, evidence) if clean else text


def _evidence_lines(evidence: dict[str, Any]) -> list[str]:
    """带出处版文末的「## 参考出处」清单（Markdown）。"""
    lines = ["", "## 参考出处", ""]
    for eid, view in evidence.items():
        if isinstance(view, dict):
            lines.append(f"- **[{eid}]** {evidence_text(view)}")
    return lines


def render_qa_markdown(course_name: str, data: dict[str, Any], *, clean: bool = True) -> str:
    """把问答结果渲染为 Markdown（默认 clean=True：去掉证据编号并省略文末出处清单）。"""
    evidence = data.get("evidence") or {}
    questions = data.get("questions") or []
    if not questions:
        text = _render_single_markdown(course_name, data, evidence, clean=clean)
        return _tidy_markdown(text) if clean else text
    lines = [f"# {course_name} · 逐题作答" if not data.get("topic_outline")
             else f"# {course_name} · 复习要点逐条整理", "", _coverage_line(data, clean=clean)]
    choice_rows = _choice_key_rows(questions)
    if choice_rows:
        lines += ["", "## 答案速查表", ""]
        lines += _markdown_choice_table(choice_rows)
    seen_shared: set[str] = set()
    for item in questions:
        shared = str(item.get("shared") or "").strip()
        if shared and shared not in seen_shared:
            seen_shared.add(shared)
            lines += ["", "## 共用材料", "", shared]
        title = f"## {_item_title(item)}{_status_label(item, clean=clean)}"
        if item.get("topic"):  # 要点标题已经带着这一条本身，不再重复一行「题目」
            lines += ["", title]
        else:
            lines += ["", title, "", f"**题目**：{item.get('question', '')}"]
        body = demote_headings(_answer_body(item, evidence, clean=clean), 3)
        if item.get("basis") == "course" and item.get("choice") and not has_choice_prefix(body, str(item["choice"])):
            lines += ["", f"**答案**：{item['choice']}"]
        if body:
            lines += ["", body]
        extra = _inference_text(item)
        if extra:
            lines += ["", f"> 推断（不是老师讲的，不要直接背）：{demote_headings(extra, 3)}"]
        if not clean and item.get("kps"):
            kp_names = "、".join(f"K{kp['key']} {kp['name']}" for kp in item["kps"])
            lines += ["", f"*相关知识点：{kp_names}*"]
    if not clean and evidence:
        lines += _evidence_lines(evidence)
    text = "\n".join(lines).strip() + "\n"
    return _tidy_markdown(text) if clean else text


def _render_single_markdown(
    course_name: str, data: dict[str, Any], evidence: dict[str, Any], *, clean: bool,
) -> str:
    turns = data.get("turns") or []
    if turns:  # 单题多轮：整段导出每一轮
        return _render_thread_markdown(course_name, evidence, turns, clean=clean)
    lines = [f"# {course_name} · 问答记录", "", f"**问题**：{data.get('question', '')}"]
    answer = str(data.get("answer_md") or "").strip()
    if clean:
        answer = _strip_citations(answer, evidence)
    answer = demote_headings(answer, 3)
    if answer:
        lines += ["", answer]
    final = str(data.get("final_answer_md") or "").strip()
    if final:
        lines += ["", "## 完整答案", "",
                  demote_headings(_strip_citations(final, evidence) if clean else final, 3)]
    supplement = strip_inference_prefix(str(data.get("supplement_md") or "").strip())
    if supplement:
        lines += ["", "## 课程内容之外的补充（不是老师讲的）", "", demote_headings(supplement, 3)]
    if not clean and evidence:
        lines += _evidence_lines(evidence)
    return "\n".join(lines).strip() + "\n"


def _render_thread_markdown(
    course_name: str, evidence: dict[str, Any], turns: Sequence[dict[str, Any]], *, clean: bool,
) -> str:
    """单题多轮：按「## 第 N 问：问题」逐轮导出回答；带出处版在文末给合并后的「## 参考出处」。"""
    lines = [f"# {course_name} · 问答记录"]
    for number, turn in enumerate(turns, start=1):
        lines += ["", f"## 第 {number} 问：{turn.get('question', '')}"]
        answer = str(turn.get("answer_md") or "").strip()
        if clean:
            answer = _strip_citations(answer, evidence)
        if answer:
            lines += ["", demote_headings(answer, 3)]
        final = str(turn.get("final_answer_md") or "").strip()
        if final:
            lines += ["", "### 完整答案", "",
                      demote_headings(_strip_citations(final, evidence) if clean else final, 3)]
        supplement = strip_inference_prefix(str(turn.get("supplement_md") or "").strip())
        if supplement:
            lines += ["", "### 课程内容之外的补充（不是老师讲的）", "", demote_headings(supplement, 3)]
    if not clean and evidence:
        lines += _evidence_lines(evidence)
    return "\n".join(lines).strip() + "\n"


def _markdown_choice_table(rows: Sequence[tuple[str, str]], per_row: int = 5) -> list[str]:
    cols = min(per_row, len(rows))
    header = "| " + " | ".join(["题号 | 答案"] * cols) + " |"
    sep = "| " + " | ".join(["--- | ---"] * cols) + " |"
    out = [header, sep]
    for start in range(0, len(rows), cols):
        chunk = list(rows[start:start + cols])
        while len(chunk) < cols:
            chunk.append(("", ""))
        out.append("| " + " | ".join(f"{num} | {ans}" for num, ans in chunk) + " |")
    return out


def _inference_text(item: dict[str, Any]) -> str:
    parts = []
    if item.get("inferred_choice"):
        parts.append(f"推断选项：{item['inferred_choice']}")
    if item.get("inferred_md"):
        parts.append(strip_inference_prefix(str(item["inferred_md"]).strip()))
    if item.get("supplement_md"):
        parts.append(strip_inference_prefix(str(item["supplement_md"]).strip()))
    return "\n".join(part for part in parts if part)


def _docx_choice_table(body: ET.Element, rows: Sequence[tuple[str, str]], per_row: int = 5) -> None:
    cols = min(per_row, len(rows))
    flat_rows: list[list[str]] = []
    for start in range(0, len(rows), cols):
        chunk = list(rows[start:start + cols])
        while len(chunk) < cols:
            chunk.append(("", ""))
        flat_rows.append([val for pair in chunk for val in pair])
    add_table(body, ["题号", "答案"] * cols, flat_rows)


def _docx_evidence(body: ET.Element, evidence: dict[str, Any]) -> None:
    """带出处版文末的「参考出处」清单（Word）。"""
    add_paragraph(body, "参考出处", style="Heading2")
    for eid, view in evidence.items():
        if isinstance(view, dict):
            add_paragraph(body, evidence_text(view), bold_prefix=f"[{eid}] ", said=str(eid).startswith("Q"))


def _docx_thread(
    body: ET.Element, course_name: str, evidence: dict[str, Any],
    turns: Sequence[dict[str, Any]], *, clean: bool,
) -> None:
    """单题多轮：每题一段「第 N 问」，逐轮导出回答；带出处版在文末给合并后的「参考出处」。"""
    add_paragraph(body, f"{course_name} · 问答记录", style="Heading1")
    for number, turn in enumerate(turns, start=1):
        add_paragraph(body, f"第 {number} 问：{turn.get('question', '')}", style="Heading2")
        answer = str(turn.get("answer_md") or "").strip()
        add_markdown_blocks(body, demote_headings(_strip_citations(answer, evidence) if clean else answer, 3),
            base_heading=3)
        if turn.get("final_answer_md"):
            add_paragraph(body, "完整答案", style="Heading3")
            final = str(turn["final_answer_md"]).strip()
            add_markdown_blocks(body, demote_headings(_strip_citations(final, evidence) if clean else final, 3),
                base_heading=3)
        if turn.get("supplement_md"):
            add_paragraph(body, "课程内容之外的补充（不是老师讲的）", style="Heading3")
            add_markdown_blocks(body, demote_headings(strip_inference_prefix(str(turn["supplement_md"])), 3),
                base_heading=3)
    if not clean and evidence:
        _docx_evidence(body, evidence)


def render_qa_docx(course_name: str, data: dict[str, Any], *, clean: bool = True,
                   style: DocxStyle = DocxStyle()) -> bytes:
    """把问答结果导出为标准 OOXML Word 文档（.docx 字节流），不依赖第三方库；默认纯净版。"""
    document, body = new_document()
    evidence = data.get("evidence") or {}
    questions = data.get("questions") or []
    if not questions:
        if data.get("turns"):
            _docx_thread(body, course_name, evidence, data["turns"], clean=clean)
        else:
            add_paragraph(body, f"{course_name} · 问答记录", style="Heading1")
            add_paragraph(body, str(data.get("question") or ""), bold_prefix="问题：")
            answer = str(data.get("answer_md") or "").strip()
            add_markdown_blocks(body, demote_headings(_strip_citations(answer, evidence) if clean else answer, 3),
                base_heading=3)
            if data.get("final_answer_md"):
                add_paragraph(body, "完整答案", style="Heading2")
                final = str(data["final_answer_md"]).strip()
                add_markdown_blocks(body, demote_headings(_strip_citations(final, evidence) if clean else final, 3),
                    base_heading=3)
            if data.get("supplement_md"):
                add_paragraph(body, "课程内容之外的补充（不是老师讲的）", style="Heading2")
                add_markdown_blocks(body, demote_headings(strip_inference_prefix(str(data["supplement_md"])), 3),
                    base_heading=3)
    else:
        add_paragraph(body, f"{course_name} · 复习要点逐条整理" if data.get("topic_outline")
                      else f"{course_name} · 逐题作答", style="Heading1")
        add_paragraph(body, _coverage_line(data, clean=clean))
        choice_rows = _choice_key_rows(questions)
        if choice_rows:
            add_paragraph(body, "答案速查表", style="Heading2")
            _docx_choice_table(body, choice_rows)
        seen_shared: set[str] = set()
        for item in questions:
            shared = str(item.get("shared") or "").strip()
            if shared and shared not in seen_shared:
                seen_shared.add(shared)
                add_paragraph(body, "共用材料", style="Heading2")
                add_markdown_blocks(body, shared)
            status = _status_label(item, clean=clean)
            add_paragraph(body, f"{_item_title(item)}{status}", style="Heading2")
            if not item.get("topic"):  # 要点标题已经带着这一条本身，不再重复一行「题目」
                add_paragraph(body, str(item.get("question") or ""), bold_prefix="题目：")
            text = demote_headings(_answer_body(item, evidence, clean=clean), 3)
            if item.get("basis") == "course" and item.get("choice") and not has_choice_prefix(text, str(item["choice"])):
                add_paragraph(body, str(item["choice"]), bold_prefix="答案：")
            add_markdown_blocks(body, text)
            extra = _inference_text(item)
            if extra:
                add_paragraph(body, extra, bold_prefix="推断（不是老师讲的，不要直接背）：")
            if not clean and item.get("kps"):
                kp_names = "、".join(f"K{kp['key']} {kp['name']}" for kp in item["kps"])
                add_paragraph(body, f"相关知识点：{kp_names}")
    if not clean and evidence:
        _docx_evidence(body, evidence)
    return pack_docx(document, style=style)
