"""Best-of-N attempts: several isolated tries, one ledger-chosen winner, one patch (issue #39).

Local inference costs no tokens, so DFM can spend compute where paid agents cannot — but it
must spend it *without* touching anyone's tree: every attempt runs through
`ImplementOptions(worktree=True)`, the existing policy-gated worktree flow that ends by
exporting a patch and removing its scratch tree. Nothing here commits, pushes or applies.

The issue's preference order, as one total order:

1. **all checks pass** — `status == completed` with a non-empty verified ledger beats any
   attempt that failed verification, however small that attempt's diff was;
2. **smallest diff** — fewer bytes for the developer to review;
3. **fewest policy asks** — the attempt that left fewer denials behind.

Concurrency is the performance preset's: `quiet` one at a time, `balanced` two, `maximum`
three. Followers share attempt 0's model (one coder, several worktrees).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from dfm.models.base import Model
from dfm.orchestration.agent import TaskOutcome
from dfm.orchestration.implement import ImplementOptions
from dfm.orchestration.implement import implement as run_implement
from dfm.orchestration.runtime import Runtime

CONCURRENCY_BY_PRESET = {"quiet": 1, "balanced": 2, "maximum": 3}


@dataclass
class Attempt:
    index: int
    outcome: TaskOutcome
    patch_path: Path | None = None
    denials: int = 0

    @property
    def verified(self) -> bool:
        return str(self.outcome.status) == "completed" and bool(self.outcome.verified)

    @property
    def patch_bytes(self) -> int:
        if self.patch_path is None:
            return 0
        try:
            return self.patch_path.stat().st_size
        except OSError:
            return 0

    @property
    def receipt(self) -> Path | None:
        """The inner run's receipt, found wherever its trace's directory put it."""
        from dfm.config import state_dirs

        dirs = state_dirs()
        if not dirs.sessions.exists():
            return None
        for candidate in dirs.sessions.rglob(f"{self.outcome.session_id}.receipt.json"):
            return candidate
        return None


@dataclass
class AttemptBatch:
    attempts: list[Attempt] = field(default_factory=list[Attempt])

    @property
    def winner(self) -> Attempt:
        return choose_winner(self.attempts)


def choose_winner(attempts: list[Attempt]) -> Attempt:
    """Verified > completed > failed, then smallest patch, then fewest denials."""

    def key(attempt: Attempt) -> tuple[int, int, int, int]:
        if attempt.verified:
            group = 0
        elif str(attempt.outcome.status) == "completed":
            group = 1  # completed without verified evidence: above failures, below proof
        else:
            group = 2
        return (
            group,
            -len(attempt.outcome.verified),
            attempt.patch_bytes,
            attempt.denials,
        )

    if not attempts:
        raise ValueError("no attempts were run")
    return min(attempts, key=key)


async def count_denials(rt: Runtime, outcome: TaskOutcome) -> int:
    """Denials are policy facts in the traces — the outer session and the inner worktree's."""
    total = 0
    for session_id in {rt.session.id, outcome.session_id}:
        try:
            events = rt.store.load(session_id).events
        except (OSError, ValueError):
            continue
        total += sum(
            1 for e in events if e.get("type") == "policy_decision" and e.get("decision") == "deny"
        )
    return total


async def run_attempts(
    request: str,
    *,
    first: Runtime,
    follower: Callable[[Model | None], Runtime],
    count: int,
    preset: str,
    opts: ImplementOptions | None = None,
) -> AttemptBatch:
    """Run `count` worktree-isolated attempts and return all of them. The caller picks the
    winner; losers live on as patch files, never as tree state."""
    if count < 1:
        raise ValueError("attempts must be at least 1")
    base_opts = opts or ImplementOptions()
    semaphore = asyncio.Semaphore(CONCURRENCY_BY_PRESET.get(preset, 1))
    batch = AttemptBatch()

    async def one(index: int, outer: Runtime) -> None:
        async with semaphore:
            try:
                result = await run_implement(outer, request, replace(base_opts, worktree=True))
                outcome = result.outcome
                patch_path = result.patch_path
            except Exception as exc:  # one attempt failing is data, not a batch failure
                outcome = TaskOutcome("failed", f"attempt {index}: {exc}", outer.session.id)
                with contextlib.suppress(Exception):
                    await outer.close("failed", outcome.summary)
                with contextlib.suppress(ValueError):
                    batch.attempts.append(Attempt(index, outcome, None, 0))
                return
            denials = await count_denials(outer, outcome)
            with contextlib.suppress(Exception):
                await outer.close(outcome.session_status, outcome.summary)
            batch.attempts.append(Attempt(index, outcome, patch_path, denials))

    shared = first.pool.primary
    tasks = [
        asyncio.create_task(one(index, first if index == 0 else follower(shared)))
        for index in range(count)
    ]
    await asyncio.gather(*tasks)
    batch.attempts.sort(key=lambda attempt: attempt.index)
    return batch
