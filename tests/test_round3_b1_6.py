"""第三轮第 1 批 B1-6 回归测试：状态机级联重置、L2 一致性、信号显式不归类、移讲清理、目录碰撞与解压安全。"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from lecture_analyzer import archive
from lecture_analyzer.archive import ArchiveError
from lecture_analyzer.asr.base import Segment
from lecture_analyzer.conversations import QAStore
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.exam_plans import ExamPlanStore
from lecture_analyzer.knowledge import CourseMemory
from lecture_analyzer.library import Library, LibraryError, PageRef
from lecture_analyzer.llm import LLMError
from lecture_analyzer.materials import MaterialStore
from lecture_analyzer.pipeline import run as run_module
from lecture_analyzer.pipeline.exam_plan import AwaitingExamPlan
from lecture_analyzer.pipeline.integrate import IntegrateContext, integrate_through, plan_rebuild, resolve
from lecture_analyzer.pipeline.organize import move_lecture
from lecture_analyzer.pipeline.run import LectureRunner, RunOptions
from lecture_analyzer.pipeline.validate import validate_signals
from lecture_analyzer.schemas import IntegrationResult, LectureNotes, PageDigest

from .conftest import LECTURE_NOTES, RoutingProvider, make_profile, make_wav


def _db(env) -> Path:
    return env.cfg.data_dir / "lecture.db"


def _extract_calls(env) -> int:
    return sum(
        1 for p in env.provider_calls if p.calls and p.calls[0]["schema"].__name__ == "LectureNotes"
    )


# ---------- D-2：状态机级联重置 ----------


def test_d2_add_part_then_awaiting_exam_plan_still_reruns_extract(m1_env, monkeypatch):
    """追加节后在 extract 前遇到 AwaitingExamPlan，确认后无 force 续跑仍必须重跑 extract。"""
    with Library(_db(m1_env)) as library:
        LectureRunner(m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id)).run()
    assert _extract_calls(m1_env) == 1

    with Library(_db(m1_env)) as library:
        library.add_part(m1_env.lecture_id, make_wav(m1_env.tmp_path / "药理学3-2.wav", 2))

    # 模拟在 extract 之前停在考试方案关卡（或任务在此暂停）
    orig_ensure = run_module.ensure_exam_plan
    gate = {"block": True}

    def gated_ensure(cfg, library, course, report=print):
        if gate["block"]:
            raise AwaitingExamPlan("等待确认")
        return orig_ensure(cfg, library, course, report)

    monkeypatch.setattr(run_module, "ensure_exam_plan", gated_ensure)

    with Library(_db(m1_env)) as library:
        with pytest.raises(AwaitingExamPlan):
            LectureRunner(m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id)).run()
        paused = library.lecture_by_id(m1_env.lecture_id)
        assert paused.step_state("transcribe") == "done"
        assert paused.step_state("extract") == ""

    # 放行关卡后，以新的 LectureRunner（force 为空）续跑
    gate["block"] = False
    with Library(_db(m1_env)) as library:
        LectureRunner(m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id), RunOptions()).run()
    assert _extract_calls(m1_env) == 2


def test_d2_move_lecture_resets_downstream_and_resume_reruns_extract(m1_env, monkeypatch):
    """移讲需要重跑 transcribe 时，extract/validate 也应一并重置；关卡恢复后不能用旧课笔记。"""
    with Library(_db(m1_env)) as library:
        LectureRunner(m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id)).run()
    assert _extract_calls(m1_env) == 1

    with Library(_db(m1_env)) as library:
        target = library.add_course("英文药理", CourseSettings(subject="药理学", teaching="en"))
        target = library.update_course(target.id, slides="none", exam_plan="skipped")
        result = move_lecture(library, m1_env.cfg.data_dir, library.lecture_by_id(m1_env.lecture_id), target)
        assert result.rerun_from == "transcribe"
        moved = library.lecture_by_id(m1_env.lecture_id)
        assert moved.step_state("transcribe") == ""
        assert moved.step_state("extract") == ""
        assert moved.step_state("validate") == ""
        assert moved.step_state("integrate") == ""
        assert moved.step_state("book") == ""

    orig_ensure = run_module.ensure_exam_plan
    gate = {"block": True}

    def gated_ensure(cfg, library, course, report=print):
        if gate["block"]:
            raise AwaitingExamPlan("等待确认")
        return orig_ensure(cfg, library, course, report)

    monkeypatch.setattr(run_module, "ensure_exam_plan", gated_ensure)

    with Library(_db(m1_env)) as library:
        with pytest.raises(AwaitingExamPlan):
            LectureRunner(m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id)).run()

    gate["block"] = False
    with Library(_db(m1_env)) as library:
        LectureRunner(m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id), RunOptions()).run()
    assert _extract_calls(m1_env) == 2


# ---------- D-3：integrate_through 中途失败不能留下已清空却仍标 done 的后续讲 ----------


def _make_notes(name: str, signal_kp: str | None = None) -> LectureNotes:
    signals = (
        [{"type": "emphasis", "knowledge_point": signal_kp, "strength": 2, "quote": "原话",
          "segment_ids": [1], "slide_pages": []}]
        if signal_kp is not None
        else []
    )
    return LectureNotes(
        title=name, outline=[name], examples=[], homework=[],
        knowledge_points=[{"name": name, "summary_md": f"{name}要点", "slide_pages": [], "segment_ids": [1], "minutes": 5}],
        signals=signals,
    )


def _int_json(name: str) -> str:
    return json.dumps({
        "knowledge_points": [{"note_kp": 1, "target": "new", "name": name, "chapter": "第一章", "role": "first", "aliases": []}],
        "signals": [],
        "references": [],
    }, ensure_ascii=False)


def test_d3_integrate_through_failure_marks_later_lectures_stale(tmp_path: Path):
    with Library(tmp_path / "lecture.db") as library:
        course = library.add_course("病毒学", CourseSettings(subject="病毒学"))
        ids = {}
        for seq in (1, 2, 3):
            lec = library.add_lecture(course, seq, [tmp_path / f"{seq}.wav"])
            segs = [Segment(0, 1000, "原话")]
            notes = _make_notes(f"概念{seq}")
            library.replace_segments(lec.id, segs)
            library.save_notes(lec.id, notes, "fake", "fake-model")
            library.replace_signals(lec.id, validate_signals(notes.signals, segs))
            library.set_step(lec.id, "validate", "done")
            ids[seq] = lec.id

        ok_provider = RoutingProvider({"IntegrationResult": [_int_json(f"概念{s}") for s in (1, 2, 3)]}, make_profile())
        integrate_through(IntegrateContext(library, CourseMemory(library), ok_provider), course, library.lecture_by_id(ids[3]))
        assert all(library.lecture_by_id(i).step_state("integrate") == "done" for i in ids.values())

        class FailingProvider:
            profile = make_profile()

            def generate_structured(self, *args, **kwargs):
                raise LLMError("模拟中转站超时")

        with pytest.raises(LLMError, match="模拟中转站超时"):
            integrate_through(
                IntegrateContext(library, CourseMemory(library), FailingProvider()),
                course,
                library.lecture_by_id(ids[2]),
            )

        assert library.lecture_by_id(ids[1]).step_state("integrate") == "done"
        assert library.lecture_by_id(ids[2]).step_state("integrate") == "failed"
        assert library.lecture_by_id(ids[3]).step_state("integrate") == "stale"
        assert [lec.seq for lec in plan_rebuild(library, CourseMemory(library), course, None)] == [2, 3]


# ---------- D-6(③)：_resolve_signals 尊重模型显式输出的 note_kp=0 ----------


def test_d6_3_resolve_signals_respects_explicit_zero():
    notes = _make_notes("病毒命名", signal_kp="病毒")  # "病毒" 是 "病毒命名" 子串，partial_ratio=100
    output = IntegrationResult.model_validate_json(json.dumps({
        "knowledge_points": [
            {"note_kp": 1, "target": "new", "name": "病毒命名", "chapter": "总论", "role": "first", "aliases": []}
        ],
        "signals": [{"signal": 1, "note_kp": 0}],
        "references": [],
    }, ensure_ascii=False))
    resolved, stats = resolve(output, notes, seq=1, segment_count=2, tree=[])
    assert resolved.signal_keys == [None]
    assert stats.unmatched_signals == 1


# ---------- D-10(移讲)：清理 exam_plan.source_lecture_id、qa.lecture_id 与 lecture_note.pages ----------


def test_d10_move_lecture_cleans_cross_course_references(m1_env):
    with Library(_db(m1_env)) as library:
        source = library.update_course(m1_env.course_id, slides="provided")
        mat_store = MaterialStore(library)
        mat = mat_store.add(source, "slides", "药理课件", "s.pdf")
        mat_store.set_file(mat.id, "materials/s.pdf", 2)
        mat_store.save_pages(mat.id, [PageDigest(page_no=1, title="t", content_md="c", terms=[])])
        mat_store.set_lecture_pages(m1_env.lecture_id, [PageRef(mat.id, 1)], "auto")

        notes = LectureNotes.model_validate(LECTURE_NOTES)
        library.save_notes(m1_env.lecture_id, notes, "fake", "fake-model", pages=[PageRef(mat.id, 1)])
        ExamPlanStore(library).save_inputs(source, m1_env.lecture_id, "期末闭卷")
        QAStore(library).add(source, m1_env.lecture_id, 1, "这一讲考什么", {"answer_md": "略"}, ["fake"])

        target = library.add_course("病毒学", CourseSettings(subject="药理学"))
        target = library.update_course(target.id, slides="none", exam_plan="skipped")

        move_lecture(library, m1_env.cfg.data_dir, library.lecture_by_id(m1_env.lecture_id), target)

        assert ExamPlanStore(library).get(source).source_lecture_id is None
        assert QAStore(library).thread(source, 1)[0].lecture_id is None
        assert library.note_pages(m1_env.lecture_id) == []


# ---------- D-5：课程导出目录 safe_name 碰撞拦截 ----------


def test_d5_add_course_blocks_safe_name_collision(tmp_path: Path):
    with Library(tmp_path / "lecture.db") as library:
        library.add_course("AI/ML", CourseSettings())
        with pytest.raises(LibraryError, match="冲突"):
            library.add_course("AI_ML", CourseSettings())
        library.add_course("Biology", CourseSettings())
        with pytest.raises(LibraryError, match="冲突"):
            library.add_course("biology", CourseSettings())


# ---------- D-4：7-Zip 预检、参数注入防护与嵌套压缩包共享预算 ----------


def test_d4_7z_precheck_blocks_bomb_before_extraction(tmp_path: Path, monkeypatch):
    invoked: list[list[str]] = []
    slt_output = (
        "Path = bomb.7z\nType = 7z\n----------\n\n"
        "Path = huge.bin\nFolder = -\nSize = 5368709120\nPacked Size = 1024\nEncrypted = -\n\n"
    ).encode("utf-8")

    def fake_run(args, **kwargs):
        invoked.append(list(args))
        if len(args) > 1 and args[1] == "l":
            return SimpleNamespace(returncode=0, stdout=slt_output, stderr=b"")
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(archive, "find_tool", lambda suffix: ["7z", "x", "-y", "-bd", "-p"])
    monkeypatch.setattr(archive.subprocess, "run", fake_run)
    bomb = tmp_path / "bomb.7z"
    bomb.write_bytes(b"7z")

    with pytest.raises(ArchiveError, match="太大"):
        archive.extract_with_tool(bomb, tmp_path / "out")

    assert len(invoked) == 1 and invoked[0][1] == "l"


def test_d4_extract_with_tool_guards_dash_and_at_filenames(tmp_path: Path, monkeypatch):
    invoked: list[list[str]] = []
    slt_ok = b"----------\n\nPath = ok.pdf\nFolder = -\nSize = 10\nEncrypted = -\n\n"

    def fake_run(args, **kwargs):
        invoked.append(list(args))
        return SimpleNamespace(returncode=0, stdout=slt_ok if "l" in args else b"", stderr=b"")

    monkeypatch.setattr(archive, "find_tool", lambda suffix: ["7z", "x", "-y", "-bd", "-p"])
    monkeypatch.setattr(archive.subprocess, "run", fake_run)

    for bad_name in ("-x.7z", "@list.7z"):
        invoked.clear()
        src = tmp_path / bad_name
        src.write_bytes(b"7z")
        archive.extract_with_tool(src, tmp_path / f"out-{bad_name}")
        assert len(invoked) == 2
        for cmd in invoked:
            assert "-p" in cmd
            assert "--" in cmd
            idx = cmd.index("--")
            archive_arg = cmd[idx + 1]
            assert Path(archive_arg).is_absolute()
            assert not archive_arg.startswith(("-", "@"))


def test_d4_nested_archives_share_total_budget(tmp_path: Path, monkeypatch):
    inner1 = tmp_path / "inner1.zip"
    inner2 = tmp_path / "inner2.zip"
    for p in (inner1, inner2):
        with zipfile.ZipFile(p, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("a.txt", b"x" * 600)
    outer = tmp_path / "outer.zip"
    with zipfile.ZipFile(outer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(inner1, "inner1.zip")
        zf.write(inner2, "inner2.zip")

    # outer 解出两个压缩后的 inner.zip 共约 250B，每个 inner.zip 解出 600B，单独都在 1000B 内，
    # 但跨层累计 > 1000B，应被跨层共享预算拦截
    monkeypatch.setattr(archive, "MAX_TOTAL_BYTES", 1000)
    with pytest.raises(ArchiveError, match="太大"):
        archive.expand([outer], tmp_path / "staging")


# ---------- B1-6 级联重置副作用核实与防丢 L2 回归测试 ----------


def test_b1_6_cascade_reset_keeps_pages_readable_and_process_all_reruns(m1_env):
    """追加节清空下游步骤后，旧笔记/课程页/总复习/考前打分/问答仍正常显示；处理全部讲会自动选中并重跑。"""
    from fastapi.testclient import TestClient

    from lecture_analyzer.config import ScoringConfig
    from lecture_analyzer.pipeline.run import process_lectures
    from lecture_analyzer.pipeline.scoring import score_course
    from lecture_analyzer.web import create_app

    with Library(_db(m1_env)) as library:
        LectureRunner(m1_env.cfg, library, library.lecture_by_id(m1_env.lecture_id)).run()
        library.add_part(m1_env.lecture_id, make_wav(m1_env.tmp_path / "part2.wav", 2))
        reset = library.lecture_by_id(m1_env.lecture_id)
        assert reset.step_state("extract") == ""
        assert reset.step_state("validate") == ""
        assert reset.step_state("integrate") == ""
        assert library.notes(m1_env.lecture_id) is not None
        assert len(score_course(library, library.course_by_id(m1_env.course_id), ScoringConfig()).ranked) > 0

    with TestClient(create_app(m1_env.cfg), base_url="http://127.0.0.1") as client:
        lec_resp = client.get(f"/lectures/{m1_env.lecture_id}")
        assert lec_resp.status_code == 200 and "量效关系" in lec_resp.text
        course_resp = client.get(f"/courses/{m1_env.course_id}")
        assert course_resp.status_code == 200 and 'data-state="todo"' in course_resp.text and "旧笔记照常能看" in course_resp.text
        assert client.get(f"/courses/{m1_env.course_id}/review").status_code == 200
        assert client.get(f"/courses/{m1_env.course_id}/qa").status_code == 200

    # 追加节后，处理全部讲（lectures=None, force 空）仍会自动选中并重跑该讲
    before = _extract_calls(m1_env)
    with Library(_db(m1_env)) as library:
        course = library.course_by_id(m1_env.course_id)
        processed = process_lectures(m1_env.cfg, library, course, None, RunOptions(), report=lambda _: None)
        assert processed == 1
        assert library.lecture_by_id(m1_env.lecture_id).step_state("book") == "done"
    assert _extract_calls(m1_env) == before + 1


def test_b1_6_add_part_preserves_l2_when_later_lecture_integrates_and_recovers(tmp_path: Path):
    """第 1 讲追加节清空 validate/integrate 后，处理第 3 讲不应丢掉第 1 讲的 L2；第 1 讲重跑后可正常更新恢复。"""
    from lecture_analyzer.pipeline.integrate import rebuild

    with Library(tmp_path / "lecture.db") as library:
        course = library.add_course("药理L2", CourseSettings(subject="药理学"))
        ids = {}
        for seq in (1, 2, 3):
            lec = library.add_lecture(course, seq, [tmp_path / f"{seq}.wav"])
            segs = [Segment(0, 1000, "原话")]
            notes = _make_notes(f"概念{seq}")
            library.replace_segments(lec.id, segs)
            library.save_notes(lec.id, notes, "fake", "fake-model")
            library.replace_signals(lec.id, validate_signals(notes.signals, segs))
            library.set_step(lec.id, "extract", "done")
            library.set_step(lec.id, "validate", "done")
            ids[seq] = lec.id

        # 先把第 1、2 讲整合入 L2
        p12 = RoutingProvider({"IntegrationResult": [_int_json("概念1"), _int_json("概念2")]}, make_profile())
        integrate_through(IntegrateContext(library, CourseMemory(library), p12), course, library.lecture_by_id(ids[2]))
        assert [kp.name for kp in CourseMemory(library).tree(course)] == ["概念1", "概念2"]

        # 给第 1 讲追加节：级联清空 extract/validate/integrate
        library.add_part(ids[1], tmp_path / "1-2.wav")
        assert library.lecture_by_id(ids[1]).step_state("validate") == ""
        assert library.lecture_by_id(ids[1]).step_state("integrate") == ""

        # 在第 1 讲重跑前，第 3 讲触发课程记忆整合：第 1 讲旧 L2 应通过重放完整保留，且不应重复调模型整合第 1 讲
        p3 = RoutingProvider({"IntegrationResult": [_int_json("概念3")]}, make_profile())
        outcome = integrate_through(
            IntegrateContext(library, CourseMemory(library), p3), course, library.lecture_by_id(ids[3])
        )
        assert outcome.replayed == 2
        assert [lec.seq for lec in outcome.integrated] == [3]
        assert [kp.name for kp in CourseMemory(library).tree(course)] == ["概念1", "概念2", "概念3"]
        # 第 1 讲步骤仍待重跑，没有被误标为 done
        assert library.lecture_by_id(ids[1]).step_state("validate") == ""

        # 随后第 1 讲重跑完成（更新笔记和校验）并整合，接着重建课程记忆，L2 更新为新版且全部恢复 done
        new_notes = _make_notes("概念1新版")
        library.save_notes(ids[1], new_notes, "fake", "fake-model")
        library.set_step(ids[1], "extract", "done")
        library.replace_signals(ids[1], validate_signals(new_notes.signals, [Segment(0, 1000, "原话")]))
        library.set_step(ids[1], "validate", "done")
        p_rerun = RoutingProvider({"IntegrationResult": [_int_json("概念1新版")]}, make_profile())
        integrate_through(IntegrateContext(library, CourseMemory(library), p_rerun), course, library.lecture_by_id(ids[1]))
        assert library.lecture_by_id(ids[2]).step_state("integrate") == "stale"
        assert library.lecture_by_id(ids[3]).step_state("integrate") == "stale"

        p_rebuild = RoutingProvider({"IntegrationResult": [_int_json("概念2"), _int_json("概念3")]}, make_profile())
        rebuild(IntegrateContext(library, CourseMemory(library), p_rebuild), course)
        assert [kp.name for kp in CourseMemory(library).tree(course)] == ["概念1新版", "概念2", "概念3"]
        assert all(library.lecture_by_id(i).step_state("integrate") == "done" for i in ids.values())
