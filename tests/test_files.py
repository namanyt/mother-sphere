"""File attachments between lines: upload/download API, ask_agent files, attach_file replies, bridge queue/outcome."""
from __future__ import annotations

import asyncio
import base64

import httpx

from tests.helpers import call_json, mcp_session, register


async def test_ask_agent_files_attachment(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")
    env["core"].conv.public_url = "http://switchboard.test:5090"
    payload = b"hello attachment\n"
    env["mocks"]["mainframe"]["state"].fs_files["/tmp/report.txt"] = payload

    async with mcp_session(env["mcp"]("mainframe")) as s:
        res = await call_json(
            s, "ask_agent", system="omnibook", message="here is the report",
            files=["/tmp/report.txt"],
        )
        assert res["ok"] and res["state"] == "answered"
        mid = res["message_id"]
        assert res["files"] and res["files"][0]["name"] == "report.txt"
        assert res["files"][0]["mime"] == "text/plain"
        assert res["files"][0]["size"] == len(payload)
        fid = res["files"][0]["id"]
        assert res["files"][0]["url"].endswith("/api/files/" + fid)

    # The target OpenCode line received the message as a prompt with a native file attachment
    # AND a download-URL manifest in the text (fallback for models that can't read attachments).
    omni = env["mocks"]["omnibook"]["state"]
    msgs = [m for sess in omni.sessions.values() for m in sess["messages"] if m.get("id") == mid]
    assert msgs and msgs[0]["type"] == "user"
    assert msgs[0]["files"][0]["name"] == "report.txt"
    assert msgs[0]["files"][0]["uri"] == "data:text/plain;base64," + base64.b64encode(payload).decode()
    text = msgs[0]["text"]
    assert text.startswith("[line@mainframe → you]\nhere is the report")
    assert "[mother-sphere] Attachments (1)" in text
    assert f"- report.txt (text/plain, {len(payload)} bytes): http://switchboard.test:5090/api/files/{fid}" in text
    assert "If your model can't read an attachment natively, download it from its URL." in text

    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        d = (await hc.get(f"/api/message/{mid}")).json()
        assert d["ok"] and d["message"]["files"][0]["id"] == fid
        dl = await hc.get(f"/api/files/{fid}")
        assert dl.status_code == 200 and dl.content == payload
        assert "report.txt" in dl.headers.get("content-disposition", "")
        # Manual raw upload endpoint.
        up = await hc.post("/api/files", params={"name": "manual.txt"}, content=b"manual bytes")
        assert up.status_code == 200
        uf = up.json()["file"]
        assert uf["name"] == "manual.txt" and uf["mime"] == "text/plain" and uf["size"] == 12
        assert (await hc.get(uf["url"])).content == b"manual bytes"
        # Missing file and oversized upload errors.
        assert (await hc.get("/api/files/file_doesnotexist")).status_code == 404
        empty = await hc.post("/api/files", params={"name": "empty.txt"}, content=b"")
        assert empty.status_code == 400 and empty.json()["error"] == "empty_file"


async def test_attach_file_to_sync_reply(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")
    env["mocks"]["omnibook"]["state"].work_delay = 0.6
    env["mocks"]["omnibook"]["state"].fs_files["/tmp/reply.bin"] = b"\x00\x01binary"
    core = env["core"]

    async with mcp_session(env["mcp"]("mainframe")) as s:
        task = asyncio.create_task(call_json(s, "ask_agent", system="omnibook", message="send the binary"))
        msg = None
        for _ in range(100):
            msg = next(
                (m for m in core.store.list_recent_messages(5)
                 if m["from_sys"] == "mainframe" and m["to_sys"] == "omnibook" and m["state"] == "delivered"),
                None,
            )
            if msg:
                break
            await asyncio.sleep(0.02)
        assert msg is not None and msg.get("opencode_session_id")

        async with mcp_session(env["mcp"]("omnibook")) as s2:
            att = await call_json(
                s2, "attach_file", _meta={"ai.opencode/sessionID": msg["opencode_session_id"]},
                path="/tmp/reply.bin",
            )
        assert att["ok"] and att["message_id"] == msg["id"]
        res = await task
        assert res["ok"] and res["state"] == "answered"
        assert res["reply_files"] and res["reply_files"][0]["name"] == "reply.bin"
        assert res["reply_files"][0]["size"] == 8
        assert res["reply_files"][0]["url"].endswith("/api/files/" + res["reply_files"][0]["id"])


async def test_async_reply_files_notification_and_inbox(env):
    await register(env, "mainframe", "mainframe")
    await register(env, "omnibook", "omnibook")
    env["core"].conv.public_url = "http://switchboard.test:5090"
    core = env["core"]
    mf = env["mocks"]["mainframe"]["state"]
    om = env["mocks"]["omnibook"]["state"]
    mf.add_session("ses_origin_files")
    om.work_delay = 0.5
    om.fs_files["/tmp/out.png"] = b"PNGDATA"

    async with mcp_session(env["mcp"]("mainframe")) as s:
        res = await call_json(
            s, "ask_agent", _meta={"ai.opencode/sessionID": "ses_origin_files"},
            system="omnibook", message="file back", wait=False,
        )
        assert res["ok"] and res["state"] == "delivered"
        mid = res["message_id"]
        msg = core.store.get_message(mid)
        assert msg and msg.get("opencode_session_id")

        async with mcp_session(env["mcp"]("omnibook")) as s2:
            att = await call_json(
                s2, "attach_file", _meta={"ai.opencode/sessionID": msg["opencode_session_id"]},
                path="/tmp/out.png",
            )
        assert att["ok"]

        def done():
            row = core.store.get_message(mid) or {}
            return row.get("state") == "answered" and row.get("notified") == 1

        for _ in range(100):
            if done():
                break
            await asyncio.sleep(0.05)
        assert done()

        notes = [r for r in mf.received if r.get("session") == "ses_origin_files"]
        assert notes and notes[-1].get("files")
        assert notes[-1]["files"][0]["name"] == "out.png"
        assert notes[-1]["files"][0]["uri"] == "data:image/png;base64," + base64.b64encode(b"PNGDATA").decode()
        note_text = notes[-1].get("text") or ""
        assert "[mother-sphere] Attachments (1)" in note_text
        assert (
            f"- out.png (image/png, 7 bytes): http://switchboard.test:5090/api/files/{att['file']['id']}"
            in note_text
        )

        inbox = await call_json(s, "agent_inbox")
        item = next(i for i in inbox["inbox"] if i["message_id"] == mid)
        assert item["reply_files"][0]["name"] == "out.png"
        assert item["reply_files"][0]["url"].endswith("/api/files/" + item["reply_files"][0]["id"])

        thread = await call_json(s, "agent_thread", system="omnibook")
        row = next(m for m in thread["messages"] if m["state"] == "answered" and m["reply_files"])
        assert row["reply_files"][0]["name"] == "out.png"


async def test_attachment_manifest_url_precedence(env):
    conv = env["core"].conv
    meta = [{"id": "file_abc", "name": "a b.txt", "mime": "text/plain", "size": 1234}]
    conv.public_url = ""
    conv._last_base_url = "http://last.test:5090"
    block = conv._attachment_block(meta, "http://req.test:5090")
    assert "[mother-sphere] Attachments (1)" in block
    assert "- a b.txt (text/plain, 1,234 bytes): http://req.test:5090/api/files/file_abc" in block
    assert "http://last.test:5090/api/files/file_abc" in conv._attachment_block(meta)
    conv.public_url = "http://public.test:5090"
    assert "http://public.test:5090/api/files/file_abc" in conv._attachment_block(meta, "http://req.test:5090")


async def test_bridge_adapter_and_outcome_files():
    from mother_sphere.harnesses.bridge import BridgeAdapter, BridgeHub, make_outcome

    hub = BridgeHub()
    adapter = BridgeAdapter("box", hub)
    adapter.line.touch()
    await adapter.send(
        "brs_x", message_id="msg_1", text="hi", description="d", metadata={},
        files=[{"id": "file_1", "name": "a.txt", "mime": "text/plain", "size": 3, "data": b"abc"}],
    )
    item = adapter.line.queue.get_nowait()
    assert item["files"] == [{"id": "file_1", "name": "a.txt", "mime": "text/plain", "size": 3}]
    out = make_outcome({"kind": "reply", "text": "done", "files": ["file_1", {"id": "file_2"}]})
    assert out["files"] == ["file_1", "file_2"]


def test_python_bridge_attachment_markers():
    """sphere_bridge strips [[attach: path]] markers and returns uploaded file ids."""
    import importlib.util
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "bridge" / "sphere_bridge.py"
    spec = importlib.util.spec_from_file_location("sphere_bridge_files", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    b = mod.Bridge.__new__(mod.Bridge)
    b.log = lambda m: None
    b.vlog = lambda m: None
    uploaded = []
    b._upload_file = lambda path: uploaded.append(path) or "file_1"
    clean, ids = b._extract_attachments("here it is\n[[attach: /tmp/a.png]]\nthanks")
    assert clean == "here it is\nthanks"
    assert ids == ["file_1"] and uploaded == ["/tmp/a.png"]
