"""In-process event bus + ring buffer (feeds SSE dashboard in M3)."""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from datetime import datetime, timezone


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Hub:
    def __init__(self, maxlen: int = 200, sink: Callable[[dict], None] | None = None):
        self._events: deque = deque(maxlen=maxlen)
        self._subs: set[asyncio.Queue] = set()
        self._sink = sink

    def recent(self, n: int = 100) -> list[dict]:
        return list(self._events)[-n:]

    def publish(self, type_: str, **data) -> dict:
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
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)
