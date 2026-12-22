"""FastAPI app: health endpoint + the /mcp/<system-id> MCP dispatcher."""
from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from starlette.types import Receive, Scope, Send

from .config import Settings, load_seed, load_settings
from .conversation import Conversation
from .hub import Hub, utcnow
from .mcp_servers import build_system_server
from .onboarding import render_hello
from .registry import SYSTEM_ID_RE, Registry
from .store import Store

VERSION = "0.1.0"


@dataclass
class Core:
    settings: Settings
    store: Store
    hub: Hub
    registry: Registry
    conv: Conversation


def _seed_store(store: Store, settings: Settings) -> None:
    if store.count_systems() > 0:
        return
    now = utcnow()
    for e in load_seed(settings.seed_path):
        if not e.get("id") or not e.get("opencode_url"):
            continue
        if store.get_system(e["id"]):
            continue
        store.insert_system({
            "id": e["id"], "label": e.get("label") or e["id"], "introduction": e.get("introduction", ""),
            "tags": e.get("tags") or [], "opencode_url": e["opencode_url"],
            "opencode_password": e.get("opencode_password", ""), "online": 0,
            "registered_at": now, "updated_at": now,
        })


class MCPDispatcher:
    """ASGI app mounted at /mcp: routes /mcp/<system-id> to that system's MCP server.

    Each line gets its own MCPServer (tools bound to the system id). Servers are created lazily and
    kept for the process lifetime; the unregistered state is handled by the tools themselves
    (register_self always works, the rest answer 'not_registered').
    """

    def __init__(self, core: Core, host: str = "0.0.0.0"):
        self.core = core
        self._host = host or "0.0.0.0"
        self._apps: dict[str, StreamableHTTPASGIApp] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._create_lock = asyncio.Lock()

    async def _app_for(self, system_id: str) -> StreamableHTTPASGIApp:
        app = self._apps.get(system_id)
        if app is not None:
            return app
        async with self._create_lock:
            app = self._apps.get(system_id)
            if app is not None:
                return app
            server = build_system_server(system_id, self.core)
            # calling streamable_http_app builds the session manager; a non-loopback host disables the
            # localhost-only DNS rebinding guard (this endpoint is tailnet-facing).
            server.streamable_http_app(streamable_http_path="/mcp", host=self._host)
            mgr = server.session_manager
            app = StreamableHTTPASGIApp(mgr)
            ready = asyncio.Event()
            task = asyncio.create_task(self._hold(mgr, ready), name=f"mcp-{system_id}")
            await ready.wait()  # session-manager task group is live before the first request
            self._apps[system_id] = app
            self._tasks[system_id] = task
            return app

    @staticmethod
    async def _hold(mgr, ready: asyncio.Event) -> None:
        try:
            async with mgr.run():
                ready.set()
                await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise

    async def shutdown(self) -> None:
        tasks = list(self._tasks.values())
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._tasks.clear()
        self._apps.clear()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        path = scope.get("path", "")
        rest = path[len("/mcp"):] if path.startswith("/mcp") else path
        parts = [p for p in rest.split("/") if p]
        if not parts:
            body = json.dumps({"ok": False, "error": "no_line", "detail": "use /mcp/<system-id>"}).encode()
            await send({
                "type": "http.response.start", "status": 404,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
            })
            await send({"type": "http.response.body", "body": body})
            return
        system_id = parts[0].lower()
        await (await self._app_for(system_id))(scope, receive, send)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    store = Store(settings.db_path)
    _seed_store(store, settings)
    hub = Hub()
    registry = Registry(
        store, hub, presence_interval=settings.presence_interval, http_timeout=settings.http_timeout,
    )
    conv = Conversation(
        store, hub, registry,
        default_timeout_s=settings.default_timeout_s, max_timeout_s=settings.max_timeout_s,
    )
    core = Core(settings=settings, store=store, hub=hub, registry=registry, conv=conv)
    dispatcher = MCPDispatcher(core, host=settings.host)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        presence_task = asyncio.create_task(registry.presence_loop(), name="presence")
        try:
            yield
        finally:
            presence_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await presence_task
            await dispatcher.shutdown()
            await registry.aclose()
            store.close()

    app = FastAPI(title="eve-call", version=VERSION, lifespan=lifespan)
    app.state.core = core
    app.state.dispatcher = dispatcher

    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "service": "eve-call", "version": VERSION, "systems": store.count_systems()}

    @app.get("/")
    async def root():
        return JSONResponse({
            "service": "eve-call", "version": VERSION,
            "hello": "/hello", "mcp": "/mcp/<system-id>", "note": "Jarvis dashboard lands in M3",
        })

    def _skill_file() -> Path | None:
        p = Path(settings.skill_path)
        candidates = [p] if p.is_absolute() else [Path.cwd() / p, Path(__file__).resolve().parents[2] / p]
        for c in candidates:
            if c.exists():
                return c
        return None

    @app.get("/hello")
    async def hello(request: Request):
        base = str(request.base_url)
        return Response(
            render_hello(base, None, core.registry.list()),
            media_type="text/markdown; charset=utf-8",
        )

    @app.get("/hello/{system_id}")
    async def hello_for(system_id: str, request: Request):
        sid = system_id.strip().lower()
        if not SYSTEM_ID_RE.match(sid):
            return JSONResponse(
                {"ok": False, "error": "bad_system_id",
                 "detail": "system id must be lowercase letters/digits/dashes (max 32), e.g. omnibook"},
                status_code=400,
            )
        base = str(request.base_url)
        return Response(
            render_hello(base, sid, core.registry.list()),
            media_type="text/markdown; charset=utf-8",
        )

    @app.get("/skill/SKILL.md")
    async def skill_md():
        p = _skill_file()
        if p is None:
            return JSONResponse(
                {"ok": False, "error": "skill_missing", "detail": settings.skill_path}, status_code=404,
            )
        return Response(p.read_text(encoding="utf-8"), media_type="text/markdown; charset=utf-8")

    app.mount("/mcp", dispatcher)
    return app
