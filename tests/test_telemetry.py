"""Usage/telemetry tests: delivery_ms, ASR/ACD/percentiles, per-system & per-route usage, hourly traffic, CSV export."""
from __future__ import annotations

import httpx

from tests.helpers import call_json, mcp_session, register


async def test_usage_telemetry_stats_and_cdr(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")
    state = env["mocks"]["omnibook"]["state"]

    async with mcp_session(env["mcp"]("mainframe")) as s:
        r1 = await call_json(s, "ask_agent", system="omnibook", message="first telemetry check")
        assert r1["ok"] and r1["state"] == "answered"
        r2 = await call_json(s, "ask_agent", system="omnibook", message="second telemetry check")
        assert r2["ok"] and r2["state"] == "answered"
        state.fail_next.extend([(503, "synthetic")] * 3)
        r3 = await call_json(s, "ask_agent", system="omnibook", message="fails")
        assert r3["ok"] is False and r3["error"] == "peer_http"

    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        resp = await hc.get("/api/stats")
        assert resp.status_code == 200
        body = resp.json()
        st = body["stats"]
        assert body["ok"] is True and body["service"] == "mother-sphere"
        assert st["messages_total"] == 3 and st["answered"] == 2 and st["failed"] == 1
        assert abs(st["asr"] - 2 / 3) < 0.01
        assert st["avg_latency_ms"] is not None and st["p95_latency_ms"] is not None
        assert st["p50_latency_ms"] is not None and st["max_latency_ms"] >= st["p50_latency_ms"]
        assert st["avg_delivery_ms"] is not None
        assert st["total_chars"] > 0 and st["reply_chars"] > 0
        assert st["systems_online"] == 2 and st["systems_registered"] == 2
        assert st["threads"] == 1 and st["in_flight"] == 0 and st["awaiting"] == 0

        # 24 hourly buckets, all 3 messages inside the window
        assert len(st["hourly"]) == 24
        assert sum(h["count"] for h in st["hourly"]) == 3

        # per-system usage
        mf = st["by_system"]["mainframe"]
        om = st["by_system"]["omnibook"]
        assert mf["sent"] == 3 and mf["answered_out"] == 2 and mf["failed_out"] == 1
        assert mf["avg_latency_ms"] is not None
        assert om["received"] == 3 and om["answered_in"] == 2 and om["failed_in"] == 1

        # per-route usage
        routes = list(st["by_route"].values())
        assert len(routes) == 1 and routes[0]["calls"] == 3 and routes[0]["answered"] == 2
        assert "⇄" in routes[0]["route"]

        # state snapshot embeds the same telemetry + persisted events
        snap = (await hc.get("/api/state")).json()
        assert snap["stats"]["answered"] == 2
        types = [e["type"] for e in snap["events"]]
        assert "message.reply" in types and "message.failed" in types

        # CDR CSV export
        cdr = await hc.get("/api/cdr.csv")
        assert cdr.status_code == 200 and "text/csv" in cdr.headers["content-type"]
        lines = [ln for ln in cdr.text.splitlines() if ln.strip()]
        assert lines[0].startswith("message_id,created_at,from,to")
        assert len(lines) == 4  # header + 3 rows
        assert "peer_http" in cdr.text
        assert "delivery_ms" in lines[0] and "latency_ms" in lines[0]

        # the persisted event log is readable straight from the store
        assert env["core"].store.list_events(50)
