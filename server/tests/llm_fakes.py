"""模拟大模型接口。

openai SDK 基于 httpx2，测试中的处理函数仍用 httpx 的 Request / Response 编写：mock_llm 负责转换。
请求要求流式输出（stream=true）而处理函数返回普通的 chat.completion JSON 时，自动改写为 SSE，
因此测试只需关心模型「回答了什么」。
"""

import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import httpx2

from app.ai import llm

Handler = Callable[[httpx.Request], "httpx.Response | Awaitable[httpx.Response]"]


def completion(content: str, usage: dict[str, Any] | None = None, model: str = "m") -> httpx.Response:
    """非流式的 chat.completion 响应。"""
    body: dict[str, Any] = {"id": "c1", "object": "chat.completion", "created": 0, "model": model,
                            "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                                         "finish_reason": "stop"}]}
    if usage:
        body["usage"] = usage
    return httpx.Response(200, json=body)


def tool_call(name: str, args: dict[str, Any] | str, usage: dict[str, Any] | None = None) -> httpx.Response:
    """调用一个工具的响应；args 为字符串时原样作为参数（模拟不合法的 JSON）。"""
    raw = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
    call = {"id": f"call_{name}", "type": "function", "function": {"name": name, "arguments": raw}}
    return httpx.Response(200, json={
        "id": "c1", "object": "chat.completion", "created": 0, "model": "m", "usage": usage,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": [call]},
                     "finish_reason": "tool_calls"}]})


def sse(content: str, usage: dict[str, Any] | None = None, model: str = "m",
        tool_calls: list[dict[str, Any]] | None = None) -> httpx.Response:
    """流式响应：内容分两块发送，最后一块带用量；工具调用的参数同样分两块。"""
    def chunk(delta: dict[str, Any], finish: str | None = None, **extra: Any) -> str:
        data = {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **extra}
        return "data: " + json.dumps(data, ensure_ascii=False) + "\n\n"

    half = len(content) // 2
    body = chunk({"role": "assistant", "content": content[:half]})
    for i, c in enumerate(tool_calls or []):
        args = c["function"]["arguments"]
        cut = len(args) // 2
        body += chunk({"tool_calls": [{"index": i, "id": c["id"], "type": "function", "function": {
            "name": c["function"]["name"], "arguments": args[:cut]}}]})
        body += chunk({"tool_calls": [{"index": i, "function": {"arguments": args[cut:]}}]})
    body += chunk({"content": content[half:]}, "tool_calls" if tool_calls else "stop")
    if usage is not None:
        body += "data: " + json.dumps({"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": model,
                                       "choices": [], "usage": usage}) + "\n\n"
    body += "data: [DONE]\n\n"
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def _as_sse(resp: httpx.Response) -> httpx.Response:
    try:
        payload = json.loads(resp.content)
        message = payload["choices"][0]["message"]
        content = message["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        return resp
    return sse(content or "", payload.get("usage"), payload.get("model", "m"),
               message.get("tool_calls"))


def mock_llm(monkeypatch, handler: Handler) -> None:  # noqa: ANN001
    """用 httpx 风格的处理函数模拟大模型接口；处理函数抛出的异常原样传给 SDK（模拟网络中断等）。"""

    async def bridge(req2: httpx2.Request) -> httpx2.Response:
        body = await req2.aread()
        req = httpx.Request(req2.method, str(req2.url), headers=list(req2.headers.multi_items()), content=body)
        resp = handler(req)
        if hasattr(resp, "__await__"):
            resp = await resp  # type: ignore[misc]
        await resp.aread()
        wants_stream = bool(body) and json.loads(body).get("stream") is True
        if wants_stream and resp.status_code == 200 and "text/event-stream" not in resp.headers.get("content-type", ""):
            resp = _as_sse(resp)
        return httpx2.Response(resp.status_code, headers=list(resp.headers.multi_items()), content=resp.content)

    t = httpx2.MockTransport(bridge)
    t.httpx_handler = handler  # type: ignore[attr-defined]  # 供其他测试包一层再调用
    monkeypatch.setattr(llm, "transport", t)


def post_compose(client, body: dict[str, Any]) -> httpx.Response:  # noqa: ANN001
    """调用流式的组卷接口，取最后的结果：出错时按 400 返回，便于和普通接口一样断言。"""
    r = client.post("/api/compose/stream", json=body)
    if r.status_code != 200:
        return r
    last = json.loads([x for x in r.text.splitlines() if x.strip()][-1])
    return httpx.Response(200, json=last["result"]) if last["type"] == "result" else httpx.Response(400, json=last)
