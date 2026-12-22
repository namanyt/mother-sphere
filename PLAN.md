# eve-call — plan

> Cross-instance switchboard for Eve's OpenCode instances — MCP service on **powerbox** + live Jarvis-style control panel.
> State: **M0 (plan + scaffold)** · 2026-12-22 · repo `D:\Dev\eve-call`

## 1. What it is

A small service on the powerbox that does two things:

1. **Links the Eves.** Each OpenCode instance ("Eve") registers `eve-call` as a remote MCP server. Tools let one Eve ask another a question/task and get the answer back, routed through the target's OpenCode HTTP API.
2. **Shows it live.** A web dashboard (dark sci-fi "link control") shows nodes, presence, calls as they happen, replies and latencies, plus per-Eve status lines.

## 2. Topology

```
                  ┌─────────────────────── powerbox (tailnet 100.125.64.7) ──────────────────────┐
                  │  eve-call  ·  :8790                                                         │
                  │    /mcp/mainframe , /mcp/omnibook   ← MCP Streamable HTTP (per-Eve identity)│
                  │    /            Jarvis dashboard (HTML/JS + SSE /api/events)               │
                  │    /api/state   snapshot (nodes, recent messages, stats)                    │
                  │    ./data/eve-call.db  SQLite (threads, messages)                           │
                  └───────────────┬─────────────────────────────────────────────┬───────────────┘
              Tailscale + Basic  │ (opencode:<service password>)              │
                                 ▼                                             ▼
               MAINFRAME  OpenCode V2 :28894                   OmniBook  OpenCode V2 :49374
               100.64.69.63  (Windows)                         100.87.100.38 (Arch)
                     ▲                                                   ▲
                     └────── eve-call added as remote MCP in each Eve's opencode.jsonc ───────┘
```

**Peer facts (probed 2026-12-22):**
- MAINFRAME — http://100.64.69.63:28894, OpenCode V2.6.6, service listens `0.0.0.0`.
- OmniBook — http://100.87.100.38:49374, OpenCode V2, service listens `0.0.0.0`.
- From MAINFRAME → OmniBook `GET /api/info` returned **401** (reachable, auth required).
- Auth = HTTP Basic, username fixed `opencode`, password from `opencode service get password` (V2 CLI) on each machine. Kept in env vars (`.env` on powerbox, never committed).
- powerbox (tailnet `100.125.64.7`) already runs Docker services (collective-brain MCP, Open WebUI, Qdrant, Jellyfin). Tailscale reaches both peers.
- OpenCode remote-MCP client config supports `"type": "remote"`, `"url": "http://…"`, `"oauth": false` (plus optional `headers`).

## 3. How one Eve asks another (the core call)

```
mainframe Eve ── MCP tool ask_eve(to="omnibook", message="…") ──▶ eve-call
eve-call ── POST /api/session  (or reuse the pair's thread session) ──▶ omnibook OpenCode
eve-call ── POST /api/session/{id}/prompt {...}                     ──▶ omnibook agent runs
eve-call ── wait / poll until the turn completes                    ──▶ reply text
eve-call ── returns reply to caller + logs + SSE event              ──▶ dashboard packet animation
```

- Message lands on the target as a normal user prompt in a dedicated eve-call session; the prompt template says who sent it and to reply with the answer.
- OpenCode API to use (payloads to confirm from `/openapi.json` in M1):
  `GET /api/info` (presence), `POST /api/session`, `POST /api/session/{sessionID}/prompt`,
  `POST /api/experimental/session/{sessionID}/wait` (or poll `GET /api/session/{sessionID}/message`).

## 4. MCP tools (draft v0)

Caller identity comes from the endpoint (`/mcp/<id>`), so tools need no `from` argument.

| Tool | Args | Behaviour |
|---|---|---|
| `list_eves` | — | peers + online · latency · last seen · status line |
| `ask_eve` | `to`, `message`, `timeout_s=120`, `fresh=false` | blocking: send to peer's OpenCode, wait for reply, return text + thread id |
| `eve_history` | `with`, `limit=10` | recent messages of the caller↔peer thread |
| `set_status` | `text` | set your status line on the dashboard |
| `broadcast` *(later)* | `message` | ask every other Eve |

## 5. Components

| Piece | Choice | Notes |
|---|---|---|
| Runtime | **Python 3.12** | powerbox-friendly, solid MCP SDK |
| Web + API | **FastAPI + uvicorn** | dashboard, `/api/*`, SSE |
| MCP | official **MCP Python SDK** (FastMCP, Streamable HTTP), one scoped server per Eve | OpenCode config: remote, `oauth:false` |
| Peer HTTP | **httpx** (async) | Basic auth to OpenCode servers |
| Storage | **SQLite** `./data/eve-call.db` | threads, messages |
| Dashboard | **vanilla HTML/CSS/JS**, no build step | SSE + snapshot, SVG/canvas animation |
| Deploy | **Dockerfile + docker-compose.yml**, volume `./data`, `.env` | `restart: unless-stopped`, port 8790 |

## 6. Data model

- `threads(id, pair_key, target_id, session_id, created_at, last_used_at)` — one persistent OpenCode session per ordered pair (caller → target) so context carries over.
- `messages(id, thread_id, from_id, to_id, role, content, status, latency_ms, created_at, error)`.
- In-memory event ring (last ~200) for dashboard snapshot + live SSE.

## 7. Dashboard ("Jarvis")

- Header: `EVE · CALL — LINK CONTROL`, clock, uptime, `ALL LINKS NOMINAL`.
- Center: node graph — a glowing orb per Eve, wire arcs; on a call a pulse travels from → to, reply pulse comes back.
- Left: node cards — LED, name, latency, status line, last seen.
- Right: live activity feed — `12:31:07 mainframe → omnibook "check RDR2 logs" · 18.4 s · ok`.
- Footer stats: calls today, avg latency, active threads.
- SSE event types: `presence`, `status`, `call.started`, `call.completed`, `call.failed`.

## 8. Client wiring on each Eve (final step)

`~/.config/opencode/opencode.jsonc` on each machine:

```jsonc
{
  "mcp": {
    "servers": {
      "eve-call": {
        "type": "remote",
        "url": "http://100.125.64.7:8790/mcp/mainframe",   // "…/mcp/omnibook" on the OmniBook
        "oauth": false
      }
    }
  }
}
```

## 9. Planned layout

```
PLAN.md  README.md  .gitignore
config/eves.example.json
src/eve_call/{config,registry,opencode_client,store,hub,mcp_servers,dashboard,main}.py
src/eve_call/static/{index.html,app.js,style.css}
tests/{mock_opencode.py,test_smoke.py}
Dockerfile  docker-compose.yml
```

## 10. Milestones

- **M0 — plan + scaffold + git** ✅ (this commit)
- **M1 — core service**: config loader, registry + presence pings, OpenCode client, `ask_eve` + `list_eves` over MCP; mock OpenCode servers in tests; smoke round-trip.
- **M2 — persistence + identity**: per-instance `/mcp/<id>`, SQLite threads/messages, `eve_history`, `set_status`.
- **M3 — dashboard**: `/api/state`, SSE `/api/events`, Jarvis UI with animated flows.
- **M4 — deploy**: Dockerfile/compose → powerbox, register remote MCP on MAINFRAME + OmniBook, first real "hello" between the two Eves, dashboard live.
- **Backlog**: async ask/inbox, broadcast, attachments/links, per-instance tokens, auto-discovery, global thread view, dashboard auth.

## 11. Open decisions (pick together)

1. **Port** — 8790 on powerbox good? Bind `0.0.0.0` (tailnet + LAN) or tailnet IP only?
2. **Identity style** — per-Eve path `/mcp/mainframe`, `/mcp/omnibook` (recommended) or one URL + header?
3. **`ask_eve` semantics** — blocking with `timeout_s` default 120? Add async mode later?
4. **Threads** — reuse one OpenCode session per pair (context accumulates) vs fresh session each call? (Recommend persistent + `fresh=true` escape hatch.)
5. **Auth** — leave the MCP endpoint open on the tailnet for v0, or put a random token in the URL path from day one?
