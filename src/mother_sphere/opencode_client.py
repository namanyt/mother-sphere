"""Async client for one peer's OpenCode V2 HTTP API (Basic auth, fault mapping, retries)."""
from __future__ import annotations

import asyncio
import base64
from urllib.parse import quote

import httpx

from .errors import SphereError


class OpenCodeClient:
    """Async client for one peer's OpenCode V2 HTTP API: Basic auth, fault mapping and retries.

    All peer-specific HTTP details live here; errors are always SphereError with stable codes.
    """
    def __init__(self, base_url: str, password: str, *, system_id: str = "", timeout: float = 10.0):
        """Configure the async HTTP client (Basic auth opencode:<password>, base URL, timeout)."""
        self.system_id = system_id
        self.base_url = base_url.rstrip("/")
        self._password = password
        self._timeout = timeout
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            auth=("opencode", password),
            timeout=timeout,
        )

    async def aclose(self) -> None:
        """Close the underlying httpx client."""
        await self._client.aclose()

    def _sys(self) -> str:
        """Human-readable label for error messages (line@<id> or 'peer')."""
        return f"line@{self.system_id}" if self.system_id else "peer"

    async def _request(
        self, method: str, path: str, *, retries: int = 2, timeout: float | None = None,
        ok_codes: tuple[int, ...] = (200, 201, 204), **kw,
    ) -> httpx.Response:
        """Perform one request with retries and map transport/HTTP faults to SphereError codes
        (peer_offline, timeout, peer_auth, session_missing, peer_request, peer_http).
        """
        last_exc: SphereError | None = None
        for attempt in range(retries + 1):
            try:
                resp = await self._client.request(method, path, timeout=timeout or self._timeout, **kw)
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                last_exc = SphereError("peer_offline", f"{self._sys()} unreachable at {self.base_url} ({e.__class__.__name__})")
            except httpx.TimeoutException as e:
                last_exc = SphereError("timeout", f"{self._sys()} timed out ({e.__class__.__name__})")
            except httpx.TransportError as e:
                last_exc = SphereError("peer_offline", f"{self._sys()} transport error ({e.__class__.__name__})")
            else:
                if resp.status_code in ok_codes:
                    return resp
                if resp.status_code in (401, 403):
                    raise SphereError("peer_auth", f"{self._sys()} rejected the credentials (HTTP {resp.status_code})")
                if resp.status_code == 404:
                    if path.startswith("/api/session/"):
                        raise SphereError("session_missing", f"{self._sys()} returned 404 for {path}")
                    raise SphereError("peer_http", f"{self._sys()} returned 404 for {path}")
                if resp.status_code in (400, 409, 422):
                    raise SphereError("peer_request", f"{self._sys()} rejected the request (HTTP {resp.status_code}): {resp.text[:200]}")
                last_exc = SphereError("peer_http", f"{self._sys()} HTTP {resp.status_code}: {resp.text[:200]}")
                if resp.status_code < 500:
                    raise last_exc
            if attempt < retries:
                await asyncio.sleep(0.4 * (attempt + 1))
        assert last_exc is not None
        raise last_exc

    # -- API ---------------------------------------------------------------
    async def info(self, timeout: float = 5.0) -> dict:
        """GET /api/info — server identity/health."""
        r = await self._request("GET", "/api/info", retries=0, timeout=timeout)
        return r.json()

    async def create_session(self, title: str, metadata: dict | None = None, model: dict | None = None) -> dict:
        """POST /api/session — returns the Session.Info dict (with 'id')."""
        body: dict = {"title": title, "metadata": metadata or {}}
        if model:
            body["model"] = model
        r = await self._request("POST", "/api/session", json=body)
        return r.json()["data"]

    async def list_models(self) -> list[dict]:
        """GET /api/model — the model catalog available on this OpenCode instance."""
        r = await self._request("GET", "/api/model", retries=0)
        data = r.json().get("data", [])
        return data if isinstance(data, list) else []

    async def default_model(self) -> dict | None:
        """GET /api/model/default — the model used when a session has no explicit selection."""
        r = await self._request("GET", "/api/model/default", retries=0)
        data = r.json().get("data")
        return data if isinstance(data, dict) else None

    async def switch_model(self, session_id: str, model: dict) -> None:
        """POST /api/session/{id}/model — switch the session's model from its next model call on."""
        await self._request(
            "POST", f"/api/session/{session_id}/model", json={"model": model}, ok_codes=(200, 204),
        )

    async def synthetic(
        self, session_id: str, *, message_id: str, text: str, description: str,
        metadata: dict, delivery: str = "steer", resume: bool = True,
    ) -> dict:
        """POST /api/session/{id}/synthetic — deliver a notification-like message that wakes the agent."""
        r = await self._request(
            "POST", f"/api/session/{session_id}/synthetic",
            json={
                "id": message_id, "text": text, "description": description,
                "metadata": metadata, "delivery": delivery, "resume": resume,
            },
        )
        return r.json().get("data", {})

    async def prompt(
        self, session_id: str, *, message_id: str, text: str, files: list[dict] | None = None,
        metadata: dict, delivery: str = "steer", resume: bool = True,
    ) -> dict:
        """POST /api/session/{id}/prompt — deliver a user message, optionally with file attachments."""
        body: dict = {
            "id": message_id, "text": text, "metadata": metadata,
            "delivery": delivery, "resume": resume,
        }
        if files:
            body["files"] = [
                {
                    "uri": f"data:{f.get('mime') or 'application/octet-stream'};base64,"
                           + base64.b64encode(f.get("data") or b"").decode("ascii"),
                    "name": f.get("name") or "file",
                }
                for f in files
            ]
        r = await self._request("POST", f"/api/session/{session_id}/prompt", json=body)
        try:
            return r.json().get("data", {})
        except Exception:
            return {}

    async def read_file(self, path: str, *, max_bytes: int | None = None) -> bytes:
        """GET /api/fs/read/{path} — read a file on this peer's machine (streamed, size-capped)."""
        url_path = "/api/fs/read/" + quote(str(path), safe="/")
        try:
            async with self._client.stream("GET", url_path, timeout=60.0) as resp:
                if resp.status_code == 200:
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if max_bytes is not None and total > max_bytes:
                            raise SphereError(
                                "file_too_large",
                                f"{self._sys()} file '{path}' exceeds the {max_bytes}-byte limit",
                            )
                        chunks.append(chunk)
                    return b"".join(chunks)
                if resp.status_code == 404:
                    raise SphereError("file_not_found", f"{self._sys()} has no file '{path}'")
                if resp.status_code in (401, 403):
                    raise SphereError("peer_auth", f"{self._sys()} rejected the credentials (HTTP {resp.status_code})")
                body = (await resp.aread()).decode("utf-8", "replace")
                raise SphereError("peer_http", f"{self._sys()} HTTP {resp.status_code} reading '{path}': {body[:200]}")
        except SphereError:
            raise
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.TransportError, httpx.TimeoutException) as e:
            raise SphereError("peer_offline", f"{self._sys()} unreachable reading '{path}' ({e.__class__.__name__})")

    async def wait(self, session_id: str, timeout: float = 15.0) -> bool:
        """POST /api/experimental/session/{id}/wait. True = idle; False = client timed out."""
        try:
            await self._request(
                "POST", f"/api/experimental/session/{session_id}/wait",
                retries=0, timeout=timeout, ok_codes=(200, 204),
            )
            return True
        except SphereError as e:
            if e.code == "timeout":
                return False
            raise

    async def usage_limits(self) -> dict | None:
        """GET /api/experimental/usage/limits → Go plan meters + console budgets (None when unavailable)."""
        try:
            r = await self._request("GET", "/api/experimental/usage/limits", retries=0, timeout=5.0)
        except SphereError as e:
            if e.code in ("peer_http", "session_missing"):
                return None
            raise
        try:
            body = r.json()
        except Exception:
            return None
        data = body.get("data")
        return data if isinstance(data, dict) else None

    async def messages(self, session_id: str, *, limit: int = 50, order: str = "desc") -> list[dict]:
        """GET /api/session/{id}/message — list messages (newest first by default)."""
        r = await self._request(
            "GET", f"/api/session/{session_id}/message",
            params={"order": order, "limit": limit}, retries=1,
        )
        data = r.json().get("data", [])
        return data if isinstance(data, list) else []
