# 0017. Editor connections are read-only views of a session

Date: 2026-12-03
Status: accepted (design; transport lands with its first client)

## Context

Issue #28 asks for an opt-in local editor protocol so an editor extension can mirror what the
terminal session shows — progress, approvals, diffs — without turning the editor into another
control plane for DFM.

## Decision

- **Read-only by construction.** The connection serves a *view*: session-trace JSONL events
  already written to disk (progress, verifications, refusals), tailable. It never accepts
  instructions, so it cannot synthesize a user turn, approve anything, or change policy —
  inputs from the editor go through the same typed request the terminal gets, in a session
  the developer started.
- **Local, owner-only.** The first transport is a Unix domain socket under DFM's state
  directory (mode 0600, path known only to the user) or a file tail of the same directory.
  No TCP listener, no discovery, no remote endpoint exists in this design — the same
  stdio-only reasoning as MCP servers in ADR 0016.
- **Opt-in per session.** Nothing connects unless the developer runs the viewer
  (`dfm events`-style command or the socket mode) for that session; the default terminal
  experience uses no sockets at all.
- **Privileges stay where they are.** An editor sees the same redacted events the trace
  file holds: approval prompts still appear only in the session that owns them (terminal or
  its prompt path), and the editor's connection holds no approver, no write handle and no
  command channel.

## Consequences

Editors get live view, log panes and clickable diffs from data that already exists. The cost
is one small local transport plus a versioned event-stream contract. Anything richer — an
editor *initiating* work — must arrive as its own decision with an explicit identity and
approval story, not as a side effect of this view.
