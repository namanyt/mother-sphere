"""A tiny in-process mock of the OpenCode V2 HTTP API — only the routes mother-sphere uses.

Routes mirrored:
  GET  /api/info
  POST /api/session
  POST /api/session/{id}/synthetic
  POST /api/experimental/session/{id}/wait
  GET  /api/session/{id}/message?order=desc&limit=N

Scriptable behaviour: reply_behavior(session) -> str, work_delay (seconds before a turn
completes), fail_next [(status, path_fragment)] one-shot failures, received[] log.
"""
from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from typing import Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response


def _now() -> float:
    return time.time()


class MockState:
    def __init__(self, password: str = "secret", version: str = "2.6.6-mock"):
        self.password = password
        self.version = version
        self.sessions: dict[str, dict] = {}
        self.fs_files: dict[str, bytes] = {}
        self.reply_behavior: Callable[[dict], str] | None = None
        self.work_delay: float = 0.0
        self.received: list[dict] = []
        self.fail_next: list[tuple[int, str]] = []
        self.info_calls: int = 0
        self.token_usage = {"input": 120, "output": 30, "reasoning": 4, "cache": {"read": 10, "write": 0}}
        self.cost_per_turn = 0.0015
        self.models = [
            {"id": "mock", "modelID": "mock", "providerID": "mock", "name": "Mock Chat", "enabled": True,
             "variants": [{"id": "low", "settings": {}}, {"id": "high", "settings": {}}]},
            {"id": "mock-pro", "modelID": "mock-pro", "providerID": "mock", "name": "Mock Pro", "enabled": True,
             "variants": []},
            {"id": "other", "modelID": "other", "providerID": "otherprov", "name": "Other", "enabled": True,
             "variants": []},
            {"id": "twin", "modelID": "twin", "providerID": "provA", "name": "Twin A", "enabled": True, "variants": []},
            {"id": "twin", "modelID": "twin", "providerID": "provB", "name": "Twin B", "enabled": True, "variants": []},
        ]
        self.default_model = {"id": "mock", "modelID": "mock", "providerID": "mock", "name": "Mock Chat"}
        self.model_switches: list[dict] = []
        self.usage_limits = {
            "workspace": {"id": "ws_demo", "name": "Demo workspace", "usageURL": "https://opencode.ai/console/usage"},
            "go": {
                "rolling": {"percent": 12.0, "limited": False, "resetsAt": 1797930000000},
                "weekly": {"percent": 34.5, "limited": False, "resetsAt": 1798000000000},
                "monthly": {"percent": 41.2, "limited": False, "resetsAt": 1798700000000},
            },
            "budgets": [],
        }

    def add_session(self, sid: str | None = None) -> dict:
        sid = sid or ("ses_" + uuid.uuid4().hex[:12])
        s: dict = {"id": sid, "title": "", "metadata": {}, "model": None, "messages": [], "_turn": None}
        self.sessions[sid] = s
        return s

    def default_reply(self, s: dict) -> str:
        last = next((m["text"] for m in reversed(s["messages"])
                     if m.get("type") in ("synthetic", "user")), "")
        return f"ack: {last.splitlines()[-1] if last else ''}"


async def _run_turn(state: MockState, s: dict) -> None:
    try:
        await asyncio.sleep(state.work_delay)
        reply = state.reply_behavior(s) if state.reply_behavior else state.default_reply(s)
        s["messages"].append({
            "id": "msg_" + uuid.uuid4().hex[:12], "type": "assistant",
            "content": [{"type": "text", "text": reply}], "finish": "stop",
            "agent": "build", "model": {"id": "mock", "providerID": "mock"},
            "tokens": state.token_usage, "cost": state.cost_per_turn,
            "time": {"created": _now()},
        })
        s["messages"].append({
            "id": "msg_" + uuid.uuid4().hex[:12], "type": "idle", "outcome": "ok",
            "time": {"created": _now()},
        })
    finally:
        pass


def create_mock_app(state: MockState) -> FastAPI:
    app = FastAPI(title="mock-opencode")

    def _auth_ok(request: Request) -> bool:
        h = request.headers.get("authorization", "")
        if not h.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(h[6:]).decode()
        except Exception:
            return False
        return raw == f"opencode:{state.password}"

    @app.middleware("http")
    async def auth_and_faults(request: Request, call_next):
        if request.url.path.startswith("/api/"):
            if not _auth_ok(request):
                return JSONResponse({"error": {"message": "Unauthorized"}}, status_code=401)
            for i, (code, frag) in enumerate(state.fail_next):
                if frag in request.url.path:
                    state.fail_next.pop(i)
                    return JSONResponse({"error": {"message": "scripted failure"}}, status_code=code)
        return await call_next(request)

    @app.get("/api/info")
    async def info():
        state.info_calls += 1
        return {
            "version": state.version, "pid": 1, "urls": ["http://127.0.0.1"],
            "paths": {"cwd": "."}, "hostname": "mock",
        }

    @app.post("/api/session")
    async def create_session(request: Request):
        raw = await request.body()
        body = json.loads(raw) if raw else {}
        s = state.add_session()
        s["title"] = body.get("title") or ""
        s["metadata"] = body.get("metadata") or {}
        s["model"] = body.get("model")
        return {"data": {"id": s["id"], "title": s["title"], "metadata": s["metadata"],
                         "model": s["model"], "time": {"created": _now()}}}

    @app.get("/api/model")
    async def list_models():
        return {"location": {"directory": "."}, "data": state.models}

    @app.get("/api/model/default")
    async def default_model():
        return {"location": {"directory": "."}, "data": state.default_model}

    @app.post("/api/session/{sid}/model")
    async def switch_model(sid: str, request: Request):
        s = state.sessions.get(sid)
        if s is None:
            return JSONResponse({"error": {"message": "session not found"}}, status_code=404)
        body = await request.json()
        s["model"] = body.get("model")
        state.model_switches.append({"session": sid, "model": body.get("model")})
        return Response(status_code=204)

    @app.post("/api/session/{sid}/synthetic")
    async def synthetic(sid: str, request: Request):
        s = state.sessions.get(sid)
        if s is None:
            return JSONResponse({"error": {"message": "session not found"}}, status_code=404)
        body = await request.json()
        msg_id = body.get("id") or ("msg_" + uuid.uuid4().hex[:12])
        if any(m.get("id") == msg_id for m in s["messages"]):
            return {"data": {"id": msg_id}}  # idempotent
        state.received.append({"session": sid, **body})
        s["messages"].append({
            "id": msg_id, "type": "synthetic", "text": body.get("text", ""),
            "description": body.get("description", ""), "metadata": body.get("metadata") or {},
            "time": {"created": _now()},
        })
        turn = s.get("_turn")
        if turn is None or turn.done():
            s["_turn"] = asyncio.create_task(_run_turn(state, s))
        return {"data": {"id": msg_id}}

    @app.post("/api/session/{sid}/prompt")
    async def prompt(sid: str, request: Request):
        s = state.sessions.get(sid)
        if s is None:
            return JSONResponse({"error": {"message": "session not found"}}, status_code=404)
        body = await request.json()
        msg_id = body.get("id") or ("msg_" + uuid.uuid4().hex[:12])
        if any(m.get("id") == msg_id for m in s["messages"]):
            return {"data": {"id": msg_id}}  # idempotent
        state.received.append({"session": sid, **body})
        s["messages"].append({
            "id": msg_id, "type": "user", "text": body.get("text", ""),
            "files": body.get("files") or [], "metadata": body.get("metadata") or {},
            "time": {"created": _now()},
        })
        turn = s.get("_turn")
        if turn is None or turn.done():
            s["_turn"] = asyncio.create_task(_run_turn(state, s))
        return {"data": {"id": msg_id}}

    @app.get("/api/fs/read/{path:path}")
    async def fs_read(path: str):
        for key in (path, "/" + path.lstrip("/"), "/" + path):
            if key in state.fs_files:
                return Response(content=state.fs_files[key], media_type="application/octet-stream")
        return JSONResponse({"error": {"message": f"file not found: {path}"}}, status_code=404)

    @app.get("/api/experimental/usage/limits")
    async def usage_limits():
        return {"location": {"directory": "."}, "data": state.usage_limits}

    @app.post("/api/experimental/session/{sid}/wait")
    async def wait(sid: str):
        s = state.sessions.get(sid)
        if s is None:
            return JSONResponse({"error": {"message": "session not found"}}, status_code=404)
        while True:
            t = s.get("_turn")
            if t is None or t.done():
                await asyncio.sleep(0.02)
                t = s.get("_turn")
                if t is None or t.done():
                    break
            else:
                await asyncio.sleep(0.03)
        return Response(status_code=204)

    @app.get("/api/session/{sid}/message")
    async def messages(sid: str, order: str = "desc", limit: int = 50):
        s = state.sessions.get(sid)
        if s is None:
            return JSONResponse({"error": {"message": "session not found"}}, status_code=404)
        msgs = list(s["messages"])
        if order == "desc":
            msgs.reverse()
        return {"data": msgs[:limit], "cursor": {}}

    return app
