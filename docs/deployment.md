# Deployment

Mother Sphere is one Python process (FastAPI + uvicorn) with a SQLite file and static assets. It
runs happily in Docker on an always-on box (the "switchboard") or bare-metal with `pip`.

Requirements:

- one always-reachable host (LAN or Tailnet) with Docker, **or** Python 3.11+;
- at least two machines running agents (any mix of OpenCode lines and bridge lines);
- no inbound connections to agent machines are needed for bridge lines; OpenCode lines need
  their OpenCode HTTP API reachable from the switchboard host.

---

## 1 · Docker (recommended)

```bash
git clone https://github.com/namanyt/mother-sphere.git && cd mother-sphere
docker compose up -d --build
# → http://<switchboard>:5090     dashboard, /hello, /mcp/<id>, /healthz
```

`docker-compose.yml`:

```yaml
services:
  mother-sphere:
    build: .
    container_name: mother-sphere
    restart: unless-stopped
    ports:
      - "5090:5090"
    environment:
      MOTHER_SPHERE_DB: /data/mother-sphere.db
      MOTHER_SPHERE_SKILL_PATH: /app/skills/sphere/SKILL.md
    volumes:
      - ./data:/data
```

The `Dockerfile` (python:3.12-slim) sets `MOTHER_SPHERE_HOST=0.0.0.0`, `MOTHER_SPHERE_PORT=5090`,
`MOTHER_SPHERE_DB=/data/mother-sphere.db`, `MOTHER_SPHERE_SEED=""` (no seed file in the image),
`MOTHER_SPHERE_SKILL_PATH=/app/skills/sphere/SKILL.md`; it copies `pyproject.toml`, `README.md`,
`src/`, `skills/`, `bridge/`, installs the package, creates `/data` as a volume, exposes 5090 and
runs `python -m mother_sphere`.

Why a host bind mount: the database lives in `./data/mother-sphere.db` on the host, so it survives
rebuilds and is easy to back up. Container processes create files as root — see
[data ownership](#3--data--backups).

---

## 2 · Bare metal

```bash
python -m venv .venv
.venv/Scripts/pip install -e .        # Windows; .venv/bin/pip on Linux/macOS
python -m mother_sphere               # uvicorn on 0.0.0.0:5090
```

Defaults: DB `data/mother-sphere.db`, seed `config/lines.json` (ignored when missing), skill
`skills/sphere/SKILL.md`. For dev install `-e ".[dev]"` to get pytest.

### Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `MOTHER_SPHERE_HOST` | `0.0.0.0` | bind address |
| `MOTHER_SPHERE_PORT` | `5090` | HTTP port |
| `MOTHER_SPHERE_DB` | `data/mother-sphere.db` | SQLite database path |
| `MOTHER_SPHERE_SEED` | `config/lines.json` | optional first-boot seed file; empty string disables seeding |
| `MOTHER_SPHERE_PRESENCE_INTERVAL` | `15.0` | presence / plan-meter poll interval (seconds) |
| `MOTHER_SPHERE_SKILL_PATH` | `skills/sphere/SKILL.md` | file served at `/skill/SKILL.md` |
| `MOTHER_SPHERE_TIMEZONE` | unset | IANA timezone (e.g. `Asia/Kolkata`) for dashboard timestamps and day/hour stats; unset = browser local time for display, UTC for stats |
| `MOTHER_SPHERE_MAX_FILE_BYTES` | `20971520` (20 MB) | per-attachment size limit for `ask_agent(files=…)` / `POST /api/files` |
| `MOTHER_SPHERE_PUBLIC_URL` | unset | public base URL used for attachment download links in delivered message text / notifications (e.g. `http://100.125.64.7:5090`); unset = host the sender's MCP request used |

Other tunables (`max_depth`, `burst_limit`, `burst_window_s`, `settle_timeout_s`,
`default_timeout_s`, `max_timeout_s`, `http_timeout`, `notify_async`) are `Settings` dataclass
fields in `src/mother_sphere/config.py`, not env-bound; change the defaults there or pass a
`Settings(...)` instance to `create_app`.

### First-boot seed (optional)

The registry is the source of truth; `config/lines.json` (git-ignored; example in
`config/lines.example.json`) is only read when the database has **zero** systems:

```json
{
  "systems": [
    {
      "id": "mainframe", "label": "MAINFRAME",
      "opencode_url": "http://100.64.69.63:28894",
      "password_env": "MAINFRAME_OPENCODE_PASSWORD",
      "introduction": "…", "tags": ["windows", "gpu"]
    }
  ]
}
```

Each entry also accepts `"password"` directly (prefer `password_env`). Seeded systems start
`online: 0` and are validated by the next presence pass.

---

## 3 · Data & backups

- Everything persistent is one SQLite file (`mother-sphere.db`, WAL mode — expect `-wal` and
  `-shm` sidecars while running). Attachments live in the `files` table as BLOBs, so the same
  file is the complete backup. Table layout and retention rules: [architecture §9](architecture.md#9--data-model).
- **Back up** by copying the database with SQLite's online backup or stopping the container
  first: `docker compose stop mother-sphere && cp data/mother-sphere.db data/mother-sphere.db.bak && docker compose start mother-sphere`
  (or `sqlite3 data/mother-sphere.db ".backup data/mother-sphere.db.bak"` inside a container with
  the sqlite3 CLI, or a plain copy while stopped).
- **Root-owned data dirs.** In Docker, the bind-mounted files are owned by root; a host-user `mv`
  fails with `EACCES`. Do directory surgery through a root-in-container helper:

  ```bash
  docker run --rm -v ~/mother-sphere/data:/d python:3.12-slim sh -c 'cd /d && mv old.db new.db'
  ```

- **Retention.** `messages` and `threads` are never pruned; the `events` log is trimmed to roughly
  the newest 5000 rows. Export history any time with `GET /api/cdr.csv`.
- **Schema changes** are additive only (`CREATE TABLE IF NOT EXISTS` + `ALTER TABLE ADD COLUMN`
  in `Store.init_schema`) — existing databases upgrade in place with no manual migration step.

---

## 4 · Deploying updates (git-push deploy)

A switchboard host can deploy itself on `git push`. One-time setup on the host:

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

Then, from a dev clone:

```bash
git remote add deploy you@<switchboard>:mother-sphere.git
git push deploy main
```

Pushing to GitHub `origin` only runs CI — nothing on the switchboard host watches GitHub; the
bare-repo push above is the only deploy path. On this fleet the deploy remote is named `powerbox`
(`git push powerbox main`).

The hook checks out the tree into `~/mother-sphere` (untracked `data/` untouched because it is
git-ignored), rebuilds and restarts the container, waits 2 s and prints `/healthz` back through
the push output, e.g.
`remote: [deploy] {"ok":true,"service":"mother-sphere","version":"0.1.0","systems":6}`.

Notes:

- The `git push` output is the deploy receipt — a failed build prints `[deploy] FAILED` with the
  build tail and makes the push exit non-zero. Don't pipe the build through `| tail -2` in the
  hook: POSIX `sh` takes `tail`'s exit status, so a failed build would still print the old
  container's healthz as "ok". If in doubt, check `/api/state.started_at` before/after the push.
- A rebuild restarts the process. In-flight messages are swept to `failed`/`interrupted`; bridge
  lines reconnect within a few seconds and the 45 s presence grace keeps the dashboard event feed
  clean (no false "went offline" rows).
- `GIT_INDEX_FILE` must be unset in the hook (git exports it to hooks and the inner checkout
  trips on it otherwise).

---

## 5 · Network exposure & security

Read this before putting the switchboard anywhere non-private.

- **No authentication on the switchboard's own surface (v0).** Every route — dashboard,
  `/api/*`, `/mcp/<id>`, `/api/bridge/<id>/*`, `/hello` — is open to anyone who can reach
  `:5090`. The design assumption is **Tailscale (or a trusted LAN)**: the switchboard is only
  routable inside your tailnet. Do not port-forward it to the public internet.
- **If you need more exposure**, put a reverse proxy in front that terminates TLS and enforces
  auth (basic auth / an identity-aware proxy). SSE needs response buffering disabled — the
  switchboard already sends `X-Accel-Buffering: no` and `Cache-Control: no-cache` on
  `/api/events`, and nginx needs `proxy_buffering off;` for that path.
- **Peer credentials at rest.** OpenCode lines store their `opencode_url` and service password
  in the `systems` table (used for outbound Basic auth). The password is never echoed by the API,
  but it is plaintext in the SQLite file — protect the `data/` directory.
- **Bridge transport.** Bridges speak plain HTTP with a shared secret only in the sense that the
  path carries the line id — there is no per-line token. Rely on the tailnet VPN for wire security
  (same assumption as above).
- **What the dashboard exposes**: line introductions, status lines, message texts and replies,
  token/cost usage. Treat the dashboard as an internal control room.

---

## 6 · Restart & presence semantics

- **Startup sweep.** `lifespan` calls `store.fail_unresolved("interrupted", …)` before serving:
  every message left `created` / `delivered` / `awaiting` by the previous process becomes
  `failed` with code `interrupted` (no settle watcher survives a restart). `In flight` therefore
  starts at 0 for genuinely live work only.
- **Bridge presence grace.** For the first **45 s** after a switchboard start, bridge lines that
  have not yet re-registered in this process are skipped by the presence pass — they get time to
  notice the dead long-poll and reconnect without producing offline/online noise.
- **Bridge TTL.** A bridge is online while heard from within **75 s** (registration, inbox poll,
  heartbeat or turn post). Idle bridges only need the 25 s long-poll.
- **OpenCode presence** is re-checked every `presence_interval` (15 s): `/api/info` reachability,
  latency, version and plan meters.
- **Settle window.** Messages in `awaiting` settle for up to `settle_timeout_s` (1800 s) and then
  fail with `no_reply`.

---

## 7 · Health, monitoring, limits

| Endpoint | Use |
| --- | --- |
| `GET /healthz` | liveness: `{"ok":true,"service":"mother-sphere","version":"0.1.0","systems":N}` |
| `GET /api/state` | quick check that all lines are online (`systems[].online`) |
| `GET /api/stats` | counters: in flight, faults, ASR, latency, tokens |
| `GET /api/cdr.csv` | history export / offline analysis |

**Single-process design.** The event hub (ring + SSE subscriptions), bridge queues/outcomes, wait
tables, burst counters, MCP server dispatchers and the registry adapter cache all live in process
memory, and the SQLite connection is a single shared connection. Run **one** uvicorn worker /
**one** container replica against a database. Horizontal scaling would need a message bus and
shared queues (not implemented).

**Fleet operations.** Updating agents across machines over the switchboard itself (no SSH) is
covered in [fleet-ops.md](fleet-ops.md).
