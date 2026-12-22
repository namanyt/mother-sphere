"""The switchboard's call logic: threads, delivery, correlation (reply matching), waiting, async settle."""
from __future__ import annotations

import asyncio
import json
import mimetypes
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import quote

from .errors import SphereError, error_payload
from .hub import Hub, utcnow
from .registry import Registry
from .store import Store


def _new_msg_id() -> str:
    # OpenCode requires message ids to start with "msg_"; keep ours recognisable: msg_spc<20 hex>
    return "msg_spc" + uuid.uuid4().hex[:20]


def _new_thread_id() -> str:
    return "spcth_" + uuid.uuid4().hex[:12]


def _basename(path: str) -> str:
    """Filename from a POSIX or Windows path."""
    name = str(path).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return name or "file"


def _attachments(raw) -> list[dict]:
    """Decode an attachment JSON column (list of metadata dicts) tolerantly."""
    if isinstance(raw, list):
        items = raw
    else:
        try:
            items = json.loads(raw or "[]")
        except Exception:
            items = []
    return [f for f in items if isinstance(f, dict) and f.get("id")] if isinstance(items, list) else []


def _file_meta(f: dict) -> dict:
    """The small metadata subset stored on message rows."""
    return {k: f[k] for k in ("id", "name", "mime", "size") if k in f}


class Conversation:
    """The call engine: threads, delivery, reply correlation, waiting, async settle and guardrails.

    All state is in-process (waiting table, burst counters, settle tasks); CDRs live in Store.
    """
    def __init__(
        self, store: Store, hub: Hub, registry: Registry, *,
        default_timeout_s: int = 600, max_timeout_s: int = 3600,
        max_depth: int = 3, burst_window_s: float = 120.0, burst_limit: int = 20,
        settle_timeout_s: int = 1800, notify_async: bool = True,
        max_file_bytes: int = 20 * 1024 * 1024, public_url: str = "",
    ):
        self.store = store
        self.hub = hub
        self.registry = registry
        self.default_timeout_s = default_timeout_s
        self.max_timeout_s = max_timeout_s
        self.max_depth = max_depth
        self.burst_window_s = burst_window_s
        self.burst_limit = burst_limit
        self.settle_timeout_s = settle_timeout_s
        self.notify_async = notify_async
        self.max_file_bytes = max_file_bytes
        self.max_files_per_message = 10
        # Public base URL for attachment download links (MOTHER_SPHERE_PUBLIC_URL); when unset we
        # fall back to the MCP request host seen by the most recent ask_agent call.
        self.public_url = (public_url or "").strip().rstrip("/")
        self._last_base_url = ""
        # waiter_system -> {target_system, ...}: refuse calls back into an agent that is waiting on you
        self._waiting: dict[str, set[str]] = {}
        # pair_key -> [monotonic timestamps] for the burst circuit breaker
        self._burst: dict[str, list[float]] = {}
        # message_id -> Task (background settle watchers)
        self._settlers: dict[str, asyncio.Task] = {}

    async def shutdown(self) -> None:
        """Cancel and await every background settle task."""
        tasks = list(self._settlers.values())
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        self._settlers.clear()

    # -- threads -----------------------------------------------------------
    def ensure_thread(self, sys_one: str, sys_two: str) -> dict:
        """Return (creating if needed) the persistent thread for a pair of systems, ordered a < b.
        """
        a, b = sorted((sys_one, sys_two))
        th = self.store.get_thread(a, b, "")
        if th is None:
            th = self.store.create_thread(_new_thread_id(), a, b, "", utcnow())
            self.hub.publish("thread.created", thread_id=th["id"], a=a, b=b)
        return th

    @staticmethod
    def _session_col(thread: dict, system_id: str) -> str:
        """Column of the thread session that lives on `system_id` (receives the peer's messages)."""
        return "session_a" if system_id == thread["system_a"] else "session_b"

    async def _ensure_session(self, thread: dict, system_id: str) -> str:
        """Return the thread session that lives on system_id, creating it with the line's model if missing.
        """
        col = self._session_col(thread, system_id)
        sid = thread.get(col)
        if sid:
            return sid
        system = self.registry.get(system_id)
        if not system:
            raise SphereError("unknown_system", f"no agent registered for '{system_id}'")
        adapter = self.registry.adapter_for(system)
        peer = thread["system_b"] if col == "session_a" else thread["system_a"]
        sid = await adapter.create_session(
            title=f"mother-sphere · with line@{peer}",
            metadata={"mother_sphere": {"thread_id": thread["id"], "peer": peer}},
            model=system.get("model"),
        )
        self.store.set_thread_session(thread["id"], col, sid)
        self.hub.publish("thread.session_created", thread_id=thread["id"], system=system_id, session_id=sid)
        return sid

    # -- file attachments ----------------------------------------------------
    async def _read_line_file(self, system_id: str, path: str) -> dict:
        """Read one file from a line's machine, store it, and return metadata + bytes."""
        system = self.registry.get(system_id)
        if not system:
            raise SphereError("unknown_system", f"no agent registered for '{system_id}'")
        adapter = self.registry.adapter_for(system)
        data = await adapter.read_file(path, max_bytes=self.max_file_bytes)
        name = _basename(path)
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        meta = self.store.insert_file(name, mime, data, utcnow())
        return {**meta, "data": data}

    def _files_with_data(self, meta_list: list[dict]) -> list[dict]:
        """Load stored bytes for a list of attachment metadata dicts."""
        out: list[dict] = []
        for meta in meta_list:
            row = self.store.get_file(str(meta.get("id")))
            if row is not None:
                out.append({**_file_meta(meta), "data": row["data"]})
        return out

    def _reply_files_from_outcome(self, outcome: dict) -> list[dict]:
        """Resolve file ids carried by a bridge turn outcome into metadata dicts."""
        raw = outcome.get("files")
        if not isinstance(raw, list):
            return []
        ids: list[str] = []
        for f in raw:
            if isinstance(f, str) and f:
                ids.append(f)
            elif isinstance(f, dict) and f.get("id"):
                ids.append(str(f["id"]))
        return [_file_meta(m) for m in self.store.get_files_meta(ids)]

    def _attachment_block(self, meta_list: list[dict], base_url: str | None = None) -> str:
        """Text manifest listing attachments with switchboard download URLs.

        Appended to every delivered message (and late-reply notification) that carries files so a
        receiver whose model can't read a native attachment — e.g. a PDF on a text-only model —
        can still download it from the switchboard with its shell tools.
        """
        if not meta_list:
            return ""
        base = (self.public_url or base_url or self._last_base_url or "").strip().rstrip("/")
        lines = [
            f"[mother-sphere] Attachments ({len(meta_list)}) — stored on the switchboard; "
            "download with GET:"
        ]
        for f in meta_list:
            name = f.get("name") or f.get("id") or "file"
            mime = f.get("mime") or "application/octet-stream"
            size = f.get("size")
            info = f"{mime}, {int(size):,} bytes" if isinstance(size, (int, float)) else str(mime)
            fid = quote(str(f.get("id") or ""), safe="")
            url = f"{base}/api/files/{fid}" if base else f"/api/files/{fid}"
            lines.append(f"- {name} ({info}): {url}")
        lines.append("If your model can't read an attachment natively, download it from its URL.")
        return "\n".join(lines)

    # -- delivery ----------------------------------------------------------
    async def deliver(
        self, from_sys: str, to_sys: str, text: str, delivery: str = "steer", *,
        depth: int = 0, caller_session: str | None = None, files: list[dict] | None = None,
        base_url: str | None = None,
    ) -> dict:
        """Deliver a message into the target's thread session. Returns the message record (CDR).

        Attachments are delivered natively (OpenCode prompt files / bridge local paths) and the
        message text also carries a download-URL manifest (`_attachment_block`).
        """
        thread = self.ensure_thread(from_sys, to_sys)
        target = self.registry.get(to_sys)
        if not target:
            raise SphereError("unknown_system", f"no agent registered for '{to_sys}'")
        t0 = time.monotonic()
        msg_id = _new_msg_id()
        now = utcnow()
        file_meta = [_file_meta(f) for f in (files or [])]
        self.store.insert_message({
            "id": msg_id, "thread_id": thread["id"], "from_sys": from_sys, "to_sys": to_sys,
            "text": text, "delivery": delivery, "state": "created", "created_at": now,
            "depth": depth, "caller_session": caller_session, "files": file_meta,
        })
        self.hub.publish(
            "message.sent", message_id=msg_id, thread_id=thread["id"],
            from_sys=from_sys, to_sys=to_sys, preview=text[:120], depth=depth,
            files=len(file_meta),
        )

        adapter = self.registry.adapter_for(target)
        hdr = f"[line@{from_sys} → you]" + (f" · depth {depth}/{self.max_depth}" if depth else "")
        formatted = f"{hdr}\n{text}" if text else hdr
        if file_meta:
            block = self._attachment_block(file_meta, base_url)
            if block:
                formatted = f"{formatted}\n\n{block}"
        meta = {"mother_sphere": {"message_id": msg_id, "thread_id": thread["id"], "from": from_sys, "to": to_sys}}
        sid: str | None = None
        try:
            for attempt in range(2):
                sid = await self._ensure_session(thread, to_sys)
                try:
                    await adapter.send(
                        sid, message_id=msg_id, text=formatted,
                        description=f"line@{from_sys} → you", metadata=meta, delivery=delivery,
                        files=files or None,
                    )
                    break
                except SphereError as e:
                    if e.code == "session_missing" and attempt == 0:
                        # session vanished (peer reset/deleted it): recreate once and retry
                        self.store.set_thread_session(thread["id"], self._session_col(thread, to_sys), None)
                        self.hub.publish("thread.session_reset", thread_id=thread["id"], system=to_sys)
                        thread = self.store.get_thread_by_id(thread["id"])  # type: ignore[assignment]
                        continue
                    raise
        except SphereError as e:
            self.store.update_message(msg_id, state="failed", error_code=e.code, error_text=e.detail[:500])
            self.hub.publish(
                "message.failed", message_id=msg_id, from_sys=from_sys, to_sys=to_sys, error=e.code,
            )
            return self.store.get_message(msg_id)  # type: ignore[return-value]

        now2 = utcnow()
        self.store.update_message(
            msg_id, state="delivered", delivered_at=now2, opencode_session_id=sid,
            delivery_ms=int((time.monotonic() - t0) * 1000),
        )
        self.store.touch_thread(thread["id"], now2)
        self.hub.publish("message.delivered", message_id=msg_id, from_sys=from_sys, to_sys=to_sys, session_id=sid)
        return self.store.get_message(msg_id)  # type: ignore[return-value]

    # -- reply correlation -------------------------------------------------
    @staticmethod
    def _usage_fields(outcome: dict) -> dict:
        """Map a normalized reply outcome's usage/model to messages-table columns."""
        fields: dict = {}
        u = outcome.get("usage")
        if isinstance(u, dict):
            fields.update({
                "input_tokens": int(u.get("input") or 0),
                "output_tokens": int(u.get("output") or 0),
                "reasoning_tokens": int(u.get("reasoning") or 0),
                "cache_read_tokens": int(u.get("cache_read") or 0),
                "cache_write_tokens": int(u.get("cache_write") or 0),
                "cost_usd": round(float(u.get("cost") or 0.0), 6),
            })
        if outcome.get("model"):
            fields["model"] = outcome["model"]
        return fields

    def _latency_ms(self, msg: dict) -> int:
        """Milliseconds between delivery and now (wall clock) — the reply latency."""
        try:
            delivered = datetime.fromisoformat(msg["delivered_at"])
        except Exception:
            delivered = datetime.now(timezone.utc)
        return int((datetime.now(timezone.utc) - delivered).total_seconds() * 1000)

    def _fail(self, mid: str, code: str, text: str) -> dict:
        """Mark a CDR row failed, publish message.failed and return the caller-facing outcome dict.
        """
        self.store.update_message(mid, state="failed", error_code=code, error_text=text[:500])
        m = self.store.get_message(mid) or {}
        self.hub.publish("message.failed", message_id=mid, from_sys=m.get("from_sys"), to_sys=m.get("to_sys"), error=code)
        return {"state": "failed", "error_code": code, "error_text": text}

    async def wait_reply(self, msg: dict, timeout_s: int) -> dict:
        """Wait for the reply to `msg` on its thread session. Returns dict with state."""
        system = self.registry.get(msg["to_sys"])
        if not system:
            return self._fail(msg["id"], "unknown_system", f"no agent registered for '{msg['to_sys']}'")
        adapter = self.registry.adapter_for(system)
        sid = msg.get("opencode_session_id")
        if not sid:
            return self._fail(msg["id"], "internal", "message has no session id")
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                outcome = await adapter.poll_reply(sid, msg["id"])
            except SphereError as e:
                if e.code == "session_missing":
                    return self._fail(msg["id"], "session_missing", "the thread session disappeared while waiting")
                return self._fail(msg["id"], e.code, e.detail)
            if outcome["kind"] == "reply":
                text = outcome["text"]
                latency = self._latency_ms(msg)
                fields: dict = dict(
                    state="answered", answered_at=utcnow(),
                    latency_ms=latency, reply_text=text, **self._usage_fields(outcome),
                )
                outcome_files = self._reply_files_from_outcome(outcome)
                if outcome_files:
                    fields["reply_files_json"] = json.dumps(outcome_files, ensure_ascii=False)
                self.store.update_message(msg["id"], **fields)
                row = self.store.get_message(msg["id"]) or {}
                reply_files = _attachments(row.get("reply_files_json"))
                self.hub.publish(
                    "message.reply", message_id=msg["id"], from_sys=msg["from_sys"], to_sys=msg["to_sys"],
                    latency_ms=latency, reply_preview=text[:160], files=len(reply_files),
                )
                return {"state": "answered", "text": text, "latency_ms": latency, "reply_files": reply_files}
            if outcome["kind"] == "error":
                return self._fail(msg["id"], "turn_failed", outcome["text"])
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.store.update_message(msg["id"], state="awaiting")
                self.hub.publish(
                    "message.timeout", message_id=msg["id"], from_sys=msg["from_sys"], to_sys=msg["to_sys"],
                    waited_s=timeout_s,
                )
                return {"state": "awaiting"}
            # block until the line shows activity (returns at once when idle), then re-check
            try:
                await adapter.wait_for_activity(sid, msg["id"], timeout=min(remaining, 10.0))
            except SphereError:
                pass
            await asyncio.sleep(0.2)

    # -- async settle (replies that arrive after the caller stopped blocking) --------
    def _ensure_settler(self, msg: dict) -> None:
        """Start a background settle watcher for a message if one is not already running."""
        mid = msg["id"]
        t = self._settlers.get(mid)
        if t is not None and not t.done():
            return
        self._settlers[mid] = asyncio.create_task(self._settle(msg), name=f"settle-{mid}")

    async def _settle(self, msg: dict) -> None:
        """Background watcher: records the reply when it lands and notifies the caller."""
        try:
            mid = msg["id"]
            sid = msg.get("opencode_session_id")
            if not sid:
                return
            deadline = time.monotonic() + self.settle_timeout_s
            while time.monotonic() < deadline:
                system = self.registry.get(msg["to_sys"])
                if not system:
                    return
                adapter = self.registry.adapter_for(system)
                try:
                    outcome = await adapter.poll_reply(sid, mid)
                except SphereError as e:
                    if e.code == "session_missing":
                        return
                    await asyncio.sleep(1.0)
                    continue
                if outcome["kind"] == "reply":
                    text = outcome["text"]
                    latency = self._latency_ms(msg)
                    fields: dict = dict(
                        state="answered", answered_at=utcnow(), latency_ms=latency,
                        reply_text=text, async_reply=1, **self._usage_fields(outcome),
                    )
                    outcome_files = self._reply_files_from_outcome(outcome)
                    if outcome_files:
                        fields["reply_files_json"] = json.dumps(outcome_files, ensure_ascii=False)
                    self.store.update_message(mid, **fields)
                    row = self.store.get_message(mid) or {}
                    reply_files = _attachments(row.get("reply_files_json"))
                    self.hub.publish(
                        "message.reply", message_id=mid, from_sys=msg["from_sys"], to_sys=msg["to_sys"],
                        latency_ms=latency, reply_preview=text[:160], delayed=True, files=len(reply_files),
                    )
                    await self._notify_caller(msg, text, reply_files)
                    return
                if outcome["kind"] == "error":
                    self.store.update_message(mid, async_reply=1)
                    self._fail(mid, "turn_failed", outcome["text"])
                    return
                try:
                    await adapter.wait_for_activity(sid, mid, timeout=min(max(deadline - time.monotonic(), 0.2), 10.0))
                except SphereError:
                    pass
                await asyncio.sleep(0.3)
            # settle window expired without a reply: fail it so "In flight" stays truthful
            self.store.update_message(mid, async_reply=1)
            self._fail(mid, "no_reply", f"no reply arrived within {int(self.settle_timeout_s)}s of delivery")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # pragma: no cover - last-resort CDR note
            try:
                self.store.update_message(msg["id"], error_code="settle_error", error_text=str(e)[:300])
            except Exception:
                pass

    async def _notify_caller(self, msg: dict, text: str, reply_files: list[dict] | None = None) -> bool:
        """Push a late reply into the caller's origin session (synthetic notification)."""
        if not self.notify_async:
            return False
        caller_session = msg.get("caller_session")
        if not caller_session:
            return False
        caller = self.registry.get(msg["from_sys"])
        if not caller:
            return False
        adapter = self.registry.adapter_for(caller)
        snippet = text if len(text) <= 4000 else text[:4000] + " …"
        note = (
            f"[mother-sphere] line@{msg['to_sys']} replied to your message "
            f"\"{(msg['text'] or '')[:100]}\":\n\n{snippet}\n\n"
            f"(message {msg['id']} — the reply is recorded; continue the thread with ask_agent if needed)"
        )
        reply_meta = [_file_meta(f) for f in (reply_files or [])]
        if reply_meta:
            block = self._attachment_block(reply_meta)
            if block:
                note = f"{note}\n\n{block}"
        note_id = "msg_spn" + str(msg["id"])[-20:]
        files = self._files_with_data(reply_files or [])
        try:
            await adapter.send(
                caller_session, message_id=note_id, text=note,
                description=f"line@{msg['to_sys']} replied",
                metadata={"mother_sphere": {"kind": "reply_notify", "message_id": msg["id"]}},
                delivery="steer", files=files or None,
            )
        except SphereError as e:
            self.hub.publish("notify.failed", message_id=msg["id"], error=e.code)
            return False
        self.store.update_message(msg["id"], notified=1)
        self.hub.publish("notify.sent", message_id=msg["id"], to=msg["from_sys"])
        return True

    # -- caller-facing ask --------------------------------------------------
    def _waiting_add(self, waiter: str, target: str) -> None:
        """Record that `waiter` is blocked waiting for `target` (drives the caller_waiting guard).
        """
        self._waiting.setdefault(waiter, set()).add(target)

    def _waiting_remove(self, waiter: str, target: str) -> None:
        """Clear a waiting relationship once the wait is over."""
        s = self._waiting.get(waiter)
        if s:
            s.discard(target)
            if not s:
                self._waiting.pop(waiter, None)

    @staticmethod
    def _pair_key(a: str, b: str) -> str:
        """Unordered pair key 'a--b' for per-pair burst accounting."""
        return "--".join(sorted((a, b)))

    def _burst_check(self, from_sys: str, to_sys: str) -> None:
        """Sliding-window circuit breaker per pair; raises SphereError('burst_limit') when tripped.
        """
        if self.burst_limit <= 0:
            return
        now = time.monotonic()
        key = self._pair_key(from_sys, to_sys)
        stamps = [t for t in self._burst.setdefault(key, []) if now - t < self.burst_window_s]
        if len(stamps) >= self.burst_limit:
            self._burst[key] = stamps
            raise SphereError(
                "burst_limit",
                f"circuit breaker: {self.burst_limit} messages between {from_sys} and {to_sys} "
                f"within {int(self.burst_window_s)}s — pause a moment before messaging again",
            )
        stamps.append(now)
        self._burst[key] = stamps

    def _compute_depth(self, caller_session: str | None) -> int:
        """Delegation depth: the parent message's depth + 1 when the caller's session belongs to a
        known message, else 0.
        """
        if not caller_session:
            return 0
        parent = self.store.find_message_by_session(caller_session)
        if not parent:
            return 0
        return int(parent.get("depth") or 0) + 1

    async def ask(
        self, from_sys: str, to_sys: str, message: str, *,
        wait: bool = True, timeout_s: int | None = None, delivery: str = "steer",
        caller_session: str | None = None, files: list[str] | None = None,
        base_url: str | None = None,
    ) -> dict:
        """Caller-facing ask: validate input, check the guardrails, deliver the message and
        optionally wait for its reply (see docs/architecture.md §3 and docs/protocol.md §1).

        `files` are local paths on the caller's machine (read through its OpenCode fs API) to
        attach to the outgoing message. `base_url` is the switchboard URL the caller used (for
        attachment download links in the delivered text). Returns the MCP result dict.
        """
        if base_url:
            self._last_base_url = str(base_url).strip().rstrip("/")
        if from_sys == to_sys:
            return {"ok": False, "error": "self_message", "detail": "you cannot message yourself over mother-sphere"}
        paths = [str(p).strip() for p in (files or []) if str(p).strip()]
        if not message or not message.strip():
            if not paths:
                return {"ok": False, "error": "bad_message", "detail": "message must not be empty"}
        if len(paths) > self.max_files_per_message:
            return {
                "ok": False, "error": "too_many_files",
                "detail": f"at most {self.max_files_per_message} files per message",
            }
        if delivery not in ("steer", "queue"):
            return {"ok": False, "error": "bad_delivery", "detail": "delivery must be 'steer' or 'queue'"}
        if not self.registry.get(to_sys):
            return {
                "ok": False, "error": "unknown_system",
                "detail": f"no agent registered for '{to_sys}' (list_agents shows the directory)",
            }
        timeout = max(1, min(int(timeout_s or self.default_timeout_s), self.max_timeout_s))

        try:
            self._burst_check(from_sys, to_sys)
        except SphereError as e:
            return {"ok": False, "error": e.code, "detail": e.detail}

        depth = self._compute_depth(caller_session)
        if depth > self.max_depth:
            return {
                "ok": False, "error": "depth_limit",
                "detail": f"delegation depth limit ({self.max_depth}) reached — do the work here instead of delegating further.",
            }

        # guard: don't message an agent that is currently waiting on your reply
        if from_sys in self._waiting.get(to_sys, set()):
            return {
                "ok": False, "error": "caller_waiting",
                "detail": f"line@{to_sys} is waiting on your reply right now — answer directly in your turn instead of messaging back.",
            }

        attachments: list[dict] = []
        for path in paths:
            try:
                attachments.append(await self._read_line_file(from_sys, path))
            except SphereError as e:
                return {"ok": False, "error": e.code, "detail": e.detail}
        sent_files = [_file_meta(f) for f in attachments]

        msg = await self.deliver(
            from_sys, to_sys, (message or "").strip(), delivery, depth=depth,
            caller_session=caller_session, files=attachments, base_url=base_url,
        )
        if msg["state"] == "failed":
            return {
                "ok": False, "error": msg.get("error_code") or "delivery_failed",
                "detail": msg.get("error_text") or "", "message_id": msg["id"],
            }
        if not wait:
            self._ensure_settler(msg)
            res = {
                "ok": True, "state": "delivered", "system": to_sys, "message_id": msg["id"],
                "detail": "delivered — the reply will be recorded and sent to you as a notification / in agent_inbox.",
            }
            if sent_files:
                res["files"] = sent_files
            return res

        self._waiting_add(from_sys, to_sys)
        try:
            out = await self.wait_reply(msg, timeout)
        finally:
            self._waiting_remove(from_sys, to_sys)

        if out["state"] == "answered":
            res = {
                "ok": True, "state": "answered", "system": to_sys, "message_id": msg["id"],
                "reply": out["text"], "latency_ms": out.get("latency_ms"),
            }
            if sent_files:
                res["files"] = sent_files
            if out.get("reply_files"):
                res["reply_files"] = out["reply_files"]
            return res
        if out["state"] == "awaiting":
            self._ensure_settler(self.store.get_message(msg["id"]) or msg)
            res = {
                "ok": True, "state": "awaiting", "system": to_sys, "message_id": msg["id"],
                "detail": f"No reply within {timeout}s — the message is delivered and line@{to_sys} may still be working. "
                          f"Don't resend; you will be notified when the reply lands (or check agent_thread later).",
            }
            if sent_files:
                res["files"] = sent_files
            return res
        return {
            "ok": False, "error": out.get("error_code") or "turn_failed",
            "detail": out.get("error_text") or "", "message_id": msg["id"],
        }

    async def attach_file(
        self, system_id: str, path: str, *, caller_session: str | None = None,
        message_id: str | None = None,
    ) -> dict:
        """Attach a file on system_id's machine to the reply of its pending incoming message."""
        msg = None
        if message_id:
            msg = self.store.get_message(str(message_id).strip())
            if msg is None or msg.get("to_sys") != system_id:
                return {"ok": False, "error": "unknown_message", "detail": f"no message '{message_id}' waiting on {system_id}"}
            if msg.get("state") not in ("delivered", "awaiting"):
                return {"ok": False, "error": "no_pending_message", "detail": f"message '{message_id}' is not waiting for a reply"}
        elif caller_session:
            msg = self.store.find_pending_message(system_id, caller_session)
            if msg is None:
                return {
                    "ok": False, "error": "no_pending_message",
                    "detail": "no delivered message is waiting for your reply in this session — "
                              "use ask_agent(files=[...]) to send a new message with files instead",
                }
        else:
            return {"ok": False, "error": "no_session", "detail": "caller session unavailable — pass message_id"}
        try:
            f = await self._read_line_file(system_id, path)
        except SphereError as e:
            return {"ok": False, "error": e.code, "detail": e.detail}
        meta = _file_meta(f)
        existing = _attachments(msg.get("reply_files_json"))
        existing.append(meta)
        self.store.update_message(msg["id"], reply_files_json=json.dumps(existing, ensure_ascii=False))
        return {"ok": True, "message_id": msg["id"], "file": meta}

    # -- transcripts & inbox -------------------------------------------------
    def thread_transcript(self, viewer: str, other: str, limit: int = 20) -> list[dict]:
        """Messages + replies between viewer and other, newest first (agent_thread shape)."""
        a, b = sorted((viewer, other))
        th = self.store.get_thread(a, b, "")
        if not th:
            return []
        rows = self.store.list_thread_messages(th["id"], limit=limit)
        out = []
        for m in rows:
            out.append({
                "time": m["created_at"], "from": m["from_sys"], "to": m["to_sys"],
                "text": m["text"], "state": m["state"], "reply": m.get("reply_text"),
                "latency_ms": m.get("latency_ms"), "error": m.get("error_code"),
                "delayed": bool(m.get("async_reply")),
                "tokens_in": m.get("input_tokens"), "tokens_out": m.get("output_tokens"),
                "cost_usd": m.get("cost_usd"), "model": m.get("model"),
                "files": _attachments(m.get("files_json")),
                "reply_files": _attachments(m.get("reply_files_json")),
            })
        return out

    def inbox(self, system_id: str, limit: int = 20) -> list[dict]:
        """Asynchronously settled messages sent by system_id (agent_inbox shape)."""
        out = []
        for m in self.store.list_inbox_messages(system_id, limit):
            out.append({
                "message_id": m["id"], "to": m["to_sys"], "your_message": m["text"],
                "reply": m.get("reply_text"), "state": m["state"],
                "answered_at": m.get("answered_at"), "latency_ms": m.get("latency_ms"),
                "notified": bool(m.get("notified")),
                "files": _attachments(m.get("files_json")),
                "reply_files": _attachments(m.get("reply_files_json")),
            })
        return out

    # -- per-line model selection -------------------------------------------
    async def list_models_for(self, system_id: str, query: str | None = None) -> dict:
        """The model catalog of one system (fetched live from its harness adapter) + current/default.

        `query` filters by case-insensitive substrings over name / provider / ref / variants."""
        system = self.registry.get(system_id)
        if not system:
            raise SphereError("unknown_system", f"no agent registered for '{system_id}'")
        adapter = self.registry.adapter_for(system)
        models = await adapter.list_models()
        try:
            default_ref = await adapter.default_model_ref()
        except SphereError:
            default_ref = None
        out = []
        for m in models:
            pid, mid = m.get("provider") or "", m.get("id") or ""
            if not pid or not mid:
                continue
            out.append({
                "ref": m.get("ref") or f"{pid}/{mid}", "id": mid, "provider": pid,
                "name": m.get("name") or mid, "variants": list(m.get("variants") or []),
            })
        total = len(out)
        q = (query or "").strip().lower()
        if q:
            parts = q.split()
            out = [
                m for m in out
                if all(p in f"{m['name']} {m['provider']} {m['ref']} {' '.join(m['variants'])}".lower() for p in parts)
            ]
        return {"ok": True, "system": system_id, "current": system.get("model"),
                "default": default_ref, "query": query or None, "total": total, "models": out}

    async def set_line_model(self, system_id: str, model: str | None, variant: str | None = None) -> dict:
        """Set (or clear, with 'default') the model a line's agent uses for Mother Sphere replies."""
        system = self.registry.get(system_id)
        if not system:
            return {"ok": False, "error": "unknown_system", "detail": f"no agent registered for '{system_id}'"}
        adapter = self.registry.adapter_for(system)
        try:
            canonical, effective = await adapter.resolve_model(model, variant)
        except SphereError as e:
            return error_payload(e)

        warnings: list[str] = []
        switched = 0
        if effective:
            for th in self.store.list_threads_for_system(system_id):
                col = "session_a" if th["system_a"] == system_id else "session_b"
                sid = th.get(col)
                if not sid:
                    continue
                try:
                    await adapter.switch_model(sid, effective)
                    switched += 1
                except SphereError as e:
                    if e.code == "session_missing":
                        self.store.set_thread_session(th["id"], col, None)
                        warnings.append("a thread session was missing — cleared so it gets recreated")
                    else:
                        warnings.append(f"switch on a thread session failed: {e.code}")

        self.store.update_system(system_id, model=canonical)
        self.hub.publish("line.model", system=system_id, model=canonical, switched=switched)
        return {"ok": True, "system": system_id, "model": canonical,
                "switched_sessions": switched, "warnings": warnings}
