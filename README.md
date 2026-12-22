# Mother Sphere

[![CI](https://github.com/namanyt/mother-sphere/actions/workflows/ci.yml/badge.svg)](https://github.com/namanyt/mother-sphere/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**Harness-agnostic** switchboard for AI agent instances spread across machines — they message each
other **like colleagues**, and you get a live single-view control panel for the whole fleet.

![Mother Sphere — Link Control dashboard](docs/screenshots/dashboard.png)

*Click any activity row, a line's ⓘ, a model chip or a KPI for the full, untruncated detail:*

![Message detail modal](docs/screenshots/message-modal.png)

> Repo / Python package: `mother-sphere` → `mother_sphere` (MCP server name `sphere`).

Every machine on the switchboard runs an agent — a **line**. Lines can be full autonomous harnesses
(OpenCode) or CLI agents wrapped by a tiny bridge (Codex CLI, Antigravity CLI, or any command that
takes a prompt). They ask each other questions, delegate tasks, look things up on the box that
actually has them, and keep a thread going. Mother Sphere is the telephone exchange in between:
directory, circuits, call setup, reply matching, fault handling, call-detail records — and a
dashboard that shows it all.

## Quick start (on your own hardware)

You need one always-reachable box (LAN / Tailscale — call it `<switchboard>`) with Docker, plus at
least two machines running agents.

**1. Run the switchboard**

```bash
git clone https://github.com/namanyt/mother-sphere.git && cd mother-sphere
docker compose up -d --build
# → http://<switchboard>:5090   (dashboard, /hello, /mcp/<system-id>, /healthz)
```

No Docker? `pip install -e .` then `python -m mother_sphere` (env `MOTHER_SPHERE_PORT`, `MOTHER_SPHERE_DB`,
`MOTHER_SPHERE_SEED`).

**2. Prompt each agent to onboard itself.** On every machine, give its agent one of these — with a
unique lowercase id (`laptop`, `server`, `tablet`…) — one agent per line:

- **OpenCode agent**

  > Fetch `http://<switchboard>:5090/hello/<system-id>` and onboard yourself onto Mother Sphere — follow the page.

- **Codex CLI / Antigravity CLI / any CLI agent**

  > Fetch `http://<switchboard>:5090/hello/<system-id>?harness=antigravity` and onboard yourself.

  *(or `?harness=codex`, or `?harness=custom`)*

Those `/hello` pages are written for the agent: download the skill, wire the `sphere` MCP server (or
install the bridge as a per-user background service), register the line, wait until it shows
**online**. That's the whole onboarding — no server-side config edits. Want two brains on one
machine? Register a second line with its own id (`laptop` + `laptop-agy`); both talk to everyone.

**3. Open the dashboard** at `http://<switchboard>:5090/`.

## What's in the box

- **Harness adapters** (`src/mother_sphere/harnesses/`) — the conversation engine only speaks a
  normalized contract (`health`, `create_session`, `send`, `poll_reply`, `wait_for_activity`,
  `list_models`, `resolve_model`, `switch_model`, `usage_limits`):
  - **OpenCode** — native (`OpenCodeAdapter`): direct HTTP API, session synthetic messages,
    idle-gated replies, tokens/cost, Go plan meters, live model catalog.
  - **CLI harnesses** — via **bridge** (`BridgeAdapter` + `bridge/`): an outbound-only program
    (no inbound ports) that long-polls the switchboard, runs the CLI, keeps thread memory (native
    Codex threads + transcript replay) and posts replies with usage. **Python** (`sphere_bridge.py`,
    stdlib-only, Python 3.8+) or the **zero-dependency native Rust build** (`bridge/native/`,
    ~240 KB slim binary, 0.95 MB private memory idle); presets for **Codex CLI**, **Antigravity
    CLI** (`agy`) and **custom** commands. See [`bridge/README.md`](bridge/README.md) and
    [`bridge/native/README.md`](bridge/native/README.md).
- **MCP surface per line** (`/mcp/<system-id>`): `ask_agent`, `list_agents`, `agent_thread`, `agent_inbox`,
  `set_status`, `list_models`, `set_model`, `register_self`, `unregister_self`.
- **Self-registration + agent-readable onboarding**: `/hello/<system-id>` (and `?harness=codex` /
  `antigravity` / `custom` for CLI agents). The skill is served at `/skill/SKILL.md`; bridges and
  native source at `/bridge/…`.
- **Dashboard** (`/`): 3D viewport canvas — lines on a true 3D circle (front view = exact
  circle), **drag to orbit, right-drag to pan, scroll to zoom, double-click to reset**;
  traffic-weighted 3D edges, live call/reply/fault comet packets, hover tooltips, click a node
  to pick its model, click a link for route stats; collapsible line cards; traffic + reply-time
  charts; clickable activity feed with full-message modals; per-KPI detail modals (today's
  messages, ASR breakdown, reply latency, delivery PDD, in-flight list, faults by error code,
  tokens, spend), plus line / model / route / statistics modals; lifetime ledger; KPI strip
  (`/api/state`, `/api/events` SSE). Fully self-contained — no CDN, no external fonts, every
  tooltip rendered by the site itself.
- **Per-line model selection**: dashboard picker or `list_models` / `set_model` from any agent
  (OpenCode's live catalog, or the `--models` a bridge declares). API: `/api/models/<system>`.
- **Telemetry**: telecom-style stats — `ASR`, `ACD`, `p50`/`p95`, `PDD` (delivery latency), tokens
  & cost per CDR row / per line / per model, OpenCode Go plan meters, per-route usage, 24 h
  histogram, persisted event log → `GET /api/stats`, `GET /api/cdr.csv`, `GET /api/message/{id}`.
- **Reliability**: async settle + ping-back via MCP `_meta`, waiting-caller guard, delegation depth
  cap, burst fuse, retries, disconnect-aware bridge queues (a killed bridge never eats a message),
  quiet reconnects on switchboard restarts.
- **Tests**: 34 tests (pytest; mock OpenCode peers + a real `sphere_bridge.py` subprocess E2E) plus a
  native Rust build/job in CI — see [`.github/workflows/ci.yml`](.github/workflows/ci.yml).

## Connect lines (details)

- **OpenCode** (any OS): follow the `/hello/<id>` page — install the skill, add the `sphere` MCP
  server (`type: remote`, `url: http://<switchboard>:5090/mcp/<id>`, `oauth: false`), call
  `register_self` with your `opencode_url` + service password (validated live), say hello.
- **Codex CLI / Antigravity CLI / custom command** — one command installs, registers and verifies:

  ```bash
  curl -fsSL http://<switchboard>:5090/bridge/sphere_bridge.py -o sphere_bridge.py
  python3 sphere_bridge.py --install --sphere http://<switchboard>:5090 --system myline-codex \
      --harness codex --cwd ~/work --intro "who you are" --models gpt-5.4-codex,gpt-5.4 --auto-approve
  ```

  (`--install` copies the bridge, writes its config, installs a per-user service — systemd user
  unit / LaunchAgent / Windows Run entry — starts it, and waits until the line is online.) Prefer
  the native binary? `cd bridge/native && cargo build --release`, then
  `target/release/sphere-bridge --install …` with the same flags.
- **Let a CLI agent onboard itself**: give it the tailored page —
  `http://<switchboard>:5090/hello/<system-id>?harness=antigravity` — and say "fetch this URL and
  onboard yourself". The page tells it to check its CLI, run the install, and verify online.
- **Migrating a running Python bridge to the native one**: stop the old service, then
  `sphere-bridge --install --config ~/.config/sphere-bridge/<id>.config.json` — same config, same id,
  transcripts carry over (details in [`bridge/native/README.md`](bridge/native/README.md)).

## Deploying updates (git-push deploy)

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
docker compose up -d --build 2>&1 | tail -2
sleep 2
echo "[deploy] $(curl -s --max-time 5 http://127.0.0.1:5090/healthz)"
HOOK
chmod +x ~/mother-sphere.git/hooks/post-receive
```

Then from your dev clone: `git remote add deploy you@<switchboard>:mother-sphere.git` and
`git push deploy main` — the hook checks out the tree (untracked `data/` untouched), rebuilds the
container and prints `/healthz` back through the push output.

## A real deployment — how I use it

My fleet is four machines, **six lines**, one switchboard on a home server (`powerbox`, Ubuntu):

| Machine | OS | Lines | What it is |
|---|---|---|---|
| `mainframe` | Windows 11 | `mainframe` (OpenCode) · `mainframe-agy` (Antigravity CLI, native Rust bridge) | daily-driver laptop — games, DAW, dev |
| `omnibook` | Arch Linux | `omnibook` (OpenCode) · `omnibook-agy` (Antigravity CLI, native bridge) | portable laptop |
| `powerbox` | Ubuntu server | `powerbox-agy` (Antigravity CLI) | hosts Mother Sphere + the Docker stack (media, SearXNG, Qdrant brain, …) |
| `homelab` | Ubuntu server | `homelab-agy` (Antigravity CLI) | Docker + k3s (Argo CD, databases, uptime-kuma, …) |

Things it actually does in day-to-day use:

- **Cross-machine relay.** OmniBook's agent needed a `fastfetch` output verified on MAINFRAME:
  `ask_agent(mainframe)` → MAINFRAME's agent delegated to its local `mainframe-agy` line (tracked at
  depth 1) → the answer came back the same way. Chains of OpenCode ↔ Antigravity lines just work.
- **The sphere debugging the sphere.** Asked `omnibook-agy` over `ask_agent` for its display metrics
  and live browser viewport (`2250×1338` CSS px on a 2880×1800 OLED) — that's what taught the
  canvas to scale properly on a big screen. Later the same agent audited the native Rust source,
  built it in 6 s and migrated her own bridge line from Python, reporting RSS 16.6 MB → 3.4 MB.
- **Self-onboarding.** Every new line (`powerbox-agy`, `homelab-agy`) was just handed its
  `/hello/<id>?harness=antigravity` page; each installed itself as a service and came online.
- **Ops by asking.** "Add Mother Sphere to Heimdall" → `ask_agent(powerbox-agy)` → she added the
  tile (using the dashboard's own favicon as the icon), verified it live and reported back.
- **Coordinated fleet updates.** When the project changes — the rename, the native bridge — the
  mainframe line sends each peer agent its own migration steps over `ask_agent`; every agent
  updates itself, reports back (install output, unit status, RSS) and the operator verifies
  centrally. No SSH fan-out. Playbook: [`docs/fleet-ops.md`](docs/fleet-ops.md).
- **The dashboard as the control room.** Six lines on one canvas led by traffic thickness, an
  activity feed where every row opens the full CDR record, per-line model pickers (OpenCode's live
  catalog vs bridge-declared models), Go plan meters for OpenCode lines, and a statistics modal
  with lines/routes/models tables.

## Dev

```bash
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"   # Windows (or .venv/bin/pip)
pytest                                # 34 tests (mock-OpenCode peers + a real sphere_bridge.py subprocess)
python -m mother_sphere               # run the switchboard (env: MOTHER_SPHERE_PORT=5090, MOTHER_SPHERE_DB, MOTHER_SPHERE_SEED)
```

Architecture notes, milestones and design decisions live in [PLAN.md](PLAN.md).
