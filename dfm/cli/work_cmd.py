"""`dfm plan`, `dfm implement` and `dfm resume`."""

import asyncio
import json
from pathlib import Path
from typing import Annotated

import typer

from dfm.cli.common import JsonOption, RepoOption, closing, console, make_runtime
from dfm.cli.headless import EXIT_ERROR, EXIT_UNVERIFIED, exit_code_for
from dfm.orchestration.agent import outcome_payload
from dfm.orchestration.implement import ImplementOptions
from dfm.orchestration.implement import implement as run_implement
from dfm.orchestration.plan import plan as run_plan
from dfm.orchestration.runtime import Runtime
from dfm.routing import is_resume_request
from dfm.tools.errors import ToolError


def plan(
    ctx: typer.Context,
    task: Annotated[str, typer.Argument(help="What you want done.")],
    repo: RepoOption = None,
    as_json: JsonOption = False,
) -> None:
    """Plan a change without editing anything (tests run in a read-only sandbox)."""
    rt = make_runtime(ctx, repo, task, "plan")

    async def go() -> None:
        result = await closing(
            rt, run_plan(rt, task), status=lambda _: ("completed", "plan written")
        )
        if as_json:
            typer.echo(json.dumps({**result.to_dict(), "session": rt.session.id}, indent=2))
        else:
            console.print(result.render(), markup=False)
            console.print(
                f'\n[dim]session {rt.session.id} · run it: dfm implement --from-plan {rt.session.id} "{task}"[/dim]'
            )

    asyncio.run(go())


def implement(
    ctx: typer.Context,
    task: Annotated[str, typer.Argument(help="What you want done.")],
    repo: RepoOption = None,
    from_plan: Annotated[
        str | None, typer.Option("--from-plan", help="Session id of a saved plan.")
    ] = None,
    worktree: Annotated[
        bool, typer.Option("--worktree", help="Work in an isolated worktree; get a patch.")
    ] = False,
    max_steps: Annotated[
        int, typer.Option("--max-steps", help="Coder steps before stopping.")
    ] = 25,
    allow_generated: Annotated[
        bool,
        typer.Option("--allow-generated", help="Allow editing generated files directly."),
    ] = False,
    attempts: Annotated[
        int,
        typer.Option(
            "--attempts",
            help="Run N isolated attempts and pick the verified winner as a patch.",
            min=1,
        ),
    ] = 1,
    record: Annotated[
        bool,
        typer.Option("--record", help="Record this session's model calls as a replayable tape."),
    ] = False,
    as_json: JsonOption = False,
) -> None:
    """Make the change, run the checks, and report only what was verified."""
    if attempts > 1:
        if from_plan:
            console.print("[red]error:[/red] --attempts runs fresh attempts; no --from-plan")
            raise typer.Exit(2)
        if worktree:
            console.print("[red]error:[/red] each attempt already runs in its own worktree")
            raise typer.Exit(2)
        raise typer.Exit(
            asyncio.run(
                _go_attempts(
                    ctx,
                    task,
                    repo,
                    count=attempts,
                    max_steps=max_steps,
                    allow_generated=allow_generated,
                    as_json=as_json,
                )
            )
        )
    if is_resume_request(task) and from_plan is None and not worktree:
        resume(ctx, None, repo, max_steps)  # "resume what we were doing yesterday"
        return
    rt = make_runtime(ctx, repo, task, "implement")

    async def go() -> int:
        try:
            result = await run_implement(
                rt,
                task,
                ImplementOptions(
                    from_plan=from_plan,
                    worktree=worktree,
                    max_steps=max_steps,
                    allow_generated_edits=allow_generated,
                    record=record,
                ),
            )
        except ToolError as exc:
            await rt.close("failed", str(exc))
            console.print(f"[red]error:[/red] {exc}")
            return EXIT_ERROR
        except BaseException:
            await rt.close("failed")
            raise
        outcome = result.outcome
        await rt.close(outcome.session_status, outcome.summary)
        if as_json:
            payload = outcome_payload(outcome) | {
                "patch": str(result.patch_path) if result.patch_path else None
            }
            typer.echo(json.dumps(payload, indent=2))
        else:
            console.print(outcome.report(), markup=False)
            console.print(f"\n[dim]session {rt.session.id}[/dim]")
        denials = sum(
            1
            for e in rt.store.load(rt.session.id).events
            if e.get("type") == "policy_decision" and e.get("decision") == "deny"
        )
        # the same stable table as `dfm -p`: scripts branch on it either way (see headless)
        return exit_code_for(
            outcome.status,
            changed=outcome.changed,
            denials=denials,
            failed=outcome.status == "failed",
        )

    raise typer.Exit(asyncio.run(go()))


async def _go_attempts(
    ctx: typer.Context,
    task: str,
    repo: Path | None,
    *,
    count: int,
    max_steps: int,
    allow_generated: bool,
    as_json: bool,
) -> int:
    """Best-of-N (issue #39): several worktree runs, the ledger picks the winner, the
    developer applies a patch — this command never commits, pushes or edits their tree."""
    from dfm.config import discover_repo_root
    from dfm.models.base import Model
    from dfm.orchestration.attempts import Attempt, run_attempts

    root = discover_repo_root(repo or Path.cwd())

    def make(primary: Model | None) -> Runtime:
        from dfm.config import ConfigOverrides

        overrides = ctx.find_root().obj
        return Runtime.create(
            root,
            request=task,
            mode="implement",
            overrides=overrides if isinstance(overrides, ConfigOverrides) else None,
            primary=primary,
        )

    first = make(None)
    preset = str(first.loaded.config.models.performance)
    batch = await run_attempts(
        task,
        first=first,
        follower=make,
        count=count,
        preset=preset,
        opts=ImplementOptions(max_steps=max_steps, allow_generated_edits=allow_generated),
    )
    winner = batch.winner

    def view(attempt: Attempt) -> dict[str, object]:
        return {
            "index": attempt.index,
            "session": attempt.outcome.session_id,
            "status": str(attempt.outcome.status),
            "verified": len(attempt.outcome.verified),
            "denials": attempt.denials,
            "patch": str(attempt.patch_path) if attempt.patch_path else None,
            "bytes": attempt.patch_bytes,
            "receipt": str(attempt.receipt) if attempt.receipt else None,
            "summary": attempt.outcome.summary,
        }

    if as_json:
        typer.echo(
            json.dumps(
                {
                    "winner": view(winner),
                    "attempts": [view(a) for a in batch.attempts],
                    "applied": False,
                    "concurrency": preset,
                },
                indent=2,
            )
        )
    else:
        console.print(f"[bold]attempts[/bold] (concurrency {preset}):")
        for attempt in batch.attempts:
            mark = "*" if attempt is winner else " "
            console.print(
                f" {mark} #{attempt.index} {attempt.outcome.status} "
                f"· verified {len(attempt.outcome.verified)} · denials {attempt.denials}"
                f" · {attempt.patch_bytes} B patch"
                + (f" · {attempt.patch_path}" if attempt.patch_path else "")
            )
        console.print(
            f"\n[bold]winner #{winner.index}[/bold]: {winner.outcome.summary}\n"
            + (f"apply with: git apply {winner.patch_path}" if winner.patch_path else "")
        )
        console.print("[dim]nothing was committed, pushed, or applied to your tree[/dim]")
    outcome = winner.outcome
    denials = winner.denials
    return exit_code_for(
        outcome.status,
        changed=outcome.changed,
        denials=denials,
        failed=outcome.status == "failed",
    )


def replay(
    ctx: typer.Context,
    tape: Annotated[Path, typer.Argument(help="A `<session>.tape.jsonl` file.")],
    repo: RepoOption = None,
    max_steps: Annotated[int, typer.Option("--max-steps")] = 25,
    as_json: JsonOption = False,
) -> None:
    """Replay a recorded tape against the current harness; report divergences (no model)."""
    rt = make_runtime(ctx, repo, f"replay of {tape.name}", "implement")

    async def go() -> int:
        try:
            result = await run_implement(
                rt,
                f"replay of {tape.name}",
                ImplementOptions(worktree=True, max_steps=max_steps, replay_tape=tape),
            )
        except ToolError as exc:
            await rt.close("failed", str(exc))
            console.print(f"[red]error:[/red] {exc}")
            return EXIT_ERROR
        except BaseException:
            await rt.close("failed")
            raise
        await rt.close(result.outcome.session_status, result.outcome.summary)
        divergences = result.divergences
        if as_json:
            typer.echo(
                json.dumps(
                    {
                        "identical": not divergences,
                        "divergences": divergences,
                        "session": rt.session.id,
                        "status": str(result.outcome.status),
                    },
                    indent=2,
                )
            )
        elif not divergences:
            console.print(
                "[bold green]identical[/bold green]: the current harness asked for and "
                "understood exactly what the tape recorded"
            )
        else:
            console.print(f"[bold]{len(divergences)} divergence(s):[/bold]")
            for line in divergences:
                console.print(f"  - {line}")
        if divergences:
            return EXIT_UNVERIFIED  # behaviour changed: the run cannot claim itself identical
        return exit_code_for(
            result.outcome.status,
            changed=result.outcome.changed,
            denials=0,
            failed=result.outcome.status == "failed",
        )

    raise typer.Exit(asyncio.run(go()))


def resume(
    ctx: typer.Context,
    session: Annotated[
        str | None, typer.Argument(help="Session id (default: the latest interrupted one).")
    ] = None,
    repo: RepoOption = None,
    max_steps: Annotated[
        int, typer.Option("--max-steps", help="Coder steps before stopping.")
    ] = 25,
) -> None:
    """Continue an interrupted session after checking what changed since."""
    from dfm.orchestration.resume import resume as run_resume

    rt = make_runtime(ctx, repo, "resume", "resume")

    async def go() -> int:
        try:
            result = await run_resume(rt, session, max_steps=max_steps)
        except ToolError as exc:
            await rt.close("aborted", str(exc))
            console.print(f"[red]error:[/red] {exc}")
            return 2
        except BaseException:
            await rt.close("failed")
            raise
        console.print(result.summary, markup=False)
        outcome = result.outcome
        assert outcome is not None  # noqa: S101
        await rt.close(outcome.session_status, outcome.summary)
        console.print()
        console.print(outcome.report(), markup=False)
        return 0 if outcome.status == "completed" else 1

    raise typer.Exit(asyncio.run(go()))
