# Mother Sphere

> Project codename / repo / Python package: `eve-call` · `eve_call`. **Mother Sphere** is the switchboard's face (MCP server name `sphere`).

Cross-instance **meta-harness** for the Eve OpenCode instances — the switchboard that connects them, plus a Jarvis-style control panel.

Every connected Eve (MAINFRAME, OmniBook, …) is a full autonomous harness; they message each other **like colleagues** — a question, a task, research, an ongoing back-and-forth. Mother Sphere is the telephone exchange in between: directory, circuits, call setup, reply matching, fault handling, call-detail records.

- **Runs on**: powerbox (Ubuntu, Docker), reachable over Tailscale (`100.125.64.7`), port **5090**
- **For each Eve**: registered as a remote MCP server named `sphere` → tools like `ask_eve`, `list_eves`, `eve_thread`
- **Self-registration**: a new system just points at `/mcp/<system-id>` + the skill, then says "register yourself on Mother Sphere" — no config edits on the server (`register_self`, validated via `/api/info`)
- **Onboarding link**: give a new Eve one URL — `http://<powerbox>:5090/hello` (or `/hello/<system-id>`) — an agent-readable markdown page that walks it through skill download → MCP connect → register → say hello (skill served at `/skill/SKILL.md`)
- **Skill**: [`skills/sphere/SKILL.md`](skills/sphere/SKILL.md) — copy to `~/.config/opencode/skills/sphere/` on each instance
- **Dashboard**: Jarvis-style live panel at `/` — node graph with animated message/reply pulses, line cards, CDR feed, stats, alarms (`/api/state`, `/api/events` SSE)
- **Per-line model selection**: click a line card's MODEL button → searchable picker (type to filter name/provider/id/variant), or ask any Eve (`sphere` tools `list_models` with optional `query` / `set_model`); API `/api/models/<system>` (+ `?q=`)
- **Telemetry**: usage logging + telecom stats — `ASR`, `ACD`, `p95`, `PDD` (delivery), tokens & cost (per CDR row, per line, `by_model`), Go **plan usage** meters (`/api/experimental/usage/limits` → `go.rolling/weekly/monthly`), per-line and per-route usage, 24h traffic histogram, persisted event log → `GET /api/stats`, `GET /api/cdr.csv`
- **Status**: **M3** — core switchboard + self-registering registry + `/hello` onboarding + async ping-back/inbox/guardrails + dashboard; 17 tests against mock OpenCode peers. See [PLAN.md](PLAN.md) for architecture, fault handling and milestones.

## Deploy (powerbox)

```bash
# from the repo (or scp the tree to ~/mother-sphere on powerbox)
cd ~/mother-sphere && docker compose up -d --build
# live at http://100.125.64.7:5090  (dashboard /, MCP /mcp/<system-id>, onboarding /hello/<system-id>)
```

## Dev

```bash
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"   # Windows (or .venv/bin/pip)
pytest                                # 17 mock-OpenCode tests (registration, round-trip, async, depth, dashboard/SSE)
python -m eve_call                    # run the switchboard (env: EVE_CALL_PORT=5090, EVE_CALL_DB, EVE_CALL_SEED)
```
