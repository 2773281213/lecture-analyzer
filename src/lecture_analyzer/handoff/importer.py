"""入库：核对交接包里的成品，通过后存进书库并打开结果页（交接包里的「入库.cmd」调用这里）。

- 核对没通过：把清单打印回终端，不入库，退出码 2，让代理当场改；
- 用户明确要求仍然入库（--force）：照常存，但标为「核对未通过」，结果页列出没通过的条目；
- 每次入库都是新版本，旧版保留；只新增成品记录，不动笔记、知识点和总复习。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from ..config import AppConfig, ConfigError
from ..library import Library, LibraryError
from ..llm import create_provider
from ..llm.base import HarnessChannel, ModelProfile
from ..llm.harness.discovery import resolve_harness_command
from ..llm.presets import HARNESS_PRESETS
from .check import (
    CheckReport, Issue, JudgeCache, JudgeFactory, add_choices, check_document, parse_explained,
    parse_unread, save_json,
)
from .document import NO_ANSWER, Entry, annotated_markdown, clean_markdown, document_title, strip_marks
from .package import CHOICES_FILE, EXPLAINED_FILE, FIX_FILE, PRODUCT_FILE, cache_path, hints_path, read_meta, report_path
from .sources import CourseSources, Hint
from .store import ABANDONED, COURSE_GONE, HandoffResult, HandoffStore

STEP = "handoff_check"  # 用量记录里的步骤名
CHECK_TIMEOUT_S = 600.0
# 逐条核对不需要最贵的型号；没列出的渠道用它自己配置的型号
_CHECK_MODELS = {"claude-code": "sonnet", "antigravity": "gemini-4-hydrogen"}
_CHECK_KINDS = ("claude-code", "antigravity")


@dataclass(frozen=True)
class ImportOutcome:
    report: CheckReport
    result: HandoffResult | None  # 没入库时为空


def product_path(package: Path) -> Path:
    return package / PRODUCT_FILE


def read_product(package: Path) -> str:
    """读成品；没有、空的或根本没有内容时报错，提示该怎么做。"""
    path = product_path(package)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise LibraryError(f"整理文件夹里还没有 {PRODUCT_FILE}：先按 任务.md 写好资料再运行") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise LibraryError(f"读不了 {PRODUCT_FILE}（需要 UTF-8 编码）：{exc}") from exc
    if not text.strip():
        raise LibraryError(f"{PRODUCT_FILE} 是空的")
    return text


def run_import(
    cfg: AppConfig, package: Path, *, check_only: bool = False, force: bool = False, model_check: bool = True,
    progress: Callable[[str], None] = lambda message: None,
    judges: Sequence[JudgeFactory] | None = None,
) -> ImportOutcome:
    """核对并（按需）入库。judges 不给时按交接用的 harness 自动选。"""
    meta = read_meta(package)
    content = read_product(package)
    notes = _notes(package)
    choices = _choices(package)
    with Library(cfg.data_dir / "lecture.db") as library:
        store = HandoffStore(library)
        handoff = store.get(int(meta["handoff_id"]))
        if handoff.course_id != meta.get("course_id"):
            raise LibraryError("这个文件夹和书库里的记录对不上（可能换过书库），请在课程书架里再让 AI 整理一份")
        if handoff.state == ABANDONED and not check_only:
            raise LibraryError("这次整理已在课程书架里放弃，不能存进书架；需要的话再让 AI 整理一份")
        course = library.course_by_id(handoff.course_id)
        sources = CourseSources(library, course)
        if judges is None:
            judges = check_judges(cfg, handoff.harness, str(meta.get("checker") or "")) if model_check else []
        progress("核对出处…")
        record = _hint_record(cfg.data_dir, handoff.id, meta, sources)
        report = check_document(
            content, sources, [Hint.from_dict(hint) for hint in record["hints"]],
            added=sources.added_hints(record), explained=parse_explained(notes), judges=judges,
            cache=JudgeCache(cache_path(cfg.data_dir, handoff.id)),
            on_usage=lambda provider, usage: library.log_call(None, STEP, provider.profile, usage, course_id=course.id),
            progress=progress,
        )
        if not store.exists(handoff.id):  # 核对途中删了课：别把删掉的文件又写回来
            cache_path(cfg.data_dir, handoff.id).unlink(missing_ok=True)
            raise LibraryError(COURSE_GONE)
        if meta.get("fingerprint") != sources.fingerprint():
            report.issues.append(Issue("stale", 0, "", "老师的话或课件在交给 AI 以后变过",
                                       "出处可能对不上；如果很多出处报错，请在课程书架里再让 AI 整理一份"))
        add_choices(report, content, choices)
        report.unread = parse_unread(notes)
        save_json(report_path(cfg.data_dir, handoff.id), report.to_dict())
        if check_only or not (report.passed or force):
            return ImportOutcome(report, None)
        result = store.add_result(handoff, document_title(content, f"{course.name} 考前资料"), content,
                                  report.to_dict(), forced=not report.passed)
        return ImportOutcome(report, result)


def _hint_record(data_dir: Path, handoff_id: int, meta: dict[str, Any], sources: CourseSources) -> dict[str, Any]:
    """导出时固定下来的提示清单，只认交接包外面的那一份。

    以前导出的交接包没有这一份，清单在 交接信息.json 里：照它的编号用，少了的由 added_hints 重算出来。
    清单不见了、但书库没变过时，重算出来的编号和当时一样。
    """
    try:
        record = json.loads(hints_path(data_dir, handoff_id).read_text(encoding="utf-8"))
        if isinstance(record, dict) and isinstance(record.get("hints"), list):
            return record
    except (OSError, ValueError):
        pass
    if isinstance(meta.get("hints"), list):
        return {"hints": meta["hints"], "fingerprint": meta.get("fingerprint")}
    if meta.get("fingerprint") != sources.fingerprint():
        raise LibraryError(f"找不到这次整理的考试提示清单（{hints_path(data_dir, handoff_id)}），书库又变过，"
                           "没法核对有没有漏：请在课程书架里再让 AI 整理一份")
    return sources.hint_record(sources.hints())


def last_report(data_dir: Path, handoff_id: int) -> dict[str, Any] | None:
    """最近一次核对的结果（没入库时在页面上看清单用）；没核对过时为空。"""
    try:
        data = json.loads(report_path(data_dir, handoff_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def checked_since(data_dir: Path, handoff_id: int, package: Path) -> bool:
    """最近一次核对是不是在这份成品最后一次改动之后做的；改过就要重新核对。"""
    try:
        checked = report_path(data_dir, handoff_id).stat().st_mtime
        return all(checked >= path.stat().st_mtime for name in (PRODUCT_FILE, EXPLAINED_FILE)
                   if (path := package / name).exists())
    except OSError:
        return False


def write_fix_list(package: Path, check: dict[str, Any]) -> str:
    """把没通过的条目写进交接包，返回打开会话时要说的话。清单可能很长，也可能有命令行里不能放的字符，所以不直接说。"""
    issues = [issue for issue in check.get("issues") or [] if issue.get("blocking")]
    if not issues:
        return ""
    lines = ["# 没通过核对的条目", ""]
    for issue in issues:
        place = f"第 {issue['line']} 行，在「{strip_marks(issue['heading'])}」里：{issue['text']}" if issue.get("line") else issue["text"]
        lines += [f"- {issue['label']}。{place}", f"  - {issue['detail']}"]
    (package / FIX_FILE).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return (f"核对有 {len(issues)} 条没有通过，清单在 {FIX_FILE}（行号是 {PRODUCT_FILE} 的）。请先读它，对照课件和听写逐条改好 "
            f"{PRODUCT_FILE}，改完告诉我改了什么，等我说「入库」再入库。")


def _notes(package: Path) -> str:
    """未收录提示.md 的全文：没收录的提示为什么没收，哪些材料没读完。"""
    try:
        return (package / EXPLAINED_FILE).read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError) as exc:
        raise LibraryError(f"读不了 {EXPLAINED_FILE}（需要 UTF-8 编码），请另存为 UTF-8 再运行：{exc}") from exc


def _choices(package: Path) -> str:
    """选题说明；没有或读不了都不挡入库，返回空串，由 add_choices 提示。"""
    try:
        return (package / CHOICES_FILE).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return ""


def resolve_checker(cfg: AppConfig, name: str) -> ModelProfile | HarnessChannel:
    """用户指定的核对档案；名字不对时说清楚。交出去之前先调用一次，免得整理完了才发现。"""
    try:
        return cfg.resolve_target(name)
    except ConfigError as exc:
        raise LibraryError(f"核对用的 AI「{name}」用不了：{exc}") from exc


def check_judges(cfg: AppConfig, harness: str, explicit: str) -> list[JudgeFactory]:
    """做语义核对的模型，按先后试：指定了就只用指定的；否则用整理资料的那一家，另开不带写作过程的会话，
    先用便宜的型号，那个型号不可用时退回这一家自己配置的型号。

    整理资料的 harness 本软件不能直接调用时（经 CodexHost 用别家的情况），用本机装了的 Claude Code 或
    Antigravity；都没有时返回空，条目会如实记为「没做语义核对」。
    """
    if explicit:
        targets = [resolve_checker(cfg, explicit)]
    else:
        channel = next((found for kind in dict.fromkeys((harness, *_CHECK_KINDS)) if kind in _CHECK_KINDS
                        and (found := harness_channel(cfg, kind)) is not None), None)
        if channel is None:
            return []
        models = dict.fromkeys((_CHECK_MODELS.get(channel.harness_kind, channel.model), channel.model))
        targets = [channel.model_copy(update={"model": model}) for model in models]
    return [partial(create_provider, _for_checking(target)) for target in targets]


def _for_checking(target: ModelProfile | HarnessChannel) -> ModelProfile | HarnessChannel:
    if not isinstance(target, HarnessChannel):
        return target
    return target.model_copy(update={
        "session_mode": "stateless", "max_concurrency": max(target.max_concurrency, 4), "fallback": "",
        "fallback_profile": None, "timeout_s": max(target.timeout_s, CHECK_TIMEOUT_S),
    })


def harness_channel(cfg: AppConfig, kind: str) -> HarnessChannel | None:
    """设置里这一家的渠道；没配置过、但本机装了对应命令行时用内置预设。"""
    for channel in cfg.harnesses.values():
        if channel.harness_kind == kind:
            return channel
    if kind not in HARNESS_PRESETS or resolve_harness_command(kind, "") is None:
        return None
    preset = HARNESS_PRESETS[kind]
    return HarnessChannel(
        name=preset.base_name, harness=kind, model=preset.default_model, vision=preset.vision, audio=preset.audio,
        structured=preset.structured, supports_effort=preset.supports_effort, max_context=preset.max_context,
        max_output=preset.max_output, tokens_per_char=preset.tokens_per_char,
    )


# ---------- 成品版与核对版 ----------


def _failures(check: dict[str, Any], *, tips: bool = False) -> dict[int, list[str]]:
    """{行号: 没通过的原因}；tips 为真时连不挡入库的提示也列。"""
    by_line: dict[int, list[str]] = {}
    for issue in check.get("issues") or []:
        if issue.get("line") and (issue.get("blocking") or tips):
            mark = "未通过核对" if issue.get("blocking") else "提示"
            by_line.setdefault(int(issue["line"]), []).append(f"{mark}（{issue['label']}）：{plain_detail(issue['detail'])}")
    return by_line


def plain_issue(text: str) -> str:
    """不属于哪一条的问题写给用户看时，去掉提示编号。"""
    return re.sub(r"^H[0-9]+（(.*?)）", r"\1", text)


# 没通过的原因里，写给整理的 AI 看的编号和写法 → 写给用户看的话；发回给 AI 的清单（write_fix_list）保留原文
_DETAIL_WORDS = tuple((re.compile(pattern), words) for pattern, words in (
    (r"第 (\d+) 讲只有 S1–S(\d+)", r"第 \1 讲一共 \2 句，这条出处超出了范围"),
    (r"^认不出的出处写法.*", "这条出处的写法不对，看不出指的是哪里"),
    (r"^L(\d+) S\S+ 的起止写反了", r"第 \1 讲的这条出处，开头和结尾写反了"),
    (r"^M\d+ P\S+ 的起止写反了", "课件的这条出处，开头和结尾写反了"),
    (r"^L(\d+) S\S+ 跨了 (\d+)，一处最多 (\d+) 句，.*", r"第 \1 讲的这条出处一次引了 \2 句，太长了，最多 \3 句"),
    (r"^M\d+ P\S+ 跨了 (\d+)，一处最多 (\d+) 页，.*", r"课件的这条出处一次引了 \1 页，太长了，最多 \2 页"),
    (r"没有编号为 M\d+ 的课件或资料", "找不到这条出处指的那份课件或资料"),
    (r"^先用中文、韩文、英文的关键词.*", "没有写明搜过哪些词，不知道课内是不是真的没有讲到"),
    (r"^成品里没有标 \[\[H\d+\]\]。(.*?可能相关).*", r"成品里没有写明回应了这条提示。\1，要看一眼"),
    (r"^成品里没有回应这条提示。.*", "成品里没有回应这条提示"),
    (r"^标了 \[\[H\d+\]\]，(.*?)(?:去掉这里的编号)?$", r"\1"),
    (r"去掉 ★ 和标题里「老师说必考」这类话；.*", "标了「会考」，但没写出是老师的哪一句"),
    (r"，出处写 \[\[[^\]]*\]\]", ""),
    (r"（S\d+(?:–S\d+)?）", ""),
    (r"\[\[[^\]]*\]\]", "出处"),
))


def plain_detail(text: str) -> str:
    """没通过的原因写给用户看时的说法。"""
    for pattern, words in _DETAIL_WORDS:
        text = pattern.sub(words, text)
    return text


def _plain_issue(issue: dict[str, Any]) -> str:
    """不属于哪一条的问题，写给用户看：提示编号和怎么标编号只有整理的 AI 看得懂，去掉。"""
    text = plain_issue(issue["text"])
    detail = "" if issue["kind"] in ("hint_missing", "hint_wrong") else plain_detail(issue["detail"])
    return f"{issue['label']}：{'，'.join(filter(None, (text, detail)))}"


def final_markdown(result: HandoffResult, keep: Callable[[int], bool] | None = None) -> str:
    """成品版：不带出处。核对没通过、按用户要求入库的，在没通过的条目下面标出来，免得照着错的背。

    整理的 AI 的选题理由只放在网页上，下载的 Word 和 Markdown 里没有。keep(第几行) 为假的行不写，不给就是整份。
    """
    blocking = [issue for issue in result.check.get("issues") or [] if issue.get("blocking")]
    if not blocking:
        return clean_markdown(result.content_md, keep)
    failures = _failures(result.check)
    preface = [f"> 这一版有 {len(blocking)} 处没有通过核对，是按你的要求存下来的。标着「未通过核对」的不要直接背，先对照课件或录音。"]
    preface += [f"> {_plain_issue(issue)}" for issue in blocking if not issue.get("line")]  # 不属于哪一条的，正文里标不出来
    return annotated_markdown(result.content_md, lambda entry: [f"**{reason}**" for reason in failures.get(entry.line, [])],
                              preface, keep)


def checked_markdown(result: HandoffResult, sources: CourseSources, keep: Callable[[int], bool] | None = None) -> str:
    """核对版：每条下面列出处、课内原句和没通过的原因。keep 见 final_markdown。"""
    check = result.check
    evidence = check.get("evidence") or {}
    by_line = _failures(check, tips=True)
    searches = {int(search["line"]): search for search in check.get("searches") or []}

    def detail(entry: Entry) -> list[str]:
        lines = []
        if NO_ANSWER in entry.text:
            lines.append("注意：老师没有公布这道题的答案，这里只列题目和老师给的条件，答案要自己准备")
        if entry.cites:
            lines.append("出处：" + "；".join(sources.where(cite) for cite in entry.cites))
        quotes = evidence.get(str(entry.line)) or []
        if quotes:
            lines.append("课内原文：" + " / ".join(f"「{quote}」" for quote in quotes))
        if search := searches.get(entry.line):
            places = "、".join(found["cite"] for found in search["found"])
            lines.append(f"搜过：{'；'.join(search['terms'])}，搜到 {search['total']} 处" + (f"（{places}）" if places else ""))
        return lines + by_line.get(entry.line, [])

    judge = (f"语义核对：{check['judge']}" + ("（没有做完）" if check.get("judge_error") else "")
             if check.get("judge") else "没有做语义核对")
    preface = [
        f"> 核对版：共 {check.get('items', 0)} 条内容，{check.get('no_basis', 0)} 条找不到课内依据。{judge}。",
        "> 出处里 S 是转写的句号。核对能查出处是否存在、内容能不能在出处里找到依据；"
        "查不出原文本身讲错或听错、也查不出漏写的内容。",
    ]
    return annotated_markdown(result.content_md, detail, preface, keep)
