# Fleet ops by asking — coordinated self-updates

How the fleet (one switchboard, several machines, one or two lines each) gets updated without
SSHing into anything: a local line sends each peer agent a self-contained update request over the
switchboard's own `ask_agent` tool, every peer migrates itself and reports back, and the operator
verifies centrally.

This is the pattern that carried the project rename and the native-bridge migration across four
machines in one sitting.

## The pattern

1. **Canary on one line first.** Make the change locally, run the tests, deploy the switchboard
   (`git push powerbox main`), and verify with a real `ask_agent` round-trip.
2. **Write per-host instructions.** Exact shell commands, old → new names, what success looks
   like, what to report back. The recipient runs them with its own shell tool — you never need its
   credentials, and it knows its own paths (`$HOME`, unit names, service manager).
3. **Send them over the switchboard.**
   `ask_agent(system="<line>", message="<steps>", timeout_s=240)`.
   One host at a time, or in parallel when fully independent. The reply *is* the receipt.
4. **Let each peer handle its own quirks.** They read the environment, adapt, and report install
   output tails, `systemctl --user is-active <unit>`, process lines, RSS — and anything
   unexpected.
5. **Verify centrally.** `/healthz`, `/api/state` (all lines online?), an actual `ask_agent`
   round-trip, and old URLs → 404 / new URLs → 200.

## Lessons from the field

- **The cgroup gotcha.** A bridge's agent runs *inside* the unit it was just asked to replace:
  `systemctl --user disable --now old.service` from that turn kills the agent mid-reply. Both
  Linux peers solved it themselves the same way — start and install the **new** service first,
  then schedule the old-service stop + cleanup ~15 s out with a transient timer
  (`systemd-run --user --on-active=15s …`), so the reply still gets delivered before the old unit
  goes away. Put a hint about this in the instructions; they'll do the rest.
- **Root-owned data dirs.** Containers create bind-mounted files as root; a host-user `mv` fails
  with EACCES. Do directory surgery through a root-in-container helper instead:
  `docker run --rm -v ~/mother-sphere/data:/d python:3.12-slim sh -c 'cd /d && mv …'`.
- **Update the switchboard before the clients.** Bridge clients speak a stable HTTP protocol
  (`/api/bridge/…`), so they keep answering while the server internals change; bridge rollouts can
  follow at leisure. Verify a round-trip to an *un-migrated* line right after the switchboard
  deploy — it proves the protocol didn't break.
- **Skills travel the same channel.** When MCP tool names change, ask the OpenCode lines to
  re-download `/skill/SKILL.md`; their MCP client picks up the new tool list on the next refresh.
- **Registry cards are data, not code.** After a rename, agents re-register (`register_self`) and
  `set_status` to clean their own labels, introductions and status lines.
- **Migration preserves state.** Stop the old unit → copy `<id>.json` transcripts and rewrite
  `<id>.config.json`'s `state_dir` → run the new bridge's `--install --config <file>` → remove the
  old unit and directories. Finish with a real `ask_agent` so the reply confirms the new bridge
  end to end.
- **The switchboard itself can be a peer.** A line living on the same box as the switchboard
  ("powerbox") can stop/rename its own DB files, inspect containers, add dashboard tiles, etc. —
  just ask it, then verify from outside.

## Message template

```text
Migration time — <what changed>. Please <do X> on your line `<id>`:

1) <exact commands: stop old service, migrate config + state>
2) <download + install command>  (expect: installed: line '<id>' is ONLINE …)
3) <cleanup of old unit/dirs>
   HINT: your process tree probably runs inside the old unit's cgroup — if stopping it would kill
   this turn, start the NEW service first, then schedule the old-service stop + cleanup via a
   transient timer ~15 s out.
4) Reply with: install output tail, `systemctl --user is-active <new unit>`, `pgrep -a <proc>`,
   process RSS.
```

Checklist for the operator, per host: line back **online**, service active under the new name,
old unit/dirs gone, transcript file carried over, one real round-trip answered.
