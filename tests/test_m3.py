"""M3 tests: dashboard UI served, /api/state snapshot, /api/events SSE stream."""
from __future__ import annotations

import json

import httpx

from tests.helpers import call_json, mcp_session, register


async def test_dashboard_ui_and_state(env):
    await register(env, "mainframe", "mainframe", intro="Windows box")
    await register(env, "omnibook", "omnibook", intro="Arch laptop")

    async with mcp_session(env["mcp"]("mainframe")) as s:
        r = await call_json(s, "ask_eve", system="omnibook", message="dashboard state check")
        assert r["ok"] and r["state"] == "answered"

    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        idx = await hc.get("/")
        assert idx.status_code == 200
        assert "LINK CONTROL" in idx.text and "/static/app.js" in idx.text
        assert "MOTHER SPHERE" in idx.text

        js = await hc.get("/static/app.js")
        assert js.status_code == 200 and "EventSource" in js.text
        css = await hc.get("/static/style.css")
        assert css.status_code == 200 and ".topbar" in css.text

        st = (await hc.get("/api/state")).json()
        ids = {s["id"] for s in st["systems"]}
        assert {"mainframe", "omnibook"} <= ids
        for key in ("stats", "events", "recent", "started_at", "systems"):
            assert key in st
        assert st["stats"]["messages_today"] >= 1
        assert st["stats"]["threads"] >= 1
        assert st["stats"]["answered"] >= 1
        assert st["recent"] and st["recent"][0]["state"] == "answered"
        assert any(e["type"] == "message.reply" for e in st["events"])


async def test_sse_stream_emits_events(env):
    await register(env, "mainframe", "mainframe")
    got = []

    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        async with hc.stream("GET", "/api/events", timeout=15) as resp:
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers["content-type"]
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                ev = json.loads(line[6:])
                got.append(ev)
                if ev["type"] == "hello":
                    env["core"].hub.publish("status", system="mainframe", status="sse test")
                if any(e["type"] == "status" for e in got):
                    break

    assert got[0]["type"] == "hello"
    assert any(e.get("type") == "status" and e.get("status") == "sse test" for e in got)
