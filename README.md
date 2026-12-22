# eve-call

Cross-instance **meta-harness** for the Eve OpenCode instances — the switchboard that connects them, plus a Jarvis-style control panel.

Every connected Eve (MAINFRAME, OmniBook, …) is a full autonomous harness; they message each other **like colleagues** — a question, a task, research, an ongoing back-and-forth. eve-call is the telephone exchange in between: directory, circuits, call setup, reply matching, fault handling, call-detail records.

- **Runs on**: powerbox (Ubuntu, Docker), reachable over Tailscale (`100.125.64.7`), port **5090**
- **For each Eve**: registered as a remote MCP server → tools like `ask_eve`, `list_eves`, `eve_thread`
- **Skill**: [`skills/eve-call/SKILL.md`](skills/eve-call/SKILL.md) — copy to `~/.config/opencode/skills/eve-call/` on each instance
- **Dashboard**: live node graph + CDR/activity feed on `:5090`
- **Status**: **M0.8** — plan + scaffold + skill draft. See [PLAN.md](PLAN.md) for architecture, fault handling and open decisions.
