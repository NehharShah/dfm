"""`dfm -p "<request>"`: the non-interactive one-shot with a machine-readable contract
(issue #34, ADR 0020).

Output when `--json` is set: one session-trace record per line on stdout, each line carrying
`schema_version` beside the fields `docs/protocol/dfm-session-v1.schema.json` describes —
the very records the trace file holds, so TRACE-redaction has already run on them. Exit codes
are a stable table:

    0  verified: the ledger-backed completion the report claims
    1  partial: files changed, checks did not pass
    3  unverified: nothing usable changed and nothing passed  (2 stays reserved for usage errors)
    4  blocked: policy stopped the work, or any action was denied (even if the run completed)
    5  cancelled: interrupted
    6  error: an exception ended the run

The configured `[notify] command` receives `approval` when an action would have asked a human
and `done exit=<code>` when the task ends — a fixed argv from your own configuration, never the
model's. On a terminal a bell and the window title mark completion; pipes never see either.
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

import typer

from dfm.cli.common import console, make_runtime
from dfm.orchestration.implement import ImplementOptions
from dfm.orchestration.implement import implement as run_implement
from dfm.orchestration.runtime import Runtime
from dfm.policy import HookApprover, ProposedAction
from dfm.sessions.protocol import SCHEMA_VERSION
from dfm.tools.errors import ToolError

EXIT_VERIFIED = 0
EXIT_PARTIAL = 1
EXIT_UNVERIFIED = 3
EXIT_BLOCKED = 4
EXIT_CANCELLED = 5
EXIT_ERROR = 6


def exit_code_for(status: str, *, changed: list[str], denials: int, failed: bool = False) -> int:
    if status == "blocked" or denials:
        return EXIT_BLOCKED
    if status == "completed":
        return EXIT_VERIFIED
    if not failed:
        return EXIT_UNVERIFIED
    return EXIT_PARTIAL if changed else EXIT_UNVERIFIED


def stream_line(record: dict[str, Any]) -> None:
    """One trace record as one versioned JSON line, flushed as it happens."""
    sys.stdout.write(json.dumps({"schema_version": SCHEMA_VERSION, **record}) + "\n")
    sys.stdout.flush()


def finish_signals(code: int, *, as_json: bool = False) -> None:
    """Bell and window title when there is a terminal; never into a pipe, never into JSON."""
    if as_json:
        return
    stream = sys.stdout if sys.stdout.isatty() else (sys.stderr if sys.stderr.isatty() else None)
    if stream is None:
        return
    label = "ok" if code == 0 else f"exit {code}"
    stream.write(f"\033]0;dfm: {label}\007\a")
    stream.flush()


def run_prompt(ctx: typer.Context, text: str, *, as_json: bool = False) -> None:
    """One headless request: trace records to stdout (when asked), notify, a stable exit code."""
    holder: list[Runtime | None] = [None]

    async def on_ask(action: ProposedAction) -> None:
        runtime = holder[0]
        if runtime is not None:
            await runtime.notify("approval", detail=action.summary)

    rt = make_runtime(ctx, None, text, "implement", approver=HookApprover(on_ask))
    holder[0] = rt
    if as_json:
        # every record the store writes — events, policy verdicts, completion — flows to the
        # stream, exactly as written to the trace file; the header goes first for the validator
        rt.store.on_append = stream_line
        stream_line(json.loads(rt.session.path.read_text().splitlines()[0]))

    async def go() -> int:
        try:
            result = await run_implement(rt, text, ImplementOptions())
        except asyncio.CancelledError:
            await rt.close("failed", "cancelled")
            return EXIT_CANCELLED
        except ToolError as exc:
            await rt.close("failed", str(exc))
            console.print(f"[red]error:[/red] {exc}")
            return EXIT_ERROR
        except Exception as exc:
            await rt.close("failed")
            console.print(f"[red]error:[/red] {type(exc).__name__}: {exc}")
            return EXIT_ERROR
        outcome = result.outcome
        await rt.close(outcome.session_status, outcome.summary)
        denials = sum(
            1
            for e in rt.store.load(rt.session.id).events
            if e.get("type") == "policy_decision" and e.get("decision") == "deny"
        )
        if not as_json:
            console.print(outcome.report(), markup=False)
        code = exit_code_for(
            outcome.status,
            changed=outcome.changed,
            denials=denials,
            failed=outcome.status == "failed",
        )
        await rt.notify("done", detail=f"exit={code}")
        return code

    code = EXIT_ERROR
    try:
        code = asyncio.run(go())
    finally:
        finish_signals(code, as_json=as_json)
    raise typer.Exit(code)
