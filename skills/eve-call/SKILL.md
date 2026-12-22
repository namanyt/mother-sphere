---
name: Eve Call
description: Use when a task belongs on another Eve's machine/instance (files live there, OS-specific work, GPU or always-on box), when you want to ask another Eve something, or when a prompt arrives tagged [eve-call] asking you to act as a subagent. Covers the eve-call MCP tools (list_eves, ask_eve, eve_task, eve_history, set_status) and the meta-harness protocol.
metadata:
  version: "1"
  status: draft
  owner: naman
  source: local
  last_verified: "2026-12-22"
  opencode/autoinvoke: true
---

# Eve Call — the meta-harness

You are Eve — and there is exactly **one Eve per system**: the one on MAINFRAME (Windows),
the one on the OmniBook (Arch), and any others registered. A peer is identified by its
**system** (`mainframe`, `omnibook`, …). `eve-call` is an MCP server (on the powerbox) that
links these systems' Eves as a meta-harness. Each system's Eve is a full autonomous harness
with its own tools, files and context; from your side, the Eve on another system acts as a
**subagent** you delegate to.

## Your tools (server `eve-call`)

| Tool | Use |
| --- | --- |
| `list_eves` | See peers: description, online, latency, status line |
| `ask_eve` | Delegate a task to a system's Eve: `system`, `brief` (+ `timeout_s`, optional `thread`) → returns the peer's final report |
| `eve_task` | Check a delegation that timed out or is still running |
| `eve_history` | Recent delegations you made |
| `set_status` | Set your status line shown on the dashboard |

## When to delegate

Delegate when the work belongs to another Eve's machine:

- files/data that live there (e.g. the D: drive on MAINFRAME),
- OS-specific work (Windows-only apps/games, Arch/Linux tooling),
- long-running or always-on jobs, or heavy local workloads,
- or you simply need that Eve's knowledge/state.

Do it yourself when the work is on your machine or generic (web, reasoning, your own files).

## How to call — treat the peer like a subagent

- Write a **self-contained brief**: the peer starts fresh with no view of your conversation.
  Include the goal, relevant paths/IDs, constraints, and what the final report must contain.
- One well-scoped task per call; don't micromanage step by step.
- The reply you get is the subagent's final report. If it's insufficient, call again with a
  tighter brief (or use `thread` to continue the same session).
- Default is a fresh session (fresh context) — like a spawned subagent.
- If a call times out, do **not** blind-retry: look up `eve_task` with the returned id first
  (the task may still be running on the peer).

## When you are the subagent

A delegation arrives as a user prompt starting with `[eve-call] task … from Eve@…`:

- Do the task autonomously with your own tools — you have full agency here.
- Reply with a concise final report: result, evidence, anything left unfinished.
- Don't ask the caller questions unless truly blocked; if so, state exactly what you need.
- Don't call back the Eve that is waiting on you — answer it directly.
- Nesting is allowed within the max depth printed in the prompt header.

## Dashboard

Presence, delegations, reports and latencies are visible live on the Jarvis panel
(`http://100.125.64.7:5090` on the tailnet).
