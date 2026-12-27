"""把任务和处理步骤的状态照实说成人话：做完了、没有改动、停下等确认、为什么停下、还剩哪几讲没做。

任务表里的状态只有「完成 / 失败」几种，有两种「完成」其实不是做完：停在「先确认怎么考」，和检查一遍什么都没改。
旧版本写进书库的说法（「在课程页点重建课程记忆」）早就过时，显示时在这里去掉，不改书库里的原文。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from .jobs import STATE_LABELS, Job
from .library import LECTURE_STEPS, Lecture, Library, LibraryError
from .llm import reset_clause
from .pipeline.memory import TOO_LONG

FINISHED = ("done", "skipped")
STEP_WORDS = {
    "media": "取出声音", "transcribe": "录音转文字", "slides": "找对应的课件", "extract": "写笔记",
    "validate": "核对老师的话", "integrate": "给考点分章", "book": "整理成册",
}
WAITING = "停下等确认"
UNCHANGED = "没有改动"
# 旧任务没有 unchanged 标记，按当时写死的结果认出来
_OLD_UNCHANGED = re.compile(r"已是最新，不需要重建|^所有讲都已处理完成|没有需要处理的步骤|^导入了 0 份资料")
_OLD_ADVICE = re.compile(r"[；，]?(?:前面的讲有更新，|第 [\d、]+ 讲的)课程记忆待更新：(?:在课程页点|重新处理后会更新，也可以在课程页点)"
                         r"「重建课程记忆」(?:（命令行：`[^`]*`）)?。?")
# 以前继续和重试会把重做过的讲再重做一遍，当时写下的提醒
_OLD_REDONE = re.compile(r"只想重做这几讲，请[^；]*；点「重试」会把[^。]*重做一遍。|（选了「从某一步起重做」[^）]*）")
_OLD_WORDS = (("课程记忆已是最新，不需要重建", "考点分章已经是最新的，没有改动"), ("重建课程记忆", "重新给考点分章"),
              ("整合课程记忆", "给考点分章"),
              ("课程记忆", "考点分章"), ("重新整合", "重新分章"), ("考试方案", "考试说明"), ("上架", "整理成册"),
              ("知识点重新分好了章", "考点重新分好了章"), ("重新给知识点分章", "重新给考点分章"), ("知识点分章已经", "考点分章已经"), ("听写到", "转文字到"),
              ("没有入库", "没有存进书架"), ("已入库第", "存进书架了，第"),
              ("点「继续」接着做","点「接着做」就行"), ("点「重试」就行", "点「再试一次」就行"),
              ("输入超出预算，已精简：转写片段", "输入超出预算，已精简：老师的话"), ("输入超出预算，已精简：", TOO_LONG))
_OLD_REBUILT = re.compile(r"重放 \d+ 讲、重新整合 (\d+) 讲，已重新导出")
_RESET = re.compile(r"[（(](?:重置时间[:：]?\s*|)([^（）()]*?(?:恢复|[Rr]esets?|[Tt]ry again|\d{1,2}:\d{2})[^（）()]*)[）)]")
_KIND = re.compile(r"^[A-Za-z_.]*(?:Error|Exception|Rejected|NotUpdated)\s*[:：]\s*")
_REASONS = (  # （认出来的字样，写给用户看的原因）
    (re.compile(r"没找到录音文件|MediaError: 找不到文件"), "没找到录音文件"),
    (re.compile(r"额度(?:已)?用(?:尽|完)|quota|QuotaExhausted", re.I), "额度用完了"),
    (re.compile(r"余额不足|额度不足|insufficient balance", re.I), "账号里的余额不够了"),
    (re.compile(r"没有?登录|未登录|重新登录|not logged in", re.I), "用的工具还没登录"),
    (re.compile(r"密钥|api[ _-]?key|401", re.I), "AI 的密钥没填好或已失效"),
    (re.compile(r"没有填写型号|未填型号|模型档案|ConfigError", re.I), "AI 没填好"),
    (re.compile(r"timed? ?out|超时", re.I), "等太久没有回应"),
    (re.compile(r"connect|网络|连接", re.I), "连不上 AI，看看网络"),
    (re.compile(r"No such file|找不到|FileNotFound|不存在", re.I), "找不到要用的文件，可能被移动过"),
    (re.compile(r"NotesRejected|已保留原来的笔记|没有更新"), "新写的笔记不如原来的，已经保留原来那份"),
)


def plain(text: str) -> str:
    """去掉旧版本写死的操作提示和内部说法。"""
    text = _OLD_REBUILT.sub(r"重新分了 \1 讲的考点", _OLD_REDONE.sub("", _OLD_ADVICE.sub("", text or "")))
    for old, new in _OLD_WORDS:
        text = text.replace(old, new)
    return text


def waiting(job: Job) -> bool:
    return job.state == "done" and bool(job.result.get("awaiting_exam_plan"))


def unchanged(job: Job) -> bool:
    return job.state == "done" and bool(
        job.result.get("unchanged") or _OLD_UNCHANGED.search(str(job.result.get("summary", ""))))


def state_label(job: Job) -> str:
    if waiting(job):
        return WAITING
    return UNCHANGED if unchanged(job) else STATE_LABELS.get(job.state, job.state)


def state_tone(job: Job) -> str:
    """状态标签的样式名：停下等确认的不能是「完成」的颜色。"""
    if waiting(job):
        return "stale"
    return {"done": "done", "failed": "failed", "cancelled": "skipped", "paused": "skipped"}.get(job.state, "running")


def progress_text(job: Job) -> str:
    """做完的写结果，没做完的写做到哪了。"""
    if job.state == "done":
        return plain(str(job.result.get("summary") or "")) or ("" if job.progress == "完成" else plain(job.progress))
    return plain(job.progress)


@dataclass(frozen=True)
class StopReason:
    short: str  # 「额度用完了，预计 23:22 恢复」
    detail: str  # 原始报错


# 电脑上的工具（Claude Code、Antigravity……）没找到：写清是哪个、到哪儿改，别和录音、课件被移动混在一起
_TOOL_MISSING = (
    re.compile(r"「([^」]+)」指定的本机 CLI 不存在"),
    re.compile(r"(?:找不到|未找到)本机\s*(?:CLI（([^）]+)）|(.+?)\s*CLI)"),
    re.compile(r"找不到\s*(\S.*?)\s*的命令"),
    re.compile(r"本机\s+(.+?)\s*(?:CLI\s*)?(?:启动失败|无法启动)"),
)


def missing_tool(detail: str) -> str:
    """出错的话说的是「没找到模型程序」时，返回那个工具的名字；不是就返回空字符串。"""
    for pattern in _TOOL_MISSING:
        if found := pattern.search(detail):
            return next(name for name in found.groups() if name).strip()
    return ""


def stop_reason(error: str) -> StopReason:
    detail = plain(error).strip()
    if tool := missing_tool(detail):
        return StopReason(f"电脑上没找到 {tool}，到「设置 › 管账号和工具」里重新找一遍，或者换一个 AI", detail)
    short = next((words for pattern, words in _REASONS if pattern.search(detail)), "")
    if short.startswith("额度"):
        found = _RESET.search(detail)
        when = found[1].strip() if found else ""
        when = when if "恢复" in when else reset_clause(when)
        short += f"，{when}" if when else ""
    if not short:
        line = _KIND.sub("", detail.splitlines()[0]) if detail else ""
        short = line if len(line) <= 60 else line[:60] + "…"
    return StopReason(short or "出错了", detail)


def outcome(job: Job) -> str:
    """任务结束时弹出的一句话；还没结束的返回空字符串。"""
    if waiting(job):
        return "停下来了：先确认怎么考，再接着写笔记"
    if job.state == "done":
        return progress_text(job) or f"{plain(job.label)}：做完了"
    if job.state == "failed":
        return f"{plain(job.label)}停下了：{stop_reason(job.error).short}。做好的部分都留着"
    return ""


# ---------- 处理几讲的任务：做到哪几讲了 ----------


def job_lectures(library: Library, job: Job) -> list[Lecture]:
    """这个「处理讲」的任务要做哪几讲，按处理的先后；没点名的就是整门课。"""
    ids = [int(value) for value in job.params.get("lectures") or []]
    if not ids:
        return library.lectures(library.course_by_id(job.course_id)) if job.course_id else []
    found = []
    for lecture_id in ids:
        try:
            found.append(library.lecture_by_id(lecture_id))
        except LibraryError:  # 排队期间被删掉了
            continue
    return found


def forced_steps(job: Job) -> list[str]:
    """「处理讲」的任务要求重做哪几步；all 是全部，没要求重做的为空。"""
    force = set(job.params.get("force") or [])
    return [step for step in LECTURE_STEPS if step in force or "all" in force]


def remaining(library: Library, job: Job, *, again: bool = False) -> list[Lecture]:
    """停下来的任务还剩哪几讲没做完：要重做某一步的，那一步在提出重做之后做好过才算做完。

    again：接着做这个任务时要做哪几讲，比平时多算上当时录音不在、只好保留原来的那几讲，要再试一次。"""
    steps = forced_steps(job)
    return [lecture for lecture in job_lectures(library, job)
            if any(lecture.step_state(step) not in FINISHED for step in LECTURE_STEPS)
            or ((again or not lecture.kept_since(job.since)) and lecture.steps_to_redo(steps, job.since))]


def seq_words(lectures: Sequence[Lecture]) -> str:
    shown = "、".join(str(lecture.seq) for lecture in lectures[:6])
    return f"第 {shown} 讲" + (f"等 {len(lectures)} 讲" if len(lectures) > 6 else "")


def _starts(left: Sequence[Lecture], steps: Sequence[str], since: str) -> dict[str, list[Lecture]]:
    """接着做时从哪一步做起：{步骤: 哪几讲}。"""
    starts: dict[str, list[Lecture]] = {}
    for lecture in left:
        redo = lecture.steps_to_redo(steps, since)
        step = next(step for step in LECTURE_STEPS if step in redo or lecture.step_state(step) not in FINISHED)
        starts.setdefault(step, []).append(lecture)
    return starts


def continue_note(library: Library, job: Job, left: Sequence[Lecture] | None = None) -> str:
    """停下来的「处理讲」，写在「接着做」「再试一次」旁边：哪几讲不会重来，做到一半的从哪一步接着做，还有几讲要做。

    和真正接着做时用的是同一套判断；看不出重做过没有的（旧书库里没记下时间），算在要重来的里面。
    left：按钮只做其中这几讲时给出。"""
    if job.kind != "run" or not (job.paused or job.retryable):
        return ""
    lectures = job_lectures(library, job)
    left = remaining(library, job, again=True) if left is None else left
    steps, left_ids = forced_steps(job), {lecture.id for lecture in left}
    redo = "重" if steps else ""
    if not left:
        return f"要{redo}做的讲都已经{redo}做好了，再点只检查一遍。" if lectures else ""
    kept = [x for x in lectures if x.id not in left_ids and x.kept_since(job.since)]
    done = [x for x in lectures if x.id not in left_ids and not x.kept_since(job.since)]
    starts, first = _starts(left, steps, job.since), steps[0] if steps else LECTURE_STEPS[0]
    fresh = starts.pop(first, [])
    how = "没做" if not steps else "要从头重做" if first == LECTURE_STEPS[0] else f"要从「{STEP_WORDS[first]}」起重做"
    return "".join([
        f"{seq_words(done)}已经{redo}做好，不会重来。" if done else "",
        f"{seq_words(kept)}保留原来的，不重做。" if kept else "",
        *(f"{seq_words(found)}从「{STEP_WORDS[step]}」接着做。" for step, found in starts.items()),
        f"还有 {len(fresh)} 讲{how}：{seq_words(fresh)}。" if fresh else "",
    ])
