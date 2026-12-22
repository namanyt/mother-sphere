"""Token & plan-usage tests: tokens/cost from assistant messages, Go plan meters from usage/limits."""
from __future__ import annotations

import httpx

from tests.helpers import call_json, mcp_session, register


async def test_tokens_cost_and_plan_usage(env):
    om = env["mocks"]["omnibook"]["state"]
    om.token_usage = {"input": 100, "output": 25, "reasoning": 5, "cache": {"read": 40, "write": 2}}
    om.cost_per_turn = 0.0025
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")

    reg = env["core"].registry.get("omnibook")
    assert reg["plan"]["go"]["weekly"]["percent"] == 34.5
    assert reg["plan"]["workspace"]["id"] == "ws_demo"

    async with mcp_session(env["mcp"]("mainframe")) as s:
        for i in range(2):
            r = await call_json(s, "ask_agent", system="omnibook", message=f"token check {i}")
            assert r["ok"] and r["state"] == "answered"

    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        body = (await hc.get("/api/stats")).json()
        st = body["stats"]
        assert st["total_input_tokens"] == 200
        assert st["total_output_tokens"] == 50
        assert st["total_reasoning_tokens"] == 10
        assert st["total_cache_read_tokens"] == 80
        assert st["total_cache_write_tokens"] == 4
        assert st["total_tokens"] == 250
        assert abs(st["total_cost_usd"] - 0.005) < 1e-6
        # per-system: the answering side carries the spend
        om_stat = st["by_system"]["omnibook"]
        assert om_stat["tokens_in"] == 200 and om_stat["tokens_out"] == 50
        assert abs(om_stat["cost_usd"] - 0.005) < 1e-6
        assert st["by_system"]["mainframe"]["tokens_in"] == 0
        assert st["by_model"]["mock/mock"]["calls"] == 2
        assert st["by_model"]["mock/mock"]["tokens_in"] == 200

        # plan usage (Go meters) exposed via /api/stats and /api/state
        assert body["plans"]["omnibook"]["go"]["rolling"]["percent"] == 12.0
        assert body["plans"]["mainframe"]["go"]["monthly"]["percent"] == 41.2

        state = (await hc.get("/api/state")).json()
        om_sys = [s for s in state["systems"] if s["id"] == "omnibook"][0]
        assert om_sys["plan"]["go"]["weekly"]["limited"] is False
        assert state["recent"][0]["tokens_in"] == 100 and state["recent"][0]["model"] == "mock/mock"
        assert abs(state["recent"][0]["cost_usd"] - 0.0025) < 1e-9

        cdr = await hc.get("/api/cdr.csv")
        header = cdr.text.splitlines()[0]
        for col in ("input_tokens", "output_tokens", "reasoning_tokens", "cost_usd", "model"):
            assert col in header
        assert "mock/mock" in cdr.text and "0.0025" in cdr.text
