"""批量添加多讲：把一次选中的多个音视频文件按命名归到各讲（纯函数，不依赖数据库和真实窗口）。

常见命名：
- ``第3讲-1.mp4`` / ``第三讲-2.mp4``：第 3 讲第 1、2 节；
- ``3-2.mp4`` / ``3.2.mp4`` / ``3_2.mp4``：第 3 讲第 2 节；
- ``L03_part2.mp4`` / ``Lecture 3 Part 2.mp4``：第 3 讲第 2 节；
- ``第3讲（上/中/下）``、``第3讲（前/后）``：按 1/2/3、1/2 节排序；
- ``第3讲/1.mp4``、``第3讲/2.mp4``：文件夹名是讲次，文件夹里的文件按自然顺序是各节；
- 其余文件：每个文件单独一讲，按文件名自然排序。

只有节号从 1 开始连续（1..N）时才把多个文件归为一讲的多节；日期式的 ``09-01``、``9.8``、
``26-09-01`` 以及无法判断的 ``3-2`` 单文件都退回“每个文件单独一讲”。讲次从 ``next_seq`` 开始
依次分配；已有讲次或批内重复只做标记，由调用方提示用户，绝不覆盖。
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Sequence

from .archive import natural_key, number_value

_NUMBER = r"\d+|[零〇一二两三四五六七八九十百千]+"
_CHINESE_LECTURE = re.compile(rf"^\s*第\s*(?P<num>{_NUMBER})\s*讲(?P<rest>.*)$")
_LECTURE_PREFIX = re.compile(
    r"^\s*(?:lecture|lec|l|chapter|ch)\s*[-_.]?\s*(?P<num>\d{1,3})(?P<rest>.*)$", re.IGNORECASE)
_DATE_THREE = re.compile(r"^\s*\d{1,4}\s*[-_.·]\s*\d{1,2}\s*[-_.·]\s*\d{1,2}(?:\D|$)")
_PART_PAIR = re.compile(r"^\s*(?P<lecture>\d{1,3})\s*[-_.·]\s*(?P<part>\d{1,3})(?P<rest>.*)$")
_PLAIN_NUMBER = re.compile(r"^\s*(?P<num>\d{1,3})\s*$")
_PART_IN_REST = re.compile(r"(?:part|pt|p|节|集)\s*[-_.]?\s*(?P<part>\d{1,3})", re.IGNORECASE)
_PART_NUMBER_BEFORE = re.compile(r"第\s*(?P<part>\d{1,3})\s*[节集]")
_TRAILING_PART = re.compile(r"^\s*[-_.·]?\s*(?P<part>\d{1,3})\s*$")
_CHINESE_SUFFIX = re.compile(r"[（(]?\s*(?P<suffix>上|中|下|前|后)\s*[)）]?")
_SUFFIX_PART = {"上": 1, "中": 2, "下": 3, "前": 1, "后": 2}


@dataclass(frozen=True)
class _StemMatch:
    lecture_no: int
    part_no: int | None
    kind: str  # explicit（第N讲/Lecture N）、plain（单个数字）、pair（N-M）


@dataclass
class _Group:
    lecture_no: int
    reliable: bool  # 讲次来自明确命名或文件夹，而不是有歧义的 N-M
    files: list[tuple[int | None, list[tuple[int, Any]], Path]]
    first: list[tuple[int, Any]]


@dataclass(frozen=True)
class BatchLecture:
    """预览表的一行：讲次、标题、包含的文件（按节排序）、冲突原因。"""

    seq: int
    title: str
    files: tuple[Path, ...]
    lecture_no: int | None = None
    conflict: bool = False
    conflict_reason: str = ""

    @property
    def part_count(self) -> int:
        return len(self.files)


def _part_from_rest(rest: str) -> int | None:
    found = _PART_NUMBER_BEFORE.search(rest)
    if found and int(found.group("part")) >= 1:
        return int(found.group("part"))
    found = _PART_IN_REST.search(rest)
    if found and int(found.group("part")) >= 1:
        return int(found.group("part"))
    found = _CHINESE_SUFFIX.search(rest)
    if found:
        return _SUFFIX_PART[found.group("suffix")]
    found = _TRAILING_PART.match(rest)
    return int(found.group("part")) if found and int(found.group("part")) >= 1 else None


def _match_stem(stem: str) -> _StemMatch | None:
    """从文件名（不含扩展名）里认出讲次和节号；日期和无法确定的命名返回 None。"""
    if _DATE_THREE.match(stem):
        return None  # 26-09-01 / 2026-09-01 这类日期
    found = _CHINESE_LECTURE.match(stem)
    if found:
        number = number_value(found.group("num"))
        return _StemMatch(number, _part_from_rest(found.group("rest")), "explicit") if number >= 1 else None
    found = _LECTURE_PREFIX.match(stem)
    if found:
        number = int(found.group("num"))
        return _StemMatch(number, _part_from_rest(found.group("rest")), "explicit") if number >= 1 else None
    found = _PART_PAIR.match(stem)
    if found:
        lecture_text = found.group("lecture")
        lecture_no, part_no = int(lecture_text), int(found.group("part"))
        if lecture_no < 1 or part_no < 1:
            return None
        if lecture_text.startswith("0") and len(lecture_text) > 1:
            return None  # 09-01 / 09.01 更像月-日，不按“讲-节”
        return _StemMatch(lecture_no, part_no, "pair")
    found = _PLAIN_NUMBER.match(stem)
    if found:
        number = int(found.group("num"))
        return _StemMatch(number, None, "plain") if number >= 1 else None
    return None


def _looks_date_like(stem: str) -> bool:
    """日期式目录/文件名：三段数字，或 09-01 这种带前导零的月-日。"""
    if _DATE_THREE.match(stem):
        return True
    found = _PART_PAIR.match(stem)
    if found:
        lecture_text = found.group("lecture")
        return lecture_text.startswith("0") and len(lecture_text) > 1
    return False


def plan_batch_lectures(
    paths: Sequence[str | Path],
    next_seq: int,
    existing_seqs: set[int] | frozenset[int] = frozenset(),
) -> list[BatchLecture]:
    """把文件列表排成预览行；同一讲的多个文件按节号/文件名自然顺序排在一起。"""
    unique: list[Path] = []
    seen: set[str] = set()
    for raw in paths:
        path = Path(raw)
        key = str(path).casefold()
        if key not in seen:
            seen.add(key)
            unique.append(path)

    groups: dict[int, _Group] = {}
    unnumbered: list[Path] = []
    for path in unique:
        match = _match_stem(path.stem)
        parent_name = path.parent.name
        parent = _match_stem(parent_name) if parent_name and parent_name not in (".", "..") else None
        parent_reliable = parent is not None and parent.kind in ("explicit", "plain")
        parent_ambiguous = (parent is not None and parent.kind == "pair") or _looks_date_like(parent_name)
        if parent_ambiguous and (match is None or match.kind in ("plain", "pair")):
            unnumbered.append(path)
            continue
        part_no: int | None
        if match is not None and match.kind == "explicit":
            lecture_no, part_no, reliable = match.lecture_no, match.part_no, True
        elif parent_reliable:
            lecture_no = parent.lecture_no if parent is not None else 0
            part_no = match.part_no if match is not None else None
            reliable = True
        elif match is not None and match.kind == "plain":
            lecture_no, part_no, reliable = match.lecture_no, None, True
        elif match is not None and match.kind == "pair":
            lecture_no, part_no, reliable = match.lecture_no, match.part_no, False
        else:
            unnumbered.append(path)
            continue
        group = groups.setdefault(lecture_no, _Group(lecture_no, reliable, [], natural_key(path.name)))
        group.reliable = group.reliable or reliable
        group.files.append((part_no, natural_key(path.name), path))

    numbered: list[_Group] = []
    for lecture_no in sorted(groups):
        group = groups[lecture_no]
        parts = [entry[0] for entry in group.files]
        count = len(group.files)
        keep = False
        if count == 1:
            keep = group.reliable
        elif all(part is not None for part in parts) and sorted(parts) == list(range(1, count + 1)):
            keep = True
        elif all(part is None for part in parts) and group.reliable:
            keep = True
        if keep:
            numbered.append(group)
        else:
            unnumbered.extend(entry[2] for entry in group.files)

    rows: list[BatchLecture] = []
    for group in numbered:
        files = sorted(group.files, key=lambda entry: (entry[0] if entry[0] is not None else 10**9, entry[1]))
        rows.append(BatchLecture(
            seq=group.lecture_no, title="", files=tuple(entry[2] for entry in files),
            lecture_no=group.lecture_no,
            conflict=group.lecture_no in existing_seqs,
            conflict_reason=(f"已存在第 {group.lecture_no} 讲，请修改讲次"
                             if group.lecture_no in existing_seqs else ""),
        ))
    used = {row.seq for row in rows}
    cursor = max(int(next_seq), (max(used) + 1) if used else 1)
    for path in sorted(unnumbered, key=lambda item: natural_key(item.name)):
        while cursor in used:
            cursor += 1
        rows.append(BatchLecture(seq=cursor, title="", files=(path,),
                                 conflict=cursor in existing_seqs,
                                 conflict_reason=(f"已存在第 {cursor} 讲，请修改讲次"
                                                  if cursor in existing_seqs else "")))
        used.add(cursor)
        cursor += 1

    counts = Counter(row.seq for row in rows)
    return [
        replace(row, conflict=True, conflict_reason="讲次在本批重复，请修改")
        if counts[row.seq] > 1 else row
        for row in rows
    ]
