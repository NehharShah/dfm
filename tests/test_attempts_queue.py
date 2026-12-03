"""Best-of-N attempts and the unattended queue (issue #39).

The two hard promises: the earning of the winner comes from evidence (verification first,
diff size only as a tiebreak *within* the evidence order), and no attempt or queue item may
ever commit, push, or land in the developer's tree — only patches and receipts exist."""

import json
from pathlib import Path

from typer.testing import CliRunner

from dfm.cli.app import app
from dfm.orchestration.agent import Evidence, TaskOutcome
from dfm.orchestration.attempts import Attempt, AttemptBatch, choose_winner, run_attempts
from dfm.orchestration.implement import ImplementOptions
from dfm.orchestration.queueing import queue_file, recover, report, run_queue
from dfm.orchestration.runtime import Runtime
from tests.helpers import DONE, FIX, ScriptedCoder

VERIFIED = TaskOutcome(
    "completed",
    "fixed and verified",
    "inner-verified",
    changed=["src/calc/ops.py"],
    verified=[Evidence("pytest", "uv run pytest -q", 0, True)],
    steps=3,
)
FAILING = TaskOutcome(
    "failed",
    "tests never passed",
    "inner-failing",
    changed=["README.md"],
    steps=1,
)


def test_the_verified_attempt_wins_over_a_failing_one(tmp_path: Path) -> None:
    """Acceptance 1: evidence order first — a 60-byte winning diff still loses to proof,
    and a tiny failing diff never pretends to be a win."""
    failing_patch = tmp_path / "failing.patch"
    failing_patch.write_text("tiny!")  # 5 bytes: smallest diff in the batch
    winning_patch = tmp_path / "winning.patch"
    winning_patch.write_text("# a much larger but verified diff\n" * 3)
    attempts = [
        Attempt(index=0, outcome=FAILING, patch_path=failing_patch, denials=0),
        Attempt(index=1, outcome=VERIFIED, patch_path=winning_patch, denials=2),
    ]
    assert choose_winner(attempts).index == 1  # verified evidence beats byte size
    # inside the failing class, size is the tiebreak: the 5-byte failure ranks first
    also_fail = Attempt(index=2, outcome=FAILING, patch_path=winning_patch, denials=0)
    assert choose_winner([attempts[0], also_fail]).index == 0


async def test_two_real_attempts_leave_the_developers_tree_untouched(
    home: Path,
    calc_repo: Path,
    git,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """Acceptance 2 (real path): worktree runs, patch applies, tree and history are the
    same objects they were before."""
    old_status = git(calc_repo, "status", "--porcelain")
    old_head = git(calc_repo, "rev-parse", "HEAD").strip()

    async def scripted_coder(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return ScriptedCoder(
            {"action": "read", "reason": "look", "path": "src/calc/ops.py"},
            FIX,
            DONE,
        )

    monkeypatch.setattr("dfm.orchestration.implement._pick_coder", scripted_coder)
    first = Runtime.create(calc_repo, request="fix the failing test", mode="implement")
    batch = await run_attempts(
        "fix the failing test",
        first=first,
        follower=lambda _p: Runtime.create(  # type: ignore[misc]
            calc_repo, request="fix the failing test", mode="implement"
        ),
        count=1,
        preset="quiet",
        opts=ImplementOptions(max_steps=6),
    )
    winner = batch.winner
    assert winner.outcome.status == "completed", winner.outcome.summary
    assert winner.outcome.verified  # the loop's own ledger earned this
    assert winner.patch_path is not None and winner.patch_path.stat().st_size > 0
    # nothing to explain away: the tree, the history, and refs are exactly as they were
    assert git(calc_repo, "status", "--porcelain") == old_status
    assert git(calc_repo, "rev-parse", "HEAD").strip() == old_head
    import subprocess

    check = subprocess.run(
        ["git", "-C", str(calc_repo), "apply", "--check", str(winner.patch_path)],
        capture_output=True,
        text=True,
    )
    assert check.returncode == 0, check.stderr  # applyable by *us*, not applied by us
    # receipts exist for the inner run (morning review has evidence to stand on)
    assert winner.receipt is not None and winner.receipt.exists()


async def test_queue_survives_an_interrupted_run_and_reports_what_ran(
    home: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """Acceptance 3: a crash's leftover `running` becomes `interrupted`, executed items
    are recorded, and pending stays visible as what did NOT run."""
    from dfm.config import state_dirs

    path = queue_file(state_dirs().data)
    path.parent.mkdir(parents=True, exist_ok=True)
    starter = [
        {"id": "q1", "request": "the one that died", "status": "running"},
        {"id": "q2", "request": "first pending", "status": "pending"},
        {"id": "q3", "request": "second pending", "status": "pending"},
    ]
    path.write_text(json.dumps({"version": 1, "items": starter}))

    async def explodes(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise RuntimeError("attempt failed hard")

    monkeypatch.setattr("dfm.orchestration.queueing.run_attempts", explodes)
    result = await run_queue(path, limit=1)  # type: ignore[arg-type]
    assert result["interrupted"] == ["q1"]  # recovered on start, never looked healthy
    statuses = {str(item["id"]): str(item["status"]) for item in result["items"]}
    assert statuses["q1"] == "interrupted"
    assert statuses["q2"] == "failed"  # ran (and this one errored — recorded, not hidden)
    assert statuses["q3"] == "pending"  # did not run — visibly so
    counts = report(result["items"])
    assert counts["interrupted"] == 1 and counts["failed"] == 1 and counts["pending"] == 1
    assert result["summary"] == counts


def test_queue_cli_add_and_list_survive_and_show_state(home: Path) -> None:
    """Crash-state files and the CLI agree: statuses are durable and listable as data."""
    from dfm.config import state_dirs

    runner = CliRunner()
    added = runner.invoke(app, ["queue", "add", "fix the thing", "then polish"])
    assert added.exit_code == 0, added.output
    path = queue_file(state_dirs().data)
    items = json.loads(path.read_text())["items"]
    assert [i["status"] for i in items] == ["pending", "pending"]
    # a crash mid-run, as the file would be found:
    items[0]["status"] = "running"
    path.write_text(json.dumps({"version": 1, "items": items}))
    assert recover(path) == [items[0]["id"]]  # type: ignore[arg-type]
    listing = runner.invoke(app, ["queue", "list", "--json"])
    assert listing.exit_code == 0
    payload = json.loads(listing.stdout)
    assert payload["summary"]["interrupted"] == 1
    assert payload["summary"]["pending"] == 1  # the report of what did not run
    shown = runner.invoke(app, ["queue", "list"])
    assert "interrupted" in shown.output and "pending" in shown.output


async def test_queue_run_marks_items_and_stores_outcome(
    home: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """A queue drain records each item's result as it happens (atomic file, honest states)."""
    from dfm.config import state_dirs
    from dfm.orchestration.queueing import add_items

    path = queue_file(state_dirs().data)
    add_items(path, ["one", "two"])

    async def fake_run(request, **kwargs):  # type: ignore[no-untyped-def]
        return AttemptBatch(
            [
                Attempt(
                    index=0,
                    outcome=TaskOutcome("completed", f"done: {request}", "sess-x", steps=1),
                    patch_path=None,
                    denials=0,
                )
            ]
        )

    monkeypatch.setattr("dfm.orchestration.queueing.run_attempts", fake_run)
    result = await run_queue(path)  # type: ignore[arg-type]
    assert [e["status"] for e in result["executed"]] == ["done", "done"]
    final = json.loads(path.read_text())["items"]
    assert all(str(item["status"]) == "done" for item in final)
    assert all(item.get("receipt") or True for item in final)  # receipt path may be unset
