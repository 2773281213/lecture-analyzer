"""总复习「按题型」模式：v6 迁移与 CourseMemory 的按题型存储（复习讲义、题型归类缓存）。"""

import sqlite3
from pathlib import Path

from lecture_analyzer.course import CourseSettings
from lecture_analyzer.knowledge import CourseMemory
from lecture_analyzer.library import Library
from lecture_analyzer.library_schema import MIGRATIONS, SCHEMA_VERSION

from .conftest import make_profile

DB = "lecture.db"


def _legacy_library(path: Path) -> None:
    """建一个停在 v5 的旧书库，并写一门课。"""
    conn = sqlite3.connect(path)
    try:
        for version in range(1, 6):
            conn.executescript(MIGRATIONS[version])
        conn.execute(
            "INSERT INTO course (name, subject, teaching, note_language, created_at)"
            " VALUES ('病毒学', '病毒学', 'zh', 'zh', '2026-10-01')"
        )
        conn.commit()
    finally:
        conn.close()


def test_migration_from_v5_adds_type_review_tables(tmp_path):
    path = tmp_path / DB
    _legacy_library(path)
    with Library(path) as library:
        assert library.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 6
        [course] = library.courses()
        assert course.name == "病毒学"
        memory = CourseMemory(library)
        assert memory.type_reviews(course.id) == {} and memory.type_map(course.id) is None
        columns = {row["name"] for row in library.conn.execute("PRAGMA table_info(review_by_type)")}
        assert columns == {"course_id", "question_type", "type_key", "fingerprint", "result_json", "model_profile",
                           "model", "created_at"}
        map_columns = {row["name"] for row in library.conn.execute("PRAGMA table_info(review_type_map)")}
        assert map_columns == {"course_id", "fingerprint", "result_json", "model_profile", "model", "created_at"}
    assert (tmp_path / f"{DB}.bak-v5").is_file()


def test_course_memory_type_review_and_map_crud_and_cascade(tmp_path):
    profile = make_profile()
    with Library(tmp_path / DB) as library:
        course = library.add_course("药理学", CourseSettings(subject="药理学"))
        memory = CourseMemory(library)
        assert memory.type_reviews(course.id) == {} and memory.type_map(course.id) is None

        memory.save_type_review(course.id, "名词解释", "term", "f1", '{"v": 1}', profile)
        memory.save_type_review(course.id, "简答题", "short", "f1", '{"v": 2}', profile)
        stored = memory.type_reviews(course.id)
        assert set(stored) == {"名词解释", "简答题"}
        first = stored["名词解释"]
        assert (first.question_type, first.type_key, first.fingerprint, first.result_json, first.model) == (
            "名词解释", "term", "f1", '{"v": 1}', "fake-model")
        assert first.created_at

        # 同一题型再存一次：覆盖原来那份，不新增
        memory.save_type_review(course.id, "名词解释", "term", "f2", '{"v": 3}', profile)
        stored = memory.type_reviews(course.id)
        assert len(stored) == 2
        assert (stored["名词解释"].fingerprint, stored["名词解释"].result_json) == ("f2", '{"v": 3}')

        # 只保留现有的题型
        memory.prune_type_reviews(course.id, ["简答题"])
        assert set(memory.type_reviews(course.id)) == {"简答题"}

        # 归类缓存：读、覆盖、清空
        memory.save_type_map(course.id, "map-1", '{"assignments": []}', profile)
        cached = memory.type_map(course.id)
        assert cached is not None
        assert (cached.fingerprint, cached.result_json, cached.model) == ("map-1", '{"assignments": []}', "fake-model")
        assert cached.created_at
        memory.save_type_map(course.id, "map-2", '{"assignments": [1]}', profile)
        assert memory.type_map(course.id).fingerprint == "map-2"
        memory.clear_type_map(course.id)
        assert memory.type_map(course.id) is None

        # 删除课程：两张新表的对应行都随外键级联删除
        memory.save_type_review(course.id, "名词解释", "term", "f2", '{"v": 3}', profile)
        memory.save_type_map(course.id, "map-3", "{}", profile)
        library.delete_course(course.id)
        assert memory.type_reviews(course.id) == {} and memory.type_map(course.id) is None
        for table in ("review_by_type", "review_type_map"):
            assert library.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
