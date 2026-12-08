"""考前报告导出为 Markdown（网页用同一份 JSON 渲染）；evidence_text 也给问答的出处链接作悬停提示。

导出只给结论：生成时间与范围、考试方案、考点和它的考前速记（没有速记时用完整要点）。
模型档案名、warnings、星级判定图例、老师原话和证据编号都不写进导出。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ..exam_plans import PlanQuestionType, is_phantom_other_type
from ..render import table_cell
from ..textnorm import demote_headings
from ..timecode import format_ms

Lines = list[str]
OTHER_TYPE_NAME = "其他"  # 旧版本表格里的默认题型名：空白行导出时过滤掉


def evidence_text(view: dict[str, Any]) -> str:
    """一条证据的文字：原话附讲次和时间，题目附出处和题型，课件页附页码，例题附讲次；
    问答另有笔记要点（N）和转写片段（T）。"""
    kind = view["id"][0]
    if kind == "Q":  # 外语原话写中文意思（分析结果全中文）；原话本来就是中文时写原话
        return f"「{view.get('meaning') or view['quote']}」（{view['label']}，{_lecture(view)}）"
    if kind == "M":
        content = " ".join(view["content_md"].split())
        return f"「{view['title']}」{view['label']}（{view['type']}）：{content[:160]}"
    if kind == "P":
        return f"课件 {view['label']}" + (f"：{view['title']}" if view.get("title") else "")
    if kind == "N":
        return f"笔记「{view['name']}」（{_lecture(view)}）"
    if kind == "T":  # 转写是原文（可能是外语），提示里只写位置
        return f"转写片段（{_lecture(view)}）"
    if kind == "F":  # 学生随问题上传的附件
        return f"附件「{view['name']}」"
    return f"例题「{view['title']}」（{_lecture(view)}）"


def _lecture(view: dict[str, Any]) -> str:
    when = f" {format_ms(view['t'])}" if view.get("t") is not None else ""
    return f"第{view['seq']}讲{when}"


def render_report_markdown(title: str, result: dict[str, Any]) -> str:
    """按可能考到的程度列出考点：名称、星级、可能题型、考前速记（没有速记时用完整要点）。"""
    lines = [f"# {result['course']} · {title}", "", *_meta(result)]
    if result.get("version", 1) < 2:
        lines += ["", "> 这是旧版报告，只保留了考点名称；重新生成可得到知识点要点。", ""]
        return "\n".join(lines + [f"{row['rank']}. {row['name']}" for row in result.get("priorities", [])]) + "\n"
    # 方案与答题要求先写：没有有效方案行时「答题要求」照样要有
    lines += _plan_lines(result)
    # 分组由 visible_groups 决定：旧报告只剩空白「其他」行时它返回空列表，退回下面 v2 的无分组写法
    groups = visible_groups(result)
    if groups:  # version 3：按考试方案的题型分组
        by_rank = {point["rank"]: point for point in result["points"]}
        for group in groups:
            row = next((t for t in plan_rows(result) if t["name"] == group["type"]), None)
            lines += ["", f"## {group['type']}" + (f"（{type_brief(row)}）" if row and type_brief(row) else "")]
            if not group["ranks"]:
                candidates = group.get("candidates")
                elsewhere = group.get("assigned_elsewhere")
                if candidates is None:
                    lines += ["", "（这种题型没有排进前列的考点）"]
                elif candidates > 0:
                    lines += ["", f"（有 {candidates} 个知识点适合这种题型，但没排进本次报告的前 "
                                  f"{len(result['points'])} 个，可以在总复习里查看）"]
                elif elsewhere is not None and elsewhere > 0:
                    lines += ["", f"（有 {elsewhere} 个知识点适合这种题型，但已经按其他题型排进本次报告）"]
                else:
                    lines += ["", "（方案里有这种题型，但所选范围的笔记里没有标注适合它的知识点；"
                                  "可以扩大范围，或按方案重新整理笔记）"]
            # 组内从 1 重新编号：全局名次在按题型分组后不再连续，读起来容易迷路
            for number, rank in enumerate(group["ranks"], start=1):
                lines += _point_lines(by_rank[rank], "###", number=number, group_type=group["type"])
    else:
        for point in result["points"]:
            lines += _point_lines(point, "##")
    if result["excluded"]:
        lines += ["", "## 不考的知识点", "", *(f"- {item['name']}" for item in result["excluded"])]
    return "\n".join(lines) + "\n"


def _point_lines(point: dict[str, Any], heading: str, *, number: int | None = None,
                 group_type: str | None = None) -> list[str]:
    """一个考点：名次、名称、星级，接着可能题型，最后是考前速记（旧报告或提炼失败时用完整要点）。

    按题型分组时组内从 1 编号；与组名相同的题型不再重复写，其余题型写成「另可能考：…」。
    正文里的标题压到考点标题的下一级，避免与考点抢同级大纲。
    """
    stars = "★" * point["priority"] if point.get("priority") else ""
    rank = number if number is not None else point["rank"]
    lines = ["", f"{heading} {rank}. {point['name']} {stars}".rstrip()]
    types = [t for t in point.get("types") or [] if t]
    if group_type is not None:
        others = [t for t in types if t != group_type]
        if others:
            lines += ["", f"另可能考：{'、'.join(others)}"]
    elif types := [t for t in types if t != OTHER_TYPE_NAME]:
        # 不分组时「其他」只会来自旧方案里的空白占位题型，没有信息量，不写
        lines += ["", f"可能题型：{'、'.join(types)}"]
    body = point.get("brief_md") or point.get("summary_md") or ""
    return lines + ["", demote_body_headings(body, 4 if group_type is not None else 3)]


def demote_body_headings(text: str, min_level: int) -> str:
    """把正文里的 Markdown 标题压到至少 min_level 级（代码块里的井号不动）；实现统一在 textnorm。"""
    return demote_headings(text, min_level)


def type_brief(row: dict[str, Any]) -> str:
    """题型分值的简短说明，如「5 题 × 4 分 = 20 分，占 20%」。"""
    parts = []
    if row["count"] and row["points_each"]:
        parts.append(f"{row['count']} 题 × {row['points_each']:g} 分 = {row['total_points']:g} 分")
    elif row["total_points"]:
        parts.append(f"共 {row['total_points']:g} 分")
    elif row["count"]:
        parts.append(f"{row['count']} 题")
    if row["share"]:
        parts.append(f"占 {row['share']:.0%}")
    return "，".join(parts)


def _row_value(row: Mapping[str, Any] | Any, name: str) -> Any:
    """方案表的一列：报告 JSON 里是字典，页面也可能直接传 PlanQuestionType。"""
    if isinstance(row, Mapping):
        return row.get(name)
    return getattr(row, name, None)


def is_blank_other_row(row: Mapping[str, Any] | Any) -> bool:
    """旧报告方案表里的空白「其他」行：名称是「其他」，没有题数、分值和说明。"""
    item = PlanQuestionType(
        name=str(_row_value(row, "name") or ""),
        count=int(_row_value(row, "count") or 0),
        points_each=float(_row_value(row, "points_each") or 0),
        total_points=float(_row_value(row, "total_points") or 0),
        note=str(_row_value(row, "note") or ""),
    )
    return is_phantom_other_type(item)


def plan_rows(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """导出用的方案表行：空白「其他」行不写（新报告在生成时已清理，旧报告在渲染时过滤）。"""
    return [row for row in result.get("plan_table") or [] if not is_blank_other_row(row)]


def plan_has_numbers(plan_table: Sequence[Mapping[str, Any] | Any]) -> bool:
    """方案表里任一行写明了题数、分值或占比时为真；全都没写时导出压成一行（页面也用它决定排版）。"""
    return any(_row_value(row, "count") or _row_value(row, "points_each") or _row_value(row, "total_points")
               or _row_value(row, "share") for row in plan_table)


def visible_groups(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """导出用的题型分组：空白「其他」形成的空组不写。

    旧报告只剩空白「其他」行时，方案里其实没有任何有效题型：此时即使「其他」组里还留着考点，
    也不按题型分组（否则页面会出现「其他 · N 个考点」和指向不存在题型的链接），降级为无分组清单。
    """
    groups = [group for group in result.get("groups") or []
              if group.get("ranks") or str(group.get("type") or "").strip() != OTHER_TYPE_NAME]
    if plan_rows(result):
        return groups
    ranked = [group for group in groups if group.get("ranks")]
    if ranked and all(str(group.get("type") or "").strip() == OTHER_TYPE_NAME for group in ranked):
        return []
    return groups


def _plan_lines(result: dict[str, Any]) -> list[str]:
    rows = plan_rows(result)
    lines: Lines = []
    if rows:  # 旧报告可能只剩空白「其他」行：那就不写这一段，避免只有一个空标题
        lines += ["", "## 题型与分值（考试方案）" + (f"：{result['plan_form']}" if result.get("plan_form") else "")]
        if not plan_has_numbers(rows):
            # 题数和分值都没写时不画满屏「未提及」的表格，压成一行；备注多是出处说明，这里不写
            names = "、".join(str(row["name"]).strip() for row in rows if str(row.get("name") or "").strip())
            lines += ["", f"题型：{names}（分值未公布）" if names else "题型的题数和分值未公布"]
        else:
            lines += ["", "| 题型 | 分值 | 说明 |", "| --- | --- | --- |"]
            seen: set[str] = set()
            for row in rows:
                note = str(row.get("note") or "").strip()
                cell = "" if note in seen else table_cell(row.get("note") or "")  # 同一句备注只写一次
                seen.add(note)
                lines.append(f"| {table_cell(row['name'])} | {type_brief(row) or '未提及'} | {cell} |")
    if result.get("answer_rules"):
        lines += ["", "**答题要求**", ""]
        lines += [f"- {'［' + r['type'] + '］' if r['type'] else ''}{r['text']}" for r in result["answer_rules"]]
    return lines


def _meta(result: dict[str, Any]) -> list[str]:
    """导出的头部信息：只有生成时间和范围（模型档案名不写进导出）。"""
    scope = result["scope"]
    lectures = "第 " + "、".join(map(str, scope["lectures"])) + " 讲" if scope["lectures"] else "全部讲"
    materials = "、".join(scope["materials"]) if scope["materials"] else "全部资料"
    return [f"生成时间：{result['generated_at'].replace('T', ' ')}｜范围：{lectures}；{materials}"]


PRIORITY_LEGEND = ("星级与课程页、总复习相同：★★★ 老师提示考试或明确划重点，或出现在往年真题、模拟题、复习提纲里；"
                   "★★ 强调、易错或多次讲到；★ 一般。")
