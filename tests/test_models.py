"""Per-line model selection: list_models/set_model tools, HTTP /api/models, session switching + creation."""
from __future__ import annotations

import httpx

from tests.helpers import call_json, mcp_session, register


async def test_models_list_and_set_tools(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")
    om = env["mocks"]["omnibook"]["state"]
    mf = env["mocks"]["mainframe"]["state"]
    core = env["core"]

    async with mcp_session(env["mcp"]("mainframe")) as sm:
        # catalog for the OmniBook line
        lm = await call_json(sm, "list_models", system="omnibook")
        assert lm["ok"] is True and lm["system"] == "omnibook"
        refs = {m["ref"] for m in lm["models"]}
        assert {"mock/mock", "mock/mock-pro", "otherprov/other", "provA/twin", "provB/twin"} <= refs
        assert lm["default"] == "mock/mock" and lm["current"] is None
        m0 = next(m for m in lm["models"] if m["ref"] == "mock/mock")
        assert m0["variants"] == ["low", "high"]

        # bare unique id resolves; unknown / ambiguous / bad variant errors
        r = await call_json(sm, "set_model", system="omnibook", model="mock-pro")
        assert r["ok"] is True and r["model"] == "mock/mock-pro"
        assert r["switched_sessions"] == 0  # no thread session yet
        bad = await call_json(sm, "set_model", system="omnibook", model="nope")
        assert bad["ok"] is False and bad["error"] == "unknown_model"
        amb = await call_json(sm, "set_model", system="omnibook", model="twin")
        assert amb["ok"] is False and amb["error"] == "ambiguous_model"
        prov = await call_json(sm, "set_model", system="omnibook", model="provB/twin")
        assert prov["ok"] is True and prov["model"] == "provB/twin"
        bv = await call_json(sm, "set_model", system="omnibook", model="mock/mock", variant="ultra")
        assert bv["ok"] is False and bv["error"] == "bad_variant"
        # put it back to mock/mock-pro for the session tests
        r = await call_json(sm, "set_model", system="omnibook", model="mock-pro")
        assert r["ok"] is True and r["model"] == "mock/mock-pro"

    # A new thread session is created WITH the configured model
    async with mcp_session(env["mcp"]("mainframe")) as sm:
        a = await call_json(sm, "ask_agent", system="omnibook", message="hello model test")
        assert a["ok"] and a["state"] == "answered"
    om_sessions = list(om.sessions.values())
    assert len(om_sessions) == 1
    ses_b = om_sessions[0]
    assert ses_b["model"] == {"providerID": "mock", "id": "mock-pro"}

    async with mcp_session(env["mcp"]("mainframe")) as sm:
        # changing the line's model switches the existing thread session right away
        r = await call_json(sm, "set_model", system="omnibook", model="mock/mock", variant="high")
        assert r["ok"] is True and r["model"] == "mock/mock#high" and r["switched_sessions"] == 1
        assert om.model_switches[-1] == {"session": ses_b["id"],
                                         "model": {"providerID": "mock", "id": "mock", "variant": "high"}}
        assert ses_b["model"] == {"providerID": "mock", "id": "mock", "variant": "high"}
        assert core.registry.get("omnibook")["model"] == "mock/mock#high"

        # set mainframe's line BEFORE any thread session exists there
        r = await call_json(sm, "set_model", system="mainframe", model="mock/mock-pro")
        assert r["ok"] is True and r["switched_sessions"] == 0

    # omnibook -> mainframe creates mainframe's first thread session with the configured model
    async with mcp_session(env["mcp"]("omnibook")) as so:
        a = await call_json(so, "ask_agent", system="mainframe", message="reverse model test")
        assert a["ok"] and a["state"] == "answered"
        le = await call_json(so, "list_agents")
        agents = {e["system"]: e for e in le["agents"]}
        assert agents["mainframe"]["model"] == "mock/mock-pro"
    mf_sessions = list(mf.sessions.values())
    assert len(mf_sessions) == 1
    assert mf_sessions[0]["model"] == {"providerID": "mock", "id": "mock-pro"}

    async with mcp_session(env["mcp"]("mainframe")) as sm:
        # reset to default clears the setting and switches open sessions to the instance default
        r = await call_json(sm, "set_model", system="omnibook", model="default")
        assert r["ok"] is True and r["model"] is None and r["switched_sessions"] == 1
        assert ses_b["model"] == {"providerID": "mock", "id": "mock"}
        assert core.registry.get("omnibook")["model"] is None


async def test_models_http_api_and_state(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")

    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        r = await hc.get("/api/models/omnibook")
        d = r.json()
        assert r.status_code == 200 and d["ok"] is True
        assert any(m["ref"] == "mock/mock-pro" for m in d["models"])
        assert d["current"] is None and d["default"] == "mock/mock"

        r = await hc.post("/api/models/omnibook", json={"model": "mock/mock-pro"})
        d = r.json()
        assert d["ok"] is True and d["model"] == "mock/mock-pro"

        state = (await hc.get("/api/state")).json()
        om = next(s for s in state["systems"] if s["id"] == "omnibook")
        assert om["model"] == "mock/mock-pro"

        bad = await hc.post("/api/models/omnibook", json={"model": "nope"})
        assert bad.json()["ok"] is False and bad.json()["error"] == "unknown_model"

        miss = await hc.get("/api/models/ghost")
        assert miss.status_code == 404 and miss.json()["error"] == "unknown_system"


async def test_models_query_filter(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")

    async with mcp_session(env["mcp"]("mainframe")) as s:
        lm = await call_json(s, "list_models", system="omnibook", query="mock-pro")
        assert lm["ok"] is True
        assert [m["ref"] for m in lm["models"]] == ["mock/mock-pro"]
        assert lm["total"] == 5 and lm["query"] == "mock-pro"

        lm2 = await call_json(s, "list_models", system="omnibook", query="twin")
        assert {m["ref"] for m in lm2["models"]} == {"provA/twin", "provB/twin"}

        lm3 = await call_json(s, "list_models", system="omnibook", query="zzz-nothing")
        assert lm3["ok"] is True and lm3["models"] == []

    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        d = (await hc.get("/api/models/omnibook", params={"q": "mock"})).json()
        assert {m["ref"] for m in d["models"]} == {"mock/mock", "mock/mock-pro"}
        d2 = (await hc.get("/api/models/omnibook", params={"q": "provB twin"})).json()
        assert [m["ref"] for m in d2["models"]] == ["provB/twin"]
