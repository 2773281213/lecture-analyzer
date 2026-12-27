"""课程工作区：把书库里一门课的资料导出为只读目录，作为 Harness 会话的 cwd。

- 目录在书库之外的本机缓存（apphome.harness_cache_root），避免云同步盘冲突；
- 每次同步按内容指纹判断是否需要重写；重写即整体重建，被 Harness 改动/新增的文件自然被覆盖/删除（哈希校验恢复）；
- 不含绝对路径与密钥；Harness 永远接触不到 lecture.db。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ...apphome import harness_cache_root
from ...library import Library, LibraryError, safe_name
from ..base import Part, TextPart

# QA 问答的工作区提示（只在实际挂载工作区时注入；未挂载的最终执行路径会用 strip_workspace_hints 剥掉）
WORKSPACE_HINT = """本会话可在课程工作区中按需查阅资料：工作区根目录的 INDEX.md 是导览，lectures/ 下每讲有 笔记.md 与 转写.txt（[S编号][时间]），materials/ 下有页面文字、拆出的题目与页面图片。可以用 Read / Glob / Grep 查阅这些文件。
重要：如果输入里没有直接答案，**必须**先用 Grep/Read 在工作区检索问题里的关键词或专有名词，把查到的原文写进 answer_md 并按下面格式注明出处；在检索之前不得回答「课程内容里没有提到」。只有确实检索不到时才说明「课程内容里没有提到」。
从工作区自行查到的内容，在句末用「〔第 X 讲 HH:MM〕」或「〔《资料名》第 P 页〕」注明出处（用六角括号）；这类出处只写在句末，不要写进标题和表格单元格，也不要新造输入里没有的证据编号。
"""
SCOPED_WORKSPACE_HINT = """本会话限定只用第 {seq} 讲，可在课程工作区中只读查阅这一讲的文件：只限 `lectures/{seq:02d}_*/` 下的 `笔记.md` 与 `转写.txt`（[S编号][时间]），可以用 Read / Glob / Grep 查阅该文件夹；**严禁查阅其他讲次文件夹、`INDEX.md` 或 `materials/` 资料目录**。
重要：如果输入里没有直接答案，**必须**先用 Grep/Read 在第 {seq} 讲工作区文件夹里检索关键词，把查到的原文写进 answer_md，并在句末用「〔第 {seq} 讲 HH:MM〕」注明出处（用六角括号）；这类出处只写在句末，不要写进标题和表格单元格；在查阅第 {seq} 讲之前不得回答「课程内容里没有提到」。不要新造输入里没有的证据编号。
"""
WORKSPACE_CANDIDATES_NOTE = "工作区可能包含相关内容的资料文件（建议优先用 Read / Grep 查阅）："
# QA 注入工作区提示时的专用边界标记：正常提示词和资料里不会自然出现，剥离时只删这一对标记及其内容
WORKSPACE_HINT_BEGIN = "⟦LEC_WORKSPACE_HINT_BEGIN⟧"
WORKSPACE_HINT_END = "⟦LEC_WORKSPACE_HINT_END⟧"


def wrap_workspace_hint(text: str) -> str:
    """把 QA 追加的工作区提示段包进专用标记，供最终按是否挂载精确剥离或还原。"""
    return f"\n\n{WORKSPACE_HINT_BEGIN}{text}{WORKSPACE_HINT_END}"


def _workspace_hint_suffix_bounds(text: str) -> tuple[int, int, int] | None:
    """定位文本末尾由 wrap_workspace_hint() 追加的最后一段。

    返回 (段起点, 内容起点, 结束标记起点)；只认以 END 结尾、最后一个 "\\n\\nBEGIN"
    与结尾之间没有别的 END 的一段。原文里的标记对及其后续文字不参与定位。
    """
    if not text.endswith(WORKSPACE_HINT_END):
        return None
    prefix = "\n\n" + WORKSPACE_HINT_BEGIN
    start = text.rfind(prefix)
    if start < 0:
        return None
    content_start = start + len(prefix)
    end = len(text) - len(WORKSPACE_HINT_END)
    if end < content_start or WORKSPACE_HINT_END in text[content_start:end]:
        return None
    return start, content_start, end


def _rewrite_workspace_hint_suffix(text: str, *, keep_content: bool) -> str:
    bounds = _workspace_hint_suffix_bounds(text)
    if bounds is None:
        return text
    start, content_start, end = bounds
    if keep_content:
        return text[:start] + "\n\n" + text[content_start:end]
    return text[:start]


def _rewrite_workspace_hints(
    system: str | None, parts: Sequence[Part], *, keep_content: bool
) -> tuple[str | None, list[Part]]:
    if system:
        system = _rewrite_workspace_hint_suffix(system, keep_content=keep_content)
    cleaned: list[Part] = []
    for part in parts:
        if isinstance(part, TextPart):
            text = _rewrite_workspace_hint_suffix(part.text, keep_content=keep_content)
            if text != part.text:
                cleaned.append(TextPart(text))
                continue
        cleaned.append(part)
    return system, cleaned


def strip_workspace_hints(system: str | None, parts: Sequence[Part]) -> tuple[str | None, list[Part]]:
    """整段删除 QA 追加在文本末尾的工作区提示标记段（最终未挂载工作区时使用）。"""
    return _rewrite_workspace_hints(system, parts, keep_content=False)


def unwrap_workspace_hints(system: str | None, parts: Sequence[Part]) -> tuple[str | None, list[Part]]:
    """去掉 QA 追加段的专用标记但保留提示内容（最终已挂载工作区时使用）。"""
    return _rewrite_workspace_hints(system, parts, keep_content=True)


def sanitize_workspace_hints(
    system: str | None, parts: Sequence[Part], *, mounted: bool
) -> tuple[str | None, list[Part]]:
    """按最终是否挂载统一处理 QA 追加段：挂载就去掉标记保留内容，未挂载就整段删除。"""
    return _rewrite_workspace_hints(system, parts, keep_content=mounted)


def workspace_dir(data_dir: Path, course_id: int) -> Path:
    return harness_cache_root(data_dir) / "workspaces" / str(course_id)


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def _course_fingerprint(library: Library, course_id: int) -> str:
    """课程内容指纹：任何会影响工作区内容的变更都会改变它。"""
    from ...exam_plans import ExamPlanStore
    from ...knowledge import CourseMemory
    from ...materials import MaterialStore

    course = library.course_by_id(course_id)
    pieces: list[str] = [course.name, course.slides, course.exam_plan, course.instructions]
    memory = CourseMemory(library)
    for lecture in library.lectures(course):
        notes = library.notes(lecture.id)
        pieces.append(f"L{lecture.id}:{lecture.step_state('extract')}:{lecture.step_state('integrate')}")
        if notes is not None:
            pieces.append(notes.model_dump_json())
        pieces.append(json.dumps([
            {"i": index, "s": segment.start_ms, "e": segment.end_ms, "t": segment.text}
            for index, segment in enumerate(library.segments(lecture.id), start=1)
        ], ensure_ascii=False))
    plan = ExamPlanStore(library).get(course)
    if plan is not None:
        pieces.append(json.dumps(plan.plan.model_dump() if plan.plan else None, ensure_ascii=False))
    for material in MaterialStore(library).list(course):
        pieces.append(f"M{material.id}:{material.kind}:{material.title}:{material.status}")
        pieces.append(json.dumps([
            {"page_no": page.page_no, "content_md": page.content_md}
            for page in MaterialStore(library).pages(material.id)
        ], ensure_ascii=False))
    text = "\n".join(pieces)
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def sync_course_workspace(data_dir: Path, course_id: int) -> Path | None:
    """按需同步课程工作区；返回工作区目录。书库打不开或课程不存在时返回 None。"""
    from ...exam_plans import ExamPlanStore
    from ...knowledge import CourseMemory
    from ...materials import MaterialStore
    from ...pipeline.ingest import page_image
    from ...render import render_overview, signal_stats

    root = workspace_dir(data_dir, course_id)
    try:
        with Library(data_dir / "lecture.db") as library:
            course = library.course_by_id(course_id)
            fingerprint = _course_fingerprint(library, course_id)
            manifest_path = root / "_sync.json"
            try:
                previous = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                previous = {}
            if isinstance(previous, dict) and previous.get("fingerprint") == fingerprint and root.is_dir():
                return root

            # 内容变了：整体重建（旧文件先移走，避免 Harness 正打开着旧文件）
            memory = CourseMemory(library)
            tmp = root.with_name(root.name + ".tmp")
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
            tmp.mkdir(parents=True, exist_ok=True)

            lectures = library.lectures(course)
            tree = memory.tree(course)
            stats = signal_stats(memory.history_signals(course))
            (tmp / "课程总览.md").write_text(render_overview(course, lectures, tree, stats), encoding="utf-8")

            store = MaterialStore(library)
            material_index: list[str] = []
            materials_dir = tmp / "materials"
            materials_dir.mkdir()
            for material in store.list(course):
                folder = materials_dir / f"{material.id:03d}_{_safe(material.title)}"
                folder.mkdir()
                pages = store.pages(material.id)
                page_lines = [f"# {material.title}（{material.kind}，共 {material.page_count} 页）", ""]
                page_lines.append(f"- 类型：{material.kind}")
                for page in pages:
                    page_lines.append(f"## 第 {page.page_no} 页")
                    page_lines.append(page.content_md or "")
                    page_lines.append("")
                    image = page_image(data_dir, material, page.page_no)
                    if image is not None and image.is_file():
                        target = folder / "pages" / f"{page.page_no:03d}.png"
                        target.parent.mkdir(parents=True, exist_ok=True)
                        try:
                            os.link(image, target)
                        except OSError:
                            shutil.copyfile(image, target)
                (folder / "pages.md").write_text("\n".join(page_lines), encoding="utf-8")
                item_lines = [f"# {material.title} · 题目/条目", ""]
                for item in store.items(material.id):
                    item_lines.append(f"## 第 {item.idx} 条 {item.label}".rstrip())
                    item_lines.append(item.content_md or "")
                    if item.answer_md:
                        item_lines.append(f"答案：{item.answer_md}")
                    item_lines.append("")
                (folder / "items.md").write_text("\n".join(item_lines), encoding="utf-8")
                material_index.append(f"- `materials/{folder.name}/`：{material.kind}「{material.title}」（{material.page_count} 页）")

            lectures_dir = tmp / "lectures"
            lectures_dir.mkdir()
            lecture_lines: list[str] = []
            for lecture in lectures:
                title = lecture.title or "未命名"
                folder = lectures_dir / f"{lecture.seq:02d}_{_safe(title)}"
                folder.mkdir()
                notes_md = render_lecture_markdown_safe(library, memory, course, lecture)
                if notes_md:
                    (folder / "笔记.md").write_text(notes_md, encoding="utf-8")
                transcript = _transcript_text(library, lecture)
                (folder / "转写.txt").write_text(transcript, encoding="utf-8")
                lecture_lines.append(
                    f"- 第 {lecture.seq} 讲「{title}」：`lectures/{folder.name}/`"
                    f"（状态：{lecture.step_state('extract')}/{lecture.step_state('integrate')}）"
                )

            plan = ExamPlanStore(library).get(course)
            if plan is not None and plan.plan is not None:
                from ...books import render_exam_plan_markdown

                (tmp / "考试方案.md").write_text(render_exam_plan_markdown(course, plan.plan), encoding="utf-8")

            (tmp / "materials" / "INDEX.md").write_text(
                "# 课程资料索引\n\n" + "\n".join(material_index) + "\n", encoding="utf-8"
            )
            (tmp / "INDEX.md").write_text(
                _index_md(course, lectures, tree, plan is not None and plan.plan is not None), encoding="utf-8"
            )

            # 哈希清单：下次同步时如发现文件被改动/新增，会因整体重建而恢复
            manifest = {"fingerprint": fingerprint, "course_id": course_id, "files": {}}
            for path in sorted(tmp.rglob("*")):
                if path.is_file() and path.name != "_sync.json":
                    manifest["files"][str(path.relative_to(tmp))] = _hash_file(path)
            (tmp / "_sync.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")

            if root.exists():
                shutil.rmtree(root, ignore_errors=True)
            os.replace(tmp, root)
            return root
    except (LibraryError, OSError):
        return None


def render_lecture_markdown_safe(library: Library, memory: Any, course: Any, lecture: Any) -> str | None:
    from ...books import render_lecture_markdown

    return render_lecture_markdown(library, memory, course, lecture)


def transcript_line(number: int, segment: Any) -> str:
    """一句转写的写法 `[S编号][时间] 原文`；问答工作区和交接包共用，编号从 1 开始。"""
    from ...timecode import format_ms

    return f"[S{number}][{format_ms(segment.start_ms)}] {segment.text}"


def _transcript_text(library: Library, lecture: Any) -> str:
    lines = [f"# 第 {lecture.seq} 讲转写（{lecture.title or '未命名'}）", ""]
    lines += [transcript_line(index, segment) for index, segment in enumerate(library.segments(lecture.id), start=1)]
    return "\n".join(lines) + "\n"


def _index_md(course: Any, lectures: list[Any], tree: list[Any], has_plan: bool) -> str:
    lines = [
        f"# {course.name} · 课程工作区",
        "",
        "这里是本课程全部资料的只读导出。请用 Read / Glob / Grep 按需查阅，不要写文件。",
        "",
        "## 引用规则",
        "- 系统给出的证据编号（Q/M/P/E/N/T/F/K）只能引用本轮输入里已分配的条目；",
        "- 从工作区自行查到的内容，用「（第 X 讲 HH:MM）」或「（《资料名》第 P 页）」文字注明，不得新造编号。",
        "",
        "## 目录",
        "- `课程总览.md`：课程设置、知识点体系与各讲大纲；",
        "- `考试方案.md`：考试方案（若已确认）；",
        "- `lectures/`：每讲一个文件夹，含 `笔记.md` 与 `转写.txt`（`[S编号][时间]`）；",
        "- `materials/`：每份资料一个文件夹，含 `pages.md`（页面文字）、`items.md`（拆出的题目）与 `pages/*.png`；",
        "- `materials/INDEX.md`：资料清单。",
        "",
        "## 各讲",
    ]
    for lecture in lectures:
        title = lecture.title or "未命名"
        lines.append(
            f"- 第 {lecture.seq} 讲「{title}」：`lectures/{lecture.seq:02d}_{_safe(title)}/`"
        )
    lines.append("")
    lines.append(f"## 课程知识点（共 {len(tree)} 个）")
    for kp in tree[:200]:
        lines.append(f"- [K{kp.key}] {kp.name}" + (f"（{kp.chapter}）" if kp.chapter else ""))
    if len(tree) > 200:
        lines.append(f"- ……（另有 {len(tree) - 200} 个知识点，见 课程总览.md）")
    lines.append("")
    if has_plan:
        lines.append("## 考试方案")
        lines.append("见 `考试方案.md`。")
    return "\n".join(lines) + "\n"


def _safe(name: str) -> str:
    """目录名安全化：复用 library.safe_name（滤控制字符、Windows 保留名与末尾点/空格），再截断防路径过长。"""
    return safe_name(str(name))[:60]


def remove_course_workspace(data_dir: Path, course_id: int) -> None:
    """删除一门课的工作区（删课时调用）。"""
    root = workspace_dir(data_dir, course_id)
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
