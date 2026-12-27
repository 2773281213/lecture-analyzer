"""录音还在不在原处：要重新读录音、重新听写之前先看，不在就不开始，做好的那份原样留着。"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from pathlib import Path

from .books import work_dir
from .library import Lecture, Library, LibraryError

FINISHED = ("done", "skipped")
KEEP_WORDS = "不重做了，保留原来的"
SHOWN = 3  # 提示里最多写几个完整路径


class RecordingMissing(LibraryError):
    """要用到的录音不在原处。"""


def part_wav(data_dir: Path, lecture_id: int, part: int) -> Path:
    """从录音里取出来的声音；中间文件清理过就没有了。"""
    return work_dir(data_dir, lecture_id) / "parts" / f"part-{part}.wav"


def missing_recordings(data_dir: Path, lecture: Lecture, force: Collection[str] = ()) -> list[str]:
    """按 force 处理这一讲时要用到、但不在原处的录音（完整路径）；用不到录音时返回空列表。

    指明从读取录音做起的必须有原来的文件；其余情况，声音取出来过并且还留着就够用。"""
    reread = "all" in force or "media" in force
    if not reread and "transcribe" not in force and all(
            lecture.step_state(step) in FINISHED for step in ("media", "transcribe")):
        return []
    return [part.media_path for part in lecture.parts if not Path(part.media_path).is_file()
            and (reread or not part_wav(data_dir, lecture.id, part.part).is_file())]


def path_words(paths: Iterable[str]) -> str:
    found = list(dict.fromkeys(paths))
    more = f"，还有 {len(found) - SHOWN} 个" if len(found) > SHOWN else ""
    return "、".join(found[:SHOWN]) + more


def missing_text(paths: Iterable[str]) -> str:
    return f"没找到录音文件 {path_words(paths)}"


def check_earlier_parts(data_dir: Path, lecture: Lecture) -> None:
    """后面再接一段会让整讲重新处理：前面几段的录音不在了就接不上，不能让做好的一讲变成没做完。"""
    if missing := missing_recordings(data_dir, lecture, ("transcribe",)):
        raise RecordingMissing(f"没有接上：接上以后整讲要重新处理，但{missing_text(missing)}。把录音放回原处再接")


def can_keep(lecture: Lecture) -> bool:
    """读录音或听写没重做成，而原来的听写还算数：可以不重做，接着用原来的。

    这两步真的重做过，后面的步骤会一起清掉；所以后面还是做好的，就说明听写还是原来那一份。"""
    heard = lecture.step_state("transcribe")
    return (lecture.step_state("media") in (*FINISHED, "failed")
            and (heard in FINISHED or (heard == "failed" and lecture.step_state("extract") in FINISHED)))


def redo_failed(lecture: Lecture) -> bool:
    """重做停在了读录音或听写，但可以退回原来的样子。"""
    return can_keep(lecture) and "failed" in (lecture.step_state("media"), lecture.step_state("transcribe"))


def keep_old(library: Library, lectures: Sequence[Lecture], *, absent: bool = False) -> list[Lecture]:
    """这几讲不重做了，恢复成做好的样子；返回处理了哪几讲（没有原来的内容可留的不动）。absent 见 Library.keep_steps。"""
    kept = [lecture for lecture in lectures if can_keep(lecture)]
    for lecture in kept:
        library.keep_steps(lecture.id, [step for step in ("media", "transcribe") if lecture.step_state(step) == "failed"],
                           absent=absent)
    return kept
