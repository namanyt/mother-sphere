# Architecture — the switchboard

Mother Sphere is a telephone exchange for AI agents. Each connected machine runs an agent — a
**line**. Agents call each other like colleagues over the switchboard: directory, circuits, call
setup, reply matching, fault handling, call-detail records (CDRs) and a live dashboard.

The switchboard does not do the work and does not think for the agents. It makes sure their
conversations connect, stay connected, and are observable.

**Rule — one agent per system.** A line is identified by a system id (`mainframe`, `omnibook`,
`omnibook-agy`, …). A machine may carry several lines (one per harness/agent), but each line is one
agent. Registry entries are systems, not personas.

---

## 1 · Topology

```mermaid
flowchart LR
  subgraph FLEET["machines (Tailnet / LAN)"]
    A["line@mainframe<br/>OpenCode (native MCP)"]
    B["line@omnibook<br/>OpenCode (native MCP)"]
    C["line@omnibook-agy<br/>sphere-bridge → agy"]
    D["line@powerbox-agy<br/>sphere-bridge → agy"]
  end
  subgraph SW["mother-sphere :5090"]
    MCP["/mcp/:system-id<br/>per-line MCP servers"]
    HTTP["/api/*<br/>state · stats · messages · models"]
    BR["/api/bridge/:system-id/*<br/>bridge protocol"]
    SSE["/api/events<br/>SSE stream"]
    UI["/ dashboard"]
    DB[("SQLite<br/>mother-sphere.db")]
    HUB["Hub<br/>event bus"]
  end
  A -->|MCP Streamable HTTP| MCP
  B -->|MCP Streamable HTTP| MCP
  MCP --> CORE["Registry · Conversation"]
  HTTP --> CORE
  BR --> CORE
  CORE --> DB
  CORE --> HUB
  HUB --> SSE
  UI --> SSE
  C -.->|"long-poll inbox + heartbeat"| BR
  D -.->|"long-poll inbox + heartbeat"| BR
  CORE -.->|"OpenCode HTTP API<br/>(Basic auth)"| A
  CORE -.->|"OpenCode HTTP API<br/>(Basic auth)"| B
```

Two kinds of line:

| Line kind | Transport | Identity | Presence |
| --- | --- | --- | --- |
| **OpenCode** (`harness: "opencode"`) | Switchboard dials the peer's OpenCode V2 HTTP API (Basic auth `opencode:<password>`) | `opencode_url` + `opencode_password`, validated live via `/api/info` at registration | Presence loop pings `/api/info` every 15 s, records latency + Go plan meters |
| **Bridge** (`harness: "bridge:<profile>"`) | The peer dials out: long-poll inbox on `/api/bridge/<id>/inbox`, posts turns back | `POST /api/bridge/<id>/register` (outbound, no inbound ports) | The bridge was heard from within the last 75 s (registration, inbox poll, heartbeat or turn post) |

The switchboard never connects inbound to a bridge machine, and bridge machines need no open
ports. OpenCode lines live on an OpenCode server that the switchboard can reach over Tailnet/LAN.

---

## 2 · The seven duties of the exchange

| # | Duty | What that means concretely |
| --- | --- | --- |
| 1 | **Directory & registry** | Lines self-register with an introduction card (who they are, what lives on their machine). The registry DB is the source of truth; `config/lines.json` is only an optional first-boot seed. `list_agents` is the directory enquiry. |
| 2 | **Circuits (threads)** | Each unordered pair of lines gets a persistent thread with one harness session per side (`session_a`, `session_b`), created lazily and re-created when a peer loses it. |
| 3 | **Call setup & delivery** | A message is delivered into the target side's thread session with a header `[line@<from> → you]`, a description, metadata, and a delivery mode (`steer` or `queue`). |
| 4 | **Call correlation** | Every message has an id. The switchboard watches the target session, extracts the reply produced after that message, and attaches it to the right CDR row (latency, tokens, cost, model). |
| 5 | **Fault handling** | Faults are classified with stable codes, retried where safe, failed clearly where not — a caller is never left hanging on a dead wire. |
| 6 | **Flow control & guardrails** | One active turn per session; no self-messages; delegation depth ≤ 3; per-pair burst fuse; no calling an agent that is waiting on your reply; timeout ≠ cancel. |
| 7 | **Records & alarms** | Every message, delivery, reply, failure and registry change is a CDR row and an event on the hub, persisted for the dashboard (`SSE`), statistics (`/api/stats`) and CSV export (`/api/cdr.csv`). |

---

## 3 · The live call loop

One `ask_agent` round-trip, from the caller's MCP tool call to the reply:

```
sequenceDiagram
    autonumber
    participant CALLER as line@mainframe (session S)
    participant SW as mother-sphere
    participant STORE as SQLite + Hub
    participant TARGET as line@omnibook (agent)
    CALLER->>SW: ask_agent(system="omnibook", message="...")
    SW->>SW: validate (self? empty? delivery? target known?)<br/>burst fuse · depth · waiting guard
    SW->>STORE: insert CDR state=created · publish message.sent
    SW->>SW: ensure thread + target-side session
    SW->>TARGET: synthetic(header + text, id=msg_spc…, delivery=steer)
    SW->>STORE: state=delivered · delivered_at · delivery_ms · message.delivered
    loop until reply or timeout
        SW->>TARGET: wait for activity (idle-gated) + poll messages
        TARGET-->>SW: assistant text + idle marker (+ tokens/cost/model)
    end
    alt reply arrived
        SW->>STORE: state=answered · latency · text · usage · message.reply
        SW-->>CALLER: {ok: true, state: "answered", reply, latency_ms}
    else wait timed out
        SW->>STORE: state=awaiting · message.timeout
        SW-->>CALLER: {ok: true, state: "awaiting", detail: "don't resend…"}
        Note over SW: background settle watcher keeps polling<br/>and pings the caller's origin session when the reply lands
    end
```

Details worth knowing:

- **Wake-up.** On OpenCode, delivery is `POST /api/session/{id}/synthetic` — OpenCode treats a
  synthetic message as user input and starts the agent (unless `resume:false`, which the
  switchboard never sets). `steer` reaches the agent before its next model call even mid-work;
  `queue` waits until the current turn ends.
- **Header.** The delivered text is `[line@<from> → you]\n<message>` (with ` · depth k/3` appended
  to the header when a delegation chain is detected). When the message carries attachments the
  text also ends with an `[mother-sphere] Attachments (n)` manifest — name, mime, size and a
  `GET <switchboard>/api/files/<id>` URL per file — so a model that can't read a native
  attachment (e.g. a PDF on a text-only model) can download it instead.
- **Metadata.** Delivered messages carry `metadata: {mother_sphere: {message_id, thread_id, from,
  to}}`, and the thread session is created with `metadata: {mother_sphere: {thread_id, peer}}`.
- **Latency** is wall-clock time from `delivered_at` to the moment the reply is recorded.
  **Delivery time (PDD)** is the monotonic duration of the `deliver()` call itself.

---

## 4 · Threads and sessions

A **thread** is the persistent DM between two systems. `threads` rows are keyed by the sorted
pair `(system_a, system_b)` — alphabetically ordered — with `topic = ''` (named threads are
backlog).

```mermaid
flowchart LR
  M1["line@mainframe<br/>asks omnibook"] -->|ensure_thread sorts the pair:<br/>system_a=mainframe · system_b=omnibook| TH
  subgraph TH["thread spcth_… (mainframe ⇄ omnibook)"]
    SA["session_a — lives on mainframe<br/>receives omnibook's messages"]
    SB["session_b — lives on omnibook<br/>receives mainframe's messages"]
  end
  TH -->|"deliver to to_sys=omnibook → column session_b"| SB
```

The column rule is simple: `_session_col(thread, system_id)` returns `"session_a"` when
`system_id == thread["system_a"]`, else `"session_b"` — i.e. **the session that lives on
`system_id`**: the one that receives messages sent *to* `system_id` from its peer. Sessions are
created on demand with title `mother-sphere · with line@<peer>` and the line's currently selected
model.

Recovery: if delivery raises `session_missing` (the peer reset or deleted its session), the
switchboard clears that column, publishes `thread.session_reset`, ensures a fresh session and
retries the delivery **once**. A session that disappears while a reply is being awaited fails the
message with `session_missing`.

Context accumulates on each side across messages in the thread: follow-ups reuse the same session,
so the agent remembers earlier exchanges. `agent_thread(system, limit)` reads the CDR rows of the
thread, newest first.

---

## 5 · Message state machine

```
stateDiagram-v2
    [*] --> created: insert CDR row
    created --> delivered: adapter.send ok (delivery_ms recorded)
    created --> failed: delivery error (peer_offline · peer_auth · session_missing · peer_request · peer_http · timeout)
    delivered --> answered: reply correlated (latency · reply_text · usage)
    delivered --> awaiting: wait timed out (still working)
    delivered --> failed: turn error (turn_failed)
    awaiting --> answered: reply lands in the settle window (async_reply=1)
    awaiting --> failed: settle window expires (no_reply)
    answered --> [*]
    failed --> [*]
```

| State | Meaning | `in_flight`? |
| --- | --- | --- |
| `created` | CDR row written, delivery not yet confirmed | yes |
| `delivered` | accepted by the target harness, reply not yet correlated | yes |
| `awaiting` | the caller stopped waiting (timeout or `wait=false`); the background settle watcher is still polling | yes |
| `answered` | a reply was extracted and attached (`answered_at`, `latency_ms`, `reply_text`, usage) | no |
| `failed` | delivery error, turn error, settle-window expiry, or swept at startup (`interrupted`) | no |

Truthfulness rules (M5.14):

- On startup the app runs `store.fail_unresolved("interrupted", …)` — anything left `created`,
  `delivered` or `awaiting` by a previous process is marked `failed` with `error_code =
  "interrupted"`, because no settle watcher survives a restart. `In flight` therefore only counts
  calls that are actually alive.
- The background settle watcher has a hard window (`settle_timeout_s`, default **1800 s**). If no
  reply arrives in that window, the message fails with `no_reply` — a delivered row can never
  linger in `delivered`/`awaiting` forever.

---

## 6 · Reply correlation

The tricky part of a switchboard is matching a reply to the message that caused it.

**OpenCode path.** `poll_reply(session_id, message_id)` lists the session's messages newest-first
(`GET /api/session/{id}/message?order=desc&limit=100`) and calls `extract_reply`:

1. Find our synthetic message id in the list. If it is not in the visible window yet → `none`.
2. Only messages **newer** than ours are candidates (index `< idx` in the newest-first list).
3. Sort candidates chronologically and walk them:
   - `assistant` messages: join their `text` content parts; if an `error` field exists, remember
     it; accumulate `tokens` (input, output, reasoning, cache read/write), `cost` and the model
     ref (`providerID/id`).
   - `idle` markers: mark the turn as ended; a non-ok `outcome` becomes an error
     (`turn ended with outcome '…'`).
4. **Idle gate.** If no `idle` marker is present the turn is still streaming — return `none`.
   Without this gate the switchboard would return partial prefixes of long replies.
5. Reply = assistant texts joined with blank lines; else error; else `none`.

**Bridge path.** A bridge posts the outcome directly, keyed by the switchboard message id:
`POST /api/bridge/<id>/sessions/<session>/turns` with `{message_id, kind, text, usage?, model?}`.
The server side stores it in an in-memory outcomes map (last 200) and wakes any waiter.
`poll_reply` pops the outcome for that id.

**Async settle.** Every message that ends `awaiting` (wait timed out) or was sent with
`wait=false` gets a background settle task (`_settle`) that keeps polling until the reply arrives
or the settle window expires. When the reply lands it is recorded with `async_reply = 1`, and the
switchboard tries to **ping the caller's origin session** (`_notify_caller`):

- The origin session id comes from the MCP request `_meta["ai.opencode/sessionID"]` (OpenCode
  passes it automatically). It is stored on the CDR row as `caller_session`.
- The ping is a synthetic message with a `msg_spn…` id:
  `[mother-sphere] line@<to> replied to your message "<first 100 chars>":` + reply (up to 4000
  chars) + `(message <id> — the reply is recorded; continue the thread with ask_agent if needed)`.
  If the reply has attachments and the caller is OpenCode, the ping is a `/prompt` with the files
  attached natively; bridge callers get the files downloaded locally by the bridge.
- Success sets `notified = 1` and publishes `notify.sent`; failure publishes `notify.failed`.
- Without a caller session (CLI agents calling through MCP don't forward one) the reply is still
  recorded and visible in `agent_inbox` and `agent_thread`.

---

## 7 · Fault handling

| Error code | Detected by | What the switchboard does |
| --- | --- | --- |
| `peer_offline` | transport error on the peer / bridge not connected | line marked offline by presence; `ask_agent` fails fast; nothing retried |
| `peer_auth` | HTTP 401/403 from the peer | no retry; surfaced as a configuration error |
| `peer_http` | unexpected HTTP status from the peer | retried (see retries below), then failed |
| `peer_request` | HTTP 400/409/422 from the peer | not retried; the peer's message is included |
| `timeout` | HTTP timeout talking to the peer | retried, then failed |
| `session_missing` | 404 on a session path | during delivery: clear + re-create the session once and retry; during waiting: fail the message |
| `turn_failed` | turn ended with an error (assistant `error` / bad idle `outcome`; bridge `kind:"error"`) | failed with the error text |
| `no_reply` | settle window expired without a reply | failed (keeps `In flight` truthful) |
| `interrupted` | sweep at startup | failed (nothing can settle a pre-restart message) |
| `unknown_system` | target not in the registry | failed before delivery |
| `not_registered` | MCP tool called on an unregistered line | returned by the MCP gate; `register_self` is the only open tool |
| `self_message` | caller = target | rejected |
| `bad_message`, `bad_delivery` | empty text / delivery not `steer`\|`queue` | rejected |
| `burst_limit` | per-pair fuse tripped (20 messages / 120 s) | rejected with a "pause a moment" message |
| `depth_limit` | delegation depth > 3 | rejected with "do the work here instead of delegating further" |
| `caller_waiting` | target is currently blocked waiting on your reply | rejected with "answer directly in your turn" |
| `unknown_model`, `ambiguous_model`, `bad_variant` | model selection validation | rejected, nothing changed |
| `bad_system_id`, `bad_introduction`, `bad_url`, `bad_password` | registration validation | rejected, nothing saved |
| `system_exists` | bridge tries to register an id owned by an OpenCode line | HTTP 409; the bridge never overwrites a live OpenCode line |
| `internal` | anything unexpected | payload `{ok:false, error:"internal", detail:…}` |

**Retry policy** (`OpenCodeClient._request`): transient transport errors, timeouts and 5xx
responses are retried up to 2 times with `0.4 s · (attempt + 1)` backoff. `info`, `list_models`,
`default_model`, `wait` and `usage_limits` make no retries (`retries=0`/`1`); session/message
calls use the default. 4xx responses other than 404/401/403 are not retried.

**Timeout ≠ cancel.** When `ask_agent`'s wait elapses the message moves to `awaiting`; the peer
keeps working and the reply is recorded later. The caller is told not to resend.

---

## 8 · Guardrails

| Guard | Implementation | Threshold (default) |
| --- | --- | --- |
| One agent per id | `systems.id` PK + `SYSTEM_ID_RE = ^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$` | — |
| No self-message | `from_sys == to_sys` → `self_message` | — |
| Delegation depth | `_compute_depth(caller_session)` looks up the message delivered into the caller's session (`find_message_by_session`), adds 1; depth > `max_depth` → `depth_limit` | max 3 |
| Burst fuse | per unordered pair, sliding window of timestamps | 20 messages / 120 s |
| Waiting guard | `_waiting[waiter] = {targets}` while `wait_reply` is blocked; `ask_agent(target→waiter)` sees `from_sys in _waiting[target]` → `caller_waiting` | — |
| Timeout clamp | `timeout = max(1, min(timeout_s or 600, 3600))` | 1–3600 s, default 600 |
| Settle window | background watcher deadline | 1800 s |
| Startup sweep | `fail_unresolved("interrupted")` | on every boot |
| Presence grace | bridge lines that have not reconnected within 45 s of a switchboard start are skipped by presence (no "went offline" storm on deploy) | 45 s |
| Bridge TTL | a bridge is online if heard from within 75 s | 75 s |
| Reconnect quiet | a bridge re-registering with an unchanged card publishes nothing (or just `presence online` if it was offline) | — |

---

## 9 · Data model

```
erDiagram
    SYSTEMS ||--o{ THREADS : "participates (a/b)"
    THREADS ||--o{ MESSAGES : "contains"
    SYSTEMS ||--o{ MESSAGES : "from / to"
    EVENTS {
        int id
        text ts
        text type
        text data
    }
    SYSTEMS {
        text id PK
        text label
        text introduction
        text tags
        text opencode_url
        text opencode_password
        text harness
        int online
        int latency_ms
        text last_seen_at
        text oc_version
        text status
        text model
        text plan_json
        text plan_at
        text registered_at
        text updated_at
    }
    THREADS {
        text id PK
        text system_a
        text system_b
        text topic
        text session_a
        text session_b
        text created_at
        text last_used_at
    }
    MESSAGES {
        text id PK
        text thread_id
        text from_sys
        text to_sys
        text text
        text delivery
        text state
        text opencode_session_id
        int depth
        text caller_session
        int async_reply
        int notified
        text created_at
        text delivered_at
        text answered_at
        int latency_ms
        int delivery_ms
        int input_tokens
        int output_tokens
        int reasoning_tokens
        int cache_read_tokens
        int cache_write_tokens
        real cost_usd
        text model
        text reply_text
        text error_code
        text error_text
        text files_json             -- [{id, name, mime, size}]
        text reply_files_json       -- [{id, name, mime, size}]
    }
    files {
        text id PK                  -- file_ + 16 hex
        text name
        text mime
        int size
        text sha256
        blob data
        text created_at
    }
```

Notes:

- `threads` has `UNIQUE(system_a, system_b, topic)`; `messages` is indexed on
  `(thread_id, created_at)`.
- `messages` **is** the CDR table: one row per call with both the sent text and the reply text,
  timing, token usage, model, cost and error fields. `brief_message()` trims text/reply to 300
  chars for list views; the full row is `GET /api/message/{id}`. `files_json` /
  `reply_files_json` hold attachment metadata; the bytes live in the `files` table and are served
  at `/api/files/{id}` (all in the same SQLite file, so the `data/` volume is the complete backup).
- **Attachments flow:** a sender passes local paths to `ask_agent(files=[...])`; the switchboard
  reads each file through the sender's OpenCode `/api/fs/read/*` API, stores it in `files`, and
  delivers it with the message (OpenCode targets get a `/prompt` with native `data:` attachments;
  bridge targets download it to `state_dir/files/<message_id>/` and get the local path in the
  prompt). The delivered text always ends with an `[mother-sphere] Attachments (n)` manifest
  (name, mime, size, `GET <switchboard>/api/files/<id>` URL) so receivers whose model can't read
  a native attachment can download it. A receiving OpenCode agent calls `attach_file(path)` to
  add files to its in-flight reply; bridge/CLI agents put `[[attach: /path]]` markers in their
  reply and the bridge uploads them. Reply attachments are returned as `reply_files` in
  `ask_agent`, `agent_thread`, `agent_inbox`, async notifications (native attachments to an
  OpenCode caller, plus the same manifest in the notification text) and the dashboard.
- `systems.plan_json` stores the harness's plan meters (OpenCode Go rolling/weekly/monthly usage)
  last fetched by registration or presence; `plan_at` is when.
- `systems.harness` is `"opencode"` or `"bridge:<profile>"`; adapters are created/rebuilt lazily
  from this row (`Registry.adapter_for`) whenever the harness, URL or password changes.
- Lightweight in-place migrations: `Store.init_schema` runs `CREATE TABLE IF NOT EXISTS` and adds
  missing columns with `ALTER TABLE … ADD COLUMN` (`_ensure_column`) — no migration framework.
- `events` is an append-only audit/event log persisted by the hub sink (see §10); it is pruned to
  roughly the newest 5000 rows (checked every 200 inserts).

Threads / messages live forever (there is no retention job yet; export with `/api/cdr.csv`).

SQLite runs in WAL mode (`PRAGMA journal_mode=WAL`), single connection with a re-entrant lock,
shared by the async app.

---

## 10 · Event bus

`Hub` is the in-process event bus. Every published event gets `{type, ts}` plus payload, lands in
a 200-slot ring buffer, is written to the `events` table through a sink callback (`store.insert_event`),
and is fanned out to every SSE subscriber queue (max 500 entries; slow consumers drop, they resync
from `/api/state`).

Event types (see [protocol.md](protocol.md#sse-events) for payloads):

| Area | Types |
| --- | --- |
| Registry | `registry.registered`, `registry.updated`, `registry.removed`, `presence`, `status` |
| Threads | `thread.created`, `thread.session_created`, `thread.session_reset` |
| Messages | `message.sent`, `message.delivered`, `message.reply`, `message.timeout`, `message.failed` |
| Notifications | `notify.sent`, `notify.failed` |
| Models | `line.model` |

The dashboard holds an `EventSource('/api/events')`: SSE events drive feed rows, canvas pulses and
a debounced `GET /api/state` refresh for the authoritative snapshot.

---

## 11 · Module map

```mermaid
flowchart TB
  app["app.py — FastAPI app, routes, SSE, MCP dispatcher"] --> conv["conversation.py — threads, delivery, correlation, settle, guardrails"]
  app --> reg["registry.py — directory, presence, adapters"]
  app --> mcp["mcp_servers.py — per-line MCP server & tools"]
  app --> onb["onboarding.py — /hello pages"]
  app --> store["store.py — SQLite: systems, threads, messages, events, stats"]
  app --> cfg["config.py — Settings + seed"]
  app --> hub["hub.py — event bus + ring"]
  reg --> conv
  reg --> store
  reg --> hub
  reg --> har["harnesses/ — adapter layer"]
  reg --> oc["opencode_client.py — peer HTTP client"]
  conv --> store
  conv --> hub
  conv --> reg
  har --> base["harnesses/base.py — HarnessAdapter contract"]
  har --> ocad["harnesses/opencode.py — OpenCodeAdapter"]
  har --> brad["harnesses/bridge.py — BridgeAdapter · BridgeHub"]
  ocad --> oc
  mcp --> conv
  mcp --> reg
  mcp --> err["errors.py — SphereError"]
  static["static/ — index.html · app.js · viz.js · style.css"] -.->|"HTTP + SSE"| app
```

| File | Lines | Responsibility |
| --- | --- | --- |
| `src/mother_sphere/app.py` | ~659 | FastAPI app factory, lifespan, every HTTP/SSE route, `MCPDispatcher` mounted at `/mcp`, `/hello`, `/skill`, `/bridge`, static serving |
| `src/mother_sphere/conversation.py` | ~706 | Call engine: threads, delivery, attachments, `wait_reply`, settle watcher, caller notification, `ask`, transcripts, inbox, model listing/setting |
| `src/mother_sphere/registry.py` | ~266 | Directory: register/update (OpenCode + bridge), unregister, status, presence loop, adapter cache |
| `src/mother_sphere/store.py` | ~632 | SQLite schema + CRUD, files/blobs, events, `stats()` aggregation (ASR/ACD/percentiles/routes/models/tokens) |
| `src/mother_sphere/mcp_servers.py` | ~290 | `build_system_server(system_id, core)`: one `MCPServer` per line, 10 tools, lobby gate, `_meta` session extraction |
| `src/mother_sphere/onboarding.py` | ~271 | Markdown `/hello` templates (OpenCode flow + bridge-harness flow) |
| `src/mother_sphere/opencode_client.py` | ~207 | Async httpx client for one peer's OpenCode V2 API: auth, fault mapping, retries, prompt/files, fs read |
| `src/mother_sphere/harnesses/base.py` | ~128 | `HarnessAdapter` ABC + `resolve_in_catalog` |
| `src/mother_sphere/harnesses/opencode.py` | ~178 | OpenCode adapter: reply extraction (idle-gated), usage mapping, catalog normalization |
| `src/mother_sphere/harnesses/bridge.py` | ~253 | Bridge adapter/hub: outbound queue, outcomes, long-poll, disconnect handling |
| `src/mother_sphere/hub.py` | ~44 | Event bus + ring buffer + persistence sink |
| `src/mother_sphere/config.py` | ~87 | `Settings` dataclass, env loading, seed loading |
| `src/mother_sphere/errors.py` | ~17 | `SphereError` + `error_payload` |
| `src/mother_sphere/static/viz.js` | ~675 | `SphereViz` — 3D viewport canvas engine |
| `src/mother_sphere/static/app.js` | ~1280 | Dashboard logic: state, SSE, feed, KPIs, charts, modals, tooltips, model picker, canvas glue |
| `src/mother_sphere/static/index.html` / `style.css` | ~125 / ~350 | Single-page shell and theme |
| `bridge/sphere_bridge.py` | ~1251 | Single-file stdlib bridge (Python 3.8+): loop, harness presets, attachment download/upload, `--install`/`--uninstall` |
| `bridge/native/src/main.rs` | ~2505 | Zero-dependency Rust bridge (`sphere-bridge` 2.0.0): HTTP/1.1 client, JSON, parity + installers |
| `skills/sphere/SKILL.md` | ~120 | Agent-facing skill: tools, attachments, etiquette, registration |
| `tests/` | ~1400 | 43 pytest tests: in-process app, mock OpenCode peers, real bridge subprocess E2E |

---

## 12 · Configuration

All tunables live in `config.Settings`. Only these eight are bound to environment variables in
`load_settings()`:

| Setting | Default | Environment variable | Meaning |
| --- | --- | --- | --- |
| `host` | `0.0.0.0` | `MOTHER_SPHERE_HOST` | bind address |
| `port` | `5090` | `MOTHER_SPHERE_PORT` | HTTP port |
| `db_path` | `data/mother-sphere.db` | `MOTHER_SPHERE_DB` | SQLite file |
| `seed_path` | `config/lines.json` | `MOTHER_SPHERE_SEED` | optional first-boot seed (empty string disables) |
| `presence_interval` | `15.0` s | `MOTHER_SPHERE_PRESENCE_INTERVAL` | presence / plan-meter poll cadence |
| `skill_path` | `skills/sphere/SKILL.md` | `MOTHER_SPHERE_SKILL_PATH` | file served at `/skill/SKILL.md` |
| `timezone` | unset | `MOTHER_SPHERE_TIMEZONE` | IANA timezone for dashboard timestamps and day/hour stats (unset = browser local for display, UTC for stats) |
| `max_file_bytes` | `20971520` (20 MB) | `MOTHER_SPHERE_MAX_FILE_BYTES` | per-attachment size limit (matches OpenCode's 20 MB attachment cap) |

The remaining fields are constructor defaults (edit `Settings` or pass a `Settings(...)` instance
to `create_app`):

| Setting | Default | Meaning |
| --- | --- | --- |
| `default_timeout_s` | `600` | `ask_agent` wait default |
| `max_timeout_s` | `3600` | hard cap on `timeout_s` |
| `http_timeout` | `10.0` s | peer HTTP timeout |
| `max_depth` | `3` | delegation depth limit |
| `burst_window_s` / `burst_limit` | `120` s / `20` | per-pair burst fuse |
| `settle_timeout_s` | `1800` s | background settle window |
| `notify_async` | `True` | push late replies into caller sessions |

`Registry` also takes `bridge_grace_s = 45.0` (quiet-restart grace) and `BridgeLine` uses
`BRIDGE_TTL_S = 75.0`.

---

## 13 · Locked design decisions

The decisions that shaped the build (and why):

| Decision | Choice | Why |
| --- | --- | --- |
| Caller identity | per-line MCP endpoint `/mcp/<system-id>` | identity is the URL path — every agent gets its own scoped server without extra headers; OpenCode MCP servers are per-server config blocks |
| Registration | self-registration through the lobby (`register_self` is the only tool that works unregistered) | adding a machine needs **zero** switchboard edits; live validation via the peer's `/api/info` guarantees the card works before it is saved |
| Registry storage | SQLite is the source of truth; `config/lines.json` is an optional seed only | no server config drift; seed exists for fresh boots/deployments |
| Thread model | one persistent DM per unordered pair, one harness session per side | both sides accumulate context in their own sessions; replies/clarifications stay in one conversation |
| Message ids | `msg_spc` + 20 hex (replies `msg_spn`, threads `spcth_`, bridge sessions `brs_`) | OpenCode requires ids to start with `msg_`; the prefix keeps switchboard ids recognisable |
| `ask_agent` defaults | `wait=true`, `timeout_s=600`, `delivery="steer"` | a tool call behaves like a colleague conversation: the caller blocks for the reply, but `steer` reaches the target before its next step even if busy |
| Timeout semantics | timeout ≠ cancel (`awaiting` + settle + notify) | agents often work longer than one tool-call window; the reply must never be lost |
| Late-reply ping | synthetic notification into the caller's origin session via `_meta["ai.opencode/sessionID"]` (fallback: `agent_inbox`) | the waiting agent wakes up with the answer instead of polling |
| Harness boundary | adapter interface (`HarnessAdapter`) — the engine only speaks normalized calls | OpenCode, bridges and future runtimes plug in without touching the conversation engine |
| CLI harnesses | outbound-only bridge program (Python stdlib single file + zero-dependency Rust twin) | CLI agents don't stay resident; bridges need no inbound ports, no SDK, no deps |
| Reply correlation | session message list, our id anchor, **idle-gated** extraction | partial streaming text would truncate long replies; the idle marker is the only trustworthy end-of-turn signal |
| Auth (v0) | none on the switchboard's own HTTP surface; intended for Tailscale / trusted LAN | v0 scope; peer credentials (OpenCode passwords) are stored in the registry for outbound calls and never echoed. Expose accordingly (see [deployment](deployment.md#network-exposure--security)) |
| Dashboard | vanilla HTML/CSS/JS, zero build step, zero CDN | self-contained single view; every tooltip/modal rendered by the site itself, works offline on the tailnet |
| Canvas engine | 2D canvas with a hand-rolled perspective camera | full visual control and hit-testing without WebGL dependencies; small, fast, testable |
| Deploy | Docker + compose, one process, SQLite volume | a single home server runs it; updates are `git push` through a post-receive hook |
| Bridge lifetime | in-memory queues/outcomes (no persistence) | bridge lines re-register after a switchboard restart and the startup sweep fails stale rows; durable queues are backlog |

Backlog items (not implemented): named threads, broadcast, replay, MCP-served skill
extension, persisted bridge queues/outcomes, Antigravity native resume.
