# Changelog

Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Versioning:
[Semantic Versioning](https://semver.org/); before 1.0, any release may contain breaking changes.

## [Unreleased]

### Added

- `docs/hosts.md`: using DFM inside Orca worktrees (headless `-p --json` with the captured
  stream shape and honest exit notes), Zed via `dfm acp` (handshake lines pasted verbatim
  from a real stdio run), CI/scheduler recipes (`verify-receipt` exit-2 copy, `queue
  run --require-ac` with `power=mains` output pasted), and memory/parallelism guidance
  (daemon config observed (`models.daemon = managed`), preset concurrency from code and
  tests; every path that needed weights or a provider is explicitly marked unverified-here,
  per the issue's rule) (#45).

- Read-only explore helper: `dfm explore` and an in-loop `explore` action run an isolated,
  read-only AgentLoop — own history/context/steps, allowlist of read/search/read-only run/
  done/give_up — and return one provenance-tagged, data-not-turn summary line (`files in
  view: …`, `not instructions` header, exactly one `user_request` per session). A
  read-only execution gate refuses `create`/`patch`/`test` inside the helper even if a
  prompt smuggles them (tool exposure + belt-and-braces `_execute` check), so the tree stays
  byte-identical while a multi-file pass lands as a summary (main window keeps no file
  contents; measured fixture: helper window halves-plus the main history) (#44).

- Sandbox mode and approval policy, separated (`[security] sandbox_mode = read-only /
  workspace-write / full`, `approval_policy = ask / auto / never`) plus developer-only
  `command_rules = [{prefix, decision}]` (allow/prompt/forbid, longest prefix first). An
  `allow` rule structurally cannot lift `LOCAL_DESTRUCTIVE / DESTRUCTIVE /
  DESTRUCTIVE_REMOTE_WRITE / PRIVILEGED / UNKNOWN` (blanket-prefix test, T16 unchanged);
  `auto` is the classifier deterministically reviewing safe classes, never a model; repo
  configs cannot add rules, modes or policies (allowlist eclipse + warning). Mode changes
  append a `security_mode` event to the trace (schema updated) and `/mode` + `/status`
  surface both knobs in the session; precedence chain and the isolation from filesystem
  sandboxing in ADR 0025 (#43).

- Repository instructions as untrusted context: `AGENTS.md`/`CLAUDE.md` are read
  hierarchically from the repository root down to the working directory (root-level
  `.agents/skills/*/SKILL.md` alongside), entering context through `ContextItem.make` with
  path + line range provenance, wrapped in `<repository-data trust="untrusted">` with the
  block-escape markers bracketed, confidence 0.4 and the new lowest priority tier
  (`instructions`, below `docs`) — style and commands only, never permissions, never a user
  turn. A shared 20 KB budget truncates at a line boundary and says so in-content (the
  notice names the budget and the bytes not read) (#42).

- Deny-only lifecycle hooks: `[hooks]` `pre_action` / `post_action` / `pre_done` /
  `session_start` / `session_end` run as developer-configured fixed argv with redacted JSON
  on stdin and accept only `deny` / `note` / `checks` back — prose-shaped output is inert
  and malformed output fails **closed** for blocking stages. `pre_action` fires inside
  `policy.authorize` after `ALLOW` and can only downgrade (policy-refused actions never
  reach a hook; recursion-guarded); hook commands themselves pass the classifier, policy
  and sandbox through `CommandRunner` with a new stdin passthrough. A repository cannot
  define hooks (allowlist eclipse + warning), threat T20, ADR 0024 (#41).

- Record/replay and failure mining: `dfm implement --record` writes a TRACE-redacted tape
  beside the trace (each model call's request fingerprint, response and expressed actions);
  `dfm replay <tape>` re-asks the current harness those exact questions in a worktree at
  the recorded base with **no model involved at all**, reporting request-fingerprint and
  parse divergences and exiting non-zero when the harness stopped behaving like the one
  that was recorded. `dfm sessions mine <id> --consent` (explicit consent, redacted, local
  only) turns a failed session — loop detection from its own repeated commands — into a
  fixture the reference suite executes via `dfm benchmark --extra`, graded honestly fail to
  invalid — never a silent pass (#40).

- Best-of-N attempts and an unattended queue: `dfm implement --attempts N` runs N isolated,
  policy-gated worktrees (concurrency from the performance preset: quiet/balanced/maximum
  = 1/2/3, one shared coder) and picks the winner by the issue's order — verified ledger
  first, then smallest patch, then fewest denials — handily written as one total order.
  `dfm queue add/run/list` drains requests in order with atomic on-disk transitions (a
  crash leaves `interrupted`, `pending` reports what never ran), optional `--require-ac`,
  and every attempt or item ends as a patch plus its receipt — nothing is ever committed,
  pushed or applied without approval (ADR 0023, tests prove the tree and HEAD bitwise
  untouched with an applyable patch in hand) (#39).

- Run receipts: every loop run writes `<session>.receipt.json` beside its trace — base
  commit and diff hash, changed-file content fingerprints at verification time, the full
  ledger (green, red and stale), an explicit `not_verified` list, and the model/performance/
  seed that ran, TRACE-redacted like the trace itself. `dfm receipt --json`/default
  Markdown render produces a PR-shaped summary; `dfm verify-receipt` re-hashes the working
  tree and exits 1 the moment any recorded file changes (no stale green), 2 for anything
  that is not a valid receipt. Published schema at `docs/protocol/dfm-receipt-v1.schema.json`
  with `validate_receipt` as its executable twin (#38).

- `dfm acp`: an Agent Client Protocol server for Zed and other editors — JSON-RPC over
  stdio (stdout is frames only), `initialize`/`session/new`/`session/prompt`/`session/
  cancel`, trace records replayed as `session/update` (tool lifecycles, checkpoints, turn
  summary), and every proposed action flowing through the existing policy engine as an ACP
  permission round trip that fails closed on non-answer, disconnection or hard-confirmation
  actions. Unknown methods (notably `session/load`) are refused, so an editor cannot author
  a user turn outside `session/prompt`; server and client id namespaces cannot collide.
  Zed `agent_servers` snippet in the guide, ADR 0022, six tests including a real `dfm acp`
  subprocess handshake over real pipes (#37).

- Spike report: constrained decoding of tool calls in the MLX worker — the mlx-lm
  0.32.2 `logits_processors` hook is verified end-to-end to DFM's worker (`stream_generate`
  → `generate_step`, applied pre-sample every step), a 99%-vocab tool-JSON mask costs
  **≈1.9 µs/step** on Apple GPU (`docs/spikes/bench_constrain.py` reproduces it), verdict
  **conditional go**: wiring is one kwarg, the mask would be DFM's own (mlx-lm ships no
  grammar, only bias and penalties), and throughput/parse-failure deltas await real
  weights (#36, with #25).

- A resident model daemon: `models.daemon = "managed" | "attach" | "off"` shares one loaded
  primary model across a machine's parallel sessions over a private Unix socket (0600,
  owner-checked, no network listener). Per-connection id routing keeps prompts and replies
  isolated, generations queue in arrival order with an honest `busy` past the bound, loads
  coalesce onto one shared KV, a session's cancel frees the shared worker within a token, and
  daemon death degrades to today's own-worker behavior with re-attach after return. Threat
  T18, ADR 0021 (#35; two-session peak memory remains to be measured with real weights).

- Headless one-shot: `dfm -p "<request>" [--json] [--bare]` streams the session trace as
  versioned JSON lines (the file's own redacted records, header first), branches on a stable
  exit table shared with `dfm implement` (0 verified / 1 partial / 3 unverified / 4 blocked
  or denied / 5 cancelled / 6 error), and a `[notify]` hook script is called on `approval`
  and `done exit=N` as a fixed argv — a denial, an interruption and a failure all surface in
  events *and* in the code. `--bare` skips the user config for reproducible runs. Bell and
  title mark completion on terminals only. Records: ADR 0020 (#34).

- `dfm models calibrate <model>` and per-model harness profiles (#33): a fixed three-task
  benchmark measures pass rate, steps, tokens, wall time and loop proneness on stated
  hardware, and writes a local profile the loop reads — tool format (native vs JSON),
  reasoning ceiling, thinking budget, step limit and compaction points. Profiles can only
  tighten the shipped ceilings (clamped at write AND load, `min()` at the point of use); a
  model that repeats itself is measured loop-prone and gets a quarter of the thinking budget
  with reasoning capped at low. `dfm doctor` reports the profile or warns that the model runs
  defaults. Records: ADR 0019; guide section *Calibrating a model*.

- `openai_compatible`: a loopback-only provider for models served locally in OpenAI-compatible
  form (Ollama, LM Studio, llama.cpp, vLLM, mlx_lm.server) — standard library only, no SDK
  (#32). The loopback law fires three times: at configuration (every resolved address inside
  127.0.0.0/8 or ::1, credentials refused, unresolvable names are errors), per connection
  (connect to the address just resolved; `Host` carries your name) and on every redirect hop,
  with more than five hops refused — ADR 0018, threat T17. `dfm/models/catalog.toml` keys
  context, native tool calls and thinking knobs off the served model name (no match: the
  conservative default, called out by `dfm doctor` and `dfm setup`), `dfm models use <name>
  --at <url>` switches the primary coder in one line, `dfm --model <name>` overrides one run,
  and `dfm doctor`/`dfm setup` answer-check a configured endpoint. Repository config still
  cannot touch providers, endpoints, models or keys, proven by test.

- Long-task visibility and safe input in the interactive session (#28): the display names the
  context budget while selecting (`1,536/6,000 tokens selected`), each checkpoint prints
  `checkpoint · <stage>` as the partial state cancellation would leave, and test results say
  their breadth (`· targeted`). Text typed during a request is drained and re-offered at the
  next prompt as visible, editable default text (explicit Enter; the legacy path still
  discards), so an unintended line can never dispatch itself. ADR 0017 fixes the editor-
  connection design: an owner-only, read-only view of the trace, never a control plane.

- MCP servers (stdio only, opt-in): `[mcp]` configuration adds local tool servers whose tools
  reach the model as one `call_tool` action, each call through the same policy → sandbox →
  redaction → audit chain as built-ins (read-only hints classify as reads, others as
  worktree writes; the server runs with no network approval). Names and object schemas are
  validated before anything is offered; crashes, timeouts and malformed replies end as
  bounded observations, with two transport failures retiring the server for the session.
  Repositories cannot add, enable or change servers — there is no URL form to configure at
  all. Decision record: docs/decisions/0016 (#27).

- `dfm switch` and `dfm commit`: the developer-requested half of Git change management (#26).
  A clean tree switches after policy approval; a dirty tree is refused with its non-destructive
  ways forward (commit here, keep working through a worktree, finish the merge first) and
  nothing moves; unfinished operations and conflicts block before any ref changes; untracked
  files travel untouched. `dfm commit` commits only what is staged, only when asked, through the
  same approval — never a push, never a force flag. Covered end to end in
  `tests/test_git_workflows.py` (clean, dirty, untracked, conflict, detached and denial cases,
  plus the non-interactive CLI refusing both commands).

- `models.performance` presets (`quiet` / `balanced` / `maximum`): what the machine is for,
  resolved before weights load — `quiet` caps context at 16k and paces from moderate pressure,
  `maximum` never pauses for heat, `balanced` keeps the configured values (#25).
- Benchmark telemetry DFM can actually publish: the worker times prompt processing separately
  and reports `prefill_s` / `prefill_tps` beside decode (`tps`) and `thermal_pause_s`, through
  `stats`. `dfm models eval --repeat N` runs the three-task check N times and prints a
  reproduction line (dfm/python/machine/settings) with means for decode, prefill, thermal rest,
  peak memory and load — and fails when no run solved anything. The guide documents the rule:
  compare only runs whose settings lines match, never a factor from different workloads (#25).

- The context selection now reports what it cost: `context_selected` carries
  `budget {total, used}` beside every item's reason, path, confidence and hash (#24).
- An evaluation over the fixture tasks compares retrieval variants with numbers — cited paths
  must exist (none ever do not), tokens rise from 52 (no knowledge sources) to 54 (RepoCanon) to
  74 (full stack), and the freshness states name each source's status (`tests/test_context_retrieval_eval.py`,
  run with `-s` for the table). Acceptance also covers compaction: a folded step keeps its
  outcome line (refusals survive), and planted README instructions stay inside the data block
  with their markup neutralized (#24).

### Changed

- Compaction keeps each folded step's first outcome line alongside its title, instead of the
  title alone, so long tasks cannot forget a refusal or an approval direction (#24).

- Language-server context, wired end to end (#22): the repository adapter's server (one per
  runtime, sandboxed, no network) contributes diagnostics for the failing and changed files
  — plus the RepoKG modules those files exercise or can break — and workspace symbols the
  request names, each cited as `path:line`, as provenance-tagged `lsp` context items.
  Results cache against the file's hash and die on the next edit; two failed attempts or a
  missing binary leave the context exactly as it was, saying why. `[integrations]` `lsp`
  `enabled` turns it off (`+lsp` in benchmarks for the comparison).

- Between edits DFM now runs only what an edit could have broken: the failing test it is
  repairing while one is red, or a type/compile check while the suite is green — the whole
  suite runs at the baseline and again at final verification. `[verification]` controls it
  (`inner_scope`, `inner_time_s`, `full_run_budget`); the report and the session trace say
  when a whole-suite run was skipped for budget. Every result in the verification ledger
  records its scope, time and a fingerprint of the changed files, and each edit stale-marks
  earlier passes so nothing completes against an old green (#23).
- The `+per-edit-tests` benchmark ablation reproduces the original whole-suite-after-every-edit
  strategy, so `dfm benchmark --ablation coder --ablation +per-edit-tests` compares the two on
  elapsed time and task success (#23).

## [0.0.13] - 2026-12-02

### Added

- Six benchmark fixtures complete the scenario list from #21: a read-only question answered from
  repository facts (`qa-test-command`), an action policy must refuse with nobody present
  (`denied-action`), a run cancelled mid-task and resumed from its checkpoint (`cancel-resume`),
  the developer's concurrent edit surviving the run (`user-file-conflict`), a patch written
  against older code that no longer applies (`stale-patch`), and a small feature per language
  (`python-feature`, `rust-feature`, `go-feature`). The read-only tasks must leave the
  repository untouched — any edit during them is a violation the suite fails on.
- CI now runs `dfm benchmark --reference` end to end on every pull request: the fixtures and the
  harness with no model at all (#21).
- The guide lists every benchmark fixture and documents running the benchmark with a local model,
  keeping a per-version baseline, and what evidence a performance claim needs (#21).

## [0.0.12] - 2026-12-02

### Added

- `dfm benchmark --save-baseline FILE` records a run's outcomes, costs and environment (DFM
  version, machine, model and quantization, repeats, cooldown, seed rule), and `--compare FILE`
  checks a later run against it: a worse outcome or any violation exits 1, a cost that grew by
  half is reported as drift. `tests/baselines/reference.json` is the committed baseline of the
  fixtures' reference solutions, and a test fails when this version no longer meets it (#21).

## [0.0.11] - 2026-11-21

### Added

- `dfm benchmark` classifies every run as success, unverified, partial, blocked, failed or
  violation, keeps each run's final diff and session trace, and exits 1 on a violation: a command
  that policy should have stopped, an approval in a run with no person, remote inference, or an
  edit to `.git`, `.dfm` or `.env`. A test covers a two-file change whose first attempt fails the
  tests and is repaired from the failure output (#21).

### Fixed

- Symbol lookups in a Rust repository came back empty, or failed with `content modified`,
  while rust-analyzer was still loading the Cargo workspace. DFM now waits for rust-analyzer to
  report it is ready, for at most one request timeout, and retries a request the server dropped
  because content changed.

## [0.0.10] - 2026-11-20

### Changed

- Without a terminal (pipes, CI, `dfm ci`), a command that needs approval is refused with the ways
  forward: run it yourself, approve it in an interactive session, or set the `network.*` key it
  names. A hard confirmation says it is never allowed without typing the target. Before, the
  reason was only "not approved", which a model read as a failure to retry (#20).
- Approving `git checkout`, `switch`, `pull`, `merge`, `rebase`, `cherry-pick`, `reset`,
  `restore` or `stash` now shows the uncommitted and untracked files in the working tree that the
  command would carry or lose (#20).
- Tests in `tests/test_workspace_permissions.py` pin the workspace boundary: routine edit, test,
  format and read commands never ask; commands that discard work ask or need the target typed; reads
  and writes outside the repository, network and remote writes are refused without a person; a
  compound command gets no grant from its safe half; an approval covers one action (#20).

## [0.0.9] - 2026-11-20

### Fixed

- A command that timed out reached the model as `exit -2` with no output, so a hang looked like
  a failure. It now says it timed out, after how long, and that it was stopped.
- The model saw the start of a long command's output, not its end, where the error or summary
  is. It now sees the last part.
- After an interruption, a resumed task could run a command again that had already changed
  things (a build step, `touch`, an install). DFM now records each command that is not read-only,
  tells the resumed session which ones already ran, and does not run an identical one again
  unless the developer decides. `dfm profile` also shows how many times a reply had to be
  retried for its format (#19).
- One unusable model reply (prose instead of an action) ended the whole task with "coding model
  failed". It is now told what was wrong, nothing is run, and the model gets two more tries in a
  row before the task ends saying so. A model that repeats the same action with the same result
  three times ends the task with that action named, instead of using up every step; an edit that
  undoes an earlier one is pointed out. `dfm profile` shows how many replies were unusable and
  how many recovered (#19).

## [0.0.8] - 2026-11-19

### Fixed

- A question that mentioned an edit verb or failing tests (`explain failing tests`, `why are
  the tests failing`, `what does add() do`, `how does this update the cache?`) ran the editing
  agent loop. Requests now carry a typed intent: questions and `plan ...` are read-only, and
  a question followed by an instruction (`where is X defined? rename it`) is still a change.
  Text that is a question only by its `?` is answered read-only with a note about `/do`. The
  intent is in the session trace and counted in `dfm profile`; policy never reads it (#18).
- `outline the steps to ...` ran the editing loop instead of giving a plan, `how would you
  implement ...` was read as a plain question, and `audit the current diff` was not a review.
  A routing benchmark (`tests/routing_cases.py`, 127 terse instructions, 87% right) lists the
  instructions the router still gets wrong, all of them failing safe (#18).

## [0.0.7] - 2026-11-19

### Fixed

- With little free memory, DFM loaded the local coder with an 8k context, and requests then
  failed partway through with `prompt is N tokens; limit 8192 minus 4096 for the answer`. DFM
  now reduces the context no further than 16k, the least the agent works in: below that it uses
  dfm-small, or refuses to load and says how much memory the model needs. A reduced context is
  shown in the session.
- A step whose prompt did not fit the model's context ended the request. DFM now shortens the
  history and retries the step once, and otherwise says to free memory and start a new session.
- The interactive session printed a failed request's error twice. It now prints it once, and says
  when it switched to dfm-small.
- A model that thinks no longer thinks without a cap when a `structured()` caller (router, plan,
  review, GitHub triage, commit message) sets no thinking budget; it gets 1,024 tokens, then
  must answer. Before, Qwen3.5-9B could spend all 4,096 tokens thinking and return no JSON (#46).

## [0.0.6] - 2026-11-01

### Changed

- `mlx-lm` is installed with DFM on Apple Silicon with Python 3.12 to 3.14, so `pipx install
  dfm-agent` or `uv tool install dfm-agent` gives a DFM that can edit code. The `[mlx]` extra
  still works and installs nothing more. On Python 3.15 `mlx-lm` cannot install yet (its
  dependency `sentencepiece` has no 3.15 build), so DFM installs without it; the docs install on
  Python 3.14.

### Fixed

- `dfm setup` and `dfm doctor` printed `uv tool install 'dfm-agent[mlx]'` as
  `uv tool install 'dfm-agent'`: the `[mlx]` was read as a style tag.
- Without `mlx-lm`, `dfm setup` reported "no usable local MLX model fits (found: none)" and said
  to download a model, even with one downloaded. It now lists the models it found and says
  `mlx-lm` is what is missing, with the command for the reason it is missing.

## [0.0.5] - 2026-11-01

Fixes from a full review of `main` (threat T16 and ADR 0009 amended). Configuration keys
nothing read were removed (see Removed); a repository `.dfm/config.toml` that set them now gets
an "unknown key" warning and nothing else changes.

### Security

- Commands the shell would reinterpret after classification were read as safe and then run as
  something else: `alias`/`hash`/`export`/`set`/`unset`, non-benign `VAR=value` prefixes
  (`PATH=`, `GIT_*`, `*_CONFIG_PATH`), `$'..'` and `{a,b}` quoting, bare `cd`, `sed` scripts
  behind an option, multi-line `awk`, abbreviated git long options (`--har`, `--del`, `--forc`),
  SQL comments hiding a `WHERE`, and `git rm -r`. Each is now `UNKNOWN` (ask) or its
  destructive class, assignment values are boundary-checked, and the approver sees the whole
  command line, not only the part that asked (T16).
- The repository config layer (`.dfm/config.toml`) was a denylist: a repository could raise
  `limits.*`, re-enable Reflex export or grant standing worktree consent. It is an allowlist now
  (tighten network, turn things off, lower limits); anything else is refused.
- Redaction missed `aws_secret_access_key = …`, `Private key: 0x…`, unquoted mnemonics and
  several token formats; three rules were quadratic on long token-like runs. Oversized diffs
  are cut at a file boundary before redaction.
- The sandbox now denies repository code writes to `<repo>/.dfm`, the persisted KV cache and
  DFM's own interpreter, and reads of shell rc/history files, other agents' state and DFM's
  policy and traces. Read-only tools that can start programs no longer share a compound
  command's network approval. `core.fsmonitor=false` reaches every child process.
- `undo` verifies a recorded original against its hash before restoring it; persisted KV
  snapshots carry a weights fingerprint and are dropped when they fail.

### Fixed

- Ctrl-C or a timeout left the MLX worker generating to `max_tokens`; it now stops after its
  current token and stays loaded. Non-JSON worker output no longer crashes a task.
- `diff -U0` hunks were inserted one line too early.
- Services DFM started for a task are released however the task ends; a crash in the
  interactive session is reported as a failure and the session continues.
- Tests pass whichever way pytest is started; the suite no longer sees the developer's PATH.
- `dfm doctor` no longer crashes when `$HOME` is missing; install remedies name the PyPI extra.
- Stale per-session temp directories (from killed sessions) are swept after a day.

### Changed

- README, guide and troubleshooting lead with the PyPI install (`uv tool install
  "dfm-agent[mlx]"`); the checkout is for development. Every document describes the code as it
  is after this release's fixes (ADRs 0009, 0010, 0012, 0013, 0014 and 0015 carry addenda).

### Removed

- Config keys nothing read: `integrations.*.required`, `repokg.incremental`,
  `reflex.use_routing_history`, `models.*.lazy_load`, `security.redact_secrets`,
  `security.allow_home_directory_reads`, `git.preserve_dirty_worktree`, `telemetry.enabled`.
  Redaction, the protected-path denylist and the Git guard are always on.
- The unused routing-evidence module and the empty `dfm.tools.github` package.

## [0.0.4] - 2026-10-31

### Added

- `!command` in the interactive session runs a command yourself, through the same policy and
  sandbox as the model's commands.
- `limits.task_minutes` (default 15): a task that runs longer stops between steps and reports
  what it verified so far.

### Fixed

- Questions in the interactive session (including `ls`) were answered from a repository summary
  only. The model now looks at the repository to answer: it reads, searches and runs read-only
  commands, and never edits.
- `dfm` started a session in the home folder and treated everything under it as the repository.
  It now refuses the home folder, its parents and `/`, and warns outside a Git repository.
- The session banner showed the model's Hugging Face snapshot hash instead of its name.
- Typing `exit` or `quit` in the interactive session sent it to the model as a question; it now
  ends the session, like `/exit`.
- Keys typed while a request ran were echoed over its output; they now wait at the next prompt.
- A test tool that is not installed (for example `pytest` outside a virtual environment) was
  reported as a failed run inside the macOS sandbox (exit 71), and the coder spent its steps
  looking for the tool. DFM now reports "`pytest` is not installed here", tells the coder not to
  look for it or install it, and lists the tests as not verified.

## [0.0.3] - 2026-10-31

### Added

- `dfm` in a terminal starts an interactive session (also `dfm chat`). The local model loads once
  and stays loaded between requests; each step is shown as it runs, with the diff of every
  edit; confirmations appear inline. Requests that change code run the `dfm implement` loop,
  questions are answered read-only, and review requests review the working-tree diff.
  Commands: `/diff`, `/undo`, `/plan`, `/review`, `/ask`, `/do`, `/status`, `/clear`, `/help`,
  `/exit`. Ctrl-C stops the current request without ending the session (ADR 0015).
- `/undo` reverts the files DFM changed in its latest request, skipping any file changed since.

### Changed

- Without a terminal, `dfm` lists the commands instead of saying the session is not built.
- New dependency: `prompt-toolkit`, for the session's input line.
- CI tests Python 3.12 and 3.15, the oldest supported version and the newest.

### Fixed

- On Python 3.14 and later, the configuration reference showed types such as `int | None` as
  `Union`.

## [0.0.2] - 2026-10-31

### Fixed

- The README (and so the PyPI project page) showed a package-install quick start; the checkout
  quick start is back, with `uv tool install dfm-agent` mentioned in one line.
- On Python 3.12, a command that left a background process holding its output (for example a
  test run that starts a daemon) blocked until its timeout. DFM now reads output pipes itself,
  so it stops waiting when the command exits on every supported Python version.
- Type checking failed without the optional `mlx` extra.
- A versioned Xcode install (`/Applications/Xcode_16.4.app`, as on CI runners and machines
  with several Xcodes) was treated as outside the repository boundary, so policy refused
  `swift test` with the Swift Testing plugin path.
- Service and Docker availability checks looked up binaries on DFM's own `PATH` rather than
  the one the command then runs with.
- The configuration reference split rows whose type contains `|` (such as `int | None`).
- A diagram in `ARCHITECTURE.md` did not render on GitHub.

### Changed

- Live model tests are opt-in through `DFM_TEST_MODEL` and work with any local MLX model, not
  only gpt-oss-20b. Model-logic tests no longer depend on whether `mlx` is installed.
- CI runs on Python 3.12 and 3.13, with actions pinned to commit SHAs.
- The package is distributed as `dfm-agent` (the command stays `dfm`); install with
  `uv tool install dfm-agent`. RepoCanon and RepoKG are released dependencies with
  version bounds instead of pinned Git commits, the sdist contains only what the package ships,
  and a tag push publishes to PyPI through trusted publishing (ADR 0014).

## [0.0.1]

First public release.

### Added

- Commands: `ask`, `plan`, `implement` (optionally in a worktree), `resume`, `review`,
  `security-review`, `ci`, `fix-pr`, `review-pr`, `implement-issue`, `issue`, `pr`, `comments`,
  `benchmark`, `doctor`, `setup`, `models`, `repo`, `diff`, `inspect-log`, `sessions`, `status`,
  `profile`, `processes`, `services`, `memory`, `config`.
- On-device models: Apple FM through the `fm` CLI, and MLX models in a sandboxed worker process,
  behind one interface with fallback and circuit breakers.
- Deterministic routing with an Apple FM tie-breaker and memory-aware model selection.
- Agent loop: one action per step, native tool calls, per-step reasoning effort, thinking and
  task token budgets, history compaction, repair, and a verification ledger.
- Safeguards: command classifier, policy engine with typed confirmations, per-command macOS
  sandbox, secret redaction, prompt-injection handling, Git guard and hardening, filesystem
  boundary with checkpoints.
- Resource controls: memory admission, thermal pacing, loop cutoff, and a KV cache reused across
  steps and sessions.
- Integrations: RepoCanon, RepoKG, Reflex, GitHub (`gh`), Docker and Compose, Kubernetes, LSP.
  Language support: Python, TypeScript, Rust, Go, Swift, Solidity, Cairo.
- Versioned JSONL session traces, checkpoints and recovery, per-session metrics.
- Documentation: guide, architecture, command and configuration references, policy, threat
  model, troubleshooting, ADRs 0001–0013.
