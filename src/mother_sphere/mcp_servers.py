"""MCP servers: one scoped server per system line (tools bound to that system's identity)."""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING
from urllib.parse import quote

from mcp.server.mcpserver import Context, MCPServer

from .errors import SphereError, error_payload

if TYPE_CHECKING:
    from .app import Core


def _gate(core: "Core", system_id: str) -> dict:
    """Lobby gate: return the system row or raise SphereError('not_registered')."""
    s = core.registry.get(system_id)
    if not s:
        raise SphereError(
            "not_registered",
            f"system '{system_id}' is not registered on Mother Sphere yet — call "
            f"register_self(introduction=..., opencode_url=..., opencode_password=...) first.",
        )
    return s


def _caller_session(ctx: "Context | None") -> str | None:
    """The originating OpenCode session id, when the client passes it in _meta."""
    if ctx is None:
        return None
    try:
        rc = ctx.request_context
    except Exception:
        return None
    meta = getattr(rc, "meta", None)
    if isinstance(meta, Mapping):
        v = meta.get("ai.opencode/sessionID")
        if v:
            return str(v)
    params = getattr(rc, "params", None)
    if isinstance(params, Mapping):
        mm = params.get("_meta")
        if isinstance(mm, Mapping) and mm.get("ai.opencode/sessionID"):
            return str(mm["ai.opencode/sessionID"])
    return None


def _base_url(ctx: "Context | None") -> str:
    """Best-effort public base URL of this switchboard from the MCP request."""
    if ctx is None:
        return ""
    try:
        req = getattr(ctx.request_context, "request", None)
        base = getattr(req, "base_url", None)
        if base:
            return str(base).rstrip("/")
        hdrs = getattr(req, "headers", None) or {}
        host = hdrs.get("host") or hdrs.get("Host")
        if host:
            scheme = str(hdrs.get("x-forwarded-proto") or "http").split(",")[0].strip() or "http"
            return f"{scheme}://{host}"
    except Exception:
        pass
    return ""


def _with_file_urls(items: list[dict] | None, base: str) -> list[dict]:
    """Add a downloadable `url` to each attachment metadata dict."""
    out = []
    for f in items or []:
        if not isinstance(f, dict) or not f.get("id"):
            continue
        g = dict(f)
        if not g.get("url"):
            fid = quote(str(g["id"]))
            g["url"] = f"{base}/api/files/{fid}" if base else f"/api/files/{fid}"
        out.append(g)
    return out


def build_system_server(system_id: str, core: "Core") -> MCPServer:
    """Build the MCP server for one line: the tools bound to system_id (docs/protocol.md §1)."""
    server = MCPServer(
        name=f"sphere-{system_id}",
        instructions=(
            f"You are connected to Mother Sphere as the line for system '{system_id}'. "
            "If you are not registered yet, call register_self first (introduce yourself). "
            "After that: list_agents shows the other agents, ask_agent messages one of them like a "
            "colleague (it waits for their reply; pass files=[local paths] to attach files), "
            "attach_file attaches a local file to the reply you are writing, agent_thread shows "
            "your conversation history, agent_inbox shows replies that arrived asynchronously."
        ),
    )

    @server.tool(
        description=(
            "Register (or update) the agent on this system on the Mother Sphere switchboard. "
            "Give an introduction (who you are, what you're good for, what lives on your machine), "
            "your own OpenCode server URL as reachable from the powerbox (http://<tailscale ip>:<port>) "
            "and your OpenCode service password. Validated by calling your /api/info; nothing is saved "
            "unless it answers. Call again any time to update your introduction."
        )
    )
    async def register_self(
        introduction: str, opencode_url: str, opencode_password: str,
        label: str | None = None, tags: list[str] | None = None,
    ) -> str:
        try:
            rec = await core.registry.register(
                system_id, introduction=introduction, opencode_url=opencode_url,
                opencode_password=opencode_password, label=label, tags=tags,
            )
            return json.dumps({
                "ok": True, "system": rec["id"], "label": rec["label"],
                "message": f"line@{rec['id']} is on the switchboard. You can now use list_agents, ask_agent and agent_thread.",
            }, ensure_ascii=False)
        except SphereError as e:
            return json.dumps(error_payload(e), ensure_ascii=False)
        except Exception as e:  # pragma: no cover
            return json.dumps(error_payload(e), ensure_ascii=False)

    @server.tool(
        description=(
            "Directory of the other agents on the Mother Sphere switchboard: system id, introduction card, "
            "tags, status line, online status, latency."
        )
    )
    async def list_agents() -> str:
        try:
            _gate(core, system_id)
            out = []
            for s in core.registry.list():
                if s["id"] == system_id:
                    continue
                out.append({
                    "system": s["id"], "label": s["label"], "introduction": s["introduction"],
                    "tags": s["tags"], "status": s.get("status") or "",
                    "harness": s.get("harness") or "opencode",
                    "model": s.get("model"),
                    "online": s["online"], "latency_ms": s["latency_ms"],
                    "last_seen_at": s["last_seen_at"],
                })
            return json.dumps({"ok": True, "you": system_id, "agents": out}, ensure_ascii=False)
        except SphereError as e:
            return json.dumps(error_payload(e), ensure_ascii=False)

    @server.tool(
        description=(
            "Send a message to the agent on another system (ask a question, request work/research, or keep "
            "a conversation going). By default blocks and returns their reply text. Pass files=[local paths] "
            "to attach files from your machine; the target receives them as attachments (OpenCode) or saved "
            "local paths (bridge), plus a download-URL list in the message text. wait=false returns right "
            "after delivery — the reply lands later as a notification (or in agent_inbox). delivery='steer' "
            "reaches them before their next step even mid-work; 'queue' waits until their current turn "
            "finishes. If a wait times out the peer is still working: you'll be notified when the reply "
            "arrives (don't resend)."
        )
    )
    async def ask_agent(
        ctx: Context, system: str, message: str = "", wait: bool = True, timeout_s: int = 600,
        delivery: str = "steer", files: list[str] | None = None,
    ) -> str:
        try:
            _gate(core, system_id)
            base = _base_url(ctx)
            res = await core.conv.ask(
                system_id, (system or "").strip().lower(), message,
                wait=wait, timeout_s=timeout_s, delivery=delivery,
                caller_session=_caller_session(ctx), files=files, base_url=base,
            )
            for key in ("files", "reply_files"):
                if res.get(key):
                    res[key] = _with_file_urls(res[key], base)
            return json.dumps(res, ensure_ascii=False)
        except SphereError as e:
            return json.dumps(error_payload(e), ensure_ascii=False)

    @server.tool(
        description=(
            "Attach a file from your machine to the reply you are currently writing to an incoming "
            "message. Call this during your turn before replying; the file is delivered to the sender "
            "with your reply (OpenCode attachment or bridge local path). Defaults to the newest pending "
            "message in this session; pass message_id to target a specific one."
        )
    )
    async def attach_file(ctx: Context, path: str, message_id: str | None = None) -> str:
        try:
            _gate(core, system_id)
            res = await core.conv.attach_file(
                system_id, path, caller_session=_caller_session(ctx), message_id=message_id,
            )
            if res.get("ok") and res.get("file"):
                res["file"] = _with_file_urls([res["file"]], _base_url(ctx))[0]
            return json.dumps(res, ensure_ascii=False)
        except SphereError as e:
            return json.dumps(error_payload(e), ensure_ascii=False)

    @server.tool(
        description="Read the recent conversation (messages + replies + attachments) between you and the agent on another system."
    )
    async def agent_thread(ctx: Context, system: str, limit: int = 20) -> str:
        try:
            _gate(core, system_id)
            other = (system or "").strip().lower()
            rows = core.conv.thread_transcript(system_id, other, limit=limit)
            base = _base_url(ctx)
            for r in rows:
                r["files"] = _with_file_urls(r.get("files"), base)
                r["reply_files"] = _with_file_urls(r.get("reply_files"), base)
            return json.dumps({"ok": True, "system": other, "messages": rows}, ensure_ascii=False)
        except SphereError as e:
            return json.dumps(error_payload(e), ensure_ascii=False)

    @server.tool(
        description="Replies to your messages that arrived asynchronously — after a wait=false send or after a wait timed out."
    )
    async def agent_inbox(ctx: Context, limit: int = 20) -> str:
        try:
            _gate(core, system_id)
            items = core.conv.inbox(system_id, limit=limit)
            base = _base_url(ctx)
            for it in items:
                it["files"] = _with_file_urls(it.get("files"), base)
                it["reply_files"] = _with_file_urls(it.get("reply_files"), base)
            return json.dumps({"ok": True, "inbox": items}, ensure_ascii=False)
        except SphereError as e:
            return json.dumps(error_payload(e), ensure_ascii=False)

    @server.tool(description="Set your status line shown on the Mother Sphere dashboard and to the other agents.")
    async def set_status(text: str) -> str:
        try:
            _gate(core, system_id)
            rec = core.registry.set_status(system_id, text)
            return json.dumps({"ok": True, "system": system_id, "status": rec.get("status", "")}, ensure_ascii=False)
        except SphereError as e:
            return json.dumps(error_payload(e), ensure_ascii=False)

    @server.tool(
        description=(
            "List the AI models available on a system's OpenCode (defaults to your own line): provider/id ref, "
            "name, variants, plus the line's current selection and the instance default. Optional `query` "
            "filters by case-insensitive substrings (name / provider / id / variant), e.g. 'claude opus'."
        )
    )
    async def list_models(system: str | None = None, query: str | None = None) -> str:
        try:
            _gate(core, system_id)
            target = (system or system_id).strip().lower()
            res = await core.conv.list_models_for(target, query)
            return json.dumps(res, ensure_ascii=False)
        except SphereError as e:
            return json.dumps(error_payload(e), ensure_ascii=False)

    @server.tool(
        description=(
            "Choose which AI model a line (system) uses for Mother Sphere replies — any agent may set any line, "
            "including your own. `model` takes 'provider/id' (or a bare unique id), optional '#variant' "
            "(or the variant arg), or 'default' to reset to the instance default. Validated against the "
            "system's live model catalog and applied to existing thread sessions right away."
        )
    )
    async def set_model(system: str, model: str, variant: str | None = None) -> str:
        try:
            _gate(core, system_id)
            target = (system or "").strip().lower()
            res = await core.conv.set_line_model(target, model, variant)
            return json.dumps(res, ensure_ascii=False)
        except SphereError as e:
            return json.dumps(error_payload(e), ensure_ascii=False)

    @server.tool(
        description="Remove this system's agent from the Mother Sphere switchboard (deregister). You can register_self again later."
    )
    async def unregister_self() -> str:
        try:
            _gate(core, system_id)
            core.registry.unregister(system_id)
            return json.dumps({"ok": True, "system": system_id, "message": "removed from the switchboard"}, ensure_ascii=False)
        except SphereError as e:
            return json.dumps(error_payload(e), ensure_ascii=False)

    return server
