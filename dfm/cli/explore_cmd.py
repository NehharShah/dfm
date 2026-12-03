"""`dfm explore`: the read-only inventory helper with its own context window (issue #44)."""

from __future__ import annotations

import asyncio
import json
from typing import Annotated

import typer

from dfm.cli.common import JsonOption, RepoOption, console, make_runtime
from dfm.cli.headless import EXIT_ERROR, exit_code_for
from dfm.orchestration.agent import EXPLORE_TOOLS, AgentLoop
from dfm.tools.errors import ToolError


def explore(
    ctx: typer.Context,
    question: Annotated[str, typer.Argument(help="What to inventory (files, symbols, layout).")],
    repo: RepoOption = None,
    max_steps: Annotated[int, typer.Option("--max-steps")] = 8,
    as_json: JsonOption = False,
) -> None:
    """Explore read-only in an isolated context; return one provenance-carrying summary."""
    rt = make_runtime(ctx, repo, question, "explore")

    async def go() -> int:
        coder = rt.pool.primary
        loop = AgentLoop(
            rt,
            coder=coder,
            max_steps=max_steps,
            tools=EXPLORE_TOOLS,
            read_only=True,
            services=False,
        )
        try:
            outcome = await loop.run(question)
        except ToolError as exc:
            await rt.close("failed", str(exc))
            console.print(f"[red]error:[/red] {exc}")
            return EXIT_ERROR
        except BaseException:
            await rt.close("failed")
            raise
        await rt.close(outcome.session_status, outcome.summary)
        events = rt.store.load(rt.session.id).events
        files = [str(e.get("path")) for e in events if e.get("type") == "file_read"]
        if as_json:
            typer.echo(
                json.dumps(
                    {
                        "summary": outcome.summary,
                        "status": str(outcome.status),
                        "files": files,
                        "steps": outcome.steps,
                        "session": rt.session.id,
                    },
                    indent=2,
                )
            )
        else:
            console.print(outcome.summary, markup=False)
            if files:
                console.print(
                    f"[dim]read {len(files)} file(s): {', '.join(files[:12])}"
                    + (" …" if len(files) > 12 else "")
                    + "[/dim]"
                )
            console.print(f"[dim]session {rt.session.id}[/dim]")
        return exit_code_for(
            outcome.status,
            changed=[],  # explore never changes anything: passed unchanged
            denials=0,
            failed=outcome.status == "failed",
        )

    raise typer.Exit(asyncio.run(go()))
