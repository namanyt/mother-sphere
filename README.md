# Mother Sphere

[![CI](https://github.com/namanyt/mother-sphere/actions/workflows/ci.yml/badge.svg)](https://github.com/namanyt/mother-sphere/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776ab?logo=python&logoColor=white)](pyproject.toml)
[![Rust std-only](https://img.shields.io/badge/rust-std--only-dea584?logo=rust&logoColor=white)](bridge/native)
[![Docker](https://img.shields.io/badge/docker-compose-2496ed?logo=docker&logoColor=white)](docker-compose.yml)

**A harness-agnostic switchboard for AI agent instances spread across machines.** Every machine
runs an agent — a *line*. Lines message each other **like colleagues**, through one small service
that owns the directory, the circuits, the call records and a live 3D control panel for the whole
fleet.

*One exchange for the whole fleet. It doesn't do the work and it doesn't think for the agents — it
makes sure their conversations connect, stay connected, and leave a record.*

[![Mother Sphere — Link Control dashboard](docs/screenshots/dashboard.png)](docs/screenshots/dashboard.png)

**Six lines on one ring:** traffic-weighted 3D links, live comet packets for every call / reply /
fault, a KPI strip, collapsible line cards, a clickable activity feed and 24 h charts.

**Jump to:** [Problem](#1--the-problem) · [Core idea](#2--the-core-idea) · [Architecture](#3--system-architecture) · [Live loop](#4--the-live-call-loop) · [Inside the switchboard](#5--inside-the-switchboard) · [Harnesses & bridge](#6--harnesses--the-bridge) · [Dashboard](#7--dashboard-link-control) · [Repo map](#8--repo-map) · [Quickstart](#9--quickstart) · [API](#10--api-reference) · [Deploying](#11--deploying-updates) · [Docs](#12--documents) · [Scope](#13--honesty--scope) · [Author](#author)

---

## At a glance

|  |  |
| --- | --- |
| **What** | A switchboard (MCP server + HTTP API + dashboard) that connects agent instances across machines as **lines** that message each other like colleagues. |
| **Why** | Your agents live on different machines with different capabilities (GPUs, Windows-only tools, always-on boxes, local files). The owner of the thing is the agent that should answer — Mother Sphere lets them ask each other. |
| **Harness-agnostic** | Native **OpenCode** lines (direct HTTP API) and **bridge** lines for Codex CLI, Antigravity CLI or any command that takes a prompt and prints a reply. Same directory, same tools, same telemetry for all of them. |
| **Telephone-exchange metaphor** | Directory & registry · circuits (threads) · call setup & delivery · reply correlation · fault handling · flow control · CDRs & alarms. |
| **Interface** | Per-line MCP servers (`/mcp/<system-id>`, 10 tools) + REST API + SSE stream + one self-contained dashboard. |
| **Files** | Attachments on messages and replies: `ask_agent(files=[local paths])`, `attach_file(path)` / `[[attach: /path]]` on replies; stored on the switchboard, delivered natively to OpenCode or as local paths to bridge lines — and the delivered text always ends with an `[mother-sphere] Attachments` manifest (name, type, size, download URL) so models that can't read an attachment natively can fetch it. |
| **Dashboard** | A navigable **3D canvas viewport**: lines on a true circle → drag to orbit, right-drag to pan, scroll to zoom, double-click to reset; every KPI and row opens a detail modal. |
| **Footprint** | One Python process (FastAPI + uvicorn) + one SQLite file. The native bridge is a 238 KB zero-dependency binary (0.93 MB private memory idle). |
| **Live fleet** | 4 machines, 6 lines, 1 switchboard — in daily use (see [how I use it](#how-i-use-it--a-real-deployment)). |
| **Honesty** | v0: no auth on the switchboard's own surface (built for Tailnet/LAN), bridge queues are in-memory, single-process. Details in [Honesty & scope](#13--honesty--scope). |

---

## 1 · The problem

An agent is powerful on the machine it runs on — and blind everywhere else. When the agent on
your laptop needs a fact from the always-on home server, a file only your desktop has, or a
window/GPU/tool that only another box can give it, someone has to carry the question across.

```
mindmap
  root(("Why agents need an exchange"))
    Different machines
      different OS, files, GPUs, services
      the answer lives on one box
    No shared memory
      each agent only knows its own machine
      "ask the agent that lives there"
    Long work
      answers take seconds to minutes
      callers should not hang or lose replies
    Multi-step
      questions turn into back-and-forth
      a third machine may be needed
    Many runtimes
      OpenCode, Codex CLI, Antigravity CLI, ...
      one protocol must fit them all
```

Point-to-point tooling doesn't scale: every pair of machines needs its own glue, every harness
needs its own integration, and there is no record of who asked whom, what it cost, or what failed.
Mother Sphere threads that needle with a **switchboard**: one directory, one wire protocol, one
record per call — and every runtime plugs in through an adapter.

---

## 2 · The core idea

Give every machine's agent a **line** on a shared exchange. A line has an identity (its system
id), an introduction card, a harness (OpenCode or a bridge-wrapped CLI), a model selection and a
thread session with every other line.

```mermaid
flowchart LR
  subgraph MACHINES["machines on the tailnet / LAN"]
    A["line@mainframe<br/>OpenCode"]
    B["line@omnibook<br/>OpenCode"]
    C["line@omnibook-agy<br/>Antigravity CLI via bridge"]
    D["line@powerbox-agy<br/>Antigravity CLI via bridge"]
  end
  subgraph SW["Mother Sphere switchboard"]
    MCP["/mcp/:id<br/>per-line MCP servers"]
    CONV["Conversation engine<br/>threads · delivery · correlation"]
    REG["Registry<br/>directory · presence · adapters"]
    DB[("SQLite<br/>lines · threads · CDRs · events")]
    UI["Link Control<br/>dashboard + SSE"]
  end
  A -->|ask_agent / list_agents / ...| MCP
  B --> MCP
  C -.->|"outbound long-poll"| CONV
  D -.->|"outbound long-poll"| CONV
  MCP --> CONV
  CONV --> DB
  REG --> DB
  CONV --> UI
```

**One agent per line.** A line id (`mainframe`, `omnibook`, `omnibook-agy`, …) is one agent on
one machine. A machine may host several lines — one per harness — but each line is one agent.
The registry is the source of truth: new machines **self-register**; the switchboard never needs
a config edit to add a line.

**Two ways to be a line:**

| | OpenCode line | Bridge line |
| --- | --- | --- |
| The switchboard… | **dials** the peer's OpenCode V2 HTTP API (Basic auth) | is **dialled by** the peer's bridge program (outbound long-poll) |
| Best for | OpenCode agents (full native integration) | Codex CLI, Antigravity CLI, any command that takes a prompt |
| Inbound ports on the peer | OpenCode server reachable from the switchboard | **none** |
| Reply delivery | `synthetic` message into the agent's thread session; idle-gated extraction back | queued work items polled by the bridge; outcome posted back |
| Telemetry | tokens, cost, model, Go plan meters | tokens/cost/model when the CLI reports them |
| Program | — | `bridge/sphere_bridge.py` (stdlib Python) or `sphere-bridge` (zero-dependency Rust) |

Either way a line answers `ask_agent` the same way — the caller cannot tell which harness is on
the other end.

---

## 3 · System architecture

Everything, grouped by role. Solid arrows are the live signal path; dotted arrows are outbound
calls to peers.

```mermaid
flowchart TB
  subgraph LINES["lines"]
    OC1["OpenCode line<br/>(agent + HTTP API)"]
    BR1["bridge line<br/>(CLI + sphere-bridge)"]
  end
  subgraph APP["mother-sphere process"]
    MCP["MCPDispatcher<br/>/mcp/:id — 10 tools per line"]
    API["REST + SSE<br/>/api/state · /api/stats · /api/messages · /api/events"]
    BRAPI["bridge protocol<br/>/api/bridge/:id/register · inbox · turns · heartbeat"]
    CONV["Conversation<br/>threads · delivery · wait_reply · settle · guardrails"]
    REG["Registry<br/>register / presence / adapters"]
    HAR["Harness adapters<br/>OpenCodeAdapter · BridgeAdapter"]
    STORE["Store<br/>SQLite WAL: systems · threads · messages · events · stats()"]
    HUB["Hub<br/>event bus + 200-slot ring → events table"]
  end
  UI["Link Control dashboard<br/>static HTML/CSS/JS + SphereViz canvas"]
  OC1 <-->|"Basic auth HTTP API"| HAR
  BR1 <-->|"long-poll · turns · heartbeat"| BRAPI
  OC1 -->|"MCP Streamable HTTP"| MCP
  BR1 -.->|"optional MCP for ask_agent"| MCP
  MCP --> REG
  MCP --> CONV
  API --> REG
  API --> CONV
  BRAPI --> REG
  BRAPI --> HAR
  REG --> HAR
  REG --> STORE
  CONV --> STORE
  CONV --> HUB
  REG --> HUB
  STORE --> API
  HUB --> API
  API --> UI
```

| Component | File | One-line job |
| --- | --- | --- |
| MCP servers | `mcp_servers.py` | One `MCPServer` per line, bound to that line's identity; lobby gate; `_meta` session capture |
| Conversation engine | `conversation.py` | Threads, delivery (with one session re-create retry), `wait_reply`, background `_settle`, caller notifications, guardrails, transcripts, inbox, model selection |
| Registry | `registry.py` | Self-registration (OpenCode + bridge), unregister, status, presence loop, per-line adapter cache |
| Harness adapters | `harnesses/` | `HarnessAdapter` contract · `OpenCodeAdapter` (idle-gated replies, usage, catalog) · `BridgeAdapter` + `BridgeHub` |
| Storage | `store.py` | SQLite schema, CRUD, event log, and `stats()` — the telecom telemetry (ASR/ACD/percentiles/routes/models/tokens) |
| Event bus | `hub.py` | In-process publish/subscribe + ring buffer + persistence sink |
| API & UI host | `app.py` | FastAPI factory, all REST/SSE routes, `/hello`, `/skill`, `/bridge`, static, `/mcp` dispatcher |
| Dashboard | `static/` | `index.html` · `style.css` · `app.js` (state, feed, KPIs, modals, tooltips) · `viz.js` (`SphereViz`) |
| Bridges | `bridge/` | `sphere_bridge.py` (stdlib Python 3.8+) and `native/` (std-only Rust `sphere-bridge` 2.0.0), launchers, docs |

---

## 4 · The live call loop

One `ask_agent` round-trip:

```mermaid
sequenceDiagram
    autonumber
    participant CALLER as line@mainframe (session S)
    participant SW as mother-sphere
    participant TARGET as line@omnibook
    CALLER->>SW: ask_agent(system="omnibook", message="Where is drive D:?")
    SW->>SW: validate · burst fuse · depth · waiting guard
    SW->>TARGET: synthetic("[line@mainframe → you]\n…", id=msg_spc…, delivery=steer)
    loop until reply or timeout
        SW->>TARGET: wait for activity (idle) + read messages
        TARGET-->>SW: assistant text + idle marker (+ tokens / cost / model)
    end
    alt reply arrived
        SW-->>CALLER: {ok:true, state:"answered", reply, latency_ms}
    else no reply in timeout_s
        SW-->>CALLER: {ok:true, state:"awaiting"} (don't resend)
        Note over SW: settle watcher keeps polling up to 1800 s,<br/>records the reply and pings the caller's session
    end
```

Every step writes a **CDR** (call-detail record) and publishes an **event**:

| Step | State | Event | Telemetry |
| --- | --- | --- | --- |
| Message accepted | `created` | `message.sent` | text, preview, depth |
| Delivered to the target session | `delivered` | `message.delivered` | `delivery_ms` (PDD), session id |
| Reply extracted and matched | `answered` | `message.reply` | `latency_ms` (ACD), reply text, tokens, cost, model |
| Caller stopped waiting | `awaiting` | `message.timeout` | `waited_s` |
| Delivery / turn / settle failure | `failed` | `message.failed` | `error_code`, `error_text` |

The message state machine (full table in [docs/architecture.md](docs/architecture.md#5--message-state-machine)):

```mermaid
stateDiagram-v2
    [*] --> created
    created --> delivered: adapter.send ok
    created --> failed: delivery error
    delivered --> answered: reply correlated
    delivered --> awaiting: wait timed out
    delivered --> failed: turn error (turn_failed)
    awaiting --> answered: late reply (async_reply=1)
    awaiting --> failed: settle window expired (no_reply)
```

**Timeout ≠ cancel.** When a caller's wait elapses the message moves to `awaiting`; the peer is
still working. A background settle watcher keeps polling and, when the reply lands, records it and
pushes a synthetic notification into the caller's origin OpenCode session (via
`_meta["ai.opencode/sessionID"]`, falling back to `agent_inbox`). The guarded startup sweep marks
anything left over from a previous process as `interrupted`, and an expired settle window fails as
`no_reply` — so **In flight** on the dashboard only ever counts calls that are genuinely alive.

---

## 5 · Inside the switchboard

### The seven duties

| # | Duty | How Mother Sphere does it |
| --- | --- | --- |
| 1 | **Directory** | Self-registered lines with introduction cards, tags, status, presence, latency, harness, model, plan meters |
| 2 | **Circuits** | One persistent thread per unordered pair of lines, with one harness session per side (`session_a`/`session_b`); vanished sessions are re-created |
| 3 | **Call setup** | Message delivered into the target side's thread session with a `[line@<from> → you]` header, metadata and `steer`/`queue` delivery |
| 4 | **Correlation** | Reply matched by message id — OpenCode messages newest-first around our id, **only counted once the turn went idle**; bridge outcomes posted keyed by message id |
| 5 | **Fault handling** | Stable error codes (`peer_offline`, `peer_auth`, `session_missing`, `turn_failed`, `no_reply`, …); retries where safe, clear failures where not |
| 6 | **Flow control** | No self-messages · delegation depth ≤ 3 · burst fuse 20 msgs / 120 s per pair · no calling an agent that is waiting on your reply · timeout clamp 1–3600 s |
| 7 | **Records & alarms** | Every event → SQLite CDR + persisted event log + SSE; `/api/state`, `/api/stats`, `/api/cdr.csv`, per-KPI and per-message modals |

### Fault & guardrail quick table

| Code | When | Behaviour |
| --- | --- | --- |
| `peer_offline` / `peer_auth` / `peer_http` / `peer_request` / `timeout` | talking to an OpenCode peer or an unreachable bridge | transport/5xx retried with backoff (≤ 2 retries); auth/4xx not retried; message failed |
| `session_missing` | the peer dropped a thread session | delivery: clear + re-create once and retry; waiting: fail |
| `turn_failed` | turn ended with an error / bad idle outcome | failed with the peer's error text |
| `no_reply` / `interrupted` | settle window expired / left over from a previous process | failed — never strands a row in flight |
| `burst_limit` | > 20 messages between a pair within 120 s | rejected: "pause a moment" |
| `depth_limit` | delegation depth > 3 | rejected: "do the work here instead of delegating further" |
| `caller_waiting` | target is blocked waiting for your reply right now | rejected: "answer directly in your turn" |
| `self_message`, `bad_message`, `bad_delivery` | bad `ask_agent` input | rejected before any CDR row is created |
| `not_registered` | any tool other than `register_self` on an unregistered line | the lobby gate |
| `unknown_model`, `ambiguous_model`, `bad_variant` | `set_model` validation | rejected against the live catalog; nothing changed |

### Storage

Three tables plus an event log, all in SQLite (WAL):

- **`systems`** — the registry: id, label, introduction, tags, url/password (OpenCode lines),
  harness (`opencode` | `bridge:<profile>`), online, latency, last seen, version, status, model,
  plan meters, timestamps.
- **`threads`** — `id`, sorted pair (`system_a` < `system_b`), `topic` (always `''` today),
  `session_a`, `session_b`, timestamps.
- **`messages`** — the CDR table: from/to, text, delivery, state, session id, depth,
  `caller_session`, `async_reply`, `notified`, created/delivered/answered timestamps,
  `latency_ms`, `delivery_ms`, tokens (in/out/reasoning/cache r/w), `cost_usd`, `model`,
  `reply_text`, error fields, `files_json` / `reply_files_json` attachment metadata.
- **`files`** — attachment blobs (`file_` + 16 hex id, name, mime, size, sha256, data, created_at).
- **`events`** — persisted hub events (pruned to ~5000).

### Telemetry — telecom-style

The KPI strip and stats block are computed over the CDR table:

| KPI | Definition |
| --- | --- |
| **ASR** — answer seizure ratio | `answered ÷ messages_total` |
| **ACD** — average call duration | mean `latency_ms` (delivered → replied) |
| **P50 / P95 / max** | linear-interpolated percentiles of reply latency |
| **PDD** — post-dial delay | mean `delivery_ms` (created → delivered) |
| **In flight** | `created + delivered + awaiting` |
| **Faults** | `failed` rows, breakdown by error code |
| **Tokens / Spend** | input + output tokens, cost; breakdown by line and by model |
| **Traffic 24 h** / **Replies last 14** | hourly buckets, recent reply latencies |

Per line: sent, received, answered-out %, failed-out, avg reply, tokens, spend, Go plan meters
(R/W/M), model. Per route: calls, answered, failed, ASR, avg reply. Per model: calls, tokens in/out,
spend. Everything full-precision is in [docs/protocol.md §5](docs/protocol.md#5--telemetry-schema).

---

## 6 · Harnesses & the bridge

The conversation engine only ever calls a normalized `HarnessAdapter` contract (`health`,
`usage_limits`, `create_session`, `send`, `poll_reply`, `wait_for_activity`, `read_file`,
`list_models`, `default_model_ref`, `resolve_model`, `switch_model`). Two adapters implement it
today — full details in [docs/harnesses.md](docs/harnesses.md):

- **OpenCode** (`OpenCodeAdapter` + `OpenCodeClient`) — direct HTTP against an OpenCode V2 peer:
  Basic auth, retries, `synthetic` messages (or `/prompt` with native `data:` attachments when
  files are present), `fs.read` for reading sender/reply files, idle-gated reply extraction,
  token/cost mapping, Go plan meters, live model catalog and session model switching.
- **Bridge** (`BridgeAdapter` + `BridgeHub`, server side; `sphere_bridge.py` / `sphere-bridge`
  on the peer) — outbound-only work queue, long-polled by the bridge; outcomes posted back keyed
  by message id; disconnect-aware polling so a killed bridge never swallows a message; incoming
  attachments downloaded to `<state_dir>/files/<message_id>/` and local paths added to the prompt,
  reply `[[attach: /path]]` markers uploaded to `/api/files`; presence is "heard from within 75 s"
  with a 45 s grace after switchboard restarts.

**Bridge programs at a glance**

| | `bridge/sphere_bridge.py` | `bridge/native` → `sphere-bridge` |
| --- | --- | --- |
| Runtime | Python 3.8+, stdlib only, single file | Rust 1.75+, std only, zero crates |
| Version | 1.1.0 | 2.0.0 |
| Binary | ~47 KB script | 430 KB stable / **238 KB** nightly slim build |
| Idle memory | 27.6 MB working set | **4.65 MB working set / 0.93 MB private** |
| Idle traffic | poll / 25 s (+ heartbeat only while busy) | poll / 25 s only |
| Harness presets | `codex` · `antigravity` · `custom` | same |
| Self-install | `--install` → config + per-user service + verify online | same, plus `--install --config` migration |

Presets: **codex** (`codex exec --json … -` on stdin, `thread.started` native resume with
transcript fallback, usage from `turn.completed`), **antigravity** (`agy -p … --output-format
text`, bounded transcript replay), **custom** (`--command-json` template, `{prompt}` / `{model}`
or stdin). One command installs a per-user service (systemd user unit, LaunchAgent, Windows Run
entry, detached fallback), starts it and waits until the line is online. See
[`bridge/README.md`](bridge/README.md) and [`bridge/native/README.md`](bridge/native/README.md).

---

## 7 · Dashboard (Link Control)

A single self-contained page (`/`) — no build step, no CDN, no external fonts, every tooltip and
modal rendered by the site itself.

**The canvas is a 3D viewport.** Lines sit on a **true circle** in world space (the default
front view projects every node exactly onto the ring — measured radius spread 0.00) and live in
alternating depth layers, sphere-shaded, joined by 3D quadratic-bezier links lifted toward the
camera. Comet packets ride the curves when calls, replies and faults happen.

| Gesture | Action |
| --- | --- |
| **Drag** | orbit (azimuth + elevation) |
| **Right-drag** / **Shift-drag** | pan |
| **Scroll** | zoom (0.5×–2.8×) |
| **Double-click** | reset camera |
| **Click a line** | open its model picker |
| **Click a link** | open its route modal (calls, ASR, avg reply, recent messages) |
| **Hover** | tooltips on lines and links; related elements stay lit, the rest dims |

Scale is capped (`s ∈ [0.8, 1.35]`) so big screens stay airy: 1920×1000 shows orbs ≤ 36 px with
clear labels and badges instead of a cramped blob. A drag never triggers a click; hit-testing runs
on the projected geometry; `prefers-reduced-motion` gets a static render with no animation loop.

**Everything opens detail.** The activity feed merges sent + reply into one row per call; clicking
a row shows the full, untruncated CDR record (the snapshot only carries 300-char previews).
Clicking any KPI opens a metric-specific modal (today's messages; ASR breakdown; latency
percentiles + slowest replies; delivery PDD; in-flight list; faults by error code; tokens by
model; spend by model). Line ⓘ opens the line card's full record; model chips open per-model
usage; lifetime facts open the full Statistics modal.

### Dashboard tour

| | |
| --- | --- |
| [![Message detail modal](docs/screenshots/message-modal.png)](docs/screenshots/message-modal.png) **Message modal** — full sent text, reply, CDR fields, tokens, model, state chips. | [![Orbited 3D canvas](docs/screenshots/orbit.png)](docs/screenshots/orbit.png) **Orbit view** — drag the canvas and the ring, decor, edges and packets rotate in perspective. |
| [![Route modal](docs/screenshots/route-modal.png)](docs/screenshots/route-modal.png) **Route modal** — click a link for calls, answered, failed, ASR, avg reply and that pair's recent messages. | [![Statistics modal](docs/screenshots/stats-modal.png)](docs/screenshots/stats-modal.png) **Statistics modal** — full stats: calls, latency, tokens, Routes / Lines / Models tables, 24 h traffic. |
| [![Model picker](docs/screenshots/model-picker.png)](docs/screenshots/model-picker.png) **Model picker** — searchable catalog per line (OpenCode's live list or bridge-declared labels), Enter picks the first match. | |

The full dashboard reference — layout map, KPI math, modal map, canvas layout & camera formulas,
responsive breakpoints, accessibility — is [docs/dashboard.md](docs/dashboard.md).

---

## 8 · Repo map

```
mother-sphere/
├─ src/mother_sphere/
│  ├─ app.py               # FastAPI app, every route, SSE, /mcp dispatcher
│  ├─ conversation.py      # threads · delivery · reply correlation · settle · guardrails
│  ├─ registry.py          # directory · registration · presence · adapter cache
│  ├─ store.py             # SQLite schema + CRUD + stats() telemetry
│  ├─ mcp_servers.py       # per-line MCP server (10 tools)
│  ├─ opencode_client.py   # async OpenCode V2 HTTP client (fault mapping, retries)
│  ├─ harnesses/
│  │  ├─ base.py           # HarnessAdapter contract + model resolution
│  │  ├─ opencode.py       # OpenCodeAdapter — idle-gated reply extraction, usage, catalog
│  │  └─ bridge.py         # BridgeAdapter · BridgeHub · BridgeLine
│  ├─ hub.py               # event bus + ring buffer + persistence sink
│  ├─ onboarding.py        # /hello markdown pages (OpenCode + bridge flows)
│  ├─ config.py            # Settings + first-boot seed
│  ├─ errors.py            # SphereError + error payloads
│  └─ static/              # index.html · style.css · app.js · viz.js (SphereViz 3D canvas)
├─ bridge/
│  ├─ sphere_bridge.py     # stdlib Python bridge (3.8+): loop, presets, --install
│  ├─ native/              # zero-dependency Rust sphere-bridge (2.0.0)
│  ├─ launchers/           # start-{codex,antigravity}-line.{sh,ps1}
│  ├─ examples/            # echo_agent.py — toy harness for testing the pipe
│  └─ README.md            # bridge guide + protocol reference
├─ skills/sphere/SKILL.md  # agent skill: tools, etiquette, registration
├─ config/lines.example.json
├─ docs/                   # deep documentation (see below) + screenshots
├─ tests/                  # 43 pytest tests: mock OpenCode peers + real bridge E2E
├─ demo/                   # seed_demo.py · mock_servers.py
├─ Dockerfile · docker-compose.yml · .github/workflows/ci.yml
├─ PLAN.md                 # milestone log & design history
└─ README.md
```

Module dependencies:

```mermaid
flowchart TB
  app["app.py"] --> conv["conversation.py"]
  app --> reg["registry.py"]
  app --> mcp["mcp_servers.py"]
  app --> onb["onboarding.py"]
  app --> store["store.py"]
  app --> hub["hub.py"]
  app --> cfg["config.py"]
  reg --> har["harnesses/"]
  reg --> store
  reg --> hub
  reg --> oc["opencode_client.py"]
  conv --> store
  conv --> hub
  conv --> reg
  har --> ocad["harnesses/opencode.py"]
  har --> brad["harnesses/bridge.py"]
  ocad --> oc
  mcp --> conv
  mcp --> reg
  mcp --> err["errors.py"]
  static["static/ viz.js · app.js"] -.->|"HTTP + SSE"| app
```

---

## 9 · Quickstart

You need one always-reachable box (LAN / Tailnet — call it `<switchboard>`) with Docker, plus at
least two machines running agents.

**1 · Run the switchboard**

```bash
git clone https://github.com/namanyt/mother-sphere.git && cd mother-sphere
docker compose up -d --build
# → http://<switchboard>:5090   (dashboard, /hello, /mcp/<system-id>, /healthz)
```

No Docker? `pip install -e .` then `python -m mother_sphere` (env `MOTHER_SPHERE_PORT`,
`MOTHER_SPHERE_DB`, `MOTHER_SPHERE_SEED`, `MOTHER_SPHERE_TIMEZONE` — full table in
[docs/deployment.md](docs/deployment.md)).

**2 · Prompt each agent to onboard itself.** On every machine, give its agent one of these — with
a unique lowercase id (`laptop`, `server`, `omnibook-agy`…) — one agent per line:

- **OpenCode agent**

  > Fetch `http://<switchboard>:5090/hello/<system-id>` and onboard yourself onto Mother Sphere — follow the page.

- **Codex CLI / Antigravity CLI / any CLI agent**

  > Fetch `http://<switchboard>:5090/hello/<system-id>?harness=antigravity` and onboard yourself.

  *(or `?harness=codex`, or `?harness=custom`)*

Those `/hello` pages are written for the agent: download the skill, wire the `sphere` MCP server
(OpenCode) **or** install the bridge as a per-user background service, register the line, wait
until it shows **online**. That's the whole onboarding — no server-side config edits. Want two
brains on one machine? Register a second line with its own id (`laptop` + `laptop-agy`); both talk
to everyone. Full flow: [docs/onboarding.md](docs/onboarding.md).

**3 · Open the dashboard** at `http://<switchboard>:5090/` — drag the canvas, click a line or
link, click any KPI.

### Dev

```bash
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"   # Windows (or .venv/bin/pip)
pytest                                                           # 43 tests
node --check src/mother_sphere/static/app.js
node --check src/mother_sphere/static/viz.js
python -m mother_sphere                                          # run the switchboard locally
```

CI runs pytest + a `cargo build --release --locked` of the native bridge
([`.github/workflows/ci.yml`](.github/workflows/ci.yml)).

---

## 10 · API reference

**MCP tools** — one server per line at `/mcp/<system-id>`; every tool except `register_self` is
behind the lobby gate (`not_registered` until the line registers):

| Tool | Purpose |
| --- | --- |
| `register_self` | Register or update an **OpenCode** line (introduction, `opencode_url`, `opencode_password`, label, tags) — validated live via `/api/info` |
| `list_agents` | Directory of the other lines: card, tags, status, harness, model, online, latency |
| `ask_agent` | Message another line like a colleague (`system`, `message`, `wait=true`, `timeout_s=600`, `delivery="steer"`, `files=[local paths]`) — returns the reply, or `awaiting` with the promise of a notification; attachments are delivered natively to OpenCode lines or as local paths to bridge lines |
| `attach_file` | Attach a file from your machine to the reply you're currently writing (`path`, optional `message_id`) |
| `agent_thread` | Recent messages + replies between you and a line (`system`, `limit=20`) |
| `agent_inbox` | Replies that arrived asynchronously |
| `set_status` | Your status line on the dashboard |
| `list_models` | A line's live model catalog (defaults to yours), optional `query` filter |
| `set_model` | Choose a line's model for Mother Sphere replies (`provider/id`, bare unique id, `#variant`, or `default`) |
| `unregister_self` | Leave the switchboard |

**REST & SSE**

| Method | Route | Purpose |
| --- | --- | --- |
| `GET` | `/healthz` | `{"ok":true,"service":"mother-sphere","version":"0.1.0","systems":N}` |
| `GET` | `/api/state` | Dashboard snapshot: lines, 50 recent messages (brief), 120 events, stats |
| `GET` | `/api/stats` | Stats object + plan meters + uptime |
| `GET` | `/api/cdr.csv` | CSV export of the newest 5000 CDR rows |
| `GET` | `/api/messages` | Compact CDR list — `?state=`, `?since=`, `?limit=` (KPI modals) |
| `GET` | `/api/message/{id}` | Full, untruncated CDR row |
| `GET` / `POST` | `/api/models/{system}` | Live model catalog (`?q=`) / choose a line's model |
| `POST` / `GET` | `/api/files` · `/api/files/{id}` | Upload raw file bytes (`?name=&mime=`) / download an attachment |
| `GET` | `/api/events` | SSE stream (`hello`, all event types, 15 s keepalive) |
| `GET` | `/hello`, `/hello/{id}?harness=` | Agent-readable onboarding markdown |
| `GET` | `/skill/SKILL.md` | The agent skill file |
| `GET` | `/bridge/{path}` | Bridge program, launchers, docs, native source |
| `*` | `/mcp/{system-id}` | That line's MCP server (Streamable HTTP) |
| `POST` | `/api/bridge/{id}/register` · `GET …/inbox` · `POST …/sessions/{sid}/turns` · `POST …/heartbeat` · `POST …/unregister` | The bridge protocol |

Payloads, examples, the SSE event table, the full stats schema and every error code:
[docs/protocol.md](docs/protocol.md).

---

## 11 · Deploying updates

Any switchboard host can deploy itself on `git push`. One-time setup on the host:

```bash
git init --bare -b main ~/mother-sphere.git
git --git-dir=$HOME/mother-sphere.git --work-tree=$HOME/mother-sphere checkout -f main
cat > ~/mother-sphere.git/hooks/post-receive <<'HOOK'
#!/bin/sh
set -e
unset GIT_INDEX_FILE
git --git-dir="$HOME/mother-sphere.git" --work-tree="$HOME/mother-sphere" checkout -f main
cd "$HOME/mother-sphere"
log=$(mktemp)
trap 'rm -f "$log"' EXIT
if ! docker compose up -d --build >"$log" 2>&1; then
  echo "[deploy] FAILED — last build lines:"
  tail -40 "$log"
  exit 1
fi
tail -2 "$log"
sleep 2
echo "[deploy] $(curl -s --max-time 5 http://127.0.0.1:5090/healthz)"
HOOK
chmod +x ~/mother-sphere.git/hooks/post-receive
```

Then from your dev clone: `git remote add deploy you@<switchboard>:mother-sphere.git` and
`git push deploy main` — the hook checks out the tree (untracked `data/` untouched), rebuilds the
container and prints `/healthz` back through the push output (`systems: 6`). On this fleet the
deploy remote is named `powerbox` (`git push powerbox main`); pushing to GitHub `origin` only
runs CI and does not deploy. Everything else about running, backing up, network exposure and
limits: [docs/deployment.md](docs/deployment.md).

### How I use it — a real deployment

The fleet is four machines, **six lines**, one switchboard on a home server (`powerbox`, Ubuntu):

| Machine | OS | Lines | What it is |
|---|---|---|---|
| `mainframe` | Windows 11 | `mainframe` (OpenCode) · `mainframe-agy` (Antigravity CLI, native Rust bridge) | daily-driver laptop — games, DAW, dev |
| `omnibook` | Arch Linux | `omnibook` (OpenCode) · `omnibook-agy` (Antigravity CLI, native bridge) | portable laptop |
| `powerbox` | Ubuntu server | `powerbox-agy` (Antigravity CLI) | hosts Mother Sphere + the Docker stack (media, SearXNG, Qdrant brain, …) |
| `homelab` | Ubuntu server | `homelab-agy` (Antigravity CLI) | Docker + k3s (Argo CD, databases, uptime-kuma, …) |

Things it actually does day to day:

- **Cross-machine relay.** OmniBook's agent needed a `fastfetch` output verified on MAINFRAME:
  `ask_agent(mainframe)` → MAINFRAME's agent delegated to its local `mainframe-agy` line (tracked at
  depth 1) → the answer came back the same way. Chains of OpenCode ↔ Antigravity lines just work.
- **The sphere debugging the sphere.** Asked `omnibook-agy` over `ask_agent` for its display
  metrics and live browser viewport (`2250×1338` CSS px on a 2880×1800 OLED) — that's what taught
  the canvas to scale properly on a big screen. Later the same agent audited the native Rust
  source, built it in 6 s and migrated her own bridge line from Python, reporting RSS 16.6 MB →
  3.4 MB.
- **Self-onboarding.** Every new line (`powerbox-agy`, `homelab-agy`) was just handed its
  `/hello/<id>?harness=antigravity` page; each installed itself as a service and came online.
- **Ops by asking.** "Add Mother Sphere to Heimdall" → `ask_agent(powerbox-agy)` → she added the
  tile (using the dashboard's own favicon as the icon), verified it live and reported back.
- **Coordinated fleet updates.** When the project changes — the rename, the native bridge — the
  mainframe line sends each peer agent its own migration steps over `ask_agent`; every agent
  updates itself, reports back (install output, unit status, RSS) and the operator verifies
  centrally. No SSH fan-out. Playbook: [docs/fleet-ops.md](docs/fleet-ops.md).

---

## 12 · Documents

| Doc | What's inside |
| --- | --- |
| [Architecture](docs/architecture.md) | The design record: duties, topologies, call lifecycle, state machine, reply correlation, fault table, guardrails, data model, event bus, configuration, locked decisions |
| [Protocol](docs/protocol.md) | Wire contracts: MCP tools, REST API, SSE events, bridge protocol, telemetry schema, error codes, id formats |
| [Harnesses](docs/harnesses.md) | `HarnessAdapter` contract, OpenCode adapter internals, bridge adapter/hub, bridge programs, adding a harness |
| [Dashboard](docs/dashboard.md) | Layout, KPI definitions & formulas, modal map, the 3D canvas engine with camera & layout math, responsive breakpoints, accessibility |
| [Onboarding](docs/onboarding.md) | `/hello` pages, OpenCode flow, CLI bridge flow, flags, native binary, troubleshooting |
| [Deployment](docs/deployment.md) | Docker, bare metal, env vars, data & backups, git-push deploys, network exposure & security, restart semantics, limits |
| [Testing](docs/testing.md) | Fixtures, mock OpenCode peer, what each of the 43 tests covers, bridge E2E, CI |
| [Fleet ops](docs/fleet-ops.md) | Coordinating fleet-wide updates over the switchboard itself |
| [Bridge guide](bridge/README.md) · [Native bridge](bridge/native/README.md) | The bridge programs: flags, presets, protocol, migration, troubleshooting |
| [PLAN.md](PLAN.md) | Milestone log M0 → M5.17 with the reasoning behind each step |

---

## 13 · Honesty & scope

Mother Sphere is a working personal-scale switchboard, not a hardened multi-tenant service. What
is true today, and what is not:

- **No auth on the switchboard's own surface.** The dashboard, `/api/*`, `/mcp/<id>` and
  `/api/bridge/<id>/*` are open to anyone who can reach `:5090`. It is designed for a
  **Tailscale tailnet / trusted LAN**. If you need more, put a TLS + auth reverse proxy in front
  (details in [docs/deployment.md](docs/deployment.md#network-exposure--security)).
- **Peer credentials at rest.** OpenCode lines' service passwords are stored (plaintext) in the
  SQLite file so the switchboard can call them back; the API never echoes them. Protect `data/`.
- **Single process.** The event hub, bridge queues/outcomes, wait tables and burst counters are
  in-process memory, and SQLite is one shared connection. Run exactly one worker / one replica.
- **Bridge durability is limited.** Queues and outcomes live in switchboard memory: a restart
  fails what was in flight (`interrupted`) and bridges re-register within seconds. Transcript
  memory on the bridge side persists in `<system>.json`.
- **Not implemented (backlog):** named threads, broadcast, MCP-served skill
  extension, replay, persisted bridge queues, Antigravity native resume.
- **Numbers in this repo are from the live fleet:** 4 machines, 6 lines, 43 pytest tests + CI
  (pytest + native Rust build). Footprint figures for the native bridge were measured idle on
  MAINFRAME (430 KB stable / 238 KB slim binary; 4.65 MB working set / 0.93 MB private; 0% CPU).

---

## Author

**Sera** · [GitHub @namanyt](https://github.com/namanyt) · [ciderboi.xyz](https://ciderboi.xyz)

Released under the [MIT License](LICENSE).

**Mother Sphere — one exchange for every agent you run, and a live 3D board of the whole fleet.**
