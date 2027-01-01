"""只有参考答案的文件：不拆成题目，按印刷题号填入对应的原卷。"""

import json
import uuid

import httpx
import pytest
from sqlalchemy import delete, select

from app.config import get_settings
from app.db import DraftQuestion, ParseBlock, ParseJob, SessionLocal
from app.pipeline import answer_sheet, run
from app.ai import llm
from app.pipeline.answer_sheet import Paper, maybe_sheet, name_score, read_sheet
from app.pipeline.ir import Block, ParsedDocument
from app.pipeline.segment import Unit
from app.schemas import PARSE_STAGES
from app.services import DEMO_SCHOOL

from .llm_fakes import completion, mock_llm


def _units(*texts: str) -> list[Unit]:
    return [Unit(f"b{i}", i, 1, "table" if t.startswith("[表]") else "image" if t == "[图]" else "text", t)
            for i, t in enumerate(texts, 1)]


SHEET = ("《九年级物理第九周周练》参考答案", "[表] 题号 1 2 3 答案 C B D", "4. 摩擦起电 向上（2分）",
         "5. 异种电荷相互吸引", "【详解】气球与玻璃摩擦时发生摩擦起电现象。", "6.", "[图]", "7．（1）3V （2）0.8A")
READ = {"answers": [
    {"no": 1, "answer": "A", "units": ["u2"]},  # 表格以规则结果为准
    {"no": 4, "answer": "摩擦起电；向上", "units": ["u3"]}, {"no": 5, "answer": "异种电荷相互吸引", "units": ["u4", "u5"]},
    {"no": 6, "answer": "", "units": ["u6", "u7"]}, {"no": 7, "answer": "（1）3V；（2）0.8A", "units": ["u8"]}]}


@pytest.fixture
def ai(monkeypatch):
    """按提示词返回结果，并记录各步骤的调用次数。"""
    s = get_settings()
    for k, v in {"llm_base_url": "https://llm.test/v1", "llm_api_key": "k", "llm_model": "sheet-model"}.items():
        monkeypatch.setattr(s, k, v)
    state = {"kind": True, "read": READ, "match": {"same": True, "mismatched": []}, "calls": []}

    def handler(req: httpx.Request) -> httpx.Response:
        system = json.loads(req.content)["messages"][0]["content"]
        step = next((k for k, w in (("kind", "answersOnly"), ("read", "提取每道题的答案"), ("match", "是不是同一份试卷"))
                     if w in system), "other")
        state["calls"].append(step)
        if step == "other":
            return httpx.Response(400, text="{}")
        return completion(json.dumps({"answersOnly": state["kind"]} if step == "kind" else state[step], ensure_ascii=False))

    mock_llm(monkeypatch, handler)
    yield state
    with SessionLocal() as db:
        db.execute(delete(ParseJob).where(ParseJob.id.startswith("sheet")))
        db.commit()


def _job(file_name: str, title: str = "", **fields) -> str:  # noqa: ANN003
    job_id = "sheet" + uuid.uuid4().hex[:10]
    with SessionLocal() as s:
        s.add(ParseJob(**{
            "id": job_id, "school_id": DEMO_SCHOOL, "file_name": file_name, "file_count": 1, "file_size": 1,
            "file_type": "docx", "file_keys": [{"key": f"uploads/{job_id}.docx", "name": file_name}], "options": {},
            "status": "done", "meta": {"title": title, "subject": "物理"}, "warnings": [],
            "stages": [{"stage": x, "status": "pending", "note": None} for x in PARSE_STAGES], **fields}))
        s.commit()
    return job_id


# (印刷题号, 题型)；没有第 2 题：拆题漏了，之后系统编号比印刷题号小 1
QUESTIONS = [(1, "单选题"), (3, "单选题"), (4, "填空题"), (5, "解答题"), (6, "解答题"), (7, "解答题")]


def _paper(file_name: str = "九上物理第9周周练试卷.pdf", questions=QUESTIONS, **fields) -> str:  # noqa: ANN001, ANN003
    job_id = _job(file_name, **fields)
    with SessionLocal() as s:
        for i, (no, qtype) in enumerate(questions, 1):
            bid = f"b{job_id}_{i}"
            s.add(ParseBlock(id=bid, job_id=job_id, seq=i, page=1, bbox=[0, 0, 1, 1], type="text", content=f"{no}. 题干"))
            s.add(DraftQuestion(id=f"q{job_id}{i}", job_id=job_id, no=i, type=qtype, score=2, page=1, stem=f"第{no}题题干",
                                options=["甲", "乙", "丙", "丁"] if qtype == "单选题" else [], coef=.5, confidence=.9,
                                knowledge_points=[], block_ids=[bid], regions=[], images=[], status="draft"))
        s.commit()
    return job_id


def _sheet(file_name: str = "九上物理第9周周练-试卷-答案.docx") -> str:
    a = [(1, "C", False), (2, "B", False), (3, "D", False), (4, "摩擦起电；向上", False), (5, "异种电荷相互吸引", False),
         (6, None, True), (7, "（1）3V；（2）0.8A", False)]
    return _job(file_name, answer_sheet={"papers": [], "answers": [
        {"no": n, "answer": t, "analysis": "解析" if n == 5 else None, "image": i} for n, t, i in a]})


def _answers(job_id: str) -> dict[int, str | None]:
    with SessionLocal() as s:
        return {q.no: q.answer for q in s.scalars(select(DraftQuestion).where(DraftQuestion.job_id == job_id))}


# ---------------- 识别 ----------------

@pytest.mark.parametrize("name,head,expected", [
    ("周练-答案.docx", "", True),
    ("初一第一次月考.docx", "考参考答案", True),
    ("期中物理试题(无答案).docx", "", False),
    ("期中（解析版）.docx", "【答案】A", False),
    ("期中.docx", "注意事项：所有答案都必须填在答题卡相应的位置上", False),
])
def test_only_likely_files_are_sent_to_ai(name, head, expected):
    assert maybe_sheet(name, _units("标题", head)) is expected


async def test_read_sheet_uses_rules_and_original_text(ai):
    got = {a["no"]: a for a in await read_sheet(_units(*SHEET), get_settings())}
    assert {n: a["answer"] for n, a in got.items()} == {
        1: "C", 2: "B", 3: "D", 4: "摩擦起电；向上", 5: "异种电荷相互吸引", 6: None, 7: "（1）3V；（2）0.8A"}
    assert "摩擦时发生摩擦起电" in got[5]["analysis"] and got[4]["analysis"] is None
    assert [n for n, a in got.items() if a["image"]] == [6]


async def test_invented_answer_is_replaced_by_original_text(ai):
    ai["read"] = {"answers": [{"no": 5, "answer": "同种电荷相互排斥", "units": ["u4"]}]}
    got = await read_sheet(_units(*SHEET), get_settings())
    assert next(a for a in got if a["no"] == 5)["answer"] == "异种电荷相互吸引"


async def test_compact_choice_answers(ai):
    ai["read"] = {"answers": [{"no": 1, "answer": "A", "units": ["u1"]}]}
    got = await read_sheet(_units("1-5 BCCAC", "41-43 BGC"), get_settings())
    assert [(a["no"], a["answer"]) for a in got] == [(1, "B"), (2, "C"), (3, "C"), (4, "A"), (5, "C"), (41, "B"), (42, "G"), (43, "C")]


@pytest.mark.parametrize("a,b,same", [
    ("九上物理第9周周练-试卷-答案.docx", "九上物理第九周周练试卷.pdf", True),
    ("九上物理第9周周练答案.docx", "九上物理第8周周练.docx", False),
    ("2025-2026学年九年级下学期期中物理答案.docx", "2025-2026学年九年级上学期期中物理.docx", False),
    ("2026年宁德市初三二检物理试题答案.docx", "2026年宁德市九年级二检物理试题.docx", True),
    ("2026年宁德市初三二检物理试题答案.docx", "2025年宁德市初三二检物理试题.docx", False),
])
def test_name_score(a, b, same):
    assert (name_score(Paper("a", a, ""), Paper("b", b, "")) >= answer_sheet.MIN_NAME_SCORE) is same


def test_name_score_ignores_year_format_in_title():
    a = Paper("a", "物理答案.docx", "宁德市2025-2026学年度第二学期九年级质量检测物理试题")
    b = Paper("b", "物理.docx", "宁德市2025-2026学年度第二学期九年级质量检测物理试卷")
    assert name_score(a, b) >= 0.95


# ---------------- 填入原卷 ----------------

@pytest.mark.parametrize("from_sheet", [True, False])
async def test_answers_are_filled_by_printed_number_in_either_order(ai, from_sheet):
    paper, sheet = _paper(), _sheet()
    await answer_sheet.link(sheet if from_sheet else paper, get_settings())
    # 系统编号第 2 题是印刷的第 3 题
    assert _answers(paper) == {1: "C", 2: "D", 3: "摩擦起电；向上", 4: "异种电荷相互吸引", 5: None, 6: "（1）3V；（2）0.8A"}
    with SessionLocal() as s:
        assert s.get(ParseJob, sheet).answer_sheet["papers"] == [
            {"jobId": paper, "fileName": "九上物理第9周周练试卷.pdf", "filled": [1, 3, 4, 5, 7], "mismatched": []}]
        qs = s.scalars(select(DraftQuestion).where(DraftQuestion.job_id == paper)).all()
        assert all(q.status == "draft" for q in qs) and {q.answer_source for q in qs} == {"paper", None}


async def test_existing_answers_are_kept_and_mismatched_skipped(ai):
    paper, sheet = _paper(), _sheet()
    with SessionLocal() as s:
        s.get(DraftQuestion, f"q{paper}1").answer = "A"
        s.get(DraftQuestion, f"q{paper}4").status = "saved"
        s.commit()
    ai["match"] = {"same": True, "mismatched": ["7", 99]}
    await answer_sheet.link(sheet, get_settings())
    assert _answers(paper) == {1: "A", 2: "D", 3: "摩擦起电；向上", 4: None, 5: None, 6: None}


@pytest.mark.parametrize("match", [{"same": False, "mismatched": []}, {"same": True, "mismatched": [1, 3, 4]}])
async def test_different_paper_is_not_filled(ai, match):
    paper, sheet = _paper(), _sheet()
    ai["match"] = match
    await answer_sheet.link(sheet, get_settings())
    assert not any(_answers(paper).values())


@pytest.mark.parametrize("questions", [
    [(n, "解答题") for n in (11, 12, 13)],              # 题号对不上
    [(n, "单选题") for n in (1, 2, 3, 4, 5, 6, 7)],     # 填空题的答案对着选择题
])
async def test_structure_mismatch_is_rejected_without_ai(ai, questions):
    paper, sheet = _paper(questions=questions), _sheet()
    await answer_sheet.link(sheet, get_settings())
    assert not any(_answers(paper).values()) and ai["calls"] == []


async def test_other_subject_and_unfinished_papers_are_ignored(ai):
    a, b = _paper(meta={"subject": "数学"}), _paper(status="running")
    await answer_sheet.link(_sheet(), get_settings())
    assert ai["calls"] == [] and not any({**_answers(a), **_answers(b)}.values())


async def test_ai_failure_does_not_fill_or_raise(ai, monkeypatch):
    paper, sheet = _paper(), _sheet()

    async def fail(*a, **k):  # noqa: ANN002, ANN003
        raise llm.LLMError("超时")

    monkeypatch.setattr(answer_sheet, "structured", fail)
    assert await answer_sheet.link(sheet, get_settings()) == {paper}
    assert not any(_answers(paper).values())


# ---------------- 流水线 ----------------

async def _run(monkeypatch, file_name: str) -> ParseJob:
    job_id = _job(file_name, status="queued", options={"subject": "物理"}, answer_sheet=None)
    blocks = [Block(seq=u.seq, page=1, bbox=(0, 0, 1, 1), type=u.type, content=u.text.removeprefix("[表] ").replace("[图]", ""))
              for u in _units(*SHEET)]

    async def parse(*a, **k):  # noqa: ANN002, ANN003
        return ParsedDocument(blocks=blocks, page_count=1, pdf=None), "docx", []

    monkeypatch.setattr(run, "parse_with_fallback", parse)
    monkeypatch.setattr(run, "get_store", lambda: type("S", (), {"get": lambda *_: b"", "put": lambda *_: None})())
    monkeypatch.setattr(run, "normalize", lambda files: type("Src", (), {"kind": "pdf", "data": b""})())
    await run.run_job_safely(job_id)
    with SessionLocal() as s:
        return s.get(ParseJob, job_id)


async def test_pipeline_makes_no_questions_from_answers(ai, monkeypatch):
    paper = _paper()
    job = await _run(monkeypatch, "九上物理第9周周练-试卷-答案.docx")
    assert job.status == "done", job.error
    assert _answers(job.id) == {} and len(job.answer_sheet["answers"]) == 7
    assert {x["stage"]: (x["status"], x["note"]) for x in job.stages}["segment"] == ("done", "参考答案 · 7 题")
    assert job.answer_sheet["papers"][0]["jobId"] == paper and _answers(paper)[1] == "C"


async def test_paper_with_answers_is_still_segmented(ai, monkeypatch):
    ai["kind"] = False
    job = await _run(monkeypatch, "九上物理第9周周练试题答案.docx")
    assert job.answer_sheet is None and _answers(job.id)
    assert "read" not in ai["calls"]


async def test_ai_answers_are_replaced_by_the_sheet(ai):
    paper, sheet = _paper(), _sheet()
    with SessionLocal() as s:
        q = s.scalars(select(DraftQuestion).where(DraftQuestion.job_id == paper, DraftQuestion.no == 1)).one()
        q.answer, q.answer_source, q.analysis, q.analysis_source, q.answer_note = "A", "ai", "AI 讲解", "ai", "两次不一致"
        s.commit()
        qid = q.id
    await answer_sheet.link(sheet, get_settings())
    with SessionLocal() as s:
        q = s.get(DraftQuestion, qid)
        assert (q.answer, q.answer_source, q.answer_note) == ("C", "paper", None) and q.analysis != "AI 讲解"
