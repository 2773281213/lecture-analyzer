"""考试方案：这门课怎么考（考核方式、成绩构成、题型分值、答题要求、考试范围）。

- 先于知识点分析：由用户提供的考试说明、考试通知 / 复习提纲资料和来源讲（默认第 1 讲）的转写分析得出
  （pipeline/exam_plan.py），用户在课程页核对、修改并确认后，整理笔记、总复习、打分、考前报告和问答都以它为依据；
- 每一条都带出处：用户说明、资料条目，或课堂原话（与转写核对过，核对不上的标出来让用户判断）；
- 题型的合计分值和占比由代码计算，不让模型算；题型尽量归到资料题型（ITEM_TYPES）的写法，方便和真题对照；
- 只有已确认的方案进入后续各步骤的提示词；没有方案或已跳过时，提示词与没有这个功能时完全一样。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from .library import Course, Lecture, Library, LibraryError

PlanSource = Literal["user", "material", "lecture"]
SOURCE_LABELS = {"user": "考试说明", "material": "资料", "lecture": "课堂"}
SCOPE_LABELS = {"include": "要考", "exclude": "不考", "focus": "重点"}

# 题型：与资料题型（pipeline/materials.py 的 ITEM_TYPES）里的题型部分一致（测试保证），
# 这里单独列出是为了不让书库层依赖流水线模块
QUESTION_TYPES = {
    "choice": "选择题", "fill": "填空题", "judge": "判断题", "term": "名词解释", "short": "简答题",
    "calculation": "计算题", "essay": "论述题", "case": "病例分析", "other": "其他",
}
# 常见写法 → 题型（按顺序匹配，先匹配更具体的）
_TYPE_PATTERNS: list[tuple[str, str]] = [
    ("case", r"病例|案例|病案|临床分析|情景"),
    ("term", r"名词解释|名解|概念解释|术语解释"),
    ("essay", r"论述|分析论述|综述"),
    ("short", r"简答|问答|简述"),
    ("calculation", r"计算"),
    ("fill", r"填空"),
    ("judge", r"判断|是非|正误"),
    ("choice", r"选择|单选|多选|[A-EＡ-Ｅ]\s*[1-4１-４]?\s*型题|配伍|最佳答案"),
]
MAX_TYPES = 12
MAX_ITEMS = 30  # 答题要求、考试范围、成绩构成各自最多几条
MAX_TEXT = 300


def normalize_type(name: str) -> str:
    """题型名称 → 题型代码（choice、term……）；认不出时为 other。"""
    text = name.strip()
    for key, label in QUESTION_TYPES.items():
        if text == label or text == key:
            return key
    for key, pattern in _TYPE_PATTERNS:
        if re.search(pattern, text, re.I):
            return key
    return "other"


class PlanEvidence(BaseModel):
    """一条内容的出处。lecture：课堂原话（已与转写核对，verified 为核对结果）；user / material：说明或资料原文。"""

    source: PlanSource = "user"
    quote: str = ""
    lecture_id: int | None = None
    seq: int | None = None  # 讲次
    segment_ids: list[int] = Field(default_factory=list)
    t: int | None = None  # 原话开始的时间（毫秒），用于跳到录音
    verified: bool = True


class PlanComponent(BaseModel):
    name: str
    percent: float = 0
    evidence: PlanEvidence = Field(default_factory=PlanEvidence)


class PlanQuestionType(BaseModel):
    name: str  # 显示的名称（按来源原文，例如「A1 型题」）
    key: str = "other"  # 题型代码，见 QUESTION_TYPES
    count: int = 0
    points_each: float = 0
    total_points: float = 0  # 这种题型合计分值：有题数和每题分值时由代码算出
    share: float = 0  # 占全部题型分值的比例（0–1），由代码算出
    note: str = ""
    evidence: PlanEvidence = Field(default_factory=PlanEvidence)


class PlanRule(BaseModel):
    text: str
    question_type: str = ""  # 适用的题型名称；空表示所有题型
    evidence: PlanEvidence = Field(default_factory=PlanEvidence)


class PlanScope(BaseModel):
    kind: Literal["include", "exclude", "focus"] = "include"
    text: str
    evidence: PlanEvidence = Field(default_factory=PlanEvidence)


def canonical_percent(value: float) -> float:
    """百分比统一成最多两位小数的浮点值（百分之一百分点为单位，四舍五入）。

    表单、模型入口、持久化、指纹和求解都用这一个口径，避免 49.999/50.001 这类值只在指纹里被舍入、
    求解却用原始浮点数而绕过确认或产生预算漂移。
    """
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("百分比必须是有限数字")
    if number < 0 or number > 100:
        raise ValueError("百分比要在 0 到 100 之间")
    rounded = Decimal(str(number)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return float(rounded)


def percent_units(value: float) -> int:
    """百分比换成整数「百分之一百分点」（50.0% → 5000），供精确求和与取整比较。"""
    return int((Decimal(str(canonical_percent(value))) * 100).to_integral_value())


def has_allocation_rules(plan: ExamPlan | None) -> bool:
    """方案是否实际带有三项分配规则中的任意一项（只影响规则暂停提示是否出现的判断）。"""
    return bool(plan is not None and (
        bool(plan.chapter_weights) or plan.single_type_per_kp or plan.min_per_chapter >= 1))


class PlanChapterWeight(BaseModel):
    """章节分值分布的一个分组：如「前六章 50%」「其余章节 50%」。"""

    label: str = ""  # 展示名/原话，如「前六章」「其余章节」
    chapter_range: str = ""  # "1-6" | "3" | "7-" | "rest" | ""（预选提示，不是绑定）
    chapters: list[str] = Field(default_factory=list)  # 已绑定的课程记忆章名；空 = 未绑定
    percent: float = 0.0  # 0–100，统一两位小数
    percent_error: str = ""  # 模型给出的原始无效占比（非空时阻止自动补余数并提示填写）
    evidence: PlanEvidence = Field(default_factory=PlanEvidence)

    @field_validator("percent")
    @classmethod
    def _canonical_percent(cls, value: float) -> float:
        return canonical_percent(value)


class ExamPlan(BaseModel):
    exam_form: str = ""
    duration_minutes: int = 0
    total_points: float = 0  # 来源里说的试卷总分（可能为 0：没说）
    components: list[PlanComponent] = Field(default_factory=list)
    question_types: list[PlanQuestionType] = Field(default_factory=list)
    answer_rules: list[PlanRule] = Field(default_factory=list)
    scope: list[PlanScope] = Field(default_factory=list)
    not_mentioned: list[str] = Field(default_factory=list)
    chapter_weights: list[PlanChapterWeight] = Field(default_factory=list)  # 章节分值分布（v0.10）
    single_type_per_kp: bool = False  # 同一知识点只出一种题型（v0.10）
    min_per_chapter: int = 0  # 每章至少 1 个考点（v0.10，只支持 0 或 1）

    def computed(self) -> ExamPlan:
        """补上各题型的题型代码、合计分值和占比，以及 rest 组的余数百分比（全部由代码算）。"""
        types = []
        for item in self.question_types:
            total = item.count * item.points_each if item.count > 0 and item.points_each > 0 else item.total_points
            types.append(item.model_copy(update={"key": normalize_type(item.name) if item.key == "other"
                                                 else item.key, "total_points": round(max(total, 0), 2)}))
        # 仅部分题型写明分值而试卷总分已知时，以两者较大值作分母，避免已知题型被放大成 100%
        base = max(sum(item.total_points for item in types), self.total_points)
        types = [item.model_copy(update={"share": round(item.total_points / base, 4) if base > 0 else 0.0})
                 for item in types]
        weights = [w.model_copy(update={"percent": canonical_percent(w.percent)}) for w in self.chapter_weights]
        return self.model_copy(update={"question_types": types,
                                       "chapter_weights": _computed_weights(weights)})

    @property
    def types_total(self) -> float:
        return sum(item.total_points for item in self.question_types)

    def type_names(self) -> list[str]:
        return [item.name for item in self.question_types]

    def match_type(self, name: str) -> PlanQuestionType | None:
        """模型或笔记写的题型 → 方案里的题型：先比名称，再比题型代码。"""
        text = name.strip()
        for item in self.question_types:
            if item.name == text:
                return item
        key = normalize_type(text)
        if key == "other":
            return None
        return next((item for item in self.question_types if item.key == key), None)

    def fingerprint(self) -> str:
        """方案内容的指纹（不含出处）：确认时与上次确认的比较，内容没变就不重新整理笔记。

        新增的三个分配规则字段在默认值（[] / False / 0）时从载荷中删除，保证无规则方案的指纹
        与 v0.9.0 逐字节一致；有规则时纳入（chapters 排序去重，percent 规范化为最多 2 位小数）。
        """
        content = self.model_dump(exclude={"components": {"__all__": {"evidence"}},
                                           "question_types": {"__all__": {"evidence"}},
                                           "answer_rules": {"__all__": {"evidence"}},
                                           "scope": {"__all__": {"evidence"}},
                                           "chapter_weights": {"__all__": {"evidence"}}})
        return hashlib.sha256(json.dumps(_allocation_fingerprint_payload(content), ensure_ascii=False,
                                          sort_keys=True).encode()).hexdigest()[:16]

    def content_fingerprint(self) -> str:
        """不含三个新字段的方案指纹：无规则时等于 fingerprint()。"""
        content = self.model_dump(exclude={"components": {"__all__": {"evidence"}},
                                           "question_types": {"__all__": {"evidence"}},
                                           "answer_rules": {"__all__": {"evidence"}},
                                           "scope": {"__all__": {"evidence"}}})
        content.pop("chapter_weights", None)
        content.pop("single_type_per_kp", None)
        content.pop("min_per_chapter", None)
        return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]

    @property
    def is_empty(self) -> bool:
        return not (self.exam_form or self.duration_minutes or self.total_points or self.components
                    or self.question_types or self.answer_rules or self.scope
                    or self.chapter_weights or self.single_type_per_kp or self.min_per_chapter)


def is_phantom_other_type(item: PlanQuestionType) -> bool:
    """旧版本在表格里留下的空白「其他」行：没有题数、分值和说明，名称就是默认的「其他」。"""
    return (item.key == "other" and item.name.strip() == "其他" and item.count == 0 and item.points_each == 0
            and item.total_points == 0 and not item.note.strip())


def strip_phantom_other_types(plan: ExamPlan) -> tuple[ExamPlan, int]:
    """删掉方案里的空白「其他」行，返回（清理后的方案，删掉的行数）；没有这种行时原样返回。"""
    kept = [item for item in plan.question_types if not is_phantom_other_type(item)]
    removed = len(plan.question_types) - len(kept)
    if not removed:
        return plan, 0
    return plan.model_copy(update={"question_types": kept}).computed(), removed


def normalize_plan_types(plan: ExamPlan) -> ExamPlan:
    """题型归一的统一口径：先去掉空白「其他」占位行，再还原正式题型名，最后按名称去重保序。

    空白「其他」行是旧版本在表格里留下的占位行（strip_phantom_other_types）；
    用户在表格里把题型下拉框改选成具体题型、名称还留着默认的「其他」时，按题型代码还原成正式名称
    （与按题型总复习、课程页的清理按钮同一口径，不能当成占位行删掉）；
    同一题型出现两行（例如一行叫「名词解释」、一行还没改名）时只留先出现的那行。
    """
    plan, removed = strip_phantom_other_types(plan)
    changed = bool(removed)
    kept: list[PlanQuestionType] = []
    seen: set[str] = set()
    for item in plan.question_types:
        name = item.name.strip()
        if name == "其他" and item.key in QUESTION_TYPES and item.key != "other":
            name = QUESTION_TYPES[item.key]
            item = item.model_copy(update={"name": name})
            changed = True
        if name in seen:
            changed = True
            continue
        seen.add(name)
        kept.append(item)
    if not changed:
        return plan
    return plan.model_copy(update={"question_types": kept}).computed()


def _computed_weights(weights: list[PlanChapterWeight]) -> list[PlanChapterWeight]:
    """补上 rest 组的余数百分比：rest 组 percent == 0 且其余组合计 < 100 时自动补成余数。

    任何一组带模型无效占比原因时都不补余数，保留原始错误状态等待用户填写；真正省略的 rest 才补。
    """
    rest_index = next((i for i, w in enumerate(weights) if w.chapter_range == "rest"), None)
    if rest_index is None or any(w.percent_error for w in weights):
        return weights
    total_units = sum(percent_units(w.percent) for i, w in enumerate(weights) if i != rest_index)
    if weights[rest_index].percent == 0 and total_units < 10000:
        rest = canonical_percent((10000 - total_units) / 100)
        return [w.model_copy(update={"percent": rest}) if i == rest_index else w
                for i, w in enumerate(weights)]
    return weights


def plan_with_effective_rules(plan: ExamPlan | None, rules: Any) -> ExamPlan | None:
    """给模型提示词、复习指纹等下游用的方案：只保留当前真正生效的分配规则。

    方案有未确认修改（M3）时三项规则都暂停，这里剔除三个结构化字段，但保留原 scope 文本；
    章节分布失效时只剔除 chapter_weights，独立的互斥/每章保底仍保留。
    """
    if plan is None or rules is None:
        return plan
    keep_weights = bool(getattr(rules, "groups", ()))
    keep_exclusive = bool(getattr(rules, "exclusive", False))
    keep_min = bool(getattr(rules, "cover_required", False))
    if (bool(plan.chapter_weights) == keep_weights and bool(plan.single_type_per_kp) == keep_exclusive
            and (plan.min_per_chapter >= 1) == keep_min):
        return plan
    return plan.model_copy(update={
        "chapter_weights": plan.chapter_weights if keep_weights else [],
        "single_type_per_kp": keep_exclusive,
        "min_per_chapter": 1 if keep_min else 0,
    })


def _allocation_fingerprint_payload(content: dict) -> dict:
    """指纹载荷里对分配规则字段做规范化：默认值时删除，有值时 chapters 排序去重、percent 保留最多 2 位小数。"""
    if not content.get("chapter_weights"):
        content.pop("chapter_weights", None)
    else:
        normalized = []
        for weight in content["chapter_weights"]:
            item = {key: value for key, value in weight.items()
                    if not (key == "percent_error" and not value)}
            item["chapters"] = sorted(set(item.get("chapters") or []))
            item["percent"] = canonical_percent(float(item.get("percent", 0)))
            normalized.append(item)
        content["chapter_weights"] = normalized
    if not content.get("single_type_per_kp"):
        content.pop("single_type_per_kp", None)
    if not content.get("min_per_chapter"):
        content.pop("min_per_chapter", None)
    return content


# ---------- 旧重点文本识别（确定性，零模型费用） ----------

_CN_RANGE = re.compile(r"前([一二三四五六七八九十]+)章")
_CN_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_DISTRIBUTION_RE = re.compile(
    r"(?:分值分布)?前([1-9][0-9]*)章(?:出|占)?(\d{1,3}(?:\.\d{1,2})?)%[、,，/]?(?:后面|其余|剩下)(?:章节|章)?(?:出|占)?"
    r"(\d{1,3}(?:\.\d{1,2})?)%"
)
_EXCLUSIVE_RE = re.compile(
    r"(?:同个|同一(?:个)?|每个)(?:知识点|考点)(?:只(?:可能|能|会)?|仅)(?:出|考)(?:一|1)种(?:题目|题型)")
_MIN_PER_RE = re.compile(r"每章(?:至少|最少)(?:一|1)(?:道)?题")


def _cn_to_arabic(text: str) -> str:
    """一～二十的中文数字 → 阿拉伯数字（十、十一…十九、二十）。"""
    if text.isdigit():
        return text
    if text == "十":
        return "10"
    if text == "二十":
        return "20"
    if text.startswith("十") and len(text) == 2 and text[1] in _CN_DIGITS:
        return str(10 + _CN_DIGITS[text[1]])
    if text in _CN_DIGITS:
        return str(_CN_DIGITS[text])
    return text


def _normalize_sentence(text: str) -> str:
    """旧文本识别的归一化：全角转半角、去空白、去末尾句号；中文数字只把范围数字（前N章）转成阿拉伯数字。"""
    import unicodedata

    value = unicodedata.normalize("NFKC", text)
    value = re.sub(r"\s+", "", value).rstrip("。.")
    return _CN_RANGE.sub(lambda match: "前" + _cn_to_arabic(match.group(1)) + "章", value)


@dataclass(frozen=True)
class AllocationSuggestion:
    """一条可以转成程序规则的旧重点文本建议。"""

    kind: str  # distribution / exclusive / min_per_chapter
    text: str  # 原 scope 文本
    weights: tuple[PlanChapterWeight, ...] = ()  # distribution 建议的两个分组
    single_type_per_kp: bool = False
    min_per_chapter: int = 0


def detect_allocation_suggestions(plan: ExamPlan) -> list[AllocationSuggestion]:
    """只扫 scope 里 kind=focus 的条目，整句识别可转成结构化规则的重点文本。

    只在对应结构化字段为空时给出建议（已结构化的规则不再重复提示）。
    """
    suggestions: list[AllocationSuggestion] = []
    has_distribution = bool(plan.chapter_weights)
    has_exclusive = plan.single_type_per_kp
    has_min = plan.min_per_chapter >= 1
    for item in plan.scope:
        if item.kind != "focus":
            continue
        text = _normalize_sentence(item.text)
        if not has_distribution:
            match = _DISTRIBUTION_RE.fullmatch(text)
            if match:
                n = int(match.group(1))
                try:
                    raw1, raw2 = float(match.group(2)), float(match.group(3))
                except ValueError:
                    raw1 = raw2 = float("nan")
                if (math.isfinite(raw1) and math.isfinite(raw2)
                        and 0 < raw1 <= 100 and 0 < raw2 <= 100):
                    try:
                        p1, p2 = canonical_percent(raw1), canonical_percent(raw2)
                    except ValueError:
                        p1 = p2 = 0.0
                    if p1 > 0 and p2 > 0 and percent_units(p1) + percent_units(p2) == 10000:
                        suggestions.append(AllocationSuggestion(
                            "distribution", item.text,
                            weights=(
                                PlanChapterWeight(label=f"前{n}章", chapter_range=f"1-{n}", percent=p1),
                                PlanChapterWeight(label="其余章节", chapter_range="rest", percent=p2),
                            ),
                        ))
        if not has_exclusive and _EXCLUSIVE_RE.fullmatch(text):
            suggestions.append(AllocationSuggestion("exclusive", item.text, single_type_per_kp=True))
        if not has_min and _MIN_PER_RE.fullmatch(text):
            suggestions.append(AllocationSuggestion("min_per_chapter", item.text, min_per_chapter=1))
    return suggestions


@dataclass(frozen=True)
class StoredPlan:
    course_id: int
    source_lecture_id: int | None
    user_text: str
    plan: ExamPlan | None  # 还没分析过时为空
    confirmed_fingerprint: str
    model: str
    created_at: str
    updated_at: str
    confirmed_at: str


class ExamPlanStore:
    def __init__(self, library: Library) -> None:
        self.library = library
        self.conn = library.conn

    def get(self, course: Course) -> StoredPlan | None:
        row = self.conn.execute("SELECT * FROM exam_plan WHERE course_id = ?", (course.id,)).fetchone()
        if row is None:
            return None
        plan = ExamPlan.model_validate_json(row["result_json"]) if row["result_json"] else None
        return StoredPlan(row["course_id"], row["source_lecture_id"], row["user_text"], plan,
                          row["confirmed_fingerprint"], row["model"], row["created_at"], row["updated_at"],
                          row["confirmed_at"])

    def active(self, course: Course) -> ExamPlan | None:
        """后续各步骤使用的方案：只有已确认的才算。"""
        if course.exam_plan != "confirmed":
            return None
        stored = self.get(course)
        return stored.plan if stored else None

    def save_inputs(self, course: Course, source_lecture_id: int | None, user_text: str) -> None:
        """记下分析用的来源讲和用户提供的考试说明（分析前先保存，分析失败也不丢）。"""
        now = _now()
        self.conn.execute(
            "INSERT INTO exam_plan (course_id, source_lecture_id, user_text, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?) ON CONFLICT(course_id) DO UPDATE SET source_lecture_id = excluded.source_lecture_id,"
            " user_text = excluded.user_text, updated_at = excluded.updated_at",
            (course.id, source_lecture_id, clean_user_text(user_text), now, now),
        )
        self.conn.commit()

    def save_draft(self, course: Course, plan: ExamPlan, model: str) -> Course:
        """保存分析结果，方案回到待确认。"""
        self._write(course, plan, model=model)
        return self.library.update_course(course.id, exam_plan="draft")

    def save_edit(self, course: Course, plan: ExamPlan) -> None:
        """保存用户在表格里的修改（状态不变，确认另外进行）。"""
        self._write(course, plan)

    def confirm(self, course: Course) -> tuple[Course, bool]:
        """确认方案，返回（课程，内容是否和上次确认的不同）。"""
        stored = self.get(course)
        if stored is None or stored.plan is None:
            raise LibraryError(f"「{course.name}」还没有考试方案：先分析或填写")
        fingerprint = stored.plan.fingerprint()
        changed = fingerprint != stored.confirmed_fingerprint
        self.conn.execute("UPDATE exam_plan SET confirmed_fingerprint = ?, confirmed_at = ? WHERE course_id = ?",
                          (fingerprint, _now(), course.id))
        self.conn.commit()
        return self.library.update_course(course.id, exam_plan="confirmed"), changed

    def sync_confirmed_fingerprint(self, course: Course) -> str:
        """把「已确认版本」同步为当前方案的指纹（不改确认时间和课程状态），返回新指纹。

        只用于不影响笔记内容的方案清理：清理后方案仍是已确认的，不产生「未确认的修改」。
        """
        stored = self.get(course)
        if stored is None or stored.plan is None:
            raise LibraryError(f"「{course.name}」还没有考试方案：先分析或填写")
        fingerprint = stored.plan.fingerprint()
        self.conn.execute("UPDATE exam_plan SET confirmed_fingerprint = ? WHERE course_id = ?",
                          (fingerprint, course.id))
        self.conn.commit()
        return fingerprint

    def skip(self, course: Course) -> Course:
        return self.library.update_course(course.id, exam_plan="skipped")

    def _write(self, course: Course, plan: ExamPlan, model: str | None = None) -> None:
        now = _now()
        data = plan.computed().model_dump_json()
        self.conn.execute(
            "INSERT INTO exam_plan (course_id, result_json, model, created_at, updated_at) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(course_id) DO UPDATE SET result_json = excluded.result_json,"
            " model = CASE WHEN ? IS NULL THEN exam_plan.model ELSE excluded.model END,"
            " updated_at = excluded.updated_at",
            (course.id, data, model or "", now, now, model),
        )
        self.conn.commit()


# ---------- 笔记用的方案版本（判断哪些笔记按旧版方案整理） ----------
# 版本记在 lecture.status 的 extract 一项里（JSON，不加表结构）：plan_fp 为整理笔记时已确认方案的指纹，
# "" 表示当时没有方案（跳过或还没补录）。升级前整理的笔记没有这一项，按 None 处理——不臆测，避免把
# 当时就按现行方案整理的旧笔记误标成过时。


def notes_plan_fingerprint(lecture: Lecture) -> str | None:
    """这一讲的笔记按哪一版考试方案整理；旧版本没有记录时返回 None。"""
    value = (lecture.status.get("extract") or {}).get("plan_fp")
    return value if isinstance(value, str) else None


def confirmed_plan_fingerprint(library: Library, course: Course) -> str:
    """这门课**已确认**的考试方案版本（未确认的「只保存」修改不算；没有时为空字符串）。"""
    stored = ExamPlanStore(library).get(course)
    return stored.confirmed_fingerprint if stored is not None else ""


def plan_has_unconfirmed_edits(library: Library, course: Course) -> bool:
    """当前保存的方案内容是否与上次确认的不同（例如点了「只保存」还没确认）。"""
    stored = ExamPlanStore(library).get(course)
    return bool(stored is not None and stored.plan is not None
                and stored.plan.fingerprint() != stored.confirmed_fingerprint)


def lecture_notes_stale(library: Library, course: Course, lecture: Lecture) -> bool:
    """这一讲已有笔记、且是按旧版考试方案整理的。方案还在草稿阶段时先不提示（还没确认，不算旧版）。"""
    if course.exam_plan != "confirmed" or lecture.id not in library.noted_lecture_ids(course.id):
        return False
    marker = notes_plan_fingerprint(lecture)
    return marker is not None and marker != confirmed_plan_fingerprint(library, course)


def stale_note_lectures(library: Library, course: Course) -> list[Lecture]:
    """这门课里笔记按旧版考试方案整理的讲（按讲次顺序）。"""
    if course.exam_plan != "confirmed":
        return []
    noted = library.noted_lecture_ids(course.id)
    current = confirmed_plan_fingerprint(library, course)
    stale = []
    for lecture in library.lectures(course):
        marker = notes_plan_fingerprint(lecture)
        if lecture.id in noted and marker is not None and marker != current:
            stale.append(lecture)
    return stale


def maybe_rebase_notes_on_allocation_change(
    library: Library, course: Course, old_plan: ExamPlan | None, old_fp: str, new_plan: ExamPlan | None,
    new_fp: str | None = None,
) -> int:
    """确认方案后：如果只是改了分配规则（内容指纹不变），让按旧指纹整理的笔记跟着新指纹走。

    - 旧的已确认方案内容可得（old_plan.fingerprint() == old_fp）且内容指纹与新版一致时才 rebase；
    - 旧方案内容不可得（例如只保存已覆盖确认版）时不 rebase（保守，笔记会被判成按旧方案整理）；
    - new_fp 是确认后从库里读回记录的实际 confirmed_fingerprint，用来写 marker；不给时用 new_plan 的指纹。
    """
    if not old_fp or old_plan is None or new_plan is None:
        return 0
    if old_plan.fingerprint() != old_fp:
        return 0
    if old_plan.content_fingerprint() != new_plan.content_fingerprint():
        return 0
    target_fp = new_fp if new_fp is not None else new_plan.fingerprint()
    if not target_fp:
        return 0
    return rebase_notes_plan(library, course, old_fp, target_fp)


def rebase_notes_plan(library: Library, course: Course, old: str, new: str) -> int:
    """把「按 old 版方案整理」的笔记改记为 new 版，返回改了几讲。

    只用于不影响笔记内容的方案清理（例如删掉空白的「其他」题型行）：方案指纹变了，但这些笔记
    并不需要重新整理，所以让它们跟着新指纹走，不会被判成「按旧方案整理」。本来就有别的旧版本号
    （已经过时）或没有记录的笔记保持原样。
    """
    if not old or old == new:
        return 0
    rebased = 0
    for lecture in library.lectures(course):
        if notes_plan_fingerprint(lecture) == old:
            library.set_step_extra(lecture.id, "extract", plan_fp=new)
            rebased += 1
    return rebased


def stamp_notes_plan(library: Library, course: Course, fingerprint: str) -> int:
    """给没有记录方案版本的旧笔记补上「旧版本号」，返回补了几讲。

    确认新方案时调用（两个选项都先补）：这些笔记从这一刻起明确属于上一版方案，页面才能温和提示并
    提供「按新方案重新整理」的入口；选了重新整理的讲，重做完成后会改记成新版本。
    """
    noted = library.noted_lecture_ids(course.id)
    stamped = 0
    for lecture in library.lectures(course):
        if lecture.id in noted and notes_plan_fingerprint(lecture) is None:
            library.set_step_extra(lecture.id, "extract", plan_fp=fingerprint)
            stamped += 1
    return stamped


def clean_user_text(text: str, limit: int = 6000) -> str:
    text = text.replace("\r\n", "\n").strip()
    if len(text) > limit:
        raise LibraryError(f"考试说明最多 {limit} 字（现在 {len(text)} 字）")
    return text


# ---------- 给模型看的文字 ----------


def _points(value: float) -> str:
    return f"{value:g}"


def type_line(item: PlanQuestionType) -> str:
    parts = [item.name]
    if item.count and item.points_each:
        parts.append(f"{item.count} 题 × {_points(item.points_each)} 分 = {_points(item.total_points)} 分")
    elif item.total_points:
        parts.append(f"共 {_points(item.total_points)} 分" + (f"（{item.count} 题）" if item.count else ""))
    elif item.count:
        parts.append(f"{item.count} 题（分值未提及）")
    if item.share:
        parts.append(f"占 {item.share:.0%}")
    if item.note:
        parts.append(item.note)
    return "，".join(parts)


def plan_text(plan: ExamPlan, include_allocation: bool = True, *, allocation_note: str = "") -> str:
    """方案的文字说明（提示词、导出共用）。include_allocation 为真时才追加章节分布与出题约束。"""
    lines: list[str] = []
    head = [plan.exam_form or "",
            f"考试 {plan.duration_minutes} 分钟" if plan.duration_minutes else "",
            f"卷面 {_points(plan.total_points)} 分" if plan.total_points else ""]
    if any(head):
        lines.append("- 考核方式：" + "；".join(x for x in head if x))
    if plan.components:
        lines.append("- 成绩构成：" + "、".join(
            f"{c.name} {_points(c.percent)}%" if c.percent else c.name for c in plan.components))
    if plan.question_types:
        lines.append("- 题型与分值：")
        lines += [f"  - {type_line(item)}" for item in plan.question_types]
    if plan.answer_rules:
        lines.append("- 答题要求：")
        lines += [f"  - {'［' + rule.question_type + '］' if rule.question_type else ''}{rule.text}"
                  for rule in plan.answer_rules]
    if plan.scope:
        lines.append("- 考试范围：")
        lines += [f"  - {SCOPE_LABELS[item.kind]}：{item.text}" for item in plan.scope]
    if include_allocation:
        lines += _allocation_lines(plan, allocation_note)
    if plan.not_mentioned:
        lines.append("- 老师没有提到：" + "、".join(plan.not_mentioned))
    return "\n".join(lines)


def _allocation_lines(plan: ExamPlan, allocation_note: str = "") -> list[str]:
    """章节分布与出题约束的文字：只有存在新规则时才追加。"""
    lines: list[str] = []
    if plan.chapter_weights:
        parts = []
        for weight in plan.chapter_weights:
            label = weight.label or ("其余章节" if weight.chapter_range == "rest" else "未命名分组")
            if weight.chapter_range == "rest":
                body = label
            else:
                body = f"{label}（{'、'.join(weight.chapters) if weight.chapters else '待绑定章节'}）"
            body += f" {_points(weight.percent)}%"
            if weight.percent_error:
                body += f"（模型给出的占比无效：{weight.percent_error}，请填写）"
            parts.append(body)
        lines.append("- 章节分值分布：" + "；".join(parts) + allocation_note)
    constraints = []
    if plan.single_type_per_kp:
        constraints.append("同一知识点只出一种题型")
    if plan.min_per_chapter >= 1:
        constraints.append("每章至少 1 个考点")
    if constraints:
        lines.append("- 出题约束：" + "、".join(constraints) + allocation_note)
    return lines


# 各步骤怎么用考试方案（附在方案后面）
_PLAN_USES = {
    "extract": (
        "按考试方案整理笔记：\n"
        "- 每个知识点的 question_types 只选最核心的 1–2 种题型，按最可能出现的先后排列（只适合一种时只填一种），"
        "只能从上面方案的题型名称里选（都不适合时为空列表）；\n"
        "- 方案里分值占比高的题型对应的内容记得更细，例如病例分析、论述题占比高时，把临床表现、机制、用药依据记完整；\n"
        "- 方案说不考的内容照常可以记录，但不要标为考点信号；老师在课上重申的范围仍按 scope_include / scope_exclude 记录。\n"
    ),
    "review": (
        "结合考试方案的考试范围、重点与总体答题要求编写结构清晰、按星级详略的重点知识点讲义："
        "方案标明重点或高分值模块的内容写全写透；方案『考试范围』里标为不考的子主题或细节一律略去"
        "（整个知识点被程序标为『不考』时按星级规则处理）"
        "（各题型的专门答题整理在「按题型」模式中单独生成）。\n"
    ),
    "report": (
        "按考试方案判断：方案里的每种题型都要给出候选知识点（选择题等小题按题数给出足够的候选，名词解释、简答、论述、"
        "病例分析等大题按题数多给一些候选）；question_types 最多 2 个，只用方案里的题型名称，第一个写最可能的题型；"
        "方案说不考的内容不要选。\n"
    ),
    "qa": "回答「某道题怎么答」「这个知识点会怎么考」一类问题时，按方案里的题型和答题要求组织答案。\n",
    "qa_multi": (
        "逐题回答时，每题如标明了题型，优先按上面考试方案中该题型对应的答题要求组织答案；"
        "未标明题型或方案未提及该题型时，按题干要求作答。\n"
    ),
}


def plan_block(plan: ExamPlan | None, use: str = "") -> str:
    """附加在整理笔记、总复习、考前报告、问答提示词里的考试方案，use 为步骤（附上这一步怎么用方案）；
    没有方案时为空字符串，提示词与没有这个功能时完全一样。只有考前报告（report）能看到章节分布与出题约束。"""
    if plan is None or plan.is_empty:
        return ""
    return ("\n本课程的考试方案（已由用户确认，后续分析以此为准）：\n"
            + plan_text(plan, include_allocation=use == "report") + "\n" + _PLAN_USES.get(use, ""))


# v0.7.0 及以前的总复习用法句，冻结在这里只用于识别旧记录（见 legacy_review_plan_block）
_LEGACY_REVIEW_PLAN_USE = (
    "结合考试方案的考试范围、重点与总体答题要求编写精炼的重点知识点清单："
    "方案标明重点或高分值模块的内容重点突出，方案明确不考的内容一句话带过即可"
    "（各题型的专门答题整理在「按题型」模式中单独生成）。\n"
)


def plan_fingerprint_text(plan: ExamPlan | None, include_allocation: bool = False) -> str:
    """只含方案内容本身（不含内置用法句），专供总复习算材料指纹。

    模式一（按章节）用 False：改章节分布不会让章节讲义全部变脏；模式二（按题型）用 True：规则变化 → 题型记录 stale。
    """
    return "" if plan is None or plan.is_empty else plan_text(plan, include_allocation=include_allocation)


def legacy_review_plan_block(plan: ExamPlan | None) -> str:
    """v0.7.0 及以前算总复习指纹所用的旧 plan_block，只用于把旧记录识别为 upgradable。

    旧版不含章节分布与出题约束，所以这里用 include_allocation=False（改规则不会让旧章节误判为 upgradable）。
    """
    if plan is None or plan.is_empty:
        return ""
    return ("\n本课程的考试方案（已由用户确认，后续分析以此为准）：\n" + plan_text(plan, include_allocation=False) + "\n"
            + _LEGACY_REVIEW_PLAN_USE)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")
