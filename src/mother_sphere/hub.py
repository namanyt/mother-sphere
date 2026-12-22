"""In-process event bus + ring buffer (feeds SSE dashboard in M3)."""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from datetime import datetime, timezone


def utcnow() -> str:
    """Current UTC time as an ISO-8601 string to the second."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Hub:
    """In-process event bus: a bounded ring buffer, the persistence sink and SSE subscriber queues.
    """
    def __init__(self, maxlen: int = 200, sink: Callable[[dict], None] | None = None):
        self._events: deque = deque(maxlen=maxlen)
        self._subs: set[asyncio.Queue] = set()
        self._sink = sink

    def recent(self, n: int = 100) -> list[dict]:
        """Return the last n events from the in-memory ring buffer, oldest first."""
        return list(self._events)[-n:]

    def publish(self, type_: str, **data) -> dict:
        """Create an event ({type, ts, **data}), append it to the ring, persist it through the sink
        and fan it out to every subscriber queue (full queues drop the event).
        """
        ev = {"type": type_, "ts": utcnow(), **data}
        self._events.append(ev)
        if self._sink is not None:
            try:
                self._sink(ev)  # persisted event log (usage / audit trail)
            except Exception:
                pass
        for q in list(self._subs):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                pass
        return ev

    def subscribe(self) -> asyncio.Queue:
        """Register a subscriber queue (max 500 events) and return it."""
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        """Remove a subscriber queue."""
        self._subs.discard(q)
