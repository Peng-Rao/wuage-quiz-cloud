"""AI 可用状态：额度用完时提示，恢复后自动消除；因此未完成的试卷在恢复前不能重试。"""

import json

import httpx
import pytest
from sqlalchemy import delete

from app.ai import status as ai_status
from app.config import get_settings
from app.db import AppMeta, ParseJob, SessionLocal
from app.ai import llm
from app.worker import worker

from .llm_fakes import completion, mock_llm
from .test_api import client, upload  # noqa: F401


@pytest.fixture
def upstream(monkeypatch):
    """模拟大模型服务：修改 upstream["status"] 切换为额度用完、故障等。"""
    s = get_settings()
    for k, v in {"llm_base_url": "https://llm.test/v1", "llm_api_key": "k", "llm_model": "status-model",
                 "compose_models": {"other-model": {}}}.items():
        monkeypatch.setattr(s, k, v)
    state = {"status": 200, "models": []}

    def handler(req: httpx.Request) -> httpx.Response:
        state["models"].append(json.loads(req.content)["model"])
        if state["status"] != 200:
            return httpx.Response(state["status"], text='{"error": {"message": "refused"}}')
        return completion('{"ok": 1}')

    mock_llm(monkeypatch, handler)
    yield state
    with SessionLocal() as db:
        db.execute(delete(AppMeta).where(AppMeta.key.startswith("ai_status:")))
        db.commit()


async def _call() -> None:
    try:
        await llm.chat_json("系统", "用户", get_settings())
    except llm.LLMError:
        pass


def _get(client, **params):  # noqa: ANN001, ANN003, F811
    return client.get("/api/ai-status", params=params).json()


@pytest.mark.parametrize("status,reason", [(402, "quota"), (401, "key"), (500, None), (400, None)])
async def test_only_quota_and_key_errors_mark_ai_unavailable(upstream, status, reason):
    upstream["status"] = status
    await _call()
    assert ai_status.status(get_settings())[0] == reason
    upstream["status"] = 200
    await _call()
    assert ai_status.status(get_settings()) == (None, False)


def test_status_endpoint_probes_until_ai_recovers(client, upstream, monkeypatch):  # noqa: F811
    upstream["status"] = 402
    assert _get(client)["available"] is True  # 尚无记录：先检查一次，下次查询时得到结果
    res = _get(client)
    assert res["available"] is False and "额度已用完" in res["message"]
    assert len(upstream["models"]) == 1  # 检查间隔内不重复调用

    # 各模型的额度相互独立
    _get(client, model="other-model")
    assert upstream["models"][-1] == "other-model"
    assert client.get("/api/ai-status", params={"model": "nope"}).status_code == 400

    upstream["status"] = 200
    monkeypatch.setattr(ai_status, "PROBE_INTERVAL", ai_status.PROBE_INTERVAL * 0)
    assert _get(client)["available"] is False
    assert _get(client) == {"available": True, "message": None}


def test_status_without_llm(client):  # noqa: F811
    assert _get(client) == {"available": False, "message": ai_status.MESSAGES["unconfigured"]}


def test_unfinished_paper_is_retried_only_after_ai_recovers(client, upstream, monkeypatch):  # noqa: F811
    queued: list[str] = []
    monkeypatch.setattr(worker, "enqueue", queued.append)
    body = {"fileKeys": [upload(client, "未完成.pdf", b"%PDF")], "fileNames": ["未完成.pdf"], "options": {}}
    job_id = client.post("/api/parse-jobs", json=body).json()["id"]
    with SessionLocal() as s:
        job = s.get(ParseJob, job_id)
        job.status, job.error = "failed", ai_status.UNFINISHED_ERROR
        s.commit()
    queued.clear()
    ai_status.record("status-model", "quota")
    upstream["status"] = 402
    r = client.post(f"/api/parse-jobs/{job_id}/retry")
    assert r.status_code == 409 and "额度已用完" in r.json()["message"]
    assert queued == [] and client.get(f"/api/parse-jobs/{job_id}").json()["status"] == "failed"

    upstream["status"] = 200  # 充值后立即可以重试，不必等到下次定时检查
    r = client.post(f"/api/parse-jobs/{job_id}/retry")
    assert r.status_code == 200 and r.json()["status"] == "queued" and queued == [job_id]
