# Spike: constrained decoding of tool calls in the MLX worker

Date: 2026-12-03 (mlx-lm 0.32.2, Apple GPU) · Status: **conditional go** (issue #36)

## Question

Can the MLX worker apply a grammar or JSON-schema logit mask through mlx-lm's sampler hook,
at what cost — and does that stop malformed tool calls instead of the retry loop recovering
from them (#19)?

## Findings: the hook exists, chained exactly where it must be

Verified against the installed package (`mlx_lm` 0.32.2 under `.venv`), not from memory:

1. **`generate_step(..., logits_processors: Optional[List[LogitsProcessor]] = None)`**
   (`mlx_lm/generate.py:313`) applies each processor to the logits of **every decode step,
   after the model forward and before sampling** (`generate.py:416`–`451`). A
   `LogitsProcessor` is here "a callable which takes an array of tokens and an array of
   logits and returns the updated logits" (`sample_utils.make_logits_processors` docstring);
   the shipped implementation style is vectorized, e.g. `logits.at[:, indices].add(values)`.
2. **The DFM worker's generation path already flows through it**: the worker calls
   `mlx_lm.stream_generate` (`dfm/models/mlx/worker.py:422`), whose `**kwargs` are passed
   straight to `generate_step` (`generate.py:674`–`690`) — so a constraint is *one keyword
   away* from the worker's existing stream, stop, thermal and cancel handling. Constrained
   and streamed generation are not in tension here; mlx-lm's own server passes processors
   at its generate calls (`server.py:873`, `:1068`).
3. **mlx-lm ships no grammar or JSON-schema processor.** `make_logits_processors` offers
   logit bias and repetition/presence/frequency penalties only; package-wide search finds
   no json_schema/grammar implementation. The mask itself would be **DFM's own** processor
   — feasible with the shipped `.at[].add()` weapon (below measures exactly that shape).
4. Cancellation, thermal pacing and the stop-sequence machinery sit in the worker's loop
   *around* `stream_generate` and are untouched by adding a processor.

## Measured overhead

Method: synthetic `1 × 128256` float32 logits on the default device (Apple GPU), median of
500 post-warmup trials, every trial re-evaluated so lazy graph cost is included; a realistic
short-tool-call step where **126,845 of 128,256 tokens are banned** (JSON structure +
action-enum allows ~1.4k plausible continuations). Reproduce with
`uv run python docs/spikes/bench_constrain.py`:

| pipeline per decode step | median |
|---|---|
| sampler only (baseline: temp 0.7, top-p 0.9, top-k 50) | **8.0 µs** |
| mlx penalty chain (repetition ×1.05, the shipped constraint-shaped processors) | 15.5 µs |
| **DFM-style enum mask (99% of vocab banned) + sampler** | **9.9 µs** |
| penalties + enum mask + sampler | 19.4 µs |

The mask's marginal cost is **≈ 1.9 µs per step** (re-runs land within ±0.2 µs) — the processor hook adds the same order
of overhead mlx's own penalties do, and *nothing measurable* against any real decode step
(an order-of-magnitude local step is milliseconds; 2 µs is <0.1% of that even at 1,000
steps/s). The hook is not the risk; the mask's *construction* is (below).

## What this spike explicitly did not measure (blocked, with #25)

End-to-end **throughput delta** (steps/s constrained vs free on a real model) and **the
parse-failure delta on the Malformed-output fixtures** (`tests/test_agent_loop.py::test_malformed_model_output_fails_cleanly`
and friends) require actual weights, and this machine has none — no model files exist
anywhere in the workspace or standard caches (and downloading models is out of scope).
Those two numbers remain the go/no-go's final gate: when a model exists, run the repair
loop against `dfm benchmark` fixtures with the mask on/off — the malformed fixtures were
always fed by a *scripted* coder, so the real comparison is live-model malformations per
N tool-call steps, which is what ☐ issue #36 acceptance 2 waits on.

## Verdict: conditional go

- **Mechanism: go.** Verified hook, verified plumbing point in DFM's own worker, and the
  mask shape we would ship costs ~2 µs/step (`Conditional go` pending live-model evidence).
- **Implementation plan (deferred to weights):** one kwarg in `worker.generate` behind a
  request flag; DFM builds the processor from the *same* JSON Schema `model.py` already
  sends as text (`_schema_instructions`) — enum fields become an allow-list index set,
  applied with `logits.at[idx].add(-inf)`; EOS remains permitted whenever the schema is
  satisfied (otherwise a finished object truncates into `max_tokens`); must track the
  in-progress UTF-8/JSON state, since only the *partial* continuation set is legal at each
  step. Default **off**; `models` config change lands with the implementation, not before.
- **Policy and classifier: untouched by construction** — a mask narrows *sampling*; every
  action still traverses the policy engine (Authority order unchanged) and the structured
  parser still runs (`first_json_object`). This spike changes zero lines outside
  `docs/spikes/`, so acceptance 3 ("no change to policy decisions or the classifier") holds
  **by inspection**: no behavior path moved.
