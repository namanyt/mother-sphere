"""M3 tests: dashboard UI served, /api/state snapshot, /api/events SSE stream."""
from __future__ import annotations

import json

import httpx

from tests.helpers import call_json, mcp_session, register


async def test_dashboard_ui_and_state(env):
    await register(env, "mainframe", "mainframe", intro="Windows box")
    await register(env, "omnibook", "omnibook", intro="Arch laptop")

    async with mcp_session(env["mcp"]("mainframe")) as s:
        r = await call_json(s, "ask_agent", system="omnibook", message="dashboard state check")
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


async def test_message_detail_endpoint(env):
    """Activity detail modal source: /api/message/{id} returns full untruncated text/reply + CDR fields."""
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")
    long_msg = "Q" * 450
    long_reply = "A" * 900
    env["mocks"]["omnibook"]["state"].reply_behavior = lambda s: long_reply
    async with mcp_session(env["mcp"]("mainframe")) as s:
        r = await call_json(s, "ask_agent", system="omnibook", message=long_msg)
        assert r["ok"] and r["state"] == "answered"
        mid = r["message_id"]
    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        st = (await hc.get("/api/state")).json()
        rec = next(m for m in st["recent"] if m["id"] == mid)
        assert len(rec["text"]) == 300 and len(rec["reply"]) == 300  # snapshot stays trimmed for speed
        d = (await hc.get(f"/api/message/{mid}")).json()
        assert d["ok"] is True
        m = d["message"]
        assert m["text"] == long_msg and m["reply"] == long_reply
        assert m["from"] == "mainframe" and m["to"] == "omnibook" and m["state"] == "answered"
        assert m["tokens_in"] == 120 and m["model"] == "mock/mock" and m["latency_ms"] is not None
        assert m["thread_id"].startswith("spcth_")
        miss = await hc.get("/api/message/msg_spcdoesnotexist")
        assert miss.status_code == 404 and miss.json()["error"] == "not_found"
