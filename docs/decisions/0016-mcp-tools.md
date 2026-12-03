# 0016. MCP tools are opt-in, local, and ordinary tools

Date: 2026-12-03
Status: accepted

## Context

Issue #27 asks for extensibility comparable to modern coding agents: tools from outside DFM's
own code, without giving up local-only inference or the policy boundary. The Model Context
Protocol (stdio transport) is the common shape of that extension today.

## Decision

- **Opt-in, default off.** `mcp.enabled = false` in the user's configuration file. Nothing in
  a repository can turn it on, add a server, or change one: the repo layer's allowlist does
  not contain `mcp.*`, so such keys are refused with a warning like any other unknown setting.
- **stdio only, by construction.** A configured server is `command = [...]` plus a timeout.
  There is no `url` field, so a remote server cannot be expressed in configuration at all.
  Connecting to one would be a separate change with its own network-category decision; until
  then the answer is simply no.
- **Same process class as the language server.** A server starts with the runtime's scrubbed
  child environment under the repository's sandbox profile and never with network approval.
  Its failures are ordinary degradations: a server that will not start is retired with its
  reason on record, and the model's tool list simply does not include its tools.
- **Same authority chain as every other tool.** The model may *propose* `call_tool`; policy
  decides. `annotations.readOnlyHint: true` maps to `SAFE_READ`; anything else (the default)
  maps to `WORKTREE_WRITE`, because an extension that might write files is treated like a
  write to the worktree, and the sandbox bounds where it can write. Refusals are observations
  in the same words a refused command gets. Nothing an MCP response says can create a user
  turn, change configuration, or skip a check; response text reaches the model only as an
  untrusted, redacted data block, capped in size.
- **Names are verified, not trusted.** `tools/list` results are validated (name pattern,
  object schema, bounded description) before they are offered; anything else is dropped
  without a trace in the prompt.

## Consequences

Fast, uniform extension for genuinely local helpers; capability lists can grow without code
changes in DFM. The trade-off: policy sees an intent class, not the server's idea of one — write
capability follows the server's own `readOnlyHint`, and a server that lies about it still runs
only inside the sandbox, with the whole call in the audit trail (`policy_decision` +
`tool_call` events). Reviewed against threats T1, T2, T4: data-only rendering, repository
config refusal, no network.
