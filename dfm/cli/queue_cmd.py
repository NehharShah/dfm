"""`dfm queue add|run|list` — the unattended list that ends as patches (issue #39)."""

from __future__ import annotations

from typing import Annotated

import typer

from dfm.cli.common import JsonOption, console
from dfm.orchestration.queueing import (
    add_items,
    load_queue,
    on_ac_power,
    queue_file,
    report,
    run_queue,
)

queue_app = typer.Typer(help="Queue unattended requests; each ends as a patch and receipt.")


@queue_app.command("add")
def queue_add(
    ctx: typer.Context,
    requests: Annotated[
        list[str], typer.Argument(..., help="One or more requests to run in order.")
    ],
) -> None:
    """Enqueue requests (they run later with `dfm queue run`)."""
    from dfm.config import state_dirs

    if not requests:
        console.print("[red]error:[/red] no requests given")
        raise typer.Exit(2)
    path = queue_file(state_dirs().data)
    items = add_items(path, requests)
    console.print(f"queued {len(requests)} request(s) → {path} ({len(items)} total in the queue)")


@queue_app.command("run")
def queue_run(
    ctx: typer.Context,
    limit: Annotated[int, typer.Option("--limit", help="Run at most N pending items.")] = 0,
    require_ac: Annotated[
        bool, typer.Option("--require-ac", help="Refuse to run on battery power.")
    ] = False,
    as_json: JsonOption = False,
) -> None:
    """Run pending items in order; crashes leave `interrupted`, never silence."""
    import asyncio

    from dfm.config import state_dirs

    path = queue_file(state_dirs().data)
    pending = [i for i in load_queue(path) if str(i.get("status")) == "pending"]
    if not pending:
        if as_json:
            typer.echo('{"executed": [], "summary": {"pending": 0}, "items": []}')
        else:
            console.print("queue is empty (nothing pending)")
        raise typer.Exit(0)
    power = on_ac_power()
    if require_ac and power is False:
        console.print(
            f"queue not started: on battery power and --require-ac was given "
            f"({len(pending)} still pending)"
        )
        raise typer.Exit(1)
    result = asyncio.run(run_queue(path, limit=limit))
    if as_json:
        import json as _json

        typer.echo(_json.dumps(result, indent=1))
    else:
        for entry in result["executed"]:
            console.print(
                f" {entry['id']}: {entry['status']}"
                + (f" · patch {entry['patch']}" if entry.get("patch") else "")
                + (f" · receipt {entry['receipt']}" if entry.get("receipt") else "")
            )
        if result["interrupted"]:
            console.print(f"marked interrupted (previous run): {', '.join(result['interrupted'])}")
        summary = result["summary"]
        console.print(
            "queue: "
            + " · ".join(f"{key}={value}" for key, value in summary.items() if value)
            + (f" · power={'mains' if power else 'battery' if power is False else 'unknown'}")
        )


@queue_app.command("list")
def queue_list(ctx: typer.Context, as_json: JsonOption = False) -> None:
    """Show what ran, what failed, and what never started."""
    import json as _json

    from dfm.config import state_dirs

    path = queue_file(state_dirs().data)
    items = load_queue(path)
    if as_json:
        typer.echo(_json.dumps({"items": items, "summary": report(items)}, indent=1))
        return
    for item in items:
        marker = {
            "pending": "·",
            "running": "»",
            "interrupted": "!",
            "done": "✓",
            "failed": "✗",
            "blocked": "b",
        }.get(str(item.get("status")), "?")
        console.print(
            f" {marker} {item.get('id')} [{item.get('status')}] {str(item.get('request'))[:72]}"
            + (f" → {item.get('patch')}" if item.get("patch") else "")
        )
    if not items:
        console.print("queue is empty")
        return
    counts = report(items)
    not_run = counts["pending"]
    console.print(
        " · ".join(f"{key}={value}" for key, value in counts.items() if value)
        + (f" · not run yet: {not_run}" if not_run else "")
    )
