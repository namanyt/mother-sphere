# Testing

The suite is pytest-based, runs entirely in-process (no external services, no network), and
exercises the real FastAPI app, the real MCP stack, the real bridge subprocess — everything except
OpenCode itself, which is replaced by a scriptable in-process mock.

```bash
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"   # .venv/bin/pip on Linux/macOS
pytest -q                                                        # 43 tests
```

Other checks in CI:

```bash
node --check src/mother_sphere/static/app.js   # JS syntax (dev sanity)
node --check src/mother_sphere/static/viz.js
cargo build --release --locked --manifest-path bridge/native/Cargo.toml       # native bridge
./bridge/native/target/release/sphere-bridge --version                       # smoke test
```

---

## 1 · Test harness

### `tests/conftest.py` — the `env` fixture

For each test the `env` fixture:

1. starts two **mock OpenCode peers** (`MockState("pw-main")` as `mainframe`,
   `MockState("pw-omni")` as `omnibook`) as uvicorn servers on ephemeral ports;
2. builds the Mother Sphere app with a temp SQLite file, `seed_path=None` and
   `presence_interval=3600` (so the presence loop doesn't race the tests);
3. starts the app itself with uvicorn in the same event loop;
4. yields `{base, app, core, mcp(sid), mocks}` and tears all three servers down afterwards.

`core` is `app.state.core` (`Core(settings, store, hub, registry, conv)`) — tests can manipulate
state directly (e.g. the burst fuse or `conv.shutdown`).

### `tests/helpers.py`

| Helper | Purpose |
| --- | --- |
| `mcp_session(url)` | async context manager: `streamable_http_client` + `ClientSession` handshake against `/mcp/<id>` |
| `call_json(session, name, _meta=None, **args)` | calls a tool, joins text content parts, parses the JSON result |
| `register(env, sid, mock_name=None, *, password, intro, tags, url, label)` | calls `register_self` through a fresh MCP session against a mock peer |

`_meta` is how tests simulate OpenCode's `_meta["ai.opencode/sessionID"]` (pass
`_meta={"ai.opencode/sessionID": "ses_…"}` to `call_json`).

### `tests/mock_opencode.py`

A tiny FastAPI app mirroring only the OpenCode V2 routes the switchboard uses:

- `GET /api/info`, `POST /api/session`, `POST /api/session/{id}/synthetic`,
  `POST /api/experimental/session/{id}/wait`, `GET /api/session/{id}/message?order=desc&limit=N`
- plus the model routes (`/api/model`, `/api/model/default`, `/api/session/{id}/model`) and
  `/api/experimental/usage/limits` for the model / plan tests.

`MockState` is scriptable: `reply_behavior(session) -> str`, `work_delay`, `fail_next`
(`[(status, path_fragment)]` one-shot failures), `received[]` log, token usage/cost defaults,
a 5-model catalog (with variants, an `enabled:false` entry, and two same-id different-provider
models for the ambiguity test), `usage_limits` with Go rolling/weekly/monthly meters. It enforces
Basic auth `opencode:<password>` and produces messages in OpenCode's shape: the synthetic message
(with `id`), then `assistant` (content parts, tokens, cost, model), then an `idle` message with
`outcome`.

---

## 2 · What each file covers

| File | Tests | Focus |
| --- | --- | --- |
| `tests/test_m1.py` | 8 | Core conversation: health + registration + directory; round-trip + thread; clarifying-question multi-turn; `steer` mid-turn; faults + session recovery (401, 503 retry, 404 session re-create, offline); timeout is not cancel; waiting guard; `/hello` onboarding + skill endpoints |
| `tests/test_m2.py` | 8 | Async + guardrails: async reply pings caller session via `_meta`; inbox fallback without caller session; timeout → late reply settles and pings; `set_status` + `list_agents`; `unregister_self`; depth guard (depth ≤ 3); burst fuse; `extract_reply` idle-gating unit test |
| `tests/test_m3.py` | 6 | Dashboard & API: UI/state endpoint; SSE stream emits events; `/api/message/{id}` full detail (450/900-char texts survive vs 300-char snapshot; 404); `/api/messages` filters + brief shape; timezone config/`?tz=` for state + date-only `since` + hourly buckets; `fail_unresolved` marks stale pending messages |
| `tests/test_files.py` | 5 | File attachments: raw upload/download API; `ask_agent(files=…)` reads the sender's file and delivers a native OpenCode prompt attachment; `attach_file` on sync replies; async reply files in notification/inbox/thread; bridge queue/outcome file ids; Python bridge marker stripping |
| `tests/test_models.py` | 3 | Model selection: `list_models` / `set_model` tools (catalog, variants, `default` reset, unknown/ambiguous/bad-variant errors, session switching); HTTP `/api/models` GET/POST + state; server-side query filter |
| `tests/test_telemetry.py` | 1 | Usage telemetry: tokens/cost recorded per CDR row; stats totals, `by_system`, `by_route`, `by_model`; `/api/stats`; CSV export columns |
| `tests/test_tokens_plan.py` | 1 | Tokens/cost + plan meters: usage from mock assistant messages lands in stats; Go plan meters fetched on registration and returned by `/api/stats` |
| `tests/test_bridge.py` | 11 | Bridge lines: round-trip + telemetry over `/api/bridge/*`; presence/heartbeat/offline (`peer_offline`); registration guards (409 for OpenCode id) + bridge model selection; bridge script argv presets + Codex JSONL parser; **real `sphere_bridge.py` subprocess E2E** with the `custom` echo harness; service plans + `--dry-run` unit test (linux/darwin/windows); `/hello` bridge onboarding pages; subprocess E2E in `--config` file mode; restart grace + quiet re-registration (no noisy events); dead long-poll doesn't swallow an inbox item (ghost-poll regression); unanswered `wait=false` fails after the settle window (`no_reply`) |

---

## 3 · How the bridge E2E tests work

`test_sphere_bridge_program_custom_harness_end_to_end` and the config-file variant launch the
actual `bridge/sphere_bridge.py` as a subprocess:

- `--harness custom --command-json '["python3",".../echo_agent.py","--prompt","{prompt}"]'` — the
  echo agent is a tiny script that prints a deterministic answer (no LLM needed);
- the bridge registers itself against the test switchboard, long-polls for work, runs the echo
  agent, posts the outcome back;
- the test sends messages through the MCP tools of another registered line and asserts the reply,
  telemetry, transcript state file, and clean `--uninstall`.

These tests are marked to run on the host's Python (`sys.executable`), so they work on Windows
and Linux alike.

The service-installer tests (`test_bridge_script_service_plans_and_dry_run`) don't touch the
system: they call `service_plan(...)` for each platform and assert the unit/plist/Run-key content,
and run the CLI with `--dry-run` to confirm it prints the plan and changes nothing.

---

## 4 · CI

`.github/workflows/ci.yml` runs on every push to `main` and every pull request:

| Job | Steps |
| --- | --- |
| **Python tests (switchboard + bridges)** | checkout → Python 3.12 → `pip install -e ".[dev]"` → `pytest -q` |
| **Native bridge (Rust, zero deps)** | checkout → `cargo build --release --locked --manifest-path bridge/native/Cargo.toml` → `./bridge/native/target/release/sphere-bridge --version` |

The JavaScript has no build step (checked manually with `node --check` before commits), and the
canvas has no browser test harness — UI changes are verified live (Playwright measurements of
canvas geometry, label collisions and overflow — see [dashboard](dashboard.md)).

---

## 5 · Adding tests

- **New engine behaviour**: add a test in the matching `test_m*.py` using the `env` fixture and
  `mcp_session`/`call_json`/`register`; script the mock peer with `reply_behavior`, `work_delay`
  or `fail_next` instead of hitting the network.
- **New HTTP route**: call it through `env["base"]` with `httpx.AsyncClient` (or the MCP helper
  for `/mcp` tools).
- **New bridge feature**: unit-test parser/argv functions directly (`sphere_bridge` is importable —
  it's a single module) and add an E2E only if the line-level behaviour changed; keep E2E
  commands dependency-free (the echo agent is the model).
- Keep tests deterministic: no real sleeps longer than a few hundred ms — prefer `work_delay`
  small values and `timeout_s` values in the low seconds.
