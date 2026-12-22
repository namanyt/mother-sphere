"""SQLite storage: registry (systems), threads, messages (CDR)."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS systems (
  id TEXT PRIMARY KEY,
  label TEXT,
  introduction TEXT NOT NULL DEFAULT '',
  tags TEXT NOT NULL DEFAULT '[]',
  opencode_url TEXT NOT NULL,
  opencode_password TEXT NOT NULL,
  online INTEGER NOT NULL DEFAULT 0,
  latency_ms INTEGER,
  last_seen_at TEXT,
  oc_version TEXT,
  status TEXT NOT NULL DEFAULT '',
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
  reply_text TEXT,
  error_code TEXT,
  error_text TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(thread_id, created_at);
"""

_SYSTEM_FIELDS = {
    "label", "introduction", "tags", "opencode_url", "opencode_password",
    "online", "latency_ms", "last_seen_at", "oc_version", "status",
    "registered_at", "updated_at",
}
_MESSAGE_FIELDS = {
    "state", "opencode_session_id", "delivered_at", "answered_at",
    "latency_ms", "reply_text", "error_code", "error_text",
    "depth", "caller_session", "async_reply", "notified",
}


class Store:
    def __init__(self, db_path: str):
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self.init_schema()

    def init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA)
            # lightweight migrations for DBs created by older builds
            self._ensure_column("systems", "status", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column("messages", "depth", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column("messages", "caller_session", "TEXT")
            self._ensure_column("messages", "async_reply", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column("messages", "notified", "INTEGER NOT NULL DEFAULT 0")
            self._conn.commit()

    def _ensure_column(self, table: str, col: str, decl: str) -> None:
        cols = [r[1] for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()]
        if col not in cols:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")

    def close(self) -> None:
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
        return d

    def get_system(self, sid: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM systems WHERE id=?", (sid,)).fetchone()
        return self._system_row(row)

    def list_systems(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM systems ORDER BY id").fetchall()
        return [self._system_row(r) for r in rows]  # type: ignore[misc]

    def count_systems(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM systems").fetchone()[0])

    def insert_system(self, d: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO systems (id,label,introduction,tags,opencode_url,opencode_password,"
                "online,latency_ms,last_seen_at,oc_version,status,registered_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    d["id"], d.get("label") or d["id"], d.get("introduction", ""),
                    json.dumps(d.get("tags") or []), d["opencode_url"], d["opencode_password"],
                    int(bool(d.get("online", 0))), d.get("latency_ms"), d.get("last_seen_at"),
                    d.get("oc_version"), d.get("status") or "", d["registered_at"], d["updated_at"],
                ),
            )
            self._conn.commit()

    def update_system(self, sid: str, **fields) -> None:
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
        with self._lock:
            self._conn.execute("DELETE FROM systems WHERE id=?", (sid,))
            self._conn.commit()

    # -- threads -----------------------------------------------------------
    @staticmethod
    def _thread_row(row: sqlite3.Row | None) -> dict | None:
        return dict(row) if row is not None else None

    def get_thread(self, a: str, b: str, topic: str = "") -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM threads WHERE system_a=? AND system_b=? AND topic=?", (a, b, topic)
            ).fetchone()
        return self._thread_row(row)

    def get_thread_by_id(self, tid: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM threads WHERE id=?", (tid,)).fetchone()
        return self._thread_row(row)

    def create_thread(self, tid: str, a: str, b: str, topic: str, created_at: str) -> dict:
        with self._lock:
            self._conn.execute(
                "INSERT INTO threads (id,system_a,system_b,topic,created_at,last_used_at) VALUES (?,?,?,?,?,?)",
                (tid, a, b, topic, created_at, created_at),
            )
            self._conn.commit()
        return self.get_thread_by_id(tid)  # type: ignore[return-value]

    def set_thread_session(self, tid: str, col: str, value: str | None) -> None:
        if col not in ("session_a", "session_b"):
            raise ValueError("bad session column")
        with self._lock:
            self._conn.execute(f"UPDATE threads SET {col}=? WHERE id=?", (value, tid))
            self._conn.commit()

    def touch_thread(self, tid: str, ts: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE threads SET last_used_at=? WHERE id=?", (ts, tid))
            self._conn.commit()

    # -- messages (CDR) ----------------------------------------------------
    def insert_message(self, d: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO messages (id,thread_id,from_sys,to_sys,text,delivery,state,"
                "opencode_session_id,depth,caller_session,async_reply,notified,created_at,"
                "delivered_at,answered_at,latency_ms,reply_text,error_code,error_text) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    d["id"], d["thread_id"], d["from_sys"], d["to_sys"], d["text"],
                    d.get("delivery"), d["state"], d.get("opencode_session_id"),
                    int(d.get("depth") or 0), d.get("caller_session"),
                    int(d.get("async_reply") or 0), int(d.get("notified") or 0), d["created_at"],
                    d.get("delivered_at"), d.get("answered_at"), d.get("latency_ms"),
                    d.get("reply_text"), d.get("error_code"), d.get("error_text"),
                ),
            )
            self._conn.commit()

    def update_message(self, mid: str, **fields) -> None:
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
        with self._lock:
            row = self._conn.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
        return dict(row) if row is not None else None

    def list_thread_messages(self, thread_id: str, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE thread_id=? ORDER BY rowid DESC LIMIT ?",
                (thread_id, int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def find_message_by_session(self, session_id: str) -> dict | None:
        """Most recent message delivered into the given OpenCode session (for depth tracking)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM messages WHERE opencode_session_id=? ORDER BY rowid DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_recent_messages(self, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages ORDER BY rowid DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [dict(r) for r in rows]

    def list_inbox_messages(self, system_id: str, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE from_sys=? AND async_reply=1 ORDER BY rowid DESC LIMIT ?",
                (system_id, int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def stats(self) -> dict:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                  (SELECT COUNT(*) FROM threads) AS threads,
                  (SELECT COUNT(*) FROM messages WHERE substr(created_at,1,10)=date('now')) AS messages_today,
                  (SELECT COUNT(*) FROM messages) AS messages_total,
                  (SELECT COUNT(*) FROM messages WHERE state='answered') AS answered,
                  (SELECT COUNT(*) FROM messages WHERE state IN ('created','delivered','awaiting')) AS pending,
                  (SELECT COUNT(*) FROM messages WHERE state='failed') AS failed,
                  (SELECT AVG(latency_ms) FROM messages WHERE latency_ms IS NOT NULL) AS avg_latency_ms
                """
            ).fetchone()
        d = dict(row)
        if d.get("avg_latency_ms") is not None:
            d["avg_latency_ms"] = int(round(d["avg_latency_ms"]))
        return d
