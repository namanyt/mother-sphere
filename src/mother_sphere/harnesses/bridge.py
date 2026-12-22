"""Bridge harness adapter: lines whose agent runs as a tiny outbound client (``sphere_bridge.py``).

CLI harnesses (Codex, Antigravity, …) don't stay resident as a server. The bridge program on that
machine holds a long-poll to the switchboard: messages are queued for it, it runs the harness CLI,
and posts the turn outcome back. Everything here is the server side of that protocol:

- outbound work queue per line (long-polled by the bridge)
- turn outcomes posted back by the bridge, keyed by switchboard message id
- presence = a bridge was heard from recently (registration / inbox poll / heartbeat / turns)
"""
from __future__ import annotations

import asyncio
import time
import uuid

from ..errors import SphereError
from ..hub import utcnow
from .base import HarnessAdapter

BRIDGE_TTL_S = 75.0
_OUTCOME_KEYS = ("input", "output", "reasoning", "cache_read", "cache_write", "cost")


class BridgeLine:
    """In-memory state for one bridged line (queue out to the bridge, outcomes back)."""

    def __init__(self, system_id: str):
        self.system_id = system_id
        self.profile = "custom"
        self.version = ""
        self.catalog: list[dict] = []
        self.cwd = ""
        self.hostname = ""
        self.queue: asyncio.Queue = asyncio.Queue()
        self.outcomes: dict[str, dict] = {}
        self.cond = asyncio.Condition()
        self.registered_at = utcnow()
        self.last_seen = 0.0

    def register(self, *, profile: str, version: str, catalog: list[dict], cwd: str = "", hostname: str = "") -> None:
        """Store the line's registration card, model catalog and contact info; touches presence."""
        self.profile = profile or "custom"
        self.version = version or ""
        self.catalog = catalog or []
        self.cwd = cwd or ""
        self.hostname = hostname or ""
        self.registered_at = utcnow()
        self.touch()

    def touch(self) -> None:
        """Mark the bridge as heard from right now."""
        self.last_seen = time.monotonic()

    def connected(self, ttl: float = BRIDGE_TTL_S) -> bool:
        """True while the bridge was heard from within the presence TTL."""
        return self.last_seen > 0 and (time.monotonic() - self.last_seen) <= ttl

    async def poll(self, wait_s: float, is_disconnected=None) -> list[dict]:
        """Long-poll for queued work items (drains everything currently waiting).

        Disconnect-aware: if the calling bridge disappears mid-poll (killed, restarted, migrated),
        this returns without consuming work — and items fetched in the same instant are put back —
        so a message is never swallowed by a dead long-poll connection.
        """
        deadline = time.monotonic() + max(0.0, wait_s)
        items: list[dict] = []
        while True:
            if is_disconnected is not None:
                try:
                    if await is_disconnected():
                        return []
                except Exception:
                    pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                items.append(await asyncio.wait_for(self.queue.get(), timeout=min(0.4, remaining)))
                break
            except asyncio.TimeoutError:
                continue
        while True:
            try:
                items.append(self.queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        if items and is_disconnected is not None:
            try:
                if await is_disconnected():
                    for it in items:  # client vanished in the same instant — hand the work to the next poll
                        self.queue.put_nowait(it)
                    return []
            except Exception:
                pass
        return items

    async def record(self, message_id: str, outcome: dict) -> None:
        """Store a turn outcome for message_id (keeps the newest 200) and wake any waiters."""
        self.outcomes[message_id] = outcome
        while len(self.outcomes) > 200:
            self.outcomes.pop(next(iter(self.outcomes)))
        async with self.cond:
            self.cond.notify_all()


class BridgeHub:
    """All bridged lines in this server process. Links are ephemeral: bridges re-register."""

    def __init__(self):
        self.lines: dict[str, BridgeLine] = {}

    def get(self, system_id: str) -> BridgeLine | None:
        """The live BridgeLine for a system, or None."""
        return self.lines.get(system_id)

    def get_or_create(self, system_id: str) -> BridgeLine:
        """Return the existing BridgeLine or create one."""
        line = self.lines.get(system_id)
        if line is None:
            line = BridgeLine(system_id)
            self.lines[system_id] = line
        return line

    def remove(self, system_id: str) -> None:
        """Drop a line's in-memory state (unregister / takeover / shutdown)."""
        self.lines.pop(system_id, None)


def normalize_bridge_models(raw: object, profile: str) -> list[dict]:
    """Sanitize the catalog a bridge declares at registration -> the normalized catalog shape."""
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw[:500]:
        if not isinstance(item, dict):
            continue
        provider = str(item.get("provider") or profile or "bridge").strip() or "bridge"
        mid = str(item.get("id") or "").strip()
        ref = str(item.get("ref") or "").strip()
        if not mid and "/" in ref:
            provider, mid = ref.split("/", 1)
        if not mid:
            continue
        ref = f"{provider}/{mid}"
        if ref in seen:
            continue
        seen.add(ref)
        variants: list[str] = []
        for v in (item.get("variants") or []):
            if isinstance(v, dict) and v.get("id"):
                variants.append(str(v["id"]))
            elif isinstance(v, str) and v:
                variants.append(v)
        out.append({
            "ref": ref, "id": mid, "provider": provider,
            "name": str(item.get("name") or mid), "variants": variants,
        })
    return out


class BridgeAdapter(HarnessAdapter):
    """HarnessAdapter over a BridgeLine: enqueues outbound items and reads posted turn outcomes."""
    kind = "bridge"

    def __init__(self, system_id: str, hub: BridgeHub, line: BridgeLine | None = None):
        """Bind to the line's BridgeLine (looked up/created in the hub when not given)."""
        super().__init__(system_id)
        self.hub = hub
        self.line = line or hub.get_or_create(system_id)

    # -- presence / plan usage ------------------------------------------------
    async def health(self, timeout: float | None = None) -> dict:
        """Connected → {'version': ..., 'profile': ...}; otherwise SphereError('peer_offline')."""
        if not self.line.connected():
            raise SphereError("peer_offline", f"{self._label}'s bridge is not connected")
        return {"version": self.line.version or f"bridge:{self.line.profile}", "profile": self.line.profile}

    # -- conversation ---------------------------------------------------------
    async def create_session(self, *, title: str, metadata: dict | None = None, model: str | None = None) -> str:
        """Mint a server-side session id (brs_ + 14 hex); the bridge keys its transcript state by it.
        """
        # The bridge keeps its harness-native session (Codex thread / transcript) keyed by this id.
        return "brs_" + uuid.uuid4().hex[:14]

    async def send(
        self, session_id: str, *, message_id: str, text: str, description: str,
        metadata: dict, delivery: str = "steer", files: list[dict] | None = None,
    ) -> None:
        """Enqueue a work item for the bridge (requires the bridge to be connected)."""
        if not self.line.connected():
            raise SphereError(
                "peer_offline",
                f"{self._label} is not reachable — its bridge is not connected to the switchboard",
            )
        item = {
            "session_id": session_id, "message_id": message_id, "text": text,
            "description": description, "metadata": metadata or {}, "delivery": delivery,
            "enqueued_at": utcnow(),
        }
        if files:
            item["files"] = [
                {k: f.get(k) for k in ("id", "name", "mime", "size") if f.get(k) is not None}
                for f in files
            ]
        self.line.queue.put_nowait(item)

    async def poll_reply(self, session_id: str, message_id: str) -> dict:
        """Pop the outcome the bridge posted for message_id, or {'kind': 'none'}."""
        outcome = self.line.outcomes.pop(message_id, None)
        if outcome is None:
            return {"kind": "none"}
        return outcome

    async def wait_for_activity(self, session_id: str, message_id: str, timeout: float) -> float:
        """Wait on the line condition until the outcome for message_id arrives or timeout."""
        if message_id in self.line.outcomes:
            return 0.0
        deadline = time.monotonic() + max(0.0, timeout)
        while message_id not in self.line.outcomes:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return timeout
            async with self.line.cond:
                if message_id in self.line.outcomes:
                    return 0.0
                try:
                    await asyncio.wait_for(self.line.cond.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    return timeout
        return 0.0

    # -- model selection ------------------------------------------------------
    async def list_models(self) -> list[dict]:
        """Copy of the model catalog the bridge declared at registration."""
        return [dict(m) for m in self.line.catalog]

    async def default_model_ref(self) -> str | None:
        """Bridge lines have no instance-default concept (always None)."""
        return None  # no instance-default concept on a bridge line

    async def switch_model(self, session_id: str, model_ref: str) -> None:
        """No-op: the bridge reads the line's current model from every inbox poll."""
        # The bridge reads the line's current model with every inbox poll and passes it to the CLI.
        return None


# -- helpers used by the HTTP bridge endpoints -----------------------------------
def sanitize_usage(raw: object) -> dict | None:
    """Normalize a usage dict posted by a bridge (tokens ints, cost float)."""
    if not isinstance(raw, dict):
        return None
    out: dict = {}
    for k in _OUTCOME_KEYS:
        v = raw.get(k)
        try:
            out[k] = float(v or 0.0) if k == "cost" else int(v or 0)
        except (TypeError, ValueError):
            out[k] = 0.0 if k == "cost" else 0
    return out


def make_outcome(body: dict) -> dict:
    """Build a normalized poll_reply outcome from a bridge turn POST body."""
    kind = str(body.get("kind") or "reply").lower()
    outcome: dict = {"kind": "error" if kind == "error" else "reply"}
    text = body.get("text")
    outcome["text"] = "" if text is None else str(text)
    if outcome["kind"] == "reply":
        usage = sanitize_usage(body.get("usage"))
        if usage is not None:
            outcome["usage"] = usage
        model = body.get("model")
        if model:
            outcome["model"] = str(model)
        raw_files = body.get("files")
        if isinstance(raw_files, list):
            ids = []
            for f in raw_files:
                if isinstance(f, str) and f:
                    ids.append(f)
                elif isinstance(f, dict) and f.get("id"):
                    ids.append(str(f["id"]))
            if ids:
                outcome["files"] = ids
    return outcome
