"""The switchboard's call logic: threads, delivery, correlation (reply matching), waiting, async settle."""
from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timezone

from .errors import EveCallError, error_payload
from .hub import Hub, utcnow
from .registry import Registry
from .store import Store


def _new_msg_id() -> str:
    # OpenCode requires message ids to start with "msg_"; keep ours recognisable: msg_evc<20 hex>
    return "msg_evc" + uuid.uuid4().hex[:20]


def _new_thread_id() -> str:
    return "evcth_" + uuid.uuid4().hex[:12]


class Conversation:
    def __init__(
        self, store: Store, hub: Hub, registry: Registry, *,
        default_timeout_s: int = 600, max_timeout_s: int = 3600,
        max_depth: int = 3, burst_window_s: float = 120.0, burst_limit: int = 20,
        settle_timeout_s: int = 1800, notify_async: bool = True,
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
        # waiter_system -> {target_system, ...}: refuse calls back into an Eve that is waiting on you
        self._waiting: dict[str, set[str]] = {}
        # pair_key -> [monotonic timestamps] for the burst circuit breaker
        self._burst: dict[str, list[float]] = {}
        # message_id -> Task (background settle watchers)
        self._settlers: dict[str, asyncio.Task] = {}

    async def shutdown(self) -> None:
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
        col = self._session_col(thread, system_id)
        sid = thread.get(col)
        if sid:
            return sid
        system = self.registry.get(system_id)
        if not system:
            raise EveCallError("unknown_system", f"no Eve registered for '{system_id}'")
        client = self.registry.client_for(system)
        peer = thread["system_b"] if col == "session_a" else thread["system_a"]
        data = await client.create_session(
            title=f"eve-call · with Eve@{peer}",
            metadata={"eve_call": {"thread_id": thread["id"], "peer": peer}},
            model=self._parse_model_ref(system.get("model")),
        )
        sid = data.get("id")
        if not sid:
            raise EveCallError("peer_http", f"Eve@{system_id} returned no session id")
        self.store.set_thread_session(thread["id"], col, sid)
        self.hub.publish("thread.session_created", thread_id=thread["id"], system=system_id, session_id=sid)
        return sid

    # -- delivery ----------------------------------------------------------
    async def deliver(
        self, from_sys: str, to_sys: str, text: str, delivery: str = "steer", *,
        depth: int = 0, caller_session: str | None = None,
    ) -> dict:
        """Deliver a message into the target's thread session. Returns the message record (CDR)."""
        thread = self.ensure_thread(from_sys, to_sys)
        target = self.registry.get(to_sys)
        if not target:
            raise EveCallError("unknown_system", f"no Eve registered for '{to_sys}'")
        t0 = time.monotonic()
        msg_id = _new_msg_id()
        now = utcnow()
        self.store.insert_message({
            "id": msg_id, "thread_id": thread["id"], "from_sys": from_sys, "to_sys": to_sys,
            "text": text, "delivery": delivery, "state": "created", "created_at": now,
            "depth": depth, "caller_session": caller_session,
        })
        self.hub.publish(
            "message.sent", message_id=msg_id, thread_id=thread["id"],
            from_sys=from_sys, to_sys=to_sys, preview=text[:120], depth=depth,
        )

        client = self.registry.client_for(target)
        hdr = f"[Eve@{from_sys} → you]" + (f" · depth {depth}/{self.max_depth}" if depth else "")
        formatted = f"{hdr}\n{text}"
        meta = {"eve_call": {"message_id": msg_id, "thread_id": thread["id"], "from": from_sys, "to": to_sys}}
        sid: str | None = None
        try:
            for attempt in range(2):
                sid = await self._ensure_session(thread, to_sys)
                try:
                    await client.synthetic(
                        sid, message_id=msg_id, text=formatted,
                        description=f"Eve@{from_sys} → you", metadata=meta,
                        delivery=delivery, resume=True,
                    )
                    break
                except EveCallError as e:
                    if e.code == "session_missing" and attempt == 0:
                        # session vanished (peer reset/deleted it): recreate once and retry
                        self.store.set_thread_session(thread["id"], self._session_col(thread, to_sys), None)
                        self.hub.publish("thread.session_reset", thread_id=thread["id"], system=to_sys)
                        thread = self.store.get_thread_by_id(thread["id"])  # type: ignore[assignment]
                        continue
                    raise
        except EveCallError as e:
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
    def _extract_reply(messages_desc: list[dict], our_id: str) -> dict:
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

    @staticmethod
    def _usage_fields(outcome: dict) -> dict:
        """Map an _extract_reply outcome's usage/model to messages-table columns."""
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
        try:
            delivered = datetime.fromisoformat(msg["delivered_at"])
        except Exception:
            delivered = datetime.now(timezone.utc)
        return int((datetime.now(timezone.utc) - delivered).total_seconds() * 1000)

    def _fail(self, mid: str, code: str, text: str) -> dict:
        self.store.update_message(mid, state="failed", error_code=code, error_text=text[:500])
        m = self.store.get_message(mid) or {}
        self.hub.publish("message.failed", message_id=mid, from_sys=m.get("from_sys"), to_sys=m.get("to_sys"), error=code)
        return {"state": "failed", "error_code": code, "error_text": text}

    async def wait_reply(self, msg: dict, timeout_s: int) -> dict:
        """Wait for the reply to `msg` on its thread session. Returns dict with state."""
        system = self.registry.get(msg["to_sys"])
        if not system:
            return self._fail(msg["id"], "unknown_system", f"no Eve registered for '{msg['to_sys']}'")
        client = self.registry.client_for(system)
        sid = msg.get("opencode_session_id")
        if not sid:
            return self._fail(msg["id"], "internal", "message has no session id")
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                msgs = await client.messages(sid, limit=100, order="desc")
            except EveCallError as e:
                if e.code == "session_missing":
                    return self._fail(msg["id"], "session_missing", "the thread session disappeared while waiting")
                return self._fail(msg["id"], e.code, e.detail)
            outcome = self._extract_reply(msgs, msg["id"])
            if outcome["kind"] == "reply":
                text = outcome["text"]
                latency = self._latency_ms(msg)
                self.store.update_message(
                    msg["id"], state="answered", answered_at=utcnow(),
                    latency_ms=latency, reply_text=text, **self._usage_fields(outcome),
                )
                self.hub.publish(
                    "message.reply", message_id=msg["id"], from_sys=msg["from_sys"], to_sys=msg["to_sys"],
                    latency_ms=latency, reply_preview=text[:160],
                )
                return {"state": "answered", "text": text, "latency_ms": latency}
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
            # block on the session (returns at once when idle), then re-check the messages
            try:
                await client.wait(sid, timeout=min(remaining, 10.0))
            except EveCallError:
                pass
            await asyncio.sleep(0.2)

    # -- async settle (replies that arrive after the caller stopped blocking) --------
    def _ensure_settler(self, msg: dict) -> None:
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
                client = self.registry.client_for(system)
                try:
                    msgs = await client.messages(sid, limit=100, order="desc")
                except EveCallError as e:
                    if e.code == "session_missing":
                        return
                    await asyncio.sleep(1.0)
                    continue
                outcome = self._extract_reply(msgs, mid)
                if outcome["kind"] == "reply":
                    text = outcome["text"]
                    latency = self._latency_ms(msg)
                    self.store.update_message(
                        mid, state="answered", answered_at=utcnow(), latency_ms=latency,
                        reply_text=text, async_reply=1, **self._usage_fields(outcome),
                    )
                    self.hub.publish(
                        "message.reply", message_id=mid, from_sys=msg["from_sys"], to_sys=msg["to_sys"],
                        latency_ms=latency, reply_preview=text[:160], delayed=True,
                    )
                    await self._notify_caller(msg, text)
                    return
                if outcome["kind"] == "error":
                    self.store.update_message(mid, async_reply=1)
                    self._fail(mid, "turn_failed", outcome["text"])
                    return
                try:
                    await client.wait(sid, timeout=min(max(deadline - time.monotonic(), 0.2), 10.0))
                except EveCallError:
                    pass
                await asyncio.sleep(0.3)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # pragma: no cover - last-resort CDR note
            try:
                self.store.update_message(msg["id"], error_code="settle_error", error_text=str(e)[:300])
            except Exception:
                pass

    async def _notify_caller(self, msg: dict, text: str) -> bool:
        """Push a late reply into the caller's origin session (synthetic notification)."""
        if not self.notify_async:
            return False
        caller_session = msg.get("caller_session")
        if not caller_session:
            return False
        caller = self.registry.get(msg["from_sys"])
        if not caller:
            return False
        client = self.registry.client_for(caller)
        snippet = text if len(text) <= 4000 else text[:4000] + " …"
        note = (
            f"[eve-call] Eve@{msg['to_sys']} replied to your message "
            f"\"{(msg['text'] or '')[:100]}\":\n\n{snippet}\n\n"
            f"(message {msg['id']} — the reply is recorded; continue the thread with ask_eve if needed)"
        )
        note_id = "msg_evn" + str(msg["id"])[-20:]
        try:
            await client.synthetic(
                caller_session, message_id=note_id, text=note,
                description=f"Eve@{msg['to_sys']} replied",
                metadata={"eve_call": {"kind": "reply_notify", "message_id": msg["id"]}},
                delivery="steer", resume=True,
            )
        except EveCallError as e:
            self.hub.publish("notify.failed", message_id=msg["id"], error=e.code)
            return False
        self.store.update_message(msg["id"], notified=1)
        self.hub.publish("notify.sent", message_id=msg["id"], to=msg["from_sys"])
        return True

    # -- caller-facing ask --------------------------------------------------
    def _waiting_add(self, waiter: str, target: str) -> None:
        self._waiting.setdefault(waiter, set()).add(target)

    def _waiting_remove(self, waiter: str, target: str) -> None:
        s = self._waiting.get(waiter)
        if s:
            s.discard(target)
            if not s:
                self._waiting.pop(waiter, None)

    @staticmethod
    def _pair_key(a: str, b: str) -> str:
        return "--".join(sorted((a, b)))

    def _burst_check(self, from_sys: str, to_sys: str) -> None:
        if self.burst_limit <= 0:
            return
        now = time.monotonic()
        key = self._pair_key(from_sys, to_sys)
        stamps = [t for t in self._burst.setdefault(key, []) if now - t < self.burst_window_s]
        if len(stamps) >= self.burst_limit:
            self._burst[key] = stamps
            raise EveCallError(
                "burst_limit",
                f"circuit breaker: {self.burst_limit} messages between {from_sys} and {to_sys} "
                f"within {int(self.burst_window_s)}s — pause a moment before messaging again",
            )
        stamps.append(now)
        self._burst[key] = stamps

    def _compute_depth(self, caller_session: str | None) -> int:
        if not caller_session:
            return 0
        parent = self.store.find_message_by_session(caller_session)
        if not parent:
            return 0
        return int(parent.get("depth") or 0) + 1

    async def ask(
        self, from_sys: str, to_sys: str, message: str, *,
        wait: bool = True, timeout_s: int | None = None, delivery: str = "steer",
        caller_session: str | None = None,
    ) -> dict:
        if from_sys == to_sys:
            return {"ok": False, "error": "self_message", "detail": "you cannot message yourself over eve-call"}
        if not message or not message.strip():
            return {"ok": False, "error": "bad_message", "detail": "message must not be empty"}
        if delivery not in ("steer", "queue"):
            return {"ok": False, "error": "bad_delivery", "detail": "delivery must be 'steer' or 'queue'"}
        if not self.registry.get(to_sys):
            return {
                "ok": False, "error": "unknown_system",
                "detail": f"no Eve registered for '{to_sys}' (list_eves shows the directory)",
            }
        timeout = max(1, min(int(timeout_s or self.default_timeout_s), self.max_timeout_s))

        try:
            self._burst_check(from_sys, to_sys)
        except EveCallError as e:
            return {"ok": False, "error": e.code, "detail": e.detail}

        depth = self._compute_depth(caller_session)
        if depth > self.max_depth:
            return {
                "ok": False, "error": "depth_limit",
                "detail": f"delegation depth limit ({self.max_depth}) reached — do the work here instead of delegating further.",
            }

        # guard: don't message an Eve that is currently waiting on your reply
        if from_sys in self._waiting.get(to_sys, set()):
            return {
                "ok": False, "error": "caller_waiting",
                "detail": f"Eve@{to_sys} is waiting on your reply right now — answer directly in your turn instead of messaging back.",
            }

        msg = await self.deliver(
            from_sys, to_sys, message.strip(), delivery, depth=depth, caller_session=caller_session,
        )
        if msg["state"] == "failed":
            return {
                "ok": False, "error": msg.get("error_code") or "delivery_failed",
                "detail": msg.get("error_text") or "", "message_id": msg["id"],
            }
        if not wait:
            self._ensure_settler(msg)
            return {
                "ok": True, "state": "delivered", "system": to_sys, "message_id": msg["id"],
                "detail": "delivered — the reply will be recorded and sent to you as a notification / in eve_inbox.",
            }

        self._waiting_add(from_sys, to_sys)
        try:
            out = await self.wait_reply(msg, timeout)
        finally:
            self._waiting_remove(from_sys, to_sys)

        if out["state"] == "answered":
            return {
                "ok": True, "state": "answered", "system": to_sys, "message_id": msg["id"],
                "reply": out["text"], "latency_ms": out.get("latency_ms"),
            }
        if out["state"] == "awaiting":
            self._ensure_settler(self.store.get_message(msg["id"]) or msg)
            return {
                "ok": True, "state": "awaiting", "system": to_sys, "message_id": msg["id"],
                "detail": f"No reply within {timeout}s — the message is delivered and Eve@{to_sys} may still be working. "
                          f"Don't resend; you will be notified when the reply lands (or check eve_thread later).",
            }
        return {
            "ok": False, "error": out.get("error_code") or "turn_failed",
            "detail": out.get("error_text") or "", "message_id": msg["id"],
        }

    # -- transcripts & inbox -------------------------------------------------
    def thread_transcript(self, viewer: str, other: str, limit: int = 20) -> list[dict]:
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
            })
        return out

    def inbox(self, system_id: str, limit: int = 20) -> list[dict]:
        out = []
        for m in self.store.list_inbox_messages(system_id, limit):
            out.append({
                "message_id": m["id"], "to": m["to_sys"], "your_message": m["text"],
                "reply": m.get("reply_text"), "state": m["state"],
                "answered_at": m.get("answered_at"), "latency_ms": m.get("latency_ms"),
                "notified": bool(m.get("notified")),
            })
        return out

    # -- per-line model selection -------------------------------------------
    @staticmethod
    def _parse_model_ref(canonical: str | None) -> dict | None:
        """'provider/id[#variant]' -> Model.Ref dict ({providerID, id[, variant]})."""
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

    async def list_models_for(self, system_id: str, query: str | None = None) -> dict:
        """The model catalog of one system (fetched live from its OpenCode) + its current/default.

        `query` filters by case-insensitive substrings over name / provider / ref / variants."""
        system = self.registry.get(system_id)
        if not system:
            raise EveCallError("unknown_system", f"no Eve registered for '{system_id}'")
        client = self.registry.client_for(system)
        models = await client.list_models()
        default = None
        try:
            default = await client.default_model()
        except EveCallError:
            default = None
        out = []
        for m in models:
            if m.get("enabled") is False:
                continue
            pid = m.get("providerID") or ""
            mid = m.get("id") or m.get("modelID") or ""
            if not pid or not mid:
                continue
            variants = [v.get("id") for v in (m.get("variants") or []) if isinstance(v, dict) and v.get("id")]
            out.append({
                "ref": f"{pid}/{mid}", "id": mid, "provider": pid,
                "name": m.get("name") or mid, "variants": variants,
            })
        total = len(out)
        q = (query or "").strip().lower()
        if q:
            parts = q.split()
            out = [
                m for m in out
                if all(p in f"{m['name']} {m['provider']} {m['ref']} {' '.join(m['variants'])}".lower() for p in parts)
            ]
        default_ref = None
        if isinstance(default, dict) and default.get("providerID") and (default.get("id") or default.get("modelID")):
            default_ref = f"{default['providerID']}/{default.get('id') or default.get('modelID')}"
        return {"ok": True, "system": system_id, "current": system.get("model"),
                "default": default_ref, "query": query or None, "total": total, "models": out}

    async def _resolve_model(self, client, system_id: str, model: str | None, variant: str | None):
        """Resolve user input ('provider/id', bare unique id, '#variant', 'default') against the catalog."""
        name = (model or "").strip()
        if name.lower() in ("", "default", "auto"):
            return None, None
        base = name
        if "#" in base:
            base, _, vpart = base.partition("#")
            variant = variant or vpart
        catalog = await client.list_models()
        cands = []
        for m in catalog:
            if m.get("enabled") is False:
                continue
            mid = m.get("id") or m.get("modelID") or ""
            prov = m.get("providerID") or ""
            if "/" in base:
                p, i = base.split("/", 1)
                ok = prov == p and (mid == i or m.get("modelID") == i)
            else:
                ok = mid == base or m.get("modelID") == base
            if ok:
                cands.append(m)
        if not cands:
            raise EveCallError("unknown_model", f"'{name}' is not in {system_id}'s model catalog — call list_models first")
        if len(cands) > 1:
            refs = ", ".join(sorted({f"{c.get('providerID')}/{c.get('id') or c.get('modelID')}" for c in cands}))
            raise EveCallError("ambiguous_model", f"'{name}' matches several models ({refs}) — use provider/id")
        m = cands[0]
        mid = m.get("id") or m.get("modelID")
        prov = m.get("providerID")
        v_ids = [v.get("id") for v in (m.get("variants") or []) if isinstance(v, dict) and v.get("id")]
        if variant and variant not in v_ids:
            raise EveCallError("bad_variant", f"'{variant}' is not a variant of {prov}/{mid} (variants: {', '.join(v_ids) or 'none'})")
        ref: dict = {"providerID": prov, "id": mid}
        if variant:
            ref["variant"] = variant
        canonical = f"{prov}/{mid}" + (f"#{variant}" if variant else "")
        return ref, canonical

    async def set_line_model(self, system_id: str, model: str | None, variant: str | None = None) -> dict:
        """Set (or clear, with 'default') the model a line's Eve uses for Mother Sphere replies."""
        system = self.registry.get(system_id)
        if not system:
            return {"ok": False, "error": "unknown_system", "detail": f"no Eve registered for '{system_id}'"}
        client = self.registry.client_for(system)
        try:
            ref, canonical = await self._resolve_model(client, system_id, model, variant)
        except EveCallError as e:
            return error_payload(e)

        warnings: list[str] = []
        if ref is None:
            # reset to the instance default: apply that default to existing sessions and clear our setting
            canonical = None
            try:
                default = await client.default_model()
            except EveCallError as e:
                default = None
                warnings.append(f"could not read default model: {e.code}")
            if isinstance(default, dict) and default.get("providerID") and default.get("id"):
                ref = {"providerID": default["providerID"], "id": default["id"]}

        switched = 0
        if ref is not None:
            for th in self.store.list_threads_for_system(system_id):
                col = "session_a" if th["system_a"] == system_id else "session_b"
                sid = th.get(col)
                if not sid:
                    continue
                try:
                    await client.switch_model(sid, ref)
                    switched += 1
                except EveCallError as e:
                    if e.code == "session_missing":
                        self.store.set_thread_session(th["id"], col, None)
                        warnings.append("a thread session was missing — cleared so it gets recreated")
                    else:
                        warnings.append(f"switch on a thread session failed: {e.code}")

        self.store.update_system(system_id, model=canonical)
        self.hub.publish("line.model", system=system_id, model=canonical, switched=switched)
        return {"ok": True, "system": system_id, "model": canonical,
                "switched_sessions": switched, "warnings": warnings}
