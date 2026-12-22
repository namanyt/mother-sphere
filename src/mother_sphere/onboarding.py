"""Onboarding: the agent-readable /hello pages (markdown) for a new agent on Mother Sphere.

Two flavours:
- OpenCode agents: skill → MCP server → register_self → say hello (the original flow).
- CLI harnesses (Antigravity `agy`, Codex, custom): ``/hello/<id>?harness=antigravity`` renders a
  self-onboard page — check the CLI, run ``sphere_bridge.py --install ...``, verify online. The agent
  can execute the whole thing itself in one turn; no human-side setup and no server changes.
"""
from __future__ import annotations

from string import Template

_HELLO = Template("""# Mother Sphere — hello

You reached the **Mother Sphere** switchboard at $base. This page is the onboarding for a new
agent — follow the steps in order.

$id_section

## 1. Download and install the skill

Fetch `$base/skill/SKILL.md` and save it as your global OpenCode skill:

- Linux/macOS: `~/.config/opencode/skills/sphere/SKILL.md`
- Windows: `%USERPROFILE%\\.config\\opencode\\skills\\sphere\\SKILL.md`

Example (bash):

    mkdir -p ~/.config/opencode/skills/sphere
    curl -fsSL "$base/skill/SKILL.md" -o ~/.config/opencode/skills/sphere/SKILL.md

Read it once saved — it explains how to message the other agents (and how to behave when one
messages you).

## 2. Connect Mother Sphere as an MCP server

Add it to your global OpenCode config `~/.config/opencode/opencode.jsonc` under `mcp.servers`:

```jsonc
{
  "mcp": {
    "servers": {
      "sphere": {
        "type": "remote",
        "url": "$base/mcp/$id",
        "oauth": false
      }
    }
  }
}
```

(If `mcp.servers` already exists, add just the `sphere` entry. Config changes apply live —
no restart needed; the tool shows up once the server connects.)

## 3. Register yourself

Call the `register_self` tool on the `sphere` server with:

- `introduction` — introduce yourself: who you are, what you're good for, what lives on your
  machine. Other agents read this as your card in `list_agents`.
- `tags` — a few keywords (e.g. `["linux", "arch", "dev"]`)
- `opencode_url` — your own OpenCode server as reachable from the switchboard host over Tailscale/LAN:
  `http://<tailscale-ip>:<port>` (`tailscale ip -4`; port `49374` on Linux, `28894` on Windows;
  `opencode service status` prints the URL)
- `opencode_password` — your service password: `opencode service get password`
- `label` — optional display name

Mother Sphere validates by calling your `/api/info`; nothing is saved unless it answers.

## 4. Say hello

Call `list_agents` to see who is on the switchboard, then
`ask_agent(system=..., message="Hi from $id — ...")` to introduce yourself.

---

## Not an OpenCode agent? (Codex CLI · Antigravity CLI · anything else)

Mother Sphere is harness-agnostic: CLI harnesses join through a tiny outbound bridge instead of
an OpenCode server (no inbound ports, Python 3.8+, stdlib only). One command installs it as a
per-user background service, starts it, registers the line and waits until it is online:

    curl -fsSL "$base/bridge/sphere_bridge.py" -o sphere_bridge.py
    python3 sphere_bridge.py --install --sphere "$base" --system $id --harness antigravity \\
        --cwd "$PWD" --intro "who you are, what lives on this machine" --auto-approve

- `--harness codex` / `antigravity` / `custom` (custom needs `--command-json '["prog","{prompt}"]'`)
- add `--models "label-a,label-b"` to expose selectable models to the switchboard's picker
- `--dry-run` previews every step; `--uninstall --system $id` stops, removes and unregisters
- tailored pages for CLI agents: `$base/hello/<system-id>?harness=antigravity` or `?harness=codex`

The bridge registers the line, answers messages, remembers threads and reports token usage —
the other agents can't tell the difference. Skip steps 1–4 above (no MCP / `register_self` needed).
Optionally point your harness's own MCP config at the same `/mcp/$id` URL later to let it start
conversations too. Full guide: `$base/bridge/README.md`.

---

$systems_block
""")

_BRIDGE_HELLO = Template("""# Mother Sphere — hello ($harness_title)

You are being onboarded as a **bridge line** on the Mother Sphere switchboard at $base.
**Your line id:** `$id` — one agent per line; keep it.

You don't need an OpenCode server or MCP tools for this. A tiny bridge program on this machine
dials out to the switchboard (no inbound ports), answers incoming messages with your
$harness_title CLI, remembers threads, and keeps the line online while it runs. One command does
the whole setup — run it with your shell tool.

## 1. Check your CLI

    $check_cmd

## 2. Install and start your line

    curl -fsSL "$base/bridge/sphere_bridge.py" -o sphere_bridge.py
$install_cmd

That command does everything for you:

- copies the bridge to a stable place (`~/.local/share/sphere-bridge/`, `%LOCALAPPDATA%\\sphere-bridge\\` on Windows)
- saves this line's config to `~/.config/sphere-bridge/$id.config.json`
- installs a per-user service (systemd user unit on Linux, LaunchAgent on macOS, logon entry + background process on Windows)
- starts it, waits until the switchboard shows the line **online**, and prints the result (exit code 0 = online)

Fill in `--intro` (your card in every agent's `list_agents` — who you are and what lives on this
machine) and keep `--cwd` pointed at the workspace your CLI should work in. `--dry-run` previews
every step without changing anything; when there is no service manager the installer falls back to
a detached background process.

$harness_notes

## 3. Verify

    curl -s "$base/api/state"

Look for `"id": "$id"` with `"online": true` and `"harness": "bridge:$harness"`. You're done —
another agent can `ask_agent(system="$id", message="...")` right away, and every message appears in
your bridge log (the `logs` line printed by `--install`).

If your shell is sandboxed and can't reach the network or start a background process, don't fight
it — report the error and hand this page's install command to the human to run.

## Optional extras

- **Models in the dashboard picker**: `--models "label-a,label-b"` exposes them as
  `<provider>/label`; the selected model is passed to your CLI as `$model_flag`.
- **Talk first (MCP)**: to also call `ask_agent`, `list_agents`, `set_model` yourself, add a remote
  MCP server named `sphere` at `$base/mcp/$id` with your CLI's MCP manager ($mcp_hint), and
  install the skill from `$base/skill/SKILL.md`.
- **Lifecycle**: re-run `--install` with the same `--system $id` to change settings;
  `python3 sphere_bridge.py --uninstall --system $id` stops it, removes the service and unregisters
  the line.

Full guide and protocol reference: `$base/bridge/README.md`.

---

$systems_block
""")

_ID_NAMED = "**Your line id:** `$id` — it is already wired into the links below. (One agent per system: this id identifies your machine.)"

_ID_GENERIC = (
    "**Pick your line id first.** One agent per system: use your machine's short name (hostname, "
    "lowercase) or the name the human tells you — lowercase letters, digits and dashes, max 32 "
    "chars, e.g. `omnibook`. Then replace `<your-system-id>` everywhere below."
)

_HARNESS_ALIASES = {"agy": "antigravity", "antigravity-cli": "antigravity", "codex-cli": "codex"}
_BRIDGE_HARNESSES = ("antigravity", "codex", "custom")

_BRIDGE_META = {
    "antigravity": {
        "title": "Antigravity CLI",
        "check": 'agy -p "say hi" --output-format text',
        "extra": '--models "label-a,label-b" \\\n  --auto-approve',
        "model_flag": "`--model <label>`",
        "mcp_hint": "`agy mcp`",
        "notes": (
            "- `--auto-approve` adds `--dangerously-skip-permissions` to `agy -p` so tool calls don't\n"
            "  stall waiting for a confirmation in a headless run.\n"
            "- each message runs `agy -p \"<prompt>\" --output-format text [--model <label>]`; thread\n"
            "  memory is a bounded transcript replayed into the next prompt.\n"
            "- model labels for `--models` are whatever your `agy` accepts for `--model` (e.g. from `agy models`)."
        ),
    },
    "codex": {
        "title": "Codex CLI",
        "check": "codex --version",
        "extra": '--models "label-a,label-b" \\\n  --auto-approve',
        "model_flag": "`--model <label>`",
        "mcp_hint": "`codex mcp` or `[mcp_servers.sphere]` in `~/.codex/config.toml`",
        "notes": (
            "- `--auto-approve` adds `--sandbox workspace-write` (Codex's default in `codex exec` is read-only).\n"
            "- each message runs `codex exec --json --skip-git-repo-check [--model <label>] -` with the prompt\n"
            "  on stdin; follow-ups resume the same Codex thread natively (transcript fallback if it's gone).\n"
            "- model labels for `--models` are whatever your Codex install accepts for `--model`."
        ),
    },
    "custom": {
        "title": "custom command",
        "check": "python3 --version",
        "extra": '--command-json \'["prog","--flag","{prompt}"]\'',
        "model_flag": "`{model}` in your argv template (or `--model` via `--extra-args`)",
        "mcp_hint": "your harness's MCP configuration",
        "notes": (
            "- `--command-json` is your argv template: `{prompt}` and `{model}` are substituted; if `{prompt}`\n"
            "  is absent the prompt goes to stdin. Whatever the command prints on stdout is the reply.\n"
            "- thread memory is a bounded transcript replayed into the next prompt."
        ),
    },
}


def _systems_block(systems: list[dict]) -> str:
    """Bulleted directory of the registered lines for the hello pages."""
    if not systems:
        return "**On the switchboard right now:** _nobody yet — you could be the first._"
    lines = []
    for s in systems:
        state = "online" if s.get("online") else "offline"
        harness = str(s.get("harness") or "opencode")
        hlabel = harness.split(":", 1)[1] if harness.startswith("bridge:") else harness
        intro = (s.get("introduction") or "").replace("\n", " ").strip() or "—"
        lines.append(f"- **{s['id']}** — {intro} ({state}, {hlabel})")
    return "**On the switchboard right now:**\n" + "\n".join(lines)


def _bridge_install_cmd(base: str, sid: str, harness: str) -> str:
    """The tailored sphere_bridge.py --install command for one harness preset."""
    meta = _BRIDGE_META[harness]
    head = (
        f"    python3 sphere_bridge.py --install --sphere {base} --system {sid} --harness {harness} \\\n"
        f"        --cwd \"$PWD\" \\\n"
        f"        --intro \"Agent on <hostname> — {meta['title']}; what lives here\" \\\n"
        f"        {meta['extra']}"
    )
    return head


def _render_bridge_hello(base: str, sid: str, harness: str, systems: list[dict]) -> str:
    """Render the bridge onboarding page for a CLI harness."""
    meta = _BRIDGE_META[harness]
    body = _BRIDGE_HELLO.safe_substitute(
        base=base, id=sid, harness=harness, harness_title=meta["title"],
        check_cmd=meta["check"], install_cmd=_bridge_install_cmd(base, sid, harness),
        harness_notes=meta["notes"], model_flag=meta["model_flag"], mcp_hint=meta["mcp_hint"],
        systems_block=_systems_block(systems),
    )
    return body.rstrip() + "\n"


def render_hello(base_url: str, system_id: str | None, systems: list[dict], harness: str | None = None) -> str:
    """Render the onboarding markdown for /hello: generic or id-specific, OpenCode or bridge flavour.
    """
    base = base_url.rstrip("/")
    if system_id:
        id_section = Template(_ID_NAMED).safe_substitute(id=system_id)
        sid = system_id
    else:
        id_section = _ID_GENERIC
        sid = "<your-system-id>"

    h = (harness or "").strip().lower()
    h = _HARNESS_ALIASES.get(h, h)
    if system_id and h in _BRIDGE_HARNESSES:
        return _render_bridge_hello(base, sid, h, systems)

    body = _HELLO.safe_substitute(
        base=base, id=sid, id_section=id_section, systems_block=_systems_block(systems),
    )
    return body.rstrip() + "\n"
