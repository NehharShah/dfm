# 0019. Calibration profiles are measurements with ceilings

Date: 2026-12-03
Status: accepted

## Context

The harness's knobs — thinking budget per reasoning level, step limit, compaction point,
native tool calls vs JSON — were constants tuned on one model (issue #33). Every new model
got them anyway. The knobs must become data, without turning data into authority.

## Decision

- **Measure, then store.** `dfm models calibrate` runs a fixed, fixture-based benchmark
  (`python-bug`, `security-regression`, `review-comment-repair` by default — no extra
  toolchains, no disk search, no download) with the configured model and writes a profile:
  pass rate, mean steps/tokens/wall, loop proneness, and the settings those imply (tool
  format read from the model's own claim, thinking budget, reasoning ceiling, step and
  compaction limits) with the environment line that makes the numbers comparable.
- **Local data only.** Files live in DFM's data directory under a key derived from the
  configured model string — not configuration, not repository content, nothing loadable from
  a repository. `dfm doctor` shows the profile or warns that the model runs on default
  ceilings.
- **Tighten only, twice over.** On write and again on load, every ceiling is clamped back to
  the shipped default (steps ≤ 25, thinking ≤ 512/1536/3072, compaction inside
  2000..16000/8000 with floors, enumerated vocabularies). A corrupted or hand-edited profile
  can shorten a leash; it can never lengthen one. The loop applies `min()` once more at the
  point of use.
- **Loop proneness is a measurement, not a mood flag.** A run whose summary says the model
  repeated itself makes the profile loop-prone, which lowers *thinking* to a quarter and
  caps reasoning at `low` — the acceptance's "gets a lower budget" is exactly this path.

## Consequences

Two models on one machine calibrate to two different, inspectable profiles in one JSON file
each; failure modes all fail toward the defaults. What this deliberately does NOT do: ship
profiles, fetch profiles, let a profile override a policy decision, or treat a stale
profile as current model behavior — recalibration is a local, deliberate act.
