"""整理书架：把放错课程的一讲移到正确的课程，删除讲或整门课（命令行和网页共用）。

删除只删书库里的数据、导出文件、中间文件和资料副本，原始音视频不动。
后台任务在处理这门课的其他讲时，也可以删除或移动一讲：只有正在处理这一讲、点名用到这一讲的任务，
以及正在整合课程记忆或导出整门课的那几分钟会挡住（见 locks.py、jobs.lecture_blockers）；
删除整门课仍要等这门课的任务都结束。
"""

from __future__ import annotations

import logging
import shutil
from collections.abc import Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from ..books import course_dir, export_course, lecture_dir, work_dir
from ..exam_plans import ExamPlanStore, plan_block
from ..handoff.package import remove_packages
from ..handoff.store import HandoffStore
from ..jobs import (
    Job, cancel_orphans, ensure_idle, ensure_unblocked, lecture_blockers, material_blockers, organizing, reading_jobs,
)
from ..knowledge import CourseMemory
from ..library import Course, Lecture, Library, LibraryError, downstream_steps
from ..locks import UI_WAIT, discard, hold, lecture_lock, material_lock, materials_lock, memory_lock
from ..materials import Material, MaterialStore
from ..qa_attachments import root_of as qa_attachments_root
from ..recordings import RecordingMissing, missing_recordings, missing_text
from .ingest import material_dir, remove_material
from .integrate import restore_prefix

_LOG = logging.getLogger(__name__)


@dataclass
class MoveResult:
    lecture: Lecture
    rerun_from: str  # 下次运行时从哪一步起重跑
    stale: list[Lecture]  # 两门课里因此标记为待更新的讲


@dataclass
class DeleteResult:
    stale: list[Lecture]  # 因此标记为课程记忆待更新的讲
    cancelled: list[Job]  # 只处理这一讲、还没开始或已暂停的任务，已随之取消


@contextmanager
def lecture_free(library: Library, data_dir: Path, lecture: Lecture, action: str) -> Iterator[None]:
    """拿着这一讲的讲锁执行：此刻没有任务在处理这一讲，也没有别的任务点名用到它；否则说明原因。"""
    busy = f"第 {lecture.seq} 讲正在整理，等它做完，或者在「处理记录」里点「停一下」，再{action}"
    with hold(lecture_lock(data_dir, lecture.id), wait=0, busy=busy):
        ensure_unblocked(lecture_blockers(library, lecture), f"第 {lecture.seq} 讲", action)
        yield


def memory_free(data_dir: Path, course: Course, action: str) -> AbstractContextManager[None]:
    """拿着这门课的课程记忆锁执行：后台任务正在整合课程记忆或导出整门课时，等几秒还不行就说明原因。"""
    return hold(memory_lock(data_dir, course.id), wait=UI_WAIT,
                busy=f"「{course.name}」正在后台给知识点分章或导出，请过一会儿再{action}")


def rename_course(library: Library, data_dir: Path, course: Course, name: str) -> Course:
    """改课名，连导出的文件夹一起改；任何一步做不成就都不改。

    正在整理录音时不改：每做完一讲就要导出一次，文件夹不能在它手里换名字。
    """
    if organizing(library, course):
        raise LibraryError("课名没有改：正在整理录音，做完就能改")
    with memory_free(data_dir, course, "改名"):
        old, new = course_dir(data_dir, course), course_dir(data_dir, replace(course, name=name))
        moving = old.is_dir() and old != new
        if moving and new.exists() and not new.samefile(old):  # 只改大小写时，新旧是同一个文件夹
            raise LibraryError(f"书库里已经有一个叫「{new.name}」的文件夹，换一个名字")
        if moving:
            try:
                old.rename(new)
            except OSError:
                raise LibraryError("没有改名：导出的文件夹正被别的软件打开，关掉再试一次") from None
        try:
            return library.rename_course(course.id, name)
        except LibraryError:
            if moving:
                new.rename(old)
            raise


def rerun_step_for_move(source: Course, target: Course) -> str:
    """移到设置不同的课程后，从哪一步起需要重跑：授课方式不同重新转写；学科或提示词不同重新整理笔记；
    设置都相同只需重新整合课程记忆。"""
    a, b = source.settings, target.settings
    if (a.teaching, a.interpreted_to) != (b.teaching, b.interpreted_to):
        return "transcribe"
    if (a.subject, source.instructions) != (b.subject, target.instructions):
        return "extract"
    return "integrate"


def _plan_text(library: Library, course: Course) -> str:
    """整理笔记时用的考试方案文字（没有已确认的方案时为空）。"""
    return plan_block(ExamPlanStore(library).active(course), "extract")


def rerun_step_for_settings(old: Course, new: Course) -> str | None:
    """改了课程设置后，已处理的讲要从哪一步起重做（转写方案或授课方式变了重新转写；学科或提示词变了重新整理笔记）；
    不用重做时返回 None。"""
    if old.asr != new.asr:
        return "transcribe"
    step = rerun_step_for_move(old, new)
    return None if step == "integrate" else step


def next_free_seq(library: Library, course: Course) -> int:
    return max((lecture.seq for lecture in library.lectures(course)), default=0) + 1


def move_lecture(
    library: Library, data_dir: Path, lecture: Lecture, target: Course, seq: int | None = None
) -> MoveResult:
    """把一讲移到 target 课程的第 seq 讲（不给时沿用原讲次，冲突时排到最后）。

    两门课的课程记忆都回到移动位置之前的一致状态，之后整合过的讲标记为待更新；导出文件夹随之移动。
    """
    source = library.course_by_id(lecture.course_id)
    if source.id == target.id:
        raise LibraryError(f"第 {lecture.seq} 讲已经在「{target.name}」里了")
    first, second = sorted((source, target), key=lambda item: item.id)  # 固定按课程编号加锁，避免两门课互移时死锁
    with (lecture_free(library, data_dir, lecture, "移动"), memory_free(data_dir, first, "移动讲"),
          memory_free(data_dir, second, "移动讲")):
        ensure_unblocked(reading_jobs(library, target), f"「{target.name}」", "把讲移进来")
        if rerun_step_for_move(source, target) == "transcribe" and (
                missing := missing_recordings(data_dir, lecture, ["transcribe"])):
            raise RecordingMissing(f"没有移动：「{target.name}」的授课语言不一样，移过去要重新听写，但{missing_text(missing)}。"
                                   "把录音放回原处再移")
        return _move(library, data_dir, lecture, source, target, seq)


def _move(library: Library, data_dir: Path, lecture: Lecture, source: Course, target: Course,
          seq: int | None) -> MoveResult:
    if seq is None:
        taken = {other.seq for other in library.lectures(target)}
        seq = lecture.seq if lecture.seq not in taken else next_free_seq(library, target)
    old_folder = lecture_dir(data_dir, source, lecture)
    memory = CourseMemory(library)
    pages = MaterialStore(library)
    # 同时检查当前匹配页和笔记页快照：移讲后会清空两者，只要旧讲用过原课程课件就需从匹配课件起重跑
    had_pages = bool(pages.lecture_pages(lecture.id)) or bool(library.note_pages(lecture.id))
    library.move_lecture(lecture.id, target, seq)
    memory.drop_lecture(lecture.id)  # 旧课程里的整合日志作废
    pages.set_lecture_pages(lecture.id, [], "auto")  # 原课程的课件页不再对应：按新课程的课件重新匹配
    rerun_from = rerun_step_for_move(source, target)
    if rerun_from == "integrate" and _plan_text(library, source) != _plan_text(library, target):
        rerun_from = "extract"  # 两门课的考试方案不同：笔记要按新课程的方案重新整理
    if rerun_from == "integrate" and (had_pages or target.slides == "provided"):
        rerun_from = "slides"  # 原来用过课件页，或新课程按课件整理：从匹配课件起重跑
    # 级联重置 rerun_from 及其全部下游步骤；当仅需重跑 integrate 时也重查 slides 关卡但不盲目清空 extract
    library.reset_steps(lecture.id, [rerun_from, *downstream_steps(rerun_from), "slides"])
    stale = restore_prefix(library, memory, source, lecture.seq) + restore_prefix(library, memory, target, seq)
    moved = library.lecture_by_id(lecture.id)
    new_folder = lecture_dir(data_dir, target, moved)
    if old_folder.is_dir() and not new_folder.exists():
        new_folder.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(old_folder), str(new_folder))
    export_course(library, data_dir, source)
    export_course(library, data_dir, target)
    return MoveResult(moved, rerun_from, stale)


def delete_lecture(library: Library, data_dir: Path, lecture: Lecture) -> DeleteResult:
    """删除一讲；课程记忆回到这一讲之前的一致状态，其后整合过的讲标记为待更新。
    只处理这一讲、还没开始或已暂停的任务随之取消；处理多讲的任务到这一讲时跳过。"""
    course = library.course_by_id(lecture.course_id)
    with lecture_free(library, data_dir, lecture, "删除"), memory_free(data_dir, course, "删除讲"):
        cancelled = cancel_orphans(library, course, "run", "lectures", lecture.id)
        folder = lecture_dir(data_dir, course, lecture)
        memory = CourseMemory(library)
        memory.drop_lecture(lecture.id)
        library.delete_lecture(lecture.id)
        stale = restore_prefix(library, memory, course, lecture.seq)
        shutil.rmtree(folder, ignore_errors=True)
        shutil.rmtree(work_dir(data_dir, lecture.id), ignore_errors=True)
        export_course(library, data_dir, course)
    discard(lecture_lock(data_dir, lecture.id))
    return DeleteResult(stale, cancelled)


@dataclass
class MaterialsDeleted:
    affected: set[int]  # 用到这些资料的讲（编号）：下次处理时重新匹配课件
    cancelled: list[Job]  # 只处理其中一份、还没开始或已暂停的任务，已随之取消


def delete_materials(library: Library, data_dir: Path, course: Course, materials: list[Material]) -> MaterialsDeleted:
    """删除这门课的几份资料（书库里的副本、识别结果和题目；原文件不受影响）。
    后台任务在处理别的讲和资料时也可以删除；其中某份正在识别、拆题或对应知识点，这门课正在导入资料，
    或有任务点名用到它们时不行。"""
    # 按资料编号去重并排序后加锁，避免并发批量删除交叉等锁或重复删除同一份资料
    ordered = sorted({material.id: material for material in materials}.values(), key=lambda item: item.id)
    with ExitStack() as stack:
        for material in ordered:
            busy = (f"「{material.title}」正在识别，等它做完，"
                    "或者在「处理记录」里点「停一下」，再删除")
            stack.enter_context(hold(material_lock(data_dir, material.id), wait=0, busy=busy))
            ensure_unblocked(material_blockers(library, course, material.id), f"「{material.title}」", "删除")
        stack.enter_context(hold(materials_lock(data_dir, course.id), wait=UI_WAIT,
                                 busy=f"「{course.name}」正在加课件，等它加完再删"))
        store = MaterialStore(library)
        result = MaterialsDeleted(set(), [])
        for material in ordered:
            result.cancelled += cancel_orphans(library, course, "process_material", "materials", material.id)
            result.affected.update(store.lectures_using(material.id))
            remove_material(library, data_dir, material.id)
    for material in ordered:
        discard(material_lock(data_dir, material.id))
    return result


def delete_course(library: Library, data_dir: Path, course: Course) -> None:
    """删除整门课：书库数据、导出的书、各讲中间文件、资料副本和问答附件。"""
    ensure_idle(library, course, "删除课程")
    # 固定按编号排序再加锁，与其他批量删除交叉等锁时不会互相死等
    lectures = sorted(library.lectures(course), key=lambda lecture: lecture.id)
    materials = sorted(MaterialStore(library).list(course), key=lambda material: material.id)
    with ExitStack() as stack:  # 命令行正在处理这门课时（不经过任务表）也挡住：按 locks.py 的顺序加锁
        for lecture in lectures:
            stack.enter_context(hold(lecture_lock(data_dir, lecture.id), wait=0,
                                     busy=f"第 {lecture.seq} 讲正在处理，请等它处理完再删除课程"))
        for material in materials:
            stack.enter_context(hold(material_lock(data_dir, material.id), wait=0,
                                     busy=f"「{material.title}」正在处理，请等它处理完再删除课程"))
        stack.enter_context(hold(materials_lock(data_dir, course.id), wait=UI_WAIT,
                                 busy=f"「{course.name}」正在导入资料，请等导入完再删除课程"))
        stack.enter_context(memory_free(data_dir, course, "删除课程"))
        # 拿到全部锁后再查一遍：等锁期间新导入的资料会被级联删掉记录，但磁盘目录和锁文件漏删；有变动就放弃
        if ({lecture.id for lecture in lectures} != {lecture.id for lecture in library.lectures(course)}
                or {material.id for material in materials}
                != {material.id for material in MaterialStore(library).list(course)}):
            raise LibraryError("课程内容刚有变动（例如刚导入了资料），请再删除一次")
        ensure_idle(library, course, "删除课程")  # 等锁期间可能有任务排队进来
        handoff_ids = [handoff.id for handoff in HandoffStore(library).list(course)]
        library.delete_course(course.id)
        remove_packages(data_dir, course, handoff_ids)
        for lecture in lectures:
            shutil.rmtree(work_dir(data_dir, lecture.id), ignore_errors=True)
        for material in materials:
            shutil.rmtree(material_dir(data_dir, material.id), ignore_errors=True)
        shutil.rmtree(course_dir(data_dir, course), ignore_errors=True)
        shutil.rmtree(qa_attachments_root(data_dir) / str(course.id), ignore_errors=True)
    for lecture in lectures:  # Windows 上关掉锁文件句柄后才能删除
        discard(lecture_lock(data_dir, lecture.id))
    for material in materials:
        discard(material_lock(data_dir, material.id))
    discard(memory_lock(data_dir, course.id))
    discard(materials_lock(data_dir, course.id))
    # 一并清理本课登记过的 Harness 会话映射、原生会话与课程工作区（失败/忙碌只记日志，不影响删课）
    try:
        from ..llm.harness.broker import reset_course_harness

        result = reset_course_harness(data_dir, course.id)
        if result.busy or result.unconfirmed:
            _LOG.warning(
                "删除课程 %s 后 Harness 清理未完全完成：cleaned=%d busy=%d unconfirmed=%s",
                course.id, result.cleaned, result.busy, result.unconfirmed,
            )
    except Exception:  # noqa: BLE001
        _LOG.warning("删除课程 %s 后 Harness 清理失败", course.id, exc_info=True)
    # 工作区是可重建缓存；只有课程已真正删除时才删，手动重置课程/对话保留它
    try:
        from ..llm.harness.workspace import remove_course_workspace

        remove_course_workspace(data_dir, course.id)
    except Exception:  # noqa: BLE001
        _LOG.warning("删除课程 %s 的 Harness 工作区失败", course.id, exc_info=True)
