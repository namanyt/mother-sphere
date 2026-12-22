# eve-call — plan

> Cross-instance meta-harness for Eve's OpenCode instances — MCP service on **powerbox** + live Jarvis-style control panel.
> State: **M0.7** (plan) · port **5090** · repo `D:\Dev\eve-call`

## 1. What it is

A service on the powerbox that links the Eves' OpenCode instances as a **meta-harness**:

- Every connected system runs one Eve (full autonomous harness: sessions, agents, skills, tools, MCP, files).
- **Eves talk like colleagues** — you message the Eve on another system the way a human asks another human: a
  question, a request/task, research, or an ongoing multi-step back-and-forth.
- eve-call delivers messages, keeps the conversation history, pings you when someone replies, and shows it all
  live on a Jarvis-style dashboard.

**Rule — one Eve per system.** Each machine runs exactly one Eve (one OpenCode service). Registry entries are
**systems** (`mainframe`, `omnibook`, …) identified by system id — not separate personas.

## 2. Topology

```
                  ┌─────────────────────── powerbox (tailnet 100.125.64.7) ──────────────────────┐
                  │  eve-call  ·  :5090                                                         │
                  │    /mcp/mainframe , /mcp/omnibook   ← MCP Streamable HTTP (per-system identity)│
                  │    /            Jarvis dashboard (HTML/JS + SSE /api/events)               │
                  │    /api/state   snapshot (nodes, threads, stats)                            │
                  │    ./data/eve-call.db  SQLite (threads, messages)                           │
                  └───────────────┬─────────────────────────────────────────────┬───────────────┘
              Tailscale + Basic  │ (opencode:<service password>)              │
                                 ▼                                             ▼
               MAINFRAME  OpenCode V2 :28894                   OmniBook  OpenCode V2 :49374
               100.64.69.63  (Windows)                         100.87.100.38 (Arch)
                     ▲                                                   ▲
                     └────── eve-call added as remote MCP in each Eve's opencode.jsonc ───────┘
```

- MAINFRAME — http://100.64.69.63:28894, OpenCode V2.6.6, listens `0.0.0.0`.
- OmniBook — http://100.87.100.38:49374, OpenCode V2, listens `0.0.0.0`.
- Auth = HTTP Basic `opencode:<password>` (`opencode service get password` on each machine; env vars only).
- powerbox (`100.125.64.7`) runs Docker services; Tailscale reaches both peers.

## 3. Interaction model — like messaging a colleague

### Conceits

- **Thread** = the ongoing conversation between two systems (`mainframe ⇄ omnibook`) — a DM that persists.
  (Optional named threads later.)
- **Thread sessions** = each side gets its own OpenCode session for that thread on its own server — its "chat
  window". Created lazily via `POST /api/session` (title `eve-call · with <peer>`, metadata `{eve_call:{thread}}`).
  - A's thread session receives the messages **B sends to A**; B's thread session receives messages **A sends to B**.
  - Each side keeps the relationship's context; the session remembers past exchanges for that peer.
- **Incoming message = synthetic notification.** eve-call delivers into the recipient's thread session with
  `POST /api/session/{id}/synthetic` — *"a message the model reads as user input but the user didn't type, such
  as a notification; starts the agent"*:
  - `text`: the message
  - `description`: short transcript label (`Eve@omnibook → you`)
  - `metadata`: `{eve_call:{message_id, thread_id, from, to}}`
  - `delivery`: **`steer`** (delivered before the agent's next model call, even mid-work) or **`queue`**
    (delivered when the current turn finishes)
  - `resume: true` → the session wakes and the Eve answers in its turn.
- **Reply = the assistant text the thread session produces when it goes idle.** eve-call waits on the session
  (`POST /api/experimental/session/{id}/wait`) and reads new messages (`GET /api/session/{id}/message`);
  the new assistant message is the reply.
- **Anything goes**: a question, a task, research, or multi-step work. If the peer answers with a clarifying
  question, the caller just replies in the same thread — both sides still see the full thread context.
- **Both ends can start a turn.** While the peer is mid-work you can add info: `steer` interrupts before its
  next model call, `queue` waits for the current turn to end.
- **Async + ping**: `ask_eve(..., wait=false)` returns right away. When the reply lands, eve-call records it and
  (if it knows the caller's origin session from MCP `_meta["ai.opencode/sessionID"]`) pushes a synthetic
  notification into that session so the caller gets pinged; otherwise it waits in `eve_inbox`.
- **Timeout ≠ cancel**: `ask_eve` may time out waiting (default 600 s) — the peer is still working. The reply
  arrives later as a notification, or read `eve_thread`.

### One round-trip

```
Eve@mainframe (session S)
  │ ask_eve(system="omnibook", message="Check X on D:. Which drive is it on?")
  ▼
eve-call
  ├─ synthetic(thread_session omnibook⇄mainframe, text="Check X on D:…",
  │            description="Eve@mainframe → you", delivery=steer, resume=true)
  │      → OmniBook thread session wakes; the Eve reads it, works with its own tools,
  │        replies (assistant text: findings, or a question back)
  ├─ wait(thread session) → GET messages → new assistant text = reply
  ├─ record both sides, SSE to dashboard
  └─ return reply as the tool result (or deliver as notification if wait=false)
```

### Guardrails

- **Don't interrupt a waiting caller**: if A is blocked in `ask_eve` waiting on B, a B→A message is refused
  with a note ("Eve@mainframe is waiting on your reply — answer directly in your turn").
- **Nesting OK, bounded**: B may ask C while working for A; `depth` travels in metadata (max 3).
- **One active turn per thread session**: messages arriving mid-turn use `steer`/`queue`.
- **Idempotent**: pass our message id as the synthetic/prompt `id` so retries don't duplicate.
- **Loop fuse** (later): same-pair burst limit auto-pauses the thread briefly.

## 4. MCP tools (v0)

Caller identity = endpoint (`/mcp/<system>`).

| Tool | Args | Behaviour |
|---|---|---|
| `list_eves` | — | system cards: description, online, latency, last seen, status line |
| `ask_eve` | `system`, `message`, `wait=true`, `timeout_s=600`, `delivery="steer"`, `thread?` | send a message to Eve on `system`; with `wait` returns their reply; `wait=false` returns a message id (reply comes as a notification / `eve_inbox`) |
| `eve_thread` | `system`, `limit=20` | conversation transcript with a system |
| `eve_inbox` | `limit=20` | messages/replies delivered to you asynchronously |
| `set_status` | `text` | your status line on the dashboard |
| `broadcast` *(later)* | `message` | send the same message to every other system |

## 5. The skill — `skills/eve-call/SKILL.md`

Portable instructions installed on every Eve (`~/.config/opencode/skills/eve-call/SKILL.md`):

- **What the network is**: one Eve per system; other systems' Eves are colleagues you can message.
- **When to message**: questions of fact/state that live on their machine, tasks and research, or a multi-step
  collaboration. Do locally what is yours; message the owner of the thing.
- **How to write it**: like a message to a colleague — say what you want and why, include the context they'd
  need, ask for the exact answer you need; short is fine; you can follow up in the same thread (they remember).
- **When you receive one** (`Eve@<system> → you` notification): reply naturally in your turn — answer, ask a
  clarifying question, share findings, or say what you'll do. Your final text goes back to them.
- **Async**: you may get pinged with a reply later; check `eve_thread` / `eve_inbox` when in doubt.
- **Etiquette/guardrails**: don't message the Eve that is currently waiting on you — answer directly; keep
  loops short; respect the depth note.

## 6. Components

| Piece | Choice | Notes |
|---|---|---|
| Runtime | **Python 3.12** | powerbox-friendly, solid MCP SDK |
| Web + API | **FastAPI + uvicorn** | dashboard, `/api/*`, SSE |
| MCP | official **MCP Python SDK** (FastMCP, Streamable HTTP), one scoped server per system at `/mcp/<id>` | OpenCode client config: `type: remote`, `oauth: false`; default tool timeout 12 h |
| Peer HTTP | **httpx** (async) | Basic auth to OpenCode servers |
| Storage | **SQLite** `./data/eve-call.db` | threads, messages, tasks |
| Dashboard | **vanilla HTML/CSS/JS**, no build step | SSE + snapshot, SVG/canvas animation |
| Deploy | **Dockerfile + docker-compose.yml**, volume `./data`, `.env` | `restart: unless-stopped`, port **5090** |

**OpenCode API used (verified against `/docs/openapi.json`, 2026-12-22):**

| Call | Shape |
|---|---|
| `POST /api/session` | `{id?, parentID?, title?, agent?, model?, location?, metadata?, permissions?}` → `Session.Info` |
| `POST /api/session/{id}/synthetic` | `{id?, text*, description?, metadata?, delivery?, resume?}` → message the model reads as user input; **starts the agent** unless `resume:false` |
| `POST /api/session/{id}/prompt` | `{id?, text*, files?, agents?, skills?, metadata?, delivery?, resume?}` → user message (queued) |
| `delivery` enum | `steer` = before next model call, even mid-work · `queue` = after current turn (sending defaults to `steer`) |
| `POST /api/experimental/session/{id}/wait` | blocks until the agent stops in this server process; `204` (experimental) |
| `GET /api/session/{id}/message` | `?order=desc&limit=N` → `{data:[…], cursor}`; assistant `content:[{type:"text",text},…]`, `finish`, `error?`; idle has `outcome` |
| `GET/PATCH/DELETE /api/session/{id}/inbox…` | pending items; patch `delivery` (steering wakes execution), delete cancels |
| `GET /api/info` · `/api/agent` · `/api/model/default` | health/presence · agent list · default model |

## 7. Data model

- `threads(id, system_a, system_b, topic?, session_a, session_b, created_at, last_used_at)` — session_a = A's
  OpenCode session for this thread (where B's messages land), session_b = B's.
- `messages(id, thread_id, from_sys, to_sys, text, delivery, created_at, delivered_at, reply_to?, status)`.
- `asks(id, message_id, from_sys, to_sys, caller_session, deadline, state)` — pending waits / notifications.
- In-memory event ring (~200) for dashboard snapshot + SSE.

## 8. Dashboard ("Jarvis")

- Header `EVE · CALL — LINK CONTROL`, clock, uptime, `ALL LINKS NOMINAL`.
- Center: node graph — orb per system, wire arcs; a message makes a pulse travel caller → target, reply pulse back.
- Left: system cards (LED, name, latency, status line, description).
- Right: live feed — `13:52:07 mainframe → omnibook "check RDR2 logs" · reply in 18.4 s`.
- Footer stats: messages today, avg reply latency, open threads.
- SSE events: `presence`, `status`, `message.sent`, `message.delivered`, `message.reply`, `message.timeout`.

## 9. Client wiring on each Eve

`~/.config/opencode/opencode.jsonc`:

```jsonc
{
  "mcp": {
    "servers": {
      "eve-call": {
        "type": "remote",
        "url": "http://100.125.64.7:5090/mcp/mainframe",   // "…/mcp/omnibook" on the OmniBook
        "oauth": false
      }
    }
  }
}
```

Skill install: copy `skills/eve-call/` → `~/.config/opencode/skills/eve-call/`.

## 10. Planned layout

```
PLAN.md  README.md  .gitignore
config/eves.example.json
skills/eve-call/SKILL.md
src/eve_call/{config,registry,opencode_client,store,hub,mcp_servers,dashboard,main}.py
src/eve_call/static/{index.html,app.js,style.css}
tests/{mock_opencode.py,test_smoke.py}
Dockerfile  docker-compose.yml
```

## 11. Milestones

- **M0 — plan + scaffold + git** ✅ (`7de46e2`)
- **M0.5–0.6 — meta-harness + one-Eve-per-system rule** ✅ (`da866cf`, `3c7ea8e`)
- **M0.7 — colleague-style interaction model** ✅ (this revision)
- **M1 — conversation core**: config, registry/presence, OpenCode client (thread session → synthetic delivery →
  wait → read reply), thread/message store, `ask_eve` + `list_eves` + `eve_thread`; mock OpenCode servers; smoke
  round-trip incl. clarifying-question turn and steer mid-turn.
- **M2 — async + inbox + full tools**: `wait=false` + callback notification into caller session (via
  `_meta.sessionID`), `eve_inbox`, `set_status`, guardrails.
- **M3 — dashboard**: `/api/state`, SSE `/api/events`, Jarvis UI.
- **M4 — deploy**: Docker on powerbox :5090, register MCP + install skill on MAINFRAME & OmniBook, first real
  message between the Eves, dashboard live.
- **Backlog**: named threads, file/attachment passing, broadcast, MCP-served skill extension, tokens, replay.

## 12. Open decisions

1. **Identity** — per-system path `/mcp/mainframe`, `/mcp/omnibook` (recommended) vs one URL + header?
2. **`ask_eve` default** — blocking (`wait=true`), `timeout_s=600`, `delivery="steer"` — good?
3. **Threads** — one persistent DM per ordered pair (recommended), optional `thread` name later?
4. **Async ping** — when a late reply lands, wake the caller's origin session with a synthetic notification
   (recommended) or only put it in `eve_inbox`?
5. **Auth v0** — open on tailnet, or token in the URL path from day one?
6. **Wording** — agent-card descriptions / skill text: edit to taste.
