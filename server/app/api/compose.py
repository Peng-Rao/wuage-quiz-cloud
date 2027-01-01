import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from ..accounts.auth import require_subject, scope_session
from ..ai import status as ai_status
from ..ai.usage import attribute
from ..compose import sessions
from ..compose.service import compose, with_model
from ..config import get_settings
from ..db import SessionLocal, User, get_session, utcnow
from ..schemas import (
    AiStatus, ComposeModels, ComposeRequest, ComposeResult, ComposeSessionDetail, ComposeSessionItem, ComposeSessionRename,
)
from ..services import current_school

log = logging.getLogger(__name__)
router = APIRouter()
# 多久没有进展时发送一次心跳（秒）
HEARTBEAT = 10.0


@router.get("/api/compose/models", response_model=ComposeModels)
def list_compose_models() -> ComposeModels:
    settings = get_settings()
    return ComposeModels(default_model=settings.llm_model if settings.llm_enabled else None,
                         models=settings.compose_model_ids)


@router.get("/api/ai-status", response_model=AiStatus)
def read_ai_status(tasks: BackgroundTasks, model: str | None = Query(None, max_length=64)) -> AiStatus:
    """大模型是否可用（额度、Key），供试卷解析与 AI 组卷页面提示；model 为组卷可选模型，默认为解析所用模型。"""
    try:
        settings = with_model(get_settings(), model)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    reason, due = ai_status.status(settings)
    if due:
        tasks.add_task(ai_status.probe, settings)
    return AiStatus(available=reason is None, message=ai_status.MESSAGES[reason] if reason else None)


async def _run(s: Session, user: User, req: ComposeRequest, on_step: Callable[[str], None]) -> ComposeResult:
    """组卷并保存为老师本人的组卷记录。"""
    prior = sessions.own(s, user, req.session_id).result if req.session_id else None
    attribute(user.id, req.subject)
    result = await compose(s, current_school(), req, prior=prior, on_step=on_step)
    session_id = sessions.save_turn(s, user, current_school(), req, result)
    s.commit()
    return result.model_copy(update={"session_id": session_id})


def _check(s: Session, req: ComposeRequest) -> User:
    """开始组卷前的校验：不合格时直接返回错误，不调用大模型。"""
    user = s.info["user"]
    require_subject(user, req.subject)
    if req.session_id:
        sessions.own(s, user, req.session_id)
    try:
        with_model(get_settings(), req.model)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return user


@router.post("/api/compose/stream")
async def compose_stream(req: ComposeRequest, s: Session = Depends(get_session)) -> StreamingResponse:
    """AI 组卷：按老师描述的学生情况与要求，从校本题库中选题并赋分。继续对话时传入完整对话与 sessionId，在上一份试卷上修改。
    结果保存为老师本人的组卷记录：传入 sessionId 时追加到该记录，否则新建，返回的 sessionId 用于继续对话。

    实时返回进度，每行一个 JSON：{"type": "step", "text"}、{"type": "result", "result"}、{"type": "error", "message"}；
    空行为心跳，防止代理因长时间无数据断开。客户端断开时停止组卷，不保存记录。

    仅管理员和组长可用（见 main.py）；组长只能为本人学科组卷，题目范围由会话的数据权限限定。"""
    user = _check(s, req)
    s.close()  # 组卷需要一两分钟，不占用数据库连接
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def work() -> None:
        try:
            # 单独的数据库会话：持续时间与响应一致，不依赖请求的会话
            with SessionLocal() as own:
                scope_session(own, user)
                result = await _run(own, user, req, lambda text: queue.put_nowait({"type": "step", "text": text}))
            await queue.put({"type": "result", "result": result.model_dump(mode="json", by_alias=True)})
        except ValueError as e:
            await queue.put({"type": "error", "message": str(e)})
        except HTTPException as e:
            await queue.put({"type": "error", "message": e.detail})
        except Exception:
            log.exception("组卷失败")
            await queue.put({"type": "error", "message": "组卷失败，请稍后重试"})

    async def lines() -> AsyncIterator[str]:
        task = asyncio.create_task(work())
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), HEARTBEAT)
                except TimeoutError:
                    yield "\n"
                    continue
                yield json.dumps(event, ensure_ascii=False) + "\n"
                if event["type"] != "step":
                    return
        finally:
            task.cancel()

    return StreamingResponse(lines(), media_type="application/x-ndjson", headers={"X-Accel-Buffering": "no"})


@router.get("/api/compose/sessions", response_model=list[ComposeSessionItem])
def list_compose_sessions(stage: str | None = Query(None, max_length=16), subject: str | None = Query(None, max_length=16),
                          limit: int = Query(50, ge=1, le=200),
                          s: Session = Depends(get_session)) -> list[ComposeSessionItem]:
    """本人的组卷记录，最近使用的在前；可按学段学科筛选。"""
    return sessions.list_sessions(s, s.info["user"], current_school(), stage, subject, limit)


@router.get("/api/compose/sessions/{session_id}", response_model=ComposeSessionDetail)
def read_compose_session(session_id: str, s: Session = Depends(get_session)) -> ComposeSessionDetail:
    return sessions.detail(s, s.info["user"], session_id)


@router.patch("/api/compose/sessions/{session_id}", response_model=ComposeSessionItem)
def rename_compose_session(session_id: str, body: ComposeSessionRename,
                           s: Session = Depends(get_session)) -> ComposeSessionItem:
    user = s.info["user"]
    row = sessions.own(s, user, session_id)
    row.title = body.title.strip() or row.title
    row.updated_at = utcnow()
    s.commit()
    return sessions.item(row)


@router.delete("/api/compose/sessions/{session_id}", status_code=204)
def delete_compose_session(session_id: str, s: Session = Depends(get_session)) -> None:
    s.delete(sessions.own(s, s.info["user"], session_id))
    s.commit()
