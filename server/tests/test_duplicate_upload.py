"""重复上传：创建任务前按文件内容提醒；批量重跑未完成的试卷时，内容相同的只解析一份。"""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import delete, select

from app.ai import status as ai_status
from app.cli import retry_unfinished
from app.db import ParseJob, SessionLocal, utcnow
from app.services import DUPLICATE, mark_duplicate
from app.worker import worker

from .test_api import client, upload  # noqa: F401


@pytest.fixture(autouse=True)
def no_parse(monkeypatch):
    """不实际解析：任务停在排队中，由用例设置状态。"""
    monkeypatch.setattr(worker, "enqueue", lambda job_id: None)


@pytest.fixture
def data() -> bytes:
    return b"%PDF " + uuid.uuid4().hex.encode()


def _item(client, name: str, content: bytes) -> dict:  # noqa: ANN001, F811
    return {"fileKeys": [upload(client, name, content)], "fileNames": [name]}


def _create(client, name: str, content: bytes, **fields) -> str:  # noqa: ANN001, ANN003, F811
    job_id = client.post("/api/parse-jobs", json=_item(client, name, content)).json()["id"]
    _set(job_id, **fields)
    return job_id


def _set(job_id: str, **fields) -> None:  # noqa: ANN003
    with SessionLocal() as s:
        job = s.get(ParseJob, job_id)
        for k, v in fields.items():
            setattr(job, k, v)
        s.commit()


def _check(client, *items: dict) -> list[dict]:  # noqa: ANN001, F811
    r = client.post("/api/parse-jobs/check-duplicates", json={"items": list(items)})
    assert r.status_code == 200, r.text
    return r.json()


def test_same_content_is_reported_even_when_renamed(client, data):  # noqa: F811
    assert _check(client, _item(client, "期中.pdf", data)) == []
    job_id = _create(client, "期中.pdf", data, status="done")
    [d] = _check(client, _item(client, "期中（副本）.pdf", data))
    assert (d["index"], d["reason"], d["jobId"], d["existingName"], d["status"], d["unfinished"]) == \
        (0, "existing", job_id, "期中.pdf", "done", False)
    # 只提醒，不阻止：确认后仍可创建任务
    assert client.post("/api/parse-jobs", json=_item(client, "期中.pdf", data)).status_code == 200


def test_same_name_with_different_content_is_not_duplicate(client, data):  # noqa: F811
    _create(client, "周练.pdf", data, status="done")
    assert _check(client, _item(client, "周练.pdf", data + b"2")) == []


def test_batch_reports_existing_and_repeated_selection(client, data):  # noqa: F811
    job_id = _create(client, "旧.pdf", data, status="done")
    found = _check(client, _item(client, "新.pdf", data + b"new"), _item(client, "旧.pdf", data),
                   _item(client, "新 (1).pdf", data + b"new"))
    assert [(d["index"], d["reason"], d["existingName"], d["jobId"]) for d in found] == \
        [(1, "existing", "旧.pdf", job_id), (2, "same_upload", "新.pdf", None)]


@pytest.mark.parametrize("fields,reported", [
    ({"status": "failed", "error": "识别学科为物理，与上传学科化学不一致"}, False),
    ({"status": "cancelled"}, False),
    ({"status": "failed", "error": ai_status.UNFINISHED_ERROR}, True),
    ({"status": "running"}, True),
    ({"status": "done", "kind": "eval"}, False),
])
def test_only_usable_papers_count_as_duplicates(client, data, fields, reported):  # noqa: F811
    _create(client, "卷.pdf", data, **fields)
    found = _check(client, _item(client, "卷.pdf", data))
    assert bool(found) is reported
    if reported:
        assert found[0]["unfinished"] is (fields["status"] == "failed")


def test_finished_paper_is_preferred_over_later_unfinished(client, data):  # noqa: F811
    done = _create(client, "卷.pdf", data, status="done", created_at=utcnow() - timedelta(days=2))
    _create(client, "卷.pdf", data, status="failed", error=ai_status.UNFINISHED_ERROR)
    assert _check(client, _item(client, "卷.pdf", data))[0]["jobId"] == done


def test_check_requires_uploaded_file(client):  # noqa: F811
    r = client.post("/api/parse-jobs/check-duplicates",
                    json={"items": [{"fileKeys": ["uploads/none.pdf"], "fileNames": ["a.pdf"]}]})
    assert r.status_code == 400


# ---------------- 批量重跑 ----------------

@pytest.fixture
def unfinished(client, monkeypatch):  # noqa: F811
    """建一份未完成的试卷；用例结束后删除，不影响其他用例的统计。"""
    monkeypatch.setattr(retry_unfinished, "POLL", 0)
    monkeypatch.setattr(ai_status, "blocked_retry", lambda error, settings: None)
    with SessionLocal() as s:
        s.execute(delete(ParseJob).where(ParseJob.error.startswith(ai_status.UNFINISHED)))
        s.commit()

    def make(name: str, content: bytes, days: int = 0) -> str:
        return _create(client, name, content, status="failed", error=ai_status.UNFINISHED_ERROR,
                       created_at=utcnow() - timedelta(days=days))

    return make


def _plan() -> tuple[list[str], dict[str, str]]:
    with SessionLocal() as s:
        todo, dup = retry_unfinished.plan(s)
        return [j.id for j in todo], {a.id: b.id for a, b in dup}


def test_plan_keeps_latest_copy_and_skips_parsed_ones(client, unfinished, data):  # noqa: F811
    old, new = unfinished("a.pdf", data, days=5), unfinished("a.pdf", data, days=1)
    done = _create(client, "b.pdf", data + b"b", status="done", created_at=utcnow() - timedelta(days=9))
    again = unfinished("b.pdf", data + b"b", days=2)
    # 已完成但为规则拆题的旧结果不算，仍然重新解析
    _create(client, "c.pdf", data + b"c", status="done", warnings=["大模型拆题失败，已使用规则结果：402"])
    rules = unfinished("c.pdf", data + b"c", days=3)
    assert _plan() == ([new, rules], {old: new, again: done})


def test_marked_duplicate_is_no_longer_unfinished(client, unfinished, data):  # noqa: F811
    old, new = unfinished("a.pdf", data, days=5), unfinished("a.pdf", data)
    with SessionLocal() as s:
        mark_duplicate(s.get(ParseJob, old), s.get(ParseJob, new))
        s.commit()
    job = client.get(f"/api/parse-jobs/{old}").json()
    assert job["status"] == "failed" and job["error"].startswith(DUPLICATE) and "a.pdf" in job["error"]
    assert _plan() == ([new], {})


def test_run_limits_parallel_jobs_and_reports_failures(unfinished, data):
    ids = [unfinished(f"{i}.pdf", data + bytes([i])) for i in range(5)]
    waiting: list[str] = []

    def enqueue(job_id: str) -> None:
        with SessionLocal() as s:
            assert s.get(ParseJob, job_id).status == "queued"
        waiting.append(job_id)
        assert len(waiting) <= 2
        if len(waiting) == 2 or job_id == ids[-1]:
            for i in waiting:
                _set(i, **({"status": "failed", "error": "文件损坏"} if i == ids[1] else {"status": "done"}))
            waiting.clear()

    done, failed, stopped = retry_unfinished.run(ids, enqueue, parallel=2)
    assert (done, failed, stopped) == (4, ["1.pdf：文件损坏"], False)


def test_run_stops_when_ai_becomes_unavailable(unfinished, data, monkeypatch):
    ids = [unfinished(f"{i}.pdf", data + bytes([i])) for i in range(3)]
    monkeypatch.setattr(ai_status, "blocked_retry", lambda error, settings: "AI 额度已用完")
    done, failed, stopped = retry_unfinished.run(
        ids, lambda i: _set(i, status="done", warnings=["大模型拆题失败，已使用规则结果：402"]), parallel=1)
    assert (done, failed, stopped) == (0, [], True)
    with SessionLocal() as s:
        jobs = s.scalars(select(ParseJob).where(ParseJob.id.in_(ids))).all()
        assert all(j.status == "failed" and j.error == ai_status.UNFINISHED_ERROR for j in jobs)
