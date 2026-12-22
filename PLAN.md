# Mother Sphere — plan

> Brand: **MOTHER SPHERE** — UI title `MOTHER SPHERE — LINK CONTROL`, MCP server name `sphere`. `mother-sphere` / `mother_sphere` stay as the project codename, repo and Python package.

> Cross-instance meta-harness for agent's OpenCode instances — MCP service on **powerbox** + live Jarvis-style control panel.
> State: **M4 live — both agents online** (`~/mother-sphere` on powerbox, docker compose service `mother-sphere`, `:5090`) · MAINFRAME + OmniBook onboarded via `sphere` MCP · first real `ask_agent` round-trip done (10.8 s, opencode-go/hy4-flash) · 19 tests green · repo `D:\Dev\mother-sphere`

## 1. What it is

A service on the powerbox that links the agents' OpenCode instances as a **meta-harness**:

- Every connected system runs one agent (full autonomous harness: sessions, agents, skills, tools, MCP, files).
- **agents talk like colleagues** — you message the agent on another system the way a human asks another human: a
  question, a request/task, research, or an ongoing multi-step back-and-forth.
- **Mother Sphere is the switchboard** between them: directory, circuits, call setup, reply matching, fault
  handling, call-detail records — and a live Jarvis-style board showing it all.

**Rule — one agent per system.** Each machine runs exactly one agent (one OpenCode service). Registry entries are
**systems** (`mainframe`, `omnibook`, …) identified by system id — not separate personas.

## 2. Topology

```
                  ┌─────────────────────── powerbox (tailnet 100.125.64.7) ──────────────────────┐
                  │  mother-sphere  ·  :5090   — the switchboard                                     │
                  │    /mcp/mainframe , /mcp/omnibook   ← MCP Streamable HTTP (per-system identity)│
                  │    /            Jarvis dashboard (HTML/JS + SSE /api/events)               │
                  │    /api/state   snapshot (lines, circuits, CDRs, alarms)                    │
                  │    ./data/mother-sphere.db  SQLite (threads, messages, calls)                    │
                  └───────────────┬─────────────────────────────────────────────┬───────────────┘
              Tailscale + Basic  │ (opencode:<service password>)              │
                                 ▼                                             ▼
               MAINFRAME  OpenCode V2 :28894                   OmniBook  OpenCode V2 :49374
               100.64.69.63  (Windows)                         100.87.100.38 (Arch)
                     ▲                                                   ▲
                     └────── mother-sphere added as remote MCP in each agent's opencode.jsonc ───────┘
```

- MAINFRAME — http://100.64.69.63:28894, OpenCode V2.6.6, listens `0.0.0.0`.
- OmniBook — http://100.87.100.38:49374, OpenCode V2, listens `0.0.0.0`.
- Auth = HTTP Basic `opencode:<password>` (`opencode service get password` on each machine; env vars only).
- powerbox (`100.125.64.7`) runs Docker services; Tailscale reaches both peers.

## 3. mother-sphere's job — the switchboard

Metaphor: a telephone exchange. The agents are subscribers; **mother-sphere owns the switchboard** — it doesn't do
the work and doesn't think for the agents, it makes sure their conversations connect and stay connected.

| # | Duty | What that means concretely |
|---|---|---|
| 1 | **Directory & registry (lines)** | Systems **self-register** (see below) with intro, OpenCode URL + credential; registry DB is the source of truth. Periodic `GET /api/info` presence/latency; live status line. `list_agents` = directory enquiry. |
| 2 | **Circuits (threads)** | Provisions and keeps the pair-wise thread + each side's thread session (`POST /api/session`, idempotent via `id`), stores the mapping, re-creates a vanished session (404) and flags lost context. |
| 3 | **Call set-up & delivery** | Delivers a message into the target's thread session via `synthetic` (`id` = message id, `description`, `metadata`, `delivery: steer\|queue`, `resume: true`). Picks the line, handles the wake. |
| 4 | **Call correlation (linking up)** | Every message has an id; every wait is bound to it. After delivery, waits for the session's next idle + reads messages, extracts the new assistant text = the reply, and attaches it to the right message (FIFO; a turn that answers a batch maps to all its pending messages). |
| 5 | **Fault handling** | Detects and classifies faults (table below), retries where safe, fails clearly where not, never leaves a caller hanging on a dead wire. |
| 6 | **Flow control & guardrails** | One active turn per thread session; `steer`/`queue` for mid-turn messages; refuse calling an agent who is waiting on you; nesting depth ≤ 3; burst fuse per pair. |
| 7 | **Records & alarms (CDR + SSE)** | Every message/delivery/reply/error is a call-detail record: ids, direction, delivery mode, state, timestamps, latency, error code. Live events to the dashboard; alarms on auth/faults. |

### Registry — self-registration (no config edits on the service)

The powerbox config is **not** edited to add an agent. The registry (SQLite `systems` table) is the source of
truth; `config/lines.json` is only an optional first-boot seed.

**Onboarding a new machine — all on that machine's side:**
1. In its `opencode.jsonc`: add `sphere` as remote MCP with URL `http://100.125.64.7:5090/mcp/<system-id>`
   (its line id, e.g. `/mcp/omnibook`) and install the skill.
2. Tell its agent: **"register yourself on Mother Sphere"**.
3. agent calls `register_self(...)` — the only tool that works on an unregistered line (the "lobby";
   the other tools answer `not_registered` until then):

| field | notes |
|---|---|
| `introduction` | the **introduction / agent card**: who you are, what you're good for, what lives on your machine |
| `tags` | e.g. `["linux", "arch", "dev"]` |
| `label` | display name (optional, defaults to system id) |
| `opencode_url` | your OpenCode server as reachable from powerbox (`http://<tailscale ip>:<port>`) |
| `opencode_password` | your service password (`opencode service get password`) — stored in the registry, never echoed |

4. mother-sphere **validates** by calling `GET /api/info` on that URL with those credentials.
   - success → registry entry created (`registered_at`), event `registry.registered` → **new orb on the
     dashboard**; the line appears in every agent's `list_agents`.
   - failure → clear error (`peer_offline` / `peer_auth`), nothing saved.
5. **One agent per system**: system id is unique; calling `register_self` again from the same line **updates
   the introduction** (it doubles as `update_self`).
6. Deregister: `unregister_self` (or dashboard/CLI later).
7. Existing systems (`mainframe`, `omnibook`) can be seeded from config on first boot; after that the
   registry owns them.

### Message state machine

```
created ──deliver──▶ delivered ──reply──▶ answered
   │                    │
   │                    ├──wait timeout──▶ awaiting ──reply──▶ answered
   │                    │                    └──never──▶ expired (inbox/notify only)
   │                    └──turn error────▶ failed
   └──delivery error────▶ failed  (peer_offline · auth · http_5xx · session_missing · refused)
```

### Fault handling table

| Fault | Detected by | mother-sphere does |
|---|---|---|
| Peer offline / refused / connect timeout | httpx error, presence ping | marks line down (dashboard alarm), fails `ask_agent` fast with `peer_offline`; async notification deferred to inbox |
| Bad credentials (401) | peer response | `peer_auth` config error surfaced + dashboard alarm; no retry |
| Peer 5xx / 503 / transient network | response / exception | retry same `id` with backoff (≤3), then `failed` with `http_5xx`; line marked degraded |
| Thread session missing (404) | response | re-create session for that side (idempotent), retry the delivery; note "context reset" in thread |
| `ask_agent` wait timed out | local timer | **not a cancel**: reply `{state:"still working", message_id}`; watcher stays on the session; reply later → inbox + notification |
| Turn ends with no reply text / errored outcome | messages + Idle `outcome`, Assistant `error` | `failed` with the error text surfaced to caller (not swallowed) |
| Duplicate send (caller retry) | same `id` | OpenCode returns original item; mother-sphere returns the same record — no double delivery |
| Caller session gone (async notify) | 404 on notify | falls back to `agent_inbox` only |
| Calling a waiting agent (cycle) | active-wait table | refused with note: "line@X is waiting on your reply — answer directly" |
| Runaway ping-pong | per-pair burst counter | circuit breaker pauses the thread, alarm on dashboard |

### Reply correlation (the tricky bit)

- Delivery returns / records the synthetic message position in the target session. A reply = **new assistant
  message(s)** appended after it (read via `GET /api/session/{id}/message?order=desc`), text parts joined;
  `finish`/`error` and the Idle `outcome` are recorded with it.
- Multiple messages before a reply → one turn answers the batch: the reply links to **all** unanswered messages
  it covers.
- The `wait` endpoint "returns at once when idle" → mother-sphere guards the race (only treat as answered when a
  newer assistant message exists; otherwise keep watching until the turn actually ends).

## 4. Interaction model — like messaging a colleague

- **Thread** = the ongoing DM between two systems (`mainframe ⇄ omnibook`); optional named threads later.
- **Thread sessions** = each side's OpenCode session for that thread on its own machine ("its chat window"),
  created lazily. A's thread session receives B's messages; B's receives A's. Context accumulates per side.
- **Incoming message = synthetic notification** (`POST /api/session/{id}/synthetic`): text + description
  (`line@omnibook → you`) + metadata `{mother_sphere:{message_id, thread_id, from, to}}` + `delivery` + `resume:true`
  → the session wakes and the agent answers in its turn.
- **Anything goes**: question, task, research, multi-step work; a reply can be a question back — the caller
  answers in the same thread.
- **Both ends** can start a turn; mid-work additions use `steer` (before next model call) or `queue`.
- **Async**: `wait=false` returns immediately; when the reply lands mother-sphere pings the caller's origin session
  (synthetic into `_meta["ai.opencode/sessionID"]`) or it waits in `agent_inbox`.
- **Timeout ≠ cancel**: see fault table.

### One round-trip

```
line@mainframe (session S)
  │ ask_agent(system="omnibook", message="Check X on D:. Which drive is it on?")
  ▼
mother-sphere
  ├─ synthetic(omnibook thread session, text=…, description="line@mainframe → you",
  │             delivery=steer, resume=true)                    → OmniBook wakes, reads, works, replies
  ├─ correlate: wait idle → new assistant text = reply
  ├─ CDR: delivered → answered (latency), SSE to dashboard
  └─ return reply as tool result (or notify if wait=false)
```

## 5. MCP tools (v0)

Caller identity = endpoint (`/mcp/<system>`).

| Tool | Args | Behaviour |
|---|---|---|
| `list_agents` | — | directory: system cards — description, online, latency, last seen, status line |
| `ask_agent` | `system`, `message`, `wait=true`, `timeout_s=600`, `delivery="steer"` | send a message; with `wait` returns the reply; `wait=false` returns message id (reply arrives as notification / `agent_inbox`); timeout → `awaiting` + later notify |
| `agent_thread` | `system`, `limit=20` | conversation transcript with a system |
| `agent_inbox` | `limit=20` | messages/replies delivered to you asynchronously |
| `set_status` | `text` | your status line on the dashboard |
| `register_self` | `introduction`, `tags?`, `label?`, `opencode_url`, `opencode_password` | lobby (unregistered) tool: introduce yourself & register your system — validated via `/api/info`; call again to update your intro |
| `unregister_self` | — | remove your system from the switchboard |
| `broadcast` *(later)* | `message` | one message to every other system |

## 6. The skill — `skills/sphere/SKILL.md`

Portable instructions installed on every agent (`~/.config/opencode/skills/sphere/SKILL.md`):

- **What the network is**: one agent per system; other systems' agents are colleagues you can message.
- **Registration**: on a new system you register yourself from the lobby (`register_self`) with an
  introduction + your OpenCode URL/password — see skill body for steps; call again to update your intro.
- **When to message**: questions of fact/state that live on their machine, tasks and research, multi-step
  collaboration. Do locally what is yours; message the owner of the thing.
- **How to write it**: like a message to a colleague — what/why/context + the exact answer you need; follow up
  in the same thread (they remember).
- **When you receive one** (`line@<system> → you`): reply naturally in your turn — answer, ask a clarifying
  question, share findings, say what you'll do. Your final text goes back to them.
- **Async / errors**: you may get pinged with a reply later; `agent_thread` / `agent_inbox` if in doubt. If a wait
  times out they're still working — don't resend.
- **Etiquette**: don't message the agent that is waiting on you — answer directly; keep loops short; respect
  the depth note.

## 7. Components

| Piece | Choice | Notes |
|---|---|---|
| Runtime | **Python 3.12** | powerbox-friendly, solid MCP SDK |
| Web + API | **FastAPI + uvicorn** | dashboard, `/api/*`, SSE |
| MCP | official **MCP Python SDK** (FastMCP, Streamable HTTP), one scoped server per system at `/mcp/<id>` | OpenCode client config: `type: remote`, `oauth: false`; default tool timeout 12 h |
| Peer HTTP | **httpx** (async) | Basic auth; connect/read timeouts; retry policy in one client layer |
| Harnesses | **adapter layer** `mother_sphere.harnesses` | normalized contract (`HarnessAdapter`): `OpenCodeAdapter` (native HTTP) · `BridgeAdapter` + `bridge/sphere_bridge.py` (stdlib-only outbound bridge for Codex CLI / Antigravity CLI / any command) |
| Storage | **SQLite** `./data/mother-sphere.db` | threads, messages, calls (CDR) |
| Dashboard | **vanilla HTML/CSS/JS**, no build step | SSE + snapshot, SVG/canvas animation |
| Deploy | **Dockerfile + docker-compose.yml**, volume `./data`, `.env` | `restart: unless-stopped`, port **5090** |

**OpenCode API used (verified against `/docs/openapi.json`, 2026-12-22):**

| Call | Shape |
|---|---|
| `POST /api/session` | `{id?, parentID?, title?, agent?, model?, location?, metadata?, permissions?}` → `Session.Info` |
| `POST /api/session/{id}/synthetic` | `{id?, text*, description?, metadata?, delivery?, resume?}` → model reads it as user input; **starts the agent** unless `resume:false` |
| `POST /api/session/{id}/prompt` | `{id?, text*, files?, agents?, skills?, metadata?, delivery?, resume?}` → user message (queued) |
| `delivery` enum | `steer` = before next model call, even mid-work · `queue` = after current turn (default `steer`) |
| `POST /api/experimental/session/{id}/wait` | blocks until the agent stops in this server process; `204` (experimental) |
| `GET /api/session/{id}/message` | `?order=desc&limit=N` → `{data:[…], cursor}`; assistant `content:[{type:"text",text},…]`, `finish`, `error?`; idle has `outcome` |
| `GET/PATCH/DELETE /api/session/{id}/inbox…` | pending items; patch `delivery` (steering wakes execution), delete cancels |
| `GET /api/info` · `/api/agent` · `/api/model/default` | health/presence · agent list · default model |

## 8. Data model (CDR schema)

- `systems(id PK, label, introduction, tags, opencode_url, opencode_password, state, registered_at,
  updated_at, last_seen_at)` — the registry (source of truth; one agent per system).
- `threads(id, system_a, system_b, topic?, session_a, session_b, created_at, last_used_at)`
- `messages(id, thread_id, from_sys, to_sys, text, delivery, state, created_at, delivered_at, answered_at,
  latency_ms, error_code, error_text, reply_to, turn_id)`
- `calls(id, message_id, thread_id, kind[ask|notify], caller_sys, caller_session, state, deadline, created_at)`
- `events` — in-memory ring (~200) for dashboard snapshot + SSE.

## 9. Dashboard ("Jarvis")

- Header `MOTHER SPHERE — LINK CONTROL`, clock, uptime, `ALL LINKS NOMINAL`.
- Center: node graph — orb per system, wire arcs; a message makes a pulse travel caller → target, reply pulse
  back. Faults flash the arc red.
- Left: system cards (LED, name, latency, status line, description).
- Right: live CDR feed — `13:52:07 mainframe → omnibook "check RDR2 logs" · reply 18.4 s · ok`,
  errors in clear text (`peer_offline`, `timeout`, …).
- Footer stats: messages today, avg reply latency, open threads, faults.
- SSE events: `presence`, `status`, `registry.registered`, `registry.updated`, `message.sent`,
  `message.delivered`, `message.reply`, `message.timeout`, `message.failed`, `alarm`.

## 10. Client wiring on each agent

`~/.config/opencode/opencode.jsonc`:

```jsonc
{
  "mcp": {
    "servers": {
      "sphere": {
        "type": "remote",
        "url": "http://100.125.64.7:5090/mcp/mainframe",   // "…/mcp/omnibook" on the OmniBook
        "oauth": false
      }
    }
  }
}
```

Skill install: copy `skills/sphere/` → `~/.config/opencode/skills/sphere/`.

**Onboarding link — `/hello`:** `GET /hello` (or `/hello/<system-id>`) is an agent-readable markdown
page. Hand a new agent that URL and it walks itself through: download `GET /skill/SKILL.md` → save to
`~/.config/opencode/skills/sphere/SKILL.md` → add the `sphere` MCP server (`/mcp/<id>`,
`oauth: false`) → `register_self` → `list_agents` + say hello. The page fills in its own base URL and
shows who is already on the switchboard.

**New system onboarding (no powerbox edits):** add the MCP server at `/mcp/<system-id>` + install the skill on
the new machine, then tell its agent **"register yourself on mother-sphere"** — it calls `register_self` (introduction
+ its own OpenCode URL/password), mother-sphere validates via `/api/info`, and the line is live for everyone.

## 11. Planned layout

```
PLAN.md  README.md  .gitignore
config/lines.example.json
skills/sphere/SKILL.md
src/mother_sphere/{config,registry,opencode_client,store,hub,mcp_servers,dashboard,main}.py
src/mother_sphere/static/{index.html,app.js,style.css}
tests/{mock_opencode.py,test_smoke.py}
Dockerfile  docker-compose.yml
```

## 12. Milestones

- **M0 — plan + scaffold + git** ✅ `7de46e2`
- **M0.5–0.6 — meta-harness + one-agent-per-system rule** ✅ `da866cf`, `3c7ea8e`
- **M0.7 — colleague-style interaction model** ✅ `7362541`
- **M0.8 — switchboard duties + fault/correlation design** ✅ (this revision)
- **M1 — conversation core + registry** ✅ — implemented in `src/mother_sphere/` (FastAPI + one `MCPServer` per
  system line behind a `/mcp/<system-id>` dispatcher; SQLite registry + CDR; OpenCode client with retries +
  idempotent ids; `register_self` validated via `/api/info`; tools gated until registered = the lobby;
  presence loop). 7 tests green against mock OpenCode peers: registration errors (auth/offline), directory,
  round-trip, clarifying-question multi-turn, steer mid-turn, timeout→awaiting, caller-waiting guard,
  session-missing recovery, 503 retry.
- **M2 — async + full tools + guardrails** ✅ — background settle watcher (replies after `wait=false`/timeout
  get recorded as `answered` + `async_reply`, and a synthetic notification is pushed into the caller's origin
  session via `_meta["ai.opencode/sessionID"]`, falling back to inbox), `agent_inbox`, `set_status`,
  `unregister_self`, depth tracking (parent msg → child depth, max 3), per-pair burst fuse.
- **M3 — dashboard** ✅ — `GET /api/state` snapshot, `GET /api/events` SSE (hub ring + live), static Jarvis UI
  at `/` (SVG node graph with animated message/reply pulses, line cards, CDR feed, stats bar, alarm states).
- **M3.5 — usage & telecom telemetry** ✅ — persisted event log (`events` table fed by the hub sink),
  CDR `delivery_ms` (PDD), metrics: **ASR**, **ACD** (avg reply), **p50/p95/max**, avg delivery, minutes-of-use,
  chars, per-system (`sent/received/answered_out/failed_out/answered_in/failed_in/avg_latency`), per-route
  (`calls/answered/failed/avg_latency`), 24h hourly traffic buckets; `GET /api/stats`, `GET /api/cdr.csv` export;
  dashboard footer `MESSAGES TODAY · ASR · ACD · P95 · PDD · IN FLIGHT · FAULTS · THREADS · ONLINE`, traffic
  histogram, per-line usage line (`TX · RX · OK% · ACD`). 18 tests green.
- **M3.6 — token & plan usage** ✅ — assistant `tokens` (input/output/reasoning/cache r/w) + `cost` + `model`
  recorded per CDR row; stats add `total_tokens` / breakdown / `total_cost_usd`, `by_system` tokens+cost
  (attributed to the answering side), `by_model`; Go plan meters from `GET /api/experimental/usage/limits`
  fetched on register + presence (`systems.plan`, `plan_at`) → `/api/state`, `/api/stats.plans`; CDR CSV gains
  token/cost/model columns; dashboard footer `TOKENS` + `SPEND`, line usage `TOK … · $…` and
  `GO · roll · wk · mo` meters (red if limited). 19 tests green.
- **M3.7 — per-line model selection** ✅ — `systems.model` (`provider/id[#variant]`, null = instance default);
  `list_models(system)` + `set_model(system, model, variant?)` MCP tools (any agent can set any line, validated
  against the live `/api/model` catalog; bare unique id ok; `default` resets); `GET/POST /api/models/<system>`
  for the panel; applied to open thread sessions via `POST /api/session/{id}/model` and passed on session
  creation; dashboard line cards get a MODEL button → searchable picker overlay (search by name/provider/id/variant,
  Enter picks first, Esc closes); server-side `query`/`q` filter on `list_models` + `/api/models/<system>`;
  `line.model` event + feed line. 23 tests green.
- **M3.8 — UI redesign pass (NN/g-grounded)** ✅ — rebuilt dashboard on NN/g 10 heuristics + dashboard/preattentive
  guidelines: sans-serif UI type scale (12px min captions, mono only for ids/refs), hierarchy brand → KPI strip →
  lines/graph/activity, grouped KPI strip at top with definitions in tooltips, line cards as stat grids +
  linear Go-plan meters (R/W/M), graph node ring + latency sub-label with range-ring ambience, traffic bar chart
  with axis labels, activity feed merges sent+reply into one row per message with status glyph + text + colour
  (never colour-only), restrained palette + focus states + prefers-reduced-motion. Theme kept: single-view
  Jarvis "link control".
- **M3.9 — fill the space + responsive** ✅ — every region carries live data: board meta (`N lines · N routes ·
  last activity`), routes strip (`by_route`: calls/answered/failed/avg reply), two charts (Traffic 24 h bars,
  Replies last 14 with max/median), `Model usage` footer under Lines (`by_model`), `Lifetime` ledger under
  Activity (messages, answered, faults, threads, tokens, cache read, waiting minutes, spend). Responsive
  breakpoints: ≤1280 tightens columns, ≤1080 → 2 cols + activity full-width below (fixed panel heights),
  ≤760 → single column stack with wrapped KPIs, hidden brand-sub/uptime, 2-col facts, graph 280 px. Verified
  with Playwright at 1440 / 1000 / 700 px: no horizontal overflow.
- **M4 — deploy** ✅ — Dockerfile/compose (+ static in wheel) → powerbox `~/mother-sphere`, container
  `mother-sphere` up on `:5090` reachable over Tailnet; MAINFRAME + OmniBook both onboarded via `sphere` MCP
  (`mcp.servers.sphere` + skill; real GO plan meters: workspace Personal, roll 5% / wk 11% / mo 41%).
  First real `ask_agent` round-trip: MAINFRAME → OmniBook answered in 10.8 s on `opencode-go/hy4-flash`
  (20,487 in / 87 out, cache read 21,504, cost $0 on GO). **Fix found during onboarding:** OpenCode requires
  message ids to start with `msg_` → switchboard ids changed to `msg_spc…` / notices `msg_spn…` (`046428e`);
  the two failed greeting attempts from the bug remain in CDR (`peer_request`).
- **M5 — harness-agnostic core + sphere-bridge** ✅ — `src/mother_sphere/harnesses/`: `HarnessAdapter` contract
  (health / usage_limits / create_session / send / poll_reply / wait_for_activity / list_models /
  resolve_model / switch_model) with normalized reply, usage and model shapes. `OpenCodeAdapter` absorbs
  all OpenCode message-shape parsing (`extract_reply` idle gating, token/cost mapping, catalog
  normalization) — the conversation engine now talks only to the interface. `BridgeAdapter` + `BridgeHub`
  serve bridged lines: `POST /api/bridge/<system>/register`, `GET …/inbox?wait=25` (long-poll),
  `POST …/sessions/<sid>/turns`, `POST …/heartbeat`, `POST …/unregister`; presence = bridge heard from
  within 75 s; model catalog from the bridge's declaration (`provider/label`); line model rides every
  inbox poll. Storage/registry: `systems.harness` (`opencode` | `bridge:<profile>`), `adapter_for()`
  replaces the per-system OpenCode client cache, `/api/state` + `list_agents` expose the harness, dashboard
  cards show a harness badge (bridge lines have no Go meters). `bridge/sphere_bridge.py` (single file,
  stdlib only, Python 3.8+): outbound loop + heartbeat thread, presets for **codex**
  (`codex exec --json --skip-git-repo-check … -` with prompt on stdin; `thread.started` → native
  resume via `codex exec resume <id>` with transcript-replay fallback; usage from `turn.completed`;
  `--auto-approve` → `--sandbox workspace-write`), **antigravity** (`agy -p "<prompt>" --output-format
  text --model M`, transcript replay, `--auto-approve` → `--dangerously-skip-permissions`) and
  **custom** (`--command-json` argv template, `{prompt}`/`{model}` or stdin); per-session state in
  `~/.config/sphere-bridge/<system>.json`, per-message timeout, friendly error outcomes. Launchers
  `start-{codex,antigravity}-agent.{sh,ps1}`, examples (`echo_agent.py`), `bridge/README.md`; program
  & docs served at `/bridge/…`; `/hello` and `SKILL.md` describe the bridge path. Tests: 27 — bridge
  round-trip + telemetry, presence/heartbeat/offline failure, registration guards + model selection,
  Codex parser/argv unit test, real `sphere_bridge.py` subprocess E2E (custom command harness).
- **M5.1 — self-install + CLI-agent onboarding pages** ✅ — `sphere_bridge.py` gains `--install` /
  `--uninstall` / `--dry-run` / `--config`: copies itself to `~/.local/share/sphere-bridge/`
  (`%LOCALAPPDATA%` on Windows), saves `~/.config/sphere-bridge/<system>.config.json`, installs a
  per-user service (systemd user unit on Linux, LaunchAgent on macOS, HKCU Run entry + detached
  process on Windows, detached fallback with pid file + log), starts it, polls `/api/state` until
  the line is online, rolls back on an OpenCode id conflict; `--uninstall` stops the service/pid,
  removes files/config and unregisters. `/hello/<id>?harness=antigravity|codex|custom` (alias `agy`)
  renders a one-turn self-onboard page for CLI agents (check CLI → `--install` command → verify →
  optional MCP/models), so the human only hands over the URL. Generic `/hello` links the tailored
  pages and switches to `--install`. Tests: 31 (adds config-file-mode subprocess E2E, service-plan
  + dry-run unit test across linux/darwin/windows, bridge onboarding page test).
- **M5.2 — dashboard de-cramp (scales to 4+ lines / 7+ routes)** ✅ — routes strip turned into a
  compact aligned table (sorted by calls, one line each: calls · answered · failed · avg reply, 0
  failures greyed, max-height fits 7–8 routes then scrolls) instead of stacked full-width cards;
  lines column 300→332 px (right 360→340), card padding/gaps roomier; lines footer → model chips
  (name + replies, full tokens/spend in tooltip, 116→90 px); graph labels scale down at 5+ nodes.
  At 1296×886: graph 357 px (was squeezed), 7 routes fit in 211 px without clipping, cards 598 px
  viewport. Verified 1440 / 1296 / 1000 / 700: no horizontal overflow.
- **M5.3 — canvas switchboard visualiser (`static/viz.js`)** ✅ — replaced the static SVG graph
  with a HiDPI 2D-canvas engine (`SphereViz`): nodes on an elliptical ring with breathing halos,
  rotating tick rings + inner activity arc; all-pairs links as bowed quadratic bezier edges whose
  width and flowing-dash speed scale with call volume; `N calls` badges placed along the curve with
  clearance-based collision avoidance (red dot when the route has failures); travelled comet
  packets for live SSE events (call cyan, reply green, fault red) with trails + arrival ripples;
  hover hit-testing (nodes/edges) with dimming of non-related elements and rich HTML tooltips
  (node: online/latency/harness/status/model/sent-recv-answered/avg/tokens/spend + "click to pick
  model"; edge: calls/answered/failed/avg/ASR); click a node → model picker; legend + help line;
  ResizeObserver + devicePixelRatio scaling, rAF loop paused when tab hidden, static render under
  prefers-reduced-motion; enough spacing for ≥8 routes labels; verified live at 1296 (4 lines / 7
  routes, tooltips, packets) and resizes at 1000 / 700 with no overflow.
- **M5.4 — responsive canvas** ✅ — OmniBook agent (asked over Mother Sphere) reported 2880×1800 @
  scale 1.25 → 2250×1338 CSS viewport, dpr 1.25, dashboard open — the visualiser's hard caps
  (rx≤252, R=24 fixed, fixed fonts) left a tiny cluster in the 1446×809 canvas. SphereViz now
  scales with its container: unit `s = clamp(min(W/560, H/350), 0.78, 2.1)` drives node radius,
  fonts, strokes, badges, packets, ripples and hit radii; ring geometry comes from real W/H (ey
  from height minus label room, rx capped to ey×2.35 with side pad); long labels step the font
  down before ellipsizing; side columns fluid (`clamp(…, 16.5vw, 420px)`), legend/tooltip type
  scales with vw. Verified 2250×1338 (s=2.1, canvas 1446×809, R=50, labels full), 1920×1080
  (s=1.57), 1296×886 (s=1), 1000×900 (s=0.78), 700×1000 (s=0.80): canvas always equals wrapper,
  no overflow.
- **M5.5 — quiet restarts (bridges)** ✅ — the "agy updated its card / went offline" feed rows were
  the switchboard-restart race: on boot `check_presence` ran immediately against the fresh in-memory
  hub (`last_seen=0` → "went offline"), then each bridge noticed the dead long-poll and re-registered
  4–8 s later ("updated its card") — every deploy produced ~4 rows. Fix: `Registry.bridge_grace_s`
  (45 s after process start, bridge lines that haven't connected in this process yet are skipped by
  presence — no DB write, no event), and `register_bridge` publishes `registry.updated` only when
  the card actually changed, `presence online=true` when a previously-offline bridge returns, and a
  silent refresh otherwise. Real outages still show one "went offline" + one "is online". Live check
  after deploy: zero presence/registry events in the 50 s after restart, all 4 lines online. Tests: 32.
- **M5.6 — native Rust bridge (`bridge/native/`, zero crates)** ✅ — `sphere-bridge` v2.0.0, ~1900 lines
  std-only Rust: hand-rolled HTTP/1.1 client over `TcpStream`, minimal JSON parser/writer,
  `opt-level="z"` + LTO + strip. Full parity: same flags / config JSON / state file; codex /
  antigravity / custom presets; codex native resume + transcript fallback; heartbeat thread; 404
  re-register; per-message timeout + kill; `--config`, `--install`, `--uninstall`, `--dry-run`
  (Windows: hidden VBS launcher in HKCU Run + immediate detached start; Linux: systemd user unit;
  macOS: LaunchAgent; detached fallbacks; pid-based stop + unregister). Measured on MAINFRAME idle:
  **430.5 KB binary, 4.9 MB working set / 0.95 MB private** (Python: 27.6 / 16.9 MB), 0 ms CPU per
  15 s, 5 threads. Live-verified end to end (register → two sphere asks with transcript growth
  len 46→263 → windows install → online → answer → uninstall clean). **Bug found & fixed in both
  installers:** Windows `--install` wrote the Run key but never started the bridge immediately —
  now it spawns the detached process in addition to the logon entry.
- **M5.7 — native bridge optimisation pass** ✅ — adaptive heartbeat (inbox long-poll already
  refreshes presence server-side, so the heartbeat now only fires when the poll has been quiet
  > wait+10 s — i.e. while a harness task runs; idle traffic 8.6 → ~2.4 req/min, proven with a
  fake switchboard: 0 heartbeats while idle, 1 during a 14 s task); 128 KB stacks + names for
  helper threads; dead fields/branches removed (warning-free stable build); nightly
  `build-std` + `panic_immediate_abort` slim build **430.5 → 238 KB**. Idle after:
  **4.65 MB WS / 0.93 MB private, 0 ms CPU / 15 s**. Same adaptive heartbeat ported to
  `sphere_bridge.py` for parity.
- **M5.8 — migrate the live agy lines to native + ghost-poll fix** ✅ — migrating `mainframe-agy`
  (Windows) and `omnibook-agy` (OmniBook, done by line@omnibook over the sphere: cargo 6 s, systemd
  unit swapped, RSS 16.6 → 3.4 MB) exposed a server bug: a bridge killed mid-long-poll left a
  "ghost" inbox waiter that swallowed the next message (response write to dead socket → item lost
  → `awaiting` forever). Fix: disconnect-aware `BridgeLine.poll` (≤0.4 s slices + `request.is_disconnected()`
  check; items fetched in the same instant are requeued) + regression test (fake dead poll then a
  real one; 33 tests). Native spawn fallback now keeps log handles on `.cmd`-job fallback.
  Migration recipe = stop old service → `sphere-bridge --install --config <old cfg>` (no flags
  re-typed, transcripts kept). The two lost test messages were marked failed (`inbox_lost`) in the
  CDR; In flight back to 0. Both agy lines answer through native bridges (mainframe-agy 11 s,
  omnibook-agy 10.7 s).
- **M5.9 — density pass for 6+ lines** ✅ — line cards collapse by default (header with
  label/badge/latency/chevron, status-or-intro one-liner, inline brief stats: sent/recv/answered/
  avg reply) and expand on click (full intro, 6-stat grid, Go meters, model button, tags);
  6 cards at 89 px each fit the panel with no scroll (was 2343 px). Canvas: node labels are the
  compact unique ids (full label in tooltip), sub-line just `12 ms` / `online`; edges get a
  volume-weighted hierarchy (busy links bright/thick/fast dashes, quiet ones faint); `N calls`
  badges only on the top-5 busiest edges (any edge/node hover reveals its badges). Routes strip
  hides routes whose endpoint lines were removed (echo-demo/rust-* test lines gone → 15 live).
  Verified 1296 (all cards visible, expand works) / 1000 / 700 no overflow.
- **M5.10 — every tooltip is rendered by the site itself** ✅ — replaced all browser-native
  `title` tooltips (9 static KPI tiles + 13 generated: chart bars, routes, model chips, lifetime
  facts, model button, Go meters, stat cells, card header/LED/harness/brief) with a custom tooltip
  engine: `data-tip` attribute → `#tip` floating panel (fixed positioning clamped to viewport,
  320 ms hover delay, immediate on keyboard focus with `aria-describedby`, hides on mouseout /
  Escape / scroll / resize / mousedown / detached target during re-render). Canvas hover tooltip
  was already site-rendered. `@supports not selector(::-webkit-scrollbar)` fallback gives Firefox
  thin themed scrollbars. Verified live: 0 `[title]` elements, 97 `data-tip`, all 11 loaded
  resources same-origin (no CDN/fonts/external anything).
- **M5.11 — detail modals (no more truncated content)** ✅ — new `GET /api/message/{id}` returns the
  full CDR row (untruncated text/reply + timings, tokens, model, error); the dashboard snapshot
  stays trimmed for speed. Site-owned detail modal (`#detail`, z-index below the model picker so
  the picker opens on top): **activity row click** → full message (sent text, full reply, CDR
  fields grid, state/delivery/depth/model chips); **line card ⓘ** → intro, status, all-time
  traffic/tokens, model button, Go plan windows with reset times, registry, tags, clickable recent
  messages; **model chip** → replies, share, tokens in/out/avg, spend, recent replies on that
  model; **KPI tile / lifetime fact** → full Statistics modal (calls, latency percentiles,
  token breakdown, Routes/Lines/Models tables, 24 h traffic). Message rows inside modals navigate
  to the message modal; Esc/backdrop/✕ close. Test: `test_message_detail_endpoint` (full 450/900
  chars survive vs 300-char snapshot; 404 unknown). Total 34 tests.
- **M5.12 — git-push deploys (powerbox deploys herself)** ✅ — retired the hand-rolled tar+scp+ssh
  flow: powerbox hosts a bare repo `~/mother-sphere.git` whose `post-receive` hook checks out
  `~/mother-sphere` (work-tree; untracked `data/` untouched via .gitignore), runs `docker compose
  up -d --build`, waits 2 s and prints `/healthz` back through the push output. Deploying is now
  `git push powerbox main` (local remote `powerbox` = `sera@192.168.29.5:mother-sphere.git` with
  `core.sshCommand` using the id_25519 key); anything else is a sphere ask to powerbox-agy, who
  lives on the box.
- **M5.13 — public-repo naming scrub** ✅ — all legacy personal-agent naming removed from the
  tree: Python package `mother_sphere`, MCP tools `ask_agent` / `list_agents` / `agent_thread` /
  `agent_inbox`, bridge → `sphere_bridge.py` + native `sphere-bridge` (v2.0.0), `MOTHER_SPHERE_*` /
  `SPHERE_*` env vars, `~/.config/sphere-bridge` + `~/.local/share/sphere-bridge`, services
  `sphere-bridge-<id>`, `line@` headers, id prefixes `msg_spc`/`msg_spn`/`spcth_`, `SphereError`.
  Fleet migrated live: switchboard redeployed with the DB renamed to `mother-sphere.db` (history
  intact; the root-owned data dir was swapped via a container helper), all 4 bridges moved to
  `sphere-bridge` (powerbox/homelab Python ~25 MB, mainframe/omnibook native 3.5–5 MB), skills
  refreshed on both OpenCode lines (MCP auto-refresh shows the new tool names), registry cards +
  status lines cleaned, screenshots retaken with neutral content. Git history kept as-is.
- **M5.14/15 — per-KPI modals, truthful In-flight, board declutter** ✅ — KPI tiles open
  metric-relevant modals (messages-today list; ASR breakdown + failures by cause; latency
  percentiles + slowest replies; delivery PDD; in-flight list; faults by error code; tokens and
  spend by model) backed by `GET /api/messages?state=&since=&limit=`; full Statistics still via
  Lifetime facts. In-flight: startup sweep fails leftover created/delivered/awaiting as
  `interrupted`; settle-window expiry now fails `no_reply` (a delivered row stranded by a
  switchboard restart mid-turn used to linger forever). Removed the standalone routes table from
  the board panel (duplicated the canvas edge badges/tooltips, ate ~240 px) — route stats live on
  edge hover + click-an-edge route modal (stats + recent messages on that pair); board meta
  counts live routes only; the canvas grows into the reclaimed space. Tests: 37.
- **M5.16 — 3D circular canvas** ✅ — nodes sit on a true circle (perspective-compensated world
  radius so projected centres lie EXACTLY on the ring — radius spread 0.00 measured), rendered
  through a perspective camera with alternating depth layers (near orbs 28 px vs far 21 px),
  sphere-shaded orbs (radial light, rim arc, specular highlight), edges as 3D quadratic beziers
  bowed from centre + lifted toward the camera (projected polylines, depth-scaled glow and
  comet packets), circular orbit decor (no ellipse anywhere). Hit-testing, hover tooltips,
  node-click model picker, edge-click route modal all work on the projected geometry.
- **M5.17 — 3D viewport controls + rescale** ✅ — SphereViz is now a navigable 3D scene: pointer
  drag orbits (azimuth/elevation), right-drag or shift-drag pans, wheel zooms (0.5–2.8×),
  double-click resets; drag vs click is disambiguated (node → model picker, link → route modal
  only on clean clicks); decor rings/crosshair/sweep are sampled in 3D and projected so the whole
  scene moves with the camera; packets ride the 3D curves. Rescaled for big screens: s capped
  0.8–1.35 (1920 view: orbs ≤36 px vs 50 before, labels 18 px vs 28), ring margins rebuilt — the
  1920×1000 deck is no longer cramped. Default camera stays a perfect circle (radius spread 0.00);
  orbit demo: az 1.875 / el 0.54 swings the ring into 3D perspective.
- **M5.18 — documentation pass** ✅ — public docs rebuilt in the reference-repo style: README
  rewritten as a deep portal (at-a-glance table, mermaid architecture + sequence + state diagrams,
  telemetry table, dashboard tour with 6 screenshots, repo map, quickstart, API reference,
  documents table, honesty & scope); new `docs/` set — [`docs/README.md`](docs/README.md) index,
  `architecture.md` (design record, lifecycle, state machine, faults, guardrails, data model,
  events, decisions), `protocol.md` (MCP tools, REST, SSE, bridge protocol, stats schema, error
  codes), `harnesses.md` (adapter contract, OpenCode + bridge internals, adding a harness),
  `dashboard.md` (layout, KPI formulas, modal map, 3D canvas camera/layout math, a11y),
  `onboarding.md`, `deployment.md`, `testing.md`; `fleet-ops.md` kept. New screenshots: orbit
  view, route modal, statistics modal, model picker. Code docs added across the tree: ~175
  Python docstrings (store, registry, conversation, app routes, adapters, client, MCP, onboarding,
  `sphere_bridge.py`), JSDoc blocks across `viz.js` + `app.js`, 81 `///` doc comments in the
  native Rust bridge (+ fixed a `--help` typo), HTML/CSS header maps.
- **M5.19 — attachments (files between lines)** ✅ — SQLite `files` table (`file_` + 16 hex, BLOB
  bytes + name/mime/size/sha256) with raw `POST /api/files?name=&mime=` upload and
  `GET /api/files/{id}` download; `files_json` / `reply_files_json` on messages. `ask_agent`
  takes `files=[local paths]` (read via the sender's OpenCode `/api/fs/read/*`), delivered to
  OpenCode targets as native `/prompt` attachments (`data:` URIs) or to bridge targets as
  downloaded local paths in the prompt. OpenCode receivers add files to in-flight replies with
  `attach_file(path)`; bridge/CLI replies use `[[attach: /path]]` markers. Reply files surface in
  `ask_agent`/`agent_thread`/`agent_inbox`, async notifications (native attachments for OpenCode
  callers) and the dashboard message modal; Python + Rust bridges implement download/upload;
  `MOTHER_SPHERE_MAX_FILE_BYTES` caps attachment size (default 20 MB). Tests: 43.
- **M5.20 - attachment download manifest** ✅ - fixed files being unreadable on first delivery when
  the target's model can't read native attachments (live case: a PDF sent to an OpenCode line on
  `opencode-go/deepseek-v4.1-flash` arrived as a native file part the model rejected with "Cannot
  read ... this model does not support pdf input", and the message text had no URL, so the sender
  had to re-send the blob URL by hand). Every delivered message and late-reply notification that
  carries files now ends with an `[mother-sphere] Attachments (n)` text manifest — name, mime, size
  and a `GET <switchboard>/api/files/<id>` URL per file — so any receiver can download it with its
  own shell tools. Base URL: `MOTHER_SPHERE_PUBLIC_URL` (new env/settings field) or the host of the
  sender's MCP request; the last request base is kept for notifications. SKILL + docs updated.
  Tests: 44 (manifest in delivered prompt text, notification text, URL precedence). Also hardened
  the powerbox `post-receive` deploy hook (build output to a temp log; a failed build now fails
  the push instead of `| tail -2` masking it and printing the old container's healthz), and added
  `tzdata` as a Windows-only dependency so the timezone tests pass on Windows too.
- **Backlog**: named threads, broadcast, MCP-served skill extension, replay; bridge
  durability (persisted queues/outcomes across switchboard restarts), Antigravity native resume.

## 13. Open decisions

1. **Identity** — per-system path `/mcp/mainframe`, `/mcp/omnibook` (recommended) vs one URL + header?
2. **`ask_agent` defaults** — `wait=true`, `timeout_s=600`, `delivery="steer"`.
3. **Threads** — one persistent DM per ordered pair (recommended).
4. **Async ping** — wake the caller's origin session with a synthetic notification (recommended) or inbox only?
5. **Auth v0** — open on tailnet, or token in the URL path from day one?
6. **Registration credential** — the new agent hands over its OpenCode service password (read via
   `opencode service get password`, sent over Tailscale, stored in the registry) — OK for v0? Later: scoped
   tokens. And `opencode_url`: given explicitly, or auto-probed from the caller's tailnet IP + default port?
