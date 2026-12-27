"""用户自己标的三样东西（书库 v9）：不是本课内容、考试日期、AI 整理的「看过了」，以及从旧书库升级。"""

import sqlite3
from datetime import date

import pytest

from lecture_analyzer.asr.base import Segment
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.exam_plans import confirmed_plan_fingerprint
from lecture_analyzer.library import Library, LibraryError
from lecture_analyzer.library_schema import MIGRATIONS, SCHEMA_VERSION
from lecture_analyzer.user_marks import (
    confirm_off_topic, exam_date, exam_dates, off_topics, parse_exam_date, seen_topics, set_exam_date, set_topic_seen,
    undo_off_topic,
)

NEW_TABLES = {"lecture_off_topic", "course_exam_date", "handoff_seen"}


@pytest.fixture
def library(tmp_path):
    with Library(tmp_path / "lecture.db") as lib:
        yield lib


@pytest.fixture
def lecture(library, tmp_path):
    course = library.add_course("病毒学", CourseSettings())
    lecture = library.add_lecture(course, 1, [tmp_path / "a.m4a"])
    library.replace_segments(lecture.id, [Segment(0, 1000, "上课", "zh"), Segment(1000, 2000, "下课了", "zh")])
    return lecture


@pytest.mark.parametrize("old", [6, 7, 8])
def test_old_library_upgrades_with_backup(tmp_path, old):
    path = tmp_path / "lecture.db"
    conn = sqlite3.connect(path)
    for version in range(1, old + 1):
        conn.executescript(MIGRATIONS[version])
    conn.execute("INSERT INTO course (id, name, subject, teaching, note_language, created_at)"
                 " VALUES (1, '旧课', '', 'zh', 'zh', '2026-01-01')")
    conn.execute("INSERT INTO kp_review (course_id, name_norm, reviewed_at) VALUES (1, '甲', '2026-01-02')")
    conn.commit()
    conn.close()
    with Library(path) as library:
        assert library.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 9
        tables = {row[0] for row in library.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert NEW_TABLES <= tables
        assert library.course("旧课").id == 1 and library.reviewed_names(1) == {"甲"}
        assert exam_dates(library) == {} and seen_topics(library, 1) == {}
    backup = sqlite3.connect(tmp_path / f"lecture.db.bak-v{old}")
    assert backup.execute("PRAGMA user_version").fetchone()[0] == old
    assert backup.execute("SELECT name FROM course").fetchone()[0] == "旧课"
    backup.close()


# ---------- 不是本课内容 ----------


def test_off_topic_confirm_change_and_undo(library, lecture):
    assert off_topics(library, lecture.id) == []
    first = confirm_off_topic(library, lecture.id, 1000, None, "left_on")
    assert off_topics(library, lecture.id) == [first] and first.reason_label == "下课忘了关录音"
    changed = confirm_off_topic(library, lecture.id, 1000, None, "other_course")  # 同一段改了原因：不留两条
    assert [item.reason for item in off_topics(library, lecture.id)] == ["other_course"]
    assert undo_off_topic(library, lecture.id, changed.id) and off_topics(library, lecture.id) == []
    assert not undo_off_topic(library, lecture.id, changed.id)


def test_off_topic_expires_when_transcript_changes(library, lecture):
    confirm_off_topic(library, lecture.id, 1000, None, "left_on")
    library.replace_segments(lecture.id, [Segment(0, 1000, "上课", "zh"), Segment(1000, 2000, "下面讲第二节", "zh")])
    assert off_topics(library, lecture.id) == []
    confirm_off_topic(library, lecture.id, 0, 1000, "left_on")  # 再确认时把对应旧听写的那条清掉
    assert library.conn.execute("SELECT COUNT(*) FROM lecture_off_topic").fetchone()[0] == 1


def test_off_topic_contains_lines(library, lecture):
    tail = confirm_off_topic(library, lecture.id, 1000, None, "left_on")
    assert tail.contains(1000) and tail.contains(9000) and not tail.contains(999)
    middle = confirm_off_topic(library, lecture.id, 0, 1500, "other_course")
    assert middle.contains(0) and middle.contains(1499) and not middle.contains(1500)


def test_off_topic_rejects_bad_input(library, lecture, tmp_path):
    with pytest.raises(LibraryError, match="这一段是什么"):
        confirm_off_topic(library, lecture.id, 0, None, "随便")
    for start, end in ((-1, None), (1000, 1000), (1000, 500)):
        with pytest.raises(LibraryError, match="起止时间"):
            confirm_off_topic(library, lecture.id, start, end, "left_on")
    empty = library.add_lecture(library.course("病毒学"), 2, [tmp_path / "b.m4a"])
    with pytest.raises(LibraryError, match="还没有听写"):
        confirm_off_topic(library, empty.id, 0, None, "left_on")
    other = confirm_off_topic(library, lecture.id, 0, None, "left_on")
    assert not undo_off_topic(library, empty.id, other.id)  # 不能用别的讲的地址撤销这一条


# ---------- 考试日期 ----------


def test_exam_date_round_trip_and_clear(library):
    course = library.add_course("病毒学", CourseSettings())
    assert exam_date(library, course.id) is None
    set_exam_date(library, course.id, date(2026, 12, 24))
    set_exam_date(library, course.id, date(2026, 12, 25))
    assert exam_date(library, course.id) == date(2026, 12, 25) and exam_dates(library) == {course.id: date(2026, 12, 25)}
    set_exam_date(library, course.id, None)
    assert exam_dates(library) == {}


def test_exam_date_does_not_touch_exam_plan(library):
    """考试日期和考试方案分开存：填日期不能让笔记被判成按旧方案整理的。"""
    course = library.add_course("病毒学", CourseSettings())
    before = confirmed_plan_fingerprint(library, course)
    set_exam_date(library, course.id, date(2026, 12, 24))
    assert library.course_by_id(course.id) == course and confirmed_plan_fingerprint(library, course) == before


@pytest.mark.parametrize("text", ["", "明天", "2026-2-30", "2026-02-30", "20261224", "0026-12-24", "2026-12-24T00:00"])
def test_bad_exam_date_is_rejected(text):
    with pytest.raises(LibraryError, match="考试日期不正确"):
        parse_exam_date(text)


def test_damaged_exam_date_is_ignored(library):
    course = library.add_course("病毒学", CourseSettings())
    library.conn.execute("INSERT INTO course_exam_date VALUES (?, '改坏了', '')", (course.id,))
    assert exam_dates(library) == {}


# ---------- AI 整理的「看过了」 ----------


def test_topic_seen_is_kept_by_name(library):
    course = library.add_course("病毒学", CourseSettings())
    set_topic_seen(library, course.id, "一步生长曲线 (One-step)", True)
    assert list(seen_topics(library, course.id)) == ["一步生长曲线onestep"]  # 换一版时只差空格标点，仍算同一个考点
    assert library.reviewed_names(course.id) == set()  # 和按章节的进度分开
    set_topic_seen(library, course.id, "一步生长曲线（one-step）", False)
    assert seen_topics(library, course.id) == {}
    with pytest.raises(LibraryError, match="名称不正确"):
        set_topic_seen(library, course.id, "——", True)


def test_deleting_course_removes_marks(library, lecture):
    confirm_off_topic(library, lecture.id, 0, None, "left_on")
    set_exam_date(library, lecture.course_id, date(2026, 12, 24))
    set_topic_seen(library, lecture.course_id, "甲", True)
    library.delete_course(lecture.course_id)
    for table in sorted(NEW_TABLES):
        assert library.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
