"""考前报告的输入：由代码整理证据并编号（原话 Q、资料题目 M、课件页 P、例题 E），模型只用编号引用。

证据都来自书库：原话只用通过校验的考点信号；资料题目只用与当前课程记忆一致的对应关系；
课件页取自各讲笔记里知识点标注的页（按整理笔记时的快照换算成"资料名 第 N 页"）；例题按句子编号归到最近的知识点。
只用所选范围（讲、资料）里的证据。问答（qa.py）也用这里的证据编号，另加笔记要点 N 和转写片段 T。
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from ..knowledge import CourseMemory, LectureCache
from ..library import Course, Library, PageRef
from ..materials import MaterialStore, SLIDE_KINDS
from ..render import SIGNAL_LABELS
from ..schemas import PageDigest
from ..textnorm import normalize_zh
from ..timecode import format_ms
from .materials import ITEM_TYPES, MaterialHit
from .memory import Item, Section, snippet
from .review import hit_view, nearest_kp
from .scoring import KPScore, Scope, Scoring

EXAM_KINDS = ("past_exam", "mock_exam", "exercise")  # 题型统计用的资料
MAX_PAGES_PER_KP = 4
MAX_EXAMPLES_PER_KP = 3
MAX_PAGES_PER_QUESTION = 4  # 多题分支：每题最多带几页课件正文
MAX_FALLBACK_PAGES = 2  # 某题没有标注页或标注页零重合时，全课件检索最多补几页
FALLBACK_MIN_HITS = 2  # 清洗掉通用问句后，至少还要命中 2 个专业 2-gram（2 字术语可由标题稀有命中补足）
FALLBACK_MIN_SCORE = 4.0  # IDF 加权门槛：随总页数缩放，避免真实课程 10–15 页专题被写死权重压成 0 分
MIN_RESCUE_RARE_HITS = 6  # 未标注在知识点下的正文强相关页至少命中 6 个稀有领域 2-gram 才补入
MIN_PEER_RARE_HITS = 4  # 同批同知识点已选中的共享页，对本题至少命中 4 个稀有领域 2-gram 才跨题共享
# 兜底检索前从题干里剔除的通用问句/套话；按长度从长到短匹配，替换成分隔符后分片取 2-gram，
# 不许跨分隔符拼出「床治」「接原」这类桥接 2-gram。
FALLBACK_STOP_PHRASES = (
    "作用机制", "不良反应", "临床治疗", "直接原因", "产生原因", "主要原因",
    "临床表现", "过程中", "过程", "临床", "治疗", "主要", "采用", "产生", "直接", "原因", "作用", "机制",
    "药物", "用药", "应用", "使用", "选择", "方案", "方面", "进行", "常见", "疾病", "发生",
    "简述", "论述", "说明", "代表", "什么", "哪些", "如何", "怎么", "为什么", "下列", "关于", "说法",
    "正确", "错误", "属于", "包括", "有关", "可以", "称为", "是指", "基药",
    "以及", "及其", "及", "与", "和", "的",
)
_FALLBACK_STOP_RE = re.compile("|".join(
    re.escape(phrase) for phrase in sorted(FALLBACK_STOP_PHRASES, key=len, reverse=True)))


@dataclass
class Evidence:
    """编号 → 展示用的信息（网页和 Markdown 共用）；by_kp：知识点 → 它的证据编号。"""

    views: dict[str, dict[str, Any]] = field(default_factory=dict)
    by_kp: dict[int, list[str]] = field(default_factory=dict)
    item_ids: dict[int, str] = field(default_factory=dict)  # 一道题对应几个知识点时共用一个 M 编号
    page_ids: dict[PageRef, str] = field(default_factory=dict)  # 同一页课件全局只编一个 P 号

    def add(self, prefix: str, key: int, view: dict[str, Any]) -> str:
        number = self._new_number(prefix)
        self.views[number] = {"id": number, **view}
        self.link(key, number)
        return number

    def add_page(self, ref: PageRef, view: dict[str, Any]) -> str:
        """编一个 P 号但不挂到知识点上：多题分支按题归属，避免一页被所有题当成课程依据。"""
        number = self.page_ids.get(ref)
        if number is None:
            number = self._new_number("P")
            self.views[number] = {"id": number, **view}
            self.page_ids[ref] = number
        return number

    def _new_number(self, prefix: str) -> str:
        return f"{prefix}{sum(1 for key in self.views if key.startswith(prefix)) + 1}"

    def link(self, key: int, number: str) -> None:
        numbers = self.by_kp.setdefault(key, [])
        if number not in numbers:
            numbers.append(number)

    def of(self, key: int, prefix: str = "") -> list[str]:
        return [n for n in self.by_kp.get(key, []) if n.startswith(prefix)]


def build_evidence(
    library: Library, course: Course, scoring: Scoring, scope: Scope = Scope(), *,
    page_chars: int = 0, page_question: str = "", page_limit: int = MAX_PAGES_PER_KP,
    page_fallback: bool = False,
) -> Evidence:
    """整理证据。page_chars > 0 时把课件页识别正文也放进 P 证据（问答用）；报告不传，保持只给标题。

    page_question 用于按题目文字给每个知识点的候选课件页排序；page_fallback 只在多题分支启用：
    某个知识点没有笔记标注的课件页时，在该课程全部课件页里按题目文字找候选页。
    """
    evidence = Evidence()
    cache = LectureCache(library)
    store = MaterialStore(library)
    examples = _examples_by_kp(library, course, cache, scope)
    all_items = [*scoring.ranked, *scoring.excluded]
    # 先收集每个知识点的全部候选页，再按题目文字排序；单题/报告用默认的 MAX_PAGES_PER_KP 页
    kp_refs: dict[int, list[PageRef]] = {item.kp.key: _kp_page_refs(cache, item) for item in all_items}
    query_grams = _bigrams(normalize_zh(page_question)) if page_chars > 0 else frozenset()
    domain_grams = _fallback_grams(page_question) if page_chars > 0 and page_question else frozenset()
    digests: dict[PageRef, PageDigest] = {}
    if page_chars > 0:
        if page_fallback:
            all_pages = _all_slide_pages(store, course)
            for key, refs in kp_refs.items():
                if not refs:
                    kp_refs[key] = all_pages
        unique_candidates = list(dict.fromkeys(ref for refs in kp_refs.values() for ref in refs))
        digests = store.page_digests(unique_candidates)
        # 重新导入课件后，笔记里记的旧页码可能已经不存在：查不到快照的页不能当证据，先剔掉
        kp_refs = _live_refs(kp_refs, digests)
        # 只按重合度做稳定排序：零重合、同分时保持笔记标注的原顺序
        kp_refs = {
            key: _rank_page_refs(refs, page_question, digests, page_limit,
                                 query_grams=query_grams, domain_grams=domain_grams)
            for key, refs in kp_refs.items()
        }
        # 单题补漏：整门课范围下，最多补 1 页未被任何知识点标注、但对本题明显更相关的分类/定义页
        if page_question and unique_candidates and not scope.lecture_ids:
            digests = _rescue_single_question_page(store, course, kp_refs, digests, page_question, page_limit)
    else:
        kp_refs = {key: refs[:page_limit] for key, refs in kp_refs.items()}
    unique_refs = list(dict.fromkeys(ref for refs in kp_refs.values() for ref in refs))
    labels = dict(zip(unique_refs, store.page_labels(unique_refs)))
    titles = store.page_titles(unique_refs)
    for item in all_items:
        _add_kp_evidence(evidence, cache, item, examples)
        for ref in kp_refs[item.kp.key]:
            view: dict[str, Any] = {"material_id": ref.material_id, "page_no": ref.page_no,
                                    "label": labels.get(ref, ""), "title": titles.get(ref, "")}
            if page_chars > 0 and ref in digests:
                view["content"] = _excerpt_with_grams(digests[ref].content_md, query_grams, page_chars)
            evidence.add("P", item.kp.key, view)
    return evidence


def build_multi_evidence(
    library: Library, course: Course, scoring: Scoring,
    queries: Sequence[tuple[int, str, Sequence[int]]], *, page_chars: int = 400, scope: Scope = Scope(),
) -> tuple[Evidence, dict[int, list[str]]]:
    """多题分支的证据：每道题用自己的题干（含共用材料）选课件页，P 全局去重、按题归属。

    queries 是（题号，题干+共用材料，本题知识点）。返回的证据里 P 不挂在知识点上，
    pages_by_q 记录每题可引用的 P 编号；这样 Q1 不会拿到为 Q8 选的心绞痛页当「课程依据」。
    所有课件页只取一次、每页的 2-gram 集合只算一次，100 题 × 300 页也能在亚秒级完成。
    """
    evidence = Evidence()
    cache = LectureCache(library)
    store = MaterialStore(library)
    examples = _examples_by_kp(library, course, cache, scope)
    all_items = [*scoring.ranked, *scoring.excluded]
    kp_by_key = {item.kp.key: item for item in all_items}
    kp_refs = {key: _kp_page_refs(cache, item) for key, item in kp_by_key.items()}
    all_pages = _all_slide_pages(store, course)
    candidates = list(dict.fromkeys([ref for refs in kp_refs.values() for ref in refs] + all_pages))
    digests = store.page_digests(candidates)
    # 重新导入课件后，笔记里记的旧页码可能已经不存在：查不到快照的页不能当证据，先剔掉；
    # 剩下的页为空时仍会走全课件兜底检索，所以「课件上写着」的题不会因为旧对应关系而失去依据
    kp_refs = _live_refs(kp_refs, digests)
    index = _PageIndex(digests)
    for item in all_items:
        _add_kp_evidence(evidence, cache, item, examples)
    plan: list[tuple[int, str, list[PageRef], frozenset[str], Sequence[int]]] = []
    for question_index, query, keys in queries:
        owned = list(dict.fromkeys(ref for key in keys for ref in kp_refs.get(key, [])))
        grams = _bigrams(normalize_zh(query))
        plan.append((question_index, query, _select_question_pages(query, owned, index, grams=grams), grams, keys))
    peer_by_key: dict[int, list[PageRef]] = defaultdict(list)
    for _qi, _query, refs, _grams, keys in plan:
        for key in keys:
            peer_by_key[key].extend(refs)
    refined_plan: list[tuple[int, list[PageRef]]] = []
    ref_users: Counter[PageRef] = Counter()
    ref_grams: dict[PageRef, set[str]] = defaultdict(set)
    ref_domain_grams: dict[PageRef, set[str]] = defaultdict(set)
    for question_index, query, refs, grams, keys in plan:
        domain = _fallback_grams(query)  # 去掉通用问法后的领域词：截取正文时优先用它定位滑窗
        peers = list(dict.fromkeys(ref for key in keys for ref in peer_by_key.get(key, ()) if ref not in refs))
        if peers and len(keys) > 0:
            owned = list(dict.fromkeys(ref for key in keys for ref in kp_refs.get(key, [])))
            refs = _select_question_pages(query, owned, index, grams=grams, peer_refs=peers)
        refined_plan.append((question_index, refs))
        for ref in refs:
            ref_users[ref] += 1
            ref_grams[ref].update(grams)
            ref_domain_grams[ref].update(domain)
    selected = list(dict.fromkeys(ref for _qi, refs in refined_plan for ref in refs))
    labels = dict(zip(selected, store.page_labels(selected)))
    titles = store.page_titles(selected)
    pages_by_q: dict[int, list[str]] = {}
    for question_index, refs in refined_plan:
        for ref in refs:
            existing = evidence.page_ids.get(ref)
            if existing is not None:  # 同一页被多题选中：共用 P 号，不重复做正文截取
                pages_by_q.setdefault(question_index, []).append(existing)
                continue
            view: dict[str, Any] = {"material_id": ref.material_id, "page_no": ref.page_no,
                                    "label": labels.get(ref, ""), "title": titles.get(ref, "")}
            if ref in digests:
                # 同一页被多题复用时按共用题的关键词合集截取，并适度放宽字数避免截断后半页定义
                limit = min(page_chars * 2, page_chars + 150 * max(ref_users[ref] - 1, 0))
                # 优先用去掉通用问法的领域词定位滑窗；该页零命中时才退回原始题干 2-gram
                grams_for_page = frozenset(ref_domain_grams[ref])
                if not (grams_for_page & index.grams.get(ref, frozenset())):
                    grams_for_page = frozenset(ref_grams[ref])
                view["content"] = _excerpt_with_grams(digests[ref].content_md, grams_for_page, limit)
            number = evidence.add_page(ref, view)
            pages_by_q.setdefault(question_index, []).append(number)
    return evidence, pages_by_q


def _add_kp_evidence(evidence: Evidence, cache: LectureCache, item: KPScore,
                     examples: dict[int, list[tuple[int, int, int]]]) -> None:
    """一个知识点的原话 Q、资料题目 M、课堂例题 E（课件页 P 由调用方决定怎么编）。"""
    key = item.kp.key
    for signal in sorted(item.signals, key=lambda s: (-s.strength, s.seq)):
        evidence.add("Q", key, {
            "label": SIGNAL_LABELS.get(signal.type, signal.type), "type": signal.type, "strength": signal.strength,
            "quote": signal.quote, "meaning": signal.meaning, "seq": signal.seq, "lecture_id": signal.lecture_id,
            "t": cache.time(signal.lecture_id, signal.segment_ids),
        })
    for hit in item.hits:
        _add_item(evidence, key, hit)
    for lecture_id, seq, index in examples.get(key, [])[:MAX_EXAMPLES_PER_KP]:
        example = cache.notes(lecture_id).examples[index - 1]  # type: ignore[union-attr]
        evidence.add("E", key, {"title": example.title, "problem_md": example.problem_md,
                                "solution_md": example.solution_md, "seq": seq, "lecture_id": lecture_id,
                                "t": cache.time(lecture_id, example.segment_ids)})


def _all_slide_pages(store: MaterialStore, course: Course) -> list[PageRef]:
    """该课程所有课件类资料已识别的页；只在多题分支的兜底选页里用。"""
    refs: list[PageRef] = []
    for material in store.list(course, SLIDE_KINDS):
        refs.extend(PageRef(material.id, digest.page_no) for digest in store.pages(material.id))
    return refs


def _live_refs(kp_refs: dict[int, list[PageRef]], digests: dict[PageRef, PageDigest]) -> dict[int, list[PageRef]]:
    """只留仍有页面快照的课件页：课件重新导入后，笔记里记的旧页码可能已经不存在。"""
    return {key: [ref for ref in refs if ref in digests] for key, refs in kp_refs.items()}


def _bigrams(text: str) -> frozenset[str]:
    return frozenset(text[i:i + 2] for i in range(len(text) - 1))


def _fallback_grams(text: str) -> frozenset[str]:
    """兜底检索专用：归一化常见问法（如「分几类」→「分类」）并剔除通用问句/连词后分片取 2-gram。"""
    normalized = re.sub(r"分[几哪]?类", "分类", normalize_zh(text))
    cleaned = _FALLBACK_STOP_RE.sub("\n", normalized)
    grams: set[str] = set()
    for part in cleaned.split("\n"):
        if len(part) >= 2:
            grams.update(_bigrams(part))
    return frozenset(grams)


def _page_text_of(digest: PageDigest | None) -> str:
    return f"{digest.title}\n{digest.content_md}" if digest is not None else ""


def _overlap(question: str, text: str) -> int:
    """题目和页面文字的 2-gram 重合数；中文不依赖分词，够用来给候选页排序。"""
    query = normalize_zh(question)
    content = normalize_zh(text)
    if len(query) < 2 or len(content) < 2:
        return 0
    return len(_bigrams(query) & _bigrams(content))


def _rank_page_refs(
    refs: Sequence[PageRef], question: str, digests: dict[PageRef, PageDigest], limit: int,
    *, query_grams: frozenset[str] | None = None, domain_grams: frozenset[str] | None = None,
) -> list[PageRef]:
    """按题目文字与页面标题/正文的重合度做稳定排序，取前 limit 页；同分保持原顺序。

    主键用去掉通用问法的领域词（标题命中算两倍），次键用原始题干的 2-gram 重合数，
    这样「解热镇痛药物分几类」不会被「临床」「治疗」这类跨章节泛词带到无关页。
    """
    if not refs:
        return []
    grams = _bigrams(normalize_zh(question)) if query_grams is None else query_grams
    domain = _fallback_grams(question) if domain_grams is None else domain_grams
    scored = []
    for position, ref in enumerate(refs):
        digest = digests.get(ref)
        page_grams = _bigrams(normalize_zh(_page_text_of(digest)))
        title_grams = _bigrams(normalize_zh(digest.title)) if digest is not None else frozenset()
        scored.append((
            -(len(domain & page_grams) + 2 * len(domain & title_grams)),
            -len(grams & page_grams),
            position,
            ref,
        ))
    scored.sort(key=lambda item: (item[0], item[1]))  # 稳定排序：零重合、同分时严格保持标注原顺序
    return [item[3] for item in scored[:limit]]


class _PageIndex:
    """课件页的 2-gram 索引：页面只归一化一次，兜底检索只访问命中的页。"""

    def __init__(self, digests: dict[PageRef, PageDigest]) -> None:
        self.order = {ref: index for index, ref in enumerate(digests)}
        self.grams: dict[PageRef, frozenset[str]] = {}
        self.title_grams: dict[PageRef, frozenset[str]] = {}
        raw: dict[str, list[PageRef]] = defaultdict(list)
        for ref, digest in digests.items():
            grams = _bigrams(normalize_zh(_page_text_of(digest)))
            self.grams[ref] = grams
            self.title_grams[ref] = _bigrams(normalize_zh(digest.title))
            for gram in grams:
                raw[gram].append(ref)
        # 高频泛词（「的是」「主要」「细胞」）不参与兜底，避免把无关页顶成课程依据。
        # 大课件收紧到 15%（300 页为 45），小课件 30% 且至少 4 页。
        total = len(digests)
        cutoff = max(12, int(total * 0.15)) if total >= 60 else max(4, int(total * 0.30))
        self.total = total
        self.df = {gram: len(refs) for gram, refs in raw.items()}
        self.title_rare = min(15, max(3, int(total * 0.10)))
        self.inverted = {
            gram: refs for gram, refs in raw.items()
            if len(refs) <= cutoff and (total >= 20 or len(refs) / max(total, 1) <= 0.35)
        }

    def _weight(self, gram: str) -> float:
        refs = self.inverted.get(gram, ())
        return math.log((max(self.total, 1) + 1) / (len(refs) + 1)) if refs else 0.0

    def score_ref(self, ref: PageRef, grams: frozenset[str]) -> tuple[float, int, int]:
        """计算单页在给定 2-gram 集合下的 (IDF 加权分, 稀有命中数, 标题稀有命中数)。"""
        p_grams = self.grams.get(ref, frozenset())
        t_grams = self.title_grams.get(ref, frozenset())
        total = max(self.total, 1)
        score = 0.0
        hits = 0
        t_hits = 0
        for gram in (grams & p_grams):
            if gram not in self.inverted:
                continue
            t_hit = gram in t_grams
            score += self._weight(gram) * (2.0 if t_hit else 1.0)
            hits += 1
            if t_hit and self.df.get(gram, total + 1) <= self.title_rare:
                t_hits += 1
        return score, hits, t_hits

    def _scored_search(
        self, grams: frozenset[str], limit: int = MAX_FALLBACK_PAGES,
    ) -> list[tuple[float, int, int, PageRef]]:
        total = max(self.total, 1)
        scores: Counter[PageRef] = Counter()
        hits: Counter[PageRef] = Counter()
        title_hits: Counter[PageRef] = Counter()
        for gram in grams:
            refs = self.inverted.get(gram, ())
            if not refs:
                continue
            weight = self._weight(gram)
            rare_title = self.df.get(gram, total + 1) <= self.title_rare
            for ref in refs:
                t_hit = gram in self.title_grams.get(ref, frozenset())
                scores[ref] += weight * (2.0 if t_hit else 1.0)
                hits[ref] += 1
                if rare_title and t_hit:
                    title_hits[ref] += 1
        ranked = sorted(
            ((score, hits[ref], title_hits[ref], ref) for ref, score in scores.items()
             if (score >= FALLBACK_MIN_SCORE and hits[ref] >= FALLBACK_MIN_HITS)
             or title_hits[ref] >= 1),
            key=lambda item: (-item[0], self.order[item[3]]),
        )
        return ranked[:limit]

    def search(self, grams: frozenset[str], limit: int = MAX_FALLBACK_PAGES) -> list[PageRef]:
        """按 2-gram 的 IDF 给页打分；零重合、只靠泛词命中的页面不收录。

        IDF = log((N+1)/(df+1))，N 是课程总页数。通用问句已在调用前剔除，
        因此「心绞痛」这类专业术语能压过「临床」「治疗」等跨章节泛词；
        2 字术语（哮喘、血栓）允许用「稀有 2-gram 命中页标题」补足命中数。
        """
        return [ref for _, _, _, ref in self._scored_search(grams, limit)]

    def rare_title_hits(self, ref: PageRef, grams: frozenset[str]) -> int:
        return self.score_ref(ref, grams)[2]


def _insert_extra_page(chosen: list[PageRef], extra_ref: PageRef) -> list[PageRef]:
    if extra_ref in chosen:
        return chosen
    if len(chosen) >= MAX_PAGES_PER_QUESTION:
        return [*chosen[:MAX_PAGES_PER_QUESTION - 1], extra_ref]
    return [*chosen, extra_ref]


def _rescue_orphan_page(
    index: "_PageIndex", owned: Sequence[PageRef], domain_grams: frozenset[str], best_owned_idf: float,
) -> PageRef | None:
    """全课件里未被本知识点收录、但标题多处直击或正文稀有术语明显更强的页面（多题与单题共用的同一套门槛）。

    典型场景：「解热镇痛药物分几类」的答案在「三、解热镇痛抗炎药物分类」目录页上，而这一页
    没有标注在任何相关知识点下；标题直击 2 个以上稀有领域 2-gram 或正文稀有术语远强于已有页时才补。
    """
    for score, hits, title_hits, ref in index._scored_search(domain_grams):
        if ref in owned:
            continue
        if title_hits >= 2 or (hits >= MIN_RESCUE_RARE_HITS and score > best_owned_idf * 1.5):
            return ref
    return None


def _insert_rescue_page(chosen: Sequence[PageRef], extra_ref: PageRef, limit: int) -> list[PageRef]:
    """把补漏页挂在知识点下：优先追加（最多 limit + 1 页），已经超限时替换末位低分页。"""
    pages = list(chosen)
    if extra_ref in pages:
        return pages
    if len(pages) > max(limit, 1):
        return [*pages[:max(limit, 1) - 1], extra_ref]
    return [*pages, extra_ref]


def _rescue_single_question_page(
    store: MaterialStore, course: Course, kp_refs: dict[int, list[PageRef]],
    digests: dict[PageRef, PageDigest], page_question: str, page_limit: int,
) -> dict[PageRef, PageDigest]:
    """单题提问的孤儿页补漏：整门课范围下最多补 1 页，挂到对本题最相关的知识点下。

    只在 `page_chars > 0` 的问答路径调用；考前报告固定 `page_chars=0`，完全不走这里。
    """
    owned_all = list(dict.fromkeys(ref for refs in kp_refs.values() for ref in refs))
    if not owned_all:
        return digests
    all_pages = _all_slide_pages(store, course)
    if len(all_pages) <= len(owned_all):
        return digests
    rest = store.page_digests([ref for ref in all_pages if ref not in digests])
    index = _PageIndex({**digests, **rest})
    domain_grams = _fallback_grams(page_question)
    best_owned_idf = max((index.score_ref(ref, domain_grams)[0] for ref in owned_all), default=0.0)
    rescue = _rescue_orphan_page(index, owned_all, domain_grams, best_owned_idf)
    if rescue is None:
        return digests
    # 挂到对本题最相关的知识点：标注页领域词命中最多者；全为零时取第一个有页的知识点
    target_key = max(
        (key for key, refs in kp_refs.items() if refs),
        key=lambda key: max((len(domain_grams & index.grams.get(ref, frozenset())) for ref in kp_refs[key]),
                            default=0),
    )
    kp_refs[target_key] = _insert_rescue_page(kp_refs[target_key], rescue, page_limit)
    merged = dict(digests)
    if rescue in rest:
        merged[rescue] = rest[rescue]
    return merged


def _select_question_pages(
    query: str, owned: Sequence[PageRef], index: _PageIndex, *,
    grams: frozenset[str] | None = None, peer_refs: Sequence[PageRef] = (),
) -> list[PageRef]:
    """一题选页：先用专业词与标题加权选本题知识点标注的页，再补入高稀有标题/正文强相关未标注页或同知识点高相关共享页；零重合才全课件兜底。"""
    query_grams = _bigrams(normalize_zh(query)) if grams is None else grams
    domain_grams = _fallback_grams(query)
    if owned:
        scored = [
            (
                len(domain_grams & index.grams.get(ref, frozenset()))
                + 2 * len(domain_grams & index.title_grams.get(ref, frozenset())),
                len(query_grams & index.grams.get(ref, frozenset())),
                -position,
                ref,
            )
            for position, ref in enumerate(owned)
        ]
        best = max(item[0] for item in scored) or max(item[1] for item in scored)
        if best > 0:
            scored.sort(key=lambda item: (-item[0], -item[1], -item[2]))
            chosen = [item[3] for item in scored[:MAX_PAGES_PER_QUESTION]]
            best_owned_idf = max((index.score_ref(ref, domain_grams)[0] for ref in owned), default=0.0)
            # 1) 全课件中未被本知识点收录、但标题多处直击或正文稀有术语明显强于已有标注页的页面（如「一步增殖曲线」下定义潜伏期的页）
            extra = _rescue_orphan_page(index, owned, domain_grams, best_owned_idf)
            if extra is not None:
                return _insert_extra_page(chosen, extra)
            # 2) 同批同知识点其他题已选中、且对本题也明显相关的共享页（短题干或同一知识点多页挤出时兜底）
            if peer_refs:
                owned_set = set(owned)
                worst_chosen_idf = min((index.score_ref(ref, domain_grams)[0] for ref in chosen), default=0.0)
                peer_candidates = []
                for ref in peer_refs:
                    if ref in chosen:
                        continue
                    sc, hits, _t_hits = index.score_ref(ref, domain_grams)
                    bar = worst_chosen_idf * 1.5 if ref in owned_set else best_owned_idf * 1.2
                    if hits >= MIN_PEER_RARE_HITS and sc >= FALLBACK_MIN_SCORE and sc > bar:
                        peer_candidates.append((sc, hits, -index.order.get(ref, 0), ref))
                if peer_candidates:
                    peer_candidates.sort(reverse=True)
                    return _insert_extra_page(chosen, peer_candidates[0][3])
            return chosen
    fallback = index.search(domain_grams)
    if fallback:
        return fallback
    return list(owned[:MAX_PAGES_PER_QUESTION])


def _excerpt_around(text: str, question: str, limit: int) -> str:
    """从页面正文里取一段：优先以题目命中处为中心，命中不到就取开头；结果压成一行。"""
    return _excerpt_with_grams(text, _bigrams(normalize_zh(question)), limit)


def _excerpt_with_grams(text: str, grams: frozenset[str], limit: int) -> str:
    """2-gram 滑窗密度截取：能定位「哮喘」「血栓」「心绞痛」这类 2–3 字术语。

    在原文上找所有命中位置，以命中前留 limit//4 上下文为候选窗口，取覆盖不同 2-gram
    最多的窗口；没有命中时退回页首。起点再对齐到自然边界（见 `_safe_excerpt_start`），
    避免从公式中间或加粗标记里开截。
    """
    if len(text) <= limit:
        return snippet(text, limit)
    if len(grams) < 1:
        return snippet(text, limit)
    positions = [i for i in range(len(text) - 1) if text[i:i + 2].lower() in grams]
    if not positions:
        return snippet(text, limit)
    starts = list(dict.fromkeys(
        max(min(position - limit // 4, len(text) - limit), 0) for position in positions
    ))
    best_start, best_score = 0, -1
    counts: Counter[str] = Counter()
    low = high = 0
    for start in starts:
        end = start + limit
        while high < len(positions) and positions[high] < end:
            counts[text[positions[high]:positions[high] + 2].lower()] += 1
            high += 1
        while low < high and positions[low] < start:
            gram = text[positions[low]:positions[low] + 2].lower()
            counts[gram] -= 1
            if counts[gram] <= 0:
                del counts[gram]
            low += 1
        if len(counts) > best_score:
            best_start, best_score = start, len(counts)
    start = _safe_excerpt_start(text, best_start, limit, positions)
    return snippet(text[start:start + limit], limit)


def _safe_excerpt_start(text: str, start: int, limit: int, positions: Sequence[int] = ()) -> int:
    """把截取起点往前挪到最近的换行或句末标点之后，并避开 $…$、$$…$$ 公式与 ** 加粗中间。

    候选起点不切碎公式、也不把原窗口里命中的术语挤出窗口；都不满足时保持原起点。
    """
    if start <= 0 or len(text) <= limit:
        return start
    window_start = max(0, start - 40)
    window = text[window_start:start]
    cut = window.rfind("\n") + 1  # 没有换行时为 0
    for match in re.finditer(r"[。；！？]", window):
        cut = max(cut, match.end())
    position = max(0, min(window_start + cut if cut > 0 else start, start))
    bounds = _formula_bounds(text, position)
    if bounds is not None:
        # 起点落在公式里：先退回公式开头（保证开头的 $ / $$ 都在），
        # 守卫不允许（会把右侧已命中的术语挤出窗口）时再尝试前移到公式之后
        open_at, close_at = bounds
        if 0 <= open_at < position and _keeps_hits(open_at, positions, start, limit):
            position = open_at
        elif close_at < len(text) and _keeps_hits(close_at, positions, start, limit):
            position = close_at
        else:
            return start
    # 起点落在 **加粗** 中间：回退到加粗标记之前
    if text[:position].count("**") % 2 == 1:
        open_at = text[:position].rfind("**")
        if open_at >= 0 and _keeps_hits(open_at, positions, start, limit):
            position = open_at
    if not _keeps_hits(position, positions, start, limit):
        return start  # 挪动会让原本命中的术语掉出窗口，保持原起点
    return position


def _keeps_hits(position: int, positions: Sequence[int], start: int, limit: int) -> bool:
    """以 position 为起点的新窗口是否仍覆盖原窗口 [start, start+limit) 里的全部命中词。"""
    if not positions:
        return True
    covered = [pos for pos in positions if start <= pos < start + limit]
    return all(position <= pos < position + limit for pos in covered)


def _formula_bounds(text: str, position: int) -> tuple[int, int] | None:
    """position 落在某个公式内部时返回该公式的（起点, 闭合处起点）；不在公式里返回 None。

    先按不重叠方式数 ``$$`` 判断是否落在独立公式里（``$$`` 在 head 里正好是 2 个 ``$``，
    只数 ``$`` 的奇偶性检测不到），再抹掉已经配对的 ``$$`` 按 ``$`` 的奇偶判断行内公式。
    """
    head = text[:position]
    if head.count("$$") % 2 == 1:
        open_at = head.rfind("$$")
        close_at = text.find("$$", position)
        return open_at, (close_at if close_at >= 0 else len(text))
    open_at = _last_unpaired_dollar(head)
    if open_at >= 0:
        close_at = text.find("$", position)
        return open_at, (close_at if close_at >= 0 else len(text))
    return None


def _last_unpaired_dollar(head: str) -> int:
    """head 里最后一个没有配对的单个 $ 的位置（跳过成对的 $$）；都已配对时返回 -1。"""
    singles: list[int] = []
    index = 0
    while index < len(head):
        if head.startswith("$$", index):
            index += 2
            continue
        if head[index] == "$":
            singles.append(index)
        index += 1
    return singles[-1] if len(singles) % 2 == 1 else -1


def _add_item(evidence: Evidence, key: int, hit: MaterialHit) -> None:
    number = evidence.item_ids.get(hit.item.id)
    if number is None:
        number = evidence.add("M", key, hit_view(hit))
        evidence.item_ids[hit.item.id] = number
    else:
        evidence.link(key, number)


def _kp_page_refs(cache: LectureCache, item: KPScore) -> list[PageRef]:
    """知识点在各讲笔记里标注的课件页，换算成课程资料里的页（按出现顺序去重）。"""
    refs: list[PageRef] = []
    for appearance in item.kp.appearances:
        note = cache.note_kp(appearance.lecture_id, appearance.note_index)
        snapshot = cache.note_pages(appearance.lecture_id)
        for p in note.slide_pages if note else []:
            if 1 <= p <= len(snapshot) and snapshot[p - 1] not in refs:
                refs.append(snapshot[p - 1])
    return refs


def _examples_by_kp(
    library: Library, course: Course, cache: LectureCache, scope: Scope
) -> dict[int, list[tuple[int, int, int]]]:
    """范围内各讲的例题按句子编号归到最近的知识点：{K 编号: [(讲的编号, 讲次, 第几道例题)]}。"""
    memory = CourseMemory(library)
    result: dict[int, list[tuple[int, int, int]]] = {}
    for lecture in library.lectures(course):
        if not scope.has_lecture(lecture.id):
            continue
        notes = cache.notes(lecture.id)
        keys = memory.kp_keys(lecture.id)
        for index, example in enumerate(notes.examples if notes else [], start=1):
            note_index = nearest_kp(example.segment_ids, notes)  # type: ignore[arg-type]
            if note_index in keys:
                result.setdefault(keys[note_index], []).append((lecture.id, lecture.seq, index))
    return result


# ---------- 范围说明与题型统计 ----------


def scope_statements(scoring: Scoring, evidence: Evidence) -> list[dict[str, Any]]:
    """老师在课上说的"要考 / 不考"，以及考试通知里的条目。"""
    statements: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in [*scoring.ranked, *scoring.excluded]:
        for number in evidence.of(item.kp.key, "Q"):
            view = evidence.views[number]
            if view["type"] in ("scope_include", "scope_exclude", "exam_hint") and number not in seen:
                seen.add(number)
                statements.append({"id": number, "include": view["type"] != "scope_exclude", "kp": item.kp.name,
                                   "text": view["quote"], "source": _lecture_source(view)})
        for hit in item.hits:
            if hit.material.kind == "notice" and f"notice-{hit.item.id}" not in seen:
                seen.add(f"notice-{hit.item.id}")
                statements.append({"id": evidence.item_ids.get(hit.item.id, ""), "kp": item.kp.name,
                                   "include": hit.item.item_type != "scope_exclude", "text": hit.item.content_md,
                                   "source": f"「{hit.material.title}」{hit.item.label or f'第 {hit.item.idx} 条'}"})
    return statements


def _lecture_source(view: dict[str, Any]) -> str:
    when = f" {format_ms(view['t'])}" if view.get("t") is not None else ""
    return f"第{view['seq']}讲{when}"


def type_stats(library: Library, course: Course, material_ids: frozenset[int] | None) -> list[dict[str, Any]]:
    """往年真题、模拟题、习题里各题型的数量和分值（所有题目都算，不论是否对应到知识点）。"""
    store = MaterialStore(library)
    counts: Counter[str] = Counter()
    scores: Counter[str] = Counter()
    for material in store.list(course, EXAM_KINDS):
        if material_ids is not None and material.id not in material_ids:
            continue
        for item in store.items(material.id):
            label = ITEM_TYPES.get(item.item_type, "其他")
            counts[label] += 1
            scores[label] += item.score or 0
    return [{"type": label, "count": count, "score": scores[label]} for label, count in counts.most_common()]


# ---------- 给模型看的输入 ----------


def rank_sections(scoring: Scoring, evidence: Evidence, statements: Sequence[dict[str, Any]],
                  stats: Sequence[dict[str, Any]]) -> list[Section]:
    """各模型排名时的输入；超出预算时先精简课件页和例题，再精简资料题目和原话。"""
    kp_lines = [_kp_line(item) for item in scoring.ranked]
    excluded = [f"[K{item.kp.key}] {item.kp.name}（老师或考试通知说不考）" for item in scoring.excluded]
    return [
        Section("课程知识点（按程序参考分从高到低）", [Item(line, line) for line in kp_lines + excluded]),
        *evidence_sections(evidence),
        Section("考试范围说明", [Item(_statement_text(s), _statement_text(s)) for s in statements]),
        Section("题型统计（往年真题、模拟题、习题）", [Item(_stat_text(s), _stat_text(s)) for s in stats]),
    ]


def evidence_sections(
    evidence: Evidence, *, page_trim_rank: int = 1, only: set[str] | None = None,
) -> list[Section]:
    """原话、资料题目、课件页、例题四部分（报告和问答共用）；数字小的部分先精简。

    only 不为空时只输出这些证据编号（多题分支按题/批过滤）；page_trim_rank 只在问答里调整，
    报告保持默认 1，P 行逐字不变。
    """
    return [
        Section("老师原话（已与录音转写核对）", evidence_items(evidence, "Q", _quote_text, only), trim_rank=4),
        Section("资料里的题目", evidence_items(evidence, "M", _item_text, only), trim_rank=3),
        Section("课件页", evidence_items(evidence, "P", _page_text, only), trim_rank=page_trim_rank),
        Section("课堂例题", evidence_items(evidence, "E", _example_text, only), trim_rank=2),
    ]


def _kp_line(item: KPScore) -> str:
    lectures = "、".join(str(seq) for seq in item.lectures)
    taught = f"第{lectures}讲，约 {item.minutes:.0f} 分钟" if lectures else "课上没讲到（只在资料里）"
    chapter = f"｜{item.kp.chapter}" if item.kp.chapter else ""
    types = f"｜适合题型：{'、'.join(item.types)}" if item.types else ""  # 有考试方案时才有
    return f"[K{item.kp.key}] {item.kp.name}{chapter}｜{taught}{types}｜参考分 {item.score:g}"


def evidence_items(
    evidence: Evidence, prefix: str, render: Any, only: set[str] | None = None,
) -> list[Item]:
    """某一类证据给模型看的文字：[编号] 所属知识点 · 内容。only 非空时只保留这些编号。"""
    owners: dict[str, list[int]] = {}
    for key, numbers in evidence.by_kp.items():
        for number in numbers:
            owners.setdefault(number, []).append(key)
    selected = [
        (number, view) for number, view in evidence.views.items()
        if number.startswith(prefix) and (only is None or number in only)
    ]
    items = []
    for index, (number, view) in enumerate(selected):
        keys = "、".join(f"K{key}" for key in owners.get(number, []))
        text = f"[{number}] {keys} · {render(view)}" if keys else f"[{number}] {render(view)}"
        # 同一部分内强度越高越该保留；同强度时证据按相关度从高到低编号，故让较早编号更晚裁剪。
        strength = view.get("strength", 0)
        keep = strength * (len(selected) + 1) + len(selected) - index
        items.append(Item(text, "", keep=keep))
    return items


def _quote_text(view: dict[str, Any]) -> str:
    return f"{view['label']}·强度{view['strength']} · {_lecture_source(view)}：「{view['quote']}」"


def _item_text(view: dict[str, Any]) -> str:
    return f"「{view['title']}」{view['label']}（{view['kind']}·{view['type']}）：{snippet(view['content_md'], 300)}"


def _page_text(view: dict[str, Any]) -> str:
    text = f"{view['label']}：{view['title']}"
    if view.get("content"):
        text += f"｜{view['content']}"
    return text


def _example_text(view: dict[str, Any]) -> str:
    return f"第{view['seq']}讲 {view['title']}：{snippet(view['problem_md'], 200)}"


def _statement_text(statement: dict[str, Any]) -> str:
    kind = "要考" if statement["include"] else "不考"
    return f"- 【{kind}】{statement['source']}（{statement['kp']}）：{snippet(statement['text'], 200)}"


def _stat_text(stat: dict[str, Any]) -> str:
    score = f"，共 {stat['score']:g} 分" if stat["score"] else ""
    return f"- {stat['type']}：{stat['count']} 题{score}"
