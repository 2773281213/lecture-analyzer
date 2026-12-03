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
from pathlib import Path
from typing import Any

from ...apphome import harness_cache_root
from ...library import Library, LibraryError, safe_name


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


def _transcript_text(library: Library, lecture: Any) -> str:
    from ...timecode import format_ms

    lines = [f"# 第 {lecture.seq} 讲转写（{lecture.title or '未命名'}）", ""]
    for index, segment in enumerate(library.segments(lecture.id), start=1):
        stamp = format_ms(segment.start_ms)
        lines.append(f"[S{index}][{stamp}] {segment.text}")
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
