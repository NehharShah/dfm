# 0020. The headless interface is the trace, a table of exits, and your own hook

Date: 2026-12-03
Status: accepted

## Context

Scripts, CI and agent hosts need `dfm -p "<request>"` to behave like a program: machine
output, an exit code worth branching on, and a way to be told someone wants approval —
without inventing a second, parallel view of what a session is (issue #34).

## Decision

- **The event stream IS the trace.** `dfm -p … --json` prints each session-trace record as a
  JSON line with `schema_version` added: the same redacted records the trace file holds
  (TRACE profile already applied — nothing is re-translated for the wire). The first line is
  the session header, so the validation tool for the file validates the stream unchanged. No
  redaction-free mirror, no drift.
- **One exit table, anywhere a task ends.** 0 verified · 1 partial · 3 unverified (2 reserved
  for usage errors) · 4 blocked or **any denied action** — even if the run then completed: a
  denial is information scripts must see — 5 cancelled · 6 error. `dfm -p` and
  `dfm implement` share it (`exit_code_for`); nothing reports verified that the ledger did
  not verify.
- **The notify hook is a fixed argv you wrote.** `[notify] command` runs as a direct child
  (no shell from us, bounded, scrubbed environment) with the event name appended:
  `approval` (an action asked a human; in headless it is denied right after) and `done
  exit=N`. Configuration is developer authority — the same trust class as DFM's own fixed
  `gh`/`docker` calls — so it does not pass the model-facing classifier, and it is *outside*
  every approval it reports.
- **`-p` fails closed like everything else**: no terminal means ASK is DENY (`HookApprover`
  = today's no-op approver plus the hook call), and the trace shows `policy_decision` with
  the reason either way.
- **`--bare`** skips the user config file: defaults plus explicit flags, for reproducible CI
  rows. Repository config behavior is unchanged (allowlist as ever) — settings that must be
  checked in are the ones value here is a function of the flags, not of a laptop's config.
- **Terminal signals only on terminals**: bell and window title are written when a tty exists
  and never into `--json` output or a pipe.

## Consequences

Orca-style hosts get one contract to code against: schema-checked lines and a fixed status
table. The costs: the exit table is forever (extending means new numbers, never renumbering),
and a misconfigured hook is a silent no-op by design — hooks report through the trace's own
`note` path when they fail, and can never change a verdict.
