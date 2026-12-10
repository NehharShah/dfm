# Using DFM in Orca, Zed and CI

Every command line below was executed once while writing this page (2026-12-03, dfm
0.0.13, Apple Silicon); outputs are copied from those runs. This machine runs **without a
model configured**, so paths that *need* inference are marked **unverified here** — their
contract shapes (exit table, frames) are suite-verified instead. Nothing below touches a
network host.

## Orca-style orchestration: worktrees and headless workers

Spawn DFM with the **worktree as the working directory**; discovery finds that repository
and any `.dfm/config.toml` it carries.

```bash
cd /path/to/worktree-abc
dfm -p "fix the failing test" --json > events.jsonl
```

Copied from a run here (this environment has no model; `timeout` ended it at 120 s *after*
the collected events — completion exit codes 0/1/3 were not re-observed in this run; the
table below comes from the suite):

```text
exit=124 (timeout 120)   # this run only: baseline checks ran, no model to finish with
first line: {"schema_version": 1, "session_id": "20261203T191524-430c9e", "source": "dfm",
  "dfm_version": "0.0.13", "repo_hash": "7c5276a8609c9381", …}
event types seen: header, route_decision, repocanon_loaded, repokg_loaded,
  command_started, command_finished, test_started, policy_decision  (11 lines)
```

Stable exits for your own runs (suite-tested, not re-earned in the captured run above):
`0` verified · `1` partial · `3` unverified · `4` blocked or denied · `5` cancelled ·
`6` error (2 = usage).

Overnight recipes an orchestrator can schedule (each executed here):

```bash
dfm --bare -p "…" --json        # reproducible: your config file is skipped
dfm queue add "polish the changelog" "triage flaky tests"     # → queued 2 request(s) … (1 total in the queue)
dfm queue list                                             # →  · q1  nothing will run here
                                                             # pending=1 · not run yet: 1
dfm queue run --require-ac                                # → …receipt.json
                                                             # queue: failed=1 · power=mains
```

Notes copied from those runs: `queue run` recorded `power=mains` (optional `--require-ac`
refuses on battery; **unverified here** on a battery machine) and ended an item with
`failed=` *because no model exists in this environment* — with a coder configured each item
ends as `done` with a patch file and receipt for morning review. The receipt complements a
worktree-only flow: **never commit/push/apply is structural** (worktree mode exports a patch
and removes its scratch tree).

## Zed (and any ACP editor)

`dfm acp` was driven over a real stdio pipe while writing this page:

```json
// ~/.config/zed/settings.json
{ "agent_servers": { "DFM": { "command": "dfm", "args": ["acp"] } } }
```

The opening handshake as it came back on stdout (verbatim lines):

```json
{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "1", "agentCapabilities": {"loadSession": false}, "promptCapabilities": {"image": false, "audio": false, "embeddedContext": false}}}
{"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "acp-2"}}
```

What the editor sends afterwards (`session/prompt`, `session/cancel`, permission answers)
is honored; what it *cannot* do: answer its own permission requests for you (no human ⇒
deny), forge turns outside `session/prompt`, or define hooks (repository config refused).

## CI and schedulers

```bash
dfm -p "…" --json            # capture the JSONL stream; branch on $?
dfm verify-receipt x.receipt.json
# this run, with an obviously absent file:  error: no receipt at missing.receipt.json   exit=2
dfm version                   # → dfm 0.0.13
```

Recipe shape for CI (execution environment **unverified here** — no provider was used):
run `dfm -p … --json` inside the checkout, let a non-zero exit from the table fail the job,
keep `events.jsonl` plus any `<session>.receipt.json` as artifacts, and rely on
`verify-receipt` after later checkout-but-before-trust steps. For wall-clock power (nightly
`dfm queue run --require-ac`), let cron/launchd handle scheduling; DFM only refuses
battery — it never discovers hosts.

## Memory and parallelism

Executed here (config echo after writing `[models] daemon = "managed"`):

```bash
dfm config show --json | …   # models.daemon = managed
```

Budget guidance (from the coded presets and their tests — real GB figures for two sessions
are **unverified until weights exist**, see issue #35): one resident daemon serves a
machine's sessions (27B-class ≈ one copy of the weights in RAM instead of two); preset
concurrency for attempts/pools is quiet 1 / balanced 2 / maximum 3 (`CONCURRENCY_BY_PRESET`)
— stay at `quiet` on 16 GB class machines, `balanced` usually, `maximum` when thermals and
RAM allow. Marshal `dfm explore` before bulk edits (it is read-only but still spends GPU);
its cost lives in the helper's own window, not yours (#44).
