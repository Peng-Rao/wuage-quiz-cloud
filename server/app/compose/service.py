"""AI 组卷入口。

配置了大模型时由组卷 Agent 完成（见 agent.py）；未配置时按关键词匹配知识点、按默认结构由程序组卷。
Agent 中途失败：已组好整份试卷的沿用该试卷，继续对话的保持原试卷不变，否则改用关键词匹配。
"""

import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, defer

from ..ai.llm import LLMError, describe
from ..bank.knowledge_tree import PATH_SEP
from ..bank.library import bank_out
from ..config import Settings, get_settings
from ..db import BankQuestion
from ..schemas import QUESTION_TYPES, ComposeFocus, ComposeItem, ComposeMessage, ComposeRequest, ComposeResult, ComposeSection
from .agent import ComposeAgent
from .blueprint import Blueprint, build_catalog, keyword_blueprint, matches
from .draft import Draft, Pool
from .selection import find_gaps, select_questions

log = logging.getLogger(__name__)

DIFF_WARN = 0.1


def with_model(settings: Settings, model: str | None) -> Settings:
    """改用老师所选的组卷模型；为空时沿用默认模型，不在可选范围内时抛出 ValueError。"""
    if model is None or model == settings.llm_model:
        return settings
    if model not in settings.compose_model_ids:
        raise ValueError("所选模型不可用于 AI 组卷，请重新选择")
    return settings.model_copy(update={"llm_model": model, "llm_extra_body": settings.compose_models[model]})


def load_pool(s: Session, school_id: str, req: ComposeRequest) -> Pool:
    # 候选只需要题干、题型、难度和知识点；大字段只为查看或最终选中的题读取。
    questions = list(s.execute(select(
        BankQuestion.id, BankQuestion.stem, BankQuestion.type, BankQuestion.coef, BankQuestion.knowledge_points,
    ).where(
        BankQuestion.school_id == school_id,
        BankQuestion.meta["stage"].as_string() == req.stage,
        BankQuestion.meta["subject"].as_string() == req.subject,
    ).order_by(BankQuestion.id).execution_options(yield_per=200)))
    if not questions:
        raise ValueError(f"题库中还没有{req.stage}{req.subject}的题目，请先在「试卷解析」中上传试卷并入库")
    s.commit()  # 归还连接：等待大模型期间不占用
    return Pool(questions)


def restore_draft(pool: Pool, prior: dict[str, Any] | None) -> tuple[Draft | None, int]:
    """由组卷记录还原上一次的试卷；返回 (试卷, 已不在题库或无权查看的题数)。"""
    sections, scores, missing = [], {}, 0
    for sec in (prior or {}).get("sections") or []:
        kept = [(pool.by_id[it["id"]], int(it["score"])) for it in sec.get("items") or [] if it["id"] in pool.by_id]
        missing += len(sec.get("items") or []) - len(kept)
        if kept and sec["type"] in QUESTION_TYPES:
            sections.append((sec["type"], [q for q, _ in kept]))
            scores.update((q.id, score) for q, score in kept)
    if not sections:
        return None, missing
    bp = Blueprint(title=prior["title"], total=int(prior["total"]), difficulty=float(prior["difficulty"]),
                   counts={t: len(qs) for t, qs in sections},
                   focus={f.get("path") or f["name"]: int(f["weight"]) for f in prior.get("focus") or []})
    # 缺了题时重新分配分值，保证总分不变
    return Draft(bp, sections, None if missing else scores), missing


def _conversation(messages: list[ComposeMessage]) -> str:
    return "\n".join(f"{'老师' if m.role == 'user' else '你'}：{m.content}" for m in messages)


def _by_keywords(pool: Pool, req: ComposeRequest) -> tuple[Draft, str]:
    # 关键词匹配不受清单长度限制，题数少的知识点也能匹配到
    bp = keyword_blueprint(req, build_catalog(pool.questions, limit=None), pool.available)
    sections = select_questions(pool.questions, bp)
    n = sum(len(qs) for _, qs in sections)
    if n > bp.total:
        raise ValueError(f"总分 {bp.total} 分不足以给 {n} 道题每题至少 1 分，请提高总分或减少题量")
    named = "、".join(k.split(PATH_SEP)[-1] for k in bp.focus)
    return Draft(bp, sections), f"已按您提到的知识点（{named}）和当前设置组卷。" if named else "已按当前设置和默认结构组卷。"


async def compose(s: Session, school_id: str, req: ComposeRequest, *, prior: dict[str, Any] | None = None,
                  on_step: Callable[[str], None] | None = None) -> ComposeResult:
    """prior：继续对话时组卷记录中保存的上一次结果；on_step：每完成一步时通知，用于实时显示进度。"""
    settings = with_model(get_settings(), req.model)
    steps: list[str] = []

    def progress(text: str) -> None:
        steps.append(text)
        if on_step:
            on_step(text)

    pool = load_pool(s, school_id, req)
    notes: list[str] = []
    ai = settings.llm_enabled
    if ai:
        before, missing = restore_draft(pool, prior)
        if missing:
            notes.append(f"上一份试卷中有 {missing} 道题已从题库删除或您已无权查看，已移除")
        agent = ComposeAgent(s, pool, req, settings, _conversation(req.messages), before.copy() if before else None, progress)
        try:
            reply = await agent.run()
            draft = agent.draft
        except LLMError as e:
            log.warning("AI 组卷未完成：%s", describe(e))
            if agent.planned:
                draft, reply = agent.draft, "大模型中途不可用，试卷已按整理好的方案组好，但没有做最后检查，请留意。"
            elif before:
                draft, reply = before, "大模型暂时不可用，这次没有修改试卷，请稍后重试。"
            else:
                draft, text = _by_keywords(pool, req)
                reply, ai = "大模型暂时不可用，" + text, False
    else:
        draft, text = _by_keywords(pool, req)
        reply = "未配置大模型，" + text
    return _result(s, pool, draft, reply, steps, notes, settings.llm_model if ai else None)


def _result(s: Session, pool: Pool, draft: Draft, reply: str, steps: list[str], notes: list[str], model: str | None) -> ComposeResult:
    bp, chosen = draft.bp, draft.questions
    gaps = [*notes, *find_gaps(draft.sections, bp, pool.questions)]
    if not pool.catalog:
        gaps.insert(0, "题库中的题目尚未标注知识点，本次只按题型和难度选题，无法侧重具体知识点")
    actual = draft.actual_difficulty
    if chosen and abs(actual - bp.difficulty) > DIFF_WARN:
        gaps.append(f"实际平均难度 {actual:.2f}，与目标 {bp.difficulty:.2f} 相差较大")
    ids = [q.id for q in chosen]
    full = {q.id: q for q in s.scalars(select(BankQuestion).where(BankQuestion.id.in_(ids))
                                       .options(defer(BankQuestion.embedding)))} if ids else {}
    if len(full) != len(ids):
        raise ValueError("题库内容已变更，请重新组卷")
    return ComposeResult(
        reply=reply, title=bp.title, total=bp.total if chosen else 0, difficulty=bp.difficulty, actual_difficulty=actual,
        sections=[ComposeSection(type=t, score=sum(draft.scores[q.id] for q in qs),
                                 items=[ComposeItem(question=bank_out(full[q.id]), score=draft.scores[q.id]) for q in qs])
                  for t, qs in draft.sections],
        focus=[ComposeFocus(name=k.split(PATH_SEP)[-1], path=k if PATH_SEP in k else None, weight=w,
                            count=sum(1 for q in chosen if matches(q, k)))
               for k, w in sorted(bp.focus.items(), key=lambda x: -x[1])],
        gaps=gaps, steps=steps, ai=model is not None, model=model,
    )
