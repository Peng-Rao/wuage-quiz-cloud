"""学科判断：正文里提到的其他学科不能让试卷被误拒；AI 不可用时拆不出题标为未完成。"""

import uuid

import httpx
import pytest
from sqlalchemy import delete

from app.ai import status as ai_status
from app.config import get_settings
from app.db import AppMeta, ParseJob, SessionLocal
from app.pipeline import run
from app.pipeline.classify import classify, rule_classify, rule_subject
from app.pipeline.ir import Block, ParsedDocument
from app.schemas import PARSE_STAGES
from app.services import DEMO_SCHOOL

from .llm_fakes import completion, mock_llm

CHEM = "厦门大学附属实验中学2023-2024学年第一学期第二次月考\n1. 下列说法正确的是（ ）\nA. 萃取没有新物质生成，属于物理变化\nB. 钠与水反应\nC. 铁生锈\nD. 蒸馏"
PHYS = "（测试时间：90分钟；满分：100分）\n1. 他是法国的科学家，在物理、化学、数学等方面都有很深的造诣，他是（ ）\nA. 安培\nB. 伏特\nC. 欧姆\nD. 焦耳"


@pytest.mark.parametrize("text,hint,expected", [
    (CHEM, "高一上学期第二次月考化学试卷", ("化学", True)),
    (PHYS, "九年级上学期12月阶段检测物理试卷", ("物理", True)),
    ("福州一中期中考试\n化学试题\n1. 物理变化", "", ("化学", True)),
    ("期中试卷\n1. 物理变化、物理性质与数学", "", ("物理", False)),         # 只在正文出现
    ("九年级物理期中试卷", "九年级化学期中试卷", ("物理", False)),            # 标题与文件名矛盾
    ("中国科学技术大学附属中学期中考试数学试题", "", ("数学", True)),
    ("期中试卷\n1. 计算", "", ("", False)),
])
def test_rule_subject(text, hint, expected):
    assert rule_subject(text, hint) == expected


def test_selected_subject_is_used_without_reliable_evidence():
    assert rule_classify(PHYS, "", "物理").subject == "物理"
    assert rule_classify("九年级 数 学 期中试卷", "", "物理").subject == "数学"  # 标题写明的仍能发现选错


@pytest.fixture
def upstream(monkeypatch):
    s = get_settings()
    for k, v in {"llm_base_url": "https://llm.test/v1", "llm_api_key": "k", "llm_model": "subject-model"}.items():
        monkeypatch.setattr(s, k, v)
    state = {"response": httpx.Response(402, text='{"error": {"message": "refused"}}')}
    mock_llm(monkeypatch, lambda req: state["response"])
    yield state
    with SessionLocal() as db:
        db.execute(delete(ParseJob).where(ParseJob.id.startswith("subj")))
        db.execute(delete(AppMeta).where(AppMeta.key.startswith("ai_status:")))
        db.commit()


async def _run(monkeypatch, text: str, file_name: str, subject: str) -> ParseJob:
    job_id = "subj" + uuid.uuid4().hex[:10]
    with SessionLocal() as s:
        s.add(ParseJob(id=job_id, school_id=DEMO_SCHOOL, file_name=file_name, file_count=1, file_size=1, file_type="pdf",
                       file_keys=[{"key": "uploads/x.pdf", "name": file_name}], options={"subject": subject}, status="queued",
                       stages=[{"stage": x, "status": "pending", "note": None} for x in PARSE_STAGES]))
        s.commit()
    blocks = [Block(seq=i, page=1, bbox=(0, 0, 1, 1), type="text", content=t) for i, t in enumerate(text.splitlines(), 1)]

    async def parse(*a, **k):  # noqa: ANN002, ANN003
        return ParsedDocument(blocks=blocks, page_count=1, pdf=None), "lite", []

    monkeypatch.setattr(run, "parse_with_fallback", parse)
    monkeypatch.setattr(run, "get_store", lambda: type("S", (), {"get": lambda *_: b"", "put": lambda *_: None})())
    monkeypatch.setattr(run, "normalize", lambda files: type("Src", (), {"kind": "pdf", "data": b""})())
    await run.run_job_safely(job_id)
    with SessionLocal() as s:
        return s.get(ParseJob, job_id)


@pytest.mark.parametrize("text,name,subject", [(CHEM, "第二次月考化学试卷.docx", "化学"), (PHYS, "阶段检测.docx", "物理")])
async def test_paper_is_not_rejected_while_ai_is_down(upstream, monkeypatch, text, name, subject):
    job = await _run(monkeypatch, text, name, subject)
    assert job.status == "done", job.error
    assert job.meta["subject"] == subject


async def test_wrong_subject_in_title_is_still_rejected(upstream, monkeypatch):
    job = await _run(monkeypatch, CHEM, "第二次月考化学试卷.docx", "物理")
    assert job.status == "failed" and job.error.startswith("识别学科为化学，与上传学科物理不一致")


async def test_no_questions_is_unfinished_only_while_ai_is_down(upstream, monkeypatch):
    text = "化学试题\n没有题号的内容"
    assert (await _run(monkeypatch, text, "化学.docx", "化学")).error == ai_status.UNFINISHED_ERROR
    upstream["response"] = httpx.Response(500, text="{}")  # 临时故障不算 AI 不可用
    ai_status.record("subject-model", None)
    assert (await _run(monkeypatch, text, "化学.docx", "化学")).error.startswith("未识别到题目")


async def test_selected_subject_fills_in_when_ai_leaves_it_empty(upstream):
    upstream["response"] = completion('{"title":"","subject":""}')
    meta, _ = await classify(PHYS, get_settings(), file_name="阶段检测.docx", scope="物理")
    assert meta.subject == "物理"
    upstream["response"] = completion('{"title":"","subject":"化学"}')
    meta, _ = await classify(PHYS, get_settings(), file_name="阶段检测.docx", scope="物理")
    assert meta.subject == "化学"  # 大模型给出的结论仍然优先
