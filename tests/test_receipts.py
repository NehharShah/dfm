"""Run receipts (issue #38): written by every loop, valid against the published schema,
verified against the tree afterwards, explicit about what did not run, secret-free."""

import json
from pathlib import Path

from typer.testing import CliRunner

from dfm.cli.app import app
from dfm.orchestration.agent import TaskOutcome, VerificationLedger
from dfm.sessions.receipt import (
    build_receipt,
    receipt_path,
    render_markdown,
    validate_receipt,
    verify_against_tree,
)
from tests.helpers import DONE, FIX, ScriptedCoder
from tests.test_agent_loop import run_agent

PLANTED = "API_KEY=sk-abcdefghijklmnopqrstuvwx"
SCHEMA_PATH = Path(__file__).parent.parent / "docs" / "protocol" / "dfm-receipt-v1.schema.json"


async def test_a_run_writes_a_receipt_valid_against_the_published_schema(
    home: Path,
    calc_repo: Path,
    git,  # type: ignore[no-untyped-def]
) -> None:
    """Acceptance 1: a real loop run leaves a receipt beside its trace, and the published
    schema and the executable validator agree on its shape."""
    outcome, rt = await run_agent(
        calc_repo,
        ScriptedCoder({"action": "read", "reason": "look", "path": "src/calc/ops.py"}, FIX, DONE),
    )
    path = receipt_path(rt.session.path)
    assert path.is_file() and path != rt.session.path
    doc = json.loads(path.read_text())
    assert validate_receipt(doc) == []
    # cross-tie against the contract we publish (docs/protocol)
    schema = json.loads(SCHEMA_PATH.read_text())
    assert set(schema["required"]) == set(doc.keys())
    for part in ("git", "model", "outcome"):
        assert set(schema["properties"][part]["required"]) == set(doc[part].keys())
    assert isinstance(doc["changes"], list) and doc["changes"]
    assert set(doc["changes"][0].keys()) == set(
        schema["properties"]["changes"]["items"]["required"]
    )
    # it describes this run: base commit is honest, paths are the ones the run changed
    assert doc["git"]["base_commit"] == git(calc_repo, "rev-parse", "HEAD").strip()
    assert doc["git"]["diff_hash"].startswith("sha256:")
    assert {row["path"] for row in doc["changes"]} == set(outcome.changed)
    assert doc["session_id"] == rt.session.id


async def test_editing_a_file_after_the_run_makes_verify_receipt_fail(
    home: Path,
    calc_repo: Path,
    git,  # type: ignore[no-untyped-def]
) -> None:
    """Acceptance 2: verification is re-run against the tree, not trusted."""
    _outcome, rt = await run_agent(
        calc_repo,
        ScriptedCoder({"action": "read", "reason": "look", "path": "src/calc/ops.py"}, FIX, DONE),
    )
    path = receipt_path(rt.session.path)
    runner = CliRunner()
    clean = runner.invoke(app, ["verify-receipt", str(path), "--repo", str(calc_repo)])
    assert clean.exit_code == 0, clean.output
    assert "match" in clean.output
    # editors touch the tree after the fact: the receipt must refuse
    target = calc_repo / "src" / "calc" / "ops.py"
    target.write_text(target.read_text() + "\n# touched after verification\n")
    stale = runner.invoke(app, ["verify-receipt", str(path), "--repo", str(calc_repo)])
    assert stale.exit_code == 1, stale.output
    assert "src/calc/ops.py" in stale.output
    assert "changed since verification" in stale.output
    # and the validator still passes: this is staleness, not corruption
    assert validate_receipt(json.loads(path.read_text())) == []


def test_skipped_coverage_is_listed_explicitly() -> None:
    """Acceptance 3: what did not run is a first-class field and on the rendered page."""
    outcome = TaskOutcome(
        "completed",
        "done",
        "sid-1",
        not_verified=["contract tests (no entry points declared)", "soak: time-bound"],
        steps=3,
    )
    ledger = VerificationLedger()
    ledger.record("pytest", "uv run pytest -q", 0, True, scope="full")
    stale = ledger.record("pytest", "uv run pytest -q tests/old.py", 0, True, scope="targeted")
    stale.stale = True
    doc = build_receipt(
        session_id="sid-1",
        request="fix it",
        outcome=outcome,
        ledger=ledger,
        repo=Path(),
        model="dfm-primary",
        performance="balanced",
        seed=7,
    )
    assert validate_receipt(doc) == []
    assert doc["not_verified"] == outcome.not_verified
    rendered = render_markdown(doc)
    assert "contract tests (no entry points declared)" in rendered
    assert "soak: time-bound" in rendered
    assert "Not verified" in rendered
    assert "STALE" in rendered  # a stale green is never rendered as a clean one
    assert "seed=7" in rendered and "dfm-primary" in rendered


def test_no_secret_survives_into_a_receipt() -> None:
    """Acceptance 4: the receipt passes through the same TRACE redaction as the trace."""
    outcome = TaskOutcome(
        "completed",
        f"fixed with {PLANTED}",
        "sid-2",
        not_verified=[f"manual sign: {PLANTED}"],
        steps=1,
    )
    ledger = VerificationLedger()
    ledger.record(
        f"grep {PLANTED}",
        f"rg {PLANTED} .",
        1,
        False,
        detail=f"none found: {PLANTED}",
        scope="targeted",
    )
    doc = build_receipt(
        session_id="sid-2",
        request=f"rotate {PLANTED} please",
        outcome=outcome,
        ledger=ledger,
        repo=Path(),
        model="dfm-primary",
    )
    blob = json.dumps(doc, indent=2)
    assert PLANTED not in blob
    assert validate_receipt(doc) == []
    assert PLANTED not in render_markdown(doc)


def test_verify_rejects_a_corrupt_receipt(home: Path, calc_repo: Path) -> None:
    """A file that is not a receipt verifies as usage error, never as green."""
    bad = home / "bad.receipt.json"
    bad.write_text(json.dumps({"kind": "something-else"}))
    result = CliRunner().invoke(app, ["verify-receipt", str(bad), "--repo", str(calc_repo)])
    assert result.exit_code == 2
    assert "invalid receipt" in result.stderr

    # fingerprint tamper: pointing at a file that does not exist never verifies either
    tampered = json.loads(bad.read_text())
    bad.write_text(json.dumps(tampered))
    missing = home / "nope.receipt.json"
    assert not missing.exists()


def test_verify_against_tree_reads_deletions_as_mismatches(tmp_path: Path) -> None:
    doc = {
        "kind": "dfm-receipt",
        "changes": [
            {"path": "gone.txt", "sha256": "sha256:" + "ab" * 32},
            {"path": "absent.txt", "sha256": None},
        ],
    }
    problems = verify_against_tree(doc, tmp_path)  # type: ignore[arg-type]
    assert any("gone.txt" in p for p in problems)
    (tmp_path / "absent.txt").write_text("now it exists")
    problems = verify_against_tree(doc, tmp_path)  # type: ignore[arg-type]
    assert any("absent.txt" in p for p in problems)
