"""`dfm receipt` (render one) and `dfm verify-receipt` (re-check the tree) — issue #38.

The receipt is portable evidence, not a claim about the future: rendering shows what was
verified once; verifying refuses when the working tree no longer matches the fingerprints
recorded at verification time. Exit codes: 0 matches (or rendered), 1 mismatch, 2 the file
is missing or is not a valid receipt.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer

from dfm.config import discover_repo_root
from dfm.sessions.receipt import (
    load_receipt,
    render_markdown,
    validate_receipt,
    verify_against_tree,
)


def receipt(
    ctx: typer.Context,
    file: Annotated[Path, typer.Argument(..., help="A `<session>.receipt.json` file.")],
    as_json: Annotated[bool, typer.Option("--json", help="Print the raw receipt.")] = False,
) -> None:
    """Render a run receipt (a PR-shaped Markdown summary of one agent run)."""
    try:
        doc = load_receipt(file)
    except FileNotFoundError:
        typer.echo(f"error: no receipt at {file}", err=True)
        raise typer.Exit(2) from None
    except (ValueError, json.JSONDecodeError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from None
    if as_json:
        typer.echo(json.dumps(doc, indent=2, sort_keys=True))
    else:
        typer.echo(render_markdown(doc), nl=False)


def verify_receipt(
    ctx: typer.Context,
    file: Annotated[Path, typer.Argument(..., help="A `<session>.receipt.json` file.")],
    repo: Annotated[Path | None, typer.Option("--repo", help="Repository root.")] = None,
) -> None:
    """Re-check that the working tree still matches the receipt's fingerprints."""
    try:
        doc = load_receipt(file)
    except FileNotFoundError:
        typer.echo(f"error: no receipt at {file}", err=True)
        raise typer.Exit(2) from None
    except (ValueError, json.JSONDecodeError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from None
    # schema first: a corrupt receipt must never verify as "matches"
    schema_errors = validate_receipt(doc)
    if schema_errors:
        typer.echo("error: invalid receipt: " + "; ".join(schema_errors), err=True)
        raise typer.Exit(2) from None
    root = discover_repo_root(repo or Path.cwd())
    problems = verify_against_tree(doc, root)
    if problems:
        typer.echo(f"FAIL: the tree no longer matches this receipt ({len(problems)} problem(s)):")
        for problem in problems:
            typer.echo(f"  - {problem}")
        raise typer.Exit(1) from None
    count = len(doc.get("changes") or [])
    typer.echo(f"ok: {count} changed file(s) still match the receipt")
