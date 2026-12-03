# 0024. Lifecycle hooks can deny, observe, and add checks — never authorize

Date: 2026-12-03
Status: accepted

## Context

Developers want their own checks around the agent: format after an edit, block a path,
notify at completion (issue #41). Every hook point is also an attack surface: a hook is a
program that runs while the agent works, and any configuration a *repository* can reach can
be written by whoever controls that repository.

## Decision

- **Five stages, one shape.** `pre_action`, `post_action`, `pre_done`, `session_start`,
  `session_end` — each configured by developer-only `[hooks]` keys as fixed argv. DFM sends
  redacted JSON on stdin (`{"stage": …, action…}`) and reads a strictly-typed verdict back:
  `{"deny": reason}`, `{"note": …}`, `{"checks": [[argv…], …]}`. Everything else a hook
  prints is inert: prose, "allow" fields, answers shaped like user turns — there is no code
  path from hook output to `user_request`.
- **Deny-only, structurally.** The pre-action hook is consulted inside `policy.authorize`
  **after** evaluate/ask and **only when the verdict is already `ALLOW`**, and can only
  return a downgrade to `DENY`. It never raises a decision, never loosens a limit, never
  sees what policy refused (nothing to consult: policy's no needs no hook). `session_end`
  and note-shaped stages are observers; `pre_done` may turn a would-be `completed` into
  `blocked`; `post_action` may turn a step observation into `error:` the loop must address —
  ADR records the honest boundary: **a hook has no undo, only a say.**
- **Fail closed where blocking matters.** For `pre_action` (and anywhere a hook might
  *stop* something): timeout, crash, non-zero exit, malformed JSON, an unusable verdict,
  **and even policy refusing to run the hook itself** all become denials with the reason
  attached. Observers (`post_action`, `session_*`) record their failure as a note and do not
  break the session.
- **The hook runs through the same gauntlet.** Its command goes through `CommandRunner` —
  the shell classifier, `policy.authorize` (recursion-guarded by a depth counter so a hook's
  own command cannot re-enter hooks), and the same sandbox — with the JSON as stdin (an
  additive `stdin=` on `runner.run`). Layering is by stage, not by trust: `pre_action` fires
  first (block cheaply); `post_action` fires from the step executor; `pre_done` sits before
  the final outcome; `session_start` can refuse to turn the session at all; `session_end`
  observes from `Runtime.close` inside a suppress — an observer never breaks our own shutdown.
- **A repository cannot install hooks.** The allowlist test pins the complete set of keys a
  repo may set, and every `[hooks]` key falls outside it: the load warning names the refusal
  and the defaults stand. (Same tripwire as every other "user's alone" setting.)

## Consequences

A developer can block a command their own policy would allow (`pre-action hook: …` lands in
the trace with the reason), run their formatter's check through `checks` (executed
immediately by the stage runner, fail-closed for blocking stages), and see notes at session
boundaries — while an agent-controlled repository, a hostile prompt, or a broken hook script
can end up with *less* authority, never more. The costs: `post_action` denials are
rejections, not rollbacks (writes may already have happened — the loop sees `error:` and
repairs); hook scripts need to live inside boundaries their config proposes (same rules as
every command); and each stage's stdin contract is now a compatibility promise.
