# 0023. Best-of-N attempts and the unattended queue are patches, never merges

Date: 2026-12-03
Status: accepted

## Context

Local inference costs no tokens, so DFM can afford multiple attempts and overnight runs
that paid agents cannot (issue #39). The trust question is not *whether* to spend compute
but **how far unattended work may reach**: several workers editing a repository unattended
must not be able to commit, push or land anything in the developer's tree on their own.

## Decision

- **Attempts ride the existing worktree flow.** `dfm implement --attempts N` fans out N
  sessions through `ImplementOptions(worktree=True)` — the same policy-gated
  `WorktreeManager` path (ADR ed. since `--worktree`) whose contract is "results come back
  as a patch; nothing merges back on its own". Each attempt is a session with its own trace,
  ledger and receipt; each loser's diff survives as a patch file, never as tree state.
- **One total order chooses the winner**, the issue's order made executable: verified
  evidence (`completed` with a non-empty ledger) ⇒ smallest patch ⇒ fewest policy denials.
  Failures sort below completed runs, so a 5-byte failing diff can never win, and bits are
  only consulted inside the same evidence class.
- **Attempts share one model.** Attempt 0's runtime builds the coder; followers receive
  `primary=…` explicitly (`Runtime.create` already accepts shared coders). Concurrency is
  the performance preset's — quiet 1 / balanced 2 / maximum 3 (`CONCURRENCY_BY_PRESET`) —
  so the model's own serialization stays the ultimate backstop while file/test work overlaps
  (and the resident daemon of ADR 0021 is what makes heavier presets affordable).
- **The queue is a durable file, not a process.** `<data>/queue.json` is atomically
  rewritten at every transition; **`running` is written before any work starts**, so a crash
  leaves `interrupted` (recovered on the next start) instead of a healthy-looking silence.
  `pending` after a run IS the report of what did not run. Each item runs exactly like
  `--attempts 1`: verified patch + receipt for morning review.
- **Power is advice plus an opt-in gate.** `queue run --require-ac` refuses on battery
  (macOS `pmset`, unknown ⇒ proceed); the default records mains/battery in the report and
  leaves scheduling — cron, launchd, or `dfm -p` under an external scheduler — to the
  operator, as the issue allows.

## Consequences

Two parallel attempts of a fix now produce one reviewable winner patch with receipts for
all trials, and an overnight queue can crash mid-item without lying about it. The costs:
`--attempts` is incompatible with `--from-plan` (fresh attempts by definition), queue items
each pay a worktree's setup, and the chooser's byte tiebreak assumes patches are comparable
artifacts (they are: same base, same tool). Bots of the future may want per-item priority;
ordering stays FIFO on purpose until someone needs more.
