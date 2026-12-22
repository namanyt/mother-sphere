# Harnesses — the adapter layer

The conversation engine (threads, delivery, correlation, retries, telemetry) never talks to an
agent runtime directly. It talks to a **`HarnessAdapter`** — a small contract that normalizes
sessions, messages, replies, usage and models. Each runtime ships an adapter:

| Harness | `systems.harness` | Adapter | How the line is reached |
| --- | --- | --- | --- |
| OpenCode | `opencode` | `OpenCodeAdapter` | Switchboard → peer's OpenCode V2 HTTP API (Basic auth) |
| Bridge presets | `bridge:codex`, `bridge:antigravity`, `bridge:custom`, … | `BridgeAdapter` + `BridgeHub` | Peer's `sphere-bridge` → outbound long-poll to `/api/bridge/<id>/*` |

Everything in this document is grounded in `src/mother_sphere/harnesses/` and the two bridge
programs (`bridge/sphere_bridge.py`, `bridge/native/`).

---

## 1 · The contract

`HarnessAdapter` (`harnesses/base.py`) is an ABC. Calls are normalized; nothing in the engine
knows what an OpenCode `synthetic` message or a Codex JSONL stream is.

| Member | Kind | Contract |
| --- | --- | --- |
| `kind` | class attr | `"opencode"`, `"bridge"` (used by presence, e.g. bridge grace) |
| `health(timeout=None)` | abstract → `dict` | Probe the line. Returns `{"version": str, …}` or raises `SphereError` (`peer_offline`, `peer_auth`, …) |
| `usage_limits()` | optional → `dict \| None` | Plan meters (OpenCode Go rolling/weekly/monthly); `None` when the harness has none |
| `create_session(title, metadata=None, model=None)` | abstract → `str` | Open a harness conversation session; returns the harness session id |
| `send(session_id, message_id, text, description, metadata, delivery="steer")` | abstract → `None` | Deliver a message into a session (waking the agent). Raises `session_missing` when the session is gone |
| `poll_reply(session_id, message_id)` | abstract → normalized outcome | Look for the completed reply to `message_id` |
| `wait_for_activity(session_id, message_id, timeout)` | optional → `float` | Block until the reply shows up or `timeout` elapses |
| `list_models()` | abstract → `list[dict]` | Normalized model catalog |
| `default_model_ref()` | optional → `str \| None` | The harness's own default model ref when it exposes one |
| `resolve_model(model, variant=None)` | base implementation | Resolve user input against the live catalog → `(canonical_setting, effective_ref)` |
| `switch_model(session_id, model_ref)` | abstract → `None` | Apply a model to an existing session |
| `aclose()` | optional | Close clients on adapter replacement/shutdown |

### Normalized shapes

**Reply outcome** — what `poll_reply` returns:

```json
{"kind": "none"}
{"kind": "reply", "text": "…", "usage": {"input": 20487, "output": 87, "reasoning": 0,
 "cache_read": 21504, "cache_write": 0, "cost": 0.0}, "model": "opencode-go/hy4-flash"}
{"kind": "error", "text": "turn ended with outcome 'error'"}
```

`usage` and `model` are optional on a reply (`None` when the harness doesn't report them).
`Conversation._usage_fields` maps them onto the CDR columns (`input_tokens`, `output_tokens`,
`reasoning_tokens`, `cache_read_tokens`, `cache_write_tokens`, `cost_usd`, `model`).

**Model catalog item**:

```json
{"ref": "opencode-go/hy4-flash", "id": "hy4-flash", "provider": "opencode-go",
 "name": "HY4 Flash", "variants": ["low", "high"]}
```

Model references everywhere else are canonical strings `provider/id[#variant]`.

**`resolve_model`** (base class): empty / `default` / `auto` clears the selection (`None`) and
applies `default_model_ref()` to existing sessions; anything else goes through
`resolve_in_catalog`:

- accepts `provider/id`, or a bare `id` when it matches exactly one catalog entry across providers
  (several matches → `ambiguous_model` with the candidate refs),
- `#variant` in the string or the `variant` argument, validated against the model's variants
  (`bad_variant` lists the valid ones),
- unknown → `unknown_model` with "call list_models first".

---

## 2 · OpenCode adapter

`OpenCodeAdapter` wraps one peer instance's OpenCode V2 HTTP API through `OpenCodeClient`.

### Client and fault mapping

`OpenCodeClient(base_url, password, system_id, timeout=10.0)` — async `httpx`, Basic auth
`opencode:<password>`, `base_url` trailing slash stripped. `_request` centralizes fault mapping and
retries:

| Condition | `SphereError.code` | Retried? |
| --- | --- | --- |
| `ConnectError` / `ConnectTimeout` / other `TransportError` | `peer_offline` | yes (≤ retries) |
| `TimeoutException` | `timeout` | yes (≤ retries) |
| HTTP 401 / 403 | `peer_auth` | no |
| HTTP 404 on `/api/session/...` | `session_missing` | no |
| HTTP 404 elsewhere | `peer_http` | no |
| HTTP 400 / 409 / 422 | `peer_request` | no |
| HTTP other < 500 | `peer_http` | no |
| HTTP 5xx | `peer_http` | yes (≤ retries) |

Default `retries=2`, backoff `0.4 s · (attempt + 1)`. `info`, `list_models`, `default_model`,
`wait` and `usage_limits` pass `retries=0`/`1`; `messages` passes `retries=1`.

### OpenCode API surface used

| Purpose | Call |
| --- | --- |
| Health / identity | `GET /api/info` |
| Create a session | `POST /api/session` `{title, metadata, model?}` → `data.id` |
| Deliver a message | `POST /api/session/{id}/synthetic` `{id, text, description, metadata, delivery, resume:true}` (or `/prompt` `{id, text, files, metadata, delivery, resume:true}` when attachments are present — the text also carries the `[mother-sphere] Attachments …` download manifest, because OpenCode file parts reach the model only when its model supports that input type) |
| Read a file on the line | `GET /api/fs/read/{path}` (used to fetch `ask_agent(files=[...])` / `attach_file` attachments) |
| Wait for idle | `POST /api/experimental/session/{id}/wait` (204; client timeout → `wait()` returns `False`) |
| Read messages | `GET /api/session/{id}/message?order=desc&limit=N` |
| Model catalog | `GET /api/model` → `data[]` |
| Default model | `GET /api/model/default` → `data` |
| Switch session model | `POST /api/session/{id}/model` `{model: {providerID, id, variant?}}` |
| Plan meters | `GET /api/experimental/usage/limits` → `data` (or `None` when unavailable) |

### Reply extraction — idle-gated

`extract_reply(messages_desc, our_id)` is the heart of OpenCode correlation:

1. Find our synthetic message id in the newest-first list. Not visible yet → `{"kind":"none"}`.
2. Candidates are the messages **newer** than ours (`messages_desc[:idx]`), walked chronologically.
3. `assistant` messages contribute their `text` content parts (joined per message), an `error`
   message when present, accumulated `tokens` (`input`, `output`, `reasoning`, `cache.read`,
   `cache.write`), `cost`, and the model ref `providerID/id` of the last assistant message.
4. `idle` messages flip `idle_seen`; a non-ok `outcome` becomes an error.
5. **No idle marker → `none`.** Mid-turn the assistant message is still streaming; returning its
   prefix would truncate long replies. The reply only counts once the turn actually ended.
6. Assistant texts are joined with blank lines → `{"kind":"reply", "text", "usage"?, "model"?}`;
   otherwise an error outcome → `{"kind":"error"}`; otherwise `none`.

### Model normalization

`normalize_models` keeps entries that are not `enabled: false`, requires `providerID` plus
`id`/`modelID`, collects variants (string or `{id}` objects), and produces the standard catalog
item shape. `parse_model_ref("provider/id#variant")` produces OpenCode's
`{providerID, id, variant?}` dict.

### Presence & plan meters

`health()` calls `/api/info` (latency recorded by the registry); `usage_limits()` returns the Go
plan meters object (`workspace`, `go.{rolling, weekly, monthly}`, `budgets`) which presence
refreshes every 15 s and stores in `systems.plan_json` / `plan_at`.

---

## 3 · Bridge adapter and hub

CLI harnesses don't stay resident. The bridge program on the peer machine holds a long-poll to the
switchboard; the server side is three classes in `harnesses/bridge.py`:

- **`BridgeHub`** — all bridged lines in this process (`get`, `get_or_create`, `remove`). Links
  are ephemeral: after a switchboard restart bridges re-register within seconds.
- **`BridgeLine`** — in-memory state for one line:
  - registration fields (`profile`, `version`, `catalog`, `cwd`, `hostname`, `registered_at`),
  - an `asyncio.Queue` of outbound work items,
  - `outcomes: dict[message_id, outcome]` (last 200 kept) + an `asyncio.Condition` to wake waiters,
  - `last_seen` (monotonic) — `connected()` when within `BRIDGE_TTL_S = 75` s.
- **`BridgeAdapter`** — the `HarnessAdapter` implementation over a `BridgeLine`.

Method mapping:

| Contract call | Bridge behaviour |
| --- | --- |
| `health` | `line.connected()` else `peer_offline`; version = declared version or `bridge:<profile>` |
| `usage_limits` | `None` (inherited) |
| `create_session` | mints a server-side session id `brs_` + 14 hex; the bridge keys its harness-native conversation state by it |
| `send` | requires `connected()`, enqueues `{session_id, message_id, text, description, metadata, delivery, enqueued_at}` plus `files: [{id, name, mime, size}]` when attachments are present |
| `poll_reply` | pops the outcome for `message_id` from `line.outcomes`, else `{"kind":"none"}` |
| `wait_for_activity` | waits on the condition until `message_id` is in `outcomes` or timeout |
| `list_models` | copy of the catalog declared at registration |
| `default_model_ref` | `None` (no instance-default concept on a bridge line) |
| `switch_model` | no-op — the bridge reads the line's current model from every inbox poll |

### Disconnect-aware long-poll

`BridgeLine.poll(wait_s, is_disconnected)` is the fix for a subtle reliability bug ("ghost
long-poll"): if a bridge is killed mid-poll, a naive server would write the next work item into
the dead HTTP response and the message would be lost forever.

- The loop waits in slices of at most 0.4 s and checks `await is_disconnected()` before and after.
- Once at least one item arrives, it drains the queue non-blockingly.
- If the client vanished in the same instant, **all fetched items are put back** in the queue and
  the poll returns `[]` — the next poll (the reconnected bridge) receives them.
- If the client disconnects while waiting, the poll returns `[]` without consuming anything.

### Model flow on a bridge line

The dashboard picker or `set_model` writes `systems.model`; the bridge receives the current
selection as the `model` field of every inbox response and passes it to the CLI (`--model` or the
`{model}` placeholder). Declared catalog items are normalized by `normalize_bridge_models`
(provider defaults to the profile name; duplicates dropped; variants flattened).

### Outcome normalization

`make_outcome(body)` → `{"kind": "reply"|"error", "text", "usage"?, "model"?, "files"?}` where
`sanitize_usage` coerces `input`, `output`, `reasoning`, `cache_read`, `cache_write` to ints and
`cost` to float. `files` is a list of file ids uploaded by the bridge from `[[attach: /path]]`
markers in the reply.

**Attachments on bridge lines.** Incoming work items carry `files: [{id, name, mime, size}]`; the
bridge downloads each from `GET /api/files/{id}` into `<state_dir>/files/<message_id>/<name>` and
appends the local paths to the prompt text (the work item's text already includes the switchboard
download manifest). For replies, the bridge strips `[[attach: /path/on/the/machine]]` markers,
uploads each file with `POST /api/files`, and includes the returned ids in the turn outcome
(`files`). Both the Python and Rust bridges implement this.

---

## 4 · The bridge programs

Two implementations speak the same protocol, same flags, same config schema, same session-state
file:

| | `bridge/sphere_bridge.py` | `bridge/native` (`sphere-bridge`) |
| --- | --- | --- |
| Version | 1.1.0 | 2.0.0 |
| Runtime | Python 3.8+, **stdlib only**, single file (~47 KB) | Rust 1.75+, **std only**, zero crates |
| Build | — | `cargo build --release` (~9 s); optional nightly `build-std` slim build |
| Binary | script | 430 KB stable / 238 KB slim (Windows x64) |
| Idle footprint (measured) | 27.6 MB working set, 16.9 MB private | 4.65 MB working set, 0.93 MB private, 0% CPU |
| Idle requests | long-poll / 25 s + adaptive heartbeat | long-poll / 25 s only |
| Harness presets | codex, antigravity, custom | codex, antigravity, custom |
| Protocol | register · inbox long-poll · turns · heartbeat · unregister | identical |
| TLS | `http://` only | `http://` only (plain HTTP on Tailnet/LAN) |
| Installers | systemd user unit · LaunchAgent · HKCU Run + detached process · detached fallback | same (+ hidden WScript launcher on Windows, immediate start) |

### The loop

1. `POST /api/bridge/<system>/register` with the introduction, label, tags, harness profile,
   version, cwd, hostname and declared model labels.
2. Loop: `GET /api/bridge/<system>/inbox?wait=25` — long-poll; each response carries `items` and
   the line's current `model`. A 404 `not_registered` triggers a re-register.
3. For each item: run the harness CLI with the message text (and the selected model label), in
   `--cwd`, with a per-message timeout (`--timeout`, default 900 s), parse stdout into
   `{text, usage?, native?}`, update the per-session transcript state, then
   `POST /api/bridge/<system>/sessions/<sid>/turns` with `{message_id, kind, text, usage?, model?}`.
4. A heartbeat thread covers long harness tasks: because the inbox long-poll already refreshes
   presence, the heartbeat only fires when the poll has been quiet longer than one cadence + slack
   (`--wait` + 10 s). Idle traffic is ~2.4 requests/min.
5. `--uninstall` stops the service/pid, removes files/config and unregisters the line.

### Harness presets

| Preset | Command | Thread memory | `--auto-approve` adds |
| --- | --- | --- | --- |
| `codex` | `codex exec --json --skip-git-repo-check [--model M] -` (prompt on stdin); parses `thread.started`, `item.completed` → `agent_message`, `turn.completed` usage | native resume `codex exec resume <thread_id>` with transcript-replay fallback | `--sandbox workspace-write` |
| `antigravity` | `agy -p "<prompt>" --output-format text [--model M]` | bounded transcript replay (`--history-chars`, default 6000) | `--dangerously-skip-permissions` |
| `custom` | `--command-json '["prog","--flag","{prompt}"]'`; `{prompt}`/`{model}` substituted, prompt on stdin when `{prompt}` absent | bounded transcript replay | — |

### Config & state files

- Config: `~/.config/sphere-bridge/<system>.config.json` (written by `--install`; the service runs
  `--config <that file>`; explicit flags override the file). Keys: `sphere`, `system`, `harness`,
  `introduction`, `label`, `tags`, `provider`, `models`, `cwd`, `bin`, `command_json`,
  `auto_approve`, `extra_args`, `state_dir`, `history_chars`, `timeout`, `wait`, `heartbeat`,
  `verbose`.
- Transcript state: `<state_dir>/<system>.json` — `{sessions: {session_id: {native, turns}}}` (per
  session: the harness-native conversation id when available, e.g. Codex `thread_id`, and recent
  `{role, text}` pairs bounded by `--history-chars`).
- Install location: `~/.local/share/sphere-bridge/` (Linux/macOS), `%LOCALAPPDATA%\sphere-bridge\`
  (Windows). Service names: `sphere-bridge-<system>.service` (systemd user), `com.sphere-bridge-<system>`
  (LaunchAgent), HKCU `Run` entry (Windows).
- Extra environment for harnesses: `SPHERE_BRIDGE=1`, `SPHERE_SYSTEM=<id>`, `SPHERE_URL=<url>`.
- Launchers: `bridge/launchers/start-{codex,antigravity}-line.{sh,ps1}` with `SPHERE_URL`,
  `SPHERE_BRIDGE_PYTHON`, `SPHERE_BRIDGE_DIR` overrides.

Full flag reference, troubleshooting and migration recipe: [`bridge/README.md`](../bridge/README.md)
and [`bridge/native/README.md`](../bridge/native/README.md).

---

## 5 · Adding a harness

To connect a new runtime you need an adapter class and a way for its lines to register.

1. **Implement `HarnessAdapter`** in `src/mother_sphere/harnesses/<name>.py`:

   ```python
   from .base import HarnessAdapter
   from ..errors import SphereError

   class MyRuntimeAdapter(HarnessAdapter):
       kind = "myruntime"

       def __init__(self, system_id: str, endpoint: str):
           super().__init__(system_id)
           self.endpoint = endpoint          # from the registry row

       async def health(self, timeout=None): ...          # -> {"version": "..."} or SphereError
       async def create_session(self, *, title, metadata=None, model=None): ...  # -> session id
       async def send(self, session_id, *, message_id, text, description, metadata, delivery="steer"): ...
       async def poll_reply(self, session_id, message_id):
           # -> {"kind": "none"} | {"kind": "reply", "text", "usage"?, "model"?} | {"kind": "error", "text"}
           ...
       async def list_models(self): ...                   # -> normalized catalog items
       async def switch_model(self, session_id, model_ref): ...
   ```

2. **Hook it into `Registry.adapter_for(system)`** (in `registry.py`): return an instance keyed by
   the rows the adapter depends on (drop and rebuild when those change, like the OpenCode and
   bridge branches do).
3. **Give lines a registration path.** Either reuse the bridge protocol (simplest: your runtime
   already speaks HTTP to the switchboard as a bridge) or add a registration route/tool that
   stores `harness = "<name>"` and the fields your adapter needs. `register_self` is
   OpenCode-specific (it validates against `/api/info`); `register_bridge` stores
   `harness = "bridge:<profile>"`.
4. **Test it** against a mock peer, like `tests/mock_opencode.py` does for OpenCode, plus at least
   one round-trip test through `ask_agent` (MCP) or the HTTP surface.

If your runtime can emit a prompt and print a reply, you do **not** need a new adapter — the
`custom` bridge preset (`--command-json`) already covers any command-line harness.
