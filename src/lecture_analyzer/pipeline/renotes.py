"""按新方案重新整理全部讲笔记的费用与耗时粗略预估（仅供参考）。

复用项目已有的估算与计价逻辑：转写、课件和系统提示词的字数 × 各档案的 tokens_per_char 得到输入 token，
输出 token 按 M0 / M3 实测的比例估算，再用 llm/base.py 的 ModelProfile.estimate_cost 按档案单价折算成美元。
只给用户一个量级，不是精确账单：实际用量受窗口切分、模型精简输入、拒答重试等影响。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from ..config import AppConfig
from ..exam_plans import ExamPlanStore, plan_block
from ..library import Course, Library
from ..llm import Usage
from ..materials import MaterialStore
from .extract import NO_SLIDES, build_system_prompt, part_starts, render_slides, render_transcript

EXTRACT_OUTPUT_RATIO = 0.2  # M0 / M3 实测：整理笔记的输出约为输入的五分之一（90 分钟约 50K / 10K）
INTEGRATE_INPUT_RATIO = 0.5  # 整合课程记忆的输入约为整理笔记输入的一半（M2 / M3 实测 25K / 2.5K）
INTEGRATE_OUTPUT_RATIO = 0.1
SECONDS_PER_LECTURE = 110  # 整理笔记约 75 秒 + 整合约 35 秒（M3 实测 16 讲合计约 30 分钟）


@dataclass(frozen=True)
class RenotesEstimate:
    lectures: int
    input_tokens: int
    output_tokens: int
    cost_usd: float | None  # 有档案没填单价时为 None（不硬凑一个数）
    minutes: int

    def describe(self) -> str:
        parts = [f"约 {self.lectures} 讲"]
        if self.cost_usd is not None:
            parts.append(f"费用约 ${self.cost_usd:.2f}")
        else:
            parts.append("费用暂时无法估算（有模型档案没有填写单价）")
        parts.append(f"耗时约 {self.minutes} 分钟")
        return "、".join(parts) + "（仅供参考）"


def estimate_renotes(cfg: AppConfig, library: Library, course: Course) -> RenotesEstimate:
    """按这门课已有笔记的各讲转写长度，估算按新方案重新整理全部笔记（整理笔记 + 整合课程记忆）的开销。"""
    noted = library.noted_lecture_ids(course.id)
    lectures = [lecture for lecture in library.lectures(course) if lecture.id in noted]
    extract = cfg.profile_for_step("extract")
    integrate = cfg.profile_for_step("integrate")
    store_plans = ExamPlanStore(library)
    plan = store_plans.active(course)
    if plan is None and course.exam_plan == "draft":  # 待确认的方案马上会被采用，预估按它算更接近实际
        stored = store_plans.get(course)
        plan = stored.plan if stored is not None else None
    system = build_system_prompt(course.settings, course.instructions, plan_block(plan, "extract"))
    store = MaterialStore(library)
    extract_in = extract_out = integrate_in = integrate_out = 0
    for lecture in lectures:
        segments = library.segments(lecture.id)
        if not segments:
            continue
        refs = library.note_pages(lecture.id)
        found = store.page_digests(refs)
        refs = [ref for ref in refs if ref in found]
        digests = [found[ref] for ref in refs]
        slides = render_slides(digests, store.page_labels(refs)) if digests else NO_SLIDES
        chars = len(system) + len(slides) + len(
            render_transcript(segments, part_starts(segments, lecture.part_offsets()))
        )
        step_in = math.ceil(chars * extract.tokens_per_char)
        extract_in += step_in
        extract_out += math.ceil(step_in * EXTRACT_OUTPUT_RATIO)
        merged_in = math.ceil(chars * integrate.tokens_per_char * INTEGRATE_INPUT_RATIO)
        integrate_in += merged_in
        integrate_out += math.ceil(merged_in * INTEGRATE_OUTPUT_RATIO)
    costs = (
        extract.estimate_cost(Usage(extract_in, extract_out)),
        integrate.estimate_cost(Usage(integrate_in, integrate_out)),
    )
    cost = None if any(value is None for value in costs) else round(sum(value for value in costs if value), 2)
    minutes = max(1, round(len(lectures) * SECONDS_PER_LECTURE / 60))
    return RenotesEstimate(len(lectures), extract_in + integrate_in, extract_out + integrate_out, cost, minutes)
