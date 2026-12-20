"""修复轮 8 F2：课程记忆不完整改用「重建课程记忆」自己的判断（plan_rebuild）。"""

from __future__ import annotations

from lecture_analyzer.course import CourseSettings
from lecture_analyzer.exam_plans import ExamPlan, ExamPlanStore, PlanChapterWeight
from lecture_analyzer.jobs import JobStore
from lecture_analyzer.knowledge import CourseMemory, ResolvedIntegration, ResolvedKP
from lecture_analyzer.library import Library
from lecture_analyzer.pipeline.integrate import plan_rebuild
from lecture_analyzer.pipeline.organize import move_lecture
from lecture_analyzer.schemas import LectureNotes
from lecture_analyzer.web.exam_plan_page import course_memory_incomplete, plan_context

from .conftest import make_profile
from .test_review_types import _chapter_course


def _processed_course(tmp_path, subject="药理学"):
    """建一门课、一讲已完整处理（validate done、integrate done、有整合日志），返回资源。"""
    library = Library(tmp_path / "lecture.db")
    course = library.add_course(subject, CourseSettings(subject=subject))
    memory = CourseMemory(library)
    lecture = library.add_lecture(course, 1, [tmp_path / "1.wav"])
    library.save_notes(lecture.id, LectureNotes(
        title="t", outline=["o"], examples=[], homework=[], signals=[],
        knowledge_points=[
            {"name": f"知识点{i}", "summary_md": "要点", "slide_pages": [], "segment_ids": [i],
             "minutes": 5, "question_types": ["简答题"]} for i in range(1, 3)
        ],
    ), "fake", "fake-model")
    resolved = ResolvedIntegration(
        kps=[ResolvedKP(note_index=i, key=i, is_new=True, name=f"知识点{i}", chapter="第一章",
                        aliases=[], role="first", minutes=5) for i in range(1, 3)],
        signal_keys=[], references=[])
    memory.save_log(lecture.id, resolved, make_profile())
    memory.apply(course, lecture.id, resolved)
    library.set_step(lecture.id, "validate", "done")
    library.set_step(lecture.id, "integrate", "done", "完整")
    return library, course, memory, lecture


def test_f2_course_memory_incomplete_aligns_with_plan_rebuild(tmp_path, monkeypatch):
    """完整度口径与 plan_rebuild 一致：不完整 ⇔ 有活动任务或还有讲要处理；不再数笔记数量。"""
    names = [f"知识点{i}" for i in range(1, 4)]
    chapters = [f"第{i}章" for i in range(1, 4)]
    library, course, memory, _ = _chapter_course(tmp_path, [
        (key, name, chapter, ["简答题"]) for key, (name, chapter) in enumerate(zip(names, chapters), 1)
    ])
    lecture = library.lectures(course)[0]
    resolved = ResolvedIntegration(
        kps=[ResolvedKP(note_index=i, key=i, is_new=True, name=names[i - 1], chapter=chapters[i - 1],
                        aliases=[], role="first", minutes=5) for i in range(1, 4)],
        signal_keys=[], references=[])
    # 把这一讲设为「已完整处理」：validate done、integrate done、有整合日志
    library.set_step(lecture.id, "validate", "done")
    library.set_step(lecture.id, "integrate", "done", "完整")
    memory.save_log(lecture.id, resolved, make_profile())

    def forbidden_notes(*_args, **_kwargs):
        raise AssertionError("课程记忆完整度检查不应调用 Library.notes 反序列化")

    monkeypatch.setattr(Library, "notes", forbidden_notes)

    assert course_memory_incomplete(library, course) is False  # 完整
    library.set_step(lecture.id, "integrate", "stale", "重建待更新")
    assert course_memory_incomplete(library, course) is True
    library.set_step(lecture.id, "integrate", "failed", "整合失败")
    assert course_memory_incomplete(library, course) is True
    # 上游重置（如追加节/移入讲）：validate 不再 done → 不进入 plan_rebuild，判为完整（不锁死）
    library.reset_steps(lecture.id, ["validate", "integrate"])
    assert course_memory_incomplete(library, course) is False
    # validate done 但 integrate 被重置且日志仍在：plan_rebuild 认为还有讲要处理 → 不完整
    library.set_step(lecture.id, "validate", "done")
    assert course_memory_incomplete(library, course) is True
    # 数量比较已移除：删一行 kp_lecture，但 integrate done + 日志仍在 → 仍判为完整
    library.set_step(lecture.id, "integrate", "done", "完整")
    memory.conn.execute("DELETE FROM kp_lecture WHERE lecture_id = ? AND note_index = 3", (lecture.id,))
    memory.conn.commit()
    assert course_memory_incomplete(library, course) is False
    # 排队/运行中的 rebuild 任务 → 不完整
    job = JobStore(library).add(course, "rebuild", {"from_seq": None})
    assert course_memory_incomplete(library, course) is True
    JobStore(library).cancel(job.id)
    library.close()


def test_f2_moved_lecture_with_notes_does_not_lock_target_plan(tmp_path):
    """移入已有笔记的讲后，目标课不因旧笔记残影被误判为记忆不完整。"""
    library = Library(tmp_path / "lecture.db")
    source = library.add_course("来源课", CourseSettings(subject="药理学"))
    target = library.add_course("目标课", CourseSettings(subject="药理学"))
    memory = CourseMemory(library)

    def add_processed(course, seq, chapter):
        lecture = library.add_lecture(course, seq, [tmp_path / f"{course.id}-{seq}.wav"])
        library.save_notes(lecture.id, LectureNotes(
            title="t", outline=["o"], examples=[], homework=[], signals=[],
            knowledge_points=[
                {"name": f"点{seq}-{i}", "summary_md": "要点", "slide_pages": [], "segment_ids": [i],
                 "minutes": 5, "question_types": ["简答题"]} for i in range(1, 3)
            ],
        ), "fake", "fake-model")
        resolved = ResolvedIntegration(
            kps=[ResolvedKP(note_index=i, key=i, is_new=True, name=f"点{seq}-{i}", chapter=chapter,
                            aliases=[], role="first", minutes=5) for i in range(1, 3)],
            signal_keys=[], references=[])
        memory.save_log(lecture.id, resolved, make_profile())
        memory.apply(course, lecture.id, resolved)
        library.set_step(lecture.id, "validate", "done")
        library.set_step(lecture.id, "integrate", "done", "完整")
        return lecture

    src_lecture = add_processed(source, 1, "第一章")
    add_processed(target, 1, "第一章")
    store = ExamPlanStore(library)
    plan = ExamPlan(exam_form="闭卷", question_types=[], chapter_weights=[
        PlanChapterWeight(label="首组", chapter_range="1-1", chapters=["第一章"], percent=100),
    ])
    store.save_draft(target, plan, "m")
    target, _ = store.confirm(library.course_by_id(target.id))
    assert course_memory_incomplete(library, target) is False  # 移入前完整

    move_lecture(library, tmp_path, src_lecture, target)
    target = library.course_by_id(target.id)
    assert course_memory_incomplete(library, target) is False  # 移入后不锁
    context = plan_context(library, target)
    assert context["exam_plan_memory_incomplete"] is False
    library.close()


def test_f2_add_part_then_rebuild_drops_lecture_without_lock(tmp_path):
    """追加一节后重建会把该讲踢出 L2，但旧笔记仍在：不应判为记忆不完整、draft 不死锁。"""
    library, course, memory, lecture = _processed_course(tmp_path)
    store = ExamPlanStore(library)
    plan = ExamPlan(exam_form="闭卷", question_types=[], chapter_weights=[
        PlanChapterWeight(label="首组", chapter_range="1-1", chapters=["第一章"], percent=100),
    ])
    store.save_draft(course, plan, "m")
    course, _ = store.confirm(library.course_by_id(course.id))
    assert course_memory_incomplete(library, course) is False

    library.add_part(lecture.id, tmp_path / "extra.wav")  # validate 重置
    memory.drop_lecture(lecture.id)  # 重建把这一讲踢出 L2（kp_lecture=0），旧笔记仍在
    assert course_memory_incomplete(library, course) is False  # 不锁死
    assert plan_rebuild(library, CourseMemory(library), course, None) == []  # 重建无可做

    library.update_course(course.id, exam_plan="draft")
    context = plan_context(library, library.course_by_id(course.id))
    assert context["exam_plan_memory_incomplete"] is False  # draft 下确认方案不被记忆检查拦住
    library.close()
