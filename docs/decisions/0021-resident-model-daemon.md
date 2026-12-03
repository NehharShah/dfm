# 0021. One resident model, Unix sockets, and sessions that degrade gracefully

Date: 2026-12-03
Status: accepted

## Context

Every `dfm` process used to start its own MLX worker. A 27B 4-bit model needs ~18.5 GB, so a
second parallel session (worktrees, a pair of terminals, an editor plus a CLI) either failed
admission or quietly fell back to the small coder — and every fresh session paid the model
load again (issue #35).

## Decision

- **One optional daemon, one worker, a Unix socket.** `python -m dfm.models.daemon serve`
  exists to hold exactly the worker an `MLXModel` would spawn (shared `spawn_worker`: offline
  env, sandboxed, private KV). Sessions connect over a socket at `<data>/modeld.sock`,
  **mode 0600, nopath, uid-checked before every attach**; the module constructs no network
  listener (threat T18).
- **The wire is the worker's own protocol.** Newline JSON with per-connection ids rewritten
  through a map in the supervisor: a session's replies and cancels can only ever reach the
  session that asked (a cancel resolves through its own map alone). One process serializes
  generations in arrival order — bounded concurrency (a full queue answers `busy`) and fair
  cross-session scheduling fall out of listening on one socket, not from growing a scheduler.
- **Loads coalesce.** The first `load` for a path goes to the worker; same-path loads
  while it is in flight wait on that reply, later ones are answered from the daemon's cached
  reply (`load_s: 0, cached: true`), and the daemon — not each session — decides the one
  shared KV directory. A worker unloaded between calls is reloaded transparently (one retry)
  before the caller sees an error.
- **Attach or managed, never required.** `models.daemon = "off" | "attach" | "managed"`
  (`off`, the default, is exactly today's behavior). `attach` uses a running daemon only;
  `managed` also spawns one (once per session, racing sessions attach to the winner). Any
  failure — no socket, a widened socket, a crash mid-run — falls back to the session's own
  worker, because a dead daemon surfaces as `ModelUnavailable`, the same signal the pool
  already treats as "this coder is not available" (acceptance: sessions can fall back or
  resume; the next call re-attaches when the socket returns).
- **Memory admission and thermal pacing stay per model, executed where the weights are.**
  The worker that admits a load is one process; its pacing answers every requester.
  Cancellation is forwarded immediately, so Ctrl-C frees compute at token granularity even
  when another session is queued behind it.
- **One model per daemon (v1).** The daemon serves the primary coding model; the fallback
  slot keeps its own (small, cheap) worker. A second daemon instance is a socket-level race,
  not a coordination protocol: the loser attaches.

## Consequences

Two sessions now complete against a single resident 27B and the second pays no reload. The
costs: prompts that are byte-identical across sessions share KV prefixes (inherent to prefix
caching; isolation is about *being unreadable by other sessions*, which the socket
per-connection routing guarantees — T18), daemon-held KVs persist under the daemon's state
directory rather than a session's cache, and peak-memory numbers for two sessions still
require real weights (issue #35 acceptance 4, blocked with #25).
