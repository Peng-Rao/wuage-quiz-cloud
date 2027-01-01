"""选题与赋分的算法。

- 选题：逐题贪心，兼顾重点知识点权重、知识点分散（同一知识点已选的题越多，再选的收益越低）与平均难度接近目标；
- 赋分：按题型基础分值等比缩放，选择、填空同一大题分值相同，解答题按难度分配余下的分数，合计恰好为总分。
"""

from collections import Counter

from ..bank.knowledge_tree import PATH_SEP
from ..bank.similar import DUPLICATE_SCORE, lexical
from ..db import BankQuestion
from ..schemas import QUESTION_TYPES
from .blueprint import Blueprint, kp_key, matches

# 每题基础分值（总分 150 左右的常见结构），按总分等比缩放
BASE_SCORE = {"单选题": 5, "多选题": 6, "填空题": 5, "解答题": 12}
# 平均难度偏离目标的扣分系数（重点知识点收益一般在 0–3 之间）
DIFF_PENALTY = 4.0

Sections = list[tuple[str, list[BankQuestion]]]


def relevant(q: BankQuestion, bp: Blueprint) -> bool:
    """是否与重点知识点相关；没有重点知识点时都算相关。"""
    return not bp.focus or any(matches(q, k) for k in bp.focus)


def allowed(q: BankQuestion, bp: Blueprint) -> bool:
    return not any(matches(q, k) for k in bp.avoid)


def duplicated(q: BankQuestion, others: list[BankQuestion]) -> bool:
    """与已选的题几乎相同。"""
    return any(lexical(q.stem, o.stem) >= DUPLICATE_SCORE for o in others)


def select_questions(questions: list[BankQuestion], bp: Blueprint) -> Sections:
    pool = [q for q in questions if allowed(q, bp)]
    # 每道题覆盖的「主题」：有重点知识点时为命中的重点知识点，否则为题目自身的知识点
    topics: dict[str, dict[str, int]] = {}
    for q in pool:
        if bp.focus:
            topics[q.id] = {k: w for k, w in bp.focus.items() if matches(q, k)}
        else:
            topics[q.id] = {kp_key(k): 1 for k in q.knowledge_points or [] if kp_key(k)}
    covered: Counter[str] = Counter()
    chosen: list[BankQuestion] = []
    sections: Sections = []

    def gain(q: BankQuestion) -> float:
        t = topics[q.id]
        if not t:
            return 0.0 if bp.focus else 0.1
        return sum(w / (1 + covered[k]) for k, w in t.items())

    def value(q: BankQuestion) -> tuple[bool, float, str]:
        avg = (sum(c.coef for c in chosen) + q.coef) / (len(chosen) + 1)
        # 有重点知识点时，相关的题用完之前不选无关的题
        return bool(topics[q.id]) or not bp.focus, gain(q) - DIFF_PENALTY * abs(avg - bp.difficulty), q.id

    for qtype in QUESTION_TYPES:
        want = bp.counts.get(qtype, 0)
        cands = sorted((q for q in pool if q.type == qtype), key=lambda q: q.id) if want else []
        picked: list[BankQuestion] = []
        while len(picked) < want and cands:
            best = max(cands, key=value)
            cands.remove(best)
            if duplicated(best, chosen):
                continue
            picked.append(best)
            chosen.append(best)
            covered.update(topics[best.id].keys())
        if picked:
            sections.append((qtype, by_difficulty(picked)))
    return sections


def by_difficulty(qs: list[BankQuestion]) -> list[BankQuestion]:
    """大题内由易到难。"""
    return sorted(qs, key=lambda q: (q.coef, q.id))


def find_gaps(sections: Sections, bp: Blueprint, questions: list[BankQuestion]) -> list[str]:
    """题库不足造成的缺口，向老师说明。"""
    gaps: list[str] = []
    picked = dict(sections)
    for qtype, want in bp.counts.items():
        qs = picked.get(qtype, [])
        if len(qs) < want:
            gaps.append(f"{qtype}：题库中可用的题只有 {len(qs)} 道，少于要求的 {want} 道")
        off = sum(1 for q in qs if not relevant(q, bp))
        if off and sum(1 for q in questions if q.type == qtype and allowed(q, bp) and relevant(q, bp)) < len(qs):
            gaps.append(f"{qtype}：与重点知识点相关的题不足，有 {off} 道从其他知识点补充")
    chosen = [q for _, qs in sections for q in qs]
    missed = [k.split(PATH_SEP)[-1] for k in bp.focus if not any(matches(q, k) for q in chosen)]
    if missed:
        gaps.append("以下重点知识点没有选到题：" + "、".join(missed))
    return gaps


def apportion(weights: list[float], amount: int) -> list[int]:
    """把 amount 分按权重分给各项，每项至少 1 分，合计恰好为 amount（最大余数法）。"""
    n = len(weights)
    if amount < n:
        raise ValueError(f"总分 {amount} 分不足以给 {n} 道题每题至少 1 分")
    extra, total_w = amount - n, sum(weights) or 1
    raw = [extra * w / total_w for w in weights]
    out = [int(x) for x in raw]
    for i in sorted(range(n), key=lambda i: (out[i] - raw[i], i))[: extra - sum(out)]:
        out[i] += 1
    return [x + 1 for x in out]


def _weight(q: BankQuestion) -> float:
    base = BASE_SCORE.get(q.type, 5)
    return base * (0.8 + 0.5 * q.coef) if q.type == "解答题" else base


def assign_scores(sections: Sections, total: int) -> dict[str, int]:
    """选择、填空等同一大题每题分值相同；余下的分数按难度分给解答题（没有解答题时分给最后一个大题）。"""
    items = [q for _, qs in sections for q in qs]
    if not items:
        return {}
    flexible_type = "解答题" if any(t == "解答题" for t, _ in sections) else sections[-1][0]
    factor = total / sum(_weight(q) for q in items)
    scores: dict[str, int] = {}
    for qtype, qs in sections:
        if qtype != flexible_type:
            each = max(1, round(BASE_SCORE.get(qtype, 5) * factor))
            scores.update((q.id, each) for q in qs)
    flexible = next(qs for t, qs in sections if t == flexible_type)
    rest = total - sum(scores.values())
    if rest < len(flexible):  # 固定分值的大题已占满，全部按权重分配
        return dict(zip((q.id for q in items), apportion([_weight(q) for q in items], total)))
    scores.update(zip((q.id for q in flexible), apportion([_weight(q) for q in flexible], rest)))
    return scores
