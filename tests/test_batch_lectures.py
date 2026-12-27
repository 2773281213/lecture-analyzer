"""批量添加录音：去掉文件名开头相同的字再认讲次；核对页把几行改成同一讲就合成一讲。"""

from __future__ import annotations

from pathlib import Path

import pytest

from lecture_analyzer.lecture_batch import plan_batch_lectures
from lecture_analyzer.library import Library

from .test_web_manage import _client, _post


def _plan(*names: str, next_seq: int = 1, existing: set[int] | None = None) -> list[tuple[int, list[str]]]:
    rows = plan_batch_lectures([Path(name) for name in names], next_seq, existing or set())
    return [(row.seq, [path.stem for path in row.files]) for row in rows]


def test_course_name_prefix_is_ignored():
    """用户真实的起名：前面都带课程名，第一节还写成了点。"""
    assert _plan("病毒学5.m4a", "病毒学2-2.mp4", "病毒学1-3.mp4", "病毒学1.1.mp4", "病毒学1-2.mp4", "病毒学2-1.mp4") == [
        (1, ["病毒学1.1", "病毒学1-2", "病毒学1-3"]), (2, ["病毒学2-1", "病毒学2-2"]), (5, ["病毒学5"])]
    assert _plan("病毒学3-2.mp4", "病毒学3-1.mp4") == [(3, ["病毒学3-1", "病毒学3-2"])]


def test_mixed_batch_only_strips_the_shared_prefix():
    assert _plan("病毒学1.1.mp4", "病毒学1-2.mp4", "病毒学2-1.mp4", "病毒学5.m4a", "11月2日 2.m4a") == [
        (1, ["病毒学1.1", "病毒学1-2"]), (2, ["病毒学2-1"]), (5, ["病毒学5"]), (6, ["11月2日 2"])]


@pytest.mark.parametrize("names", [
    ("11月2日 2.m4a", "11月2日 3.m4a"),  # 日期后面的号是手机录音自己加的，不是第几讲
    ("11月4日 3.m4a", "11月4日 4(1)-2.m4a"),
    ("2026年10月20日 14点32分.m4a", "2026年10月26日 14点31分.m4a"),
    ("发酵学10.1.m4a", "发酵学10.2.m4a"),  # 10 月 1 日、2 日，不是第 10 讲
    ("发酵学10.19（2）.m4a", "发酵学10.19（3）.m4a"),
    ("发酵学10.23-1.m4a", "发酵学10.23-2.m4a"),
    ("录音 1.m4a", "录音 2.m4a"),  # 录音软件自己编的号
    ("新录音 11.m4a", "新录音 12.m4a"),
    ("病毒学4-2.mp4", "病毒学4-4.mp4"),  # 缺了几节，接起来顺序可能不对
])
def test_uncertain_names_are_not_merged(names):
    assert _plan(*names, next_seq=3) == [(3, [Path(names[0]).stem]), (4, [Path(names[1]).stem])]


def test_dotted_numbers_merge_when_the_lecture_number_continues():
    assert _plan("发酵学3.1.mp4", "发酵学3.2.mp4", "发酵学4.1.mp4", next_seq=3) == [
        (3, ["发酵学3.1", "发酵学3.2"]), (4, ["发酵学4.1"])]


@pytest.mark.parametrize("names, expected", [
    (("病毒学第1讲-1.mp4", "病毒学第1讲-2.mp4"), [(1, ["病毒学第1讲-1", "病毒学第1讲-2"])]),
    (("病毒学第三讲（后）.mp4", "病毒学第三讲（前）.mp4"), [(3, ["病毒学第三讲（前）", "病毒学第三讲（后）"])]),
    (("2026秋病毒学1-1.mp4", "2026秋病毒学1-2.mp4"), [(1, ["2026秋病毒学1-1", "2026秋病毒学1-2"])]),
    (("Virology Lecture 3 part2.mp4", "Virology Lecture 3 part1.mp4"),
     [(3, ["Virology Lecture 3 part1", "Virology Lecture 3 part2"])]),
])
def test_prefix_before_explicit_lecture_names(names, expected):
    assert _plan(*names) == expected


def test_rows_with_the_same_number_become_one_lecture(m1_env, tmp_path):
    media = [tmp_path / f"发酵学10.19（{n}）.m4a" for n in (2, 3)] + [tmp_path / "发酵学10.21.m4a"]
    for path in media:
        path.write_bytes(b"fake")
    client = _client(m1_env)
    page = _post(client, f"/courses/{m1_env.course_id}/lectures/batch/preview",
                 paths="\n".join(map(str, media)), kind="normal", run="0").text
    assert "改成一样" in page and "data-batch" in page
    done = _post(client, f"/courses/{m1_env.course_id}/lectures/batch", row_count="3", kind="normal", date="", run="0",
                 include0="1", seq0="20", title0="", files0=[str(media[0])],
                 include1="1", seq1="20", title1="灭菌", files1=[str(media[1])],
                 include2="1", seq2="21", title2="", files2=[str(media[2])])
    assert done.status_code == 303
    assert "加好了 2 讲，共 3 段录音" in client.get(done.headers["location"]).text
    with Library(m1_env.cfg.data_dir / "lecture.db") as library:
        added = {x.seq: x for x in library.lectures(library.course_by_id(m1_env.course_id))}
    assert [Path(part.media_path).name for part in added[20].parts] == [media[0].name, media[1].name]
    assert added[20].title == "灭菌" and len(added[21].parts) == 1


