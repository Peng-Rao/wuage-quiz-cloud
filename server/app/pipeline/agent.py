"""Agent 循环：大模型反复「调用工具 → 查看结果 → 决定下一步」，直到提交的结果通过校验。

- 工具由调用方提供（查看原卷、计算、提交等）。提交类工具（final）的 run 做校验：不合格时返回说明，由 Agent 修正后重新提交。
- 工具结果可以附带图片：图片只能放在用户消息中，因此跟在工具结果之后发送，并从这一步起改用看图模型。
- 步数有上限，可以另设时间上限；最后一步（或超时后的一步）只提供提交工具。始终没有提交合格结果时抛出 AgentError，由调用方保留原结果。
"""

import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from pydantic import BaseModel, ValidationError

from ..config import Settings
from .llm import LLMError, _brief, _parse_json, _text, chat

log = logging.getLogger(__name__)

# 连续几次不调用工具就放弃
MAX_IDLE = 2


class AgentError(LLMError):
    """Agent 没有在限定步数内提交合格的结果。"""


@dataclass
class ToolResult:
    text: str
    images: list[str] = field(default_factory=list)
    # 不为 None 时 Agent 结束，作为最终结果
    final: Any = None


@dataclass
class Tool:
    name: str
    description: str
    args: type[BaseModel]
    # 第二个参数：是否为最后一步（提交工具据此决定是否放宽，避免整题作废）
    run: Callable[[Any, bool], Awaitable[ToolResult]]
    final: bool = False

    @property
    def spec(self) -> dict[str, Any]:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.args.model_json_schema()}}


@dataclass
class AgentRun:
    result: Any
    steps: int
    # 依次调用的工具，供老师了解 Agent 做了什么
    trace: list[str]


def image_parts(text: str, images: list[str]) -> list[dict[str, Any]]:
    return [{"type": "text", "text": text}, *({"type": "image_url", "image_url": {"url": u}} for u in images)]


# JSON 字符串中的 \left、\sqrt 等少写了一个反斜杠，不是合法转义
_BAD_ESCAPE_RE = re.compile(r'(?<!\\)((?:\\\\)*)\\(?!["\\/bfnrtu]|u[0-9a-fA-F]{4})')


def _repair(message: AIMessage) -> AIMessage:
    """参数不是合法 JSON 的工具调用（多为 LaTeX 反斜杠未转义）：修复后并入 tool_calls；修不好的参数置空，由工具报错。"""
    if not message.invalid_tool_calls:
        return message
    calls = list(message.tool_calls)
    for c in message.invalid_tool_calls:
        raw = c.get("args") or ""
        args: Any = None
        for text in (raw, _BAD_ESCAPE_RE.sub(r"\1\\\\", raw)):
            try:
                args = json.loads(text, strict=False)
                break
            except ValueError:
                continue
        calls.append({"name": c.get("name") or "", "args": args if isinstance(args, dict) else {}, "id": c.get("id"),
                      "type": "tool_call"})
    return AIMessage(content=message.content, tool_calls=calls)


async def _call(tool: Tool | None, name: str, args: dict[str, Any], last: bool) -> ToolResult:
    if tool is None:
        return ToolResult(f"没有名为 {name} 的工具")
    try:
        return await tool.run(tool.args.model_validate(args), last)
    except ValueError as e:  # 含参数不符合要求的 ValidationError
        return ToolResult(f"参数有误：{_brief(e)}" if isinstance(e, ValidationError) else f"出错：{_brief(e)}")
    except LLMError:
        raise
    except Exception as e:  # noqa: BLE001 — 单个工具失败（如读图失败）由 Agent 换一种办法
        log.warning("Agent 工具 %s 执行失败", name, exc_info=True)
        return ToolResult(f"工具暂时不可用：{type(e).__name__}")


async def run_agent(system: str, user: str, tools: list[Tool], settings: Settings, *, purpose: str, max_steps: int,
                    images: list[str] | None = None, time_limit: float | None = None) -> AgentRun:
    by_name = {t.name: t for t in tools}
    final = next(t for t in tools if t.final)
    messages: list[BaseMessage] = [SystemMessage(system), HumanMessage(image_parts(user, images) if images else user)]
    vision = bool(images)
    trace: list[str] = []
    idle = 0
    started = time.monotonic()
    last = False
    for step in range(1, max_steps + 1):
        if last:
            break  # 最后一步也没有合格的结果
        last = step == max_steps or (time_limit is not None and time.monotonic() - started > time_limit)
        if last:
            messages.append(HumanMessage(f"已到最后一步，请立即调用 {final.name} 提交结果。"))
        offered = [final] if last else tools
        reply = _repair(await chat(messages, settings, purpose=purpose, vision=vision, tools=[t.spec for t in offered]))
        calls = list(reply.tool_calls)
        if not calls:
            # 部分模型把提交内容直接写成 JSON 文字
            try:
                data = _parse_json(_text(reply.content))
                result = await _call(final, final.name, data if isinstance(data, dict) else {}, last)
            except ValueError:
                result = ToolResult(f"请通过工具完成任务，完成后调用 {final.name} 提交。")
                idle += 1
            if result.final is not None:
                return AgentRun(result.final, step, [*trace, final.name])
            if idle >= MAX_IDLE:
                break
            messages += [AIMessage(_text(reply.content) or "（空）"), HumanMessage(result.text)]
            continue
        idle = 0
        messages.append(reply)
        shown: list[str] = []
        for c in calls:
            result = await _call(by_name.get(c["name"]), c["name"], c["args"], last)
            trace.append(c["name"])
            if result.final is not None:
                return AgentRun(result.final, step, trace)
            messages.append(ToolMessage(result.text, tool_call_id=c["id"] or ""))
            shown += result.images
        if shown:
            messages.append(HumanMessage(image_parts("以上工具返回的图片：", shown)))
            vision = True
    raise AgentError("Agent 在限定的步数或时间内没有提交合格的结果")
