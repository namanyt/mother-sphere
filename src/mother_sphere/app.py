"""FastAPI app: health, onboarding, state/SSE for the dashboard, static UI + the /mcp dispatcher."""
from __future__ import annotations

import asyncio
import contextlib
import csv
import io
import json
import mimetypes
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from starlette.types import Receive, Scope, Send

from .config import Settings, load_seed, load_settings
from .conversation import Conversation
from .errors import SphereError, error_payload
from .harnesses import make_outcome
from .hub import Hub, utcnow
from .mcp_servers import build_system_server
from .onboarding import render_hello
from .registry import SYSTEM_ID_RE, Registry
from .store import Store

VERSION = "0.1.0"
STATIC_DIR = Path(__file__).parent / "static"


@dataclass
class Core:
    """Process-wide singletons shared by the HTTP routes, the MCP tools and the dispatcher."""
    settings: Settings
    store: Store
    hub: Hub
    registry: Registry
    conv: Conversation


def _seed_store(store: Store, settings: Settings) -> None:
    """Seed the registry from settings.seed_path on an empty database only."""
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
        """Lazily create (and hold) the per-line MCP ASGI app; its session-manager task group is
        started in a background task and awaited ready before the first request.
        """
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
        """Run the streamable-HTTP session manager task group until cancelled."""
        try:
            async with mgr.run():
                ready.set()
                await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise

    async def shutdown(self) -> None:
        """Cancel all per-line MCP server tasks."""
        tasks = list(self._tasks.values())
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._tasks.clear()
        self._apps.clear()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """ASGI entry point: route /mcp/<system-id> to that line's MCP server; /mcp alone is a
        404 {ok:false, error:'no_line'}.
        """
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


def _attachment_list(raw: str | None) -> list[dict]:
    """Decode a message attachment JSON column into metadata dicts with dashboard download URLs."""
    try:
        items = json.loads(raw or "[]")
    except Exception:
        items = []
    out = []
    for f in items if isinstance(items, list) else []:
        if isinstance(f, dict) and f.get("id"):
            out.append({**f, "url": f"/api/files/{quote(str(f['id']))}"})
    return out


def brief_message(m: dict) -> dict:
    """Compact CDR row for dashboard lists (snapshot + /api/messages). Full text via /api/message/{id}."""
    return {
        "id": m["id"], "thread_id": m["thread_id"], "from": m["from_sys"], "to": m["to_sys"],
        "text": (m["text"] or "")[:300], "delivery": m.get("delivery"), "state": m["state"],
        "created_at": m["created_at"], "answered_at": m.get("answered_at"),
        "latency_ms": m.get("latency_ms"), "delivery_ms": m.get("delivery_ms"),
        "reply": (m.get("reply_text") or "")[:300],
        "error": m.get("error_code"), "error_text": (m.get("error_text") or "")[:300],
        "delayed": bool(m.get("async_reply")), "depth": m.get("depth") or 0,
        "tokens_in": m.get("input_tokens"), "tokens_out": m.get("output_tokens"),
        "cost_usd": m.get("cost_usd"), "model": m.get("model"),
        "files": _attachment_list(m.get("files_json")),
        "reply_files": _attachment_list(m.get("reply_files_json")),
    }


def _resolve_timezone(settings: Settings, tz_param: str | None = None) -> str:
    """Effective timezone for server-side day/hour stats: configured setting, then ?tz=, else UTC."""
    for candidate in (settings.timezone, tz_param):
        name = (candidate or "").strip()
        if name:
            try:
                ZoneInfo(name)
                return name
            except Exception:
                continue
    return "UTC"


def _parse_since(since: str | None, tz_name: str) -> datetime | None:
    """Parse an /api/messages `since` bound: a date is midnight in tz_name; ISO datetimes keep their offset."""
    if not since:
        return None
    raw = since.strip()
    try:
        if len(raw) == 10:
            try:
                tz = ZoneInfo(tz_name)
            except Exception:
                tz = timezone.utc
            return datetime.fromisoformat(raw).replace(tzinfo=tz).astimezone(timezone.utc)
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def build_state(core: Core, started_at: str, tz_name: str = "UTC") -> dict:
    """Dashboard snapshot: systems, the 50 newest messages (brief), 120 events and stats.

    `timezone` is the configured display override (None = browser local); `stats` day/hour
    buckets use tz_name (configured setting, ?tz= fallback, or UTC).
    """
    systems = []
    for s in core.store.list_systems():
        systems.append({
            "id": s["id"], "label": s["label"], "introduction": s["introduction"], "tags": s["tags"],
            "online": s["online"], "latency_ms": s["latency_ms"], "last_seen_at": s["last_seen_at"],
            "status": s.get("status") or "", "oc_version": s.get("oc_version"),
            "harness": s.get("harness") or "opencode",
            "model": s.get("model"),
            "plan": s.get("plan"), "plan_at": s.get("plan_at"),
            "registered_at": s["registered_at"],
        })
    recent = [brief_message(m) for m in core.store.list_recent_messages(50)]
    return {
        "service": "mother-sphere", "version": VERSION, "now": utcnow(), "started_at": started_at,
        "timezone": core.settings.timezone,
        "systems": systems, "recent": recent, "events": core.store.list_events(120),
        "stats": core.store.stats(tz_name),
    }


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the FastAPI application: store, hub, registry, conversation engine, lifespan,
    every HTTP/SSE route, onboarding pages, bridge serving, static files and the /mcp mount.
    """
    settings = settings or load_settings()
    store = Store(settings.db_path)
    _seed_store(store, settings)
    hub = Hub(sink=store.insert_event)
    registry = Registry(
        store, hub, presence_interval=settings.presence_interval, http_timeout=settings.http_timeout,
    )
    conv = Conversation(
        store, hub, registry,
        default_timeout_s=settings.default_timeout_s, max_timeout_s=settings.max_timeout_s,
        max_depth=settings.max_depth, burst_window_s=settings.burst_window_s,
        burst_limit=settings.burst_limit, settle_timeout_s=settings.settle_timeout_s,
        notify_async=settings.notify_async, max_file_bytes=settings.max_file_bytes,
        public_url=settings.public_url,
    )
    core = Core(settings=settings, store=store, hub=hub, registry=registry, conv=conv)
    dispatcher = MCPDispatcher(core, host=settings.host)
    started_at = utcnow()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        """Startup: fail messages left over from a previous process, start the presence loop.
        Shutdown: stop the presence loop, settle tasks, MCP servers, adapters and the store.
        """
        # anything left unresolved by a previous process is dead (no settle watcher survives a
        # restart) — fail it so "In flight" only counts live calls
        store.fail_unresolved("interrupted", "switchboard restarted before the reply landed")
        presence_task = asyncio.create_task(registry.presence_loop(), name="presence")
        try:
            yield
        finally:
            presence_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await presence_task
            await conv.shutdown()
            await dispatcher.shutdown()
            await registry.aclose()
            store.close()

    app = FastAPI(title="mother-sphere", version=VERSION, lifespan=lifespan)
    app.state.core = core
    app.state.dispatcher = dispatcher

    @app.get("/healthz")
    async def healthz():
        """Liveness probe: service identity, version and registered line count."""
        return {"ok": True, "service": "mother-sphere", "version": VERSION, "systems": store.count_systems()}

    @app.get("/api/state")
    async def api_state(tz: str | None = None):
        """GET /api/state — the dashboard snapshot (?tz= browser timezone for day/hour stats)."""
        return build_state(core, started_at, _resolve_timezone(settings, tz))

    @app.get("/api/stats")
    async def api_stats(tz: str | None = None):
        """GET /api/stats — telemetry stats, plan meters and process uptime (?tz= as on /api/state)."""
        try:
            uptime_s = int((datetime.now(timezone.utc) - datetime.fromisoformat(started_at)).total_seconds())
        except Exception:
            uptime_s = None
        return {
            "ok": True, "service": "mother-sphere", "generated_at": utcnow(),
            "uptime_s": uptime_s, "stats": core.store.stats(_resolve_timezone(settings, tz)),
            "plans": {s["id"]: s.get("plan") for s in core.store.list_systems()},
        }

    @app.get("/api/cdr.csv")
    async def api_cdr_csv():
        """GET /api/cdr.csv — CSV export of the newest 5000 CDR rows."""
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["message_id", "created_at", "from", "to", "delivery", "state", "depth",
                    "delivered_at", "answered_at", "delivery_ms", "latency_ms", "input_tokens",
                    "output_tokens", "reasoning_tokens", "cache_read_tokens", "cache_write_tokens",
                    "cost_usd", "model", "async_reply", "notified", "chars", "reply_chars", "error_code"])
        for m in core.store.list_recent_messages(5000):
            w.writerow([
                m["id"], m["created_at"], m["from_sys"], m["to_sys"], m.get("delivery") or "",
                m["state"], m.get("depth") or 0, m.get("delivered_at") or "", m.get("answered_at") or "",
                m["delivery_ms"] if m.get("delivery_ms") is not None else "",
                m["latency_ms"] if m.get("latency_ms") is not None else "",
                m["input_tokens"] if m.get("input_tokens") is not None else "",
                m["output_tokens"] if m.get("output_tokens") is not None else "",
                m["reasoning_tokens"] if m.get("reasoning_tokens") is not None else "",
                m["cache_read_tokens"] if m.get("cache_read_tokens") is not None else "",
                m["cache_write_tokens"] if m.get("cache_write_tokens") is not None else "",
                m["cost_usd"] if m.get("cost_usd") is not None else "",
                m.get("model") or "",
                int(bool(m.get("async_reply"))), int(bool(m.get("notified"))),
                len(m.get("text") or ""), len(m.get("reply_text") or ""), m.get("error_code") or "",
            ])
        return Response(
            buf.getvalue(), media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=mother-sphere-cdr.csv"},
        )

    @app.get("/api/models/{system_id}")
    async def api_models(system_id: str, q: str | None = None):
        """GET /api/models/{system} — the line's live model catalog (optional ?q= filter)."""
        try:
            return await core.conv.list_models_for(system_id.strip().lower(), q)
        except SphereError as e:
            return JSONResponse(error_payload(e), status_code=404 if e.code == "unknown_system" else 502)

    @app.post("/api/models/{system_id}")
    async def api_set_model(system_id: str, request: Request):
        """POST /api/models/{system} — set or reset (default) a line's model: {model, variant?}."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        return await core.conv.set_line_model(
            system_id.strip().lower(), body.get("model"), body.get("variant"),
        )

    # -- bridge protocol (for CLI harnesses wrapped by bridge/sphere_bridge.py) ----------------
    async def _json_body(request: Request) -> dict:
        """Parse a JSON object body; malformed or non-object bodies become {}."""
        try:
            body = await request.json()
        except Exception:
            return {}
        return body if isinstance(body, dict) else {}

    def _bridge_line_or_404(system_id: str):
        """Resolve a bridged line (registry row + live BridgeLine) or (sid, None, None)."""
        sid = system_id.strip().lower()
        system = store.get_system(sid)
        line = registry.bridge_hub.get(sid)
        if system is None or line is None or not str(system.get("harness") or "").startswith("bridge"):
            return sid, None, None
        return sid, system, line

    @app.post("/api/bridge/{system_id}/register")
    async def bridge_register(system_id: str, request: Request):
        """POST /api/bridge/{id}/register — bridge self-registration / card refresh."""
        body = await _json_body(request)
        try:
            rec = await registry.register_bridge(
                system_id, introduction=str(body.get("introduction") or ""),
                label=body.get("label"), tags=body.get("tags") if isinstance(body.get("tags"), list) else None,
                profile=str(body.get("harness") or body.get("profile") or "custom"),
                version=str(body.get("version") or ""), models=body.get("models"),
                cwd=str(body.get("cwd") or ""), hostname=str(body.get("hostname") or ""),
            )
            return {
                "ok": True, "system": rec["id"], "harness": rec["harness"],
                "poll_timeout_s": 25, "model": rec.get("model"), "now": utcnow(),
            }
        except SphereError as e:
            status = {"system_exists": 409, "unknown_system": 404}.get(e.code, 400)
            return JSONResponse(error_payload(e), status_code=status)

    @app.get("/api/bridge/{system_id}/inbox")
    async def bridge_inbox(system_id: str, wait: float = 25.0, request: Request = None):
        """GET /api/bridge/{id}/inbox — disconnect-aware long-poll for queued work items."""
        sid, system, line = _bridge_line_or_404(system_id)
        if line is None:
            return JSONResponse(
                {"ok": False, "error": "not_registered",
                 "detail": f"no bridge registered for '{sid}' — POST /api/bridge/{sid}/register first"},
                status_code=404,
            )
        line.touch()
        wait_s = max(0.0, min(float(wait or 0.0), 30.0))
        items = await line.poll(wait_s, request.is_disconnected if request is not None else None)
        line.touch()
        return {"ok": True, "items": items, "model": system.get("model"), "now": utcnow()}

    @app.post("/api/bridge/{system_id}/sessions/{session_id}/turns")
    async def bridge_turn(system_id: str, session_id: str, request: Request):
        """POST /api/bridge/{id}/sessions/{sid}/turns — record a turn outcome for a message."""
        sid, _system, line = _bridge_line_or_404(system_id)
        if line is None:
            return JSONResponse({"ok": False, "error": "not_registered", "detail": f"no bridge registered for '{sid}'"}, status_code=404)
        body = await _json_body(request)
        message_id = str(body.get("message_id") or "").strip()
        if not message_id:
            return JSONResponse({"ok": False, "error": "bad_request", "detail": "message_id is required"}, status_code=400)
        line.touch()
        await line.record(message_id, make_outcome(body))
        return {"ok": True, "message_id": message_id, "session_id": session_id}

    @app.post("/api/bridge/{system_id}/heartbeat")
    async def bridge_heartbeat(system_id: str):
        """POST /api/bridge/{id}/heartbeat — presence refresh; returns the line's current model."""
        sid, system, line = _bridge_line_or_404(system_id)
        if line is None:
            return JSONResponse({"ok": False, "error": "not_registered", "detail": f"no bridge registered for '{sid}'"}, status_code=404)
        line.touch()
        return {"ok": True, "model": system.get("model"), "now": utcnow()}

    @app.post("/api/bridge/{system_id}/unregister")
    async def bridge_unregister(system_id: str):
        """POST /api/bridge/{id}/unregister — remove a bridge line from the switchboard."""
        sid = system_id.strip().lower()
        existing = store.get_system(sid)
        if existing is None or not str(existing.get("harness") or "").startswith("bridge"):
            return JSONResponse({"ok": False, "error": "unknown_system", "detail": f"no bridge line '{sid}'"}, status_code=404)
        registry.unregister(sid)
        return {"ok": True, "system": sid, "message": "removed from the switchboard"}

    @app.post("/api/files")
    async def api_upload_file(request: Request, name: str | None = None, mime: str | None = None):
        """POST /api/files?name=&mime= — upload raw file bytes; returns {ok, file: {id, name, mime, size, sha256, url}}."""
        raw = await request.body()
        if not raw:
            return JSONResponse({"ok": False, "error": "empty_file", "detail": "request body is empty"}, status_code=400)
        if len(raw) > settings.max_file_bytes:
            return JSONResponse(
                {"ok": False, "error": "file_too_large",
                 "detail": f"file is {len(raw)} bytes; limit is {settings.max_file_bytes}"},
                status_code=413,
            )
        fname = (name or "file").strip() or "file"
        fmime = (mime or mimetypes.guess_type(fname)[0] or "application/octet-stream").strip()
        meta = store.insert_file(fname, fmime, raw, utcnow())
        return {"ok": True, "file": {**meta, "url": f"/api/files/{quote(meta['id'])}"}}

    @app.get("/api/files/{file_id}")
    async def api_get_file(file_id: str):
        """GET /api/files/{id} — download a stored attachment."""
        f = store.get_file(file_id.strip())
        if f is None:
            return JSONResponse({"ok": False, "error": "not_found", "detail": f"no file '{file_id}'"}, status_code=404)
        fname = str(f.get("name") or "file")
        safe_ascii = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in fname)[:120] or "file"
        disp = f"attachment; filename=\"{safe_ascii}\"; filename*=UTF-8''{quote(fname)}"
        return Response(
            content=f["data"], media_type=f.get("mime") or "application/octet-stream",
            headers={"Content-Disposition": disp, "Content-Length": str(f.get("size") or len(f["data"]))},
        )

    @app.get("/api/messages")
    async def api_messages(state: str | None = None, since: str | None = None,
                           tz: str | None = None, limit: int = 100):
        """Compact CDR list for the KPI modals.

        `state` = comma-separated states (e.g. 'failed' or 'created,delivered,awaiting');
        `since` = date (midnight in the effective timezone) or ISO datetime lower bound on
        created_at; `tz` = browser timezone when MOTHER_SPHERE_TIMEZONE is unset; newest first.
        """
        lim = max(1, min(int(limit or 100), 500))
        states = [s.strip() for s in (state or "").split(",") if s.strip()]
        since_dt = _parse_since(since, _resolve_timezone(settings, tz))
        out = []
        for m in store.list_recent_messages(5000):
            if states and m["state"] not in states:
                continue
            if since:
                if since_dt is not None:
                    try:
                        created = datetime.fromisoformat(str(m.get("created_at") or ""))
                        if created.tzinfo is None:
                            created = created.replace(tzinfo=timezone.utc)
                        if created < since_dt:
                            continue
                    except Exception:
                        if str(m.get("created_at") or "") < since:
                            continue
                elif str(m.get("created_at") or "") < since:
                    continue
            out.append(brief_message(m))
            if len(out) >= lim:
                break
        return {"ok": True, "count": len(out), "messages": out}

    @app.get("/api/message/{message_id}")
    async def api_message(message_id: str):
        """Full CDR row (untruncated text/reply) for the activity detail modal."""
        m = store.get_message(message_id.strip())
        if m is None:
            return JSONResponse(
                {"ok": False, "error": "not_found", "detail": f"no message '{message_id}'"}, status_code=404,
            )
        return {
            "ok": True,
            "message": {
                "id": m["id"], "thread_id": m["thread_id"], "from": m["from_sys"], "to": m["to_sys"],
                "text": m.get("text") or "", "reply": m.get("reply_text") or "",
                "delivery": m.get("delivery"), "state": m["state"], "depth": m.get("depth") or 0,
                "created_at": m["created_at"], "delivered_at": m.get("delivered_at"),
                "answered_at": m.get("answered_at"), "latency_ms": m.get("latency_ms"),
                "delivery_ms": m.get("delivery_ms"), "async_reply": bool(m.get("async_reply")),
                "notified": bool(m.get("notified")),
                "tokens_in": m.get("input_tokens"), "tokens_out": m.get("output_tokens"),
                "reasoning_tokens": m.get("reasoning_tokens"),
                "cache_read": m.get("cache_read_tokens"), "cache_write": m.get("cache_write_tokens"),
                "cost_usd": m.get("cost_usd"), "model": m.get("model"),
                "error_code": m.get("error_code"), "error_text": m.get("error_text"),
                "files": _attachment_list(m.get("files_json")),
                "reply_files": _attachment_list(m.get("reply_files_json")),
            },
        }

    @app.get("/api/events")
    async def api_events(request: Request):
        """GET /api/events — SSE stream: retry hint, hello event, then live events with 15 s keepalive comments.
        """
        async def gen():
            """Yield SSE frames for one subscriber until the client disconnects."""
            q = hub.subscribe()
            try:
                yield "retry: 2000\n\n"
                yield "data: " + json.dumps({"type": "hello", "ts": utcnow()}) + "\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    yield "data: " + json.dumps(ev, ensure_ascii=False) + "\n\n"
            finally:
                hub.unsubscribe(q)

        return StreamingResponse(gen(), media_type="text/event-stream", headers={
            "Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive",
        })

    @app.get("/")
    async def root():
        """GET / — the dashboard index (or a JSON identity document if the static file is missing).
        """
        index = STATIC_DIR / "index.html"
        if index.exists():
            return FileResponse(index)
        return JSONResponse({
            "service": "mother-sphere", "version": VERSION,
            "hello": "/hello", "mcp": "/mcp/<system-id>",
        })

    def _skill_file() -> Path | None:
        """Locate the skill file from settings.skill_path (absolute, cwd-relative or repo-relative).
        """
        p = Path(settings.skill_path)
        candidates = [p] if p.is_absolute() else [Path.cwd() / p, Path(__file__).resolve().parents[2] / p]
        for c in candidates:
            if c.exists():
                return c
        return None

    @app.get("/hello")
    async def hello(request: Request):
        """GET /hello — generic agent onboarding markdown."""
        base = str(request.base_url)
        return Response(
            render_hello(base, None, core.registry.list()),
            media_type="text/markdown; charset=utf-8",
        )

    @app.get("/hello/{system_id}")
    async def hello_for(system_id: str, request: Request, harness: str | None = None):
        """GET /hello/{id}?harness= — onboarding page for one line id (OpenCode or a bridge harness).
        """
        sid = system_id.strip().lower()
        if not SYSTEM_ID_RE.match(sid):
            return JSONResponse(
                {"ok": False, "error": "bad_system_id",
                 "detail": "system id must be lowercase letters/digits/dashes (max 32), e.g. omnibook"},
                status_code=400,
            )
        base = str(request.base_url)
        return Response(
            render_hello(base, sid, core.registry.list(), harness=harness),
            media_type="text/markdown; charset=utf-8",
        )

    @app.get("/skill/SKILL.md")
    async def skill_md():
        """GET /skill/SKILL.md — the agent skill file."""
        p = _skill_file()
        if p is None:
            return JSONResponse(
                {"ok": False, "error": "skill_missing", "detail": settings.skill_path}, status_code=404,
            )
        return Response(p.read_text(encoding="utf-8"), media_type="text/markdown; charset=utf-8")

    # -- bridge program / docs for non-OpenCode harnesses ------------------------------------
    _BRIDGE_MEDIA = {
        ".py": "text/x-python; charset=utf-8", ".md": "text/markdown; charset=utf-8",
        ".sh": "text/x-shellscript; charset=utf-8", ".ps1": "text/plain; charset=utf-8",
    }

    def _bridge_dir() -> Path | None:
        """Locate the repository's bridge/ directory (cwd-relative or repo-relative)."""
        here = Path(__file__).resolve()
        for c in (Path.cwd() / "bridge", here.parents[2] / "bridge", here.parent / "bridge"):
            if c.is_dir():
                return c
        return None

    @app.get("/bridge/{rel:path}")
    async def bridge_file(rel: str):
        """GET /bridge/{path} — serve the bridge program, launchers, docs and native source."""
        bdir = _bridge_dir()
        if bdir is None:
            return JSONResponse({"ok": False, "error": "bridge_missing"}, status_code=404)
        target = (bdir / rel).resolve()
        try:
            target.relative_to(bdir.resolve())
        except ValueError:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
        if not target.is_file():
            return JSONResponse({"ok": False, "error": "not_found", "detail": rel}, status_code=404)
        media = _BRIDGE_MEDIA.get(target.suffix.lower(), "text/plain; charset=utf-8")
        return FileResponse(target, media_type=media)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.mount("/mcp", dispatcher)
    return app
