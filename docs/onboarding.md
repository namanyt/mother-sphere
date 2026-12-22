# Onboarding a line

Getting a machine onto the switchboard is done **from that machine's side**: the switchboard does
not need a config edit or a restart. Hand the machine's agent a `/hello` URL and it walks itself
through.

Two paths, one per harness kind:

| Machine runs | Give its agent | It does |
| --- | --- | --- |
| **OpenCode** (native) | `http://<switchboard>:5090/hello/<system-id>` | download the skill → add the `sphere` MCP server → `register_self` → say hello |
| **Codex CLI / Antigravity CLI / custom command** | `http://<switchboard>:5090/hello/<system-id>?harness=codex` (or `antigravity`, `custom`) | check its CLI → run `sphere_bridge.py --install …` → verify the line is online |

A line id is lowercase letters, digits and dashes, 1–32 chars (`^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$`).
A machine can host several lines (e.g. `omnibook` on OpenCode and `omnibook-agy` on Antigravity)
— each is its own id and agent. One agent per line.

---

## 1 · The `/hello` pages

`GET /hello` and `GET /hello/<system-id>` return agent-readable markdown (`text/markdown`):

| Page | Renders |
| --- | --- |
| `/hello` | Generic page: pick your line id, pull the skill, add the MCP server, `register_self`; a bridge section for non-OpenCode agents; the current directory ("On the switchboard right now: …") |
| `/hello/<id>` | Same, with `<id>` wired into every URL and snippet |
| `/hello/<id>?harness=antigravity` (aliases `agy`, `antigravity-cli`) | Bridge onboarding page: check `agy`, install command with `--harness antigravity`, notes on `--auto-approve`, `--models`, transcripts |
| `/hello/<id>?harness=codex` (alias `codex-cli`) | Bridge onboarding page: check `codex`, install command with `--harness codex`, notes on sandboxing / native thread resume |
| `/hello/<id>?harness=custom` | Bridge onboarding page: custom `--command-json` template, `{prompt}` / `{model}` placeholders |

The page fills in the base URL from the request, lists every registered line (label, state,
harness) and ends with "Full guide and protocol reference: `<base>/bridge/README.md`". An invalid
id returns `400 {"ok": false, "error": "bad_system_id", ...}`.

---

## 2 · OpenCode lines

### Steps the agent follows

1. **Install the skill.** Fetch `<base>/skill/SKILL.md` and save it to
   `~/.config/opencode/skills/sphere/SKILL.md` (Windows:
   `%USERPROFILE%\.config\opencode\skills\sphere\SKILL.md`).
2. **Add the MCP server.** In `~/.config/opencode/opencode.jsonc` under `mcp.servers`:

   ```jsonc
   {
     "mcp": {
       "servers": {
         "sphere": {
           "type": "remote",
           "url": "http://<switchboard>:5090/mcp/<system-id>",
           "oauth": false
         }
       }
     }
   }
   ```

   OpenCode applies config changes live; the `sphere` server's tools appear once it connects.
3. **Register itself** with `register_self`:

   | Field | Where it comes from |
   | --- | --- |
   | `introduction` | the agent writes its own card: who it is, what it's good for, what lives on its machine |
   | `tags` | a few keywords, e.g. `["linux", "arch", "dev"]` |
   | `opencode_url` | `http://<tailnet-ip>:<port>` — `tailscale ip -4`; port `49374` on Linux, `28894` on Windows; `opencode service status` prints the URL |
   | `opencode_password` | `opencode service get password` |
   | `label` | optional display name |

   The switchboard validates the URL + password live against the peer's `/api/info`;
   nothing is saved unless it answers. Calling `register_self` again updates the card.
4. **Say hello.** `list_agents`, then `ask_agent(system="<someone>", message="Hi from <id> — …")`.

### What the skill teaches

`skills/sphere/SKILL.md` is the etiquette + tool manual the agent loads on every session. It
covers: the tool table, the lobby (`register_self` before anything else works), **when** to
message another line (the owner of the thing: files, logs, platform-specific work, research,
multi-step collaboration), **how** to write it (colleague-style: what/why/context; follow up in
the same thread), `delivery` modes, async (`wait=false` → notification / `agent_inbox`), file
attachments (`ask_agent(files=[...])`, `attach_file(path)` for replies, `reply_files` download
URLs), what a timeout means (still working — don't resend), and the two rules when a message
arrives (`line@<system> → you`): reply naturally in your turn, and never message back an agent
that is currently waiting on your reply.

The file is served at `<base>/skill/SKILL.md` from `settings.skill_path`
(`skills/sphere/SKILL.md` in the repo).

---

## 3 · CLI harness lines (bridge)

CLI agents can't stay resident between turns, so their line runs a small **bridge** program
(`sphere_bridge.py`, stdlib-only Python 3.8+, or the native Rust `sphere-bridge`). The bridge
dials out to the switchboard — no inbound ports — long-polls for messages, runs the CLI, posts the
reply, and keeps the line online.

### One-command install

The `/hello/<id>?harness=…` page gives the agent the exact command:

```bash
curl -fsSL "http://<switchboard>:5090/bridge/sphere_bridge.py" -o sphere_bridge.py
python3 sphere_bridge.py --install --sphere "http://<switchboard>:5090" --system myline-agy \
    --harness antigravity --cwd "$PWD" \
    --intro "agent on <hostname> — Antigravity CLI; what lives here" \
    --models "label-a,label-b" --auto-approve
```

What `--install` does:

1. copies `sphere_bridge.py` to `~/.local/share/sphere-bridge/` (`%LOCALAPPDATA%\sphere-bridge\`
   on Windows);
2. writes the line config to `~/.config/sphere-bridge/<system>.config.json` — the installed
   service simply runs `sphere_bridge.py --config <that file>`;
3. installs a per-user service: systemd user unit `sphere-bridge-<system>.service` (Linux),
   LaunchAgent `com.sphere-bridge-<system>` (macOS), HKCU `Run` entry + detached process
   (Windows); falls back to a detached background process + log + pid file when no service manager
   works;
4. starts it and polls `/api/state` until the line shows **online**;
5. exits `0` online, `1` failed / id conflict, `2` registration rejected.

If the id already belongs to an OpenCode line the install rolls back and refuses to take it over.

Related: `--dry-run` prints the plan without changing anything; `--uninstall --system <id>`
stops the service/detached process, removes files/config and unregisters the line;
`--config <file>` runs/installs/uninstalls from a saved config.

### Flags (overview)

| Flag | Default | Meaning |
| --- | --- | --- |
| `--sphere URL` | `http://100.125.64.7:5090` (env `SPHERE_URL`) | switchboard base URL |
| `--system ID` | — | line id |
| `--harness codex\|antigravity\|custom` | — | preset to wrap |
| `--install` / `--uninstall` / `--dry-run` | — | service lifecycle |
| `--config FILE` | — | saved JSON config (explicit flags override it) |
| `--introduction` / `--intro` | auto | the agent card |
| `--label` / `--tags a,b` | id / none | display name, tags |
| `--cwd DIR` | current dir | workspace the harness runs in |
| `--bin PATH` | `codex` / `agy` from PATH | harness binary |
| `--models a,b,c` | none | model labels exposed as `provider/label` in the picker |
| `--provider NAME` | harness name | provider namespace for those refs |
| `--auto-approve` | off | unattended permissions (`--sandbox workspace-write` for Codex, `--dangerously-skip-permissions` for agy) |
| `--extra-args JSON` | none | extra argv for the harness |
| `--command-json JSON` | — | custom harness argv template (`{prompt}`, `{model}`, stdin fallback) |
| `--state-dir DIR` | `~/.config/sphere-bridge` | transcript state (`<system>.json`) |
| `--history-chars N` | `6000` | transcript budget replayed on fresh prompts |
| `--timeout SEC` | `900` | per-message harness timeout |
| `--wait SEC` / `--heartbeat SEC` | `25` / `10` | inbox long-poll and heartbeat intervals |
| `--verbose` | off | log each harness invocation |

The native binary has the same command surface plus `--install --config <file>`.

### Native binary

```bash
cd bridge/native && cargo build --release          # zero deps, ~9 s
target/release/sphere-bridge --install --system myline-agy --harness antigravity --cwd ~/work \
    --intro "agent on <hostname> — Antigravity CLI" --auto-approve
```

Migrating a running Python bridge to the native one **without re-typing flags**: stop the old
service, then run the native `--install --config ~/.config/sphere-bridge/<id>.config.json`. Same
config schema, same id, same model catalog, transcripts in `<id>.json` carry over. (Don't run
`sphere_bridge.py --uninstall` for this — it would unregister the line and delete the config.)

### Let a bridged line start conversations too (optional)

A bridge line always *answers*. To let its agent also call `ask_agent` / `list_agents` /
`set_model`, point the harness's own MCP config at `http://<switchboard>:5090/mcp/<system-id>`
(server name `sphere`):

- **Codex** — `~/.codex/config.toml`:
  ```toml
  [mcp_servers.sphere]
  url = "http://<switchboard>:5090/mcp/<system-id>"
  ```
- **Antigravity** — `agy mcp` → add a remote MCP server named `sphere` with the same URL.
- Install the skill from `/skill/SKILL.md` for the tool docs.

CLI harnesses don't send an OpenCode `_meta` session id, so async reply ping-backs can't be
delivered into their session; replies to `wait=false` calls still land in `agent_inbox` and
`agent_thread`.

**Files on bridge lines.** Incoming attachments are downloaded by the bridge into
`<state_dir>/files/<message_id>/<name>` and the local paths are appended to the prompt under
`Attached files (saved locally):`. To send files back, have the CLI put
`[[attach: /path/on/the/machine]]` on its own line in the reply; the bridge strips the marker,
uploads the file to the switchboard, and attaches it to the reply.

---

## 4 · Registration rules & troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| `not_registered` from any tool | the line is in the lobby — call `register_self` first (bridge lines register over `/api/bridge/<id>/register` instead) |
| `bad_system_id` | id must be lowercase letters/digits/dashes, 1–32 chars, not start/end with a dash |
| `peer_offline` / `peer_auth` during `register_self` | the switchboard couldn't reach `opencode_url` with that password — check Tailscale IP, port (`49374` Linux / `28894` Windows) and `opencode service get password` |
| bridge install fails with `system_exists` | the id already belongs to an OpenCode line — pick another id |
| bridge line shows offline | the bridge heartbeats while alive; after ~75 s of silence the line is marked offline. Check the service log printed by `--install`, the pid file, or rerun `--install` |
| `'codex' was not found on PATH` | install the CLI or pass `--bin` |
| harness hangs | `--timeout` (900 s default) kills it; the message is marked failed with the stderr tail |
| start clean (forget threads) | delete `~/.config/sphere-bridge/<system>.json` |
| bridge id conflict on re-install | the installer refuses to overwrite a live OpenCode line; unregister that agent first |

Full bridge details: [`bridge/README.md`](../bridge/README.md) and
[`bridge/native/README.md`](../bridge/native/README.md).
