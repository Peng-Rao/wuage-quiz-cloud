"""候选题库与试卷草稿：Agent 的每次修改都落在草稿上，由程序保证题目来自题库、不重复、总分准确。"""

from collections import Counter

from ..bank.knowledge_tree import PATH_SEP
from ..db import BankQuestion
from ..schemas import QUESTION_TYPES
from .blueprint import MAX_QUESTIONS, Blueprint, Topic, build_catalog, kp_key, matches
from .selection import Sections, allowed, assign_scores, by_difficulty, duplicated, relevant

STEM_CHARS = 90
# 候选清单的难度与目标最多相差多少
SPREAD = 0.3


def brief(q: BankQuestion, chars: int = STEM_CHARS) -> str:
    """一行摘要：难度、知识点、题干开头。"""
    kps = "、".join(key.split(PATH_SEP)[-1] for k in (q.knowledge_points or [])[:3] if (key := kp_key(k))) or "未标注"
    stem = " ".join((q.stem or "").split())
    return f"难度 {q.coef:.2f}｜{kps}｜{stem[:chars]}{'…' if len(stem) > chars else ''}"


class Pool:
    """本次可用的题。Agent 看到的是短编号（q1、q2…），不会写错或编造题库中的长编号。"""

    def __init__(self, questions: list[BankQuestion]):
        self.questions = questions
        self.available = Counter(q.type for q in questions)
        self.catalog: list[Topic] = build_catalog(questions)
        self.by_id = {q.id: q for q in questions}
        self._codes = {q.id: f"q{i}" for i, q in enumerate(questions, 1)}
        self._by_code = {c: self.by_id[i] for i, c in self._codes.items()}

    def code(self, q: BankQuestion) -> str:
        return self._codes[q.id]

    def get(self, code: str) -> BankQuestion:
        q = self._by_code.get(str(code).strip().lower())
        if q is None:
            raise ValueError(f"没有编号为 {code} 的题，只能使用检索结果或候选清单中的编号")
        return q

    def line(self, q: BankQuestion, chars: int = STEM_CHARS) -> str:
        return f"{self.code(q)}｜{brief(q, chars)}"

    def _topic_key(self, text: str) -> str:
        return next((t.key for t in self.catalog if text in (t.code, t.key)), text)

    def find(self, *, qtype: str | None = None, knowledge: str = "", low: float = 0.0, high: float = 1.0, keyword: str = "",
             exclude: set[str] = frozenset(), target: float | None = None, limit: int = 12) -> tuple[list[BankQuestion], int]:
        """按条件检索，难度最接近 target 的在前；返回 (前 limit 道, 总数)。"""
        key = self._topic_key(knowledge.strip())
        words = keyword.split()
        found = [
            q for q in self.questions
            if q.id not in exclude and (not qtype or q.type == qtype) and low <= q.coef <= high
            and (not key or matches(q, key) or any(key in kp_key(k) for k in q.knowledge_points or []))
            and all(w in q.stem for w in words)
        ]
        mid = target if target is not None else (low + high) / 2
        return sorted(found, key=lambda q: (abs(q.coef - mid), q.id))[:limit], len(found)

    def shortlist(self, bp: Blueprint, qtype: str, first: list[BankQuestion], limit: int) -> list[BankQuestion]:
        """某一大题的候选清单：程序初选的题，加上与重点相关的题。难度档与知识点轮流取：程序初选偏向目标难度附近，
        清单中要有更易、更难的题，选题 Agent 才能排出梯度，也避免集中在少数知识点。"""
        taken = {q.id for q in first}
        rest = sorted((q for q in self.questions if q.type == qtype and q.id not in taken and allowed(q, bp)
                       and abs(q.coef - bp.difficulty) <= SPREAD),
                      key=lambda q: (abs(q.coef - bp.difficulty), q.id))
        seen: Counter[str] = Counter(kp_key(k) for q in first for k in (q.knowledge_points or [])[:1])
        bands: Counter[int] = Counter()
        pool = {True: [q for q in rest if relevant(q, bp)], False: [q for q in rest if not relevant(q, bp)]}
        out = list(first)
        for group in (pool[True], pool[False]):
            group = group[:limit * 20] if len(group) > limit * 20 else group
            while group and len(out) < limit:
                best = min(group, key=lambda q: (bands[self._band(q, bp)], seen[self._topic(q)]))
                group.remove(best)
                out.append(best)
                bands[self._band(best, bp)] += 1
                seen[self._topic(best)] += 1
        return out

    @staticmethod
    def _topic(q: BankQuestion) -> str:
        return next((kp_key(k) for k in q.knowledge_points or []), "")

    @staticmethod
    def _band(q: BankQuestion, bp: Blueprint) -> int:
        """相对目标的难度档，每 0.1 一档。"""
        return round((q.coef - bp.difficulty) / 0.1)


class Draft:
    def __init__(self, bp: Blueprint, sections: Sections, scores: dict[str, int] | None = None):
        self.bp = bp
        self.sections = [(t, list(qs)) for t, qs in sections]
        self.scores = dict(scores) if scores is not None else assign_scores(self.sections, bp.total)

    def copy(self) -> "Draft":
        bp = Blueprint(self.bp.title, self.bp.total, self.bp.difficulty, dict(self.bp.counts), dict(self.bp.focus), set(self.bp.avoid))
        return Draft(bp, self.sections, self.scores)

    @property
    def questions(self) -> list[BankQuestion]:
        return [q for _, qs in self.sections for q in qs]

    @property
    def actual_difficulty(self) -> float:
        """按分值加权的平均难度。"""
        total = sum(self.scores.values())
        return round(sum(q.coef * self.scores[q.id] for q in self.questions) / total, 2) if total else 0.0

    def at(self, no: int) -> BankQuestion:
        qs = self.questions
        if not 1 <= no <= len(qs):
            raise ValueError(f"没有第 {no} 题，试卷共 {len(qs)} 题")
        return qs[no - 1]

    def table(self, pool: Pool) -> str:
        lines = [f"《{self.bp.title}》共 {len(self.questions)} 题，总分 {self.bp.total}，"
                 f"实际平均难度 {self.actual_difficulty:.2f}（目标 {self.bp.difficulty:.2f}）"]
        no = 0
        for qtype, qs in self.sections:
            lines.append(f"【{qtype}】{len(qs)} 题，{sum(self.scores[q.id] for q in qs)} 分")
            for q in qs:
                no += 1
                lines.append(f"第 {no} 题（{self.scores[q.id]} 分）{pool.line(q, 60)}")
        return "\n".join(lines)

    def _check_new(self, q: BankQuestion, others: list[BankQuestion]) -> None:
        if any(o.id == q.id for o in others):
            raise ValueError("这道题已经在试卷中")
        if duplicated(q, others):
            raise ValueError("这道题与试卷中的另一道题几乎相同，请换一道")

    def replace(self, no: int, q: BankQuestion) -> BankQuestion:
        """换题：题号与分值不变，返回被换下的题。"""
        old = self.at(no)
        if q.type != old.type:
            raise ValueError(f"第 {no} 题是{old.type}，不能换成{q.type}")
        self._check_new(q, [o for o in self.questions if o.id != old.id])
        for _, qs in self.sections:
            if old in qs:
                qs[qs.index(old)] = q
        self.scores[q.id] = self.scores.pop(old.id)
        return old

    def add(self, new: list[BankQuestion]) -> None:
        if len(self.questions) + len(new) > MAX_QUESTIONS:
            raise ValueError(f"试卷最多 {MAX_QUESTIONS} 题")
        work = self.copy()
        for q in new:
            work._check_new(q, work.questions)
            by_type = dict(work.sections)
            by_type[q.type] = by_difficulty([*by_type.get(q.type, []), q])
            work.sections = [(t, by_type[t]) for t in QUESTION_TYPES if t in by_type]
        self._adopt(work.sections)

    def remove(self, nos: list[int]) -> None:
        gone = {self.at(no).id for no in nos}
        sections = [(t, [q for q in qs if q.id not in gone]) for t, qs in self.sections]
        sections = [(t, qs) for t, qs in sections if qs]
        if not sections:
            raise ValueError("不能删除全部题目")
        self._adopt(sections)

    def _adopt(self, sections: Sections) -> None:
        self._check_total(sections, self.bp.total)
        self.sections = sections
        self.scores = assign_scores(sections, self.bp.total)
        self.bp.counts = {t: len(qs) for t, qs in sections}

    @staticmethod
    def _check_total(sections: Sections, total: int) -> None:
        n = sum(len(qs) for _, qs in sections)
        if total < n:
            raise ValueError(f"总分 {total} 分不足以给 {n} 道题每题至少 1 分，请提高总分或减少题量")

    def set_scores(self, fixed: dict[int, int], total: int | None = None) -> None:
        """指定部分题的分值和（或）总分，其余题按题型与难度重新分配，合计恰好为总分。"""
        total = total or self.bp.total
        given = {self.at(no).id: score for no, score in fixed.items()}
        rest = [(t, [q for q in qs if q.id not in given]) for t, qs in self.sections]
        rest = [(t, qs) for t, qs in rest if qs]
        left = total - sum(given.values())
        n = sum(len(qs) for _, qs in rest)
        if not rest and left:
            raise ValueError(f"各题分值合计 {total - left} 分，与总分 {total} 分不一致")
        if left < n:
            raise ValueError(f"指定的分值合计 {total - left} 分，总分 {total} 分中余下的不足以给其他 {n} 道题每题至少 1 分")
        self.scores = {**given, **(assign_scores(rest, left) if rest else {})}
        self.bp.total = total
