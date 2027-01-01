"""AI 恢复后，重新解析因 AI 不可用而「未完成」的试卷：

    python -m app.cli.retry_unfinished                    只统计
    python -m app.cli.retry_unfinished --apply            全部重新解析
    python -m app.cli.retry_unfinished --apply --limit 10 只解析最近上传的 10 份

- 内容相同的试卷只解析最近上传的一份，其余标记为「重复」；已有正常解析结果的不再解析。
- 每次最多同时排 --parallel 份，不影响老师新上传的试卷；解析由 Worker 执行，需要 Redis 队列。
- AI 再次不可用时停止，已受影响的试卷恢复为「未完成」，之后可重新运行本命令。
"""

import argparse
import time
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..ai import status as ai_status
from .. import runtime_settings
from ..bank.library import ensure_file_hash
from ..config import get_settings
from ..db import ParseJob, SessionLocal
from ..services import current_school, mark_duplicate, reset_job
from ..worker import RedisQueue

POLL = 5.0


def split_by_rules(job: ParseJob) -> bool:
    """大模型拆题失败、退回规则拆题的结果。"""
    return any("大模型拆题失败" in str(w) for w in job.warnings or [])


def plan(s: Session) -> tuple[list[ParseJob], list[tuple[ParseJob, ParseJob]]]:
    """(需要重新解析的试卷, [(重复的试卷, 保留的那一份)])，最近上传的在前。"""
    jobs = list(s.scalars(select(ParseJob).where(ParseJob.school_id == current_school(), ParseJob.kind.is_(None))
                          .order_by(ParseJob.created_at.desc())))
    kept = {j.file_hash: j for j in jobs if j.file_hash
            and (j.status in ("queued", "running") or (j.status == "done" and not split_by_rules(j)))}
    todo, duplicates = [], []
    for j in jobs:
        if j.status != "failed" or not (j.error or "").startswith(ai_status.UNFINISHED):
            continue
        h = ensure_file_hash(j)
        if h and h in kept:
            duplicates.append((j, kept[h]))
        else:
            todo.append(j)
            if h:
                kept[h] = j
    return todo, duplicates


def run(ids: list[str], enqueue: Callable[[str], object], parallel: int) -> tuple[int, list[str], bool]:
    """逐份重新解析，返回 (完成数, 失败的说明, 是否因 AI 不可用提前停止)。"""
    waiting, active, done, failed, stopped = list(ids), set(), 0, [], False
    while active or (waiting and not stopped):
        while waiting and not stopped and len(active) < parallel:
            job_id = waiting.pop(0)
            with SessionLocal() as s:
                job = s.get(ParseJob, job_id)
                # 等待期间可能已被老师重试或删除
                if job is None or job.status != "failed" or not (job.error or "").startswith(ai_status.UNFINISHED):
                    continue
                reset_job(job)
                s.commit()
            enqueue(job_id)
            active.add(job_id)
        time.sleep(POLL)
        with SessionLocal() as s:
            finished = [j for j in s.scalars(select(ParseJob).where(ParseJob.id.in_(active)))
                        if j.status not in ("queued", "running")]
            blocked = ai_status.blocked_retry(ai_status.UNFINISHED_ERROR, get_settings()) if finished else None
            if blocked:
                stopped = True
                print(f"停止：{blocked}", flush=True)
            for job in finished:
                active.discard(job.id)
                if job.status == "done" and blocked and split_by_rules(job):
                    job.status, job.error = "failed", ai_status.UNFINISHED_ERROR
                    print(f"恢复为未完成：{job.file_name}", flush=True)
                elif job.status == "done":
                    done += 1
                    note = "（AI 拆题失败，为规则拆题结果，请核对）" if split_by_rules(job) else ""
                    print(f"完成 {done}/{len(ids)}：{job.file_name}{note}", flush=True)
                else:
                    failed.append(f"{job.file_name}：{job.error}")
                    print(f"失败：{failed[-1]}", flush=True)
            s.commit()
    return done, failed, stopped


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="开始重新解析（默认只统计）")
    parser.add_argument("--limit", type=int, help="最多解析的份数")
    parser.add_argument("--parallel", type=int, default=2, help="同时解析的份数")
    args = parser.parse_args()
    runtime_settings.sync(force=True)
    settings = get_settings()
    with SessionLocal() as s:
        todo, duplicates = plan(s)
        ids = [j.id for j in todo][:args.limit]
        print(f"未完成 {len(todo) + len(duplicates)} 份：需要解析 {len(todo)} 份，重复 {len(duplicates)} 份", flush=True)
        if not args.apply:
            print("加 --apply 开始解析")
            return
        if not settings.redis_url:
            raise SystemExit("需要配置 REDIS_URL，由 Worker 执行解析")
        if blocked := ai_status.blocked_retry(ai_status.UNFINISHED_ERROR, settings):
            raise SystemExit(blocked)
        for job, original in duplicates:
            mark_duplicate(job, original)
        s.commit()
    queue = RedisQueue.from_url(settings.redis_url, settings.redis_prefix)
    done, failed, stopped = run(ids, lambda i: queue.put("parse", i), max(1, args.parallel))
    print(f"{'AI 不可用，提前停止' if stopped else '结束'}：完成 {done} 份，失败 {len(failed)} 份", flush=True)


if __name__ == "__main__":
    main()
