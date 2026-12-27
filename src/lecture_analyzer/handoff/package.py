"""导出交接包：把一门课写成代理好读的文件夹。

目录说明见 prompts/handoff_readme.md。与问答用的课程工作区（llm/harness/workspace.py）共用逐句转写的写法；
不同的是这里把长转写和课件切成小文件，笔记只给定位用的索引（完整笔记里混有旧模型带进来的课外内容，也容易被直接抄），
列出老师原话和提示编号，并带上任务说明和入库命令。以前自动生成的总复习不放进来：可能过时、覆盖不全，会误导。
代理可以在里面写草稿和成品；书库本身不在里面，核对时也只认书库里的原文。
"""

from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path
from typing import Any

from ..apphome import harness_cache_root
from ..books import render_exam_plan_markdown
from ..exam_plans import ExamPlanStore, plan_has_unconfirmed_edits
from ..library import Course, Library, LibraryError, PageRef, safe_name
from ..llm.harness.workspace import transcript_line
from ..materials import MaterialStore
from ..pipeline.ingest import page_image
from ..prompts import load_prompt
from ..render import SIGNAL_LABELS
from ..timecode import format_ms
from .check import MAX_PAGES, MAX_SENTENCES, save_json
from .sources import CourseSources, Hint, LectureSource, MaterialSource

META_FILE = "交接信息.json"
PRODUCT_FILE = "成品.md"
EXPLAINED_FILE = "未收录提示.md"
CHOICES_FILE = "选题说明.md"
FIX_FILE = "没通过的条目.md"  # 从网页回去改时才有
TASK_FILE = "任务.md"
IMPORT_COMMAND = "入库.cmd"
PYTHON_FILE = ".python-path"
CHUNK_SENTENCES = 300
CHUNK_PAGES = 12
CONTEXT_SENTENCES = 8  # 说到考试、作业、范围的原话，前后各附几句
EMPHASIS_CONTEXT = 1  # 强调、易错的条数多，前后只附一句；看不出指什么时按句号去读转写
EXAM_TYPES = ("exam_hint", "homework", "scope_include", "scope_exclude")  # 其余写进另一个文件，两份都不至于太长
HINT_LABELS = {**SIGNAL_LABELS, "scan": "提示考试（程序从转写里找到的）", "scan_emphasis": "强调（程序从转写里找到的）"}
MUST = "必须回应的考试提示"
_TOPIC_CHARS = 40  # 笔记索引里每个知识点的主题最多这么长：够定位，不够抄
_NAME_CHARS = 40
AGY_SETTINGS = ".agy-session.json"
# 写给 AI 的硬性要求。Claude Code 的窗口不加载 CLAUDE.md，启动时直接带上这一段；不能有双引号和百分号（要放进命令行）
RULES = (
    "这是整理课程资料的任务，下面的要求优先于其他说明，对话很长、内容被压缩之后也要遵守。"
    "成品里的每个知识点只能来自这个文件夹里的 课件 和 讲课转写：可以翻译、理顺语句、润色，"
    "不得增加任何事实、数字、例子、原因、解释或结论。不联网，不搜索，不用自己的知识补充。"
    "课内没有讲清、课件与讲课不一致、疑似听写错误的地方照实标明，不自行补全。"
    "老师没有公布答案的题，只写题目和老师给出的条件、现象，注明 老师未公布答案，不写答案，也不写推断。"
    "每条内容行末都要标出处。细则在 任务.md，记不清时重新读一遍。"
)
_WEB_COMMANDS = r"command(regex:(?i).*\b(curl|wget|Invoke-WebRequest|Invoke-RestMethod|iwr|irm|Start-BitsTransfer)\b.*)"


def packages_root(data_dir: Path) -> Path:
    return harness_cache_root(data_dir) / "handoffs"


def package_dir(data_dir: Path, course: Course, handoff_id: int) -> Path:
    return packages_root(data_dir) / f"{_file_name(course.name)}-{handoff_id}"


def _file_name(title: str) -> str:
    """文件夹名：再换掉 cmd 会当成命令的字符。课程叫「A&B」时，Git Bash 里运行不了 入库.cmd。"""
    return re.sub(r"[&^%!]", "_", safe_name(title))[:_NAME_CHARS]


def cache_path(data_dir: Path, handoff_id: int) -> Path:
    """核对结论的缓存：放在交接包外面。"""
    return packages_root(data_dir) / f"check-{handoff_id}.json"


def report_path(data_dir: Path, handoff_id: int) -> Path:
    """最近一次核对结果，同样放在交接包外面。"""
    return packages_root(data_dir) / f"report-{handoff_id}.json"


def hints_path(data_dir: Path, handoff_id: int) -> Path:
    """导出时固定下来的提示清单。放在交接包外面，核对只认这一份：交接包里的文件，整理的 AI 都能改。"""
    return packages_root(data_dir) / f"hints-{handoff_id}.json"


def build_package(library: Library, data_dir: Path, course: Course, handoff_id: int, *, config: Path,
                  question_types: str = "", requirements: str = "", checker: str = "") -> Path:
    """写出交接包，返回目录。课程没有转写也没有课件时报错。"""
    sources = CourseSources(library, course)
    if not any(lec.segments for lec in sources.lectures.values()) and not any(
            mat.pages for mat in sources.materials.values()):
        raise LibraryError(f"「{course.name}」还没有转写，也没有识别好的课件，没有可以交给 AI 的内容")
    root = package_dir(data_dir, course, handoff_id)
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)

    hints = sources.hints()
    lectures = [_write_transcript(root / "讲课转写", lecture) for lecture in sources.lectures.values()
                if lecture.segments]
    materials = [_write_material(root / "课件", material, data_dir, library) for material in sources.materials.values()
                 if material.pages]
    _write_note_index(root / "笔记", library, sources)
    exam = [hint for hint in hints if hint.strong or hint.type in EXAM_TYPES]
    _write(root / "老师原话.md", _hints_markdown(exam, sources, "老师原话（考试、作业、范围）", CONTEXT_SENTENCES))
    _write(root / "老师强调的内容.md", _hints_markdown([hint for hint in hints if hint not in exam], sources,
                                                "老师原话（强调、易错）", EMPHASIS_CONTEXT))
    _write(root / "转写里提到考试的句子.md", _exam_sentences(sources))
    _write(root / "考试方案.md", _plan_markdown(library, course, question_types))

    _write(root / "README.md", load_prompt(
        "handoff_readme", course=course.name, chunk=str(CHUNK_SENTENCES), pages=str(CHUNK_PAGES),
        lectures="\n".join(lectures) or "（没有转写）", materials="\n".join(materials) or "（没有课件）"))
    command = f"./{IMPORT_COMMAND}"
    _write(root / TASK_FILE, load_prompt(
        "handoff_task", course=course.name, command=command, max_sentences=str(MAX_SENTENCES),
        max_pages=str(MAX_PAGES),
        question_types=(f"用户填写的题型（以这里为准）：\n\n{question_types.strip()}" if question_types.strip()
                        else "用户没有另外填写题型，以 `考试方案.md` 为准；方案里也没有的，先问用户题型和题数。"),
        requirements=(f"用户的特别要求：\n\n{requirements.strip()}" if requirements.strip()
                      else "用户没有写特别要求。")))
    rule = (f"先读 README.md 和 {TASK_FILE}，按里面的要求做。上级目录里的编程规范、工具使用指南与这里的任务无关，不适用。\n\n"
            f"{RULES}\n")
    _write(root / "AGENTS.md", rule)
    _write(root / "CLAUDE.md", rule)
    write_tool_settings(root)

    _write(root / META_FILE, json.dumps({
        "handoff_id": handoff_id, "course_id": course.id, "course": course.name, "config": str(config),
        "data_dir": str(data_dir), "fingerprint": sources.fingerprint(), "checker": checker,
    }, ensure_ascii=False, indent=1))
    save_json(hints_path(data_dir, handoff_id), sources.hint_record(hints))
    write_import_command(root)
    return root


def read_meta(root: Path) -> dict[str, Any]:
    try:
        data = json.loads((root / META_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LibraryError(f"这个文件夹不是课程书架导出的交接包（读不到 {META_FILE}）：{root}") from exc
    if not isinstance(data, dict) or not data.get("handoff_id") or not data.get("config"):
        raise LibraryError(f"{META_FILE} 不完整，请在课程书架里重新导出")
    return data


def write_tool_settings(root: Path) -> None:
    """两家工具的限制文件，都放在交接包里：经 CodexHost 打开时传不了启动参数，只能靠它们。

    - Antigravity：权限设置拦不住联网搜索，要用 PreToolUse 拦截脚本；脚本只输出固定一行，不依赖 Python，
      工作目录就是 .agents，所以命令里不出现中文路径。开头的「.\\」不能省：环境里带着
      NoDefaultCurrentDirectoryInExePath 时，cmd 不在当前目录找程序，脚本启动不了，它就放行了。会话设置只对这次打开有效，不改用户的全局配置：
      临时信任这个文件夹；关掉终端沙箱，否则入库命令写不进书库；写文件、运行命令不逐条询问；
    - Claude Code：放行入库命令，关掉联网工具。
    """
    (root / ".agents").mkdir()
    (root / ".agents" / "deny-web.cmd").write_bytes(
        b"@echo off\r\n"
        b'echo {"decision":"deny","reason":"Offline course-only mode: web search and URL access are disabled."}\r\n')
    _write_json(root / ".agents" / "hooks.json", {"offline-guard": {"PreToolUse": [{
        "matcher": "search_web|read_url_content|open_browser_url|read_browser_page|browser_.*",
        "hooks": [{"type": "command", "command": ".\\deny-web.cmd", "timeout": 10}],
    }]}})
    _write_json(root / AGY_SETTINGS, {
        "trustedWorkspaces": [str(root.resolve())], "agentMode": "accept-edits", "enableTerminalSandbox": False,
        "toolPermission": "always-proceed", "artifactReviewPolicy": "always-proceed",
        "permissions": {"deny": ["read_url(*)", "execute_url(*)", "mcp(*)", _WEB_COMMANDS]},
    })
    _write_json(root / ".claude" / "settings.local.json", {"permissions": {
        "allow": ["Read", "Glob", "Grep", "Write", "Edit", f"Bash(./{IMPORT_COMMAND} *)", f"Bash({IMPORT_COMMAND} *)"],
        "deny": ["WebSearch", "WebFetch"],
    }})


def _write_json(path: Path, data: dict[str, Any]) -> None:
    _write(path, json.dumps(data, ensure_ascii=False, indent=2))


def write_import_command(root: Path) -> None:
    """入库命令：用导出时的同一个 Python 运行 lec，源码版和安装版（随附运行时）写法一样。

    .cmd 里只写英文字符：cmd 按字节位置读批处理，中途切换代码页后，里面的中文会被读错行。
    Python 的路径可能带中文，所以单独放一个 UTF-8 文件，切到 65001 之后再用 for /f 读进来；
    交接包自己的位置用 %~dp0 取，不写死。
    """
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":  # 桌面程序用 pythonw 启动，没有控制台输出
        python = python.with_name("python.exe")
    (root / PYTHON_FILE).write_text(f"{python}\n", encoding="utf-8")
    text = "\r\n".join((
        "@echo off",
        "rem Check the finished notes and import them into LectureAnalyzer. Options: --check, --force",
        "setlocal",
        "chcp 65001 >nul",
        'set "PYTHONPATH="',
        'set "PYTHONHOME="',
        "set PYTHONNOUSERSITE=1",
        "set PYTHONUTF8=1",
        f'for /f "usebackq delims=" %%p in ("%~dp0{PYTHON_FILE}") do set "LEC_PYTHON=%%p"',
        '"%LEC_PYTHON%" -E -s -X utf8 -m lecture_analyzer.cli handoff import "%~dp0." %*',
        "exit /b %errorlevel%",
        "",
    ))
    (root / IMPORT_COMMAND).write_bytes(text.encode("ascii"))


# ---------- 各个文件 ----------


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.rstrip() + "\n", encoding="utf-8")


def _folder(label: str, title: str) -> str:
    return f"{label}_{_file_name(title)}".rstrip(" .")


def _stamp(ms: int) -> str:
    """文件名里的时间：02h20m。"""
    minutes = max(ms, 0) // 60_000
    return f"{minutes // 60:02d}h{minutes % 60:02d}m"


def _write_transcript(root: Path, lecture: LectureSource) -> str:
    folder = root / _folder(f"第{lecture.seq:02d}讲", lecture.title)
    segments = lecture.segments
    for first in range(1, len(segments) + 1, CHUNK_SENTENCES):
        last = min(first + CHUNK_SENTENCES - 1, len(segments))
        start, end = segments[first - 1].start_ms, segments[last - 1].end_ms
        name = f"S{first:04d}-S{last:04d}_{_stamp(start)}-{_stamp(end)}.md"
        lines = [f"# 第 {lecture.seq} 讲转写 S{first}–S{last}（引用写作 [[L{lecture.seq} S{first}-S…]]）", ""]
        lines += [transcript_line(n, segments[n - 1]) for n in range(first, last + 1)]
        _write(folder / name, "\n".join(lines))
    return (f"- L{lecture.seq}：第 {lecture.seq} 讲「{lecture.title}」，{len(segments)} 句，"
            f"{format_ms(segments[-1].end_ms)}，`讲课转写/{folder.name}/`")


def _write_material(root: Path, material: MaterialSource, data_dir: Path, library: Library) -> str:
    folder = root / _folder(f"M{material.id}", material.title)
    stored = MaterialStore(library).get(material.id)
    numbers = sorted(material.pages)
    for offset in range(0, len(numbers), CHUNK_PAGES):
        chunk = numbers[offset:offset + CHUNK_PAGES]
        lines = [f"# {material.title}（{material.kind}）"]
        for number in chunk:
            image = page_image(data_dir, stored, number)
            lines += ["", f"## M{material.id} P{number}"]
            if image is not None and image.is_file():  # 只写路径，图多的页需要时再打开
                lines.append(f"原图：{image.resolve()}")
            lines += ["", material.pages[number].strip() or "（这一页没有识别出文字）"]
        _write(folder / f"P{chunk[0]:03d}-P{chunk[-1]:03d}.md", "\n".join(lines))
    return f"- M{material.id}：{material.kind}「{material.title}」，{len(numbers)} 页，`课件/{folder.name}/`"


def _write_note_index(root: Path, library: Library, sources: CourseSources) -> None:
    """每讲一份索引：知识点名称、一句话主题、句号范围、课件页号，以及例题和作业的标题。"""
    for lecture in sources.lectures.values():
        notes = library.notes(lecture.lecture_id)
        if notes is None:
            continue
        pages = library.note_pages(lecture.lecture_id)
        lines = [f"# 第 {lecture.seq} 讲「{lecture.title}」索引（L{lecture.seq}）", "",
                 "只用来定位：主题是模型概括的，可能不准，不能写进成品。内容请到转写和课件里读原文。", "", "## 知识点", ""]
        for point in notes.knowledge_points:
            where = [_span(point.segment_ids), *_slide_labels(point.slide_pages, pages)]
            lines.append(f"- {point.name}｜{_topic(point.summary_md)}｜{'；'.join(filter(None, where)) or '没有记录位置'}")
        if notes.examples:
            lines += ["", "## 例题", "", *(f"- {example.title}｜{_span(example.segment_ids) or '没有记录位置'}"
                                          for example in notes.examples)]
        if notes.homework:
            lines += ["", "## 作业", "", *(f"- {_topic(item)}" for item in notes.homework)]
        _write(root / f"{_folder(f'第{lecture.seq:02d}讲', lecture.title)}.md", "\n".join(lines))


def _span(segment_ids: list[int]) -> str:
    ids = [i for i in segment_ids if i > 0]
    if not ids:
        return ""
    return f"S{min(ids)}" + (f"–S{max(ids)}" if max(ids) != min(ids) else "")


def _slide_labels(numbers: list[int], pages: list[PageRef]) -> list[str]:
    """笔记里的页码是「给模型看的第几页」，换成课件编号和真实页号。"""
    found = [pages[n - 1] for n in numbers if 1 <= n <= len(pages)]
    return list(dict.fromkeys(f"M{ref.material_id} P{ref.page_no}" for ref in found))


def _topic(text: str) -> str:
    """要点的第一句，去掉 Markdown 记号，截短。"""
    first = next((line for line in text.splitlines() if line.strip()), "")
    plain = re.sub(r"[*`#>$]|^\s*[-•]\s*", "", first).strip()
    sentence = re.split(r"[。；;]", plain, maxsplit=1)[0]
    return sentence[:_TOPIC_CHARS] + ("…" if len(sentence) > _TOPIC_CHARS else "")


def _plan_markdown(library: Library, course: Course, question_types: str) -> str:
    stored = ExamPlanStore(library).get(course)
    lines = []
    if question_types.strip():
        lines += ["# 用户这次填写的题型（以这里为准）", "", question_types.strip(), ""]
    if stored is None or stored.plan is None:
        lines.append("书架里没有这门课的考试方案。")
    else:
        if question_types.strip():
            lines += ["下面是书架里以前存的考试方案，与上面不一致时以上面为准。", ""]
        lines.append(render_exam_plan_markdown(course, stored.plan,
                                               unconfirmed=plan_has_unconfirmed_edits(library, course)))
    return "\n".join(lines)


def _hints_markdown(hints: list[Hint], sources: CourseSources, title: str, context: int) -> str:
    lines = [f"# {sources.course.name} · {title}", "",
             "来自两处：整理笔记的模型挑出、程序核对过原话的；程序按词表从全部转写里直接找到的。后一种没有筛选过，"
             "可能有误报。标「必须回应」的每一条，都要在成品里有着落；一条里有几句原话的，每一句说到的事都要写到。",
             "写着「可作 ★ 依据」的，是老师明说会考、会出题的；其余是强调、易错、作业或说不考的，不能用来标 ★。"
             "「所在知识点」是笔记里的归类，可能不准：老师具体指哪一段，以上下文为准。"]
    kind = ""
    for hint in hints:
        section = MUST if hint.strong else HINT_LABELS.get(hint.type, hint.type)
        if section != kind:
            kind = section
            lines += ["", f"## {section}"]
        where = hint.when + (f"（S{hint.start}{f'–S{hint.end}' if hint.end != hint.start else ''}）" if hint.start else "")
        flags = " · **必须回应**" if hint.strong else ""
        flags += f" · {HINT_LABELS.get(hint.type, hint.type)}" if hint.strong else ""
        flags += " · 可作 ★ 依据" if hint.says_tested else ""
        flags += "" if hint.valid else " · 原话没能在转写里核对到，可能不准"
        lines += ["", f"### H{hint.number} · 强度 {hint.strength} · {where}{flags}"]
        if len(hint.said) > 1:
            lines += [f"- 原话 {number}（S{said.start}）：「{said.quote}」" + (f" 意思：{said.meaning}" if said.meaning else "")
                      for number, said in enumerate(hint.said, start=1)]
        else:
            lines += [f"- 原话：「{hint.quote}」", *([f"- 意思：{hint.meaning}"] if hint.meaning else [])]
        if hint.point:
            lines.append(f"- 所在知识点：{hint.point}")
        if hint.start:
            segments = sources.lectures[hint.seq].segments
            first, last = max(hint.start - context, 1), min(hint.end + context, len(segments))
            lines.append("- 上下文：")
            lines += [f"  {transcript_line(n, segments[n - 1])}" for n in range(first, last + 1)]
    if not hints:
        lines += ["", "（书架没有整理出这类原话，请直接看「转写里提到考试的句子.md」和转写。）"]
    return "\n".join(lines)


def _exam_sentences(sources: CourseSources) -> str:
    lines = [f"# {sources.course.name} · 转写里提到考试的句子", "",
             "只是提到考试、复习、作业的句子，没有筛选，会混进无关的；明确说会考、不考和强调的，"
             "在「老师原话.md」和「老师强调的内容.md」里。想弄清在说什么，打开对应的转写看前后文。"]
    for seq, numbers in sources.mentions().items():
        lecture = sources.lectures[seq]
        lines += ["", f"## 第 {seq} 讲「{lecture.title}」（L{seq}）", "",
                  *(transcript_line(n, lecture.segments[n - 1]) for n in numbers)]
    return "\n".join(lines)


def remove_packages(data_dir: Path, course: Course, handoff_ids: list[int]) -> None:
    """删课、或者窗口没拉起来时，删掉交接包和放在它外面的提示清单、核对缓存、核对结果。"""
    for handoff_id in handoff_ids:
        old = packages_root(data_dir) / f"{safe_name(course.name)[:_NAME_CHARS]}-{handoff_id}"  # 以前的命名留着 & 这类字符
        for folder in (package_dir(data_dir, course, handoff_id), old):
            shutil.rmtree(folder, ignore_errors=True)
        for path in (hints_path, cache_path, report_path):
            path(data_dir, handoff_id).unlink(missing_ok=True)
