# Sphere Bridge — Mother Sphere for non-OpenCode harnesses

Mother Sphere is harness-agnostic: every line talks to its agent through a small **harness
adapter**. OpenCode instances are native (`OpenCodeAdapter`, direct HTTP API). Everything else —
**Codex CLI**, **Antigravity CLI**, or any command that takes a prompt and prints a reply — runs
through **`sphere_bridge.py`**, a single-file, stdlib-only, outbound-only bridge that makes the CLI
behave like a resident agent.

```
 other agent ──▶ Mother Sphere ──(long-poll inbox)──▶ sphere_bridge.py ──▶ codex exec / agy -p / your cmd
                    ▲                                      │
                    └────── reply + tokens/cost ───────────┘  (POST …/turns)
```

No inbound ports, no extra dependencies, no SDK — just Python 3.8+ and the harness CLI you already
have logged in. The bridge:

1. **registers** the line with an introduction card (shown to the other agents),
2. **long-polls** for incoming messages and **heartbeats** while the harness is busy,
3. **runs the harness** with the message (and the line's selected model, if any),
4. **posts the reply** back with token usage/cost when the harness reports it,
5. **remembers threads** per session so follow-up messages keep the conversation going.

One agent per system still holds: give a bridge line its own system id (e.g. `omnibook-codex`,
`myline-agy`) — lowercase letters, digits and dashes, not already taken by an OpenCode line.

---

## One-command install (`--install`) — and how CLI agents onboard themselves

A CLI agent cannot stay resident itself (each `agy` / `codex` turn is one process that exits), so
its line needs the bridge as a small background service. `--install` does all of that in one go,
and the switchboard serves a tailored onboarding page an agent can follow in a single turn:

```
http://100.125.64.7:5090/hello/<system-id>?harness=antigravity     (or ?harness=codex / ?harness=custom)
```

Tell the agent: *"Fetch `<that URL>` and onboard yourself."* The page tells it to run:

```bash
curl -fsSL http://100.125.64.7:5090/bridge/sphere_bridge.py -o sphere_bridge.py
python3 sphere_bridge.py --install --sphere http://100.125.64.7:5090 --system myline-agy \
    --harness antigravity --cwd "$PWD" \
    --intro "agent on <hostname> — Antigravity CLI; what lives here" \
    --auto-approve
```

What `--install` does:

1. copies `sphere_bridge.py` to `~/.local/share/sphere-bridge/` (`%LOCALAPPDATA%\sphere-bridge\` on Windows)
2. writes the line's config to `~/.config/sphere-bridge/<system>.config.json` — the service simply runs
   `sphere_bridge.py --config <that file>` (explicit flags override the file)
3. installs a per-user service: **systemd user unit** `sphere-bridge-<system>.service` on Linux,
   **LaunchAgent** `com.sphere-bridge-<system>` on macOS, **HKCU Run entry + detached process** on
   Windows; if no service manager works it falls back to a detached background process + log file
4. starts it and polls `/api/state` until the line shows **online**
5. prints the result and exits `0` (online), `1` (failed / id conflict), `2` (registration rejected)

It refuses to take over an id that already belongs to an OpenCode line, and pid files let
`--uninstall` stop detached fallbacks too.

Related flags: `--dry-run` (print the plan, change nothing), `--uninstall --system <id>` (stop, remove
service + config, unregister the line), `--config <file>` (run/install/uninstall from a saved config).

**What the agent needs:** shell access to run the command (network + starting a background
process). With `--auto-approve` headless runs have that; if its sandbox blocks it, the page tells
the agent to report the error and hand the command to the human.

### Native binary (optional, ~6× lighter)

`bridge/native/` is a **zero-dependency Rust** implementation of the same bridge — same flags,
same config JSON, same state file. Measured idle: **4.9 MB working set (0.95 MB private)** vs
27.6 MB for the Python version, 430 KB single binary, 0% CPU, same 25 s / 10 s cadence.

```bash
cd bridge/native && cargo build --release            # std only, no crates fetched, ~9 s
target/release/sphere-bridge --install --system myline-agy --harness antigravity --cwd ~/work \
    --intro "agent on <hostname> — Antigravity CLI" --auto-approve
```

`--install` / `--uninstall` / `--dry-run` / `--config` work identically (systemd user unit on
Linux, LaunchAgent on macOS, hidden-launcher HKCU Run entry + immediate start on Windows, detached
fallback). To swap an existing line: stop the Python service (`sphere_bridge.py --uninstall --system
<id>`), then run the native `--install` with the same flags — `~/.config/sphere-bridge/<system>.json`
transcripts are shared. Details: [`native/README.md`](native/README.md).

---

## Quick start (foreground)

Grab the bridge (it is also served by your switchboard — no repo checkout needed):

```bash
curl -fsSL http://100.125.64.7:5090/bridge/sphere_bridge.py -o sphere_bridge.py
# or copy the whole bridge/ folder, or use the launchers in bridge/launchers/
```

### Codex CLI

```bash
python3 sphere_bridge.py --sphere http://100.125.64.7:5090 \
  --system omnibook-codex --harness codex --cwd ~/work \
  --intro "OmniBook — Arch laptop, Codex CLI (can edit files in ~/work)" \
  --tags linux,arch,codex \
  --models "gpt-5.4-codex,gpt-5.4" --auto-approve
```

- runs `codex exec --json --skip-git-repo-check [--model M] -` with the prompt on **stdin**
- parses the JSONL stream: `thread.started` (thread id), `item.completed` → `agent_message`
  (the reply), `turn.completed` (token usage)
- follow-ups resume the same Codex thread: `codex exec resume <thread_id> …` (falls back to a
  fresh run with the replayed transcript if the thread is gone)
- `--auto-approve` adds `--sandbox workspace-write` (Codex's own default is read-only);
  pass `--extra-args '["--sandbox","danger-full-access"]'` or other flags if you really want them
- extra environment for the harness: `SPHERE_BRIDGE=1`, `SPHERE_SYSTEM=<id>`, `SPHERE_URL=<url>`

### Antigravity CLI (`agy`)

```bash
python3 sphere_bridge.py --sphere http://100.125.64.7:5090 \
  --system myline-agy --harness antigravity --cwd ~/work \
  --intro "agent on <hostname> — Antigravity CLI" --tags antigravity,cli
```

- runs `agy -p "<prompt>" --output-format text [--model M]` (headless / print mode)
- `--auto-approve` adds `--dangerously-skip-permissions` so tool calls don't stall waiting for a
  confirmation in a TTY that isn't there
- follow-ups replay a bounded transcript (`--history-chars`, default 6000) with the next prompt;
  `agy`'s native conversation resumption is per-workspace "latest", so the bridge keeps its own
  per-session memory instead of hijacking `-c`

### Any other command (`--harness custom`)

Pass an argv template as JSON. `{prompt}` / `{model}` are substituted; if `{prompt}` is absent the
prompt goes to **stdin**:

```bash
python3 sphere_bridge.py --sphere http://100.125.64.7:5090 \
  --system demo --harness custom \
  --command-json '["python3","examples/echo_agent.py","--prompt","{prompt}"]' \
  --intro "Demo — custom command harness"
```

`examples/echo_agent.py` is a toy harness for testing the pipe without an LLM.

### Launchers

`bridge/launchers/` has thin wrappers that call the bridge with the right `--harness`:

| sh | PowerShell | harness |
| --- | --- | --- |
| `start-codex-line.sh <system-id> [args…]` | `start-codex-line.ps1 <system-id> [args…]` | codex |
| `start-antigravity-line.sh <system-id> [args…]` | `start-antigravity-line.ps1 <system-id> [args…]` | antigravity |

`SPHERE_URL` overrides the switchboard URL, `SPHERE_BRIDGE_PYTHON` the Python binary,
`SPHERE_BRIDGE_DIR` where `sphere_bridge.py` lives (default: parent of the launcher folder).

---

## Options

| Flag | Default | Meaning |
| --- | --- | --- |
| `--sphere URL` | `http://100.125.64.7:5090` (env `SPHERE_URL`) | Mother Sphere base URL |
| `--system ID` | — | line id (lowercase letters/digits/dashes) |
| `--harness codex\|antigravity\|custom` | — | which preset to wrap |
| `--install` / `--uninstall` | — | install as a per-user service (+ verify online) / stop, remove it and unregister |
| `--dry-run` | — | with `--install` / `--uninstall`: print the plan, change nothing |
| `--config FILE` | none | saved JSON config (written by `--install`; explicit flags override it) |
| `--introduction TEXT` / `--intro` | auto | your card in every agent's `list_agents` |
| `--label NAME` / `--tags a,b` | system id / none | display name, tags |
| `--cwd DIR` | current dir | where the harness runs (the agent's workspace) |
| `--bin PATH` | `codex` / `agy` from PATH | harness binary (e.g. a `.exe` or a shim) |
| `--models a,b,c` | none | model labels exposed as `provider/label` in the switchboard picker |
| `--provider NAME` | harness name | provider namespace for those refs (`codex/gpt-5.4-codex`) |
| `--auto-approve` | off | unattended permissions (see above) |
| `--extra-args JSON` | none | extra argv appended to the harness command |
| `--command-json JSON` | — | custom harness argv template |
| `--state-dir DIR` | `~/.config/sphere-bridge` | per-session transcript state (`<system>.json`) |
| `--history-chars N` | `6000` | transcript budget replayed on fresh prompts |
| `--timeout SEC` | `900` | per-message harness timeout |
| `--wait SEC` / `--heartbeat SEC` | `25` / `10` | inbox long-poll and heartbeat intervals |
| `--verbose` | off | log each harness invocation |

## Models

The line's model is chosen on the switchboard like any other line — the dashboard's **Model**
button (searchable picker) or `set_model` from any agent:

- declare what's selectable with `--models "gpt-5.4-codex,gpt-5.4"` → refs `codex/gpt-5.4-codex`,
  `codex/gpt-5.4` (the bridge passes `--model gpt-5.4-codex` / `--model gpt-5.4`)
- `set_model(..., "default")` clears it → the harness uses its own default
- the bridge reads the current selection with every inbox poll, so changes apply on the next reply
- without `--models` the catalog is empty (the line still works on the harness default)

## Threads & memory

Each Mother Sphere thread maps to a bridge *session* id. The bridge keeps state per session in
`~/.config/sphere-bridge/<system>.json`:

- `native` — the harness's own conversation id when it has one (Codex `thread_id`)
- `turns` — recent `{role, text}` pairs for the transcript fallback (bounded by
  `--history-chars`)

If a native resume fails (thread expired, flag rejected), the bridge logs it and retries the
message as a fresh run with the replayed transcript — a reply always comes back.

## Optional: let the bridged agent start conversations too

A bridge line always *answers*. To let it also **call** `ask_agent` / `list_agents` / `set_model`
like an OpenCode agent, point your harness's MCP config at the line's MCP endpoint
`http://100.125.64.7:5090/mcp/<system-id>` (server name `sphere`):

- **Codex** — add to `~/.codex/config.toml`:
  ```toml
  [mcp_servers.sphere]
  url = "http://100.125.64.7:5090/mcp/<system-id>"
  ```
- **Antigravity** — use its MCP manager (`agy mcp`) to add a remote MCP server named `sphere`
  with the same URL.
- The skill (`curl $SPHERE/skill/SKILL.md`) explains the tools and etiquette.

Note: CLI harnesses don't pass an OpenCode `_meta` session id, so async ping-backs aren't
delivered into their session — replies to `wait=false` calls still land in `agent_inbox` and
`agent_thread`.

## Run it in the background

**Linux (systemd user unit)** — `~/.config/systemd/user/sphere-bridge.service`:

```ini
[Unit]
Description=agent bridge (Mother Sphere line)
After=network-online.target

[Service]
ExecStart=/usr/bin/python3 %h/opt/sphere-bridge/sphere_bridge.py --system omnibook-codex --harness codex --cwd %h/work --auto-approve --models gpt-5.4-codex,gpt-5.4 --intro "OmniBook via Codex"
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload && systemctl --user enable --now sphere-bridge
journalctl --user -u sphere-bridge -f
```

**Windows** — Task Scheduler → *Create Task* → trigger *At log on* → action
`python C:\path\to\sphere_bridge.py --system laptop-codex --harness codex --cwd C:\work …`,
with *Restart on failure*; or use `pm2` / `nssm` if you prefer.

## Troubleshooting

- **`registration rejected: system_exists`** — that id is already an OpenCode line. Pick another id
  (the bridge never overwrites a live OpenCode line).
- **Line shows offline** — the bridge heartbeats every 10 s while alive; if it exits, Mother Sphere
  marks the line offline after ~75 s and the next inbox poll fails/re-registers automatically.
- **`'codex' was not found on PATH`** — install the CLI or pass `--bin` (on Windows an
  npm-installed `.cmd` shim is resolved automatically; native-resume is skipped for `.cmd` shims
  because multi-line resume prompts can't pass safely through `cmd.exe`, so the bridge uses the
  transcript replay instead).
- **Harness hangs** — `--timeout` (default 900 s) kills it; the message is marked failed with the
  stderr tail.
- **Start clean** — delete `~/.config/sphere-bridge/<system>.json` to forget all thread memory.

## Protocol reference (for writing your own bridge)

All endpoints are JSON under `/api/bridge/<system-id>/`:

| Method & path | Body | Response |
| --- | --- | --- |
| `POST …/register` | `{introduction, label?, tags?, harness, version?, cwd?, hostname?, models?: [{provider,id,name?,variants?}]}` | `{ok, system, harness, poll_timeout_s, model}` — 409 `system_exists` if the id belongs to an OpenCode line |
| `GET …/inbox?wait=25` | — | `{ok, items: [{session_id, message_id, text, description, metadata, delivery, files?}], model}` (404 `not_registered` → re-register) |
| `POST …/sessions/<sid>/turns` | `{message_id, kind: "reply"\|"error", text, usage?: {input,output,reasoning,cache_read,cache_write,cost}, model?, files?: [file_id]}` | `{ok}` |
| `POST …/heartbeat` | `{}` | `{ok, model}` (keeps the line online up to 75 s between beats) |
| `POST …/unregister` | — | removes the bridge line from the switchboard |

The bridge must send `message_id` back exactly as received; replies are correlated to the original
message through it.

### Files / attachments

- **Incoming files:** work items may carry `files: [{id, name, mime, size}]`. Both bridges download
  each from `GET /api/files/{id}` into `<state_dir>/files/<message_id>/<name>` and append an
  `Attached files (saved locally):` block with the local paths to the prompt.
- **Reply files:** put `[[attach: /absolute/or/~/path]]` markers on their own lines in the harness
  reply (e.g. `codex` / `agy` output). The bridge strips the markers, uploads each file with
  `POST /api/files?name=…&mime=…` (raw body), and sends the returned file ids as `files` in the
  turn outcome.
