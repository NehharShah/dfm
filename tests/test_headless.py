"""Headless mode (#34): the exit table, the trace-as-JSONL-stream, denials in events *and*
code, the notify hook, and `--bare` — the contract scripts branch on."""

import asyncio
import json
from pathlib import Path
from typing import Literal

from typer.testing import CliRunner

from dfm.cli.app import app
from dfm.cli.headless import (
    EXIT_BLOCKED,
    EXIT_CANCELLED,
    EXIT_ERROR,
    EXIT_PARTIAL,
    EXIT_UNVERIFIED,
    EXIT_VERIFIED,
    exit_code_for,
)
from dfm.orchestration.agent import TaskOutcome
from dfm.orchestration.implement import ImplementResult
from dfm.sessions.protocol import validate_records

PLANTED = "API_KEY=sk-abcdefghijklmnopqrstuvwx"


def test_exit_code_table_branches_on_what_happened() -> None:
    assert exit_code_for("completed", changed=[], denials=0) == EXIT_VERIFIED
    assert exit_code_for("failed", changed=["a.py"], denials=0, failed=True) == EXIT_PARTIAL
    assert exit_code_for("failed", changed=[], denials=0, failed=True) == EXIT_UNVERIFIED
    assert exit_code_for("blocked", changed=[], denials=0) == EXIT_BLOCKED
    # a denial is information: it wins, even when the run then completed
    assert exit_code_for("completed", changed=[], denials=1) == EXIT_BLOCKED


def fake_implement(
    *,
    status: Literal["completed", "failed", "blocked"] = "completed",
    changed: list[str] | None = None,
    deny: bool = False,
    boom: BaseException | None = None,
):
    """A stand-in for `implement` that reports a chosen outcome (and can deny or explode)."""

    async def run(rt, text, opts):  # type: ignore[no-untyped-def]
        if boom is not None:
            raise boom
        if deny:
            from dfm.policy import ActionClass, ProposedAction

            await rt.policy.authorize(
                ProposedAction(
                    "git",
                    ActionClass.LOCAL_STATE_CHANGE,
                    "git commit -m x (no one to ask)",
                    "model:coder",
                )
            )  # headless denies it; HookApprover hears the ask first
        outcome = TaskOutcome(
            status,
            "synthetic outcome for the headless contract",
            rt.session.id,
            changed=list(changed or []),
            steps=2,
        )
        rt.event(
            "note",
            text=f"measured {PLANTED}",  # redaction must strip this before any wire
        )
        return ImplementResult(outcome)

    return run


def invoke(monkeypatch, home: Path, args: list[str], **kw: object):  # type: ignore[no-untyped-def]
    from dfm.cli import headless

    monkeypatch.setattr(headless, "run_implement", kw.pop("impl", fake_implement()))
    return CliRunner().invoke(app, args)


def test_json_run_is_the_validated_trace_with_exit_zero(
    calc_repo: Path,
    home: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """`-p … --json`: header first, versioned records, redacted, exit 0 for verified."""
    result = invoke(monkeypatch, home, ["-p", "fix the failing test", "--json"])
    assert result.exit_code == EXIT_VERIFIED, result.output
    lines = [json.loads(x) for x in result.stdout.splitlines()]
    assert all(line.get("schema_version") == 1 for line in lines)
    assert validate_records(lines) == []  # the published validator, against the stream
    assert lines[0].get("schema_version") == 1 and lines[0].get("source") == "dfm"
    assert PLANTED not in result.stdout  # TRACE redaction happened before any sink saw it
    closing = [line for line in lines if line.get("type") == "task_completed"]
    assert closing and closing[-1]["status"] == "completed"


def test_a_denial_lands_in_the_events_and_the_exit_code(
    calc_repo: Path,
    home: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """A denied action is never silent: the trace shows policy's verdict, the code says blocked."""
    result = invoke(
        monkeypatch,
        home,
        ["-p", "fix the failing test", "--json"],
        impl=fake_implement(deny=True),
    )
    assert result.exit_code == EXIT_BLOCKED, result.output
    decisions = [
        json.loads(line)
        for line in result.stdout.splitlines()
        if json.loads(line).get("type") == "policy_decision"
    ]
    assert decisions and decisions[-1]["decision"] == "deny"
    assert "no one to ask" in decisions[-1]["summary"]


def test_every_failure_mode_gets_its_own_exit_code(
    calc_repo: Path,
    home: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    from dfm.tools.errors import ToolError

    cases = [
        (fake_implement(status="failed", changed=["a.py"]), EXIT_PARTIAL),
        (fake_implement(status="failed", changed=[]), EXIT_UNVERIFIED),
        (fake_implement(status="blocked"), EXIT_BLOCKED),
        (fake_implement(boom=ToolError("cannot do that")), EXIT_ERROR),
        (fake_implement(boom=asyncio.CancelledError()), EXIT_CANCELLED),
    ]
    for impl, expected in cases:
        result = invoke(monkeypatch, home, ["-p", "whatever"], impl=impl)
        assert result.exit_code == expected, (expected, result.output)


def test_notify_hook_hears_approval_and_done(
    calc_repo: Path,
    home: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """The developer's own fixed argv gets `approval` (right before the deny) and `done`."""
    out = home / "hook.log"
    config = home / ".config" / "dfm" / "config.toml"
    config.write_text(
        config.read_text()
        + f'[notify]\ncommand = ["/bin/sh", "-c", "echo \\"evt=$1\\" >> \\"{out}\\"", "dfm"]\n'
    )
    result = invoke(monkeypatch, home, ["-p", "prompt"], impl=fake_implement(deny=True))
    assert result.exit_code == EXIT_BLOCKED
    lines = out.read_text().splitlines()
    assert "evt=approval" in lines  # asked a human (and was denied, headless)
    assert "evt=done" in lines  # the task ended


def test_bare_skips_the_users_own_config(
    calc_repo: Path,
    home: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    config = home / ".config" / "dfm" / "config.toml"
    config.write_text(config.read_text() + '[models.primary]\nmodel = "from-my-config"\n')
    warm = CliRunner().invoke(app, ["config", "show", "--json"])
    assert warm.exit_code == 0 and '"from-my-config"' in warm.stdout
    bare = CliRunner().invoke(app, ["--bare", "config", "show", "--json"])
    assert bare.exit_code == 0 and '"from-my-config"' not in bare.stdout
    assert '"model": ""' in bare.stdout or '"model":""' in bare.stdout  # defaults only


def test_signals_never_reach_json_or_pipes(capsys, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import sys as _sys

    from dfm.cli.headless import finish_signals

    finish_signals(0, as_json=True)  # json mode never mixes escapes into the stream
    assert capsys.readouterr().out == ""
    monkeypatch.setattr(_sys.stdout, "isatty", lambda: False)
    monkeypatch.setattr(_sys.stderr, "isatty", lambda: False)
    finish_signals(0)
    assert capsys.readouterr().out == ""  # a pipe never sees a bell
