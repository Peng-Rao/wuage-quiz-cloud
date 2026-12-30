"""大模型是否可用：额度用完或 Key 无效时在页面上提示，恢复后自动消除。

- 每次调用大模型后由 pipeline/llm.py 记录结果（按模型），写入 app_meta，app 与 worker 各进程共用。
  只有「额度用完」「Key 无效」记为不可用；超时、限流等临时故障不算。
- 不可用期间没有正常调用时状态不会自己恢复：页面查询状态时，每隔 PROBE_INTERVAL 用一次极短的调用重新检查。
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta

from .config import Settings
from .db import AppMeta, SessionLocal, utcnow

log = logging.getLogger(__name__)

PROBE_INTERVAL = timedelta(minutes=5)
PROBE_TIMEOUT = 30.0
MESSAGES = {
    "quota": "AI 额度已用完，暂时不可用，请联系管理员充值。",
    "key": "AI 服务的 API Key 无效，暂时不可用，请联系管理员检查配置。",
    "unconfigured": "尚未配置 AI 大模型。",
}
# 因 AI 不可用而未完成解析的试卷：status 为 failed，error 以此开头（前端据此显示「未完成」）
UNFINISHED = "未完成："
UNFINISHED_ERROR = UNFINISHED + "AI 额度不足，本卷未经 AI 解析，请在额度恢复后重试"


def _key(model: str) -> str:
    return f"ai_status:{model}"[:64]


def _read(model: str) -> tuple[str | None, datetime] | None:
    """(不可用原因, 检查时间)；从未调用过时为 None。"""
    with SessionLocal() as s:
        row = s.get(AppMeta, _key(model))
        if row is None:
            return None
        data = json.loads(row.value)
        return data["reason"], datetime.fromisoformat(data["at"])


def _write(model: str, reason: str | None) -> None:
    with SessionLocal() as s:
        s.merge(AppMeta(key=_key(model), value=json.dumps({"reason": reason, "at": utcnow().isoformat()})))
        s.commit()


def record(model: str, reason: str | None) -> None:
    """记录一次调用的结果：reason 为 quota / key，成功时为 None。状态不变时不写库；失败只记日志，不影响调用。"""
    try:
        state = _read(model)
        if state is None or state[0] != reason:
            _write(model, reason)
    except Exception:  # noqa: BLE001
        log.exception("记录大模型可用状态失败")


async def probe(settings: Settings) -> None:
    """用一次极短的调用检查大模型是否已恢复，结果由 llm.complete 记录。"""
    from langchain_core.messages import HumanMessage

    from .pipeline.llm import LLMError, complete

    try:
        await asyncio.wait_for(
            complete([HumanMessage(content='只输出 JSON：{"ok": 1}')], settings, purpose="probe", retries=0),
            PROBE_TIMEOUT)
    except (LLMError, TimeoutError) as e:
        log.info("大模型可用性检查未通过：%s", e or "超时")


def status(settings: Settings) -> tuple[str | None, bool]:
    """(不可用原因或 None, 是否需要重新检查)。需要检查时先更新检查时间，避免同时打开的页面重复检查。"""
    if not settings.llm_enabled:
        return "unconfigured", False
    state = _read(settings.llm_model)
    if state is None:
        _write(settings.llm_model, None)
        return None, True
    reason, at = state
    due = reason is not None and utcnow() - at >= PROBE_INTERVAL
    if due:
        _write(settings.llm_model, reason)
    return reason, due


def is_down(settings: Settings) -> bool:
    """最近一次调用是否因额度用完或 Key 无效而失败。只读记录，不触发检查。"""
    state = _read(settings.llm_model) if settings.llm_enabled else None
    return state is not None and state[0] is not None


def blocked_retry(error: str | None, settings: Settings) -> str | None:
    """因 AI 不可用而未完成的试卷，在 AI 恢复前重试仍会得到未经 AI 解析的结果：返回提示文字，可以重试时为 None。"""
    if not (error or "").startswith(UNFINISHED):
        return None
    reason, _ = status(settings)
    if reason in ("quota", "key"):
        # 可能刚刚充值：立即检查一次，不必等到下次定时检查
        asyncio.run(probe(settings))
        reason, _ = status(settings)
    return f"{MESSAGES[reason]}恢复后再重试本卷。" if reason else None
