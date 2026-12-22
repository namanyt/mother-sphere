"""Test helpers: MCP client session + JSON tool-call wrapper + register shortcut."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager

from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client


@asynccontextmanager
async def mcp_session(url: str):
    async with streamable_http_client(url) as streams:
        read_stream, write_stream = streams
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            yield session


def _content_text(res) -> str:
    parts = []
    for c in (getattr(res, "content", None) or []):
        t = getattr(c, "text", None)
        if t is not None:
            parts.append(t)
    return "".join(parts)


async def call_json(session, name: str, _meta=None, **arguments):
    res = await session.call_tool(name, arguments, meta=_meta)
    text = _content_text(res)
    try:
        return json.loads(text)
    except Exception:
        return {"_raw": text, "is_error": getattr(res, "is_error", None)}


async def register(env, sid, mock_name=None, *, password=None, intro=None, tags=None, url=None, label=None):
    mock_name = mock_name or sid
    mock = env["mocks"][mock_name]
    args = dict(
        introduction=intro or f"Test agent on {sid}",
        opencode_url=url or mock["url"],
        opencode_password=password if password is not None else mock["state"].password,
        tags=tags if tags is not None else ["test"],
    )
    if label is not None:
        args["label"] = label
    async with mcp_session(env["mcp"](sid)) as s:
        return await call_json(s, "register_self", **args)
