# eve-call

MCP switchboard + Jarvis-style control panel that links the Eve OpenCode instances (MAINFRAME, OmniBook, …) so they can talk to each other.

- **Runs on**: powerbox (Ubuntu, Docker), reachable over Tailscale (`100.125.64.7`)
- **For each Eve**: registered as a remote MCP server → tools like `ask_eve`, `list_eves`
- **Dashboard**: live node graph + activity feed on `:8790`
- **Status**: **M0** — plan + scaffold only. See [PLAN.md](PLAN.md) for architecture, milestones and open decisions.
