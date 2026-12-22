"""Registry: the directory of systems (agents) + presence + per-system harness adapters."""
from __future__ import annotations

import asyncio
import json
import re
import time

from .errors import SphereError
from .harnesses import (
    BridgeAdapter,
    BridgeHub,
    HarnessAdapter,
    OpenCodeAdapter,
    normalize_bridge_models,
)
from .hub import Hub, utcnow
from .opencode_client import OpenCodeClient
from .store import Store

SYSTEM_ID_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$")
BRIDGE_PROFILE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")


class Registry:
    """The directory of lines: registry CRUD, self-registration (OpenCode + bridge), presence
    polling and the per-line harness adapter cache.
    """
    def __init__(self, store: Store, hub: Hub, *, presence_interval: float = 15.0, http_timeout: float = 10.0,
                 bridge_grace_s: float = 45.0):
        self.store = store
        self.hub = hub
        self.presence_interval = presence_interval
        self.http_timeout = http_timeout
        # after a switchboard start, bridge lines get this long to re-register before presence may
        # mark them offline (their long-polls notice the restart and reconnect within seconds)
        self.bridge_grace_s = bridge_grace_s
        self._started = time.monotonic()
        self.bridge_hub = BridgeHub()
        self._adapters: dict[str, HarnessAdapter] = {}
        self._adapter_keys: dict[str, tuple] = {}

    # -- adapters ------------------------------------------------------------
    def adapter_for(self, system: dict) -> HarnessAdapter:
        """Return the cached adapter for a system, rebuilding it when harness, URL or password changed.
        """
        sid = system["id"]
        harness = str(system.get("harness") or "opencode")
        if harness.startswith("bridge"):
            if self._adapter_keys.get(sid) != ("bridge", harness):
                self._drop_adapter(sid)
                self._adapters[sid] = BridgeAdapter(sid, self.bridge_hub, line=self.bridge_hub.get_or_create(sid))
                self._adapter_keys[sid] = ("bridge", harness)
            return self._adapters[sid]
        key = ("opencode", (system.get("opencode_url") or "").rstrip("/"), system.get("opencode_password") or "")
        if self._adapter_keys.get(sid) != key:
            self._drop_adapter(sid)
            client = OpenCodeClient(key[1], key[2], system_id=sid, timeout=self.http_timeout)
            self._adapters[sid] = OpenCodeAdapter(client, system_id=sid)
            self._adapter_keys[sid] = key
        return self._adapters[sid]

    def _drop_adapter(self, sid: str) -> None:
        """Forget the adapter for a system and close it in the background."""
        self._adapter_keys.pop(sid, None)
        old = self._adapters.pop(sid, None)
        if old is not None:
            try:
                asyncio.get_running_loop().create_task(old.aclose())
            except RuntimeError:
                pass

    async def aclose(self) -> None:
        """Close every cached adapter."""
        for a in list(self._adapters.values()):
            try:
                await a.aclose()
            except Exception:
                pass
        self._adapters.clear()
        self._adapter_keys.clear()

    # -- registry ----------------------------------------------------------
    def get(self, sid: str) -> dict | None:
        """Registry lookup by system id."""
        return self.store.get_system(sid)

    def list(self) -> list[dict]:
        """All registered lines."""
        return self.store.list_systems()

    async def register(
        self, system_id: str, *, introduction: str, opencode_url: str, opencode_password: str,
        label: str | None = None, tags: list[str] | None = None,
    ) -> dict:
        """Register (or update) an OpenCode-backed line; validated live against its /api/info."""
        sid = (system_id or "").strip().lower()
        if not SYSTEM_ID_RE.match(sid):
            raise SphereError("bad_system_id", "system id must be lowercase letters/digits/dashes (1-32 chars)")
        if not (introduction or "").strip():
            raise SphereError("bad_introduction", "introduction must not be empty — introduce yourself")
        url = (opencode_url or "").strip().rstrip("/")
        if not (url.startswith("http://") or url.startswith("https://")):
            raise SphereError("bad_url", "opencode_url must be an absolute http(s) URL")
        if not opencode_password:
            raise SphereError("bad_password", "opencode_password must not be empty")
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()][:16]
        label = (label or sid).strip() or sid

        # validate: the peer's OpenCode must answer /api/info with these credentials
        probe = OpenCodeAdapter(
            OpenCodeClient(url, opencode_password, system_id=sid, timeout=6.0), system_id=sid,
        )
        try:
            t0 = time.perf_counter()
            info = await probe.health(timeout=6.0)
            latency = int((time.perf_counter() - t0) * 1000)
            try:
                plan = await probe.usage_limits()
            except SphereError:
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
                opencode_url=url, opencode_password=opencode_password, harness="opencode", updated_at=now,
                online=1, latency_ms=latency, last_seen_at=now, oc_version=version,
                plan_json=plan_json, plan_at=plan_at,
            )
            self.bridge_hub.remove(sid)
            event = "registry.updated"
        else:
            self.store.insert_system({
                "id": sid, "label": label, "introduction": introduction.strip(), "tags": clean_tags,
                "opencode_url": url, "opencode_password": opencode_password, "harness": "opencode",
                "online": 1, "latency_ms": latency, "last_seen_at": now, "oc_version": version,
                "registered_at": now, "updated_at": now,
            })
            if plan_json is not None:
                self.store.update_system(sid, plan_json=plan_json, plan_at=plan_at)
            event = "registry.registered"
        self.hub.publish(event, system=sid, label=label, online=True, latency_ms=latency, harness="opencode")
        return self.store.get_system(sid)  # type: ignore[return-value]

    async def register_bridge(
        self, system_id: str, *, introduction: str, label: str | None = None, tags: list[str] | None = None,
        profile: str = "custom", version: str = "", models: object = None, cwd: str = "", hostname: str = "",
    ) -> dict:
        """Register (or refresh) a bridged line — its `sphere_bridge.py` client called in."""
        sid = (system_id or "").strip().lower()
        if not SYSTEM_ID_RE.match(sid):
            raise SphereError("bad_system_id", "system id must be lowercase letters/digits/dashes (1-32 chars)")
        if not (introduction or "").strip():
            raise SphereError("bad_introduction", "introduction must not be empty — introduce yourself")
        prof = (profile or "custom").strip().lower()
        if not BRIDGE_PROFILE_RE.match(prof):
            prof = "custom"
        catalog = normalize_bridge_models(models, prof)
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()][:16]
        label = (label or "").strip() or sid

        existing = self.store.get_system(sid)
        if existing and not str(existing.get("harness") or "opencode").startswith("bridge"):
            raise SphereError(
                "system_exists",
                f"'{sid}' is already registered as an OpenCode line — pick another id (or unregister that agent first)",
            )

        line = self.bridge_hub.get_or_create(sid)
        line.register(
            profile=prof, version=str(version or ""), catalog=catalog,
            cwd=str(cwd or ""), hostname=str(hostname or ""),
        )
        now = utcnow()
        harness = f"bridge:{prof}"
        version_txt = str(version or "") or f"bridge:{prof}"
        if existing:
            card_changed = (
                existing.get("label") != label
                or (existing.get("introduction") or "") != introduction.strip()
                or (existing.get("tags") or []) != clean_tags
                or str(existing.get("harness") or "") != harness
                or str(existing.get("oc_version") or "") != version_txt
            )
            was_online = bool(existing.get("online"))
            self.store.update_system(
                sid, label=label, introduction=introduction.strip(), tags=clean_tags, online=1,
                latency_ms=None, last_seen_at=now, oc_version=version_txt, updated_at=now, harness=harness,
            )
            if card_changed:
                self.hub.publish("registry.updated", system=sid, label=label, online=True, latency_ms=None, harness=harness)
            elif not was_online:
                # reconnecting bridge whose card didn't change -> just "is online"
                self.hub.publish("presence", system=sid, online=True, latency_ms=None)
            # else: silent refresh (switchboard restart / brief reconnect) — keeps the feed clean
        else:
            self.store.insert_system({
                "id": sid, "label": label, "introduction": introduction.strip(), "tags": clean_tags,
                "opencode_url": "", "opencode_password": "", "harness": harness, "online": 1,
                "latency_ms": None, "last_seen_at": now, "oc_version": version_txt,
                "registered_at": now, "updated_at": now,
            })
            self.hub.publish("registry.registered", system=sid, label=label, online=True, latency_ms=None, harness=harness)
        return self.store.get_system(sid)  # type: ignore[return-value]

    def unregister(self, system_id: str) -> None:
        """Remove a line, its bridge state and its adapter; publishes registry.removed."""
        if not self.store.get_system(system_id):
            raise SphereError("unknown_system", f"no agent registered for '{system_id}'")
        self.store.delete_system(system_id)
        self.bridge_hub.remove(system_id)
        self._drop_adapter(system_id)
        self.hub.publish("registry.removed", system=system_id)

    def set_status(self, system_id: str, text: str) -> dict:
        """Set a line's status line (trimmed to 200 chars); publishes status."""
        if not self.store.get_system(system_id):
            raise SphereError("unknown_system", f"no agent registered for '{system_id}'")
        status = (text or "").strip()[:200]
        self.store.update_system(system_id, status=status)
        self.hub.publish("status", system=system_id, status=status)
        return self.store.get_system(system_id)  # type: ignore[return-value]

    # -- presence ----------------------------------------------------------
    async def check_presence(self) -> None:
        """One presence pass: probe every line, refresh version/latency/plan meters and publish
        presence when the online flag flips. Bridge lines get a startup grace period so a
        switchboard restart does not flap them offline before they reconnect.
        """
        in_grace = (time.monotonic() - self._started) < self.bridge_grace_s
        for s in self.store.list_systems():
            adapter = self.adapter_for(s)
            if adapter.kind == "bridge" and in_grace and getattr(adapter, "line", None) is not None \
                    and adapter.line.last_seen == 0:
                continue  # bridge hasn't had a chance to reconnect since the switchboard started
            ok = False
            latency = None
            version = None
            plan = None
            t0 = time.perf_counter()
            try:
                info = await adapter.health(timeout=min(5.0, self.http_timeout))
                ok = True
                if adapter.kind == "opencode":
                    latency = int((time.perf_counter() - t0) * 1000)
                version = str(info.get("version") or "")
                try:
                    plan = await adapter.usage_limits()
                except SphereError:
                    plan = None
            except SphereError:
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
        """Run check_presence() every presence_interval seconds until cancelled."""
        while True:
            try:
                await self.check_presence()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(self.presence_interval)
