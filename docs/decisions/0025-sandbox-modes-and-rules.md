# 0025. Sandbox mode, approval policy, and rules that never outrank the classifier

Date: 2026-12-03
Status: accepted

## Context

"Allow, ask, deny" had collapsed two different questions into one: *what may the sandbox
permit* and *when does a person get interrupted*. Developers also wanted durable,
reviewable command preferences — a rules file — without it becoming a second, harder-to-see
policy language (issue #43, extending #20).

## Decision

- **Two independent knobs** (`[security]`): `sandbox_mode = read-only | workspace-write |
  full` and `approval_policy = ask | auto | never`. Defaults are exactly today's behavior
  (`workspace-write` + `ask`), so nothing shifts for anyone who does not opt in.
- **One precedence chain in `Policy.evaluate`** (the deny-first discipline applies at every
  layer):
  1. boundary check (unchanged), then
  2. **read-only** ceiling: every class but `SAFE_READ` is DENY, reason names the mode;
  3. **`forbid` rule**: DENY immediately — rules can always say no;
  4. the class matrix, network rules, chain/cluster guards, untrusted promotion (unchanged);
  5. **`auto`**: while the decision is ASK *and* the class is one the classifier wrote as
     SAFE (read/build/local) *and* the proposal is not from untrusted output → ALLOW,
     reason `classifier said <CLASS>` — deterministic; the reviewer is the classification,
     never a model;
  6. **`prompt` rule**: an ALLOW becomes ASK (rules may raise, never lower a denial);
  7. **`never`**: every remaining ASK becomes DENY (reason says so);
  8. **`full`**: non-read, non-deny actions get `ASK + HARD` — the typed confirmation gate;
  9. normalization and session-approvals (unchanged; session approvals remain for the
     NORMAL-confirmation asks only).
- **Rules are developer config only**: `security.command_rules = [{prefix, decision}]`,
  longest prefix wins, matched against the redacted command line (or the summary).
  An `allow` decision **cannot apply to** `LOCAL_DESTRUCTIVE | DESTRUCTIVE |
  DESTRUCTIVE_REMOTE_WRITE | PRIVILEGED | UNKNOWN` — `RULE_CANNOT_ALLOW` in code, tested
  with a blanket `prefix=""` allow (T16's guarantee rendered structural). The repo layer
  refuses every new key (allowlist eclipse + warning; whole-story test unchanged).
- **Trace and UI**: mode changes go through `Runtime.set_security_modes`, which appends a
  `security_mode {mode, approval}` event (registry + published schema entry) — evidence of
  *who changed what, when*, in the same trace everything else is recorded in. The REPL gets
  `/mode` (cycles read-only → workspace-write → full, says the new state, traced before the
  next evaluation) and `/status` prints both knobs; config reference documents both keys.

## Consequences

A developer can run read-only sessions over untrusted changes, switch a machine to
"interrupt me less" with `auto` or `never`, and pin prefixes like `git fetch` to prompt
without a warm heart for `rm`. The costs: each layer must remember its order (tests pin
all eight interactions: blanket-allow vs destructive-class, prompt-over-allow, forbid-over-
safe-read, read-only-vs-reads, full-vs-reads, full-typing-a-write, auto-vs-untrusted, never-
vs-ask), and `full` is a **policy-level typed gate** — the filesystem sandbox remains the
same profile it always was (this mode changes what policy may permit, not what the kernel
would allow), stated here so nobody mistakes the name for chroot.
