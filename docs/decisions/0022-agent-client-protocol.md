# 0022. ACP over stdio, and an editor with no extra authority

Date: 2026-12-03
Status: accepted

## Context

Editors need DFM as a *sub-process protocol* rather than a terminal: Zed and others speak
the Agent Client Protocol (ACP) — JSON-RPC 2.0 on stdio with `initialize`, `session/new`,
`session/prompt`, permission requests and streamed updates (issue #37). #28 had left this
as "LSP or documented IPC"; ACP is the concrete, open choice already shipped by other
coding agents.

## Decision

- **`dfm acp` speaks a documented subset on stdio** — frames are one JSON object per line
  and stdout holds *nothing else* (a single stray byte would desynchronize the editor's
  reader); human messages go to stderr. The subset: `initialize` (protocol v1,
  `loadSession: false`), `session/new`, `session/prompt`, `session/cancel`, streamed
  `session/update` notifications, and server→client `session/request_permission` rounds.
  **Unknown requests are `-32601`**, notably `session/load`: history-shaped parameters exist
  to radix forgeries, and refusing them is how "editor text cannot create a user turn
  outside `session/prompt`" is enforced (#17) — with a test that a forged
  `messageHistory` and a prose-bearing notification never reach the session record.
- **The permission round trip *is* the policy engine.** `AcpApprover` implements the same
  `Approver` seam as the terminal; it turns an ASK into one
  `session/request_permission` request (allow-once / allow-for-session / deny), maps answers
  to the same `Approval` values, and **fails closed**: an error reply, a disconnect or an
  abandoned round is `UNAVAILABLE` (denied), a hard-confirmation action has no typed-phrase
  channel in an editor so it is simply denied, and `session/cancel` unwinds a pending ask.
  The editor therefore starts at exactly the terminal's authority — no policy bypass exists
  on this path.
- **Trace events become the stream.** Each redacted record the session store writes replays
  as `session/update`: `tool_call`/`tool_call_update` (with `patch_started`/`patch_finished`
  paired across an edit), `agent_message_chunk` for checkpoints, verifications, failures and
  the turn summary; tool names map to the editor vocabulary as
  read→`read_resource`, edit→`change_resource`, shell→`change_app`, search→`search`,
  plan→`think`, else `other` (guide documents the table). Redaction happens before any
  frame exists — the editor sees the trace's words, never the model's raw ones.
- **Two id namespaces.** The editor numbers its requests up from 1; the server numbers its
  own requests down from −1. They can never collide, so a stray reply id cannot resolve the
  wrong pending round by accident.
- **One process, one repository (cwd), N sessions**; sessions are process-lived, not
  persisted (the editor's project tree is its own persistence story).

## Consequences

Zed gets a one-line `agent_servers` entry (guide) and DFM's safety story survives intact:
same policy, same approvals, same redacted trace. The costs: `session/load` (resumed
history) is deliberately unsupported — a future version must accept history only as *data*,
never as user turns, before enabling it; ACP-specific message ids are part of the wire
contract now; and the mapping table above needs a printed statement when ACP's ToolKind
vocabulary grows.
