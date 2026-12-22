"""Harness adapters: the contract between the switchboard and whatever agent runtime lives on a line.

The conversation engine (threads, delivery, correlation, retries, telemetry) only ever talks to
this interface. Each harness ships an adapter that translates the normalized calls into its own
protocol:

- ``OpenCodeAdapter`` (``opencode.py``) — the native HTTP API of an OpenCode instance.
- ``BridgeAdapter`` (``bridge.py``) — a tiny ``sphere_bridge.py`` process on the peer machine that
  wraps CLI harnesses (Codex, Antigravity, or any command that takes a prompt and prints a reply).

Normalized outcomes
-------------------
``poll_reply()`` returns one of::

    {"kind": "none"}                                   no completed turn yet
    {"kind": "reply", "text": str, "usage": {...}|None, "model": "provider/id"|None}
    {"kind": "error", "text": str}                     the turn failed

``usage`` carries ``input``, ``output``, ``reasoning``, ``cache_read``, ``cache_write`` and ``cost``.

Models are normalized to ``{"ref": "provider/id", "id": ..., "provider": ..., "name": ..., "variants": [...]}``
and addressed elsewhere as the canonical string ``provider/id[#variant]``.
"""
from __future__ import annotations

from abc import ABC, abstractmethod

from ..errors import SphereError


class HarnessAdapter(ABC):
    """Normalized interface between the conversation engine and one agent runtime."""
    kind = "generic"

    def __init__(self, system_id: str):
        """Store the line id and the human-readable line@<id> label used in error messages."""
        self.system_id = system_id
        self._label = f"line@{system_id}" if system_id else "peer"

    async def aclose(self) -> None:
        """Release client resources (called when an adapter is replaced or the app shuts down)."""
        return None

    # -- presence / plan usage ------------------------------------------------
    @abstractmethod
    async def health(self, timeout: float | None = None) -> dict:
        """Probe the line. Returns {"version": str, ...} or raises SphereError."""

    async def usage_limits(self) -> dict | None:
        """The harness's plan meters (OpenCode Go rolling/weekly/monthly), or None."""
        return None

    # -- conversation ---------------------------------------------------------
    @abstractmethod
    async def create_session(self, *, title: str, metadata: dict | None = None, model: str | None = None) -> str:
        """Open a new conversation session on the line; returns the harness session id."""

    @abstractmethod
    async def send(
        self, session_id: str, *, message_id: str, text: str, description: str,
        metadata: dict, delivery: str = "steer", files: list[dict] | None = None,
    ) -> None:
        """Deliver a message into a session (waking the agent). Raises ``session_missing`` if gone.

        `files` are normalized attachment dicts ({id, name, mime, size, data}); adapters deliver
        them natively when supported (OpenCode prompt attachments) or by reference (bridge).
        """

    async def read_file(self, path: str, *, max_bytes: int | None = None) -> bytes:
        """Read a file on this line's machine (OpenCode harnesses only)."""
        raise SphereError("unsupported", f"{self._label} cannot read local files through the switchboard")

    @abstractmethod
    async def poll_reply(self, session_id: str, message_id: str) -> dict:
        """Look for the completed reply to ``message_id``. See module docstring for the shape."""

    async def wait_for_activity(self, session_id: str, message_id: str, timeout: float) -> float:
        """Block until the reply to ``message_id`` shows up or ``timeout`` elapses."""
        return timeout

    # -- model selection ------------------------------------------------------
    @abstractmethod
    async def list_models(self) -> list[dict]:
        """Normalized model catalog of the line."""

    async def default_model_ref(self) -> str | None:
        """Canonical ref of the harness's default model, when it exposes one."""
        return None

    async def resolve_model(self, model: str | None, variant: str | None = None) -> tuple[str | None, str | None]:
        """Resolve user input against the live catalog.

        Returns ``(canonical_setting, effective_ref)``: what to store as the line's selection
        (None = default) and which model ref to apply to existing sessions (None = nothing to switch).
        """
        name = (model or "").strip()
        if name.lower() in ("", "default", "auto"):
            return None, await self.default_model_ref()
        canonical = resolve_in_catalog(await self.list_models(), name, variant, self.system_id)
        return canonical, canonical

    @abstractmethod
    async def switch_model(self, session_id: str, model_ref: str) -> None:
        """Switch an existing session to ``model_ref`` (canonical 'provider/id[#variant]')."""


def resolve_in_catalog(catalog: list[dict], model: str, variant: str | None, system_id: str) -> str:
    """Resolve 'provider/id', a bare unique id, and/or '#variant' against a normalized catalog."""
    name = (model or "").strip()
    base = name
    if "#" in base:
        base, _, vpart = base.partition("#")
        variant = variant or vpart
    cands: list[dict] = []
    for m in catalog:
        prov = m.get("provider") or ""
        mid = m.get("id") or ""
        if "/" in base:
            p, i = base.split("/", 1)
            ok = prov == p and mid == i
        else:
            ok = mid == base
        if ok:
            cands.append(m)
    if not cands:
        raise SphereError("unknown_model", f"'{name}' is not in {system_id}'s model catalog — call list_models first")
    if len(cands) > 1:
        refs = ", ".join(sorted({c.get("ref") or f"{c.get('provider')}/{c.get('id')}" for c in cands}))
        raise SphereError("ambiguous_model", f"'{name}' matches several models ({refs}) — use provider/id")
    m = cands[0]
    mid = m.get("id")
    prov = m.get("provider")
    v_ids = list(m.get("variants") or [])
    if variant and variant not in v_ids:
        raise SphereError(
            "bad_variant",
            f"'{variant}' is not a variant of {prov}/{mid} (variants: {', '.join(v_ids) or 'none'})",
        )
    return f"{prov}/{mid}" + (f"#{variant}" if variant else "")
