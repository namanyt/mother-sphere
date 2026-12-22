"""SQLite storage: registry (systems), threads, messages (CDR), files."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

SCHEMA = """
CREATE TABLE IF NOT EXISTS systems (
  id TEXT PRIMARY KEY,
  label TEXT,
  introduction TEXT NOT NULL DEFAULT '',
  tags TEXT NOT NULL DEFAULT '[]',
  opencode_url TEXT NOT NULL,
  opencode_password TEXT NOT NULL,
  harness TEXT NOT NULL DEFAULT 'opencode',
  online INTEGER NOT NULL DEFAULT 0,
  latency_ms INTEGER,
  last_seen_at TEXT,
  oc_version TEXT,
  status TEXT NOT NULL DEFAULT '',
  model TEXT,
  plan_json TEXT,
  plan_at TEXT,
  registered_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS threads (
  id TEXT PRIMARY KEY,
  system_a TEXT NOT NULL,
  system_b TEXT NOT NULL,
  topic TEXT NOT NULL DEFAULT '',
  session_a TEXT,
  session_b TEXT,
  created_at TEXT NOT NULL,
  last_used_at TEXT,
  UNIQUE(system_a, system_b, topic)
);
CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY,
  thread_id TEXT NOT NULL,
  from_sys TEXT NOT NULL,
  to_sys TEXT NOT NULL,
  text TEXT NOT NULL,
  delivery TEXT,
  state TEXT NOT NULL,
  opencode_session_id TEXT,
  depth INTEGER NOT NULL DEFAULT 0,
  caller_session TEXT,
  async_reply INTEGER NOT NULL DEFAULT 0,
  notified INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  delivered_at TEXT,
  answered_at TEXT,
  latency_ms INTEGER,
  delivery_ms INTEGER,
  input_tokens INTEGER,
  output_tokens INTEGER,
  reasoning_tokens INTEGER,
  cache_read_tokens INTEGER,
  cache_write_tokens INTEGER,
  cost_usd REAL,
  model TEXT,
  reply_text TEXT,
  error_code TEXT,
  error_text TEXT,
  files_json TEXT NOT NULL DEFAULT '[]',
  reply_files_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(thread_id, created_at);
CREATE TABLE IF NOT EXISTS files (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  mime TEXT NOT NULL DEFAULT 'application/octet-stream',
  size INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  data BLOB NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  type TEXT NOT NULL,
  data TEXT NOT NULL
);
"""

_SYSTEM_FIELDS = {
    "label", "introduction", "tags", "opencode_url", "opencode_password", "harness",
    "online", "latency_ms", "last_seen_at", "oc_version", "status", "model",
    "plan_json", "plan_at", "registered_at", "updated_at",
}
_MESSAGE_FIELDS = {
    "state", "opencode_session_id", "delivered_at", "answered_at",
    "latency_ms", "delivery_ms", "reply_text", "error_code", "error_text",
    "depth", "caller_session", "async_reply", "notified",
    "input_tokens", "output_tokens", "reasoning_tokens", "cache_read_tokens",
    "cache_write_tokens", "cost_usd", "model", "files_json", "reply_files_json",
}


class Store:
    """SQLite store in WAL mode: registry (systems), threads, messages (CDR rows), events and stats.

    One connection guarded by a re-entrant lock; schema changes are additive (init_schema).
    """
    def __init__(self, db_path: str):
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._event_n = 0
        self.init_schema()

    def init_schema(self) -> None:
        """Create tables/indexes when missing and add columns introduced by newer builds."""
        with self._lock:
            self._conn.executescript(SCHEMA)
            # lightweight migrations for DBs created by older builds
            self._ensure_column("systems", "status", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column("messages", "depth", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column("messages", "caller_session", "TEXT")
            self._ensure_column("messages", "async_reply", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column("messages", "notified", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column("messages", "delivery_ms", "INTEGER")
            for col, decl in (
                ("input_tokens", "INTEGER"), ("output_tokens", "INTEGER"), ("reasoning_tokens", "INTEGER"),
                ("cache_read_tokens", "INTEGER"), ("cache_write_tokens", "INTEGER"),
                ("cost_usd", "REAL"), ("model", "TEXT"),
            ):
                self._ensure_column("messages", col, decl)
            self._ensure_column("systems", "plan_json", "TEXT")
            self._ensure_column("systems", "plan_at", "TEXT")
            self._ensure_column("systems", "model", "TEXT")
            self._ensure_column("systems", "harness", "TEXT NOT NULL DEFAULT 'opencode'")
            self._ensure_column("messages", "files_json", "TEXT NOT NULL DEFAULT '[]'")
            self._ensure_column("messages", "reply_files_json", "TEXT NOT NULL DEFAULT '[]'")
            self._conn.commit()

    def _ensure_column(self, table: str, col: str, decl: str) -> None:
        """Add a column when an older database lacks it (lightweight in-place migration)."""
        cols = [r[1] for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()]
        if col not in cols:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")

    def close(self) -> None:
        """Close the SQLite connection (errors are ignored on shutdown)."""
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    # -- systems -----------------------------------------------------------
    @staticmethod
    def _system_row(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        d["tags"] = json.loads(d.get("tags") or "[]")
        d["online"] = bool(d.get("online"))
        if d.get("status") is None:
            d["status"] = ""
        if not d.get("harness"):
            d["harness"] = "opencode"
        try:
            d["plan"] = json.loads(d["plan_json"]) if d.get("plan_json") else None
        except Exception:
            d["plan"] = None
        d.pop("plan_json", None)
        return d

    def get_system(self, sid: str) -> dict | None:
        """One registry row decoded (tags list, online bool, plan dict) or None."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM systems WHERE id=?", (sid,)).fetchone()
        return self._system_row(row)

    def list_systems(self) -> list[dict]:
        """All registered lines ordered by id, in the decoded system shape."""
        with self._lock:
            rows = self._conn.execute("SELECT * FROM systems ORDER BY id").fetchall()
        return [self._system_row(r) for r in rows]  # type: ignore[misc]

    def count_systems(self) -> int:
        """Number of registered lines."""
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM systems").fetchone()[0])

    def insert_system(self, d: dict) -> None:
        """Insert a new line row (caller supplies registered_at / updated_at)."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO systems (id,label,introduction,tags,opencode_url,opencode_password,harness,"
                "online,latency_ms,last_seen_at,oc_version,status,registered_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    d["id"], d.get("label") or d["id"], d.get("introduction", ""),
                    json.dumps(d.get("tags") or []), d.get("opencode_url") or "",
                    d.get("opencode_password") or "", d.get("harness") or "opencode",
                    int(bool(d.get("online", 0))), d.get("latency_ms"), d.get("last_seen_at"),
                    d.get("oc_version"), d.get("status") or "", d["registered_at"], d["updated_at"],
                ),
            )
            self._conn.commit()

    def update_system(self, sid: str, **fields) -> None:
        """Update whitelisted systems columns; unknown fields are ignored."""
        cols = [c for c in fields if c in _SYSTEM_FIELDS]
        if not cols:
            return
        vals = []
        for c in cols:
            v = fields[c]
            if c == "tags":
                v = json.dumps(v or [])
            elif c == "online":
                v = int(bool(v))
            vals.append(v)
        with self._lock:
            self._conn.execute(
                f"UPDATE systems SET {', '.join(f'{c}=?' for c in cols)} WHERE id=?", (*vals, sid)
            )
            self._conn.commit()

    def delete_system(self, sid: str) -> None:
        """Delete a line from the registry (threads and messages are kept)."""
        with self._lock:
            self._conn.execute("DELETE FROM systems WHERE id=?", (sid,))
            self._conn.commit()

    # -- threads -----------------------------------------------------------
    @staticmethod
    def _thread_row(row: sqlite3.Row | None) -> dict | None:
        return dict(row) if row is not None else None

    def get_thread(self, a: str, b: str, topic: str = "") -> dict | None:
        """Look up the thread for an ordered pair (a < b) and topic."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM threads WHERE system_a=? AND system_b=? AND topic=?", (a, b, topic)
            ).fetchone()
        return self._thread_row(row)

    def get_thread_by_id(self, tid: str) -> dict | None:
        """Look up a thread row by id."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM threads WHERE id=?", (tid,)).fetchone()
        return self._thread_row(row)

    def create_thread(self, tid: str, a: str, b: str, topic: str, created_at: str) -> dict:
        """Insert a thread row and return it."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO threads (id,system_a,system_b,topic,created_at,last_used_at) VALUES (?,?,?,?,?,?)",
                (tid, a, b, topic, created_at, created_at),
            )
            self._conn.commit()
        return self.get_thread_by_id(tid)  # type: ignore[return-value]

    def set_thread_session(self, tid: str, col: str, value: str | None) -> None:
        """Set session_a / session_b on a thread (None clears it)."""
        if col not in ("session_a", "session_b"):
            raise ValueError("bad session column")
        with self._lock:
            self._conn.execute(f"UPDATE threads SET {col}=? WHERE id=?", (value, tid))
            self._conn.commit()

    def touch_thread(self, tid: str, ts: str) -> None:
        """Record the last usage time on a thread."""
        with self._lock:
            self._conn.execute("UPDATE threads SET last_used_at=? WHERE id=?", (ts, tid))
            self._conn.commit()

    def list_threads_for_system(self, system_id: str) -> list[dict]:
        """All threads a system participates in (on either side)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM threads WHERE system_a=? OR system_b=?", (system_id, system_id)
            ).fetchall()
        return [dict(r) for r in rows]

    # -- messages (CDR) ----------------------------------------------------
    def insert_message(self, d: dict) -> None:
        """Insert a new CDR row (state is usually 'created')."""
        files_json = d.get("files_json")
        if files_json is None:
            files_json = json.dumps(d.get("files") or [], ensure_ascii=False)
        reply_files_json = d.get("reply_files_json")
        if reply_files_json is None:
            reply_files_json = json.dumps(d.get("reply_files") or [], ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                "INSERT INTO messages (id,thread_id,from_sys,to_sys,text,delivery,state,"
                "opencode_session_id,depth,caller_session,async_reply,notified,created_at,"
                "delivered_at,answered_at,latency_ms,reply_text,error_code,error_text,"
                "files_json,reply_files_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    d["id"], d["thread_id"], d["from_sys"], d["to_sys"], d["text"],
                    d.get("delivery"), d["state"], d.get("opencode_session_id"),
                    int(d.get("depth") or 0), d.get("caller_session"),
                    int(d.get("async_reply") or 0), int(d.get("notified") or 0), d["created_at"],
                    d.get("delivered_at"), d.get("answered_at"), d.get("latency_ms"),
                    d.get("reply_text"), d.get("error_code"), d.get("error_text"),
                    files_json, reply_files_json,
                ),
            )
            self._conn.commit()

    def update_message(self, mid: str, **fields) -> None:
        """Update whitelisted messages columns; unknown fields are ignored."""
        cols = [c for c in fields if c in _MESSAGE_FIELDS]
        if not cols:
            return
        with self._lock:
            self._conn.execute(
                f"UPDATE messages SET {', '.join(f'{c}=?' for c in cols)} WHERE id=?",
                (*[fields[c] for c in cols], mid),
            )
            self._conn.commit()

    def get_message(self, mid: str) -> dict | None:
        """Full CDR row by id, or None."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
        return dict(row) if row is not None else None

    def list_thread_messages(self, thread_id: str, limit: int = 50) -> list[dict]:
        """Newest messages of a thread, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE thread_id=? ORDER BY rowid DESC LIMIT ?",
                (thread_id, int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def fail_unresolved(self, code: str, text: str) -> int:
        """Mark messages left created/delivered/awaiting by a previous process as failed."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE messages SET state='failed', error_code=?, error_text=? "
                "WHERE state IN ('created','delivered','awaiting')",
                (code, text),
            )
            self._conn.commit()
            return cur.rowcount

    def find_message_by_session(self, session_id: str) -> dict | None:
        """Most recent message delivered into the given OpenCode session (for depth tracking)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM messages WHERE opencode_session_id=? ORDER BY rowid DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_recent_messages(self, limit: int = 50) -> list[dict]:
        """Newest messages across all threads, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages ORDER BY rowid DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [dict(r) for r in rows]

    def list_inbox_messages(self, system_id: str, limit: int = 20) -> list[dict]:
        """Messages sent by system_id that settled asynchronously (async_reply=1), newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE from_sys=? AND async_reply=1 ORDER BY rowid DESC LIMIT ?",
                (system_id, int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def find_pending_message(self, system_id: str, session_id: str) -> dict | None:
        """Newest delivered/awaiting message to system_id in session_id (for reply attachments)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM messages WHERE to_sys=? AND opencode_session_id=? "
                "AND state IN ('delivered','awaiting') ORDER BY rowid DESC LIMIT 1",
                (system_id, session_id),
            ).fetchone()
        return dict(row) if row is not None else None

    # -- files (attachments) ------------------------------------------------
    def insert_file(self, name: str, mime: str, data: bytes, created_at: str) -> dict:
        """Store one file blob and return its metadata (id, name, mime, size, sha256, created_at)."""
        fid = "file_" + uuid.uuid4().hex[:16]
        digest = hashlib.sha256(data).hexdigest()
        meta = {"id": fid, "name": name, "mime": mime, "size": len(data),
                "sha256": digest, "created_at": created_at}
        with self._lock:
            self._conn.execute(
                "INSERT INTO files (id,name,mime,size,sha256,data,created_at) VALUES (?,?,?,?,?,?,?)",
                (fid, name, mime, len(data), digest, sqlite3.Binary(data), created_at),
            )
            self._conn.commit()
        return meta

    def get_file(self, fid: str, *, include_data: bool = True) -> dict | None:
        """Fetch a file row by id (blob included unless include_data=False), or None."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM files WHERE id=?", (fid,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        if not include_data:
            d.pop("data", None)
        return d

    def get_files_meta(self, ids: list[str]) -> list[dict]:
        """Metadata for a list of file ids in order, skipping ids that do not exist."""
        out = []
        for fid in ids:
            d = self.get_file(str(fid), include_data=False)
            if d is not None:
                out.append({k: d[k] for k in ("id", "name", "mime", "size", "sha256", "created_at") if k in d})
        return out

    # -- events (persisted hub log) ------------------------------------------
    def insert_event(self, ev: dict) -> None:
        """Persist one hub event; every 200 inserts the log is trimmed to roughly the newest 5000 rows.
        """
        data = {k: v for k, v in ev.items() if k not in ("type", "ts")}
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (ts,type,data) VALUES (?,?,?)",
                (ev.get("ts") or "", ev.get("type") or "", json.dumps(data, ensure_ascii=False)),
            )
            self._event_n += 1
            if self._event_n % 200 == 0:
                self._conn.execute(
                    "DELETE FROM events WHERE id <= (SELECT id FROM events ORDER BY id DESC LIMIT 1 OFFSET 5000)"
                )
            self._conn.commit()

    def list_events(self, limit: int = 200) -> list[dict]:
        """The newest `limit` persisted events, returned in chronological order (oldest first)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts,type,data FROM events ORDER BY id DESC LIMIT ?", (int(limit),)
            ).fetchall()
        out: list[dict] = []
        for r in reversed(rows):
            try:
                d = json.loads(r["data"])
            except Exception:
                d = {}
            out.append({"type": r["type"], "ts": r["ts"], **d})
        return out

    # -- usage / telecom stats ------------------------------------------------
    @staticmethod
    def _pct(sorted_vals: list[int], p: float) -> int | None:
        """Linear-interpolated percentile (k = (n-1)p) over an ascending list of ints."""
        if not sorted_vals:
            return None
        if len(sorted_vals) == 1:
            return int(sorted_vals[0])
        k = (len(sorted_vals) - 1) * p
        f = int(k)
        c = min(f + 1, len(sorted_vals) - 1)
        return int(round(sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)))

    def stats(self, tz_name: str | None = None) -> dict:
        """Aggregate telecom statistics over the whole CDR table.

        Computes state counts, ASR, latency averages/percentiles, PDD, tokens/cost totals, hourly
        buckets and per-system / per-route / per-model breakdowns (schema: docs/protocol.md §5).
        `messages_today` and the 24 `hourly` buckets use `tz_name` (IANA name) when given,
        otherwise UTC; invalid names fall back to UTC.
        """
        tz = timezone.utc
        if tz_name:
            try:
                tz = ZoneInfo(tz_name)
            except Exception:
                tz = timezone.utc
        with self._lock:
            conn = self._conn
            systems = [r["id"] for r in conn.execute("SELECT id FROM systems ORDER BY id").fetchall()]
            threads = int(conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0])
            online = int(conn.execute("SELECT COUNT(*) FROM systems WHERE online=1").fetchone()[0])
            rows = conn.execute(
                "SELECT from_sys, to_sys, state, latency_ms, delivery_ms, text, reply_text, created_at, "
                "input_tokens, output_tokens, reasoning_tokens, cache_read_tokens, cache_write_tokens, "
                "cost_usd, model FROM messages"
            ).fetchall()

        def _bucket() -> dict:
            return {"sent": 0, "received": 0, "answered_out": 0, "failed_out": 0,
                    "answered_in": 0, "failed_in": 0, "tokens_in": 0, "tokens_out": 0,
                    "cost_usd": 0.0, "_lat": 0, "_lat_n": 0}

        by_state: dict[str, int] = {}
        lats: list[int] = []
        dels: list[int] = []
        total_chars = 0
        reply_chars = 0
        by_system: dict[str, dict] = {s: _bucket() for s in systems}
        by_route: dict[str, dict] = {}
        by_model: dict[str, dict] = {}
        total_ti = total_to = total_reason = total_cr = total_cw = 0
        total_cost = 0.0
        today_count = 0
        now = datetime.now(tz).replace(minute=0, second=0, microsecond=0)
        buckets = {(now - timedelta(hours=i)).strftime("%Y-%m-%dT%H"): 0 for i in range(23, -1, -1)}
        today_prefix = now.strftime("%Y-%m-%d")

        for r in rows:
            st = r["state"] or "?"
            by_state[st] = by_state.get(st, 0) + 1
            if r["latency_ms"] is not None:
                lats.append(int(r["latency_ms"]))
            if r["delivery_ms"] is not None:
                dels.append(int(r["delivery_ms"]))
            total_chars += len(r["text"] or "")
            reply_chars += len(r["reply_text"] or "")
            ti = int(r["input_tokens"] or 0)
            to = int(r["output_tokens"] or 0)
            c = float(r["cost_usd"] or 0.0)
            total_ti += ti
            total_to += to
            total_reason += int(r["reasoning_tokens"] or 0)
            total_cr += int(r["cache_read_tokens"] or 0)
            total_cw += int(r["cache_write_tokens"] or 0)
            total_cost += c
            a, b = r["from_sys"], r["to_sys"]
            sa = by_system.setdefault(a, _bucket())
            sb = by_system.setdefault(b, _bucket())
            sa["sent"] += 1
            sb["received"] += 1
            # the answering side (to_sys) is what spends the tokens / cost
            sb["tokens_in"] += ti
            sb["tokens_out"] += to
            sb["cost_usd"] += c
            md = r["model"]
            if md:
                bm = by_model.setdefault(
                    md, {"model": md, "calls": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0}
                )
                bm["calls"] += 1
                bm["tokens_in"] += ti
                bm["tokens_out"] += to
                bm["cost_usd"] += c
            if st == "answered":
                sa["answered_out"] += 1
                sb["answered_in"] += 1
            elif st == "failed":
                sa["failed_out"] += 1
                sb["failed_in"] += 1
            if r["latency_ms"] is not None:
                sa["_lat"] += int(r["latency_ms"])
                sa["_lat_n"] += 1
            key = "--".join(sorted((a, b)))
            rt = by_route.setdefault(key, {"route": key.replace("--", " ⇄ "), "calls": 0, "answered": 0,
                                           "failed": 0, "_lat": 0, "_lat_n": 0})
            rt["calls"] += 1
            if st == "answered":
                rt["answered"] += 1
            elif st == "failed":
                rt["failed"] += 1
            if r["latency_ms"] is not None:
                rt["_lat"] += int(r["latency_ms"])
                rt["_lat_n"] += 1
            if r["created_at"]:
                try:
                    dt = datetime.fromisoformat(r["created_at"]).astimezone(tz)
                    hk = dt.strftime("%Y-%m-%dT%H")
                    if hk in buckets:
                        buckets[hk] += 1
                    if dt.strftime("%Y-%m-%d") == today_prefix:
                        today_count += 1
                except Exception:
                    pass

        lats.sort()
        dels.sort()
        total = len(rows)
        answered = by_state.get("answered", 0)
        failed = by_state.get("failed", 0)
        awaiting = by_state.get("awaiting", 0)
        pending = by_state.get("created", 0) + by_state.get("delivered", 0)
        for u in list(by_system.values()) + list(by_route.values()):
            u["avg_latency_ms"] = int(round(u["_lat"] / u["_lat_n"])) if u["_lat_n"] else None
            u.pop("_lat", None)
            u.pop("_lat_n", None)
        for u in by_system.values():
            u["cost_usd"] = round(float(u.get("cost_usd") or 0.0), 6)
        for m in by_model.values():
            m["cost_usd"] = round(float(m.get("cost_usd") or 0.0), 6)

        return {
            "messages_total": total,
            "messages_today": today_count,
            "threads": threads,
            "answered": answered,
            "failed": failed,
            "awaiting": awaiting,
            "pending": pending,
            "in_flight": pending + awaiting,
            "asr": round(answered / total, 4) if total else None,
            "avg_latency_ms": int(round(sum(lats) / len(lats))) if lats else None,
            "p50_latency_ms": self._pct(lats, 0.50),
            "p95_latency_ms": self._pct(lats, 0.95),
            "max_latency_ms": lats[-1] if lats else None,
            "avg_delivery_ms": int(round(sum(dels) / len(dels))) if dels else None,
            "total_chars": total_chars,
            "reply_chars": reply_chars,
            "total_tokens": total_ti + total_to,
            "total_input_tokens": total_ti,
            "total_output_tokens": total_to,
            "total_reasoning_tokens": total_reason,
            "total_cache_read_tokens": total_cr,
            "total_cache_write_tokens": total_cw,
            "total_cost_usd": round(total_cost, 6),
            "minutes_of_use": round(sum(lats) / 60000.0, 2) if lats else 0.0,
            "systems_registered": len(systems),
            "systems_online": online,
            "hourly": [{"hour": k, "count": v} for k, v in buckets.items()],
            "by_system": by_system,
            "by_route": by_route,
            "by_model": by_model,
        }
