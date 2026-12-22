"""Registry: the directory of systems (Eves) + presence + per-system OpenCode clients."""
from __future__ import annotations

import asyncio
import json
import re
import time

from .errors import EveCallError
from .hub import Hub, utcnow
from .opencode_client import OpenCodeClient
from .store import Store

SYSTEM_ID_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$")


class Registry:
    def __init__(self, store: Store, hub: Hub, *, presence_interval: float = 15.0, http_timeout: float = 10.0):
        self.store = store
        self.hub = hub
        self.presence_interval = presence_interval
        self.http_timeout = http_timeout
        self._clients: dict[str, OpenCodeClient] = {}
        self._client_keys: dict[str, tuple[str, str]] = {}

    # -- clients -----------------------------------------------------------
    def client_for(self, system: dict) -> OpenCodeClient:
        sid = system["id"]
        key = (system["opencode_url"].rstrip("/"), system["opencode_password"])
        if self._client_keys.get(sid) != key:
            old = self._clients.pop(sid, None)
            if old is not None:
                try:
                    asyncio.get_running_loop().create_task(old.aclose())
                except RuntimeError:
                    pass
            self._clients[sid] = OpenCodeClient(
                key[0], key[1], system_id=sid, timeout=self.http_timeout
            )
            self._client_keys[sid] = key
        return self._clients[sid]

    async def aclose(self) -> None:
        for c in list(self._clients.values()):
            try:
                await c.aclose()
            except Exception:
                pass
        self._clients.clear()
        self._client_keys.clear()

    # -- registry ----------------------------------------------------------
    def get(self, sid: str) -> dict | None:
        return self.store.get_system(sid)

    def list(self) -> list[dict]:
        return self.store.list_systems()

    async def register(
        self, system_id: str, *, introduction: str, opencode_url: str, opencode_password: str,
        label: str | None = None, tags: list[str] | None = None,
    ) -> dict:
        sid = (system_id or "").strip().lower()
        if not SYSTEM_ID_RE.match(sid):
            raise EveCallError("bad_system_id", "system id must be lowercase letters/digits/dashes (1-32 chars)")
        if not (introduction or "").strip():
            raise EveCallError("bad_introduction", "introduction must not be empty — introduce yourself")
        url = (opencode_url or "").strip().rstrip("/")
        if not (url.startswith("http://") or url.startswith("https://")):
            raise EveCallError("bad_url", "opencode_url must be an absolute http(s) URL")
        if not opencode_password:
            raise EveCallError("bad_password", "opencode_password must not be empty")
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()][:16]
        label = (label or sid).strip() or sid

        # validate: the peer's OpenCode must answer /api/info with these credentials
        probe = OpenCodeClient(url, opencode_password, system_id=sid, timeout=6.0)
        try:
            t0 = time.perf_counter()
            info = await probe.info()
            latency = int((time.perf_counter() - t0) * 1000)
            try:
                plan = await probe.usage_limits()
            except EveCallError:
                plan = None
        finally:
            await probe.aclose()

        now = utcnow()
        version = str(info.get("version") or "")
        plan_json = json.dumps(plan, ensure_ascii=False) if plan is not None else None
        plan_at = now if plan is not None else None
        existing = self.store.get_system(sid)
        if existing:
            self.store.update_system(
                sid, label=label, introduction=introduction.strip(), tags=clean_tags,
                opencode_url=url, opencode_password=opencode_password, updated_at=now,
                online=1, latency_ms=latency, last_seen_at=now, oc_version=version,
                plan_json=plan_json, plan_at=plan_at,
            )
            event = "registry.updated"
        else:
            self.store.insert_system({
                "id": sid, "label": label, "introduction": introduction.strip(), "tags": clean_tags,
                "opencode_url": url, "opencode_password": opencode_password, "online": 1,
                "latency_ms": latency, "last_seen_at": now, "oc_version": version,
                "registered_at": now, "updated_at": now,
            })
            if plan_json is not None:
                self.store.update_system(sid, plan_json=plan_json, plan_at=plan_at)
            event = "registry.registered"
        self.hub.publish(event, system=sid, label=label, online=True, latency_ms=latency)
        return self.store.get_system(sid)  # type: ignore[return-value]

    def unregister(self, system_id: str) -> None:
        if not self.store.get_system(system_id):
            raise EveCallError("unknown_system", f"no Eve registered for '{system_id}'")
        self.store.delete_system(system_id)
        self.hub.publish("registry.removed", system=system_id)

    def set_status(self, system_id: str, text: str) -> dict:
        if not self.store.get_system(system_id):
            raise EveCallError("unknown_system", f"no Eve registered for '{system_id}'")
        status = (text or "").strip()[:200]
        self.store.update_system(system_id, status=status)
        self.hub.publish("status", system=system_id, status=status)
        return self.store.get_system(system_id)  # type: ignore[return-value]

    # -- presence ----------------------------------------------------------
    async def check_presence(self) -> None:
        for s in self.store.list_systems():
            client = self.client_for(s)
            ok = False
            latency = None
            version = None
            plan = None
            t0 = time.perf_counter()
            try:
                info = await client.info(timeout=min(5.0, self.http_timeout))
                ok = True
                latency = int((time.perf_counter() - t0) * 1000)
                version = str(info.get("version") or "")
                try:
                    plan = await client.usage_limits()
                except EveCallError:
                    plan = None
            except EveCallError:
                pass
            changed = bool(s.get("online")) != ok
            upd: dict = dict(
                online=ok, latency_ms=latency if ok else s.get("latency_ms"),
                last_seen_at=utcnow() if ok else s.get("last_seen_at"),
                oc_version=version or s.get("oc_version"),
            )
            if plan is not None:
                upd["plan_json"] = json.dumps(plan, ensure_ascii=False)
                upd["plan_at"] = utcnow()
            self.store.update_system(s["id"], **upd)
            if changed:
                self.hub.publish("presence", system=s["id"], online=ok, latency_ms=latency)

    async def presence_loop(self) -> None:
        while True:
            try:
                await self.check_presence()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(self.presence_interval)
