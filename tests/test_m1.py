"""M1 smoke tests: registry self-registration + conversation core against mock OpenCode peers."""
from __future__ import annotations

import asyncio

import httpx

from tests.helpers import call_json, mcp_session


async def register(env, sid, mock_name=None, *, password=None, intro=None, tags=None, url=None):
    mock_name = mock_name or sid
    mock = env["mocks"][mock_name]
    async with mcp_session(env["mcp"](sid)) as s:
        return await call_json(
            s, "register_self",
            introduction=intro or f"Test Eve on {sid}",
            opencode_url=url or mock["url"],
            opencode_password=password if password is not None else mock["state"].password,
            tags=tags or ["test"],
        )


async def test_health_and_register_directory(env):
    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        r = await hc.get("/healthz")
        assert r.status_code == 200 and r.json()["ok"] is True
        assert (await hc.get("/")).status_code == 200

    # unregistered line: tools gated
    async with mcp_session(env["mcp"]("newbox")) as s:
        out = await call_json(s, "list_eves")
        assert out["ok"] is False and out["error"] == "not_registered"

    # bad credentials → peer_auth, nothing saved
    bad = await register(env, "badbox", "omnibook", password="wrong")
    assert bad["ok"] is False and bad["error"] == "peer_auth"
    assert env["core"].registry.get("badbox") is None

    # unreachable → peer_offline, nothing saved
    off = await register(env, "offbox", "omnibook", url="http://127.0.0.1:1")
    assert off["ok"] is False and off["error"] == "peer_offline"
    assert env["core"].registry.get("offbox") is None

    # register mainframe + omnibook
    r1 = await register(env, "mainframe", "mainframe", intro="Windows box, 32 GB", tags=["windows", "gpu"])
    assert r1["ok"] is True and r1["system"] == "mainframe"
    r2 = await register(env, "omnibook", "omnibook", intro="Arch laptop", tags=["linux", "arch"])
    assert r2["ok"] is True

    # directory from mainframe: sees omnibook only, card intact
    async with mcp_session(env["mcp"]("mainframe")) as s:
        out = await call_json(s, "list_eves")
        assert out["ok"] is True and out["you"] == "mainframe"
        eves = {e["system"]: e for e in out["eves"]}
        assert set(eves) == {"omnibook"}
        assert eves["omnibook"]["introduction"] == "Arch laptop"
        assert eves["omnibook"]["tags"] == ["linux", "arch"]
        assert eves["omnibook"]["online"] is True
        tools = await s.list_tools()
        names = {t.name for t in tools.tools}
        assert {"register_self", "list_eves", "ask_eve", "eve_thread"} <= names

    # re-register = update intro, registered_at kept
    old = env["core"].registry.get("mainframe")
    upd = await register(env, "mainframe", "mainframe", intro="Windows box, updated intro")
    assert upd["ok"] is True
    new = env["core"].registry.get("mainframe")
    assert new["introduction"] == "Windows box, updated intro"
    assert new["registered_at"] == old["registered_at"]


async def test_roundtrip_and_thread(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")

    async with mcp_session(env["mcp"]("mainframe")) as s:
        res = await call_json(s, "ask_eve", system="omnibook", message="Is the archive mounted on your side?")
        assert res["ok"] is True and res["state"] == "answered"
        assert "Is the archive mounted on your side?" in res["reply"]
        assert res["latency_ms"] is not None

        th = await call_json(s, "eve_thread", system="omnibook")
        assert th["ok"] is True and len(th["messages"]) == 1
        m = th["messages"][0]
        assert m["from"] == "mainframe" and m["to"] == "omnibook" and m["state"] == "answered"
        assert m["reply"] == res["reply"]

    core = env["core"]
    thread = core.store.get_thread("mainframe", "omnibook", "")
    assert thread["session_b"] and not thread["session_a"]
    rows = core.store.list_thread_messages(thread["id"], 50)
    assert rows and rows[0]["state"] == "answered" and rows[0]["latency_ms"] is not None

    rec = env["mocks"]["omnibook"]["state"].received[-1]
    assert rec["description"] == "Eve@mainframe → you"
    assert rec["delivery"] == "steer"
    assert rec["metadata"]["eve_call"]["from"] == "mainframe"
    assert rec["text"].startswith("[Eve@mainframe → you]")
    assert len(env["mocks"]["omnibook"]["state"].sessions) == 1


async def test_clarifying_question_multiturn(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")
    state = env["mocks"]["omnibook"]["state"]

    def behave(sess):
        syn = [m for m in sess["messages"] if m.get("type") == "synthetic"]
        if len(syn) == 1:
            return "Which directory — D: or C:?"
        last = syn[-1]["text"].splitlines()[-1]
        return f"Done — checked {last}"

    state.reply_behavior = behave

    async with mcp_session(env["mcp"]("mainframe")) as s:
        a1 = await call_json(s, "ask_eve", system="omnibook", message="Please check the save files")
        assert a1["ok"] and a1["state"] == "answered"
        assert a1["reply"] == "Which directory — D: or C:?"
        a2 = await call_json(s, "ask_eve", system="omnibook", message="D: — the Saves folder")
        assert a2["ok"] and a2["state"] == "answered"
        assert "checked D: — the Saves folder" in a2["reply"]
        th = await call_json(s, "eve_thread", system="omnibook")
        assert len(th["messages"]) == 2

    # same thread session reused; two synthetics in it
    assert len(state.sessions) == 1
    sess = next(iter(state.sessions.values()))
    assert len([m for m in sess["messages"] if m["type"] == "synthetic"]) == 2


async def test_steer_midturn(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")
    state = env["mocks"]["omnibook"]["state"]
    state.work_delay = 0.9

    def behave(sess):
        n = len([m for m in sess["messages"] if m.get("type") == "synthetic"])
        return f"reply to {n} messages"

    state.reply_behavior = behave

    async with mcp_session(env["mcp"]("mainframe")) as s1, mcp_session(env["mcp"]("mainframe")) as s2:
        t1 = asyncio.create_task(call_json(s1, "ask_eve", system="omnibook", message="first message"))
        for _ in range(100):
            if state.received:
                break
            await asyncio.sleep(0.02)
        assert len(state.received) == 1
        r2 = await call_json(
            s2, "ask_eve", system="omnibook", message="second message (steer detail)",
            wait=False, delivery="steer",
        )
        assert r2["ok"] is True and r2["state"] == "delivered"
        r1 = await t1
        assert r1["ok"] and r1["state"] == "answered"
        assert r1["reply"] == "reply to 2 messages"

    assert state.received[1]["delivery"] == "steer"
    assert "second message (steer detail)" in state.received[1]["text"]


async def test_faults_and_session_recovery(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")
    core = env["core"]
    state = env["mocks"]["omnibook"]["state"]

    async with mcp_session(env["mcp"]("mainframe")) as s:
        unk = await call_json(s, "ask_eve", system="powerbox", message="hello?")
        assert unk["ok"] is False and unk["error"] == "unknown_system"
        me = await call_json(s, "ask_eve", system="mainframe", message="talking to myself")
        assert me["ok"] is False and me["error"] == "self_message"
        empty = await call_json(s, "ask_eve", system="omnibook", message="   ")
        assert empty["ok"] is False and empty["error"] == "bad_message"
        badd = await call_json(s, "ask_eve", system="omnibook", message="x", delivery="warp")
        assert badd["ok"] is False and badd["error"] == "bad_delivery"

        ok = await call_json(s, "ask_eve", system="omnibook", message="ping 1")
        assert ok["ok"] and ok["state"] == "answered"
        old_sid = core.store.get_thread("mainframe", "omnibook", "")["session_b"]
        assert old_sid

        # session vanishes on the peer → switchboard recreates it and retries delivery
        state.sessions.pop(old_sid)
        rec = await call_json(s, "ask_eve", system="omnibook", message="ping 2 after reset")
        assert rec["ok"] and rec["state"] == "answered"
        new_sid = core.store.get_thread("mainframe", "omnibook", "")["session_b"]
        assert new_sid and new_sid != old_sid

        # transient 503 on synthetic → retried (3 attempts) then surfaces peer_http
        state.fail_next.extend([(503, "synthetic")] * 3)
        bad = await call_json(s, "ask_eve", system="omnibook", message="will fail")
        assert bad["ok"] is False and bad["error"] == "peer_http"


async def test_timeout_is_not_cancel(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")
    state = env["mocks"]["omnibook"]["state"]
    state.work_delay = 1.3

    async with mcp_session(env["mcp"]("mainframe")) as s:
        slow = await call_json(s, "ask_eve", system="omnibook", message="slow task", timeout_s=1)
        assert slow["ok"] is True and slow["state"] == "awaiting"
        mid = env["core"].store.get_message(slow["message_id"])
        assert mid["state"] == "awaiting"

    # the peer finishes later; the thread shows the record (reply watcher lands in M2)
    await asyncio.sleep(0.8)
    assert env["mocks"]["omnibook"]["state"].received


async def test_waiting_guard(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")
    state = env["mocks"]["omnibook"]["state"]
    state.work_delay = 0.8

    async with mcp_session(env["mcp"]("mainframe")) as sm, mcp_session(env["mcp"]("omnibook")) as so:
        t = asyncio.create_task(call_json(sm, "ask_eve", system="omnibook", message="do a thing"))
        for _ in range(100):
            if state.received:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.2)  # let mainframe's wait register
        back = await call_json(so, "ask_eve", system="mainframe", message="quick question back")
        assert back["ok"] is False and back["error"] == "caller_waiting"
        res = await t
        assert res["ok"] and res["state"] == "answered"


async def test_hello_onboarding_and_skill(env):
    await register(env, "mainframe", "mainframe", intro="Windows box")
    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        generic = await hc.get("/hello")
        assert generic.status_code == 200
        assert "text/markdown" in generic.headers["content-type"]
        g = generic.text
        assert "/skill/SKILL.md" in g and "/mcp/<your-system-id>" in g
        assert "register_self" in g and '"oauth": false' in g and "list_eves" in g

        named = await hc.get("/hello/omnibook")
        assert named.status_code == 200
        n = named.text
        assert "/mcp/omnibook" in n and "Your line id" in n and "`omnibook`" in n
        assert "mainframe" in n  # already on the switchboard

        bad = await hc.get("/hello/BAD_ID")
        assert bad.status_code == 400

        sk = await hc.get("/skill/SKILL.md")
        assert sk.status_code == 200
        assert sk.text.startswith("---\nname: Eve Call")
        assert "register_self" in sk.text and "ask_eve" in sk.text
