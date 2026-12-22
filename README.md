# Mother Sphere

[![CI](https://github.com/namanyt/mother-sphere/actions/workflows/ci.yml/badge.svg)](https://github.com/namanyt/mother-sphere/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

> Project codename / repo / Python package: `eve-call` → `eve_call`. **Mother Sphere** is the switchboard's face (MCP server name `sphere`).

**Harness-agnostic** cross-instance meta-harness for Eve instances — the switchboard that connects them, plus a Jarvis-style control panel.

![Mother Sphere — Link Control dashboard](docs/screenshots/dashboard.png)

*Click any activity row (or a line's ⓘ / model chip / KPI) for the full, untruncated details:*

![Message detail modal](docs/screenshots/message-modal.png)

Every connected Eve (MAINFRAME, OmniBook, …) is a full autonomous harness; they message each other **like colleagues** — a question, a task, research, an ongoing back-and-forth. Mother Sphere is the telephone exchange in between: directory, circuits, call setup, reply matching, fault handling, call-detail records. It doesn't care what the agent runs on.

- **Runs on**: powerbox (Ubuntu, Docker), reachable over Tailscale (`100.125.64.7`), port **5090**
- **Harness adapters** (`src/eve_call/harnesses/`): the conversation engine only speaks a normalized contract (`health`, `create_session`, `send`, `poll_reply`, `wait_for_activity`, `list_models`, `resolve_model`, `switch_model`, `usage_limits`).
  - **OpenCode** — native (`OpenCodeAdapter`): direct HTTP API, session synthetic messages, idle-gated replies, tokens/cost, Go plan meters, live model catalog.
  - **CLI harnesses** — via **bridge** (`BridgeAdapter` + `bridge/eve_bridge.py`): single-file, stdlib-only, outbound-only program that wraps **Codex CLI**, **Antigravity CLI** (`agy`), or any command (`--harness custom --command-json …`), long-polls the switchboard, keeps thread memory (native Codex threads + transcript replay) and posts replies with token usage. Launchers in `bridge/launchers/`, guide in [`bridge/README.md`](bridge/README.md).
- **For each Eve**: registered as a remote MCP server named `sphere` → tools like `ask_eve`, `list_eves`, `eve_thread`, `eve_inbox`, `set_status`, `list_models`, `set_model`
- **Self-registration (OpenCode)**: a new system points at `/mcp/<system-id>` + the skill, then says "register yourself on Mother Sphere" (`register_self`, validated via `/api/info`)
- **Onboarding link**: `http://<powerbox>:5090/hello` (or `/hello/<system-id>`) — markdown page walking through skill → MCP connect → register → hello, plus the bridge path for non-OpenCode harnesses. Skill served at `/skill/SKILL.md`; bridge program at `/bridge/eve_bridge.py` (+ launchers, README)
- **Skill**: [`skills/sphere/SKILL.md`](skills/sphere/SKILL.md)
- **Dashboard**: Jarvis-style live panel at `/` — node graph with message/reply pulses, line cards (online LED, harness badge, stat grid, Go plan meters for OpenCode lines, model picker), routes strip, traffic + reply-time charts, CDR activity feed, lifetime ledger, KPI strip (`/api/state`, `/api/events` SSE)
- **Per-line model selection**: click a line card's MODEL button → searchable picker, or ask any Eve (`list_models` with optional `query` / `set_model`); API `/api/models/<system>` (+ `?q=`). Works for OpenCode catalogs and bridge-declared models (`--models a,b`).
- **Telemetry**: usage logging + telecom stats — `ASR`, `ACD`, `p95`, `PDD` (delivery), tokens & cost (per CDR row, per line, `by_model`), Go **plan usage** meters (`/api/experimental/usage/limits` → `go.rolling/weekly/monthly`), per-line and per-route usage, 24h traffic histogram, persisted event log → `GET /api/stats`, `GET /api/cdr.csv`
- **Status**: core switchboard + registry + `/hello` onboarding + async ping-back/inbox/guardrails + dashboard + token/plan telemetry + per-line model selection + harness abstraction & CLI bridge; **34 tests** against mock OpenCode peers and a real `eve_bridge.py` subprocess. See [PLAN.md](PLAN.md).

## Connect a line

- **OpenCode** (any OS): open `/hello/<system-id>`, follow the 4 steps (skill, MCP server `sphere`, `register_self`, say hello).
- **Codex CLI / Antigravity CLI / custom command** (any machine with Python 3.8+):

  ```bash
  curl -fsSL http://100.125.64.7:5090/bridge/eve_bridge.py -o eve_bridge.py
  python3 eve_bridge.py --sphere http://100.125.64.7:5090 --system myline-codex \
      --harness codex --cwd ~/work --intro "who you are" --models gpt-5.4-codex,gpt-5.4 --auto-approve
  ```

  …or use `bridge/launchers/start-codex-eve.sh <system-id> …` / `start-antigravity-eve.sh`. Add `--install` to install it as a per-user service (systemd/LaunchAgent/Run-key) and verify online. See [`bridge/README.md`](bridge/README.md) for flags, service units and the protocol.

- **Let a CLI agent onboard itself**: hand it its tailored page — `http://100.125.64.7:5090/hello/<system-id>?harness=antigravity` (or `?harness=codex` / `?harness=custom`) — and say "fetch this URL and onboard yourself". The page has it run `eve_bridge.py --install …`, which installs the background service, registers the line and waits until it's online; the human only needs to give it the URL.

## Deploy (powerbox)

```bash
git push powerbox main
```

Powerbox hosts a bare repo (`~/mother-sphere.git`) whose `post-receive` hook checks out
`~/mother-sphere` (untracked `data/` stays untouched), runs `docker compose up -d --build`, waits
and prints `/healthz` back through the push output — the box deploys herself. Live at
`http://100.125.64.7:5090` (dashboard `/`, MCP `/mcp/<system-id>`, onboarding `/hello/<system-id>`,
bridge `/bridge/eve_bridge.py`). The local repo's `powerbox` remote uses `core.sshCommand` with
the `id_25519` key. From powerbox itself: `cd ~/mother-sphere && docker compose up -d --build`.

## Dev

```bash
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"   # Windows (or .venv/bin/pip)
pytest                                # 34 tests (mock-OpenCode peers + a real eve_bridge.py subprocess)
python -m eve_call                    # run the switchboard (env: EVE_CALL_PORT=5090, EVE_CALL_DB, EVE_CALL_SEED)
```
