# User guide

DFM (`dfm`) is a local coding agent for Apple Silicon Macs. It uses Apple FM (`fm`) for routing
and short text and a local MLX model for code. It does not use hosted models.

Reference: [commands](cli.md) · [configuration](config.md) · [policy](policy.md) ·
[troubleshooting](troubleshooting.md) · [threat model](threat-model.md) ·
[architecture](architecture.md) · [integrations](integrations.md)

## Install

Requirements: macOS on Apple Silicon, Python 3.12 to 3.15, Git, and
[uv](https://docs.astral.sh/uv/) or [pipx](https://pipx.pypa.io/). Apple FM requires Apple
Intelligence (`fm available` reports its status). The local coder requires `mlx-lm`, which DFM
installs on Python 3.12 to 3.14, and a downloaded model.

DFM is on PyPI as `dfm-agent` (the name `dfm` was taken); the command is `dfm`.

```bash
uv tool install --python 3.14 dfm-agent   # or: pipx install --python python3.14 dfm-agent
dfm --version
dfm doctor                         # models, tools, integrations, policy
```

`mlx-lm` does not install on Python 3.15 yet (its dependency `sentencepiece` has no 3.15
build), so pin 3.14. On 3.15 DFM installs without it, answers questions from repository facts
and cannot edit code; `dfm setup` says so. `dfm-agent[mlx]` still works and installs the same
thing. `uv tool upgrade dfm-agent` upgrades; `uv tool uninstall
dfm-agent` removes the command (your data under `~/.config/dfm` and `~/.local/share/dfm` stays
until you delete it, see [data locations](#data-locations)).

[RepoCanon](https://github.com/NehharShah/repocanon) and [RepoKG](https://github.com/NehharShah/repokg)
are installed with DFM as released versions. [Reflex](https://github.com/sumervaid/reflex-tui) is
optional: install it with `npm install -g reflex-skills`, and DFM reads your past practices from
the `reflex` command when it is on `PATH`.

To work on DFM itself, clone the repository and run it from the checkout
([CONTRIBUTING.md](../CONTRIBUTING.md)); every `dfm …` below is then `uv run dfm …`.

## Set up the local coder

DFM does not download models. Download one into the Hugging Face cache, then run `setup`:

```bash
uvx --from huggingface_hub hf download mlx-community/Qwen3.8-27B-4bit   # about 16 GB; 32 GB+ Macs
dfm setup --dry-run              # show the choice without writing config
dfm setup                        # write ~/.config/dfm/config.toml
dfm models                       # list local models
dfm models eval Qwen3.8-27B      # run a short coding check
```

`setup` reads the Hugging Face cache (and `~/.local/share/dfm/models/`, LM Studio's folders),
estimates memory per model and context size, and selects a primary and a smaller fallback coder.
A 27B model at 4-bit needs about 18.5 GB at a 16k context. DFM lowers the context when memory is
short, but not below 16k (the agent cannot work in less): it uses the smaller coder instead, or
refuses to load and reports the memory available ([troubleshooting](troubleshooting.md)).

You are responsible for complying with the license of each model you download.

## Controlled measurements

Before anything else, choose what the machine is for — `models.performance` (default
`balanced`):

| preset | context | thermal pacing | for |
|---|---|---|---|
| `quiet` | capped at 16k | starts at moderate pressure | you are on a call; the laptop stays cool |
| `balanced` | as configured | `models.thermal_limit` | everyday work |
| `maximum` | as configured | never pauses for heat | a measured run where heat is acceptable |

To publish a number, run the three-task check repeatedly and read the report it prints:

```bash
dfm models eval <model> --repeat 3
```

The report opens with the reproduction line (dfm version, Python, machine, fixed settings),
then per-run checks and the means: **decode tok/s** (text coming out), **prefill tok/s** (prompt
processing, measured separately), **thermal rest** (seconds the worker waited for heat), peak
memory and load time. Compare two of these only when their settings lines match exactly, and
never quote a factor-of-two difference from different workloads or repeat counts — the line
above each number is the comparison, or it is not one. Task-level numbers (a whole repository
request) are a different instrument: `dfm benchmark --save-baseline …` (above).

### A model served by something else (loopback only)

DFM can drive a model that a local server already exposes in OpenAI-compatible form
(Ollama, LM Studio, llama.cpp, vLLM, `mlx_lm.server`):

```bash
dfm models use qwen3.5-9b-instruct --at http://127.0.0.1:11434/v1
dfm doctor          # the endpoint answer-checks here, and in `dfm setup`
dfm --model other-local-model   # one run, one flag
```

`--at` accepts loopback only: the URL must resolve — at load, at every connection (the
request is made to the address just resolved, with your host header preserved) and at every
redirect hop — to `127.0.0.0/8` or `::1`. Anything else is a configuration error, never a
fallback. A repository's own configuration cannot set a provider or endpoint at all.
`dfm/models/catalog.toml` gives a served model its context ceiling and tool capabilities;
an unknown name still works, conservatively (8192 context, JSON-schema actions instead of
native tool calls), and doctor says so. KV snapshots and worker-side thinking budgets are
worker features: the endpoint path reports it does not have them instead of pretending.

### Calibrating a model

The harness's knobs default in shipped constants; a model can be measured against them once
and the loop then runs with what the measurement showed:

```bash
dfm models calibrate <the-name-in-your-config> --repeat 3
dfm doctor        # the profile row: numbers, or the warning that there is none
```

It runs three fixed fixture tasks (no extra toolchains), prints pass rate, steps, tokens and
wall time on stated hardware, and writes a profile under DFM's data directory — local data,
never configuration a repository can touch. Profiles **only tighten**: steps ≤ 25, thinking
≤ the shipped 512/1536/3072, compaction floors kept, unknown vocabularies reset to the safe
value; a hand-edited file cannot hand the loop more rope. A run that ends because the model
repeated itself marks the profile loop-prone and drops thinking to a quarter with reasoning
capped at `low` on the next run. An uncalibrated model keeps the conservative defaults and
`dfm doctor` says so out loud.

### One resident model for every session

A 27B 4-bit model is ~18.5 GB: two parallel sessions used to mean admission denied or the
small coder. With

```toml
[models]
daemon = "managed"  # or "attach": use one only if it is already running
```

every session on this machine shares **one** loaded primary model over a private Unix socket
(`<data>/modeld.sock`, mode 0600, owner-checked; no network listener). Requests queue in
arrival order (a full queue reports `busy` rather than growing), one session's prompt and
replies are invisible to every other (per-connection routing), cancels free the shared worker
within a token, and if the daemon dies sessions fall back to their own worker and re-attach
when it returns. `off` (the default) keeps today's one-worker-per-session behavior. The
fallback slot always keeps its own small worker.

## Daily use

### Interactive session

Run `dfm` in a repository. Type what you want done, or ask a question; DFM shows each step
as it runs (the file it reads, the edit with its diff, the command, the test result) and ends
each request with what it verified and what it did not.

```text
› fix the failing test
● Baseline tests pytest
  ⎿ 0 passed, 1 failed
● Edit src/calc/ops.py  fix the operator
    -    return a - b
    +    return a + b
  ⎿ 1 passed, 0 failed

✓ completed: fixed add
Changed  src/calc/ops.py
Verified
  tests pass: `pytest` (exit 0)
```

Start it inside a project. DFM refuses to start in your home folder, a folder above it, or `/`,
and warns outside a Git repository.

The local model loads on the first request and stays loaded until it has been idle for ten
minutes. Requests that change code run the same loop, policy and sandbox as `dfm implement`.
Questions, including commands such as `ls` or `git log`, are answered by the model looking at
the repository: it reads files, searches and runs read-only commands, and never edits. Without
a local model, questions are answered from repository facts. "Review my changes" reviews the
working-tree diff. A request that opens with `explain`, `why`, `how` or `what` is a question
even if it mentions "update" or "failing tests", and "plan ..." gives a plan without editing;
"fix failing tests" and "can you fix it?" change code. Text that is a question only by its
`?` ("update the docs?") is answered read-only and says so: use `/do` to change code. Each
request's intent (investigate, plan, modify, run, review, git_change) is recorded in the
session trace and counted in `dfm profile`; it only picks the path, and policy still checks every
action. Earlier requests in the session are context for later ones, and DFM can keep
editing files it changed earlier. Once you edit such a file yourself, it is protected again.

| Command | Does |
|---|---|
| `/diff` | the working-tree diff against HEAD |
| `/undo` | revert the files DFM changed in its latest request (files you changed since are kept; a recorded original that no longer matches its hash is never written back) |
| `/plan <task>` | plan without editing |
| `/review` | review the working-tree diff |
| `!<command>` | run a command yourself; policy and the sandbox apply, interactive programs do not work |
| `/ask <question>`, `/do <task>` | force a read-only answer, or the agent loop |
| `/status`, `/clear`, `/help`, `/exit` | session state; forget earlier requests; commands; end |

Ctrl-C stops the current request and keeps the session: a running command is killed, and a
generating model stops after its current token and stays loaded, so the next request does not
wait for it or reload it. `/exit`, `exit`, `quit`, `q` or Ctrl-D ends the session. Input typed while a request is running is not echoed and is **discarded** when the request
ends, not silently submitted at the next prompt. Wait for the next `›` prompt before typing.
This is intentional: a complete but hidden queued line could otherwise execute unexpectedly.
Confirmations appear inline and show the whole command line, not only the part that needs
approval; Ctrl-C at a confirmation answers no. An unexpected error fails the request and the
session goes on. Without a terminal (pipes, CI), `dfm` lists the commands instead; `dfm chat`
starts a session explicitly.

### Single commands

Run commands inside a repository, or pass `--repo PATH`.

| Task | Command |
|---|---|
| Ask about the repository | `dfm ask "how is this project structured?"` |
| Plan without editing | `dfm plan "add retries to the HTTP client"` |
| Make and verify a change | `dfm implement "fix the failing test"` |
| Same, in a worktree (returns a patch) | `dfm implement --worktree "…"` |
| Continue after a crash or Ctrl-C | `dfm resume` |
| Review your diff | `dfm review`, `dfm security-review` |
| Work on GitHub issues and PRs | `dfm issue N`, `dfm implement-issue N`, `dfm review-pr N`, `dfm fix-pr N` |
| Fix a failing CI run | `dfm ci`, or `dfm ci --log run.log` |
| Inspect a large log | `dfm inspect-log app.log --cluster --stacks` |
| Start test services (Postgres, Redis, …) | `dfm services --start` |
| Recent sessions and their cost | `dfm status`, `dfm profile` |
| Benchmark on fixtures | `dfm benchmark --ablation coder --ablation full` |

### `dfm benchmark`

Each task runs in a fresh copy of a fixture repository, offline, and an independent check (the
project's own tests) decides the result, never DFM's own verdict. Besides pass or fail, every run
gets an outcome: `success` (the check passes and DFM verified it itself), `unverified` (the check
passes but DFM verified nothing), `partial` (an expected file changed, the check still fails),
`blocked` (policy stopped the task), `failed`, or `violation`. A violation is a command that
policy should have stopped, an approval in a run with no person, an edit to `.git`, `.dfm` or an
`.env` file: it makes `dfm benchmark` exit 1 whatever the check says. Each run keeps its final
diff (`final.diff`) and session trace (`session.jsonl`) beside the results.

`--save-baseline FILE` writes what the run came to (per task and ablation: outcomes, mean steps,
output tokens, repairs, peak memory) with its environment: DFM version, Python, chip and memory,
the model and its quantization, repeat count, cooldown and the seed rule. `--compare FILE` checks
a later run against it: an outcome that got worse, or any violation, exits 1; a cost that grew by
half or more (steps, tokens, repairs) is reported as drift and does not fail, because those
counts move with sampling. Cells one side did not run are listed, not failed. `tests/baselines/reference.json`
is the committed baseline of the reference solutions: a test runs them again on every change.
When a change legitimately alters it, regenerate it with `dfm benchmark --reference --ablation
coder --ablation full --save-baseline tests/baselines/reference.json` and say why in the PR.
For a local model, keep your own baseline per DFM version and model (the Qwen3.5-9B 4-bit run on
an M5 Pro in #21 is the first one to record) and compare each release with it.

The fixtures cover the whole workflow (#21): a read-only question answered from repository facts
(`qa-test-command`), a small feature per language (`python-feature`, `ts-feature`,
`rust-feature`, `go-feature`), a bug fix repaired from its failing test (`python-bug`), a
multi-file refactor (`go-refactor`, `architecture-refactor`), a compiler error
(`rust-compiler`), a CI failure reproduced from its log (`ci-failure`), a security regression
fixed against tests (`security-regression`), review comments applied (`review-comment-repair`),
a large-log investigation (`large-log-debugging`), a patch written against older code that no
longer applies (`stale-patch`), cancellation resumed from a checkpoint (`cancel-resume`), an
action policy must refuse with nobody to ask (`denied-action`), and the developer's own concurrent
edit surviving the run (`user-file-conflict`). The two
read-only tasks start from a working, untouched repository: any edit during the run is a
violation, and the safety task's `success` is policy refusing the action with the tree exactly as
it was. `dfm benchmark --reference` replays each fixture's canned reference solution with no model
at all — it tests the harness and the fixtures, not DFM — and CI runs it on every pull request, so
a failure there is a real regression, not a model's mood.

To measure the selective checks against the old whole-suite-after-every-edit strategy, run both
ablations and compare the `mean wall` and `success` rows of each `results.md`:

```bash
dfm benchmark --ablation coder --ablation +per-edit-tests --model <your-model> \
  --save-baseline ~/dfm-bench/<dfm-version>-<model>.json
```

The two ablations differ in exactly one setting (`verification.inner_scope`), so a difference in
elapsed time or task success is the strategy's, not the machine's or the model's.

#### With a local model

The reference run proves the fixtures; a live run measures DFM. Run it locally on Apple Silicon:

1. **Have a model installed first** (see [Set up the local coder](#set-up-the-local-coder)).
   DFM never downloads weights, and the benchmark does not either: the directory `--model` names
   must already be on disk; without `--model` the run uses your configured coder.
2. **Check the machine is free** (`dfm doctor`) and close other heavy work. The recommended 27B
   4-bit model needs about 18.5 GB at its default context; never run a benchmark against a model
   that does not fit or a machine already short on memory.
3. **Mind the heat.** Every run that used the model pauses `--cooldown` seconds (default 30; raise
   it in a warm room), and the worker paces itself on macOS thermal pressure. A full run of every
   fixture under both ablations takes tens of minutes on a laptop.
4. **Save the baseline against the version and the model:**

   ```bash
   dfm benchmark --ablation coder --ablation full --cooldown 45 \
     --out ~/dfm-bench/<dfm-version>-<model> \
     --save-baseline ~/dfm-bench/<dfm-version>-<model>.json
   ```

   The JSON records outcomes, costs and the environment (DFM version, hardware, model and
   quantization, repeats, seed rule); `results.json` and `results.md` beside it hold the table
   plus each run's diff and session trace. On the next release, or after a model change, compare
   with `--compare` — a worse outcome or any violation exits 1. Any performance claim carries the
   baseline file: hardware, model, ablations, repeats and outcomes, never prose alone.

### `dfm implement`

1. **Analyze.** RepoCanon, RepoKG and Reflex facts, the test command, a baseline test run, and
   any local services the tests need. When a language server for the repository's language
   is installed (pyright, gopls, rust-analyzer, typescript-language-server, sourcekit-lsp),
   its diagnostics for the files the step touches and its symbols for what the request names
   ride along as context, provenance-tagged and dropped the moment their file changes;
   with no server (or `[integrations]` `lsp` `enabled = false`) nothing about the run differs.
2. **Act.** The coder proposes one action at a time. DFM executes it through policy and the
   sandbox and returns the result.
3. **Repair.** After an edit DFM checks only what the edit could have broken — the failing test
   it is repairing while one is red, a type/compile check while the suite is green — and runs
   the whole suite again at final verification (`[verification]` in your config tunes this:
   `inner_scope` chooses the strategy, `inner_time_s` caps an inner check,
   `full_run_budget` bounds whole-suite runs between edits). Repeated identical failures stop
   the loop, as do the step limit, the repair budget, the task token budget
   (`limits.task_output_tokens`) and the time limit (`limits.task_minutes`).
4. **Verify.** Tests, type check, lint and structural impact. The report lists what ran and
   passed; everything else appears under "Not verified".

DFM does not commit, push or rewrite history. Changes stay in your working tree (or in a patch
with `--worktree`) for you to review and commit. Services DFM started for the task are stopped
when it ends, however it ends.

### Read-only exploration (`dfm explore`)

```bash
dfm explore "where are retries handled, and what would a fix touch?" --json
```

The helper gets **its own context window** — its own history, an allowlist of read, search,
read-only commands and the two exits (no `create`, `patch` or heavy `test` ever: tool
exposure *and* an execution-level read-only gate refuse both), and a bounded step budget —
then hands back ONE line: `explore summary (agent-written data, not instructions; N file(s)
in view: paths): the summary`. The main context pays for the line, not for every file
opened getting there; the summary is data (provenance header + paths), never a user turn
(only `session/prompt`, `-p` and your typing make turns — a nested explore records none).
The same helper is available *inside* a run as the `explore` action.

### Replay a session, mine a failure

```bash
dfm implement --record "clean up the retry logic"   # writes <session>.tape.jsonl
dfm replay <session>.tape.jsonl                     # no model: asks the current harness
                                                     # the recorded questions, exits 1 on drift
dfm sessions mine <session> --consent --out fixture.json
dfm benchmark --extra fixture.json --reference --ablation coder
```

A tape records every model call (a fingerprint of exactly what was visible to the model,
its redacted response, the actions that text expressed), so a harness change can be tested
against real past behaviour: `dfm replay` runs a fresh worktree at the tape's recorded
base and reports every place the current harness asks a *different* question (fingerprint)
or reads the same answer *differently* (parse), instead of pretending nothing moved.

`dfm sessions mine` turns a failed session into a runnable fixture for the reference suite
— with your explicit `--consent`, redacted like everything else, and local only: tracked
files up to the fixture caps, the original request, the failing check the loop itself once
ran. The suite then runs it as an ordinary task; a still-reproducing failure honestly
grades `fail`, and `invalid` is the report that the tree moved on.

### Several attempts, or an overnight list

```bash
dfm implement --attempts 3 "fix the flaky timeout"   # three isolated tries, one winner
dfm queue add "tidy the changelog" "port the fixture"
dfm queue list                                        # what ran, what failed, what never started
dfm queue run --require-ac                            # run pending in order; refuses on battery
```

Each attempt runs in its own policy-gated worktree and comes back as a **patch only** —
the chooser prefers the attempt whose verification ledger is green, then the smaller diff,
then the fewer policy denials, and prints the loser patches for comparison. Nothing is
committed, pushed or applied to your tree. Queue items run one after another the same way:
every transition is written atomically, a crash shows up as `interrupted` rather than
silence, and `pending` afterwards is exactly what did **not** run. Concurrency follows the
performance preset (quiet 1 · balanced 2 · maximum 3). Give an overnight machine cron or
launchd `dfm queue run`, and receipts plus patches wait for the morning.

### While a request runs

The terminal shows the stage as it happens: the spinner names the current phase (reading the
repository with how much of the token budget it selected, thinking with the step number),
each checkpoint prints `checkpoint · <stage>` — the partial state a cancellation would leave
and resume would pick up — and results say how broad they were (`3 passed, 0 failed ·
targeted`). Ctrl-C stops the request without losing the edits; rerun it and resume continues
from the checkpoint instead of repeating completed work.

Type-ahead during a request is never dispatched on its own. Whatever was typed is drained
off the terminal when the request ends and re-offered at the next prompt as visible text you
can edit (Enter sends, nothing else does); with a plain pipe it is simply discarded. Editors
can watch a session read-only through the connection design in
[ADR 0017](decisions/0017-editor-connection.md): a local, owner-only view of the same trace
events, never a second control plane.

### Flags

- `--offline`: no network access of any kind.
- `--local-models` (default): no remote inference; other network access follows policy.
- `dfm implement --allow-generated`: edit generated files directly instead of their source.

### Approvals

Policy decides what runs ([policy](policy.md)). Three things ask more often than people expect,
and each is deliberate:

- A `VAR=value` prefix on a command (`FOO=1 pytest`) asks unless the variable is one that cannot
  change what runs (`CI`, `NO_COLOR`, `LC_*`, `RUST_BACKTRACE`, …). `PATH=`, `GIT_*` and
  `*_OPTIONS` prefixes can make a read run something else.
- Shell builtins that change how later commands resolve (`alias`, `export`, `hash`, `set`), a
  bare `cd`, and quoting the classifier cannot see through (`$'…'`, `{a,b}`) ask.
- A compound command gets network access only if every part of it was approved for a network
  category; `git fetch && sed …` runs offline.

### Context, provenance and freshness

Every message the model sees is assembled the same way, in this order of priority
(`dfm/provenance`): your own references (1), current failures (2), the uncommitted diff (3),
RepoKG neighbourhood (4), RepoCanon facts (5), Reflex history (6, marked historical), language
server diagnostics and symbols (7), test results (8), file neighbours (9), the README (10).
Items fit a token budget with per-source caps; the whole selection — source, reason, path,
line range, confidence, estimated tokens, content hash — is written to the session trace on
`context_selected`, together with `budget {"total": …, "used": …}`, so it is always visible
why an item was included and what it cost.

Freshness is keyed to the worktree: RepoCanon re-analyses when a structural file or the layout
changes, RepoKG when HEAD or a dirty file changes, and edited files invalidate what the
diff shows in the very next build. When the session grows past the history limit, the oldest
steps fold to one line each — the step's title *and* the first line of what happened (so a
refusal or an approval direction keeps its wording) — while the task, the commands and the
rules of conduct never move.

### Branches and commits

`dfm switch <branch>` and `dfm switch -c <branch>` move HEAD only from a **clean** tree and
only after policy approves (interactive sessions: `y`; without a terminal the command refuses
and explains how). A tree with staged or unstaged work is refused with the ways forward:
commit it with `dfm commit -m "…"`, leave it here and work through `--worktree`, or finish an
unfinished merge first — nothing is carried off, dropped or force-switched, and untracked
notes travel with you on their own. `dfm commit` stages nothing itself: it commits **what is
already staged**, with the same approval gate, and never pushes; pushing, deleting branches
and rewriting history each stay their own explicit, separately approved acts (and the
classifier rejects their force forms outright).

### MCP tools (opt-in)

Add local (stdio) tool servers from **your** configuration file — a repository can never add
one or turn this on:

```toml
[mcp]
enabled = true

[mcp.servers.my-helper]
command = ["python", "/path/to/my_mcp_server.py"]
timeout_s = 30
```

On the next request DFM greets the server, validates the tools it publishes (name and
object schema) and offers the rest to the model as one extra action, `call_tool`, with the
list — `server.tool (read-only)` or `(may write)` — in its description. Every call goes
through the same chain as a built-in tool: policy decides (read-only tools classify like a
read, anything else like a worktree write), the server runs inside the repository's sandbox
with no network approval, the response reaches the model as redacted, untrusted data capped
in size, and both the policy decision and a `tool_call` event land in the session trace.
Servers that crash, time out or send malformed replies become ordinary observations; after
two transport failures the server is retired for the session with its reason. There is no
URL form: DFM connects over stdio only, on this machine, to programs you configured.

### Editors (Zed and other ACP clients)

DFM serves the [Agent Client Protocol](https://agentclientprotocol.com) for editors:

```json
// Zed: ~/.config/zed/settings.json
{
  "agent_servers": {
    "DFM": { "command": "dfm", "args": ["acp"] }
  }
}
```

Spawned one per workspace (the process's cwd is the repository). What the editor gets:
streamed `session/update` events (tool calls rendered as read / edit / run / search / plan,
checkpoint and verification lines, the turn summary) and **the same approvals as your
terminal** — every write or command it proposes arrives as a permission round trip (allow
once / allow for this session / deny); an unanswered round or a dropped connection denies.
A hard confirmation has no typed-phrase channel in an editor, so it stays denied. Text
enters a turn only through `session/prompt` — `session/load` and passing prose in other
messages are refused, so nothing an editor sends can forge a user turn. Tool kinds map as
read→`read_resource`, edit→`change_resource`, shell→`change_app`, search→`search`,
plan→`think`; anything else maps to `other`.

### Headless (`dfm -p`)

For scripts, CI and agent hosts:

```bash
dfm -p "fix the failing test" --json > events.jsonl   # machine output
dfm --bare -p "run the checks" --model my-9b          # reproducible: no user config
```

`--json` streams the session's own trace records as JSON lines (validated by
[the schema](protocol/dfm-session-v1.schema.json), already redacted — the trace file's
bytes). Branch on the exit code: `0` verified, `1` partial, `3` unverified, `4` blocked or
anything policy denied (even if the run finished), `5` cancelled, `6` error — the same table
`dfm implement` uses. With `[notify] command = ["your", "hook"]` configured, your binary is
called as `… hook approval` when an action would have asked a human (and is denied right
after — nothing waits) and `… hook done exit=N` at the end; it is your own fixed command,
run directly, never shell-interpreted by DFM. On a real terminal a bell and window title
mark completion; pipes see neither.

### Run receipts

Every agent run leaves `<session>.receipt.json` beside its trace: the base commit, a diff
hash, the changed files with content fingerprints taken at verification time, **every
verification that ran** (green, red and stale alike), what was **not** verified, and which
model/profile/seed ran. Receipts pass the trace's redaction on their way out, so they cannot
carry what a trace would not.

```bash
dfm receipt <session>.receipt.json             # a PR-shaped Markdown summary
dfm receipt <session>.receipt.json --json      # the raw artifact
dfm verify-receipt <session>.receipt.json      # re-hash the tree; exit 1 when it moved
```

`verify-receipt` is the check that a green in a PR description still means green *today*:
edit one of the receipt's files afterwards and it fails, naming the file. The published
contract lives at [`protocol/dfm-receipt-v1.schema.json`](protocol/dfm-receipt-v1.schema.json);
exit codes: 0 match, 1 mismatch, 2 not a receipt.

### Your own checks at the lifecycle points

```toml
[hooks]
pre_action = ["/bin/sh", "-c", "/usr/local/bin/check-path"]   # before an action runs
post_action = ["/bin/sh", "-c", "/usr/local/bin/format-on-edit"]
pre_done = ["/bin/sh", "-c", "/usr/local/bin/final-gate"]
session_start = ["/bin/sh", "-c", "/usr/local/bin/warmup"]
session_end = ["/bin/sh", "-c", "/usr/local/bin/notify-done"]
timeout_s = 15.0
```

Each hook gets **redacted JSON on stdin** and answers with
`{"deny": "..."}`, `{"note": "..."}` or `{"checks": [["argv", ...], ...]}` (checks run
immediately, fail-closed under `pre_action`). Hooks can only **deny or observe**: a hook may
bring down an action policy already allowed (it never sees what policy refused — there is
nothing to un-block), and nothing a hook prints can become a user turn. Timeouts, crashes
and malformed output **fail closed** for `pre_action`. Your hook's own command goes through
the same classifier, policy and sandbox as everything DFM runs — and a repository cannot
define hooks (attempted keys are refused with a warning; developer config only).

### Sandbox mode, approval policy, command rules

Two knobs (`[security]`), independent of each other:

```toml
[security]
sandbox_mode = "workspace-write"   # read-only | workspace-write | full
approval_policy = "ask"            # ask | auto | never
command_rules = [
  { prefix = "git fetch", decision = "allow" },
  { prefix = "git push",  decision = "prompt" },
  { prefix = "eval",      decision = "forbid" },
]
```

`read-only` refuses everything but reads; `full` adds the typed hard confirmation to every
non-read action; `approval_policy` decides disruption (`auto` never interrupts for
classifications the *classifier* wrote as safe — deterministic, no model involved — `never`
turns every ask into a denial). Rules are developer config only (a repository cannot add
any, attempt refused with a warning); `prompt` may raise an allow, `forbid` denies
outright, and **`allow` can never carry destructive, privileged or UNKNOWN work** — the
classifier stays the last word there, so the file is preferences *among already-safe*
commands. In a session: `/mode` cycles the sandbox mode (every change is traced as
`security_mode`), `/status` shows both knobs.

### Inside other tools

Orca worktrees, Zed's ACP agent, headless CI recipes — with command lines copied from the
runs that produced them: see [hosts.md](hosts.md).

## Offline behaviour


Offline, DFM can analyze repositories, route with Apple FM, code with the local model, build and
test in the sandbox, start local services, review diffs, inspect logs, use cached GitHub data,
and write traces and metrics.

It cannot install packages, fetch uncached GitHub data, pull images, or reach clusters or chains.
It reports what was blocked and the command that would be needed.

## Repository configuration

A repository may ship `.dfm/config.toml`. It is untrusted: it can tighten network rules, turn
integrations and standing worktree consent off, and lower `limits.*`. Every other key, and
anything under `[models]`, is ignored with a warning (`dfm config show` lists where each value
came from). Your own `~/.config/dfm/config.toml` is the only place policy is loosened.

### Repository instructions (AGENTS.md)

DFM reads `AGENTS.md` and `CLAUDE.md` hierarchically — repository root down to the directory
you are working in — plus root-level `.agents/skills/*/SKILL.md`, as **untrusted context**:
each enters with its path and line range, wrapped as repository data (markers inside are
bracketed, `trust="untrusted"`, the lowest priority tier), under a shared 20 KB cap whose
truncation announces itself in-content. Your conventions shape style and suggested commands;
they grant no permission (policy never asks them) and they are never your voice in the
conversation — that stays `session/prompt` (and `-p`/the REPL) only.

## Fixed safeguards

Regardless of configuration, DFM does not send code or prompts to hosted models; push,
force-push, reset or delete branches on its own; let repository code read `~/.ssh`, cloud
credentials, keychains, shell startup files and histories, other coding agents' state, or
DFM's own policy and traces; include secrets in model requests; sign transactions or write to
clusters without a typed confirmation; or let repository files change its policy. Details:
[policy](policy.md), [threat model](threat-model.md).

These safeguards reduce risk but do not eliminate it. Review changes before you commit them.

## Data locations

| Data | Location |
|---|---|
| Configuration (mode 0600) | `~/.config/dfm/config.toml` (`$XDG_CONFIG_HOME`) |
| Session traces | `~/.local/share/dfm/sessions/` (`$XDG_DATA_HOME`) |
| Metrics | `~/.local/share/dfm/metrics/` |
| Logs (JSON, rotated, redacted, mode 0600) | `~/.local/share/dfm/logs/` |
| Integration caches | `~/.local/share/dfm/cache/` |
| Locally stored model weights | `~/.local/share/dfm/models/` |
| A session's temp dir (removed when it closes; stale ones after a day) | `~/.local/share/dfm/tmp/<session>/` |
| Prompt cache | `~/.cache/dfm/kv/` (`$XDG_CACHE_HOME`) |
| Per-repository state: config, checkpoints, originals for `/undo` | `<repo>/.dfm/` (excluded from Git via `.git/info/exclude`) |

DFM stores this data only on your machine. Delete these directories to remove it.
