"""Pytest fixtures: live uvicorn servers (mock OpenCode peers + the mother-sphere app) in-loop."""
from __future__ import annotations

import asyncio

import pytest_asyncio
import uvicorn

from mother_sphere.app import create_app
from mother_sphere.config import Settings
from tests.mock_opencode import MockState, create_mock_app


async def start_uvicorn(app):
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(250):
        if server.started:
            break
        await asyncio.sleep(0.02)
    if not server.started:
        task.cancel()
        raise RuntimeError("uvicorn did not start")
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, task, port


async def stop_uvicorn(server, task):
    server.should_exit = True
    try:
        await asyncio.wait_for(task, timeout=10)
    except Exception:
        task.cancel()
        try:
            await task
        except Exception:
            pass


@pytest_asyncio.fixture
async def env(tmp_path):
    states = {"mainframe": MockState("pw-main"), "omnibook": MockState("pw-omni")}
    mocks = {}
    for name, st in states.items():
        srv, task, port = await start_uvicorn(create_mock_app(st))
        mocks[name] = {"state": st, "server": srv, "task": task, "url": f"http://127.0.0.1:{port}"}

    settings = Settings(
        host="0.0.0.0", port=5090, db_path=str(tmp_path / "mother-sphere.db"),
        seed_path=None, presence_interval=3600.0,
    )
    app = create_app(settings)
    esrv, etask, eport = await start_uvicorn(app)
    base = f"http://127.0.0.1:{eport}"

    yield {
        "base": base, "app": app, "core": app.state.core,
        "mcp": lambda sid: f"{base}/mcp/{sid}",
        "mocks": mocks,
    }

    await stop_uvicorn(esrv, etask)
    for m in mocks.values():
        await stop_uvicorn(m["server"], m["task"])
