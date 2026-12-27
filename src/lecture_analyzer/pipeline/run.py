"""单讲处理流程：抽音频 → 转写 → 匹配课件 → 整理笔记 → 校验原话 → 整合课程记忆 → 上架。

每一步的进度记在书库里，可以断点续跑。某一步重跑后，依赖它的步骤（STEP_DEPS）也跟着重跑；
一讲由多节组成时，各节分别抽音频、分别转写（分片缓存按节保留），再拼成整讲的统一时间轴。
开始分析前，课程必须先选择是否提供课件（课件关卡）。课件在转写之后匹配：之后再导入课件，
只需重新匹配和整理笔记，不用重新转写；重新匹配的结果与笔记所用的页相同时，也不重新整理笔记。
整理笔记前，考试方案必须已确认或已跳过（方案关卡，见 pipeline/exam_plan.py）：还没有方案时先从来源讲分析，
然后停在整理笔记之前（不算失败），等用户确认后接着处理。
"""

from __future__ import annotations

import json
import shutil
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Sequence

from ..asr import create_backend, resolve_spec
from ..asr.base import ASRBackend, Segment
from ..asr.fallback import fill_skipped
from ..asr.models import download_models
from ..books import export_course, work_dir
from ..config import AppConfig
from ..exam_plans import ExamPlanStore, notes_plan_fingerprint, plan_block
from ..knowledge import CourseMemory
from ..library import (
    LECTURE_STEPS as STEPS, STEP_DEPS, Course, Lecture, LecturePart, Library, LibraryError, PageRef, downstream_steps,
)
from ..llm import (
    HarnessChannel,
    LLMError,
    ModelProfile,
    Usage,
    billed_profile,
    create_provider,
    fallback_metadata,
    reset_clause,
)
from ..locks import hold, lecture_lock, memory_lock
from ..materials import PAGE_KINDS, MaterialStore
from ..media import extract_audio, wav_duration_ms
from ..parallel import ParallelStopped
from ..recordings import RecordingMissing, can_keep, keep_old, missing_recordings, missing_text, part_wav
from ..schemas import LectureNotes, PageDigest
from ..timecode import format_ms
from .coverage import NotesCoverage, gap_text, notes_coverage
from .exam_plan import ensure_exam_plan
from .extract import extract_lecture, part_starts
from .ingest import digest_materials, digest_pending
from .integrate import IntegrateContext, IntegrateOutcome, integrate_through, plan_rebuild, rebuild
from .slides import course_terms, describe_pages, match_files, match_lecture
from .validate import pass_rate, validate_signals

STEP_LABELS = {
    "media": "抽取音频",
    "transcribe": "转写",
    "slides": "匹配课件",
    "extract": "整理笔记",
    "validate": "校验原话",
    "integrate": "整合课程记忆",
    "book": "上架",
}
FINISHED = ("done", "skipped")
COURSE_WIDE_STEPS = ("integrate", "book")  # 重写这门课的课程记忆、导出整门课：拿着课程记忆锁做（见 locks.py）
GAP_WARNING_MS = 120_000  # 转写中超过 2 分钟没有内容时提醒（可能漏转）


@dataclass(frozen=True)
class RunOptions:
    force: frozenset[str] = field(default_factory=frozenset)  # 强制重跑的步骤
    since: str = ""  # 接着做上次没做完的重做：force 里的步骤，每一讲只重跑这个时间以后还没重做好的
    model: str | None = None  # 临时指定"整理笔记"和"整合课程记忆"使用的模型档案
    asr: str | None = None  # 临时指定转写方案，如 llm:gemini、qwen3:1.7b
    # 任务被暂停或取消时返回真：并发转写不再提交新的切片（任务系统平时直接结束子进程，这里是另一种书架程序
    # 先改了任务状态、进程还没被结束时的兜底）
    stop: Callable[[], bool] | None = field(default=None, compare=False)


class NotesRejected(RuntimeError):
    """新笔记没有依据，或比旧笔记漏得更多：丢弃新的，旧笔记原样保留。"""


class LecturesNotUpdated(LibraryError):
    """处理完了，但有几讲的新笔记被拒、仍是旧笔记（命令行直接显示说明，后台任务记为失败）。"""


class LectureRunner:
    def __init__(
        self,
        cfg: AppConfig,
        library: Library,
        lecture: Lecture,
        options: RunOptions | None = None,
        report: Callable[[str], None] = print,
    ) -> None:
        self.cfg = cfg
        self.library = library
        self.lecture_id = lecture.id
        self.course = library.course_by_id(lecture.course_id)
        self.options = options or RunOptions()
        self.report = report
        self.work_dir = work_dir(cfg.data_dir, lecture.id)
        self._executed: set[str] = set()  # 本次运行中实际执行过、结果有变化的步骤
        self._unchanged: set[str] = set()  # 执行了但结果和之前相同的步骤（不带动下游重跑）
        self._notes_plan_fp = ""  # 这次整理笔记用的考试方案版本（记进进度，供「笔记按旧方案整理」提示用）

    @property
    def lecture(self) -> Lecture:
        return self.library.lecture_by_id(self.lecture_id)

    @property
    def executed(self) -> bool:
        """本次运行是否真的执行过至少一个步骤（结果不变但确实做过的也算）。"""
        return bool(self._executed or self._unchanged)

    def run(self) -> Lecture:
        check_slides_choice(self.course)
        if missing := missing_recordings(self.cfg.data_dir, self.lecture, self.options.force):
            raise RecordingMissing(missing_text(missing))  # 还没开始，各步的状态都不动
        self._executed.clear()
        self._unchanged.clear()
        for step in STEPS:
            if not self._needs(step):
                self.report(f"跳过「{STEP_LABELS[step]}」（已完成）")
                continue
            if step == "extract":  # 方案关卡：没确认时抛出 AwaitingExamPlan，这一步不记为失败
                self.course = ensure_exam_plan(self.cfg, self.library, self.course, self.report)
            self.report(f"开始「{STEP_LABELS[step]}」…")
            with self._course_wide(step):  # 连同步骤状态一起写完才放开，删除讲时看到的状态是一致的
                try:
                    state, detail = getattr(self, f"_step_{step}")()
                except ParallelStopped:  # 暂停或取消：不记为失败，已完成的切片都还在缓存里
                    raise
                except Exception as exc:  # 记录失败原因后照常抛出，交给调用方处理
                    extra = None
                    if step == "extract":
                        # 旧笔记还在：失败只改状态，保留它按哪一版方案整理的标记，否则「按旧版方案整理」的提示会消失
                        previous = notes_plan_fingerprint(self.lecture)
                        if previous is not None:
                            extra = {"plan_fp": previous}
                    self.library.set_step(self.lecture_id, step, "failed", f"{type(exc).__name__}: {exc}",
                                          extra=extra)
                    raise
                # 上游步骤有实质变化时，连同写入 done 一起级联清空下游步骤：
                # 即使后续在考试方案关卡停下或任务被暂停，新进程续跑也不会沿用旧笔记/旧产物
                cascade = () if step in self._unchanged else downstream_steps(step)
                extra = {"plan_fp": self._notes_plan_fp} if step == "extract" else None
                self.library.set_step(self.lecture_id, step, state, detail, reset=cascade, extra=extra)
            if step not in self._unchanged:
                self._executed.add(step)
            self.report(f"完成「{STEP_LABELS[step]}」：{detail}")
        return self.lecture

    def _course_wide(self, step: str) -> AbstractContextManager[None]:
        """整合课程记忆和上架拿着这门课的课程记忆锁：不和删除、移动讲同时改课程记忆和导出文件。"""
        if step not in COURSE_WIDE_STEPS:
            return nullcontext()
        return hold(memory_lock(self.cfg.data_dir, self.course.id),
                    on_wait=lambda: self.report("等这门课的其他操作（删除、移动讲等）结束…"))

    def _needs(self, step: str) -> bool:
        return (
            self.lecture.step_state(step) not in FINISHED
            or step in self.options.force
            or bool(self._executed.intersection(STEP_DEPS[step]))
        )

    # ---------- 各步骤：返回（状态，说明） ----------

    def _step_media(self) -> tuple[str, str]:
        lecture = self.lecture
        total = 0
        for part in lecture.parts:
            self._extract_part(part, only_if_changed="media" not in self.options.force)
            duration = wav_duration_ms(self._part_wav(part))
            self.library.set_part_duration(self.lecture_id, part.part, duration)
            total += duration
        self.library.update_lecture(self.lecture_id, duration_ms=total)
        parts = f"{len(lecture.parts)} 节，" if len(lecture.parts) > 1 else ""
        return "done", f"{parts}时长 {format_ms(total)}"

    def _step_slides(self) -> tuple[str, str]:
        if self.course.slides == "none":
            return self._pages_result([], "skipped", "这门课不提供课件")
        store = MaterialStore(self.library)
        current = store.lecture_pages(self.lecture_id)
        titles = {m.id: m.title for m in store.list(self.course)}
        if current and all(page.source == "manual" for page in current):
            refs = [page.ref for page in current]
            # 手动指定的页也要先识别，整理笔记时才用得上
            pinned = [store.get(material_id) for material_id in sorted({ref.material_id for ref in refs})]
            digest_materials(self.cfg, self.library, pinned, report=self.report)
            return self._pages_result(refs, "done", "手动指定：" + describe_pages(refs, titles))
        digest_pending(self.cfg, self.library, self.course, PAGE_KINDS, report=self.report)
        files = match_files(store, self.course)
        if not files:
            return self._pages_result([], "skipped", "课程资料里还没有可匹配的课件页")
        profile = self.cfg.profile_for_step("match")
        try:
            result = match_lecture(create_provider(profile), files, self.library.segments(self.lecture_id),
                                   self.course.settings, effort=self.cfg.effort_for_step("match"))
        except LLMError as exc:
            if exc.usage != Usage():
                self._log("match", profile, exc.usage)
            raise
        used = billed_profile(result, profile)  # 主模型拒答时按实际作答的备用档案记账
        self._log("match", used, result.usage)
        store.set_lecture_pages(self.lecture_id, result.refs, "auto")
        dropped = f"；目录过长，按术语筛掉了 {result.dropped_files} 份文件" if result.dropped_files else ""
        detail = f"{describe_pages(result.refs, titles)}（{used.model}）{dropped}；{result.note}"
        return self._pages_result(result.refs, "done", detail)

    def _pages_result(self, refs: list[PageRef], state: str, detail: str) -> tuple[str, str]:
        """匹配到的页与现有笔记所用的页相同时，不带动"整理笔记"重跑。"""
        notes_pages = self.library.note_pages(self.lecture_id)
        if self.library.notes(self.lecture_id) is not None and sorted(refs) == sorted(notes_pages):
            self._unchanged.add("slides")
            detail += "（与现有笔记所用的页相同，不需要重新整理笔记）"
        return state, detail

    def _step_transcribe(self) -> tuple[str, str]:
        lecture = self.lecture
        hotwords = course_terms(self.library, self.course)
        asr_dir = self.work_dir / "asr"
        spec = resolve_spec(self.cfg, self.options.asr or self.course.asr, self.course.settings)
        download_models(self.cfg, spec, self.report)  # 本地方案第一次使用时先下载模型（显示进度）
        backend = create_backend(self.cfg, spec, work_dir=asr_dir, settings=self.course.settings)
        # 并发转写只对大模型后端生效；本地模型忽略这两个设置
        backend.workers = max(self.cfg.asr.llm_workers, 1)
        backend.should_stop = self.options.stop
        # 大模型转写每请求一次就记一次账：中途失败、任务被暂停或取消（进程被结束）时已花的用量也不丢，
        # 重跑时已缓存的片段不再请求、也不再计费
        backend.on_usage = lambda profile, usage: self._log("transcribe", profile, usage)
        segments: list[Segment] = []
        notes: list[str] = []
        try:
            for part, offset in zip(lecture.parts, lecture.part_offsets()):
                part_segments, note = self._transcribe_part(backend, asr_dir, part, hotwords)
                segments += [replace(s, start_ms=s.start_ms + offset, end_ms=s.end_ms + offset) for s in part_segments]
                notes += [note] if note else []
        finally:
            backend.close()
        self.library.replace_segments(self.lecture_id, segments)
        detail = "".join(f"；{note}" for note in notes) + _gap_warning(segments, lecture.duration_ms)
        return "done", f"{len(segments)} 句（{backend.name}）{detail}"

    def _step_extract(self) -> tuple[str, str]:
        segments = self.library.segments(self.lecture_id)
        if not segments:
            raise RuntimeError("转写结果为空，无法整理笔记")
        profile = self.cfg.profile_for_step("extract", self.options.model)
        refs, digests, sources = self._lecture_slides()
        plan = ExamPlanStore(self.library).active(self.course)
        previous, previous_time = self._previous_notes()  # 调用模型之前读：旧笔记有问题时不会白花一次用量
        from ..llm.harness.broker import harness_scope, reset_scope_harness

        # 持久会话作用域：默认按讲（同一讲多窗口共享会话）；配置 extract_session="course" 时整门课共享
        purpose = f"extract:{self.lecture_id}"
        course_shared = str(profile.options.get("extract_session", "lecture")) == "course"
        if course_shared:
            purpose = f"extract-course:{self.course.id}"
        if (
            isinstance(profile, HarnessChannel)
            and profile.uses_persistent_session
            and (not course_shared or "extract" in self.options.force)
        ):
            reset = reset_scope_harness(self.cfg.data_dir, self.course.id, purpose)
            if reset.unconfirmed or reset.busy:
                raise RuntimeError(
                    "整理笔记的旧会话可能仍在，未能确认会话已重置，请稍后重试"
                )
        with harness_scope(self.course.id, purpose):
            result = extract_lecture(
                create_provider(profile), segments, digests, self.course.settings,
                effort=self.cfg.effort_for_step("extract"), starts=part_starts(segments, self.lecture.part_offsets()),
                instructions=self.course.instructions, sources=sources,
                exam_plan=plan_block(plan, "extract"),
                on_call=lambda used_profile, usage: self._log("extract", used_profile, usage),
                lecture_id=self.lecture_id,
            )
        # 记下这次笔记用的方案版本：以后方案改了、用户选择「只更新打分与总复习」时，页面据此提示旧笔记
        self._notes_plan_fp = plan.fingerprint() if plan is not None else ""
        notes = result.output
        used = billed_profile(result, profile)  # 主模型拒答时由备用档案接手，记账和记录都按实际作答的档案
        coverage = self._checked_coverage(notes, segments, previous, previous_time)
        self.library.save_notes(self.lecture_id, notes, used.name, used.model, refs)
        title = self.lecture.title
        # 标题是空的，或者就是上次笔记生成的（没手动改过）：跟着新笔记更新，例如改了笔记语言之后
        if not title or (previous is not None and title == previous.title):
            self.library.update_lecture(self.lecture_id, title=notes.title)
        windows = f"，分 {result.windows} 段整理" if result.windows > 1 else ""
        fallback = fallback_metadata(result, profile)
        fallback_note = ""
        if fallback is not None:
            fallback_note = f"，备用模型 {fallback['to']} 接手"
            if fallback.get("reset_at"):
                fallback_note += f"，原来的模型额度{reset_clause(fallback['reset_at'])}"
        detail = (f"{len(notes.knowledge_points)} 个知识点、{len(notes.signals)} 个考点信号"
                  f"（{used.model}{windows}{fallback_note}）")
        if coverage.incomplete:
            detail += f"；注意：{gap_text(coverage)}没有整理进笔记"
        return "done", detail

    def _previous_notes(self) -> tuple[LectureNotes | None, str]:
        """旧笔记和它的生成时间；读不出来（JSON 损坏）就当作没有，重新整理才能把它换掉。"""
        try:
            return self.library.notes(self.lecture_id), self.library.notes_time(self.lecture_id)
        except ValueError:
            return None, ""

    def _checked_coverage(
        self, notes: LectureNotes, segments: Sequence[Segment], previous: LectureNotes | None, previous_time: str
    ) -> NotesCoverage:
        """检查新笔记是否完整；没有依据，或比旧笔记漏得更多时抛错，不覆盖旧笔记（旧笔记还在时为 NotesRejected）。"""
        coverage = notes_coverage(notes, segments)
        if coverage.no_evidence:
            reason = "笔记没有知识点和例题，或没有引用课堂转写，可能是输入没有完整送达模型"
            if previous is None:
                raise RuntimeError(f"{reason}，请重试或换用其他模型")
            raise NotesRejected(f"{reason}；已保留原来的笔记，请重试或换用其他模型")
        # 重新转写后句子编号全变了，更早的旧笔记不能再拿来比较；两个时间格式相同，可以直接比先后
        transcribed = self.lecture.status.get("transcribe", {}).get("at", "")
        if coverage.incomplete and previous is not None and previous_time >= transcribed:
            old = notes_coverage(previous, segments)
            if not old.no_evidence and coverage.gap_chars > old.gap_chars:  # 旧笔记本身没有依据时不值得保留
                raise NotesRejected(
                    f"这次整理漏掉了 {gap_text(coverage)}，比原来的笔记漏得更多；"
                    "已保留原来的笔记，请重试或换用其他模型"
                )
        return coverage

    def _step_validate(self) -> tuple[str, str]:
        notes = self.library.notes(self.lecture_id)
        if notes is None:
            raise RuntimeError("还没有笔记，无法校验原话")
        checked = validate_signals(notes.signals, self.library.segments(self.lecture_id))
        self.library.replace_signals(self.lecture_id, checked)
        if not checked:
            return "done", "没有考点信号，无需校验"
        passed = sum(c.valid for c in checked)
        return "done", f"原话校验通过 {passed}/{len(checked)}（{pass_rate(checked):.0%}）"

    def _step_integrate(self) -> tuple[str, str]:
        context = integrate_context(self.cfg, self.library, self.options.model, self.report)
        outcome = integrate_through(context, self.course, self.lecture)
        return "done", outcome.details.get(self.lecture_id, "") + _outcome_note(outcome, self.lecture_id)

    def _step_book(self) -> tuple[str, str]:
        folders = export_course(self.library, self.cfg.data_dir, self.course)
        return "done", str(folders[self.lecture_id])

    # ---------- 辅助 ----------

    def _lecture_slides(self) -> tuple[list[PageRef], list[PageDigest], list[str]]:
        """本讲对应的课件页：按本讲内的顺序编号为 P1、P2…，并注明出处（"资料名 第 N 页"）。"""
        store = MaterialStore(self.library)
        refs = [page.ref for page in store.lecture_pages(self.lecture_id)]
        found = store.page_digests(refs)
        refs = [ref for ref in refs if ref in found]
        digests = [found[ref].model_copy(update={"page_no": i}) for i, ref in enumerate(refs, start=1)]
        return refs, digests, store.page_labels(refs)

    def _part_wav(self, part: LecturePart) -> Path:
        return part_wav(self.cfg.data_dir, self.lecture_id, part.part)

    def _extract_part(self, part: LecturePart, only_if_changed: bool) -> None:
        """抽出这一节的音频；源文件没变（或已经不在了）且已有音频时跳过。"""
        wav = self._part_wav(part)
        stamp = wav.with_suffix(".source.json")
        source = _fingerprint(Path(part.media_path))
        if only_if_changed and wav.is_file() and (source is None or _read_json(stamp) == source):
            return
        extract_audio(Path(part.media_path), wav)
        stamp.write_text(json.dumps(source), encoding="utf-8")

    def _transcribe_part(
        self, backend: ASRBackend, asr_dir: Path, part: LecturePart, hotwords: Sequence[str]
    ) -> tuple[list[Segment], str]:
        wav = self._part_wav(part)
        if not wav.is_file():  # 中间文件被清理过时重新抽取
            self._extract_part(part, only_if_changed=False)
        self._refresh_part_cache(asr_dir, part, hotwords)
        prefix = f"第 {part.part} 节 " if len(self.lecture.parts) > 1 else ""
        backend.progress = lambda text: self.report(f"转写{prefix.strip()}：{text}")
        segments = backend.transcribe(wav, hotwords)
        skipped = list(getattr(backend, "skipped", []))
        if not skipped:
            return segments, ""
        # 被上游拦截的片段，用本地模型补转
        fallback_dir = asr_dir / f"part-{part.part}-fallback"
        filled, message = fill_skipped(self.cfg, self.course.settings, wav, skipped, fallback_dir,
                                       on_usage=backend.on_usage)
        return sorted([*segments, *filled], key=lambda s: s.start_ms), prefix + message

    def _refresh_part_cache(self, asr_dir: Path, part: LecturePart, hotwords: Sequence[str]) -> None:
        """转写的分片缓存按节判断是否作废：这一节的源文件或热词变了才清掉（热词不看顺序：旧版本写下的顺序是随机的）。

        强制重跑转写时保留仍然有效的缓存，只重新请求没有结果的片段（例如此前被拦截、由本地模型补转的）；
        要完全重新转写，删掉 data/work/lecture-N/asr。
        """
        manifest = asr_dir / f"part-{part.part}.json"
        previous = _read_json(manifest)
        current = {"source": _fingerprint(Path(part.media_path)), "hotwords": list(hotwords)}
        if current["source"] is None and previous:  # 源文件不在了：已抽出的音频仍可用，保留缓存
            current["source"] = previous.get("source")
        if not _same_cache_key(previous, current):
            for path in asr_dir.glob(f"part-{part.part}[_-]*"):
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink(missing_ok=True)
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps(current, ensure_ascii=False), encoding="utf-8")

    def _log(self, step: str, profile: ModelProfile, usage: Usage) -> None:
        self.library.log_call(self.lecture_id, step, profile, usage)


def process_lectures(
    cfg: AppConfig, library: Library, course: Course, lectures: Sequence[Lecture] | None, options: RunOptions,
    report: Callable[[str], None], announce: Callable[[Lecture], None] = lambda lecture: None,
) -> int:
    """依次处理讲，返回处理了几讲（命令行和后台任务共用）。

    lectures 为 None 时处理这门课所有没完成的讲；强制重跑某一步时为全部讲。announce 在开始处理每一讲前调用。
    考试方案还没确认时，处理到整理笔记前停下并抛出 AwaitingExamPlan（调用方当作"等待确认"而不是失败）。
    处理每一讲时拿着它的讲锁（见 locks.py）：这一讲不会在处理中途被删除或移走，其他讲照常可以。
    某一讲的新笔记被拒、旧笔记还有效时，接着处理后面的讲，全部处理完再抛出 LecturesNotUpdated；其他错误立即停下。
    要重做的讲录音不在原处、但原来的内容还在时也一样：保留原来的，接着处理后面的讲。
    """
    check_slides_choice(course)  # 课件关卡：先选择是否提供课件
    processed = 0
    rejected: list[tuple[Lecture, str]] = []  # 保留了旧笔记的讲和原因
    absent: list[str] = []  # 录音不在、没有重做的讲
    for lecture in lectures if lectures is not None else library.lectures(course):
        with hold(lecture_lock(cfg.data_dir, lecture.id),
                  on_wait=lambda: report(f"等第 {lecture.seq} 讲的其他操作（删除、追加节等）结束…")):
            # 处理前一讲可能把后面的讲标记为课程记忆待更新，所以到这一讲时再判断要不要处理；
            # 处理前面几讲时，这一讲可能已被删除，或已移到别的课程（处理整门课时不再管它）
            current = _current(library, lecture, course if lectures is None else None)
            if current is None:
                continue
            if lectures is None and not options.force and all(current.step_state(step) in FINISHED for step in STEPS):
                continue
            announce(current)
            force = frozenset(current.steps_to_redo(options.force, options.since)) if options.since else options.force
            missing = missing_recordings(cfg.data_dir, current, force)
            if missing and can_keep(current):
                absent.append(f"第 {current.seq} 讲没有重做，仍是原来的内容：{missing_text(missing)}。")
                report(absent[-1])
                keep_old(library, [current], absent=True)
                continue
            runner = LectureRunner(cfg, library, current, replace(options, force=force), report=report)
            try:
                runner.run()
            except Exception as exc:
                # 校验仍是完成状态：旧笔记和它的整合结果都有效，后面的讲整合时会照常带上它。
                # 课件换过或重新转写过时，下游步骤已清空，接着做会让课程记忆丢掉这一讲，只能停下
                if isinstance(exc, NotesRejected) and runner.lecture.step_state("validate") == "done":
                    report(f"没有更新：{exc}")
                    rejected.append((current, str(exc)))
                    continue
                if rejected:  # 用附注补充：异常的类型、原文、额度恢复时间都不变，显示时由 error_text 带上
                    exc.add_note(f"另外，{_kept_text([lecture for lecture, _ in rejected])}（原因见这几讲的处理记录）。")
                if absent:
                    exc.add_note("另外，" + "".join(absent))
                raise
            if runner.executed:
                processed += 1
    if rejected or absent:
        done = f"其余 {processed} 讲已处理完成。" if processed and not rejected else ""
        raise LecturesNotUpdated("".join(absent) + done + _rejected_text(
            library, rejected, processed, options))
    return processed


def _rejected_text(
    library: Library, rejected: Sequence[tuple[Lecture, str]], processed: int, options: RunOptions
) -> str:
    if not rejected:
        return ""
    hint = "想再重做这几讲，点「再试一次」就行，已经重做好的讲不会重来。" if processed and options.force else ""
    return _not_updated_text(library, rejected, processed, hint)


def _seqs(lectures: Sequence[Lecture]) -> str:
    return "、".join(str(lecture.seq) for lecture in lectures)


def _kept_text(lectures: Sequence[Lecture]) -> str:
    return f"第 {_seqs(lectures)} 讲没有更新，仍是原来的笔记"


def _not_updated_text(
    library: Library, rejected: Sequence[tuple[Lecture, str]], processed: int, hint: str
) -> str:
    """说明哪几讲没有更新、其余几讲已完成、接下来怎么做（hint）、各是什么原因；任务列表只显示开头一段，结论写在最前。"""
    lectures = [lecture for lecture, _ in rejected]
    text = _kept_text(lectures)
    text += (f"；其余 {processed} 讲已处理完成。" if processed else "。") + hint
    text += "".join(f"第 {lecture.seq} 讲：{reason}。" for lecture, reason in rejected)
    # 后面没有别的讲带它重新整合（例如最后一讲），或上次整合就没成功：课程记忆里暂时缺这一讲
    missing = [lecture for lecture in existing_lectures(library, [lecture.id for lecture in lectures])
               if lecture.step_state("integrate") != "done"]
    if missing:
        text += f"第 {_seqs(missing)} 讲的知识点还没有重新分章：在课程页点「重新分章」。"
    return text


def existing_lectures(library: Library, lecture_ids: Sequence[int]) -> list[Lecture]:
    """这些编号里还在的讲（任务排队时，其中的讲可能已被删除）。"""
    found = []
    for lecture_id in lecture_ids:
        try:
            found.append(library.lecture_by_id(lecture_id))
        except LibraryError:
            continue
    return found


def _current(library: Library, lecture: Lecture, course: Course | None) -> Lecture | None:
    """重新读取这一讲；已被删除、或不在 course 里了（给了 course 时）返回 None。"""
    found = existing_lectures(library, [lecture.id])
    if not found or (course is not None and found[0].course_id != course.id):
        return None
    return found[0]


def integrate_context(
    cfg: AppConfig, library: Library, model: str | None = None, report: Callable[[str], None] = lambda message: None
) -> IntegrateContext:
    profile = cfg.profile_for_step("integrate", model)
    return IntegrateContext(
        library, CourseMemory(library), create_provider(profile), effort=cfg.effort_for_step("integrate"),
        budget=cfg.memory.integrate_budget, recent_lectures=cfg.memory.recent_lectures, report=report,
    )


def rebuild_course(
    cfg: AppConfig, library: Library, course: Course, from_seq: int | None = None, model: str | None = None,
    report: Callable[[str], None] = print,
) -> IntegrateOutcome | None:
    """重建课程记忆并重新导出（命令行和后台任务共用）；已是最新时返回 None，不调用模型。
    整个过程拿着这门课的课程记忆锁（见 locks.py）。"""
    with hold(memory_lock(cfg.data_dir, course.id), on_wait=lambda: report("等这门课的其他操作（删除、移动讲等）结束…")):
        planned = plan_rebuild(library, CourseMemory(library), course, from_seq)
        if not planned:
            return None
        report(f"将调用模型整合 {len(planned)} 讲：" + "、".join(f"第 {x.seq} 讲" for x in planned))
        outcome = rebuild(integrate_context(cfg, library, model, report), course, from_seq)
        if outcome is None:
            return None
        for lecture in outcome.integrated:
            report(f"第 {lecture.seq} 讲：{outcome.details[lecture.id]}")
        export_course(library, cfg.data_dir, course)
    return outcome


def check_slides_choice(course: Course) -> None:
    """课件关卡：分析开始前，课程必须先选择是否提供课件。"""
    if course.slides == "unset":
        raise LibraryError(
            f"开始分析前，请先选择「{course.name}」是否提供课件：有课件就在课程页导入（导入后会自动匹配到各讲），"
            f"没有课件就在课程页声明这门课没有课件（命令行：`lec material add {course.name} 文件或压缩包 --kind slides`"
            f" 或 `lec course set {course.name} --no-slides`）"
        )


def _same_cache_key(previous: Any, current: dict[str, Any]) -> bool:
    if not isinstance(previous, dict) or previous.get("source") != current["source"]:
        return False
    return sorted(previous.get("hotwords") or []) == sorted(current["hotwords"])


def _fingerprint(path: Path) -> dict[str, Any] | None:
    """源文件的指纹（路径、大小、修改时间）；文件不存在时为 None。"""
    try:
        stat = path.stat()
    except OSError:
        return None
    return {"path": str(path), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _outcome_note(outcome: IntegrateOutcome, lecture_id: int) -> str:
    """后面的讲要不要重新分章会变，页面按各讲当前的状态现算，不写进这一讲的记录里。"""
    notes = []
    others = [lecture.seq for lecture in outcome.integrated if lecture.id != lecture_id]
    if others:
        notes.append("同时补做了第 " + "、".join(map(str, others)) + " 讲的整合")
    return "".join(f"；{note}" for note in notes)


def _gap_warning(segments: list[Segment], duration_ms: int | None) -> str:
    """找出转写里最长的空白（含开头和结尾），超过阈值时提醒可能漏转。"""
    if not segments:
        return ""
    edges = [0, *(t for s in segments for t in (s.start_ms, s.end_ms)), duration_ms or segments[-1].end_ms]
    gaps = [(edges[i + 1] - edges[i], edges[i]) for i in range(0, len(edges) - 1, 2)]
    longest, at = max(gaps)
    if longest < GAP_WARNING_MS:
        return ""
    return f"；注意：{format_ms(at)} 起有 {longest / 60000:.1f} 分钟没有转写内容"
