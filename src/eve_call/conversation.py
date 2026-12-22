"""The switchboard's call logic: threads, delivery, correlation (reply matching), waiting."""
from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timezone

from .errors import EveCallError
from .hub import Hub, utcnow
from .registry import Registry
from .store import Store


def _new_msg_id() -> str:
    return "evcmsg_" + uuid.uuid4().hex[:16]


def _new_thread_id() -> str:
    return "evcth_" + uuid.uuid4().hex[:12]


class Conversation:
    def __init__(
        self, store: Store, hub: Hub, registry: Registry, *,
        default_timeout_s: int = 600, max_timeout_s: int = 3600,
    ):
        self.store = store
        self.hub = hub
        self.registry = registry
        self.default_timeout_s = default_timeout_s
        self.max_timeout_s = max_timeout_s
        # waiter_system -> {target_system, ...}: used to refuse calls back into a waiting Eve
        self._waiting: dict[str, set[str]] = {}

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
        )
        sid = data.get("id")
        if not sid:
            raise EveCallError("peer_http", f"Eve@{system_id} returned no session id")
        self.store.set_thread_session(thread["id"], col, sid)
        self.hub.publish("thread.session_created", thread_id=thread["id"], system=system_id, session_id=sid)
        return sid

    # -- delivery ----------------------------------------------------------
    async def deliver(self, from_sys: str, to_sys: str, text: str, delivery: str = "steer") -> dict:
        """Deliver a message into the target's thread session. Returns the message record (CDR)."""
        thread = self.ensure_thread(from_sys, to_sys)
        target = self.registry.get(to_sys)
        if not target:
            raise EveCallError("unknown_system", f"no Eve registered for '{to_sys}'")
        msg_id = _new_msg_id()
        now = utcnow()
        self.store.insert_message({
            "id": msg_id, "thread_id": thread["id"], "from_sys": from_sys, "to_sys": to_sys,
            "text": text, "delivery": delivery, "state": "created", "created_at": now,
        })
        self.hub.publish(
            "message.sent", message_id=msg_id, thread_id=thread["id"],
            from_sys=from_sys, to_sys=to_sys, preview=text[:120],
        )

        client = self.registry.client_for(target)
        formatted = f"[Eve@{from_sys} → you]\n{text}"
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
            elif t == "idle":
                outcome = m.get("outcome")
                if outcome not in (None, "ok", "success", "idle"):
                    error = f"turn ended with outcome '{outcome}'"
        if texts:
            return {"kind": "reply", "text": "\n\n".join(texts)}
        if error:
            return {"kind": "error", "text": error}
        return {"kind": "none"}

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
                answered_at = utcnow()
                try:
                    delivered = datetime.fromisoformat(msg["delivered_at"])
                except Exception:
                    delivered = datetime.now(timezone.utc)
                latency = int((datetime.now(timezone.utc) - delivered).total_seconds() * 1000)
                self.store.update_message(
                    msg["id"], state="answered", answered_at=answered_at,
                    latency_ms=latency, reply_text=text,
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

    # -- caller-facing ask --------------------------------------------------
    def _waiting_add(self, waiter: str, target: str) -> None:
        self._waiting.setdefault(waiter, set()).add(target)

    def _waiting_remove(self, waiter: str, target: str) -> None:
        s = self._waiting.get(waiter)
        if s:
            s.discard(target)
            if not s:
                self._waiting.pop(waiter, None)

    async def ask(
        self, from_sys: str, to_sys: str, message: str, *,
        wait: bool = True, timeout_s: int | None = None, delivery: str = "steer",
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

        # guard: don't message an Eve that is currently waiting on your reply
        if from_sys in self._waiting.get(to_sys, set()):
            return {
                "ok": False, "error": "caller_waiting",
                "detail": f"Eve@{to_sys} is waiting on your reply right now — answer directly in your turn instead of messaging back.",
            }

        msg = await self.deliver(from_sys, to_sys, message.strip(), delivery)
        if msg["state"] == "failed":
            return {
                "ok": False, "error": msg.get("error_code") or "delivery_failed",
                "detail": msg.get("error_text") or "", "message_id": msg["id"],
            }
        if not wait:
            return {"ok": True, "state": "delivered", "system": to_sys, "message_id": msg["id"]}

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
            return {
                "ok": True, "state": "awaiting", "system": to_sys, "message_id": msg["id"],
                "detail": f"No reply within {timeout}s — the message is delivered and Eve@{to_sys} may still be working. "
                          f"Don't resend; check eve_thread later.",
            }
        return {
            "ok": False, "error": out.get("error_code") or "turn_failed",
            "detail": out.get("error_text") or "", "message_id": msg["id"],
        }

    # -- transcripts ---------------------------------------------------------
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
            })
        return out
