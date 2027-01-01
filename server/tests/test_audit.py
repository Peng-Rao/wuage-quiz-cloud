"""题库巡检：时段、选题、修正与保护。"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select

from app import audit
from app.config import get_settings
from app.db import AppMeta, BankQuestion, DraftQuestion, ModelPrice, ParseJob, SessionLocal, utcnow
from app.pipeline.llm import LLMError
from app.pipeline.question_agent import Refined

from .test_api import client  # noqa: F401

NIGHT = datetime(2026, 12, 30, 18, 0, tzinfo=UTC)  # 北京时间 31 日（周四）2:00
MODEL = "audit-model"


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    s = get_settings()
    for k, v in {"llm_base_url": "https://llm.test/v1", "llm_api_key": "k", "llm_model": MODEL,
                 "audit_daily_questions": 10, "audit_start_hour": 0, "audit_end_hour": 7}.items():
        monkeypatch.setattr(s, k, v)
    with SessionLocal() as db:
        db.execute(delete(BankQuestion))
        db.execute(delete(AppMeta).where(AppMeta.key.in_([audit.CLAIM_KEY, audit.LAST_KEY])))
        db.execute(delete(ModelPrice).where(ModelPrice.model == MODEL))
        db.merge(ParseJob(id="auditjob", school_id="demo", file_name="巡检.docx", file_count=1, file_size=1, file_type="docx",
                          file_keys=[], options={}, status="done", progress=100, stages=[], warnings=[]))
        db.commit()
    yield
    with SessionLocal() as db:
        db.execute(delete(BankQuestion).where(BankQuestion.source_job_id == "auditjob"))
        db.execute(delete(DraftQuestion).where(DraftQuestion.job_id == "auditjob"))
        db.execute(delete(ParseJob).where(ParseJob.id == "auditjob"))
        db.commit()


def add(confidence=.9, draft_status="saved", **kw) -> str:  # noqa: ANN001, ANN003
    qid = uuid.uuid4().hex[:12]
    base = dict(type="单选题", score=5, stem="题干", options=["1", "2"], answer="A", answer_source="ai", coef=.5,
                knowledge_points=[], images=[])
    base.update(kw)
    with SessionLocal() as db:
        db.add(BankQuestion(id="b" + qid, school_id="demo", source_job_id="auditjob", source_draft_id="q" + qid, **base))
        draft = {k: v for k, v in base.items() if k not in ("audited_at", "reviewed_at")}
        db.add(DraftQuestion(id="q" + qid, job_id="auditjob", no=1, page=1, confidence=confidence, status=draft_status, **draft))
        db.commit()
    return "b" + qid


def get(bid: str) -> BankQuestion:
    with SessionLocal() as db:
        return db.get(BankQuestion, bid)


def agent(monkeypatch, result):  # noqa: ANN001
    items = []

    class Fake:
        def __init__(self, job_id, item, meta, settings, *, with_answer, audit):  # noqa: ANN001
            self.item = item
            items.append(item)

        async def run(self):  # noqa: ANN202
            out = result(self.item) if callable(result) else result
            if isinstance(out, Exception):
                raise out
            return out

    monkeypatch.setattr(audit, "QuestionAgent", Fake)
    return items


@pytest.mark.parametrize("hour,start,end,ok", [(2, 0, 7, True), (7, 0, 7, False), (23, 22, 6, True), (5, 22, 6, True),
                                               (12, 22, 6, False)])
def test_window(hour, start, end, ok):
    assert audit.in_window(datetime(2026, 12, 31, hour, tzinfo=audit.BEIJING), start, end) is ok


def test_peak_hours_are_avoided_even_inside_the_window(monkeypatch):
    monkeypatch.setattr(get_settings(), "audit_end_hour", 24)
    noon = datetime(2026, 12, 31, 10, tzinfo=audit.BEIJING)
    assert audit.is_idle(get_settings(), noon)
    monkeypatch.setattr(audit, "price_at", lambda *a: type("P", (), {"peak": {"ranges": [[9, 12]], "weekdays_only": True}}))
    assert not audit.is_idle(get_settings(), noon) and audit.is_idle(get_settings(), noon + timedelta(hours=3))


def test_claim_once_a_day(monkeypatch):
    s = get_settings()
    assert audit.claim(s, NIGHT + timedelta(hours=8)) is None  # 白天
    assert audit.claim(s, NIGHT) == "2026-12-31" and audit.claim(s, NIGHT + timedelta(hours=1)) is None
    assert audit.claim(s, NIGHT + timedelta(days=1)) == "2027-01-01"
    monkeypatch.setattr(s, "audit_daily_questions", 0)
    assert audit.claim(s, NIGHT + timedelta(days=2)) is None


def test_pick_order_and_interval():
    now = utcnow()
    add(audited_at=now - timedelta(days=5))
    old = add(audited_at=now - timedelta(days=100))
    low, high = add(confidence=.5), add(confidence=.95)
    noted = add(answer_note="答案存疑")
    add(agent={"restored": True})
    add(images=["jobs/x/blocks/1.png"])  # 没有看图模型
    with SessionLocal() as db:
        assert audit.pick(db, 10, get_settings()) == [noted, low, high, old]
        assert audit.pick(db, 1, get_settings()) == [noted]


async def test_fix_is_saved_to_bank_and_draft(monkeypatch):
    bid = add(answer_note="存疑")
    agent(monkeypatch, Refined(answer="B", answer_source="ai", analysis="新讲解", verified=True, changes=["答案", "讲解"]))
    r = await audit.run_audit(anytime=True)
    assert (r.scanned, r.fixed, r.flagged, r.failed) == (1, 1, 0, 0)
    b = get(bid)
    assert (b.answer, b.analysis, b.answer_note) == ("B", "新讲解", None) and b.audited_at
    assert b.agent["original"]["answer"] == "A"
    with SessionLocal() as db:
        assert db.get(DraftQuestion, b.source_draft_id).answer == "B"
    st = audit.status()
    assert st["enabled"] and st["fixed"] == 1 and st["last_at"]
    assert (await audit.run_audit(anytime=True)).scanned == 0  # 间隔内不重复检查


async def test_unverified_answer_does_not_replace_the_old_one(monkeypatch):
    bid = add()
    agent(monkeypatch, Refined(answer="B", answer_source="ai", analysis="新讲解", note="两次作答不一致",
                               changes=["排版", "答案", "讲解"], stem="新题干", options=["1", "2"]))
    r = await audit.run_audit(anytime=True)
    b = get(bid)
    assert (b.stem, b.answer, b.analysis, b.answer_note) == ("新题干", "A", None, "两次作答不一致") and r.flagged == 1
    assert b.agent["changes"] == ["排版"]


async def test_reviewed_and_edited_questions_are_protected(monkeypatch):
    reviewed = add(reviewed_at=utcnow(), analysis="讲解")
    edited = add(confidence=1, answer_source="paper")
    plain = add()
    seen = agent(monkeypatch, Refined(verified=True))
    await audit.run_audit(anytime=True)
    items = {i.id: i for i in seen}
    assert items[reviewed].locked and items[reviewed].keep_analysis and not items[reviewed].ai_answer
    assert items[edited].locked and not items[edited].ai_answer
    assert not items[plain].locked and items[plain].ai_answer
    assert get(reviewed).reviewed_at


async def test_teacher_edit_during_audit_wins(monkeypatch):
    bid = add()

    def edit(item):  # noqa: ANN001, ANN202
        with SessionLocal() as db:
            db.get(BankQuestion, item.id).answer = "D"
            db.commit()
        return Refined(answer="B", answer_source="ai", verified=True, changes=["答案"])

    agent(monkeypatch, edit)
    assert (await audit.run_audit(anytime=True)).fixed == 0
    assert get(bid).answer == "D"


async def test_stops_when_window_ends_or_ai_is_down(monkeypatch):
    bids = [add(), add()]
    agent(monkeypatch, Refined(verified=True))
    monkeypatch.setattr(audit, "is_idle", lambda s, now=None: False)
    assert (await audit.run_audit()).scanned == 0
    monkeypatch.setattr(get_settings(), "agent_concurrency", 1)
    monkeypatch.setattr(audit.ai_status, "is_down", lambda s: True)
    agent(monkeypatch, LLMError("额度用完"))
    r = await audit.run_audit(anytime=True)
    assert r.failed == 1 and all(get(b).audited_at is None for b in bids)


def test_status_and_restore_api(client):  # noqa: F811
    r = client.get("/api/bank/audit").json()
    assert (r["enabled"], r["daily"], r["startHour"], r["endHour"], r["lastAt"]) == (True, 10, 0, 7, None)
    bid = add(stem="新", agent={"original": {"type": "单选题", "stem": "旧", "options": ["1", "2"], "answer": "B"},
                               "changes": ["排版"], "verified": False})
    assert client.post(f"/api/bank/questions/{bid}/restore").json()["stem"] == "旧"
    with SessionLocal() as db:
        assert audit.pick(db, 10, get_settings()) == []
        assert db.scalar(select(DraftQuestion.stem).where(DraftQuestion.id == get(bid).source_draft_id)) == "旧"
    assert client.post(f"/api/bank/questions/{bid}/restore").status_code == 400
