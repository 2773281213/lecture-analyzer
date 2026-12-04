"""低成本检验「提问」在合成或副本课程上的拆题、引用、风格与费用效果。

安全约束：
- 默认只做零费用预检（dry-run）；必须显式加 `--real` 才会调用真实模型；
- 默认只在 `--out` 下生成合成 2 讲课程记忆，不读取任何个人真实书库路径；
- 如显式指定 `--db`，会再完整复制到独立临时目录运行，绝不修改原数据库；
- 仅统计 token / 耗时 / 引用与结果指标，不读取、不打印也不保存任何密钥或 `.env` 内容。

示例：
  # 零费用预检（默认）
  uv run python experiments/qa_trial.py --pharm path/to/pharm.docx --virology path/to/virology.pdf

  # 显式授权后用真实模型低成本验收（内置费用熔断）
  uv run python experiments/qa_trial.py --real --config path/to/config.toml --db path/to/copy.db \\
      --pharm-course 1 --virology-course 4 --pharm path/to/pharm.docx --virology path/to/virology.pdf
"""

from __future__ import annotations

import argparse
import json
import shutil
import statistics
import tempfile
import time
from pathlib import Path
from typing import Any

from common import OUTPUT_ROOT, print_rows, write_json

from lecture_analyzer.asr.base import Segment
from lecture_analyzer.config import AppConfig, PathsConfig, load_config
from lecture_analyzer.conversations import QATurn
from lecture_analyzer.course import CourseSettings
from lecture_analyzer.knowledge import CourseMemory, ResolvedIntegration, ResolvedKP
from lecture_analyzer.library import Library
from lecture_analyzer.llm import LLMError
from lecture_analyzer.pipeline.qa import answer_question, preview_homework
from lecture_analyzer.pipeline.qa_export import render_qa_markdown
from lecture_analyzer.qa_attachments import StoredAttachment, save_attachment
from lecture_analyzer.schemas import KnowledgePointNote, LectureNotes

SINGLE_STYLE_QUESTION = "心绞痛产生的直接原因及急性发作期临床主要用药"


def _estimate_usd(in_tokens: int, out_tokens: int, cache_tokens: int, *,
                  db_cost: float | None, ref_in: float, ref_out: float) -> float:
    if db_cost is not None:
        return db_cost
    uncached = max(in_tokens - cache_tokens, 0)
    # 未填单价的档案按参考单价（例如 claude-opus $4/M in, $20/M out）估算熔断账单
    return (uncached * ref_in + cache_tokens * ref_in + out_tokens * ref_out) / 1_000_000


def _seed_synthetic_course(library: Library, work_dir: Path) -> tuple[int, int]:
    """在临时目录生成脱敏的 2 讲医药样本课程（默认零外部依赖）。"""
    dummy_media = work_dir / "sample.mp3"
    dummy_media.write_bytes(b"sample")
    course = library.add_course("合成药理与病毒学样例", CourseSettings(subject="药理学与医学微生物学"))
    library.update_course(course.id, slides="none", exam_plan="skipped")
    lec8 = library.add_lecture(course, 8, [dummy_media], title="抗心绞痛药与解热镇痛药")
    lec9 = library.add_lecture(course, 9, [dummy_media], title="钙通道阻滞药与骨代谢药")
    mem = CourseMemory(library)
    samples_by_lec = [
        (lec8, [
            (43, "心绞痛病因与急性发作期用药", "心肌需氧与供氧失衡导致心绞痛，急性发作期首选舌下含服硝酸甘油。"),
            (28, "解热镇痛抗炎药分类与阿司匹林", "通过抑制 COX 减少前列腺素合成，发挥解热、镇痛及抗炎抗风湿作用。"),
        ]),
        (lec9, [
            (45, "钙通道阻滞药与β受体阻断药", "硝苯地平等阻滞 L 型钙通道扩张冠脉，常用于变异型心绞痛。"),
        ]),
    ]
    for lec, rows in samples_by_lec:
        library.replace_segments(lec.id, [
            Segment(idx * 1000, idx * 1000 + 900, f"{name}：{body}")
            for idx, (_key, name, body) in enumerate(rows, start=1)
        ])
        notes = [
            KnowledgePointNote(name=name, summary_md=body, slide_pages=[], segment_ids=[idx], minutes=2.0)
            for idx, (_key, name, body) in enumerate(rows, start=1)
        ]
        library.save_notes(lec.id, LectureNotes(
            title=lec.title, outline=[name for _k, name, _b in rows], knowledge_points=notes,
            examples=[], homework=[], signals=[],
        ), "synthetic", "synthetic", pages=[])
        mem.apply(course, lec.id, ResolvedIntegration(
            kps=[
                ResolvedKP(note_index=idx, key=key, is_new=True, name=name, chapter="样例",
                           aliases=[], role="first", minutes=2.0)
                for idx, (key, name, _body) in enumerate(rows, start=1)
            ],
            signal_keys=[], references=[],
        ))
    return course.id, course.id


def _prepare_isolated_runtime(args: argparse.Namespace) -> tuple[AppConfig, Path, int, int]:
    """把运行时 data_dir 完全隔离到独立目录；如果指定了 --db 则只读复制后再运行。"""
    run_root = Path(tempfile.mkdtemp(prefix="lec_qa_trial_"))
    data_dir = run_root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    if args.config is not None:
        base_cfg = load_config(args.config)
        steps = dict(base_cfg.steps)
        if args.override_profile:
            steps["qa_retrieve"] = args.override_profile
            steps["qa"] = args.override_profile
        cfg = base_cfg.model_copy(update={"paths": PathsConfig(data_dir=data_dir), "steps": steps})
    else:
        cfg = AppConfig(root=run_root, paths=PathsConfig(data_dir=data_dir))
    if args.db is not None:
        src = Path(args.db)
        dst = data_dir / "lecture.db"
        shutil.copy2(src, dst)
        for suffix in ("-wal", "-shm"):
            side = Path(str(src) + suffix)
            if side.is_file():
                shutil.copy2(side, Path(str(dst) + suffix))
        pharm_cid = args.pharm_course or 1
        viro_cid = args.virology_course or 4
        return cfg, data_dir, pharm_cid, viro_cid
    with Library(data_dir / "lecture.db") as library:
        pharm_cid, viro_cid = _seed_synthetic_course(library, run_root)
    return cfg, data_dir, pharm_cid, viro_cid


def _save_attachment(data_dir: Path, course_id: int, path: Path) -> StoredAttachment:
    return save_attachment(data_dir, course_id, path.name, path.read_bytes())


def _summarize_multi(result: dict[str, Any]) -> dict[str, Any]:
    questions = result.get("questions") or []
    evidence = set(result.get("evidence") or {})
    basis_counts = {"course": 0, "inference": 0, "none": 0, "error": 0}
    degraded = 0
    invalid_cites = 0
    lengths: list[int] = []
    per_question: list[dict[str, Any]] = []
    for item in questions:
        basis = str(item.get("basis") or "none")
        basis_counts[basis] = basis_counts.get(basis, 0) + 1
        if item.get("degraded"):
            degraded += 1
        cites = list(item.get("evidence") or [])
        bad = [c for c in cites if c not in evidence]
        if bad:
            invalid_cites += 1
        lengths.append(len(str(item.get("answer_md") or "")))
        per_question.append({
            "index": item.get("index"),
            "label": item.get("label"),
            "question_type": item.get("question_type", ""),
            "basis": basis,
            "choice": item.get("choice", ""),
            "inferred_choice": item.get("inferred_choice", ""),
            "kps": [f"K{k['key']}:{k['name']}" for k in (item.get("kps") or [])],
            "evidence": cites,
            "degraded": bool(item.get("degraded")),
            "answer_chars": len(str(item.get("answer_md") or "")),
        })
    return {
        "question_count": len(questions),
        "basis_counts": basis_counts,
        "degraded": degraded,
        "invalid_cites": invalid_cites,
        "citation_ok": result.get("citation_ok", True),
        "median_answer_chars": int(statistics.median(lengths)) if lengths else 0,
        "per_question": per_question,
    }


def _collect_usage(library: Library, since_id: int, ref_in: float, ref_out: float) -> tuple[int, dict[str, Any]]:
    rows = library.conn.execute(
        "SELECT id, step, model, input_tokens, output_tokens, cache_read_tokens, cost_usd "
        "FROM llm_call WHERE id > ? ORDER BY id",
        (since_id,),
    ).fetchall()
    last_id = rows[-1]["id"] if rows else since_id
    in_tok = sum(int(r["input_tokens"] or 0) for r in rows)
    out_tok = sum(int(r["output_tokens"] or 0) for r in rows)
    cache_tok = sum(int(r["cache_read_tokens"] or 0) for r in rows)
    est = sum(
        _estimate_usd(
            int(r["input_tokens"] or 0),
            int(r["output_tokens"] or 0),
            int(r["cache_read_tokens"] or 0),
            db_cost=r["cost_usd"],
            ref_in=ref_in,
            ref_out=ref_out,
        )
        for r in rows
    )
    by_step: dict[str, int] = {}
    models: set[str] = set()
    for r in rows:
        by_step[r["step"]] = by_step.get(r["step"], 0) + 1
        if r["model"]:
            models.add(str(r["model"]))
    return last_id, {
        "calls": len(rows),
        "steps": by_step,
        "models": sorted(models),
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cache_read_tokens": cache_tok,
        "est_usd": round(est, 4),
    }


def _dry_run(args: argparse.Namespace, cfg: AppConfig, data_dir: Path, pharm_cid: int, viro_cid: int) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    if args.pharm is not None:
        att = _save_attachment(data_dir, pharm_cid, args.pharm)
        prev = preview_homework(cfg, [att])
        rows.append({"用例": "药理学整份", "题数": prev.get("selected_count"), "检索批": prev.get("retrieve_calls"),
                     "回答批": prev.get("answer_calls"), "预估费用": prev.get("cost_high_usd")})
    if args.virology is not None:
        att = _save_attachment(data_dir, viro_cid, args.virology)
        prev = preview_homework(cfg, [att], question_range=args.virology_range)
        rows.append({"用例": f"病毒学({args.virology_range})", "题数": prev.get("selected_count"),
                     "检索批": prev.get("retrieve_calls"), "回答批": prev.get("answer_calls"),
                     "预估费用": prev.get("cost_high_usd")})
    rows.append({"用例": "药理学单题×3风格", "题数": 3, "检索批": 3, "回答批": 3, "预估费用": None})
    print_rows("QA 低成本试跑预检（dry-run，未调用任何模型）", rows)
    out = {"mode": "dry-run", "rows": rows}
    write_json(args.out / "dry_run_preview.json", out)
    return out


def _budget_exceeded(tot: dict[str, Any], args: argparse.Namespace) -> str | None:
    if tot["input_tokens"] > args.max_input_tokens:
        return f"输入 token {tot['input_tokens']} 超过熔断上限 {args.max_input_tokens}"
    if tot["output_tokens"] > args.max_output_tokens:
        return f"输出 token {tot['output_tokens']} 超过熔断上限 {args.max_output_tokens}"
    if tot["est_usd"] > args.max_usd:
        return f"估算费用 ${tot['est_usd']:.4f} 超过熔断上限 ${args.max_usd:.2f}"
    return None


def _with_429_retry(fn: Any, *, max_retries: int = 2, wait_s: float = 20.0) -> Any:
    """遇到 429 限流时等待后最多重试 2 次；仍失败时向上抛出以停止后续用例。"""
    for attempt in range(max_retries + 1):
        try:
            return fn()
        except LLMError as exc:
            if "429" not in str(exc) or attempt >= max_retries:
                raise
            print(f"遇到 429 限流，等待 {wait_s:.0f}s 后第 {attempt + 1}/{max_retries} 次重试…")
            time.sleep(wait_s)


def _run_real(args: argparse.Namespace, cfg: AppConfig, data_dir: Path, pharm_cid: int, viro_cid: int) -> dict[str, Any]:
    results_meta: list[dict[str, Any]] = []
    totals = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "est_usd": 0.0}
    last_call_id = 0

    def record_case(case_id: str, title: str, course_name: str, result: dict[str, Any], elapsed: float,
                    library: Library, metrics: dict[str, Any]) -> None:
        nonlocal last_call_id
        last_call_id, usage = _collect_usage(library, last_call_id, args.ref_price_in, args.ref_price_out)
        totals["calls"] += usage["calls"]
        totals["input_tokens"] += usage["input_tokens"]
        totals["output_tokens"] += usage["output_tokens"]
        totals["cache_read_tokens"] += usage["cache_read_tokens"]
        totals["est_usd"] = round(totals["est_usd"] + usage["est_usd"], 4)

        write_json(args.out / f"{case_id}.json", result)
        md = render_qa_markdown(course_name, {**result, "created_at": time.strftime("%Y-%m-%dT%H:%M:%S")})
        (args.out / f"{case_id}.md").write_text(md, encoding="utf-8")
        entry = {"case": case_id, "title": title, "elapsed_s": round(elapsed, 2), **usage, "metrics": metrics}
        results_meta.append(entry)
        write_json(args.out / "summary.json", {"totals": totals, "cases": results_meta})
        print(
            f"[{case_id}] calls={usage['calls']} steps={usage['steps']} in={usage['input_tokens']} "
            f"out={usage['output_tokens']} cache={usage['cache_read_tokens']} est=${usage['est_usd']:.4f} "
            f"elapsed={elapsed:.1f}s | CUM in={totals['input_tokens']} out={totals['output_tokens']} est=${totals['est_usd']:.4f}"
        )

    pharm_turn1: dict[str, Any] | None = None
    wanted = set(args.cases.split(",")) if args.cases else {"case1", "case2", "case3", "case4"}

    with Library(data_dir / "lecture.db") as library:
        pharm_course = library.course_by_id(pharm_cid)
        viro_course = library.course_by_id(viro_cid)
        last_call_id = int(library.conn.execute("SELECT COALESCE(MAX(id), 0) FROM llm_call").fetchone()[0])

        # Case 1: 药理学整份 10 题（支持 --pharm-range 仅重跑个别受影响题）
        if "case1" in wanted and args.pharm is not None:
            if reason := _budget_exceeded(totals, args):
                print(f"熔断停止：{reason}")
            else:
                att = _save_attachment(data_dir, pharm_cid, args.pharm)
                t0 = time.perf_counter()
                pharm_turn1 = _with_429_retry(lambda: answer_question(
                    cfg, library, pharm_course, "请依据课程内容逐题作答附件中的作业",
                    attachments=[att], course_only=True, answer_style="default",
                    question_range=args.pharm_range, report=lambda _m: None,
                ))
                elapsed = time.perf_counter() - t0
                case_name = "case1_pharm_hw_patch" if args.pharm_range else "case1_pharm_hw"
                record_case(case_name, "药理学作业(仅课程)", pharm_course.name, pharm_turn1,
                            elapsed, library, _summarize_multi(pharm_turn1))

        # Case 2: 药理学第 9 题页内重答（提示第 8、9 讲，详细讲解）
        if "case2" in wanted:
            if pharm_turn1 is None and (args.out / "case1_pharm_hw.json").is_file():
                pharm_turn1 = json.loads((args.out / "case1_pharm_hw.json").read_text(encoding="utf-8"))
        if "case2" in wanted and pharm_turn1 is not None:
            if reason := _budget_exceeded(totals, args):
                print(f"熔断停止：{reason}")
            else:
                hist = [QATurn(id=1, course_id=pharm_cid, lecture_id=None, thread=1,
                               question=pharm_turn1["question"], result=pharm_turn1,
                               models=list(pharm_turn1["models"].values()), created_at="2026-12-02T00:00:00")]
                t0 = time.perf_counter()
                r2 = _with_429_retry(lambda: answer_question(
                    cfg, library, pharm_course,
                    "第 9 题，答案可能在第 8、9 讲，请再仔细查找课程笔记和课件后重新作答",
                    history=hist, course_only=True, answer_style="detailed", reask_indices=[9],
                    report=lambda _m: None,
                ))
                elapsed = time.perf_counter() - t0
                record_case("case2_pharm_reask9", "药理学第9题重答(8/9讲+详细)", pharm_course.name, r2,
                            elapsed, library, _summarize_multi(r2))

        # Case 3: 病毒学 20 题
        if "case3" in wanted and args.virology is not None:
            if reason := _budget_exceeded(totals, args):
                print(f"熔断停止：{reason}")
            else:
                att_v = _save_attachment(data_dir, viro_cid, args.virology)
                t0 = time.perf_counter()
                r3 = _with_429_retry(lambda: answer_question(
                    cfg, library, viro_course, "请逐题回答指定范围的题目",
                    attachments=[att_v], question_range=args.virology_range, report=lambda _m: None,
                ))
                elapsed = time.perf_counter() - t0
                record_case("case3_virology_20", f"病毒学({args.virology_range})", viro_course.name, r3,
                            elapsed, library, _summarize_multi(r3))

        # Case 4: 药理学单题 × 3 种风格
        if "case4" in wanted:
            for style in ("default", "concise", "detailed"):
                if reason := _budget_exceeded(totals, args):
                    print(f"熔断停止：{reason}")
                    break
                t0 = time.perf_counter()
                r4 = _with_429_retry(lambda s=style: answer_question(
                    cfg, library, pharm_course, SINGLE_STYLE_QUESTION,
                    answer_style=s, report=lambda _m: None,
                ))
                elapsed = time.perf_counter() - t0
                ev_keys = sorted(r4.get("evidence") or {})
                metrics = {
                    "found": r4.get("found"),
                    "answer_chars": len(r4.get("answer_md") or ""),
                    "supplement_chars": len(r4.get("supplement_md") or ""),
                    "citation_ok": r4.get("citation_ok", True),
                    "evidence_count": len(ev_keys),
                    "evidence": ev_keys,
                    "answer_style": r4.get("answer_style", "default"),
                }
                record_case(f"case4_single_{style}", f"单题({style})", pharm_course.name, r4,
                            elapsed, library, metrics)

    summary = {"totals": totals, "cases": results_meta}
    write_json(args.out / "summary.json", summary)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="问答低成本质量试跑（默认零费用 dry-run）")
    parser.add_argument("--real", action="store_true", help="显式授权调用真实模型（不加则只做零费用预检）")
    parser.add_argument("--config", type=Path, help="只读加载的模型配置文件")
    parser.add_argument("--db", type=Path, help="要复制使用的课程数据库路径（不修改原文件）")
    parser.add_argument("--pharm-course", type=int, default=0, help="药理学课程 ID")
    parser.add_argument("--virology-course", type=int, default=0, help="病毒学课程 ID")
    parser.add_argument("--pharm", type=Path, help="药理学作业附件路径")
    parser.add_argument("--pharm-range", default="", help="药理学仅回答指定题号（如补跑 8）")
    parser.add_argument("--virology", type=Path, help="病毒学作业附件路径")
    parser.add_argument("--virology-range", default="1-10, 27-36", help="病毒学抽取题号范围")
    parser.add_argument("--override-profile", default="", help="可选：在内存里把 qa 与 qa_retrieve 覆盖为指定档案")
    parser.add_argument("--cases", default="", help="只跑指定用例，逗号分隔：case1,case2,case3,case4")
    parser.add_argument("--out", type=Path, default=OUTPUT_ROOT / "qa_trial", help="结果输出目录")
    parser.add_argument("--max-input-tokens", type=int, default=400_000, help="输入 token 熔断阈值")
    parser.add_argument("--max-output-tokens", type=int, default=60_000, help="输出 token 熔断阈值")
    parser.add_argument("--max-usd", type=float, default=2.50, help="估算总费用熔断阈值（美元）")
    parser.add_argument("--ref-price-in", type=float, default=4.0, help="未填单价时的输入参考价（美元/百万）")
    parser.add_argument("--ref-price-out", type=float, default=20.0, help="未填单价时的输出参考价（美元/百万）")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    cfg, data_dir, pharm_cid, viro_cid = _prepare_isolated_runtime(args)
    if args.real:
        try:
            _run_real(args, cfg, data_dir, pharm_cid, viro_cid)
        except LLMError as exc:
            print(f"模型调用异常：{exc}")
            raise
    else:
        _dry_run(args, cfg, data_dir, pharm_cid, viro_cid)


if __name__ == "__main__":
    main()
