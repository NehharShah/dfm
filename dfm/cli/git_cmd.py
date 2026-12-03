"""`dfm commit` and `dfm switch`: the developer-requested half of Git change management.

Both commands act on the repository around the current directory, both are gated as
"user asked for this in this session" inside `GitTools`, and both pass through policy: without
an interactive terminal an approval becomes a refusal with the ways forward. They never push,
never delete a branch and never carry a force flag; publishing stays a separate, explicit act
(issue #26).
"""

from __future__ import annotations

import asyncio
from typing import Annotated

import typer

from dfm.cli.common import RepoOption, console, make_runtime
from dfm.tools.errors import ToolError
from dfm.tools.git import GitTools


def commit(
    ctx: typer.Context,
    message: Annotated[
        list[str],
        typer.Option("--message", "-m", help="Commit message (repeat a flag for more lines)."),
    ],
    repo: RepoOption = None,
) -> None:
    """Commit what is already staged: policy approval required, and never pushed."""
    text = "\n".join(message)
    rt = make_runtime(ctx, repo, "commit", "implement")
    git = GitTools(rt.env, rt.pm, rt.policy, proposed_by="user")

    async def go() -> int:
        try:
            sha = await git.commit(text, user_requested=True)
        except ToolError as exc:
            await rt.close("failed", str(exc))
            console.print(f"[red]error:[/red] {exc}")
            return 1
        await rt.close("completed", f"committed {sha[:10]}")
        console.print(f"committed [bold]{sha}[/bold]")
        console.print("[dim]local only; pushing is a separate, explicit act[/dim]")
        return 0

    raise typer.Exit(asyncio.run(go()))


def switch(
    ctx: typer.Context,
    branch: Annotated[str, typer.Argument(help="A branch to switch to; a new name with --create.")],
    create: Annotated[
        bool, typer.Option("-c", "--create", help="Create the branch if it is new.")
    ] = False,
    repo: RepoOption = None,
) -> None:
    """Switch branches: clean trees only; a dirty tree refuses with the safe ways forward."""
    rt = make_runtime(ctx, repo, f"switch {branch}", "implement")
    git = GitTools(rt.env, rt.pm, rt.policy, proposed_by="user")

    async def go() -> int:
        try:
            current = await git.switch(branch, create=create, user_requested=True)
        except ToolError as exc:
            await rt.close("failed", str(exc))
            console.print(f"[red]error:[/red] {exc}")
            return 1
        await rt.close("completed", f"switched to {current}")
        console.print(f"switched to [bold]{current}[/bold]")
        console.print(
            "[dim]the next request re-reads this branch from scratch; "
            "pushing, as with committing, happens only when you explicitly ask[/dim]"
        )
        return 0

    raise typer.Exit(asyncio.run(go()))
