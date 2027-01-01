"""题库巡检：每天在大模型空闲时段抽查一部分已入库的题，由题目 Agent 复查并修正。

- 时段：AUDIT_START_HOUR–AUDIT_END_HOUR（北京时间）；计费模型按峰谷计价时还要处于闲时（取自 model_price 的高峰时段）。
  每道题开始前都检查，时段结束即停止，其余的留到第二天。
- 范围：每天 AUDIT_DAILY_QUESTIONS 道，先查答案有疑问的，再查识别可靠程度低的；查过的题 AUDIT_INTERVAL_DAYS 天内不再查。
- 修正：排版、AI 给出的答案与讲解可以直接修正。原卷答案和老师审核、修改过的题不替换内容，有疑问时只加提示。
  改动前的内容保存在 agent.original，管理员可以恢复；恢复过的题不再巡检。

由网页服务定时排队（worker.audit_loop），在 Worker 中执行。也可以手动运行：

    uv run python -m app.bank.audit             # 按每日题数巡检一次（只在空闲时段内执行）
    uv run python -m app.bank.audit --limit 5 --now   # 立即巡检 5 道，不受时段限制
"""

import argparse
import asyncio
import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..ai import status as ai_status
from ..config import Settings, get_settings
from ..db import AppMeta, BankQuestion, DraftQuestion, SessionLocal, utcnow
from ..ai.llm import LLMError, describe
from ..pipeline.question_agent import Item, QuestionAgent, Refined, record, write
from ..ai.pricing import BEIJING, cost_sources, is_peak, price_at
from ..ai.usage import attribute

log = logging.getLogger(__name__)

CLAIM_KEY = "audit_claim"
LAST_KEY = "audit_last"


@dataclass
class AuditResult:
    scanned: int = 0
    # 修正了内容的题数、复查后仍有疑问的题数、未完成的题数
    fixed: int = 0
    flagged: int = 0
    failed: int = 0


# ---------------- 时段 ----------------

def in_window(now: datetime, start: int, end: int) -> bool:
    hour = now.astimezone(BEIJING).hour
    return start <= hour < end if start < end else hour >= start or hour < end


def is_idle(settings: Settings, now: datetime | None = None) -> bool:
    """处于设定的时段内，且不是计费模型的高峰时段（没有峰谷价的模型只看时段）。"""
    now = now or utcnow()
    if not in_window(now, settings.audit_start_hour, settings.audit_end_hour):
        return False
    with SessionLocal() as s:
        prices = [price_at(s, "llm", m, now, cost_sources(settings))
                  for m in {settings.llm_model, settings.vision_model} if m]
    return not any(p is not None and p.peak and is_peak(now, p.peak) for p in prices)


def claim(settings: Settings, now: datetime | None = None) -> str | None:
    """今天还没有巡检且现在空闲时占用本次巡检（多个进程只有一个得到），返回日期；否则返回 None。"""
    now = now or utcnow()
    if settings.audit_daily_questions <= 0 or not settings.llm_enabled or not is_idle(settings, now):
        return None
    # 跨零点的时段算作开始那天的巡检
    day = (now.astimezone(BEIJING) - timedelta(hours=settings.audit_start_hour)).date().isoformat()
    try:
        with SessionLocal() as s:
            row = s.scalars(select(AppMeta).where(AppMeta.key == CLAIM_KEY).with_for_update()).first()
            if row is None:
                s.add(AppMeta(key=CLAIM_KEY, value=day))
            elif row.value == day:
                return None
            else:
                row.value = day
            s.commit()
    except IntegrityError:  # 另一个进程同时写入了第一条
        return None
    return day


# ---------------- 选题 ----------------

def pick(s: Session, limit: int, settings: Settings, now: datetime | None = None) -> list[str]:
    due = (now or utcnow()) - timedelta(days=settings.audit_interval_days)
    q = (select(BankQuestion.id).outerjoin(DraftQuestion, DraftQuestion.id == BankQuestion.source_draft_id)
         .where(or_(BankQuestion.audited_at.is_(None), BankQuestion.audited_at < due),
                or_(BankQuestion.agent.is_(None), BankQuestion.agent["restored"].as_string().is_(None)))
         .order_by(BankQuestion.answer_note.is_(None), BankQuestion.audited_at.asc().nulls_first(),
                   DraftQuestion.confidence.asc().nulls_last(), BankQuestion.created_at).limit(limit))
    if not settings.vision_enabled:
        # 看不到配图时无法可靠地复查含图的题
        q = q.where(func.json_array_length(BankQuestion.images) == 0)
    return list(s.scalars(q))


def _load(qid: str) -> tuple[str, dict[str, Any], Item] | None:
    with SessionLocal() as s:
        b = s.get(BankQuestion, qid)
        if b is None:
            return None
        d = s.get(DraftQuestion, b.source_draft_id)
        # 老师编辑过的题置信度为 1（自动识别不会达到），见 api/questions.py、api/bank.py
        touched = "manual" in (b.answer_source, b.analysis_source) or (d is not None and d.confidence >= 1)
        return b.source_job_id, dict(b.meta or {}), Item(
            b.id, b.type, b.score, b.stem, b.material, list(b.options or []), b.answer, b.analysis, list(b.images or []),
            list(d.regions) if d else [], list(d.block_ids) if d else [],
            flags=[b.answer_note] if b.answer_note else [],
            ai_answer=b.answer_source == "ai" and b.reviewed_at is None,
            locked=b.reviewed_at is not None or touched,
            keep_analysis=bool(b.analysis) and (b.reviewed_at is not None or b.analysis_source == "manual"))


# ---------------- 复查 ----------------

def _save(item: Item, out: Refined) -> tuple[bool, bool]:
    """写入题库与来源草稿题，返回 (是否修正了内容, 是否仍有疑问)。"""
    with SessionLocal() as s:
        b = s.get(BankQuestion, item.id, with_for_update=True)
        if b is None:
            return False, False
        b.audited_at = utcnow()
        if (b.stem, b.options, b.answer, b.analysis) != (item.stem, item.options, item.answer, item.analysis):
            s.commit()  # 复查期间老师改过：以老师的为准
            return False, bool(b.answer_note)
        if out.answer is not None and out.answer_source == "ai" and item.answer and not out.verified:
            # 没有把握的新答案不替换原来的，与它配套的讲解也不采用
            out.answer = out.answer_source = out.analysis = None
            out.changes = [c for c in out.changes if c not in ("答案", "讲解")]
        if out.note is None and not out.verified:
            out.note = b.answer_note  # 没能核对答案时保留原来的提示
        d = s.get(DraftQuestion, b.source_draft_id)
        saved = d is not None and d.status == "saved"  # 草稿题另有未保存的修改时不动它
        if out.changes:
            b.agent = record(b, out)
        write(b, out)
        if saved:
            write(d, out)
            d.agent = b.agent
        s.commit()
        return bool(out.changes), out.note is not None


def status() -> dict[str, Any]:
    st = get_settings()
    with SessionLocal() as s:
        row = s.get(AppMeta, LAST_KEY)
    last = json.loads(row.value) if row else {}
    return {"enabled": st.audit_daily_questions > 0 and st.llm_enabled, "daily": st.audit_daily_questions,
            "start_hour": st.audit_start_hour, "end_hour": st.audit_end_hour, "last_at": last.pop("at", None), **last}


async def run_audit(limit: int | None = None, *, anytime: bool = False) -> AuditResult:
    """巡检一批题。anytime 为 True 时不受空闲时段限制（手动运行）。"""
    settings = get_settings()
    total = AuditResult()
    if not settings.llm_enabled:
        log.info("未配置大模型，跳过题库巡检")
        return total
    with SessionLocal() as s:
        ids = pick(s, settings.audit_daily_questions if limit is None else limit, settings)
    sem = asyncio.Semaphore(max(1, settings.agent_concurrency))
    stopped = False

    async def one(qid: str) -> None:
        nonlocal stopped
        async with sem:
            if not stopped and not anytime and not await asyncio.to_thread(is_idle, settings):
                stopped = True
                log.info("空闲时段已结束，其余的题留到下次巡检")
            loaded = None if stopped else await asyncio.to_thread(_load, qid)
            if loaded is None:
                return
            job_id, meta, item = loaded
            attribute(None, meta.get("subject"))
            try:
                out = await QuestionAgent(job_id, item, meta, settings, with_answer=True, audit=True).run()
                fixed, flagged = await asyncio.to_thread(_save, item, out)
            except Exception as e:  # noqa: BLE001 — 单题失败不影响其他题
                log.warning("巡检第 %s 题失败：%s", qid, describe(e), exc_info=not isinstance(e, LLMError))
                total.failed += 1
                if await asyncio.to_thread(ai_status.is_down, settings):
                    stopped = True  # 额度用完：保持未巡检，恢复后再查
                    return
                with SessionLocal() as s:  # 避免每天都卡在同一道题上
                    if (b := s.get(BankQuestion, qid)) is not None:
                        b.audited_at = utcnow()
                        s.commit()
                return
            total.scanned += 1
            total.fixed += fixed
            total.flagged += flagged

    await asyncio.gather(*(one(i) for i in ids))
    with SessionLocal() as s:
        s.merge(AppMeta(key=LAST_KEY, value=json.dumps({"at": utcnow().isoformat(), **asdict(total)})))
        s.commit()
    log.info("题库巡检：检查 %d 题，修正 %d 题，仍有疑问 %d 题，未完成 %d 题", total.scanned, total.fixed, total.flagged,
             total.failed)
    return total


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", type=int, help="巡检题数，默认为 AUDIT_DAILY_QUESTIONS")
    ap.add_argument("--now", action="store_true", help="不受空闲时段限制，立即执行")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    from ..db import init_db
    from ..runtime_settings import sync
    init_db()
    sync()
    asyncio.run(run_audit(args.limit, anytime=args.now))


if __name__ == "__main__":
    main()
