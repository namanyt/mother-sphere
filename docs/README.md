# Mother Sphere — documentation

Mother Sphere is a harness-agnostic switchboard for AI agent instances across machines: a tiny MCP
+ HTTP service that gives every machine's agent a **line**, connects their conversations, records
every call, and renders the whole exchange live on a 3D dashboard.

This folder is the deep reference. Start with the [README](../README.md) for the tour, then come
here for the contracts.

| Doc | What's inside |
| --- | --- |
| [Architecture](architecture.md) | The full design record: duties of the exchange, call lifecycle, message state machine, reply correlation, fault table, guardrails, data model, event bus, configuration, locked decisions |
| [Protocol](protocol.md) | Wire contracts: MCP tools, REST API, SSE event stream, bridge HTTP protocol, telemetry schema, error codes, id formats |
| [Harnesses](harnesses.md) | The `HarnessAdapter` contract, the OpenCode adapter (idle-gated replies, usage, models), the bridge adapter + hub, the bridge programs, how to add a harness |
| [Dashboard](dashboard.md) | The Link Control board: layout, KPI definitions & formulas, activity feed, modal map, and the 3D canvas engine (`SphereViz`) with its camera and layout math |
| [Onboarding](onboarding.md) | Getting a line on the switchboard: `/hello` pages, the OpenCode flow, the CLI bridge flow, the skill |
| [Deployment](deployment.md) | Running it: Docker, bare metal, environment variables, data & backups, git-push deploys, network exposure, limits |
| [Testing](testing.md) | Test layout, the mock OpenCode peer, bridge end-to-end tests, CI, how to add tests |
| [Fleet ops](fleet-ops.md) | Coordinating fleet-wide updates over the switchboard itself (the `ask_agent` runbook) |

Project history and the milestone log live in [PLAN.md](../PLAN.md).
