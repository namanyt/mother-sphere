"""M3 tests: dashboard UI served, /api/state snapshot, /api/events SSE stream."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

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


async def test_api_messages_filters_and_brief_shape(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")
    async with mcp_session(env["mcp"]("mainframe")) as s:
        ok = await call_json(s, "ask_agent", system="omnibook", message="filter test message")
        assert ok["ok"] and ok["state"] == "answered"
    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        d = (await hc.get("/api/messages")).json()
        assert d["ok"] is True and d["count"] >= 1
        m = d["messages"][0]
        assert m["id"] == ok["message_id"] and m["state"] == "answered"
        for key in ("delivery_ms", "latency_ms", "reply", "error", "text", "from", "to"):
            assert key in m
        assert (await hc.get("/api/messages", params={"state": "failed"})).json()["count"] == 0
        assert (await hc.get("/api/messages", params={"state": "created,delivered,awaiting"})).json()["count"] == 0
        assert (await hc.get("/api/messages", params={"since": "2099-01-01"})).json()["count"] == 0
        one = (await hc.get("/api/messages", params={"limit": 1})).json()
        assert len(one["messages"]) == 1 and one["messages"][0]["id"] == ok["message_id"]


async def test_dashboard_timezone(env):
    """Timezone config + ?tz=: state.timezone, date-only /api/messages since, hourly bucket keys."""
    await register(env, "mainframe", "mainframe")
    store = env["core"].store
    store.insert_message({
        "id": "msg_spctz1", "thread_id": "spcth_tz", "from_sys": "mainframe", "to_sys": "mainframe",
        "text": "tz boundary", "delivery": "steer", "state": "answered",
        "created_at": "2000-01-01T20:00:00+00:00",
    })
    store.insert_message({
        "id": "msg_spctz2", "thread_id": "spcth_tz", "from_sys": "mainframe", "to_sys": "mainframe",
        "text": "now", "delivery": "steer", "state": "answered",
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    })
    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        snap = (await hc.get("/api/state")).json()
        assert "timezone" in snap and snap["timezone"] is None

        # date-only `since` is midnight in the effective timezone: 2000-01-02 00:00 IST = 2000-01-01 18:30 UTC
        utc = (await hc.get("/api/messages", params={"since": "2000-01-02"})).json()
        assert all(m["id"] != "msg_spctz1" for m in utc["messages"])
        ist = (await hc.get("/api/messages", params={"since": "2000-01-02", "tz": "Asia/Kolkata"})).json()
        assert any(m["id"] == "msg_spctz1" for m in ist["messages"])

        expected_ist_hour = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%dT%H")
        snap_ist = (await hc.get("/api/state", params={"tz": "Asia/Kolkata"})).json()
        assert snap_ist["stats"]["hourly"][-1]["hour"] == expected_ist_hour

        # configured timezone wins over the browser ?tz= fallback
        env["core"].settings.timezone = "Asia/Kolkata"
        snap_cfg = (await hc.get("/api/state", params={"tz": "America/New_York"})).json()
        assert snap_cfg["timezone"] == "Asia/Kolkata"
        assert snap_cfg["stats"]["hourly"][-1]["hour"] == expected_ist_hour


async def test_fail_unresolved_marks_stale_pending_messages(env):
    store = env["core"].store
    now = "2026-12-22T00:00:00+00:00"
    store.insert_message({"id": "msg_spcstale1", "thread_id": "spcth_test", "from_sys": "a", "to_sys": "b",
                          "text": "stuck", "delivery": "steer", "state": "delivered", "created_at": now})
    store.insert_message({"id": "msg_spcstale2", "thread_id": "spcth_test", "from_sys": "a", "to_sys": "b",
                          "text": "stuck2", "delivery": "steer", "state": "awaiting", "created_at": now})
    store.insert_message({"id": "msg_spcok", "thread_id": "spcth_test", "from_sys": "a", "to_sys": "b",
                          "text": "fine", "delivery": "steer", "state": "answered", "created_at": now})
    n = store.fail_unresolved("interrupted", "switchboard restarted before the reply landed")
    assert n == 2
    for mid in ("msg_spcstale1", "msg_spcstale2"):
        row = store.get_message(mid)
        assert row["state"] == "failed" and row["error_code"] == "interrupted"
    assert store.get_message("msg_spcok")["state"] == "answered"
