"""组卷蓝图：知识点清单、各题型题量、重点与回避的知识点、目标难度与总分。

蓝图由组卷 Agent 提出、程序校验；未使用大模型时按老师消息中的关键词生成。
知识点清单取自题库中已有题目的知识点（含各级上级），Agent 只能按编号选择，选中的知识点一定有题。
"""

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from ..bank.knowledge_tree import PATH_SEP
from ..db import BankQuestion
from ..schemas import QUESTION_TYPES, ComposeRequest

DEFAULT_COUNTS = {"单选题": 8, "多选题": 3, "填空题": 3, "解答题": 5}
MAX_QUESTIONS = 40
MAX_PER_TYPE = 20
CATALOG_MAX = 200


@dataclass
class Topic:
    """知识点清单中的一项：题目知识点或其上级。key 为路径（不在知识树中的为名称）。"""

    code: str
    key: str
    name: str
    count: int


@dataclass
class Blueprint:
    title: str
    total: int
    difficulty: float
    counts: dict[str, int]
    focus: dict[str, int] = field(default_factory=dict)  # topic key → 权重
    avoid: set[str] = field(default_factory=set)


def kp_key(k: dict[str, Any]) -> str:
    return (k.get("path") or k.get("name") or "").strip()


def build_catalog(questions: list[BankQuestion], limit: int | None = CATALOG_MAX) -> list[Topic]:
    """题库中出现的知识点及其各级上级（不含最顶层的模块），按题数从多到少，最多 limit 个。"""
    counts: Counter[str] = Counter()
    for q in questions:
        keys: set[str] = set()
        for k in q.knowledge_points or []:
            key = kp_key(k)
            if not key:
                continue
            parts = key.split(PATH_SEP)
            keys.update(PATH_SEP.join(parts[:i]) for i in range(min(2, len(parts)), len(parts) + 1))
        counts.update(keys)
    top = sorted(counts.items(), key=lambda x: (-x[1], x[0]))[:limit]
    return [Topic(code=f"k{i}", key=key, name=key.split(PATH_SEP)[-1], count=n) for i, (key, n) in enumerate(top, 1)]


def matches(q: BankQuestion, key: str) -> bool:
    return any((k2 := kp_key(k)) == key or k2.startswith(key + PATH_SEP) for k in q.knowledge_points or [])


def default_counts(available: Counter[str], total: int) -> dict[str, int]:
    scale = min(1.0, max(0.4, total / 120))
    return {t: min(available[t], max(1, round(n * scale))) for t, n in DEFAULT_COUNTS.items() if available[t]}


def _clamp(v: Any, lo: float, hi: float, default: float) -> float:
    try:
        return min(hi, max(lo, float(v)))
    except (TypeError, ValueError):
        return default


def parse_blueprint(raw: Any, req: ComposeRequest, catalog: list[Topic], available: Counter[str]) -> Blueprint:
    """校验 Agent 提出的蓝图：非法的题型、编号、数值丢弃或截断到合法范围。"""
    raw = raw if isinstance(raw, dict) else {}
    by_code = {t.code: t for t in catalog}
    total = int(_clamp(raw.get("total"), 10, 300, req.total))
    counts: dict[str, int] = {}
    for sec in raw.get("sections") or []:
        if not isinstance(sec, dict) or sec.get("type") not in QUESTION_TYPES or not available[sec["type"]]:
            continue
        n = int(_clamp(sec.get("count"), 0, min(MAX_PER_TYPE, available[sec["type"]]), 0))
        if n:
            counts[sec["type"]] = n
    counts = counts or default_counts(available, total)
    # 超过总题量上限时从后面的题型减
    over = sum(counts.values()) - MAX_QUESTIONS
    for t in reversed(list(counts)):
        if over <= 0:
            break
        cut = min(over, counts[t] - 1)
        counts[t] -= cut
        over -= cut
    focus: dict[str, int] = {}
    for f in raw.get("focus") or []:
        if isinstance(f, dict) and (t := by_code.get(str(f.get("id")))):
            focus[t.key] = int(_clamp(f.get("weight"), 1, 3, 1))
    avoid = {by_code[str(c)].key for c in raw.get("avoid") or [] if str(c) in by_code}
    return Blueprint(
        title=str(raw.get("title") or "").strip()[:40] or f"{req.stage}{req.subject}练习卷",
        total=total, difficulty=round(_clamp(raw.get("difficulty"), 0.1, 0.9, req.difficulty), 2),
        counts=counts, focus=focus, avoid=avoid - set(focus),
    )


def keyword_blueprint(req: ComposeRequest, catalog: list[Topic], available: Counter[str]) -> Blueprint:
    """未使用大模型时：老师消息中出现的知识点名称作为重点，其余按设置与默认结构。"""
    text = "".join(m.content for m in req.messages if m.role == "user")
    focus = {t.key: 2 for t in catalog if len(t.name) >= 2 and t.name in text}
    # 只保留最具体的：上级与下级都被提到时，去掉上级
    focus = {k: w for k, w in focus.items() if not any(o.startswith(k + PATH_SEP) for o in focus)}
    return Blueprint(title=f"{req.stage}{req.subject}练习卷", total=req.total, difficulty=round(req.difficulty, 2),
                     counts=default_counts(available, req.total), focus=focus)
