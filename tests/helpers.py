"""Test helpers: MCP client session + JSON tool-call wrapper."""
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


async def call_json(session, name: str, **arguments):
    res = await session.call_tool(name, arguments)
    text = _content_text(res)
    try:
        return json.loads(text)
    except Exception:
        return {"_raw": text, "is_error": getattr(res, "is_error", None)}
