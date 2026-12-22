"""M2 tests: async replies + ping-back into caller session, inbox, status, unregister, depth, burst fuse."""
from __future__ import annotations

import asyncio

from tests.helpers import call_json, mcp_session, register


async def _wait_for(pred, timeout: float = 4.0) -> bool:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if pred():
            return True
        await asyncio.sleep(0.05)
    return False


async def test_async_reply_pings_caller_session(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")
    core = env["core"]
    mf_mock = env["mocks"]["mainframe"]["state"]
    mf_mock.add_session("ses_caller_origin")
    env["mocks"]["omnibook"]["state"].work_delay = 0.5

    async with mcp_session(env["mcp"]("mainframe")) as s:
        res = await call_json(
            s, "ask_agent", _meta={"ai.opencode/sessionID": "ses_caller_origin"},
            system="omnibook", message="async ping test", wait=False,
        )
        assert res["ok"] is True and res["state"] == "delivered"
        mid = res["message_id"]

        def pinged():
            row = core.store.get_message(mid) or {}
            return row.get("state") == "answered" and row.get("notified") == 1

        assert await _wait_for(pinged)
        m = core.store.get_message(mid)
        assert m["async_reply"] == 1 and m["notified"] == 1
        assert "async ping test" in (m["reply_text"] or "")

        # the notification landed in the caller's origin session on MAINFRAME
        notes = [r for r in mf_mock.received if r["session"] == "ses_caller_origin"]
        assert notes, "no notification synthetic sent to the caller session"
        assert notes[-1]["description"] == "line@omnibook replied"
        assert "line@omnibook replied" in notes[-1]["text"]
        assert notes[-1]["metadata"]["mother_sphere"]["kind"] == "reply_notify"

        inbox = await call_json(s, "agent_inbox")
        assert inbox["ok"] and any(i["message_id"] == mid for i in inbox["inbox"])


async def test_async_reply_inbox_fallback_without_caller_session(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")
    core = env["core"]

    async with mcp_session(env["mcp"]("mainframe")) as s:
        res = await call_json(s, "ask_agent", system="omnibook", message="inbox fallback", wait=False)
        assert res["ok"] and res["state"] == "delivered"
        mid = res["message_id"]
        assert await _wait_for(lambda: (core.store.get_message(mid) or {}).get("state") == "answered")
        m = core.store.get_message(mid)
        assert m["async_reply"] == 1 and m["notified"] == 0
        inbox = await call_json(s, "agent_inbox")
        assert any(i["message_id"] == mid and "inbox fallback" in (i["reply"] or "") for i in inbox["inbox"])


async def test_timeout_then_late_reply_settles_and_pings(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")
    core = env["core"]
    mf_mock = env["mocks"]["mainframe"]["state"]
    mf_mock.add_session("ses_origin_late")
    env["mocks"]["omnibook"]["state"].work_delay = 1.6

    async with mcp_session(env["mcp"]("mainframe")) as s:
        res = await call_json(
            s, "ask_agent", _meta={"ai.opencode/sessionID": "ses_origin_late"},
            system="omnibook", message="slow task", timeout_s=1,
        )
        assert res["ok"] is True and res["state"] == "awaiting"
        mid = res["message_id"]
        assert (core.store.get_message(mid) or {}).get("state") == "awaiting"

        # the reply lands after the wait timed out → settler records it and pings the caller
        def late_pinged():
            row = core.store.get_message(mid) or {}
            return row.get("state") == "answered" and row.get("notified") == 1

        assert await _wait_for(late_pinged, timeout=5.0)
        m = core.store.get_message(mid)
        assert m["async_reply"] == 1 and m["notified"] == 1
        notes = [r for r in mf_mock.received if r["session"] == "ses_origin_late"]
        assert notes and "slow task" in notes[-1]["text"]


async def test_set_status_and_list(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")

    async with mcp_session(env["mcp"]("mainframe")) as s:
        r = await call_json(s, "set_status", text="running the switchboard drill")
        assert r["ok"] and r["status"] == "running the switchboard drill"
        assert env["core"].registry.get("mainframe")["status"] == "running the switchboard drill"

    async with mcp_session(env["mcp"]("omnibook")) as s:
        out = await call_json(s, "list_agents")
        agents = {e["system"]: e for e in out["agents"]}
        assert agents["mainframe"]["status"] == "running the switchboard drill"


async def test_unregister_self(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")

    async with mcp_session(env["mcp"]("omnibook")) as s:
        r = await call_json(s, "unregister_self")
        assert r["ok"] is True
    assert env["core"].registry.get("omnibook") is None

    async with mcp_session(env["mcp"]("mainframe")) as s:
        out = await call_json(s, "list_agents")
        assert all(e["system"] != "omnibook" for e in out["agents"])
        r = await call_json(s, "ask_agent", system="omnibook", message="still there?")
        assert r["ok"] is False and r["error"] == "unknown_system"


async def test_depth_guard(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")
    core = env["core"]

    # mainframe asks omnibook (wait=false) → delivered into omnibook's thread session S_B
    async with mcp_session(env["mcp"]("mainframe")) as sm:
        r = await call_json(sm, "ask_agent", system="omnibook", message="do a thing", wait=False)
        assert r["ok"]
    s_b = core.store.get_thread("mainframe", "omnibook", "")["session_b"]
    assert s_b

    # omnibook, answering from that thread session, asks mainframe → depth 1 (and allowed)
    async with mcp_session(env["mcp"]("omnibook")) as so:
        r = await call_json(
            so, "ask_agent", _meta={"ai.opencode/sessionID": s_b},
            system="mainframe", message="question back from omni",
        )
        assert r["ok"] is True and r["state"] == "answered"
    last = core.store.list_recent_messages(1)[0]
    assert last["from_sys"] == "omnibook" and last["depth"] == 1

    # a fake depth-3 parent in session "ses_deep" → the next ask would be depth 4 → refused
    core.store.update_message(last["id"], depth=3, opencode_session_id="ses_deep")
    async with mcp_session(env["mcp"]("omnibook")) as so:
        r2 = await call_json(
            so, "ask_agent", _meta={"ai.opencode/sessionID": "ses_deep"},
            system="mainframe", message="too deep",
        )
        assert r2["ok"] is False and r2["error"] == "depth_limit"


async def test_burst_fuse(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")
    conv = env["core"].conv
    conv.burst_limit = 3
    conv.burst_window_s = 60.0

    async with mcp_session(env["mcp"]("mainframe")) as s:
        for i in range(3):
            r = await call_json(s, "ask_agent", system="omnibook", message=f"burst {i}", wait=False)
            assert r["ok"] is True
        blocked = await call_json(s, "ask_agent", system="omnibook", message="burst overflow", wait=False)
        assert blocked["ok"] is False and blocked["error"] == "burst_limit"


def test_extract_reply_waits_for_idle():
    """Streaming partials (assistant text before the turn's idle marker) must not count as a reply."""
    from mother_sphere.harnesses.opencode import extract_reply

    synthetic = {"id": "msg_me", "type": "synthetic", "text": "hi"}
    partial = [
        {"id": "msg_a", "type": "assistant", "finish": None,
         "content": [{"type": "text", "text": "cut mid"}]},
        synthetic,
    ]
    assert extract_reply(partial, "msg_me")["kind"] == "none"

    done = [
        {"id": "msg_idle", "type": "idle", "outcome": "succeeded"},
        {"id": "msg_a", "type": "assistant", "finish": "stop",
         "content": [{"type": "text", "text": "full reply"}],
         "tokens": {"input": 10, "output": 5, "reasoning": 1, "cache": {"read": 2, "write": 0}},
         "cost": 0.001, "model": {"id": "m", "providerID": "p"}},
        synthetic,
    ]
    out = extract_reply(done, "msg_me")
    assert out["kind"] == "reply" and out["text"] == "full reply"
    assert out["usage"]["input"] == 10 and out["model"] == "p/m"

    failed = [{"id": "msg_idle", "type": "idle", "outcome": "failed"}, synthetic]
    assert extract_reply(failed, "msg_me")["kind"] == "error"
