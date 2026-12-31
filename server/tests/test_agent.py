"""Agent 循环、题目 Agent、审卷 Agent 与解析流水线中的 agent 阶段。"""

import json

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import select

from app.config import get_settings
from app.db import AiUsage, BankQuestion, DraftQuestion, ParseJob, SessionLocal
from app.pipeline.agent import AgentError, Tool, ToolResult, run_agent
from app.pipeline.question_agent import Item, QuestionAgent, apply, restore
from app.pipeline.segment import Unit, _from_groups, rule_segment
from app.pipeline.structure_agent import issues, reviewer

from .fixtures import make_exam_pdf
from .llm_fakes import completion, mock_llm, tool_call
from .test_api import client, upload, wait_done  # noqa: F401

ANALYSIS = "【分析】移项后系数化为 1。\n【详解】$3x=15$，所以 $x=5$，故选 C。\n【易错】移项要变号。"
STEM = "已知 3x + 5 = 20，则 x 的值是（ ）"


@pytest.fixture
def ai(monkeypatch):
    for k, v in {"llm_base_url": "https://llm.test/v1", "llm_api_key": "k", "llm_model": "agent-model"}.items():
        monkeypatch.setattr(get_settings(), k, v)


def script(monkeypatch, *replies, seen=None):  # noqa: ANN001, ANN002
    """依次返回预设的回复；answer() 只用于独立作答（与 Agent 同时进行，次序不定），其余用于 Agent。"""
    queue = list(replies)

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        check = "独立解答" in body["messages"][0]["content"]
        if seen is not None and not check:
            seen.append(body)
        return queue.pop(next(i for i, r in enumerate(queue) if (b'"answer\\"' in r.content and b"tool_calls" not in r.content) == check))

    mock_llm(monkeypatch, handler)
    return queue


class Add(BaseModel):
    a: int
    b: int


class Done(BaseModel):
    text: str = ""


def tools(accept=lambda text, last: True):  # noqa: ANN001
    async def add(args, _):  # noqa: ANN001
        return ToolResult(str(args.a + args.b))

    async def done(args, last):  # noqa: ANN001
        return ToolResult("", final=args.text) if accept(args.text, last) else ToolResult("不合格")

    return [Tool("add", "加法", Add, add), Tool("done", "提交", Done, done, final=True)]


# ---------------- 循环 ----------------

async def test_loop_feeds_tool_results_back(ai, monkeypatch):
    seen: list[dict] = []
    script(monkeypatch, tool_call("add", {"a": 2, "b": 3}), tool_call("done", {"text": "5"}), seen=seen)
    run = await run_agent("系统", "算", tools(), get_settings(), purpose="agent", max_steps=5)
    assert (run.result, run.steps, run.trace) == ("5", 2, ["add", "done"])
    assert seen[1]["messages"][-1]["role"] == "tool" and seen[1]["messages"][-1]["content"] == "5"
    assert {t["function"]["name"] for t in seen[0]["tools"]} == {"add", "done"}


async def test_rejected_submission_is_retried_and_last_step_only_offers_submit(ai, monkeypatch):
    seen: list[dict] = []
    script(monkeypatch, *[tool_call("done", {"text": "差"})] * 3, seen=seen)
    run = await run_agent("系统", "写", tools(lambda t, last: last), get_settings(), purpose="agent", max_steps=3)
    assert run.steps == 3
    assert [t["function"]["name"] for t in seen[2]["tools"]] == ["done"]


async def test_bad_arguments_and_unknown_tools_are_reported(ai, monkeypatch):
    seen: list[dict] = []
    script(monkeypatch, tool_call("add", {"a": "x"}), tool_call("nope", {}), tool_call("done", {"text": "好"}), seen=seen)
    assert (await run_agent("系统", "写", tools(), get_settings(), purpose="agent", max_steps=5)).result == "好"
    assert "参数有误" in seen[1]["messages"][-1]["content"] and "没有名为 nope" in seen[2]["messages"][-1]["content"]


async def test_unescaped_latex_arguments_are_repaired(ai, monkeypatch):
    script(monkeypatch, tool_call("done", r'{"text": "$\sqrt{2}$"}'))
    assert (await run_agent("系统", "写", tools(), get_settings(), purpose="agent", max_steps=2)).result == r"$\sqrt{2}$"


async def test_json_text_is_accepted_as_submission(ai, monkeypatch):
    script(monkeypatch, completion('{"text": "直接写"}'))
    assert (await run_agent("系统", "写", tools(), get_settings(), purpose="agent", max_steps=3)).result == "直接写"


async def test_gives_up_when_never_submitted(ai, monkeypatch):
    script(monkeypatch, *[tool_call("add", {"a": 1, "b": 1})] * 3)
    with pytest.raises(AgentError):
        await run_agent("系统", "写", tools(), get_settings(), purpose="agent", max_steps=3)


# ---------------- 题目 Agent ----------------

def item(**kw) -> Item:  # noqa: ANN003
    base = dict(id="q1", type="单选题", score=5, stem=STEM, material=None, options=["3", "4", "5", "6"], answer=None,
                analysis=None, images=[], regions=[], block_ids=[])
    return Item(**{**base, **kw})


def submit(**kw) -> httpx.Response:  # noqa: ANN003
    return tool_call("submit", {"stem": "已知 $3x+5=20$，则 $x$ 的值是（ ）", "answer": "C", "analysis": ANALYSIS, **kw})


def answer(a: str) -> httpx.Response:
    return completion(json.dumps({"answer": a}))


async def refine(it: Item, **kw):  # noqa: ANN003, ANN201
    return await QuestionAgent("j", it, {"subject": "数学"}, get_settings(), with_answer=True, **kw).run()


async def test_question_is_typeset_solved_and_verified(ai, monkeypatch):
    left = script(monkeypatch, submit(), answer("C"))
    out = await refine(item())
    assert out.stem == "已知 $3x+5=20$，则 $x$ 的值是（ ）" and out.options == ["3", "4", "5", "6"]
    assert (out.answer, out.answer_source, out.verified, out.note) == ("C", "ai", True, None)
    assert out.changes == ["排版", "答案", "讲解"] and not left


async def test_changed_numbers_are_sent_back(ai, monkeypatch):
    seen: list[dict] = []
    script(monkeypatch, submit(stem="已知 $3x+5=26$，则 $x$ 的值是（ ）"), submit(), answer("C"), seen=seen)
    out = await refine(item())
    assert "数字或运算符与原文不一致" in seen[1]["messages"][-1]["content"] and "20" in out.stem


async def test_original_layout_is_kept_when_never_faithful(ai, monkeypatch):
    bad = "已知 $3x+5=26$，则 $x$ 的值是（ ）"
    script(monkeypatch, *[submit(stem=bad)] * 3, answer("C"))
    out = await refine(item())
    assert out.stem is None and out.answer == "C" and out.analysis == ANALYSIS


async def test_disagreement_is_challenged_then_noted(ai, monkeypatch):
    left = script(monkeypatch, submit(), answer("B"), submit(), answer("B"))
    out = await refine(item())
    assert not out.verified and "两次作答不一致" in out.note and not left


async def test_figure_options_can_be_named(ai, monkeypatch):
    left = script(monkeypatch, submit(stem="", options=["图 A", "图 B", "图 C", "图 D"]), answer("C"))
    out = await refine(item(options=["", "", "", ""]))
    assert out.options == ["图 A", "图 B", "图 C", "图 D"] and out.verified and not left


async def test_time_limit_forces_submission(ai, monkeypatch):
    seen: list[dict] = []
    script(monkeypatch, tool_call("done", {"text": "好"}), seen=seen)
    run = await run_agent("系统", "写", tools(), get_settings(), purpose="agent", max_steps=5, time_limit=-1)
    assert run.result == "好" and [t["function"]["name"] for t in seen[0]["tools"]] == ["done"]


async def test_paper_answer_is_never_replaced(ai, monkeypatch):
    script(monkeypatch, submit(answer="C", paper_answer="disagree", problem="代入验证为 5"), answer("C"))
    out = await refine(item(answer="B"))
    assert out.answer is None and "与原卷答案不一致" in out.note and not out.verified
    # 独立作答支持原卷答案时，请 Agent 重新检查，改为一致
    script(monkeypatch, submit(answer="C", paper_answer="disagree"), answer("B"), submit(answer="B", paper_answer="agree"))
    out = await refine(item(answer="B"))
    assert out.answer is None and out.verified and out.note is None


async def test_audit_keeps_good_analysis_and_teacher_content(ai, monkeypatch):
    seen: list[dict] = []
    script(monkeypatch, submit(stem="", analysis=""), answer("C"), seen=seen)
    out = await refine(item(answer="C", analysis=ANALYSIS, ai_answer=True), audit=True)
    assert out.changes == [] and out.verified
    assert "定期复查" in seen[0]["messages"][0]["content"] and "此前 AI 给出的答案" in seen[0]["messages"][1]["content"]
    # 老师审核过的讲解即使提交了新的也不采用，题型不改
    script(monkeypatch, submit(stem="", type="多选题", paper_answer="agree"))
    out = await refine(item(answer="C", analysis="老师写的", locked=True, keep_analysis=True), audit=True)
    assert out.analysis is None and out.type is None and out.changes == []


def test_apply_and_restore():
    from app.pipeline.question_agent import Refined
    q = DraftQuestion(type="单选题", stem="旧", options=["1", "2"], answer=None, confidence=.7)
    apply(q, Refined(stem="新", options=["1", "2"], answer="A", answer_source="ai", analysis="讲解", verified=True,
                     changes=["排版", "答案", "讲解"]))
    assert (q.stem, q.answer, q.answer_source, q.analysis_source, q.confidence) == ("新", "A", "ai", "ai", .92)
    assert q.agent["verified"] and restore(q)
    assert (q.stem, q.answer, q.analysis) == ("旧", None, None) and not restore(q)


# ---------------- 审卷 Agent ----------------

def _units(*texts: str) -> list[Unit]:
    from app.pipeline.ir import Block
    from app.pipeline.segment import units_from_blocks
    blocks = [Block(i, 1, (0, 0, 1, 1), "paragraph", t) for i, t in enumerate(texts)]
    return units_from_blocks(blocks, [f"b{i}" for i in range(len(blocks))])


async def test_structure_agent_fixes_missing_question(ai, monkeypatch):
    units = _units("1．计算 1+1 = ____.", "2．计算 2+2 = ____.", "3．计算 3+3 = ____.")
    ids = [u.id for u in units]
    groups = [{"type": "填空题", "score": 5, "units": u, "answer_units": []} for u in (ids[:2], ids[2:])]

    def build(gs):  # noqa: ANN001, ANN202
        return _from_groups(gs, units, rule_segment(units, with_answer=True), with_answer=True)

    assert any("没有题号为 2" in x for x in issues(build(groups)))
    script(monkeypatch, tool_call("update_question", {"id": "q1", "units": ["u0"]}),
           tool_call("add_question", {"units": ["u1"]}), tool_call("finish", {"summary": "补上第 2 题"}))
    fixed, note = await reviewer(get_settings(), None)(units, groups, build)
    assert [g["units"] for g in fixed] == [[i] for i in ids] and "补上第 2 题" in note


async def test_structure_agent_changes_that_lose_content_are_dropped(ai, monkeypatch):
    units = _units("1．计算 1+1 = ____.", "3．计算 3+3 = ____.")
    groups = [{"type": "填空题", "score": 5, "units": [u.id], "answer_units": []} for u in units]
    script(monkeypatch, tool_call("delete_question", {"id": "q2"}), tool_call("finish", {}))
    assert await reviewer(get_settings(), None)(units, groups, lambda g: _from_groups(
        g, units, rule_segment(units, with_answer=True), with_answer=True)) is None


# ---------------- 流水线 ----------------

EXAM = [("厦门市 2026—2027 学年七年级上学期数学 Agent 测试卷", 14), ("一、单选题：本题共 1 小题，每小题 5 分，共 5 分。", 10.5),
        ("1．已知 3x + 5 = 20，则 x 的值是（ ）", 10.5), ("A．3    B．4    C．5    D．6", 10.5),
        ("二、填空题：本题共 1 小题，每小题 5 分，共 5 分。", 10.5), ("2．计算：7 + 6 = ________.", 10.5)]


def test_pipeline_refines_and_commits(client, ai, monkeypatch):  # noqa: F811
    s = get_settings()
    for k, v in {"agent_enabled": True, "auto_commit": True}.items():
        monkeypatch.setattr(s, k, v)

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        system, user = body["messages"][0]["content"], body["messages"][1]["content"]
        if body.get("tools"):
            if "3x" in user:
                return submit()
            return tool_call("submit", {"answer": "13", "analysis": "【分析】直接相加即可求得结果。\n【详解】$7+6=13$。"})
        if "独立解答" in system:
            return answer("C" if "3x" in user else "13")
        if "结构化助手" in system:  # 拆题：按题号取单元
            units = json.loads(user[user.index("["):user.rindex("]") + 1])
            ids = {k: next(u["id"] for u in units if k in u["t"]) for k in ("1．", "A．3", "2．计算")}
            return completion(json.dumps({"questions": [
                {"no": 1, "type": "单选题", "score": 5, "units": list(dict.fromkeys([ids["1．"], ids["A．3"]]))},
                {"no": 2, "type": "填空题", "score": 5, "units": [ids["2．计算"]]}]}))
        return completion("{}")

    mock_llm(monkeypatch, handler)
    key = upload(client, "Agent 测试.pdf", make_exam_pdf(EXAM))
    job = wait_done(client, client.post("/api/parse-jobs", json={
        "fileKeys": [key], "fileNames": ["Agent 测试.pdf"], "options": {"knowledge": False, "difficulty": False}}).json()["id"])
    assert job["status"] == "done", job
    stage = next(x for x in job["stages"] if x["stage"] == "agent")
    assert stage["status"] == "done" and stage["note"].startswith("精修 2 题"), job["stages"]
    qs = client.get(f"/api/parse-jobs/{job['id']}/questions").json()
    q1 = next(q for q in qs if "3x" in q["stem"])
    assert q1["answer"] == "C" and q1["analysisSource"] == "ai" and q1["agent"]["verified"]
    assert q1["agent"]["original"]["stem"] != q1["stem"]
    with SessionLocal() as db:
        bank = list(db.scalars(select(BankQuestion).where(BankQuestion.source_job_id == job["id"])))
        assert len(bank) == 2 and all(b.audited_at and b.agent["verified"] for b in bank)
        assert {"agent", "agent_check"} <= set(db.scalars(select(AiUsage.purpose).where(AiUsage.job_id == job["id"])))
    r = client.post(f"/api/draft-questions/{q1['id']}/restore")
    assert r.status_code == 200 and r.json()["answer"] is None and r.json()["status"] == "draft"
    assert client.post(f"/api/draft-questions/{q1['id']}/restore").status_code == 400
    bid = next(b.id for b in bank if b.source_draft_id == q1["id"])
    r = client.post(f"/api/bank/questions/{bid}/restore")
    assert r.status_code == 200 and "$" not in r.json()["stem"]
    with SessionLocal() as db:
        assert db.get(ParseJob, job["id"]).status == "done"
