"""AI 组卷：蓝图校验、选题、赋分与接口。题目直接写库，使用其他测试不用的学段学科，结束后删除。"""

import json
import re
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.accounts.auth import hash_password
from app.compose.blueprint import Blueprint
from app.compose.draft import Draft
from app.compose.selection import apportion, assign_scores
from app.config import get_settings
from app.db import BankQuestion, ComposeSession, SessionLocal, User
from app.main import app
from app.services import current_school
from .llm_fakes import mock_llm, post_compose, tool_call

META = {"title": "组卷测试高二生物卷", "stage": "高中", "subject": "生物", "grade": "高二"}
ROOT = "必修"
CELL = f"{ROOT} / 细胞代谢"
KPS = {
    "resp": f"{CELL} / 细胞呼吸",
    "photo": f"{CELL} / 光合作用",
    "gene": f"{ROOT} / 遗传 / 基因的分离定律",
}


def _q(n: int, qtype: str, stem: str, coef: float, kp: str) -> BankQuestion:
    path = KPS[kp]
    return BankQuestion(
        # 编号固定：选题按编号决定先后，随机编号会使结果不稳定
        id=f"composetest{n:03d}", school_id=current_school(), source_job_id="composejob", source_draft_id=uuid.uuid4().hex,
        type=qtype, score=5, stem=stem, options=[], coef=coef, images=[], meta=META,
        knowledge_points=[{"id": "n-" + kp, "name": path.split(" / ")[-1], "path": path, "inTree": True}],
    )


@pytest.fixture(scope="module")
def client():
    # 题干互不相似，避免被当作重复题排除
    words = ["线粒体", "叶绿体", "酶活性", "温度", "氧气浓度", "二氧化碳", "显性性状", "杂交实验", "豌豆", "酵母菌",
             "乳酸", "光照强度", "色素提取", "测交", "孟德尔", "有氧呼吸", "无氧呼吸", "暗反应", "光反应", "基因型"]
    rows, n = [], 0
    for qtype, count, coefs in (("单选题", 6, [0.15 + 0.1 * i for i in range(6)]), ("解答题", 4, [0.3 + 0.15 * i for i in range(4)])):
        for i in range(count):
            for kp in KPS:
                a, b, c = words[n % 20], words[(n * 7 + 3) % 20], words[(n * 13 + 5) % 20]
                rows.append(_q(n, qtype, f"{a}与{b}在{c}条件下的变化规律（{n}）", coefs[i], kp))
                n += 1
    with SessionLocal() as s:
        s.add_all(rows)
        s.commit()
    with TestClient(app) as c:
        assert c.post("/api/auth/login", json={"username": "test-admin", "password": "test-password-123"}).status_code == 200
        yield c
    with SessionLocal() as s:
        s.execute(delete(BankQuestion).where(BankQuestion.source_job_id == "composejob"))
        s.commit()


@pytest.fixture
def agents(monkeypatch):
    """启用大模型。main 为主 Agent 依次的回复（工具名, 参数），参数可以是函数 f(发给它的全部文字)；
    section(题型, 系统提示, 用户消息, 第几步) 为选题 Agent 的回复，默认提交程序初选的题。"""
    s = get_settings()
    monkeypatch.setattr(s, "llm_base_url", "https://llm.test/v1")
    monkeypatch.setattr(s, "llm_api_key", "k")
    monkeypatch.setattr(s, "llm_model", "qwen-test")
    seen: dict = {"main": [], "sections": []}

    def install(main, section=None):
        queue = list(main)
        seen.update(main=[], sections=[])

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            seen["model"], seen["temperature"] = body["model"], body["temperature"]
            msgs = body["messages"]
            system, user = msgs[0]["content"], msgs[1]["content"]
            if m := re.search(r"挑选其中的(.+?)，共", system):
                seen["sections"].append((m.group(1), user))
                out = section and section(m.group(1), system, user, sum(x["role"] == "assistant" for x in msgs))
                return out if isinstance(out, httpx.Response) else tool_call(*(out or ("submit", {"ids": starred(user)})))
            seen["system"], seen["user"] = system, user
            seen["main"].append([str(x.get("content") or "") for x in msgs])
            step = queue.pop(0)
            if isinstance(step, httpx.Response):
                return step
            name, args = step
            return tool_call(name, args("\n".join(seen["main"][-1])) if callable(args) else args)
        mock_llm(monkeypatch, handler)
        return seen
    return install


def starred(user: str) -> list[str]:
    return re.findall(r"^\* (q\d+)｜", user, re.M)


def listed(user: str) -> list[str]:
    return re.findall(r"^(q\d+)｜", user, re.M)


def code_of(system: str, path: str) -> str:
    return re.search(r"^(k\d+)：" + re.escape(path) + "（", system, re.M).group(1)


SUBMIT = ("submit", {"reply": "已按要求组好。"})


def _post(client, text="高二学生，期中复习", **kw):
    body = {"stage": "高中", "subject": "生物", "total": 100, "difficulty": 0.45,
            "messages": [{"role": "user", "content": text}], **kw}
    return post_compose(client, body)


def _ids(res: dict) -> list[str]:
    return [it["question"]["id"] for sec in res["sections"] for it in sec["items"]]


def test_apportion_exact_and_min_one():
    assert apportion([1, 1, 1], 10) in ([4, 3, 3], [3, 4, 3], [3, 3, 4])
    assert sum(apportion([12.3, 15.1, 17.9], 47)) == 47
    assert apportion([5, 1], 2) == [1, 1]
    with pytest.raises(ValueError):
        apportion([1, 1, 1], 2)


def test_assign_scores_uniform_sections_and_exact_total():
    qs = [BankQuestion(id=f"s{i}", type="单选题", coef=0.3) for i in range(8)]
    hard = [BankQuestion(id=f"h{i}", type="解答题", coef=c) for i, c in enumerate([0.4, 0.6, 0.9])]
    for total in (60, 100, 150, 23):
        scores = assign_scores([("单选题", qs), ("解答题", hard)], total)
        assert sum(scores.values()) == total
        assert len({scores[q.id] for q in qs}) == 1  # 同一大题分值相同
    scores = assign_scores([("单选题", qs), ("解答题", hard)], 150)
    assert scores["h2"] >= scores["h0"]  # 越难分值越高
    # 没有解答题：余数由最后一个大题承担，总分仍准确
    fill = [BankQuestion(id=f"f{i}", type="填空题", coef=0.4) for i in range(3)]
    assert sum(assign_scores([("单选题", qs), ("填空题", fill)], 57).values()) == 57


def test_draft_rejects_invalid_edits():
    def q(i, qtype="单选题", stem=None):
        return BankQuestion(id=i, type=qtype, coef=0.4, stem=stem or f"{i * 5}完全不同的题干", knowledge_points=[])

    a, b = q("甲"), q("乙")
    draft = Draft(Blueprint("卷", 20, 0.4, {"单选题": 2}), [("单选题", [a, b])])
    for no, new in ((1, q("丙", "填空题")), (1, b), (1, q("丁", stem=b.stem)), (3, q("戊"))):
        with pytest.raises(ValueError):
            draft.replace(no, new)
    draft.replace(1, q("己"))
    assert [x.id for x in draft.questions] == ["己", "乙"] and sum(draft.scores.values()) == 20
    draft.set_scores({2: 15})
    assert draft.scores == {"己": 5, "乙": 15}
    for fixed, total in (({2: 20}, None), ({1: 5, 2: 5}, None), ({}, 1)):
        with pytest.raises(ValueError):
            draft.set_scores(fixed, total)
    assert draft.bp.total == 20 and sum(draft.scores.values()) == 20
    with pytest.raises(ValueError):
        draft.remove([1, 2])


def test_compose_without_llm_uses_keywords(client):
    r = _post(client, "高二学生，细胞呼吸比较薄弱，期中复习")
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["ai"] is False and "未配置大模型" in res["reply"]
    assert res["total"] == 100 == sum(it["score"] for sec in res["sections"] for it in sec["items"])
    assert sum(sec["score"] for sec in res["sections"]) == 100
    ids = _ids(res)
    assert len(ids) == len(set(ids))
    assert [f["name"] for f in res["focus"]] == ["细胞呼吸"]
    kps = [it["question"]["knowledgePoints"][0]["name"] for sec in res["sections"] for it in sec["items"]]
    # 总分 100 默认 7 道单选、4 道解答；细胞呼吸的单选只有 6 道，全部选入，另 1 道从其他知识点补充并提示
    assert (len(kps), kps.count("细胞呼吸")) == (11, 10)
    assert res["gaps"] == ["单选题：与重点知识点相关的题不足，有 1 道从其他知识点补充"]
    types = [sec["type"] for sec in res["sections"]]
    assert types == ["单选题", "解答题"]
    for sec in res["sections"]:
        coefs = [it["question"]["coef"] for it in sec["items"]]
        assert coefs == sorted(coefs)  # 大题内由易到难


def test_agent_plans_and_sections_pick_in_parallel(client, agents):
    seen = agents([
        ("plan", lambda text: {
            "title": "光合作用专项", "total": 60, "difficulty": 0.3,
            "sections": [{"type": "单选题", "count": 5, "requirement": "以基础题为主"}, {"type": "解答题", "count": 2},
                         {"type": "多选题", "count": 3}],
            "focus": [{"id": code_of(text, KPS["photo"]), "weight": 3}, {"id": "k999", "weight": 2}],
            "avoid": [code_of(text, KPS["gene"])]}),
        ("submit", {"reply": "侧重光合作用，适当降低难度。"}),
    ])
    r = _post(client, "光合作用专项，简单一点，满分 60")
    assert r.status_code == 200, r.text
    res = r.json()
    assert "光合作用（" in seen["system"] and "细胞代谢（" in seen["system"]  # 清单含上级知识点
    assert f"{ROOT}（" not in seen["system"]  # 不含最顶层模块
    assert "总分 100 分" in seen["user"] and "老师：光合作用专项" in seen["user"] and "（还没有）" in seen["user"]
    assert res["ai"] is True and res["title"] == "光合作用专项" and res["reply"].startswith("侧重光合作用")
    assert res["total"] == 60 and res["difficulty"] == 0.3
    # 题库中没有多选题，该题型被忽略；不存在的编号被忽略
    assert [(sec["type"], len(sec["items"])) for sec in res["sections"]] == [("单选题", 5), ("解答题", 2)]
    assert [(f["name"], f["weight"], f["count"]) for f in res["focus"]] == [("光合作用", 3, 7)]
    assert sum(it["score"] for sec in res["sections"] for it in sec["items"]) == 60
    # 每个大题一个选题 Agent，各自收到对本大题的要求
    assert sorted(t for t, _ in seen["sections"]) == ["单选题", "解答题"]
    assert "以基础题为主" in dict(seen["sections"])["单选题"]
    assert res["steps"][0] == "正在理解要求" and any(x.startswith("单选题：已选好 5 道") for x in res["steps"])


def test_section_agent_replaces_initial_picks(client, agents):
    chosen: dict = {}

    def section(qtype, system, user, step):
        if qtype != "单选题":
            return None
        first, others = starred(user), listed(user)
        if step == 0:  # 数量不对：退回重新提交
            return "submit", {"ids": first[:2]}
        chosen["ids"] = [others[0], *first[1:]]
        return "submit", {"ids": chosen["ids"], "note": "换掉了一道"}

    seen = agents([("plan", {"sections": [{"type": "单选题", "count": 4}, {"type": "解答题", "count": 2}]}), SUBMIT], section)
    res = _post(client).json()
    assert [len(sec["items"]) for sec in res["sections"]] == [4, 2]
    table = seen["main"][-1][-1]
    assert all(f"{c}｜" in table for c in chosen["ids"]) and "换掉了一道" in table
    assert any("替换了初选中的 1 道" in x for x in res["steps"])


def test_section_agent_failure_keeps_initial_picks(client, agents):
    agents([("plan", {"sections": [{"type": "单选题", "count": 4}, {"type": "解答题", "count": 2}]}), SUBMIT],
           lambda qtype, *_: httpx.Response(400, json={"error": {"message": "bad"}}) if qtype == "单选题" else None)
    res = _post(client).json()
    assert res["ai"] is True and [len(sec["items"]) for sec in res["sections"]] == [4, 2]
    assert any(x.startswith("单选题：已按程序初选") for x in res["steps"])


def test_compose_avoid_and_gaps(client, agents):
    agents([("plan", lambda text: {
        "sections": [{"type": "解答题", "count": 8}],
        "focus": [{"id": code_of(text, KPS["resp"]), "weight": 2}],
        "avoid": [code_of(text, KPS["gene"])],
    }), SUBMIT])
    res = _post(client, "只要解答题，不考遗传").json()
    kps = {it["question"]["knowledgePoints"][0]["name"] for sec in res["sections"] for it in sec["items"]}
    assert "基因的分离定律" not in kps
    # 细胞呼吸的解答题只有 4 道，其余从光合作用补充
    assert len(_ids(res)) == 8
    assert any("有 4 道从其他知识点补充" in g for g in res["gaps"])


def _follow(client, first: dict, text: str, **kw):
    return post_compose(client, {
        "stage": "高中", "subject": "生物", "total": first["total"], "difficulty": first["difficulty"], "sessionId": first["sessionId"],
        "messages": [{"role": "user", "content": "期中复习"}, {"role": "assistant", "content": first["reply"]},
                     {"role": "user", "content": text}], **kw})


def _first(client, agents) -> dict:
    agents([("plan", {"sections": [{"type": "单选题", "count": 5}, {"type": "解答题", "count": 3}]}), SUBMIT])
    return _post(client).json()


def _scores(res: dict) -> list[int]:
    return [it["score"] for sec in res["sections"] for it in sec["items"]]


def test_follow_up_edits_only_what_is_asked(client, agents):
    first = _first(client, agents)
    seen = agents([
        ("search", {"type": "单选题", "max_difficulty": 0.4}),
        ("replace", lambda text: {"no": 2, "id": listed(text)[-1]}),
        ("set_scores", {"items": [{"no": 8, "score": 30}]}),
        ("submit", {"reply": "第 2 题换成了 q3。"}),  # 说明中出现编号：退回
        ("submit", {"reply": "第 2 题已更换，第 8 题改为 30 分。"}),
    ])
    res = _follow(client, first, "第 2 题换一道，第 8 题 30 分").json()
    assert "第 2 题" in seen["user"] and "老师：第 2 题换一道" in seen["user"]
    before, after = _ids(first), _ids(res)
    assert [i for i, (a, b) in enumerate(zip(before, after), 1) if a != b] == [2]  # 其余题不变，题号不变
    assert _scores(res)[7] == 30 and sum(_scores(res)) == 100
    assert res["reply"] == "第 2 题已更换，第 8 题改为 30 分。" and not seen["sections"]
    assert any(x.startswith("更换第 2 题") for x in res["steps"])
    assert client.get(f"/api/compose/sessions/{first['sessionId']}").json()["result"]["steps"] == res["steps"]


def test_follow_up_add_remove_and_total(client, agents):
    first = _first(client, agents)
    seen = agents([
        ("remove", {"nos": [1, 2]}),
        ("remove", {"nos": [99]}),
        ("search", {"type": "解答题"}),
        ("add", lambda text: {"ids": [listed(text)[-1]]}),
        ("set_scores", {"total": 80}),
        SUBMIT,
    ])
    res = _follow(client, first, "删掉前两题，加一道解答题", total=80).json()
    assert "总分设置改为 80 分" in seen["user"]
    assert "没有第 99 题" in seen["main"][2][-1]
    assert [(sec["type"], len(sec["items"])) for sec in res["sections"]] == [("单选题", 3), ("解答题", 4)]
    assert res["total"] == 80 == sum(_scores(res))
    assert not any("少于要求" in g for g in res["gaps"])


def test_search_reports_wider_range_and_is_limited(client, agents):
    first = _first(client, agents)
    seen = agents([("search", {"type": "单选题", "min_difficulty": 0.9})] * 9 + [SUBMIT])
    res = _follow(client, first, "换一道很难的题").json()
    assert "不限难度时有 13 道" in seen["main"][1][-1] and "检索次数已用完" in seen["main"][-1][-1]
    assert _ids(res) == _ids(first) and not any("检索" in x for x in res["steps"])


def test_follow_up_failure_keeps_paper(client, agents):
    first = _first(client, agents)
    agents([("remove", {"nos": [1]}), httpx.Response(400, json={"error": {"message": "bad"}})])
    res = _follow(client, first, "删掉第 1 题").json()
    assert "没有修改试卷" in res["reply"]
    assert (_ids(res), _scores(res)) == (_ids(first), _scores(first))


def test_failure_after_plan_keeps_planned_paper(client, agents):
    agents([("plan", {"sections": [{"type": "单选题", "count": 3}]}), httpx.Response(400, json={"error": {"message": "bad"}})])
    res = _post(client).json()
    assert res["ai"] is True and len(_ids(res)) == 3 and "没有做最后检查" in res["reply"]


def test_compose_llm_failure_falls_back(client, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "llm_base_url", "https://llm.test/v1")
    monkeypatch.setattr(s, "llm_api_key", "k")
    monkeypatch.setattr(s, "llm_model", "qwen-test")
    mock_llm(monkeypatch, lambda _: httpx.Response(500))
    res = _post(client, "光合作用").json()
    assert res["ai"] is False and res["reply"].startswith("大模型暂时不可用")
    assert res["model"] is None
    assert [f["name"] for f in res["focus"]] == ["光合作用"]


def test_compose_stream_reports_progress(client, agents):
    def lines(**kw):
        body = {"stage": "高中", "subject": "生物", "messages": [{"role": "user", "content": "期中复习"}], **kw}
        with client.stream("POST", "/api/compose/stream", json=body) as r:
            return r.status_code, [json.loads(x) for x in r.iter_lines() if x.strip()]

    agents([("plan", {"sections": [{"type": "单选题", "count": 3}]}), SUBMIT])
    status, events = lines()
    assert status == 200 and [e["type"] for e in events[-2:]] == ["step", "result"]
    result = events[-1]["result"]
    assert [e["text"] for e in events[:-1]] == result["steps"]
    assert client.get(f"/api/compose/sessions/{result['sessionId']}").status_code == 200

    status, events = lines(subject="科学", stage="小学")
    assert events[-1]["type"] == "error" and "还没有小学科学的题目" in events[-1]["message"]
    assert lines(sessionId="missing")[0] == 404


def test_compose_model_selection(client, agents, monkeypatch):
    plan = ("plan", {"sections": [{"type": "单选题", "count": 2}]})
    seen = agents([plan, SUBMIT] * 3)
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_extra_body", {"temperature": 0.2})
    monkeypatch.setattr(settings, "compose_models", {"kimi-test": {"temperature": 1.0}, "qwen-test": {}})
    assert client.get("/api/compose/models").json() == {
        "defaultModel": "qwen-test", "models": ["qwen-test", "kimi-test"],
    }

    selected = _post(client, model="kimi-test")
    assert selected.status_code == 200 and selected.json()["model"] == "kimi-test"
    assert (seen["model"], seen["temperature"]) == ("kimi-test", 1.0)

    assert _post(client, model="not-configured").status_code == 400
    assert seen["model"] == "kimi-test"
    for params in ({}, {"model": "qwen-test"}):
        assert _post(client, **params).json()["model"] == "qwen-test"
        assert (seen["model"], seen["temperature"]) == ("qwen-test", 0.2)


def test_compose_models_without_llm(client):
    assert client.get("/api/compose/models").json() == {"defaultModel": None, "models": []}


def test_compose_without_knowledge_points_warns(client):
    with SessionLocal() as s:
        s.add(BankQuestion(id="c" + uuid.uuid4().hex[:20], school_id=current_school(), source_job_id="composejob",
                           source_draft_id=uuid.uuid4().hex, type="单选题", score=3, stem="未标注知识点的题", options=[],
                           coef=0.4, images=[], knowledge_points=[], meta={**META, "subject": "地理"}))
        s.commit()
    res = _post(client, "侧重地图", subject="地理").json()
    assert len(_ids(res)) == 1 and res["total"] == 100
    assert res["gaps"][0].startswith("题库中的题目尚未标注知识点")


def test_compose_errors(client):
    r = post_compose(client, {"stage": "小学", "subject": "科学", "messages": [{"role": "user", "content": "出卷"}]})
    assert r.status_code == 400 and "还没有小学科学的题目" in r.json()["message"]
    assert post_compose(client, {"stage": "高中", "subject": "生物", "messages": []}).status_code == 422


# ---------------- 组卷记录 ----------------

def _leader_client():
    uid, name = uuid.uuid4().hex, f"bio-{uuid.uuid4().hex[:6]}"
    with SessionLocal() as s:
        s.add(User(id=uid, username=name, display_name="生物组长", role="leader", subjects=["生物"], active=True,
                   password_hash=hash_password("Leader-pass-123")))
        s.commit()
    c = TestClient(app)
    assert c.post("/api/auth/login", json={"username": name, "password": "Leader-pass-123"}).status_code == 200
    return uid, c


def test_compose_sessions_are_saved_and_resumed(client):
    first = _post(client, "高二学生，细胞呼吸比较薄弱，期中复习")
    assert first.status_code == 200, first.text
    sid = first.json()["sessionId"]
    assert sid

    history = [{"role": "user", "content": "高二学生，细胞呼吸比较薄弱，期中复习"},
               {"role": "assistant", "content": first.json()["reply"]},
               {"role": "user", "content": "总分改成 80 分"}]
    second = post_compose(client, {"stage": "高中", "subject": "生物", "total": 80, "difficulty": 0.45,
                                               "messages": history, "sessionId": sid})
    assert second.status_code == 200, second.text
    assert second.json()["sessionId"] == sid

    listed = client.get("/api/compose/sessions", params={"stage": "高中", "subject": "生物"}).json()
    item = next(i for i in listed if i["id"] == sid)
    assert (item["turns"], item["total"], item["questionCount"]) == (2, 80, len(_ids(second.json())))
    assert item["preview"] == "总分改成 80 分"
    assert listed[0]["id"] == sid  # 最近使用的在前
    assert all(i["subject"] == "数学" for i in client.get("/api/compose/sessions", params={"subject": "数学"}).json())

    detail = client.get(f"/api/compose/sessions/{sid}").json()
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant", "user", "assistant"]
    assert detail["messages"][2]["content"] == "总分改成 80 分"
    assert _ids(detail["result"]) == _ids(second.json()) and detail["result"]["sessionId"] == sid
    assert detail["total"] == 80

    r = client.patch(f"/api/compose/sessions/{sid}", json={"title": "高二生物期中复习卷"})
    assert r.status_code == 200 and r.json()["title"] == "高二生物期中复习卷"

    # 题目被删除后：打开记录时不显示并提示
    with SessionLocal() as s:
        row = s.get(ComposeSession, sid)
        result = dict(row.result)
        result["sections"] = [dict(result["sections"][0], items=[*result["sections"][0]["items"], {"id": "gone", "score": 5}]),
                              *result["sections"][1:]]
        row.result = result
        s.commit()
    detail = client.get(f"/api/compose/sessions/{sid}").json()
    assert "1 道题已从题库删除" in detail["result"]["gaps"][0] and "gone" not in _ids(detail["result"])

    assert client.delete(f"/api/compose/sessions/{sid}").status_code == 204
    assert client.get(f"/api/compose/sessions/{sid}").status_code == 404
    assert all(i["id"] != sid for i in client.get("/api/compose/sessions").json())


def test_compose_sessions_are_private_and_removed_with_user(client):
    admin_sid = _post(client).json()["sessionId"]
    uid, leader = _leader_client()
    assert all(i["id"] != admin_sid for i in leader.get("/api/compose/sessions").json())
    assert leader.get(f"/api/compose/sessions/{admin_sid}").status_code == 404
    assert leader.patch(f"/api/compose/sessions/{admin_sid}", json={"title": "x"}).status_code == 404
    assert leader.delete(f"/api/compose/sessions/{admin_sid}").status_code == 404
    r = post_compose(leader, {"stage": "高中", "subject": "生物", "total": 100, "difficulty": 0.45,
                                          "messages": [{"role": "user", "content": "继续"}], "sessionId": admin_sid})
    assert r.status_code == 404

    own = post_compose(leader, {"stage": "高中", "subject": "生物", "total": 100, "difficulty": 0.45,
                                            "messages": [{"role": "user", "content": "基础练习"}]})
    assert own.status_code == 200, own.text
    leader_sid = own.json()["sessionId"]
    assert [i["id"] for i in leader.get("/api/compose/sessions").json()] == [leader_sid]
    assert all(i["id"] != leader_sid for i in client.get("/api/compose/sessions").json())

    assert client.delete(f"/api/users/{uid}").status_code == 204
    with SessionLocal() as s:
        assert s.get(ComposeSession, leader_sid) is None
        assert s.get(ComposeSession, admin_sid) is not None
        s.delete(s.get(ComposeSession, admin_sid))
        s.commit()
