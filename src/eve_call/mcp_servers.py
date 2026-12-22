"""MCP servers: one scoped server per system line (tools bound to that system's identity)."""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

from mcp.server.mcpserver import MCPServer

from .errors import EveCallError, error_payload

if TYPE_CHECKING:
    from .app import Core


def _gate(core: "Core", system_id: str) -> dict:
    s = core.registry.get(system_id)
    if not s:
        raise EveCallError(
            "not_registered",
            f"system '{system_id}' is not registered on eve-call yet — call "
            f"register_self(introduction=..., opencode_url=..., opencode_password=...) first.",
        )
    return s


def build_system_server(system_id: str, core: "Core") -> MCPServer:
    server = MCPServer(
        name=f"eve-call-{system_id}",
        instructions=(
            f"You are connected to eve-call as the line for system '{system_id}'. "
            "If you are not registered yet, call register_self first (introduce yourself). "
            "After that: list_eves shows the other Eves, ask_eve messages one of them like a "
            "colleague (it waits for their reply), eve_thread shows your conversation history."
        ),
    )

    @server.tool(
        description=(
            "Register (or update) the Eve on this system on the eve-call switchboard. "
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
                "message": f"Eve@{rec['id']} is on the switchboard. You can now use list_eves, ask_eve and eve_thread.",
            }, ensure_ascii=False)
        except EveCallError as e:
            return json.dumps(error_payload(e), ensure_ascii=False)
        except Exception as e:  # pragma: no cover
            return json.dumps(error_payload(e), ensure_ascii=False)

    @server.tool(
        description=(
            "Directory of the other Eves on the eve-call switchboard: system id, introduction card, "
            "tags, online status, latency."
        )
    )
    async def list_eves() -> str:
        try:
            _gate(core, system_id)
            out = []
            for s in core.registry.list():
                if s["id"] == system_id:
                    continue
                out.append({
                    "system": s["id"], "label": s["label"], "introduction": s["introduction"],
                    "tags": s["tags"], "online": s["online"], "latency_ms": s["latency_ms"],
                    "last_seen_at": s["last_seen_at"],
                })
            return json.dumps({"ok": True, "you": system_id, "eves": out}, ensure_ascii=False)
        except EveCallError as e:
            return json.dumps(error_payload(e), ensure_ascii=False)

    @server.tool(
        description=(
            "Send a message to the Eve on another system (ask a question, request work/research, or keep "
            "a conversation going). By default blocks and returns their reply text. wait=false returns "
            "right after delivery. delivery='steer' reaches them before their next step even mid-work; "
            "'queue' waits until their current turn finishes."
        )
    )
    async def ask_eve(
        system: str, message: str, wait: bool = True, timeout_s: int = 600, delivery: str = "steer",
    ) -> str:
        try:
            _gate(core, system_id)
            res = await core.conv.ask(
                system_id, (system or "").strip().lower(), message,
                wait=wait, timeout_s=timeout_s, delivery=delivery,
            )
            return json.dumps(res, ensure_ascii=False)
        except EveCallError as e:
            return json.dumps(error_payload(e), ensure_ascii=False)

    @server.tool(
        description="Read the recent conversation (messages + replies) between you and the Eve on another system."
    )
    async def eve_thread(system: str, limit: int = 20) -> str:
        try:
            _gate(core, system_id)
            other = (system or "").strip().lower()
            rows = core.conv.thread_transcript(system_id, other, limit=limit)
            return json.dumps({"ok": True, "system": other, "messages": rows}, ensure_ascii=False)
        except EveCallError as e:
            return json.dumps(error_payload(e), ensure_ascii=False)

    return server
