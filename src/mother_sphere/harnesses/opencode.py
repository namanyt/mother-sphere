"""OpenCode harness adapter: wraps an OpenCode V2 instance's HTTP API.

All OpenCode-specific message shapes live here: the request payloads, the idle-gated reply
extraction (assistant text only counts once the turn's ``idle`` marker exists), the token/cost
mapping and the model catalog normalization.
"""
from __future__ import annotations

from ..errors import SphereError
from ..opencode_client import OpenCodeClient
from .base import HarnessAdapter


def parse_model_ref(canonical: str | None) -> dict | None:
    """'provider/id[#variant]' -> OpenCode Model.Ref dict ({providerID, id[, variant]})."""
    if not canonical:
        return None
    base, _, variant = str(canonical).partition("#")
    if "/" not in base:
        return None
    provider, mid = base.split("/", 1)
    ref: dict = {"providerID": provider, "id": mid}
    if variant:
        ref["variant"] = variant
    return ref


def extract_reply(messages_desc: list[dict], our_id: str) -> dict:
    """Given the session's messages (newest first), extract the reply produced after our message."""
    idx = None
    for i, m in enumerate(messages_desc):
        if m.get("id") == our_id:
            idx = i
            break
    if idx is None:
        return {"kind": "none"}  # our message not in the visible window yet
    newer = messages_desc[:idx]  # newer than ours (list is newest first)
    texts: list[str] = []
    error: str | None = None
    usage = {"input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0, "cost": 0.0}
    saw_usage = False
    model: str | None = None
    idle_seen = False
    for m in reversed(newer):  # chronological
        t = m.get("type")
        if t == "assistant":
            parts = m.get("content") or []
            buf = []
            for p in parts:
                if isinstance(p, dict) and p.get("type") == "text" and p.get("text"):
                    buf.append(str(p["text"]))
            if buf:
                texts.append("\n".join(buf).strip())
            if m.get("error"):
                err = m["error"]
                error = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            tk = m.get("tokens")
            if isinstance(tk, dict):
                saw_usage = True
                usage["input"] += int(tk.get("input") or 0)
                usage["output"] += int(tk.get("output") or 0)
                usage["reasoning"] += int(tk.get("reasoning") or 0)
                cache = tk.get("cache")
                if isinstance(cache, dict):
                    usage["cache_read"] += int(cache.get("read") or 0)
                    usage["cache_write"] += int(cache.get("write") or 0)
            c = m.get("cost")
            if isinstance(c, (int, float)):
                saw_usage = True
                usage["cost"] += float(c)
            md = m.get("model")
            if isinstance(md, dict) and md.get("id"):
                model = f"{md.get('providerID') or '?'}/{md['id']}"
        elif t == "idle":
            idle_seen = True
            outcome = m.get("outcome")
            if outcome not in (None, "ok", "success", "succeeded", "idle"):
                error = f"turn ended with outcome '{outcome}'"
    # Only trust the text once the turn actually ended: mid-turn the assistant message is
    # still streaming and we would return a partial prefix (this cut long replies short).
    if not idle_seen:
        return {"kind": "none"}
    if texts:
        return {
            "kind": "reply", "text": "\n\n".join(texts),
            "usage": usage if saw_usage else None, "model": model,
        }
    if error:
        return {"kind": "error", "text": error}
    return {"kind": "none"}


def normalize_models(raw_models: list[dict]) -> list[dict]:
    """OpenCode's /api/model entries -> the normalized catalog shape."""
    out: list[dict] = []
    for m in raw_models:
        if not isinstance(m, dict) or m.get("enabled") is False:
            continue
        pid = m.get("providerID") or ""
        mid = m.get("id") or m.get("modelID") or ""
        if not pid or not mid:
            continue
        variants = []
        for v in (m.get("variants") or []):
            if isinstance(v, dict) and v.get("id"):
                variants.append(str(v["id"]))
            elif isinstance(v, str) and v:
                variants.append(v)
        out.append({
            "ref": f"{pid}/{mid}", "id": str(mid), "provider": str(pid),
            "name": str(m.get("name") or mid), "variants": variants,
        })
    return out


class OpenCodeAdapter(HarnessAdapter):
    """HarnessAdapter over one OpenCode V2 instance (through OpenCodeClient)."""
    kind = "opencode"

    def __init__(self, client: OpenCodeClient, system_id: str = ""):
        """Wrap a configured OpenCodeClient for one line."""
        super().__init__(system_id or client.system_id)
        self.client = client

    async def aclose(self) -> None:
        """Close the peer HTTP client."""
        await self.client.aclose()

    # -- presence / plan usage ------------------------------------------------
    async def health(self, timeout: float | None = None) -> dict:
        """Probe GET /api/info; returns {'version': ...} or raises SphereError."""
        info = await self.client.info(timeout=timeout or 5.0)
        return {"version": str(info.get("version") or "")}

    async def usage_limits(self) -> dict | None:
        """OpenCode Go plan meters + console budgets, or None when unavailable."""
        return await self.client.usage_limits()

    # -- conversation ---------------------------------------------------------
    async def create_session(self, *, title: str, metadata: dict | None = None, model: str | None = None) -> str:
        """Create a session on the peer (passing the selected model when set); returns its id."""
        data = await self.client.create_session(
            title=title, metadata=metadata or {}, model=parse_model_ref(model),
        )
        sid = data.get("id")
        if not sid:
            raise SphereError("peer_http", f"{self._label} returned no session id")
        return str(sid)

    async def send(
        self, session_id: str, *, message_id: str, text: str, description: str,
        metadata: dict, delivery: str = "steer", files: list[dict] | None = None,
    ) -> None:
        """Deliver a message: prompt with attachments when files are present, else synthetic."""
        if files:
            await self.client.prompt(
                session_id, message_id=message_id, text=text, files=files,
                metadata=metadata, delivery=delivery, resume=True,
            )
            return
        await self.client.synthetic(
            session_id, message_id=message_id, text=text, description=description,
            metadata=metadata, delivery=delivery, resume=True,
        )

    async def read_file(self, path: str, *, max_bytes: int | None = None) -> bytes:
        """Read a file from this OpenCode line's filesystem via its fs API."""
        return await self.client.read_file(path, max_bytes=max_bytes)

    async def poll_reply(self, session_id: str, message_id: str) -> dict:
        """Read the session's newest messages and extract the idle-gated reply to message_id."""
        msgs = await self.client.messages(session_id, limit=100, order="desc")
        return extract_reply(msgs, message_id)

    async def wait_for_activity(self, session_id: str, message_id: str, timeout: float) -> float:
        """Block on the peer's wait endpoint until the session idles or the timeout elapses."""
        idle = await self.client.wait(session_id, timeout=timeout)
        return 0.0 if idle else timeout

    # -- model selection ------------------------------------------------------
    async def list_models(self) -> list[dict]:
        """Normalized catalog of the peer's enabled models."""
        return normalize_models(await self.client.list_models())

    async def default_model_ref(self) -> str | None:
        """Canonical ref of the peer's instance-default model, or None."""
        try:
            default = await self.client.default_model()
        except SphereError:
            return None
        if isinstance(default, dict) and default.get("providerID") and (default.get("id") or default.get("modelID")):
            return f"{default['providerID']}/{default.get('id') or default.get('modelID')}"
        return None

    async def switch_model(self, session_id: str, model_ref: str) -> None:
        """Apply a canonical model ref to an existing session."""
        ref = parse_model_ref(model_ref)
        if ref is None:
            return
        await self.client.switch_model(session_id, ref)
