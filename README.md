# eve-call

Cross-instance **meta-harness** for the Eve OpenCode instances — an MCP switchboard + Jarvis-style control panel.

Every connected Eve (MAINFRAME, OmniBook, …) is a full autonomous harness and acts as a **subagent** for the others: you give a peer a self-contained brief, it works on its own machine, and returns a final report.

- **Runs on**: powerbox (Ubuntu, Docker), reachable over Tailscale (`100.125.64.7`), port **5090**
- **For each Eve**: registered as a remote MCP server → tools like `ask_eve`, `list_eves`, `eve_task`
- **Skill**: [`skills/eve-call/SKILL.md`](skills/eve-call/SKILL.md) — copy to `~/.config/opencode/skills/eve-call/` on each instance
- **Dashboard**: live node graph + activity feed on `:5090`
- **Status**: **M0.5** — plan + scaffold + skill draft. See [PLAN.md](PLAN.md) for architecture, milestones and open decisions.
