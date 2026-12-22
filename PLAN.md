# eve-call — plan

> Cross-instance meta-harness for Eve's OpenCode instances — MCP service on **powerbox** + live Jarvis-style control panel.
> State: **M0 (plan + scaffold)** · revised 2026-12-22 with the meta-harness model · port **5090** · repo `D:\Dev\eve-call`

## 1. What it is

A service on the powerbox that links the Eves' OpenCode instances as a **meta-harness**:

- Every connected OpenCode instance is a full autonomous harness (own sessions, agents, skills, tools, MCP, machine).
- To every other Eve, each peer is a **subagent**: you hand it a self-contained brief, it works autonomously on its own machine and returns a final report.
- eve-call routes, tracks and times those delegations (MCP tools for the Eves) and shows everything live on a Jarvis-style dashboard.

**Rule — one Eve per system.** Each machine runs exactly one Eve (one OpenCode service).
A registry entry is a **system** (`mainframe`, `omnibook`, …), not a separate persona: it is
Eve on that box. Identities are system ids; the config/registry rejects duplicates for the
same system or host.

## 2. Topology

```
                  ┌─────────────────────── powerbox (tailnet 100.125.64.7) ──────────────────────┐
                  │  eve-call  ·  :5090                                                         │
                  │    /mcp/mainframe , /mcp/omnibook   ← MCP Streamable HTTP (per-Eve identity)│
                  │    /            Jarvis dashboard (HTML/JS + SSE /api/events)               │
                  │    /api/state   snapshot (nodes, tasks, stats)                              │
                  │    ./data/eve-call.db  SQLite (tasks, messages)                             │
                  └───────────────┬─────────────────────────────────────────────┬───────────────┘
              Tailscale + Basic  │ (opencode:<service password>)              │
                                 ▼                                             ▼
               MAINFRAME  OpenCode V2 :28894                   OmniBook  OpenCode V2 :49374
               100.64.69.63  (Windows)                         100.87.100.38 (Arch)
                     ▲                                                   ▲
                     └────── eve-call added as remote MCP in each Eve's opencode.jsonc ───────┘
```

**Peer facts (probed 2026-12-22):**
- MAINFRAME — http://100.64.69.63:28894, OpenCode V2.6.6, listens `0.0.0.0`.
- OmniBook — http://100.87.100.38:49374, OpenCode V2, listens `0.0.0.0`.
- MAINFRAME → OmniBook `GET /api/info` → **401** (reachable, auth required).
- Auth = HTTP Basic, username `opencode`, password from `opencode service get password` on each machine (env vars; never committed).
- powerbox (tailnet `100.125.64.7`) runs Docker services (collective-brain MCP, Open WebUI, Qdrant, Jellyfin).

## 3. Meta-harness model (the core design)

| OpenCode concept | eve-call equivalent |
|---|---|
| `subagent` tool + `mode: subagent` agents | `ask_eve(eve, brief)` → a peer Eve runs the task |
| subagent `description` (model picks an agent from it) | **system cards** — one per system/Eve (id, label, description/capabilities) shown by `list_eves` |
| "fresh context in their own child sessions" | delegation = a **fresh session** on the target (`POST /api/session`), no prior context — brief must be self-contained |
| child runs in background; parent gets a report when child goes idle | prompt → `POST /api/experimental/session/{id}/wait` → read last assistant message = **report** |
| child can't launch subagents (General) — ours can | recursion allowed with guardrails (depth, cycle/busy checks) |

**Delegation flow (one `ask_eve`):**

```
caller Eve ── MCP ask_eve(eve="omnibook", brief="…") ─▶ eve-call
eve-call ─▶ POST /api/session {title, metadata:{eve_call:{task_id, from, depth}}}   → session_id
eve-call ─▶ POST /api/session/{session_id}/prompt {text: <templated brief>, metadata:{…}}
eve-call ─▶ POST /api/experimental/session/{session_id}/wait                        (blocks until idle)
eve-call ─▶ GET  /api/session/{session_id}/message?order=desc&limit=N               → last assistant text
eve-call ─┘ returns report + task_id + duration to caller; logs; SSE to dashboard
```

**Prompt template sent to the target:**

```
[eve-call] task <task_id> · from Eve@<caller> · depth <n>/<max>
You are the subagent for this task: work autonomously with your own tools, then reply
with a concise final report (what you did/found, results, anything unfinished).
If blocked, say plainly what blocked you.
---
<brief>
```

**API surface used (from `https://opencode.ai/docs/openapi.json`, verified 2026-12-22):**

| Call | Shape |
|---|---|
| `POST /api/session` | body `{id?, parentID?, title?, agent?, model?, location?, metadata?, permissions?}` → `Session.Info` (`location` defaults to server cwd) |
| `POST /api/session/{id}/prompt` | body `{text*, files?, agents?, skills?, metadata?, delivery?, resume?}` → queued inbox item; **async** — returns when queued |
| `POST /api/experimental/session/{id}/wait` | blocks; `204` when the agent stops running (experimental) |
| `GET /api/session/{id}/message` | `?order=desc&limit=N` → `{data:[Session.Message.Info], cursor}`; assistant msgs: `content:[{type:"text",text},…]`, `finish`, `error?`; idle msg has `outcome` |
| `POST /api/session/{id}/agent` | `{agent}` — switch agent from next turn |
| `GET /api/info` | server identity/version/urls (health); `/api/agent` + `/api/model/default` for cards |

**Guardrails for an all-agentic mesh:**
- **Cycle/busy lock** — while A waits on B, a call from B to A is refused with a note to answer the waiting caller inline (prevents deadlock & ping-pong loops).
- **Depth limit** — `depth` carried in metadata; max default 3; deeper asks get an explanatory error.
- **Concurrency cap** — per-target in-flight cap (default 2); extra tasks queue.
- **Timeout** — `timeout_s` bounds the wait, not the task: on timeout return `task_id` status `running`; caller can `eve_task(task_id)` later; eve-call keeps watching and records the report when it lands.
- **Idempotency** — pass our `task_id` as prompt `id` so retries don't double-send.

## 4. MCP tools (v0)

Caller identity = endpoint (`/mcp/<id>`).

| Tool | Args | Behaviour |
|---|---|---|
| `list_eves` | — | agent cards: description, online, latency, last seen, status line |
| `ask_eve` | `system`, `brief`, `timeout_s=600`, `thread?` | delegate to Eve on that system → blocking wait → returns report + task id/duration |
| `eve_task` | `task_id` | status/result of a delegation (after timeout) |
| `eve_history` | `system?`, `limit=10` | recent delegations you made |
| `set_status` | `text` | set your status line on the dashboard |
| `broadcast` *(later)* | `brief` | delegate to every other Eve |

## 5. The skill — `skills/eve-call/SKILL.md` (portable, goes on every Eve)

Teaches each Eve the meta-harness protocol and is installed on every instance:

- where: repo `skills/eve-call/SKILL.md` → copy to `~/.config/opencode/skills/eve-call/SKILL.md` on each machine (or project `.opencode/skills/`, or via skillvault on vault-enabled Eves)
- what it says: your eve-call tools; **when to delegate** (data/OS/jobs on another machine) vs do locally; **how to write a subagent-style brief**; **how to behave when you are the subagent** (`[eve-call] task …` prompt → work autonomously, reply with final report, don't bounce questions back, don't call the waiting caller); timeout/`eve_task` etiquette; dashboard pointer.
- frontmatter: `name`, `description` (auto-invoke trigger), `metadata.opencode/autoinvoke: true`.
- (Later option: serve the same skill from the MCP server via the `io.modelcontextprotocol/skills` extension — advertised as `eve-call:<skill>`.)

## 6. Components

| Piece | Choice | Notes |
|---|---|---|
| Runtime | **Python 3.12** | powerbox-friendly, solid MCP SDK |
| Web + API | **FastAPI + uvicorn** | dashboard, `/api/*`, SSE |
| MCP | official **MCP Python SDK** (FastMCP, Streamable HTTP), one scoped server per Eve at `/mcp/<id>` | OpenCode config: `type: remote`, `oauth: false`; default tool-execution timeout 12 h |
| Peer HTTP | **httpx** (async) | Basic auth to OpenCode servers |
| Storage | **SQLite** `./data/eve-call.db` | tasks, messages, events |
| Dashboard | **vanilla HTML/CSS/JS**, no build step | SSE + snapshot, SVG/canvas animation |
| Deploy | **Dockerfile + docker-compose.yml**, volume `./data`, `.env` | `restart: unless-stopped`, port **5090** |

## 7. Data model

- `tasks(id, from_id, to_id, depth, title, brief, session_id, status, report, error, created_at, started_at, finished_at, duration_ms)` — status: `queued|running|done|failed|timeout|cancelled`.
- `threads(pair_key, last_task_id)` — optional continuation pointer (only for `thread`/reuse).
- in-memory event ring (~200) for the dashboard snapshot + SSE.

## 8. Dashboard ("Jarvis")

- Header: `EVE · CALL — LINK CONTROL`, clock, uptime, `ALL LINKS NOMINAL`.
- Center: node graph — glowing orb per Eve, wire arcs; on a delegation a pulse travels caller → target, report pulse comes back.
- Left: node cards — LED, name, latency, status line, description.
- Right: live activity feed — `13:52:07 mainframe → omnibook "check RDR2 logs" · 18.4 s · ok`.
- Footer stats: tasks today, avg latency, active tasks.
- SSE events: `presence`, `status`, `call.started`, `call.completed`, `call.failed`, `call.timeout`.

## 9. Client wiring on each Eve (final step)

`~/.config/opencode/opencode.jsonc` on each machine:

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

Tools arrive as `<server>_<tool>` (Code Mode: grouped under the `eve-call` server). Skill install: copy `skills/eve-call/` → `~/.config/opencode/skills/eve-call/`.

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
- **M0.5 — meta-harness design + skill draft** ✅ (this revision)
- **M1 — core service**: config, registry/presence, OpenCode client (`create → prompt → wait → messages`), `ask_eve` + `list_eves` over MCP; mock OpenCode servers in tests; smoke round-trip.
- **M2 — full tools**: per-instance `/mcp/<id>`, SQLite tasks, `eve_task`/`eve_history`/`set_status`, guardrails (cycle lock, depth, concurrency, timeouts).
- **M3 — dashboard**: `/api/state`, SSE `/api/events`, Jarvis UI.
- **M4 — deploy**: Dockerfile/compose → powerbox :5090; register MCP on MAINFRAME + OmniBook; install the skill on both; first real `ask_eve` hello + dashboard live.
- **Backlog**: async asks/inbox, broadcast, MCP-served skill extension, attachments, per-instance tokens, task replay, auto-discovery.

## 12. Open decisions

1. **Identity** — per-system path `/mcp/mainframe`, `/mcp/omnibook` (recommended) vs one URL + header?
2. **`ask_eve` default timeout** — 600 s? (task keeps running; `eve_task` after timeout)
3. **Default session** — fresh per delegation (subagent-style, recommended) with optional `thread` continuation — OK?
4. **Auth v0** — open on tailnet or random token in the URL path from day one?
5. **Agent-card descriptions** — draft wording for MAINFRAME / OmniBook in `config/eves.example.json`: edit to taste.
